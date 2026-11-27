# KickDropFarmer

[![CI](https://github.com/Rotograph/kickdropfarmer/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Rotograph/kickdropfarmer/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/Rotograph/kickdropfarmer)](https://github.com/Rotograph/kickdropfarmer/releases/latest)
[![License: MIT](https://img.shields.io/github/license/Rotograph/kickdropfarmer)](LICENSE)

KickDropFarmer is a self-hosted Docker service that earns Kick.com drops. It signs in to your Kick account, finds a drop campaign with a live channel, watches that channel in the background and claims each reward when it unlocks. You control it from a web dashboard.

It uses Kick's unofficial web endpoints and viewer protocol, which can change without notice. Automated watching may break Kick's Terms of Service and could lead to action against your account. Use it at your own risk.

![Main page of the dashboard in the dark theme: the next reward, finish times, the channel list and the mining queue](docs/screenshots/main.png)

## Contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Install](#install)
- [First run and sign-in](#first-run-and-sign-in)
- [The dashboard](#the-dashboard)
- [Features](#features)
- [Files and folders](#files-and-folders)
- [Updating and monitoring](#updating-and-monitoring)
- [Troubleshooting](#troubleshooting)
- [Limits](#limits)
- [Development](#development)
- [Credits](#credits)
- [License](#license)

## How it works

Every 5 minutes the miner reloads the list of campaigns and picks what to watch. Every 2 minutes it reads your drop progress and claims every reward that has unlocked. A reward that finished just before its campaign ended is still claimed while Kick lists the campaign as expired (Kick's grace period), unless you disabled that campaign. This follows Kick's description and has not been seen in a live run yet. A claim refused for an expired campaign with a client error is not sent again while the miner runs, unless the miner already asked you to link your account for it; other failures are retried at most once an hour.

It watches one channel at a time. Kick's drops FAQ says only one stream counts toward your progress, so a second channel would earn nothing. The same FAQ says a channel that runs several campaigns adds watch time to all of them at once; the miner uses that when it picks a channel (see below). It watches in one of two ways:

1. Viewer websocket (the default). The miner opens the same connection Kick's video player uses, without loading any video, so it uses almost no CPU.
2. Browser fallback. If progress has not moved for 10 minutes, the miner opens the channel in Chromium on a virtual screen. If that also earns nothing for 10 minutes, it skips the channel for 10 minutes and picks another one.

When Kick closes the viewer connection, the miner checks whether the stream is still live. If it ended, the miner moves on. Otherwise it reconnects after 5 seconds and waits longer after each failed attempt, up to 5 minutes. A connection that was working and then goes 60 seconds without a frame is reconnected too.

### Which campaign comes first

The miner sorts campaigns in this order:

1. Campaigns whose next reward can still finish before the campaign ends (with 5 minutes of slack).
2. Your game order from Settings, Mining priority.
3. Starred campaigns.
4. The earliest end date.

A starred campaign that cannot finish waits behind one that can. The Mining queue on the Main page shows the order.

What to mine (Settings) changes this order. Games is "All games" or "Only the games on my list". Order is "My priority order" (the list above) or "Ending soonest first", which puts the end date before the game order and stars. The not-linked switch is described under [Accounts linked to a sponsor](#accounts-linked-to-a-sponsor).

#### Deadline order

Both orders move a campaign ahead of a higher one only when waiting would make it miss its end date, and only when that costs the higher campaign nothing it needs. The miner plans the watch time of the campaigns that can finish from now, with 30 minutes of margin before each end (our choice). Rules:

- The priority order wins at admission. A higher campaign gets the largest reward tier that fits, even when that pushes a lower campaign out. The lower one is then "At risk": it keeps its place in the queue and the miner mines it only when the higher campaign has no live channel.
- A campaign that is mined first because of its end date is marked "Ends soon". A campaign that cannot reach all its wanted rewards in time is marked "At risk", with the last reward it can still reach.
- A pushed-out campaign only gets its warning once the higher campaign can finish. While the higher one is still blocked by something else, the lower one is not yet shown as pushed out. When the higher campaign finishes and a campaign it blocked takes its time, the campaign that is pushed out then gets the Discord warning at once.
- A stream that counts for several campaigns at once (see below) is not modelled in the plan, so the plan is stricter than Kick may be.

When a campaign is passed over, its card says "Not mining: ..." with the reason:

- no live channel
- its channels are live, but not in the campaign's category (for example a channel of its own list that streams another game)
- needs an account link, or link your sponsor account first
- Kick refused its claim
- its live channels are on cooldown
- a channel lookup failed
- all its live channels are blocked, or every channel on its own list is
- all its rewards are ignored
- a channel you follow, or your pick, is live in another campaign

A campaign "needs you" when something only you can fix holds it back: a finished reward waits for an account link (an ended campaign counts for 7 days after its end, our choice because Kick's grace period is not known), a missing link is the only thing keeping an open campaign from being mined (not when only ignored rewards are left), or Kick refused a claim on an open campaign. Switched-off campaigns and campaigns that have not started never count.

### Which channel it watches

Within a campaign the miner tries your own pick first, then channels you follow on Kick, then all other live channels. A campaign with its own channel list only uses channels on that list. A campaign without one uses the 24 most watched live channels in its category, plus up to 10 of your followed channels that are not among them. The channel being watched stays first within its group at every refresh while it is still live, so a change in viewer counts does not move the watch.

Within each group, a channel that is also on the channel list of other campaigns of the same game comes first (the more campaigns, the earlier), so one stream can fill several campaigns. Only campaigns that can finish equally well count. A campaign without a list also checks up to 3 such channels that are not among the 24. The log line then reads `Watching <channel> for <campaign>, may also count for <other campaigns>`. That the other campaigns gain minutes this way is Kick's description, not yet seen in a live run.

### Session renewal

The Kick cookies are stored in `data/session.json`. The miner renews them when Kick answers 401 and checks once a day whether the expiry moved. Before a renewal it copies the stored cookies into the container's Chromium profile, so a pasted token or a helper sign-in renews too. When the cookies carry an expiry date, the dashboard shows it and Discord warns you 3 days before it runs out.

The design, with every state and decision, is in [docs/architecture.md](docs/architecture.md).

## Requirements

A Linux host that stays on (a server or a PC) with Docker and the compose plugin. The image is based on Alpine and installs Chromium, Xvfb, x11vnc and noVNC itself.

## Install

The ready-made image is `ghcr.io/rotograph/kickdropfarmer` (linux/amd64; releases after 2.9.0 also carry linux/arm64, for example for a Raspberry Pi with a 64-bit system). In an empty folder:

```sh
curl -fsSLO https://raw.githubusercontent.com/Rotograph/kickdropfarmer/main/docker-compose.yml
mkdir -p data logs browser && chmod 700 data logs
docker compose up -d
```

To build the image yourself instead, clone the repository, replace the `image:` line in `docker-compose.yml` with `build: .` and run `docker compose up -d --build`:

```sh
git clone https://github.com/Rotograph/kickdropfarmer.git
cd kickdropfarmer
```

Create the three folders yourself, as above, so they stay owned by your user. The miner sets `data/` and `logs/` to mode 0700 itself and refuses to start a sign-in if the host file system ignores that.

### Keep the dashboard private

`docker-compose.yml` publishes port 8080 on every network interface so you can reach it on your LAN. Ports that Docker publishes bypass the host firewall. On a server with a public IP address, bind the port to the LAN address instead (for example `"<lan-ip>:8080:8080"`) or reach it only over a VPN.

Set the dashboard password before anyone else can reach the port. Without one, anyone who can open the dashboard can start or stop mining, change campaigns and sign the miner out of Kick.

### Time zone and hostname

Set `TZ` in `docker-compose.yml` to the time zone of the internet connection you sign in from (the default is `UTC`).

The dashboard checks the Host header of every request, which protects against DNS rebinding. Without `PUBLIC_BASE_URL` it accepts IP addresses, `localhost`, single-label LAN hostnames and `.local`, `.internal`, `.home.arpa` or `.localhost` names over plain HTTP; any other Host gets HTTP 400. To open it by another plain-HTTP hostname, add it to `ALLOWED_HOSTS` (comma-separated). To open it behind an HTTPS reverse proxy, set `PUBLIC_BASE_URL` in `docker-compose.yml` (for example `https://kdm.example.com`; the file has a commented example). The dashboard then accepts that origin, IP addresses and LAN names. A reverse proxy must pass the original Host header on.

## First run and sign-in

1. Open `http://<server-ip>:8080`.
2. Set a dashboard password in Settings. Kick sign-in stays locked until a password exists.
3. Sign in to Kick in one of the three ways below.
4. The state changes from `needs_login` to `refreshing`, and then to `watching` once a campaign has a live channel.

### Option 1: sign in inside the dashboard

When the miner needs a login, it starts a sign-in desktop: a Chromium window inside the container, shown in the dashboard through noVNC. Log in to Kick in that window, then press Finish sign in.

### Option 2: paste a session token

Use this when the sign-in window stays black.

1. In a browser that is signed in to kick.com, open the developer tools.
2. Go to Application (Storage in Firefox), Cookies, `https://kick.com`.
3. Copy the value of `session_token`.
4. Paste it under "Or paste your Kick session token" in the dashboard.

The token travels to the dashboard the same way the dashboard password does, so only do this on a trusted LAN or behind HTTPS.

### Option 3: the desktop helper

The helper signs in to Kick with Chrome, Chromium or Edge on your own PC and sends the session to the dashboard, including its expiry date. It needs this repository and `uv` on that PC, and the PC must be able to reach the dashboard.

1. In the dashboard, press "Sign in with the desktop helper" (a dashboard password must be set). It shows a one-time code that is valid for 20 minutes.
2. On your PC, run the command the dashboard shows:

   ```sh
   uv run python scripts/login_helper.py http://<server-ip>:8080
   ```

   Enter the code when asked, or pass it with `--code`.
3. Sign in to Kick in the browser window that opens. The helper sends the kick.com cookies, closes the window and deletes its temporary profile. It never prints cookie values.

If the code was wrong, used or expired, press the dashboard button again and enter the new code; the helper sends the same sign-in again (three tries in all, cookies kept in memory only). If the dashboard answers 503, press Enter and the helper retries with the same code. If the helper prints a folder name, it could not delete its temporary profile: delete that folder by hand, because it holds a Kick session. Options: `--browser <path>` for a browser the helper does not find, and `--timeout <minutes>` (default 15).

## The dashboard

The dashboard has five pages. A link such as `#inventory` opens a page directly. The header shows one status pill (Checking campaigns, Earning, Will not finish in time, No progress, Claim pending, Campaign ended, Nothing to mine right now, Kick error, retrying, Paused until <time>, Stopped, Signed out, Reconnecting or Connection lost; it always matches the first sentence of the Main card), "Campaigns checked X ago" (in the warning colour "Campaigns not checked for X" after 15 minutes while mining), Start or Stop mining, and Pause. On phones it folds into two rows.

When the page loses its connection to the miner, the card says Reconnecting, and after 5 seconds "Connection to the miner lost" with the time of the last message. Until new data arrives, Main and Inventory are grey, because what they show is old. The miner may still be running. A connection that dies without a signal, for example when the server loses its network, is noticed after up to 45 seconds. When you come back to the page, it asks the miner at once.

A failed action shows in a bar at the bottom of the window until you close it or the same action succeeds. Confirmations such as "Blocked <channel>" show there for 5 seconds. "Switching to <channel>" stays until the miner has tried your pick.

### Main

The Main page shows what the miner is doing now.

| Part | What it shows |
|------|---------------|
| Main card | A first sentence that says whether the miner is earning and, if not, why (the card border has the same colour as the header pill). Then the reward, its progress, the clock time it should be done, and facts: the channel watched, the daily case with the other open cases under it, the last claim with the number of warnings and errors in the last hour of the log, and a rejected Discord webhook. While nothing is mined it also names the next campaign that starts. Show preview plays the watched channel, muted, in your browser with Kick's player. The miner does not use it. Nothing is loaded from player.kick.com before you press the button. The preview closes when you leave Main, hide the tab, or stop or pause mining; between two channels it waits and then shows the next one. |
| "2 campaigns need you" | Only when a campaign waits for something you have to do (see [Which campaign comes first](#which-campaign-comes-first)). The link opens Inventory with those campaigns. |
| Channels panel | The live channels of the current campaign. |
| Mining queue | The campaigns in the order the miner works through them. Watching marks the one being mined, Will not finish marks one whose next reward cannot finish, Ends soon one that is mined ahead of a higher campaign because of its end date, and At risk one that will not reach all its wanted rewards in time. |
| Starting soon | Campaigns that start within 7 days. |
| No-progress headline | After 3 minutes without progress, the card says No progress for N min and that the miner switches to the browser fallback or gives up on the channel after the stall window. |
| Log | Recent log lines. |

Channel details and actions on the card holds the stream title, channel points, watch path and thumbnail. Block channel blocks the channel being watched, and Hide thumbnail hides the picture in this browser. Why N campaigns are skipped lists the campaigns the miner passed over. When the reward cannot be earned before the campaign ends, the card says "This drop will not finish in time", shows how many minutes are still reachable (hatched in the bar) and names another campaign that can still finish. When the miner is stuck, it says "No progress for N min" and, if it applies, "Will not finish: needs 6 h". The longest remaining reward decides, because Kick counts one watch time per campaign.

In the Channels panel each channel has its viewers, title and marks (Watching, Live, Offline, Not checked, Followed, Blocked, On cooldown). Watch on a row makes that channel your pick for the campaign, and Back to auto clears your pick. A chip shows who chose: Auto, Your pick, Switching (your new pick is saved and the miner has not moved yet), or Pick not used, with the reason: blocked, not on the campaign's channel list, on cooldown, offline, or not usable at the last check. Offline channels have no Watch button, and a channel the miner has not looked up yet shows Try. The panel is updated at every pick (about every 5 minutes) and shows its "as of" time.

The log has level filters (All, Info, Warnings, Errors; remembered per browser). Download log saves the lines the dashboard holds as a text file, and Clear log empties the log for every viewer. Every run of 24 or more characters that contains a digit is masked; only an exact 26-character Kick id stays readable, and only in the dashboard log. Each new watch logs `Watching <channel> for <campaign>`, with "(followed)" or "(your pick)" when that is the reason.

### Inventory

All campaigns as compact cards, with search, status filters (Active, Upcoming, Expired, Finished, Starred, Needs you, Can finish), a star per campaign and an Ignore button per reward. A Channel field on each card takes a channel name or kick.com link that the miner tries first for that campaign. Reload campaigns refreshes the list now. The Sponsor accounts panel links to each sponsor's account page.

![Inventory page with campaign cards, status filters and Ignore buttons per reward](docs/screenshots/inventory.png)

### History

Every claimed drop, newest first, with game and date filters (and a Clear filters button), totals per game and a CSV export. Drops claimed outside the miner appear once, marked "First seen" in front of the date, which is the day the miner first saw them, not the day of the claim. An opened case shows as game "Case". Up to 600 px wide each drop takes two lines.

![History page with claimed drops, filters and totals per game](docs/screenshots/history.png)

### Settings

| Setting | What it does |
|---------|--------------|
| Mining priority | A list of games. The miner works through it from the top: among campaigns that can finish, the first listed game with a live channel wins. Stars and end dates only order campaigns within one game. |
| What to mine | Games (all, or only the games on the list; an empty list never blocks anything), the order (priority list or ending soonest first) and whether to also mine sponsors marked not linked. One save, one rollback. |
| Followed channels | The ranked list the idle watch uses first (move up or down, remove, and a channel points badge per channel) and your other follows with a Rank button, see [Idle watch](#idle-watch). |
| Blocked channels | Kick channels the miner never watches. Block channel on the Main card adds the channel being watched. This card also shows how many of your followed channels were read. |
| Ignored rewards | Rewards the miner neither watches for nor claims, matched by name (case does not matter). Set them with the Ignore button on Inventory. |
| Discord notifications | Messages to a Discord channel, see [Discord notifications](#discord-notifications). |
| Reward cases | Open Kick's daily reward and other reward cases (on by default), see [Reward cases](#reward-cases-and-the-daily-reward). |
| Idle watch | Keep watching a channel when there is nothing to mine (on by default), see [Idle watch](#idle-watch). |
| Kick account | Sign-in, the session expiry date and the daily session check switch (a 401 from Kick still triggers a renewal when it is off). |
| Dashboard password | The password for the dashboard. |
| Download diagnostics | A JSON file for bug reports, with secrets removed. |

![Settings page with the mining priority and reward cases cards](docs/screenshots/settings.png)

### Help

The Help page explains the states, pause, the priority list, blocking and ignoring, the Discord events and how to update.

![Main page in the light theme](docs/screenshots/main-light.png) ![Main page on a phone](docs/screenshots/main-phone.png)

## Features

### Pause

Pause in the header stops mining for 10 minutes, 1 hour, 4 hours or until midnight. Mining resumes by itself and the pause survives a restart. Start, Resume now and Stop cancel it.

### Accounts linked to a sponsor

Many campaigns pay out only once your Kick account is linked to the sponsor. When a claim fails for that reason, the campaign shows a "Link your account" button with the sponsor's page, and the miner retries the claim with backoff from 5 minutes up to 1 hour (pressing Reload retries at once).

Kick does not say whether an account is linked, so the miner infers a link state per sponsor from claim answers and shows it, read only, on the campaign cards on Inventory:

| State | Meaning | Mined |
|-------|---------|-------|
| Not tested yet ("the first reward tests it") | No claim answer yet. | Yes, until its first reward is done. The claim of that reward settles the state. |
| Linked | A claim succeeded, or a reward of that sponsor is claimed on Kick. | Yes. |
| Not linked | Kick answered a claim with a link request or a bare HTTP 400. | No. The log says `Not mining <campaign>: link your <sponsor> account first` once per campaign and start. |

- The card has no buttons to change the state. After you link the account, claim a reward of that sponsor by hand on kick.com (or turn on "Also mine sponsors marked not linked"): the miner sees the claimed reward and clears the not-linked state. A card whose claim Kick holds for a link also says "Kick asks you to link this account".
- A bare HTTP 400 is ambiguous. When a claim of that sponsor already worked, or Kick shows a claimed reward of it, the 400 does not change the state to not linked; the refused campaign itself still waits. A not linked state set by a claim falls back to unknown at the next refresh when nothing of that sponsor is waiting for a claim, so the next campaign is tested with its first reward again. That a bare 400 means "not linked" is an assumption, not confirmed.
- A campaign Kick refuses a claim for with another client error is not mined until a claim of it succeeds or its refused reward is claimed or ignored. A 5xx, a network error, 401, 403 or 429 changes nothing.
- "Also mine sponsors marked not linked" in What to mine (`mine_unlinked`, off by default) mines them anyway.
- Done rewards are still claimed in every state. The daily reward fallback may still watch the categories of campaigns that are not mined because of a missing link, so the daily case can fill while every sponsor is unlinked (with Idle watch on).

### Discord notifications

1. In Discord, open the channel settings, then Integrations, Webhooks, New Webhook, Copy Webhook URL.
2. In Settings, paste the URL (only a Discord webhook URL is accepted: `https://discord.com/api/webhooks/<id>/<token>` or its ptb, canary or discordapp.com form) and press Save webhook.
3. Switch on the events you want.

| Event | Default |
|-------|---------|
| Reward claimed | on |
| Claim waiting for an account link | on |
| Kick sign-in needed (also 3 days before the session expires) | on |
| Campaign will not finish | off |
| Campaign at risk (it may miss its end date, with the cause) | on |
| Kick trouble (no good refresh for 30 minutes while mining is on) | on |
| New campaign | off |
| Now watching | off |

At risk is sent once per campaign, cause and best reward that still fits: a cause sends again only for a reach it has not sent before, so a campaign that hovers on a reward boundary pings at most once per reward. A new blocker, or a change from "fine while" to blocked, counts as a new cause; "fine while" itself is sent once per blocker. This is kept in memory while the miner runs, so a restart can send each warning once more. It comes from the deadline plan, from a refused claim, from the pick (a campaign with under 2 hours of slack, our choice, and no usable channel) and, when Will not finish is off, from a campaign that could finish at the last refresh and no longer can ("it can no longer finish in time."). That last warning skips campaigns the miner does not mine anyway: disabled, not on your list, sponsor not linked, refused, all rewards ignored, or every listed channel blocked. The cause names what is wrong: "fine while <campaign> has no live channel", "its channels are live, but not in <category>", "no live channel", "channel lookup failed", "live channels on cooldown", "Kick refused the channel search", "Kick refused its claim", "it can no longer finish in time.", "several higher campaigns leave no time for it.", or the higher campaign that takes the time with what you can do (star the campaign, move the game up or disable the other campaign). A campaign that only a higher one with the same stream blocks gets no message, because one stream may count for both. Times in the message are Discord timestamps (your local time, with "in 3 hours"). A pushed-out campaign is warned only once the higher campaign can finish, see [Deadline order](#deadline-order).

Messages are Discord embeds with a title, fields, a link and a picture. Mentions are disabled unless you set a mention in Settings (a Discord user id, or `&` and a role id; the copied forms `<@id>`, `<@!id>` and `<@&id>` work too): then the sign-in, account link and at risk messages ping it, and no other message does. The claim message of a campaign's last reward carries the field "Status: Campaign complete". A Kick 403 notice goes out as Kick trouble, without the mention. Claims are never dropped from the queue; other events are dropped once 100 messages wait. The sender puts up to 10 embeds in one message, so after an upgrade (the first refresh claims every finished reward of expired campaigns) or any burst of claims they can arrive as several batched messages. If Discord rejects a batch with HTTP 400, each message is sent alone. A batch that fails on a network error, a Discord server error (5xx), a second 429 or an unexpected error is sent again after 60 s, in order: claims until they get through, other messages once, after which they count as dropped. A claim looks like TwitchDropsMiner's: "Drop Claimed!" with Campaign, Game, Drop (the reward's tier, such as "2 of 5") and Reward, with the reward picture below. If Discord rejects an embed (HTTP 400), the miner sends the message once as plain text. Each event is sent once, with a 10 s timeout. When Discord answers 401, 403 or 404, sending stops until you save a new URL or a test message succeeds.

The webhook URL is a secret. It is stored in `data/settings.json`, never shown again (the card shows its last 4 characters) and kept out of logs, the dashboard state and diagnostics.

### Reward cases and the daily reward

With Reward cases on, the miner opens every case Kick marks as claimable after each campaign refresh, such as the daily reward. It logs `Opened case: ...`, adds the case to History and sends the reward-claimed Discord event. Opening a case cannot be undone, so each case is sent to Kick once, and a case Kick refuses with a client error is not sent again while the miner runs. Kick's reply gives a rarity and a card picture but no reward name, so the reward line reads like "Rare reward".

#### Watching for cases

Besides opening cases, the miner watches for every open case that counts watch minutes, only for the minutes it still needs, and then goes back to idle watching. The Main card lists them under Daily case (or Cases when no daily case needs time).

- A daily case counts every day, and so does Kick's featured case (a seasonal crate such as the Christmas Reward Case).
- Kick's web code names no condition type, so another case cannot be told from other kinds. It is listed, but counts only after its progress has risen while a viewer was running. Such a case never starts counting while nothing else is watched.
- A seasonal crate opens once per daily window (Kick's `window`), not once per event.
- A case that stays flat for 45 minutes (`CASE_STALL`, 2700 s) while the daily fallback watches puts that channel on a 10-minute cooldown, and the fallback tries another channel. The 45 minutes are our guess: Kick's update steps for case progress are not measured. A plain daily case is never paused; any other case, an event crate included, that is flat for a second period stops counting until it rises again or its next period starts. During mining or a ranked idle watch a flat daily or featured case only logs `<case> has not moved for 45 min on <channel>` once.
- The log shows Kick's update steps: `<case> progress <old> -> <new> after <n> s` (the first two changes each UTC day at info level), plus `Cases: <name> <progress>/<threshold> min (<recurrence>), ...` once per UTC day, and `Case seen: <name> (<status>, <recurrence>[, featured][, event], until <period end>): <description>` for every case Kick lists, once per status and period.
- With Idle watch off the daily fallback does not run, as before.

### Idle watch

When there is nothing to mine, the miner keeps a viewer connection open on the first live channel of the ranked list under Followed channels in Settings (up to 50 channels), then of your other followed channels. Each refresh looks up at most 10 channels, the one being watched included: the top five ranked channels every time, then a window of 3 over the rest of the ranked list and a window of 2 over the unranked follows, each moving on at every refresh. Slots one side cannot fill go to the other, so with no ranked channels each refresh asks 10 new follows. With a running idle watch at rank i, only the channels above it are looked up. When Kick's follow list says a channel is offline, it is skipped without a lookup (only if the reply carries such a flag; not confirmed). This way watch time can still count toward the daily reward and the watch streak.

Unranked follows are ordered by channel points: channels whose balance rose during a watch first (earning), then channels not read yet (unknown), then channels whose balance stayed flat after 15 minutes of watching (flat), each group by name. A flat channel is never excluded, and the badge on the ranked rows lets you re-rank it. The balance is read from `kick.com/api/v2/channels/<channel>/points` once per refresh for the channel being watched, and logged as `Channel points on <channel>: <n> (+<gain> this watch)` at the first reading and then every 30 minutes. After 3 failed reads in a row (or a reply the miner cannot read) the reads stop for an hour. The reply shape of the balance route and whether the viewer connection earns points at all are not confirmed against real Kick; the log line `Points reply fields:` lists the key names of the first reply. The balance shows on Main and on the followed rows only once it has been read.

If a case still needs watch time and nothing on the list or among your follows is live, the miner watches a live channel from a campaign's category until the minutes are met, see [Reward cases](#reward-cases-and-the-daily-reward). Main shows "<case>: N min left" with the name of the case that needs the most minutes. A campaign that becomes watchable takes over at the next refresh, within 5 minutes.

### Diagnostics

Download diagnostics in Settings gives a JSON file (`/api/diagnostics`, needs the dashboard login) with the version, Python and platform, a fixed set of settings, the miner state and the last 200 log lines. Session tokens, `Bearer` values, cookie and `Authorization` headers, Discord webhook URLs, Kick ids and long key-like strings are replaced with `[redacted]`. Settings outside the fixed set are never exported.

## Files and folders

| Folder | Contents |
|--------|----------|
| `data/` | `settings.json` (all settings), `claims.json` (the last 1000 claims), `session.json` (Kick cookies), `web_auth.json` (dashboard password hash). |
| `browser/` | The Chromium profile for the sign-in window, owned by uid 10001. |
| `logs/` | `miner.log`, rotated daily, five old files kept. |

Keep all three folders private: `data/session.json` is as good as your Kick login. Never commit them or post their contents. The container runs as root on purpose, because the sign-in code starts Chromium as the `kdm-browser` user (uid 10001) and refuses to start it any other way.

If `claims.json` holds rows that fail validation, they are dropped and the original file is kept as `claims.json.bad`. A damaged file is ignored.

For hand edits, these are the keys in `settings.json`: `game_order`, `unlisted`, `mining_order` and `mine_unlinked` (what to mine), `link_state` (sponsor link states), `idle_channels` (ranked follows), `discord_mention`, `blocked_channels`, `ignored_rewards`, `channel_overrides` (your channel picks), `paused_until`, `discord_url` and `discord_events`.

## Updating and monitoring

```sh
docker compose pull && docker compose up -d
```

When you build it yourself: `git pull && docker compose up -d --build`.

Settings and the session survive, because they live in the mounted folders.

`GET /status.json` answers without a dashboard login (the Host check still applies). It holds only state flags and times: `state`, `mining_enabled`, `paused`, `signed_in`, `last_refresh`, `last_claim_at`, `version` and `uptime_seconds`, with no campaign, channel, game or reward names. `/healthz` is the plain liveness check that the container healthcheck uses. For an uptime monitor, check that `$.state` is `watching`, or that `$.signed_in` is `true` to be alerted when Kick asks for a new sign-in.

## Troubleshooting

| Symptom | Cause and fix |
|---------|---------------|
| Dashboard returns HTTP 400 | The Host header is a hostname the dashboard does not accept (see [Time zone and hostname](#time-zone-and-hostname)), or a reverse proxy does not pass the Host on. Use the IP address, add the name to `ALLOWED_HOSTS`, set `PUBLIC_BASE_URL`, or make the proxy pass the Host. |
| The sign-in window stays black | Paste the `session_token` cookie value into the dashboard (see [Option 2](#option-2-paste-a-session-token)), or write `data/session.json` by hand with one cookie: `{"name": "session_token", "value": "<id>\|<token>", "domain": ".kick.com"}`. The miner checks a pasted token with one request to Kick: `session_token_rejected` means Kick refused it, `session_token_invalid` means the format is wrong. |
| Sign-in is refused with `password_required` | Set the dashboard password in Settings first. |
| `BROWSER_ISOLATION` (HTTP `session_browser_isolation`) | `data/` or `logs/` can be read by everyone or is owned by the browser user, or `browser/` is not owned by uid 10001. Run `chmod 700 data logs` and `chown 10001:10001 browser` on the host and restart. |
| `BROWSER_START` (`session_browser_start`) | Chromium or the virtual screen did not start. Check `logs/miner.log`. |
| `BROWSER_UNAVAILABLE` (`session_browser_unavailable`) | A program is missing (chromium, Xvfb, x11vnc, openbox, xdotool), the app does not run as root, or the `kdm-browser` user does not exist. Rebuild the image. |
| `BROWSER_OWNER` (`session_browser_owner`) | Chromium's debugging port is not on loopback or does not belong to the miner's Chromium. Try the sign-in again. |
| `LOGIN_MISSING` (`session_login_missing`) | Finish was clicked before Kick finished signing in. Sign in fully, then try again. |
| State `needs_login` after it worked | Kick ended the session, or the renewal failed three times in a row. Sign in again. |
| Idle with "Session renewal failed, retrying at the next refresh" | Kick answered 401 and the in-container Chromium could not renew the cookies (it did not start or timed out). The session is kept; after three failures in a row the miner signs out. Check the log for the error type. |
| Login or buttons answer 403 "Request blocked" behind a reverse proxy | The proxy changes the `Origin` header. It must pass the browser's `Origin` on unchanged, and `PUBLIC_BASE_URL` must be the address the browser shows. |
| Kick returns 429 | Kick is rate limiting. The client retries three times with a growing wait. If it keeps happening, wait: the state shows `Kick unavailable` and the miner tries again later. |
| Kick returns 403 | Kick refused the request: a Cloudflare block, a changed client token or a revoked session. The miner keeps the session and retries, and the state says `Kick refused the request (403)`. A 403 on the channel search puts that channel or category on a 10-minute cooldown. If it lasts, paste a fresh session token in Settings. |
| Watching but no progress | After 10 minutes without progress the miner switches to the browser fallback. If that also stalls, the channel is skipped for 10 minutes and another one is chosen. |

## Limits

- Websocket watch time counts toward the daily reward; the idle watch itself has had little real use.
- The case reply fields for a watch-time bonus and a duplicate come from Kick's web JavaScript and have not been seen in a real reply.
- Only the first page of your followed channels is read.
- It supports one Kick account, and the dashboard is English only.

Not confirmed against real Kick:

- Whether the stream preview counts as watch time, or changes how Kick counts the miner's, when the browser it plays in is signed in to Kick.
- Whether Kick extends a session while it is in use.
- Whether a viewer connection earns channel points, and the shape of the balance reply (`kick.com/api/v2/channels/<channel>/points`).
- Whether Kick's follow list carries a live flag per channel.
- That a bare HTTP 400 on a claim means the sponsor account is not linked. The link state is inferred from claim answers, not read from Kick.
- Whether a case that is not daily counts watch time, and how often Kick updates case progress (`CASE_STALL` of 45 minutes is a guess).
- The deadline plan's 30-minute margin and the 2-hour at-risk slack are our choices, not measured.
- The Discord at risk, Kick trouble and batched messages have only run against test doubles, not a real webhook.

## Development

`uv run python scripts/dev_server.py` serves the dashboard with fake data, so you can work on it without a Kick account. [CONTRIBUTING.md](CONTRIBUTING.md) has the setup, the checks and the code rules; [docs/architecture.md](docs/architecture.md) explains how the parts fit together.

Bug reports and pull requests are welcome. Good places to start are the [open issues](https://github.com/Rotograph/kickdropfarmer/issues) and the unconfirmed points under [Limits](#limits). Report a security problem [privately](SECURITY.md).

## Credits

- Inspired by HyperBeats/KickDropsMiner.
- The ported web and sign-in code comes from [rangermix/TwitchDropsMiner](https://github.com/rangermix/TwitchDropsMiner) (MIT).
- GrubDrops and kickautodrops served as references for Kick's viewer protocol.
- The dashboard bundles Socket.IO, and the image serves noVNC (MPL-2.0, from Alpine's package) for the sign-in window.

The licenses of the ported and bundled code are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## License

MIT, see [LICENSE](LICENSE).
