# Fixtures captured from public endpoints; progress.json is synthetic, in the shape of Kick's progress response.
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.kick.models import (
    Campaign,
    CaseReward,
    Challenge,
    ChannelInfo,
    LiveChannel,
    Reward,
    _time,
    apply_progress,
    parse_campaigns,
    parse_challenge_reward,
    parse_challenges,
    parse_channel,
    parse_followed,
    parse_livestreams,
    parse_stream_thumbnail,
)


FIX = Path(__file__).parent / "fixtures"
ACTIVE_ID = "01M4QAHE05CXQ1G5SQ2YGSGNM2"  # active campaign with channels
GLOBAL_ID = "01M36GBS0Q3QC5ADXN873A171H"  # active campaign without channels
REWARD_ID = "01M4Q9XRH2AWAHZN8NE1BSAYPX"  # first reward of ACTIVE_ID


def load(name):
    return json.loads((FIX / name).read_text())


def test_parse_campaigns_fields():
    campaigns = {c.id: c for c in parse_campaigns(load("campaigns.json"))}
    active = campaigns[ACTIVE_ID]
    assert active.status == "active"
    assert active.category_id is not None
    assert active.channels and all(isinstance(s, str) for s in active.channels)
    assert active.ends_at is not None and active.ends_at.tzinfo is not None
    assert campaigns[GLOBAL_ID].channels == []


def far_future(starts_at, ends_at, units=None, progress=None):
    data = load("campaigns.json")
    raw = next(r for r in data["data"] if r["id"] == ACTIVE_ID)
    raw["starts_at"], raw["ends_at"] = starts_at, ends_at
    if units is not None:
        raw["rewards"][0]["required_units"] = units
    campaign = {c.id: c for c in parse_campaigns(data)}[ACTIVE_ID]
    if progress is not None:
        apply_progress(
            [campaign],
            {"data": [{"id": ACTIVE_ID, "rewards": [{"id": REWARD_ID, "progress": progress}]}]},
        )
    return campaign


@pytest.mark.parametrize(
    ("starts_at", "ends_at", "units", "progress"),
    [
        ("2026-01-01T00:00:00Z", "9999-12-31T23:59:59Z", None, None),
        ("2026-01-01T00:00:00Z", "9999-12-31T23:59:59Z", 5 * 10**9, None),
        ("2026-01-01T00:00:00Z", "2026-12-01T00:00:00Z", -5 * 10**9, None),
        ("2026-01-01T00:00:00Z", "2026-12-01T00:00:00Z", 2 * 10**12, float("nan")),
        ("2026-01-01T00:00:00Z", "2026-12-01T00:00:00Z", None, -1e300),
        ("2026-01-01T00:00:00Z", "2026-12-01T00:00:00Z", None, float("inf")),
    ],
)
def test_extreme_campaign_values_do_not_overflow(starts_at, ends_at, units, progress):
    from src.selection import can_finish, finish_info, ranked

    campaign = far_future(starts_at, ends_at, units, progress)
    now = datetime(2026, 1, 5, tzinfo=UTC)
    can_finish(campaign, now)
    finish_info(campaign, now)
    ranked([campaign], set(), now)
    assert all(0 <= r.required_units <= 10**7 and 0 <= r.progress <= 1 for r in campaign.rewards)


def test_far_future_start_skips_the_campaign_and_far_end_reads_as_open():
    from src.selection import finish_info

    cap = datetime(3000, 1, 1, tzinfo=UTC)
    now = datetime(2026, 1, 5, tzinfo=UTC)
    assert _time("3000-01-01T00:00:00Z") == cap and _time("3000-01-01T00:00:01Z") is None
    for ends_at in ("2027-01-01T00:00:00Z", "9999-12-31T23:59:59Z", None):
        with pytest.raises(KeyError):  # never starts: not mined, not shown, no alert
            far_future("9999-12-31T23:59:59Z", ends_at)
    open_end = far_future("2026-01-01T00:00:00Z", "9999-12-31T23:59:59Z")
    assert open_end.ends_at is None
    assert finish_info(open_end, now) is None  # no "will not finish" alert for a placeholder end


