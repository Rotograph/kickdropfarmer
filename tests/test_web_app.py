import asyncio
import json
import logging
import re
import socket
import threading
import time
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from src.kick.http import AuthError, KickError
from src.kick.models import Campaign, ChannelInfo, LiveChannel, Reward
from src.selection import AtRisk, Ranking, Target
from src.web.app import MAX_VIEWERS, create_app
from src.web.auth import WebAuth
from src.web.state import LogBuffer, snapshot


H = {"X-KDM-Request": "1", "Origin": "http://localhost"}


@pytest.fixture
def client_with_password(client, web_auth):
    web_auth.save(WebAuth.hash_password("test password only"), {})
    return client


def test_healthz_open(client):
    assert client.get("/healthz").status_code == 200


def test_index_replaces_version(client):
    assert "__APP_VERSION__" not in client.get("/").text


def test_state_shape(client):
    data = client.get("/api/state", headers=H).json()
    assert set(data) == {
        "miner",
        "target",
        "followed",
        "cooldowns",
        "claims_count",
        "claims_latest",
        "campaigns",
        "cases",
        "points",
        "channels",
        "channels_at",
        "channel_mode",
        "queue",
        "last_claim",
        "version",
        "discord",
        "login",
        "session",
        "logs",
    }


def test_state_lists_the_open_cases_and_the_daily_case(fake_miner, fake_login):
    row = {"name": "Sunset", "status": "in_progress", "recurrence": "daily", "progress": 5}
    fake_miner.rows, fake_miner.daily_left, fake_miner.daily_case = [row], 25, "Sunset"
    state = snapshot(fake_miner, fake_login, LogBuffer())
    assert state["cases"] == [row] and state["miner"]["daily_case"] == "Sunset"
    fake_miner.daily_left = None
    assert snapshot(fake_miner, fake_login, LogBuffer())["miner"]["daily_case"] == ""


def test_state_never_contains_token(client, fake_miner):
    fake_miner.sessions.save(
        [{"name": "session_token", "value": "SECRET123", "domain": ".kick.com"}]
    )
    assert "SECRET123" not in client.get("/api/state", headers=H).text


def test_snapshot_campaigns_and_target(fake_miner, fake_login):
    reward = Reward("r1", "Skin", "img", 60, progress=0.5)
    active = Campaign("c1", "Camp", "active", None, None, 1, "Game", "gimg", [reward], [], "link")
    expired = Campaign("c2", "Old", "expired", None, None, 1, "Game", "gimg")
    fake_miner.campaigns = [active, expired]
    fake_miner.settings.disabled_campaigns = ["c1"]
    fake_miner.target = Target(active, reward, None)
    fake_miner.target.channel = ChannelInfo("streamer", 1, 2, True, [1], "Streamer", "T", 7)
    fake_miner.followed = {"streamer"}
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert [(c["id"], c["status"]) for c in data["campaigns"]] == [
        ("c1", "active"),
        ("c2", "expired"),
    ]
    assert data["campaigns"][0]["starts_at"] is None
    assert data["campaigns"][0]["enabled"] is False
    assert data["campaigns"][0]["rewards"][0]["minutes"] == 30
    assert data["target"]["channel"] == "streamer" and data["target"]["required"] == 60
    assert data["target"]["channel_name"] == "Streamer" and data["target"]["title"] == "T"
    assert data["target"]["viewers"] == 7 and data["target"]["followed"] is True


def test_toggle_campaign(client, fake_miner):
    assert client.post("/api/campaigns/c1", json={"enabled": False}, headers=H).status_code == 200
    assert fake_miner.calls == [("set_enabled", "c1", False)]


@pytest.fixture
def authed(client_with_password):
    client_with_password.post("/api/auth/login", json={"password": "test password only"})
    return client_with_password


def test_start_stop_logout(authed, fake_miner):
    client = authed
    for path in ("start", "stop"):
        assert client.post(f"/api/miner/{path}").status_code == 200
    assert client.post("/api/session/logout").status_code == 200
    assert fake_miner.calls == [("start",), ("stop",), ("logout",)]


@pytest.mark.parametrize(
    "code,status", [("BROWSER_STATE", 409), ("BROWSER_START", 503), ("LOGIN_MISSING", 503)]
)
def test_session_error_mapping(authed, fake_login, code, status):
    client = authed
    fake_login.failure = code
    for path in ("finish", "retry"):
        response = client.post(f"/api/session/{path}")
        assert response.status_code == status
        assert response.json()["detail"] == "session_" + code.lower()


def test_post_requires_request_header(client):
    assert client.post("/api/miner/stop", headers={"X-KDM-Request": ""}).status_code in (400, 403)


def test_password_protects_api(client_with_password):
    assert client_with_password.get("/api/state", headers=H).status_code == 401


def test_vnc_refused_without_sign_in(client):
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/api/session/vnc", headers=H),
    ):
        pass


@pytest.fixture
def vnc(client_with_password, fake_login, web_auth):
    """A signed-in dashboard with a fake noVNC desktop that greets each viewer and goes quiet."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    held = []

    def serve():
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            held.append(connection)
            connection.sendall(b"RFB 003.008\n")

    threading.Thread(target=serve, daemon=True).start()
    fake_login.state, fake_login.attempt = "sign_in", 1
    fake_login.desktop = type("Desktop", (), {"port": server.getsockname()[1]})()
    client = client_with_password
    assert (
        client.post("/api/auth/login", json={"password": "test password only"}).status_code == 200
    )
    cookie = f"{WebAuth.COOKIE}={client.cookies.get(WebAuth.COOKIE)}"
    yield client, {"Host": "localhost", "Origin": "http://localhost", "Cookie": cookie}
    server.close()
    for connection in held:
        connection.close()


def closed_within(ws, seconds):
    """True when the server closes the viewer with 1008 inside `seconds`."""
    start = time.monotonic()
    with pytest.raises(WebSocketDisconnect) as error:
        while True:
            ws.receive_bytes()
    return error.value.code == 1008 and time.monotonic() - start < seconds


def leave(ws):
    """Disconnect and wait for the bridge's closing frame, its last step. The test client
    cancels the app task right after its own disconnect, which races the bridge's cleanup."""
    ws.close()
    with pytest.raises(WebSocketDisconnect):
        while True:
            ws.receive_bytes()


def test_vnc_origin_check(vnc):
    client, headers = vnc
    with client.websocket_connect("/api/session/vnc", headers=headers) as ws:
        assert ws.receive_bytes() == b"RFB 003.008\n"
        leave(ws)
    with (
        pytest.raises(WebSocketDisconnect) as error,
        client.websocket_connect(
            "/api/session/vnc", headers={**headers, "Origin": "http://evil.test"}
        ),
    ):
        pass
    assert error.value.code == 1008


