from bisect import bisect_right, insort
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any

from src.kick.http import KickError
from src.kick.models import Campaign, ChannelInfo, LiveChannel, Reward


FAILED_COOLDOWN = 600  # seconds a failed channel is skipped
FOLLOWED_EXTRA = 10  # followed channels outside the category results that get a lookup
STACK_EXTRA = 3  # channels of other campaigns' lists outside the category results that get one
REFUSED = {403, 429}  # statuses that end a pick instead of skipping one channel
# our choice: seconds after its own refusal that a channel or search Kick keeps refusing rests on
# with the others
REST_TOGETHER = 3 * FAILED_COOLDOWN
# Absorbs progress up to a poll or two old at a pick.
# can_finish and finish_info share it, so the queue, the card and Discord agree.
FINISH_GRACE = timedelta(minutes=5)
# Our choice: Kick's grace period for linking after a campaign ends is not known, so an ended
# campaign with a waiting reward counts as "needs you" for this long.
LINK_WAIT = timedelta(days=7)
_EMPTY: Mapping = MappingProxyType({})  # a default argument nobody can fill by accident


POINTS_ORDER = {"earning": 0, "flat": 2}  # anything else, unknown included, sorts between


def points_key(points: Mapping[str, Mapping], slug: str) -> tuple[int, str]:
    """Sort key for unranked follows: earning, unknown, flat, then by name. Never excludes."""
    state = points.get(slug.lower(), {}).get("state")
    return POINTS_ORDER.get(state, 1), slug.lower()


@dataclass
class Target:
    campaign: Campaign
    reward: Reward
    channel: ChannelInfo


def reward_key(name: str) -> str:
    # Settings keeps ignored names to 100 characters (MAX_REWARD_NAME), so compare that prefix.
    return name.strip()[:100].lower()


def _wanted(r: Reward, ignored: frozenset[str] | set[str]) -> bool:
    """Whether watching can still earn it. Never one of 0 minutes, a broken entry: that is how a
    missing required_units parses."""
    return (
        r.required_units > 0 and not r.claimed and not r.done and reward_key(r.name) not in ignored
    )


def next_reward(
    campaign: Campaign, ignored: frozenset[str] | set[str] = frozenset()
) -> Reward | None:
    """`ignored` holds lowercased reward names. The wanted reward with the fewest minutes: Kick
    lists rewards in any order, and the first of equal ones is taken."""
    wanted = (r for r in campaign.rewards if _wanted(r, ignored))
    return min(wanted, key=lambda r: r.required_units, default=None)


def campaign_room(campaign: Campaign, now: datetime) -> float:
    """Minutes from now (or its start) to the campaign's end, grace included; inf without an end."""
    if campaign.ends_at is None:
        return float("inf")
    # Kick lists an upcoming campaign as "active" with a future starts_at: watching cannot start before it.
    start = max(now, campaign.starts_at or now)
    return (campaign.ends_at + FINISH_GRACE - start).total_seconds() / 60


def finish_info(
    campaign, now: datetime, ignored: frozenset[str] | set[str] = frozenset()
) -> dict | None:
    """Minutes still needed and whether the campaign ends in time; None when it does not apply."""
    left = [
        r.required_units - r.minutes
        for r in campaign.rewards
        if not r.claimed and reward_key(r.name) not in ignored
    ]
    if (
        campaign.status != "active"
        or not left
        or campaign.ends_at is None
        or campaign.ends_at <= now
    ):
        return None
    # Kick keeps one watch-time counter per campaign (progress_units), so rewards fill together.
    needed = max(0, *left)
    return {"needed_minutes": needed, "will_finish": needed <= campaign_room(campaign, now)}


def can_finish(
    campaign: Campaign, now: datetime, ignored: frozenset[str] | set[str] = frozenset()
) -> bool:
    """Whether the next wanted reward can still be earned before the campaign ends."""
    reward = next_reward(campaign, ignored)
    # One minute counter per campaign: the need is the next reward's own gap.
    return reward is None or reward.required_units - reward.minutes <= campaign_room(campaign, now)


def unlisted_skipped(category_id: int | None, game_ids, unlisted: str) -> bool:
    """A game outside the priority list is skipped; an empty list is "no priority", not "mine nothing"."""
    return unlisted == "skip" and bool(game_ids) and category_id not in game_ids


