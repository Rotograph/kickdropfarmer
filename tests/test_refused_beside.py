"""What a refused list must not cost: a channel Kick does not refuse (any more) keeps its own short
rest while the refused channels of another campaign rest together."""

import random

import pytest

from src.kick.http import KickError
from src.selection import REST_TOGETHER, pick_target
from tests.test_miner import NOW
from tests.test_stuck_campaign import live, long, off, on, simulated


OTHERS = [f"x{i}" for i in range(12)]


def beside_a_refused_list(tmp_path, **kw):
    """c1 goes first and has one channel, `good`. c2, of another game, lists twelve channels
    Kick refuses (403) for good."""
    first = long("c1", 3000, ends_in_h=100, channels=["good"])
    second = long("c2", 3000, ends_in_h=200, channels=OTHERS, category=8)
    known = {"good": on("good")} | {s: on(s, 8) for s in OTHERS}
    miner = simulated(tmp_path, first, second, channels=known, **kw)
    miner.api.channel_errors = {s: KickError(403) for s in OTHERS}
    return miner


async def test_a_channel_that_stalled_rests_ten_minutes_not_an_hour(tmp_path):
    """Kick counts nothing on `good` for 25 minutes every three hours: a stall on the websocket,
    one in the browser, then ten minutes of rest. Nothing refuses `good` itself."""

    def credit(cid, slug):
        return slug != "good" or miner.clock[0] % 10800 >= 1500

    miner = beside_a_refused_list(tmp_path, credit=credit)
    rests = []

    def each(hour):
        at = miner.failed.get("good")
        if miner.target is None and at is not None:
            rests.append(miner.clock[0] - at)

    await live(miner, 24, each)
    # eight stalls of 25 minutes and eight rests of 10 leave over 18 hours
    assert miner.earned.get("c1", 0) > 17 * 60, (miner.earned, max(rests, default=0))


async def test_a_channel_refused_once_is_asked_again_after_its_rest(tmp_path):
    """`good` is refused in the first five minutes only."""
    miner = beside_a_refused_list(tmp_path)
    miner.api.channel_errors["good"] = KickError(429)
    started = []

    def each(hour):
        if hour >= 1 / 12:
            miner.api.channel_errors.pop("good", None)
        if miner.target:
            started.append(hour)

    await live(miner, 24, each)
    assert started and started[0] < 0.5, f"first watch after {started[:1]} h"
    assert miner.earned.get("c1", 0) > 23 * 60


async def test_one_refusal_in_five_does_not_cost_a_third_of_the_day(tmp_path):
    """Kick refuses one channel lookup in five at random. c1's only channel takes a break of 20
    minutes every three hours; c2 lists twenty channels that are offline."""
    offline = [f"o{i}" for i in range(20)]
    first = long("c1", 3000, ends_in_h=100, channels=["good"])
    second = long("c2", 3000, ends_in_h=200, channels=offline, category=8)
    earned = []
    for seed in range(10):
        folder = tmp_path / str(seed)
        folder.mkdir()
        known = {s: off(s) for s in offline} | {"good": on("good")}
        miner = simulated(folder, first, second, channels=known)
        rng, real = random.Random(seed), miner.api.channel

        async def channel(slug, rng=rng, real=real):
            if rng.random() < 0.2:
                raise KickError(429)
            return await real(slug)

        def each(hour, miner=miner):
            away = miner.clock[0] > 3600 and miner.clock[0] % 10800 < 1200
            miner.api.channels["good"] = off("good") if away else on("good")

        miner.api.channel = channel
        await live(miner, 24, each)
        earned.append(round(miner.earned.get("c1", 0)))
    # seven breaks of 20 minutes leave 21.7 hours; a rest after one refusal is short
    assert min(earned) > 18 * 60, earned


async def pick(miner, refusals, failed, clock):
    return await pick_target(
        miner.api.source, set(), miner.api, failed, NOW, clock, refusals=refusals
    )


@pytest.mark.parametrize(("ago", "extended"), [(REST_TOGETHER - 1, True), (REST_TOGETHER, False)])
async def test_another_refusal_extends_a_rest_for_half_an_hour_only(tmp_path, ago, extended):
    miner = beside_a_refused_list(tmp_path)
    clock = 10_000.0
    failed, refusals = {"good": clock - 100}, {"good": (clock - ago, 2)}
    with pytest.raises(KickError):
        await pick(miner, refusals, failed, clock)
    assert failed["good"] == (clock if extended else clock - 100)


@pytest.mark.parametrize("own_list", [True, False])
async def test_an_answer_of_kick_ends_the_count_of_refusals(tmp_path, own_list):
    """Refused once, answered, refused once: never twice in a row, so its rest stays short."""
    miner = beside_a_refused_list(tmp_path)
    first = long("c1", 3000, ends_in_h=100, channels=["good"] if own_list else ())
    miner.api.source[0] = first
    failed, refusals = {}, {}
    where = miner.api.channel_errors if own_list else miner.api.category_errors
    key = "good" if own_list else 7

    async def refused(clock):
        with pytest.raises(KickError):
            await pick(miner, refusals, failed, clock)

    where[key] = KickError(429)
    await refused(0.0)
    del where[key]
    miner.api.channels["good"] = off("good")
    await refused(1000.0)  # good or its game is answered, then x0 is refused
    where[key] = KickError(429)
    await refused(2000.0)
    await refused(2100.0)  # x1
    keys = {"good", "list:c1"} if own_list else {"category:7"}
    assert {k: failed[k] for k in keys} == dict.fromkeys(keys, 2000.0)


def test_reload_and_time_forget_the_refusals(tmp_path):
    miner = beside_a_refused_list(tmp_path)
    miner._refusals = {"x0": (miner.monotonic(), 2)}
    miner._prune_state()
    assert "x0" in miner._refusals
    miner.clock[0] += 2 * REST_TOGETHER
    miner._prune_state()
    assert miner._refusals == {}
    miner._refusals = {"x0": (miner.monotonic(), 2)}
    miner.reload()
    assert miner._refusals == {}
