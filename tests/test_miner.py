import asyncio
import contextlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src.auth.session import SessionError, SessionStore
from src.config import Settings
from src.discord import escape
from src.kick.api import ClaimResult
from src.kick.http import AuthError, KickError
from src.kick.models import (
    Campaign,
    CaseReward,
    Challenge,
    ChannelInfo,
    LiveChannel,
    Reward,
    parse_challenges,
)
from src.miner import Miner, PickOver, idle_text
from src.selection import Target
from src.web.state import LogBuffer, snapshot


NOW = datetime(2026, 10, 15, 12, tzinfo=UTC)
COOKIES = [{"name": "session_token", "domain": ".kick.com", "value": "x"}]


def camp(cid, ends_in_h=24, channels=("a",), rewards=None, status="active", category=7):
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
    def __init__(self, campaigns, channels=None):
        self.source = campaigns
        self.channels = (
            channels if channels is not None else {"a": ChannelInfo("a", 1, 2, True, [7])}
        )
        self.progress_minutes: dict[str, float] = {}
        self.claims: list[tuple[str, str]] = []
        self.claimed: set[str] = set()
        self.auth_error = False
        self.channel_error = False
        self.followed_slugs: set[str] = {"a"}
        self.followed_error: Exception | None = None
        self.followed_flags: dict[str, bool] = {}  # Kick's live flag per followed slug
        self.claim_result = None
        self.gate = None  # set to an Event to hold channel() and campaigns()
        self.waiting = False
        self.channel_calls: list[str] = []
        self.channel_errors: dict[str, Exception] = {}
        self.progress_calls = 0
        self.raw_calls = 0  # refreshes; each also counts in progress_calls
        self.campaign_calls = 0
        self.campaigns_error = False
        self.thumbs: dict[str, str | Exception] = {}
        self.thumb_calls: list[str] = []
        self.challenge_items = []
        self.challenge_error: Exception | None = None
        self.claim_challenge_error: Exception | None = None
        self.case_reward = CaseReward()
        self.claim_challenge_errors: dict[str, Exception] = {}
        self.case_claims: list[str] = []  # claims Kick answered with a 2xx
        self.case_posts: list[str] = []  # every claim request, errors included
        self.challenge_calls = 0
        self.category_live: dict[int, list[LiveChannel]] = {}
        self.category_calls: list[int] = []
        self.category_errors: dict[int, Exception] = {}
        self.points_values: dict[str, int | None] = {}  # balance per slug; None: unknown shape
        self.points_errors: dict[str, Exception] = {}
        self.points_calls: list[str] = []

    async def points(self, slug):
        self.points_calls.append(slug)
        if slug in self.points_errors:
            raise self.points_errors[slug]
        return self.points_values.get(slug)

    async def challenges(self):
        self.challenge_calls += 1
        if self.challenge_error is not None:
            raise self.challenge_error
        return self.challenge_items

    async def claim_challenge(self, challenge_id):
        self.case_posts.append(challenge_id)
        error = self.claim_challenge_errors.get(challenge_id, self.claim_challenge_error)
        if error is not None:
            raise error
        self.case_claims.append(challenge_id)
        return self.case_reward  # None: Kick answered without a success shape

    async def stream_thumbnail(self, slug):
        self.thumb_calls.append(slug)
        thumb = self.thumbs.get(slug, "")
        if isinstance(thumb, Exception):
            raise thumb
        return thumb

    async def hold(self):
        if self.gate is not None:
            self.waiting = True
            await self.gate.wait()
            self.waiting = False

    async def campaigns(self):
        self.campaign_calls += 1
        if self.campaigns_error:
            raise KickError(500)
        await self.hold()
        return [replace(c, rewards=[replace(r) for r in c.rewards]) for c in self.source]

    async def progress(self, campaigns):
        self.progress_calls += 1
        if self.auth_error:
            raise AuthError(401)
        for c in campaigns:
            for r in c.rewards:
                r.progress = self.progress_minutes.get(r.id, r.progress)
                r.claimed = r.id in self.claimed

    async def progress_raw(self):
        """What a refresh reads: the payload of `progress`, before it is applied."""
        self.raw_calls += 1
        fresh = [replace(c, rewards=[replace(r) for r in c.rewards]) for c in self.source]
        await self.progress(fresh)
        return {
            "data": [
                {
                    "id": c.id,
                    "rewards": [
                        {"id": r.id, "claimed": r.claimed, "progress": r.progress}
                        for r in c.rewards
                    ],
                }
                for c in fresh
            ]
        }

    async def claim(self, campaign, reward):
        if getattr(self, "claim_auth_error", False):
            raise AuthError(401)
        if self.claim_result is not None:
            return self.claim_result
        self.claims.append((campaign.id, reward.id))
        self.claimed.add(reward.id)
        return ClaimResult(True)

    async def channel(self, slug):
        self.channel_calls.append(slug)
        await self.hold()
        if self.channel_error:
            raise KickError(500)
        if slug in self.channel_errors:
            raise self.channel_errors[slug]
        return self.channels[slug]

    async def live_in_category(self, category_id, limit=24):
        self.category_calls.append(category_id)
        if category_id in self.category_errors:
            raise self.category_errors[category_id]
        return self.category_live.get(category_id, [])

    async def followed(self):
        if self.followed_error is not None:
            raise self.followed_error
        return {s: self.followed_flags.get(s) for s in self.followed_slugs}


class FakeWatch:
    def __init__(self, log, *args, on_lost=None):
        self.log, self.args, self.on_lost = log, args, on_lost
        self.started = self.cancelled = False
        self.lost = asyncio.Event()  # set by a test to simulate a dropped connection
        log.append(self)

    async def run(self):
        self.started = True
        try:
            while True:
                await self.lost.wait()
                self.lost.clear()
                if self.on_lost:
                    self.on_lost()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class FakeLogin:
    def __init__(self):
        self.calls = self.cancels = 0
        self.state = "idle"

    def request_login(self):
        self.calls += 1

    async def cancel(self):
        self.cancels += 1


def build(tmp_path, api, *, session=True, renew=None):
    sessions = SessionStore(tmp_path / "session.json")
    if session:
        sessions.save(COOKIES)
    settings_path = tmp_path / "settings.json"
    clock = [0.0]
    started = time.monotonic()
    viewers, browsers, states = [], [], []

    async def no_renew(*, seed=None):
        raise SessionError("LOGIN_MISSING")

    miner = Miner(
        Settings(),
        settings_path,
        api,
        sessions,
        FakeLogin(),
        viewer_factory=lambda api, channel, **kw: FakeWatch(viewers, channel, **kw),
        browser_factory=lambda channel: FakeWatch(browsers, channel),
        renew=renew or no_renew,
        monotonic=lambda: clock[0] + time.monotonic() - started,  # real time plus test jumps
        now=lambda: NOW,
        refresh_every=0.05,
        poll_every=0.02,
    )
    miner.on_change = lambda: states.append(miner.state)
    miner.clock, miner.viewers, miner.browsers, miner.states = clock, viewers, browsers, states
    return miner


def frozen_clock(miner):
    """Only the test moves the clock: for exact readings and a 'recent renewal' that stays recent."""
    miner.monotonic = lambda: miner.clock[0]


@asynccontextmanager
async def running(miner):
    task = asyncio.create_task(miner.run())
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await miner._stop_watch()


async def until(condition, timeout=2.0):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


async def test_restart_with_saved_session_skips_login(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    async with running(miner):
        await until(lambda: miner.state == "watching")
    assert miner.states.index("refreshing") < miner.states.index("watching")
    assert miner.login.calls == 0
    assert miner.last_refresh == NOW


async def test_no_session_requests_login(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]), session=False)
    async with running(miner):
        await until(lambda: miner.state == "needs_login")
        await asyncio.sleep(0.05)
    assert miner.login.calls == 1


async def test_claims_done_rewards_once(tmp_path):
    api = FakeAPI([camp("c1", rewards=[Reward("r1", "R", "", 60), Reward("r2", "R", "", 60)])])
    api.progress_minutes = {"r1": 1.0}
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await asyncio.sleep(0.2)
    assert api.claims == [("c1", "r1")]


def expired_miner(tmp_path, result, rewards=1):
    """An expired campaign with `rewards` done, unclaimed rewards; Kick answers every claim with
    `result`. Returns the miner, the claim calls and the Discord messages."""
    campaign = camp(
        "e1",
        -2,
        status="expired",
        rewards=[Reward(f"e1-r{i}", f"R{i}", "", 60, 1.0) for i in range(rewards)],
    )
    campaign.link_url = "https://drops.example"
    miner = build(tmp_path, FakeAPI([]))
    miner.campaigns = [campaign]
    calls, sent = [], []

    async def claim(c, r):
        calls.append(r.id)
        return result

    miner.api.claim = claim
    miner.discord.notify = lambda event, text, key="", **kw: sent.append((event, key))
    return miner, calls, sent


async def test_expired_campaign_reward_is_claimed_and_reported(tmp_path):
    miner, calls, sent = expired_miner(tmp_path, ClaimResult(True))
    await miner._claim()
    assert calls == ["e1-r0"] and miner.campaigns[0].rewards[0].claimed
    assert [c["reward"] for c in miner.claims] == ["R0"]


async def test_bare_400_on_an_expired_campaign_is_a_refusal_not_a_link(tmp_path, caplog):
    # Past the grace period a sponsor claim plausibly answers 400: no "link your account".
    result = ClaimResult(False, message="Kick request failed with HTTP 400", status=400)
    miner, calls, sent = expired_miner(tmp_path, result)
    with caplog.at_level("INFO", logger="src.miner"):
        await miner._claim()
        await miner._claim()  # the pass after the next refresh
    assert calls == ["e1-r0"]  # final: never sent again
    assert miner.campaigns[0].connect_url == "" and not sent
    messages = [r.getMessage() for r in caplog.records]
    name = miner.campaigns[0].name
    # expected after every start (Kick lists ended campaigns for 30 days): info, not a warning
    assert (
        messages.count(
            f"Kick no longer pays out R0 of the ended campaign {name}"
            " (Kick request failed with HTTP 400); not asking again"
        )
        == 1
    )
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    assert not any("Link your account" in m for m in messages)


@pytest.mark.parametrize(("status", "attempts"), [(404, 1), (422, 1), (500, 2), (419, 2), (0, 2)])
async def test_expired_claim_refusal_is_final_only_for_a_plain_4xx(tmp_path, status, attempts):
    # Other failures retry, but at most once an hour: Kick lists closed campaigns for 30 days.
    miner, calls, _ = expired_miner(tmp_path, ClaimResult(False, message="no", status=status))
    await miner._claim()
    miner.clock[0] += 3000
    await miner._claim()
    assert len(calls) == 1
    miner.clock[0] += 601
    await miner._claim()
    assert len(calls) == attempts


@pytest.mark.parametrize("status", [403, 429])
async def test_a_refused_claim_ends_the_pass_and_is_asked_again_after_a_refresh(tmp_path, status):
    # Kick refuses us: stop this pass, back off this reward so later rewards still get claimed
    # while idle, and never mark it final or give it an hour of expired wait.
    miner, calls, _ = expired_miner(tmp_path, ClaimResult(False, "", "no", status), rewards=3)
    await miner._claim()
    assert calls == ["e1-r0"]
    await miner._claim(retry_unlinked=False)  # a poll goes on with the next reward only
    assert calls == ["e1-r0", "e1-r1"]
    await miner._claim()  # e1-r0 and e1-r1 are backed off: e1-r2 gets its turn instead of starving
    assert calls[2:] == ["e1-r2"] and miner._claim_final == set()
    miner.clock[0] += 301
    await miner._claim()
    assert calls[3:] == ["e1-r0"]


async def test_a_link_asked_before_expiry_is_still_retried_in_the_grace_period(tmp_path):
    # Active: a bare 400 asks for a link. Expired: still unlinked (400), then linked (ok).
    result = ClaimResult(False, message="Kick request failed with HTTP 400", status=400)
    miner, calls, _ = expired_miner(tmp_path, result)
    campaign = miner.campaigns[0]
    campaign.status = "active"
    await miner._claim()
    assert campaign.connect_url == "https://drops.example"
    campaign.status = "expired"
    miner.clock[0] += 301
    await miner._claim()

    async def linked(c, r):
        calls.append(r.id)
        return ClaimResult(True)

    miner.api.claim = linked
    await miner._claim()  # within the hour: not sent
    assert len(calls) == 2
    miner.clock[0] += 3601
    await miner._claim()
    assert calls == ["e1-r0"] * 3 and campaign.rewards[0].claimed and campaign.connect_url == ""


async def test_explicit_link_on_expired_campaigns_gives_one_message_per_campaign(tmp_path):
    miner, calls, sent = expired_miner(tmp_path, ClaimResult(False, "https://link"), rewards=3)
    await miner._claim()
    assert len(calls) == 1  # its other rewards wait on the same link
    assert {key for _, key in sent} == {"e1"} and {event for event, _ in sent} == {"needs_link"}
    assert miner.campaigns[0].connect_url == "https://link"


async def test_needs_link_sets_connect_url(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    api.claim_result = ClaimResult(False, "https://x")
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: any(c.connect_url for c in miner.campaigns))
        await asyncio.sleep(0.1)  # survives a refresh
    assert miner.campaigns[0].connect_url == "https://x"


async def test_failed_claim_uses_the_campaign_link(tmp_path, caplog):
    # Kick answers an unlinked claim with a bare 400; the campaign list holds the link.
    campaign = camp("c1")
    campaign.link_url = "https://drops.example"
    api = FakeAPI([campaign])
    api.progress_minutes = {"c1-r": 1.0}
    api.claim_result = ClaimResult(False, message="Kick request failed with HTTP 400", status=400)
    miner = build(tmp_path, api)
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: any(c.connect_url for c in miner.campaigns))
    assert miner.campaigns[0].connect_url == "https://drops.example"
    messages = [r.getMessage() for r in caplog.records]
    assert "Link your account to claim c1 (Kick request failed with HTTP 400)" in messages
    assert not any("Could not claim" in m for m in messages)


async def test_server_error_on_a_linked_campaign_still_warns(tmp_path, caplog):
    campaign = camp("c1")
    campaign.link_url = "https://drops.example"
    api = FakeAPI([campaign])
    api.progress_minutes = {"c1-r": 1.0}
    api.claim_result = ClaimResult(False, message="Kick request failed with HTTP 500", status=500)
    miner = build(tmp_path, api)
    with caplog.at_level("WARNING", logger="src.miner"):
        async with running(miner):
            await until(lambda: any("Could not claim" in r.getMessage() for r in caplog.records))
    assert miner.campaigns[0].connect_url == ""


async def test_link_clears_once_the_reward_was_claimed_on_kick(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    api.claim_result = ClaimResult(False, "https://x")
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: any(c.connect_url for c in miner.campaigns))
        api.claimed.add("c1-r")  # the user linked and claimed on kick.com
        await until(lambda: not any(c.connect_url for c in miner.campaigns))


async def test_successful_claim_clears_connect_url(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    api.claim_result = ClaimResult(False, "https://x")
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: any(c.connect_url for c in miner.campaigns))
        api.claim_result = ClaimResult(True)
        miner.clock[0] += 301
        await until(lambda: not any(c.connect_url for c in miner.campaigns))


async def test_failed_claim_without_link_warns_once(tmp_path, caplog):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    api.claim_result = ClaimResult(False, message="nope")
    miner = build(tmp_path, api)
    with caplog.at_level("WARNING", logger="src.miner"):
        async with running(miner):
            await until(lambda: any("Could not claim" in r.getMessage() for r in caplog.records))
            await asyncio.sleep(0.2)
    assert [r.getMessage() for r in caplog.records if "Could not claim" in r.getMessage()] == [
        "Could not claim R: nope"
    ]


async def test_idle_reason_when_no_target(tmp_path):
    api = FakeAPI([camp("c1")], {"a": ChannelInfo("a", 1, None, False, [])})
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "idle")
    assert miner.reason == "No live channel for any enabled campaign"
    assert miner.target is None


async def test_stall_switches_to_browser_then_marks_failed(tmp_path, caplog):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    caplog.set_level(logging.INFO, logger="src.miner")
    async with running(miner):
        await until(lambda: miner.path == "websocket")
        miner.clock[0] += 601
        await until(lambda: miner.path == "browser")
        assert miner.viewers[0].cancelled
        assert miner.browsers[0].started
        miner.clock[0] += 601
        await until(lambda: "a" in miner.failed)
        await until(lambda: miner.browsers[0].cancelled)
        await until(lambda: miner.state == "idle")
    stalls = [r.getMessage() for r in caplog.records if "No progress" in r.getMessage()]
    assert stalls == [
        "No progress on a, switching to the browser",
        "No progress on a in the browser either, trying another channel",
    ]


@pytest.mark.parametrize(
    ("silent", "note"),
    [
        (4.2, " (last frame from Kick 4 s ago)"),
        (None, " (no frame from Kick since the watch started)"),
    ],
)
async def test_stall_line_says_when_kick_last_sent_a_frame(tmp_path, caplog, silent, note):
    class Viewer(FakeWatch):
        def silent_for(self):
            return silent

    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.viewer_factory = lambda api, channel, **kw: Viewer(miner.viewers, channel, **kw)
    caplog.set_level(logging.INFO, logger="src.miner")
    async with running(miner):
        await until(lambda: miner.path == "websocket")
        miner.clock[0] += 601
        await until(lambda: miner.path == "browser")
    stalls = [r.getMessage() for r in caplog.records if "No progress" in r.getMessage()]
    assert stalls == ["No progress on a, switching to the browser" + note]


async def test_switches_when_campaign_closes(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.path == "websocket")
        api.source[0].status = "expired"
        await until(lambda: miner.target is None)
        assert miner.viewers[0].cancelled


