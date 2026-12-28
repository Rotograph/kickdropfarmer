"""A message that needs the owner is never lost while the process runs."""

import asyncio
import json
import logging
import time
from datetime import timedelta

import pytest
from curl_cffi.requests.exceptions import RequestException

from src.discord import LASTING, MAX_PENDING, QUEUE_SIZE, REFUSED_RETRY, RETRY_DELAY
from tests.test_dev_server import dev  # noqa: F401  (fixture)
from tests.test_discord import TOKEN, URL, FakeResponse, FakeSession, drain, notifier
from tests.test_discord_events import wired
from tests.test_discord_risk import risk_miner, spec
from tests.test_miner import COOKIES, FakeAPI, build, camp, running, until


class Clock:
    """A fake clock and sleep: an hour passes only when the test says so."""

    def __init__(self):
        self.now, self.waits, self._gate = 0.0, [], asyncio.Event()

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.waits.append(seconds)
        end = self.now + seconds
        while self.now < end:
            await self._gate.wait()

    def advance(self, seconds):
        self.now += seconds
        self._gate.set()
        self._gate = asyncio.Event()


def timed(*answers, **events):
    clock = Clock()
    sender = notifier(*answers, sleep=clock.sleep, **events)
    sender.monotonic = clock
    return sender, clock


def texts(sender, start=0):
    return [e["description"] for _, body in sender.session.posts[start:] for e in body["embeds"]]


def pending(sender):
    return [m[1] for m in (*sender._retry, *sender.queue._queue)]


class sending:
    """The sender task for the length of the block."""

    def __init__(self, sender):
        self.sender = sender

    async def __aenter__(self):
        self.task = asyncio.create_task(self.sender.run())
        return self.task

    async def __aexit__(self, *error):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


async def quiet():
    await asyncio.sleep(0.03)


@pytest.mark.parametrize("event", ["claimed", "signed_out", "needs_link", "at_risk"])
async def test_a_lasting_message_is_posted_until_discord_takes_it(event):
    sender = notifier(*[503] * 5, 204)
    sender.notify(event, "one", "k")
    await drain(sender, 6)
    assert len(sender.session.posts) == 6 and sender.dropped == 0 and not pending(sender)


@pytest.mark.parametrize("answer", [RequestException("boom"), ValueError("boom")])
async def test_an_unreachable_discord_keeps_the_alert(answer):
    sender = notifier(answer, answer, answer, 204)
    sender.notify("signed_out", "one", "session")
    await drain(sender, 4)
    assert len(sender.session.posts) == 4 and sender.dropped == 0 and not pending(sender)


@pytest.mark.parametrize("status", [401, 403, 404])
@pytest.mark.parametrize("event", ["claimed", "signed_out", "needs_link", "at_risk"])
async def test_a_refused_webhook_is_probed_after_an_hour(status, event):
    sender, clock = timed(status, 204)
    sender.notify(event, "one", "k")
    async with sending(sender):
        await until(lambda: clock.waits)
        assert REFUSED_RETRY == 3600 and clock.waits == [3600]
        clock.advance(3599)
        await quiet()
        assert len(sender.session.posts) == 1 and sender.status()["failing"] == status
        clock.advance(1)
        await until(lambda: len(sender.session.posts) == 2)
        await quiet()
    assert texts(sender, 1) == ["one"] and sender.failing == 0 and not pending(sender)


@pytest.mark.parametrize(
    "answer", [404, 503, FakeResponse(429, {"retry_after": 60}), RequestException("boom")]
)
async def test_a_probe_that_fails_waits_another_hour(answer):
    sender, clock = timed(404, answer, answer, 204)
    sender.notify("signed_out", "one", "session")
    async with sending(sender):
        for posts in (1, 2, 3):
            await until(lambda want=posts: len(sender.session.posts) >= want)
            await quiet()
            assert len(sender.session.posts) == posts and sender.failing == 404
            clock.advance(3599)
            await quiet()
            assert len(sender.session.posts) == posts
            clock.advance(1)
        await until(lambda: sender.failing == 0)
    assert pending(sender) == []


