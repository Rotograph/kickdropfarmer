"""What the page says between two watches: README, "Checking campaigns means that the miner is
asking Kick for the campaign list"."""

import asyncio

from src.kick.models import ChannelInfo
from src.web.state import LogBuffer, snapshot
from tests.test_miner import COOKIES, FakeAPI, build, camp, running, until


class Login:
    def status(self):
        return {"state": "idle", "error": None, "attempt": 0}


def shown(miner):
    state = snapshot(miner, Login(), LogBuffer())
    return state["miner"]["state"], state["miner"]["reason"], state["target"]


async def test_the_search_after_a_stream_ended_is_not_idle(tmp_path):
    """The page reads "watching" without a target as "Nothing to mine right now"."""
    api = FakeAPI([camp("c1", channels=("a", "b"))])
    api.channels["b"] = ChannelInfo("b", 2, 3, True, [7])
    miner = build(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.channels["a"] = ChannelInfo("a", 1, 2, False, [7])
        # Kick answers the campaign list late
        campaigns, gate = api.campaigns, asyncio.Event()

        async def slow():
            api.waiting = True
            await gate.wait()
            return await campaigns()

        api.campaigns = slow
        await until(lambda: api.waiting)
        await asyncio.sleep(0.02)
        assert shown(miner) == ("refreshing", "", None)
        gate.set()
        await until(lambda: miner.target is not None and miner.target.channel.slug == "b")
        assert miner.state == "watching"


async def test_a_session_renewal_is_not_idle(tmp_path):
    gate, renewing = asyncio.Event(), asyncio.Event()

    async def renew(*, seed=None):
        renewing.set()
        await gate.wait()
        return [{**COOKIES[0], "value": "y"}]

    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api, renew=renew)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.auth_error = True
        await until(renewing.is_set)
        assert shown(miner) == ("refreshing", "", None)
        api.auth_error = False
        gate.set()
        await until(lambda: miner.target is not None)
        assert miner.state == "watching"