def test_vnc_closes_when_dashboard_sessions_are_revoked(vnc, web_auth):
    client, headers = vnc
    with client.websocket_connect("/api/session/vnc", headers=headers) as ws:
        assert ws.receive_bytes() == b"RFB 003.008\n"  # open before the revoke
        web_auth.save(web_auth.password_hash, {})
        assert closed_within(ws, 1)


def test_vnc_closes_when_the_sign_in_attempt_changes(vnc, fake_login):
    client, headers = vnc
    with client.websocket_connect("/api/session/vnc", headers=headers) as ws:
        assert ws.receive_bytes() == b"RFB 003.008\n"  # open before the change
        fake_login.attempt = 2
        assert closed_within(ws, 1)


def test_vnc_viewer_limit(vnc):
    client, headers = vnc
    with ExitStack() as stack:
        open_viewers = []
        for _ in range(MAX_VIEWERS):  # the last allowed viewer still connects
            ws = stack.enter_context(client.websocket_connect("/api/session/vnc", headers=headers))
            assert ws.receive_bytes() == b"RFB 003.008\n"
            open_viewers.append(ws)
        with (
            pytest.raises(WebSocketDisconnect) as error,
            client.websocket_connect("/api/session/vnc", headers=headers),
        ):
            pass
        assert error.value.code == 1008
        for ws in open_viewers:
            leave(ws)


async def test_change_pushes_state_debounced(
    web_dir, fake_miner, fake_login, web_auth, monkeypatch
):
    create_app(fake_miner, fake_login, web_auth, LogBuffer())
    emitted = []

    async def record(self, event, data=None, *args, **kwargs):
        emitted.append(event)

    monkeypatch.setattr("src.web.auth.AuthSocketServer.emit", record)
    for _ in range(3):
        fake_miner.on_change()
    fake_login.on_change()
    await asyncio.sleep(0.7)
    assert emitted == ["state"]


SESSION_POSTS = ("finish", "retry")


@pytest.mark.parametrize("name", SESSION_POSTS)
def test_session_actions_need_password(client, fake_login, name):
    response = client.post(f"/api/session/{name}")
    assert response.status_code == 403 and response.json()["detail"] == "password_required"
    assert fake_login.calls == []


def test_vnc_needs_password(client, fake_login, monkeypatch):
    opened = []
    monkeypatch.setattr(asyncio, "open_connection", lambda *a: opened.append(a))
    fake_login.state, fake_login.desktop = "sign_in", type("D", (), {"port": 1})()
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/api/session/vnc", headers=H),
    ):
        pass
    assert opened == []


def test_open_routes_without_password(client, fake_miner):
    assert client.get("/api/state").status_code == 200
    assert client.post("/api/miner/start").status_code == 200
    assert client.post("/api/campaigns/c1", json={"enabled": True}).status_code == 200
    assert client.post("/api/session/logout").status_code == 200


@pytest.mark.parametrize("host", ["198.51.100.5:8080", "[::1]:8080", "localhost:8080", "localhost"])
def test_ip_and_localhost_hosts_pass(client, host):
    assert client.get("/api/state", headers={"Host": host}).status_code == 200


def test_foreign_host_refused_without_public_base_url(client):
    bad = {"Host": "evil.example:8080", "Origin": "http://evil.example:8080"}
    assert client.get("/api/state", headers=bad).status_code == 400
    assert client.post("/api/miner/stop", headers=bad).status_code == 400
    assert client.get("/healthz", headers=bad).status_code == 200
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/socket.io/?EIO=4&transport=websocket", headers=bad),
    ):
        pass


def test_public_base_url_lifts_host_rule(web_dir, fake_miner, fake_login, tmp_path):
    auth = WebAuth(tmp_path / "a.json", "https://dash.example:8443")
    app = create_app(fake_miner, fake_login, auth, LogBuffer())
    with TestClient(app, base_url="https://dash.example:8443") as browser:
        assert browser.get("/api/state").status_code == 200


def test_log_buffer_notifies_on_emit():
    logs, seen = LogBuffer(), []
    logs.on_change = lambda: seen.append(1)
    logs.emit(logging.makeLogRecord({"msg": "hello"}))
    assert seen == [1] and list(logs.lines) == ["hello"]


def test_toggle_preferred_and_both(client, fake_miner):
    assert client.post("/api/campaigns/c1", json={"preferred": True}, headers=H).status_code == 200
    body = {"enabled": True, "preferred": False}
    assert client.post("/api/campaigns/c1", json=body, headers=H).status_code == 200
    assert fake_miner.calls == [
        ("set_preferred", "c1", True),
        ("set_enabled", "c1", True),
        ("set_preferred", "c1", False),
    ]


@pytest.mark.parametrize("body", [{}, {"enabled": None, "preferred": None}, {"preferred": "x"}])
def test_toggle_needs_a_valid_field(client, fake_miner, body):
    response = client.post("/api/campaigns/c1", json=body, headers=H)
    assert response.status_code == 422 and response.json() == {"detail": "invalid_request"}
    assert fake_miner.calls == []


def test_toggle_unknown_campaign_is_404(client, fake_miner):
    def refuse(campaign_id, enabled):
        raise KeyError(campaign_id)

    fake_miner.set_enabled = refuse
    response = client.post("/api/campaigns/zzz", json={"enabled": False}, headers=H)
    assert response.status_code == 404 and response.json() == {"detail": "unknown_campaign"}


def test_snapshot_preferred(fake_miner, fake_login):
    fake_miner.campaigns = [
        Campaign("c1", "A", "active", None, None, 1, "G", "", []),
        Campaign("c2", "B", "active", None, None, 1, "G", "", []),
    ]
    fake_miner.settings.preferred_campaigns = ["c2"]
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert [c["preferred"] for c in data["campaigns"]] == [False, True]


TOKEN = "123|AbC9xyz"
COOKIE = [{"name": "session_token", "value": TOKEN, "domain": ".kick.com", "path": "/"}]


@pytest.mark.parametrize("sent", [TOKEN, f"  {TOKEN}\n", "123%7CAbC9xyz"])
def test_token_accepted(authed, fake_miner, fake_login, sent):
    response = authed.post("/api/session/token", json={"token": sent})
    assert response.status_code == 200 and response.json() == fake_login.status()
    assert fake_miner.calls == [("accept_cookies", COOKIE)]
    assert fake_login.calls == ["cancel"]
    assert "AbC9xyz" not in response.text


def test_token_raw_length_capped_before_processing(authed, fake_miner):
    padded = " " * 3000 + TOKEN  # valid once stripped, but too long to process
    response = authed.post("/api/session/token", json={"token": padded})
    assert response.status_code == 400 and response.json()["detail"] == "session_token_invalid"
    assert fake_miner.calls == []


def test_encoded_max_length_token_still_accepted(authed, fake_miner):
    token = "1|" + "a" * 510
    sent = "  " + token.replace("|", "%7C") + "\n"
    assert authed.post("/api/session/token", json={"token": sent}).status_code == 200


