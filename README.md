# KickDropFarmer

[![CI](https://github.com/Rotograph/kickdropfarmer/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Rotograph/kickdropfarmer/actions/workflows/ci.yml)
[![Latest release](https://img.shields.io/github/v/release/Rotograph/kickdropfarmer)](https://github.com/Rotograph/kickdropfarmer/releases/latest)
[![License: MITNC-1.0](https://img.shields.io/badge/license-MITNC--1.0-orange)](LICENSE)

Kick drops are in-game rewards you get for watching streams of a game on [Kick.com](https://kick.com). KickDropFarmer earns them for you. It runs in Docker on a machine that stays on, watches a channel that counts, claims each reward when it unlocks and moves on to the next campaign. You follow and steer it in a web dashboard.

> [!WARNING]
> KickDropFarmer uses Kick's unofficial web endpoints and viewer protocol, which can change without notice. Automated watching may break Kick's Terms of Service and could lead to action against your account. Use it at your own risk.

![The dashboard: the drop being earned, the mining queue, Inventory, History, Settings and the light theme. The data is made up.](docs/screenshots/demo.gif)

## What it does

- Works through campaigns in your order: starred campaigns first, then your list of games. A campaign that would otherwise miss its end date is moved up when that costs the others nothing.
- Watches over the viewer connection Kick's own player uses, without loading video, so it needs almost no CPU. If progress stops for 10 minutes, it opens the channel in Chromium inside the container instead.
- Claims rewards, and opens the daily reward and other reward cases. You can switch the cases off.
- Keeps watching channels you follow when there is nothing to mine, for the daily reward.
- Shows why a campaign waits and what only you can fix, such as a sponsor account you still have to link. Discord messages are optional.
- Keeps a history of every claimed drop, with CSV export.

It handles one Kick account and no Twitch. If you want Twitch or several accounts, look at [GrubDrops](https://github.com/grubdrops/grubdrops).

[The guide](docs/guide.md) explains the order, each dashboard page and each feature.

## Install

You need a Linux machine that stays on, with Docker and the compose plugin. In an empty folder:

```sh
curl -fsSLO https://raw.githubusercontent.com/Rotograph/kickdropfarmer/main/docker-compose.yml
mkdir -p data logs browser && chmod 700 data logs
docker compose up -d
```

Within a minute `docker compose ps` should say `healthy`. If it does not, `docker compose logs` gives the reason.

The image is `ghcr.io/rotograph/kickdropfarmer`, for linux/amd64 and linux/arm64 (a Raspberry Pi with a 64-bit system, for example). CI starts the arm64 container, but nobody has reported mining on it yet: [tell us how it goes](https://github.com/Rotograph/kickdropfarmer/issues/8).

To build the image yourself, clone the repository, replace the `image:` line in `docker-compose.yml` with `build: .`, create the three folders and start it:

```sh
git clone https://github.com/Rotograph/kickdropfarmer.git
cd kickdropfarmer
mkdir -p data logs browser && chmod 700 data logs
docker compose up -d --build
```

The container writes to `data/` and `logs/` as root and gives `browser/` to uid 10001. It sets `data/` and `logs/` to mode 0700 itself and refuses to start a sign-in if the host file system ignores that.

### Keep the dashboard private

`docker-compose.yml` publishes port 8080 on every network interface so you can reach it on your LAN. Ports that Docker publishes bypass the host firewall. On a server with a public IP address, bind the port to the LAN address instead (for example `"<lan-ip>:8080:8080"`) or reach it only over a VPN.

Set the dashboard password before anyone else can reach the port. Without one, anyone who can open the dashboard can start or stop mining, change campaigns and sign the miner out of Kick.

### Time zone and hostname

Set `TZ` in `docker-compose.yml` to the time zone of the internet connection you sign in from (the default is `UTC`).

The dashboard checks the Host header of every request, which protects against DNS rebinding. Without `PUBLIC_BASE_URL` it accepts IP addresses, `localhost`, single-label LAN hostnames and `.local`, `.internal`, `.home.arpa` or `.localhost` names over plain HTTP; any other Host gets HTTP 400. To open it by another plain-HTTP hostname, add it to `ALLOWED_HOSTS` (comma-separated). To open it behind an HTTPS reverse proxy, set `PUBLIC_BASE_URL` (for example `https://drops.example.com`). `docker-compose.yml` has a commented line for both. The dashboard then accepts that origin, IP addresses and LAN names. A reverse proxy must pass the original Host header on.

## First run and sign-in

1. Open `http://<server-ip>:8080`.
2. Set a dashboard password in Settings, Dashboard password. Kick sign-in stays locked until a password exists.
3. Sign in to Kick in one of the three ways below.
4. The header changes from Signed out to Checking campaigns, and then to Earning once a campaign has a live channel. With no live channel it says Nothing to mine right now and tries again every 5 minutes.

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

The helper signs in to Kick with Chrome, Chromium or Edge on your own PC and sends the session to the dashboard, including its expiry date. It needs this repository and [uv](https://docs.astral.sh/uv/) on that PC, and the PC must be able to reach the dashboard.

1. In the dashboard, press "Sign in with the desktop helper" (a dashboard password must be set). It shows a one-time code that is valid for 20 minutes.
2. On your PC, get the repository once, then run the command the dashboard shows:

   ```sh
   git clone https://github.com/Rotograph/kickdropfarmer.git
   cd kickdropfarmer
   uv run python scripts/login_helper.py http://<server-ip>:8080
   ```

   Enter the code when asked, or pass it with `--code`.
3. Sign in to Kick in the browser window that opens. The helper sends the kick.com cookies, closes the window and deletes its temporary profile. It never prints cookie values.

If the code was wrong, used or expired, press the dashboard button again and enter the new code; the helper sends the same sign-in again (three tries in all, cookies kept in memory only). If the dashboard answers 503, press Enter and the helper retries with the same code. If the helper prints a folder name, it could not delete its temporary profile: delete that folder by hand, because it holds a Kick session. Options: `--browser <path>` for a browser the helper does not find, and `--timeout <minutes>` (default 15).

## What it stores and sends

There is no telemetry, no account with this project and no update check. The miner talks to kick.com (`kick.com`, `web.kick.com` and `websockets.kick.com`) and, if you set a webhook, to Discord. Chromium in the container opens Kick's own pages for the sign-in and the browser fallback, and those load what they load in any browser. The dashboard in your browser loads campaign and reward pictures from the addresses Kick gives, and Kick's player only after you press Show preview.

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

Settings and the session survive, because they live in the mounted folders. [CHANGELOG.md](CHANGELOG.md) lists what changed. The dashboard does not tell you about a new version: on GitHub, Watch, Custom, Releases sends you a message for each one.

`GET /status.json` answers without a dashboard login (the Host check still applies). It holds only state flags and times: `state`, `mining_enabled`, `paused`, `signed_in`, `last_refresh`, `last_claim_at`, `version` and `uptime_seconds`, with no campaign, channel, game or reward names. `/healthz` is the plain liveness check that the container healthcheck uses. For an uptime monitor, check that `$.state` is `watching`, or that `$.signed_in` is `true` to be alerted when Kick asks for a new sign-in.

## Troubleshooting

| Symptom | Cause and fix |
|---------|---------------|
| Dashboard returns HTTP 400 | The Host header is a hostname the dashboard does not accept (see [Time zone and hostname](#time-zone-and-hostname)), or a reverse proxy does not pass the Host on. Use the IP address, add the name to `ALLOWED_HOSTS`, set `PUBLIC_BASE_URL`, or make the proxy pass the Host. |
| The sign-in window stays black | Paste the `session_token` cookie value into the dashboard (see [Option 2](#option-2-paste-a-session-token)), or write `data/session.json` by hand as a list with one cookie, `[{"name": "session_token", "value": "<id>\|<token>", "domain": ".kick.com"}]`, and restart. The miner checks a pasted token with one request to Kick: `session_token_rejected` means Kick refused it, `session_token_invalid` means the format is wrong. |
| You forgot the dashboard password | Run `docker compose exec kickdropfarmer rm /app/data/web_auth.json && docker compose restart`. The dashboard is then open to anyone who can reach it: set a new password in Settings at once. The Kick session stays. |
| Sign-in is refused with `password_required` | Set the dashboard password in Settings, Dashboard password first. |
| `BROWSER_ISOLATION` (HTTP `session_browser_isolation`) | `data/` or `logs/` can be read by everyone or is owned by the browser user, or `browser/` is not owned by uid 10001. Run `chmod 700 data logs` and `chown 10001:10001 browser` on the host and restart. |
| `BROWSER_START` (`session_browser_start`) | Chromium or the virtual screen did not start, or stopped during the sign-in. Press Retry, and check `logs/miner.log`. |
| `BROWSER_UNAVAILABLE` (`session_browser_unavailable`) | A program is missing (chromium, Xvfb, x11vnc, openbox, xdotool), the app does not run as root, or the `kdm-browser` user does not exist. Rebuild the image. |
| `BROWSER_OWNER` (`session_browser_owner`) | Chromium's debugging port is not on loopback or does not belong to the miner's Chromium. Try the sign-in again. |
| `LOGIN_MISSING` (`session_login_missing`) | Finish was clicked before Kick finished signing in. Sign in fully, then try again. |
| State `needs_login` after it worked | Kick ended the session, or the renewal failed three times in a row. Sign in again. |
| Idle with "Session renewal failed, retrying at the next refresh" | Kick answered 401 and the in-container Chromium could not renew the cookies (it did not start or timed out), or Kick refused the same session again. The session is kept; after three failures in a row the miner signs out. Check the log for the error type. |
| Login or buttons answer 403 "Request blocked" behind a reverse proxy | The proxy changes the `Origin` header. It must pass the browser's `Origin` on unchanged, and `PUBLIC_BASE_URL` must be the address the browser shows. |
| Kick returns 429 | Kick is rate limiting. The client retries three times with a growing wait. If it keeps happening, wait: the state shows `Kick unavailable` and the miner tries again later. |
| Kick returns 403 | Kick refused the request: a Cloudflare block, a changed client token or a revoked session. The miner keeps the session and retries, and the state says `Kick refused the request (403)`. A 403 on the channel search puts that channel or category on a 10-minute cooldown. If it lasts, paste a fresh session token in Settings, Kick account, Replace the session. |
| Watching but no progress | After 10 minutes without progress the miner switches from the viewer connection to a browser window. If that also stalls, the channel is skipped for 10 minutes and another one is chosen. |

## Limits

- Watch time over the viewer connection counts toward the daily reward; the idle watch itself has had little real use.
- The case reply fields for a watch-time bonus and a duplicate come from Kick's web JavaScript and have not been seen in a real reply.
- Only the first page of your followed channels is read.
- It supports one Kick account, and the dashboard is English only.
- The dashboard is checked in Chrome. Firefox and Safari have [not been tried](https://github.com/Rotograph/kickdropfarmer/issues/7).

Not confirmed against real Kick:

- Whether the stream preview counts as watch time, or changes how Kick counts the miner's, when the browser it plays in is signed in to Kick.
- Whether Kick extends a session while it is in use.
- The daily session check has not run against real Kick.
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
- The dashboard bundles Socket.IO and the font Sofia Sans Semi Condensed (SIL Open Font License 1.1), and the image serves noVNC (MPL-2.0, from Alpine's package) for the sign-in window.

The licenses of the ported and bundled code are in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## License

[MITNC-1.0](LICENSE): MIT terms with one exclusion, Anthropic gets no license. The exclusion must stay in every copy and derivative work, and a licensee may not sublicense, transfer, sell or knowingly provide the code to Anthropic. Working on it with your own tools for your own purposes stays allowed (Section 2(c)). It is source-available, not open source by the OSI definition.

Versions up to 2.10.0 were released under MIT and stay available under MIT. The parts taken from rangermix/TwitchDropsMiner (in files with a `Ported from` header) and the bundled Socket.IO client also stay under MIT, see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). This project's own changes to those files are under MITNC-1.0. The bundled font stays under the SIL Open Font License 1.1.