@pytest.mark.parametrize("progress", [True, False])
def test_boolean_progress_is_ignored(progress):
    campaign = far_future("2026-01-01T00:00:00Z", "2026-12-01T00:00:00Z", progress=progress)
    assert next(r for r in campaign.rewards if r.id == REWARD_ID).progress == 0.0


def test_units_above_the_cap_are_capped_and_huge_progress_does_not_raise():
    campaign = far_future("2026-01-01T00:00:00Z", "2026-12-01T00:00:00Z", 10**7 + 1, 10**400)
    reward = next(r for r in campaign.rewards if r.id == REWARD_ID)
    assert reward.required_units == 10**7 and reward.progress == 1.0
    assert (
        far_future("2026-01-01T00:00:00Z", "2026-12-01T00:00:00Z", -1).rewards[0].required_units
        == 0
    )


def test_parse_campaigns_reads_the_account_link():
    by_name = {c.name: c for c in parse_campaigns(load("campaigns.json"))}
    assert by_name["Kick + Rust Wallpaper Pack"].link_url == "https://kick.facepunch.com"
    assert by_name["ED'S DROP"].link_url == ""
    assert by_name["ED'S DROP"].connect_url == ""  # set only once a claim needs the link
    for kept in ("HTTPS://Drops.example", " https://drops.example/x "):
        parsed = parse_campaigns({"data": [{"id": "x", "connect_url": kept}]})
        assert parsed[0].link_url == kept.strip(), kept
    for junk in (5, "javascript:alert(1)", "/connect", "drops.example", "https://", "ftp://x"):
        parsed = parse_campaigns({"data": [{"id": "x", "connect_url": junk}]})
        assert parsed[0].link_url == "", junk


def test_parse_campaigns_tolerates_missing_category():
    campaigns = parse_campaigns(load("campaigns.json"))
    assert any(c.category_id is None for c in campaigns)


def test_parse_campaigns_garbage():
    assert parse_campaigns(None) == []
    assert parse_campaigns({"data": "x"}) == []
    assert parse_campaigns({"data": [1, None, {"id": "x"}]})[0].name == "Unknown campaign"


@pytest.mark.parametrize("order", [1, -1])
def test_a_campaign_listed_twice_is_one_campaign(order):
    # The pick took one row and every check by id found the other, so the loop never waited.
    ended = {"id": "x", "status": "expired"}
    running = {"id": "x", "status": "active", "rewards": [{"id": "r", "required_units": 5}]}
    [campaign] = parse_campaigns({"data": [ended, running][::order]})
    assert campaign.status == "active" and campaign.rewards


def test_apply_progress():
    campaigns = parse_campaigns(load("campaigns.json"))
    apply_progress(campaigns, load("progress.json"))
    reward = next(r for c in campaigns if c.id == ACTIVE_ID for r in c.rewards if r.id == REWARD_ID)
    assert reward.progress == 0.5
    assert reward.minutes == round(0.5 * reward.required_units)
    assert not reward.done


def test_is_open():
    campaigns = {c.id: c for c in parse_campaigns(load("campaigns.json"))}
    assert campaigns[ACTIVE_ID].is_open
    assert not any(c.is_open for c in campaigns.values() if c.status == "expired")


def test_parse_channel_live():
    payload = load("channel_live.json")
    info = parse_channel(payload["slug"], payload)
    assert info.is_live and isinstance(info.channel_id, int)
    assert isinstance(info.livestream_id, int) and info.category_ids


def test_parse_channel_display_fields():
    info = parse_channel("absi", load("channel_live.json"))
    assert (info.name, info.title, info.viewers) == ("Absi", "Ranked grind, drops on", 1234)


def test_parse_channel_display_fields_tolerate_junk():
    payload = {"user": "x", "livestream": {"session_title": 5, "viewer_count": "9"}}
    info = parse_channel("s", payload)
    assert (info.name, info.title, info.viewers) == ("", "", None)


def test_parse_followed_shapes():
    ok = {"channels": [{"channel_slug": "a"}, {"slug": "b"}, {"channel_slug": "c", "slug": "x"}]}
    assert parse_followed(ok) == {"a": None, "b": None, "c": None}
    junk = {
        "channels": [None, 5, "s", {}, {"channel_slug": ""}, {"channel_slug": 3}, {"slug": "d"}]
    }
    assert parse_followed(junk) == {"d": None}
    for bad in (None, [], "x", {}, {"channels": None}, {"channels": {"a": 1}}):
        assert parse_followed(bad) == {}


