"""One message for a campaign the miner wants but cannot earn, driven by the miner's own loop on a
clock that only its waits move: days pass in a moment, and a made-up Kick credits the watch."""

import asyncio
from datetime import timedelta

import pytest

from src.kick.api import ClaimResult
from src.kick.http import KickError
from src.kick.models import ChannelInfo, LiveChannel, Reward
from src.selection import link_key
from tests.test_discord_risk import URL
from tests.test_miner import BARE_400, NOW, FakeAPI, FakeWatch, build, camp, frozen_clock, sponsor


HOUR = 3600
STUCK = "earned nothing for over"


class Over(Exception):
    """The simulated time is up."""


def on(slug, *categories):
    return ChannelInfo(slug, 1, 2, True, list(categories or (7,)))


def off(slug):
    return ChannelInfo(slug, 1, None, False, [])


def long(cid, minutes=600, ends_in_h=200, **kw):
    kw.setdefault("rewards", [Reward(f"{cid}-r", f"{cid}-R", "", minutes)])
    return camp(cid, ends_in_h, **kw)


def simulated(tmp_path, *campaigns, channels=None, credit=lambda cid, slug: True, step=1):
    """`credit`: whether Kick counts a watch of `slug` for a campaign. Its minutes show up in
    steps of `step`."""
    miner = build(tmp_path, FakeAPI(list(campaigns), channels))
    frozen_clock(miner)
    miner.now = lambda: NOW + timedelta(seconds=miner.clock[0])
    miner.refresh_every, miner.poll_every = 300, 120
    miner.settings.discord_url = URL
    miner.settings.idle_watch = miner.settings.session_check = False
    miner.api.followed_slugs = set()
    miner.credit, miner.earned, miner.said = credit, {}, []
    notify = miner.discord.notify

    def heard(event, text, key="", **kw):
        queued = notify(event, text, key, **kw)
        if queued:
            miner.said.append((miner.clock[0] / HOUR, event, text))
        return queued

    miner.discord.notify = heard

    def watched(seconds):
        if miner.target is None or miner._watch_task is None or miner._watch_task.done():
            return
        slug = miner.target.channel.slug
        for c in miner.api.source:
            if (not c.channels or slug in c.channels) and miner.credit(c.id, slug):
                total = miner.earned[c.id] = miner.earned.get(c.id, 0) + seconds / 60
                for r in c.rewards:
                    done = total // step * step / r.required_units
                    miner.api.progress_minutes[r.id] = min(1.0, done)

    async def sleep(seconds):
        await asyncio.sleep(0)  # a new watch task starts, or ends
        wait = min(seconds if seconds is not None else 300, 3600)
        watched(wait)
        miner.clock[0] += wait
        miner.each(miner.clock[0] / HOUR)
        if miner.clock[0] >= miner.until:
            raise Over
        return False

    miner._sleep, miner.each = sleep, lambda hour: None
    return miner


async def live(miner, until_hour, each=lambda hour: None):
    """The real loop up to that hour; `each` runs after every wait."""
    miner.until, miner.each = until_hour * HOUR, each
    try:
        with pytest.raises(Over):
            await miner._loop()
    finally:
        await miner._stop_watch()


def stuck(miner):
    return [(hour, text) for hour, _, text in miner.said if STUCK in text]


def nobody(cid, slug):
    return False


# --- the causes ---


async def test_kick_credits_nothing(tmp_path):
    miner = simulated(tmp_path, long("c_1"), credit=nobody)
    await live(miner, 150)
    [(hour, text)] = stuck(miner)
    assert 24 <= hour < 25
    assert text == (
        "c\\_1 is at risk: it earned nothing for over 24 hours. The miner watches for it, but Kick "
        "counts no minutes. Watch a channel for it yourself on kick.com: when Kick counts those "
        "minutes, the miner needs a repair."
    )
    [embed] = [
        e
        for body, *_ in miner.discord.queue._queue
        for e in body["embeds"]
        if STUCK in e["description"]
    ]
    assert embed["title"] == "Campaign at risk"
    names = [f["name"] for f in embed["fields"]]
    assert names == ["Campaign", "Game", "Ends", "Watching left", "Still reaches"]


class Dead(FakeWatch):
    async def run(self):
        return


def watches_die(miner):
    miner.viewer_factory = lambda api, channel, **kw: Dead([], channel, **kw)
    miner.browser_factory = lambda channel: Dead([], channel)


