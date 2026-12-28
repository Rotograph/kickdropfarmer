"""An idle watch whose viewer Kick never lets in earns neither the daily reward nor channel points.
A campaign moves to the browser then; the idle watch has nothing else, so the owner hears it."""

from dataclasses import replace
from datetime import timedelta

import pytest

from src.kick.http import AuthError, KickError
from src.kick.viewer import ViewerWatch
from tests.test_miner import NOW, FakeWatch, daily
from tests.test_stuck_campaign import live, long, off, on, simulated


def idle_miner(tmp_path):
    ended = long("old", ends_in_h=-2, status="expired")
    miner = simulated(tmp_path, ended, channels={"fav": on("fav")})
    miner.api.claimed = {"old-r"}
    miner.api.followed_slugs = {"fav"}
    miner.api.challenge_items = [daily(progress=0, ends_at="2026-12-31T00:00:00Z")]
    miner.settings.idle_watch = True
    return miner


@pytest.mark.parametrize("error", [KickError(403), KickError(0), AuthError(401)])
async def test_a_viewer_token_refused_for_good_is_told_once(tmp_path, error):
    miner = idle_miner(tmp_path)

    async def viewer_token():
        raise error

    miner.api.viewer_token = viewer_token
    miner.viewer_factory = ViewerWatch
    await live(miner, 72)
    assert miner.idle_channel is None or miner.daily_left == 60  # it earned nothing
    [(hour, event, text)] = miner.said
    assert event == "kick_trouble" and hour < 1 and "viewer connection" in text


async def test_a_viewer_that_gets_frames_says_nothing(tmp_path):
    miner = idle_miner(tmp_path)

    class Heard(FakeWatch):
        def silent_for(self):
            return 3.0

    miner.viewer_factory = lambda api, channel, **kw: Heard([], channel, **kw)
    await live(miner, 72)
    assert miner.said == []


async def test_a_viewer_refused_after_its_first_hour_is_told_once(tmp_path):
    miner = idle_miner(tmp_path)

    class Lost(FakeWatch):
        def silent_for(self):
            return max(3.0, miner.monotonic() - start - 3600)

    start = miner.monotonic()
    miner.viewer_factory = lambda api, channel, **kw: Lost([], channel, **kw)
    await live(miner, 72)
    [(hour, event, text)] = miner.said
    assert event == "kick_trouble" and 1 < hour < 2 and "viewer connection" in text


@pytest.mark.parametrize("gap", ["pause", "nothing live", "campaign"])
async def test_time_without_an_idle_watch_does_not_count_as_silence(tmp_path, gap):
    miner = idle_miner(tmp_path)
    miner.api.source.append(long("c1", 3000, channels=["x"]))

    class Slow(FakeWatch):  # the first frame takes a while
        since = None

        def silent_for(self):
            self.since = miner.monotonic() if self.since is None else self.since
            return None if miner.monotonic() - self.since < 900 else 3.0

    miner.viewer_factory = lambda api, channel, **kw: Slow([], channel, **kw)
    watched = []

    def each(hour):
        watched.append(miner.idle_channel is not None)
        away = 0.15 < hour < 8  # the idle watch heard nothing yet when this begins
        if gap == "pause" and watched[-1] and away:
            miner.pause(miner.now() + timedelta(hours=8))
        miner.api.channels["x"] = on("x") if gap == "campaign" and away else off("x")
        miner.api.channels["fav"] = off("fav") if gap == "nothing live" and away else on("fav")

    each(0)
    await live(miner, 24, each)
    assert watched[1] and not all(watched[:-1]) and watched[-1]
    assert miner.said == []


async def test_a_second_silence_after_frames_is_told_again(tmp_path):
    miner = idle_miner(tmp_path)
    start = miner.monotonic()

    class Lost(FakeWatch):  # frames stop at hour 1, come back at hour 6 and stop again at hour 12
        def silent_for(self):
            hour = (miner.monotonic() - start) / 3600
            return 3.0 if hour < 1 or 6 < hour < 12 else (hour - (1 if hour < 6 else 12)) * 3600 + 3

    miner.viewer_factory = lambda api, channel, **kw: Lost([], channel, **kw)
    await live(miner, 24)
    assert [int(hour) for hour, *_ in miner.said] == [1, 12]


