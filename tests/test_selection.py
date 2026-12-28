import json
import random
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src import selection
from src.kick.http import KickError
from src.kick.models import Campaign, ChannelInfo, LiveChannel, Reward, parse_campaigns
from src.selection import (
    FINISH_GRACE,
    FOLLOWED_EXTRA,
    LINK_WAIT,
    MARGIN,
    StallDetector,
    Target,
    campaign_room,
    can_finish,
    candidate_order,
    finish_info,
    is_cooling,
    link_key,
    needs,
    next_reward,
    pick_target,
    ranked,
    reachable_need,
    skip_code,
    to_claim,
    wanted_tiers,
)


NOW = datetime(2026, 10, 15, 12, tzinfo=UTC)


def eligible(*args, **kw):
    return ranked(*args, **kw).order


def camp(cid, ends_in_h=24, channels=(), rewards=None, status="active", category=7):
    rewards = rewards if rewards is not None else [Reward(f"{cid}-r", "R", "", 60)]
    return Campaign(
        cid,
        cid,
        status,
        None,
        NOW + timedelta(hours=ends_in_h),
        category,
        "G",
        "",
        rewards,
        list(channels),
    )


class FakeAPI:
    def __init__(self, channels, category_streams=()):
        self.channels = channels
        self.category_streams = [
            LiveChannel(s, None, "", True) if isinstance(s, str) else s for s in category_streams
        ]

    async def channel(self, slug):
        return self.channels[slug]

    async def live_in_category(self, category_id, limit=24):
        return self.category_streams


def live(slug, category=7):
    return ChannelInfo(slug, 1, 2, True, [category])


def test_eligible_orders_by_end_and_filters():
    a, b = camp("a", 48), camp("b", 2)
    expired = camp("x", status="expired")
    ended = camp("e", -1)
    done = camp("d", rewards=[Reward("d-r", "R", "", 60, 1.0, True)])
    nocat = camp("n", category=None)
    assert [c.id for c in eligible([a, b, expired, ended, done, nocat], set(), NOW)] == ["b", "a"]
    assert [c.id for c in eligible([a, b], {"b"}, NOW)] == ["a"]


def test_next_reward_skips_done():
    c = camp("a", rewards=[Reward("1", "R", "", 60, 1.0), Reward("2", "R", "", 60, 0.2)])
    assert next_reward(c).id == "2"


def test_a_zero_minute_reward_is_never_watched_for():
    # parse_campaigns reads a missing required_units as 0, and no watch time can fill that.
    broken, good = Reward("0", "Broken", "", 0), Reward("1", "Good", "", 60)
    mixed, only = camp("mixed", rewards=[broken, good]), camp("only", rewards=[broken])
    assert next_reward(mixed) is good and wanted_tiers(mixed, frozenset()) == {60: "Good"}
    assert next_reward(only) is None and wanted_tiers(only, frozenset()) == {}
    assert reachable_need(only, NOW) == 0
    got = ranked([only, mixed], set(), NOW)
    assert [c.id for c in got.order] == ["mixed"] and got.skipped == {}


def test_a_finished_zero_minute_reward_is_still_claimed():
    c = camp("a", rewards=[Reward("0", "Broken", "", 0, 1.0)])
    assert [r.id for _, r in to_claim([c])] == ["0"]


def test_to_claim_skips_claimed():
    c = camp(
        "a", rewards=[Reward("1", "R", "", 60, 1.0, False), Reward("2", "R", "", 60, 1.0, True)]
    )
    assert [(x.id, r.id) for x, r in to_claim([c])] == [("a", "1")]


def test_to_claim_takes_done_rewards_of_expired_campaigns_in_the_grace_period():
    # Kick keeps finished rewards claimable under Expired until the grace period ends.
    def done(cid, status, claimed=False, progress=1.0):
        return camp(
            cid, -2, status=status, rewards=[Reward(f"{cid}-r", "R", "", 60, progress, claimed)]
        )

    campaigns = [
        done("exp", "expired"),
        done("exp-half", "expired", progress=0.5),
        done("exp-claimed", "expired", claimed=True),
        done("exp-off", "expired"),
        done("act-off", "active"),
        done("odd", "unknown"),
        done("soon", "upcoming"),
    ]
    got = [c.id for c, _ in to_claim(campaigns, disabled={"exp-off", "act-off"})]
    assert got == ["exp", "act-off"]  # a disabled active campaign is still claimed, as before


async def test_pick_target_uses_listed_live_channel_in_category():
    c = camp("a", channels=["off", "wrongcat", "good"])
    api = FakeAPI(
        {
            "off": ChannelInfo("off", 1, None, False, []),
            "wrongcat": live("wrongcat", 99),
            "good": live("good"),
        }
    )
    target = await pick_target([c], set(), api, {}, NOW, 0.0)
    assert target.channel.slug == "good" and target.reward.id == "a-r"


async def test_pick_target_global_campaign_uses_category_streams():
    c = camp("g")
    api = FakeAPI({"top": live("top")}, ["top"])
    assert (await pick_target([c], set(), api, {}, NOW, 0.0)).channel.slug == "top"


async def test_pick_target_skips_recently_failed():
    c = camp("a", channels=["good"])
    api = FakeAPI({"good": live("good")})
    assert await pick_target([c], set(), api, {"good": 100.0}, NOW, 200.0) is None
    assert await pick_target([c], set(), api, {"good": 100.0}, NOW, 800.0) is not None


async def test_pick_target_none_when_all_offline():
    c = camp("a", channels=["off"])
    api = FakeAPI({"off": ChannelInfo("off", 1, None, False, [])})
    assert await pick_target([c], set(), api, {}, NOW, 0.0) is None


def test_stall_detector():
    s = StallDetector(600)
    s.reset(10, 0)
    assert not s.stalled(10, 599)
    assert s.stalled(10, 600)
    assert not s.stalled(11, 650)  # progress resets the window
    assert not s.stalled(11, 1249)
    assert s.stalled(11, 1250)


async def test_pick_target_skips_campaign_when_category_lookup_fails():
    class FailingAPI(FakeAPI):
        async def live_in_category(self, category_id, limit=24):
            raise KickError(503)

    first = camp("g", 2)
    second = camp("a", 48, channels=["good"], category=8)
    api = FailingAPI({"good": live("good", 8)})
    assert (await pick_target([first, second], set(), api, {}, NOW, 0.0)).campaign.id == "a"
    # Same game: the other campaign's channel counts for both, so g takes it without a search.
    second = camp("a", 48, channels=["good"])
    api = FailingAPI({"good": live("good")})
    target = await pick_target([first, second], set(), api, {}, NOW, 0.0)
    assert (target.campaign.id, target.channel.slug) == ("g", "good")


def test_stall_detector_resets_when_minutes_drop():
    s = StallDetector(600)
    s.reset(50, 0)
    assert not s.stalled(0, 100)
    assert not s.stalled(0, 699)
    assert s.stalled(0, 700)


def test_eligible_puts_preferred_first_each_group_by_end():
    a, b, c, d = camp("a", 48), camp("b", 5), camp("c", 30), camp("d", 10)
    order = eligible([a, b, c, d], set(), NOW, {"a", "c"})
    assert [x.id for x in order] == ["c", "a", "b", "d"]
    assert [x.id for x in eligible([a, b], {"a"}, NOW, {"a"})] == ["b"]  # disabled wins


async def test_pick_target_reports_skip_reasons():
    off = camp("off", channels=["x"])
    cool = camp("cool", channels=["c1", "c2"])
    broken = camp("broken", channels=["boom"])
    lookup = camp("lookup", channels=[])
    api = FakeAPI({"x": ChannelInfo("x", 1, None, False, []), "c1": live("c1"), "c2": live("c2")})
    api.channels["boom"] = None  # FakeAPI raises below

    async def channel(slug):
        if slug == "boom":
            raise KickError(500)
        return api.channels[slug]

    async def category(category_id, limit=24):
        raise KickError(500)

    api.channel, api.live_in_category = channel, category
    skipped = {}
    result = await pick_target(
        [off, cool, broken, lookup],
        set(),
        api,
        {"c1": 100.0, "c2": 100.0},
        NOW,
        200.0,
        skipped=skipped,
    )
    assert result is None
    assert skipped == {
        "off": "no live channel",
        "cool": "live channels on cooldown",
        "broken": "channel lookup failed",
        "lookup": "channel lookup failed",
    }


async def test_pick_target_target_campaign_not_in_skipped():
    c = camp("a", channels=["good"])
    skipped = {}
    await pick_target([c], set(), FakeAPI({"good": live("good")}), {}, NOW, 0.0, skipped=skipped)
    assert skipped == {}


async def test_followed_channels_tried_first_within_campaign():
    api = FakeAPI({s: live(s) for s in "abc"})
    target = await pick_target([camp("x", channels="abc")], set(), api, {}, NOW, 0, followed={"c"})
    assert target.channel.slug == "c"


async def test_followed_keeps_order_among_followed_and_others():
    api = FakeAPI({s: live(s) for s in "abcd"})
    target = await pick_target(
        [camp("x", channels="abcd")], set(), api, {}, NOW, 0, followed={"d", "b"}
    )
    assert target.channel.slug == "b"


class CountingAPI(FakeAPI):
    def __init__(self, channels, category_streams=()):
        super().__init__(channels, category_streams)
        self.calls = []

    async def channel(self, slug):
        self.calls.append(slug)
        found = self.channels[slug]
        if isinstance(found, Exception):
            raise found
        return found

    async def live_in_category(self, category_id, limit=24):
        self.calls.append(f"category:{category_id}")
        return self.category_streams


async def test_followed_live_channel_pulls_in_another_finishable_campaign():
    api = FakeAPI({"a": live("a"), "f": live("f")})
    first, second = camp("first", 5, channels="a"), camp("second", 48, channels="f")
    target = await pick_target([second, first], set(), api, {}, NOW, 0, followed={"f"})
    assert target.campaign.id == "second" and target.channel.slug == "f"


async def test_followed_in_a_category_campaign_beats_a_stranger():
    api = FakeAPI({"a": live("a"), "f": live("f", 8)}, ["top", "f"])
    api.channels["top"] = live("top", 8)
    first, second = camp("first", 5, channels="a"), camp("second", 48, category=8)
    target = await pick_target([first, second], set(), api, {}, NOW, 0, followed={"f"})
    assert target.campaign.id == "second" and target.channel.slug == "f"


async def test_followed_does_not_pull_in_an_unfinishable_campaign():
    api = FakeAPI({"a": live("a"), "f": live("f")})
    late = camp("late", 1, channels="f", rewards=[Reward("late-r", "R", "", 600)])
    first = camp("first", 48, channels="a")
    target = await pick_target([late, first], set(), api, {}, NOW, 0, followed={"f"})
    assert target.campaign.id == "first" and target.channel.slug == "a"


async def test_followed_falls_back_to_the_first_campaign_when_none_is_live():
    api = FakeAPI({"a": live("a"), "f": ChannelInfo("f", 1, None, False, [])})
    first, second = camp("first", 2, channels="a"), camp("second", 48, channels="bf")
    api.channels["b"] = live("b")
    target = await pick_target([first, second], set(), api, {}, NOW, 0, followed={"f"})
    assert target.campaign.id == "first" and target.channel.slug == "a"


async def test_own_pick_is_not_replaced_by_a_followed_channel():
    api = FakeAPI({"a": live("a"), "f": live("f")})
    first, second = camp("first", 2, channels="ab"), camp("second", 48, channels="f")
    api.channels["b"] = live("b")
    target = await pick_target(
        [first, second], set(), api, {}, NOW, 0, followed={"f"}, overrides={"first": "b"}
    )
    assert target.campaign.id == "first" and target.channel.slug == "b"


async def test_a_starred_campaign_is_not_replaced_by_a_followed_channel():
    api = FakeAPI({"a": live("a"), "f": live("f")})
    first, second = camp("first", 48, channels="a"), camp("second", 5, channels="f")
    target = await pick_target(
        [first, second], set(), api, {}, NOW, 0, preferred={"first"}, followed={"f"}
    )
    assert target.campaign.id == "first" and target.channel.slug == "a"


