import http.client
import importlib.util
import io
import json
import threading
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path

import pytest


WEB = "https://web.kick.com/api/v1"
CHANNELS = "https://kick.com/api/v2/channels"


def fixture(name):
    return json.loads((Path(__file__).parent / "fixtures" / name).read_text(encoding="utf-8"))


@pytest.fixture
def probe(monkeypatch):
    """A fresh copy of the script per test (it counts failures in a global), without a network."""

    def no_network(*_args, **_kwargs):
        raise AssertionError("network access in a test")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    spec = importlib.util.spec_from_file_location(
        "check_kick_api", Path(__file__).parents[1] / "scripts" / "check_kick_api.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def kick(probe, monkeypatch):
    """Kick's answer per URL, all as the app expects them; a test changes the ones it is about.
    A URL that is not listed fails the test."""
    picture = {"data": {"thumbnail": {"src": "https://images.kick.com/x.webp"}}}
    answers = {
        f"{WEB}/drops/campaigns": (200, fixture("campaigns.json")),
        f"{WEB}/drops/progress": (401, None),
        f"{WEB}/livestreams?limit=1&sort=viewer_count_desc": (200, fixture("livestreams.json")),
        f"{CHANNELS}/followed": (401, None),
        f"{CHANNELS}/absi": (200, fixture("channel_live.json")),
        f"{CHANNELS}/absi/livestream": (200, picture),
        f"{CHANNELS}/absi/points": (401, None),
    }
    monkeypatch.setattr(probe, "get", lambda url: answers[url])
    return answers


def lines(capsys, word):
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith(word)]


def test_every_check_passes_in_order_on_recorded_answers(probe, kick, capsys):
    assert probe.main() == 0
    assert capsys.readouterr().out.splitlines() == [
        "PASS campaigns endpoint HTTP 200, 4 campaigns",
        "PASS active campaigns 2 active",
        "PASS campaign.id",
        "PASS campaign.name",
        "PASS campaign.status",
        "PASS campaign.starts_at",
        "PASS campaign.ends_at",
        "PASS campaign.rewards",
        "PASS campaign.channels",
        "PASS campaign.connect_url",
        "PASS active campaign.category.id",
        "PASS campaign.organization.id",
        "PASS campaign.organization.name 2 of 2 active",
        "PASS channel.slug/user 9 channels",
        "PASS progress endpoint needs auth HTTP 401",
        "PASS livestreams endpoint HTTP 200",
        "PASS livestreams viewer_count",
        "PASS livestreams title",
        "PASS livestreams show_view_count",
        "PASS livestreams thumbnail.src",
        "PASS channel endpoint HTTP 200 (absi)",
        "PASS channel.id is int",
        "PASS livestream.id is int when live",
        "PASS livestream.is_live/categories",
        "PASS channel user.username",
        "PASS channel livestream.session_title",
        "PASS channel livestream.viewer_count",
        "PASS livestream route data.thumbnail.src",
        "PASS followed endpoint needs auth HTTP 401",
        "PASS points endpoint needs auth HTTP 401 (absi)",
    ]


def test_a_missing_field_is_named_and_fails_the_run(probe, kick, capsys):
    del kick[f"{WEB}/drops/campaigns"][1]["data"][0]["ends_at"]
    assert probe.main() == 1
    assert lines(capsys, "FAIL") == ["FAIL campaign.ends_at"]


def test_a_missing_display_field_only_warns(probe, kick, capsys):
    kick[f"{CHANNELS}/absi/livestream"] = (404, None)
    assert probe.main() == 0
    assert lines(capsys, "WARN") == ["WARN livestream route data.thumbnail.src"]


def test_the_livestream_route_is_only_asked_for_a_live_channel(probe, kick):
    kick[f"{CHANNELS}/absi"][1]["livestream"]["is_live"] = False
    del kick[f"{CHANNELS}/absi/livestream"]
    assert probe.main() == 0


def test_without_any_answer_every_endpoint_fails_by_name(probe, monkeypatch, capsys):
    monkeypatch.setattr(probe, "get", lambda url: (0, None))
    assert probe.main() == 1
    failed = lines(capsys, "FAIL")
    assert [line for line in failed if " endpoint" in line] == [
        "FAIL campaigns endpoint HTTP 0, 0 campaigns",
        "FAIL progress endpoint needs auth HTTP 0",
        "FAIL livestreams endpoint HTTP 0",
        "FAIL channel endpoint HTTP 0 (kick)",
        "FAIL followed endpoint needs auth HTTP 0",
        "FAIL points endpoint needs auth HTTP 0 (kick)",
    ]


def test_independent_requests_run_at_the_same_time(probe, kick, monkeypatch):
    # A group gets past its barrier only when all of it is in flight at once.
    first, per_channel = threading.Barrier(4, timeout=5), threading.Barrier(2, timeout=5)

    def get(url):
        if not url.endswith("/livestream"):  # that one needs the channel's answer first
            (per_channel if "/absi" in url else first).wait()
        return kick[url]

    monkeypatch.setattr(probe, "get", get)
    assert probe.main() == 0


class Answer(io.BytesIO):
    status = 200


class CutOff(Answer):
    def read(self, *_):
        raise http.client.IncompleteRead(b"{")


def answer_with(monkeypatch, result):
    def urlopen(request, timeout):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def test_get_returns_the_status_and_the_json(probe, monkeypatch):
    answer_with(monkeypatch, Answer(b'{"data": []}'))
    assert probe.get("https://kick.test/x") == (200, {"data": []})


def test_get_keeps_the_status_of_an_http_error(probe, monkeypatch):
    error = urllib.error.HTTPError("https://kick.test/x", 403, "Forbidden", Message(), None)
    answer_with(monkeypatch, error)
    assert probe.get("https://kick.test/x") == (403, None)


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (urllib.error.URLError("getaddrinfo failed"), "URLError"),
        (TimeoutError("timed out"), "TimeoutError"),
        (ConnectionResetError("reset by peer"), "ConnectionResetError"),
        (http.client.RemoteDisconnected("closed"), "RemoteDisconnected"),
        (http.client.InvalidURL("control character"), "InvalidURL"),
        (CutOff(), "IncompleteRead"),
        (Answer(b"<html>Just a moment...</html>"), "JSONDecodeError"),
        (Answer(b""), "JSONDecodeError"),
        (Answer(b'{"title": "\xff"}'), "UnicodeDecodeError"),
    ],
)
def test_get_names_a_failure_instead_of_crashing(probe, monkeypatch, capsys, result, reason):
    answer_with(monkeypatch, result)
    assert probe.get("https://kick.test/x") == (0, None)
    assert capsys.readouterr().err.startswith(f"https://kick.test/x: {reason}")


def test_get_does_not_hide_a_bug(probe, monkeypatch):
    answer_with(monkeypatch, KeyError("ours"))
    with pytest.raises(KeyError):
        probe.get("https://kick.test/x")
