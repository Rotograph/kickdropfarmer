import asyncio
import logging
import re
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Collection, Sequence
from datetime import UTC, datetime

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from src.kick.models import _https_url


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
    "at_risk": True,
    "kick_trouble": True,
    "new_campaign": False,
    "watching": False,
}
# event -> (embed title, colour); "test" is the dashboard's test message, not a switch
TITLES = {
    "claimed": ("🎁 Drop Claimed!", 0x53FC18),
    "needs_link": ("Account link needed", 0xF5A524),
    "signed_out": ("Signed out", 0xE5484D),
    "wont_finish": ("Will not finish", 0xF76B15),
    "at_risk": ("Campaign at risk", 0xF5A524),
    "kick_trouble": ("Kick trouble", 0xE5484D),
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
QUEUE_SIZE = 100  # cap for the other events; room for one refresh of claims plus the rest
# Our caps for an outage of days: without them every claim and every key stays in memory.
MAX_PENDING = 500  # claims and sign-out messages waiting, retries included
MAX_SENT = 2000  # (event, key) pairs remembered as sent
MAX_DROPPED = 1000  # (event, key) pairs remembered as counted in `dropped`
MAX_BATCH = 10  # embeds per POST (Discord's limit, docs.discord.com/developers/resources/message)
MENTION_EVENTS = {"signed_out", "needs_link", "at_risk"}  # the events that need the owner
LASTING = {"claimed", "kick_trouble"} | MENTION_EVENTS  # kept until Discord takes them
# sent once, so only the big cap may refuse them; the miner raises the others again
UNREPEATED = {"claimed", "signed_out"}
MENTION = re.compile(r"&?[0-9]{17,20}")  # a user id, or & and a role id
# as Discord copies it: <@id>, <@!id>, <@&id>
COPIED_MENTION = re.compile(r"<@(!|&)?([0-9]{17,20})>")
TIMEOUT = 10
MAX_RETRY_AFTER = 30  # seconds; a longer 429 wait drops the message instead of stalling the queue
RETRY_DELAY = 60  # seconds before a lost batch is posted again; our choice
REJECTED = (401, 403, 404)  # the webhook is gone or the token is wrong: stop sending
UNACCEPTABLE = (400, 413, 422)  # it is about the message: Discord will never take it
REFUSED_RETRY = 3600  # seconds between tries at a refused webhook; our choice
_MARKDOWN = re.compile(r"([\\*_~|`>#\[\]()<])")
# A picture's URL comes from Kick's JSON and is shown under the owner's webhook: only a Kick host,
# without port, credentials, query or fragment, in printable ASCII (one malformed URL costs the
# whole embed).
KICK_IMAGE = re.compile(r"https://(?:[a-z0-9-]+\.)*kick\.com/(?:(?![?#\\])[!-~])*", re.I | re.A)
MAX_IMAGE_URL = 2048


def valid_url(value) -> str | None:
    url = value.strip() if isinstance(value, str) else ""
    return url if WEBHOOK.fullmatch(url) else None


def valid_mention(value) -> str | None:
    mention = value.strip() if isinstance(value, str) else ""
    if copied := COPIED_MENTION.fullmatch(mention):
        mention = ("&" if copied[1] == "&" else "") + copied[2]
    return mention if MENTION.fullmatch(mention) else None


def _kick_image_url(value) -> str:
    url = _https_url(value)
    return url if len(url) <= MAX_IMAGE_URL and KICK_IMAGE.fullmatch(url) else ""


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
    if link := _https_url(url):
        embed["url"] = link
    if link := _kick_image_url(thumbnail):
        embed["thumbnail"] = {"url": link}
    if link := _kick_image_url(image):
        embed["image"] = {"url": link}
    return embed


def payload(event: str, text: str, mention: str = "", **parts) -> dict:
    body: dict = {"embeds": [build_embed(event, text, **parts)], "allowed_mentions": {"parse": []}}
    if mention and event in MENTION_EVENTS:
        body["content"] = f"<@{mention}>"  # a role id already starts with &
        body["allowed_mentions"] = (
            {"roles": [mention[1:]]} if mention.startswith("&") else {"users": [mention]}
        )
    return body


def embed_size(embed: dict) -> int:
    """The characters Discord counts against the 6000 limit of one message's embeds."""
    parts = [embed.get("title", ""), embed.get("description", ""), embed["footer"]["text"]]
    parts += [x for f in embed.get("fields", []) for x in (f["name"], f["value"])]
    return sum(len(p) for p in parts)


# payload, plain text, event, how many times it was posted again
Message = tuple[dict, str, str, int]


def merge(batch: Sequence[Message]) -> dict:
    """One POST body: every embed; the mention of the first body that has one."""
    body: dict = {
        "embeds": [e for part, *_ in batch for e in part["embeds"]],
        "allowed_mentions": {"parse": []},
    }
    for part, *_ in batch:
        if "content" in part:
            body["content"], body["allowed_mentions"] = part["content"], part["allowed_mentions"]
            break
    return body


def escape(text: str) -> str:
    """Kick-provided text must not format or link inside the message."""
    return _MARKDOWN.sub(r"\\\1", text)


def stamp(when: datetime) -> str:
    """Discord renders this in each reader's own time zone; it must never go through escape()."""
    unix = int(when.timestamp())
    return f"<t:{unix}:f> (<t:{unix}:R>)"


# (event, key) pairs, the longest unused first; see DiscordNotifier._sent for the value
Keys = OrderedDict[tuple[str, str], dict | None]


def _remember(keys: Keys, key: tuple[str, str], limit: int) -> None:
    """Make `key` the newest entry; past `limit` the longest unused one is forgotten."""
    keys[key] = None
    keys.move_to_end(key)
    if len(keys) > limit:
        keys.popitem(last=False)


class DiscordNotifier:
    def __init__(self, settings, session=None, *, sleep=asyncio.sleep, monotonic=time.monotonic):
        self.settings, self.session, self.sleep = settings, session, sleep
        self.monotonic = monotonic
        # unbounded, notify() enforces QUEUE_SIZE, and MAX_PENDING for UNREPEATED
        self.queue: asyncio.Queue[Message] = asyncio.Queue()
        # sent before the queue: lost messages, the one left over (at most one batch and that one)
        self._retry: deque[Message] = deque()
        self.on_change: Callable[[], None] = lambda: None
        self.failing = 0  # HTTP status that made Discord refuse the webhook, 0 when fine
        self._retry_at = 0.0  # when a refused webhook may be tried again
        self._wake = asyncio.Event()  # a new URL or a good test: send what waits now
        self._posting: list[Message] = []  # the batch on its way, for clear()
        self.dropped = 0
        self._dropped_keys: Keys = OrderedDict()  # counted once while pending retry
        # for LASTING but a claim the value is the queued body, so clear() can withdraw it
        self._sent: Keys = OrderedDict()

    def status(self) -> dict:
        url = self.settings.discord_url
        return {
            "configured": bool(url),
            "hint": url[-4:],
            "mention": bool(self.settings.discord_mention),
            "mention_hint": self.settings.discord_mention[-4:],
            "events": dict(self.settings.discord_events),
            "failing": self.failing,
            "dropped": self.dropped,
            "waiting": sum(m[3] > 0 for m in [*self._retry, *self._posting]),  # tried before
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
        plain: str = "",
    ) -> bool:
        """Queue one message; each (event, key) fires once until clear() or rearm() is called.
        `plain` is the text sent when Discord rejects the embed (default: `text`).
        Returns whether it was queued."""
        if not self.settings.discord_url or (self._refused_for() > 0 and event not in LASTING):
            return False  # not counted as dropped: the card already says why nothing is sent
        if not self.settings.discord_events.get(event):
            return False
        if (event, key) in self._sent:
            self._sent.move_to_end((event, key))  # repeated each refresh: never the one forgotten
            return False
        if self._full(event):
            # Not remembered as sent, so a later notify can queue it. That only works for events
            # the miner repeats each refresh (needs_link, wont_finish, at_risk); new_campaign,
            # claimed and signed_out fire once, so a dropped one is lost.
            counted = (event, key) in self._dropped_keys
            _remember(self._dropped_keys, (event, key), MAX_DROPPED)
            if not counted:
                self.dropped += 1
                self.on_change()
            return False
        _remember(self._sent, (event, key), MAX_SENT)
        body = payload(
            event,
            text,
            self.settings.discord_mention,
            fields=fields,
            url=url,
            thumbnail=thumbnail,
            image=image,
        )
        if event in LASTING and event != "claimed":  # a claim stays true
            self._sent[(event, key)] = body
        self.queue.put_nowait((body, plain or text, event, 0))
        self._dropped_keys.pop((event, key), None)
        return True

    def _refused_for(self) -> float:
        """Seconds until a webhook that Discord refused may be tried again."""
        return self._retry_at - self.monotonic() if self.failing else 0.0

    def _full(self, event: str) -> bool:
        if event not in UNREPEATED:
            return self.queue.qsize() >= QUEUE_SIZE
        return sum(m[2] in UNREPEATED for m in self._waiting()) >= MAX_PENDING

    def rearm(self, event: str, key: str = "") -> None:
        """Let (event, key) fire again; a message that still waits goes out too."""
        self._sent.pop((event, key), None)

    def clear(self, event: str, key: str = "") -> bool:
        """It is no longer true: like rearm(), and withdraw the message if it still waits.
        True when one was withdrawn; the one on its way may still arrive."""
        body = self._sent.pop((event, key), None)
        if body is None:  # nothing queued, or a claim, which stays true
            return False
        waited = len(self._waiting()) + len(self._posting)
        self._withdraw(lambda item: item[0] is body)
        return len(self._waiting()) + len(self._posting) < waited

    def withdraw(self, events: Collection[str]) -> None:
        """These events leave the line, keys too: they may report again."""
        self._withdraw(lambda item: item[2] in events)
        for event in events:
            self.forget(event)

    def forget(self, event: str) -> None:
        """Every key of `event` may report again; what waits still goes out."""
        for pair in [p for p in self._sent if p[0] == event]:
            del self._sent[pair]

    def _withdraw(self, gone: Callable[[Message], bool]) -> None:
        """Drop what is not delivered yet, the batch on its way included."""
        self._waiting(gone)
        self._posting = [m for m in self._posting if not gone(m)]

    def _waiting(self, gone: Callable[[Message], bool] = lambda item: False) -> list[Message]:
        """Drop the waiting messages `gone` picks; return the others, in order."""
        # asyncio.Queue only shows what it holds when it is taken out and put back
        queued = [self.queue.get_nowait() for _ in range(self.queue.qsize())]
        kept = [item for item in queued if not gone(item)]
        for item in kept:
            self.queue.put_nowait(item)
        self._retry = deque(m for m in self._retry if not gone(m))
        return [*self._retry, *kept]

    def reset(self) -> None:
        """A new webhook URL starts clean and gets what waits at once."""
        self.failing = 0
        self._wake.set()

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
        """Only a success or a refusal says something about the webhook."""
        if status in REJECTED:
            self._retry_at = self.monotonic() + REFUSED_RETRY
        elif not 200 <= status < 300:
            return
        failing = status if status in REJECTED else 0
        if failing != self.failing:
            self.failing = failing
            self.on_change()

    async def _send(self, body: dict) -> int:
        """Post once; a short 429 wait is honoured with one more try."""
        url = self.settings.discord_url
        status, retry = await self._post(body)
        if status == 429 and retry <= MAX_RETRY_AFTER:
            await self.sleep(retry)
            status, _ = await self._post(body)
        if url != self.settings.discord_url and not 200 <= status < 300:
            return 0  # an answer about the old webhook says nothing about the new one
        return status

    async def _as_text(self, item: Message, body: dict) -> list[Message]:
        log.warning("Discord rejected the embed (HTTP 400), sent as text")
        text = item[1]
        content = f"{body['content']} {text}" if "content" in body else text
        plain = {"content": content[:MAX_CONTENT], "allowed_mentions": body["allowed_mentions"]}
        lost = await self._deliver([(plain, text, *item[2:])])
        return [item] if lost else []  # retry the original, which has embeds

    async def _deliver(self, batch: Sequence[Message]) -> list[Message]:
        """Send the batch in one POST; return the messages Discord did not take and may take later."""
        body = batch[0][0] if len(batch) == 1 else merge(batch)
        status = await self._send(body)
        if status == 429:
            log.warning("Discord webhook failed: HTTP 429")
            return list(batch)
        if 200 <= status < 300:
            self._mark(status)
            if self.dropped and self.queue.empty():
                self.dropped = 0  # the backlog is gone; the warning would be stale
                self._dropped_keys.clear()
                self.on_change()
            return []
        # one bad embed must not sink the others
        if len(batch) > 1 and 400 <= status < 500 and status not in REJECTED:
            log.warning("Discord rejected a batch (HTTP %d), sending each message alone", status)
            lost = []
            for item in batch:
                lost += await self._deliver([item])
            return lost
        if status == 400 and "embeds" in body:  # one text retry; the plain body has no embeds
            return await self._as_text(batch[0], body)
        self._mark(status)
        log.warning("Discord webhook failed: %s", f"HTTP {status}" if status else "unreachable")
        if status in UNACCEPTABLE:
            self.dropped += len(batch)
            self.on_change()
            return []
        # a refusal keeps only what must arrive
        return [m for m in batch if status not in REJECTED or m[2] in LASTING]

    def _pop(self) -> Message | None:
        if self._retry:
            return self._retry.popleft()
        return None if self.queue.empty() else self.queue.get_nowait()

    async def _next_batch(self) -> list[Message]:
        """The next message plus what is already waiting (retries first), up to MAX_BATCH embeds
        and under MAX_EMBED characters of embed text."""
        first = self._pop() or await self.queue.get()
        batch, size = [first], sum(embed_size(e) for e in first[0].get("embeds", []))
        while len(batch) < MAX_BATCH and (item := self._pop()) is not None:
            used = sum(embed_size(e) for e in item[0].get("embeds", []))
            if size + used >= MAX_EMBED:
                self._retry.appendleft(item)  # not a retry: it just did not fit
                break
            batch.append(item)
            size += used
        return batch

    async def _nap(self, seconds: float) -> None:
        """Wait `seconds`, less when reset() or a good test message set `_wake`."""
        waits = {
            asyncio.ensure_future(self.sleep(seconds)),
            asyncio.ensure_future(self._wake.wait()),
        }
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in waits:
                task.cancel()

    async def run(self) -> None:
        while True:
            batch: list[Message] = []
            try:
                self._posting = batch = await self._next_batch()
                self._wake.clear()  # only what happens from here on ends a wait below
                url = self.settings.discord_url
                if not url or self.failing:
                    left = self._refused_for()
                    if not url or left > 0:
                        # only what must arrive waits; the rest would be stale by then
                        self._waiting(lambda item: item[2] not in LASTING)
                        self._posting = []
                        self._retry.extendleft(m for m in reversed(batch) if m[2] in LASTING)
                        await (self._nap(left) if url else self._wake.wait())
                        continue
                    self._retry_at = self.monotonic() + REFUSED_RETRY  # one try an hour
                lost = await self._deliver(batch)
            except Exception as error:  # the sender must outlive one bad delivery
                log.warning("Discord delivery failed: %s", type(error).__name__)
                # Limit: a fault in the middle of a split resends messages already delivered
                # (a duplicate beats a loss); upgrade to per-message tracking if duplicates show up live.
                lost = batch  # kept or dropped like a lost batch, after the usual wait
            lost = [m for m in lost if any(m[0] is p[0] for p in self._posting)]  # not cleared
            # A lasting one is sent until it works; anything else gets one more try, then counts
            # as dropped.
            keep = [(*m[:3], m[3] + 1) for m in lost if m[2] in LASTING or m[3] == 0]
            if len(keep) < len(lost):
                self.dropped += len(lost) - len(keep)
                self.on_change()
            self._posting = []
            self._retry.extendleft(reversed(keep))  # in front, in their own order
            if keep or any(m[3] for m in batch):
                self.on_change()  # `waiting` changed
            if keep and not self.failing:  # a refused webhook has its own wait above
                await self._nap(RETRY_DELAY)

    async def test(self) -> dict:
        url = self.settings.discord_url
        status, _ = await self._post(payload("test", "KickDropFarmer test message"))
        if 200 <= status < 300:
            result = "ok"
        elif status in REJECTED:
            result = "rejected"
        elif status:
            result = "error"  # Discord answered, but not with success or a rejection
        else:
            result = "unreachable"
        if url == self.settings.discord_url:  # else it is about a webhook that is gone
            self._mark(status)
            if result == "ok":
                self._wake.set()
        return {"result": result, "status": status}

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