async def test_the_scan_keeps_a_pick_in_a_later_campaign():
    api = FakeAPI({"a": live("a"), "o": live("o"), "f": live("f")})
    first, second = camp("first", 5, channels="a"), camp("second", 48, channels="fo")
    skipped = {}
    target = await pick_target(
        [first, second],
        set(),
        api,
        {},
        NOW,
        0,
        followed={"f"},
        overrides={"second": "o"},
        skipped=skipped,
    )
    assert target.campaign.id == "second" and target.channel.slug == "o"
    assert skipped == {"first": "your channel pick is live in another campaign"}


async def test_the_passed_over_campaign_says_why():
    api = FakeAPI({"a": live("a"), "f": live("f")})
    first, second = camp("first", 5, channels="a"), camp("second", 48, channels="f")
    skipped = {}
    await pick_target([first, second], set(), api, {}, NOW, 0, followed={"f"}, skipped=skipped)
    assert skipped == {"first": "a channel you follow is live in another campaign"}


async def test_the_scan_searches_each_category_once():
    api = CountingAPI({"top": live("top"), "f": ChannelInfo("f", 1, None, False, [])}, ["top"])
    campaigns = [camp(c, 2 + i) for i, c in enumerate("xyz")]
    target = await pick_target(campaigns, set(), api, {}, NOW, 0, followed={"f"})
    assert target.campaign.id == "x" and api.calls.count("category:7") == 1


@pytest.mark.parametrize("status", [403, 429])
async def test_a_refusal_in_the_scan_while_watching_raises_and_keeps_the_watch(status):
    api = CountingAPI({"a": live("a"), "f": KickError(status)})
    first, second = camp("first", 5, channels="a"), camp("second", 48, channels="f")
    failed = {}
    with pytest.raises(KickError):
        await pick_target(
            [first, second],
            set(),
            api,
            failed,
            NOW,
            5.0,
            followed={"f"},
            current=cur(first, "a"),
        )
    assert failed == {"f": 5.0}


async def test_no_follows_means_no_lookups_in_other_campaigns():
    api = CountingAPI({"a": live("a"), "f": live("f")})
    first, second = camp("first", 5, channels="a"), camp("second", 48, channels="f")
    target = await pick_target([first, second], set(), api, {}, NOW, 0)
    assert target.channel.slug == "a" and api.calls == ["a"]


async def test_the_followed_scan_only_looks_up_followed_channels():
    api = CountingAPI({s: live(s) for s in "abcf"})
    first, second = camp("first", 5, channels="a"), camp("second", 48, channels="bcf")
    api.channels["f"] = ChannelInfo("f", 1, None, False, [])
    await pick_target([first, second], set(), api, {}, NOW, 0, followed={"f"})
    assert api.calls == ["a", "f"]


@pytest.mark.parametrize("status", [403, 429])
async def test_a_refused_lookup_in_the_followed_scan_keeps_the_first_target(status):
    api = CountingAPI({"a": live("a"), "f": KickError(status)})
    first, second = camp("first", 5, channels="a"), camp("second", 48, channels="f")
    failed = {}
    target = await pick_target([first, second], set(), api, failed, NOW, 5.0, followed={"f"})
    assert target.channel.slug == "a" and failed == {"f": 5.0}


@pytest.mark.parametrize("status", [403, 429])
async def test_a_refused_category_search_in_the_followed_scan_keeps_the_first_target(status):
    class RefusingAPI(CountingAPI):
        async def live_in_category(self, category_id, limit=24):
            raise KickError(status)

    api = RefusingAPI({"a": live("a")})
    first, second = camp("first", 5, channels="a"), camp("second", 48, category=8)
    failed, skipped = {}, {}
    target = await pick_target(
        [first, second], set(), api, failed, NOW, 5.0, followed={"f"}, skipped=skipped
    )
    assert target.channel.slug == "a" and failed == {"category:8": 5.0}
    assert skipped == {}  # the second campaign was only scanned for follows


async def test_followed_channel_on_cooldown_is_skipped():
    api = FakeAPI({s: live(s) for s in "abc"})
    target = await pick_target(
        [camp("x", channels="abc")], set(), api, {"c": 100.0}, NOW, 200.0, followed={"c"}
    )
    assert target.channel.slug == "a"


def test_star_beats_game_order_and_end_time():
    a = camp("a", 5, category=1)
    b = camp("b", 48, category=2)
    c = camp("c", 30, category=3)  # unlisted
    d = camp("d", 5, category=2)
    order = eligible([a, b, c, d], set(), NOW, {"a"}, game_order=[2, 1])
    assert [x.id for x in order] == ["a", "d", "b", "c"]  # the star, then game 2, then unlisted
    starred = eligible([a, b, c, d], set(), NOW, {"b"}, game_order=[2, 1])
    assert [x.id for x in starred] == ["b", "d", "a", "c"]


def test_eligible_unlisted_skip_drops_other_games():
    a, b = camp("a", category=1), camp("b", category=2)
    assert [x.id for x in eligible([a, b], set(), NOW, game_order=[2], unlisted="skip")] == ["b"]
    assert len(eligible([a, b], set(), NOW, game_order=[2], unlisted="mine")) == 2
    # An empty list means no priority, so "skip" must not mine nothing.
    assert len(eligible([a, b], set(), NOW, game_order=[], unlisted="skip")) == 2


async def test_pick_target_reports_not_in_priority_list():
    a, b = camp("a", channels=["x"], category=1), camp("b", channels=["y"], category=2)
    api = FakeAPI({"x": live("x", 1), "y": live("y", 2)})
    skipped = {}
    target = await pick_target(
        [a, b], set(), api, {}, NOW, 0.0, skipped=skipped, game_order=[2], unlisted="skip"
    )
    assert target.campaign.id == "b"
    assert skipped == {"a": "not in your priority list"}


def test_upcoming_campaign_is_not_eligible_starred_or_not():
    # Kick reports a not-yet-started campaign as "active"; it cannot earn yet
    upcoming = camp("up", 2)
    upcoming.starts_at = NOW + timedelta(days=1)
    started = camp("on", 48)
    started.starts_at = NOW - timedelta(hours=1)
    assert [c.id for c in eligible([upcoming, started], set(), NOW)] == ["on"]
    assert [c.id for c in eligible([upcoming, started], set(), NOW, {"up"})] == ["on"]


class RefusedAPI(FakeAPI):
    def __init__(self, status):
        super().__init__({})
        self.status, self.calls = status, 0

    async def channel(self, slug):
        self.calls += 1
        raise KickError(self.status)

    async def live_in_category(self, category_id, limit=24):
        self.calls += 1
        raise KickError(self.status)


@pytest.mark.parametrize("status", [403, 429])
async def test_pick_target_stops_on_first_refusal(status):
    api = RefusedAPI(status)
    campaigns = [camp(f"c{i}", channels=[f"s{i}{j}" for j in range(20)]) for i in range(10)]
    with pytest.raises(KickError) as info:
        await pick_target(campaigns, set(), api, {}, NOW, 0.0)
    assert info.value.status == status and api.calls == 1


async def test_pick_target_stops_on_refused_category_lookup():
    api = RefusedAPI(403)
    with pytest.raises(KickError):
        await pick_target([camp("g"), camp("h")], set(), api, {}, NOW, 0.0)
    assert api.calls == 1


async def test_blocked_channel_is_never_picked():
    api = FakeAPI({"a": live("a"), "b": live("b")}, ["a", "b"])
    target = await pick_target([camp("c")], set(), api, {}, NOW, 0.0, blocked={"a"})
    assert target.channel.slug == "b"


async def test_all_channels_blocked_gives_reason():
    api = FakeAPI({"a": live("a"), "b": live("b")}, ["a", "b"])
    skipped = {}
    target = await pick_target(
        [camp("c")], set(), api, {}, NOW, 0.0, skipped=skipped, blocked={"a", "b"}
    )
    assert target is None and skipped == {"c": "all live channels are blocked"}


async def test_blocked_and_cooling_is_not_reported_as_all_blocked():
    api = FakeAPI({"a": live("a"), "b": live("b")}, ["a", "b"])
    skipped = {}
    await pick_target([camp("c")], set(), api, {"b": 0.0}, NOW, 1.0, skipped=skipped, blocked={"a"})
    assert skipped == {"c": "live channels on cooldown"}


def test_ignored_reward_is_skipped_case_insensitively():
    c = camp("a", rewards=[Reward("1", "Hoodie", "", 60), Reward("2", " Sticker ", "", 60)])
    assert next_reward(c, {"hoodie"}).id == "2"
    assert next_reward(c, {"hoodie", "sticker"}) is None
    assert next_reward(c).id == "1"


def test_ignored_reward_with_a_long_name_matches_its_stored_prefix():
    long = "X" * 150
    c = camp("a", rewards=[Reward("1", long, "", 60), Reward("2", "Sticker", "", 60)])
    assert next_reward(c, {long[:100].lower()}).id == "2"


def test_to_claim_skips_ignored_rewards():
    c = camp(
        "a",
        rewards=[Reward("1", "Hoodie", "", 60, 1.0), Reward("2", "Cap", "", 60, 1.0)],
    )
    assert [r.id for _, r in to_claim([c], {"hoodie"})] == ["2"]


def test_eligible_drops_campaign_with_only_ignored_rewards():
    a = camp("a", rewards=[Reward("1", "Hoodie", "", 60)])
    b = camp("b", rewards=[Reward("2", "Cap", "", 60)])
    assert [c.id for c in eligible([a, b], set(), NOW, ignored={"hoodie"})] == ["b"]


async def test_campaign_of_ignored_rewards_gets_reason():
    a = camp("a", rewards=[Reward("1", "Hoodie", "", 60)])
    api = FakeAPI({"a": live("a")}, ["a"])
    skipped = {}
    target = await pick_target([a], set(), api, {}, NOW, 0.0, skipped=skipped, ignored={"hoodie"})
    assert target is None and skipped == {"a": "all remaining rewards are ignored"}


async def test_blocked_slug_is_compared_in_lowercase():
    api = FakeAPI({"A": live("A")}, ["A"])
    skipped = {}
    target = await pick_target(
        [camp("c")], set(), api, {}, NOW, 0.0, skipped=skipped, blocked={"a"}
    )
    assert target is None and skipped == {"c": "all live channels are blocked"}


async def test_blocked_category_results_are_reported_without_lookups():
    offline = ChannelInfo("a", 1, None, False, [])
    api = FakeAPI({"a": offline, "b": live("b", category=9)}, ["a", "b"])
    skipped = {}
    await pick_target([camp("c")], set(), api, {}, NOW, 0.0, skipped=skipped, blocked={"a", "b"})
    assert skipped == {"c": "all live channels are blocked"}


class PartlyRefusedAPI(FakeAPI):
    def __init__(self, channels, refused=(), refuse_category=()):
        super().__init__(channels, ["z"])
        self.refused, self.refuse_category, self.calls = set(refused), set(refuse_category), 0

    async def channel(self, slug):
        self.calls += 1
        if slug in self.refused:
            raise KickError(403)
        return self.channels[slug]

    async def live_in_category(self, category_id, limit=24):
        self.calls += 1
        if category_id in self.refuse_category:
            raise KickError(403)
        return self.category_streams


async def test_refused_slug_goes_on_cooldown_so_the_next_pass_moves_on():
    api = PartlyRefusedAPI({"z": live("z")}, refused={"a"})
    campaigns = [camp("c1", 2, channels=["a"]), camp("c2", 48, channels=["z"])]
    failed, picked = {}, None
    for clock in (0.0, 1.0, 2.0):
        try:
            picked = await pick_target(campaigns, set(), api, failed, NOW, clock)
        except KickError:
            continue
        break
    assert picked.channel.slug == "z" and "a" in failed


async def test_refused_category_lookup_is_skipped_next_pass_without_a_slug_key():
    api = PartlyRefusedAPI({"z": live("z", 8)}, refuse_category={7})
    campaigns = [camp("c1", 2), camp("c2", 48, category=8, channels=["z"])]
    failed, skipped = {}, {}
    with pytest.raises(KickError):
        await pick_target(campaigns, set(), api, failed, NOW, 0.0, skipped=skipped)
    target = await pick_target(campaigns, set(), api, failed, NOW, 1.0, skipped=skipped)
    assert target.campaign.id == "c2"
    assert skipped["c1"] == "Kick refused the channel search"
    assert all(":" in key for key in failed)  # kept apart from slugs


async def test_all_refused_costs_one_request_per_pass():
    api = RefusedAPI(403)
    campaigns = [camp(f"c{i}", channels=[f"s{i}"]) for i in range(3)]
    failed = {}
    for clock in (0.0, 1.0, 2.0):
        before = api.calls
        with pytest.raises(KickError):
            await pick_target(campaigns, set(), api, failed, NOW, clock)
        assert api.calls - before == 1


