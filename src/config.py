import json
import logging
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path

from src.discord import EVENTS, valid_mention, valid_url


DATA_DIR = Path(os.environ.get("KDM_DATA_DIR", "data"))
BROWSER_DIR = Path(os.environ.get("KDM_BROWSER_DIR", "browser"))
LOG_DIR = Path(os.environ.get("KDM_LOG_DIR", "logs"))

log = logging.getLogger(__name__)


def write_json(path: Path, data, **dump_args) -> None:
    """Replace path with the JSON of data: a 0600 temp file in the same folder, fsynced, then
    renamed, so a crash or a full disk leaves the old file whole."""
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, allow_nan=False, **dump_args)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


MAX_GAMES = 200
MAX_GAME_ID = 2**53 - 1  # a JSON number the dashboard keeps exact
MAX_PAUSE = timedelta(days=7)
MAX_GAME_NAME = 100
MAX_LISTED = 200  # blocked channels, ignored rewards and channel overrides
MAX_IDLE = 50  # ranked idle watch channels
MAX_REWARD_NAME = 100
MAX_LINKS = 200  # link_state entries
LINK_STATES = ("linked", "unlinked", "owner_unlinked")
SLUG = re.compile(r"[a-z0-9_-]{1,50}")


def _clean_slug(item) -> str | None:
    slug = item.strip().lower() if isinstance(item, str) else ""
    return slug if SLUG.fullmatch(slug) else None


# The slug must follow a "/" after the host; "kick.com#x" and "kick.com?x" have no path.
KICK_LINK = re.compile(r"(?:https?://)?(?:www\.)?kick\.com(?:/(?P<path>[^?#]*))?(?:[?#].*)?", re.I)
# First path segments that are Kick pages, not channels.
KICK_ROUTES = (
    "categories",
    "category",
    "video",
    "videos",
    "clips",
    "search",
    "following",
    "browse",
    "dashboard",
    "settings",
)


def parse_channel(text: str) -> str | None:
    """A bare slug or a kick.com link (optional scheme, www, path, query, fragment) to a slug."""
    text = text.strip()
    link = KICK_LINK.fullmatch(text)
    if not link:
        return _clean_slug(text)
    parts = [p for p in (link["path"] or "").split("/") if p]
    if parts[:1] == ["popout"]:  # popout/<name>/chat
        parts = parts[1:]
    if not parts or parts[0].lower() in KICK_ROUTES:
        return None
    return _clean_slug(parts[0])


def _put_capped(items: dict[str, str], key: str, value: str, limit: int, field_name: str) -> None:
    """Set an entry; a new key past `limit` evicts the oldest entry (insertion order)."""
    is_new = key not in items
    items[key] = value
    if is_new and len(items) > limit:
        del items[next(iter(items))]
        log.warning("%s is full, dropping the oldest entry", field_name)


def put_link_state(states: dict[str, str], key: str, value: str) -> None:
    _put_capped(states, key, value, MAX_LINKS, "link_state")


def put_override(overrides: dict[str, str], campaign_id: str, slug: str) -> None:
    """Pin a campaign's channel. The oldest pin goes first, also after a restart: the file is
    sorted by campaign id, and Kick's ids (ULIDs) sort by age."""
    _put_capped(overrides, campaign_id, slug, MAX_LISTED, "channel_overrides")


def _clean_reward(item) -> str | None:
    name = item.strip() if isinstance(item, str) else ""
    return name if 0 < len(name) <= MAX_REWARD_NAME else None


