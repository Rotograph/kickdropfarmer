"""Serve the dashboard with fake data for UI work and screenshots. Not used in production.

    uv run python scripts/dev_server.py [--password PW] [--port PORT]

Open /?login=sign_in for the Kick sign-in panel and /?login=idle to go back.
"""

import argparse
import asyncio
import copy
import json
import logging
import signal
import sys
import tempfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs

import uvicorn

from src.auth.session import SessionStore
from src.config import Settings
from src.discord import DiscordNotifier
from src.kick.models import ChannelInfo, LiveChannel, apply_progress, parse_campaigns
from src.miner import Miner
from src.selection import AtRisk, Target, ranked
from src.web.app import create_app
from src.web.auth import WebAuth
from src.web.state import LogBuffer


FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"


def fake_history(port):
    """About 15 claims over several games, both sources, some without an image."""
    local = f"http://127.0.0.1:{port}/static/favicon.svg"
    cdn = "https://files.kick.com/drops/reward-image/demo.png"
    rows = [
        ("Rust", "Rust Weekly Drops", "Hoodie skin", 60, local, "miner"),
        ("Rust", "Rust Weekly Drops", "Backpack skin", 120, cdn, "miner"),
        ("Rust", "Rust Weekly Drops", '=Formula test, "quoted"', 30, "", "kick"),
        ("Valorant", "Champions Watch Party", "Player card", 45, local, "miner"),
        ("Valorant", "Champions Watch Party", "Spray", 90, cdn, "kick"),
        ("Fortnite", "Summer Kickoff", "Glider", 180, local, "miner"),
        ("Fortnite", "Summer Kickoff", "Emote", 60, "", "miner"),
        ("Fortnite", "Winter Cup", "Pickaxe", 240, cdn, "kick"),
        ("Apex Legends", "Season Launch", "Weapon charm", 30, local, "miner"),
        ("Apex Legends", "Season Launch", "Banner frame", 60, "", "kick"),
        ("Counter-Strike 2", "Major Drops", "Sticker capsule", 120, cdn, "miner"),
        ("Counter-Strike 2", "Major Drops", "Graffiti box", 60, local, "miner"),
        ("Minecraft", "Creator Week", "Cape", 90, cdn, "kick"),
        ("Minecraft", "Creator Week", "Pet skin", 45, local, "miner"),
        ("Demo game", "Demo campaign", "Demo reward", 60, "", "miner"),
    ]
    now = datetime.now(UTC)
    claims = []
    for i, (game, campaign, reward, minutes, image, source) in enumerate(rows):
        entry = {
            "at": (now - timedelta(days=i * 3, hours=i)).isoformat(),
            "campaign": campaign,
            "reward": reward,
            "game": game,
            "minutes": minutes,
            "source": source,
        }
        if image:
            entry["image"] = image
        claims.append(entry)
    return claims


log = logging.getLogger("dev")


class FakeResponse:
    def __init__(self, status):
        self.status_code = status


class FakeDiscordSession:
    """Logs what would be posted; a URL ending in 404 answers 404 so the failing state shows."""

    async def post(self, url, json=None, timeout=None, **_):
        # "content" is a mention or the plain-text retry; a claim embed has no description.
        texts = [json["content"]] if "content" in json else []
        texts += [e.get("description") or e["title"] for e in json.get("embeds", [])]
        log.info("Discord (fake) would post: %s", " | ".join(texts))
        return FakeResponse(404 if url.endswith("404") else 204)

    async def close(self):
        pass


