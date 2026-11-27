import asyncio
import json
import logging
import re
import signal
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src import __main__ as entry
from src.kick.models import Campaign, ChannelInfo, Reward
from src.web.app import create_app
from src.web.auth import WebAuth
from src.web.diagnostics import diagnostics, redact, redact_log
from src.web.state import LogBuffer, snapshot


H = {"X-KDM-Request": "1", "Origin": "http://localhost"}
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
TOKEN = "123|AbCdEf0123456789SECRETtoken"


def camp(rewards, ends_in=timedelta(hours=10), status="active", starts_in=None, **kw):
    ends = None if ends_in is None else NOW + ends_in
    starts = None if starts_in is None else NOW + starts_in
    return Campaign("c", "C", status, starts, ends, 1, "G", "", rewards, **kw)


def finish_of(campaign, fake_miner, fake_login):
    fake_miner.campaigns = [campaign]
    return snapshot(fake_miner, fake_login, LogBuffer(), now=NOW)["campaigns"][0]["finish"]


def test_finish_uses_the_largest_remaining_reward(fake_miner, fake_login):
    # Kick keeps one watch-time counter per campaign: rewards fill together (progress_units).
    rewards = [
        Reward("a", "A", "", 60, 0.5),
        Reward("b", "B", "", 120, 0.5),
        Reward("c", "C", "", 30),
        Reward("d", "D", "", 600, 1.0, claimed=True),
    ]
    result = finish_of(camp(rewards), fake_miner, fake_login)
    assert result == {"needed_minutes": 60, "will_finish": True}  # max(30, 60, 30), not the sum


def test_followed_route_sends_no_kick_request(client, fake_miner):
    fake_miner.api = MagicMock()
    fake_miner.settings.idle_channels = ["rank_b", "rank_a"]
    fake_miner.settings.blocked_channels = ["blocked"]
    fake_miner.followed = {"Zed", "rank_a", "bee", "blocked"}
    fake_miner.followed_live = {"zed": True, "bee": False}
    data = client.get("/api/followed").json()
    assert data == {
        "ranked": [
            {"slug": "rank_b", "live": None, "points": None},
            {"slug": "rank_a", "live": None, "points": None},
        ],
        "unranked": [
            {"slug": "bee", "live": False, "points": None},
            {"slug": "Zed", "live": True, "points": None},
        ],
    }
    assert fake_miner.api.mock_calls == []


def test_followed_route_carries_points_and_orders_unranked_by_signal(client, fake_miner):
    fake_miner.settings.idle_channels = ["rank_a"]
    fake_miner.followed = {"rank_a", "bee", "cat", "dog"}
    fake_miner.points = {
        "rank_a": {"balance": 7, "start": 7, "since": 0, "state": "flat"},
        "bee": {"balance": 5, "start": 5, "since": 0, "state": "flat"},
        "dog": {"balance": 9, "start": 1, "since": 0, "state": "earning"},
    }
    data = client.get("/api/followed").json()
    assert data["ranked"] == [
        {"slug": "rank_a", "live": None, "points": {"balance": 7, "state": "flat"}}
    ]
    assert [r["slug"] for r in data["unranked"]] == ["dog", "cat", "bee"]
    assert data["unranked"][0]["points"] == {"balance": 9, "state": "earning"}


def test_snapshot_points_belong_to_the_watched_channel(fake_miner, fake_login):
    fake_miner.points = {"x": {"balance": 150, "start": 100, "since": 0, "state": "earning"}}
    assert snapshot(fake_miner, fake_login, LogBuffer(), now=NOW)["points"] is None
    fake_miner.idle_channel = ChannelInfo("X", 1, 2, True, [])
    points = snapshot(fake_miner, fake_login, LogBuffer(), now=NOW)["points"]
    assert points == {"channel": "X", "balance": 150, "gain": 50, "state": "earning"}
    fake_miner.points = {}  # no balance parsed yet: the dashboard hides the line
    assert snapshot(fake_miner, fake_login, LogBuffer(), now=NOW)["points"] is None


def test_finish_will_not_finish(fake_miner, fake_login):
    result = finish_of(
        camp([Reward("a", "A", "", 600)], timedelta(hours=4)), fake_miner, fake_login
    )
    assert result == {"needed_minutes": 600, "will_finish": False}


