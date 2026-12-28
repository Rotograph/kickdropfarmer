"""Sign in to Kick in a local browser and hand the session to the dashboard.

    uv run python scripts/login_helper.py http://<dashboard-host>:8080 [--code XXXX-XXXX]

Press "Sign in with the desktop helper" in the dashboard first: it shows the one-time code.
Runs on Windows, macOS and Linux with Chrome, Chromium or Edge. Cookie values are never printed.
"""

import argparse
import asyncio
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from src.auth.session import SessionError, cdp_command, session_token


NAMES = (
    "chrome",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "msedge",
    "microsoft-edge",
    "microsoft-edge-stable",
)
# The dashboard asks Kick up to three times (20 s each, up to 30 s between) before it answers 503,
# and may first finish another check: giving up sooner throws the sign-in away.
UPLOAD_WAIT = 300
UPLOAD_TRIES = 3  # uploads of one sign-in: a new code each, or the same one after a 503
WINDOWS_PATHS = (
    ("ProgramFiles", r"Google\Chrome\Application\chrome.exe"),
    ("ProgramFiles(x86)", r"Google\Chrome\Application\chrome.exe"),
    ("LocalAppData", r"Google\Chrome\Application\chrome.exe"),
    ("ProgramFiles", r"Microsoft\Edge\Application\msedge.exe"),
    ("ProgramFiles(x86)", r"Microsoft\Edge\Application\msedge.exe"),
    ("LocalAppData", r"Microsoft\Edge\Application\msedge.exe"),
)
MAC_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)
DETAIL = re.compile(r"[a-z_]{1,40}")


def find_browser(explicit=None, env=os.environ, which=shutil.which, exists=os.path.isfile):
    if explicit:
        return explicit if exists(explicit) else None
    for name in NAMES:
        if found := which(name):
            return found
    candidates = [
        os.path.join(env[var], rest) for var, rest in WINDOWS_PATHS if env.get(var)
    ] + list(MAC_PATHS)
    return next((path for path in candidates if exists(path)), None)


def kick_cookies(cookies):
    """Only kick.com cookies leave this PC."""
    keep = []
    for cookie in cookies:
        domain = str(cookie.get("domain", "")).lower()
        if domain == "kick.com" or domain.endswith(".kick.com"):
            keep.append(cookie)
    return keep


def payload(code, cookies):
    fields = ("name", "value", "domain", "path", "expires", "secure", "httpOnly", "sameSite")
    return {"code": code, "cookies": [{k: c[k] for k in fields if k in c} for c in cookies]}


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def wait_for_login(address, proc, minutes):
    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            print("The browser was closed before the sign-in finished.")
            return None
        try:
            cookies = kick_cookies((await cdp_command(address, "Storage.getCookies"))["cookies"])
            if session_token(cookies):
                await asyncio.sleep(3)  # let Kick finish setting its other cookies
                cookies = kick_cookies(
                    (await cdp_command(address, "Storage.getCookies"))["cookies"]
                )
                return cookies if session_token(cookies) else None
        except (SessionError, KeyError, TypeError):
            pass  # browser still starting, or an answer without cookies
        await asyncio.sleep(2)
    print(f"No sign-in within {minutes:g} minutes.")
    return None


async def stop_browser(address, proc):
    if proc.poll() is None:
        with suppress(SessionError):  # the browser may drop the connection while closing
            await cdp_command(address, "Browser.close", timeout=5)
    for stop in (lambda: None, proc.terminate, proc.kill):
        stop()
        try:
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue


def remove_profile(path):
    for _ in range(5):  # Windows may hold files for a moment after the browser exits
        shutil.rmtree(path, ignore_errors=True)
        if not Path(path).exists():
            return
        time.sleep(1)
    print(f"Could not remove the temporary browser profile {path}")
    print("It holds a Kick session: delete that folder by hand.")


