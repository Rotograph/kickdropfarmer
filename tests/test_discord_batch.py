import asyncio
import json
import logging

import pytest
from curl_cffi.requests.exceptions import RequestException

from src.config import Settings
from src.discord import (
    MAX_DROPPED,
    MAX_PENDING,
    MAX_SENT,
    QUEUE_SIZE,
    RETRY_DELAY,
    valid_mention,
)
from src.kick.http import KickError
from src.web.state import LogBuffer
from tests.test_discord import URL, FakeResponse, drain, notifier
from tests.test_discord_events import settle, wired
from tests.test_miner import FakeAPI, build, camp, frozen_clock, running, until


USER = "123456789012345678"
ROLE = "&987654321098765432"


def sizes(sender):
    return [len(body["embeds"]) for _, body in sender.session.posts]


def embed_chars(embed):
    parts = [embed.get("title", ""), embed.get("description", ""), embed["footer"]["text"]]
    parts += [x for f in embed.get("fields", []) for x in (f["name"], f["value"])]
    return sum(len(p) for p in parts)


def test_queue_size_is_100():
    assert QUEUE_SIZE == 100


async def test_claimed_survives_burst():
    sender = notifier()
    for i in range(30):
        assert sender.notify("claimed", f"m{i}", f"r{i}") is True
    assert sender.queue.qsize() == 30 and sender.dropped == 0
    await drain(sender, 3)
    assert len(sender.session.posts) <= 3 and sum(sizes(sender)) == 30


async def test_claims_are_never_dropped_by_a_full_queue():
    sender = notifier()
    for i in range(QUEUE_SIZE):
        sender.notify("needs_link", f"l{i}", f"c{i}")
    assert sender.notify("claimed", "late", "r1") is True
    assert sender.queue.qsize() == QUEUE_SIZE + 1 and sender.dropped == 0


async def test_a_claim_is_refused_only_when_a_long_outage_fills_the_backlog():
    sender = notifier()
    for i in range(MAX_PENDING):
        assert sender.notify("claimed", f"m{i}", f"r{i}") is True
    for _ in range(2):
        assert sender.notify("claimed", "late", "late") is False
    assert sender.queue.qsize() == MAX_PENDING == 500 and sender.dropped == 1
    sender.queue.get_nowait()
    assert sender.notify("claimed", "late", "late") is True  # not remembered as sent


async def test_claims_waiting_for_their_retry_count_towards_the_backlog():
    waiting = asyncio.Event()

    async def sleep(seconds):
        await waiting.wait()

    sender = notifier(500, sleep=sleep)
    for i in range(MAX_PENDING):
        sender.notify("claimed", f"m{i}", f"r{i}")
    task = asyncio.create_task(sender.run())
    try:
        await until(lambda: sender._retry)
        assert sender.queue.qsize() + len(sender._retry) == MAX_PENDING
        assert sender.notify("claimed", "late", "late") is False and sender.dropped == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_a_backlog_is_delivered_in_order_after_an_outage():
    sender = notifier(*[500] * 4)
    for i in range(25):
        sender.notify("claimed", f"c{i}", f"r{i}")
    await drain(sender, 7)
    assert delivered(sender, 4) == [f"c{i}" for i in range(25)]
    assert sender.queue.empty() and not sender._retry


def test_sent_keys_are_bounded_and_a_repeated_one_stays():
    sender = notifier()
    assert sender.notify("needs_link", "x", "repeated") is True
    sender.queue.get_nowait()
    for i in range(MAX_SENT + 50):
        assert sender.notify("claimed", "x", f"r{i}") is True
        sender.queue.get_nowait()
        # the miner repeats this at each refresh: it must not go out again
        assert sender.notify("needs_link", "x", "repeated") is False
    assert len(sender._sent) == MAX_SENT == 2000
    sender.clear("needs_link", "repeated")
    sender.clear("needs_link", "never sent")
    assert sender.notify("needs_link", "x", "repeated") is True


def test_keys_of_dropped_messages_are_bounded():
    sender = notifier()
    for i in range(QUEUE_SIZE):
        sender.notify("needs_link", "x", f"queued{i}")
    for i in range(MAX_DROPPED + 50):
        sender.notify("needs_link", "x", f"d{i}")
    assert len(sender._dropped_keys) == MAX_DROPPED == 1000
    assert sender.dropped == MAX_DROPPED + 50
    sender.notify("needs_link", "x", f"d{MAX_DROPPED + 49}")  # a recent one still counts once
    assert sender.dropped == MAX_DROPPED + 50