@pytest.mark.parametrize("own_list", [True, False])
async def test_every_watch_dies_at_once(tmp_path, own_list):
    slugs = [f"s{i}" for i in range(5)]
    campaign = long("c1", channels=slugs if own_list else ())
    miner = simulated(tmp_path, campaign, channels={s: on(s) for s in slugs}, credit=nobody)
    miner.api.category_live[7] = [LiveChannel(s, 1, "", True) for s in slugs]
    watches_die(miner)
    await live(miner, 60)
    [(hour, text)] = stuck(miner)
    assert 24 <= hour < 25 and "counts no minutes" in text


async def test_one_live_channel_beside_an_offline_one_is_still_credit(tmp_path):
    """While the only live one rests after a stall the pick says "no live channel"."""
    miner = simulated(
        tmp_path,
        long("c1", channels=("a", "b")),
        channels={"a": on("a"), "b": off("b")},
        credit=nobody,
    )
    await live(miner, 60)
    [(hour, _)] = stuck(miner)
    assert 24 <= hour < 25


@pytest.mark.parametrize("status", [404, 429, 500])
async def test_the_channel_search_fails(tmp_path, status):
    miner = simulated(tmp_path, long("c1", channels=()))
    miner.api.category_errors[7] = KickError(status)
    await live(miner, 60)
    [(hour, text)] = stuck(miner)
    assert 24 <= hour < 25
    assert text == (
        "c1 is at risk: it earned nothing for over 24 hours. The miner's search for its channels "
        "fails at Kick. Watch a channel for it yourself on kick.com; if this lasts, the miner "
        "needs a repair."
    )


async def test_every_lookup_of_its_own_channels_fails(tmp_path):
    miner = simulated(tmp_path, long("c1", channels=("a", "b")))
    miner.api.channel_error = True
    await live(miner, 60)
    [(hour, text)] = stuck(miner)
    assert 24 <= hour < 25 and "search for its channels" in text


def new_of_unlinked_sponsor(tmp_path, **kw):
    """Kick asks a link for the finished reward of `old`; `new` has the same sponsor."""
    old = sponsor("old", ends_in_h=200, rewards=[Reward("old-r", "Hat", "", 60)])
    new = sponsor("new", ends_in_h=200, rewards=[Reward("new-r", "Cape", "", 600)])
    miner = simulated(tmp_path, old, new, **kw)
    miner.api.progress_minutes = {"old-r": 1.0}
    miner.api.claim_result = BARE_400
    return miner


async def test_an_account_that_is_not_linked(tmp_path):
    miner = new_of_unlinked_sponsor(tmp_path)
    await live(miner, 60)
    [(hour, text)] = stuck(miner)  # not for `old`: it has its link message
    assert 24 <= hour < 25
    assert text == (
        "new is at risk: it earned nothing for over 24 hours. Your Acme account is not linked. "
        "Link it and the miner goes on by itself.\nhttps://link"
    )
    assert [e for _, e, _ in miner.said].count("needs_link") == 1


async def test_a_link_message_that_was_switched_off_does_not_silence_it(tmp_path):
    rewards = [Reward("a", "Hat", "", 60), Reward("b", "Cape", "", 600)]
    miner = simulated(tmp_path, sponsor("c1", ends_in_h=200, rewards=rewards))
    miner.api.claim_result = BARE_400
    miner.api.progress_minutes = {"a": 1.0}
    miner.settings.discord_events["needs_link"] = False
    await live(miner, 60)
    [(_, text)] = stuck(miner)
    assert "not linked" in text


async def test_one_sponsor_with_thirty_campaigns_is_one_message(tmp_path):
    new = [
        sponsor(f"n{i}", ends_in_h=200, rewards=[Reward(f"n{i}-r", "Cape", "", 600)])
        for i in range(30)
    ]
    miner = new_of_unlinked_sponsor(tmp_path)
    miner.api.source += new
    await live(miner, 60)
    assert len(stuck(miner)) == 1


async def test_a_search_that_fails_for_every_game_is_one_message(tmp_path):
    miner = simulated(tmp_path, *(long(f"c{i}", category=100 + i, channels=()) for i in range(30)))
    miner.api.category_errors = {100 + i: KickError(500) for i in range(30)}
    await live(miner, 60)
    assert len(stuck(miner)) == 1


@pytest.mark.parametrize("campaigns", [1, 2, 3])
@pytest.mark.parametrize("own_list", [True, False])
async def test_a_refusal_that_ends_every_pick(tmp_path, campaigns, own_list):
    """429 for days: each pass asks for one game and stops there. A pass takes two seconds, so the
    rest of the first game is over when the last one was asked."""
    games = [
        long(f"c{i}", category=7 + i, channels=(f"s{i}",) if own_list else ())
        for i in range(campaigns)
    ]
    miner = simulated(tmp_path, *games, channels={})
    miner.api.category_errors = {7 + i: KickError(429) for i in range(campaigns)}
    miner.api.channel_errors = {f"s{i}": KickError(429) for i in range(campaigns)}
    real = miner.api.campaigns

    async def slow():
        miner.clock[0] += 2
        return await real()

    miner.api.campaigns = slow
    await live(miner, 60)
    [(hour, text)] = stuck(miner)
    assert 24 <= hour < 26 and "search for its channels" in text


