import asyncio
import json

import pytest
from curl_cffi.requests.exceptions import RequestException
from fastapi.testclient import TestClient

from src.config import Settings
from src.discord import EVENTS, DiscordNotifier, build_embed, escape, valid_url
from src.web.app import create_app
from src.web.auth import WebAuth
from src.web.diagnostics import diagnostics
from src.web.state import LogBuffer, snapshot


TOKEN = "AbCdEf0123-_xyzSECRETtoken9876"
URL = f"https://discord.com/api/webhooks/123456789012345678/{TOKEN}"
H = {"X-KDM-Request": "1", "Origin": "http://localhost"}


class FakeResponse:
    def __init__(self, status, body=None):
        self.status_code, self.body = status, body or {}
        self.text = json.dumps(self.body)

    def json(self):
        return self.body


class FakeSession:
    """Answers each post with the next item: a status, a FakeResponse or an exception."""

    def __init__(self, *answers):
        self.answers, self.posts = list(answers), []

    async def post(self, url, json=None, timeout=None, allow_redirects=True):
        self.posts.append((url, json))
        answer = self.answers.pop(0) if self.answers else 204
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, FakeResponse) else FakeResponse(answer)


async def until(condition, timeout=2.0):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


def notifier(*answers, url=URL, sleep=None, **events):
    settings = Settings(discord_url=url)
    settings.discord_events.update(events)

    async def no_sleep(seconds):
        pass

    return DiscordNotifier(settings, FakeSession(*answers), sleep=sleep or no_sleep)


async def drain(sender, count):
    task = asyncio.create_task(sender.run())
    try:
        await until(lambda: len(sender.session.posts) >= count)
        await asyncio.sleep(0.02)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    "url",
    [
        URL,
        f"https://discordapp.com/api/webhooks/1/{TOKEN}",
        f"https://ptb.discord.com/api/webhooks/1/{TOKEN}",
        f"https://canary.discord.com/api/webhooks/22/{TOKEN}",
        f"  {URL}\n",
    ],
)
def test_valid_urls(url):
    assert valid_url(url) == url.strip()


@pytest.mark.parametrize(
    "url",
    [
        "",
        f"http://discord.com/api/webhooks/1/{TOKEN}",
        f"https://evil.com/api/webhooks/1/{TOKEN}",
        f"https://discord.com.evil.com/api/webhooks/1/{TOKEN}",
        f"https://evil.com/https://discord.com/api/webhooks/1/{TOKEN}",
        "https://discord.com/api/webhooks/abc/x",
        "https://discord.com/api/webhooks/1/",
        "https://discord.com/api/webhooks/1",
        f"{URL}?wait=true",
        f"{URL}#frag",
        f"{URL}/",
        f"{URL}/extra",
        f"https://user:pw!@discord.com/api/webhooks/1/{TOKEN}",
        f"https://discord.com:8443/api/webhooks/1/{TOKEN}",
        f"https://DISCORD.com/api/webhooks/1/{TOKEN}",
        f"https://discord.com/api/webhooks/1/{TOKEN} extra",
        f"https://discord.com/api/webhooks/1/{TOKEN}\nX: y",
        f"https://discord.com/api/v10/webhooks/1/{TOKEN}",
        f"https://sub.ptb.discord.com/api/webhooks/1/{TOKEN}",
        "https://discord.com/api/webhooks/١٢/tok",  # non-ASCII digits
        f"https://discord.com/api/webhooks/1/{'a' * 500}",
        None,
        123,
    ],
)
def test_invalid_urls(url):
    assert valid_url(url) is None


def test_settings_round_trip_and_defaults(tmp_path):
    path = tmp_path / "settings.json"
    assert Settings().discord_events == {
        "claimed": True,
        "needs_link": True,
        "signed_out": True,
        "wont_finish": False,
        "at_risk": True,
        "kick_trouble": True,
        "new_campaign": False,
        "watching": False,
    }
    Settings(discord_url=URL, discord_events={"wont_finish": True}).save(path)
    loaded = Settings.load(path)
    assert loaded.discord_url == URL
    assert loaded.discord_events["wont_finish"] is True and loaded.discord_events["claimed"] is True