async def test_other_events_still_capped():
    sender = notifier()
    for i in range(QUEUE_SIZE + 5):
        sender.notify("needs_link", f"l{i}", f"c{i}")
    assert sender.queue.qsize() == QUEUE_SIZE and sender.status()["dropped"] == 5
    assert sender.notify("needs_link", "again", "c0") is False  # sent before and still pending


def test_notify_says_whether_it_queued():
    off = notifier(claimed=False, new_campaign=True)
    assert off.notify("claimed", "x", "r1") is False
    assert notifier(url="").notify("claimed", "x", "r1") is False
    sender = notifier(new_campaign=True)
    assert sender.notify("claimed", "x", "r1") is True
    assert sender.notify("claimed", "x", "r1") is False  # same key, pending
    sender.failing, sender._retry_at = 404, sender.monotonic() + 9
    assert sender.notify("new_campaign", "y", "r2") is False
    assert sender.notify("claimed", "y", "r2") is True  # kept until the webhook works


async def test_batches_hold_at_most_10_embeds():
    sender = notifier()
    for i in range(25):
        sender.notify("claimed", f"m{i}", f"r{i}")
    await drain(sender, 3)
    assert sizes(sender) == [10, 10, 5]


async def test_batch_stays_under_6000_characters():
    sender = notifier()
    for i in range(8):
        sender.notify("needs_link", "x" * 1500, f"c{i}")
    await drain(sender, 3)
    assert sum(sizes(sender)) == 8 and len(sender.session.posts) >= 3
    for _, body in sender.session.posts:
        assert sum(embed_chars(e) for e in body["embeds"]) <= 6000


async def test_batch_400_falls_back_single():
    sender = notifier(400, 204, 204)
    sender.notify("claimed", "one", "r1")
    sender.notify("claimed", "two", "r2")
    await drain(sender, 3)
    assert sizes(sender) == [2, 1, 1]
    assert [b["embeds"][0]["description"] for _, b in sender.session.posts[1:]] == ["one", "two"]


async def test_network_error_requeues_once():
    sender = notifier(RequestException("boom"), 204)
    sender.notify("claimed", "one", "r1")
    await drain(sender, 2)
    assert sizes(sender) == [1, 1] and sender.queue.empty()
    assert sender.session.posts[0][1]["embeds"][0]["description"] == "one"


def delivered(sender, failed):
    """Texts of the embeds in the POSTs after the `failed` ones, in order."""
    return [e["description"] for _, body in sender.session.posts[failed:] for e in body["embeds"]]


async def test_network_error_twice_still_delivers_a_claim(caplog):
    sender = notifier(RequestException(URL), RequestException(URL), 204)
    sender.notify("claimed", "one", "r1")
    with caplog.at_level(logging.WARNING):
        await drain(sender, 3)
    assert delivered(sender, 2) == ["one"] and sender.dropped == 0
    assert URL not in caplog.text


@pytest.mark.parametrize(
    ("answers", "count"),
    [
        ([500, 204], 5),
        ([503, 204], 3),
        ([FakeResponse(429, {"retry_after": 60})] * 2 + [204], 3),
        ([RequestException("a"), RequestException("b"), 204], 3),
    ],
)
async def test_claims_are_retried_until_sent(answers, count):
    sender = notifier(*answers)
    for i in range(count):
        sender.notify("claimed", f"c{i}", f"r{i}")
    await drain(sender, len(answers))
    assert delivered(sender, len(answers) - 1) == [f"c{i}" for i in range(count)]
    assert sender.dropped == 0 and sender.queue.empty() and not sender._retry


async def test_a_failed_first_batch_keeps_the_order():
    sender = notifier(500, 204, 204)
    for i in range(12):
        sender.notify("claimed", f"c{i}", f"r{i}")
    await drain(sender, 3)
    assert delivered(sender, 1) == [f"c{i}" for i in range(12)]


async def test_another_event_is_retried_once_then_dropped_and_counted():
    changes = []
    sender = notifier(500, 500, 204, new_campaign=True)
    sender.on_change = lambda: changes.append(sender.dropped)
    sender.notify("new_campaign", "lost", "b1")
    await drain(sender, 2)
    await asyncio.sleep(0.05)
    assert len(sender.session.posts) == 2 and sender.dropped == 1 and changes[-1] == 1
    assert sender.queue.empty() and not sender._retry


