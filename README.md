# KickDropFarmer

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

A campaign that is passed over says why on its card: no live channel, its channels are on cooldown, a channel lookup failed, all its live channels are blocked, all its rewards are ignored, or a channel you follow (or your pick) is live in another campaign.

### Which channel it watches

Within a campaign the miner tries your own pick first, then channels you follow on Kick, then all other live channels. A campaign with its own channel list only uses channels on that list. A campaign without one uses the 24 most watched live channels in its category, plus up to 10 of your followed channels that are not among them. The channel being watched stays first within its group at every refresh while it is still live, so a change in viewer counts does not move the watch.

Within each group, a channel that is also on the channel list of other campaigns of the same game comes first (the more campaigns, the earlier), so one stream can fill several campaigns. Only campaigns that can finish equally well count. A campaign without a list also checks up to 3 such channels that are not among the 24. The log line then reads `Watching <channel> for <campaign>, may also count for <other campaigns>`. That the other campaigns gain minutes this way is Kick's description, not yet seen in a live run.

### Session renewal

The Kick cookies are stored in `data/session.json`. The miner renews them when Kick answers 401 and checks once a day whether the expiry moved. Before a renewal it copies the stored cookies into the container's Chromium profile, so a pasted token or a helper sign-in renews too. When the cookies carry an expiry date, the dashboard shows it and Discord warns you 3 days before it runs out.

The design, with every state and decision, is in [docs/architecture.md](docs/architecture.md).

## Requirements

A Linux host that stays on (a server or a PC) with Docker and the compose plugin. The image is based on Alpine and installs Chromium, Xvfb, x11vnc and noVNC itself.

## Install

The ready-made image is `ghcr.io/rotograph/kickdropfarmer` (linux/amd64). In an empty folder:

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

The dashboard checks the Host header of every request, which protects against DNS rebinding. Without `PUBLIC_BASE_URL` it accepts only an IP address or `localhost`, and any other Host gets HTTP 400. To open it by hostname or behind a reverse proxy, set `PUBLIC_BASE_URL` in `docker-compose.yml` (for example `http://your-server:8080`; the file has a commented example). A reverse proxy must pass the original Host header on.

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

The dashboard has five pages. A link such as `#inventory` opens a page directly. The header shows one status pill (for example `Watching <channel>`), "Campaigns checked X ago", Start or Stop mining, and Pause.

### Main

The hero card shows the next reward, its progress and the clock time it should be done, with the stream title and viewers. When the rewards cannot be earned before the campaign ends, it says so. Below it:

- A health line with the last claim and the number of warnings and errors in the log.
- A Channels panel with the live channels of the current campaign and the marks Watching, Live, Offline, Not checked, Followed, Blocked and On cooldown. Watch on a row makes that channel your pick for the campaign, and Back to auto clears it.
- The Mining queue, which lists the campaigns in the order the miner works through them.
- Starting soon, with campaigns that start within 7 days.
- The log, with level filters. Download log saves it as a text file. Long runs of characters that contain a digit are masked.

Block channel blocks the channel being watched, and Hide thumbnail hides the picture in this browser.

### Inventory

All campaigns as compact cards, with search, status filters (Active, Upcoming, Expired, Finished, Starred, Needs link, Can finish), a star per campaign and an Ignore button per reward. A Channel field on each card takes a channel name or kick.com link that the miner tries first for that campaign. Reload campaigns refreshes the list now. The Sponsor accounts panel links to each sponsor's account page.

![Inventory page with campaign cards, status filters and Ignore buttons per reward](docs/screenshots/inventory.png)

### History

Every claimed drop, newest first, with game and date filters, totals per game and a CSV export. Drops claimed outside the miner appear once as "Claimed on Kick", dated with the day the miner first saw them.

![History page with claimed drops, filters and totals per game](docs/screenshots/history.png)

### Settings

| Setting | What it does |
|---------|--------------|
| Mining priority | A list of games, worked through from the top. Under Games not on the list: Mine them after the list, or Do not mine them. |
| Blocked channels | Channels the miner never watches. |
| Ignored rewards | Rewards the miner neither watches for nor claims, matched by name. |
| Discord notifications | Messages to a Discord channel. |
| Reward cases | Open Kick's daily reward and other reward cases (on by default). |
| Idle watch | Keep watching a channel when there is nothing to mine (on by default). |
| Kick account | Sign-in, the session expiry date and the daily session check switch. |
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