def test_settings_drops_bad_values_without_logging_them(tmp_path, caplog):
    path = tmp_path / "settings.json"
    bad = f"http://discord.com/api/webhooks/1/{TOKEN}"
    path.write_text(
        json.dumps({"discord_url": bad, "discord_events": {"claimed": "yes", "bogus": True}})
    )
    with caplog.at_level("WARNING"):
        loaded = Settings.load(path)
    assert loaded.discord_url == "" and loaded.discord_events["claimed"] is True
    assert "bogus" not in loaded.discord_events
    assert TOKEN not in caplog.text


def test_status_has_hint_not_url():
    status = notifier().status()
    assert status["configured"] is True and status["hint"] == TOKEN[-4:]
    assert status["events"]["claimed"] is True
    assert status["failing"] == 0 and status["dropped"] == 0
    assert URL not in json.dumps(status) and TOKEN not in json.dumps(status)
    empty = DiscordNotifier(Settings()).status()
    assert empty["configured"] is False and empty["hint"] == ""


async def test_sends_json_content_without_mentions():
    sender = notifier()
    sender.notify("claimed", "Claimed @everyone", "r1")
    await drain(sender, 1)
    url, payload = sender.session.posts[0]
    assert url == URL
    assert payload["allowed_mentions"] == {"parse": []} and "content" not in payload
    [embed] = payload["embeds"]
    assert embed["title"] == "🎁 Drop Claimed!"
    assert embed["description"] == "Claimed @everyone"  # no fields: the text stays
    assert embed["color"] == 0x53FC18 and embed["footer"] == {"text": "KickDropFarmer"}


async def test_long_text_is_cut_to_the_description_limit():
    sender = notifier()
    sender.notify("claimed", "x" * 5000, "r1")
    await drain(sender, 1)
    assert len(sender.session.posts[0][1]["embeds"][0]["description"]) == 4096


async def test_event_switch_off_sends_nothing():
    sender = notifier(claimed=False)
    sender.notify("claimed", "hi", "r1")
    sender.notify("new_campaign", "off by default", "c1")
    assert sender.queue.qsize() == 0


async def test_no_url_sends_nothing():
    sender = notifier(url="")
    sender.notify("claimed", "hi", "r1")
    assert sender.queue.qsize() == 0


async def test_each_key_fires_once_until_cleared():
    sender = notifier()
    for _ in range(3):
        sender.notify("needs_link", "link", "c1")
    sender.notify("needs_link", "link", "c2")
    assert sender.queue.qsize() == 2
    sender.clear("needs_link", "c1")  # also withdraws the waiting one
    assert sender.queue.qsize() == 1
    assert sender.notify("needs_link", "link", "c1") is True
    assert sender.queue.qsize() == 2


async def test_queue_full_drops_newest_and_counts():
    sender = notifier()
    for i in range(105):
        sender.notify("needs_link", f"m{i}", f"c{i}")
    assert sender.queue.qsize() == 100 and sender.status()["dropped"] == 5
    assert sender.queue.get_nowait()[1] == "m0"


async def test_429_retries_once_after_retry_after_then_succeeds():
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    sender = notifier(FakeResponse(429, {"retry_after": 1.5}), 204, sleep=sleep)
    sender.notify("claimed", "hi", "r1")
    await drain(sender, 2)
    assert waits == [1.5] and len(sender.session.posts) == 2 and sender.failing == 0


async def test_429_twice_keeps_the_claim_for_a_later_try(caplog):
    sender = notifier(
        FakeResponse(429, {"retry_after": 0.1}), FakeResponse(429, {"retry_after": 0.1})
    )
    sender.notify("claimed", "hi", "r1")
    with caplog.at_level("WARNING"):
        await drain(sender, 3)
    assert len(sender.session.posts) == 3  # twice refused, then the claim goes through
    assert sender.session.posts[2][1]["embeds"][0]["description"] == "hi"
    assert URL not in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize("status", [401, 404])
