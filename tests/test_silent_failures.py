"""Two failures that lost drops without a word: a claim that keeps failing, and a campaign
list that is empty or unreadable."""

import asyncio
import json
import logging
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from src.kick import models
from src.kick.api import ClaimResult, KickAPI
from src.kick.http import AuthError, KickError
from src.kick.models import Reward, parse_campaigns
from tests.test_discord_risk import URL, queued
from tests.test_kick_api import FakeHTTP
from tests.test_kick_api import campaign as api_campaign
from tests.test_miner import NOW, FakeAPI, build, camp, frozen_clock, sponsor


CLAIM_URL = "https://web.kick.com/api/v1/drops/claim"


def done(cid, *names):
    """Rewards Kick has counted in full and that still wait for their claim."""
    return [Reward(f"{cid}-{n}", n, "", 60, 1.0) for n in names or ("Hat",)]


def stuck(cid="c1", *names, **kw):
    return camp(cid, rewards=done(cid, *names), **kw)


def answer(status=500, **kw):
    return ClaimResult(False, message="SECRET BODY", status=status, **kw)


def claim_miner(tmp_path, *campaigns, result=None):
    miner = build(tmp_path, FakeAPI(list(campaigns)))
    miner.settings.discord_url = URL
    frozen_clock(miner)
    miner.api.claim_result = result or answer()
    reset(miner)
    return miner


def reset(miner):
    miner.campaigns = [
        replace(c, rewards=[replace(r) for r in c.rewards]) for c in miner.api.source
    ]


async def attempt(miner, *times):
    for seconds in times:
        miner.clock[0] = seconds
        await miner._claim()


async def passes(miner, stop, before=lambda seconds: None, start=0):
    """The loop's own order every refresh_every, so the miner's back-off picks the tries."""
    for seconds in range(start, stop, 300):
        miner.clock[0] = seconds
        before(seconds)
        await miner._refresh()
        await miner._claim()
        miner._warn_at_risk(miner.ranking())


def messages(miner):
    return [embed["description"] for embed, _ in queued(miner) if "description" in embed]


# --- a reward that is earned but cannot be claimed ---


@pytest.mark.parametrize(
    ("status", "words"),
    [
        (500, "HTTP 500"),
        (0, "network error"),
        (403, "HTTP 403"),
        (429, "HTTP 429"),
        (200, "a reply the miner cannot read"),
    ],
)
async def test_a_claim_stuck_for_an_hour_is_reported_once(tmp_path, status, words):
    miner = claim_miner(tmp_path, stuck(), result=answer(status))
    await attempt(miner, 0, 1800)
    assert messages(miner) == []
    await attempt(miner, 3600)
    [(embed, plain)] = queued(miner)
    assert embed["title"] == "Campaign at risk"
    assert embed["description"] == (
        f"c1 is at risk: the reward Hat is earned but has not been claimed for over an hour "
        f"(Kick: {words}). You can claim it by hand on kick.com."
    )
    assert "SECRET" not in str(embed) + plain
    assert f"{miner.campaigns[0].ends_at:%Y-%m-%d %H:%M} UTC" in plain
    await attempt(miner, 9000)
    await attempt(miner, 90000)
    assert messages(miner) == []


