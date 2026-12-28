# Ported from rangermix/TwitchDropsMiner (MIT), src/web/auth.py at c04eabc.
"""Optional password-only dashboard authentication."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.metadata
import json
import logging
import math
import re
import secrets
import time
import tomllib
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import Literal

import socketio
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, SecretStr
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send

from src.config import write_json
from src.web.origin import DashboardOrigin


log = logging.getLogger(__name__)


def read_version(pyproject: Path) -> str:
    with suppress(OSError, ValueError, KeyError):  # a TOML error is a ValueError
        return tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    with suppress(importlib.metadata.PackageNotFoundError):
        return importlib.metadata.version("kickdropfarmer")
    return "0.0.0"


ROOT = Path(__file__).resolve().parents[2]
VERSION = read_version(ROOT / "pyproject.toml")
WEB_DIR = ROOT / "web"
# Dashboard assets are all same-origin (scripts, styles, Socket.IO, noVNC under /static);
# campaign images come from Kick's CDN over https, noVNC cursors use data: URLs.
# The only frame is Kick's player, for the stream preview.
CSP = (
    b"default-src 'self'; img-src 'self' https: data:; object-src 'none'; base-uri 'none'; "
    b"frame-ancestors 'none'; form-action 'self'; frame-src https://player.kick.com"
)
AUTH_TEXT = {
    "title": "Dashboard password",
    "help": "Changing the password signs out other sessions. Disabling protection clears it.",
    "login_title": "Log in",
    "password": "Password",
    "remember": "Remember me for 30 days",
    "login": "Log in",
    "logout": "Log out",
    "current_password": "Current password",
    "new_password": "New password (at least 8 characters)",
    "confirm_password": "Confirm new password",
    "enable": "Enable password protection",
    "change": "Change password",
    "disable": "Disable protection and clear password",
    "enabled": "Password protection is enabled.",
    "disabled": "Password protection is disabled.",
    "invalid_password": "Incorrect password.",
    "password_length": "Use 8 to 1024 characters.",
    "password_mismatch": "Passwords do not match.",
    "rate_limited": "Too many attempts. Wait one minute and try again.",
    "auth_changed": "Authentication settings changed. Reload the page.",
    "authentication_required": "Please log in again.",
    "forbidden": "Request blocked. Open this app directly and try again.",
    "invalid_request": "Invalid request.",
    "request_failed": "Request failed. Try again.",
}


@lru_cache(maxsize=1)
def _hash_files(files: tuple[tuple[Path, int, int], ...]) -> str:
    digest = hashlib.sha256()
    for path, _, _ in files:  # the name marks where one file ends and the next begins
        digest.update(path.name.encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()[:12]


def asset_version() -> str:
    """A short hash of the files under web/static, for the ?v= in their URLs. Browsers keep such a
    URL for good, so the files are checked on each call: an edited one must get a new URL."""
    files = [(p, p.stat()) for p in sorted((WEB_DIR / "static").rglob("*")) if p.is_file()]
    return _hash_files(tuple((p, s.st_mtime_ns, s.st_size) for p, s in files)) if files else VERSION


@lru_cache(maxsize=4)
def _read_page(path: Path, version: str, _mtime_ns: int, _size: int) -> str:
    return path.read_text(encoding="utf-8").replace("__APP_VERSION__", version)


def web_page(name: str) -> str:
    """A page from web/ with the asset version filled in; read from disk only after a change."""
    path = WEB_DIR / name
    stat = path.stat()
    return _read_page(path, asset_version(), stat.st_mtime_ns, stat.st_size)


class PasswordRequest(BaseModel):
    password: SecretStr
    remember: bool = False


class AuthSettingsRequest(BaseModel):
    action: Literal["enable", "change", "disable"]
    current_password: SecretStr = SecretStr("")
    password: SecretStr = SecretStr("")
    confirm_password: SecretStr = SecretStr("")


class WebAuth:
    COOKIE = "kdm_session"
    SESSION_SECONDS = 30 * 24 * 60 * 60
    MAX_SESSIONS = 128

    def __init__(self, path: Path, public_base_url: str = "", allowed_hosts: str = ""):
        self.origin = DashboardOrigin(public_base_url, allowed_hosts)
        self.path = path
        self.password_hash = ""
        self.sessions: dict[str, float] = {}
        self.lock = asyncio.Lock()
        self.attempts: deque[tuple[float, str]] = deque()
        self.helper_attempts: deque[tuple[float, str]] = deque()
        if path.exists():
            # A damaged file must stop startup, never silently disable protection.
            data = json.loads(path.read_text(encoding="utf-8"))
            self.password_hash = data["password_hash"]
            self.sessions = data["sessions"]
            if (
                data.get("version") != 1
                or not isinstance(self.password_hash, str)
                or (
                    self.password_hash
                    and not re.fullmatch(r"scrypt\$[0-9a-f]{32}\$[0-9a-f]{64}", self.password_hash)
                )
                or not isinstance(self.sessions, dict)
                or len(self.sessions) > self.MAX_SESSIONS
                or any(
                    not re.fullmatch(r"[0-9a-f]{64}", key)
                    or type(expiry) not in (int, float)
                    or not 0 < expiry < float("inf")
                    for key, expiry in self.sessions.items()
                )
                or (not self.password_hash and self.sessions)
            ):
                raise ValueError("Invalid dashboard authentication file")

    @property
    def enabled(self) -> bool:
        return bool(self.password_hash)

    @staticmethod
    def digest(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    @staticmethod
    def hash_password(password: str, salt: str | None = None) -> str:
        salt = salt or secrets.token_hex(16)
        # OWASP's 32 MiB / parallelization 3 scrypt configuration.
        key = hashlib.scrypt(
            password.encode("utf-8", "surrogatepass"),  # half an emoji is legal JSON
            salt=bytes.fromhex(salt),
            n=2**15,
            r=8,
            p=3,
            dklen=32,
            maxmem=64 * 1024 * 1024,
        )
        return f"scrypt${salt}${key.hex()}"

    def authenticated(self, token: str) -> bool:
        return bool(token) and self.sessions.get(self.digest(token), 0) > time.time()

    def allowed(self, token: str) -> bool:
        return not self.enabled or self.authenticated(token)

    def token(self, scope: Scope) -> str:
        return HTTPConnection(scope).cookies.get(self.COOKIE, "")

    def save(self, password_hash: str, sessions: dict[str, float]) -> None:
        """Commit to disk atomically before changing the running policy."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.path, {"version": 1, "password_hash": password_hash, "sessions": sessions})
        self.password_hash, self.sessions = password_hash, sessions

    def keep(self, sessions: dict[str, float]) -> None:
        """Change the sessions only. A disk that refuses the write (full, read-only) must not keep
        the owner out or a logged-out session alive: then they change for this run alone."""
        try:
            self.save(self.password_hash, sessions)
        except OSError as error:
            log.warning("Could not save the dashboard sessions: %s", type(error).__name__)
            self.sessions = sessions

    def limit(self, request: Request, attempts: deque | None = None) -> None:
        """attempts: the bucket; the password login's by default, the helper upload has its own
        so wrong helper codes never lock the owner out."""
        attempts = self.attempts if attempts is None else attempts
        now = time.monotonic()
        peer = request.client.host if request.client else "unknown"
        while attempts and attempts[0][0] <= now - 60:
            attempts.popleft()
        # A global ceiling also bounds memory and concurrent hashing under IP rotation.
        if len(attempts) >= 30 or sum(ip == peer for _, ip in attempts) >= 5:
            raise HTTPException(429, "rate_limited", headers={"Retry-After": "60"})
        attempts.append((now, peer))

    async def verify(self, password: str) -> None:
        if not 1 <= len(password) <= 1024:
            raise HTTPException(401, "invalid_password")
        candidate = await asyncio.to_thread(
            self.hash_password, password, self.password_hash.split("$")[1]
        )
        if not hmac.compare_digest(candidate, self.password_hash):
            raise HTTPException(401, "invalid_password")

    def new_session(self) -> tuple[str, dict[str, float]]:
        token = secrets.token_urlsafe(32)
        sessions = {key: expiry for key, expiry in self.sessions.items() if expiry > time.time()}
        while len(sessions) >= self.MAX_SESSIONS:
            del sessions[min(sessions, key=lambda key: sessions[key])]
        sessions[self.digest(token)] = time.time() + self.SESSION_SECONDS
        return token, sessions

    def response(self, request: Request, token: str = "", remember: bool = False):
        response = JSONResponse(
            {"success": True, "enabled": self.enabled}, headers={"Cache-Control": "no-store"}
        )
        if token:
            response.set_cookie(
                self.COOKIE,
                token,
                httponly=True,
                samesite="strict",
                secure=self.origin.secure_cookie(request),
                path="/",
                max_age=self.SESSION_SECONDS if remember else None,
            )
        else:
            response.delete_cookie(
                self.COOKIE,
                httponly=True,
                samesite="strict",
                secure=self.origin.secure_cookie(request),
                path="/",
            )
        return response


