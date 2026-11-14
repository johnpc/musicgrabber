// MusicGrabber - the player page (/player).
//
// Webamp (vendored, see static/vendor/webamp/README.md) does the playing, the
// skins and the Milkdrop visualiser. This file is the bit around it: the library
// panel (folders, search, M3U playlists) that feeds it tracks, the playback
// cookie its <audio> element needs, and fitting it onto a phone.
//
// An ES module, loaded only by player.html. Deliberately not one of the classic
// per-tab scripts in index.html, so it shares nothing with them but the session
// token in localStorage, which is the one thing it needs.

const WEBAMP_URL = '../vendor/webamp/webamp.butterchurn-bundle.min.mjs?v=2.3.1';

// Webamp's windows are fixed pixel art: 275x116 each, resized in 25x29 steps.
const WIN_W = 275;
const WIN_H = 116;
const SEG_W = 25;
const SEG_H = 29;
// The gap round Webamp's windows on a computer: the library panel's own top
// padding (var(--space-3)), so the two line up across the page.
const STAGE_PAD = 12;
const PHONE_PLAYLIST_ROWS = 3;
const PHONE_MILKDROP_ROWS = 3;

const narrowQuery = window.matchMedia('(max-width: 720px)');
const $ = (id) => document.getElementById(id);

const ROOT_PATH = (() => {
    const raw = (document.querySelector('meta[name="musicgrabber-root-path"]')?.content || '').trim();
    if (!raw || raw === '/' || raw.startsWith('__')) return '';
    return '/' + raw.replace(/^\/+|\/+$/g, '');
})();
const withRoot = (path) => `${ROOT_PATH}${path}`;

// The house skin, and the one Webamp opens in. Its own base skin stays in the
// Skins menu for anyone who misses 1998. The build stamp busts the cache when a
// new version of the skin ships.
const BUILD = document.querySelector('meta[name="musicgrabber-build"]')?.content || '';
const SKIN = {
    url: withRoot(`/static/skins/musicgrabber.wsz?v=${encodeURIComponent(BUILD)}`),
    name: 'MusicGrabber',
};

const stage = $('playerStage');
const stageNote = $('playerStageNote');
const shell = $('playerShell');

let webamp = null;
let signedOut = false;
let milkdropOpen = false;

function storageGet(key) {
    try { return localStorage.getItem(key); } catch { return null; }
}

function storageSet(key, value) {
    try { localStorage.setItem(key, value); } catch { /* private window: no memory, no matter */ }
}

function currentUser() {
    try { return JSON.parse(storageGet('currentUser') || 'null'); } catch { return null; }
}


// =============================================================================
// Talking to MusicGrabber
// =============================================================================

async function api(path, options = {}) {
    const headers = { ...options.headers };
    const token = storageGet('sessionToken') || '';
    if (token) headers.Authorization = `Bearer ${token}`;
    const response = await fetch(withRoot(path), { ...options, headers });
    if (response.status === 401) {
        showSignedOut();
        throw new Error('Sign in to MusicGrabber first');
    }
    if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(data.detail || `Request failed (${response.status})`);
    }
    return response.json();
}

// The <audio> element cannot send the session header, so the server hands out
// a short-lived HttpOnly cookie instead (300 s at most). Renewed well before it
// lapses, or the third track of an album gets a 401 for its trouble.
let cookieRefreshAt = 0;
let cookieRequest = null;

function ensurePlaybackCookie() {
    if (Date.now() < cookieRefreshAt) return Promise.resolve();
    if (cookieRequest) return cookieRequest;
    cookieRequest = api('/api/auth/stream-token', { method: 'POST' })
        .then((data) => {
            const ttl = data.expires_in ? data.expires_in * 1000 : 3600000;
            cookieRefreshAt = Date.now() + ttl * 0.6;
        })
        .finally(() => { cookieRequest = null; });
    return cookieRequest;
}

setInterval(() => ensurePlaybackCookie().catch(() => {}), 30000);
document.addEventListener('visibilitychange', () => {
    if (!document.hidden) ensurePlaybackCookie().catch(() => {});
});


// =============================================================================
// Tracks into Webamp
// =============================================================================

