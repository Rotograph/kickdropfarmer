"""A token pasted while the sign-in window is being checked."""

import logging
from types import SimpleNamespace

import pytest

import src.__main__ as entry
from tests.test_miner import FakeAPI, build, camp, cookie


async def test_a_token_pasted_while_the_window_is_checked_still_goes_into_the_profile(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.login = SimpleNamespace(state="verifying")  # Finish was clicked a moment ago
    await miner.accept_cookies(cookie("pasted"))
    assert miner.sessions.token() == "pasted"
    # The profile holds what the window left, not this token: the check is due, also after a restart.
    assert miner._session_checked is None
    assert miner.sessions.path.stat().st_mtime == 0


async def test_cookies_from_the_sign_in_window_are_in_the_profile_already(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    await miner.accept_cookies(cookie("window"), in_profile=True)
    assert miner._session_checked is not None
    assert miner.sessions.path.stat().st_mtime > 0


async def test_the_sign_in_window_says_that_its_cookies_are_in_the_profile(tmp_path, monkeypatch):
    class Wired(Exception):
        """main() came as far as the sign-in window."""

    class Miner:
        def __init__(self, *_args, **_kw):
            self.got = []
            miners.append(self)

        async def accept_cookies(self, cookies, *, in_profile=False):
            self.got.append((cookies, in_profile))

    def window(accept, **_kw):
        accepts.append(accept)
        raise Wired

    miners, accepts = [], []
    monkeypatch.setattr(entry, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(entry, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(entry, "Miner", Miner)
    monkeypatch.setattr(entry, "LoginFlow", window)
    root, before = logging.getLogger(), list(logging.getLogger().handlers)
    level = root.level
    try:
        with pytest.raises(Wired):
            await entry.main()
    finally:
        for handler in set(root.handlers) - set(before):
            root.removeHandler(handler)
            handler.close()
        root.setLevel(level)
    await accepts[0](["c"])
    assert miners[0].got == [(["c"], True)]
