import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from src.kick.api import ClaimResult
from src.kick.models import ChannelInfo, Reward
from src.selection import FINISH_GRACE, AtRisk, Target, link_key
from tests.test_discord import FakeSession, drain, notifier
from tests.test_discord_events import contents, settle, wired
from tests.test_miner import NOW, FakeAPI, build, camp, running, until


URL = "https://discord.com/api/webhooks/1/abcdEFGH1234abcdEFGH1234"


def spec(cid, tiers, deadline, category=7, channels=None):
    """A campaign needing `tiers` minutes, `deadline` minutes from NOW with the grace included."""
    tiers = (tiers,) if isinstance(tiers, int) else tiers
    rewards = [Reward(f"{cid}-{g}", f"{cid}{g}", "", g) for g in tiers]
    campaign = camp(cid, 1, channels=channels or (cid.lower(),), rewards=rewards, category=category)
    campaign.ends_at = NOW + timedelta(minutes=deadline) - FINISH_GRACE
    return campaign


def risk_miner(tmp_path, *campaigns, **events):
    miner = build(tmp_path, FakeAPI(list(campaigns)))
    miner.settings.discord_url = URL
    miner.settings.discord_events.update(events)
    miner.campaigns = list(campaigns)
    return miner


def queued(miner):
    out = []
    while not miner.discord.queue.empty():
        body, plain, *_ = miner.discord.queue.get_nowait()
        out.append((body["embeds"][0], plain))
    return out


def at(miner, minutes):
    miner.now = lambda: NOW + timedelta(minutes=minutes)


def test_stamp_not_escaped():
    from src.discord import escape, stamp

    when = datetime(2026, 10, 15, 12, tzinfo=UTC)
    unix = int(when.timestamp())
    assert stamp(when) == f"<t:{unix}:f> (<t:{unix}:R>)"
    assert escape(stamp(when)) != stamp(when)  # escape() would break it, so it is never applied


async def test_plain_fallback_has_utc_text():
    sender = notifier(400, 204)
    sender.notify("at_risk", "x", "k", plain="x, it ends 2026-10-15 12:00 UTC")
    await drain(sender, 2)
    assert sender.session.posts[1][1]["content"] == "x, it ends 2026-10-15 12:00 UTC"


def test_new_events_default_on():
    from src.discord import EVENTS

    assert EVENTS["at_risk"] is True and EVENTS["kick_trouble"] is True


def test_at_risk_for_refused_campaign(tmp_path):
    from src.discord import stamp

    campaign = spec("c1", 60, 600)
    miner = risk_miner(tmp_path, campaign)
    miner.refused = {"c1"}
    miner._announce_finish()
    [(embed, plain)] = queued(miner)
    assert embed["title"] == "Campaign at risk"
    assert embed["description"] == (
        "c1 is at risk: Kick refused its claim; ignore that reward on Inventory to mine the rest."
    )
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert fields["Ends"] == stamp(campaign.ends_at) and "\\" not in fields["Ends"]
    assert f"{campaign.ends_at:%Y-%m-%d %H:%M} UTC" in plain


def test_at_risk_is_sent_once_however_long_it_lasts(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 60, 3000))
    miner.refused = {"c1"}
    for minutes in (0, 361, 1000, 2000):
        at(miner, minutes)
        miner._announce_finish()
    assert len(queued(miner)) == 1