async def test_a_lost_batch_waits_before_it_is_posted_again():
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    sender = notifier(500, 204, sleep=sleep)
    sender.notify("claimed", "one", "r1")
    await drain(sender, 2)
    assert waits == [RETRY_DELAY] and RETRY_DELAY == 60


@pytest.mark.parametrize("lost", [503, RequestException("boom")])
async def test_a_lost_text_fallback_keeps_the_sender_alive_and_the_claim(lost):
    sender = notifier(400, lost, 204, 204)
    sender.notify("claimed", "one", "r1")
    task = asyncio.create_task(sender.run())
    try:
        await until(lambda: len(sender.session.posts) >= 3)
        await asyncio.sleep(0.05)
        assert not task.done() and sender.dropped == 0 and not sender._retry
        assert "one" in json.dumps(sender.session.posts[-1][1])
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_a_batch_400_then_a_lost_fallback_delivers_both():
    sender = notifier(400, 503, 204, 204)
    sender.notify("claimed", "one", "r1")
    sender.notify("claimed", "two", "r2")
    task = asyncio.create_task(sender.run())
    try:
        await until(lambda: len(sender.session.posts) >= 4)
        await asyncio.sleep(0.05)
        assert not task.done()
        sent = json.dumps([body for _, body in sender.session.posts[2:]])
        assert "one" in sent and "two" in sent and sender.dropped == 0
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_the_sender_outlives_a_malformed_queue_item():
    sender = notifier(204)
    sender.queue.put_nowait(({"content": "x"}, "x", "claimed", 0))
    task = asyncio.create_task(sender.run())
    try:
        await until(lambda: len(sender.session.posts) >= 1)
        assert not task.done()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_another_4xx_counts_as_dropped():
    changes = []
    sender = notifier(422)
    sender.on_change = lambda: changes.append(sender.dropped)
    sender.notify("claimed", "one", "r1")
    await drain(sender, 1)
    assert sender.dropped == 1 and changes == [1] and sender.failing == 0 and not sender._retry


def queued_bodies(sender):
    return [sender.queue.get_nowait()[0] for _ in range(sender.queue.qsize())]


@pytest.mark.parametrize(
    ("mention", "content", "allowed"),
    [(USER, f"<@{USER}>", {"users": [USER]}), (ROLE, f"<@{ROLE}>", {"roles": [ROLE[1:]]})],
)
def test_mention_only_listed_events(mention, content, allowed):
    sender = notifier(wont_finish=True)
    sender.settings.discord_mention = mention
    for event in ("signed_out", "needs_link", "at_risk"):
        sender.notify(event, "x", event)
    for event in ("claimed", "wont_finish", "kick_trouble"):
        sender.notify(event, "x", event)
    bodies = queued_bodies(sender)
    assert [(b.get("content"), b["allowed_mentions"]) for b in bodies[:3]] == [
        (content, allowed)
    ] * 3
    assert all("content" not in b and b["allowed_mentions"] == {"parse": []} for b in bodies[3:])


def test_no_mention_without_a_setting():
    sender = notifier()
    sender.notify("needs_link", "x", "c1")
    [body] = queued_bodies(sender)
    assert "content" not in body and body["allowed_mentions"] == {"parse": []}


async def test_mixed_batch_carries_the_mention_and_others_do_not():
    sender = notifier()
    sender.settings.discord_mention = USER
    sender.notify("claimed", "c", "r1")
    sender.notify("needs_link", "l", "c1")
    await drain(sender, 1)
    [(_, body)] = sender.session.posts
    assert len(body["embeds"]) == 2
    assert body["content"] == f"<@{USER}>" and body["allowed_mentions"] == {"users": [USER]}
    plain = notifier()
    plain.settings.discord_mention = USER
    plain.notify("claimed", "c", "r1")
    plain.notify("claimed", "d", "r2")
    await drain(plain, 1)
    [(_, body)] = plain.session.posts
    assert "content" not in body and body["allowed_mentions"] == {"parse": []}


async def test_text_fallback_keeps_the_mention():
    sender = notifier(400, 204)
    sender.settings.discord_mention = USER
    sender.notify("needs_link", "link it", "c1")
    await drain(sender, 2)
    plain = sender.session.posts[1][1]
    assert "embeds" not in plain and plain["allowed_mentions"] == {"users": [USER]}
    assert plain["content"].startswith(f"<@{USER}>") and "link it" in plain["content"]


