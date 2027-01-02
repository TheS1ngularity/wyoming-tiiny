"""End-to-end tests: a real Wyoming server and client, talking to a fake Tiiny gateway."""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import socket
import struct
import sys
import time
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

import pytest
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.client import AsyncTcpClient
from wyoming.error import Error
from wyoming.info import Describe, Info
from wyoming.server import AsyncServer
from wyoming.tts import Synthesize, SynthesizeChunk, SynthesizeStart, SynthesizeStop, SynthesizeStopped, SynthesizeVoice

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "wyoming_tiiny" / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_tiiny import KEY, RATE, SPEECH, FakeTiiny, streaming_wav, wav  # noqa: E402
from wyoming_tiiny import asked_voice  # noqa: E402
from wyoming_tiiny import audio as audio_mod  # noqa: E402
from wyoming_tiiny import client as client_mod  # noqa: E402
from wyoming_tiiny import handler as handler_mod  # noqa: E402
from wyoming_tiiny import settings as settings_mod  # noqa: E402
from wyoming_tiiny import text  # noqa: E402
from wyoming_tiiny.client import TiinyClient  # noqa: E402
from wyoming_tiiny.handler import Service, TiinyEventHandler  # noqa: E402
from wyoming_tiiny.settings import Settings  # noqa: E402

CUSTOM = "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice"
BASE = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
DESIGN = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(client_mod, "RETRY_DELAYS", (0.01, 0.01))


@pytest.fixture
def fake():
    f = FakeTiiny()
    yield f
    f.close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@asynccontextmanager
async def running(fake, asked=None, **overrides):
    s = Settings(tiiny_url=fake.url, api_key=KEY, **overrides)
    client = TiinyClient(s.tiiny_url, s.api_key)
    port = free_port()
    server = AsyncServer.from_uri(f"tcp://127.0.0.1:{port}")
    task = asyncio.create_task(server.run(partial(TiinyEventHandler, Service(s, client, asked))))
    await asyncio.sleep(0.2)
    try:
        async with AsyncTcpClient("127.0.0.1", port) as wy:
            yield wy
    finally:
        task.cancel()
        await client.close()


async def read_until(wy, stop_types, limit=500):
    events = []
    for _ in range(limit):
        ev = await asyncio.wait_for(wy.read_event(), timeout=10)
        events.append(ev)
        if ev.type in stop_types:
            break
    return events


# -- Describe -------------------------------------------------------------------------------------------------------
def test_describe_lists_models_and_voices(fake):
    async def go():
        async with running(fake) as wy:
            await wy.write_event(Describe().event())
            info = Info.from_event(await wy.read_event())
            assert [m.name for m in info.asr[0].models] == ["Qwen/Qwen3-ASR-1.7B"]
            names = [v.name for v in info.tts[0].voices]
            assert f"{CUSTOM}#vivian" in names and f"{CUSTOM}#uncle_fu" in names
            assert not any(n.startswith(BASE) for n in names)  # no recording given: no cloned voice
            assert info.tts[0].supports_synthesize_streaming
            vivian = next(v for v in info.tts[0].voices if v.name == f"{CUSTOM}#vivian")
            assert vivian.description == "Vivian (Qwen3-TTS-12Hz-1.7B-CustomVoice)"
    asyncio.run(go())


def test_describe_offers_cloned_voice_when_configured(fake):
    async def go():
        async with running(fake, clone_wav=wav(6.0), clone_text="This is my voice.") as wy:
            await wy.write_event(Describe().event())
            info = Info.from_event(await wy.read_event())
            assert f"{BASE}#@clone" in [v.name for v in info.tts[0].voices]
    asyncio.run(go())


def test_describe_still_answers_when_tiiny_is_down():
    async def go():
        class Down:
            url = "http://127.0.0.1:9"  # nothing listens
        async with running(Down()) as wy:
            await wy.write_event(Describe().event())
            info = Info.from_event(await wy.read_event())
            assert info.asr[0].models[0].name == "auto"
            assert info.tts[0].voices[0].name == "auto#@default"
    asyncio.run(go())


# -- speech to text -------------------------------------------------------------------------------------------------
async def send_audio(wy, rate=16000, channels=1, seconds=1.0):
    await wy.write_event(Transcribe(language="en").event())
    await wy.write_event(AudioStart(rate=rate, width=2, channels=channels).event())
    chunk = b"\x00\x01" * channels * 1024
    for _ in range(int(rate * seconds / 1024)):
        await wy.write_event(AudioChunk(audio=chunk, rate=rate, width=2, channels=channels).event())
    await wy.write_event(AudioStop().event())


def test_transcribe(fake):
    async def go():
        async with running(fake) as wy:
            await send_audio(wy, rate=48000, channels=2)  # converted to 16 kHz mono before sending
            events = await read_until(wy, {"transcript", "error"})
            assert Transcript.from_event(events[-1]).text == "turn on the kitchen lights"
            body = fake.transcriptions[-1]
            assert b'name="language"\r\n\r\nen' in body and b'name="model"\r\n\r\nQwen/Qwen3-ASR-1.7B' in body
            riff = body.index(b"RIFF")
            assert body[riff + 24:riff + 28] == (16000).to_bytes(4, "little")  # sample rate in the WAV header
    asyncio.run(go())


def test_transcribe_drops_language_hint_when_refused(fake):
    fake.refuse_language = True

    async def go():
        async with running(fake) as wy:
            for _ in range(2):
                await send_audio(wy, seconds=0.3)
                events = await read_until(wy, {"transcript", "error"})
                assert events[-1].type == "transcript"
            # first: with hint (refused), then without; the second recording goes straight without
            assert [b'name="language"' in b for b in fake.transcriptions] == [True, False, False]
    asyncio.run(go())


def test_bad_key_gives_a_clear_error(fake):
    async def go():
        s = Settings(tiiny_url=fake.url, api_key="wrong")
        c = TiinyClient(s.tiiny_url, s.api_key)
        with pytest.raises(client_mod.TiinyError, match="API key|key"):
            await c.models()
        await c.close()
    asyncio.run(go())


# -- text to speech -------------------------------------------------------------------------------------------------
def audio_of(events):
    return b"".join(AudioChunk.from_event(e).audio for e in events if e.type == "audio-chunk")


