# Changelog

## 2.7.1

### Dashboard
- The Main stream thumbnail shows again when the watched channel is not among the category's most watched (a followed channel, your pick or a channel from another campaign's list) or belongs to a campaign with its own channel list. Those Channels rows used the channel API's stream.kick.com picture, which Kick blocks, ahead of the working one. That picture is no longer used anywhere: without the working one the hero shows its placeholder and the Discord "Now watching" message has no image.

## 2.7.0

### Mining
- A channel that is also on the channel list of other campaigns of the same game is tried first, so one stream can fill several campaigns. Kick's drops FAQ says watch time counts for every campaign running on the watched channel and that only one stream counts, so the miner still watches one channel. A campaign without a list also checks up to 3 such channels outside the 24 most watched. Your pick, followed channels and the running watch keep their place.
- Finished rewards of a campaign Kick lists as expired are claimed during Kick's grace period, unless the campaign is disabled (Kick's description; not yet seen in a live run). For an expired campaign a bare HTTP 400 no longer asks you to link an account, a claim refused with a client error is not sent again while the miner runs unless it was already waiting for an account link, and other failures are retried at most once an hour.

### Log
- The Watching line names the other campaigns the channel may also count for: "Watching <channel> for <campaign>, may also count for <campaigns>". The Discord "Now watching" message gets the same field.
- "Daily reward" is logged at the first reading of the day and then once per 30 minutes, instead of every 6 minutes. The Main health line still shows every reading.

## 2.6.2

- When the progress poll leaves a channel, the log says why: "<channel> went offline, picking the next channel" (also for a restarted stream), "<channel> changed category, picking the next channel" or "<channel>: <reward> is done or no longer available, picking again" (a finished tier, a reward claimed on Kick, or a campaign that ended). Before, the poll switched channels without a line.
- The "Channel check failed" and "Liveness check failed" lines say what Kick answered ("HTTP 404", "HTTP 503", "network error", or "HTTP 200, not JSON") instead of only "KickError".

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
