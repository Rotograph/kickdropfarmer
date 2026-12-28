import logging
import runpy
import signal
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.discord import payload


HOOK = "https://discord.com/api/webhooks/1/" + "x" * 20


@pytest.fixture
def dev():
    return runpy.run_path(
        str(Path(__file__).parents[1] / "scripts" / "dev_server.py"), run_name="dev"
    )


def test_dev_server_switches_use_the_miner_setters(dev, tmp_path):
    # FakeMiner borrows these setters from Miner, so it needs every helper they call.
    miner = dev["FakeMiner"](tmp_path, 8081)
    miner.set_open_cases(False)
    miner.set_session_check(False)
    miner.set_discord(events={"claimed": False})
    assert miner.settings.open_cases is False
    assert miner.settings.session_check is False
    assert miner.settings.discord_events["claimed"] is False


@pytest.mark.parametrize(("url", "result"), [(HOOK, "ok"), (HOOK + "404", "rejected")])
async def test_dev_server_answers_the_discord_test_message(dev, tmp_path, url, result):
    miner = dev["FakeMiner"](tmp_path, 8081)
    miner.set_discord(url=url)
    assert (await miner.discord.test())["result"] == result


@pytest.mark.parametrize(
    ("body", "logged"),
    [
        (payload("needs_link", "Link Sponsor"), "would post: Link Sponsor"),
        (
            payload("needs_link", "Link Sponsor", "1" * 17),
            f"would post: <@{'1' * 17}> | Link Sponsor",
        ),
        # a claim card carries fields and no description
        (payload("claimed", "Got it", fields=[("Game", "Rust")]), "Drop Claimed!"),
        # what the notifier sends after Discord rejected an embed
        ({"content": "Plain text", "allowed_mentions": {"parse": []}}, "would post: Plain text"),
    ],
)
async def test_fake_discord_logs_what_it_would_post(dev, caplog, body, logged):
    with caplog.at_level(logging.INFO, "dev"):
        await dev["FakeDiscordSession"]().post(HOOK, json=body, timeout=10, allow_redirects=False)
    assert logged in caplog.text


@pytest.mark.parametrize(("args", "port"), [([], 8081), (["--port", "8099"], 8099)])
def test_dev_server_uses_its_port_and_leaves_no_files_when_killed(
    dev, monkeypatch, tmp_path, args, port
):
    seen = {}

    def serve(app, host, port):
        seen["address"], seen["files"] = (host, port), list(tmp_path.iterdir())
        seen["page"] = TestClient(app, base_url=f"http://{host}:{port}").get("/api/history").text
        signal.raise_signal(signal.SIGTERM)  # uvicorn repeats the signal after its own shutdown

    monkeypatch.setattr(dev["uvicorn"], "run", serve)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["dev_server.py", "--password", "x" * 8, *args])
    # Ignored by default here, so a server without its own handler fails the test, not the run.
    before = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        with pytest.raises(SystemExit):
            dev["main"]()
    finally:
        signal.signal(signal.SIGTERM, before)
    assert seen["address"] == ("127.0.0.1", port)
    assert len(seen["files"]) == 1
    assert list(tmp_path.iterdir()) == []


def test_fake_pictures_come_from_the_server_itself(dev, tmp_path):
    # The CSP allows http pictures from the page's own origin only, so the port has to match.
    miner = dev["FakeMiner"](tmp_path, 8099)
    local = "http://127.0.0.1:8099/static/favicon.svg"
    assert local in [c.category_image for c in miner.campaigns]
    assert local in [c.get("image") for c in miner.claims]
    assert "127.0.0.1:8081" not in repr((miner.campaigns, miner.claims))
