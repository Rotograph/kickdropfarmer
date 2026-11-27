import json
import logging
import os
from datetime import UTC, datetime, timedelta

import pytest

from src.config import Settings, put_link_state, put_override, write_json


def test_defaults_when_missing(tmp_path):
    settings = Settings.load(tmp_path / "settings.json")
    assert settings.disabled_campaigns == []
    assert settings.mining_enabled is True


def test_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    Settings(disabled_campaigns=["c1"], mining_enabled=False).save(path)
    loaded = Settings.load(path)
    assert loaded.disabled_campaigns == ["c1"]
    assert loaded.mining_enabled is False
    assert json.loads(path.read_text())["disabled_campaigns"] == ["c1"]


def test_unknown_keys_ignored(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"mining_enabled": false, "old_key": 1}')
    assert Settings.load(path).mining_enabled is False


def test_corrupt_file_raises(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{not json")
    with pytest.raises(ValueError):
        Settings.load(path)


def test_preferred_round_trip_and_old_file(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"disabled_campaigns": ["c1"]}')
    assert Settings.load(path).preferred_campaigns == []
    Settings(preferred_campaigns=["c2"]).save(path)
    assert Settings.load(path).preferred_campaigns == ["c2"]


def test_old_file_has_priority_defaults(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"mining_enabled": true, "preferred_campaigns": ["c1"]}')
    loaded = Settings.load(path)
    assert loaded.game_order == [] and loaded.unlisted == "mine"


def test_game_order_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    order = [{"id": 5, "name": "Rust"}, {"id": 2, "name": "Apex"}]
    Settings(game_order=order, unlisted="skip").save(path)
    loaded = Settings.load(path)
    assert loaded.game_order == order and loaded.unlisted == "skip"


def test_game_order_validated_on_load(tmp_path):
    path = tmp_path / "settings.json"
    items = [
        {"id": 1, "name": "A"},
        {"id": 1, "name": "dup"},  # duplicate id
        {"id": "2.5", "name": "B"},  # not a whole number
        {"id": 2.5, "name": "F"},
        {"id": "-4", "name": "G"},
        {"id": True, "name": "C"},  # bool is not an id
        {"id": 3},  # no name
        {"id": 4, "name": ""},
        {"id": 5, "name": 7},
        "junk",
        {"id": 6, "name": "x" * 150},
    ]
    path.write_text(json.dumps({"game_order": items, "unlisted": "maybe"}))
    loaded = Settings.load(path)
    assert [g["id"] for g in loaded.game_order] == [1, 6]
    assert len(loaded.game_order[1]["name"]) == 100
    assert loaded.unlisted == "mine"


def test_game_order_capped_and_not_a_list(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"game_order": [{"id": i, "name": "g"} for i in range(300)]}))
    assert len(Settings.load(path).game_order) == 200
    path.write_text('{"game_order": "Rust", "unlisted": 3}')
    loaded = Settings.load(path)
    assert loaded.game_order == [] and loaded.unlisted == "mine"


def test_paused_until_default_and_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"mining_enabled": true}')
    assert Settings.load(path).paused_until == ""
    Settings(paused_until="2026-11-18T14:30:00+00:00").save(path)
    assert Settings.load(path).paused_until == "2026-11-18T14:30:00+00:00"


@pytest.mark.parametrize("value", ["tomorrow", "2026-11-18T14:30:00", 5, None, ["x"]])
def test_paused_until_unusable_becomes_empty(tmp_path, value):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"paused_until": value}))
    assert Settings.load(path).paused_until == ""  # no offset counts as unusable too


def test_digit_string_ids_and_case_insensitive_unlisted(tmp_path):
    path = tmp_path / "settings.json"
    items = [{"id": "12", "name": "A"}, {"id": 12, "name": "dup"}, {"id": 13, "name": "B"}]
    path.write_text(json.dumps({"game_order": items, "unlisted": " SKIP "}))
    loaded = Settings.load(path)
    assert loaded.game_order == [{"id": 12, "name": "A"}, {"id": 13, "name": "B"}]
    assert loaded.unlisted == "skip"


