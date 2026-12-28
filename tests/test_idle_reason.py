import re
from datetime import timedelta
from pathlib import Path

import pytest

from src.config import Settings
from src.kick.api import ClaimResult
from src.kick.models import Reward
from src.miner import no_campaign_text, untried_text
from tests.test_miner import NOW, FakeAPI, FakeWatch, build, camp, running, until


EMPTY = "Kick lists no campaigns"
UNREADABLE = "Kick's campaign list cannot be read in full"
ENDED = "Every campaign has ended"
CLAIM = "Earned rewards are waiting for their claim"
OFF = "Every open campaign with a reward left is switched off or skipped"
OFF_LATER = "Every campaign with a reward left is switched off or skipped"
UPCOMING = "No campaign with a reward left has started yet"
EARNED = "Everything is earned in the open campaigns"
LINK = "No campaign can be mined: an account link is missing"
REFUSED = "No campaign can be mined: Kick refused a claim"
NOT_ALLOWED = "Every campaign left to mine is blocked, ignored or not on your priority list"
CLAIM_LINK = "Earned rewards cannot be claimed: an account link is missing"
CLAIM_REFUSED = "Earned rewards cannot be claimed: Kick refused the claim"
OFF_LIST = "Every campaign left to mine is of a game not on your priority list"


def reward(progress=0.0, claimed=False, minutes=60, name="R"):
    return Reward(f"{name}-{progress}-{claimed}", name, "", minutes, progress, claimed)


def left(cid="left", **kwargs):
    return camp(cid, rewards=[reward()], **kwargs)


def claimed(cid="claimed", **kwargs):
    return camp(cid, rewards=[reward(1, True)], **kwargs)


def done(cid="done", **kwargs):
    return camp(cid, rewards=[reward(1)], **kwargs)


def ended(cid="ended"):
    return camp(cid, ends_in_h=-1, rewards=[reward()], status="expired")


def upcoming(cid="upcoming", **kwargs):
    campaign = left(cid, **kwargs)
    campaign.starts_at = NOW + timedelta(hours=1)
    return campaign


def text(campaigns, *, unreadable=False, final=frozenset(), **settings):
    return no_campaign_text(
        campaigns, NOW, Settings(**settings), unreadable=unreadable, final=final
    )


def test_empty_list():
    assert text([]) == EMPTY


@pytest.mark.parametrize(
    "broken",
    [
        left(category=None),
        camp("no-minutes", rewards=[reward(minutes=0)]),
        camp("no-rewards", rewards=[]),
        left(status="unknown"),
    ],
    ids=["category", "minutes", "rewards", "status"],
)
def test_unreadable_campaign_is_never_earned(broken):
    assert text([claimed(), broken]) == UNREADABLE


def test_every_campaign_ended():
    assert text([ended("a"), ended("b")]) == ENDED
    assert text([camp("past", ends_in_h=-1, rewards=[reward()])]) == ENDED


def test_waiting_for_claim():
    assert text([done(), claimed()]) == CLAIM


def test_all_switched_off():
    assert text([left()], disabled_campaigns=["left"]) == OFF


def test_none_started():
    assert text([upcoming()]) == UPCOMING


def test_everything_earned():
    assert text([claimed("a"), claimed("b"), ended()]) == EARNED


@pytest.mark.parametrize(
    ("campaigns", "kwargs", "want"),
    [
        ([], {"unreadable": True}, EMPTY),  # an empty list is unusable too
        ([ended()], {"unreadable": True}, UNREADABLE),
        ([done()], {"unreadable": True}, UNREADABLE),
        ([claimed()], {"unreadable": True}, UNREADABLE),  # earned needs a usable list
        # the claim is what the owner can still act on
        ([ended("a"), done("b", ends_in_h=-1, status="expired")], {}, CLAIM),
        ([done("old", ends_in_h=-1, status="expired")], {}, CLAIM),
        ([done(), left()], {"disabled_campaigns": ["left"]}, CLAIM),
        ([done(), upcoming()], {}, CLAIM),
        ([done("old", ends_in_h=-1, status="expired"), claimed()], {}, CLAIM),
        ([left(), upcoming()], {"disabled_campaigns": ["left"]}, OFF),
        ([left(), claimed()], {"disabled_campaigns": ["left"]}, OFF),
        ([left(), ended()], {"disabled_campaigns": ["left"]}, OFF),
        ([upcoming(), claimed()], {}, UPCOMING),
        ([upcoming(), ended()], {}, UPCOMING),
        ([upcoming("off"), upcoming()], {"disabled_campaigns": ["off"]}, UPCOMING),
        ([upcoming(), claimed()], {"disabled_campaigns": ["upcoming"]}, OFF_LATER),
    ],
)
def test_precedence(campaigns, kwargs, want):
    assert text(campaigns, **kwargs) == want