class FakeMiner:
    set_discord = Miner.set_discord  # same save and rollback rules as the real miner
    set_open_cases = Miner.set_open_cases
    set_session_check = Miner.set_session_check
    _change = Miner._change  # the three setters above save through it
    _say_signed_out = Miner._say_signed_out
    _save_settings = Miner._save_settings

    def __init__(self, directory, port):  # noqa: PLR0915
        self.settings = Settings()
        self.settings_path = directory / "settings.json"
        self.discord = DiscordNotifier(self.settings, FakeDiscordSession())
        self.discord.on_change = lambda: self.on_change()  # noqa: PLW0108 late binding: create_app replaces on_change
        self.sessions = SessionStore(directory / "session.json")
        # A made-up session: without one Settings says "Signed out" while the fake miner watches.
        self.sessions.save([{"name": "session_token", "domain": ".kick.com", "value": "made-up"}])
        self._at_risk_sent = {}
        self.session_checked_at, self.session_check = None, ""
        self.state, self.reason, self.path = "watching", "", "websocket"
        self.last_refresh = datetime.now(UTC) - timedelta(minutes=2)
        self.on_change = lambda: None
        self.settings_rev, self.followed_rev = 0, 0
        self.skipped = {}
        self.refused: set[str] = set()
        self.followed = {"streamer"}
        self.followed_live: dict[str, bool | None] = {}
        self.followed_loaded = True
        self.points = {  # invented balances: earning, flat; the other follows have none yet
            "streamer": {"balance": 1240, "start": 1190, "since": 0, "state": "earning"},
            "followed_pro": {"balance": 560, "start": 560, "since": 0, "state": "flat"},
        }
        self.claims = fake_history(port)
        campaigns = parse_campaigns(json.loads((FIXTURES / "campaigns.json").read_text()))
        apply_progress(campaigns, json.loads((FIXTURES / "progress.json").read_text()))
        self.campaigns = campaigns
        active = [c for c in campaigns if c.status == "active"]
        for days, campaign in enumerate(active, start=2):
            campaign.ends_at = datetime.now(UTC) + timedelta(days=days)
        # parse_campaigns does not read these two, so give the UI something to show.
        active[0].connect_url = "https://example.com/connect"
        active[0].category_image = "/static/favicon.svg"  # relative URL: the UI must not render it
        active[1].category_image = f"http://127.0.0.1:{port}/static/favicon.svg"
        reward = active[0].rewards[0]
        reward.progress = 0.4
        # Sponsors for the Inventory panel: the first campaign has a claim waiting.
        active[0].organization, active[0].link_url = (
            "Demo Studio",
            "https://example.com/connect",
        )
        active[1].organization, active[1].link_url = "Sponsor Co", "https://example.com/sponsor"
        # One link key per sponsor, so the link state is kept per organization.
        active[0].organization_id, active[1].organization_id = "dev-org-demo", "dev-org-sponsor"
        # The watched campaign cannot finish: 10 h of watching left, 4 h until it ends.
        reward.required_units = 1000
        active[0].rewards[1].required_units, active[0].rewards[1].claimed = 300, True
        active[1].rewards[0].progress = 0.25
        active[1].rewards[1].progress, active[1].rewards[1].claimed = 0.125, False
        # A third campaign that the miner skips, to show the skip reason and the Needs you filter.
        skipped = copy.deepcopy(active[1])
        skipped.id, skipped.name = "dev-skipped", "Skipped demo campaign"
        skipped.connect_url = ""
        skipped.rewards[0].claimed = True
        campaigns.append(skipped)
        self.skipped[skipped.id] = "no live channel"
        for campaign in active:
            campaign.starts_at = datetime.now(UTC) - timedelta(days=5)
        # A campaign that has not started yet, for the Upcoming filter.
        upcoming = copy.deepcopy(active[1])
        upcoming.id, upcoming.name = "dev-upcoming", "Upcoming demo campaign"
        upcoming.connect_url, upcoming.starts_at = "", datetime.now(UTC) + timedelta(days=3)
        upcoming.organization, upcoming.link_url = "Sponsor Co", "https://example.com/sponsor"
        upcoming.ends_at = datetime.now(UTC) + timedelta(days=10)
        for r in upcoming.rewards:
            r.progress, r.claimed = 0.0, False
        campaigns.append(upcoming)
        active[0].ends_at = datetime.now(UTC) + timedelta(hours=4)
        # More upcoming campaigns: one for Up next (2 h), one beyond the 7 day window.
        for suffix, delta in (("soon", timedelta(hours=2)), ("later", timedelta(days=12))):
            extra = copy.deepcopy(upcoming)
            extra.id, extra.name = f"dev-{suffix}", f"Upcoming demo ({suffix})"
            extra.starts_at, extra.ends_at = (
                datetime.now(UTC) + delta,
                datetime.now(UTC) + delta * 3,
            )
            extra.organization, extra.organization_id = "Demo Studio", "dev-org-demo"
            campaigns.append(extra)
        # An open campaign whose claim Kick refused, and an ended one that waits for a link.
        refused = copy.deepcopy(active[1])
        refused.id, refused.name = "dev-refused", "Refused demo campaign"
        refused.connect_url, refused.organization_id = "", "dev-org-refused"
        refused.ends_at = datetime.now(UTC) + timedelta(days=5)
        refused.rewards[0].progress, refused.rewards[0].claimed = 1.0, False
        campaigns.append(refused)
        self.refused.add(refused.id)
        waiting = copy.deepcopy(active[1])
        waiting.id, waiting.name, waiting.status = "dev-waiting", "Waiting demo campaign", "expired"
        waiting.connect_url, waiting.organization_id = "https://example.com/sponsor", "dev-org-wait"
        waiting.starts_at = datetime.now(UTC) - timedelta(days=12)
        waiting.ends_at = datetime.now(UTC) - timedelta(days=2)
        waiting.rewards[0].progress, waiting.rewards[0].claimed = 1.0, False
        campaigns.append(waiting)
        # A fourth open campaign so the queue has four rows.
        fourth = copy.deepcopy(active[1])
        fourth.id, fourth.name = "dev-fourth", "Fourth demo campaign"
        fourth.ends_at = datetime.now(UTC) + timedelta(days=6)
        campaigns.append(fourth)
        self.target = Target(
            active[0],
            reward,
            ChannelInfo(
                "streamer", 1, 1, True, [1], "Streamer", "Drops all day, ranked grind", 12345
            ),
        )

        # Eight channels with mixed flags: watching, followed, blocked, on cooldown, live unknown.
        local = "https://files.kick.com/images/user/demo/profile_image/conversion/demo-medium.webp"
        self.channels = [
            LiveChannel("streamer", 12345, "Drops all day, ranked grind", True, local),
            LiveChannel("followed_pro", 8210, "Pro scrims", True, local),
            LiveChannel("big_name", 6044, "Watch party", True),
            LiveChannel("blocked_one", 3100, "Giveaways", True),
            LiveChannel("offline_streamer", 900, "Just chatting", True),
            LiveChannel("quiet_one", None, "Viewer count hidden", True),
            LiveChannel("not_checked", None, "", None),
            LiveChannel("night_owl", 120, "Late session", True),
        ]
        self.channels_at = datetime.now(UTC) - timedelta(minutes=3)
        self.thumbnail = ""
        self.idle_channel = None
        self.daily_left, self.daily_case = 25, "Sunset Reward Case"
        self.followed.update({"followed_pro", "night_owl", "big_name"})
        # Kick's live flag per follow: live, offline, unknown
        self.followed_live = {"streamer": True, "followed_pro": True, "night_owl": False}
        self.settings.idle_channels = ["night_owl", "other_ranked"]  # the second is not followed
        self.settings.blocked_channels = ["blocked_one"]

    def ranking(self):
        s = self.settings
        ranking = ranked(
            self.campaigns,
            set(s.disabled_campaigns),
            datetime.now(UTC),
            set(s.preferred_campaigns),
            [g["id"] for g in s.game_order],
            s.unlisted,
            {n.lower() for n in s.ignored_rewards},
            order=s.mining_order,
            current=self.target.campaign.id,
            blocked=set(s.blocked_channels),
            refused=frozenset(self.refused),
        )
        # The fake data never runs short of time: mark the second row urgent and the third at risk.
        ids = [c.id for c in ranking.order]
        urgent, at_risk = frozenset(ids[1:2]), {i: AtRisk("Demo reward", ids[0]) for i in ids[2:3]}
        return replace(ranking, urgent=urgent, at_risk=at_risk)

    def cooldowns(self):
        return [("offline_streamer", 420)]

    def daily_minutes(self):
        return self.daily_left

    def case_rows(self):
        ends = "2026-12-31T00:00:00Z"
        return [
            {"name": "Sunset Reward Case", "status": "in_progress", "recurrence": "daily"}
            | {"progress": 155, "threshold": 180, "ends_at": ends, "counted": True},
            {"name": "Watch 10 hours", "status": "in_progress", "recurrence": "one_off"}
            | {"progress": 120, "threshold": 600, "ends_at": "", "counted": False},
        ]

    def stall_status(self):
        return (240.0, 600.0)

    def set_enabled(self, campaign_id, enabled):
        disabled = set(self.settings.disabled_campaigns)
        disabled.discard(campaign_id) if enabled else disabled.add(campaign_id)
        self.settings.disabled_campaigns = sorted(disabled)
        self.on_change()

    def set_channel(self, campaign_id, slug):
        self.settings.channel_overrides = {
            **{k: v for k, v in self.settings.channel_overrides.items() if k != campaign_id},
            **({campaign_id: slug} if slug else {}),
        }
        self.on_change()

    def set_preferred(self, campaign_id, preferred):
        starred = set(self.settings.preferred_campaigns)
        starred.add(campaign_id) if preferred else starred.discard(campaign_id)
        self.settings.preferred_campaigns = sorted(starred)
        self.on_change()

    async def accept_cookies(self, cookies):
        self.sessions.save(cookies)
        self.on_change()

    def set_mining(self, game_order, unlisted, order, mine_unlinked):
        s = self.settings
        s.game_order, s.unlisted, s.mining_order, s.mine_unlinked = (
            game_order,
            unlisted,
            order,
            mine_unlinked,
        )
        self.on_change()

    def set_blocked(self, channels):
        self.settings.blocked_channels = channels
        self.on_change()

    def set_idle_watch(self, enabled):
        self.settings.idle_watch = enabled
        self.on_change()

    def set_idle_channels(self, channels):
        self.settings.idle_channels = channels
        self.on_change()

    def set_ignored(self, rewards):
        self.settings.ignored_rewards = rewards
        self.on_change()

    def _resume(self):
        if self.settings.paused_until and datetime.fromisoformat(
            self.settings.paused_until
        ) <= datetime.now(UTC):
            self.settings.paused_until, self.state = "", "watching"
            self.on_change()

    def pause(self, until):
        self.settings.paused_until, self.state = until.isoformat(), "paused"
        delay = (until - datetime.now(UTC)).total_seconds()
        asyncio.get_running_loop().call_later(delay + 0.1, self._resume)
        self.on_change()

    def reload(self):
        wait = 30 - (datetime.now(UTC) - self.last_refresh).total_seconds()
        if wait > 0:
            return int(wait) + 1

        def done():
            self.last_refresh = datetime.now(UTC)
            self.on_change()

        asyncio.get_running_loop().call_later(1, done)
        return 0

    def start(self):
        self.settings.mining_enabled, self.settings.paused_until = True, ""
        self.state = "watching"
        self.on_change()

    def stop(self):
        self.settings.mining_enabled, self.settings.paused_until = False, ""
        self.state = "stopped"
        self.on_change()

    async def logout(self):
        self.sessions.clear()
        self.state = "needs_login"
        self.on_change()


