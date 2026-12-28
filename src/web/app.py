# Ported from rangermix/TwitchDropsMiner (MIT), src/web/session_api.py at c04eabc.
# VNC bridge only.
import asyncio
import hashlib
import hmac
import logging
import math
import secrets
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import unquote

import socketio
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import (
    BaseModel,
    Field,
    StrictBool,
    StringConstraints,
    model_validator,
)
from starlette.datastructures import QueryParams
from starlette.middleware.gzip import GZipMiddleware
from starlette.websockets import WebSocketDisconnect

from src.auth.session import (
    SessionError,
    chromium_refuses,
    is_kick_domain,
    session_token,
    valid_token,
)
from src.config import MAX_GAME_ID, MAX_PAUSE, parse_channel
from src.discord import EVENTS, valid_mention, valid_url
from src.kick.http import AuthError, KickError
from src.web import auth as auth_module
from src.web.auth import AuthAPI, AuthMiddleware, AuthSocketServer, WebAuth
from src.web.diagnostics import diagnostics, filename, public_status
from src.web.state import LogBuffer, followed_rows, snapshot


log = logging.getLogger(__name__)

NOVNC_DIR = Path("/usr/share/novnc")
MAX_VIEWERS = 4
MAX_INPUT_BYTES = 65536
PUSH_EVERY = 0.5  # seconds a change waits, so a burst becomes one push
DISCORD_TEST_EVERY = 5.0  # seconds between two test messages
TOKEN_EVERY = 5.0  # seconds between two pasted tokens, each one a Kick request
DIAGNOSTICS_EVERY = 5.0  # seconds between two downloads
# Seconds the noVNC bridge waits at most. A browser or desktop that stopped reading blocks a write
# for good, and with it the shutdown.
VNC_CONNECT, VNC_SEND, VNC_DRAIN, VNC_CLOSE = 5.0, 15.0, 5.0, 2.0


HELPER_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
HELPER_LIFE = 1200  # seconds a helper code stays valid; the helper waits 15 minutes by default
MAX_RAW_TOKEN_LENGTH = 2048  # a 512-character token with %7C encoding and surrounding whitespace


class TokenRequest(BaseModel):
    token: str


class HelperCookie(BaseModel):
    name: str = Field(min_length=1, max_length=256)
    value: str = Field(max_length=4096)
    domain: str = Field(max_length=253)
    path: str = Field("/", max_length=512)
    expires: float | None = Field(None, allow_inf_nan=False)
    secure: StrictBool | None = None
    httpOnly: StrictBool | None = None  # noqa: N815 (CDP field name)
    sameSite: Literal["Strict", "Lax", "None"] | None = None  # noqa: N815

    @model_validator(mode="after")
    def kick_only(self):
        domain = self.domain.lower()
        if not is_kick_domain(domain):
            raise ValueError("foreign domain")
        if chromium_refuses(self.model_dump()):  # the renewal could never seed it
            raise ValueError("cookie Chromium refuses")
        return self


class HelperUpload(BaseModel):
    code: str = Field(max_length=20)
    cookies: list[HelperCookie] = Field(max_length=100)


class CampaignRequest(BaseModel):
    enabled: bool | None = None
    preferred: bool | None = None
    channel: str | None = Field(None, max_length=200)

    @model_validator(mode="after")
    def need_one(self):
        if self.enabled is None and self.preferred is None and self.channel is None:
            raise ValueError("enabled, preferred or channel required")
        return self


class GameItem(BaseModel):
    id: Annotated[
        int, Field(strict=True, ge=0, le=MAX_GAME_ID)
    ]  # a JSON number the browser keeps exact
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class MiningRequest(BaseModel):
    game_order: list[GameItem] = Field(max_length=200)
    unlisted: Literal["mine", "skip"]
    order: Literal["priority", "ending_soonest"]
    mine_unlinked: StrictBool

    @model_validator(mode="after")
    def unique_ids(self):
        if len({g.id for g in self.game_order}) != len(self.game_order):
            raise ValueError("duplicate game")
        return self


class SwitchRequest(BaseModel):
    enabled: StrictBool


class DiscordRequest(BaseModel):
    url: str | None = Field(None, max_length=2048)
    events: dict[Literal[tuple(EVENTS)], StrictBool] | None = None
    remove: bool = False
    mention: str | None = Field(None, max_length=64)  # None keeps it, "" clears it