def test_a_claim_kick_will_never_pay_is_not_waiting():
    old = done("old", ends_in_h=-1, status="expired")
    assert text([old, claimed()], final={("old", old.rewards[0].id)}) == EARNED


@pytest.mark.parametrize(
    ("campaign", "settings"),
    [
        (left(), {"disabled_campaigns": ["left"]}),
        (camp("ign", rewards=[reward(1)]), {"ignored_rewards": ["r"]}),
        (upcoming(), {"disabled_campaigns": ["upcoming"]}),
        (upcoming(), {"unlisted": "skip", "game_order": [{"id": 8, "name": "H"}]}),
        (upcoming(), {"blocked_channels": ["a"]}),
        (upcoming(), {"ignored_rewards": ["r"]}),
    ],
)
def test_a_choice_is_never_earned(campaign, settings):
    assert "switched off or skipped" in text([campaign, claimed()], **settings)


@pytest.mark.parametrize(
    "settings",
    [
        {"disabled_campaigns": ["left"]},
        {"unlisted": "skip", "game_order": [{"id": 8, "name": "H"}]},
        {"blocked_channels": ["a"]},
        {"ignored_rewards": ["r"]},
    ],
)
async def test_a_choice_is_never_earned_in_the_miner(tmp_path, settings):
    miner = build(tmp_path, FakeAPI([left(), claimed()]))
    miner.api.claimed = {claimed().rewards[0].id}
    for name, value in settings.items():
        setattr(miner.settings, name, value)
    async with running(miner):
        await until(lambda: miner.state == "idle")
        assert "earned" not in miner.reason


async def test_a_kept_list_after_an_empty_answer_is_not_called_earned(tmp_path):
    earned = claimed()
    api = FakeAPI([earned])
    api.claimed = {earned.rewards[0].id}
    miner = build(tmp_path, api)
    miner.settings.idle_watch = False
    async with running(miner):
        await until(lambda: miner.reason == EARNED)
        api.source = []
        await until(lambda: miner._list_unusable and miner.reason != EARNED)
        assert miner.campaigns and miner.reason == UNREADABLE
    miner._list_unusable = (
        False  # a refresh that failed next clears it; the list is still the kept one
    )
    assert miner._idle_reason(miner.ranking(), miner.now()) == UNREADABLE


async def test_the_reason_is_logged_once_and_again_when_it_changes(tmp_path, caplog):
    earned = claimed()
    api = FakeAPI([earned])
    api.claimed = {earned.rewards[0].id}
    miner = build(tmp_path, api)
    miner.settings.idle_watch = False  # it would append "; watching a meanwhile"

    def lines():
        return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Idle: ")]

    async def passes():
        seen = api.campaign_calls
        await until(lambda: api.campaign_calls >= seen + 3)

    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: miner.reason == EARNED)
            await passes()
            assert lines() == [f"Idle: {EARNED}"]
            api.source = [earned, upcoming()]
            await until(lambda: miner.reason == UPCOMING)
            await passes()
            assert lines() == [f"Idle: {EARNED}", f"Idle: {UPCOMING}"]
            api.source = [left()]
            await until(lambda: miner.state == "watching")
            # mined in between: the same reason as before is news again
            api.source = [earned, upcoming()]
            await until(lambda: miner.state == "idle" and miner.reason == UPCOMING)
    assert lines() == [f"Idle: {EARNED}", f"Idle: {UPCOMING}", f"Idle: {UPCOMING}"]


def half_done(cid="c1"):
    """A filled first reward to claim, and one still to watch for."""
    first = Reward("first", "R", "", 60, 1.0)
    return camp(cid, rewards=[first, Reward("second", "R", "", 120, 0.5)])


async def idle_reason(miner):
    miner.settings.idle_watch = False
    async with running(miner):
        await until(lambda: miner.state == "idle")
    return miner.reason


@pytest.mark.parametrize(("status", "want"), [(400, LINK), (422, REFUSED)], ids=["link", "refused"])
async def test_a_refusal_is_not_a_missing_channel(tmp_path, status, want):
    campaign = half_done()
    if status == 400:  # Kick's bare 400 for an unlinked sponsor
        campaign.link_url, campaign.organization_id = "https://l.example", "o"
    api = FakeAPI([campaign])
    api.claim_result = ClaimResult(False, status=status)
    assert await idle_reason(build(tmp_path, api)) == want
    assert api.channel_calls == []  # no channel was looked up