MARGIN = 30  # minutes; our choice: a 10-minute stall window plus four 5-minute refreshes


def wanted_tiers(campaign: Campaign, ignored: frozenset[str] | set[str]) -> dict[int, str]:
    """Minutes still needed per wanted reward (gap -> reward name), smallest first."""
    tiers: dict[int, str] = {}
    for r in campaign.rewards:
        if _wanted(r, ignored):
            tiers.setdefault(max(0, r.required_units - r.minutes), r.name)
    return dict(sorted(tiers.items()))


def _reachable(gaps: list[int], room: float) -> int:
    return max((g for g in gaps if g <= room), default=gaps[0])


def reachable_need(
    campaign: Campaign, now: datetime, ignored: frozenset[str] | set[str] = frozenset()
) -> int:
    """Minutes to the last wanted tier that fits before the end; with none fitting, the next one's."""
    gaps = list(wanted_tiers(campaign, ignored))
    return _reachable(gaps, campaign_room(campaign, now)) if gaps else 0


def link_key(campaign: Campaign) -> str:
    """The key of the campaign's account link state: its sponsor, else the campaign itself."""
    return campaign.organization_id or "campaign:" + campaign.id


def link_reason(c: Campaign, links: Mapping[str, str] | None) -> str | None:
    if links is None:
        return None
    if c.connect_url:
        return "needs an account link"
    if c.link_url and links.get(link_key(c)) in ("unlinked", "owner_unlinked"):
        return f"link your {c.organization or 'sponsor'} account first"
    return None


_SKIP_CODES = {
    "not in your priority list": "game_not_listed",
    "all its channels are blocked": "channels_blocked",
    "all remaining rewards are ignored": "rewards_ignored",
    "needs an account link": "link",
    "Kick refused its claim": "refused",
    "no progress credited; retrying later": "uncredited",
    "no live channel": "no_live_channel",
    "live channels on cooldown": "cooldown",
    "all live channels are blocked": "live_blocked",
    "channel lookup failed": "lookup_failed",
    "Kick refused the channel search": "search_refused",
    "your channel pick is live in another campaign": "pick_elsewhere",
    "a channel you follow is live in another campaign": "follow_elsewhere",
}


def skip_code(reason: str) -> str:
    """A stable code for a skip reason, so the page never compares the English texts."""
    if reason.startswith("link your "):
        return "link"
    if reason.startswith("its channels are live, but not in "):
        return "other_category"
    return _SKIP_CODES.get(reason, "")


def stuck_cause(reason: str, *, watched: bool, rests: bool, answered: bool) -> str:
    """What keeps a campaign from earning after a pick, if the owner or a repair can change it:
    "link", "refused", "credit" (watching brings no minutes) or "search"; else "".
    `reason`: its skip text of the pick. `watched`: it is the target. `rests`: the channel last
    watched for it is on cooldown, so nobody looked whether that one is live. `answered`: Kick
    answered for one of its own channels, so a failed lookup of another is not the reason."""
    code = skip_code(reason)
    if code in ("link", "refused"):
        return code
    if watched or code == "uncredited":
        return "credit"
    if rests and code in ("no_live_channel", "other_category", "cooldown", "lookup_failed"):
        return "credit"
    if code in ("cooldown", "search_refused") or (code == "lookup_failed" and not answered):
        return "search"
    return ""


def needs(
    c: Campaign,
    now: datetime,
    reason: str,
    *,
    disabled: set[str],
    refused: set[str],
    ignored: frozenset[str] | set[str],
) -> str:
    """What the campaign needs from the owner: "", "link" or "refused". `reason` is its
    `ranking.skipped` text; a refusal is read from `refused`, because `ranked` leaves out a
    campaign whose watch time is done before it looks at refusals."""
    if c.id in disabled or (c.starts_at is not None and c.starts_at > now):
        return ""
    wanted = bool(to_claim([c], ignored))  # connect_url and refused may outlive an ignored reward
    if c.status == "expired" or (c.ends_at is not None and c.ends_at <= now):
        in_time = c.ends_at is not None and now - c.ends_at <= LINK_WAIT
        return "link" if c.connect_url and wanted and in_time else ""
    if (c.connect_url and wanted) or skip_code(reason) == "link":
        return "link"
    if c.id in refused and wanted:
        return "refused"
    return ""


