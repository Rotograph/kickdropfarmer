from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from src.config import write_json


if TYPE_CHECKING:
    import aiohttp

log = logging.getLogger(__name__)
# Laravel Sanctum token as Kick sets it: <id>|<alphanumerics>. The strict form also keeps
# CR/LF and other characters out of the Authorization header.
TOKEN_FORMAT = re.compile(r"[0-9]+\|[A-Za-z0-9]+")
MAX_TOKEN_LENGTH = 512
MAX_SESSION_BYTES = 256 * 1024
# What the store keeps of a cookie, the same fields scripts/login_helper.py sends.
COOKIE_FIELDS = ("name", "value", "domain", "path", "expires", "secure", "httpOnly", "sameSite")


class SessionError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _session_cookie(cookies: list[dict]) -> dict | None:
    for cookie in cookies:
        domain = str(cookie.get("domain", "")).lstrip(".")
        if (
            cookie.get("name") == "session_token"
            and domain in ("kick.com", "www.kick.com")
            and cookie.get("value")
        ):
            return cookie
    return None


def is_kick_domain(domain: str) -> bool:
    return domain == "kick.com" or domain.endswith(".kick.com")


def session_token(cookies: list[dict]) -> str | None:
    cookie = _session_cookie(cookies)
    # Browsers keep the "id|token" value URL-encoded; Kick's Bearer wants it decoded.
    # GrubDrops transport.go cookieHeaderFor, 2026-11.
    return unquote(str(cookie["value"])) if cookie else None


def valid_token(token: str | None) -> bool:
    return (
        token is not None and len(token) <= MAX_TOKEN_LENGTH and bool(TOKEN_FORMAT.fullmatch(token))
    )


def kick_cookies(cookies: list[dict]) -> list[dict]:
    """The kick.com cookies only, without the fields that just Chromium uses (size, priority...)."""
    return [
        {field: cookie[field] for field in COOKIE_FIELDS if field in cookie}
        for cookie in cookies
        if is_kick_domain(str(cookie.get("domain", "")).lower())
    ]


def chromium_refuses(cookie: dict) -> bool:  # noqa: PLR0911
    """A cookie CDP Storage.setCookies refuses; one refusal fails the whole batch. Measured on
    Chromium 158 (fake values). Prefixes are compared ignoring case, as Chromium does."""
    name, value = str(cookie.get("name", "")), str(cookie.get("value", ""))
    path = str(cookie.get("path", "/"))
    secure = cookie.get("secure") is True
    if any(ord(char) < 0x20 or char == "\x7f" for char in name + value):  # tab included
        return True
    if ";" in name + value or "=" in name or (not name and "=" in value):
        return True
    # 4096 UTF-8 bytes; surrogatepass: a lone surrogate from JSON must not raise here
    if len((name + value).encode("utf-8", "surrogatepass")) > 4096:
        return True
    if path and not path.startswith("/"):
        return True
    name = name.lower()
    if name.startswith("__secure-") and not secure:
        return True
    if name.startswith("__host-") and not (
        secure and not str(cookie.get("domain", "")).startswith(".") and path == "/"
    ):
        return True
    return name.startswith(("__http-", "__host-http-")) and not (
        secure and cookie.get("httpOnly") is True
    )


def cookie_expiry(cookie: dict) -> float | None:
    """When a cookie expires; None when it ends with the browser session or has no usable date."""
    expires = cookie.get("expires")
    if isinstance(expires, bool) or not isinstance(expires, int | float):
        return None
    try:
        return expires if math.isfinite(expires) and expires > 0 else None
    except OverflowError:
        return None


