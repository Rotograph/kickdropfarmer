# Ported from rangermix/TwitchDropsMiner (MIT), src/auth/container_login.py at c04eabc.
# stop_process and finish_stop: OwnedChromium.stop and finish_stop from src/auth/server_renewal.py.
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import signal
import socket
import tempfile
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from src.auth.session import (
    CDPConnection,
    SessionError,
    chromium_refuses,
    cookie_expiry,
    is_kick_domain,
    keep_expiry,
    kick_cookies,
    session_token,
    valid_token,
)
from src.config import BROWSER_DIR, DATA_DIR, LOG_DIR


log = logging.getLogger(__name__)

NOFOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def loopback_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


async def finish_cleanup(cleanup: asyncio.Task[None]) -> None:
    """Drain all owned processes and private files through repeated cancellation."""
    interrupted = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            interrupted = True
    cleanup.result()
    if interrupted:
        raise asyncio.CancelledError


async def stop_process(process: asyncio.subprocess.Process) -> None:
    # killpg(0) signals our own group and killpg(1) every process of this uid.
    if not isinstance(process.pid, int) or process.pid <= 1:
        raise SessionError("BROWSER_STOP")

    def send(*, force: bool = False) -> None:
        with suppress(ProcessLookupError):
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
            elif process.returncode is None:
                process.kill() if force else process.terminate()

    send()
    try:
        await asyncio.wait_for(process.wait(), 5)
    except TimeoutError:
        pass
    finally:
        # The leader can exit before descendants that ignore SIGTERM.
        send(force=True)
    if process.returncode is None:
        try:
            await asyncio.wait_for(process.wait(), 2)
        except TimeoutError:
            raise SessionError("BROWSER_STOP") from None


async def finish_stop(process: asyncio.subprocess.Process) -> None:
    await finish_cleanup(asyncio.create_task(stop_process(process)))


class BrowserIsolation:
    """Run the browser as a different UID with no miner-file access."""

    def __init__(self):
        if os.name != "posix" or os.geteuid() != 0:
            raise SessionError("BROWSER_UNAVAILABLE")
        import pwd

        try:
            account = pwd.getpwnam("kdm-browser")
        except KeyError:
            raise SessionError("BROWSER_UNAVAILABLE") from None
        self.uid, self.gid = account.pw_uid, account.pw_gid
        if self.uid == 0 or self.gid == 0:
            raise SessionError("BROWSER_ISOLATION")
        self.options: dict[str, Any] = {"user": self.uid, "group": self.gid, "extra_groups": []}

    def protect(self, *directories: Path) -> None:
        try:
            for directory in directories:
                directory.mkdir(parents=True, exist_ok=True)
                directory.chmod(0o700)
                info = directory.stat()
                # Some host bind mounts ignore chmod. Never open VNC in that case.
                if info.st_mode & 0o077 or info.st_uid == self.uid:
                    raise SessionError("BROWSER_ISOLATION")
        except OSError:
            raise SessionError("BROWSER_ISOLATION") from None

    def own(self, directory: Path | str, *, dir_fd: int | None = None) -> None:
        # The browser uid controls these paths: root must never follow a planted symlink.
        fd = os.open(directory, NOFOLLOW_DIR, dir_fd=dir_fd)
        try:
            os.fchown(fd, self.uid, self.gid)
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)

    def directory(self, prefix: str) -> Path:
        directory = Path(tempfile.mkdtemp(prefix=prefix))
        try:
            directory.chmod(0o700)
            self.own(directory)
            return directory
        except BaseException:
            shutil.rmtree(directory)
            raise

    @staticmethod
    def environment() -> dict[str, str]:
        # Do not pass miner secrets or privileged browser configuration to the viewer.
        return {
            name: value
            for name, value in os.environ.items()
            if name in ("PATH", "TZ", "LANG", "LC_ALL") or name.startswith("LC_")
        }


