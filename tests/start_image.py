"""Starts the built image as Docker would, asks it once what it offers, and stops it with a normal stop signal:

    python tests/start_image.py <image>

Needs Docker on Linux (the container shares the host's network, to reach the fake Tiiny). No key, no real Tiiny. The
recording is a made-up 24-bit tone: the image's Python has no 24-bit conversion of its own.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

from wyoming.client import AsyncTcpClient
from wyoming.info import Describe, Info

from fake_tiiny import KEY, FakeTiiny

PORT = 10300
CONTAINER = "wyoming-tiiny-start"
STOP_SECONDS = 10  # what Docker allows before it kills


def docker(*args: str) -> str:
    return subprocess.run(["docker", *args], check=True, stdout=subprocess.PIPE, text=True).stdout.strip()


async def describe_then_stop() -> Info:
    """One Describe, then the stop while this client is still connected."""
    for _ in range(60):
        try:
            client = AsyncTcpClient("127.0.0.1", PORT)
            await client.connect()
            break
        except OSError:
            await asyncio.sleep(0.5)
    else:
        raise SystemExit("The image didn't start listening within 30 s")
    await client.write_event(Describe().event())
    event = await asyncio.wait_for(client.read_event(), 10)
    assert event, "The connection was closed without an answer"
    started = time.monotonic()
    await asyncio.to_thread(docker, "stop", "-t", str(STOP_SECONDS), CONTAINER)
    print(f"Stopped in {time.monotonic() - started:.1f} s")
    await client.disconnect()
    return Info.from_event(event)


def main(image: str) -> None:
    fake = FakeTiiny()
    with tempfile.TemporaryDirectory() as folder:
        with wave.open(str(Path(folder) / "voice.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(3)
            w.setframerate(24000)
            w.writeframes((b"\x00\x00\x20" * 12 + b"\x00\x00\xe0" * 12) * 5000)  # 5 s of 1 kHz
        print("Image:", docker("run", "--rm", image, "python", "-VV"))
        docker("run", "--detach", "--name", CONTAINER, "--network", "host", "--volume", f"{folder}:/config:ro",
               "--env", f"TIINY_URL={fake.url}", "--env", f"TIINY_API_KEY={KEY}", "--env", "CLONE_AUDIO=voice.wav",
               "--env", "CLONE_TEXT=A tone.", image)
        try:
            info = asyncio.run(describe_then_stop())
            code = docker("inspect", "--format", "{{.State.ExitCode}}", CONTAINER)
        finally:
            subprocess.run(["docker", "logs", CONTAINER], stderr=subprocess.STDOUT)
            subprocess.run(["docker", "rm", "--force", CONTAINER], stdout=subprocess.DEVNULL)
            fake.close()
    voices = [v.name for v in info.tts[0].voices]
    print(f"Version {info.tts[0].version}, {[m.name for m in info.asr[0].models]}, {len(voices)} voices, exit code {code}")
    assert info.asr[0].models[0].name == "Qwen/Qwen3-ASR-1.7B"
    assert "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice#vivian" in voices
    assert "Qwen/Qwen3-TTS-12Hz-1.7B-Base#@clone" in voices, "The 24-bit recording wasn't read"
    assert code == "0", "It was killed, or it ended with an error"


if __name__ == "__main__":
    main(sys.argv[1])