@pytest.mark.parametrize("value", ["9999-12-31T23:00:00-05:00", "2999-01-01T00:00:00+00:00"])
def test_paused_until_far_future_or_overflow_is_dropped(tmp_path, value):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"paused_until": value}))
    assert Settings.load(path).paused_until == ""


def test_paused_until_over_seven_days_dropped_under_kept(tmp_path):
    path = tmp_path / "settings.json"
    soon = (datetime.now(UTC) + timedelta(days=6)).isoformat()
    path.write_text(json.dumps({"paused_until": soon}))
    assert Settings.load(path).paused_until == soon
    path.write_text(
        json.dumps({"paused_until": (datetime.now(UTC) + timedelta(days=8)).isoformat()})
    )
    assert Settings.load(path).paused_until == ""


def test_dropped_values_log_one_warning_per_field_without_values(tmp_path, caplog):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "game_order": [{"id": "SECRETID", "name": "SECRETNAME"}, {"id": 1}],
                "unlisted": "SECRETMODE",
                "paused_until": "SECRETTIME",
            }
        )
    )
    with caplog.at_level(logging.WARNING, logger="src.config"):
        Settings.load(path)
    messages = [r.getMessage() for r in caplog.records]
    assert sorted(messages) == [
        "Ignoring invalid game_order entries in settings.json",
        "Ignoring invalid paused_until in settings.json",
        "Ignoring invalid unlisted in settings.json",
    ]
    assert "SECRET" not in " ".join(messages)


def test_valid_and_missing_fields_log_nothing(tmp_path, caplog):
    path = tmp_path / "settings.json"
    path.write_text('{"mining_enabled": true}')
    with caplog.at_level(logging.WARNING, logger="src.config"):
        Settings.load(path)
        Settings(game_order=[{"id": 1, "name": "A"}], unlisted="skip", paused_until="")
    assert caplog.records == []