class BlockedRequest(BaseModel):
    channels: list[Annotated[str, StringConstraints(pattern=r"^[a-z0-9_-]{1,50}$")]] = Field(
        max_length=200
    )

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.channels)) != len(self.channels):
            raise ValueError("duplicate channel")
        return self


class IdleChannelsRequest(BlockedRequest):
    channels: list[Annotated[str, StringConstraints(pattern=r"^[a-z0-9_-]{1,50}$")]] = Field(
        max_length=50
    )


class IgnoredRequest(BaseModel):
    rewards: list[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    ] = Field(max_length=200)

    @model_validator(mode="after")
    def unique(self):
        if len({r.lower() for r in self.rewards}) != len(self.rewards):
            raise ValueError("duplicate reward")
        return self


class PauseRequest(BaseModel):
    """Exactly one of: a time with its offset, or a length that counts on the server's clock."""

    until: str | None = None
    duration: Literal["10m", "1h", "tomorrow"] | None = None
    minutes: int | None = Field(None, strict=True, ge=1, le=1440)

    @model_validator(mode="after")
    def in_range(self):
        if [self.until, self.duration, self.minutes].count(None) != 2:
            raise ValueError("one of until, duration and minutes required")
        if self.until is None:
            return self
        try:
            when = datetime.fromisoformat(self.until)
        except ValueError:
            raise ValueError("not a time") from None
        if when.tzinfo is None:
            raise ValueError("offset required")
        if not datetime.now(UTC) < when <= datetime.now(UTC) + MAX_PAUSE:
            raise ValueError("out of range")
        return self

    def end(self) -> datetime:
        if self.until is not None:
            return datetime.fromisoformat(self.until)
        if self.duration == "tomorrow":  # the next midnight in the server's time zone (TZ)
            tomorrow = datetime.now() + timedelta(days=1)
            return tomorrow.replace(hour=0, minute=0, second=0, microsecond=0).astimezone()
        minutes = self.minutes or {"10m": 10, "1h": 60}[self.duration]
        return datetime.now(UTC) + timedelta(minutes=minutes)


def failure(error: SessionError) -> HTTPException:
    return HTTPException(
        409 if error.code == "BROWSER_STATE" else 503, "session_" + error.code.lower()
    )


class Assets(StaticFiles):
    """web/static: a URL with the current version never changes, so browsers keep it. Without it
    they revalidate (ETag) on each load, so a new deploy shows at once."""

    def cache_control(self, scope) -> str:
        current = QueryParams(scope["query_string"]).get("v") == auth_module.asset_version()
        return "public, max-age=31536000, immutable" if current else "no-cache"

    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = self.cache_control(scope)
        # The Python of the image does not know this type.
        if str(full_path).endswith(".woff2"):
            response.headers["Content-Type"] = "font/woff2"
        return response


class NoVNCFiles(Assets):
    def cache_control(self, scope) -> str:
        return "public, max-age=86400"  # an Alpine package, not part of the asset version


async def to_browser(
    reader: asyncio.StreamReader, websocket: WebSocket, allowed: Callable[[], bool]
) -> None:
    while allowed():
        data = await reader.read(65536)
        if not data or not allowed():
            return
        await asyncio.wait_for(websocket.send_bytes(data), VNC_SEND)


async def to_desktop(
    websocket: WebSocket, writer: asyncio.StreamWriter, allowed: Callable[[], bool]
) -> None:
    while allowed():
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return
        data = message.get("bytes")
        if not isinstance(data, bytes) or len(data) > MAX_INPUT_BYTES or not allowed():
            return
        writer.write(data)
        await asyncio.wait_for(writer.drain(), VNC_DRAIN)


async def bridge(websocket: WebSocket, port: int, allowed: Callable[[], bool]) -> None:
    """Connect the browser to x11vnc until one of them ends or allowed() turns False."""
    writer = None
    tasks: list[asyncio.Task] = []

    async def authorization():
        while allowed():
            await asyncio.sleep(0.25)

    try:
        # asyncio sets TCP_NODELAY on its TCP sockets.
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port), VNC_CONNECT
        )
        await websocket.accept()
        workers = (
            to_browser(reader, websocket, allowed),
            to_desktop(websocket, writer, allowed),
            authorization(),
        )
        tasks = [asyncio.create_task(worker) for worker in workers]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except (OSError, RuntimeError, WebSocketDisconnect):  # a timeout is an OSError
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if writer is not None:
            writer.close()
            with suppress(OSError):
                await asyncio.wait_for(writer.wait_closed(), VNC_CLOSE)
            writer.transport.abort()  # input that x11vnc does not read would keep it open
        with suppress(RuntimeError, OSError, WebSocketDisconnect):
            await asyncio.wait_for(websocket.close(code=1008), VNC_CLOSE)


