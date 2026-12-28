# Ported from rangermix/TwitchDropsMiner (MIT), tests/test_web_auth.py at c04eabc.
"""Exercise the production HTTP/Socket.IO guards without using real miner data."""

import asyncio
import json
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.websockets import WebSocketDisconnect

from src.web.app import create_app
from src.web.auth import AUTH_TEXT, AuthMiddleware, AuthSocketServer, WebAuth
from src.web.origin import DashboardOrigin
from src.web.state import LogBuffer


PASSWORD = "test password only"


@pytest.fixture(scope="module")
def hashed():
    return WebAuth.hash_password(PASSWORD)


@pytest.fixture
def protected(client, hashed, web_auth):  # noqa: F811
    web_auth.save(hashed, {})
    return client


def login(client, remember=False, password=PASSWORD):
    return client.post("/api/auth/login", json={"password": password, "remember": remember})


def configure(client, action="enable", current="", password=PASSWORD, confirm=None):
    return client.post(
        "/api/auth/settings",
        json={
            "action": action,
            "current_password": current,
            "password": password,
            "confirm_password": password if confirm is None else confirm,
        },
    )


def frame(connection):
    """Next Socket.IO frame that is not the state event pushed on connect."""
    while (text := connection.receive_text()).startswith("42"):
        pass
    return text