def test_save_failure_leaves_no_temp_file(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    Settings().save(path)

    def boom(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(json, "dump", boom)
    with pytest.raises(OSError):
        Settings().save(path)
    assert [p.name for p in tmp_path.iterdir()] == ["settings.json"]


def test_write_json(tmp_path, monkeypatch):
    path = tmp_path / "out.json"
    write_json(path, {"b": 1, "a": [2]}, sort_keys=True)
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": [2], "b": 1}
    assert path.stat().st_mode & 0o777 == 0o600

    def boom(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(json, "dump", boom)
    with pytest.raises(OSError):
        write_json(path, {"new": True})
    assert [p.name for p in tmp_path.iterdir()] == ["out.json"]
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": [2], "b": 1}


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_write_json_refuses_a_number_json_does_not_have(tmp_path, value):
    # Python writes these as NaN and Infinity, which no other JSON reader accepts.
    path = tmp_path / "out.json"
    write_json(path, {"a": 1})
    with pytest.raises(ValueError):
        write_json(path, {"a": value})
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["out.json"]


@pytest.mark.parametrize("value", ["false", 0, None, "SECRET"])
def test_non_bool_mining_enabled_resets_to_stopped(value, caplog):
    with caplog.at_level(logging.WARNING, logger="src.config"):
        assert Settings(mining_enabled=value).mining_enabled is False
    assert [r.getMessage() for r in caplog.records] == [
        "Ignoring invalid mining_enabled in settings.json"
    ]


@pytest.mark.parametrize("field", ["disabled_campaigns", "preferred_campaigns"])
@pytest.mark.parametrize("value", [None, "abc", {"a": 1}, 5])
def test_non_list_campaign_lists_reset_with_field_name_only(field, value, caplog):
    with caplog.at_level(logging.WARNING, logger="src.config"):
        assert getattr(Settings(**{field: value}), field) == []
    assert [r.getMessage() for r in caplog.records] == [
        f"Ignoring invalid {field} in settings.json"
    ]


@pytest.mark.parametrize("field", ["disabled_campaigns", "preferred_campaigns"])
def test_campaign_lists_drop_only_non_string_items(field, caplog):
    with caplog.at_level(logging.WARNING, logger="src.config"):
        assert getattr(Settings(**{field: ["ok", 5, None, "two"]}), field) == ["ok", "two"]
    assert [r.getMessage() for r in caplog.records] == [
        f"Ignoring invalid {field} in settings.json"
    ]


def test_valid_campaign_lists_and_bool_kept(caplog):
    with caplog.at_level(logging.WARNING, logger="src.config"):
        s = Settings(disabled_campaigns=["a"], preferred_campaigns=[], mining_enabled=False)
    assert s.disabled_campaigns == ["a"] and s.mining_enabled is False and not caplog.records


def test_blocked_and_ignored_default_and_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    settings = Settings.load(path)
    assert settings.blocked_channels == [] and settings.ignored_rewards == []
    Settings(blocked_channels=["a_b-1"], ignored_rewards=["Hoodie"]).save(path)
    loaded = Settings.load(path)
    assert loaded.blocked_channels == ["a_b-1"] and loaded.ignored_rewards == ["Hoodie"]


def test_blocked_channels_validated_on_load(tmp_path, caplog):
    path = tmp_path / "settings.json"
    items = ["Good", "good", "bad slug", "", 5, None, "x" * 51, "a/b", "ok_2", "ok-3", "ok_2"]
    path.write_text(json.dumps({"blocked_channels": items}))
    with caplog.at_level(logging.WARNING, logger="src.config"):
        loaded = Settings.load(path)
    assert loaded.blocked_channels == ["good", "ok_2", "ok-3"]
    assert [r.getMessage() for r in caplog.records] == [
        "Ignoring invalid blocked_channels entries in settings.json"
    ]


def test_blocked_channels_capped_and_not_a_list(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"blocked_channels": [f"c{i}" for i in range(300)]}))
    assert len(Settings.load(path).blocked_channels) == 200
    path.write_text('{"blocked_channels": "abc", "ignored_rewards": 4}')
    loaded = Settings.load(path)
    assert loaded.blocked_channels == [] and loaded.ignored_rewards == []


def test_ignored_rewards_validated_on_load(tmp_path, caplog):
    path = tmp_path / "settings.json"
    items = [" Hoodie ", "hoodie", "", "   ", 7, "x" * 101, "Cap"]
    path.write_text(json.dumps({"ignored_rewards": items}))
    with caplog.at_level(logging.WARNING, logger="src.config"):
        loaded = Settings.load(path)
    assert loaded.ignored_rewards == ["Hoodie", "Cap"]
    assert [r.getMessage() for r in caplog.records] == [
        "Ignoring invalid ignored_rewards entries in settings.json"
    ]
    path.write_text(json.dumps({"ignored_rewards": [f"r{i}" for i in range(300)]}))
    assert len(Settings.load(path).ignored_rewards) == 200


def test_save_syncs_the_temp_file_before_the_replace(tmp_path, monkeypatch):
    events = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(
        os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b))[1]
    )
    Settings().save(tmp_path / "settings.json")
    assert events == ["fsync", "replace"]


def test_game_order_drops_ids_the_dashboard_would_reject():
    order = [{"id": i, "name": "G"} for i in (-1, 2**53, 0, 2**53 - 1, 7)]
    assert [g["id"] for g in Settings(game_order=order).game_order] == [0, 2**53 - 1, 7]


def test_channel_overrides_validated(tmp_path):
    path = tmp_path / "settings.json"
    stored = {"c1": "Good", "c2": "bad slug!", "c3": 7, "k" * 101: "ok"}
    path.write_text(json.dumps({"channel_overrides": stored}))
    assert Settings.load(path).channel_overrides == {"c1": "good"}
    assert Settings(channel_overrides={"c1": "Good", 5: "x"}).channel_overrides == {"c1": "good"}
    path.write_text('{"channel_overrides": ["c1"]}')
    assert Settings.load(path).channel_overrides == {}
    path.write_text("{}")
    assert Settings.load(path).channel_overrides == {}
    capped = {f"c{i}": "x" for i in range(300)}
    path.write_text(json.dumps({"channel_overrides": capped}))
    assert len(Settings.load(path).channel_overrides) == 200


