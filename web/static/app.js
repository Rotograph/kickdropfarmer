// Kick-provided text only ever reaches the DOM through textContent or a checked attribute.
const $ = id => document.getElementById(id);
// A websocket first saves the polling start; only tryAllTransports falls back to polling when it is refused.
const socket = io({ transports: ['websocket', 'polling'], tryAllTransports: true });
const loginPanel = new LoginPanel();
const SVG_NS = 'http://www.w3.org/2000/svg';
const ICONS = {
    star: 'M12 2.8l2.8 5.9 6.4.8-4.7 4.4 1.2 6.4L12 17.2l-5.7 3.1 1.2-6.4-4.7-4.4 6.4-.8z',
    ext: 'M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5',
    clock: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 7v5l3 2',
    up: 'M6 15l6-6 6 6',
    down: 'M6 9l6 6 6-6',
    close: 'M6 6l12 12M18 6L6 18',
};
// Status marks, 14 x 14. Only the tone 'live' is green: minutes are being earned at this moment.
const MARKS = {
    play: 'M2 1 L13 7 L2 13Z',
    pause: 'M2 1h3.5v12H2zM8.5 1H12v12H8.5z',
    stop: 'M2 2h10v10H2z',
    warning: 'M7 .5 L14 13.5 H0Z M6.2 5 v4.2 h1.6 V5Z M6.2 10.3 v1.7 h1.6 v-1.7Z',
    cross: 'M2.6 1 L7 5.4 L11.4 1 L13 2.6 L8.6 7 L13 11.4 L11.4 13 L7 8.6 L2.6 13 L1 11.4 L5.4 7 L1 2.6Z',
    check: 'M5.2 12.2 L.6 7.6 L2.2 6 L5.2 9 L11.8 2.2 L13.4 3.8Z',
    ring: 'M7 1a6 6 0 1 0 0 12a6 6 0 1 0 0-12Zm0 1.7a4.3 4.3 0 1 1 0 8.6a4.3 4.3 0 1 1 0-8.6Z',
};
// The mark of each verdict kind.
const STATE_MARK = {
    earning: 'play', claim: 'play', late: 'warning', stall: 'warning', ended: 'warning', error: 'warning', paused: 'pause', stopped: 'stop',
    idle: 'ring', checking: 'ring', reconnecting: 'ring', login: 'cross', offline: 'cross',
};
const PAGES = ['main', 'inventory', 'history', 'settings', 'help'];
const shown = {};
const drawnFrom = {};  // section id -> the state it was last drawn from while its page was visible
let current = null;
let page = null;
const FLAG_KEYS = ['starred', 'finish'];
const chips = new Set();  // groups pressed in Inventory; none pressed shows every group
const flags = new Set();  // 'starred' and 'finish' (Can finish)
let search = '';
const channelDrafts = new Map();  // campaign id -> text typed in its Channel box, kept across re-renders
const openRows = new Set();  // Inventory rows that are open: a campaign id, or 'sp:' and the sponsor for a row of several
let endedOpen = null;  // the Ended group; null until the owner opens or closes it, then a chip or a search decides
let skipOpen = false;  // survives card rebuilds, so the skip list stays open while the user reads it
let detailsOpen = false;  // same for "Channel details and actions"
let previewOpen = false;  // not stored: every visit starts without the Kick player
let previewSlug = '';  // the watched channel, '' when there is none
const NB = '\u00a0';  // keeps a number and its unit on one line
const FINISH_GRACE_MS = 5 * 60000;  // same grace as FINISH_GRACE in src/selection.py
const LOG_LEVELS = ['all', 'info', 'warn', 'error'];
let logLevel = 'all';
let logLines = [];  // every line the server sent, for the download
const UPNEXT_DAYS = 7;
let lost = '';  // '', 'reconnecting' or 'offline': no live connection, so everything on the page is old
let lostTimer = 0;
let lastStateAt = 0;  // when the newest state arrived
let logEvents = 0;  // increments on every `logs` event so an older /api/state cannot drop new lines
let dirtyWhileHidden = false;  // something new is not drawn yet, because the tab was hidden
let minSettingsRev = 0;  // revision of the last setting saved here; a state with a lower one was made before that save

// Per-viewer filter memory; storage can be blocked, and stored values are checked against allowlists.
function stored(key) {
    try { return JSON.parse(localStorage.getItem(key)) || {}; } catch (_) { return {}; }
}
function remember(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* blocked storage: the page works without it */ }
}
const saveInventoryFilters = () => remember('kdm.groups', { groups: [...chips], flags: [...flags] });
const saveHistoryFilters = () => remember('kdm.history', { game: $('history-game').value, since: $('history-since').value });

function el(tag, text, attrs = {}) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
    return node;
}

// A missing or broken picture becomes an empty box of the same size, never the browser's broken-image icon.
function placeholder(width, height, kind) {
    const box = el('span', null, { class: ('noimg ' + kind).trim() });
    box.style.width = width + 'px';
    box.style.height = height + 'px';
    return box;
}
// Addresses that failed: a rebuilt section shows the empty box at once instead of asking again.
const failedImages = new Set();
const imageFailed = src => { if (failedImages.size < 200) failedImages.add(src); };
// New data or a new connection: those pictures may load now.
function retryImages() {
    if (!failedImages.size) return;
    failedImages.clear();
    if (!heroImg?.node) heroImg = null;
    for (const c of historyRows) c.row = null;
    for (const id of ['now-body', 'now-more', 'queue-list', 'upnext-list', 'campaigns-body', 'priority-list']) delete shown[id];
}
// `kind`: 'cover' fills its box, 'gift' keeps its own shape.
function picture(url, width, height, kind = '') {
    const src = safeUrl(url);
    if (!src || failedImages.has(src)) return placeholder(width, height, kind);
    const img = el('img', null, { src, alt: '', class: kind, width, height, loading: 'lazy', decoding: 'async' });
    img.addEventListener('error', () => { imageFailed(src); img.replaceWith(placeholder(width, height, kind)); });
    return img;
}

function icon(name) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    const path = document.createElementNS(SVG_NS, 'path');
    for (const [k, v] of Object.entries({ viewBox: '0 0 24 24', 'aria-hidden': 'true', focusable: 'false', class: 'icon' })) svg.setAttribute(k, v);
    path.setAttribute('d', ICONS[name]);
    svg.append(path);
    return svg;
}

// A status mark is never alone: words that say the same follow it.
function mark(name, tone) {
    const svg = svgNode('svg', { viewBox: '0 0 14 14', 'aria-hidden': 'true', focusable: 'false', class: tone ? 'mark ' + tone : 'mark' });
    svg.append(svgNode('path', { d: MARKS[name], 'fill-rule': 'evenodd' }));
    return svg;
}
function marked(name, tone, text) {
    const node = el('span', null, { class: 'key' });
    node.append(mark(name, tone), text);
    return node;
}

// Kick data is untrusted: only absolute http(s) URLs become links or images.
function safeUrl(value) {
    try {
        const url = new URL(value);
        return ['http:', 'https:'].includes(url.protocol) ? url.href : null;
    } catch (_) {
        return null;
    }
}

function setBar(track, done, total) {
    track.setAttribute('aria-valuenow', Math.min(done, total || 1));
    track.firstElementChild.style.width = (total ? Math.min(100, done / total * 100) : 0) + '%';
}
function bar(done, total, label) {
    const track = el('div', null, { class: 'bar', role: 'progressbar', 'aria-label': label, 'aria-valuemin': 0, 'aria-valuemax': total || 1 });
    track.append(el('span'));
    setBar(track, done, total);
    return track;
}

function timeLeft(iso) {
    if (!iso) return '';
    const minutes = Math.floor((new Date(iso) - Date.now()) / 60000);
    if (minutes <= 0) return 'ended';
    const days = Math.floor(minutes / 1440), hours = Math.floor(minutes % 1440 / 60);
    return days ? `${days}${NB}d ${hours}${NB}h left` : hours ? `${hours}${NB}h ${minutes % 60}${NB}min left` : `${minutes}${NB}min left`;
}

// "2 d 3 h", "6 h", "5 h 20 min", "45 min"
function span(minutes) {
    const m = Math.max(0, Math.round(minutes));
    const d = Math.floor(m / 1440), h = Math.floor(m % 1440 / 60), rest = m % 60;
    if (d) return `${d}${NB}d` + (h ? ` ${h}${NB}h` : '');
    return h ? `${h}${NB}h` + (rest ? ` ${rest}${NB}min` : '') : `${m}${NB}min`;
}

