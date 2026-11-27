import logging
from asyncio import sleep
from collections.abc import Callable
from functools import partial
from pathlib import Path
from time import monotonic
from urllib.parse import quote

from src.auth.desktop import ContainerDesktop, ProfileChromium
from src.config import BROWSER_DIR
from src.kick.models import ChannelInfo


log = logging.getLogger(__name__)
ARGS = (
    "--mute-audio",
    "--autoplay-policy=no-user-gesture-required",
    # Nobody sees this browser and it plays one channel: keep it small.
    "--window-size=400,300",
    "--disk-cache-size=10485760",  # 10 MiB
    "--media-cache-size=10485760",
    "--disable-extensions",
    "--disable-default-apps",
    "--disable-translate",
    "--no-pings",
    "--disable-crash-reporter",
    "--disable-audio-output",
    "--renderer-process-limit=2",
)
RESTART_WAIT, MAX_RESTART_WAIT = 60, 600  # seconds
QUICK_EXIT = 300  # seconds; a browser that lived shorter doubles the next wait
# Nobody signs in here, so the desktop is only a display: no window manager, no VNC server.
DISPLAY_ONLY = partial(ContainerDesktop, vnc=False, screen="640x360x16")


class BrowserWatch:
    def __init__(
        self,
        channel: ChannelInfo,
        *,
        desktop_factory: Callable = DISPLAY_ONLY,
        browser_factory: Callable = ProfileChromium,
        profile: Path = BROWSER_DIR / "profile",
    ):
        self.channel, self.profile = channel, profile
        self.desktop_factory, self.browser_factory = desktop_factory, browser_factory

    async def run(self) -> None:
        wait = 0
        while True:
            async with self.desktop_factory() as desktop:
                # The display is checked after the wait, so one that keeps dying never spins.
                while True:
                    started = monotonic()
                    url = f"https://kick.com/{quote(self.channel.slug, safe='')}"
                    async with self.browser_factory(
                        desktop.environment, self.profile, url, extra_args=ARGS
                    ) as browser:
                        await browser.process.wait()
                    quick = monotonic() - started < QUICK_EXIT
                    wait = min(2 * wait, MAX_RESTART_WAIT) if quick and wait else RESTART_WAIT
                    log.warning("Fallback browser exited, restarting in %ds", wait)
                    await sleep(wait)
                    if any(process.returncode is not None for process in desktop.processes):
                        log.warning("The browser's display is gone, starting a new one")
                        break