def test_finish_upcoming_counts_from_the_start(fake_miner, fake_login):
    # Kick lists an upcoming campaign as "active" with a future starts_at.
    rewards = [Reward("a", "A", "", 2880)]
    late = camp(rewards, timedelta(days=4), starts_in=timedelta(days=3))
    assert finish_of(late, fake_miner, fake_login) == {"needed_minutes": 2880, "will_finish": False}
    early = camp(rewards, timedelta(days=4), starts_in=timedelta(days=1))
    assert finish_of(early, fake_miner, fake_login)["will_finish"] is True


def test_finish_started_campaign_counts_from_now(fake_miner, fake_login):
    campaign = camp([Reward("a", "A", "", 600)], timedelta(hours=10), starts_in=-timedelta(days=2))
    assert finish_of(campaign, fake_miner, fake_login)["will_finish"] is True


def test_finish_exact_fit_finishes(fake_miner, fake_login):
    campaign = camp([Reward("a", "A", "", 60)], timedelta(minutes=60))
    assert finish_of(campaign, fake_miner, fake_login)["will_finish"] is True


def test_finish_card_allows_five_minutes_of_grace(fake_miner, fake_login):
    def needs(minutes):
        return camp([Reward("a", "A", "", 60 + minutes)], timedelta(minutes=60))

    assert finish_of(needs(5), fake_miner, fake_login)["will_finish"] is True
    assert finish_of(needs(6), fake_miner, fake_login)["will_finish"] is False


@pytest.mark.parametrize(
    "campaign",
    [
        camp([Reward("a", "A", "", 60)], None),
        camp([Reward("a", "A", "", 60, 1.0, claimed=True)]),
        camp([]),
        camp([Reward("a", "A", "", 60)], timedelta(minutes=-5)),
        camp([Reward("a", "A", "", 60)], status="expired"),
    ],
)
def test_finish_absent(campaign, fake_miner, fake_login):
    assert finish_of(campaign, fake_miner, fake_login) is None


def test_finish_done_but_unclaimed_needs_nothing(fake_miner, fake_login):
    result = finish_of(camp([Reward("a", "A", "", 60, 1.0)]), fake_miner, fake_login)
    assert result == {"needed_minutes": 0, "will_finish": True}


def test_snapshot_has_sponsor_fields(fake_miner, fake_login):
    fake_miner.campaigns = [camp([], organization="Acme", link_url="https://acme.example/link")]
    data = snapshot(fake_miner, fake_login, LogBuffer(), now=NOW)["campaigns"][0]
    assert data["organization"] == "Acme" and data["link_url"] == "https://acme.example/link"


def test_log_buffer_clear():
    logs, seen = LogBuffer(), []
    logs.lines.extend(["a", "b"])
    logs.on_change = lambda: seen.append(1)
    logs.clear()
    assert list(logs.lines) == [] and seen == [1]


@pytest.fixture
def logs_client(web_dir, fake_miner, fake_login, web_auth):
    logs = LogBuffer()
    logs.lines.extend(["one", "two"])
    app = create_app(fake_miner, fake_login, web_auth, logs)
    with TestClient(app, base_url="http://localhost", headers=H) as browser:
        browser.logs = logs
        yield browser


def test_clear_logs(logs_client):
    assert logs_client.post("/api/logs/clear").status_code == 200
    assert list(logs_client.logs.lines) == []


def test_clear_logs_is_protected(logs_client, web_auth):
    for headers in ({"X-KDM-Request": ""}, {"Origin": "http://evil.example"}):
        assert logs_client.post("/api/logs/clear", headers=headers).status_code == 403
    web_auth.save(web_auth.hash_password("test password only"), {})
    assert logs_client.post("/api/logs/clear").status_code == 401
    assert list(logs_client.logs.lines) == ["one", "two"]