async def test_a_message_raised_while_failing_waits_for_the_probe():
    sender, clock = timed(404, 204, new_campaign=True)
    sender.notify("claimed", "one", "r1")
    async with sending(sender):
        await until(lambda: clock.waits)
        assert sender.notify("signed_out", "two", "session") is True
        assert sender.notify("signed_out", "two", "session") is False  # once per key
        assert sender.notify("new_campaign", "no", "k") is False
        await quiet()
        assert len(sender.session.posts) == 1 and sender.failing == 404
        clock.advance(REFUSED_RETRY)
        await until(lambda: sender.failing == 0)
        await quiet()
    assert texts(sender, 1) == ["one", "two"] and sender.dropped == 0


async def test_a_message_raised_after_the_hour_goes_at_once():
    sender, clock = timed(404)
    assert (await sender.test())["result"] == "rejected"
    clock.advance(REFUSED_RETRY)
    async with sending(sender):
        sender.notify("needs_link", "late", "c1")
        await until(lambda: len(sender.session.posts) == 2)
    assert texts(sender, 1) == ["late"]


async def test_a_rejected_test_while_waiting_starts_the_hour_again():
    sender, clock = timed(404, 404, 204)
    sender.notify("claimed", "one", "r1")
    async with sending(sender):
        await until(lambda: clock.waits)
        clock.advance(1800)
        await sender.test()
        clock.advance(1800)
        await quiet()
        assert len(sender.session.posts) == 2
        clock.advance(1800)
        await until(lambda: len(sender.session.posts) == 3)
    assert texts(sender, 2) == ["one"]


async def test_non_lasting_messages_queued_before_the_refusal_are_not_sent_late():
    sender, clock = timed(404, 204, wont_finish=True)
    sender.notify("claimed", "one", "r1")
    for i in range(12):  # more than one batch: some are still queued when the 404 arrives
        sender.notify("wont_finish", "stale", f"c{i}")
    async with sending(sender):
        await until(lambda: clock.waits)
        assert pending(sender) == ["one"]
        clock.advance(REFUSED_RETRY)
        await until(lambda: sender.failing == 0)
        await quiet()
    assert texts(sender, 1) == ["one"] and sender.dropped == 0


@pytest.mark.parametrize("event", ["claimed", "signed_out"])
async def test_a_good_test_message_sends_what_waits_at_once(event):
    sender, clock = timed(404, 204, 204)
    sender.notify(event, "one", "k")
    async with sending(sender):
        await until(lambda: clock.waits)
        assert (await sender.test())["result"] == "ok"
        await until(lambda: len(sender.session.posts) == 3)
    assert texts(sender, 2) == ["one"] and sender.failing == 0


async def test_a_good_test_message_ends_the_retry_delay_too():
    sender, clock = timed(503, 204, 204)
    sender.notify("signed_out", "one", "session")
    async with sending(sender):
        await until(lambda: clock.waits == [RETRY_DELAY])
        await sender.test()
        await until(lambda: len(sender.session.posts) == 3)
    assert texts(sender, 2) == ["one"]


async def test_a_new_url_sends_what_waits_at_once(tmp_path):
    miner = wired(tmp_path, FakeAPI([camp("c1")]))
    clock, sender = Clock(), miner.discord
    sender.sleep, sender.monotonic = clock.sleep, clock
    sender.session = FakeSession(404)
    sender.notify("signed_out", "one", "session")
    other = URL.replace("123456789012345678", "9")
    async with sending(sender):
        await until(lambda: clock.waits)
        miner.set_discord(url=other)
        await until(lambda: len(sender.session.posts) == 2)
    assert sender.session.posts[1][0] == other and texts(sender, 1) == ["one"]
    assert sender.failing == 0


async def test_an_answer_for_the_old_url_does_not_refuse_the_new_one():
    sender, clock = timed()
    other = URL.replace("123456789012345678", "9")
    real = sender.session.post

    async def post(url, **kwargs):
        response = await real(url, **kwargs)
        if url != URL:
            return response
        sender.settings.discord_url = other  # the owner saves a new one while this is on its way
        sender.reset()
        return FakeResponse(404)

    sender.session.post = post
    sender.notify("claimed", "one", "r1")
    async with sending(sender):
        await until(lambda: len(sender.session.posts) == 2)
        await quiet()
    assert sender.failing == 0 and sender.session.posts[1][0] == other and not pending(sender)


