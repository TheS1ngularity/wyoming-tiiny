"""Talking to the Tiiny over HTTP: the model list, speech to text and text to speech.

It works with either of two addresses:
  * the gateway of the Tiiny Control Panel (recommended): it checks an app key with the "audio" scope, loads models
    when they're needed and unlocks the Tiiny after a restart. From another Home Assistant app it is
    http://172.30.32.1:8766.
  * the Tiiny itself (http://<tiiny address>, port 80) with the key TiinyOS shows. The device never loads a model by
    itself, so the speech models have to be loaded already.

Known device behaviour this file deals with (see the project README for sources):
  * one request at a time per model; a model that has just reported "running" can answer "xh2a backend fail" for a
    few seconds, and voice models answered random 500s up to TiinyOS 0.1.39. Speech is retried a couple of times.
  * some speech-recognition models (Parakeet) refuse a language hint with 400 "... use language=auto".
  * a 200 with an empty or broken WAV happened too, so the audio itself is checked, not just the status.
"""

from __future__ import annotations

import asyncio
import collections
import base64
import io
import logging
import re
import time
import wave
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

_LOGGER = logging.getLogger(__name__)

# The device's model "type" values, matched the same way as the Tiiny Control Panel's gateway does.
_ASR_TYPE = re.compile(r"^asr$|speech recognition|speech-to-text", re.I)
_TTS_TYPE = re.compile(r"text-to-speech|tts", re.I)
# When a model has no "type" (the device's own /v1/models), guess from its name.
_ASR_NAME = re.compile(r"asr|whisper|parakeet|sensevoice|paraformer|funasr|stt", re.I)
_TTS_NAME = re.compile(r"tts|kokoro|supertonic|vibevoice|voxcpm|omnivoice|cosyvoice|voice", re.I)

RETRY_DELAYS = (1.5, 4.0)  # seconds before the 2nd and 3rd attempt
MODELS_TIMEOUT = 3.0        # Home Assistant gives a Describe 5 s, and it lists the models
MODELS_RETRY_AFTER = 10.0   # after a failed model list, don't ask again for this long
REQUEST_TIMEOUT = 45.0      # one transcription or one sentence of speech
DEADLINE = 60.0             # all attempts together; a voice answer later than this is useless
QUEUE_TIMEOUT = 60.0        # waiting for our turn on a model; with DEADLINE the most one request can take

BAD_KEY_MESSAGE = ("The API key contains characters a key can't have (spaces, line breaks or non-English letters). "
                   "Copy it again.")
_KEY_OK = re.compile(r"[\x21-\x7e]+")  # printable ASCII: anything else can't go in an HTTP header
_BEARER = re.compile(r"bearer\s+[^\s'\"]*", re.I)
_USERINFO = re.compile(r"//[^/\s]*@")


def redact_url(url: str) -> str:
    """The address without a user:password@ part, for the log."""
    return _USERINFO.sub("//", url, count=1)


class TiinyError(Exception):
    """Something the Tiiny (or the gateway) refused or failed at, in words a person can act on."""


@dataclass
class Model:
    id: str
    kind: str  # "asr", "tts" or "" (anything else)
    loaded: bool = True
    raw: dict = field(default_factory=dict)

    @property
    def short(self) -> str:
        return self.id.split("/")[-1]


def kind_of(item: dict) -> str:
    kind = str(item.get("type") or "")
    if kind:
        if _ASR_TYPE.search(kind):
            return "asr"
        if _TTS_TYPE.search(kind):
            return "tts"
        return ""
    name = str(item.get("id") or "")
    if _ASR_NAME.search(name):
        return "asr"
    if _TTS_NAME.search(name):
        return "tts"
    return ""


def wav_info(data: bytes) -> tuple[int, int, int, bytes]:
    """(rate, sample width, channels, PCM frames) of a WAV file, or TiinyError if it isn't one."""
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise TiinyError("The Tiiny answered with something that isn't a WAV file.")
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            rate, width, channels = wav.getframerate(), wav.getsampwidth(), wav.getnchannels()
            frames = wav.readframes(wav.getnframes())
    except (wave.Error, EOFError) as err:
        raise TiinyError(f"The Tiiny's WAV file couldn't be read: {err}") from err
    if not frames:
        # A streaming-style header says 0 bytes of data: take what follows the "data" chunk header instead.
        pos = data.find(b"data", 12)
        if pos >= 0:
            frames = data[pos + 8:]
            frames = frames[: len(frames) - len(frames) % max(1, width * channels)]
    return rate, width, channels, frames


