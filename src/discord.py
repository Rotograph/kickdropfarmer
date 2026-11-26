import asyncio
import logging
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from src.kick.models import _http_url


log = logging.getLogger(__name__)

# The URL is a secret: it is matched strictly, kept only in settings.json, and never logged.
WEBHOOK = re.compile(
    r"https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/webhooks/[0-9]{1,30}/[A-Za-z0-9_-]{20,200}"
)
EVENTS = {  # name -> default switch
    "claimed": True,
    "needs_link": True,
    "signed_out": True,
    "wont_finish": False,
    "new_campaign": False,
    "watching": False,
}
# event -> (embed title, colour); "test" is the dashboard's test message, not a switch
TITLES = {
    "claimed": ("🎁 Drop Claimed!", 0x53FC18),
    "needs_link": ("Account link needed", 0xF5A524),
    "signed_out": ("Signed out", 0xE5484D),
    "wont_finish": ("Will not finish", 0xF76B15),
    "new_campaign": ("New campaign", 0x3E9BF9),
    "watching": ("Now watching", 0x53FC18),
    "test": ("Test message", 0x53FC18),
}
FOOTER = "KickDropFarmer"
# Laid out like TwitchDropsMiner's claim card: the fields carry the message,
# so the text is not repeated in the embed; it still feeds the plain-text fallback.
FIELDS_ONLY = {"claimed"}
# Discord embed limits (docs.discord.com/developers/resources/message)
MAX_DESCRIPTION, MAX_FIELDS, MAX_NAME, MAX_VALUE, MAX_EMBED = 4096, 25, 256, 1024, 6000
MAX_CONTENT = 2000  # Discord's message limit
QUEUE_SIZE = 20
TIMEOUT = 10
MAX_RETRY_AFTER = 30  # seconds; a longer 429 wait drops the message instead of stalling the queue
REJECTED = (401, 403, 404)  # the webhook is gone or the token is wrong: stop sending
_MARKDOWN = re.compile(r"([\\*_~|`>#\[\]()<])")


def valid_url(value) -> str | None:
    url = value.strip() if isinstance(value, str) else ""
    return url if WEBHOOK.fullmatch(url) else None


def _https(value: str) -> str:
    url = _http_url(value)
    return url if url.startswith("https://") else ""


def build_embed(
    event: str,
    text: str,
    *,
    fields: Sequence[tuple[str, str]] = (),
    url: str = "",
    thumbnail: str = "",
    image: str = "",
) -> dict:
    """Title and colour are fixed per event; text and field values arrive already escaped."""
    title, color = TITLES[event]
    embed: dict = {
        "title": title,
        "color": color,
        "footer": {"text": FOOTER},
        "timestamp": datetime.now(UTC).isoformat(),
    }
    used = len(title) + len(FOOTER)
    kept = []
    for name, value in fields[:MAX_FIELDS]:
        name, value = name.strip()[:MAX_NAME], value.strip()[:MAX_VALUE]
        if name and value and used + len(name) + len(value) <= MAX_EMBED:
            kept.append({"name": name, "value": value, "inline": True})
            used += len(name) + len(value)
    if kept:
        embed["fields"] = kept
    describe = event not in FIELDS_ONLY or not kept
    if describe and (description := text[: min(MAX_DESCRIPTION, MAX_EMBED - used)]):  # trimmed last
        embed["description"] = description
    if link := _https(url):
        embed["url"] = link
    if link := _https(thumbnail):
        embed["thumbnail"] = {"url": link}
    if link := _https(image):
        embed["image"] = {"url": link}
    return embed


def payload(event: str, text: str, **parts) -> dict:
    return {"embeds": [build_embed(event, text, **parts)], "allowed_mentions": {"parse": []}}


def escape(text: str) -> str:
    """Kick-provided text must not format or link inside the message."""
    return _MARKDOWN.sub(r"\\\1", text)