def test_streaming_speaks_sentence_by_sentence(fake):
    async def go():
        async with running(fake, speak_by="sentence") as wy:
            voice = SynthesizeVoice(name=f"{CUSTOM}#vivian")
            await wy.write_event(SynthesizeStart(voice=voice).event())
            for piece in ["**Sure!** The kitchen ", "lights are on now. Anything ", "else I can do for you"]:
                await wy.write_event(SynthesizeChunk(text=piece).event())
            await wy.write_event(Synthesize(text="ignored, the stream has it", voice=voice).event())
            await wy.write_event(SynthesizeStop().event())
            events = await read_until(wy, {"synthesize-stopped", "error"})
            assert events[-1].type == "synthesize-stopped"
            inputs = [r["input"] for r in fake.speech_requests]
            assert inputs == ["Sure! The kitchen lights are on now. ", "Anything else I can do for you. "]
            assert all(r["voice"] == "vivian" and r["model"] == CUSTOM for r in fake.speech_requests)
            assert [e.type for e in events].count("audio-start") == 2
            assert AudioStart.from_event(next(e for e in events if e.type == "audio-start")).rate == 24000
            assert len(audio_of(events)) > 24000 * 2 * 2  # several seconds of audio
    asyncio.run(go())


def test_one_shot_synthesize_with_retry_and_default_voice(fake):
    fake.fail_next_speech = 1  # the first request gets a 500, as up to TiinyOS 0.1.39

    async def go():
        async with running(fake, default_voice="ryan", speak_by="sentence") as wy:
            await wy.write_event(Synthesize(text="Good morning. It is sunny outside today.").event())
            events = await read_until(wy, {"audio-stop", "error"})
            types = [e.type for e in events]
            assert types[0] == "audio-start" and types[-1] == "audio-stop" and types.count("audio-start") == 1
            assert [r["voice"] for r in fake.speech_requests] == ["ryan"] * 3  # failed + 2 sentences
    asyncio.run(go())


def test_unknown_speaker_falls_back_once_and_remembers(fake):
    fake.fail_next_speech = 2  # two 500s first: the fallback must still be tried

    async def go():
        async with running(fake, speak_by="sentence") as wy:
            text_ = "Hello there, my friend. How are you doing today?"
            await wy.write_event(Synthesize(text=text_, voice=SynthesizeVoice(name="nobody")).event())
            events = await read_until(wy, {"audio-stop", "error"})
            assert events[-1].type == "audio-stop"
            # 500, 500, 400 (no such speaker), then both sentences without a voice
            assert ["voice" in r for r in fake.speech_requests] == [True, True, True, False, False]
    asyncio.run(go())


def test_cloned_voice_sends_recording_and_style(fake):
    clip = wav(6.0)

    async def go():
        async with running(fake, clone_wav=clip, clone_text="This is my voice.", voice_style="cheerful") as wy:
            await wy.write_event(Synthesize(text="Dinner is ready.", voice=SynthesizeVoice(name=f"{BASE}#@clone")).event())
            events = await read_until(wy, {"audio-stop", "error"})
            assert events[-1].type == "audio-stop"
            req = fake.speech_requests[-1]
            assert base64.b64decode(req["ref_audio"]) == clip and req["ref_text"] == "This is my voice."
            assert req["instruct"] == "cheerful" and req["model"] == BASE
    asyncio.run(go())


def test_speech_error_reaches_home_assistant(fake):
    fake.fail_next_speech = 10

    async def go():
        async with running(fake) as wy:
            await wy.write_event(Synthesize(text="This will not work.").event())
            events = await read_until(wy, {"audio-stop", "error"})
            assert events[-1].type == "error" and "couldn't speak" in Error.from_event(events[-1]).text
    asyncio.run(go())


def test_known_voice_lists_for_models_the_gateway_cannot_describe():
    from wyoming_tiiny import voices
    from wyoming_tiiny.client import Model

    def offered(model_id, has_design=False):
        return voices.speakers_for(Model(id=model_id, kind="tts"), None, has_clone=False, has_design=has_design)

    kokoro = offered("hexgrad/Kokoro-82M")
    assert "af_heart" in kokoro and "bm_george" in kokoro and len(kokoro) == 41 and voices.DEFAULT not in kokoro
    vibe = offered("microsoft/VibeVoice-Realtime-0.5B")
    assert "en-Carter_man" in vibe and len(vibe) == 61
    assert offered("k2-fsa/OmniVoice") == []  # only from a description
    assert offered("k2-fsa/OmniVoice", has_design=True) == [voices.DESIGN]
    assert offered("Supertone/supertonic-3")[0] == "F1"  # unchanged


# -- text -----------------------------------------------------------------------------------------------------------
def test_splitter_keeps_abbreviations_and_joins_short_bits():
    s = text.SentenceSplitter()
    out = s.add("Hi. Dr. Smith is at St. James today. The ")
    out += s.add("weather is nice! Bye")
    assert out == ["Hi. Dr. Smith is at St. James today.", "The weather is nice!"]
    assert s.finish() == "Bye"


def test_for_tiiny_cleans_and_terminates():
    assert text.for_tiiny("**Lights** on 💡") == "Lights on. "
    assert text.for_tiiny("Done!") == "Done! "
    assert text.for_tiiny("See [the docs](http://x) now") == "See the docs now. "
    assert text.for_tiiny("  ") == ""


# -- settings -------------------------------------------------------------------------------------------------------
def test_settings_from_options_env_and_flags(tmp_path, monkeypatch):
    from wyoming_tiiny import settings as settings_mod

    (tmp_path / "my_voice.wav").write_bytes(wav(6.0))
    monkeypatch.setattr(settings_mod, "APP_CONFIG_DIR", tmp_path)
    options = tmp_path / "options.json"
    options.write_text('{"tiiny_url": "http://172.30.32.1:8766", "api_key": "k1", "languages": ["en", "de"], '
                       '"clone_audio": "my_voice.wav", "clone_text": "Hello.", "sentence_pause": 0.3, "unknown": 1}')
    monkeypatch.setenv("TIINY_API_KEY", "k2")
    s = settings_mod.load(["--stt-model", "Qwen3-ASR-1.7B"], options_file=options)
    assert s.api_key == "k2" and s.languages == ["en", "de"] and s.sentence_pause == 0.3
    assert s.stt_model == "Qwen3-ASR-1.7B" and s.has_clone and not s.has_design


