from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from src.kick.http import KickError
from src.kick.models import Campaign, ChannelInfo, LiveChannel, Reward


FAILED_COOLDOWN = 600  # seconds a failed channel is skipped
FOLLOWED_EXTRA = 10  # followed channels outside the category results that get a lookup
STACK_EXTRA = 3  # channels of other campaigns' lists outside the category results that get one
REFUSED = {403, 429}  # statuses that end a pick instead of skipping one channel
# Absorbs progress up to a poll or two old at a pick.
# can_finish and finish_info share it, so the queue, the card and Discord agree.
FINISH_GRACE = timedelta(minutes=5)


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


def next_reward(
    campaign: Campaign, ignored: frozenset[str] | set[str] = frozenset()
) -> Reward | None:
    """`ignored` holds lowercased reward names."""
    return next(
        (
            r
            for r in campaign.rewards
            if not r.claimed and not r.done and reward_key(r.name) not in ignored
        ),
        None,
    )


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
    # Kick lists an upcoming campaign as "active" with a future starts_at: watching cannot start before it.
    start = max(now, campaign.starts_at or now)
    return {
        "needed_minutes": needed,
        "will_finish": start + timedelta(minutes=needed) <= campaign.ends_at + FINISH_GRACE,
    }


def can_finish(
    campaign: Campaign, now: datetime, ignored: frozenset[str] | set[str] = frozenset()
) -> bool:
    """Whether the next wanted reward can still be earned before the campaign ends."""
    reward = next_reward(campaign, ignored)
    if reward is None or campaign.ends_at is None:
        return True
    # One minute counter per campaign: the need is the next reward's own gap.
    start = max(now, campaign.starts_at or now)
    need = timedelta(minutes=reward.required_units - reward.minutes)
    return start + need <= campaign.ends_at + FINISH_GRACE


def unlisted_skipped(category_id: int | None, game_ids, unlisted: str) -> bool:
    """A game outside the priority list is skipped; an empty list is "no priority", not "mine nothing"."""
    return unlisted == "skip" and bool(game_ids) and category_id not in game_ids


MARGIN = 30  # minutes; our choice: a 10-minute stall window plus four 5-minute refreshes


def wanted_tiers(campaign: Campaign, ignored: frozenset[str] | set[str]) -> dict[int, str]:
    """Minutes still needed per wanted reward (gap -> reward name), smallest first."""
    tiers: dict[int, str] = {}
    for r in campaign.rewards:
        if not r.claimed and not r.done and reward_key(r.name) not in ignored:
            tiers.setdefault(max(0, r.required_units - r.minutes), r.name)
    return dict(sorted(tiers.items()))


def reachable_need(
    campaign: Campaign, now: datetime, ignored: frozenset[str] | set[str] = frozenset()
) -> int:
    """Minutes to the last wanted tier that fits before the end; with none fitting, the next one's."""
    gaps = list(wanted_tiers(campaign, ignored))
    if not gaps:
        return 0
    if campaign.ends_at is None:
        return gaps[-1]
    start = max(now, campaign.starts_at or now)
    room = (campaign.ends_at + FINISH_GRACE - start).total_seconds() / 60
    return max((g for g in gaps if g <= room), default=gaps[0])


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


@dataclass
class _Job:
    id: str
    deadline: float
    need: float


def _edf(jobs: list[_Job], start: float) -> dict[str, float]:
    t, out = start, {}
    for j in sorted(jobs, key=lambda j: j.deadline):
        t += j.need
        out[j.id] = t
    return out


def _admit(members: list[_Job], j: _Job, tiers: list[int], current: str | None) -> int | None:
    """The largest tier that keeps the schedule feasible and delayed members' margin; the running
    target keeps its place with a smaller band (hysteresis). None: outside, need = smallest tier."""
    before = _edf(members, 0)
    band = MARGIN - 5 if j.id == current else MARGIN
    for g in sorted(tiers, reverse=True):
        j.need = g
        after = _edf([*members, j], 0)
        if all(after[x.id] <= x.deadline for x in [*members, j]) and all(
            after[m.id] <= m.deadline - band or after[m.id] == before[m.id] for m in members
        ):
            return g
    j.need = tiers[0]
    return None


