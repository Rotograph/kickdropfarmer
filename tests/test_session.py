import asyncio
import json
import os
import re
import stat
import subprocess
import sys
import tracemalloc
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

from src.auth.session import (
    MAX_SESSION_BYTES,
    CDPConnection,
    SessionError,
    SessionStore,
    cdp_command,
    keep_expiry,
    kick_cookies,
    session_expires,
    session_token,
    valid_token,
)


COOKIES = [
    {"name": "session_token", "value": "abc", "domain": ".kick.com"},
    {"name": "other", "value": "x", "domain": "kick.com"},
    {"name": "session_token", "value": "evil", "domain": ".example.com"},
]


def test_session_token_picks_kick_domain():
    assert session_token(COOKIES) == "abc"
    assert session_token([{"name": "session_token", "value": "", "domain": ".kick.com"}]) is None


def test_session_token_is_url_decoded():
    # Browsers store Kick's "id|token" cookie as "id%7Ctoken"; the Bearer header needs the "|".
    cookie = {"name": "session_token", "value": "123%7Cabc", "domain": ".kick.com"}
    assert session_token([cookie]) == "123|abc"


def test_save_load_mode(tmp_path):
    store = SessionStore(tmp_path / "session.json")
    store.save(COOKIES)
    assert stat.S_IMODE(os.stat(tmp_path / "session.json").st_mode) == 0o600
    again = SessionStore(tmp_path / "session.json")
    assert again.load() == COOKIES and again.token() == "abc" and again.present


def test_clear(tmp_path):
    store = SessionStore(tmp_path / "session.json")
    store.save(COOKIES)
    store.clear()
    assert not (tmp_path / "session.json").exists() and store.token() is None


def test_corrupt_file_counts_as_no_session(tmp_path):
    (tmp_path / "session.json").write_text("nope")
    store = SessionStore(tmp_path / "session.json")
    assert store.load() is None and not store.present


def test_repr_hides_token(tmp_path):
    store = SessionStore(tmp_path / "session.json")
    store.save(COOKIES)
    assert "abc" not in repr(store)


def test_non_dict_items_count_as_no_session(tmp_path):
    (tmp_path / "session.json").write_text(json.dumps([COOKIES[0], 1]))
    store = SessionStore(tmp_path / "session.json")
    assert store.load() is None and not store.present


def test_a_session_file_over_the_limit_counts_as_no_session(tmp_path):
    path = tmp_path / "session.json"
    text = json.dumps(COOKIES).ljust(MAX_SESSION_BYTES)  # JSON allows the padding
    path.write_text(text)
    assert SessionStore(path).load() == COOKIES
    path.write_text(text + " ")
    store = SessionStore(path)
    assert store.load() is None and not store.present


def test_load_never_reads_a_huge_file_whole(tmp_path):
    path = tmp_path / "session.json"
    path.touch()
    os.truncate(path, 32 * MAX_SESSION_BYTES)  # sparse
    tracemalloc.start()
    try:
        assert SessionStore(path).load() is None
        assert tracemalloc.get_traced_memory()[1] < 4 * MAX_SESSION_BYTES
    finally:
        tracemalloc.stop()


def test_a_deeply_nested_session_file_counts_as_no_session(tmp_path):
    (tmp_path / "session.json").write_text("[" * 100_000)  # json raises RecursionError
    store = SessionStore(tmp_path / "session.json")
    assert store.load() is None and not store.present


def test_stage_swaps_the_session_in_memory_only(tmp_path):
    store = SessionStore(tmp_path / "session.json")
    store.save(COOKIES)
    fresh = [{"name": "session_token", "value": "new", "domain": ".kick.com"}]
    store.stage(fresh)
    assert store.cookies is fresh and store.token() == "new"
    assert SessionStore(store.path).load() == COOKIES  # the file still holds the old session
    store.stage(COOKIES)  # Kick refused the new one: back without a write
    assert store.token() == "abc"
    store.stage(None)
    assert not store.present and SessionStore(store.path).load() == COOKIES


@pytest.mark.parametrize(
    ("token", "valid"),
    [
        ("123|AbC9xyz", True),
        ("1|" + "a" * 510, True),
        ("1|" + "a" * 511, False),
        (None, False),
        ("", False),
        ("abc", False),
        ("1|", False),
        ("|abc", False),
        ("1%7Cabc", False),  # still encoded
        ("1|abc\n", False),
        ("1|abc\r\nX-Injected: 1", False),
        ("1|a b", False),
        ("1|2|abc", False),
        (chr(0x661) + "|abc", False),  # a digit, but not an ASCII one
    ],
)
def test_valid_token_takes_only_a_kick_session_token(token, valid):
    assert valid_token(token) is valid


