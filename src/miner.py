import asyncio
import contextlib
import json
import logging
import math
import os
import time
import traceback
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

from src.auth.desktop import renew_cookies
from src.auth.session import SessionError, SessionStore, session_expires, session_token
from src.config import Settings, put_link_state, put_override, write_json
from src.discord import LASTING, DiscordNotifier, escape, stamp
from src.kick.api import ClaimResult
from src.kick.browser_watch import BrowserWatch
from src.kick.http import AuthError, KickError
from src.kick.models import (
    Campaign,
    Challenge,
    ChannelInfo,
    LiveChannel,
    Reward,
    _http_url,
    apply_progress,
    carry_progress,
    usable_list,
)
from src.kick.viewer import ViewerWatch
from src.selection import (
    FAILED_COOLDOWN,
    FINISH_GRACE,
    REFUSED,
    REST_TOGETHER,
    Ranking,
    StallDetector,
    Target,
    can_finish,
    finish_info,
    is_cooling,
    link_key,
    link_reason,
    pick_target,
    points_key,
    ranked,
    reachable_need,
    reward_key,
    skip_code,
    stuck_cause,
    to_claim,
    unlisted_skipped,
    wanted_tiers,
)


log = logging.getLogger(__name__)

CLAIM_HISTORY = 1000
BLOCKED_REASONS = {"all live channels are blocked", "all its channels are blocked"}
EMPTY_ANSWERS_KEPT = 2  # empty campaign lists in a row that keep the last full one
AUTH_STREAK_MAX = 3  # 401s right after a renewal before the session counts as dead
RELOAD_EVERY = 30  # seconds between manual reloads
LIVENESS_EVERY = 12  # our choice: one channel check per viewer handshake interval
SESSION_CHECK_EVERY = 86400  # our choice: renew the profile's session once a day
IDLE_LOOKUPS = 10  # our choice: channel lookups per pass for the idle watch
# our choice: of those, the top of the order, then 3 ranked and 2 unranked on rotating cursors
IDLE_TOP, IDLE_RANKED, IDLE_UNRANKED = 5, 3, 2
POINTS_FAILS = 3  # our choice: failed balance reads in a row that stop the reads
POINTS_PAUSE = 3600  # our choice: seconds without balance reads after that
POINTS_LOG_EVERY = 1800  # our choice: seconds between two balance log lines per channel
POINTS_FLAT_AFTER = (
    900  # our choice: a balance that has not risen after this long of watching is flat
)
EXPIRY_WARN = timedelta(days=3)  # our choice: warn when the session cookie ends within 3 days
# Our choice: 4xx that say "try again later" (request timeout, session expired, too early), so a
# case claim with one of them is retried at the next refresh like a 5xx.
CASE_RETRY = {408, 419, 425}
# our choice: seconds a case may stay flat on one fallback channel. Kick's update cadence for case
# progress is unmeasured; read it from the `Cases:` log line and adjust.
CASE_STALL = 2700
# our choice: longer than CASE_STALL, or two fallback channels would take turns every 45 minutes
CASE_COOLDOWN = 4 * CASE_STALL
IDLE_REFUSED = 3600  # our choice: seconds an idle channel Kick refused comes after the others
DEAD_COOLDOWN = 1800  # our choice: seconds a channel Kick answered 404 for is not looked up
LOOKUP_TTL = 20  # our choice: seconds one pass, or a burst of settings edits, shares its lookups
DAILY_CATEGORIES = 3  # our choice: empty categories the daily fallback goes through per pass
DAILY_LOOKUPS = (
    3  # our choice: lookups left for the daily fallback when the idle list took them all
)
BOUNDARY_FLOOR = 5  # our choice: seconds a wait lasts at least, however near the next boundary
# Our choice, after TwitchDropsMiner: two channels in a row without credit at the same minutes
# leave the campaign alone for this long.
UNCREDITED_RETRY = timedelta(hours=6)
# Our choice: how long a channel goes last in a campaign after a full stall there (seconds),
# if the campaign earned on another channel since.
STALLED_LAST = 4 * 3600
# Our choice: Kick lists closed campaigns for 30 days (docs.kick.com drops FAQ), so a failed
# claim on an expired one is retried at most this often (seconds).
EXPIRED_CLAIM_RETRY = 3600
# Our choice: seconds to the next try of an unlinked or refused claim of an active campaign.
CLAIM_BACKOFF = (300, 900, 1800, 3600)
CLAIM_TROUBLE = 3600  # our choice: seconds a claim fails before at_risk says so
CLAIM_TRIES = 3  # our choice: failed tries it takes, so two around an outage are not enough
DRAIN = 1.5  # seconds the Discord sender gets at shutdown
KICK_TROUBLE = 1800  # seconds without a good refresh before kick_trouble; our choice
# our choice: a can-finish campaign with no usable channel and less slack than this (minutes) is at risk
AT_RISK_SLACK = 120
# our choices: seconds a campaign the miner wants earns nothing before at_risk says so, and the
# shorter wait with less slack than this (minutes)
STUCK_AFTER, STUCK_SOON, STUCK_SLACK = 24 * 3600, 3600, 360
# our choice: what the time between two picks counts for at most (seconds; three refreshes), so a
# pause or an outage is no time without minutes
STUCK_GAP = 900
STUCK_TEXT = {
    "refused": "Kick refused its claim; ignore that reward on Inventory to mine the rest.",
    "credit": (
        "The miner watches for it, but Kick counts no minutes. Watch a channel for it yourself on "
        "kick.com: when Kick counts those minutes, the miner needs a repair."
    ),
    "search": (
        "The miner's search for its channels fails at Kick. Watch a channel for it yourself on "
        "kick.com; if this lasts, the miner needs a repair."
    ),
}
NO_CHANNEL = (  # skip reasons of a pick; "all live channels are blocked" is the owner's choice
    "no live channel",
    "its channels are live, but not in ",
    "channel lookup failed",
    "live channels on cooldown",
    "Kick refused the channel search",
)


def idle_text(reasons: set[str]) -> str:
    blocked = bool(reasons & BLOCKED_REASONS)
    ignored = "all remaining rewards are ignored" in reasons
    retry = f"{FAILED_COOLDOWN // 60} minutes"
    cooling = "live channels on cooldown" in reasons
    if "not in your priority list" in reasons and not cooling:
        idle = "No campaign of a game on your priority list has a live channel"
    elif reasons == {"all live channels are blocked"}:
        idle = "Every live channel of the enabled campaigns is blocked"
    elif reasons and reasons <= BLOCKED_REASONS:  # an empty set is a subset too
        idle = "Every channel of the enabled campaigns is blocked"
    elif reasons == {"all remaining rewards are ignored"}:
        idle = "Every remaining reward is ignored"
    elif blocked and ignored and reasons <= BLOCKED_REASONS | {"all remaining rewards are ignored"}:
        idle = "Blocked channels and ignored rewards leave nothing to watch"
    elif reasons == {"no progress credited; retrying later"}:
        idle = "Kick credited no progress on any campaign that is left; the miner retries later"
    elif reasons == {"Kick refused the channel search"}:
        idle = f"Kick refused the channel search; the miner asks again within {retry}"
    else:
        idle = "No live channel for any enabled campaign"
        if cooling:
            idle = f"No live channel is left to try; those that failed a moment ago get another try within {retry}"
        if "Kick refused the channel search" in reasons:
            idle += f"; Kick refused a channel search, retrying within {retry}"
    return idle


def untried_text(reasons: set[str]) -> str:
    """The idle reason when the ranking left out every campaign, so no channel was looked up.
    `reasons` are `ranked()`'s; what the owner can act on comes first."""
    codes = {skip_code(r) for r in reasons}
    unlisted = "not in your priority list"
    if "link" in codes:
        text = "No campaign can be mined: an account link is missing"
    elif "refused" in codes:
        text = "No campaign can be mined: Kick refused a claim"
    elif "uncredited" in codes:  # the miner retries these by itself
        text = idle_text({"no progress credited; retrying later"})
    elif unlisted not in reasons:  # blocked channels, ignored rewards
        text = idle_text(reasons)
    elif reasons == {unlisted}:
        text = "Every campaign left to mine is of a game not on your priority list"
    else:
        text = "Every campaign left to mine is blocked, ignored or not on your priority list"
    return text


def _quiet_kind(c: Campaign, now: datetime, settings: Settings) -> str:
    """Why the pick did not try this campaign: "ended", "claimed", "off" (the owner's choice,
    "off_later" before its start), "unreadable", "later", or "open" (a claim waits)."""
    if c.status == "expired" or (c.ends_at is not None and c.ends_at <= now):
        return "ended"
    if c.rewards and all(r.claimed for r in c.rewards):
        return "claimed"
    later = c.starts_at is not None and c.starts_at > now
    listed = {g["id"] for g in settings.game_order}
    ignored = {n.lower() for n in settings.ignored_rewards}
    if (
        c.id in settings.disabled_campaigns
        or (
            c.category_id is not None and unlisted_skipped(c.category_id, listed, settings.unlisted)
        )
        or (c.channels and {s.lower() for s in c.channels} <= set(settings.blocked_channels))
        or (c.rewards and all(r.claimed or reward_key(r.name) in ignored for r in c.rewards))
    ):
        return "off_later" if later else "off"
    if (
        c.status != "active"
        or c.category_id is None
        or not c.rewards
        or any(r.required_units <= 0 and not (r.claimed or r.done) for r in c.rewards)
    ):
        return "unreadable"
    return "later" if later else "open"


def no_campaign_text(
    campaigns: list[Campaign],
    now: datetime,
    settings: Settings,
    *,
    unreadable: bool = False,  # the last campaign list was not usable
    final: Set[tuple[str, str]] = frozenset(),
    refused: Set[str] = frozenset(),
) -> str:
    """The idle reason when the pick tried no campaign and has no skip reason either. The order
    of the branches is the precedence; "earned" comes last, when nothing else is left.
    `final`: (campaign, reward) claims Kick will never pay, `refused`: campaigns whose claim it
    refused."""
    if not campaigns:
        return "Kick lists no campaigns"
    kinds = {_quiet_kind(c, now, settings) for c in campaigns}
    ignored = {n.lower() for n in settings.ignored_rewards}
    waiting = [
        c
        for c, r in to_claim(campaigns, ignored, settings.disabled_campaigns)
        if (c.id, r.id) not in final
    ]
    if unreadable or "unreadable" in kinds:
        text = "Kick's campaign list cannot be read in full"
    elif any(c.connect_url for c in waiting):
        text = "Earned rewards cannot be claimed: an account link is missing"
    elif any(c.id in refused for c in waiting):
        text = "Earned rewards cannot be claimed: Kick refused the claim"
    elif waiting:
        text = "Earned rewards are waiting for their claim"
    elif kinds == {"ended"}:
        text = "Every campaign has ended"
    elif "off" in kinds or ("off_later" in kinds and "later" not in kinds):
        which = "open " if "off" in kinds else ""
        text = f"Every {which}campaign with a reward left is switched off or skipped"
    elif "later" in kinds:
        text = "No campaign with a reward left has started yet"
    else:
        text = "Everything is earned in the open campaigns"
    return text


def watchable(info: ChannelInfo | None) -> bool:
    """Live, with the livestream id the viewer needs."""
    return info is not None and info.is_live and isinstance(info.livestream_id, int)


def kick_answer(error: KickError) -> str:
    """What Kick answered, for a log line (never the body)."""
    if not error.status:  # KickHTTP uses 0 for a network failure after its retries
        return "network error"
    if error.status < 300:
        return f"HTTP {error.status}, not JSON"
    return f"HTTP {error.status}"


class PickOver(Exception):
    """Stop, Pause, Reload or a new choice came during a pick: its answer is not wanted any more."""


