// Kick-provided text only ever reaches the DOM through textContent or a checked attribute.
const $ = id => document.getElementById(id);
const socket = io();
const loginPanel = new LoginPanel();
const MINER_STATES = {
    idle: ['Idle', ''], refreshing: ['Refreshing campaigns', ''], watching: ['Watching', 'ok'],
    stopped: ['Stopped', 'warn'], paused: ['Paused', 'warn'], needs_login: ['Sign-in needed', 'bad'],
};
const SVG_NS = 'http://www.w3.org/2000/svg';
const ICONS = {
    star: 'M12 2.8l2.8 5.9 6.4.8-4.7 4.4 1.2 6.4L12 17.2l-5.7 3.1 1.2-6.4-4.7-4.4 6.4-.8z',
    check: 'M5 12.5l4.5 4.5L19 7.5',
    ext: 'M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5',
    users: 'M16 20v-1.5a4 4 0 0 0-4-4H7a4 4 0 0 0-4 4V20M9.5 11a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7zM21 20v-1.5a4 4 0 0 0-3-3.9M16 4.2a3.5 3.5 0 0 1 0 6.6',
    clock: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 7v5l3 2',
    play: 'M7 4.5v15l12-7.5z',
    stop: 'M6 6h12v12H6z',
    up: 'M6 15l6-6 6 6',
    down: 'M6 9l6 6 6-6',
    close: 'M6 6l12 12M18 6L6 18',
};
const SOLID = new Set(['play', 'stop']);
const PAGES = ['main', 'inventory', 'history', 'settings', 'help'];
const shown = {};
let current = null;
let page = null;
const DEFAULT_STATUSES = ['active', 'upcoming'];
const STATUS_KEYS = ['active', 'upcoming', 'finished', 'expired'];
const FLAG_KEYS = ['starred', 'link', 'finish'];
const statuses = new Set(DEFAULT_STATUSES);  // status chips pressed in Inventory; none pressed shows every campaign
const flags = new Set();  // 'starred' and 'link' chips
let search = '';
const channelDrafts = new Map();  // campaign id -> text typed in its Channel box, kept across re-renders
const openRewards = new Set();  // campaign ids whose long reward list is expanded
const openChannels = new Set();  // campaign ids whose Channel form is expanded
let skipOpen = false;  // survives hero rebuilds, so the skip list stays open while the user reads it
const NB = '\u00a0';  // keeps a number and its unit on one line
const FINISH_GRACE_MS = 5 * 60000;  // same grace as FINISH_GRACE in src/selection.py
const LOG_LEVELS = ['all', 'info', 'warn', 'error'];
let logLevel = 'all';
let logLines = [];  // every line the server sent, for the download
const UPNEXT_DAYS = 7;

// Per-viewer filter memory; storage can be blocked, and stored values are checked against allowlists.
function stored(key) {
    try { return JSON.parse(localStorage.getItem(key)) || {}; } catch (_) { return {}; }
}
function remember(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* blocked storage: the page works without it */ }
}
const saveInventoryFilters = () => remember('kdm.inventory', { statuses: [...statuses], flags: [...flags] });
const saveHistoryFilters = () => remember('kdm.history', { game: $('history-game').value, since: $('history-since').value });

function el(tag, text, attrs = {}) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
    return node;
}

// A missing or broken picture becomes an empty box of the same size, never the browser's broken-image icon.
function placeholder(width, height) {
    const box = el('span', null, { class: 'noimg' });
    box.style.width = width + 'px';
    box.style.height = height + 'px';
    return box;
}
function picture(url, width, height) {
    const src = safeUrl(url);
    if (!src) return placeholder(width, height);
    const img = el('img', null, { src, alt: '', width, height, loading: 'lazy' });
    img.addEventListener('error', () => img.replaceWith(placeholder(width, height)));
    return img;
}

function icon(name) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    const path = document.createElementNS(SVG_NS, 'path');
    for (const [k, v] of Object.entries({ viewBox: '0 0 24 24', 'aria-hidden': 'true', focusable: 'false', class: SOLID.has(name) ? 'icon solid' : 'icon' })) svg.setAttribute(k, v);
    path.setAttribute('d', ICONS[name]);
    svg.append(path);
    return svg;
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

function pill(text, tone, extra = '', title = '') {
    const node = el('span', text, { class: 'pill ' + extra });
    if (title) node.title = title;
    if (tone) node.dataset.tone = tone;
    return node;
}

function bar(done, total, label) {
    const track = el('div', null, {
        class: 'bar', role: 'progressbar', 'aria-label': label,
        'aria-valuemin': 0, 'aria-valuemax': total || 1, 'aria-valuenow': Math.min(done, total || 1),
    });
    const part = el('span');
    part.style.width = (total ? Math.min(100, done / total * 100) : 0) + '%';
    track.append(part);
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

// finish comes from the server (src/web/state.py finish_info); empty when the campaign will finish or it does not apply.
function finishText(c) {
    if (!c.finish || c.finish.will_finish || !c.ends_at) return '';
    // An upcoming campaign cannot be watched yet: compare with its run time, not the time left from now.
    if (c.starts_at && new Date(c.starts_at) > Date.now()) return `Needs ${span(c.finish.needed_minutes)}, runs ${span((new Date(c.ends_at) - new Date(c.starts_at)) / 60000)}: will not finish`;
    // can_finish is about the next reward, finish about all wanted rewards: say which part falls short.
    const head = c.can_finish ? 'Later rewards need' : 'Needs';
    return `${head} ${span(c.finish.needed_minutes)} more, ends in ${span((new Date(c.ends_at) - Date.now()) / 60000)}: will not finish`;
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

// aria-disabled instead of disabled: a disabled control drops keyboard focus mid-request.
async function post(path, body, button, invalidText) {
    if (button?.getAttribute('aria-disabled') === 'true') return false;
    $('error').textContent = '';
    if (button) { button.setAttribute('aria-disabled', 'true'); button.dataset.busy = ''; }
    try {
        const response = await fetch(path, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: body === undefined ? undefined : JSON.stringify(body),
        });
        if (!response.ok) throw new Error(String(response.status));
        return true;
    } catch (error) {
        $('error').textContent = invalidText && error.message === '422' ? invalidText : 'The request failed. Try again.';
        return false;
    } finally {
        if (button) { button.removeAttribute('aria-disabled'); delete button.dataset.busy; }
    }
}

// Rebuild a section only when its content changed, so focus and scroll survive live updates.
// Controls carry data-fk so keyboard focus returns to the same control after a rebuild.
function fill(id, key, build) {
    const target = $(id);
    // A hidden page keeps its stale key, so showPage's render rebuilds it once it shows.
    if (shown[id] === key || target.closest('.page-body')?.hidden) return;
    shown[id] = key;
    const focused = target.contains(document.activeElement) ? document.activeElement.dataset.fk : null;
    target.replaceChildren(...build());
    if (!focused) return;
    const next = focusFk(target, focused);
    // The hero Start button disappears once mining starts; the header toggle takes its focus.
    // A Watch button disappears once its channel is the watched one; the channel's link takes its focus.
    const link = focused.startsWith('w:') ? focusFk(target, 'l:' + focused.slice(2)) : null;
    (next || link || (focused === 'mining' ? $('toggle') : null))?.focus();
}

const focusFk = (root, key) => [...root.querySelectorAll('[data-fk]')].find(n => n.dataset.fk === key);

// Announce text in a status region: empty first, so an identical message is announced again.
function say(node, text) {
    node.textContent = '';
    setTimeout(() => { node.textContent = text; }, 50);
}

// The one place that decides how a Start/Stop button looks; the header and hero buttons share it.
function miningButton(button) {
    const running = current.miner.mining_enabled && !isPaused();
    const label = running ? 'Stop mining' : isPaused() ? 'Resume now' : 'Start mining';
    if (button.dataset.mining !== label) {
        button.dataset.mining = label;
        button.className = running ? 'secondary' : '';
        button.replaceChildren(icon(running ? 'stop' : 'play'), el('span', label));
    }
    return button;
}
const isPaused = () => current.miner.state === 'paused';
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
    if (finishAnchor.key !== key) finishAnchor = { key, at: Date.now() };
    return finishAnchor.at + Math.max(0, target.required - target.minutes) * 60000;
}
function setText(node, text) { if (node.textContent !== text) node.textContent = text; }

