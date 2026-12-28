"""A stored token that no header can carry must ask for a sign-in, not end the container."""

import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.kick.api import KickAPI
from src.kick.http import KickHTTP
from tests.test_miner import build, running, until


class Loopback:
    """The real curl session, with every request sent to a server in this test."""

    def __init__(self, session, url):
        self.session, self.url = session, url

    async def request(self, method, _url, **options):
        return await self.session.request(method, self.url, **options)

    async def close(self):
        await self.session.close()


# As copied from developer tools that show a long value cut; and a damaged byte.
@pytest.mark.parametrize("token", ["1|abc…", "1|ab\ufffdc"])
async def test_a_stored_token_no_header_can_carry_asks_for_a_sign_in(tmp_path, token):
    (tmp_path / "session.json").write_text(
        json.dumps([{"name": "session_token", "value": token, "domain": ".kick.com"}])
    )

    async def answer(_request):
        return web.json_response({"data": []})

    app = web.Application()
    app.router.add_route("*", "/", answer)
    http = KickHTTP(lambda: None)
    async with TestServer(app) as server:
        url = str(server.make_url("/"))
        http.session, http._once = Loopback(http.session, url), Loopback(http._once, url)
        miner = build(tmp_path, KickAPI(http), session=False)
        http.token = miner.sessions.token
        async with running(miner) as run:
            await until(lambda: run.done() or miner.state == "needs_login")
            assert not run.done(), f"the miner died: {run.exception()!r}"
        await http.close()
    assert miner.login.calls == 1