@pytest.mark.parametrize("cut", ["click", "pause", "stop", "campaign start", "none"])
async def test_a_viewer_just_after_an_outage_is_not_silent(tmp_path, cut):
    """Kick is back, but the viewer still waits for its next try (at most 345 s)."""
    miner = idle_miner(tmp_path)
    start = miner.monotonic()
    api_back = 6890 if cut == "none" else 6700
    viewer_back = 7230 if cut == "none" else 7000
    if cut == "campaign start":
        soon = long("soon", 3000, channels=["nobody"])
        miner.api.source.append(replace(soon, starts_at=NOW + timedelta(seconds=6960)))
        miner.api.channels["nobody"] = off("nobody")

    class Back(FakeWatch):
        def silent_for(self):
            passed = miner.monotonic() - start
            return passed - 3600 if 3600 < passed < viewer_back else 3.0

    miner.viewer_factory = lambda api, channel, **kw: Back([], channel, **kw)
    plain, sleep = miner.api.campaigns, miner._sleep
    done = []

    async def campaigns():
        if 3600 < miner.monotonic() - start < api_back:
            raise KickError(503)
        return await plain()

    async def interrupted(seconds):
        waits = api_back <= miner.monotonic() - start < viewer_back and miner.state == "idle"
        if waits and not done and cut in ("click", "pause", "stop"):
            done.append(cut)
            if cut == "click":
                miner._reselect = True
            elif cut == "pause":
                miner.pause(miner.now() + timedelta(minutes=10))
            else:
                miner.stop()
            seconds = 20
        return await sleep(seconds)

    miner.api.campaigns, miner._sleep = campaigns, interrupted
    await live(miner, 2.5 if cut in ("pause", "stop") else 6)
    assert bool(done) == (cut in ("click", "pause", "stop"))
    assert [text for _, _, text in miner.said if "viewer connection" in text] == []


async def test_a_slow_first_frame_is_forgotten_when_the_idle_watch_moves_on(tmp_path):
    miner = idle_miner(tmp_path)
    miner.api.followed_slugs = {"fav", "other"}
    miner.api.channels["other"] = off("other")
    made = []

    class Slow(FakeWatch):  # the first frame of each viewer takes ten minutes
        since = None

        def silent_for(self):
            self.since = miner.monotonic() if self.since is None else self.since
            return None if miner.monotonic() - self.since < 600 else 3.0

    def viewer(api, channel, **kw):
        made.append(channel.slug)
        return Slow([], channel, **kw)

    miner.viewer_factory = viewer

    def each(hour):
        if hour >= 3:  # from fav to other, without a pass in between
            miner.api.channels["fav"], miner.api.channels["other"] = off("fav"), on("other")

    await live(miner, 6, each)
    assert made[0] == "fav" and made[-1] == "other"
    assert miner.said == []


async def test_a_second_deaf_idle_watch_after_a_mined_campaign_is_told(tmp_path):
    """Deaf idle viewer (told), then a campaign is mined for a day on a viewer that works, then
    idle again and deaf again for a day: a second outage, the first one ended."""
    miner = idle_miner(tmp_path)
    campaign = long("c1", 3000, channels=["good"])
    deaf = [True]

    class Viewer(FakeWatch):
        def silent_for(self):
            return None if deaf[0] and miner.target is None else 3.0

    miner.viewer_factory = lambda api, channel, **kw: Viewer([], channel, **kw)

    def each(hour):
        if 10 <= hour < 34 and campaign not in miner.api.source:
            miner.api.source.append(campaign)
            miner.api.channels["good"] = on("good")
        if hour >= 34 and campaign in miner.api.source:
            miner.api.source.remove(campaign)

    await live(miner, 60, each)
    assert miner.earned.get("c1", 0) > 20 * 60
    told = [int(h) for h, e, t in miner.said if e == "kick_trouble" and "viewer connection" in t]
    assert len(told) == 2 and told[0] < 1 and told[1] >= 34, told


async def test_a_deaf_idle_viewer_is_told_beside_a_refused_channel(tmp_path):
    """Nothing can be mined: the only channel of c1 gets a 403 at every try (one per ten
    minutes). The idle watch runs on `fav`, but Kick refuses its viewer token for good."""
    miner = idle_miner(tmp_path)
    miner.api.source.append(long("c1", channels=["x"]))
    miner.api.channels["x"] = on("x")
    miner.api.channel_errors["x"] = KickError(403)

    async def viewer_token():
        raise KickError(403)

    miner.api.viewer_token = viewer_token
    miner.viewer_factory = ViewerWatch
    await live(miner, 72)
    told = [round(hour, 1) for hour, event, text in miner.said if "viewer connection" in text]
    assert len(told) == 1 and told[0] < 2, (told, [(round(h, 1), t[:30]) for h, _, t in miner.said])