async def test_auth_error_tries_renewal_then_needs_login(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.auth_error = True
        await until(lambda: miner.state == "needs_login")
    assert not miner.sessions.present
    assert not miner.sessions.path.exists()
    assert miner.viewers[0].cancelled
    assert miner.login.calls == 1


async def test_auth_error_renewal_success_keeps_session(tmp_path):
    api = FakeAPI([camp("c1")])

    async def renew(*, seed=None):
        api.auth_error = False
        return COOKIES

    miner = build(tmp_path, api, renew=renew)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.auth_error = True
        await until(lambda: miner.viewers[0].cancelled)
        await until(lambda: len(miner.viewers) == 2 and miner.state == "watching")
    assert miner.sessions.present
    assert miner.login.calls == 0


async def test_disable_campaign_persists(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    async with running(miner):
        await until(lambda: miner.path == "websocket")
        miner.set_enabled("c1", False)
        await until(lambda: miner.target is None)
    assert json.loads((tmp_path / "settings.json").read_text())["disabled_campaigns"] == ["c1"]
    assert miner.viewers[0].cancelled


async def test_stop_and_start(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    async with running(miner):
        await until(lambda: miner.path == "websocket")
        miner.stop()
        await until(lambda: miner.state == "stopped")
        assert miner.viewers[0].cancelled
        assert miner.target is None
        assert Settings.load(tmp_path / "settings.json").mining_enabled is False
        miner.start()
        await until(lambda: miner.state == "watching")
    assert len(miner.viewers) == 2


async def test_same_target_keeps_watch_across_refreshes(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    async with running(miner):
        await until(lambda: miner.path == "websocket")
        refreshed = miner.last_refresh
        miner.clock[0] += 500
        await asyncio.sleep(0.3)  # several refresh cycles
        assert refreshed is not None
        miner.clock[0] += 101  # 601 s since the one real start: stall must fire
        await until(lambda: miner.path == "browser")
    assert len(miner.viewers) == 1


async def test_finishable_watch_is_not_dropped_at_the_next_pick(tmp_path):
    # b ends sooner but cannot finish: a ranks first, and stays the target over two picks.
    hopeless = camp("b", 2, channels=("a",), rewards=[Reward("b-r", "R", "", 600)])
    api = FakeAPI([hopeless, camp("a", 48)])
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.target is not None and miner.state == "watching")
        assert miner.target.campaign.id == "a"
        task = miner._watch_task
        calls = api.campaign_calls
        miner.clock[0] += 400
        api.progress_minutes["a-r"] = 0.2
        await until(lambda: api.campaign_calls >= calls + 2)  # two more picks
        await until(lambda: miner.state == "watching")
        assert miner.target.campaign.id == "a"
        assert miner._watch_task is task and not task.cancelled()
    assert len(miner.viewers) == 1


async def test_a_reward_that_still_fits_is_mined_when_kick_lists_a_bigger_one_first(tmp_path):
    # Kick lists rewards in any order (fixtures/campaigns.json has 120 before 60). The pack ends
    # in 90 min: its 60-minute reward fits, so it goes before a campaign with a month left.
    pack = camp(
        "pack",
        1.5,
        channels=("a",),
        rewards=[Reward("big", "Pattern", "", 120), Reward("small", "Logo", "", 60)],
    )
    long = camp("long", 24 * 30, channels=("b",), rewards=[Reward("w", "W", "", 1500)])
    api = FakeAPI(
        [long, pack],
        {"a": ChannelInfo("a", 1, 2, True, [7]), "b": ChannelInfo("b", 3, 4, True, [7])},
    )
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.target is not None and miner.state == "watching")
        assert (miner.target.campaign.id, miner.target.reward.id) == ("pack", "small")


async def test_kick_error_while_polling_never_leaves_two_watches(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: len(miner.viewers) == 1 and miner.state == "watching")
        # The progress request raises: a failed channel check no longer raises in the poll
        # (test_a_watched_channel_whose_lookup_keeps_failing_is_left_after_the_stalls).
        progress = api.progress

        async def failing_progress(campaigns):
            raise KickError(500)

        api.progress = failing_progress
        await until(lambda: miner.state == "idle")
        assert not miner.viewers[0].cancelled
        api.progress = progress
        await until(lambda: miner.state == "watching")
        live = [w for w in miner.viewers + miner.browsers if not w.cancelled]
        assert live == [miner.viewers[0]] and len(miner.viewers) == 1


async def test_logout_during_poll_keeps_run_alive(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    async with running(miner) as task:
        await until(lambda: miner.state == "watching")
        api.gate = asyncio.Event()
        await until(lambda: api.waiting)
        await miner.logout()
        api.gate.set()
        await until(lambda: miner.state == "needs_login")
        assert not task.done()
    assert miner.viewers[0].cancelled
    assert miner.target is None


async def test_logout_during_refresh_then_auth_error_does_not_renew(tmp_path):
    api = FakeAPI([camp("c1")])
    renewed = []

    async def renew(*, seed=None):
        renewed.append(1)
        return COOKIES

    miner = build(tmp_path, api, renew=renew)
    miner._session_checked = miner.monotonic()  # the daily check is not under test here
    async with running(miner) as task:
        await until(lambda: miner.state == "watching")
        api.gate = asyncio.Event()
        await until(lambda: api.waiting)
        await miner.logout()
        api.auth_error = True
        api.gate.set()
        await until(lambda: miner.state == "needs_login")
        assert not task.done()
    assert renewed == []
    assert not miner.sessions.present


async def test_accept_cookies_clears_session_on_kick_error(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api, session=False)

    async def broken(campaigns):
        raise KickError(503)

    api.progress = broken
    with pytest.raises(KickError):
        await miner.accept_cookies(COOKIES)
    assert not miner.sessions.present


async def test_cancel_stops_the_watch_before_run_returns(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    task = asyncio.create_task(miner.run())
    await until(lambda: miner.state == "watching")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert miner.viewers[0].cancelled
    assert miner._watch_task is None


async def test_logout_during_renew_stays_signed_out(tmp_path):
    api = FakeAPI([camp("c1")])
    gate, entered = asyncio.Event(), asyncio.Event()

    async def renew(*, seed=None):
        entered.set()
        await gate.wait()
        api.auth_error = False
        return COOKIES

    miner = build(tmp_path, api, renew=renew)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.auth_error = True
        await until(entered.is_set)
        await miner.logout()
        gate.set()
        await until(lambda: miner.state == "needs_login")
    assert not miner.sessions.present


async def test_unknown_campaign_is_rejected(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.campaigns = [camp("c1")]
    for call in (miner.set_enabled, miner.set_preferred):
        with pytest.raises(KeyError):
            call("junk", False)
    assert miner.settings.disabled_campaigns == [] == miner.settings.preferred_campaigns
    assert not (tmp_path / "settings.json").exists()


async def test_failed_save_restores_lists(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.campaigns = [camp("c1")]
    miner.settings.disabled_campaigns = ["c1"]

    def broken(path):
        raise OSError("disk full")

    miner.settings.save = broken
    with pytest.raises(OSError):
        miner.set_enabled("c1", True)
    with pytest.raises(OSError):
        miner.set_preferred("c1", True)
    assert miner.settings.disabled_campaigns == ["c1"]
    assert miner.settings.preferred_campaigns == []


async def test_poll_skips_unlinked_claim_but_refresh_pass_retries(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    api.claim_result = ClaimResult(False, "https://x")
    calls = []
    real = api.claim

    async def counting(campaign, reward):
        calls.append(1)
        return await real(campaign, reward)

    api.claim = counting
    miner = build(tmp_path, api)
    miner.campaigns = [camp("c1")]
    miner.campaigns[0].rewards[0].progress = 1.0
    await miner._claim()
    assert len(calls) == 1 and miner.campaigns[0].connect_url == "https://x"
    await miner._claim(retry_unlinked=False)
    assert len(calls) == 1  # a poll pass does not ask again
    api.claim_result = ClaimResult(True)
    miner.clock[0] += 301
    await miner._claim()
    assert len(calls) == 2 and miner.campaigns[0].rewards[0].claimed


async def test_refused_claim_waits_for_the_refresh_pass(tmp_path):
    api = FakeAPI([camp("c1")])
    calls = []

    async def refusing(campaign, reward):
        calls.append(1)
        return ClaimResult(False, message="nope")

    api.claim = refusing
    miner = build(tmp_path, api)
    miner.campaigns = [camp("c1")]
    miner.campaigns[0].rewards[0].progress = 1.0
    await miner._claim()
    await miner._claim(retry_unlinked=False)
    await miner._claim(retry_unlinked=False)
    assert len(calls) == 1  # poll passes do not POST it again
    await miner._claim()
    assert len(calls) == 2  # the pass after a refresh does


async def test_preference_switches_at_next_poll_unchanged_keeps_watch(tmp_path):
    channels = {"a": ChannelInfo("a", 1, 2, True, [7]), "b": ChannelInfo("b", 3, 4, True, [8])}
    api = FakeAPI([camp("c1", 5), camp("c2", 48, channels=("b",), category=8)], channels)
    miner = build(tmp_path, api)
    miner.refresh_every = 5  # only a preference change may end the pass early
    async with running(miner):
        await until(lambda: miner.target is not None and miner.target.campaign.id == "c1")
        await until(lambda: miner.state == "watching")
        task = miner._watch_task
        miner.set_preferred("c1", True)  # already the target: same watch
        await asyncio.sleep(0.15)
        assert miner._watch_task is task and not task.cancelled()
        miner.set_preferred("c1", False)  # c1 would still win the end-date tie-break
        miner.set_preferred("c2", True)
        await until(lambda: miner.target is not None and miner.target.campaign.id == "c2")
    assert miner.viewers[0].cancelled and len(miner.viewers) == 2


async def test_accept_cookies_rejected_keeps_previous_session(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    api.auth_error = True
    with pytest.raises(AuthError):
        await miner.accept_cookies([{**COOKIES[0], "value": "new"}])
    assert miner.sessions.token() == "x"
    assert SessionStore(miner.sessions.path).load()[0]["value"] == "x"


async def test_accept_cookies_rejected_without_previous_leaves_none(tmp_path):
    api = FakeAPI([camp("c1")])
    api.auth_error = True
    miner = build(tmp_path, api, session=False)
    with pytest.raises(AuthError):
        await miner.accept_cookies(COOKIES)
    assert not miner.sessions.present and not miner.sessions.path.exists()


async def test_renewal_failure_still_clears_session(tmp_path):
    api = FakeAPI([camp("c1")])
    api.auth_error = True

    async def renew(*, seed=None):
        return [{**COOKIES[0], "value": "new"}]

    miner = build(tmp_path, api, renew=renew)
    await miner._handle_auth()
    assert not miner.sessions.present


def renewal_miner(tmp_path, outcomes):
    """A miner whose renew() pops `outcomes`: an exception is raised, anything else is a success."""
    sent = []

    async def renew(*, seed=None):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return [{**COOKIES[0], "value": "new"}]

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    miner.discord.notify = lambda event, text, key="", **kw: (
        sent.append(event) if event == "signed_out" else None
    )
    miner._renew_outcomes = outcomes  # what is left: one entry gone per renew() call
    return miner, sent


@pytest.mark.parametrize(
    "error",
    [SessionError("BROWSER_START"), TimeoutError(), OSError()],
    ids=lambda e: type(e).__name__,
)
async def test_a_passing_renewal_failure_keeps_the_session(tmp_path, error):
    miner, sent = renewal_miner(tmp_path, [error])
    await miner._handle_auth()
    assert miner.sessions.present and sent == []
    assert miner.state == "idle" and "renewal failed" in miner.reason


async def test_a_missing_login_in_the_profile_signs_out(tmp_path):
    miner, sent = renewal_miner(tmp_path, [SessionError("LOGIN_MISSING")])
    await miner._handle_auth()
    assert not miner.sessions.present and sent == ["signed_out"]


async def test_renewal_that_keeps_failing_signs_out(tmp_path):
    miner, sent = renewal_miner(tmp_path, [SessionError("BROWSER_START")] * 3)
    for _ in range(2):
        await miner._handle_auth()
        assert miner.sessions.present
    await miner._handle_auth()
    assert not miner.sessions.present and sent == ["signed_out"]


async def test_a_good_renewal_restarts_the_failure_count(tmp_path):
    fail = SessionError("BROWSER_START")
    miner, sent = renewal_miner(tmp_path, [fail, fail, "ok", fail])
    for _ in range(4):
        miner.clock[0] += 10  # past refresh_every, or _renewed_at sends it to the 401 branch
        await miner._handle_auth()
    assert miner.sessions.present and sent == []


async def test_a_session_kick_accepts_restarts_the_failure_count(tmp_path):
    fail = SessionError("BROWSER_START")
    miner, sent = renewal_miner(tmp_path, [fail, fail, fail])
    miner.api.auth_error = True
    async with running(miner):
        await until(lambda: len(miner._renew_outcomes) == 2)  # one failed renewal
        miner.api.auth_error = False  # progress and claims take the session again
        await until(lambda: miner._renewal_failures == 0)
        miner.api.auth_error = True
        await until(lambda: len(miner._renew_outcomes) == 0)
        await asyncio.sleep(0.02)
    assert miner.sessions.present and sent == []


async def test_claims_that_keep_answering_401_still_sign_out(tmp_path):
    # Progress works but the claim route rejects the session: the count must not reset.
    fail = SessionError("BROWSER_START")
    miner, sent = renewal_miner(tmp_path, [fail, fail, fail])
    miner.api.progress_minutes = {"c1-r": 60}
    miner.api.claim_auth_error = True
    async with running(miner):
        await until(lambda: not miner.sessions.present)
    assert sent == ["signed_out"] and miner._renew_outcomes == []


async def test_a_poll_that_keeps_answering_401_still_signs_out(tmp_path):
    # Refresh and claims work; only the watch's own progress poll rejects the session.
    fail = SessionError("BROWSER_START")
    miner, sent = renewal_miner(tmp_path, [fail, fail, fail])
    refresh = miner.api.progress

    async def progress(campaigns):
        if miner.state == "watching":
            raise AuthError(401)
        await refresh(campaigns)

    miner.api.progress = progress
    async with running(miner):
        await until(lambda: not miner.sessions.present)
    assert sent == ["signed_out"] and miner._renew_outcomes == []


async def test_a_pasted_session_starts_with_a_clean_renewal_record(tmp_path):
    miner, sent = renewal_miner(tmp_path, [SessionError("BROWSER_START")])
    await miner._handle_auth()
    assert miner._renewal_failures == 1
    await miner._accept([{**COOKIES[0], "value": "pasted"}])
    assert miner._renewal_failures == 0 and miner._renew_failed_at is None


async def test_a_paste_during_a_failing_renewal_keeps_a_clean_record(tmp_path):
    miner = None

    async def renew(*, seed=None):
        await miner._accept([{**COOKIES[0], "value": "pasted"}])  # pasted while Chromium runs
        raise SessionError("BROWSER_START")

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    await miner._handle_auth()
    assert miner.sessions.token() == "pasted"
    assert miner._renewal_failures == 0 and miner._renew_failed_at is None


async def test_a_wake_does_not_renew_again_before_the_next_refresh(tmp_path):
    fail = SessionError("BROWSER_START")
    miner, sent = renewal_miner(tmp_path, [fail, fail, fail])
    miner.refresh_every = 60
    waiting = asyncio.create_task(miner._handle_auth())
    for _ in range(3):
        miner.wake()  # a settings change
        await asyncio.sleep(0.01)
    assert not waiting.done()
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    assert len(miner._renew_outcomes) == 2  # one Chromium start, not three
    assert miner.sessions.present and sent == []
    assert "renewal failed" in miner.reason


async def test_skip_reasons_reset_every_selection(tmp_path):
    api = FakeAPI([camp("c1")], {"a": ChannelInfo("a", 1, None, False, [])})
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "idle")
        assert miner.skipped == {"c1": "no live channel"}
        api.channels["a"] = ChannelInfo("a", 1, 2, True, [7])
        miner.wake()
        await until(lambda: miner.state == "watching")
    assert miner.skipped == {}


def test_cooldowns_exclude_expired(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    miner.clock[0] = 1000.0
    miner.failed = {"fresh": 900.0, "old": 100.0}
    assert miner.cooldowns() == [("fresh", 500)]


async def test_stall_status_counts_from_detector_start(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    frozen_clock(miner)
    assert miner.stall_status() is None
    async with running(miner):
        await until(lambda: miner.state == "watching")
        miner.clock[0] = 240.0
        assert miner.stall_status() == (240.0, 600)


async def test_claim_recorded_capped_and_persisted(tmp_path):
    path = tmp_path / "claims.json"
    miner = build(tmp_path, FakeAPI([]))
    miner.history_path = path
    c = camp("c1")
    for i in range(1005):
        miner._record_claim(c, Reward(f"r{i}", f"Reward {i}", "https://x.test/i.png", 60))
    assert len(miner.claims) == 1000 and miner.claims[0]["reward"] == "Reward 1004"
    assert set(miner.claims[0]) == {
        "at",
        "campaign",
        "reward",
        "game",
        "image",
        "minutes",
        "campaign_id",
        "reward_id",
        "source",
    }
    assert miner.claims[0]["at"] == NOW.isoformat()
    assert miner.claims[0]["game"] == "G" and miner.claims[0]["source"] == "miner"
    assert miner.claims[0]["image"] == "https://x.test/i.png"
    reloaded = build(tmp_path, FakeAPI([]))
    reloaded.history_path = path
    assert reloaded._load_claims() == miner.claims


def test_claim_without_game_or_image_has_only_required_fields(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    c = camp("c1")
    c.category_name = ""
    miner._record_claim(c, Reward("r", "Skin", "/relative.png", 60))
    assert miner.claims[0] == {
        "at": NOW.isoformat(),
        "campaign": "c1",
        "reward": "Skin",
        "campaign_id": "c1",
        "reward_id": "r",
        "minutes": 60,
        "source": "miner",
    }


def test_old_format_history_loads(tmp_path):
    path = tmp_path / "claims.json"
    path.write_text(json.dumps([{"at": "t", "campaign": "A", "reward": "R", "extra": 1}]))
    miner = build(tmp_path, FakeAPI([]))
    miner.history_path = path
    assert miner._load_claims() == [{"at": "t", "campaign": "A", "reward": "R"}]


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        ({"game": 5, "image": ["x"], "source": 1, "minutes": "60"}, {}),
        ({"minutes": True, "reward_id": 5, "campaign_id": ""}, {}),
        ({"reward_id": "r1", "campaign_id": "c1"}, None),
        ({"minutes": 60}, None),
        ({"game": "G", "image": "https://x.test/a.png", "source": "kick"}, None),
        ({"image": "javascript:alert(1)"}, {}),
        ({"image": "/static/a.png"}, {}),
        ({"image": "ftp://x.test/a.png"}, {}),
        ({"source": "other"}, {}),
    ],
)
def test_optional_claim_fields_are_validated(tmp_path, raw, kept):
    path = tmp_path / "claims.json"
    path.write_text(json.dumps([{"at": "t", "campaign": "A", "reward": "R", **raw}]))
    miner = build(tmp_path, FakeAPI([]))
    miner.history_path = path
    (entry,) = miner._load_claims()
    assert entry == {"at": "t", "campaign": "A", "reward": "R", **(raw if kept is None else kept)}


async def test_kick_claimed_rewards_recorded_once_with_one_write(tmp_path, monkeypatch):
    rewards = [Reward(f"r{i}", f"Reward {i}", "", 60) for i in range(3)]
    api = FakeAPI([camp("c1", rewards=rewards)])
    api.claimed = {"r0", "r1", "r2"}
    miner = build(tmp_path, api)
    miner.history_path = tmp_path / "claims.json"
    writes = []
    real_replace = os.replace
    monkeypatch.setattr(
        "src.miner.os.replace", lambda a, b: (writes.append(b), real_replace(a, b))[1]
    )
    await miner._refresh()
    assert len(writes) == 1
    assert {c["reward"] for c in miner.claims} == {"Reward 0", "Reward 1", "Reward 2"}
    assert all(c["source"] == "kick" and c["at"] == NOW.isoformat() for c in miner.claims)
    await miner._refresh()
    assert len(writes) == 1 and len(miner.claims) == 3
    saved = json.loads(miner.history_path.read_text())
    assert len(saved) == 3


async def test_miner_claim_is_not_recorded_again_as_kick(tmp_path):
    api = FakeAPI([camp("c1", rewards=[Reward("r", "Skin", "", 60, 1.0)])])
    miner = build(tmp_path, api)
    await miner._refresh()
    await miner._claim()
    await miner._refresh()
    assert [(c["reward"], c["source"]) for c in miner.claims] == [("Skin", "miner")]


async def test_old_entry_without_source_blocks_kick_duplicate(tmp_path):
    api = FakeAPI([camp("c1", rewards=[Reward("r", "Skin", "", 60)])])
    api.claimed = {"r"}
    miner = build(tmp_path, api)
    miner.claims = [{"at": "t", "campaign": "c1", "reward": "Skin"}]
    await miner._refresh()
    assert len(miner.claims) == 1


async def test_progress_poll_records_kick_claims(tmp_path):
    api = FakeAPI([camp("c1", rewards=[Reward("r", "Skin", "", 60)])])
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        assert miner.claims == []
        api.claimed.add("r")
        await until(lambda: miner.claims)
    assert miner.claims[0]["source"] == "kick"


async def test_successful_claim_is_recorded(tmp_path):
    api = FakeAPI([camp("c1", rewards=[Reward("r", "Skin", "", 60, 1.0)])])
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.claims)
    assert miner.claims[0]["reward"] == "Skin" and miner.claims[0]["campaign"] == "c1"


@pytest.mark.parametrize("content", ["{not json", '{"a": 1}', '[{"at": 1}]', "[1]"])
def test_damaged_claim_history_starts_empty_and_warns(tmp_path, caplog, content):
    path = tmp_path / "claims.json"
    path.write_text(content)
    miner = build(tmp_path, FakeAPI([]))
    miner.history_path = path
    assert miner._load_claims() == []
    assert len([r for r in caplog.records if "claim history" in r.getMessage()]) == 1


@pytest.mark.parametrize(
    ("status", "text"),
    [(403, "fresh session token"), (500, "Kick unavailable (500), retrying")],
)
async def test_kick_error_reason_tells_what_to_do_on_403(tmp_path, status, text):
    api = FakeAPI([camp("c1")])

    async def refused():
        raise KickError(status)

    api.campaigns = refused
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "idle")
    assert text in miner.reason and miner.sessions.present
    if status == 403:
        assert "403" in miner.reason


class ScriptedProgress:
    """progress([]) outcomes taken at call time, so the order is the call order."""

    def __init__(self, api, outcomes):
        self.outcomes, self.api = list(outcomes), api
        api.progress = self.progress

    async def progress(self, campaigns):
        ok = self.outcomes.pop(0)
        await asyncio.sleep(0.01)
        if not ok:
            raise AuthError(401)


def cookie(value):
    return [{**COOKIES[0], "value": value}]


@pytest.mark.parametrize("outcomes", [(False, True), (True, False)])
async def test_overlapping_accept_cookies_end_with_the_successful_session(tmp_path, outcomes):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    ScriptedProgress(api, outcomes)
    first, second = ("bad", "good") if outcomes[0] is False else ("good", "bad")
    results = await asyncio.gather(
        miner.accept_cookies(cookie(first)),
        miner.accept_cookies(cookie(second)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, AuthError) for r in results) == 1
    assert miner.sessions.token() == "good"
    assert SessionStore(miner.sessions.path).load()[0]["value"] == "good"


async def test_cancelled_accept_cookies_restores_previous_session(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    waiting = asyncio.Event()

    async def stuck(campaigns):
        waiting.set()
        await asyncio.Event().wait()

    api.progress = stuck
    task = asyncio.create_task(miner.accept_cookies(cookie("unchecked")))
    await waiting.wait()
    assert miner.sessions.token() == "unchecked"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert miner.sessions.token() == "x"
    assert SessionStore(miner.sessions.path).load()[0]["value"] == "x"


async def test_cancelled_accept_cookies_without_previous_leaves_none(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api, session=False)
    waiting = asyncio.Event()

    async def stuck(campaigns):
        waiting.set()
        await asyncio.Event().wait()

    api.progress = stuck
    task = asyncio.create_task(miner.accept_cookies(COOKIES))
    await waiting.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert not miner.sessions.present and not miner.sessions.path.exists()


async def test_failed_renewal_keeps_a_session_saved_meanwhile(tmp_path):
    api = FakeAPI([camp("c1")])
    api.auth_error = True
    miner = build(tmp_path, api)

    async def renew(*, seed=None):
        miner.sessions.save(cookie("pasted"))  # the user pastes a token during the renewal
        return cookie("renewed")

    miner.renew = renew
    await miner._handle_auth()
    assert miner.sessions.token() == "pasted"


async def test_sign_out_during_failing_accept_cookies_stays_signed_out(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    checking, release = asyncio.Event(), asyncio.Event()

    async def rejecting(campaigns):
        checking.set()
        await release.wait()
        raise AuthError(401)

    api.progress = rejecting
    task = asyncio.create_task(miner.accept_cookies(cookie("bad")))
    await checking.wait()
    await miner.logout()
    release.set()
    with pytest.raises(AuthError):
        await task
    assert not miner.sessions.present and not miner.sessions.path.exists()


async def test_renewal_does_not_replace_a_session_saved_meanwhile(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))

    async def renew(*, seed=None):
        miner.sessions.save(cookie("pasted"))  # a paste lands while the profile renews
        return cookie("renewed")

    miner.renew = renew
    await miner._handle_auth()
    assert miner.sessions.token() == "pasted"


async def test_failed_renewal_clears_after_a_rejected_paste_in_flight(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)  # the stored "x" is the expired session
    checking, release = asyncio.Event(), asyncio.Event()

    async def rejecting(campaigns):
        checking.set()
        await release.wait()
        raise AuthError(401)

    async def renew(*, seed=None):
        raise SessionError("LOGIN_MISSING")  # no login in the profile

    api.progress = rejecting
    miner.renew = renew
    paste = asyncio.create_task(miner.accept_cookies(cookie("pasted")))
    await checking.wait()
    auth = asyncio.create_task(miner._handle_auth())
    await asyncio.sleep(0.01)
    release.set()
    await asyncio.gather(paste, auth, return_exceptions=True)
    assert not miner.sessions.present


@pytest.mark.parametrize("renewal", ["fails", "succeeds"])
async def test_valid_paste_in_flight_survives_expiry_of_the_old_token(tmp_path, renewal):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)  # the pass that failed used the expired "x"
    checking, release = asyncio.Event(), asyncio.Event()

    async def accepting(campaigns):
        checking.set()
        await release.wait()

    async def renew(*, seed=None):
        if renewal == "fails":
            raise RuntimeError("no login in the profile")
        return cookie("renewed")

    api.progress = accepting
    miner.renew = renew
    paste = asyncio.create_task(miner.accept_cookies(cookie("pasted")))
    await checking.wait()
    auth = asyncio.create_task(miner._handle_auth("x"))
    await asyncio.sleep(0.01)
    release.set()
    await asyncio.gather(paste, auth)
    assert miner.sessions.token() == "pasted"


async def test_stall_status_is_zero_once_progress_moved(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    async with running(miner):
        await until(lambda: miner.state == "watching")
        miner.clock[0] = 240.0
        miner._reward().progress = 0.5  # polled progress the detector has not seen yet
        assert miner.stall_status() == (0.0, 600)


async def test_skip_reasons_cleared_when_stopped(tmp_path):
    api = FakeAPI([camp("c1")], {"a": ChannelInfo("a", 1, None, False, [])})
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "idle")
        assert miner.skipped
        miner.stop()
        await until(lambda: miner.state == "stopped")
    assert miner.skipped == {}


async def test_enabling_a_campaign_reselects_at_next_poll(tmp_path):
    channels = {"a": ChannelInfo("a", 1, 2, True, [7]), "b": ChannelInfo("b", 3, 4, True, [8])}
    api = FakeAPI([camp("c1", 2), camp("c2", 48, channels=("b",), category=8)], channels)
    miner = build(tmp_path, api)
    miner.settings.disabled_campaigns = ["c1"]
    miner.refresh_every = 5
    async with running(miner):
        await until(lambda: miner.target is not None and miner.target.campaign.id == "c2")
        await until(lambda: miner.state == "watching")
        miner.set_enabled("c1", True)  # ends first, so it wins again
        await until(lambda: miner.target is not None and miner.target.campaign.id == "c1")


async def test_unknown_campaign_does_not_set_reselect(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    with pytest.raises(KeyError):
        miner.set_enabled("nope", True)
    assert miner._reselect is False


@pytest.mark.parametrize("fail", ["dump", "replace"])
def test_failed_claim_save_leaves_no_temp_file(tmp_path, monkeypatch, caplog, fail):
    miner = build(tmp_path, FakeAPI([]))
    miner.history_path = tmp_path / "data" / "claims.json"

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("src.miner.json.dump" if fail == "dump" else "src.miner.os.replace", boom)
    miner._record_claim(camp("c1"), Reward("r", "Skin", "", 60))
    assert list((tmp_path / "data").iterdir()) == []
    assert miner.claims[0]["reward"] == "Skin"  # memory keeps it


def test_deeply_nested_claim_history_is_treated_as_damaged(tmp_path):
    path = tmp_path / "claims.json"
    path.write_text("[" * 200000)
    miner = build(tmp_path, FakeAPI([]))
    miner.history_path = path
    assert miner._load_claims() == []


async def test_followed_set_is_kept_from_refresh(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    async with running(miner):
        await until(lambda: miner.state == "watching")
        assert miner.followed == {"a"}


async def test_followed_failure_keeps_the_last_good_set(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.followed == {"a"})
        api.followed_error = KickError(403)
        await asyncio.sleep(0.15)  # several refresh passes
    assert miner.followed == {"a"}  # a flaky endpoint must not flip the channel order


@pytest.mark.parametrize("error", [AuthError(401), KickError(500)])
async def test_followed_failure_keeps_session_and_mining(tmp_path, error, caplog):
    api = FakeAPI([camp("c1")])
    api.followed_error = error
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await asyncio.sleep(0.15)  # several refresh passes
        assert miner.state == "watching" and miner.sessions.present
    assert miner.followed == set() and miner.login.calls == 0
    assert len([r for r in caplog.records if "followed" in r.getMessage().lower()]) == 1


async def test_same_names_with_different_reward_ids_are_both_recorded(tmp_path):
    api = FakeAPI([camp("c1", rewards=[Reward("a", "Skin", "", 60), Reward("b", "Skin", "", 60)])])
    api.claimed = {"a", "b"}
    miner = build(tmp_path, api)
    await miner._refresh()
    assert sorted(c["reward_id"] for c in miner.claims) == ["a", "b"]
    await miner._refresh()
    assert len(miner.claims) == 2


async def test_renamed_reward_with_same_id_is_not_recorded_again(tmp_path):
    api = FakeAPI([camp("c1", rewards=[Reward("a", "New name", "", 60)])])
    api.claimed = {"a"}
    miner = build(tmp_path, api)
    miner.claims = [{"at": "t", "campaign": "c1", "reward": "Old name", "reward_id": "a"}]
    await miner._refresh()
    assert len(miner.claims) == 1


async def test_set_mining_saves_and_reselects_to_listed_game(tmp_path):
    channels = {"a": ChannelInfo("a", 1, 2, True, [7]), "b": ChannelInfo("b", 3, 4, True, [8])}
    api = FakeAPI([camp("c1", 2), camp("c2", 48, channels=("b",), category=8)], channels)
    miner = build(tmp_path, api)
    miner.refresh_every = 5
    async with running(miner):
        await until(lambda: miner.target is not None and miner.target.campaign.id == "c1")
        miner.set_mining([{"id": 8, "name": "Other"}], "skip", "priority", False)
        await until(lambda: miner.target is not None and miner.target.campaign.id == "c2")
    saved = Settings.load(tmp_path / "settings.json")
    assert saved.game_order == [{"id": 8, "name": "Other"}] and saved.unlisted == "skip"
    assert miner.skipped.get("c1") == "not in your priority list"


async def test_set_mining_rolls_back_when_save_fails(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))

    def broken(path):
        raise OSError("disk full")

    miner.settings.save = broken
    with pytest.raises(OSError):
        miner.set_mining([{"id": 7, "name": "G"}], "skip", "priority", False)
    assert miner.settings.game_order == [] and miner.settings.unlisted == "mine"


def moving_clock(miner):
    """A clock that follows real time from NOW, so a short pause really elapses."""
    start = time.monotonic()
    miner.now = lambda: NOW + timedelta(seconds=time.monotonic() - start)
    return start


async def test_pause_stops_watch_then_resumes_by_itself(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    moving_clock(miner)
    miner.refresh_every = 60  # a resume at the refresh interval would be too late
    async with running(miner):
        await until(lambda: miner.state == "watching")
        miner.pause(miner.now() + timedelta(seconds=0.3))
        await until(lambda: miner.state == "paused")
        assert miner.target is None and miner.viewers[0].cancelled
        assert Settings.load(tmp_path / "settings.json").paused_until != ""
        await until(lambda: miner.state == "watching")
    assert len(miner.viewers) == 2
    assert miner.settings.paused_until == ""
    assert Settings.load(tmp_path / "settings.json").paused_until == ""


async def test_pause_in_the_past_is_ignored_at_start(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.settings.paused_until = (NOW - timedelta(hours=1)).isoformat()
    async with running(miner):
        await until(lambda: miner.state == "watching")
    assert miner.settings.paused_until == ""


async def test_pause_survives_restart(tmp_path):
    first = build(tmp_path, FakeAPI([camp("c1")]))
    first.pause(NOW + timedelta(hours=1))
    second = build(tmp_path, FakeAPI([camp("c1")]))
    second.settings = Settings.load(tmp_path / "settings.json")
    async with running(second):
        await until(lambda: second.state == "paused")
        await asyncio.sleep(0.1)
        assert second.state == "paused" and second.viewers == []


async def test_start_and_stop_clear_the_pause(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    async with running(miner):
        await until(lambda: miner.state == "watching")
        miner.pause(NOW + timedelta(hours=1))
        await until(lambda: miner.state == "paused")
        miner.start()
        await until(lambda: miner.state == "watching")
        assert miner.settings.paused_until == ""
        miner.pause(NOW + timedelta(hours=1))
        await until(lambda: miner.state == "paused")
        miner.stop()
        await until(lambda: miner.state == "stopped")
        assert miner.settings.paused_until == ""


async def test_pause_rolls_back_when_save_fails(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))

    def broken(path):
        raise OSError("disk full")

    miner.settings.save = broken
    with pytest.raises(OSError):
        miner.pause(NOW + timedelta(hours=1))
    assert miner.settings.paused_until == ""


async def test_reload_forces_refresh_and_rate_limits(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "watching")
        first = miner.last_refresh
        assert miner.reload() == 30  # the refresh just made started under 30 s ago
        miner.clock[0] += 31
        miner.now = lambda: NOW + timedelta(seconds=5)
        assert miner.reload() == 0
        await until(lambda: miner.last_refresh != first)
        assert miner.reload() == 30
        miner.clock[0] += 12
        assert miner.reload() == 18


async def test_idle_reason_names_the_priority_list_when_it_skips_campaigns(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.settings.game_order = [{"id": 99, "name": "Other"}]
    miner.settings.unlisted = "skip"
    miner.settings.idle_watch = False  # the followed "a" is live: an idle watch adds to the reason
    async with running(miner):
        await until(lambda: miner.state == "idle")
    assert miner.reason == "Every campaign left to mine is of a game not on your priority list"


async def test_repeated_claim_401_after_renewal_backs_off(tmp_path):
    # claim answers 401 while progress works: renewal must not run on every pass
    api = FakeAPI([camp("c1", rewards=[Reward("r1", "R", "", 60, progress=1.0)])])

    async def claim(campaign, reward):
        raise AuthError(401)

    api.claim = claim
    renews = []

    async def renew(*, seed=None):
        renews.append(1)
        await asyncio.sleep(0.01)  # yield, or the unfixed loop never lets the test end
        return COOKIES

    miner = build(tmp_path, api, renew=renew)
    frozen_clock(miner)
    async with running(miner):
        await asyncio.sleep(0.3)
    assert len(renews) == 1  # later 401s do not renew again (the session ends instead)


def test_bad_claim_rows_are_dropped_and_original_kept(tmp_path, caplog):
    path = tmp_path / "claims.json"
    good = {"at": "t", "campaign": "A", "reward": "R"}
    raw = json.dumps([good, {"at": "t", "campaign": "A", "reward": None}, good | {"reward": "R2"}])
    path.write_text(raw)
    with caplog.at_level("WARNING", logger="src.miner"):
        miner = build(tmp_path, FakeAPI([]))
        miner.history_path = path
        miner.claims = miner._load_claims()
    assert [c["reward"] for c in miner.claims] == ["R", "R2"]
    assert [r.getMessage() for r in caplog.records] == ["Ignoring 1 invalid claim history rows"]
    assert not (tmp_path / "claims.json.bad").exists()  # copied on the first save, not on load
    c = camp("c9")
    miner._record_claim(c, c.rewards[0])
    assert (tmp_path / "claims.json.bad").read_text() == raw
    assert len(json.loads(path.read_text())) == 3
    miner._record_claim(c, c.rewards[0])
    assert (tmp_path / "claims.json.bad").read_text() == raw  # only the first save copies


def test_crash_log_has_frames_but_not_message(caplog):
    from src.miner import log_crash

    try:
        raise ValueError("SECRET" + "TEXT")  # the frame shows this line, not the joined message
    except ValueError as error:
        with caplog.at_level("ERROR"):
            log_crash(error)
    text = caplog.records[0].getMessage()
    assert "ValueError" in text and "test_crash_log_has_frames" in text and "SECRETTEXT" not in text


async def test_set_blocked_saves_and_moves_off_the_blocked_channel(tmp_path):
    channels = {"a": ChannelInfo("a", 1, 2, True, [7]), "b": ChannelInfo("b", 3, 4, True, [7])}
    miner = build(tmp_path, FakeAPI([camp("c1", channels=("a", "b"))], channels))
    miner.refresh_every = 5
    async with running(miner):
        await until(lambda: miner.target is not None and miner.target.channel.slug == "a")
        miner.set_blocked(["a"])
        await until(lambda: miner.target is not None and miner.target.channel.slug == "b")
    assert Settings.load(tmp_path / "settings.json").blocked_channels == ["a"]


async def test_blocking_the_only_channel_leaves_the_campaign_until_it_is_unblocked(tmp_path):
    channels = {"a": ChannelInfo("a", 1, 2, True, [7]), "b": ChannelInfo("b", 3, 4, True, [7])}
    campaigns = [camp("c1", channels=("a",)), camp("c2", 48, channels=("b",))]
    miner = build(tmp_path, FakeAPI(campaigns, channels))
    miner.refresh_every = 5
    async with running(miner):
        await until(lambda: miner.target is not None and miner.target.campaign.id == "c1")
        miner.set_blocked(["a"])
        await until(lambda: miner.target is not None and miner.target.campaign.id == "c2")
        assert miner.skipped["c1"] == "all its channels are blocked"  # shown while c2 is mined
        assert [c.id for c in miner.queue()] == ["c2"]
        miner.set_blocked([])
        await until(lambda: miner.target is not None and miner.target.campaign.id == "c1")


async def test_set_blocked_and_ignored_roll_back_when_save_fails(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))

    def broken(path):
        raise OSError("disk full")

    miner.settings.save = broken
    with pytest.raises(OSError):
        miner.set_blocked(["a"])
    with pytest.raises(OSError):
        miner.set_ignored(["Hoodie"])
    assert miner.settings.blocked_channels == [] and miner.settings.ignored_rewards == []


async def test_ignored_reward_is_not_claimed_or_watched(tmp_path):
    rewards = [Reward("r1", "Hoodie", "", 60), Reward("r2", "Cap", "", 60)]
    api = FakeAPI([camp("c1", rewards=rewards)])
    api.progress_minutes = {"r1": 1.0}
    miner = build(tmp_path, api)
    miner.set_ignored(["hoodie"])
    async with running(miner):
        await until(lambda: miner.target is not None)
        await asyncio.sleep(0.2)
        assert miner.target.reward.id == "r2"
    assert api.claims == []


async def test_ignoring_the_watched_reward_moves_the_watch(tmp_path):
    api = FakeAPI(
        [
            camp("c1", 2, rewards=[Reward("r1", "Hoodie", "", 60)]),
            camp("c2", 48, rewards=[Reward("r2", "Cap", "", 60)]),
        ]
    )
    miner = build(tmp_path, api)
    miner.refresh_every = 5
    async with running(miner):
        await until(lambda: miner.target is not None and miner.target.campaign.id == "c1")
        miner.set_ignored(["Hoodie"])
        await until(lambda: miner.target is not None and miner.target.campaign.id == "c2")
    assert miner.skipped["c1"] == "all remaining rewards are ignored"


async def test_idle_reason_when_every_channel_is_blocked(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.settings.blocked_channels = ["a"]
    async with running(miner):
        await until(lambda: miner.state == "idle")
    assert miner.reason == "Every channel of the enabled campaigns is blocked"


async def test_idle_reason_when_every_remaining_reward_is_ignored(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1", rewards=[Reward("r1", "Hoodie", "", 60)])]))
    miner.settings.ignored_rewards = ["Hoodie"]
    miner.settings.idle_watch = False  # the followed "a" is live: an idle watch adds to the reason
    async with running(miner):
        await until(lambda: miner.state == "idle")
    assert miner.reason == "Every remaining reward is ignored"


async def test_idle_reason_when_blocked_and_ignored_together(tmp_path):
    rewards = [Reward("r1", "Hoodie", "", 60)]
    api = FakeAPI([camp("c1", channels=("b",), rewards=rewards), camp("c2", channels=("a",))])
    miner = build(tmp_path, api)
    miner.settings.ignored_rewards = ["Hoodie"]
    miner.settings.blocked_channels = ["a"]
    async with running(miner):
        await until(lambda: miner.state == "idle")
    assert miner.reason == "Blocked channels and ignored rewards leave nothing to watch"


async def test_claim_401_after_renewals_ends_in_needs_login_and_stops_renewing(tmp_path):
    api = FakeAPI([camp("c1", rewards=[Reward("r1", "R", "", 60, progress=1.0)])])

    async def claim(campaign, reward):
        raise AuthError(401)

    api.claim = claim
    renews = []

    async def renew(*, seed=None):
        renews.append(1)
        await asyncio.sleep(0.01)
        return COOKIES

    miner = build(tmp_path, api, renew=renew)
    miner.refresh_every = 0.2
    async with running(miner):
        await until(lambda: miner.state == "needs_login")
        await asyncio.sleep(0.3)
    assert len(renews) == 1 and not miner.sessions.present


async def test_successful_pass_resets_the_401_streak(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner._auth_streak = 2
    async with running(miner):
        await until(lambda: miner.state == "watching")
    assert miner._auth_streak == 0


async def test_claims_bad_copy_survives_unreadable_claims_and_old_bad(tmp_path):
    path = tmp_path / "claims.json"
    path.write_text(json.dumps([{"at": "t", "campaign": "A", "reward": None}]))
    (tmp_path / "claims.json.bad").write_text("old")
    (tmp_path / "claims.json.bad").chmod(0o444)  # read-only stale copy
    miner = build(tmp_path, FakeAPI([]))
    miner.history_path = path
    miner.claims = miner._load_claims()
    path.chmod(0)  # unreadable original: copying it would raise PermissionError
    c = camp("c9")
    miner._record_claim(c, c.rewards[0])
    path.chmod(0o600)
    # Not replaced while it could not be copied; the refresh after that saves it.
    assert json.loads(path.read_text())[0]["campaign"] == "A" and miner._claims_dirty
    await miner._refresh()
    assert json.loads(path.read_text())[0]["campaign"] == "c9" and not miner._claims_dirty
    assert (tmp_path / "claims.json.bad").read_text() == "old"
    assert not miner._backup_claims


async def test_idle_reason_with_every_campaign_disabled_is_not_blocked(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.settings.disabled_campaigns = ["c1"]
    async with running(miner):
        await until(lambda: miner.state == "idle")
    assert "blocked" not in miner.reason


def test_claims_backup_when_bad_name_is_a_directory(tmp_path):
    path = tmp_path / "claims.json"
    path.write_text("{damaged")
    (tmp_path / "claims.json.bad").mkdir()
    miner = build(tmp_path, FakeAPI([]))
    miner.history_path = path
    miner.claims = miner._load_claims()
    c = camp("c9")
    miner._record_claim(c, c.rewards[0])
    assert json.loads(path.read_text())[0]["campaign"] == "c9"
    assert [p.read_text() for p in tmp_path.glob("claims.json.bad.*")] == ["{damaged"]


async def test_idle_reason_while_the_channel_search_cools_down(tmp_path):
    api = FakeAPI([camp("c1", channels=())])

    async def refused(category_id, limit=24):
        raise KickError(403)

    api.live_in_category = refused
    miner = build(tmp_path, api)
    miner.refresh_every = 0.05
    async with running(miner):
        await until(lambda: "10 minutes" in (miner.reason or ""))
    assert miner.reason.startswith("Kick refused the channel search")


async def test_idle_reason_mentions_a_refused_search_next_to_other_reasons(tmp_path):
    api = FakeAPI([camp("c1", channels=()), camp("c2", category=8)])

    async def refused(category_id, limit=24):
        raise KickError(403)

    api.live_in_category = refused
    miner = build(tmp_path, api)
    miner.refresh_every = 0.05
    async with running(miner):
        await until(lambda: "within 10 minutes" in (miner.reason or ""))
    assert miner.reason.startswith("No live channel for any enabled campaign")


def count_campaign_calls(api):
    calls = []
    original = api.campaigns

    async def counted():
        calls.append(1)
        return await original()

    api.campaigns = counted
    return calls


async def test_settings_changes_reselect_from_the_cache_without_asking_kick(tmp_path):
    api = FakeAPI([camp("c1")])
    calls = count_campaign_calls(api)
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "watching")
        for i in range(20):
            miner.set_blocked([f"x{i}"])
            await asyncio.sleep(0.03)  # longer than a poll, so every change reaches the loop
    assert len(calls) <= 1


async def test_blocking_the_watched_channel_still_moves_off_it_without_a_refresh(tmp_path):
    channels = {"a": ChannelInfo("a", 1, 2, True, [7]), "b": ChannelInfo("b", 3, 4, True, [7])}
    api = FakeAPI([camp("c1", channels=("a", "b"))], channels)
    calls = count_campaign_calls(api)
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.target is not None and miner.target.channel.slug == "a")
        miner.set_blocked(["a"])
        await until(lambda: miner.target is not None and miner.target.channel.slug == "b")
    assert len(calls) == 1


async def test_a_settings_change_refreshes_once_the_last_refresh_is_old(tmp_path):
    api = FakeAPI([camp("c1")])
    calls = count_campaign_calls(api)
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "watching")
        miner.clock[0] += 31
        miner.set_blocked(["x"])
        await until(lambda: len(calls) == 2)


def test_two_damaged_claim_files_are_both_kept(tmp_path):
    path = tmp_path / "claims.json"
    for text in ("{first", "{second"):
        path.write_text(text)
        miner = build(tmp_path, FakeAPI([]))
        miner.history_path = path
        miner.claims = miner._load_claims()
        c = camp("c9")
        miner._record_claim(c, c.rewards[0])
    kept = [p.read_text() for p in tmp_path.glob("claims.json.bad*")]
    assert sorted(kept) == ["{first", "{second"]


async def test_failed_refresh_is_not_reused_by_a_settings_change(tmp_path):
    api = FakeAPI([camp("c1")])
    calls = count_campaign_calls(api)
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "watching")
        miner.clock[0] += 31

        async def refused():
            calls.append(1)
            raise KickError(500)

        api.campaigns = refused
        assert miner.reload() == 0
        await until(lambda: miner.state == "idle")
        assert len(calls) == 2
        miner.set_blocked(["x"])  # a failed refresh is neither reused nor retried at once
        await asyncio.sleep(0.1)
        assert len(calls) == 2
        assert miner.reason == "Kick unavailable (500), retrying"


async def test_settings_change_does_not_reuse_campaigns_of_a_signed_out_account(tmp_path):
    api = FakeAPI([camp("c1")])
    calls = count_campaign_calls(api)
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await miner.logout()
        await until(lambda: miner.state == "needs_login")
        miner.set_blocked(["x"])  # signed out: sets the cache flag, the loop goes back to sleep
        await asyncio.sleep(0.05)
        await miner.accept_cookies([{"name": "session_token", "domain": ".kick.com", "value": "y"}])
        await until(lambda: len(calls) == 2)


async def test_settings_change_during_a_refresh_does_not_skip_the_next_timed_refresh(tmp_path):
    api = FakeAPI([camp("c1")])
    calls = count_campaign_calls(api)
    api.gate = asyncio.Event()
    miner = build(tmp_path, api)
    miner.refresh_every = 0.3
    async with running(miner):
        await until(lambda: api.waiting)
        miner.set_blocked(["x"])  # arrives while the first refresh is in flight
        api.gate.set()
        # The first timed pass (0.3 s) asks Kick; with the leak it is skipped and the next one (0.6 s) asks.
        await until(lambda: len(calls) >= 2, timeout=0.5)


async def test_refused_refresh_is_not_retried_by_settings_changes(tmp_path):
    api = FakeAPI([camp("c1")])
    calls = count_campaign_calls(api)
    real = api.campaigns

    async def refusing():
        calls.append(1)
        raise KickError(403)

    api.campaigns = refusing
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "idle")
        for i in range(10):
            miner.set_blocked([f"x{i}"])
            await asyncio.sleep(0.02)
        assert len(calls) == 1 and miner.state == "idle" and "403" in miner.reason
        api.campaigns = real
        miner.clock[0] += 31
        assert miner.reload() == 0  # reload and a new session still refresh at once
        await until(lambda: miner.state == "watching")


async def test_refused_refresh_new_session_refreshes_at_once(tmp_path):
    api = FakeAPI([camp("c1")])
    real = api.campaigns
    n = []

    async def refusing():
        n.append(1)
        raise KickError(403)

    api.campaigns = refusing
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "idle")
        api.campaigns = real
        await miner.accept_cookies(COOKIES + [{"name": "new", "value": "1", "domain": "kick.com"}])
        await until(lambda: miner.state == "watching")


async def test_cached_settings_changes_do_not_repeat_unlinked_claims(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    api.claim_result = ClaimResult(False, "https://x")
    calls = []
    real = api.claim

    async def counting(campaign, reward):
        calls.append(1)
        return await real(campaign, reward)

    api.claim = counting
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: len(calls) >= 1)
        await asyncio.sleep(0.1)
        base = len(calls)
        for i in range(10):
            miner.set_blocked([f"x{i}"])
            await asyncio.sleep(0.03)
        assert len(calls) == base
        miner.clock[0] += 301  # also past the wait after a refused claim
        miner.set_blocked(["y"])  # old refresh: a real refresh pass retries it
        await until(lambda: len(calls) == base + 1)


async def test_blocking_the_watched_channel_during_a_backoff_stops_the_watch(tmp_path):
    api = FakeAPI([camp("c1")])
    polls = []
    real = api.progress

    async def progress(campaigns):
        polls.append(1)
        if len(polls) == 3:  # a poll inside the watch fails
            raise KickError(500)
        return await real(campaigns)

    api.progress = progress
    miner = build(tmp_path, api)
    miner.refresh_every = 5
    async with running(miner):
        await until(lambda: miner.state == "idle" and "500" in miner.reason)
        watch = miner.viewers[-1]
        miner.set_blocked(["a"])
        await until(lambda: watch.cancelled)


async def test_a_settings_change_during_a_backoff_reaches_the_dashboard(tmp_path):
    api = FakeAPI([camp("c1")])
    polls = []
    real = api.progress

    async def progress(campaigns):
        polls.append(1)
        if len(polls) == 3:  # a poll inside the watch fails
            raise KickError(500)
        return await real(campaigns)

    api.progress = progress
    miner = build(tmp_path, api)
    miner.refresh_every = 5
    async with running(miner):
        await until(lambda: miner.state == "idle" and "500" in miner.reason)
        pushed = []
        miner.on_change = lambda: pushed.append(miner.target)
        miner.set_preferred("c1", True)
        assert pushed  # sent at the save, not by the next pass
        miner.set_blocked(["a"])
        await until(lambda: pushed[-1] is None)  # and again once the watch has stopped


async def test_pasting_the_same_session_after_a_settings_change_ends_the_backoff(tmp_path):
    api = FakeAPI([camp("c1")])
    calls, real = [], api.campaigns

    async def campaigns():
        calls.append(1)
        if len(calls) == 1:
            raise KickError(500)
        return await real()

    api.campaigns = campaigns
    miner = build(tmp_path, api)
    miner.refresh_every = 5
    async with running(miner):
        await until(lambda: miner.state == "idle")
        miner.set_blocked(["x"])
        await miner.accept_cookies(COOKIES)
        await until(lambda: len(calls) == 2)


async def test_skipping_the_watched_game_during_a_backoff_stops_the_watch(tmp_path):
    api = FakeAPI([camp("c1")])
    polls = []
    real = api.progress

    async def progress(campaigns):
        polls.append(1)
        if len(polls) == 3:  # a poll inside the watch fails
            raise KickError(500)
        return await real(campaigns)

    api.progress = progress
    miner = build(tmp_path, api)
    miner.refresh_every = 5
    async with running(miner):
        await until(lambda: miner.state == "idle" and "500" in miner.reason)
        watch = miner.viewers[-1]
        miner.set_mining(
            [{"id": 7, "name": "G"}, {"id": 8, "name": "Other"}], "skip", "priority", False
        )
        await asyncio.sleep(0.2)
        assert not watch.cancelled  # its game is still listed
        miner.set_mining([{"id": 8, "name": "Other"}], "skip", "priority", False)
        await until(lambda: watch.cancelled)


async def test_set_channel_reselects_and_the_pick_uses_it(tmp_path):
    channels = {"a": ChannelInfo("a", 1, 2, True, [7]), "b": ChannelInfo("b", 3, 4, True, [7])}
    miner = build(tmp_path, FakeAPI([camp("c1", channels=("a", "b"))], channels))
    miner.refresh_every = 5
    async with running(miner):
        await until(lambda: miner.target is not None and miner.target.channel.slug == "a")
        miner.set_channel("c1", "b")
        assert miner._reselect
        await until(lambda: miner.target is not None and miner.target.channel.slug == "b")
        miner.set_channel("c1", "")
        assert miner.settings.channel_overrides == {}
    with pytest.raises(KeyError):
        miner.set_channel("nope", "b")
    assert Settings.load(tmp_path / "settings.json").channel_overrides == {}


async def test_set_channel_wakes_the_miner_only_after_a_saved_pick(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.campaigns = [camp("c1")]
    miner.set_channel("c1", "b")
    assert miner._wake.is_set()
    miner._wake.clear()

    def broken(path):
        raise OSError("disk full")

    miner.settings.save = broken
    with pytest.raises(OSError):
        miner.set_channel("c1", "c")
    assert not miner._wake.is_set()


async def test_new_watch_is_logged_once_per_target(tmp_path, caplog):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.refresh_every = 0.05
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: miner.target is not None)
            await asyncio.sleep(0.3)  # several same-watch refreshes
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Watching ")]
    assert len(lines) == 1
    assert lines[0] == "Watching a for c1 (followed)"  # the fake follows "a"


async def test_set_channel_rolls_back_when_save_fails(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.campaigns = [camp("c1")]
    miner.settings.channel_overrides = {"c1": "a"}

    def broken(path):
        raise OSError("disk full")

    miner.settings.save = broken
    with pytest.raises(OSError):
        miner.set_channel("c1", "b")
    assert miner.settings.channel_overrides == {"c1": "a"}
    with pytest.raises(OSError):
        miner.set_channel("c1", "")
    assert miner.settings.channel_overrides == {"c1": "a"}


async def test_followed_loaded_after_first_success_and_kept_on_failure(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    assert miner.followed_loaded is False
    await miner._refresh_followed()
    assert miner.followed_loaded is True

    api.followed_error = KickError(500)
    await miner._refresh_followed()
    assert miner.followed_loaded is True


def two_channels():
    return {"a": ChannelInfo("a", 1, 2, True, [7]), "b": ChannelInfo("b", 3, 4, True, [7])}


async def test_lost_connection_offline_switches_now(tmp_path, caplog):
    caplog.set_level("INFO", logger="src.miner")
    api = FakeAPI([camp("c1", channels=("a", "b"))], two_channels())
    miner = build(tmp_path, api)
    miner.refresh_every = miner.poll_every = 120  # only a lost connection may end the wait
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.channels["a"] = ChannelInfo("a", 1, None, False, [7])
        calls = len(api.channel_calls)
        miner.clock[0] += 10
        miner.viewers[0].lost.set()
        await until(lambda: len(miner.viewers) == 2)
        assert miner.clock[0] < 20
        assert api.channel_calls[calls] == "a"  # the one liveness check
        assert miner.target.channel.slug == "b"
    assert miner.viewers[0].cancelled
    assert "a went offline, picking the next channel" in caplog.text


async def test_lost_connection_live_keeps_watch(tmp_path, caplog):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.refresh_every = miner.poll_every = 120
    async with running(miner):
        await until(lambda: miner.state == "watching")
        calls, progress = len(api.channel_calls), api.progress_calls
        miner.viewers[0].lost.set()
        await until(lambda: len(api.channel_calls) > calls)
        await asyncio.sleep(0.05)
        assert len(miner.viewers) == 1 and not miner.viewers[0].cancelled
        assert api.progress_calls == progress and api.claims == []
        assert len(api.channel_calls) == calls + 1
    assert "went offline" not in caplog.text


async def test_lost_connections_capped(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.refresh_every = miner.poll_every = 120
    async with running(miner):
        await until(lambda: miner.state == "watching")
        calls = len(api.channel_calls)
        for _ in range(5):
            miner.viewers[0].lost.set()
            await asyncio.sleep(0.02)
        assert len(api.channel_calls) == calls + 1
        miner.clock[0] += 12  # LIVENESS_EVERY has passed
        miner.viewers[0].lost.set()
        await until(lambda: len(api.channel_calls) == calls + 2)


async def test_wake_does_not_shorten_refresh(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.refresh_every, miner.poll_every = 0.5, 0.2
    async with running(miner):
        await until(lambda: miner.state == "watching")
        passes = api.campaign_calls
        for _ in range(5):  # five wakes would add up to 1.0 s of polls under the old count
            miner.viewers[0].lost.set()
            await asyncio.sleep(0.02)
        assert api.campaign_calls == passes
        assert len(miner.viewers) == 1 and not miner._cache_ok


async def test_late_lost_callback_is_ignored(tmp_path):
    api = FakeAPI([camp("c1", channels=("a", "b"))], two_channels())
    miner = build(tmp_path, api)
    miner.refresh_every = miner.poll_every = 120
    async with running(miner) as task:
        await until(lambda: miner.state == "watching")
        old = miner.viewers[0]
        api.channels["a"] = ChannelInfo("a", 1, None, False, [7])
        miner.clock[0] += 13
        old.lost.set()  # a is offline: the lost wake switches to b
        await until(lambda: len(miner.viewers) == 2 and miner.state == "watching")
        calls = len(api.channel_calls)
        miner.clock[0] += 13

        async def late():
            old.on_lost()

        await asyncio.create_task(late())  # a callback from the replaced watch, in another task
        await asyncio.sleep(0.05)
        assert "b" not in api.channel_calls[calls:]
        assert not task.done()


async def test_lost_connection_does_not_end_kick_backoff(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.refresh_every, miner.poll_every = 1.0, 0.4
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.campaigns_error = True
        await until(lambda: miner.state == "idle", timeout=3)
        calls = api.campaign_calls
        for _ in range(5):
            miner.viewers[0].lost.set()
            await asyncio.sleep(0.05)
        assert api.campaign_calls == calls  # the drops leave the backoff alone


async def test_drop_before_stop_does_not_shorten_idle_sleep(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.refresh_every, miner.poll_every = 1.0, 0.4
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.gate = asyncio.Event()
        await until(lambda: api.waiting, timeout=3)  # the timed refresh holds
        api.channels["a"] = ChannelInfo("a", 1, None, False, [7])
        miner.viewers[0].lost.set()
        await asyncio.sleep(0.02)
        calls = api.campaign_calls
        api.gate.set()
        api.gate = None
        await until(lambda: miner.state == "idle", timeout=3)
        await asyncio.sleep(0.3)
        assert api.campaign_calls - calls == 1  # the next pass only, no wake left over


async def test_lost_check_error_keeps_the_watch_and_skips_the_backoff(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.refresh_every = miner.poll_every = 120
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.channel_error = True  # Kick answers 500 to the liveness check
        calls = len(api.channel_calls)
        miner.viewers[0].lost.set()
        await until(lambda: len(api.channel_calls) > calls)
        await asyncio.sleep(0.1)
        assert miner.state == "watching" and "idle" not in miner.states
        assert len(miner.viewers) == 1 and not miner.viewers[0].cancelled


async def test_lost_check_auth_error_reaches_auth_handling(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.refresh_every = miner.poll_every = 120
    async with running(miner):
        await until(lambda: miner.state == "watching")

        async def refused(slug):
            raise AuthError(401)

        api.channel = refused
        miner.viewers[0].lost.set()
        await until(lambda: miner.state == "needs_login")  # no renewal here: the session clears


async def test_drop_inside_the_window_is_checked_when_the_window_ends(tmp_path, monkeypatch):
    monkeypatch.setattr("src.miner.LIVENESS_EVERY", 0.4)
    api = FakeAPI([camp("c1", channels=("a", "b"))], two_channels())
    miner = build(tmp_path, api)
    miner.refresh_every = miner.poll_every = 120  # only the lost-connection check may act
    async with running(miner):
        await until(lambda: miner.state == "watching")
        miner.viewers[0].lost.set()  # first drop: checked at once
        await asyncio.sleep(0.1)
        api.channels["a"] = ChannelInfo("a", 1, None, False, [7])
        calls = len(api.channel_calls)
        miner.viewers[0].lost.set()  # second drop, inside the window: not thrown away
        await asyncio.sleep(0.15)
        assert len(miner.viewers) == 1 and len(api.channel_calls) == calls
        await until(lambda: len(miner.viewers) == 2)
        assert miner.target.channel.slug == "b"


async def test_drops_inside_the_window_give_one_more_check_after_it(tmp_path, monkeypatch):
    monkeypatch.setattr("src.miner.LIVENESS_EVERY", 0.3)
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.refresh_every = miner.poll_every = 120
    async with running(miner):
        await until(lambda: miner.state == "watching")
        calls = len(api.channel_calls)
        for _ in range(5):
            miner.viewers[0].lost.set()
            await asyncio.sleep(0.02)
        assert len(api.channel_calls) == calls + 1
        await until(lambda: len(api.channel_calls) == calls + 2)
        await asyncio.sleep(0.5)
        assert len(api.channel_calls) == calls + 2  # one window, one check; no more drops


async def test_drop_during_a_poll_is_checked_right_after_it(tmp_path, monkeypatch):
    monkeypatch.setattr("src.miner.LIVENESS_EVERY", 0)  # the window never defers here
    api = FakeAPI([camp("c1")])
    started = asyncio.Event()
    real = api.progress

    async def slow(campaigns):
        started.set()
        await asyncio.sleep(0.2)
        await real(campaigns)

    miner = build(tmp_path, api)
    miner.refresh_every, miner.poll_every = 120, 0.5
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.progress = slow
        await asyncio.wait_for(started.wait(), 3)
        calls = len(api.channel_calls)
        miner.viewers[0].lost.set()  # the poll is not asleep: no wake, only the flag
        await until(lambda: len(api.channel_calls) > calls, timeout=1)  # the poll's own check
        await asyncio.sleep(0.1)  # the next poll is 0.3 s away
        assert len(api.channel_calls) == calls + 2  # plus the pending drop's check


async def test_stop_watch_clears_a_pending_drop(tmp_path):
    api = FakeAPI([camp("c1", channels=("a", "b"))], two_channels())
    miner = build(tmp_path, api)
    miner.refresh_every = miner.poll_every = 120
    async with running(miner):
        await until(lambda: miner.state == "watching")
        miner.viewers[0].lost.set()  # checked at once
        await asyncio.sleep(0.05)
        miner.viewers[0].lost.set()  # inside the window: stays pending
        await asyncio.sleep(0.05)
        assert miner._lost
        api.channels["a"] = ChannelInfo("a", 1, None, False, [7])
        before = len(api.channel_calls)
        miner.set_preferred("c1", True)  # reselect: a is offline, b takes over
        await until(lambda: len(miner.viewers) == 2 and miner.state == "watching")
        assert not miner._lost
        await asyncio.sleep(0.15)
        # the pick looked up a (offline) and b; a stale drop would add a check of b
        assert api.channel_calls[before:] == ["a", "b"]


async def test_channels_are_refreshed_by_every_pick(tmp_path):
    api = FakeAPI([camp("c1", channels=("a", "b"))])
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        assert [(c.slug, c.live, c.viewers) for c in miner.channels] == [
            ("a", True, None),
            ("b", None, None),
        ]
        assert miner.channels_at == NOW
        later = NOW + timedelta(minutes=5)
        miner.now = lambda: later
        api.channels["a"] = ChannelInfo("a", 1, 2, True, [7], "A", "NEW", 5000)
        await until(lambda: miner.channels_at == later)  # a same-watch pick
        assert [(c.slug, c.viewers, c.title) for c in miner.channels][0] == ("a", 5000, "NEW")
        assert len(miner.viewers) == 1  # the watch itself went on


async def test_channels_survive_the_browser_fallback(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1", channels=("a", "b"))]))
    async with running(miner):
        await until(lambda: miner.path == "websocket")
        miner.clock[0] += 500
        await asyncio.sleep(0.3)
        miner.clock[0] += 101
        await until(lambda: miner.path == "browser")
        assert [c.slug for c in miner.channels] == ["a", "b"] and miner.channels_at is not None


async def test_the_browser_fallback_does_not_log_watching_again(tmp_path, caplog):
    miner = build(tmp_path, FakeAPI([camp("c1", channels=("a", "b"))]))
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: miner.path == "websocket")
            miner.clock[0] += 500
            await asyncio.sleep(0.3)
            miner.clock[0] += 101
            await until(lambda: miner.path == "browser")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Watching ")]
    assert lines == ["Watching a for c1 (followed)"]  # the fake follows "a"


async def test_the_watching_line_names_the_campaigns_the_channel_may_also_count_for(
    tmp_path, caplog
):
    hood = [Reward("c6-r", "Hood", "", 60)]
    campaigns = [
        camp("c1", 2),
        camp("c2"),
        camp("c3", channels=()),  # category-wide: the stream is in its game
        camp("c4"),  # disabled
        camp("c5", category=8),  # another game
        camp("c6", rewards=hood),  # only ignored rewards left
        camp("c7", channels=("b",)),  # another channel
    ]
    api = FakeAPI(campaigns)
    miner = build(tmp_path, api)
    miner.settings.disabled_campaigns = ["c4"]
    miner.settings.ignored_rewards = ["hood"]
    sent = []
    miner.discord.notify = lambda event, text, key="", **kw: sent.append((event, kw))
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: miner.state == "watching")
            miner._reselect = True  # a new pick on the same watch logs nothing
            await asyncio.sleep(0.3)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Watching ")]
    assert lines == ["Watching a for c1 (followed), may also count for c2, c3"]
    fields = [dict(kw["fields"]) for event, kw in sent if event == "watching"]
    assert fields[0]["May also count for"] == "c2, c3"


async def test_the_watching_line_says_why_the_channel_was_chosen(tmp_path, caplog):
    channels = {s: ChannelInfo(s, 1, 2, True, [7]) for s in ("a", "b", "c")}
    api = FakeAPI([camp("c1", channels=("a", "b", "c"))], channels)
    api.followed_slugs = set()
    miner = build(tmp_path, api)
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: miner.target is not None and miner.target.channel.slug == "a")
            miner.set_channel("c1", "B")
            await until(lambda: miner.target is not None and miner.target.channel.slug == "b")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Watching ")]
    assert lines == ["Watching a for c1", "Watching b for c1 (your pick)"]


async def test_a_watched_channel_outside_the_list_shows_the_working_thumbnail(tmp_path):
    # A followed extra is not in the category list; its added Channels row carries the
    # livestream route's thumbnail.
    from types import SimpleNamespace

    works = "https://images.kick.com/video_thumbnails/x/720.webp"
    channels = {"a": ChannelInfo("a", 1, 2, True, [7])}
    api = FakeAPI([camp("c1", channels=())], channels)  # category-wide, empty listing
    api.thumbs["a"] = works
    miner = build(tmp_path, api)
    login = SimpleNamespace(status=lambda: {})
    async with running(miner):
        await until(lambda: miner.state == "watching" and miner.channels)
        assert [c.thumbnail for c in miner.channels if c.slug == "a"] == [works]
        assert snapshot(miner, login, LogBuffer())["target"]["thumbnail"] == works


@pytest.mark.parametrize(
    ("listed", "fetched", "hero"),
    [
        (("a",), "https://images.kick.com/video_thumbnails/x/720.webp", "images"),  # own list
        ((), KickError(500), ""),  # outside the list, the livestream route failed
        (("a",), "", ""),  # own list, the livestream route had no picture
    ],
)
async def test_the_hero_picture_comes_from_the_list_or_the_livestream_route(
    tmp_path, listed, fetched, hero
):
    from types import SimpleNamespace

    channels = {"a": ChannelInfo("a", 1, 2, True, [7])}
    api = FakeAPI([camp("c1", channels=listed)], channels)
    api.thumbs["a"] = fetched
    miner = build(tmp_path, api)
    miner.settings.discord_events["watching"] = True
    images = []
    miner.discord.notify = lambda event, text, key="", **kw: (
        images.append(kw.get("image")) if event == "watching" else None
    )
    login = SimpleNamespace(status=lambda: {})
    async with running(miner):
        await until(lambda: miner.state == "watching" and miner.channels and images)
        shown = snapshot(miner, login, LogBuffer())["target"]["thumbnail"]
    assert (shown.split("//")[-1].split(".")[0] if shown else "") == hero
    assert images and all(image == shown for image in images)  # Discord shows the same picture


async def test_a_new_watch_reads_the_stream_thumbnail_once(tmp_path):
    # The channel API's stream.kick.com thumbnail answers 403; the livestream route's loads.
    api = FakeAPI([camp("c1", channels=("a",))])
    api.thumbs["a"] = "https://images.kick.com/video_thumbnails/x/720.webp"
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.thumbnail.startswith("https://images.kick.com/"))
        await asyncio.sleep(0.3)  # several refreshes (every 0.05 s) of the same watch
    assert api.thumb_calls == ["a"]


async def test_the_browser_fallback_keeps_the_stream_thumbnail(tmp_path):
    api = FakeAPI([camp("c1", channels=("a", "b"))])
    api.thumbs["a"] = "https://images.kick.com/video_thumbnails/x/720.webp"
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.path == "websocket" and miner.thumbnail)
        miner.clock[0] += 500
        await asyncio.sleep(0.3)
        miner.clock[0] += 101
        await until(lambda: miner.path == "browser")
        assert miner.thumbnail == "https://images.kick.com/video_thumbnails/x/720.webp"


class RefusingFollowAPI(FakeAPI):
    refuse = False

    async def channel(self, slug):
        if slug == "f" and self.refuse:
            self.channel_calls.append(slug)
            raise KickError(429)
        return await super().channel(slug)


async def test_a_refused_follow_scan_keeps_the_running_watch(tmp_path):
    # While a watch runs, a refusal in the follow scan raises (the loop keeps the watch) instead
    # of switching to the held target with new requests while Kick refuses. The watch runs on
    # "a": a refused lookup of the watched channel itself keeps it without raising
    # (test_selection: test_a_failed_lookup_of_the_current_channel_keeps_it).
    channels = {"a": ChannelInfo("a", 1, 2, True, [7]), "f": ChannelInfo("f", 3, 4, True, [7])}
    c1, c2 = camp("c1", 5, channels=("a",)), camp("c2", 48, channels=("f",))
    api = RefusingFollowAPI([c1, c2], channels)
    api.refuse = True
    miner = build(tmp_path, api)
    miner.campaigns, miner.followed = [c1, c2], {"f"}
    miner.target = Target(c1, c1.rewards[0], channels["a"])
    with pytest.raises(KickError):
        await miner._select_and_watch()
    assert api.channel_calls == ["a", "f"]


async def test_a_failed_stream_thumbnail_does_not_stop_the_watch(tmp_path):
    api = FakeAPI([camp("c1", channels=("a",))])
    api.thumbs["a"] = KickError(500)
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
    assert miner.thumbnail == ""


class ThinCategoryAPI(FakeAPI):
    async def live_in_category(self, category_id, limit=24):
        return [LiveChannel("top", 99, "Top", True)]


async def test_the_target_is_always_in_its_own_list(tmp_path):
    # "a" is a followed channel outside the category results
    api = ThinCategoryAPI(
        [camp("c1", channels=())],
        {"a": ChannelInfo("a", 1, 2, True, [7], "A", "Mine", 12)},
    )
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        assert miner.target.channel.slug == "a"
        assert [c.slug for c in miner.channels] == ["a", "top"]
        # the livestream route's thumbnail (none in this fake), not the channel API's
        assert miner.channels[0] == LiveChannel("a", 12, "Mine", True, "")


async def test_channels_are_emptied_when_idle(tmp_path):
    api = FakeAPI([camp("c1")], {"a": ChannelInfo("a", 1, None, False, [])})
    miner = build(tmp_path, api)
    miner.channels = [LiveChannel("old", None, "", True)]
    async with running(miner):
        await until(lambda: miner.state == "idle")
    assert miner.channels == [] and miner.channels_at is None


def test_queue_is_the_order_the_pick_uses(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    late, soon = camp("late", 48), camp("soon", 2)
    miner.campaigns = [late, soon]
    assert [c.id for c in miner.queue()] == ["soon", "late"]
    miner.settings.disabled_campaigns = ["soon"]
    assert [c.id for c in miner.queue()] == ["late"]


def deadline_campaigns():
    # c1 is starred and needs 300 min; c2 needs 180 min and ends in 6 h: c1 first would miss c2
    first = camp("c1", 24, rewards=[Reward("c1-r", "R", "", 300)])
    second = camp("c2", 6, rewards=[Reward("c2-r", "R", "", 180)])
    return [first, second]


def test_ranking_marks_the_urgent_campaign_and_queue_follows_it(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    miner.campaigns = deadline_campaigns()
    miner.settings.preferred_campaigns = ["c1"]
    ranking = miner.ranking()
    assert [c.id for c in ranking.order] == ["c2", "c1"] and ranking.urgent == {"c2"}
    assert [c.id for c in miner.queue()] == ["c2", "c1"]


async def test_the_watching_line_gives_the_deadline_of_an_urgent_target(tmp_path, caplog):
    miner = build(tmp_path, FakeAPI(deadline_campaigns()))
    miner.settings.preferred_campaigns = ["c1"]
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: miner.state == "watching")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Watching ")]
    ends = "ends 2026-10-15 18:00 UTC, 180 min left to watch"
    assert lines == [f"Watching a for c2 (followed; {ends}), may also count for c1"]


async def test_the_watching_line_of_an_urgent_target_without_other_parts(tmp_path, caplog):
    api = FakeAPI(deadline_campaigns())
    api.followed_slugs = set()
    miner = build(tmp_path, api)
    miner.settings.preferred_campaigns = ["c1"]
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: miner.state == "watching")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Watching ")]
    ends = "ends 2026-10-15 18:00 UTC, 180 min left to watch"
    assert lines == [f"Watching a for c2 ({ends}), may also count for c1"]


def session(value, expires=None):
    cookie = {"name": "session_token", "domain": ".kick.com", "value": value}
    if expires is not None:
        cookie["expires"] = expires.timestamp()
    return [cookie]


async def test_handle_auth_passes_the_session_as_seed(tmp_path):
    api = FakeAPI([camp("c1")])
    seeds = []

    async def renew(*, seed=None):
        seeds.append(seed)
        api.auth_error = False
        return COOKIES

    miner = build(tmp_path, api, renew=renew)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        seeds.clear()  # the daily check seeds too
        api.auth_error = True
        await until(lambda: bool(seeds))
    assert seeds[0] == COOKIES


async def test_session_check_runs_after_the_first_good_pass_then_daily(tmp_path):
    api = FakeAPI([camp("c1")])
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return seed

    miner = build(tmp_path, api, renew=renew)
    async with running(miner):
        await until(lambda: len(renews) == 1)
        await asyncio.sleep(0.2)  # several passes: still one check
        assert len(renews) == 1
    assert renews[0] == COOKIES


async def test_session_check_is_due_again_after_24_hours(tmp_path):
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return seed

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    frozen_clock(miner)
    await miner._check_session_due()
    await miner._check_session_due()
    assert len(renews) == 1
    miner.clock[0] += 86399
    await miner._check_session_due()
    assert len(renews) == 1
    miner.clock[0] += 1
    await miner._check_session_due()
    assert len(renews) == 2


async def test_session_check_skipped_without_a_session(tmp_path):
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return COOKIES

    miner = build(tmp_path, FakeAPI([camp("c1")]), session=False, renew=renew)
    await miner._check_session()
    assert renews == [] and not miner.sessions.present


async def test_session_check_skipped_while_the_browser_watch_runs(tmp_path):
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return seed

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    miner.path = "browser"
    await miner._check_session()
    assert renews == [] and miner._session_checked is None


async def test_session_check_same_token_saves_the_new_cookies_without_a_kick_call(tmp_path):
    soon, later = NOW + timedelta(days=10), NOW + timedelta(days=40)
    api = FakeAPI([camp("c1")])

    async def renew(*, seed=None):
        return session("t", later)

    miner = build(tmp_path, api, renew=renew)
    miner.sessions.save(session("t", soon))
    miner._accept = pytest.fail  # the token did not change
    await miner._check_session()
    assert miner.sessions.cookies == session("t", later)
    assert api.progress_calls == 0
    assert (
        miner.session_check == "Session check: expiry 2026-10-25 12:00 UTC -> 2026-11-24 12:00 UTC"
    )
    assert miner.session_checked_at == NOW


async def test_session_check_unchanged_and_unknown_texts(tmp_path):
    when = NOW + timedelta(days=10)
    state = {"cookies": session("t", when)}

    async def renew(*, seed=None):
        return state["cookies"]

    fresh = {"name": "__cf_bm", "domain": ".kick.com", "value": "set by the page"}
    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    miner.sessions.save(session("t", when))
    state["cookies"] = [*session("t", when), fresh]
    await miner._check_session()
    assert miner.session_check == "Session check: expiry unchanged (2026-10-25 12:00 UTC)"
    miner.sessions.save(session("t"))
    state["cookies"] = [*session("t"), fresh]
    await miner._check_session()
    assert miner.session_check == "Session check: expiry unknown"


NO_REFRESH = (
    "Session check: kick.com did not refresh any cookie (page may not have loaded); expiry "
)


def renewed(cookies, before):
    from src.auth.desktop import Renewed

    out = Renewed(cookies)
    out.before = before
    return out


async def test_session_check_says_when_kick_set_no_cookie(tmp_path):
    when = NOW + timedelta(days=10)
    cf = {"name": "cf_clearance", "value": "c", "domain": ".kick.com", "path": "/"}
    state = {}

    async def renew(*, seed=None):
        return state["cookies"]

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    # the read-back is the profile right before kick.com opened, its own cf_clearance included
    miner.sessions.save(session("t", when))
    state["cookies"] = renewed([*session("t", when), cf], [*session("t", when), cf])
    await miner._check_session()
    assert miner.session_check == NO_REFRESH + "2026-10-25 12:00 UTC"
    # a pasted token is stored decoded; the browser hands it back encoded
    miner.sessions.save(session("1|t"))
    read = [{**session("1%7Ct")[0], "expires": -1, "path": "/", "secure": True}]
    state["cookies"] = renewed(read, list(read))
    await miner._check_session()
    assert miner.session_check == NO_REFRESH + "unknown"
    # Chromium may hand the expiry back a hair off what was set
    stored = session("t", when)
    miner.sessions.save(stored)
    state["cookies"] = renewed([{**stored[0], "expires": stored[0]["expires"] - 1e-6}], stored)
    await miner._check_session()
    assert miner.session_check.startswith(NO_REFRESH)
    # a cookie the page set or changed is a refresh, the profile's own ones included
    miner.sessions.save(stored)
    state["cookies"] = renewed([*stored, {**cf, "value": "new"}], [*stored, cf])
    await miner._check_session()
    assert miner.session_check == "Session check: expiry unchanged (2026-10-25 12:00 UTC)"
    # a renewal without a snapshot (not renew_cookies) says nothing about a refresh
    state["cookies"] = session("t", when)
    await miner._check_session()
    assert miner.session_check == "Session check: expiry unchanged (2026-10-25 12:00 UTC)"


class JarBrowser:
    """ProfileChromium over a cookie jar: setCookies upserts by name, domain and path, and
    expires 1 deletes; open() runs `page` on the jar (a page that set no cookie: no-op)."""

    def __init__(self, jar, page, *_args, **_kwargs):
        self.jar, self.page = jar, page

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def cookies(self):
        return [dict(c) for c in self.jar]

    async def set_cookies(self, cookies):
        for cookie in cookies:
            key = (cookie["name"], cookie["domain"], cookie.get("path", "/"))
            self.jar[:] = [c for c in self.jar if (c["name"], c["domain"], c["path"]) != key]
            if cookie.get("expires") != 1:
                self.jar.append({"path": "/", **cookie})

    async def open(self, url):
        self.page(self.jar)


@pytest.mark.parametrize("page_sets_a_cookie", [False, True])
async def test_session_check_through_renew_cookies_with_a_profile_of_its_own(
    tmp_path, monkeypatch, page_sets_a_cookie
):
    from functools import partial
    from types import SimpleNamespace

    from src.auth.desktop import renew_cookies

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr("pwd.getpwnam", lambda name: SimpleNamespace(pw_uid=10001, pw_gid=10001))
    when = NOW + timedelta(days=10)
    jar = [{"name": "cf_clearance", "value": "own", "domain": ".kick.com", "path": "/"}]

    def page(cookies):
        if page_sets_a_cookie:
            cookies[0] = {**cookies[0], "value": "fresh"}

    factory = partial(JarBrowser, jar, page)
    renew = partial(renew_cookies, tmp_path / "profile", browser_factory=factory, settle=0)
    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    miner.sessions.save(session("1|t", when))
    await miner._check_session()
    if page_sets_a_cookie:
        assert miner.session_check == "Session check: expiry unchanged (2026-10-25 12:00 UTC)"
    else:
        assert miner.session_check == NO_REFRESH + "2026-10-25 12:00 UTC"
    assert miner.sessions.token() == "1|t"


@pytest.mark.parametrize("path", ["daily check", "401 renewal"])
async def test_the_stored_session_wins_over_a_profile_token_with_a_higher_id(
    tmp_path, monkeypatch, path
):
    # The profile holds account A (id 900, from an earlier remote sign-in); the user pasted B.
    from functools import partial
    from types import SimpleNamespace

    from src.auth.desktop import renew_cookies

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr("pwd.getpwnam", lambda name: SimpleNamespace(pw_uid=10001, pw_gid=10001))
    jar = [
        {"name": "cf_clearance", "value": "own", "domain": ".kick.com", "path": "/"},
        {"name": "session_token", "value": "900%7Cother", "domain": "kick.com", "path": "/"},
        {"name": "session_token", "value": "901%7Cother", "domain": ".kick.com", "path": "/"},
    ]
    factory = partial(JarBrowser, jar, lambda cookies: None)
    renew = partial(renew_cookies, tmp_path / "profile", browser_factory=factory, settle=0)
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api, renew=renew)
    await miner.accept_cookies(
        [{"name": "session_token", "value": "500|pasted", "domain": ".kick.com"}]
    )
    if path == "daily check":
        await miner._check_session()
        assert not miner.session_check.startswith("Session check failed")
    else:
        await miner._handle_auth(miner.sessions.token())
    assert miner.sessions.token() == "500|pasted"
    assert sorted((c["name"], c["value"]) for c in jar) == [
        ("cf_clearance", "own"),
        ("session_token", "500%7Cpasted"),
    ]


E = 1800000000.0
ST = {
    "name": "session_token",
    "value": "1|abc",
    "domain": ".kick.com",
    "path": "/",
    "expires": E,
    "secure": True,
}
RB = {**ST, "value": "1%7Cabc", "expires": E + 0.3, "size": 9, "session": False}
CF = {"name": "__cf_bm", "value": "z", "domain": ".kick.com", "path": "/", "expires": E}
XS = {"name": "XSRF-TOKEN", "value": "q", "domain": ".kick.com", "path": "/"}


@pytest.mark.parametrize(
    ("before", "read", "same"),
    [
        ([RB], [RB], True),
        ([RB, CF], [{**RB, "expires": E + 0.2}, CF], True),  # a hair off, same whole second
        ([RB, {**XS, "expires": -1}], [RB, {**XS, "expires": -1, "session": True}], True),
        ([RB, CF], [CF, RB], True),  # order does not matter
        ([RB, CF], [RB], False),  # a cookie went away
        ([RB], [RB, {**CF, "value": "new"}], False),  # the page set a cookie
        ([RB, CF], [RB, {**CF, "value": "new"}], False),  # the page changed the profile's own
        ([RB], [{**RB, "expires": E + 3600}], False),
        ([RB], [{**RB, "value": "1%7Cnew"}], False),
        ([RB], [{**RB, "path": "/x"}], False),
        ([RB], [{**RB, "domain": "kick.com"}], False),
    ],
)
def test_same_cookies_means_the_same_keys_with_nothing_changed(before, read, same):
    assert Miner._same_cookies(before, read) is same


async def test_session_check_switch_off_skips_the_daily_check_but_not_a_renewal(tmp_path):
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return seed

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    miner.settings.session_check = False
    await miner._check_session_due()
    assert renews == [] and miner._session_checked is None
    await miner._handle_auth(miner.sessions.token())  # a 401 still renews
    assert renews == [COOKIES]


def test_set_session_check_saves_and_rolls_back(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    miner.set_session_check(False)
    assert Settings.load(tmp_path / "settings.json").session_check is False

    def broken(path):
        raise OSError("disk full")

    miner.settings.save = broken
    with pytest.raises(OSError):
        miner.set_session_check(True)
    assert miner.settings.session_check is False


@pytest.mark.parametrize("why", ["stopped", "paused", "signed_out"])
async def test_session_check_never_starts_while_stopped_paused_or_signed_out(tmp_path, why):
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return seed

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    if why == "stopped":
        miner.settings.mining_enabled = False
    elif why == "paused":
        miner.settings.paused_until = (NOW + timedelta(hours=1)).isoformat()
    else:
        miner.sessions.clear()
    await miner._check_session_due()
    assert renews == [] and miner._session_checked is None


async def test_session_check_new_token_goes_through_accept(tmp_path):
    accepted = []

    async def renew(*, seed=None):
        return session("new")

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)

    async def accept(cookies, *, renewed):
        assert renewed  # the same account: nothing is forgotten
        accepted.append(cookies)

    miner._accept = accept
    await miner._check_session()
    assert accepted == [session("new")]


async def test_session_check_rejected_new_token_keeps_the_old_session(tmp_path):
    api = FakeAPI([camp("c1")])

    async def renew(*, seed=None):
        api.auth_error = True  # Kick refuses the renewed token in _accept
        return session("new")

    miner = build(tmp_path, api, renew=renew)
    await miner._check_session()
    assert miner.sessions.cookies == COOKIES
    assert miner.login.calls == 0 and miner._session_checked is not None


@pytest.mark.parametrize("error", [SessionError("LOGIN_MISSING"), RuntimeError("secret-value")])
async def test_session_check_failure_keeps_the_session_and_logs_only_the_type(
    tmp_path, error, caplog
):
    async def renew(*, seed=None):
        raise error

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    miner.sessions.clear = pytest.fail  # never signs out
    await miner._check_session()
    assert miner.sessions.cookies == COOKIES and miner._session_checked is not None
    assert f"Session check failed: {type(error).__name__}, kept the current session" in caplog.text
    assert "secret-value" not in caplog.text and "secret-value" not in miner.session_check


async def test_sign_out_during_the_session_check_wins(tmp_path):
    async def renew(*, seed=None):
        miner.sessions.clear()
        return session("new")

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    await miner._check_session()
    assert not miner.sessions.present


async def test_paste_during_the_session_check_wins(tmp_path):
    async def renew(*, seed=None):
        miner.sessions.save(session("pasted"))
        return session("new")

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    await miner._check_session()
    assert miner.sessions.token() == "pasted"


@pytest.mark.parametrize(
    ("days", "warned"), [(2.9, True), (3, True), (3.1, False), (-1, True), (None, False)]
)
async def test_expiry_warning_inside_and_outside_three_days(tmp_path, days, warned):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.sessions.save(session("t", None if days is None else NOW + timedelta(days=days)))
    sent, cleared = [], []
    miner.discord.notify = lambda event, text, key="": sent.append((event, key, text))
    miner.discord.clear = lambda event, key="": cleared.append((event, key))
    await miner._refresh()
    assert [(e, k) for e, k, _ in sent if k == "expiry"] == ([("signed_out", "expiry")] * warned)
    assert (("signed_out", "expiry") in cleared) is not warned
    if warned:
        verb = "expired on" if days < 0 else "expires on"
        assert f"The Kick session {verb} " in sent[-1][2]


async def test_expiry_warning_clears_after_a_new_session(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    cleared = []
    miner.discord.clear = lambda event, key="": cleared.append((event, key))
    miner.sessions.save(session("t", NOW + timedelta(days=30)))
    await miner._refresh()
    assert ("signed_out", "expiry") in cleared


async def test_snapshot_has_the_session_block(tmp_path):
    from types import SimpleNamespace

    when = NOW + timedelta(days=10)
    miner = build(tmp_path, FakeAPI([camp("c1")]), session=False)
    login = SimpleNamespace(status=lambda: {})
    assert snapshot(miner, login, LogBuffer())["session"] == {
        "signed_in": False,
        "expires": None,
        "checked": None,
        "check": "",
    }
    miner.sessions.save(session("t", when))
    miner.session_checked_at, miner.session_check = NOW, "Session check: expiry unknown"
    assert snapshot(miner, login, LogBuffer())["session"] == {
        "signed_in": True,
        "expires": when.isoformat(),
        "checked": NOW.isoformat(),
        "check": "Session check: expiry unknown",
    }


@pytest.mark.parametrize("state", ["paused", "stopped"])
def test_snapshot_signed_in_while_not_mining(tmp_path, state):
    # Pause and Stop come before the sign-in check, so the state alone does not say that the session is gone.
    from types import SimpleNamespace

    miner = build(tmp_path, FakeAPI([camp("c1")]), session=False)
    miner.state = state
    data = snapshot(miner, SimpleNamespace(status=lambda: {}), LogBuffer())
    assert (data["miner"]["state"], data["session"]["signed_in"]) == (state, False)


CASES = parse_challenges(
    json.loads((Path(__file__).parent / "fixtures/challenges.json").read_text())
)


RARE = CaseReward(rarity="rare")


def with_cases(api, reward=RARE):
    api.challenge_items, api.case_reward = CASES, reward
    return api


async def test_claimable_cases_are_opened_and_recorded(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]))
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    miner.history_path = tmp_path / "claims.json"
    async with running(miner):
        await until(lambda: miner.state == "watching" and len(miner.claims) == 2)
        await asyncio.sleep(0.05)
    assert api.case_claims == ["ch-daily", "ch-sunset"]  # not in_progress, not claimed
    assert [(c["campaign"], c["reward"], c["source"]) for c in miner.claims] == [
        ("Sunset Reward Case", "Rare reward", "case"),
        ("Daily Reward", "Rare reward", "case"),
    ]
    assert miner.claims[0]["at"] == NOW.isoformat()
    reloaded = build(tmp_path, FakeAPI([]))
    reloaded.history_path = miner.history_path
    assert reloaded._load_claims() == miner.claims


async def test_reward_without_a_name_points_to_kick(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]), reward=CaseReward())
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    sent = []
    miner.discord.notify = lambda event, text, key="", **kw: sent.append(text)
    async with running(miner):
        await until(lambda: len(miner.claims) == 2)
    assert {c["reward"] for c in miner.claims} == {"see kick.com"}
    assert "Opened Daily Reward: see kick.com" in sent


async def test_case_reward_text_reaches_log_history_and_discord(tmp_path, caplog):
    reward = CaseReward(rarity="rare", bonus_minutes=30)
    api = with_cases(FakeAPI([camp("c1")]), reward=reward)
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    sent = []
    miner.discord.notify = lambda event, text, key="", **kw: sent.append((text, key, kw))
    with caplog.at_level(logging.INFO, logger="src.miner"):
        async with running(miner):
            await until(lambda: len(miner.claims) == 2)
    text = "Rare reward, +30 min watch time"
    assert {c["reward"] for c in miner.claims} == {text}
    assert "Opened case: Daily Reward -> " + text in caplog.text
    daily = next(s for s in sent if s[0].startswith("Opened Daily Reward"))
    assert daily[0] == "Opened Daily Reward: " + escape(text)  # Kick text is escaped
    assert daily[1] == "case-ch-daily-2027-01-05T00:00:00Z"
    assert daily[2]["fields"] == [
        ("Case", "Daily Reward"),
        ("Reward", ""),  # rarity and bonus say it, Kick sends no name
        ("Rarity", "rare"),
        ("Watch time bonus", "+30 min"),
    ]
    assert daily[2]["image"] == ""


@pytest.mark.parametrize(
    ("reward", "fields"),
    [
        (
            CaseReward(rarity="rare", bonus_minutes=30, duplicate_minutes=15),
            [("Reward", ""), ("Rarity", "rare"), ("Watch time bonus", "+15 min (duplicate)")],
        ),
        (
            CaseReward(duplicate_minutes=0),
            [("Reward", ""), ("Rarity", ""), ("Watch time bonus", "+0 min (duplicate)")],
        ),
        (
            CaseReward(image="https://images.kick.com/c.png"),
            [("Reward", "a reward"), ("Rarity", ""), ("Watch time bonus", "")],
        ),
    ],
)
async def test_case_discord_fields(tmp_path, reward, fields):
    api = with_cases(FakeAPI([camp("c1")]), reward=reward)
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    sent = []
    miner.discord.notify = lambda event, text, key="", **kw: sent.append(kw["fields"])
    async with running(miner):
        await until(lambda: len(miner.claims) == 2)
    assert sent[0] == [("Case", "Daily Reward"), *fields]


def case_warnings(caplog):
    return [r.getMessage() for r in caplog.records if "Could not open cases" in r.getMessage()]


async def test_reply_without_a_success_shape_is_not_counted_or_repeated(tmp_path, caplog):
    # Kick answers 200 without a winner and keeps listing the case as claimable.
    api = with_cases(FakeAPI([camp("c1")]), reward=None)
    miner = build(tmp_path, api)
    miner._session_checked = miner.monotonic()
    sent = []
    miner.discord.notify = lambda event, text, key="", **kw: sent.append(key)
    with caplog.at_level(logging.WARNING):
        async with running(miner):
            await until(lambda: api.campaign_calls >= 6)
    assert api.case_posts == ["ch-daily", "ch-sunset"]  # answered once: never sent again
    assert miner.claims == [] and not [k for k in sent if k.startswith("case-")]
    assert case_warnings(caplog) == ["Could not open cases: unknown reply"]


async def test_case_without_an_end_opens_once_per_utc_day(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]))
    api.challenge_items = [replace(CASES[0], ends_at="")]
    miner = build(tmp_path, api)
    miner._session_checked = miner.monotonic()
    day = [datetime(2026, 1, 4, 12, tzinfo=UTC)]
    miner.now = lambda: day[0]
    keys = []
    miner.discord.notify = lambda event, text, key="", **kw: keys.append(key)
    async with running(miner):
        await until(lambda: api.campaign_calls >= 4)
        assert api.case_posts == ["ch-daily"]  # the same day: answered once
        day[0] += timedelta(days=1)
        await until(lambda: len(api.case_posts) == 2)
    assert keys.count("case-ch-daily-2026-01-04") == 1
    assert keys.count("case-ch-daily-2026-01-05") == 1


async def test_seasonal_crate_opens_again_in_each_daily_window(tmp_path):
    # The event end (active_period) stays the same all event; only the window moves.
    crate = {
        "id": "xmas",
        "name": "Christmas Reward Case",
        "status": "claimable",
        "recurrence": "one_off",
        "featured": True,
        "active_period": {"ends_at": "2026-12-26T00:00:00Z"},
        "window": {"ends_at": "2026-12-13T00:00:00Z"},
    }
    api = with_cases(FakeAPI([camp("c1")]))
    api.challenge_items = parse_challenges({"data": [crate]})
    miner = build(tmp_path, api)
    miner._session_checked = miner.monotonic()
    async with running(miner):
        await until(lambda: api.case_posts == ["xmas"])
        crate["window"] = {"ends_at": "2026-12-14T00:00:00Z"}
        api.challenge_items = parse_challenges({"data": [crate]})
        await until(lambda: api.case_posts == ["xmas", "xmas"])


async def test_opened_case_is_not_posted_again_while_kick_still_lists_it(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]))
    miner = build(tmp_path, api)
    miner._session_checked = miner.monotonic()
    keys = []
    miner.discord.notify = lambda event, text, key="", **kw: keys.append(key)
    async with running(miner):
        await until(lambda: api.campaign_calls >= 4)
        assert api.case_posts == ["ch-daily", "ch-sunset"]
        # the next day's period of the daily reward is a new case
        api.challenge_items = [replace(CASES[0], ends_at="2027-01-06T00:00:00Z"), *CASES[1:]]
        await until(lambda: len(api.case_posts) == 3)
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 3)
    assert api.case_posts == ["ch-daily", "ch-sunset", "ch-daily"]
    assert len(miner.claims) == 3
    assert [k for k in keys if k.startswith("case-")] == [
        "case-ch-daily-2027-01-05T00:00:00Z",
        "case-ch-sunset-2026-10-15",  # no ends_at: the fake clock's UTC day is the period
        "case-ch-daily-2027-01-06T00:00:00Z",
    ]


@pytest.mark.parametrize("status", [400, 404, 500])
async def test_one_failing_case_does_not_stop_the_others(tmp_path, status, caplog):
    api = with_cases(FakeAPI([camp("c1")]))
    api.claim_challenge_errors["ch-daily"] = KickError(status)
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    with caplog.at_level(logging.WARNING):
        async with running(miner):
            await until(lambda: miner.state == "watching" and api.case_claims)
    assert api.case_posts == ["ch-daily", "ch-sunset"]
    assert [c["campaign"] for c in miner.claims] == ["Sunset Reward Case"]
    assert case_warnings(caplog) == [f"Could not open cases: {status}"]


@pytest.mark.parametrize("error", [AuthError(401), KickError(403), KickError(429)])
async def test_a_refused_case_still_logs_every_listed_case(tmp_path, caplog, error):
    api = with_cases(FakeAPI([camp("c1")]))
    api.claim_challenge_errors["ch-daily"] = error  # first in the list: ends the claims
    miner = build(tmp_path, api)
    with caplog.at_level("INFO", logger="src.miner"):
        await miner._open_cases()
    assert api.case_posts == ["ch-daily"]
    assert len(case_lines(caplog, "Case seen:")) == len(CASES)


@pytest.mark.parametrize("error", [AuthError(401), KickError(403), KickError(429)])
async def test_a_refused_case_ends_the_case_loop_of_that_pass(tmp_path, error):
    api = with_cases(FakeAPI([camp("c1")]))
    api.claim_challenge_errors["ch-daily"] = error
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return seed

    miner = build(tmp_path, api, renew=renew)
    miner._session_checked = miner.monotonic()
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await asyncio.sleep(0.05)
    assert api.case_posts == ["ch-daily"]  # Kick refuses us: no second request this pass
    assert miner.sessions.present and renews == [] and miner.login.calls == 0
    assert miner.claims == []


async def test_cases_are_opened_once_per_refresh_not_on_cached_passes(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]))
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "watching" and api.case_claims)
        miner.set_blocked(["nobody"])  # wakes a pass that reuses the cached campaigns
        await asyncio.sleep(0.2)
    assert api.campaign_calls == 1 and api.challenge_calls == 1


