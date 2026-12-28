# Changelog

## 3.0.0

The dashboard is new on every page. Your settings, history and Kick session stay as they are, and there is nothing to change when you update.

### License
- New versions use [MITNC-1.0](LICENSE) instead of MIT: MIT terms for everyone except Anthropic, which gets no license. Everyone else must keep that exclusion in copies and derivative works. Versions up to 2.10.0 stay available under MIT, and so do the parts taken from TwitchDropsMiner and Socket.IO.

### Mining
- When a campaign stops earning on a channel and then earns on another one, the first channel goes to the end of that campaign's list for four hours. Before, the miner could go back to it after every stall.
- An odd answer from Kick does less harm. A progress reply without rows no longer resets what you already earned, a web page instead of data no longer ends a working watch, and a claim that Kick shows a few minutes late is not sent again.
- The next reward of a campaign is the one with the fewest minutes left. The miner took the first on Kick's list, and Kick can put a 120-minute reward before a 60-minute one. With 90 minutes to go, such a campaign counted as impossible and you lost the smaller reward.
- Switching the cases off while the miner is opening them stops it at once. If you sign out or paste another account's token in the middle of a round of claims, the miner no longer claims the old account's rewards with the new token.
- A campaign or reward that Kick lists twice counts once. Before, a campaign listed twice could make the miner run in circles without a pause.
- An idle channel that Kick refuses goes behind your others for an hour. Before, one refused channel stopped all idle watching, and the daily reward with it.
- If Kick opens a campaign again after it ended, the miner tries its refused claims again.
- When you pick a channel for a campaign that is on hold because Kick counted no minutes, the miner goes there at once. The hold could last 6 hours.
- When Kick fails to answer for a moment, the miner stays on the idle channel it is watching. It used to leave, and the daily reward waited for the next good answer.
- Stop and Pause take effect at the next request to Kick, also in the middle of a search for a channel.
- When Kick refuses a few channels or searches, the miner goes on with your other channels and campaigns. Before, three refusals were enough to stop everything.

### Discord
- You get a message when the miner wants a campaign but earns nothing on it for 24 hours, or for one hour when time is short. It names the cause (account not linked, claim refused, minutes that Kick does not count, a channel search that fails) and what you can do. One message per campaign and cause.
- You also get one when claims for a reward keep failing, and when the miner cannot read Kick's campaign list.
- If Discord is down, the miner keeps the messages that need you and sends them later. It drops them when the problem is over, when you sign out or switch that kind of message off, and at a restart.
- After you sign in with another Kick account, messages about the old one are dropped and the new one gets its own claim messages.
- When nothing can be mined and Kick sends nothing for half an hour on the channel the miner is watching, you get a Kick trouble message. Before, the page kept saying "watching" while the daily reward stood still.
- A 403 that keeps coming back is one message. It was one every ten minutes.

### Dashboard
- All pages have a new look: one typeface, flat surfaces with thin lines, larger game and reward pictures. Green now means one thing, minutes that count. Dark and light still follow your system.
- When nothing is mined, Main and the log say why. For example, everything is earned, an account needs a link, or no channel is live.
- Inventory is one list in five groups: needs you, mining order, not mined, starts later and ended. Open a row for its rewards, channels and switches.
- Settings has six sections with their own addresses, and its menu shows the current values. When a save fails, the message is next to the control. You can search the followed channels.
- Help is shorter and split into six topics. Links on the other pages open the topic you need.
- Channels shows one state per channel in words. Only the watched channel, one on cooldown and one that was not checked have a mark.
- While Kick is failing, Main shows Kick's error instead of a switch to the browser that is not coming. Resume shows at once, and text you type during a slow save stays.
- A line under the rewards names the one that will not finish in time. Small buttons are easier to hit on a phone.
- When the last live channels failed a moment ago, Main says so and when the miner tries them again. It used to say that no channel was live.
- "Last claim" on Main leaves out rewards you claimed on kick.com yourself. Messages next to Reload and in History go away once they no longer hold.
- Broken requests to the dashboard's port no longer fill the log. Anyone on your network could do that without a password.
- Between two watches Main says "Checking campaigns". It said that there was nothing to mine.
- Pause shows at once, and after a pause the finish time is counted anew.
- The minutes in History, Stats count each campaign once. Before, a campaign with rewards at 60, 120 and 240 minutes counted as 420.
- "Next" on Main leaves out campaigns that your settings skip.
- The Back button works when you open the dashboard without a page in the address.
- The CSV export of History says which rows are cases.
- In the queue, the campaign being watched no longer says that it reaches no reward while it is earning.