def clear_stale_lock(profile_fd: int) -> None:
    """Chromium refuses a profile whose lock names another host, which is what a replaced
    container leaves behind after a hard stop. The lock stays while its owner may be alive."""
    with suppress(OSError):  # no lock, or no link: no Chromium made it
        host, _, pid = os.readlink("SingletonLock", dir_fd=profile_fd).rpartition("-")
        if host == socket.gethostname() and pid.isdecimal() and os.path.exists(f"/proc/{pid}"):
            return
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=profile_fd)  # removes a link, never what it points to


def prepare_profile(isolation: BrowserIsolation, profile: Path) -> None:
    isolation.protect(DATA_DIR, LOG_DIR)
    # Only the last two path components are checked for links; profile.parent's
    # own parent must not be writable by the browser uid (true for BROWSER_DIR/profile).
    try:
        profile.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        isolation.own(profile.parent)
        with suppress(FileExistsError):
            profile.mkdir(mode=0o700)
        isolation.own(profile)
        fd = os.open(profile, NOFOLLOW_DIR)
        try:
            clear_stale_lock(fd)
            # A folder restored as root holds files Chromium cannot write: it then starts, but
            # forgets every sign-in when it closes.
            for _, folders, files, inside in os.fwalk(".", dir_fd=fd):
                for name in folders + files:
                    info = os.stat(name, dir_fd=inside, follow_symlinks=False)
                    # a second hard link could be a file from outside the profile
                    if info.st_uid != isolation.uid and (name in folders or info.st_nlink == 1):
                        os.chown(
                            name, isolation.uid, isolation.gid, dir_fd=inside, follow_symlinks=False
                        )
        finally:
            os.close(fd)
    except OSError:
        raise SessionError("BROWSER_ISOLATION") from None


class ContainerDesktop:
    """Own Xvfb and, unless vnc is False, its window manager and a loopback-only VNC listener."""

    def __init__(self, *, vnc: bool = True, screen: str = "1280x800x24"):
        self.vnc, self.screen = vnc, screen
        self.processes: list[asyncio.subprocess.Process] = []
        self.environment: dict[str, str] = {}
        self.port = loopback_port() if vnc else 0
        self.root: Path | None = None
        self._cleanup: asyncio.Task[None] | None = None
        self.isolation: BrowserIsolation | None = None
        self.viewer: asyncio.subprocess.Process | None = None  # x11vnc

    async def launch(self, program: str, *args: str, **options: Any) -> asyncio.subprocess.Process:
        process = await asyncio.create_subprocess_exec(
            program,
            *args,
            env=self.environment or None,
            start_new_session=True,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            **(self.isolation.options if self.isolation else {}),
            **options,
        )
        self.processes.append(process)
        return process

    async def __aenter__(self):
        programs = ("Xvfb", "openbox", "x11vnc", "xdotool") if self.vnc else ("Xvfb",)
        if os.name != "posix" or any(not shutil.which(name) for name in programs):
            raise SessionError("BROWSER_UNAVAILABLE")
        self.isolation = BrowserIsolation()
        self.isolation.protect(DATA_DIR, LOG_DIR)
        self.root = self.isolation.directory("kdm-display-")
        self.environment = {
            **self.isolation.environment(),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            **{name: str(self.root) for name in ("TMPDIR", "TMP", "TEMP")},
        }
        try:
            await self._start_display()
            if self.vnc:
                await self.launch("openbox")
                await self._start_vnc()
            return self
        except BaseException:
            await self.close()
            raise

    async def _start_display(self) -> None:
        # Xvfb picks an unused display; no fixed display lock survives a restart.
        read_fd, write_fd = os.pipe()
        try:
            xvfb = await self.launch(
                "Xvfb",
                "-displayfd",
                str(write_fd),
                "-screen",
                "0",
                self.screen,
                "-nolisten",
                "tcp",
                pass_fds=(write_fd,),
            )
            os.close(write_fd)
            write_fd = -1
            os.set_blocking(read_fd, False)
            async with asyncio.timeout(15):
                display = b""
                while b"\n" not in display:
                    if xvfb.returncode is not None:
                        raise SessionError("BROWSER_START")
                    with suppress(BlockingIOError):
                        chunk = os.read(read_fd, 32)
                        if not chunk:  # Xvfb closed the pipe without naming a display
                            raise SessionError("BROWSER_START")
                        display += chunk
                    await asyncio.sleep(0.05)
            if not display.strip().isdigit():
                raise SessionError("BROWSER_START")
            self.environment["DISPLAY"] = ":" + display.strip().decode("ascii")
        finally:
            os.close(read_fd)
            if write_fd != -1:
                os.close(write_fd)

    async def _start_vnc(self) -> None:
        vnc = await self.launch(
            "x11vnc",
            "-display",
            self.environment["DISPLAY"],
            "-localhost",
            "-rfbport",
            str(self.port),
            "-forever",
            "-shared",
            "-nopw",
            "-quiet",
        )
        self.viewer = vnc
        async with asyncio.timeout(15):
            while True:
                if vnc.returncode is not None:
                    raise SessionError("BROWSER_START")
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
                    try:
                        greeting = await asyncio.wait_for(reader.readexactly(12), 2)
                    finally:
                        writer.close()
                        await writer.wait_closed()
                    if greeting != b"RFB 003.008\n":
                        raise SessionError("BROWSER_START")
                    break
                except OSError:
                    await asyncio.sleep(0.1)

    async def __aexit__(self, *_args):
        await self.close()

    async def close(self) -> None:
        if self._cleanup is None:
            self._cleanup = asyncio.create_task(self._close())
        await finish_cleanup(self._cleanup)

    async def _close(self) -> None:
        # Together: a process that ignores SIGTERM takes up to 7 s.
        results = await asyncio.gather(
            *(stop_process(process) for process in reversed(self.processes)),
            return_exceptions=True,
        )
        self.processes.clear()
        if self.root is not None:
            await asyncio.to_thread(shutil.rmtree, self.root)
            self.root = None
        if any(isinstance(result, BaseException) for result in results):
            raise SessionError("BROWSER_STOP")