const fileStem = (path) => path.split('/').pop().replace(/\.[^.]+$/, '');
const streamUrl = (track) => withRoot(`/api/player/stream?path=${encodeURIComponent(track.path)}`);
const artUrl = (track) => withRoot(`/api/player/art?path=${encodeURIComponent(track.path)}`);

// Tags and duration come from the library index, so Webamp has no need to
// download the start of every FLAC in a playlist just to find out its name.
function toWebampTrack(track) {
    const title = track.title || fileStem(track.path);
    const metaData = { artist: track.artist || '', title, albumArtUrl: artUrl(track) };
    if (track.album) metaData.album = track.album;
    const item = {
        url: streamUrl(track),
        defaultName: track.artist ? `${track.artist} - ${title}` : title,
        metaData,
    };
    if (track.duration > 0) item.duration = track.duration;
    return item;
}

async function playTracks(tracks, startAt = 0) {
    if (!webamp || !tracks.length) return;
    await ensurePlaybackCookie().catch(() => {});
    reopenIfClosed();
    // The whole list goes in, so an album played from track three still has
    // tracks one and two above it, then playback jumps to the one you picked.
    webamp.setTracksToPlay(tracks.map(toWebampTrack));
    if (startAt > 0) webamp.setCurrentTrack(startAt);
}

async function addTracks(tracks) {
    if (!webamp || !tracks.length) return;
    await ensurePlaybackCookie().catch(() => {});
    reopenIfClosed();
    webamp.appendTracks(tracks.map(toWebampTrack));
    toast(tracks.length === 1 ? 'Added to the playlist' : `Added ${tracks.length} tracks to the playlist`);
}

function reopenIfClosed() {
    if (webamp && webamp.getPlayerMediaStatus?.() === 'CLOSED') {
        webamp.reopen();
        stageNote.hidden = true;
    }
}


// =============================================================================
// Bits and pieces
// =============================================================================

function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
        if (value === undefined || value === null || value === false) continue;
        if (key === 'class') node.className = value;
        else if (key === 'text') node.textContent = value;
        else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
        else node.setAttribute(key, value === true ? '' : value);
    }
    for (const child of children) if (child) node.append(child);
    return node;
}

const icon = (name) => el('i', { class: `fa-solid ${name}`, 'aria-hidden': 'true' });
const empty = (text) => el('li', { class: 'player-empty', text });

function formatTime(seconds) {
    const total = Math.round(seconds || 0);
    if (!total) return '';
    const pad = (n) => String(n).padStart(2, '0');
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

let toastTimer = 0;
function toast(message) {
    const node = $('playerToast');
    node.textContent = message;
    node.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => node.classList.remove('show'), 2600);
}

function showSignedOut() {
    if (signedOut) return;
    signedOut = true;
    const link = el('a', { href: withRoot('/'), text: 'Sign in to MusicGrabber' });
    for (const id of ['playerBrowseList', 'playerSearchList', 'playerPlaylistList']) {
        $(id).replaceChildren(el('li', { class: 'player-empty' }, link.cloneNode(true), ' first, then come back here.'));
    }
}

function trackRow(track, index, list) {
    const title = track.title || fileStem(track.path);
    const sub = [track.artist, track.album].filter(Boolean).join(' · ');
    return el('li', { class: 'player-row' },
        el('button', { type: 'button', class: 'player-row-main', title: 'Play from here', onclick: () => playTracks(list, index) },
            el('span', { class: 'player-row-icon' }, icon('fa-music')),
            el('span', { class: 'player-row-text' },
                el('span', { class: 'player-row-title', text: title }),
                sub ? el('span', { class: 'player-row-sub', text: sub }) : null)),
        el('span', { class: 'player-row-meta', text: formatTime(track.duration) }),
        el('button', { type: 'button', class: 'player-row-btn', title: 'Add to the playlist', 'aria-label': `Add ${title} to the playlist`, onclick: () => addTracks([track]) },
            icon('fa-plus')));
}

async function guarded(work) {
    try {
        await work();
    } catch (error) {
        if (!signedOut) toast(error.message || 'That did not work');
    }
}


// =============================================================================
// Folders
// =============================================================================

let currentFolder = '';

