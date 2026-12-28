"""A few channels Kick refuses (403 or 429) must not keep the miner from everything else: a pass
ends at a refusal, and a refused channel is asked again after its cooldown."""

import pytest

from src.kick.http import KickError
from src.kick.models import LiveChannel
from tests.test_stuck_campaign import live, long, on, simulated


REFUSED = ["x1", "x2", "x3"]


def refusing_miner(tmp_path, status, *campaigns, **channels):
    known = {s: on(s) for s in REFUSED} | channels
    miner = simulated(tmp_path, *campaigns, channels=known)
    miner.api.category_live = {7: [LiveChannel(s, 1, "", True) for s in REFUSED]}
    miner.api.channel_errors = {s: KickError(status) for s in REFUSED}
    return miner


@pytest.mark.parametrize("status", [403, 429])
async def test_the_other_channels_of_the_campaign_get_their_turn(tmp_path, status):
    campaign = long("c1", 3000, channels=[*REFUSED, "good"])
    miner = refusing_miner(tmp_path, status, campaign, good=on("good"))
    await live(miner, 24)
    assert miner.earned.get("c1", 0) > 20 * 60


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("own_list", [True, False])
async def test_the_next_campaign_gets_its_turn(tmp_path, own_list, status):
    first = long("c1", ends_in_h=100, channels=REFUSED if own_list else ())
    second = long("c2", 3000, channels=["y"], category=8)
    miner = refusing_miner(tmp_path, status, first, second, y=on("y", 8))
    await live(miner, 24)
    assert miner.earned.get("c2", 0) > 20 * 60


@pytest.mark.parametrize("status", [403, 429])
async def test_the_idle_watch_gets_its_turn(tmp_path, status):
    miner = refusing_miner(tmp_path, status, long("c1", channels=REFUSED), fav=on("fav", 9))
    miner.settings.idle_watch, miner.api.followed_slugs = True, {"fav"}
    idle = []
    await live(miner, 24, lambda hour: idle.append(miner.idle_channel is not None))
    assert sum(idle) > 0.8 * len(idle)


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("own_list", [True, False])
async def test_refusals_spread_over_campaigns_do_not_stop_the_next_one(tmp_path, own_list, status):
    """One refused channel, or one refused search, in each of three campaigns of three games."""
    games = {f"x{i}": 100 + i for i in range(3)}
    first = [
        long(f"c{i}", ends_in_h=100 + i, channels=[slug] if own_list else (), category=game)
        for i, (slug, game) in enumerate(games.items())
    ]
    good = long("good", 3000, channels=["y"], category=8)
    channels = {slug: on(slug, game) for slug, game in games.items()}
    miner = simulated(tmp_path, *first, good, channels=channels | {"y": on("y", 8)})
    miner.api.channel_errors = {slug: KickError(status) for slug in games}
    miner.api.category_errors = {game: KickError(status) for game in games.values()}
    await live(miner, 24)
    assert miner.earned.get("good", 0) > 20 * 60


async def test_refused_channels_are_tried_again_when_kick_stops_refusing(tmp_path):
    campaign = long("c1", 3000, channels=REFUSED)
    miner = refusing_miner(tmp_path, 403, campaign)

    def each(hour):
        if hour >= 5:
            miner.api.channel_errors = {}

    await live(miner, 24, each)
    assert miner.earned.get("c1", 0) > 18 * 60


@pytest.mark.parametrize("status", [403, 429])
async def test_a_shared_channel_refused_once_comes_back(tmp_path, status):
    """x1 and x2 are refused for good; `good` only in the first twenty minutes."""
    first = long("c1", 3000, channels=["x1", "good"])
    second = long("c2", 3000, channels=["x2", "good"])
    miner = simulated(tmp_path, first, second, channels={s: on(s) for s in ("x1", "x2", "good")})

    def each(hour):
        refused = ["x1", "x2"] + (["good"] if hour < 1 / 3 else [])
        miner.api.channel_errors = {s: KickError(status) for s in refused}

    each(0)
    await live(miner, 24, each)
    assert miner.earned.get("c1", 0) > 20 * 60


async def test_a_channel_of_a_list_and_a_category_refused_once_comes_back(tmp_path):
    """The same with one campaign that has a list and one that is found by its game."""
    listed = long("c1", 3000, channels=["x1", "good"])
    by_game = long("c2", 3000, channels=())
    miner = simulated(tmp_path, listed, by_game, channels={s: on(s) for s in ("x1", "x2", "good")})
    miner.api.category_live[7] = [LiveChannel("x2", 9, "", True), LiveChannel("good", 5, "", True)]

    def each(hour):
        refused = ["x1", "x2"] + (["good"] if hour < 1 / 3 else [])
        miner.api.channel_errors = {s: KickError(403) for s in refused}

    each(0)
    await live(miner, 24, each)
    assert miner.earned.get("c1", 0) > 20 * 60