async def dashboard_ready(server):
    """True when the dashboard answers its public status route; prints why not otherwise."""
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as http,
            # A redirect (http to https) would turn the POST of the session into a GET.
            http.get(server + "/api/auth/status", allow_redirects=False) as response,
        ):
            if response.status == 200:
                return True
            print(f"The dashboard at {server} answered HTTP {response.status}; check the address.")
    except (aiohttp.ClientError, TimeoutError):
        print(f"Could not reach the dashboard at {server}; check the address and that it runs.")
    return False


async def upload(server, body):
    """(status, detail) of the dashboard's answer; None when the dashboard cannot be reached."""
    timeout = aiohttp.ClientTimeout(total=UPLOAD_WAIT, connect=10)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as http,
            http.post(
                server + "/api/session/helper/upload", json=body, headers={"X-KDM-Request": "1"}
            ) as response,
        ):
            try:
                detail = (await response.json()).get("detail", "")
            except (aiohttp.ContentTypeError, ValueError, AttributeError):
                detail = ""
            return response.status, detail if DETAIL.fullmatch(str(detail)) else ""
    except (aiohttp.ClientError, TimeoutError):
        print(f"Could not reach the dashboard at {server}")
        return None


async def run(args, browser, code, ask=input):
    if not await dashboard_ready(args.server):  # before the sign-in, not after it
        return 1
    profile = tempfile.mkdtemp(prefix="kdm-login-")
    port = free_port()
    address = f"http://127.0.0.1:{port}"
    proc = None
    try:
        proc = subprocess.Popen(
            [
                browser,
                f"--user-data-dir={profile}",
                "--remote-debugging-address=127.0.0.1",
                f"--remote-debugging-port={port}",
                "--no-first-run",
                "--no-default-browser-check",
                "https://kick.com/",
            ]
        )
        print("Sign in to Kick in the browser window that opened.")
        cookies = await wait_for_login(address, proc, args.timeout)
    finally:
        if proc:
            await stop_browser(address, proc)
        remove_profile(profile)
    if not cookies:
        return 1
    # The cookies stay in memory only: a new code retries them without a second sign-in.
    for attempt in range(1, UPLOAD_TRIES + 1):
        answer = await upload(args.server, payload(code, cookies))
        if answer is None:
            return 1
        status, detail = answer
        if status == 200:
            print("Signed in. The dashboard now has the session.")
            return 0
        if detail not in ("helper_code_invalid", "kick_unavailable") or attempt == UPLOAD_TRIES:
            break
        if detail == "kick_unavailable":  # the dashboard keeps the code valid for a retry
            print("Kick did not answer the dashboard's check of the session.")
            ask("Press Enter to send it again with the same code: ")
            continue
        print("The code was wrong, used or expired.")
        print('Press "Sign in with the desktop helper" in the dashboard again for a new code.')
        code = ask("New code from the dashboard: ").strip()
    print(f"The dashboard refused the session: HTTP {status} {detail}".rstrip())
    return 1


def main():
    parser = argparse.ArgumentParser(
        description="Sign in to Kick and send the session to the dashboard."
    )
    parser.add_argument("server", help="dashboard origin, for example http://<server-ip>:8080")
    parser.add_argument("--code", help="one-time code from the dashboard (asked for when missing)")
    parser.add_argument("--browser", help="path to Chrome, Chromium or Edge")
    parser.add_argument("--timeout", type=float, default=15, help="minutes to wait for the sign-in")
    args = parser.parse_args()
    parts = urlsplit(args.server)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        parser.error("server must be an http or https origin")
    args.server = f"{parts.scheme}://{parts.netloc}"
    browser = find_browser(args.browser)
    if not browser:
        parser.error("no Chrome, Chromium or Edge found; pass --browser <path>")
    code = args.code or input("Code from the dashboard: ").strip()
    return asyncio.run(run(args, browser, code))


if __name__ == "__main__":
    raise SystemExit(main())
