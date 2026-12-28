import asyncio
import contextlib
import gzip
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from curl_cffi import CurlShare
from curl_cffi.requests.exceptions import RequestException

from src.kick.http import CLIENT_TOKEN, AuthError, KickError, KickHTTP, jittered


class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.headers = headers or {}


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)

    async def close(self):
        pass


async def no_sleep(_):
    pass


def client(responses, token="secret-token"):
    session = FakeSession(responses)
    return KickHTTP(lambda: token, session=session, sleep=no_sleep), session


async def test_auth_headers():
    http, session = client([FakeResponse(200, {"ok": 1})])
    assert await http.get_json("https://web.kick.com/x", auth=True) == {"ok": 1}
    headers = session.calls[0][2]["headers"]
    assert headers["Authorization"] == "Bearer secret-token"
    assert headers["X-Client-Token"] == CLIENT_TOKEN
    assert headers["Origin"] == "https://kick.com"


async def test_public_call_has_no_authorization():
    http, session = client([FakeResponse(200, {})])
    await http.get_json("https://web.kick.com/x")
    assert "Authorization" not in session.calls[0][2]["headers"]


async def test_retries_then_succeeds():
    http, session = client([FakeResponse(429, ""), FakeResponse(503, ""), FakeResponse(200, [])])
    assert await http.get_json("https://x") == []
    assert len(session.calls) == 3


async def test_401_is_auth_error_without_retry():
    http, session = client([FakeResponse(401, {})])
    with pytest.raises(AuthError):
        await http.get_json("https://x", auth=True)
    assert len(session.calls) == 1


async def test_403_on_auth_call_is_kick_error_not_auth_error():
    # 403 is Cloudflare or a changed client token, not session expiry
    http, session = client([FakeResponse(403, "")])
    with pytest.raises(KickError) as info:
        await http.get_json("https://x", auth=True)
    assert not isinstance(info.value, AuthError)
    assert len(session.calls) == 1


async def test_html_body_is_kick_error():
    http, _ = client([FakeResponse(200, "<html>challenge</html>")])
    with pytest.raises(KickError):
        await http.get_json("https://x")


async def test_auth_call_without_token_is_auth_error():
    http, session = client([], token=None)
    with pytest.raises(AuthError):
        await http.get_json("https://x", auth=True)
    assert session.calls == []


async def test_error_message_never_contains_token():
    http, _ = client([FakeResponse(500, "")] * 3)
    with pytest.raises(KickError) as info:
        await http.get_json("https://x", auth=True)
    assert "secret-token" not in str(info.value)


class RaisingSession(FakeSession):
    def __init__(self, errors, responses):
        super().__init__(responses)
        self.errors = list(errors)

    async def request(self, method, url, **kwargs):
        if self.errors:
            self.calls.append((method, url, kwargs))
            raise self.errors.pop(0)
        return await super().request(method, url, **kwargs)


async def test_network_error_is_retried():
    session = RaisingSession([RequestException("x")] * 2, [FakeResponse(200, {"ok": 1})])
    http = KickHTTP(lambda: None, session=session, sleep=no_sleep)
    assert await http.get_json("https://x") == {"ok": 1}
    assert len(session.calls) == 3


async def test_programming_error_propagates():
    http = KickHTTP(lambda: None, session=RaisingSession([TypeError("bug")], []), sleep=no_sleep)
    with pytest.raises(TypeError):
        await http.get_json("https://x")


async def test_error_body_is_kept_in_full():
    http, _ = client([FakeResponse(400, "x" * 800)])
    with pytest.raises(KickError) as info:
        await http.get_json("https://x")
    assert len(info.value.body) == 800


async def test_403_is_not_retried():
    http, session = client([FakeResponse(403, "")] * 3)
    with pytest.raises(KickError):
        await http.get_json("https://x")
    assert len(session.calls) == 1


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_post_without_retry_is_sent_once(status):
    http, session = client([FakeResponse(status, "")] * 3)
    with pytest.raises(KickError):
        await http.post_json("https://x", None, retry=False)
    assert len(session.calls) == 1


async def test_extra_headers_apply_to_one_call_only():
    http, session = client([FakeResponse(200, {}), FakeResponse(200, {})])
    await http.get_json("https://x", extra={"x-app-platform": "web"})
    await http.post_json("https://x", None)
    assert session.calls[0][2]["headers"]["x-app-platform"] == "web"
    assert "x-app-platform" not in session.calls[1][2]["headers"]
    assert session.calls[1][2]["json"] is None


def recording_client(responses, **options):
    """A client that records its waits instead of sleeping."""
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    session = FakeSession(responses)
    return KickHTTP(lambda: "t", session=session, sleep=sleep, **options), session, sleeps


def busy(value, status=429):
    return FakeResponse(status, "", {"Retry-After": value})