@pytest.mark.parametrize(
    "sent",
    [
        "",
        "   ",
        "123|ab c",
        "123|ab\r\nX: y",
        "abc|def",
        "123AbC",
        "123|",
        "|abc",
        "1|" + "a" * 600,
    ],
)
def test_token_invalid(authed, fake_miner, fake_login, sent):
    response = authed.post("/api/session/token", json={"token": sent})
    assert response.status_code == 400 and response.json()["detail"] == "session_token_invalid"
    assert fake_miner.calls == [] and fake_login.calls == []


@pytest.mark.parametrize(
    "error,status,detail",
    [
        (AuthError(401), 400, "session_token_rejected"),
        (KickError(503), 503, "kick_unavailable"),
    ],
)
def test_token_kick_failure(authed, fake_miner, fake_login, error, status, detail):
    fake_miner.cookie_failure = error
    response = authed.post("/api/session/token", json={"token": TOKEN})
    assert response.status_code == status and response.json()["detail"] == detail
    assert "AbC9xyz" not in response.text and fake_login.calls == []


def test_token_needs_password(client, fake_miner):
    response = client.post("/api/session/token", json={"token": TOKEN})
    assert response.status_code == 403 and response.json()["detail"] == "password_required"
    assert fake_miner.calls == []


def test_token_bad_body_does_not_echo(authed):
    response = authed.post("/api/session/token", json={"token": 5, "x": "AbC9xyz"})
    assert response.status_code == 422 and "AbC9xyz" not in response.text


def test_snapshot_skip_reason_cooldowns_stall_and_claims(fake_miner, fake_login):
    reward = Reward("r1", "Skin", "img", 60)
    a = Campaign("c1", "A", "active", None, None, 1, "G", "", [reward])
    b = Campaign("c2", "B", "active", None, None, 1, "G", "", [])
    fake_miner.campaigns = [a, b]
    fake_miner.skipped = {"c1": "no live channel", "c2": "channel lookup failed"}
    fake_miner.target = Target(a, reward, ChannelInfo("s", 1, 2, True, [1]))
    fake_miner.cooldowns = lambda: [("gone", 120)]
    fake_miner.stall_status = lambda: (200.4, 600)
    fake_miner.claims = [{"at": "t", "campaign": "A", "reward": f"R{i}"} for i in range(30)]
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert [c["skip_reason"] for c in data["campaigns"]] == ["", "channel lookup failed"]
    assert data["cooldowns"] == [{"slug": "gone", "seconds_left": 120}]
    assert data["target"]["no_progress_seconds"] == 200 and data["target"]["stall_window"] == 600
    assert data["claims_count"] == 30 and "claims" not in data


def test_history_requires_session(client_with_password):
    assert client_with_password.get("/api/history", headers=H).status_code == 401


def test_history_returns_full_list_with_session(authed, fake_miner):
    fake_miner.claims = [{"at": "t", "campaign": "A", "reward": f"R{i}"} for i in range(30)]
    response = authed.get("/api/history", headers=H)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"claims": fake_miner.claims}


def test_history_open_without_password(client, fake_miner):
    fake_miner.claims = [{"at": "t", "campaign": "A", "reward": "R"}]
    assert client.get("/api/history", headers=H).json()["claims"] == fake_miner.claims


def test_snapshot_claims_latest_follows_newest_entry(fake_miner, fake_login):
    assert snapshot(fake_miner, fake_login, LogBuffer())["claims_latest"] == ""
    fake_miner.claims = [{"at": "2026-11-18T10:00:00+00:00", "campaign": "A", "reward": "R"}]
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert data["claims_latest"] == "2026-11-18T10:00:00+00:00" and data["claims_count"] == 1


def test_mining_settings_saved(client, fake_miner):
    body = {
        "game_order": [{"id": 5, "name": "Rust"}, {"id": 2, "name": "Apex"}],
        "unlisted": "skip",
        "order": "priority",
        "mine_unlinked": False,
    }
    assert client.post("/api/settings/mining", json=body, headers=H).status_code == 200
    assert fake_miner.calls == [("set_mining", body["game_order"], "skip", "priority", False)]


@pytest.mark.parametrize(
    "body",
    [
        {"game_order": [], "unlisted": "maybe"},
        {"game_order": [{"id": "x", "name": "A"}], "unlisted": "mine"},
        {"game_order": [{"id": 1, "name": ""}], "unlisted": "mine"},
        {"game_order": [{"id": 1, "name": "x" * 101}], "unlisted": "mine"},
        {"game_order": [{"id": 1, "name": "A"}, {"id": 1, "name": "B"}], "unlisted": "mine"},
        {"game_order": [{"id": i, "name": "g"} for i in range(201)], "unlisted": "mine"},
        {"game_order": "Rust", "unlisted": "mine"},
        {"unlisted": "mine"},
    ],
)
def test_mining_settings_rejects_bad_body(client, fake_miner, body):
    response = client.post("/api/settings/mining", json=body, headers=H)
    assert response.status_code == 422 and response.json() == {"detail": "invalid_request"}
    assert fake_miner.calls == []


def test_mining_settings_needs_request_header(client):
    body = {"game_order": [], "unlisted": "mine", "order": "priority", "mine_unlinked": False}
    assert (
        client.post("/api/settings/mining", json=body, headers={"X-KDM-Request": ""}).status_code
        == 403
    )
    assert (
        client.post(
            "/api/settings/mining",
            json=body,
            headers={"X-KDM-Request": "1", "Origin": "http://evil.example"},
        ).status_code
        == 403
    )


def test_mining_settings_need_password_session(client_with_password):
    body = {"game_order": [], "unlisted": "mine", "order": "priority", "mine_unlinked": False}
    assert (
        client_with_password.post("/api/settings/mining", json=body, headers=H).status_code == 401
    )


def test_snapshot_has_game_order(fake_miner, fake_login):
    fake_miner.settings.game_order = [{"id": 5, "name": "Rust"}]
    fake_miner.settings.unlisted = "skip"
    data = snapshot(fake_miner, fake_login, LogBuffer())["miner"]
    assert data["game_order"] == [{"id": 5, "name": "Rust"}] and data["unlisted"] == "skip"


def future(**delta):
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


def test_pause_accepts_a_future_time(client, fake_miner):
    until = future(hours=1)
    assert client.post("/api/miner/pause", json={"until": until}, headers=H).status_code == 200
    assert fake_miner.calls == [("pause", datetime.fromisoformat(until))]


@pytest.mark.parametrize(
    "until",
    [
        lambda: future(minutes=-1),
        lambda: future(days=7, minutes=5),
        lambda: "2026-12-01T10:00:00",  # no offset
        lambda: "soon",
        lambda: 1900000000,
        lambda: None,
    ],
)
def test_pause_rejects_bad_times(client, fake_miner, until):
    response = client.post("/api/miner/pause", json={"until": until()}, headers=H)
    assert response.status_code == 422 and response.json() == {"detail": "invalid_request"}
    assert fake_miner.calls == []