Many campaigns pay out only once your Kick account is linked to the sponsor. When a claim fails for that reason, the campaign shows a "Link your account" button with the sponsor's page, and the miner retries the claim after each refresh.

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
| New campaign | off |
| Now watching | off |

Messages are Discord embeds with mentions disabled. If Discord rejects an embed (HTTP 400), the miner sends the message once as plain text. The webhook URL is a secret: it is stored in `data/settings.json`, never shown again (only its last 4 characters) and kept out of logs, the dashboard state and diagnostics.

### Reward cases and the daily reward

With Reward cases on, the miner opens every case Kick marks as claimable after each campaign refresh, such as the daily reward. It logs `Opened case: ...`, adds the case to History and sends the reward-claimed Discord event. Opening a case cannot be undone, so each case is sent to Kick once, and a case Kick refuses with a client error is not sent again while the miner runs. Kick's reply gives a rarity and a card picture but no reward name, so the reward line reads like "Rare reward".

### Idle watch

When there is nothing to mine, the miner keeps a viewer connection open on the first live channel of the Idle watch list in Settings. With an empty list it uses your followed channels. If the daily reward still needs watch time and nothing on the list or among your follows is live, the miner watches a live channel from a campaign's category until the daily minutes are met. A campaign that becomes watchable takes over at the next refresh.

## Files and folders

| Folder | Contents |
|--------|----------|
| `data/` | `settings.json` (all settings), `claims.json` (the last 1000 claims), `session.json` (Kick cookies), `web_auth.json` (dashboard password hash). |
| `browser/` | The Chromium profile for the sign-in window, owned by uid 10001. |
| `logs/` | `miner.log`, rotated daily, five old files kept. |

Keep all three folders private: `data/session.json` is as good as your Kick login. Never commit them or post their contents. The container runs as root on purpose, because the sign-in code starts Chromium as the `kdm-browser` user (uid 10001) and refuses to start it any other way.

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
| Dashboard returns HTTP 400 | The Host header is a hostname and `PUBLIC_BASE_URL` is not set, or it differs from it. Use the IP address, set `PUBLIC_BASE_URL`, or make the proxy pass the Host on. |
| The sign-in window stays black | Paste the `session_token` value into the dashboard (Option 2). |
| Sign-in says "Set a dashboard password first." | Set the dashboard password in Settings first. |
| `BROWSER_ISOLATION` | The host file system ignores chmod or chown (for example a CIFS or NTFS mount), or `data/` or `logs/` belong to uid 10001. Put the three folders on a local Linux file system owned by your user and restart. |
| `BROWSER_START` | Chromium or the virtual screen did not start. Check `logs/miner.log`. |
| `BROWSER_UNAVAILABLE` | A program or the `kdm-browser` account is missing from the image, or the container does not run as root (remove any `user:` line from the compose file). Rebuild it. |
| State `needs_login` after it worked | Kick ended the session. Sign in again. |
| Kick returns 429 | Kick is rate limiting. The miner retries twice within a few seconds, then waits 5 minutes. |
| Kick returns 403 | A Cloudflare block, a changed client token or a revoked session. The miner keeps the session and retries. If it lasts, paste a fresh session token. |
| Watching but no progress | After 10 minutes the miner switches to the browser fallback, and after another 10 it skips the channel. |

## Limits

- Websocket watch time counts toward the daily reward; the idle watch itself has had little real use.
- The case reply fields for a watch-time bonus and a duplicate come from Kick's web JavaScript and have not been seen in a real reply.
- Only the first page of your followed channels is read.
- It supports one Kick account, and the dashboard is English only.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md). The test suite needs a POSIX system (tested on Linux). `uv run python scripts/dev_server.py` serves the dashboard with fake data.

## Credits

- Inspired by HyperBeats/KickDropsMiner.
- The ported web and sign-in code comes from [rangermix/TwitchDropsMiner](https://github.com/rangermix/TwitchDropsMiner) (MIT).
- GrubDrops and kickautodrops served as references for Kick's viewer protocol.
- The dashboard bundles Socket.IO, and the image serves noVNC (MPL-2.0, from Alpine's package) for the sign-in window.

The licenses of the ported and bundled code are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## License

MIT, see [LICENSE](LICENSE).