# -- outages, errors and concurrency (from the review) --------------------------------------------------------------
def test_error_mid_stream_ends_the_connection_without_speaking_again(fake):
    fake.fail_next_speech = 10

    async def go():
        async with running(fake) as wy:
            await wy.write_event(SynthesizeStart().event())
            await wy.write_event(SynthesizeChunk(text="The first sentence fails here. ").event())
            await wy.write_event(Synthesize(text="The first sentence fails here.").event())  # HA's compat event
            await wy.write_event(SynthesizeStop().event())
            events = await read_until(wy, {"error"})
            assert events[-1].type == "error"
            assert await asyncio.wait_for(wy.read_event(), timeout=5) is None  # connection closed
            assert len(fake.speech_requests) == 3  # 3 attempts, then nothing more
    asyncio.run(go())


def test_describe_is_quick_when_the_tiiny_hangs():
    hung = socket.socket()
    hung.bind(("127.0.0.1", 0))
    hung.listen(8)  # accepts connections, never answers

    class Hung:
        url = f"http://127.0.0.1:{hung.getsockname()[1]}"

    async def go():
        async with running(Hung()) as wy:
            for _ in range(2):
                t0 = asyncio.get_running_loop().time()
                await wy.write_event(Describe().event())
                info = Info.from_event(await asyncio.wait_for(wy.read_event(), timeout=10))
                assert asyncio.get_running_loop().time() - t0 < 4.5  # Home Assistant allows 5 s
                assert info.tts[0].voices
    asyncio.run(go())
    hung.close()


def test_two_satellites_at_once_are_queued_per_model(fake):
    fake.speech_delay = 0.2

    async def speak_once(wy):
        await wy.write_event(Synthesize(text="Good evening, everyone at home.").event())
        return await read_until(wy, {"audio-stop", "error"})

    async def go():
        async with running(fake) as wy1:
            port = wy1.port
            async with AsyncTcpClient("127.0.0.1", port) as wy2:
                results = await asyncio.gather(speak_once(wy1), speak_once(wy2))
        assert all(r[-1].type == "audio-stop" for r in results)
        assert fake.max_active == 1
    asyncio.run(go())


def test_near_empty_audio_is_retried(fake):
    fake.short_audio_next = 1

    async def go():
        async with running(fake) as wy:
            await wy.write_event(Synthesize(text="The washing machine has finished.").event())
            events = await read_until(wy, {"audio-stop", "error"})
            assert events[-1].type == "audio-stop" and len(fake.speech_requests) == 2
    asyncio.run(go())


def test_same_connection_handles_two_answers(fake):
    async def go():
        async with running(fake) as wy:
            for sentence in ("First answer is here.", "Second answer is here."):
                await wy.write_event(Synthesize(text=sentence).event())
                assert (await read_until(wy, {"audio-stop", "error"}))[-1].type == "audio-stop"
            assert [r["input"] for r in fake.speech_requests] == ["First answer is here. ", "Second answer is here. "]
    asyncio.run(go())


def test_silence_is_not_sent_to_the_tiiny(fake):
    async def go():
        async with running(fake) as wy:
            await wy.write_event(Transcribe(language="en").event())
            await wy.write_event(AudioStart(rate=16000, width=2, channels=1).event())
            await wy.write_event(AudioStop().event())
            events = await read_until(wy, {"transcript", "error"})
            assert Transcript.from_event(events[-1]).text == "" and not fake.transcriptions
    asyncio.run(go())


def test_wav_with_streaming_header():
    data = bytearray(wav(1.0))
    data[40:44] = (0).to_bytes(4, "little")  # data size 0, as streaming servers write it
    rate, width, channels, pcm = client_mod.wav_info(bytes(data))
    assert (rate, width, channels) == (24000, 2, 1) and len(pcm) == 48000


def test_splitter_cjk_times_lists_and_long_text():
    def split(chunks):
        s = text.SentenceSplitter()
        out = [x for c in chunks for x in s.add(c)]
        return out + ([s.finish()] if s.buffer.strip() else [])

    assert split(["好的，我已经打开了厨房的灯。", "还有什么需要帮忙的吗？"]) == ["好的，我已经打开了厨房的灯。", "还有什么需要帮忙的吗？"]
    assert split(["Alarm set for 7 a.m. tomorrow morning. Anything else?"]) == [
        "Alarm set for 7 a.m. tomorrow morning.", "Anything else?"]
    assert split(["Here are the steps:\n1. Open the door.\n2. Close it again."]) == [
        "Here are the steps:", "1. Open the door.", "2. Close it again."]
    long_parts = split(["word " * 200])
    assert len(long_parts) > 2 and all(len(p) <= text.MAX_CHARS for p in long_parts)


def test_cleaning_keeps_meaning():
    assert text.for_tiiny("2 * 3 is six") == "2 * 3 is six. "
    assert text.for_tiiny("- 5 degrees outside") == "- 5 degrees outside. "
    assert text.for_tiiny("- milk") == "milk. "
    assert text.for_tiiny("You need these items:") == "You need these items. "


def test_clone_recording_is_shrunk(tmp_path):
    import wave as wavemod
    from wyoming_tiiny import settings as settings_mod

    path = tmp_path / "big.wav"
    with wavemod.open(str(path), "wb") as w:  # 40 s of 48 kHz stereo
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(b"\x01\x00" * 2 * 48000 * 40)
    data = settings_mod.read_clone(str(path))
    rate, width, channels, pcm = client_mod.wav_info(data)
    assert (rate, width, channels) == (24000, 2, 1) and len(pcm) == 24000 * 2 * 20


PCM, FLOAT, EXTENSIBLE = 1, 3, 0xFFFE  # WAV format numbers


def tone(rate=24000, seconds=4.0):
    """A quiet-to-loud 220 Hz tone as whole numbers in the 24-bit range, both signs and every low byte included."""
    n = int(rate * seconds)
    return [int(8388607 * i / n * math.sin(2 * math.pi * 220 * i / rate)) for i in range(n)]


def pcm24(samples):
    return b"".join(s.to_bytes(3, "little", signed=True) for s in samples)


def pcm16(samples):
    """The same samples as 16-bit: their upper 16 bits."""
    return b"".join((s >> 8).to_bytes(2, "little", signed=True) for s in samples)