def test_pause_needs_request_header(client, fake_miner):
    response = client.post(
        "/api/miner/pause", json={"until": future(hours=1)}, headers={"X-KDM-Request": ""}
    )
    assert response.status_code == 403 and fake_miner.calls == []


def test_snapshot_has_paused_until(fake_miner, fake_login):
    assert snapshot(fake_miner, fake_login, LogBuffer())["miner"]["paused_until"] == ""
    fake_miner.settings.paused_until = "2026-11-18T14:30:00+00:00"
    data = snapshot(fake_miner, fake_login, LogBuffer())["miner"]
    assert data["paused_until"] == "2026-11-18T14:30:00+00:00"


def test_reload_calls_miner_and_rate_limits(client, fake_miner):
    assert client.post("/api/campaigns/reload", headers=H).status_code == 200
    fake_miner.reload_wait = 12
    response = client.post("/api/campaigns/reload", headers=H)
    assert response.status_code == 429 and response.json() == {"retry_after": 12}
    assert fake_miner.calls == [("reload",), ("reload",)]
    assert ("set_enabled", "reload", True) not in fake_miner.calls  # not read as a campaign id


def test_pause_accepts_z_suffix(client, fake_miner):
    until = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    assert client.post("/api/miner/pause", json={"until": until}, headers=H).status_code == 200


def test_snapshot_campaign_has_game_id(fake_miner, fake_login):
    fake_miner.campaigns = [Campaign("c1", "A", "active", None, None, 42, "G", "", [])]
    assert snapshot(fake_miner, fake_login, LogBuffer())["campaigns"][0]["game_id"] == 42


def test_pause_refused_while_stopped(client, fake_miner):
    fake_miner.settings.mining_enabled = False
    response = client.post("/api/miner/pause", json={"until": future(hours=1)}, headers=H)
    assert response.status_code == 409 and response.json() == {"error": "mining_stopped"}
    assert fake_miner.calls == []


def test_blocked_settings_saved(client, fake_miner):
    body = {"channels": ["good", "other_1"]}
    assert client.post("/api/settings/blocked", json=body, headers=H).status_code == 200
    assert fake_miner.calls == [("set_blocked", ["good", "other_1"])]


def test_ignored_settings_saved(client, fake_miner):
    body = {"rewards": ["Hoodie", "Cap"]}
    assert client.post("/api/settings/ignored", json=body, headers=H).status_code == 200
    assert fake_miner.calls == [("set_ignored", ["Hoodie", "Cap"])]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("blocked", {"channels": ["Upper"]}),
        ("blocked", {"channels": ["a b"]}),
        ("blocked", {"channels": ["x" * 51]}),
        ("blocked", {"channels": ["a", "a"]}),
        ("blocked", {"channels": [f"c{i}" for i in range(201)]}),
        ("blocked", {"channels": "abc"}),
        ("blocked", {}),
        ("ignored", {"rewards": [""]}),
        ("ignored", {"rewards": ["x" * 101]}),
        ("ignored", {"rewards": ["Hoodie", " hoodie "]}),
        ("ignored", {"rewards": [f"r{i}" for i in range(201)]}),
        ("ignored", {"rewards": [3]}),
        ("ignored", {}),
    ],
)
def test_blocked_ignored_reject_bad_body(client, fake_miner, path, body):
    response = client.post(f"/api/settings/{path}", json=body, headers=H)
    assert response.status_code == 422 and response.json() == {"detail": "invalid_request"}
    assert fake_miner.calls == []


@pytest.mark.parametrize(
    ("path", "body"), [("blocked", {"channels": []}), ("ignored", {"rewards": []})]
)
def test_blocked_ignored_need_request_header(client, path, body):
    url = f"/api/settings/{path}"
    assert client.post(url, json=body, headers={"X-KDM-Request": ""}).status_code == 403


@pytest.mark.parametrize(
    ("path", "body"), [("blocked", {"channels": []}), ("ignored", {"rewards": []})]
)
def test_blocked_ignored_need_password_session(client_with_password, path, body):
    url = f"/api/settings/{path}"
    assert client_with_password.post(url, json=body, headers=H).status_code == 401


def test_snapshot_has_blocked_and_ignored(fake_miner, fake_login):
    fake_miner.settings.blocked_channels = ["bad"]
    fake_miner.settings.ignored_rewards = ["Hoodie"]
    miner = snapshot(fake_miner, fake_login, LogBuffer())["miner"]
    assert miner["blocked_channels"] == ["bad"] and miner["ignored_rewards"] == ["Hoodie"]


@pytest.mark.parametrize("game_id", [-1, 2**53, 2**80])
def test_mining_settings_rejects_game_ids_outside_the_exact_range(client, fake_miner, game_id):
    body = {
        "game_order": [{"id": game_id, "name": "A"}],
        "unlisted": "mine",
        "order": "priority",
        "mine_unlinked": False,
    }
    response = client.post("/api/settings/mining", json=body, headers=H)
    assert response.status_code == 422 and fake_miner.calls == []


@pytest.mark.parametrize("game_id", [0, 2**53 - 1])
def test_mining_settings_accepts_the_range_ends(client, fake_miner, game_id):
    body = {
        "game_order": [{"id": game_id, "name": "A"}],
        "unlisted": "mine",
        "order": "priority",
        "mine_unlinked": False,
    }
    assert client.post("/api/settings/mining", json=body, headers=H).status_code == 200


@pytest.mark.parametrize(
    ("channel", "stored"),
    [
        ("https://kick.com/SomeOne/videos", "someone"),
        ("kick.com/SomeOne", "someone"),
        ("SomeOne", "someone"),
        ("", ""),
    ],
)
def test_campaign_channel_accepts_url_and_case(client, fake_miner, channel, stored):
    response = client.post("/api/campaigns/c1", json={"channel": channel}, headers=H)
    assert response.status_code == 200
    assert fake_miner.calls == [("set_channel", "c1", stored)]


@pytest.mark.parametrize(
    "channel", ["javascript:alert(1)", "https://evil.com/x", "https://kick.com/", "a b", "x" * 201]
)
def test_campaign_channel_rejects_other_input(client, fake_miner, channel):
    response = client.post("/api/campaigns/c1", json={"channel": channel}, headers=H)
    assert response.status_code == 422
    assert fake_miner.calls == []
    if len(channel) <= 200:
        assert response.json() == {"detail": "invalid_channel"}


def test_campaign_channel_unknown_campaign_is_404(client, fake_miner):
    fake_miner.set_channel = lambda *a: (_ for _ in ()).throw(KeyError(a[0]))
    response = client.post("/api/campaigns/zzz", json={"channel": "x"}, headers=H)
    assert response.status_code == 404 and response.json() == {"detail": "unknown_campaign"}