async def test_case_opening_switched_off_while_kick_answers_opens_nothing(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]))
    miner = build(tmp_path, api)
    read = api.challenges

    async def challenges():  # the switch goes off while the list is on its way
        listed = await read()
        miner.set_open_cases(False)
        return listed

    api.challenges = challenges
    await miner._open_cases()
    assert api.case_posts == [] and miner.claims == []
    assert miner.cases == [] and miner.daily_left is None


async def test_case_opening_switched_off_between_two_cases_stops_there(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]))
    miner = build(tmp_path, api)
    post = api.claim_challenge

    async def claim_challenge(challenge_id):  # the switch goes off during the first claim
        miner.set_open_cases(False)
        return await post(challenge_id)

    api.claim_challenge = claim_challenge
    await miner._open_cases()
    assert api.case_posts == ["ch-daily"]


async def test_a_sign_out_while_kick_answers_puts_no_case_list_back(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]))
    miner = build(tmp_path, api)
    read = api.challenges

    async def challenges():
        listed = await read()
        await miner.logout()
        return listed

    api.challenges = challenges
    await miner._open_cases()
    assert api.case_posts == [] and miner.cases == [] and miner.daily_left is None


async def test_no_claim_of_the_old_account_goes_out_with_the_new_one(tmp_path):
    api = FakeAPI([camp("c1"), camp("c2")])
    api.progress_minutes = {"c1-r": 1.0, "c2-r": 1.0}
    miner = build(tmp_path, api)
    await miner._refresh()
    claim, sent = api.claim, []

    async def answer(campaign, reward):  # another account's token is pasted during the first claim
        sent.append((campaign.id, miner.sessions.token()))
        result = await claim(campaign, reward)
        await miner.accept_cookies(cookie("other"))
        return result

    api.claim = answer
    await miner._claim()
    assert sent == [("c1", "x")]
    # nor does the answer that was under way hold back the new account's own claim
    api.claim = claim
    api.claimed.clear()
    before = len(api.claims)
    await miner._refresh()
    await miner._claim()
    assert [c for c, _ in api.claims[before:]] == ["c1", "c2"]


