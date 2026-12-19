"""A stand-in for the Tiiny Control Panel's gateway, with the speech behaviour measured on real devices."""

from __future__ import annotations

import io
import json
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
]
SPEAKERS = {"aiden", "dylan", "eric", "ono_anna", "ryan", "serena", "sohee", "uncle_fu", "vivian"}


def wav(seconds: float, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * int(rate * seconds))
    return buf.getvalue()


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
                    seconds = 0.3 * len(req["input"].split())
                    if fake.short_audio_next:
                        fake.short_audio_next -= 1
                        seconds = 0.01
                    data = wav(seconds)
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
