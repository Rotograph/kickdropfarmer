import json
from dataclasses import dataclass
from urllib.parse import quote

from src.kick.http import AuthError, KickError, KickHTTP
from src.kick.models import (
    Campaign,
    CaseReward,
    Challenge,
    ChannelInfo,
    LiveChannel,
    Reward,
    _dict,
    apply_progress,
    parse_campaigns,
    parse_challenge_reward,
    parse_challenges,
    parse_channel,
    parse_followed,
    parse_livestreams,
    parse_stream_thumbnail,
)


WEB = "https://web.kick.com/api/v1"
# from GrubDrops wswatch.go
VIEWER_TOKEN_URL = "https://websockets.kick.com/viewer/v1/token"

# kick-api crate 0.1.9 live_chat.rs; route answers 401 without auth
FOLLOWED_URL = "https://kick.com/api/v2/channels/followed"

# Kick's web client sends this on every call (Kick web JS); only the
# gamification calls add it, the drops calls work without.
APP_PLATFORM = {"x-app-platform": "web"}


@dataclass
class ClaimResult:
    ok: bool
    connect_url: str = ""
    message: str = ""
    status: int = 0  # HTTP status of a refused claim


class KickAPI:
    def __init__(self, http: KickHTTP):
        self.http = http

    async def campaigns(self) -> list[Campaign]:
        return parse_campaigns(await self.http.get_json(f"{WEB}/drops/campaigns"))

    async def progress(self, campaigns: list[Campaign]) -> None:
        apply_progress(campaigns, await self.http.get_json(f"{WEB}/drops/progress", auth=True))

    async def claim(self, campaign: Campaign, reward: Reward) -> ClaimResult:
        body = {"reward_id": reward.id, "campaign_id": campaign.id}
        try:
            reply = await self.http.post_json(f"{WEB}/drops/claim", body, auth=True)
        except AuthError:
            raise
        except KickError as error:
            try:
                data = json.loads(error.body)
            except ValueError:
                data = {}
            data = data if isinstance(data, dict) else {}
            return ClaimResult(
                False,
                str(data.get("connect_url") or ""),
                str(data.get("message") or error),
                error.status,
            )
        ok = isinstance(reply, dict) and reply.get("message") == "Success"
        return ClaimResult(ok, message="" if ok else str(reply)[:200])

    async def challenges(self) -> list[Challenge]:
        return parse_challenges(
            await self.http.get_json(
                f"{WEB}/gamification/challenges", auth=True, extra=APP_PLATFORM
            )
        )

    async def claim_challenge(self, challenge_id: str) -> CaseReward | None:
        """Open one claimable case; returns the reward (empty when the reply names nothing), None
        when the reply is not a success. Sent once: opening a case cannot be undone."""
        url = f"{WEB}/gamification/challenges/{quote(challenge_id, safe='')}/claim"
        return parse_challenge_reward(
            await self.http.post_json(url, None, auth=True, extra=APP_PLATFORM, retry=False)
        )

    async def channel(self, slug: str) -> ChannelInfo:
        return parse_channel(
            slug, await self.http.get_json(f"https://kick.com/api/v2/channels/{slug}")
        )

    async def stream_thumbnail(self, slug: str) -> str:
        # The channel route's stream.kick.com thumbnail answers 403; this one loads.
        return parse_stream_thumbnail(
            await self.http.get_json(f"https://kick.com/api/v2/channels/{slug}/livestream")
        )

    async def followed(self) -> set[str]:
        # Limit: the cursor parameter is unknown, so only the first page is read; upgrade once it is verified.
        return parse_followed(await self.http.get_json(FOLLOWED_URL, auth=True))

    async def live_in_category(self, category_id: int, limit: int = 24) -> list[LiveChannel]:
        url = f"{WEB}/livestreams?limit={limit}&sort=viewer_count_desc&category_id={category_id}"
        return parse_livestreams(await self.http.get_json(url))

    async def viewer_token(self) -> str:
        reply = await self.http.get_json(VIEWER_TOKEN_URL, auth=True)
        token = _dict(_dict(reply).get("data")).get("token")
        if not isinstance(token, str) or not token:
            raise KickError(200)
        return token
