import json

import pytest
from curl_cffi.requests.exceptions import RequestException

from src.kick.http import CLIENT_TOKEN, AuthError, KickError, KickHTTP


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)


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