@pytest.mark.parametrize(
    "value", [USER, ROLE, f" {USER} ", "1" * 17, "1" * 20, "&" + "1" * 17, "&" + "1" * 20]
)
def test_valid_mentions(value):
    assert valid_mention(value) == value.strip()


@pytest.mark.parametrize(
    "value",
    [
        "",
        "everyone",
        "@everyone",
        "@here",
        "<@&&" + "1" * 17 + ">",
        "<@" + "1" * 17,
        "<" + "1" * 17 + ">",
    ]
    + ["<@ " + "1" * 17 + ">", "<@!&" + "1" * 17 + ">", "<@12>", "123", "1" * 21, "1" * 16]
    + ["&&" + "1" * 17, "&", "12345678901234567a", "1234567890123456٣", 5, None],
)
def test_invalid_mentions(value):
    assert valid_mention(value) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [(f"<@{USER}>", USER), (f"<@!{USER}>", USER), (f"<@{ROLE}>", ROLE), (f"  <@{USER}> ", USER)],
)
def test_copied_mentions_are_reduced_to_the_id(value, expected):
    assert valid_mention(value) == expected


def test_settings_drop_a_bad_mention_without_logging_it(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        settings = Settings(discord_mention="@everyone-secret-9")
    assert settings.discord_mention == ""
    assert "secret-9" not in caplog.text and "Ignoring invalid discord_mention" in caplog.text
    assert Settings(discord_mention=f" {USER} ").discord_mention == USER
    assert Settings().discord_mention == ""
    path = tmp_path / "s.json"
    Settings(discord_mention=ROLE).save(path)
    assert Settings.load(path).discord_mention == ROLE


def test_route_saves_mention(client, fake_miner):
    response = client.post("/api/settings/discord", json={"mention": f" {USER} "})
    assert response.status_code == 200
    assert fake_miner.calls == [("set_discord", None, None, False, USER)]


@pytest.mark.parametrize(
    ("raw", "stored", "content", "allowed"),
    [
        (f"<@{USER}>", USER, f"<@{USER}>", {"users": [USER]}),
        (f"<@!{USER}>", USER, f"<@{USER}>", {"users": [USER]}),
        (f"<@{ROLE}>", ROLE, f"<@{ROLE}>", {"roles": [ROLE[1:]]}),
    ],
)
def test_route_stores_a_copied_mention_as_the_bare_id(
    client, fake_miner, raw, stored, content, allowed
):
    from src.discord import payload

    assert client.post("/api/settings/discord", json={"mention": raw}).status_code == 200
    assert fake_miner.calls == [("set_discord", None, None, False, stored)]
    body = payload("at_risk", "x", fake_miner.calls[0][4])
    assert body["content"] == content and body["allowed_mentions"] == allowed


def test_route_empty_mention_clears_and_absent_keeps(client, fake_miner):
    client.post("/api/settings/discord", json={"mention": "  "})
    client.post("/api/settings/discord", json={"events": {"claimed": True}})
    assert [c[4] for c in fake_miner.calls] == ["", None]


@pytest.mark.parametrize("bad", ["@everyone", "everyone", "123", "&", "<@123>"])
def test_invalid_mention_rejected(client, fake_miner, bad):
    response = client.post("/api/settings/discord", json={"mention": bad})
    assert response.status_code == 400 and response.json() == {"detail": "invalid_mention"}
    assert bad not in response.text and fake_miner.calls == []


def test_status_shows_only_the_last_4_of_a_mention(fake_miner, fake_login):
    from src.web.state import snapshot

    fake_miner.settings.discord_mention = USER
    block = snapshot(fake_miner, fake_login, LogBuffer())["discord"]
    assert block["mention"] is True and block["mention_hint"] == USER[-4:]
    assert USER not in str(block)


def test_set_discord_mention_saves_and_rolls_back(tmp_path, monkeypatch):
    miner = build(tmp_path, FakeAPI([]))
    miner.set_discord(mention=ROLE)
    assert miner.settings.discord_mention == ROLE
    miner.set_discord(events={"claimed": True})
    assert miner.settings.discord_mention == ROLE  # None keeps it
    miner.set_discord(mention="")
    assert miner.settings.discord_mention == ""
    miner.settings.discord_mention = USER

    def boom(path):
        raise OSError("disk")

    monkeypatch.setattr(miner.settings, "save", boom)
    with pytest.raises(OSError):
        miner.set_discord(mention=ROLE)
    assert miner.settings.discord_mention == USER


async def test_a_claim_survives_an_unexpected_send_error():
    sender = notifier(ValueError("boom"), 204)
    sender.notify("claimed", "one", "r1")
    task = asyncio.create_task(sender.run())
    try:
        await until(lambda: len(sender.session.posts) >= 2)
        await asyncio.sleep(0.02)
        assert not task.done() and not sender._retry
        assert sender.dropped == 0 and len(sender.session.posts) == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert sizes(sender) == [1, 1]  # the same claim twice
    assert sender.queue.empty()


async def test_a_non_claim_is_dropped_after_an_unexpected_send_error():
    sender = notifier(ValueError("boom"), ValueError("boom"), new_campaign=True)
    sender.notify("new_campaign", "two", "r2")
    task = asyncio.create_task(sender.run())
    try:
        await until(lambda: len(sender.session.posts) >= 2)
        await asyncio.sleep(0.02)
        assert not task.done() and sender.dropped == 1 and not sender._retry
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def trouble(miner):
    return [
        p["embeds"][0]["description"]
        for p in queued_payloads(miner)
        if p["embeds"][0]["title"] == "Kick trouble"
    ]


def queued_payloads(miner):
    return [m[0] for m in list(miner.discord.queue._queue)]


def trouble_miner(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.settings.discord_url = URL
    frozen_clock(miner)
    return miner


async def test_kick_trouble_after_30_min(tmp_path):
    miner = trouble_miner(tmp_path)
    miner._check_kick_trouble()  # mining is active from here
    miner.clock[0] = 1799
    miner._check_kick_trouble()
    assert trouble(miner) == []
    miner.clock[0] = 1800
    miner._check_kick_trouble()
    miner._check_kick_trouble()  # sent once
    assert len(trouble(miner)) == 1
    await miner._refresh()  # the next good refresh withdraws it
    assert trouble(miner) == []
    miner.clock[0] = 1800 + 1799
    miner._check_kick_trouble()
    assert trouble(miner) == []
    miner.clock[0] = 1800 + 1800
    miner._check_kick_trouble()
    assert len(trouble(miner)) == 1


async def test_kick_trouble_not_right_after_a_resume(tmp_path):
    miner = trouble_miner(tmp_path)
    miner._check_kick_trouble()
    miner.settings.paused_until = "2026-10-15T13:00:00+00:00"  # later than the test's now
    async with running(miner):
        await until(lambda: miner.state == "paused")
        assert miner._active_since is None  # a pause ends the measured time
        miner.clock[0] = 7200  # the pause was long; resuming is not trouble
        miner.settings.paused_until = ""
        miner._check_kick_trouble()
    assert trouble(miner) == []


async def test_kick_trouble_switch_off_sends_nothing(tmp_path):
    miner = trouble_miner(tmp_path)
    miner.settings.discord_events["kick_trouble"] = False
    miner._check_kick_trouble()
    miner.clock[0] = 4000
    miner._check_kick_trouble()
    assert trouble(miner) == []


async def test_a_403_goes_out_as_kick_trouble_without_a_mention(tmp_path):
    miner = build(tmp_path, FakeAPI([camp("c1")]))
    miner.settings.discord_url = URL
    miner.settings.discord_mention = USER
    miner.refresh_every = 0
    frozen_clock(miner)
    await miner._kick_backoff(KickError(403), None)
    miner._pass_done(False)  # a good pass between two tries does not end it
    await miner._kick_backoff(KickError(403), None)  # sent once
    [body] = queued_payloads(miner)
    assert body["embeds"][0]["title"] == "Kick trouble"
    assert "content" not in body and body["allowed_mentions"] == {"parse": []}
    miner.discord.queue.get_nowait()
    miner.clock[0] += 1800  # half an hour without a 403 ends it: the next one is sent again
    miner._pass_done(False)
    await miner._kick_backoff(KickError(403), None)
    assert [b["embeds"][0]["title"] for b in queued_payloads(miner)] == ["Kick trouble"]


async def test_a_sign_out_still_mentions(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = wired(tmp_path, api)
    miner.settings.discord_mention = USER
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.auth_error = True
        await settle(miner, 1)
    [(_, body)] = miner.discord.session.posts
    assert body["embeds"][0]["title"] == "Signed out" and body["content"] == f"<@{USER}>"
