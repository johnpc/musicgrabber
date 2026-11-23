// MusicGrabber Native player: the service worker that lets the installed app
// open with no signal. Served by routes/player.py at /player2-sw.js with this
// build's root path, stamp, and shell list filled in; the copy in /static is
// only its template.
//
// It caches the page and its static files. Saved music and its cover art
// live in IndexedDB, keyed by account and read by the page itself.
//
// No skipWaiting: a new build installs quietly and takes over the next time
// the player opens. Swapping modules under a page that is playing music is
// exactly the bug player2.html's import map exists to prevent.

const ROOT = __ROOT_PATH__;
const BUILD = '__CACHE_BUST__';
const PRECACHE = __PRECACHE__;
const PAGE = `${ROOT}/player2`;
const CACHE_PREFIX = `mg-player-${encodeURIComponent(ROOT)}:`;
const SHELL_CACHE = `${CACHE_PREFIX}shell-${BUILD}`;
// Static files the page asks for later, Milkdrop's in particular.
const LAZY_CACHE = `${CACHE_PREFIX}lazy-${BUILD}`;
// Long enough for a slow server, short enough that a signal which claims to be
// there but is not (every train tunnel) does not leave a blank screen.
const PAGE_TIMEOUT_MS = 4000;

self.addEventListener('install', (event) => {
    event.waitUntil(caches.open(SHELL_CACHE).then((cache) =>
        cache.addAll(PRECACHE.map((url) => new Request(url, { cache: 'reload' })))));
});

self.addEventListener('activate', (event) => {
    event.waitUntil((async () => {
        const keep = new Set([SHELL_CACHE, LAZY_CACHE]);
        for (const name of await caches.keys()) {
            if (name.startsWith(CACHE_PREFIX) && !keep.has(name)) await caches.delete(name);
        }
        // Only ever runs with no older worker still serving a page (none on a
        // first install, and an update waits for every window to close), so
        // claiming cannot mix two builds on one page.
        await self.clients.claim();
    })());
});

self.addEventListener('fetch', (event) => {
    const { request } = event;
    if (request.method !== 'GET') return;
    const url = new URL(request.url);
    if (url.origin !== self.location.origin) return;
    if (request.mode === 'navigate') {
        if (url.pathname === PAGE) event.respondWith(page(request));
        return;
    }
    if (url.pathname.startsWith(`${ROOT}/static/`)) event.respondWith(staticFile(request));
});

function within(promise, ms) {
    return new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error('timed out')), ms);
        promise.then((value) => { clearTimeout(timer); resolve(value); }, (error) => { clearTimeout(timer); reject(error); });
    });
}

// The network first, so an update is seen as soon as it is out, then this
// build's copy. The cached page is never overwritten from the network: a newer
// page names newer files, which belong to the newer worker's cache.
async function page(request) {
    try {
        const response = await within(fetch(request), PAGE_TIMEOUT_MS);
        if (response.status < 500) return response;
        return (await caches.match(PAGE, { cacheName: SHELL_CACHE })) || response;
    } catch {
        const cached = await caches.match(PAGE, { cacheName: SHELL_CACHE });
        return cached || Response.error();
    }
}

async function staticFile(request) {
    const cached = await caches.match(request, { cacheName: SHELL_CACHE })
        || await caches.match(request, { cacheName: LAZY_CACHE });
    if (cached) return cached;
    const response = await fetch(request);
    if (response.ok) {
        await caches.open(LAZY_CACHE).then((cache) => cache.put(request, response.clone())).catch(() => {});
    }
    return response;
}