// Values that tick every poll are written in place so they never force a hero rebuild.
function tickNow() {
    const { target, cooldowns } = current;
    const stall = $('now-body').querySelector('[data-live="stall"]');
    if (stall) {
        let text = '';
        if (target && target.no_progress_seconds >= 180) {  // 180 s is one poll (120 s) plus margin
            const then = current.miner.path === 'websocket' ? 'switches to the browser fallback' : 'gives up on this channel';
            text = `No progress for ${Math.floor(target.no_progress_seconds / 60)}${NB}min. The miner ${then} after ${Math.round(target.stall_window / 60)}${NB}min without progress.`;
        }
        if (stall.textContent !== text) stall.textContent = text;
    }
    const live = name => $('now-body').querySelector(`[data-live="${name}"]`);
    const done = live('done'), ends = live('ends'), later = live('later');
    if (target && (done || ends || later)) {
        const parsedEnd = target.ends_at ? Date.parse(target.ends_at) : NaN;
        const endsMs = Number.isFinite(parsedEnd) ? parsedEnd : Infinity;  // no usable end date: nothing below may format it
        const hasEnd = endsMs !== Infinity;
        const leftEnd = (endsMs - Date.now()) / 60000;
        const need = Math.max(0, target.required - target.minutes);  // the server's minutes, never the client countdown
        const at = finishAt(target);
        const endText = hasEnd ? `campaign ends ${clockAt(endsMs)} (in ${span(leftEnd)})` : '';
        const withEnd = head => head + (endText ? `, ${endText}` : '');
        let text, warn = false;
        if (!need) text = 'Reward complete, claim pending';
        else if (leftEnd <= 0) [text, warn] = ['Campaign ended', true];
        else if (at > endsMs + FINISH_GRACE_MS) [text, warn] = [withEnd(`Will not finish: needs ${span(need)}`), true];
        else if (target.no_progress_seconds >= 180) text = `No progress for ${Math.floor(target.no_progress_seconds / 60)}${NB}min: no finish time until it resumes`;
        else text = `Reward done around ${clockAt(at)}, ` + ((at - Date.now()) < 60000 ? 'any moment now' : `in ${span((at - Date.now()) / 60000)}`);
        if (done) { setText(done, text); done.dataset.tone = warn ? 'warn' : ''; }
        if (ends) {
            ends.hidden = warn || !hasEnd;  // the warning line already names the end
            if (hasEnd) setText(ends, `Campaign ends ${clockAt(endsMs)}, in ${span(leftEnd)}`);
        }
        if (later) {
            // The current reward finishes but another reward of the campaign does not: name that one.
            const camp = current.campaigns.find(c => c.id === target.campaign_id);
            const f = camp?.finish;
            const show = Boolean(f && !f.will_finish && !warn && leftEnd > 0);
            later.hidden = !show;
            if (show) {
                const open = camp.rewards.filter(r => !r.claimed && !isIgnored(r.name));
                const last = open.reduce((a, r) => (r.required - r.minutes > a.required - a.minutes ? r : a), open[0] || target);
                setText(later, withEnd(`${last.name} will not finish: needs ${span(f.needed_minutes)}`));
            }
        }
    }
    const cool = $('now-body').querySelector('[data-live="cooldown"]');
    if (cool) cool.textContent = cooldownText(cooldowns);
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

function heroPlain(label, tone, title, text) {
    const top = el('div', null, { class: 'hero-top' });
    top.append(pill(label, tone));
    return [top, el('h2', title, { id: 'now-title' }), el('p', text, { class: 'hero-title' })];
}

// The thumbnail can be hidden per browser (Hide thumbnail on the hero).
let heroPrefs = stored('kdm.hero');
const thumbShown = () => heroPrefs.thumb !== false;

// The initial placeholder always sits underneath; the image fades in on load and is removed on error.
let heroImg = null;
function thumbBox(target) {
    const side = el('div', null, { class: 'hero-side' });
    const initial = [...(target.channel_name || target.channel)][0]?.toUpperCase() || '?';
    side.append(el('div', initial, { class: 'hero-thumb placeholder', 'aria-hidden': 'true' }));
    const thumb = safeUrl(target.thumbnail);
    if (thumb?.startsWith('https:')) {  // the CSP blocks http images; safeUrl stays http(s) for links
        // Reuse the element for the same URL: a rebuilt img restarts the fade and requests the image again at every poll.
        if (heroImg?.url !== thumb) {
            const img = el('img', null, { src: thumb, alt: 'Stream thumbnail', width: 320, height: 180, class: 'thumb-img', loading: 'lazy' });
            img.addEventListener('load', () => img.classList.add('loaded'));
            img.addEventListener('error', () => { img.remove(); if (heroImg?.node === img) heroImg = null; });
            heroImg = { url: thumb, node: img };
        }
        side.append(heroImg.node);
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

function heroWatching(target, campaigns) {
    const camp = campaigns.find(c => c.id === target.campaign_id);
    const rewardImage = safeUrl(camp?.rewards.find(r => r.name === target.reward)?.image_url);
    const info = el('div', null, { class: 'hero-info' });
    const top = el('div', null, { class: 'hero-top' });
    top.append(pill('Watching', 'ok', 'live'));
    if (target.followed) top.append(pill('Following', null, 'plain'));
    const headline = el('div', null, { class: 'headline' });
    if (rewardImage) headline.append(picture(rewardImage, 56, 56));
    const words = el('div');
    words.append(el('h2', target.reward, { id: 'now-title' }), el('p', [target.campaign, camp?.game !== target.campaign && camp?.game].filter(Boolean).join(' · '), { class: 'muted' }));
    headline.append(words);
    info.append(top, headline);

    const pct = target.required ? Math.min(100, Math.round(target.minutes / target.required * 100)) : 0;
    const stats = el('p', null, { class: 'stats' });
    stats.append(el('strong', `${target.minutes} / ${target.required}${NB}min`));
    info.append(bar(target.minutes, target.required, `Reward progress ${pct} percent`), stats);

    const finish = el('p', null, { class: 'finish' });
    finish.append(el('span', null, { 'data-live': 'done' }));
    if (target.ends_at) finish.append(el('span', null, { 'data-live': 'ends', class: 'muted', title: new Date(target.ends_at).toLocaleString() }));
    info.append(finish);
    const next = camp?.rewards.find(r => !r.claimed && r.name !== target.reward && !isIgnored(r.name));
    if (next) info.append(el('p', `Then: ${next.name} (${span(Math.max(0, next.required - next.minutes))})`, { class: 'muted' }));
    info.append(el('p', null, { class: 'skip-note', 'data-live': 'later', hidden: '' }));

    const line = el('p', null, { class: 'channel-line' });
    const link = channelLink(target, target.channel_name || target.channel, { 'data-fk': 'channel' });
    link.append(icon('ext'));
    line.append('on ', link);
    if (target.viewers != null) line.append(`${NB}· ${target.viewers.toLocaleString()}${NB}viewers`);
    if (current.miner.path) line.append(`${NB}· via ${current.miner.path === 'browser' ? 'browser fallback' : current.miner.path}`);
    info.append(line);
    const points = pointsLine();
    if (points) info.append(points);
    if (target.title) info.append(el('p', target.title, { class: 'hero-title clamp', title: target.title }));
    info.append(el('p', null, { class: 'skip-note', role: 'status', 'data-live': 'stall' }));
    info.append(...skipDetails(campaigns, []));  // cooled-down channels are marked in the Channels panel
    const actions = el('div', null, { class: 'hero-actions' });
    const shown = thumbShown();
    const thumbToggle = el('button', shown ? 'Hide thumbnail' : 'Show thumbnail', { type: 'button', class: 'secondary thumb-toggle', 'data-fk': 'thumb' });
    thumbToggle.addEventListener('click', () => {
        heroPrefs = { ...heroPrefs, thumb: !thumbShown() };
        remember('kdm.hero', heroPrefs);
        renderNow();
    });
    actions.append(blockButton(target), thumbToggle);
    info.append(actions);
    const grid = el('div', null, { class: 'hero hero-watch' });
    grid.append(info);
    if (shown) grid.append(thumbBox(target));
    return [grid];
}

// Idle reasons from Miner._select_and_watch all describe a missing channel; any other idle reason is a Kick error or a backoff.
const WAITING_REASONS = ['No live channel', 'No campaign of a game', 'Every ', 'Blocked channels'];  // "Kick refused the channel search" is a Kick error, shown as a warning
const isWaiting = reason => !reason || WAITING_REASONS.some(p => reason.startsWith(p));

function renderNow() {
    const { miner, target, cooldowns, campaigns } = current;
    const mode = miner.state === 'needs_login' ? 'login' : isPaused() ? 'paused'
        : !miner.mining_enabled || miner.state === 'stopped' ? 'stopped' : target ? 'watching' : 'idle';
    $('now').dataset.mode = mode;
    const key = JSON.stringify([mode, thumbShown(), target && { ...target, no_progress_seconds: 0 }, cooldowns.map(c => c.slug), miner.reason, miner.idle_channel, miner.path, miner.mining_enabled, miner.paused_until, miner.ignored_rewards, current.points, campaigns.map(c => [c.skip_reason, c.finish]), campaigns.find(c => c.id === target?.campaign_id)?.rewards]);
    fill('now-body', key, () => {
        if (mode === 'watching') return heroWatching(target, campaigns);
        let body;
        if (mode === 'login') {
            body = heroPlain('Signed out', 'bad', 'Sign in to Kick', 'Mining starts once a Kick account is connected. Use the sign-in window below or paste a session token.');
        } else if (mode === 'stopped' || mode === 'paused') {
            body = mode === 'paused'
                ? heroPlain('Paused', 'warn', 'Mining paused', `No channel is being watched. Mining resumes at ${untilText(miner.paused_until)}.`)
                : heroPlain('Stopped', 'warn', 'Mining stopped', 'No channel is being watched. Start mining to earn drops again.');
            const actions = el('div', null, { class: 'hero-actions' });
            const start = miningButton(el('button', null, { type: 'button', 'data-fk': 'mining' }));
            start.addEventListener('click', toggleMining);
            actions.append(start);
            body.push(actions);
        } else if (!isWaiting(miner.reason)) {
            body = heroPlain('Idle', 'warn', 'Kick error, retrying', miner.reason);
            if (miner.idle_channel) body.push(el('p', 'Idle watching ' + miner.idle_channel, { class: 'muted' }));
        } else {
            // The reason is empty while a refresh runs; the idle watch goes on meanwhile.
            body = miner.idle_channel
                ? heroPlain('Idle', null, 'Idle watching ' + miner.idle_channel, miner.reason || 'Nothing to mine right now.')
                : heroPlain('Idle', null, 'Waiting for a live channel', miner.reason || 'Nothing is being watched right now.');
        }
        const wrap = el('div', null, { class: 'hero' });
        wrap.append(...body, ...(mode === 'idle' ? [pointsLine(), ...skipDetails(campaigns, cooldowns)].filter(Boolean) : []));
        return [wrap];
    });
    tickNow();
}

const gameRank = id => current.miner.game_order.findIndex(g => g.id === id) + 1;
const STATE_LABEL = { active: 'Active', upcoming: 'Upcoming', finished: 'Finished', expired: 'Expired' };
const startsText = iso => {
    const left = timeLeft(iso).replace(/ left$/, '');
    return left === 'ended' ? 'starts now' : `starts ${dayOf(iso)}, in ${left}`;
};

// Kick only reports "active" and "expired"; upcoming and finished come from the dates and the rewards.
function campaignState(c) {
    const now = Date.now();
    if (c.rewards.length && c.rewards.every(r => r.claimed)) return 'finished';
    if (c.status !== 'active' || (c.ends_at && new Date(c.ends_at) < now)) return 'expired';
    if (c.starts_at && new Date(c.starts_at) > now) return 'upcoming';
    return 'active';
}
// 'finish' hides only active campaigns that cannot finish; the other states are chosen with their status chips.
const FLAG_TEST = { starred: c => c.preferred, link: c => Boolean(safeUrl(c.connect_url)), finish: c => campaignState(c) !== 'active' || c.can_finish };

function matches(c) {
    const words = search.trim().toLowerCase();
    return (!statuses.size || statuses.has(campaignState(c)))
        && [...flags].every(f => FLAG_TEST[f](c))
        && (!words || (c.name + ' ' + (c.game || '')).toLowerCase().includes(words));
}

const time = iso => iso ? new Date(iso).getTime() : Infinity;
// Active: watching, starred, ends soonest. Upcoming: starts soonest. Finished and expired: ended most recently first.
function compareCampaigns(a, b, watchingId) {
    const sa = campaignState(a), sb = campaignState(b);
    if (sa !== sb) return STATUS_KEYS.indexOf(sa) - STATUS_KEYS.indexOf(sb);
    if (sa === 'active') return (b.id === watchingId) - (a.id === watchingId) || b.preferred - a.preferred || time(a.ends_at) - time(b.ends_at);
    if (sa === 'upcoming') return time(a.starts_at) - time(b.starts_at);
    return (b.ends_at ? time(b.ends_at) : 0) - (a.ends_at ? time(a.ends_at) : 0);
}

const dayOf = iso => new Date(iso).toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' });

function renderCampaign(c, watching) {
    const card = el('article', null, { class: 'campaign' + (watching ? ' watching' : '') + (c.enabled ? '' : ' off') });
    const head = el('div', null, { class: 'campaign-head' });
    if (safeUrl(c.game_image)) head.append(picture(c.game_image, 44, 60));
    const title = el('div');
    title.append(el('h3', c.name));
    const meta = el('p', c.game || '', { class: 'muted' });
    const upcoming = campaignState(c) === 'upcoming' && c.starts_at;
    {
        if (c.game) meta.append(' · ');
        const at = upcoming ? c.starts_at : c.ends_at;
        const left = at ? timeLeft(at).replace(/ left$/, '') : '';
        const endText = c.ends_at ? (left === 'ended' && !upcoming ? 'ended ' : 'ends ') + dayOf(c.ends_at) : 'ends unknown';
        const parts = upcoming ? [startsText(c.starts_at), endText]
            : left && left !== 'ended' ? [endText, left + ' left'] : [endText];
        parts.forEach((part, i) => {
            if (i) meta.append(' · ');
            const piece = el('span', part, { class: 'nw' });  // a value never wraps in the middle
            if (!i && at) piece.title = (upcoming ? 'Starts ' : 'Ends ') + new Date(at).toLocaleString();
            meta.append(piece);
        });
    }
    title.append(meta);
    head.append(title);
    const state = campaignState(c);
    if (watching) head.append(pill('Watching', 'ok', 'live'));
    else if (state !== 'active') head.append(pill(STATE_LABEL[state], null, 'plain'));
    const rank = gameRank(c.game_id);
    if (rank) head.append(pill('#' + rank, null, 'plain rank-badge', 'Mining priority ' + rank));
    card.append(head);
    if (c.skip_reason) card.append(el('p', 'Not mining: ' + c.skip_reason, { class: 'skip-note' }));
    const warning = finishText(c);
    if (warning) card.append(el('p', warning, { class: 'skip-note' }));

    const rewards = el('ul', null, { class: 'rewards' });
    for (const r of c.rewards) {
        const item = el('li', null, { class: 'reward' + (r.claimed ? ' done' : '') });
        item.append(picture(r.image_url, 28, 28));
        item.append(el('span', r.name, { class: 'name' }));
        if (r.claimed) {
            const mark = el('span', null, { class: 'claimed-mark' });
            mark.append(icon('check'), 'Claimed');
            item.append(mark);
        } else {
            const ignored = isIgnored(r.name);
            const side = el('span', null, { class: 'reward-side' });
            if (ignored) side.append(el('span', 'Ignored', { class: 'ignored-mark' }));
            side.append(el('span', `${r.minutes} / ${r.required}${NB}min`, { class: 'mins' }), ignoreButton(r, c, ignored));
            item.append(side);
            if (state !== 'upcoming') item.append(bar(r.minutes, r.required, 'Progress for ' + r.name));  // nothing can have progressed yet
        }
        rewards.append(item);
    }
    if (c.rewards.length) {
        const claimedCount = c.rewards.filter(r => r.claimed).length;
        card.append(el('p', `${claimedCount} of ${c.rewards.length} claimed`, { class: 'claim-count' }));
        if (c.rewards.length > 3) {
            const open = openRewards.has(c.id);
            rewards.id = 'rewards-' + c.id.replace(/[^\w-]/g, '_');
            rewards.hidden = !open;
            const more = el('button', open ? 'Hide rewards' : `Show all ${c.rewards.length} rewards`, {
                type: 'button', class: 'secondary more', 'aria-expanded': String(open), 'aria-controls': rewards.id, 'data-fk': 'rw' + c.id,
            });
            more.addEventListener('click', () => {
                if (!openRewards.delete(c.id)) openRewards.add(c.id);
                renderCampaigns();
            });
            card.append(more);
        }
        card.append(rewards);
    }

    const link = safeUrl(c.connect_url);
    if (link) {
        const a = newTabLink('Link your account', link, { class: 'button secondary' });
        a.append(icon('ext'));
        card.append(a);
    }
    if (safeUrl(c.link_url) && state !== 'expired' && state !== 'finished') card.append(linkRow(c));

    if (state === 'expired' || state === 'finished') return card;  // nothing left to mine or prefer

    const toggle = el('input', null, {
        type: 'checkbox', role: 'switch', 'aria-label': 'Mine this campaign: ' + c.name, 'data-fk': 'on' + c.id,
    });
    toggle.checked = c.enabled;
    toggle.addEventListener('change', async () => {
        if (!await post('/api/campaigns/' + encodeURIComponent(c.id), { enabled: toggle.checked }, toggle)) toggle.checked = !toggle.checked;
    });
    const label = el('label', null, { class: 'switch' });
    label.append(toggle, el('span', 'Mine this campaign'));
    const star = el('button', null, {
        type: 'button', class: 'star', 'aria-label': 'Prefer ' + c.name, 'aria-pressed': String(c.preferred), 'data-fk': 'star' + c.id,
    });
    star.append(icon('star'));
    star.addEventListener('click', async () => {
        const next = star.getAttribute('aria-pressed') !== 'true';
        if (await post('/api/campaigns/' + encodeURIComponent(c.id), { preferred: next }, star)) star.setAttribute('aria-pressed', String(next));
    });
    card.append(channelForm(c));
    const foot = el('div', null, { class: 'campaign-foot' });
    const actions = el('div', null, { class: 'campaign-actions' });
    actions.append(star);
    foot.append(label, actions);
    card.append(foot);
    return card;
}

const LINK_TEXT = {
    linked: 'linked (a claim worked)',
    unlinked: 'not linked (Kick refused a claim)',
    owner_unlinked: 'not linked (Kick refused a claim)',
};

// Kick does not say whether the account is linked: the miner learns it from Kick's claim answers.
function linkRow(c) {
    const row = el('div', null, { class: 'link-row' });
    const status = LINK_TEXT[c.link_state] || 'not tested yet (the first reward tests it)';
    row.append(el('span', 'Sponsor account: ' + status, { class: 'muted' }));
    if (safeUrl(c.connect_url)) row.append(el('span', 'Kick asks you to link this account', { class: 'muted' }));
    return row;
}

// The channel the miner tries first for this campaign. The server reads a name or a kick.com link.
function channelForm(c) {
    const id = 'ch-' + c.id.replace(/[^\w-]/g, '_');
    const unusable = Boolean(c.channel_override) && c.override_usable === false;  // null: just saved, not known yet
    // An unsaved change or an unusable override keeps the form (and its warning) open; the toggle says so.
    const unsaved = channelDrafts.has(c.id);
    const forced = unsaved || unusable;
    const open = openChannels.has(c.id) || forced;
    const form = el('form', null, { class: 'add-game channel-form', id: id + '-form' });
    form.hidden = !open;
    const toggle = el('button', 'Channel: ' + (c.channel_override || 'automatic') + (unusable ? ' (not used)' : '') + (unsaved ? ' (unsaved change)' : ''), {
        type: 'button', class: 'channel-toggle', 'aria-expanded': String(open), 'aria-controls': form.id, 'data-fk': 'chd' + c.id,
    });
    if (forced) toggle.setAttribute('aria-disabled', 'true');
    toggle.addEventListener('click', () => {
        if (unusable) return;
        if (channelDrafts.has(c.id)) return renderCampaigns();  // rebuild so the toggle shows the unsaved-change hint
        if (forced) openChannels.add(c.id);  // the draft was reverted since the render: close it again below
        if (!openChannels.delete(c.id)) openChannels.add(c.id);
        renderCampaigns();
    });
    const block = el('div', null, { class: 'channel-block' });
    block.append(toggle, form);
    const input = el('input', null, { id, type: 'text', autocomplete: 'off', spellcheck: 'false', autocapitalize: 'off', 'data-fk': 'ch' + c.id });
    const draft = channelDrafts.get(c.id);
    input.value = draft?.value ?? c.channel_override;
    if (draft) input.setSelectionRange(draft.start, draft.end);  // caret survives a re-render
    // Only a changed value is a draft; clicking into an untouched box must not lock the disclosure open.
    const remember = () => {
        if (input.value.trim() === (c.channel_override || '')) channelDrafts.delete(c.id);
        else {
            channelDrafts.set(c.id, { value: input.value, start: input.selectionStart, end: input.selectionEnd });
            openChannels.add(c.id);  // stays open (and focused) if the draft is typed back to the stored value
        }
    };
    for (const type of ['input', 'keyup', 'click', 'select']) input.addEventListener(type, remember);
    const save = el('button', 'Save', { type: 'submit', class: 'secondary', 'aria-label': 'Save channel for ' + c.name, 'data-fk': 'chs' + c.id });
    const clear = el('button', 'Clear', { type: 'button', class: 'secondary', 'aria-label': 'Clear channel for ' + c.name, 'data-fk': 'chc' + c.id });
    form.append(el('label', 'Channel', { for: id }), input, save, clear);
    const send = async (value, button) => {
        const status = $('action-status');
        status.textContent = '';
        if (await post('/api/campaigns/' + encodeURIComponent(c.id), { channel: value }, button, 'Enter a Kick channel name or a kick.com link.')) {
            channelDrafts.delete(c.id);
            c.channel_override = value;  // the next state event brings the stored slug
            c.override_usable = null;  // and whether it is usable; until then no stale "(not used)"
            if (!value) input.value = '';  // a Save of spaces is a Clear
            say(status, value ? 'Saved' : 'Cleared');
        }
        renderCampaigns();  // update the "(unsaved change)" note now, not at the next state event
    };
    form.addEventListener('submit', event => { event.preventDefault(); send(input.value.trim(), save); });
    clear.addEventListener('click', () => { input.value = ''; remember(); send('', clear); });  // a failed Clear keeps the empty box as a draft
    if (c.channel_override && c.override_usable === false) {
        const blocked = current.miner.blocked_channels.includes(c.channel_override.toLowerCase());
        form.append(el('p', blocked ? 'On your blocklist, so it is not used.' : "Not on this campaign's channel list, so it is not used.", { class: 'muted' }));
    }
    return block;
}

function renderCampaigns() {
    const { campaigns, target } = current;
    for (const chip of document.querySelectorAll('#filters .chip[data-status], #filters .chip[data-flag]')) {
        const status = chip.dataset.status, flag = chip.dataset.flag;
        chip.setAttribute('aria-pressed', String(status ? statuses.has(status) : flags.has(flag)));
        // The finish test passes every non-active campaign, so its count is the active ones that can finish.
        chip.querySelector('.count').textContent = campaigns.filter(c => status ? campaignState(c) === status : flag === 'finish' ? campaignState(c) === 'active' && c.can_finish : FLAG_TEST[flag](c)).length;
    }
    const minute = Math.floor(Date.now() / 60000);
    const key = JSON.stringify([campaigns, [...statuses], [...flags], search, [...openRewards], [...openChannels], [...channelDrafts.keys()], target?.campaign_id, current.miner.game_order, current.miner.ignored_rewards]) + minute;
    fill('campaigns-body', key, () => {
        const list = campaigns.filter(matches).sort((a, b) => compareCampaigns(a, b, target?.campaign_id));
        if (list.length) return list.map(c => renderCampaign(c, target?.campaign_id === c.id));
        return [el('p', campaigns.length ? 'No campaigns match these filters.' : 'No campaigns yet. New drops appear here after the next refresh.', { class: 'empty' })];
    });
}

// ---- Health line under the hero: last claim, claim total, and warning and error counts that jump to the log.
function showLog(level) {
    logLevel = level;
    remember('kdm.log', { level });
    setLogStatus('');
    renderLog(logLines);
    $('log').scrollTop = $('log').scrollHeight;
    $('log').scrollIntoView({ block: 'nearest' });
    $('log').focus({ preventScroll: true });
}
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
function renderHealth() {
    const { last_claim: last, claims_count: total, logs, discord } = current;
    const counts = { warn: 0, error: 0 };
    // Count the last 60 minutes before the newest line; both stamps come from the server clock, so no time zone guess.
    const stampOf = line => Date.parse((/^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})/.exec(line) || []).slice(1).join('T')) || 0;
    const cutoff = Math.max(0, ...logs.map(stampOf)) - 3600e3;
    for (const line of logs) { const level = logLevelOf(line); if (level in counts && stampOf(line) >= cutoff) counts[level]++; }
    const rejected = Boolean(discord.configured && discord.failing);
    const { daily_left: daily, daily_case: dailyCase } = current.miner;
    const cases = (current.cases || []).map(c => `${c.name} ${c.progress}/${c.threshold} min${c.progress >= c.threshold ? ' (done)' : c.counted ? '' : ' (not counted)'}`);
    fill('health', JSON.stringify([last, total, counts, rejected, daily, dailyCase, cases]) + Math.floor(Date.now() / 60000), () => {
        const parts = [];
        if (last) {
            const claim = el('span', 'Last claim: ');
            claim.append(el('strong', last.reward), ' ', stamp(ago(last.at), last.at), ` (${plural(total, 'claim')} in total)`);
            parts.push(claim);
        } else {
            parts.push(el('span', 'No drop claimed yet'));
        }
        if (counts.warn || counts.error) {
            for (const [level, word, tone] of [['error', 'error', 'bad'], ['warn', 'warning', 'warn']]) {
                if (!counts[level]) continue;
                const button = el('button', plural(counts[level], word), { type: 'button', class: 'link-btn', 'data-tone': tone, 'data-fk': 'log-' + level, 'aria-label': `${plural(counts[level], word)}, show in the log` });
                button.addEventListener('click', () => showLog(level));
                parts.push(button);
            }
        } else {
            parts.push(el('span', 'No warnings or errors in the log'));
        }
        if (rejected) parts.push(el('a', 'Discord webhook rejected', { href: '#settings', 'data-fk': 'discord-alert' }));
        if (daily > 0) parts.push(el('span', `${dailyCase || 'Daily reward'}: ${daily} min left`));
        if (cases.length) parts.push(el('span', `Cases: ${cases.join(', ')}`));
        return parts;
    });
}

// ---- Channels panel: live channels of the current campaign, with a Watch button per row.
const CHANNEL_LIVE = new Map([[true, ['Live', 'ok']], [false, ['Offline', 'bad']], [null, ['Not checked', '']]]);
const mark = (text, tone) => el('span', text, { class: 'mark', 'data-tone': tone || '' });

function channelRow(c, target, cooldownMin, mode) {
    const li = el('li', null, { class: 'channel-row' + (c.watching ? ' watching' : '') });
    const avatar = el('span', [...c.slug][0]?.toUpperCase() ?? '?', { class: 'avatar', 'aria-hidden': 'true' });
    avatar.dataset.live = String(c.live);
    const body = el('div', null, { class: 'chan-body' });
    const name = newTabLink(c.slug, safeUrl('https://kick.com/' + encodeURIComponent(c.slug)), { class: 'chan-name', 'data-fk': 'l:' + c.slug });
    name.append(icon('ext'));
    body.append(name);
    if (c.title) body.append(el('p', c.title, { class: 'chan-title muted', title: c.title }));
    const meta = el('div', null, { class: 'chan-marks' });
    if (c.viewers != null) {
        const viewers = el('span', null, { class: 'chan-viewers' });
        viewers.append(icon('users'), c.viewers.toLocaleString(), el('span', ' viewers', { class: 'sr-only' }));
        meta.append(viewers);
    }
    if (c.watching) meta.append(mark('Watching', 'ok'));
    if (c.override) meta.append(mode === 'unused' ? mark('Pick not used', 'warn') : mark('Your pick', 'ok'));
    const [liveText, liveTone] = CHANNEL_LIVE.get(c.live) || CHANNEL_LIVE.get(null);
    meta.append(mark(liveText, liveTone));
    if (c.followed) meta.append(mark('Followed'));
    if (c.blocked) meta.append(mark('Blocked', 'bad'));
    if (c.cooling) meta.append(mark(cooldownMin ? `On cooldown ${cooldownMin}${NB}min` : 'On cooldown', 'warn'));
    body.append(meta);
    li.append(avatar, body);
    if (target && !c.watching && !c.blocked && !c.cooling && c.live !== false) {  // an offline channel cannot be watched
        const watch = el('button', c.live === null ? 'Try' : 'Watch', { type: 'button', class: 'secondary small', 'aria-label': (c.live === null ? 'Try watching ' : 'Watch ') + c.slug, 'data-fk': 'w:' + c.slug });
        watch.addEventListener('click', async () => {
            const status = $('action-status');
            status.textContent = '';
            if (await post('/api/campaigns/' + encodeURIComponent(target.campaign_id), { channel: c.slug }, watch, 'The server did not accept that channel.')) {
                // Set with the text: a state event inside the 50 ms would clear the flag before the text lands.
                setTimeout(() => { switching = true; status.textContent = `Switching to ${c.slug}`; }, 50);
            }
        });
        li.append(watch);
    }
    return li;
}

let switching = false;
const LIVE_RANK = new Map([[true, 0], [null, 1], [false, 2]]);
function renderChannels() {
    const { channels, channel_mode: mode, channels_at: at, target, campaigns, cooldowns, miner } = current;
    const pick = mode === 'pick', unused = mode === 'unused';
    const chip = $('channel-mode');
    const camp = campaigns.find(c => c.id === target?.campaign_id);
    setText(chip, pick ? 'Your pick' : unused ? 'Pick not used' : 'Auto');
    chip.dataset.tone = pick ? 'ok' : unused ? 'warn' : '';
    $('channel-auto').hidden = !(pick || unused);
    if (switching) {  // the pending "Switching to X" ends here: the pick was taken or the unused line below says why not
        switching = false;
        setText($('action-status'), '');
    }
    const note = $('channels-note');
    note.hidden = !unused;
    if (unused) setText(note, `${camp?.channel_override || 'The picked channel'} is not live or not usable, so the miner picks automatically`);
    const when = $('channels-at');
    setText(when, at ? 'as of ' + new Date(at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '');
    const signedOut = miner.state === 'needs_login';
    const idle = !target && (!miner.mining_enabled || isPaused());
    const empty = $('channels-empty');
    empty.hidden = channels.length > 0;
    if (!channels.length) {
        const why = signedOut ? 'Sign in to see channels' : idle ? 'No campaign is being mined' : 'No live channels found';
        // The miner's reason often says the same ("No live channel ..."): show it once.
        setText(empty, !idle && !signedOut && miner.reason ? (miner.reason.startsWith('No live channel') ? miner.reason : `${why}. ${miner.reason}`) : why);
    }
    $('channels-list').parentNode.hidden = !channels.length;
    const minutes = new Map(cooldowns.map(c => [c.slug.toLowerCase(), Math.ceil(c.seconds_left / 60)]));
    fill('channels-list', JSON.stringify([channels, target?.campaign_id, [...minutes], mode]), () => [...channels].sort((a, b) => (b.watching - a.watching) || (LIVE_RANK.get(a.live) ?? 1) - (LIVE_RANK.get(b.live) ?? 1))
        .map(c => channelRow(c, target, minutes.get(c.slug.toLowerCase()), mode)));
}
$('channel-auto').addEventListener('click', async event => {
    const id = current.target?.campaign_id;
    if (!id) return;
    if (await post('/api/campaigns/' + encodeURIComponent(id), { channel: '' }, event.currentTarget)) {
        const camp = current.campaigns.find(c => c.id === id);
        if (camp) camp.channel_override = '';  // the next state event brings the stored value
        $('channels-title').focus();  // the button hides once the mode is auto
        say($('action-status'), 'Back to automatic channel choice');
    }
});

// ---- Mining queue: the order the miner works through, next reward first.
function renderQueue() {
    const { queue, campaigns } = current;
    $('queue-empty').hidden = queue.length > 0;
    fill('queue-list', JSON.stringify([queue, campaigns.map(c => [c.id, c.game_image])]), () => queue.map(q => {
        const li = el('li', null, { class: 'queue-row' + (q.watching ? ' watching' : '') });
        li.append(picture(campaigns.find(c => c.id === q.id)?.game_image, 36, 48));
        const body = el('div', null, { class: 'queue-body' });
        const head = el('div', null, { class: 'queue-head' });
        head.append(el('strong', q.name));
        if (q.watching) head.append(mark('Watching', 'ok'));
        if (!q.can_finish) head.append(mark('Will not finish', 'warn'));
        if (q.urgent) head.append(mark('Ends soon', 'warn'));
        if (q.at_risk) head.append(mark('At risk', 'warn'));
        body.append(head);
        if (q.at_risk) body.append(el('p', q.reach ? `Reaches ${q.reach} at most` : 'Reaches no reward', { class: 'muted' }));
        if (q.game && q.game.toLowerCase() !== q.name.toLowerCase()) body.append(el('p', q.game, { class: 'muted' }));
        body.append(el('p', `Next: ${q.reward}`, { class: 'queue-next' }), bar(q.minutes, q.required, 'Progress for ' + q.reward));
        body.append(el('p', `${q.minutes} / ${q.required}${NB}min`, { class: 'muted nw' }));
        li.append(body);
        return li;
    }));
}

// ---- Starting soon: campaigns that start within a week, under the queue.
function renderUpNext() {
    const soon = Date.now() + UPNEXT_DAYS * 864e5;
    const list = current.campaigns.filter(c => campaignState(c) === 'upcoming' && c.starts_at && new Date(c.starts_at) <= soon)
        .sort((a, b) => time(a.starts_at) - time(b.starts_at));
    $('upnext').hidden = !list.length;
    fill('upnext-list', JSON.stringify(list.map(c => [c.id, c.name, c.game, c.starts_at])) + Math.floor(Date.now() / 60000), () => list.map(c => {
        const when = el('strong', startsText(c.starts_at));
        when.title = 'Starts ' + new Date(c.starts_at).toLocaleString();
        const item = el('li');
        item.append(when, el('span', c.game || '', { class: 'muted' }), el('span', c.name));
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
    for (const group of list) group.campaigns.sort((a, b) => compareCampaigns(a, b, null));
    $('sponsors').hidden = !list.length;
    const count = list.length ? `(${list.length})` : '';
    if ($('sponsors-count').textContent !== count) $('sponsors-count').textContent = count;
    const key = JSON.stringify(list.map(g => [g.name, g.waiting, g.campaigns.map(c => [c.id, c.name, c.game, c.link_url])])) + Math.floor(Date.now() / 60000);
    fill('sponsors-body', key, () => list.map(group => {
        const item = el('li');
        const head = el('div', null, { class: 'sponsor-head' });
        head.append(el('strong', group.name));
        if (group.waiting) head.append(pill('Claim waiting', 'warn'));
        const link = newTabLink(`Link ${group.name} account`, safeUrl(group.campaigns[0].link_url), { class: 'button secondary', 'data-fk': 'sp' + group.name });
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
let historyRows = [], historyKey = null, historyError = false, historyRequest = 0, historyPending = false;

async function loadHistory() {
    if (historyPending) return;  // the next state push fetches again if the data moved meanwhile
    historyPending = true;
    const id = ++historyRequest;  // a slow older answer must not overwrite a newer one
    if (historyKey === null) setHistoryStatus('Loading history\u2026');
    try {
        const response = await fetch('/api/history', { cache: 'no-store' });
        if (!response.ok) throw new Error(String(response.status));
        const data = await response.json();
        if (id !== historyRequest) return;
        const claims = data.claims || [];
        historyRows = claims.slice().sort((a, b) => new Date(b.at) - new Date(a.at));
        historyKey = `${claims.length}|${claims[0]?.at || ''}`;
        historyError = false;
    } catch (_) {
        if (id !== historyRequest) return;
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
        box.replaceChildren(text);
        if (retry) {
            const button = el('button', 'Retry', { type: 'button', class: 'secondary' });
            button.addEventListener('click', loadHistory);
            box.append(' ', button);
        }
    }
}

const pad = n => String(n).padStart(2, '0');
const localDay = date => `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;

function historyFiltered() {
    const game = $('history-game').value.trim().toLowerCase();
    const since = $('history-since').value;  // yyyy-mm-dd, compared with the viewer's local date
    return historyRows.filter(c => (!game || (c.game || '').toLowerCase().includes(game))
        && (!since || localDay(new Date(c.at)) >= since));
}

// Kick drops FAQ: an item can take up to 10 minutes to arrive after a claim.
const DELIVERY_WINDOW = 10 * 60 * 1000;
let deliveryTimer;
function renderHistory() {
    clearTimeout(deliveryTimer);
    let soonest = Infinity;
    const rows = historyFiltered();
    const total = `Total drops: ${rows.length}`;
    if ($('history-total').textContent !== total) $('history-total').textContent = total;
    if (historyError) setHistoryStatus('Could not load the history.', true);
    else if (historyKey === null) setHistoryStatus('Loading history\u2026');
    else if (!historyRows.length) setHistoryStatus('Nothing claimed yet. Finished rewards are listed here.');
    else if (!rows.length) setHistoryStatus('No drops match these filters.');
    else setHistoryStatus('');
    $('history-export').setAttribute('aria-disabled', String(!rows.length));
    $('history-table').closest('.table-wrap').hidden = !rows.length;
    $('history-body').replaceChildren(...rows.map(c => {
        const row = el('tr');
        row.append(el('td'));
        // Rewards claimed outside the miner are stored with the time the miner first saw them.
        if (c.source === 'kick') row.firstChild.append(el('span', 'First seen ', { class: 'muted' }));
        row.firstChild.append(stamp(new Date(c.at).toLocaleString([], { dateStyle: 'short', timeStyle: 'short' }), c.at));
        const cell = el('td');
        const drop = el('div', null, { class: 'drop' });
        drop.append(picture(c.image, 28, 28));
        const words = el('span', null, { class: 'drop-text' });
        words.append(el('span', c.reward));
        if (c.source === 'kick') words.append(el('span', 'Claimed on Kick', { class: 'kick-mark' }));
        const age = Date.now() - new Date(c.at).getTime();
        if (c.source === 'miner' && age < DELIVERY_WINDOW) {
            words.append(el('span', 'Delivery can take up to 10 minutes', { class: 'muted note' }));
            soonest = Math.min(soonest, DELIVERY_WINDOW - age);
        }
        drop.append(words);
        cell.append(drop);
        row.append(cell, el('td', c.game || '\u2014'), el('td', c.campaign), el('td', c.minutes ?? '\u2014', { class: 'num' }));
        return row;
    }));
    const perGame = new Map();
    for (const c of rows) {
        const g = perGame.get(c.game || 'Unknown game') || { drops: 0, minutes: 0 };
        g.drops += 1;
        g.minutes += c.minutes || 0;
        perGame.set(c.game || 'Unknown game', g);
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
    // setTimeout fires at once above 2**31-1 ms (about 24.8 days); the next render reschedules.
    if (soonest < Infinity) deliveryTimer = setTimeout(renderHistory, Math.min(soonest + 1000, 2 ** 31 - 1));
    $('history-stats-body').replaceChildren(rows.length ? stats : el('p', 'No drops to total.', { class: 'muted' }));
}

// One place for CSV escaping: quotes doubled, formula-looking cells get a leading apostrophe.
function csvCell(value) {
    let text = String(value ?? '');
    if (/^[=+\-@\t\r]/.test(text)) text = "'" + text;
    return /[",\n\r]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
}

function toCsv(rows) {
    const lines = [['Date and time', 'Date kind', 'Drop', 'Game', 'Campaign', 'Minutes', 'Claimed on Kick']];
    for (const c of rows) {
        const when = new Date(c.at);
        lines.push([isNaN(when) ? c.at : `${localDay(when)} ${pad(when.getHours())}:${pad(when.getMinutes())}`,
            c.source === 'kick' ? 'first_seen' : 'claimed', c.reward, c.game || '', c.campaign, c.minutes ?? '', c.source === 'kick' ? 'yes' : 'no']);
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
const LOG_TONE = { error: 'bad', warn: 'warn' };
function logLevelOf(line) {
    if (/^\S+ \S+ (ERROR|CRITICAL) /.test(line)) return 'error';
    return /^\S+ \S+ WARNING /.test(line) ? 'warn' : 'info';
}

// "2025-01-01 12:00:00,000 INFO dev: message" -> "12:00:00 INFO message"; the download keeps the raw line.
const LOG_LINE = /^\S+ (\d{2}:\d{2}:\d{2})\S* (\S+) \S+?: ([\s\S]*)$/;
function shortLine(line) {
    const m = LOG_LINE.exec(line);
    return m ? `${m[1]} ${m[2]} ${m[3]}` : line;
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
    for (const chip of document.querySelectorAll('#log-filters .chip')) chip.setAttribute('aria-pressed', String(chip.dataset.level === logLevel));
    const log = $('log');
    let s = 0;  // s = old.length always fits (Clear log, reconnect, first fill): every span is rebuilt
    while (!logShifted(logOld, lines, s)) s++;
    const fresh = lines.slice(logOld.length - s);
    if (!s && !fresh.length && logShownLevel === logLevel) return;
    const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
    for (const span of logSpans.splice(0, s)) span.remove();
    const spans = fresh.map(line => {
        const tone = LOG_TONE[logLevelOf(line)];
        return el('span', shortLine(line), tone ? { class: tone } : {});
    });
    log.append(...spans);
    logSpans.push(...spans);
    logOld = lines;
    logShownLevel = logLevel;
    let visible = 0;
    logSpans.forEach((span, i) => {
        const hide = logLevel !== 'all' && logLevel !== logLevelOf(lines[i]);
        if (span.hidden !== hide) span.hidden = hide;
        if (!hide) visible++;
    });
    if (visible) logEmpty.remove();
    else {
        const text = lines.length ? 'No lines at this level.' : 'No log lines yet.';
        if (logEmpty.textContent !== text) logEmpty.textContent = text;
        if (logEmpty.parentNode !== log) log.prepend(logEmpty);
    }
    if (atBottom) log.scrollTop = log.scrollHeight;
}

$('log-filters').addEventListener('click', event => {
    const chip = event.target.closest('.chip');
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

// state.session comes from the server; an older server sends none.
function renderSession(session) {
    const when = session?.expires ? new Date(session.expires) : null;
    const soon = when && when - Date.now() < 3 * 24 * 3600 * 1000;
    const expiry = $('kick-session-expiry');
    const verb = when && when <= Date.now() ? 'expired on' : 'expires';
    setText(expiry, !session ? '' : when ? `Session ${verb} ${when.toLocaleString()}.` : 'Session expiry: unknown.');
    expiry.classList.toggle('skip-note', Boolean(soon));
    expiry.classList.toggle('muted', !soon);
    setText($('kick-session-check'), session?.check ? `Last check: ${session.check}` : '');
}

function renderHeader(miner, target) {
    const [label, tone] = MINER_STATES[miner.state] || [miner.state, ''];
    const needsLogin = miner.state === 'needs_login';
    // One pill for session and miner state. #status is a live region: write it only when its text changed, or every push re-announces it.
    let [pillText, pillTone] = [label, tone];
    if (needsLogin) [pillText, pillTone] = ['Signed out', 'bad'];
    else if (isPaused()) [pillText, pillTone] = ['Paused until ' + untilText(miner.paused_until), 'warn'];
    else if (target) [pillText, pillTone] = ['Watching ' + (target.channel_name || target.channel), 'ok'];
    else if (miner.mining_enabled && miner.state === 'idle') [pillText, pillTone] = isWaiting(miner.reason) ? [miner.idle_channel ? 'Idle watching ' + miner.idle_channel : 'Waiting for a live channel', ''] : ['Kick error, retrying', 'warn'];
    const statusBadge = $('status-badge');
    if (statusBadge.textContent !== pillText) {
        statusBadge.textContent = pillText;
        statusBadge.title = pillText;
    }
    statusBadge.dataset.tone = pillTone;
    const refreshed = $('refreshed');
    refreshed.textContent = miner.last_refresh ? ago(miner.last_refresh) : 'never';
    refreshed.dateTime = miner.last_refresh || '';
    refreshed.title = miner.last_refresh ? new Date(miner.last_refresh).toLocaleString() : '';
    const toggle = miningButton($('toggle'));
    toggle.disabled = false;  // only the markup's initial disabled state; in-flight requests use aria-disabled
}

function placeLoginPanel(needsLogin) {
    // One sign-in panel: prominent under the hero while signed out, in Settings otherwise.
    const panel = $('login');
    const slot = needsLogin ? $('now').parentNode : $('settings-kick-slot');
    if (needsLogin ? panel.previousElementSibling !== $('now') : panel.parentNode !== slot) {
        needsLogin ? $('now').after(panel) : slot.append(panel);
    }
    panel.hidden = false;
    $('login-title').textContent = needsLogin ? 'Sign-in window' : 'Kick sign-in';
    $('kick-token-title').textContent = needsLogin ? 'Or paste your Kick session token' : 'Replace the session with a token';
    // Same markup in two places: keep the outline consistent (h2/h3 under the page, h3/h4 inside Settings).
    $('login-title').setAttribute('aria-level', needsLogin ? 2 : 3);
    $('kick-token-title').setAttribute('aria-level', needsLogin ? 3 : 4);
    $('kick-helper-title').setAttribute('aria-level', needsLogin ? 3 : 4);
}

function render(state) {
    current = state;
    const { miner, target, claims_count: claimsCount, claims_latest: claimsLatest, login, logs } = state;
    const needsLogin = miner.state === 'needs_login';
    renderHeader(miner, target);
    placeLoginPanel(needsLogin);
    renderSession(needsLogin ? null : state.session);
    loginPanel.update(login, !needsLogin);
    $('pause-btn').hidden = !miner.mining_enabled || isPaused() || needsLogin;
    if ($('pause-btn').hidden) closePause(false);
    $('main-grid').classList.toggle('needs-login', needsLogin);
    renderNow();
    renderHealth();
    renderChannels();
    renderQueue();
    renderCampaigns();
    renderUpNext();
    renderSponsors();
    renderPriority();
    renderDiscord();
    for (const row of SWITCHES) if (!row.busy) $(row.id).checked = !!current.miner[row.key];
    renderLists();
    renderFollowed();
    renderReload();
    if (page === 'history' && !historyError && `${claimsCount}|${claimsLatest}` !== historyKey) loadHistory();
    renderLog(logs);
    setText($('version'), 'Version ' + state.version);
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
    const until = new Date();
    if (choice.dataset.until === 'midnight') until.setHours(24, 0, 0, 0);  // next local midnight
    else until.setMinutes(until.getMinutes() + Number(choice.dataset.minutes));
    if (await post('/api/miner/pause', { until: until.toISOString() }, choice)) { closePause(false); $('toggle').focus(); }
    else if (!current.miner.mining_enabled) $('error').textContent = 'Start mining first.';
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
    if (reloadSince === undefined || current.miner.last_refresh === reloadSince) return;
    reloadSince = undefined;
    clearTimeout(reloadTimer);
    setReloadStatus('Updated ' + ago(current.miner.last_refresh));
    reloadTimer = setTimeout(() => setReloadStatus(''), 30000);
}
$('reload').addEventListener('click', async event => {
    const button = event.currentTarget;
    if (button.getAttribute('aria-disabled') === 'true') return;
    button.setAttribute('aria-disabled', 'true');
    clearTimeout(reloadTimer);
    setReloadStatus('Refreshing\u2026');
    reloadSince = current ? current.miner.last_refresh : null;
    try {
        const response = await fetch('/api/campaigns/reload', { method: 'POST' });
        if (response.status === 429) {
            reloadSince = undefined;
            const wait = Number((await response.json()).retry_after) || 30;
            setReloadStatus(`Try again in ${wait}${NB}s`);
        } else if (!response.ok) {
            throw new Error(String(response.status));
        } else if (reloadSince !== undefined) {  // the new last_refresh may already have arrived
            // A stopped, paused or signed-out miner never refreshes: do not wait forever.
            reloadTimer = setTimeout(() => { reloadSince = undefined; setReloadStatus('No refresh happened. Is mining running?'); }, 20000);
        }
    } catch (_) {
        reloadSince = undefined;
        setReloadStatus('The reload failed. Try again.');
    } finally {
        button.removeAttribute('aria-disabled');
    }
});

// ---- Mining priority: every change is saved at once; the list re-renders from the saved copy.
let savingMining = false;
async function saveMining(patch, control, focusKey, statusId = 'priority-status') {
    if (savingMining) return;
    savingMining = true;
    const status = $(statusId);
    status.textContent = '';
    try {
        const next = { ...current.miner, ...patch };
        const body = { game_order: next.game_order, unlisted: next.unlisted, order: next.mining_order, mine_unlinked: next.mine_unlinked };
        if (!await post('/api/settings/mining', body, control)) return;
        Object.assign(current.miner, patch);
        renderPriority();
        renderCampaigns();
        if (focusKey) focusFk($('priority'), focusKey)?.focus();
        say(status, 'Saved');
    } finally {
        savingMining = false;
    }
}

function priorityRow(game, index, order, games) {
    const item = el('li');
    const name = el('span', game.name, { class: 'gname' });
    if (!games.has(game.id)) name.append(el('span', 'no campaign now', { class: 'muted' }));
    const actions = el('div', null, { class: 'row-actions' });
    const make = (iconName, label, key, disabled, run) => {
        const button = el('button', null, { type: 'button', class: 'secondary icon-btn', 'aria-label': `${label} ${game.name}`, 'data-fk': key + game.id });
        button.append(icon(iconName));
        if (disabled) button.setAttribute('aria-disabled', 'true');
        button.addEventListener('click', () => { if (!disabled) run(button); });
        return button;
    };
    const move = (by, key) => button => {
        const next = order.slice();
        next.splice(index + by, 0, next.splice(index, 1)[0]);
        return saveMining({ game_order: next }, button, key + game.id);
    };
    actions.append(
        make('up', 'Move up', 'up', index === 0, move(-1, 'up')),
        make('down', 'Move down', 'down', index === order.length - 1, move(1, 'down')),
        make('close', 'Remove', 'rm', false, button => {
            const next = order.filter(g => g.id !== game.id);
            const neighbour = order[index + 1] || order[index - 1];
            return saveMining({ game_order: next }, button, neighbour ? 'rm' + neighbour.id : 'add');
        }),
    );
    item.append(el('span', String(index + 1), { class: 'rank' }), name, actions);
    return item;
}

function renderPriority() {
    const { game_order: order, unlisted, mining_order: miningOrder, mine_unlinked: mineUnlinked } = current.miner;
    const games = new Map();  // game id -> name, for games with a current campaign
    for (const c of current.campaigns) if (c.game_id != null && !games.has(c.game_id)) games.set(c.game_id, c.game || 'Game ' + c.game_id);
    fill('priority-list', JSON.stringify([order, [...games.keys()]]), () => order.map((g, i) => priorityRow(g, i, order, games)));
    $('priority-empty').hidden = order.length > 0;
    const choices = [...games].filter(([id]) => !order.some(g => g.id === id)).sort((a, b) => a[1].localeCompare(b[1]));
    fill('priority-add', JSON.stringify(choices), () => [el('option', choices.length ? 'Choose a game' : 'No other games in the campaigns', { value: '' }),
        ...choices.map(([id, name]) => el('option', name, { value: String(id) }))]);
    for (const radio of document.querySelectorAll('input[name=unlisted]')) radio.checked = radio.value === unlisted;
    for (const radio of document.querySelectorAll('input[name=mining-order]')) radio.checked = radio.value === miningOrder;
    $('mine-unlinked').checked = mineUnlinked;
}
$('priority-add-btn').dataset.fk = 'add';
$('priority-add-btn').addEventListener('click', event => {
    const select = $('priority-add'), id = Number(select.value);
    if (!select.value) { $('priority-status').textContent = 'Choose a game first.'; select.focus(); return; }
    const name = [...select.selectedOptions[0].textContent].slice(0, 100).join('');  // the server caps names at 100 characters
    const order = current.miner.game_order;
    if (order.length >= 200) { $('priority-status').textContent = 'The list holds at most 200 games.'; return; }
    saveMining({ game_order: [...order, { id, name }] }, event.currentTarget, 'add');
});
const miningControl = (control, key, value) => control.addEventListener('change', () => {
    if (savingMining) renderPriority(); else saveMining({ [key]: value(control) }, control, null, 'mining-status');
});
for (const radio of document.querySelectorAll('input[name=unlisted]')) miningControl(radio, 'unlisted', r => r.value);
for (const radio of document.querySelectorAll('input[name=mining-order]')) miningControl(radio, 'mining_order', r => r.value);
miningControl($('mine-unlinked'), 'mine_unlinked', box => box.checked);

// ---- Switches saved at once (reward cases, daily session check, idle watch): the box returns to the saved state when the save fails.
// The idle channel list is in LISTS below.
function bindSwitch(id, path, key, statusId) {
    const row = { id, key, busy: false };
    $(id).addEventListener('change', async event => {
        const box = event.currentTarget, status = $(statusId);
        row.busy = true;
        status.textContent = '';
        const saved = await post(path, { enabled: box.checked }, box);
        row.busy = false;
        if (saved) current.miner[key] = box.checked;
        else box.checked = !!current.miner[key];
        say(status, saved ? 'Saved' : '');
    });
    return row;
}
const SWITCHES = [
    bindSwitch('cases-open', '/api/settings/cases', 'open_cases', 'cases-status'),
    bindSwitch('session-check-on', '/api/settings/session-check', 'session_check', 'session-check-status'),
    bindSwitch('idle-on', '/api/settings/idle-watch', 'idle_watch', 'idle-status'),
];

// ---- Discord webhook: the URL is write-only; the page only ever sees whether one exists and its last 4 characters.
const discordStatus = $('discord-status');
let discordBusy = false;
function renderDiscord() {
    const d = current.discord;
    setText($('discord-hint'), d.configured ? 'Webhook ending in …' + d.hint : 'No webhook saved.');
    setText($('discord-mention-hint'), d.mention ? 'Mention ending in …' + d.mention_hint : 'No mention saved.');
    for (const id of ['discord-test', 'discord-remove']) $(id).hidden = !d.configured;
    for (const box of document.querySelectorAll('#discord [data-event]')) {
        if (!discordBusy) box.checked = !!d.events[box.dataset.event];
    }
    const alerts = [];
    if (d.configured && d.failing) alerts.push(`Discord rejected the webhook (${d.failing}). Nothing is sent until you save a new URL or a test succeeds.`);
    if (d.dropped) alerts.push('Some messages were dropped (too many at once).');
    setText($('discord-alert'), alerts.join(' '));
}
async function discordPost(path, body, button) {
    if (discordBusy) return null;
    discordBusy = true;
    button?.setAttribute('aria-disabled', 'true');
    try {
        const response = await fetch(path, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}),
        });
        let data = {};
        try { data = await response.json(); } catch (_) { /* no body */ }
        return { status: response.status, data };
    } catch (_) {
        return { status: 0, data: {} };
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
    if (!url) { say(discordStatus, 'Paste a webhook URL first.'); input.focus(); return; }
    const result = await discordPost('/api/settings/discord', { url }, $('discord-save'));
    if (!result) return;
    if (result.status === 200) { input.value = ''; say(discordStatus, 'Saved'); }
    else if (result.status === 422) say(discordStatus, 'That is not a Discord webhook URL.');
    else say(discordStatus, 'The request failed. Try again.');
});
$('discord-mention-form').addEventListener('submit', async event => {
    event.preventDefault();
    const input = $('discord-mention');
    const result = await discordPost('/api/settings/discord', { mention: input.value.trim() }, $('discord-mention-save'));
    if (!result) return;
    if (result.status === 200) { input.value = ''; say(discordStatus, 'Saved'); }
    else if (result.status === 400) say(discordStatus, 'That is not a Discord user id or & and a role id.');
    else say(discordStatus, 'The request failed. Try again.');
});
$('discord-test').addEventListener('click', async event => {
    const result = await discordPost('/api/discord/test', {}, event.currentTarget);
    if (!result) return;
    const { result: outcome, status } = result.data;
    if (result.status === 409) say(discordStatus, 'Save a webhook first.');
    else if (result.status === 429) say(discordStatus, 'Wait a few seconds before the next test.');
    else if (result.status !== 200) say(discordStatus, 'The request failed. Try again.');
    else if (outcome === 'ok') say(discordStatus, 'Test sent');
    else if (outcome === 'rejected') say(discordStatus, `Discord rejected the webhook (${status})`);
    else if (status) say(discordStatus, `Discord answered with status ${status}.`);
    else say(discordStatus, 'Discord could not be reached.');
});
$('discord-remove').addEventListener('click', async event => {
    if (!confirm('Remove the Discord webhook? No messages are sent until you save one again.')) return;
    const result = await discordPost('/api/settings/discord', { remove: true }, event.currentTarget);
    if (!result) return;
    say(discordStatus, result.status === 200 ? 'Removed' : 'The request failed. Try again.');
    if (result.status === 200) $('discord-url').focus();  // the Remove button just hid
});
// A switch changed while a request ran waits here; it is saved when that request ends.
const queuedBoxes = new Set();
async function saveEvent(box) {
    const name = box.dataset.event;
    // Post until the box and the saved state agree, so the box never shows an unsaved state.
    while (box.checked !== !!current.discord.events[name]) {
        const want = box.checked;
        const result = await discordPost('/api/settings/discord', { events: { [name]: want } });
        if (!result) { queuedBoxes.add(box); return; }  // another request started first
        if (result.status === 200) { current.discord.events[name] = want; say(discordStatus, 'Saved'); continue; }
        box.checked = !!current.discord.events[name];
        say(discordStatus, 'The request failed. Try again.');
        return;
    }
}
async function flushQueuedBoxes() {
    for (const box of [...queuedBoxes]) {
        queuedBoxes.delete(box);
        await saveEvent(box);
    }
}
for (const box of document.querySelectorAll('#discord [data-event]')) {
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
let savingLists = false;
async function saveList(kind, items, control, focusKey) {
    if (savingLists) return false;
    savingLists = true;
    // Block and Ignore also run on Main and Inventory; their message goes to a status region on that page.
    // Decided before rendering: renderLists() detaches a Remove button, and contains() would then be false.
    const inSettings = $('settings-groups').contains(control);
    const status = inSettings ? $(kind + '-status') : $('action-status');
    status.textContent = '';
    try {
        if (!await post(LISTS[kind].path, { [LISTS[kind].body]: items }, control)) return false;
        current.miner[LISTS[kind].key] = items;
        renderLists();
        if (kind === 'idle') loadFollowed();  // a channel taken off the ranking is a follow again
        renderCampaigns();
        if (focusKey && inSettings) focusFk($('settings-groups'), focusKey)?.focus();
        say(status, 'Saved');
        return true;
    } finally {
        savingLists = false;
    }
}

function blockButton(target) {
    const name = target.channel_name || target.channel;
    const button = el('button', null, { type: 'button', class: 'secondary', 'aria-label': 'Block channel ' + name, 'data-fk': 'block' });
    button.append(icon('close'), el('span', 'Block channel'));
    button.addEventListener('click', () => {
        const slug = target.channel.toLowerCase();
        if (listOf('blocked').includes(slug)) { $('action-status').textContent = name + ' is already blocked.'; return; }
        if (!confirm(`Block ${name}? The miner will not watch this channel until you unblock it in Settings.`)) return;
        saveList('blocked', [...listOf('blocked'), slug], button);
    });
    return button;
}

function ignoreButton(r, c, ignored) {
    // The accessible name starts with the visible text (WCAG label in name), so no aria-pressed.
    const verb = ignored ? 'Unignore' : 'Ignore';
    const button = el('button', verb, {
        type: 'button', class: 'ignore-btn',
        'aria-label': `${verb} ${r.name} (${c.name})`, 'data-fk': 'ig' + c.id + '|' + r.id,
    });
    button.addEventListener('click', () => {
        const key = rewardKey(r.name);
        const rest = listOf('ignored').filter(n => rewardKey(n) !== key);
        saveList('ignored', ignored ? rest : [...rest, cutName(r.name)], button);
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
                type: 'button', class: 'secondary', 'aria-label': 'Remove ' + name, 'data-fk': `rm:${kind}:${name}`,
            });
            const neighbour = items[i + 1] ?? items[i - 1];
            button.addEventListener('click', () => saveList(kind, items.filter(n => n !== name), button, neighbour === undefined ? ({ blocked: 'blocked-add', idle: 'idle-add' }[kind] ?? 'ignored-title') : `rm:${kind}:${neighbour}`));
            item.append(el('span', name, { class: 'gname' }), button);
            return item;
        }));
        $(kind + '-empty').hidden = items.length > 0;
    }
}
// ---- Followed channels: the ranked idle list (move, unrank) and the follows not ranked yet.
const MAX_IDLE = 50;  // as MAX_IDLE in src/config.py
let followedRows = { ranked: [], unranked: [] }, loadingFollowed = false;
// Read on each state event while Settings is open; the server answers from its cache, with no Kick request.
async function loadFollowed() {
    if (loadingFollowed) return;
    loadingFollowed = true;
    try {
        const response = await fetch('/api/followed', { cache: 'no-store' });
        if (response.ok) { followedRows = await response.json(); renderIdle(); }
    } catch (_) { /* the card keeps its last rows */ } finally {
        loadingFollowed = false;
    }
}
const liveText = live => live === true ? 'Live' : live === false ? 'Offline' : '';
// Badge from the miner's balance reading (state: earning, flat, or unknown); only for channels it has read.
const pointsText = p => p ? `${p.balance.toLocaleString()} points${p.state === 'earning' ? ', earning' : p.state === 'flat' ? ', flat' : ''}` : '';
function channelLabel(slug, live, points) {
    const label = el('span', slug, { class: 'gname' });
    if (liveText(live)) label.append(el('span', liveText(live), { class: 'muted' }));
    if (points) label.append(el('span', pointsText(points), { class: 'muted' }));
    return label;
}
function idleRow(name, index, items, row) {
    const item = el('li');
    const actions = el('div', null, { class: 'row-actions' });
    const make = (iconName, verb, key, disabled, next, focusKey) => {
        const button = el('button', null, { type: 'button', class: 'secondary icon-btn', 'aria-label': `${verb} ${name}`, 'data-fk': `${key}:idle:${name}` });
        button.append(icon(iconName));
        if (disabled) button.setAttribute('aria-disabled', 'true');
        button.addEventListener('click', () => { if (!disabled) saveList('idle', next(), button, focusKey); });
        return button;
    };
    const moved = by => () => {
        const next = items.slice();
        next.splice(index + by, 0, next.splice(index, 1)[0]);
        return next;
    };
    const neighbour = items[index + 1] ?? items[index - 1];
    actions.append(
        make('up', 'Move up', 'up', index === 0, moved(-1), `up:idle:${name}`),
        make('down', 'Move down', 'down', index === items.length - 1, moved(1), `down:idle:${name}`),
        make('close', 'Unrank', 'rm', false, () => items.filter(n => n !== name), neighbour === undefined ? 'idle-add' : `rm:idle:${neighbour}`),
    );
    item.append(el('span', String(index + 1), { class: 'rank' }), channelLabel(name, row?.live, row?.points), actions);
    return item;
}
function followRow(row, ranked) {
    const slug = row.slug.toLowerCase();
    const item = el('li');
    item.append(channelLabel(row.slug, row.live, row.points));
    if (/^[a-z0-9_-]{1,50}$/.test(slug)) {  // the server refuses other names
        const button = el('button', 'Rank', { type: 'button', class: 'secondary', 'aria-label': 'Rank ' + row.slug, 'data-fk': 'rank:idle:' + slug });
        button.addEventListener('click', () => {
            if (ranked.length >= MAX_IDLE) { $('idle-status').textContent = `The list holds at most ${MAX_IDLE} channels.`; return; }
            saveList('idle', [...ranked, slug], button, 'rm:idle:' + slug);
        });
        item.append(button);
    }
    return item;
}
function renderIdle() {
    const ranked = listOf('idle');
    const rows = new Map([...followedRows.ranked, ...followedRows.unranked].map(r => [r.slug.toLowerCase(), r]));
    const rest = followedRows.unranked.filter(r => !ranked.includes(r.slug.toLowerCase()));
    fill('idle-list', JSON.stringify([ranked, ranked.map(n => [rows.get(n)?.live, rows.get(n)?.points])]), () => ranked.map((name, i) => idleRow(name, i, ranked, rows.get(name))));
    fill('followed-list', JSON.stringify([rest, ranked]), () => rest.map(r => followRow(r, ranked)));
    $('idle-empty').hidden = ranked.length > 0;
    $('followed-empty').hidden = rest.length > 0;
}
function renderFollowed() {
    if (page === 'settings') loadFollowed();
    const { loaded, count } = current.followed;
    $('followed-info').textContent = loaded ? 'Followed channels: ' + count : 'Followed channels: not loaded';
}
$('ignored-title').dataset.fk = 'ignored-title';
$('ignored-title').tabIndex = -1;  // focus lands here when the last ignored reward is removed
function addChannel(kind, limit, dupText) {
    $(kind + '-add').dataset.fk = kind + '-add';
    $(kind + '-form').addEventListener('submit', async event => {
        event.preventDefault();
        const status = $(kind + '-status'), input = $(kind + '-add');
        // Accept a pasted channel link as well as the bare name.
        const slug = channelSlug(input.value);
        if (!/^[a-z0-9_-]{1,50}$/.test(slug)) { status.textContent = 'Enter a channel name: letters, digits, - and _ only.'; input.focus(); return; }
        if (listOf(kind).includes(slug)) { status.textContent = slug + dupText; return; }
        if (listOf(kind).length >= limit) { status.textContent = `The list holds at most ${limit} channels.`; return; }
        if (await saveList(kind, [...listOf(kind), slug], $(kind + '-add-btn'), kind + '-add')) input.value = '';
    });
}
addChannel('blocked', 200, ' is already blocked.');
addChannel('idle', MAX_IDLE, ' is already ranked.');

// Hash routing: #main (also #dashboard), #inventory, #history, #settings, #help. Unknown hashes keep the page.
function showPage(name, focus) {
    if (name === page) return;
    page = name;
    for (const id of PAGES) {
        $('page-' + id).hidden = id !== name;
        const link = document.querySelector(`.pages a[data-page="${id}"]`);
        if (id === name) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
    }
    document.title = (name === 'main' ? '' : $('page-' + name).dataset.title + ' \u00b7 ') + 'KickDropFarmer';
    if (name === 'history') loadHistory();
    if (current) render(current);
    if (focus) { window.scrollTo(0, 0); $('content').focus({ preventScroll: true }); }
}

function route(focus) {
    const hash = location.hash.slice(1);
    const name = hash === 'dashboard' ? 'main' : hash;
    if (PAGES.includes(name)) showPage(name, focus);
    else if (page === null) showPage('main', false);
}
window.addEventListener('hashchange', () => route(true));
document.querySelector('.skip').addEventListener('click', event => {
    event.preventDefault();
    $('content').focus();
});
$('filters').addEventListener('click', event => {
    const chip = event.target.closest('.chip');
    if (!chip) return;
    if (chip.id === 'clear-filters') {
        statuses.clear(); flags.clear(); DEFAULT_STATUSES.forEach(k => statuses.add(k));
        search = ''; $('campaign-search').value = '';
    } else {
        const set = chip.dataset.status ? statuses : flags, key = chip.dataset.status || chip.dataset.flag;
        if (!set.delete(key)) set.add(key);
    }
    saveInventoryFilters();
    if (current) renderCampaigns();
});
$('campaign-search').addEventListener('input', event => {
    search = event.target.value;
    if (current) renderCampaigns();
});
for (const id of ['history-game', 'history-since']) $(id).addEventListener('input', () => { saveHistoryFilters(); renderHistory(); });
{
    const inventory = stored('kdm.inventory'), history = stored('kdm.history');
    if (Array.isArray(inventory.statuses) && Array.isArray(inventory.flags)) {
        statuses.clear(); flags.clear();
        inventory.statuses.filter(k => STATUS_KEYS.includes(k)).forEach(k => statuses.add(k));
        inventory.flags.filter(k => FLAG_KEYS.includes(k)).forEach(k => flags.add(k));
    }
    const logPref = stored('kdm.log');
    if (LOG_LEVELS.includes(logPref.level)) logLevel = logPref.level;
    if (typeof history.game === 'string') $('history-game').value = history.game.slice(0, 100);
    if (typeof history.since === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(history.since)) $('history-since').value = history.since;
}
$('history-export').addEventListener('click', exportCsv);
route(false);

$('toggle').addEventListener('click', toggleMining);

socket.on('state', render);
socket.on('connect', () => { $('error').textContent = ''; });
socket.on('disconnect', () => { $('error').textContent = 'Connection lost. Reconnecting\u2026'; });
fetch('/api/state', { cache: 'no-store' }).then(r => r.json()).then(state => { if (!current) render(state); })
    .catch(() => { $('error').textContent = 'Could not load the dashboard state. Reload the page.'; });
setInterval(() => current && render(current), 60000);