class TestDashboardAuth:
    def test_disabled_by_default_and_login_redirects(self, client, web_auth):
        assert client.get("/").status_code == 200
        assert client.get("/login", follow_redirects=False).headers["location"] == "/"
        assert not client.get("/api/auth/status").json()["enabled"]
        assert not web_auth.path.exists()

    def test_enable_cookie_and_private_storage(self, client, web_auth):
        response = configure(client)
        assert response.status_code == 200
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie
        assert "max-age" not in cookie and "expires" not in cookie
        stored = web_auth.path.read_text()
        token = client.cookies.get(WebAuth.COOKIE)
        assert PASSWORD not in stored and token not in stored
        assert web_auth.authenticated(token)
        assert WebAuth(web_auth.path).authenticated(token)
        assert client.get("/").status_code == 200

    def test_dashboard_redirect_and_all_protected_routes(self, protected):
        response = protected.get("/", follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login"
        assert 'id="web-auth-login"' in protected.get("/login").text
        assert protected.get("/healthz").json() == {"status": "ok"}
        for method, path in (
            ("get", "/api/state"),
            ("post", "/api/miner/start"),
            ("post", "/api/miner/stop"),
            ("post", "/api/campaigns/c1"),
            ("post", "/api/session/finish"),
            ("post", "/api/session/retry"),
            ("post", "/api/session/logout"),
            ("post", "/api/auth/settings"),
        ):
            assert protected.request(method, path).status_code == 401, (method, path)
        for path in ("/static/app.js", "/socket.io/?EIO=4&transport=polling"):
            assert protected.get(path).status_code == 401, path
        for path in (
            "/static/auth.js",
            "/static/styles.css",
            "/static/favicon.svg",
            "/static/fonts/sofia-sans-semi-condensed-latin.woff2",
            "/api/auth/status",
        ):
            assert protected.get(path).status_code == 200, path

    def test_font_has_a_font_type_without_help_of_the_system(self, protected, monkeypatch):
        # Python 3.13 (the image) does not know .woff2, and Alpine has no mime.types.
        monkeypatch.setattr("starlette.responses.guess_type", lambda _: (None, None))
        response = protected.get("/static/fonts/sofia-sans-semi-condensed-latin.woff2")
        assert response.status_code == 200
        assert response.headers["content-type"] == "font/woff2"

    def test_everything_the_sign_in_page_loads_is_public(self):
        web = Path(__file__).parents[1] / "web"
        page = (web / "login.html").read_text(encoding="utf-8")
        css = (web / "static/styles.css").read_text(encoding="utf-8")
        loaded = re.findall(r'(?:src|href)="(/[^"?]+)', page)
        loaded += ["/static/" + url for url in re.findall(r'url\("([^"]+)"\)', css)]
        assert any(path.endswith(".woff2") for path in loaded)
        assert set(loaded) <= AuthMiddleware.PUBLIC
        assert all((web / path.lstrip("/")).is_file() for path in loaded)

    def test_wrong_password_and_cookie_tampering(self, protected):
        assert login(protected, password="wrong").status_code == 401
        assert not protected.cookies
        assert login(protected).status_code == 200
        token = protected.cookies.get(WebAuth.COOKIE)
        protected.cookies.clear()
        protected.cookies.set(WebAuth.COOKIE, token + "tampered")
        assert protected.get("/api/state").status_code == 401

    @pytest.mark.parametrize("remember", [False, True])
    def test_remember_cookie_and_fixed_expiry(self, protected, remember, monkeypatch, web_auth):
        now = time.time()
        monkeypatch.setattr("src.web.auth.time.time", lambda: now)
        response = login(protected, remember=remember)
        assert response.status_code == 200
        cookie = response.headers["set-cookie"].lower()
        assert ("max-age=2592000" in cookie) is remember
        token = protected.cookies.get(WebAuth.COOKIE)
        assert web_auth.sessions[WebAuth.digest(token)] == now + 2592000
        assert WebAuth(web_auth.path).authenticated(token)
        monkeypatch.setattr("src.web.auth.time.time", lambda: now + 2592000)
        assert protected.get("/api/state").status_code == 401

    def test_https_cookie_and_untrusted_forwarded_headers(
        self, protected, fake_miner, fake_login, web_auth
    ):
        app = create_app(fake_miner, fake_login, web_auth, LogBuffer())
        with TestClient(
            app, base_url="https://localhost", headers={"X-KDM-Request": "1"}
        ) as secure:
            assert "Secure" in login(secure).headers["set-cookie"]
        response = protected.post(
            "/api/auth/login",
            json={"password": PASSWORD},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.test"},
        )
        assert "Secure" not in response.headers["set-cookie"]

    def test_logout_revokes_only_current_session(self, protected, web_auth):
        login(protected)
        first = protected.cookies.get(WebAuth.COOKIE)
        protected.cookies.clear()
        login(protected)
        second = protected.cookies.get(WebAuth.COOKIE)
        response = protected.post("/api/auth/logout")
        assert response.status_code == 200 and "Max-Age=0" in response.headers["set-cookie"]
        assert web_auth.authenticated(first)
        assert not web_auth.authenticated(second)
        assert not WebAuth(web_auth.path).authenticated(second)

    def test_change_requires_current_password_and_revokes_other_sessions(self, protected, web_auth):
        login(protected)
        old_token = protected.cookies.get(WebAuth.COOKIE)
        assert configure(protected, "change", "wrong").status_code == 401
        response = configure(protected, "change", PASSWORD, "replacement password")
        assert response.status_code == 200
        assert not web_auth.authenticated(old_token)
        assert web_auth.authenticated(protected.cookies.get(WebAuth.COOKIE))
        assert len(web_auth.sessions) == 1
        protected.cookies.clear()
        assert login(protected).status_code == 401
        assert login(protected, password="replacement password").status_code == 200

    def test_disable_requires_password_clears_credentials_and_old_tokens_stay_revoked(
        self, protected, web_auth
    ):
        login(protected)
        old_token = protected.cookies.get(WebAuth.COOKIE)
        assert configure(protected, "disable", "wrong").status_code == 401
        assert web_auth.enabled
        assert configure(protected, "disable", PASSWORD).status_code == 200
        assert json.loads(web_auth.path.read_text()) == {
            "version": 1,
            "password_hash": "",
            "sessions": {},
        }
        assert protected.get("/").status_code == 200
        assert configure(protected).status_code == 200
        assert not web_auth.authenticated(old_token)

    @pytest.mark.parametrize(
        "password,confirm", [("short", "short"), ("x" * 1025, "x" * 1025), (PASSWORD, "mismatch")]
    )
    def test_invalid_setup_never_enables(self, client, password, confirm, web_auth):
        assert configure(client, password=password, confirm=confirm).status_code == 400
        assert not web_auth.enabled and not web_auth.path.exists()

    def test_atomic_failure_preserves_running_and_persisted_policy(
        self, protected, monkeypatch, web_auth
    ):
        login(protected)
        before = web_auth.path.read_bytes()
        token = protected.cookies.get(WebAuth.COOKIE)
        monkeypatch.setattr("src.config.os.replace", MagicMock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            configure(protected, "disable", PASSWORD)
        assert web_auth.path.read_bytes() == before
        assert web_auth.authenticated(token) and web_auth.enabled
        assert not list(web_auth.path.parent.glob(f".{web_auth.path.name}-*"))

    @pytest.mark.parametrize(
        "headers",
        [
            {"Origin": "https://evil.test"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"X-KDM-Request": ""},
            {
                "Origin": "https://evil.test",
                "X-Forwarded-Host": "evil.test",
                "X-Forwarded-Proto": "https",
            },
        ],
    )
    def test_csrf_blocked_even_before_setup(self, client, headers, web_auth):
        response = client.post(
            "/api/auth/settings",
            headers=headers,
            json={"action": "enable", "password": PASSWORD, "confirm_password": PASSWORD},
        )
        assert response.status_code == 403 and not web_auth.enabled

    def test_same_origin_setup(self, client):
        response = client.post(
            "/api/auth/settings",
            headers={"Origin": "http://localhost"},
            json={"action": "enable", "password": PASSWORD, "confirm_password": PASSWORD},
        )
        assert response.status_code == 200

    def test_rate_limit_and_recovery(self, protected, monkeypatch):
        now = time.monotonic()
        monkeypatch.setattr("src.web.auth.time.monotonic", lambda: now)
        for _attempt in range(5):
            assert login(protected, password="wrong").status_code == 401
        response = login(protected)
        assert response.status_code == 429 and response.headers["retry-after"] == "60"
        monkeypatch.setattr("src.web.auth.time.monotonic", lambda: now + 61)
        assert login(protected).status_code == 200

    @pytest.mark.parametrize(
        ("host", "allowed"),
        [
            ("evil.test", False),
            ("kdm.example.com.evil.test", False),
            ("kdm.example.com:9999", False),
            ("kdm.example.com", True),
            ("KDM.Example.COM", True),
            ("kdm.example.com.", True),
            ("kdm.example.com:443", True),
            ("KDM.example.com.:443", True),
            ("kdm.example.com:80", False),
            ("kdm.example.com.:9999", False),
            ("kdm.example.com..", False),
            ("kdm.example.com:", False),
            ("user!@kdm.example.com", False),
            ("xkdm.example.com", False),
            ("", False),
            ("127.0.0.1:8080", True),
            ("localhost", True),
        ],
    )
    def test_public_origin_restricts_host(self, tmp_path, fake_miner, fake_login, host, allowed):
        auth = WebAuth(tmp_path / "web_auth.json", "https://kdm.example.com")
        app = create_app(fake_miner, fake_login, auth, LogBuffer())
        with TestClient(app, base_url="http://localhost") as browser:
            response = browser.get("/api/state", headers={"Host": host})
        assert (response.status_code != 400) is allowed

    @pytest.mark.parametrize(
        ("host", "allowed"),
        [
            ("kdm.lan:8080", True),
            ("kdm.lan.:8080", True),
            ("kdm.lan", False),
            ("kdm.lan:80", False),
        ],
    )
    def test_public_origin_with_port_trailing_dot(self, host, allowed):
        origin = DashboardOrigin("http://kdm.lan:8080")
        connection = SimpleNamespace(headers={"host": host})
        assert origin.host_allowed(connection) is allowed

    @pytest.mark.parametrize(
        ("host", "allowed"),
        [
            ("kdm", True),
            ("my_nas:8080", True),
            ("localhost.", True),
            ("app.localhost", True),
            ("KDM.Local", True),
            ("kdm.local.:8080", True),
            ("kdm.home.arpa", True),
            ("nas.lab.internal:8080", True),
            ("kdm.example", True),  # listed
            ("KDM.Example.:8080", True),
            ("nas.example", True),
            ("sub.kdm.example", False),
            ("kdm.example.evil.test", False),
            ("evil.test", False),
            ("kdm.lan", False),
            ("kdm.local.evil.test", False),
            ("kdm.evillocal", False),
            ("arpa.test", False),
            (".local", False),
            ("kdm..local", False),
            ("kdm.local..", False),
            ("kdm.local:", False),
            ("kdm.local:80:80", False),
            ("user@kdm", False),
            ("kdm/evil.test", False),
            ("kdm evil.test", False),
            ("kdm,evil.test", False),
            (":8080", False),
            ("", False),
        ],
    )
    def test_lan_names_are_trusted_and_other_names_only_when_listed(self, host, allowed):
        # A foreign website cannot make a browser resolve a LAN name to this server.
        origin = DashboardOrigin("", " kdm.example, ,NAS.example.,")
        assert origin.host_allowed(SimpleNamespace(headers={"host": host})) is allowed

    @pytest.mark.parametrize(
        "value",
        ["http://kdm.example", "kdm.example:8080", "*.example", "kdm..example", "kdm example"],
    )
    def test_allowed_hosts_takes_names_only(self, value):
        with pytest.raises(ValueError, match="ALLOWED_HOSTS") as error:
            DashboardOrigin("", value)
        assert value not in str(error.value)

    def test_a_listed_host_works_without_a_public_url(self, tmp_path, fake_miner, fake_login):
        auth = WebAuth(tmp_path / "web_auth.json", allowed_hosts="kdm.example")
        app = create_app(fake_miner, fake_login, auth, LogBuffer())
        headers = {"X-KDM-Request": "1", "Origin": "http://kdm.example:8080"}
        with TestClient(app, base_url="http://kdm.example:8080", headers=headers) as browser:
            assert browser.post("/api/miner/start").status_code == 200
            # The name is trusted, not every page: other origins stay refused.
            for origin in ("http://evil.test", "http://kdm.example", "null"):
                response = browser.post("/api/miner/start", headers={"Origin": origin})
                assert response.status_code == 403

    def test_a_refused_host_is_logged_once_a_minute(self, client, monkeypatch, caplog):
        now = time.monotonic()
        monkeypatch.setattr("src.web.auth.time.monotonic", lambda: now)
        for host in ("evil.test", "evil.test", "other.test"):
            assert client.get("/api/state", headers={"Host": host}).status_code == 400
        assert client.get("/healthz", headers={"Host": "evil.test"}).status_code == 200
        [line] = [r.getMessage() for r in caplog.records if r.name == "src.web.auth"]
        assert "'evil.test'" in line and "ALLOWED_HOSTS" in line
        monkeypatch.setattr("src.web.auth.time.monotonic", lambda: now + 61)
        assert client.get("/", headers={"Host": "x" * 5000 + ".test"}).status_code == 400
        [_, line] = [r.getMessage() for r in caplog.records if r.name == "src.web.auth"]
        assert "xxx" in line and len(line) < 250

    def by_address(self, tmp_path, fake_miner, fake_login, hashed, public, base_url, origin):
        auth = WebAuth(tmp_path / "web_auth.json", public)
        auth.save(hashed, {})
        app = create_app(fake_miner, fake_login, auth, LogBuffer())
        return TestClient(app, base_url=base_url, headers={"X-KDM-Request": "1", "Origin": origin})

    def test_ip_login_with_public_base_url(self, tmp_path, fake_miner, fake_login, hashed):
        ip = "http://203.0.113.5:8080"
        with self.by_address(
            tmp_path, fake_miner, fake_login, hashed, "http://kdm.lan:8080", ip, ip
        ) as c:
            assert login(c).status_code == 200

    def test_https_public_url_marks_only_its_own_cookie_secure(
        self, tmp_path, fake_miner, fake_login, hashed
    ):
        public = "https://kdm.example"
        by_ip = "http://203.0.113.5:8080"
        with self.by_address(tmp_path, fake_miner, fake_login, hashed, public, by_ip, by_ip) as c:
            response = login(c)
        assert response.status_code == 200
        assert "secure" not in response.headers["set-cookie"].lower()
        with self.by_address(tmp_path, fake_miner, fake_login, hashed, public, public, public) as c:
            response = login(c)
        assert response.status_code == 200
        assert "secure" in response.headers["set-cookie"].lower()

    def test_public_origin_through_a_proxy_that_keeps_the_ip_host(
        self, tmp_path, fake_miner, fake_login, hashed
    ):
        public = "https://kdm.example"
        with self.by_address(
            tmp_path, fake_miner, fake_login, hashed, public, "http://198.51.100.2:8080", public
        ) as c:
            response = login(c)
        assert response.status_code == 200
        assert "secure" in response.headers["set-cookie"].lower()

    def test_public_base_url_still_refuses_foreign_hosts_and_origins(
        self, tmp_path, fake_miner, fake_login, hashed
    ):
        ip = "http://203.0.113.5:8080"
        with self.by_address(
            tmp_path, fake_miner, fake_login, hashed, "http://kdm.lan:8080", ip, ip
        ) as c:
            assert login(c).status_code == 200  # control: the IP's own origin passes
            assert login(c, password="wrong").status_code == 401
            assert login(c).status_code == 200
            assert c.get("/api/state", headers={"Host": "evil.test"}).status_code == 400
            evil = {"Origin": "http://evil.test"}
            assert login(c).status_code == 200
            assert (
                c.post("/api/auth/login", headers=evil, json={"password": PASSWORD}).status_code
                == 403
            )
            polling = "/socket.io/?EIO=4&transport=polling"
            assert c.post(polling, headers=evil).status_code == 403
            assert c.post(polling).status_code != 403

    def test_vnc_by_ip_with_public_base_url(self, tmp_path, fake_miner, fake_login, hashed):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()

        def serve():
            connection, _ = server.accept()
            connection.sendall(b"RFB 003.008\n")
            time.sleep(2)

        threading.Thread(target=serve, daemon=True).start()
        fake_login.state, fake_login.attempt = "sign_in", 1
        fake_login.desktop = SimpleNamespace(port=server.getsockname()[1])
        ip = "http://203.0.113.5:8080"
        with self.by_address(
            tmp_path, fake_miner, fake_login, hashed, "http://kdm.lan:8080", ip, ip
        ) as c:
            assert login(c).status_code == 200
            headers = {
                "Host": "203.0.113.5:8080",  # the test client's websocket sends its own Host otherwise
                "Cookie": f"{WebAuth.COOKIE}={c.cookies.get(WebAuth.COOKIE)}",
            }
            with c.websocket_connect("/api/session/vnc", headers={**headers, "Origin": ip}) as ws:
                assert ws.receive_bytes() == b"RFB 003.008\n"
                # Wait for the bridge's closing frame: the test client cancels the app task
                # right after its own disconnect, which races the bridge's cleanup.
                ws.close()
                with pytest.raises(WebSocketDisconnect):
                    while True:
                        ws.receive_bytes()
            with (
                pytest.raises(WebSocketDisconnect) as error,
                c.websocket_connect(
                    "/api/session/vnc", headers={**headers, "Origin": "http://evil.test"}
                ),
            ):
                pass
            assert error.value.code == 1008
        server.close()

    def test_security_headers_on_dashboard(self, client):
        response = client.get("/")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert "default-src 'self'" in response.headers["content-security-policy"]

    def test_csp_allows_frames_from_the_kick_player_only(self, client):
        assert client.get("/").headers["content-security-policy"] == (
            "default-src 'self'; img-src 'self' https: data:; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'self'; frame-src https://player.kick.com"
        )

    def test_static_files_are_not_sniffed_or_framed(self, client):
        h = client.get("/static/app.js").headers
        assert h["x-content-type-options"] == "nosniff"
        assert h["x-frame-options"] == "DENY"
        assert h["content-security-policy"] == "frame-ancestors 'none'"

    def test_guard_rejections_carry_security_headers(
        self, protected, tmp_path, fake_miner, fake_login
    ):
        def check(response, status):
            assert response.status_code == status
            h = response.headers
            assert h["x-content-type-options"] == "nosniff"
            assert h["x-frame-options"] == "DENY"
            assert h["referrer-policy"] == "same-origin"
            assert "no-store" in h["cache-control"]
            assert "default-src 'self'" in h["content-security-policy"]

        check(protected.get("/", follow_redirects=False), 303)
        check(protected.get("/api/state"), 401)
        check(protected.post("/api/miner/stop", headers={"Sec-Fetch-Site": "cross-site"}), 403)
        check(protected.post("/api/auth/login", content=b"x" * 16385), 413)
        auth = WebAuth(tmp_path / "w.json", "https://kdm.example.com")
        with TestClient(create_app(fake_miner, fake_login, auth, LogBuffer())) as browser:
            check(browser.get("/api/state", headers={"Host": "evil.test"}), 400)

    def test_no_secret_echo_or_cache(self, protected):
        response = protected.post("/api/auth/login", json={"password": {"secret": PASSWORD}})
        assert response.status_code == 422 and PASSWORD not in response.text
        assert "no-store" in response.headers["cache-control"]
        assert "sessions" not in protected.get("/api/auth/status").json()
        assert protected.post("/api/auth/login", content=b"x" * 16385).status_code == 413
        assert protected.post("/api/auth/login", content=b"{bad json").status_code == 422

    def test_unauthenticated_websocket_upgrade_rejected(self, protected):
        with (
            pytest.raises(WebSocketDisconnect) as error,
            protected.websocket_connect("/socket.io/?EIO=4&transport=websocket"),
        ):
            pass
        assert error.value.code == 1008

    def test_cross_origin_socket_polling_rejected(self, client):
        assert (
            client.get(
                "/socket.io/?EIO=4&transport=polling", headers={"Origin": "https://evil.test"}
            ).status_code
            == 403
        )

    def test_live_anonymous_socket_is_disconnected_when_protection_is_enabled(self, client):
        with client.websocket_connect(
            "ws://localhost/socket.io/?EIO=4&transport=websocket",
            headers={"Upgrade": "websocket"},
        ) as connection:
            assert connection.receive_text().startswith("0")
            connection.send_text("40")
            assert frame(connection).startswith("40")
            assert configure(client).status_code == 200
            assert frame(connection) == "41"
        with client.websocket_connect(
            "ws://localhost/socket.io/?EIO=4&transport=websocket",
            headers={"Upgrade": "websocket"},
        ) as connection:
            assert connection.receive_text().startswith("0")
            connection.send_text("40")
            assert frame(connection).startswith("40")
            assert client.post("/api/auth/logout").status_code == 200
            assert frame(connection) == "41"

    def test_second_enable_cannot_replace_password(self, protected):
        login(protected)
        assert configure(protected).status_code == 409


class TestAuthStorageAndSockets:
    def test_corrupt_storage_fails_closed(self, tmp_path, web_auth):
        path = tmp_path / "web_auth.json"
        for content in (
            "{",
            "{}",
            '{"version":1,"password_hash":"broken","sessions":{}}',
            '{"version":1,"password_hash":"","sessions":{"bad":42}}',
        ):
            path.write_text(content)
            with pytest.raises((ValueError, KeyError)):
                WebAuth(path)

    def test_salts_differ(self):
        assert WebAuth.hash_password(PASSWORD) != WebAuth.hash_password(PASSWORD)

    def test_global_rate_limit_bounds_memory(self, tmp_path):
        auth = WebAuth(tmp_path / "auth.json")
        for index in range(30):
            auth.limit(Request({"type": "http", "client": (str(index), 80)}))
        with pytest.raises(HTTPException) as error:
            auth.limit(Request({"type": "http", "client": ("another-ip", 80)}))
        assert error.value.status_code == 429 and len(auth.attempts) == 30

    @pytest.mark.asyncio
    async def test_socket_connection_and_events_recheck_sessions(
        self, tmp_path, hashed, monkeypatch
    ):
        auth = WebAuth(tmp_path / "auth.json")
        sio = AuthSocketServer(auth)
        scope = {"type": "websocket", "headers": []}
        assert sio.register("anonymous", scope)
        auth.save(hashed, {})
        assert not sio.register("blocked", scope)
        disconnect = AsyncMock(side_effect=lambda sid: sio.forget(sid))  # noqa: PLW0108
        monkeypatch.setattr(sio, "disconnect", disconnect)
        await sio.prune()
        disconnect.assert_awaited_once_with("anonymous")
        token, sessions = auth.new_session()
        auth.save(hashed, sessions)
        scope["headers"] = [(b"cookie", f"{auth.COOKIE}={token}".encode())]
        assert sio.register("authenticated", scope)
        assert await sio.authorize("authenticated")
        auth.sessions.clear()
        await sio.emit("private_update", {"secret": "must not leak"})
        assert "authenticated" not in sio.tokens
        assert not sio.expirations

    @pytest.mark.asyncio
    async def test_socket_deadline_disconnects_without_more_traffic(
        self, tmp_path, hashed, monkeypatch
    ):
        now = 1_700_000_000.0
        expires_at = now + 60
        # Control only the auth module's wall clock, leaving the event loop clock alone.
        monkeypatch.setattr("src.web.auth.time", SimpleNamespace(time=lambda: now))
        auth = WebAuth(tmp_path / "auth.json")
        auth.save(hashed, {auth.digest("token"): expires_at})
        sio = AuthSocketServer(auth)
        disconnect = AsyncMock(side_effect=lambda sid: sio.forget(sid))  # noqa: PLW0108
        monkeypatch.setattr(sio, "disconnect", disconnect)
        timer = MagicMock(spec=asyncio.TimerHandle)
        schedule = MagicMock(return_value=timer)

        # Simulate setup taking time; registration must use the remaining lifetime.
        now += 15
        with monkeypatch.context() as scheduling:
            scheduling.setattr(asyncio.get_running_loop(), "call_later", schedule)
            assert sio.register(
                "idle", {"type": "websocket", "headers": [(b"cookie", b"kdm_session=token")]}
            )

        schedule.assert_called_once()
        delay, expire = schedule.call_args.args
        assert delay == 45
        assert sio.expirations["idle"] is timer
        disconnect.assert_not_awaited()

        # Fire the real scheduled callback at expiry without waiting on real time.
        now = expires_at
        expiry_task = expire()
        # The event loop ignores timer return values: a bare coroutine never runs.
        assert isinstance(expiry_task, asyncio.Task)
        await expiry_task
        disconnect.assert_awaited_once_with("idle")
        assert "idle" not in sio.tokens
        assert "idle" not in sio.expirations
        timer.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_refused_socket_is_forgotten_without_a_disconnect_event(self, tmp_path, hashed):
        # Socket.IO fires that event only for a sid its manager still knows.
        auth = WebAuth(tmp_path / "auth.json")
        auth.save(hashed, {auth.digest("token"): time.time() + 60})
        sio = AuthSocketServer(auth)
        sio.register("gone", {"type": "websocket", "headers": [(b"cookie", b"kdm_session=token")]})
        timer = sio.expirations["gone"]
        auth.save(hashed, {})
        await sio.prune()
        assert sio.tokens == {} and sio.expirations == {} and timer.cancelled()

    @pytest.mark.asyncio
    async def test_registering_again_cancels_the_old_expiry(self, tmp_path, hashed):
        auth = WebAuth(tmp_path / "auth.json")
        auth.save(hashed, {auth.digest("token"): time.time() + 60})
        sio = AuthSocketServer(auth)
        scope = {"type": "websocket", "headers": [(b"cookie", b"kdm_session=token")]}
        assert sio.register("again", scope)
        first = sio.expirations["again"]
        assert sio.register("again", scope)
        assert first.cancelled() and not sio.expirations["again"].cancelled()
        assert not sio.register("again", {"type": "websocket", "headers": []})
        assert sio.tokens == {} and sio.expirations == {}

    def test_disabling_protection_forgets_every_socket(self, protected):
        # A token left behind would count as an open dashboard for good.
        sio = protected.app.app.engineio_server
        login(protected)
        sio.tokens["gone"] = "old"
        assert configure(protected, "disable", PASSWORD).status_code == 200
        assert sio.tokens == {}

    @pytest.mark.asyncio
    async def test_provisional_socket_cannot_receive_private_broadcast(self, tmp_path, monkeypatch):
        sio = AuthSocketServer(WebAuth(tmp_path / "auth.json"))
        sid = await sio.manager.connect("unverified-transport", "/")

        async def disconnect(client_sid):
            await sio.manager.disconnect(client_sid, "/")

        rejected = AsyncMock(side_effect=disconnect)
        monkeypatch.setattr(sio, "disconnect", rejected)
        send = AsyncMock()
        monkeypatch.setattr(sio, "_send_eio_packet", send)
        await sio.emit("private_update", {"secret": "must not leak"})
        rejected.assert_awaited_once_with(sid)
        send.assert_not_awaited()

    def test_auth_text(self):
        assert "invalid_password" in AUTH_TEXT and "request_failed" in AUTH_TEXT
        assert AUTH_TEXT["help"] == (
            "Changing the password signs out other sessions. Disabling protection clears it."
        )
