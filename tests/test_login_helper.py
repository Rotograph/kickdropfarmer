import asyncio
import importlib.util
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from curl_cffi.requests.exceptions import RequestException

from src.kick.api import KickAPI
from src.kick.http import KickError, KickHTTP


spec = importlib.util.spec_from_file_location(
    "login_helper", Path(__file__).parents[1] / "scripts" / "login_helper.py"
)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
HELPER_READY = getattr(helper, "dashboard_ready", None)  # fake_run replaces it


def lookup(*present):
    return lambda name: f"/bin/{name}" if name in present else None


def test_find_browser_explicit_wins_when_it_exists():
    assert (
        helper.find_browser("/x/chrome", which=lookup("chromium"), exists=lambda p: True)
        == "/x/chrome"
    )
    assert (
        helper.find_browser("/x/chrome", which=lookup("chromium"), exists=lambda p: False) is None
    )


def test_find_browser_path_order():
    found = helper.find_browser(env={}, which=lookup("msedge", "chromium"), exists=lambda p: False)
    assert found == "/bin/chromium"


def test_find_browser_windows_install_dirs():
    env = {"ProgramFiles(x86)": "C:/pf86", "LocalAppData": "C:/local"}
    wanted = helper.os.path.join("C:/local", r"Google\Chrome\Application\chrome.exe")
    found = helper.find_browser(env=env, which=lookup(), exists=lambda p: p == wanted)
    assert found == wanted


def test_find_browser_none():
    assert helper.find_browser(env={}, which=lookup(), exists=lambda p: False) is None


@pytest.mark.parametrize(
    "name", ["google-chrome-stable", "microsoft-edge", "microsoft-edge-stable"]
)
def test_find_browser_linux_package_names(name):
    assert helper.find_browser(env={}, which=lookup(name), exists=lambda p: False) == f"/bin/{name}"


def test_remove_profile_names_a_profile_it_could_not_remove(tmp_path, monkeypatch, capsys):
    profile = tmp_path / "kdm-login-x"
    profile.mkdir()
    monkeypatch.setattr(helper, "shutil", SimpleNamespace(rmtree=lambda *a, **k: None))
    monkeypatch.setattr(helper, "time", SimpleNamespace(sleep=lambda s: None))
    helper.remove_profile(str(profile))
    out = capsys.readouterr().out
    assert str(profile) in out and "Kick session" in out and "delete" in out


def test_kick_cookies_filters_domains():
    cookies = [
        {"name": "a", "domain": ".kick.com"},
        {"name": "b", "domain": "kick.com"},
        {"name": "c", "domain": "www.Kick.com"},
        {"name": "d", "domain": "evilkick.com"},
        {"name": "e", "domain": "kick.com.evil.net"},
        {"name": "f"},
    ]
    assert [c["name"] for c in helper.kick_cookies(cookies)] == ["a", "b", "c"]


def test_payload_keeps_only_known_fields():
    cookie = {
        "name": "session_token",
        "value": "1%7Cabc",
        "domain": ".kick.com",
        "path": "/",
        "expires": 1.5e9,
        "secure": True,
        "httpOnly": True,
        "sameSite": "Lax",
        "size": 40,
        "priority": "Medium",
    }
    body = helper.payload("ABCD-EFGH", [cookie])
    assert body["code"] == "ABCD-EFGH"
    assert set(body["cookies"][0]) == {
        "name",
        "value",
        "domain",
        "path",
        "expires",
        "secure",
        "httpOnly",
        "sameSite",
    }


@pytest.mark.parametrize(
    "detail,kept", [("helper_code_invalid", True), ("a b", False), ("x" * 50, False)]
)
def test_detail_pattern(detail, kept):
    assert bool(helper.DETAIL.fullmatch(str(detail))) is kept


SECRET = "1%7Csecretvalue"
COOKIES = [{"name": "session_token", "value": SECRET, "domain": ".kick.com"}]


class FakeProcess:
    def __init__(self, argv):
        self.argv, self.alive = argv, True

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.alive = False

    def kill(self):
        self.alive = False

    def wait(self, timeout=None):
        if self.alive:
            raise subprocess.TimeoutExpired("browser", timeout)


