import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


log = logging.getLogger(__name__)


# Note: relative → absolute happens here once; if Kick adds more relative-path fields, loop over a dict of (key, field) pairs.
KICK_CDN_PREFIX = "https://ext.cdn.kick.com/"  # returns 200 image/png for drops/reward-image paths


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _segment(value: Any) -> str:
    # A slug or id that goes into a Kick URL path: quote() keeps "." and "..", which leave it.
    text = str(value) if value else ""
    return "" if text in (".", "..") else text


def _id(value: Any) -> str:
    """An id as text; "" for zero (an unset id) and for anything but text or a whole number."""
    return _segment(_int(value) or _str(value))


def _http_url(value: Any) -> str:
    # Accepts what the dashboard's safeUrl() would link to.
    url = _str(value).strip()
    scheme, sep, rest = url.partition("://")
    return url if sep and rest and scheme.lower() in ("http", "https") else ""


def _https_url(value: Any) -> str:
    url = _http_url(value)
    return url if url.lower().startswith("https://") else ""


def _absolute_url(url: str) -> str:
    """Return url as-is if absolute, otherwise prepend CDN prefix."""
    if not url or url.startswith(("http://", "https://")):
        return url
    return KICK_CDN_PREFIX + url


def _time(value: Any, far: datetime | None = None) -> datetime | None:
    """`far` for a date past DATE_CAP: a placeholder such as 9999-12-31 overflows the date
    arithmetic in selection. None (the default) reads a far end as open; parse_campaigns passes
    DATE_CAP for a start and drops that campaign, which never starts."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        # UTC, because the texts print it as such; past the cap the conversion may overflow
        return dt.astimezone(UTC) if dt <= DATE_CAP else far
    except (ValueError, OverflowError):
        return None


DATE_CAP = datetime(3000, 1, 1, tzinfo=UTC)  # our choice: far past any real campaign
MAX_UNITS = 10**7  # minutes (19 years): more, or a negative value, overflows timedelta in selection


def _units(value: Any) -> int | None:
    unit = _int(value)
    return None if unit is None or unit < 0 else min(unit, MAX_UNITS)


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(slots=True)
class Reward:
    id: str
    name: str
    image_url: str
    required_units: int
    progress: float = 0.0
    claimed: bool = False

    @property
    def minutes(self) -> int:
        return round(self.progress * self.required_units)

    @property
    def done(self) -> bool:
        return self.progress >= 1


@dataclass(slots=True)
class Campaign:
    id: str
    name: str
    status: str
    starts_at: datetime | None
    ends_at: datetime | None
    category_id: int | None
    category_name: str
    category_image: str
    rewards: list[Reward] = field(default_factory=list)
    channels: list[str] = field(default_factory=list)
    connect_url: str = ""  # set once a claim needs an account link; the dashboard shows it
    link_url: str = ""  # the campaign's account link page from Kick's list
    organization: str = ""  # sponsor name from Kick's list
    organization_id: str = ""  # a ULID string on every live campaign; "" when missing

    @property
    def is_open(self) -> bool:
        return self.status == "active" and any(not r.claimed for r in self.rewards)


@dataclass(slots=True)
class ChannelInfo:
    slug: str
    channel_id: int
    livestream_id: int | None
    is_live: bool
    category_ids: list[int]
    name: str = ""
    title: str = ""
    viewers: int | None = None


def parse_campaigns(payload: Any) -> list[Campaign]:
    campaigns: dict[str, Campaign] = {}  # a repeated id is one campaign: every lookup goes by id
    for raw in _list(_dict(payload).get("data")):
        if not isinstance(raw, dict) or not (cid := _id(raw.get("id"))):
            continue
        category = _dict(raw.get("category"))
        rewards = {  # by id for the same reason
            rid: Reward(
                id=rid,
                name=str(r.get("name") or "Reward"),
                image_url=_absolute_url(str(r.get("image_url") or "")),
                required_units=_units(r.get("required_units")) or 0,
            )
            for r in _list(raw.get("rewards"))
            if isinstance(r, dict) and (rid := _id(r.get("id")))
        }
        channels = [
            slug
            for ch in _list(raw.get("channels"))
            if isinstance(ch, dict) and (slug := _segment(ch.get("slug")))
        ]
        starts_at = _time(raw.get("starts_at"), far=DATE_CAP)
        if starts_at == DATE_CAP:
            continue  # a placeholder start: the campaign never starts, so it is not listed
        organization = _dict(raw.get("organization"))
        campaign = Campaign(
            id=cid,
            name=str(raw.get("name") or "Unknown campaign"),
            status=str(raw.get("status") or "unknown"),
            starts_at=starts_at,
            ends_at=_time(raw.get("ends_at")),
            category_id=_int(category.get("id")),
            category_name=str(category.get("name") or ""),
            category_image=_absolute_url(str(category.get("image_url") or "")),
            rewards=list(rewards.values()),
            channels=channels,
            link_url=_http_url(raw.get("connect_url")),
            organization=_str(organization.get("name")).strip(),
            organization_id=_id(organization.get("id")),
        )
        if cid not in campaigns or not campaigns[cid].is_open:  # the open row is the one to mine
            campaigns[cid] = campaign
    return list(campaigns.values())


def usable_list(campaigns: list[Campaign]) -> bool:
    """False for an empty list and for one where Kick renamed a field: it keeps ended campaigns
    listed for 30 days (docs.kick.com drops FAQ), so some campaign always has each."""
    return (
        any(c.status in ("active", "expired") for c in campaigns)
        and any(c.category_id is not None for c in campaigns)
        and any(r.required_units > 0 for c in campaigns for r in c.rewards)
    )


def carry_progress(old: list[Campaign], new: list[Campaign]) -> None:
    """What the next progress answer leaves out keeps its last value, as in a poll: an answer
    without progress must not undo claims and links or say that a campaign cannot finish."""
    known = {(c.id, r.id): r for c in old for r in c.rewards}
    for campaign in new:
        for reward in campaign.rewards:
            if last := known.get((campaign.id, reward.id)):
                reward.progress, reward.claimed = last.progress, last.claimed


def apply_progress(campaigns: list[Campaign], payload: Any) -> None:
    by_id = {c.id: c for c in campaigns}
    for raw in _list(_dict(payload).get("data")):
        raw = _dict(raw)
        campaign = by_id.get(_id(raw.get("id")))
        if campaign is None:
            continue
        rewards = {r.id: r for r in campaign.rewards}
        for item in _list(raw.get("rewards")):
            item = _dict(item)
            reward = rewards.get(_id(item.get("id")))
            if reward is None:
                continue
            progress: Any = item.get("progress")
            # Compared before float(): a huge int would overflow the conversion.
            if _int(progress) is not None or (
                isinstance(progress, float) and math.isfinite(progress)
            ):
                reward.progress = float(min(max(progress, 0), 1))
            if isinstance(claimed := item.get("claimed"), bool):  # left out: the last value stands
                reward.claimed = claimed
            reward.required_units = _units(item.get("required_units")) or reward.required_units


def parse_channel(slug: str, payload: Any) -> ChannelInfo:
    data = _dict(payload)
    live = _dict(data.get("livestream"))
    channel_id = _int(data.get("id")) or 0
    livestream_id = _int(live.get("id"))
    return ChannelInfo(
        slug=slug,
        channel_id=channel_id,
        livestream_id=livestream_id,
        # ViewerWatch refuses a channel without both ids, and that error would end the miner.
        is_live=live.get("is_live") is True and channel_id > 0 and bool(livestream_id),
        category_ids=[i for c in _list(live.get("categories")) if (i := _int(_dict(c).get("id")))],
        name=_str(_dict(data.get("user")).get("username")),
        title=_str(live.get("session_title")),
        viewers=_int(live.get("viewer_count")),
    )


def parse_followed(payload: Any) -> dict[str, bool | None]:
    """Slug -> the entry's bool `is_live`, None when Kick sends no such flag."""
    slugs: dict[str, bool | None] = {}
    for item in _list(_dict(payload).get("channels")):
        item = _dict(item)
        slug = item.get("channel_slug") or item.get("slug")
        if isinstance(slug, str) and _segment(slug):
            live = item.get("is_live")
            slugs[slug] = live if isinstance(live, bool) else None
    return slugs


