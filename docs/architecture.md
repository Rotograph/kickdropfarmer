# KickDropFarmer architecture

For a developer who has to change KDM safely. Files are cited as `path` or `path:function`. Kick behaviour that has not been confirmed is marked Unverified. Project rules for tests and the dashboard are in `CONTRIBUTING.md` and are not repeated here.

## 1. Overview

One container runs one Python process, `python main.py` (`main.py` runs `src/__main__.py`). Inside it, on one asyncio loop:

- the uvicorn app (FastAPI + Socket.IO), listening on `0.0.0.0:${PORT:-8080}` (`src/__main__.py:main`);
- the `Miner` task, `Miner.run` (`src/miner.py`);
- the viewer websocket watch, an asyncio task of the Miner (`src/kick/viewer.py:ViewerWatch`).

Child processes appear only on demand:

| Process | Started by | Purpose |
|---------|------------|---------|
| Xvfb, openbox, x11vnc | `ContainerDesktop` (`src/auth/desktop.py`) | Virtual display for the sign-in window and for the fallback watch. x11vnc listens on a loopback port only. |
| Chromium, visible | `ProfileChromium` (every launch adds `PRIVACY_ARGS`: `--disable-component-update`, `--disable-background-networking`, `--disable-features=OptimizationHints`, which cut background requests to Google) | Sign-in window (`LoginFlow._run`) or the watch fallback (`src/kick/browser_watch.py:BrowserWatch`). Runs as uid 10001. |
| Chromium, headless with CDP | `ProfileChromium(capture=True)` | Reads cookies after sign-in and for session renewal (`renew_cookies`, which first seeds the stored cookies into the profile, `seed_plan`). Presents a normal Chrome user agent of the installed version (`headless_user_agent`: `--version` read once, decoded with `errors="replace"`, `Chrom(e|ium) <major>.x.y`; a failure is not cached and never fails the launch), or Chromium's own when the version cannot be read, and passes `--disable-blink-features=AutomationControlled`. No X display. |
| xdotool | `ProfileChromium.window_command` | Closes the sign-in window cleanly (EWMH `windowquit`). |

`main()` wires `Settings`, `SessionStore`, `KickHTTP`, `Miner`, `LoginFlow`, `WebAuth` and `create_app`. If the Miner task dies with an exception, `miner_done` sets `server.should_exit` so the container restarts (otherwise `/healthz` would stay green). On shutdown the Miner task is cancelled and awaited before `http.close()`; `LoginFlow.stop()` is called too.

Data files in `KDM_DATA_DIR` (default `data/`, `/app/data` in the image). Names only:

| File | Holds | Written by |
|------|-------|-----------|
| `settings.json` | every `Settings` field (`src/config.py`) | `Settings.save` (atomic temp file + `os.replace`) |
| `claims.json` | claim history | `Miner._save_claims` |
| `session.json` | Kick cookies (list of cookie dicts) | `SessionStore.save` (mode 0600) |
| `web_auth.json` | dashboard password hash and session digests | `WebAuth.save` |

Other paths: `KDM_BROWSER_DIR` (`browser/`, Chromium profile at `browser/profile`) and `KDM_LOG_DIR` (`logs/`, `miner.log` rotated at midnight, 5 files kept; `src/__main__.py`). The in-memory `LogBuffer` keeps the last 200 lines for the dashboard (`src/web/state.py`).

## 2. Miner state machine

`Miner.state` is one of `refreshing` (initial), `watching`, `idle`, `paused`, `stopped`, `needs_login`. `Miner._loop` evaluates these checks in order on every pass:

1. `paused_until` in the future (`_pause_end`): stop the watch, state `paused`, sleep until the pause ends.
2. A stale `paused_until` is cleared and saved.
3. `mining_enabled` false: stop the watch, state `stopped`, sleep until woken.
4. No session token (`sessions.present`): stop the watch, state `needs_login`, `login.request_login()`, sleep until woken.
5. Otherwise: `_refresh`, `_claim`, `_open_cases` (after a real refresh, not on a cached pass), `_select_and_watch`, then `_check_session_due`.

```
              +-------------------------------------------+
              | paused / stopped / needs_login            |
              |   (sleep until wake() or pause end)       |
              +------------------^------------------------+
                                 | checks 1-4 on every pass
 start -> refreshing --refresh--> claim --> select
              ^                              |
              |                  no target   | target
              |                  v           v
              |                idle      watching: poll every 120 s
              |            (sleep 300 s)   |  (progress, claims, still valid, stall)
              +--------------------+       | three polls, or reselect, or stall end
                                   +-------+
 AuthError -> _handle_auth -> renew cookies or clear session -> needs_login
 KickError -> idle ("Kick unavailable (N), retrying" / 403 text), sleep 300 s
```

Timing (`src/miner.py:Miner.__init__`): `refresh_every=300`, `poll_every=120`. `_poll_watch` keeps two `monotonic()` deadlines: the refresh deadline (`refresh_every` after the pick) and the next poll (`poll_every` after the last one). The loop sleeps until the next poll and ends once the refresh deadline has passed, so with the defaults a watch still does three polls (about 360 s) before the next refresh. A `wake()` ends a sleep early; a wake that is not a lost connection polls at once and restarts the poll interval, but never moves the refresh deadline. A wake that lands together with a pending lost connection is read as the drop (one flag, one event): the poll waits for its regular time.

Each poll (`_poll_watch`): return to `_loop` if mining is disabled, paused or signed out (it stops the watch); leave the loop when `_reselect` is set; `api.progress`; `_record_kick_claims`; `_claim(retry_unlinked=False)`; `on_change`; `_invalid_reason()` (returns None while the target is worth watching, otherwise "offline": not live or another `livestream_id`; "category": the campaign category is gone; "campaign": campaign no longer open, disabled, or the reward done or claimed); then the stall check (section 4).

Lost connection: the websocket path passes `on_lost=Miner._watch_lost` to `ViewerWatch`, which calls it once per dropped connection (the browser fallback gets none). `_watch_lost` sets `_lost` and wakes the poll loop's sleep only while the loop is polling and only when called from the watch task (a late callback of a stopped watch is ignored); other sleeps (Kick backoff, idle, pause) are never shortened. A lost wake before poll time runs `_invalid_reason()` only, at most once per `LIVENESS_EVERY` (12 s, counted from the last check or poll), and never counts as a poll. A drop inside that window keeps `_lost` set and the loop sleeps until `min(next poll, last check + LIVENESS_EVERY)`, then checks once. When the reason is not None, `_leave` logs it ("<slug> went offline, picking the next channel", "<slug> changed category, picking the next channel" or "<slug>: <reward> is done or no longer available, picking again", the last also after every finished tier; the regular poll uses the same lines), the watch stops and the pass returns, so the next pass picks again. A live answer keeps the watch. A `KickError` on this check (not `AuthError`, which reaches `_handle_auth`) is logged with `kick_answer` ("Liveness check failed: HTTP 503") and ignored: the regular poll asks again within `poll_every`, and no idle state or backoff starts. When Kick leaves the socket open after a stream ends, only that regular poll notices.