def test_snapshot_followed_and_override(fake_miner, fake_login):
    fake_miner.campaigns = [
        Campaign("c1", "A", "active", None, None, 1, "G", "", [], ["x", "Y"]),
        Campaign("c2", "B", "active", None, None, 1, "G", "", []),
    ]
    fake_miner.settings.channel_overrides = {"c1": "zzz", "c2": "any"}
    fake_miner.followed, fake_miner.followed_loaded = {"a", "b"}, True
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert data["followed"] == {"loaded": True, "count": 2}
    assert [(c["channel_override"], c["override_usable"]) for c in data["campaigns"]] == [
        ("zzz", False),
        ("any", True),
    ]
    fake_miner.settings.channel_overrides = {"c1": "y"}
    fake_miner.settings.blocked_channels = ["y"]
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert data["campaigns"][0]["override_usable"] is False  # blocked: the dashboard says so
    fake_miner.settings.blocked_channels = []
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert [(c["channel_override"], c["override_usable"]) for c in data["campaigns"]] == [
        ("y", True),
        ("", True),
    ]


def test_snapshot_followed_mark_ignores_case(fake_miner, fake_login):
    reward = Reward("r1", "Skin", "img", 60)
    active = Campaign("c1", "Camp", "active", None, None, 1, "Game", "gimg", [reward], [], "link")
    fake_miner.campaigns = [active]
    fake_miner.target = Target(active, reward, ChannelInfo("streamer", 1, 2, True, [1]))
    fake_miner.followed = {"Streamer"}
    assert snapshot(fake_miner, fake_login, LogBuffer())["target"]["followed"] is True


def test_hero_thumbnail_and_channel_save_wording():
    # Limit: no JS test runner in the project, so these pin the source text.
    js = (Path(__file__).parents[1] / "web/static/app.js").read_text(encoding="utf-8")
    assert "thumb?.startsWith('https:')" in js
    assert "value ? 'Saved' : 'Cleared'" in js


def test_snapshot_without_target_has_empty_channel_keys(fake_miner, fake_login):
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert data["channels"] == [] and data["channels_at"] is None
    assert data["channel_mode"] == "auto" and data["queue"] == []
    assert data["last_claim"] is None and data["version"]


def test_snapshot_queue_rows_carry_the_deadline_flags(fake_miner, fake_login):
    reward = Reward("r1", "Skin", "img", 120)
    rows = [
        Campaign(cid, cid, "active", None, None, 1, "Game", "", [reward], ["s"])
        for cid in ("a", "b", "c")
    ]
    risk = {"b": AtRisk("Skin", "a"), "c": AtRisk(None, None)}
    fake_miner.ranking = lambda: Ranking(rows, frozenset({"a"}), risk, frozenset(), {})
    queue = snapshot(fake_miner, fake_login, LogBuffer())["queue"]
    flags = [(q["urgent"], q["at_risk"], q["reach"]) for q in queue]
    assert flags == [(True, False, None), (False, True, "Skin"), (False, True, None)]


def test_snapshot_channels_queue_and_last_claim(fake_miner, fake_login):
    reward = Reward("r1", "Skin", "img", 120, progress=0.5)
    camp_ = Campaign("c1", "Camp", "active", None, None, 1, "Game", "", [reward], ["s", "b", "n"])
    fake_miner.campaigns = [camp_]
    fake_miner.ranking = lambda: Ranking([camp_] * 12, frozenset(), {}, frozenset(), {})
    fake_miner.target = Target(camp_, reward, ChannelInfo("s", 1, 2, True, [1]))
    fake_miner.channels = [
        LiveChannel("S", 5, "T", True, "https://x/t.webp"),
        LiveChannel("b", None, "", True),
        LiveChannel("n", None, "", None),
    ] + [LiveChannel(f"x{i}", 1, "", True) for i in range(30)]
    fake_miner.channels_at = datetime(2026, 11, 22, tzinfo=UTC)
    fake_miner.followed = {"b"}
    fake_miner.settings.blocked_channels = ["b"]
    fake_miner.settings.channel_overrides = {"c1": "S"}
    fake_miner.cooldowns = lambda: [("n", 60)]
    fake_miner.claims = [{"at": "t", "campaign": "Camp", "reward": "Skin", "game": "G"}]
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert len(data["channels"]) == 24 and len(data["queue"]) == 10
    assert data["channels"][0] == {
        "slug": "S",
        "viewers": 5,
        "title": "T",
        "live": True,
        "watching": True,
        "followed": False,
        "blocked": False,
        "cooling": False,
        "override": True,
    }
    assert data["channels"][1]["followed"] and data["channels"][1]["blocked"]
    assert data["channels"][2]["live"] is None and data["channels"][2]["cooling"]
    assert data["channel_mode"] == "pick"
    assert data["channels_at"].startswith("2026-11-22")
    assert data["queue"][0] == {
        "id": "c1",
        "name": "Camp",
        "game": "Game",
        "reward": "Skin",
        "minutes": 60,
        "required": 120,
        "can_finish": True,
        "watching": True,
        "urgent": False,
        "at_risk": False,
        "reach": None,
    }
    assert data["last_claim"] == {"reward": "Skin", "campaign": "Camp", "at": "t"}
    assert data["campaigns"][0]["can_finish"] is True
    assert data["campaigns"][0]["will_finish"] is None  # no end date: finish_info does not apply


def test_snapshot_mode_is_unused_when_the_override_is_off_the_list(fake_miner, fake_login):
    reward = Reward("r1", "Skin", "img", 60)
    c = Campaign("c1", "Camp", "active", None, None, 1, "G", "", [reward], ["a"])
    fake_miner.target = Target(c, reward, ChannelInfo("a", 1, 2, True, [1]))
    fake_miner.settings.channel_overrides = {"c1": "other"}
    assert snapshot(fake_miner, fake_login, LogBuffer())["channel_mode"] == "unused"


def test_snapshot_blocked_override_is_unused_and_its_row_still_marked(fake_miner, fake_login):
    reward = Reward("r1", "Skin", "img", 60)
    c = Campaign("c1", "Camp", "active", None, None, 1, "G", "", [reward])
    fake_miner.target = Target(c, reward, ChannelInfo("a", 1, 2, True, [1]))
    fake_miner.channels = [LiveChannel("a", 1, "", True), LiveChannel("bad", 1, "", True)]
    fake_miner.settings.channel_overrides = {"c1": "bad"}
    fake_miner.settings.blocked_channels = ["bad"]
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert data["channel_mode"] == "unused"
    assert [r["override"] for r in data["channels"]] == [False, True]