async def test_a_channel_that_no_longer_exists_needs_no_repair(tmp_path):
    miner = simulated(tmp_path, long("c1", channels=("gone", "gone2")), channels={})
    miner.api.channel_errors = {s: KickError(404) for s in ("gone", "gone2")}
    await live(miner, 60)
    assert not stuck(miner)


async def test_a_refused_claim_of_a_sponsor_the_owner_will_not_link(tmp_path):
    rewards = [Reward("a", "Hat", "", 60, 1.0), Reward("b", "Cape", "", 600)]
    campaign = sponsor("c1", ends_in_h=200, rewards=rewards)
    campaign.ends_at = None  # no at_risk of its own for the refused claim
    miner = simulated(tmp_path, campaign)
    miner.settings.link_state[link_key(campaign)] = "owner_unlinked"
    miner.api.claim_result = ClaimResult(False, message="no", status=409)
    await live(miner, 40)
    assert not stuck(miner)


async def test_a_refused_claim_has_its_own_message(tmp_path):
    rewards = [Reward("a", "Hat", "", 60, 1.0), Reward("b", "Cape", "", 600)]
    for ends in (200, None):
        campaign = long("c1", rewards=rewards)
        if ends is None:
            campaign.ends_at = None
        miner = simulated(tmp_path, campaign)
        miner.api.claim_result = ClaimResult(False, message="no", status=409)
        await live(miner, 60)
        assert [e for _, e, _ in miner.said] == ["at_risk"] and not stuck(miner)


async def test_a_refused_claim_with_the_rest_ignored_is_the_owners_choice(tmp_path):
    rewards = [Reward("a", "Hat", "", 60, 1.0), Reward("b", "Cape", "", 600)]
    miner = simulated(tmp_path, long("c1", rewards=rewards))
    miner.settings.ignored_rewards = ["cape"]
    miner.api.claim_result = ClaimResult(False, message="no", status=409)
    await live(miner, 40)
    assert not stuck(miner)


async def test_a_link_message_silences_it_until_that_link_is_solved(tmp_path):
    rewards = [Reward("a", "Hat", "", 60, 1.0), Reward("b", "Cape", "", 600)]
    miner = simulated(tmp_path, sponsor("c1", ends_in_h=200, rewards=rewards), credit=nobody)
    miner.api.claim_result = BARE_400
    miner.api.progress_minutes = {"a": 1.0}
    await live(miner, 40)
    assert [e for _, e, _ in miner.said] == ["needs_link"]
    miner.api.claim_result = None
    await live(miner, 80)
    [(hour, text)] = stuck(miner)
    assert 64 <= hour < 66 and "counts no minutes" in text


def test_the_cause_of_a_pass():
    from src.selection import stuck_cause

    def cause(reason, **kw):
        return stuck_cause(reason, **{"watched": False, "rests": False, "answered": False, **kw})

    assert cause("Kick refused its claim") == "refused"
    assert cause("needs an account link") == cause("link your X account first") == "link"
    assert cause("no progress credited; retrying later") == cause("", watched=True) == "credit"
    assert cause("Kick refused the channel search") == cause("live channels on cooldown")
    assert cause("channel lookup failed") == "search"
    assert cause("channel lookup failed", answered=True) == ""
    for reason in ("no live channel", "its channels are live, but not in G"):
        assert cause(reason) == "" and cause(reason, rests=True) == "credit"
    for reason in (
        "",
        "not in your priority list",
        "all its channels are blocked",
        "all live channels are blocked",
        "all remaining rewards are ignored",
        "a channel you follow is live in another campaign",
        "your channel pick is live in another campaign",
    ):
        assert cause(reason) == cause(reason, rests=True) == ""


# --- the clock ---


async def test_an_hour_when_little_slack_is_left(tmp_path):
    miner = simulated(tmp_path, long("c1", 60, ends_in_h=6), credit=nobody)
    await live(miner, 5)
    [(hour, text)] = stuck(miner)
    assert 1 <= hour < 1.2 and "over an hour." in text


async def test_a_campaign_without_an_end_waits_a_day(tmp_path):
    campaign = long("c1")
    campaign.ends_at = None
    miner = simulated(tmp_path, campaign, credit=nobody)
    await live(miner, 60)
    [(hour, _)] = stuck(miner)
    assert 24 <= hour < 25
    assert "UTC" not in str(miner.discord.queue._queue)