function ago(iso) {
    const seconds = Math.round((Date.now() - new Date(iso)) / 1000);
    if (!(seconds >= 60)) return 'just now';  // also catches clock skew and NaN
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}${NB}min ago`;
    const hours = Math.floor(minutes / 60);
    return hours < 24 ? `${hours}${NB}h ago` : `${Math.floor(hours / 24)}${NB}d ago`;
}

function stamp(text, iso) {
    const node = el('time', text, { datetime: iso });
    node.title = new Date(iso).toLocaleString();
    return node;
}

// Two controls can share a path, so the fields they send (or the Discord event) tell their errors apart.
// Lists and mining settings are always sent whole: there `what` names the change, whichever control makes it.
const actionOf = (path, body = {}, what) => [path, ...(what ? [what] : Object.keys(body.events || body))].join(' ');
// The items added to or taken off a list, '' for a new order of the same items.
function listChange(before, after) {
    const [a, b] = [before, after].map(list => list.map(x => rewardKey(String(x))));
    return [...a.filter(x => !b.includes(x)), ...b.filter(x => !a.includes(x))].join(' ');
}

// The server counts the settings saves and sends the count with each reply.
const noteRev = data => { if (typeof data?.rev === 'number') minSettingsRev = Math.max(minSettingsRev, data.rev); };

const refusals = new WeakMap();  // control -> what the server had against its last save, '' when it only failed
// aria-disabled instead of disabled: a disabled control drops keyboard focus mid-request.
async function post(path, body, button, invalidText, what) {
    const action = actionOf(path, body, what);
    if (button?.getAttribute('aria-disabled') === 'true') return false;
    if (button) { button.setAttribute('aria-disabled', 'true'); button.dataset.busy = ''; }
    try {
        const response = await fetch(path, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: body === undefined ? undefined : JSON.stringify(body),
        });
        const data = await response.json().catch(() => null);
        if (!response.ok) throw new Error(data?.detail === 'password_required' ? data.detail : String(response.status));
        noteRev(data);
        clearError(action);
        return data ?? true;
    } catch (error) {
        const refused = error.message === 'password_required' ? 'Set a dashboard password first.' : invalidText && error.message === '422' ? invalidText : '';
        if (button) refusals.set(button, refused);
        showError(refused || 'The request failed. Try again.', action, button);
        return false;
    } finally {
        if (button) { button.removeAttribute('aria-disabled'); delete button.dataset.busy; }
    }
}

// Saves of one list or setting run one after the other, so a quick second click waits instead of being lost.
const waiting = {}, turns = {};  // per key: the number of saves not done yet, and the promise of the last one
function inTurn(key, run) {
    waiting[key] = (waiting[key] || 0) + 1;
    const turn = Promise.resolve(turns[key]).then(run).finally(() => { waiting[key]--; });
    turns[key] = turn.catch(() => {});
    return turn;
}

// Notice bar. One error stays until it is closed or the same action (actionOf) succeeds; a success of another
// action leaves it. A confirmation goes to its own box, so it never replaces an error.
const errorBox = $('error'), statusBox = $('action-status');
// styles.css keeps room for the notices at the end of the page. Skipped while a notice is emptied only to be announced again.
const noticeRoom = () => { document.documentElement.dataset.notices = [errorBox.firstElementChild, statusBox].filter(n => n.textContent).length; };
let errorFor = null;  // { action, control, fk } of the error shown
function showError(text, action, control) {
    const error = errorFor = { action, control, fk: control?.dataset.fk };
    const line = errorBox.firstElementChild, focused = errorBox.contains(document.activeElement);
    line.textContent = '';  // empty first, so the same failure is seen and announced again
    setTimeout(() => {
        if (errorFor !== error) return;
        line.textContent = text;
        noticeRoom();
        if (focused && document.activeElement === document.body) $('error-close').focus();  // it was hidden with the text
    }, 50);
}
function clearError(action) {
    if (errorFor?.action === action) closeError();
}
$('error-close').addEventListener('click', () => closeError());
// Close hides with the text, so its focus returns to the control that failed (or its rebuilt twin with the same data-fk), else to the page.
function closeError() {
    const { control, fk } = errorFor || {}, focused = errorBox.contains(document.activeElement);
    errorFor = null;
    errorBox.firstElementChild.textContent = '';
    noticeRoom();
    if (!focused) return;
    (control?.isConnected && control.checkVisibility() ? control : fk && focusFk(document, fk) || $('content')).focus();  // a star is on two pages
}
let notifyTimer, notified = '';  // notified: the newest confirmation, so a caller can tell whether it is still its own
function notify(text, stay = false) {
    clearTimeout(notifyTimer);
    notified = text;
    statusBox.textContent = '';  // empty first, so an identical message is announced again
    if (!text) return noticeRoom();
    notifyTimer = setTimeout(() => {
        statusBox.textContent = text;
        noticeRoom();
        if (!stay) notifyTimer = setTimeout(() => { statusBox.textContent = ''; noticeRoom(); }, 5000);
    }, 50);
}

// Rebuild a section only when its content changed, so focus and scroll survive live updates.
// Controls carry data-fk so keyboard focus returns to the same control after a rebuild.
function fill(id, key, build) {
    const target = $(id);
    // A hidden page keeps its stale key, so showPage's render rebuilds it once it shows.
    if (target.closest('.page-body')?.hidden) return;
    drawnFrom[id] = current;
    if (shown[id] === key) return;
    shown[id] = key;
    const inside = target.contains(document.activeElement), focused = inside && document.activeElement.dataset.fk || '';
    target.replaceChildren(...build());
    if (!inside) return;
    const next = focusFk(target, focused);
    // The hero Start button disappears once mining starts; the header toggle takes its focus.
    // A Watch button disappears once its channel is the watched one; the channel's link takes its focus.
    const link = focused.startsWith('w:') ? focusFk(target, 'l:' + focused.slice(2)) : null;
    // A queue row can leave the five that are shown: then the queue's title takes it.
    (next || link || $(focused === 'mining' ? 'toggle' : id === 'queue-list' ? 'queue-title' : id === 'campaigns-body' ? 'campaigns-title' : 'content')).focus({ preventScroll: true });
}

// The first one that is visible: a switch is in its row and in the opened row, a star on two pages.
const focusFk = (root, key) => [...root.querySelectorAll(`[data-fk="${CSS.escape(key)}"]`)].find(n => n.checkVisibility());

// Announce text in a status region: empty first, so an identical message is announced again.
// The newest call wins: a "Saved" on its way must not appear over the next save.
const saying = new WeakMap();
function say(node, text) {
    clearTimeout(saying.get(node));
    node.textContent = '';
    if (text) saying.set(node, setTimeout(() => { node.textContent = text; }, 50));
}

// The line beside a control: what became of its save. A failure is scrolled into view once its text is there.
function tell(id, text, failed = false) {
    const node = $(id);
    node.className = failed ? 'error' : 'muted';
    say(node, text);
    if (failed) setTimeout(() => node.scrollIntoView({ block: 'nearest' }), 50);
}
const tellSaved = id => tell(id, 'Saved');
const tellFailed = (id, control) => tell(id, 'Not saved. ' + (refusals.get(control) || 'Try again.'), true);

// The one place that decides how a Start/Stop button looks; the header and hero buttons share it.
function miningButton(button) {
    const running = current.miner.mining_enabled && !isPaused();
    const label = running ? 'Stop mining' : isPaused() ? 'Resume now' : 'Start mining';
    if (button.dataset.mining !== label) {
        button.dataset.mining = label;
        button.replaceChildren(mark(running ? 'stop' : 'play'), el('span', label));
    }
    return button;
}
// The settings know it first: a pass that waits for Kick, or a session renewal, ends before the state changes.
const isPaused = () => current.miner.state === 'paused' || current.miner.mining_enabled && Boolean(current.miner.paused_until);
const toggleMining = event => post(current.miner.mining_enabled && !isPaused() ? '/api/miner/stop' : '/api/miner/start', undefined, event.currentTarget);

// "14:30", or "Thu 14:30" when the pause ends on another day than today.
function untilText(iso) {
    const when = new Date(iso), time = when.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    return when.toDateString() === new Date().toDateString() ? time : when.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' }) + ' ' + time;
}

function newTabLink(text, href, attrs = {}) {
    return el('a', text, { href, target: '_blank', rel: 'noopener noreferrer', 'aria-label': text + ' (opens in new tab)', ...attrs });
}
const channelLink = (target, text, attrs) => newTabLink(text, safeUrl('https://kick.com/' + encodeURIComponent(target.channel)), attrs);

const cooldownText = cooldowns => 'Channels skipped after a failed watch: '
    + cooldowns.map(c => `${c.slug} (${Math.ceil(c.seconds_left / 60)}${NB}min)`).join(', ');

// "03:10", or "Thu 03:10" on another day; takes a Date or milliseconds.
const clockAt = when => Number.isFinite(+new Date(when)) ? untilText(new Date(when).toISOString()) : 'at an unknown time';
// The finish estimate is anchored at the moment the minutes last changed, so it stays put between polls.
let finishAnchor = { key: '', at: 0 };
function finishAt(target) {
    const key = [target.campaign_id, target.reward, target.minutes, target.required].join('|');
    // After a pause or on another channel the wait starts over, while the minutes are still the same.
    const since = lastStateAt - target.no_progress_seconds * 1000;
    if (finishAnchor.key !== key || since - finishAnchor.at > 60000) finishAnchor = { key, at: Date.now() };
    return finishAnchor.at + Math.max(0, target.required - target.minutes) * 60000;
}
function setText(node, text) { if (node.textContent !== text) node.textContent = text; }

const watchingText = () => lost ? 'Watching at ' + clockAt(lastStateAt) : 'Watching';
// Without a connection a section that already shows the newest state stays as it is, so a phone that wakes up does not jump.
const kept = id => Boolean(lost) && drawnFrom[id] === current;

const LOST = {
    offline: { tone: 'bad', pill: 'Connection lost', title: 'Connection to the miner lost' },
    reconnecting: { tone: '', pill: 'Reconnecting', title: 'Reconnecting' },
};
// One reading of `current` for the status in the header, the headline and every green mark or bar, so they never disagree.
// The status (`pill`) is a live region and never holds a ticking number; title and text may, and tickNow writes them in place.
// While the connection is lost, `base` is the verdict of the last state: the body under the headline still follows it.
function verdict() {
    const base = stateVerdict();
    if (!lost) return base;
    const text = `Last message at ${clockAt(lastStateAt)}.` + (lost === 'offline' ? ' The miner may still be running.' : '');
    return { ...base, lead: null, big: null, ...LOST[lost], text, kind: lost, stale: true, base };
}
// Minutes are being earned now, also when they will not be enough. Nothing is green without this.
const earns = () => ['earning', 'claim', 'late'].includes(verdict().kind);
function stateVerdict() {
    const { miner, target } = current;
    if (miner.state === 'needs_login') return { kind: 'login', tone: 'bad', pill: 'Signed out', title: 'Sign in to Kick', text: 'Mining starts once a Kick account is connected. Use the sign-in window below or paste a session token.' };
    if (isPaused()) return { kind: 'paused', tone: '', pill: 'Paused until ' + untilText(miner.paused_until), title: 'Mining paused', text: `No channel is being watched. Mining resumes at ${untilText(miner.paused_until)}.` };
    if (!miner.mining_enabled || miner.state === 'stopped') return { kind: 'stopped', tone: '', pill: 'Stopped', title: 'Mining stopped', text: 'No channel is being watched. Start mining to earn drops again.' };
    if (!target) {
        // The miner starts in this state with an empty reason, so it must not read as idle.
        if (miner.state === 'refreshing') return { kind: 'checking', tone: '', pill: 'Checking campaigns', title: 'Checking campaigns', text: 'The miner is asking Kick which campaigns are open.' };
        if (!isWaiting(miner.reason)) return { kind: 'error', tone: 'warn', pill: 'Kick error, retrying', title: 'Kick error, retrying', text: miner.reason };
        return { kind: 'idle', tone: '', pill: 'Nothing to mine right now', title: 'Nothing to mine right now', text: miner.reason || 'No campaign can be mined.' };
    }
    const parsedEnd = target.ends_at ? Date.parse(target.ends_at) : NaN;
    const endsMs = Number.isFinite(parsedEnd) ? parsedEnd : Infinity;  // no usable end date: nothing may format it
    const leftEnd = (endsMs - Date.now()) / 60000;
    const need = Math.max(0, target.required - target.minutes);  // the server's minutes, never the client countdown
    const at = finishAt(target);
    const late = at > endsMs + FINISH_GRACE_MS;
    const t = { endsMs, leftEnd, need, at, late };
    if (need > 0 && leftEnd <= 0) return { ...t, kind: 'ended', tone: 'warn', pill: 'Campaign ended', title: 'Campaign ended', text: 'The reward was not finished in time.' };
    if (!need) return { ...t, kind: 'claim', tone: 'live', pill: 'Claim pending', title: 'Reward complete, claim pending', text: '' };
    if (target.no_progress_seconds >= 180) {  // 180 s is one poll (120 s) plus margin
        const then = miner.path === 'websocket' ? 'switches to a browser window' : 'gives up on this channel';
        const after = target.stall_window ? ` after ${Math.round(target.stall_window / 60)}${NB}min without progress` : '';
        // After an error at Kick the watch runs on, but nothing reads its minutes, so no switch comes either.
        const text = miner.state === 'watching' ? `The miner ${then}${after}.` : miner.reason || 'The miner is asking Kick again.';
        return { ...t, kind: 'stall', tone: 'warn', pill: 'No progress', title: `No progress for ${Math.floor(target.no_progress_seconds / 60)}${NB}min`, text };
    }
    if (late) return { ...t, kind: 'late', tone: 'warn', pill: 'Will not finish in time', title: 'This drop will not finish in time', text: '' };
    const earning = { ...t, kind: 'earning', tone: 'live', pill: 'Earning', text: '' };
    if (at - Date.now() < 60000) return { ...earning, title: 'Earning, next drop any moment now' };
    // `big` is drawn as the large figure. Only the time left to a reward has one, so a large figure always means that it goes well.
    const lead = 'Earning, next drop in', big = span((at - Date.now()) / 60000);
    return { ...earning, title: `${lead} ${big}`, lead, big };
}

const campaignById = id => current.campaigns.find(c => c.id === id);
// The first campaign to start that the settings let the miner mine.
const offList = c => current.miner.unlisted === 'skip' && current.miner.game_order.length > 0 && !current.miner.game_order.some(g => g.id === c.game_id);
const nextCampaign = () => current.campaigns.filter(c => campaignState(c) === 'upcoming' && c.enabled && c.starts_at && !offList(c) && (!c.rewards.length || openReward(c))).sort((a, b) => time(a.starts_at) - time(b.starts_at))[0];

// The first other queue row that still finishes in time and is not skipped for another reason.
function stillFinishes(target) {
    const row = current.queue.find(q => q.id !== target.campaign_id && q.can_finish && !q.at_risk && !current.campaigns.find(c => c.id === q.id)?.skip_reason);
    return row ? { name: row.name, reward: row.reward, need: Math.max(0, row.required - row.minutes) } : null;
}

// What the main block is about: the watched campaign, while paused or stopped the first of the queue, while waiting the next one to start.
function nowSubject(v) {
    const { target, queue } = current;
    if ('need' in v) return { goal: target, camp: campaignById(target.campaign_id) };  // only target kinds carry `need`: a stopped snapshot can still hold a target
    const first = (v.kind === 'paused' || v.kind === 'stopped') && queue[0];
    if (first) return { goal: { ...first, campaign: first.name }, camp: campaignById(first.id) };
    return { goal: null, camp: v.kind === 'idle' || v.kind === 'checking' ? nextCampaign() : undefined };
}

// The minutes the watched campaign can still get to before it ends.
function reachOf(v, goal) {
    if (!('need' in v)) return Infinity;
    return goal.minutes + (v.late ? Math.max(0, Math.floor(v.leftEnd)) : v.leftEnd + FINISH_GRACE_MS / 60000);
}

// The two lines under the headline.
function nowWords(v, { goal, camp }) {
    const from = goal && [goal.campaign, camp?.game !== goal.campaign && camp?.game].filter(Boolean).join(', ');
    const fromEnd = from + (!Number.isFinite(v.leftEnd) ? '' : v.leftEnd > 0 ? `\nEnds ${clockAt(v.endsMs)}, in ${span(v.leftEnd)}` : `\nEnded ${clockAt(v.endsMs)}`);
    switch (v.kind) {
        case 'earning': return [`${goal.reward}, around ${clockAt(v.at)}`, fromEnd];
        case 'claim': return [goal.reward, fromEnd];
        case 'ended': return [v.text, fromEnd];
        case 'stall': return [`${goal.reward} still needs ${span(v.need)}`, `${fromEnd}\n${v.text}`];
        case 'late': return [`${goal.reward} needs ${span(v.need)} more, the campaign ends ${clockAt(v.endsMs)}, in ${span(v.leftEnd)}`, `${from}. The miner gets to ${reachOf(v, goal)} of ${goal.required}${NB}min.`];
        case 'paused': case 'stopped': return goal ? [`${goal.reward}, ${span(goal.required - goal.minutes)} to go`, from] : [v.text, ''];
        case 'idle': case 'checking': return [v.text, camp ? `Next: ${camp.name}, ${startsText(camp.starts_at)}` : ''];
        default: return [v.text, ''];
    }
}

function headline(v) {
    const title = $('now-title'), shape = v.kind + (v.big ? ' big' : '');
    if (title.dataset.shape !== shape) {
        title.dataset.shape = shape;
        title.className = v.big ? '' : 'words';
        const words = el('span', null, { class: v.tone === 'live' ? '' : v.tone });
        words.append(mark(STATE_MARK[v.kind], v.tone), el('span'));
        title.replaceChildren(words, ...(v.big ? [' ', el('strong')] : []));
    }
    setText(title.querySelector('span > span'), v.lead ?? v.title);
    if (v.big) setText(title.lastElementChild, v.big);
}

// Values that tick every poll are written in place so they never force a rebuild. `keep`: only the headline changes.
function tickNow(v, keep) {
    const live = name => $('now').querySelector(`[data-live="${name}"]`);
    const subject = nowSubject(v.base ?? v), { goal, camp } = subject;
    headline(v);
    const [first, second] = v.stale ? [v.text, nowWords(v.base, subject)[1]] : nowWords(v, subject);
    setText(live('goal'), first);
    setText(live('from'), second);
    live('from').hidden = !second;
    if (keep) return;
    v = v.base ?? v;
    if (goal) {
        const nodes = $('now-body').querySelectorAll('.leg'), reach = reachOf(v, goal);
        rewardLegs(subject).forEach((leg, i) => tickLeg(nodes[i], leg, goal, reach));
    }
    if ('need' in v) {
        const { endsMs, leftEnd } = v, later = live('later');
        const withEnd = head => head + (Number.isFinite(leftEnd) ? `, campaign ends ${clockAt(endsMs)} (in ${span(leftEnd)})` : '');
        let note = '';
        if (v.kind === 'stall' && v.late) note = `${goal.reward} will not finish in time`;  // the lines above name the minutes and the end
        else if (v.kind !== 'ended' && v.kind !== 'late') {
            // The current reward finishes but another reward of the campaign does not: name that one.
            const f = camp?.finish;
            if (f && !f.will_finish && leftEnd > 0) {
                const open = camp.rewards.filter(r => !r.claimed && !isIgnored(r.name));
                const last = open.reduce((a, r) => (r.required - r.minutes > a.required - a.minutes ? r : a), open[0] || goal);
                note = withEnd(`${last.name ?? last.reward} will not finish: needs ${span(f.needed_minutes)}`);
            }
        }
        setText(later, note);
        later.hidden = !note;
    }
    const cool = live('cooldown');
    if (cool) cool.textContent = cooldownText(current.cooldowns);
}

function skipDetails(campaigns, cooldowns) {
    const out = [];
    const skipped = campaigns.filter(c => c.skip_reason);
    if (skipped.length) {
        const box = el('details');
        const list = el('ul');
        for (const c of skipped) list.append(el('li', `${c.name}: ${c.skip_reason}`));
        box.open = skipOpen;
        box.addEventListener('toggle', () => { skipOpen = box.open; });
        box.append(el('summary', `Why ${skipped.length} campaign${skipped.length > 1 ? 's are' : ' is'} skipped`, { 'data-fk': 'skip' }), list);
        out.push(box);
    }
    if (cooldowns.length) {
        out.push(el('p', cooldownText(cooldowns), { class: 'muted', 'data-live': 'cooldown' }));
    }
    return out;
}

// The thumbnail can be hidden per browser (Hide thumbnail under Channel details and actions).
let heroPrefs = stored('kdm.hero');
const thumbShown = () => heroPrefs.thumb !== false;

// The initial placeholder always sits underneath; the image fades in on load and is removed on error.
let heroImg = null;  // { url, node }; node is null once the picture failed
function thumbBox(target) {
    const side = el('div', null, { class: 'hero-side' });
    const initial = [...(target.channel_name || target.channel)][0]?.toUpperCase() || '?';
    side.append(el('div', initial, { class: 'hero-thumb placeholder', 'aria-hidden': 'true' }));
    const thumb = safeUrl(target.thumbnail);
    if (thumb?.startsWith('https:')) {  // the CSP blocks http images; safeUrl stays http(s) for links
        // Reuse the element for the same URL: a rebuilt img restarts the fade and requests the image again at every poll.
        if (heroImg?.url !== thumb) {
            const img = failedImages.has(thumb) ? null : el('img', null, { src: thumb, alt: 'Stream thumbnail', width: 320, height: 180, class: 'thumb-img', loading: 'lazy', decoding: 'async' });
            img?.addEventListener('load', () => img.classList.add('loaded'));
            img?.addEventListener('error', () => { imageFailed(thumb); img.remove(); if (heroImg?.node === img) heroImg = { url: thumb, node: null }; });
            heroImg = { url: thumb, node: img };
        }
        if (heroImg.node) side.append(heroImg.node);
    } else {
        heroImg = null;
    }
    return side;
}

// Channel points of the watched channel; absent until Kick's balance was parsed.
function pointsLine() {
    const p = current.points;
    if (!p) return null;
    const gain = p.gain > 0 ? ` (+${p.gain.toLocaleString()} this watch)` : '';
    return el('p', `Channel points on ${p.channel}: ${p.balance.toLocaleString()}${gain}`, { class: 'muted' });
}

// Closed by default; its open state survives redraws like the skip list's.
function channelDetails(target) {
    const box = el('details');
    box.open = detailsOpen;
    box.addEventListener('toggle', () => { detailsOpen = box.open; });
    const info = el('div', null, { class: 'hero-info' });
    if (target.title) info.append(el('p', target.title, { class: 'hero-title clamp', title: target.title }));
    const points = pointsLine();
    if (points) info.append(points);
    if (current.miner.path) info.append(el('p', `Watch path: ${current.miner.path === 'browser' ? 'browser window' : current.miner.path}`, { class: 'muted' }));
    const showThumb = thumbShown();
    const thumbToggle = el('button', showThumb ? 'Hide thumbnail' : 'Show thumbnail', { type: 'button', class: 'thumb-toggle', 'data-fk': 'thumb' });
    thumbToggle.addEventListener('click', () => {
        heroPrefs = { ...heroPrefs, thumb: !thumbShown() };
        remember('kdm.hero', heroPrefs);
        renderNow();
    });
    const actions = el('div', null, { class: 'hero-actions' });
    actions.append(blockButton(target), thumbToggle);
    info.append(actions);
    const grid = el('div', null, { class: 'hero-watch' });
    grid.append(info);
    if (showThumb) grid.append(thumbBox(target));
    box.append(el('summary', 'Channel details and actions', { 'data-fk': 'details' }), grid);
    return box;
}

// Idle reasons from Miner._select_and_watch that only wait; any other one is a Kick error or a backoff.
const WAITING_REASONS = ['No live channel', 'No campaign ', 'Every ', 'Blocked channels', 'Kick credited no progress', 'Earned rewards', 'Everything is earned'];  // a refused channel search and an empty or unreadable campaign list are Kick's trouble, shown as a warning
const isWaiting = reason => !reason || WAITING_REASONS.some(p => reason.startsWith(p));

// The reward line: one leg per reward on the campaign's one minute counter, each from the reward before it to its own.
// Shown are the reward before the next one, the next one and what follows, filled up with earlier ones; `wide` ones only where there is room.
const LEGS = 5, LEGS_PHONE = 3;
function rewardLegs({ goal, camp }) {
    const rewards = camp?.rewards.length ? [...camp.rewards].sort((a, b) => a.required - b.required) : [{ ...goal, name: goal.reward }];
    const next = rewards.findIndex(r => r.name === goal.reward && r.required === goal.required && !r.claimed);  // Kick has campaigns with one name for every reward
    const start = n => Math.max(0, Math.min(next < 0 ? rewards.length : next - 1, rewards.length - n));
    const phone = start(LEGS_PHONE);
    return rewards.map((r, i) => ({ r, before: i ? rewards[i - 1].required : 0, next: i === next, wide: i < phone || i >= phone + LEGS_PHONE }))
        .slice(start(LEGS), start(LEGS) + LEGS);
}
// How much of a leg lies before `minutes`, from 0 to 1.
const legPart = ({ r, before }, minutes) => r.required > before ? Math.max(0, Math.min(1, (minutes - before) / (r.required - before))) : Number(minutes >= r.required);

function legNode({ r, next, wide }, goal) {
    const li = el('li', null, { class: 'leg' + (r.claimed ? ' got' : '') + (next ? ' next' : '') + (wide ? ' wide' : '') });
    const track = next ? bar(goal.minutes, goal.required, '') : el('div', null, { class: 'bar' });
    if (!next) track.append(el('span'));
    track.append(el('i', null, { class: 'miss', hidden: '' }));
    const words = el('p');
    words.append(el('b', r.name), next ? el('span', null, { 'data-live': 'mins' }) : r.claimed ? marked('check', '', 'Claimed')
        : isIgnored(r.name) ? 'Ignored' : r.minutes >= r.required ? 'Not claimed yet' : `at ${r.required}${NB}min`);
    li.append(picture(r.image_url, 64, 64, 'gift'), track, words);
    return li;
}
function tickLeg(node, leg, goal, reach) {
    const track = node.querySelector('.bar'), miss = track.lastElementChild;
    if (leg.next) {
        setBar(track, goal.minutes, goal.required);
        track.setAttribute('aria-label', `Reward progress ${goal.required ? Math.min(100, Math.round(goal.minutes / goal.required * 100)) : 0} percent`);
        setText(node.querySelector('[data-live="mins"]'), `${goal.minutes} of ${goal.required}${NB}min`);
    }
    const done = leg.r.claimed ? 1 : legPart(leg, goal.minutes), end = Math.max(done, legPart(leg, reach));
    track.firstElementChild.style.width = done * 100 + '%';
    miss.style.left = end * 100 + '%';  // dashed: minutes the campaign ends before
    miss.hidden = end >= 1;
}

function nowBody(v, { goal, camp }, legs, alt) {
    const hero = el('div', null, { class: 'hero' });
    const art = picture(camp?.game_image, 210, 280, 'cover');
    if (art.tagName === 'IMG') hero.append(art);  // without one the words take its place
    const words = el('div', null, { class: 'verdict' });
    words.append(el('h2', null, { id: 'now-title' }), el('p', null, { class: 'goal', 'data-live': 'goal' }), el('p', null, { class: 'from', 'data-live': 'from' }));
    if (alt) {
        const line = el('p', null, { class: 'alt' });
        line.append('Can still finish: ', el('strong', alt.name), `, ${alt.reward} (${span(alt.need)}). `, el('a', 'Choose campaigns in Inventory', { href: '#inventory', 'data-fk': 'inventory' }));
        words.append(line);
    }
    if (v.kind === 'stopped' || v.kind === 'paused') {
        const start = miningButton(el('button', null, { type: 'button', 'data-fk': 'mining' }));
        start.addEventListener('click', toggleMining);
        words.append(start);
    }
    hero.append(words);
    if (goal) {
        const list = el('ol', null, { class: 'legs', 'aria-label': 'Rewards of this campaign' });
        list.append(...legs.map(leg => legNode(leg, goal)));
        hero.append(list, el('p', null, { class: 'legs-foot warn', 'data-live': 'later', hidden: '' }));
        if (camp?.rewards.length > LEGS_PHONE) {
            const all = el('p', null, { class: 'legs-foot' + (camp.rewards.length > LEGS ? '' : ' narrow') });
            all.append(el('a', `Show all ${camp.rewards.length} rewards`, { href: '#inventory/' + encodeURIComponent(camp.id), 'data-fk': 'rewards' }));
            hero.append(all);
        }
    }
    return [hero];
}

// Skipped campaigns and, while watching, the channel details: one click away from the verdict.
function renderMore(v) {
    const { campaigns, cooldowns } = current;
    const target = 'need' in v ? current.target : null;  // stop saves before the watch ends: a stale target is not watched
    const list = !['login', 'stopped', 'paused'].includes(v.kind);
    const key = JSON.stringify([list && campaigns.map(c => [c.name, c.skip_reason]), !target && cooldowns.map(c => c.slug), target && [thumbShown(), target.channel, target.channel_name, target.title, target.thumbnail, current.miner.path, current.points]]);
    fill('now-more', key, () => {
        const out = list ? skipDetails(campaigns, target ? [] : cooldowns) : [];  // cooled-down channels are marked in the Channels panel
        if (target) out.push(channelDetails(target));
        return out;
    });
}

// The preview sits outside what fill() rebuilds: a frame reloads when it is inserted again.
function syncPreview(slug = previewSlug) {
    previewSlug = slug;
    const box = $('preview'), slot = $('preview-slot'), button = $('preview-toggle');
    if (!slug && box.contains(document.activeElement)) $('content').focus({ preventScroll: true });
    box.hidden = !slug;
    button.textContent = previewOpen ? 'Close preview' : 'Show preview';
    const src = previewOpen && slug ? `https://player.kick.com/${encodeURIComponent(slug)}?muted=true&autoplay=true` : '';
    if ((slot.firstElementChild?.getAttribute('src') ?? '') === src) return;
    if (slot.contains(document.activeElement)) button.focus({ preventScroll: true });  // the focus was in the frame that goes
    // A new node, not a new src: changing src adds a browser history entry. The player refuses without
    // allow-same-origin. No fullscreen: leaving it shrinks the frame past 768 px, and then the player turns its sound on.
    slot.replaceChildren(...(src ? [el('iframe', null, { src, sandbox: 'allow-scripts allow-same-origin', allow: 'autoplay', title: `Kick player: ${slug}` })] : []));
}
function closePreview() {
    previewOpen = false;
    syncPreview();
}
$('preview-toggle').addEventListener('click', () => {
    previewOpen = !previewOpen;
    syncPreview();
});

