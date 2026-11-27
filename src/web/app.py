# Ported from rangermix/TwitchDropsMiner (MIT), src/web/session_api.py at c04eabc.
# VNC bridge only.
import asyncio
import hashlib
import hmac
import re
import secrets
import time
from contextlib import suppress
from datetime import UTC, datetime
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
from starlette.websockets import WebSocketDisconnect

from src.auth.session import SessionError, chromium_refuses, is_kick_domain, session_token
from src.config import MAX_GAME_ID, MAX_PAUSE, parse_channel
from src.discord import EVENTS, valid_mention, valid_url
from src.kick.http import AuthError, KickError
from src.web import auth as auth_module
from src.web.auth import AuthAPI, AuthMiddleware, AuthSocketServer, WebAuth
from src.web.diagnostics import diagnostics, filename, public_status
from src.web.state import LogBuffer, followed_rows, snapshot


NOVNC_DIR = Path("/usr/share/novnc")
MAX_VIEWERS = 4
MAX_INPUT_BYTES = 65536
DISCORD_TEST_EVERY = 5.0  # seconds between two test messages
# Laravel Sanctum token as Kick sets it: <id>|<alphanumerics>. The strict form also keeps
# CR/LF and other characters out of the Authorization header.
TOKEN_FORMAT = re.compile(r"[0-9]+\|[A-Za-z0-9]+")
MAX_TOKEN_LENGTH = 512


def valid_token(token: str | None) -> bool:
    return (
        token is not None and len(token) <= MAX_TOKEN_LENGTH and bool(TOKEN_FORMAT.fullmatch(token))
    )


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
    until: str

    @model_validator(mode="after")
    def in_range(self):
        try:
            when = datetime.fromisoformat(self.until)
        except ValueError:
            raise ValueError("not a time") from None
        if when.tzinfo is None:
            raise ValueError("offset required")
        if not datetime.now(UTC) < when <= datetime.now(UTC) + MAX_PAUSE:
            raise ValueError("out of range")
        return self


def failure(error: SessionError) -> HTTPException:
    return HTTPException(
        409 if error.code == "BROWSER_STATE" else 503, "session_" + error.code.lower()
    )


