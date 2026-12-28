"""The daily session check while Kick still judges pasted cookies."""

import asyncio

import pytest

from src.kick.http import AuthError
from tests.test_miner import COOKIES, FakeAPI, build, camp, cookie


async def test_the_session_check_never_seeds_the_profile_with_unjudged_cookies(tmp_path):
    api = FakeAPI([camp("c1")])
    seeds = []

    async def renew(*, seed=None):
        seeds.append(seed)
        return COOKIES

    miner = build(tmp_path, api, renew=renew)
    judging, release = asyncio.Event(), asyncio.Event()

    async def progress(campaigns):
        judging.set()
        await release.wait()
        raise AuthError(401)  # Kick refuses the paste

    api.progress = progress
    paste = asyncio.create_task(miner.accept_cookies(cookie("bad")))
    await judging.wait()
    check = asyncio.create_task(miner._check_session())  # the daily check comes due right now
    await asyncio.sleep(0.01)
    release.set()
    with pytest.raises(AuthError):
        await paste
    await check
    # renew_cookies deletes the profile's own token for its seed: only the stored session may go in
    assert seeds == [COOKIES]
    assert miner.sessions.token() == "x"
