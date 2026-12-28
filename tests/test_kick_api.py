import json
from pathlib import Path

import pytest

from src.kick.api import KickAPI
from src.kick.http import AuthError, KickError
from src.kick.models import Campaign, Reward


FIX = Path(__file__).parent / "fixtures"


class FakeHTTP:
    def __init__(self, replies):
        self.replies = replies
        self.posts = []
        self.gets = []
        self.extras = []  # the extra headers of each call, in order
        self.retries = []

    async def get_json(self, url, *, auth=False, extra=None):
        self.gets.append((url, auth, extra))
        for prefix, reply in self.replies.items():
            if url.startswith(prefix):
                if isinstance(reply, Exception):
                    raise reply
                return reply
        raise AssertionError(url)

    async def post_json(self, url, body, *, auth=False, extra=None, retry=True):
        self.posts.append((url, body, auth))
        self.extras.append(extra)
        self.retries.append(retry)
        reply = self.replies[url]
        if isinstance(reply, Exception):
            raise reply
        return reply


def campaign():
    return Campaign(
        "c1", "C", "active", None, None, 7, "G", "", [Reward("r1", "R", "", 60, 1.0)], []
    )


async def test_claim_success():
    http = FakeHTTP(
        {"https://web.kick.com/api/v1/drops/claim": {"message": "Success", "data": {"id": "x"}}}
    )
    result = await KickAPI(http).claim(campaign(), campaign().rewards[0])
    assert result.ok
    assert http.posts == [
        ("https://web.kick.com/api/v1/drops/claim", {"reward_id": "r1", "campaign_id": "c1"}, True)
    ]


async def test_claim_needs_link():
    err = KickError(400, '{"message":"link","connect_url":"https://example.test/link"}')
    http = FakeHTTP({"https://web.kick.com/api/v1/drops/claim": err})
    result = await KickAPI(http).claim(campaign(), campaign().rewards[0])
    assert not result.ok and result.connect_url == "https://example.test/link"
    assert result.status == 400


async def test_a_refusal_cut_inside_an_emoji_costs_one_character():
    # The text goes to the log, which the dashboard serves as UTF-8.
    err = KickError(400, r'{"message":"Sold out \ud83c"}')
    http = FakeHTTP({"https://web.kick.com/api/v1/drops/claim": err})
    result = await KickAPI(http).claim(campaign(), campaign().rewards[0])
    assert result.message == "Sold out ?"


async def test_a_claim_is_sent_once():
    # A 5xx can hide a claim that went through; a repeat would answer 400 and read as refused.
    http = FakeHTTP({"https://web.kick.com/api/v1/drops/claim": KickError(503)})
    result = await KickAPI(http).claim(campaign(), campaign().rewards[0])
    assert http.retries == [False]
    assert (result.ok, result.status) == (False, 503)


@pytest.mark.parametrize("body", ["", "<html>", "[]", pytest.param("[" * 70_000, id="deep")])
async def test_a_claim_error_without_a_json_object_is_still_a_result(body):
    http = FakeHTTP({"https://web.kick.com/api/v1/drops/claim": KickError(400, body)})
    result = await KickAPI(http).claim(campaign(), campaign().rewards[0])
    assert (result.ok, result.connect_url, result.status) == (False, "", 400)


async def test_progress_raw_returns_the_reply_that_progress_applies():
    url = "https://web.kick.com/api/v1/drops/progress"
    reply = {"data": [{"id": "c1", "rewards": [{"id": "r1", "progress": 0.5}]}]}
    http = FakeHTTP({url: reply})
    target = campaign()
    assert await KickAPI(http).progress_raw() is reply
    assert target.rewards[0].progress == 1.0
    await KickAPI(http).progress([target])
    assert target.rewards[0].progress == 0.5
    assert http.gets == [(url, True, None)] * 2


async def test_viewer_token():
    http = FakeHTTP({"https://websockets.kick.com/viewer/v1/token": {"data": {"token": "abc"}}})
    assert await KickAPI(http).viewer_token() == "abc"


async def test_viewer_token_missing_raises():
    http = FakeHTTP({"https://websockets.kick.com/viewer/v1/token": {"data": {}}})
    with pytest.raises(KickError):
        await KickAPI(http).viewer_token()


async def test_live_in_category_url():
    http = FakeHTTP(
        {
            "https://web.kick.com/api/v1/livestreams?limit=24&sort=viewer_count_desc&category_id=7": {
                "data": {"livestreams": [{"channel": {"slug": "a"}}]}
            }
        }
    )
    assert [c.slug for c in await KickAPI(http).live_in_category(7)] == ["a"]


