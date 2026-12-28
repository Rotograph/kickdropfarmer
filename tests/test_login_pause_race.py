"""Pause pressed while a sign-out still closes the watch: the sign-in window must come back."""

import asyncio
import itertools
from datetime import timedelta

from src.auth.desktop import LoginFlow
from tests.test_desktop import TOKEN, FakeDesktop, fake_browser, noop_cookies
from tests.test_miner import NOW, FakeAPI, build, camp, running, until


async def test_a_pause_right_after_a_sign_out_does_not_end_the_sign_in_window_for_good(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    factory = fake_browser(TOKEN)
    miner.login = LoginFlow(noop_cookies, desktop_factory=FakeDesktop, browser_factory=factory)
    closing = asyncio.Event()

    class SlowWatch:  # a fallback browser takes seconds to close
        async def run(self):
            try:
                await asyncio.Event().wait()
            finally:
                closing.set()
                await asyncio.sleep(0.05)

    miner.viewer_factory = lambda _api, _channel, **_kw: SlowWatch()
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await miner.logout()
        await asyncio.wait_for(closing.wait(), 1)
        miner.pause(NOW + timedelta(hours=1))
        await until(lambda: miner.state == "paused")
        miner.start()  # Resume now
        await until(lambda: miner.state == "needs_login")
        await until(lambda: miner.login.state == "sign_in")
        await miner.login.stop()


async def play(ops, steps):
    """The state after these calls, and what the last one asked for. The old desktop takes `steps`
    loop steps to close."""

    class SlowDesktop(FakeDesktop):
        async def __aexit__(self, *_args):
            for _ in range(steps):
                await asyncio.sleep(0)
            self.closed = True

    factory = fake_browser(TOKEN)
    flow = LoginFlow(noop_cookies, desktop_factory=SlowDesktop, browser_factory=factory)
    loop, cancels, last = asyncio.get_running_loop(), [], "cancel"
    for op in ops:
        if op == "yield":
            await asyncio.sleep(0)
            continue
        last = op
        if op == "request":
            flow.request_login()
        else:
            cancels.append(asyncio.Task(flow.cancel(), loop=loop, eager_start=True))
    await asyncio.gather(*cancels)
    for _ in range(30):
        await asyncio.sleep(0)
    state, open_window = flow.state, flow.browser is not None
    await flow.stop()
    return (state, open_window), ("sign_in", True) if last == "request" else ("idle", False)


async def test_the_last_of_request_and_cancel_wins_in_every_order():
    wrong = []
    for ops in itertools.product(["request", "cancel", "yield"], repeat=5):
        for steps in range(5):
            got, want = await play(ops, steps)
            if got != want:
                wrong.append((ops, steps, got))
    assert not wrong
