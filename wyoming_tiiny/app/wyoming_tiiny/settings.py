"""Settings, from the Home Assistant app's options (/data/options.json), environment variables or command-line flags.

Precedence: command-line flag > environment variable > options.json > default. Docker users set environment variables
(TIINY_URL, TIINY_API_KEY, ...); the Home Assistant app writes options.json from its Configuration tab.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from wyoming.audio import AudioChunk, AudioChunkConverter

from .audio import without_24_bit

_LOGGER = logging.getLogger(__name__)

OPTIONS_FILE = Path("/data/options.json")
# Where a Home Assistant app sees its own folder under /addon_configs (map: addon_config).
APP_CONFIG_DIR = Path("/config")
DEFAULT_LANGUAGES = ["en"]
SPEAK_BY = ("answer", "sentence")  # the first is the default


@dataclass
class Settings:
    tiiny_url: str = "http://172.30.32.1:8766"
    api_key: str = field(default="", repr=False)  # never in a log line or a traceback
    uri: str = "tcp://0.0.0.0:10300"
    stt_model: str = "auto"
    stt_language: str = ""
    tts_model: str = "auto"
    default_voice: str = ""
    voice_style: str = ""
    voice_description: str = ""
    described_voice_model: str = ""  # for voices asked for out loud (asked_voice.py); empty = that is off
    clone_audio: str = ""
    clone_text: str = ""
    tts_language: str = ""
    languages: list[str] = field(default_factory=lambda: list(DEFAULT_LANGUAGES))
    speak_by: str = "answer"  # "answer": the whole answer in one request; "sentence": one request per sentence
    max_silence: float = 0.5  # longer silences in the speech are shortened to this; 0 = off
    sentence_pause: float = 0.15  # only with speak_by "sentence"
    log_level: str = "info"
    clone_wav: Optional[bytes] = field(default=None, repr=False)  # the clip itself, read at start

    @property
    def has_clone(self) -> bool:
        return bool(self.clone_wav and self.clone_text.strip())

    @property
    def has_design(self) -> bool:
        return bool(self.voice_description.strip())


# name -> (environment variable, type)
_FIELDS = {
    "tiiny_url": ("TIINY_URL", str),
    "api_key": ("TIINY_API_KEY", str),
    "uri": ("WYOMING_URI", str),
    "stt_model": ("STT_MODEL", str),
    "stt_language": ("STT_LANGUAGE", str),
    "tts_model": ("TTS_MODEL", str),
    "default_voice": ("DEFAULT_VOICE", str),
    "voice_style": ("VOICE_STYLE", str),
    "voice_description": ("VOICE_DESCRIPTION", str),
    "described_voice_model": ("DESCRIBED_VOICE_MODEL", str),
    "clone_audio": ("CLONE_AUDIO", str),
    "clone_text": ("CLONE_TEXT", str),
    "tts_language": ("TTS_LANGUAGE", str),
    "languages": ("LANGUAGES", list),
    "speak_by": ("SPEAK_BY", str),
    "max_silence": ("MAX_SILENCE", float),
    "sentence_pause": ("SENTENCE_PAUSE", float),
    "log_level": ("LOG_LEVEL", str),
}


def _convert(value, kind):
    if kind is list:
        if isinstance(value, str):
            return [v for v in value.replace(",", " ").split() if v]
        return [str(v) for v in value or []]
    if kind is bool:
        return value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")
    return kind(value)


def load(argv: Optional[list[str]] = None, options_file: Path = OPTIONS_FILE) -> Settings:
    values: dict = {}
    if options_file.is_file():
        try:
            values.update({k: v for k, v in json.loads(options_file.read_text()).items() if k in _FIELDS})
        except ValueError as err:
            _LOGGER.error("Couldn't read %s: %s", options_file, err)
    for name, (env, _) in _FIELDS.items():
        if os.environ.get(env) not in (None, ""):
            values[name] = os.environ[env]

    parser = argparse.ArgumentParser(prog="wyoming-tiiny", description="Wyoming speech server for a Tiiny AI device")
    for name, (env, kind) in _FIELDS.items():
        flag = "--" + name.replace("_", "-")
        if kind is bool:
            parser.add_argument(flag, action="store_true", default=None, help=f"(env {env})")
        else:
            parser.add_argument(flag, help=f"(env {env})", nargs="+" if kind is list else None)
    args = parser.parse_args(argv)
    for name in _FIELDS:
        if getattr(args, name) is not None:
            values[name] = getattr(args, name)

    settings = Settings()
    for name, value in values.items():
        try:
            setattr(settings, name, _convert(value, _FIELDS[name][1]))
        except (TypeError, ValueError):
            _LOGGER.error("Ignoring the setting %s=%r: not a valid value", name, value)
    # A key or address pasted with a stray space or line break: the device never has those.
    settings.api_key, settings.tiiny_url = settings.api_key.strip(), settings.tiiny_url.strip()
    settings.languages = settings.languages or list(DEFAULT_LANGUAGES)
    settings.speak_by = settings.speak_by.strip().lower()
    if settings.speak_by not in SPEAK_BY:
        _LOGGER.error("Ignoring the setting speak_by=%r: it must be one of %s", settings.speak_by, ", ".join(SPEAK_BY))
        settings.speak_by = SPEAK_BY[0]
    settings.clone_wav = read_clone(settings.clone_audio)
    return settings


CLONE_RATE = 24000
CLONE_MAX_SECONDS = 20.0


def read_clone(path_text: str) -> Optional[bytes]:
    """The recording a voice is cloned from, as a 24 kHz mono 16-bit WAV of at most 20 s (it is sent with every
    speech request, so a big file would slow every answer). A relative name is looked up in the app's own config folder.
    None, with the reason in the log, if it can't be used."""
    if not path_text.strip():
        return None
    path = Path(path_text.strip())
    if not path.is_absolute():
        path = APP_CONFIG_DIR / path
    try:
        return _clone_wav(path)
    except Exception as err:  # noqa: BLE001 - whatever is wrong with the file, the app starts without the cloned voice
        _LOGGER.error("Couldn't read the voice recording %s (%s). It must be a WAV file with 16-bit or 24-bit PCM audio, "
                      "not floating point.", path, err or err.__class__.__name__)
        return None