function renderNow(v = verdict()) {
    const { miner, target } = current;
    $('now').dataset.mode = v.kind;
    $('now').classList.toggle('earns', earns());
    renderNeed();
    const head = v, keep = kept('now-body');
    v = v.base ?? v;
    if (['stopped', 'paused', 'login'].includes(v.kind)) previewOpen = false;  // after a stop it waits for a new press
    syncPreview(('need' in v ? target?.channel : miner.idle_channel) || '');  // same rule as renderHealth
    const alt = v.kind === 'late' || (v.kind === 'stall' && v.late) ? stillFinishes(target) : null;
    const subject = nowSubject(v), legs = subject.goal ? rewardLegs(subject) : [];
    // The kind is in the key: a changed verdict changes the structure, not only the words. Ticking values are written by tickNow.
    const key = JSON.stringify([v.kind, subject.goal?.required, subject.camp?.id, subject.camp?.game_image, subject.camp?.rewards.length, miner.ignored_rewards, miner.mining_enabled, alt,
        legs.map(({ r: { minutes, ...rest }, ...leg }) => [rest, leg, minutes >= rest.required])]);
    if (!keep) fill('now-body', key, () => nowBody(v, subject, legs, alt));
    renderMore(v);
    // A hidden page keeps its stale body (fill skips it), which may lack the nodes tickNow writes; showPage re-renders.
    if (keep || shown['now-body'] === key) tickNow(head, keep);
}

// How many campaigns wait for the owner. They are the first group of Inventory.
function renderNeed() {
    const count = current.campaigns.filter(c => c.needs).length;
    if (!count && $('now-need').contains(document.activeElement)) $('content').focus({ preventScroll: true });  // the link goes away
    fill('now-need', String(count), () => {
        if (!count) return [];
        const link = el('a', count === 1 ? '1 campaign needs you' : `${count} campaigns need you`, { href: '#inventory', 'data-fk': 'need' });
        link.addEventListener('click', showAllCampaigns);
        return [mark('warning', 'warn'), link];
    });
}

const startsText = iso => {
    const left = timeLeft(iso).replace(/ left$/, '');
    return left === 'ended' ? 'starts now' : `starts ${dayOf(iso)}, in ${left}`;
};

// Kick only reports "active" and "expired"; upcoming and finished come from the dates and the rewards.
function campaignState(c, now = Date.now()) {
    if (c.rewards.length && c.rewards.every(r => r.claimed)) return 'finished';
    if (c.status !== 'active' || (c.ends_at && new Date(c.ends_at) < now)) return 'expired';
    if (c.starts_at && new Date(c.starts_at) > now) return 'upcoming';
    return 'active';
}
// Clears what can hide a campaign in Inventory, without storing that.
function showAllCampaigns() {
    chips.clear(); flags.clear();
    search = ''; $('campaign-search').value = '';
    endedOpen = null;
}

let wantedCampaign = '';  // the id of an #inventory/<id> address, until its row got the focus
function focusCampaign() {
    if (!wantedCampaign || page !== 'inventory' || !current?.campaigns.length) return;
    const c = campaignById(wantedCampaign);
    wantedCampaign = '';
    if (!c) return;  // Kick no longer lists it
    const holds = row => row.includes(c);
    const groups = groupCampaigns(current, lastStateAt);
    if (!Object.values(shownRows(groups)).flat().some(holds)) showAllCampaigns();
    openRows.add(needRows(groups.needs, channelDrafts).find(holds)?.length > 1 ? 'sp:' + c.sponsor : c.id);
    if (groups.ended.includes(c)) endedOpen = true;
    holdUntil = 0;
    renderCampaigns(false);
    const row = listRows().find(li => li.ids.includes(c.id));
    row.querySelector('.row-name').focus({ preventScroll: true });
    row.scrollIntoView({ block: 'start' });
}

const time = iso => iso ? new Date(iso).getTime() : Infinity;
// Active: starred, ends soonest. Upcoming: starts soonest.
function compareCampaigns(a, b) {
    const active = campaignState(a) === 'active';
    if (active !== (campaignState(b) === 'active')) return active ? -1 : 1;
    return active ? b.preferred - a.preferred || time(a.ends_at) - time(b.ends_at) : time(a.starts_at) - time(b.starts_at);
}

const dayOf = iso => new Date(iso).toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' });

// `c` is the campaign the row was drawn from; a state event can have replaced it by the time a request answers.
async function saveCampaign(c, change, control) {
    if (!await post('/api/campaigns/' + encodeURIComponent(c.id), change, control)) return false;
    Object.assign(campaignById(c.id) ?? {}, change);  // shown now, not at the next state event
    renderCampaigns();
    renderQueue();  // the star is in both lists
    return true;
}

// ---- Inventory: one list in groups (inventory.js). The name of a row opens it.
const safeId = id => id.replace(/[^\w-]/g, '_');
// The reward a row is about. All rewards share one minute counter, so the lowest open one is finished or next.
const openReward = c => c.rewards.filter(r => !r.claimed && !isIgnored(r.name)).sort((a, b) => a.required - b.required)[0] ?? null;

// In the row on a wide list, with its label in the opened row on a narrow one.
function campaignSwitch(c, labelled) {
    const toggle = el('input', null, {
        type: 'checkbox', role: 'switch', 'aria-label': 'Mine this campaign: ' + c.name, 'data-fk': 'on' + c.id,
    });
    toggle.checked = c.enabled;
    toggle.addEventListener('change', async () => {
        const enabled = toggle.checked;
        if (await saveCampaign(c, { enabled }, toggle)) notify(`Switched ${enabled ? 'on' : 'off'}: ${c.name}`);
        else toggle.checked = !enabled;
    });
    const label = el('label', null, { class: labelled ? 'switch flip' : 'switch' });
    label.append(toggle, ...(labelled ? [el('span', 'Mine this campaign')] : []));
    return label;
}

function rewardList(c) {
    const ended = ['finished', 'expired'].includes(campaignState(c));
    const list = el('ul', null, { class: 'gifts' });
    for (const r of c.rewards) {
        const ignored = isIgnored(r.name), item = el('li', null, { class: r.claimed ? 'got' : '' });
        const text = el('div'), state = el('p');
        if (r.claimed) state.append(mark('check'), 'Claimed');
        else state.append(ended ? 'Not claimed' : `${ignored ? 'Ignored, ' : ''}${r.minutes} of ${r.required}${NB}min`);
        text.append(el('p', r.name), state);
        item.append(picture(r.image_url, 56, 56, 'gift'), text);
        if (!r.claimed && !ended) item.append(ignoreButton(r, c, ignored));
        list.append(item);
    }
    return list;
}

// Kick does not say whether the account is linked: the miner learns it from Kick's claim answers.
const LINK_TEXT = {
    linked: 'linked, a claim worked',
    unlinked: 'not linked, Kick refused a claim',
    owner_unlinked: 'not linked, Kick refused a claim. After linking, claim one reward on kick.com',
};
const accountState = c => el('p', 'Sponsor account: ' + (LINK_TEXT[c.link_state] || 'not tested yet, the first reward tests it'), { class: 'small muted' });
// One per row: the Needs you row has it, or the opened row.
const linkButton = (c, text, href) => newTabLink(text, href, { class: 'button small act', 'data-fk': 'lk' + c.id });
const linkText = c => c.organization ? `Link ${c.organization} account` : 'Link your account';

// The channel the miner tries first for this campaign. The server reads a name or a kick.com link.
function channelForm(c) {
    const id = 'ch-' + safeId(c.id);
    const form = el('form', null, { class: 'try-first' });
    const input = el('input', null, { id, type: 'text', placeholder: 'Automatic', autocomplete: 'off', spellcheck: 'false', autocapitalize: 'off', 'aria-label': 'Channel to try first for ' + c.name, 'data-fk': 'ch' + c.id });
    const draft = channelDrafts.get(c.id), unsaved = el('span', 'Unsaved change', { class: 'small muted' });
    input.value = draft?.value ?? c.channel_override;
    if (draft) input.setSelectionRange(draft.start, draft.end);  // caret survives a re-render
    unsaved.hidden = !draft;
    // Only a changed value is a draft: clicking into an untouched box must not hold the row open.
    const remember = () => {
        if (input.value.trim() === (c.channel_override || '')) channelDrafts.delete(c.id);
        else channelDrafts.set(c.id, { value: input.value, start: input.selectionStart, end: input.selectionEnd });
        unsaved.hidden = !channelDrafts.has(c.id);
    };
    for (const type of ['input', 'keyup', 'click', 'select']) input.addEventListener(type, remember);
    input.addEventListener('input', () => holdRedraw(1000));
    const save = el('button', 'Save', { type: 'submit', 'aria-label': 'Save channel for ' + c.name, 'data-fk': 'chs' + c.id });
    form.append(el('label', 'Channel to try first', { for: id }), input, save, unsaved);
    form.addEventListener('submit', async event => {
        event.preventDefault();
        const value = input.value.trim(), from = campaignById(c.id)?.channel_override;  // the pick before this save
        if (await post('/api/campaigns/' + encodeURIComponent(c.id), { channel: value }, save, 'Enter a Kick channel name or a kick.com link.')) {
            if (channelDrafts.get(c.id)?.value.trim() === value) channelDrafts.delete(c.id);  // not what was typed meanwhile
            const live = campaignById(c.id);
            // Unless the stored slug is already in: the next state event brings it, and whether it is usable.
            if (live && live.channel_override === from) Object.assign(live, { channel_override: value, override_usable: null });
            if (!input.value.trim()) input.value = '';  // a Save of spaces is a Clear
            notify(value ? 'Saved' : 'Cleared');
            if (value && current.target?.campaign_id === c.id) startPendingPick(c.id, from);
        }
        holdUntil = 0;
        renderCampaigns();
    });
    if (unusedPick(c)) {
        const blocked = current.miner.blocked_channels.includes(c.channel_override.toLowerCase());
        form.append(el('p', blocked ? 'On your blocklist, so it is not used.' : "Not on this campaign's channel list, so it is not used.", { class: 'small muted' }));
    }
    return form;
}
const unusedPick = c => Boolean(c.channel_override) && c.override_usable === false;  // null: just saved, not known yet

// What opens under a row: every reward, then what the owner can set for this campaign.
function campaignPanel(c, group) {
    const rewards = c.rewards.length ? rewardList(c) : el('p', 'Kick gives no rewards for it yet.', { class: 'muted' });
    if (group === 'ended') return [rewards];
    const own = el('div', null, { class: 'own' });
    if (group !== 'out' || c.enabled) {  // a campaign that is switched off under Not mined has its switch in the row at every width
        const toggle = campaignSwitch(c, true);
        if (['mining', 'later'].includes(group)) toggle.classList.add('narrow-only');
        own.append(toggle);
    }
    own.append(channelForm(c));
    const link = safeUrl(c.connect_url) || (['unlinked', 'owner_unlinked'].includes(c.link_state) && safeUrl(c.link_url));
    if (link && group !== 'needs') own.append(linkButton(c, linkText(c), link));
    if (safeUrl(c.link_url) || safeUrl(c.connect_url)) own.append(accountState(c));
    return [rewards, own];
}

// Opens a row for a button in it, with the focus on the first reward that can be ignored or taken back.
function showRewards(c) {
    openRows.add(c.id);
    renderCampaigns();
    listRows().find(li => li.ids.includes(c.id))?.querySelector('.gifts button')?.focus();
}

// The middle column of a row that waits for the owner: what is wrong and the button that solves it.
function needWhat(list) {
    const c = list[0];
    if (c.needs === 'refused') {
        // Another reason comes first when the refused reward was the last one.
        const text = c.skip_code === 'refused' ? 'Kick refused a claim. Ignore that reward to mine the rest.' : 'Kick refused the claim. Ignore the reward to hide this.';
        const button = el('button', 'Show rewards', { type: 'button', class: 'small act', 'aria-label': 'Show rewards of ' + c.name, 'data-fk': 'sr' + c.id });
        button.addEventListener('click', () => showRewards(c));
        return [el('p', text, { class: 'warn' }), button];
    }
    const waits = 'A finished reward waits for this link' + (campaignState(c) === 'expired' ? '. It is lost when the grace period ends' : '');
    const href = safeUrl(c.connect_url || c.link_url);
    const text = c.connect_url ? linkText(c) : `Link ${c.organization || 'your account'} to mine ${list.length > 1 ? list.length + ' campaigns' : 'it'}`;
    return [el('p', c.connect_url ? waits : skipText('link', c), { class: 'warn' }), ...(href ? [linkButton(c, text, href)] : [])];
}

// Why a campaign is not mined, and the link or button that undoes it.
const OUT_LINK = { game_not_listed: ['Change the list', '#settings/mining'], channels_blocked: ['Unblock a channel', '#settings/skip'] };
function outWhat(c) {
    const code = c.enabled ? skipCode(c) : '';
    const text = !c.enabled ? 'You switched it off' : Object.hasOwn(SKIP_TEXT, code) ? skipText(code, c)
        : c.game_id == null || !c.rewards.some(r => r.required > 0) ? 'Kick gives no game, rewards or minutes for it yet' : c.skip_reason || 'The miner looks at it at its next check';
    const line = el('p', text);
    if (code in OUT_LINK) line.append('. ', el('a', OUT_LINK[code][0], { href: OUT_LINK[code][1], 'data-fk': 'fix' + c.id }));
    if (code === 'rewards_ignored') {
        const button = el('button', 'Show ignored rewards', { type: 'button', class: 'link-btn', 'aria-label': 'Show ignored rewards of ' + c.name, 'data-fk': 'sr' + c.id });
        button.addEventListener('click', () => showRewards(c));
        line.append('. ', button);
    }
    return [line];
}

function laterWhat(c) {
    const next = openReward(c);
    if (!next) return [el('p', c.rewards.length ? SKIP_TEXT.rewards_ignored : 'Kick gives no rewards for it yet')];
    const track = rewardTrack(c);
    return [el('p', next.name), el('p', span(next.required).replaceAll(' ', NB), { class: 'togo' }), ...(track ? [track] : [])];
}

// The queue row of a campaign, or the same facts for one the queue leaves out: the watched one, and one that is tried again later.
function queueRowOf(c) {
    const { queue, target } = current, row = queue.find(q => q.id === c.id);
    if (row) return row;
    if (target?.campaign_id === c.id) return { watching: true, can_finish: c.can_finish, reward: target.reward, minutes: target.minutes, required: target.required };
    const next = c.enabled && c.skip_code === 'uncredited' && openReward({ rewards: c.rewards.filter(r => r.minutes < r.required) });
    return next ? { can_finish: c.can_finish, reward: next.name, minutes: next.minutes, required: next.required } : undefined;
}

// `row` is a campaignRow. The panel is always there for aria-controls, and only filled while it is open.
function openingRow(ids, name, row, content) {
    const li = el('li'), panel = el('div', null, { class: 'opened', id: name.getAttribute('aria-controls') });
    li.ids = ids;
    row.classList.add('opens');
    panel.hidden = !content;
    if (content) panel.append(...content);
    li.append(row, panel);
    return li;
}
function rowButton(text, key, open, press) {
    const name = el('button', null, { type: 'button', class: 'row-name', title: text, 'aria-expanded': String(open), 'aria-controls': 'row-' + safeId(key), 'data-fk': 'nm' + key });
    name.append(el('span', text));
    name.addEventListener('click', press);
    return name;
}

function inventoryRow(c, group) {
    // A row that only misses its link was perhaps one of a sponsor row when the owner opened that.
    const keys = c.needs === 'link' && !c.connect_url ? [c.id, 'sp:' + c.sponsor] : [c.id];
    const typed = group !== 'ended' && channelDrafts.has(c.id);
    const open = typed || keys.some(key => openRows.has(key));
    const name = rowButton(c.name, c.id, open, () => {
        if (typed && channelDrafts.has(c.id)) return $('ch-' + safeId(c.id)).focus();  // an unsaved change is not folded away
        if (open) keys.forEach(key => openRows.delete(key));
        else openRows.add(c.id);
        renderCampaigns();
    });
    const q = ['needs', 'mining'].includes(group) ? queueRowOf(c) : undefined;
    const game = ['muted', c.game || ''], warning = group === 'later' && startWarning(c);
    let reason = q ? queueReason(c, q) : [warning ? ['warn', warning] : group === 'later' && !c.enabled ? ['muted', 'You switched it off'] : game];
    if (group !== 'ended' && unusedPick(c)) reason = [...reason.filter(([, text]) => text !== game[1]), ['muted', 'Your channel pick is not used']];
    const claimed = c.rewards.filter(r => r.claimed), inRow = ['mining', 'later'].includes(group), track = rewardTrack(c);
    const side = inRow || group === 'out' && !c.enabled ? campaignSwitch(c) : null;
    if (side && !inRow) side.classList.add('keep');
    const options = {
        needs: () => ({ what: needWhat([c]), gift: openReward(c) }),
        mining: () => q ? {} : { what: [el('p', 'Watch time done, the miner claims it'), ...(track ? [track] : [])], gift: openReward(c) },
        out: () => ({ what: outWhat(c), gift: null }),
        later: () => ({ what: laterWhat(c), gift: openReward(c) }),
        ended: () => ({ what: [el('p', `${claimed.length} of ${c.rewards.length} claimed`), ...(track ? [track] : [])], gift: claimed.at(-1) ?? c.rewards[0] ?? null }),
    }[group]();
    const place = current.queue.findIndex(row => row.id === c.id) + 1 || '';
    const row = campaignRow(c, q, { place, name, reason, star: inRow || group !== 'ended' && c.preferred, side, ...options });
    return openingRow([c.id], name, row, open && campaignPanel(c, group));
}

// Several campaigns that wait for the same link. `list` starts with the one that ends first.
function sponsorRow(list) {
    const c = list[0], key = 'sp:' + c.sponsor, open = openRows.has(key);
    const name = rowButton(`${list.length} campaigns of ${c.organization || 'one sponsor'}`, key, open, () => {
        if (!openRows.delete(key)) openRows.add(key);
        renderCampaigns();
    });
    const games = [...new Set(list.map(x => x.game).filter(Boolean))].join(', ');
    const row = campaignRow(c, undefined, { place: '', name, reason: [['muted', games]], what: needWhat(list), star: false, gift: null });
    const items = el('ul', null, { class: 'members' });
    if (open) for (const x of list) {
        const item = el('li'), text = el('div');
        text.append(el('p', x.name), el('p', timeLeft(x.ends_at) || 'No end date', { class: 'small muted' }));
        item.append(picture(x.game_image, 48, 64, 'cover'), text, campaignSwitch(x, true));
        items.append(item);
    }
    return openingRow(list.map(x => x.id), name, row, open && [items, el('p', 'Switch off the campaigns you do not want.', { class: 'small muted' })]);
}

