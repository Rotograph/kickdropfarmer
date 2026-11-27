"""Check that the Kick endpoints and JSON fields the app reads still exist.

Usage: uv run python scripts/check_kick_api.py
Exit code 1 when a check fails. Prints one line per check.
"""

import http.client
import json
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor


UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
WEB = "https://web.kick.com/api/v1"
CHANNELS = "https://kick.com/api/v2/channels"
failed = False


def check(name, ok, detail=""):
    global failed  # noqa: PLW0603
    failed |= not ok
    print(f"{'PASS' if ok else 'FAIL'} {name} {detail}".rstrip())


def get(url):
    """The HTTP status and the JSON body; status 0 when there is no usable answer."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as e:
        return e.code, None
    # OSError holds URLError and TimeoutError, HTTPException a reply cut off, ValueError bad JSON.
    except (OSError, http.client.HTTPException, ValueError) as e:
        sys.stderr.write(f"{url}: {type(e).__name__}: {e}\n")  # one write: this runs in threads
        return 0, None


# The fields in the checks below mirror what src/kick/models.py and src/kick/api.py read.
def check_campaigns(status, body):
    campaigns = (body or {}).get("data") or []
    check(
        "campaigns endpoint",
        status == 200 and isinstance(campaigns, list),
        f"HTTP {status}, {len(campaigns)} campaigns",
    )
    active = [c for c in campaigns if c.get("status") == "active"]
    check("active campaigns", bool(active), f"{len(active)} active")
    for key in (
        "id",
        "name",
        "status",
        "starts_at",
        "ends_at",
        "rewards",
        "channels",
        "connect_url",
    ):
        check(f"campaign.{key}", all(key in c for c in campaigns))
    # Global drops (no channels) need category.id to find streamers; some expired campaigns lack it.
    check("active campaign.category.id", all((c.get("category") or {}).get("id") for c in active))
    check(
        "campaign.organization.id",
        all(
            isinstance(o, dict)
            and isinstance(o.get("id"), (str, int))
            and not isinstance(o["id"], bool)
            and o["id"]
            for o in (c.get("organization") for c in active)
        ),
    )
    channels = [ch for c in active for ch in c.get("channels") or []]
    orgs = [c.get("organization") for c in active]
    check(
        "campaign.organization.name",
        all(isinstance(o, dict) and isinstance(o.get("name"), str) for o in orgs),
        f"{sum(1 for o in orgs if o)} of {len(orgs)} active",
    )
    check(
        "channel.slug/user",
        all("slug" in ch and "user" in ch for ch in channels),
        f"{len(channels)} channels",
    )


def check_livestreams(status, body):
    """Returns the slug of the biggest live channel, for the channel probes."""
    streams = ((body or {}).get("data") or {}).get("livestreams") or []
    check("livestreams endpoint", status == 200 and bool(streams), f"HTTP {status}")
    if not streams:
        return "kick"
    # Display fields of the channel list: a missing one only hides text or the picture, so WARN, never a failure.
    for name in ("viewer_count", "title", "show_view_count"):
        print(f"{'PASS' if streams[0].get(name) is not None else 'WARN'} livestreams {name}")
    thumbnail = (streams[0].get("thumbnail") or {}).get("src")
    print(f"{'PASS' if thumbnail else 'WARN'} livestreams thumbnail.src")
    return streams[0]["channel"]["slug"]


def check_channel(slug, status, body):
    live = (body or {}).get("livestream") or {}
    check("channel endpoint", status == 200 and body is not None, f"HTTP {status} ({slug})")
    check("channel.id is int", isinstance((body or {}).get("id"), int))
    check(
        "livestream.id is int when live", not live.get("is_live") or isinstance(live.get("id"), int)
    )
    check(
        "livestream.is_live/categories",
        "is_live" in live and isinstance(live.get("categories"), list),
    )
    if not live.get("is_live"):
        return
    # Display fields: a missing one only hides text or the picture in the dashboard, so the check never fails the run.
    for name, value in (
        ("user.username", ((body or {}).get("user") or {}).get("username")),
        ("livestream.session_title", live.get("session_title")),
        ("livestream.viewer_count", live.get("viewer_count")),
    ):
        print(f"{'PASS' if value else 'WARN'} channel {name}")
    # The hero picture comes from here (parse_stream_thumbnail); a miss only shows the placeholder.
    _, body = get(f"{CHANNELS}/{slug}/livestream")
    src = (((body or {}).get("data") or {}).get("thumbnail") or {}).get("src")
    print(f"{'PASS' if src else 'WARN'} livestream route data.thumbnail.src")


def main():
    with ThreadPoolExecutor(max_workers=4) as pool:
        campaigns, progress, streams, followed = pool.map(
            get,
            (
                f"{WEB}/drops/campaigns",
                f"{WEB}/drops/progress",
                f"{WEB}/livestreams?limit=1&sort=viewer_count_desc",
                f"{CHANNELS}/followed",
            ),
        )
        check_campaigns(*campaigns)
        check("progress endpoint needs auth", progress[0] in (401, 403), f"HTTP {progress[0]}")
        # Not probed: /api/v1/gamification/challenges (and its /{id}/claim) needs a session, so the
        # probe cannot see it. Its routes and fields come from Kick's web JS (also `window`,
        # `active_period.starts_at`, `featured` and `description`), unverified live.
        slug = check_livestreams(*streams)
        channel, points = pool.map(get, (f"{CHANNELS}/{slug}", f"{CHANNELS}/{slug}/points"))
    check_channel(slug, *channel)
    # The per-entry live flag (parse_followed) needs a session to read.
    check("followed endpoint needs auth", followed[0] == 401, f"HTTP {followed[0]}")
    # The balance (parse_points) needs a session too; a 401 without one means the route exists (a
    # missing route would answer 404). The reply shape is logged once as "Points reply fields:".
    check("points endpoint needs auth", points[0] == 401, f"HTTP {points[0]} ({slug})")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
