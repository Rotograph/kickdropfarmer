"""A 401 that belongs to pasted cookies Kick refused, not to the session in use."""

import asyncio

import pytest

from src.kick.http import AuthError
from tests.test_miner import COOKIES, FakeAPI, build, camp, cookie, running, until


async def test_a_refused_paste_is_no_401_of_the_session_it_could_not_replace(tmp_path):
    # KickHTTP sends the store's token of that moment, so while Kick judges a paste the poll of
    # the running pass goes out with the pasted cookies too.
    api = FakeAPI([camp("c1")])
    renewals = []

    async def renew(*, seed=None):
        renewals.append(seed)
        return COOKIES

    miner = build(tmp_path, api, renew=renew)
    accepted, judging, polled, release = (
        api.progress,
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    async def progress(campaigns):
        if miner.sessions.token() != "bad":
            return await accepted(campaigns)
        if campaigns:  # a poll or a refresh of the pass that began on the good session
            polled.set()
        else:  # the check of the paste itself
            judging.set()
            await polled.wait()
            await release.wait()
        raise AuthError(401)

    api.progress = progress
    async with running(miner):
        await until(lambda: miner.state == "watching")
        paste = asyncio.create_task(miner.accept_cookies(cookie("bad")))
        await judging.wait()
        await polled.wait()
        await asyncio.sleep(0.01)  # the pass handles its 401 and waits for the paste to settle
        release.set()
        with pytest.raises(AuthError):
            await paste
        await until(lambda: miner.state == "watching")
        await asyncio.sleep(0.05)
    assert miner.sessions.token() == "x"
    assert renewals == []  # no Chromium for a session Kick never refused
    assert miner._renewed_at is None


async def test_a_real_401_after_a_refused_paste_still_renews(tmp_path):
    api = FakeAPI([camp("c1")])
    accepted, dead = api.progress, {"bad"}

    async def progress(campaigns):
        if miner.sessions.token() in dead:
            raise AuthError(401)
        return await accepted(campaigns)

    async def renew(*, seed=None):
        return cookie("new")

    api.progress = progress
    miner = build(tmp_path, api, renew=renew)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        with pytest.raises(AuthError):
            await miner.accept_cookies(cookie("bad"))
        dead.add("x")  # later Kick ends the session in use
        await until(lambda: miner.sessions.token() == "new")