async def test_a_campaign_that_cannot_finish_any_more_gets_no_advice(tmp_path):
    miner = simulated(tmp_path, long("c1", 600, ends_in_h=9), credit=nobody)
    await live(miner, 8)
    assert not stuck(miner)


async def test_minutes_that_rise_end_it(tmp_path):
    miner = simulated(tmp_path, long("c1", 1000), credit=nobody)

    def each(hour):  # half an hour of credit every 20 hours
        miner.credit = lambda cid, slug: hour % 20 < 0.5

    # a hold of 6 hours can cover the half hour, so the watch is kept busy
    miner._note_uncredited = lambda campaign, reward: None
    await live(miner, 100, each)
    assert miner.earned["c1"] > 60 and not stuck(miner)


async def test_an_answer_without_progress_is_no_rise(tmp_path):
    miner = simulated(tmp_path, long("c1"), credit=nobody)
    miner.earned["c1"] = 60
    real = miner.api.progress_raw

    def each(hour):  # every 5 hours one answer leaves the campaign out
        async def raw():
            return {"data": []} if hour % 5 < 0.1 else await real()

        miner.api.progress_minutes["c1-r"] = 0.1
        miner.api.progress_raw = raw

    await live(miner, 60, each)
    [(hour, _)] = stuck(miner)
    assert 24 <= hour < 25


async def test_a_campaign_missing_from_one_answer_keeps_its_clock(tmp_path):
    c1, c2 = long("c1"), long("c2", channels=("off",))
    miner = simulated(tmp_path, c1, c2, channels={"a": on("a"), "off": off("off")}, credit=nobody)

    def each(hour):
        miner.api.source = [c2] if hour % 5 < 0.1 else [c1, c2]

    await live(miner, 60, each)
    [(hour, text)] = stuck(miner)
    assert 24 <= hour < 27 and text.startswith("c1 ")


async def test_a_campaign_gone_for_a_day_is_forgotten(tmp_path):
    c1, c2 = long("c1"), long("c2", channels=("off",))
    miner = simulated(tmp_path, c1, c2, channels={"a": on("a"), "off": off("off")}, credit=nobody)
    await live(miner, 10)
    assert "c1" in miner._stuck
    miner.api.source = [c2]
    await live(miner, 36)
    assert miner._stuck == {}


@pytest.mark.parametrize(("start", "end"), [(0, 12), (10, 18), (0, 20)])
async def test_a_channel_that_streams_a_part_of_each_day(tmp_path, start, end):
    miner = simulated(tmp_path, long("c1", ends_in_h=400), credit=nobody)

    def each(hour):
        miner.api.channels["a"] = on("a") if start <= hour % 24 < end else off("a")

    await live(miner, 167, each)
    [(hour, _)] = stuck(miner)
    assert 24 < hour < 3 * 24  # it waits off the air, but for the hold after two stalls


async def test_a_better_campaign_that_streams_two_hours_a_day_does_not_hide_it(tmp_path):
    top = long("top", 3000, ends_in_h=400, channels=("t",))
    low = long("low", 3000, ends_in_h=400)
    miner = simulated(
        tmp_path,
        top,
        low,
        channels={"a": on("a"), "t": off("t")},
        credit=lambda cid, slug: cid == "top",
    )

    def each(hour):
        miner.api.channels["t"] = on("t") if 18 <= hour % 24 < 20 else off("t")

    await live(miner, 100, each)
    [(hour, text)] = stuck(miner)
    assert text.startswith("low ") and 26 <= hour < 27


async def test_the_clock_starts_over_once_the_account_is_linked(tmp_path):
    """The first minutes of the new watch come late: that is no day without credit."""
    miner = new_of_unlinked_sponsor(tmp_path, step=15)

    def each(hour):
        if hour >= 23.8:
            miner.api.claim_result = None

    await live(miner, 30, each)
    assert miner.earned["new"] > 200 and not stuck(miner)


async def test_a_linked_account_without_credit_gets_a_new_day(tmp_path):
    miner = new_of_unlinked_sponsor(tmp_path, credit=nobody)

    def each(hour):
        if hour >= 20:
            miner.api.claim_result = None

    await live(miner, 60, each)
    [(hour, text)] = stuck(miner)
    assert 44 <= hour < 45.5 and "counts no minutes" in text


async def test_a_search_that_works_again_gives_the_watch_its_hour(tmp_path):
    miner = simulated(tmp_path, long("c1", channels=()), step=15)
    miner.api.category_live[7] = [LiveChannel("a", 1, "", True)]
    miner.api.category_errors[7] = KickError(404)

    def each(hour):
        if hour >= 23.8:
            miner.api.category_errors.clear()

    await live(miner, 30, each)
    assert miner.earned["c1"] > 200 and not stuck(miner)