# Each flag below removes a Google host from the traffic of an idle Chromium. Measured
# on Alpine 3.24 with Chromium 158 (headed on Xvfb, packet capture by TLS SNI).
# Live video on a live kick.com channel was unchanged (bytes per 30 s within 1% of baseline).
PRIVACY_ARGS = (
    # Alpine 3.24, Chromium 158: removes update.googleapis.com, edgedl.me.gvt1.com
    "--disable-component-update",
    # Alpine 3.24, Chromium 158: removes safebrowsing.googleapis.com
    "--disable-background-networking",
    # Alpine 3.24, Chromium 158: removes optimizationguide-pa.googleapis.com
    "--disable-features=OptimizationHints",
)

_user_agents: dict[str, str | None] = {}  # executable -> user agent, read once per process


async def headless_user_agent(executable: str, environment: dict, options: dict) -> str | None:
    """A normal Chrome user agent for the installed version: headless Chromium otherwise says
    HeadlessChrome to kick.com. None when the version cannot be read."""
    if executable not in _user_agents:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                executable,
                "--version",
                env=environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
                **options,
            )
            output, _ = await asyncio.wait_for(process.communicate(), 10)
        except (OSError, ValueError):  # a TimeoutError is an OSError
            return None  # not cached: the next launch asks again
        finally:
            if process is not None and process.returncode is None:  # timed out or cancelled
                await finish_stop(process)
        match = re.search(r"Chrom(?:e|ium)\D*(\d+)\.\d+\.\d+", output.decode("utf-8", "replace"))
        _user_agents[executable] = (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{match[1]}.0.0.0 Safari/537.36"
            if match
            else None
        )
    return _user_agents[executable]