async def test_rejected_webhook_is_marked_failing_and_not_retried(status, caplog):
    sender = notifier(status, new_campaign=True)
    sender.notify("claimed", "one", "r1")
    with caplog.at_level("WARNING"):
        await drain(sender, 1)
    assert sender.failing == status and sender.status()["failing"] == status
    assert sender.notify("new_campaign", "no", "k") is False  # refused while failing
    assert sender.notify("claimed", "two", "r2") is True  # kept for the hourly try
    assert len(sender.session.posts) == 1
    assert f"Discord webhook failed: HTTP {status}" in caplog.text
    assert URL not in caplog.text and TOKEN not in caplog.text


async def test_server_error_and_network_failure_log_one_warning_each(caplog):
    sender = notifier(500, RequestException(f"could not connect to {URL}"))
    sender.notify("claimed", "one", "r1")
    with caplog.at_level("WARNING"):
        await drain(sender, 1)
        sender.notify("claimed", "two", "r2")
        await drain(sender, 3)  # the network error queues "two" again once
    assert sender.failing == 0
    assert [r.getMessage() for r in caplog.records][:2] == [
        "Discord webhook failed: HTTP 500",
        "Discord webhook failed: unreachable",
    ]
    assert URL not in caplog.text and TOKEN not in caplog.text


async def test_test_results():
    sender = notifier(204, 404, 500, RequestException("boom"), 204)
    assert await sender.test() == {"result": "ok", "status": 204}
    embed = sender.session.posts[0][1]["embeds"][0]
    assert (
        embed["title"] == "Test message" and embed["description"] == "KickDropFarmer test message"
    )
    assert await sender.test() == {"result": "rejected", "status": 404}
    assert sender.failing == 404
    assert await sender.test() == {"result": "error", "status": 500}
    assert await sender.test() == {"result": "unreachable", "status": 0}
    assert await sender.test() == {"result": "ok", "status": 204}
    assert sender.failing == 0  # a good test clears the failing mark


async def test_shutdown_cancels_the_sender():
    sender = notifier()
    task = asyncio.create_task(sender.run())
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


async def test_close_closes_the_session():
    sender = notifier()
    closed = []

    async def close():
        closed.append(1)

    sender.session.close = close
    await sender.close()
    assert closed == [1]


def test_url_absent_from_snapshot_state_and_diagnostics(fake_miner, fake_login, client):
    fake_miner.settings.discord_url = URL
    for text in (
        json.dumps(snapshot(fake_miner, fake_login, LogBuffer())),
        client.get("/api/state").text,
        diagnostics(fake_miner, LogBuffer()),
    ):
        assert URL not in text and TOKEN not in text
    assert "discord_url" not in diagnostics(fake_miner, LogBuffer())


def test_diagnostics_redacts_a_url_that_reached_a_log_line(fake_miner):
    logs = LogBuffer()
    logs.lines.append(f"POST {URL} failed")
    fake_miner.settings.discord_url = URL
    text = diagnostics(fake_miner, logs)
    assert URL not in text and TOKEN not in text


def test_snapshot_discord_block(fake_miner, fake_login):
    fake_miner.settings.discord_url = URL
    block = snapshot(fake_miner, fake_login, LogBuffer())["discord"]
    assert block["configured"] is True and block["hint"] == TOKEN[-4:]


def test_route_saves_url_and_events(client, fake_miner):
    response = client.post(
        "/api/settings/discord", json={"url": f" {URL} ", "events": {"claimed": False}}
    )
    assert response.status_code == 200 and response.json() == {"success": True}
    assert fake_miner.calls == [("set_discord", URL, {"claimed": False}, False, None)]
    assert URL not in response.text


def test_route_empty_url_does_not_clear(client, fake_miner):
    client.post("/api/settings/discord", json={"url": "  ", "events": {"claimed": True}})
    assert fake_miner.calls == [("set_discord", None, {"claimed": True}, False, None)]


