# Changelog

## 2.8.2

### Dashboard
- The footer sits at the bottom of the window on pages shorter than the window, and links to the public source on GitHub.

## 2.8.1

### Dashboard
- The sponsor line on Inventory cards is read only and shows what the miner learned from Kick's claim answers: linked (a claim worked), not linked (Kick refused a claim) or not tested yet. The "Linked", "Not linked" and "Unknown" buttons are gone. After linking an account, claim one of its rewards by hand on kick.com and the miner picks it up. A card whose claim Kick holds for a link also says "Kick asks you to link this account".

### Log
- The case progress line names the case, for example "Daily Reward: 20/60 min", instead of always saying "Daily reward".

## 2.8.0

### Mining
- A campaign that would run out of time behind a higher one is now mined first, but only when that costs the higher campaign nothing it needs. The priority order still wins when campaigns are admitted: a higher campaign keeps its place even when that pushes a lower one past its end date. The lower one is marked "At risk" in the queue, and Discord can send a "Campaign at risk" message.
- Sponsor campaigns whose account is not linked are no longer mined. The link state of each sponsor is worked out from claim answers. A sponsor you have not tested is mined until its first reward, and the claim of that reward settles it. A bare HTTP 400 on a claim marks the sponsor as not linked, unless you pressed "Linked" for it or the sponsor already has a claimed reward. A campaign Kick refuses a claim for with another client error is also left alone until a claim of it works. "Also mine sponsors marked not linked" in Settings turns the check off.
- The new What to mine card in Settings holds the games choice, the order (your priority list, or ending soonest first) and the not-linked switch.
- With nothing to mine, the idle watch takes the ranked followed channels first, then the other follows. A follow that earns channel points is tried before one that has not been read, and a flat one comes last. Each refresh looks up at most 10 channels.
- The miner reads the channel points balance of the channel it watches, once per refresh. Whether a viewer connection earns points is not confirmed yet.
- The miner watches for every open reward case, not only the daily one. A daily case counts every day. Any other case counts only after its progress has risen during a watch. A case that stays flat for 45 minutes on the fallback channel moves the miner to another channel, and a one-off case that stays flat twice is left until it moves again.
- A refused channel search no longer ends a working watch five minutes later: the campaign being watched keeps its channel while the search cools down.
- One empty campaign list from Kick no longer stops the watch. The miner keeps the last list for up to two such answers in a row.
- A session renewal that fails for a passing reason (Chromium did not start, a timeout) keeps the session. Three failures in a row still sign out.
- Channel names are encoded in Kick API paths, and a channel without a channel id is not watched.

### Dashboard
- Settings has a What to mine card, a Followed channels card (rank, move, remove and a points badge per channel) and a mention field for Discord.
- The queue marks "Ends soon" and "At risk" campaigns. Inventory cards show the sponsor link state with "Linked", "Not linked" and "Unknown" buttons.
- The Main health line names the case that needs minutes ("<case>: N min left") instead of always saying "Daily reward".
- With `PUBLIC_BASE_URL` set, the dashboard opened by IP address or `localhost` can log in and use its buttons again. Before, only page loads worked there.

### Discord
- New "Campaign at risk" event, on by default, once per campaign, cause and best reward that still fits, so a campaign on a reward boundary does not ping again and again. It names the cause, such as a higher campaign taking the time or a channel that is live in another category, and gives Discord timestamps. "Campaign complete" appears on the claim of a campaign's last reward.
- New "Kick trouble" event, on by default, after 30 minutes without a good refresh while mining is on. A Kick 403 notice now goes out under this event too, once per outage and without the mention.
- An optional mention (a user id, or `&` and a role id, also as copied from Discord) pings you for sign-in, account link and at risk messages only.
- Claims are never dropped when messages pile up. Up to 10 embeds go in one message, so a burst of claims, for example the first refresh after an upgrade, can arrive as several batched messages. A batch that fails on a network error, a Discord server error, a second 429 or an unexpected error is sent again after a minute, in order: claims until they get through, other messages once, after which they count as dropped.
- "Will not finish" messages skip campaigns the miner will not mine anyway: games your priority list excludes, sponsors not linked, refused claims and campaigns whose rewards are all ignored.
- Embed images with an upper-case `HTTPS://` link are accepted, as in the dashboard.

### Sign-in
- A hung window command on Finish now gives the usual browser close error instead of a bare HTTP 500.

### Build
- The image installs the versions from `uv.lock` that the tests ran on, instead of the newest allowed ones. The build backend is still not locked.
- Only the noVNC files the sign-in view loads are copied into the image; noVNC's own pages are no longer served.

### Internal
- One `ranked` function in `src/selection.py` gives the order, the urgent and at-risk sets and the skip reasons for the pick, the queue, the dashboard and Discord.
- New `kick.com/api/v2/channels/<channel>/points` read, in `scripts/check_kick_api.py` as a route that needs a session. Optional reads for points, the followed list and case fields log key names only.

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