@dataclass
class Settings:
    disabled_campaigns: list[str] = field(default_factory=list)
    preferred_campaigns: list[str] = field(default_factory=list)
    mining_enabled: bool = True
    game_order: list[dict] = field(default_factory=list)  # [{"id": category id, "name": str}]
    paused_until: str = ""  # ISO 8601 with offset; "" when not paused
    unlisted: str = "mine"  # games missing from game_order: "mine" (after the list) or "skip"
    discord_url: str = field(
        default="", repr=False
    )  # a secret: never log it, snapshot it or export it
    discord_events: dict = field(default_factory=lambda: dict(EVENTS))
    discord_mention: str = (
        ""  # a user id, or & and a role id; pinged for signed_out, needs_link, at_risk
    )

    blocked_channels: list[str] = field(default_factory=list)  # lowercased Kick slugs
    ignored_rewards: list[str] = field(default_factory=list)  # reward names, matched ignoring case
    channel_overrides: dict[str, str] = field(default_factory=dict)  # campaign id -> Kick slug
    open_cases: bool = True  # open the daily reward and other claimable cases after a refresh
    session_check: bool = True  # renew the profile's session from the stored one once a day
    idle_watch: bool = True  # with nothing to mine, watch a live channel from idle_channels
    idle_channels: list[str] = field(default_factory=list)  # lowercased Kick slugs, in order
    # link_key (organization id or "campaign:<id>") -> linked, unlinked or owner_unlinked; absent = unknown
    link_state: dict[str, str] = field(default_factory=dict)
    mine_unlinked: bool = False  # also mine sponsors known to be unlinked
    mining_order: str = "priority"  # "priority" or "ending_soonest"

    def __post_init__(self):  # noqa: C901
        # Hand-edited or older files: keep what is usable instead of refusing to start.
        # Warnings name the field only; a damaged value may hold anything.
        if not isinstance(self.mining_enabled, bool):
            log.warning("Ignoring invalid mining_enabled in settings.json")
            self.mining_enabled = False  # fail closed: a damaged value must not start mining
        if not isinstance(self.open_cases, bool):
            log.warning("Ignoring invalid open_cases in settings.json")
            self.open_cases = False  # fail closed: opening a case cannot be undone
        if not isinstance(self.session_check, bool):
            log.warning("Ignoring invalid session_check in settings.json")
            self.session_check = False  # fail closed: no Chromium start on a damaged value
        if not isinstance(self.idle_watch, bool):
            log.warning("Ignoring invalid idle_watch in settings.json")
            self.idle_watch = False
        if not isinstance(self.mine_unlinked, bool):
            log.warning("Ignoring invalid mine_unlinked in settings.json")
            self.mine_unlinked = False  # fail closed: a damaged value must not mine unlinked
        for name in ("disabled_campaigns", "preferred_campaigns"):
            value = getattr(self, name)
            if not isinstance(value, list):
                log.warning("Ignoring invalid %s in settings.json", name)
                setattr(self, name, [])
            elif not all(isinstance(v, str) for v in value):
                log.warning("Ignoring invalid %s in settings.json", name)
                setattr(self, name, [v for v in value if isinstance(v, str)])
        self.game_order = self._clean_order(self.game_order)
        self.paused_until = self._clean_pause(self.paused_until)
        mode = self.unlisted.strip().lower() if isinstance(self.unlisted, str) else None
        if mode not in ("mine", "skip"):
            log.warning("Ignoring invalid unlisted in settings.json")
            mode = "mine"
        self.unlisted = mode
        if self.mining_order not in ("priority", "ending_soonest"):
            log.warning("Ignoring invalid mining_order in settings.json")
            self.mining_order = "priority"
        for name, valid in (("discord_url", valid_url), ("discord_mention", valid_mention)):
            value = getattr(self, name)
            setattr(self, name, (valid(value) if value else "") or "")
            if value and not getattr(self, name):  # the value stays out of the log
                log.warning("Ignoring invalid %s in settings.json", name)
        stored = self.discord_events if isinstance(self.discord_events, dict) else {}
        self.discord_events = {
            k: stored[k] if isinstance(stored.get(k), bool) else default
            for k, default in EVENTS.items()
        }

        self.blocked_channels = self._clean_names(
            self.blocked_channels, "blocked_channels", _clean_slug
        )
        self.ignored_rewards = self._clean_names(
            self.ignored_rewards, "ignored_rewards", _clean_reward
        )
        self.idle_channels = self._clean_names(
            self.idle_channels, "idle_channels", _clean_slug, MAX_IDLE
        )
        self.channel_overrides = self._clean_overrides(self.channel_overrides)
        self.link_state = self._clean_links(self.link_state)

    @staticmethod
    def _clean_links(raw) -> dict[str, str]:
        items: dict[str, str] = {}
        valid = 0
        for key, value in raw.items() if isinstance(raw, dict) else []:
            if isinstance(key, str) and 0 < len(key) <= 100 and value in LINK_STATES:
                put_link_state(items, key, value)
                valid += 1
        if raw and valid < (len(raw) if isinstance(raw, dict) else 1):
            log.warning("Ignoring invalid link_state entries in settings.json")
        return items

    @staticmethod
    def _clean_overrides(raw) -> dict[str, str]:
        items = {}
        for key, value in raw.items() if isinstance(raw, dict) else []:
            slug = _clean_slug(value)
            if isinstance(key, str) and 0 < len(key) <= 100 and slug is not None:
                items[key] = slug
        if len(items) > MAX_LISTED or (
            raw and len(items) < (len(raw) if isinstance(raw, dict) else 1)
        ):
            log.warning("Ignoring invalid channel_overrides entries in settings.json")
        return dict(list(items.items())[-MAX_LISTED:])  # the newest, as put_override keeps

    @staticmethod
    def _clean_names(raw, name: str, clean, limit: int = MAX_LISTED) -> list[str]:
        seen, items = set(), []
        for item in raw if isinstance(raw, list) else []:
            item = clean(item)
            if item is not None and item.lower() not in seen:
                seen.add(item.lower())
                items.append(item)
        if len(items) > limit or (raw and len(items) < (len(raw) if isinstance(raw, list) else 1)):
            log.warning("Ignoring invalid %s entries in settings.json", name)
        return items[:limit]

    @staticmethod
    def _clean_order(raw) -> list[dict]:
        seen, items = set(), []
        for item in raw if isinstance(raw, list) else []:
            gid = item.get("id") if isinstance(item, dict) else None
            if isinstance(gid, str) and gid.isascii() and gid.isdigit():
                gid = int(gid)
            name = item.get("name") if isinstance(item, dict) else None
            if (
                isinstance(gid, int)
                and not isinstance(gid, bool)
                and 0 <= gid <= MAX_GAME_ID
                and gid not in seen
                and isinstance(name, str)
                and name.strip()
            ):
                seen.add(gid)
                items.append({"id": gid, "name": name.strip()[:MAX_GAME_NAME]})
        if len(items) > MAX_GAMES or (
            raw and len(items) < (len(raw) if isinstance(raw, list) else 1)
        ):
            log.warning("Ignoring invalid game_order entries in settings.json")
        return items[:MAX_GAMES]

    @staticmethod
    def _clean_pause(raw) -> str:
        if raw == "":
            return ""
        try:
            until = datetime.fromisoformat(raw)
            if until.tzinfo is None:
                raise ValueError("no offset")
            if until.astimezone(UTC) > datetime.now(UTC) + MAX_PAUSE:
                raise ValueError("too far ahead")
        except (TypeError, ValueError, OverflowError):
            log.warning("Ignoring invalid paused_until in settings.json")
            return ""
        return raw

    @classmethod
    def load(cls, path: Path) -> "Settings":
        if not path.exists():
            return cls()
        # A damaged file must stop startup rather than silently reset the user's choices.
        data = json.loads(path.read_text(encoding="utf-8"))
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, asdict(self), indent=2, sort_keys=True)
