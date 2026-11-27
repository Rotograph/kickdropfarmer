import asyncio
import json
import re
import socket
from types import SimpleNamespace

import pytest
from aiohttp import WSMsgType, web
from curl_cffi import CurlError, CurlOpt
from curl_cffi.requests import AsyncSession

import src.kick.viewer as viewer
from src.kick.http import AuthError, KickError
from src.kick.models import ChannelInfo
from src.kick.viewer import ViewerWatch, handshake_frame, ping_frame, watch_frame


def test_frames_use_numbers():
    assert json.loads(handshake_frame(5)) == {
        "type": "channel_handshake",
        "data": {"message": {"channelId": 5}},
    }
    assert json.loads(ping_frame()) == {"type": "ping"}
    msg = json.loads(watch_frame(5, 9))["data"]["message"]
    assert msg == {"name": "tracking.user.watch.livestream", "channel_id": 5, "livestream_id": 9}
    assert isinstance(msg["livestream_id"], int)


class FakeAPI:
    def __init__(self):
        self.tokens = 0

    async def viewer_token(self):
        self.tokens += 1
        return f"tok{self.tokens}"


async def fake_server(received, drop_first=False, send=(), pong=False):
    seen = {"connections": 0, "tokens": [], "origins": []}

    async def handler(request):
        seen["connections"] += 1
        seen["tokens"].append(request.query.get("token"))
        seen["origins"].append(request.headers.get("Origin"))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        for frame in send:
            await (ws.send_bytes(frame) if isinstance(frame, bytes) else ws.send_str(frame))
        if drop_first and seen["connections"] == 1:
            msg = await ws.receive()
            received.append(json.loads(msg.data))
            await ws.close()
            return ws
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                received.append(json.loads(msg.data))
                if pong and received[-1]["type"] == "ping":
                    await ws.send_str('{"type":"pong"}')
        return ws

    app = web.Application()
    app.router.add_get("/ws", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"ws://127.0.0.1:{port}/ws", seen


async def test_sends_handshake_watch_and_reconnects():
    received = []
    runner, url, seen = await fake_server(received, drop_first=True)
    watch = ViewerWatch(
        FakeAPI(),
        ChannelInfo("s", 5, 9, True, [7]),
        url=url,
        handshake_every=0.05,
        watch_every=0.1,
        backoff_start=0.05,
    )
    task = asyncio.create_task(watch.run())
    await asyncio.sleep(0.8)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await runner.cleanup()
    types = [m["type"] for m in received]
    assert types[0] == "channel_handshake"
    assert types.count("channel_handshake") >= 3
    assert "user_event" in types and "ping" in types
    assert seen["connections"] >= 2
    assert seen["tokens"][:2] == ["tok1", "tok2"]  # fresh token per connection
    assert seen["origins"][0] == "https://kick.com"


async def close_server(connections, after_initial_frames):
    async def handler(request):
        connections.append(request.query.get("token"))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        for _ in range(2 if after_initial_frames else 0):
            await ws.receive()
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/ws", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"ws://127.0.0.1:{port}/ws"


async def run_against_closing_server(window, after_initial_frames=False, on_lost=None):
    connections = []
    runner, url = await close_server(connections, after_initial_frames)
    watch = ViewerWatch(
        FakeAPI(),
        ChannelInfo("s", 5, 9, True, [7]),
        url=url,
        handshake_every=10,
        watch_every=10,
        backoff_start=0.05,
        on_lost=on_lost,
    )
    task = asyncio.create_task(watch.run())
    await asyncio.sleep(window)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await runner.cleanup()
    return connections


async def test_receiver_notices_server_close():
    # The server closes after the two initial frames and no send follows within the window,
    # so only the receiver can see the close.
    assert len(await run_against_closing_server(0.5, after_initial_frames=True)) >= 2


async def test_instant_close_keeps_backing_off():
    assert len(await run_against_closing_server(0.5)) <= 5


def test_not_live_channel_rejected():
    with pytest.raises(ValueError, match="not live"):
        ViewerWatch(FakeAPI(), ChannelInfo("s", 5, None, False, []))
    with pytest.raises(ValueError, match="not live"):  # the viewer frames carry the channel id
        ViewerWatch(FakeAPI(), ChannelInfo("a", 0, 2, True, [7]))


async def test_viewer_calls_on_lost_per_drop():
    lost = []
    connections = await run_against_closing_server(0.3, on_lost=lambda: lost.append(1))
    assert len(lost) >= 2
    assert len(lost) <= len(connections)  # one call per lost connection, before the backoff sleep
    await run_against_closing_server(0.2)  # on_lost=None works


async def test_frame_types_from_kick_are_logged_once_and_contents_never(caplog):
    viewer._frame_types_logged.clear()
    send = (
        '{"type": "connected", "data": {"token": "SECRET-TOKEN"}}',
        '{"type": "pong"}',
        '{"type": "pong"}',
        '{"type": 5, "data": "SECRET-TOKEN"}',
        "SECRET-TOKEN not json",
        b"\x00SECRET-TOKEN",
    )
    runner, url, _ = await fake_server([], send=send)
    watch = ViewerWatch(FakeAPI(), ChannelInfo("s", 5, 9, True, [7]), url=url, handshake_every=10)
    assert watch.silent_for() is None
    caplog.set_level("INFO", logger="src.kick.viewer")
    task = asyncio.create_task(watch.run())
    for _ in range(100):
        await asyncio.sleep(0.02)
        if len(caplog.records) >= 4:
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await runner.cleanup()
    lines = [r.getMessage() for r in caplog.records]
    assert lines == [
        "Viewer frame from Kick: connected",
        "Viewer frame from Kick: pong",
        "Viewer frame from Kick: text",
        "Viewer frame from Kick: binary",
    ]
    assert "SECRET" not in caplog.text
    silent = watch.silent_for()
    assert silent is not None and 0 <= silent < 5


@pytest.mark.parametrize(
    ("kind", "logged"),
    [
        ("x" * 60, "x" * 40),
        ("chat.message:v1-x", "chat.message:v1-x"),
        ("a\nINFO fake: token=abc", "other"),
        ("\x1b[31mred", "other"),
        ("caf\u00e9", "other"),
        ("", "other"),
    ],
)
def test_frame_type_is_short_and_plain(kind, logged):
    assert viewer.frame_type(json.dumps({"type": kind}).encode(), 1) == logged


async def watch_for(url, seconds, silence_timeout):
    watch = ViewerWatch(
        FakeAPI(),
        ChannelInfo("s", 5, 9, True, [7]),
        url=url,
        handshake_every=0.1,
        watch_every=0.1,
        backoff_start=0.05,
        silence_timeout=silence_timeout,
    )
    task = asyncio.create_task(watch.run())
    await asyncio.sleep(seconds)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_a_silent_connection_is_dropped_and_reconnected(caplog):
    received = []
    runner, url, seen = await fake_server(received, send=['{"type":"pong"}'])  # then silent
    caplog.set_level("WARNING", logger="src.kick.viewer")
    await watch_for(url, 1.0, silence_timeout=0.3)
    await runner.cleanup()
    assert seen["connections"] >= 2
    # A dead socket is not a routine close: it stays a warning however long it lived.
    lost = [r for r in caplog.records if "no frame from Kick for 0.3s after" in r.getMessage()]
    assert lost and all(r.levelname == "WARNING" for r in lost)


async def test_a_connection_that_never_sent_a_frame_is_left_to_the_stall_check():
    # Timing out such a connection would reset the backoff every time (it lived a full
    # watch interval) and reconnect forever if Kick stopped answering pings altogether.
    received = []
    runner, url, seen = await fake_server(received)  # accepts, never sends a frame
    await watch_for(url, 1.0, silence_timeout=0.1)
    await runner.cleanup()
    assert seen["connections"] == 1


async def closing_server(code, after):
    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await asyncio.sleep(after)
        await ws.close(code=code)
        return ws

    app = web.Application()
    app.router.add_get("/ws", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"ws://127.0.0.1:{port}/ws"


async def lost_records(caplog, after, watch_every):
    runner, url = await closing_server(4000, after)
    caplog.set_level("INFO", logger="src.kick.viewer")
    watch = ViewerWatch(
        FakeAPI(),
        ChannelInfo("s", 5, 9, True, [7]),
        url=url,
        handshake_every=10,
        watch_every=watch_every,
        backoff_start=5,
    )
    task = asyncio.create_task(watch.run())
    for _ in range(100):
        await asyncio.sleep(0.02)
        if any("connection lost" in r.getMessage() for r in caplog.records):
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await runner.cleanup()
    return [r for r in caplog.records if "connection lost" in r.getMessage()]


async def test_a_close_after_a_long_connection_is_info_with_code_and_age(caplog):
    # Kick may close long-lived sockets; the close code and age show when and how.
    (record,) = await lost_records(caplog, after=0.3, watch_every=0.1)
    assert record.levelname == "INFO"
    assert re.fullmatch(
        r"Viewer connection lost \(WebSocketClosed 4000 after \ds\), retrying in 5s",
        record.getMessage(),
    )


async def test_a_close_soon_after_connecting_stays_a_warning(caplog):
    (record,) = await lost_records(caplog, after=0, watch_every=10)
    assert record.levelname == "WARNING"
    assert record.getMessage().startswith("Viewer connection lost (WebSocketClosed 4000 after 0s)")


class FailingWatch(ViewerWatch):
    error: Exception

    async def _loop(self, ws):
        await asyncio.sleep(0.2)
        raise self.error


@pytest.mark.parametrize(
    ("error", "level", "reason"),
    [
        (CurlError("reset", 56), "INFO", "CurlError 56"),
        (CurlError("no code"), "INFO", "CurlError"),
        (CurlError("odd code", "abc"), "INFO", "CurlError"),  # kept reconnecting, code dropped
        (ConnectionResetError(), "INFO", "ConnectionResetError"),
        (KeyError("x"), "WARNING", "KeyError"),  # a bug of ours is never routine
    ],
)
async def test_a_long_lived_drop_is_info_only_for_network_errors(caplog, error, level, reason):
    runner, url = await closing_server(1000, after=0.5)  # outlives the 0.2 s FailingWatch
    caplog.set_level("INFO", logger="src.kick.viewer")
    watch = FailingWatch(
        FakeAPI(), ChannelInfo("s", 5, 9, True, [7]), url=url, watch_every=0.1, backoff_start=5
    )
    watch.error = error
    task = asyncio.create_task(watch.run())
    for _ in range(100):
        await asyncio.sleep(0.02)
        if caplog.records:
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await runner.cleanup()
    (record,) = caplog.records
    assert record.levelname == level
    assert re.fullmatch(
        rf"Viewer connection lost \({reason} after \ds\), retrying in 5s", record.getMessage()
    )


async def test_a_failed_token_request_is_a_warning_without_an_age(caplog):
    class NoToken:
        async def viewer_token(self):
            raise KickError(403)

    caplog.set_level("INFO", logger="src.kick.viewer")
    watch = ViewerWatch(NoToken(), ChannelInfo("s", 5, 9, True, [7]), backoff_start=5)
    task = asyncio.create_task(watch.run())
    for _ in range(50):
        await asyncio.sleep(0.02)
        if caplog.records:
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    (record,) = caplog.records
    assert record.levelname == "WARNING"
    assert record.getMessage() == "Viewer connection lost (KickError), retrying in 5s"


@pytest.mark.parametrize(
    ("seconds", "text"), [(0.4, "0s"), (59, "59s"), (119, "119s"), (120, "2m"), (4800, "80m")]
)
def test_connection_age_is_short(seconds, text):
    assert viewer.age_text(seconds) == text


async def test_a_connection_that_answers_pings_is_kept():
    received = []
    runner, url, seen = await fake_server(received, pong=True)
    await watch_for(url, 1.0, silence_timeout=0.3)
    await runner.cleanup()
    assert seen["connections"] == 1
    assert [m["type"] for m in received].count("ping") >= 3


CHANNEL = ChannelInfo("s", 5, 9, True, [7])


class FailingAPI(FakeAPI):
    def __init__(self, error):
        super().__init__()
        self.error = error

    async def viewer_token(self):
        await super().viewer_token()
        raise self.error


async def test_a_dead_session_token_ends_the_watch():
    api, lost = FailingAPI(AuthError(401)), []
    watch = ViewerWatch(api, CHANNEL, backoff_start=0.01, on_lost=lambda: lost.append(1))
    with pytest.raises(AuthError):
        await asyncio.wait_for(watch.run(), 5)
    assert (api.tokens, lost) == (1, [])


@pytest.mark.parametrize("api", [FailingAPI(KickError(403)), FakeAPI()])
async def test_a_failed_token_or_connect_is_retried_but_nothing_was_lost(api):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        url = f"ws://127.0.0.1:{free.getsockname()[1]}/ws"  # nobody listens once it is closed
    lost = []
    watch = ViewerWatch(api, CHANNEL, url=url, backoff_start=0.01, on_lost=lambda: lost.append(1))
    task = asyncio.create_task(watch.run())
    async with asyncio.timeout(5):
        while api.tokens < 3:
            await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert lost == []


async def test_reconnects_reuse_one_session():
    sessions, connections = [], []

    def factory():
        # One handle, as in the default session: a reconnect needs the handle of the lost one back.
        sessions.append(AsyncSession(impersonate="chrome", max_clients=1))
        return sessions[-1]

    runner, url = await close_server(connections, after_initial_frames=False)
    watch = ViewerWatch(FakeAPI(), CHANNEL, url=url, backoff_start=0.01, session_factory=factory)
    task = asyncio.create_task(watch.run())
    async with asyncio.timeout(5):
        while len(connections) < 4:
            await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await runner.cleanup()
    assert connections[:4] == ["tok1", "tok2", "tok3", "tok4"]  # still a fresh token each time
    assert len(sessions) == 1


async def test_default_session_settings():
    session = ViewerWatch(FakeAPI(), CHANNEL).session_factory()
    assert session.impersonate == "chrome"
    assert (session.timeout, session.max_clients) == ((10, 20), 1)
    assert session.curl_options[CurlOpt.LOW_SPEED_TIME] == 20
    await session.close()


async def test_an_unanswered_upgrade_is_given_up(monkeypatch):
    monkeypatch.setattr(viewer, "READ_TIMEOUT", 1)
    connections, lost = [], []
    server = await asyncio.start_server(  # takes the upgrade request, never answers it
        lambda _, writer: connections.append(writer), "127.0.0.1", 0
    )
    url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/ws"
    watch = ViewerWatch(
        FakeAPI(), CHANNEL, url=url, backoff_start=0.01, on_lost=lambda: lost.append(1)
    )
    task = asyncio.create_task(watch.run())
    try:
        async with asyncio.timeout(5):
            while len(connections) < 2:
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        for writer in connections:  # frees the worker thread of a connect that still waits
            writer.close()
        server.close()
        await asyncio.gather(task, return_exceptions=True)
    assert lost == []


async def test_the_upgrade_limit_does_not_end_a_quiet_connection(monkeypatch):
    monkeypatch.setattr(viewer, "READ_TIMEOUT", 1)
    runner, url, seen = await fake_server([])  # answers the upgrade, then never sends a frame
    await watch_for(url, 2.5, silence_timeout=60)
    await runner.cleanup()
    assert seen["connections"] == 1


async def test_an_oversized_frame_drops_the_connection(caplog):
    caplog.set_level("INFO", logger="src.kick.viewer")
    for size, connections in ((65536, 1), (65537, 2)):
        caplog.clear()
        runner, url, seen = await fake_server([], send=["x" * size])
        watch = ViewerWatch(FakeAPI(), CHANNEL, url=url, backoff_start=0.01)
        task = asyncio.create_task(watch.run())
        await asyncio.sleep(0.5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runner.cleanup()
        assert min(seen["connections"], 2) == connections
        assert ("connection lost" in caplog.text) == (connections == 2)


async def test_the_reconnect_wait_is_jittered_and_the_log_shows_the_plain_backoff(
    monkeypatch, caplog
):
    asked = []
    monkeypatch.setattr(viewer, "jittered", lambda *args: asked.append(args) or 0)
    caplog.set_level("INFO", logger="src.kick.viewer")
    api = FailingAPI(KickError(403))
    for options, jitter in (({}, 0.15), ({"jitter": 0}, 0)):
        asked.clear()
        api.tokens = 0
        task = asyncio.create_task(ViewerWatch(api, CHANNEL, **options).run())
        async with asyncio.timeout(5):
            while api.tokens < 4:
                await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert asked[:3] == [(5, jitter), (10, jitter), (20, jitter)]
    lines = [r.getMessage().split(", ")[1] for r in caplog.records[:3]]
    assert lines == ["retrying in 5s", "retrying in 10s", "retrying in 20s"]


class Stop(Exception):
    pass


async def sent_frames(monkeypatch, *, until, early=0.0, stall=None):
    """(second, type) of each frame `_send` sends on a fake clock: every send costs 50 ms, a sleep
    ends `early`, and the `stall`th frame takes 30 s."""
    start = now = 1000.1
    sent = []

    async def sleep(seconds):
        nonlocal now
        now += max(0, seconds - early)
        if now - start > until:
            raise Stop

    class Socket:
        async def send_str(self, frame):
            nonlocal now
            sent.append((round(now - start, 2), json.loads(frame)["type"]))
            now += 30 if len(sent) == stall else 0.05

    monkeypatch.setattr(viewer, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(viewer, "asyncio", SimpleNamespace(sleep=sleep))
    with pytest.raises(Stop):
        await ViewerWatch(FakeAPI(), CHANNEL)._send(Socket())
    return sent


@pytest.mark.parametrize("early", [0, 0.01])  # an event loop may wake a timer slightly early
async def test_frames_keep_to_the_clock(monkeypatch, early):
    sent = await sent_frames(monkeypatch, until=1865, early=early)
    at = {kind: [t for t, k in sent if k == kind] for _, kind in sent}
    assert at["ping"] == pytest.approx([6 + 12 * n for n in range(155)], abs=0.2)
    assert at["channel_handshake"] == pytest.approx([12 * n for n in range(156)], abs=0.2)
    assert at["user_event"] == pytest.approx([60 * n for n in range(32)], abs=0.2)


async def test_a_stalled_send_is_not_followed_by_a_burst(monkeypatch):
    sent = await sent_frames(monkeypatch, until=80, stall=3)  # the first ping, at 6 s
    assert [t for t, _ in sent[2:8]] == pytest.approx([6, 36, 42, 48, 54, 60], abs=0.2)
    assert sent[8] == (pytest.approx(60, abs=0.2), "user_event")  # the watch frame is not late


class Frames:
    def __init__(self, *frames):
        self.frames = list(frames)

    async def recv(self):
        if not self.frames:
            raise ConnectionResetError
        return self.frames.pop(0), 1


async def parsed_frames(monkeypatch, *frames):
    parsed, parse = [], viewer.frame_type
    monkeypatch.setattr(viewer, "frame_type", lambda data, f: parsed.append(data) or parse(data, f))
    watch = ViewerWatch(FakeAPI(), CHANNEL)
    with pytest.raises(ConnectionResetError):
        await watch._drain(Frames(*frames))
    assert watch.silent_for() is not None  # a frame that is not parsed still counts as life
    return parsed


async def test_a_repeated_pong_is_not_parsed_again(monkeypatch, caplog):
    monkeypatch.setattr(viewer, "_frame_types_logged", set())
    caplog.set_level("INFO", logger="src.kick.viewer")
    pong, other = b'{"type":"pong"}', b'{"type":"pong2","data":"pong"}'
    assert await parsed_frames(monkeypatch, pong, pong, other, pong, pong) == [pong, other]
    assert [r.getMessage()[24:] for r in caplog.records] == ["pong", "pong2"]


async def test_frames_are_not_parsed_once_enough_types_are_logged(monkeypatch, caplog):
    monkeypatch.setattr(viewer, "_frame_types_logged", set())
    caplog.set_level("INFO", logger="src.kick.viewer")
    frames = [json.dumps({"type": f"t{n}"}).encode() for n in range(25)]
    assert await parsed_frames(monkeypatch, *frames) == frames[:20]
    assert len(caplog.records) == 20
    assert await parsed_frames(monkeypatch, b'{"type":"new"}') == []