def test_route_remove(client, fake_miner):
    assert client.post("/api/settings/discord", json={"remove": True}).status_code == 200
    assert fake_miner.calls == [("set_discord", None, None, True, None)]


@pytest.mark.parametrize("bad", ["http://discord.com/api/webhooks/1/x", "nonsense", f"{URL}?x=1"])
def test_route_bad_url_is_422_invalid_webhook_only(client, fake_miner, bad):
    response = client.post("/api/settings/discord", json={"url": bad})
    assert response.status_code == 422 and response.json() == {"detail": "invalid_webhook"}
    assert bad not in response.text and fake_miner.calls == []


@pytest.mark.parametrize(
    "body", [{"events": {"bogus": True}}, {"events": {"claimed": "yes"}}, {"url": 5}, {"events": 1}]
)
def test_route_bad_body_is_422(client, fake_miner, body):
    response = client.post("/api/settings/discord", json=body)
    assert response.status_code == 422 and fake_miner.calls == []


@pytest.mark.parametrize("path", ["/api/settings/discord", "/api/discord/test"])
def test_routes_need_request_header_and_origin(client, path):
    assert client.post(path, json={}, headers={"X-KDM-Request": ""}).status_code == 403
    evil = {"X-KDM-Request": "1", "Origin": "http://evil.example"}
    assert client.post(path, json={}, headers=evil).status_code == 403


@pytest.mark.parametrize("path", ["/api/settings/discord", "/api/discord/test"])
def test_routes_need_login_when_password_is_set(web_dir, fake_miner, fake_login, web_auth, path):
    web_auth.save(WebAuth.hash_password("test password only"), {})
    app = create_app(fake_miner, fake_login, web_auth, LogBuffer())
    with TestClient(app, base_url="http://localhost") as anonymous:
        assert anonymous.post(path, json={}, headers=H).status_code == 401


def test_test_route_reports_result_without_body(client, fake_miner):
    fake_miner.settings.discord_url = URL
    fake_miner.discord.session = FakeSession(FakeResponse(404, {"message": f"Unknown {URL}"}))
    response = client.post("/api/discord/test")
    assert response.status_code == 200
    assert response.json() == {"result": "rejected", "status": 404}
    assert URL not in response.text


def test_test_route_without_webhook_is_409(client):
    response = client.post("/api/discord/test")
    assert response.status_code == 409 and response.json() == {"detail": "no_webhook"}


def test_web_files_are_strict_utf8():
    from pathlib import Path

    root = Path(__file__).parent.parent / "web"
    for path in root.rglob("*"):
        if path.suffix in {".html", ".js", ".css", ".svg"} and "novnc" not in path.parts:
            path.read_bytes().decode("utf-8")  # raises on a stray cp1252 byte


@pytest.mark.parametrize("token", ["a" * 19, "short", "abcdEFGH1234"])
def test_short_tokens_are_rejected(token):
    assert valid_url(f"https://discord.com/api/webhooks/1/{token}") is None
    assert valid_url(f"https://discord.com/api/webhooks/1/{'a' * 20}") is not None


async def test_dropped_message_is_retried_on_a_later_notify():
    sender = notifier()
    for i in range(105):
        sender.notify("needs_link", f"m{i}", f"c{i}")
    assert sender.queue.qsize() == 100
    sender.queue.get_nowait()
    sender.notify("needs_link", "m104", "c104")  # was dropped; key forgotten, so it queues now
    assert sender.queue.qsize() == 100 and sender.queue._queue[-1][1] == "m104"


async def test_failing_404_is_not_cleared_by_an_unreachable_test():
    sender = notifier(404, RequestException("boom"), 500, 429)
    await sender.test()
    assert sender.failing == 404
    for _ in range(3):
        await sender.test()
        assert sender.failing == 404


async def test_403_counts_as_rejected():
    sender = notifier(403)
    assert await sender.test() == {"result": "rejected", "status": 403}
    assert sender.failing == 403