def http_date(seconds):
    return format_datetime(datetime.now(UTC) + timedelta(seconds=seconds), usegmt=True)


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("value", ["7", "30"])
async def test_a_short_retry_after_is_slept_exactly(status, value):
    http, _, sleeps = recording_client([busy(value, status), FakeResponse(200, {"ok": 1})])
    assert await http.get_json("https://x") == {"ok": 1}
    assert sleeps == [float(value)]


async def test_retry_after_may_be_a_date():
    http, _, sleeps = recording_client([busy(http_date(20)), FakeResponse(200, {})])
    await http.get_json("https://x")
    assert sleeps == [pytest.approx(19.5, abs=1)]  # the date has whole seconds


async def test_a_long_retry_after_ends_the_retries():
    for value, seconds in (("31", 31), ("3600", 3600), (http_date(3600), 3600)):
        http, session, sleeps = recording_client([busy(value)] * 3)
        with pytest.raises(KickError) as info:
            await http.get_json("https://x")
        assert (info.value.status, len(session.calls), sleeps) == (429, 1, [])
        assert info.value.retry_after == pytest.approx(seconds, abs=2)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "soon",
        "5, 10",
        "nan",
        "1e999",
        "0",  # zero and the past ask for no wait: the backoff still applies
        "-5",
        "Wed, 21 Oct 2015 07:28:00 GMT",
        "Sun, 21 Oct 2096 07:28:00",  # no zone
        "Wed, 99 Foo 2026 99:99:99 GMT",
        "Wed, 21 Oct 2026 07:28:00 +9999999999999999",  # OverflowError on Python 3.12
    ],
)
async def test_a_useless_retry_after_leaves_the_backoff(value):
    http, _, sleeps = recording_client([busy(value)] * 2 + [FakeResponse(200, {})], jitter=0)
    await http.get_json("https://x")
    assert sleeps == [1, 2]


async def test_retry_after_counts_for_429_and_503_only():
    http, _, sleeps = recording_client([busy("100", status=500)] * 3, jitter=0)
    with pytest.raises(KickError) as info:
        await http.get_json("https://x")
    assert (sleeps, info.value.retry_after) == ([1, 2], None)


@pytest.mark.parametrize(
    ("responses", "status", "retry_after"),
    [
        ([busy("5"), busy("5"), busy("9")], 429, 9),
        ([busy("5"), FakeResponse(400, "")], 400, None),  # not the wait of an earlier answer
        ([busy("5"), busy("5"), FakeResponse(500, "")], 500, None),
    ],
)
async def test_the_error_has_the_retry_after_of_its_own_answer(responses, status, retry_after):
    http, _, _ = recording_client(responses)
    with pytest.raises(KickError) as info:
        await http.get_json("https://x")
    assert (info.value.status, info.value.retry_after) == (status, retry_after)


async def test_a_network_error_forgets_an_earlier_retry_after():
    class Dropped(FakeSession):
        async def request(self, method, url, **kwargs):
            if self.calls:
                raise RequestException("x")
            return await super().request(method, url, **kwargs)

    http = KickHTTP(lambda: None, session=Dropped([busy("5")]), sleep=no_sleep)
    with pytest.raises(KickError) as info:
        await http.get_json("https://x")
    assert (info.value.status, info.value.retry_after) == (0, None)


async def test_a_post_without_retry_still_reports_retry_after():
    http, session, sleeps = recording_client([busy("5")] * 3)
    with pytest.raises(KickError) as info:
        await http.post_json("https://x", None, retry=False)
    assert (len(session.calls), sleeps, info.value.retry_after) == (1, [], 5)


async def test_the_backoff_is_jittered():
    waits = []
    for _ in range(200):
        http, _, sleeps = recording_client([FakeResponse(500, "")] * 3)
        with pytest.raises(KickError):
            await http.get_json("https://x")
        waits.append(sleeps)
    for found, nominal in zip(zip(*waits, strict=True), (1, 2), strict=True):
        assert 0.8 * nominal <= min(found) < 0.9 * nominal
        assert 1.1 * nominal < max(found) <= 1.2 * nominal


def test_jitter_zero_is_exact():
    assert [jittered(s, 0) for s in (1, 2, 5, 0.05)] == [1, 2, 5, 0.05]


async def test_parallel_calls_queue_up_at_five_per_second():
    http, session, sleeps = recording_client([FakeResponse(200, {})] * 12)
    await asyncio.gather(*(http.get_json("https://x") for _ in range(12)))
    assert len(session.calls) == 12
    assert sleeps == pytest.approx([1] * 5 + [2] * 2, abs=0.5)


