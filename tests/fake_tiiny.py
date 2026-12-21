"""A stand-in for the Tiiny Control Panel's gateway, with the speech behaviour measured on real devices."""

from __future__ import annotations

import io
import json
import re
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = "tiiny_test_key"
MODELS = [
    {"id": "Qwen/Qwen4-35B-A3B", "type": "text generation", "loaded": True},
    {"id": "Qwen/Qwen3-ASR-1.7B", "type": "ASR", "loaded": True},
    {"id": "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice", "type": "text-to-speech", "loaded": True},
    {"id": "Qwen/Qwen3-TTS-12Hz-1.7B-Base", "type": "text-to-speech", "loaded": False},
    {"id": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign", "type": "text-to-speech", "loaded": False},
]
SPEAKERS = {"aiden", "dylan", "eric", "ono_anna", "ryan", "serena", "sohee", "uncle_fu", "vivian"}
RATE = 24000
SPEECH = b"\x00\x20"  # one sample of "speech": a quarter of full scale, well above the silence threshold
SECONDS_PER_WORD = 0.3


def wav(seconds: float, rate: int = RATE) -> bytes:
    return wav_of(SPEECH * int(rate * seconds), rate)


def wav_of(pcm: bytes, rate: int = RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def streaming_wav(pcm: bytes, rate: int = RATE) -> bytes:
    """A WAV as the Tiiny streams it: the RIFF and data sizes are 0xFFFFFFFF ("until the end")."""
    data = bytearray(wav_of(pcm, rate))
    data[4:8] = data[40:44] = b"\xff\xff\xff\xff"
    return bytes(data)


class FakeTiiny:
    def __init__(self) -> None:
        self.speech_requests: list[dict] = []
        self.transcriptions: list[bytes] = []
        self.fail_next_speech = 0  # answer this many speech requests with 500 first
        self.refuse_language = False
        self.transcript = "turn on the kitchen lights"
        self.short_audio_next = 0  # answer this many speech requests with a near-empty WAV (as up to 0.1.39)
        self.speech_delay = 0.0
        self.capabilities_delay = 0.0  # seconds /v1/capabilities hangs before its 404
        # "stream": true answers: a streaming-style WAV sent in this many pieces (cut so samples are split too)
        self.stream_pieces = 5
        self.silence = 0.0  # seconds of digital silence before the speech and after each sentence
        self.break_next_stream = 0  # cut this many streamed answers off (connection dropped) ...
        self.break_at = 0           # ... after this many bytes of the WAV
        self.runaway = 0.0  # seconds of extra speech after the text's, as a voice-design model that repeats itself
        self.aborted_streams = 0  # streamed answers the client hung up on part-way
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # quiet
                pass

            def _json(self, status, data):
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authorized(self):
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    self.close_connection = True  # the request body (if any) is left unread
                    self._json(401, {"error": {"message": "That key isn't valid (any more)."}})
                    return False
                return True

            def do_GET(self):
                if not self._authorized():
                    return
                if self.path == "/v1/models":
                    return self._json(200, {"object": "list", "data": MODELS})
                if self.path.startswith("/v1/capabilities"):
                    time.sleep(fake.capabilities_delay)
                self._json(404, {"error": {"message": f"The Tiiny gateway doesn't offer GET {self.path}."}})

            def do_POST(self):
                if not self._authorized():
                    return
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/v1/audio/transcriptions":
                    fake.transcriptions.append(body)
                    if fake.refuse_language and b'name="language"' in body:
                        return self._json(400, {"error": {"message": "Language hints are not supported by the "
                                                                     "selected ASR model; use language=auto"}})
                    if b"RIFF" not in body:
                        return self._json(400, {"error": {"message": "no audio"}})
                    return self._json(200, {"text": fake.transcript})
                if self.path == "/v1/audio/speech":
                    with fake._lock:
                        fake.active += 1
                        fake.max_active = max(fake.max_active, fake.active)
                    try:
                        return self._speech(json.loads(body))
                    finally:
                        with fake._lock:
                            fake.active -= 1
                self._json(404, {"error": {"message": "not found"}})

            def _speech(self, req):
                    time.sleep(fake.speech_delay)
                    fake.speech_requests.append(req)
                    if fake.fail_next_speech:
                        fake.fail_next_speech -= 1
                        return self._json(500, {"error": {"message": "The upstream TTS model failed."}})
                    if not req["input"].endswith(" ") or req["input"].rstrip()[-1] not in ".!?…":
                        return self._json(500, {"error": {"message": "The upstream TTS model failed."}})
                    if "voice" in req and req["voice"] not in SPEAKERS:
                        return self._json(400, {"error": {"message": f"Unsupported speaker: {req['voice']}"}})
                    if req["model"].endswith("Base") and not (req.get("ref_audio") and req.get("ref_text")):
                        return self._json(400, {"error": {"message": "ref_audio and ref_text are required"}})
                    if req["model"].endswith("VoiceDesign") and not req.get("instruct"):
                        return self._json(400, {"error": {"message": "instruct is required"}})
                    pcm = fake.speech_for(req["input"]) + SPEECH * int(RATE * fake.runaway)
                    if fake.short_audio_next:
                        fake.short_audio_next -= 1
                        pcm = SPEECH * int(RATE * 0.01)
                    if not req.get("stream"):
                        data = wav_of(pcm)
                        self.send_response(200)
                        self.send_header("Content-Type", "audio/wav")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
                    data = streaming_wav(pcm)
                    cut = len(data)
                    if fake.break_next_stream:
                        fake.break_next_stream -= 1
                        cut = fake.break_at
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    step = len(data) // fake.stream_pieces | 1  # odd: pieces end in the middle of a sample
                    for start in range(0, cut, step):
                        piece = data[start:min(start + step, cut)]
                        try:
                            self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
                            self.wfile.flush()
                        except OSError:  # the client hung up
                            fake.aborted_streams += 1
                            self.close_connection = True
                            return
                        time.sleep(0.01)
                    if cut < len(data):
                        self.close_connection = True  # no closing chunk: the client sees a broken stream
                        return
                    self.wfile.write(b"0\r\n\r\n")

        Handler.protocol_version = "HTTP/1.1"  # for chunked streaming
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def speech_for(self, text: str) -> bytes:
        """The fake's speech for a text: SECONDS_PER_WORD of loud samples per word, sentence by sentence, with
        self.silence seconds of zeros before the first sentence and after each one."""
        gap = bytes(2 * int(RATE * self.silence))
        out = bytearray(gap)
        for sentence in re.split(r"(?<=[.!?…])\s+", text.strip()):
            out += SPEECH * int(RATE * SECONDS_PER_WORD * len(sentence.split())) + gap
        return bytes(out)

    def close(self) -> None:
        self.server.shutdown()
