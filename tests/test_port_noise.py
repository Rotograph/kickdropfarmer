"""The port is open to the whole network: what anyone sends there must not write the log."""

import asyncio
import json
import logging
import socket

import h11
import pytest
import uvicorn

import src.__main__ as entry
from tests.conftest import FakeMiner


class QuietMiner(FakeMiner):
    def __init__(self, _settings, _path, _api, sessions, _login, **_kwargs):
        super().__init__(sessions)

    async def run(self):
        await asyncio.Event().wait()

    async def accept_cookies(self, cookies):
        pass


class NoHTTP:
    def __init__(self, _token):
        pass

    async def close(self):
        pass


TLS_HELLO = b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03" + bytes(32)
GET = b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n"
CHUNKED = GET + b"Transfer-Encoding: chunked\r\n\r\n"
HALF_EMOJI = b'{"password":"\\ud800","remember":false}'
LOGIN = (
    b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\nX-KDM-Request: 1\r\n"
    b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n%s"
)

SENT = {
    "tls-hello": [TLS_HELLO],
    "h2c-upgrade": [GET + b"Connection: Upgrade\r\nUpgrade: h2c\r\n\r\n"],
    "broken-body": [CHUNKED + b"ZZZ\r\n\r\n"],
    "broken-body-after-the-answer": [CHUNKED, b"ZZZ\r\n\r\n"],
    "half-an-emoji-as-password": [LOGIN % (len(HALF_EMOJI), HALF_EMOJI)],
}


@pytest.mark.parametrize("sent", SENT.values(), ids=SENT.keys())
async def test_junk_on_the_port_does_not_write_a_log_line_each_time(tmp_path, monkeypatch, sent):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("PORT", str(port))
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)
    monkeypatch.setattr(entry, "DATA_DIR", tmp_path / "data")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "web_auth.json").write_text(
        json.dumps({"version": 1, "password_hash": f"scrypt${'0' * 32}${'0' * 64}", "sessions": {}})
    )
    monkeypatch.setattr(entry, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(entry, "Miner", QuietMiner)
    monkeypatch.setattr(entry, "KickHTTP", NoHTTP)
    monkeypatch.setattr(entry, "KickAPI", lambda _http: None)
    servers, got = [], []

    class Server(uvicorn.Server):
        def __init__(self, config):
            super().__init__(config)
            servers.append(self)

    monkeypatch.setattr(uvicorn, "Server", Server)
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    levels = {
        name: logging.getLogger(name).level
        for name in ("uvicorn.error", "uvicorn.access", "uvicorn.asgi")
    }
    task = asyncio.create_task(entry.main())
    try:
        async with asyncio.timeout(15):
            while not (servers and servers[0].started):
                assert not task.done(), task
                await asyncio.sleep(0.05)
        for _ in range(250):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            for at, part in enumerate(sent):
                writer.write(part)
                await writer.drain()
                answer = await asyncio.wait_for(reader.read(2000), 5)
                if at == 0:
                    got.append(answer)
            writer.close()
    finally:
        if servers:
            servers[0].should_exit = True
        await asyncio.wait_for(task, 30)
        for handler in root.handlers[:]:
            if handler not in handlers:
                root.removeHandler(handler)
                handler.close()
        root.setLevel(level)
        for name, old in levels.items():
            logging.getLogger(name).setLevel(old)
    lines = (tmp_path / "logs" / "miner.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) < 5, f"{len(lines)} log lines after 250 connections, the last: {lines[-1]}"
    assert len(got) == 250 and all(got)  # every one was answered: the server did not just hang up


def test_a_response_the_app_gets_wrong_stays_in_the_log():
    error = h11.LocalProtocolError("Too little data for declared Content-Length")
    record = logging.LogRecord(
        "uvicorn.error", logging.ERROR, "", 0, "x", None, (type(error), error, None)
    )
    assert entry.not_a_broken_request(record)
