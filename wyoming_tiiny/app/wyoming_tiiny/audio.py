"""Audio helpers: 24-bit audio as 16-bit, and shortening long silences in the Tiiny's speech as it arrives in pieces.

The Tiiny's voices leave long pauses: about 1.4 s a couple of seconds into an answer, 1.3 to 1.5 s between sentences and
0.65 s at the end (Supertonic 3, measured). Those pauses are digital zero, so a fixed loudness threshold finds them.
Standard library only: audioop is gone from Python 3.13.
"""

from __future__ import annotations

import sys
from array import array
from dataclasses import replace

from wyoming.audio import AudioChunk

WINDOW_SECONDS = 0.01  # loudness is judged per 10 ms
SILENCE_PEAK = 328     # a window whose loudest sample is below this (about 1% of 16-bit full scale) is silent


def without_24_bit(chunk: AudioChunk) -> AudioChunk:
    """A 24-bit chunk as 16-bit, any other chunk as it is. From Python 3.13 on the wyoming package converts audio with
    its own code, which can't read 24-bit samples. Little-endian: dropping each sample's first byte leaves its upper 16
    bits, exactly what Python's audioop did. An incomplete last frame is dropped."""
    if chunk.width != 3:
        return chunk
    data = chunk.audio[: len(chunk.audio) - len(chunk.audio) % (3 * chunk.channels)]
    out = bytearray(len(data) // 3 * 2)
    out[0::2], out[1::2] = data[1::3], data[2::3]
    return replace(chunk, width=2, audio=bytes(out))


def _peak(pcm: bytes) -> int:
    samples = array("h", pcm)
    if sys.byteorder == "big":
        samples.byteswap()  # WAV audio is little-endian
    return max(max(samples), -min(samples)) if samples else 0


class SilenceLimiter:
    """Shortens every run of silence to max_silence seconds: the run's first max_silence seconds are kept, the rest is
    dropped. feed() takes the next piece of PCM and returns what to play; flush() returns the rest at the end. A piece
    may end anywhere, even inside a sample. 16-bit audio only: any other sample width, or max_silence 0, passes
    through untouched."""

    def __init__(self, max_silence: float, rate: int, width: int, channels: int) -> None:
        self.active = width == 2 and max_silence > 0
        self.frame = width * channels
        self.window = max(1, round(rate * WINDOW_SECONDS)) * self.frame
        self.keep = round(rate * max_silence) * self.frame  # bytes of silence a run keeps
        self.run = 0        # bytes of silence in the current run so far
        self.pending = b""  # less than a window, waiting for the next piece

    def feed(self, pcm: bytes) -> bytes:
        if not self.active:
            return pcm
        data = self.pending + pcm
        end = len(data) - len(data) % self.window
        self.pending = data[end:]
        return self._shorten(data[:end])

    def flush(self) -> bytes:
        if not self.active:
            return b""
        data, self.pending = self.pending, b""
        out = self._shorten(data[: len(data) - len(data) % self.frame])  # half a frame can't be played
        self.run = 0
        return out

    def _shorten(self, data: bytes) -> bytes:
        out = bytearray()
        for start in range(0, len(data), self.window):
            window = data[start:start + self.window]
            if _peak(window) >= SILENCE_PEAK:
                self.run = 0
                out += window
            else:
                out += window[: max(0, self.keep - self.run)]
                self.run += len(window)
        return bytes(out)
