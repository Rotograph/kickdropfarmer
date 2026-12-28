// Ported from rangermix/TwitchDropsMiner (MIT), web/static/auth.js at c04eabc.
// Shared dashboard login and settings controls. No credentials enter app state or storage.
// aria-disabled instead of disabled: a disabled control drops keyboard focus; submit() guards on busy.
const setBusy = on => document.querySelectorAll('#web-auth-login button, #web-auth-settings button, #web-auth-logout').forEach(button => {
    if (on) button.setAttribute('aria-disabled', 'true');
    else button.removeAttribute('aria-disabled');
});

// The sign-in page gets the open section along and brings the browser back to it.
const endedUrl = () => '/login?ended=1' + location.hash;
const PASSWORD_SAVED = {
    enable: 'Password protection is on.',
    change: 'Password changed. Other sessions are signed out.',
    disable: 'Password protection is off.'
};

const dashboardAuth = {
    enabled: null,
    busy: false,
    leaving: false,  // logging out: the session that ends now is no reason to show on the sign-in page
    translations: {},

    async refresh(reconnect = false) {
        if (this.busy || this.leaving) return;
        const response = await fetch('/api/auth/status', { cache: 'no-store' });
        if (!response.ok) throw new Error('request_failed');
        const data = await response.json();
        if (this.busy || this.leaving) return;  // started meanwhile: this answer is old
        this.translations = data.translations;
        const loginPage = Boolean(document.getElementById('web-auth-login'));
        if (!data.authenticated && !loginPage) {
            window.location.replace(endedUrl());
            return;
        }
        if (data.authenticated && loginPage) {
            window.location.replace('/' + location.hash);
            return;
        }
        this.render(data.enabled);
        if (reconnect && typeof socket !== 'undefined') socket.connect();
    },

    render(enabled) {
        // Switched in another tab or on another device: "is on" or "is off" is no longer true. An error stays.
        const result = document.getElementById('web-auth-result');
        if (result && result.className !== 'error' && this.enabled !== null && this.enabled !== enabled) result.textContent = '';
        this.enabled = enabled;
        const focused = document.activeElement;  // hiding it takes the focus away at once
        document.querySelectorAll('[data-auth-text]').forEach(element => {
            element.textContent = this.translations[element.dataset.authText] || element.textContent;
        });
        const logout = document.getElementById('web-auth-logout');
        if (logout) logout.hidden = !enabled;
        const current = document.getElementById('web-auth-current-row');
        if (current) {
            current.hidden = !enabled;
            document.getElementById('web-auth-current').required = enabled;
            document.getElementById('web-auth-disable').hidden = !enabled;
            document.getElementById('web-auth-save').textContent =
                this.translations[enabled ? 'change' : 'enable'];
            document.getElementById('web-auth-state').textContent =
                this.translations[enabled ? 'enabled' : 'disabled'];
        }
        if (focused?.closest('[hidden]')) document.getElementById('web-auth-title')?.focus();
        document.querySelectorAll('.auth-form button, #web-auth-logout').forEach(button => { button.disabled = false; });
        document.dispatchEvent(new Event('kdm-auth'));
    },

    async submit(action) {
        if (this.busy) return;
        const result = document.getElementById(action === 'logout' ? 'web-auth-logout-result' : 'web-auth-result');
        const value = id => document.getElementById(id)?.value || '';
        const payload = action === 'login'
            ? { password: value('web-auth-password'), remember: document.getElementById('web-auth-remember').checked }
            : action === 'logout' ? {} : {
                action, current_password: value('web-auth-current'),
                password: action === 'disable' ? '' : value('web-auth-new'),
                confirm_password: action === 'disable' ? '' : value('web-auth-confirm')
            };
        this.busy = true;
        this.leaving = action === 'logout';
        if (result) result.textContent = '';
        setBusy(true);
        try {
            const endpoint = ['login', 'logout'].includes(action) ? action : 'settings';
            const response = await fetch(`/api/auth/${endpoint}`, {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
            });
            const data = await response.json();
            if (!response.ok || !data.success) throw new Error(data.detail || 'request_failed');
            document.querySelectorAll('.auth-form input[type="password"]').forEach(input => { input.value = ''; });
            if (action === 'login') return window.location.replace('/' + location.hash);
            if (action === 'logout') return window.location.replace('/login');
            this.busy = false;
            setBusy(false);
            // The change is saved, also when asking for the new status fails.
            await this.refresh(true).catch(() => this.render(action !== 'disable'));
            result.className = 'muted';
            result.textContent = PASSWORD_SAVED[action];
        } catch (error) {
            this.leaving = false;
            if (result) {
                result.className = 'error';
                result.textContent = this.translations[error.message] || this.translations.request_failed || 'Request failed. Try again.';
            }
            if (error.message === 'authentication_required') window.location.replace(endedUrl());
            if (action === 'login') document.getElementById('web-auth-password')?.focus();
        } finally {
            this.busy = false;
            setBusy(false);
            // The server ends the live connection with the old session, and refresh() ignored that while busy.
            if (typeof socket !== 'undefined' && !socket.active) this.refresh(true).catch(() => socket.connect());
        }
    }
};

