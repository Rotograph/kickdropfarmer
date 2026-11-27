import asyncio
import contextlib
import json
import logging
import math
import os
import tempfile
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from src.auth.desktop import renew_cookies
from src.auth.session import SessionStore, session_expires, session_token
from src.config import Settings
from src.discord import DiscordNotifier, escape
from src.kick.api import ClaimResult
from src.kick.browser_watch import BrowserWatch
from src.kick.http import AuthError, KickError
from src.kick.models import Campaign, Challenge, ChannelInfo, LiveChannel, Reward, _http_url
from src.kick.viewer import ViewerWatch
from src.selection import (
    FAILED_COOLDOWN,
    REFUSED,
    StallDetector,
    Target,
    eligible,
    finish_info,
    pick_target,
    reward_key,
    to_claim,
    unlisted_skipped,
)


log = logging.getLogger(__name__)

CLAIM_HISTORY = 1000
BLOCKED_REASONS = {"all live channels are blocked", "all its channels are blocked"}
AUTH_STREAK_MAX = 3  # 401s right after a renewal before the session counts as dead
RELOAD_EVERY = 30  # seconds between manual reloads
LIVENESS_EVERY = 12  # our choice: one channel check per viewer handshake interval
SESSION_CHECK_EVERY = 86400  # our choice: renew the profile's session once a day
IDLE_LOOKUPS = 10  # our choice: channel lookups per pass for the idle watch
EXPIRY_WARN = timedelta(days=3)  # our choice: warn when the session cookie ends within 3 days
# Our choice: 4xx that say "try again later" (request timeout, session expired, too early), so a
# case claim with one of them is retried at the next refresh like a 5xx.
CASE_RETRY = {408, 419, 425}
# Our choice: Kick lists closed campaigns for 30 days (docs.kick.com drops FAQ), so a failed
# claim on an expired one is retried at most this often (seconds).
EXPIRED_CLAIM_RETRY = 3600


def idle_text(reasons: set[str]) -> str:
    blocked = bool(reasons & BLOCKED_REASONS)
    ignored = "all remaining rewards are ignored" in reasons
    retry = f"{FAILED_COOLDOWN // 60} minutes"
    if "not in your priority list" in reasons:
        idle = "No campaign of a game on your priority list has a live channel"
    elif reasons == {"all live channels are blocked"}:
        idle = "Every live channel of the enabled campaigns is blocked"
    elif reasons and reasons <= BLOCKED_REASONS:  # an empty set is a subset too
        idle = "Every channel of the enabled campaigns is blocked"
    elif reasons == {"all remaining rewards are ignored"}:
        idle = "Every remaining reward is ignored"
    elif blocked and ignored and reasons <= BLOCKED_REASONS | {"all remaining rewards are ignored"}:
        idle = "Blocked channels and ignored rewards leave nothing to watch"
    elif reasons == {"Kick refused the channel search"}:
        idle = f"Kick refused the channel search; the miner asks again within {retry}"
    else:
        idle = "No live channel for any enabled campaign"
        if "Kick refused the channel search" in reasons:
            idle += f"; Kick refused a channel search, retrying within {retry}"
    return idle


def kick_answer(error: KickError) -> str:
    """What Kick answered, for a log line (never the body)."""
    if not error.status:  # KickHTTP uses 0 for a network failure after its retries
        return "network error"
    if error.status < 300:
        return f"HTTP {error.status}, not JSON"
    return f"HTTP {error.status}"


