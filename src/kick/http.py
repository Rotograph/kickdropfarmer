import asyncio
import json
from collections.abc import Callable
from typing import Any

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException


# from GrubDrops wswatch.go
CLIENT_TOKEN = "e1393935a959b4020a4491574f6490129f678acdaa92760471263db43487f823"
RETRY_STATUS = {429, 500, 502, 503, 504}
ATTEMPTS = 3


class KickError(Exception):
    def __init__(self, status: int, body: str = ""):
        # The body is kept for parsing (connect_url) but never put in the message.
        super().__init__(f"Kick request failed with HTTP {status}")
        self.status = status
        self.body = body


class AuthError(KickError):
    pass


class KickHTTP:
    def __init__(
        self, token: Callable[[], str | None], *, session: Any | None = None, sleep=asyncio.sleep
    ):
        self.token = token
        self.session = session or AsyncSession(impersonate="chrome", timeout=20)
        self.sleep = sleep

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
        status, text = 0, ""
        attempts = ATTEMPTS if retry else 1
        for attempt in range(attempts):
            try:
                response = await self.session.request(method, url, headers=headers, json=body)
            except RequestException:  # network failure; anything else is a bug and must propagate
                status, text = 0, ""
            else:
                status, text = response.status_code, response.text or ""
                if status == 401 and auth:
                    raise AuthError(status, text)
                if 200 <= status < 300:
                    try:
                        return json.loads(text)
                    except ValueError:
                        raise KickError(status, text) from None
                if status not in RETRY_STATUS:
                    break
            if attempt < attempts - 1:
                await self.sleep(2**attempt)
        raise KickError(status, text)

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