@pytest.fixture
def fake_run(monkeypatch, tmp_path):
    """run() with a fake browser, CDP and clock; returns the shared state."""
    state = SimpleNamespace(procs=[], cookies=COOKIES, profile=tmp_path / "kdm-login-test")

    def popen(argv, **_kwargs):
        state.procs.append(FakeProcess(argv))
        return state.procs[-1]

    def mkdtemp(prefix):
        state.profile.mkdir()
        (state.profile / "Cookies").write_text("x")
        return str(state.profile)

    async def cdp(address, method, params=None, timeout=10):
        return {"cookies": state.cookies} if method == "Storage.getCookies" else {}

    async def ready(server):
        return True

    real_sleep = asyncio.sleep
    monkeypatch.setattr(helper, "dashboard_ready", ready)
    monkeypatch.setattr(
        helper, "subprocess", SimpleNamespace(Popen=popen, TimeoutExpired=subprocess.TimeoutExpired)
    )
    monkeypatch.setattr(helper, "tempfile", SimpleNamespace(mkdtemp=mkdtemp))
    monkeypatch.setattr(helper, "cdp_command", cdp)
    monkeypatch.setattr(helper, "asyncio", SimpleNamespace(sleep=lambda s: real_sleep(0)))
    monkeypatch.setattr(
        helper, "time", SimpleNamespace(monotonic=time.monotonic, sleep=lambda s: None)
    )
    return state


def args(timeout=1.0):
    return SimpleNamespace(server="http://dash:8080", timeout=timeout)


def check_cleanup(state, capsys):
    out = capsys.readouterr()
    assert not state.profile.exists()
    assert state.procs and not state.procs[-1].alive
    assert not any(SECRET in a or "secretvalue" in a for a in state.procs[-1].argv)
    assert "secretvalue" not in out.out + out.err
    return out.out


async def test_run_signs_in_and_uploads(fake_run, monkeypatch, capsys):
    sent = []

    async def upload(server, body):
        sent.append((server, body["code"], [c["name"] for c in body["cookies"]]))
        return 200, ""

    monkeypatch.setattr(helper, "upload", upload)
    assert await helper.run(args(), "/bin/chrome", "ABCD-EFGH") == 0
    assert sent == [("http://dash:8080", "ABCD-EFGH", ["session_token"])]
    assert "Signed in." in check_cleanup(fake_run, capsys)


async def test_run_reports_a_refused_upload(fake_run, monkeypatch, capsys):
    async def upload(server, body):
        return 400, "session_token_invalid"

    monkeypatch.setattr(helper, "upload", upload)
    assert await helper.run(args(), "/bin/chrome", "ABCD-EFGH", ask=pytest.fail) == 1
    out = check_cleanup(fake_run, capsys)
    assert "The dashboard refused the session: HTTP 400 session_token_invalid" in out


def uploads_answering(monkeypatch, answers):
    sent = []

    async def upload(server, body):
        sent.append((body["code"], body["cookies"]))
        return answers[len(sent) - 1]

    monkeypatch.setattr(helper, "upload", upload)
    return sent


async def test_run_asks_for_a_new_code_and_keeps_the_cookies(fake_run, monkeypatch, capsys):
    invalid = (401, "helper_code_invalid")
    sent = uploads_answering(monkeypatch, [invalid, invalid, (200, "")])
    codes = iter(["NEW1-CODE", " NEW2-CODE "])
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return next(codes)

    assert await helper.run(args(), "/bin/chrome", "ABCD-EFGH", ask=ask) == 0
    assert [code for code, _ in sent] == ["ABCD-EFGH", "NEW1-CODE", "NEW2-CODE"]
    assert all(cookies == sent[0][1] for _, cookies in sent)  # one sign-in, kept in memory
    assert len(fake_run.procs) == 1 and len(asked) == 2
    out = check_cleanup(fake_run, capsys)
    assert "Signed in." in out and "new code" in out


async def test_run_gives_up_after_three_codes(fake_run, monkeypatch, capsys):
    sent = uploads_answering(monkeypatch, [(401, "helper_code_invalid")] * 5)
    assert await helper.run(args(), "/bin/chrome", "ABCD-EFGH", ask=lambda p: "WXYZ-WXYZ") == 1
    assert len(sent) == 3
    out = check_cleanup(fake_run, capsys)
    assert "The dashboard refused the session: HTTP 401 helper_code_invalid" in out


async def test_run_retries_the_same_code_when_kick_was_unavailable(fake_run, monkeypatch, capsys):
    down, invalid = (503, "kick_unavailable"), (401, "helper_code_invalid")
    sent = uploads_answering(monkeypatch, [down, invalid, (200, "")])
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return "" if len(asked) == 1 else "NEW1-CODE"  # Enter, then a new code

    assert await helper.run(args(), "/bin/chrome", "ABCD-EFGH", ask=ask) == 0
    assert [code for code, _ in sent] == ["ABCD-EFGH", "ABCD-EFGH", "NEW1-CODE"]
    assert all(cookies == sent[0][1] for _, cookies in sent) and len(fake_run.procs) == 1
    assert "Enter" in asked[0] and "code" in asked[1].lower()
    out = check_cleanup(fake_run, capsys)
    assert "Signed in." in out and "Kick" in out