async def test_all_listed_channels_blocked_gives_reason_without_lookups():
    class CountingAPI(FakeAPI):
        calls: list[str] = []

        async def channel(self, slug):
            self.calls.append(slug)
            raise KickError(429)

    api = CountingAPI({})
    api.calls = []
    skipped = {}
    campaigns = [camp("A", 2, channels=["b1", "b2"]), camp("B", 48, channels=["x"])]
    api.channels = {"x": live("x")}

    async def channel(slug):
        api.calls.append(slug)
        if slug.startswith("b"):
            raise KickError(429)
        return api.channels[slug]

    api.channel = channel
    target = await pick_target(
        campaigns, set(), api, {}, NOW, 0.0, skipped=skipped, blocked={"b1", "b2"}
    )
    assert target.channel.slug == "x" and api.calls == ["x"]
    assert skipped == {"A": "all its channels are blocked"}


async def test_refused_category_cools_down_for_every_campaign_in_it():
    # two campaigns in the refused category: the second must not ask Kick again
    api = PartlyRefusedAPI({}, refuse_category={7})
    campaigns = [camp("c1", 2), camp("c2", 48)]
    failed = {}
    with pytest.raises(KickError):
        await pick_target(campaigns, set(), api, failed, NOW, 0.0)
    assert await pick_target(campaigns, set(), api, failed, NOW, 1.0) is None
    assert list(failed) == ["category:7"]


class RecordingAPI(FakeAPI):
    def __init__(self, channels, category_streams=()):
        super().__init__(channels, category_streams)
        self.calls = []

    async def channel(self, slug):
        self.calls.append(slug)
        return self.channels.get(slug, ChannelInfo(slug, 1, 2, False, []))


async def test_override_tried_first_when_live():
    api = RecordingAPI({s: live(s) for s in ("pick", "a", "b")}, ["a", "b"])
    target = await pick_target([camp("c")], set(), api, {}, NOW, 0.0, overrides={"c": "pick"})
    assert target.channel.slug == "pick"


async def test_override_offline_falls_back():
    api = RecordingAPI({s: live(s) for s in ("a", "b")}, ["a", "b"])
    target = await pick_target([camp("c")], set(), api, {}, NOW, 0.0, overrides={"c": "pick"})
    assert target.channel.slug == "a" and api.calls == ["pick", "a"]


async def test_override_outside_campaign_list_ignored():
    api = RecordingAPI({"a": live("a"), "zzz": live("zzz")})
    target = await pick_target(
        [camp("c", channels=["a"])], set(), api, {}, NOW, 0.0, overrides={"c": "zzz"}
    )
    assert target.channel.slug == "a" and "zzz" not in api.calls


async def test_followed_outside_category_results_tried():
    api = RecordingAPI({"a": live("a"), "fav": live("fav")}, ["a"])
    target = await pick_target([camp("c")], set(), api, {}, NOW, 0.0, followed={"Fav"})
    assert target.channel.slug == "fav"


async def test_followed_match_ignores_case():
    api = RecordingAPI({s: live(s) for s in ("a", "b")}, ["b", "a"])
    target = await pick_target([camp("c")], set(), api, {}, NOW, 0.0, followed={"A"})
    assert target.channel.slug == "a" and api.calls == ["a"]


async def test_followed_extra_lookups_capped():
    followed = {f"f{i:02}" for i in range(50)}
    api = RecordingAPI({})
    assert await pick_target([camp("c")], set(), api, {}, NOW, 0.0, followed=followed) is None
    assert len(api.calls) == 10


async def test_blocked_override_not_watched():
    api = RecordingAPI({"pick": live("pick"), "a": live("a")}, ["a"])
    target = await pick_target(
        [camp("c")], set(), api, {}, NOW, 0.0, overrides={"c": "pick"}, blocked={"pick"}
    )
    assert target.channel.slug == "a" and "pick" not in api.calls


async def test_blocked_results_with_offline_followed_extra_keep_reason():
    api = RecordingAPI({}, ["a", "b"])
    skipped = {}
    await pick_target(
        [camp("c")], set(), api, {}, NOW, 0.0, skipped=skipped, blocked={"a", "b"}, followed={"fav"}
    )
    assert skipped == {"c": "all live channels are blocked"} and api.calls == ["fav"]


async def test_cooling_results_with_offline_followed_extra_keep_reason():
    api = RecordingAPI({}, ["a", "b"])
    skipped = {}
    failed = {"a": 0.0, "b": 0.0}
    await pick_target([camp("c")], set(), api, failed, NOW, 1.0, skipped=skipped, followed={"fav"})
    assert skipped == {"c": "live channels on cooldown"}


async def test_failed_followed_extra_does_not_change_reason():
    class FailingAPI(RecordingAPI):
        async def channel(self, slug):
            self.calls.append(slug)
            raise KickError(500)

    api = FailingAPI({}, ["a"])
    skipped = {}
    await pick_target(
        [camp("c")], set(), api, {"a": 0.0}, NOW, 1.0, skipped=skipped, followed={"fav"}
    )
    assert skipped == {"c": "live channels on cooldown"}


async def test_each_channel_is_looked_up_once_per_pick():
    followed = {f"f{i:02}" for i in range(50)}
    api = RecordingAPI({})
    campaigns = [camp("c1", 2), camp("c2", 24), camp("c3", 48)]
    assert await pick_target(campaigns, set(), api, {}, NOW, 0.0, followed=followed) is None
    assert len(api.calls) == 10


async def test_followed_extra_cap_counts_only_real_lookups():
    followed = {f"f{i:02}" for i in range(12)}
    api = RecordingAPI({})
    blocked = {"f00", "f01", "f02"}
    await pick_target([camp("c")], set(), api, {}, NOW, 0.0, followed=followed, blocked=blocked)
    assert api.calls == [f"f{i:02}" for i in range(3, 12)]


async def test_followed_extra_cap_skips_cooling_slugs():
    followed = {f"f{i:02}" for i in range(12)}
    api = RecordingAPI({})
    failed = {"f00": 0.0, "f01": 0.0}
    await pick_target([camp("c")], set(), api, failed, NOW, 1.0, followed=followed)
    assert api.calls == [f"f{i:02}" for i in range(2, 12)]


async def test_override_uses_the_campaign_list_spelling():
    api = RecordingAPI({"Pick": live("Pick")})
    target = await pick_target(
        [camp("c", channels=["a", "Pick"])], set(), api, {"Pick": 0.0}, NOW, 1.0,
        overrides={"c": "pick"},
    )  # fmt: skip
    assert target is None and api.calls == ["a"]


def test_is_cooling():
    failed = {"foo": 100.0, "category:7": 100.0}
    assert is_cooling(failed, "Foo", 699.0) and not is_cooling(failed, "Foo", 700.0)
    assert is_cooling(failed, "category:7", 100.0) and not is_cooling(failed, "bar", 100.0)
    assert not is_cooling(failed, "foo", 110.0, cooldown=10)


@pytest.mark.parametrize("stored", ["pick", "Pick", "PICK"])
@pytest.mark.parametrize(
    ("campaigns", "streams", "kw"),
    [
        ([camp("c", channels=["Pick"])], [], {}),
        ([camp("c", channels=["pick"])], [], {}),
        ([camp("c")], ["Pick"], {}),
        ([camp("c")], [], {"followed": {"Pick"}}),
        ([camp("c")], [], {"overrides": {"c": "pick"}}),
        ([camp("c"), camp("d", channels=["Pick"])], [], {}),  # d's channel is a stack extra of c
    ],
    ids=["list", "lower-case list", "category result", "follow", "override", "stack extra"],
)
async def test_a_cooldown_counts_in_every_spelling(campaigns, streams, kw, stored):
    api = RecordingAPI({"pick": live("pick"), "Pick": live("Pick")}, streams)
    failed = {stored: 0.0}
    assert await pick_target(campaigns, set(), api, failed, NOW, 1.0, **kw) is None
    assert api.calls == [] and failed == {stored: 0.0}  # the miner reads its own keys back


async def test_the_latest_of_two_spellings_decides_a_cooldown():
    api = RecordingAPI({"pick": live("pick")})
    for failed in ({"Pick": 900.0, "pick": 0.0}, {"pick": 900.0, "Pick": 0.0}):
        c = camp("c", channels=["pick"])
        assert await pick_target([c], set(), api, failed, NOW, 1000.0) is None
    assert api.calls == []


async def test_refusals_are_stored_in_lower_case():
    api = OptionalRefusalAPI({"Fine": live("Fine", 8)}, refuse={"Loud": 429})
    big = camp("BIG", 5, channels=["Loud", "Other"])
    campaigns = [big, camp("small", channels=["Fine"], category=8)]
    failed = {}
    with pytest.raises(KickError):
        await pick_target(campaigns, set(), api, failed, NOW, 5.0)
    assert failed == {"loud": 5.0, "list:big": 5.0}
    target = await pick_target(campaigns, set(), api, failed, NOW, 6.0)
    assert target.channel.slug == "Fine" and api.calls == ["Loud", "Fine"]


class OptionalRefusalAPI(RecordingAPI):
    def __init__(self, channels, category_streams=(), refuse=None):
        super().__init__(channels, category_streams)
        self.refuse = refuse or {}

    async def channel(self, slug):
        if slug in self.refuse:
            self.calls.append(slug)
            raise KickError(self.refuse[slug])
        return await super().channel(slug)


@pytest.mark.parametrize("status", [403, 429])
async def test_refused_followed_extra_does_not_raise_and_stops_the_extras(status):
    api = OptionalRefusalAPI({"a": live("a")}, ["a"], {"fav1": status})
    failed = {}
    target = await pick_target(
        [camp("c")], set(), api, failed, NOW, 5.0, followed={"fav1", "fav2"}, blocked=set()
    )
    assert target.channel.slug == "a"
    assert failed == {"fav1": 5.0} and "fav2" not in api.calls


@pytest.mark.parametrize("status", [403, 429])
async def test_refused_override_on_a_campaign_without_a_list_does_not_raise(status):
    api = OptionalRefusalAPI({"a": live("a")}, ["a"], {"pick": status})
    failed = {}
    target = await pick_target(
        [camp("c")], set(), api, failed, NOW, 5.0, overrides={"c": "pick"}, followed={"fav"}
    )
    assert target.channel.slug == "a" and "pick" in failed and "fav" not in api.calls


async def test_refused_listed_override_still_raises():
    api = OptionalRefusalAPI({"a": live("a")}, refuse={"pick": 403})
    with pytest.raises(KickError):
        await pick_target(
            [camp("c", channels=["a", "pick"])], set(), api, {}, NOW, 0.0, overrides={"c": "pick"}
        )


async def test_refused_own_list_channel_still_raises_after_a_followed_extra():
    api = OptionalRefusalAPI({}, ["a"], {"a": 429})
    with pytest.raises(KickError):
        await pick_target([camp("c")], set(), api, {}, NOW, 0.0, followed={"fav"})
    assert api.calls[0] == "fav"


def hopeless(cid, ends_in_h=2, category=7):
    # needs 600 min but ends in 2 h
    return camp(cid, ends_in_h, rewards=[Reward(f"{cid}-r", "R", "", 600)], category=category)


def test_finishable_campaign_ranks_before_unfinishable_same_game():
    late, soon = camp("late", 48), hopeless("soon")
    assert [c.id for c in eligible([soon, late], set(), NOW)] == ["late", "soon"]


def test_finishability_beats_star():
    # An unfinishable campaign earns nothing, so a star does not lift it above one that can finish.
    late, soon = camp("late", 48), hopeless("soon")
    assert [c.id for c in eligible([late, soon], set(), NOW, {"soon"})] == ["late", "soon"]


def test_finishability_beats_game_order():
    late, soon = camp("late", 48, category=1), hopeless("soon", category=2)
    order = eligible([late, soon], set(), NOW, game_order=[2, 1])
    assert [c.id for c in order] == ["late", "soon"]


def test_game_order_and_star_still_order_the_finishable_and_the_unfinishable():
    a, b = camp("a", 48, category=1), camp("b", 48, category=2)
    x, y = hopeless("x", category=1), hopeless("y", category=2)
    order = eligible([a, b, x, y], set(), NOW, {"a", "x"}, game_order=[2, 1])
    assert [c.id for c in order] == ["a", "b", "x", "y"]
    assert [c.id for c in eligible([a, b, x, y], set(), NOW, {"a", "x"})] == ["a", "b", "x", "y"]