def parse_points(payload: Any) -> int | None:
    """`kick.com/api/v2/channels/<slug>/points`: the balance as `data.points` or `points` (shape
    from Baillora/Kick_Channel_Points_Miner, not run live); None for anything else."""
    top = _dict(payload)
    points = _dict(top.get("data")).get("points", top.get("points"))
    return points if _int(points) is not None and points >= 0 else None


@dataclass(frozen=True, slots=True)
class LiveChannel:
    slug: str
    viewers: int | None
    title: str
    live: bool | None  # None: the channel was not looked up
    thumbnail: str = ""


def parse_stream_thumbnail(payload: Any) -> str:
    """`kick.com/api/v2/channels/<slug>/livestream`: `data.thumbnail.src` (images.kick.com); "" when offline (`data` null) or missing."""
    return _https_url(_dict(_dict(_dict(payload).get("data")).get("thumbnail")).get("src"))


def parse_livestreams(payload: Any) -> list[LiveChannel]:
    found = []
    for s in _list(_dict(_dict(payload).get("data")).get("livestreams")):
        s = _dict(s)
        slug = _segment(_dict(s.get("channel")).get("slug"))
        if not slug:
            continue
        viewers = _int(s.get("viewer_count"))
        if s.get("show_view_count") is False or (viewers is not None and viewers < 0):
            viewers = None
        found.append(
            LiveChannel(
                slug,
                viewers,
                _str(s.get("title")),
                True,
                _https_url(_dict(s.get("thumbnail")).get("src")),
            )
        )
    return found