async def test_a_claim_answered_while_a_refused_paste_is_judged_is_booked(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    miner = build(tmp_path, api)
    await miner._refresh()
    claim = api.claim

    async def answer(campaign, reward):
        previous = miner.sessions.cookies
        miner.sessions.stage(cookie("bad"))  # on trial while Kick answers the claim
        result = await claim(campaign, reward)
        asyncio.get_running_loop().call_soon(miner.sessions.stage, previous)  # refused
        return result

    api.claim = answer
    await miner._claim()
    assert len(miner.claims) == 1 and miner.campaigns[0].rewards[0].claimed


async def test_no_second_claim_goes_out_with_a_token_kick_has_not_judged(tmp_path):
    api = FakeAPI([camp("c1"), camp("c2")])
    api.progress_minutes = {"c1-r": 1.0, "c2-r": 1.0}
    miner = build(tmp_path, api)
    await miner._refresh()
    claim, sent = api.claim, []

    async def answer(campaign, reward):
        sent.append((campaign.id, miner.sessions.token()))
        miner.sessions.stage(cookie("pasted"))  # still on trial when the next claim is due
        return await claim(campaign, reward)

    api.claim = answer
    await miner._claim()
    assert sent == [("c1", "x")]


@pytest.mark.parametrize("refused", [False, True])
async def test_a_case_answer_of_the_old_account_does_not_block_the_new_one(tmp_path, refused):
    api = with_cases(FakeAPI([camp("c1")]))
    miner = build(tmp_path, api)
    post = api.claim_challenge

    async def answer(challenge_id):
        reward = await post(challenge_id)
        if len(api.case_posts) == 1:
            await miner.accept_cookies(cookie("other"))
            if refused:
                raise KickError(400)
        return reward

    api.claim_challenge = answer
    await miner._open_cases()
    assert api.case_posts == ["ch-daily"]
    await miner._open_cases()
    assert api.case_posts == ["ch-daily", "ch-daily", "ch-sunset"]


async def test_open_cases_off_makes_no_calls(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]))
    miner = build(tmp_path, api)
    miner.settings.open_cases = False
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await asyncio.sleep(0.1)
    assert api.challenge_calls == 0 and api.case_claims == [] and miner.claims == []


@pytest.mark.parametrize("where", ["list", "claim"])
@pytest.mark.parametrize("error", [AuthError(401), KickError(404), KickError(403), KickError(500)])
async def test_case_errors_never_touch_the_session_or_the_pass(tmp_path, error, where, caplog):
    api = with_cases(FakeAPI([camp("c1")]))
    if where == "list":
        api.challenge_error = error
    else:
        api.claim_challenge_error = error
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return COOKIES

    miner = build(tmp_path, api, renew=renew)
    miner.refresh_every = 0.02
    with caplog.at_level(logging.WARNING):
        async with running(miner):
            await until(lambda: miner.state == "watching" and api.campaign_calls >= 3)
            await until(lambda: miner.target is not None)
    assert miner.sessions.present and miner.login.calls == 0
    assert miner.state == "watching" and "needs_login" not in miner.states
    assert miner._auth_streak == 0 and miner.claims == []
    assert len(renews) <= 1  # only the daily session check, never a renewal after a 401
    warnings = [r.getMessage() for r in caplog.records if "Could not open cases" in r.getMessage()]
    assert warnings == [f"Could not open cases: {error.status}"]  # once, not per refresh


async def test_case_warning_comes_back_after_a_good_refresh(tmp_path, caplog):
    api = with_cases(FakeAPI([camp("c1")]))
    api.challenge_error = KickError(404)
    miner = build(tmp_path, api)
    miner.refresh_every = 0.02
    with caplog.at_level(logging.WARNING):
        async with running(miner):
            await until(lambda: api.challenge_calls >= 2)
            api.challenge_error = None
            await until(lambda: api.case_claims)
            api.challenge_error = KickError(500)
            await until(lambda: len([r for r in caplog.records if "open cases" in r.message]) == 2)


async def test_one_failed_case_does_not_lose_the_session_check_or_claims(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]))
    api.claim_challenge_error = KickError(500)
    api.progress_minutes = {"c1-r": 1.0}
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return seed

    miner = build(tmp_path, api, renew=renew)
    async with running(miner):
        await until(lambda: api.claims and renews)  # the drop claim and the daily check still run
    assert api.claims == [("c1", "c1-r")]


async def case_passes(tmp_path, error, passes=4):
    api = with_cases(FakeAPI([camp("c1")]))
    api.claim_challenge_error = error
    miner = build(tmp_path, api)
    miner.discord.notify = lambda *a, **k: None
    for _ in range(passes):
        await miner._open_cases()
    return api, miner


@pytest.mark.parametrize("status", [400, 404, 409, 410, 422, 499])
async def test_a_case_kick_refused_with_a_client_error_is_not_sent_again(tmp_path, status):
    api, miner = await case_passes(tmp_path, KickError(status))
    assert api.case_posts == ["ch-daily", "ch-sunset"]  # one POST per case, not one per pass
    assert miner.claims == []


@pytest.mark.parametrize("status", [0, 408, 419, 425, 500, 502])
async def test_network_and_server_errors_leave_the_case_for_the_next_refresh(tmp_path, status):
    api, _ = await case_passes(tmp_path, KickError(status), passes=3)
    assert api.case_posts == ["ch-daily", "ch-sunset"] * 3


@pytest.mark.parametrize("error", [AuthError(401), KickError(403), KickError(429)])
async def test_a_refused_case_is_tried_again_at_the_next_refresh(tmp_path, error):
    api, _ = await case_passes(tmp_path, error, passes=3)
    assert api.case_posts == ["ch-daily"] * 3


def test_set_open_cases_saves_and_rolls_back(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    miner.set_open_cases(False)
    assert Settings.load(tmp_path / "settings.json").open_cases is False

    def broken(path):
        raise OSError("disk full")

    miner.settings.save = broken
    with pytest.raises(OSError):
        miner.set_open_cases(True)
    assert miner.settings.open_cases is False


def live(slug, livestream_id=5):
    return ChannelInfo(slug, 9, livestream_id, True, [1])


def offline(slug):
    return ChannelInfo(slug, 9, None, False, [])


def idle_miner(tmp_path, idle=("live",), **channels):
    """Nothing to mine (the campaign's channel "a" is offline); `idle` is the idle channel list."""
    api = FakeAPI([camp("c1")], {"a": offline("a"), "live": live("live"), **channels})
    api.followed_slugs = set()
    miner = build(tmp_path, api)
    miner.settings.idle_channels = list(idle)
    return miner, api


def idle_slug(miner):
    return miner.idle_channel.slug if miner.idle_channel is not None else None


async def test_idle_watch_starts_on_the_first_live_listed_channel(tmp_path, caplog):
    # "nolid" claims to be live without a livestream id: the viewer could not watch it.
    miner, api = idle_miner(
        tmp_path, idle=("off", "nolid", "live"), off=offline("off"), nolid=live("nolid", None)
    )
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: idle_slug(miner) == "live")
            await until(lambda: miner.reason.endswith("; watching live meanwhile"))
            assert miner.reason.startswith("No live channel for any enabled campaign")
            assert miner.state == "idle" and miner.target is None
            assert [w.args[0].slug for w in miner.viewers] == ["live"]
    assert miner.browsers == []
    assert "Nothing to mine, idle watching live" in [r.getMessage() for r in caplog.records]