class DiscordNotifier:
    def __init__(self, settings, session=None, *, sleep=asyncio.sleep):
        self.settings, self.session, self.sleep = settings, session, sleep
        self.queue: asyncio.Queue[tuple[dict, str]] = asyncio.Queue(
            QUEUE_SIZE
        )  # payload, plain text
        self.on_change: Callable[[], None] = lambda: None
        self.failing = 0  # HTTP status that made Discord refuse the webhook, 0 when fine
        self.dropped = 0
        self._dropped_keys: set[tuple[str, str]] = set()  # counted once while pending retry
        self._sent: set[tuple[str, str]] = set()

    def status(self) -> dict:
        url = self.settings.discord_url
        return {
            "configured": bool(url),
            "hint": url[-4:],
            "events": dict(self.settings.discord_events),
            "failing": self.failing,
            "dropped": self.dropped,
        }

    def notify(
        self,
        event: str,
        text: str,
        key: str = "",
        *,
        fields: Sequence[tuple[str, str]] = (),
        url: str = "",
        thumbnail: str = "",
        image: str = "",
    ) -> None:
        """Queue one message; each (event, key) fires once until clear() is called for it."""
        if not self.settings.discord_url or self.failing:
            return  # not counted as dropped: the card already says why nothing is sent
        if not self.settings.discord_events.get(event) or (event, key) in self._sent:
            return
        self._sent.add((event, key))
        try:
            self.queue.put_nowait(
                (
                    payload(event, text, fields=fields, url=url, thumbnail=thumbnail, image=image),
                    text,
                )
            )
        except asyncio.QueueFull:
            # Forgotten again so a later notify can queue it. That only happens for events the
            # miner repeats each refresh (needs_link, wont_finish, signed_out); claimed and
            # new_campaign fire once, so a dropped one is lost.
            self._sent.discard((event, key))
            if (event, key) not in self._dropped_keys:
                self._dropped_keys.add((event, key))
                self.dropped += 1
                self.on_change()
        else:
            self._dropped_keys.discard((event, key))

    def clear(self, event: str, key: str = "") -> None:
        self._sent.discard((event, key))

    async def _post(self, body: dict) -> tuple[int, float]:
        """Return the HTTP status (0 when unreachable) and the retry_after of a 429."""
        if self.session is None:
            self.session = AsyncSession(impersonate="chrome", timeout=TIMEOUT)
        try:
            response = await self.session.post(
                self.settings.discord_url, json=body, timeout=TIMEOUT, allow_redirects=False
            )
        except RequestException:  # its text can hold the URL: only the fact is kept
            return 0, 0.0
        retry = 0.0
        if response.status_code == 429:
            try:
                retry = float(response.json().get("retry_after", 1))
            except (ValueError, TypeError, AttributeError):
                retry = 1.0
        return response.status_code, retry

    def _mark(self, status: int) -> None:
        failing = status if status in REJECTED else 0
        if failing != self.failing:
            self.failing = failing
            self.on_change()

    async def _deliver(self, body: dict, text: str) -> None:
        status, retry = await self._post(body)
        if status == 429:
            if retry <= MAX_RETRY_AFTER:
                await self.sleep(retry)
                status, _ = await self._post(body)
            if status == 429:
                log.warning("Discord webhook failed: HTTP 429")
                return
        if 200 <= status < 300:
            if self.dropped and self.queue.empty():
                self.dropped = 0  # the backlog is gone; the warning would be stale
                self._dropped_keys.clear()
                self.on_change()
            return
        if status == 400 and "embeds" in body:  # one text retry; the plain body has no embeds
            log.warning("Discord rejected the embed (HTTP 400), sent as text")
            plain = {"content": text[:MAX_CONTENT], "allowed_mentions": {"parse": []}}
            await self._deliver(plain, text)
            return
        self._mark(status)
        log.warning("Discord webhook failed: %s", f"HTTP {status}" if status else "unreachable")

    async def run(self) -> None:
        while True:
            body, text = await self.queue.get()
            if self.settings.discord_url and not self.failing:
                try:
                    await self._deliver(body, text)
                except Exception as error:  # the sender must outlive one bad delivery
                    log.warning("Discord delivery failed: %s", type(error).__name__)

    async def test(self) -> dict:
        status, _ = await self._post(payload("test", "KickDropFarmer test message"))
        if 200 <= status < 300:
            result = "ok"
        elif status in REJECTED:
            result = "rejected"
        elif status:
            result = "error"  # Discord answered, but not with success or a rejection
        else:
            result = "unreachable"
        if result == "ok":
            self._mark(0)
        elif result == "rejected":
            self._mark(status)
        return {"result": result, "status": status}

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
