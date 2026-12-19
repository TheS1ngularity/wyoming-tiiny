"""The Wyoming side: answers Home Assistant's Describe, turns recorded speech into text, and text into speech.

Speech to text: Home Assistant streams the satellite's microphone audio (16 kHz mono) between audio-start and
audio-stop. We collect it, send it to the Tiiny as one WAV, and answer with a transcript.

Text to speech, two ways:
  * streaming (synthesize-start, synthesize-chunk..., synthesize-stop): Home Assistant forwards the conversation
    agent's answer while it is still being written. Each sentence is spoken as soon as it is complete, so the Voice PE
    starts talking after the first sentence.
  * one-shot (synthesize): the whole text at once, still spoken sentence by sentence.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Optional

from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioChunkConverter, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.event import Event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info, TtsProgram, TtsVoice
from wyoming.server import AsyncEventHandler
from wyoming.tts import Synthesize, SynthesizeChunk, SynthesizeStart, SynthesizeStop, SynthesizeStopped, SynthesizeVoice

from . import __version__, text as textmod, voices
from .client import TiinyClient, TiinyError, to_wav
from .settings import Settings

_LOGGER = logging.getLogger(__name__)

ATTRIBUTION = Attribution(name="Tiiny AI", url="https://tiiny.ai")
STT_RATE, STT_WIDTH, STT_CHANNELS = 16000, 2, 1
MIN_SPEECH_SECONDS = 0.2  # shorter recordings aren't sent to the Tiiny: nobody said anything
SAMPLES_PER_CHUNK = 1024
# The Wyoming port has no password, so what a client sends is bounded:
MAX_SPEECH_SECONDS = 60   # a longer recording is refused (60 s of 16 kHz mono 16-bit is 1.9 MB)
MAX_ANSWER_CHARS = 5000   # the rest of a longer answer isn't spoken
DESCRIBE_BUDGET = 4.0     # Home Assistant gives a Describe 5 s
CAPS_BUDGET = 3.0         # of which asking the voice models what they offer may take this much at most


@dataclass
class SpeechRequest:
    model: str
    voice: Optional[str] = None
    instruct: Optional[str] = None
    ref_audio: Optional[bytes] = None
    ref_text: Optional[str] = None
    language: Optional[str] = None


class Service:
    """What every connection shares: the settings and one HTTP client to the Tiiny."""

    def __init__(self, settings: Settings, client: TiinyClient) -> None:
        self.settings = settings
        self.client = client
        # The last voice list that had real voices: offered again while the Tiiny is away, so the voice picked in
        # Home Assistant doesn't vanish from its list during a restart.
        self._last_choices: list[voices.VoiceChoice] = []

    async def _models(self):
        try:
            return await self.client.models()
        except TiinyError as err:
            _LOGGER.warning("%s", err)
            return []

    async def voice_choices(self, models=None, budget: float = CAPS_BUDGET) -> list[voices.VoiceChoice]:
        s = self.settings
        models = await self._models() if models is None else models
        tts = [m for m in models if m.kind == "tts"]
        caps: dict = {}
        try:
            async with asyncio.timeout(max(0.0, budget)):  # all models together, not each one
                for m in tts:
                    if m.loaded:
                        caps[m.id] = await self.client.capabilities(m.id)
        except TimeoutError:
            _LOGGER.warning("The Tiiny didn't say in time which voices its models have; using the known lists")
        out: list[voices.VoiceChoice] = []
        for m in tts:
            out += [voices.VoiceChoice(m.id, spk)
                    for spk in voices.speakers_for(m, caps.get(m.id), s.has_clone, s.has_design)]
        if out:
            self._last_choices = out
        return out or self._last_choices

    async def info(self) -> Info:
        s = self.settings
        t0 = time.monotonic()
        models = await self._models()  # one request per Describe: Home Assistant allows it 5 s
        asr_models = [m for m in models if m.kind == "asr"]
        asr = [
            AsrModel(name=m.id, description=f"{m.short}{'' if m.loaded else ' (not loaded)'}", attribution=ATTRIBUTION,
                     installed=True, version=None, languages=s.languages)
            for m in asr_models
        ] or [AsrModel(name="auto", description="Any loaded speech-recognition model", attribution=ATTRIBUTION,
                       installed=True, version=None, languages=s.languages)]
        budget = min(CAPS_BUDGET, DESCRIBE_BUDGET - (time.monotonic() - t0))
        choices = await self.voice_choices(models, budget) or [voices.VoiceChoice("auto", voices.DEFAULT)]
        tts_voices = [
            TtsVoice(name=c.name, description=c.description, attribution=ATTRIBUTION, installed=True, version=None,
                     languages=s.languages)
            for c in choices
        ]
        return Info(
            asr=[AsrProgram(name="tiiny-stt", description="Speech to text on a Tiiny AI device",
                            attribution=ATTRIBUTION, installed=True, version=__version__, models=asr)],
            tts=[TtsProgram(name="tiiny-tts", description="Text to speech on a Tiiny AI device",
                            attribution=ATTRIBUTION, installed=True, version=__version__, voices=tts_voices,
                            supports_synthesize_streaming=True)],
        )

    async def speech_request(self, voice: Optional[SynthesizeVoice]) -> SpeechRequest:
        """Turn the voice Home Assistant asked for (or the default one) into what /v1/audio/speech needs."""
        s = self.settings
        name = voice.name if voice else None
        speaker = voice.speaker if voice else None
        if not name and not speaker:
            name = s.default_voice or None
        model, spk = voices.parse(name, speaker, "")
        if model.lower() not in ("", "auto", "default") and not await self._may_use(model):
            _LOGGER.warning("The voice names %r, which isn't one of the Tiiny's text-to-speech models; using the "
                            "default model", model[:100])
            model = ""
        if model.lower() in ("", "auto", "default"):
            model = (await self.client.pick("tts", s.tts_model)).id  # only looked up when it's needed
        if not spk:
            mine = [c for c in await self.voice_choices() if c.model == model]
            preferred = [c for c in mine if c.speaker == voices.CLONE] or [c for c in mine if c.speaker == voices.DESIGN]
            spk = (preferred or mine or [voices.VoiceChoice(model, voices.DEFAULT)])[0].speaker
        req = SpeechRequest(model=model, language=s.tts_language or None)
        style = s.voice_style.strip() or None
        if spk == voices.CLONE:
            if not s.has_clone:
                raise TiinyError("The cloned voice needs a recording and its transcript in this app's settings.")
            req.ref_audio, req.ref_text, req.instruct = s.clone_wav, s.clone_text.strip(), style
        elif spk == voices.DESIGN:
            if not s.has_design:
                raise TiinyError("The described voice needs a voice description in this app's settings.")
            req.instruct = s.voice_description.strip() + (f" {style}" if style else "")
        elif spk != voices.DEFAULT:
            req.voice = spk
        return req

    async def _may_use(self, model: str) -> bool:
        """A model named by a Wyoming client (anyone on the network) is used only if it is the configured voice model
        or a text-to-speech model in the Tiiny's list, never a chat model or an invented name."""
        configured = self.settings.tts_model
        if configured.lower() not in ("auto", "default") and (
                model == configured or model.split("/")[-1].lower() == configured.split("/")[-1].lower()):
            return True
        try:
            listed = await self.client.models()
        except TiinyError:
            return False
        return any(m.kind == "tts" and model in (m.id, m.short) for m in listed)


