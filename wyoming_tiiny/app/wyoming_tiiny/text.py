"""Text handling for speech: cleaning what the language model wrote, and cutting it into sentences.

Why sentences: each sentence is cleaned on its own and gets its closing punctuation, so the pauses between sentences
(and list items) survive when a whole answer goes to the Tiiny in one request. A very long answer is cut between
sentences into a few requests. With speak_by "sentence" every sentence is its own request, spoken as soon as it is
complete; the Tiiny then restarts its melody in every sentence, which is why that's no longer the default.

Why cleaning: several Tiiny voice models answered HTTP 500 unless the text ended with punctuation followed by a space
("How are you." failed, "How are you. " worked; TiinyOS 1.0.3). Markdown and emoji that an LLM sprinkles in are
either read out loud or make some models fail.
"""

from __future__ import annotations

import re

# End of a sentence: . ! ? … followed by optional closing quotes/brackets and whitespace, or a CJK terminator
# (no space needed after those), or a line break.
_SENTENCE_END = re.compile(r"""([.!?…]+["'”’)\]]*)(\s+)|([。！？]+["'”’」』)\]]*)(\s*)|()(\n+)""")
# Words ending in a full stop that don't end a sentence.
_ABBREVIATIONS = {
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "e.g", "i.e", "approx", "no", "fig", "inc", "ltd",
    "a.m", "p.m", "am", "pm", "mt", "ave", "rd", "dept", "est", "min", "max",
}
_BOLD = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_ITALIC = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_CODE = re.compile(r"`+")
_LINE_MARKUP = re.compile(r"^\s*(#+\s+|>\s*|[*•]\s+|-\s+(?=\D))", re.M)
_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
# Pictographic emoji and their variation selector. U+200D (zero-width joiner) is left alone: some scripts need it.
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0000FE0F\U0001F1E6-\U0001F1FF]", re.UNICODE)
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_TERMINAL = ".!?…。！？"
MAX_CHARS = 250  # a sentence longer than this is cut at a comma or a space, so no single request runs too long


def clean(text: str) -> str:
    """Remove what shouldn't be spoken (markdown, emoji, link targets) and collapse whitespace."""
    text = _LINK.sub(r"\1", text or "")
    text = _BOLD.sub(r"\2", text)
    text = _ITALIC.sub(r"\1", text)
    text = _CODE.sub("", text)
    text = _LINE_MARKUP.sub("", text)
    text = _EMOJI.sub("", text)
    return " ".join(text.split())


def for_tiiny(text: str) -> str:
    """One piece of text, ready for /v1/audio/speech: clean, ends with sentence punctuation and a trailing space."""
    text = clean(text)
    if not text:
        return ""
    text = re.sub(r"[,;:–—-]+$", "", text).rstrip() or text
    stripped = text.rstrip("\"'”’)]」』 ")
    if not stripped or stripped[-1] not in _TERMINAL:
        text += "。" if _CJK.search(text[-1:]) else "."
    return text + " "


def sentences(text: str) -> list[str]:
    """A whole text as sentences, each ready for /v1/audio/speech (see for_tiiny)."""
    splitter = SentenceSplitter()
    parts = splitter.add(text) + [splitter.finish()]
    return [s for s in map(for_tiiny, parts) if s]


def pieces(text: str, max_chars: int) -> list[str]:
    """A whole text as few requests as possible: its sentences, each ready for /v1/audio/speech, joined up to
    max_chars characters per request and cut only between sentences."""
    out: list[str] = []
    for sentence in sentences(text):
        if out and len(out[-1]) + len(sentence) <= max_chars:
            out[-1] += sentence
        else:
            out.append(sentence)
    return out


def _cut_long(sentence: str) -> list[str]:
    out = []
    while len(sentence) > MAX_CHARS:
        window = sentence[:MAX_CHARS]
        cut = max(window.rfind(", "), window.rfind("; "), window.rfind("，"))
        if cut < MAX_CHARS // 3:
            cut = window.rfind(" ")
        if cut < MAX_CHARS // 3:
            cut = MAX_CHARS - 1
        out.append(sentence[:cut + 1].strip())
        sentence = sentence[cut + 1:].strip()
    if sentence:
        out.append(sentence)
    return out


class SentenceSplitter:
    """Collects streamed text and hands out complete sentences.

    add() returns the sentences completed by a chunk; finish() returns whatever is left. Very short fragments
    ("Hi.") are kept and joined to the next sentence, so the Tiiny isn't asked for tiny clips with long pauses.
    Text that never ends a sentence is still cut once it gets long.
    """

    def __init__(self, min_chars: int = 12) -> None:
        self.buffer = ""
        self.min_chars = min_chars

    def add(self, chunk: str) -> list[str]:
        self.buffer += chunk or ""
        out: list[str] = []
        start = 0
        pending = ""
        for match in _SENTENCE_END.finditer(self.buffer):
            end = match.end(1) if match.group(1) is not None else (
                match.end(3) if match.group(3) is not None else match.start())
            if match.group(1) is not None and self._is_abbreviation(self.buffer, start, end):
                continue
            pending += self.buffer[start:end]
            start = match.end()
            if len(pending.strip()) >= self.min_chars:
                out += _cut_long(pending.strip())
                pending = ""
            elif pending.strip():
                pending += " "
        self.buffer = pending + self.buffer[start:]
        if len(self.buffer) > MAX_CHARS * 1.5:  # no sentence end in sight: speak what we have so far
            parts = _cut_long(self.buffer.strip())
            out += parts[:-1]
            self.buffer = parts[-1] if parts else ""
        return [s for s in out if clean(s)]

    def finish(self) -> str:
        rest, self.buffer = self.buffer.strip(), ""
        return rest if clean(rest) else ""

    @staticmethod
    def _is_abbreviation(buffer: str, start: int, end: int) -> bool:
        """Whether the full stop ending buffer[start:end] belongs to a word like "Dr.". Only the last two words are
        looked at (within the last 100 characters), so a long text of "Dr. Dr. Dr. ..." can't make this slow."""
        low = max(start, end - 100)
        stripped = buffer[low:end].rstrip()
        if not stripped.endswith("."):
            return False
        words = stripped.split()
        last = words[-1].rstrip(".").lower()
        if last in _ABBREVIATIONS or (len(last) == 1 and last.isalpha()):
            return True
        # "1." at the start of a line or after a colon is a list number, not a sentence.
        first = len(words) == 1 and low == start
        return last.isdigit() and len(last) <= 2 and (first or (len(words) > 1 and words[-2].endswith(":")))