async def test_idle_watch_falls_back_to_sorted_followed_and_skips_blocked(tmp_path):
    miner, api = idle_miner(tmp_path, idle=(), bee=live("bee"), zed=live("zed"))
    api.followed_slugs = {"zed", "bee", "live"}
    miner.settings.blocked_channels = ["bee"]
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
    assert "bee" not in api.channel_calls  # blocked slugs cost no lookup
    assert [w.args[0].slug for w in miner.viewers] == ["live"]


@pytest.mark.parametrize("error", [KickError(500), AuthError(401)])
async def test_idle_lookup_errors_are_skipped_without_ending_the_session(tmp_path, error):
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return seed

    miner, api = idle_miner(tmp_path, idle=("bad", "live"))
    miner.renew = renew
    miner._session_checked = miner.monotonic()  # no daily check in this test
    api.channel_errors["bad"] = error
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 2)  # more passes, no backoff
        assert miner.reason.startswith("No live channel") or miner.state == "refreshing"
    assert miner.sessions.present and renews == []
    assert len(miner.viewers) == 1


@pytest.mark.parametrize("status", [403, 429])
async def test_idle_lookups_end_the_pass_when_kick_refuses(tmp_path, status):
    miner, api = idle_miner(tmp_path, idle=("bad", "live"))
    api.channel_errors["bad"] = KickError(status)
    miner.refresh_every = 60  # one pass
    async with running(miner):
        await until(lambda: "bad" in api.channel_calls)
        await asyncio.sleep(0.05)
    assert "live" not in api.channel_calls
    assert miner.viewers == []


async def test_followed_idle_lookups_stop_after_ten_per_pass_and_rotate(tmp_path):
    names = sorted(f"c{i}" for i in range(12))
    miner, api = idle_miner(tmp_path, idle=(), **{n: offline(n) for n in names})
    api.followed_slugs = set(names)
    async with running(miner):
        await until(lambda: api.campaign_calls >= 3)
        await until(lambda: len([s for s in api.channel_calls if s in names]) >= 20)
    looked = [s for s in api.channel_calls if s in names]
    # no ranked channels: each pass looks up ten follows, starting where the last one stopped
    assert looked[:20] == names[:10] + [*names[10:], *names[:8]]
    assert miner.viewers == []


async def test_followed_idle_window_resumes_on_the_live_channel(tmp_path):
    names = sorted(f"c{i}" for i in range(12))
    miner, api = idle_miner(tmp_path, idle=(), **{n: offline(n) for n in names})
    api.channels[names[11]] = live(names[11])
    api.followed_slugs = set(names)
    async with running(miner):
        await until(lambda: idle_slug(miner) == names[11])
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 3)
        assert idle_slug(miner) == names[11] and len(miner.viewers) == 1
    looked = [s for s in api.channel_calls if s in names]
    assert looked[:12] == names[:12]
    assert names[11] in looked[12:]  # later passes ask the watched follow again and keep it


async def test_refused_lookup_keeps_an_idle_watch_on_a_follow_past_the_window(tmp_path):
    names = [f"a{i}" for i in range(9)]
    miner, api = idle_miner(tmp_path, idle=(), **{n: offline(n) for n in names})
    api.followed_slugs = {"live", *names}  # "live" sorts 10th
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        more = [f"b{i}" for i in range(10)]
        for slug in names + more:
            api.channel_errors[slug] = KickError(429)
        api.followed_slugs = {"live", *names, *more}  # "live" now sorts 20th
        calls = len(api.channel_calls)
        await until(lambda: len(api.channel_calls) >= calls + 3)
        assert idle_slug(miner) == "live" and not miner.viewers[0].cancelled
    assert len(miner.viewers) == 1


async def test_every_listed_idle_channel_is_tried(tmp_path):
    names = [f"c{i}" for i in range(20)]
    miner, api = idle_miner(tmp_path, idle=names, **{n: offline(n) for n in names})
    api.channels["c19"] = live("c19")
    async with running(miner):
        await until(lambda: idle_slug(miner) == "c19")
    assert set(api.channel_calls) >= set(names)  # the windows reach the last one within 3 passes


def ranked_miner(tmp_path, ranked=(), follows=(), liv=()):
    """`ranked` is the idle list, `follows` the unranked follows; `liv` are the live ones."""
    channels = {n: live(n) if n in liv else offline(n) for n in [*ranked, *follows]}
    miner, api = idle_miner(tmp_path, idle=ranked, **channels)
    api.followed_slugs = set(follows)
    return miner, api


def asked(api, miner):
    """The list and follow lookups since the last call (the mining channel "a" left out)."""
    miner._forget_lookups()  # passes are further apart than LOOKUP_TTL
    names = {*miner.settings.idle_channels, *api.followed_slugs}
    calls = [c for c in api.channel_calls if c in names]
    api.channel_calls.clear()
    return calls


async def test_idle_ranked_then_follows(tmp_path):
    miner, api = ranked_miner(tmp_path, ["r1"], ["f1"], liv=["f1"])
    await prime(miner)
    assert (await miner._idle_pick()).slug == "f1"  # before: a ranked list ignored the follows


async def test_idle_rank_order_wins(tmp_path):
    miner, api = ranked_miner(tmp_path, ["r1", "r2"], ["f0"], liv=["r1", "r2", "f0"])
    await prime(miner)
    assert (await miner._idle_pick()).slug == "r1" and asked(api, miner) == ["r1"]
    api.channels["r1"] = offline("r1")
    assert (await miner._idle_pick()).slug == "r2"  # ranked before any follow, "f0" sorts first
    assert asked(api, miner) == ["r1", "r2"]


async def test_idle_lookups_capped(tmp_path):
    ranked = [f"r{i:02}" for i in range(50)]
    follows = [f"f{i:03}" for i in range(200)] + ["zlive"]
    miner, api = ranked_miner(tmp_path, ranked, follows)
    await prime(miner)
    passes = []
    for _ in range(3):
        assert await miner._idle_pick() is None
        passes.append(asked(api, miner))
    assert [len(p) for p in passes] == [10, 10, 10]
    assert passes[0] == ranked[:8] + ["f000", "f001"]  # top 5, 3 ranked, 2 unranked
    assert passes[1] == ranked[:5] + ranked[8:11] + ["f002", "f003"]  # the window moved on
    api.channels["zlive"] = live("zlive")
    await miner._start_watch(live("zlive"), "websocket")
    asked(api, miner)
    miner._idle_cursor = {"r": 0, "u": 0}
    assert (await miner._idle_pick()).slug == "zlive"
    # a watch below all of them: top 5, 3 ranked, 1 unranked, then its own lookup
    assert asked(api, miner) == ["zlive", *ranked[:8], "f000"]  # its own lookup comes first
    await miner._stop_watch()


async def test_idle_follows_alone_scan_ten_new_ones_per_pass(tmp_path):
    follows = [f"f{i:02}" for i in range(30)]
    miner, api = ranked_miner(tmp_path, [], follows, liv=["f25"])
    await prime(miner)
    passes, found = [], None
    for _ in range(3):
        found = found or await miner._idle_pick()
        passes.append(asked(api, miner))
    assert passes == [follows[:10], follows[10:20], follows[20:26]]  # the walk ends at f25
    assert found is not None and found.slug == "f25"


async def test_idle_few_ranked_leave_the_rest_of_the_budget_to_follows(tmp_path):
    ranked = ["r1", "r2", "r3"]
    follows = [f"f{i:02}" for i in range(30)]
    miner, api = ranked_miner(tmp_path, ranked, follows)
    await prime(miner)
    passes = []
    for _ in range(2):
        assert await miner._idle_pick() is None
        passes.append(asked(api, miner))
    assert passes == [ranked + follows[:7], ranked + follows[7:14]]


async def test_idle_only_checks_above_current(tmp_path):
    ranked = [f"r{i}" for i in range(1, 8)]
    miner, api = ranked_miner(tmp_path, ranked, liv=["r4", "r5", "r6"])
    await prime(miner)
    await miner._start_watch(live("r4"), "websocket")
    asked(api, miner)
    assert (await miner._idle_pick()).slug == "r4"
    assert asked(api, miner) == ["r4", "r1", "r2", "r3"]  # the running channel first
    await miner._stop_watch()


async def test_idle_current_offline_tries_below(tmp_path):
    ranked = [f"r{i}" for i in range(1, 10)]
    miner, api = ranked_miner(tmp_path, ranked, liv=["r4", "r7", "r8"])
    await prime(miner)
    await miner._start_watch(live("r4"), "websocket")
    api.channels["r4"] = offline("r4")
    asked(api, miner)
    assert (await miner._idle_pick()).slug == "r7"  # in the same pass
    assert asked(api, miner) == ["r4", "r1", "r2", "r3", "r5", "r6", "r7"]  # r4 first, offline
    await miner._stop_watch()


async def test_idle_top_ranks_checked_every_pass(tmp_path):
    ranked = [f"r{i:02}" for i in range(12)]
    miner, api = ranked_miner(tmp_path, ranked)
    await prime(miner)
    for _ in range(4):
        assert await miner._idle_pick() is None
        assert asked(api, miner)[:5] == ranked[:5]


async def test_idle_ranked_remainder_has_own_cursor(tmp_path):
    ranked = [f"r{i:02}" for i in range(50)]
    miner, api = ranked_miner(tmp_path, ranked, [f"f{i:03}" for i in range(200)], liv=["r39"])
    await prime(miner)
    found = None
    for _ in range(15):
        found = found or await miner._idle_pick()
    assert found is not None and found.slug == "r39"


async def test_idle_rotates_under_daily_fallback(tmp_path):
    ranked = [f"r{i:02}" for i in range(12)]
    follows = [f"f{i:02}" for i in range(12)]
    miner, api = daily_miner(
        tmp_path, idle=ranked, follows=follows, **{n: offline(n) for n in ranked + follows}
    )
    await prime(miner)
    first = await miner._idle_pick()
    assert first is not None and first.slug == "cat1" and miner._idle_daily
    await miner._start_watch(first, "websocket")  # a fallback counts as no running watch
    seen = asked(api, miner)
    assert seen[:8] == ranked[:8]
    assert (await miner._idle_pick()).slug == "cat1"
    assert asked(api, miner)[5:] == ranked[8:11] + ["f02", "f03"]
    await miner._stop_watch()


async def test_followed_live_flag_skips_offline(tmp_path):
    miner, api = ranked_miner(tmp_path, [], ["f1", "f2", "f3"], liv=["f3"])
    api.followed_flags = {"f1": False, "f2": False, "f3": True}
    await prime(miner)
    assert (await miner._idle_pick()).slug == "f3"
    assert asked(api, miner) == ["f3"]  # no lookup for the two flagged offline


@pytest.mark.parametrize("refused", ["live", "before"])
async def test_refused_lookup_keeps_a_running_idle_watch_on_an_allowed_channel(tmp_path, refused):
    miner, api = idle_miner(tmp_path, idle=("before", "live"), before=offline("before"))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        looked = api.channel_calls.count(refused)
        api.channel_errors[refused] = KickError(429)
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 4)
        assert api.channel_calls.count(refused) > looked
        assert idle_slug(miner) == "live" and not miner.viewers[0].cancelled
    assert len(miner.viewers) == 1


@pytest.mark.parametrize("change", ["unlisted", "blocked", "switch_off"])
async def test_refused_lookup_does_not_keep_an_idle_watch_that_is_no_longer_allowed(
    tmp_path, change
):
    miner, api = idle_miner(tmp_path, idle=("live", "other"), other=offline("other"))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        api.channel_errors["live"] = KickError(403)
        api.channel_errors["other"] = KickError(403)
        if change == "unlisted":
            miner.set_idle_channels(["other"])
        elif change == "blocked":
            miner.set_blocked(["live"])
        else:
            miner.set_idle_watch(False)
        await until(lambda: miner.viewers[0].cancelled)
        await asyncio.sleep(0.1)
        assert miner.idle_channel is None and len(miner.viewers) == 1


async def test_refused_lookup_does_not_keep_a_dead_idle_watch(tmp_path):
    miner, api = idle_miner(tmp_path)
    miner.refresh_every = 60  # only the dead task can end the wait
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        api.channel_errors["live"] = KickError(429)
        miner._watch_task.cancel()
        await until(lambda: miner.idle_channel is None, 3)
        assert len(miner.viewers) == 1  # no restart while Kick refuses the lookup


class DyingWatch:
    """A viewer whose run() ends at once."""

    def __init__(self, starts):
        starts.append(time.monotonic())

    async def run(self):
        raise RuntimeError("viewer died")


async def test_dead_idle_watch_restarts_before_the_refresh_but_not_in_a_tight_loop(tmp_path):
    miner, api = idle_miner(tmp_path)
    miner._session_checked = miner.monotonic()
    miner.refresh_every, miner.poll_every = 5.0, 0.3
    starts = []
    miner.viewer_factory = lambda api, channel, **kw: DyingWatch(starts)
    async with running(miner):
        await until(lambda: len(starts) >= 2, 3)
        await asyncio.sleep(0.5)
    assert 0.25 <= starts[1] - starts[0] < 2.0  # at the next pass, not after refresh_every
    assert len(starts) <= 4  # at most one restart per poll_every
    assert api.campaign_calls <= 5


async def test_a_dying_idle_viewer_cuts_the_wait_short_once_per_livestream(tmp_path):
    miner, api = idle_miner(tmp_path)
    miner._session_checked = miner.monotonic()
    miner.refresh_every, miner.poll_every = 1.0, 0.1
    starts = []
    miner.viewer_factory = lambda api, channel, **kw: DyingWatch(starts)
    async with running(miner) as task:
        await until(lambda: len(starts) >= 2)
        assert starts[1] - starts[0] < 0.5  # the first death restarts at the next pass
        await asyncio.sleep(0.6)
        assert len(starts) == 2 and not task.done()  # then refresh_every applies
        api.channels["live"] = live("live", 6)  # a new livestream may cut the wait once again
        await until(lambda: len(starts) >= 4, 3)
        assert starts[3] - starts[2] < 0.5


async def test_a_new_session_restarts_the_idle_watch_at_once(tmp_path):
    miner, api = idle_miner(tmp_path)
    miner._session_checked = miner.monotonic()
    miner.refresh_every = 5  # only the new session can end this wait
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        await miner.accept_cookies([{"name": "session_token", "domain": ".kick.com", "value": "y"}])
        await until(lambda: len(miner.viewers) == 2, 1)
        assert miner.viewers[0].cancelled and idle_slug(miner) == "live"


async def test_idle_watch_ended_from_outside_restarts_at_the_next_pass(tmp_path):
    miner, api = idle_miner(tmp_path)
    miner._session_checked = miner.monotonic()
    miner.refresh_every, miner.poll_every = 5.0, 0.1
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        started = time.monotonic()
        miner._watch_task.cancel()
        await until(lambda: len(miner.viewers) == 2, 2)
        assert time.monotonic() - started < 1.5
        assert idle_slug(miner) == "live"


async def test_watchable_campaign_replaces_the_idle_watch(tmp_path):
    miner, api = idle_miner(tmp_path)
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        api.channels["a"] = ChannelInfo("a", 1, 2, True, [7])
        await until(lambda: miner.target is not None and miner.state == "watching")
        assert miner.idle_channel is None
        assert miner.viewers[0].cancelled
        running_watches = [w for w in miner.viewers if not w.cancelled]
        assert [w.args[0].slug for w in running_watches] == ["a"]


@pytest.mark.parametrize("action", ["stop", "pause", "logout", "switch_off"])
async def test_stop_pause_sign_out_and_switch_off_end_the_idle_watch(tmp_path, action):
    miner, api = idle_miner(tmp_path)
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        if action == "stop":
            miner.stop()
        elif action == "pause":
            miner.pause(NOW + timedelta(hours=1))
        elif action == "logout":
            await miner.logout()
        else:
            miner.set_idle_watch(False)
        await until(lambda: miner.viewers[0].cancelled)
        await asyncio.sleep(0.1)  # later passes must not start it again
        assert miner.idle_channel is None
        assert len(miner.viewers) == 1


async def test_idle_watch_off_makes_no_lookups(tmp_path):
    miner, api = idle_miner(tmp_path)
    miner.settings.idle_watch = False
    async with running(miner):
        await until(lambda: api.campaign_calls >= 3)
        assert miner.reason in ("", "No live channel for any enabled campaign")
    assert "live" not in api.channel_calls and miner.viewers == []


async def test_same_idle_channel_keeps_its_watch(tmp_path):
    miner, api = idle_miner(tmp_path)
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        task = miner._watch_task
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 3)
        assert miner._watch_task is task and not task.done()
        miner.clock[0] += 601  # no stall detector and no browser for an idle watch
        await asyncio.sleep(0.15)
        assert miner._watch_task is task and not task.done()
    assert len(miner.viewers) == 1 and miner.browsers == []


async def test_new_livestream_restarts_the_idle_watch(tmp_path):
    miner, api = idle_miner(tmp_path)
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        api.channels["live"] = live("live", 6)
        await until(lambda: len(miner.viewers) == 2 and idle_slug(miner) == "live")
        assert miner.viewers[0].cancelled and miner.idle_channel.livestream_id == 6


async def test_idle_channel_offline_on_lost_connection_stops_it(tmp_path, caplog):
    miner, api = idle_miner(tmp_path)
    miner.refresh_every = 5  # only the lost connection can end this wait
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: idle_slug(miner) == "live")
            api.channels["live"] = offline("live")
            miner.viewers[0].lost.set()
            await until(lambda: miner.viewers[0].cancelled)
            await until(lambda: miner.idle_channel is None)  # cleared after the cancel
    assert "Idle channel live went offline" in [r.getMessage() for r in caplog.records]


async def test_auth_error_on_the_idle_liveness_check_keeps_session_and_watch(tmp_path):
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return seed

    miner, api = idle_miner(tmp_path)
    miner.renew = renew
    miner._session_checked = miner.monotonic()
    miner.refresh_every = 5
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        api.channel_errors["live"] = AuthError(401)
        calls = len(api.channel_calls)
        miner.viewers[0].lost.set()
        await until(lambda: len(api.channel_calls) > calls)
        await asyncio.sleep(0.05)
        assert not miner.viewers[0].cancelled and idle_slug(miner) == "live"
        assert miner.state == "idle"
    assert miner.sessions.present and renews == []


@pytest.mark.parametrize("change", ["switch_off", "block"])
async def test_idle_watch_ends_in_a_kick_backoff_when_off_or_blocked(tmp_path, change):
    miner, api = idle_miner(tmp_path)
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        miner.refresh_every = 5  # the backoff lasts; only _excluded can end the watch in it
        api.campaigns_error = True
        await until(lambda: miner.reason.startswith("Kick unavailable"))
        assert not miner.viewers[0].cancelled  # a Kick error alone keeps the idle watch
        if change == "switch_off":
            miner.set_idle_watch(False)
        else:
            miner.set_blocked(["live"])
        await until(lambda: miner.viewers[0].cancelled)
        assert miner.idle_channel is None


def test_set_idle_settings_save_and_roll_back(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    miner.set_idle_watch(False)
    miner.set_idle_channels(["chan_a"])
    loaded = Settings.load(tmp_path / "settings.json")
    assert loaded.idle_watch is False and loaded.idle_channels == ["chan_a"]
    assert miner._reselect

    def broken(path):
        raise OSError("disk full")

    miner.settings.save = broken
    with pytest.raises(OSError):
        miner.set_idle_watch(True)
    with pytest.raises(OSError):
        miner.set_idle_channels(["other"])
    assert miner.settings.idle_watch is False and miner.settings.idle_channels == ["chan_a"]


@pytest.mark.parametrize("refused", [False, True])
async def test_a_session_renewed_by_the_daily_check_restarts_the_idle_watch(tmp_path, refused):
    # The viewer holds a viewer token of the session it started with. refused: a 403 on the
    # first idle lookup keeps the running idle watch, which must not keep the old session.
    async def renew(*, seed=None):
        return [{"name": "session_token", "domain": ".kick.com", "value": "2|renewed"}]

    miner, api = idle_miner(tmp_path, idle=("first", "live"), first=offline("first"))
    miner.renew = renew
    miner.refresh_every = 0.3
    async with running(miner) as task:
        await until(lambda: idle_slug(miner) == "live")
        if refused:
            api.channel_errors["first"] = KickError(403)
        await until(lambda: miner.sessions.token() == "2|renewed", 3)
        await until(lambda: len(miner.viewers) >= 2, 3)
        assert miner.viewers[0].cancelled and not miner.viewers[-1].cancelled
        assert idle_slug(miner) == "live" and not task.done()


async def test_a_changed_session_restarts_the_campaign_watch(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.refresh_every = 30  # the restart must not wait for the timed refresh
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await miner.accept_cookies(cookie("pasted"))
        await until(lambda: len(miner.viewers) >= 2, 3)
        assert miner.viewers[0].cancelled and not miner.viewers[-1].cancelled


async def test_a_repasted_same_session_asks_for_no_new_pick(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.refresh_every = 30
    picks = []
    real = miner._select_and_watch

    async def counting():
        picks.append(1)
        await real()

    miner._select_and_watch = counting
    async with running(miner):
        await until(lambda: miner.state == "watching")
        before = len(picks)
        await miner.accept_cookies(list(COOKIES))
        await asyncio.sleep(0.3)
        assert len(picks) == before and len(miner.viewers) == 1


async def test_a_session_renewed_after_a_401_restarts_the_idle_watch(tmp_path):
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        api.auth_error = False
        return [{"name": "session_token", "domain": ".kick.com", "value": "2|renewed"}]

    miner, api = idle_miner(tmp_path)
    miner.renew = renew
    miner._session_checked = miner.monotonic()
    miner.refresh_every = 0.3
    async with running(miner) as task:
        await until(lambda: idle_slug(miner) == "live")
        api.auth_error = True
        await until(lambda: miner.sessions.token() == "2|renewed", 3)
        await until(lambda: len(miner.viewers) >= 2, 3)
        assert miner.viewers[0].cancelled and not miner.viewers[-1].cancelled
        assert len(renews) == 1 and not task.done()


def daily(threshold=60, progress=10, status="in_progress", ends_at="2026-10-16T00:00:00Z"):
    return Challenge("d", "Watch 60 minutes", status, "daily", ends_at, threshold, progress)


def daily_miner(tmp_path, idle=(), follows=(), found=("cat1",), **channels):
    """Nothing to mine, nothing live on the list or follows; `found` are live in category 7."""
    api = FakeAPI([camp("c1")], {"a": offline("a"), **{s: live(s) for s in found}, **channels})
    api.followed_slugs = set(follows)
    api.challenge_items = [daily()]
    api.category_live = {7: [LiveChannel(s, 5, "", True) for s in found]}
    miner = build(tmp_path, api)
    miner._session_checked = miner.monotonic()  # no daily session check in these tests
    miner.settings.idle_channels = list(idle)
    return miner, api


def daily_lines(caplog):
    return [r.getMessage() for r in caplog.records if "daily reward" in r.getMessage()]


@pytest.mark.parametrize("idle", [(), ("off",)])
async def test_daily_reward_watches_a_category_channel_when_nothing_else_is_live(
    tmp_path, idle, caplog
):
    miner, api = daily_miner(tmp_path, idle=idle, follows=("gone",), off=offline("off"))
    api.channels["gone"] = offline("gone")
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner) as task:
            await until(lambda: idle_slug(miner) == "cat1")
            calls = api.campaign_calls
            await until(lambda: api.campaign_calls >= calls + 3)
            assert idle_slug(miner) == "cat1" and not task.done()
            assert miner.state == "idle" and "for Watch 60 minutes" in miner.reason
    assert [w.args[0].slug for w in miner.viewers] == ["cat1"] and miner.browsers == []
    assert miner.daily_left == 50
    assert case_lines(caplog, "Nothing live on your list") == [
        "Nothing live on your list or follows; watching cat1 for Watch 60 minutes (50 min left)"
    ]
    assert "Nothing to mine, idle watching cat1" not in [r.getMessage() for r in caplog.records]


async def test_a_live_listed_channel_wins_over_the_daily_fallback(tmp_path):
    miner, api = daily_miner(tmp_path, idle=("live",), live=live("live"))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 2)
        assert idle_slug(miner) == "live"
    assert api.category_calls == [] and len(miner.viewers) == 1


@pytest.mark.parametrize(
    "item",
    [
        daily(status="claimable", progress=60),
        daily(status="claimed", progress=60),
        daily(progress=60),
        daily(progress=75),
        daily(threshold=None),
        replace(daily(), recurrence="one_off"),
    ],
)
async def test_no_daily_fallback_when_the_daily_minutes_are_met_or_unknown(tmp_path, item):
    miner, api = daily_miner(tmp_path)
    api.challenge_items = [item]
    async with running(miner) as task:
        await until(lambda: api.campaign_calls >= 3)
        assert not task.done()
    assert miner.daily_left is None
    assert api.category_calls == [] and miner.viewers == []


async def test_a_running_daily_fallback_stops_once_the_minutes_are_met(tmp_path):
    miner, api = daily_miner(tmp_path)
    async with running(miner) as task:
        await until(lambda: idle_slug(miner) == "cat1")
        api.challenge_items = [daily(status="claimable", progress=60)]
        await until(lambda: miner.viewers[0].cancelled)
        await asyncio.sleep(0.1)
        assert miner.idle_channel is None and len(miner.viewers) == 1 and not task.done()


async def test_no_daily_fallback_with_idle_watch_off(tmp_path):
    miner, api = daily_miner(tmp_path)
    miner.settings.idle_watch = False
    async with running(miner):
        await until(lambda: api.campaign_calls >= 3)
    assert miner.daily_left == 50
    assert api.category_calls == [] and miner.viewers == []


async def test_no_daily_fallback_with_case_opening_off(tmp_path):
    miner, api = daily_miner(tmp_path)
    miner.settings.open_cases = False
    async with running(miner):
        await until(lambda: api.campaign_calls >= 3)
    assert miner.daily_left is None and api.category_calls == [] and miner.viewers == []


async def test_daily_fallback_skips_blocked_and_cooling_channels(tmp_path):
    miner, api = daily_miner(tmp_path, found=("Bad", "cool", "cat1"))
    miner.settings.blocked_channels = ["bad"]
    miner.failed["cool"] = miner.monotonic()
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
    assert "Bad" not in api.channel_calls and "cool" not in api.channel_calls


async def test_daily_fallback_looks_further_when_a_result_is_not_watchable(tmp_path):
    miner, api = daily_miner(tmp_path, found=("nolid", "off2", "cat1"))
    api.channels.update(nolid=live("nolid", None), off2=offline("off2"))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")


@pytest.mark.parametrize("error", [KickError(403), KickError(429), AuthError(401), KickError(500)])
async def test_a_failed_daily_category_search_ends_the_pass_without_touching_the_session(
    tmp_path, error
):
    miner, api = daily_miner(tmp_path)
    api.category_errors[7] = error
    renews = []

    async def renew(*, seed=None):
        renews.append(seed)
        return seed

    miner.renew = renew
    async with running(miner) as task:
        await until(lambda: api.campaign_calls >= 4)
        assert not task.done()
        assert miner.state == "idle" and not miner.reason.startswith("Kick")
    assert miner.sessions.present and renews == [] and miner.login.calls == 0
    assert miner._auth_streak == 0 and miner.viewers == [] and "cat1" not in api.channel_calls
    if error.status in (403, 429):
        assert api.category_calls == [7]  # the category waits out its cooldown
        assert "category:7" in miner.failed and miner.cooldowns() == []
    else:
        assert len(api.category_calls) >= 3  # asked again at the next pass


@pytest.mark.parametrize("status", [403, 429])
async def test_a_refused_daily_channel_lookup_ends_the_pass_and_cools_the_channel(tmp_path, status):
    miner, api = daily_miner(tmp_path, found=("bad", "cat1"))
    api.channel_errors["bad"] = KickError(status)
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
    assert api.channel_calls.count("bad") == 1 and "bad" in miner.failed
    assert len(api.category_calls) >= 2  # the refusal ended the first pass


async def test_daily_fallback_moves_to_the_next_category_across_passes(tmp_path):
    miner, api = daily_miner(tmp_path)
    api.source = [camp("c1"), camp("c2", category=8), camp("c3", category=7)]
    api.category_live = {8: [LiveChannel("cat1", 5, "", True)]}
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
    assert api.category_calls[:2] == [7, 8]  # one search per pass, each category once


async def test_daily_fallback_stays_on_its_channel_while_it_is_live(tmp_path):
    miner, api = daily_miner(tmp_path, found=("cat1", "cat2"))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
        api.category_live[7] = [LiveChannel(s, 5, "", True) for s in ("cat2", "cat1")]
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 3)
        assert idle_slug(miner) == "cat1" and len(miner.viewers) == 1
        api.channels["cat1"] = offline("cat1")
        await until(lambda: idle_slug(miner) == "cat2")
    assert api.category_calls == [7, 7]  # no search while the running channel is live


async def test_a_refused_list_lookup_keeps_a_running_daily_fallback(tmp_path):
    miner, api = daily_miner(tmp_path, idle=("off",), off=offline("off"))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
        api.channel_errors["off"] = KickError(429)
        looked = api.channel_calls.count("off")
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 4)
        assert api.channel_calls.count("off") > looked
        assert idle_slug(miner) == "cat1" and not miner.viewers[0].cancelled
    assert len(miner.viewers) == 1


async def test_a_blocked_daily_fallback_channel_stops(tmp_path):
    miner, api = daily_miner(tmp_path, found=("cat1", "cat2"))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
        miner.set_blocked(["cat1"])
        await until(lambda: idle_slug(miner) == "cat2")
    assert miner.viewers[0].cancelled


async def test_no_category_for_the_daily_reward_is_logged_once_a_day(tmp_path, caplog):
    miner, api = daily_miner(tmp_path)
    api.source = [camp("c1", category=None)]
    day = [NOW]
    miner.now = lambda: day[0]
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: api.campaign_calls >= 4)
            day[0] += timedelta(hours=1)  # the same UTC day
            calls = api.campaign_calls
            await until(lambda: api.campaign_calls >= calls + 2)
            assert len(daily_lines(caplog)) == 1
            day[0] = NOW + timedelta(hours=13)  # the next UTC day and a new daily period
            api.challenge_items = [daily(ends_at="2026-10-17T00:00:00Z")]
            await until(lambda: len(daily_lines(caplog)) == 2)
    assert daily_lines(caplog) == ["No category to find a channel for the daily reward"] * 2
    assert api.category_calls == [] and miner.viewers == []


@pytest.mark.parametrize(
    ("items", "left"),
    [
        ([daily()], 50),
        ([daily(), daily(progress=50)], 50),  # the largest
        ([replace(daily(), id="x", progress=55), daily(threshold=30, progress=0)], 30),
        ([daily(progress=60)], None),
        ([daily(progress=61)], None),
        ([daily(progress=None)], None),
        ([daily(threshold=None, progress=None)], None),
        ([daily(status="claimable", progress=60), daily(status="claimed")], None),
        ([replace(daily(), recurrence="one_off")], None),
        ([daily(threshold=0, progress=0)], None),
        ([], None),
    ],
)
async def test_daily_left_is_the_largest_need_of_an_in_progress_daily(tmp_path, items, left):
    miner, api = daily_miner(tmp_path)
    api.challenge_items = items
    await miner._open_cases()
    assert miner.daily_left == left


