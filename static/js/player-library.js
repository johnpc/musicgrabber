// Shared library browser and authenticated streams for both player pages.
const $ = (id) => document.getElementById(id);
const rawRoot = (document.querySelector('meta[name="musicgrabber-root-path"]')?.content || '').trim();
const ROOT_PATH = !rawRoot || rawRoot === '/' || rawRoot.startsWith('__') ? '' : '/' + rawRoot.replace(/^\/+|\/+$/g, '');
const withRoot = (path) => `${ROOT_PATH}${path}`;
let signedOut = false;
const fileStem = (path) => path.split('/').pop().replace(/\.[^.]+$/, '');
const streamUrl = (track) => withRoot(`/api/player/stream?path=${encodeURIComponent(track.path)}`);
const artUrl = (track) => withRoot(`/api/player/art?path=${encodeURIComponent(track.path)}`);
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


export function initLibrary({ playTracks, addTracks, onVisibilityChange = () => {} }) {
    const shell = $('playerShell');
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
        const channel = new BroadcastChannel(location.pathname.endsWith('/player2') ? 'musicgrabber-player-native' : 'musicgrabber-player');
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

    window.addEventListener('resize', moveIndicator);

    if (currentUser()?.role === 'peon') $('playerPlaylistsPill').remove();

    function setLibraryVisible(visible) {
        shell.classList.toggle('library-hidden', !visible);
        $('playerLibraryToggle').setAttribute('aria-pressed', String(visible));
        storageSet('mg_player_library', visible ? '1' : '0');
        onVisibilityChange();
        requestAnimationFrame(moveIndicator);
    }

    $('playerLibraryToggle').addEventListener('click', () => {
        setLibraryVisible(shell.classList.contains('library-hidden'));
    });


    return { setVisible: setLibraryVisible, showMode, loadFolder, playRequestedPlaylist };
}

export { $, withRoot, storageGet, storageSet, currentUser, api, ensurePlaybackCookie, fileStem, streamUrl, artUrl, el, icon, formatTime, toast };