Wake and reselect:
- `wake()` sets the event. It is called by `_persist` (any settings change, through `Miner._change`; `Settings.save` and the dashboard password file write through `config.write_json`), `reload`, `logout` and `_accept` (new cookies).
- `_reselect` is set by `set_enabled`, `set_preferred`, `set_mining`, `set_blocked`, `set_ignored` and `reload`. The poll loop returns, the next pass refreshes and picks again. If the pick equals the running watch (`_same_watch`: campaign, reward, channel slug and `livestream_id`), the watch and its stall window are kept.
- `_persist` also sets `_cache_ok`: the woken pass then skips `_refresh` (no `campaigns()` call) only when the campaigns come from a successful refresh that began under `RELOAD_EVERY` ago with the same session token (`_fresh`). It still claims, without retrying unlinked rewards (`_claim(retry_unlinked=False)`), and reselects. The timed refresh and `reload()` always ask Kick.
- After a `KickError` the loop waits `refresh_every` (`_kick_backoff`). Settings changes do not shorten that wait (no new Kick request); `reload()`, a new session, stop and pause end it.
- `reload()` returns the seconds to wait when the last refresh began under `RELOAD_EVERY` (30 s) ago; the API turns that into 429 with `retry_after`.
- Start, stop and pause go through `_set_run`/`pause`, which save settings and roll the in-memory values back if the save raises.
- A pause survives restarts (`paused_until` in `settings.json`). `Settings._clean_pause` drops values without an offset or more than 7 days ahead (`MAX_PAUSE`).