def create_app(  # noqa: C901, PLR0915
    miner, login, auth: WebAuth, logs: LogBuffer, shutting_down: asyncio.Event | None = None
):
    # No API docs: the CSP blocks the scripts of those pages.
    app = FastAPI(
        title="KickDropFarmer",
        version=auth_module.VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    sio = AuthSocketServer(auth)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, _exc):
        # The default 422 body echoes the submitted input, which can be the password.
        return JSONResponse({"detail": "invalid_request"}, status_code=422)

    def password_set():
        # LoginFlow starts no browser without a password, and a waiting miner asks only once.
        if miner.state == "needs_login":
            login.request_login()

    app.include_router(AuthAPI(auth, sio, password_set).router)
    shutting_down = shutting_down or asyncio.Event()
    pending: asyncio.Task | None = None
    full = False  # the pending push sends the whole state, not only the new log lines
    started = time.monotonic()
    viewers = 0
    running: set[str] = set()  # for limited(): what runs now, and when each last started
    last_start: dict[str, float] = {}
    # sha256 of the code, monotonic expiry, hash of the password it was made under
    helper: tuple[bytes, float, str] | None = None
    helper_issued = 0  # codes made so far: a 503 puts a code back only if none came after it

    async def push():
        nonlocal pending, full
        await asyncio.sleep(PUSH_EVERY)
        whole, pending, full = full, None, False
        if not sio.tokens:
            return
        lines = [logs.fresh.popleft() for _ in range(len(logs.fresh))]
        if whole:
            await sio.emit("state", snapshot(miner, login, logs))
        else:
            await sio.emit("logs", {"lines": lines})

    def changed(log_only: bool = False):
        # One push per PUSH_EVERY: the first change arms the timer, later ones ride along.
        nonlocal pending, full
        if not sio.tokens:
            return  # a browser gets the whole state when it connects
        full = full or not log_only
        if pending is None:
            with suppress(RuntimeError):  # no loop in this thread: the next change takes it along
                pending = asyncio.get_running_loop().create_task(push())

    miner.on_change = login.on_change = changed
    # `logs` only adds lines. No new one means the log was cleared, which needs the whole state.
    logs.on_change = lambda: changed(log_only=bool(logs.fresh))

    def state_for_one() -> dict:
        """The state outside a push. It holds the fresh log lines, so no push may add them again."""
        nonlocal full
        if pending is None:
            logs.fresh.clear()
        else:
            full = True
        return snapshot(miner, login, logs)

    @sio.event
    async def connect(sid, environ):
        if not sio.register(sid, environ["asgi.scope"]):
            return False
        await sio.emit("state", state_for_one(), to=sid)

    @sio.event
    async def disconnect(sid):
        sio.forget(sid)

    @contextmanager
    def limited(name: str, every: float):
        """One run of `name` at a time, and `every` seconds between two starts; else 429."""
        now = time.monotonic()
        if name in running or now - last_start.get(name, -math.inf) < every:
            raise HTTPException(429, "too_soon")
        # No await between the check and the claim, so concurrent requests cannot both pass.
        running.add(name)
        last_start[name] = now
        try:
            yield
        finally:
            running.discard(name)

    def need_password():
        # No password means anyone on the network could drive the signed-in browser.
        if not auth.enabled:
            raise HTTPException(403, "password_required")

    def save(change: Callable, *args) -> dict:
        """Make a settings change. `rev` tells the page which state holds it already."""
        try:
            change(*args)
        except OSError as error:  # the miner has put the old values back
            log.error("Could not save settings: %s", type(error).__name__)
            raise HTTPException(500, "settings_save_failed") from None
        return {"success": True, "rev": getattr(miner, "settings_rev", 0)}

    @app.get("/")
    async def index():
        try:
            return HTMLResponse(auth_module.web_page("index.html"))
        except FileNotFoundError:
            return HTMLResponse("Web interface files not found.", status_code=503)

    @app.get("/api/state")
    async def state():
        return state_for_one()

    @app.get("/api/followed")
    async def followed_list():
        return followed_rows(miner)  # cached lists only: no Kick request

    @app.get("/api/history")
    async def history():
        return {"claims": miner.claims}

    @app.get("/api/diagnostics")
    async def diagnostics_download():
        with limited("diagnostics", DIAGNOSTICS_EVERY):
            text = diagnostics(miner, logs)
        return Response(
            text,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename()}"'},
        )

    @app.get("/status.json")
    async def status_json():
        return public_status(miner, time.monotonic() - started)

    @app.post("/api/logs/clear")
    async def clear_logs():
        logs.clear()
        return {"success": True}

    @app.post("/api/miner/start")
    async def start():
        return save(miner.start)

    @app.post("/api/miner/stop")
    async def stop():
        return save(miner.stop)

    @app.post("/api/miner/pause")
    async def pause(data: PauseRequest):
        if not miner.settings.mining_enabled:
            return JSONResponse({"error": "mining_stopped"}, status_code=409)
        return save(miner.pause, data.end())

    @app.post("/api/campaigns/reload")
    async def reload_campaigns():
        wait = miner.reload()
        if wait:
            return JSONResponse(
                {"retry_after": wait}, status_code=429, headers={"Retry-After": str(wait)}
            )
        return {"success": True}

    @app.post("/api/settings/mining")
    async def mining_settings(data: MiningRequest):
        return save(
            miner.set_mining,
            [g.model_dump() for g in data.game_order],
            data.unlisted,
            data.order,
            data.mine_unlinked,
        )

    @app.post("/api/settings/cases")
    async def cases_settings(data: SwitchRequest):
        return save(miner.set_open_cases, data.enabled)

    @app.post("/api/settings/session-check")
    async def session_check_settings(data: SwitchRequest):
        return save(miner.set_session_check, data.enabled)

    @app.post("/api/settings/discord")
    async def discord_settings(data: DiscordRequest):
        url = (data.url or "").strip()
        if url and valid_url(url) is None:
            raise HTTPException(422, "invalid_webhook")  # never echo what was submitted
        mention = None if data.mention is None else data.mention.strip()
        if mention:
            mention = valid_mention(mention)  # a copied <@id> is stored as the bare id
            if mention is None:
                raise HTTPException(400, "invalid_mention")  # never echo what was submitted
        answer = save(miner.set_discord, url or None, data.events, data.remove, mention)
        # tests/test_discord.py pins the answer for a miner that has no revisions.
        return answer if hasattr(miner, "settings_rev") else {"success": True}

    @app.post("/api/discord/test")
    async def discord_test():
        if not miner.settings.discord_url:
            raise HTTPException(409, "no_webhook")
        with limited("discord", DISCORD_TEST_EVERY):
            return await miner.discord.test()

    @app.post("/api/settings/blocked")
    async def blocked_settings(data: BlockedRequest):
        return save(miner.set_blocked, data.channels)

    @app.post("/api/settings/idle-watch")
    async def idle_watch_settings(data: SwitchRequest):
        return save(miner.set_idle_watch, data.enabled)

    @app.post("/api/settings/idle")
    async def idle_settings(data: IdleChannelsRequest):
        return save(miner.set_idle_channels, data.channels)

    @app.post("/api/settings/ignored")
    async def ignored_settings(data: IgnoredRequest):
        return save(miner.set_ignored, data.rewards)

    def change_campaign(campaign_id: str, data: CampaignRequest, channel: str | None):
        if hasattr(miner, "update_campaign"):  # one save: all of it or nothing
            miner.update_campaign(
                campaign_id, enabled=data.enabled, preferred=data.preferred, channel=channel
            )
            return
        if data.enabled is not None:
            miner.set_enabled(campaign_id, data.enabled)
        if data.preferred is not None:
            miner.set_preferred(campaign_id, data.preferred)
        if channel is not None:
            miner.set_channel(campaign_id, channel)

    @app.post("/api/campaigns/{campaign_id}")
    async def toggle(campaign_id: str, data: CampaignRequest):
        channel = data.channel  # None keeps the pick, "" clears it
        if channel and (channel := parse_channel(channel)) is None:
            raise HTTPException(422, "invalid_channel")
        try:
            return save(change_campaign, campaign_id, data, channel)
        except KeyError:
            raise HTTPException(404, "unknown_campaign") from None

    @app.post("/api/session/finish")
    async def finish():
        need_password()
        try:
            await login.finish()
            return login.status()
        except SessionError as error:
            raise failure(error) from None

    @app.post("/api/session/token")
    async def paste_token(data: TokenRequest):
        need_password()
        if len(data.token) > MAX_RAW_TOKEN_LENGTH:
            raise HTTPException(400, "session_token_invalid")
        token = unquote(data.token.strip())
        if not valid_token(token):
            raise HTTPException(400, "session_token_invalid")
        cookies = [{"name": "session_token", "value": token, "domain": ".kick.com", "path": "/"}]
        try:
            with limited("token", TOKEN_EVERY):
                await miner.accept_cookies(cookies)
        except AuthError:
            raise HTTPException(400, "session_token_rejected") from None
        except KickError:
            raise HTTPException(503, "kick_unavailable") from None
        await login.cancel()
        return login.status()

    @app.post("/api/session/helper")
    async def helper_code():
        need_password()
        nonlocal helper, helper_issued
        code = "".join(secrets.choice(HELPER_ALPHABET) for _ in range(8))
        digest = hashlib.sha256(code.encode()).digest()
        helper = (digest, time.monotonic() + HELPER_LIFE, auth.password_hash)
        helper_issued += 1
        return {"code": f"{code[:4]}-{code[4:]}", "expires_in": HELPER_LIFE}

    def helper_limit(request: Request):
        auth.limit(request, auth.helper_attempts)

    @app.post("/api/session/helper/upload", dependencies=[Depends(helper_limit)])
    async def helper_upload(data: HelperUpload):
        nonlocal helper
        sent = hashlib.sha256(
            "".join(c for c in data.code.upper() if c.isalnum()).encode()
        ).digest()
        if (
            helper is None
            or time.monotonic() > helper[1]
            or auth.password_hash != helper[2]  # changed or removed since: the code is revoked too
            or not hmac.compare_digest(sent, helper[0])
        ):
            raise HTTPException(401, "helper_code_invalid")
        issued, helper = helper, None  # consumed; a wrong guess leaves the real code alone
        count = helper_issued
        cookies = [c.model_dump(exclude_none=True) for c in data.cookies]
        token = session_token(cookies)
        if not valid_token(token):
            raise HTTPException(400, "session_token_invalid")
        try:
            await miner.accept_cookies(cookies)
        except AuthError:
            raise HTTPException(400, "session_token_rejected") from None
        except KickError:
            if helper_issued == count:  # Kick was down: the helper may retry with the same code
                helper = issued  # until it expires; a code issued meanwhile wins, used or not
            raise HTTPException(503, "kick_unavailable") from None
        await login.cancel()
        return {"success": True}

    @app.post("/api/session/retry")
    async def retry():
        need_password()
        try:
            await login.retry()
            return login.status()
        except SessionError as error:
            raise failure(error) from None

    @app.post("/api/session/logout")
    async def logout():
        await miner.logout()
        return login.status()

    @app.websocket("/api/session/vnc")
    async def viewer(websocket: WebSocket):
        nonlocal viewers
        if not auth.enabled:
            await websocket.close(code=1008)
            return
        token = auth.token(websocket.scope)
        if (
            websocket.headers.get("origin") != auth.origin.expected(websocket)
            or websocket.headers.get("sec-fetch-site") == "cross-site"
            or not auth.allowed(token)
            or viewers >= MAX_VIEWERS
        ):
            await websocket.close(code=1008)
            return
        if login.state != "sign_in" or login.desktop is None:
            await websocket.close(code=1008)
            return
        attempt, port = login.attempt, login.desktop.port

        def allowed() -> bool:
            return (
                not shutting_down.is_set()
                and auth.enabled
                and auth.allowed(token)
                and login.attempt == attempt
                and login.state == "sign_in"
                and login.desktop is not None
            )

        viewers += 1
        try:
            await bridge(websocket, port, allowed)
        finally:
            viewers -= 1  # no await first: a cancel during the cleanup would keep the slot taken

    if NOVNC_DIR.exists():
        app.mount("/static/novnc", NoVNCFiles(directory=NOVNC_DIR), name="novnc")
    if (auth_module.WEB_DIR / "static").exists():
        app.mount("/static", Assets(directory=auth_module.WEB_DIR / "static"), name="static")

    return AuthMiddleware(socketio.ASGIApp(sio, app), auth)
