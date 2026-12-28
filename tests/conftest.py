import os

import pytest
from fastapi.testclient import TestClient

from src.auth.session import SessionError, SessionStore
from src.config import Settings
from src.discord import DiscordNotifier
from src.selection import Ranking
from src.web import auth as auth_module
from src.web.app import create_app
from src.web.auth import WebAuth
from src.web.state import LogBuffer


@pytest.fixture(autouse=True)
def killpg_calls(monkeypatch):
    # A fake process pid must never reach the real os.killpg: killpg(1) is kill(-1),
    # which ends every process of the user running the tests.
    calls = []

    def fake(pid, sig):
        calls.append((pid, sig))
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", fake)
    return calls


class FakeMiner:
    def __init__(self, sessions):
        self.settings, self.sessions = Settings(), sessions
        self.state, self.reason, self.path, self.last_refresh = "idle", "", "", None
        self.campaigns, self.target, self.idle_channel = [], None, None
        self.daily_left, self.daily_case, self.rows = None, "", []
        self.skipped, self.claims = {}, []
        self.refused: set[str] = set()
        self.channels, self.channels_at = [], None
        self.thumbnail = ""
        self.session_checked_at, self.session_check = None, ""
        self.followed: set[str] = set()
        self.followed_live: dict[str, bool | None] = {}
        self.followed_loaded = False
        self.points: dict[str, dict] = {}
        self.on_change = lambda: None
        self.calls = []
        self.cookie_failure = None
        self.reload_wait = 0
        self.discord = DiscordNotifier(self.settings)

    def cooldowns(self):
        return []

    def ranking(self):
        return Ranking([], frozenset(), {}, frozenset(), {})

    def daily_minutes(self):
        return self.daily_left

    def case_rows(self):
        return self.rows

    def stall_status(self):
        return None

    async def accept_cookies(self, cookies):
        self.calls.append(("accept_cookies", cookies))
        if self.cookie_failure:
            raise self.cookie_failure

    def set_enabled(self, campaign_id, enabled):
        self.calls.append(("set_enabled", campaign_id, enabled))

    def set_preferred(self, campaign_id, preferred):
        self.calls.append(("set_preferred", campaign_id, preferred))

    def set_channel(self, campaign_id, slug):
        self.calls.append(("set_channel", campaign_id, slug))

    def set_mining(self, game_order, unlisted, order, mine_unlinked):
        self.calls.append(("set_mining", game_order, unlisted, order, mine_unlinked))

    def set_open_cases(self, enabled):
        self.calls.append(("set_open_cases", enabled))

    def set_session_check(self, enabled):
        self.calls.append(("set_session_check", enabled))

    def set_discord(self, url=None, events=None, remove=False, mention=None):
        self.calls.append(("set_discord", url, events, remove, mention))

    def set_idle_watch(self, enabled):
        self.calls.append(("set_idle_watch", enabled))

    def set_idle_channels(self, channels):
        self.calls.append(("set_idle_channels", channels))

    def set_blocked(self, channels):
        self.calls.append(("set_blocked", channels))

    def set_ignored(self, rewards):
        self.calls.append(("set_ignored", rewards))

    def pause(self, until):
        self.calls.append(("pause", until))

    def reload(self):
        self.calls.append(("reload",))
        return self.reload_wait

    def start(self):
        self.calls.append(("start",))

    def stop(self):
        self.calls.append(("stop",))

    async def logout(self):
        self.calls.append(("logout",))


class FakeLogin:
    def __init__(self):
        self.state, self.attempt, self.error, self.desktop = "idle", 0, None, None
        self.on_change = lambda: None
        self.calls = []
        self.failure = None

    def status(self):
        return {"state": self.state, "error": self.error, "attempt": self.attempt}

    def request_login(self):
        self.calls.append("request_login")

    async def finish(self):
        self.calls.append("finish")
        if self.failure:
            raise SessionError(self.failure)

    async def retry(self):
        self.calls.append("retry")
        if self.failure:
            raise SessionError(self.failure)

    async def cancel(self):
        self.calls.append("cancel")


@pytest.fixture
def web_dir(tmp_path, monkeypatch):
    web = tmp_path / "web"
    (web / "static").mkdir(parents=True)
    (web / "index.html").write_text("<p>__APP_VERSION__</p>")
    (web / "login.html").write_text('<form id="web-auth-login"></form>')
    for name in ("auth.js", "auth.css", "styles.css", "favicon.png", "favicon.svg", "app.js"):
        (web / "static" / name).write_text("x")
    (web / "static/fonts").mkdir()
    (web / "static/fonts/sofia-sans-semi-condensed-latin.woff2").write_bytes(b"x")
    monkeypatch.setattr(auth_module, "WEB_DIR", web)
    return web


@pytest.fixture
def fake_miner(tmp_path):
    return FakeMiner(SessionStore(tmp_path / "session.json"))


@pytest.fixture
def fake_login():
    return FakeLogin()


@pytest.fixture
def web_auth(tmp_path):
    return WebAuth(tmp_path / "web_auth.json")


@pytest.fixture
def client(web_dir, fake_miner, fake_login, web_auth):
    app = create_app(fake_miner, fake_login, web_auth, LogBuffer())
    with TestClient(
        app,
        base_url="http://localhost",
        headers={"X-KDM-Request": "1", "Origin": "http://localhost"},
    ) as browser:
        yield browser