@pytest.mark.parametrize("mode", ["priority", "ending_soonest"])
def test_star_goes_before_the_game_list_and_the_end_date(mode):
    a, b = camp("a", 5, category=1), camp("b", 48, category=2)
    assert [c.id for c in eligible([a, b], set(), NOW, game_order=[1], order=mode)] == ["a", "b"]
    assert [c.id for c in eligible([a, b], set(), NOW, {"b"}, game_order=[1], order=mode)] == [
        "b",
        "a",
    ]


@pytest.mark.parametrize("mode", ["priority", "ending_soonest"])
def test_a_star_does_not_hold_back_an_urgent_campaign(mode):
    star = camp("star", 48, category=2, rewards=[Reward("r", "R", "", 120)])
    soon = camp("soon", 2, category=1, rewards=[Reward("r", "R", "", 60)])
    r = ranked([star, soon], set(), NOW, {"star"}, game_order=[1], order=mode)
    assert [c.id for c in r.order] == ["soon", "star"]
    assert r.urgent == {"soon"} and not r.at_risk


@pytest.mark.parametrize(
    ("starts", "ends", "room"),
    [
        (None, 60, 65),
        (-30, 60, 65),
        (20, 60, 45),  # watching cannot start before the campaign does
        (None, -10, -5),
        (-30, None, float("inf")),
    ],
)
def test_campaign_room(starts, ends, room):
    start, end = (None if m is None else NOW + timedelta(minutes=m) for m in (starts, ends))
    assert campaign_room(replace(camp("a"), starts_at=start, ends_at=end), NOW) == room


def test_can_finish_grace_is_five_minutes():
    def needs(minutes):
        return camp("g", 1, rewards=[Reward("r", "R", "", 60 + minutes)])  # ends in 60 min

    assert can_finish(needs(5), NOW, frozenset())
    assert not can_finish(needs(6), NOW, frozenset())


def test_finish_info_has_the_same_grace():
    def needs(minutes):
        return camp("g", 1, rewards=[Reward("r", "R", "", 60 + minutes)])  # ends in 60 min

    assert finish_info(needs(5), NOW)["will_finish"] is True
    assert finish_info(needs(6), NOW)["will_finish"] is False


def test_stale_progress_at_a_pick_keeps_a_tight_campaign():
    # Needs 300 min and ends 302 min after the progress was read; the pick runs 3 min later.
    tight = camp("tight", 302 / 60, rewards=[Reward("r", "R", "", 300)])
    later = camp("later", 48)
    now = NOW + timedelta(minutes=3)
    assert can_finish(tight, now, frozenset())
    assert [c.id for c in eligible([later, tight], set(), now)] == ["tight", "later"]


def test_can_finish_uses_next_wanted_reward():
    tiers = [
        Reward("r1", "A", "", 60),
        Reward("r2", "B", "", 120),
        Reward("r3", "C", "", 180),
    ]
    c = camp("a", 1, rewards=tiers)  # 60 min of watching fit in 1 h; 180 do not
    assert can_finish(c, NOW, frozenset())
    assert not can_finish(c, NOW, {"a"})  # next wanted is the 120 tier
    # the only unfinishable reward is ignored: the campaign still counts as finishable
    tiers[0].progress = 1.0
    assert can_finish(camp("b", 1, rewards=[tiers[0], Reward("r4", "D", "", 60)]), NOW, set())
    big = camp("c", 1, rewards=[Reward("r5", "A", "", 60), Reward("r6", "Big", "", 600)])
    assert can_finish(big, NOW, {"big"})
    assert not can_finish(big, NOW, {"a"})
    assert can_finish(camp("d", 1, rewards=[Reward("r7", "A", "", 60, 0.5)]), NOW, set())  # 30 left


def test_finish_info_leaves_ignored_rewards_out():
    big = camp("c", 2, rewards=[Reward("a", "A", "", 60), Reward("b", "Big", "", 600)])
    assert finish_info(big, NOW) == {"needed_minutes": 600, "will_finish": False}
    assert finish_info(big, NOW, {"big"}) == {"needed_minutes": 60, "will_finish": True}
    assert finish_info(big, NOW, {"a", "big"}) is None  # nothing wanted is left


def test_can_finish_without_end_or_reward_is_true():
    open_ended = camp("a")
    open_ended.ends_at = None
    assert can_finish(open_ended, NOW, frozenset())
    assert can_finish(camp("b", rewards=[]), NOW, frozenset())


def test_can_finish_upcoming_counts_from_start():
    c = camp("a", 11, rewards=[Reward("r", "R", "", 120)])
    c.starts_at = NOW + timedelta(hours=10)  # starts at +10 h, needs 2 h, ends at +11 h
    assert not can_finish(c, NOW, frozenset())
    c.starts_at = NOW + timedelta(hours=8)
    assert can_finish(c, NOW, frozenset())


async def test_pick_target_seen_for_a_category_campaign():
    c = camp("g")
    listing = [
        LiveChannel("top", 9, "T", True, "https://x/t.webp"),
        LiveChannel("alt", 3, "A", True),
    ]
    api = FakeAPI({"top": live("top")}, listing)
    seen = {}
    await pick_target([c], set(), api, {}, NOW, 0.0, seen=seen)
    assert seen == {"g": listing}


async def test_pick_target_seen_for_an_own_list_marks_unlooked_slugs():
    c = camp("a", channels=["off", "good", "later"])
    api = FakeAPI(
        {
            "off": ChannelInfo("off", 1, None, False, [], "Off", "", None),
            "good": ChannelInfo("good", 1, 2, True, [7], "Good", "Title", 50),
        }
    )
    seen = {}
    assert (await pick_target([c], set(), api, {}, NOW, 0.0, seen=seen)).channel.slug == "good"
    assert seen["a"] == [
        LiveChannel("off", None, "", False),
        LiveChannel("good", 50, "Title", True),  # no blocked channel API picture
        LiveChannel("later", None, "", None),
    ]


async def test_pick_target_seen_keeps_campaigns_tried_without_a_target():
    c = camp("a", channels=["off"])
    api = FakeAPI({"off": ChannelInfo("off", 1, None, False, [])})
    seen = {}
    assert await pick_target([c], set(), api, {}, NOW, 0.0, seen=seen) is None
    assert seen == {"a": [LiveChannel("off", None, "", False)]}


async def test_pick_target_seen_live_only_in_the_campaign_category():
    c = camp("a", channels=["other"])  # category 7
    api = FakeAPI({"other": ChannelInfo("other", 1, 2, True, [9], "Other", "T", 5)})
    seen = {}
    assert await pick_target([c], set(), api, {}, NOW, 0.0, seen=seen) is None
    assert seen["a"] == [LiveChannel("other", 5, "T", False)]
    # no livestream id: the pick skips it, so the row must not offer Watch either
    api = FakeAPI({"other": ChannelInfo("other", 1, None, True, [7], "Other", "T", 5)})
    assert await pick_target([c], set(), api, {}, NOW, 0.0, seen=seen) is None
    assert seen["a"] == [LiveChannel("other", 5, "T", False)]


def test_can_finish_grace_boundary_is_inclusive_to_the_second():
    c = camp("g", rewards=[Reward("r", "R", "", 60)])  # needs 60 min
    c.ends_at = NOW + timedelta(minutes=60) - FINISH_GRACE
    assert can_finish(c, NOW, frozenset())
    c.ends_at -= timedelta(seconds=1)
    assert not can_finish(c, NOW, frozenset())


# The running watch (`current`) keeps its channel within its class across refreshes.


def cur(campaign, slug):
    return Target(campaign, campaign.rewards[0], live(slug))


async def test_the_current_followed_channel_stays_when_another_followed_has_more_viewers():
    c = camp("x")
    api = FakeAPI({"fa": live("fa"), "fb": live("fb")}, ["fa", "fb"])
    fav = {"fa", "fb"}
    assert (await pick_target([c], set(), api, {}, NOW, 0, followed=fav)).channel.slug == "fa"
    target = await pick_target([c], set(), api, {}, NOW, 0, followed=fav, current=cur(c, "fb"))
    assert target.channel.slug == "fb"


async def test_the_current_channel_you_do_not_follow_stays_over_the_busiest():
    c = camp("x")
    api = FakeAPI({s: live(s) for s in "abc"}, list("abc"))
    target = await pick_target([c], set(), api, {}, NOW, 0, current=cur(c, "b"))
    assert target.channel.slug == "b"


async def test_a_followed_channel_beats_a_current_one_you_do_not_follow():
    c = camp("x")
    api = FakeAPI({"a": live("a"), "f": live("f")}, ["a", "f"])
    target = await pick_target([c], set(), api, {}, NOW, 0, followed={"f"}, current=cur(c, "a"))
    assert target.channel.slug == "f"


async def test_a_channel_pick_beats_the_current_channel():
    c = camp("x", channels="pf")
    api = FakeAPI({"p": live("p"), "f": live("f")})
    target = await pick_target(
        [c], set(), api, {}, NOW, 0, followed={"f"}, overrides={"x": "p"}, current=cur(c, "f")
    )
    assert target.channel.slug == "p"


@pytest.mark.parametrize("case", ["offline", "other_category", "blocked", "cooling", "not_on_list"])
async def test_a_current_channel_that_no_longer_qualifies_is_passed_over(case):
    c = camp("x", channels="ac" if case == "not_on_list" else "")
    b = {"offline": ChannelInfo("b", 1, None, False, []), "other_category": live("b", 8)}
    api = CountingAPI({"a": live("a"), "b": b.get(case, live("b"))}, ["b", "a"])
    target = await pick_target(
        [c],
        set(),
        api,
        {"b": 100.0} if case == "cooling" else {},
        NOW,
        200.0,
        blocked={"b"} if case == "blocked" else set(),
        current=cur(c, "b"),
    )
    assert target.channel.slug == "a"
    if case in ("blocked", "cooling", "not_on_list"):
        assert "b" not in api.calls


async def test_current_only_counts_in_its_own_campaign():
    c = camp("x")
    api = FakeAPI({"a": live("a"), "b": live("b")}, ["a", "b"])
    target = await pick_target([c], set(), api, {}, NOW, 0, current=cur(camp("other"), "b"))
    assert target.channel.slug == "a"


async def test_keeping_the_current_channel_costs_no_extra_lookup():
    c = camp("x")
    api = CountingAPI({"fa": live("fa"), "fb": live("fb")}, ["fa", "fb"])
    await pick_target([c], set(), api, {}, NOW, 0, followed={"fa", "fb"}, current=cur(c, "fb"))
    assert api.calls == ["category:7", "fb"]


async def test_the_follow_scan_keeps_a_current_followed_channel_in_a_later_campaign():
    first, second = camp("first", 5, channels="a"), camp("second", 48)
    api = FakeAPI({"a": live("a"), "f1": live("f1"), "f2": live("f2")}, ["f1", "f2"])
    fav = {"f1", "f2"}
    target = await pick_target([second, first], set(), api, {}, NOW, 0, followed=fav)
    assert (target.campaign.id, target.channel.slug) == ("second", "f1")
    target = await pick_target(
        [second, first], set(), api, {}, NOW, 0, followed=fav, current=cur(second, "f2")
    )
    assert (target.campaign.id, target.channel.slug) == ("second", "f2")


async def test_the_watched_channel_stays_when_it_drops_out_of_the_category_results():
    # The search returns the 24 busiest channels. A small one that slips to place 25 is still live
    # and still earns, so leaving it would only cost a restart: one lookup decides instead of the
    # list, as TwitchDropsMiner's refresh_watched_channel does.
    c = camp("x")
    api = CountingAPI({"a": live("a"), "Gone": live("Gone")}, ["a"])
    target = await pick_target([c], set(), api, {}, NOW, 0, current=cur(c, "Gone"))
    assert target.channel.slug == "Gone"  # as spelled: Miner._same_watch compares the text
    assert api.calls == ["category:7", "Gone"]