async def test_a_failing_search_now_and_then_does_not_restart_it(tmp_path):
    miner = simulated(tmp_path, long("c1", channels=()), credit=nobody)
    miner.api.category_live[7] = [LiveChannel("a", 1, "", True)]
    watches_die(miner)

    def each(hour):
        miner.api.category_errors = {7: KickError(500)} if hour % 3 < 0.2 else {}

    await live(miner, 60, each)
    [(hour, _)] = stuck(miner)
    assert 24 <= hour < 27


# --- another campaign goes first ---


async def test_a_campaign_that_waits_its_turn_is_not_stuck(tmp_path):
    first, second = long("c1", 6000), long("c2", ends_in_h=400, channels=("b",))
    miner = simulated(tmp_path, first, second, channels={"a": on("a"), "b": on("b")})
    await live(miner, 90)
    assert miner.earned["c1"] > 5000 and not stuck(miner)


@pytest.mark.parametrize(("starred", "sent"), [("other", 0), ("new", 1)])
async def test_a_link_only_counts_while_no_better_campaign_is_mined(tmp_path, starred, sent):
    miner = new_of_unlinked_sponsor(tmp_path)
    miner.api.source.append(long("other", 6000, channels=("b",)))
    miner.api.channels["b"] = on("b")
    miner.settings.preferred_campaigns = [starred]
    await live(miner, 60)
    assert miner.earned["other"] > 3000
    assert len(stuck(miner)) == sent


async def test_the_day_counts_from_the_last_pass_another_one_was_first(tmp_path):
    first, second = long("c1", 600, ends_in_h=100), long("c2", ends_in_h=200, channels=("b",))
    miner = simulated(
        tmp_path,
        first,
        second,
        channels={"a": on("a"), "b": on("b")},
        credit=lambda cid, slug: cid == "c1",
    )
    await live(miner, 60)
    [(hour, text)] = stuck(miner)
    assert text.startswith("c2 ") and 34 <= hour < 35.5  # c1 took the first ten hours


async def test_a_lower_campaign_that_earns_meanwhile_does_not_hide_it(tmp_path):
    first, second = long("c1"), long("c2", 6000, ends_in_h=400, channels=("b",))
    miner = simulated(
        tmp_path,
        first,
        second,
        channels={"a": on("a"), "b": on("b")},
        credit=lambda cid, slug: cid == "c2",
    )
    await live(miner, 60)
    [(hour, text)] = stuck(miner)
    assert text.startswith("c1 ") and 24 <= hour < 25
    assert miner.earned["c2"] > 1000


# --- never ---


def disabled(m):
    m.settings.disabled_campaigns = ["c1"]


def unlisted(m):
    m.settings.game_order, m.settings.unlisted = [{"id": 9, "name": "X"}], "skip"


def ignored(m):
    m.settings.ignored_rewards = ["c1-r"]


def blocked(m):
    m.settings.blocked_channels = ["a"]


def live_ones_blocked(m):
    m.api.source[0].channels = []
    m.api.category_live[7] = [LiveChannel("a", 1, "", True)]
    m.settings.blocked_channels = ["a"]


def will_not_link(m):
    c = m.api.source[0]
    c.link_url, c.organization, c.organization_id = "https://link", "Acme", "org1"
    m.settings.link_state = {"org1": "owner_unlinked"}


def offline(m):
    m.api.channels["a"] = off("a")


def wrong_category(m):
    m.api.channels["a"] = on("a", 99)


def nobody_live(m):
    m.api.source[0].channels = []


def one_deleted(m):
    m.api.source[0].channels = ["a", "gone"]
    m.api.channels["a"], m.api.channel_errors["gone"] = off("a"), KickError(404)


def paused(m):
    m.settings.paused_until = (NOW + timedelta(days=5)).isoformat()


def stopped(m):
    m.settings.mining_enabled = False


def signed_out(m):
    m.sessions.clear()


def kick_down(m):
    m.api.campaigns_error = True


def unreadable(m):
    m.api.source[0].category_id = None


NEVER = [
    disabled,
    unlisted,
    ignored,
    blocked,
    live_ones_blocked,
    will_not_link,
    offline,
    wrong_category,
    nobody_live,
    one_deleted,
    paused,
    stopped,
    signed_out,
    kick_down,
    unreadable,
]


@pytest.mark.parametrize("change", NEVER, ids=lambda f: f.__name__)
@pytest.mark.parametrize("after", [0, 20])
async def test_never(tmp_path, change, after):
    """From the start, and as what happens to a campaign that was stuck for 20 hours."""
    miner = simulated(tmp_path, long("c1"), credit=nobody)
    if after:
        await live(miner, after)
    change(miner)
    await live(miner, 80)
    assert not stuck(miner)