@dataclass(frozen=True)
class AtRisk:
    reach: str | None  # the reward name it still reaches, None for none
    blocker: str | None  # campaign id of the higher campaign in the way


@dataclass(frozen=True)
class Ranking:
    order: list[Campaign]
    urgent: frozenset[str]
    at_risk: Mapping[str, AtRisk]
    follow_ok: frozenset[str]
    skipped: Mapping[str, str]  # campaign id -> skip reason


@dataclass(eq=False)  # a job is itself: its need changes while it is placed
class _Job:
    id: str
    deadline: float
    need: float


def _by_deadline(j: _Job) -> float:
    return j.deadline


def _edf(jobs: list[_Job], start: float) -> dict[str, float]:
    """When each job ends with the earliest deadline first; `jobs` are in that order."""
    t, out = start, {}
    for j in jobs:
        t += j.need
        out[j.id] = t
    return out


def _admit(members: list[_Job], j: _Job, tiers: list[int], current: str | None) -> int | None:
    """The largest tier that keeps the schedule feasible and delayed members' margin; the running
    target keeps its place with a smaller band (hysteresis). None: outside, need = smallest tier.
    `members` are sorted by deadline and meet theirs, so `j` delays only those after it."""
    band = MARGIN - 5 if j.id == current else MARGIN
    at = bisect_right(members, j.deadline, key=_by_deadline)
    t = sum(m.need for m in members[:at])
    own = room = j.deadline - t
    for m in members[at:]:
        t += m.need
        room = min(room, m.deadline - band - t)
    # a tier of 0 minutes delays nobody, so it needs no margin
    joined = next((g for g in reversed(tiers) if g <= (room if g else own)), None)
    j.need = tiers[0] if joined is None else joined
    return joined


def _safe(
    c: _Job, left: list[_Job], t: float, current: str | None, base: Mapping[str, float]
) -> bool:
    """Whether c first, then EDF of the other members, keeps every deadline and every margin that
    plain EDF (`base`, of `left` from `t`) keeps. The running target needs 5 more minutes so
    progress jitter cannot flip it."""
    t += c.need
    for j in left:
        if j is c:
            continue
        t += j.need
        margin = MARGIN + 5 if j.id == current else MARGIN
        if base[j.id] > j.deadline - MARGIN:
            margin = 0  # EDF has no margin to keep here, only the deadline
        if t > j.deadline - margin:
            return False
    return True


def _deadline_order(
    items: list[Campaign], now: datetime, ignored, current: str | None
) -> tuple[list[Campaign], frozenset[str], dict[str, AtRisk], frozenset[str]]:
    """Admission by priority order over the can-finish campaigns, given in priority order."""
    jobs: list[_Job] = []  # in priority order
    members: list[_Job] = []  # the jobs that fit, by deadline, equal ones in priority order
    ids: set[str] = set()  # of the members
    at_risk: dict[str, AtRisk] = {}
    for c in items:
        tiers = wanted_tiers(c, ignored)
        gaps = list(tiers)
        j = _Job(c.id, campaign_room(c, now), gaps[0])
        want = _reachable(gaps, j.deadline)
        joined = _admit(members, j, gaps, current)
        if joined != want:
            need = j.need
            blocker = next(
                (
                    m.id
                    for m in jobs  # the highest campaign in the way, not the first to end
                    if m.id in ids
                    and _admit([x for x in members if x is not m], j, gaps, current) == want
                ),
                None,
            )
            j.need = need
            at_risk[c.id] = AtRisk(None if joined is None else tiers[joined], blocker)
        if joined is not None:
            insort(members, j, key=_by_deadline)
            ids.add(j.id)
        jobs.append(j)
    left, waiting, out, t = list(jobs), members, [], 0.0
    while left:
        pick = left[0]
        if not _safe(pick, waiting, t, current, _edf(waiting, t)):
            pick = waiting[0]
        out.append(pick)
        left.remove(pick)
        waiting = [m for m in waiting if m is not pick]
        t += pick.need
    place = {j.id: i for i, j in enumerate(out)}
    urgent, last = set(), -1  # `last`: the latest place of the higher members
    for j in jobs:
        if j.id in ids:
            if place[j.id] < last:
                urgent.add(j.id)
            last = max(last, place[j.id])
    base = _edf(members, 0.0)
    follow_ok = {j.id for j in jobs if _safe(j, members, 0.0, current, base)}
    follow_ok.update(j.id for j in out[:1])
    by_id = {c.id: c for c in items}
    return [by_id[j.id] for j in out], frozenset(urgent), at_risk, frozenset(follow_ok)