def write_wav(path, data, bits, fmt=PCM, channels=1, rate=24000, subformat=PCM):
    """A WAV file written by hand: the wave module can't write every format tested here on every Python."""
    frame = channels * bits // 8
    head = struct.pack("<HHIIHH", fmt, channels, rate, rate * frame, frame, bits)
    if fmt == EXTENSIBLE:
        head += struct.pack("<HHIH", 22, bits, 0, subformat) + bytes.fromhex("000000001000800000aa00389b71")
    body = b"WAVEfmt " + struct.pack("<I", len(head)) + head + b"data" + struct.pack("<I", len(data)) + data
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    return str(path)


@pytest.mark.parametrize("fmt", [PCM, EXTENSIBLE])
def test_clone_recording_in_24_bit(tmp_path, fmt):
    samples = tone()
    data = settings_mod.read_clone(write_wav(tmp_path / "24.wav", pcm24(samples), 24, fmt))
    assert client_mod.wav_info(data) == (24000, 2, 1, pcm16(samples))  # every sample is the original's upper 16 bits


def test_clone_recording_in_24_bit_stereo_sounds_like_the_16_bit_one(tmp_path):
    both = [s for pair in zip(tone(48000), reversed(tone(48000))) for s in pair]  # different left and right
    from_24 = settings_mod.read_clone(write_wav(tmp_path / "24.wav", pcm24(both), 24, channels=2, rate=48000))
    from_16 = settings_mod.read_clone(write_wav(tmp_path / "16.wav", pcm16(both), 16, channels=2, rate=48000))
    assert from_24 == from_16 and len(from_24) > 24000 * 2 * 3.9


@pytest.mark.parametrize("fmt", [FLOAT, EXTENSIBLE])
def test_floating_point_clone_recording_is_refused(tmp_path, caplog, fmt):
    data = struct.pack("<96000f", *(s / 8388608 for s in tone()))
    path = write_wav(tmp_path / "float.wav", data, 32, fmt, subformat=FLOAT)
    assert settings_mod.read_clone(path) is None
    assert "16-bit or 24-bit PCM audio, not floating point" in caplog.text