class ProfileChromium:
    """Chromium on the persistent profile: visible for sign-in, or headless with owned CDP."""

    def __init__(
        self,
        environment: dict[str, str],
        profile: Path,
        url: str,
        *,
        capture: bool = False,
        extra_args: tuple[str, ...] = (),
    ):
        self.environment, self.profile, self.url = environment, profile, url
        self.capture, self.extra_args = capture, extra_args
        self.executable = shutil.which("chromium") or shutil.which("chromium-browser")
        self.process: asyncio.subprocess.Process | None = None
        self.address = ""
        self.cdp = CDPConnection("", self.require_owner)  # launch() gives it the address
        self.tmp: Path | None = None
        self._cleanup: asyncio.Task[None] | None = None
        self.isolation: BrowserIsolation | None = None

    async def launch(self) -> None:
        assert self.executable is not None
        sized = any(arg.startswith("--window-size=") for arg in self.extra_args)
        args = [
            self.executable,
            f"--user-data-dir={self.profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-mode",
            "--disable-sync",
            "--disable-dev-shm-usage",
            "--disable-gpu",  # Xvfb has no GPU; noVNC showed a black window
            *(() if sized else ("--window-size=1200,760",)),
            *PRIVACY_ARGS,
            *self.extra_args,
        ]
        if os.geteuid() == 0:
            args.insert(1, "--no-sandbox")
        environment = {
            **self.environment,
            "XDG_CONFIG_HOME": str(self.profile / "config"),
            "XDG_CACHE_HOME": str(self.profile / "cache"),
        }
        if self.tmp is not None:
            environment |= {name: str(self.tmp) for name in ("TMPDIR", "TMP", "TEMP")}
        options = self.isolation.options if self.isolation else {}
        if self.capture:
            port = loopback_port()
            self.address = self.cdp.address = f"http://127.0.0.1:{port}"
            args.extend(
                [
                    "--headless=new",
                    "--mute-audio",
                    "--disable-extensions",
                    "--disk-cache-size=33554432",  # 32 MiB
                    "--remote-debugging-address=127.0.0.1",
                    f"--remote-debugging-port={port}",
                    "--disable-blink-features=AutomationControlled",  # else navigator.webdriver
                ]
            )
            try:
                agent = await headless_user_agent(self.executable, environment, options)
            except Exception:  # the user agent is cosmetic: never fail the launch on it
                agent = None
            if agent:
                args.append(f"--user-agent={agent}")
        args.append(self.url)
        self.process = await asyncio.create_subprocess_exec(
            *args,
            env=environment,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            **options,
        )
        if self.capture:
            await self.check_ready()
        else:
            await asyncio.sleep(0.1)
            if self.process.returncode is not None:
                raise SessionError("BROWSER_START")

    async def __aenter__(self):
        if not self.executable:
            raise SessionError("BROWSER_UNAVAILABLE")
        self.isolation = BrowserIsolation()
        try:
            prepare_profile(self.isolation, self.profile)
            self.tmp = self.isolation.directory("kdm-tmp-")
            await self.launch()
            return self
        except BaseException:
            await self.close()
            raise

    async def __aexit__(self, *_args):
        await self.close()

    def require_owner(self, data: Any) -> None:
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("processInfo"), list)
            or self.process is None
            or not any(
                isinstance(row, dict)
                and row.get("type") == "browser"
                and row.get("id") == self.process.pid
                for row in data["processInfo"]
            )
        ):
            raise SessionError("BROWSER_OWNER")

    async def check_ready(self) -> None:
        try:
            async with asyncio.timeout(20):
                while self.process is not None and self.process.returncode is None:
                    try:
                        # Any command will do: require_owner() judges the new connection first.
                        await self.cdp.command("Browser.getVersion", timeout=2)
                        return
                    except SessionError as error:
                        # A foreign browser on our port is fatal; a starting one is retried.
                        if error.code == "BROWSER_OWNER":
                            raise
                        await asyncio.sleep(0.1)
        except TimeoutError:
            raise SessionError("BROWSER_START") from None
        raise SessionError("BROWSER_START")

    async def finish(self) -> None:
        assert self.process is not None
        # Not --onlyvisible: a minimised window is unmapped, and nothing on this desktop restores it.
        output = await self.window_command("search", "--pid", str(self.process.pid))
        windows = output.decode("ascii").splitlines()
        if not windows or any(not window.isdecimal() for window in windows):
            raise SessionError("BROWSER_CLOSE")
        for window in windows:
            owner = await self.window_command("getwindowpid", window)
            if owner.strip() != str(self.process.pid).encode("ascii"):
                raise SessionError("BROWSER_CLOSE")
        for window in windows:
            # EWMH close asks the WM to perform the ordinary user close, flushing storage.
            await self.window_command("windowquit", window)

    async def window_command(self, *args: str) -> bytes:
        process = await asyncio.create_subprocess_exec(
            "xdotool",
            *args,
            env=self.environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            **(self.isolation.options if self.isolation else {}),
        )
        try:
            try:
                output, _ = await asyncio.wait_for(process.communicate(), 5)
            except TimeoutError:
                raise SessionError("BROWSER_CLOSE") from None
            if process.returncode != 0:
                raise SessionError("BROWSER_CLOSE")
            return output
        finally:
            if process.returncode is None:
                await finish_stop(process)

    async def cookies(self) -> list[dict]:
        cookies = (await self.cdp.command("Storage.getCookies")).get("cookies")
        if not isinstance(cookies, list):
            raise SessionError("BROWSER_PROTOCOL")
        return [cookie for cookie in cookies if isinstance(cookie, dict)]

    async def set_cookies(self, cookies: list[dict]) -> None:
        """Set (or, with a past expiry, delete) these cookies; the profile's others stay."""
        await self.cdp.command("Storage.setCookies", {"cookies": cookies})

    async def open(self, url: str) -> None:
        await self.cdp.command("Target.createTarget", {"url": url})

    async def close(self) -> None:
        if self._cleanup is None:
            self._cleanup = asyncio.create_task(self._close())
        await finish_cleanup(self._cleanup)

    async def _close(self) -> None:
        try:
            if self.process is not None:
                await stop_process(self.process)
                self.process = None
        finally:
            await self.cdp.close()
            if self.tmp is not None:  # a leftover here must not fail a login that worked
                await asyncio.to_thread(shutil.rmtree, self.tmp, ignore_errors=True)