def test_at_risk_again_when_the_reach_changes(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", (60, 120), 600), wont_finish=True)
    miner.refused = {"c1"}

    def refused_messages():  # the campaign also stops being able to finish: not the case under test
        return [e for e, _ in queued(miner) if "refused" in e.get("description", "")]

    miner._announce_finish()
    [first] = refused_messages()
    at(miner, 500)  # 100 minutes left: the 120 minute reward no longer fits
    miner._announce_finish()
    [second] = refused_messages()
    assert first["fields"][-1]["value"] == "c1120" and second["fields"][-1]["value"] == "c160"
    at(miner, 501)
    miner._announce_finish()
    assert refused_messages() == []


def test_at_risk_reach_sawtooth_sends_each_reach_once(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", (60, 120), 600), wont_finish=True)
    miner.refused = {"c1"}
    for i in range(30):  # a blocker's watching moves the campaign across a tier boundary and back
        at(miner, 500 if i % 2 else 0)
        miner._announce_finish()
    refused = [e for e, _ in queued(miner) if "refused" in e.get("description", "")]
    assert [e["fields"][-1]["value"] for e in refused] == ["c1120", "c160"]


def test_at_risk_on_off_flapping_sends_once(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 60, 3000))
    for i in range(20):
        miner.refused = {"c1"} if i % 2 == 0 else set()
        miner._announce_finish()
    assert len(queued(miner)) == 1


def test_no_channel_is_not_rearmed_by_a_pass_that_never_picks(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 180, 215))
    for i in range(10):
        miner._warn_at_risk(miner.ranking(), {"c1": "no live channel"} if i % 2 == 0 else None)
    assert len(queued(miner)) == 1


def test_at_risk_sends_a_worse_reach_not_sent_before(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", (60, 120, 180), 600))
    campaign = miner.campaigns[0]
    for reach in ("c1180", "c1180", "c1120", "c160", None, "c1120", None):
        miner._at_risk(campaign, "schedule", "cause", reach)
    assert len(queued(miner)) == 4  # 180, 120, 60 and none: each once


async def test_a_campaign_that_leaves_the_list_and_returns_is_sent_once(tmp_path):
    c1, c2 = spec("c1", 300, 400), spec("c2", 200, 450)
    miner = risk_miner(tmp_path, c1, c2)
    for _ in range(5):  # a partial Kick list drops c2, the next one brings it back
        miner.api.source = [c1]
        await miner._refresh()
        miner.api.source = [c1, c2]
        await miner._refresh()
        miner._announce_finish()  # the poll after the pick warns
    assert len(queued(miner)) == 1


def test_at_risk_is_sent_per_cause_kind(tmp_path):
    campaign = spec("c1", 180, 215)
    miner = risk_miner(tmp_path, campaign)
    for kind in ("schedule", "schedule", "no_channel", "no_channel"):
        miner._at_risk(campaign, kind, "cause", "c1180")
    assert len(queued(miner)) == 2


def test_at_risk_when_pushed_out_of_S(tmp_path):  # noqa: N802
    def state(minutes):
        a = spec("A", 43, 590, 1)
        b = spec("B", (527, 539), 582, 2)
        c = spec("C", (61, 119, 169), 537, 3)
        return [b, c] if minutes else [a, b, c]

    miner = risk_miner(tmp_path, *state(0))
    miner.settings.game_order = [{"id": i, "name": "g"} for i in (1, 2, 3)]
    miner._announce_finish()
    [(embed, _)] = queued(miner)
    assert embed["description"].startswith("B is at risk: A comes first")  # C is in S
    at(miner, 43)  # A is done: B joins with 539 and C no longer fits
    miner.campaigns = state(43)
    miner._announce_finish()
    [(embed, _)] = queued(miner)
    assert embed["description"].startswith("C is at risk: B comes first and leaves no time for it.")


def test_at_risk_running_target_cause(tmp_path):
    a, r = spec("A", 200, 205, 1), spec("R", 30, 100, 2)
    miner = risk_miner(tmp_path, a, r)
    miner.settings.game_order = [{"id": 1, "name": "g"}, {"id": 2, "name": "g"}]
    miner.target = Target(r, r.rewards[0], ChannelInfo("r", 1, 2, True, [2]))
    miner._announce_finish()
    [(embed, _)] = queued(miner)
    assert embed["description"] == "R is at risk: fine while A has no live channel."


def advice(tmp_path, *, same_game, starred=False, order="priority"):
    first, second = (7, 7) if same_game else (1, 2)
    a, b = spec("A", 200, 245, first, ("a",)), spec("B", 150, 245, second, ("b",))
    miner = risk_miner(tmp_path, a, b)
    miner.settings.game_order = [{"id": i, "name": "g"} for i in {first, second}]
    miner.settings.mining_order = order
    miner.settings.preferred_campaigns = ["A"] if starred else []
    miner._announce_finish()
    [(embed, _)] = queued(miner)
    return embed["description"]


def test_at_risk_advice_names_the_star_unless_the_blocker_has_one(tmp_path):
    base = "B is at risk: A comes first and leaves no time for it. "
    assert advice(tmp_path, same_game=True) == base + "Star it to put it first."
    assert advice(tmp_path, same_game=False) == base + "Star it to put it first."
    assert advice(tmp_path, same_game=True, starred=True) == base + "Disable A."
    assert (
        advice(tmp_path, same_game=True, order="ending_soonest")
        == base + "Star it to put it first."
    )
    assert (
        advice(tmp_path, same_game=False, order="ending_soonest")
        == base + "Star it to put it first."
    )


def test_no_at_risk_when_blocker_co_credited(tmp_path):
    a, b = spec("A", 200, 245, 7, ("s",)), spec("B", 150, 245, 7, ("s", "t"))
    miner = risk_miner(tmp_path, a, b)
    miner.settings.game_order = [{"id": 7, "name": "g"}]
    miner._announce_finish()
    assert queued(miner) == []


async def test_at_risk_names_wrong_category(tmp_path):
    campaign = replace(spec("s", 180, 215, 261, ("x",)), category_name="Special Events")
    api = FakeAPI([campaign], {"x": ChannelInfo("x", 1, 2, True, [15])})
    api.followed_slugs = set()  # no idle channel to look up
    miner = wired(tmp_path, api)
    async with running(miner):
        await settle(miner, 1)
    assert contents(miner) == ["s is at risk: its channels are live, but not in Special Events."]


@pytest.mark.parametrize(("deadline", "sent"), [(215, True), (400, False)])
async def test_at_risk_from_the_pick_needs_little_slack(tmp_path, deadline, sent):
    campaign = spec("s", 180, deadline, 7, ("x",))
    api = FakeAPI([campaign], {"x": ChannelInfo("x", 1, None, False, [7])})
    api.followed_slugs = set()
    miner = wired(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "idle")
        await settle(miner, 1 if sent else 0, extra=0.2)
    assert contents(miner) == (["s is at risk: no live channel."] if sent else [])


async def test_at_risk_off_sends_nothing(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 60, 600), at_risk=False)
    miner.refused = {"c1"}
    miner._announce_finish()
    assert queued(miner) == []