async def test_sender_survives_an_unexpected_exception(caplog):
    class Boom(Exception):
        pass

    sender = notifier(Boom(f"secret {URL}"), 204)
    sender.notify("claimed", "one", "r1")
    with caplog.at_level("WARNING"):
        await drain(sender, 2)  # the failed claim is sent again
        sender.notify("claimed", "two", "r2")
        await drain(sender, 3)
    assert len(sender.session.posts) == 3
    assert "Boom" in caplog.text and URL not in caplog.text and TOKEN not in caplog.text


async def test_post_does_not_follow_redirects():
    sender = notifier(204)
    seen = {}
    real = sender.session.post

    async def post(url, **kwargs):
        seen.update(kwargs)
        return await real(url, json=kwargs["json"])

    sender.session.post = post
    await sender._post({"content": "x"})
    assert seen["allow_redirects"] is False


def test_repr_hides_the_url():
    assert TOKEN not in repr(Settings(discord_url=URL))


def test_settings_stores_the_stripped_url():
    assert Settings(discord_url=f"  {URL}\n").discord_url == URL


async def test_messages_skipped_while_failing_are_not_counted():
    sender = notifier(new_campaign=True)
    sender.failing, sender._retry_at = 404, sender.monotonic() + 9
    sender.notify("new_campaign", "x", "r")
    assert sender.dropped == 0 and sender.queue.qsize() == 0


async def test_dropped_counts_each_pending_message_once():
    sender = notifier()
    for i in range(100):
        sender.notify("claimed", f"m{i}", f"r{i}")
    for _ in range(5):  # the same refresh pass repeated while the queue is full
        sender.notify("needs_link", "link", "c1")
    assert sender.status()["dropped"] == 1


async def test_dropped_resets_after_the_queue_is_delivered():
    sender = notifier()
    for i in range(100):
        sender.notify("claimed", f"m{i}", f"r{i}")
    sender.notify("needs_link", "link", "c1")
    assert sender.dropped == 1
    changes = []
    sender.on_change = lambda: changes.append(1)
    await drain(sender, 10)  # ten claims per POST
    assert sender.queue.empty() and sender.dropped == 0 and changes
    sender.notify("needs_link", "link", "c1")  # retried and counted afresh if dropped again
    assert sender.queue.qsize() == 1


@pytest.mark.parametrize("status", [301, 400, 405, 500])
async def test_other_http_answers_report_the_status(status):
    sender = notifier(status)
    assert await sender.test() == {"result": "error", "status": status}
    assert sender.failing == 0


class SlowSession(FakeSession):
    async def post(self, url, json=None, timeout=None, allow_redirects=True):
        await asyncio.sleep(0.05)
        return await super().post(url, json, timeout, allow_redirects)


def test_test_route_sequential_calls_post_once_per_window(client, fake_miner, monkeypatch):
    fake_miner.settings.discord_url = URL
    session = FakeSession()
    fake_miner.discord.session = session
    codes = [client.post("/api/discord/test").status_code for _ in range(30)]
    assert codes == [200] + [429] * 29 and len(session.posts) == 1
    assert client.post("/api/discord/test").json() == {"detail": "too_soon"}
    monkeypatch.setattr("src.web.app.DISCORD_TEST_EVERY", 0.0)
    assert client.post("/api/discord/test").status_code == 200 and len(session.posts) == 2


async def test_test_route_concurrent_calls_post_once(web_dir, fake_miner, fake_login, web_auth):
    import httpx

    fake_miner.settings.discord_url = URL
    session = SlowSession()
    fake_miner.discord.session = session
    app = create_app(fake_miner, fake_login, web_auth, LogBuffer())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={"X-KDM-Request": "1", "Origin": "http://localhost"},
    ) as browser:
        answers = await asyncio.gather(*[browser.post("/api/discord/test") for _ in range(25)])
    assert sorted(a.status_code for a in answers) == [200] + [429] * 24
    assert len(session.posts) == 1