def session_expires(cookies: list[dict]) -> datetime | None:
    """The session cookie's expiry in UTC; None for a session cookie or an unusable value."""
    cookie = _session_cookie(cookies)
    expires = cookie_expiry(cookie) if cookie else None
    if expires is None:
        return None
    try:
        return datetime.fromtimestamp(expires, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def keep_expiry(cookies: list[dict], seed: list[dict]) -> None:
    """Give the browser's session cookie the stored expiry back when it has none. An expired token
    is loaded without its date (seed_cookies), and unless kick.com set a new one it still holds."""
    cookie, stored = _session_cookie(cookies), _session_cookie(seed)
    if (
        cookie
        and stored
        and session_token([cookie]) == session_token([stored])
        and session_expires([cookie]) is None
        and session_expires([stored])
    ):
        cookie["expires"] = stored["expires"]


class SessionStore:
    def __init__(self, path: Path):
        self.path = path
        self._cookies: list[dict] | None = None
        self.unsaved = False  # the last keep() could not write: the next refresh tries again

    def __repr__(self) -> str:
        return f"SessionStore({self.path}, present={self.present})"

    @property
    def present(self) -> bool:
        return self.token() is not None

    def load(self) -> list[dict] | None:
        try:
            with self.path.open("rb") as file:
                raw = file.read(MAX_SESSION_BYTES + 1)
            if len(raw) > MAX_SESSION_BYTES:
                log.warning("Stored session exceeds %d bytes, ignoring", MAX_SESSION_BYTES)
                data = None
            else:
                data = json.loads(raw.decode())
        except (OSError, ValueError, RecursionError):  # RecursionError: nested thousands deep
            data = None
        rows = isinstance(data, list) and all(isinstance(c, dict) for c in data)
        token = (session_token(data) if rows else None) or ""
        # Any other character raises in every request, which ends the miner at each start.
        self._cookies = data if token.isascii() and token.isprintable() and token else None
        return self._cookies

    def stage(self, cookies: list[dict] | None) -> None:
        """Use these cookies without writing them, so Kick can judge a new session before it
        replaces the stored one: save() makes it permanent, staging the old one takes it back."""
        self._cookies = cookies

    def save(self, cookies: list[dict]) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_json(self.path, cookies)
        self._cookies, self.unsaved = cookies, False

    def keep(self, cookies: list[dict], *, replaces: bool = False) -> None:
        """Save cookies Kick took. A disk that refuses the write (full, read-only) must not end a
        working session: until a later save works they hold for this run alone. `replaces`: the
        file may hold another account or a refused session, which no restart may bring back."""
        try:
            self.save(cookies)
        except OSError as error:
            log.warning("Could not save the Kick session: %s", type(error).__name__)
            if replaces:
                self.clear()
            self._cookies, self.unsaved = cookies, True

    def clear(self) -> None:
        self._cookies, self.unsaved = None, False
        try:
            self.path.unlink(missing_ok=True)
            self.path.with_suffix(".tmp").unlink(missing_ok=True)
            for left in self.path.parent.glob(f".{self.path.name}-*"):  # write_json, cut short
                left.unlink(missing_ok=True)
        except OSError as error:  # a read-only disk must not keep the session in use
            log.error(
                "Could not delete the Kick session file (%s): a restart signs in with it again",
                type(error).__name__,
            )

    @property
    def cookies(self) -> list[dict] | None:
        return self._cookies

    def token(self) -> str | None:
        return session_token(self._cookies) if self._cookies else None


def _loopback_endpoint(endpoint: object) -> str:
    """Only talk to the loopback browser this process started."""
    if not isinstance(endpoint, str):
        raise SessionError("BROWSER_START")
    try:
        url = urlsplit(endpoint)
        port = url.port  # raises ValueError for a bad or out-of-range port
    except ValueError:
        raise SessionError("BROWSER_OWNER") from None
    if (
        url.scheme != "ws"
        or url.hostname != "127.0.0.1"
        or url.username is not None
        or url.password is not None
        or port is None
    ):
        raise SessionError("BROWSER_OWNER")
    return endpoint


class CDPConnection:
    """One websocket to the browser this process started, opened by the first command and again
    after a loss. `verify` gets the process list of every new socket before any command goes over
    it; when it raises, the socket is dropped. One command at a time."""

    def __init__(self, address: str, verify: Callable[[dict], None] | None = None):
        self.address, self.verify = address, verify
        self._http: aiohttp.ClientSession | None = None
        self._socket: aiohttp.ClientWebSocketResponse | None = None
        self._last_id = 0

    async def command(
        self, method: str, params: dict | None = None, *, timeout: float = 10
    ) -> dict:
        import aiohttp  # not at the top: only a running browser needs it

        try:
            # ClientTimeout does not cover websocket reads, so bound the whole exchange.
            async with asyncio.timeout(timeout):
                if self._http is None:
                    self._http = aiohttp.ClientSession()
                if self._socket is None or self._socket.closed:
                    self._socket = await self._connect(self._http)
                return await self._exchange(self._socket, method, params)
        except TimeoutError:  # the socket stays: a late reply is skipped by its id
            raise SessionError("BROWSER_PROTOCOL") from None
        except (aiohttp.ClientError, ValueError):
            self._socket = None  # lost: the next command opens, and proves, a new one
            raise SessionError("BROWSER_PROTOCOL") from None

    async def _connect(self, http: aiohttp.ClientSession) -> aiohttp.ClientWebSocketResponse:
        import aiohttp

        try:
            async with http.get(self.address + "/json/version", allow_redirects=False) as response:
                if response.status != 200:
                    raise SessionError("BROWSER_START")
                endpoint = (await response.json()).get("webSocketDebuggerUrl")
        except (aiohttp.ClientError, ValueError, AttributeError):
            raise SessionError("BROWSER_START") from None
        socket = await http.ws_connect(_loopback_endpoint(endpoint))
        try:
            if self.verify is not None:
                self.verify(await self._exchange(socket, "SystemInfo.getProcessInfo"))
        except BaseException:
            await self.close()  # never keep a socket whose owner is not proven
            raise
        return socket

    async def _exchange(
        self, socket: aiohttp.ClientWebSocketResponse, method: str, params: dict | None = None
    ) -> dict:
        self._last_id += 1
        await socket.send_json({"id": self._last_id, "method": method, "params": params or {}})
        async for message in socket:
            data = json.loads(message.data) if isinstance(message.data, str) else None
            # Events have no id; a reply to a command that timed out has an older one.
            if (
                not isinstance(data, dict)
                or isinstance(data.get("id"), bool)
                or data.get("id") != self._last_id
            ):
                continue
            if "error" in data:
                raise SessionError("BROWSER_PROTOCOL")
            result = data.get("result", {})
            return result if isinstance(result, dict) else {}
        raise SessionError("BROWSER_PROTOCOL")

    async def close(self) -> None:
        # Ending the session drops the websocket without its closing handshake, which a hanging
        # browser would hold up for 10 s.
        http, self._http, self._socket = self._http, None, None
        if http is not None:
            await http.close()


async def cdp_command(
    address: str, method: str, params: dict | None = None, *, timeout: float = 10
) -> dict:
    """One command over a connection of its own."""
    connection = CDPConnection(address)
    try:
        return await connection.command(method, params, timeout=timeout)
    finally:
        await connection.close()