def test_wont_finish_sends_nothing_for_an_unlinked_sponsor(tmp_path):
    slow = spec("c1", 600, 60)
    slow.link_url, slow.organization_id = "https://link", "org1"
    miner = risk_miner(tmp_path, slow, wont_finish=True)
    miner.settings.link_state["org1"] = "unlinked"
    miner._announce_finish()
    assert queued(miner) == []
    miner.settings.link_state["org1"] = "linked"
    miner._announce_finish()
    assert len(queued(miner)) == 1


def test_wont_finish_has_the_at_risk_fields(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 600, 60), wont_finish=True)
    miner._announce_finish()
    [(embed, _)] = queued(miner)
    names = [f["name"] for f in embed["fields"]]
    assert names == ["Campaign", "Game", "Ends", "Watching left", "Still reaches"]
    assert embed["description"].startswith("c1 will not finish")


async def test_claim_marks_campaign_complete(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    miner = wired(tmp_path, api)
    async with running(miner):
        await settle(miner, 1)
    [(_, body)] = miner.discord.session.posts
    fields = {f["name"]: f["value"] for f in body["embeds"][0]["fields"]}
    assert fields["Status"] == "Campaign complete"


async def test_claim_without_the_last_reward_is_not_complete(tmp_path):
    rewards = [Reward("a", "A", "", 60), Reward("b", "B", "", 60)]
    api = FakeAPI([camp("c1", rewards=rewards)])
    api.progress_minutes = {"a": 1.0}
    miner = wired(tmp_path, api)
    async with running(miner):
        await settle(miner, 1)
    fields = {f["name"] for f in miner.discord.session.posts[0][1]["embeds"][0]["fields"]}
    assert "Status" not in fields


def test_at_risk_not_timed_while_unsent_then_sent_at_once(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 60, 600), at_risk=False)
    miner.refused = {"c1"}
    miner._announce_finish()
    assert queued(miner) == [] and miner._at_risk_sent == {}  # nothing queued: nothing recorded
    miner.settings.discord_events["at_risk"] = True
    miner._announce_finish()
    assert len(queued(miner)) == 1 and ("c1", "refused") in miner._at_risk_sent