@pytest.mark.parametrize("change", [paused, stopped, kick_down], ids=lambda f: f.__name__)
async def test_time_the_miner_did_not_mine_does_not_count(tmp_path, change):
    miner = simulated(tmp_path, long("c1"), credit=nobody)
    await live(miner, 20)
    change(miner)
    await live(miner, 60)
    miner.settings.paused_until, miner.settings.mining_enabled = "", True
    miner.api.campaigns_error = False
    await live(miner, 63)
    assert not stuck(miner)
    await live(miner, 66)
    assert len(stuck(miner)) == 1


async def test_a_list_that_became_unreadable_judges_nothing(tmp_path):
    miner = simulated(tmp_path, long("c1"), credit=nobody)
    await live(miner, 23)
    miner.api.source[0].status = "unknown"
    await live(miner, 30)
    assert not stuck(miner)


async def test_an_empty_answer_that_keeps_the_old_list_judges_nothing(tmp_path):
    plain = simulated(tmp_path, long("c1"), credit=nobody)
    await live(plain, 30)
    [(due, _)] = stuck(plain)
    miner = simulated(tmp_path, long("c1"), credit=nobody)

    def each(hour):  # two empty answers keep the old list; the message is due in one of them
        if hour > due - 0.05:
            miner.api.source = []

    await live(miner, 30, each)
    assert not stuck(miner)


async def test_another_account_starts_over(tmp_path):
    miner = simulated(tmp_path, long("c1"), credit=nobody)
    await live(miner, 30)
    assert miner._stuck and len(stuck(miner)) == 1
    miner._clear_runtime_state()
    assert miner._stuck == {}
    await live(miner, 60)
    first, second = stuck(miner)
    assert 54 <= second[0] < 55


# --- once ---


async def test_a_reload_neither_restarts_nor_repeats_it(tmp_path):
    miner = simulated(tmp_path, long("c1"), credit=nobody)

    def each(hour):
        if hour % 5 < 0.05:
            miner.reload()
            miner._wake.clear()

    await live(miner, 120, each)
    [(hour, _)] = stuck(miner)
    assert 24 <= hour < 26


async def test_a_message_that_could_not_be_queued_is_tried_again(tmp_path):
    miner = simulated(tmp_path, long("c1"), credit=nobody)
    miner.settings.discord_events["at_risk"] = False
    await live(miner, 40)
    assert not stuck(miner)
    miner.settings.discord_events["at_risk"] = True
    await live(miner, 41)
    [(_, text)] = stuck(miner)
    assert "over 40 hours" in text or "over 39 hours" in text


async def test_a_message_that_still_waits_goes_once_minutes_rise(tmp_path):
    miner = simulated(tmp_path, long("c1", 6000), credit=nobody)
    await live(miner, 30)
    assert STUCK in str(miner.discord.queue._queue)
    miner.credit = lambda cid, slug: True
    await live(miner, 40)
    assert STUCK not in str(miner.discord.queue._queue)


async def test_a_message_nobody_got_is_said_again(tmp_path):
    miner = simulated(tmp_path, long("c1", 6000, ends_in_h=400), credit=nobody)
    await live(miner, 30)
    miner.credit = lambda cid, slug: True
    await live(miner, 40)
    assert STUCK not in str(miner.discord.queue._queue)
    miner.credit = nobody
    await live(miner, 130)
    assert STUCK in str(miner.discord.queue._queue)


async def test_a_link_message_that_still_waits_goes_once_it_is_linked(tmp_path):
    miner = new_of_unlinked_sponsor(tmp_path, credit=nobody)
    await live(miner, 26)
    assert STUCK in str(miner.discord.queue._queue)
    miner.api.claim_result = None
    await live(miner, 30)
    assert STUCK not in str(miner.discord.queue._queue)
    await live(miner, 60)
    assert "counts no minutes" in str(miner.discord.queue._queue)


async def test_a_message_that_still_waits_makes_way_for_one_about_another_cause(tmp_path):
    miner = new_of_unlinked_sponsor(tmp_path, credit=nobody)
    miner.api.progress_minutes = {}
    await live(miner, 30)
    assert "new is at risk" in str(miner.discord.queue._queue)
    miner.api.progress_minutes = {"old-r": 1.0}  # earned elsewhere, and its claim asks a link
    await live(miner, 62)
    waiting = [str(m) for m in miner.discord.queue._queue if "new is at risk" in str(m)]
    assert len(waiting) == 1 and "not linked" in waiting[0]