def _safe(c: _Job, left: list[_Job], t: float, current: str | None) -> bool:
    """Whether c first, then EDF of the other members, keeps every deadline and every margin that
    plain EDF keeps (the running target needs 5 more minutes so progress jitter cannot flip it)."""
    base = _edf(left, t)
    others = [j for j in left if j is not c]
    fin = _edf(others, t + c.need)

    def margin(j: _Job) -> int:
        return MARGIN + 5 if j.id == current else MARGIN

    return all(fin[j.id] <= j.deadline for j in others) and all(
        fin[j.id] <= j.deadline - margin(j) for j in others if base[j.id] <= j.deadline - MARGIN
    )


def _deadline_order(
    items: list[Campaign], now: datetime, ignored, current: str | None
) -> tuple[list[Campaign], frozenset[str], dict[str, AtRisk], frozenset[str]]:
    """Admission by priority order over the can-finish campaigns, given in priority order."""
    members: list[_Job] = []
    jobs: list[_Job] = []
    at_risk: dict[str, AtRisk] = {}
    for c in items:
        tiers = wanted_tiers(c, ignored)
        gaps = list(tiers)
        deadline = (
            float("inf")
            if c.ends_at is None
            else (c.ends_at + FINISH_GRACE - now).total_seconds() / 60
        )
        j = _Job(c.id, deadline, gaps[0])
        want = reachable_need(c, now, ignored)
        joined = _admit(members, j, gaps, current)
        if joined != want:
            need = j.need
            blocker = next(
                (
                    m.id
                    for m in members
                    if _admit([x for x in members if x is not m], j, gaps, current) == want
                ),
                None,
            )
            j.need = need
            at_risk[c.id] = AtRisk(None if joined is None else tiers[joined], blocker)
        if joined is not None:
            members.append(j)
        jobs.append(j)
    ids = {j.id for j in members}
    left, out, t = list(jobs), [], 0.0
    while left:
        sr = [j for j in left if j.id in ids]
        head = left[0]
        pick = head if not sr or _safe(head, sr, t, current) else min(sr, key=lambda j: j.deadline)
        out.append(pick)
        left.remove(pick)
        t += pick.need
    place = {j.id: i for i, j in enumerate(out)}
    p_rank = {j.id: i for i, j in enumerate(jobs)}
    urgent = frozenset(
        m.id
        for m in members
        if any(p_rank[q.id] < p_rank[m.id] and place[q.id] > place[m.id] for q in members)
    )
    follow_ok = frozenset(
        {j.id for j in jobs if _safe(j, members, 0.0, current)} | {out[0].id} if out else ()
    )
    by_id = {c.id: c for c in items}
    return [by_id[j.id] for j in out], urgent, at_risk, follow_ok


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
) -> Ranking:
    """The campaigns in the order they are tried, which ones must go first to finish, which are at
    risk, where the follow scan may take a followed channel, and why campaigns were left out."""
    rank = {gid: i for i, gid in enumerate(game_order)}
    found: list[Campaign] = []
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
        elif c.id in refused:
            skipped[c.id] = "Kick refused its claim"
        elif reason := link_reason(c, links):
            skipped[c.id] = reason
        elif next_reward(c, ignored) is None:
            skipped[c.id] = "all remaining rewards are ignored"
        else:
            found.append(c)

    def priority(c: Campaign) -> tuple:
        return (
            rank.get(c.category_id, len(rank)),
            c.id not in preferred,
            c.ends_at is None,
            c.ends_at or now,
        )

    def soonest(c: Campaign) -> tuple:
        return (
            c.ends_at is None,
            c.ends_at or now,
            rank.get(c.category_id, len(rank)),
            c.id not in preferred,
        )

    found.sort(key=soonest if order == "ending_soonest" else priority)
    # Finishability first: an unfinishable campaign earns nothing, whatever its rank or star.
    finishing = [c for c in found if can_finish(c, now, ignored)]
    rest = [c for c in found if not can_finish(c, now, ignored)]
    sequence, urgent, at_risk, follow_ok = _deadline_order(finishing, now, ignored, current)
    return Ranking(
        [*sequence, *rest],
        urgent,
        at_risk,
        follow_ok | {c.id for c in rest},  # no deadline to keep in the unfinishable tier
        skipped,
    )