@pytest.mark.parametrize(
    ("readings", "logged"),
    [
        # one line per 30-minute step; repeats and a failed read add nothing
        ([(10, 60), (10, 60), (20, 60), "error", (20, 60)], ["10/60"]),
        (
            [(0, 180), (6, 180), (12, 180), (30, 180), (36, 180), (61, 180)],
            ["0/180", "30/180", "61/180"],
        ),
        ([(12, 60), (12, 120)], ["12/60", "12/120"]),  # a new threshold logs
        # a finished daily leaves the list; the next day's first reading logs again
        ([(170, 180), "none", (5, 180)], ["170/180", "5/180"]),
        # a new period end logs its first reading even within the same step
        ([(12, 180), ("next", 3, 180)], ["12/180", "3/180"]),
    ],
)
async def test_daily_progress_is_logged_per_step_and_period(tmp_path, caplog, readings, logged):
    miner, api = daily_miner(tmp_path)
    with caplog.at_level("INFO", logger="src.miner"):
        for reading in readings:
            api.challenge_error = KickError(500) if reading == "error" else None
            if reading == "none":
                api.challenge_items = []
            elif reading != "error" and reading[0] == "next":
                api.challenge_items = [
                    daily(progress=reading[1], threshold=reading[2], ends_at="2026-10-17T00:00:00Z")
                ]
            elif reading != "error":
                api.challenge_items = [daily(progress=reading[0], threshold=reading[1])]
            await miner._open_cases()
    lines = [r.getMessage() for r in caplog.records if r.getMessage().endswith(" min")]
    assert lines == [f"Watch 60 minutes: {text} min" for text in logged]


async def test_daily_progress_log_names_the_case_that_needs_the_most(tmp_path, caplog):
    miner, api = daily_miner(tmp_path)
    api.challenge_items = [
        replace(daily(threshold=60, progress=20), id="a", name="Daily Reward"),
        replace(daily(threshold=180, progress=20), id="b", name="Sunset Reward Case"),
    ]
    with caplog.at_level("INFO", logger="src.miner"):
        await miner._open_cases()
    messages = [r.getMessage() for r in caplog.records]
    assert "Sunset Reward Case: 20/180 min" in messages
    assert not any(m.startswith("Daily reward:") for m in messages)


@pytest.mark.parametrize(
    ("ends_at", "later", "kept"),
    [
        ("2026-10-16T00:00:00Z", timedelta(hours=11), True),
        ("2026-10-16T00:00:00Z", timedelta(hours=12), False),
        ("2026-10-15T08:30:00-04:00", timedelta(minutes=30), False),  # 12:30 UTC
        ("2026-10-16T00:00:00", timedelta(hours=12), False),  # no zone: UTC
        ("", timedelta(hours=11, minutes=59), True),  # no end: the UTC day
        ("", timedelta(hours=12), False),
        ("not a date", timedelta(hours=12), False),
    ],
)
async def test_a_failed_read_keeps_daily_left_until_its_period_is_over(
    tmp_path, ends_at, later, kept
):
    miner, api = daily_miner(tmp_path)
    day = [NOW]
    miner.now = lambda: day[0]
    api.challenge_items = [daily(ends_at=ends_at)]
    await miner._open_cases()
    assert miner.daily_left == 50
    api.challenge_error = KickError(500)
    day[0] += later
    await miner._open_cases()
    assert miner.daily_left == (50 if kept else None)


async def test_a_period_that_ends_while_idle_stops_the_daily_fallback(tmp_path):
    miner, api = daily_miner(tmp_path)
    day = [NOW]
    miner.now = lambda: day[0]
    async with running(miner) as task:
        await until(lambda: idle_slug(miner) == "cat1")
        api.challenge_error = KickError(500)
        day[0] = NOW + timedelta(hours=12)
        await until(lambda: miner.viewers[0].cancelled)
        assert miner.daily_left is None and not task.done()


async def test_a_mineable_campaign_replaces_the_daily_fallback(tmp_path):
    miner, api = daily_miner(tmp_path)
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
        api.channels["a"] = ChannelInfo("a", 1, 2, True, [7])
        await until(lambda: miner.target is not None and miner.state == "watching")
        assert miner.idle_channel is None and miner.viewers[0].cancelled


def case(cid="s", progress=10, threshold=180, recurrence="one_off", name="Sunset"):
    return Challenge(
        cid, name, "in_progress", recurrence, "2026-10-16T00:00:00Z", threshold, progress
    )


def case_lines(caplog, text):
    return [r.getMessage() for r in caplog.records if text in r.getMessage()]


async def case_clock_on(miner, slug, cid="d"):
    """Wait until the stall clock of a case runs on this channel."""
    await until(lambda: miner._case_clock.get(cid, ("",))[0] == slug)


async def test_one_off_case_counts_after_progress_rises(tmp_path):
    miner, api = daily_miner(tmp_path, idle=("live",), live=live("live"))
    api.challenge_items = [case(progress=10)]
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        await until(lambda: miner.cases)
        assert miner.daily_left is None  # listed, not counted: nothing showed it moves
        assert [r["counted"] for r in miner.case_rows()] == [False]
        api.challenge_items = [case(progress=40)]
        miner.clock[0] += 1800  # no await in between: the read sees 30 minutes passed for 30
        await until(lambda: miner.daily_left == 140)
        assert miner.daily_case == "Sunset"
        assert [r["counted"] for r in miner.case_rows()] == [True]


async def test_featured_case_counts_without_a_rise(tmp_path):
    # Kick's focused (featured) crate is shown in watch minutes, like the daily one.
    miner, api = daily_miner(tmp_path, idle=("live",), live=live("live"))
    api.challenge_items = [replace(case(progress=10), featured=True)]
    async with running(miner):
        await until(lambda: miner.daily_left == 170)
        assert miner.daily_case == "Sunset"
        assert [r["counted"] for r in miner.case_rows()] == [True]


async def stall_twice(miner):
    await until(lambda: idle_slug(miner) == "cat1")
    await case_clock_on(miner, "cat1", "s")
    miner.clock[0] += 2701
    await until(lambda: idle_slug(miner) == "cat2")
    await case_clock_on(miner, "cat2", "s")
    miner.clock[0] += 2701


@pytest.mark.parametrize(
    ("recurrence", "seasonal"), [("one_off", True), ("daily", True), ("one_off", False)]
)
async def test_flat_seasonal_crate_is_left_after_two_stalls_until_its_next_period(
    tmp_path, caplog, recurrence, seasonal
):
    # Counted from the start, but a crate credited only elsewhere must not hop channels forever,
    # whatever recurrence Kick gives it; a new period gives it another try.
    miner, api = daily_miner(tmp_path, found=("cat1", "cat2"))
    crate = replace(case(progress=10, recurrence=recurrence), featured=True, seasonal=seasonal)
    api.challenge_items = [crate]
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await stall_twice(miner)
            await until(lambda: miner.daily_left is None)
            assert case_lines(caplog, "Sunset does not count watch time, leaving it until it moves")
            api.challenge_items = [replace(crate, ends_at="2026-10-17T00:00:00Z")]  # same 10
            miner.clock[0] += 600
            await until(lambda: miner.daily_left == 170)


async def test_a_new_period_restarts_the_stall_clock_of_a_left_case(tmp_path, caplog):
    miner, _ = daily_miner(tmp_path)
    crate = replace(case(progress=10), featured=True, seasonal=True)
    miner._case_seen_at(crate, "cat1", 0.0)
    miner._case_idle.add("s")
    miner._case_stalls["s"] = 2
    miner._case_clock["s"] = ("cat1", 0.0)  # set at the leave
    miner._case_seen_at(replace(crate, ends_at="2026-10-17T00:00:00Z"), "cat1", 9000.0)
    assert "s" not in miner._case_idle and "s" not in miner._case_stalls
    assert "s" not in miner._case_clock
    with caplog.at_level("INFO", logger="src.miner"):
        miner._log_case(crate, "P")
    assert case_lines(caplog, "Case seen:") == [
        "Case seen: Sunset (in_progress, one_off, featured, event, until P)"
    ]


async def test_flat_featured_daily_reward_without_an_event_is_never_left(tmp_path, caplog):
    # Kick's JS: a challenge without active_period is the plain daily reward, credited anywhere.
    miner, api = daily_miner(tmp_path, found=("cat1", "cat2"))
    api.challenge_items = [replace(case(progress=10, recurrence="daily"), featured=True)]
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await stall_twice(miner)
            await until(lambda: len(case_lines(caplog, "does not count watch time on")) == 2)
            assert miner.daily_left == 170
    assert not case_lines(caplog, "leaving it until it moves")


async def test_a_case_whose_period_is_over_does_not_hide_the_others(tmp_path):
    # A stale window on the case that needs the most must not end the daily minutes.
    miner, _ = daily_miner(tmp_path)
    miner.now = lambda: NOW
    old = replace(case(cid="old", progress=0), ends_at="2026-10-15T00:00:00Z", featured=True)
    miner._case_clock["old"] = ("cat1", 0.0)  # a stale period does not keep its flat time
    miner._read_cases([old, daily()])
    assert miner.daily_left == 50 and miner.daily_minutes() == 50
    assert "old" not in miner._case_clock


async def test_a_case_whose_period_is_over_is_not_stalled_on_the_watched_channel(tmp_path):
    # Its flat time is no evidence: no cooldown, no stall, and the clock is dropped.
    miner, _ = daily_miner(tmp_path)
    miner.now = lambda: NOW
    miner._watch_task = asyncio.get_running_loop().create_future()  # a running watch
    miner.idle_channel = live("cat1")
    miner._idle_daily = True
    old = replace(case(cid="old", progress=0), ends_at="2026-10-15T00:00:00Z", featured=True)
    miner._case_clock["old"] = ("cat1", miner.monotonic() - 2701)
    miner._read_cases([old, daily()])
    assert "old" not in miner._case_clock and "old" not in miner._case_stalls
    assert "case:cat1" not in miner.failed


async def test_case_seen_line_without_description_or_with_a_long_name(tmp_path, caplog):
    miner, _ = daily_miner(tmp_path)
    blank = replace(case(cid="a", name="Plain"), description=" \n ")
    long = replace(case(cid="b", name="N" * 500), featured=True)
    wordy = replace(case(cid="c", name="W"), description="a\r\nb\x1b\u2028c " + "d" * 500)
    with caplog.at_level("INFO", logger="src.miner"):
        miner._log_case(blank, "P")
        miner._log_case(long, "P")
        miner._log_case(wordy, "P" * 300)
    assert case_lines(caplog, "Case seen:") == [
        "Case seen: Plain (in_progress, one_off, until P)",
        f"Case seen: {'N' * 80} (in_progress, one_off, featured, until P)",
        f"Case seen: W ({('in_progress, one_off, until ' + 'P' * 300)[:120]}): "
        + ("a b c " + "d" * 500)[:200],  # \r\n and   are spaces, \x1b dropped
    ]


async def test_every_listed_case_is_logged_once_per_status(tmp_path, caplog):
    miner, api = daily_miner(tmp_path)
    xmas = replace(
        case(cid="x", name="Christmas Reward Case"),
        status="locked",
        featured=True,
        description="Watch\nRust\x1b",
    )
    api.challenge_items = [xmas]
    with caplog.at_level("INFO", logger="src.miner"):
        await miner._open_cases()
        await miner._open_cases()
        api.challenge_items = [replace(xmas, status="claimable")]
        await miner._open_cases()
        await miner._open_cases()
    assert case_lines(caplog, "Case seen:") == [
        "Case seen: Christmas Reward Case (locked, one_off, featured, until 2026-10-16T00:00:00Z):"
        " Watch Rust",
        "Case seen: Christmas Reward Case (claimable, one_off, featured, until 2026-10-16T00:00:00Z):"
        " Watch Rust",
    ]


async def test_case_need_is_largest_open_case(tmp_path):
    miner, api = daily_miner(tmp_path)
    api.challenge_items = [
        daily(),
        case("big", progress=0, recurrence="daily", name="Big"),
        case("one", progress=0),
    ]
    await miner._open_cases()
    assert (miner.daily_left, miner.daily_case) == (180, "Big")
    rows = miner.case_rows()
    assert [(r["name"], r["counted"]) for r in rows] == [
        ("Watch 60 minutes", True),
        ("Big", True),
        ("Sunset", False),
    ]
    assert set(rows[0]) == {
        "name",
        "status",
        "recurrence",
        "progress",
        "threshold",
        "ends_at",
        "counted",
    }


async def test_daily_case_stall_switches_channel_then_retries(tmp_path, caplog):
    miner, api = daily_miner(tmp_path, found=("cat1", "cat2"))
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: idle_slug(miner) == "cat1")
            await case_clock_on(miner, "cat1")
            miner.clock[0] += 2701
            await until(lambda: idle_slug(miner) == "cat2")
            assert "case:cat1" in miner.failed and miner.daily_left == 50  # still counted
            assert case_lines(caplog, "does not count watch time on cat1, trying another") == [
                "Watch 60 minutes does not count watch time on cat1, trying another channel"
            ]
            await case_clock_on(miner, "cat2")  # the clock restarted on the new channel
            await asyncio.sleep(0.2)
            assert idle_slug(miner) == "cat2"
            # a failed read changes nothing: the clock keeps its start (it used to restart)
            since = miner._case_clock["d"]
            api.challenge_error = KickError(500)
            calls = api.challenge_calls
            await until(lambda: api.challenge_calls > calls + 1)
            api.challenge_error = None
            await asyncio.sleep(0.2)
            assert miner._case_clock["d"] == since and idle_slug(miner) == "cat2"
            miner.clock[0] += 4 * 2700 + 1  # cat1 has cooled down by now: tried again
            await until(lambda: idle_slug(miner) == "cat1")
    assert miner.daily_left == 50


async def test_case_stall_never_cools_mining_or_idle(tmp_path, caplog):
    miner, api = daily_miner(tmp_path, idle=("live",), live=live("live"))
    miner.failed["case:a"] = miner.monotonic()  # a case cooldown never hides a mined channel
    # A 45-minute jump would trip the stall detector, and the browser switch restarts the viewer
    # (a gap that resets the case clock); this test is about the flat case alone.
    miner._detector.stalled = lambda minutes, now: False
    api.channels["a"] = ChannelInfo("a", 1, 2, True, [7])
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: miner.target is not None and miner.state == "watching")
            await case_clock_on(miner, "a")
            miner.clock[0] += 2701
            await until(lambda: case_lines(caplog, "has not moved for 45 min on a"))
            miner.clock[0] += 2701
            await asyncio.sleep(0.2)
            api.channels["a"] = offline("a")
            await until(lambda: idle_slug(miner) == "live")
            await case_clock_on(miner, "live")
            miner.clock[0] += 2701
            await until(lambda: case_lines(caplog, "has not moved for 45 min on live"))
    assert not [k for k in miner.failed if k != "case:a" and k.startswith("case:")]
    assert len(case_lines(caplog, "has not moved for 45 min on a")) == 1
    assert len(case_lines(caplog, "has not moved for 45 min")) == 2


async def test_one_off_case_stops_after_second_stall(tmp_path, caplog):
    miner, api = daily_miner(tmp_path, idle=("live",), found=("cat1", "cat2"), live=live("live"))
    api.challenge_items = [case(progress=10)]
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: idle_slug(miner) == "live")
            await until(lambda: miner._case_seen.get("s") == 10)
            api.challenge_items = [case(progress=20)]
            miner.clock[0] += 600
            await until(lambda: miner.daily_left == 160)
            api.channels["live"] = offline("live")
            await until(lambda: idle_slug(miner) == "cat1")
            await case_clock_on(miner, "cat1", "s")
            miner.clock[0] += 2701
            await until(lambda: idle_slug(miner) == "cat2")
            await case_clock_on(miner, "cat2", "s")
            miner.clock[0] += 2701
            await until(lambda: miner.daily_left is None)
            assert case_lines(caplog, "Sunset does not count watch time, leaving it until it moves")
            await until(lambda: miner.viewers[-1].cancelled)
            api.challenge_items = [case(progress=30)]  # it moves: counted again
            miner.clock[0] += 600
            await until(lambda: miner.daily_left == 150)


async def test_cases_met_returns_to_idle(tmp_path):
    miner, api = daily_miner(tmp_path, idle=("live",), live=offline("live"))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
        api.challenge_items = [daily(status="claimable", progress=60)]
        await until(lambda: miner.viewers[0].cancelled and miner.daily_left is None)
        api.channels["live"] = live("live")
        await until(lambda: idle_slug(miner) == "live")


async def test_cases_listed_once_per_day(tmp_path, caplog):
    miner, api = daily_miner(tmp_path)
    api.challenge_items = [daily(), case(progress=5)]
    day = [NOW]
    miner.now = lambda: day[0]
    with caplog.at_level("INFO", logger="src.miner"):
        await miner._open_cases()
        await miner._open_cases()
        day[0] = NOW + timedelta(hours=13)
        await miner._open_cases()
    assert (
        case_lines(caplog, "Cases:")
        == ["Cases: Watch 60 minutes 10/60 min (daily), Sunset 5/180 min (one_off)"] * 2
    )


async def test_daily_case_kept(tmp_path):
    miner, api = daily_miner(tmp_path)
    api.challenge_items = [Challenge("g", "Sunset Reward Case", "in_progress", "daily", "", 180, 0)]
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
        assert miner.daily_left == 180 and "for Sunset Reward Case" in miner.reason


async def prime(miner):
    """One refresh's worth of state, so a test can call _idle_pick pass by pass."""
    miner.campaigns = await miner.api.campaigns()
    await miner._refresh_followed()
    await miner._open_cases()


@pytest.mark.parametrize("error", [KickError(404), KickError(500), KickError(0), AuthError(401)])
async def test_a_failed_daily_category_search_moves_on_to_the_next_category(tmp_path, error):
    miner, api = daily_miner(tmp_path, found=("cat8",))
    api.source = [camp("c1"), camp("c2", category=8)]
    api.category_live = {8: [LiveChannel("cat8", 5, "", True)]}
    api.category_errors[7] = error
    await prime(miner)
    first = await miner._idle_pick()
    second = await miner._idle_pick()
    assert first is None and second is not None and second.slug == "cat8" and miner._idle_daily
    assert api.category_calls == [7, 8]
    assert miner.sessions.present and miner._auth_streak == 0 and miner.failed == {}


async def test_daily_lookups_share_the_budget_of_the_pass_and_never_repeat_a_slug(tmp_path):
    follows = tuple(f"f{i:02}" for i in range(12))
    found = ("cat1", "x0", "X0", *(f"x{i}" for i in range(1, 12)))
    miner, api = daily_miner(tmp_path, follows=follows, found=found)
    api.channels.update({f: offline(f) for f in follows})
    await prime(miner)
    first = await miner._idle_pick()
    assert first is not None and first.slug == "cat1"
    await miner._start_watch(first, "websocket")
    api.channels["cat1"] = offline("cat1")
    for slug in found[1:]:
        api.channel_errors[slug] = KickError(500)
    api.channel_calls.clear()
    miner._forget_lookups()
    assert await miner._idle_pick() is None
    daily = [c for c in api.channel_calls if not c.startswith("f")]
    # ten offline follows used the pass up; three lookups are always left for the daily reward
    assert len(api.channel_calls) == 13 and len(daily) == 3 and daily.count("cat1") == 1
    assert len({c.lower() for c in daily}) == len(daily)
    await miner._stop_watch()


async def test_daily_categories_leave_out_disabled_and_skipped_games_queue_first(tmp_path):
    miner, api = daily_miner(tmp_path, found=())
    api.source = [
        camp("old", ends_in_h=-2, status="expired", category=10),  # expired is fine
        camp("off", category=8),
        camp("skip", category=9),
        camp("c1"),
    ]
    miner.settings.disabled_campaigns = ["off"]
    miner.settings.game_order = [{"id": 7, "name": "G"}, {"id": 10, "name": "H"}]
    miner.settings.unlisted = "skip"
    await prime(miner)
    for _ in range(2):
        assert await miner._idle_pick() is None
        miner._forget_lookups()
    assert api.category_calls == [7, 10, 7, 10]


async def test_switching_case_opening_off_stops_a_running_daily_fallback(tmp_path):
    miner, api = daily_miner(tmp_path)
    await prime(miner)
    first = await miner._idle_pick()
    assert first is not None and first.slug == "cat1"
    await miner._start_watch(first, "websocket")
    miner.set_open_cases(False)
    assert miner.daily_left is None
    assert await miner._idle_pick() is None  # a cached pass: no _open_cases in between
    await miner._stop_watch()


@pytest.mark.parametrize("case", ["running", "period over", "stopped", "paused", "signed out"])
async def test_the_snapshot_shows_daily_minutes_only_while_they_count(tmp_path, case, fake_login):
    miner, api = daily_miner(tmp_path)
    await prime(miner)
    if case == "period over":
        miner.now = lambda: NOW + timedelta(hours=12)
    elif case == "stopped":
        miner.settings.mining_enabled = False
    elif case == "paused":
        miner.settings.paused_until = (NOW + timedelta(hours=1)).isoformat()
    elif case == "signed out":
        miner.sessions.clear()
    left = snapshot(miner, fake_login, LogBuffer(), now=NOW)["miner"]["daily_left"]
    assert left == (50 if case == "running" else None)


async def test_snapshot_does_not_clear_daily_minutes(tmp_path, fake_login):
    miner, api = daily_miner(tmp_path)
    await prime(miner)
    miner.now = lambda: NOW + timedelta(hours=12)  # the period is over
    for _ in range(2):
        assert snapshot(miner, fake_login, LogBuffer(), now=NOW)["miner"]["daily_left"] is None
    assert miner.daily_left == 50  # only the miner's own passes drop it


@pytest.mark.parametrize(
    ("idle", "follows", "kept"),
    [
        ((), (), True),
        (("off",), (), True),
        (("off",), ("Cat1",), False),  # followed, though the idle list is in use
        (("cat1",), (), False),
        ((), ("cat1",), False),
    ],
)
async def test_a_listed_or_followed_channel_is_never_a_daily_fallback(
    tmp_path, idle, follows, kept
):
    miner, api = daily_miner(tmp_path, idle=idle, follows=follows)
    await prime(miner)
    assert miner._daily_fallback(live("cat1")) is kept


async def test_a_reordered_category_keeps_the_running_watch(tmp_path, caplog):
    # Kick sorts the category by viewers; two followed channels that swap places at a refresh
    # must not move the watch back and forth.
    channels = {s: ChannelInfo(s, 1, 2, True, [7]) for s in ("a", "b")}
    api = FakeAPI([camp("c1", channels=())], channels)
    api.followed_slugs = {"a", "b"}
    api.category_live[7] = [LiveChannel("a", 10, "", True), LiveChannel("b", 5, "", True)]
    miner = build(tmp_path, api)
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: miner.target is not None and miner.target.channel.slug == "a")
            api.category_live[7] = list(reversed(api.category_live[7]))
            await asyncio.sleep(0.3)  # several refreshes (every 0.05 s)
            assert miner.target is not None and miner.target.channel.slug == "a"
    assert len(miner.viewers) == 1
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Watching ")]
    assert lines == ["Watching a for c1 (followed)"]


async def test_follows_flagged_offline_cost_no_lookup_in_the_pick(tmp_path):
    channels = {
        "dark": ChannelInfo("dark", 1, 2, False, [7]),
        "maybe": ChannelInfo("maybe", 1, 2, True, [7]),
        "top": ChannelInfo("top", 1, 2, True, [7]),
    }
    api = FakeAPI([camp("c1", channels=())], channels)
    api.followed_slugs = {"dark", "maybe"}  # tried alphabetically up to the first live one
    api.followed_flags = {"dark": False}  # no flag for "maybe": Kick did not say
    api.category_live[7] = [LiveChannel("top", 5, "", True)]
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
    assert "maybe" in api.channel_calls and "dark" not in api.channel_calls


async def test_the_watched_followed_channel_stays_when_its_flag_turns_offline(tmp_path):
    # the flag is Kick's list view; the channel lookup still says live, so the watch is kept
    channels = {"f": ChannelInfo("f", 1, 2, True, [7]), "o": ChannelInfo("o", 1, 2, True, [7])}
    api = FakeAPI([camp("c1", channels=())], channels)
    api.followed_slugs = {"f"}
    api.category_live[7] = [LiveChannel("o", 5, "", True)]
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.target is not None and miner.target.channel.slug == "f")
        api.followed_flags = {"f": False}
        miner.clock[0] += 31
        miner.reload()
        await until(lambda: miner.followed_live.get("f") is False)
        await asyncio.sleep(0.2)  # a refresh after the flag changed
        assert miner.target is not None and miner.target.channel.slug == "f"


def live_in(slug, category=7):
    return ChannelInfo(slug, 1, 2, True, [category])


async def test_an_offline_flagged_only_follow_keeps_the_scan_for_the_owners_pick(tmp_path):
    channels = {"a": live_in("a"), "p": live_in("p", 8), "f": ChannelInfo("f", 1, 2, False, [7])}
    api = FakeAPI([camp("A", 5, channels=()), camp("B", 48, channels=(), category=8)], channels)
    api.followed_slugs, api.followed_flags = {"f"}, {"f": False}
    api.category_live = {7: [LiveChannel("a", 5, "", True)], 8: [LiveChannel("p", 5, "", True)]}
    miner = build(tmp_path, api)
    miner.settings.channel_overrides = {"B": "p"}
    async with running(miner):
        await until(lambda: miner.state == "watching")
        assert miner.target.campaign.id == "B" and miner.target.channel.slug == "p"


async def test_offline_flags_expire_when_the_followed_read_keeps_failing(tmp_path):
    channels = {"a": live_in("a"), "p": live_in("p")}
    api = FakeAPI([camp("A", 5, channels=("p",))], channels)
    api.followed_slugs, api.followed_flags = {"p"}, {"p": False}
    miner = build(tmp_path, api)
    await miner._refresh_followed()
    assert miner.followed_live == {"p": False}
    api.followed_error = KickError(500)
    await miner._refresh_followed()
    assert miner.followed == {"p"} and miner.followed_live == {}  # last good set, no stale flags


async def test_offline_flagged_follows_do_not_take_the_stack_slots_of_a_live_channel(tmp_path):
    channels = {s: live_in(s) for s in ("a", "z")}
    channels |= {g: ChannelInfo(g, 1, 2, False, [7]) for g in ("g1", "g2", "g3")}
    listing = camp("L", 48, channels=("g1", "g2", "g3", "z"))
    api = FakeAPI([camp("A", 5, channels=()), listing], channels)
    api.followed_slugs = {"g1", "g2", "g3"}
    api.followed_flags = dict.fromkeys(api.followed_slugs, False)
    api.category_live[7] = [LiveChannel("a", 5, "", True)]
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        assert miner.target.channel.slug == "z"
    assert not {"g1", "g2", "g3"} & set(api.channel_calls)


async def test_a_follow_in_the_category_result_is_tried_whatever_its_stale_flag(tmp_path):
    channels = {s: live_in(s) for s in ("a", "f")}
    api = FakeAPI([camp("A", 5, channels=())], channels)
    api.followed_slugs, api.followed_flags = {"f"}, {"f": False}
    api.category_live[7] = [LiveChannel("a", 10, "", True), LiveChannel("f", 5, "", True)]
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        assert miner.target.channel.slug == "f"


async def test_a_watched_channel_whose_lookup_keeps_failing_is_left_after_the_stalls(tmp_path):
    # The pick keeps a watched channel through a failed lookup; the poll's channel check must
    # not raise either, or the stall checks that end a dead watch would never run.
    channels = {s: ChannelInfo(s, 1, 2, True, [7]) for s in ("a", "b")}
    api = FakeAPI([camp("c1", channels=("a", "b"))], channels)
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.path == "websocket" and miner.target.channel.slug == "a")
        api.channel_errors["a"] = KickError(500)
        miner.clock[0] += 500
        await asyncio.sleep(0.3)
        miner.clock[0] += 101
        await until(lambda: miner.path == "browser")
        miner.clock[0] += 601
        await until(lambda: miner.target is not None and miner.target.channel.slug == "b")


@pytest.mark.parametrize(
    ("status", "text"),
    [(0, "network error"), (200, "HTTP 200, not JSON"), (404, "HTTP 404"), (503, "HTTP 503")],
)
@pytest.mark.parametrize("check", ["Channel", "Liveness"])
async def test_a_failed_channel_check_logs_what_kick_answered(
    tmp_path, caplog, check, status, text
):
    channels = {"a": ChannelInfo("a", 1, 2, True, [7])}
    api = FakeAPI([camp("c1", channels=("a",))], channels)
    miner = build(tmp_path, api)
    miner.refresh_every = 600  # the clock jump is a poll, not a refresh
    async with running(miner):
        await until(lambda: miner.path == "websocket")
        api.channel_errors["a"] = KickError(status, "<html>secret-body</html>")
        if check == "Liveness":
            miner.viewers[0].lost.set()
        else:
            miner.clock[0] += 121
        await until(lambda: f"{check} check failed" in caplog.text)
    assert f"{check} check failed: {text}" in caplog.text
    assert "secret-body" not in caplog.text


@pytest.mark.parametrize(
    ("change", "text"),
    [
        ("offline", "a went offline, picking the next channel"),
        ("restart", "a went offline, picking the next channel"),
        ("category", "a changed category, picking the next channel"),
        ("claimed", "a: Tier1 is done or no longer available, picking again"),
        ("tier", "a: Tier1 is done or no longer available, picking again"),
        ("lost-category", "a changed category, picking the next channel"),
    ],
)
async def test_the_poll_logs_why_it_leaves_a_channel(tmp_path, caplog, change, text):
    # Before, only a lost connection logged "went offline"; the poll changed channel silently.
    caplog.set_level("INFO", logger="src.miner")
    tiers = [Reward("r1", "Tier1", "", 60), Reward("r2", "Tier2", "", 120)]
    api = FakeAPI([camp("c1", channels=("a", "b"), rewards=tiers)], two_channels())
    miner = build(tmp_path, api)
    miner.refresh_every = 600  # the clock jump is a poll, not a refresh
    async with running(miner):
        await until(lambda: miner.path == "websocket" and miner.target.channel.slug == "a")
        if change == "lost-category":  # the check after a dropped viewer connection
            api.channels["a"] = ChannelInfo("a", 1, 2, True, [8])
            miner.viewers[0].lost.set()
            await until(lambda: text in caplog.text)
            return
        if change == "tier":  # a finished tier of a campaign with more to earn
            api.progress_minutes["r1"] = 1.0
            miner.clock[0] += 121
            await until(lambda: text in caplog.text)
            await until(lambda: miner.target is not None and miner.target.reward.id == "r2")
            return
        if change == "offline":
            api.channels["a"] = ChannelInfo("a", 1, None, False, [7])
        elif change == "restart":
            api.channels["a"] = ChannelInfo("a", 1, 9, True, [7])
        elif change == "category":
            api.channels["a"] = ChannelInfo("a", 1, 2, True, [8])
        else:
            api.claimed.add("r1")  # claimed on Kick's side
        miner.clock[0] += 121
        await until(lambda: text in caplog.text)
    assert caplog.text.count(", picking ") == 1


