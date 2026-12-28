// Ported from rangermix/TwitchDropsMiner (MIT), web/static/browser-login.js at c04eabc.
// Kick credentials stay in the sign-in browser; the dashboard only shows it through noVNC.
const LOGIN_TEXT = {
    idle: 'Waiting for the sign-in browser.',
    starting: 'Starting the sign-in browser.',
    sign_in: 'Sign in to Kick in the window below.',
    verifying: 'Checking your sign-in.',
    error: 'The sign-in browser failed.',
    viewer_closed: 'The sign-in window closed. Press Retry to reconnect.',
    viewer_unavailable: 'The sign-in window is not available on this server.',
    action_failed: 'The request failed. Try again.',
    logout_failed: 'Signing out failed. Try again.',
    password_required: 'Set a dashboard password first.',
    session_token_invalid: 'That is not a Kick session token. Copy the whole session_token value.',
    session_token_rejected: 'Kick did not accept that token. It may have expired; copy a fresh one.',
    too_soon: 'Wait a few seconds before trying another token.',
    kick_unavailable: 'Kick could not be reached. Try again later.',
};

class LoginPanel {
    constructor(doc = document, fetcher = fetch,
        viewerFactory = async () => (await import('/static/novnc/core/rfb.js')).default) {
        this.doc = doc;
        this.fetcher = fetcher;
        this.viewerFactory = viewerFactory;
        this.data = null;
        this.drawn = '';  // the status update() drew last
        this.busy = false;
        this.actionError = '';
        this.done = '';  // what the last action did, until the next one
        this.viewerError = '';
        this.viewer = null;
        this.viewerAttempt = null;
        this.viewerRevision = 0;
        this.element('kick-login-finish').addEventListener('click', () => { if (!this.off('kick-login-finish')) this.action('finish'); });
        this.element('kick-login-retry').addEventListener('click', () => { if (!this.off('kick-login-retry')) this.retry(); });
        // noVNC forwards every key to the remote window; blur() lets a keyboard user leave the canvas.
        this.element('kick-login-release').addEventListener('click', () => {
            this.viewer?.blur();
            this.element('kick-login-release').focus();
        });
        this.element('kick-token-form').addEventListener('submit', event => {
            event.preventDefault();
            this.useToken();
        });
        this.element('kick-logout').addEventListener('click', () => { if (!this.off('kick-logout')) this.logout(); });
        document.addEventListener('kdm-auth', () => this.render());
    }

    element(id) { return this.doc.getElementById(id); }

    // aria-disabled keeps the keyboard focus on a control while a request runs; its handler must check.
    off(id) { return this.element(id).getAttribute('aria-disabled') === 'true'; }
    setOff(id, value) { this.element(id).setAttribute('aria-disabled', String(Boolean(value))); }

    // The server refuses sign-in actions and the viewer while no dashboard password is set.
    passwordMissing() { return dashboardAuth.enabled === false; }

    // Called on every state event; everything else that changes the panel calls render() itself.
    update(status, signedIn, hasSession) {
        const key = JSON.stringify([status, signedIn, hasSession]);
        if (key === this.drawn) return;
        this.drawn = key;
        this.data = status;
        this.signedIn = signedIn;  // the panel sits in Settings
        this.hasSession = hasSession;
        this.render();
    }

    render() {
        const state = this.data?.state;
        const missing = this.passwordMissing();
        const live = state === 'sign_in' && dashboardAuth.enabled !== null && !missing;
        if (!live) this.viewerError = '';
        let message = LOGIN_TEXT[state] || '';
        if (state === 'error' && this.data.error) message += ' (' + this.data.error + ')';
        if (missing || (state === 'idle' && this.signedIn)) message = this.done;
        else if (this.viewerError) message = LOGIN_TEXT[this.viewerError];
        // Live regions: write only on change.
        const say = (id, text) => { const node = this.element(id); if (node.textContent !== text) node.textContent = text; };
        say('kick-login-status', message);
        this.element('kick-login-password').hidden = !missing;
        this.element('kick-login-help').hidden = !live || Boolean(this.viewerError);
        say('kick-login-error', LOGIN_TEXT[this.actionError] || '');
        this.element('kick-login-finish').hidden = !live;
        this.setOff('kick-login-finish', this.busy);
        this.element('kick-login-release').hidden = !live;
        this.element('kick-login-retry').hidden = missing || !(this.viewerError || state === 'error');
        this.setOff('kick-login-retry', this.busy);
        this.element('kick-vnc').hidden = !live || this.viewerError === 'viewer_unavailable';
        this.setOff('kick-token-submit', this.busy || missing);
        this.setOff('kick-logout', this.busy || !this.hasSession);
        this.syncViewer(live);
    }