class Miner:
    def __init__(  # noqa: PLR0915
        self,
        settings: Settings,
        settings_path: Path,
        api,
        sessions: SessionStore,
        login,
        *,
        viewer_factory=ViewerWatch,
        browser_factory=BrowserWatch,
        renew=renew_cookies,
        monotonic=time.monotonic,
        now=lambda: datetime.now(UTC),
        refresh_every: float = 300,
        poll_every: float = 120,
        history_path: Path | None = None,
        discord: DiscordNotifier | None = None,
    ):
        self.settings, self.settings_path = settings, settings_path
        self.api, self.sessions, self.login = api, sessions, login
        self.viewer_factory, self.browser_factory = viewer_factory, browser_factory
        self.renew, self.monotonic, self.now = renew, monotonic, now
        self.refresh_every, self.poll_every = refresh_every, poll_every
        self.state, self.reason = "refreshing", ""
        self.campaigns: list[Campaign] = []
        self.target: Target | None = None
        self.idle_channel: ChannelInfo | None = None  # watched while nothing can be mined
        self._idle_token: str | None = None  # the session the idle watch started with
        self._watch_token: str | None = None  # the session the campaign watch started with
        self.path = ""
        self.channels: list[LiveChannel] = []  # the target campaign's channels from the last pick
        self.channels_at: datetime | None = None
        self.thumbnail = ""  # the watched stream's working thumbnail, read once per watch
        self.followed: set[str] = set()
        self.followed_loaded = (
            False  # True after the first successful read; a later failure keeps it
        )
        self._followed_warned = False
        self._cases_warned = False
        # (id, period) Kick answered with a 2xx, or a 4xx other than 401, 403, 429 and CASE_RETRY
        self._cases_answered: set[tuple[str, str]] = set()
        self.last_refresh: datetime | None = None
        self.on_change: Callable[[], None] = lambda: None
        self.failed: dict[str, float] = {}
        self.skipped: dict[str, str] = {}  # campaign id -> why the last selection passed it over
        self.history_path = history_path
        self._backup_claims = False  # set by _load_claims when it dropped data
        self.discord = discord or DiscordNotifier(settings)
        self.discord.on_change = lambda: self.on_change()  # noqa: PLW0108 late binding: create_app replaces on_change
        self._sender: asyncio.Task | None = None
        self._known_ids: set[str] | None = None  # campaign ids of earlier refreshes
        self.claims = self._load_claims()
        self._claim_warned: set[tuple[str, str]] = set()
        self._claim_next: dict[tuple[str, str], float] = {}  # expired: no retry before (monotonic)
        self._claim_final: set[tuple[str, str]] = set()  # (campaign, reward) refused after expiry
        self._reselect = False
        self._cookie_lock = asyncio.Lock()  # accept_cookies callers must not interleave
        self._wake = asyncio.Event()
        self._polling = False  # the poll loop waits: only then may a lost connection wake it
        self._lost = False  # the viewer connection dropped since the loop last looked
        self._live_checked: float | None = None  # monotonic time of the last liveness check
        self._watch_task: asyncio.Task | None = None
        self._watch = None  # the object behind _watch_task (ViewerWatch or BrowserWatch)
        self._idle_next = 0  # where the next pass starts in the sorted followed channels
        self._idle_cut: tuple[str, int | None] | None = None  # idle stream whose wait was cut
        self._detector = StallDetector()
        self._refresh_started: float | None = None
        # (start, token) of the last good refresh
        self._fetched: tuple[float, str | None] | None = None
        self._cache_ok = False  # a settings change woke the loop: the campaigns may be reused
        self._auth_streak = 0  # 401s after a renewal
        self._renewed_at: float | None = None  # monotonic time of the last good renewal
        self._session_checked: float | None = None  # monotonic time of the last daily check
        self.session_checked_at: datetime | None = None
        self.session_check = ""  # the last daily check's log text
        self.daily_left: int | None = None  # watch minutes the daily reward still needs
        self._daily_until: datetime | None = None  # end of the period daily_left belongs to
        self._daily_pair: tuple[int, int] | None = None  # (30-minute step, threshold) last logged
        self._daily_next = 0  # where the next daily fallback search starts in the categories
        self._daily_slug: str | None = None  # the daily fallback channel last logged
        self._daily_no_category = ""  # UTC day "no category" was logged
        self._idle_daily = False  # the last _idle_pick result came from the daily fallback

    def _load_claims(self) -> list[dict]:
        if self.history_path is None or not self.history_path.exists():
            return []
        keys = ("at", "campaign", "reward")
        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                raise ValueError("unexpected shape")
        except (OSError, ValueError, RecursionError) as error:
            # History is not worth refusing to start for, unlike settings.
            log.warning("Ignoring claim history: %s", type(error).__name__)
            self._backup_claims = True
            return []
        good = [
            c for c in data if isinstance(c, dict) and all(isinstance(c.get(k), str) for k in keys)
        ]
        if len(good) < len(data):
            log.warning("Ignoring %d invalid claim history rows", len(data) - len(good))
            self._backup_claims = True
        return [self._claim_entry(c) for c in good[:CLAIM_HISTORY]]

    @staticmethod
    def _claim_entry(raw: dict) -> dict:
        # Old files only have the three required strings; optional fields are checked here.
        entry = {k: raw[k] for k in ("at", "campaign", "reward")}
        if raw.get("game") and isinstance(raw["game"], str):
            entry["game"] = raw["game"]
        if isinstance(raw.get("minutes"), int) and not isinstance(raw["minutes"], bool):
            entry["minutes"] = raw["minutes"]
        if image := _http_url(raw.get("image")):
            entry["image"] = image
        for key in ("campaign_id", "reward_id"):
            if raw.get(key) and isinstance(raw[key], str):
                entry[key] = raw[key]
        if raw.get("source") in ("miner", "kick", "case"):
            entry["source"] = raw["source"]
        return entry

    def _new_claim(self, campaign: Campaign, reward, source: str) -> dict:
        return self._claim_entry(
            {
                "at": self.now().isoformat(),
                "campaign": campaign.name,
                "reward": reward.name,
                "campaign_id": campaign.id,
                "reward_id": reward.id,
                "game": campaign.category_name,
                "image": reward.image_url,
                "minutes": reward.required_units,
                "source": source,
            }
        )

    def _add_claim(self, entry: dict) -> None:
        self.claims.insert(0, entry)
        self._save_claims()

    def _record_claim(self, campaign: Campaign, reward) -> None:
        self._add_claim(self._new_claim(campaign, reward, "miner"))

    def _record_kick_claims(self) -> None:
        """Add rewards Kick reports as claimed that the history lacks (claimed elsewhere)."""
        # Entries with ids match on the reward id; old ones only have the name pair.
        ids = {c["reward_id"] for c in self.claims if "reward_id" in c}
        names = {(c["campaign"], c["reward"]) for c in self.claims if "reward_id" not in c}
        new = []
        for campaign in self.campaigns:
            for reward in campaign.rewards:
                pair = (campaign.name, reward.name)
                if reward.claimed and reward.id not in ids and pair not in names:
                    ids.add(reward.id)
                    new.append(self._new_claim(campaign, reward, "kick"))
        if new:
            self.claims[:0] = new
            self._save_claims()

    def _save_claims(self) -> None:
        del self.claims[CLAIM_HISTORY:]
        if self.history_path is None:
            return
        tmp_name = None
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w", dir=self.history_path.parent, delete=False, encoding="utf-8"
            ) as tmp:
                tmp_name = tmp.name
                json.dump(self.claims, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
            if self._backup_claims:  # keep the damaged original before the first overwrite
                bad = self.history_path.with_name(self.history_path.name + ".bad")
                if self.history_path.exists():
                    if bad.exists() or bad.is_symlink():  # never overwrite an earlier damaged copy
                        bad = bad.with_name(f"{bad.name}.{time.time_ns()}")
                    os.replace(self.history_path, bad)  # a move needs no read of the file
                self._backup_claims = False
            os.replace(tmp_name, self.history_path)
        except OSError as error:
            log.warning("Could not save claim history: %s", type(error).__name__)
            if tmp_name is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)

    def cooldowns(self) -> list[tuple[str, int]]:
        now = self.monotonic()
        left = [
            (slug, round(FAILED_COOLDOWN - (now - at)))
            for slug, at in self.failed.items()
            if ":" not in slug  # "category:<id>" keys come from refused channel searches
        ]
        return [(slug, seconds) for slug, seconds in left if seconds > 0]

    def stall_status(self) -> tuple[float, float] | None:
        """Seconds without progress on the current watch and the stall window, if watching."""
        if self.target is None:
            return None
        reward = self._reward()
        if reward is not None and reward.minutes != self._detector.minutes:
            return 0.0, self._detector.window  # polled progress the detector has not seen yet
        return self.monotonic() - self._detector.since, self._detector.window

    def _pause_end(self) -> datetime | None:
        try:
            until = datetime.fromisoformat(self.settings.paused_until)
        except ValueError:  # "" means not paused
            return None
        return until if self.now() < until else None

    def _set(self, state: str, reason: str = "") -> None:
        self.state, self.reason = state, reason
        self.on_change()

    def wake(self) -> None:
        self._wake.set()

    def _watch_lost(self) -> None:
        # A late call from a cancelled or replaced watch must not trigger a check for the new target.
        if asyncio.current_task() is self._watch_task:
            self._lost = True
            if self._polling:  # any other sleep (Kick backoff, idle) must not end early
                self.wake()

    def _idle_ended(self, task: asyncio.Task) -> None:
        # Only the current idle watch, and only while _idle_wait sleeps; _stop_watch drops the
        # task reference before it cancels, so a stop never wakes anything.
        if task is self._watch_task and self._polling:
            self.wake()

    async def _sleep(self, seconds: float | None) -> bool:
        """Wait up to `seconds`; True when woken before the timeout."""
        woken = True
        try:
            await asyncio.wait_for(self._wake.wait(), seconds)
        except TimeoutError:
            woken = False
        self._wake.clear()
        return woken

    async def run(self) -> None:
        self._sender = asyncio.create_task(self.discord.run())
        try:
            await self._loop()
        finally:
            await self._stop_watch()  # the watch is our task: nothing else cancels it
            self._sender.cancel()
            await asyncio.gather(self._sender, return_exceptions=True)
            await self.discord.close()

    async def _loop(self) -> None:  # noqa: C901
        self.sessions.load()
        while True:
            until = self._pause_end()
            if until is not None:
                # Same as stopped: no watch, no claims; the sleep ends when the pause does.
                await self._stop_watch()
                self.skipped = {}
                self._set("paused", f"Paused until {until.astimezone(UTC):%H:%M} UTC")
                await self._sleep(max(0.0, (until - self.now()).total_seconds()))
                continue
            if self.settings.paused_until:
                self.settings.paused_until = ""
                try:
                    self.settings.save(self.settings_path)
                except OSError as error:
                    log.warning("Could not save settings: %s", type(error).__name__)
            if not self.settings.mining_enabled:
                await self._stop_watch()
                self.skipped = {}
                self._set("stopped")
                await self._sleep(None)
                continue
            if not self.sessions.present:
                await self._stop_watch()
                self.skipped = {}
                self._set("needs_login", "Sign in to Kick")
                self.login.request_login()
                await self._sleep(None)
                continue
            used = self.sessions.token()  # the token this pass sends, for _handle_auth
            try:
                # A settings change reselects from the cached campaigns while the last refresh
                # is under RELOAD_EVERY old; the timed refresh and reload() still ask Kick.
                cached = self._cache_ok and self._fresh()
                self._cache_ok = False
                if not cached:
                    if self.state != "watching":
                        self._set("refreshing")
                    await self._refresh()
                await self._claim(retry_unlinked=not cached)  # cached: no repeat POST per change
                self._auth_streak = 0  # claims are the call that kept answering 401
                if not cached:
                    await self._open_cases()
                await self._select_and_watch()
                await self._check_session_due()
            except AuthError:
                await self._handle_auth(used)
            except KickError as error:
                # The watch keeps running: the next pass finds it with _same_watch.
                await self._kick_backoff(error, used)

    async def _kick_backoff(self, error: KickError, used: str | None) -> None:
        if error.status == 403:
            # Any call can answer 403, the unauthenticated channel search included.
            reason = (
                "Kick refused the request (403). The miner retries; if this lasts, "
                "paste a fresh session token in Settings."
            )
            self.discord.notify(
                "signed_out",
                "Kick refused the request (403). If this lasts, paste a fresh session token.",
                "session",
            )
        else:
            reason = f"Kick unavailable ({error.status}), retrying"
        self._set("idle", reason)
        # A settings change must not shorten the backoff; reload(), a new session,
        # stop or pause still end it.
        loop = asyncio.get_running_loop()
        end = loop.time() + self.refresh_every
        while (left := end - loop.time()) > 0:
            await self._sleep(left)
            if self._excluded():  # blocked, ignored or disabled while waiting
                await self._stop_watch()
            s = self.settings
            if not (
                self._cache_ok
                and self.sessions.token() == used
                and s.mining_enabled
                and not s.paused_until
            ):
                break

    async def _refresh(self) -> None:
        self._refresh_started = started = self.monotonic()
        token = self.sessions.token()
        links = {c.id: c.connect_url for c in self.campaigns}
        campaigns = await self.api.campaigns()
        await self.api.progress(campaigns)
        for campaign in campaigns:
            # Keep the link only while a reward waits; a claim made on kick.com clears it.
            waiting = any(r.done and not r.claimed for r in campaign.rewards)
            campaign.connect_url = links.get(campaign.id, "") if waiting else ""
        self.campaigns, self.last_refresh = campaigns, self.now()
        self.discord.clear("signed_out", "session")  # Kick answered: the session works
        self._warn_expiry()
        self._announce_campaigns()
        self._announce_finish()
        self._record_kick_claims()
        await self._refresh_followed()
        self._fetched = (started, token)  # only a refresh that got through is reusable
        self._cache_ok = False  # a change made while it ran is already covered by this pass

    def _announce_campaigns(self) -> None:
        for campaign in self.campaigns:
            if not campaign.connect_url:
                self.discord.clear("needs_link", campaign.id)
        ids = {c.id for c in self.campaigns}
        if self._known_ids is not None:
            for campaign in self.campaigns:
                if campaign.id not in self._known_ids:
                    self.discord.notify(
                        "new_campaign",
                        f"New campaign: {escape(campaign.name)} ({escape(campaign.category_name)})",
                        campaign.id,
                        fields=[
                            ("Game", escape(campaign.category_name)),
                            (
                                "Ends",
                                f"{campaign.ends_at:%Y-%m-%d %H:%M} UTC"
                                if campaign.ends_at
                                else "",
                            ),
                        ],
                        thumbnail=campaign.category_image,
                    )
        if ids:  # an empty answer must not turn every later campaign into a new one
            self._known_ids = (self._known_ids or set()) | ids

    def _also_counts(self, target: Target) -> list[str]:
        """Other open campaigns of the target's game the channel may also count for: Kick credits
        every campaign running on the watched channel (docs.kick.com drops FAQ), not seen live."""
        slug = target.channel.slug.lower()
        return [
            c.name
            for c in eligible(
                self.campaigns,
                set(self.settings.disabled_campaigns),
                self.now(),
                ignored=self._ignored(),
            )
            if c.id != target.campaign.id
            and c.category_id == target.campaign.category_id
            and (not c.channels or slug in {s.lower() for s in c.channels})
        ]

    def _announce_watching(self, target, also: list[str]) -> None:
        channel, campaign = target.channel, target.campaign
        text = escape(channel.name or channel.slug)
        if channel.title:
            text += f": {escape(channel.title)}"
        self.discord.notify(
            "watching",
            text,
            f"{channel.slug}:{channel.livestream_id}",
            fields=[
                ("Game", escape(campaign.category_name)),
                ("Campaign", escape(campaign.name)),
                ("Reward", escape(target.reward.name)),
                ("Viewers", "" if channel.viewers is None else str(channel.viewers)),
                ("May also count for", ", ".join(escape(n) for n in also)),
            ],
            url=f"https://kick.com/{quote(channel.slug)}",
            image=self.thumbnail,  # the channel API's stream.kick.com one is blocked by Kick
        )

    def _announce_finish(self) -> None:
        now, ignored = self.now(), self._ignored()
        for campaign in self.campaigns:
            info = finish_info(campaign, now, ignored)
            if (
                info
                and not info["will_finish"]
                and campaign.id not in self.settings.disabled_campaigns
            ):
                self.discord.notify(
                    "wont_finish",
                    f"{escape(campaign.name)} will not finish: {info['needed_minutes']} min of "
                    f"watching left, it ends {campaign.ends_at:%Y-%m-%d %H:%M} UTC",
                    campaign.id,
                )

    async def _refresh_followed(self) -> None:
        # Optional preference: any failure, AuthError included, must not start a renewal.
        # The last good set stays, so a flaky endpoint does not flip the channel order.
        try:
            self.followed = await self.api.followed()
            self.followed_loaded = True
        except KickError as error:
            if not self._followed_warned:
                self._followed_warned = True
                log.warning("Could not read followed channels: %s", type(error).__name__)
        else:
            self._followed_warned = False

    async def _open_cases(self) -> None:  # noqa: C901
        """Open every claimable daily reward or case. Optional: any KickError, AuthError included,
        is logged and ignored, so it never clears the session or starts a backoff."""
        if not self.settings.open_cases:
            self.daily_left = self._daily_until = None
            return
        failed: int | str | None = None
        try:
            challenges = await self.api.challenges()
        except KickError as error:
            challenges, failed = [], error.status
            self._expire_daily()  # the last value stays until its period is over
        else:
            self._read_daily(challenges)
        for challenge in challenges:
            # Without ends_at the UTC day stands in for the period, so a daily case opens once a day.
            period = challenge.ends_at or f"{self.now():%Y-%m-%d}"
            key = (challenge.id, period)
            if challenge.status != "claimable" or key in self._cases_answered:
                continue  # an answered case is never sent again, even if Kick still lists it
            try:
                reward = await self.api.claim_challenge(challenge.id)
            except KickError as error:
                failed = error.status
                if error.status == 401 or error.status in REFUSED:
                    break  # Kick refuses us: more requests only make it worse
                if 400 <= error.status < 500 and error.status not in CASE_RETRY:
                    self._cases_answered.add(key)  # Kick refused this case: asking again won't help
                continue  # 0 (network), 5xx and CASE_RETRY: the next refresh tries again
            self._cases_answered.add(key)
            if reward is None:  # a 2xx without the success shape: not counted as opened
                failed = "unknown reply"
                continue
            self._report_case(challenge, reward, period)
        if failed is None:
            self._cases_warned = False
        elif not self._cases_warned:
            self._cases_warned = True
            log.warning("Could not open cases: %s", failed)

    def _read_daily(self, challenges: list[Challenge]) -> None:
        """daily_left: the most watch minutes an in-progress daily challenge still needs."""
        need = [
            (c.threshold - c.progress, c)
            for c in challenges
            if c.recurrence == "daily"
            and c.status == "in_progress"
            and c.threshold is not None
            and c.progress is not None
            and c.threshold > c.progress
        ]
        if not need:
            self.daily_left = self._daily_until = self._daily_pair = None
            return
        left, best = max(need, key=lambda n: n[0])
        now = self.now()
        # Without ends_at the UTC day is the period, as for the case keys in _open_cases.
        end = best.period_end or (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        if end != self._daily_until:
            self._daily_pair = None  # a new period logs its first reading
        self.daily_left, self._daily_until = left, end
        # One line per 30-minute step: the dashboard health line shows every reading.
        step = (best.progress // 30, best.threshold)
        if step != self._daily_pair:
            self._daily_pair = step
            log.info("Daily reward: %d/%d min", best.progress, best.threshold)

    def _expire_daily(self) -> None:
        """Drop daily_left once its period is over."""
        if self._daily_until is not None and self.now() >= self._daily_until:
            self.daily_left = self._daily_until = None

    def daily_minutes(self) -> int | None:
        """daily_left; None once its period is over, and while mining is stopped, paused or
        signed out (the snapshot shows this, so Main never shows minutes nothing earns)."""
        if self._daily_until is not None and self.now() >= self._daily_until:
            return None
        if self._halted():
            return None
        return self.daily_left

    def _report_case(self, challenge, reward, period: str) -> None:
        text = reward.text
        log.info("Opened case: %s -> %s", challenge.name, text)
        self._add_claim(
            self._claim_entry(
                {
                    "at": self.now().isoformat(),
                    "campaign": challenge.name,
                    "reward": text,
                    "source": "case",
                }
            )
        )
        if reward.duplicate_minutes is not None:
            bonus = f"+{reward.duplicate_minutes} min (duplicate)"
        else:
            bonus = f"+{reward.bonus_minutes} min" if reward.bonus_minutes else ""
        self.discord.notify(
            "claimed",
            f"Opened {escape(challenge.name)}: {escape(text)}",
            f"case-{challenge.id}-{period}",
            fields=[
                ("Case", escape(challenge.name)),
                # Kick sends no reward name: the text only when no other field says something
                ("Reward", "" if reward.rarity or bonus else escape(text)),
                ("Rarity", escape(reward.rarity)),
                ("Watch time bonus", bonus),
            ],
            image=reward.image,
        )

    def _report_claim(self, campaign: Campaign, reward) -> None:
        log.info("Claimed %s from %s", reward.name, campaign.name)
        self._record_claim(campaign, reward)
        self.discord.clear("needs_link", campaign.id)
        # Kick has no drop name apart from the reward, so Drop shows the tier.
        tier = next((n for n, r in enumerate(campaign.rewards, 1) if r.id == reward.id), 0)
        self.discord.notify(
            "claimed",
            f"Claimed {escape(reward.name)} ({escape(campaign.category_name)}, "
            f"{escape(campaign.name)})",
            reward.id,
            fields=[
                ("Campaign", escape(campaign.name)),
                ("Game", escape(campaign.category_name)),
                ("Drop", f"{tier} of {len(campaign.rewards)}" if tier else ""),
                ("Reward", escape(reward.name)),
            ],
            image=reward.image_url,
        )

    async def _claim(self, retry_unlinked: bool = True) -> None:
        claimable = to_claim(self.campaigns, self._ignored(), self.settings.disabled_campaigns)
        for campaign, reward in claimable:
            key = (campaign.id, reward.id)
            if key in self._claim_final or self._claim_next.get(key, 0) > self.monotonic():
                continue
            if not retry_unlinked and (campaign.connect_url or key in self._claim_warned):
                continue  # unlinked or refused: the pass after each refresh retries it
            result = await self.api.claim(campaign, reward)
            if result.ok:
                reward.claimed = True
                campaign.connect_url = ""
                self._report_claim(campaign, reward)
            else:
                self._claim_failed(campaign, reward, result)

    def _claim_failed(self, campaign: Campaign, reward: Reward, result: ClaimResult) -> None:
        """Ask for an account link, or warn once; an expired campaign also limits its retries."""
        key = (campaign.id, reward.id)
        if campaign.status == "expired":
            self._claim_next[key] = self.monotonic() + EXPIRED_CLAIM_RETRY
        if link := result.connect_url or (
            result.status == 400 and campaign.status == "active" and campaign.link_url
        ):
            # Kick answers an unlinked claim with a bare 400; the campaign list holds the link.
            # Not for an expired campaign: past the grace period a 400 is a plain refusal.
            if campaign.connect_url != link:
                log.info("Link your account to claim %s (%s)", campaign.name, result.message)
            campaign.connect_url = link
            text = (
                f"{escape(campaign.name)}: link your "
                f"{escape(campaign.organization or 'sponsor')} account to claim "
                f"{escape(reward.name)}"
            )
            if url := _http_url(link):
                text += f"\n{url}"
            self.discord.notify("needs_link", text, campaign.id)
        else:
            if key not in self._claim_warned:
                self._claim_warned.add(key)
                log.warning("Could not claim %s: %s", reward.name, result.message)
            if (
                campaign.status == "expired"
                and not campaign.connect_url  # a link asked while active: the user may link
                and 400 <= result.status < 500
                and result.status not in {401, 403, 429, *CASE_RETRY}
            ):
                # Kick lists closed campaigns for 30 days: a refusal is not sent again.
                self._claim_final.add(key)

    async def _stop_watch(self) -> None:
        task, self._watch_task, self._watch = self._watch_task, None, None
        self._lost = False
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.path, self.target, self.thumbnail = "", None, ""
        self.idle_channel = None
        self.channels, self.channels_at = [], None

    async def _start_watch(self, target: Target | ChannelInfo, path: str) -> bool:
        # The single place a watch starts: the old one is gone before the new one exists.
        # A ChannelInfo is an idle watch: websocket only, no target, no stall detector.
        await self._stop_watch()
        if self._halted():
            return False
        channel = target.channel if isinstance(target, Target) else target
        if path == "websocket":
            watch = self.viewer_factory(self.api, channel, on_lost=self._watch_lost)
        else:
            watch = self.browser_factory(channel)
        self._watch, self._watch_task = watch, asyncio.create_task(watch.run())
        self._live_checked = None
        if not isinstance(target, Target):
            self.idle_channel, self._idle_token = target, self.sessions.token()
            self._watch_task.add_done_callback(self._idle_ended)
            return True
        self.target, self.path = target, path
        self._watch_token = self.sessions.token()
        self._detector.reset(target.reward.minutes, self.monotonic())
        return True

    @staticmethod
    def _channel_rows(
        target: Target, seen: dict[str, list[LiveChannel]], thumbnail: str
    ) -> list[LiveChannel]:
        """The pick's list, with the target first when it is not in it (a followed or stack
        extra, or a pick). That row gets `thumbnail`, the livestream route's: the channel API's
        stream.kick.com one is blocked by Kick and would hide the hero picture."""
        rows = seen.get(target.campaign.id, [])
        info = target.channel
        if any(c.slug.lower() == info.slug.lower() for c in rows):
            return rows
        return [LiveChannel(info.slug, info.viewers, info.title, True, thumbnail), *rows]

    def queue(self) -> list[Campaign]:
        """The campaigns in the order `_select_and_watch` tries them."""
        return eligible(
            self.campaigns,
            set(self.settings.disabled_campaigns),
            self.now(),
            set(self.settings.preferred_campaigns),
            [g["id"] for g in self.settings.game_order],
            self.settings.unlisted,
            self._ignored(),
        )

    def _frame_note(self) -> str:
        """When Kick last sent a frame on the viewer socket: tells a dead socket from a refusal."""
        silent_for = getattr(self._watch, "silent_for", None)
        if silent_for is None:
            return ""
        silent = silent_for()
        if silent is None:
            return " (no frame from Kick since the watch started)"
        return f" (last frame from Kick {silent:.0f} s ago)"

    def _same_watch(self, target: Target) -> bool:
        current = self.target
        return (
            current is not None
            and self._watch_task is not None
            and not self._watch_task.done()
            and (current.campaign.id, current.reward.id, current.channel.slug)
            == (target.campaign.id, target.reward.id, target.channel.slug)
            and current.channel.livestream_id == target.channel.livestream_id
            and self._watch_token == self.sessions.token()
        )

    async def _select_and_watch(self) -> None:
        self._reselect = False
        self.skipped = {}
        seen: dict[str, list[LiveChannel]] = {}
        target = await pick_target(
            self.campaigns,
            set(self.settings.disabled_campaigns),
            self.api,
            self.failed,
            self.now(),
            self.monotonic(),
            preferred=set(self.settings.preferred_campaigns),
            skipped=self.skipped,
            followed=self.followed,
            game_order=[g["id"] for g in self.settings.game_order],
            unlisted=self.settings.unlisted,
            blocked=set(self.settings.blocked_channels),
            ignored=self._ignored(),
            overrides=self.settings.channel_overrides,
            seen=seen,
            current=self.target,
        )
        if target is None:
            if self.target is not None:
                await self._stop_watch()  # an idle watch waits for the lookups below
            await self._watch_idle(idle_text(set(self.skipped.values())))
            return
        if self._same_watch(target):
            self.target = target  # fresh campaign objects; path and stall window stay
        elif not await self._start_watch(target, "websocket"):
            return
        else:
            slug = target.channel.slug.lower()
            pick = (self.settings.channel_overrides.get(target.campaign.id) or "").lower()
            followed = slug in {f.lower() for f in self.followed}
            why = " (your pick)" if slug == pick else " (followed)" if followed else ""
            if also := self._also_counts(target):
                why += f", may also count for {', '.join(also)}"
            log.info("Watching %s for %s%s", target.channel.slug, target.campaign.name, why)
            try:
                self.thumbnail = await self.api.stream_thumbnail(target.channel.slug)
            except KickError as error:  # AuthError too: an optional picture never ends the session
                log.debug("Stream thumbnail failed: %s", type(error).__name__)
            self._announce_watching(target, also)
        self.channels, self.channels_at = (
            self._channel_rows(target, seen, self.thumbnail),
            self.now(),
        )
        self._set("watching")
        await self._poll_watch()

    async def _watch_idle(self, idle: str) -> None:
        channel = await self._idle_pick()
        if channel is None:
            self._daily_slug = None
            await self._stop_watch()
            self._set("idle", idle)
            await self._sleep(self.refresh_every)
            return
        current, task = self.idle_channel, self._watch_task
        if not (
            current is not None
            and task is not None
            and not task.done()
            and (current.slug, current.livestream_id) == (channel.slug, channel.livestream_id)
            # a renewal (daily check) since the start: the viewer holds the old session
            and self._idle_token == self.sessions.token()
        ):
            if not await self._start_watch(channel, "websocket"):
                return
            if not self._idle_daily:
                log.info("Nothing to mine, idle watching %s", channel.slug)
            elif channel.slug != self._daily_slug:
                log.info(
                    "Nothing live on your list or follows; watching %s for the daily reward "
                    "(%d min left)",
                    channel.slug,
                    self.daily_left,
                )
        self._daily_slug = channel.slug if self._idle_daily else None
        why = "for the daily reward" if self._idle_daily else "meanwhile"
        self._set("idle", f"{idle}; watching {channel.slug} {why}")
        await self._idle_wait()

    def _halted(self) -> bool:
        """Mining stopped, paused or signed out: the watch loops return to _loop."""
        return (
            not self.settings.mining_enabled
            or self._pause_end() is not None
            or not self.sessions.present
        )

    def _lost_due(self) -> float:
        """When a lost connection is checked: at once, or LIVENESS_EVERY after the last check."""
        return self._live_checked + LIVENESS_EVERY if self._live_checked is not None else 0

    def _liveness_due(self, now: float) -> bool:
        return self._lost and (
            self._live_checked is None or now - self._live_checked >= LIVENESS_EVERY
        )

    async def _sleep_polling(self, wake_at: float) -> bool:
        self._polling = True
        try:
            return await self._sleep(max(wake_at - self.monotonic(), 0))
        finally:
            self._polling = False

    async def _poll_watch(self) -> None:  # noqa: C901, PLR0912, PLR0915
        now = self.monotonic()
        deadline, next_poll = now + self.refresh_every, now + self.poll_every
        while self.monotonic() < deadline:
            wake_at = next_poll
            if self._lost:
                # A drop between two sleeps is checked at once, one inside the window when it ends.
                wake_at = min(next_poll, self._lost_due())
            woken = await self._sleep_polling(wake_at)
            if self._halted():
                return
            if self._reselect:
                return  # a changed preference: pick again; an unchanged target keeps its watch
            lost, now = self._lost, self.monotonic()
            if self._liveness_due(now):
                # The viewer dropped (live streams too): only ask Kick whether the stream is still there.
                self._lost, self._live_checked = False, now
                try:
                    reason = await self._invalid_reason()
                except AuthError:
                    raise
                except KickError as error:
                    # The regular poll asks again; a failed side check must not start a backoff.
                    log.warning("Liveness check failed: %s", kick_answer(error))
                    reason = None
                if reason is not None:
                    await self._leave(reason)
                    return
            if now < next_poll and not (woken and not lost):
                continue  # not poll time: a lost connection never counts as a poll
            next_poll = now + self.poll_every
            await self.api.progress(self.campaigns)
            self._record_kick_claims()
            self._announce_finish()
            await self._claim(retry_unlinked=False)
            self.on_change()
            self._live_checked = self.monotonic()
            try:
                reason = await self._invalid_reason()
            except AuthError:
                raise
            except KickError as error:
                # The pick keeps a watched channel through a failed lookup, so a raise here
                # would repeat every pass and the stall checks below, which end a dead watch,
                # would never run.
                log.warning("Channel check failed: %s", kick_answer(error))
                reason = None
            if reason is not None:
                await self._leave(reason)
                return
            slug = self.target.channel.slug
            reward = self._reward()
            task = self._watch_task
            if task.done():
                if not task.cancelled() and task.exception() is not None:
                    log.warning("Watch ended: %s", type(task.exception()).__name__)
                stalled = True
            else:
                stalled = self._detector.stalled(reward.minutes, self.monotonic())
            if not stalled:
                continue
            if self.path == "websocket":
                log.warning(
                    "No progress on %s, switching to the browser%s", slug, self._frame_note()
                )
                kept = self.channels, self.channels_at, self.thumbnail  # _stop_watch clears them
                if not await self._start_watch(self.target, "browser"):
                    return
                self.channels, self.channels_at, self.thumbnail = kept
            else:
                log.warning("No progress on %s in the browser either, trying another channel", slug)
                self.failed[slug] = self.monotonic()
                await self._stop_watch()
                return
        self._cache_ok = False  # the time ran out: the next pass is the timed refresh

    async def _idle_pick(self) -> ChannelInfo | None:  # noqa: PLR0911
        """The first live channel of idle_channels (or of IDLE_LOOKUPS followed ones when that
        list is empty, a window that moves on across passes). Optional: any KickError, AuthError
        included, skips the channel and never ends the session or starts a backoff; a 403 or 429
        also ends the lookups of this pass and keeps a running idle watch whose channel is still
        allowed (or a running daily fallback). Nothing live and no refusal: the daily fallback."""
        s = self.settings
        self._idle_daily = False
        if not s.idle_watch:
            return None
        candidates = s.idle_channels or sorted(self.followed, key=str.lower)
        allowed = [c for c in candidates if c.lower() not in s.blocked_channels]
        lookups, start = allowed, 0
        if not s.idle_channels and allowed:  # the list holds at most 20; follows have no limit
            start = self._idle_next % len(allowed)
            lookups = (allowed[start:] + allowed[:start])[:IDLE_LOOKUPS]
        for passed, slug in enumerate(lookups):
            # The next pass resumes here: a live or refused channel is asked first again, so the
            # idle watch does not hop between follows.
            self._idle_next = start + passed
            try:
                info = await self.api.channel(slug)
            except KickError as error:
                log.debug("Idle channel lookup failed: %s", type(error).__name__)
                if error.status in REFUSED:  # Kick refuses us: more lookups only make it worse
                    current, task = self.idle_channel, self._watch_task
                    if current is None or task is None or task.done():
                        return None
                    if current.slug.lower() in {c.lower() for c in allowed}:
                        return current
                    self._expire_daily()
                    if self._daily_fallback(current) and self.daily_minutes():
                        self._idle_daily = True
                        return current
                    return None
                continue
            if info.is_live and isinstance(info.livestream_id, int):  # the viewer needs the id
                return info
        self._idle_next = start + len(lookups)
        return await self._daily_pick()

    def _daily_fallback(self, channel: ChannelInfo) -> bool:
        """The idle channel is a daily fallback: neither listed nor followed, and not blocked."""
        s, slug = self.settings, channel.slug.lower()
        known = {c.lower() for c in [*s.idle_channels, *self.followed]}
        return slug not in known and slug not in s.blocked_channels

    async def _daily_pick(self) -> ChannelInfo | None:  # noqa: C901, PLR0911, PLR0912, PLR0915
        """A live channel from a category of the known campaigns while the daily reward still
        needs watch minutes. A running fallback is looked up once and kept while it is live (the
        search is sorted by viewers, so a new search would hop channels). Otherwise one category
        search per pass, the next category at the next pass when the search fails or nothing
        there is watchable, then channel lookups: IDLE_LOOKUPS per pass with the running one,
        each slug once. Optional like the idle lookups: no KickError raises; a 403 or 429 puts
        the category or channel on FAILED_COOLDOWN and ends the pass."""
        self._expire_daily()
        if not self.daily_minutes():
            return None
        s, clock = self.settings, self.monotonic()
        current, task = self.idle_channel, self._watch_task
        asked: set[str] = set()  # lowercased slugs looked up this pass, at most IDLE_LOOKUPS
        if (
            current is not None
            and task is not None
            and not task.done()
            and self._daily_fallback(current)
        ):
            asked.add(current.slug.lower())
            try:
                info = await self.api.channel(current.slug)
            except KickError as error:  # the viewer still runs: keep it
                log.debug("Daily fallback lookup failed: %s", type(error).__name__)
                self._idle_daily = True
                return current
            if info.is_live and isinstance(info.livestream_id, int):
                self._idle_daily = True
                return info
        # Watching in a category can earn progress on its campaigns, and to_claim claims any
        # finished reward, so disabled campaigns and skipped games never supply a category.
        # Expired ones may. Categories of the mining queue come first.
        listed = {g["id"] for g in s.game_order}
        rest = [
            c
            for c in self.campaigns
            if c.id not in s.disabled_campaigns
            and not unlisted_skipped(c.category_id, listed, s.unlisted)
        ]
        categories = list(dict.fromkeys(c.category_id for c in [*self.queue(), *rest]))
        categories = [c for c in categories if c is not None]
        if not categories:
            day = f"{self.now():%Y-%m-%d}"
            if self._daily_no_category != day:
                self._daily_no_category = day
                log.info("No category to find a channel for the daily reward")
            return None

        def cooling(key: str) -> bool:
            return clock - self.failed.get(key, float("-inf")) < FAILED_COOLDOWN

        start = self._daily_next % len(categories)
        category = next(
            (c for c in categories[start:] + categories[:start] if not cooling(f"category:{c}")),
            None,
        )
        if category is None:
            return None
        self._daily_next = categories.index(category)
        try:
            listing = await self.api.live_in_category(category)
        except KickError as error:
            log.debug("Daily fallback search failed: %s", type(error).__name__)
            if error.status in REFUSED:
                self.failed[f"category:{category}"] = clock
            else:  # 404, 5xx, network, 401: the next pass tries the next category
                self._daily_next += 1
            return None
        for slug in (c.slug for c in listing):
            if len(asked) >= IDLE_LOOKUPS:
                break
            if slug.lower() in asked or slug.lower() in s.blocked_channels or cooling(slug):
                continue
            asked.add(slug.lower())
            try:
                info = await self.api.channel(slug)
            except KickError as error:
                log.debug("Daily fallback lookup failed: %s", type(error).__name__)
                if error.status in REFUSED:
                    self.failed[slug] = clock
                    return None
                continue
            if info.is_live and isinstance(info.livestream_id, int):
                self._idle_daily = True
                return info
        self._daily_next += 1  # nothing watchable here: the next pass searches the next category
        return None

    async def _idle_wait(self) -> None:  # noqa: C901
        """Wait refresh_every beside the idle watch, with the poll loop's wake and liveness rules.
        An ended watch task ends the wait once per livestream, but not before poll_every: a viewer
        that dies at once must not turn the passes into a tight loop. A new session ends it too."""
        task, start, token = self._watch_task, self.monotonic(), self._idle_token
        channel = self.idle_channel
        stream = (channel.slug, channel.livestream_id) if channel is not None else None
        deadline = start + self.refresh_every
        while (now := self.monotonic()) < deadline:
            wake_at = deadline
            if (task is None or task.done()) and stream != self._idle_cut:
                wake_at = min(deadline, start + self.poll_every)
                if now >= wake_at:
                    self._idle_cut = stream  # a second death of this stream waits refresh_every
                    log.info("Idle watch ended, starting it again")
                    return
            if self._lost:
                wake_at = min(deadline, self._lost_due())
            await self._sleep_polling(wake_at)
            if self._halted():
                return
            if self._reselect:
                return
            if self.sessions.token() != token:
                # The running viewer holds a viewer token of the old session: start a new one.
                await self._stop_watch()
                return
            now = self.monotonic()
            if self._liveness_due(now):
                self._lost, self._live_checked = False, now
                channel = self.idle_channel
                try:
                    info = await self.api.channel(channel.slug)
                except KickError as error:  # AuthError too: the idle watch is optional
                    log.debug("Idle liveness check failed: %s", type(error).__name__)
                    continue
                if not info.is_live or info.livestream_id != channel.livestream_id:
                    log.info("Idle channel %s went offline", channel.slug)
                    await self._stop_watch()
                    return
        self._cache_ok = False  # the time ran out: the next pass is the timed refresh

    def _reward(self):
        campaign = next((c for c in self.campaigns if c.id == self.target.campaign.id), None)
        return (
            next((r for r in campaign.rewards if r.id == self.target.reward.id), None)
            if campaign
            else None
        )

    async def _leave(self, reason: str) -> None:
        """Stop a watch that _invalid_reason turned down, saying why in the log."""
        slug = self.target.channel.slug
        if reason == "offline":  # also a restarted stream: the old livestream id is gone
            log.info("%s went offline, picking the next channel", slug)
        elif reason == "category":
            log.info("%s changed category, picking the next channel", slug)
        else:  # also every finished tier, after which the same channel may be picked again
            log.info(
                "%s: %s is done or no longer available, picking again",
                slug,
                self.target.reward.name,
            )
        await self._stop_watch()

    async def _invalid_reason(self) -> str | None:
        """None while the target is still worth watching; else "offline" (stream ended or
        restarted), "category" or "campaign" (reward done, claimed, or campaign gone)."""
        target = self.target
        info = await self.api.channel(target.channel.slug)
        if not info.is_live or info.livestream_id != target.channel.livestream_id:
            return "offline"
        if target.campaign.category_id not in info.category_ids:
            return "category"
        campaign = next((c for c in self.campaigns if c.id == target.campaign.id), None)
        reward = self._reward()
        if (
            reward is not None
            and campaign is not None
            and campaign.is_open
            and campaign.id not in self.settings.disabled_campaigns
            and not reward.done
            and not reward.claimed
        ):
            return None
        return "campaign"

    async def _handle_auth(self, failed: str | None = None) -> None:
        await self._stop_watch()
        async with self._cookie_lock:  # a paste still being checked settles first
            before = self.sessions.token()
        if before is None:
            return  # logged out: no token is the cause, not an expiry
        if failed is not None and before != failed:
            return  # a newer session arrived since the failing request; the next pass tries it
        if (
            self._renewed_at is not None
            and self.monotonic() - self._renewed_at < self.refresh_every
        ):
            # A fresh session is rejected again (one endpoint answers 401): renewing launches
            # Chromium each time, so wait for the next refresh and keep the session.
            log.warning("Kick answered 401 right after a session renewal")
            self._auth_streak += 1
            if self._auth_streak >= AUTH_STREAK_MAX:
                # Renewing again would only start Chromium every refresh for nothing.
                async with self._cookie_lock:
                    if self.sessions.token() == before:
                        self.discord.notify(
                            "signed_out",
                            "Kick keeps rejecting the session. Sign in again.",
                            "session",
                        )
                        self.sessions.clear()
                self._auth_streak = 0
                return
            self._set("idle", "Kick keeps answering 401 after a renewal, retrying later")
            await self._sleep(self.refresh_every)
            return
        try:
            cookies = await self.renew(seed=self.sessions.cookies)
            async with self._cookie_lock:
                # A sign-out or a paste during the renewal wins over the profile's cookies.
                if self.sessions.token() == before:
                    await self._accept(cookies)
                    self._renewed_at = self.monotonic()
        except Exception as error:
            # Only the type: the text of a session error may carry cookie data.
            log.warning("Session renewal failed: %s", type(error).__name__)
            async with self._cookie_lock:
                if self.sessions.token() == before:  # a session saved meanwhile survives
                    self.discord.notify(
                        "signed_out", "The Kick session expired. Sign in to Kick again.", "session"
                    )
                    self.sessions.clear()

    def _warn_expiry(self) -> None:
        expires = session_expires(self.sessions.cookies or [])
        if expires is not None and expires - self.now() <= EXPIRY_WARN:
            verb = "expired" if expires <= self.now() else "expires"
            self.discord.notify(
                "signed_out",
                f"The Kick session {verb} on {expires:%Y-%m-%d %H:%M} UTC. "
                "Sign in again with the desktop helper or paste a new token.",
                "expiry",
            )
        else:
            self.discord.clear("signed_out", "expiry")

    async def _check_session_due(self) -> None:
        # Stop, Pause, a sign-out and the switch in Settings must not start a Chromium.
        s = self.settings
        if not (s.session_check and s.mining_enabled and self.sessions.present):
            return
        if self._pause_end():
            return
        checked = self._session_checked
        if checked is None or self.monotonic() - checked >= SESSION_CHECK_EVERY:
            await self._check_session()

    async def _check_session(self) -> None:
        """Renew the profile's session from the stored one; a failure never ends the session."""
        if self.path == "browser":  # the fallback browser holds the profile lock
            return
        seeded = self.sessions.cookies
        token = self.sessions.token()
        if token is None:
            return
        try:
            cookies = await self.renew(seed=seeded)
            old, new = session_expires(seeded or []), session_expires(cookies)
            async with self._cookie_lock:
                if self.sessions.token() == token:  # a sign-out or a paste meanwhile wins
                    if session_token(cookies) == token:
                        self.sessions.save(cookies)
                    else:
                        await self._accept(cookies)
                    self.session_check = self._expiry_text(old, new)
                    # renew_cookies hands back the profile right before kick.com opened
                    before = getattr(cookies, "before", None)
                    if before is not None and self._same_cookies(before, cookies):
                        self.session_check = (
                            "Session check: kick.com did not refresh any cookie "
                            f"(page may not have loaded); expiry {self._date(new)}"
                        )
                    log.info(self.session_check)
        except Exception as error:
            # Only the type: the text of a session error may carry cookie data.
            self.session_check = (
                f"Session check failed: {type(error).__name__}, kept the current session"
            )
            log.warning(self.session_check)
        self._session_checked = self.monotonic()
        self.session_checked_at = self.now()

    @staticmethod
    def _date(value: datetime | None) -> str:
        return f"{value:%Y-%m-%d %H:%M} UTC" if value else "unknown"

    @classmethod
    def _expiry_text(cls, old: datetime | None, new: datetime | None) -> str:
        if old is None and new is None:
            return "Session check: expiry unknown"
        if old == new:
            return f"Session check: expiry unchanged ({cls._date(new)})"
        return f"Session check: expiry {cls._date(old)} -> {cls._date(new)}"

    @staticmethod
    def _same_cookies(before: list[dict], read: list[dict]) -> bool:
        """The read-back holds the same cookies as the profile before kick.com opened, each with
        its value and expiry: the page set, changed and removed nothing."""

        def expiry(value):
            usable = isinstance(value, int | float) and not isinstance(value, bool)
            # whole seconds: Chromium may hand back a hair off what was set; -1: no expiry
            return round(value) if usable and math.isfinite(value) and value > 0 else None

        def by_key(cookies: list[dict]) -> dict:
            return {
                (c.get("name"), c.get("domain"), c.get("path", "/")): (
                    c.get("value"),
                    expiry(c.get("expires")),
                )
                for c in cookies
            }

        return by_key(before) == by_key(read)

    async def accept_cookies(self, cookies: list[dict]) -> None:
        async with self._cookie_lock:
            await self._accept(cookies)

    async def _accept(self, cookies: list[dict]) -> None:
        previous = self.sessions.cookies  # a rejected paste must not delete a working session
        before = self.sessions.token()
        self.sessions.save(cookies)
        try:
            await self.api.progress([])
        except BaseException:  # cancellation too: unchecked cookies must not stay stored
            if self.sessions.cookies is cookies:  # a sign-out meanwhile wins
                if previous:
                    self.sessions.save(previous)
                else:
                    self.sessions.clear()
            raise
        self._cache_ok = False  # a pasted session ends a Kick backoff even after a settings change
        if self.sessions.token() != before:
            self._reselect = True  # a running watch restarts on the new session at once
        self.wake()

    def set_discord(self, url: str | None = None, events: dict | None = None, remove: bool = False):
        """url is already validated by the caller; None keeps the stored one."""
        settings = self.settings
        before = settings.discord_url
        # no wake: the miner has nothing to redo
        self._change(
            wake=False,
            discord_url="" if remove else url or before,
            discord_events={**settings.discord_events, **(events or {})},
        )
        if settings.discord_url != before:
            self.discord.failing = 0  # a new address starts clean
        self.on_change()

    def _persist(self) -> None:
        self.settings.save(self.settings_path)
        self._cache_ok = True
        self.wake()

    def _fresh(self) -> bool:
        """The campaigns came from a successful refresh under RELOAD_EVERY ago, by this session."""
        if self._fetched is None:
            return False
        started, token = self._fetched
        return token == self.sessions.token() and self.monotonic() - started < RELOAD_EVERY

    def _change(self, *, wake: bool = True, **values) -> None:
        """Set settings fields and save; memory must match the file, so a failed save restores them.
        wake=False saves without `_persist` (no cached pass, no wake of the loop)."""
        before = {name: getattr(self.settings, name) for name in values}
        for name, value in values.items():
            setattr(self.settings, name, value)
        try:
            if wake:
                self._persist()
            else:
                self.settings.save(self.settings_path)
        except BaseException:
            for name, value in before.items():
                setattr(self.settings, name, value)
            raise

    def _set_listed(self, field: str, campaign_id: str, listed: bool) -> None:
        if all(c.id != campaign_id for c in self.campaigns):
            raise KeyError(campaign_id)
        # enabling or starring may change the winner: pick again at the next poll
        self._reselect = True
        ids = list(getattr(self.settings, field))
        if listed and campaign_id not in ids:
            ids.append(campaign_id)
        elif not listed and campaign_id in ids:
            ids.remove(campaign_id)
        self._change(**{field: ids})

    def set_enabled(self, campaign_id: str, enabled: bool) -> None:
        self._set_listed("disabled_campaigns", campaign_id, not enabled)

    def set_preferred(self, campaign_id: str, preferred: bool) -> None:
        self._set_listed("preferred_campaigns", campaign_id, preferred)

    def set_mining(self, game_order: list[dict], unlisted: str) -> None:
        self._reselect = True  # a new order may change the winner: pick again at the next poll
        self._change(game_order=[dict(g) for g in game_order], unlisted=unlisted)

    def set_channel(self, campaign_id: str, slug: str) -> None:
        """Pin the channel for one campaign; an empty slug clears it."""
        if all(c.id != campaign_id for c in self.campaigns):
            raise KeyError(campaign_id)
        overrides = self.settings.channel_overrides
        before = dict(overrides)
        if slug:
            overrides[campaign_id] = slug
        else:
            overrides.pop(campaign_id, None)
        self._reselect = True
        try:
            self._persist()
        except BaseException:
            overrides.clear()
            overrides.update(before)
            raise

    def _ignored(self) -> set[str]:
        return {n.lower() for n in self.settings.ignored_rewards}

    def _excluded(self) -> bool:
        """The settings now rule out the current target; checked without asking Kick."""
        t, s = self.target, self.settings
        if self.idle_channel is not None:
            return not s.idle_watch or self.idle_channel.slug.lower() in s.blocked_channels
        listed = {g["id"] for g in s.game_order}
        return t is not None and (
            t.channel.slug.lower() in s.blocked_channels
            or reward_key(t.reward.name) in self._ignored()
            or t.campaign.id in s.disabled_campaigns
            # same rule as selection.eligible: an empty list means no priority
            or unlisted_skipped(t.campaign.category_id, listed, s.unlisted)
        )

    def _set_names(self, field: str, names: list[str]) -> None:
        self._reselect = True  # the winner may change: pick again at the next poll
        self._change(**{field: list(names)})

    def set_open_cases(self, enabled: bool) -> None:
        self._change(wake=False, open_cases=enabled)  # no reselect: the next refresh applies it
        if not enabled:  # a running daily fallback stops at the next pass, cached or not
            self.daily_left = self._daily_until = None
        self.on_change()

    def set_session_check(self, enabled: bool) -> None:
        self._change(wake=False, session_check=enabled)  # no wake: the next pass applies it
        self.on_change()

    def set_idle_watch(self, enabled: bool) -> None:
        self._reselect = True  # on starts an idle watch, off ends it, without waiting a refresh
        self._change(idle_watch=enabled)

    def set_idle_channels(self, channels: list[str]) -> None:
        self._set_names("idle_channels", channels)

    def set_blocked(self, channels: list[str]) -> None:
        self._set_names("blocked_channels", channels)

    def set_ignored(self, rewards: list[str]) -> None:
        self._set_names("ignored_rewards", rewards)

    def _set_run(self, enabled: bool, paused_until: str) -> None:
        self._change(mining_enabled=enabled, paused_until=paused_until)

    def start(self) -> None:
        self._set_run(True, "")

    def stop(self) -> None:
        self._set_run(False, "")

    def pause(self, until: datetime) -> None:
        self._change(paused_until=until.isoformat())

    def reload(self) -> int:
        """Refresh now. Returns 0, or the seconds to wait when the last refresh began under 30 s ago."""
        if self._refresh_started is not None:
            left = RELOAD_EVERY - (self.monotonic() - self._refresh_started)
            if left > 0:
                return math.ceil(left)
        self._reselect = True  # ends a running watch poll loop so the refresh happens now
        self._cache_ok = False
        self.wake()
        return 0

    async def logout(self) -> None:
        # run() stops the watch; emptying it here would race with a poll in progress.
        self.sessions.clear()
        self.wake()


def log_crash(error: BaseException) -> None:
    """Log the type and traceback frames; the message may carry cookie data."""
    frames = "".join(traceback.format_tb(error.__traceback__))
    log.error("Miner crashed: %s\n%s", type(error).__name__, frames)