async def test_the_webhook_url_stays_out_of_the_log(caplog):
    sender, clock = timed(404, RequestException(URL), ValueError(URL), 204)
    sender.notify("claimed", "one", "r1")
    with caplog.at_level(logging.DEBUG):
        async with sending(sender):
            for posts in (1, 2, 3, 4):
                await until(lambda want=posts: len(sender.session.posts) >= want)
                await quiet()
                clock.advance(REFUSED_RETRY)
    assert caplog.text and URL not in caplog.text and TOKEN not in caplog.text


async def test_clear_withdraws_an_undelivered_alert():
    sender = notifier()
    for event in ("signed_out", "needs_link", "at_risk"):
        sender.notify(event, event, "k")
    sender.notify("needs_link", "other", "k2")
    sender.notify("claimed", "claim", "k")
    for event in ("signed_out", "needs_link", "at_risk", "claimed"):
        sender.clear(event, "k")
    assert pending(sender) == ["other", "claim"]  # a claim is never withdrawn
    await drain(sender, 1)
    assert texts(sender) == ["other", "claim"]


@pytest.mark.parametrize("status", [503, 404])
async def test_clear_withdraws_an_alert_that_waits_for_a_retry(status):
    sender, clock = timed(status, 204)
    sender.notify("signed_out", "one", "session")
    async with sending(sender):
        await until(lambda: clock.waits)
        sender.clear("signed_out", "session")
        clock.advance(REFUSED_RETRY)
        await quiet()
    assert len(sender.session.posts) == 1 and not pending(sender) and sender.dropped == 0


@pytest.mark.parametrize("status", [503, 404])
async def test_clear_during_a_post_stops_the_retry(status):
    sender, clock = timed()
    real = sender.session.post

    async def post(url, **kwargs):
        await real(url, **kwargs)
        sender.clear("signed_out", "session")  # signed in while this one was on its way
        return FakeResponse(status)

    sender.session.post = post
    sender.notify("signed_out", "one", "session")
    async with sending(sender):
        await until(lambda: len(sender.session.posts) == 1)
        await quiet()
        clock.advance(REFUSED_RETRY)
        await quiet()
    assert len(sender.session.posts) == 1 and not pending(sender) and sender.dropped == 0


async def test_rearm_keeps_the_waiting_alert_and_queues_the_newer_one():
    sender = notifier()
    sender.notify("at_risk", "first cause", "c1")
    sender.rearm("at_risk", "c1")
    assert sender.notify("at_risk", "second cause", "c1") is True
    assert pending(sender) == ["first cause", "second cause"]


async def test_order_and_batches_survive_a_refusal():
    sender, clock = timed(404)
    want = []
    for i in range(12):
        event = "needs_link" if i % 3 == 0 else "claimed"
        sender.notify(event, f"m{i}", f"k{i}")
        want.append(f"m{i}")
    async with sending(sender):
        await until(lambda: clock.waits)
        sender.notify("claimed", "m12", "k12")
        clock.advance(REFUSED_RETRY)
        await until(lambda: len(sender.session.posts) == 3)
        await quiet()
    assert [len(body["embeds"]) for _, body in sender.session.posts] == [10, 10, 3]
    assert texts(sender, 1) == [*want, "m12"]


def test_alerts_never_push_out_a_claim_or_a_sign_out():
    sender = notifier()
    for i in range(QUEUE_SIZE + 5):
        sender.notify("at_risk", "risk", f"c{i}")
    for i in range(MAX_PENDING):
        assert sender.notify("claimed", "claim", f"r{i}") is True
    assert sender.notify("claimed", "claim", "over") is False
    assert sender.notify("signed_out", "out", "session") is False  # the claims fill it
    sender.queue.get_nowait()
    assert sender.queue.qsize() == MAX_PENDING + QUEUE_SIZE - 1
    fresh = notifier()
    for i in range(QUEUE_SIZE):
        fresh.notify("at_risk", "risk", f"c{i}")
    assert fresh.notify("signed_out", "out", "session") is True


def test_the_backlog_stays_bounded_while_failing():
    sender = notifier()
    sender.failing = 404
    for i in range(MAX_PENDING + 50):
        sender.notify("claimed", "claim", f"r{i}")
        sender.notify("needs_link", "link", f"c{i}")
    assert sender.queue.qsize() <= MAX_PENDING + QUEUE_SIZE


