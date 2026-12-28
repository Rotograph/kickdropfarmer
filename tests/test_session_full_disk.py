"""The Kick session on a disk that refuses writes: what Kick took holds for this run."""

import asyncio
from unittest.mock import MagicMock

from src.auth.session import SessionStore
from src.kick.http import AuthError
from tests.test_miner import COOKIES, FakeAPI, build, camp, cookie, running, until


def full_disk(monkeypatch):
    error = OSError(28, "No space left on device")
    monkeypatch.setattr("src.config.os.replace", MagicMock(side_effect=error))


async def test_a_renewed_session_kick_takes_is_not_signed_out_by_a_full_disk(tmp_path, monkeypatch):
    api = FakeAPI([camp("c1")])
    accepted, dead, sent = api.progress, set(), []

    async def progress(campaigns):
        if miner.sessions.token() in dead:
            raise AuthError(401)
        return await accepted(campaigns)

    async def renew(*, seed=None):
        return [{**COOKIES[0], "value": "new"}]

    api.progress = progress
    miner = build(tmp_path, api, renew=renew)
    miner.discord.notify = lambda event, text, key="", **kw: (
        sent.append(text) if event == "signed_out" else None
    )
    async with running(miner):
        await until(lambda: miner.state == "watching")
        full_disk(monkeypatch)
        dead.add("x")  # Kick ends the stored token; the renewal brings one it takes
        await asyncio.sleep(0.6)  # refresh_every is 0.05 s: room for more than three renewals
        assert miner.sessions.token() == "new"
        assert miner.state == "watching"
    assert sent == []
    assert miner.login.calls == 0


async def test_a_paste_kick_takes_signs_in_on_a_full_disk(tmp_path, monkeypatch):
    miner = build(tmp_path, FakeAPI([camp("c1")]), session=False)
    async with running(miner):
        with monkeypatch.context() as patch:
            full_disk(patch)
            await until(lambda: miner.state == "needs_login")
            await miner.accept_cookies(cookie("new"))
            await until(lambda: miner.state == "watching")
            assert miner.sessions.token() == "new"
            assert not miner.sessions.path.exists()
            assert not list(tmp_path.glob(".session.json-*"))  # no half file is left behind
        await until(miner.sessions.path.exists)  # room again: the next refresh writes it
    assert SessionStore(miner.sessions.path).load() == cookie("new")


async def test_a_restart_does_not_bring_the_replaced_session_back(tmp_path, monkeypatch):
    # The old one may be another account, or one Kick refused: better to ask for a sign-in.
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    full_disk(monkeypatch)
    await miner.accept_cookies(cookie("other"))
    assert miner.sessions.token() == "other"
    assert SessionStore(miner.sessions.path).load() is None


async def test_pasting_the_stored_token_again_keeps_its_file_on_a_full_disk(tmp_path, monkeypatch):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    full_disk(monkeypatch)
    await miner.accept_cookies(cookie("x"))
    assert SessionStore(miner.sessions.path).load() == COOKIES


async def test_the_daily_check_keeps_a_new_expiry_on_a_full_disk(tmp_path, monkeypatch):
    later = [{**COOKIES[0], "expires": 1893456000}]

    async def renew(*, seed=None):
        return later

    miner = build(tmp_path, FakeAPI([camp("c1")]), renew=renew)
    with monkeypatch.context() as patch:
        full_disk(patch)
        await miner._check_session()
    assert miner.sessions.cookies == later
    assert SessionStore(miner.sessions.path).load() == COOKIES  # the same session: it may stay
    await miner._refresh()
    assert SessionStore(miner.sessions.path).load() == later


async def test_a_disk_that_deletes_nothing_does_not_stop_a_sign_out(tmp_path, monkeypatch, caplog):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    async with running(miner):
        await until(lambda: miner.state == "watching")
        with monkeypatch.context() as patch:
            error = OSError(30, "Read-only file system")
            patch.setattr("src.auth.session.Path.unlink", MagicMock(side_effect=error))
            await miner.logout()
            assert not miner.sessions.present
            await until(lambda: miner.state == "needs_login")
    assert "a restart signs in with it again" in caplog.text  # the owner can see it did not stick


async def test_cookies_on_trial_are_never_written_by_the_retry(tmp_path, monkeypatch):
    api = FakeAPI([camp("c1")])
    miner = build(tmp_path, api)
    with monkeypatch.context() as patch:
        full_disk(patch)
        await miner.accept_cookies(cookie("new"))
    accepted, judging, release = api.progress, asyncio.Event(), asyncio.Event()

    async def progress(campaigns):
        if miner.sessions.token() == "bad" and not campaigns:
            judging.set()
            await release.wait()
            raise AuthError(401)
        return await accepted(campaigns)

    api.progress = progress
    paste = asyncio.create_task(miner.accept_cookies(cookie("bad")))
    await judging.wait()
    await miner._refresh()
    assert not miner.sessions.path.exists()  # neither one yet
    release.set()
    await asyncio.gather(paste, return_exceptions=True)
    await miner._refresh()
    assert SessionStore(miner.sessions.path).load() == cookie("new")
