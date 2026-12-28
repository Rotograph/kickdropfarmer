# Guide

How the miner decides what to watch, what each dashboard page shows and what the features do. Installing, signing in and troubleshooting are in the [README](../README.md).

Contents: [How it works](#how-it-works), [The dashboard](#the-dashboard), [Features](#features).

The data in the pictures is made up.

## How it works

Every 5 minutes the miner reloads the list of campaigns and picks what to watch. Every 2 minutes it reads your drop progress and claims every reward that has unlocked. A reward that finished just before its campaign ended is still claimed while Kick lists the campaign as expired (Kick's grace period), unless you disabled that campaign. This follows Kick's description and has not been seen in a live run yet. A claim refused for an expired campaign with a client error is not sent again while the miner runs, unless the miner already asked you to link your account for it; other failures are retried at most once an hour.

It watches one channel at a time. Kick's drops FAQ says only one stream counts toward your progress, so a second channel would earn nothing. The same FAQ says a channel that runs several campaigns adds watch time to all of them at once; the miner uses that when it picks a channel (see below). It watches in one of two ways:

1. Viewer connection (the default). The miner opens the same connection Kick's video player uses, without loading any video, so it uses almost no CPU.
2. Browser window. If progress has not moved for 10 minutes, the miner opens the channel in Chromium on a virtual screen. If that also earns nothing for 10 minutes, it skips the channel for 10 minutes and picks another one. If the campaign then earns minutes on another channel, the one that stalled comes after all others of that campaign until 4 hours after the stall or until the miner watches it again, also when you follow it, and it does not pull the miner away from another campaign. A channel you picked keeps its place, and Reload clears this.

When Kick closes the viewer connection, the miner checks whether the stream is still live. If it ended, the miner moves on. Otherwise it reconnects after 5 seconds and waits longer after each failed attempt, up to 5 minutes. A connection that was working and then goes 60 seconds without a frame is reconnected too.

### Which campaign comes first

The miner sorts campaigns in this order:

1. Campaigns whose next reward can still finish before the campaign ends (with 5 minutes of slack).
2. Starred campaigns.
3. Your priority list of games (Settings, Mining).
4. The earliest end date.

A starred campaign that cannot finish waits behind one that can, and with "Only the games on my list" a starred campaign of another game is still skipped. The Mining queue on the Main page shows the order.

Settings, Mining changes this order. Games is "All games" or "Only the games on my list". Order is "My priority order" (the list above) or "Ending soonest first", which puts the end date before the game order. The not-linked switch is described under [Accounts linked to a sponsor](#accounts-linked-to-a-sponsor).

#### Deadline order

Both orders move a campaign ahead of a higher one only when waiting would make it miss its end date, and only when that costs the higher campaign nothing it needs. The miner plans the watch time of the campaigns that can finish from now, with 30 minutes of margin before each end (our choice). Rules:

- The priority order wins at admission. A higher campaign gets the largest reward tier that fits, even when that pushes a lower campaign out. The lower one then reads "Reaches only <reward>" or "Reaches no reward" in the queue: it keeps its place there and the miner mines it only when the higher campaign has no live channel.
- A campaign that is mined first because of its end date reads "Moved up: ends soon". A campaign that cannot reach all its wanted rewards in time reads "Reaches only", with the last reward it can still reach, or "Reaches no reward".
- A pushed-out campaign only gets its warning once the higher campaign can finish. While the higher one is still blocked by something else, the lower one is not yet shown as pushed out. When the higher campaign finishes and a campaign it blocked takes its time, the campaign that is pushed out then gets the Discord warning at once.
- A stream that counts for several campaigns at once (see below) is not modelled in the plan, so the plan is stricter than Kick may be.

When a campaign is passed over, its row in the queue and on Inventory says "Passed over: ..." or why it is not mined, in short. Why N campaigns are skipped on Main and the log give these reasons:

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

Within a campaign the miner tries your own pick first (the Watch button on Main, or "Channel to try first" in the opened row on Inventory), then channels you follow on Kick, then all other live channels. Channels that stalled in the last 4 hours while another one earned come last (see above). A campaign with its own channel list only uses channels on that list. A campaign without one uses the 24 most watched live channels in its category, plus up to 10 of your followed channels that are not among them. The channel being watched stays first within its group at every refresh while it is still live, so a change in viewer counts does not move the watch.

A live followed channel can win across campaigns. Suppose the first campaign in the order would be watched on a channel you neither follow nor picked, and that campaign has no star and was not moved up because it ends soon. The miner then checks the other campaigns that can finish equally well (or equally cannot) for a live followed channel or your pick, and mines that campaign instead.

Within each group, a channel that is also on the channel list of other campaigns of the same game comes first (the more campaigns, the earlier), so one stream can fill several campaigns. Only campaigns that can finish equally well count. A campaign without a list also checks up to 3 such channels that are not among the 24. The log line then reads `Watching <channel> for <campaign>, may also count for <other campaigns>`. That the other campaigns gain minutes this way is Kick's description, not yet seen in a live run.

### Session renewal

The Kick cookies are stored in `data/session.json`. The miner renews them when Kick answers 401 and checks once a day whether the expiry moved. Before a renewal it copies the stored cookies into the container's Chromium profile, so a pasted token or a helper sign-in renews too. When the cookies carry an expiry date, the dashboard shows it and Discord warns you 3 days before it runs out.

The design, with every state and decision, is in [architecture.md](architecture.md).

## The dashboard

The dashboard has five pages. A link such as `#inventory` opens a page directly, and one such as `#settings/discord` a section of Settings or Help.

### Header

The header shows one status with a mark in front (Checking campaigns, Earning, Will not finish in time, No progress, Claim pending, Campaign ended, Nothing to mine right now, Kick error, retrying, Paused until <time>, Stopped, Signed out, Reconnecting or Connection lost; it always matches the first sentence of the main block; the mark is green while minutes are earned, amber when they are not or not in time, red for Signed out and Connection lost, and grey for the rest), "Campaigns checked X ago" (in the warning colour "Campaigns not checked for X" after 15 minutes while mining), Start or Stop mining, and Pause. Checking campaigns means that the miner is asking Kick for the campaign list. A pause ends by itself, Stopped lasts until you press Start mining. On phones it folds into two rows.

When the page loses its connection to the miner, the main block says Reconnecting, and after 5 seconds "Connection to the miner lost" with the time of the last message. Until new data arrives, nothing on Main and Inventory is green or amber, because what they show is old. The miner may still be running. A connection that dies without a signal, for example when the server loses its network, is noticed after up to 45 seconds. When you come back to the page, it asks the miner at once.

A failed action shows in a bar at the bottom of the window until you close it or the same action succeeds. Confirmations such as "Blocked <channel>" show there for 5 seconds. "Switching to <channel>" stays until the miner has tried your pick.

### Main

The Main page shows what the miner is doing now. Green means one thing: minutes are being earned at this moment. A paused, stopped, stalled or signed-out miner shows no green.

| Part | What it shows |
|------|---------------|
| Main block | The cover of the game and a first sentence that says whether the miner is earning, with the time to the next drop, and if not, why. Then the reward, the clock time it should be done, the campaign and its end. The reward line has one part per reward of the campaign: claimed, the next one with its minutes, and the later ones (at most five, three on a phone, with a link to all of them). Under it are facts: the channel watched, the daily case with the other open cases under it, the last claim with the number of warnings and errors in the last hour of the log (press a count to open the log at that level), and a rejected Discord webhook. While nothing is mined it also names the next campaign that starts. Show preview plays the watched channel, muted, in your browser with Kick's player. The miner does not use it. Nothing is loaded from player.kick.com before you press the button. The preview closes when you leave Main, hide the tab, or stop or pause mining; between two channels it waits and then shows the next one. |
| "2 campaigns need you" | Only when a campaign waits for something you have to do (see [Which campaign comes first](#which-campaign-comes-first)). The link opens Inventory, where they are the first group. |
| Channels panel | The live channels of the current campaign, one row each with its state. |
| Mining queue | The campaigns in the order the miner works through them: five rows, then Show more. A row has the place, the cover, the name (opens that campaign in Inventory), the game or the reason it waits, the next reward with its time to go, one bar for all rewards, the time left and the star. A phone leaves out the place, the bar and the time left. The reasons are "Passed over: ..." after the last channel search, "Will not finish: needs ...", "Reaches only ..." or "Reaches no reward ...", "Fine while ... has no live channel", and "Moved up: ends soon"; the mined row reads "Watching now". While paused, stopped or signed out no row is watched or passed over. |
| Starting soon | Under the Mining queue: campaigns that start within 7 days, with a warning when you still have to link the sponsor account ("Link your <sponsor> account first") or the campaign is too short ("Runs 4 h: later rewards will not finish", or "the first reward"). |
| No-progress headline | After 3 minutes without progress, the main block says No progress for N min and that the miner switches to a browser window or gives up on the channel after the stall window. While Kick is failing it shows Kick's error instead. |
| Log | Recent log lines. |

![Main page: the drop being earned, the channels and the mining queue](screenshots/main.png)

Below 900 px wide the order is main block, queue, Channels, Log. Channels and Log are then folded behind their headings, which show a summary such as the watched channel with the number of other live channels, or the errors and warnings of the last hour. The browser remembers what you opened.

![Main page on a phone](screenshots/main-phone.png)

Channel details and actions in the main block holds the stream title, channel points, watch path and thumbnail. Block channel blocks the channel being watched, and Hide thumbnail hides the picture in this browser. Why N campaigns are skipped lists the campaigns the miner passed over. When the reward cannot be earned before the campaign ends, the main block says "This drop will not finish in time", shows how many minutes are still reachable (the rest is dashed in the bar) and names another campaign that can still finish. When the miner is stuck, it says "No progress for N min" and, if it applies, which reward "will not finish in time". The longest remaining reward decides, because Kick counts one watch time per campaign.

In the Channels panel each channel has its viewers, title and at most one state (Watching, Blocked, On cooldown, Offline, Your pick, Pick not used or Not checked), plus Followed for a channel you follow. Watch on a row makes that channel your pick for the campaign, and Back to auto clears your pick. The heading says who chose: Auto, Your pick, Switching (your new pick is saved and the miner has not moved yet), or Pick not used, with the reason: blocked, not on the campaign's channel list, on cooldown, offline, or not usable at the last check. Offline channels have no Watch button, and a channel the miner has not looked up yet shows Try. The panel is updated at every pick (about every 5 minutes) and shows its "as of" time.

The log has level filters (All, Info, Warnings, Errors; remembered per browser). Download log saves the lines the dashboard holds as a text file, and Clear log empties the log for every viewer. Every run of 24 or more characters that contains a digit is masked; only an exact 26-character Kick id stays readable, and only in the dashboard log. Each new watch logs `Watching <channel> for <campaign>`, with "(followed)" or "(your pick)" when that is the reason.

There is a dark and a light theme; the dashboard follows your system.

![Main page in the light theme](screenshots/main-light.png)

### Inventory

Inventory is one list of all campaigns, in groups. A group without campaigns is left out.

| Group | What is in it |
|-------|---------------|
| Needs you | Campaigns the miner cannot go on with until you do something. The row says what, with a button for it. Campaigns that wait for the same account link share one row. |
| Mining order | The mining queue of Main in full, with the same rows. After it, without a number, come campaigns whose watch time is done but whose reward is not claimed yet, and campaigns that earned nothing on the last channel. |
| Not mined | Campaigns that a setting of yours leaves out: switched off, a game that is not on your list, only blocked channels or only ignored rewards. The row gives the reason and, where a setting can undo it, a link to that setting. |
| Starts later | Campaigns that have not started, with a warning when they run too short for their rewards or still need an account link. |
| Ended | Expired and finished campaigns, newest first, folded. |

Press a row to open it. It shows every reward with its minutes and an Ignore button, and "Channel to try first": enter a channel name or a kick.com link and press Save, and the miner tries that channel first for the campaign. Save an empty box to go back to automatic. The row says when that channel is not on the campaign's list or is blocked. In Mining order and Starts later the star and the switch are in the row itself; on a phone the switch is in the opened row, except for a campaign you switched off. After a press on the star, a notice gives the new place in the queue.

Search looks in the names of games and campaigns. The buttons beside it show only the groups you choose, or only starred campaigns or those that can finish. The browser remembers them, and Reset clears them and the search.

Reload campaigns refreshes the list now. Within 30 s of the last refresh the API answers 429 with `retry_after`. Sponsor accounts, folded below the list, has one button per sponsor with an active or upcoming campaign, linking to its account page; sponsors with a claim waiting come first.

![Inventory page with the campaigns in groups, search and filters above them](screenshots/inventory.png)

### History

Every claimed drop, newest first, with game and date filters (and a Clear filters button), totals per game and a CSV export. Drops claimed outside the miner appear once, marked "First seen" with the date, which is the day the miner first saw them, not the day of the claim. An opened case shows as game "Case". A day shows once, beside its first drop. Up to 600 px wide each drop takes three lines: the reward, then game, campaign and minutes, then the date.

![History page with claimed drops, filters and totals per game](screenshots/history.png)

### Settings

Settings has six sections, and each has its own link. The menu shows the current value of each; on a phone the menu is a page of its own. A change is saved at once, except the texts with a Save button. When a save fails, a line beside the control says "Not saved." with the reason or "Try again.", and the control goes back to the saved value. Text with a Save button stays as you typed it.

| Section | Link | What is in it |
|---------|------|---------------|
| Mining | `#settings/mining` | The order (My priority order or Ending soonest first), the priority list, which games are mined (all, or only the games on the list; an empty list never blocks anything) and whether to also mine sponsors marked not linked. The miner works through the priority list from the top: among campaigns that can finish, the first listed game with a live channel wins. Starred campaigns come before this list, whatever their game; end dates only order campaigns within one game, unless you choose "Ending soonest first". |
| Blocked and ignored | `#settings/skip` | Blocked channels are never watched. Block channel on the main block adds the channel being watched, and the miner then picks another one at once. Ignored rewards are neither watched for nor claimed, matched by name (case does not matter); set them with the Ignore button on Inventory. |
| Idle watch and cases | `#settings/idle` | Open cases automatically (on by default), see [Reward cases](#reward-cases-and-the-daily-reward). Watch a channel when there is nothing to mine (on by default), the ranked list the idle watch uses first (move up or down, remove, and a channel points badge per channel) and your other follows with a Rank button and, above ten, a search, see [Idle watch](#idle-watch). |
| Discord | `#settings/discord` | The webhook, which messages it gets and an optional mention, see [Discord notifications](#discord-notifications). |
| Kick account | `#settings/kick` | The session with its expiry date, the Daily session check switch (a 401 from Kick still triggers a renewal when it is off), a new sign-in under Replace the session, and Sign out of Kick. |
| Dashboard password | `#settings/password` | The password for the dashboard. Changing it signs out other sessions: another browser goes to `/login`, reads that its session ended, and is back in the same section after the login. |

![Settings page](screenshots/settings.png)

### Help

Help has six topics, each with its own link: What the status means (`#help/status`), How the miner chooses (`#help/order`), Signing in and linking (`#help/signin`), Idle watch and cases (`#help/idle`), Claims, pause and reload (`#help/claims`) and Problems and updates (`#help/problems`, with Download diagnostics). Most Settings sections link to the topic about them.

## Features

### Pause

Pause in the header stops mining for 10 minutes, 1 hour, 4 hours or until midnight. Mining resumes by itself and the pause survives a restart. Start, Resume now and Stop cancel it.

### Accounts linked to a sponsor

Many campaigns pay out only once your Kick account is linked to the sponsor. When a claim fails for that reason, the dashboard shows a "Link <sponsor> account" button that opens the sponsor's page, and the miner retries the claim with backoff from 5 minutes up to 1 hour (pressing Reload retries at once).

Kick does not say whether an account is linked, so the miner infers a link state per sponsor from claim answers and shows it, read only, in the opened row of a campaign on Inventory:

| State | Meaning | Mined |
|-------|---------|-------|
| Not tested yet ("the first reward tests it") | No claim answer yet. | Yes, until its first reward is done. The claim of that reward settles the state. |
| Linked | A claim succeeded, or a reward of that sponsor is claimed on Kick. | Yes. |
| Not linked | Kick answered a claim with a link request or a bare HTTP 400. | No. The log says `Not mining <campaign>: link your <sponsor> account first` once per campaign and start. |

- The row has no button to change the state. After you link the account, claim a reward of that sponsor by hand on kick.com (or turn on "Also mine sponsors marked not linked"): the miner sees the claimed reward and clears the not-linked state. A campaign whose claim Kick holds for a link is under Needs you with "A finished reward waits for this link".
- A bare HTTP 400 is ambiguous. When a claim of that sponsor already worked, or Kick shows a claimed reward of it, the 400 does not change the state to not linked; the refused campaign itself still waits. A not linked state set by a claim falls back to unknown at the next refresh when nothing of that sponsor is waiting for a claim, so the next campaign is tested with its first reward again. That a bare 400 means "not linked" is an assumption, not confirmed.
- A campaign Kick refuses a claim for with another client error is not mined until a claim of it succeeds or its refused reward is claimed or ignored. A 5xx, a network error, 401, 403 or 429 changes nothing.
- "Also mine sponsors marked not linked" in Settings, Mining (`mine_unlinked`, off by default) mines them anyway.
- Done rewards are still claimed in every state. The daily reward fallback may still watch the categories of campaigns that are not mined because of a missing link, so the daily case can fill while every sponsor is unlinked (with Idle watch on).

### Discord notifications

1. In Discord, open the channel settings, then Integrations, Webhooks, New Webhook, Copy Webhook URL.
2. In Settings, Discord, paste the URL (only a Discord webhook URL is accepted: `https://discord.com/api/webhooks/<id>/<token>` or its ptb, canary or discordapp.com form) and press Save webhook.
3. Switch on the events you want.

| Event | Default |
|-------|---------|
| Reward claimed | on |
| Claim waiting for an account link | on |
| Kick sign-in needed (also 3 days before the session expires) | on |
| Campaign will not finish | off |
| Campaign at risk (it may miss its end date, it earns nothing for a day, or an earned reward cannot be claimed, with the cause) | on |
| Kick trouble (no good refresh for 30 minutes while mining is on, where an empty or unreadable campaign list is not a good one; a 403 from Kick; or nothing received from Kick for 30 minutes while watching with no campaign to mine) | on |
| New campaign | off |
| Now watching | off |

A campaign list counts as unreadable when no campaign in it is active or ended, none has a game, or no reward needs any watch time, which is what a renamed field at Kick looks like. The miner keeps working with what it gets; only the Kick trouble message and one log line say so.

At risk is sent once per campaign, cause and best reward that still fits: a cause sends again only for a reach it has not sent before, so a campaign that hovers on a reward boundary pings at most once per reward. A new blocker, or a change from "fine while" to blocked, counts as a new cause; "fine while" itself is sent once per blocker. This is kept in memory while the miner runs, so a restart can send each warning once more. It comes from the deadline plan, from a refused claim, from the pick (a campaign with under 2 hours of slack, our choice, and no usable channel) and, when Will not finish is off, from a campaign that could finish at the last refresh and no longer can ("it can no longer finish in time."). That last warning skips campaigns the miner does not mine anyway: disabled, not on your list, sponsor not linked, refused, all rewards ignored, or every listed channel blocked. The cause names what is wrong: "fine while <campaign> has no live channel", "its channels are live, but not in <category>", "no live channel", "channel lookup failed", "live channels on cooldown", "Kick refused the channel search", "Kick refused its claim", "it can no longer finish in time.", "several higher campaigns leave no time for it.", or the higher campaign that takes the time with what you can do (star the campaign, or disable the other one when that one is starred). A campaign that only a higher one with the same stream blocks gets no message, because one stream may count for both. Times in the message are Discord timestamps (your local time, with "in 3 hours"). A pushed-out campaign is warned only once the higher campaign can finish, see [Deadline order](#deadline-order).

At risk also covers a reward that is earned but cannot be claimed: when a claim of an active campaign has failed at least 3 times (fewer when Kick then refuses it for good) and the first failure is an hour old (both our choice), one message names the reward and what Kick last answered (an HTTP status, a network error or a reply the miner cannot read), so you can claim it by hand on kick.com. It also goes out for the last reward or a campaign without an end date. A campaign gets one message about its claims, this one or "Kick refused its claim", until that reward is claimed, ignored or gone from the campaign. It stays away for a switched off campaign, where Kick asked for an account link (that has its own message) and when the first failure came after the campaign had ended. A pause or a stop starts the hour again.

At risk also goes out for a campaign the miner wants but cannot earn, once per campaign and cause while the miner runs, and once for all campaigns of one sponsor that is not linked or while the search fails for several games: no minutes for 24 hours, or for 1 hour when less than 6 hours of slack is left (time to the end minus the minutes still needed; these numbers are our choice). The message says "it earned nothing for over 24 hours", names one of these causes and what you can do: the sponsor account is not linked, Kick refused its claim, Kick counts no minutes while the miner watches, or the search for its channels fails. The cause itself must have lasted an hour. The time starts over when minutes rise and when a link or a refused claim is solved. It waits while the campaign has no live channel (or only in another category), while another campaign is mined ahead of it, and while the miner does not pick (a pause, a stop, an outage at Kick), apart from the first 15 minutes of that. There is no message for a campaign you switched off, left off your list, ignored or blocked, for a sponsor you marked as not linked in an older version, for a campaign whose channels no longer exist or that can no longer finish, or while Kick's campaign list is unreadable. A campaign that already got a message about its claim or an account link gets this one only after that is solved. A message that still waits for Discord is withdrawn when minutes rise or the link or claim is solved, and can go out again later.

Messages are Discord embeds with a title, fields, a link and a picture. Mentions are disabled unless you set a mention in Settings, Discord (a Discord user id, or `&` and a role id; the copied forms `<@id>`, `<@!id>` and `<@&id>` work too): then the sign-in, account link and at risk messages ping it, and no other message does. The claim message of a campaign's last reward carries the field "Status: Campaign complete". A Kick 403 notice goes out as Kick trouble, without the mention, and is not repeated until Kick has refused nothing for half an hour. Claimed reward, sign-in, account link, at risk and Kick trouble messages stay queued until Discord takes them. Other events are dropped once 100 messages wait; so are new account link, at risk and Kick trouble messages, which come again at a later refresh. Claims and sign-in messages are refused only when 500 of them wait. The sender puts up to 10 embeds in one message, so after an upgrade (the first refresh claims every finished reward of expired campaigns) or any burst of claims they can arrive as several batched messages. If Discord rejects a batch with HTTP 400 or another 4xx it will not take, each message is sent alone. A batch that fails on a network error, a Discord server error (5xx), a second 429, an unexpected error or any answer that is not about the message itself is sent again after 60 s, in order: those five kinds until they get through, other messages once, after which they count as dropped. A claim looks like TwitchDropsMiner's: "Drop Claimed!" with Campaign, Game, Drop (the reward's tier, such as "2 of 5") and Reward, with the reward picture below. If Discord rejects an embed (HTTP 400), the miner sends the message once as plain text. Each event is sent once, with a 10 s timeout; after a restart a message about a waiting account link or a campaign that will not finish can come again. When Discord answers 401, 403 or 404, the five kinds wait, other messages are skipped for an hour, and then the next message tries the webhook again. Settings, Discord says when Discord refuses the webhook or when messages wait. Saving a new URL or a successful test message sends what waits at once. Without a URL those five wait for one. Switching an event off drops what waits for it. A sign-in message that still waits is withdrawn once you have signed in, an account link message once the reward needs no link any more, and a Kick trouble message once Kick answers again (one about a 403 after half an hour without a 403). Signing out on the dashboard withdraws what waits about that account, claims excepted. A start or a new webhook without a Kick session, with mining on, sends the sign-in message; signing out on the dashboard sends nothing. Messages that wait are kept in memory only, so a restart loses them.

The webhook URL is a secret. It is stored in `data/settings.json`, never shown again (Settings shows its last 4 characters) and kept out of logs, the dashboard state and diagnostics.

### Reward cases and the daily reward

With Open cases automatically on (Settings, Idle watch and cases), the miner opens every case Kick marks as claimable after each campaign refresh, such as the daily reward. It logs `Opened case: ...`, adds the case to History and sends the reward-claimed Discord event. Opening a case cannot be undone, so each case is sent to Kick once, and a case Kick refuses with a client error is not sent again while the miner runs. A failure shows once in the log as `Could not open cases`. Kick's reply gives a rarity and a card picture but no reward name, so the reward line reads like "Rare reward".

#### Watching for cases

Besides opening cases, the miner watches for every open case that counts watch minutes, only for the minutes it still needs, and then goes back to idle watching. The main block lists them under Daily case (or Cases when no daily case needs time).

- A daily case counts every day, and so does Kick's featured case (a seasonal crate such as the Christmas Reward Case).
- Kick's web code names no condition type, so another case cannot be told from other kinds. It is listed, but counts only after its progress has risen while a viewer was running. Such a case never starts counting while nothing else is watched.
- A seasonal crate opens once per daily window (Kick's `window`), not once per event.
- A case that stays flat for 45 minutes (`CASE_STALL`, 2700 s) while the daily fallback watches puts that channel on a 10-minute cooldown, and the fallback tries another channel. The 45 minutes are our guess: Kick's update steps for case progress are not measured. A plain daily case is never paused; any other case, an event crate included, that is flat for a second period stops counting until it rises again or its next period starts. During mining or a ranked idle watch a flat daily or featured case only logs `<case> has not moved for 45 min on <channel>` once.
- The log shows Kick's update steps: `<case> progress <old> -> <new> after <n> s` (the first two changes each UTC day at info level), plus `Cases: <name> <progress>/<threshold> min (<recurrence>), ...` once per UTC day, and `Case seen: <name> (<status>, <recurrence>[, featured][, event], until <period end>): <description>` for every case Kick lists, once per status and period.
- With Idle watch off the daily fallback does not run, as before.

### Idle watch

When there is nothing to mine, the miner keeps a viewer connection open on the first live channel of the ranked list in Settings, Idle watch and cases (up to 50 channels), then of your other followed channels. Each refresh looks up at most 10 channels, the one being watched included: the top five ranked channels every time, then a window of 3 over the rest of the ranked list and a window of 2 over the unranked follows, each moving on at every refresh. Slots one side cannot fill go to the other, so with no ranked channels each refresh asks 10 new follows. With a running idle watch at rank i, only the channels above it are looked up. When Kick's follow list says a channel is offline, it is skipped without a lookup (only if the reply carries such a flag; not confirmed). This way watch time can still count toward the daily reward and the watch streak.

Unranked follows are ordered by channel points: channels whose balance rose during a watch first (earning), then channels not read yet (unknown), then channels whose balance stayed flat after 15 minutes of watching (flat), each group by name. A flat channel is never excluded, and the badge on the ranked rows lets you re-rank it. The balance is read from `kick.com/api/v2/channels/<channel>/points` once per refresh for the channel being watched, and logged as `Channel points on <channel>: <n> (+<gain> this watch)` at the first reading and then every 30 minutes. After 3 failed reads in a row (or a reply the miner cannot read) the reads stop for an hour. The reply shape of the balance route and whether the viewer connection earns points at all are not confirmed against real Kick; the log line `Points reply fields:` lists the key names of the first reply. The balance shows on Main and on the followed rows only once it has been read.

If a case still needs watch time and nothing on the list or among your follows is live, the miner watches a live channel from a campaign's category until the minutes are met, see [Reward cases](#reward-cases-and-the-daily-reward). Main shows "<case>: N min left" with the name of the case that needs the most minutes. A campaign that becomes watchable takes over at the next refresh, within 5 minutes. When Kick refuses a lookup (403 or 429), the lookups of that refresh end and a running idle watch stays on its channel. While nothing is mined, Watching meanwhile on Main names the channel of the idle watch.

### Diagnostics

Download diagnostics in Help, Problems and updates gives a JSON file (`/api/diagnostics`, needs the dashboard login) with the version, Python and platform, a fixed set of settings, the miner state and the last 200 log lines. Session tokens, `Bearer` values, cookie and `Authorization` headers, Discord webhook URLs, Kick ids and long key-like strings are replaced with `[redacted]`. Settings outside the fixed set are never exported.
