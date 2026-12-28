import asyncio
import json
import math
import random
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from curl_cffi import CurlOpt, CurlShare
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException


# from GrubDrops wswatch.go
CLIENT_TOKEN = "e1393935a959b4020a4491574f6490129f678acdaa92760471263db43487f823"
RETRY_STATUS = {429, 500, 502, 503, 504}
ATTEMPTS = 3
RETRY_AFTER_MAX = 30  # our choice: seconds; a longer Retry-After ends the retries
RATE_LIMIT = 5  # our choice: requests per second
MAX_BODY_BYTES = 8 * 1024 * 1024  # our choice: far above a normal Kick reply
MAX_ERROR_BODY = 64 * 1024  # our choice: characters kept of an error reply


class KickError(Exception):
    def __init__(self, status: int, body: str = "", retry_after: float | None = None):
        # The body is kept for parsing (connect_url) but never put in the message.
        super().__init__(f"Kick request failed with HTTP {status}")
        self.status = status
        self.body = body[:MAX_ERROR_BODY]
        self.retry_after = retry_after  # seconds Kick asked to wait, with a 429 or 503


class AuthError(KickError):
    pass


def jittered(seconds: float, jitter: float) -> float:
    return seconds * random.uniform(1 - jitter, 1 + jitter)


def _retry_after(response: Any) -> float | None:
    """Seconds to wait from the Retry-After of a 429 or 503 (a number or an HTTP date)."""
    if response.status_code not in (429, 503):
        return None
    value = response.headers.get("Retry-After", "")
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):  # not a date, or one without a zone
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def _open(more: dict | None = None) -> AsyncSession:
    return AsyncSession(
        impersonate="chrome",
        timeout=(5, 15),  # connect, read
        max_clients=6,
        max_redirects=5,
        curl_share=CurlShare(dns=True, ssl_session=True),
        # libcurl counts the unpacked bytes and fails the request like a network error.
        curl_options={CurlOpt.MAXFILESIZE_LARGE: MAX_BODY_BYTES, **(more or {})},
    )


def parse_json(text: str) -> Any:
    data = json.loads(text)
    if "\\ud" in text.lower():
        # A name cut inside an emoji leaves half a surrogate pair, which no page or file can be
        # written with: it becomes a "?", and whole pairs come out as they were.
        data = json.loads(json.dumps(data, ensure_ascii=False).encode(errors="replace"))
    return data


class KickHTTP:
    def __init__(
        self,
        token: Callable[[], str | None],
        *,
        session: Any | None = None,
        sleep=asyncio.sleep,
        jitter: float = 0.2,
        rate_limit: int = RATE_LIMIT,
    ):
        self.token = token
        self.session = session or _open()
        # libcurl itself sends a request again, a POST too, when a reused connection closes without
        # an answer, so a POST that may go out only once gets a new connection.
        self._once = session or _open({CurlOpt.FRESH_CONNECT: 1})
        self.sleep = sleep
        self.jitter = jitter
        self._starts = deque([-math.inf] * rate_limit, maxlen=rate_limit)  # last request times
        self._not_before = 0.0  # shared pause after a 429/503 Retry-After

    async def _throttle(self, *, pause: bool = True) -> None:
        # The start time is reserved before the wait, so parallel calls queue up behind each other.
        now = time.monotonic()
        floor = max(self._starts[0] + 1, self._not_before) if pause else self._starts[0] + 1
        start = max(now, floor)
        self._starts.append(start)
        if start > now:
            await self.sleep(start - now)

    def headers(self, auth: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Origin": "https://kick.com",
            "Referer": "https://kick.com/",
        }
        if auth:
            token = self.token()
            if not token:
                raise AuthError(401)
            headers["Authorization"] = f"Bearer {token}"
            headers["X-Client-Token"] = CLIENT_TOKEN
        return headers

    def _note_pause(self, wait: float | None) -> None:
        if wait and wait > 0:
            self._not_before = max(self._not_before, time.monotonic() + min(wait, RETRY_AFTER_MAX))

    async def _request(
        self,
        method: str,
        url: str,
        *,
        auth: bool,
        body: dict | None = None,
        extra: dict[str, str] | None = None,
        retry: bool = True,
    ) -> Any:
        headers = {**self.headers(auth), **(extra or {})}
        status, text, wait = 0, "", None
        slept_pause = False
        attempts = ATTEMPTS if retry else 1
        session = self.session if retry or method == "GET" else self._once
        for attempt in range(attempts):
            await self._throttle(pause=not slept_pause)
            slept_pause = False
            try:
                response = await session.request(method, url, headers=headers, json=body)
            except RequestException:  # network failure; anything else is a bug and must propagate
                status, text, wait = 0, "", None
            else:
                status, wait = response.status_code, _retry_after(response)
                # JSON is UTF-8 whatever the header says, and a broken byte costs one character,
                # not the whole reply. The test doubles only have .text.
                raw = getattr(response, "content", None)
                text = raw.decode(errors="replace") if raw else response.text or ""
                if status == 401 and auth:
                    raise AuthError(status, text)
                if 200 <= status < 300:
                    try:
                        return parse_json(text)
                    except (ValueError, RecursionError):
                        raise KickError(status, text) from None
                self._note_pause(wait)
                if status not in RETRY_STATUS or (wait or 0) > RETRY_AFTER_MAX:
                    break
            if attempt < attempts - 1:
                # A missing, zero or past Retry-After leaves the normal backoff.
                slept_pause = bool(wait and wait > 0)
                await self.sleep(wait if slept_pause else jittered(2**attempt, self.jitter))
        raise KickError(status, text, wait)

    async def get_json(
        self, url: str, *, auth: bool = False, extra: dict[str, str] | None = None
    ) -> Any:
        return await self._request("GET", url, auth=auth, extra=extra)

    async def post_json(
        self,
        url: str,
        body: dict | None,
        *,
        auth: bool = False,
        extra: dict[str, str] | None = None,
        retry: bool = True,
    ) -> Any:
        return await self._request("POST", url, auth=auth, body=body, extra=extra, retry=retry)

    async def close(self) -> None:
        await self.session.close()
        if self._once is not self.session:
            await self._once.close()