@pytest.mark.parametrize(
    "case", ["offline", "other_category", "blocked", "cooling", "flagged_offline", "other_campaign"]
)
async def test_a_watched_channel_outside_the_results_that_no_longer_qualifies_is_left(case):
    c = camp("x")
    gone = {"offline": ChannelInfo("gone", 1, None, False, []), "other_category": live("gone", 8)}
    api = CountingAPI({"a": live("a"), "gone": gone.get(case, live("gone"))}, ["a"])
    target = await pick_target(
        [c],
        set(),
        api,
        {"gone": 100.0} if case == "cooling" else {},
        NOW,
        200.0,
        blocked={"gone"} if case == "blocked" else set(),
        offline={"gone"} if case == "flagged_offline" else set(),
        current=cur(camp("other") if case == "other_campaign" else c, "gone"),
    )
    assert target.channel.slug == "a"
    assert ("gone" in api.calls) == (case in gone)


async def test_a_followed_channel_beats_the_watched_one_outside_the_results():
    c = camp("x")
    api = CountingAPI({s: live(s) for s in ("a", "f", "gone")}, ["a", "f"])
    target = await pick_target([c], set(), api, {}, NOW, 0, followed={"f"}, current=cur(c, "gone"))
    assert target.channel.slug == "f" and "gone" not in api.calls


@pytest.mark.parametrize("status", [0, 403, 429, 503])
async def test_a_failed_lookup_of_the_watched_channel_outside_the_results_keeps_it(status):
    c, failed = camp("x"), {}
    api = CountingAPI({"a": live("a"), "gone": KickError(status)}, ["a"])
    current = cur(c, "gone")
    target = await pick_target([c], set(), api, failed, NOW, 0, current=current)
    assert target.channel is current.channel and failed == {}


async def test_a_refused_extra_does_not_move_the_watched_channel():
    # Kick refused the extra f, which ends the extras of this pick; the watch is not one of them.
    c = camp("x")
    api = CountingAPI({"a": live("a"), "f": KickError(429), "gone": live("gone")}, ["a"])
    target = await pick_target([c], set(), api, {}, NOW, 0, followed={"f"}, current=cur(c, "gone"))
    assert target.channel.slug == "gone" and api.calls == ["category:7", "f", "gone"]


async def test_the_watched_channel_stays_when_the_category_search_fails():
    class FailingSearchAPI(CountingAPI):
        async def live_in_category(self, category_id, limit=24):
            raise KickError(503)

    c, api = camp("x"), FailingSearchAPI({"gone": live("gone")})
    target = await pick_target([c], set(), api, {}, NOW, 0, current=cur(c, "gone"))
    assert target.channel.slug == "gone"


@pytest.mark.parametrize("status", [500, 429, 403])
@pytest.mark.parametrize("streams", [["a", "fb"], ["a"]], ids=["in_results", "followed_extra"])
async def test_a_failed_lookup_of_the_current_channel_keeps_it(status, streams):
    c = camp("x")
    api = CountingAPI({"a": live("a"), "fb": KickError(status)}, streams)
    failed = {}
    current = cur(c, "fb")
    target = await pick_target(
        [c], set(), api, failed, NOW, 0, followed={"a", "fb"}, current=current
    )
    assert target.channel is current.channel and target.campaign is c
    assert "fb" not in failed
    assert api.calls == ["category:7", "fb"]


@pytest.mark.parametrize("status", [500, 403])
async def test_a_failed_lookup_of_the_current_channel_in_an_earlier_campaign_keeps_it(status):
    # An earlier campaign lists the watched channel; its failed lookup must not move the watch.
    earlier, c = camp("z", 2, channels="b", category=8), camp("x")
    api = CountingAPI({"a": live("a"), "b": KickError(status)}, ["b", "a"])
    failed = {}
    current = cur(c, "b")
    target = await pick_target([earlier, c], set(), api, failed, NOW, 0, current=current)
    assert (target.campaign.id, target.channel) == ("x", current.channel)
    assert "b" not in failed
    assert api.calls.count("b") == 1


@pytest.mark.parametrize("status", [404, 400])
async def test_a_current_channel_kick_says_is_gone_is_not_kept(status):
    # Only a refusal, a server or a network error keeps the running watch; a 4xx means the
    # channel itself is the problem, so the pick moves on as before.
    c = camp("x")
    api = CountingAPI({"a": live("a"), "b": KickError(status)}, ["b", "a"])
    target = await pick_target([c], set(), api, {}, NOW, 0, current=cur(c, "b"))
    assert target.channel.slug == "a"


async def test_a_network_error_on_the_current_channel_keeps_it():
    c = camp("x")
    current = cur(c, "b")
    api = CountingAPI({"a": live("a"), "b": KickError(0)}, ["b", "a"])
    target = await pick_target([c], set(), api, {}, NOW, 0, current=current)
    assert target.channel is current.channel


@pytest.mark.parametrize("status", [429, 500])
async def test_the_follow_scan_keeps_a_current_followed_channel_whose_lookup_fails(status):
    # The watch runs on f in the second campaign of the tier; the first campaign's channel a is
    # not followed, so the scan reaches f, whose failed lookup keeps it instead of raising.
    first, second = camp("first", 5, channels="a"), camp("second", 48, channels="f")
    api = CountingAPI({"a": live("a"), "f": KickError(status)})
    current = cur(second, "f")
    target = await pick_target(
        [second, first], set(), api, {}, NOW, 0, followed={"f"}, current=current
    )
    assert (target.campaign.id, target.channel) == ("second", current.channel)


async def test_a_cooling_category_keeps_the_running_watch():
    c = camp("A")
    api = CountingAPI({"x": live("x")})
    target = await pick_target(
        [c], set(), api, {"category:7": 1000.0}, NOW, 1300.0, current=cur(c, "x")
    )
    assert target.channel.slug == "x"
    assert "category:7" not in api.calls


async def test_a_cooling_category_keeps_the_running_watch_when_its_lookup_fails():
    c = camp("A")
    api = CountingAPI({"x": KickError(429)})
    current = cur(c, "x")
    target = await pick_target(
        [c], set(), api, {"category:7": 1000.0}, NOW, 1300.0, current=current
    )
    assert target.channel is current.channel


async def test_a_cooling_category_still_skips_other_campaigns():
    a, b = camp("A", 2), camp("B", 48)
    api = CountingAPI({"x": live("x")})
    skipped = {}
    target = await pick_target(
        [a, b],
        set(),
        api,
        {"category:7": 1000.0},
        NOW,
        1300.0,
        skipped=skipped,
        current=cur(b, "x"),
    )
    assert target.campaign is b
    assert skipped["A"] == "Kick refused the channel search"


async def test_a_cooling_category_with_the_watched_channel_offline():
    c = camp("A")
    api = CountingAPI({"x": ChannelInfo("x", 1, None, False, [])})
    skipped = {}
    target = await pick_target(
        [c], set(), api, {"category:7": 1000.0}, NOW, 1300.0, skipped=skipped, current=cur(c, "x")
    )
    assert target is None
    assert skipped["A"] == "Kick refused the channel search"
    assert "category:7" not in api.calls


class StackAPI(FakeAPI):
    """FakeAPI that records lookups; a KickError value is raised instead of returned."""

    def __init__(self, channels, category_streams=()):
        super().__init__(channels, category_streams)
        self.looked_up = []

    async def channel(self, slug):
        self.looked_up.append(slug)
        value = self.channels.get(slug) or ChannelInfo(slug, 1, 2, False, [7])
        if isinstance(value, KickError):
            raise value
        return value


async def stack_pick(campaigns, streams, channels=None, **kw):
    api = StackAPI(channels or {s: live(s) for s in streams}, streams)
    kw.setdefault("failed", {})
    failed = kw.pop("failed")
    target = await pick_target(campaigns, set(), api, failed, NOW, 1000.0, **kw)
    return (target.channel.slug if target else None), api


@pytest.mark.parametrize(
    ("others", "kw", "want"),
    [
        ([camp("b", channels=["b"])], {}, "b"),  # counts for both: beats the busier a
        (
            [camp("b", channels=["b", "c"]), camp("c", channels=["c"])],
            {},
            "c",
        ),  # two lists beat one
        ([camp("b", channels=["B"])], {}, "b"),  # the slug is matched without case
        ([camp("b", channels=["b"])], {"followed": {"a"}}, "a"),  # a follow beats stacking
        ([camp("b", channels=["b"])], {"overrides": {"a": "a"}}, "a"),  # a pick beats stacking
        ([camp("b", channels=["b"])], {"blocked": {"b"}}, "a"),
        ([camp("b", channels=["b"])], {"failed": {"b": 1000.0}}, "a"),  # cooling
        ([camp("b", channels=["b"], category=8)], {}, "a"),  # another game
        # another can-finish tier: b ends before its 600 minutes can be watched
        ([camp("b", 1, channels=["b"], rewards=[Reward("b-r", "R", "", 600)])], {}, "a"),
        ([camp("b")], {}, "a"),  # a category-wide campaign reorders nothing
    ],
)
async def test_pick_prefers_a_channel_that_counts_for_more_campaigns(others, kw, want):
    slug, _ = await stack_pick([camp("a", 2), *others], ["a", "b", "c"], **kw)
    assert slug == want


async def test_a_running_watch_is_not_moved_for_stacking():
    a = camp("a", 2)
    current = Target(a, a.rewards[0], live("a"))
    slug, _ = await stack_pick([a, camp("b", channels=["b"])], ["a", "b"], current=current)
    assert slug == "a"


async def test_a_current_followed_extra_keeps_its_lead_over_a_stack_channel():
    a = camp("a", 2)
    current = Target(a, a.rewards[0], live("x"))
    channels = {"x": live("x"), "y": live("y")}
    slug, _ = await stack_pick(
        [a, camp("b", channels=["y"])], [], channels, followed={"x", "y"}, current=current
    )
    assert slug == "x"


async def test_stack_channels_outside_the_category_list_are_looked_up_as_extras():
    others = [camp("b", channels=["b"])]
    slug, api = await stack_pick([camp("a", 2), *others], ["a"], {"a": live("a"), "b": live("b")})
    assert slug == "b"  # a small partner channel the top-24 category list leaves out


async def test_stack_extras_are_capped_and_stop_after_a_refusal():
    many = [camp("b", channels=[f"b{i}" for i in range(5)])]
    _, api = await stack_pick([camp("a", 2), *many], ["a"], {"a": live("a")})
    assert api.looked_up == ["b0", "b1", "b2", "a"]  # offline extras, at most three
    refused = {"a": live("a"), "b0": KickError(429)}
    slug, api = await stack_pick([camp("a", 2), *many], ["a"], refused)
    assert (slug, api.looked_up) == ("a", ["b0", "a"])


async def test_a_followed_channel_in_a_later_campaign_beats_a_stack_fallback():
    # b is the stack pick for a but not followed; the scan finds the followed f for c.
    campaigns = [camp("a", 5), camp("b", channels=["b"]), camp("c", channels=["f"], category=8)]
    channels = {"a": live("a"), "b": live("b"), "f": live("f", category=8)}
    skipped = {}
    slug, _ = await stack_pick(campaigns, ["a", "b"], channels, followed={"f"}, skipped=skipped)
    assert slug == "f" and skipped["a"] == "a channel you follow is live in another campaign"


async def test_a_follow_flagged_offline_but_already_looked_up_is_not_skipped_in_the_scan():
    # f is in category 7's result, so its lookup is done: it is live in category 8, for H3's scan
    campaigns = [camp("A", 5), camp("H3", 24, channels=["f"], category=8)]
    channels = {"a": live("a"), "f": live("f", category=8)}
    slug, api = await stack_pick(campaigns, ["f", "a"], channels, followed={"f"}, offline={"f"})
    assert slug == "f" and api.looked_up.count("f") == 1


async def test_the_owners_pick_flagged_offline_is_still_looked_up_in_the_scan():
    # p is the owner's pick for H3 and a follow Kick flags offline, but it is live; H3's own
    # list holds it, so the scan must not skip it as an offline list channel
    campaigns = [camp("A", 5), camp("H3", 24, channels=["p"], category=8)]
    channels = {"a": live("a"), "p": live("p", category=8)}
    slug, _ = await stack_pick(
        campaigns, ["a"], channels, followed={"p"}, offline={"p"}, overrides={"H3": "p"}
    )
    assert slug == "p"


