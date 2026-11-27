import json
import platform
import re
import sys
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import UTC, datetime
from urllib.parse import quote

from src.web import auth as auth_module


# Only these settings keys are ever exported; a new key (a webhook URL, say) stays out until added here.
SETTINGS_KEYS = (
    "mining_enabled",
    "paused_until",
    "unlisted",
    "game_order",
    "disabled_campaigns",
    "preferred_campaigns",
    "blocked_channels",
    "ignored_rewards",
    "channel_overrides",
    "mining_order",
    "mine_unlinked",
    "open_cases",
    "session_check",
    "idle_watch",
    "idle_channels",
)
PLATFORM = platform.platform()
LOG_LINES = 200
MAX_BYTES = 2 * 1024 * 1024
MASK = "[redacted]"

# Cookie header or assignment, masked from the header to the end of the line its value starts
# on, and only when a name=value pair or a 24+ character value follows on that line.
COOKIE_HEAD = re.compile(r"(?i)\b(?:set-)?cookie[\"']?\s*[:=]\s*")
COOKIE_PAIR = re.compile(r"\w(?==\S)")  # the last name character of a name=value pair
COOKIE_LONG = re.compile(r"[A-Za-z0-9+_=]{24,}")
# Keeps the text before the match (group "keep"). The atomic group stops a failed match from
# being retried at a later occurrence in the same run of non-spaces, which sees only a suffix of
# the same text and cannot match either; that keeps it linear.
DISCORD = re.compile(r"(?i)(?<!\S)(?>(?P<keep>\S*?)discord(?:app)?\.com/api/)\S*webhooks/\S+")
SECRET_SHAPES = [
    re.compile(r"(?i)authorization[\"']?\s*[:=]\s*[\"']?(?:\w+\s+)?[^\s\"',;]+"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=|-]{16,}"),
    # Also the Playwright cookie dict ('session_token', 'value': '...') and escaped JSON (\"session_token\": \"...).
    re.compile(
        r"(?i)session_token\\?[\"']?(?:\s*,\s*\\?[\"']value\\?[\"'])?\s*[:=,]\s*(?:\\?[\"'])?[^\s\"',;\\]+"
    ),
]
# The dashboard log, readable without a password: the specific rules above, then these two and
# every long run with a digit except a Kick id, merged (see redact_log).
LOG_REDACTIONS = [
    re.compile(r"(?i)token(?:[\"']?\s*=\s*|[\"']\s*:\s*)[\"']?[^\s\"',;&]+"),
    re.compile(r"\b\d+\|[A-Za-z0-9]{8,}"),  # a whole session token (TOKEN_FORMAT in app.py)
]
# 24+ characters of base64, base64url or hex. One pass; the callback checks the digit.
LONG_RUN = re.compile(r"[A-Za-z0-9+/_=-]{24,}")
LOG_RUN = re.compile(r"[A-Za-z0-9+/_=|-]{24,}")  # "|" too: a whole session token is one run
# Kick ids are 26-character Crockford ULIDs (every id in tests/fixtures/campaigns.json).
KICK_ID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
# The quoted path of a Python traceback frame (log_crash writes them): long runs inside stay readable.
FRAME_PATH = re.compile(r'File "([/<][^"\n]*(?:\.py|>))", line \d')


def _hides(run: str, keep_ids: bool) -> bool:
    return any(c.isdigit() for c in run) and not (keep_ids and KICK_ID.fullmatch(run))


def _long_run_spans(line: str, keep_ids: bool, run: re.Pattern) -> list[tuple[int, int]]:
    # Sorted and disjoint. Most lines hold no traceback frame.
    frames = [m.span(1) for m in FRAME_PATH.finditer(line)] if 'File "' in line else []
    starts = [start for start, _ in frames]

    def in_frame(start: int, end: int) -> bool:
        i = bisect_right(starts, start) - 1
        return i >= 0 and end <= frames[i][1]

    return [
        m.span()
        for m in run.finditer(line)
        if _hides(m.group(), keep_ids) and not in_frame(*m.span())
    ]


def _mask_spans(line: str, spans: list[tuple[int, int]]) -> str:
    """Replace each span with MASK; overlapping or touching spans become one."""
    if not spans:
        return line
    out, done = [], 0
    for start, end in sorted(spans):
        if start > done or not out:
            out += [line[done:start], MASK]
        done = max(done, end)
    return "".join([*out, line[done:]])


def _mask_long_runs(line: str, keep_ids: bool) -> str:
    return _mask_spans(line, _long_run_spans(line, keep_ids, LONG_RUN))


