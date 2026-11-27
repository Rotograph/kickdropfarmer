import logging
from asyncio import sleep
from pathlib import Path
from urllib.parse import quote

from src.auth.desktop import ContainerDesktop, ProfileChromium
from src.config import BROWSER_DIR
from src.kick.models import ChannelInfo


log = logging.getLogger(__name__)
ARGS = ("--mute-audio", "--autoplay-policy=no-user-gesture-required")


class BrowserWatch:
    def __init__(
        self,
        channel: ChannelInfo,
        *,
        desktop_factory=ContainerDesktop,
        browser_factory=ProfileChromium,
        profile: Path = BROWSER_DIR / "profile",
    ):
        self.channel, self.profile = channel, profile
        self.desktop_factory, self.browser_factory = desktop_factory, browser_factory

    async def run(self) -> None:
        async with self.desktop_factory() as desktop:
            while True:
                url = f"https://kick.com/{quote(self.channel.slug, safe='')}"
                async with self.browser_factory(
                    desktop.environment, self.profile, url, extra_args=ARGS
                ) as browser:
                    await browser.process.wait()
                log.warning("Fallback browser exited, restarting in 60s")
                await sleep(60)