async def test_a_link_message_switched_off_while_it_waits_does_not_silence_it(tmp_path):
    rewards = [Reward("a", "Hat", "", 60), Reward("b", "Cape", "", 600)]
    miner = simulated(tmp_path, sponsor("c1", ends_in_h=900, rewards=rewards))
    miner.api.claim_result = BARE_400
    miner.api.progress_minutes = {"a": 1.0}
    await live(miner, 2)
    assert [e for _, e, _ in miner.said] == ["needs_link"]
    miner.set_discord(events={"needs_link": False})
    await live(miner, 40)
    [(_, text)] = stuck(miner)
    assert "not linked" in text


async def test_a_break_without_a_live_channel_does_not_withdraw_it(tmp_path):
    miner = simulated(tmp_path, long("c1"), credit=nobody)
    miner.api.progress_minutes["c1-r"] = 0.5  # minutes it already had are no rise

    def each(hour):
        # longer than a hold
        miner.api.channels["a"] = off("a") if 30 <= hour < 40 else on("a")

    await live(miner, 60, each)
    assert len(stuck(miner)) == 1 and STUCK in str(miner.discord.queue._queue)


async def test_a_claim_message_silences_it_until_that_claim_is_solved(tmp_path):
    rewards = [Reward("a", "Hat", "", 60, 1.0), Reward("b", "Cape", "", 600)]
    miner = simulated(tmp_path, long("c1", rewards=rewards), credit=nobody)
    miner.api.claim_result = ClaimResult(False, message="no", status=500)
    miner.api.progress_minutes = {"a": 1.0}
    await live(miner, 40)
    assert [e for _, e, _ in miner.said] == ["at_risk"] and not stuck(miner)
    miner.api.claim_result = None
    await live(miner, 70)
    assert len(stuck(miner)) == 1


async def test_a_refusal_solved_long_ago_does_not_silence_it(tmp_path):
    rewards = [Reward("a", "Hat", "", 60, 1.0), Reward("b", "Cape", "", 600)]
    miner = simulated(tmp_path, long("c1", rewards=rewards), credit=nobody)
    miner.api.claim_result = ClaimResult(False, message="no", status=409)
    miner.api.progress_minutes = {"a": 1.0}
    await live(miner, 10)
    miner.api.claim_result = None
    # what a reload just before the message leaves: no record of which reward was refused
    miner._at_risk_sent = {("c1", "refused"): {"Cape"}}
    miner._claim_since.clear()
    miner.reload()
    miner._wake.clear()
    await live(miner, 40)
    [(hour, text)] = stuck(miner)
    assert 34 <= hour < 35.5 and "counts no minutes" in text


async def test_the_pick_already_said_that_the_search_fails(tmp_path):
    miner = simulated(tmp_path, long("c1", 200, ends_in_h=5, channels=()))
    miner.api.category_errors[7] = KickError(404)
    await live(miner, 1.6)
    assert [t for _, _, t in miner.said] == ["c1 is at risk: channel lookup failed."]


# --- a normal week ---


@pytest.mark.parametrize("step", [1, 10])
async def test_a_normal_week_says_nothing(tmp_path, step):
    """Streams come and go, three games compete, one sponsor is not listed, Kick has bad minutes
    and the owner pauses for a night: every campaign that can be earned is, without a warning."""
    campaigns = [
        long("short", 240, 40, channels=("a", "b")),
        long("tiers", 0, 160, category=8, channels=()),
        long("week", 900, 168, channels=("c",)),
        long("quiet", 300, 400, category=9, channels=("never",)),
        long("off", 300, 168, category=9, channels=("d",)),
        long("late", 120, 150, category=8, channels=()),
    ]
    campaigns[1].rewards = [Reward(f"tiers-{m}", f"T{m}", "", m) for m in (60, 720, 2100)]
    campaigns[5].starts_at = NOW + timedelta(hours=100)
    channels = {s: on(s) for s in "abcd"} | {"x": on("x", 8), "y": on("y", 8)}
    channels["never"] = off("never")
    miner = simulated(tmp_path, *campaigns, channels=channels, step=step)
    miner.settings.disabled_campaigns = ["off"]
    miner.settings.idle_watch = True
    api = miner.api

    def each(hour):
        day = hour % 24
        for slug, start, end in (("a", 8, 14), ("b", 13, 20), ("c", 0, 6), ("x", 5, 23)):
            home = 8 if slug == "x" else 7
            api.channels[slug] = on(slug, home) if start <= day < end else off(slug)
        api.channels["y"] = on("y", 8 if day < 12 else 5)
        api.category_live[8] = [
            LiveChannel(s, 1, "", True) for s in "xy" if api.channels[s].category_ids == [8]
        ]
        api.campaigns_error = 30 <= hour < 30.3
        api.category_errors = {8: KickError(500)} if 50 <= hour < 50.5 else {}
        api.channel_error = 70 <= hour < 70.2
        miner.settings.paused_until = (
            (NOW + timedelta(hours=80)).isoformat() if 73 <= hour < 80 else ""
        )

    await live(miner, 167, each)
    assert [m for m in miner.said if m[1] != "claimed"] == []
    done = {c for c, _ in api.claims}
    assert {"short", "tiers", "week", "late"} == done