function renderCrumbs(folder) {
    const crumbs = [el('button', { type: 'button', text: 'Library', onclick: () => loadFolder('') })];
    let path = '';
    for (const part of folder ? folder.split('/') : []) {
        path = path ? `${path}/${part}` : part;
        const target = path;
        crumbs.push(el('span', { 'aria-hidden': 'true', text: '/' }));
        crumbs.push(el('button', { type: 'button', text: part, onclick: () => loadFolder(target) }));
    }
    $('playerCrumbs').replaceChildren(...crumbs);
}

async function folderTracks(folder) {
    const data = await api(`/api/player/browse?folder=${encodeURIComponent(folder)}&all=1`);
    if (data.truncated) toast(`A big one: the first ${data.tracks.length} tracks will have to do`);
    return data.tracks;
}

function folderRow(folder) {
    return el('li', { class: 'player-row is-folder' },
        el('button', { type: 'button', class: 'player-row-main', title: `Open ${folder.name}`, onclick: () => loadFolder(folder.path) },
            el('span', { class: 'player-row-icon' }, icon('fa-folder')),
            el('span', { class: 'player-row-text' }, el('span', { class: 'player-row-title', text: folder.name }))),
        el('span', { class: 'player-row-meta', text: String(folder.tracks) }),
        el('button', { type: 'button', class: 'player-row-btn', title: 'Play this folder', 'aria-label': `Play ${folder.name}`,
            onclick: () => guarded(async () => playTracks(await folderTracks(folder.path))) }, icon('fa-play')),
        el('button', { type: 'button', class: 'player-row-btn', title: 'Add this folder to the playlist', 'aria-label': `Add ${folder.name} to the playlist`,
            onclick: () => guarded(async () => addTracks(await folderTracks(folder.path))) }, icon('fa-plus')));
}

async function loadFolder(folder) {
    currentFolder = folder;
    renderCrumbs(folder);
    const list = $('playerBrowseList');
    $('playerFolderActions').hidden = true;
    list.replaceChildren(empty('Having a rummage...'));
    let data;
    try {
        data = await api(`/api/player/browse?folder=${encodeURIComponent(folder)}`);
    } catch (error) {
        if (!signedOut) list.replaceChildren(empty(error.message));
        return;
    }
    if (folder !== currentFolder) return;
    if (!data.index_ready) {
        list.replaceChildren(empty('The library index is still being built. Give it a minute, then try again.'));
        return;
    }
    $('playerFolderActions').hidden = !folder;
    const rows = [
        ...data.folders.map(folderRow),
        ...data.tracks.map((track, index) => trackRow(track, index, data.tracks)),
    ];
    list.replaceChildren(...(rows.length ? rows : [empty('Nothing in here.')]));
    list.scrollTop = 0;
}

$('playerPlayFolder').addEventListener('click', () => guarded(async () => playTracks(await folderTracks(currentFolder))));
$('playerAddFolder').addEventListener('click', () => guarded(async () => addTracks(await folderTracks(currentFolder))));


// =============================================================================
// Search
// =============================================================================

let searchSerial = 0;
let searchTimer = 0;
let searchResults = [];

async function runSearch() {
    const query = $('playerSearch').value.trim();
    const serial = ++searchSerial;
    const list = $('playerSearchList');
    $('playerSearchActions').hidden = true;
    if (query.length < 2) {
        searchResults = [];
        list.replaceChildren(empty(query ? 'Keep going...' : 'Search by artist, title, album or path.'));
        return;
    }
    let data;
    try {
        data = await api(`/api/player/search?q=${encodeURIComponent(query)}&limit=200`);
    } catch (error) {
        if (!signedOut && serial === searchSerial) list.replaceChildren(empty(error.message));
        return;
    }
    if (serial !== searchSerial) return;
    if (!data.index_ready) {
        list.replaceChildren(empty('The library index is still being built. Give it a minute, then try again.'));
        return;
    }
    searchResults = data.tracks;
    $('playerSearchActions').hidden = !searchResults.length;
    const rows = searchResults.map((track, index) => trackRow(track, index, searchResults));
    list.replaceChildren(...(rows.length ? rows : [empty('Nothing by that name in the library.')]));
    list.scrollTop = 0;
}

$('playerSearch').addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(runSearch, 250);
});
$('playerPlayResults').addEventListener('click', () => playTracks(searchResults));
$('playerAddResults').addEventListener('click', () => addTracks(searchResults));


