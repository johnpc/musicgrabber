// The Native player as an installable app: its service worker, the install
// button, whether there is a signal, and asking the browser to keep our
// storage. Everything here needs HTTPS (or localhost); on a plain http
// address the player works as it always did and says why saving is missing.
import { $, withRoot, toast, el } from './player-library.js';
import { installSteps, stepParts } from './player-install.mjs';

// Service workers, installing, and asking for persistent storage all need a
// secure context. IndexedDB alone would work on http, but saved music the app
// cannot open without a signal is a promise only half kept.
export const canSave = Boolean(globalThis.isSecureContext && globalThis.indexedDB);

export const standalone = matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;

// --- the service worker -------------------------------------------------------

export function registerWorker() {
    if (!canSave || !('serviceWorker' in navigator)) return;
    navigator.serviceWorker.register(withRoot('/player2-sw.js'), { scope: withRoot('/player2') }).then((registration) => {
        // A new build installs quietly and waits; it takes over next time.
        const announce = () => toast('A new version of the player is ready. It takes over the next time you open the player.');
        if (registration.waiting && navigator.serviceWorker.controller) announce();
        registration.addEventListener('updatefound', () => {
            const worker = registration.installing;
            worker?.addEventListener('statechange', () => {
                if (worker.state === 'installed' && navigator.serviceWorker.controller) announce();
            });
        });
    }).catch((error) => console.warn('The player could not install its offline copy', error));
}

// --- a signal, or not -----------------------------------------------------------

const listeners = new Set();
let serverUnreachable = false;
let checkingServer = null;
export const isOffline = () => navigator.onLine === false || serverUnreachable;
export function onConnectivity(listener) { listeners.add(listener); }
function connectivityChanged() {
    document.body.classList.toggle('is-offline', isOffline());
    $('nativeOffline').hidden = !isOffline();
    for (const listener of listeners) listener(isOffline());
}

// A device can have mobile data or Wi-Fi and still be unable to reach a home server.
export function checkServer() {
    if (navigator.onLine === false) return Promise.resolve(null);
    checkingServer ??= (async () => {
        let config = null;
        const wasOffline = isOffline();
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 4000);
        try {
            const response = await fetch(withRoot('/api/config'), { cache: 'no-store', signal: controller.signal });
            if (response.ok) config = await response.json();
            serverUnreachable = response.status >= 500;
        } catch { serverUnreachable = true; }
        finally { clearTimeout(timer); checkingServer = null; }
        if (wasOffline !== isOffline()) connectivityChanged();
        return config;
    })();
    return checkingServer;
}

export function initConnectivity() {
    connectivityChanged();
    addEventListener('offline', connectivityChanged);
    addEventListener('online', () => { connectivityChanged(); checkServer(); });
    document.addEventListener('visibilitychange', () => { if (!document.hidden) checkServer(); });
    setInterval(() => { if (!document.hidden) checkServer(); }, 30000);
}

// --- keeping what is saved ------------------------------------------------------

// The browser may clear a site's storage when space runs low, unless it agreed
// to keep it. Installed apps are usually granted this; a Safari tab left alone
// for a week can lose everything anyway, which is the best reason to install.
export async function askToKeepStorage() {
    try { return Boolean(await navigator.storage?.persist?.()); } catch { return false; }
}

export async function storageStatus() {
    let persisted = false, quota = 0, usage = 0;
    try { persisted = Boolean(await navigator.storage?.persisted?.()); } catch { /* unknown */ }
    try { ({ quota = 0, usage = 0 } = (await navigator.storage?.estimate?.()) || {}); } catch { /* unknown */ }
    return { persisted, quota, usage };
}

// --- installing -----------------------------------------------------------------

let installPrompt = null;

// The dialog's words, for whichever browser this is.
function fillInstallDialog(help) {
    $('nativeInstallTitle').textContent = help.title;
    $('nativeInstallSteps').replaceChildren(...help.steps.map((step) => el('li', {},
        ...stepParts(step).map((part) => (part.bold ? el('strong', { text: part.text }) : part.text)))));
    $('nativeInstallNote').textContent = help.note;
    $('nativeInstallNote').hidden = !help.note;
}

export function initInstall() {
    const button = $('nativeInstall');
    if (!button || standalone || !globalThis.isSecureContext) return;
    // Chrome and friends offer their own prompt, once asked politely.
    window.addEventListener('beforeinstallprompt', (event) => {
        event.preventDefault();
        installPrompt = event;
        button.hidden = false;
    });
    window.addEventListener('appinstalled', () => { installPrompt = null; button.hidden = true; });
    fillInstallDialog(installSteps(navigator));
    button.hidden = false;
    button.addEventListener('click', async () => {
        if (installPrompt) {
            const prompt = installPrompt;
            installPrompt = null;
            try {
                await prompt.prompt();
                const { outcome } = await prompt.userChoice;
                if (outcome === 'accepted') button.hidden = true;
                return;
            } catch { /* the browser withdrew its prompt; show the manual steps */ }
        }
        const dialog = $('nativeInstallDialog');
        if (!dialog.open) dialog.showModal();
    });
    for (const id of ['nativeInstallClose', 'nativeInstallOk']) $(id).addEventListener('click', () => $('nativeInstallDialog').close());
}