async def test_the_rate_limit_is_a_sliding_window(monkeypatch):
    class Clock:
        now = 100.0

        def monotonic(self):
            return self.now

        async def sleep(self, seconds):
            self.now += seconds

    clock, starts = Clock(), []

    class Session(FakeSession):
        async def request(self, method, url, **kwargs):
            starts.append(clock.now)
            return await super().request(method, url, **kwargs)

    monkeypatch.setattr("src.kick.http.time", clock)
    http = KickHTTP(
        lambda: None, session=Session([FakeResponse(200, {})] * 9), sleep=clock.sleep, rate_limit=2
    )
    for pause in (0, 0.25, 0, 0, 0.5, 0.5, 0.5, 3, 0):
        clock.now += pause
        await http.get_json("https://x")
    assert starts == [100, 100.25, 101, 101.25, 102, 102.5, 103, 106, 106]


async def test_a_retry_counts_for_the_rate_limit():
    http, _, sleeps = recording_client([busy("0.25"), FakeResponse(200, {})], rate_limit=1)
    await http.get_json("https://x")  # the waits are only recorded, so the second has not passed
    assert sleeps == [0.25, pytest.approx(1, abs=0.5)]


async def test_default_session_settings():
    http = KickHTTP(lambda: None)
    session = http.session
    assert session.impersonate == "chrome"
    assert (session.timeout, session.max_clients, session.max_redirects) == ((5, 15), 6, 5)
    assert isinstance(session._share, CurlShare)
    await http.close()


@pytest.mark.parametrize(("retry", "arrived"), [(True, 2), (False, 1)])
async def test_a_post_without_retry_leaves_this_machine_once(retry, arrived):
    # libcurl itself resends on a reused connection that closes without an answer: a claim could go out twice.
    posts = []

    async def serve(reader, writer):
        while line := await reader.readline():
            size = 0
            while (header := await reader.readline()).strip():
                if header.lower().startswith(b"content-length:"):
                    size = int(header.split(b":")[1])
            await reader.readexactly(size)
            if line.startswith(b"POST"):
                posts.append(line)
                if len(posts) == 1:
                    break
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
            await writer.drain()
        writer.close()

    http = KickHTTP(lambda: None, sleep=no_sleep)
    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
        await http.get_json(url)  # opens the connection a POST would reuse
        with contextlib.suppress(KickError):
            await http.post_json(url, {"amount": 10}, retry=retry)
        await http.close()
    assert len(posts) == arrived


async def test_a_long_error_body_is_cut():
    http, _ = client([FakeResponse(400, "x" * 70_000)])
    with pytest.raises(KickError) as info:
        await http.get_json("https://x")
    assert len(info.value.body) == 64 * 1024


async def test_a_deeply_nested_reply_is_a_kick_error():
    # json raises RecursionError here, not ValueError; it would end the miner.
    http, _ = client([FakeResponse(200, "[" * 1_000_000)])
    with pytest.raises(KickError):
        await http.get_json("https://x")


async def test_a_reply_over_the_body_limit_is_cut_off(monkeypatch):
    monkeypatch.setattr("src.kick.http.MAX_BODY_BYTES", 1000)

    async def reply(request):
        body = b'"' + b"x" * (int(request.query["size"]) - 2) + b'"'
        return web.Response(body=gzip.compress(body), headers={"Content-Encoding": "gzip"})

    app = web.Application()
    app.router.add_get("/", reply)
    http = KickHTTP(lambda: None, sleep=no_sleep)
    async with TestServer(app) as server:
        assert len(await http.get_json(str(server.make_url("/?size=1000")))) == 998
        with pytest.raises(KickError) as info:  # few bytes on the wire, too many once unpacked
            await http.get_json(str(server.make_url("/?size=1001")))
        assert info.value.status == 0
        assert len(await http.get_json(str(server.make_url("/?size=1000")))) == 998
    await http.close()


async def test_a_reply_is_read_as_utf8_from_its_bytes():
    async def reply(_):
        body = b'{"a": "caf\xc3\xa9", "b": "x\xff"}'  # \xff: one broken byte, not a lost reply
        return web.Response(body=body, headers={"Content-Type": "text/html; charset=iso-8859-1"})

    app = web.Application()
    app.router.add_get("/", reply)
    http = KickHTTP(lambda: None)
    async with TestServer(app) as server:
        assert await http.get_json(str(server.make_url("/"))) == {"a": "café", "b": "x�"}
    await http.close()


async def test_a_name_cut_inside_an_emoji_costs_one_character():
    # Legal JSON, but UTF-8 cannot carry half a pair: the pages and files that show it would fail.
    http, _ = client(
        [FakeResponse(200, r'{"cut": "Gift \uD83c", "whole": "\ud83c\udf81 caf\u00e9"}')]
    )
    got = await http.get_json("https://x")
    assert got == {"cut": "Gift ?", "whole": "\N{WRAPPED PRESENT} caf\u00e9"}


async def test_retry_after_pauses_parallel_requests_too():
    http, _, sleeps = recording_client([busy("6"), FakeResponse(200, {}), FakeResponse(200, {})])
    await http.get_json("https://x")
    sleeps.clear()
    await http.get_json("https://y")
    assert sleeps == [pytest.approx(6.0, abs=1.0)]