@pytest.mark.parametrize("payload", [{"data": None}, {"data": []}])
async def test_viewer_token_bad_data_raises_kick_error(payload):
    http = FakeHTTP({"https://websockets.kick.com/viewer/v1/token": payload})
    with pytest.raises(KickError):
        await KickAPI(http).viewer_token()


async def test_claim_auth_error_propagates():
    http = FakeHTTP({"https://web.kick.com/api/v1/drops/claim": AuthError(401)})
    with pytest.raises(AuthError):
        await KickAPI(http).claim(campaign(), campaign().rewards[0])


async def test_followed_reads_first_page_with_auth():
    seen = []

    class HTTP(FakeHTTP):
        async def get_json(self, url, *, auth=False):
            seen.append((url, auth))
            return {"channels": [{"channel_slug": "a"}]}

    assert await KickAPI(HTTP({})).followed() == {"a": None}
    assert seen == [("https://kick.com/api/v2/channels/followed", True)]


CHALLENGES = "https://web.kick.com/api/v1/gamification/challenges"
APP_PLATFORM = {"x-app-platform": "web"}


async def test_challenges_are_read_with_auth_and_the_platform_header():
    http = FakeHTTP({CHALLENGES: json.loads((FIX / "challenges.json").read_text())})
    items = await KickAPI(http).challenges()
    assert [c.id for c in items] == ["ch-daily", "ch-sunset", "ch-wait", "ch-done"]
    assert http.gets == [(CHALLENGES, True, APP_PLATFORM)]


async def test_claim_challenge_posts_without_a_body_and_returns_the_reward():
    url = f"{CHALLENGES}/ch-sunset/claim"
    http = FakeHTTP({url: json.loads((FIX / "challenge_claim.json").read_text())})
    reward = await KickAPI(http).claim_challenge("ch-sunset")
    assert reward.rarity == "rare"
    assert http.posts == [(url, None, True)]
    assert http.extras == [APP_PLATFORM]
    assert http.retries == [False]  # opening a case cannot be undone: no automatic repeat


async def test_claim_challenge_keeps_an_id_inside_its_path_segment():
    http = FakeHTTP({f"{CHALLENGES}/a%2F..%2Fb%3Fx/claim": {"data": {"reveal_type": "instant"}}})
    assert (await KickAPI(http).claim_challenge("a/../b?x")).text == "see kick.com"


async def test_channel_slug_stays_inside_its_path_segment():
    base = "https://kick.com/api/v2/channels/a%2Fb%3Fx%3D1"
    http = FakeHTTP({base: {}})
    api = KickAPI(http)
    await api.channel("a/b?x=1")
    await api.stream_thumbnail("a/b?x=1")
    assert [url for url, _, _ in http.gets] == [base, f"{base}/livestream"]


@pytest.mark.parametrize(
    "reply", [{"message": "already claimed"}, {"data": None}, {"data": {}}, "<html>", None]
)
async def test_claim_challenge_without_a_success_shape_is_none(reply):
    http = FakeHTTP({f"{CHALLENGES}/c/claim": reply})
    assert await KickAPI(http).claim_challenge("c") is None


@pytest.mark.parametrize("error", [AuthError(401), KickError(404), KickError(500)])
async def test_challenge_errors_propagate(error):
    http = FakeHTTP({CHALLENGES: error, f"{CHALLENGES}/c/claim": error})
    with pytest.raises(type(error)):
        await KickAPI(http).challenges()
    with pytest.raises(type(error)):
        await KickAPI(http).claim_challenge("c")


async def test_points_reads_the_channel_route_with_auth_and_logs_field_names_once(caplog):
    # channel_points.json is invented: the route needs a session, so no real reply was recorded.
    reply = json.loads((FIX / "channel_points.json").read_text())
    url = "https://kick.com/api/v2/channels/a%2Fb/points"
    http = FakeHTTP({url: reply})
    api = KickAPI(http)
    with caplog.at_level("INFO", logger="src.kick.api"):
        assert await api.points("a/b") == 1250
        assert await api.points("a/b") == 1250
    assert http.gets == [(url, True, None)] * 2
    lines = [r.getMessage() for r in caplog.records if "Points reply fields" in r.getMessage()]
    assert lines == ["Points reply fields: data, enabled, points"]  # key names, never values
    assert "1250" not in caplog.text


async def test_points_unknown_reply_is_none():
    http = FakeHTTP({"https://kick.com/api/v2/channels/a/points": {"data": None}})
    assert await KickAPI(http).points("a") is None