class FakeLogin:
    def __init__(self):
        self.state, self.error, self.attempt, self.desktop = "idle", None, 0, None
        self.on_change = lambda: None

    def status(self):
        return {"state": self.state, "error": self.error, "attempt": self.attempt}

    def request_login(self):
        pass

    async def finish(self):
        self.state = "verifying"
        self.on_change()

    async def retry(self):
        self.state = "starting"
        self.on_change()

    async def cancel(self):
        pass


def with_login_switch(app, miner, login):
    """Let ?login=sign_in|idle on a page request switch the fake sign-in state."""

    async def wrapped(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/":
            wanted = parse_qs(scope["query_string"].decode()).get("login", [""])[0]
            if wanted:
                login.state = wanted
                login.attempt += 1
                miner.state = "needs_login" if wanted != "idle" else "watching"
                miner.on_change()
        await app(scope, receive, send)

    return wrapped


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--password", help="turn dashboard protection on with this password")
    parser.add_argument("--port", type=int, default=8081, help="default: %(default)s")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)  # shows what FakeDiscordSession logs
    logs = LogBuffer()
    logs.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    for level, line in (
        (logging.INFO, "Refreshed 4 campaigns"),
        (logging.INFO, "Watching streamer via websocket"),
        (logging.INFO, "Progress 30 / 60 min"),
        (logging.WARNING, "Channel offline_streamer went offline, skipping it for 10 min"),
        (logging.ERROR, "Claim failed for Demo reward"),
        (logging.INFO, "Authorization: Bearer devSecretBearer1234 sent"),
    ):
        logs.emit(logging.LogRecord("dev", level, "", 0, line, None, None))
    # After its shutdown uvicorn repeats a SIGTERM, which would skip the cleanup of the directory.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit())
    with tempfile.TemporaryDirectory(prefix="kdm-dev-") as name:
        directory = Path(name)
        auth = WebAuth(directory / "web_auth.json")
        if args.password:
            auth.save(WebAuth.hash_password(args.password), {})
        miner, login = FakeMiner(directory, args.port), FakeLogin()
        app = with_login_switch(create_app(miner, login, auth, logs), miner, login)
        uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