class TiinyEventHandler(AsyncEventHandler):
    def __init__(self, service: Service, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.service = service
        # speech to text
        self.language: Optional[str] = None
        self.audio = bytearray()
        self.converter = AudioChunkConverter(rate=STT_RATE, width=STT_WIDTH, channels=STT_CHANNELS)
        # text to speech
        self.streaming = False
        self.splitter = textmod.SentenceSplitter()
        self.request: Optional[SpeechRequest] = None
        self.stream_voice: Optional[SynthesizeVoice] = None
        self.started_at = 0.0
        self.answer_chars = 0  # characters of the current answer taken so far (MAX_ANSWER_CHARS)
        self.answer_cut = False

    async def handle_event(self, event: Event) -> bool:
        if Describe.is_type(event.type):
            await self.write_event((await self.service.info()).event())
            return True
        try:
            return await self._handle(event)
        except TiinyError as err:
            # Tell Home Assistant and end this connection. Staying open would let the "synthesize" event Home
            # Assistant sends at the end of a stream speak the whole answer again after the error.
            _LOGGER.error("%s", err)
            await self.write_event(Error(text=str(err), code="tiiny").event())
            return False
        except Exception as err:  # noqa: BLE001 - tell Home Assistant, then let the server log it
            await self.write_event(Error(text=str(err), code=err.__class__.__name__).event())
            raise

    async def _handle(self, event: Event) -> bool:
        # -- speech to text ------------------------------------------------------------------------------------------
        if Transcribe.is_type(event.type):
            self.language = Transcribe.from_event(event).language
            return True
        if AudioStart.is_type(event.type):
            self.audio = bytearray()
            self.started_at = time.monotonic()
            return True
        if AudioChunk.is_type(event.type):
            chunk = AudioChunk.from_event(event)
            # Checked before converting: a made-up rate would make the conversion huge.
            if not (8000 <= chunk.rate <= 48000 and 1 <= chunk.width <= 4 and 1 <= chunk.channels <= 2):
                self.audio = bytearray()
                raise TiinyError(f"Unsupported audio: {chunk.rate} Hz, {chunk.width} bytes per sample, "
                                 f"{chunk.channels} channels.")
            self.audio += self.converter.convert(chunk).audio
            if len(self.audio) > MAX_SPEECH_SECONDS * STT_RATE * STT_WIDTH * STT_CHANNELS:
                self.audio = bytearray()
                raise TiinyError(f"The recording is longer than {MAX_SPEECH_SECONDS} seconds, so it wasn't sent.")
            return True
        if AudioStop.is_type(event.type):
            await self._transcribe()
            return True

        # -- text to speech ------------------------------------------------------------------------------------------
        if SynthesizeStart.is_type(event.type):
            start = SynthesizeStart.from_event(event)
            self.streaming = True
            self.splitter = textmod.SentenceSplitter()
            self.stream_voice = start.voice
            self.request = None
            self.started_at = time.monotonic()
            self.answer_chars, self.answer_cut = 0, False
            return True
        if SynthesizeChunk.is_type(event.type):
            if not self.streaming:
                return True
            for sentence in self.splitter.add(self._capped(SynthesizeChunk.from_event(event).text)):
                await self._speak(sentence, self.stream_voice, send_start=True, send_stop=True)
            return True
        if SynthesizeStop.is_type(event.type):
            if self.streaming:
                rest = self.splitter.finish()
                if rest:
                    await self._speak(rest, self.stream_voice, send_start=True, send_stop=True)
                self.streaming = False
                _LOGGER.debug("Stream spoken in %.2f s", time.monotonic() - self.started_at)
            await self.write_event(SynthesizeStopped().event())
            return True
        if Synthesize.is_type(event.type):
            if self.streaming:
                return True  # sent alongside a stream for older servers; the stream has the text
            await self._synthesize_all(Synthesize.from_event(event))
            return True
        return True

    async def _transcribe(self) -> None:
        s = self.service.settings
        pcm, self.audio = bytes(self.audio), bytearray()
        seconds = len(pcm) / (STT_RATE * STT_WIDTH * STT_CHANNELS)
        if seconds < MIN_SPEECH_SECONDS:
            _LOGGER.debug("Only %.2f s of audio: nothing to transcribe", seconds)
            await self.write_event(Transcript(text="", language=self.language).event())
            return
        model = await self.service.client.pick("asr", s.stt_model)
        t0 = time.monotonic()
        text = await self.service.client.transcribe(to_wav(pcm), model.id, s.stt_language or self.language)
        _LOGGER.info("Transcribed %.1f s of audio in %.2f s on %s", seconds, time.monotonic() - t0, model.short)
        _LOGGER.debug("Heard: %s", text)
        await self.write_event(Transcript(text=text, language=self.language).event())

    async def _synthesize_all(self, synth: Synthesize) -> None:
        self.started_at = time.monotonic()
        self.answer_chars, self.answer_cut = 0, False
        splitter = textmod.SentenceSplitter()
        sentences = splitter.add(self._capped(synth.text))
        rest = splitter.finish()
        if rest:
            sentences.append(rest)
        if not sentences:
            await self.write_event(AudioStart(rate=24000, width=2, channels=1).event())
            await self.write_event(AudioStop().event())
            return
        self.request = None
        for i, sentence in enumerate(sentences):
            await self._speak(sentence, synth.voice, send_start=(i == 0), send_stop=(i == len(sentences) - 1),
                              pause=(i < len(sentences) - 1))

    def _capped(self, text: str) -> str:
        """The part of this text that still fits in the answer's MAX_ANSWER_CHARS; one warning when some is dropped."""
        text = text or ""
        room = max(0, MAX_ANSWER_CHARS - self.answer_chars)
        if len(text) > room and not self.answer_cut:
            _LOGGER.warning("The answer is longer than %d characters; the rest isn't spoken", MAX_ANSWER_CHARS)
            self.answer_cut = True
        self.answer_chars += min(len(text), room)
        return text[:room]

    async def _speak(self, sentence: str, voice: Optional[SynthesizeVoice], send_start: bool, send_stop: bool,
                     pause: bool = True) -> None:
        text = textmod.for_tiiny(sentence)
        if not text:
            return
        if self.request is None:
            self.request = await self.service.speech_request(voice)
        req = self.request
        t0 = time.monotonic()
        rate, width, channels, pcm = await self.service.client.speak(
            text, req.model, voice=req.voice, instruct=req.instruct, ref_audio=req.ref_audio, ref_text=req.ref_text,
            language=req.language,
        )
        _LOGGER.debug("Spoke %d chars in %.2f s (%.2f s since the request started): %s", len(text),
                      time.monotonic() - t0, time.monotonic() - self.started_at, text)
        if pause and self.service.settings.sentence_pause > 0:
            pcm += bytes(int(rate * self.service.settings.sentence_pause) * width * channels)
        if send_start:
            await self.write_event(AudioStart(rate=rate, width=width, channels=channels).event())
        step = SAMPLES_PER_CHUNK * width * channels
        for offset in range(0, len(pcm), step):
            await self.write_event(
                AudioChunk(audio=pcm[offset:offset + step], rate=rate, width=width, channels=channels).event()
            )
        if send_stop:
            await self.write_event(AudioStop().event())