    disconnectViewer() {
        this.viewerRevision++;
        this.viewerAttempt = null;
        const viewer = this.viewer;
        this.viewer = null;
        if (viewer) viewer.disconnect();
        this.element('kick-vnc').replaceChildren();
    }

    async syncViewer(live) {
        if (!live) {
            if (this.viewerAttempt !== null) this.disconnectViewer();
            return;
        }
        const attempt = this.data.attempt;
        if (this.viewerAttempt === attempt) return;
        this.disconnectViewer();
        this.viewerAttempt = attempt;
        this.viewerError = '';
        const revision = this.viewerRevision;
        const fail = reason => {
            if (revision !== this.viewerRevision) return;
            this.viewerError = reason;
            this.render();
        };
        let RFB;
        try {
            RFB = await this.viewerFactory();
        } catch (_) {
            return fail('viewer_unavailable');
        }
        if (revision !== this.viewerRevision) return;
        const url = new URL('/api/session/vnc', window.location.href);
        url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
        this.viewer = new RFB(this.element('kick-vnc'), url.href);
        this.viewer.scaleViewport = true;
        this.viewer.resizeSession = false;
        this.viewer.addEventListener('disconnect', () => fail('viewer_closed'));
        this.viewer.addEventListener('securityfailure', () => fail('viewer_closed'));
    }

    async action(name) {
        if (this.busy) return;
        this.busy = true;
        this.actionError = '';
        this.done = '';
        this.render();
        try {
            const response = await this.fetcher('/api/session/' + name, { method: 'POST' });
            if (!response.ok) {
                const detail = (await response.json().catch(() => ({}))).detail;
                throw new Error(detail === 'password_required' ? detail : 'action');
            }
        } catch (error) {
            this.actionError = error.message === 'password_required' ? error.message
                : name === 'logout' ? 'logout_failed' : 'action_failed';
        } finally {
            this.busy = false;
            this.render();
        }
    }

    async useToken() {
        if (this.busy || this.off('kick-token-submit')) return;  // Enter in the field submits even while the button is off
        const input = this.element('kick-token');
        const token = input.value;
        input.value = '';
        this.busy = true;
        this.actionError = '';
        this.done = '';
        this.render();
        try {
            const response = await this.fetcher('/api/session/token', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ token }),
            });
            if (!response.ok) {
                const detail = (await response.json().catch(() => ({}))).detail;
                throw new Error(LOGIN_TEXT[detail] ? detail : 'action_failed');
            }
            if (this.signedIn) this.done = 'New session saved.';
        } catch (error) {
            this.actionError = LOGIN_TEXT[error.message] ? error.message : 'action_failed';
        } finally {
            this.busy = false;
            this.render();
            if (this.actionError) input.focus();
            // The answer stands above the form, which can be out of view on a phone.
            this.element(this.actionError ? 'kick-login-error' : 'kick-login-status').scrollIntoView({ block: 'nearest' });
        }
    }

    async retry() {
        if (this.data?.state === 'error') await this.action('retry');
        else {
            // Forget the attempt so syncViewer opens a fresh connection.
            this.disconnectViewer();
            this.viewerError = '';
            this.render();
        }
    }

    async logout() {
        if (this.busy || !window.confirm('Sign out of Kick? Mining stops until you sign in again.')) return;
        await this.action('logout');
        this.element('kick-logout-result').textContent = LOGIN_TEXT[this.actionError] || '';
    }
}