@dataclass
class Stuck:
    """How long a campaign the miner wants has earned nothing, as of its last pick."""

    cause: str = ""  # see stuck_cause
    at: float = math.inf  # monotonic time of that pick; inf while its clock waits
    slug: str = ""  # the channel last watched for it
    seen: dict[str, float] = field(default_factory=dict)  # reward id -> its highest progress
    total: float = 0  # seconds without minutes
    same: float = 0  # seconds with this cause
    fails: bool = False  # the last search for its channels failed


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
        self._idle_logged = ""  # the idle reason of the last log line
        self.idle_channel: ChannelInfo | None = None  # watched while nothing can be mined
        self._idle_token: str | None = None  # the session the idle watch started with
        self._idle_deaf: float | None = None  # monotonic time since when no frame reached it
        self._kick_failed_at: float | None = None  # monotonic time of the last failed refresh
        self._watch_token: str | None = None  # the session the campaign watch started with
        self.path = ""
        self.channels: list[LiveChannel] = []  # the target campaign's channels from the last pick
        self.channels_at: datetime | None = None
        self.thumbnail = ""  # the watched stream's working thumbnail, read once per watch
        self.followed: set[str] = set()
        self.followed_live: dict[str, bool | None] = {}  # lowercased slug -> Kick's live flag
        self.followed_loaded = (
            False  # True after the first successful read; a later failure keeps it
        )
        self._followed_warned = False
        # lowercased slug -> {"balance", "start" (at the watch's first reading), "since" (monotonic
        # time of it), "state": "unknown", "earning" or "flat"}
        self.points: dict[str, dict] = {}
        self._points_slug: str | None = None  # the channel the last reading belongs to
        self._points_fails = 0  # failed reads in a row
        self._points_off_until = 0.0  # monotonic time before which no balance is read
        self._points_logged: dict[str, float] = {}  # slug -> monotonic time of its last log line
        self._cases_warned = False
        # (id, period) Kick answered with a 2xx, or a 4xx other than 401, 403, 429 and CASE_RETRY
        self._cases_answered: set[tuple[str, str]] = set()
        self._cases_logged: set[tuple[str, str, str]] = set()  # (id, status, period) in the log
        self.last_refresh: datetime | None = None
        self.on_change: Callable[[], None] = lambda: None
        # lowercased slug, or "category:", "list:", "points:", "case:", "dead:" key -> monotonic time
        self.failed: dict[str, float] = {}
        self._refusals: dict[str, tuple[float, int]] = {}  # pick_target's own, see there
        # (campaign id, lowercased slug) -> monotonic time of its last full stall and the campaign's
        # minutes then, until the channel is watched again; see STALLED_LAST
        self._stalls: dict[tuple[str, str], tuple[float, int]] = {}
        # campaign id -> (minutes seen, first full stall there, end of the hold or None)
        self._uncredited: dict[str, tuple[int, datetime, datetime | None]] = {}
        self._infos: dict[str, ChannelInfo | None] = {}  # see _lookups
        self._listings: dict[int | None, list[LiveChannel]] = {}
        self._looked_up = 0.0  # monotonic time the two were last emptied
        self.settings_rev = (
            0  # counts saved settings changes, so the page knows which state has one
        )
        self.followed_rev = 0  # counts changes of what GET /api/followed answers
        self.skipped: dict[str, str] = {}  # campaign id -> why the last selection passed it over
        self.history_path = history_path
        self._backup_claims = False  # set by _load_claims when it dropped data
        self._claims_save_disabled = False  # the file could not be read: never write over it
        self._claims_dirty = False  # the last save failed: the next refresh tries again
        self.discord = discord or DiscordNotifier(settings)
        self.discord.on_change = lambda: self.on_change()  # noqa: PLW0108 late binding: create_app replaces on_change
        self._sender: asyncio.Task | None = None
        self._known_ids: set[str] | None = None  # campaign ids of earlier refreshes
        self.claims = self._load_claims()
        self._claim_warned: set[tuple[str, str]] = set()
        self._claim_next: dict[tuple[str, str], float] = {}  # no retry before (monotonic)
        self._claim_fails: dict[tuple[str, str], int] = {}  # active: refusals in a row
        # Claims Kick took, none again before (monotonic): its progress may show them later, and a
        # second one would read as a missing link. A reload or another claim leaves these alone.
        self._claim_taken: dict[tuple[str, str], float] = {}
        # (first failed try (monotonic), failed tries since, last HTTP status) of a claim
        self._claim_since: dict[tuple[str, str], tuple[float, int, int]] = {}
        self._listed_at: dict[str, float] = {}  # campaign id -> last refresh that had it
        self._claim_final: set[tuple[str, str]] = set()  # (campaign, reward) refused after expiry
        self._reselect = False
        self.refused: set[str] = set()  # campaign ids whose claim Kick refused (4xx)
        self._claimed_seen: set[str] | None = None  # claimed reward ids; None until a refresh
        self._link_logged: set[str] = set()  # campaign ids with a "Not mining" line this run
        self._refreshed_at: float | None = None  # monotonic time of the last good refresh
        self._refused_at: float | None = None  # monotonic time of the last 403 that ended a pass
        self._list_unusable = False  # the last refresh got an empty or unreadable campaign list
        self._active_since: float | None = None  # monotonic time mining last became active
        # (campaign id, cause kind) -> reaches whose at_risk was queued (None is a reach); kind
        # "claim" holds the ids of the rewards a claim message is about, "stuck" the causes
        # _warn_stuck told, and "link" only says that needs_link went out
        self._at_risk_sent: dict[tuple[str, str], set[str | None]] = {}
        self._stuck: dict[str, Stuck] = {}  # campaign id -> see _judge_stuck
        self._search_told = False  # a stuck message named the search, and it still fails
        self._could_finish: set[str] = set()  # campaigns that were on course at the last refresh
        self._cookie_lock = asyncio.Lock()  # accept_cookies callers must not interleave
        self._check_refused = False  # cookies under check failed since this pass began
        self._wake = asyncio.Event()
        self._polling = False  # the poll loop waits: only then may a lost connection wake it
        self._lost = False  # the viewer connection dropped since the loop last looked
        self._live_checked: float | None = None  # monotonic time of the last liveness check
        self._watch_task: asyncio.Task | None = None
        self._watch = None  # the object behind _watch_task (ViewerWatch or BrowserWatch)
        # where the next pass starts in the ranked rest ("r") and the unranked follows ("u")
        self._idle_cursor = {"r": 0, "u": 0}
        self._idle_cut: tuple[str, int | None] | None = None  # idle stream whose wait was cut
        self._detector = StallDetector()
        self._refresh_started: float | None = None
        # (start, token) of the last good refresh
        self._fetched: tuple[float, str | None] | None = None
        self._cache_ok = False  # a settings change woke the loop: the campaigns may be reused
        self._auth_streak = 0  # 401s after a renewal
        self._auth_retry_at = 0.0  # monotonic time before which a 401 does not add to the streak
        self._renewal_failures = 0  # renewals in a row that failed for a passing reason
        self._renew_failed_at: float | None = None  # monotonic time of the last failed renewal
        self._empty_answers = 0  # empty campaign answers kept in a row
        self._renewed_at: float | None = None  # monotonic time of the last good renewal
        self._session_checked: float | None = None  # monotonic time of the last daily check
        self.session_checked_at: datetime | None = None
        self.session_check = ""  # the last daily check's log text
        self.daily_left: int | None = None  # watch minutes the daily reward still needs
        self._daily_until: datetime | None = None  # end of the period daily_left belongs to
        self.daily_case = ""  # name of the case daily_left belongs to
        self.cases: list[Challenge] = []  # in-progress cases of the last good read
        self._cases_day = ""  # UTC day the `Cases:` line was logged
        self._case_seen: dict[str, int] = {}  # last progress per case
        self._case_changed_at: dict[str, float] = {}  # case -> monotonic time first seen or changed
        self._case_changes: dict[str, tuple[str, int]] = {}  # case -> (UTC day, changes logged)
        self._case_rising: set[str] = set()  # seen rising while a viewer ran: a watch case
        # non-daily or event cases left after two stalls, until they move or their period changes
        self._case_idle: set[str] = set()
        self._case_period: dict[str, str] = {}  # last period end per case
        self._case_clock: dict[str, tuple[str, float]] = {}  # case -> (channel, flat since)
        self._case_stalls: dict[str, int] = {}
        self._case_warned: set[str] = set()
        self._daily_pair: tuple[int, int] | None = None  # (30-minute step, threshold) last logged
        self._daily_next = 0  # where the next daily fallback search starts in the categories
        self._daily_slug: str | None = None  # the daily fallback channel last logged
        self._daily_no_category = ""  # UTC day "no category" was logged
        self._idle_daily = False  # the last _idle_pick result came from the daily fallback
        self._daily_refused = False  # Kick refused a request of the last _daily_pick
        self._daily_gone = False  # it got a 404 for the running daily fallback

    def _load_claims(self) -> list[dict]:
        if self.history_path is None or not self.history_path.exists():
            return []
        keys = ("at", "campaign", "reward")
        # History is not worth refusing to start for, unlike settings.
        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, list):
                raise ValueError("unexpected shape")
        except OSError as error:  # the file may be fine: a save would replace it with less
            log.warning("Claim history unreadable, not saving it: %s", type(error).__name__)
            self._claims_save_disabled = True
            return []
        except (ValueError, RecursionError) as error:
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
        if self.history_path is None or self._claims_save_disabled:
            return
        self._claims_dirty = True
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            if self._backup_claims:  # keep the damaged original before the first overwrite
                self._quarantine_claims(self.history_path)
            write_json(self.history_path, self.claims)
        except OSError as error:
            log.warning("Could not save claim history: %s", type(error).__name__)
        else:
            self._claims_dirty = False

    def _quarantine_claims(self, path: Path) -> None:
        """Copy the damaged file to .bad, never over an earlier copy. An error stops the save."""
        if path.exists():
            raw, bad = path.read_bytes(), path.with_name(path.name + ".bad")
            dest = bad
            try:
                copy = dest.open("xb")
            except FileExistsError:
                dest = bad.with_name(f"{bad.name}.{time.time_ns()}")
                copy = dest.open("xb")
            try:
                with copy:
                    copy.write(raw)
                    copy.flush()
                    os.fsync(copy.fileno())
            except OSError:
                dest.unlink(missing_ok=True)
                raise
        self._backup_claims = False

    def cooldowns(self) -> list[tuple[str, int]]:
        now = self.monotonic()
        left = [
            (slug, round(FAILED_COOLDOWN - (now - at)))
            for slug, at in self.failed.items()
            if ":" not in slug  # "category:<id>", "list:<id>" and the like are not channels
        ]
        return [(slug, seconds) for slug, seconds in left if seconds > 0]

    @staticmethod
    def _cooldown(key: str) -> float:
        kinds = {"case": CASE_COOLDOWN, "dead": DEAD_COOLDOWN, "idle": IDLE_REFUSED}
        return kinds.get(key.partition(":")[0], FAILED_COOLDOWN) if ":" in key else FAILED_COOLDOWN

    def _cooling(self, key: str) -> bool:
        return is_cooling(self.failed, key, self.monotonic(), self._cooldown(key))

    def _lookups(self) -> tuple[dict[str, ChannelInfo | None], dict[int | None, list[LiveChannel]]]:
        """The channel and category answers of the last LOOKUP_TTL seconds, shared by every pick."""
        if self.monotonic() - self._looked_up >= LOOKUP_TTL:
            self._forget_lookups()
        return self._infos, self._listings

    def _forget_lookups(self) -> None:
        self._infos, self._listings, self._looked_up = {}, {}, self.monotonic()

    def _check_wanted(self) -> None:
        """Before each lookup of a pick: one without an answer takes most of a minute, and a pick
        has dozens."""
        if self._reselect or self._halted():
            raise PickOver

    async def _search(self, category_id: int) -> list[LiveChannel]:
        """A category search for a pick."""
        self._check_wanted()
        return await self.api.live_in_category(category_id)

    async def _channel(self, slug: str) -> ChannelInfo:
        """A lookup for a pick. A channel Kick answers 404 for (deleted, renamed) keeps that
        answer for DEAD_COOLDOWN."""
        key = f"dead:{slug.lower()}"
        self._check_wanted()
        if self._cooling(key):
            raise KickError(404)
        try:
            return await self.api.channel(slug)
        except KickError as error:
            if error.status == 404:
                self.failed[key] = self.monotonic()
            raise

    def _held(self) -> dict[str, datetime]:
        now = self.now()
        return {cid: end for cid, (_, _, end) in self._uncredited.items() if end and end > now}

    def _note_uncredited(self, campaign: Campaign, reward: Reward) -> None:
        """A channel ran a full stall on both watch paths. The second one at the same minutes
        holds the campaign, but never past the last moment its reward can still be reached."""
        now, minutes = self.now(), sum(r.minutes for r in campaign.rewards)
        seen = self._uncredited.get(campaign.id)
        if seen is None or seen[0] != minutes or now - seen[1] > UNCREDITED_RETRY:
            self._uncredited[campaign.id] = (minutes, now, None)
            return
        end = now + UNCREDITED_RETRY
        if campaign.ends_at is not None:
            left = reward.required_units - reward.minutes
            end = min(end, campaign.ends_at - timedelta(minutes=left + 30))
        if end > now:
            self._uncredited[campaign.id] = (minutes, seen[1], end)
            log.info(
                "Kick credits no progress for %s on two channels, retrying after %s UTC",
                campaign.name,
                f"{end.astimezone(UTC):%Y-%m-%d %H:%M}",
            )

    def _stalled(self) -> set[tuple[str, str]]:
        """The (campaign id, slug) pairs that go last: the campaign earned since the channel's stall,
        so another channel was credited. While Kick credits nobody a stall proves nothing."""
        clock = self.monotonic()
        minutes = {c.id: sum(r.minutes for r in c.rewards) for c in self.campaigns}
        return {
            k
            for k, (at, seen) in self._stalls.items()
            if clock - at < STALLED_LAST and minutes.get(k[0], 0) > seen
        }

    def _drop_credited(self) -> None:
        """Progress moved: the campaign counts again, hold or not."""
        for campaign in self.campaigns:
            seen = self._uncredited.get(campaign.id)
            if seen is not None and seen[0] != sum(r.minutes for r in campaign.rewards):
                del self._uncredited[campaign.id]

    def _next_boundary(self) -> float:
        """Monotonic time of the next moment a pick can turn out differently without a new answer
        of Kick: a campaign starts, the target's ends, a hold or cooldown is over."""
        now, clock, s = self.now(), self.monotonic(), self.settings
        listed = {g["id"] for g in s.game_order}
        times = [
            c.starts_at
            for c in self.campaigns
            if c.id not in s.disabled_campaigns
            and not unlisted_skipped(c.category_id, listed, s.unlisted)
        ]
        times += self._held().values()
        if self.target is not None:
            times.append(self.target.campaign.ends_at)
        # one second past it, so the pass does not run just before
        waits = [(t - now).total_seconds() + 1 for t in times if t is not None and t > now]
        waits += [
            at + FAILED_COOLDOWN - clock
            for key, at in self.failed.items()
            if ":" not in key or key.startswith(("category:", "list:"))
        ]
        return clock + max(BOUNDARY_FLOOR, min((w for w in waits if w > 0), default=math.inf))

    def _prune_state(self) -> None:
        """Forget what no longer matters, so days of running do not pile it up. A campaign is
        gone after a day off the list: one partial list of Kick must not end a hold or wait."""
        clock = self.monotonic()
        self._listed_at.update(dict.fromkeys((c.id for c in self.campaigns), clock))
        self._listed_at = {cid: at for cid, at in self._listed_at.items() if clock - at < 86400}
        ids = self._listed_at.keys()
        for key in [k for k, at in self.failed.items() if clock - at >= self._cooldown(k)]:
            del self.failed[key]
        # longer than the longest rest (REST_TOGETHER and one cooldown), so the next try still counts
        kept = 2 * REST_TOGETHER
        self._refusals = {k: v for k, v in self._refusals.items() if clock - v[0] < kept}
        self._stalls = {k: v for k, v in self._stalls.items() if clock - v[0] < STALLED_LAST}
        self._uncredited = {cid: v for cid, v in self._uncredited.items() if cid in ids}
        self._stuck = {cid: v for cid, v in self._stuck.items() if cid in ids}
        self._link_logged &= ids
        for by_key in (
            self._claim_next,
            self._claim_fails,
            self._claim_taken,
            self._claim_since,
            self._at_risk_sent,
        ):
            for key in [k for k in by_key if k[0] not in ids]:
                del by_key[key]
        self._claim_warned = {k for k in self._claim_warned if k[0] in ids}
        self._claim_final = {k for k in self._claim_final if k[0] in ids}
        channel = self.target.channel if self.target else self.idle_channel
        known = {f.lower() for f in self.followed} | set(self.settings.idle_channels)
        known |= {channel.slug.lower()} if channel else set()
        for slug, at in list(self._points_logged.items()):
            if slug not in known and clock - at >= 86400:
                del self._points_logged[slug]
                self.points.pop(slug, None)
                self.followed_rev += 1
        self._prune_cases()

    def _prune_cases(self) -> None:
        """Cases whose period ended over two days ago (ISO texts sort by date)."""
        old, listed = f"{self.now() - timedelta(days=2):%Y-%m-%d}", {c.id for c in self.cases}
        gone = {i for i, period in self._case_period.items() if period[:10] < old} - listed
        for by_id in (
            self._case_seen,
            self._case_changed_at,
            self._case_changes,
            self._case_period,
            self._case_clock,
            self._case_stalls,
        ):
            for case_id in gone & by_id.keys():
                del by_id[case_id]
        for ids in (self._case_rising, self._case_idle, self._case_warned):
            ids -= gone
        self._cases_answered = {k for k in self._cases_answered if k[1][:10] >= old}
        self._cases_logged = {k for k in self._cases_logged if k[2][:10] >= old}

    def _clear_blocks(self) -> None:
        """Every wait the miner set itself: a manual reload tries all of it again."""
        self.failed.clear()
        self._refusals.clear()
        self._uncredited.clear()
        self._stalls.clear()
        self._claim_next.clear()
        self._claim_fails.clear()
        self._points_fails, self._points_off_until = 0, 0.0
        self._case_idle.clear()
        self._case_stalls.clear()
        self._forget_lookups()

    def _clear_runtime_state(self) -> None:
        """Forget what belongs to the Kick account: it signed out, or another one may be in."""
        self._clear_blocks()
        self.discord.withdraw(LASTING - {"claimed"})  # nothing about this account may ping later
        self.discord.forget("claimed")
        self.campaigns, self.skipped, self.cases = [], {}, []
        self.followed, self.followed_live, self.followed_loaded = set(), {}, False
        self.daily_left = self._daily_until = self._daily_pair = None
        self.daily_case, self._cases_day, self._points_slug = "", "", None
        self._claimed_seen = self._fetched = None
        self._auth_streak, self._auth_retry_at = 0, 0.0
        for kept in (
            self.points,
            self._points_logged,
            self.refused,
            self._claim_warned,
            self._claim_final,
            self._claim_taken,
            self._claim_since,
            self._link_logged,
            self._at_risk_sent,
            self._stuck,
            self._could_finish,
            self._cases_answered,
            self._cases_logged,
            self._case_seen,
            self._case_changed_at,
            self._case_changes,
            self._case_rising,
            self._case_period,
            self._case_clock,
            self._case_warned,
        ):
            kept.clear()
        self.followed_rev += 1

    def stall_status(self) -> tuple[float, float] | None:
        """Seconds without progress on the current watch and the stall window, if watching."""
        if self.target is None:
            return None
        reward = self._reward()
        if reward is not None and reward.minutes != self._detector.minutes:
            self._detector.reset(reward.minutes, self.monotonic())  # no poll has seen it yet
            return 0.0, self._detector.window
        return self.monotonic() - self._detector.since, self._detector.window

    def _pause_end(self) -> datetime | None:
        if not self.settings.paused_until:
            return None
        try:
            until = datetime.fromisoformat(self.settings.paused_until)
        except ValueError:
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

    def _watch_ended(self, task: asyncio.Task) -> None:
        # Only the current watch, and only while a poll loop sleeps; _stop_watch drops the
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
            if self.settings.discord_url and not self.discord.failing:
                # A claim made just before the stop. The queue says nothing about a message
                # being sent right now, so this waits whenever Discord is set up.
                await asyncio.wait({self._sender}, timeout=DRAIN)
            self._sender.cancel()
            await asyncio.gather(self._sender, return_exceptions=True)
            await self.discord.close()

    async def _hold(self) -> bool:
        """Sleep while mining may not run: paused, stopped or signed out. False when it may."""
        until = self._pause_end()
        if until is None and self.settings.paused_until:
            self.settings.paused_until = ""
            try:
                self._save_settings()
            except OSError as error:
                log.warning("Could not save settings: %s", type(error).__name__)
        if until is None and self.settings.mining_enabled and self.sessions.present:
            return False
        await self._stop_watch()
        self.skipped, self._active_since, self._idle_deaf = {}, None, None
        self.discord.rearm("kick_trouble", "403")  # no pass ends now, so none can end the outage
        # no claim is tried now: the hour starts over at the next failed try; a claim refused for
        # good gets no more tries, so it keeps its time
        self._claim_since = {
            k: (first if k in self._claim_final else math.inf, 0, status)
            for k, (first, _, status) in self._claim_since.items()
        }
        if until is not None:
            # Same as stopped: no watch, no claims; the sleep ends when the pause does.
            # The state first: while the window closes, nothing may take it for needs_login.
            self._set("paused", f"Paused until {until.astimezone(UTC):%H:%M} UTC")
            await self.login.cancel()
            await self._sleep(max(0.0, (until - self.now()).total_seconds()))
        elif not self.settings.mining_enabled:
            self._set("stopped")
            await self.login.cancel()
            await self._sleep(None)
        else:
            self._set("needs_login", "Sign in to Kick")
            self.login.request_login()
            await self._sleep(None)
        return True

    def _say_signed_out(self) -> None:
        """Only the owner can sign in; with mining off there is nothing to say."""
        if self.settings.mining_enabled and not self.sessions.present:
            self.discord.notify(
                "signed_out", "Not signed in to Kick. Sign in on the dashboard.", "session"
            )

    async def _loop(self) -> None:
        self.sessions.load()
        self._seed_session_check()
        self._say_signed_out()
        while True:
            if await self._hold():
                continue
            self._check_kick_trouble()
            used = self.sessions.token()  # the token this pass sends, for _handle_auth
            self._check_refused = False
            try:
                # A settings change reselects from the cached campaigns while the last refresh
                # is under RELOAD_EVERY old; the timed refresh and reload() still ask Kick.
                cached = self._cache_ok and self._fresh()
                self._cache_ok = False
                if self.state in ("paused", "stopped") or not cached and self.state != "watching":
                    self._set("refreshing")
                if not cached:
                    try:
                        await self._refresh()
                    except KickError:
                        # Kick itself is out, not one refused channel of a pick: that one comes
                        # back every ten minutes and would keep a deaf idle viewer untold
                        self._kick_failed_at = self.monotonic()
                        raise
                    if self.sessions.token() != used:
                        continue  # a sign-out or another session: these answers are not its own
                await self._claim(retry_unlinked=not cached)  # cached: no repeat POST per change
                self._auth_streak = 0  # claims are the call that kept answering 401
                if not cached:
                    await self._open_cases()
                with contextlib.suppress(PickOver):
                    await self._select_and_watch()
                self._pass_done(cached)
                await self._check_session_due()
            except AuthError:
                await self._handle_auth(used)
            except KickError as error:
                # The watch keeps running: the next pass finds it with _same_watch.
                await self._kick_backoff(error, used)

    def _pass_done(self, cached: bool) -> None:
        """A pass that finished without a KickError. Only it ends a 403 outage: the pick of a good
        refresh can still be refused. Not at once: the passes while a refused channel rests go
        well, and its next try would send the same message again."""
        if self._refused_at is None or self.monotonic() - self._refused_at >= KICK_TROUBLE:
            self.discord.clear("kick_trouble", "403")
        silent_for = getattr(self._watch, "silent_for", None)
        silent = silent_for() if silent_for is not None else None
        if silent is not None and silent < KICK_TROUBLE:  # any viewer that hears Kick ends it
            self.discord.clear("kick_trouble", "viewer")
        # Refresh and claims took the session, and so did the watch's polls when it polled
        # (a wake before the first poll still resets; that only delays a sign-out).
        if not cached:
            self._renewal_failures = 0

    def _check_kick_trouble(self) -> None:
        """kick_trouble once when mining is active and no refresh with a usable campaign list
        went through for KICK_TROUBLE. A pause, stop or sign-out restarts the clock, so a resume
        does not alert at once."""
        now = self.monotonic()
        if self._active_since is None:
            self._active_since = now
        since = max(self._active_since, self._refreshed_at or 0.0)
        if now - since >= KICK_TROUBLE:
            minutes = int((now - since) // 60)
            cause = (
                f"Kick's campaign list is empty or unreadable: no usable one for {minutes} minutes."
                if self._list_unusable
                else f"No successful Kick refresh for {minutes} minutes."
            )
            self.discord.notify("kick_trouble", f"{cause} Mining continues to retry.", "kick")

    async def _kick_backoff(self, error: KickError, used: str | None) -> None:
        if error.status == 403:
            self._refused_at = self.monotonic()
            # Any call can answer 403, the unauthenticated channel search included.
            reason = (
                "Kick refused the request (403). The miner retries; if this lasts, "
                "paste a fresh session token in Settings."
            )
            self.discord.notify(  # no mention: a 403 cycle with good refreshes between would ping again and again
                "kick_trouble",
                "Kick refused the request (403). If this lasts, paste a fresh session token.",
                "403",
            )
        else:
            reason = f"Kick unavailable ({error.status}), retrying"
        self._set("idle", reason)
        # A settings change must not shorten the backoff; reload(), a new session,
        # stop or pause still end it.
        loop = asyncio.get_running_loop()
        wait = max(self.refresh_every, min(error.retry_after or 0, 3600))
        end = loop.time() + wait
        while (left := end - loop.time()) > 0:
            await self._sleep(left)
            if self._excluded():  # blocked, ignored or disabled while waiting
                await self._stop_watch()
                self.on_change()
            s = self.settings
            if not (
                self._cache_ok
                and self.sessions.token() == used
                and s.mining_enabled
                and not s.paused_until
            ):
                break

    async def _fetch(self) -> tuple[list[Campaign], object]:
        """The campaigns and the raw progress, read side by side. A 401 is raised before any
        other error: it renews the session, the rest only waits."""
        answers = await asyncio.gather(
            self.api.campaigns(), self.api.progress_raw(), return_exceptions=True
        )
        errors = [a for a in answers if isinstance(a, BaseException)]
        if errors:
            raise next((e for e in errors if isinstance(e, AuthError)), errors[0])
        return answers[0], answers[1]

    async def _refresh(self) -> None:
        self._refresh_started = started = self.monotonic()
        token = self.sessions.token()
        links = {c.id: c.connect_url for c in self.campaigns}
        # cleared before the fetch: a refresh that fails is not the list's fault
        was_unusable, self._list_unusable = self._list_unusable, False
        campaigns, progress = await self._fetch()
        if self.sessions.token() != token:
            return
        listed = bool(campaigns)
        self._list_unusable = not usable_list(campaigns)  # before the old list may replace it
        if self._list_unusable and not was_unusable:
            log.warning("Kick's campaign list is empty or unreadable")
        # our choice: one or two empty answers after a full list are a glitch, the third is real
        if not campaigns and self.campaigns and self._empty_answers < EMPTY_ANSWERS_KEPT:
            self._empty_answers += 1
            log.warning("Kick listed no campaigns, keeping the last list")
            campaigns = self.campaigns
        elif campaigns:
            self._empty_answers = 0
        carry_progress(self.campaigns, campaigns)
        apply_progress(campaigns, progress)
        ignored = self._ignored()
        for campaign in campaigns:
            # Keep the link only while a reward waits; a claim made on kick.com clears it.
            waiting = any(
                r.done and not r.claimed and reward_key(r.name) not in ignored
                for r in campaign.rewards
            )
            campaign.connect_url = links.get(campaign.id, "") if waiting else ""
        self.campaigns, self.last_refresh = campaigns, self.now()
        self._forget_lookups()
        self._drop_credited()
        self._refresh_links(listed=bool(listed))
        self.discord.clear("signed_out", "session")  # Kick answered: the session works
        if not self._list_unusable:
            self._refreshed_at = self.monotonic()
            self.discord.clear("kick_trouble", "kick")
        self._warn_expiry()
        self._announce_campaigns()
        self._announce_finish(risk=False)
        self._record_kick_claims()
        if self.sessions.unsaved and not self._cookie_lock.locked():  # locked: cookies on trial
            self.sessions.keep(self.sessions.cookies)
        if self._claims_dirty:
            self._save_claims()
        await asyncio.gather(self._refresh_followed(), self._refresh_points())
        if listed:
            self._prune_state()
        self._fetched = (started, token)  # only a refresh that got through is reusable
        self._cache_ok = False  # a change made while it ran is already covered by this pass

    def _refresh_links(self, *, listed: bool = True) -> None:
        """Derive refusals and link states from the new list, before the first claim pass."""
        ignored, states = self._ignored(), self.settings.link_state
        claimable_ids = {c.id for c, _ in to_claim(self.campaigns, ignored)}
        self.refused &= claimable_ids
        open_ids = {c.id for c in self.campaigns if c.status == "active"}
        # Kick opened the campaign again: what it refused after the end can be claimed
        for key in [k for k in self._claim_final if k[0] in open_ids]:
            self._claim_final.discard(key)
            self._claim_next.pop(key, None)
        if listed:
            # Drop claim waits for campaigns no longer waiting to claim: if they reappear
            # (un-ignored reward or partial list recovery), re-test the claim immediately so
            # refusal/unlinked state is restored before mining resumes.
            for key in [k for k in self._claim_next if k[0] not in claimable_ids]:
                self._claim_next.pop(key, None)
                self._claim_fails.pop(key, None)
        claimed, changes = self._claimed_keys(), {}
        for campaign in self.campaigns:  # an absent key with a claimed reward is linked
            key = link_key(campaign)
            if key not in states and key in claimed:
                changes[key] = "linked"
        changes |= dict.fromkeys(self._newly_claimed(), "linked")
        pending = {
            link_key(c)
            for c, _ in to_claim(self.campaigns, ignored, self.settings.disabled_campaigns)
            if c.status == "active"
        }
        for key, state in (states | changes).items():  # claim-set unlinked: test the next one again
            if state == "unlinked" and key not in pending:
                changes[key] = None
        self._link(changes)

    def _claimed_keys(self) -> set[str]:
        """The link keys of the sponsors with a claimed reward."""
        return {
            link_key(c) for c in self.campaigns if c.link_url and any(r.claimed for r in c.rewards)
        }

    def _newly_claimed(self) -> set[str]:
        """A reward new to the claimed ids was claimed by hand (or by us): its sponsor is linked,
        and its other claims need not wait for their next try."""
        ids = {r.id for c in self.campaigns for r in c.rewards if r.claimed}
        seen, keys = self._claimed_seen, set()
        if seen is not None:
            keys = {
                link_key(c)
                for c in self.campaigns
                if c.link_url and any(r.claimed and r.id not in seen for r in c.rewards)
            }
            ids |= seen
        self._claimed_seen = ids
        for campaign in self.campaigns:
            linked = campaign.status == "active" and link_key(campaign) in keys
            for reward in campaign.rewards:
                if linked or reward.claimed:  # claimed elsewhere: its own wait is over too
                    self._claim_next.pop((campaign.id, reward.id), None)
                    self._claim_fails.pop((campaign.id, reward.id), None)
        return keys

    def _note_claimed(self) -> None:
        self._link(dict.fromkeys(self._newly_claimed(), "linked"))

    def _announce_campaigns(self) -> None:
        waiting = {c.id for c, _ in to_claim(self.campaigns, self._ignored())}
        for campaign in self.campaigns:
            # one list without the campaign forgets its link: that is no reason to ask again
            if not campaign.connect_url and campaign.id not in waiting:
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

    def _also_counts(self, target: Target, ranking: Ranking | None = None) -> list[str]:
        """Other open campaigns of the target's game the channel may also count for: Kick credits
        every campaign running on the watched channel (docs.kick.com drops FAQ), not seen live."""
        slug = target.channel.slug.lower()
        return [
            c.name
            for c in (ranking or self.ranking()).order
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
            url=f"https://kick.com/{quote(channel.slug, safe='')}",
            image=self.thumbnail,  # the channel API's stream.kick.com one is blocked by Kick
        )

    def _announce_finish(self, risk: bool = True) -> None:
        """risk=False from _refresh: the pick that follows warns with the target it chooses."""
        now, ignored = self.now(), self._ignored()
        ranking = self.ranking()  # only campaigns the miner would mine: not skipped, refused or off
        for campaign in ranking.order:
            info = finish_info(campaign, now, ignored)
            if info and not info["will_finish"]:
                self.discord.notify(
                    "wont_finish",
                    f"{escape(campaign.name)} will not finish: {info['needed_minutes']} min of "
                    f"watching left, it ends {campaign.ends_at:%Y-%m-%d %H:%M} UTC",
                    campaign.id,
                    fields=self._risk_fields(
                        campaign, info["needed_minutes"], self._reach(campaign)
                    ),
                )
        if risk:
            self._warn_at_risk(ranking, None, self.target.campaign.id if self.target else None)
        self._warn_left_course(now, ignored, ranking.skipped)

    def _warn_left_course(
        self, now: datetime, ignored: frozenset[str] | set[str], skipped: Mapping[str, str]
    ) -> None:
        """at_risk for a campaign that was on course at the last refresh and no longer is, unless
        wont_finish says so. Counts every enabled campaign, except those the owner excluded."""
        on_course, blocked = set(), set(self.settings.blocked_channels)
        for campaign in self.campaigns:
            info = finish_info(campaign, now, ignored)
            if info is None or campaign.id in self.settings.disabled_campaigns:
                continue
            # anything the miner will not mine (the "Will not finish" rule) never warns here; a
            # refused claim has its own message
            if campaign.id in skipped or (
                campaign.channels and {s.lower() for s in campaign.channels} <= blocked
            ):
                continue
            if self.skipped.get(campaign.id) in BLOCKED_REASONS:
                # only this pick's say-so: stay on course, so it warns once the reason is gone
                if campaign.id in self._could_finish:
                    on_course.add(campaign.id)
                continue
            if info["will_finish"]:
                on_course.add(campaign.id)
            elif campaign.id in self._could_finish and not self.settings.discord_events.get(
                "wont_finish"
            ):
                self._at_risk(
                    campaign,
                    "left_course",
                    "it can no longer finish in time.",
                    self._reach(campaign),
                )
        self._could_finish = on_course

    def _room(self, campaign: Campaign) -> float:
        """Minutes from now (or its start) to the end of the campaign, grace included; inf without an end."""
        if campaign.ends_at is None:
            return float("inf")
        now = self.now()
        return (
            campaign.ends_at + FINISH_GRACE - max(now, campaign.starts_at or now)
        ).total_seconds() / 60

    def _reach(self, campaign: Campaign) -> str | None:
        """The largest wanted reward that still fits before the campaign ends."""
        tiers, room = wanted_tiers(campaign, self._ignored()), self._room(campaign)
        return next((name for gap, name in reversed(tiers.items()) if gap <= room), None)

    def _risk_fields(
        self, campaign: Campaign, left: int, reach: str | None
    ) -> list[tuple[str, str]]:
        return [
            ("Campaign", escape(campaign.name)),
            ("Game", escape(campaign.category_name)),
            # not escaped: Discord must render it
            ("Ends", stamp(campaign.ends_at) if campaign.ends_at else ""),
            ("Watching left", f"{left} min"),
            ("Still reaches", escape(reach) if reach else "none"),
        ]

    def _risk_cause(
        self, campaign: Campaign, blocker: Campaign | None, watching: str | None
    ) -> str:
        if blocker is None:
            return "several higher campaigns leave no time for it."
        name, s = escape(blocker.name), self.settings
        if watching == campaign.id:
            return f"fine while {name} has no live channel."
        if blocker.id in s.preferred_campaigns:
            advice = f"Disable {name}."
        else:
            advice = "Star it to put it first."
        return f"{name} comes first and leaves no time for it. {advice}"

    def _warn_at_risk(
        self,
        ranking: Ranking,
        passed: Mapping[str, str] | None = None,
        watching: str | None = None,
    ) -> None:
        """at_risk from the schedule (`ranking`), refused claims and, after a pick, its skip reasons.
        `watching` is the campaign being watched (after a pick: the one it chose)."""
        now, ignored = self.now(), self._ignored()
        by_id = {c.id: c for c in self.campaigns}
        for cid, risk in ranking.at_risk.items():
            campaign, blocker = by_id[cid], by_id.get(risk.blocker or "")
            if blocker is not None and (  # one stream counting for both: the schedule is too strict
                campaign.category_id == blocker.category_id
                and (
                    not campaign.channels
                    or not blocker.channels
                    or {s.lower() for s in campaign.channels}
                    & {s.lower() for s in blocker.channels}
                )
            ):
                continue
            # each distinct advice (blocker, being watched or not) goes out once per reach
            fine = (
                watching == campaign.id and blocker is not None
            )  # one message, whatever the reach
            kind = f"schedule:{risk.blocker}:{'fine' if fine else 'blocked'}"
            self._at_risk(
                campaign, kind, self._risk_cause(campaign, blocker, watching), risk.reach, fine
            )
        for cid, reason in ranking.skipped.items():
            sent = self._at_risk_sent
            if (
                reason == "Kick refused its claim"
                and by_id[cid].ends_at is not None
                # not after the message about a stuck claim of this campaign
                and ((cid, "claim") not in sent or (cid, "refused") in sent)
            ):
                self._at_risk(
                    by_id[cid],
                    "refused",
                    f"{escape(reason)}; ignore that reward on Inventory to mine the rest.",
                    self._reach(by_id[cid]),
                )
                # the refused rewards: no other claim message until one of them is solved.
                # A reload empties _claim_fails; never mark an empty set, nothing would end it.
                waits = {r.id for _, r in to_claim([by_id[cid]], ignored)}
                failed: set[str | None] = {
                    r for c, r in self._claim_fails if c == cid and r in waits
                } or {r for c, r in self._claim_since if c == cid and r in waits}
                if failed and (cid, "refused") in sent:
                    sent.setdefault((cid, "claim"), failed)
        for cid, reason in (passed or {}).items():
            campaign = by_id[cid]
            if (
                cid not in ranking.skipped
                and campaign.ends_at is not None
                and reason.startswith(NO_CHANNEL)
                and can_finish(campaign, now, ignored)
                and self._room(campaign) - reachable_need(campaign, now, ignored) < AT_RISK_SLACK
            ):
                self._at_risk(campaign, "no_channel", f"{escape(reason)}.", self._reach(campaign))
        if passed is not None and not self._list_unusable:
            self._judge_stuck(ranking, passed, watching)

    def _judge_stuck(
        self, ranking: Ranking, passed: Mapping[str, str], watching: str | None
    ) -> None:
        """After a pick: at_risk for a campaign that earned nothing for too long by a cause the
        owner or a repair can change. After any other pick its clock waits: most channels are off
        the air for a part of each day. One campaign missing from Kick's list keeps it,
        _prune_state ends that."""
        clock = self.monotonic()
        # also the campaigns a link, a refusal or a hold keeps out, where they would come
        full = self.ranking(stuck=True) if ranking.skipped else ranking
        place = {c.id: i for i, c in enumerate(full.order)}
        first = place.get(watching or "", math.inf)
        self._search_told = self._search_told and any(s.fails for s in self._stuck.values())
        for campaign in self.campaigns:
            cid = campaign.id
            was = self._stuck.pop(cid, None) or Stuck()
            cause = self._stuck_cause(campaign, passed.get(cid, ""), cid == watching, was.slug)
            seen = {  # the highest: after an answer without progress no rise
                r.id: max(r.progress, was.seen.get(r.id, 0)) for r in campaign.rewards
            }
            risen = bool(was.seen) and any(p > was.seen.get(rid, 0) for rid, p in seen.items())
            solved = was.cause in ("link", "refused") and cause != was.cause
            if risen or solved:
                self._unsay_stuck(cid)
            if cid not in place:  # over, or the owner's choice
                continue
            if risen:
                was.total = was.same = 0
            if not cause or (cid in ranking.skipped and first < place[cid]):  # or not its turn
                if was.cause:
                    # what comes back must last its hour again
                    was.at, was.seen, was.same = math.inf, seen, 0
                    searched = cid == watching or (cid in passed and cid not in ranking.skipped)
                    was.fails = was.fails and not searched
                    self._stuck[cid] = was
                continue
            now = self._stuck[cid] = Stuck(cause, clock, was.slug, seen)
            now.fails = cause == "search"
            # a solved link or refusal starts over; a search that fails now and then does not
            if was.cause == cause or {was.cause, cause} == {"search", "credit"}:
                step = 0 if risen else max(0, min(clock - was.at, STUCK_GAP))
                now.total = was.total + step
                now.same = was.same + step if was.cause == cause else 0
            if self._stuck_too_long(campaign, now):
                self._warn_stuck(campaign, now)

    def _unsay_stuck(self, cid: str) -> None:
        """Its message is not true any more: when nobody read it yet, it was never said."""
        if self.discord.clear("at_risk", f"{cid}:stuck"):
            said = self._at_risk_sent.pop((cid, "stuck"), ())
            self._search_told = self._search_told and "search" not in said

    def _judge_refused(self, ranking: Ranking) -> None:
        """_judge_stuck for a pick that a 403 or 429 ended: it kept the miner from every campaign up
        to the running watch."""
        if self._reselect or self._halted() or self._list_unusable:
            return
        watched = self.target.campaign.id if self.target else None
        ahead = [c.id for c in ranking.order]
        ahead = ahead[: ahead.index(watched)] if watched in ahead else ahead
        refused = dict.fromkeys(ahead, "Kick refused the channel search")
        self._judge_stuck(ranking, refused | self.skipped, watched)

    def _stuck_cause(self, campaign: Campaign, reason: str, watched: bool, slug: str) -> str:
        """stuck_cause with what the pick of this pass knows; `slug`: last watched for it."""
        listing = self._listings.get(campaign.category_id, ())
        own = campaign.channels or [c.slug for c in listing]
        cause = stuck_cause(
            reason,
            watched=watched,
            rests=self._cooling(slug),
            # a list of which every channel is gone (404) is an answer too
            answered=any(self._infos.get(s.lower()) for s in own)
            or (bool(own) and all(self._cooling(f"dead:{s}") for s in own)),
        )
        # the owner said not to link that one
        will_not = self.settings.link_state.get(link_key(campaign)) == "owner_unlinked"
        return "" if cause in ("link", "refused") and will_not else cause

    def _stuck_too_long(self, campaign: Campaign, stuck: Stuck) -> bool:
        """Also False while another message about the same campaign says what to do."""
        now, ignored, sent = self.now(), self._ignored(), self._at_risk_sent
        slack = self._room(campaign) - reachable_need(campaign, now, ignored)
        cid, cause, told = campaign.id, stuck.cause, sent.keys()
        said = sent.get((cid, "stuck"), set())
        # one sponsor, or one search that fails for every game, is one message
        shared = (cause == "search" and self._search_told) or (
            cause == "link"
            and any(link_key(campaign) in v for (_, kind), v in sent.items() if kind == "stuck")
        )
        return (
            stuck.total >= (STUCK_SOON if slack < STUCK_SLACK else STUCK_AFTER)
            and stuck.same >= STUCK_SOON  # a watch that has just begun gets its time
            and can_finish(campaign, now, ignored)
            and not (shared or cause in said or {cause, *said} >= {"search", "credit"})
            and (cid, "claim") not in told  # gone once that claim is solved
            and not ((cid, "refused") in told and cid in self.refused)
            and not (
                (cid, "link") in told
                and campaign.connect_url
                and self.settings.discord_events.get("needs_link")  # else it may be withdrawn
            )
            # the pick's own message about a failing search
            and not (
                cause == "search" and self._reach(campaign) in sent.get((cid, "no_channel"), ())
            )
        )

    def _warn_stuck(self, campaign: Campaign, stuck: Stuck) -> None:
        hours = int(stuck.total // 3600)
        why = STUCK_TEXT.get(stuck.cause) or (
            f"Your {escape(campaign.organization or 'sponsor')} account is not linked. Link it "
            "and the miner goes on by itself."
        )
        text = (
            f"{escape(campaign.name)} is at risk: it earned nothing for over "
            f"{f'{hours} hours' if hours > 1 else 'an hour'}. {why}"
        )
        if stuck.cause == "link" and (url := _http_url(campaign.connect_url or campaign.link_url)):
            text += f"\n{url}"
        ends, key = campaign.ends_at, f"{campaign.id}:stuck"
        left = reachable_need(campaign, self.now(), self._ignored())
        self._unsay_stuck(campaign.id)  # one message at a time: that of an earlier cause goes
        if self.discord.notify(
            "at_risk",
            text,
            key,
            fields=self._risk_fields(campaign, left, self._reach(campaign)),
            plain=f"{text} (it ends {ends:%Y-%m-%d %H:%M} UTC)" if ends else text,
        ):
            told = self._at_risk_sent.setdefault((campaign.id, "stuck"), set())
            told.add(stuck.cause)
            if stuck.cause == "link":
                told.add(link_key(campaign))  # Kick's next list may lack this campaign
            self._search_told = self._search_told or stuck.cause == "search"

    def _at_risk(
        self, campaign: Campaign, kind: str, cause: str, reach: str | None, once: bool = False
    ) -> None:
        """Queue one at_risk per campaign for each (cause kind, reach) ever sent (`once`: per kind, whatever the reach); only a queued message is recorded."""
        if campaign.ends_at is None:
            return
        key, seen = (campaign.id, kind), None if once else reach
        if seen in self._at_risk_sent.get(key, ()):
            return
        now = self.now()
        self.discord.rearm("at_risk", campaign.id)
        text = f"{escape(campaign.name)} is at risk: {cause}"
        left = reachable_need(campaign, now, self._ignored())
        if self.discord.notify(
            "at_risk",
            text,
            campaign.id,
            fields=self._risk_fields(campaign, left, reach),
            plain=f"{text} (it ends {campaign.ends_at:%Y-%m-%d %H:%M} UTC)",
        ):
            self._at_risk_sent.setdefault(key, set()).add(seen)

    async def _refresh_followed(self) -> None:
        # Optional preference: any failure, AuthError included, must not start a renewal.
        # The last good set stays, so a flaky endpoint does not flip the channel order.
        try:
            flags = await self.api.followed()
            followed, live = set(flags), {k.lower(): v for k, v in flags.items()}
            self.followed_loaded = True
        except KickError as error:
            followed, live = self.followed, {}  # offline flags are only as old as their read
            if not self._followed_warned:
                self._followed_warned = True
                log.warning("Could not read followed channels: %s", type(error).__name__)
        else:
            self._followed_warned = False
        if (followed, live) != (self.followed, self.followed_live):
            self.followed, self.followed_live = followed, live
            self.followed_rev += 1

    async def _refresh_points(self) -> None:
        """One balance read per refresh, for the watched or idle channel. Optional like followed:
        any KickError, AuthError included, never starts a renewal or backoff (type only in logs).
        A 403 or 429 cools the channel down; POINTS_FAILS failed reads in a row (an unknown reply
        shape counts) stop the reads for POINTS_PAUSE."""
        channel = self.target.channel if self.target is not None else self.idle_channel
        clock = self.monotonic()
        if channel is None or clock < self._points_off_until:
            return
        slug = channel.slug.lower()
        if self._cooling(f"points:{slug}"):
            return
        try:
            balance = await self.api.points(channel.slug)
        except KickError as error:
            balance = None
            log.debug("Channel points read failed: %s", type(error).__name__)
            if error.status in REFUSED:
                self.failed[f"points:{slug}"] = clock
        if balance is None:
            self._points_fails += 1
            if self._points_fails >= POINTS_FAILS:
                self._points_fails, self._points_off_until = 0, clock + POINTS_PAUSE
                log.info(
                    "Channel points reads stopped for %d minutes after %d failed reads",
                    POINTS_PAUSE // 60,
                    POINTS_FAILS,
                )
            return
        self._points_fails = 0
        self._note_points(slug, balance, clock)

    def _note_points(self, slug: str, balance: int, clock: float) -> None:
        entry = self.points.get(slug)
        before = entry and (entry["balance"], entry["state"])
        if entry is None or self._points_slug != slug:  # a new watch: the gain counts from here
            state = entry["state"] if entry else "unknown"
            entry = self.points[slug] = {
                "balance": balance,
                "start": balance,
                "since": clock,
                "state": state,
            }
        entry["balance"], self._points_slug = balance, slug
        if balance < entry["start"]:  # a redemption: the gain counts from the lower balance
            entry["start"], entry["since"] = balance, clock
        if balance > entry["start"]:
            entry["state"] = "earning"
        elif clock - entry["since"] >= POINTS_FLAT_AFTER:
            entry["state"] = "flat"
        if before != (entry["balance"], entry["state"]):
            self.followed_rev += 1
        last = self._points_logged.get(slug)
        if last is None or clock - last >= POINTS_LOG_EVERY:
            self._points_logged[slug] = clock
            log.info(
                "Channel points on %s: %d (+%d this watch)", slug, balance, balance - entry["start"]
            )

    async def _open_cases(self) -> None:  # noqa: C901, PLR0912
        """Open every claimable daily reward or case. Optional: any KickError, AuthError included,
        is logged and ignored, so it never clears the session or starts a backoff."""
        if not self.settings.open_cases:
            self.daily_left = self._daily_until = None
            self.cases = []
            return
        failed: int | str | None = None
        # _clear_runtime_state replaces the list: the answer under way is then the old account's
        token, campaigns = self.sessions.token(), self.campaigns

        def stopped() -> bool:  # the switch went off or the account left while Kick answered
            return not self.settings.open_cases or self.sessions.token() != token

        try:
            challenges = await self.api.challenges()
        except KickError as error:
            challenges, failed = [], error.status
            self._expire_daily()  # the last value stays until its period is over
        else:
            if stopped():
                return  # the cases were cleared: do not put them back
            self._read_cases(challenges)
        # Without ends_at the UTC day stands in for the period, so a daily case opens once a day.
        today = f"{self.now():%Y-%m-%d}"
        for challenge in challenges:  # logged before claiming: a refusal ends the claim loop
            self._log_case(challenge, challenge.ends_at or today)
        for challenge in challenges:
            period = challenge.ends_at or today
            key = (challenge.id, period)
            if challenge.status != "claimable" or key in self._cases_answered:
                continue  # an answered case is never sent again, even if Kick still lists it
            if stopped():
                break
            try:
                reward = await self.api.claim_challenge(challenge.id)
            except KickError as error:
                failed = error.status
                if (
                    error.status == 401
                    or error.status in REFUSED
                    or self.campaigns is not campaigns
                ):
                    break  # Kick refuses us: more requests only make it worse
                if 400 <= error.status < 500 and error.status not in CASE_RETRY:
                    self._cases_answered.add(key)  # Kick refused this case: asking again won't help
                continue  # 0 (network), 5xx and CASE_RETRY: the next refresh tries again
            if self.campaigns is not campaigns:
                break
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

    def _log_case(self, c: Challenge, period: str) -> None:
        """Every listed case once per status and period, whatever its status: a case the miner
        skips (an unknown status, a non-watch condition) still shows in the log."""
        seen = (c.id, c.status, period)
        if seen in self._cases_logged:
            return
        self._cases_logged.add(seen)

        def clean(text: str, size: int) -> str:  # Kick text: one printable line, bounded
            return "".join(ch for ch in " ".join(text.split()) if ch.isprintable())[:size]

        tags = ", ".join(
            [c.status or "?", c.recurrence or "?"]
            + ["featured"] * c.featured
            + ["event"] * c.seasonal
            + [f"until {period}"]
        )
        about = clean(c.description, 200)
        log.info(
            "Case seen: %s (%s)%s", clean(c.name, 80), clean(tags, 120), about and f": {about}"
        )

    def _read_cases(self, challenges: list[Challenge]) -> None:
        """daily_left: the most watch minutes a counted case still needs. A daily or featured case
        always counts; any other counts once its progress was seen rising while a viewer ran. A case
        that stays flat for CASE_STALL on one channel cools that channel as a fallback (the
        second time a non-daily or event case is left until it moves or its period changes);
        during other watches a flat daily or featured case only warns. A case whose period end
        has passed is not counted."""
        now = self.now()
        self.cases = [
            c
            for c in challenges
            if c.status == "in_progress" and c.threshold is not None and c.progress is not None
        ]
        if self.cases and self._cases_day != (day := f"{now:%Y-%m-%d}"):
            self._cases_day = day
            text = ", ".join(
                f"{c.name} {c.progress}/{c.threshold} min ({c.recurrence})" for c in self.cases
            )
            log.info("Cases: %s", text)
        task, slug = self._watch_task, None
        if task is not None and not task.done():
            channel = self.target.channel if self.target else self.idle_channel
            slug = channel.slug if channel else None
        clock = self.monotonic()
        need = []
        for c in self.cases:
            self._case_seen_at(c, slug, clock)
            if c.threshold <= c.progress or not self._counts(c):
                continue
            # A stale period (its end passed) would end the daily minutes of every case, and its
            # flat time is no evidence either.
            stale = c.period_end is not None and c.period_end <= now
            if slug and not stale:
                self._case_flat(c, slug)
            else:
                self._case_clock.pop(c.id, None)
            if self._counts(c) and not stale:  # _case_flat may have left it
                need.append((c.threshold - c.progress, c))
        if not need:
            self.daily_left = self._daily_until = self._daily_pair = None
            self.daily_case = ""
            return
        left, best = max(need, key=lambda n: n[0])
        self.daily_case = best.name
        # Without ends_at the UTC day is the period, as for the case keys in _open_cases.
        end = best.period_end or (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        if end != self._daily_until:
            self._daily_pair = None  # a new period logs its first reading
        self.daily_left, self._daily_until = left, end
        # One line per 30-minute step: the dashboard's Daily case fact shows every reading.
        step = (best.progress // 30, best.threshold)
        if step != self._daily_pair:
            self._daily_pair = step
            log.info("%s: %d/%d min", best.name, best.progress, best.threshold)

    def _case_seen_at(self, c: Challenge, slug: str | None, clock: float) -> None:
        """A changed progress restarts the case: a rise while a viewer ran, and no faster than
        the minutes since its last change (a watch case cannot; Kick may add minutes in
        batches), makes a non-daily case count; a drop (a new period) forgets that. The first two changes of a UTC day are logged
        at INFO to show Kick's update cadence, later ones at DEBUG. A new period gives a left
        case another try: Kick may keep the id and a progress of 0 from one day to the next."""
        period = c.ends_at or f"{self.now():%Y-%m-%d}"
        if self._case_period.setdefault(c.id, period) != period:
            self._case_period[c.id] = period
            self._case_idle.discard(c.id)
            self._case_stalls.pop(c.id, None)
            self._case_clock.pop(c.id, None)  # set at the leave: it would count a stall at once
        before = self._case_seen.get(c.id)
        self._case_seen[c.id] = c.progress
        if before is None:
            self._case_changed_at[c.id] = clock
            return
        if c.progress == before:
            return
        today = f"{self.now():%Y-%m-%d}"
        day, count = self._case_changes.get(c.id, ("", 0))
        count = count + 1 if day == today else 1
        self._case_changes[c.id] = (today, count)
        since = clock - self._case_changed_at.get(c.id, clock)
        log.log(
            logging.INFO if count <= 2 else logging.DEBUG,
            "%s progress %d -> %d after %d s",
            c.name,
            before,
            c.progress,
            since,
        )
        self._case_changed_at[c.id] = clock
        self._case_idle.discard(c.id)
        self._case_stalls.pop(c.id, None)
        self._case_warned.discard(c.id)
        self._case_clock.pop(c.id, None)
        if c.progress < before:
            self._case_rising.discard(c.id)
        elif slug and c.progress - before <= since / 60 + 1:
            self._case_rising.add(c.id)

    def _counts(self, c: Challenge) -> bool:
        return c.id not in self._case_idle and (c.always_counts or c.id in self._case_rising)

    def _case_flat(self, c: Challenge, slug: str) -> None:
        """The case has not moved for CASE_STALL on this channel. As the daily fallback the
        channel is cooled (`case:<slug>`, read only by _daily_pick); a non-daily or event case is
        left the second time. Mining and ranked or followed idle watches are never cooled."""
        now = self.monotonic()
        since = self._case_clock.get(c.id)
        if since is None or since[0] != slug:
            self._case_clock[c.id] = (slug, now)
            self._case_warned.discard(c.id)  # the warning is once per case and channel
            return
        if now - since[1] < CASE_STALL:
            return
        if not (self._idle_daily and self.target is None):
            if c.always_counts and c.id not in self._case_warned:
                self._case_warned.add(c.id)
                log.warning("%s has not moved for %d min on %s", c.name, CASE_STALL // 60, slug)
            return
        self._case_clock[c.id] = (slug, now)
        stalls = self._case_stalls[c.id] = self._case_stalls.get(c.id, 0) + 1
        # An event crate may count only in some categories: leave it like any non-daily case,
        # whatever its recurrence. The plain daily reward (no active_period) counts on any
        # stream and is never left.
        if (c.recurrence != "daily" or c.seasonal) and stalls >= 2:
            self._case_idle.add(c.id)
            log.info(
                "%s does not count watch time, leaving it until it moves or its next period",
                c.name,
            )
        else:
            self.failed[f"case:{slug.lower()}"] = now
            self._daily_next += 1  # the same category would offer its next channel
            log.info("%s does not count watch time on %s, trying another channel", c.name, slug)

    def case_rows(self) -> list[dict]:
        """The open cases for the snapshot; one whose period is over is dropped."""
        now = self.now()
        return [
            {
                "name": c.name,
                "status": c.status,
                "recurrence": c.recurrence,
                "progress": c.progress,
                "threshold": c.threshold,
                "ends_at": c.ends_at,
                "counted": self._counts(c),
            }
            for c in self.cases
            if not (c.period_end and c.period_end <= now)
        ]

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
        tiers = sorted(campaign.rewards, key=lambda r: r.required_units)
        tier = next((n for n, r in enumerate(tiers, 1) if r.id == reward.id), 0)
        ignored = self._ignored()
        complete = not any(
            not r.claimed and reward_key(r.name) not in ignored for r in campaign.rewards
        )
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
                ("Status", "Campaign complete" if complete else ""),
            ],
            image=reward.image_url,
        )

    async def _claim(self, retry_unlinked: bool = True) -> None:
        try:
            await self._send_claims(retry_unlinked)
        finally:
            self._report_stuck_claims()  # the hour can end while no claim is due

    async def _send_claims(self, retry_unlinked: bool) -> None:  # noqa: C901
        claimable = to_claim(self.campaigns, self._ignored(), self.settings.disabled_campaigns)
        blocked: set[str] = set()  # campaigns Kick turned down in this pass
        token, campaigns = self.sessions.token(), self.campaigns
        for campaign, reward in claimable:
            if self.sessions.token() != token:
                return  # signed out, or another account: these rewards are not its own
            key = (campaign.id, reward.id)
            if (
                campaign.id in blocked
                or key in self._claim_final
                or self._claim_next.get(key, 0) > self.monotonic()
                or self._claim_taken.get(key, 0) > self.monotonic()
            ):
                continue
            if not retry_unlinked and (campaign.connect_url or key in self._claim_warned):
                continue  # unlinked or refused: the pass after each refresh retries it
            result = await self.api.claim(campaign, reward)
            if self.campaigns is not campaigns:  # _clear_runtime_state: the old account's answer
                return
            # past the end a refusal is expected; trouble that began before it goes on
            if not result.ok and (campaign.status == "active" or key in self._claim_since):
                first, tries, _ = self._claim_since.get(key, (math.inf, 0, 0))
                self._claim_since[key] = min(first, self.monotonic()), tries + 1, result.status
            if result.ok:
                reward.claimed = True
                campaign.connect_url = ""
                self.refused.discard(campaign.id)
                self._claim_taken[key] = self.monotonic() + CLAIM_BACKOFF[0]
                self._claim_next.pop(key, None)
                self._claim_fails.pop(key, None)
                if campaign.link_url:
                    self._link({link_key(campaign): "linked"})
                self._report_claim(campaign, reward)
            elif result.status in REFUSED and not result.connect_url:
                # Kick refuses us, not this claim: stop this pass, and back off this reward so
                # a single stuck 403 cannot block every later claim while idle.
                self._warn_claim(key, reward, result)
                self._back_off_claim(key)
                return
            elif self._claim_failed(campaign, reward, result):
                blocked.add(campaign.id)

    def _report_stuck_claims(self) -> None:
        """at_risk for an earned reward whose claims keep failing: it lapses unless the owner
        claims it by hand. One claim message per campaign until that reward is solved."""
        if self._list_unusable:
            return  # a reward missing from it is not solved
        ignored, sent = self._ignored(), self._at_risk_sent
        listed = {c.id: c for c in self.campaigns}
        waiting = {
            (c.id, r.id): r
            for c in self.campaigns
            for r in c.rewards
            if not r.claimed and reward_key(r.name) not in ignored
        }
        for cid, kind in list(sent):
            done = kind == "claim" and any((cid, r) not in waiting for r in sent[cid, kind])
            if done and cid in listed:
                del sent[cid, kind]
                sent.pop((cid, "refused"), None)
                if not to_claim([listed[cid]], ignored):
                    self.refused.discard(cid)  # as the next refresh would: its reason is gone
        for key, (first, tries, status) in list(self._claim_since.items()):
            campaign = listed.get(key[0])
            if campaign is None:
                continue  # off the list, maybe for one answer only: _prune_state ends it
            if key not in waiting or link_reason(campaign, self.settings.link_state):
                del self._claim_since[key]  # solved, or needs_link says what to do
            elif (
                (tries >= CLAIM_TRIES or key in self._claim_final)  # final: no more tries come
                and self.monotonic() - first >= CLAIM_TROUBLE
                and campaign.id not in self.settings.disabled_campaigns
                and (campaign.id, "claim") not in sent
            ):
                self._warn_stuck_claim(campaign, waiting[key], status)

    def _warn_stuck_claim(self, campaign: Campaign, reward: Reward, status: int) -> None:
        if 0 < status < 300:
            answer = "a reply the miner cannot read"
        else:
            answer = kick_answer(KickError(status))
        text = (
            f"{escape(campaign.name)} is at risk: the reward {escape(reward.name)} is earned but "
            f"has not been claimed for over an hour (Kick: {answer}). You can claim it by hand "
            "on kick.com."
        )
        ends = campaign.ends_at
        self.discord.rearm("at_risk", campaign.id)  # another cause may hold the key
        if self.discord.notify(
            "at_risk",
            text,
            campaign.id,
            fields=[
                ("Campaign", escape(campaign.name)),
                ("Game", escape(campaign.category_name)),
                ("Reward", escape(reward.name)),
                ("Ends", stamp(ends) if ends else ""),
            ],
            plain=f"{text} (it ends {ends:%Y-%m-%d %H:%M} UTC)" if ends else text,
        ):
            self._at_risk_sent[(campaign.id, "claim")] = {reward.id}

    def _warn_claim(self, key: tuple[str, str], reward: Reward, result: ClaimResult) -> None:
        if key not in self._claim_warned:
            self._claim_warned.add(key)
            log.warning("Could not claim %s: %s", reward.name, result.message)

    def _back_off_claim(self, key: tuple[str, str]) -> None:
        fails = self._claim_fails[key] = self._claim_fails.get(key, 0) + 1
        wait = CLAIM_BACKOFF[min(fails, len(CLAIM_BACKOFF)) - 1]
        self._claim_next[key] = self.monotonic() + wait

    def _claim_failed(self, campaign: Campaign, reward: Reward, result: ClaimResult) -> bool:
        """Ask for an account link, or warn once; both limit the retries. True when the answer is
        about the campaign, so its other rewards need no request now."""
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
                self._reselect = True  # a watch of this campaign ends at once
            campaign.connect_url = link
            org = link_key(campaign)
            if (
                campaign.link_url
                and campaign.status == "active"
                and self.settings.link_state.get(org) not in ("owner_unlinked", "linked")
                and org not in self._claimed_keys()
            ):
                self._link({org: "unlinked"})
            if campaign.status == "active":
                self._back_off_claim(key)
            text = (
                f"{escape(campaign.name)}: link your "
                f"{escape(campaign.organization or 'sponsor')} account to claim "
                f"{escape(reward.name)}"
            )
            if url := _http_url(link):
                text += f"\n{url}"
            if self.discord.notify("needs_link", text, campaign.id):
                self._at_risk_sent[campaign.id, "link"] = {None}
            return True
        plain_4xx = 400 <= result.status < 500 and result.status not in {401, *CASE_RETRY}
        # Kick lists closed campaigns for 30 days: a refusal is not sent again, and it is
        # expected once per start for every done reward left unclaimed, so not a warning.
        final = (
            campaign.status == "expired"
            and not campaign.connect_url  # a link asked while active: the user may link
            and plain_4xx
        )
        if final:
            self._claim_final.add(key)
            log.info(
                "Kick no longer pays out %s of the ended campaign %s (%s); not asking again",
                reward.name,
                campaign.name,
                result.message,
            )
        else:
            self._warn_claim(key, reward, result)
        if campaign.status == "active" and plain_4xx:
            self.refused.add(campaign.id)  # not mined until a claim of it works
            self._reselect = True
            self._back_off_claim(key)
            return True
        return False

    async def _stop_watch(self) -> None:
        task, self._watch_task, self._watch = self._watch_task, None, None
        had_watch = task is not None or self.target is not None or self.idle_channel is not None
        self._lost = False
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.path, self.target, self.thumbnail = "", None, ""
        self.idle_channel = None
        self._points_slug = None  # the next reading starts a new watch
        self._case_clock.clear()  # a stopped viewer is a gap: flat time starts again
        self.channels, self.channels_at = [], None
        if had_watch:
            self.on_change()

    async def _start_watch(self, target: Target | ChannelInfo, path: str) -> bool:
        # The single place a watch starts: the old one is gone before the new one exists.
        # A ChannelInfo is an idle watch: websocket only, no target, no stall detector.
        await self._stop_watch()
        if self._halted():
            return False
        channel = target.channel if isinstance(target, Target) else target
        if path == "websocket":
            # a new try, for whatever campaign or idle: only what is earned after it counts
            slug = channel.slug.lower()
            self._stalls = {k: v for k, v in self._stalls.items() if k[1] != slug}
            watch = self.viewer_factory(self.api, channel, on_lost=self._watch_lost)
        else:
            watch = self.browser_factory(channel)
        self._watch, self._watch_task = watch, asyncio.create_task(watch.run())
        self._watch_task.add_done_callback(self._watch_ended)
        self._live_checked = None
        if not isinstance(target, Target):
            self.idle_channel, self._idle_token = target, self.sessions.token()
            self.on_change()
            return True
        self.target, self.path, self._idle_deaf = target, path, None
        self._watch_token = self.sessions.token()
        self._detector.reset(target.reward.minutes, self.monotonic())
        self.on_change()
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

    def ranking(self, now: datetime | None = None, *, stuck: bool = False) -> Ranking:
        """The order `_select_and_watch` tries campaigns in, with the same `current` it passes.
        `stuck`: as if no account link, refused claim or hold kept a campaign out."""
        return ranked(
            self.campaigns,
            set(self.settings.disabled_campaigns),
            now or self.now(),
            set(self.settings.preferred_campaigns),
            [g["id"] for g in self.settings.game_order],
            self.settings.unlisted,
            self._ignored(),
            order=self.settings.mining_order,
            links=None if stuck else self._links(),
            refused=frozenset() if stuck else frozenset(self.refused),
            current=self.target.campaign.id if self.target else None,
            blocked=set(self.settings.blocked_channels),
            held=None if stuck else self._held(),
        )

    def queue(self) -> list[Campaign]:
        return self.ranking().order

    def _deadline_note(self, target: Target, ranking: Ranking | None = None) -> str:
        """For an urgent target: when its campaign ends and how long it still has to be watched."""
        campaign = target.campaign
        if campaign.ends_at is None or campaign.id not in (ranking or self.ranking()).urgent:
            return ""
        left = round(reachable_need(campaign, self.now(), self._ignored()))
        return f"ends {campaign.ends_at:%Y-%m-%d %H:%M} UTC, {left} min left to watch"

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
        """The running watch is on this stream, for whatever campaign: the viewer only knows the
        channel, and Kick credits every campaign on it."""
        current, task = self.target, self._watch_task
        return (
            current is not None
            and task is not None
            and not task.done()
            and current.channel.slug.lower() == target.channel.slug.lower()
            and current.channel.livestream_id == target.channel.livestream_id
            and self._watch_token == self.sessions.token()
        )

    async def _select_and_watch(self) -> None:
        self._reselect = False
        self.skipped = {}
        seen: dict[str, list[LiveChannel]] = {}
        now = self.now()
        ranking = self.ranking(now)  # one order for the pick and everything said about it
        infos, listings = self._lookups()
        try:
            target = await pick_target(
                self.campaigns,
                set(self.settings.disabled_campaigns),
                SimpleNamespace(channel=self._channel, live_in_category=self._search),
                self.failed,
                now,
                self.monotonic(),
                preferred=set(self.settings.preferred_campaigns),
                skipped=self.skipped,
                followed=self.followed,
                offline={  # the watched channel stays whatever its flag: the lookup decides
                    slug
                    for slug, flag in self.followed_live.items()
                    if flag is False
                    and (self.target is None or slug != self.target.channel.slug.lower())
                },
                blocked=set(self.settings.blocked_channels),
                ignored=self._ignored(),
                overrides=self.settings.channel_overrides,
                seen=seen,
                current=self.target,
                ranking=ranking,
                infos=infos,
                listings=listings,
                stalled=self._stalled(),
                refusals=self._refusals,
            )
        except KickError as error:
            if error.status in REFUSED:
                self._judge_refused(ranking)
            raise
        if self._reselect or self._halted():
            return  # changed while Kick answered: this pick may already be wrong
        # also when no target was found; self.target is still the old one here
        self._warn_at_risk(ranking, self.skipped, target.campaign.id if target else None)
        self._log_links()
        if target is None:
            if self.target is not None:
                await self._stop_watch()  # an idle watch waits for the lookups below
                if self._reselect or self._halted():
                    return  # changed while the watch stopped
            await self._watch_idle(self._idle_reason(ranking, now))
            return
        self._idle_logged = ""
        kept = self._same_watch(target)
        if not await self._watch_target(target, ranking, seen, kept=kept):
            return
        self.channels, self.channels_at = (
            self._channel_rows(target, seen, self.thumbnail),
            self.now(),
        )
        self._set("watching")
        # A kept watch goes on with its stall window: the refresh took the place of a poll.
        if kept and await self._leave_stalled():
            self._cache_ok = True  # the refresh is seconds old: pick again from it
            return
        await self._poll_watch()

    def _log_links(self) -> None:
        for campaign_id, reason in self.skipped.items():
            if reason.startswith("link your") and campaign_id not in self._link_logged:
                self._link_logged.add(campaign_id)
                name = next((c.name for c in self.campaigns if c.id == campaign_id), campaign_id)
                log.info("Not mining %s: %s", name, reason)

    def _idle_reason(self, ranking: Ranking, now: datetime) -> str:
        """Why nothing is mined after a pick without a target; logged when it changes."""
        reasons = set(self.skipped.values())
        if ranking.order:
            idle = idle_text(reasons)
        elif reasons:
            idle = untried_text(reasons)
        else:
            idle = no_campaign_text(
                self.campaigns,
                now,
                self.settings,
                # a refresh that failed clears the first; the second still tells the list is a kept one
                unreadable=self._list_unusable or self._empty_answers > 0,
                final=self._claim_final,
                refused=self.refused,
            )
        if idle != self._idle_logged:
            self._idle_logged = idle
            log.info("Idle: %s", idle)
        return idle

    async def _watch_target(
        self,
        target: Target,
        ranking: Ranking,
        seen: Mapping[str, list[LiveChannel]],
        *,
        kept: bool,
    ) -> bool:
        """Start the watch, or hand the running one (`kept`) its new target. False: not started."""
        old = self.target
        if kept and old is not None:
            self.target = target  # fresh campaign objects; the task and its path stay
            if (old.campaign.id, old.reward.id) == (target.campaign.id, target.reward.id):
                return True
            self._detector.reset(target.reward.minutes, self.monotonic())
        elif not await self._start_watch(target, "websocket"):
            return False
        slug = target.channel.slug.lower()
        if stuck := self._stuck.get(target.campaign.id):
            stuck.slug = slug
        pick = (self.settings.channel_overrides.get(target.campaign.id) or "").lower()
        followed = slug in {f.lower() for f in self.followed}
        notes = [
            "your pick" if slug == pick else "followed" if followed else "",
            self._deadline_note(target, ranking),
        ]
        why = f" ({'; '.join(n for n in notes if n)})" if any(notes) else ""
        if also := self._also_counts(target, ranking):
            why += f", may also count for {', '.join(also)}"
        log.info("Watching %s for %s%s", target.channel.slug, target.campaign.name, why)
        if not kept:
            rows = seen.get(target.campaign.id, ())
            self.thumbnail = next((c.thumbnail for c in rows if c.slug.lower() == slug), "")
            if not self.thumbnail:
                try:
                    self.thumbnail = await self.api.stream_thumbnail(target.channel.slug)
                except KickError as error:  # AuthError too: a picture never ends the session
                    log.debug("Stream thumbnail failed: %s", type(error).__name__)
            self._announce_watching(target, also)
        return True

    async def _watch_idle(self, idle: str) -> None:
        daily = self._idle_daily
        try:
            channel = await self._idle_pick()
        finally:
            if over := self._reselect or self._halted():
                self._idle_daily = daily  # the old watch runs on as what it was
        if over:
            return
        if channel is None:
            self._daily_slug = self._idle_deaf = None
            await self._stop_watch()
            self._set("idle", idle)
            clock = self.monotonic()
            await self._sleep(min(self.refresh_every, self._next_boundary() - clock))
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
                    "Nothing live on your list or follows; watching %s for %s (%d min left)",
                    channel.slug,
                    self.daily_case,
                    self.daily_left,
                )
        self._daily_slug = channel.slug if self._idle_daily else None
        why = f"for {self.daily_case}" if self._idle_daily else "meanwhile"
        self._set("idle", f"{idle}; watching {channel.slug} {why}")
        await self._idle_wait()
        self._check_idle_viewer()

    def _check_idle_viewer(self) -> None:
        """kick_trouble once when no frame of Kick reached the idle watch for KICK_TROUBLE. A
        campaign moves to the browser then, the idle watch has the websocket only."""
        silent_for = getattr(self._watch, "silent_for", None)
        if silent_for is None:
            return
        now, silent = self.monotonic(), silent_for()
        if silent is None:  # no frame yet; a new viewer for the next channel starts at None too
            self._idle_deaf = now if self._idle_deaf is None else self._idle_deaf
            silent = now - self._idle_deaf
        else:
            self._idle_deaf = None
        if self._kick_failed_at is not None:
            # after an outage the viewer waits up to 345 s for its next try: its silence counts
            # from the last failed refresh
            silent = min(silent, now - self._kick_failed_at)
        if silent >= KICK_TROUBLE:
            self.discord.notify(
                "kick_trouble",
                "Kick does not answer the viewer connection. While no campaign is mined, the "
                "daily reward and channel points earn nothing. If this lasts, the miner needs a "
                "repair.",
                "viewer",
            )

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

    async def _poll_watch(self) -> None:
        now = self.monotonic()
        # The refresh at the deadline reads the progress too, so no poll runs at or past it.
        deadline = min(now + self.refresh_every, self._next_boundary())
        next_poll = now + self.poll_every
        while (now := self.monotonic()) < deadline:
            if self._watch_task is None or self._watch_task.done():
                next_poll = now  # it ended while nothing slept on it
            wake_at = min(next_poll, deadline)
            if self._lost:
                # A drop between two sleeps is checked at once, one inside the window when it ends.
                wake_at = min(wake_at, self._lost_due())
            woken = await self._sleep_polling(wake_at)
            if self._halted() or self._reselect:
                return  # a changed preference: pick again; an unchanged target keeps its watch
            lost, now = self._lost, self.monotonic()
            if now >= deadline:
                break
            if self._liveness_due(now):
                # The viewer dropped (live streams too): only ask Kick whether the stream is still there.
                self._lost, self._live_checked = False, now
                if not await self._still_valid("Liveness check"):
                    return
            if now < next_poll and not (woken and not lost):
                continue  # not poll time: a lost connection never counts as a poll
            next_poll = now + self.poll_every
            if not await self._poll():
                return
        self._cache_ok = False  # the time ran out: the next pass is the timed refresh

    async def _poll(self) -> bool:
        """Read the progress, claim and judge the watch; False when there is none to wait on."""
        await self.api.progress(self.campaigns)
        self._drop_credited()
        self._record_kick_claims()
        self._note_claimed()
        self._announce_finish()
        await self._claim(retry_unlinked=False)
        if self._reselect or self._halted():
            return False
        self.on_change()
        self._live_checked = self.monotonic()
        return await self._still_valid("Channel check") and not await self._leave_stalled()

    async def _leave_stalled(self) -> bool:
        """Replace a watch that ended or ran a full stall window: the browser first, then another
        channel. True when no watch is left to wait on."""
        target, task, reward = self.target, self._watch_task, self._reward()
        if task is None or reward is None:  # signed out meanwhile
            return True
        slug, ended = target.channel.slug, task.done()
        if ended:
            if not task.cancelled() and task.exception() is not None:
                log.warning("Watch ended: %s", type(task.exception()).__name__)
        elif not self._detector.stalled(reward.minutes, self.monotonic()):
            return False
        if self.path == "websocket":
            log.warning("No progress on %s, switching to the browser%s", slug, self._frame_note())
            kept = self.channels, self.channels_at, self.thumbnail  # _stop_watch clears them
            if not await self._start_watch(target, "browser"):
                return True
            self.channels, self.channels_at, self.thumbnail = kept
            return False
        log.warning("No progress on %s in the browser either, trying another channel", slug)
        self.failed[slug.lower()] = self.monotonic()
        if not ended:  # a browser that died says nothing about the campaign or the channel
            minutes = sum(r.minutes for r in target.campaign.rewards)
            self._stalls[target.campaign.id, slug.lower()] = self.monotonic(), minutes
            self._note_uncredited(target.campaign, reward)
        await self._stop_watch()
        return True

    def _idle_order(self, keep: str | None) -> tuple[list[str], list[str], list[str]]:
        """The ranked idle list, the follows not on it by name, and the channels Kick refused
        lately, the longest ago first. Blocked channels and follows Kick flags offline are left
        out (never `keep`, the running idle channel: it needs a fresh lookup)."""
        s = self.settings
        listed = set(s.idle_channels)

        def usable(slug: str) -> bool:
            low = slug.lower()
            return (
                low not in s.blocked_channels
                and not self._cooling(f"dead:{low}")
                and (low == keep or self.followed_live.get(low) is not False)
            )

        follows = sorted(
            (f for f in self.followed if f.lower() not in listed and usable(f)),
            key=lambda f: points_key(self.points, f),
        )
        ranked = [c for c in s.idle_channels if usable(c)]
        refused = {
            c: self.failed[f"idle:{c.lower()}"]
            for c in [*ranked, *follows]
            if c.lower() != keep and self._cooling(f"idle:{c.lower()}")
        }
        return (
            [c for c in ranked if c not in refused],
            [c for c in follows if c not in refused],
            sorted(refused, key=lambda c: refused[c]),
        )

    def _idle_plan(
        self, order: list[str], ranked: set[str], unranked_slots: int
    ) -> list[tuple[str, str | None, int]]:
        """Lookups in rank order as (slug, cursor, index): the top ranked channels, then a window
        of each cursor over the ranked and the unranked rest. Slots a side cannot fill (the top
        takes ranked channels only) go to the other side."""
        top = [c for c in order if c in ranked][:IDLE_TOP]
        rest = [c for c in order if c not in top]
        sides = {"r": [c for c in rest if c in ranked], "u": [c for c in rest if c not in ranked]}
        slots = {"r": IDLE_RANKED, "u": unranked_slots + IDLE_TOP - len(top)}
        for side, other in (("r", "u"), ("u", "r")):
            slots[other] += max(0, slots[side] - len(sides[side]))
        plan: list[tuple[str, str | None, int]] = [(slug, None, 0) for slug in top]
        for side, items in sides.items():
            start = self._idle_cursor[side] % len(items) if items else 0
            for k in range(min(slots[side], len(items))):
                plan.append((items[(start + k) % len(items)], side, (start + k) % len(items)))
        return plan

    async def _idle_pick(self) -> ChannelInfo | None:  # noqa: C901, PLR0911, PLR0912, PLR0915
        """The first live channel in rank order: idle_channels, then the follows by name. At most
        IDLE_LOOKUPS lookups per pass: the top IDLE_TOP ranked, then a window that moves on across passes
        over the ranked rest (IDLE_RANKED) and over the follows (IDLE_UNRANKED). A running idle
        watch only has the channels above it looked up, then itself (taking the last unranked
        slot); when it is offline, the rest of the budget goes on as if none ran. Optional: any
        KickError, AuthError included, skips the channel and never ends the session or starts a
        backoff; a 403 or 429 also ends the lookups of this pass and keeps a running idle watch
        (or a running daily fallback). Nothing live and no refusal: the daily fallback, then
        the channel Kick refused the longest ago."""
        s = self.settings
        self._idle_daily = False
        if not s.idle_watch:
            return None
        current, task = self.idle_channel, self._watch_task
        alive = current is not None and task is not None and not task.done()
        keep = None  # the running idle channel, when it is still listed or followed and allowed
        if (
            alive
            and not self._daily_fallback(current)
            and current.slug.lower() not in s.blocked_channels
        ):
            keep = current.slug.lower()
        ranked, unranked, waiting = self._idle_order(keep)
        order, listed = [*ranked, *unranked], set(ranked)
        names = [c.lower() for c in order]
        asked: set[str] = set()
        infos, _ = self._lookups()

        async def walk(plan, limit: int = IDLE_LOOKUPS) -> tuple[ChannelInfo | None, bool]:
            """The first live channel of the plan, and whether Kick refused a lookup."""
            for slug, side, index in plan:
                key = slug.lower()
                if key in asked:
                    continue
                known = key in infos  # the campaign pick asked already: free
                if not known and len(asked) >= limit:
                    break
                # The next pass resumes here: a live channel is asked first again, so the idle
                # watch does not hop between follows.
                if side:
                    self._idle_cursor[side] = index
                if not known:
                    asked.add(key)
                    try:
                        infos[key] = await self._channel(slug)
                    except KickError as error:
                        log.debug("Idle channel lookup failed: %s", type(error).__name__)
                        if error.status in REFUSED:  # more lookups only make it worse
                            # the next pass tries another one: Kick may refuse only this channel
                            self.failed[f"idle:{key}"] = self.monotonic()
                            return None, True
                        infos[key] = None
                self.failed.pop(f"idle:{key}", None)  # Kick answered: no longer refused
                if watchable(info := infos[key]):
                    return info, False
                if side:
                    self._idle_cursor[side] = index + 1
            return None, False

        info, refused = None, False
        if keep in names:
            # The running channel first: it is the one lookup every pass needs, and only an
            # offline one frees the whole budget for the plan (deep in the ranking the channels
            # above it would otherwise use all of it).
            info, refused = await walk([(current.slug, None, 0)])
            if not refused and infos[keep] is None and not self._cooling(f"dead:{keep}"):
                info = current  # no answer (5xx, network) does not say it went offline
            if info:
                above = order[: names.index(keep)]
                better, refused = await walk(self._idle_plan(above, listed, IDLE_UNRANKED - 1))
                return better or info
        if not refused:
            plan = self._idle_plan(order, listed, IDLE_UNRANKED)
            info, refused = await walk(plan, IDLE_LOOKUPS - bool(waiting))  # one is for `waiting`
            if info:
                return info
        if not refused:
            if info := await self._daily_pick(asked):
                return info
            last = [] if self._daily_refused else [(slug, None, 0) for slug in waiting[:1]]
            info, _ = await walk(last, len(asked) + 1)
            if info or keep or not self._daily_gone:
                return info
            # a 404 on the running daily fallback, but no other channel: its viewer still runs
        if keep:
            self.failed.pop(f"idle:{keep}", None)  # it runs: a restart may ask for it again
            return current
        if not alive:
            return None
        self._expire_daily()
        if self._daily_fallback(current) and self.daily_minutes():
            self._idle_daily = True
            return current
        return None

    def _daily_fallback(self, channel: ChannelInfo) -> bool:
        """The idle channel is a daily fallback: neither listed nor followed, and not blocked."""
        s, slug = self.settings, channel.slug.lower()
        known = {c.lower() for c in [*s.idle_channels, *self.followed]}
        return slug not in known and slug not in s.blocked_channels

    async def _daily_pick(  # noqa: C901, PLR0911, PLR0912, PLR0915
        self, asked: set[str] | None = None
    ) -> ChannelInfo | None:
        """A live channel from a category of the known campaigns while the daily reward still
        needs watch minutes. A running fallback is looked up once and kept while it is live (the
        search is sorted by viewers, so a new search would hop channels). Otherwise up to
        DAILY_CATEGORIES category searches per pass, on to the next while nothing in one is
        watchable; a failed search ends the pass. The channel lookups share the budget of
        _idle_pick (`asked`), with DAILY_LOOKUPS kept free for this one: a long list of offline
        follows must not cost the daily reward. Optional like the idle lookups: no KickError
        raises; a 403 or 429 puts the category or channel on FAILED_COOLDOWN and ends the pass."""
        self._daily_refused = self._daily_gone = False
        self._expire_daily()
        if not self.daily_minutes():
            return None
        s, clock, cooling = self.settings, self.monotonic(), self._cooling
        current, task = self.idle_channel, self._watch_task
        infos, listings = self._lookups()
        asked = set() if asked is None else asked  # lowercased slugs looked up this pass
        budget = max(IDLE_LOOKUPS, len(asked) + DAILY_LOOKUPS)

        if (
            current is not None
            and task is not None
            and not task.done()
            and self._daily_fallback(current)
            and not cooling(f"case:{current.slug}")  # a flat case moves the fallback on
        ):
            asked.add(current.slug.lower())
            try:
                info = await self._channel(current.slug)
            except KickError as error:
                log.debug("Daily fallback lookup failed: %s", type(error).__name__)
                if error.status != 404:  # the viewer still runs: keep it
                    self._idle_daily = True
                    return current
                info, self._daily_gone = None, True
            infos[current.slug.lower()] = info
            if watchable(info):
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

        for _ in range(min(DAILY_CATEGORIES, len(categories))):
            start = self._daily_next % len(categories)
            order = categories[start:] + categories[:start]
            category = next((c for c in order if not cooling(f"category:{c}")), None)
            if category is None:
                return None
            self._daily_next = categories.index(category)
            if category not in listings:
                try:
                    listings[category] = await self._search(category)
                except KickError as error:
                    log.debug("Daily fallback search failed: %s", type(error).__name__)
                    if error.status in REFUSED:
                        self._daily_refused = True
                        self.failed[f"category:{category}"] = clock
                    else:  # 404, 5xx, network, 401: the next pass tries the next category
                        self._daily_next += 1
                    return None
            for slug in (c.slug for c in listings[category]):
                key = slug.lower()
                if (
                    key in s.blocked_channels
                    or cooling(key)
                    or cooling(f"case:{key}")
                    or cooling(f"dead:{key}")
                ):
                    continue
                if key not in infos:
                    if len(asked) >= budget:
                        break
                    asked.add(key)
                    try:
                        infos[key] = await self._channel(slug)
                    except KickError as error:
                        log.debug("Daily fallback lookup failed: %s", type(error).__name__)
                        if error.status in REFUSED:
                            self._daily_refused = True
                            self.failed[key] = clock
                            return None
                        infos[key] = None
                if watchable(info := infos[key]):
                    self._idle_daily = True
                    return info
            self._daily_next += 1  # nothing watchable here: on to the next category
            if len(asked) >= budget:
                return None
        return None

    async def _idle_wait(self) -> None:  # noqa: C901
        """Wait refresh_every beside the idle watch, with the poll loop's wake and liveness rules.
        An ended watch task ends the wait once per livestream, but not before poll_every: a viewer
        that dies at once must not turn the passes into a tight loop. A new session ends it too."""
        task, start, token = self._watch_task, self.monotonic(), self._idle_token
        channel = self.idle_channel
        stream = (channel.slug, channel.livestream_id) if channel is not None else None
        deadline = min(start + self.refresh_every, self._next_boundary())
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
                self._forget_lookups()
                try:
                    info = await self.api.channel(channel.slug)
                except KickError as error:  # AuthError too: the idle watch is optional
                    log.debug("Idle liveness check failed: %s", type(error).__name__)
                    self._lost = True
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

    async def _still_valid(self, label: str) -> bool:
        """False after leaving a target that is no longer worth watching. A failed check keeps
        the watch: the regular poll asks again, and the pick keeps a watched channel through a
        failed lookup, so a raise would repeat every pass and the stall checks, which end a dead
        watch, would never run."""
        try:
            reason = await self._invalid_reason()
        except AuthError:
            raise
        except KickError as error:
            log.warning("%s failed: %s", label, kick_answer(error))
            return True
        if reason is None:
            return True
        await self._leave(reason)
        return False

    async def _leave(self, reason: str) -> None:
        """End a watch that _invalid_reason turned down, saying why in the log. With only the
        campaign over the stream still runs: the pick that follows stays on it if it can."""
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
            return
        await self._stop_watch()

    async def _invalid_reason(self) -> str | None:
        """None while the target is still worth watching; else "offline" (stream ended or
        restarted), "category" or "campaign" (reward done, claimed, or campaign gone)."""
        if self._target_over():  # known without asking Kick
            return "campaign"
        target = self.target
        self._forget_lookups()
        info = await self.api.channel(target.channel.slug)
        if not info.is_live or info.livestream_id != target.channel.livestream_id:
            return "offline"
        if target.campaign.category_id not in info.category_ids:
            return "category"
        return None

    def _target_over(self) -> bool:
        campaign = next((c for c in self.campaigns if c.id == self.target.campaign.id), None)
        reward = self._reward()
        return (
            campaign is None
            or reward is None
            or not campaign.is_open
            or (campaign.ends_at is not None and campaign.ends_at <= self.now())
            or campaign.id in self.settings.disabled_campaigns
            or campaign.id in self.refused
            or reward.done
            or reward.claimed
            or reward_key(reward.name) in self._ignored()
            or link_reason(campaign, self._links()) is not None
        )

    async def _handle_auth(self, failed: str | None = None) -> None:
        await self._stop_watch()
        async with self._cookie_lock:  # a paste still being checked settles first
            before = self.sessions.token()
        if before is None:
            return  # logged out: no token is the cause, not an expiry
        if failed is not None and (before != failed or self._check_refused):
            # A newer session arrived since the failing request, or cookies Kick then refused
            # were in use while it was checked and the 401 may be theirs: the next pass tells.
            return
        if self._auth_streak > 0 or (
            self._renewed_at is not None
            and self.monotonic() - self._renewed_at < self.refresh_every
        ):
            # A fresh session is rejected again (one endpoint answers 401): renewing launches
            # Chromium each time, so wait for the next refresh and keep the session.
            if self.monotonic() >= self._auth_retry_at:  # a stop and start must not add up
                log.warning("Kick answered 401 right after a session renewal")
                self._auth_streak += 1
                self._auth_retry_at = self.monotonic() + self.refresh_every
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
                self._auth_streak, self._auth_retry_at = 0, 0.0
                return
            self._set("idle", "Kick keeps answering 401 after a renewal, retrying later")
            await self._wait_for_kick(self._auth_retry_at, before)
            return
        if (
            self._renew_failed_at is not None
            and self.monotonic() - self._renew_failed_at < self.refresh_every
        ):
            # A wake (settings change, reload) ends the retry wait early; renewing now would
            # start Chromium per click and reach the sign-out cap within minutes.
            self._set("idle", "Session renewal failed, retrying at the next refresh")
            await self._wait_for_kick(self._renew_failed_at + self.refresh_every, before)
            return
        await self._renew_session(before)

    async def _renew_session(self, before: str) -> None:
        renewed = None
        try:
            cookies = await self.renew(seed=self.sessions.cookies)
            renewed = session_token(cookies)
            async with self._cookie_lock:
                # A sign-out or a paste during the renewal wins over the profile's cookies.
                if self.sessions.token() == before:
                    await self._accept(cookies, renewed=True)
                    self._renewed_at = self.monotonic()
                    self._renewal_failures, self._renew_failed_at = 0, None
        except Exception as error:
            if isinstance(error, KickError) and error.status != 401:
                # Kick could not judge the renewed session, so this is no strike against it.
                log.warning("Could not check the renewed session: %s", kick_answer(error))
                self._renew_failed_at = self.monotonic()
                await self._kick_backoff(error, before)
            else:
                await self._renewal_failed(error, before, renewed)

    async def _wait_for_kick(self, until: float, token: str) -> None:
        """Sleep through clicks on the dashboard: each early retry is one more 401 towards the
        sign-out. Only stop, pause, a sign-out or another session end the wait."""
        while (left := until - self.monotonic()) > 0:
            await self._sleep(left)
            if self._halted() or self.sessions.token() != token:
                return

    async def _renewal_failed(
        self, error: Exception, before: str, renewed: str | None = None
    ) -> None:
        # Only the type: the text of a session error may carry cookie data.
        log.warning("Session renewal failed: %s", type(error).__name__)
        if self.sessions.token() != before:
            return  # a session pasted during the renewal starts with a clean record
        # Kick rejecting a new token or no login in the profile means no session. A 401 for the
        # same token seconds later says no more than the first: Kick may be the one that fails.
        # any other failure (browser start, timeout) may pass, so the session stays until it
        # has failed AUTH_STREAK_MAX times in a row. Own counter: _auth_streak is zeroed
        # after each good claim and a successful renewal must not restart that cap.
        self._renewal_failures += 1
        self._renew_failed_at = self.monotonic()
        dead = (isinstance(error, AuthError) and renewed != before) or (
            isinstance(error, SessionError) and error.code == "LOGIN_MISSING"
        )
        if not dead and self._renewal_failures < AUTH_STREAK_MAX:
            self._set("idle", "Session renewal failed, retrying at the next refresh")
            await self._wait_for_kick(self._renew_failed_at + self.refresh_every, before)
            return
        self._renewal_failures, self._renew_failed_at = 0, None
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

    def _mark_session_checked(self) -> None:
        self._session_checked, self.session_checked_at = self.monotonic(), self.now()

    def _seed_session_check(self) -> None:
        """After a restart the age of the session file counts: every check that went well
        writes it or sets its time."""
        if self._session_checked is not None or not self.sessions.present:
            return
        try:
            saved = self.sessions.path.stat().st_mtime
        except OSError:
            return
        age = self.now().timestamp() - saved
        if 0 <= age < SESSION_CHECK_EVERY:
            self._session_checked = self.monotonic() - age
            self.session_checked_at = datetime.fromtimestamp(saved, UTC)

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
        async with self._cookie_lock:  # a paste still being checked is no seed: it settles first
            seeded = self.sessions.cookies
            token = self.sessions.token()
        if token is None:
            return
        try:
            cookies = await self.renew(seed=seeded)
            old, new = session_expires(seeded or []), session_expires(cookies)
            async with self._cookie_lock:
                if self.sessions.token() == token:  # a sign-out or a paste meanwhile wins
                    if session_token(cookies) != token:
                        await self._accept(cookies, renewed=True)
                    elif not self._same_cookies(self.sessions.cookies or [], cookies):
                        self.sessions.keep(cookies)
                    else:  # only the time, for _seed_session_check
                        with contextlib.suppress(OSError):
                            os.utime(self.sessions.path)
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
        self._mark_session_checked()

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

    async def accept_cookies(self, cookies: list[dict], *, in_profile: bool = False) -> None:
        """`in_profile`: the sign-in window left them in the browser profile."""
        async with self._cookie_lock:
            await self._accept(cookies, in_profile=in_profile)

    async def _accept(
        self, cookies: list[dict], *, renewed: bool = False, in_profile: bool = False
    ) -> None:
        """Let Kick judge the cookies before they replace the stored ones. `renewed`: they come
        from this session's own renewal, so it is the same account."""
        previous = self.sessions.cookies  # a rejected paste must not delete a working session
        before = self.sessions.token()
        self.sessions.stage(cookies)
        try:
            await self.api.progress([])
            if self.sessions.cookies is not cookies:  # a sign-out meanwhile wins
                self.wake()  # the sign-in window these came from is done: ask for a new one
                return
            self.sessions.keep(cookies, replaces=not renewed and self.sessions.token() != before)
        except BaseException:  # cancellation too: unchecked cookies must not stay in use
            if self.sessions.cookies is cookies:
                self.sessions.stage(previous)
            self._check_refused = True
            raise
        self._cache_ok = False  # a pasted session ends a Kick backoff even after a settings change
        self.discord.clear("signed_out", "session")  # no late "signed out" after a sign-in
        if not renewed:  # a renewal may keep the old expiry: clearing would warn again each time
            self.discord.clear("signed_out", "expiry")
        changed = self.sessions.token() != before
        if changed:
            self._reselect = True  # a running watch restarts on the new session at once
            self._renewal_failures, self._renew_failed_at = 0, None
            self._auth_streak, self._auth_retry_at = 0, 0.0
        if changed and not renewed:
            self._clear_runtime_state()
        if renewed or in_profile:
            self._mark_session_checked()  # read from the profile a moment ago
        elif changed or self._session_checked is None:
            # Pasted: the profile, which the fallback browser runs on, does not have it yet.
            self._session_checked = None
            with contextlib.suppress(OSError):  # nor after a restart: see _seed_session_check
                os.utime(self.sessions.path, (0, 0))
        self.wake()

    def set_discord(
        self,
        url: str | None = None,
        events: dict | None = None,
        remove: bool = False,
        mention: str | None = None,
    ):
        """url and mention are already validated by the caller; None keeps the stored one."""
        settings = self.settings
        before = settings.discord_url
        # no wake: the miner has nothing to redo
        self._change(
            wake=False,
            discord_url="" if remove else url or before,
            discord_events={**settings.discord_events, **(events or {})},
            discord_mention=settings.discord_mention if mention is None else mention,
        )
        self.discord.withdraw({e for e, on in settings.discord_events.items() if not on})
        if not settings.discord_events.get("at_risk"):
            self._at_risk_sent.clear()  # switched on again, what is still at risk is said again
            self._search_told = False
        if settings.discord_url != before:
            self.discord.reset()
            self._say_signed_out()
        self.on_change()

    def _save_settings(self) -> None:
        self.settings.save(self.settings_path)
        self.settings_rev += 1

    def _persist(self) -> None:
        self._save_settings()
        self._cache_ok = True
        self.wake()
        self.on_change()

    def _fresh(self) -> bool:
        """The campaigns came from a successful refresh under RELOAD_EVERY ago, by this session."""
        if self._fetched is None:
            return False
        started, token = self._fetched
        return token == self.sessions.token() and self.monotonic() - started < RELOAD_EVERY

    def _change(self, *, wake: bool = True, reselect: bool = False, **values) -> None:
        """Set settings fields and save; memory must match the file, so a failed save restores them.
        wake=False saves without `_persist` (no cached pass, no wake of the loop); reselect=True
        asks for a new pick once the change is saved."""
        before = {name: getattr(self.settings, name) for name in values}
        for name, value in values.items():
            setattr(self.settings, name, value)
        try:
            if wake:
                self._persist()
            else:
                self._save_settings()
        except BaseException:
            for name, value in before.items():
                setattr(self.settings, name, value)
            raise
        if reselect:
            self._reselect = True
        if not values.keys().isdisjoint(("idle_channels", "blocked_channels")):
            self.followed_rev += 1

    def update_campaign(
        self,
        campaign_id: str,
        *,
        enabled: bool | None = None,
        preferred: bool | None = None,
        channel: str | None = None,
    ) -> None:
        """Change one campaign in one save; None keeps a choice, an empty channel clears the pin."""
        if all(c.id != campaign_id for c in self.campaigns):
            raise KeyError(campaign_id)

        def listed(field: str, wanted: bool) -> list[str]:
            ids = [i for i in getattr(self.settings, field) if i != campaign_id or wanted]
            return ids if not wanted or campaign_id in ids else [*ids, campaign_id]

        values: dict = {}
        if enabled is not None:
            values["disabled_campaigns"] = listed("disabled_campaigns", not enabled)
        if preferred is not None:
            values["preferred_campaigns"] = listed("preferred_campaigns", preferred)
        if channel is not None:
            overrides = values["channel_overrides"] = dict(self.settings.channel_overrides)
            if channel:
                put_override(overrides, campaign_id, channel)
            else:
                overrides.pop(campaign_id, None)
        self._change(reselect=True, **values)
        if channel:
            self._uncredited.pop(campaign_id, None)  # the owner wants this one tried now

    def set_enabled(self, campaign_id: str, enabled: bool) -> None:
        self.update_campaign(campaign_id, enabled=enabled)

    def set_preferred(self, campaign_id: str, preferred: bool) -> None:
        self.update_campaign(campaign_id, preferred=preferred)

    def _links(self) -> dict[str, str] | None:
        """The link states the selection filters on; None when the owner mines unlinked sponsors."""
        return None if self.settings.mine_unlinked else dict(self.settings.link_state)

    def set_link_state(self, key: str, state: str | None, *, wake: bool = True) -> None:
        self.set_link_states({key: state}, wake=wake)

    def set_link_states(self, changes: Mapping[str, str | None], *, wake: bool = True) -> None:
        """Set or clear (None) link states in one save; a failed save restores memory. A new
        state may end the running watch: pick again at the next poll."""
        states = self.settings.link_state
        changes = {key: state for key, state in changes.items() if states.get(key) != state}
        if not changes:
            return
        before = dict(states)
        for key, state in changes.items():
            if state is None:
                del states[key]
            else:
                put_link_state(states, key, state)
        try:
            if wake:
                self._persist()
            else:
                self._save_settings()
        except BaseException:
            states.clear()
            states.update(before)
            raise
        self._reselect = True

    def _link(self, changes: Mapping[str, str | None]) -> None:
        """States derived from Kick's answers: no wake, and a failed save never leaves the pass."""
        try:
            self.set_link_states(changes, wake=False)
        except OSError as error:
            log.warning("Could not save the link state: %s", type(error).__name__)

    def set_mining(
        self, game_order: list[dict], unlisted: str, order: str, mine_unlinked: bool
    ) -> None:
        self._change(
            reselect=True,  # a new order may change the winner: pick again at the next poll
            game_order=[dict(g) for g in game_order],
            unlisted=unlisted,
            mining_order=order,
            mine_unlinked=mine_unlinked,
        )

    def set_channel(self, campaign_id: str, slug: str) -> None:
        """Pin the channel for one campaign; an empty slug clears it."""
        self.update_campaign(campaign_id, channel=slug)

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
            or t.campaign.id in self.refused
            or link_reason(t.campaign, self._links()) is not None
            # same rule as selection.ranked: an empty list means no priority
            or unlisted_skipped(t.campaign.category_id, listed, s.unlisted)
        )

    def _set_names(self, field: str, names: list[str]) -> None:
        # the winner may change: pick again at the next poll
        self._change(reselect=True, **{field: list(names)})

    def set_open_cases(self, enabled: bool) -> None:
        self._change(wake=False, open_cases=enabled)  # no reselect: the next refresh applies it
        if not enabled:  # a running daily fallback stops at the next pass, cached or not
            self.daily_left = self._daily_until = None
            self.cases = []
        self.on_change()

    def set_session_check(self, enabled: bool) -> None:
        self._change(wake=False, session_check=enabled)  # no wake: the next pass applies it
        self.on_change()

    def set_idle_watch(self, enabled: bool) -> None:
        # on starts an idle watch, off ends it, without waiting a refresh
        self._change(reselect=True, idle_watch=enabled)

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
        self._clear_blocks()
        self._reselect = True  # ends a running watch poll loop so the refresh happens now
        self._cache_ok = False
        self.wake()
        return 0

    async def logout(self) -> None:
        # run() stops the watch; emptying it here would race with a poll in progress.
        self.sessions.clear()
        self._clear_runtime_state()
        self.wake()
        self.on_change()


def log_crash(error: BaseException) -> None:
    """Log the type and traceback frames; the message may carry cookie data."""
    frames = "".join(traceback.format_tb(error.__traceback__))
    log.error("Miner crashed: %s\n%s", type(error).__name__, frames)