async def test_shutdown_does_not_wait_out_the_hour():
    sender, clock = timed(404)
    sender.notify("claimed", "one", "r1")
    task = asyncio.create_task(sender.run())
    await until(lambda: clock.waits)
    task.cancel()
    async with asyncio.timeout(0.5):
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


def signed_out_posts(miner):
    return [
        body
        for _, body in miner.discord.session.posts
        if body["embeds"][0]["title"] == "Signed out"
    ]


def fresh_miner(tmp_path, **settings):
    miner = build(tmp_path, FakeAPI([camp("c1")]), session=False)
    miner.discord.session = FakeSession()
    for name, value in {"discord_url": URL, **settings}.items():
        setattr(miner.settings, name, value)
    return miner


async def test_a_start_without_a_session_says_so_once(tmp_path):
    miner = fresh_miner(tmp_path)
    async with running(miner):
        await until(lambda: miner.discord.session.posts)
        miner.wake()
        await quiet()
    [body] = signed_out_posts(miner)
    assert "Sign in on the dashboard" in body["embeds"][0]["description"]
    assert miner.state == "needs_login"


@pytest.mark.parametrize("settings", [{"discord_url": ""}, {"mining_enabled": False}])
async def test_a_start_without_a_session_stays_quiet(tmp_path, settings):
    miner = fresh_miner(tmp_path, **settings)
    async with running(miner):
        await until(lambda: miner.state in ("needs_login", "stopped"))
        await quiet()
    assert miner.discord.session.posts == [] and miner.discord.queue.empty()


async def test_signing_out_by_hand_says_nothing(tmp_path):
    miner = wired(tmp_path, FakeAPI([camp("c1")]))
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await miner.logout()
        await until(lambda: miner.state == "needs_login")
        await quiet()
    assert signed_out_posts(miner) == []


@pytest.mark.parametrize("renewed", [False, True])
async def test_a_new_sign_in_withdraws_the_waiting_message(tmp_path, renewed):
    miner = fresh_miner(tmp_path)
    miner.discord.notify("signed_out", "Sign in on the dashboard.", "session")
    cookies = json.loads(json.dumps(COOKIES))
    await miner._accept(cookies, renewed=renewed)  # no refresh needed: Kick took the cookies
    assert miner.discord.queue.empty()


OTHER = URL.replace("123456789012345678", "9")


def timed_miner(tmp_path, *answers, **events):
    miner = wired(tmp_path, FakeAPI([camp("c1")]), **events)
    clock = Clock()
    miner.discord.sleep, miner.discord.monotonic = clock.sleep, clock
    miner.discord.session = FakeSession(*answers)
    return miner, clock


@pytest.mark.parametrize("answer", [404, 503])
async def test_without_a_url_what_must_arrive_stays_in_line(tmp_path, answer):
    miner, clock = timed_miner(tmp_path, answer, wont_finish=True)
    sender = miner.discord
    sender.notify("needs_link", "link", "c1")
    sender.notify("claimed", "claim", "r1")
    async with sending(sender):
        await until(lambda: clock.waits)
        sender.queue.put_nowait(({"embeds": []}, "stale", "wont_finish", 0))
        loops, real = [], sender._next_batch

        async def counted():
            loops.append(1)
            return await real()

        sender._next_batch = counted
        miner.set_discord(remove=True)
        await quiet()
        clock.advance(10 * REFUSED_RETRY)
        await quiet()
        assert len(loops) <= 2 and len(sender.session.posts) == 1  # it waits, it does not spin
        assert pending(sender) == ["link", "claim"]
        miner.set_discord(url=OTHER)
        await until(lambda: len(sender.session.posts) == 2)
        await quiet()
    assert sender.session.posts[1][0] == OTHER and texts(sender, 1) == ["link", "claim"]
    assert sender.dropped == 0 and not pending(sender)


