import asyncio
import logging
from dataclasses import replace

import pytest

from src.kick.api import ClaimResult
from src.kick.http import KickError
from src.kick.models import CaseReward, ChannelInfo, LiveChannel, Reward
from tests.test_discord import FakeSession
from tests.test_miner import FakeAPI, build, camp, frozen_clock, running, until, with_cases


URL = "https://discord.com/api/webhooks/1/abcdEFGH1234abcdEFGH1234"


def wired(tmp_path, api, **events):
    miner = build(tmp_path, api)
    miner.settings.discord_url = URL
    miner.settings.discord_events.update(events)
    miner.discord.session = FakeSession()
    return miner


def contents(miner):
    return [payload["embeds"][0]["description"] for _, payload in miner.discord.session.posts]


async def settle(miner, count, extra=0.15):
    await until(lambda: len(miner.discord.session.posts) >= count)
    await asyncio.sleep(extra)  # several refresh passes: a duplicate would show up here


async def test_claimed_sends_once_laid_out_like_twitchdropsminer(tmp_path):
    rewards = [
        Reward("c1-a", "A", "https://ext.cdn.kick.com/a.png", 60),
        Reward("c1-r", "R", "https://ext.cdn.kick.com/r.png", 60),
    ]
    api = FakeAPI([camp("c1", rewards=rewards)])
    api.progress_minutes = {"c1-r": 1.0}
    miner = wired(tmp_path, api)
    async with running(miner):
        await settle(miner, 1)
    [(_, body)] = miner.discord.session.posts
    [embed] = body["embeds"]
    assert embed["title"] == "\N{WRAPPED PRESENT} Drop Claimed!" and "description" not in embed
    assert [(f["name"], f["value"], f["inline"]) for f in embed["fields"]] == [
        ("Campaign", "c1", True),
        ("Game", "G", True),
        ("Drop", "2 of 2", True),
        ("Reward", "R", True),
    ]
    assert embed["image"] == {"url": "https://ext.cdn.kick.com/r.png"} and "thumbnail" not in embed


async def test_claimed_counts_the_drops_by_their_minutes(tmp_path):
    # Kick lists rewards in any order; the one of 60 minutes comes first, whatever its place.
    rewards = [Reward("c1-b", "Big", "", 120), Reward("c1-s", "Small", "", 60)]
    api = FakeAPI([camp("c1", rewards=rewards)])
    api.progress_minutes = {"c1-s": 1.0}
    miner = wired(tmp_path, api)
    async with running(miner):
        await settle(miner, 1)
    [embed] = miner.discord.session.posts[0][1]["embeds"]
    assert ("Drop", "1 of 2") in [(f["name"], f["value"]) for f in embed["fields"]]