@pytest.mark.parametrize(("pick_live", "want"), [(True, "o"), (False, "a")])
async def test_a_pick_in_a_later_campaign_is_found_without_follows(pick_live, want):
    off = ChannelInfo("o", 1, None, False, [])
    api = CountingAPI({"a": live("a"), "b": live("b"), "o": live("o") if pick_live else off})
    first, second, skipped = camp("first", 5, channels="a"), camp("second", channels="bo"), {}
    target = await pick_target(
        [first, second], set(), api, {}, NOW, 0, overrides={"second": "o"}, skipped=skipped
    )
    assert target.channel.slug == want and api.calls == ["a", "o"]
    reason = {"first": "your channel pick is live in another campaign"}
    assert skipped == (reason if pick_live else {})


@pytest.mark.parametrize(
    ("second", "kw"),
    [
        (camp("second", 48, channels="b"), {}),
        (camp("second", 48, category=8), {"blocked": {"o"}}),
        (camp("second", 48, category=8), {"failed": {"O": 0.0}}),
        (hopeless("second", category=8), {}),
    ],
    ids=["not on its list", "blocked", "cooling", "other tier"],
)
async def test_a_pick_that_cannot_be_taken_costs_no_request(second, kw):
    api = CountingAPI({"a": live("a"), "o": live("o", 8)}, ["o"])
    args = {"failed": {}, "overrides": {"second": "o"}, **kw}
    first = camp("first", 5, channels="a")
    target = await pick_target([first, second], set(), api, now=NOW, clock=1.0, **args)
    assert target.channel.slug == "a" and api.calls == ["a"]


async def test_a_pick_that_would_cost_a_deadline_is_not_taken():
    specs = [("A", 200, 245), ("B", 150, 185)]
    target = await scan_pick(specs, {"a", "b"}, overrides={"B": "b"})
    assert target.campaign.id == "A"


@pytest.mark.parametrize(
    "kw",
    [
        {"offline": {"f", "g"}},
        {"offline": {"f"}, "blocked": {"g"}},
        {"offline": {"g"}, "failed": {"F": 0.0}},
    ],
)
async def test_follows_that_cannot_be_watched_cost_no_category_search(kw):
    api = CountingAPI({"a": live("a")}, ["a"])
    first, second = camp("first", 5, channels="a"), camp("second", 48, category=8)
    args = {"failed": {}, "followed": {"F", "g"}, **kw}
    target = await pick_target([first, second], set(), api, now=NOW, clock=1.0, **args)
    assert target.channel.slug == "a" and api.calls == ["a"]


async def test_a_follow_this_pick_already_looked_up_costs_no_category_search():
    # first lists f, which streams in second's category: its lookup is all the scan needs.
    api = CountingAPI({"f": live("f", 8), "a": live("a")}, ["busy"])
    first, second = camp("first", 5, channels="fa"), camp("second", 48, category=8)
    seen, listings = {}, {}
    target = await pick_target(
        [first, second], set(), api, {}, NOW, 0, followed={"F"}, seen=seen, listings=listings
    )
    assert (target.campaign.id, target.channel.slug) == ("second", "f")
    assert api.calls == ["f", "a"]
    assert [(row.slug, row.live) for row in seen["second"]] == [("f", True)]
    assert listings == {}  # the one known channel is not the category's result


@pytest.mark.parametrize(
    ("kw", "searches"),
    [
        ({"followed": {"f", "g"}}, True),
        ({"followed": {"f"}, "overrides": {"second": "g"}}, True),
        ({"followed": {"f", "g"}, "offline": {"g"}}, False),
        ({"followed": {"f", "g"}, "blocked": {"g"}}, False),
        ({"followed": {"f", "g"}, "failed": {"G": 0.0}}, False),
        ({"followed": {"f"}, "overrides": {"second": "g"}, "failed": {"G": 0.0}}, False),
    ],
    ids=["follow", "pick", "offline follow", "blocked follow", "cooling follow", "cooling pick"],
)
async def test_the_scan_searches_only_for_a_channel_it_has_not_looked_up(kw, searches):
    # f is known (live in a third category), so only g can make the search worth a request.
    api = CountingAPI({"f": live("f", 9), "a": live("a"), "g": live("g", 8)}, ["g"])
    first, second = camp("first", 5, channels="fa"), camp("second", 48, category=8)
    args = {"failed": {}, **kw}
    target = await pick_target([first, second], set(), api, now=NOW, clock=1.0, **args)
    assert target.channel.slug == ("g" if searches else "a")
    assert api.calls == ["f", "a", *(["category:8", "g"] if searches else [])]


async def test_a_known_follow_is_found_past_the_cap_on_extras():
    # z is in category 7's results but streams in category 8. Without a search it would be the
    # last of eleven follows to try for second, one past the cap.
    names = [f"f{i:02}" for i in range(FOLLOWED_EXTRA)]
    off = {s: ChannelInfo(s, 1, None, False, []) for s in names}
    api = CountingAPI({**off, "z": live("z", 8), "a": live("a")}, ["z", "a"])
    first, second = camp("first", 5), camp("second", 48, category=8)
    target = await pick_target([first, second], set(), api, {}, NOW, 0, followed={*names, "z"})
    assert (target.campaign.id, target.channel.slug) == ("second", "z")
    assert "category:8" not in api.calls


async def test_a_given_ranking_is_used_as_it_is(monkeypatch):
    a, b = camp("a", 2, channels="x"), camp("b", 48, channels="y")
    api, skipped = CountingAPI({"x": live("x"), "y": live("y")}), {}
    ranking = ranked([a, b], set(), NOW, refused={"a"})
    monkeypatch.setattr(selection, "ranked", None)  # a second ranking would raise
    target = await pick_target([a, b], set(), api, {}, NOW, 0, ranking=ranking, skipped=skipped)
    assert target.campaign is b and skipped == {"a": "Kick refused its claim"}


async def test_picks_of_one_pass_share_their_lookups():
    off = ChannelInfo("a", 1, None, False, [])
    api = CountingAPI({"a": off, "b": live("b")}, ["a", "b"])
    infos, listings = {}, {}
    for calls in (["category:7", "a", "b"], []):
        target = await pick_target(
            [camp("c")], set(), api, {}, NOW, 0, infos=infos, listings=listings
        )
        assert target.channel is infos["b"] and api.calls == calls
        api.calls.clear()
    assert set(infos) == {"a", "b"} and [c.slug for c in listings[7]] == ["a", "b"]


async def test_a_pick_checks_each_campaign_once(monkeypatch):
    # Once for ranked, once for the pick: not once per pair of campaigns.
    calls = Counter()

    def count(name):
        real = getattr(selection, name)

        def counted(campaign, *args):
            calls[name, campaign.id] += 1
            return real(campaign, *args)

        monkeypatch.setattr(selection, name, counted)

    count("can_finish")
    count("wanted_tiers")
    campaigns = [camp(f"c{i}", 24 + i, channels=[f"s{i}"] * (i % 2)) for i in range(8)]
    await pick_target(campaigns, set(), RecordingAPI({}), {}, NOW, 0, followed={"f"})
    assert {calls["can_finish", c.id] for c in campaigns} == {2}
    assert {calls["wanted_tiers", c.id] for c in campaigns} == {1}


def test_candidate_order_takes_follows_already_in_lower_case():
    def order(followed, **kw):
        return candidate_order(camp("c"), ["A", "b"], None, followed, set(), lambda s: False, **kw)

    assert order({"B", "X"}) == ["b", "x", "A"]
    assert order(frozenset(), fav={"b", "x"}) == ["b", "x", "A"]


@pytest.mark.parametrize("earlier", [[], [camp("dark", 5, category=8)]])
async def test_a_429_on_the_last_campaigns_list_does_not_cool_the_list(earlier):
    # the list cooldown exists to reach later campaigns; with none, x3 is next pass's pick
    c = camp("A", channels=["x1", "x2", "x3"])
    channels = {"x1": ChannelInfo("x1", 1, 2, False, [7]), "x2": KickError(429), "x3": live("x3")}
    api, failed = StackAPI(channels), {}
    with pytest.raises(KickError):
        await pick_target([*earlier, c], set(), api, failed, NOW, 0)
    target = await pick_target([*earlier, c], set(), api, failed, NOW, 300)
    assert target is not None and target.channel.slug == "x3"


async def test_a_running_stack_extra_keeps_its_slot_past_the_cap():
    # a watches b, an extra for b's campaign; three new listed campaigns sort before b by name.
    a = camp("a", 2)
    others = [camp(c, channels=[c]) for c in ("aa", "ab", "ac")] + [camp("b", channels=["b"])]
    current = Target(a, a.rewards[0], live("b"))
    slug, api = await stack_pick(
        [a, *others], ["a"], {"a": live("a"), "b": live("b")}, current=current
    )
    assert (slug, api.looked_up[0]) == ("b", "b")


# Deadline order. A spec is (id, need or tuple of tier gaps, deadline in minutes from NOW with
# the grace included, None for no end); spec order is the priority order (one game each).
D60 = 60 * 24 * 60  # "60 d"


def spec_campaign(i, spec):
    cid, gaps, deadline = spec
    gaps = (gaps,) if isinstance(gaps, int) else gaps
    rewards = [Reward(f"{cid}-{g}", f"{cid}{g}", "", g) for g in gaps]
    ends = None if deadline is None else NOW + timedelta(minutes=deadline) - FINISH_GRACE
    return Campaign(cid, cid, "active", None, ends, i + 1, f"G{i + 1}", "", rewards, [cid.lower()])


def rank_specs(*specs, current=None):
    campaigns = [spec_campaign(i, s) for i, s in enumerate(specs)]
    order = [c.category_id for c in campaigns]
    return ranked(campaigns, set(), NOW, game_order=order, current=current)


def check(r, order, urgent=(), at_risk=()):
    assert [c.id for c in r.order] == order
    assert r.urgent == set(urgent)
    assert set(r.at_risk) == set(at_risk)
    assert r.order[0].id in r.follow_ok  # the head is never held back


@pytest.mark.parametrize(
    ("a_need", "order", "urgent"), [(73, ["A", "B"], ()), (300, ["B", "A"], ("B",))]
)
def test_deadline_jumps_only_when_needed(a_need, order, urgent):
    check(rank_specs(("A", a_need, D60), ("B", 180, 365)), order, urgent)


def test_deadline_never_sacrifices_higher():
    r = rank_specs(("A", 200, 245), ("B", 150, 185))
    check(r, ["A", "B"], at_risk=("B",))
    assert r.at_risk["B"].blocker == "A" and r.at_risk["B"].reach is None


@pytest.mark.parametrize(
    ("specs", "order", "urgent", "at_risk"),
    [
        (
            [("A", 50, 450), ("B", 180, 211), ("C", 10, 70)],
            ["B", "A", "C"],
            ("B",),
            ("C",),
        ),  # C would leave B 21 min
        (
            [("A", 150, None), ("B", 500, 650), ("C", 10, 70), ("D", 100, 500)],
            ["C", "D", "B", "A"],
            ("B", "C", "D"),
            (),
        ),
    ],
)
def test_deadline_never_breaks_S(specs, order, urgent, at_risk):  # noqa: N802
    check(rank_specs(*specs), order, urgent, at_risk)


@pytest.mark.parametrize(
    ("a_need", "current", "order"),
    [(n, "B", ["B", "A"]) for n in range(151, 156)]
    + [(150, "B", ["A", "B"]), (151, None, ["A", "B"])],
)
def test_urgent_hysteresis(a_need, current, order):
    r = rank_specs(("A", a_need, D60), ("B", 180, 365), current=current)
    assert [c.id for c in r.order] == order


def test_admit_hysteresis():
    def specs(d):
        return [
            ("A", (261, 290, 550), 750),
            ("B", 134, None),
            ("C", (344, 524), 792),
            ("D", (50 + d, 59 + d, 170 + d), 466),
        ]

    check(rank_specs(*specs(0)), ["D", "A", "B", "C"], ("D",), ("C",))
    # a stale read one minute larger drops D to its 60 tier, unless D is the running target
    r = rank_specs(*specs(1))
    assert r.at_risk["D"].reach == "D60"
    assert "D" not in rank_specs(*specs(1), current="D").at_risk


@pytest.mark.parametrize(
    ("specs", "blocker"),
    [
        ([("A", 100, 135), ("B", 30, 120)], "A"),
        ([("A", 200, 230), ("R", 30, 100)], "A"),
    ],
)
def test_lower_never_takes_higher_margin(specs, blocker):
    r = rank_specs(*specs)
    check(r, [specs[0][0], specs[1][0]], at_risk=(specs[1][0],))
    assert r.at_risk[specs[1][0]].blocker == blocker