def test_parse_followed_keeps_only_a_bool_live_flag():
    rows = [
        {"slug": "a", "is_live": True},
        {"slug": "b", "is_live": False},
        {"slug": "c", "is_live": "yes"},
        {"slug": "d", "is_live": 1},
        {"slug": "e"},
    ]
    assert parse_followed({"channels": rows}) == {
        "a": True,
        "b": False,
        "c": None,
        "d": None,
        "e": None,
    }


def test_parse_channel_offline():
    info = parse_channel("x", {"id": 5, "livestream": None})
    assert info == info.__class__("x", 5, None, False, [])


@pytest.mark.parametrize(
    ("channel_id", "stream_id", "is_live"),
    [
        (1, 9, True),
        (None, 9, False),
        ("1", 9, False),
        (0, 9, False),
        (-5, 9, False),
        (1, None, False),
        (1, "9", False),
    ],
)
def test_a_channel_is_live_only_with_numeric_ids(channel_id, stream_id, is_live):
    payload = {"id": channel_id, "livestream": {"id": stream_id, "is_live": True}}
    assert parse_channel("a", payload).is_live is is_live


def test_parse_livestreams_fixture_rows():
    rows = parse_livestreams(load("livestreams.json"))
    first = load("livestreams.json")["data"]["livestreams"][0]
    assert len(rows) >= 1 and rows[0].live is True
    assert rows[0].slug == first["channel"]["slug"]
    assert rows[0].viewers == first["viewer_count"] and rows[0].title == first["title"]
    assert rows[0].thumbnail == first["thumbnail"]["src"].strip()
    assert parse_livestreams({"data": None}) == []


def stream(**fields):
    return {"data": {"livestreams": [{"channel": {"slug": "a"}, **fields}]}}


def test_parse_livestreams_tolerates_missing_fields():
    assert parse_livestreams(stream()) == [LiveChannel("a", None, "", True, "")]


def test_parse_livestreams_hides_viewers_when_not_shown():
    row = parse_livestreams(stream(viewer_count=5, show_view_count=False))[0]
    assert row.viewers is None
    assert parse_livestreams(stream(viewer_count=5, show_view_count=True))[0].viewers == 5
    assert parse_livestreams(stream(viewer_count=-5))[0].viewers is None


def test_parse_livestreams_skips_bad_channels_and_http_thumbnails():
    payload = {
        "data": {
            "livestreams": [
                {"channel": "a"},
                {"channel": {"slug": ""}},
                "x",
                {"channel": {"slug": "b"}, "thumbnail": {"src": "http://x/t.webp"}},
                {"channel": {"slug": "c"}, "thumbnail": "no"},
            ]
        }
    }
    assert [(r.slug, r.thumbnail) for r in parse_livestreams(payload)] == [("b", ""), ("c", "")]


def test_ends_at_parsed_as_utc():
    c = parse_campaigns({"data": [{"id": "a", "ends_at": "2026-10-23T00:00:00Z"}]})[0]
    assert c.ends_at == datetime(2026, 10, 23, tzinfo=UTC)


def test_time_without_offset_is_utc():
    assert _time("2026-10-23T00:00:00") == datetime(2026, 10, 23, tzinfo=UTC)
    # Discord and the log print it with "UTC" behind it, so an offset must not survive
    assert f"{_time('2026-10-16T01:00:00+02:00'):%Y-%m-%d %H:%M}" == "2026-10-15 23:00"
    assert _time("9999-12-31T23:59:59-05:00") is None and _time("0001-01-01T00:00:00+05:00") is None


def test_absolute_reward_image_urls():
    campaigns = parse_campaigns(
        {
            "data": [
                {
                    "id": "x",
                    "rewards": [
                        {
                            "id": "r1",
                            "image_url": "drops/reward-image/abc.png",
                            "required_units": 60,
                        }
                    ],
                }
            ],
        }
    )
    assert (
        campaigns[0].rewards[0].image_url == "https://ext.cdn.kick.com/drops/reward-image/abc.png"
    )