def test_kick_cookies_keeps_kick_domains_and_drops_what_only_chromium_uses():
    chromium = {"size": 9, "session": True, "priority": "Medium", "sourceScheme": "Secure"}
    kept = {
        "name": "session_token",
        "value": "1%7Cabc",
        "domain": ".kick.com",
        "path": "/",
        "expires": -1,
        "secure": True,
        "httpOnly": True,
        "sameSite": "Lax",
    }
    cookies = [
        {**kept, **chromium},
        {"name": "b", "value": "v", "domain": "WWW.Kick.com"},
        {"name": "c", "value": "v", "domain": "evilkick.com"},
        {"name": "d", "value": "v", "domain": "kick.com.evil.test"},
        {"name": "e", "value": "v", "domain": ".doubleclick.net"},
        {"name": "f", "value": "v"},
    ]
    assert kick_cookies(cookies) == [kept, {"name": "b", "value": "v", "domain": "WWW.Kick.com"}]


def stored_token(value="1|abc", **extra):
    return [{"name": "session_token", "value": value, "domain": ".kick.com", **extra}]


@pytest.mark.parametrize(
    ("read", "seed", "expires"),
    [
        # the browser got the expired token without a date and kick.com gave it none either
        (stored_token("1%7Cabc", expires=-1), stored_token(expires=1000.0), 1000.0),
        (stored_token("1%7Cabc"), stored_token(expires=1000.0), 1000.0),
        (stored_token("1%7Cabc", expires=5000.0), stored_token(expires=1000.0), 5000.0),
        (stored_token("2%7Cnew", expires=-1), stored_token(expires=1000.0), -1),  # another token
        (stored_token("1%7Cabc", expires=-1), stored_token(), -1),  # nothing to keep
        (stored_token("1%7Cabc", expires=-1), [], -1),
    ],
)
def test_keep_expiry_restores_the_stored_date_only_for_the_same_token(read, seed, expires):
    keep_expiry(read, seed)
    assert read[0].get("expires") == expires
    keep_expiry([], seed)  # no session in the browser: nothing to do


def test_the_browser_code_does_not_load_aiohttp_at_import():
    code = "import sys, src.kick.browser_watch; sys.exit('aiohttp' in sys.modules)"
    root = Path(__file__).parents[1]
    assert subprocess.run([sys.executable, "-c", code], cwd=root, check=False).returncode == 0


async def fake_browser(mode):
    async def version(request):
        port = request.url.port
        if mode == "missing":
            return web.json_response({})
        if mode == "badtype":
            return web.json_response({"webSocketDebuggerUrl": 123})
        refused = {
            "userinfo": f"ws://127.0.0.1:x@localhost:{port}/ws",
            "userpass": f"ws://u:p!@127.0.0.1:{port}/ws",
            "emptyuser": f"ws://@127.0.0.1:{port}/ws",
            "evilhost": f"ws://127.0.0.1.evil.test:{port}/ws",
            "noport": "ws://127.0.0.1/ws",
            "bigport": "ws://127.0.0.1:99999/ws",
            "badport": "ws://127.0.0.1:abc/ws",
            "fullwidth": f"ws://１２７.0.0.1:{port}/ws",  # normalises to 127.0.0.1
            "ideographic": f"ws://127。0.0.1:{port}/ws",  # an ideographic dot
        }
        if mode in refused:
            return web.json_response({"webSocketDebuggerUrl": refused[mode]})
        host = "evil.example" if mode == "owner" else "127.0.0.1"
        return web.json_response({"webSocketDebuggerUrl": f"ws://{host}:{port}/ws"})

    async def ws_handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        req = await ws.receive_json()
        if mode == "flood":
            while not ws.closed:
                await ws.send_json({"id": 2})
                await asyncio.sleep(0.01)
            return ws
        await ws.send_json([1])
        await ws.send_json({"id": 99, "result": {"other": True}})
        if mode == "error":
            await ws.send_json({"id": req["id"], "error": {"message": "boom"}})
        else:
            await ws.send_json({"id": req["id"], "result": {"method": req["method"]}})
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/json/version", version)
    app.router.add_get("/ws", ws_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


async def test_cdp_command_returns_result_for_id_1():
    runner, address = await fake_browser("ok")
    try:
        assert await cdp_command(address, "Storage.getCookies") == {"method": "Storage.getCookies"}
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("error", "BROWSER_PROTOCOL"),
        ("owner", "BROWSER_OWNER"),
        ("missing", "BROWSER_START"),
        ("badtype", "BROWSER_START"),
        ("userinfo", "BROWSER_OWNER"),
        ("userpass", "BROWSER_OWNER"),
        ("emptyuser", "BROWSER_OWNER"),
        ("evilhost", "BROWSER_OWNER"),
        ("noport", "BROWSER_OWNER"),
        ("bigport", "BROWSER_OWNER"),
        ("badport", "BROWSER_OWNER"),
        ("fullwidth", "BROWSER_OWNER"),
        ("ideographic", "BROWSER_OWNER"),
    ],
)
async def test_cdp_command_errors(mode, code):
    runner, address = await fake_browser(mode)
    try:
        with pytest.raises(SessionError) as info:
            await cdp_command(address, "Storage.getCookies")
        assert info.value.code == code and str(info.value) == code
    finally:
        await runner.cleanup()


