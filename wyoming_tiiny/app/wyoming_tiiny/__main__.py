"""Start the Wyoming server: python -m wyoming_tiiny [flags]. See settings.py for every option."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import sys
from functools import partial

import httpx
from wyoming.server import AsyncServer, AsyncTcpServer

from . import __version__, asked_voice, settings as settings_mod
from .client import TiinyClient, TiinyError, redact_url
from .handler import Service, TiinyEventHandler

_LOGGER = logging.getLogger("wyoming_tiiny")
_BACKGROUND: set[asyncio.Task] = set()  # asyncio keeps only a weak reference to a task: hold it until it's done


def _in_background(coro) -> None:
    task = asyncio.ensure_future(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


async def announce_to_home_assistant(port: int) -> None:
    """Inside Home Assistant, tell the Supervisor where we listen, so Home Assistant offers to add the Wyoming
    integration by itself (Settings > Devices & services > Discovered)."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    uri = f"tcp://{socket.gethostname()}:{port}"
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            resp = await http.post(
                "http://supervisor/discovery",
                headers={"Authorization": f"Bearer {token}"},
                json={"service": "wyoming", "config": {"uri": uri}},
            )
        if resp.status_code < 300:
            _LOGGER.info("Announced to Home Assistant at %s", uri)
        else:
            _LOGGER.warning("Home Assistant didn't accept the announcement: %s %s", resp.status_code, resp.text[:200])
    except httpx.HTTPError as err:
        _LOGGER.warning("Couldn't announce to Home Assistant: %s", err)


async def main(argv: list[str] | None = None) -> None:
    s = settings_mod.load(argv)
    logging.basicConfig(
        level=getattr(logging, s.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _LOGGER.info("Wyoming Tiiny %s, Tiiny at %s", __version__, redact_url(s.tiiny_url))
    if not s.api_key:
        _LOGGER.warning("No API key set: the Tiiny and the Control Panel's gateway both need one")
    client = TiinyClient(s.tiiny_url, s.api_key)
    asked = asked_voice.AskedVoice(asked_voice.STATE_FILE)
    service = Service(s, client, asked)
    asked_voice.read_stdin(asked_voice.InputReader(asked))  # where Home Assistant sends a voice asked for out loud

    try:
        models = await client.models(max_age=0)
        found = [f"{m.short} ({m.kind}{'' if m.loaded else ', not loaded'})" for m in models if m.kind]
        _LOGGER.info("Speech models: %s", ", ".join(found) or "none yet")
        for kind, wanted in (("asr", s.stt_model), ("tts", s.tts_model)):
            try:
                _LOGGER.info("Using for %s: %s", "speech to text" if kind == "asr" else "text to speech",
                             (await client.pick(kind, wanted)).id)
            except TiinyError as err:
                _LOGGER.warning("%s", err)
    except TiinyError as err:
        _LOGGER.warning("%s It will be tried again on every request.", err)
    if s.described_voice_model.strip():
        _LOGGER.info("Voices asked for out loud use %s", s.described_voice_model.strip()[:100])
    if s.has_clone:
        _LOGGER.info("Cloned voice available (%d KB recording)", len(s.clone_wav or b"") // 1024)
    elif s.clone_audio:
        _LOGGER.warning("Cloned voice not available: it needs both a readable WAV recording and its transcript")

    server = AsyncServer.from_uri(s.uri)
    port = server.port if isinstance(server, AsyncTcpServer) else 0
    _LOGGER.info("Listening on %s", s.uri)
    if port:
        asyncio.get_running_loop().call_later(2, lambda: _in_background(announce_to_home_assistant(port)))

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass
    task = asyncio.create_task(server.run(partial(TiinyEventHandler, service)))
    await asyncio.wait([task, asyncio.create_task(stop.wait())], return_when=asyncio.FIRST_COMPLETED)
    task.cancel()
    await client.close()


def run() -> None:
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    run()
