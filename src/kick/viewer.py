import asyncio
import json
import logging
import re
import time
from collections.abc import Callable

from curl_cffi import CurlError, CurlWsFlag
from curl_cffi.requests import AsyncSession

from src.kick.models import ChannelInfo


log = logging.getLogger(__name__)
VIEWER_WS_URL = "wss://websockets.kick.com/viewer/v1/connect"  # from GrubDrops wswatch.go
HANDSHAKE_EVERY = 12  # from GrubDrops wswatch.go
WATCH_EVERY = 60  # from GrubDrops wswatch.go
BACKOFF_START = 5  # our choice: GrubDrops retries after 2-5 s; we double from 5 s
BACKOFF_MAX = 300  # our choice: five minutes
# our choice: five ping intervals; Kick answers each ping with a pong, so a
# connection that has sent frames and then goes this long without one is dead.
SILENCE_TIMEOUT = 60
_frame_types_logged: set[str] = set()  # once per process: what Kick sends is not known yet


class SilentConnection(Exception):
    pass


def handshake_frame(channel_id: int) -> str:
    return json.dumps({"type": "channel_handshake", "data": {"message": {"channelId": channel_id}}})


def frame_type(data: bytes, flags: int) -> str:
    """The `type` of a server frame, never its contents (a frame may carry a token)."""
    try:
        message = json.loads(data)
    except (ValueError, RecursionError):
        message = None
    if isinstance(message, dict) and isinstance(message.get("type"), str):
        kind = message["type"][:40]
        # Plain names only: a newline or escape code from Kick must not forge a log line.
        return kind if re.fullmatch(r"[\w.:-]+", kind, re.ASCII) else "other"
    return "binary" if flags & CurlWsFlag.BINARY else "text"


def age_text(seconds: float) -> str:
    return f"{seconds:.0f}s" if seconds < 120 else f"{seconds / 60:.0f}m"


def ping_frame() -> str:
    return json.dumps({"type": "ping"})


def watch_frame(channel_id: int, livestream_id: int) -> str:
    # livestream_id must stay a JSON number; a string id is silently not credited (GrubDrops).
    message = {
        "name": "tracking.user.watch.livestream",
        "channel_id": channel_id,
        "livestream_id": livestream_id,
    }
    return json.dumps({"type": "user_event", "data": {"message": message}})


class ViewerWatch:
    def __init__(
        self,
        api,
        channel: ChannelInfo,
        *,
        url: str = VIEWER_WS_URL,
        handshake_every: float = HANDSHAKE_EVERY,
        watch_every: float = WATCH_EVERY,
        backoff_start: float = BACKOFF_START,
        silence_timeout: float = SILENCE_TIMEOUT,
        session_factory=None,
        on_lost: Callable[[], None] | None = None,
    ):
        if not isinstance(channel.livestream_id, int) or channel.channel_id <= 0:
            raise ValueError("channel is not live")
        self.api, self.channel, self.url = api, channel, url
        self.handshake_every, self.watch_every = handshake_every, watch_every
        self.backoff_start, self.on_lost = backoff_start, on_lost
        self.silence_timeout = silence_timeout
        self.session_factory = session_factory or (lambda: AsyncSession(impersonate="chrome"))
        self._last_frame: float | None = None

    def silent_for(self) -> float | None:
        """Seconds since Kick last sent a frame, None before the first one."""
        return None if self._last_frame is None else time.monotonic() - self._last_frame

    async def run(self) -> None:
        backoff = self.backoff_start
        while True:
            connected_at, routine = None, False
            try:
                token = await self.api.viewer_token()
                async with (
                    self.session_factory() as session,
                    session.ws_connect(
                        self.url, params={"token": token}, headers={"Origin": "https://kick.com"}
                    ) as ws,
                ):
                    connected_at = time.monotonic()
                    await self._loop(ws)
            except asyncio.CancelledError:
                raise
            except SilentConnection:
                reason = f"no frame from Kick for {self.silence_timeout:g}s"
            except Exception as error:  # network, token or protocol failure: reconnect
                reason = type(error).__name__
                routine = isinstance(error, (CurlError, OSError))
                code = getattr(error, "code", None) if isinstance(error, CurlError) else None
                if isinstance(code, int) and code:  # websocket close code or curl error number
                    reason += f" {int(code)}"
            else:
                reason, routine = "closed", True
            age = None if connected_at is None else time.monotonic() - connected_at
            # A server that accepts and closes at once must not reset the backoff.
            long_lived = age is not None and age >= self.watch_every
            if long_lived:
                backoff = self.backoff_start
            if age is not None:
                reason += f" after {age_text(age)}"
            if self.on_lost is not None:
                self.on_lost()
            # Kick recycles long-lived sockets now and then; a quick or silent drop, or a bug of
            # ours (not a curl or network error), stays a warning.
            level = logging.INFO if long_lived and routine else logging.WARNING
            log.log(level, "Viewer connection lost (%s), retrying in %.0fs", reason, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    async def _loop(self, ws) -> None:
        # Sender and receiver run as a pair; whichever ends first (server close, send error) ends the connection.
        tasks = [asyncio.ensure_future(self._send(ws)), asyncio.ensure_future(self._drain(ws))]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for task in done:
            task.result()

    async def _drain(self, ws) -> None:
        # Read server frames so they never pile up; recv raises once the socket closes.
        # The silence timeout starts with the first frame: a connection that never sent one
        # lives a full watch interval, resets the backoff and would reconnect every minute if
        # Kick stopped answering pings, so the 600 s stall check handles it instead.
        timeout = None
        while True:
            try:
                data, flags = await asyncio.wait_for(ws.recv(), timeout)
            except TimeoutError:
                raise SilentConnection from None
            self._last_frame, timeout = time.monotonic(), self.silence_timeout
            kind = frame_type(data, flags)
            if kind not in _frame_types_logged and len(_frame_types_logged) < 20:
                _frame_types_logged.add(kind)
                log.info("Viewer frame from Kick: %s", kind)

    async def _send(self, ws) -> None:
        channel_id, livestream_id = self.channel.channel_id, self.channel.livestream_id
        await ws.send_str(handshake_frame(channel_id))
        await ws.send_str(watch_frame(channel_id, livestream_id))
        last_watch = time.monotonic()
        tick = 0
        while True:
            # Alternate a handshake and a ping, half an interval apart.
            await asyncio.sleep(self.handshake_every / 2)
            tick += 1
            await ws.send_str(handshake_frame(channel_id) if tick % 2 == 0 else ping_frame())
            if time.monotonic() - last_watch >= self.watch_every:
                await ws.send_str(watch_frame(channel_id, livestream_id))
                last_watch = time.monotonic()