async def test_refused_campaign_without_an_end_date_neither_crashes_nor_warns(tmp_path):
    # The first reward is done and refused; the second keeps the campaign in the ranking's skips.
    rewards = [Reward("a", "A", "", 60), Reward("b", "B", "", 120)]
    campaign = camp("c1", rewards=rewards)
    campaign.ends_at = None
    api = FakeAPI([campaign])
    api.progress_minutes = {"a": 1.0}
    api.claim_result = ClaimResult(False, message="conflict", status=409)
    miner = wired(tmp_path, api)
    async with running(miner) as task:
        await until(lambda: "c1" in miner.refused)
        await until(lambda: api.campaign_calls >= 2)
        await asyncio.sleep(0.1)
        assert not task.done()
    assert contents(miner) == []


def test_room_and_reach_without_an_end_date(tmp_path):
    campaign = spec("c1", (60, 120), 600)
    campaign.ends_at = None
    miner = risk_miner(tmp_path, campaign)
    assert miner._room(campaign) == float("inf") and miner._reach(campaign) == "c1120"


@pytest.mark.parametrize(
    "reason",
    ["channel lookup failed", "live channels on cooldown", "Kick refused the channel search"],
)
def test_at_risk_from_the_pick_for_more_lookup_failures(tmp_path, reason):
    miner = risk_miner(tmp_path, spec("c1", 180, 215))
    miner._warn_at_risk(miner.ranking(), {"c1": reason})
    [(embed, _)] = queued(miner)
    assert embed["description"] == f"c1 is at risk: {reason}."


def test_no_at_risk_for_a_blocked_channel_pick(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 180, 215))
    miner._warn_at_risk(miner.ranking(), {"c1": "all live channels are blocked"})
    assert queued(miner) == []


@pytest.mark.parametrize(("wont_finish", "sent"), [(False, True), (True, False)])
def test_at_risk_when_a_campaign_can_no_longer_finish(tmp_path, wont_finish, sent):
    miner = risk_miner(tmp_path, spec("c1", 60, 600), wont_finish=wont_finish)
    miner._announce_finish()
    assert queued(miner) == []  # it can finish: nothing yet
    at(miner, 560)  # 60 minutes of watching, 40 left
    miner._announce_finish()
    titles = [embed["title"] for embed, _ in queued(miner)]
    assert ("Campaign at risk" in titles) is sent
    if sent:
        miner.settings.discord_events["wont_finish"] = False
        at(miner, 561)
        miner._announce_finish()
        assert queued(miner) == []  # same cause and reach: once


def test_leaving_can_finish_names_the_cause(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 60, 600), wont_finish=False)
    miner._announce_finish()
    at(miner, 560)
    miner._announce_finish()
    [(embed, _)] = queued(miner)
    assert embed["description"] == "c1 is at risk: it can no longer finish in time."


def test_a_campaign_that_never_could_finish_gets_no_at_risk(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 600, 60), wont_finish=False)
    miner._announce_finish()
    at(miner, 10)
    miner._announce_finish()
    assert queued(miner) == []