// Same-origin custom header prevents cross-site form submissions, including initial setup.
const dashboardFetch = window.fetch.bind(window);
window.fetch = async function(input, options = {}) {
    const url = new URL(input instanceof Request ? input.url : input, window.location.href);
    const sameOrigin = url.origin === window.location.origin;
    const method = (options.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
    if (sameOrigin && !['GET', 'HEAD', 'OPTIONS'].includes(method)) {
        const headers = new Headers(options.headers || (input instanceof Request ? input.headers : undefined));
        headers.set('X-KDM-Request', '1');
        options = { ...options, headers };
    }
    const response = await dashboardFetch(input, options);
    if (sameOrigin && response.status === 401 && !url.pathname.startsWith('/api/auth/')
        && !dashboardAuth.busy && !dashboardAuth.leaving) {  // a password change ends the old session under a running request
        window.location.replace(endedUrl());
    }
    return response;
};

document.addEventListener('DOMContentLoaded', () => {
    const login = document.getElementById('web-auth-login');
    if (login) document.getElementById('login-ended').hidden = !new URLSearchParams(location.search).has('ended');
    if (login) login.addEventListener('submit', event => { event.preventDefault(); dashboardAuth.submit('login'); });
    const settings = document.getElementById('web-auth-settings');
    if (settings) settings.addEventListener('submit', event => {
        event.preventDefault(); dashboardAuth.submit(dashboardAuth.enabled ? 'change' : 'enable');
    });
    document.getElementById('web-auth-disable')?.addEventListener('click', () => {
        if (window.confirm('Disable password protection and clear the password? Anyone who can reach this page can then control the miner.')) dashboardAuth.submit('disable');
    });
    document.getElementById('web-auth-logout')?.addEventListener('click', () => dashboardAuth.submit('logout'));
    const refresh = reconnect => dashboardAuth.refresh(reconnect).catch(() => {
        const result = document.getElementById('web-auth-result');
        if (result) {
            result.className = 'error';
            result.textContent = dashboardAuth.translations.request_failed || 'Request failed. Try again.';
        }
        if (login && !dashboardAuth.busy) {
            login.querySelectorAll('button').forEach(button => { button.disabled = false; });
        }
    });
    refresh(false);
    if (typeof socket !== 'undefined') {
        socket.on('disconnect', reason => { if (reason === 'io server disconnect') refresh(true); });
        // A refused connection can mean an ended session. The client tries every few seconds, so ask at most once per 15 s,
        // and in a hidden tab only when it is looked at again.
        let askedAt = -Infinity;
        const stillSignedIn = () => {
            if (document.hidden || socket.connected || performance.now() - askedAt < 15000) return;
            askedAt = performance.now();
            dashboardAuth.refresh().catch(() => {});
        };
        socket.on('connect_error', stillSignedIn);
        document.addEventListener('visibilitychange', stillSignedIn);
    }
});

window.addEventListener('pageshow', event => {
    if (event.persisted) window.location.reload();
});