async def test_cdp_command_times_out_on_flood():
    runner, address = await fake_browser("flood")
    try:
        with pytest.raises(SessionError) as info:
            await asyncio.wait_for(cdp_command(address, "X", timeout=0.5), 2)
        assert info.value.code == "BROWSER_PROTOCOL"
    finally:
        await runner.cleanup()


async def echo(ws, data):
    await ws.send_json({"id": data["id"], "result": {"ran": data["method"], **data["params"]}})


@asynccontextmanager
async def cdp_server(reply=echo):
    """A loopback DevTools endpoint that records what reaches it. `reply` answers each command."""
    seen = SimpleNamespace(address="", status=200, versions=0, sockets=[], commands=[])

    async def version(request):
        seen.versions += 1
        endpoint = f"ws://127.0.0.1:{request.url.port}/ws"
        return web.json_response({"webSocketDebuggerUrl": endpoint}, status=seen.status)

    async def socket(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        seen.sockets.append(ws)
        async for message in ws:
            data = message.json()
            seen.commands.append((data["method"], data["params"]))
            await reply(ws, data)
        return ws

    app = web.Application()
    app.router.add_get("/json/version", version)
    app.router.add_get("/ws", socket)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    seen.address = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    try:
        yield seen
    finally:
        await runner.cleanup()


def methods(browser):
    return [method for method, _ in browser.commands]


OWNER_CHECK = "SystemInfo.getProcessInfo"


async def test_a_connection_runs_every_command_over_one_socket():
    proofs = []
    async with cdp_server() as browser:
        cdp = CDPConnection(browser.address, proofs.append)
        assert await cdp.command("A", {"x": 1}) == {"ran": "A", "x": 1}
        assert await cdp.command("B") == {"ran": "B"}
        await cdp.close()
    assert browser.versions == len(browser.sockets) == 1
    assert methods(browser) == [OWNER_CHECK, "A", "B"] and proofs == [{"ran": OWNER_CHECK}]


async def test_a_lost_socket_is_replaced_by_one_that_proves_its_owner_again():
    async def reply(ws, data):
        await (ws.close() if data["method"] == "crash" else echo(ws, data))

    proofs = []
    async with cdp_server(reply) as browser:
        cdp = CDPConnection(browser.address, proofs.append)
        with pytest.raises(SessionError, match="BROWSER_PROTOCOL"):
            await cdp.command("crash")
        assert await cdp.command("A") == {"ran": "A"}
        # lost between two commands: noticed by the next one, which is never sent twice
        browser.sockets[1]._req.transport.abort()
        await asyncio.sleep(0.05)
        with pytest.raises(SessionError, match="BROWSER_PROTOCOL"):
            await cdp.command("B")
        assert await cdp.command("C") == {"ran": "C"}
        await cdp.close()
    assert methods(browser) == [OWNER_CHECK, "crash", OWNER_CHECK, "A", OWNER_CHECK, "C"]
    assert len(proofs) == len(browser.sockets) == 3


async def test_a_foreign_browser_gets_no_command_however_often_we_ask():
    def refuse(_data):
        raise SessionError("BROWSER_OWNER")

    refusals = []  # kept, so that no garbage collection closes the sockets for us
    async with cdp_server() as browser:
        cdp = CDPConnection(browser.address, refuse)
        for _ in range(2):
            with pytest.raises(SessionError, match="BROWSER_OWNER") as info:
                await cdp.command("Storage.getCookies")
            refusals.append(info)
        await asyncio.sleep(0.05)
        assert [ws.closed for ws in browser.sockets] == [True, True]
    assert methods(browser) == [OWNER_CHECK] * 2


async def test_a_cancelled_owner_check_leaves_no_unproven_socket():
    hang = asyncio.Event()

    async def reply(ws, data):
        if not hang.is_set():
            hang.set()
            return  # the first owner check is never answered
        await echo(ws, data)

    async with cdp_server(reply) as browser:
        cdp = CDPConnection(browser.address, lambda data: None)
        task = asyncio.create_task(cdp.command("A"))
        await asyncio.wait_for(hang.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await cdp.command("B") == {"ran": "B"}
        await cdp.close()
    assert methods(browser) == [OWNER_CHECK, OWNER_CHECK, "B"] and len(browser.sockets) == 2


async def test_an_error_reply_keeps_the_socket():
    async def reply(ws, data):
        if data["method"] == "bad":
            await ws.send_json({"id": data["id"], "error": {"message": "secret cookie value"}})
        else:
            await echo(ws, data)

    async with cdp_server(reply) as browser:
        cdp = CDPConnection(browser.address)
        with pytest.raises(SessionError) as info:
            await cdp.command("bad")
        assert str(info.value) == info.value.code == "BROWSER_PROTOCOL"
        assert await cdp.command("A") == {"ran": "A"}
        await cdp.close()
    assert len(browser.sockets) == 1


async def test_a_reply_that_comes_too_late_is_not_taken_for_the_next_one():
    late = []

    async def reply(ws, data):
        if data["method"] == "slow":
            late.append(data)
            await ws.send_json({"id": True, "result": {}})  # in Python True == 1, the first id
            return
        await echo(ws, late[0])
        await ws.send_json({"method": "Target.targetCreated", "params": {}})  # an event
        await ws.send_bytes(b"\x00")
        await echo(ws, data)

    async with cdp_server(reply) as browser:
        cdp = CDPConnection(browser.address)
        with pytest.raises(SessionError, match="BROWSER_PROTOCOL"):
            await cdp.command("slow", timeout=0.05)
        assert await cdp.command("next") == {"ran": "next"}
        await cdp.close()
    assert len(browser.sockets) == 1


async def test_a_connection_waits_for_a_starting_browser_without_a_socket():
    async with cdp_server() as browser:
        browser.status = 503
        cdp = CDPConnection(browser.address)
        with pytest.raises(SessionError, match="BROWSER_START"):
            await cdp.command("A")
        browser.status = 200
        assert await cdp.command("A") == {"ran": "A"}
        await cdp.close()
    assert browser.versions == 2 and len(browser.sockets) == 1


async def test_close_never_waits_for_a_browser_that_hangs():
    async def reply(ws, data):
        await echo(ws, data)
        await asyncio.Event().wait()  # reads nothing more, so a close frame stays unanswered

    async with cdp_server(reply) as browser:
        cdp = CDPConnection(browser.address)
        await cdp.command("A")
        await asyncio.wait_for(cdp.close(), 0.5)
        await cdp.close()  # twice is fine
    await CDPConnection("http://127.0.0.1:9").close()  # and so is one that never opened


def test_save_replaces_a_wide_session_file(tmp_path):
    path = tmp_path / "session.json"
    path.write_text("old")
    path.chmod(0o644)
    SessionStore(path).save(COOKIES)
    assert stat.S_IMODE(os.stat(tmp_path / "session.json").st_mode) == 0o600


def test_clear_removes_what_a_hard_stop_left_of_a_save(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "session.json")
    with monkeypatch.context() as patch:  # the power goes between the write and the rename
        patch.setattr("src.config.os.replace", lambda *_: None)
        patch.setattr("src.config.Path.unlink", lambda *_a, **_k: None)
        store.save([{"name": "session_token", "value": "1|abc", "domain": ".kick.com"}])
    assert "1|abc" in next(tmp_path.iterdir()).read_text()
    store.clear()
    assert list(tmp_path.iterdir()) == []


def test_clear_removes_tmp(tmp_path):
    (tmp_path / "session.tmp").write_text("x")
    SessionStore(tmp_path / "session.json").clear()
    assert not (tmp_path / "session.tmp").exists()


@pytest.mark.parametrize(
    "expires",
    [None, -1, 0, "1800000000", float("nan"), float("inf"), True, 1e30, 10**400],
)
def test_session_expires_unusable_values_are_none(expires):
    cookie = {"name": "session_token", "value": "a", "domain": ".kick.com", "expires": expires}
    assert session_expires([cookie]) is None


def test_session_expires_wrong_domain_or_name_is_none():
    cookies = [
        {"name": "session_token", "value": "a", "domain": ".example.com", "expires": 1800000000},
        {"name": "other", "value": "a", "domain": ".kick.com", "expires": 1800000000},
    ]
    assert session_expires(cookies) is None


def test_session_expires_reads_the_kick_session_cookie_in_utc():
    cookies = [
        {"name": "session_token", "value": "e", "domain": ".example.com", "expires": 1},
        {"name": "session_token", "value": "a", "domain": "www.kick.com", "expires": 1800000000.5},
    ]
    assert session_expires(cookies) == datetime(2027, 1, 15, 8, 0, 0, 500000, tzinfo=UTC)


def test_the_hand_written_session_of_the_readme_signs_in(tmp_path):
    row = next(
        line
        for line in Path("README.md").read_text("utf-8").splitlines()
        if "by hand" in line and "session.json" in line
    )
    text = re.search(r"`(\[?\{\"name\".*?)`", row)[1].replace("\\|", "|")
    path = tmp_path / "session.json"
    path.write_text(json.dumps(json.loads(text.replace("<id>", "1").replace("<token>", "abc"))))
    assert SessionStore(path).load() is not None