const GROUP_HEAD = {
    needs: ['Needs you', 'The miner cannot do these without you'],
    mining: ['Mining order', 'From the top down'],
    out: ['Not mined', 'Skipped because of a setting of yours'],
    later: ['Starts later', ''],
};
function groupNode(name, rows) {
    const list = el(name === 'mining' ? 'ol' : 'ul', null, { class: 'rows' });
    if (name !== 'ended') {
        const [title, line] = GROUP_HEAD[name], node = el('section', null, { class: name === 'out' ? 'group off' : 'group', 'data-group': name });
        const head = el('div', null, { class: 'group-head' }), text = name === 'mining' && queueStateText() || line;
        head.append(el('h3', title), ...(text ? [el('p', text)] : []));
        if (name === 'mining') head.append(el('a', 'Change the game order', { href: '#settings/mining', 'data-fk': 'order' }));
        list.append(...rows.map(row => row.length > 1 ? sponsorRow(row) : inventoryRow(row[0], name)));
        node.append(head, list);
        return node;
    }
    const node = el('details', null, { class: 'group-fold off', 'data-group': name }), summary = el('summary', null, { 'data-fk': 'ended' });
    const claimed = rows.flat().reduce((n, c) => n + c.rewards.filter(r => r.claimed).length, 0);
    summary.append(el('h3', 'Ended'), el('span', `${plural(rows.length, 'campaign')}, ${plural(claimed, 'reward')} claimed`, { class: 'small muted' }));
    node.open = endedOpen ?? (chips.has('ended') || Boolean(search.trim()));
    if (node.open) list.append(...rows.map(([c]) => inventoryRow(c, name)));
    // The redraw opens it: its rows are only made while it is open.
    summary.addEventListener('click', event => {
        event.preventDefault();
        endedOpen = !node.open;
        renderCampaigns();
    });
    node.append(summary, list);
    return node;
}

const shownRows = groups => visibleGroups(groups, { chips, flags, search, queue: current.queue, drafts: channelDrafts });
// `keep`: the row in use stays where it is. Not for a new search or filter, which shows the list from its start.
function renderCampaigns(keep = true) {
    if (page !== 'inventory') return;  // showPage draws it
    const { campaigns, target, miner, queue } = current;
    const groups = groupCampaigns(current, lastStateAt), counts = groupCounts(groups, current);
    for (const chip of document.querySelectorAll('#filters [aria-pressed]')) {
        const { group, flag } = chip.dataset;
        chip.setAttribute('aria-pressed', String(group ? chips.has(group) : flags.has(flag)));
        setText(chip.querySelector('.count'), String(counts[group || flag]));
    }
    $('clear-filters').hidden = !(chips.size || flags.size || search.trim());
    clearTimeout(holdTimer);
    const wait = holdUntil - Date.now();
    if (wait > 0) { holdTimer = setTimeout(() => renderCampaigns(keep), wait); return; }
    const shown = shownRows(groups);
    const key = JSON.stringify([shown, campaigns.length, queue, target?.campaign_id, [...openRows], [...channelDrafts.keys()], endedOpen, chips.has('ended'), search.trim(), miner.ignored_rewards,
        miner.blocked_channels, miner.mine_unlinked, queueState(), lost, lost && lastStateAt, earns(), Math.floor(Date.now() / 60000)]);
    const redraw = () => fill('campaigns-body', key, () => {
        const nodes = GROUPS.filter(name => shown[name].length).map(name => groupNode(name, shown[name]));
        if (nodes.length) return nodes;
        if (!campaigns.length) return [el('p', 'No campaigns yet. New drops appear here after the next refresh.', { class: 'empty' })];
        const box = el('div', null, { class: 'empty' }), button = el('button', 'Clear search and filters', { type: 'button', 'data-fk': 'cf' });
        button.addEventListener('click', () => { clearFilters(); $('campaign-search').focus(); });
        box.append(el('p', 'No campaigns match.'), button);
        return [box];
    });
    if (keep) keepPlace(redraw); else redraw();
}
function filterCampaigns() {
    lastIds = null;
    endedOpen = null;
    if (current) renderCampaigns(false);
}
function clearFilters() {
    showAllCampaigns();
    saveInventoryFilters();
    filterCampaigns();
}
// A redraw between press and release would swallow the click.
$('campaigns-body').addEventListener('pointerdown', () => holdRedraw(500), true);
$('campaigns-body').addEventListener('submit', () => { holdUntil = 0; }, true);
$('campaigns-body').addEventListener('click', event => {
    holdUntil = 0;
    lastIds = event.target.closest('.rows > li')?.ids ?? null;
}, true);

// ---- Facts under the verdict: what is watched, the daily case, other cases, the last claim and Discord. A fact without data is left out.
function showLog(level) {
    setFold('log', true, false);  // a jump, not a choice for next time
    logLevel = level;
    setLogStatus('');
    renderLog(logLines);
    $('log').scrollTop = $('log').scrollHeight;
    $('log').scrollIntoView({ block: 'nearest' });
    $('log').focus({ preventScroll: true });
}
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
function fact(term, ...detail) {
    const row = el('div'), dd = el('dd');
    dd.append(...detail);
    row.append(el('dt', term), dd);
    return row;
}
// Warnings and errors of the last 60 minutes before the newest line; both stamps come from the server clock, so no time zone guess.
let counted = '', counts = {};
function countLog(lines) {
    const key = JSON.stringify([lines.length, lines[0], lines.at(-1)]);  // enough: the log only grows at its end, scrolls or is cleared
    if (key === counted) return counts;
    counted = key;
    counts = { warn: 0, error: 0 };
    const stampOf = line => Date.parse((/^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})/.exec(line) || []).slice(1).join('T')) || 0;
    const stamps = lines.map(stampOf), cutoff = Math.max(0, ...stamps) - 3600e3;
    lines.forEach((line, i) => { const level = logLevelOf(line); if (level in counts && stamps[i] >= cutoff) counts[level]++; });
    return counts;
}
const LOG_KINDS = [['error', 'error'], ['warn', 'warning']];
// The folded Log heading: the same counts as the card.
function renderLogSum(counts) {
    const parts = LOG_KINDS.filter(([level]) => counts[level]).map(([level, word]) => plural(counts[level], word));
    setText($('log-sum'), (parts.join(', ') || 'No warnings or errors') + ' in the last hour');
}
function renderHealth(v) {
    if (kept('health')) return;
    const { last_claim: last, claims_count: total, logs, discord, points } = current;
    const target = 'need' in v ? current.target : null;  // same stale-target window as renderMore
    const counts = countLog(logs);
    renderLogSum(counts);
    const rejected = Boolean(discord.configured && discord.failing);
    const { daily_left: daily, daily_case: dailyCase, idle_channel: idle } = current.miner;
    const caseRows = current.cases || [];
    const dailyRow = daily > 0 ? caseRows.find(c => c.name === dailyCase) : null;
    const others = caseRows.filter(c => c !== dailyRow).map(c => `${c.name} ${c.progress}/${c.threshold} min${c.progress >= c.threshold ? ' (done)' : c.counted ? '' : ' (not counted)'}`);
    const slug = target ? target.channel : idle;
    const balance = points ? `${points.balance.toLocaleString()} channel points` + (points.gain > 0 ? ` (+${points.gain.toLocaleString()} this watch)` : '') : '';
    const watchDetail = [target?.viewers != null && `${target.viewers.toLocaleString()} viewers`, target?.followed && 'following', balance].filter(Boolean).join(', ');
    fill('health', JSON.stringify([last, total, counts, rejected, daily, dailyCase, dailyRow, others, slug, target?.channel_name, watchDetail, last ? ago(last.at) : '']), () => {
        const rows = [];
        if (slug) {
            const dd = [channelLink({ channel: slug }, target?.channel_name || slug, { 'data-fk': 'channel' })];
            if (watchDetail) dd.push(el('small', watchDetail));
            rows.push(fact(target ? 'Watching' : 'Watching meanwhile', ...dd));
        }
        // Other open cases ride along as a small line, so the facts stay at three in a row.
        const also = others.length ? [el('small', (daily > 0 ? 'Also: ' : '') + others.join(', '))] : [];
        if (daily > 0) {
            const detail = dailyRow ? `${dailyRow.name}, ${dailyRow.progress} of ${dailyRow.threshold}${NB}min` : dailyCase;
            rows.push(fact('Daily case', `${daily}${NB}min left`, ...(detail ? [el('small', detail)] : []), ...also));
        } else if (others.length) {
            rows.push(fact('Cases', others.join(', ')));
        }
        const claim = [last ? last.reward : 'No drop claimed yet'];
        if (last) {
            const when = el('small');
            when.append(stamp(ago(last.at), last.at), `, ${total} in total`);
            claim.push(when);
        }
        if (counts.warn || counts.error) {
            const line = el('small', 'Last hour: ');  // the counts cover the last 60 minutes of the log, not only this claim
            for (const [level, word] of LOG_KINDS) {
                if (!counts[level]) continue;
                const text = plural(counts[level], word);
                const button = el('button', text, { type: 'button', class: 'link-btn', 'data-fk': 'log-' + level, 'aria-label': `${text} in the last hour, show in the log` });
                button.addEventListener('click', () => showLog(level));
                if (line.children.length) line.append(', ');
                line.append(button);
            }
            claim.push(line);
        } else {
            claim.push(el('small', 'No warnings or errors in the last hour of the log'));
        }
        rows.push(fact('Last claim', ...claim));
        if (rejected) rows.push(fact('Discord', el('a', 'Discord webhook rejected', { href: '#settings/discord', 'data-fk': 'discord-alert' })));
        return rows;
    });
}

// ---- Channels panel: live channels of the current campaign, with a Watch button per row.
// One state per channel: why a pick cannot be used says more than "Your pick", which the chip says already.
function channelState(c, cooldownMin, unused) {
    if (c.watching) return [watchingText(), 'play'];
    if (c.blocked) return ['Blocked'];
    if (c.cooling) return [cooldownMin ? `On cooldown ${cooldownMin}${NB}min` : 'On cooldown', 'pause'];
    if (c.live === false) return ['Offline'];
    if (c.override) return [unused ? 'Pick not used' : 'Your pick'];
    return c.live === null ? ['Not checked', 'ring'] : [];
}

function channelRow(c, target, cooldownMin, unused) {
    const [state, sign] = channelState(c, cooldownMin, unused);
    const li = el('li', null, { class: 'channel-row' + (c.watching ? ' now' : '') + (c.blocked || c.cooling ? ' unusable' : '') });
    const body = el('div', null, { class: 'chan-body' });
    const line = el('div', null, { class: 'chan-line' });
    line.append(newTabLink(c.slug, safeUrl('https://kick.com/' + encodeURIComponent(c.slug)), { class: 'chan-name', 'data-fk': 'l:' + c.slug }));
    const words = [state, c.followed && 'Followed'].filter(Boolean).join(', ');
    if (words) line.append(el('span', words, { class: 'small muted' }));
    body.append(line);
    const sub = [c.viewers != null && `${c.viewers.toLocaleString()} viewers`, c.title].filter(Boolean).join(', ');
    if (sub) body.append(el('p', sub, { class: 'chan-sub', title: c.title || '' }));
    li.append(sign ? mark(sign, c.watching && earns() ? 'live' : '') : el('span'), body);
    if (target && !c.watching && !c.blocked && !c.cooling && c.live !== false) {  // an offline channel cannot be watched
        const watch = el('button', c.live === null ? 'Try' : 'Watch', { type: 'button', class: 'bare small', 'aria-label': (c.live === null ? 'Try watching ' : 'Watch ') + c.slug, 'data-fk': 'w:' + c.slug });
        watch.addEventListener('click', async () => {
            const from = current.campaigns.find(x => x.id === target.campaign_id)?.channel_override;
            if (await post('/api/campaigns/' + encodeURIComponent(target.campaign_id), { channel: c.slug }, watch, 'The server did not accept that channel.')) {
                startPendingPick(target.campaign_id, from);
            }
        });
        li.append(watch);
    }
    return li;
}