def test_no_left_course_at_risk_for_a_campaign_the_owner_left_out(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 60, 600), wont_finish=False)
    miner.settings.game_order = [{"id": 99, "name": "Other"}]
    miner.settings.unlisted = "skip"  # game 7 is not on the list
    miner._announce_finish()
    at(miner, 560)  # 60 minutes of watching, 40 left
    miner._announce_finish()
    assert miner.ranking().skipped == {"c1": "not in your priority list"}
    assert queued(miner) == []


def test_no_left_course_at_risk_for_a_campaign_with_all_channels_blocked(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 60, 600), wont_finish=False)
    miner.skipped = {"c1": "all its channels are blocked"}
    miner._announce_finish()
    at(miner, 560)  # 60 minutes of watching, 40 left
    miner._announce_finish()
    assert queued(miner) == []


def test_a_refused_campaign_gets_one_message_from_one_poll(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 60, 600), wont_finish=False)
    miner._announce_finish()
    at(miner, 560)
    miner.refused = {"c1"}
    miner._announce_finish()
    [(embed, _)] = queued(miner)
    assert "Kick refused its claim" in embed["description"]


def at_risk_posts(miner):
    return [
        e["description"]
        for _, body in miner.discord.session.posts
        for e in body["embeds"]
        if e["title"] == "Campaign at risk"
    ]


async def run_refreshes(tmp_path, campaigns, channels, count=10):
    """The real loop with a fake Discord session: 0.05 s refreshes with a 0.02 s poll."""
    miner = build(tmp_path, FakeAPI(campaigns, channels))
    miner.settings.discord_url = URL
    miner.discord.session = FakeSession()
    refreshes, real = [0], miner._refresh

    async def counted(*args, **kwargs):
        refreshes[0] += 1
        return await real(*args, **kwargs)

    miner._refresh = counted
    async with running(miner):
        await until(lambda: refreshes[0] >= count, timeout=10)
        await asyncio.sleep(0.05)
    return miner


async def test_no_channel_at_risk_is_sent_once_over_many_refreshes(tmp_path):
    a, c = spec("A", 100, 3000, 7, ("a",)), spec("C", 150, 200, 8, ("c",))
    channels = {"a": ChannelInfo("a", 1, 2, True, [7]), "c": ChannelInfo("c", 3, None, False, [])}
    miner = await run_refreshes(tmp_path, [a, c], channels)
    assert at_risk_posts(miner) == ["C is at risk: no live channel."]


async def test_two_causes_for_one_campaign_are_sent_once_each(tmp_path):
    a, b = spec("A", 200, 245, 7, ("a",)), spec("B", 150, 185, 8, ("b",))
    channels = {
        "a": ChannelInfo("a", 1, None, False, []),
        "b": ChannelInfo("b", 3, None, False, []),
    }
    miner = await run_refreshes(tmp_path, [a, b], channels)
    assert sorted(at_risk_posts(miner)) == [  # A has two causes, B one: each once
        "A is at risk: B comes first and leaves no time for it. Star it to put it first.",
        "A is at risk: no live channel.",
        "B is at risk: no live channel.",
    ]


def test_schedule_advice_is_sent_again_when_the_blocker_goes_live(tmp_path):
    c1, c2 = spec("c1", 300, 400), spec("c2", 200, 450)
    miner = risk_miner(tmp_path, c1, c2)
    miner.target = SimpleNamespace(campaign=c2)
    miner._announce_finish()
    [(embed, _)] = queued(miner)
    assert "fine while" in embed["description"]
    miner.target = SimpleNamespace(campaign=c1)
    miner._announce_finish()
    [(embed, _)] = queued(miner)
    assert "c1 comes first" in embed["description"]
    miner._announce_finish()
    assert queued(miner) == []