def to_wav(pcm: bytes, rate: int = 16000, width: int = 2, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return buf.getvalue()


def _message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text.strip()[:300] or resp.reason_phrase
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)
        return str(err or data.get("detail") or data.get("message") or data)[:300]
    return str(data)[:300]


class TiinyClient:
    def __init__(self, base_url: str, api_key: str = "", app_name: str = "Wyoming Tiiny") -> None:
        self.base_url = base_url.strip().rstrip("/")
        if self.base_url.endswith("/v1"):
            self.base_url = self.base_url[:-3]
        api_key = (api_key or "").strip()
        if api_key and not _KEY_OK.fullmatch(api_key):
            _LOGGER.error(BAD_KEY_MESSAGE)  # never the key itself; the request then goes without one
            api_key = ""
        self._key = api_key
        headers = {"User-Agent": f"wyoming-tiiny ({app_name})"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._http = httpx.AsyncClient(base_url=self.base_url, headers=headers, timeout=REQUEST_TIMEOUT)
        self._models: list[Model] = []
        self._models_at = 0.0
        self._models_failed_at = -1e9
        self._models_error = ""
        self._caps: dict[str, Optional[dict]] = {}
        self._caps_failed: dict[str, float] = {}  # model -> when /v1/capabilities last failed or hung
        self._auto_language: set[str] = set()  # ASR models that refuse a language hint
        self._bad_voices: set[tuple[str, str]] = set()  # (model, speaker) the model said it doesn't have
        # The Tiiny answers one request at a time per model: queue ours instead of colliding (two satellites at once).
        self._locks: dict[str, asyncio.Lock] = collections.defaultdict(asyncio.Lock)

    async def close(self) -> None:
        await self._http.aclose()

    # -- models ------------------------------------------------------------------------------------------------------
    async def models(self, max_age: float = 30.0) -> list[Model]:
        """The speech models the Tiiny offers, newest list at most max_age seconds old. Keeps the last good list when
        the Tiiny can't be reached (it may be restarting), so Home Assistant still sees the voices. After a failure it
        doesn't ask again for a few seconds, so a hung Tiiny can't make every request wait."""
        now = time.monotonic()
        if self._models and now - self._models_at < max_age:
            return self._models
        if now - self._models_failed_at < MODELS_RETRY_AFTER:
            if self._models:
                return self._models
            raise TiinyError(self._models_error)
        try:
            resp = await self._http.get("/v1/models", timeout=MODELS_TIMEOUT)
            self._check(resp, "list the models")
            items = resp.json().get("data") or []
        except (httpx.HTTPError, TiinyError, ValueError, AttributeError) as err:
            self._models_failed_at = time.monotonic()
            self._models_error = f"Couldn't list the Tiiny's models: {_describe(err, self._key)}"
            if self._models:
                _LOGGER.warning("%s; using the last list", self._models_error)
                return self._models
            raise TiinyError(self._models_error) from err
        self._models = [
            Model(id=str(m["id"]), kind=kind_of(m), loaded=bool(m.get("loaded", True)), raw=m)
            for m in items
            if isinstance(m, dict) and m.get("id")
        ]
        self._models_at = time.monotonic()
        return self._models

    async def pick(self, kind: str, wanted: str = "auto") -> Model:
        """The model to use for kind ("asr"/"tts"): the one asked for (id or short name), else a loaded one."""
        if wanted and wanted.lower() not in ("auto", "default"):
            try:
                models = [m for m in await self.models() if m.kind == kind]
            except TiinyError:
                models = []  # the request itself will tell whether the Tiiny is there
            for m in models:
                if wanted in (m.id, m.short) or wanted.lower() == m.short.lower():
                    return m
            # Not listed (yet): let the gateway find it, it knows short names and may load it.
            return Model(id=wanted, kind=kind, loaded=False)
        models = [m for m in await self.models() if m.kind == kind]
        if not models:
            what = "speech-recognition" if kind == "asr" else "text-to-speech"
            raise TiinyError(f"The Tiiny has no {what} model. Download one in the Tiiny Model Store and load it.")
        return next((m for m in models if m.loaded), models[0])

    async def capabilities(self, model: str) -> Optional[dict]:
        """What a loaded voice model offers (built-in speakers, cloning, ...), or None when the address doesn't answer
        this (the Control Panel's gateway doesn't forward it). Asked once per model; after a failure, a hang or a
        cancelled request, not again for MODELS_RETRY_AFTER seconds."""
        if model in self._caps:
            return self._caps[model]
        if time.monotonic() - self._caps_failed.get(model, -1e9) < MODELS_RETRY_AFTER:
            return None
        self._caps_failed[model] = time.monotonic()  # cleared below once it answers; stays if cancelled mid-request
        try:
            resp = await self._http.get("/v1/capabilities", params={"model": model}, timeout=MODELS_TIMEOUT)
            data = resp.json() if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None
        if isinstance(data, dict):
            self._caps[model] = data
        elif resp.status_code in (400, 404, 405):  # no such route here: don't ask on every Describe
            self._caps[model] = None
        else:
            return None  # a 5xx or the like: remembered as a failure
        self._caps_failed.pop(model, None)
        return self._caps[model]

    def _lock(self, model: str) -> asyncio.Lock:
        """The queue for one model. "Qwen/Qwen3-ASR-1.7B" and "qwen3-asr-1.7b" are the same model."""
        return self._locks[model.split("/")[-1].lower()]

    async def _within_limit(self, what: str, model: str, work) -> Any:
        """Our turn on the model, then the attempts, all within QUEUE_TIMEOUT + DEADLINE seconds."""
        limit = QUEUE_TIMEOUT + DEADLINE
        try:
            async with asyncio.timeout(limit):
                async with self._lock(model):
                    return await work()
        except TimeoutError as err:
            raise TiinyError(f"The Tiiny took too long to {what} (no answer within {limit:.0f} s).") from err

    # -- speech to text ----------------------------------------------------------------------------------------------
    async def transcribe(self, wav: bytes, model: str, language: Optional[str] = None) -> str:
        return await self._within_limit("transcribe", model, lambda: self._transcribe(wav, model, language))

    async def _transcribe(self, wav: bytes, model: str, language: Optional[str]) -> str:
        lang = None if model in self._auto_language else (language or None)
        deadline = time.monotonic() + DEADLINE
        failures, last = 0, "no answer"
        while True:
            data = {"model": model, "response_format": "json"}
            if lang:
                data["language"] = lang
            try:
                resp = await self._http.post("/v1/audio/transcriptions", data=data,
                                             files={"file": ("speech.wav", wav, "audio/wav")}, timeout=self._left(deadline))
            except httpx.TimeoutException as err:
                raise TiinyError(f"The Tiiny took too long to transcribe ({_describe(err, self._key)}).") from err
            except httpx.HTTPError as err:
                last = _describe(err, self._key)
            else:
                if resp.status_code == 400 and lang and "language" in _message(resp).lower():
                    _LOGGER.info("%s refuses a language hint; sending none from now on", model)
                    self._auto_language.add(model)
                    lang = None
                    continue  # not a failure: ask again at once
                if not self._retryable(resp):
                    self._check(resp, "transcribe")
                    return self._text_of(resp)
                last = f"{resp.status_code} {_message(resp)}"
            failures += 1
            if failures > len(RETRY_DELAYS) or time.monotonic() + RETRY_DELAYS[failures - 1] >= deadline:
                raise TiinyError(f"The Tiiny couldn't transcribe this ({last}).")
            _LOGGER.warning("Transcription failed (%s), trying again", last)
            await asyncio.sleep(RETRY_DELAYS[failures - 1])

    @staticmethod
    def _text_of(resp: httpx.Response) -> str:
        try:
            data = resp.json()
        except ValueError:
            return resp.text.strip()
        if isinstance(data, dict):
            return str(data.get("text") or "").strip()
        return str(data).strip()

    # -- text to speech ----------------------------------------------------------------------------------------------
    async def speak(
        self,
        text: str,
        model: str,
        voice: Optional[str] = None,
        instruct: Optional[str] = None,
        ref_audio: Optional[bytes] = None,
        ref_text: Optional[str] = None,
        language: Optional[str] = None,
    ) -> tuple[int, int, int, bytes]:
        """Speak one piece of text. Returns (rate, width, channels, pcm)."""
        body: dict[str, Any] = {"model": model, "input": text, "response_format": "wav"}
        if voice and (model, voice) not in self._bad_voices:
            body["voice"] = voice
        if instruct:
            body["instruct"] = instruct
        if ref_audio:
            body["ref_audio"] = base64.b64encode(ref_audio).decode()
            body["ref_text"] = ref_text or ""
        if language:
            body["language"] = language
        return await self._within_limit("speak", model, lambda: self._speak(body, text))

    async def _speak(self, body: dict, text: str) -> tuple[int, int, int, bytes]:
        model = body["model"]
        deadline = time.monotonic() + DEADLINE
        failures, last = 0, "no answer"
        while True:
            try:
                resp = await self._http.post("/v1/audio/speech", json=body, timeout=self._left(deadline))
            except httpx.TimeoutException as err:
                raise TiinyError(f"The Tiiny took too long to speak ({_describe(err, self._key)}).") from err
            except httpx.HTTPError as err:
                last = _describe(err, self._key)
            else:
                if resp.status_code == 200:
                    try:
                        rate, width, channels, pcm = wav_info(resp.content)
                    except TiinyError as err:
                        last = str(err)
                    else:
                        seconds = len(pcm) / max(1, rate * width * channels)
                        # Up to 0.1.39 a 200 could carry (almost) no speech. ~0.08 s per word is far below any voice.
                        if seconds >= 0.08 * len(text.split()):
                            return rate, width, channels, pcm
                        last = f"only {seconds:.2f} s of audio for {len(text.split())} words"
                elif resp.status_code == 400 and "voice" in body and re.search(r"speaker|voice", _message(resp), re.I):
                    # A speaker this model doesn't have (0.1.60+ answers 400): use the model's own voice from now on.
                    _LOGGER.warning("%s has no speaker %r (%s); using its default voice", model, body["voice"],
                                    _message(resp))
                    self._bad_voices.add((model, body.pop("voice")))
                    continue  # not a failure: ask again at once
                elif not self._retryable(resp):
                    self._check(resp, "speak")
                else:
                    last = f"{resp.status_code} {_message(resp)}"
            failures += 1
            if failures > len(RETRY_DELAYS) or time.monotonic() + RETRY_DELAYS[failures - 1] >= deadline:
                raise TiinyError(f"The Tiiny couldn't speak this ({last}).")
            _LOGGER.warning("Speech failed (%s), trying again", last)
            await asyncio.sleep(RETRY_DELAYS[failures - 1])

    # -- helpers -----------------------------------------------------------------------------------------------------
    @staticmethod
    def _left(deadline: float) -> float:
        return max(1.0, min(REQUEST_TIMEOUT, deadline - time.monotonic()))

    @staticmethod
    def _retryable(resp: httpx.Response) -> bool:
        return resp.status_code >= 500 or resp.status_code in (408, 409, 425, 429)

    @staticmethod
    def _check(resp: httpx.Response, what: str) -> None:
        if 200 <= resp.status_code < 300:
            return
        msg = _message(resp)
        if resp.status_code == 401:
            raise TiinyError(f"The Tiiny refused the API key ({msg}). Check the key in this app's settings.")
        if resp.status_code == 404 and "not loaded" in msg.lower():
            raise TiinyError(f"{msg} Load it on the Tiiny, or use the Tiiny Control Panel's gateway, which loads it.")
        raise TiinyError(f"Couldn't {what}: {resp.status_code} {msg}")


def _describe(err: Exception, secret: str = "") -> str:
    """An exception as text (httpx timeouts have an empty message), with the API key, any "Bearer ..." value and any
    user:password@ in an address replaced: an HTTP library may quote a header or the URL in its error."""
    text = str(err) or err.__class__.__name__
    if secret:
        text = text.replace(secret, "***")
    return _USERINFO.sub("//***@", _BEARER.sub("Bearer ***", text))
