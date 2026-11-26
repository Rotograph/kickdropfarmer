import logging
from collections import deque
from datetime import UTC, datetime

from src.auth.session import session_expires
from src.selection import can_finish, finish_info, next_reward, override_usable
from src.web import auth as auth_module
from src.web.diagnostics import redact_log


CHANNELS_SHOWN = 24
QUEUE_SHOWN = 10


class LogBuffer(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: deque[str] = deque(maxlen=200)
        self.on_change = lambda: None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            # The dashboard log is readable without a password, so secrets never enter it.
            self.lines.append(redact_log(self.format(record)))
            self.on_change()
        except Exception:
            self.handleError(record)

    def clear(self) -> None:
        self.lines.clear()
        self.on_change()


def _iso(value):
    return value.isoformat() if value else None


def snapshot(miner, login, logs: LogBuffer, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    disabled = set(miner.settings.disabled_campaigns)
    preferred = set(miner.settings.preferred_campaigns)
    overrides = miner.settings.channel_overrides
    target = miner.target
    stall = miner.stall_status()
    ignored = {n.lower() for n in miner.settings.ignored_rewards}
    blocked = {b.lower() for b in miner.settings.blocked_channels}
    followed = {f.lower() for f in miner.followed}
    cooldowns = miner.cooldowns()
    cooling = {slug.lower() for slug, _ in cooldowns}
    watching = target.channel.slug.lower() if target else ""
    picked = overrides.get(target.campaign.id, "").lower() if target else ""
    # "unused": a pick is stored but the pick fell back (offline, blocked, off the list, cooldown).
    channel_mode = "auto" if not picked else "pick" if picked == watching else "unused"
    shown = miner.channels[:CHANNELS_SHOWN]
    watched = next((c for c in miner.channels if c.slug.lower() == watching), None)
    if watched is not None and watched not in shown:
        shown = [*shown[:-1], watched]  # the cap never drops the watched row
    # The list's and the livestream route's images.kick.com thumbnails load; the channel API's
    # stream.kick.com one answers 403 or is null, so it comes last.
    thumbnail = ""
    if target is not None:
        thumbnail = (
            next((c.thumbnail for c in miner.channels if c.slug.lower() == watching), "")
            or miner.thumbnail
            or target.channel.thumbnail
        )
    claim = miner.claims[0] if miner.claims else None
    return {
        "miner": {
            "state": miner.state,
            "reason": miner.reason,
            "path": miner.path,
            "last_refresh": _iso(miner.last_refresh),
            "mining_enabled": miner.settings.mining_enabled,
            "game_order": miner.settings.game_order,
            "unlisted": miner.settings.unlisted,
            "open_cases": miner.settings.open_cases,
            "session_check": miner.settings.session_check,
            "blocked_channels": miner.settings.blocked_channels,
            "idle_watch": miner.settings.idle_watch,
            "idle_channels": miner.settings.idle_channels,
            "idle_channel": miner.idle_channel.slug if miner.idle_channel is not None else "",
            "daily_left": miner.daily_minutes(),
            "ignored_rewards": miner.settings.ignored_rewards,
            "paused_until": miner.settings.paused_until,
        },
        "target": None
        if target is None
        else {
            "channel": target.channel.slug,
            "channel_name": target.channel.name,
            "title": target.channel.title,
            "viewers": target.channel.viewers,
            "thumbnail": thumbnail,
            "followed": target.channel.slug.lower() in followed,
            "campaign_id": target.campaign.id,
            "campaign": target.campaign.name,
            "reward": target.reward.name,
            "minutes": target.reward.minutes,
            "required": target.reward.required_units,
            "ends_at": _iso(target.campaign.ends_at),
            "no_progress_seconds": round(stall[0]) if stall else 0,
            "stall_window": round(stall[1]) if stall else 0,
        },
        "channels": [
            {
                "slug": c.slug,
                "viewers": c.viewers,
                "title": c.title,
                "live": c.live,
                "watching": c.slug.lower() == watching,
                "followed": c.slug.lower() in followed,
                "blocked": c.slug.lower() in blocked,
                "cooling": c.slug.lower() in cooling,
                "override": bool(picked) and c.slug.lower() == picked,
            }
            for c in shown
        ],
        "channels_at": _iso(miner.channels_at),
        "channel_mode": channel_mode,
        "queue": [
            {
                "id": c.id,
                "name": c.name,
                "game": c.category_name,
                "reward": reward.name,
                "minutes": reward.minutes,
                "required": reward.required_units,
                "can_finish": can_finish(c, now, ignored),
                "watching": target is not None and target.campaign.id == c.id,
            }
            for c in miner.queue()[:QUEUE_SHOWN]
            for reward in [next_reward(c, ignored)]
        ],
        "last_claim": None
        if claim is None
        else {"reward": claim["reward"], "campaign": claim["campaign"], "at": claim["at"]},
        "version": auth_module.VERSION,
        "followed": {"loaded": miner.followed_loaded, "count": len(miner.followed)},
        "cooldowns": [{"slug": s, "seconds_left": n} for s, n in cooldowns],
        "claims_count": len(miner.claims),
        "claims_latest": miner.claims[0]["at"] if miner.claims else "",
        "campaigns": [
            {
                "id": c.id,
                "name": c.name,
                "game_id": c.category_id,
                "game": c.category_name,
                "game_image": c.category_image,
                "status": c.status,
                "starts_at": _iso(c.starts_at),
                "ends_at": _iso(c.ends_at),
                "enabled": c.id not in disabled,
                "preferred": c.id in preferred,
                "channel_override": overrides.get(c.id, ""),
                "override_usable": not overrides.get(c.id)
                or (
                    overrides[c.id] not in miner.settings.blocked_channels
                    and override_usable(c, overrides[c.id])
                ),
                "connect_url": c.connect_url,
                "link_url": c.link_url,
                "organization": c.organization,
                "finish": finish,
                "can_finish": can_finish(c, now, ignored),
                "will_finish": (finish or {}).get("will_finish"),
                "skip_reason": ""
                if target is not None and target.campaign.id == c.id
                else miner.skipped.get(c.id, ""),
                "rewards": [
                    {
                        "id": r.id,
                        "name": r.name,
                        "image_url": r.image_url,
                        "minutes": r.minutes,
                        "required": r.required_units,
                        "claimed": r.claimed,
                    }
                    for r in c.rewards
                ],
            }
            for c in miner.campaigns
            for finish in [finish_info(c, now, ignored)]
        ],
        "discord": miner.discord.status(),
        "session": {
            "expires": _iso(session_expires(miner.sessions.cookies or [])),
            "checked": _iso(miner.session_checked_at),
            "check": miner.session_check,
        },
        "login": login.status(),
        "logs": list(logs.lines),
    }