def test_schedule_advice_is_sent_again_for_a_different_blocker(tmp_path):
    c1, c2, c3 = spec("c1", 300, 400), spec("c2", 200, 450), spec("c3", 300, 400)
    miner = risk_miner(tmp_path, c1, c2, c3)
    for blocker, expected in (("c1", 1), ("c1", 0), ("c3", 1), ("c3", 0)):
        miner.ranking = lambda b=blocker: SimpleNamespace(
            at_risk={"c2": AtRisk("c2200", b)}, skipped={}
        )
        miner._warn_at_risk(miner.ranking())
        assert len(queued(miner)) == expected


def test_an_empty_campaign_list_keeps_what_was_already_sent(tmp_path):
    campaign = spec("c1", 60, 3000)
    miner = risk_miner(tmp_path, campaign)
    miner.refused = {"c1"}
    miner._announce_finish()
    assert len(queued(miner)) == 1
    miner.campaigns = []
    miner._announce_finish()
    miner.campaigns = [campaign]
    miner._announce_finish()
    assert queued(miner) == []


def test_no_left_course_at_risk_when_settings_block_every_listed_channel(tmp_path):
    hi, lo = spec("c1", 60, 3000), spec("c2", 60, 600)
    miner = risk_miner(tmp_path, hi, lo, wont_finish=False)
    miner.settings.blocked_channels = ["c2"]
    miner.skipped = {}  # the pick found a higher target and recorded nothing for c2
    miner._announce_finish()
    at(miner, 560)
    miner._announce_finish()
    assert queued(miner) == []


@pytest.mark.parametrize("kind", ["connect", "unlinked"])
def test_no_left_course_at_risk_for_an_account_link_skip(tmp_path, kind):
    campaign = spec("c1", 60, 600)
    miner = risk_miner(tmp_path, campaign, wont_finish=False)
    miner._announce_finish()
    if kind == "connect":
        campaign.connect_url = "https://kick.com/x"
    else:
        campaign.link_url, campaign.organization = "https://kick.com/l", "org"
        miner.settings.link_state[link_key(campaign)] = "unlinked"
    at(miner, 560)
    miner._announce_finish()
    assert miner.ranking().skipped.get("c1", "").startswith(("needs", "link your"))
    assert queued(miner) == []


async def watch_pass(miner, api):
    """One real _select_and_watch until its poll loop has run, then stop; returns the at_risk texts about c2."""
    task = asyncio.create_task(miner._select_and_watch())
    polls = api.progress_calls
    await until(lambda: api.progress_calls > polls + 1)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await miner._stop_watch()
    return [e["description"] for e, _ in queued(miner) if e["description"].startswith("c2 ")]


async def test_schedule_advice_follows_the_pick_not_the_old_target(tmp_path):
    c1, c2 = spec("c1", 300, 400), spec("c2", 200, 450)
    miner = risk_miner(tmp_path, c1, c2)
    miner.api.channels = {
        "c1": ChannelInfo("c1", 3, None, False, []),
        "c2": ChannelInfo("c2", 1, 2, True, [7]),
    }
    [first] = await watch_pass(miner, miner.api)  # c2 is picked, c1 has no live channel
    assert "fine while c1 has no live channel" in first
    miner.api.channels["c1"] = ChannelInfo("c1", 3, 4, True, [7])
    [second] = await watch_pass(miner, miner.api)
    assert "c1 comes first" in second
    miner.api.channels["c1"] = ChannelInfo("c1", 3, None, False, [])
    assert await watch_pass(miner, miner.api) == []


async def test_a_fresh_start_sends_only_the_advice_for_the_pick(tmp_path):
    # _loop runs _refresh before the pick: the refresh must not warn with the old (None) target.
    c1, c2 = spec("c1", 300, 400), spec("c2", 200, 450)
    miner = risk_miner(tmp_path, c1, c2)
    miner.api.channels = {
        "c1": ChannelInfo("c1", 3, None, False, []),
        "c2": ChannelInfo("c2", 1, 2, True, [7]),
    }
    await miner._refresh()
    [only] = await watch_pass(miner, miner.api)
    assert "fine while c1 has no live channel" in only


