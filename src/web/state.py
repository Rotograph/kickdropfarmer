import inspect
import logging
from collections import deque
from datetime import UTC, datetime

from src.auth.session import session_expires
from src.selection import (
    can_finish,
    finish_info,
    link_key,
    needs,
    next_reward,
    override_usable,
    points_key,
    skip_code,
)
from src.web import auth as auth_module
from src.web.diagnostics import redact_log


CHANNELS_SHOWN = 24
MAX_LOG_LINE = 4096
# Reasons ranked() decides now; miner.skipped, refreshed at the next pick, may be older.
RANKED_CODES = {
    "game_not_listed",
    "channels_blocked",
    "rewards_ignored",
    "link",
    "refused",
    "uncredited",
}


class LogBuffer(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: deque[str] = deque(maxlen=200)
        self.fresh: deque[str] = deque(maxlen=200)  # added since the last push to the browsers
        self.on_change = lambda: None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            # The dashboard log is readable without a password, so secrets never enter it.
            # Cut after redacting: the first half of a secret is too short for the rules.
            line = redact_log(self.format(record))[:MAX_LOG_LINE]
            self.lines.append(line)
            self.fresh.append(line)
            self.on_change()
        except Exception:
            self.handleError(record)

    def clear(self) -> None:
        self.lines.clear()
        self.fresh.clear()
        self.on_change()


def _iso(value):
    return value.isoformat() if value else None


def followed_rows(miner) -> dict:
    """The ranked idle list, then follows not on it (blocked ones left out), from what the
    miner already holds. `live` is Kick's flag from the last refresh, None when unknown."""
    s = miner.settings

    def row(slug):
        found = miner.points.get(slug.lower())
        return {
            "slug": slug,
            "live": miner.followed_live.get(slug.lower()),
            "points": found and {"balance": found["balance"], "state": found["state"]},
        }

    ranked, blocked = set(s.idle_channels), set(s.blocked_channels)
    follows = sorted(miner.followed, key=lambda f: points_key(miner.points, f))
    return {
        "ranked": [row(c) for c in s.idle_channels],
        "unranked": [
            row(c) for c in follows if c.lower() not in ranked and c.lower() not in blocked
        ],
    }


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
    # stream.kick.com one answers 403 and is blocked by Chrome, so it is not used.
    thumbnail = ""
    if target is not None:
        thumbnail = (watched.thumbnail if watched else "") or miner.thumbnail
    # A Kick import is dated at first sight, not at its claim.
    claim = next((c for c in miner.claims if c.get("source") != "kick"), None)
    # The same clock for the whole snapshot, once the miner takes it.
    takes_now = "now" in inspect.signature(miner.ranking).parameters
    ranking = miner.ranking(now=now) if takes_now else miner.ranking()
    # Balance of the watched (mining or idle) channel; None until one was parsed.
    channel = target.channel if target else miner.idle_channel
    order_ids = {c.id for c in ranking.order}
    names = {c.id: c.name for c in ranking.order}

    def skip_reason(c) -> str:
        if target is not None and target.campaign.id == c.id:
            return ""
        if c.id in ranking.skipped:
            return ranking.skipped[c.id]
        old = miner.skipped.get(c.id, "")
        return old if c.id in order_ids and skip_code(old) not in RANKED_CODES else ""

    balance = miner.points.get(channel.slug.lower()) if channel else None
    return {
        "miner": {
            # Between two watches (the stream ended, a renewal) the state is still "watching".
            "state": "refreshing" if miner.state == "watching" and target is None else miner.state,
            "reason": miner.reason,
            "path": miner.path,
            "last_refresh": _iso(miner.last_refresh),
            "mining_enabled": miner.settings.mining_enabled,
            "game_order": miner.settings.game_order,
            "unlisted": miner.settings.unlisted,
            "mining_order": miner.settings.mining_order,
            "mine_unlinked": miner.settings.mine_unlinked,
            "open_cases": miner.settings.open_cases,
            "session_check": miner.settings.session_check,
            "blocked_channels": miner.settings.blocked_channels,
            "idle_watch": miner.settings.idle_watch,
            "idle_channels": miner.settings.idle_channels,
            "idle_channel": miner.idle_channel.slug if miner.idle_channel is not None else "",
            "daily_left": (left := miner.daily_minutes()),
            "daily_case": miner.daily_case if left else "",
            "ignored_rewards": miner.settings.ignored_rewards,
            "paused_until": miner.settings.paused_until,
            "settings_rev": getattr(miner, "settings_rev", 0),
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
        "points": balance
        and {
            "channel": channel.slug,
            "balance": balance["balance"],
            "gain": balance["balance"] - balance["start"],
            "state": balance["state"],
        },
        "channels": [
            {
                "slug": c.slug,
                "viewers": c.viewers,
                "title": c.title,
                "live": c.live,
                "watching": slug == watching,
                "followed": slug in followed,
                "blocked": slug in blocked,
                "cooling": slug in cooling,
                "override": bool(picked) and slug == picked,
            }
            for c in shown
            for slug in [c.slug.lower()]
        ],
        "cases": miner.case_rows(),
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
                "urgent": c.id in ranking.urgent,
                "at_risk": c.id in ranking.at_risk,
                "reach": ranking.at_risk[c.id].reach if c.id in ranking.at_risk else None,
                "blocker": names.get(ranking.at_risk[c.id].blocker, "")
                if c.id in ranking.at_risk
                else "",
            }
            for c in ranking.order
            for reward in [next_reward(c, ignored)]
        ],
        "last_claim": None
        if claim is None
        else {"reward": claim["reward"], "campaign": claim["campaign"], "at": claim["at"]},
        "version": auth_module.VERSION,
        "followed": {
            "loaded": miner.followed_loaded,
            "count": len(miner.followed),
            "rev": getattr(miner, "followed_rev", 0),
        },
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
                or (overrides[c.id] not in blocked and override_usable(c, overrides[c.id])),
                "connect_url": c.connect_url,
                "link_url": c.link_url,
                "organization": c.organization,
                "link_state": miner.settings.link_state.get(key),
                "finish": finish,
                "can_finish": can_finish(c, now, ignored),
                "skip_reason": reason,
                "skip_code": skip_code(reason),
                "needs": needs(
                    c,
                    now,
                    ranking.skipped.get(c.id, ""),
                    disabled=disabled,
                    refused=miner.refused,
                    ignored=ignored,
                ),
                "sponsor": key,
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
            for key in [link_key(c)]
            for finish in [finish_info(c, now, ignored)]
            for reason in [skip_reason(c)]
        ],
        "discord": miner.discord.status(),
        "session": {
            "signed_in": miner.sessions.present,
            "expires": _iso(session_expires(miner.sessions.cookies or [])),
            "checked": _iso(miner.session_checked_at),
            "check": miner.session_check,
        },
        "login": login.status(),
        "logs": list(logs.lines),
    }