UNLINKED, REFUSAL = "link your Org account first", "Kick refused its claim"
UNLISTED, BLOCKED = "not in your priority list", "all its channels are blocked"
HELD, IGNORED = "no progress credited; retrying later", "all remaining rewards are ignored"


@pytest.mark.parametrize(
    ("reasons", "want"),
    [
        ({UNLINKED, REFUSAL, BLOCKED, UNLISTED}, LINK),
        ({"needs an account link", HELD}, LINK),
        ({REFUSAL, HELD, UNLISTED}, REFUSED),
        (
            {HELD, BLOCKED},
            "Kick credited no progress on any campaign that is left; the miner retries later",
        ),
        ({BLOCKED, UNLISTED}, NOT_ALLOWED),
        ({IGNORED, UNLISTED}, NOT_ALLOWED),
        ({BLOCKED}, "Every channel of the enabled campaigns is blocked"),
    ],
)
def test_untried_mix_names_what_the_owner_can_act_on(reasons, want):
    assert untried_text(reasons) == want


async def test_only_games_off_the_list_is_not_a_missing_channel(tmp_path):
    api = FakeAPI([claimed("listed", category=8), left("unlisted")])
    api.claimed = {claimed().rewards[0].id}
    miner = build(tmp_path, api)
    miner.settings.unlisted, miner.settings.game_order = "skip", [{"id": 8, "name": "H"}]
    assert await idle_reason(miner) == OFF_LIST


@pytest.mark.parametrize("ended", [False, True])
async def test_a_claim_that_waits_for_a_link_says_so(tmp_path, ended):
    api = FakeAPI([done("old", ends_in_h=-1, status="expired") if ended else done()])
    api.claim_result = ClaimResult(False, connect_url="https://l.example/link", status=400)
    assert await idle_reason(build(tmp_path, api)) == CLAIM_LINK


async def test_a_refused_claim_of_the_last_reward_says_so(tmp_path):
    api = FakeAPI([done()])
    api.claim_result = ClaimResult(False, status=422)
    assert await idle_reason(build(tmp_path, api)) == CLAIM_REFUSED


async def test_the_miner_drops_a_claim_kick_will_never_pay(tmp_path):
    api = FakeAPI([done("old", ends_in_h=-1, status="expired")])
    api.claim_result = ClaimResult(False, status=422)  # final for an ended campaign
    assert await idle_reason(build(tmp_path, api)) == ENDED


async def test_no_idle_line_from_settings_that_changed_while_the_watch_stopped(tmp_path, caplog):
    api = FakeAPI([camp("mined"), camp("off")])
    miner = build(tmp_path, api)
    miner.settings.idle_watch = False
    miner.settings.disabled_campaigns = ["off"]
    selecting = []
    select = miner._select_and_watch

    async def selecting_and_watching():
        selecting.append(True)
        try:
            await select()
        finally:
            selecting.pop()

    class Watch(FakeWatch):
        async def run(self):
            try:
                await super().run()
            finally:  # a dashboard request while the pick awaits the cancelled watch
                if selecting and "off" in miner.settings.disabled_campaigns:
                    miner.set_enabled("off", True)

    miner._select_and_watch = selecting_and_watching
    miner.viewer_factory = lambda api, channel, **kw: Watch(miner.viewers, channel, **kw)
    with caplog.at_level("INFO", logger="src.miner"):
        async with running(miner):
            await until(lambda: miner.state == "watching" and miner.target.campaign.id == "mined")
            api.claimed = {"mined-r"}  # claimed on kick.com: nothing is left of it
            api.progress_minutes = {"mined-r": 1.0}
            await until(lambda: miner.target is not None and miner.target.campaign.id == "off")
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("Idle: ")] == []


def test_dashboard_reads_the_states_as_the_miner_means_them():
    """An empty or unreadable list is Kick's trouble (amber); the other states are waiting."""
    app = (Path(__file__).parent.parent / "web" / "static" / "app.js").read_text("utf-8")
    line = re.search(r"const WAITING_REASONS = \[(.*?)\];", app).group(1)
    prefixes = tuple(re.findall(r"'([^']*)'", line))
    waiting = [ENDED, CLAIM, OFF, OFF_LATER, UPCOMING, EARNED, LINK, REFUSED, OFF_LIST]
    waiting += [NOT_ALLOWED, CLAIM_LINK, CLAIM_REFUSED]
    assert [t for t in waiting if not t.startswith(prefixes)] == []
    assert [t for t in (EMPTY, UNREADABLE) if t.startswith(prefixes)] == []
    assert "No campaign of a game".startswith(prefixes)