@pytest.mark.parametrize(
    ("reasons", "text"),
    [
        (set(), "No live channel for any enabled campaign"),
        (
            {"not in your priority list"},
            "No campaign of a game on your priority list has a live channel",
        ),
        (
            {"not in your priority list", "all live channels are blocked"},
            "No campaign of a game on your priority list has a live channel",
        ),
        (
            {"all live channels are blocked"},
            "Every live channel of the enabled campaigns is blocked",
        ),
        (
            {"all its channels are blocked"},
            "Every channel of the enabled campaigns is blocked",
        ),
        (
            {"all live channels are blocked", "all its channels are blocked"},
            "Every channel of the enabled campaigns is blocked",
        ),
        ({"all remaining rewards are ignored"}, "Every remaining reward is ignored"),
        (
            {"all live channels are blocked", "all remaining rewards are ignored"},
            "Blocked channels and ignored rewards leave nothing to watch",
        ),
        (
            {"all its channels are blocked", "all remaining rewards are ignored"},
            "Blocked channels and ignored rewards leave nothing to watch",
        ),
        (
            {"Kick refused the channel search"},
            "Kick refused the channel search; the miner asks again within 10 minutes",
        ),
        (
            {"Kick refused the channel search", "all live channels are blocked"},
            "No live channel for any enabled campaign; "
            "Kick refused a channel search, retrying within 10 minutes",
        ),
        (
            {"Kick refused the channel search", "all remaining rewards are ignored"},
            "No live channel for any enabled campaign; "
            "Kick refused a channel search, retrying within 10 minutes",
        ),
        (
            {"live channels on cooldown"},
            "No live channel is left to try; "
            "those that failed a moment ago get another try within 10 minutes",
        ),
        (
            {"live channels on cooldown", "no live channel", "not in your priority list"},
            "No live channel is left to try; "
            "those that failed a moment ago get another try within 10 minutes",
        ),
        (
            {"live channels on cooldown", "Kick refused the channel search"},
            "No live channel is left to try; "
            "those that failed a moment ago get another try within 10 minutes; "
            "Kick refused a channel search, retrying within 10 minutes",
        ),
        ({"something else"}, "No live channel for any enabled campaign"),
    ],
)
def test_idle_text(reasons, text):
    assert idle_text(reasons) == text


class ScriptedAPI(FakeAPI):
    """campaigns() answers `script` first (True = no campaigns), then the source; it records the
    miner's list and state as each call starts, which is what the previous answer left behind."""

    def __init__(self, campaigns):
        super().__init__(campaigns)
        self.script: list[bool] = []
        self.miner = None
        self.before: list[tuple[int, str]] = []

    async def campaigns(self):
        self.before.append((len(self.miner.campaigns), self.miner.state))
        if self.script and self.script.pop(0):
            self.campaign_calls += 1
            return []
        return await super().campaigns()


async def test_an_empty_campaign_answer_keeps_the_watch(tmp_path):
    api = ScriptedAPI([camp("c1")])
    miner = api.miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        calls = api.campaign_calls
        # two empty answers, a full one (the count restarts), two more empty ones
        api.script = [True, True, False, True, True]
        await until(lambda: api.campaign_calls >= calls + 7)
        assert miner.state == "watching" and miner.target.channel.slug == "a"
    assert all(count == 1 and state != "idle" for count, state in api.before[1:])


async def test_three_empty_campaign_answers_go_idle(tmp_path):
    api = ScriptedAPI([camp("c1")])
    miner = api.miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        calls = api.campaign_calls
        api.script = [True] * 100
        await until(lambda: miner.campaigns == [])
        assert api.campaign_calls - calls >= 3
        await until(lambda: miner.state == "idle")


# --- Link state in the miner ---


def sponsor(cid, org="org1", ends_in_h=24, status="active", rewards=None, **kw):
    campaign = camp(cid, ends_in_h, status=status, rewards=rewards, **kw)
    campaign.link_url, campaign.organization, campaign.organization_id = "https://link", "Acme", org
    return campaign


def two_rewards(cid, done=(1,)):
    """Two named rewards; the ones at `done` indexes have the progress of a finished reward."""
    return [Reward(f"{cid}-r{i}", f"Name{i}", "", 60, 1.0 if i in done else 0.0) for i in (1, 2)]


BARE_400 = ClaimResult(False, message="Kick request failed with HTTP 400", status=400)


def link_miner(tmp_path, *campaigns, **link_state):
    api = FakeAPI(list(campaigns))
    miner = build(tmp_path, api)
    miner.campaigns = [replace(c, rewards=[replace(r) for r in c.rewards]) for c in campaigns]
    miner.settings.link_state.update(link_state)
    return miner, api


def queued(miner):
    return [c.id for c in miner.queue()]


@pytest.mark.parametrize("state", ["paused", "stopped", "needs_login"])
def test_inventory_groups_do_not_depend_on_the_miner_state(tmp_path, fake_login, state):
    miner, _ = link_miner(tmp_path, camp("c1"), camp("c2", 48), sponsor("c3"), org1="unlinked")
    miner.settings.disabled_campaigns = ["c2"]

    def inputs():
        data = snapshot(miner, fake_login, LogBuffer(), now=NOW)
        return (
            {q["id"] for q in data["queue"]},
            {c["id"]: (c["needs"], c["skip_code"], c["sponsor"]) for c in data["campaigns"]},
        )

    miner.state, miner.target = "watching", None
    before = inputs()
    assert before[0] == {"c1"} and before[1]["c3"][0] == "link"
    miner.state, miner.skipped = state, {}
    miner.settings.mining_enabled = state != "stopped"
    miner.settings.paused_until = "2099-01-01T00:00:00+00:00" if state == "paused" else ""
    assert inputs() == before


async def test_link_refused_campaign_not_mined(tmp_path):
    miner, _ = link_miner(tmp_path, sponsor("c1", rewards=two_rewards("c1", (1,))), org1="linked")
    miner.campaigns[0].connect_url = "https://x"
    assert queued(miner) == [] and miner.ranking().skipped["c1"] == "needs an account link"
    await miner._claim()  # the claim succeeds
    assert miner.campaigns[0].connect_url == "" and queued(miner) == ["c1"]


@pytest.mark.parametrize(
    ("status", "refused"), [(409, True), (404, True), (403, False), (429, False), (500, False)]
)
async def test_4xx_refusal_stops_campaign(tmp_path, status, refused):
    miner, api = link_miner(tmp_path, camp("c1", rewards=two_rewards("c1", (1,))))
    api.claim_result = ClaimResult(False, message="no", status=status)
    await miner._claim()
    assert (miner.refused == {"c1"}) is refused
    assert (queued(miner) == []) is refused
    if refused:
        assert miner.ranking().skipped["c1"] == "Kick refused its claim"
    api.claim_result = None
    miner.clock[0] += 301
    await miner._claim()  # a later claim succeeds
    assert miner.refused == set() and queued(miner) == ["c1"]


async def test_mine_unlinked_mines_link_refused_campaign(tmp_path):
    miner, api = link_miner(tmp_path, sponsor("c1", rewards=two_rewards("c1", (1,))))
    api.claim_result = ClaimResult(False, "https://x")
    miner.settings.mine_unlinked = True
    await miner._claim()
    assert miner.campaigns[0].connect_url == "https://x"
    assert queued(miner) == ["c1"] and miner.refused == set()


def refused_setup(tmp_path, rewards=None):
    campaign = camp("c1", rewards=rewards or two_rewards("c1", (1,)))
    miner, api = link_miner(tmp_path, campaign)
    api.progress_minutes = {r.id: 1.0 for r in campaign.rewards if r.progress}
    api.claim_result = ClaimResult(False, message="no", status=409)
    return miner, api


async def test_refused_cleared_by_hand_claim(tmp_path):
    miner, api = refused_setup(tmp_path)
    await miner._refresh()
    await miner._claim()
    assert miner.refused == {"c1"}
    await miner._refresh()
    assert miner.refused == {"c1"}  # the reward still waits
    api.claimed.add("c1-r1")  # claimed on kick.com
    await miner._refresh()
    assert miner.refused == set()


async def test_refused_cleared_when_reward_ignored(tmp_path):
    miner, _ = refused_setup(tmp_path)
    await miner._refresh()
    await miner._claim()
    miner.set_ignored(["name1"])
    await miner._refresh()
    assert miner.refused == set()


async def test_ignored_waiting_reward_frees_campaign(tmp_path):
    miner, api = refused_setup(tmp_path)
    api.claim_result = ClaimResult(False, "https://x")
    await miner._refresh()
    await miner._claim()
    await miner._refresh()
    assert miner.campaigns[0].connect_url == "https://x"  # the waiting reward keeps it
    miner.set_ignored(["name1"])
    await miner._refresh()
    assert miner.campaigns[0].connect_url == ""


async def test_mine_unlinked_off_passes_empty_links(tmp_path, monkeypatch):
    import src.miner as miner_module

    miner, _ = link_miner(tmp_path, camp("c1"))
    seen = []
    real_ranked, real_pick = miner_module.ranked, miner_module.pick_target

    def spy_ranked(*args, **kw):
        seen.append(("ranked", kw.get("links"), kw.get("refused")))
        return real_ranked(*args, **kw)

    async def spy_pick(*args, **kw):
        assert kw["ranking"].order  # the ranking made above, with its links and refusals
        return await real_pick(*args, **kw)

    monkeypatch.setattr(miner_module, "ranked", spy_ranked)
    monkeypatch.setattr(miner_module, "pick_target", spy_pick)
    miner.refused.add("zz")
    miner.queue()
    await miner._select_and_watch()
    await miner._stop_watch()
    assert seen and all(links == {} and set(refused) == {"zz"} for _, links, refused in seen)
    seen.clear()
    miner.settings.mine_unlinked = True
    miner.queue()
    assert seen == [("ranked", None, seen[0][2])]


async def test_bare_400_marks_org_unlinked(tmp_path):
    miner, api = link_miner(
        tmp_path,
        sponsor("c1", rewards=two_rewards("c1", (1,))),
        sponsor(
            "c2",
            org="org2",
            rewards=[
                Reward("c2-claimed", "Old", "", 60, 1.0, claimed=True),
                *two_rewards("c2", (1,)),
            ],
        ),
    )
    api.claim_result = BARE_400
    await miner._claim()
    assert miner.settings.link_state == {"org1": "unlinked"}  # org2 has a claimed reward
    skipped = miner.ranking().skipped
    assert skipped == {"c1": "needs an account link", "c2": "needs an account link"}
    miner.campaigns[0].connect_url = ""  # the state alone also skips the sponsor
    assert miner.ranking().skipped["c1"] == "link your Acme account first"


async def test_unlinked_without_pending_claim_becomes_unknown(tmp_path):
    miner, api = link_miner(
        tmp_path,
        sponsor("c1", rewards=two_rewards("c1", (1,))),
        sponsor("c2", org="org2", rewards=two_rewards("c2", (1,))),
        sponsor("c3", org="org3", rewards=two_rewards("c3", (1,))),
        org1="unlinked",
        org2="unlinked",
        org3="owner_unlinked",
    )
    api.progress_minutes = {"c1-r1": 1.0, "c2-r1": 1.0, "c3-r1": 1.0}
    api.source[0].status = api.source[2].status = "expired"  # c1 and c3 expired
    await miner._refresh()
    assert miner.settings.link_state == {"org2": "unlinked", "org3": "owner_unlinked"}


@pytest.mark.parametrize(
    ("result", "state", "mined"),
    [
        (None, "linked", True),
        (BARE_400, "unlinked", False),
        (ClaimResult(False, status=500), None, True),
    ],
)
async def test_unknown_sponsor_mined_until_first_claim(tmp_path, result, state, mined):
    miner, api = link_miner(tmp_path, sponsor("c1", rewards=two_rewards("c1", (1,))))
    miner.campaigns[0].rewards[0].progress = 0.0  # nothing done yet
    assert queued(miner) == ["c1"] and miner.settings.link_state == {}
    miner.campaigns[0].rewards[0].progress = 1.0
    api.claim_result = result
    await miner._claim()
    assert miner.settings.link_state.get("org1") == state
    assert (queued(miner) == ["c1"]) is mined


@pytest.mark.parametrize("stored", ["unlinked", "owner_unlinked"])
async def test_hand_claim_clears_unlinked(tmp_path, stored):
    miner, api = link_miner(tmp_path, sponsor("c1", rewards=two_rewards("c1", (1, 2))), org1=stored)
    api.progress_minutes = {"c1-r1": 1.0, "c1-r2": 1.0}
    await miner._refresh()  # the first refresh after start never counts as a transition
    assert miner.settings.link_state == {"org1": stored}
    api.claimed.add("c1-r1")  # claimed on kick.com, r2 still waits
    await miner._refresh()
    assert miner.settings.link_state == {"org1": "linked"}


async def test_hand_claim_seen_by_a_progress_poll(tmp_path):
    miner, api = link_miner(
        tmp_path, sponsor("c1", rewards=two_rewards("c1", (1, 2))), org1="owner_unlinked"
    )
    await miner._refresh()
    api.claimed.add("c1-r1")
    await miner.api.progress(miner.campaigns)
    miner._note_claimed()
    assert miner.settings.link_state == {"org1": "linked"}


async def test_not_linked_stops_running_watch(tmp_path):
    api = FakeAPI([sponsor("c1")])
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.target is not None)
        miner.set_link_state("org1", "owner_unlinked")
        await until(lambda: miner.target is None)
        assert miner.settings.link_state == {"org1": "owner_unlinked"}
        miner.set_link_state("org1", None)  # unknown again: mined again
        await until(lambda: miner.target is not None)


async def test_not_linked_stops_watch_during_kick_backoff(tmp_path):
    api = FakeAPI([sponsor("c1")])
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.target is not None)
        api.campaigns_error = True
        await until(lambda: miner.state == "idle" and miner.target is not None)
        miner.set_link_state("org1", "owner_unlinked")
        await until(lambda: miner.target is None)


async def test_link_save_failure_rolls_back(tmp_path, monkeypatch):
    miner, api = link_miner(tmp_path, sponsor("c1", rewards=two_rewards("c1", (1,))))
    api.claim_result = BARE_400
    real_save = miner.settings.save

    def failing(path):
        raise OSError("disk full")

    monkeypatch.setattr(miner.settings, "save", failing)
    await miner._claim()  # logs by type, does not raise
    assert miner.settings.link_state == {}
    with pytest.raises(OSError):
        miner.set_link_state("org1", "owner_unlinked")
    assert miner.settings.link_state == {}
    monkeypatch.setattr(miner.settings, "save", real_save)
    miner.clock[0] += 301
    await miner._claim()  # the next claim answer derives it again
    assert miner.settings.link_state == {"org1": "unlinked"}


async def test_link_state_from_progress(tmp_path):
    miner, api = link_miner(
        tmp_path,
        sponsor("c1", status="expired", rewards=two_rewards("c1", (1,))),
        sponsor("c2", org="org2", rewards=two_rewards("c2", (1,))),
        sponsor("c3", org="org3", rewards=two_rewards("c3", (1,))),
        org3="unlinked",
    )
    api.claimed.add("c1-r1")  # org1 claimed before, the campaign has expired
    api.progress_minutes = {"c3-r1": 1.0}
    await miner._refresh()  # before the first claim pass
    assert miner.settings.link_state == {"org3": "unlinked", "org1": "linked"}


@pytest.mark.parametrize(
    "result", [BARE_400, ClaimResult(False, "https://l"), ClaimResult(False, status=409)]
)
async def test_expired_400_keeps_state(tmp_path, result):
    miner, calls, _ = expired_miner(tmp_path, result)
    miner.campaigns[0].organization_id = "org1"
    await miner._claim()
    assert calls and miner.settings.link_state == {} and miner.refused == set()


async def test_new_campaign_of_claimed_org_is_mined(tmp_path):
    miner, _ = link_miner(tmp_path, sponsor("c2"), org1="linked")
    assert queued(miner) == ["c2"]


async def test_unlinked_only_still_fills_daily(tmp_path):
    miner, api = daily_miner(tmp_path)
    api.source = [sponsor("c1")]
    miner.settings.link_state["org1"] = "owner_unlinked"
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
        assert miner.target is None


async def test_not_mining_line_once_per_start(tmp_path, caplog):
    miner, _ = link_miner(tmp_path, sponsor("c1"), org1="owner_unlinked")
    with caplog.at_level("INFO", logger="src.miner"):
        await miner._select_and_watch()
        await miner._select_and_watch()
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Not mining")]
    assert lines == ["Not mining c1: link your Acme account first"]


def test_mining_route_rollback_covers_new_fields(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))

    def broken(path):
        raise OSError("disk full")

    miner.settings.save = broken
    with pytest.raises(OSError):
        miner.set_mining([{"id": 7, "name": "G"}], "skip", "ending_soonest", True)
    s = miner.settings
    assert (s.game_order, s.unlisted, s.mining_order, s.mine_unlinked) == (
        [],
        "mine",
        "priority",
        False,
    )


