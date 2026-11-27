import asyncio

from src.kick.browser_watch import BrowserWatch
from src.kick.models import ChannelInfo


class FakeProcess:
    def __init__(self):
        self.returncode = None
        self.done = asyncio.Event()

    async def wait(self):
        await self.done.wait()
        return 0


class FakeDesktop:
    environment = {"DISPLAY": ":9"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass


def browser_factory(calls):
    class FakeBrowser:
        def __init__(self, environment, profile, url, *, capture=False, extra_args=()):
            calls.append((url, extra_args))
            self.process = FakeProcess()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

    return FakeBrowser


async def test_opens_channel_muted_and_cancels_cleanly(tmp_path):
    calls = []
    watch = BrowserWatch(
        ChannelInfo("abc", 1, 2, True, [7]),
        desktop_factory=FakeDesktop,
        browser_factory=browser_factory(calls),
        profile=tmp_path,
    )
    task = asyncio.create_task(watch.run())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    url, args = calls[0]
    assert url == "https://kick.com/abc"
    assert "--mute-audio" in args and "--autoplay-policy=no-user-gesture-required" in args


async def test_restarts_after_process_exit(tmp_path, monkeypatch):
    calls = []
    processes = []
    sleep_calls = []
    sleep_event = asyncio.Event()

    def factory(calls, processes):
        class FakeBrowser:
            def __init__(self, environment, profile, url, *, capture=False, extra_args=()):
                calls.append((url, extra_args))
                self.process = FakeProcess()
                processes.append(self.process)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                pass

        return FakeBrowser

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)
        # Wait for the event to be set before continuing, so the loop doesn't restart
        await sleep_event.wait()

    monkeypatch.setattr("src.kick.browser_watch.sleep", fake_sleep)

    watch = BrowserWatch(
        ChannelInfo("xyz", 2, 3, True, [8]),
        desktop_factory=FakeDesktop,
        browser_factory=factory(calls, processes),
        profile=tmp_path,
    )

    task = asyncio.create_task(watch.run())
    await asyncio.sleep(0.05)
    assert len(processes) == 1

    # Signal process exit
    processes[0].done.set()
    await asyncio.sleep(0.05)

    # Check state transition to restarting and sleep was called
    assert len(sleep_calls) == 1
    assert sleep_calls[0] == 60

    # Release the sleep so the loop can continue and create a second browser
    sleep_event.set()
    await asyncio.sleep(0.05)
    assert len(calls) == 2
    assert len(processes) == 2

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_the_channel_url_quotes_the_slug(tmp_path):
    calls = []
    watch = BrowserWatch(
        ChannelInfo("../x?y#z", 1, 2, True, [7]),
        desktop_factory=FakeDesktop,
        browser_factory=browser_factory(calls),
        profile=tmp_path,
    )
    task = asyncio.create_task(watch.run())
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert calls[0][0] == "https://kick.com/..%2Fx%3Fy%23z"
