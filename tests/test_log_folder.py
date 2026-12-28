"""A start with a logs/ folder that cannot be written."""

import asyncio
import logging
import socket

import src.__main__ as entry
from tests.test_port_noise import NoHTTP, QuietMiner


async def test_a_log_folder_that_cannot_be_written_does_not_end_the_miner(
    tmp_path, monkeypatch, caplog
):
    """A read-only mount or a disk that takes no new file: the dashboard and stdout still log."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("PORT", str(port))
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)
    logs = tmp_path / "logs"
    logs.mkdir(mode=0o500)
    monkeypatch.setattr(entry, "LOG_DIR", logs)
    monkeypatch.setattr(entry, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(entry, "Miner", QuietMiner)
    monkeypatch.setattr(entry, "KickHTTP", NoHTTP)
    monkeypatch.setattr(entry, "KickAPI", lambda _http: None)
    root, before = logging.getLogger(), list(logging.getLogger().handlers)
    level = root.level
    main = asyncio.create_task(entry.main())
    try:
        for _ in range(100):
            await asyncio.sleep(0.05)
            assert not main.done(), main.exception()
            try:
                async with asyncio.timeout(1):
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    writer.write(b"GET /healthz HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
                    assert b"200" in await reader.readline()
                    writer.close()
                break
            except OSError:
                continue
        else:
            raise AssertionError("never answered")
        assert "Could not open miner.log" in caplog.text
    finally:
        main.cancel()
        await asyncio.gather(main, return_exceptions=True)
        for handler in set(root.handlers) - set(before):
            root.removeHandler(handler)
        root.setLevel(level)