class NoCacheStaticFiles(StaticFiles):
    """Browsers revalidate (ETag) on each load, so a new deploy shows at once."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(miner, login, auth: WebAuth, logs: LogBuffer):  # noqa: C901, PLR0915
    app = FastAPI(title="KickDropFarmer", version=auth_module.VERSION)
    sio = AuthSocketServer(auth)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, _exc):
        # The default 422 body echoes the submitted input, which can be the password.
        return JSONResponse({"detail": "invalid_request"}, status_code=422)

    app.include_router(AuthAPI(auth, sio).router)
    pending: asyncio.Task | None = None
    started = time.monotonic()
    viewers = 0
    discord_test_at: float | None = None  # start of the last test; None while none ran
    discord_testing = False
    helper: tuple[bytes, float] | None = None  # sha256 of the code, monotonic expiry
    helper_issued = 0  # codes made so far: a 503 puts a code back only if none came after it

    async def push():
        nonlocal pending
        await asyncio.sleep(0.5)
        pending = None
        await sio.emit("state", snapshot(miner, login, logs))

    def changed():
        # One emit per 0.5 s: the first change arms the timer, later ones ride along.
        nonlocal pending
        if pending is None:
            pending = asyncio.get_running_loop().create_task(push())

    miner.on_change = login.on_change = logs.on_change = changed

    @sio.event
    async def connect(sid, environ):
        if not sio.register(sid, environ["asgi.scope"]):
            return False
        await sio.emit("state", snapshot(miner, login, logs), to=sid)

    @sio.event
    async def disconnect(sid):
        sio.forget(sid)

    def need_password():
        # No password means anyone on the network could drive the signed-in browser.
        if not auth.enabled:
            raise HTTPException(403, "password_required")

    @app.get("/")
    async def index():
        path = auth_module.WEB_DIR / "index.html"
        if not path.exists():
            return HTMLResponse("Web interface files not found.", status_code=503)
        return HTMLResponse(
            path.read_text(encoding="utf-8").replace("__APP_VERSION__", auth_module.VERSION)
        )

    @app.get("/api/state")
    async def state():
        return snapshot(miner, login, logs)

    @app.get("/api/followed")
    async def followed_list():
        return followed_rows(miner)  # cached lists only: no Kick request

    @app.get("/api/history")
    async def history():
        return {"claims": miner.claims}

    @app.get("/api/diagnostics")
    async def diagnostics_download():
        return Response(
            diagnostics(miner, logs),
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
        miner.start()
        return {"success": True}

    @app.post("/api/miner/stop")
    async def stop():
        miner.stop()
        return {"success": True}

    @app.post("/api/miner/pause")
    async def pause(data: PauseRequest):
        if not miner.settings.mining_enabled:
            return JSONResponse({"error": "mining_stopped"}, status_code=409)
        miner.pause(datetime.fromisoformat(data.until))
        return {"success": True}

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
        miner.set_mining(
            [g.model_dump() for g in data.game_order],
            data.unlisted,
            data.order,
            data.mine_unlinked,
        )
        return {"success": True}

    @app.post("/api/settings/cases")
    async def cases_settings(data: SwitchRequest):
        miner.set_open_cases(data.enabled)
        return {"success": True}

    @app.post("/api/settings/session-check")
    async def session_check_settings(data: SwitchRequest):
        miner.set_session_check(data.enabled)
        return {"success": True}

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
        miner.set_discord(url or None, data.events, data.remove, mention)
        return {"success": True}

    @app.post("/api/discord/test")
    async def discord_test():
        if not miner.settings.discord_url:
            raise HTTPException(409, "no_webhook")
        # No await between the check and the claim, so concurrent requests cannot both pass.
        nonlocal discord_test_at, discord_testing
        now = time.monotonic()
        if discord_testing or (
            discord_test_at is not None and now - discord_test_at < DISCORD_TEST_EVERY
        ):
            raise HTTPException(429, "too_soon")
        discord_testing, discord_test_at = True, now
        try:
            return await miner.discord.test()
        finally:
            discord_testing = False

    @app.post("/api/settings/blocked")
    async def blocked_settings(data: BlockedRequest):
        miner.set_blocked(data.channels)
        return {"success": True}

    @app.post("/api/settings/idle-watch")
    async def idle_watch_settings(data: SwitchRequest):
        miner.set_idle_watch(data.enabled)
        return {"success": True}

    @app.post("/api/settings/idle")
    async def idle_settings(data: IdleChannelsRequest):
        miner.set_idle_channels(data.channels)
        return {"success": True}

    @app.post("/api/settings/ignored")
    async def ignored_settings(data: IgnoredRequest):
        miner.set_ignored(data.rewards)
        return {"success": True}

    @app.post("/api/campaigns/{campaign_id}")
    async def toggle(campaign_id: str, data: CampaignRequest):
        slug = ""
        if data.channel and (slug := parse_channel(data.channel)) is None:
            raise HTTPException(422, "invalid_channel")
        try:
            if data.enabled is not None:
                miner.set_enabled(campaign_id, data.enabled)
            if data.preferred is not None:
                miner.set_preferred(campaign_id, data.preferred)
            if data.channel is not None:
                miner.set_channel(campaign_id, slug)
        except KeyError:
            raise HTTPException(404, "unknown_campaign") from None
        return {"success": True}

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
        helper = (hashlib.sha256(code.encode()).digest(), time.monotonic() + HELPER_LIFE)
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
    async def viewer(websocket: WebSocket):  # noqa: C901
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
        viewers += 1
        writer = None
        tasks: list[asyncio.Task] = []

        def allowed() -> bool:
            return (
                auth.allowed(token)
                and login.attempt == attempt
                and login.state == "sign_in"
                and login.desktop is not None
            )

        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            await websocket.accept()

            async def browser_output():
                while allowed():
                    data = await reader.read(65536)
                    if not data or not allowed():
                        return
                    await websocket.send_bytes(data)

            async def browser_input():
                while allowed():
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    data = message.get("bytes")
                    if not isinstance(data, bytes) or len(data) > MAX_INPUT_BYTES or not allowed():
                        return
                    writer.write(data)
                    await writer.drain()

            async def authorization():
                while allowed():
                    await asyncio.sleep(0.25)

            tasks = [
                asyncio.create_task(worker())
                for worker in (browser_output, browser_input, authorization)
            ]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (OSError, RuntimeError, WebSocketDisconnect):
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if writer is not None:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
            viewers -= 1
            with suppress(RuntimeError, OSError, WebSocketDisconnect):
                await websocket.close(code=1008)

    if NOVNC_DIR.exists():
        app.mount("/static/novnc", NoCacheStaticFiles(directory=NOVNC_DIR), name="novnc")
    if (auth_module.WEB_DIR / "static").exists():
        app.mount(
            "/static", NoCacheStaticFiles(directory=auth_module.WEB_DIR / "static"), name="static"
        )

    return AuthMiddleware(socketio.ASGIApp(sio, app), auth)