def test_absolute_urls_unchanged():
    campaigns = parse_campaigns(
        {
            "data": [
                {
                    "id": "x",
                    "rewards": [
                        {
                            "id": "r1",
                            "image_url": "https://example.com/image.png",
                            "required_units": 60,
                        }
                    ],
                    "category": {
                        "id": 1,
                        "image_url": "https://files.kick.com/images/cat.jpg",
                    },
                }
            ],
        }
    )
    assert campaigns[0].rewards[0].image_url == "https://example.com/image.png"
    assert campaigns[0].category_image == "https://files.kick.com/images/cat.jpg"


def test_empty_image_urls_stay_empty():
    campaigns = parse_campaigns(
        {
            "data": [
                {
                    "id": "x",
                    "rewards": [
                        {
                            "id": "r1",
                            "image_url": "",
                            "required_units": 60,
                        }
                    ],
                    "category": {
                        "id": 1,
                        "image_url": "",
                    },
                }
            ],
        }
    )
    assert campaigns[0].rewards[0].image_url == ""
    assert campaigns[0].category_image == ""


def test_parse_campaigns_reads_the_sponsor_name():
    by_name = {c.name: c for c in parse_campaigns(load("campaigns.json"))}
    assert by_name["Kick + Rust Wallpaper Pack"].organization == "Facepunch Studios"
    for junk in (None, "x", 5, [], {}, {"name": None}, {"name": 5}, {"name": "  "}):
        parsed = parse_campaigns({"data": [{"id": "x", "organization": junk}]})
        assert parsed[0].organization == "", junk
    parsed = parse_campaigns({"data": [{"id": "x", "organization": {"name": " Acme "}}]})
    assert parsed[0].organization == "Acme"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"data": {"thumbnail": {"src": "https://images.kick.com/v/720.webp"}}},
            "https://images.kick.com/v/720.webp",
        ),
        ({"data": None}, ""),  # offline
        ({"data": {"thumbnail": None}}, ""),
        ({"data": {"thumbnail": {"src": "http://images.kick.com/v/720.webp"}}}, ""),
        ({"data": {"thumbnail": {"src": 5}}}, ""),
        ([], ""),
        (None, ""),
    ],
)
def test_parse_stream_thumbnail(payload, expected):
    assert parse_stream_thumbnail(payload) == expected


def test_parse_challenges_from_fixture():
    items = parse_challenges(load("challenges.json"))
    assert [(c.id, c.name, c.status, c.recurrence) for c in items] == [
        ("ch-daily", "Daily Reward", "claimable", "daily"),
        ("ch-sunset", "Sunset Reward Case", "claimable", "one_off"),
        ("ch-wait", "Watch 60 minutes", "in_progress", "daily"),
        ("ch-done", "Yesterday", "claimed", "daily"),
    ]


def test_parse_challenges_skips_malformed_items_and_wrong_types():
    payload = {
        "data": [
            None,
            5,
            {"name": "no id"},
            {"id": 3, "status": "claimable"},
            {"id": ""},
            {"id": "ok"},
            {"id": "typed", "name": 7, "status": None, "recurrence": ["daily"]},
        ]
    }
    assert [(c.id, c.name, c.status, c.recurrence) for c in parse_challenges(payload)] == [
        ("3", "", "claimable", ""),
        ("ok", "", "", ""),
        ("typed", "", "", ""),
    ]
    for bad in (None, [], "x", {}, {"data": None}, {"data": "x"}, {"data": {"id": "a"}}):
        assert parse_challenges(bad) == []


@pytest.mark.parametrize("cid", [True, False, 1.5, None, [], {"id": "a"}])
def test_parse_challenges_rejects_ids_that_are_not_text_or_int(cid):
    assert parse_challenges({"data": [{"id": cid, "status": "claimable"}]}) == []


def test_parse_challenges_reads_the_period_end_tolerantly():
    assert [c.ends_at for c in parse_challenges(load("challenges.json"))] == [
        "2027-01-05T00:00:00Z",
        "",
        "",
        "",
    ]
    for period in (None, "x", [], {"ends_at": 5}, {"ends_at": None}, {}):
        (item,) = parse_challenges({"data": [{"id": "a", "active_period": period}]})
        assert item.ends_at == ""