def test_snapshot_offline_override_is_unused(fake_miner, fake_login):
    # The pick tried the override, found it offline and watches another listed channel.
    reward = Reward("r1", "Skin", "img", 60)
    c = Campaign("c1", "Camp", "active", None, None, 1, "G", "", [reward], ["on", "off"])
    fake_miner.target = Target(c, reward, ChannelInfo("on", 1, 2, True, [1]))
    fake_miner.channels = [LiveChannel("on", 1, "", True), LiveChannel("off", None, "", False)]
    fake_miner.settings.channel_overrides = {"c1": "off"}
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert data["channel_mode"] == "unused"
    assert [(r["slug"], r["watching"], r["override"]) for r in data["channels"]] == [
        ("on", True, False),
        ("off", False, True),
    ]


def test_snapshot_pick_compares_the_slug_case_insensitively(fake_miner, fake_login):
    reward = Reward("r1", "Skin", "img", 60)
    c = Campaign("c1", "Camp", "active", None, None, 1, "G", "", [reward], ["Mixed"])
    fake_miner.target = Target(c, reward, ChannelInfo("mixed", 1, 2, True, [1]))
    fake_miner.channels = [LiveChannel("mixed", 1, "", True)]
    fake_miner.settings.channel_overrides = {"c1": "MIXED"}
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert data["channel_mode"] == "pick" and data["channels"][0]["override"] is True


def test_snapshot_mode_is_auto_without_an_override_for_the_target(fake_miner, fake_login):
    reward = Reward("r1", "Skin", "img", 60)
    c = Campaign("c1", "Camp", "active", None, None, 1, "G", "", [reward])
    fake_miner.target = Target(c, reward, ChannelInfo("a", 1, 2, True, [1]))
    fake_miner.channels = [LiveChannel("a", 1, "", True)]
    fake_miner.settings.channel_overrides = {"other-campaign": "a"}
    data = snapshot(fake_miner, fake_login, LogBuffer())
    assert data["channel_mode"] == "auto" and data["channels"][0]["override"] is False


def test_snapshot_cap_keeps_the_watched_row(fake_miner, fake_login):
    reward = Reward("r1", "Skin", "img", 60)
    slugs = [f"ch{i:02}" for i in range(30)]
    c = Campaign("c1", "Camp", "active", None, None, 1, "G", "", [reward], slugs)
    fake_miner.target = Target(c, reward, ChannelInfo("ch27", 1, 2, True, [1]))
    fake_miner.channels = [
        LiveChannel(s, 5, "", True) if s == "ch27" else LiveChannel(s, None, "", False)
        for s in slugs
    ]
    rows = snapshot(fake_miner, fake_login, LogBuffer())["channels"]
    assert len(rows) == 24
    assert [r["slug"] for r in rows if r["watching"]] == ["ch27"]
    assert [r["slug"] for r in rows[:23]] == slugs[:23]  # the cap cuts other rows, order kept


def test_snapshot_finish_leaves_ignored_rewards_out(fake_miner, fake_login):
    now = datetime(2026, 11, 22, 12, tzinfo=UTC)
    rewards = [Reward("a", "A", "", 60), Reward("big", "Big", "", 600)]
    c = Campaign("c1", "Camp", "active", None, now + timedelta(hours=2), 1, "G", "", rewards)
    fake_miner.campaigns = [c]
    fake_miner.settings.ignored_rewards = ["Big"]
    card = snapshot(fake_miner, fake_login, LogBuffer(), now)["campaigns"][0]
    assert card["finish"] == {"needed_minutes": 60, "will_finish": True}
    assert card["will_finish"] is True and card["can_finish"] is True


def test_snapshot_hero_thumbnail_falls_back_to_the_list(fake_miner, fake_login):
    reward = Reward("r1", "Skin", "img", 60)
    c = Campaign("c1", "Camp", "active", None, None, 1, "G", "", [reward])
    fake_miner.target = Target(c, reward, ChannelInfo("S", 1, 2, True, [1]))
    fake_miner.channels = [LiveChannel("s", 1, "", True, "https://x/list.webp")]
    assert snapshot(fake_miner, fake_login, LogBuffer())["target"]["thumbnail"] == (
        "https://x/list.webp"
    )
    fake_miner.channels = []  # without the livestream route's picture: none
    assert snapshot(fake_miner, fake_login, LogBuffer())["target"]["thumbnail"] == ""
    fake_miner.thumbnail = "https://x/stream.webp"  # read from the livestream route at the watch
    assert snapshot(fake_miner, fake_login, LogBuffer())["target"]["thumbnail"] == (
        "https://x/stream.webp"
    )


def test_new_snapshot_keys_carry_no_secret(client, fake_miner):
    fake_miner.sessions.save(
        [{"name": "session_token", "domain": ".kick.com", "value": "SECRET123"}]
    )
    text = client.get("/api/state", headers=H).text
    assert "SECRET123" not in text
    for key in ("channels", "queue", "last_claim", "version", "channel_mode"):
        assert f'"{key}"' in text


def test_static_files_are_revalidated(client):
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"


def helper_code(client):
    response = client.post("/api/session/helper")
    assert response.status_code == 200
    return response.json()["code"]


def helper_body(code, **extra):
    cookie = {"name": "session_token", "value": "123%7CAbC9xyz", "domain": ".kick.com"}
    return {"code": code, "cookies": [{**cookie, **extra}]}


def test_helper_code_needs_dashboard_session(client_with_password):
    assert client_with_password.post("/api/session/helper").status_code == 401


def test_helper_code_needs_password(client):
    assert client.post("/api/session/helper").status_code == 403


def test_helper_code_shape_and_replacement(authed):
    first = authed.post("/api/session/helper").json()
    second = authed.post("/api/session/helper").json()
    assert re.fullmatch(r"[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}", first["code"])
    assert first["expires_in"] == 1200 and first["code"] != second["code"]
    assert (
        authed.post("/api/session/helper/upload", json=helper_body(first["code"])).status_code
        == 401
    )


def test_helper_upload_success_is_public_and_consumes_the_code(
    client_with_password, authed, fake_miner, fake_login
):
    code = helper_code(authed)
    with TestClient(authed.app, base_url="http://localhost", headers=H) as anonymous:
        sent = code.lower().replace("-", " ")  # spaces and case are ignored
        response = anonymous.post("/api/session/helper/upload", json=helper_body(sent))
        assert response.status_code == 200 and response.json() == {"success": True}
        assert "AbC9xyz" not in response.text
        again = anonymous.post("/api/session/helper/upload", json=helper_body(code))
        assert again.status_code == 401 and again.json()["detail"] == "helper_code_invalid"
    assert fake_miner.calls == [
        (
            "accept_cookies",
            [
                {
                    "name": "session_token",
                    "value": "123%7CAbC9xyz",
                    "domain": ".kick.com",
                    "path": "/",
                }
            ],
        )
    ]
    assert fake_login.calls == ["cancel"]


