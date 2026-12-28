"""A channel that earned nothing for a campaign while another one did goes last there for a while,
and is never out of reach for longer than the flat cooldown."""

import pytest

from src.kick.models import ChannelInfo, Reward
from src.miner import STALLED_LAST
from src.selection import FAILED_COOLDOWN, Target, pick_target
from tests.test_miner import FakeAPI, build, camp, frozen_clock
from tests.test_selection import NOW, CountingAPI, cur, live
from tests.test_selection import camp as plain


async def picked(campaigns, api, stalled, **kw):
    target = await pick_target(campaigns, set(), api, {}, NOW, 0, stalled=stalled, **kw)
    return target and (target.campaign.id, target.channel.slug)


def three(**changed):
    return CountingAPI({**{s: live(s) for s in "abf"}, **changed}, list("abf"))


async def test_a_followed_channel_that_stalled_goes_after_all_others():
    c = plain("x")
    assert await picked([c], three(), set(), followed={"F"}) == ("x", "f")
    assert await picked([c], three(), {("x", "f")}, followed={"F"}) == ("x", "a")
    listed = plain("x", channels=["F", "a"])
    api = three(F=live("F"))
    assert await picked([listed], api, {("x", "f")}, followed={"f"}) == ("x", "a")


async def test_the_only_live_channel_is_still_watched_after_a_stall():
    off = ChannelInfo("o", 1, None, False, [])
    api = CountingAPI({"a": live("a"), "o": off})
    assert await picked([plain("x", channels="ao")], api, {("x", "a")}) == ("x", "a")


async def test_channels_that_all_stalled_keep_their_order():
    stalled = {("x", s) for s in "abf"}
    assert await picked([plain("x")], three(), stalled, followed={"f"}) == ("x", "f")


@pytest.mark.parametrize("stalled_for", ["x", "y", "gone"])
async def test_a_stalled_follow_is_no_reason_to_leave_another_channel(stalled_for):
    first, second = plain("x", 5, channels="a"), plain("y", 48, channels="f")
    for follows in ({"f"}, {"f", "b"}):  # b, another follow, keeps the scan going
        kw = {"followed": follows}
        api = three(b=ChannelInfo("b", 1, None, False, []))
        assert await picked([first, second], api, set(), **kw) == ("y", "f")
        assert await picked([first, second], api, {(stalled_for, "f")}, **kw) == ("x", "a")


async def test_a_stall_leaves_the_channel_its_place_in_another_campaign():
    first, second = plain("x", 5), plain("y", 48)
    api = three(b=ChannelInfo("b", 1, None, False, []))
    stalled = {("y", "f")}
    assert await picked([first, second], api, stalled, followed={"f"}) == ("x", "f")


async def test_a_stalled_follow_does_not_end_the_search_for_a_better_one():
    first, second = plain("x", 5, channels="f"), plain("y", 48, channels="b")
    assert await picked([first, second], three(), {("x", "f")}, followed={"f", "b"}) == ("y", "b")


async def test_the_owners_pick_and_the_running_watch_keep_their_place():
    c = plain("x")
    stalled = {("x", "f"), ("x", "b")}
    assert await picked([c], three(), stalled, overrides={"x": "B"}) == ("x", "b")
    follows = {"followed": {"f"}, "current": cur(c, "f")}  # it earns now: do not leave it
    assert await picked([c], three(), stalled, **follows) == ("x", "f")


def setup(tmp_path):
    campaign = camp("c1", rewards=[Reward("r", "R", "", 6000)], channels=("X", "y"))
    miner = build(
        tmp_path, FakeAPI([campaign], {s: ChannelInfo(s, 1, 2, True, [7]) for s in ("X", "y")})
    )
    frozen_clock(miner)
    miner.campaigns, miner.followed = [campaign], ["x"]

    async def no_poll():
        return None

    miner._poll_watch = no_poll
    return miner


async def stall(miner, slug="X"):
    c = miner.campaigns[0]
    info = ChannelInfo(slug, 1, 2, True, [7])
    assert await miner._start_watch(Target(c, c.rewards[0], info), "browser")
    miner.clock[0] += 601
    assert await miner._leave_stalled()


def earn(miner):
    miner.campaigns[0].rewards[0].progress += 0.01


async def pick(miner):
    await miner._select_and_watch()
    slug = miner.target.channel.slug
    await miner._stop_watch()
    return slug


@pytest.mark.parametrize(
    ("later", "earned", "slug"),
    [
        (FAILED_COOLDOWN, True, "y"),
        (FAILED_COOLDOWN, False, "X"),  # nobody was credited: the stall proves nothing
        (STALLED_LAST, True, "X"),
    ],
)
async def test_a_stalled_follow_waits_behind_channels_that_earn(tmp_path, later, earned, slug):
    miner = setup(tmp_path)
    assert await pick(miner) == "X"
    await stall(miner)
    assert miner.cooldowns() == [("x", FAILED_COOLDOWN)]
    if earned:
        earn(miner)
    miner.clock[0] += later
    assert await pick(miner) == slug


async def test_a_new_try_of_the_channel_forgets_its_stall(tmp_path):
    """Its own minutes on that try must not count as another channel's."""
    miner = setup(tmp_path)
    await stall(miner)
    miner.clock[0] += FAILED_COOLDOWN
    assert await pick(miner) == "X"
    earn(miner)
    assert await pick(miner) == "X"


@pytest.mark.parametrize("watched_as", ["idle", "another campaign"])
async def test_any_new_watch_of_the_channel_forgets_its_stalls(tmp_path, watched_as):
    """Kick credits the campaign for it there too, and those minutes are the channel's own."""
    miner = setup(tmp_path)
    await stall(miner)
    info, other = ChannelInfo("X", 1, 2, True, [7]), camp("c2")
    target = info if watched_as == "idle" else Target(other, other.rewards[0], info)
    assert await miner._start_watch(target, "websocket")
    earn(miner)
    miner.clock[0] += FAILED_COOLDOWN
    assert await pick(miner) == "X"


async def test_a_stalled_follow_costs_no_search_per_other_game():
    api = CountingAPI({"a": live("a")}, list("af"))
    campaigns = [plain("x", 5)] + [plain(f"g{n}", 48, category=n) for n in (8, 9, 10)]
    assert await picked(campaigns, api, {("x", "f")}, followed={"f"}) == ("x", "a")
    assert [c for c in api.calls if c.startswith("category")] == ["category:7"]


async def test_old_stalls_are_pruned(tmp_path):
    miner = setup(tmp_path)
    await stall(miner)
    miner.clock[0] += STALLED_LAST - 1
    miner._prune_state()
    assert miner._stalls
    miner.clock[0] += 1
    miner._prune_state()
    assert not miner._stalls


async def test_a_reload_forgets_the_stalls(tmp_path):
    miner = setup(tmp_path)
    await stall(miner)
    earn(miner)
    miner.clock[0] += FAILED_COOLDOWN
    assert miner.reload() == 0
    assert await pick(miner) == "X"


async def test_a_browser_that_died_is_no_stall(tmp_path):
    miner = setup(tmp_path)
    c = miner.campaigns[0]
    info = ChannelInfo("X", 1, 2, True, [7])
    assert await miner._start_watch(Target(c, c.rewards[0], info), "browser")
    miner._watch_task.cancel()
    await miner._sleep(0)
    assert await miner._leave_stalled()
    assert miner.failed and not miner._stalls