def test_parse_challenges_seasonal_crate_period_is_its_window():
    # Kick's web JS: active_period spans the event, window is today's period.
    crate = {
        "id": "x",
        "featured": True,
        "description": "Watch 3 hours",
        "active_period": {"starts_at": "2026-12-11T00:00:00Z", "ends_at": "2026-12-26T00:00:00Z"},
        "window": {"starts_at": "2026-12-12T00:00:00Z", "ends_at": "2026-12-13T00:00:00Z"},
    }
    (item,) = parse_challenges({"data": [crate]})
    assert (item.ends_at, item.featured, item.description, item.seasonal) == (
        "2026-12-13T00:00:00Z",
        True,
        "Watch 3 hours",
        True,
    )
    # Kick's JS: no active_period start or end is the plain daily reward.
    for period in (None, {}, {"ends_at": None}, {"starts_at": 5}, "x"):
        (item,) = parse_challenges({"data": [{"id": "d", "active_period": period}]})
        assert item.seasonal is False
    for window in (None, "x", []):  # no window: the event end, as before
        bad = {**crate, "featured": "yes", "description": 7, "window": window}
        (item,) = parse_challenges({"data": [bad]})
        assert (item.ends_at, item.featured, item.description) == (
            "2026-12-26T00:00:00Z",
            False,
            "",
        )
    # An empty window (only nulls) says nothing: the event end, as without one.
    for window in ({}, {"ends_at": None}, {"starts_at": None, "ends_at": None}):
        (item,) = parse_challenges({"data": [{**crate, "window": window}]})
        assert item.ends_at == "2026-12-26T00:00:00Z"
    # A window with values but no readable end: the UTC day (""), never the whole event.
    for window in ({"ends_at": 5}, {"ends_at": "soon"}, {"ends_at": "  "}, {"starts_at": "x"}):
        (item,) = parse_challenges({"data": [{**crate, "window": window}]})
        assert item.ends_at == ""
    # nothing readable: "" makes the miner key the case on the UTC day
    nothing = {"id": "a", "window": {"ends_at": "soon"}, "active_period": {"ends_at": "later"}}
    assert parse_challenges({"data": [nothing]})[0].ends_at == ""


def test_parse_challenges_reads_the_watch_minutes():
    items = parse_challenges(load("challenges.json"))
    assert [(c.threshold, c.progress) for c in items] == [(30, 30), (1, 1), (60, 10), (30, 30)]


@pytest.mark.parametrize(
    "condition",
    [
        None,
        "x",
        [],
        {},
        {"threshold": "60", "progress": 1.5},
        {"threshold": True, "progress": False},
        {"threshold": -1, "progress": -5},
        {"threshold": None, "progress": [10]},
    ],
)
def test_parse_challenges_reads_malformed_watch_minutes_as_unknown(condition):
    (item,) = parse_challenges({"data": [{"id": "a", "condition": condition}]})
    assert (item.threshold, item.progress) == (None, None)


@pytest.mark.parametrize(
    ("condition", "pair"),
    [
        ({"threshold": 60}, (60, 0)),  # Kick's JS computes threshold - progress: null is 0
        ({"threshold": 60, "progress": None}, (60, 0)),
        ({"threshold": 60, "progress": "10"}, (60, None)),
        ({"threshold": 60, "progress": 10.0}, (60, None)),
        ({"threshold": 60.0, "progress": 0}, (None, 0)),
        ({"progress": None}, (None, None)),
        ({"threshold": -1}, (None, None)),
    ],
)
def test_parse_challenges_reads_missing_progress_as_zero(condition, pair):
    (item,) = parse_challenges({"data": [{"id": "a", "condition": condition}]})
    assert (item.threshold, item.progress) == pair


def test_parse_challenges_keeps_a_good_value_next_to_a_bad_one():
    (item,) = parse_challenges(
        {"data": [{"id": "a", "condition": {"threshold": 0, "progress": -1}}]}
    )
    assert (item.threshold, item.progress) == (0, None)