@dataclass(frozen=True, slots=True)
class Challenge:
    id: str
    name: str
    status: str  # "claimable", "in_progress" or "claimed"
    recurrence: str  # "daily" or "one_off"
    # The period end as sent (see _period_end); tells one daily period from the next. Kick's web
    # JS: a seasonal crate's active_period spans the whole event and its window is
    # today's period, so the window must win or the crate opens once per event.
    ends_at: str = ""
    # condition.threshold and .progress: watch minutes. Kick's web JS shows an in_progress challenge as Math.max(0, threshold - progress) minutes.
    threshold: int | None = None
    progress: int | None = None
    featured: bool = False  # Kick's focused crate (the seasonal one beside the avatar)
    description: str = ""
    seasonal: bool = False  # has an active_period: an event crate, not the plain daily reward
    period_end: datetime | None = field(init=False, repr=False, compare=False)  # ends_at, parsed

    def __post_init__(self):
        object.__setattr__(self, "period_end", _time(self.ends_at))

    @property
    def always_counts(self) -> bool:
        """A watch case without proof: the daily reward and Kick's featured (seasonal) crate,
        which Kick's UI shows as minutes to watch."""
        return self.recurrence == "daily" or self.featured


def _minutes(value: Any) -> int | None:
    number = _int(value)
    return number if number is not None and number >= 0 else None


def _period_end(window: Any, event: dict) -> str:
    """The window's end when it parses. A window with values but no readable end still marks a
    daily period, so "" (the miner keys the UTC day), never the whole event; without a window
    (absent, not an object or only nulls) the event's end when it parses."""
    if isinstance(window, dict) and any(v is not None for v in window.values()):
        end = _str(window.get("ends_at"))
        return end if _time(end) else ""
    end = _str(event.get("ends_at"))
    return end if _time(end) else ""


_cases_shape_warned = False  # once per process: the list is read after every refresh