class LoginFlow:
    """One shared login attempt on the container desktop. While can_start() is false, a
    requested login waits for the next request_login() or retry() without starting a browser."""

    def __init__(
        self,
        on_cookies: Callable[[list[dict]], Awaitable[None]],
        *,
        on_change: Callable[[], None] = lambda: None,
        desktop_factory: Callable = ContainerDesktop,
        browser_factory: Callable = ProfileChromium,
        profile: Path = BROWSER_DIR / "profile",
        can_start: Callable[[], bool] | None = None,
    ):
        self.on_cookies, self.on_change = on_cookies, on_change
        self.desktop_factory, self.browser_factory = desktop_factory, browser_factory
        self.profile, self.can_start = profile, can_start
        self.state, self.attempt = "idle", 0
        self.error: str | None = None
        self.desktop: ContainerDesktop | None = None
        self.browser: ProfileChromium | None = None
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._needed = False
        self._finish_lock = asyncio.Lock()

    def status(self) -> dict[str, Any]:
        return {"state": self.state, "error": self.error, "attempt": self.attempt}

    def change(self, state: str, error: str | None = None) -> None:
        self.state, self.error = state, error
        self.on_change()

    def request_login(self) -> None:
        self._needed = True
        if self.can_start is not None and not self.can_start():
            return
        if not self._stopped and self._task is None and self.state == "idle":
            self.attempt += 1
            self.change("starting")
            self._task = asyncio.create_task(self._run(self.attempt))

    async def _run(self, attempt: int) -> None:
        error = None
        try:
            async with self.desktop_factory() as desktop:
                self.desktop = desktop
                async with self.browser_factory(
                    desktop.environment, self.profile, "https://kick.com/"
                ) as browser:
                    self.browser = browser
                    self.change("sign_in")
                    assert browser.process is not None
                    # A non-zero exit means Chromium did not close normally and flush cookies.
                    # Without x11vnc nobody can reach the window, and the page can only reconnect.
                    closing = asyncio.ensure_future(browser.process.wait())
                    waits = [closing]
                    if desktop.viewer is not None:
                        waits.append(asyncio.ensure_future(desktop.viewer.wait()))
                    try:
                        await asyncio.wait_for(
                            asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED), 900
                        )
                        if not closing.done() or closing.result() != 0:
                            raise SessionError("BROWSER_START")
                    finally:
                        for waiting in waits:
                            waiting.cancel()
                    self.change("verifying")
                self.browser = self.desktop = None
            # Headless needs no display: the desktop is gone before a second Chromium starts, so
            # the two never add up in the container's memory.
            async with self.browser_factory(
                BrowserIsolation.environment(), self.profile, "about:blank", capture=True
            ) as browser:
                cookies = kick_cookies(await browser.cookies())
            drop_made_up_date(cookies)
            if not valid_token(session_token(cookies)):
                raise SessionError("LOGIN_MISSING")
            if attempt == self.attempt and not self._stopped:
                await self.on_cookies(cookies)
                self._needed = False
        except asyncio.CancelledError:
            pass
        except SessionError as failure:
            error = failure.code
        except TimeoutError:
            error = "LOGIN_TIMEOUT"
        except Exception:
            # Process/cleanup diagnostics must never expose a credential or exception text.
            error = "BROWSER_FAILED"
        finally:
            self.browser = self.desktop = None
            self._task = None
            self.change("error" if error else "idle", error)

    async def finish(self) -> dict[str, Any]:
        async with self._finish_lock:
            if self.state != "sign_in" or self.browser is None:
                raise SessionError("BROWSER_STATE")
            await self.browser.finish()
            return self.status()

    async def retry(self) -> dict[str, Any]:
        if not self._needed or self.state not in ("idle", "error"):
            raise SessionError("BROWSER_STATE")
        self.change("idle")
        self.request_login()
        return self.status()

    async def cancel(self) -> None:
        self.attempt += 1
        self._needed = False
        task = self._task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self._task is task:  # cancelled before its first step: _run never cleaned up
                self._task = None
        if self._task is None:  # a window asked for since the old one closed keeps its state
            self.change("idle")
        if self._needed:  # asked for again while the old window closed
            self.request_login()

    async def stop(self) -> None:
        self._stopped = True
        await self.cancel()