class AuthMiddleware:
    """Guard HTTP and Engine.IO before either application handles the request."""

    PUBLIC = {
        "/login",
        "/healthz",
        "/status.json",  # monitoring: no names, ids or settings (see public_status)
        "/api/auth/status",
        "/api/auth/login",
        "/api/session/helper/upload",  # the one-time code is the credential
        "/static/auth.js",
        "/static/styles.css",
        "/static/favicon.svg",
        "/static/fonts/sofia-sans-semi-condensed-latin.woff2",
    }

    def __init__(self, app: ASGIApp, auth: WebAuth):
        self.app, self.auth = app, auth
        self.host_warned = -math.inf

    def warn_host(self, host: str) -> None:
        now = time.monotonic()
        if now - self.host_warned >= 60:  # anyone can send these: never fill the log with them
            self.host_warned = now
            log.warning(
                "Refused the host name %.100r; set PUBLIC_BASE_URL or ALLOWED_HOSTS to allow it",
                host,
            )

    async def __call__(self, scope: Scope, receive: Receive, send: Send):  # noqa: C901, PLR0911
        if scope["type"] not in ("http", "websocket") or scope.get("kdm_auth_checked"):
            return await self.app(scope, receive, send)
        scope["kdm_auth_checked"] = True
        connection = HTTPConnection(scope)
        path = scope["path"]
        socket = scope["type"] == "websocket" or path.startswith("/socket.io")
        mutation = scope.get("method", "GET") not in ("GET", "HEAD", "OPTIONS")

        async def private_send(message):
            if message["type"] == "http.response.start" and not path.startswith("/static/"):
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"
                ]
                headers.extend(
                    [
                        (b"cache-control", b"no-store"),
                        (b"x-frame-options", b"DENY"),
                        (b"referrer-policy", b"same-origin"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"content-security-policy", CSP),
                    ]
                )
                message["headers"] = headers
            elif message["type"] == "http.response.start":
                # Only frame-ancestors here: a full CSP would break the noVNC modules.
                set_by_us = (
                    b"x-content-type-options",
                    b"x-frame-options",
                    b"content-security-policy",
                )
                message["headers"] = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() not in set_by_us
                ] + [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"content-security-policy", b"frame-ancestors 'none'"),
                ]
            await send(message)

        origin = connection.headers.get("origin")
        unsafe_origin = origin is not None and origin != self.auth.origin.expected(connection)
        if path != "/healthz" and not self.auth.origin.host_allowed(connection):
            self.warn_host(connection.headers.get("host", ""))
            return await self.reject(scope, receive, private_send, 400, "forbidden")
        forbidden = (mutation or socket) and (
            unsafe_origin
            or connection.headers.get("sec-fetch-site") == "cross-site"
            or (mutation and not socket and connection.headers.get("x-kdm-request") != "1")
        )
        if forbidden:
            return await self.reject(scope, receive, private_send, 403, "forbidden")
        if path not in self.PUBLIC and not self.auth.allowed(self.auth.token(scope)):
            if path == "/" and scope["type"] == "http":
                return await RedirectResponse(
                    "/login", status_code=303, headers={"Cache-Control": "no-store"}
                )(scope, receive, private_send)
            return await self.reject(scope, receive, private_send, 401, "authentication_required")
        # Bound auth payloads before Pydantic parses them; do not echo submitted secrets.
        if mutation and path.startswith(("/api/auth/", "/api/session/")):
            limit = 16384 if path.startswith("/api/auth/") else 65536
            body = b""
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body += message.get("body", b"")
                if len(body) > limit:
                    return await self.reject(scope, receive, private_send, 413, "invalid_request")
                if not message.get("more_body"):
                    break

            async def buffered_receive():
                return {"type": "http.request", "body": body, "more_body": False}

            receive = buffered_receive

        await self.app(scope, receive, private_send)

    @staticmethod
    async def reject(scope, receive, send, status, detail):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        else:
            await JSONResponse(
                {"detail": detail}, status_code=status, headers={"Cache-Control": "no-store"}
            )(scope, receive, send)