Errors in the pass:
- `AuthError` (HTTP 401 on an authenticated request) goes to `_handle_auth(used)`: stop the watch; if the token changed since the failing request, do nothing; otherwise `renew_cookies(seed=<stored cookies>)` (headless Chromium on the profile: when the seed's kick.com cookies hold a `session_token`, the profile's cookies are read and `seed_plan` lists every profile `session_token` on a kick.com domain whose decoded value differs from the seed's (host-only `kick.com` and `.kick.com` forms alike): the stored session always wins. Those are deleted in their own `Storage.setCookies` call (same name, domain as reported and path, empty value, `expires` 1), then the seed's `session_token` is set in a call of its own (a failure fails the renewal), then the seed's other cookies in a third call, whose failure only logs the exception type, because one refused cookie fails a whole batch. `Storage.clearCookies` is never used, so the profile's `cf_*` and other cookies stay. `seed_cookies` leaves out `cf_`, `_cf` and `__cf` cookies and every cookie `chromium_refuses` (`src/auth/session.py`: a control character (below 0x20, tab included, or 0x7f) in name or value, `;` in name or value, `=` in the name or, with an empty name, in the value, name plus value over 4096 UTF-8 bytes, a non-empty path that does not start with `/`, `__Secure-` without `secure`, `__Host-` without `secure`, with a leading-dot domain or a path other than `/`, `__Http-` and `__Host-Http-` without `secure` and `httpOnly`, prefixes compared ignoring case), and `sameSite: None` without `secure`; checked against Chromium 158. Then the profile's cookies are read once more (the snapshot), kick.com is opened, 8 s settle, cookies read back and returned as a `Renewed` list whose `before` holds the snapshot), then `_accept`. Because of the seed a pasted or helper-uploaded session renews too. On any renewal failure the session is cleared (unless a newer one arrived), which leads to `needs_login`. Only the exception type is logged.
- `KickError` sets `idle` with a reason and sleeps 300 s. The watch task is not stopped. A 403 gets its own text and does not touch the session.
- `_refresh_followed` swallows `KickError` (including `AuthError`) so an optional endpoint never starts a renewal; the last good `followed` set stays.

Daily session check (`_check_session_due`, `_check_session`, `Settings.session_check`, on by default, switch in Settings, `POST /api/settings/session-check`): after a pass that got through, once a day (`SESSION_CHECK_EVERY`, 86400 s, first one after start), never while the switch is off or mining is stopped, paused or signed out, and not while the fallback browser holds the profile, the Miner renews from the stored cookies the same way. An unchanged token is saved as is; a changed one goes through `_accept` (verify, roll back). Any exception logs the type, keeps the session and never calls `_handle_auth` or `sessions.clear()`; a sign-out or paste during the check wins. It logs `Session check: expiry <old> -> <new>` (dates only), or `Session check: kick.com did not refresh any cookie (page may not have loaded); expiry <date>` when the read-back holds the same cookies (keyed by name, domain and path) with the same value and expiry (whole seconds) as the snapshot taken after the seed and before kick.com opened (`_same_cookies` on `Renewed.before`; a renewal that returns a plain list, such as a test fake, never shows this line); `session_expires` reads the `session_token` cookie's `expires`, which a pasted token lacks. On each good refresh `_warn_expiry` sends the `signed_out` Discord event when the expiry is within 3 days (`EXPIRY_WARN`). The snapshot carries `session.expires`, `session.checked` and `session.check`.

Unverified: what Kick returns for an expired or revoked token (401 or 403), whether a signed-in browser loading kick.com extends the cookie, and the daily check itself (the `Session check:` log line shows the result).

## 3. Campaign selection

`src/selection.py:pick_target`, called from `Miner._select_and_watch`.

Eligibility (`eligible`): `Campaign.is_open` (status `active` and at least one unclaimed reward), id not in `disabled_campaigns`, `category_id` known, `starts_at` unset or not in the future (Kick calls upcoming campaigns active), `ends_at` unset or in the future, and a next reward exists (`next_reward`: first reward neither claimed nor done). With `unlisted == "skip"` and a non-empty `game_order`, campaigns of games outside the list are dropped. An empty list never blocks anything.

Order (sort key in `eligible`): campaigns whose next wanted reward can still finish (`can_finish`: now, or the start time if later, plus the reward's remaining minutes is not after `ends_at` plus `FINISH_GRACE`, 5 minutes; no end time or no next reward counts as yes) before those that cannot, then game rank in `game_order` (unlisted games after the list), then starred (`preferred_campaigns`) first, then campaigns with an end time before those without, then `ends_at` ascending. `Miner.queue()` returns this order for the dashboard. `_select_and_watch` logs "Watching <slug> for <campaign>" when a watch starts on a new target, with " (your pick)" when the slug is the campaign's override or " (followed)" when it is in `Miner.followed`. Follow preference (`pick_target`): when the first target found is on a channel that is neither followed nor the campaign's override, and its campaign is not starred, it is held as a fallback; the following campaigns with the same `can_finish` value are then scanned with only their followed candidates and their override (no skip reasons written for them). The first live followed or picked channel wins, and the passed-over campaign gets a skip reason; otherwise the fallback is returned. A 403 or 429 during the scan returns the fallback when nothing is watched, and raises while a watch runs (`current` is set from `_select_and_watch`, so `_loop` keeps that watch). Category searches are cached per `pick_target` call. With an empty `followed` set there is no scan.

Channels within a campaign: `campaign.channels` if Kick lists any, otherwise `api.live_in_category(category_id)` (24 live channels by viewer count, `KickAPI.live_in_category`). `candidate_order` sorts the candidates: the campaign's channel override first (`Settings.channel_overrides`, campaign id to slug; used only when `override_usable`: the campaign has no channel list or lists the slug, and the slug is not blocked), then followed channels (`Miner.followed`, first page of `kick.com/api/v2/channels/followed`) among the candidates, then, for a campaign without its own channel list, up to `FOLLOWED_EXTRA` (10) followed channels outside the category results (alphabetical, not blocked or cooling; follows past the 10th are not tried), then the rest. Stacking (`candidate_order(stack=...)`): `pick_target` counts, per lower-case slug, the other campaigns in the eligible order with the same `category_id` and the same `can_finish` value whose own channel list holds it (category-wide campaigns are left out: they count for every channel of the game). Inside the followed group and the rest, a slug with a higher count goes first (stable sort, so the viewer order holds among equals). A campaign without its own list also gets up to `STACK_EXTRA` (3) counted slugs outside the category results (not followed, blocked or cooling; highest count, then name; a current extra keeps its slot; slugs past the third are never tried) in the rest group; they are optional lookups like the followed extras. Kick's drops FAQ: "if a single streamer has multiple campaigns running on their channel, you will accumulate watch time for all those campaigns simultaneously" and "Only one stream will be counted toward your progress", so one watch stays the design. `Miner._also_counts` names the other eligible campaigns of the target's game that have no list or list the slug; the Watching line gets ", may also count for <names>" and the Discord watching event a "May also count for" field. Unverified: that a listed and a category-wide campaign both gain minutes from one stream. The running watch (`pick_target(current=Miner.target)`) keeps its place across refreshes: in its own campaign its slug goes first within its group, the followed ones (it takes one of the `FOLLOWED_EXTRA` slots when it is an extra) or the rest (only while it is still in the category results), so a list re-sorted by viewers does not move the watch; the override and a live followed channel still win over a current channel you do not follow. A failed lookup of the current slug with a 403, 429, 5xx or network error (status 0), in any campaign of the pick since lookups are shared, counts as its last known `ChannelInfo`, without a cooldown and without raising, as the idle paths do; another 4xx, or offline, another category or no livestream id in a successful lookup, moves on as before. So that a channel Kick keeps failing on cannot hold the watch, the poll's `_invalid_reason()` logs `Channel check failed: <answer>` (`kick_answer`: `HTTP <status>`, `HTTP 200, not JSON` or `network error`) on a `KickError` (an `AuthError` still raises) instead of raising, and the stall checks (600 s, browser, 600 s, `failed[slug]`) end the watch. Each slug is looked up once per `pick_target` call. A 403 or 429 on a slug that is not in the campaign's own list (an extra, or an override on a campaign without a list) puts it on `failed`, ends the optional lookups of that pick and does not raise; on a listed slug it still raises. An offline override just fails the check below and the next candidate is tried. A channel is taken when `api.channel(slug)` shows it live with a `livestream_id` and the campaign category among its categories.

Cooldowns: `Miner.failed[slug]` holds the monotonic time of a failed watch; slugs inside `FAILED_COOLDOWN` (600 s) are skipped. A slug whose lookup was refused (403 or 429) is put there too before `pick_target` re-raises, so the next pass moves on to other channels; a refused category lookup stores `category:<campaign id>` instead, which `Miner.cooldowns()` leaves out of the dashboard list.

Stall detector (`StallDetector`, window 600 s): `reset` when a watch starts; `stalled(minutes, now)` resets and returns False whenever the reward's `minutes` changed, and is True once the minutes stayed the same for the window. `Reward.minutes` is `round(progress * required_units)`.

Skip reasons (`Miner.skipped`, campaign id to text, cleared on every selection; shown in the snapshot as `skip_reason`, hidden for the target campaign):
- `not in your priority list` (only when `unlisted == "skip"`),
- `no live channel`,
- `channel lookup failed` (listing or a single channel call raised `KickError`),
- `live channels on cooldown` (every candidate was cooling down and no lookup failed),
- `all live channels are blocked` (every slug from `live_in_category` is blocked; those are live by definition, so no request is made),
- `all its channels are blocked` (every slug of `campaign.channels` is blocked; not checked for being live),
- `all remaining rewards are ignored`,
- `a channel you follow is live in another campaign` / `your channel pick is live in another campaign` (the follow scan chose a later campaign; set only when a target is found),
- `Kick refused the channel search` (a category lookup answered 403 or 429; every campaign in that category is skipped while its `category:<category id>` key in `Miner.failed` cools down; the idle text says so when nothing else is left).

When no target is found the state is `idle`, with "No campaign of a game on your priority list has a live channel" if any campaign was skipped as unlisted; "Every live channel of the enabled campaigns is blocked" or "Every channel of the enabled campaigns is blocked" when every skip reason is a blocked one; "Every remaining reward is ignored" when that is the only reason; "Blocked channels and ignored rewards leave nothing to watch" when the reasons are only those two kinds; "Kick refused the channel search; the miner asks again within 10 minutes" when that is the only reason; else "No live channel for any enabled campaign", with "; Kick refused a channel search, retrying within 10 minutes" appended when one search was refused (the minutes come from `FAILED_COOLDOWN`).

## 4. Watching

Default path, websocket (`src/kick/viewer.py:ViewerWatch.run`):
1. `api.viewer_token()` (`https://websockets.kick.com/viewer/v1/token`, authenticated).
2. `ws_connect(wss://websockets.kick.com/viewer/v1/connect, params={token}, Origin: https://kick.com)` through curl_cffi.
3. `_send`: a `channel_handshake` frame and a `user_event` watch frame (`tracking.user.watch.livestream`) at once; then every 6 s alternately a handshake and a ping (`HANDSHAKE_EVERY` 12 s), and a watch frame every 60 s (`WATCH_EVERY`). `_drain` reads server frames, notes the time of the last one (`silent_for`) and logs each new frame `type` once per process (`Viewer frame from Kick: <type>`, at most 20 types, never contents). Whichever of the pair ends first ends the connection.
4. On any failure it reconnects with backoff 5 s doubling to 300 s; the backoff resets only after a connection that lasted at least `WATCH_EVERY`.

`channel_id` and `livestream_id` are sent as JSON numbers; a string id is not credited (comment in `watch_frame`, from GrubDrops). `ViewerWatch` refuses a channel without an integer `livestream_id`.

Fallback path (`src/kick/browser_watch.py:BrowserWatch`): a `ContainerDesktop` plus visible Chromium on `https://kick.com/<slug>` with `--mute-audio --autoplay-policy=no-user-gesture-required`, same profile as the sign-in. If Chromium exits it is restarted after 60 s.

Switching (`_poll_watch`): a watch that is stalled (600 s without new minutes) or whose task already ended counts as stalled. On the websocket path the Miner logs a warning (with when Kick last sent a frame, `_frame_note`) and calls `_start_watch(target, "browser")`. On the browser path the Miner logs a second warning, the channel goes into `failed` (10 minute cooldown), the watch stops and the pass ends, so the next pass picks another channel.

One-watch-path rule: `Miner._start_watch` is the only place a watch task is created, and it awaits `_stop_watch` (cancel and gather the old task) before creating the new one. It also refuses to start when mining is off, paused or signed out. `_loop` calls `_stop_watch` before paused, stopped and needs_login, and `_handle_auth` before renewing, because Chromium locks the profile (comment in `renew_cookies`). `Miner.run` stops the watch in `finally`. Nothing else creates `ViewerWatch` or `BrowserWatch`. An idle watch (below) goes through the same function: it takes a `ChannelInfo` instead of a `Target`, uses the websocket only and leaves `target` unset. What the code does not enforce: that the sign-in desktop and a fallback browser are never up together; in practice sign-in starts only when there is no session, and the Miner has no target then.

Unverified: the cadences 12 s, 60 s and the 120 s poll come from GrubDrops and Kick docs. Kick answers each ping with a `pong` frame, so `_drain` treats 60 s without a frame (`SILENCE_TIMEOUT`, counted from the first frame on that connection) as a dead socket and reconnects (`SilentConnection`, logged as "no frame from Kick for 60s"); a connection that never sent a frame is left to the stall check, because timing it out would reset the backoff and reconnect every minute; websocket watching credits drop progress and the daily reward.

Session changes: `_start_watch` records the session token of a campaign watch (`_watch_token`; the idle watch has `_idle_token`), and `_same_watch` keeps a watch only while that token is still the stored one. `_accept` asks for a new pick (`_reselect`) only when the token changed, so a re-pasted same session keeps the watch.

Kick values that would overflow selection's date arithmetic are bounded in `src/kick/models.py`: an end date past `DATE_CAP` (3000-01-01) reads as no end date, a campaign whose start is past it is dropped, `required_units` is capped at `MAX_UNITS` (10**7) and a negative one refused, and a progress that is not a finite number (or a bool) is ignored, others clamped to 0..1. `session.json` and `claims.json` are flushed and fsynced before `os.replace`, like the settings.

Idle watch (`_watch_idle`, `_idle_pick`, `_idle_wait`, `Settings.idle_watch`, `idle_channels`; the reason text comes from `idle_text`): when `_select_and_watch` finds no target and mining is on, unpaused and signed in, the Miner looks up `idle_channels` in order (all of them, at most 20), or `IDLE_LOOKUPS` (10) of the sorted followed channels when that list is empty, blocked slugs skipped. The followed window moves across passes (`_idle_next`): the next pass starts where the last one stopped, at the live or refused channel it ended on, or after the ten it tried, wrapping around, so follows past the 10th are tried too and a live idle watch is asked first again. The first live one with a livestream id gets a viewer websocket; state stays `idle` with the reason plus "; watching <slug> meanwhile", and the log gets `Nothing to mine, idle watching <slug>` when it starts or switches. A `KickError` on a lookup (AuthError included) is logged at DEBUG and skips that channel; a 403 or 429 ends the lookups of the pass, and keeps a running idle watch whose channel is still in the allowed candidates (the whole list or every followed channel minus blocked ones, not only this pass's window). There is no stall detector and no claim tied to it. `pick_target` runs first on every pass, so a watchable campaign replaces the idle watch at the next refresh; the same live channel keeps its task. `_idle_wait` sleeps `refresh_every` with the poll loop's wake rules and checks the stream when the connection drops. When the watch task ends (`_idle_ended` wakes the wait), `_idle_wait` returns, but not before `poll_every` after it began, and only once per livestream (`_idle_cut`, slug and livestream id): a viewer that dies again on the same stream waits the full `refresh_every`. `_start_watch` records the session token an idle watch starts with (`_idle_token`). A token that differs from it ends the wait too and stops the idle watch, because a running viewer keeps the old session's viewer token; the next pass starts a new one. The same comparison keeps `_select_and_watch` from reusing a running idle watch (same channel and stream, or kept after a refused lookup) once the session changed, so a renewal by the daily check, which runs after the wait, reaches the viewer at the next pass. Daily fallback (`_daily_pick`, `daily_left`): `_open_cases` also reads each challenge's `condition.threshold` and `.progress` (watch minutes, per Kick's web JS) and keeps `daily_left`, the largest `threshold - progress` above 0 over daily challenges in `in_progress` (a missing or null progress next to a valid threshold counts as 0, as in Kick's JS); None otherwise and while `open_cases` is off (switching it off clears the value at once). A failed read keeps the last value until its period ends (`ends_at`, or the end of the UTC day when it is missing or unreadable), and `Daily reward: <progress>/<threshold> min` is logged at the first reading of a period and when the 30-minute step (`progress // 30`) or the threshold changes (`_daily_pair`, reset when no daily is in progress and when the period end changes). When the idle lookups found nothing live and Kick did not refuse one, and `daily_left` is positive, `_idle_pick` calls `_daily_pick`: a running fallback (an idle channel neither listed nor followed nor blocked) is looked up once and kept while live, because the category search is sorted by viewers and would hop channels; otherwise one `live_in_category` search per pass over the categories of the known campaigns that are not disabled and whose game is not skipped (expired ones count; the mining queue's categories first, because watching can earn progress that `to_claim` would claim on a disabled campaign), rotating (`_daily_next`) to the next category when the search fails with anything but a 403 or 429 or nothing there is watchable, then channel lookups (blocked and cooling slugs skipped), at most `IDLE_LOOKUPS` per pass with the running fallback's check and each slug once. Errors never raise; a 403 or 429 puts `category:<id>` or the slug on `FAILED_COOLDOWN` and ends the pass. A refused idle lookup keeps a running fallback while `daily_left` is positive. The log gets `Nothing live on your list or follows; watching <slug> for the daily reward (<n> min left)` once per new channel, the reason ends in "for the daily reward", and no known category logs `No category to find a channel for the daily reward` once per UTC day. When `daily_left` is no longer positive the next pass finds nothing and stops the fallback. The snapshot carries `idle_channel` and `daily_left` (from `daily_minutes`: none once the period is over or while mining is stopped, paused or signed out). Unverified: that Kick credits watch time on any stream toward the daily reward and the streak, and the idle watch against real Kick.

## 5. Claims and history

Flow (`Miner._claim`, `src/selection.py:to_claim`): every reward of an `active` campaign, or of an `expired` one not in `disabled_campaigns` (Kick's grace period, docs.kick.com drops FAQ), that is `done` (progress >= 1) and not claimed. Unverified: whether Kick's progress route still reports an expired campaign's rewards as done, and what the claim route answers during and after the grace period. `KickAPI.claim` POSTs `{reward_id, campaign_id}` to `https://web.kick.com/api/v1/drops/claim`; success is `{"message": "Success"}`.

- Success: `reward.claimed = True`, `connect_url` cleared, a `source: "miner"` row is inserted at index 0.
- Failure with a `connect_url` in the JSON body, or a bare HTTP 400 on an `active` campaign that has `link_url` (on an expired campaign a bare 400 is a refusal): the campaign's `connect_url` is set, the dashboard shows "Link your account". After the first set it logs once per link. Unverified: Kick's meaning of the bare 400 (assumed "account not linked", seen on sponsor campaigns).
- Any other failure: one warning per `(campaign id, reward id)` (`_claim_warned`); poll passes skip that pair until the pass after the next refresh. On an expired campaign without a `connect_url` (a link asked while it was active keeps retrying, since the user may link within the grace period) a 4xx other than 401, 403, 429 and `CASE_RETRY` puts the pair in `_claim_final`, and it is never sent again in this process (Kick lists closed campaigns for 30 days). Any other failed claim on an expired campaign waits `EXPIRED_CLAIM_RETRY` (3600 s, our choice) in `_claim_next` before it is sent again.
- Claims run after each refresh with `retry_unlinked=True` and after each poll with `retry_unlinked=False`, which skips campaigns that already have a `connect_url` and rewards whose claim failed.
- `_refresh` keeps an old `connect_url` only while a reward is done and unclaimed, so a claim made on kick.com clears it.

Cases (`Miner._open_cases`, `KickAPI.challenges` and `claim_challenge`, `parse_challenges`): after a refresh (not on a cached pass), when `Settings.open_cases` is on (default), every challenge with status `claimable` from `GET https://web.kick.com/api/v1/gamification/challenges` is opened with `POST .../challenges/{id}/claim` (header `x-app-platform: web`, one attempt: `post_json(retry=False)`). `parse_challenges` takes a string or int id and `active_period.ends_at`; a non-empty list with nothing usable, or a `data` that is present but not a list, logs one warning per process. A reply counts as opened only with the success shape (`data.winner` an object or `data.reveal_type` a string; else `claim_challenge` returns None, logged as `unknown reply`). Each opened case is logged (`Opened case: <name> -> <CaseReward.text>`), inserted into the history with `source: "case"` and sent as a `claimed` Discord event keyed `case-<id>-<ends_at>` (text `Opened <case>: <reward text>`, fields Case, Rarity and Watch time bonus when known, a duplicate as `+N min (duplicate)`, Reward only when none of those has a value, `image` the card). `parse_challenge_reward` returns a frozen `CaseReward` (`rarity`, `image`, `bonus_minutes`, `duplicate_minutes`; `text` gives "<Rarity> reward", "a reward" or "see kick.com", plus "+N min watch time" or "duplicate, +N min watch time"). The observed reply has `data` `challenge_id`, `reveal_type`, `roulette`, `winner`; `winner` `id`, `rarity`, `card_url`, `thumbnail_url`; `roulette[]` only `id` and `item_url`. Kick sends no reward name. Rarity comes from the winner; the image is `winner.card_url` or `thumbnail_url` when https. The first success reply per process logs only its key names (`Case reply fields: data[...]; winner[...]; roulette item[...]`, at most 30 each). `(id, ends_at)` of every 2xx answer, and of every 4xx other than 401, 403, 429 and `CASE_RETRY` (408, 419, 425: try-later codes, our choice) (Kick refused that case), goes into `_cases_answered` and is never sent again in this process; a network error (status 0), a 5xx or a `CASE_RETRY` code leaves it for the next refresh. Each claim has its own `try`: a 401, 403 or 429 ends the cases of that pass and is tried again at the next refresh, any other status goes on to the next case. A failure (AuthError included) is logged once until a pass without failure and never reaches `_handle_auth`. The routes and field names come from Kick's web JavaScript; the routes and the success reply match replies from real Kick. `winner.watch_time` and `consolation` are from that JavaScript only.
- `AuthError` during a claim propagates to the loop (`KickAPI.claim` re-raises it).

History (`claims.json`, `Miner._load_claims`, `_claim_entry`): a list of dicts, newest first, capped at `CLAIM_HISTORY` = 1000. Required string fields: `at` (ISO time), `campaign`, `reward`. Optional, validated on load: `game` (str), `minutes` (int, not bool), `image` (http or https URL), `campaign_id`, `reward_id`, `source` (`miner`, `kick` or `case`). Rows that fail validation are dropped with one warning (a count); an unreadable or non-list file is ignored and the history starts empty. Unlike settings, it never stops startup. Before the first save after anything was dropped, the original is moved (`os.replace`, so an unreadable file does not block saving) to `claims.json.bad`; if `claims.json.bad` already exists, whatever it is, the file goes to `claims.json.bad.<nanoseconds>` instead, so an earlier damaged copy is never overwritten. Saves are atomic and a failed save only logs.

Kick-source rows (`_record_kick_claims`): after each refresh and poll, a reward that Kick reports claimed but the history lacks is added once with `source: "kick"` and today's time (the real date is unknown). Entries with ids match on `reward_id`; old entries without ids match on the `(campaign, reward)` name pair.

## 6. Sign-in

Three ways to get a session; all end in `Miner.accept_cookies` under `_cookie_lock`.

noVNC desktop (`src/auth/desktop.py:LoginFlow`): states `idle`, `starting`, `sign_in`, `verifying`, `error`. The Miner calls `request_login()` when there is no session. `_run`:
1. `ContainerDesktop` starts Xvfb (`-nolisten tcp`, display number through `-displayfd`), openbox and `x11vnc -localhost -nopw` on a free loopback port, then checks the RFB greeting.
2. Visible Chromium opens `https://kick.com/` on the profile; the state is `sign_in`. Waiting for Chromium to exit is bounded at 900 s; a timeout is the error `LOGIN_TIMEOUT`.
3. The dashboard's Finish button calls `LoginFlow.finish`, which closes the window through xdotool so Chromium exits normally and flushes cookies. A non-zero exit is `BROWSER_START`.
4. State `verifying`: a headless Chromium with a loopback CDP port reads `Storage.getCookies`. No `session_token` cookie means `LOGIN_MISSING`.
5. `on_cookies` (`Miner.accept_cookies`) saves the cookies and checks them with one `api.progress([])` call. If that raises, the previous cookies are restored (or cleared) and the exception propagates. Success calls `wake()`.

Errors are `SessionError` codes. `src/web/app.py:failure` maps `BROWSER_STATE` to HTTP 409 and the rest to 503 `session_<code lower>`. Retry works only while `_needed` is set and the state is `idle` or `error`.

Pasted token (`POST /api/session/token`, `src/web/app.py:paste_token`): requires a dashboard password (`need_password`); raw length at most 2048; URL-decoded; must fully match `[0-9]+\|[A-Za-z0-9]+` and be at most 512 characters (this also keeps CR/LF out of the Authorization header). It becomes a single `session_token` cookie for `.kick.com`, checked by `accept_cookies`. `AuthError` gives 400 `session_token_rejected`, other `KickError` 503 `kick_unavailable`, a bad format 400 `session_token_invalid`. On success `login.cancel()` ends any open sign-in desktop.

Desktop helper (`POST /api/session/helper`, `POST /api/session/helper/upload`, `scripts/login_helper.py`): the dashboard route (password required) makes a one-time code of 8 characters (`XXXX-XXXX`), keeps its sha256 and a 1200 s expiry (`HELPER_LIFE`, longer than the script's 15 minute wait) in memory and replaces any older code. The script runs on the user's PC: it first checks that the dashboard answers `GET /api/auth/status` (public) and stops with a message if not, then starts Chrome, Chromium or Edge (on PATH as `chrome`, `google-chrome`, `google-chrome-stable`, `chromium`, `chromium-browser`, `msedge`, `microsoft-edge` or `microsoft-edge-stable`, else the usual Windows and macOS install paths) on a temporary profile with a loopback debugging port, polls `Storage.getCookies` until a kick.com `session_token` exists, and POSTs the kick.com cookies with the code. The upload route is in `AuthMiddleware.PUBLIC` (the code is its credential; Host, Origin and `X-KDM-Request` checks apply, and the limiter with the same limits in its own bucket, `WebAuth.helper_attempts`; the limiter is a route dependency, so it runs after JSON decoding (a body that is not JSON gets 422 without counting) and before the body model and the code check). An unreachable dashboard (`aiohttp.ClientError`, `TimeoutError`) ends the script with `Could not reach the dashboard at <server>`. On `helper_code_invalid` the script asks for a new code and uploads the same in-memory cookies again; on `kick_unavailable` (503) it waits for Enter and uploads them again with the same code; three uploads at most per sign-in, both kinds counted; the cookies are never written to disk. When it cannot remove the temporary profile it prints the path and says the folder holds a Kick session. The route consumes a matching code before anything else, validates each cookie (kick.com domains only, bounded sizes, `chromium_refuses` shapes refused with 422, `session_token` format), then calls `accept_cookies` and `login.cancel()`. When `accept_cookies` fails with a Kick error other than 401 (503 `kick_unavailable`), the code is put back with its original expiry unless a new code was issued since this upload began (a counter of issued codes, so a newer code wins whether it was used or not). Cookie values never appear in responses.

Session store (`src/auth/session.py`): `session_token()` picks the cookie named `session_token` for `kick.com` or `www.kick.com` and URL-decodes it (browsers keep `id|token` percent-encoded; Kick's Bearer needs it decoded). `load()` accepts the file only if it is a list of dicts containing such a cookie. `save()` writes a temp file with mode 0600, then `os.replace`. `clear()` deletes the file. Logout (`Miner.logout`) clears the store and wakes the loop.

Isolation rules (all in `src/auth/desktop.py` unless noted):
- `BrowserIsolation` needs POSIX, root, and a `kdm-browser` account with non-zero uid and gid; otherwise `BROWSER_UNAVAILABLE`/`BROWSER_ISOLATION`. Every child process (Xvfb, openbox, x11vnc, Chromium, xdotool) is started with that uid and gid, empty supplementary groups, and a new session.
- `protect(DATA_DIR, LOG_DIR)` runs `chmod 0700` and refuses (`BROWSER_ISOLATION`) if group or other bits remain or the owner is the browser uid. This runs before any desktop starts, so a mount that ignores chmod blocks sign-in.
- `own()` opens directories with `O_NOFOLLOW` and `fchown`s by fd, so root does not follow a symlink planted by the browser uid. `prepare_profile` prepares `browser/profile` and its `tmp` this way.
- The browser environment is filtered to `PATH`, `TZ`, `LANG`, `LC_*`; display runtime dirs are private temp dirs.
- CDP and VNC stay on `127.0.0.1`. `src/auth/session.py:cdp_command` rejects a debugger URL that is not `ws://127.0.0.1:<port>` without credentials (`BROWSER_OWNER`), and `ProfileChromium.require_owner` checks that the process info lists our Chromium pid as the browser.
- `stop_process` refuses pid <= 1 (see section 10) and signals the process group, TERM then KILL.
- VNC bridge (`src/web/app.py`, `WS /api/session/vnc`): closes with 1008 unless a dashboard password exists, the Origin equals the expected origin, `Sec-Fetch-Site` is not `cross-site`, the session is valid, fewer than `MAX_VIEWERS` (4) are connected, and `login.state == "sign_in"`. It connects to `127.0.0.1:<login.desktop.port>`, forwards bytes both ways (input messages at most 65536 bytes) and re-checks auth, attempt number and state every 0.25 s, so it ends when the password changes, the session expires or the attempt ends.
- noVNC static files are mounted at `/static/novnc` from `/usr/share/novnc` when that folder exists.

## 7. Dashboard

Dashboard password (`src/web/auth.py`): optional. With no password every request is allowed (`WebAuth.allowed`), but the sign-in routes and the VNC bridge still refuse (`password_required`). The hash is scrypt (n=2^15, r=8, p=3) stored in `web_auth.json` with `version: 1`; a damaged file stops startup instead of disabling protection. Sessions are random tokens in the cookie `kdm_session` (HttpOnly, SameSite=Strict, `Secure` when the public origin or request scheme is https); only SHA-256 digests with expiry are stored, 30 days, at most 128. "Remember me" sets a cookie max-age; otherwise it is a browser-session cookie. Enabling signs only the caller in; changing the password drops all other sessions; disabling clears the hash and disconnects sockets.

Login limiter (`WebAuth.limit`): 5 attempts per client IP and 30 overall per 60 s, applied to `/api/auth/login` and `/api/auth/settings`, and in a separate bucket to the helper upload; answers 429 `rate_limited`. Known and kept: a flood also refuses the right password.

Request checks (`AuthMiddleware.__call__`, in order, over HTTP and websocket):
1. Host guard: unless the path is `/healthz`, `DashboardOrigin.host_allowed` must pass or the answer is 400 `forbidden`. Allowed: IP literals, `localhost` and, when `PUBLIC_BASE_URL` is set, exactly that host and port (default port may be implicit). `PUBLIC_BASE_URL` is parsed strictly in `DashboardOrigin._parse`; an invalid value raises at startup.
2. CSRF: for non-safe methods and for websocket/Socket.IO, 403 `forbidden` if an `Origin` header differs from the expected origin (`PUBLIC_BASE_URL`, else scheme plus Host), if `Sec-Fetch-Site` is `cross-site`, or, for non-socket mutations, if `X-KDM-Request: 1` is missing. A missing `Origin` passes this step but still needs the header.
3. Login: paths outside `PUBLIC` need a valid session: `/` redirects to `/login` (303), everything else gets 401 `authentication_required`.
4. Body limit for mutations under `/api/auth/` (16384 bytes) and `/api/session/` (65536): 413 `invalid_request`.

Public paths (`AuthMiddleware.PUBLIC`): `/login`, `/healthz`, `/status.json`, `/api/auth/status`, `/api/auth/login`, `/static/auth.js`, `/static/styles.css`, `/static/favicon.svg`. All other static files, including `app.js`, `login.js`, vendor and noVNC, need a session. `/status.json` (`src/web/diagnostics.py:public_status`) holds only state flags and times: `state`, `mining_enabled`, `paused`, `signed_in`, `last_refresh`, `last_claim_at`, `version`, `uptime_seconds`. The Host check still applies to it.

Response headers (`private_send`): outside `/static/`: `Cache-Control: no-store`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, `X-Content-Type-Options: nosniff` and the CSP `default-src 'self'; img-src 'self' https: data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'`. Under `/static/`: `Cache-Control: no-cache`, nosniff, DENY and `frame-ancestors 'none'` only (a full CSP on module files would break noVNC). The 422 handler returns `invalid_request` without echoing the input (it could be a password).

Main routes (`src/web/app.py` and `AuthAPI.__init__` in `src/web/auth.py`; the settings, Discord and helper routes are in `src/web/app.py`):

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/` | `web/index.html` with `__APP_VERSION__` replaced |
| GET | `/login` | `web/login.html`; redirects to `/` when already allowed |
| GET | `/healthz` | liveness, `{"status": "ok"}` |
| GET | `/status.json` | public monitoring flags |
| GET | `/api/auth/status` | `enabled`, `authenticated`, UI text |
| POST | `/api/auth/login` | password login, sets `kdm_session` |
| POST | `/api/auth/logout` | drops this session |
| POST | `/api/auth/settings` | action `enable`, `change` or `disable` (8 to 1024 characters) |
| GET | `/api/state` | the snapshot |
| GET | `/api/history` | `{"claims": [...]}` |
| GET | `/api/diagnostics` | redacted JSON download |
| POST | `/api/logs/clear` | empty the server log buffer |
| POST | `/api/miner/start` | `mining_enabled = true`, cancels a pause |
| POST | `/api/miner/stop` | `mining_enabled = false`, cancels a pause |
| POST | `/api/miner/pause` | body `{until}`: ISO time with offset, in the future, at most 7 days; 409 `mining_stopped` when stopped |
| POST | `/api/campaigns/reload` | refresh now; 429 with `retry_after` under 30 s |
| POST | `/api/settings/mining` | `{game_order, unlisted}`; at most 200 games, unique integer ids |
| POST | `/api/campaigns/{campaign_id}` | `{enabled}` and/or `{preferred}`; 404 `unknown_campaign` |
| POST | `/api/session/finish` | finish the sign-in window (password required) |
| POST | `/api/session/token` | paste a session token (password required) |
| POST | `/api/session/retry` | restart a failed sign-in (password required) |
| POST | `/api/session/logout` | clear the Kick session |
| WS | `/api/session/vnc` | VNC bridge to the sign-in desktop |
| WS | `/socket.io` | Socket.IO |
| GET | `/static/...`, `/static/novnc/...` | frontend files, noVNC |

Socket.IO (`AuthSocketServer`, `create_app`): `cors_allowed_origins=[]`. `connect` is refused unless `register` accepts the session cookie, then sends `state` to that client. The server emits one event, `state`, to everyone; `changed()` arms a 0.5 s timer so bursts collapse into one emit. Before every emit `prune()` disconnects sockets whose session is gone, and a timer disconnects a socket when its session expires. The server defines no client-to-server events; the client only listens (`socket.on('state')`, `connect`, `disconnect` in `web/static/app.js`).

Snapshot (`src/web/state.py:snapshot`, also `GET /api/state`) top-level keys: `miner` (`state`, `reason`, `path`, `last_refresh`, `mining_enabled`, `game_order`, `unlisted`, `paused_until`), `target` (null or channel, title, viewers, `thumbnail` (the category list's `LiveChannel.thumbnail`, else `Miner.thumbnail` from the livestream route, read once per watch, else none: the channel API's stream.kick.com link answers 403 and is blocked by Chrome, so it is not used for rows, the hero or the Discord image), `followed`, campaign, reward, minutes, `no_progress_seconds`, `stall_window`, ...), `channels` (up to 24 `LiveChannel` rows of `Miner.channels`: `slug`, `viewers`, `title`, `live` (true, false, or null when not looked up), plus `watching`, `followed`, `blocked`, `cooling`, `override`), `channels_at` (time of the last pick that refreshed them), `channel_mode` (`auto` when no override is set or nothing is watched; `pick` when the override is the watched channel; `unused` when an override is set but another channel is watched, for example because it is offline, blocked, off the list or on cooldown), `queue` (up to 10 rows from `Miner.queue()`: `id`, `name`, `game`, `reward`, `minutes`, `required`, `can_finish`, `watching`), `last_claim` (`reward`, `campaign`, `at` or null), `version`, `cooldowns`, `claims_count`, `claims_latest`, `campaigns` (per campaign: ids, game, status, times, `enabled`, `preferred`, `connect_url`, `link_url`, `organization`, `finish`, `can_finish`, `will_finish`, `skip_reason`, `channel_override`, `override_usable`, `rewards`), `followed` (`loaded`, `count`), `login` (`state`, `error`, `attempt`), `logs`. The snapshot never carries the token or cookies; `/api/diagnostics` redacts log lines and replaces the live token with `[redacted]`, and exports only the allowlisted `SETTINGS_KEYS`.

## 8. Frontend

Files: `web/index.html` (dashboard), `web/login.html` (password page), `web/static/app.js` (pages, rendering), `auth.js` (password UI, the `fetch` wrapper), `login.js` (Kick sign-in panel and noVNC client), `styles.css`, `vendor/` (Socket.IO client). `index.html` and `login.html` carry `__APP_VERSION__`, replaced at request time for cache busting.

Pages and hash routes (`PAGES` in `app.js`): `#main`, `#inventory`, `#history`, `#settings`, `#help`. `#dashboard` maps to `main`; an unknown hash is ignored. `showPage` loads history when History opens.

Data flow: `GET /api/state` once, then `state` events from Socket.IO call `render`. A 60 s interval re-renders so relative times stay current.

The `fetch` wrapper in `auth.js` adds `X-KDM-Request: 1` to every same-origin non-GET request and redirects to `/login` on a 401 outside `/api/auth/`. A new mutating call must go through `fetch` in a page that loads `auth.js`, or the middleware answers 403.

Strict CSP consequences (`default-src 'self'`, no `script-src` exception):
- no inline scripts, inline event handlers or `javascript:` URLs; new code goes into a file under `web/static/` that is loaded with `<script src>`. A new static file other than the three public ones needs a login, which is correct for dashboard code;
- DOM is built with `el(tag, text, attrs)`, which uses `textContent` and `setAttribute`, never `innerHTML`; Kick strings are untrusted;
- `safeUrl(value)` accepts only absolute `http:` or `https:` URLs for links and images; images load from Kick's CDN under `img-src https:`;
- connections stay same-origin (`connect-src` falls back to `default-src`).

localStorage (per viewer, wrapped in try/catch, values checked on read; `stored`/`remember` in `app.js`):

| Key | Value | Allowlist on read |
|-----|-------|-------------------|
| `kdm.inventory` | `{statuses, flags}` | statuses in `active`, `upcoming`, `finished`, `expired`; flags in `starred`, `link` |
| `kdm.history` | `{game, since}` | `game` is a string cut to 100 characters; `since` matches `YYYY-MM-DD` |
| `kdm.log` | `{level}` | one of `all`, `info`, `warn`, `error` |

## 9. Docker and deployment

Image (`Dockerfile`): `python:3.13-alpine`; apk installs chromium, xvfb, openbox, x11vnc, xdotool and tzdata; noVNC is copied from an `alpine:3` stage into `/usr/share/novnc`. Account `kdm-browser` has uid and gid 10001 (no login shell). The app itself runs as root (no `USER`), by design: `BrowserIsolation` requires root and drops the children to 10001. `/app/data`, `/app/logs`, `/app/browser` are mode 0700, and `/app/browser` is owned by 10001. `pip install .` then pip is removed. `CMD ["python", "main.py"]`, `EXPOSE 8080`.

Healthcheck: exec form, `urllib.request.urlopen('http://localhost:8080/healthz', timeout=2)`; interval 30 s, timeout 3 s, start period 15 s, 3 retries. The port is hardcoded to 8080, so changing `PORT` needs a healthcheck change.

Environment names: `PORT` (default 8080), `KDM_DATA_DIR`, `KDM_BROWSER_DIR`, `KDM_LOG_DIR` (set in the image), `PUBLIC_BASE_URL` (Host guard and expected Origin), `TZ`, plus `PYTHONUNBUFFERED`, `PYTHONDONTWRITEBYTECODE`.

Volumes: `data/`, `browser/`, `logs/` bind-mounted to `/app/data`, `/app/browser`, `/app/logs`. `docker-compose.yml`: `init: true`, fixed `hostname` (the Chromium profile lock records it), `stop_grace_period: 30s`, `shm_size: 256m`, port `8080:8080`, `restart: unless-stopped`.

Deployment: `docker compose up -d --build` with `docker-compose.yml`; update with `git pull && docker compose up -d --build`.

## 10. Design decisions

- curl_cffi with `impersonate="chrome"` for all Kick HTTP and websocket traffic (`KickHTTP`, `ViewerWatch`). `requests` and `urllib` are not used (the probe script and the healthcheck excepted). `X-Client-Token` is a constant from GrubDrops and may change; a 403 from the viewer token endpoint is the sign.
- `KickHTTP._request` retries 429 and 5xx up to 3 attempts with 1 s and 2 s waits (`retry=False` sends once; used for the case claim). A 401 on an authenticated call raises `AuthError` at once. Network errors (`RequestException`) count as a failed attempt; anything else propagates as a bug.
- 403 is not session expiry. It becomes `KickError` without a retry, `pick_target` re-raises 403 and 429 on the category search and on the campaign's own channels at once instead of trying every channel (an optional followed or override lookup only ends the optional lookups), and the Miner goes `idle` with a text and keeps the session. Only 401 starts a renewal (`Miner._loop`, `_handle_auth`); a 401 within `refresh_every` of the last good renewal does not renew again, it waits for the next refresh and keeps the session. After `AUTH_STREAK_MAX` (3) such 401s in a row the session is cleared (state `needs_login`, one Discord `signed_out` notice); the count resets when the claim step succeeds.
- `KickError` messages hold only the status. The body is kept in `.body` for `connect_url` parsing and never logged. Session errors log only the exception type.
- The `kill(-1)` hazard: a Mock pid converts to 1, and `os.killpg(1, SIGKILL)` would signal every process of the user. `stop_process` refuses pid <= 1, and `tests/conftest.py` fakes `os.killpg` for every test. Do not remove either.
- Process cleanup runs shielded (`finish_cleanup`), draining under repeated cancellation, so a cancelled sign-in does not leave Xvfb or Chromium behind.
- Settings and history differ on damage: a damaged `settings.json` stops startup (`Settings.load`) so choices are not silently reset; invalid single fields are reset with a warning naming only the field: a non-bool `mining_enabled` becomes false (stopped, never an accidental start), a non-list `disabled_campaigns` or `preferred_campaigns` becomes `[]`, and a list with non-string items keeps its string items. A damaged `claims.json` is ignored.
- Settings changes are applied in memory first and rolled back if the save raises, so memory and file stay equal (`_set_listed`, `set_mining`, `_set_run`, `pause`).
- Optional Kick calls never touch the session: cases (`_open_cases`), idle lookups and the followed list log and carry on on any `KickError`, `AuthError` included.
- Cookie changes are serialised with `_cookie_lock`; a sign-out or paste during a renewal wins over the renewal's cookies; a rejected paste restores the previous session (`_accept`).
- Kick fields may be missing: parsers in `src/kick/models.py` are tolerant, and `scripts/check_kick_api.py` must be updated with any parser change.
- Kick constants carry a source comment (GrubDrops `wswatch.go`, or Kick docs). Two backoff values in `viewer.py` are marked "our choice".
- Reward progress: Kick keeps one watch-time counter per campaign, so `finish_info` uses the longest remaining reward, not the sum (`src/web/state.py`).
- Followed channels are optional: only the first page is read (cursor parameter unknown, marked `Limit:` in `KickAPI.followed`).
- The Host guard and Origin check use the configured `PUBLIC_BASE_URL`, not forwarded headers or client IPs (`src/web/origin.py`).
- `/healthz` skips the Host check (`AuthMiddleware.__call__`); so a liveness probe works whatever Host it sends.