def ranked(  # noqa: PLR0917
    campaigns: list[Campaign],
    disabled: set[str],
    now: datetime,
    preferred: frozenset[str] | set[str] = frozenset(),
    game_order: list[int] | tuple[int, ...] = (),
    unlisted: str = "mine",
    ignored: frozenset[str] | set[str] = frozenset(),
    *,
    order: str = "priority",  # "ending_soonest": the end date decides before the game rank
    links: Mapping[str, str] | None = None,  # None: no link filters
    refused: frozenset[str] | set[str] = frozenset(),  # campaigns whose claim Kick refused
    current: str | None = None,
    blocked: frozenset[str] | set[str] = frozenset(),  # lowercased slugs
    held: Mapping[str, datetime] | None = None,  # campaign id -> when its hold ends (aware)
) -> Ranking:
    """The campaigns in the order they are tried, which ones must go first to finish, which are at
    risk, where the follow scan may take a followed channel, and why campaigns were left out."""
    rank = {gid: i for i, gid in enumerate(game_order)}
    holds = {
        cid: "no progress credited; retrying later"
        for cid, until in (held or _EMPTY).items()
        if now < until
    }
    # Finishability first: an unfinishable campaign earns nothing, whatever its rank or star.
    finishing: list[Campaign] = []
    rest: list[Campaign] = []
    skipped: dict[str, str] = {}
    for c in campaigns:
        if not (
            c.is_open
            and c.id not in disabled
            and c.category_id is not None
            and (
                c.starts_at is None or c.starts_at <= now
            )  # Kick calls upcoming campaigns "active"
            and (c.ends_at is None or c.ends_at > now)
            and next_reward(c) is not None
        ):
            continue
        if unlisted_skipped(c.category_id, rank, unlisted):
            skipped[c.id] = "not in your priority list"
        elif c.channels and {s.lower() for s in c.channels} <= blocked:
            skipped[c.id] = "all its channels are blocked"
        elif c.id in refused:
            skipped[c.id] = "Kick refused its claim"
        elif next_reward(c, ignored) is None:
            skipped[c.id] = "all remaining rewards are ignored"
        elif reason := link_reason(c, links) or holds.get(c.id):
            skipped[c.id] = reason
        else:
            (finishing if can_finish(c, now, ignored) else rest).append(c)

    def priority(c: Campaign) -> tuple:
        return (
            c.id not in preferred,
            rank.get(c.category_id, len(rank)),
            c.ends_at is None,
            c.ends_at or now,
        )

    def soonest(c: Campaign) -> tuple:
        return (
            c.id not in preferred,
            c.ends_at is None,
            c.ends_at or now,
            rank.get(c.category_id, len(rank)),
        )

    by = soonest if order == "ending_soonest" else priority
    finishing.sort(key=by)
    rest.sort(key=by)
    sequence, urgent, at_risk, follow_ok = _deadline_order(finishing, now, ignored, current)
    return Ranking(
        [*sequence, *rest],
        urgent,
        at_risk,
        follow_ok | {c.id for c in rest},  # no deadline to keep in the unfinishable tier
        skipped,
    )


def to_claim(
    campaigns: list[Campaign],
    ignored: frozenset[str] | set[str] = frozenset(),
    disabled: frozenset[str] | set[str] | list[str] = frozenset(),
) -> list[tuple[Campaign, Reward]]:
    # Kick keeps finished rewards claimable under Expired until the grace period ends
    # (docs.kick.com drops FAQ). A disabled active campaign is still claimed, an expired one not.
    return [
        (c, r)
        for c in campaigns
        if c.status == "active" or (c.status == "expired" and c.id not in disabled)
        for r in c.rewards
        if r.done and not r.claimed and reward_key(r.name) not in ignored
    ]