class AuthSocketServer(socketio.AsyncServer):
    """Recheck sessions for broadcasts and events, including already open sockets."""

    def __init__(self, auth: WebAuth):
        super().__init__(
            async_mode="asgi", cors_allowed_origins=[], logger=False, engineio_logger=False
        )
        self.auth = auth
        self.tokens: dict[str, str] = {}
        self.expirations: dict[str, asyncio.TimerHandle] = {}

    def register(self, sid: str, scope: Scope) -> bool:
        self.forget(sid)
        token = self.auth.token(scope)
        if not self.auth.allowed(token):
            return False
        self.tokens[sid] = token
        if self.auth.enabled:
            delay = max(0, self.auth.sessions[self.auth.digest(token)] - time.time())
            self.expirations[sid] = asyncio.get_running_loop().call_later(
                delay, lambda: asyncio.create_task(self.disconnect(sid))
            )
        return True

    def forget(self, sid: str) -> None:
        self.tokens.pop(sid, None)
        timer = self.expirations.pop(sid, None)
        if timer:
            timer.cancel()

    async def authorize(self, sid: str) -> bool:
        if sid in self.tokens and self.auth.allowed(self.tokens[sid]):
            return True
        await self.disconnect(sid)
        self.forget(sid)  # the disconnect event fires only for a sid Socket.IO still knows
        return False

    async def prune(self) -> None:
        # Socket.IO creates a provisional room before running its connect handler.
        # Include those participants so a rejected handshake cannot receive a broadcast.
        participants = {sid for sid, _ in self.manager.get_participants("/", None)}
        for sid in participants | self.tokens.keys():
            await self.authorize(sid)

    async def emit(self, event, data=None, *args, **kwargs):
        await self.prune()
        return await super().emit(event, data, *args, **kwargs)