def test_bad_clone_recording_never_stops_the_start(tmp_path, caplog):
    good = Path(write_wav(tmp_path / "good.wav", pcm24(tone()), 24)).read_bytes()
    bad = {"empty": b"", "text": b"not a recording", "half a header": good[:30],
           "no audio": good[:44], "cut inside a sample": good[:44 + 24000 * 9 + 1]}
    paths = [tmp_path, tmp_path / "missing.wav", "nul\0byte.wav"]
    for name, data in bad.items():
        paths.append(tmp_path / f"{name}.wav")
        paths[-1].write_bytes(data)
    paths.append(write_wav(tmp_path / "cut inside 16.wav", pcm16(tone())[:-1], 16))
    for bits in (40, 64):  # no such whole-number audio can be converted
        paths.append(write_wav(tmp_path / f"{bits}.wav", bytes(bits // 8 * 96000), bits))
    paths.append(write_wav(tmp_path / "no rate.wav", bytes(96000), 16, rate=0))
    for path in paths:
        s = settings_mod.load(["--clone-audio", str(path), "--clone-text", "Hello."], options_file=tmp_path / "none")
        assert s.has_clone == ("cut inside" in str(path)), path  # a cut-off file still has whole samples to use


# -- hardening before the first release (security review) -----------------------------------------------------------
def test_key_with_stray_whitespace_still_works(fake):
    async def go():
        for key in (KEY + " ", KEY + "\n", " " + KEY + "\r\n"):
            c = TiinyClient(fake.url + " \n", key)
            assert await c.models()
            await c.close()
    asyncio.run(go())


def test_bad_key_is_never_shown(fake, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        for key in ("FAKEKEY123\x00", "FAKE\x07KEY123", "FAKEKEY123\u00e9"):
            c = TiinyClient(fake.url, key)  # no crash at start-up
            with pytest.raises(client_mod.TiinyError, match="refused the API key") as err:
                await c.models()  # sent without a key, so the fake answers 401
            assert "FAKE" not in str(err.value)
            await c.close()
    asyncio.run(go())
    assert "FAKE" not in caplog.text and caplog.text.count(client_mod.BAD_KEY_MESSAGE) == 3
    # Should an HTTP library ever quote the header (or a user:password@ address) in an error, it is hidden too.
    leak = client_mod._describe(ValueError("Illegal header value b'Bearer FAKE\\x00KEY123', http://u:pw@tiiny"),
                                "FAKEKEY123")
    assert "FAKE" not in leak and "pw" not in leak and "Bearer ***" in leak


def test_settings_strip_and_hide_the_key(tmp_path, monkeypatch):
    from wyoming_tiiny import settings as settings_mod

    monkeypatch.setenv("TIINY_API_KEY", " FAKEKEY123\n")
    monkeypatch.setenv("TIINY_URL", " http://tiiny.local \n")
    s = settings_mod.load([], options_file=tmp_path / "missing.json")
    assert s.api_key == "FAKEKEY123" and s.tiiny_url == "http://tiiny.local"
    assert "secret" not in repr(Settings(api_key="secret", clone_wav=b"secret"))
    assert client_mod.redact_url("http://user:p@ss@tiiny.local/v1") == "http://tiiny.local/v1"


def test_odd_audio_format_is_refused_before_converting(fake):
    async def go():
        async with running(fake) as wy:
            await wy.write_event(Transcribe(language="en").event())
            await wy.write_event(AudioStart(rate=16000, width=2, channels=1).event())
            await wy.write_event(AudioChunk(audio=bytes(640), rate=1, width=2, channels=1).event())
            events = await read_until(wy, {"transcript", "error"})
            assert events[-1].type == "error" and "Unsupported audio" in Error.from_event(events[-1]).text
            assert not fake.transcriptions
    asyncio.run(go())


def test_24_bit_microphone_audio_is_heard_like_16_bit(fake):
    left, right = tone(48000, 1.0), tone(48000, 1.0)[::-1]
    both = [s for pair in zip(left, right) for s in pair]

    async def heard(pcm, rate, width, channels):
        async with running(fake) as wy:
            await wy.write_event(AudioStart(rate=rate, width=width, channels=channels).event())
            step = 1024 * width * channels
            for i in range(0, len(pcm), step):
                await wy.write_event(AudioChunk(audio=pcm[i:i + step], rate=rate, width=width, channels=channels).event())
            await wy.write_event(AudioStop().event())
            assert (await read_until(wy, {"transcript", "error"}))[-1].type == "transcript"
            body = fake.transcriptions[-1]
            riff = body.index(b"RIFF")
            return client_mod.wav_info(body[riff:riff + 8 + int.from_bytes(body[riff + 4:riff + 8], "little")])

    async def go():
        mono = tone(16000, 1.0)
        assert await heard(pcm24(mono), 16000, 3, 1) == (16000, 2, 1, pcm16(mono))
        assert await heard(pcm24(both), 48000, 3, 2) == await heard(pcm16(both), 48000, 2, 2)
    asyncio.run(go())


def test_too_long_recording_is_refused(fake, monkeypatch):
    monkeypatch.setattr(handler_mod, "MAX_SPEECH_SECONDS", 1)

    async def go():
        async with running(fake) as wy:
            await wy.write_event(Transcribe(language="en").event())
            await wy.write_event(AudioStart(rate=16000, width=2, channels=1).event())
            for _ in range(16):  # 16 x 1024 samples is just over 1 s; then stop, the server closes the connection
                await wy.write_event(AudioChunk(audio=bytes(2048), rate=16000, width=2, channels=1).event())
            events = await read_until(wy, {"transcript", "error"})
            assert events[-1].type == "error" and "longer than 1 seconds" in Error.from_event(events[-1]).text
            assert not fake.transcriptions
    asyncio.run(go())


def test_long_answer_is_cut_at_the_cap(fake, monkeypatch, caplog):
    monkeypatch.setattr(handler_mod, "MAX_ANSWER_CHARS", 60)
    long_text = "This first sentence is spoken. " + "This part is far beyond the cap and dropped. " * 20

    def spoken():
        out = "".join(r["input"] for r in fake.speech_requests)
        fake.speech_requests.clear()
        return out

    async def go():
        async with running(fake) as wy:
            await wy.write_event(Synthesize(text=long_text).event())
            events = await read_until(wy, {"audio-stop", "error"})
            assert events[-1].type == "audio-stop"
            one_shot = spoken()
            assert one_shot.startswith("This first sentence is spoken. ") and len(one_shot) <= 64  # 60 + ". " x 2
            await wy.write_event(SynthesizeStart().event())
            for _ in range(10):  # counted across chunks
                await wy.write_event(SynthesizeChunk(text=long_text[:40]).event())
            await wy.write_event(SynthesizeStop().event())
            events = await read_until(wy, {"synthesize-stopped", "error"})
            assert events[-1].type == "synthesize-stopped" and "audio-stop" in [e.type for e in events]
            assert len(spoken()) <= 64
    asyncio.run(go())
    assert caplog.text.count("longer than 60 characters") == 2  # one warning per answer


def test_splitter_is_fast_on_many_abbreviations():
    t0 = time.monotonic()
    text.SentenceSplitter().add("Dr. " * 50_000)
    assert time.monotonic() - t0 < 1.0


def test_voice_naming_a_chat_or_unknown_model_uses_the_default_voice_model(fake):
    async def go():
        async with running(fake) as wy:
            for name in ("Qwen/Qwen4-35B-A3B#x", "made/up-model#vivian"):
                await wy.write_event(Synthesize(text="The front door is locked.", voice=SynthesizeVoice(name=name)).event())
                assert (await read_until(wy, {"audio-stop", "error"}))[-1].type == "audio-stop"
            assert len(fake.speech_requests) >= 2 and all(r["model"] == CUSTOM for r in fake.speech_requests)
    asyncio.run(go())


def test_request_queued_too_long_gives_up(fake, monkeypatch):
    fake.speech_delay = 1.2
    monkeypatch.setattr(client_mod, "QUEUE_TIMEOUT", 0.2)
    monkeypatch.setattr(client_mod, "DEADLINE", 1.6)  # overall 1.8 s: the first fits, the one queued behind doesn't

    async def speak_once(wy):
        await wy.write_event(Synthesize(text="Good evening, everyone at home.").event())
        return (await read_until(wy, {"audio-stop", "error"}))[-1]

    async def go():
        async with running(fake) as wy1:
            async with AsyncTcpClient("127.0.0.1", wy1.port) as wy2:
                last = await asyncio.gather(speak_once(wy1), speak_once(wy2))
        assert sorted(e.type for e in last) == ["audio-stop", "error"]
        assert "took too long" in Error.from_event(next(e for e in last if e.type == "error")).text
    asyncio.run(go())


def test_describe_answers_in_time_when_capabilities_hang(fake):
    fake.capabilities_delay = 6

    async def go():
        async with running(fake) as wy:
            for limit in (4.5, 1.0):  # the second Describe remembers the failure and doesn't wait again
                t0 = asyncio.get_running_loop().time()
                await wy.write_event(Describe().event())
                info = Info.from_event(await asyncio.wait_for(wy.read_event(), timeout=10))
                assert asyncio.get_running_loop().time() - t0 < limit
                assert f"{CUSTOM}#vivian" in [v.name for v in info.tts[0].voices]  # from the known speaker list
    asyncio.run(go())


def test_one_queue_per_model_whatever_its_name():
    c = TiinyClient("http://127.0.0.1:9")
    assert c._lock(CUSTOM) is c._lock(CUSTOM.split("/")[-1].lower())
    asyncio.run(c.close())


# -- 0.2.0: a whole answer per request, streamed, with long silences shortened --------------------------------------
def zero_runs(pcm: bytes) -> list[int]:
    """Lengths (in samples) of the runs of digital silence in 16-bit mono audio."""
    runs, run = [], 0
    for sample in memoryview(pcm).cast("h"):
        if sample == 0:
            run += 1
        elif run:
            runs.append(run)
            run = 0
    return runs + ([run] if run else [])


def test_answer_mode_sends_the_whole_answer_in_one_streamed_request(fake):
    async def go():
        async with running(fake) as wy:  # speak_by "answer" is the default
            voice = SynthesizeVoice(name=f"{CUSTOM}#vivian")
            await wy.write_event(SynthesizeStart(voice=voice).event())
            for piece in ["**Sure!** The kitchen ", "lights are on now. Anything ", "else I can do for you"]:
                await wy.write_event(SynthesizeChunk(text=piece).event())
            await wy.write_event(Synthesize(text="ignored, the stream has it", voice=voice).event())
            await wy.write_event(SynthesizeStop().event())
            events = await read_until(wy, {"synthesize-stopped", "error"})
            types = [e.type for e in events]
            assert types[0] == "audio-start" and types[-2:] == ["audio-stop", "synthesize-stopped"]
            assert types.count("audio-start") == 1 and types.count("audio-stop") == 1
            assert [r["input"] for r in fake.speech_requests] == [
                "Sure! The kitchen lights are on now. Anything else I can do for you. "]
            assert fake.speech_requests[0]["stream"] is True and fake.speech_requests[0]["voice"] == "vivian"
            assert audio_of(events) == fake.speech_for(fake.speech_requests[0]["input"])  # all of it, unchanged

            # One-shot: the same, one request; a line break still ends a sentence.
            fake.speech_requests.clear()
            await wy.write_event(Synthesize(text="Here is the plan:\nFirst open the door\nThen close it again").event())
            events = await read_until(wy, {"audio-stop", "error"})
            assert [e.type for e in events].count("audio-start") == 1 and events[-1].type == "audio-stop"
            assert [r["input"] for r in fake.speech_requests] == [
                "Here is the plan. First open the door. Then close it again. "]
    asyncio.run(go())


def test_long_answer_is_split_between_sentences_into_few_requests(fake, monkeypatch):
    monkeypatch.setattr(handler_mod, "MAX_REQUEST_CHARS", 100)
    words = ["one", "two", "three", "four", "five", "six", "seven", "eight"]
    long_text = " ".join(f"Sentence number {w} is right here." for w in words)

    async def go():
        async with running(fake) as wy:
            await wy.write_event(Synthesize(text=long_text).event())
            events = await read_until(wy, {"audio-stop", "error"})
            assert [e.type for e in events].count("audio-start") == 1 and events[-1].type == "audio-stop"
            inputs = [r["input"] for r in fake.speech_requests]
            assert len(inputs) == 4  # two sentences of ~35 characters fit in 100, three don't
            assert all(len(i) <= 100 and i.endswith("here. ") for i in inputs)
            assert "".join(inputs) == long_text + " "
    asyncio.run(go())
    assert text.pieces("A short one is here. " * 3, 1500) == ["A short one is here. " * 3]


def test_sentence_mode_sends_one_request_per_sentence(fake):
    async def go():
        async with running(fake, speak_by="sentence", sentence_pause=0.0) as wy:
            await wy.write_event(Synthesize(text="The first sentence. The second sentence. The third one!").event())
            events = await read_until(wy, {"audio-stop", "error"})
            assert [e.type for e in events].count("audio-start") == 1 and events[-1].type == "audio-stop"
            assert [r["input"] for r in fake.speech_requests] == [
                "The first sentence. ", "The second sentence. ", "The third one! "]
            assert not any("stream" in r for r in fake.speech_requests)  # exactly the requests of 0.1.x
    asyncio.run(go())


def test_long_silences_in_a_stream_are_shortened(fake):
    fake.silence = 2.0
    speech = 2 * 2 * int(RATE * 0.3 * 5)  # bytes: two five-word sentences

    async def go():
        for max_silence, gap in ((0.5, int(RATE * 0.5)), (0.0, int(RATE * 2.0))):
            async with running(fake, max_silence=max_silence) as wy:
                await wy.write_event(Synthesize(text="The lights are on now. The door is locked too.").event())
                events = await read_until(wy, {"audio-stop", "error"})
                pcm = audio_of(events)
                assert zero_runs(pcm) == [gap] * 3  # before, between and after the sentences
                assert len(pcm) == speech + 3 * gap * 2
    asyncio.run(go())


def test_stream_broken_before_any_audio_is_retried(fake):
    fake.break_next_stream, fake.break_at = 1, 30  # in the middle of the WAV header

    async def go():
        async with running(fake) as wy:
            await wy.write_event(Synthesize(text="The washing machine has finished.").event())
            events = await read_until(wy, {"audio-stop", "error"})
            assert events[-1].type == "audio-stop" and [e.type for e in events].count("audio-start") == 1
            assert len(fake.speech_requests) == 2
            assert audio_of(events) == fake.speech_for("The washing machine has finished. ")  # the retry's audio only
    asyncio.run(go())


def test_stream_broken_after_audio_gives_an_error(fake):
    fake.break_next_stream, fake.break_at = 1, 44 + 2 * RATE  # after 1 s of audio

    async def go():
        async with running(fake) as wy:
            await wy.write_event(Synthesize(text="The weather today is sunny and warm with a light breeze.").event())
            events = await read_until(wy, {"audio-stop", "error"})
            types = [e.type for e in events]
            assert types[0] == "audio-start" and "audio-chunk" in types and types[-1] == "error"
            assert "stopped speaking part-way" in Error.from_event(events[-1]).text
            assert await asyncio.wait_for(wy.read_event(), timeout=5) is None  # connection closed
            assert len(fake.speech_requests) == 1  # audio was already played: not asked again
    asyncio.run(go())


def test_unknown_speaker_falls_back_in_a_stream(fake):
    async def go():
        async with running(fake) as wy:
            await wy.write_event(SynthesizeStart(voice=SynthesizeVoice(name="nobody")).event())
            await wy.write_event(SynthesizeChunk(text="Hello there, my friend. How are you doing today?").event())
            await wy.write_event(SynthesizeStop().event())
            events = await read_until(wy, {"synthesize-stopped", "error"})
            assert events[-1].type == "synthesize-stopped" and "audio-stop" in [e.type for e in events]
            assert ["voice" in r for r in fake.speech_requests] == [True, False]
            assert all(r["stream"] for r in fake.speech_requests)
    asyncio.run(go())


def test_wav_reader_keeps_frames_whole():
    pcm = bytes(range(256)) * 8
    data = streaming_wav(pcm)
    reader = client_mod.WavReader()
    out = []
    for i in range(len(data)):  # one byte at a time: every sample arrives split
        piece = reader.feed(data[i:i + 1])
        assert len(piece) % 2 == 0
        out.append(piece)
    assert b"".join(out) == pcm and (reader.rate, reader.width, reader.channels) == (RATE, 2, 1)
    with pytest.raises(client_mod.TiinyError, match="isn't a WAV"):
        client_mod.WavReader().feed(b"<html>Bad gateway</html>")


# -- the silence limiter ---------------------------------------------------------------------------------------------
def loud(seconds, rate=8000, channels=1):
    return SPEECH * channels * int(rate * seconds)


def quiet(seconds, rate=8000, channels=1):
    return bytes(2 * channels * int(rate * seconds))


def limit(pcm, max_silence=0.5, rate=8000, width=2, channels=1, piece=None):
    lim = audio_mod.SilenceLimiter(max_silence, rate, width, channels)
    step = piece or len(pcm) or 1
    return b"".join(lim.feed(pcm[i:i + step]) for i in range(0, len(pcm), step)) + lim.flush()


def test_silence_limiter_shortens_long_silences_only():
    pcm = quiet(1.0) + loud(0.5) + quiet(2.0) + loud(0.5) + quiet(0.3) + loud(0.2) + quiet(1.5)
    assert limit(pcm) == quiet(0.5) + loud(0.5) + quiet(0.5) + loud(0.5) + quiet(0.3) + loud(0.2) + quiet(0.5)
    short = loud(0.2) + quiet(0.3) + loud(0.2)
    assert limit(short) == short  # shorter than the limit: untouched
    assert limit(pcm, max_silence=0) == pcm  # 0 = off


def test_silence_limiter_on_odd_pieces_and_stereo():
    pcm = loud(0.3) + quiet(1.7) + loud(0.25) + quiet(0.9)
    whole = limit(pcm)
    for piece in (1, 7, 333, 4001):  # odd sizes: samples split across pieces, silence spanning many pieces
        assert limit(pcm, piece=piece) == whole
    stereo = loud(0.3, channels=2) + quiet(1.7, channels=2) + loud(0.25, channels=2)
    assert limit(stereo, channels=2, piece=7) == loud(0.3, channels=2) + quiet(0.5, channels=2) + loud(0.25, channels=2)
    near_silent = (b"\x10\x00" + b"\xf0\xff") * 8000  # +-16 of 32767: below the threshold, counts as silence
    assert len(limit(near_silent)) == 2 * 4000


def test_silence_limiter_passes_other_sample_widths_through():
    for width in (1, 3, 4):
        data = bytes(width * 8000 * 2)
        lim = audio_mod.SilenceLimiter(0.5, 8000, width, 1)
        assert lim.feed(data) == data and lim.flush() == b""


def test_settings_for_how_speech_is_sent(tmp_path, monkeypatch):
    from wyoming_tiiny import settings as settings_mod

    s = settings_mod.load([], options_file=tmp_path / "missing.json")
    assert s.speak_by == "answer" and s.max_silence == 0.5 and s.sentence_pause == 0.15
    monkeypatch.setenv("SPEAK_BY", " Sentence ")
    monkeypatch.setenv("MAX_SILENCE", "0")
    s = settings_mod.load([], options_file=tmp_path / "missing.json")
    assert s.speak_by == "sentence" and s.max_silence == 0.0
    monkeypatch.setenv("SPEAK_BY", "word")
    assert settings_mod.load([], options_file=tmp_path / "missing.json").speak_by == "answer"


# -- 0.3.0: a voice asked for out loud, through the app's standard input ----------------------------------------------
class Recorded(asked_voice.AskedVoice):
    """An AskedVoice that remembers every description set, in memory only."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    def set(self, description: str) -> None:
        super().set(description)
        self.seen.append(description)


def fed(*pieces: bytes) -> list[str]:
    asked = Recorded()
    reader = asked_voice.InputReader(asked)
    for piece in pieces:
        reader.feed(piece)
    return asked.seen


def test_stdin_messages_however_they_are_framed():
    assert fed(b'{"voice": "a deep, calm voice"}') == ["a deep, calm voice"]  # no line break after it
    assert fed(b'{"voice": "one"}{"voice": "two"}') == ["one", "two"]  # two in one write
    assert fed(b'{"voice": "one"}\n\r\n  {"voice": "two"}\n') == ["one", "two"]
    whole = '{"input": 1, "voice": "a warm voice, café owner"}'.encode()
    assert fed(*[whole[i:i + 1] for i in range(len(whole))]) == ["a warm voice, café owner"]  # byte by byte
    assert fed(b'{"voice": nu', b'll}', b' {"voice": ""}') == ["", ""]  # null and "" both mean the normal voice


def test_stdin_junk_and_wrong_shapes_are_ignored(caplog):
    caplog.set_level(logging.INFO)
    assert fed(b'hello there {oops} {"voice": "after junk"}') == ["after junk"]
    assert fed(b'[1, 2] "text" 42 true {"other": 1} {"voice": 5} {"voice": ["x"]} {"voice": "ok"}') == ["ok"]
    assert caplog.text.count("Ignored a message on the standard input") == 7
    assert "after junk" not in caplog.text and "hello" not in caplog.text  # nothing from the input is echoed


def test_stdin_buffer_is_capped(caplog):
    huge = b'{"voice": "' + b"a" * (asked_voice.MAX_BUFFER_CHARS + 10)  # never closed
    assert fed(huge, b'{"voice": "next one"}') == ["next one"]
    assert "didn't become a message" in caplog.text and "aaaa" not in caplog.text
    assert fed(b"x" * 100_000, b'{"voice": "still fine"}') == ["still fine"]
    t0 = time.monotonic()  # deeply nested or half-finished objects don't make it slow
    assert fed(b'{"a":' * 20_000, b"[" * 20_000, b'{"voice": "' * 5_000, b'} {"voice": "fast"}') == ["fast"]
    assert time.monotonic() - t0 < 1.0


def test_stdin_description_is_cleaned_and_limited(caplog):
    assert fed(b'{"voice": " a deep\\n voice,\\tslow\\u0000 and dry\\u001b[31m "}') == ["a deep voice, slow and dry [31m"]
    limit_ = asked_voice.MAX_DESCRIPTION_CHARS
    assert fed(('{"voice": "%s"}' % ("b" * limit_)).encode()) == ["b" * limit_]
    assert fed(('{"voice": "%s"}' % ("c" * (limit_ + 1))).encode()) == []  # refused, not cut
    assert f"at most {limit_}" in caplog.text and "ccc" not in caplog.text


def test_asked_voice_survives_a_restart_and_bad_files(tmp_path, caplog):
    path = tmp_path / "asked_voice.json"
    assert asked_voice.AskedVoice(path).description == ""  # no file yet: the normal voice
    asked_voice.AskedVoice(path).set("an old sailor, gravelly")
    assert asked_voice.AskedVoice(path).description == "an old sailor, gravelly"
    assert not list(tmp_path.glob("*.tmp"))
    for bad in ("{not json", '{"voice": 5}', "[]", '{"voice": "%s"}' % ("x" * 600)):
        path.write_text(bad)
        assert asked_voice.AskedVoice(path).description == ""
    assert caplog.text.count("it can't be read") == 4

    gone = asked_voice.AskedVoice(tmp_path / "missing" / "asked_voice.json")
    gone.set("kept in memory")
    gone.set("still in memory")
    assert gone.description == "still in memory" and caplog.text.count("Couldn't save the voice") == 1


def test_reading_stdin_never_fails_without_one():
    async def go():
        asked_voice.read_stdin(asked_voice.InputReader(asked_voice.AskedVoice()))  # pytest's stdin can't be read
        await asyncio.sleep(0.05)
    asyncio.run(go())


async def say(wy, sentence, voice=None):
    await wy.write_event(Synthesize(text=sentence, voice=voice).event())
    return await read_until(wy, {"audio-stop", "error"})


def test_asked_voice_overrides_the_voice_home_assistant_picks(fake, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    asked = asked_voice.AskedVoice(tmp_path / "asked_voice.json")
    reader = asked_voice.InputReader(asked)
    vivian = SynthesizeVoice(name=f"{CUSTOM}#vivian")

    async def go():
        async with running(fake, asked, described_voice_model="qwen3-tts-12hz-1.7b-voicedesign",
                           voice_style="dry humour") as wy:
            reader.feed(b'{"voice": "a calm British butler, serious but witty"}')
            assert (await say(wy, "The lights are off.", vivian))[-1].type == "audio-stop"
            req = fake.speech_requests[-1]
            assert req["model"] == DESIGN and "voice" not in req
            assert req["instruct"] == "a calm British butler, serious but witty dry humour"

            reader.feed(b'{"voice": ""}')  # "go back to your normal voice"
            assert (await say(wy, "The lights are on.", vivian))[-1].type == "audio-stop"
            req = fake.speech_requests[-1]
            assert req["model"] == CUSTOM and req["voice"] == "vivian" and "instruct" not in req
    asyncio.run(go())
    assert "Speaking with Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign and the voice asked for" in caplog.text
    assert asked_voice.AskedVoice(tmp_path / "asked_voice.json").description == ""  # the clearing was saved


def test_asked_voice_is_used_after_a_restart(fake, tmp_path):
    path = tmp_path / "asked_voice.json"
    asked_voice.InputReader(asked_voice.AskedVoice(path)).feed(b'{"voice": "a cheerful young woman"}\n')

    async def go():
        async with running(fake, asked_voice.AskedVoice(path), described_voice_model=DESIGN, speak_by="sentence") as wy:
            assert (await say(wy, "Good morning. The coffee is ready."))[-1].type == "audio-stop"
        assert [(r["model"], r["instruct"]) for r in fake.speech_requests] == [(DESIGN, "a cheerful young woman")] * 2
    asyncio.run(go())


@pytest.mark.parametrize("model", ["", "made/up-VoiceDesign", "Qwen4-35B-A3B"])  # empty, unknown, not a voice model
def test_asked_voice_that_cant_be_made_is_said_once(fake, tmp_path, caplog, model):
    path = tmp_path / "asked_voice.json"
    asked_voice.AskedVoice(path).set("a pirate captain, loud and rough")
    vivian = SynthesizeVoice(name=f"{CUSTOM}#vivian")

    async def go():
        async with running(fake, asked_voice.AskedVoice(path), described_voice_model=model) as wy:
            assert (await say(wy, "The washing machine has finished.", vivian))[-1].type == "audio-stop"
            assert (await say(wy, "The dryer has finished too.", vivian))[-1].type == "audio-stop"
        assert [(r["model"], r.get("voice"), r["input"]) for r in fake.speech_requests] == [
            (CUSTOM, "vivian", handler_mod.CANT_CHANGE_VOICE + " "),
            (CUSTOM, "vivian", "The dryer has finished too. "),
        ]
    asyncio.run(go())
    assert caplog.text.count("went back to the normal voice") == 1 and "pirate" not in caplog.text
    assert asked_voice.AskedVoice(path).description == ""


def test_asked_voice_that_cant_be_made_replaces_a_whole_streamed_answer(fake):
    asked = asked_voice.AskedVoice()
    asked.set("a robot")

    async def go():
        async with running(fake, asked, speak_by="sentence") as wy:
            await wy.write_event(SynthesizeStart().event())
            for piece in ["The kitchen lights are on now. ", "The hall lights are on too. ", "Anything else?"]:
                await wy.write_event(SynthesizeChunk(text=piece).event())
            await wy.write_event(SynthesizeStop().event())
            events = await read_until(wy, {"synthesize-stopped", "error"})
            assert events[-1].type == "synthesize-stopped"
        assert [r["input"] for r in fake.speech_requests] == [handler_mod.CANT_CHANGE_VOICE + " "]
    asyncio.run(go())


def test_runaway_speech_is_cut_off(fake, caplog):
    fake.runaway, fake.stream_pieces = 120.0, 120  # two minutes of audio arriving about a second at a time
    sentence = "Ho ho ho! Merry Christmas to everyone in the house tonight."
    allowance = client_mod.RUNAWAY_SECONDS + client_mod.RUNAWAY_SECONDS_PER_CHAR * len(sentence + " ")

    async def go():
        async with running(fake, max_silence=0.0) as wy:
            t0 = time.monotonic()
            await wy.write_event(Synthesize(text=sentence).event())
            events = await read_until(wy, {"audio-stop", "error"}, limit=5000)
            assert events[-1].type == "audio-stop" and time.monotonic() - t0 < 10
            assert len(audio_of(events)) == int(allowance * RATE) * 2  # exactly the allowance passed on
            assert len(fake.speech_requests) == 1  # not an error, not asked again
            for _ in range(50):  # the fake notices the hang-up once its next write fails
                if fake.aborted_streams:
                    break
                await asyncio.sleep(0.1)
            assert fake.aborted_streams == 1

            fake.runaway = 0.0  # the same model is free again: its queue was released
            assert (await say(wy, "The front door is locked."))[-1].type == "audio-stop"
            assert len(fake.speech_requests) == 2
    asyncio.run(go())
    assert caplog.text.count(f"more than {allowance:.0f} s of audio for {len(sentence) + 1} characters") == 1
