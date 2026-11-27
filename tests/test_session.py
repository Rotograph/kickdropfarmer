import asyncio
import json
import os
import stat
from datetime import UTC, datetime

import pytest
from aiohttp import web

from src.auth.session import SessionError, SessionStore, cdp_command, session_expires, session_token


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


def test_save_replaces_a_wide_session_file(tmp_path):
    path = tmp_path / "session.json"
    path.write_text("old")
    path.chmod(0o644)
    SessionStore(path).save(COOKIES)
    assert stat.S_IMODE(os.stat(tmp_path / "session.json").st_mode) == 0o600


def test_clear_removes_tmp(tmp_path):
    (tmp_path / "session.tmp").write_text("x")
    SessionStore(tmp_path / "session.json").clear()
    assert not (tmp_path / "session.tmp").exists()


@pytest.mark.parametrize(
    "expires",
    [None, -1, 0, "1800000000", float("nan"), float("inf"), True, 1e30],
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