@pytest.mark.parametrize(
    ("specs", "order", "urgent", "at_risk"),
    [
        ([("A", 600, 1205), ("C", 120, 725), ("B", 180, 245)], ["B", "C", "A"], ("B", "C"), ()),
        ([("A", 600, 1205), ("C", 500, 605), ("B", 180, 245)], ["C", "A", "B"], ("C",), ("B",)),
        ([("A", 30, 1000), ("M", 100, 140), ("B", 50, 60)], ["M", "A", "B"], ("M",), ("B",)),
    ],
)
def test_deadline_three_way(specs, order, urgent, at_risk):
    check(rank_specs(*specs), order, urgent, at_risk)


@pytest.mark.parametrize(
    ("a_need", "order", "urgent"), [(174, ["B", "A"], ("B",)), (150, ["A", "B"], ())]
)
def test_deadline_margin(a_need, order, urgent):
    check(rank_specs(("A", a_need, D60), ("B", 180, 365)), order, urgent)


@pytest.mark.parametrize("b_deadline", [None, 80000])
def test_slack_campaign_never_jumps(b_deadline):
    check(
        rank_specs(("A", 300, D60), ("B", 50, b_deadline), ("C", 180, 365)),
        ["C", "A", "B"],
        ("C",),
    )


def test_at_risk_keeps_lower_tiers():
    tiers = (30, 60, 120, 150)
    r = rank_specs(("A", 200, 260), ("R", tiers, 185), ("Z", 2000, None))
    check(r, ["R", "A", "Z"], ("R",), ("R",))
    assert (r.at_risk["R"].reach, r.at_risk["R"].blocker) == ("R30", "A")
    r = rank_specs(("A", 200, 245), ("R", tiers, 185), ("Z", 2000, None))
    check(r, ["A", "R", "Z"], (), ("R",))
    assert r.at_risk["R"].reach is None
    r = rank_specs(("A", 200, 205), ("R", 30, 100), ("Z", 2000, None))
    check(r, ["A", "R", "Z"], (), ("R",))
    assert r.at_risk["R"].reach is None


def test_the_blocker_is_the_highest_campaign_in_the_way():
    # Without A or without B, C fits; B has the earlier deadline, A the higher priority.
    r = rank_specs(("A", 60, 250), ("B", 60, 200), ("C", 220, 300))
    assert r.at_risk["C"].blocker == "A"


def test_equal_deadlines_keep_the_priority_order():
    check(
        rank_specs(("X", 300, D60), ("A", 180, 400), ("B", 180, 400)), ["A", "B", "X"], ("A", "B")
    )


def test_higher_keeps_margin():
    check(rank_specs(("A", 100, 135), ("B", 30, 150)), ["A", "B"])


@pytest.mark.parametrize(
    ("specs", "ok"),
    [
        ([("A", 200, 245), ("B", 150, 185)], {"A"}),
        ([("A", 73, D60), ("B", 180, 365)], {"A", "B"}),
        ([("A", 100, 135), ("B", 30, 150)], {"A"}),
    ],
)
def test_follow_ok(specs, ok):
    assert rank_specs(*specs).follow_ok == ok


@pytest.mark.parametrize(
    ("specs", "order", "urgent"),
    [
        (
            [("A", (46, 85, 140), 692), ("B", 171, 330), ("C", (156, 595), 370)],
            ["B", "C", "A"],
            ("B", "C"),
        ),
        (
            [("A", (19, 40, 48), 996), ("B", (444, 483), 804), ("C", 253, 724)],
            ["C", "B", "A"],
            ("B", "C"),
        ),
        (
            [
                ("A", 41, 533),
                ("B", (19, 53, 203), None),
                ("C", (28, 161, 244), 441),
                ("D", 150, 392),
            ],
            ["D", "C", "A", "B"],
            ("C", "D"),
        ),
    ],
)
def test_order_keeps_edf_margins(specs, order, urgent):
    check(rank_specs(*specs), order, urgent)


async def scan_pick(specs, live_slugs, followed=(), **kw):
    campaigns = [spec_campaign(i, s) for i, s in enumerate(specs)]
    channels = {
        c.id.lower(): live(c.id.lower(), c.category_id)
        if c.id.lower() in live_slugs
        else ChannelInfo(c.id.lower(), 1, None, False, [])
        for c in campaigns
    }
    return await pick_target(
        campaigns,
        set(),
        FakeAPI(channels),
        {},
        NOW,
        0.0,
        followed=set(followed),
        game_order=[c.category_id for c in campaigns],
        **kw,
    )


@pytest.mark.parametrize(
    ("specs", "winner"),
    [
        ([("A", 100, 135), ("B", 30, 150)], "A"),
        ([("A", 200, 245), ("B", 15, None)], "B"),  # A keeps exactly 30 min
        ([("A", 200, 245), ("B", 16, None)], "A"),
    ],
)
async def test_followed_scan_keeps_margin(specs, winner):
    target = await scan_pick(specs, {"a", "b"}, followed={"b"})
    assert target.campaign.id == winner


async def test_followed_scan_respects_deadlines():
    target = await scan_pick([("A", 200, 245), ("B", 150, 185)], {"a", "b"}, followed={"b"})
    assert target.campaign.id == "A"


async def test_at_risk_job_is_next_when_blocker_has_no_channel():
    specs = [("A", 200, 205), ("R", 30, 100), ("Z", 2000, None)]
    assert (await scan_pick(specs, {"r", "z"})).campaign.id == "R"


async def test_urgent_beats_followed_scan():
    specs = [("A", 300, D60), ("B", 180, 365), ("C", 50, None)]
    target = await scan_pick(specs, {"a", "b", "c"}, followed={"c"})
    assert target.campaign.id == "B"


async def test_wrong_category_skip_reason():
    c = replace(camp("s", category=261, channels=["x"]), category_name="Special Events")
    skipped = {}
    api = FakeAPI({"x": live("x", 15)})
    assert await pick_target([c], set(), api, {}, NOW, 0.0, skipped=skipped) is None
    assert skipped == {"s": "its channels are live, but not in Special Events"}


def test_need_counts_reachable_rewards_only():
    rewards = [Reward("1", "R1", "", 60), Reward("2", "R2", "", 240), Reward("3", "R3", "", 2000)]
    assert reachable_need(camp("a", 5, rewards=rewards), NOW) == 240
    assert reachable_need(camp("a", 0.5, rewards=rewards), NOW) == 60


def test_no_end_is_deferrable():
    check(rank_specs(("A", 500, None), ("B", 180, 365)), ["B", "A"], ("B",))


def test_deadline_order_keeps_every_deadline_and_margin():
    rng = random.Random(7)
    for _ in range(2000):
        specs = []
        for i in range(rng.randint(2, 5)):
            need = rng.randint(1, 300)
            specs.append((f"C{i}", need, rng.choice([None, need + rng.randint(0, 400)])))
        specs = [(c, n, None if d is None else max(d, 6)) for c, n, d in specs]
        r = rank_specs(*specs)
        by_id = {s[0]: s for s in specs}
        member = [s for s in specs if s[0] not in r.at_risk]
        # plain EDF of the members from now
        t, edf = 0, {}
        for cid, need, _ in sorted(member, key=lambda s: s[2] if s[2] is not None else 1e9):
            t += need
            edf[cid] = t
        t = 0
        for c in r.order:
            cid, need, deadline = by_id[c.id]
            t += need
            if cid in r.at_risk:
                continue
            assert deadline is None or t <= deadline, specs
            if deadline is not None and edf[cid] <= deadline - MARGIN:
                assert t <= deadline - MARGIN, specs


def sponsor(cid, state_key="O1", **kw):
    return replace(
        camp(cid),
        link_url="https://x.example",
        organization="Acme",
        organization_id=state_key,
        **kw,
    )


def test_link_key_is_the_organization_or_the_campaign():
    assert link_key(sponsor("a")) == "O1"
    assert link_key(camp("a")) == "campaign:a"


def test_connect_url_without_link_url_not_mined():
    a = replace(camp("a"), connect_url="https://x.example")
    result = ranked([a, camp("b")], set(), NOW, links={})
    assert [c.id for c in result.order] == ["b"]
    assert result.skipped == {"a": "needs an account link"}


def test_refused_campaign_not_mined():
    result = ranked([camp("a"), camp("b")], set(), NOW, refused=frozenset({"a"}))
    assert [c.id for c in result.order] == ["b"]
    assert result.skipped == {"a": "Kick refused its claim"}


@pytest.mark.parametrize("state", ["unlinked", "owner_unlinked"])
def test_unlinked_sponsor_skipped(state):
    a = sponsor("a")
    result = ranked([a, sponsor("b", "O2"), camp("c")], set(), NOW, links={"O1": state})
    assert [c.id for c in result.order] == ["b", "c"]
    assert result.skipped == {"a": "link your Acme account first"}


def test_owner_unlinked_sponsor_skipped():
    result = ranked([sponsor("a")], set(), NOW, links={"O1": "owner_unlinked"})
    assert result.order == []
    assert result.skipped == {"a": "link your Acme account first"}


def test_linked_sponsor_mined():
    for links in ({"O1": "linked"}, {}, {"O2": "unlinked"}):
        assert [c.id for c in ranked([sponsor("a")], set(), NOW, links=links).order] == ["a"]
    # a state for a campaign without a link page changes nothing
    plain = replace(camp("a"), organization_id="O1")
    assert [c.id for c in ranked([plain], set(), NOW, links={"O1": "unlinked"}).order] == ["a"]


def test_links_none_mines_everything():
    a = replace(camp("a"), connect_url="https://x.example")
    result = ranked([a, sponsor("b"), camp("c")], set(), NOW, refused=frozenset({"c"}))
    assert [c.id for c in result.order] == ["a", "b"]
    assert result.skipped == {"c": "Kick refused its claim"}
    assert [c.id for c in eligible([sponsor("b")], set(), NOW, links=None)] == ["b"]


def test_skip_reason_precedence():
    ignore = frozenset({"r"})
    only = [Reward("x-r", "R", "", 60)]
    # the priority list outranks a refusal
    a = camp("a", category=9)
    got = ranked([a], set(), NOW, game_order=[7], unlisted="skip", refused=frozenset({"a"}))
    assert got.skipped == {"a": "not in your priority list"}
    # a refusal outranks the link reasons
    b = replace(sponsor("b"), connect_url="https://x.example")
    got = ranked([b], set(), NOW, links={"O1": "unlinked"}, refused=frozenset({"b"}))
    assert got.skipped == {"b": "Kick refused its claim"}
    # the link refusal outranks an unlinked state, which outranks ignored rewards
    got = ranked([b], set(), NOW, links={"O1": "unlinked"})
    assert got.skipped == {"b": "needs an account link"}
    c = replace(sponsor("c"), rewards=[Reward("c-r", "R", "", 60)])
    got = ranked([c], set(), NOW, ignored=ignore, links={"O1": "unlinked"})
    assert got.skipped == {"c": "all remaining rewards are ignored"}
    c = replace(c, connect_url="https://x.example")
    got = ranked([c], set(), NOW, ignored=ignore, links={"O1": "unlinked"})
    assert got.skipped == {"c": "all remaining rewards are ignored"}
    # nothing else: ignored rewards
    d = replace(camp("d"), rewards=only)
    got = ranked([d], set(), NOW, ignored=ignore)
    assert got.skipped == {"d": "all remaining rewards are ignored"}
    # a disabled campaign shows no reason
    got = ranked([b], {"b"}, NOW, links={}, refused=frozenset({"b"}))
    assert got.order == [] and got.skipped == {}


def test_ranked_skips_a_campaign_whose_channels_are_all_blocked():
    blocked = frozenset({"x", "y"})
    full = camp("full", channels=["X", "y"])  # slugs match in any case
    partly = camp("partly", channels=["x", "z"])
    category = camp("category")  # no channel list: nothing to block here
    got = ranked([full, partly, category], set(), NOW, blocked=blocked)
    assert got.skipped == {"full": "all its channels are blocked"}
    assert [c.id for c in got.order] == ["partly", "category"]
    # the owner's own choices come first: the priority list, then the block list
    got = ranked([full], set(), NOW, game_order=[9], unlisted="skip", blocked=blocked)
    assert got.skipped == {"full": "not in your priority list"}
    linked = replace(full, connect_url="https://x.example")
    for c, kw in (
        (full, {"refused": frozenset({"full"})}),
        (linked, {"links": {}}),
        (full, {"ignored": frozenset({"r"})}),
    ):
        got = ranked([c], set(), NOW, blocked=blocked, **kw)
        assert got.skipped == {"full": "all its channels are blocked"}