# --- one message per failing search or sponsor, also when who spoke for it is gone ---


async def test_a_watch_that_begins_after_days_off_the_air_gets_its_hour(tmp_path):
    """Day 1: Kick counts nothing for three hours. The channel is then off the air for half a
    day. When it is back little slack is left, and Kick counts every minute from the start."""
    miner = simulated(tmp_path, long("c1", 600, ends_in_h=30), credit=nobody)

    def each(hour):
        miner.api.channels["a"] = on("a") if hour < 3 or hour >= 15 else off("a")
        if hour >= 15:
            miner.credit = lambda cid, slug: True

    await live(miner, 27, each)
    assert miner.earned["c1"] >= 600  # it finished
    assert stuck(miner) == []


async def test_one_failed_lookup_is_no_failing_search(tmp_path):
    """A channel that is never live. Kick's lookups fail for 40 minutes on two days; days later,
    with little slack left, one lookup fails."""
    miner = simulated(
        tmp_path,
        long("q", 300, ends_in_h=100, channels=("never",)),
        channels={"never": off("never")},
    )

    def each(hour):
        miner.api.channel_error = 10 <= hour < 10.7 or 34 <= hour < 34.7 or 91 <= hour < 91.05

    await live(miner, 92, each)
    assert stuck(miner) == []


async def test_a_search_that_works_again_does_not_silence_a_new_failure(tmp_path):
    c0 = long("c0", channels=("x",))
    c5 = long("c5", category=8, channels=())
    miner = simulated(tmp_path, c0, c5, channels={"x": off("x")})
    miner.api.category_live[8] = []

    def each(hour):
        miner.api.channel_errors = {"x": KickError(500)} if hour < 30 else {}
        miner.api.category_errors = {8: KickError(500)} if hour >= 40 else {}

    await live(miner, 75, each)
    assert [text.split()[0] for _, text in stuck(miner)] == ["c0", "c5"]


async def test_a_list_that_lacks_the_campaign_that_spoke_for_the_sponsor(tmp_path):
    miner = new_of_unlinked_sponsor(tmp_path)
    old, new = miner.api.source
    n0 = sponsor("n0", ends_in_h=200, rewards=[Reward("n0-r", "Cape", "", 600)])
    miner.api.source = both = [old, new, n0]

    def each(hour):
        miner.api.source = [old, n0] if 30 <= hour < 30.1 else both

    await live(miner, 40, each)
    assert len(stuck(miner)) == 1


async def test_the_campaign_that_spoke_for_the_search_ends(tmp_path):
    c0 = long("c0", ends_in_h=40, category=100, channels=())
    c1 = long("c1", category=101, channels=())
    miner = simulated(tmp_path, c0, c1)
    miner.api.category_errors = {100: KickError(500), 101: KickError(500)}
    await live(miner, 60)
    assert len(stuck(miner)) == 1


async def test_a_failing_search_is_one_message_while_a_better_campaign_streams_daily(tmp_path):
    """Hours in which the better campaign is mined search for no other one: they solve nothing."""
    top = long("top", 6000, ends_in_h=400)
    rest = [long(f"c{i}", ends_in_h=500, category=100 + i, channels=()) for i in range(3)]
    miner = simulated(tmp_path, top, *rest, credit=lambda cid, slug: cid == "top")
    miner.api.category_errors = {100 + i: KickError(500) for i in range(3)}

    def each(hour):
        miner.api.channels["a"] = on("a") if hour % 24 < 5 else off("a")

    await live(miner, 150, each)
    assert len(stuck(miner)) == 1


async def test_a_deleted_channel_does_not_hide_that_the_others_fail(tmp_path):
    miner = simulated(tmp_path, long("c1", channels=("gone", "x")), channels={})
    miner.api.channel_errors = {"gone": KickError(404), "x": KickError(500)}
    await live(miner, 40)
    [(_, text)] = stuck(miner)
    assert "search for its channels" in text


async def test_switched_off_and_on_again_says_the_failing_search_again(tmp_path):
    miner = simulated(tmp_path, long("c1", channels=()))
    miner.api.category_errors = {7: KickError(500)}
    toggled = []

    def each(hour):
        if hour >= 30 and not toggled:
            toggled.append(hour)
            miner.set_discord(events={"at_risk": False})
            miner.set_discord(events={"at_risk": True})

    await live(miner, 40, each)
    assert len(stuck(miner)) == 2
