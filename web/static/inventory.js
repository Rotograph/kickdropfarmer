// Inventory: which group a campaign is in, and what keeps its place when the list is drawn again.
// Declarations only. This file loads before app.js, whose helpers it calls once a state is there.
const GROUPS = ['needs', 'mining', 'out', 'later', 'ended'];

// The server gives no code when only finished rewards are left and all of those are ignored.
function skipCode(c) {
    if (c.skip_code) return c.skip_code;
    const open = c.rewards.filter(r => !r.claimed);
    return open.length && open.every(r => isIgnored(r.name)) ? 'rewards_ignored' : '';
}

// The watch time is done and a reward the owner wants is not claimed yet. A reward without minutes is not one the miner claims.
function claimPending(c) {
    const open = c.rewards.filter(r => !r.claimed && !isIgnored(r.name));
    return c.enabled && ['', 'rewards_ignored'].includes(skipCode(c)) && open.some(r => r.required > 0) && open.every(r => r.minutes >= r.required);
}

function groupOf(c, queued, watched, at) {
    if (c.needs) return 'needs';
    const state = campaignState(c, at);
    if (state === 'finished' || state === 'expired') return 'ended';
    if (state === 'upcoming') return 'later';
    // The queue leaves out a campaign that earned nothing, but the miner tries it again by itself: no setting is in the way.
    return queued.has(c.id) || c.id === watched || claimPending(c) || c.enabled && c.skip_code === 'uncredited' ? 'mining' : 'out';
}

// `at` is when the state came: between two messages no campaign changes group before `needs` and `queue` follow.
function groupCampaigns(state, at) {
    const place = new Map(state.queue.map((q, i) => [q.id, i]));
    const groups = Object.fromEntries(GROUPS.map(name => [name, []]));
    for (const c of state.campaigns) groups[groupOf(c, place, state.target?.campaign_id, at)].push(c);
    const byEnd = (a, b) => time(a.ends_at) - time(b.ends_at) || 0;  // two missing dates: Infinity - Infinity is NaN
    const placeOf = c => place.get(c.id) ?? place.size;
    groups.needs.sort(byEnd);
    groups.mining.sort((a, b) => placeOf(a) - placeOf(b) || byEnd(a, b));
    groups.out.sort(byEnd);
    groups.later.sort((a, b) => time(a.starts_at) - time(b.starts_at) || 0);
    groups.ended.sort((a, b) => (b.ends_at ? time(b.ends_at) : 0) - (a.ends_at ? time(a.ends_at) : 0));
    return groups;
}

// Rows of Needs you. One link for several campaigns of a sponsor is one row, after the others. A campaign with an
// unsaved channel keeps its own row, so its text box does not disappear.
function needRows(list, drafts) {
    const own = [], shared = new Map();
    for (const c of list) {
        if (c.needs !== 'link' || c.connect_url || drafts.has(c.id)) own.push([c]);
        else if (shared.has(c.sponsor)) shared.get(c.sponsor).push(c);
        else shared.set(c.sponsor, [c]);
    }
    return [...own, ...shared.values()];
}

// The rows to show per group, each an array of campaigns. A row stays whole when one of its campaigns matches.
function visibleGroups(groups, { chips, flags, search, queue, drafts }) {
    const words = search.trim().toLowerCase(), finish = new Set(queue.filter(q => q.can_finish).map(q => q.id));
    const fits = c => (!flags.has('starred') || c.preferred) && (!flags.has('finish') || finish.has(c.id))
        && (!words || (c.name + ' ' + (c.game || '')).toLowerCase().includes(words));
    return Object.fromEntries(GROUPS.map(name => {
        if (chips.size && !chips.has(name)) return [name, []];
        const rows = name === 'needs' ? needRows(groups.needs, drafts) : groups[name].map(c => [c]);
        return [name, rows.filter(row => row.some(fits))];
    }));
}

function groupCounts(groups, { campaigns, queue }) {
    return {
        ...Object.fromEntries(GROUPS.map(name => [name, groups[name].length])),
        starred: campaigns.filter(c => c.preferred).length,
        finish: queue.filter(q => q.can_finish).length,
    };
}

// ---- Keeping the place. The list is always drawn as a whole, so what must survive is found again by campaign, not by node.
let lastIds = null;  // the row pressed last: Safari does not focus a pressed button
let holdUntil = 0, holdTimer = 0;
// While the owner types or presses, a redraw waits: it would replace the box or swallow the click.
const holdRedraw = ms => { holdUntil = Math.max(holdUntil, Date.now() + ms); };
// Rows in a closed <details> still report a size in Chromium, so only checkVisibility() tells them apart.
const listRows = () => [...$('campaigns-body').querySelectorAll('.rows > li')].filter(li => li.checkVisibility());
// The row that now holds one of these campaigns. A row of one campaign never passes to a joined sponsor row.
const heirOf = ids => listRows().find(li => li.ids.some(id => ids.includes(id)) && (ids.length > 1 || li.ids.length === 1));

// Draws the list again with the row in use at the same height in the window, and the focus in it.
function keepPlace(redraw) {
    const body = $('campaigns-body'), rows = listRows(), active = document.activeElement;
    const fk = body.contains(active) ? active.dataset.fk : null;
    const focused = fk ? active.closest('.rows > li') : null;
    const edge = Math.max(0, document.querySelector('.top').getBoundingClientRect().bottom);
    const inView = li => { const r = li.getBoundingClientRect(); return r.bottom > edge && r.top < innerHeight; };
    const used = [
        focused,
        rows.find(li => lastIds && li.ids.join() === lastIds.join()),
        ...rows.filter(li => li.querySelector('.row-name[aria-expanded="true"]')),
    ].find(li => li && inView(li));
    // Only reading: the first row in view. At the top of the page a new Needs you row must be seen.
    const held = used ?? (scrollY > 0 ? rows.find(inView) : undefined);
    const group = li => li.closest('[data-group]').dataset.group;
    // The row itself, then the ones after it, then the ones before it: the first that is still there keeps its height.
    const trail = from => {
        const i = rows.indexOf(from);
        return i < 0 ? [] : [...rows.slice(i), ...rows.slice(0, i).reverse()].map(li => ({ ids: li.ids, group: group(li), top: li.getBoundingClientRect().top }));
    };
    const places = trail(held), heirs = trail(focused);
    const below = !held && scrollY > 0 ? body.getBoundingClientRect().bottom : null;  // only Ended or Sponsor accounts is in view
    redraw();
    // The page follows a row in use to another group, but not one that was only in view.
    const heldOn = p => { const li = heirOf(p.ids); return li && (used || group(li) === p.group) ? li : null; };
    const place = places.find(heldOn);
    const by = place ? heldOn(place).getBoundingClientRect().top - place.top : below === null ? 0 : body.getBoundingClientRect().bottom - below;
    if (Math.abs(by) >= 1) scrollBy({ top: by, behavior: 'instant' });
    if (!focused) return;
    const heir = heirs.map(p => heirOf(p.ids)).find(Boolean);
    if (heir && !heir.contains(document.activeElement)) (focusFk(heir, fk) || heir.querySelector('.row-name')).focus({ preventScroll: true });
}
