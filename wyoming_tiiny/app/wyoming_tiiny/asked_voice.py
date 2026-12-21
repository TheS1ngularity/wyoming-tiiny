"""A voice asked for out loud: "change your voice to a calm, deep voice" said to a Home Assistant voice assistant.

The chat model calls a Home Assistant script, and the script sends {"voice": "<how the voice should sound>"} to this
app's standard input with the hassio.app_stdin action (config.yaml has "stdin: true"). From the next answer on, the
app speaks with the described_voice_model setting and that description, whatever voice Home Assistant asks for. An
empty description (or null) goes back to the normal voice. The description is kept in a small file next to
options.json, so it survives a restart.

The standard input needs no port, no extra permission and no change to Home Assistant's configuration. How the
Supervisor frames what it writes isn't documented, so whole JSON values are taken from a small buffer as they
complete, whatever is (or isn't) between them.

The description comes from a chat model, so it is untrusted: it is only ever sent as the "instruct" field, and logged
in full only at debug level.
"""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any, Optional

_LOGGER = logging.getLogger(__name__)

STATE_FILE = Path("/data/asked_voice.json")  # next to options.json: Home Assistant keeps /data across restarts
MAX_DESCRIPTION_CHARS = 500  # a longer one is refused, not cut: half a description is a different voice
MAX_BUFFER_CHARS = 4096      # input that hasn't become a whole message within this much is dropped
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SHAPE = 'it must look like {"voice": "<description>"}'


def clean(description: str) -> str:
    """The description on one line: control characters and line breaks become spaces, runs of spaces one space."""
    return " ".join(_CONTROL.sub(" ", description).split())


class AskedVoice:
    """The description asked for ("" = the normal voice), shared by every connection. With a path, kept in that file
    across restarts; without one (or when the file can't be written) only until the app stops."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path
        self.description = ""
        self._save_failed = False
        if path:
            self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            data = None
        voice = data.get("voice") if isinstance(data, dict) else None
        if not isinstance(voice, str) or len(clean(voice)) > MAX_DESCRIPTION_CHARS:
            _LOGGER.warning("Ignoring %s: it can't be read. Using the normal voice.", self.path)
            return
        self.description = clean(voice)
        if self.description:
            _LOGGER.info("Speaking with the voice asked for out loud (%d characters)", len(self.description))

    def set(self, description: str) -> None:
        self.description = description
        if not self.path:
            return
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:  # written beside it, then renamed: a crash never leaves half a file
            tmp.write_text(json.dumps({"voice": description}), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as err:
            if not self._save_failed:
                _LOGGER.warning("Couldn't save the voice asked for (%s); it is kept until the app stops", err)
            self._save_failed = True


class InputReader:
    """Takes what arrives on the standard input, in pieces of any size, and acts on each whole message."""

    def __init__(self, asked: AskedVoice) -> None:
        self.asked = asked
        self._text = ""
        self._utf8 = codecs.getincrementaldecoder("utf-8")("replace")  # a character may be split between pieces
        self._json = json.JSONDecoder()

    def feed(self, data: bytes) -> None:
        self._text += self._utf8.decode(data)
        while self._text.strip():
            self._text = self._text.lstrip()
            window = self._text[:MAX_BUFFER_CHARS]  # no message is longer, so garbage costs little to look at
            try:
                value, end = self._json.raw_decode(window)
            except (ValueError, RecursionError):
                skip = self._junk(window)
                if skip is None:
                    break  # maybe the start of a message: wait for the rest
                _LOGGER.warning("Dropped %d characters on the standard input that weren't a message (%s)", skip, _SHAPE)
                self._text = self._text[skip:]
                continue
            self._text = self._text[end:]
            self._handle(value)
        if len(self._text) > MAX_BUFFER_CHARS:
            _LOGGER.warning("Dropped %d characters on the standard input that didn't become a message", len(self._text))
            self._text = ""

    def _junk(self, text: str) -> Optional[int]:
        """How much of the text (which doesn't start with a whole JSON value) is junk, or None if it may still be the
        start of a message. Junk is anything that can't start an object, or an object that can't be read when a
        readable one follows it."""
        start = text.find("{", 1)
        if not text.startswith("{"):
            return len(text) if start < 0 else start
        while start > 0:
            try:
                self._json.raw_decode(text, start)
                return start
            except (ValueError, RecursionError):
                start = text.find("{", start + 1)
        return None

    def _handle(self, value: Any) -> None:
        if not isinstance(value, dict) or "voice" not in value:
            _LOGGER.warning("Ignored a message on the standard input: %s", _SHAPE)
            return
        voice = value["voice"]
        if voice is not None and not isinstance(voice, str):
            _LOGGER.warning('Ignored a message on the standard input: "voice" must be text')
            return
        description = clean(voice or "")
        if len(description) > MAX_DESCRIPTION_CHARS:
            _LOGGER.warning("Ignored a voice description of %d characters: at most %d are allowed. The voice wasn't "
                            "changed.", len(description), MAX_DESCRIPTION_CHARS)
            return
        self.asked.set(description)
        if description:
            _LOGGER.info("A voice was asked for (%d characters): used from the next answer on", len(description))
            _LOGGER.debug("Voice asked for: %s", description)
        else:
            _LOGGER.info("Back to the normal voice from the next answer on")


def read_stdin(reader: InputReader) -> None:
    """Feed the app's standard input to reader, from the running event loop. The reading happens in a daemon thread:
    a read that waits never holds up the event loop, and doesn't keep the app from stopping. Ends quietly at the end
    of the input, or at once when there is none (plain Docker without -i gives /dev/null)."""
    loop = asyncio.get_running_loop()
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return  # no standard input at all

    def run() -> None:
        while True:
            try:
                data = os.read(fd, 4096)
            except OSError:
                data = b""
            if not data:
                _LOGGER.debug("The standard input has ended")
                return
            try:
                loop.call_soon_threadsafe(reader.feed, data)
            except RuntimeError:  # the event loop has closed: the app is stopping
                return

    threading.Thread(target=run, name="stdin", daemon=True).start()