class AuthAPI:
    def __init__(self, auth: WebAuth, sio: AuthSocketServer, on_password: Callable[[], None]):
        self.auth, self.sio, self.on_password = auth, sio, on_password
        self.router = APIRouter()
        self.router.add_api_route("/login", self.page, methods=["GET"])
        self.router.add_api_route("/healthz", self.health, methods=["GET"])
        self.router.add_api_route("/api/auth/status", self.status, methods=["GET"])
        self.router.add_api_route("/api/auth/login", self.login, methods=["POST"])
        self.router.add_api_route("/api/auth/logout", self.logout, methods=["POST"])
        self.router.add_api_route("/api/auth/settings", self.configure, methods=["POST"])

    async def health(self):
        return {"status": "ok"}

    async def page(self, request: Request):
        if self.auth.allowed(self.auth.token(request.scope)):
            return RedirectResponse("/", status_code=303)
        return HTMLResponse(web_page("login.html"))

    async def status(self, request: Request):
        return {
            "enabled": self.auth.enabled,
            "authenticated": self.auth.allowed(self.auth.token(request.scope)),
            "translations": AUTH_TEXT,
        }

    async def login(self, data: PasswordRequest, request: Request):
        self.auth.limit(request)
        async with self.auth.lock:
            if not self.auth.enabled:
                raise HTTPException(409, "auth_changed")
            await self.auth.verify(data.password.get_secret_value())
            token, sessions = self.auth.new_session()
            # A successful login rotates this browser's previous session.
            sessions.pop(self.auth.digest(self.auth.token(request.scope)), None)
            self.auth.keep(sessions)
            await self.sio.prune()
            return self.auth.response(request, token, data.remember)

    async def logout(self, request: Request):
        async with self.auth.lock:
            sessions = self.auth.sessions.copy()
            sessions.pop(self.auth.digest(self.auth.token(request.scope)), None)
            self.auth.keep(sessions)
            await self.sio.prune()
            return self.auth.response(request)

    async def configure(self, data: AuthSettingsRequest, request: Request):
        self.auth.limit(request)
        async with self.auth.lock:
            if (data.action == "enable") == self.auth.enabled:
                raise HTTPException(409, "auth_changed")
            # Recheck after acquiring the lock: another request may have revoked us.
            if not self.auth.allowed(self.auth.token(request.scope)):
                raise HTTPException(401, "authentication_required")
            if self.auth.enabled:
                await self.auth.verify(data.current_password.get_secret_value())
            if data.action == "disable":
                self.auth.save("", {})
                # Drop old connections even though the app is now public.
                for sid in list(self.sio.tokens):
                    await self.sio.disconnect(sid)
                    self.sio.forget(sid)
                return self.auth.response(request)
            password = data.password.get_secret_value()
            if not 8 <= len(password) <= 1024:
                raise HTTPException(400, "password_length")
            if password != data.confirm_password.get_secret_value():
                raise HTTPException(400, "password_mismatch")
            hashed = await asyncio.to_thread(self.auth.hash_password, password)
            token = secrets.token_urlsafe(32)
            self.auth.save(
                hashed, {self.auth.digest(token): time.time() + self.auth.SESSION_SECONDS}
            )
            await self.sio.prune()
            self.on_password()
            return self.auth.response(request, token)
