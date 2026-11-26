# Changelog

## 2.6.1

First public release.

- Watches a live channel of an active drop campaign over Kick's viewer websocket, with a Chromium watch on the channel page as fallback, and claims each reward when it is done.
- Web dashboard with Main, Inventory, History, Settings and Help pages, a light and a dark theme, and password protection.
- Kick sign-in by pasting the `session_token`, by a desktop login helper script, or in a browser inside the container (noVNC). The session renews itself when Kick asks for it.
- Mining order by game priority, starred campaigns, followed channels first, a per-campaign channel pick, a channel blocklist and a reward ignore list.
- Opens Kick's daily reward and other cases, and keeps watch time going for the daily reward when nothing is left to mine.
- Timed pause, campaign reload, log tools and a diagnostics download with secrets removed.
- Optional Discord webhook for claims, cases and miner events.
- `/status.json` for monitoring and a container healthcheck.
- Ready-made image `ghcr.io/rotograph/kickdropfarmer` (linux/amd64), built by a GitHub Actions workflow on each version tag.