def seed_cookies(seed: list[dict]) -> list[dict]:  # noqa: C901
    """The kick.com cookies of a stored session, in the shape of CDP Storage.setCookies."""
    out = []
    for cookie in seed:
        if not isinstance(cookie, dict):
            continue
        name, value, domain = (cookie.get(key) for key in ("name", "value", "domain"))
        if not (
            isinstance(name, str) and name and isinstance(value, str) and isinstance(domain, str)
        ):
            continue
        if not is_kick_domain(domain):
            continue
        # Cloudflare cookies (cf_clearance, __cf_bm, cf_chl_*, _cfuvid) are bound to the IP
        # address and user agent that earned them; the headless browser earns its own.
        if name.startswith(("cf_", "_cf", "__cf")):
            continue
        if name == "session_token":
            value = quote(unquote(value), safe="")  # a browser keeps it URL-encoded
        item = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": cookie["path"] if isinstance(cookie.get("path"), str) else "/",
        }
        # Chromium deletes a cookie that is set with a past expiry. Kick may still take an expired
        # token, so that one goes in without its date (keep_expiry restores it).
        expires = cookie_expiry(cookie)
        if expires is not None and expires > time.time():
            item["expires"] = expires
        elif expires is not None and name != "session_token":
            continue
        for key in ("secure", "httpOnly"):
            if isinstance(cookie.get(key), bool):
                item[key] = cookie[key]
        # SameSite=None needs secure; without it the attribute is left out (unmeasured).
        if cookie.get("sameSite") in ("Strict", "Lax") or (
            cookie.get("sameSite") == "None" and item.get("secure") is True
        ):
            item["sameSite"] = cookie["sameSite"]
        if not chromium_refuses(item):
            out.append(item)
    return out


