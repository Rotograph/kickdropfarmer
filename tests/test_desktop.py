# Ported from rangermix/TwitchDropsMiner (MIT), tests/test_container_login.py at c04eabc.
import asyncio
import os
import socket
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import src.auth.desktop as desktop_module
from src.auth.desktop import (
    PRIVACY_ARGS,
    BrowserIsolation,
    ContainerDesktop,
    LoginFlow,
    ProfileChromium,
    prepare_profile,
    renew_cookies,
    stop_process,
)
from src.auth.session import SessionError, session_token
from tests.test_session import OWNER_CHECK, cdp_server, methods


TOKEN = [{"name": "session_token", "value": "1%7Ct", "domain": ".kick.com"}]
FAR_FUTURE = 4_000_000_000.0  # 2096
DATED = [{**TOKEN[0], "expires": FAR_FUTURE}]


class FakeDesktop:
    instances: list["FakeDesktop"] = []
    viewer = None

    def __init__(self):
        self.environment = {"DISPLAY": ":private"}
        self.port = 12345
        self.closed = False
        FakeDesktop.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.closed = True


class FakeBrowser:
    def __init__(self, cookies, environment, profile, url, *, capture=False, extra_args=()):
        self.url, self.capture, self.profile = url, capture, profile
        self.exit = asyncio.Event()
        self.exit_code = 0
        self.process = SimpleNamespace(wait=self.wait)
        self.cookies = AsyncMock(return_value=cookies)
        self.closed = False

    async def wait(self):
        await self.exit.wait()
        return self.exit_code

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.closed = True

    async def finish(self):
        self.exit.set()


def fake_browser(cookies):
    def create(*args, **kwargs):
        browser = FakeBrowser(cookies, *args, **kwargs)
        create.browsers.append(browser)
        return browser

    create.browsers = []
    return create


async def settle(flow, state):
    async with asyncio.timeout(1):
        while flow.state != state:
            await asyncio.sleep(0)


async def record(got, cookies):
    got.append(cookies)


async def noop_cookies(_cookies):
    pass


