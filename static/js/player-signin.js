// Signing in from the Native player itself. An app installed on an iPad or
// iPhone keeps its storage apart from Safari's, so it cannot borrow the main
// app's sign-in and needs a form of its own. Android installs share the
// browser's storage, so there it usually finds the main app's session waiting.
//
// The session is stored under the same keys as the main app (core.js), and a
// successful sign-in or sign-out reloads the page: every per-account setting,
// the queue, and the saved music are keyed by the account, and a fresh start
// is the simplest way to get all of them right.
import { $, api, withRoot, storageGet, storageSet, currentUser, onSignedOut } from './player-library.js';
import { checkServer, isOffline, onConnectivity } from './player-app.js';

const params = new URLSearchParams(location.search);
let ssoError = params.get('sso_error') || '';

// Back from single sign-on: the callback left a one-time handoff cookie,
// traded here for the session, before player2.js reads who is signed in.
// Single sign-on from an installed iPad app is unverified: the provider's
// pages may open outside the app, in which case the handoff lands in Safari.
if (params.get('sso') === '1') {
    try {
        const response = await fetch(withRoot('/api/auth/oidc/session'), { method: 'POST', signal: AbortSignal.timeout?.(8000) });
        if (response.ok) {
            const data = await response.json();
            storageSet('sessionToken', data.token);
            storageSet('currentUser', JSON.stringify(data.user));
        } else {
            const data = await response.json().catch(() => ({}));
            ssoError = data.detail || 'Single sign-on did not finish. Try again, or use your password.';
        }
    } catch {
        ssoError = 'Could not reach MusicGrabber to finish signing in.';
    }
}
if (params.has('sso') || params.has('sso_error')) {
    params.delete('sso');
    params.delete('sso_error');
    const query = params.toString();
    history.replaceState(null, '', `${location.pathname}${query ? `?${query}` : ''}`);
}

let config = null;

function showError(message) {
    $('playerSignInError').textContent = message;
    $('playerSignInError').hidden = !message;
}

function updateSsoButton() {
    $('playerSignInSso').hidden = !config?.oidc_enabled;
    if (config?.oidc_button_label) $('playerSignInSso').textContent = config.oidc_button_label;
}

export function showSignIn(message = '') {
    const dialog = $('playerSignInDialog');
    if (!dialog) return;
    updateSsoButton();
    showError(message);
    if (!dialog.open) dialog.showModal();
    $(isOffline() ? 'playerSignInCancel' : 'playerSignInUser').focus();
    if (isOffline()) showError('You are offline, so signing in will have to wait for a signal.');
}

function closeSignIn() {
    const dialog = $('playerSignInDialog');
    if (dialog.open) dialog.close();
}

async function signIn(event) {
    event.preventDefault();
    const username = $('playerSignInUser').value.trim();
    const password = $('playerSignInPassword').value;
    if (!username || !password) return;
    $('playerSignInOk').disabled = true;
    showError('');
    try {
        const response = await fetch(withRoot('/api/auth/login'), {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username, password }),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) { showError(data.detail || `Sign-in failed (${response.status})`); return; }
        // The main app walks a temporary password through its own change screen.
        if (data.user?.force_password_change) {
            showError('This account has a temporary password. Change it in the main app first, then sign in here.');
            return;
        }
        storageSet('sessionToken', data.token);
        storageSet('currentUser', JSON.stringify(data.user));
        location.reload();
    } catch {
        showError(isOffline() ? 'You are offline, so signing in will have to wait for a signal.' : 'Could not reach MusicGrabber.');
    } finally {
        $('playerSignInOk').disabled = false;
    }
}

async function signOut() {
    if (!isOffline()) {
        try { await api('/api/auth/logout', { method: 'POST', signal: AbortSignal.timeout?.(4000) }); } catch { /* signed out here regardless */ }
    }
    storageSet('sessionToken', '');
    storageSet('currentUser', '');
    location.reload();
}

// Whether to ask for a sign-in, from what the server says about accounts.
// Offline with a session already stored, the player carries on as signed in;
// the server has its say once there is a signal.
export function initSignIn() {
    if (!$('playerSignInDialog')) return;
    onSignedOut(() => showSignIn());
    $('playerSignInForm').addEventListener('submit', signIn);
    $('playerSignInCancel').addEventListener('click', closeSignIn);
    $('playerSignInClose').addEventListener('click', closeSignIn);
    $('playerSignInSso').addEventListener('click', () => { location.href = withRoot('/api/auth/oidc/login?next=player2'); });
    $('playerSignOut').addEventListener('click', signOut);
    const token = storageGet('sessionToken');
    $('playerSignOut').hidden = !token;
    if (token && currentUser()) $('playerSignOut').title = `Sign out ${currentUser().username} on this device`;
    async function refreshSignIn() {
        config = await checkServer() || config;
        updateSsoButton();
        if ((config?.users_exist && !token) || ssoError) showSignIn(ssoError);
        ssoError = '';
    }
    onConnectivity(offline => { if (!offline) refreshSignIn(); });
    addEventListener('storage', event => {
        if (!event.key || event.key === 'sessionToken' || event.key === 'currentUser') location.reload();
    });
    refreshSignIn();
}
