import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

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
    processes = []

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
    assert {"--disable-audio-output", "--disable-extensions", "--renderer-process-limit=2"} < {
        *args
    }
    assert {"--disk-cache-size=10485760", "--media-cache-size=10485760"} < {*args}


def test_the_default_desktop_has_a_small_screen_and_no_vnc_server(monkeypatch):
    monkeypatch.setattr("src.auth.desktop.loopback_port", MagicMock(side_effect=AssertionError))
    desktop = BrowserWatch(ChannelInfo("abc", 1, 2, True, [7])).desktop_factory()
    assert desktop.vnc is False and desktop.screen == "640x360x16"


def scripted_watch(tmp_path, monkeypatch, runs, *, xvfb_dies_in=()):
    """Run a BrowserWatch whose browsers live runs[0], runs[1], ... seconds on a fake clock. Xvfb
    dies during the runs named in xvfb_dies_in. Returns what happened, in order."""
    now, events = 0.0, []
    desktops = []

    class Desktop(FakeDesktop):
        def __init__(self):
            self.number = len(desktops)
            self.environment = {"DISPLAY": f":{self.number}"}
            self.processes = [SimpleNamespace(returncode=None)]
            desktops.append(self)

        async def __aexit__(self, *a):
            events.append(f"close {self.number}")

    class Browser:
        launched = 0

        def __init__(self, environment, profile, url, *, capture=False, extra_args=()):
            events.append("browser on " + environment["DISPLAY"])
            self.process = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def wait(self):
            nonlocal now
            now += runs[Browser.launched]
            if Browser.launched in xvfb_dies_in:
                desktops[-1].processes[0].returncode = 1
            Browser.launched += 1

    async def sleep(seconds):
        events.append(seconds)
        if Browser.launched == len(runs):
            raise asyncio.CancelledError

    monkeypatch.setattr("src.kick.browser_watch.sleep", sleep)
    monkeypatch.setattr("src.kick.browser_watch.monotonic", lambda: now)
    watch = BrowserWatch(
        ChannelInfo("abc", 1, 2, True, [7]),
        desktop_factory=Desktop,
        browser_factory=Browser,
        profile=tmp_path,
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(watch.run())
    return events


def test_quick_exits_wait_ever_longer_until_a_long_run(tmp_path, monkeypatch):
    runs = [1, 1, 1, 299, 1, 1, 300, 1, 3600, 3600]
    events = scripted_watch(tmp_path, monkeypatch, runs)
    waits = [event for event in events if not isinstance(event, str)]
    assert waits == [60, 120, 240, 480, 600, 600, 60, 120, 60, 60]


def test_only_a_dead_xvfb_replaces_the_desktop(tmp_path, monkeypatch):
    events = scripted_watch(tmp_path, monkeypatch, [3600] * 5, xvfb_dies_in={1, 2})
    assert events == [
        *("browser on :0", 60, "browser on :0", 60, "close 0"),
        # this Xvfb dies at once: it still gets its browser and its wait, never a tight loop
        *("browser on :1", 60, "close 1"),
        *("browser on :2", 60, "browser on :2", 60, "close 2"),
    ]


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