async def test_no_message_before_the_hour_is_over(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    for seconds in (100, 1900, 3699):
        await attempt(miner, seconds)
    assert messages(miner) == []
    await attempt(miner, 3700)
    assert len(messages(miner)) == 1


async def test_an_unknown_reply_to_a_claim_carries_its_2xx_status():
    result = await KickAPI(FakeHTTP({CLAIM_URL: {"message": "Done"}})).claim(
        api_campaign(), api_campaign().rewards[0]
    )
    assert (result.ok, result.status) == (False, 200)


@pytest.mark.parametrize("status", [409, 400])
async def test_the_only_tier_without_an_end_date_is_reported(tmp_path, status):
    campaign = stuck()
    campaign.ends_at = None
    miner = claim_miner(tmp_path, campaign, result=answer(status))
    await attempt(miner, 0, 1800)
    miner._warn_at_risk(miner.ranking())  # says nothing: nothing is left to watch
    assert messages(miner) == []
    await attempt(miner, 3600)
    [(embed, plain)] = queued(miner)
    assert f"HTTP {status}" in embed["description"]
    assert "Ends" not in [f["name"] for f in embed["fields"]] and "UTC" not in plain


@pytest.mark.parametrize("status", [409, 500])
async def test_an_ended_campaign_is_not_reported(tmp_path, status):
    miner = claim_miner(tmp_path, stuck(status="expired"), result=answer(status))
    for seconds in (0, 3600, 7200, 90000):
        await attempt(miner, seconds)
    assert messages(miner) == []


async def test_a_refusal_for_good_of_a_claim_that_failed_before_the_end_is_reported(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    await attempt(miner, 0)  # one failed try while it ran
    miner.campaigns[0].status = "expired"
    miner.api.claim_result = answer(409)
    await attempt(miner, 600)  # final: never asked again
    assert messages(miner) == []
    await attempt(miner, 3600)
    [text] = messages(miner)
    assert "HTTP 409" in text
    await attempt(miner, 9000, 90000)
    assert messages(miner) == []


@pytest.mark.parametrize(
    "result", [answer(400, connect_url="https://link.example"), answer(400)], ids=["url", "400"]
)
async def test_a_requested_account_link_is_needs_link_only(tmp_path, result):
    miner = claim_miner(tmp_path, sponsor("c1", rewards=done("c1")), result=result)
    await attempt(miner, 0, 1800, 3600)
    miner.api.claim_result = answer(500)  # the link page is still open
    await attempt(miner, 9000, 9100, 9200)
    [text] = messages(miner)
    assert "link your Acme account" in text


@pytest.mark.parametrize("state", ["unlinked", "owner_unlinked"])
async def test_a_sponsor_marked_unlinked_is_not_reported(tmp_path, state):
    miner = claim_miner(tmp_path, sponsor("c1", rewards=done("c1")))
    miner.settings.link_state["org1"] = state
    await attempt(miner, 0, 1800, 3600)
    assert messages(miner) == []


@pytest.mark.parametrize("status", [409, 500])
async def test_one_message_for_a_campaign_with_several_stuck_rewards(tmp_path, status):
    miner = claim_miner(tmp_path, stuck("c1", "Hat", "Cape", "Mug"), result=answer(status))
    for seconds in range(0, 30000, 600):
        await attempt(miner, seconds)
    assert len(messages(miner)) == 1


def half_done(cid="c1"):
    """One reward waiting for its claim and one still to watch, so the queue keeps the campaign."""
    return camp(cid, rewards=[*done(cid), Reward(f"{cid}-next", "Next", "", 120)])


async def test_no_second_message_after_the_refused_one(tmp_path):
    miner = claim_miner(tmp_path, half_done(), result=answer(409))
    await attempt(miner, 0)
    miner._warn_at_risk(miner.ranking())
    [first] = messages(miner)
    assert "Kick refused its claim" in first
    await attempt(miner, 3600)
    await attempt(miner, 9000)
    assert messages(miner) == []


async def test_no_refused_message_after_this_one(tmp_path):
    miner = claim_miner(tmp_path, half_done())
    await attempt(miner, 0, 1800, 3600)
    [first] = messages(miner)
    assert "claim it by hand" in first
    miner.api.claim_result = answer(409)
    await attempt(miner, 9000)
    assert miner.refused == {"c1"}
    miner._warn_at_risk(miner.ranking())
    assert messages(miner) == []


async def test_another_at_risk_already_queued_does_not_swallow_it(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    miner.discord.notify("at_risk", "something else", "c1")
    await attempt(miner, 0, 1800, 3600)
    assert len(messages(miner)) == 2


async def test_a_message_that_could_not_be_queued_is_tried_again(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    miner.settings.discord_url = ""
    await attempt(miner, 0, 1800, 3600)
    miner.settings.discord_url = URL
    await attempt(miner, 3700)
    assert len(messages(miner)) == 1


async def test_a_claim_that_succeeds_forgets_the_tries(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    await attempt(miner, 0, 100, 200)
    miner.api.claim_result = None  # the claim works
    await attempt(miner, 1000)
    reset(miner)
    miner.api.claim_result = answer()
    await attempt(miner, 1100, 1200, 3600)
    assert messages(miner) == []


async def test_a_reward_kick_reports_as_claimed_forgets_the_tries(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    await attempt(miner, 0, 100, 200)
    miner.api.claimed = {"c1-Hat"}
    await miner._refresh()
    await attempt(miner, 1000)
    miner.api.claimed = set()
    await miner._refresh()
    reset(miner)
    await attempt(miner, 1100, 1200, 3600)
    assert messages(miner) == []


async def test_a_sign_out_forgets_the_tries(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    await attempt(miner, 0, 100, 200)
    await miner.logout()
    reset(miner)
    await attempt(miner, 3600, 3700, 3800)
    assert messages(miner) == []


async def test_a_manual_reload_keeps_the_tries(tmp_path):
    miner = claim_miner(tmp_path, stuck(), result=answer(403))
    await attempt(miner, 0, 1800)
    miner.reload()
    await attempt(miner, 3600)
    assert len(messages(miner)) == 1


async def test_the_clock_goes_with_a_campaign_gone_for_a_day(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    await attempt(miner, 0)
    miner._prune_state()
    miner.campaigns = []
    miner.clock[0] = 86400
    miner._prune_state()
    assert miner._claim_since == {}


async def test_an_ignored_reward_forgets_the_clock(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    await attempt(miner, 0)
    miner.settings.ignored_rewards = ["Hat"]
    await attempt(miner, 100)
    assert miner._claim_since == {}


def earned_later(cid, *names):
    return camp(cid, rewards=[Reward(f"{cid}-{n}", n, "", 60) for n in names])


async def test_a_normal_night_sends_neither_message(tmp_path):
    sources = earned_later("c1", "Hat", "Mug"), earned_later("c2", "Cape")
    miner = claim_miner(tmp_path, *sources)
    miner.api.claim_result = None
    works, mug_tries = miner.api.claim, []

    async def claim(campaign, reward):
        if campaign.id == "c2":
            return answer(500)  # only ever tried after its end
        if reward.name == "Mug" and len(mug_tries) < 3:
            mug_tries.append(reward)
            return answer(500)  # a hiccup of Kick: three tries in half an hour
        return await works(campaign, reward)

    miner.api.claim = claim
    earned = {7200: "c1-Hat", 14400: "c1-Mug", 21600: "c2-Cape"}
    for seconds in range(0, 43200, 600):
        miner.clock[0] = seconds
        if reward_id := earned.get(seconds):
            miner.api.progress_minutes[reward_id] = 1.0
        if seconds == 21600:
            miner.api.source[1].status = "expired"  # c2 ends during the night
        miner._check_kick_trouble()
        await miner._refresh()
        await miner._claim()
        miner._warn_at_risk(miner.ranking())
    assert len(mug_tries) == 3 and miner.api.claimed == {"c1-Hat", "c1-Mug"}
    events = {embed["title"] for embed, _ in queued(miner)}
    assert not events & {"Campaign at risk", "Kick trouble"}


# --- one message per problem ---


def tiers(cid="c1"):
    """Hat waits for its claim, Cape and Next are still to watch."""
    rest = [Reward(f"{cid}-Cape", "Cape", "", 120), Reward(f"{cid}-Next", "Next", "", 240)]
    return camp(cid, rewards=[*done(cid), *rest])


async def step(miner, seconds):
    miner.clock[0] = seconds
    await miner._claim()
    miner._warn_at_risk(miner.ranking())


async def test_a_solved_refusal_does_not_silence_a_later_stuck_reward(tmp_path):
    miner = claim_miner(tmp_path, tiers(), result=answer(409))
    await step(miner, 0)
    [first] = messages(miner)
    assert "Kick refused its claim" in first
    miner.api.claim_result = None  # the retry after the back-off works
    await step(miner, 400)
    miner.campaigns[0].rewards[1].progress = 1.0
    miner.api.claim_result = answer(500)
    for seconds in range(200000, 210000, 600):
        await step(miner, seconds)
    [second] = messages(miner)
    assert "the reward Cape is earned" in second


async def test_a_solved_stuck_claim_does_not_silence_a_later_refusal(tmp_path):
    miner = claim_miner(tmp_path, tiers())
    await step(miner, 0)
    await step(miner, 1800)
    await step(miner, 3600)
    assert len(messages(miner)) == 1
    miner.api.claim_result = None
    await step(miner, 7200)
    miner.campaigns[0].rewards[1].progress = 1.0
    miner.api.claim_result = answer(409)
    for seconds in (90000, 94000, 100000):
        await step(miner, seconds)
    [second] = messages(miner)
    assert "Kick refused its claim" in second


def two_stuck(tmp_path, result):
    campaign = camp("c1", rewards=[*done("c1", "Hat", "Cape"), Reward("c1-n", "Next", "", 240)])
    return claim_miner(tmp_path, campaign, result=result)


@pytest.mark.parametrize("how", ["claimed", "ignored"])
async def test_the_campaign_may_report_again_once_the_reported_reward_is_gone(tmp_path, how):
    miner = two_stuck(tmp_path, answer(500))
    await step(miner, 0)
    await step(miner, 1800)
    await step(miner, 3600)
    [first] = messages(miner)
    assert "the reward Hat is earned" in first
    if how == "claimed":
        miner.api.claimed = {"c1-Hat"}  # by hand on kick.com
    else:
        miner.settings.ignored_rewards = ["Hat"]
    miner.api.progress_minutes = {"c1-Hat": 1.0, "c1-Cape": 1.0}
    miner.clock[0] = 3900
    await miner._refresh()
    await step(miner, 4200)
    assert list(miner._claim_since) == [("c1", "c1-Cape")]
    [second] = messages(miner)
    assert "the reward Cape is earned" in second


async def test_another_reward_claimed_keeps_the_reported_one_quiet(tmp_path):
    miner = two_stuck(tmp_path, answer(500))
    await step(miner, 0)
    await step(miner, 1800)
    await step(miner, 3600)
    assert len(messages(miner)) == 1
    miner.api.claim_result = None

    async def only_cape(campaign, reward):
        return ClaimResult(True) if reward.name == "Cape" else answer(409)

    miner.api.claim = only_cape
    for seconds in (4200, 9000, 12000):
        await step(miner, seconds)
    assert messages(miner) == []


# --- the hour is judged after every claim pass ---


@pytest.mark.parametrize("status", [403, 429, 409])
async def test_the_refusal_back_off_does_not_delay_the_message(tmp_path, status):
    """Tries at 0, 5, 20 and 50 minutes, the next at 110: the hour is judged without one."""
    miner = claim_miner(tmp_path, stuck(), result=answer(status))
    await passes(miner, 3600)
    assert messages(miner) == []
    await passes(miner, 3900, start=3600)
    [text] = messages(miner)
    assert f"HTTP {status}" in text


@pytest.mark.parametrize("glitch", ["partial list", "empty progress"])
async def test_one_bad_answer_does_not_restart_the_hour(tmp_path, glitch):
    miner = claim_miner(tmp_path, stuck(), camp("c2"))
    full = miner.api.source

    def bad_once(seconds):
        miner.api.source = full[1:] if seconds == 3300 and glitch == "partial list" else full
        zeroed = seconds == 3300 and glitch == "empty progress"
        miner.api.progress_minutes = {"c1-Hat": 0.0} if zeroed else {}

    await passes(miner, 3900, bad_once)
    assert len(messages(miner)) == 1


async def test_two_failed_tries_around_an_outage_are_not_reported(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    miner.api.claim_result = None
    works, tries = miner.api.claim, []

    async def claim(campaign, reward):
        tries.append(miner.clock[0])
        return answer(503) if len(tries) <= 2 else await works(campaign, reward)

    miner.api.claim = claim
    await attempt(miner, 0, 5400, 5700)
    assert tries == [0, 5400, 5700] and messages(miner) == []


async def test_a_switched_off_campaign_is_not_reported(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    miner.settings.disabled_campaigns = ["c1"]
    await passes(miner, 7500)
    assert messages(miner) == []
    miner.settings.disabled_campaigns = []
    await passes(miner, 7800, start=7500)
    assert len(messages(miner)) == 1


@pytest.mark.parametrize("how", ["stop", "pause"])
async def test_a_stop_or_pause_restarts_the_claim_clock(tmp_path, how):
    miner = claim_miner(tmp_path, stuck())
    await attempt(miner, 0, 100, 200)
    if how == "stop":
        miner.stop()
    else:
        miner.pause(NOW + timedelta(hours=1))
    hold = asyncio.create_task(miner._hold())
    await asyncio.sleep(0.01)
    assert miner.state in ("stopped", "paused")
    miner.start()
    assert await hold
    await attempt(miner, 3600, 5400, 7199)
    assert messages(miner) == []
    await attempt(miner, 7200)
    assert len(messages(miner)) == 1


async def test_a_refusal_that_ends_the_pass_still_gets_every_campaign_judged(tmp_path):
    miner = claim_miner(tmp_path, stuck("c1"), stuck("c2"), result=answer(403))
    await passes(miner, 86400)
    assert sorted(text.split()[0] for text in messages(miner)) == ["c1", "c2"]


async def test_the_hour_is_judged_when_a_pass_ends_in_an_error(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    await attempt(miner, 0, 100, 200)
    miner.api.claim_auth_error = True
    with pytest.raises(AuthError):
        await attempt(miner, 3600)
    assert len(messages(miner)) == 1


async def test_a_pause_after_the_message_does_not_repeat_it(tmp_path):
    miner = claim_miner(tmp_path, stuck())
    await attempt(miner, 0, 1800, 3600)
    assert len(messages(miner)) == 1
    miner.stop()
    hold = asyncio.create_task(miner._hold())
    await asyncio.sleep(0.01)
    miner.start()
    assert await hold
    await attempt(miner, 4000, 5000, 9000)
    assert messages(miner) == []


# --- a campaign that ends while its claim fails ---


@pytest.mark.parametrize("status", [0, 403, 500])
async def test_a_claim_failing_through_the_end_of_its_campaign_is_reported(tmp_path, status):
    miner = claim_miner(tmp_path, stuck(), result=answer(status))
    await attempt(miner, 0)
    miner.campaigns[0].status = "expired"
    await attempt(miner, 1800, 5400, 9300)  # the expired retry, plus a refresh
    assert len(messages(miner)) == 1


# --- the marker of a sent message ---


async def test_a_reward_kick_drops_does_not_silence_its_campaign(tmp_path):
    miner = two_stuck(tmp_path, answer(500))
    await passes(miner, 3900)
    [first] = messages(miner)
    assert "Hat" in first
    miner.api.source[0].rewards.pop(0)  # Kick drops the Hat tier from the campaign
    await passes(miner, 4500, start=3900)
    [second] = messages(miner)
    assert "Cape" in second


async def test_a_refused_message_with_no_failed_try_on_record_marks_no_reward(tmp_path):
    miner = claim_miner(tmp_path, tiers(), result=answer(409))
    miner.settings.discord_url = ""
    await step(miner, 0)
    miner.settings.discord_url = URL
    miner._claim_since.clear()  # a pause
    miner._clear_blocks()  # and a manual reload
    miner._warn_at_risk(miner.ranking())
    [first] = messages(miner)
    assert "Kick refused its claim" in first
    miner.api.claim_result = None
    await step(miner, 200)
    miner.campaigns[0].rewards[1].progress = 1.0
    miner.api.claim_result = answer(500)
    for seconds in (10000, 11800, 13600):
        await step(miner, seconds)
    [second] = messages(miner)
    assert "the reward Cape is earned" in second


async def test_a_refused_message_after_a_reload_does_not_stick(tmp_path):
    miner = claim_miner(tmp_path, tiers(), result=answer(409))
    miner.settings.discord_url = ""
    await step(miner, 0)  # refused, nothing to send it with
    miner.settings.discord_url = URL
    miner._clear_blocks()  # a manual reload
    miner.api.claim_result = answer(500)
    await step(miner, 100)
    [first] = messages(miner)
    assert "Kick refused its claim" in first
    miner.api.claim_result = None
    await step(miner, 200)  # Hat is claimed: that message is over
    miner.campaigns[0].rewards[1].progress = 1.0
    miner.api.claim_result = answer(500)
    for seconds in (10000, 11800, 13600):
        await step(miner, seconds)
    [second] = messages(miner)
    assert "the reward Cape is earned" in second


# --- account links ---


async def test_a_link_url_in_the_answer_alone_is_needs_link_only(tmp_path):
    """No link page in Kick's list: only `connect_url` says a link was asked."""
    miner = claim_miner(tmp_path, stuck(), result=answer(400, connect_url="https://link.example"))
    await attempt(miner, 0, 1800, 3600)
    [text] = messages(miner)
    assert "account to claim" in text


async def test_a_campaign_without_a_link_page_ignores_the_sponsor_state(tmp_path):
    campaign = sponsor("c1", rewards=done("c1"))
    campaign.link_url = ""
    miner = claim_miner(tmp_path, campaign)
    miner.settings.link_state["org1"] = "unlinked"
    await attempt(miner, 0, 1800, 3600)
    assert len(messages(miner)) == 1


# --- the advice is followed, Kick drops a tier, a pause ---


def two_and_next(cid="c1"):
    """Hat and Cape wait for their claim, Next is still to watch: the campaign stays queued."""
    return camp(cid, rewards=[*done(cid, "Hat", "Cape"), Reward(f"{cid}-n", "Next", "", 240)])


async def rounds(miner, start, stop):
    """The loop's own order: refresh, claim, the pick's at-risk check."""
    for seconds in range(start, stop, 300):
        miner.clock[0] = seconds
        await miner._refresh()
        await miner._claim()
        miner._warn_at_risk(miner.ranking())


@pytest.mark.parametrize("how", ["ignored", "dropped by Kick"])
@pytest.mark.parametrize("cape", [409, 500])
async def test_a_solved_refused_reward_repeats_nothing(tmp_path, how, cape):
    miner = claim_miner(tmp_path, two_and_next(), result=answer(409))
    await rounds(miner, 0, 900)
    (first,) = messages(miner)
    assert "Kick refused its claim" in first
    if how == "ignored":
        miner.settings.ignored_rewards = ["Hat"]  # what that message advises
    else:
        miner.api.source[0].rewards.pop(0)
    miner.api.claim_result = answer(cape)
    await rounds(miner, 900, 6900)
    assert len(messages(miner)) <= 1  # Cape may be reported, once


async def test_ignoring_the_only_refused_reward_sends_nothing_more(tmp_path):
    campaign = camp("c1", rewards=[*done("c1"), Reward("c1-n", "Next", "", 240)])
    miner = claim_miner(tmp_path, campaign, result=answer(409))
    await rounds(miner, 0, 600)
    assert len(messages(miner)) == 1
    miner.set_ignored(["Hat"])  # the woken pass reuses the fresh list, so no refresh clears it
    for seconds in (610, 730, 850):
        miner.clock[0] = seconds
        await miner._claim(retry_unlinked=False)
        miner._warn_at_risk(miner.ranking())
    assert messages(miner) == [] and not miner.refused


@pytest.mark.parametrize("status", [500, 409])
async def test_a_pause_after_the_end_does_not_silence_a_claim_that_failed_before_it(
    tmp_path, status
):
    miner = claim_miner(tmp_path, camp("c1", rewards=done("c1")))
    await attempt(miner, 0, 300, 600)
    miner.campaigns[0].status = "expired"
    miner.api.claim_result = answer(status)
    await attempt(miner, 900)
    miner.pause(NOW + timedelta(minutes=5))
    hold = asyncio.create_task(miner._hold())
    await asyncio.sleep(0.01)
    assert miner.state == "paused"
    miner.start()
    assert await hold
    await attempt(miner, 1200, 4800, 8400, 12000, 15600, 90000)
    assert len(messages(miner)) == 1


@pytest.mark.parametrize(
    ("status", "words"), [(409, "Kick refused its claim"), (500, "claim it by hand")]
)
async def test_two_lists_without_rewards_repeat_no_claim_message(tmp_path, status, words):
    miner = claim_miner(tmp_path, two_and_next(), result=answer(status))
    full = miner.api.source
    await rounds(miner, 0, 4500)
    miner.api.source = [replace(c, rewards=[]) for c in full]  # unreadable, not solved
    await rounds(miner, 4500, 5100)
    miner.api.source = full
    await rounds(miner, 5100, 15000)
    assert [words in text for text in messages(miner)] == [True]


# --- an empty or unreadable campaign list ---


def renamed(**change):
    """The list as parsed when Kick renames one field."""
    campaign = camp("c1")
    if "required_units" in change:
        campaign.rewards = [replace(r, **change) for r in campaign.rewards]
        return [campaign]
    return [replace(campaign, **change)]


BROKEN = {
    "empty": [],
    "status": renamed(status="unknown"),
    "rewards": renamed(rewards=[]),
    "required_units": renamed(required_units=0),
    "category": renamed(category_id=None),
}


def list_miner(tmp_path, campaigns):
    miner = build(tmp_path, FakeAPI(campaigns))
    miner.settings.discord_url = URL
    frozen_clock(miner)
    return miner


def trouble(miner):
    return [e["description"] for e, _ in queued(miner) if e["title"] == "Kick trouble"]


async def refresh(miner, seconds):
    miner.clock[0] = seconds
    await miner._refresh()
    miner._check_kick_trouble()


@pytest.mark.parametrize("broken", BROKEN.values(), ids=BROKEN)
async def test_an_unusable_list_raises_kick_trouble_after_30_min(tmp_path, broken):
    miner = list_miner(tmp_path, broken)
    miner._check_kick_trouble()  # mining is active from here
    await refresh(miner, 0)
    await refresh(miner, 1799)
    assert trouble(miner) == []
    assert miner.last_refresh == NOW
    await refresh(miner, 1800)
    await refresh(miner, 2400)  # sent once
    [text] = trouble(miner)
    assert text == (
        "Kick's campaign list is empty or unreadable: no usable one for 30 minutes. "
        "Mining continues to retry."
    )


@pytest.mark.parametrize(
    "campaigns",
    [
        [camp("c1")],
        [camp("c1", status="expired")],
        # each field from a different campaign is enough
        [*renamed(status="unknown"), *renamed(category_id=None, rewards=[])],
    ],
    ids=["active", "only ended", "spread"],
)
async def test_a_usable_list_stays_quiet(tmp_path, campaigns, caplog):
    miner = list_miner(tmp_path, campaigns)
    miner._check_kick_trouble()
    for seconds in (0, 1800, 3600):
        await refresh(miner, seconds)
    assert trouble(miner) == [] and "unreadable" not in caplog.text


async def test_the_recorded_campaign_list_is_usable(tmp_path):
    fixture = json.loads((Path(__file__).parent / "fixtures" / "campaigns.json").read_text("utf-8"))
    assert models.usable_list(parse_campaigns(fixture))


async def test_a_usable_list_ends_the_trouble(tmp_path):
    miner = list_miner(tmp_path, [])
    miner._check_kick_trouble()
    await refresh(miner, 1800)
    miner.api.source = [camp("c1")]
    await refresh(miner, 2000)
    assert trouble(miner) == []  # it still waited for Discord: withdrawn
    miner.api.source = []
    miner._empty_answers = 99  # past the kept-list grace
    await refresh(miner, 3799)
    assert trouble(miner) == []
    await refresh(miner, 3800)
    assert len(trouble(miner)) == 1


async def test_the_kept_list_passes_do_not_reset_the_clock(tmp_path):
    miner = list_miner(tmp_path, [camp("c1")])
    miner._check_kick_trouble()
    await refresh(miner, 0)
    miner.api.source = []
    await refresh(miner, 1000)
    await refresh(miner, 1700)
    assert [c.id for c in miner.campaigns] == ["c1"]  # the old list is kept
    await refresh(miner, 1800)
    assert len(trouble(miner)) == 1


async def test_a_refresh_that_fails_after_an_empty_list_blames_no_list(tmp_path):
    miner = list_miner(tmp_path, [])
    miner._check_kick_trouble()
    await refresh(miner, 0)
    miner.api.campaigns_error = True
    with pytest.raises(KickError):
        await miner._refresh()
    miner.clock[0] = 1800
    miner._check_kick_trouble()
    [text] = trouble(miner)
    assert text.startswith("No successful Kick refresh for 30 minutes.")


async def test_one_warning_each_time_the_list_turns_unusable(tmp_path, caplog):
    miner = list_miner(tmp_path, BROKEN["status"])

    def warnings():
        return sum(
            r.levelno == logging.WARNING and "unreadable" in r.getMessage() for r in caplog.records
        )

    for seconds in (0, 300, 600):
        await refresh(miner, seconds)
    assert warnings() == 1
    miner.api.source = [camp("c1")]
    await refresh(miner, 900)
    miner.api.source = BROKEN["status"]
    await refresh(miner, 1200)
    await refresh(miner, 1500)
    assert warnings() == 2