def _clone_wav(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wav:
        # Python 3.15 and later open floating-point files too; their samples aren't the whole numbers we convert.
        if hasattr(wav, "getformat") and wav.getformat() == wave.WAVE_FORMAT_IEEE_FLOAT:
            raise wave.Error("its audio is floating point")
        rate, width, channels = wav.getframerate(), wav.getsampwidth(), wav.getnchannels()
        frames = wav.readframes(rate * 31)  # enough to tell that it's longer than 30 s, however long it is
    frame = width * channels
    if len(frames) < frame:
        raise wave.Error("there is no audio in it")
    seconds = len(frames) / float(rate * frame or 1)
    if not 3 <= seconds <= 30:
        _LOGGER.warning("The voice recording is %s; cloning works best with 5-20 s of clear speech",
                        "longer than 30 s" if seconds > 30 else f"{seconds:.1f} s long")
    # Only what is kept gets converted (and a little more, for rounding): without audioop that takes a while.
    frames = frames[: min(len(frames) // frame, int(rate * (CLONE_MAX_SECONDS + 0.1))) * frame]
    chunk = without_24_bit(AudioChunk(rate=rate, width=width, channels=channels, audio=frames))
    pcm = AudioChunkConverter(rate=CLONE_RATE, width=2, channels=1).convert(chunk).audio
    pcm = pcm[: int(CLONE_RATE * CLONE_MAX_SECONDS) * 2]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(CLONE_RATE)
        out.writeframes(pcm)
    return buf.getvalue()
