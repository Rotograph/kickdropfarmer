"""One 403 that lasts is one Kick trouble message, also when the passes between two tries of the
refused channel go well."""

from datetime import timedelta

import pytest

from src.kick.http import KickError
from src.kick.models import LiveChannel
from tests.test_stuck_campaign import live, long, off, on, simulated


def trouble(miner):
    return [int(hour) for hour, event, _ in miner.said if event == "kick_trouble"]


async def test_one_refused_channel_is_one_message_while_another_campaign_earns(tmp_path):
    campaigns = long("c1", channels=["x"]), long("c2", 3000, channels=["y"])
    miner = simulated(tmp_path, *campaigns, channels={"x": on("x"), "y": on("y")})
    miner.api.channel_errors["x"] = KickError(403)
    await live(miner, 24)
    assert miner.earned["c2"] > 23 * 60
    assert trouble(miner) == [0]


async def test_a_refused_category_search_is_one_message(tmp_path):
    miner = simulated(tmp_path, long("c1", channels=()))
    miner.api.category_errors[7] = KickError(403)
    await live(miner, 24)
    assert trouble(miner) == [0]


@pytest.mark.parametrize("own", [True, False])
async def test_a_403_after_an_answer_is_told_again(tmp_path, own):
    miner = simulated(tmp_path, long("c1", channels=["x"] if own else ()), channels={"x": off("x")})
    miner.api.category_live = {7: [LiveChannel("x", 1, "", True)]}

    def each(hour):
        miner.api.channel_errors = {} if 2 <= hour < 4 else {"x": KickError(403)}

    each(0)
    await live(miner, 8, each)
    assert trouble(miner) == [0, 4]


async def test_a_campaign_list_refused_now_and_then_is_one_message(tmp_path):
    miner = simulated(tmp_path, long("c1", 3000, channels=["x"]), channels={"x": on("x")})
    plain, reads = miner.api.campaigns, []

    async def campaigns():
        reads.append(1)
        if len(reads) % 3 == 0:
            raise KickError(403)
        return await plain()

    miner.api.campaigns = campaigns
    await live(miner, 24)
    assert miner.earned["c1"] > 23 * 60
    assert trouble(miner) == [0]


@pytest.mark.parametrize("held", ["pause", "stop"])
async def test_a_403_hours_after_the_last_one_is_told_when_a_pause_lay_between(tmp_path, held):
    """403 for twenty minutes, then good passes, then eight hours of pause or stop. The 403 that
    is there at the resume comes over eight hours after the last one."""
    miner = simulated(tmp_path, long("c1", channels=["x"]), channels={"x": off("x")})
    done = []

    def each(hour):
        miner.api.channel_errors = {} if 0.3 <= hour < 0.45 else {"x": KickError(403)}
        if hour >= 0.45 and not done:
            done.append(hour)
            if held == "pause":
                miner.pause(miner.now() + timedelta(hours=8))
            else:
                miner.stop()
        if held == "stop" and done and hour >= done[0] + 8 and len(done) == 1:
            done.append(hour)
            miner.start()

    each(0)
    await live(miner, 14, each)
    assert len(done) >= 1
    told = trouble(miner)
    assert told[0] == 0 and len(told) == 2 and told[1] >= 8, told
