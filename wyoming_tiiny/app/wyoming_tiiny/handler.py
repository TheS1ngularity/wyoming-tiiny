"""The Wyoming side: answers Home Assistant's Describe, turns recorded speech into text, and text into speech.

Speech to text: Home Assistant streams the satellite's microphone audio (16 kHz mono) between audio-start and
audio-stop. We collect it, send it to the Tiiny as one WAV, and answer with a transcript.

Text to speech: Home Assistant sends the answer either streamed (synthesize-start, synthesize-chunk...,
synthesize-stop) while the conversation agent is still writing it, or at once (synthesize). How it goes to the Tiiny
depends on speak_by:
  * "answer" (default): the whole answer in one request, asked for as a stream, and its audio forwarded as it arrives.
    The Tiiny's voices restart their melody at the start of every request, so one request per answer sounds natural.
    A streamed answer is collected until synthesize-stop. Very long answers go as a few requests, cut between
    sentences.
  * "sentence": each sentence is its own request, spoken as soon as it is complete (how 0.1.x worked).
Either way, long silences in the audio are shortened to max_silence seconds.

While a voice asked for out loud is active (asked_voice.py), every answer is spoken with described_voice_model and
that description, whatever voice Home Assistant asks for.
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
from .asked_voice import AskedVoice
from .audio import SilenceLimiter, without_24_bit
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
MAX_REQUEST_CHARS = 1500  # a longer answer goes as several requests: ~400 characters in one was tested on the device
DESCRIBE_BUDGET = 4.0     # Home Assistant gives a Describe 5 s
CAPS_BUDGET = 3.0         # of which asking the voice models what they offer may take this much at most
# Said once, in the normal voice, instead of the next answer when a voice was asked for that can't be made.
CANT_CHANGE_VOICE = "My current voice model can't change its voice from a description."


@dataclass
class SpeechRequest:
    model: str
    voice: Optional[str] = None
    instruct: Optional[str] = None
    ref_audio: Optional[bytes] = None
    ref_text: Optional[str] = None
    language: Optional[str] = None
    say_instead: Optional[str] = None  # spoken instead of the whole answer


class Reply:
    """One spoken reply to the Wyoming client: audio-start, the audio as it arrives with long silences shortened,
    audio-stop."""

    def __init__(self, handler: AsyncEventHandler, max_silence: float) -> None:
        self.handler = handler
        self.max_silence = max_silence
        self.format: Optional[tuple[int, int, int]] = None
        self.limiter: Optional[SilenceLimiter] = None
        self.first_audio_at = 0.0  # for the log: when the current request's first audio came

    async def audio(self, rate: int, width: int, channels: int, pcm: bytes) -> None:
        self.first_audio_at = self.first_audio_at or time.monotonic()
        if self.format is None:
            await self.handler.write_event(AudioStart(rate=rate, width=width, channels=channels).event())
        if self.format != (rate, width, channels):
            if self.limiter:
                await self._send(self.limiter.flush())
            self.format = (rate, width, channels)
            self.limiter = SilenceLimiter(self.max_silence, rate, width, channels)
        await self._send(self.limiter.feed(pcm))

    async def pause(self, seconds: float) -> None:
        """Silence of our own (sentence_pause), added after the limiter so it is never shortened."""
        if self.format and self.limiter and seconds > 0:
            rate, width, channels = self.format
            await self._send(self.limiter.flush() + bytes(int(rate * seconds) * width * channels))

    async def end(self) -> None:
        if self.limiter:
            await self._send(self.limiter.flush())
        else:  # nothing was said; Home Assistant still expects a start before the stop
            await self.handler.write_event(AudioStart(rate=24000, width=2, channels=1).event())
        await self.handler.write_event(AudioStop().event())

    async def _send(self, pcm: bytes) -> None:
        if not pcm or not self.format:
            return
        rate, width, channels = self.format
        step = SAMPLES_PER_CHUNK * width * channels
        for offset in range(0, len(pcm), step):
            await self.handler.write_event(
                AudioChunk(audio=pcm[offset:offset + step], rate=rate, width=width, channels=channels).event()
            )


class Service:
    """What every connection shares: the settings, one HTTP client to the Tiiny and the voice asked for out loud."""

    def __init__(self, settings: Settings, client: TiinyClient, asked: Optional[AskedVoice] = None) -> None:
        self.settings = settings
        self.client = client
        self.asked = asked or AskedVoice()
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
        """Turn the voice Home Assistant asked for (or the default one) into what /v1/audio/speech needs. A voice asked
        for out loud comes first."""
        s = self.settings
        say_instead = None
        if self.asked.description:
            req = await self._asked_request(voice)
            if req:
                return req
            say_instead = textmod.for_tiiny(CANT_CHANGE_VOICE)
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
        req = SpeechRequest(model=model, language=s.tts_language or None, say_instead=say_instead)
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

    async def _asked_request(self, voice: Optional[SynthesizeVoice]) -> Optional[SpeechRequest]:
        """The request for the voice asked for out loud, or None (and the request forgotten) if it can't be made."""
        s = self.settings
        wanted = s.described_voice_model.strip()
        model = wanted
        if wanted:
            try:
                listed = [m for m in await self.client.models() if m.kind == "tts"]
            except TiinyError:
                listed = None  # can't check now; the request itself will tell whether the Tiiny is there
            if listed is not None:
                model = next((m.id for m in listed if m.is_named(wanted)), "")
        if not model:
            why = (f"{wanted[:100]!r} isn't one of the Tiiny's text-to-speech models" if wanted
                   else '"Model for voices you ask for" is empty')
            _LOGGER.warning("A voice was asked for, but %s. Said so, and went back to the normal voice.", why)
            self.asked.set("")
            return None
        style = s.voice_style.strip()
        _LOGGER.debug("Speaking with %s and the voice asked for, instead of %s", model,
                      str((voice.name or voice.speaker) if voice else "the default voice")[:100])
        return SpeechRequest(model=model, instruct=self.asked.description + (f" {style}" if style else ""),
                             language=s.tts_language or None)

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
        self.splitter = textmod.SentenceSplitter()  # speak_by "sentence"
        self.answer = ""  # speak_by "answer": the streamed answer so far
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
            self.audio += self.converter.convert(without_24_bit(chunk)).audio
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
            self.answer = ""
            self.stream_voice = start.voice
            self.request = None
            self.started_at = time.monotonic()
            self.answer_chars, self.answer_cut = 0, False
            return True
        if SynthesizeChunk.is_type(event.type):
            if not self.streaming:
                return True
            text = self._capped(SynthesizeChunk.from_event(event).text)
            if self._by_sentence:
                for sentence in self.splitter.add(text):  # each sentence spoken as soon as it is complete
                    await self._say([textmod.for_tiiny(sentence)], self.stream_voice, pause_last=True)
            else:
                self.answer += text
            return True
        if SynthesizeStop.is_type(event.type):
            if self.streaming:
                if self._by_sentence:
                    rest = textmod.for_tiiny(self.splitter.finish())
                    await self._say([rest], self.stream_voice, pause_last=True)
                else:
                    await self._say(textmod.pieces(self.answer, MAX_REQUEST_CHARS), self.stream_voice)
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

    @property
    def _by_sentence(self) -> bool:
        return self.service.settings.speak_by == "sentence"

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
        self.request = None
        text = self._capped(synth.text)
        parts = textmod.sentences(text) if self._by_sentence else textmod.pieces(text, MAX_REQUEST_CHARS)
        await self._say(parts, synth.voice, always_reply=True)

    def _capped(self, text: str) -> str:
        """The part of this text that still fits in the answer's MAX_ANSWER_CHARS; one warning when some is dropped."""
        text = text or ""
        room = max(0, MAX_ANSWER_CHARS - self.answer_chars)
        if len(text) > room and not self.answer_cut:
            _LOGGER.warning("The answer is longer than %d characters; the rest isn't spoken", MAX_ANSWER_CHARS)
            self.answer_cut = True
        self.answer_chars += min(len(text), room)
        return text[:room]

    async def _say(self, pieces: list[str], voice: Optional[SynthesizeVoice], pause_last: bool = False,
                   always_reply: bool = False) -> None:
        """Speak these pieces of text (each ready for the Tiiny, one request each) as one reply. With speak_by
        "sentence", sentence_pause seconds of silence follow each piece except the last (unless pause_last)."""
        s = self.service.settings
        pieces = [p for p in pieces if p]
        if pieces and self.request is None:  # the answer's first words: decide how it's spoken
            self.request = await self.service.speech_request(voice)
            if self.request.say_instead:
                pieces = [self.request.say_instead]
        elif self.request and self.request.say_instead:
            pieces = []  # the rest of an answer that was replaced
        if not pieces and not always_reply:
            return
        reply = Reply(self, s.max_silence)
        for i, text in enumerate(pieces):
            req = self.request
            t0, reply.first_audio_at = time.monotonic(), 0.0
            await self.service.client.speak(
                text, req.model, reply.audio, voice=req.voice, instruct=req.instruct, ref_audio=req.ref_audio,
                ref_text=req.ref_text, language=req.language, stream=not self._by_sentence,
            )
            _LOGGER.debug("Spoke %d chars in %.2f s, first audio after %.2f s (%.2f s since the request started): %s",
                          len(text), time.monotonic() - t0, max(0.0, reply.first_audio_at - t0),
                          time.monotonic() - self.started_at, text)
            if self._by_sentence and (pause_last or i < len(pieces) - 1):
                await reply.pause(s.sentence_pause)
        await reply.end()