def test_parse_challenges_warns_once_about_an_unknown_shape(monkeypatch, caplog):
    import src.kick.models as models

    monkeypatch.setattr(models, "_cases_shape_warned", False)
    with caplog.at_level("WARNING", logger="src.kick.models"):
        for _ in range(3):
            assert parse_challenges({"data": [{"name": "no id"}, 5, None]}) == []
        assert parse_challenges({"data": []}) == []  # an empty list is a valid answer
    messages = [r.getMessage() for r in caplog.records]
    assert messages == ["Kick's case list had an unknown shape"]


def test_parse_challenges_no_warning_for_an_empty_or_partly_usable_list(monkeypatch, caplog):
    import src.kick.models as models

    monkeypatch.setattr(models, "_cases_shape_warned", False)
    with caplog.at_level("WARNING", logger="src.kick.models"):
        assert parse_challenges({"data": []}) == []
        assert len(parse_challenges({"data": [5, {"id": "a"}]})) == 1
        for payload in (None, {}, "x", {"data": None}):  # no data at all is not a new shape
            assert parse_challenges(payload) == []
    assert caplog.records == []


@pytest.mark.parametrize("data", ["x", 5, {"id": "a"}, {"items": []}, True])
def test_parse_challenges_warns_once_when_data_is_not_a_list(monkeypatch, caplog, data):
    import src.kick.models as models

    monkeypatch.setattr(models, "_cases_shape_warned", False)
    with caplog.at_level("WARNING", logger="src.kick.models"):
        for _ in range(3):
            assert parse_challenges({"data": data}) == []
    messages = [r.getMessage() for r in caplog.records]
    assert messages == ["Kick's case list had an unknown shape"]


def test_parse_challenge_reward_reads_the_reply_shape():
    assert parse_challenge_reward(load("challenge_claim.json")) == CaseReward(
        rarity="rare",
        image="https://images.kick.com/card.png",  # card_url wins over thumbnail_url
        bonus_minutes=30,
    )


def test_parse_challenge_reward_duplicate_keeps_the_rest():
    reward = parse_challenge_reward(load("challenge_claim_duplicate.json"))
    assert reward == CaseReward(
        rarity="legendary",
        image="https://images.kick.com/card7.png",
        duplicate_minutes=15,
    )
    assert reward.text == "Legendary reward, duplicate, +15 min watch time"


def test_parse_challenge_reward_rarity_comes_from_the_winner_only():
    # Kick's claim reply carries no reward name, so name-like keys are not read
    data = {
        "winner": {"id": "b", "name": "N", "title": "T", "label": "L"},
        "roulette": [{"id": "b", "rarity": "epic", "name": "B"}],
    }
    assert parse_challenge_reward({"data": data}) == CaseReward()
    data["winner"]["rarity"] = "  rare "
    assert parse_challenge_reward({"data": data}) == CaseReward(rarity="rare")


@pytest.mark.parametrize(
    "image",
    ["http://images.kick.com/c.png", "javascript:alert(1)", "/c.png", 5, None],
)
def test_parse_challenge_reward_image_must_be_absolute_https(image):
    reward = parse_challenge_reward({"data": {"winner": {"card_url": image}}})
    assert reward.image == ""


def test_parse_challenge_reward_image_falls_back_to_the_thumbnail():
    winner = {"card_url": "x", "thumbnail_url": "https://images.kick.com/t.png"}
    assert parse_challenge_reward({"data": {"winner": winner}}).image == (
        "https://images.kick.com/t.png"
    )


@pytest.mark.parametrize(
    ("watch_time", "minutes"),
    [
        ({"watch_time_minutes": 0}, 0),
        ({"watch_time_minutes": -5}, None),
        ({"watch_time_minutes": "9"}, None),
        ({}, None),
        ("x", None),
        (None, None),
    ],
)
def test_parse_challenge_reward_bonus_minutes(watch_time, minutes):
    reward = parse_challenge_reward({"data": {"winner": {"watch_time": watch_time}}})
    assert reward.bonus_minutes == minutes


@pytest.mark.parametrize("consolation", [None, "x", [], {}, {"watch_time_minutes": True}])
def test_parse_challenge_reward_no_duplicate_minutes(consolation):
    reward = parse_challenge_reward({"data": {"winner": {}, "consolation": consolation}})
    assert reward.duplicate_minutes is None