def _mask_cookies(text: str) -> str:
    """The result of one regex with a lookahead per header, in linear time.

    That regex rescanned the rest of the line at every header that failed. A value found at or
    after the header's end qualifies it, so it is enough to know, per line, the latest position
    a value can still start from."""
    # Outside ASCII the rules also read a dotted capital or dotless i as "i"; lower() does not.
    if text.isascii() and "cookie" not in text.lower():
        return text
    newlines = [m.start() for m in re.finditer("\n", text)] if "\n" in text else []

    def line_end(pos: int) -> int:
        i = bisect_left(newlines, pos)
        return newlines[i] if i < len(newlines) else len(text)

    latest: dict[int, int] = {}  # line end: latest header end that still has a value after it
    # Two passes: a long run would hide the "=" of a name=value pair inside it.
    for pattern, back in ((COOKIE_PAIR, 1), (COOKIE_LONG, 24)):
        for m in pattern.finditer(text):
            end = line_end(m.start())
            latest[end] = max(latest.get(end, -1), m.end() - back)
    out, done = [], 0
    for m in COOKIE_HEAD.finditer(text):
        end = line_end(m.end())
        if m.start() >= done and m.end() <= latest.get(end, -1):
            out += [text[done : m.start()], MASK]
            done = end
    return "".join([*out, text[done:]])


def _redact(line: str) -> str:
    line = _mask_cookies(line)
    for pattern in SECRET_SHAPES:
        line = pattern.sub(MASK, line)
    return DISCORD.sub(rf"\g<keep>{MASK}", line)


def redact(line: str) -> str:
    """For the diagnostics download: every long run with a digit, Kick ids included."""
    return _mask_long_runs(_redact(line), keep_ids=False)


def redact_log(line: str) -> str:
    """For the dashboard log: Kick ids stay readable, so a claim error can be followed."""
    line = _redact(line)
    # Both rule kinds match the same text and their spans are merged: masking with either one
    # first cuts the other's match short and leaves the rest of a secret readable.
    spans = [m.span() for pattern in LOG_REDACTIONS for m in pattern.finditer(line)]
    return _mask_spans(line, spans + _long_run_spans(line, True, LOG_RUN))


def diagnostics(miner, logs) -> str:
    token = miner.sessions.token()
    target = miner.target
    data = {
        "version": auth_module.VERSION,
        "python": sys.version.split()[0],
        "platform": PLATFORM,
        "settings": {k: getattr(miner.settings, k) for k in SETTINGS_KEYS},
        "miner": {
            "state": miner.state,
            "mining_enabled": miner.settings.mining_enabled,
            "paused_until": miner.settings.paused_until,
            "signed_in": token is not None,
            "path": miner.path,
            "target_campaign": target.campaign.name if target else None,
            "target_channel": target.channel.slug if target else None,
            "skipped": {
                c.name: miner.skipped[c.id] for c in miner.campaigns if c.id in miner.skipped
            },
            "cooldowns": [{"slug": s, "seconds_left": n} for s, n in miner.cooldowns()],
            "last_refresh": miner.last_refresh.isoformat() if miner.last_refresh else None,
            "campaigns_by_status": dict(Counter(c.status for c in miner.campaigns)),
            "history_count": len(miner.claims),
        },
        "logs": [redact(line) for line in list(logs.lines)[-LOG_LINES:]],
    }
    text = json.dumps(data, indent=2, default=str)  # ASCII, so characters are bytes
    while len(text) > MAX_BYTES and data["logs"]:  # the newest lines say most
        data["logs"] = data["logs"][len(data["logs"]) // 2 + 1 :]
        text = json.dumps(data, indent=2, default=str)
    # Belt and braces: the live secrets never leave, whatever form a log line wrapped them in.
    for secret in (token, quote(token or "", safe=""), miner.settings.discord_url):
        if secret:
            text = text.replace(secret, MASK)
    return text


def filename(now: datetime | None = None) -> str:
    return f"kickdropfarmer-diagnostics-{(now or datetime.now(UTC)):%Y-%m-%d}.json"


def public_status(miner, uptime: float) -> dict:
    """Served without login: state flags and times only, never names, ids or settings."""
    return {
        "state": miner.state,
        "mining_enabled": miner.settings.mining_enabled,
        "paused": miner.state == "paused",
        "signed_in": miner.sessions.token() is not None,
        "last_refresh": miner.last_refresh.isoformat() if miner.last_refresh else None,
        # Kick imports are dated at first sight; only this miner's own claims count.
        "last_claim_at": next((c["at"] for c in miner.claims if c.get("source") == "miner"), None),
        "version": auth_module.VERSION,
        "uptime_seconds": int(uptime),
    }