async def test_set_mining_stores_new_fields_and_reselects(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner._reselect = False
    miner.set_mining([], "mine", "ending_soonest", True)
    saved = Settings.load(tmp_path / "settings.json")
    assert (saved.mining_order, saved.mine_unlinked) == ("ending_soonest", True)
    assert miner._reselect is True


def test_also_counts_uses_same_order(tmp_path, monkeypatch):
    import src.miner as miner_module

    miner = build(tmp_path, FakeAPI([]))
    miner.campaigns = [camp("c1"), camp("c2")]
    miner.settings.mining_order = "ending_soonest"
    seen = []
    real = miner_module.ranked
    monkeypatch.setattr(
        miner_module, "ranked", lambda *a, **kw: seen.append(kw["order"]) or real(*a, **kw)
    )
    c1 = miner.campaigns[0]
    miner._also_counts(Target(c1, c1.rewards[0], ChannelInfo("a", 1, 2, True, [7])))
    miner.queue()
    assert seen == ["ending_soonest", "ending_soonest"]


async def test_bare_400_keeps_the_owners_linked_choice(tmp_path):
    miner, api = link_miner(
        tmp_path,
        sponsor("x", rewards=two_rewards("x", (1,))),
        sponsor("y", rewards=two_rewards("y", ())),
        org1="linked",
    )
    api.claim_result = BARE_400
    await miner._claim()
    assert miner.settings.link_state == {"org1": "linked"}
    assert miner.ranking().skipped == {"x": "needs an account link"}
    assert queued(miner) == ["y"]


async def test_new_link_refusal_reselects_at_once(tmp_path):
    miner, api = link_miner(tmp_path, camp("c1", rewards=two_rewards("c1", (1,))))
    api.claim_result = ClaimResult(False, "https://x", status=409)
    assert not miner._reselect
    await miner._claim()
    assert miner.campaigns[0].connect_url == "https://x" and miner._reselect


def points_miner(tmp_path, **values):
    """A miner idle-watching "x" with a frozen clock; `values` are the balances Kick answers."""
    api = FakeAPI([camp("c1")], {"a": offline("a"), "x": live("x")})
    api.followed_slugs = set()
    api.points_values = values
    miner = build(tmp_path, api)
    frozen_clock(miner)
    miner.idle_channel = live("x")
    return miner, api


async def test_points_one_request_per_refresh(tmp_path):
    miner, api = points_miner(tmp_path, x=100)
    await miner._refresh()
    assert api.points_calls == ["x"]
    assert miner.points["x"]["balance"] == 100
    miner.idle_channel = None  # nothing watched: no request
    await miner._refresh()
    assert api.points_calls == ["x"]


async def test_points_logged_every_30_min(tmp_path, caplog):
    miner, api = points_miner(tmp_path, x=100)
    with caplog.at_level("INFO", logger="src.miner"):
        await miner._refresh()
        miner.clock[0], api.points_values["x"] = 60, 110
        await miner._refresh()
        miner.clock[0], api.points_values["x"] = 1801, 150
        await miner._refresh()
    lines = [r.getMessage() for r in caplog.records if "Channel points" in r.getMessage()]
    assert lines == [
        "Channel points on x: 100 (+0 this watch)",
        "Channel points on x: 150 (+50 this watch)",
    ]


@pytest.mark.parametrize("reply", [AuthError(401), KickError(500), KickError(0), None])
async def test_points_401_is_optional(tmp_path, caplog, reply):
    miner, api = points_miner(tmp_path)
    if reply is None:
        api.points_values["x"] = None  # an unknown reply shape
    else:
        api.points_errors["x"] = reply
    with caplog.at_level("INFO", logger="src.miner"):
        for _ in range(3):
            await miner._refresh()
        miner.clock[0] = 10
        await miner._refresh()  # reads are stopped
        assert api.points_calls == ["x", "x", "x"]
        miner.clock[0] = 3601
        await miner._refresh()
    assert api.points_calls == ["x", "x", "x", "x"]
    assert miner.sessions.present and miner.login.calls == 0 and miner.failed == {}
    stops = [
        r.getMessage() for r in caplog.records if "Channel points reads stopped" in r.getMessage()
    ]
    assert stops == ["Channel points reads stopped for 60 minutes after 3 failed reads"]
    assert miner.points == {}


@pytest.mark.parametrize("status", [403, 429])
async def test_points_refused_cools_down(tmp_path, status):
    miner, api = points_miner(tmp_path)
    api.points_errors["x"] = KickError(status)
    await miner._refresh()
    assert "points:x" in miner.failed and miner.cooldowns() == []
    miner.clock[0] = 300
    await miner._refresh()
    assert api.points_calls == ["x"]  # cooled
    miner.clock[0] = 601
    await miner._refresh()
    assert api.points_calls == ["x", "x"]


async def test_points_states(tmp_path):
    miner, api = points_miner(tmp_path, x=100, y=100)

    async def read(slug, value, at):
        miner.idle_channel, miner.clock[0], api.points_values[slug] = live(slug), at, value
        await miner._refresh()
        return miner.points[slug]["state"]

    assert await read("x", 100, 0) == "unknown"
    assert await read("x", 110, 300) == "earning"
    assert await read("y", 100, 400) == "unknown"
    assert await read("y", 100, 1000) == "unknown"  # only 600 s flat
    assert await read("y", 100, 1301) == "flat"  # 901 s flat
    assert await read("y", 120, 1500) == "earning"
    # back on x: a new watch starts from the new balance, the earning mark stays
    assert await read("x", 500, 1600) == "earning"
    assert miner.points["x"]["start"] == 500 and miner.points["x"]["since"] == 1600


async def test_points_signal_orders_unranked_only(tmp_path):
    miner, api = points_miner(tmp_path)
    miner.followed = {"a", "b", "c", "d"}
    miner.settings.idle_channels = ["y", "z"]
    miner.points = {
        "a": {"balance": 1, "start": 1, "since": 0, "state": "flat"},
        "b": {"balance": 9, "start": 1, "since": 0, "state": "earning"},
        "z": {"balance": 9, "start": 1, "since": 0, "state": "earning"},
        "y": {"balance": 1, "start": 1, "since": 0, "state": "flat"},
    }
    ranked, unranked, _ = miner._idle_order(None)
    assert ranked == ["y", "z"]  # the owner's order stays
    assert unranked == ["b", "c", "d", "a"]  # earning, unknown, flat; flat is never left out


async def fallback_on(miner, slug="fb"):
    """A running daily fallback on `slug` without the miner loop: the stall clock only needs it."""
    miner._idle_daily = True
    miner.idle_channel = live(slug)
    miner._watch_task = asyncio.create_task(asyncio.sleep(3600))


@pytest.mark.parametrize("every", [9, 5])
async def test_case_stall_clock_survives_failed_reads(tmp_path, every):
    miner, api = daily_miner(tmp_path)
    frozen_clock(miner)
    await fallback_on(miner)
    for i in range(1, 13):  # a read every 300 s, one in `every` fails
        miner.clock[0] = 300.0 * i
        api.challenge_error = KickError(500) if i % every == 0 else None
        await miner._open_cases()
    assert "case:fb" in miner.failed
    await miner._stop_watch()


async def test_case_stall_clock_restarts_after_a_watch_gap(tmp_path):
    miner, api = daily_miner(tmp_path)
    frozen_clock(miner)
    await fallback_on(miner)
    for at in (300, 1500):
        miner.clock[0] = at
        await miner._open_cases()
    await miner._stop_watch()
    await fallback_on(miner)  # the same channel again, straight away
    miner.clock[0] = 3000
    await miner._open_cases()
    assert "case:fb" not in miner.failed
    await miner._stop_watch()


async def test_a_case_that_rises_faster_than_the_clock_is_not_a_watch_case(tmp_path):
    for rise, counted in ((30, False), (5, True)):
        miner, api = daily_miner(tmp_path)
        frozen_clock(miner)
        await fallback_on(miner)
        api.challenge_items = [case(progress=10)]
        await miner._open_cases()
        miner.clock[0] = 300  # 5 minutes later
        api.challenge_items = [case(progress=10 + rise)]
        await miner._open_cases()
        assert [r["counted"] for r in miner.case_rows()] == [counted], rise
        await miner._stop_watch()


async def test_a_case_that_kick_updates_in_batches_still_counts(tmp_path):
    # Reads every 5 min, Kick adds 30 at once after 30 min: the rise is measured against the
    # case's own last change, not against the last read.
    miner, api = daily_miner(tmp_path)
    frozen_clock(miner)
    await fallback_on(miner)
    for at in range(0, 1800, 300):
        miner.clock[0] = at
        api.challenge_items = [case(progress=10)]
        await miner._open_cases()
    miner.clock[0] = 1800
    api.challenge_items = [case(progress=40)]
    await miner._open_cases()
    assert [r["counted"] for r in miner.case_rows()] == [True]
    await miner._stop_watch()


async def test_case_cadence_is_logged_info_twice_a_day_then_debug(tmp_path, caplog):
    miner, api = daily_miner(tmp_path)
    frozen_clock(miner)
    day = [NOW]
    miner.now = lambda: day[0]
    readings = [(0, 10), (600, 20), (1500, 30), (1800, 40), (2000, 50), (2100, 50)]
    with caplog.at_level("DEBUG", logger="src.miner"):
        for at, progress in readings[:4]:
            miner.clock[0] = at
            api.challenge_items = [daily(progress=progress)]
            await miner._open_cases()
        day[0] = NOW + timedelta(days=1)  # a new UTC day logs its first two changes at INFO again
        for at, progress in readings[4:]:
            miner.clock[0] = at
            api.challenge_items = [daily(progress=progress)]
            await miner._open_cases()
    lines = [
        (r.levelname, r.getMessage())
        for r in caplog.records
        if "progress" in r.getMessage() and " -> " in r.getMessage()
    ]
    assert lines == [
        ("INFO", "Watch 60 minutes progress 10 -> 20 after 600 s"),
        ("INFO", "Watch 60 minutes progress 20 -> 30 after 900 s"),
        ("DEBUG", "Watch 60 minutes progress 30 -> 40 after 300 s"),
        ("INFO", "Watch 60 minutes progress 40 -> 50 after 200 s"),
    ]


async def test_case_rows_count_a_daily_case_that_reached_its_threshold(tmp_path):
    miner, api = daily_miner(tmp_path)
    api.challenge_items = [daily(progress=60)]
    await miner._open_cases()
    assert [r["counted"] for r in miner.case_rows()] == [True]


async def test_points_baseline_follows_a_redemption(tmp_path):
    miner, api = points_miner(tmp_path, x=1000)
    for step, value in enumerate([1000, 1000, 500, 510, 520, 530]):
        miner.clock[0], api.points_values["x"] = step * 300, value
        await miner._refresh()
    assert miner.points["x"]["state"] == "earning" and miner.points["x"]["start"] == 500


async def test_a_points_drop_alone_is_not_earning(tmp_path):
    miner, api = points_miner(tmp_path, x=1000)
    await miner._refresh()
    miner.clock[0], api.points_values["x"] = 300, 500
    await miner._refresh()
    assert miner.points["x"]["state"] == "unknown"


async def test_idle_deep_watch_offline_finds_a_live_channel_in_the_same_pass(tmp_path):
    ranked = [f"r{i:02}" for i in range(25)]
    miner, api = ranked_miner(tmp_path, ranked, liv=["r12", "r20"])
    await prime(miner)
    await miner._start_watch(live("r12"), "websocket")
    api.channels["r12"] = offline("r12")
    miner._idle_cursor = {"r": 12, "u": 0}  # the window sits on r17..r20
    asked(api, miner)
    assert (await miner._idle_pick()).slug == "r20"
    assert len(asked(api, miner)) <= 10
    await miner._stop_watch()


async def test_idle_deepest_watch_offline_is_replaced_within_the_rotation(tmp_path):
    ranked = [f"r{i:02}" for i in range(40)]
    miner, api = ranked_miner(tmp_path, ranked, liv=["r30", "r35"])
    await prime(miner)
    await miner._start_watch(live("r30"), "websocket")
    api.channels["r30"] = offline("r30")
    asked(api, miner)
    found = None
    for _ in range(12):
        found = await miner._idle_pick()
        assert len(asked(api, miner)) <= 10
        if found:
            break
    assert found is not None and found.slug == "r35"
    await miner._stop_watch()


async def test_idle_live_watch_still_moves_up_to_a_live_channel_above(tmp_path):
    ranked = [f"r{i:02}" for i in range(25)]
    miner, api = ranked_miner(tmp_path, ranked, liv=["r03", "r12"])
    await prime(miner)
    await miner._start_watch(live("r12"), "websocket")
    asked(api, miner)
    assert (await miner._idle_pick()).slug == "r03"
    assert len(asked(api, miner)) <= 10
    await miner._stop_watch()


# --- holds, kept watches, boundaries


def stalled(miner):
    """Let the running watch look like a full stall window without progress."""
    miner._detector.since = miner.monotonic() - miner._detector.window - 1


async def test_two_uncredited_channels_hold_the_campaign(tmp_path):
    api = FakeAPI([camp("c1", channels=("a", "b", "c")), camp("c2", 48, channels=("z",))])
    api.channels = {s: ChannelInfo(s, i, i + 10, True, [7]) for i, s in enumerate("abcz", 1)}
    miner = build(tmp_path, api)
    miner.refresh_every = 600
    async with running(miner):
        for slug in ("a", "b"):
            await until(lambda s=slug: miner.target and miner.target.channel.slug == s)
            await until(lambda: miner.path == "websocket")
            stalled(miner)
            await until(lambda: miner.path == "browser")
            stalled(miner)
        await until(lambda: miner.target and miner.target.campaign.id == "c2")  # not channel "c"
    assert miner._held() == {"c1": NOW + timedelta(hours=6)}
    assert miner.ranking().skipped["c1"] == "no progress credited; retrying later"


def test_a_hold_ends_on_progress_or_reload_and_is_never_extended(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    c1 = camp("c1")
    miner.campaigns = [c1]
    miner._note_uncredited(c1, c1.rewards[0])
    assert miner._held() == {}  # one channel says little
    miner._note_uncredited(c1, c1.rewards[0])
    held = miner._held()
    assert held == {"c1": NOW + timedelta(hours=6)}
    miner.now = lambda: NOW + timedelta(hours=1)
    miner._drop_credited()  # a refresh with the same minutes
    miner._prune_state()
    assert miner._held() == held
    c1.rewards[0].progress = 0.5
    miner._drop_credited()
    assert miner._held() == {}
    miner._note_uncredited(c1, c1.rewards[0])
    miner._note_uncredited(c1, c1.rewards[0])
    assert miner._held()
    miner.reload()
    assert miner._held() == {}


def test_a_hold_ends_before_the_reward_gets_out_of_reach(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    soon, late = camp("c1", ends_in_h=4), camp("c2", ends_in_h=1)
    for c in (soon, soon, late, late):
        miner._note_uncredited(c, c.rewards[0])
    # 60 minutes to earn plus 30 spare; c2 has no time left to wait at all
    assert miner._held() == {"c1": NOW + timedelta(hours=2, minutes=30)}


async def test_the_next_tier_keeps_the_running_watch(tmp_path):
    tiers = [Reward("r1", "Tier1", "", 60), Reward("r2", "Tier2", "", 120)]
    api = FakeAPI([camp("c1", rewards=tiers)])
    miner = build(tmp_path, api)
    miner.refresh_every = 600
    async with running(miner):
        await until(lambda: miner.path == "websocket" and miner.target.reward.id == "r1")
        since = miner._detector.since
        api.progress_minutes = {"r1": 1.0, "r2": 0.5}
        await until(lambda: miner.target is not None and miner.target.reward.id == "r2")
        assert len(miner.viewers) == 1 and not miner.viewers[0].cancelled
        assert miner.path == "websocket" and miner._detector.since > since
        await until(lambda: miner.state == "watching")


async def test_a_finished_campaign_is_left_without_a_channel_request(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    campaign = camp("c1")
    miner.campaigns = [campaign]
    miner.target = Target(campaign, campaign.rewards[0], ChannelInfo("a", 1, 2, True, [7]))
    assert await miner._invalid_reason() is None and miner.api.channel_calls == ["a"]
    campaign.ends_at = NOW
    assert await miner._invalid_reason() == "campaign"
    campaign.ends_at, campaign.rewards[0].claimed = None, True
    assert await miner._invalid_reason() == "campaign"
    assert miner.api.channel_calls == ["a"]


async def test_no_poll_runs_at_the_refresh_deadline(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.poll_every, miner.refresh_every = 60, 120
    async with running(miner):
        await until(lambda: miner._polling)
        before = api.progress_calls
        miner.clock[0] += 121  # poll and refresh are both due
        miner.wake()
        await until(lambda: api.raw_calls == 2 and miner._polling)
        assert api.progress_calls == before + 1  # the one of the refresh


async def test_a_change_during_the_pick_starts_no_watch(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    await miner._refresh()
    api.gate = asyncio.Event()
    picking = asyncio.create_task(miner._select_and_watch())
    await until(lambda: api.waiting)
    miner.set_enabled("c1", False)
    api.gate.set()
    await asyncio.wait_for(picking, 2)
    assert miner.viewers == [] and miner.target is None


async def test_a_campaign_watch_that_dies_wakes_the_poll(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.poll_every = miner.refresh_every = 600
    async with running(miner):
        await until(lambda: miner.path == "websocket" and miner._polling)
        miner._watch_task.cancel()
        await until(lambda: miner.path == "browser")  # minutes before the poll was due


def test_next_boundary_is_the_first_moment_a_pick_can_change(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    frozen_clock(miner)
    assert miner._next_boundary() == float("inf")
    later, sooner = camp("c1"), camp("c2")
    later.starts_at, sooner.starts_at = NOW + timedelta(hours=2), NOW + timedelta(seconds=90)
    miner.campaigns = [later, sooner]
    assert miner._next_boundary() == 91
    miner.settings.disabled_campaigns = ["c2"]
    assert miner._next_boundary() == 7201
    later.starts_at = NOW + timedelta(seconds=1)
    assert miner._next_boundary() == 5  # the floor: never a busy loop


# --- claims


async def test_claim_backoff_grows_to_an_hour_and_reload_clears_it(tmp_path):
    miner, api = link_miner(tmp_path, camp("c1", rewards=two_rewards("c1", (0, 1))))
    frozen_clock(miner)
    posts = []

    async def claim(campaign, reward):
        posts.append(reward.id)
        return ClaimResult(False, "https://x", "no", 400)

    api.claim = claim
    first, second = (r.id for r in miner.campaigns[0].rewards)
    await miner._claim()
    assert posts == [first]  # its sibling waits on the same link
    key, waits = ("c1", first), []
    miner._claim_next[("c1", second)] = float("inf")
    for _ in range(5):
        waits.append(miner._claim_next[key] - miner.monotonic())
        miner.clock[0] += waits[-1]
        await miner._claim()
    assert waits == [300, 900, 1800, 3600, 3600]
    miner.reload()
    posts.clear()
    await miner._claim()
    assert posts == [first]


# --- daily fallback


async def test_daily_pick_goes_past_empty_categories_in_one_pass(tmp_path):
    miner, api = daily_miner(tmp_path, found=())
    api.source = [camp("c1"), *(camp(f"d{n}", 30 + n, category=n) for n in (8, 9, 10))]
    api.category_live = {9: [LiveChannel("cat9", 5, "", True)]}
    api.channels["cat9"] = live("cat9")
    await prime(miner)
    assert (await miner._idle_pick()).slug == "cat9"
    assert api.category_calls == [7, 8, 9]


# --- refresh and lookups


async def test_refresh_reads_campaigns_and_progress_side_by_side(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 0.5}
    miner = build(tmp_path, api)
    api.gate = asyncio.Event()  # holds campaigns()
    refresh = asyncio.create_task(miner._refresh())
    await until(lambda: api.waiting and api.raw_calls == 1)
    api.gate.set()
    await asyncio.wait_for(refresh, 2)
    assert miner.campaigns[0].rewards[0].progress == 0.5


async def test_refresh_raises_a_401_before_any_other_error(tmp_path):
    api = FakeAPI([camp("c1")])
    api.campaigns_error = api.auth_error = True
    with pytest.raises(AuthError):
        await build(tmp_path, api)._refresh()


async def test_picks_share_lookups_until_they_are_old(tmp_path):
    api = FakeAPI([camp("c1")], {"a": offline("a"), "live": live("live")})
    miner = build(tmp_path, api)
    frozen_clock(miner)
    api.channels["A"] = api.channels["a"]
    miner.settings.idle_channels = ["A", "live"]  # "a" is the campaign's channel too
    await miner._refresh()
    infos, listings = miner._lookups()
    infos["a"] = offline("a")  # what the campaign pick stores
    assert (await miner._idle_pick()).slug == "live" and api.channel_calls == ["live"]
    assert (await miner._idle_pick()).slug == "live" and api.channel_calls == ["live"]
    miner.clock[0] += 31
    await miner._idle_pick()
    assert api.channel_calls == ["live", "A", "live"]


async def test_a_missing_channel_is_not_asked_again_for_half_an_hour(tmp_path):
    miner, api = idle_miner(tmp_path, idle=["gone", "live"])
    api.channel_errors["gone"] = KickError(404)
    await prime(miner)
    for _ in range(3):
        assert (await miner._idle_pick()).slug == "live"
        miner._forget_lookups()
    assert api.channel_calls.count("gone") == 1
    miner.clock[0] += 1801
    await miner._idle_pick()
    assert api.channel_calls.count("gone") == 2


async def test_thumbnail_comes_from_the_category_list_when_it_is_there(tmp_path):
    api = FakeAPI([camp("c1", channels=())])
    api.followed_slugs = set()
    api.category_live = {7: [LiveChannel("a", 5, "", True, "https://t/a.webp")]}
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        assert miner.thumbnail == "https://t/a.webp" and api.thumb_calls == []


async def test_a_partial_list_forgets_no_hold_or_wait(tmp_path):
    api = FakeAPI([camp("c1"), camp("c2")])
    miner = build(tmp_path, api)
    frozen_clock(miner)
    await miner._refresh()
    miner._uncredited = {"c2": (0, NOW, NOW + timedelta(hours=6))}
    api.source = [camp("c1")]
    await miner._refresh()
    assert "c2" in miner._uncredited
    miner.clock[0] = 86_400
    await miner._refresh()
    assert miner._uncredited == {}


async def test_reappearing_refused_campaign_retests_claim_immediately(tmp_path):
    c1 = camp("c1", rewards=two_rewards("c1", (1,)))
    miner, api = link_miner(tmp_path, c1)
    frozen_clock(miner)
    calls = []

    async def refuse(campaign, reward):
        calls.append(reward.id)
        return ClaimResult(False, message="nope", status=422)

    api.claim = refuse
    await miner._claim()
    assert "c1" in miner.refused and calls == ["c1-r1"]
    miner.set_ignored(["Name1"])
    await miner._refresh()  # Name1 ignored -> c1 no longer claimable -> wait cleared
    assert "c1" not in miner.refused and ("c1", "c1-r1") not in miner._claim_next
    miner.set_ignored([])
    await miner._refresh()
    await miner._claim()  # re-tested right away instead of waiting 300-3600 s
    assert "c1" in miner.refused and calls == ["c1-r1", "c1-r1"]


async def test_kick_backoff_honors_capped_retry_after(tmp_path, monkeypatch):
    miner = build(tmp_path, FakeAPI([]))
    miner.refresh_every = 300
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        miner.settings.mining_enabled = False

    monkeypatch.setattr(miner, "_sleep", fake_sleep)
    await miner._kick_backoff(KickError(429, retry_after=1200), miner.sessions.token())
    assert slept == [pytest.approx(1200, abs=1)]
    slept.clear()
    miner.settings.mining_enabled = True
    await miner._kick_backoff(KickError(429, retry_after=99999), miner.sessions.token())
    assert slept == [pytest.approx(3600, abs=1)]


async def test_refresh_prunes_only_after_campaigns_were_listed(tmp_path):
    api = FakeAPI([])
    miner = build(tmp_path, api)
    frozen_clock(miner)
    miner.clock[0] = 10_000
    miner.failed = {"old": 0.0, "new": 9_999.0}
    miner._claim_next = {("gone", "r"): 99_999.0}
    await miner._refresh()
    assert len(miner.failed) == 2 and miner._claim_next  # an empty answer may be a glitch
    api.source = [camp("c1")]
    await miner._refresh()
    assert miner.failed == {"new": 9_999.0} and miner._claim_next == {}


# --- session


async def test_stop_and_pause_end_a_running_login(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]), session=False)
    async with running(miner):
        await until(lambda: miner.state == "needs_login")
        assert miner.login.cancels == 0
        miner.stop()
        await until(lambda: miner.state == "stopped")
        assert miner.login.cancels == 1


def test_a_fresh_session_file_counts_as_a_session_check(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    miner.sessions.load()
    frozen_clock(miner)
    for hours, seeded in ((5, True), (25, False), (-5, False)):
        miner._session_checked = None
        at = (NOW - timedelta(hours=hours)).timestamp()
        os.utime(miner.sessions.path, (at, at))
        miner._seed_session_check()
        assert (miner._session_checked == -hours * 3600) is seeded, hours


async def test_the_401_streak_counts_once_per_refresh_and_outlasts_a_slow_one(tmp_path):
    miner, _ = renewal_miner(tmp_path, [])
    miner.refresh_every = 60
    frozen_clock(miner)

    async def no_wait(until, token):
        pass

    miner._wait_for_kick = no_wait
    miner._renewed_at = miner.monotonic()
    await miner._handle_auth()
    await miner._handle_auth()  # a stop and start a moment later
    assert miner._auth_streak == 1
    miner.clock[0] += 61  # longer ago than refresh_every: still the same streak, no renewal
    await miner._handle_auth()
    assert miner._auth_streak == 2


async def test_a_refused_check_of_a_renewed_session_is_no_strike(tmp_path):
    miner, sent = renewal_miner(tmp_path, ["ok"])

    async def refused(campaigns):
        raise KickError(403)

    miner.api.progress = refused
    await miner._handle_auth()
    assert miner._renewal_failures == 0 and sent == []
    assert miner.sessions.cookies == COOKIES and miner._renew_failed_at is not None
    assert "403" in miner.reason


async def test_new_cookies_reach_the_disk_only_after_kick_took_them(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    stored = miner.sessions.path.read_bytes()
    on_disk = []

    async def progress(campaigns):
        on_disk.append(miner.sessions.path.read_bytes())

    api.progress = progress
    await miner.accept_cookies(session("other"))
    assert on_disk == [stored] and b"other" in miner.sessions.path.read_bytes()


async def test_an_unchanged_session_check_writes_no_cookies(tmp_path):
    async def renew(*, seed=None):
        return [dict(c) for c in COOKIES]

    miner = build(tmp_path, FakeAPI([]), renew=renew)
    miner.sessions.load()
    miner.sessions.save = lambda cookies: pytest.fail("saved")
    os.utime(miner.sessions.path, (1, 1))
    await miner._check_session()
    assert miner.sessions.path.stat().st_mtime > 1  # the check counts after a restart


@pytest.mark.parametrize("how", ["logout", "account"])
async def test_logout_and_another_account_forget_the_old_one(tmp_path, how):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    await miner._refresh()
    miner.refused, miner.failed, miner.points = {"c1"}, {"a": 1.0}, {"a": 5}
    miner._claim_final = {("c1", "c1-r")}
    miner._uncredited = {"c1": (0, NOW, NOW + timedelta(hours=1))}
    if how == "logout":
        await miner.logout()
    else:
        await miner.accept_cookies(session("other"))
        assert miner._reselect
    assert miner.campaigns == [] and miner.followed == set() and not miner.refused
    assert not (miner.failed or miner.points or miner._claim_final or miner._uncredited)


# --- saving


def test_unreadable_claim_history_is_never_replaced(tmp_path, monkeypatch):
    miner = build(tmp_path, FakeAPI([]))
    miner.history_path = path = tmp_path / "claims.json"
    path.write_text("[]")

    def denied(*args, **kw):
        raise PermissionError

    monkeypatch.setattr(Path, "read_text", denied)
    assert miner._load_claims() == []
    monkeypatch.undo()
    miner._record_claim(camp("c1"), Reward("r", "Skin", "", 60))
    assert path.read_text() == "[]" and len(miner.claims) == 1


def test_claim_history_with_a_bom_loads(tmp_path):
    miner = build(tmp_path, FakeAPI([]))
    miner.history_path = tmp_path / "claims.json"
    row = {"at": "t", "campaign": "A", "reward": "B"}
    miner.history_path.write_text(json.dumps([row]), encoding="utf-8-sig")
    assert miner._load_claims() == [row]


def test_update_campaign_is_one_save_and_rolls_back_as_one(tmp_path, monkeypatch):
    miner = build(tmp_path, FakeAPI([]))
    miner.campaigns = [camp("c1")]
    rev = miner.settings_rev
    miner.update_campaign("c1", enabled=False, preferred=True, channel="somebody")
    s = miner.settings
    assert miner.settings_rev == rev + 1 and miner._reselect
    assert (s.disabled_campaigns, s.preferred_campaigns) == (["c1"], ["c1"])
    assert s.channel_overrides == {"c1": "somebody"}
    miner.update_campaign("c1", channel="")
    assert s.channel_overrides == {} and s.disabled_campaigns == ["c1"]
    with pytest.raises(KeyError):
        miner.update_campaign("nope", enabled=True)

    def full(path):
        raise OSError("disk full")

    monkeypatch.setattr(s, "save", full)
    miner._reselect, rev = False, miner.settings_rev
    with pytest.raises(OSError):
        miner.update_campaign("c1", enabled=True, preferred=False, channel="x")
    assert (s.disabled_campaigns, s.preferred_campaigns) == (["c1"], ["c1"])
    assert s.channel_overrides == {} and miner.settings_rev == rev
    assert not miner._reselect  # nothing changed: no new pick


def test_the_oldest_channel_pin_goes_when_the_list_is_full(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config.MAX_LISTED", 2)
    miner = build(tmp_path, FakeAPI([]))
    miner.campaigns = [camp(c) for c in ("c1", "c2", "c3")]
    for c in ("c1", "c2", "c3"):
        miner.set_channel(c, "somebody")
    assert list(miner.settings.channel_overrides) == ["c2", "c3"]


async def test_link_states_of_one_refresh_are_saved_once(tmp_path):
    miner, _ = link_miner(
        tmp_path, *(sponsor(f"c{i}", org=f"org{i}", rewards=two_rewards(f"c{i}")) for i in range(3))
    )
    for campaign in miner.campaigns:
        campaign.rewards[0].claimed = True
    rev = miner.settings_rev
    miner.set_link_states({"x": "linked", "y": "unlinked"})
    assert miner.settings_rev == rev + 1
    miner.set_link_states({"x": "linked"})
    assert miner.settings_rev == rev + 1  # nothing new: no save
    miner._refresh_links()
    assert miner.settings_rev == rev + 2
    assert {miner.settings.link_state[f"org{i}"] for i in range(3)} == {"linked"}


async def test_followed_rev_moves_only_when_the_list_does(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    await miner._refresh()
    rev = miner.followed_rev
    await miner._refresh_followed()
    assert miner.followed_rev == rev
    miner.api.followed_slugs = {"a", "b"}
    await miner._refresh_followed()
    assert miner.followed_rev == rev + 1
    miner.set_blocked(["b"])
    assert miner.followed_rev == rev + 2


async def test_stopping_waits_for_a_discord_message_on_its_way(tmp_path, monkeypatch):
    monkeypatch.setattr("src.miner.DRAIN", 0.3)
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.settings.discord_url = "https://discord.com/api/webhooks/1/x"
    sent = []

    async def send():
        while True:
            message = await miner.discord.queue.get()
            await asyncio.sleep(0.05)
            sent.append(message)

    miner.discord.run = send
    async with running(miner):
        await until(lambda: miner.state == "watching")
        miner.discord.queue.put_nowait("claimed")
        await until(miner.discord.queue.empty)  # taken, not sent yet
    assert sent == ["claimed"]


async def test_a_minute_of_401_does_not_delete_a_good_session(tmp_path):
    api = FakeAPI([camp("c1")])
    renewals = []

    async def renew(*, seed=None):  # a page load leaves the token as it is
        renewals.append(seed)
        return [dict(c) for c in seed]

    miner = build(tmp_path, api, renew=renew)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.auth_error = True
        await until(lambda: miner.state in ("idle", "needs_login"))
        api.auth_error = False  # Kick is fine again before the next refresh
        await until(lambda: miner.state == "watching")
    assert miner.sessions.cookies == COOKIES and miner.sessions.path.exists()
    assert len(renewals) == 1


async def test_a_session_kick_keeps_refusing_still_ends(tmp_path):
    api = FakeAPI([camp("c1")])

    async def renew(*, seed=None):
        return [dict(c) for c in seed]

    miner = build(tmp_path, api, renew=renew)
    api.auth_error = True
    async with running(miner):
        await until(lambda: miner.state == "needs_login")
    assert not miner.sessions.path.exists()


@pytest.mark.parametrize("times", [1, 2])
async def test_a_paste_is_put_in_the_profile_also_after_a_restart(tmp_path, times):
    seeds = []

    async def renew(*, seed=None):
        seeds.append(seed)
        return seed

    first = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    first.sessions.save(COOKIES)
    first.stop()  # pasted while mining is stopped, then the container is updated
    for _ in range(times):
        await first.accept_cookies(cookie("new"))
    assert seeds == []

    second = build(tmp_path, FakeAPI([]), renew=renew, session=False)
    second.now = lambda: datetime.now(UTC)  # the file has a real time
    async with running(second):
        await until(lambda: second.last_refresh is not None)
        await asyncio.sleep(0.2)
    # the fallback browser runs on the profile and gets no cookies of its own
    assert seeds and seeds[0][0]["value"] == "new"


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("ranked", [True, False])
async def test_one_channel_kick_always_refuses_does_not_end_idle_watching(tmp_path, status, ranked):
    miner, api = idle_miner(tmp_path, idle=("bad", "live") if ranked else ())
    api.followed_slugs = {"bad", "live"}
    api.channel_errors["bad"] = KickError(status)
    async with running(miner):
        await until(lambda: api.campaign_calls >= 6)
        assert idle_slug(miner) == "live"


async def test_one_refused_channel_does_not_cost_the_daily_reward(tmp_path):
    miner, api = daily_miner(tmp_path, follows=("bad",), bad=live("bad"))
    api.channel_errors["bad"] = KickError(403)
    async with running(miner):
        await until(lambda: api.campaign_calls >= 6)
        assert idle_slug(miner) == "cat1"


async def test_a_campaign_that_reopens_gets_its_refused_claim_again(tmp_path):
    ended = camp("c1", ends_in_h=-1, status="expired", rewards=[Reward("r", "R", "", 60)])
    api = FakeAPI([ended])
    api.progress_minutes = {"r": 1.0}
    api.claim_result = ClaimResult(False, message="campaign ended", status=422)
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: ("c1", "r") in miner._claim_final)
        api.claim_result = None
        api.source = [camp("c1", ends_in_h=24, rewards=[Reward("r", "R", "", 60)])]  # extended
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 3)
    assert api.claims == [("c1", "r")]


async def test_the_owners_pick_ends_the_hold_of_a_campaign(tmp_path):
    c1 = camp("c1", channels=("a", "b", "good"))
    api = FakeAPI([c1], {s: ChannelInfo(s, 1, 2, True, [7]) for s in ("a", "b", "good")})
    miner = build(tmp_path, api)
    miner.campaigns = [c1]
    for _ in range(2):  # two channels ran a full stall
        miner._note_uncredited(c1, c1.rewards[0])
    assert miner._held()
    miner.set_channel("c1", "good")
    async with running(miner):
        await until(lambda: api.campaign_calls >= 4)
        assert miner.target and miner.target.channel.slug == "good"


async def test_a_daily_fallback_channel_that_is_gone_is_left(tmp_path):
    miner, api = daily_miner(tmp_path, found=("cat1", "cat2"))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
        api.channel_errors["cat1"] = KickError(404)  # deleted, renamed or banned
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 6)
        assert idle_slug(miner) == "cat2"


@pytest.mark.parametrize("bad", [1, 2, 3])
async def test_a_few_refused_channels_do_not_end_idle_watching(tmp_path, bad):
    names = [f"bad{n}" for n in range(bad)]
    miner, api = idle_miner(tmp_path, idle=(*names, "live"))
    frozen_clock(miner)
    api.channel_errors = {name: KickError(403) for name in names}
    for _ in range(bad):
        assert await miner._idle_pick() is None
        miner.clock[0] += 300
    assert (await miner._idle_pick()).slug == "live"


async def test_the_only_channel_is_asked_again_after_a_refusal(tmp_path):
    miner, api = idle_miner(tmp_path, idle=("live",))
    frozen_clock(miner)
    api.channel_errors["live"] = KickError(429)
    assert await miner._idle_pick() is None
    miner.clock[0] += 300
    del api.channel_errors["live"]
    assert (await miner._idle_pick()).slug == "live"


async def test_a_refused_running_channel_can_start_again(tmp_path):
    miner, api = idle_miner(tmp_path, idle=("live", "other"), other=live("other"))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        api.channel_errors["live"] = KickError(429)
        looked = api.channel_calls.count("live")
        await until(lambda: api.channel_calls.count("live") > looked)
        del api.channel_errors["live"]
        miner.sessions.save(cookie("renewed"))  # the watch restarts on the new token
        await until(lambda: len(miner.viewers) == 2)
        assert idle_slug(miner) == "live"


async def test_one_404_does_not_cost_the_only_channel_of_the_daily_reward(tmp_path):
    miner, api = daily_miner(tmp_path, found=("cat1",))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "cat1")
        api.channel_errors["cat1"] = KickError(404)  # Kick answers 404 for a moment
        looked = api.channel_calls.count("cat1")
        await until(lambda: api.channel_calls.count("cat1") > looked)
        del api.channel_errors["cat1"]
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 6)
        assert idle_slug(miner) == "cat1" and len(miner.viewers) == 1


async def test_a_channel_that_answers_again_is_no_longer_refused(tmp_path):
    miner, api = idle_miner(tmp_path, idle=("off", "live"), off=offline("off"))
    frozen_clock(miner)
    api.channel_errors = {"off": KickError(429), "live": KickError(429)}
    for _ in range(2):
        assert await miner._idle_pick() is None
        miner.clock[0] += 300
    api.channel_errors = {}
    assert await miner._idle_pick() is None  # "off" is asked first: offline, but no longer refused
    miner.clock[0] += 300
    miner._forget_lookups()
    assert (await miner._idle_pick()).slug == "live"


async def test_a_refused_channel_keeps_one_lookup_beside_a_long_list(tmp_path):
    others = [f"off{n}" for n in range(11)]
    miner, api = idle_miner(tmp_path, idle=("live", *others), **{n: offline(n) for n in others})
    frozen_clock(miner)
    api.channel_errors = {"live": KickError(429)}
    assert await miner._idle_pick() is None
    api.channel_errors, api.channel_calls = {}, []
    miner.clock[0] += 300
    assert (await miner._idle_pick()).slug == "live"
    assert len(api.channel_calls) == 10


async def test_a_refusal_in_the_daily_search_ends_the_pass(tmp_path):
    found = [f"c{n}" for n in range(6)]
    miner, api = daily_miner(tmp_path, idle=("i1", "i2"), found=found)
    frozen_clock(miner)
    miner.campaigns, miner.daily_left = [camp("c1")], 100
    api.channel_errors = {s: KickError(429) for s in ("i1", "i2", *found)}
    for _ in range(8):
        api.channel_calls = []
        miner._forget_lookups()
        assert await miner._idle_pick() is None
        assert len(api.channel_calls) == 1
        miner.clock[0] += 300


async def test_a_refused_channel_keeps_its_lookup_beside_an_empty_daily_search(tmp_path):
    others = [f"off{n}" for n in range(14)]
    found = [f"c{n}" for n in range(8)]
    miner, api = daily_miner(tmp_path, idle=("live", *others), found=found, live=live("live"))
    api.channels.update({s: offline(s) for s in (*others, *found)})
    frozen_clock(miner)
    miner.campaigns, miner.daily_left = [camp("c1")], 100
    api.channel_errors = {"live": KickError(403)}
    assert await miner._idle_pick() is None
    api.channel_errors = {}
    miner.clock[0] += 300
    miner._forget_lookups()
    assert (await miner._idle_pick()).slug == "live"


async def test_a_404_on_the_only_daily_channel_in_a_slow_pass(tmp_path):
    others = [f"off{n}" for n in range(7)]
    miner, api = daily_miner(tmp_path, idle=others, **{s: offline(s) for s in others})
    frozen_clock(miner)
    miner.campaigns, miner.daily_left = [camp("c1")], 100
    await fallback_on(miner, "cat1")
    api.channel_errors = {"cat1": KickError(404)}
    plain = api.channel

    async def channel(slug):
        miner.clock[0] += 3  # the lookups of this pass outlive LOOKUP_TTL
        return await plain(slug)

    api.channel = channel
    assert (await miner._idle_pick()).slug == "cat1"
    await miner._stop_watch()


async def test_an_offline_channel_is_not_kept_when_the_daily_search_is_refused(tmp_path):
    miner, api = daily_miner(tmp_path, idle=("live",), live=offline("live"))
    frozen_clock(miner)
    miner.campaigns, miner.daily_left = [camp("c1")], 100
    await fallback_on(miner, "live")
    api.category_errors = {7: KickError(429)}
    assert await miner._idle_pick() is None
    await miner._stop_watch()


@pytest.mark.parametrize("error", [KickError(0), KickError(500), KickError(200)])
async def test_a_failed_lookup_keeps_the_running_idle_watch(tmp_path, error):
    miner, api = idle_miner(tmp_path, idle=("before", "live"), before=offline("before"))
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        api.channel_errors = {"live": error, "before": error, "a": error}
        calls = api.campaign_calls
        await until(lambda: api.campaign_calls >= calls + 4)
        assert idle_slug(miner) == "live" and not miner.viewers[0].cancelled
    assert len(miner.viewers) == 1


async def test_a_deleted_channel_ends_its_idle_watch(tmp_path):
    miner, api = idle_miner(tmp_path)
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        api.channel_errors["live"] = KickError(404)
        await until(lambda: idle_slug(miner) is None)


@pytest.mark.parametrize("click", ["stop", "pause"])
async def test_a_click_does_not_wait_for_every_lookup_of_the_pick(tmp_path, click):
    miner, api = idle_miner(tmp_path)
    names = [f"c{n}" for n in range(24)]
    asked = []
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")

        async def channel(slug):  # Kick's channel route hangs
            asked.append(slug)
            if len(asked) == 1:
                if click == "stop":
                    miner.stop()
                else:
                    miner.pause(NOW + timedelta(hours=1))
            await asyncio.sleep(0.02)
            raise KickError(0)

        api.channel = channel
        api.category_live = {7: [LiveChannel(n, 5, "", True) for n in names]}
        api.source = [camp("new", channels=())]
        await until(lambda: miner.viewers[0].cancelled)
    assert asked == ["c0"]


@pytest.mark.parametrize("click", ["stop", "pause"])
async def test_a_click_does_not_wait_for_every_game_search_of_the_pick(tmp_path, click):
    miner, api = idle_miner(tmp_path)
    asked = []
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")

        async def search(category):  # Kick's search hangs
            asked.append(category)
            if len(asked) == 1:
                if click == "stop":
                    miner.stop()
                else:
                    miner.pause(NOW + timedelta(hours=1))
            await asyncio.sleep(0.02)
            raise KickError(0)

        api.live_in_category = search
        api.source = [camp(f"g{n}", channels=(), category=100 + n) for n in range(12)]
        await until(lambda: miner.viewers[0].cancelled)
    assert len(asked) == 1


async def test_a_click_during_the_pick_keeps_what_a_good_refresh_proved(tmp_path):
    miner, api = idle_miner(tmp_path)
    api.source = [camp("c1", channels=("a", "b"))]
    api.channels.update(a=offline("a"), b=offline("b"))
    miner.refresh_every, miner._renewal_failures = 60, 2
    plain, asked = api.channel, []

    async def channel(slug):
        asked.append(slug)
        if len(asked) == 1:
            miner.set_ignored(["other"])  # ends this pick
        return await plain(slug)

    api.channel = channel
    async with running(miner):
        await until(lambda: idle_slug(miner) == "live")
        assert api.campaign_calls == 1 and miner._renewal_failures == 0


async def test_time_without_progress_counts_from_new_minutes_also_without_a_poll(tmp_path):
    miner, api = idle_miner(tmp_path)
    frozen_clock(miner)
    campaign = camp("c1")
    miner.campaigns, reward = [campaign], campaign.rewards[0]
    miner.target = Target(campaign, reward, live("a"))
    miner._detector.reset(reward.minutes, 0)
    miner.clock[0], reward.progress = 100, 0.5
    assert miner.stall_status()[0] == 0
    miner.clock[0] = 400  # Kick refuses the pick, so no poll ran
    assert miner.stall_status()[0] == 300


async def test_a_refused_channel_gets_its_turn_beside_a_gone_daily_channel(tmp_path):
    miner, api = daily_miner(tmp_path, idle=("mine",), found=(), mine=live("mine"))
    frozen_clock(miner)
    miner.clock[0] = 10000
    miner.campaigns, miner.daily_left = [camp("c1")], 100
    miner.failed["idle:mine"] = miner.clock[0] - 300
    api.channel_errors = {"gone": KickError(404)}
    await fallback_on(miner, "gone")
    pick = await miner._idle_pick()
    await miner._stop_watch()
    assert pick.slug == "mine"


async def test_a_daily_channel_that_earned_nothing_is_left_when_its_lookup_failed(tmp_path):
    miner, api = daily_miner(tmp_path, found=())
    frozen_clock(miner)
    miner.clock[0] = 10000
    miner.campaigns, miner.daily_left = [camp("c1")], 100
    await fallback_on(miner, "fb")
    api.channels["fb"] = live("fb")
    miner.failed["case:fb"] = miner.clock[0] - 10
    miner._infos["fb"], miner._looked_up = None, miner.clock[0]  # the campaign pick got a 5xx
    pick = await miner._idle_pick()
    await miner._stop_watch()
    assert pick is None


async def test_an_answer_the_campaign_pick_got_ends_a_refusal_too(tmp_path):
    miner, api = idle_miner(tmp_path, idle=("x", "y"), x=offline("x"), y=live("y"))
    frozen_clock(miner)
    miner.clock[0] = 10000
    miner.failed.update({"idle:x": miner.clock[0] - 600, "idle:y": miner.clock[0] - 300})
    picks = []
    for _ in range(2):
        miner.clock[0] += 300
        miner._infos, miner._looked_up = {"x": offline("x")}, miner.clock[0]
        picks.append(await miner._idle_pick())
    assert picks[-1] is not None and picks[-1].slug == "y"


@pytest.mark.parametrize("last", [False, True])  # the click ends the pick, or comes just after it
async def test_a_click_during_the_idle_pick_leaves_the_daily_fallback_what_it_is(tmp_path, last):
    miner, api = daily_miner(tmp_path, idle=("one", "two"), one=offline("one"), two=live("two"))
    miner.campaigns, miner.daily_left = [camp("c1")], 100
    await fallback_on(miner, "cat1")
    plain = api.channel

    async def channel(slug):
        if slug == ("two" if last else "one"):
            miner.reload()
        return await plain(slug)

    api.channel = channel
    with contextlib.suppress(PickOver):
        await miner._watch_idle("")
    assert idle_slug(miner) == "cat1" and miner._idle_daily
    await miner._stop_watch()