@pytest.mark.parametrize("wrong", ["", "AAAA-AAAA", "x" * 21])
def test_helper_upload_wrong_or_missing_code(authed, fake_miner, wrong):
    code = helper_code(authed)
    response = authed.post("/api/session/helper/upload", json=helper_body(wrong))
    assert response.status_code in (401, 422) and "AbC9xyz" not in response.text
    assert fake_miner.calls == []
    # a wrong guess does not consume the real code
    assert authed.post("/api/session/helper/upload", json=helper_body(code)).status_code == 200


def test_helper_upload_without_issued_code(authed, fake_miner):
    response = authed.post("/api/session/helper/upload", json=helper_body("ABCD-EFGH"))
    assert response.status_code == 401 and fake_miner.calls == []


@pytest.mark.parametrize(("later", "status"), [(1190, 200), (1201, 401)])
def test_helper_code_lasts_longer_than_the_helpers_wait(
    authed, fake_miner, monkeypatch, later, status
):
    # the helper waits 15 minutes for the sign-in by default, so the code outlives that
    code = helper_code(authed)
    real = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + later)
    response = authed.post("/api/session/helper/upload", json=helper_body(code))
    assert response.status_code == status and bool(fake_miner.calls) is (status == 200)


def test_helper_upload_limited_per_ip(authed):
    statuses = [
        authed.post("/api/session/helper/upload", json=helper_body("ABCD-EFGH")).status_code
        for _ in range(6)
    ]
    assert statuses[0] == 401 and statuses[-1] == 429 and set(statuses) <= {401, 429}


def test_wrong_helper_codes_never_lock_the_password_login(authed):
    statuses = [
        authed.post("/api/session/helper/upload", json=helper_body("ZZZZ-ZZZZ")).status_code
        for _ in range(6)
    ]
    assert statuses[-1] == 429
    assert (
        authed.post("/api/auth/login", json={"password": "test password only"}).status_code == 200
    )


def test_wrong_passwords_never_lock_the_helper_upload(authed, fake_miner):
    code = helper_code(authed)
    statuses = [
        authed.post("/api/auth/login", json={"password": "wrong"}).status_code for _ in range(5)
    ]
    assert statuses[-1] == 429
    assert authed.post("/api/session/helper/upload", json=helper_body(code)).status_code == 200


@pytest.mark.parametrize(
    "bad",
    [
        {"domain": "evilkick.com"},
        {"domain": "kick.com.evil.net"},
        {"domain": "x" * 250 + ".kick.com"},
        {"name": ""},
        {"name": "n" * 257},
        {"value": "v" * 4097},
        {"path": "/" * 513},
        {"expires": float("nan")},
        {"secure": "yes"},
        {"sameSite": "Sometimes"},
    ],
)
def test_helper_upload_bad_cookie_fields(authed, fake_miner, bad):
    code = helper_code(authed)
    response = authed.post(
        "/api/session/helper/upload",
        content=json.dumps(helper_body(code, **bad)),
        headers={**H, "Content-Type": "application/json"},
    )
    assert response.status_code in (400, 422) and fake_miner.calls == []
    assert "AbC9xyz" not in response.text


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "__secure-x"},
        {"name": "__Secure-x", "secure": False},
        {"name": "__Host-x", "secure": True},  # a __Host- cookie must be host-only
        {"name": "__host-x", "domain": "kick.com", "path": "/a", "secure": True},
        {"name": "__HOST-x", "domain": "kick.com"},
        {"value": "a;b"},
        {"value": "a\r\nb"},
        {"value": "a\x00b"},
        {"value": "v\tw"},
        {"value": "v\x01"},
        {"value": "v\x7f"},
        {"name": "a=b"},
        {"name": "a;b"},
        {"name": "a\x01"},
        {"path": "x"},
        {"name": "n" * 200, "value": "x" * 3950},
        {"name": "__Http-x", "secure": True},
        {"name": "__host-http-x", "domain": "kick.com", "secure": True},
    ],
)
def test_helper_upload_refuses_cookies_chromium_would_refuse(authed, fake_miner, bad):
    code = helper_code(authed)
    body = helper_body(code)
    body["cookies"].append({"name": "x", "value": "v", "domain": ".kick.com", **bad})
    response = authed.post("/api/session/helper/upload", json=body)
    assert response.status_code == 422 and fake_miner.calls == []
    assert "AbC9xyz" not in response.text


def test_helper_upload_accepts_well_formed_prefixed_cookies(authed, fake_miner):
    code = helper_code(authed)
    body = helper_body(code)
    body["cookies"] += [
        {"name": "__Host-a", "value": "v", "domain": "kick.com", "path": "/", "secure": True},
        {"name": "__Secure-b", "value": "v", "domain": ".kick.com", "secure": True},
    ]
    assert authed.post("/api/session/helper/upload", json=body).status_code == 200


def test_helper_upload_too_many_cookies(authed, fake_miner):
    code = helper_code(authed)
    cookie = helper_body(code)["cookies"][0]
    response = authed.post(
        "/api/session/helper/upload", json={"code": code, "cookies": [cookie] * 101}
    )
    assert response.status_code == 422 and fake_miner.calls == []


@pytest.mark.parametrize("value", ["", "abc|def", "123|ab c", "1|" + "a" * 600, "123AbC"])
def test_helper_upload_bad_or_missing_token(authed, fake_miner, value):
    code = helper_code(authed)
    response = authed.post("/api/session/helper/upload", json=helper_body(code, value=value))
    assert response.status_code == 400 and response.json()["detail"] == "session_token_invalid"
    assert fake_miner.calls == []


def test_helper_upload_without_session_cookie(authed, fake_miner):
    code = helper_code(authed)
    body = helper_body(code, name="other")
    response = authed.post("/api/session/helper/upload", json=body)
    assert response.status_code == 400 and response.json()["detail"] == "session_token_invalid"
    # the code was consumed by the attempt
    assert authed.post("/api/session/helper/upload", json=helper_body(code)).status_code == 401


@pytest.mark.parametrize(
    "error,status,detail",
    [
        (AuthError(401), 400, "session_token_rejected"),
        (KickError(503), 503, "kick_unavailable"),
    ],
)
def test_helper_upload_kick_failure(authed, fake_miner, fake_login, error, status, detail):
    fake_miner.cookie_failure = error
    response = authed.post("/api/session/helper/upload", json=helper_body(helper_code(authed)))
    assert response.status_code == status and response.json()["detail"] == detail
    assert "AbC9xyz" not in response.text and fake_login.calls == []