### Sign-in
- Changing or removing the dashboard password also ends a login helper code that is still open.
- You can sign in to the dashboard and out of it while the disk is full. If the miner could not write the file when you signed out, that session is back after a restart.
- A full disk no longer signs the miner out of Kick. It keeps the session in memory and tries to write it again at every refresh. If it restarts before that worked and the session was a new one, it asks you to sign in.
- If you sign out of Kick while the miner is still checking a pasted token or a new sign-in, you get a sign-in window again. Before, the page waited for one that never opened.
- A token you paste now also lasts in the fallback browser, for 30 days. The browser used to forget it when it closed.
- If Kick refuses the cookies you paste, the session you already have is left alone.
- A short run of refusals from Kick no longer signs the miner out. It signs out after three failed renewals in a row, so with a dead session that takes about 10 minutes longer.
- The login helper waits up to five minutes for the dashboard. It gave up after 30 seconds, but the dashboard can need a minute to check your sign-in with Kick, and then the sign-in was lost.
- If the sign-in window breaks down, the page says so and Retry opens a new one. Before, it kept trying the broken one for 15 minutes.
- A token you paste while mining is stopped also reaches the fallback browser when the container restarts first.
- A `session.json` with a token that cannot be used, such as one copied with "..." in it, asks you to sign in. Before, it made the container restart in a loop.
- If you pause right after signing out of Kick, the sign-in window still comes back when you resume.
- Finish closes a sign-in window that you minimised. The window used to stay black for 15 minutes.
- You can restore or copy the `browser/` folder as root. The miner makes its own user the owner again; before, every sign-in in the window failed after that.
- If the dashboard's address redirects from http to https, the login helper stops before you sign in and asks you to check the address. It used to lose the sign-in afterwards.
- If the miner cannot write in `logs/`, it runs without a log file and says so in the container log. It used to stop at every start. With a read-only `logs/` folder, the sign-in window and the session renewal still fail.

## 2.10.0

### Mining
- A star now puts a campaign before every other game, also with "Ending soonest first". Before, it only counted between campaigns of the same game. Campaigns that must start now to finish still go first, and campaigns that cannot finish still go last.
- The at-risk message now advises to star the campaign, or to disable the campaign in the way when that one is starred.
- When Kick closes a reused connection without an answer, the HTTP library no longer repeats a claim or a case opening by itself: these requests now get a new connection. Tested against a local server, not yet against Kick.

### Dashboard
- The Mining queue shows the whole order, five rows first. Each row says why a campaign waits, shows the next reward with one bar for all rewards and the time left, and its name opens the campaign in Inventory. The star can be set in the row.
- Channels shows one state per channel, without pictures and icons.
- Starting soon moved into the queue card. It warns when a sponsor account still has to be linked or a campaign is too short for its rewards.
- On a phone the queue comes before Channels and Log, and those two fold behind their headings. The browser remembers what you opened.
- Show preview on the Main card plays the watched channel, muted, in your browser with Kick's own player, also during idle watch. Nothing is loaded from Kick's player before you press the button. The preview follows a channel change and closes when you leave Main, hide the tab, stop or pause mining, or press Close preview. It starts muted and has no fullscreen, because Kick's player turns its sound on when it leaves fullscreen. The miner does not use the preview. Not known: whether it counts as watch time, or changes how Kick counts the miner's, in a browser that is signed in to Kick.
- The page may now show frames from `https://player.kick.com` (`frame-src` in the Content Security Policy), and from nowhere else.