async def test_claimed_plain_text_fallback_keeps_the_sentence(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    miner = wired(tmp_path, api)
    miner.discord.session = FakeSession(400, 204)
    async with running(miner):
        await settle(miner, 2)
    assert miner.discord.session.posts[1][1]["content"] == "Claimed R (G, c1)"


async def test_claimed_switch_off(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    miner = wired(tmp_path, api, claimed=False)
    async with running(miner):
        await until(lambda: api.claims)
        await asyncio.sleep(0.1)
    assert contents(miner) == []


async def test_names_are_escaped_and_mentions_disabled(tmp_path):
    campaign = camp("c1", rewards=[Reward("r", "**@everyone** _x_", "", 60)])
    api = FakeAPI([campaign])
    api.progress_minutes = {"r": 1.0}
    miner = wired(tmp_path, api)
    async with running(miner):
        await settle(miner, 1)
    [embed] = miner.discord.session.posts[0][1]["embeds"]
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert fields["Reward"] == "\\*\\*@everyone\\*\\* \\_x\\_"
    assert miner.discord.session.posts[0][1]["allowed_mentions"] == {"parse": []}


async def test_needs_link_once_per_campaign_with_link(tmp_path):
    campaign = camp("c1")
    campaign.organization = "Acme"
    api = FakeAPI([campaign])
    api.progress_minutes = {"c1-r": 1.0}
    api.claim_result = ClaimResult(False, "https://x.example/link")
    miner = wired(tmp_path, api)
    async with running(miner):
        await settle(miner, 1, extra=0.3)
    assert contents(miner) == ["c1: link your Acme account to claim R\nhttps://x.example/link"]


async def test_needs_link_fires_again_after_it_cleared(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    api.claim_result = ClaimResult(False, "https://x.example/link")
    miner = wired(tmp_path, api, claimed=False)
    async with running(miner):
        await settle(miner, 1)
        api.claimed.add("c1-r")  # linked and claimed on kick.com: the link clears
        await until(lambda: not any(c.connect_url for c in miner.campaigns))
        api.claimed.discard("c1-r")
        await settle(miner, 2)
    assert len(contents(miner)) == 2


async def test_needs_link_switch_off(tmp_path):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    api.claim_result = ClaimResult(False, "https://x.example/link")
    miner = wired(tmp_path, api, needs_link=False)
    async with running(miner):
        await until(lambda: any(c.connect_url for c in miner.campaigns))
        await asyncio.sleep(0.1)
    assert contents(miner) == []


async def test_signed_out_after_failed_renewal(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = wired(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.auth_error = True
        await settle(miner, 1)
    assert len(contents(miner)) == 1 and "sign in" in contents(miner)[0].lower()


async def test_signed_out_not_sent_when_renewal_works(tmp_path):
    api = FakeAPI([camp("c1")])

    async def renew(*, seed=None):
        api.auth_error = False
        return [{"name": "session_token", "domain": ".kick.com", "value": "y"}]

    miner = build(tmp_path, api, renew=renew)
    miner.settings.discord_url = URL
    miner.discord.session = FakeSession()
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.auth_error = True
        await until(lambda: miner.viewers[0].cancelled)
        await until(lambda: len(miner.viewers) == 2 and miner.state == "watching")
    assert contents(miner) == []


async def test_wont_finish_once_per_campaign_and_off_by_default(tmp_path):
    slow = camp("c1", ends_in_h=1, rewards=[Reward("r", "R", "", 600)])
    api = FakeAPI([slow])
    off = wired(tmp_path, api)
    async with running(off):
        await until(lambda: off.state == "watching")
        await asyncio.sleep(0.1)
    assert contents(off) == []
    on = wired(tmp_path, FakeAPI([slow]), wont_finish=True)
    async with running(on):
        await settle(on, 1, extra=0.3)
    assert len(contents(on)) == 1 and contents(on)[0].startswith("c1 will not finish")


async def test_wont_finish_not_sent_when_it_fits(tmp_path):
    miner = wired(tmp_path, FakeAPI([camp("c1")]), wont_finish=True)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await asyncio.sleep(0.1)
    assert contents(miner) == []


async def test_wont_finish_skips_an_ignored_long_reward(tmp_path):
    rewards = [Reward("a", "A", "", 60), Reward("big", "Big", "", 600)]
    miner = wired(tmp_path, FakeAPI([camp("c1", ends_in_h=2, rewards=rewards)]), wont_finish=True)
    miner.settings.ignored_rewards = ["Big"]
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await asyncio.sleep(0.3)
    assert contents(miner) == []


@pytest.mark.parametrize("unlisted,sent", [("skip", False), ("mine", True)])
async def test_wont_finish_skips_a_game_outside_the_priority_list(tmp_path, unlisted, sent):
    slow = camp("c1", ends_in_h=1, rewards=[Reward("r", "R", "", 600)])
    miner = wired(tmp_path, FakeAPI([slow]), wont_finish=True)
    miner.settings.game_order = [{"id": 1, "name": "Other"}]
    miner.settings.unlisted = unlisted
    async with running(miner):
        await until(lambda: miner.campaigns)
        await asyncio.sleep(0.3)
    assert len(contents(miner)) == sent


@pytest.mark.parametrize("extra,sent", [(5, False), (6, True)])
async def test_wont_finish_allows_five_minutes_of_grace(tmp_path, extra, sent):
    tight = camp("c1", ends_in_h=1, rewards=[Reward("r", "R", "", 60 + extra)])
    miner = wired(tmp_path, FakeAPI([tight]), wont_finish=True)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await asyncio.sleep(0.3)
    assert len(contents(miner)) == sent


async def test_new_campaign_not_on_first_refresh_then_once_per_id(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = wired(tmp_path, api, new_campaign=True)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await asyncio.sleep(0.1)
        assert contents(miner) == []
        api.source.append(camp("c2"))
        await settle(miner, 1, extra=0.3)
    assert len(contents(miner)) == 1 and contents(miner)[0].startswith("New campaign: c2")


async def test_new_campaign_default_off(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = wired(tmp_path, api)
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.source.append(camp("c2"))
        await asyncio.sleep(0.3)
    assert contents(miner) == []


async def test_403_sends_kick_trouble_once(tmp_path):
    api = FakeAPI([camp("c1")])
    miner = wired(tmp_path, api)

    async def refused():
        raise KickError(403)

    api.campaigns = refused
    async with running(miner):
        await settle(miner, 1, extra=0.3)
    assert len(contents(miner)) == 1


async def test_a_403_in_the_pick_after_good_refreshes_is_one_message_per_outage(tmp_path):
    miner = wired(tmp_path, FakeAPI([camp("c1")]))
    frozen_clock(miner)
    # True: the pick is refused; False: a good pass; a number: a good pass that many seconds later
    outcomes = [True, True, False, True, 900, 900, True]
    passes = []

    async def pick():
        passes.append(1)
        if len(passes) > len(outcomes):
            await asyncio.sleep(30)
        outcome = outcomes[len(passes) - 1]
        if outcome is True:
            raise KickError(403)
        miner.clock[0] += outcome

    miner._select_and_watch = pick
    async with running(miner):
        await until(lambda: len(passes) > len(outcomes))
        await asyncio.sleep(0.1)
    assert len(contents(miner)) == 2  # half an hour without a 403 ended the first outage


async def test_run_owns_the_sender_and_cancels_it(tmp_path):
    miner = wired(tmp_path, FakeAPI([camp("c1")]))
    task = asyncio.create_task(miner.run())
    await until(lambda: miner.state == "watching")
    sender = miner._sender
    assert sender is not None and not sender.done()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert sender.done()


def test_set_discord_saves_and_rolls_back(tmp_path, monkeypatch):
    miner = build(tmp_path, FakeAPI([]))
    miner.discord.failing = 404
    miner.set_discord(url=URL, events={"claimed": False})
    assert miner.settings.discord_url == URL and miner.settings.discord_events["claimed"] is False
    assert miner.discord.failing == 0  # a new URL starts clean
    assert "abcdEFGH1234" in miner.settings_path.read_text()
    miner.set_discord(url=None, events={"wont_finish": True})
    assert miner.settings.discord_url == URL  # no URL given: unchanged
    miner.set_discord(remove=True)
    assert miner.settings.discord_url == ""

    def boom(path):
        raise OSError("disk")

    miner.settings.discord_url = URL
    monkeypatch.setattr(miner.settings, "save", boom)
    with pytest.raises(OSError):
        miner.set_discord(url=URL.replace("1234", "9999"), events={"claimed": True})
    assert miner.settings.discord_url == URL and miner.settings.discord_events["claimed"] is False


async def test_failed_send_log_never_has_url(tmp_path, caplog):
    api = FakeAPI([camp("c1")])
    api.progress_minutes = {"c1-r": 1.0}
    miner = wired(tmp_path, api)
    miner.discord.session = FakeSession(404)
    with caplog.at_level(logging.INFO):
        async with running(miner):
            await settle(miner, 1)
    assert "abcdEFGH1234" not in caplog.text
    assert "Discord webhook failed: HTTP 404" in caplog.text


async def test_signed_out_not_sent_when_a_token_was_pasted_during_the_renewal(tmp_path):
    api = FakeAPI([camp("c1")])
    entered = asyncio.Event()
    gate = asyncio.Event()

    async def renew(*, seed=None):
        entered.set()
        await gate.wait()
        api.auth_error = False  # the pasted token works
        miner.sessions.save([{"name": "session_token", "domain": ".kick.com", "value": "new"}])
        raise RuntimeError("renewal failed")

    miner = build(tmp_path, api, renew=renew)
    miner.settings.discord_url = URL
    miner.discord.session = FakeSession()
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.auth_error = True
        await until(entered.is_set)
        gate.set()
        await asyncio.sleep(0.2)
    assert contents(miner) == [] and miner.sessions.present


async def test_watching_event_once_per_stream(tmp_path):
    channel = ChannelInfo("a", 1, 2, True, [7], "A*", "Title", 10)
    api = FakeAPI([camp("c1")], channels={"a": channel})
    miner = wired(tmp_path, api, watching=True)
    async with running(miner):
        await settle(miner, 1, extra=0.3)  # several passes on the same target
        assert len(contents(miner)) == 1
        api.channels["a"] = replace(channel, livestream_id=3)
        await settle(miner, 2)
    assert len(contents(miner)) == 2
    embed = miner.discord.session.posts[0][1]["embeds"][0]
    assert embed["title"] == "Now watching" and embed["description"] == r"A\*: Title"
    assert embed["url"] == "https://kick.com/a"
    assert "image" not in embed  # the channel API's stream.kick.com picture is blocked by Kick
    assert {f["name"]: f["value"] for f in embed["fields"]} == {
        "Game": "G",
        "Campaign": "c1",
        "Reward": "R",
        "Viewers": "10",
    }


async def test_watching_event_off_by_default(tmp_path):
    miner = wired(tmp_path, FakeAPI([camp("c1")]))
    async with running(miner):
        await until(lambda: miner.state == "watching")
        await asyncio.sleep(0.1)
    assert contents(miner) == []


class FollowedRefusedAPI(FakeAPI):
    """A category campaign whose results hold one live channel; followed 'zfollow' is outside them."""

    def __init__(self):
        super().__init__([camp("c1", channels=())], {"r00": ChannelInfo("r00", 1, 2, True, [7])})
        self.followed_slugs = {"zfollow"}
        self.status = None

    async def channel(self, slug):
        if slug == "zfollow" and self.status:
            self.channel_calls.append(slug)
            raise KickError(self.status)
        return (
            await super().channel(slug)
            if slug in self.channels
            else ChannelInfo(slug, 1, None, False, [])
        )

    async def live_in_category(self, category_id, limit=24):
        return [LiveChannel("r00", None, "", True)]


@pytest.mark.parametrize("status", [403, 429])
async def test_refused_followed_extra_keeps_the_watch_and_sends_no_signed_out(tmp_path, status):
    api = FollowedRefusedAPI()
    miner = wired(tmp_path, api)
    miner.refresh_every, miner.poll_every = 0.8, 0.1
    async with running(miner):
        await until(lambda: miner.state == "watching")
        api.status = status  # Kick starts refusing the optional lookup at the next pass
        await until(lambda: "zfollow" in miner.failed, timeout=3)
        await asyncio.sleep(0.2)  # a raised refusal would hold the miner idle for refresh_every
        assert miner.state == "watching" and "idle" not in miner.states
        assert miner.target.channel.slug == "r00"
        assert len(miner.viewers) == 1 and not miner.viewers[0].cancelled
    assert contents(miner) == []
    assert api.channel_calls.count("zfollow") == 1  # on cooldown afterwards


async def test_opened_case_sends_a_claimed_message(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]))
    miner = wired(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await settle(miner, 1)
    fields = [
        {f["name"]: f["value"] for f in e["fields"]}
        for _, b in miner.discord.session.posts
        for e in b["embeds"]
    ]
    assert {f["Case"] for f in fields} == {"Daily Reward", "Sunset Reward Case"}
    assert {f["Rarity"] for f in fields} == {"rare"}
    assert all(set(f) == {"Case", "Rarity"} for f in fields)  # no Reward field repeating it


async def test_opened_case_message_shows_the_card_and_details(tmp_path):
    reward = CaseReward(
        rarity="*rare*",
        image="https://images.kick.com/card.png",
        bonus_minutes=30,
    )
    api = with_cases(FakeAPI([camp("c1")]), reward=reward)
    miner = wired(tmp_path, api)
    miner.refresh_every = 60
    async with running(miner):
        await settle(miner, 1)
    for embed in [e for _, body in miner.discord.session.posts for e in body["embeds"]]:
        fields = {f["name"]: f["value"] for f in embed["fields"]}
        assert fields["Rarity"] == r"\*rare\*"  # Kick text stays escaped
        assert fields["Watch time bonus"] == "+30 min" and "Reward" not in fields
        assert embed["image"] == {"url": "https://images.kick.com/card.png"}


async def test_opened_case_message_follows_the_claimed_switch(tmp_path):
    api = with_cases(FakeAPI([camp("c1")]))
    miner = wired(tmp_path, api, claimed=False)
    miner.refresh_every = 60
    async with running(miner):
        await until(lambda: len(api.case_claims) == 2)
        await asyncio.sleep(0.1)
    assert contents(miner) == []