// The owner's own pick: the server stores it at once and then asks Kick, so "unused" is not yet true.
// The answer comes with a new channel list (channels_at); the time is for a state event that never comes.
const PICK_GRACE_MS = 150000;
let pendingPick = null, pendingTimer = 0, pendingShown = '';  // pendingShown: the text sent to the notice bar
// `from` is the pick stored before the click: a state event that still carries it is older than the click.
// The state event can also come before the POST reply, so draw again now.
function startPendingPick(campaign, from) {
    pendingPick = { campaign, from: (from || '').toLowerCase(), at: current.channels_at, until: Date.now() + PICK_GRACE_MS };
    clearTimeout(pendingTimer);
    pendingTimer = setTimeout(() => current && renderChannels(), PICK_GRACE_MS + 200);
    renderChannels();
}
function endPendingPick() {
    pendingPick = null;
    clearTimeout(pendingTimer);
}
// Known without asking Kick, so such a pick is never "switching".
const unusable = (camp, cooldowns) => {
    const low = camp.channel_override.toLowerCase();
    return current.miner.blocked_channels.includes(low) ? 'is blocked'
        : camp.override_usable === false ? "is not on this campaign's channel list"
            : cooldowns.some(c => c.slug.toLowerCase() === low) ? 'is on cooldown after a failed watch' : '';
};
const unusedReason = (camp, channels, cooldowns) => {
    const slug = camp.channel_override;
    const why = unusable(camp, cooldowns)
        || (channels.find(c => c.slug.toLowerCase() === slug.toLowerCase())?.live === false ? 'is offline' : 'could not be used at the last check');
    return `Your pick ${slug} ${why}, so the miner picks automatically`;
};
const LIVE_RANK = new Map([[true, 0], [null, 1], [false, 2]]);
function renderChannels() {
    const { channels, channel_mode: mode, channels_at: at, target, campaigns, cooldowns, miner } = current;
    const pick = mode === 'pick', unused = mode === 'unused';
    const chip = $('channel-mode');
    const camp = campaigns.find(c => c.id === target?.campaign_id);
    // Pending ends when the new pick is the watched channel or cannot be used, the campaign changes or the time is up.
    const stored = (camp?.channel_override || '').toLowerCase();
    const isNew = stored !== pendingPick?.from;  // false while the state is older than the click
    const decided = isNew && (pick ? stored === target?.channel.toLowerCase() : unused && (at !== pendingPick?.at || !camp || unusable(camp, cooldowns)));
    if (pendingPick && (decided || pendingPick.campaign !== target?.campaign_id || Date.now() >= pendingPick.until)) endPendingPick();
    const switching = Boolean(pendingPick) && unused && isNew;
    setText(chip, switching ? 'Switching' : pick ? 'Your pick' : unused ? 'Pick not used' : 'Auto');
    $('channel-auto').hidden = !(pick || unused);
    const note = $('channels-note');
    note.hidden = !unused;
    if (unused) setText(note, switching ? `Switching to ${camp.channel_override}` : camp ? unusedReason(camp, channels, cooldowns) : 'Your pick could not be used, so the miner picks automatically');
    // Once per pick: every notify() is announced again.
    const shownPick = switching ? `Switching to ${camp.channel_override}` : '';
    if (shownPick !== pendingShown) {
        if (shownPick || notified === pendingShown) notify(shownPick, true);  // a newer confirmation stays
        pendingShown = shownPick;
    }
    const when = $('channels-at');
    setText(when, at ? 'as of ' + new Date(at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '');
    const signedOut = miner.state === 'needs_login';
    const idle = !target && (!miner.mining_enabled || isPaused());
    const empty = $('channels-empty');
    empty.hidden = channels.length > 0;
    if (!channels.length) {
        const why = signedOut ? 'Sign in to see channels' : idle ? 'No campaign is being mined' : 'No live channels found';
        setText(empty, !idle && !signedOut && miner.reason ? miner.reason : why);
    }
    $('channels-list').parentNode.hidden = !channels.length;
    // The folded heading: the watched channel and how many others could be watched.
    const watched = channels.find(c => c.watching)?.slug;
    const others = channels.filter(c => c.live === true && !c.watching && !c.blocked && !c.cooling).length;
    setText($('channels-sum'), !channels.length ? empty.textContent
        : !watched ? `${others} live` : others ? `${watched}, ${others} more live` : watched);
    const minutes = new Map(cooldowns.map(c => [c.slug.toLowerCase(), Math.ceil(c.seconds_left / 60)]));
    fill('channels-list', JSON.stringify([channels, target?.campaign_id, [...minutes], unused && !switching, earns(), watchingText()]), () => [...channels].sort((a, b) => (b.watching - a.watching) || (LIVE_RANK.get(a.live) ?? 1) - (LIVE_RANK.get(b.live) ?? 1))
        .map(c => channelRow(c, target, minutes.get(c.slug.toLowerCase()), unused && !switching)));
}
$('channel-auto').addEventListener('click', async event => {
    const id = current.target?.campaign_id;
    if (!id) return;
    if (await post('/api/campaigns/' + encodeURIComponent(id), { channel: '' }, event.currentTarget)) {
        const camp = campaignById(id);
        if (camp) camp.channel_override = '';  // the next state event brings the stored value
        endPendingPick();
        $('channels-title').focus();  // the button hides once the mode is auto
        notify('Back to automatic channel choice');
    }
});

// ---- Mining queue: the order the miner works through, next reward first.
// Why nothing is mined, in the order of verdict(); '' while mining.
const queueState = () => current.miner.state === 'needs_login' ? 'login' : isPaused() ? 'paused'
    : !current.miner.mining_enabled || current.miner.state === 'stopped' ? 'stopped' : '';
const QUEUE_STATE_TEXT = {
    login: 'Signed out. This is the order once you sign in.',
    paused: 'Paused. The miner continues with this order.',
    stopped: 'Stopped. This is the order once mining starts.',
};
const queueStateText = () => QUEUE_STATE_TEXT[queueState()] ?? '';

// Every skip_code of src/selection.py; an unknown one shows the game. The page never reads the English skip_reason.
const SKIP_TEXT = {
    no_live_channel: 'Passed over: no live channel',
    cooldown: 'Passed over: channels on cooldown',
    live_blocked: 'Passed over: all live channels are blocked',
    other_category: 'Passed over: live, but not in {game}',
    lookup_failed: 'Passed over: channel lookup failed',
    search_refused: 'Passed over: Kick refused the channel search',
    pick_elsewhere: 'Passed over: your pick is live in another campaign',
    follow_elsewhere: 'Passed over: a followed channel is live in another campaign',
    uncredited: 'Passed over: earned no minutes, tried again later',
    game_not_listed: 'This game is not on your list',
    channels_blocked: 'You blocked all its channels',
    rewards_ignored: 'You ignore every reward that is left',
    link: 'Not mined: your {sponsor} account is not linked',
    refused: 'Kick refused a claim',
};

const skipText = (code, c) => SKIP_TEXT[code].replace('{game}', () => c.game || 'its game').replace('{sponsor}', () => c.organization || 'sponsor');

// Why a row stands where it does, as [tone, text]. Amber only when the owner must act or a reward is lost.
function queueNote(c, q) {
    // The settings are saved before the watch ends, so a paused state can still carry the last search's reasons.
    // The one about minutes that never came is older than that, and says why the row has no number.
    if ((!queueState() || c.skip_code === 'uncredited') && Object.hasOwn(SKIP_TEXT, c.skip_code)) {
        return [['link', 'refused'].includes(c.skip_code) ? 'warn' : 'muted', skipText(c.skip_code, c)];
    }
    if (!q) return null;
    if (!q.can_finish) return ['warn', `Will not finish: needs ${span(q.required - q.minutes)}`];
    if (q.at_risk) {
        if (q.watching && !queueState()) return ['muted', `Fine while ${q.blocker ? `${q.blocker} has` : 'the campaigns above it have'} no live channel`];
        return ['warn', (q.reach ? `Reaches only ${q.reach}` : 'Reaches no reward') + (q.blocker ? `: ${q.blocker} goes first` : ' before it ends')];
    }
    return q.urgent ? ['muted', 'Moved up: ends soon'] : null;
}
// The second line of a row as [tone, text]; two only for a watched row with a note.
function queueReason(c, q) {
    const note = queueNote(c, q);
    if (q?.watching && !queueState()) {
        const now = ['', lost ? watchingText() : 'Watching now'];
        return note ? [now, note] : [now];
    }
    return [note ?? ['muted', c.game || '']];
}

function svgNode(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
    return node;
}

// One line for all rewards, because Kick keeps one watch-time counter per campaign. A tick is a reward.
function rewardTrack(c) {
    const max = Math.max(0, ...c.rewards.map(r => r.required));
    if (!max) return null;
    // Kick may no longer report the minutes of a claimed reward.
    const done = Math.min(max, Math.max(...c.rewards.map(r => r.claimed ? r.required : r.minutes)));
    const claimed = c.rewards.filter(r => r.claimed).length;
    const node = el('div', null, { class: 'track', role: 'img', 'aria-label': `${claimed} of ${c.rewards.length} rewards claimed, ${done} of ${max} min watched` });
    const svg = svgNode('svg', { 'aria-hidden': 'true', focusable: 'false' });
    const at = minutes => (minutes / max * 100).toFixed(2) + '%';
    svg.append(svgNode('rect', { class: 'bed', y: 2, height: 4, width: '100%' }), svgNode('rect', { class: 'done', y: 2, height: 4, width: at(done) }));
    const ends = c.ends_at ? Date.parse(c.ends_at) : NaN;
    if (ends > Date.now() && campaignState(c) !== 'expired') {  // dashed: what no longer fits, as can_finish in src/selection.py
        const from = Math.max(Date.now(), c.starts_at ? Date.parse(c.starts_at) : 0);
        const reach = done + (ends - from + FINISH_GRACE_MS) / 60000;
        if (reach < max) svg.append(svgNode('line', { class: 'miss', x1: at(reach), x2: '100%', y1: 4, y2: 4 }));
    }
    for (const r of c.rewards.length > 8 ? [] : c.rewards) {
        if (r.required < max) svg.append(svgNode('rect', { class: done >= r.required ? 'tick got' : 'tick', x: at(r.required), width: 2, height: 8 }));
    }
    node.append(svg);
    return node;
}

function starButton(c) {
    const star = el('button', null, {
        type: 'button', class: 'star', 'aria-label': 'Mine first: ' + c.name, title: 'Mine first', 'aria-pressed': String(c.preferred), 'data-fk': 'star' + c.id,
    });
    star.append(icon('star'));
    star.addEventListener('click', async () => {
        if (star.getAttribute('aria-disabled') === 'true') return;  // the first press is still being saved
        const notice = starNotice = { id: c.id, rev: Infinity };
        const saved = await saveCampaign(c, { preferred: star.getAttribute('aria-pressed') !== 'true' }, star);
        if (starNotice !== notice) return;  // a newer press
        if (!saved) { starNotice = null; return; }
        notice.rev = minSettingsRev;
        tellStar();
    });
    return star;
}
// A star moves its row, so the notice bar says where it went: once, with the first state that was made after the save.
let starNotice = null;  // { id, rev }: rev is the save's revision, Infinity until the server answered
function tellStar() {
    if (!starNotice || current.miner.settings_rev < starNotice.rev) return;
    const place = current.queue.findIndex(q => q.id === starNotice.id) + 1;
    starNotice = null;
    notify(place ? `Now number ${place} in the queue` : 'Saved');
}

const rewardOf = (c, q) => c.rewards.find(r => r.name === q.reward && r.required === q.required);
// `q` is the campaign's queue row, if it has one. `name` is the element that holds the name.
// Inventory has other words for some groups: `reason` as from queueReason, `what` for the middle column, `gift` for the
// reward in the picture (null: none), no star, and `side`, the switch after it.
function campaignRow(c, q, { place, name, reason = queueReason(c, q), what: words, gift = q && rewardOf(c, q), star = true, side }) {
    const row = el('div', null, { class: 'row' + (q?.watching && !queueState() ? ' now' : '') + (q?.watching && earns() ? ' watching' : '') });
    const why = el('p', null, { class: 'why' });
    if (q?.watching && !queueState()) why.append(mark('play', earns() ? 'live' : ''));
    reason.forEach(([tone, text], i) => why.append(...(i ? ['. '] : []), el('span', text, { class: tone })));
    const who = el('div', null, { class: 'who' });
    who.append(name, why);
    const what = el('div', null, { class: 'what' });
    const track = words ? null : rewardTrack(c);
    what.append(...(words ?? [el('p', q.reward), el('p', `${span(q.required - q.minutes)} to go`.replaceAll(' ', NB), { class: 'togo' })]), ...(track ? [track] : []));
    const state = campaignState(c), upcoming = state === 'upcoming';
    const at = upcoming ? c.starts_at : c.ends_at;
    const minutes = (time(at) - Date.now()) / 60000;
    const left = upcoming ? `Starts in ${span(minutes)}` : c.status !== 'active' || minutes < 0 ? 'Ended' : at && `${span(minutes)} left`;
    const when = el('div', null, { class: 'when', title: [['Starts', c.starts_at], ['Ends', c.ends_at]].filter(([, iso]) => iso).map(([word, iso]) => `${word} ${new Date(iso).toLocaleString()}`).join('\n') });
    if (left) when.append(el('p', left));
    when.append(el('p', c.ends_at ? dayOf(at) : 'No end date', { class: 'date' }));
    const art = gift === null ? el('span', null, { class: 'gift' }) : picture(gift?.image_url, 40, 40, 'gift');
    row.append(el('span', place, { class: 'pos' }), picture(c.game_image, 48, 64, 'cover'), who, art, what, when);
    if (star) row.append(starButton(c));
    if (side) row.append(side);
    return row;
}

const QUEUE_ROWS = 5;
let queueAll = false;  // "Show more" was pressed; not stored
function renderQueue() {
    const { queue } = current;
    const line = $('queue-state'), text = queue.length ? queueStateText() : '';
    setText(line, text);
    line.hidden = !text;
    $('queue-empty').hidden = queue.length > 0;
    const off = current.campaigns.some(c => !c.enabled && ['active', 'upcoming'].includes(campaignState(c)));
    setText($('queue-empty'), off ? 'Nothing is queued. Switch on a campaign in Inventory.' : 'Nothing is queued.');
    const rows = queueAll ? queue : queue.slice(0, QUEUE_ROWS);
    const key = JSON.stringify([rows, rows.map(q => campaignById(q.id)), queueState(), lost, lost && lastStateAt, earns(), Math.floor(Date.now() / 60000)]);
    fill('queue-list', key, () => rows.map((q, i) => {
        const name = el('a', null, { class: 'row-name', href: '#inventory/' + encodeURIComponent(q.id), title: q.name, 'data-fk': 'q:' + q.id });
        name.append(el('span', q.name));
        const li = el('li');
        li.append(campaignRow(campaignById(q.id), q, { place: i + 1, name }));
        return li;
    }));
    const more = $('queue-more'), extra = queue.length - QUEUE_ROWS;
    if (extra <= 0 && document.activeElement === more) $('queue-title').focus({ preventScroll: true });
    more.hidden = extra <= 0;
    setText(more, queueAll ? 'Show fewer' : `Show ${extra} more`);
    more.setAttribute('aria-expanded', String(queueAll));
}
$('queue-more').addEventListener('click', () => {
    queueAll = !queueAll;
    renderQueue();
    $('queue-more').scrollIntoView({ block: 'nearest' });  // fewer rows can leave the button above the window
});

// ---- Starting soon: campaigns that start within a week, at the end of the queue card.
// What the owner can still do about one before it starts; the link test mirrors link_reason in src/selection.py.
function startWarning(c) {
    if (!c.enabled) return '';
    if (!current.miner.mine_unlinked && (c.connect_url || (c.link_url && ['unlinked', 'owner_unlinked'].includes(c.link_state)))) {
        return `Link your ${c.organization || 'sponsor'} account first`;
    }
    const part = !c.can_finish ? 'the first reward' : c.finish && !c.finish.will_finish ? 'later rewards' : '';
    return part && c.ends_at ? `Runs ${span((time(c.ends_at) - time(c.starts_at)) / 60000)}: ${part} will not finish` : '';
}

function renderUpNext() {
    const soon = Date.now() + UPNEXT_DAYS * 864e5;
    const list = current.campaigns.filter(c => campaignState(c) === 'upcoming' && c.starts_at && new Date(c.starts_at) <= soon)
        .sort((a, b) => time(a.starts_at) - time(b.starts_at));
    $('upnext').hidden = !list.length;
    const rows = list.map(c => [c, timeLeft(c.starts_at).replace(/ left$/, ''), startWarning(c)]);
    const key = JSON.stringify([current.miner.mine_unlinked, rows.map(([c, left, warning]) => [c.id, c.name, c.game, c.game_image, c.starts_at, left, warning])]);
    fill('upnext-list', key, () => rows.map(([c, left, warning]) => {
        const what = el('div'), when = el('div', null, { class: 'when', title: 'Starts ' + new Date(c.starts_at).toLocaleString() });
        what.append(el('b', c.name), el('p', c.game, { class: 'small muted' }));
        if (warning) what.append(el('p', warning, { class: 'small warn' }));
        when.append(el('p', left === 'ended' ? 'now' : 'in ' + left), el('p', clockAt(c.starts_at), { class: 'small muted' }));
        const item = el('li');
        item.append(picture(c.game_image, 48, 64, 'cover'), what, when);
        return item;
    }));
}

// ---- Sponsor accounts: one account-link button per sponsor with an active or upcoming campaign.
function renderSponsors() {
    const groups = new Map();
    for (const c of current.campaigns) {
        if (!c.organization || !['active', 'upcoming'].includes(campaignState(c)) || !safeUrl(c.link_url)) continue;
        const group = groups.get(c.organization) || { name: c.organization, campaigns: [], waiting: false };
        group.campaigns.push(c);
        group.waiting ||= Boolean(safeUrl(c.connect_url));
        groups.set(c.organization, group);
    }
    const list = [...groups.values()].sort((a, b) => b.waiting - a.waiting || a.name.localeCompare(b.name));
    for (const group of list) group.campaigns.sort(compareCampaigns);
    $('sponsors').hidden = !list.length;
    const waits = list.filter(g => g.waiting).length;
    setText($('sponsors-count'), plural(list.length, 'sponsor') + (waits ? `, ${plural(waits, 'claim')} waiting` : ''));
    const key = JSON.stringify(list.map(g => [g.name, g.waiting, g.campaigns.map(c => [c.id, c.name, c.game, c.link_url])]));
    fill('sponsors-body', key, () => list.map(group => {
        const item = el('li');
        const head = el('div', null, { class: 'sponsor-head' });
        head.append(el('strong', group.name));
        if (group.waiting) head.append(marked('warning', 'warn', 'Claim waiting'));
        const link = newTabLink(`Link ${group.name} account`, safeUrl(group.campaigns[0].link_url), { class: 'button', 'data-fk': 'sp' + group.name });
        link.append(icon('ext'));
        head.append(link);
        const names = el('ul', null, { class: 'muted' });
        for (const c of group.campaigns) names.append(el('li', c.game ? `${c.name} (${c.game})` : c.name));
        item.append(head, names);
        return item;
    }));
}

// ---- History: every claimed drop, fetched when the page opens and when the count changes.
// historyKey is "count|newest at" as the server reports it: at the 1000 cap the count stays put but the newest entry changes.
let historyRows = [], historyKey = null, historyError = false, historyPending = false;

async function loadHistory() {
    if (historyPending) return;  // the next state push fetches again if the data moved meanwhile
    historyPending = true;
    if (historyKey === null) setHistoryStatus('Loading history\u2026');
    try {
        const response = await fetch('/api/history', { cache: 'no-store' });
        if (!response.ok) throw new Error(String(response.status));
        const data = await response.json();
        const claims = data.claims || [];
        const known = new Map(historyRows.map(c => [c.key, c]));  // an unchanged claim keeps its parsed date and its table row
        historyRows = claims.map(claim => {
            const key = JSON.stringify(claim), old = known.get(key), when = new Date(claim.at);
            known.delete(key);  // two equal claims are two rows
            return old ?? { ...claim, key, when, day: localDay(when) };
        }).sort((a, b) => b.when - a.when);
        historyKey = `${claims.length}|${claims[0]?.at || ''}`;
        historyError = false;
    } catch (_) {
        historyError = true;
        historyRows = [];
        historyKey = null;
    } finally {
        historyPending = false;
    }
    renderHistory();
}

function setHistoryStatus(text, retry) {
    const box = $('history-status');
    if (box.textContent !== text || Boolean(box.querySelector('button')) !== Boolean(retry)) {
        const hadFocus = box.contains(document.activeElement);  // Retry is replaced below
        box.replaceChildren(text);
        if (hadFocus) box.focus({ preventScroll: true });
        if (retry) {
            const button = el('button', 'Retry', { type: 'button' });
            button.addEventListener('click', loadHistory);
            box.append(' ', button);
        }
    }
}

const pad = n => String(n).padStart(2, '0');
const localDay = date => `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;

// An opened case has no game; it is shown, filtered and totalled as "Case".
const historyGame = c => c.game || (c.source === 'case' ? 'Case' : '');
const historyReward = c => c.source === 'case' && c.reward === 'see kick.com' ? 'Reward shown on kick.com' : c.reward;

function historyFiltered() {
    const game = $('history-game').value.trim().toLowerCase();
    const since = $('history-since').value;  // yyyy-mm-dd, compared with the viewer's local date
    return historyRows.filter(c => (!game || historyGame(c).toLowerCase().includes(game))
        && (!since || c.day >= since));
}

// Kick drops FAQ: an item can take up to 10 minutes to arrive after a claim.
const DELIVERY_WINDOW = 10 * 60 * 1000;
// Made once: a new format for each of a thousand rows is slow.
const DAY = { weekday: 'short', day: 'numeric', month: 'short' };
const DAY_FORMAT = new Intl.DateTimeFormat([], DAY), YEAR_FORMAT = new Intl.DateTimeFormat([], { ...DAY, year: 'numeric' }), TIME_FORMAT = new Intl.DateTimeFormat([], { hour: '2-digit', minute: '2-digit' });
// The day stands out on its first row only, so the days can be counted at a glance.
function whenCell(iso, date, newDay) {
    const cell = el('td', null, { role: 'cell', class: 'c-when' }), time = stamp('', iso);
    if (isNaN(date)) time.append('Invalid Date');  // format() throws on an unreadable date
    else time.append(el('b', (date.getFullYear() === new Date().getFullYear() ? DAY_FORMAT : YEAR_FORMAT).format(date), { class: newDay ? '' : 'same' }), ' ', TIME_FORMAT.format(date));
    cell.append(time);
    return cell;
}
let deliveryTimer;
// The delivery note of a fresh claim goes when its window is over; a hidden tab catches up when it shows again.
function deliveryOver() {
    if (page !== 'history') return;  // opening the page draws it
    if (document.hidden) document.addEventListener('visibilitychange', deliveryOver, { once: true });
    else renderHistory();
}

function historyRow(c, fresh, newDay) {
    const row = el('tr', null, { role: 'row' });
    const cellOf = (content, cls) => el('td', content, { role: 'cell', class: cls });
    const when = whenCell(c.at, c.when, newDay);
    // Rewards claimed outside the miner are stored with the time the miner first saw them.
    if (c.source === 'kick') when.append(el('small', 'First seen'));
    const cell = cellOf(null, 'c-drop');
    const drop = el('div', null, { class: 'drop' });
    drop.append(picture(c.image, 48, 48, 'gift'));
    const words = el('span', null, { class: 'drop-text' });
    words.append(el('span', historyReward(c)));
    if (fresh) words.append(el('small', 'Delivery can take up to 10 minutes'));
    drop.append(words);
    cell.append(drop);
    const minutes = cellOf(c.minutes ?? '\u2014', `num c-min${c.minutes == null ? ' none' : ''}`);
    if (c.minutes != null) minutes.append(el('span', ' min', { class: 'unit' }));
    row.append(when, cell, cellOf(historyGame(c) || '\u2014', `c-game${historyGame(c) ? '' : ' none'}`), cellOf(c.campaign, 'c-camp'), minutes);
    return row;
}

function renderHistory() {
    clearTimeout(deliveryTimer);
    let soonest = Infinity;
    const rows = historyFiltered();
    const filtered = Boolean($('history-game').value.trim() || $('history-since').value);
    const total = filtered ? `${rows.length} of ${historyRows.length} drops` : `Total drops: ${rows.length}`;
    $('history-clear').hidden = !filtered;
    if ($('history-total').textContent !== total) $('history-total').textContent = total;
    if (historyError) setHistoryStatus('Could not load the history.', true);
    else if (historyKey === null) setHistoryStatus('Loading history\u2026');
    else if (!historyRows.length) setHistoryStatus('Nothing claimed yet. Finished rewards are listed here.');
    else if (!rows.length) setHistoryStatus('No drops match these filters.');
    else setHistoryStatus('');
    $('history-export').setAttribute('aria-disabled', String(!rows.length));
    $('history-table').closest('.table-wrap').hidden = !rows.length;
    let day;
    for (const c of rows) {
        const newDay = c.day !== day;  // compared with the row above it, which a filter can take away
        day = c.day;
        const left = c.source === 'miner' ? DELIVERY_WINDOW - (Date.now() - c.when) : 0, fresh = left > 0;
        if (fresh) soonest = Math.min(soonest, left);
        if (!c.row || c.fresh !== fresh || c.newDay !== newDay) Object.assign(c, { row: historyRow(c, fresh, newDay), fresh, newDay });  // a kept row is not built again while filtering
    }
    $('history-body').replaceChildren(...rows.map(c => c.row));
    // setTimeout fires at once above 2**31-1 ms (about 24.8 days); the next render reschedules.
    if (soonest < Infinity) deliveryTimer = setTimeout(deliveryOver, Math.min(soonest + 1000, 2 ** 31 - 1));
    renderStats(rows);
}

// Drops and minutes per game, only while Stats is open.
function renderStats(rows) {
    if (!$('history-stats').open) return;
    const perGame = new Map();
    for (const c of rows) {
        const name = historyGame(c) || 'Unknown game';
        const g = perGame.get(name) || { drops: 0, minutes: 0, campaigns: new Map() };
        g.drops += 1;
        // Kick keeps one watch-time counter per campaign: its longest reward holds the minutes of the others.
        const id = c.campaign_id ?? c.campaign, before = g.campaigns.get(id) || 0, most = Math.max(before, c.minutes || 0);
        g.minutes += most - before;
        g.campaigns.set(id, most);
        perGame.set(name, g);
    }
    const stats = el('table', null, { class: 'history stats' });
    stats.append(el('caption', 'Drops and minutes per game', { class: 'sr-only' }));
    const head = el('tr');
    head.append(...['Game', 'Drops', 'Minutes'].map((t, i) => el('th', t, { scope: 'col', class: i ? 'num' : '' })));
    stats.append(el('thead'), el('tbody'));
    stats.tHead.append(head);
    for (const [game, g] of [...perGame].sort((a, b) => b[1].drops - a[1].drops || a[0].localeCompare(b[0]))) {
        const row = el('tr');
        row.append(el('td', game), el('td', g.drops, { class: 'num' }), el('td', g.minutes, { class: 'num' }));
        stats.tBodies[0].append(row);
    }
    $('history-stats-body').replaceChildren(rows.length ? stats : el('p', 'No drops to total.', { class: 'muted' }));
}
$('history-stats').addEventListener('toggle', () => renderStats(historyFiltered()));

// One place for CSV escaping: quotes doubled, formula-looking cells get a leading apostrophe.
function csvCell(value) {
    let text = String(value ?? '');
    if (/^[=+\-@\t\r]/.test(text)) text = "'" + text;
    return /[",\n\r]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
}

function toCsv(rows) {
    const lines = [['Date and time', 'Date kind', 'Drop', 'Game', 'Campaign', 'Minutes', 'Claimed on Kick']];
    for (const c of rows) {
        lines.push([isNaN(c.when) ? c.at : `${c.day} ${pad(c.when.getHours())}:${pad(c.when.getMinutes())}`,
            c.source === 'kick' ? 'first_seen' : 'claimed', historyReward(c), historyGame(c), c.campaign, c.minutes ?? '', c.source === 'kick' ? 'yes' : 'no']);
    }
    return '\ufeff' + lines.map(line => line.map(csvCell).join(',')).join('\r\n') + '\r\n';
}

function saveBlob(blob, name) {
    const url = URL.createObjectURL(blob);
    const link = el('a', null, { href: url, download: name });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
}

function exportCsv() {
    if ($('history-export').getAttribute('aria-disabled') === 'true') return;
    saveBlob(new Blob([toCsv(historyFiltered())], { type: 'text/csv;charset=utf-8' }), `kickdropfarmer-history-${localDay(new Date())}.csv`);
}

// The level token of the log format in src/__main__.py: "<date> <time> LEVEL name: message".
function logLevelOf(line) {
    if (/^\S+ \S+ (ERROR|CRITICAL) /.test(line)) return 'error';
    return /^\S+ \S+ WARNING /.test(line) ? 'warn' : 'info';
}

// "2025-01-01 12:00:00,000 WARNING dev: message" -> "12:00:00", "Warning: message"; the download keeps the raw line.
const LOG_LINE = /^\S+ (\d{2}:\d{2}:\d{2})\S* \S+ \S+?: ([\s\S]*)$/;
const LOG_WORD = { error: 'Error: ', warn: 'Warning: ' };
function logLine(line) {
    const level = logLevelOf(line), m = LOG_LINE.exec(line);
    const node = el('span', null, { 'data-level': level, ...(level === 'error' && { class: 'bad' }) });
    node.append(...(m ? [el('time', m[1] + ' '), (LOG_WORD[level] ?? '') + m[2]] : [line]));
    return node;
}

function setLogStatus(text) {
    const box = $('log-status');
    if (box.textContent === text) {
        // The same message again is not announced: empty the live region, then refill it.
        if (!text) return;
        box.textContent = '';
        requestAnimationFrame(() => { box.textContent = text; });
        return;
    }
    box.textContent = text;
}

// One span per line, kept across updates so a text selection survives a new line.
let logOld = [];       // the lines that have a span, in order
let logSpans = [];
let logShownLevel = null;
const logEmpty = el('span', null, { class: 'muted' });

// True when old.slice(s) is the start of lines, i.e. the log scrolled by s lines.
const logShifted = (old, lines, s) => old.length - s <= lines.length && old.slice(s).every((line, i) => line === lines[i]);

function renderLog(lines) {
    logLines = lines;
    const log = $('log');
    let s = 0;  // s = old.length always fits (Clear log, reconnect, first fill): every span is rebuilt
    while (!logShifted(logOld, lines, s)) s++;
    const fresh = lines.slice(logOld.length - s);
    if (!s && !fresh.length && logShownLevel === logLevel) return;
    for (const chip of document.querySelectorAll('#log-filters button')) chip.setAttribute('aria-pressed', String(chip.dataset.level === logLevel));
    const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
    for (const span of logSpans.splice(0, s)) span.remove();
    const spans = fresh.map(logLine);
    log.append(...spans);
    logSpans.push(...spans);
    logOld = lines;
    logShownLevel = logLevel;
    let visible = 0;
    for (const span of logSpans) {
        const hide = logLevel !== 'all' && logLevel !== span.dataset.level;
        if (span.hidden !== hide) span.hidden = hide;
        if (!hide) visible++;
    }
    if (visible) logEmpty.remove();
    else {
        const text = lines.length ? 'No lines at this level.' : 'No log lines yet.';
        if (logEmpty.textContent !== text) logEmpty.textContent = text;
        if (logEmpty.parentNode !== log) log.prepend(logEmpty);
    }
    if (atBottom) log.scrollTop = log.scrollHeight;
}

// Under 900 px Channels and Log fold behind their heading (styles.css). What the owner chose is kept in kdm.folds.
function setFold(name, open, store = true) {
    const button = document.querySelector(`[aria-controls="${name}-body"]`);
    button.closest('.fold').classList.toggle('open', open);
    button.setAttribute('aria-expanded', String(open));
    if (store) remember('kdm.folds', { ...stored('kdm.folds'), [name]: open });
    if (open && name === 'log') $('log').scrollTop = $('log').scrollHeight;  // lines that came while folded left it at the top
}
for (const name of ['channels', 'log']) {
    const button = document.querySelector(`[aria-controls="${name}-body"]`);
    button.addEventListener('click', () => setFold(name, button.getAttribute('aria-expanded') !== 'true'));
    setFold(name, stored('kdm.folds')[name] === true, false);
}
// A wider window shows a folded log without setFold.
matchMedia('(min-width: 900px)').addEventListener('change', event => {
    if (event.matches && !$('log-body').closest('.fold').classList.contains('open')) $('log').scrollTop = $('log').scrollHeight;
});

$('log-filters').addEventListener('click', event => {
    const chip = event.target.closest('button');
    if (!chip || !LOG_LEVELS.includes(chip.dataset.level)) return;
    logLevel = chip.dataset.level;
    remember('kdm.log', { level: logLevel });
    setLogStatus('');
    renderLog(logLines);
    $('log').scrollTop = $('log').scrollHeight;
});
$('log-download').addEventListener('click', () => {
    if (!logLines.length) return setLogStatus('There are no log lines to download.');
    saveBlob(new Blob([logLines.join('\n') + '\n'], { type: 'text/plain;charset=utf-8' }), `kickdropfarmer-log-${localDay(new Date())}.txt`);
    setLogStatus('');
});
$('log-clear').addEventListener('click', async event => {
    if (!confirm('Clear the log for everyone who uses this dashboard? This cannot be undone.')) return;
    if (await post('/api/logs/clear', undefined, event.currentTarget)) setLogStatus('Log cleared.');
});

// Desktop login helper: the server makes a one-time code; the PC runs scripts/login_helper.py with it.
async function startHelper(event) {
    const button = event.currentTarget, out = $('kick-helper-result');
    if (button.getAttribute('aria-disabled') === 'true') return;
    button.setAttribute('aria-disabled', 'true');
    try {
        const response = await fetch('/api/session/helper', { method: 'POST' });
        if (!response.ok) throw new Error(String(response.status));
        const { code, expires_in: seconds } = await response.json();
        out.replaceChildren(
            el('p', null, { class: 'muted' }),
            el('p', 'Code: '),
            el('p', 'Run this on your PC:'),
            el('pre', `uv run python scripts/login_helper.py ${location.origin}`, { class: 'code' }),
        );
        out.children[0].textContent = `The code works once and for ${Math.round(seconds / 60)} minutes. A new click replaces it.`;
        out.children[1].append(el('strong', code, { class: 'code' }));
    } catch (error) {
        out.replaceChildren(el('p', 'Could not get a code. Set a dashboard password first, then try again.', { class: 'error' }));
    } finally {
        button.removeAttribute('aria-disabled');
    }
}
$('kick-helper-start').addEventListener('click', startHelper);

// state.session comes from the server; an older server sends none, or no signed_in.
const hasSession = state => state.miner.state !== 'needs_login' && state.session?.signed_in !== false;
// needsLogin: the sign-in panel is on Main. Paused and stopped come first in the miner, so without a session the panel can also be here.
function renderSession(session, needsLogin) {
    const out = $('kick-signed-out'), where = needsLogin ? 'main' : hasSession(current) ? '' : 'here';
    if ((out.dataset.where ?? '') !== where) {
        out.dataset.where = where;
        out.replaceChildren(...(where === 'main' ? ['Signed out. ', el('a', 'Sign in on Main', { href: '#main' })]
            : where ? ['Signed out. Use Replace the session below, or resume mining for the sign-in window on Main.'] : []));
        out.hidden = !where;
    }
    if (where) session = null;
    const when = session?.expires ? new Date(session.expires) : null;
    const soon = when && when - Date.now() < 3 * 24 * 3600 * 1000;
    const expiry = $('kick-session-expiry');
    const verb = when && when <= Date.now() ? 'Session expired on' : 'Signed in. Session expires';
    setText(expiry, !session ? '' : when ? `${verb} ${when.toLocaleString()}.` : 'Signed in. Session expiry: unknown.');
    expiry.classList.toggle('warn', Boolean(soon));
    expiry.classList.toggle('muted', !soon);
    setText($('kick-session-check'), session?.check ? `Last check: ${session.check}` : '');
}

// What the Settings menu says under each name: section -> [text, tone]. The first match wins.
function settingsSummaries({ miner, discord, session }, authEnabled, now) {
    const day = (when, year) => when.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', ...year });
    const some = (list, word) => `${list.length || 'no'} ${word}${list.length === 1 ? '' : 's'}`;
    const { game_order: games, idle_channels: ranked } = miner;
    const order = miner.mining_order === 'ending_soonest' ? 'Ending soonest first' : !games.length ? 'No list, by end time'
        : games[0].name + ' first' + (games.length > 1 ? `, then ${games.length - 1} more` : '');
    const skip = `${some(miner.blocked_channels, 'channel')}, ${some(miner.ignored_rewards, 'reward')}`;
    const events = Object.values(discord.events), chosen = events.filter(Boolean).length;
    const ends = session?.expires ? new Date(session.expires) : null;
    return {
        mining: [order + (miner.unlisted === 'skip' && games.length ? ', only my list' : ''), ''],
        skip: [skip[0].toUpperCase() + skip.slice(1), ''],
        idle: [(!miner.idle_watch ? 'Off' : ranked.length ? `On, ${ranked.length} ranked` : 'On, follows only') + (miner.open_cases ? '. Cases opened' : '. Cases not opened'), ''],
        discord: discord.configured && discord.failing ? [`Webhook rejected (${discord.failing})`, 'warn']
            : !discord.configured ? ['No webhook, nothing is sent', '']
            : [chosen ? `On, ${chosen} of ${events.length} messages` : 'On, no messages chosen', ''],
        kick: !hasSession({ miner, session }) ? ['Signed out', 'bad']
            : !ends ? ['Signed in, expiry unknown', '']
            : ends <= now ? ['Session expired', 'warn']
            : ends - now < 3 * 24 * 3600 * 1000 ? ['Session ends ' + day(ends), 'warn']
            : ['Signed in until ' + day(ends, { year: 'numeric' }), ''],
        password: authEnabled === null ? ['', ''] : authEnabled ? ['Password set', ''] : ['No password set', 'warn'],
    };
}
function renderSummaries() {
    if (!current) return;
    for (const [section, [text, tone]] of Object.entries(settingsSummaries(current, dashboardAuth.enabled, Date.now()))) {
        const value = $('sum-settings-' + section);
        setText(value, text);
        value.dataset.tone = tone;
    }
}
document.addEventListener('kdm-auth', renderSummaries);

// One status for session and miner, from the same verdict as the card. #status is a live region: it is written only when it changed, or every push re-announces it.
function showStatus(v) {
    setText($('status-badge'), v.pill);
    if ($('status').dataset.kind === v.kind) return;
    $('status').dataset.kind = v.kind;
    $('status').querySelector('.mark').replaceWith(mark(STATE_MARK[v.kind], v.tone));
}
function renderHeader(miner, v) {
    showStatus(v);
    if (!kept('refreshed')) {
        drawnFrom.refreshed = current;
        const refreshed = $('refreshed');
        // The miner refreshes every 5 minutes, so 15 without one means that Kick does not answer.
        const old = miner.last_refresh ? Math.floor((Date.now() - new Date(miner.last_refresh)) / 60000) : 0;
        const late = old >= 15 && !['login', 'paused', 'stopped'].includes((v.base ?? v).kind);
        setText($('refreshed-label'), late ? 'Campaigns not checked for' : 'Campaigns checked');
        $('refreshed-label').parentNode.classList.toggle('late', late);
        setText(refreshed, late ? span(old) : miner.last_refresh ? ago(miner.last_refresh) : 'never');
        refreshed.dateTime = miner.last_refresh || '';
        refreshed.title = miner.last_refresh ? new Date(miner.last_refresh).toLocaleString() : '';
    }
    const toggle = miningButton($('toggle'));
    toggle.classList.toggle('primary', !miner.mining_enabled || isPaused());  // the one primary button of the page
    toggle.disabled = false;  // only the markup's initial disabled state; in-flight requests use aria-disabled
}

let placedFor = null;  // needsLogin at the last placement
function placeLoginPanel(needsLogin) {
    if (needsLogin === placedFor) return;
    placedFor = needsLogin;
    // One sign-in panel: prominent under the main card while signed out, in Settings otherwise.
    const panel = $('login');
    const slot = needsLogin ? $('now').parentNode : $('settings-kick-slot');
    const hadFocus = panel.contains(document.activeElement);  // moving the panel drops the focus
    $('login-title').hidden = !needsLogin;  // the summary of the fold names the panel
    $('kick-replace').hidden = needsLogin;
    if (needsLogin ? panel.previousElementSibling !== $('now') : panel.parentNode !== slot) {
        needsLogin ? $('now').after(panel) : slot.append(panel);
        panel.hidden = false;
        // In Settings it lands in a fold that may be closed, so its summary takes the focus.
        const next = needsLogin ? $('login-title') : $('kick-replace').firstElementChild;
        if (hadFocus) (next.checkVisibility() ? next : $('content')).focus({ preventScroll: true });
    }
    panel.hidden = false;
    $('kick-helper-title').textContent = needsLogin ? 'Or sign in with the desktop helper' : 'With the desktop helper';
    $('kick-token-title').textContent = needsLogin ? 'Or paste your Kick session token' : 'With a session token';
}

function setLost(value) {
    lost = value;
    document.body.classList.toggle('stale', Boolean(lost));
    if (!lost) return;
    if (!current) return showStatus({ ...LOST[lost], kind: lost });  // the page opened without a connection: only the header is there to say so
    const v = verdict();
    renderHeader(current.miner, v);
    if (page === 'main') { renderNow(v); renderChannels(); renderQueue(); }
    renderCampaigns();
}
function connectionLost() {
    if (lost) return;
    setLost('reconnecting');
    lostTimer = setTimeout(() => setLost('offline'), 5000);
}

// The header and, on the open page, what follows the clock. Once a minute this runs without a new state.
function renderTick() {
    const { miner, session, claims_count: claimsCount, claims_latest: claimsLatest } = current;
    const v = verdict();
    renderHeader(miner, v);
    if (page === 'settings') { renderSession(session, miner.state === 'needs_login'); renderSummaries(); }
    if (page === 'main') { renderNow(v); renderHealth(v); renderQueue(); renderUpNext(); }
    if (page === 'inventory') { renderCampaigns(); renderSponsors(); }
    if (page === 'history' && !historyError && `${claimsCount}|${claimsLatest}` !== historyKey) loadHistory();
}

// Only the open page is drawn: showPage draws the next one when it opens.
function render(state) {
    if (state !== current) lastStateAt = Date.now();
    current = state;
    dirtyWhileHidden = false;
    const { miner, login, logs } = state;
    const needsLogin = miner.state === 'needs_login';
    renderTick();
    placeLoginPanel(needsLogin);
    loginPanel.update(login, !needsLogin, hasSession(state));
    $('pause-btn').hidden = !miner.mining_enabled || isPaused() || needsLogin;
    if ($('pause-btn').hidden) closePause(false);
    $('main-grid').classList.toggle('needs-login', needsLogin);
    if (page === 'main') renderLog(logs);
    if (page === 'main' || pendingPick || pendingShown) renderChannels();  // the notice of a pick that is being tried shows on every page
    if (page === 'settings') {
        renderPriority();
        renderDiscord();
        for (const { id, key } of SWITCHES) if (!waiting[key]) $(id).checked = !!miner[key];
        renderLists();
        loadFollowed();
    }
    renderReload();
    setText($('version'), 'Version ' + state.version);
    tellStar();
    focusCampaign();
}

// ---- Pause menu: a disclosure button with a row of choices below the header.
const pauseBtn = $('pause-btn'), pauseMenu = $('pause-menu');
function closePause(refocus) {
    if (pauseMenu.hidden) return;
    pauseMenu.hidden = true;
    pauseBtn.setAttribute('aria-expanded', 'false');
    if (refocus) pauseBtn.focus();
}
pauseBtn.addEventListener('click', () => {
    if (!pauseMenu.hidden) return closePause(true);
    pauseMenu.hidden = false;
    pauseBtn.setAttribute('aria-expanded', 'true');
    pauseMenu.querySelector('button').focus();
});
pauseMenu.addEventListener('click', async event => {
    const choice = event.target.closest('button');
    if (!choice) return;
    const { duration, minutes } = choice.dataset;  // a length, so the server's clock sets the end and a wrong clock here does not matter
    if (await post('/api/miner/pause', duration ? { duration } : { minutes: Number(minutes) }, choice, null, 'pause')) { closePause(false); $('toggle').focus(); }
    else if (!current.miner.mining_enabled) showError('Start mining first.', '/api/miner/start', choice);
});
document.addEventListener('keydown', event => {
    if (pauseMenu.hidden) return;
    if (event.key === 'Escape') { event.preventDefault(); closePause(true); return; }
    const items = [...pauseMenu.querySelectorAll('button')], at = items.indexOf(document.activeElement);
    if (at < 0 || !['ArrowDown', 'ArrowRight', 'ArrowUp', 'ArrowLeft'].includes(event.key)) return;
    event.preventDefault();
    items[(at + (/Down|Right/.test(event.key) ? 1 : items.length - 1)) % items.length].focus();
});
const outsidePause = event => { if (!pauseMenu.contains(event.target) && !pauseBtn.contains(event.target)) closePause(false); };
document.addEventListener('click', outsidePause);
document.addEventListener('focusin', outsidePause);

// ---- Reload campaigns: the answer is the next state push with a newer last_refresh.
let reloadSince;  // last_refresh at click time while a reload is pending, else undefined
let reloadTimer = 0;
function setReloadStatus(text) {
    const box = $('reload-status');
    if (box.textContent !== text) box.textContent = text;
}
function renderReload() {
    const at = current.miner.last_refresh;  // null: a restarted server without a list yet
    if (reloadSince === undefined || !at || at === reloadSince) return;
    reloadSince = undefined;
    clearTimeout(reloadTimer);
    setReloadStatus('Updated ' + ago(at));
    reloadTimer = setTimeout(() => setReloadStatus(''), 30000);
}
$('reload').addEventListener('click', async event => {
    const button = event.currentTarget;
    if (button.getAttribute('aria-disabled') === 'true') return;
    button.setAttribute('aria-disabled', 'true');
    clearTimeout(reloadTimer);
    setReloadStatus('Refreshing\u2026');
    retryImages();
    reloadSince = current ? current.miner.last_refresh : null;
    try {
        const response = await fetch('/api/campaigns/reload', { method: 'POST' });
        if (response.status === 429) {
            reloadSince = undefined;
            const wait = Number((await response.json()).retry_after) || 30;
            setReloadStatus(`Try again in ${wait}${NB}s`);
            reloadTimer = setTimeout(() => setReloadStatus(''), wait * 1000);
        } else if (!response.ok) {
            throw new Error(String(response.status));
        } else if (reloadSince !== undefined) {  // the new last_refresh may already have arrived
            // A stopped, paused or signed-out miner never refreshes: do not wait forever.
            reloadTimer = setTimeout(() => setReloadStatus('No new campaign list yet. Kick may not be answering, or the miner is stopped, paused or signed out.'), 20000);
        }
    } catch (_) {
        reloadSince = undefined;
        setReloadStatus('The reload failed. Try again.');
    } finally {
        button.removeAttribute('aria-disabled');
    }
});

// ---- Mining priority: every change is saved at once; the list re-renders from the saved copy.
// `change` gets the saved settings when its turn comes, so it adds to the click before it.
async function saveMining(change, control, focusKey, statusId = 'priority-status') {
    const saved = await inTurn('mining', async () => {
        say($(statusId), '');
        const { miner } = current, patch = change(miner), next = { ...miner, ...patch };
        if (JSON.stringify(next) === JSON.stringify(miner)) return true;  // such as a second click on Remove
        const body = { game_order: next.game_order, unlisted: next.unlisted, order: next.mining_order, mine_unlinked: next.mine_unlinked };
        const ids = games => games.map(g => g.id);
        const what = patch.game_order ? listChange(ids(miner.game_order), ids(patch.game_order)) : Object.keys(patch).join(' ');
        if (!await post('/api/settings/mining', body, control, null, what)) return false;
        Object.assign(current.miner, patch);
        return true;
    });
    renderPriority();
    if (!saved) return tellFailed(statusId, control);
    renderCampaigns();
    if (waiting.mining) return;  // the last click moves the focus and says Saved
    const moved = focusKey ? focusFk($('priority'), focusKey) : null;
    if (moved) { moved.focus(); moved.scrollIntoView({ block: 'nearest' }); }  // the focus alone does not scroll a button that already has it
    tellSaved(statusId);
}

// The list with the item at `at` one place up (-1) or down (1); the same list when it cannot move.
function shifted(list, at, by) {
    if (at < 0 || !(at + by in list)) return list;
    const next = list.slice();
    next.splice(at + by, 0, next.splice(at, 1)[0]);
    return next;
}

function priorityRow(game, index, order, games) {
    const item = el('li');
    const name = el('span', game.name, { class: 'gname' });
    name.append(el('span', games.get(game.id)?.count ? plural(games.get(game.id).count, 'campaign') : 'no campaign now', { class: 'muted' }));
    const actions = el('div', null, { class: 'row-actions' });
    const make = (iconName, label, key, disabled, run) => {
        const button = el('button', null, { type: 'button', class: 'icon-btn', 'aria-label': `${label} ${game.name}`, 'data-fk': key + game.id });
        button.append(icon(iconName));
        if (disabled) button.setAttribute('aria-disabled', 'true');
        button.addEventListener('click', () => { if (!disabled) run(button); });
        return button;
    };
    const edit = (change, button, focusKey) => saveMining(miner => ({ game_order: change(miner.game_order) }), button, focusKey);
    const move = (by, key) => button => edit(list => shifted(list, list.findIndex(g => g.id === game.id), by), button, key + game.id);
    actions.append(
        make('up', 'Move up', 'up', index === 0, move(-1, 'up')),
        make('down', 'Move down', 'down', index === order.length - 1, move(1, 'down')),
        make('close', 'Remove', 'rm', false, button => {
            const neighbour = order[index + 1] || order[index - 1];
            return edit(list => list.filter(g => g.id !== game.id), button, neighbour ? 'rm' + neighbour.id : 'add');
        }),
    );
    item.append(el('span', String(index + 1), { class: 'rank' }), picture(games.get(game.id)?.image, 36, 48, 'cover'), name, actions);
    return item;
}

function renderPriority() {
    const { game_order: order, unlisted, mining_order: miningOrder, mine_unlinked: mineUnlinked } = current.miner;
    const games = new Map();  // game id -> its name, cover and number of campaigns that have not ended
    for (const c of current.campaigns) {
        if (c.game_id == null) continue;
        const game = games.get(c.game_id) ?? { name: c.game || 'Game ' + c.game_id, image: c.game_image, count: 0 };
        if (['active', 'upcoming'].includes(campaignState(c))) game.count += 1;
        games.set(c.game_id, game);
    }
    fill('priority-list', JSON.stringify([order, order.map(g => games.get(g.id))]), () => order.map((g, i) => priorityRow(g, i, order, games)));
    $('priority-empty').hidden = order.length > 0 || unlisted === 'skip';
    $('mining-empty-skip').hidden = order.length > 0 || unlisted !== 'skip';
    const choices = [...games].map(([id, game]) => [id, game.name]).filter(([id]) => !order.some(g => g.id === id)).sort((a, b) => a[1].localeCompare(b[1]));
    const kept = $('priority-add').value;  // a rebuild would reset the choice
    fill('priority-add', JSON.stringify(choices), () => [el('option', choices.length ? 'Choose a game' : 'No other games in the campaigns', { value: '' }),
        ...choices.map(([id, name]) => el('option', name, { value: String(id) }))]);
    // An unknown value would leave the select blank, so a game that is no longer a choice falls back to the placeholder.
    $('priority-add').value = choices.some(([id]) => String(id) === kept) ? kept : '';
    if (waiting.mining) return;  // a choice that is being saved stays as it was clicked
    for (const radio of document.querySelectorAll('input[name=unlisted]')) radio.checked = radio.value === unlisted;
    for (const radio of document.querySelectorAll('input[name=mining-order]')) radio.checked = radio.value === miningOrder;
    $('mine-unlinked').checked = mineUnlinked;
}
$('priority-add-btn').dataset.fk = 'add';
$('priority-add-btn').addEventListener('click', event => {
    const select = $('priority-add'), id = Number(select.value);
    if (!select.value) { tell('priority-status', 'Choose a game first.', true); select.focus(); return; }
    const name = [...select.selectedOptions[0].textContent].slice(0, 100).join('');  // the server caps names at 100 characters
    const order = current.miner.game_order;
    if (order.length >= 200) return tell('priority-status', 'The list holds at most 200 games.', true);
    saveMining(({ game_order: list }) => ({ game_order: list.some(g => g.id === id) ? list : [...list, { id, name }] }), event.currentTarget, 'add');
});
const miningControl = (control, key, value, statusId) => control.addEventListener('change', () => {
    const wanted = value(control);  // read now: the next click can change it before its turn
    saveMining(() => ({ [key]: wanted }), control, null, statusId);
});
for (const radio of document.querySelectorAll('input[name=unlisted]')) miningControl(radio, 'unlisted', r => r.value, 'unlisted-status');
for (const radio of document.querySelectorAll('input[name=mining-order]')) miningControl(radio, 'mining_order', r => r.value, 'mining-status');
miningControl($('mine-unlinked'), 'mine_unlinked', box => box.checked, 'unlinked-status');

// ---- Switches saved at once (reward cases, daily session check, idle watch): the box returns to the saved state when the save fails.
// The idle channel list is in LISTS below.
function bindSwitch(id, path, key, statusId) {
    $(id).addEventListener('change', async event => {
        const box = event.currentTarget, enabled = box.checked;
        const saved = await inTurn(key, async () => {
            say($(statusId), '');
            if (!await post(path, { enabled }, box)) return false;
            current.miner[key] = enabled;
            return true;
        });
        if (waiting[key]) return;  // the last click decides
        box.checked = !!current.miner[key];
        if (saved) tellSaved(statusId); else tellFailed(statusId, box);
    });
    return { id, key };
}
const SWITCHES = [
    bindSwitch('cases-open', '/api/settings/cases', 'open_cases', 'cases-status'),
    bindSwitch('session-check-on', '/api/settings/session-check', 'session_check', 'session-check-status'),
    bindSwitch('idle-on', '/api/settings/idle-watch', 'idle_watch', 'idle-watch-status'),
];

// ---- Discord webhook: the URL is write-only; the page only ever sees whether one exists and its last 4 characters.
let discordBusy = false;
function renderDiscord() {
    const d = current.discord;
    setText($('discord-hint'), d.configured ? 'Webhook ending in …' + d.hint : 'No webhook saved.');
    setText($('discord-mention-hint'), d.mention ? 'Mention ending in …' + d.mention_hint : 'No mention saved.');
    for (const id of ['discord-test', 'discord-remove']) $(id).hidden = !d.configured;
    $('discord-unsaved').hidden = d.configured;
    $('discord-mention-remove').hidden = !d.mention;
    for (const box of document.querySelectorAll('#discord-events [data-event]')) {
        if (!discordBusy && !queuedBoxes.has(box)) box.checked = !!d.events[box.dataset.event];  // a queued box is saved from what it shows
    }
    const alerts = [];
    if (d.configured && d.failing) alerts.push(`Discord rejected the webhook (${d.failing}). Claims and alerts wait and are tried again every hour; save a new URL or send a test message to send them now.`);
    else if (d.configured && d.waiting) alerts.push(`Discord does not take ${plural(d.waiting, 'message')} now. The miner tries again every minute.`);
    if (d.dropped) alerts.push('Some messages were dropped (too many at once).');
    setText($('discord-alert'), alerts.join(' '));
}
// `button` is the one that was pressed; a switch has none and waits for its turn (queuedBoxes).
async function discordPost(path, body, statusId, button) {
    if (discordBusy) {
        if (button && button.getAttribute('aria-disabled') !== 'true') tell(statusId, 'Another change is still being saved. Try again.', true);
        return null;
    }
    say($(statusId), '');
    const action = actionOf(path, body);
    discordBusy = true;
    button?.setAttribute('aria-disabled', 'true');
    try {
        const response = await fetch(path, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}),
        });
        let data = {};
        try { data = await response.json(); } catch (_) { /* no body */ }
        if (response.ok) { noteRev(data); clearError(action); }
        return { status: response.status, data, action };
    } catch (_) {
        return { status: 0, data: {}, action };
    } finally {
        discordBusy = false;
        button?.removeAttribute('aria-disabled');
        // A task, not a microtask: the caller handles this result (a failed switch reverts) before the queue runs.
        if (queuedBoxes.size) setTimeout(flushQueuedBoxes);
    }
}
$('discord-form').addEventListener('submit', async event => {
    event.preventDefault();
    const input = $('discord-url'), url = input.value.trim();
    if (!url) { tell('discord-status', 'Paste a webhook URL first.', true); input.focus(); return; }
    const result = await discordPost('/api/settings/discord', { url }, 'discord-status', $('discord-save'));
    if (!result) return;
    if (result.status === 200) { if (input.value.trim() === url) input.value = ''; tellSaved('discord-status'); }  // not what was typed meanwhile
    else if (result.status === 422) tell('discord-status', 'That is not a Discord webhook URL.', true);
    else discordFailed('discord-status', result.action, $('discord-save'));
});
$('discord-mention-form').addEventListener('submit', async event => {
    event.preventDefault();
    const input = $('discord-mention'), mention = input.value.trim();
    if (!mention) { tell('discord-mention-status', 'Enter an id first', true); input.focus(); return; }
    const result = await discordPost('/api/settings/discord', { mention }, 'discord-mention-status', $('discord-mention-save'));
    if (!result) return;
    if (result.status === 200) { if (input.value.trim() === mention) input.value = ''; tellSaved('discord-mention-status'); }
    else if (result.status === 400) tell('discord-mention-status', 'That is not a Discord user id or & and a role id.', true);
    else discordFailed('discord-mention-status', result.action, $('discord-mention-save'));
});
$('discord-mention-remove').addEventListener('click', async () => {
    const button = $('discord-mention-remove');  // event.currentTarget is null after an await
    const result = await discordPost('/api/settings/discord', { mention: '' }, 'discord-mention-status', button);
    if (!result) return;
    if (result.status !== 200) return discordFailed('discord-mention-status', result.action, button);
    tell('discord-mention-status', 'Removed');
    $('discord-mention').focus();  // the Remove button hides with the state event
});
$('discord-test').addEventListener('click', async () => {
    const result = await discordPost('/api/discord/test', {}, 'discord-status', $('discord-test'));
    if (!result) return;
    const { result: outcome, status } = result.data, failed = text => tell('discord-status', text, true);
    if (result.status === 409) failed('Save a webhook first.');
    else if (result.status === 429) failed('Wait a few seconds before the next test.');
    else if (result.status !== 200) discordFailed('discord-status', result.action, $('discord-test'), 'The request failed. Try again.');
    else if (outcome === 'ok') tell('discord-status', 'Test sent');
    else if (outcome === 'rejected') failed(`Discord rejected the webhook (${status})`);
    else if (status) failed(`Discord answered with status ${status}.`);
    else failed('Discord could not be reached.');
});
$('discord-remove').addEventListener('click', async event => {
    if (!confirm('Remove the Discord webhook? No messages are sent until you save one again.')) return;
    const result = await discordPost('/api/settings/discord', { remove: true }, 'discord-status', $('discord-remove'));
    if (!result) return;
    if (result.status !== 200) return discordFailed('discord-status', result.action, $('discord-remove'));
    tell('discord-status', 'Removed');
    $('discord-url').focus();  // the Remove button just hid
});
// The line beside the control keeps its text; the same failure also goes to the bar, where the owner is looking.
function discordFailed(statusId, action, button, text = 'Not saved. Try again.') {
    showError('The request failed. Try again.', action, button);  // first: tell() scrolls its line clear of the bar
    tell(statusId, text, true);
}
// A switch changed while a request ran waits here; it is saved when that request ends.
const queuedBoxes = new Set();
async function saveEvent(box) {
    const name = box.dataset.event;
    // Post until the box and the saved state agree, so the box never shows an unsaved state.
    while (box.checked !== !!current.discord.events[name]) {
        const want = box.checked;
        const result = await discordPost('/api/settings/discord', { events: { [name]: want } }, 'discord-events-status');
        if (!result) { queuedBoxes.add(box); return; }  // another request started first
        if (result.status === 200) { current.discord.events[name] = want; tellSaved('discord-events-status'); continue; }
        box.checked = !!current.discord.events[name];
        discordFailed('discord-events-status', result.action, box);
        return;
    }
}
async function flushQueuedBoxes() {
    for (const box of [...queuedBoxes]) {
        queuedBoxes.delete(box);
        await saveEvent(box);
    }
}
for (const box of document.querySelectorAll('#discord-events [data-event]')) {
    box.addEventListener('change', () => {
        if (discordBusy) queuedBoxes.add(box);
        else saveEvent(box);
    });
}
// ---- Blocked channels and ignored rewards: each change is saved at once, like the priority list.
const LISTS = {
    blocked: { path: '/api/settings/blocked', body: 'channels', key: 'blocked_channels' },
    ignored: { path: '/api/settings/ignored', body: 'rewards', key: 'ignored_rewards' },
    idle: { path: '/api/settings/idle', body: 'channels', key: 'idle_channels' },
};
const listOf = kind => current.miner[LISTS[kind].key] ?? [];
// Same key as reward_key in src/selection.py: stored names are cut to 100 characters.
// Cut by code points, like Python: a UTF-16 cut can split an emoji into a lone surrogate.
const cutName = name => [...name.trim()].slice(0, 100).join('');
const rewardKey = name => cutName(name).toLowerCase();
// A channel name or a pasted link: the first path segment after the host ("popout" has the name after it).
// Kick route words that are never a channel; any host other than kick.com gives ''.
const KICK_ROUTES = new Set(['category', 'categories', 'video', 'videos', 'clips', 'search', 'popout', 'browse', 'following', 'settings', 'dashboard']);
function channelSlug(raw) {
    const text = raw.trim().toLowerCase().replace(/[?#].*$/, '');
    const scheme = /^[a-z][a-z0-9+.-]*:\/\//.test(text);
    const parts = text.replace(/^[a-z][a-z0-9+.-]*:\/\//, '').split('/').filter(Boolean);
    if (scheme || /[.:]/.test(parts[0] ?? '')) {  // the first segment is a host
        if (!['kick.com', 'www.kick.com'].includes((parts.shift() ?? '').replace(/:\d+$/, ''))) return '';
    }
    if (parts[0] === 'popout') parts.shift();  // popout/<name>/chat; a bare popout is a route word
    const slug = (parts[0] ?? '').replace(/^@/, '');
    return KICK_ROUTES.has(slug) ? '' : slug;
}
const isIgnored = name => listOf('ignored').some(n => rewardKey(n) === rewardKey(name));
const withItem = item => list => list.includes(item) ? list : [...list, item];
const without = item => list => list.filter(n => n !== item);
// `change` gets the saved list when its turn comes, so it adds to the click before it.
async function saveList(kind, change, control, focusKey) {
    // Block and Ignore also run on Main and Inventory; their confirmation goes to the notice bar (the caller).
    // Decided before rendering: renderLists() detaches a Remove button, and contains() would then be false.
    const inSettings = $('page-settings').contains(control), statusId = kind + '-status';
    const saved = await inTurn(kind, async () => {
        if (inSettings) say($(statusId), '');
        const before = listOf(kind), items = change(before);
        if (JSON.stringify(items) === JSON.stringify(before)) return true;  // such as a second click on Remove
        if (!await post(LISTS[kind].path, { [LISTS[kind].body]: items }, control, null, listChange(before, items))) return false;
        current.miner[LISTS[kind].key] = items;
        return true;
    });
    if (!saved) {
        if (inSettings) tellFailed(statusId, control);
        return false;
    }
    renderLists();
    if (kind === 'idle') loadFollowed();  // a channel taken off the ranking is a follow again
    renderCampaigns();
    if (waiting[kind]) return true;  // the last click moves the focus and says Saved
    const moved = focusKey && inSettings ? focusFk($('page-settings'), focusKey) : null;
    if (moved) { moved.focus(); moved.scrollIntoView({ block: 'nearest' }); }
    if (inSettings) tellSaved(statusId);
    return true;
}

function blockButton(target) {
    const name = target.channel_name || target.channel;
    const button = el('button', null, { type: 'button', 'aria-label': 'Block channel ' + name, 'data-fk': 'block' });
    button.append(icon('close'), el('span', 'Block channel'));
    button.addEventListener('click', () => {
        const slug = target.channel.toLowerCase();
        if (listOf('blocked').includes(slug)) { notify(name + ' is already blocked.'); return; }
        if (!confirm(`Block ${name}? The miner will not watch this channel until you unblock it in Settings, Blocked and ignored.`)) return;
        saveList('blocked', withItem(slug), button).then(ok => ok && notify(`Blocked ${name}`));
    });
    return button;
}

function ignoreButton(r, c, ignored) {
    // The accessible name starts with the visible text (WCAG label in name), so no aria-pressed.
    const verb = ignored ? 'Unignore' : 'Ignore';
    const button = el('button', verb, {
        type: 'button', class: 'bare small',
        'aria-label': `${verb} ${r.name} (${c.name})`, 'data-fk': 'ig' + c.id + '|' + r.id,
    });
    button.addEventListener('click', () => {
        const key = rewardKey(r.name);
        const change = list => {
            const rest = list.filter(n => rewardKey(n) !== key);
            return ignored ? rest : [...rest, cutName(r.name)];
        };
        // Campaigns the new rule reaches: open or not started, with an unclaimed reward of this name.
        const n = current.campaigns.filter(o => ['active', 'upcoming'].includes(campaignState(o)) && o.rewards.some(x => !x.claimed && rewardKey(x.name) === key)).length;
        saveList('ignored', change, button).then(ok => ok && notify(ignored ? `No longer ignoring ${r.name}` : n > 1 ? `Ignored ${r.name} in ${n} campaigns` : `Ignored ${r.name}`));
    });
    return button;
}

function renderLists() {
    renderIdle();
    for (const kind of Object.keys(LISTS)) {
        if (kind === 'idle') continue;  // ranked rows have their own buttons, in renderIdle
        const items = listOf(kind);
        fill(kind + '-list', JSON.stringify(items), () => items.map((name, i) => {
            const item = el('li');
            const button = el('button', 'Remove', {
                type: 'button', 'aria-label': 'Remove ' + name, 'data-fk': `rm:${kind}:${name}`,
            });
            const neighbour = items[i + 1] ?? items[i - 1];
            button.addEventListener('click', () => saveList(kind, without(name), button, neighbour === undefined ? (kind === 'blocked' ? 'blocked-add' : 'ignored-title') : `rm:${kind}:${neighbour}`));
            item.append(el('span', name, { class: 'gname' }), button);
            return item;
        }));
        $(kind + '-empty').hidden = items.length > 0;
    }
}
// ---- Followed channels: the ranked idle list (move, unrank) and the follows not ranked yet.
const MAX_IDLE = 50;  // as MAX_IDLE in src/config.py
let followedRows = { ranked: [], unranked: [] }, loadingFollowed = false;
let followedKey = '';  // what followedRows was read for
// Read when something it depends on changed while Settings is open; the server answers from its cache, with no Kick request.
async function loadFollowed() {
    const { followed, points, miner } = current;  // `followed` holds its revision when the server sends one
    const key = JSON.stringify([followed, points, miner.last_refresh, miner.idle_channels, miner.blocked_channels]);
    if (loadingFollowed || key === followedKey || page !== 'settings' || document.hidden) return;
    loadingFollowed = true;
    try {
        const response = await fetch('/api/followed', { cache: 'no-store' });
        if (response.ok) { followedRows = await response.json(); followedKey = key; renderIdle(); }
    } catch (_) { /* the card keeps its last rows; the next state event tries again */ } finally {
        loadingFollowed = false;
    }
    if (key === followedKey) loadFollowed();  // reads again only if something changed meanwhile
}
const liveText = live => live === true ? 'Live' : live === false ? 'Offline' : '';
// Badge from the miner's balance reading (state: earning, flat, or unknown); only for channels it has read.
const pointsText = p => p ? `${p.balance.toLocaleString()} points${p.state === 'earning' ? ', earning' : p.state === 'flat' ? ', flat' : ''}` : '';
function channelLabel(slug, live, points) {
    const label = el('span', slug, { class: 'gname' });
    const details = [liveText(live), pointsText(points)].filter(Boolean).join(', ');
    if (details) label.append(el('span', details, { class: 'muted' }));
    return label;
}
function idleRow(name, index, items, row) {
    const item = el('li');
    const actions = el('div', null, { class: 'row-actions' });
    const make = (iconName, verb, key, disabled, change, focusKey) => {
        const button = el('button', null, { type: 'button', class: 'icon-btn', 'aria-label': `${verb} ${name}`, 'data-fk': `${key}:idle:${name}` });
        button.append(icon(iconName));
        if (disabled) button.setAttribute('aria-disabled', 'true');
        button.addEventListener('click', () => { if (!disabled) saveList('idle', change, button, focusKey); });
        return button;
    };
    const moved = by => list => shifted(list, list.indexOf(name), by);
    const neighbour = items[index + 1] ?? items[index - 1];
    actions.append(
        make('up', 'Move up', 'up', index === 0, moved(-1), `up:idle:${name}`),
        make('down', 'Move down', 'down', index === items.length - 1, moved(1), `down:idle:${name}`),
        make('close', 'Unrank', 'rm', false, without(name), neighbour === undefined ? 'idle-add' : `rm:idle:${neighbour}`),
    );
    item.append(el('span', String(index + 1), { class: 'rank' }), channelLabel(name, row?.live, row?.points), actions);
    return item;
}
function followRow(row, ranked) {
    const slug = row.slug.toLowerCase();
    const item = el('li');
    item.append(channelLabel(row.slug, row.live, row.points));
    if (/^[a-z0-9_-]{1,50}$/.test(slug)) {  // the server refuses other names
        const button = el('button', 'Rank', { type: 'button', 'aria-label': 'Rank ' + row.slug, 'data-fk': 'rank:idle:' + slug });
        button.addEventListener('click', () => {
            if (ranked.length >= MAX_IDLE) return tell('idle-status', `The list holds at most ${MAX_IDLE} channels.`, true);
            saveList('idle', withItem(slug), button, 'rm:idle:' + slug);
        });
        item.append(button);
    }
    return item;
}
// Which follows are drawn: all up to ten, else the first ten or the matches of the search text.
function followedView(rest, text) {
    if (rest.length <= 10) return { rows: rest, line: '', search: false };
    const wanted = text.trim().toLowerCase();
    const found = wanted ? rest.filter(r => r.slug.toLowerCase().includes(wanted)) : rest, rows = found.slice(0, 10);
    const line = !wanted ? `10 of ${rest.length} shown. Search for the others.`
        : found.length ? `${rows.length} of ${found.length} matches shown` : 'No other channel you follow has that name.';
    return { rows, line, search: true };
}
$('followed-find').addEventListener('input', () => renderIdle());
function renderIdle() {
    const ranked = listOf('idle');
    const rows = new Map([...followedRows.ranked, ...followedRows.unranked].map(r => [r.slug.toLowerCase(), r]));
    const rest = followedRows.unranked.filter(r => !ranked.includes(r.slug.toLowerCase()));
    fill('idle-list', JSON.stringify([ranked, ranked.map(n => [rows.get(n)?.live, rows.get(n)?.points])]), () => ranked.map((name, i) => idleRow(name, i, ranked, rows.get(name))));
    const findRow = $('followed-find-row'), { rows: drawn, line, search: find } = followedView(rest, $('followed-find').value);
    if (!find && findRow.contains(document.activeElement)) $('followed-title').focus({ preventScroll: true });
    findRow.hidden = !find;
    setText($('followed-count'), line);
    fill('followed-list', JSON.stringify([drawn, ranked]), () => drawn.map(r => followRow(r, ranked)));
    $('idle-empty').hidden = ranked.length > 0;
    $('followed-empty').hidden = rest.length > 0;
    setText($('followed-empty'), current.followed.loaded ? 'No other followed channels.' : 'Followed channels are not loaded yet.');
}
$('ignored-title').dataset.fk = 'ignored-title';
$('ignored-title').tabIndex = -1;  // focus lands here when the last ignored reward is removed
function addChannel(kind, limit, dupText) {
    $(kind + '-add').dataset.fk = kind + '-add';
    $(kind + '-form').addEventListener('submit', async event => {
        event.preventDefault();
        const input = $(kind + '-add'), refuse = text => tell(kind + '-status', text, true);
        // Accept a pasted channel link as well as the bare name.
        const typed = input.value, slug = channelSlug(typed);
        if (!/^[a-z0-9_-]{1,50}$/.test(slug)) { refuse('Enter a channel name: letters, digits, - and _ only.'); input.focus(); return; }
        if (listOf(kind).includes(slug)) return refuse(slug + dupText);
        if (listOf(kind).length >= limit) return refuse(`The list holds at most ${limit} channels.`);
        if (await saveList(kind, withItem(slug), $(kind + '-add-btn'), kind + '-add') && input.value === typed) input.value = '';  // not the next name, typed meanwhile
    });
}
addChannel('blocked', 200, ' is already blocked.');
addChannel('idle', MAX_IDLE, ' is already ranked.');

// Hash routing: #main (also #dashboard), #inventory, #inventory/<id>, #history, #settings, #settings/<section>, #help,
// #help/<topic>. An unknown page keeps the open one, an unknown section is the bare page.
function showPage(name, focus) {
    if (name === page) return;
    if (name !== 'main') closePreview();
    page = name;
    for (const id of PAGES) {
        $('page-' + id).hidden = id !== name;
        const link = document.querySelector(`.pages a[data-page="${id}"]`);
        if (id === name) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
    }
    document.title = (name === 'main' ? '' : $('page-' + name).dataset.title + ' \u00b7 ') + 'KickDropFarmer';
    if (name === 'history') loadHistory(); else clearTimeout(deliveryTimer);
    if (current) render(current);
    if (focus) { window.scrollTo(0, 0); $('content').focus({ preventScroll: true }); }
}

// Settings and Help show one section at a time; on a phone the bare address is the menu alone (styles.css).
let openSection = '';  // such as 'settings/discord'; '' on another page and on a bare address
const menuScroll = {};  // page -> where its menu was when a section opened
function showSection(name, section, focus) {
    const root = $('page-' + name), panels = [...root.querySelectorAll('[data-panel]')];
    const chosen = panels.find(p => p.dataset.panel === section), left = openSection;
    if (!left) menuScroll[name] = window.scrollY;
    openSection = chosen ? `${name}/${section}` : '';
    root.dataset.section = chosen ? section : '';
    for (const panel of panels) panel.hidden = panel !== (chosen ?? panels[0]);
    for (const link of root.querySelectorAll('.sec-menu a')) {
        if (chosen && link.hash === '#' + openSection) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
    }
    document.title = (chosen ? chosen.querySelector('h2').textContent + ' \u00b7 ' : '') + root.dataset.title + ' \u00b7 KickDropFarmer';
    if (!focus) return;
    const back = !chosen && left.startsWith(name + '/') && matchMedia('(max-width: 790px)').matches;
    window.scrollTo(0, back ? menuScroll[name] : 0);
    (chosen ? chosen.querySelector('h2') : back ? root.querySelector(`.sec-menu a[href="#${left}"]`) : $('content')).focus({ preventScroll: true });
}

// Not on the page where the password is set.
function renderBanner() {
    $('no-password').hidden = dashboardAuth.enabled !== false || openSection === 'settings/password';
}
document.addEventListener('kdm-auth', renderBanner);

function route(focus) {
    const hash = location.hash.slice(1), slash = hash.indexOf('/');
    const head = slash < 0 ? hash : hash.slice(0, slash);
    const name = !head || head === 'dashboard' ? 'main' : head;
    wantedCampaign = '';  // set after showPage, whose scroll to the top would undo the jump
    if (PAGES.includes(name)) showPage(name, focus);
    else if (page === null) showPage('main', false);
    if (['settings', 'help'].includes(name)) showSection(name, slash < 0 ? '' : hash.slice(slash + 1), focus);
    else if (PAGES.includes(name)) openSection = '';
    renderBanner();
    if (name !== 'inventory' || slash < 0) return;
    try { wantedCampaign = decodeURIComponent(hash.slice(slash + 1)); } catch (_) { return; }  // a broken % names none
    focusCampaign();
}
window.addEventListener('hashchange', () => route(true));
document.querySelector('.skip').addEventListener('click', event => {
    event.preventDefault();
    $('content').focus();
});
$('filters').addEventListener('click', event => {
    const chip = event.target.closest('button');
    if (!chip) return;
    if (chip.id === 'clear-filters') {
        clearFilters();
        return $('filters').querySelector('button').focus();  // Reset hides itself
    }
    const { group, flag } = chip.dataset, set = group ? chips : flags;
    if (!set.delete(group || flag)) set.add(group || flag);
    saveInventoryFilters();
    filterCampaigns();
});
// Runs once typing pauses, not for every letter.
function debounced(run) {
    let timer;
    return () => { clearTimeout(timer); timer = setTimeout(run, 120); };
}
const searchCampaigns = debounced(filterCampaigns);
$('campaign-search').addEventListener('input', event => { search = event.target.value; searchCampaigns(); });
const filterHistory = () => { saveHistoryFilters(); renderHistory(); };
$('history-game').addEventListener('input', debounced(filterHistory));
$('history-since').addEventListener('input', () => { filterHistory(); foldHistoryDate(); });
// On a phone the date field is folded behind a button. An active date keeps it open; a cleared one stays open so focus is not lost.
function foldHistoryDate(open) {
    const button = $('history-date-btn');
    if (open === undefined) open = button.getAttribute('aria-expanded') === 'true' || Boolean($('history-since').value);
    button.setAttribute('aria-expanded', String(open));
}
$('history-date-btn').addEventListener('click', () => {
    if ($('history-since').value) $('history-since').focus();
    else foldHistoryDate($('history-date-btn').getAttribute('aria-expanded') !== 'true');
});
$('history-since').addEventListener('focus', () => foldHistoryDate(true));  // a focused field must not be hidden by a narrower window
{
    const inventory = stored('kdm.groups'), history = stored('kdm.history');
    if (Array.isArray(inventory.groups)) GROUPS.filter(k => inventory.groups.includes(k)).forEach(k => chips.add(k));
    if (Array.isArray(inventory.flags)) FLAG_KEYS.filter(k => inventory.flags.includes(k)).forEach(k => flags.add(k));
    const logPref = stored('kdm.log');
    if (LOG_LEVELS.includes(logPref.level)) logLevel = logPref.level;
    if (typeof history.game === 'string') $('history-game').value = history.game.slice(0, 100);
    if (typeof history.since === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(history.since)) $('history-since').value = history.since;
    foldHistoryDate();
}
$('history-export').addEventListener('click', exportCsv);
$('history-clear').addEventListener('click', () => {
    $('history-game').value = '';
    $('history-since').value = '';
    saveHistoryFilters();
    renderHistory();
    $('history-game').focus();
});
route(false);

$('toggle').addEventListener('click', toggleMining);

// A state made before the last save here still has the old settings. Without the saved ones the next change of a list would undo that save.
const SETTING_KEYS = ['game_order', 'unlisted', 'mining_order', 'mine_unlinked', 'blocked_channels', 'ignored_rewards', 'idle_channels', 'open_cases', 'session_check', 'idle_watch'];
const CAMPAIGN_KEYS = ['enabled', 'preferred', 'channel_override', 'override_usable'];
const copyKeys = (keys, from, to) => { for (const key of keys) to[key] = from[key]; };
function keepSettings(state) {
    copyKeys(SETTING_KEYS, current.miner, state.miner);
    state.discord.events = current.discord.events;
    for (const c of state.campaigns) { const saved = campaignById(c.id); if (saved) copyKeys(CAMPAIGN_KEYS, saved, c); }
}

// A hidden tab keeps the newest state and draws it when it shows again.
function receive(state) {
    if (current && state.miner.settings_rev < minSettingsRev) keepSettings(state);
    if (state.miner.last_refresh !== current?.miner.last_refresh) retryImages();
    if (!document.hidden) return render(state);
    current = state;
    lastStateAt = Date.now();
    dirtyWhileHidden = true;
    if (state.login.state !== 'sign_in') loginPanel.update(state.login, state.miner.state !== 'needs_login', hasSession(state));  // closes the remote window
    renderReload();  // its timer would report that no new list came
}

// Only a new state ends a lost connection: after `connect` alone the page still shows old data.
socket.on('state', state => {
    clearTimeout(firstLoad);
    clearError('/api/state');
    clearTimeout(lostTimer);
    if (lost) { minSettingsRev = 0; starNotice = null; historyError = false; retryImages(); }  // a restarted server counts its revisions from the start
    setLost('');
    receive(state);
});
// Only new log lines. Anything else that changes, a cleared log included, comes as a whole state.
socket.on('logs', payload => {
    const lines = payload?.lines;
    if (!current || lost || !Array.isArray(lines)) return;  // a whole state is on its way
    logEvents += 1;
    current.logs = [...current.logs, ...lines].slice(-200);  // as many as the server keeps
    if (page === 'main' && !document.hidden) { renderLog(current.logs); renderHealth(verdict()); }
    else dirtyWhileHidden = true;
});
socket.on('disconnect', connectionLost);
socket.on('connect_error', connectionLost);  // also a page that never got a connection
async function loadState(wait) {
    const seen = lastStateAt, seenLogs = logEvents;
    const response = await fetch('/api/state', { cache: 'no-store', signal: AbortSignal.timeout(wait) });
    if (!response.ok) throw new Error(String(response.status));
    const state = await response.json();
    if (lastStateAt === seen && logEvents === seenLogs) receive(state);  // a socket event that came in the meantime is newer
}
// The socket brings the first state; this is for a page whose socket is slow or does not connect.
const firstLoad = setTimeout(() => {
    loadState(10000).catch(() => { if (!current) showError('Could not load the dashboard state. Trying again.', '/api/state'); });
}, 500);
// A phone that wakes up can hold a dead connection for most of a minute, so ask at once. Without an answer the
// connection is opened again: that shows "Reconnecting" now, and the server sends the state when it is back.
let hiddenAt = 0;
document.addEventListener('visibilitychange', () => {
    if (document.hidden) { hiddenAt = Date.now(); closePreview(); return; }
    if (!current) return;
    if (dirtyWhileHidden) render(current);
    if (lost || Date.now() - hiddenAt < 5000) return;  // too short for the connection to have died
    const seen = lastStateAt;
    loadState(2000).catch(() => { if (!lost && lastStateAt === seen) socket.disconnect().connect(); });
});
setInterval(() => { if (!document.hidden && current && !lost) renderTick(); }, 60000);