@pytest.mark.parametrize(
    "payload",
    [
        {"data": {"winner": {}}},
        {"data": {"winner": {"name": 5, "rarity": 3}}},
        {"data": {"reveal_type": "instant"}},
        {"data": {"reveal_type": "case", "winner": None, "roulette": "x"}},
        {"data": {"winner": {"id": 1}, "roulette": [None, 3, {"id": 1, "rarity": ["x"]}]}},
    ],
)
def test_parse_challenge_reward_success_without_details_is_empty(payload):
    reward = parse_challenge_reward(payload)
    assert reward == CaseReward()
    assert reward.text == "see kick.com"


@pytest.mark.parametrize(
    ("reward", "text"),
    [
        (CaseReward(rarity="epic"), "Epic reward"),
        (CaseReward(image="https://images.kick.com/c.png"), "a reward"),
        (CaseReward(rarity="rare", bonus_minutes=30), "Rare reward, +30 min watch time"),
        (CaseReward(bonus_minutes=30), "+30 min watch time"),
        (CaseReward(bonus_minutes=0), "see kick.com"),
        (CaseReward(duplicate_minutes=15), "a reward, duplicate, +15 min watch time"),
        (
            CaseReward(rarity="rare", duplicate_minutes=0),
            "Rare reward, duplicate, +0 min watch time",
        ),
    ],
)
def test_case_reward_text(reward, text):
    assert reward.text == text


def test_parse_challenge_reward_logs_field_names_once_and_no_values(caplog):
    import src.kick.models as models

    models._case_fields_logged = False
    payload = load("challenge_claim.json")
    payload["data"]["winner"]["secret"] = "VALUE-123"
    with caplog.at_level("INFO", logger="src.kick.models"):
        parse_challenge_reward(payload)
        parse_challenge_reward(payload)
    lines = [r.getMessage() for r in caplog.records if "Case reply fields" in r.getMessage()]
    assert lines == [
        "Case reply fields: data['challenge_id', 'reveal_type', 'roulette', 'winner']; "
        "winner['card_url', 'id', 'rarity', 'secret', 'thumbnail_url', 'watch_time']; "
        "roulette item['id', 'item_url']"
    ]
    for value in ("ch-sunset", "VALUE-123", "images.kick.com", "rare", "badge-2", "w1"):
        assert value not in lines[0]


def test_case_field_names_are_truncated_to_30():
    from src.kick.models import _field_names

    assert len(_field_names({f"k{n:03}": 1 for n in range(50)})) == 30
    assert _field_names("x") == []


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        "<html>",
        {"data": None},
        {"data": {}},
        {"data": {"winner": None}},
        {"data": {"winner": "Cap"}},
        {"data": {"winner": [{"name": "Cap"}]}},
        {"data": {"reveal_type": 5}},
        {"message": "already claimed"},
        {"error": "challenge_not_claimable"},
        {"winner": {"name": "Cap"}},
    ],
)
def test_parse_challenge_reward_without_a_success_shape_is_none(payload):
    assert parse_challenge_reward(payload) is None


@pytest.mark.parametrize("dots", [".", ".."])
def test_dot_segments_from_kick_never_reach_a_url_path(dots):
    # quote() leaves "." and "..", which would leave the path segment of a Kick URL.
    near = f"{dots}a"  # a real slug may contain dots
    campaign = {"id": "x", "channels": [{"slug": dots}, {"slug": near}]}
    assert parse_campaigns({"data": [campaign]})[0].channels == [near]
    assert parse_followed({"channels": [{"slug": dots}, {"slug": near}]}) == {near: None}
    rows = [{"channel": {"slug": s}} for s in (dots, near)]
    assert [c.slug for c in parse_livestreams({"data": {"livestreams": rows}})] == [near]
    items = [{"id": s, "status": "claimable"} for s in (dots, near)]
    assert [c.id for c in parse_challenges({"data": items})] == [near]


def test_parse_campaigns_reads_the_organization_id():
    by_name = {c.name: c for c in parse_campaigns(load("campaigns.json"))}
    assert by_name["Kick + Rust Wallpaper Pack"].organization_id == "01K6WKP5BBMPZJ89G5Y7QK1E9P"
    for value, expected in (("01ABC", "01ABC"), (42, "42"), (None, ""), (True, ""), ("..", "")):
        parsed = parse_campaigns({"data": [{"id": "x", "organization": {"id": value}}]})
        assert parsed[0].organization_id == expected, value
    for junk in (None, 5, "x", []):
        parsed = parse_campaigns({"data": [{"id": "x", "organization": junk}]})
        assert parsed[0].organization_id == ""
    assert parse_campaigns({"data": [{"id": "x"}]})[0].organization_id == ""