def test_helper_code_survives_kick_being_down_but_not_a_rejection(authed, fake_miner):
    code = helper_code(authed)
    fake_miner.cookie_failure = KickError(503)
    first = authed.post("/api/session/helper/upload", json=helper_body(code))
    assert first.status_code == 503 and first.json()["detail"] == "kick_unavailable"
    fake_miner.cookie_failure = AuthError(401)
    rejected = authed.post("/api/session/helper/upload", json=helper_body(code))
    assert rejected.status_code == 400  # the same code works again after a 503
    fake_miner.cookie_failure = None
    again = authed.post("/api/session/helper/upload", json=helper_body(code))
    assert again.status_code == 401  # a rejected token consumed it


@pytest.mark.parametrize("new_used", [True, False])
def test_a_503_never_revives_a_code_once_a_newer_one_was_issued(authed, fake_miner, new_used):
    import threading

    started, gate = threading.Event(), threading.Event()

    async def accept(cookies):
        if "OLD" in cookies[0]["value"]:
            started.set()
            while not gate.is_set():
                await asyncio.sleep(0.01)
            raise KickError(503)

    fake_miner.accept_cookies = accept
    old = helper_code(authed)
    body = helper_body(old, value="1%7COLD")
    first = {}
    upload = threading.Thread(
        target=lambda: first.setdefault("r", authed.post("/api/session/helper/upload", json=body))
    )
    upload.start()
    assert started.wait(5)
    new = helper_code(authed)  # the owner pressed the button again while Kick was slow
    if new_used:
        assert authed.post("/api/session/helper/upload", json=helper_body(new)).status_code == 200
    gate.set()
    upload.join(5)
    assert first["r"].status_code == 503
    assert authed.post("/api/session/helper/upload", json=helper_body(old)).status_code == 401
    if not new_used:  # the newer code was not replaced by the old one
        assert authed.post("/api/session/helper/upload", json=helper_body(new)).status_code == 200


def test_helper_code_put_back_after_a_503_keeps_its_expiry(authed, fake_miner, monkeypatch):
    code = helper_code(authed)
    fake_miner.cookie_failure = KickError(503)
    assert authed.post("/api/session/helper/upload", json=helper_body(code)).status_code == 503
    fake_miner.cookie_failure = None
    real = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + 1201)
    assert authed.post("/api/session/helper/upload", json=helper_body(code)).status_code == 401


def test_session_check_setting_saved(client, fake_miner):
    for value in (False, True):
        body = {"enabled": value}
        assert client.post("/api/settings/session-check", json=body, headers=H).status_code == 200
    assert fake_miner.calls == [("set_session_check", False), ("set_session_check", True)]
    assert client.get("/api/state").json()["miner"]["session_check"] is True


@pytest.mark.parametrize("body", [{}, {"enabled": "yes"}, {"enabled": 1}, {"enabled": None}])
def test_session_check_setting_rejects_bad_bodies(client, fake_miner, body):
    assert client.post("/api/settings/session-check", json=body, headers=H).status_code == 422
    assert fake_miner.calls == []


def test_cases_setting_saved(client, fake_miner):
    for value in (True, False):
        body = {"enabled": value}
        assert client.post("/api/settings/cases", json=body, headers=H).status_code == 200
    assert fake_miner.calls == [("set_open_cases", True), ("set_open_cases", False)]
    assert client.get("/api/state").json()["miner"]["open_cases"] is True


@pytest.mark.parametrize("body", [{}, {"enabled": "yes"}, {"enabled": 1}, {"enabled": None}])
def test_cases_setting_rejects_bad_bodies(client, fake_miner, body):
    assert client.post("/api/settings/cases", json=body, headers=H).status_code == 422
    assert fake_miner.calls == []


def test_idle_settings_saved(client, fake_miner):
    for value in (False, True):
        body = {"enabled": value}
        assert client.post("/api/settings/idle-watch", json=body, headers=H).status_code == 200
    body = {"channels": ["chan_a", "other_1"]}
    assert client.post("/api/settings/idle", json=body, headers=H).status_code == 200
    assert fake_miner.calls == [
        ("set_idle_watch", False),
        ("set_idle_watch", True),
        ("set_idle_channels", ["chan_a", "other_1"]),
    ]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("idle", {"channels": ["Upper"]}),
        ("idle", {"channels": ["a b"]}),
        ("idle", {"channels": ["x" * 51]}),
        ("idle", {"channels": ["a", "a"]}),
        ("idle", {"channels": [f"c{i}" for i in range(51)]}),
        ("idle", {"channels": "abc"}),
        ("idle", {}),
        ("idle-watch", {}),
        ("idle-watch", {"enabled": "yes"}),
        ("idle-watch", {"enabled": 1}),
    ],
)
def test_idle_settings_reject_bad_bodies(client, fake_miner, path, body):
    response = client.post(f"/api/settings/{path}", json=body, headers=H)
    assert response.status_code == 422 and response.json() == {"detail": "invalid_request"}
    assert fake_miner.calls == []


@pytest.mark.parametrize(
    ("path", "body"), [("idle", {"channels": []}), ("idle-watch", {"enabled": True})]
)
def test_idle_settings_need_request_header(client, path, body):
    url = f"/api/settings/{path}"
    assert client.post(url, json=body, headers={"X-KDM-Request": ""}).status_code == 403


@pytest.mark.parametrize(
    ("path", "body"), [("idle", {"channels": []}), ("idle-watch", {"enabled": True})]
)
def test_idle_settings_need_password_session(client_with_password, path, body):
    url = f"/api/settings/{path}"
    assert client_with_password.post(url, json=body, headers=H).status_code == 401


def test_snapshot_has_idle_watch(fake_miner, fake_login):
    fake_miner.settings.idle_watch = False
    fake_miner.settings.idle_channels = ["chan_a"]
    miner = snapshot(fake_miner, fake_login, LogBuffer())["miner"]
    assert miner["idle_watch"] is False and miner["idle_channels"] == ["chan_a"]
    assert miner["idle_channel"] == ""
    fake_miner.idle_channel = ChannelInfo("chan_a", 1, 5, True, [])
    assert snapshot(fake_miner, fake_login, LogBuffer())["miner"]["idle_channel"] == "chan_a"


def test_snapshot_has_the_daily_minutes_left(fake_miner, fake_login):
    assert snapshot(fake_miner, fake_login, LogBuffer())["miner"]["daily_left"] is None
    fake_miner.daily_left = 25
    assert snapshot(fake_miner, fake_login, LogBuffer())["miner"]["daily_left"] == 25


def test_snapshot_carries_link_state(fake_miner, fake_login):
    fake_miner.campaigns = [
        Campaign("c1", "A", "active", None, None, 1, "G", "", organization_id="org1"),
        Campaign("c2", "B", "active", None, None, 1, "G", ""),
    ]
    fake_miner.settings.link_state = {"org1": "owner_unlinked"}
    rows = snapshot(fake_miner, fake_login, LogBuffer())["campaigns"]
    assert [(r["link_key"], r["link_state"]) for r in rows] == [
        ("org1", "owner_unlinked"),
        ("campaign:c2", None),
    ]