def is_cooling(
    failed: Mapping[str, float], key: str, clock: float, cooldown: float = FAILED_COOLDOWN
) -> bool:
    """Whether a slug or a "category:", "list:" key failed less than `cooldown` seconds ago.
    `failed` is keyed in lower case; `key` may have any spelling."""
    return clock - failed.get(key.lower(), float("-inf")) < cooldown


def override_usable(campaign: Campaign, slug: str) -> bool:
    return not campaign.channels or slug.lower() in {s.lower() for s in campaign.channels}


def candidate_order(  # noqa: PLR0917
    campaign: Campaign,
    slugs: list[str],
    override: str | None,
    followed: frozenset[str] | set[str],
    blocked: frozenset[str] | set[str],
    is_cooling: Callable[[str], bool],
    current: str | None = None,
    *,
    stack: Mapping[str, int] = _EMPTY,
    fav: frozenset[str] | set[str] | None = None,
) -> list[str]:
    """Override, followed candidates, followed extras (category campaigns), the rest; blocked
    dropped. `current`, the running watch's slug, goes first within its own group, so a
    category list re-sorted by viewers does not move the watch. A category campaign keeps it
    when the list, Kick's 24 busiest, no longer has it: it still earns while it is live.

    `stack`: lower-case slug -> how many campaigns of the game list it. Within each group a slug
    that counts for more campaigns comes first (Kick credits every campaign on the watched
    channel); a category campaign also tries up to STACK_EXTRA of them outside its results.

    `fav`: `followed` in lower case, from a caller that orders many campaigns."""
    if fav is None:
        fav = {f.lower() for f in followed}
    key, pick = (current or "").lower(), (override or "").lower()
    own: dict[str, str] = {}  # lower-case slug -> Kick's spelling
    for s in slugs:
        own.setdefault(s.lower(), s)
    listed = [s for s in own if s not in blocked]

    def missing(s: str) -> bool:
        return s not in own and s not in blocked and not is_cooling(s)

    def lead(group: list[str]) -> list[str]:
        return sorted(group, key=lambda s: (s != key, -stack.get(s, 0)))  # stable: viewers stay

    head = [pick] if override and override_usable(campaign, override) else []
    pool, extras = [], []
    if not campaign.channels:
        # The current channel keeps its slot in either list.
        # Limit: sorted and capped, the pool and the extras leave out channels flagged offline
        # (is_cooling) and follows past the 10th outside the category results are never tried;
        # upgrade if the flag proves unreliable.
        pool = sorted(filter(missing, fav), key=lambda s: (s != key, s))[:FOLLOWED_EXTRA]
        # Limit: capped and sorted, list channels past the third are never tried; upgrade
        # with a rotating start like Miner._idle_cursor if long partner lists matter.
        extras = sorted(
            (s for s in stack if s not in fav and missing(s)),
            key=lambda s: (s != key, -stack[s], s),
        )[:STACK_EXTRA]
        if key and missing(key):
            extras.append(key)
    followed_part = lead([*(s for s in listed if s in fav), *pool])
    ordered = dict.fromkeys([*head, *followed_part, *lead([*listed, *extras])])
    spelled = {pick: override, **own, key: current}  # Miner._same_watch compares the watch's
    return [spelled.get(s) or s for s in ordered if s not in blocked]


def _live(info: ChannelInfo | None) -> bool:
    return info is not None and info.is_live and bool(info.livestream_id)


def _known_rows(
    infos: Mapping[str, ChannelInfo | None], category_id: int | None
) -> list[LiveChannel]:
    """What this pick already knows to be live in the category, sorted as a search result is."""
    known = [i for i in infos.values() if i and _live(i) and category_id in i.category_ids]
    known.sort(key=lambda i: -(i.viewers or 0))
    return [LiveChannel(i.slug, i.viewers, i.title, True) for i in known]


def listed_rows(
    campaign: Campaign, listing: list[LiveChannel], infos: dict[str, ChannelInfo | None]
) -> list[LiveChannel]:
    """The rows `seen` gets: the category listing, or one row per channel of the campaign's list."""
    if not campaign.channels:
        return listing
    rows = []
    for slug in campaign.channels:
        info = infos.get(slug.lower())
        rows.append(
            LiveChannel(slug, None, "", None)
            if info is None
            else LiveChannel(
                slug,
                info.viewers,
                info.title,
                # the same test as the pick: live in another category is not watchable
                _live(info) and campaign.category_id in info.category_ids,
                # no picture: the channel API's stream.kick.com thumbnail is blocked by Kick
            )
        )
    return rows