def test_parse_points_shapes():
    from src.kick.models import parse_points

    cases = [
        ({"data": {"points": 5}}, 5),
        ({"points": 5}, 5),
        ({"data": {"points": 0}}, 0),
        ({"data": None}, None),
        ({"data": {"points": True}}, None),
        ({"data": {"points": "5"}}, None),
        ({"data": {"points": 5.5}}, None),
        ({"data": {"points": -1}}, None),
        (True, None),
        (-1, None),
        ("5", None),
        ("<html>nope</html>", None),
        (None, None),
        ([], None),
    ]
    for payload, want in cases:
        assert parse_points(payload) == want, payload


@pytest.mark.parametrize(
    "item",
    [
        Reward("r", "R", "", 60),
        Campaign("c", "C", "active", None, None, None, "", ""),
        ChannelInfo("s", 1, 2, True, []),
        LiveChannel("s", None, "", None),
        Challenge("c", "C", "claimable", "daily"),
        CaseReward(),
    ],
)
def test_models_have_slots(item):
    assert not hasattr(item, "__dict__")


def test_challenge_period_end_is_parsed_once_and_stays_out_of_the_signature():
    first, second = "2026-12-13T00:00:00Z", "2026-12-14T00:00:00Z"
    case = Challenge("c", "C", "claimable", "daily", first, 30, 10, True, "text", True)
    assert (case.threshold, case.seasonal) == (30, True)  # positional arguments as before
    assert case.period_end == datetime(2026, 12, 13, tzinfo=UTC)
    assert case.period_end is case.period_end
    assert replace(case, ends_at=second).period_end == datetime(2026, 12, 14, tzinfo=UTC)
    assert replace(case, ends_at="soon").period_end is None
    same = Challenge("c", "C", "claimable", "daily", first, 30, 10, True, "text", True)
    assert case == same and hash(case) == hash(same)
    assert "period_end" not in repr(case)


BAD_IDS = [None, True, False, 0, 1.5, "", "..", [], ["c"], {}, {"id": "c"}]


@pytest.mark.parametrize("bad", BAD_IDS)
def test_parse_campaigns_skips_ids_that_are_not_text_or_a_number(bad):
    rewards = [{"id": bad}, {"id": "r"}, {"id": 7}]
    rows = [{"id": bad}, {"id": "c", "rewards": rewards, "organization": {"id": bad}}, {"id": 5}]
    campaigns = parse_campaigns({"data": rows})
    assert [c.id for c in campaigns] == ["c", "5"]
    assert [r.id for r in campaigns[0].rewards] == ["r", "7"]
    assert campaigns[0].organization_id == ""


@pytest.mark.parametrize("bad", BAD_IDS)
def test_apply_progress_never_matches_a_broken_id(bad):
    # A missing id was read as the text "None", which can be the id of something else.
    rewards = [Reward(str(bad) or "-", "R", "", 60) for _ in range(2)]
    campaigns = [
        Campaign(cid, "C", "active", None, None, None, "", "", [reward])
        for cid, reward in zip((str(bad) or "-", "c"), rewards, strict=True)
    ]
    items = [{"id": bad, "progress": 1}]
    apply_progress(
        campaigns, {"data": [{"id": bad, "rewards": items}, {"id": "c", "rewards": items}]}
    )
    assert [r.progress for r in rewards] == [0, 0]


def test_apply_progress_matches_numeric_ids_and_skips_junk_rows():
    (campaign,) = parse_campaigns({"data": [{"id": 5, "rewards": [{"id": "7"}]}]})
    good = {"id": "5", "rewards": [None, 3, "x", [], {"id": 7, "progress": 0.5, "claimed": True}]}
    apply_progress([campaign], {"data": [None, 5, "5", [], {}, good]})
    assert (campaign.rewards[0].progress, campaign.rewards[0].claimed) == (0.5, True)
