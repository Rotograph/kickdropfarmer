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


def eligible(  # noqa: PLR0917
    campaigns: list[Campaign],
    disabled: set[str],
    now: datetime,
    preferred: frozenset[str] | set[str] = frozenset(),
    game_order: list[int] | tuple[int, ...] = (),
    unlisted: str = "mine",
    ignored: frozenset[str] | set[str] = frozenset(),
) -> list[Campaign]:
    rank = {gid: i for i, gid in enumerate(game_order)}
    found = [
        c
        for c in campaigns
        if c.is_open
        and c.id not in disabled
        and c.category_id is not None
        and (c.starts_at is None or c.starts_at <= now)  # Kick calls upcoming campaigns "active"
        and (c.ends_at is None or c.ends_at > now)
        and next_reward(c, ignored) is not None
        and not unlisted_skipped(c.category_id, rank, unlisted)
    ]
    # Finishability first: an unfinishable campaign earns nothing, whatever its rank or star.
    return sorted(
        found,
        key=lambda c: (
            not can_finish(c, now, ignored),
            rank.get(c.category_id, len(rank)),
            c.id not in preferred,
            c.ends_at is None,
            c.ends_at or now,
        ),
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
            # with a rotating start like Miner._idle_next if long partner lists matter.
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
) -> Target | None:
    """`skipped` receives a short reason per campaign that was tried without a target.

    `seen` receives the channel list of each campaign that was tried.
    `current`: the running watch, so a refusal during the follow scan raises (the caller keeps
    that watch); its channel is tried first within its group in its campaign,
    and a failed lookup of it (any KickError) counts as its last known state, as the idle
    paths do, so one error or refusal does not move a working watch."""
    extras_refused = False  # Kick refused an optional lookup: no more of those in this pick
    ordered = eligible(campaigns, disabled, now, preferred, game_order, unlisted, ignored)
    if skipped is not None and unlisted == "skip":
        kept = {c.id for c in ordered}
        for campaign in eligible(campaigns, disabled, now, preferred):
            if campaign.id not in kept:
                skipped[campaign.id] = "not in your priority list"
    if skipped is not None and ignored:
        kept = {c.id for c in ordered}
        for campaign in eligible(campaigns, disabled, now, preferred, game_order, unlisted):
            if campaign.id not in kept:
                skipped[campaign.id] = "all remaining rewards are ignored"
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
        scan = fallback is not None  # only followed and picked channels, no skip reasons
        pick = (overrides.get(campaign.id) or "").lower()
        reward = next_reward(campaign, ignored)
        reason = "no live channel"
        # "category:" keys are not slugs; Miner.cooldowns() hides them from the dashboard
        ckey = f"category:{campaign.category_id}"
        if not campaign.channels and clock - failed.get(ckey, float("-inf")) < FAILED_COOLDOWN:
            if skipped is not None and not scan:
                skipped[campaign.id] = "Kick refused the channel search"
            continue
        try:
            if campaign.channels:
                listing = []
            elif campaign.category_id in listings:
                listing = listings[campaign.category_id]
            else:
                listing = await api.live_in_category(campaign.category_id)
                listings[campaign.category_id] = listing
            slugs = campaign.channels or [c.slug for c in listing]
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
                if scan or not fav or key in fav or picked or campaign.id in preferred:
                    return target
                fallback = target
                break
        if fallback is not None and fallback.campaign is campaign:
            continue
        if seen is not None:
            seen[campaign.id] = listed_rows(campaign, listing, infos)
        cooling = sum(1 for s in slugs if s.lower() in listed and is_cooling(s))
        if reason == "no live channel" and listed and cooling == len(listed):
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