### Deployment
- The image is also built for linux/arm64. CI starts the arm64 container and waits until it is healthy; mining on arm64 has not been tried.
- A release image is published only after lint, tests and a container start pass.
- opentelemetry-api, which FastAPI needs, is updated to 1.46.2 for [GHSA-mf5v-w3w3-f6cg](https://github.com/advisories/GHSA-mf5v-w3w3-f6cg).
- `docker-compose.yml` has a commented line for `ALLOWED_HOSTS` and one for `PUBLIC_BASE_URL`, with a correct note on when you need them.

### Documentation
- The README is down to installing, signing in and solving problems. How the miner decides, the dashboard pages and the features moved to [docs/guide.md](docs/guide.md).
- New in the README: what the miner stores and sends, and what to do when you forgot the dashboard password.

## 2.9.0

### Mining
- A campaign whose own channels are all blocked no longer counts in the plan. It is gone from the queue, gets no at-risk or will-not-finish message, and is not named as the cause in the at-risk message of another campaign. Its card says that all its channels are blocked, also while another campaign is being mined.
- A live channel that Kick sends without a numeric id counts as offline. Before, it could stop the miner and restart the container in a loop.
- With several campaigns open: when Kick answers "too many requests" while the miner goes through a campaign's own channel list, that list is skipped for 10 minutes and the other campaigns are tried. Before, the next pass could get stuck on the same list again.
- Followed channels that Kick reports as offline no longer use up the extra lookups, so a live one further down the list gets its turn.
- A seasonal case such as the Christmas Reward Case is opened once per daily window instead of once per event. The miner used to key it on the event's end date, so after the first open (or one refusal) it waited for a container restart. The `window` field comes from Kick's web code and has not been seen in a live reply yet.
- Kick's featured case counts toward the watch minutes from the start, like the daily reward. Before, it counted only after its progress rose during a watch. An event crate (one with an event period) that stays flat on two fallback channels is left until it moves or its next daily period starts, also when Kick marks it daily; the plain daily reward is never left. A case whose period has already ended no longer stops the watch-minute fallback for the others.
- Two full channel stalls (websocket plus fallback browser) at the same watched minutes hold that campaign for up to 6 hours, capped so it still gets a final chance before it ends. New minutes or Reload clear the hold.
- Finishing one tier of a multi-tier campaign keeps the running watch open on the same channel instead of restarting the viewer connection or fallback browser.
- Polls no longer overrun the 5-minute refresh interval, and local campaign checks run before asking Kick for the channel state.
- Active unlinked or refused claims back off from 5 minutes up to 1 hour (Reload or a manual claim on kick.com clears the wait). A 403 or 429 ends that claim pass without blocking later rewards while idle.
- Pinned channel overrides work when you follow nobody, and a watched channel that slips below the top 24 streams stays watched while it is live.
- Zero-minute rewards are skipped during target selection. The daily case fallback tries up to three empty categories per pass, rotates categories after a stall, and sleeps wake early for campaign start or end times and expiring cooldowns.
- Signing out or switching accounts clears cached follows, points, cases, campaigns and cooldowns. Long-running caches and Discord history keys are pruned over time, and channel overrides keep the newest 200 entries across restarts.
- Claim history files that fail to read with an I/O error stay untouched instead of being overwritten on the next claim, and failed saves retry on the next refresh.

### Kick and network
- Campaigns and drop progress load in parallel, and followed channels and channel points load in parallel too. Picks share a 20-second lookup cache across retries and idle fallbacks, and a channel that returns 404 cools down for 30 minutes.
- HTTP requests honor `Retry-After` on 429 and 503 (shared across concurrent calls and capped in the miner backoff), limit requests to 5 per second with jittered retries, bound replies to 8 MiB, and send drop claims once so a 5xx is never replayed into a false 400.
- Viewer websockets reuse one session across reconnects, stop retrying on 401, bound unanswered upgrade hangs to 20 seconds, and cap incoming frames at 64 KiB.

### Dashboard
- The Main card now starts with one sentence that says whether the miner is earning (for example "Earning, next drop in 1 h 20 min" or "This drop will not finish in time"), and the card border and the header pill have the same colour. Stream title, channel points, watch path, Block channel and the thumbnail moved under "Channel details and actions", and the health line became a list of facts.
- When the page loses its connection to the miner, the Main card says so with the time of the last message, and Main and Inventory turn grey until new data arrives. Before, the card kept saying "Earning" in green.
- The Main card says how many campaigns need you: a reward that waits for an account link (up to 7 days after the campaign ended), a missing link that stops a campaign, or a claim that Kick refused. The link opens Inventory with those campaigns, and the "Needs link" filter is now "Needs you".
- A failed action shows in a bar at the bottom of the window, so it is visible wherever you scrolled, and stays until you close it or the action succeeds. Block, Ignore and the campaign switch now confirm what they did there.
- A channel you just picked shows "Switching to <channel>" until the miner moves. When a pick is not used, the panel gives the reason.
- The header warns when campaigns were not checked for 15 minutes while mining.
- A campaign with only ignored rewards left says so, also when its sponsor account is not linked.
- Discord: "Remove mention" is a button, an empty mention is no longer saved, and the card says that nothing is sent until a webhook is saved.
- History shows "12 of 34 drops" while a filter is set and has a Clear filters button. The "1 error" link on the Main card no longer changes the log filter you chose yourself.
- Keyboard focus stays in place after "Link your account" updates, a History retry, sign-in actions and when the sign-in panel moves. Placeholder text is easier to read, and five outdated Help lines are corrected.
- A setting changed while Kick is unavailable shows at once, in other open tabs too.
- Inventory stays where you scrolled when the times update.
- After a failed save, "What to mine" shows the saved choice again.
- "Add a game" keeps the chosen game when the campaign list changes.
- History fits a phone: up to 600 px wide each drop is two lines (reward and date, then game, campaign and minutes) instead of a table that scrolls sideways, and the date filter is folded behind "Filter by date". Rewards claimed outside the miner show "First seen" before the date and no longer carry a second "Claimed on Kick" label. An opened case shows "Case" as its game and "Reward shown on kick.com" when Kick names no reward. The CSV is unchanged.
- The sign-in panel no longer asks you to press Retry while your sign-in is being checked.
- Settings no longer shows "Request failed" after the server was briefly away.
- The health line says that it covers the last hour of the log, and a reload without a new campaign list names the possible reasons.
- The server skips building snapshots while no browser is connected, sends new log lines as small `logs` events instead of resending the full state, and compresses HTTP responses with gzip. Static assets carry a content hash and long-lived caching.
- Hidden tabs pause redraws and timers until you return, only the active page updates, `/api/followed` refetches only when its inputs change, and the Now Watching progress bar updates in place so the reward picture stays put.
- Settings, lists, Discord toggles and campaign edits queue in order and carry a revision number so quick clicks are not dropped and older snapshots do not undo a save. Timed pauses use the server clock.
- Single-label LAN hostnames, `.local`, `.internal`, `.home.arpa`, `.localhost` and `ALLOWED_HOSTS` pass the Host guard on plain HTTP (HTTPS reverse proxies still need `PUBLIC_BASE_URL`).
- Diagnostics includes all current mining settings, scrubs URL-encoded tokens and the live Discord URL, caps downloads at 2 MiB, and limits requests to one every 5 seconds.

### Sign-in and fallback browser
- Fallback browser watches start Xvfb only (no openbox or x11vnc), use a smaller viewport with bounded disk and media caches, recover if Xvfb exits, and clean up per-run temp directories and stale profile locks.
- Session checks skip an extra launch right after a restart, sign-in or renewal. Sign-in and renewal keep only Kick cookies, never delete an expired token while seeding, validate new cookies in memory before writing `session.json`, and turn off Chromium's password and autofill storage through a managed policy.
- Stopping or pausing cancels a running sign-in browser, and the desktop closes before headless cookie capture runs.
- The noVNC bridge frees viewer slots on cancellation, bounds connect and write waits, closes when the dashboard password is turned off, and stops cleanly on `SIGTERM`.

### Log
- A claim that Kick refuses for a campaign that has already ended logs `Kick no longer pays out <reward> of the ended campaign <campaign> ...; not asking again` at INFO instead of a `Could not claim` warning. Kick lists ended campaigns for 30 days, so these lines came back as warnings after every restart.
- The `Followed reply fields` and `Case condition fields` lines are gone.
- `Case seen: <name> (<status>, <recurrence>[, featured][, event], until <period end>): <description>` logs every case Kick lists, once per status and period, including cases the miner skips and cases after a refused claim.

### Deployment
- `docker-compose.yml` caps the container log at three files of 10 MB (Docker keeps it unbounded by default) and sets `pids_limit: 512`. `.dockerignore` excludes `.env` and local caches.
- The image drops five unused `uvicorn[standard]` packages (`uvloop`, `pyyaml`, `watchfiles`, `python-dotenv`, `httptools`), installs locked dependencies with `uv pip --compile-bytecode --require-hashes` before copying `src/`, runs under `tini`, and health-checks with BusyBox `wget` instead of starting Python every 30 seconds.
- `SIGTERM` closes active noVNC viewers and shuts down within 5 seconds instead of hanging until `SIGKILL`.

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