// =============================================================================
// Playlists (the M3U files the M3U editor knows)
// =============================================================================

let playlistsLoaded = false;

async function playlistTracks(path) {
    const data = await api(`/api/player/playlist?path=${encodeURIComponent(path)}`);
    if (data.skipped) {
        toast(`${data.skipped} ${data.skipped === 1 ? 'entry is' : 'entries are'} not in the library, so left out`);
    }
    if (!data.tracks.length) throw new Error('Nothing in that playlist is in the library');
    return data.tracks;
}

function playlistRow(playlist) {
    const bits = [`${playlist.entries} ${playlist.entries === 1 ? 'track' : 'tracks'}`];
    if (playlist.missing) bits.push(`${playlist.missing} missing`);
    if (playlist.folder) bits.push(playlist.folder);
    return el('li', { class: 'player-row' },
        el('button', { type: 'button', class: 'player-row-main', title: 'Play this playlist',
            onclick: () => guarded(async () => playTracks(await playlistTracks(playlist.path))) },
            el('span', { class: 'player-row-icon' }, icon('fa-list')),
            el('span', { class: 'player-row-text' },
                el('span', { class: 'player-row-title', text: playlist.name }),
                el('span', { class: 'player-row-sub', text: bits.join(' · ') }))),
        el('button', { type: 'button', class: 'player-row-btn', title: 'Add this playlist to the playlist', 'aria-label': `Add ${playlist.name} to the playlist`,
            onclick: () => guarded(async () => addTracks(await playlistTracks(playlist.path))) }, icon('fa-plus')));
}

async function loadPlaylists() {
    playlistsLoaded = true;
    const list = $('playerPlaylistList');
    list.replaceChildren(empty('Fetching playlists...'));
    let data;
    try {
        data = await api('/api/player/playlists');
    } catch (error) {
        playlistsLoaded = false;
        if (!signedOut) list.replaceChildren(empty(error.message));
        return;
    }
    const rows = data.playlists.filter((p) => p.entries > 0).map(playlistRow);
    list.replaceChildren(...(rows.length ? rows : [empty('No M3U playlists yet.')]));
}

// A playlist named in the address (/player?playlist=Playlists/Foo.m3u) plays
// on arrival: how the main app hands one over when no player is open yet.
async function playRequestedPlaylist() {
    const path = new URLSearchParams(location.search).get('playlist');
    if (!path) return;
    history.replaceState(null, '', location.pathname);
    await guarded(async () => playTracks(await playlistTracks(path)));
}

// And while one is open, the main app talks to it here instead, because
// reopening a named window navigates it, which stops the music mid-song.
try {
    const channel = new BroadcastChannel('musicgrabber-player');
    channel.addEventListener('message', (event) => {
        const message = event.data || {};
        if (message.type === 'play-playlist' && message.path) {
            guarded(async () => playTracks(await playlistTracks(message.path)));
        }
    });
} catch { /* no BroadcastChannel: the address route still works */ }


// =============================================================================
// Panel modes, the library toggle, fitting a phone
// =============================================================================

const pillGroup = $('playerModePills');
const pillIndicator = pillGroup.querySelector('.pill-indicator');

function moveIndicator() {
    const active = pillGroup.querySelector('.pill.active');
    if (!active || !active.offsetWidth) return;
    pillIndicator.style.width = `${active.offsetWidth}px`;
    pillIndicator.style.height = `${active.offsetHeight}px`;
    pillIndicator.style.transform = `translate(${active.offsetLeft}px, ${active.offsetTop}px)`;
}

function showMode(mode) {
    for (const pill of pillGroup.querySelectorAll('.pill')) {
        pill.classList.toggle('active', pill.dataset.value === mode);
    }
    for (const panel of document.querySelectorAll('.player-mode')) {
        panel.hidden = panel.dataset.mode !== mode;
    }
    moveIndicator();
    if (mode === 'search' && !window.matchMedia('(pointer: coarse)').matches) $('playerSearch').focus();
    if (mode === 'playlists' && !playlistsLoaded) loadPlaylists();
}

for (const pill of pillGroup.querySelectorAll('.pill')) {
    pill.addEventListener('click', () => showMode(pill.dataset.value));
}