def parse_challenges(payload: Any) -> list[Challenge]:
    """`web.kick.com/api/v1/gamification/challenges`: `data[]` with id, name, status, recurrence,
    window and active_period (see _period_end), condition.threshold/progress, featured and
    description (field names from Kick's web JS)."""
    global _cases_shape_warned  # noqa: PLW0603
    found = []
    data = _dict(payload).get("data")
    items = _list(data)
    for item in items:
        item = _dict(item)
        cid = _id(item.get("id"))
        if cid:
            condition = _dict(item.get("condition"))
            threshold, progress = _minutes(condition.get("threshold")), condition.get("progress")
            # Kick's JS computes threshold - progress, so a missing or null progress is 0.
            if progress is None and threshold is not None:
                progress = 0
            event = _dict(item.get("active_period"))
            found.append(
                Challenge(
                    cid,
                    _str(item.get("name")),
                    _str(item.get("status")),
                    _str(item.get("recurrence")),
                    _period_end(item.get("window"), event),
                    threshold,
                    _minutes(progress),
                    item.get("featured") is True,
                    _str(item.get("description")),
                    # Kick's JS: no active_period start or end is the plain daily reward.
                    bool(_str(event.get("starts_at")) or _str(event.get("ends_at"))),
                )
            )
    unknown = (items and not found) or (data is not None and not isinstance(data, list))
    if unknown and not _cases_shape_warned:
        _cases_shape_warned = True
        log.warning("Kick's case list had an unknown shape")
    return found


@dataclass(frozen=True, slots=True)
class CaseReward:
    rarity: str = ""
    image: str = ""  # https URL of the card picture, "" when missing or unsafe
    bonus_minutes: int | None = None
    duplicate_minutes: int | None = None

    @property
    def text(self) -> str:
        """One line for the log, History and Discord."""
        if self.rarity:
            what = f"{self.rarity.capitalize()} reward"
        else:
            what = "a reward" if self.image or self.duplicate_minutes is not None else ""
        parts = [what]
        if self.duplicate_minutes is not None:
            parts.append(f"duplicate, +{self.duplicate_minutes} min watch time")
        elif self.bonus_minutes:
            parts.append(f"+{self.bonus_minutes} min watch time")
        return ", ".join(p for p in parts if p) or "see kick.com"


_case_fields_logged = False  # once per process


def _field_names(value: Any) -> list[str]:
    return sorted(str(key)[:40] for key in _dict(value))[:30]


def _first_text(*values: Any) -> str:
    return next((v.strip() for v in values if isinstance(v, str) and v.strip()), "")


def parse_challenge_reward(payload: Any) -> CaseReward | None:
    """Reward of a claimed challenge, None for any reply without the success shape (a `winner`
    object or a `reveal_type` string). Reply shape: `data` has
    `challenge_id`, `reveal_type`, `roulette`, `winner`; `winner` has `id`, `rarity`, `card_url`,
    `thumbnail_url`; `roulette[]` items only `id` and `item_url`. Kick sends no reward name (it is
    printed on the card picture). From Kick's web JS (unconfirmed): `winner.watch_time` and
    `consolation` `{watch_time_minutes}` for a duplicate."""
    global _case_fields_logged  # noqa: PLW0603
    data = _dict(payload).get("data")
    if not isinstance(data, dict):
        return None
    winner = data.get("winner")
    if not isinstance(winner, dict) and not isinstance(data.get("reveal_type"), str):
        return None
    winner = _dict(winner)
    if not _case_fields_logged:
        # key names only, never values
        _case_fields_logged = True
        log.info(
            "Case reply fields: data%s; winner%s; roulette item%s",
            _field_names(data),
            _field_names(winner),
            sorted({n for i in _list(data.get("roulette")) for n in _field_names(i)})[:30],
        )
    watch_time = _dict(winner.get("watch_time")).get("watch_time_minutes")
    return CaseReward(
        rarity=_first_text(winner.get("rarity")),
        image=_https_url(winner.get("card_url")) or _https_url(winner.get("thumbnail_url")),
        bonus_minutes=_minutes(watch_time),
        duplicate_minutes=_minutes(_dict(data.get("consolation")).get("watch_time_minutes")),
    )
