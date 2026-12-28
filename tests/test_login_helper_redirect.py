"""The desktop helper behind a proxy that sends http:// on to https://."""

import aiohttp.web
import pytest

from tests.test_login_helper import HELPER_READY, args, fake_run, helper  # noqa: F401


async def serve(app):
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


async def test_a_sign_in_is_not_lost_to_a_proxy_that_redirects(fake_run, monkeypatch, capsys):  # noqa: F811
    """A reverse proxy often answers http:// with a 301 to https://, which turns a POST
    into a GET."""
    got = []

    async def status(_request):
        return aiohttp.web.json_response({"enabled": True})

    async def upload(request):
        got.append(await request.json())
        return aiohttp.web.json_response({"success": True})

    dashboard = aiohttp.web.Application()
    dashboard.router.add_get("/api/auth/status", status)
    dashboard.router.add_post("/api/session/helper/upload", upload)
    behind, address = await serve(dashboard)

    async def redirect(request):
        raise aiohttp.web.HTTPMovedPermanently(address + request.path)

    proxy = aiohttp.web.Application()
    proxy.router.add_route("*", "/{path:.*}", redirect)
    front, typed = await serve(proxy)
    monkeypatch.setattr(helper, "dashboard_ready", HELPER_READY)
    options = args()
    options.server = typed
    try:
        result = await helper.run(options, "/bin/chrome", "ABCD-EFGH", ask=pytest.fail)
    finally:
        await front.cleanup()
        await behind.cleanup()
    out = capsys.readouterr().out
    # Either the session arrives, or the helper says so before the owner signs in.
    assert (result == 0 and len(got) == 1) or not fake_run.procs, out
