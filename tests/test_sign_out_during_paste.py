"""A Kick sign-out clicked while Kick still judges a pasted token or a helper upload."""

import asyncio
import time
from datetime import timedelta

import httpx
import pytest

from src.auth.desktop import LoginFlow
from src.web.app import create_app
from src.web.auth import WebAuth
from src.web.state import LogBuffer
from tests.test_desktop import TOKEN, FakeDesktop, fake_browser, settle
from tests.test_miner import FakeAPI, build, camp, cookie, running, until


H = {"X-KDM-Request": "1", "Origin": "http://localhost"}
PASTED = "123|AbC9xyz"


@pytest.mark.parametrize("route", ["token", "helper/upload"])
async def test_a_sign_out_during_a_paste_keeps_the_sign_in_browser(
    tmp_path, web_dir, web_auth, route
):
    web_auth.save(
        WebAuth.hash_password("test password only"), {WebAuth.digest("t"): time.time() + 60}
    )
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    login = LoginFlow(
        miner.accept_cookies, desktop_factory=FakeDesktop, browser_factory=fake_browser(TOKEN)
    )
    miner.login = login
    app = create_app(miner, login, web_auth, LogBuffer())
    accepted, judging, release = api.progress, asyncio.Event(), asyncio.Event()

    async def progress(campaigns):
        if not campaigns and miner.sessions.token() == PASTED:  # Kick's check of the paste
            judging.set()
            await release.wait()
        return await accepted(campaigns)

    api.progress = progress
    try:
        async with (
            asyncio.timeout(5),
            running(miner),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost",
                headers=H,
                cookies={WebAuth.COOKIE: "t"},
            ) as browser,
        ):
            await until(lambda: miner.state == "watching")
            body = {"token": PASTED}
            if route == "helper/upload":
                code = (await browser.post("/api/session/helper")).json()["code"]
                body = {"code": code, "cookies": cookie(PASTED)}
            paste = asyncio.create_task(browser.post(f"/api/session/{route}", json=body))
            await judging.wait()
            assert (await browser.post("/api/session/logout")).status_code == 200
            await settle(login, "sign_in")  # signed out: the miner opened the sign-in browser
            release.set()
            assert (await paste).status_code == 200
            await asyncio.sleep(0.05)
            assert not miner.sessions.present and miner.state == "needs_login"
            # The sign-out won, so the owner still needs the browser the miner asked for.
            assert login.status()["state"] == "sign_in"
    finally:
        await login.stop()


class SlowDesktop(FakeDesktop):
    async def __aexit__(self, *args):
        await asyncio.sleep(0.1)  # Chromium, x11vnc and Xvfb take a moment to end


@pytest.mark.parametrize("state", ["stopped", "paused"])
async def test_no_window_opens_for_a_miner_that_is_stopping(tmp_path, state):
    miner = build(tmp_path, FakeAPI([camp("c1")]), session=False)
    create = fake_browser(TOKEN)
    login = LoginFlow(miner.accept_cookies, desktop_factory=SlowDesktop, browser_factory=create)
    miner.login = login
    try:
        async with asyncio.timeout(5), running(miner):
            await settle(login, "sign_in")
            if state == "stopped":
                miner.stop()
            else:
                miner.pause(miner.now() + timedelta(hours=1))
            await until(lambda: login._task is not None and login._task.cancelling())
            assert miner.state == state  # password_set() of src/web/app.py asks by this state
            await until(lambda: login._task is None)
            assert len(create.browsers) == 1
    finally:
        await login.stop()


async def test_a_sign_out_while_the_old_window_closes_opens_a_new_one(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]), session=False)
    login = LoginFlow(
        miner.accept_cookies, desktop_factory=SlowDesktop, browser_factory=fake_browser(TOKEN)
    )
    miner.login = login
    try:
        async with asyncio.timeout(5), running(miner):
            await settle(login, "sign_in")
            await miner.accept_cookies(cookie("new"))
            closing = asyncio.create_task(login.cancel())  # as the paste does after a success
            await until(lambda: miner.state == "watching")
            await miner.logout()
            await until(lambda: miner.state == "needs_login")
            await closing
            await settle(login, "sign_in")
    finally:
        await login.stop()


async def test_a_sign_out_while_the_window_is_checked_opens_a_new_one(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api, session=False)
    login = LoginFlow(
        miner.accept_cookies, desktop_factory=FakeDesktop, browser_factory=fake_browser(TOKEN)
    )
    miner.login = login
    judging, release = asyncio.Event(), asyncio.Event()

    async def progress(campaigns):
        judging.set()
        await release.wait()
        return []

    api.progress = progress
    try:
        async with asyncio.timeout(5), running(miner):
            await settle(login, "sign_in")
            await login.finish()
            await judging.wait()
            await miner.logout()
            await until(lambda: login._needed)
            await asyncio.sleep(0.05)
            release.set()
            await until(lambda: login.attempt == 2)
            await settle(login, "sign_in")
            assert not miner.sessions.present
    finally:
        await login.stop()
