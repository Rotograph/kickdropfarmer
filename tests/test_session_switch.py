"""What the page and Discord say after a session switch, a resume and during a Kick outage."""

import asyncio
import json
from datetime import timedelta

import pytest

from src.web.state import LogBuffer, snapshot
from tests.test_discord_events import wired
from tests.test_discord_must_arrive import pending, quiet, sending, timed_miner
from tests.test_miner import COOKIES, FakeAPI, build, camp, running, until


def other_account():
    return [{**json.loads(json.dumps(COOKIES[0])), "value": "other"}]


async def test_another_accounts_session_withdraws_what_waits_about_the_old_one(tmp_path):
    miner, clock = timed_miner(tmp_path, 404)
    miner.sessions.save(COOKIES)
    miner.discord.notify("claimed", "claimed", "r1")
    miner.discord.notify("at_risk", "at_risk", "c1")
    miner.discord.notify("needs_link", "needs_link", "gone")
    async with sending(miner.discord):
        await until(lambda: clock.waits)
        await miner.accept_cookies(other_account())
        assert pending(miner.discord) == ["claimed"]


@pytest.mark.parametrize("logout", [False, True])
async def test_the_next_account_gets_its_own_claim_message(tmp_path, logout):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    miner = wired(tmp_path, api)
    async with running(miner):
        await until(lambda: len(miner.discord.session.posts) == 1)
        if logout:
            await miner.logout()
        api.claimed.clear()  # the other account has not claimed it
        await miner.accept_cookies(other_account())
        await until(lambda: len(api.claims) == 2)
        await quiet()
    assert len(miner.discord.session.posts) == 2


@pytest.mark.parametrize("stop", [False, True])
async def test_a_resume_within_seconds_of_a_refresh_no_longer_reads_paused(tmp_path, stop):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "watching")
        miner.stop() if stop else miner.pause(miner.now() + timedelta(hours=1))
        await until(lambda: miner.state in ("paused", "stopped"))
        miner._forget_lookups()  # they last 20 seconds
        api.gate = asyncio.Event()  # Kick answers the channel lookup slowly
        miner.start()
        await until(lambda: api.waiting)
        assert miner.state not in ("paused", "stopped")
        api.gate.set()


async def test_an_outage_during_a_watch_keeps_the_target_and_says_why(tmp_path, fake_login):
    """The state web/static/app.js gets then: no poll runs, so no stall check comes either."""
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.campaigns_error = True
        miner.refresh_every = 60
        await until(lambda: miner.state == "idle")
        miner.clock[0] += 2820
        await asyncio.sleep(0.05)
        state = snapshot(miner, fake_login, LogBuffer())
        assert miner.path == "websocket" and miner.browsers == []  # no switch to the browser
    assert state["miner"]["reason"] == "Kick unavailable (500), retrying"
    assert state["target"]["no_progress_seconds"] == 2820