async def test_run_gives_up_after_three_tries_while_kick_is_unavailable(
    fake_run, monkeypatch, capsys
):
    sent = uploads_answering(monkeypatch, [(503, "kick_unavailable")] * 5)
    assert await helper.run(args(), "/bin/chrome", "ABCD-EFGH", ask=lambda p: "") == 1
    assert [code for code, _ in sent] == ["ABCD-EFGH"] * 3
    out = check_cleanup(fake_run, capsys)
    assert "The dashboard refused the session: HTTP 503 kick_unavailable" in out


class Unreachable:
    """aiohttp.ClientSession whose requests fail like an unreachable dashboard."""

    def __init__(self, error, **_kwargs):
        self.error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def post(self, *_args, **_kwargs):
        raise self.error

    get = post


class Answering(Unreachable):
    """aiohttp.ClientSession whose GET answers with a status."""

    def get(self, url, **_kwargs):
        self.url = url
        return self

    @property
    def status(self):
        return self.error


@pytest.mark.parametrize(
    ("session", "message"),
    [
        (lambda **kw: Unreachable(helper.aiohttp.ClientConnectionError("down"), **kw), "reach"),
        (lambda **kw: Unreachable(TimeoutError(), **kw), "reach"),
        (lambda **kw: Answering(404, **kw), "HTTP 404"),
    ],
)
async def test_run_checks_the_dashboard_before_starting_a_browser(
    fake_run, monkeypatch, capsys, session, message
):
    monkeypatch.setattr(helper, "dashboard_ready", HELPER_READY)
    monkeypatch.setattr(helper.aiohttp, "ClientSession", session)
    monkeypatch.setattr(helper, "upload", pytest.fail)
    assert await helper.run(args(), "/bin/chrome", "ABCD-EFGH") == 1
    out = capsys.readouterr().out
    assert fake_run.procs == [] and "http://dash:8080" in out and message in out
    assert "Traceback" not in out


async def test_dashboard_ready_asks_the_public_status_route(monkeypatch):
    seen = []

    def session(**kw):
        seen.append(Answering(200, **kw))
        return seen[-1]

    monkeypatch.setattr(helper.aiohttp, "ClientSession", session)
    assert await helper.dashboard_ready("http://dash:8080") is True
    assert seen[0].url == "http://dash:8080/api/auth/status"


@pytest.mark.parametrize("error", [helper.aiohttp.ClientConnectionError("down"), TimeoutError()])
async def test_run_reports_an_unreachable_dashboard(fake_run, monkeypatch, capsys, error):
    monkeypatch.setattr(helper.aiohttp, "ClientSession", lambda **kw: Unreachable(error, **kw))
    assert await helper.run(args(), "/bin/chrome", "ABCD-EFGH") == 1
    out = check_cleanup(fake_run, capsys)
    assert "Could not reach the dashboard at http://dash:8080" in out
    assert "Traceback" not in out


async def test_run_times_out_without_a_sign_in(fake_run, monkeypatch, capsys):
    fake_run.cookies = []
    monkeypatch.setattr(helper, "upload", pytest.fail)
    assert await helper.run(args(timeout=0.0005), "/bin/chrome", "ABCD-EFGH") == 1
    assert "No sign-in within" in check_cleanup(fake_run, capsys)


async def test_run_cleans_up_when_cancelled(fake_run, monkeypatch, capsys):
    fake_run.cookies = []
    monkeypatch.setattr(helper, "upload", pytest.fail)
    task = asyncio.create_task(helper.run(args(timeout=5), "/bin/chrome", "ABCD-EFGH"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    check_cleanup(fake_run, capsys)


async def test_the_upload_waits_as_long_as_the_dashboard_waits_for_kick(monkeypatch):
    waited = 0.0

    async def sleep(seconds):
        nonlocal waited
        waited += seconds

    class Silent:
        async def request(self, *_args, **_kwargs):
            await sleep(5 + 15)  # the connect and read timeout of KickHTTP
            raise RequestException("timed out")

    with pytest.raises(KickError):  # what the dashboard answers with 503 kick_unavailable
        await KickAPI(KickHTTP(lambda: "1|a", session=Silent(), sleep=sleep)).progress([])

    patience = []

    def session(**kwargs):
        patience.append(kwargs["timeout"].total)
        return Unreachable(TimeoutError(), **kwargs)

    monkeypatch.setattr(helper.aiohttp, "ClientSession", session)
    await helper.upload("http://dash:8080", {})
    assert patience[0] > waited  # else the sign-in is thrown away before the 503 comes