if (currentUser()?.role === 'peon') $('playerPlaylistsPill').remove();

function setLibraryVisible(visible) {
    shell.classList.toggle('library-hidden', !visible);
    $('playerLibraryToggle').setAttribute('aria-pressed', String(visible));
    storageSet('mg_player_library', visible ? '1' : '0');
    fitStage();
    requestAnimationFrame(moveIndicator);
}

$('playerLibraryToggle').addEventListener('click', () => {
    setLibraryVisible(shell.classList.contains('library-hidden'));
});

$('playerVisualiserToggle').addEventListener('click', () => {
    if (!webamp) return;
    reopenIfClosed();
    webamp.store.dispatch({ type: 'TOGGLE_WINDOW', windowId: 'milkdrop' });
});

// On a phone the windows are scaled up to fill the width (zoom keeps the
// layout and the pointer maths in step, which a transform would not), and the
// stage is as tall as the windows that are open. With the library showing,
// the windows get at most this share of the height, so a short screen keeps
// some library to tap rather than a one-pixel strip of it.
const PHONE_STAGE_SHARE = 0.6;

function fitStage() {
    if (!narrowQuery.matches) {
        stage.style.zoom = '';
        stage.style.height = '';
        return;
    }
    const byWidth = document.documentElement.clientWidth / WIN_W;
    if (shell.classList.contains('library-hidden')) {
        stage.style.zoom = String(Math.max(1, Math.min(byWidth, 3)));
        stage.style.height = '';
        return;
    }
    let height = WIN_H + WIN_H + SEG_H * PHONE_PLAYLIST_ROWS;
    if (milkdropOpen) height += WIN_H + SEG_H * PHONE_MILKDROP_ROWS;
    const byHeight = (shell.clientHeight * PHONE_STAGE_SHARE) / height;
    stage.style.zoom = String(Math.max(1, Math.min(byWidth, byHeight, 3)));
    stage.style.height = `${height}px`;
}

window.addEventListener('resize', () => { fitStage(); moveIndicator(); });

// Milkdrop's Desktop Mode puts the visualiser in a div of Webamp's own on
// <body>, where nothing here can reach it, so player.css pins that div to the
// stage by these properties. The stage only moves by changing size (the
// library going, the window resizing, the phone layout growing), so watching
// its size is enough.
function pinDesktopToStage() {
    const { top, left, width, height } = stage.getBoundingClientRect();
    const style = document.body.style;
    style.setProperty('--player-stage-top', `${top}px`);
    style.setProperty('--player-stage-left', `${left}px`);
    style.setProperty('--player-stage-width', `${width}px`);
    style.setProperty('--player-stage-height', `${height}px`);
}

new ResizeObserver(pinDesktopToStage).observe(stage);

function windowLayout() {
    if (narrowQuery.matches) {
        const playlistHeight = WIN_H + SEG_H * PHONE_PLAYLIST_ROWS;
        return {
            main: { position: { top: 0, left: 0 } },
            playlist: { position: { top: WIN_H, left: 0 }, size: { extraHeight: PHONE_PLAYLIST_ROWS, extraWidth: 0 } },
            milkdrop: { position: { top: WIN_H + playlistHeight, left: 0 }, size: { extraHeight: PHONE_MILKDROP_ROWS, extraWidth: 0 }, closed: true },
        };
    }
    const { playlistRows, milkdropRows, milkdropCols } = desktopFit();
    return {
        main: { position: { top: 0, left: 0 } },
        equalizer: { position: { top: WIN_H, left: 0 } },
        playlist: { position: { top: WIN_H * 2, left: 0 }, size: { extraHeight: playlistRows, extraWidth: 0 } },
        milkdrop: { position: { top: 0, left: WIN_W }, size: { extraHeight: milkdropRows, extraWidth: milkdropCols } },
    };
}