async def pick_target(  # noqa: C901, PLR0912, PLR0915, PLR0917
    campaigns: list[Campaign],
    disabled: set[str],
    api: Any,
    failed: dict[str, float],
    now: datetime,
    clock: float,
    *,
    preferred: frozenset[str] | set[str] = frozenset(),
    skipped: dict[str, str] | None = None,
    followed: frozenset[str] | set[str] = frozenset(),
    game_order: list[int] | tuple[int, ...] = (),
    unlisted: str = "mine",
    blocked: frozenset[str] | set[str] = frozenset(),
    ignored: frozenset[str] | set[str] = frozenset(),
    overrides: Mapping[str, str] = _EMPTY,
    seen: dict[str, list[LiveChannel]] | None = None,
    current: Target | None = None,
    order: str = "priority",
    links: Mapping[str, str] | None = None,
    refused: frozenset[str] | set[str] = frozenset(),
    offline: frozenset[str] | set[str] = frozenset(),
    held: Mapping[str, datetime] | None = None,
    ranking: Ranking | None = None,
    infos: dict[str, ChannelInfo | None] | None = None,
    listings: dict[int | None, list[LiveChannel]] | None = None,
    stalled: Set[tuple[str, str]] = frozenset(),
    refusals: dict[str, tuple[float, int]] | None = None,
) -> Target | None:
    """`offline`: lowercased follows Kick flags offline. They start no follow scan and cost no
    lookup as extras or in the scan of a channel list, unless picked; `followed` keeps its
    meaning.

    `stalled`: (campaign id, lower-case slug) pairs that earned nothing while another channel did.
    Such a channel is tried after all others of that campaign, and a pass does not leave another
    channel for it in any campaign, unless it is the owner's pick or being watched.

    `skipped` receives a short reason per campaign that was tried without a target.

    `seen` receives the channel list of each campaign that was tried.
    `current`: the running watch, so a refusal during the follow scan raises (the caller keeps
    that watch); its channel is tried first within its group in its campaign,
    and a failed lookup of it (any KickError) counts as its last known state, as the idle
    paths do, so one error or refusal does not move a working watch.

    For a pass with several picks: `ranking` is its `ranked()` result, used as it is (arguments
    that only `ranked` reads, such as `held`, then do nothing). `infos` (lower-case slug -> lookup;
    None when it failed, the last known state for the watched channel) and `listings` (category
    id -> search result) are read and filled, so nothing is asked twice.

    `refusals`: lower-case slug or "category:", "list:" key -> (time of its last refusal, how
    many in a row); kept by the caller between picks, an answer of Kick drops the key."""
    extras_refused = False  # Kick refused an optional lookup: no more of those in this pick
    if ranking is None:
        ranking = ranked(
            campaigns,
            disabled,
            now,
            preferred,
            game_order,
            unlisted,
            ignored,
            order=order,
            links=links,
            refused=refused,
            current=current.campaign.id if current else None,
            blocked=blocked,
            held=held,
        )
    ordered = ranking.order
    if skipped is not None:
        skipped.update(ranking.skipped)
    infos = {} if infos is None else infos
    listings = {} if listings is None else listings
    refusals = {} if refusals is None else refusals
    # Limit: a lower-case copy with the latest of each, because the miner still writes and reads
    # some keys in Kick's spelling; use `failed` itself once it lowers them all.
    cooldowns = {k.lower(): at for k, at in sorted(failed.items(), key=lambda item: item[1])}

    def cooling(key: str) -> bool:
        return is_cooling(cooldowns, key, clock)

    def cool(key: str) -> None:
        key = key.lower()
        failed[key] = cooldowns[key] = clock
        refusals[key] = clock, refusals.get(key, (clock, 0))[1] + 1

    def rest_on() -> None:
        """What Kick refused twice in a row or more starts its rest again. Each pass ends at a
        refusal, so a few refused channels or searches in turn would keep it from all the others.
        Not what rests after a stall or after one refusal, and not for longer than REST_TOGETHER
        after its own refusal: other refusals must not keep a channel from the try that shows
        Kick answers for it again."""
        for key in [k for k in cooldowns if cooling(k)]:
            at, in_a_row = refusals.get(key, (clock, 0))
            if in_a_row > 1 and clock - at < REST_TOGETHER:
                failed[key] = cooldowns[key] = clock

    fav = {f.lower() for f in followed}
    # follows the scan does not take: they stalled lately, the watched channel excepted
    idle = {slug for _, slug in stalled} - ({current.channel.slug.lower()} if current else set())
    live_fav = fav.difference(blocked, offline, idle)  # the follows that are worth a request
    picks = {cid: slug.lower() for cid, slug in overrides.items() if slug}
    tiers = {c.id: can_finish(c, now, ignored) for c in ordered}
    # per game and tier: how many campaigns list a channel
    stacks: defaultdict[tuple[int | None, bool], Counter[str]] = defaultdict(Counter)
    for c in ordered:
        stacks[c.category_id, tiers[c.id]].update({s.lower() for s in c.channels})

    def findable(slug: str) -> bool:
        """Whether a campaign may still take the channel, as far as this pick knows."""
        return (
            slug not in blocked and not cooling(slug) and (slug not in infos or _live(infos[slug]))
        )

    def unseen(pick: str) -> bool:
        """Whether a follow or this pick may still be found with a request."""
        return any(s and s not in infos and findable(s) for s in (pick, *live_fav))

    def worth_scanning(later: list[Campaign], tier: bool) -> bool:
        """Whether a follow, or the owner's pick for a later campaign of the tier, may be live."""
        # a follow flagged offline counts when this pick saw it live
        return any(map(findable, live_fav | (fav & infos.keys()) - idle)) or any(
            c.id in picks
            and tiers[c.id] == tier
            and c.id in ranking.follow_ok
            and override_usable(c, picks[c.id])
            and findable(picks[c.id])
            for c in later
        )

    # A target on a channel you neither follow nor picked, in a campaign without a star, is held
    # while the rest of its tier (can finish or not) is scanned for a live followed or picked
    # channel, unless none can be found there.
    fallback: Target | None = None
    for at, campaign in enumerate(ordered):
        tier = tiers[campaign.id]
        if fallback is not None and tier != tiers[fallback.campaign.id]:
            break
        if fallback is not None and campaign.id not in ranking.follow_ok:
            continue  # taking its followed channel would cost a campaign that must finish
        scan = fallback is not None  # only followed and picked channels, no skip reasons
        pick = picks.get(campaign.id, "")
        running = (  # the watched slug when the watch is for this campaign
            current.channel.slug
            if current is not None and current.campaign.id == campaign.id
            else ""
        )
        reward = next_reward(campaign, ignored)
        reason = "no live channel"
        elsewhere = (
            False  # a channel of its own list, or the owner's pick, is live in another category
        )
        # "category:" and "list:" keys are not slugs; Miner.cooldowns() hides them from the dashboard
        ckey = f"list:{campaign.id}" if campaign.channels else f"category:{campaign.category_id}"
        cooled = cooling(ckey)
        # a refusal keeps the running watch, as for a refused channel lookup
        keeps_watch = cooled and running != ""
        if cooled and not keeps_watch:
            if skipped is not None and not scan:
                skipped[campaign.id] = "Kick refused the channel search"
            continue
        try:
            if keeps_watch:
                listing = []
                reason = "Kick refused the channel search"  # shown if that channel is gone
            elif campaign.channels:
                listing = []
            elif campaign.category_id in listings:
                listing = listings[campaign.category_id]
            elif scan and not unseen(pick):  # a search has nothing to add to the lookups
                listing = _known_rows(infos, campaign.category_id)
            else:
                listing = await api.live_in_category(campaign.category_id)
                listings[campaign.category_id] = listing
                refusals.pop(ckey, None)
            slugs = [running] if keeps_watch else campaign.channels
            slugs = slugs or [c.slug for c in listing]
        except KickError as error:
            if error.status in REFUSED:
                cool(ckey)  # the next pass skips this campaign instead of asking again
                rest_on()
                if fallback is not None and current is None:
                    return fallback
                if skipped is not None and not scan:
                    skipped[campaign.id] = "Kick refused the channel search"
                raise  # Kick refuses us; more requests only make it worse
            listing, slugs, reason = [], [], "channel lookup failed"
        listed = {s.lower() for s in slugs}.difference(blocked)  # the campaign's own
        candidates = candidate_order(
            campaign,
            slugs,
            overrides.get(campaign.id),
            followed,
            blocked,
            lambda s: s in offline or cooling(s),
            running,
            # A campaign with a list counts itself too: one more for each of its channels, so
            # their order stays.
            stack=stacks[campaign.category_id, tier],
            fav=fav,
        )
        last = {
            s
            for s in candidates
            if (campaign.id, s.lower()) in stalled and s != running and s.lower() != pick
        }
        candidates.sort(key=last.__contains__)  # stable: the order within both parts stays
        if scan:
            candidates = [
                s
                for s in candidates
                if s.lower() == pick or (s.lower() in fav and s.lower() not in idle)
            ]
        for slug in candidates:
            key = slug.lower()
            # a followed extra or an override outside the list; the watched channel is neither
            optional = key not in listed and slug != running
            if cooling(slug) or (optional and extras_refused):
                continue
            if scan and campaign.channels and key in offline and key != pick and key not in infos:
                continue  # the scan wants live follows; a list channel flagged offline is not one
            if key not in infos:
                try:
                    infos[key] = await api.channel(slug)
                    refusals.pop(key, None)
                    if campaign.channels and not optional:
                        refusals.pop(ckey.lower(), None)
                except KickError as error:
                    if (
                        current is not None
                        and key == current.channel.slug.lower()
                        and (error.status in REFUSED or not 400 <= error.status < 500)
                    ):
                        # A refusal, a server or network error (status 0) or a page instead of
                        # JSON (200) on the watched channel, in any campaign since infos is
                        # shared: no cooldown, the viewer still
                        # runs on it. Any campaign whose category the stream is in can take this
                        # info, as a successful lookup would. A 4xx is about the channel itself.
                        infos[key] = current.channel
                    else:
                        if error.status in REFUSED:
                            cool(slug)  # the next pass tries another channel
                            if not optional:
                                rest_on()
                                if (
                                    campaign.channels
                                    and not scan
                                    and error.status == 429
                                    and campaign is not ordered[-1]
                                ):
                                    cool(ckey)  # the next pass reaches the later ones
                                if fallback is not None and current is None:
                                    return fallback
                                raise
                            extras_refused = True
                            continue
                        infos[key] = None
            info = infos[key]
            if info is None:
                if key in listed:  # a failed followed extra does not change the reason
                    reason = "channel lookup failed"
                continue
            if _live(info) and campaign.category_id in info.category_ids:
                if seen is not None:
                    seen[campaign.id] = listed_rows(campaign, listing, infos)
                target = Target(campaign, reward, info)
                picked = key == pick
                if scan and skipped is not None and fallback is not None:
                    skipped[fallback.campaign.id] = (
                        "your channel pick is live in another campaign"
                        if picked
                        else "a channel you follow is live in another campaign"
                    )
                if (
                    scan
                    or (key in fav and slug not in last)
                    or picked
                    or campaign.id in preferred
                    or campaign.id in ranking.urgent
                    or not worth_scanning(ordered[at + 1 :], tier)
                ):
                    return target
                fallback = target
                break
            if _live(info) and (key == pick or (campaign.channels and key in listed)):
                elsewhere = True
        if fallback is not None and fallback.campaign is campaign:
            continue
        if seen is not None:
            seen[campaign.id] = listed_rows(campaign, listing, infos)
        if reason in ("no live channel", "channel lookup failed") and elsewhere:
            reason = f"its channels are live, but not in {campaign.category_name}"
        elif reason == "no live channel" and listed and all(map(cooling, listed)):
            reason = "live channels on cooldown"
        elif reason == "no live channel" and slugs and not listed:
            # a campaign's own list that is all blocked never gets here: ranked skips it
            reason = "all live channels are blocked"
        if skipped is not None and not scan:
            skipped[campaign.id] = reason
    return fallback


class StallDetector:
    def __init__(self, window: float = 600):
        self.window = window
        self.minutes = -1
        self.since = 0.0

    def reset(self, minutes: int, now: float) -> None:
        self.minutes, self.since = minutes, now

    def stalled(self, minutes: int, now: float) -> bool:
        if minutes != self.minutes:
            self.reset(minutes, now)
            return False
        return now - self.since >= self.window