def seed_plan(profile: list[dict], seed: list[dict]) -> list[dict]:
    """The profile's session_token cookies to delete before the seed cookies are set. The stored
    session always wins: every kick.com session_token in the profile that
    differs from the seed's goes, host-only and domain forms alike. The profile's other cookies
    (cf_clearance and the rest) are never touched."""
    seeded = session_token(seed) or ""
    tokens = []
    for cookie in profile:
        domain = str(cookie.get("domain", "")).lstrip(".")
        if (
            cookie.get("name") == "session_token"
            and isinstance(cookie.get("value"), str)
            and is_kick_domain(domain)
            and unquote(cookie["value"]) != seeded
        ):
            tokens.append(cookie)
    stale = [
        {
            "name": "session_token",
            "value": "",
            "domain": c["domain"],  # as getCookies reports it: "kick.com" is the host-only one
            "path": c.get("path", "/"),
            "secure": c.get("secure") is True,  # a non-secure write cannot replace a secure cookie
            "expires": 1,  # in the past: Chromium deletes the cookie
        }
        for c in tokens
    ]
    return stale


PROFILE_TOKEN_DAYS = 30  # our choice; the daily renewal sets it again


def drop_made_up_date(cookies: list[dict]) -> None:
    """A session cookie that ends at exactly midnight UTC has its date from renew_cookies, so it
    says nothing about when Kick ends the session."""
    for cookie in cookies:
        expires = cookie_expiry(cookie)
        if cookie.get("name") == "session_token" and expires and round(expires) % 86400 == 0:
            del cookie["expires"]


class Renewed(list):
    """The cookies read back after kick.com loaded. `before`: the profile's cookies right before
    kick.com opened (after the seed), so a caller can tell whether the page set any cookie."""

    before: list[dict] | None = None


async def renew_cookies(
    profile: Path = BROWSER_DIR / "profile",
    *,
    seed: list[dict] | None = None,
    browser_factory: Callable = ProfileChromium,
    settle: float = 8,
) -> Renewed:
    # Headless Chromium needs no X display, so no desktop is started.
    # The caller must stop any browser watch first: Chromium locks the profile.
    # seed: the stored session, loaded before kick.com opens so a pasted token is renewed too.
    isolation = BrowserIsolation()
    stored = [cookie for cookie in seed or [] if isinstance(cookie, dict)]
    async with browser_factory(
        isolation.environment(), profile, "about:blank", capture=True
    ) as browser:
        cookies = seed_cookies(stored)
        seeded = session_token(cookies)
        if seeded:  # without a session there is nothing to renew from
            stale = seed_plan(await browser.cookies(), cookies)
            if stale:  # its own call: a deletion and the new token never share a batch
                await browser.set_cookies(stale)
            # One refused cookie fails a whole batch, so the token goes alone and must succeed;
            # the other cookies are a bonus.
            await browser.set_cookies([c for c in cookies if c["name"] == "session_token"])
            if rest := [c for c in cookies if c["name"] != "session_token"]:
                try:
                    await browser.set_cookies(rest)
                except SessionError as error:
                    log.warning(
                        "Could not seed the other kick.com cookies: %s", type(error).__name__
                    )
        before = kick_cookies(await browser.cookies())
        await browser.open("https://kick.com/")
        await asyncio.sleep(settle)  # let the page refresh its cookies
        cookies = Renewed(kick_cookies(await browser.cookies()))
        cookies.before = before
        for read in (before, cookies):
            drop_made_up_date(read)
        # Chromium forgets a cookie without a date when it closes (a pasted token has none), and
        # the fallback browser would then watch signed out. drop_made_up_date knows this date.
        undated = [c for c in seed_cookies(cookies) if c["name"] == "session_token"]
        if seeded and undated and all("expires" not in c for c in undated):
            midnight = (time.time() // 86400 + PROFILE_TOKEN_DAYS) * 86400
            kept = [{**c, "expires": midnight} for c in undated]
            try:
                await browser.set_cookies(kept)
            except SessionError as error:
                log.warning("Could not date the session cookie: %s", type(error).__name__)
    for read in (before, cookies):
        keep_expiry(read, stored)
    if not valid_token(session_token(cookies)):
        raise SessionError("LOGIN_MISSING")
    return cookies