def test_put_override_evicts_the_oldest_past_200(caplog):
    overrides = {f"c{i}": "a" for i in range(200)}
    with caplog.at_level(logging.WARNING, logger="src.config"):
        put_override(overrides, "c0", "b")  # an existing key is no new entry
        assert len(overrides) == 200 and overrides["c0"] == "b" and not caplog.records
        put_override(overrides, "new", "b")
    assert len(overrides) == 200 and "c0" not in overrides and overrides["new"] == "b"
    assert [r.getMessage() for r in caplog.records] == [
        "channel_overrides is full, dropping the oldest entry"
    ]


def test_a_new_override_survives_a_restart_with_a_full_list(tmp_path):
    path = tmp_path / "settings.json"
    settings = Settings(channel_overrides={f"c{i:03}": "a" for i in range(200)})
    put_override(settings.channel_overrides, "c999", "b")
    settings.save(path)
    loaded = Settings.load(path).channel_overrides
    assert len(loaded) == 200 and loaded["c999"] == "b" and "c000" not in loaded


def test_a_stored_list_over_the_cap_keeps_the_newest_overrides():
    # The file is sorted by campaign id, and Kick's ids (ULIDs) sort by age.
    stored = {f"c{i:03}": "a" for i in range(201)}
    kept = Settings(channel_overrides=stored).channel_overrides
    assert list(kept) == [f"c{i:03}" for i in range(1, 201)]


@pytest.mark.parametrize(
    ("text", "slug"),
    [
        ("SomeOne", "someone"),
        ("kick.com/SomeOne", "someone"),
        ("www.kick.com/someone", "someone"),
        ("https://kick.com/SomeOne/videos", "someone"),
        ("http://www.kick.com/some_one?x=1", "some_one"),
        ("https://kick.com/someone#top", "someone"),
        (" https://kick.com/someone/ ", "someone"),
        ("kick.com/name?x#y", "name"),
        ("kick.com/popout/Name/chat", "name"),
        ("https://www.kick.com/popout/name", "name"),
        ("kick.com/popout", None),
        ("kick.com/categories/x", None),
        ("kick.com/Videos/x", None),
        ("kick.com#frag", None),
        ("kick.com?name", None),
        ("kick.com/", None),
        ("kick.com/?x", None),
        ("javascript:alert(1)", None),
        ("https://evil.com/someone", None),
        ("https://kick.com.evil.com/someone", None),
        ("https://kick.com/", None),
        ("kick.com", None),
        ("ftp://kick.com/someone", None),
        ("a b", None),
        ("", None),
    ],
)
def test_parse_channel(text, slug):
    from src.config import parse_channel

    assert parse_channel(text) == slug


def test_channel_overrides_drop_an_empty_key():
    assert Settings(channel_overrides={"": "ab", "c1": "ab"}).channel_overrides == {"c1": "ab"}


def test_open_cases_defaults_on_and_round_trips(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"mining_enabled": true}')
    assert Settings.load(path).open_cases is True
    Settings(open_cases=False).save(path)
    assert Settings.load(path).open_cases is False


@pytest.mark.parametrize("bad", ["yes", 1, None, [], {}])
def test_open_cases_invalid_value_fails_closed(tmp_path, bad, caplog):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"open_cases": bad}))
    with caplog.at_level(logging.WARNING):
        assert Settings.load(path).open_cases is False
    assert "Ignoring invalid open_cases in settings.json" in caplog.text


def test_session_check_defaults_on_and_round_trips(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"mining_enabled": true}')
    assert Settings.load(path).session_check is True
    Settings(session_check=False).save(path)
    assert Settings.load(path).session_check is False


@pytest.mark.parametrize("bad", ["yes", 1, None, [], {}])
def test_session_check_invalid_value_fails_closed(tmp_path, bad, caplog):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"session_check": bad}))
    with caplog.at_level(logging.WARNING):
        assert Settings.load(path).session_check is False
    assert "Ignoring invalid session_check in settings.json" in caplog.text


def test_idle_watch_defaults_on_and_round_trips(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"mining_enabled": true}')
    loaded = Settings.load(path)
    assert loaded.idle_watch is True and loaded.idle_channels == []
    Settings(idle_watch=False, idle_channels=["chan_a", "a_b-1"]).save(path)
    loaded = Settings.load(path)
    assert loaded.idle_watch is False and loaded.idle_channels == ["chan_a", "a_b-1"]