def isolation_for_test(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr("pwd.getpwnam", lambda name: SimpleNamespace(pw_uid=10001, pw_gid=10001))
    return BrowserIsolation()


def test_isolation_refuses_non_root(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(SessionError, match="BROWSER_UNAVAILABLE"):
        BrowserIsolation()


def test_isolation_refuses_missing_or_root_user(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    def missing(name):
        assert name == "kdm-browser"
        raise KeyError(name)

    monkeypatch.setattr("pwd.getpwnam", missing)
    with pytest.raises(SessionError, match="BROWSER_UNAVAILABLE"):
        BrowserIsolation()
    monkeypatch.setattr("pwd.getpwnam", lambda name: SimpleNamespace(pw_uid=0, pw_gid=0))
    with pytest.raises(SessionError, match="BROWSER_ISOLATION"):
        BrowserIsolation()


def test_private_data_directory_is_protected_and_unsupported_mounts_fail_closed(
    tmp_path, monkeypatch
):
    isolation = isolation_for_test(monkeypatch)
    private = tmp_path / "data"
    private.mkdir()
    isolation.protect(private)
    assert private.stat().st_mode & 0o777 == 0o700
    private.chmod(0o777)
    monkeypatch.setattr(Path, "chmod", lambda path, mode: None)
    with pytest.raises(SessionError, match="BROWSER_ISOLATION"):
        isolation.protect(private)


def test_protect_rejects_world_readable(tmp_path, monkeypatch):
    iso = isolation_for_test(monkeypatch)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(Path, "chmod", lambda self, mode: None)
    data_mode = data.stat().st_mode
    if not data_mode & 0o077:
        os.chmod(data, 0o755)
    with pytest.raises(SessionError, match="BROWSER_ISOLATION"):
        iso.protect(data)


def test_interactive_environment_omits_miner_secrets(monkeypatch):
    monkeypatch.setenv("KDM_SECRET", "private token")
    monkeypatch.setenv("CHROMIUM_USER_FLAGS", "--allow-file-access")
    monkeypatch.setenv("TZ", "America/Chicago")
    environment = BrowserIsolation.environment()
    assert environment.get("TZ") == "America/Chicago"
    assert "KDM_SECRET" not in environment and "CHROMIUM_USER_FLAGS" not in environment


def record_ownership(monkeypatch):
    # Tests do not run as root: record the inode each fchown/fchmod reaches instead.
    owned = []
    monkeypatch.setattr(
        os, "fchown", lambda fd, uid, gid: owned.append((os.fstat(fd).st_ino, uid, gid))
    )
    monkeypatch.setattr(os, "chown", lambda path, uid, gid, **_: owned.append((path, uid, gid)))
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: owned.append((os.fstat(fd).st_ino, mode)))
    return owned


async def test_desktop_protects_data_and_leaves_profile_to_the_browser(tmp_path, monkeypatch):
    isolation_for_test(monkeypatch)
    for name in ("DATA_DIR", "LOG_DIR", "BROWSER_DIR"):
        monkeypatch.setattr(desktop_module, name, tmp_path / name.lower())
    record_ownership(monkeypatch)
    monkeypatch.setattr(desktop_module.shutil, "which", lambda name: "/usr/bin/" + name)

    async def launch(self, program, *args, **options):
        raise SessionError("BROWSER_START")

    monkeypatch.setattr(ContainerDesktop, "launch", launch)
    desktop = ContainerDesktop()
    with pytest.raises(SessionError, match="BROWSER_START"):
        await desktop.__aenter__()
    for path in (tmp_path / "data_dir", tmp_path / "log_dir"):
        assert path.stat().st_mode & 0o777 == 0o700
    assert not (tmp_path / "browser_dir").exists() and desktop.root is None


def config_paths(tmp_path, monkeypatch):
    for name in ("DATA_DIR", "LOG_DIR"):
        monkeypatch.setattr(desktop_module, name, tmp_path / name.lower())


def root_in_container(tmp_path, monkeypatch):
    """What the browser code needs to run for real: root, the browser user, private paths."""
    isolation = isolation_for_test(monkeypatch)
    config_paths(tmp_path, monkeypatch)
    record_ownership(monkeypatch)
    (tmp_path / "t").mkdir()
    monkeypatch.setattr(desktop_module.tempfile, "tempdir", str(tmp_path / "t"))
    monkeypatch.setattr(desktop_module.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(desktop_module, "_user_agents", {"/usr/bin/chromium": None})
    return isolation


def fake_programs(monkeypatch, *, display=b"7\n"):
    """Start no program: Xvfb only writes `display` to its pipe, x11vnc only greets on its port."""
    started = []

    async def greet(_reader, writer):
        writer.write(b"RFB 003.008\n")
        await writer.drain()
        writer.close()

    async def spawn(program, *args, **options):
        process = SimpleNamespace(pid=4000 + len(started), returncode=None)

        async def wait():
            process.returncode = 0

        process.wait = wait
        started.append(
            SimpleNamespace(program=program, args=args, options=options, process=process)
        )
        if program == "Xvfb":
            os.write(int(args[args.index("-displayfd") + 1]), display)
        if program == "x11vnc":
            process.server = await asyncio.start_server(
                greet, "127.0.0.1", int(args[args.index("-rfbport") + 1])
            )
        return process

    monkeypatch.setattr(desktop_module.asyncio, "create_subprocess_exec", spawn)
    return started


async def test_desktop_runs_a_window_manager_and_a_loopback_vnc_server(
    tmp_path, monkeypatch, killpg_calls
):
    root_in_container(tmp_path, monkeypatch)
    started = fake_programs(monkeypatch)
    async with ContainerDesktop() as desktop:
        assert desktop.environment["DISPLAY"] == ":7"
    started[-1].process.server.close()
    assert [p.program for p in started] == ["Xvfb", "openbox", "x11vnc"]
    xvfb, _, vnc = started
    assert "1280x800x24" in xvfb.args
    assert "-localhost" in vnc.args and str(desktop.port) in vnc.args
    assert {pid for pid, _ in killpg_calls} == {4000, 4001, 4002}
    assert list((tmp_path / "t").iterdir()) == []


async def test_desktop_without_vnc_runs_only_xvfb(tmp_path, monkeypatch, killpg_calls):
    root_in_container(tmp_path, monkeypatch)
    started = fake_programs(monkeypatch)
    monkeypatch.setattr(
        desktop_module.shutil, "which", lambda name: name if name == "Xvfb" else None
    )
    for name in ("loopback_port", "asyncio.open_connection"):
        monkeypatch.setattr(f"src.auth.desktop.{name}", MagicMock(side_effect=AssertionError(name)))
    async with ContainerDesktop(vnc=False, screen="640x360x16") as desktop:
        assert desktop.environment["DISPLAY"] == ":7" and desktop.root.is_dir()
        assert desktop.processes == [started[0].process]
    (xvfb,) = started
    screen = xvfb.args.index("-screen")
    assert xvfb.program == "Xvfb" and xvfb.args[screen : screen + 3] == (
        "-screen",
        "0",
        "640x360x16",
    )
    assert xvfb.options["user"] == 10001 and xvfb.options["start_new_session"]
    assert {pid for pid, _ in killpg_calls} == {4000}
    assert list((tmp_path / "t").iterdir()) == []


async def test_an_xvfb_that_closes_its_display_pipe_is_not_waited_for(tmp_path, monkeypatch):
    root_in_container(tmp_path, monkeypatch)
    started = fake_programs(monkeypatch, display=b"")
    with pytest.raises(SessionError, match="BROWSER_START"):
        await asyncio.wait_for(ContainerDesktop(vnc=False).__aenter__(), 2)
    assert started[0].process.returncode == 0  # stopped


async def test_desktop_stops_its_processes_at_the_same_time(tmp_path, monkeypatch):
    stopping, all_stopping = [], asyncio.Event()

    async def stop(process):
        stopping.append(process.pid)
        if len(stopping) == 3:
            all_stopping.set()
        await all_stopping.wait()  # one after the other would hang here
        if process.pid == 12:
            raise SessionError("BROWSER_STOP")

    monkeypatch.setattr(desktop_module, "stop_process", stop)
    desktop = ContainerDesktop(vnc=False)
    desktop.root = tmp_path / "root"
    desktop.root.mkdir()
    desktop.processes = [SimpleNamespace(pid=pid) for pid in (11, 12, 13)]
    with pytest.raises(SessionError, match="BROWSER_STOP"):
        await asyncio.wait_for(desktop.close(), 1)
    assert stopping == [13, 12, 11] and desktop.processes == []
    assert not (tmp_path / "root").exists()


async def test_desktop_close_still_refuses_an_unsafe_pid(killpg_calls):
    desktop = ContainerDesktop(vnc=False)

    async def wait():
        desktop_process.returncode = 0

    desktop_process = SimpleNamespace(pid=4242, returncode=None, wait=wait)
    desktop.processes = [desktop_process, SimpleNamespace(pid=1, returncode=None)]
    with pytest.raises(SessionError, match="BROWSER_STOP"):
        await desktop.close()
    assert {pid for pid, _ in killpg_calls} == {4242}


def test_prepare_profile_creates_and_owns_without_following_links(tmp_path, monkeypatch):
    iso = isolation_for_test(monkeypatch)
    config_paths(tmp_path, monkeypatch)
    owned = record_ownership(monkeypatch)
    profile = tmp_path / "browser" / "profile"
    prepare_profile(iso, profile)
    for path in (profile.parent, profile):
        ino = path.stat().st_ino
        assert (ino, 10001, 10001) in owned and (ino, 0o700) in owned
    assert (tmp_path / "data_dir").stat().st_mode & 0o777 == 0o700
    (profile / "Default").mkdir()
    prepare_profile(iso, profile)  # an existing profile is reused
    assert list(profile.iterdir()) == [profile / "Default"]


@pytest.mark.parametrize("link", ["profile", "browser"])
def test_prepare_profile_refuses_symlinks(tmp_path, monkeypatch, link):
    iso = isolation_for_test(monkeypatch)
    config_paths(tmp_path, monkeypatch)
    owned = record_ownership(monkeypatch)
    target = tmp_path / "target"
    target.mkdir()
    profile = tmp_path / "browser" / "profile"
    if link == "profile":
        profile.parent.mkdir()
        profile.symlink_to(target)
    else:
        profile.parent.symlink_to(target)
    before = target.stat()
    with pytest.raises(SessionError, match="BROWSER_ISOLATION"):
        prepare_profile(iso, profile)
    assert not any(entry[0] == before.st_ino for entry in owned)
    after = target.stat()
    assert (after.st_uid, after.st_mode) == (before.st_uid, before.st_mode)


SINGLETONS = ("SingletonLock", "SingletonSocket", "SingletonCookie")


@pytest.mark.parametrize(
    ("lock", "kept"),
    [
        ("{host}-{pid}", True),  # a live process on this host may still use the profile
        ("old-container-{pid}", False),  # Chromium itself refuses the profile on this one
        ("{host}x-{pid}", False),
        ("{host}-4194305", False),  # above the kernel's pid limit, so never alive
        ("{host}-", False),
        ("{host}-self", False),  # /proc/self exists
        ("{host}-../1", False),
        ("nonsense", False),
        (None, False),
    ],
)
def test_prepare_profile_clears_only_a_stale_chromium_lock(tmp_path, monkeypatch, lock, kept):
    iso = isolation_for_test(monkeypatch)
    config_paths(tmp_path, monkeypatch)
    record_ownership(monkeypatch)
    profile = tmp_path / "browser" / "profile"
    (profile / "Default").mkdir(parents=True)
    target = tmp_path / "target"
    target.write_text("not ours")
    if lock:
        owner = lock.format(host=socket.gethostname(), pid=os.getpid())
        (profile / "SingletonLock").symlink_to(owner)
    (profile / "SingletonSocket").symlink_to(target)
    (profile / "SingletonCookie").symlink_to("1234567890")
    prepare_profile(iso, profile)
    left = {path.name for path in profile.iterdir()}
    assert left == {"Default", *(SINGLETONS if kept else ())}
    assert target.read_text() == "not ours"  # the links go, never what they point to


def test_prepare_profile_replaces_a_plain_file_lock_and_refuses_a_directory(tmp_path, monkeypatch):
    iso = isolation_for_test(monkeypatch)
    config_paths(tmp_path, monkeypatch)
    record_ownership(monkeypatch)
    profile = tmp_path / "browser" / "profile"
    profile.mkdir(parents=True)
    (profile / "SingletonLock").write_text("x")
    prepare_profile(iso, profile)
    assert list(profile.iterdir()) == []
    (profile / "SingletonLock").mkdir()
    with pytest.raises(SessionError, match="BROWSER_ISOLATION"):
        prepare_profile(iso, profile)


async def test_login_flow_passes_only_kick_cookies_in_the_stored_form():
    chromium_only = {"size": 14, "session": False, "priority": "Medium", "sourceScheme": "Secure"}
    kept = {
        "name": "session_token",
        "value": "1%7Ct",
        "domain": ".kick.com",
        "path": "/",
        "expires": FAR_FUTURE,
        "secure": True,
        "httpOnly": True,
        "sameSite": "Lax",
    }
    got = []
    flow = LoginFlow(
        lambda cookies: record(got, cookies),
        desktop_factory=FakeDesktop,
        browser_factory=fake_browser(
            [{"name": "id", "value": "x", "domain": ".google.com"}, {**kept, **chromium_only}]
        ),
    )
    flow.request_login()
    await settle(flow, "sign_in")
    await flow.finish()
    await settle(flow, "idle")
    assert got == [[kept]]


@pytest.mark.parametrize(
    "cookies",
    [
        [],
        [{"name": "session_token", "value": "t", "domain": ".kick.com"}],  # no Kick token
        [{"name": "session_token", "value": "1%7Ct%0D%0AX: y", "domain": ".kick.com"}],
        [{"name": "session_token", "value": "1%7Ct", "domain": ".evilkick.com"}],
    ],
)
async def test_login_flow_without_a_valid_token_errors(cookies):
    got = []
    flow = LoginFlow(
        lambda cookies: record(got, cookies),
        desktop_factory=FakeDesktop,
        browser_factory=fake_browser(cookies),
    )
    flow.request_login()
    await settle(flow, "sign_in")
    await flow.finish()
    await settle(flow, "error")
    assert flow.status()["error"] == "LOGIN_MISSING" and got == []


async def test_login_closes_the_desktop_before_it_starts_the_capture_browser():
    seen = []
    factory = fake_browser(TOKEN)

    def create(environment, *args, capture=False, **kwargs):
        seen.append((capture, environment, FakeDesktop.instances[-1].closed, flow.desktop))
        return factory(environment, *args, capture=capture, **kwargs)

    flow = LoginFlow(noop_cookies, desktop_factory=FakeDesktop, browser_factory=create)
    flow.request_login()
    await settle(flow, "sign_in")
    assert flow.desktop is FakeDesktop.instances[-1]
    await flow.finish()
    await settle(flow, "idle")
    visible, capture = seen
    assert visible[0] is False and visible[1] == {"DISPLAY": ":private"} and not visible[2]
    # headless needs no display, and Xvfb, x11vnc and a second Chromium never run together
    assert capture[0] is True and "DISPLAY" not in capture[1]
    assert capture[2] is True and capture[3] is None


async def test_login_waits_until_it_may_start():
    allowed = False
    factory = fake_browser(TOKEN)
    flow = LoginFlow(
        noop_cookies,
        desktop_factory=FakeDesktop,
        browser_factory=factory,
        can_start=lambda: allowed,
    )
    desktops = len(FakeDesktop.instances)
    flow.request_login()
    await asyncio.sleep(0)
    assert flow.status() == {"state": "idle", "error": None, "attempt": 0}
    assert len(FakeDesktop.instances) == desktops and factory.browsers == []
    allowed = True
    flow.request_login()
    await settle(flow, "sign_in")
    await flow.stop()


async def test_a_held_back_login_can_start_through_retry():
    flow = LoginFlow(noop_cookies, desktop_factory=FakeDesktop, browser_factory=fake_browser(TOKEN))
    flow.can_start = lambda: False  # wired after construction, as src/__main__.py will need
    flow.request_login()
    assert (await flow.retry())["state"] == "idle"
    flow.can_start = lambda: True
    assert (await flow.retry())["state"] == "starting"
    await flow.stop()


async def test_login_states_verify_and_clean_up_before_idle(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()
    got = []

    async def on_cookies(cookies):
        got.append(cookies)
        entered.set()
        await release.wait()

    factory = fake_browser(TOKEN)
    states = []
    flow = LoginFlow(
        on_cookies,
        on_change=lambda: states.append(flow.state),
        desktop_factory=FakeDesktop,
        browser_factory=factory,
        profile=tmp_path,
    )
    flow.request_login()
    flow.request_login()
    await settle(flow, "sign_in")
    assert len(factory.browsers) == 1 and flow.attempt == 1
    login = factory.browsers[0]
    assert login.url == "https://kick.com/" and not login.capture and login.profile == tmp_path
    await flow.finish()
    await entered.wait()
    capture = factory.browsers[1]
    assert flow.state == "verifying" and login.closed and capture.closed
    assert capture.url == "about:blank" and capture.capture and capture.profile == tmp_path
    release.set()
    await settle(flow, "idle")
    assert states == ["starting", "sign_in", "verifying", "idle"]
    assert got == [TOKEN] and FakeDesktop.instances[-1].closed
    assert flow.desktop is None and flow.browser is None


async def test_capture_failure_is_redacted_and_retry_uses_new_attempt():
    factory = fake_browser(TOKEN)
    flow = LoginFlow(noop_cookies, desktop_factory=FakeDesktop, browser_factory=factory)
    flow.request_login()
    await settle(flow, "sign_in")
    factory.browsers[0].exit_code = 1
    await flow.finish()
    await settle(flow, "error")
    assert flow.status() == {"state": "error", "error": "BROWSER_START", "attempt": 1}
    assert factory.browsers[0].closed and FakeDesktop.instances[-1].closed
    await flow.retry()
    await settle(flow, "sign_in")
    assert len(factory.browsers) == 2 and flow.attempt == 2
    await flow.stop()
    assert factory.browsers[1].closed and flow.state == "idle"


async def test_login_wait_timeout_maps_to_code():
    factory = fake_browser(TOKEN)

    def create(*args, **kwargs):
        browser = factory(*args, **kwargs)
        browser.process = SimpleNamespace(wait=AsyncMock(side_effect=TimeoutError))
        return browser

    flow = LoginFlow(noop_cookies, desktop_factory=FakeDesktop, browser_factory=create)
    flow.request_login()
    await settle(flow, "error")
    assert flow.error == "LOGIN_TIMEOUT"


async def test_startup_failure_does_not_expose_exception_text():
    def broken():
        raise OSError("private credential")

    flow = LoginFlow(noop_cookies, desktop_factory=broken, browser_factory=fake_browser(TOKEN))
    flow.request_login()
    await settle(flow, "error")
    assert flow.error == "BROWSER_FAILED"
    assert "private" not in str(flow.status())


async def test_finish_outside_sign_in_is_rejected():
    flow = LoginFlow(noop_cookies, desktop_factory=FakeDesktop, browser_factory=fake_browser(TOKEN))
    with pytest.raises(SessionError, match="BROWSER_STATE"):
        await flow.finish()
    with pytest.raises(SessionError, match="BROWSER_STATE"):
        await flow.retry()


async def test_cancel_resets_a_failed_attempt_before_new_login():
    factory = fake_browser(TOKEN)
    flow = LoginFlow(noop_cookies, desktop_factory=FakeDesktop, browser_factory=factory)
    flow.change("error", "BROWSER_FAILED")
    await flow.cancel()
    assert flow.state == "idle"
    flow.request_login()
    await settle(flow, "sign_in")
    assert flow.error is None
    await flow.cancel()
    assert flow.state == "idle" and factory.browsers[0].closed
    await flow.stop()
    flow.request_login()
    assert flow.state == "idle" and len(factory.browsers) == 1


async def test_window_finish_requests_normal_close_only_for_owned_pid(tmp_path):
    browser = ProfileChromium({"DISPLAY": ":owned"}, tmp_path, "https://kick.com/")
    browser.process = SimpleNamespace(pid=123)
    browser.window_command = AsyncMock(side_effect=[b"44\n", b"123\n", b""])
    await browser.finish()
    assert browser.window_command.await_args_list[-1].args == ("windowquit", "44")
    browser.window_command = AsyncMock(side_effect=[b"44\n", b"999\n"])
    with pytest.raises(SessionError, match="BROWSER_CLOSE"):
        await browser.finish()
    assert browser.window_command.await_count == 2


async def test_a_hung_xdotool_is_a_browser_close_error_and_is_stopped(
    tmp_path, monkeypatch, killpg_calls
):
    process = SimpleNamespace(pid=4242, returncode=None)

    async def communicate():
        raise TimeoutError  # what wait_for raises when xdotool never answers

    async def wait():
        process.returncode = -15

    process.communicate, process.wait = communicate, wait

    async def spawn(*args, **kwargs):
        return process

    monkeypatch.setattr(desktop_module.asyncio, "create_subprocess_exec", spawn)
    browser = ProfileChromium({"DISPLAY": ":owned"}, tmp_path, "https://kick.com/")
    with pytest.raises(SessionError, match="BROWSER_CLOSE"):
        await browser.window_command("search")
    assert process.returncode == -15 and killpg_calls[0][0] == 4242


@pytest.mark.parametrize(
    "data",
    [None, [], {}, {"processInfo": None}, {"processInfo": [{"type": "browser", "id": 999}]}],
)
def test_capture_cannot_attach_a_foreign_or_malformed_browser(tmp_path, data):
    browser = ProfileChromium({}, tmp_path, "about:blank", capture=True)
    browser.process = SimpleNamespace(pid=123)
    with pytest.raises(SessionError, match="BROWSER_OWNER"):
        browser.require_owner(data)
    browser.require_owner(
        {"processInfo": [{"type": "renderer", "id": 999}, {"type": "browser", "id": 123}]}
    )


def chromium_answers(owners):
    """CDP replies of a Chromium whose owner check names the next pid of `owners` (the last one
    stays); `Storage.setCookies` with a cookie called "crash" drops the connection."""

    async def reply(ws, data):
        if data["method"] == "Storage.setCookies" and data["params"]["cookies"][0] == "crash":
            await ws.close()
            return
        result = {}
        if data["method"] == OWNER_CHECK:
            pid = owners.pop(0) if len(owners) > 1 else owners[0]
            result = {"processInfo": [{"type": "browser", "id": pid}]}
        elif data["method"] == "Storage.getCookies":
            result = {"cookies": [*TOKEN, "not a cookie"]}
        await ws.send_json({"id": data["id"], "result": result})

    return reply


def capture_browser(tmp_path, monkeypatch, server):
    """ProfileChromium whose process (pid 4000) is a fake and whose CDP port is `server`."""
    root_in_container(tmp_path, monkeypatch)
    started = fake_programs(monkeypatch)
    port = int(server.address.rsplit(":", 1)[1])
    monkeypatch.setattr(desktop_module, "loopback_port", lambda: port)
    browser = ProfileChromium({}, tmp_path / "browser" / "profile", "about:blank", capture=True)
    return browser, started


async def test_a_capture_run_uses_one_connection_that_proved_its_owner(
    tmp_path, monkeypatch, killpg_calls
):
    async with cdp_server(chromium_answers([4000])) as server:
        browser, _ = capture_browser(tmp_path, monkeypatch, server)
        async with browser:
            assert await browser.cookies() == TOKEN
            await browser.set_cookies([{"name": "a"}])
            await browser.open("https://kick.com/")
            assert await browser.cookies() == TOKEN
        await asyncio.sleep(0.05)
        assert server.sockets[0].closed
    assert server.versions == len(server.sockets) == 1
    assert methods(server) == [
        OWNER_CHECK,
        "Browser.getVersion",
        "Storage.getCookies",
        "Storage.setCookies",  # never clearCookies: cf_* stay
        "Target.createTarget",
        "Storage.getCookies",
    ]
    assert server.commands[3][1] == {"cookies": [{"name": "a"}]}
    assert server.commands[4][1] == {"url": "https://kick.com/"}
    assert {pid for pid, _ in killpg_calls} == {4000}


async def test_a_foreign_browser_on_the_port_is_refused_at_once(
    tmp_path, monkeypatch, killpg_calls
):
    async with cdp_server(chromium_answers([999])) as server:
        browser, started = capture_browser(tmp_path, monkeypatch, server)
        with pytest.raises(SessionError, match="BROWSER_OWNER"):
            await browser.__aenter__()
    assert methods(server) == [OWNER_CHECK]
    assert started[0].process.returncode == 0 and {pid for pid, _ in killpg_calls} == {4000}
    assert list((tmp_path / "t").iterdir()) == []


async def test_a_browser_that_takes_over_the_port_gets_no_command(tmp_path, monkeypatch):
    async with cdp_server(chromium_answers([4000, 999])) as server:
        browser, _ = capture_browser(tmp_path, monkeypatch, server)
        async with browser:
            with pytest.raises(SessionError, match="BROWSER_PROTOCOL"):
                await browser.set_cookies(["crash"])
            for call in (browser.cookies, lambda: browser.set_cookies(TOKEN)):
                with pytest.raises(SessionError, match="BROWSER_OWNER"):
                    await call()
            with pytest.raises(SessionError, match="BROWSER_OWNER"):
                await browser.open("https://kick.com/")
    assert methods(server)[2:] == ["Storage.setCookies", *[OWNER_CHECK] * 3]


async def test_every_run_gets_its_own_temporary_directory(tmp_path, monkeypatch):
    root_in_container(tmp_path, monkeypatch)
    started = fake_programs(monkeypatch)
    profile = tmp_path / "browser" / "profile"
    for _ in range(2):
        async with ProfileChromium({"TMPDIR": "/elsewhere"}, profile, "https://kick.com/"):
            environment = started[-1].options["env"]
            (directory,) = (tmp_path / "t").iterdir()
            assert {environment[name] for name in ("TMPDIR", "TMP", "TEMP")} == {str(directory)}
            assert directory.stat().st_mode & 0o777 == 0o700
            (directory / "shared-memory").write_text("x")
            (profile / "Default").mkdir(exist_ok=True)
            (profile / "Default" / "Cookies").write_text("kept")
        assert list((tmp_path / "t").iterdir()) == []
    assert (profile / "Default" / "Cookies").read_text() == "kept"
    assert [path.name for path in profile.iterdir()] == ["Default"]


async def test_a_failed_launch_leaves_no_temporary_directory(tmp_path, monkeypatch):
    root_in_container(tmp_path, monkeypatch)
    spawn = AsyncMock(side_effect=OSError("no memory"))
    monkeypatch.setattr(desktop_module.asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(OSError):
        await ProfileChromium({}, tmp_path / "browser" / "profile", "x").__aenter__()
    spawn.assert_awaited_once()
    assert list((tmp_path / "t").iterdir()) == []


@pytest.mark.parametrize("capture", [False, True])
async def test_launch_arguments(tmp_path, monkeypatch, capture):
    seen = []

    async def spawn(*args, **kwargs):
        seen.append((args, kwargs))
        return SimpleNamespace(pid=123, returncode=None)

    monkeypatch.setattr(desktop_module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(ProfileChromium, "check_ready", AsyncMock())
    monkeypatch.setattr(desktop_module, "_user_agents", {"chromium": None})  # no real --version
    browser = ProfileChromium(
        {"PATH": "/bin"}, tmp_path, "https://kick.com/", capture=capture, extra_args=("--x",)
    )
    browser.executable = "chromium"
    await browser.launch()
    (args, kwargs) = seen[0]
    assert args[-1] == "https://kick.com/" and "--x" in args and "--disable-gpu" in args
    assert f"--user-data-dir={tmp_path}" in args and kwargs["start_new_session"]
    assert ("--headless=new" in args) is capture
    if capture:
        assert "--remote-debugging-address=127.0.0.1" in args
        assert browser.address.startswith("http://127.0.0.1:")
        assert f"--remote-debugging-port={browser.address.rsplit(':', 1)[1]}" in args
    else:
        assert not any(arg.startswith("--remote-debugging") for arg in args)


async def launched_args(tmp_path, monkeypatch, capture, extra_args):
    seen = []

    async def spawn(*args, **kwargs):
        seen.append(args)
        return SimpleNamespace(pid=123, returncode=None)

    monkeypatch.setattr(desktop_module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(ProfileChromium, "check_ready", AsyncMock())
    monkeypatch.setattr(desktop_module, "_user_agents", {"chromium": None})  # no real --version
    browser = ProfileChromium(
        {"PATH": "/bin"}, tmp_path, "https://kick.com/", capture=capture, extra_args=extra_args
    )
    browser.executable = "chromium"
    await browser.launch()
    return list(seen[0])


@pytest.mark.parametrize("capture", [False, True])
async def test_launch_adds_privacy_args(tmp_path, monkeypatch, capture):
    args = await launched_args(tmp_path, monkeypatch, capture, ("--x",))
    assert PRIVACY_ARGS
    for flag in PRIVACY_ARGS:
        assert args.count(flag) == 1 and args.index(flag) < args.index("https://kick.com/")
    # A caller's own flags come after ours so they can win.
    assert args.index("--x") > max(args.index(flag) for flag in PRIVACY_ARGS)


@pytest.mark.parametrize("kind", ["sign-in", "capture", "watch"])
async def test_no_launch_repeats_a_switch(tmp_path, monkeypatch, kind):
    from src.kick.browser_watch import ARGS

    extra_args = ARGS if kind == "watch" else ()
    args = await launched_args(tmp_path, monkeypatch, kind == "capture", extra_args)
    # Chromium honours only the last of a repeated switch, --disable-features above all.
    switches = [arg.split("=")[0] for arg in args[1:-1]]
    assert "--disable-features" in switches and len(switches) == len(set(switches))
    size = "400,300" if kind == "watch" else "1200,760"
    assert f"--window-size={size}" in args


@pytest.mark.parametrize("capture", [False, True])
async def test_only_the_capture_browser_is_slim_by_itself(tmp_path, monkeypatch, capture):
    args = await launched_args(tmp_path, monkeypatch, capture, ())
    for flag in ("--mute-audio", "--disable-extensions", "--disk-cache-size=33554432"):
        assert (flag in args) is capture


@pytest.mark.parametrize("kind", ["desktop", "browser"])
async def test_repeated_cancellation_drains_processes(tmp_path, monkeypatch, kind):
    directory = tmp_path / "private"
    directory.mkdir()
    (directory / "cookie").write_text("private credential")
    process = SimpleNamespace(pid=123)
    if kind == "desktop":
        resource = ContainerDesktop()
        resource.root, resource.processes = directory, [process]
    else:
        resource = ProfileChromium({}, directory, "https://kick.com/")
        resource.process = process
    entered, release = asyncio.Event(), asyncio.Event()

    async def stop(process):
        entered.set()
        await release.wait()

    monkeypatch.setattr(desktop_module, "stop_process", stop)
    closing = asyncio.create_task(resource.close())
    await entered.wait()
    closing.cancel()
    await asyncio.sleep(0)
    closing.cancel()
    await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await closing
    # The display root is temporary; the browser profile persists across logins.
    assert directory.exists() is (kind == "browser")
    await resource.close()


async def test_renew_cookies_runs_headless_on_the_profile(tmp_path, monkeypatch):
    isolation_for_test(monkeypatch)
    calls = []
    factory = seeded_factory(TOKEN, calls)
    sleeps = []
    monkeypatch.setattr(desktop_module.asyncio, "sleep", AsyncMock(side_effect=sleeps.append))
    assert await renew_cookies(tmp_path, browser_factory=factory, settle=3) == TOKEN
    (browser,) = factory.browsers
    assert browser.capture and browser.url == "about:blank" and browser.profile == tmp_path
    assert calls == [("open", "https://kick.com/")]
    assert browser.closed and sleeps == [3]


@pytest.mark.parametrize("value", [None, "t", "1%7Ct%0Ax", "1%7C"])
async def test_renew_cookies_without_a_valid_token_errors(tmp_path, monkeypatch, value):
    isolation_for_test(monkeypatch)
    cookies = [{**TOKEN[0], "value": value}] if value else []
    with pytest.raises(SessionError, match="LOGIN_MISSING"):
        await renew_cookies(tmp_path, browser_factory=seeded_factory(cookies, []), settle=0)


async def test_renew_cookies_returns_only_kick_cookies_in_the_stored_form(tmp_path, monkeypatch):
    isolation_for_test(monkeypatch)
    page = [
        {**TOKEN[0], "expires": FAR_FUTURE, "size": 14, "priority": "Medium"},
        {"name": "id", "value": "x", "domain": ".google.com"},
        {"name": "consent", "value": "1", "domain": "kick.com", "session": True},
    ]
    stored = [
        {**TOKEN[0], "expires": FAR_FUTURE},
        {"name": "consent", "value": "1", "domain": "kick.com"},
    ]
    got = await renew_cookies(tmp_path, browser_factory=seeded_factory(page, []), settle=0)
    # both sides in the same form, or the caller would see a change the page never made
    assert got == stored and got.before == stored


async def test_an_expired_seed_token_keeps_its_stored_date_unless_kick_sets_one(
    tmp_path, monkeypatch
):
    isolation_for_test(monkeypatch)
    past = time.time() - 3600
    seed = [{"name": "session_token", "value": "1|t", "domain": ".kick.com", "expires": past}]
    for page_expires, expires in ((-1, past), (FAR_FUTURE, FAR_FUTURE)):
        calls = []
        page = [{**TOKEN[0], "expires": page_expires}]
        factory = seeded_factory(page, calls)
        got = await renew_cookies(tmp_path, seed=seed, browser_factory=factory, settle=0)
        (token,) = calls[0][1]  # no "expires": a past one makes Chromium delete the cookie
        assert token["value"] == "1%7Ct" and "expires" not in token
        assert got[0]["expires"] == got.before[0]["expires"] == expires


async def test_renew_cookies_refuses_world_readable_data_before_browser_starts(
    tmp_path, monkeypatch
):
    isolation_for_test(monkeypatch)
    config_paths(tmp_path, monkeypatch)
    record_ownership(monkeypatch)
    (tmp_path / "data_dir").mkdir(mode=0o755)
    os.chmod(tmp_path / "data_dir", 0o755)
    monkeypatch.setattr(Path, "chmod", lambda self, mode: None)
    monkeypatch.setattr(desktop_module.shutil, "which", lambda name: "/usr/bin/" + name)
    spawn = AsyncMock()
    monkeypatch.setattr(desktop_module.asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(SessionError, match="BROWSER_ISOLATION"):
        await renew_cookies(tmp_path / "browser" / "profile", settle=0)
    spawn.assert_not_awaited()
    assert not (tmp_path / "browser").exists()


async def test_check_ready_timeout_is_browser_start(tmp_path, monkeypatch):
    browser = ProfileChromium({}, tmp_path, "about:blank", capture=True)
    browser.process = SimpleNamespace(pid=123, returncode=None)
    browser.cdp.command = AsyncMock(side_effect=SessionError("BROWSER_START"))
    real_timeout, limits = asyncio.timeout, []

    def timeout(delay):
        limits.append(delay)
        return real_timeout(0.05)

    monkeypatch.setattr(desktop_module.asyncio, "timeout", timeout)
    with pytest.raises(SessionError, match="BROWSER_START"):
        await browser.check_ready()
    assert limits == [20] and browser.cdp.command.await_args.kwargs == {"timeout": 2}


async def test_sign_in_wait_is_limited_to_900_seconds(monkeypatch):
    limits = []

    async def wait_for(awaitable, timeout):
        limits.append(timeout)
        return await awaitable

    monkeypatch.setattr(desktop_module.asyncio, "wait_for", wait_for)
    flow = LoginFlow(noop_cookies, desktop_factory=FakeDesktop, browser_factory=fake_browser(TOKEN))
    flow.request_login()
    await settle(flow, "sign_in")
    await flow.finish()
    await settle(flow, "idle")
    assert limits == [900]


@pytest.mark.parametrize("pid", [MagicMock().pid, 1, 0, -5, None])
async def test_stop_process_refuses_unsafe_pid(pid, killpg_calls):
    with pytest.raises(SessionError, match="BROWSER_STOP"):
        await stop_process(SimpleNamespace(pid=pid, returncode=None))
    assert killpg_calls == []


class SeedBrowser(FakeBrowser):
    def __init__(self, cookies, *args, calls, **kwargs):
        super().__init__(cookies, *args, **kwargs)
        self.set_cookies = AsyncMock(side_effect=lambda c: calls.append(("set", c)))
        self.open = AsyncMock(side_effect=lambda url: calls.append(("open", url)))


def seeded_factory(cookies, calls):
    def create(*args, **kwargs):
        browser = SeedBrowser(cookies, *args, calls=calls, **kwargs)
        create.browsers.append(browser)
        return browser

    create.browsers = []
    return create


async def test_renew_with_seed_sets_cookies_before_opening_kick(tmp_path, monkeypatch):
    isolation_for_test(monkeypatch)
    monkeypatch.setattr(desktop_module.asyncio, "sleep", AsyncMock())
    calls = []
    factory = seeded_factory(DATED, calls)
    seed = [
        {
            "name": "session_token",
            "value": "12|ab c",
            "domain": ".kick.com",
            "path": "/x",
            "expires": FAR_FUTURE,
            "secure": True,
            "httpOnly": True,
            "sameSite": "Lax",
            "junk": 1,
        },
        {"name": "n", "value": "v", "domain": "www.kick.com", "secure": "yes", "expires": "x"},
        {"name": "evil", "value": "v", "domain": "evilkick.com"},
        {"name": "evil2", "value": "v", "domain": "kick.com.example.com"},
        {"name": "bad", "value": 3, "domain": "kick.com"},
        "not a dict",
    ]
    await renew_cookies(tmp_path, seed=seed, browser_factory=factory, settle=0)
    (browser,) = factory.browsers
    assert browser.url == "about:blank" and browser.capture
    # the profile's own token (1|t) is removed first, then the seed's token and the rest
    # each in a call of their own
    assert [kind for kind, _ in calls] == ["set", "set", "set", "open"]
    assert [(c["name"], c["value"]) for c in calls[0][1]] == [("session_token", "")]
    assert calls[3][1] == "https://kick.com/"
    (first,), (second,) = calls[1][1], calls[2][1]
    assert first == {
        "name": "session_token",
        "value": "12%7Cab%20c",
        "domain": ".kick.com",
        "path": "/x",
        "expires": FAR_FUTURE,
        "secure": True,
        "httpOnly": True,
        "sameSite": "Lax",
    }
    assert second == {"name": "n", "value": "v", "domain": "www.kick.com", "path": "/"}


async def test_renew_with_seed_keeps_an_encoded_token_encoded(tmp_path, monkeypatch):
    isolation_for_test(monkeypatch)
    calls = []
    seed = [{"name": "session_token", "value": "12%7Cab", "domain": "kick.com"}]
    await renew_cookies(tmp_path, seed=seed, browser_factory=seeded_factory(DATED, calls), settle=0)
    assert calls[-2][1][0]["value"] == "12%7Cab"


async def test_seed_without_a_session_token_leaves_the_profile_alone(tmp_path, monkeypatch):
    isolation_for_test(monkeypatch)
    calls = []
    seed = [
        {"name": "other", "value": "v", "domain": ".kick.com"},
        {"name": "session_token", "value": "1|x", "domain": "evil.com"},
    ]
    await renew_cookies(tmp_path, seed=seed, browser_factory=seeded_factory(TOKEN, calls), settle=0)
    assert calls == [("open", "https://kick.com/")]  # nothing to put back: no clear, no set


def seeded_names(seed):
    from src.auth.desktop import seed_cookies

    return [c["name"] for c in seed_cookies(seed)]


@pytest.mark.parametrize("token_expires", [None, -1, 1.0, "past", FAR_FUTURE])
def test_seed_never_sends_a_past_expiry(token_expires):
    from src.auth.desktop import seed_cookies

    past = time.time() - 1
    seed = [
        {
            "name": "session_token",
            "value": "1|t",
            "domain": ".kick.com",
            "expires": past if token_expires == "past" else token_expires,
        },
        {"name": "old", "value": "v", "domain": ".kick.com", "expires": past},
        {"name": "epoch", "value": "v", "domain": ".kick.com", "expires": 1},
        {"name": "fresh", "value": "v", "domain": ".kick.com", "expires": FAR_FUTURE},
        {"name": "session", "value": "v", "domain": ".kick.com", "expires": -1},
    ]
    got = {cookie["name"]: cookie.get("expires") for cookie in seed_cookies(seed)}
    # Chromium deletes a cookie whose expiry is past; only the token is worth another try.
    expected = FAR_FUTURE if token_expires == FAR_FUTURE else None
    assert got == {"session_token": expected, "fresh": FAR_FUTURE, "session": None}


def test_seed_leaves_out_cloudflare_cookies():
    seed = [
        {"name": n, "value": "v", "domain": ".kick.com", "secure": True}
        for n in ("cf_clearance", "__cf_bm", "cf_chl_rc_m", "__cfruid", "_cfuvid", "kick_cf", "x")
    ]
    assert seeded_names(seed) == ["kick_cf", "x"]


def test_seed_never_sends_a_prefixed_cookie_without_secure():
    # Chromium refuses a __Secure- cookie without secure, and that fails the whole batch.
    seed = [
        {"name": "__Secure-a", "value": "v", "domain": ".kick.com"},
        {"name": "__Secure-b", "value": "v", "domain": ".kick.com", "secure": False},
        {"name": "__Host-c", "value": "v", "domain": "kick.com", "secure": "true"},
        {"name": "__Secure-ok", "value": "v", "domain": ".kick.com", "secure": True},
        {"name": "__Host-ok", "value": "v", "domain": "kick.com", "secure": True},
        {"name": "__secure-lower", "value": "v", "domain": ".kick.com"},  # case-insensitive
    ]
    assert seeded_names(seed) == ["__Secure-ok", "__Host-ok"]


def test_seed_follows_chromium_prefix_and_value_rules():
    def cookie(name, value="v", domain=".kick.com", **extra):
        return {"name": name, "value": value, "domain": domain, **extra}

    seed = [
        cookie("__SECURE-up", secure=True),
        cookie("__sEcUrE-mixed"),
        cookie("__Host-dot", secure=True),  # __Host- needs a host-only domain
        cookie("__host-path", domain="kick.com", path="/x", secure=True),
        cookie("__HOST-ok", domain="kick.com", secure=True),
        cookie("__host-nosecure", domain="kick.com"),
        cookie("semi", "a;b"),
        cookie("cr", "a\rb"),
        cookie("lf", "a\nb"),
        cookie("nul", "a\x00b"),
        cookie("ok", "a b,c=d"),
    ]
    assert seeded_names(seed) == ["__SECURE-up", "__HOST-ok", "ok"]


PROFILE = [
    {"name": "cf_clearance", "value": "own", "domain": ".kick.com", "path": "/", "secure": True},
    {
        "name": "session_token",
        "value": "5%7Cold",
        "domain": "kick.com",
        "path": "/",
        "secure": True,
        "httpOnly": True,
    },
    {"name": "session_token", "value": "5%7Cold", "domain": "www.kick.com", "path": "/p"},
    {"name": "session_token", "value": "1%7Cx", "domain": "evil.com", "path": "/"},
]


def seed_with(token):
    from src.auth.desktop import seed_cookies

    return seed_cookies(
        [
            {"name": "session_token", "value": token, "domain": ".kick.com", "secure": True},
            {"name": "kick_consent", "value": "1", "domain": "kick.com"},
        ]
    )


@pytest.mark.parametrize("seed", ["3|seed", "5|seed", "9|seed", "seed"])
def test_seed_plan_deletes_every_other_profile_token_whatever_its_id(seed):
    from src.auth.desktop import seed_plan

    stale = seed_plan(PROFILE, seed_with(seed))
    assert [(c["name"], c["value"], c["domain"], c["path"], c["secure"]) for c in stale] == [
        ("session_token", "", "kick.com", "/", True),
        ("session_token", "", "www.kick.com", "/p", False),
    ]
    assert all(0 < c["expires"] < time.time() for c in stale)


def test_seed_plan_deletes_host_only_and_domain_tokens_and_keeps_the_rest():
    from src.auth.desktop import seed_plan

    profile = [
        PROFILE[0],  # cf_clearance
        {**PROFILE[1], "value": "3%7Cold"},  # host-only
        {**PROFILE[1], "value": "9%7Cnew", "domain": ".kick.com"},
        {**PROFILE[1], "value": "5%7Cseed", "domain": "www.kick.com"},  # the seed's own token
    ]
    stale = seed_plan(profile, seed_with("5|seed"))
    assert [(c["domain"], c["value"], c["expires"]) for c in stale] == [
        ("kick.com", "", 1),
        (".kick.com", "", 1),
    ]


@pytest.mark.parametrize(
    "profile",
    [
        [],
        PROFILE[:1],
        PROFILE[3:],  # another site's session_token is none of ours
        [{**PROFILE[1], "value": "7%7Cseed"}],  # the same token, kept URL-encoded
        [{**PROFILE[1], "value": "7|seed"}],
    ],
)
def test_seed_plan_removes_nothing_without_a_conflict(profile):
    from src.auth.desktop import seed_plan

    assert seed_plan(profile, seed_with("7|seed")) == []


@pytest.mark.parametrize(("old", "new"), [("old", "7|seed"), ("9%7Cold", "seed"), ("x|y", "1|z")])
def test_seed_plan_without_comparable_ids_lets_the_seed_win(old, new):
    from src.auth.desktop import seed_plan

    assert len(seed_plan([{**PROFILE[1], "value": old}], seed_with(new))) == 1


async def test_renew_replaces_a_profile_token_with_a_higher_id_and_keeps_other_cookies(
    tmp_path, monkeypatch
):
    isolation_for_test(monkeypatch)
    calls = []
    dated = [{**PROFILE[0]}, *({**c, "expires": FAR_FUTURE} for c in PROFILE[1:])]
    factory = seeded_factory(dated, calls)
    seed = [{"name": "session_token", "value": "2|s", "domain": ".kick.com"}]
    await renew_cookies(tmp_path, seed=seed, browser_factory=factory, settle=0)
    # the profile's two kick.com tokens go, the seed's is set; cf_clearance is never touched
    assert [kind for kind, _ in calls] == ["set", "set", "open"]
    assert [(c["domain"], c["expires"]) for c in calls[0][1]] == [
        ("kick.com", 1),
        ("www.kick.com", 1),
    ]
    assert [(c["name"], c["value"]) for c in calls[1][1]] == [("session_token", "2%7Cs")]
    # before the seed, right before kick.com opens, and after the page
    assert factory.browsers[0].cookies.await_count == 3


def refusing_factory(cookies, calls, refuse):
    """seeded_factory whose set_cookies raises like CDP when `refuse(batch)` is true."""

    def create(*args, **kwargs):
        browser = SeedBrowser(cookies, *args, calls=calls, **kwargs)

        def set_cookies(batch):
            calls.append(("set", batch))
            if refuse(batch):
                raise SessionError("BROWSER_PROTOCOL")

        browser.set_cookies = AsyncMock(side_effect=set_cookies)
        return browser

    return create


SEED_AND_OTHERS = [
    {"name": "session_token", "value": "2|s", "domain": ".kick.com"},
    {"name": "kick_consent", "value": "secretvalue", "domain": ".kick.com"},
    {"name": "xsrf", "value": "v", "domain": ".kick.com"},
]


async def test_renew_sets_the_token_alone_and_survives_a_refused_batch_of_others(
    tmp_path, monkeypatch, caplog
):
    isolation_for_test(monkeypatch)
    calls = []
    factory = refusing_factory(
        DATED, calls, lambda batch: any(c["name"] != "session_token" for c in batch)
    )
    with caplog.at_level("WARNING", logger="src.auth.desktop"):
        got = await renew_cookies(tmp_path, seed=SEED_AND_OTHERS, browser_factory=factory, settle=0)
    assert session_token(got) is not None
    batches = [[c["name"] for c in batch] for kind, batch in calls if kind == "set"]
    assert batches[-2:] == [["session_token"], ["kick_consent", "xsrf"]]
    assert calls[-1] == ("open", "https://kick.com/")
    assert "SessionError" in caplog.text and "secretvalue" not in caplog.text


@pytest.mark.parametrize("refused", [False, True])
async def test_a_token_without_a_date_outlives_the_browser_in_the_profile(
    tmp_path, monkeypatch, refused
):
    # Headless Chromium drops a cookie without expiry when it closes, so
    # the fallback browser would open the profile signed out after a pasted token.
    isolation_for_test(monkeypatch)
    calls = []
    page = [*TOKEN, {"name": "xsrf", "value": "v", "domain": ".kick.com"}]
    factory = refusing_factory(page, calls, lambda batch: refused and "expires" in batch[0])
    got = await renew_cookies(tmp_path, seed=TOKEN, browser_factory=factory, settle=0)
    assert [kind for kind, _ in calls] == ["set", "open", "set"]
    (kept,) = calls[-1][1]
    assert (kept["name"], kept["value"], kept["domain"]) == ("session_token", "1%7Ct", ".kick.com")
    assert time.time() + 86400 < kept["expires"] < time.time() + 400 * 86400  # Chromium's limit
    # the made-up date never becomes "your session expires on", also not through the sign-in window
    assert session_token(got) == "1|t" and "expires" not in got[0]
    read = []
    flow = LoginFlow(
        lambda cookies: record(read, cookies),
        desktop_factory=FakeDesktop,
        browser_factory=fake_browser([kept]),
    )
    flow.request_login()
    await settle(flow, "sign_in")
    await flow.finish()
    await settle(flow, "idle")
    assert [c.get("expires") for c in read[0]] == [None]
    # nor through a renewal whose seed did not replace the dated cookie, which gets a new date
    calls.clear()
    factory = seeded_factory([kept], calls)
    got = await renew_cookies(tmp_path, seed=TOKEN, browser_factory=factory, settle=0)
    assert ["expires" in c for c in (*got, *got.before)] == [False, False]
    assert calls[-1][1][0]["expires"] >= kept["expires"]


async def test_renew_fails_when_the_token_itself_is_refused(tmp_path, monkeypatch):
    isolation_for_test(monkeypatch)
    calls = []
    factory = refusing_factory(
        TOKEN, calls, lambda batch: any(c["name"] == "session_token" and c["value"] for c in batch)
    )
    with pytest.raises(SessionError):
        await renew_cookies(tmp_path, seed=SEED_AND_OTHERS, browser_factory=factory, settle=0)
    assert ("open", "https://kick.com/") not in calls


R4096 = "x" * 4095  # "a" plus this is 4096 bytes, Chromium's limit for name plus value


@pytest.mark.parametrize(
    ("cookie", "refused"),
    [
        ({"name": "a", "value": "v\x01"}, True),
        ({"name": "a", "value": "v\x1f"}, True),
        ({"name": "a", "value": "v\x7f"}, True),
        ({"name": "a", "value": "v\tw"}, True),
        ({"name": "a", "value": "a;b"}, True),
        ({"name": "a=b", "value": "v"}, True),
        ({"name": "a;b", "value": "v"}, True),
        ({"name": "a\x01", "value": "v"}, True),
        ({"name": "a\tb", "value": "v"}, True),
        ({"name": "a", "value": R4096 + "x"}, True),
        ({"name": "a", "value": R4096[:-1] + "é"}, True),  # 4096 characters, 4097 bytes
        ({"name": "n" * 300, "value": "x" * 3900}, True),
        ({"name": "", "value": "v=w"}, True),
        ({"name": "a", "value": "v", "path": "x"}, True),
        ({"name": "__Http-x", "value": "v", "secure": True}, True),
        ({"name": "__http-x", "value": "v", "httpOnly": True}, True),
        ({"name": "__HOST-HTTP-x", "value": "v", "secure": True, "domain": "kick.com"}, True),
        (
            {"name": "__Host-Http-x", "value": "v", "secure": True, "httpOnly": True},
            True,  # .kick.com: not host-only
        ),
        ({"name": "a", "value": "v w"}, False),
        ({"name": "a", "value": 'v"w,x=y'}, False),
        ({"name": "a b", "value": "v"}, False),
        ({"name": "a", "value": R4096}, False),
        ({"name": "a", "value": R4096[:-2] + "é"}, False),  # 4095 characters, 4096 bytes
        ({"name": "é", "value": "é"}, False),
        ({"name": "", "value": "v"}, False),
        ({"name": "a", "value": "v", "path": ""}, False),
        ({"name": "a", "value": "v", "path": "/x"}, False),
        ({"name": "__http-x", "value": "v", "secure": True, "httpOnly": True}, False),
        (
            {
                "name": "__Host-Http-x",
                "value": "v",
                "secure": True,
                "httpOnly": True,
                "domain": "kick.com",
            },
            False,
        ),
        ({"name": "__Https-x", "value": "v"}, False),  # not the __Http- prefix
    ],
)
def test_chromium_refuses_matches_chromium_158(cookie, refused):
    # Matches Chromium 158's CDP Storage.setCookies behaviour; fake values.
    from src.auth.session import chromium_refuses

    assert chromium_refuses({"domain": ".kick.com", "path": "/", **cookie}) is refused


def test_seed_drops_same_site_none_without_secure():
    from src.auth.desktop import seed_cookies

    (loose, strict) = seed_cookies(
        [
            {"name": "a", "value": "v", "domain": ".kick.com", "sameSite": "None"},
            {"name": "b", "value": "v", "domain": ".kick.com", "sameSite": "None", "secure": True},
        ]
    )
    assert "sameSite" not in loose and strict["sameSite"] == "None"


async def test_launch_presents_a_normal_chrome_user_agent_only_headless(tmp_path, monkeypatch):
    agent = AsyncMock(return_value="Mozilla/5.0 Chrome/158.0.0.0")
    monkeypatch.setattr(desktop_module, "headless_user_agent", agent)
    args = await launched_args(tmp_path, monkeypatch, True, ())
    assert args.index("--user-agent=Mozilla/5.0 Chrome/158.0.0.0") < args.index("https://kick.com/")
    args = await launched_args(tmp_path, monkeypatch, False, ())
    assert not any(a.startswith("--user-agent") for a in args)
    agent.assert_awaited_once()
    assert agent.await_args.args[0] == "chromium"
    agent.return_value = None
    args = await launched_args(tmp_path, monkeypatch, True, ())
    assert not any(a.startswith("--user-agent") for a in args)


def version_runs(monkeypatch, *outcomes):
    """Fake `chromium --version` runs: the bytes it prints, or what the run raises."""
    runs, left = [], list(outcomes)

    async def spawn(*argv, **options):
        outcome = left.pop(0)
        process = SimpleNamespace(pid=4242, returncode=None)
        runs.append((argv, options, process))
        if isinstance(outcome, Exception) and not isinstance(outcome, TimeoutError):
            raise outcome

        async def communicate():
            if outcome is None:  # hangs
                await asyncio.Event().wait()
            if isinstance(outcome, TimeoutError):
                raise outcome  # what wait_for raises when it never answers
            process.returncode = 0
            return outcome, None

        async def wait():
            process.returncode = -15

        process.communicate, process.wait = communicate, wait
        return process

    monkeypatch.setattr(desktop_module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(desktop_module, "_user_agents", {})
    return runs


@pytest.mark.parametrize(
    ("output", "agent"),
    [
        (b"Chromium 158.0.7000.0 Alpine Linux\n", "158"),
        (b"Google Chrome 131.0.6778.85 \n", "131"),
        (b"Chromium 158.0.8127.36 built on Debian 12.1.0, running on Debian 12\n", "158"),
        (b"Linux 6.1.0 Chromium 159.0.1.2\n", "159"),
        (b"Linux 6.1.0\n", None),
        (b"Microsoft Edge 131.0.2903.70\n", None),
        (b"Chromium \xff 160.0.1.2\n", "160"),  # a stray byte must not raise UnicodeDecodeError
        (b"Chromium\n", None),
        (b"", None),
    ],
)
async def test_headless_user_agent_reads_the_version_once(monkeypatch, killpg_calls, output, agent):
    runs = version_runs(monkeypatch, output)
    options = {"user": 10001, "group": 10001, "extra_groups": []}
    for _ in range(2):
        got = await desktop_module.headless_user_agent(
            "/usr/bin/chromium", {"PATH": "/bin"}, options
        )
    ((argv, kwargs, _),) = runs
    assert argv == ("/usr/bin/chromium", "--version")
    assert kwargs["env"] == {"PATH": "/bin"} and kwargs["user"] == 10001
    assert kwargs["start_new_session"] and killpg_calls == []  # it ended by itself
    if agent is None:
        assert got is None
    else:
        assert got == (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{agent}.0.0.0 Safari/537.36"
        )


@pytest.mark.parametrize("error", [TimeoutError(), OSError("busy"), ValueError("embedded null")])
async def test_headless_user_agent_failure_is_not_cached(monkeypatch, killpg_calls, error):
    runs = version_runs(monkeypatch, error, b"Chromium 158.0.1.2\n")
    agent = desktop_module.headless_user_agent
    assert await agent("chromium", {}, {}) is None  # the next launch asks again
    started = isinstance(error, TimeoutError)
    assert runs[0][2].returncode == (-15 if started else None)  # a hanging run is stopped
    assert {pid for pid, _ in killpg_calls} == ({4242} if started else set())
    assert "Chrome/158.0.0.0" in await agent("chromium", {}, {})
    assert "Chrome/158.0.0.0" in await agent("chromium", {}, {}) and len(runs) == 2


async def test_a_cancelled_launch_stops_the_version_run(tmp_path, monkeypatch, killpg_calls):
    root_in_container(tmp_path, monkeypatch)
    runs = version_runs(monkeypatch, None)
    browser = ProfileChromium({}, tmp_path / "browser" / "profile", "about:blank", capture=True)
    task = asyncio.create_task(browser.__aenter__())
    async with asyncio.timeout(1):
        while not runs:
            await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    ((argv, _, process),) = runs  # the browser itself never started
    assert argv[1:] == ("--version",) and process.returncode == -15
    assert {pid for pid, _ in killpg_calls} == {4242} and desktop_module._user_agents == {}
    assert list((tmp_path / "t").iterdir()) == []


async def test_launch_never_fails_on_the_user_agent(tmp_path, monkeypatch):
    broken = AsyncMock(side_effect=RuntimeError("unexpected"))
    monkeypatch.setattr(desktop_module, "headless_user_agent", broken)
    args = await launched_args(tmp_path, monkeypatch, True, ())
    broken.assert_awaited_once()
    assert args[-1] == "https://kick.com/" and not any(a.startswith("--user-agent") for a in args)


@pytest.mark.parametrize("capture", [False, True])
async def test_headless_launch_hides_the_automation_flag(tmp_path, monkeypatch, capture):
    args = await launched_args(tmp_path, monkeypatch, capture, ())
    flag = "--disable-blink-features=AutomationControlled"  # navigator.webdriver is true otherwise
    assert (flag in args) is capture


async def test_renew_without_seed_does_not_set_cookies(tmp_path, monkeypatch):
    isolation_for_test(monkeypatch)
    calls = []
    await renew_cookies(tmp_path, browser_factory=seeded_factory(TOKEN, calls), settle=0)
    assert calls == [("open", "https://kick.com/")]


async def test_a_vnc_server_that_died_ends_the_sign_in_nobody_can_reach():
    class Desktop(FakeDesktop):
        def __init__(self):
            super().__init__()
            self.died = asyncio.Event()
            self.viewer = SimpleNamespace(wait=self.died.wait)  # x11vnc

    flow = LoginFlow(noop_cookies, desktop_factory=Desktop, browser_factory=fake_browser(TOKEN))
    flow.request_login()
    await settle(flow, "sign_in")
    FakeDesktop.instances[-1].died.set()
    try:
        await settle(flow, "error")
    except TimeoutError:
        pytest.fail(f"x11vnc is gone and the flow still says {flow.state}: Retry only reconnects")
    assert flow.error == "BROWSER_START" and FakeDesktop.instances[-1].closed
    await flow.retry()  # a new desktop
    await settle(flow, "sign_in")
    await flow.stop()