async def test_a_url_removed_during_a_post_keeps_the_alert_only(tmp_path):
    miner, clock = timed_miner(tmp_path, wont_finish=True)
    sender = miner.discord
    real = sender.session.post

    async def post(url, **kwargs):
        response = await real(url, **kwargs)
        if len(sender.session.posts) > 1:
            return response
        miner.set_discord(remove=True)
        return FakeResponse(503)

    sender.session.post = post
    sender.notify("signed_out", "one", "session")
    sender.notify("wont_finish", "stale", "c1")
    async with sending(sender):
        await until(lambda: len(sender.session.posts) == 1)
        await quiet()
        assert pending(sender) == ["one"]
        miner.set_discord(url=OTHER)
        await until(lambda: len(sender.session.posts) == 2)
    assert texts(sender, 1) == ["one"]


async def test_shutdown_is_free_while_there_is_no_url():
    sender, clock = timed()
    sender.notify("claimed", "one", "r1")
    sender.settings.discord_url = ""
    task = asyncio.create_task(sender.run())
    await quiet()
    task.cancel()
    async with asyncio.timeout(0.5):
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and pending(sender) == ["one"]


@pytest.mark.parametrize("event", ["claimed", "needs_link", "at_risk", "wont_finish"])
async def test_a_switched_off_event_stops_waiting(tmp_path, event):
    miner, clock = timed_miner(tmp_path, 503, wont_finish=True)
    sender = miner.discord
    sender.notify(event, "gone", "k")
    sender.notify("signed_out", "stays", "session")
    async with sending(sender):
        await until(lambda: clock.waits)
        miner.set_discord(events={event: False})
        clock.advance(RETRY_DELAY)
        await until(lambda: len(sender.session.posts) == 2)
        await quiet()
        assert texts(sender, 1) == ["stays"] and sender.dropped == 0
        miner.set_discord(events={event: True})
        assert sender.notify(event, "again", "k") is True


async def test_an_event_switched_off_during_a_post_is_not_retried(tmp_path):
    miner, clock = timed_miner(tmp_path)
    sender = miner.discord
    real = sender.session.post

    async def post(url, **kwargs):
        await real(url, **kwargs)
        miner.set_discord(events={"at_risk": False})
        return FakeResponse(503)

    sender.session.post = post
    sender.notify("at_risk", "gone", "c1")
    async with sending(sender):
        await until(lambda: len(sender.session.posts) == 1)
        await quiet()
        clock.advance(RETRY_DELAY)
        await quiet()
    assert len(sender.session.posts) == 1 and not pending(sender) and sender.dropped == 0


def test_at_risk_switched_on_again_reports_again(tmp_path):
    campaign = spec("c1", 60, 600)
    miner = risk_miner(tmp_path, campaign)
    for enabled in (True, False, True):
        miner.set_discord(events={"at_risk": enabled})
        miner._at_risk(campaign, "no_channel", "no live channel.", "c160")
        assert len(pending(miner.discord)) == int(enabled)


async def test_a_test_answer_for_the_old_url_marks_nothing():
    sender, clock = timed()
    real = sender.session.post

    async def post(url, **kwargs):
        await real(url, **kwargs)
        sender.settings.discord_url = OTHER  # saved while the test message is on its way
        sender.reset()
        return FakeResponse(404)

    sender.session.post = post
    assert (await sender.test())["result"] == "rejected"
    assert sender.failing == 0 and sender.notify("kick_trouble", "trouble", "k") is True


async def test_a_webhook_saved_after_a_start_without_a_session_hears_about_it(tmp_path):
    miner = fresh_miner(tmp_path, discord_url="")
    async with running(miner):
        await until(lambda: miner.state == "needs_login")
        miner.set_discord(url=URL)
        await until(lambda: miner.discord.session.posts)
        miner.set_discord(url=OTHER)
        await quiet()
    [body] = signed_out_posts(miner)  # once: the same key
    assert "Sign in on the dashboard" in body["embeds"][0]["description"]


@pytest.mark.parametrize(("mining", "session"), [(False, False), (True, True)])
def test_saving_a_webhook_speaks_only_of_a_missing_session(tmp_path, mining, session):
    miner = build(tmp_path, FakeAPI([camp("c1")]), session=session)
    miner.settings.mining_enabled = mining
    miner.set_discord(url=URL)
    assert not pending(miner.discord)