// On a computer the windows fill the stage: main, equaliser and a playlist
// stretched to the full height down the left, Milkdrop as tall as all three
// and as wide as the rest. Webamp only grows in 25x29 steps, so up to a step
// is left over, which Webamp shares out by centring; `spareX`/`spareY` say how
// much, so a pop-out can take it off its own size and line up to the pixel.
function desktopFit() {
    const height = stage.clientHeight - STAGE_PAD * 2;
    const width = stage.clientWidth - STAGE_PAD * 2;
    const playlistRows = Math.max(0, Math.floor((height - WIN_H * 3) / SEG_H));
    const columnHeight = WIN_H * 3 + SEG_H * playlistRows;
    // Two windows are exactly eight steps (232 = 8 x 29), so Milkdrop matches
    // the column to the pixel.
    const milkdropRows = (columnHeight - WIN_H) / SEG_H;
    const milkdropCols = Math.max(0, Math.floor((width - WIN_W * 2) / SEG_W));
    return {
        playlistRows, milkdropRows, milkdropCols,
        spareX: Math.max(0, width - (WIN_W * 2 + SEG_W * milkdropCols)),
        spareY: Math.max(0, height - columnHeight),
    };
}

// A pop-out we opened may resize itself, so it trims the odd pixels Webamp
// cannot fill and the bottom and right edges meet the page square as well as
// the top and left. A tab cannot, and keeps up to a step spare at the bottom
// and right. The window manager has the last word on the size (one in testing
// applied a third of it, and late), which is fine: the windows are pinned top
// left in a box of their own size, so a late or partial trim moves nothing.
async function trimPopOut() {
    if (!window.opener || narrowQuery.matches) return;
    const { spareX, spareY } = desktopFit();
    if (!spareX && !spareY) return;
    const resized = new Promise((resolve) => {
        window.addEventListener('resize', resolve, { once: true });
        setTimeout(resolve, 400);
    });
    try { window.resizeBy(-spareX, -spareY); } catch { return; }
    await resized;
}


// =============================================================================
// Start-up
// =============================================================================

async function startWebamp() {
    let Webamp;
    try {
        ({ default: Webamp } = await import(WEBAMP_URL));
    } catch (error) {
        console.error('Webamp failed to load', error);
        stageNote.textContent = 'Webamp would not load. A hard refresh usually sorts it.';
        return;
    }
    if (!Webamp.browserIsSupported()) {
        stageNote.textContent = 'This browser is missing something Webamp needs. A current Chrome, Firefox, Edge or Safari will do.';
        return;
    }

    await trimPopOut();
    const webampBox = $('playerWebamp');
    if (!narrowQuery.matches) {
        const fit = desktopFit();
        webampBox.style.width = `${STAGE_PAD * 2 + WIN_W * 2 + SEG_W * fit.milkdropCols}px`;
        webampBox.style.height = `${STAGE_PAD * 2 + WIN_H * 3 + SEG_H * fit.playlistRows}px`;
    }
    webamp = new Webamp({
        windowLayout: windowLayout(),
        initialSkin: SKIN,
        availableSkins: [SKIN],
        enableMediaSession: true,
        // Global hotkeys would fire while you type in the search box.
        enableHotkeys: false,
        zIndex: 10,
        filePickers: [{
            contextMenuName: 'MusicGrabber library...',
            filePicker: async () => {
                setLibraryVisible(true);
                showMode('browse');
                return [];
            },
            requiresNetwork: true,
        }],
        handleLoadListEvent: () => {
            setLibraryVisible(true);
            showMode('playlists');
            return null;
        },
    });

    webamp.onClose(() => {
        stageNote.replaceChildren(
            'Webamp has been closed. ',
            el('button', { type: 'button', class: 'btn btn-sm', text: 'Open it again', onclick: () => reopenIfClosed() }),
        );
        stageNote.hidden = false;
    });
    webamp.onTrackDidChange(() => { ensurePlaybackCookie().catch(() => {}); });

    webamp.store.subscribe(() => {
        const open = !!webamp.store.getState().windows?.genWindows?.milkdrop?.open;
        if (open !== milkdropOpen) {
            milkdropOpen = open;
            fitStage();
        }
    });

    try {
        await webamp.renderInto(webampBox);
        stageNote.hidden = true;
    } catch (error) {
        console.error('Webamp failed to render', error);
        stageNote.textContent = 'Webamp fell over on the way in. The browser console will say why.';
    }
}

setLibraryVisible(storageGet('mg_player_library') !== '0');
showMode('browse');
loadFolder('');
ensurePlaybackCookie().catch(() => {});
await startWebamp();
await playRequestedPlaylist();