def eligible(  # noqa: PLR0917
    campaigns: list[Campaign],
    disabled: set[str],
    now: datetime,
    preferred: frozenset[str] | set[str] = frozenset(),
    game_order: list[int] | tuple[int, ...] = (),
    unlisted: str = "mine",
    ignored: frozenset[str] | set[str] = frozenset(),
    *,
    order: str = "priority",
    links: Mapping[str, str] | None = None,
    refused: frozenset[str] | set[str] = frozenset(),
    current: str | None = None,
) -> list[Campaign]:
    return ranked(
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
        current=current,
    ).order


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
    stack: Mapping[str, int] = {},
) -> list[str]:
    """Override, followed candidates, followed extras (category campaigns), the rest; blocked
    dropped. `current`, the running watch's slug, goes first within its own group, so a
    category list re-sorted by viewers does not move the watch.

    `stack`: lower-case slug -> how many other campaigns list it. Within each group a slug
    that counts for more campaigns comes first (Kick credits every campaign on the watched
    channel); a category campaign also tries up to STACK_EXTRA of them outside its results."""
    fav = {f.lower() for f in followed}
    key = (current or "").lower()

    def rank(group: list[str]) -> list[str]:
        return sorted(group, key=lambda s: -stack.get(s.lower(), 0))  # stable: viewers stay

    own = [s for s in slugs if s.lower() not in blocked]
    own_lower = {s.lower() for s in own}
    head = []
    if override and override_usable(campaign, override):
        # use the candidate's own spelling so the cooldown key matches
        head = [{s.lower(): s for s in slugs}.get(override.lower(), override)]
    # Limit: sorted and capped, follows past the 10th outside the category results are never
    # tried; upgrade when Kick's followed response is known to carry a live flag.
    pool = (
        []
        if campaign.channels
        else sorted(f for f in fav if f not in own_lower and f not in blocked and not is_cooling(f))
    )
    if key in pool:  # a current followed extra takes one of the FOLLOWED_EXTRA slots
        pool.remove(key)
        pool.insert(0, key)
    followed_part = rank([*(s for s in own if s.lower() in fav), *pool[:FOLLOWED_EXTRA]])
    extras = (
        []
        if campaign.channels
        else sorted(
            (
                s
                for s in stack
                if s not in own_lower and s not in fav and s not in blocked and not is_cooling(s)
            ),
            # a current extra keeps its slot, as in the followed pool
            # shortcut: capped and sorted, list channels past the third are never tried; upgrade
            # with a rotating start like Miner._idle_cursor if long partner lists matter.
            key=lambda s: (s != key, -stack[s], s),
        )[:STACK_EXTRA]
    )

    def lead(group: list[str]) -> list[str]:
        return [s for s in group if s.lower() == key] + group

    ordered, seen = [], set(blocked)
    for slug in [*head, *lead(followed_part), *lead(rank([*own, *extras]))]:
        if slug.lower() not in seen:
            seen.add(slug.lower())
            ordered.append(slug)
    return ordered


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
                bool(info.is_live and info.livestream_id)
                and campaign.category_id in info.category_ids,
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
    overrides: Mapping[str, str] = {},
    seen: dict[str, list[LiveChannel]] | None = None,
    current: Target | None = None,
    order: str = "priority",
    links: Mapping[str, str] | None = None,
    refused: frozenset[str] | set[str] = frozenset(),
) -> Target | None:
    """`skipped` receives a short reason per campaign that was tried without a target.

    `seen` receives the channel list of each campaign that was tried.
    `current`: the running watch, so a refusal during the follow scan raises (the caller keeps
    that watch); its channel is tried first within its group in its campaign,
    and a failed lookup of it (any KickError) counts as its last known state, as the idle
    paths do, so one error or refusal does not move a working watch."""
    extras_refused = False  # Kick refused an optional lookup: no more of those in this pick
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
    )
    ordered = ranking.order
    if skipped is not None:
        skipped.update(ranking.skipped)
    infos: dict[str, ChannelInfo | None] = {}  # one lookup per slug per pick; None = failed
    listings: dict[int | None, list[LiveChannel]] = {}  # one category search per pick

    def is_cooling(slug: str) -> bool:
        return clock - failed.get(slug, float("-inf")) < FAILED_COOLDOWN

    fav = {f.lower() for f in followed}
    # A target on a channel you neither follow nor picked, in a campaign without a star, is held
    # while the rest of its tier (can finish or not) is scanned for a live followed or picked
    # channel; with no follows, no scan.
    fallback: Target | None = None
    for campaign in ordered:
        if fallback is not None and can_finish(campaign, now, ignored) != can_finish(
            fallback.campaign, now, ignored
        ):
            break
        if fallback is not None and campaign.id not in ranking.follow_ok:
            continue  # taking its followed channel would cost a campaign that must finish
        scan = fallback is not None  # only followed and picked channels, no skip reasons
        pick = (overrides.get(campaign.id) or "").lower()
        reward = next_reward(campaign, ignored)
        reason = "no live channel"
        elsewhere = (
            False  # a channel of its own list, or the owner's pick, is live in another category
        )
        # "category:" keys are not slugs; Miner.cooldowns() hides them from the dashboard
        ckey = f"category:{campaign.category_id}"
        cooled = not campaign.channels and clock - failed.get(ckey, float("-inf")) < FAILED_COOLDOWN
        # a refusal keeps the running watch, as for a refused channel lookup
        keeps_watch = cooled and current is not None and current.campaign.id == campaign.id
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
            else:
                listing = await api.live_in_category(campaign.category_id)
                listings[campaign.category_id] = listing
            slugs = [current.channel.slug] if keeps_watch else campaign.channels
            slugs = slugs or [c.slug for c in listing]
        except KickError as error:
            if error.status in REFUSED:
                failed[ckey] = clock  # the next pass skips this campaign instead of asking again
                if fallback is not None and current is None:
                    return fallback
                if skipped is not None and not scan:
                    skipped[campaign.id] = "Kick refused the channel search"
                raise  # Kick refuses us; more requests only make it worse
            listing, slugs, reason = [], [], "channel lookup failed"
        blocked_slugs = [s for s in slugs if s.lower() in blocked]
        listed = {s.lower() for s in slugs if s.lower() not in blocked}  # the campaign's own
        running = (
            current.channel.slug.lower()
            if current is not None and current.campaign.id == campaign.id
            else None
        )
        tier = can_finish(campaign, now, ignored)
        stack = Counter(
            slug
            for other in ordered
            if other is not campaign
            and other.channels
            and other.category_id == campaign.category_id
            and can_finish(other, now, ignored) == tier
            for slug in {s.lower() for s in other.channels}
        )
        candidates = candidate_order(
            campaign,
            slugs,
            overrides.get(campaign.id),
            followed,
            blocked,
            is_cooling,
            running,
            stack=stack,
        )
        if scan:
            candidates = [s for s in candidates if s.lower() in fav or s.lower() == pick]
        for slug in candidates:
            key = slug.lower()
            optional = key not in listed  # a followed extra or an override outside the list
            if is_cooling(slug) or (optional and extras_refused):
                continue
            if key not in infos:
                try:
                    infos[key] = await api.channel(slug)
                except KickError as error:
                    if (
                        current is not None
                        and key == current.channel.slug.lower()
                        and (error.status in REFUSED or error.status == 0 or error.status >= 500)
                    ):
                        # A refusal, server or network error (status 0) on the watched channel,
                        # in any campaign since infos is shared: no cooldown, the viewer still
                        # runs on it. Any campaign whose category the stream is in can take this
                        # info, as a successful lookup would. A 4xx is about the channel itself.
                        infos[key] = current.channel
                    else:
                        if error.status in REFUSED:
                            failed[slug] = clock  # the next pass tries another channel
                            if not optional:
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
            if info.is_live and info.livestream_id and campaign.category_id in info.category_ids:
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
                    or not fav
                    or key in fav
                    or picked
                    or campaign.id in preferred
                    or campaign.id in ranking.urgent
                ):
                    return target
                fallback = target
                break
            if (
                info.is_live
                and info.livestream_id
                and (key == pick or (campaign.channels and key in listed))
            ):
                elsewhere = True
        if fallback is not None and fallback.campaign is campaign:
            continue
        if seen is not None:
            seen[campaign.id] = listed_rows(campaign, listing, infos)
        cooling = sum(1 for s in slugs if s.lower() in listed and is_cooling(s))
        if reason in ("no live channel", "channel lookup failed") and elsewhere:
            reason = f"its channels are live, but not in {campaign.category_name}"
        elif reason == "no live channel" and listed and cooling == len(listed):
            reason = "live channels on cooldown"
        elif reason == "no live channel" and blocked_slugs and not listed:
            # category results are live by definition; a campaign's own list is not checked
            reason = (
                "all its channels are blocked"
                if campaign.channels
                else "all live channels are blocked"
            )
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
