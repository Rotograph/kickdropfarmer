"""Kick answers that are half right: no progress rows, a claim not shown yet, a reward listed
twice, a page instead of JSON for the watched channel."""

import pytest

from src.kick.api import ClaimResult
from src.kick.http import KickError
from src.kick.models import Reward, apply_progress, parse_campaigns
from src.selection import next_reward
from tests.test_discord_risk import URL, queued
from tests.test_miner import FakeAPI, build, camp, running, sponsor, until


def blank_progress(miner, reply):
    """The next reply of the progress route is `reply`; later ones are right again."""
    real = miner.api.progress_raw

    async def raw():
        miner.api.progress_raw = real
        return reply

    miner.api.progress_raw = raw


BLANK = [{"data": []}, {"data": None}, {}, None]
NO_CLAIMED = {"data": [{"id": "c1", "rewards": [{"id": "r", "progress": 1}]}]}


@pytest.mark.parametrize("reply", BLANK)
async def test_one_answer_without_progress_is_no_loss_of_course(tmp_path, reply):
    c1 = camp("c1", ends_in_h=3, rewards=[Reward("r", "Hat", "", 600)])
    miner = build(tmp_path, FakeAPI([c1]))
    miner.settings.discord_url = URL
    miner.api.progress_minutes = {"r": 590 / 600}  # ten minutes to go, three hours left
    await miner._refresh()
    blank_progress(miner, reply)
    await miner._refresh()
    miner._announce_finish()
    assert queued(miner) == []


@pytest.mark.parametrize("reply", [*BLANK, NO_CLAIMED])
async def test_one_answer_without_progress_keeps_what_is_claimed(tmp_path, reply):
    c1 = camp("c1", rewards=[Reward("r", "Hat", "", 60)])
    miner = build(tmp_path, FakeAPI([c1]))
    miner.api.progress_minutes, miner.api.claimed = {"r": 1.0}, {"r"}
    await miner._refresh()
    assert miner.queue() == []
    blank_progress(miner, reply)
    await miner._refresh()
    assert miner.queue() == []  # else the finished campaign is watched again
    await miner._claim()
    assert miner.api.claims == []  # and claimed again


async def test_one_answer_without_progress_asks_for_the_link_once(tmp_path):
    c1 = sponsor("c1", rewards=[Reward("r", "Hat", "", 60), Reward("r2", "Cap", "", 600)])
    miner = build(tmp_path, FakeAPI([c1]))
    miner.settings.discord_url = URL
    miner.api.progress_minutes = {"r": 1.0, "r2": 0.1}
    miner.api.claim_result = ClaimResult(False, message="no", status=400)
    seen = []
    for n in range(4):
        if n == 2:
            blank_progress(miner, {"data": []})
        await miner._refresh()
        await miner._claim()
        seen += queued(miner)
        if n == 2:
            assert miner.queue() == []  # still not linked: watching it is for nothing
        miner.clock[0] += 300
    assert len(seen) == 1, seen


async def test_a_claim_the_next_answer_does_not_show_yet_is_not_sent_again(tmp_path):
    c1 = sponsor("c1", rewards=[Reward("r", "Hat", "", 60), Reward("r2", "Cap", "", 600)])
    miner = build(tmp_path, FakeAPI([c1]))
    miner.settings.discord_url = URL
    miner.settings.discord_events["claimed"] = False
    miner.api.progress_minutes = {"r": 1.0, "r2": 0.1}
    posts = []

    async def claim(campaign, reward):
        posts.append(reward.id)
        ok = len(posts) == 1
        return ClaimResult(True) if ok else ClaimResult(False, message="claimed", status=400)

    miner.api.claim = claim  # Kick took it; its progress route shows it later
    for _ in range(2):
        await miner._refresh()
        await miner._claim()
    assert (posts, queued(miner), [c.id for c in miner.queue()]) == (["r"], [], ["c1"])


async def test_a_claim_not_shown_yet_is_not_sent_again_when_another_one_is(tmp_path):
    hat, cap = Reward("r", "Hat", "", 60), Reward("r2", "Cap", "", 60)
    c1 = sponsor("c1", rewards=[hat, cap, Reward("r3", "Bag", "", 600)])
    miner = build(tmp_path, FakeAPI([c1]))
    miner.api.progress_minutes = {"r": 1.0, "r2": 1.0, "r3": 0.1}
    posts = []

    async def claim(campaign, reward):
        posts.append(reward.id)
        return ClaimResult(True)

    miner.api.claim = claim
    await miner._refresh()
    await miner._claim()
    miner.api.claimed = {"r2"}  # the hat's claim is not in this answer yet
    await miner._refresh()
    await miner._claim()
    miner.clock[0] += 60
    assert miner.reload() == 0  # nor after the owner's Reload, which ends every other wait
    await miner._refresh()
    await miner._claim()
    assert posts == ["r", "r2"]
    miner.clock[0] += 300
    await miner._claim()
    assert posts == ["r", "r2", "r"]  # still not shown: once more


def test_a_reward_listed_twice_is_one_reward():
    row = {"id": "r", "name": "Hat", "required_units": 60}
    campaigns = parse_campaigns({"data": [{"id": "x", "status": "active", "rewards": [row, row]}]})
    done = {"id": "r", "progress": 1, "claimed": True}
    apply_progress(campaigns, {"data": [{"id": "x", "rewards": [done]}]})
    assert next_reward(campaigns[0]) is None  # else it is watched for a claimed reward for ever


async def test_a_page_instead_of_json_for_the_watched_channel_keeps_the_watch(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.poll_every = 60
    async with running(miner):
        await until(lambda: miner.viewers and miner.viewers[0].started)
        miner.api.channel_errors["a"] = KickError(200)
        calls = miner.api.campaign_calls
        await until(lambda: miner.api.campaign_calls >= calls + 3)
        assert not miner.viewers[0].cancelled


async def test_link_message_once_when_one_list_lacks_the_campaign(tmp_path):
    c1 = sponsor("c1", rewards=[Reward("r", "Hat", "", 60), Reward("r2", "Cap", "", 600)])
    other = camp("c2", channels=("b",))
    miner = build(tmp_path, FakeAPI([c1, other]))
    miner.settings.discord_url = URL
    miner.api.progress_minutes = {"r": 1.0, "r2": 0.1}
    miner.api.claim_result = ClaimResult(False, message="no", status=400)
    seen = []
    for n in range(4):
        miner.api.source = [other] if n == 2 else [c1, other]
        await miner._refresh()
        await miner._claim()
        seen += queued(miner)
        miner.clock[0] += 300
    assert len(seen) == 1, seen