@pytest.mark.parametrize(
    "kw", [{"blocked": frozenset({"a"})}, {"held": {"A": NOW + timedelta(minutes=10)}}]
)
def test_a_skipped_campaign_no_longer_blocks_another(kw):
    specs = [spec_campaign(0, ("A", 200, 245)), spec_campaign(1, ("B", 150, 185))]
    order = [c.category_id for c in specs]
    assert ranked(specs, set(), NOW, game_order=order).at_risk["B"].blocker == "A"
    got = ranked(specs, set(), NOW, game_order=order, **kw)
    assert got.at_risk == {} and [c.id for c in got.order] == ["B"]


def test_a_held_campaign_is_left_out_until_its_hold_ends():
    a, b, until = camp("a", 2), camp("b", 48), NOW + timedelta(minutes=10)
    held = {"a": until, "not listed any more": until}
    got = ranked([a, b], set(), NOW, held=held)
    assert [c.id for c in got.order] == ["b"]
    assert got.skipped == {"a": "no progress credited; retrying later"}
    got = ranked([a, b], set(), until, held=held)
    assert [c.id for c in got.order] == ["a", "b"] and got.skipped == {}


def test_a_hold_is_the_last_reason_to_skip_a_campaign():
    held = {"full": NOW + timedelta(minutes=10)}
    full = camp("full", channels=["x"])
    linked = replace(full, connect_url="https://x.example")
    for c, kw, reason in (
        (full, {"game_order": [9], "unlisted": "skip"}, "not in your priority list"),
        (full, {"blocked": frozenset({"x"})}, "all its channels are blocked"),
        (full, {"refused": frozenset({"full"})}, "Kick refused its claim"),
        (full, {"ignored": frozenset({"r"})}, "all remaining rewards are ignored"),
        (linked, {"links": {}}, "needs an account link"),
    ):
        assert ranked([c], set(), NOW, held=held, **kw).skipped == {"full": reason}


async def test_the_pick_leaves_a_watched_campaign_that_is_held():
    a, b = camp("a", 2, channels="x"), camp("b", 48, channels="y")
    api, skipped = CountingAPI({"x": live("x"), "y": live("y")}), {}
    held = {"a": NOW + timedelta(minutes=10)}
    target = await pick_target(
        [a, b], set(), api, {}, NOW, 0, skipped=skipped, current=cur(a, "x"), held=held
    )
    assert target.campaign is b and api.calls == ["y"]
    assert skipped == {"a": "no progress credited; retrying later"}


async def test_pick_target_reports_the_link_reason():
    skipped = {}
    api = FakeAPI({"s": live("s")}, ["s"])
    target = await pick_target(
        [sponsor("a")], set(), api, {}, NOW, 0.0, skipped=skipped, links={"O1": "unlinked"}
    )
    assert target is None
    assert skipped == {"a": "link your Acme account first"}


def test_ending_soonest_order():
    a = camp("a", 100, category=1)  # first game, ends last
    b = camp("b", 50, category=2)
    c = camp("c", 50, category=1)  # ties with b on the end: the game rank decides
    d = replace(camp("d", 1, category=1), ends_at=None)  # no end date: last
    rank = [1, 2]
    got = ranked([a, b, c, d], set(), NOW, game_order=rank, order="ending_soonest").order
    assert [x.id for x in got] == ["c", "b", "a", "d"]
    assert [x.id for x in ranked([a, b, c, d], set(), NOW, game_order=rank).order] == [
        "c",
        "a",
        "d",
        "b",
    ]
    starred = ranked(
        [b, c], set(), NOW, preferred={"b"}, game_order=[2, 1], order="ending_soonest"
    ).order
    assert [x.id for x in starred] == ["b", "c"]


class LookupFailsAPI(FakeAPI):
    async def channel(self, slug):
        if slug not in self.channels:
            raise KickError(404)
        return self.channels[slug]


async def test_wrong_category_reason_survives_one_failed_lookup():
    c = replace(camp("s", category=261, channels=["s", "t"]), category_name="Special Events")
    skipped = {}
    api = LookupFailsAPI({"s": live("s", 15)})  # "t" answers 404
    assert await pick_target([c], set(), api, {}, NOW, 0.0, skipped=skipped) is None
    assert skipped == {"s": "its channels are live, but not in Special Events"}


async def test_every_failed_lookup_keeps_its_reason():
    c = camp("s", channels=["s", "t"])
    skipped = {}
    assert await pick_target([c], set(), LookupFailsAPI({}), {}, NOW, 0.0, skipped=skipped) is None
    assert skipped == {"s": "channel lookup failed"}


def rate_limited_list(status):
    """big lists x1 (offline), x2 and x3 (both answer `status`); small mines category 8."""
    off = ChannelInfo("x1", 1, 2, False, [7])
    api = CountingAPI(
        {"x1": off, "x2": KickError(status), "x3": KickError(status), "s": live("s", 8)}, ["s"]
    )
    big = camp("big", 5, channels=["x1", "x2", "x3"])
    return api, big, camp("small", 48, category=8)


async def test_a_rate_limited_channel_list_is_skipped_so_the_next_campaign_is_reached():
    api, big, small = rate_limited_list(429)
    failed, skipped = {}, {}
    with pytest.raises(KickError):
        await pick_target([big, small], set(), api, failed, NOW, 0.0, skipped=skipped)
    api.calls.clear()
    target = await pick_target([big, small], set(), api, failed, NOW, 300.0, skipped=skipped)
    assert target.channel.slug == "s" and "x3" not in api.calls
    assert skipped == {"big": "Kick refused the channel search"}


async def test_a_forbidden_channel_in_a_list_does_not_cool_down_the_whole_list():
    api, big, small = rate_limited_list(403)
    api.channels["x3"] = live("x3")
    failed = {}
    with pytest.raises(KickError):
        await pick_target([big, small], set(), api, failed, NOW, 0.0)
    target = await pick_target([big, small], set(), api, failed, NOW, 300.0)
    assert target.channel.slug == "x3"


async def test_a_cooled_channel_list_keeps_the_running_watch():
    api, big, small = rate_limited_list(429)
    api.channels["x1"] = live("x1")
    target = await pick_target(
        [big, small], set(), api, {"list:big": 0.0}, NOW, 300.0, current=cur(big, "x1")
    )
    assert target.channel.slug == "x1"


SKIP_ROWS = [
    ("", ""),
    ("not in your priority list", "game_not_listed"),
    ("all its channels are blocked", "channels_blocked"),
    ("all remaining rewards are ignored", "rewards_ignored"),
    ("needs an account link", "link"),
    ("link your Acme account first", "link"),
    ("link your sponsor account first", "link"),
    ("Kick refused its claim", "refused"),
    ("no progress credited; retrying later", "uncredited"),
    ("no live channel", "no_live_channel"),
    ("live channels on cooldown", "cooldown"),
    ("all live channels are blocked", "live_blocked"),
    ("its channels are live, but not in Rust", "other_category"),
    ("channel lookup failed", "lookup_failed"),
    ("Kick refused the channel search", "search_refused"),
    ("your channel pick is live in another campaign", "pick_elsewhere"),
    ("a channel you follow is live in another campaign", "follow_elsewhere"),
]


@pytest.mark.parametrize(("reason", "code"), SKIP_ROWS)
def test_skip_code(reason, code):
    assert skip_code(reason) == code


def test_every_reason_of_ranked_has_a_code():
    ignore = frozenset({"r"})
    link = replace(sponsor("l"), connect_url="https://x.example")
    cases = [
        (camp("a", category=9), {"game_order": [7], "unlisted": "skip"}),
        (camp("b", channels=["x"]), {"blocked": frozenset({"x"})}),
        (camp("c"), {"refused": frozenset({"c"})}),
        (link, {"links": {}}),
        (replace(sponsor("d"), rewards=[Reward("d-r", "R", "", 60)]), {"ignored": ignore}),
        (camp("e"), {"held": {"e": NOW + timedelta(minutes=10)}}),
    ]
    codes = set()
    for c, kw in cases:
        got = ranked([c], set(), NOW, **kw).skipped
        assert got and skip_code(got[c.id]) != ""
        codes.add(skip_code(got[c.id]))
    assert len(codes) == 6


def done_reward(name="Gold Case", **kw):
    return Reward("d-" + name, name, "", 60, progress=1.0, **kw)


def needs_of(c, reason="", *, disabled=(), refused=(), ignored=frozenset(), now=NOW):
    return needs(c, now, reason, disabled=set(disabled), refused=set(refused), ignored=ignored)


def waiting(**kw):
    """A campaign with a finished reward that waits for an account link."""
    return replace(camp("a", rewards=[done_reward()], **kw), connect_url="https://x.example")


def test_needs_link_ends_when_the_waiting_reward_is_ignored():
    ignored = frozenset({"gold case"})  # connect_url itself stays until the next refresh
    assert needs_of(waiting(), "all remaining rewards are ignored", ignored=ignored) == ""
    assert needs_of(waiting(status="expired", ends_in_h=-24), ignored=ignored) == ""
    # another reward is still blocked by the link
    assert needs_of(waiting(), "needs an account link", ignored=ignored) == "link"


def test_needs_switched_off_is_empty_even_when_ended_with_a_link():
    c = waiting(status="expired", ends_in_h=-24)
    assert needs_of(c) == "link"
    assert needs_of(c, disabled={"a"}) == ""
    assert (
        needs_of(replace(c, status="active", ends_at=NOW + timedelta(hours=1)), disabled={"a"})
        == ""
    )


def test_needs_open_with_connect_url_is_link_also_when_the_game_is_not_listed():
    c = waiting()
    assert needs_of(c) == "link"
    assert needs_of(c, "not in your priority list") == "link"


def test_needs_ended_with_connect_url_waits_seven_days():
    assert timedelta(days=7) == LINK_WAIT
    c = waiting(status="expired", ends_in_h=-6 * 24)
    assert needs_of(c) == "link"
    assert needs_of(replace(c, ends_at=NOW - timedelta(days=8))) == ""
    assert needs_of(replace(c, ends_at=None)) == ""  # no end date: no exception, no needs


def test_needs_link_reason_but_not_when_only_ignored_rewards_are_left():
    c = sponsor("a")
    assert needs_of(c, "link your Acme account first") == "link"
    assert needs_of(c, "needs an account link") == "link"
    assert needs_of(c, "all remaining rewards are ignored") == ""
    assert needs_of(c, "no live channel") == ""


def test_needs_refused_while_a_finished_reward_is_wanted():
    c = replace(camp("a", rewards=[done_reward()]))
    assert needs_of(c, "Kick refused its claim", refused={"a"}) == "refused"
    assert needs_of(c, refused={"a"}) == "refused"  # read from refused, not from the reason
    assert needs_of(c, refused={"a"}, ignored=frozenset({"gold case"})) == ""
    assert needs_of(c) == ""
    ended = replace(c, status="expired", ends_at=NOW - timedelta(hours=1))
    assert needs_of(ended, refused={"a"}) == ""
    linked = replace(c, connect_url="https://x.example")
    assert needs_of(linked, refused={"a"}) == "link"


def test_needs_not_started_is_empty():
    c = replace(
        camp("a", rewards=[done_reward()]),
        starts_at=NOW + timedelta(days=1),
        connect_url="https://x.example",
    )
    assert needs_of(c, refused={"a"}) == ""


def test_a_small_reward_listed_after_a_big_one_is_the_next_reward():
    # Kick's order in fixtures/campaigns.json: this campaign lists 120 minutes before 60.
    listed = parse_campaigns(
        json.loads((Path(__file__).parent / "fixtures" / "campaigns.json").read_text())
    )
    pack = next(c for c in listed if c.name == "Kick + Rust Wallpaper Pack")
    now = pack.ends_at - timedelta(minutes=90)  # the 60 still fit, the 120 do not
    pack = replace(pack, status="active")
    assert next_reward(pack).required_units == 60
    assert can_finish(pack, now, frozenset())
    # it ends first and can finish, so it goes before a campaign with weeks left
    long = replace(
        camp("long", rewards=[Reward("w", "W", "", 1500)]), ends_at=now + timedelta(days=30)
    )
    assert [c.name for c in eligible([long, pack], set(), now)] == [pack.name, "long"]