@pytest.mark.parametrize("status", [413, 422])
async def test_a_batch_discord_will_not_take_is_split(status):
    sender = notifier(status, 204, 204, status)  # the last one is the bad one
    for i in range(3):
        sender.notify("needs_link", f"m{i}", f"c{i}")
    await drain(sender, 4)
    assert [len(body["embeds"]) for _, body in sender.session.posts] == [3, 1, 1, 1]
    assert texts(sender)[3:] == ["m0", "m1", "m2"] and sender.dropped == 1
    assert not pending(sender) and sender.failing == 0


@pytest.mark.parametrize("status", [302, 408, 425])
@pytest.mark.parametrize("event", sorted(LASTING))
async def test_an_answer_that_is_not_about_the_message_keeps_it(event, status):
    sender = notifier(status, status, 204)
    sender.notify(event, "one", "k")
    await drain(sender, 3)
    assert texts(sender) == ["one"] * 3 and sender.dropped == 0 and not pending(sender)


async def test_the_card_counts_what_waits_for_discord():
    sender, clock = timed(503, 503, 204)
    seen = []
    sender.on_change = lambda: seen.append(sender.status()["waiting"])
    sender.notify("signed_out", "one", "session")
    assert sender.status()["waiting"] == 0  # not tried yet
    async with sending(sender):
        for tries in (1, 2):
            await until(lambda n=tries: len(clock.waits) == n)
            assert sender.status()["waiting"] == 1
            clock.advance(RETRY_DELAY)
        await until(lambda: len(sender.session.posts) == 3)
        await quiet()
    assert seen == [1, 1, 0]


async def test_a_refusal_ends_after_an_hour_with_nothing_waiting():
    sender, clock = timed(403, 204, new_campaign=True)
    sender.notify("new_campaign", "won", "b1")
    async with sending(sender):
        await until(lambda: sender.failing == 403)
        clock.advance(REFUSED_RETRY - 1)
        assert sender.notify("new_campaign", "lost", "b2") is False
        clock.advance(1)
        assert sender.notify("new_campaign", "lost", "b2") is True
        await until(lambda: sender.failing == 0)
    assert texts(sender) == ["won", "lost"]


async def test_signing_out_withdraws_what_waits_about_that_account(tmp_path):
    miner, clock = timed_miner(tmp_path, 404)
    miner.campaigns = [camp("c1")]
    for event, key in [
        ("claimed", "r1"),
        ("needs_link", "gone"),  # not listed any more
        ("at_risk", "c1"),
        ("kick_trouble", "403"),
        ("signed_out", "expiry"),
    ]:
        miner.discord.notify(event, event, key)
    miner.discord.rearm("at_risk", "c1")
    miner.discord.notify("at_risk", "a newer cause", "c1")
    async with sending(miner.discord):
        await until(lambda: clock.waits)
        assert miner.discord.status()["waiting"] == 6
        await miner.logout()
        assert pending(miner.discord) == ["claimed"]


def test_the_dev_server_can_switch_an_alert_off(dev, tmp_path):  # noqa: F811
    miner = dev["FakeMiner"](tmp_path, 8081)  # it borrows set_discord from Miner
    miner.set_discord(url=URL, events={"at_risk": False})
    assert miner.settings.discord_events["at_risk"] is False


@pytest.mark.parametrize("renewed", [False, True])
async def test_only_a_new_sign_in_withdraws_the_expiry_warning(tmp_path, renewed):
    miner = wired(tmp_path, FakeAPI([camp("c1")]))
    soon = (miner.now() + timedelta(days=1)).timestamp()
    cookies = [{**cookie, "expires": soon} for cookie in COOKIES]
    miner.sessions.stage(cookies)
    miner._warn_expiry()
    assert len(pending(miner.discord)) == 1
    await miner._accept([dict(cookie) for cookie in cookies], renewed=renewed)
    assert len(pending(miner.discord)) == int(renewed)  # a renewal keeps it
    miner._warn_expiry()
    assert len(pending(miner.discord)) == 1  # and after a sign-in it is said again


async def test_the_miner_stops_at_once_while_the_webhook_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("src.miner.DRAIN", 5.0)
    miner = wired(tmp_path, FakeAPI([camp("c1")]))
    miner.discord.session = FakeSession(404)
    miner.discord.notify("claimed", "one", "r1")
    async with running(miner):
        await until(lambda: miner.discord.failing and miner.state == "watching")
        assert pending(miner.discord) == ["one"]
        started = time.monotonic()
    assert time.monotonic() - started < 1