def test_fine_advice_is_sent_once_however_the_reach_drops(tmp_path):
    c1, c2 = spec("c1", 300, 700), spec("c2", (100, 200, 300), 750)
    miner = risk_miner(tmp_path, c1, c2)
    for reach in ("c2300", "c2200", "c2100"):
        ranking = SimpleNamespace(at_risk={"c2": AtRisk(reach, "c1")}, skipped={})
        miner._warn_at_risk(ranking, None, "c2")
    assert len(queued(miner)) == 1


def test_blocked_advice_is_sent_for_each_reach(tmp_path):
    c1, c2 = spec("c1", 300, 700), spec("c2", (100, 200, 300), 750)
    miner = risk_miner(tmp_path, c1, c2)
    for reach in ("c2300", "c2200", "c2100"):
        ranking = SimpleNamespace(at_risk={"c2": AtRisk(reach, "c1")}, skipped={})
        miner._warn_at_risk(ranking, None, "c1")
    assert len(queued(miner)) == 3


def test_left_course_survives_a_pass_where_the_pick_said_blocked(tmp_path):
    campaign = spec("c1", 60, 600)
    campaign.channels = []  # no channel list: only the pick can say its channels are blocked
    miner = risk_miner(tmp_path, campaign, wont_finish=False)
    miner._announce_finish()  # on course
    at(miner, 560)
    miner.skipped = {"c1": "all live channels are blocked"}
    miner._announce_finish()
    assert queued(miner) == []
    miner.skipped = {"c1": "no live channel"}
    miner._announce_finish()
    [(embed, _)] = queued(miner)
    assert embed["description"] == "c1 is at risk: it can no longer finish in time."


def texts(miner):
    return [e["description"] for e, _ in queued(miner)]


def test_a_campaign_with_only_blocked_channels_is_left_out_of_the_schedule_advice(tmp_path):
    c1, c2 = spec("c1", 300, 400), spec("c2", 200, 450)
    miner = risk_miner(tmp_path, c1, c2)
    miner._announce_finish()
    [control] = texts(miner)
    assert control.startswith("c2 ") and "c1" in control  # c1 would hold c2 back
    miner = risk_miner(tmp_path, c1, c2)
    miner.settings.blocked_channels = ["c1"]
    assert [c.id for c in miner.queue()] == ["c2"]
    miner._announce_finish()
    assert texts(miner) == []


def test_a_campaign_with_only_blocked_channels_gets_no_wont_finish(tmp_path):
    slow = spec("slow", 300, 200)
    miner = risk_miner(tmp_path, slow, wont_finish=True)
    miner._announce_finish()
    assert any(t.startswith("slow ") for t in texts(miner))  # the control
    miner = risk_miner(tmp_path, slow, wont_finish=True)
    miner.settings.blocked_channels = ["slow"]
    miner._announce_finish()
    assert texts(miner) == []


def test_a_refused_campaign_with_only_blocked_channels_gets_no_message(tmp_path):
    miner = risk_miner(tmp_path, spec("c1", 60, 600))
    miner.refused = {"c1"}
    miner.settings.blocked_channels = ["c1"]
    miner._announce_finish()
    assert texts(miner) == []  # ignoring a reward would not help: nothing can be watched


@pytest.mark.parametrize(("blocked", "sent"), [([], 1), (["c1"], 0)])
def test_left_course_skips_a_blocked_campaign_that_ranked_drops_silently(tmp_path, blocked, sent):
    campaign = spec("c1", 60, 600, category=None)  # no category: not in ranking.skipped
    miner = risk_miner(tmp_path, campaign, wont_finish=False)
    miner.settings.blocked_channels = blocked
    miner._announce_finish()
    at(miner, 560)
    miner._announce_finish()
    assert miner.ranking().skipped == {}
    assert len(texts(miner)) == sent