@pytest.mark.parametrize("bad", ["yes", 1, None, [], {}])
def test_idle_watch_invalid_value_fails_closed(tmp_path, bad, caplog):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"idle_watch": bad}))
    with caplog.at_level(logging.WARNING):
        assert Settings.load(path).idle_watch is False
    assert "Ignoring invalid idle_watch in settings.json" in caplog.text


def test_idle_channels_cleaned_deduplicated_and_capped(tmp_path, caplog):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"idle_channels": [" CHAN_A ", "chan_a", "a b", 3, "ok_2"]}))
    with caplog.at_level(logging.WARNING):
        assert Settings.load(path).idle_channels == ["chan_a", "ok_2"]
    assert "Ignoring invalid idle_channels entries in settings.json" in caplog.text
    path.write_text(json.dumps({"idle_channels": [f"c{i}" for i in range(30)]}))
    assert Settings.load(path).idle_channels == [f"c{i}" for i in range(30)]
    path.write_text(json.dumps({"idle_channels": [f"c{i}" for i in range(60)]}))
    assert Settings.load(path).idle_channels == [f"c{i}" for i in range(50)]
    path.write_text('{"idle_channels": "abc"}')
    assert Settings.load(path).idle_channels == []


def test_link_settings_default_and_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    assert (Settings().link_state, Settings().mine_unlinked) == ({}, False)
    Settings(link_state={"O1": "linked", "campaign:x": "owner_unlinked"}, mine_unlinked=True).save(
        path
    )
    loaded = Settings.load(path)
    assert loaded.link_state == {"O1": "linked", "campaign:x": "owner_unlinked"}
    assert loaded.mine_unlinked is True


def test_link_settings_validation(caplog):
    junk = {
        "": "linked",
        "O1": "maybe",
        "O2": 5,
        7: "linked",
        "O3": "unlinked",
        "x" * 101: "linked",
    }
    with caplog.at_level(logging.WARNING, logger="src.config"):
        settings = Settings(link_state=junk, mine_unlinked="yes")
    assert settings.link_state == {"O3": "unlinked"}
    assert settings.mine_unlinked is False
    messages = sorted(r.getMessage() for r in caplog.records)
    assert messages == [
        "Ignoring invalid link_state entries in settings.json",
        "Ignoring invalid mine_unlinked in settings.json",
    ]
    for value in (None, [], "linked"):
        assert Settings(link_state=value).link_state == {}


@pytest.mark.parametrize(
    ("value", "warns"),
    [("linked", True), (["O1"], True), (5, True), (None, False), ([], False), ("", False)],
)
def test_a_link_state_that_is_no_object_is_dropped_with_a_warning(value, warns, caplog):
    with caplog.at_level(logging.WARNING, logger="src.config"):
        assert Settings(link_state=value).link_state == {}
    expected = ["Ignoring invalid link_state entries in settings.json"] if warns else []
    assert [r.getMessage() for r in caplog.records] == expected


def test_link_state_evicts_the_oldest_past_200(caplog):
    states = {f"k{i}": "linked" for i in range(200)}
    with caplog.at_level(logging.WARNING, logger="src.config"):
        put_link_state(states, "k0", "unlinked")  # an existing key is no new entry
        assert len(states) == 200 and not caplog.records
        put_link_state(states, "new", "linked")
    assert len(states) == 200 and "k0" not in states and states["new"] == "linked"
    assert [r.getMessage() for r in caplog.records] == [
        "link_state is full, dropping the oldest entry"
    ]
    over = {f"k{i}": "linked" for i in range(201)}
    assert list(Settings(link_state=over).link_state) == [f"k{i}" for i in range(1, 201)]


def test_invalid_mining_order_falls_back(caplog):
    assert Settings().mining_order == "priority"
    assert Settings(mining_order="ending_soonest").mining_order == "ending_soonest"
    for bad in ("soon", 3, None):
        with caplog.at_level(logging.WARNING, logger="src.config"):
            assert Settings(mining_order=bad).mining_order == "priority"
    assert "Ignoring invalid mining_order in settings.json" in caplog.text
