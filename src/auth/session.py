import asyncio
import json
import math
import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote

import aiohttp
from yarl import URL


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


def session_expires(cookies: list[dict]) -> datetime | None:
    """The session cookie's expiry in UTC; None for a session cookie or an unusable value."""
    cookie = _session_cookie(cookies)
    expires = cookie.get("expires") if cookie else None
    if isinstance(expires, bool) or not isinstance(expires, int | float):
        return None
    if not math.isfinite(expires) or expires <= 0:
        return None
    try:
        return datetime.fromtimestamp(expires, UTC)
    except (OverflowError, OSError, ValueError):
        return None


class SessionStore:
    def __init__(self, path: Path):
        self.path = path
        self._cookies: list[dict] | None = None

    def __repr__(self) -> str:
        return f"SessionStore({self.path}, present={self.present})"

    @property
    def present(self) -> bool:
        return self.token() is not None

    def load(self) -> list[dict] | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        self._cookies = (
            data
            if isinstance(data, list)
            and all(isinstance(c, dict) for c in data)
            and session_token(data)
            else None
        )
        return self._cookies

    def save(self, cookies: list[dict]) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(cookies, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)
        self._cookies = cookies

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)
        self.path.with_suffix(".tmp").unlink(missing_ok=True)
        self._cookies = None

    @property
    def cookies(self) -> list[dict] | None:
        return self._cookies

    def token(self) -> str | None:
        return session_token(self._cookies) if self._cookies else None


async def cdp_command(  # noqa: C901
    address: str, method: str, params: dict | None = None, *, timeout: float = 10
) -> dict:
    try:
        # ClientTimeout does not cover websocket reads, so bound the whole exchange.
        async with asyncio.timeout(timeout), aiohttp.ClientSession() as http:
            try:
                async with http.get(address + "/json/version", allow_redirects=False) as response:
                    if response.status != 200:
                        raise SessionError("BROWSER_START")
                    endpoint = (await response.json()).get("webSocketDebuggerUrl")
            except (aiohttp.ClientError, ValueError, AttributeError):
                raise SessionError("BROWSER_START") from None
            if not isinstance(endpoint, str):
                raise SessionError("BROWSER_START")
            # Only talk to the loopback browser this process started.
            try:
                url = URL(endpoint)
            except ValueError:
                raise SessionError("BROWSER_OWNER") from None
            if (
                url.scheme != "ws"
                or url.host != "127.0.0.1"
                or url.user is not None
                or url.password is not None
                or url.explicit_port is None
            ):
                raise SessionError("BROWSER_OWNER")
            async with http.ws_connect(url) as socket:
                await socket.send_json({"id": 1, "method": method, "params": params or {}})
                async for message in socket:
                    data = message.json()
                    if not isinstance(data, dict):
                        continue
                    if data.get("id") == 1 and not isinstance(data["id"], bool):
                        if "error" in data:
                            raise SessionError("BROWSER_PROTOCOL")
                        result = data.get("result", {})
                        return result if isinstance(result, dict) else {}
    except TimeoutError:
        raise SessionError("BROWSER_PROTOCOL") from None
    except (aiohttp.ClientError, ValueError):
        raise SessionError("BROWSER_PROTOCOL") from None
    raise SessionError("BROWSER_PROTOCOL")