def embed_size(embed):
    parts = [embed.get("title", ""), embed.get("description", ""), embed["footer"]["text"]]
    for f in embed.get("fields", []):
        parts += [f["name"], f["value"]]
    return sum(len(p) for p in parts)


def test_embed_limits_and_escaping():
    fields = [("n" * 300, "v" * 2000)] * 30
    embed = build_embed("watching", "d" * 5000, fields=fields)
    assert len(embed["title"]) <= 256 and len(embed["description"]) <= 4096
    assert len(embed["fields"]) <= 25
    assert all(len(f["name"]) <= 256 and len(f["value"]) <= 1024 for f in embed["fields"])
    assert embed_size(embed) <= 6000
    assert embed["description"]  # trimmed last, not dropped, when the fields leave room
    few = build_embed("watching", "d" * 5000, fields=[("a", "b")])
    assert len(few["description"]) == 4096 and embed_size(few) <= 6000


async def test_everyone_text_sends_no_mention():
    sender = notifier()
    sender.notify("claimed", escape("@everyone <@1> @here"), "r1")
    await drain(sender, 1)
    assert sender.session.posts[0][1]["allowed_mentions"] == {"parse": []}


def test_embed_fields_skip_empty_values():
    embed = build_embed("watching", "x", fields=[("Game", "G"), ("Viewers", ""), ("", "v")])
    assert embed["fields"] == [{"name": "Game", "value": "G", "inline": True}]
    assert "fields" not in build_embed("watching", "x")


def test_embed_drops_unsafe_urls():
    bad = ("http://stream.kick.com/a.jpg", "javascript:alert(1)", "", "ftp://x/y", "not a url")
    for value in bad:
        embed = build_embed("watching", "x", url=value, thumbnail=value, image=value)
        assert not {"url", "thumbnail", "image"} & embed.keys(), value
    good = "https://stream.kick.com/a.jpg"
    embed = build_embed("watching", "x", url="https://kick.com/a", thumbnail=good, image=good)
    assert embed["url"] == "https://kick.com/a"
    assert embed["thumbnail"] == {"url": good} and embed["image"] == {"url": good}


def test_embed_accepts_an_uppercase_https_scheme():
    # Like the dashboard's safeUrl(): the scheme is case-insensitive.
    good = "HTTPS://Images.Kick.com/x.png"
    assert build_embed("watching", "x", image=good)["image"] == {"url": good}


@pytest.mark.parametrize(
    "url",
    [
        "https://ext.cdn.kick.com/drops/reward-image/01KQ8PJRYMCV37T6R06PNMKCH0.png",
        "https://files.kick.com/images/user/1/profile_image/conversion/a-medium.webp",
        "https://images.kick.com/video_thumbnails/IUNVIedvenl6/BJUmw2Kfn68w/720.webp",
        "https://kick.com/img/x.png",
        "https://images.kick.com/a%20b/@2x.png",
        "  https://images.kick.com/x.png\n",
        pytest.param("https://images.kick.com/".ljust(2048, "x"), id="2048 characters"),
    ],
)
def test_embed_images_from_kick_are_kept(url):
    embed = build_embed("watching", "x", thumbnail=url, image=url)
    assert embed["thumbnail"] == embed["image"] == {"url": url.strip()}


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/x.png",
        "https://kick.com.evil.example/x.png",
        "https://notkick.com/x.png",
        "https://evil.example/images.kick.com/x.png",
        "https://user:@images.kick.com/x.png",
        "https://images.kick.com:@evil.example/x.png",
        "https://images.kick.com\\@evil.example/x.png",
        "https://images.kick.com:8443/x.png",
        "https://images.kick.com/x.png?user=1",
        "https://images.kick.com/x.png#top",
        "https://images.kick.com/a\\b.png",
        "https://images.kick.com/a b.png",
        "https://images.kick.com/a\nb.png",
        "https://images.kick.com/a\x00b.png",
        "https://images.kick.com/caf\u00e9.png",
        "https://images.\u212aick.com/x.png",  # the Kelvin sign matches k when case is ignored
        "https://images.kick.com",
        pytest.param("https://images.kick.com/".ljust(2049, "x"), id="2049 characters"),
        "http://images.kick.com/x.png",
        None,
    ],
)
def test_embed_images_from_anywhere_else_are_left_out(url):
    # Kick's JSON chooses these, and Discord shows them under the owner's own webhook.
    embed = build_embed("watching", "x", url="https://kick.com/a", thumbnail=url, image=url)
    assert not {"thumbnail", "image"} & embed.keys()
    assert embed["description"] == "x" and embed["url"] == "https://kick.com/a"