# Each line holds one kind of secret; the bit next to it must not survive.
SECRETS = [
    ("cookie session_token=123|AbCdEf0123456789SECRETtoken refreshed", "SECRETtoken"),
    ("got {'session_token': 'AbCdEf-short1'} back", "AbCdEf-short1"),
    ("sent Authorization: Bearer abc.def-ghi", "abc.def-ghi"),
    ("header authorization=Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ("Bearer tok_1234567890abcdef rejected", "tok_1234567890abcdef"),
    ("Cookie: a=b; session_token=xyz; kick_session=q", "kick_session=q"),
    ("Set-Cookie: kdm_session=abcdef; Path=/", "kdm_session=abcdef"),
    ("post https://discord.com/api/webhooks/123456789/AbC-dEf_ghi ok", "AbC-dEf_ghi"),
    ("post https://discordapp.com/api/webhooks/1/xyz failed", "webhooks/1/xyz"),
    ("key 0123456789abcdef0123456789abcdef used", "0123456789abcdef"),
    ("blob QUJDREVGR0hJSktMTU5PUFFSU1RVVldY1234== end", "QUJDREVG"),
    ('{"cookie": "kick_session=' + "a" * 40 + "; XSRF=" + "b" * 40 + '"}', "a" * 40),
    ('{"cookie": "kick_session=' + "a" * 40 + "; XSRF=" + "b" * 40 + '"}', "b" * 40),
    ("COOKIE=" + "c" * 40, "c" * 40),
    ("{'name': 'session_token', 'value': '888|" + "d" * 40 + "'}", "d" * 40),
    ('{\\"session_token\\": \\"12345|' + "e" * 40 + '\\"}', "e" * 40),
    # base64url with "-" and "_" (a JWT segment) must not split into short, unmasked pieces.
    ("jwt AbC3dEf-GhI4jKl-MnO5pQr-StU6vWx-YzA7bCd end", "GhI4jKl"),
    ("Bearer 123|Ab3dEf9hIj2kLm5nOp8q rejected", "123|Ab3d"),
]


@pytest.mark.parametrize("line,bit", SECRETS)
def test_redact_each_kind(line, bit):
    out = redact(line)
    assert bit not in out and "[redacted]" in out, out


KEEP = [
    "Claimed Bearer Skin Pack",
    "(cookie: monster edition)",
    "Bearer of good news",
    "cookies accepted",
]
# 24+ characters of [A-Za-z0-9+/_=-] with a digit: masked, since a lower-case token of the same
# shape must not get through.
LONG_RUNS = [
    "id 3f2a1b4c-5d6e-4f70-8a9b-0c1d2e3f4a5b ok",
    "channel some-long-channel-name-2024 live",
    "GET https://kick.com/api/v2/channels/somechannel_official/livestream",
    "channel some-very-long-channel-name-with-digits-123 live",
    "step build-step-number-2024-and-more-words-here done",
]


@pytest.mark.parametrize(
    "line,out",
    [
        # The first header qualifies through the long run, which runs into the second header.
        ("Cookie: " + "x" * 16 + "+cookie=\na=1", "[redacted]\na=1"),
        ("Cookie: x+cookie=\na=1", "Cookie: x+[redacted]"),  # the value is on the next line
        ("https://cookie=123a=1 end", "https://[redacted]"),  # a pair inside a long run
        ("cookie:\n\n  a=1\nnext", "[redacted]\nnext"),
        ("COO\u212aIE: a=1", "[redacted]"),  # a Kelvin sign is a "k" for the rules
        ("cook\u0130e: a=1", "[redacted]"),
    ],
)
def test_redact_cookie_header_and_value_lines(line, out):
    assert redact(line) == out
    assert redact(redact_log(line)) == out


@pytest.mark.parametrize("line", LONG_RUNS)
def test_redact_masks_long_runs_with_a_digit(line):
    assert "[redacted]" in redact(line) and line.split()[1] not in redact(line)


@pytest.mark.parametrize("line", KEEP)
def test_redact_keeps_readable_text(line):
    assert redact(line) == line


def test_redact_keeps_normal_lines():
    for line in (
        "2026-11-18 12:00:00,123 INFO src.miner: Watching streamer via websocket",
        "Progress 30 / 60 min on Kick Large Box",
        "Refreshed 4 campaigns",
        "path /srv/data/Documents/projects",
    ):
        assert redact(line) == line


def test_diagnostics_download(logs_client, fake_miner):
    fake_miner.sessions.save([{"name": "session_token", "value": TOKEN, "domain": ".kick.com"}])
    fake_miner.settings.discord_webhook = "https://discord.com/api/webhooks/9/NOTALLOWEDKEY"
    fake_miner.claims = [{"at": "t", "campaign": "A", "reward": "R"}]
    logs_client.logs.lines.extend(
        [f"session_token={TOKEN}", f"retry with token {TOKEN} now", "Authorization: Bearer zzz"]
    )
    response = logs_client.get("/api/diagnostics")
    assert response.status_code == 200
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="kickdropfarmer-diagnostics-')
    assert disposition.endswith('.json"')
    for secret in (TOKEN, "SECRETtoken", "NOTALLOWEDKEY", "discord_webhook", "zzz"):
        assert secret not in response.text
    data = json.loads(response.text)
    assert set(data) == {"version", "python", "platform", "settings", "miner", "logs"}
    assert set(data["settings"]) == {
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
    }
    assert data["miner"]["signed_in"] is True and data["miner"]["history_count"] == 1
    assert {"state", "mining_enabled", "paused_until", "path", "last_refresh"} <= set(data["miner"])
    assert any("[redacted]" in line for line in data["logs"])


def test_diagnostics_keeps_only_last_200_lines(logs_client):
    logs_client.logs.lines.clear()
    logs_client.logs.lines.extend(f"line {i}" for i in range(200))
    assert len(logs_client.get("/api/diagnostics").json()["logs"]) == 200


def test_diagnostics_download_needs_a_pause(logs_client, monkeypatch):
    assert logs_client.get("/api/diagnostics").status_code == 200
    again = logs_client.get("/api/diagnostics")
    assert again.status_code == 429 and again.json() == {"detail": "too_soon"}
    monkeypatch.setattr("src.web.app.DIAGNOSTICS_EVERY", 0.0)
    assert logs_client.get("/api/diagnostics").status_code == 200


def test_diagnostics_scrub_every_form_of_the_live_secrets(fake_miner):
    # Outside the log lines no rule runs, so only the final scrub stands here.
    url = "https://discord.com/api/webhooks/123456789/AbC-dEf_ghi"
    fake_miner.sessions.save([{"name": "session_token", "value": TOKEN, "domain": ".kick.com"}])
    fake_miner.settings.discord_url = url
    fake_miner.campaigns = [camp([])]
    fake_miner.skipped = {"c": f"{TOKEN} {TOKEN.replace('|', '%7C')} {url} end"}
    data = json.loads(diagnostics(fake_miner, LogBuffer()))
    assert data["miner"]["skipped"] == {"C": "[redacted] [redacted] [redacted] end"}


def test_diagnostics_drop_the_oldest_lines_over_two_mebibytes(fake_miner):
    logs = LogBuffer()
    logs.lines.extend(f"{i} " + "\u00e9 " * 2040 for i in range(200))  # JSON takes 6 bytes for it
    text = diagnostics(fake_miner, logs)
    kept = [int(line.split()[0]) for line in json.loads(text)["logs"]]
    assert len(text.encode()) <= 2 * 1024 * 1024
    assert len(kept) >= 50 and kept == list(range(200 - len(kept), 200))


def test_diagnostics_needs_a_session(logs_client, web_auth):
    web_auth.save(web_auth.hash_password("test password only"), {})
    assert logs_client.get("/api/diagnostics").status_code == 401


STATUS_FIELDS = {
    "state",
    "mining_enabled",
    "paused",
    "signed_in",
    "last_refresh",
    "last_claim_at",
    "version",
    "uptime_seconds",
}


def test_status_json_open_without_login(logs_client, web_auth, fake_miner):
    web_auth.save(web_auth.hash_password("test password only"), {})
    fake_miner.claims = [
        {"at": "2026-11-18T11:00:00+00:00", "reward": "Imported", "source": "kick"},
        {"at": "2026-11-18T10:00:00+00:00", "campaign": "Secret camp", "source": "miner"},
    ]
    response = logs_client.get("/status.json")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert set(data) == STATUS_FIELDS  # adding a field must be a conscious change
    assert data["state"] == "idle" and data["paused"] is False
    assert data["last_claim_at"] == "2026-11-18T10:00:00+00:00"
    assert isinstance(data["uptime_seconds"], int)
    assert "Secret camp" not in response.text


def test_status_json_has_no_names(logs_client, fake_miner):
    fake_miner.campaigns = [camp([Reward("r1", "Hoodie", "", 60)])]
    text = logs_client.get("/status.json").text
    for word in ("Hoodie", "r1", "campaign", "channel", "game"):
        assert word not in text


def test_status_json_refuses_a_foreign_host(logs_client):
    bad = {"Host": "evil.example:8080", "Origin": "http://evil.example:8080"}
    assert logs_client.get("/status.json", headers=bad).status_code == 400


def test_diagnostics_includes_channel_overrides():
    from src.web.diagnostics import SETTINGS_KEYS

    assert "channel_overrides" in SETTINGS_KEYS


def test_log_buffer_redacts_secrets_before_storing(fake_miner, fake_login):
    logs = LogBuffer()
    for message in (
        "Authorization: Bearer abc123 sent",
        "cookie jar session_token=abc123def456 saved",
    ):
        logs.emit(logging.LogRecord("t", logging.INFO, "", 0, message, None, None))
    text = "\n".join(snapshot(fake_miner, fake_login, logs)["logs"])
    assert "abc123" not in text and "[redacted]" in text


def buffered(*messages):
    logs = LogBuffer()
    for message in messages:
        logs.emit(logging.LogRecord("t", logging.INFO, "", 0, message, None, None))
    return list(logs.lines)


def test_log_buffer_cuts_a_long_line_after_redacting():
    (line,) = buffered("a b " * 2000)
    assert len(line) == 4096
    # Cut first, "Bearer 123|AbCdE" would be left: too short for every rule.
    (line,) = buffered("x " * 2040 + f"Bearer {TOKEN} end")
    assert "123|" not in line and "[redacted]" in line


CLAIM = (
    "Could not claim Tier 3: {'message': 'Reward 01KQ8Q7CY3HF58ZQAF7EMG208E not claimable', "
    "'campaign_id': '01KMEZECC7J84MM299GH89Y8W4'}"
)


def test_log_buffer_keeps_the_ids_of_a_claim_error():
    assert buffered(CLAIM) == [CLAIM]


ULID = "01KQ8Q7CY3HF58ZQAF7EMG208E"


@pytest.mark.parametrize(
    "line",
    [
        f"Reward {ULID} done",
        f"ids '{ULID}', '01KMEZECC7J84MM299GH89Y8W4'",
        "hex " + "a1" * 11 + "b",  # 23 characters
        "Watching streamer_name_official_channel for Sponsor Ranked Giveaway",  # no digit
        "path /srv/data/Documents/kickdropfarmer/src",
        *KEEP,
    ],
)
def test_log_buffer_keeps_readable_names(line):
    assert buffered(line) == [line]


def test_log_buffer_keeps_every_fixture_id():
    raw = (Path(__file__).parent / "fixtures/campaigns.json").read_text(encoding="utf-8")
    ids = sorted(set(re.findall(r'"(?:id|organization_id)": "([^"]+)"', raw)))
    assert ids and all(len(i) == 26 for i in ids)
    assert buffered(*(f"id {i}" for i in ids)) == [f"id {i}" for i in ids]


@pytest.mark.parametrize(
    "line,bit",
    [
        ("key " + "0123456789abcdef" * 2 + "01234567 used", "0123456789abcdef"),  # 40 lower hex
        ("tok Ab3dEf9hIj2kLm5nOp8qRs7tUv6w here", "Ab3dEf9h"),  # mixed case
        ("tok " + "01KQ8Q7CY3HF58ZQAF7EMG20a" + " here", "01KQ8Q7CY3"),  # 25, one lower case
        ("tok 01KQ8Q7CY3HF58ZQAF7EMG208a here", "01KQ8Q7CY3"),  # 26, one lower case
        ("tok 01KQ8Q7CY3HF58ZQAF7EMG208I here", "01KQ8Q7CY3"),  # I, L, O, U are not Crockford
        ("tok 01KQ8Q7CY3HF58ZQAF7EMG208L here", "01KQ8Q7CY3"),
        ("tok 01KQ8Q7CY3HF58ZQAF7EMG208O here", "01KQ8Q7CY3"),
        ("tok 01KQ8Q7CY3HF58ZQAF7EMG208U here", "01KQ8Q7CY3"),
        ("tok 01KQ8Q7CY3HF58ZQAF7EMG208EX here", "01KQ8Q7CY3"),  # 27 upper case
        (f"GET /x?campaign_id={ULID}", ULID),  # the run includes the key
        (f"GET /campaigns/{ULID}/rewards", ULID),
        ("hex " + "a1" * 12 + " end", "a1a1a1"),  # 24 characters
        ("tok abcdefghij-klmnopqrst_uvwxyz-0123456789 here", "abcdefghij"),  # base64url
        ("Watching streamer_name_2024_official for Sponsor", "streamer_name_2024"),
        ("src/miner.py:612 in _select_and_watch_with_a_long_name_2", "_select_and_watch"),
        ("sha a1b2c3d4e5f60718293a4b5c6d7e8f9012345678", "a1b2c3d4"),
        *((line, line.split()[1]) for line in LONG_RUNS),
    ],
)
def test_log_buffer_masks_long_runs_with_a_digit(line, bit):
    (out,) = buffered(line)
    assert "[redacted]" in out and bit not in out, out


@pytest.mark.parametrize(
    "line,bits",
    [
        ("token 123456789|AbCdEfGhIjKlMnOpQrStUvWxYz012345 refreshed", ["123456789", "AbCd"]),
        ("session_token=123456789|AbCdEfGhIjKlMnOpQrStUvWxYz012345 saved", ["123456789"]),
        ("Authorization: Bearer 123456789|AbCdEfGhIjKlMnOpQrStUvWxYz012345", ["123456789"]),
        ("token=short1", ["short1"]),
        ("XSRF-TOKEN=eyJpdiI6IjEyMyJ9-abc", ["eyJpdiI6"]),
        ("{'token': 'abc'} sent", ["abc"]),
        ("cookie: kick_session=abc", ["kick_session=abc"]),
        ("bare secret Ab3dEf9hIj2kLm5nOp8qRs7tUv6w here", ["Ab3dEf9h"]),
    ],
)
def test_log_buffer_masks_secrets_in_full(line, bits):
    (out,) = buffered(line)
    assert "[redacted]" in out and not any(bit in out for bit in bits), out


@pytest.mark.parametrize("line,bit", SECRETS)
def test_diagnostics_masks_buffered_lines_as_before(line, bit):
    # The download runs redact() over lines that already passed the dashboard rule.
    out = redact(redact_log(line))
    assert bit not in out and "[redacted]" in out, out


LONG_LINE_UNITS = [
    "a",
    "aB",
    "a-",
    "cookie: x ",
    "Set-Cookie: a ",
    "cookie: " + "é" * 20 + " ",
    "discord.com/api/",
    "cookie:\n ",
    "cookie:\n" + " " * 1000,
    "x" * 23 + " ",  # the most work per character for a 24+ run
    "0123456789abcdef",  # one unbroken hex run
    CLAIM + " ",
    "0123456789abcdef" * 2 + "01234567 ",
    "Ab3dEf9hIj2kLm5nOp8qRs7tUv6w ",
    "01KQ8Q7CY3HF58ZQAF7EMG20a ",
]


@pytest.mark.parametrize("unit", LONG_LINE_UNITS)
def test_log_buffer_redaction_is_fast_on_a_long_line(unit):
    line = (unit * (50000 // len(unit) + 1))[:50000]
    best = float("inf")
    for _ in range(3):
        start = time.perf_counter()
        buffered(line)
        best = min(best, time.perf_counter() - start)
    assert best < 0.05, f"{best * 1000:.0f} ms"


def best_of_three(redactor, line):
    best = float("inf")
    for _ in range(3):
        start = time.perf_counter()
        redactor(line)
        best = min(best, time.perf_counter() - start)
    return best


@pytest.mark.parametrize("unit", LONG_LINE_UNITS)
def test_diagnostics_redaction_is_fast_on_a_long_line(unit):
    best = best_of_three(redact, (unit * (50000 // len(unit) + 1))[:50000])
    assert best < 0.05, f"{best * 1000:.0f} ms"


GLUED = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMN"  # 40 letters, no digit


@pytest.mark.parametrize(
    "line",
    [
        f"cfg {GLUED}_token=x1 ok",
        f"cfg {GLUED}123456789|Ab3dEfGh9kLm ok",
        f"cfg access_token=ya29{GLUED} ok",
        "cfg access_token=abcdefghij1234567890.SECRETTAIL ok",
        "cfg token=Ab3dEf9hIj2kLm5nOp8qRs7t.SECRETTAIL.x ok",
    ],
)
def test_log_rules_do_not_split_a_long_run(line):
    # The token rules used to cut the run first, so the digit-free rest stayed readable.
    for out in (redact_log(line), redact(redact_log(line))):
        assert GLUED not in out and "SECRETTAIL" not in out and "[redacted]" in out


FRAME = '  File "/usr/local/lib/python3.13/site-packages/curl_cffi/requests/session.py", line 912, in request'
HEX = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize("fn", [redact, redact_log])
def test_traceback_frames_keep_their_paths(fn):
    assert fn(FRAME) == FRAME
    # Accepted: a long run inside a frame path stays readable; Python wrote that path, not Kick.
    assert HEX in fn(f'  File "/tmp/{HEX}/x.py", line 3, in f')


@pytest.mark.parametrize("fn", [redact, redact_log])
@pytest.mark.parametrize(
    "line",
    [
        f'  File "/app/x.py", line 3, in f {HEX}',
        f'  File "{HEX}", line 1, in f',
        f'  File "/app/{HEX}", line 1, in f',
        f'  File "/app/x.py" line 3 {HEX}/y.py',
    ],
)
def test_only_the_frame_path_is_left_readable(fn, line):
    assert HEX not in fn(line)


def test_a_token_inside_a_frame_line_is_still_masked():
    out = redact_log('  File "/app/x.py", line 3, in f token=abc123def456ghi789jkl012mno')
    assert "abc123" not in out and '/app/x.py"' in out


@pytest.mark.parametrize("fn", [redact, redact_log])
def test_frame_rule_is_fast_on_a_long_line(fn):
    for line in ('File "/' * 7000, 'File "/x.py", line 1 ' * 2400, 'File "/' + "a1/" * 16000):
        start = time.perf_counter()
        fn(line)
        assert time.perf_counter() - start < 0.05


def link_client(fake_miner, fake_login, web_auth, **kw):
    fake_miner.campaigns = [camp([], organization_id="org1")]
    app = create_app(fake_miner, fake_login, web_auth, LogBuffer())
    return TestClient(app, base_url="http://localhost", headers=H, **kw)


def test_link_state_has_no_override_route_or_button(web_dir, fake_miner, fake_login, web_auth):
    with link_client(fake_miner, fake_login, web_auth) as client:
        reply = client.post("/api/settings/link", json={"key": "org1", "state": "linked"})
    assert reply.status_code in (404, 405)
    assert fake_miner.calls == []
    assert "settings/link" not in (Path(__file__).parent.parent / "web/static/app.js").read_text(
        encoding="utf-8"
    )


def test_mining_route_stores_order_and_mine_unlinked(web_dir, fake_miner, fake_login, web_auth):
    body = {"game_order": [], "unlisted": "skip", "order": "ending_soonest", "mine_unlinked": True}
    with link_client(fake_miner, fake_login, web_auth) as client:
        assert client.post("/api/settings/mining", json=body).status_code == 200
        for bad in ({"order": "soon"}, {"mine_unlinked": "yes"}, {"order": None}):
            assert client.post("/api/settings/mining", json={**body, **bad}).status_code == 422
    assert fake_miner.calls == [("set_mining", [], "skip", "ending_soonest", True)]


def test_snapshot_has_mining_order(fake_miner, fake_login):
    fake_miner.settings.mining_order = "ending_soonest"
    fake_miner.settings.mine_unlinked = True
    miner = snapshot(fake_miner, fake_login, LogBuffer())["miner"]
    assert (miner["mining_order"], miner["mine_unlinked"]) == ("ending_soonest", True)


@pytest.fixture
async def service(tmp_path, monkeypatch, fake_miner, fake_login):
    """src/__main__.py on fakes: no Kick, port, browser or process signal. A test sets
    miner.run, login.stop and serve (what uvicorn would do), then awaits main()."""
    seen = SimpleNamespace(signals={}, order=[], miner=fake_miner, login=fake_login)
    names = [None, "uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi"]
    loggers = [logging.getLogger(name) for name in names]
    before = [(x, x.handlers[:], x.level, x.propagate) for x in loggers]

    def app(miner, login, auth, logs, stopping):
        seen.auth, seen.logs, seen.stopping = auth, logs, stopping
        seen.app = create_app(miner, login, auth, logs, stopping)
        return seen.app

    def flow(on_cookies, **options):
        seen.options = options
        return fake_login

    class Server:
        def __init__(self, config):
            seen.server, self.config, self.should_exit = self, config, False

        async def serve(self):
            await asyncio.sleep(0)  # the miner starts
            await seen.serve()

    async def close():
        seen.order.append("http")

    monkeypatch.setattr(entry, "DATA_DIR", tmp_path)
    monkeypatch.setattr(entry, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(entry, "KickHTTP", lambda token: SimpleNamespace(close=close))
    monkeypatch.setattr(entry, "Miner", lambda *args, **kwargs: fake_miner)
    monkeypatch.setattr(entry, "LoginFlow", flow)
    monkeypatch.setattr(entry, "create_app", app)
    monkeypatch.setattr(entry.uvicorn, "Server", Server)
    monkeypatch.setattr(
        asyncio.get_running_loop(), "add_signal_handler", seen.signals.__setitem__, raising=False
    )
    yield seen
    for logger, handlers, level, propagate in before:
        for handler in logger.handlers:
            if handler not in handlers:
                handler.close()
        logger.handlers, logger.propagate = handlers, propagate
        logger.setLevel(level)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
async def test_shutdown_stops_miner_and_login_together_and_kick_last(service, sig):
    together = asyncio.Barrier(2)

    async def run():
        try:
            await asyncio.Event().wait()
        finally:
            service.miner.on_change()
            await asyncio.wait_for(together.wait(), 1)
            service.order.append("miner")

    async def stop():
        service.login.on_change()
        logging.getLogger("test").warning("the shutdown logs too")
        await asyncio.wait_for(together.wait(), 1)
        service.order.append("login")
        raise RuntimeError("the desktop did not stop")

    async def serve():
        service.app.app.engineio_server.tokens["open"] = ""  # an open dashboard
        assert not service.stopping.is_set() and not service.server.should_exit
        service.signals[sig]()
        assert service.stopping.is_set() and service.server.should_exit

    service.miner.run, service.login.stop, service.serve = run, stop, serve
    await asyncio.wait_for(entry.main(), 5)
    assert sorted(service.order[:2]) == ["login", "miner"] and service.order[2:] == ["http"]
    # No push was started for the changes the shutdown itself made.
    assert asyncio.all_tasks() == {asyncio.current_task()}


async def test_a_dead_miner_ends_the_service(service):
    async def run():
        raise ValueError(TOKEN)  # the traceback shows this line, not the value

    async def stop():
        service.order.append("login")

    async def serve():
        async with asyncio.timeout(1):
            while not service.server.should_exit:
                await asyncio.sleep(0)
        assert service.stopping.is_set()

    service.miner.run, service.login.stop, service.serve = run, stop, serve
    await asyncio.wait_for(entry.main(), 5)
    assert service.order == ["login", "http"]
    text = "\n".join(service.logs.lines)
    assert "Miner crashed: ValueError" in text and TOKEN not in text


async def test_server_options_and_log_lines(service, monkeypatch):
    monkeypatch.setenv("ALLOWED_HOSTS", "kdm.example")

    async def forever():
        await asyncio.Event().wait()

    async def stop():
        pass

    async def serve():
        server = logging.getLogger("uvicorn.error")
        server.info("203.0.113.5 - WebSocket /socket.io/?sid=abc [accepted]")
        server.error("Cancel 1 running task(s), timeout graceful shutdown exceeded")
        logging.getLogger("uvicorn.access").info("GET /healthz 200")
        assert not service.options["can_start"]()
        service.auth.save(WebAuth.hash_password("test password only"), {})
        assert service.options["can_start"]()

    service.miner.run, service.login.stop, service.serve = forever, stop, serve
    await asyncio.wait_for(entry.main(), 5)
    assert service.auth.origin.host_allowed(SimpleNamespace(headers={"host": "kdm.example"}))
    config = service.server.config
    assert config.timeout_graceful_shutdown == 5 and config.access_log is False
    text = "\n".join(service.logs.lines)
    assert "timeout graceful shutdown exceeded" in text
    assert "sid=" not in text and "/healthz" not in text