def test_every_event_has_title_and_colour():
    assert {e: build_embed(e, "x")["title"] for e in (*EVENTS, "test")} == {
        "claimed": "🎁 Drop Claimed!",
        "needs_link": "Account link needed",
        "signed_out": "Signed out",
        "wont_finish": "Will not finish",
        "at_risk": "Campaign at risk",
        "kick_trouble": "Kick trouble",
        "new_campaign": "New campaign",
        "watching": "Now watching",
        "test": "Test message",
    }
    assert EVENTS["watching"] is False


def test_old_settings_file_gets_watching_switch_off():
    settings = Settings(discord_events={"claimed": False})
    assert (
        settings.discord_events["watching"] is False and settings.discord_events["claimed"] is False
    )


async def test_embed_rejected_falls_back_to_text(caplog):
    sender = notifier(400, 400, 204, 204)  # the batch, the first alone, its text, the second
    sender.notify("claimed", "Claimed R", "r1", thumbnail="https://x.example/i.png")
    sender.notify("claimed", "x" * 5000, "r2")
    with caplog.at_level("WARNING"):
        await drain(sender, 4)
    (_, batch), (_, first), (_, second), (_, third) = sender.session.posts
    assert len(batch["embeds"]) == 2 and "embeds" in first and "embeds" in third
    assert second == {"content": "Claimed R", "allowed_mentions": {"parse": []}}
    assert [r.getMessage() for r in caplog.records] == [
        "Discord rejected a batch (HTTP 400), sending each message alone",
        "Discord rejected the embed (HTTP 400), sent as text",
    ]
    assert URL not in caplog.text and TOKEN not in caplog.text
    assert sender.failing == 0


async def test_text_fallback_is_sent_once_and_cut_to_2000():
    sender = notifier(400, 400)
    sender.notify("claimed", "x" * 5000, "r1")
    await drain(sender, 2)
    await asyncio.sleep(0.05)
    assert len(sender.session.posts) == 2
    assert len(sender.session.posts[1][1]["content"]) == 2000


def test_a_claim_with_fields_drops_the_repeated_text():
    embed = build_embed("claimed", "Claimed R (G, c1)", fields=[("Reward", "R")])
    assert "description" not in embed and embed["fields"] == [
        {"name": "Reward", "value": "R", "inline": True}
    ]
    assert build_embed("watching", "x", fields=[("Game", "G")])["description"] == "x"


async def test_cleared_while_on_its_way_then_lost(tmp_path):
    """clear() says "not withdrawn" for a batch on its way: the miner keeps its mark and never says
    it again, so that batch must not be thrown away when the POST then fails."""
    sender = notifier()
    gate = asyncio.Event()
    delivered = []

    async def post(url, json=None, timeout=None, allow_redirects=True):
        if not gate.is_set():
            await gate.wait()
            raise RequestException("down")
        delivered.append(json)
        return FakeResponse(204)

    sender.session.post = post
    assert sender.notify("at_risk", "c1 earned nothing", "c1:stuck")
    task = asyncio.create_task(sender.run())
    try:
        await until(lambda: sender._posting)
        withdrawn = sender.clear("at_risk", "c1:stuck")
        gate.set()
        await asyncio.sleep(0.05)
        assert withdrawn or delivered or sender._retry or sender._posting
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
