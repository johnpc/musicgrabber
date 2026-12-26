// Shared library browser and authenticated streams for both player pages.
const $ = (id) => document.getElementById(id);
const rawRoot = (document.querySelector('meta[name="musicgrabber-root-path"]')?.content || '').trim();
const ROOT_PATH = !rawRoot || rawRoot === '/' || rawRoot.startsWith('__') ? '' : '/' + rawRoot.replace(/^\/+|\/+$/g, '');
const withRoot = (path) => `${ROOT_PATH}${path}`;
let signedOut = false;
const fileStem = (path) => path.split('/').pop().replace(/\.[^.]+$/, '');
// What each indexed codec is called when a browser is asked if it can play it.
// A codec not listed is left to the browser to try as it is.
const CODEC_TYPES = {
    flac: 'audio/flac', mp3: 'audio/mpeg', wav: 'audio/wav', aiff: 'audio/aiff',
    opus: 'audio/ogg; codecs="opus"', vorbis: 'audio/ogg; codecs="vorbis"',
    aac: 'audio/mp4; codecs="mp4a.40.2"', alac: 'audio/mp4; codecs="alac"',
    ape: 'audio/x-ape', wavpack: 'audio/x-wavpack', asf: 'audio/x-ms-wma',
};
const playable = new Map();
const probeAudio = document.createElement('audio');
function canPlay(type) {
    if (!playable.has(type)) playable.set(type, probeAudio.canPlayType(type) !== '');
    return playable.get(type);
}
function needsConverting(track) {
    const type = CODEC_TYPES[(track.codec || '').toLowerCase()];
    return Boolean(type) && !canPlay(type);
}

// How this device streams: the files as they are, or a smaller copy for a
// slow connection. Kept per device rather than per account, because the
// desktop at home and the phone on the train want different answers.
const QUALITY_KEY = 'mg_player_stream_quality';
const QUALITY_KBPS = { high: 256, medium: 160, low: 96 };
const LOSSLESS_CODECS = new Set(['flac', 'alac', 'wav', 'aiff', 'ape', 'wavpack']);
let streamQuality = 'original';
try { if (QUALITY_KBPS[localStorage.getItem(QUALITY_KEY)]) streamQuality = localStorage.getItem(QUALITY_KEY); } catch { /* private window */ }
const getStreamQuality = () => streamQuality;
function setStreamQuality(value) {
    streamQuality = QUALITY_KBPS[value] ? value : 'original';
    storageSet(QUALITY_KEY, streamQuality === 'original' ? '' : streamQuality);
}
// Saved music has a quality of its own, also per device, Medium unless chosen:
// a phone left on Original for streaming should not fill up with 43 MB FLACs.
const OFFLINE_QUALITY_KEY = 'mg_player_offline_quality';
let offlineQuality = 'medium';
try {
    const stored = localStorage.getItem(OFFLINE_QUALITY_KEY);
    if (stored === 'original' || QUALITY_KBPS[stored]) offlineQuality = stored;
} catch { /* private window */ }
const getOfflineQuality = () => offlineQuality;
function setOfflineQuality(value) {
    offlineQuality = value === 'original' || QUALITY_KBPS[value] ? value : 'medium';
    storageSet(OFFLINE_QUALITY_KEY, offlineQuality);
}
// What the server will send in place of the original, or null for the original
// itself. Never upwards: a lossy file already this small goes as it is. The
// server applies the same rule, so the two cannot disagree for long.
function reducedFormat(track, quality = streamQuality) {
    const kbps = QUALITY_KBPS[quality];
    if (!kbps) return null;
    const codec = (track.codec || '').toLowerCase();
    if (!LOSSLESS_CODECS.has(codec) && track.bitrate_kbps > 0 && track.bitrate_kbps <= kbps) return null;
    return { codec: canPlay(CODEC_TYPES.opus) ? 'opus' : 'mp3', kbps };
}
// The smaller copy a stream address asked for, or null for the original.
function streamedFormatOf(url) {
    try {
        const params = new URL(url, location.href).searchParams;
        const kbps = QUALITY_KBPS[params.get('quality')];
        return kbps ? { codec: params.get('target') === 'mp3' ? 'mp3' : 'opus', kbps } : null;
    } catch { return null; }
}
// The original file, unless this browser cannot play its codec, in which case
// the server converts a copy (lossless stays lossless), or this device asked
// for a smaller copy. transcode=1 rides along so a file the server decides is
// already small enough still arrives in a codec this browser plays.
const streamUrlFor = (track, quality) => {
    const reduced = reducedFormat(track, quality);
    const query = [
        reduced ? `quality=${quality}` : '',
        reduced?.codec === 'mp3' ? 'target=mp3' : '',
        needsConverting(track) ? 'transcode=1' : '',
    ].filter(Boolean).map(part => `&${part}`).join('');
    return withRoot(`/api/player/stream?path=${encodeURIComponent(track.path)}${query}`);
};
const streamUrl = (track) => streamUrlFor(track, streamQuality);
// The address a track is saved from: the same stream, at the offline quality.
const offlineUrl = (track) => streamUrlFor(track, offlineQuality);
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

// Raised when the request never reached MusicGrabber at all, so a caller can
// tell "no signal" from "the server said no".
class OfflineError extends Error {}

async function api(path, options = {}) {
    const headers = { ...options.headers };
    const token = storageGet('sessionToken') || '';
    if (token) headers.Authorization = `Bearer ${token}`;
    let response;
    try {
        response = await fetch(withRoot(path), { ...options, headers });
    } catch (error) {
        if (error?.name === 'AbortError') throw error;
        throw new OfflineError(navigator.onLine === false
            ? 'You are offline. Saved music is under Saved.'
            : 'Could not reach MusicGrabber. Check your connection.');
    }
    if (response.status === 401) {
        showSignedOut();
        throw Object.assign(new Error('Sign in to MusicGrabber first'), { status: 401 });
    }
    if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw Object.assign(new Error(data.detail || `Request failed (${response.status})`), { status: response.status });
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

// What the player says while the library index cannot answer, by the reason
// the server gives. A server too old to give one gets the general version.
const NOT_READY_RETRY_MS = 10000;
const NOT_READY_FAILED_RETRY_MS = 60000;
function notReadyText(data = {}) {
    const files = Number(data.index_files) || 0;
    switch (data.index_state) {
    case 'building':
        return files
            ? `The library index is being built: ${files.toLocaleString()} files so far. This fills itself in when it is done.`
            : 'The library index is being built. This fills itself in when it is done.';
    case 'waiting':
        return 'The library has not been indexed yet. The first scan is on its way, and this fills itself in when it is done.';
    case 'failed':
        return 'The library index could not be built. The MusicGrabber log says why. This keeps trying in the meantime.';
    case 'unavailable':
        return 'The library index could not be read just now. Trying again shortly.';
    default:
        return 'The library index is still being built. This fills itself in when it is done.';
    }
}

// The Artists list, narrowed: every typed word must appear in the name (as
// Search does), and one-hit wonders can be shown the door on request.
function filterArtists(artists, text = '', hideSingles = false) {
    const words = text.toLowerCase().split(/\s+/).filter(Boolean);
    return artists.filter((artist) => {
        if (hideSingles && artist.tracks <= 1) return false;
        const name = String(artist.name || '').toLowerCase();
        return words.every((word) => name.includes(word));
    });
}

function formatTime(seconds) {
    const total = Math.round(seconds || 0);
    if (!total) return '';
    const pad = (n) => String(n).padStart(2, '0');
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

// Server timestamps are UTC without saying so.
function timeAgo(stamp) {
    const then = Date.parse(`${String(stamp || '').replace(' ', 'T')}Z`);
    if (!Number.isFinite(then)) return '';
    const minutes = Math.max(0, Math.round((Date.now() - then) / 60000));
    if (minutes < 1) return 'just now';
    if (minutes < 60) return `${minutes} min ago`;
    if (minutes < 1440) return `${Math.round(minutes / 60)} h ago`;
    const days = Math.round(minutes / 1440);
    return days === 1 ? 'yesterday' : `${days} days ago`;
}

let toastTimer = 0;
function toast(message) {
    const node = $('playerToast');
    node.textContent = message;
    node.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => node.classList.remove('show'), 2600);
}

function resetListScroll(list) {
    list.scrollTop = 0;
    // On phones, Winamp scrolls the controls and list together.
    if (list.parentElement) list.parentElement.scrollTop = 0;
}

// The Native player signs in for itself (player-signin.js); Winamp still
// points at the main app.
let signedOutHandler = null;
function onSignedOut(handler) { signedOutHandler = handler; }

function showSignedOut() {
    if (signedOut) return;
    signedOut = true;
    $('playerArtistFilter').hidden = true;
    const prompt = signedOutHandler
        ? () => el('li', { class: 'player-empty' }, el('button', { type: 'button', class: 'btn btn-sm btn-primary', text: 'Sign in', onclick: () => signedOutHandler() }), ' to see your library.')
        : () => el('li', { class: 'player-empty' }, el('a', { href: withRoot('/'), text: 'Sign in to MusicGrabber' }), ' first, then come back here.');
    for (const id of ['playerBrowseList', 'playerSearchList', 'playerPlaylistList']) {
        $(id).replaceChildren(prompt());
    }
    signedOutHandler?.();
}


// saveTracks(tracks) and isSaved(path) are the Native player's: with them,
// track rows get a save button and a saved marker, and the folder, search,
// and playlist views a way to save the lot. Winamp passes neither.
// onShowMode(mode) hears about every change of view, Saved included.
export function initLibrary({ playTracks, addTracks, onVisibilityChange = () => {}, saveTracks = null, trackActions = () => null, isSaved = () => false, onShowMode = () => {}, offline = null, managePlaylists = false }) {
    const shell = $('playerShell');
    function saveButton(title, selection) {
        return saveTracks ? el('button', { type: 'button', class: 'player-row-btn np-save-btn', title: `Save ${title} on this device`, 'aria-label': `Save ${title} on this device`,
            onclick: () => guarded(async () => saveTracks(await selection())) }, icon('fa-download')) : null;
    }
    // The track behind each drawn row, so its saved marker can change in place.
    const rowTracks = new WeakMap();
    function saveCell(track) {
        const title = track.title || fileStem(track.path);
        return isSaved(track.path)
            ? el('span', { class: 'player-row-btn np-saved-mark', title: 'Saved on this device', role: 'img', 'aria-label': 'Saved on this device' }, icon('fa-circle-check'))
            : saveButton(title, async () => [track]);
    }
    function trackRow(track, index, list) {
        const title = track.title || fileStem(track.path);
        const sub = [track.artist, track.album].filter(Boolean).join(' · ');
        const row = el('li', { class: `player-row${saveTracks && isSaved(track.path) ? ' is-saved' : ''}` },
            el('button', { type: 'button', class: 'player-row-main', title: 'Play from here', onclick: () => playTracks(list, index) },
                el('span', { class: 'player-row-icon' }, icon('fa-music')),
                el('span', { class: 'player-row-text' },
                    el('span', { class: 'player-row-title', text: title }),
                    sub ? el('span', { class: 'player-row-sub', text: sub }) : null)),
            el('span', { class: 'player-row-meta', text: formatTime(track.duration) }),
            saveTracks ? saveCell(track) : null,
            trackActions(track),
            el('button', { type: 'button', class: 'player-row-btn', title: 'Add to the playback queue', 'aria-label': `Add ${title} to the playback queue`, onclick: () => addTracks([track]) },
                icon('fa-plus')));
        rowTracks.set(row, track);
        return row;
    }

    async function guarded(work) {
        try {
            await work();
        } catch (error) {
            if (!signedOut) toast(error.message || 'That did not work');
        }
    }


    // =============================================================================
    // When the index cannot answer yet
    // =============================================================================

    // Says why, offers a retry, and tries again on its own, so a scan finishing
    // in the background fills the list without anyone pressing anything. The
    // old fixed "give it a minute" sat there for ever after the index was done.
    const pendingIndexReads = new Map();
    let indexRetryTimer;
    let activeMode = 'browse';
    let libraryVisible = true;
    const isOffline = () => navigator.onLine === false || offline?.();
    const canRetryIndex = () => libraryVisible && !signedOut && !isOffline();

    function pauseIndexRetry() {
        clearTimeout(indexRetryTimer);
        indexRetryTimer = undefined;
    }

    function beginIndexRead(mode) {
        if (mode === activeMode) pauseIndexRetry();
        const pending = pendingIndexReads.get(mode);
        pendingIndexReads.delete(mode);
        return pending;
    }

    function retryIndex() {
        const pending = pendingIndexReads.get(activeMode);
        if (!pending || !canRetryIndex()) return false;
        pending.retry({ retrying: true });
        return true;
    }

    function scheduleIndexRetry() {
        pauseIndexRetry();
        const pending = pendingIndexReads.get(activeMode);
        if (pending && canRetryIndex()) indexRetryTimer = setTimeout(retryIndex, pending.delay);
    }

    function notReady(mode, list, data, retry) {
        const delay = data.index_state === 'failed' ? NOT_READY_FAILED_RETRY_MS : NOT_READY_RETRY_MS;
        const pending = { retry, delay };
        pendingIndexReads.set(mode, pending);
        const message = el('li', { class: 'player-empty player-not-ready' },
            el('span', { text: notReadyText(data) }),
            el('button', { type: 'button', class: 'btn btn-sm', text: 'Try again', onclick: () => {
                if (mode === activeMode && pendingIndexReads.get(mode) === pending) retryIndex();
            } }));
        list.replaceChildren(message);
        if (mode === activeMode) scheduleIndexRetry();
    }

    function indexReadFailed(mode, list, error, pending) {
        if (signedOut) return;
        if (pending && error instanceof OfflineError) {
            pendingIndexReads.set(mode, pending);
            if (mode === activeMode) scheduleIndexRetry();
        } else {
            list.replaceChildren(empty(error.message));
        }
    }


    // =============================================================================
    // Folders
    // =============================================================================

    let currentFolder = '';
    let browseLoaded = false;
    // All Browse views write to the same list.
    let browseSerial = 0;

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

    function folderTracks(folder) {
        return api(`/api/player/browse?folder=${encodeURIComponent(folder)}&all=1`);
    }

    function playSelection(selection) {
        return guarded(async () => {
            const { tracks, truncated } = await selection();
            if (truncated) toast(`A big one. Playing the first ${tracks.length} tracks.`);
            await playTracks(tracks);
        });
    }

    function addSelection(selection) {
        return guarded(async () => {
            const { tracks, truncated } = await selection();
            await addTracks(tracks, truncated);
        });
    }

    function folderRow(folder) {
        return el('li', { class: 'player-row is-folder' },
            el('button', { type: 'button', class: 'player-row-main', title: `Open ${folder.name}`, onclick: () => loadFolder(folder.path) },
                el('span', { class: 'player-row-icon' }, icon('fa-folder')),
                el('span', { class: 'player-row-text' }, el('span', { class: 'player-row-title', text: folder.name }))),
            el('span', { class: 'player-row-meta', text: String(folder.tracks) }),
            el('button', { type: 'button', class: 'player-row-btn', title: 'Play this folder', 'aria-label': `Play ${folder.name}`,
                onclick: () => playSelection(() => folderTracks(folder.path)) }, icon('fa-play')),
            el('button', { type: 'button', class: 'player-row-btn', title: 'Add this folder to the playlist', 'aria-label': `Add ${folder.name} to the playlist`,
                onclick: () => addSelection(() => folderTracks(folder.path)) }, icon('fa-plus')));
    }

    async function loadFolder(folder, { retrying = false } = {}) {
        const pending = beginIndexRead('browse');
        showBrowseView('folders');
        const serial = ++browseSerial;
        currentFolder = folder;
        actionTracks = () => folderTracks(folder);
        renderCrumbs(folder);
        const list = $('playerBrowseList');
        $('playerFolderActions').hidden = true;
        if (!retrying) list.replaceChildren(empty('Having a rummage...'));
        let data;
        try {
            data = await api(`/api/player/browse?folder=${encodeURIComponent(folder)}`);
        } catch (error) {
            if (serial === browseSerial) indexReadFailed('browse', list, error, retrying && pending);
            return;
        }
        if (signedOut || serial !== browseSerial) return;
        if (!data.index_ready) {
            notReady('browse', list, data, (options) => loadFolder(folder, options));
            return;
        }
        browseLoaded = true;
        $('playerFolderActions').hidden = !folder;
        const rows = [
            ...data.folders.map(folderRow),
            ...data.tracks.map((track, index) => trackRow(track, index, data.tracks)),
        ];
        list.replaceChildren(...(rows.length ? rows : [empty('Nothing in here.')]));
        resetListScroll(list);
    }

    // What Play all and Add all take: the folder, artist, or album on show.
    let actionTracks = () => folderTracks(currentFolder);
    $('playerPlayFolder').addEventListener('click', () => playSelection(actionTracks));
    $('playerAddFolder').addEventListener('click', () => addSelection(actionTracks));
    if (saveTracks && $('playerSaveFolder')) {
        $('playerSaveFolder').hidden = false;
        $('playerSaveFolder').addEventListener('click', () => guarded(async () => {
            const { tracks, truncated } = await actionTracks();
            if (truncated) toast(`A big one. Saving the first ${tracks.length} tracks.`);
            saveTracks(tracks);
        }));
    }


    // =============================================================================
    // Artists: the same library, by what the tags say rather than where it is filed
    // =============================================================================

    let allArtists = [];
    let artistFilterTimer = 0;
    const HIDE_SINGLES_KEY = 'mg_player_hide_single_artists';
    let hideSingles = storageGet(HIDE_SINGLES_KEY) === '1';

    function updateHideSinglesButton() {
        $('playerHideSingles').classList.toggle('btn-primary', hideSingles);
        $('playerHideSingles').setAttribute('aria-pressed', String(hideSingles));
    }
    updateHideSinglesButton();

    function showBrowseView(view) {
        // Only the top-level Artists list wears the filter; loadArtists puts it back.
        clearTimeout(artistFilterTimer);
        $('playerArtistFilter').hidden = true;
        $('playerBrowseFolders').classList.toggle('btn-primary', view === 'folders');
        $('playerBrowseArtists').classList.toggle('btn-primary', view === 'artists');
        $('playerBrowseFolders').setAttribute('aria-pressed', String(view === 'folders'));
        $('playerBrowseArtists').setAttribute('aria-pressed', String(view === 'artists'));
    }

    function artistCrumbs(artist, album) {
        const crumbs = [el('button', { type: 'button', text: 'Artists', onclick: () => loadArtists() })];
        if (artist) {
            crumbs.push(el('span', { 'aria-hidden': 'true', text: '/' }));
            crumbs.push(el('button', { type: 'button', text: artist.name, onclick: () => loadArtist(artist) }));
        }
        if (album) {
            crumbs.push(el('span', { 'aria-hidden': 'true', text: '/' }));
            crumbs.push(el('button', { type: 'button', text: album.name, onclick: () => showAlbum(artist, album) }));
        }
        $('playerCrumbs').replaceChildren(...crumbs);
    }

    async function loadArtists({ retrying = false } = {}) {
        const pending = beginIndexRead('browse');
        showBrowseView('artists');
        const serial = ++browseSerial;
        artistCrumbs();
        const list = $('playerBrowseList');
        $('playerFolderActions').hidden = true;
        if (!retrying) list.replaceChildren(empty('Taking the register...'));
        let data;
        try {
            data = await api('/api/player/artists');
        } catch (error) {
            if (serial === browseSerial) indexReadFailed('browse', list, error, retrying && pending);
            return;
        }
        if (signedOut || serial !== browseSerial) return;
        if (!data.index_ready) {
            notReady('browse', list, data, loadArtists);
            return;
        }
        browseLoaded = true;
        allArtists = data.artists;
        $('playerArtistFilter').hidden = false;
        renderArtists();
    }

    function renderArtists() {
        const list = $('playerBrowseList');
        const shown = filterArtists(allArtists, $('playerArtistSearch').value, hideSingles);
        const rows = shown.map((artist) => {
            const artistTracks = () => api(`/api/player/artist?key=${encodeURIComponent(artist.key)}`);
            const counts = [artist.albums ? `${artist.albums} ${artist.albums === 1 ? 'album' : 'albums'}` : '', `${artist.tracks} ${artist.tracks === 1 ? 'track' : 'tracks'}`].filter(Boolean).join(' · ');
            return el('li', { class: 'player-row is-folder' },
                el('button', { type: 'button', class: 'player-row-main', title: `Open ${artist.name}`, onclick: () => loadArtist(artist) },
                    el('span', { class: 'player-row-icon' }, icon('fa-user')),
                    el('span', { class: 'player-row-text' },
                        el('span', { class: 'player-row-title', text: artist.name }),
                        el('span', { class: 'player-row-sub', text: counts }))),
                el('button', { type: 'button', class: 'player-row-btn', title: 'Play this artist', 'aria-label': `Play ${artist.name}`,
                    onclick: () => playSelection(artistTracks) }, icon('fa-play')),
                el('button', { type: 'button', class: 'player-row-btn', title: 'Add this artist to the playlist', 'aria-label': `Add ${artist.name} to the playlist`,
                    onclick: () => addSelection(artistTracks) }, icon('fa-plus')));
        });
        const none = allArtists.length ? 'No artists match that.' : 'No artist tags in the library yet.';
        list.replaceChildren(...(rows.length ? rows : [empty(none)]));
        resetListScroll(list);
    }

    // An artist opens as albums, with loose tracks (no album tag) listed after them.
    async function loadArtist(artist, { retrying = false } = {}) {
        const pending = beginIndexRead('browse');
        showBrowseView('artists');
        const serial = ++browseSerial;
        artistCrumbs(artist);
        const list = $('playerBrowseList');
        $('playerFolderActions').hidden = true;
        if (!retrying) list.replaceChildren(empty('Having a rummage...'));
        let data;
        try {
            data = await api(`/api/player/artist?key=${encodeURIComponent(artist.key)}`);
        } catch (error) {
            if (serial === browseSerial) indexReadFailed('browse', list, error, retrying && pending);
            return;
        }
        if (signedOut || serial !== browseSerial) return;
        if (!data.index_ready) {
            notReady('browse', list, data, (options) => loadArtist(artist, options));
            return;
        }
        if (data.truncated) toast(`A big one: the first ${data.tracks.length} tracks will have to do`);
        const albums = new Map();
        const loose = [];
        for (const track of data.tracks) {
            if (!track.album) { loose.push(track); continue; }
            const key = track.album.toLowerCase();
            if (!albums.has(key)) albums.set(key, { name: track.album, tracks: [] });
            albums.get(key).tracks.push(track);
        }
        actionTracks = () => data;
        $('playerFolderActions').hidden = !data.tracks.length;
        const rows = [
            ...[...albums.values()].map((album) => el('li', { class: 'player-row is-folder' },
                el('button', { type: 'button', class: 'player-row-main', title: `Open ${album.name}`, onclick: () => showAlbum(artist, album) },
                    el('span', { class: 'player-row-icon' }, icon('fa-compact-disc')),
                    el('span', { class: 'player-row-text' }, el('span', { class: 'player-row-title', text: album.name }))),
                el('span', { class: 'player-row-meta', text: String(album.tracks.length) }),
                el('button', { type: 'button', class: 'player-row-btn', title: 'Play this album', 'aria-label': `Play ${album.name}`, onclick: () => playTracks(album.tracks) }, icon('fa-play')),
                el('button', { type: 'button', class: 'player-row-btn', title: 'Add this album to the playlist', 'aria-label': `Add ${album.name} to the playlist`, onclick: () => addTracks(album.tracks) }, icon('fa-plus')))),
            ...loose.map((track, index) => trackRow(track, index, loose)),
        ];
        list.replaceChildren(...(rows.length ? rows : [empty('Nothing by this artist any more.')]));
        resetListScroll(list);
    }

    function showAlbum(artist, album) {
        beginIndexRead('browse');
        ++browseSerial;
        artistCrumbs(artist, album);
        actionTracks = () => ({ tracks: album.tracks });
        $('playerFolderActions').hidden = false;
        const list = $('playerBrowseList');
        list.replaceChildren(...album.tracks.map((track, index) => trackRow(track, index, album.tracks)));
        resetListScroll(list);
    }

    $('playerBrowseFolders').addEventListener('click', () => loadFolder(currentFolder));
    $('playerBrowseArtists').addEventListener('click', () => loadArtists());
    $('playerArtistSearch').addEventListener('input', () => {
        clearTimeout(artistFilterTimer);
        artistFilterTimer = setTimeout(() => {
            if (!$('playerArtistFilter').hidden) renderArtists();
        }, 250);
    });
    $('playerHideSingles').addEventListener('click', () => {
        clearTimeout(artistFilterTimer);
        hideSingles = !hideSingles;
        storageSet(HIDE_SINGLES_KEY, hideSingles ? '1' : '0');
        updateHideSinglesButton();
        if (!$('playerArtistFilter').hidden) renderArtists();
    });


    // =============================================================================
    // Search
    // =============================================================================

    let searchSerial = 0;
    let searchTimer = 0;
    let searchResults = [];

    async function runSearch({ retrying = false } = {}) {
        const pending = beginIndexRead('search');
        const query = $('playerSearch').value.trim();
        const serial = ++searchSerial;
        const list = $('playerSearchList');
        $('playerSearchActions').hidden = true;
        if (query.length < 2) {
            searchResults = [];
            list.replaceChildren(empty(query ? 'Keep going...' : 'Search by artist, title, album, path, or a line of the lyrics.'));
            return;
        }
        // Three words or more might be a remembered line, so the lyrics are
        // asked at the same time; they never hold up or break the normal results.
        const lyricsAsked = query.split(/\s+/).length >= 3
            ? api(`/api/player/lyrics?q=${encodeURIComponent(query)}`).catch(() => null)
            : Promise.resolve(null);
        let data;
        try {
            data = await api(`/api/player/search?q=${encodeURIComponent(query)}&limit=200`);
        } catch (error) {
            if (serial === searchSerial) indexReadFailed('search', list, error, retrying && pending);
            return;
        }
        if (signedOut || serial !== searchSerial) return;
        if (!data.index_ready) {
            notReady('search', list, data, runSearch);
            return;
        }
        searchResults = data.tracks;
        $('playerSearchActions').hidden = !searchResults.length;
        const rows = searchResults.map((track, index) => trackRow(track, index, searchResults));
        if (!rows.length) rows.push(empty('Nothing by that name in the library.'));
        const lyrics = await lyricsAsked;
        if (signedOut || serial !== searchSerial) return;
        const named = new Set(searchResults.map(track => track.path));
        const sung = (lyrics?.tracks || []).filter(track => !named.has(track.path));
        if (sung.length) {
            rows.push(el('li', { class: 'player-list-heading', text: 'Lyrics that match' }));
            rows.push(...sung.map((track, index) => {
                const row = trackRow(track, index, sung);
                row.querySelector('.player-row-text')?.append(
                    el('span', { class: 'player-row-sub player-row-lyric', text: `“${track.lyric_line}”` }));
                return row;
            }));
        }
        // Not here, or not the right one: hand the search to the main app, which
        // knows how to go and fetch things.
        rows.push(el('li', { class: 'player-row is-web' },
            el('button', { type: 'button', class: 'player-row-main', title: 'Search the web in MusicGrabber, to download it', onclick: () => searchTheWeb(query) },
                el('span', { class: 'player-row-icon' }, icon('fa-cloud-arrow-down')),
                el('span', { class: 'player-row-text' },
                    el('span', { class: 'player-row-title', text: `Find "${query}" to download` }),
                    el('span', { class: 'player-row-sub', text: 'Searches the web in MusicGrabber' })))));
        list.replaceChildren(...rows);
        resetListScroll(list);
    }

    // An open MusicGrabber tab takes the search and says so; if none answers,
    // a new one is opened with the search in its address.
    function searchTheWeb(query) {
        const fallback = () => window.open(withRoot(`/?search=${encodeURIComponent(query)}`), '_blank', 'noopener');
        let channel;
        try { channel = new BroadcastChannel('musicgrabber-app'); } catch { fallback(); return; }
        const id = `${Date.now()}-${Math.random()}`;
        const timer = setTimeout(() => { channel.close(); fallback(); }, 400);
        channel.addEventListener('message', (event) => {
            if (event.data?.type !== 'search-ack' || event.data.id !== id) return;
            clearTimeout(timer);
            channel.close();
            toast('Searching in MusicGrabber. Switch to its tab to pick a result.');
            try { window.opener?.focus(); } catch { /* not ours to raise */ }
        });
        channel.postMessage({ type: 'search', id, query });
    }

    $('playerSearch').addEventListener('input', () => {
        beginIndexRead('search');
        ++searchSerial;
        clearTimeout(searchTimer);
        searchTimer = setTimeout(runSearch, 250);
    });
    $('playerPlayResults').addEventListener('click', () => playTracks(searchResults));
    $('playerAddResults').addEventListener('click', () => addTracks(searchResults));
    if (saveTracks && $('playerSaveResults')) {
        $('playerSaveResults').hidden = false;
        $('playerSaveResults').addEventListener('click', () => saveTracks(searchResults));
    }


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

    // -----------------------------------------------------------------------------
    // Earlier versions of a watched playlist: what its M3U held before a refresh
    // dropped or reordered tracks (library/playlist_snapshots.py). Play one, add
    // it, or save a copy as an ordinary playlist that no refresh will touch.
    // -----------------------------------------------------------------------------

    // Server timestamps are UTC without saying so.
    const fromServer = (stamp) => new Date(`${String(stamp || '').replace(' ', 'T')}Z`);
    const dayName = (when) => [when.toLocaleDateString('en-GB', { weekday: 'short' }), when.getDate(),
        when.toLocaleDateString('en-GB', { month: 'short' }), when.getFullYear()].join(' ');

    async function versionTracks(version) {
        const data = await api(`/api/player/playlist-versions/${version.id}`);
        if (data.skipped) toast(`${data.skipped} ${data.skipped === 1 ? 'track has' : 'tracks have'} left the library since, so left out`);
        if (!data.tracks.length) throw new Error('Nothing from that version is still in the library');
        return data.tracks;
    }

    function versionRow(playlist, version) {
        const when = fromServer(version.taken_at);
        const label = Number.isFinite(when.getTime())
            ? `${dayName(when)}, ${when.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })}`
            : version.taken_at;
        const copyName = `${playlist.name} (${Number.isFinite(when.getTime()) ? dayName(when) : version.id})`;
        const save = currentUser()?.role === 'peon' ? null
            : el('button', { type: 'button', class: 'player-row-btn', title: `Save a copy as ${copyName}`, 'aria-label': `Save a copy of the ${label} version`,
                onclick: () => guarded(async () => {
                    const tracks = await versionTracks(version);
                    const made = await api('/api/player/queue-playlist', {
                        method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ name: copyName, paths: tracks.map((track) => track.path) }),
                    });
                    toast(`Saved ${made.name} with ${made.entries} ${made.entries === 1 ? 'track' : 'tracks'}`);
                    await loadPlaylists();
                }) }, icon('fa-copy'));
        return el('li', { class: 'player-row player-version' },
            el('button', { type: 'button', class: 'player-row-main', title: 'Play this version',
                onclick: () => guarded(async () => playTracks(await versionTracks(version))) },
                el('span', { class: 'player-row-icon' }, icon('fa-clock-rotate-left')),
                el('span', { class: 'player-row-text' },
                    el('span', { class: 'player-row-title', text: label }),
                    el('span', { class: 'player-row-sub', text: `${version.entries} ${version.entries === 1 ? 'track' : 'tracks'}` }))),
            save,
            el('button', { type: 'button', class: 'player-row-btn', title: 'Add this version to the queue', 'aria-label': `Add the ${label} version to the queue`,
                onclick: () => guarded(async () => addTracks(await versionTracks(version))) }, icon('fa-plus')));
    }

    async function toggleVersions(playlist, row, button) {
        const open = row.nextElementSibling?.classList.contains('player-versions');
        if (open) {
            row.nextElementSibling.remove();
            button.setAttribute('aria-expanded', 'false');
            return;
        }
        const { versions } = await api(`/api/player/playlist-versions?path=${encodeURIComponent(playlist.path)}`);
        const holder = el('li', { class: 'player-versions' },
            el('ul', { class: 'player-list player-version-list', 'aria-label': `Earlier versions of ${playlist.name}` },
                ...(versions.length ? versions.map((version) => versionRow(playlist, version)) : [empty('No earlier versions kept.')])));
        row.after(holder);
        button.setAttribute('aria-expanded', 'true');
    }

    async function binPlaylist(playlist, button) {
        if (isOffline() || !confirm(`Move "${playlist.name}" to the Bin? The tracks it lists will stay in your library.`)) return;
        button.disabled = true;
        try {
            await api(`/api/m3u/file?path=${encodeURIComponent(playlist.path)}`, { method: 'DELETE' });
            toast(`${playlist.name} moved to Manage, Bin`);
            if (activeMode === 'playlists') {
                $('playerPlaylistsPill').focus();
                await loadPlaylists();
            } else {
                playlistsLoaded = false;
            }
        } finally {
            button.disabled = false;
        }
    }

    function playlistRow(playlist) {
        const bits = [`${playlist.entries} ${playlist.entries === 1 ? 'track' : 'tracks'}`];
        if (playlist.missing) bits.push(`${playlist.missing} missing`);
        if (playlist.folder) bits.push(playlist.folder);
        if (playlist.versions) bits.push(`${playlist.versions} earlier ${playlist.versions === 1 ? 'version' : 'versions'}`);
        const versionsButton = playlist.versions
            ? el('button', { type: 'button', class: 'player-row-btn', title: 'Earlier versions of this playlist', 'aria-label': `Earlier versions of ${playlist.name}`, 'aria-expanded': 'false',
                onclick: (event) => guarded(() => toggleVersions(playlist, event.currentTarget.closest('li'), event.currentTarget)) }, icon('fa-clock-rotate-left'))
            : null;
        return el('li', { class: 'player-row' },
            el('button', { type: 'button', class: 'player-row-main', title: 'Play this playlist', disabled: !playlist.entries,
                onclick: () => guarded(async () => playTracks(await playlistTracks(playlist.path))) },
                el('span', { class: 'player-row-icon' }, icon('fa-list')),
                el('span', { class: 'player-row-text' },
                    el('span', { class: 'player-row-title', text: playlist.name }),
                    el('span', { class: 'player-row-sub', text: bits.join(' · ') }))),
            versionsButton,
            playlist.entries ? saveButton(playlist.name, () => playlistTracks(playlist.path)) : null,
            playlist.entries ? el('button', { type: 'button', class: 'player-row-btn', title: 'Add this playlist to the playback queue', 'aria-label': `Add ${playlist.name} to the playback queue`,
                onclick: () => guarded(async () => addTracks(await playlistTracks(playlist.path))) }, icon('fa-plus')) : null,
            managePlaylists && !playlist.watched && playlist.editable !== false ? el('button', { type: 'button', class: 'player-row-btn',
                title: 'Move playlist to the Bin', 'aria-label': `Move ${playlist.name} to the Bin`,
                onclick: event => guarded(() => binPlaylist(playlist, event.currentTarget)) }, icon('fa-trash-can')) : null);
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
        const rows = data.playlists.filter(playlist => playlist.entries > 0 || (managePlaylists && !playlist.watched && playlist.editable !== false)).map(playlistRow);
        list.replaceChildren(...(rows.length ? rows : [empty('No M3U playlists yet.')]));
    }

    // =============================================================================
    // Played: what this account has listened to (the native player keeps count)
    // =============================================================================

    let historyView = 'recent';

    function historyRow(entry, index, playable) {
        const title = entry.title || fileStem(entry.path);
        const when = entry.heardAt || (entry.plays ? `${entry.plays} ${entry.plays === 1 ? 'play' : 'plays'}` : timeAgo(entry.played_at));
        const sub = [entry.artist, when].filter(Boolean).join(' · ');
        const text = el('span', { class: 'player-row-text' },
            el('span', { class: 'player-row-title', text: title }),
            el('span', { class: 'player-row-sub', text: sub }));
        if (!entry.track) {
            return el('li', { class: 'player-row is-gone', title: 'No longer at this path in the library' },
                el('span', { class: 'player-row-main' }, el('span', { class: 'player-row-icon' }, icon('fa-ghost')), text));
        }
        return el('li', { class: 'player-row' },
            el('button', { type: 'button', class: 'player-row-main', title: 'Play from here', onclick: () => playTracks(playable, playable.indexOf(entry.track)) },
                el('span', { class: 'player-row-icon' }, icon('fa-music')), text),
            el('span', { class: 'player-row-meta', text: formatTime(entry.duration) }),
            trackActions(entry.track),
            el('button', { type: 'button', class: 'player-row-btn', title: 'Add to the queue', 'aria-label': `Add ${title} to the queue`, onclick: () => addTracks([entry.track]) },
                icon('fa-plus')));
    }

    async function loadHistory(view = historyView) {
        const list = $('playerHistoryList');
        if (!list) return;
        historyView = view;
        for (const [id, name] of [['playerHistoryRecent', 'recent'], ['playerHistoryTop', 'top'], ['playerHistoryNight', 'night']]) {
            $(id)?.classList.toggle('btn-primary', view === name);
            $(id)?.setAttribute('aria-pressed', String(view === name));
        }
        if ($('playerNight')) $('playerNight').hidden = view !== 'night';
        if (view === 'night') return loadNight();
        let rows;
        try {
            rows = view === 'top' ? (await api('/api/player/most-played?limit=200')).tracks : (await api('/api/player/history?limit=200')).plays;
        } catch (error) {
            if (!signedOut) list.replaceChildren(empty(error.message));
            return;
        }
        if (view !== historyView) return;
        $('playerHistoryClear').hidden = !rows.length;
        const playable = rows.filter((row) => row.track).map((row) => row.track);
        list.replaceChildren(...(rows.length ? rows.map((row, index) => historyRow(row, index, playable))
            : [empty('Nothing played yet. A track counts once you have heard half of it, or four minutes.')]));
    }

    // -----------------------------------------------------------------------------
    // Played, By time: turn a night into a playlist. Pick when, see what you heard
    // in the order you heard it (each song once, at its first play), then play it
    // again or save it as an M3U through the same route that saves the queue.
    // -----------------------------------------------------------------------------

    let nightTracks = [];
    let nightTimer = 0;

    // <input type="datetime-local"> speaks local time with no zone: "2026-12-01T18:00".
    const localInputValue = (date) => {
        const pad = (n) => String(n).padStart(2, '0');
        return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
    };

    // This evening from six, or last night's if it is not six yet.
    function defaultNight() {
        const now = new Date();
        const from = new Date(now);
        from.setHours(18, 0, 0, 0);
        if (from > now) from.setDate(from.getDate() - 1);
        $('playerNightFrom').value = localInputValue(from);
        $('playerNightTo').value = localInputValue(now);
    }

    function nightName() {
        const from = new Date($('playerNightFrom').value);
        // Built by hand: browsers disagree on whether "Sat 28 Nov" wants a comma.
        const part = (options) => from.toLocaleDateString('en-GB', options);
        const day = Number.isFinite(from.getTime())
            ? [part({ weekday: 'short' }), from.getDate(), part({ month: 'short' }), from.getFullYear()].join(' ')
            : '';
        return `Played ${day}`.trim();
    }

    function showNightSave(open) {
        $('playerNightSaveForm').hidden = !open;
        $('playerNightActions').hidden = open || !nightTracks.length;
        if (open) {
            $('playerNightName').value = nightName();
            $('playerNightName').focus();
            $('playerNightName').select();
        }
    }

    async function loadNight() {
        const list = $('playerHistoryList');
        $('playerHistoryClear').hidden = true;
        if (!$('playerNightFrom').value) defaultNight();
        const from = new Date($('playerNightFrom').value);
        const to = new Date($('playerNightTo').value);
        const summary = $('playerNightSummary');
        nightTracks = [];
        showNightSave(false);
        if (!Number.isFinite(from.getTime()) || !Number.isFinite(to.getTime()) || to <= from) {
            summary.textContent = 'Pick a start, and an end after it.';
            list.replaceChildren();
            return;
        }
        const query = new URLSearchParams({ since: from.toISOString(), until: to.toISOString() });
        let rows;
        try {
            rows = (await api(`/api/player/history?${query}`)).plays;
        } catch (error) {
            summary.textContent = '';
            if (!signedOut) list.replaceChildren(empty(error.message));
            return;
        }
        if (historyView !== 'night') return;
        const seen = new Set();
        const firsts = rows.filter((row) => !seen.has(row.path) && seen.add(row.path));
        nightTracks = firsts.filter((row) => row.track).map((row) => row.track);
        const gone = firsts.length - nightTracks.length;
        summary.textContent = firsts.length
            ? `${firsts.length} ${firsts.length === 1 ? 'song' : 'songs'}${gone ? `, ${gone} no longer in the library` : ''}`
            : '';
        showNightSave(false);
        const at = (stamp) => {
            const when = new Date(`${String(stamp || '').replace(' ', 'T')}Z`);
            return Number.isFinite(when.getTime()) ? when.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }) : '';
        };
        list.replaceChildren(...(firsts.length
            ? firsts.map((row, index) => historyRow({ ...row, heardAt: at(row.played_at) }, index, nightTracks))
            : [empty('Nothing played between those times.')]));
    }

    if ($('playerNight')) {
        const reload = () => { clearTimeout(nightTimer); nightTimer = setTimeout(() => loadHistory('night'), 300); };
        $('playerHistoryNight').addEventListener('click', () => loadHistory('night'));
        $('playerNightFrom').addEventListener('change', reload);
        $('playerNightTo').addEventListener('change', reload);
        $('playerNightPlay').addEventListener('click', () => { if (nightTracks.length) playTracks(nightTracks, 0); });
        if (currentUser()?.role === 'peon') $('playerNightSave').remove();
        else $('playerNightSave').addEventListener('click', () => showNightSave(true));
        $('playerNightSaveCancel').addEventListener('click', () => showNightSave(false));
        $('playerNightSaveForm').addEventListener('submit', (event) => {
            event.preventDefault();
            const name = $('playerNightName').value.trim();
            const button = $('playerNightSaveOk');
            if (!name || button.disabled || !nightTracks.length) return;
            button.disabled = true;
            guarded(async () => {
                try {
                    const made = await api('/api/player/queue-playlist', {
                        method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ name, paths: nightTracks.map((track) => track.path) }),
                    });
                    showNightSave(false);
                    toast(`Saved ${made.name} with ${made.entries} ${made.entries === 1 ? 'track' : 'tracks'}`);
                    playlistsLoaded = false;
                } finally {
                    button.disabled = false;
                }
            });
        });
    }

    if ($('playerHistoryList')) {
        $('playerHistoryRecent').addEventListener('click', () => loadHistory('recent'));
        $('playerHistoryTop').addEventListener('click', () => loadHistory('top'));
        $('playerHistoryClear').addEventListener('click', () => guarded(async () => {
            // Two presses, not a dialog: the first arms it, the second means it.
            const button = $('playerHistoryClear');
            if (button.dataset.armed !== '1') {
                button.dataset.armed = '1';
                button.textContent = 'Really clear?';
                setTimeout(() => { button.dataset.armed = ''; button.textContent = 'Clear'; }, 4000);
                return;
            }
            button.dataset.armed = ''; button.textContent = 'Clear';
            await api('/api/player/history', { method: 'DELETE' });
            toast('Play history cleared');
            await loadHistory();
        }));
    }

    // A download started from a search this player handed to the main app:
    // wait for it to land, then add it to the end of the queue. Half an hour
    // is long enough for a slow source and short enough not to wait for ever.
    const awaited = new Set();
    async function awaitDownload(jobId) {
        if (awaited.has(jobId)) return;
        awaited.add(jobId);
        toast('That download will join the queue when it lands');
        const giveUpAt = Date.now() + 30 * 60 * 1000;
        try {
            while (Date.now() < giveUpAt) {
                await new Promise((resolve) => setTimeout(resolve, 3000));
                let data;
                try { data = await api(`/api/player/job-track?job_id=${encodeURIComponent(jobId)}`); } catch { if (signedOut) return; continue; }
                if (data.state === 'ready') { addTracks([data.track]); return; }
                if (data.state === 'failed') { toast('That download did not make it, so nothing was added'); return; }
            }
        } finally { awaited.delete(jobId); }
    }

    // One library track from the main app (its lyric search): played now, or
    // added to the end of the queue without interrupting what is playing.
    async function takeTrack(path, add) {
        await guarded(async () => {
            const { track } = await api(`/api/player/track?path=${encodeURIComponent(path)}`);
            if (add) addTracks([track]);
            else await playTracks([track]);
        });
    }

    // A playlist named in the address (/player?playlist=Playlists/Foo.m3u) plays
    // on arrival: how the main app hands one over when no player is open yet.
    // ?track= (and &add=1) does the same for a single track.
    async function playRequestedPlaylist() {
        const params = new URLSearchParams(location.search);
        const path = params.get('playlist');
        const track = params.get('track');
        if (!path && !track) return;
        history.replaceState(null, '', location.pathname);
        if (path) await guarded(async () => playTracks(await playlistTracks(path)));
        else await takeTrack(track, params.get('add') === '1');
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
            if (message.type === 'play-track' && message.path) takeTrack(String(message.path), message.add === true);
            if (message.type === 'queue-job' && message.job_id) awaitDownload(String(message.job_id));
        });
    } catch { /* no BroadcastChannel: the address route still works */ }


    // =============================================================================
    // Panel modes, the library toggle, fitting a phone
    // =============================================================================

    const pillGroup = $('playerModePills');
    const pillIndicator = pillGroup.querySelector('.pill-indicator');
    if (offline) {
        for (const panel of document.querySelectorAll('.player-mode:not([data-mode="saved"])')) {
            panel.prepend(el('p', { class: 'np-offline-note player-empty', text: 'You are offline. Saved music is under Saved.' }));
        }
    }

    const currentMode = () => activeMode;

    function moveIndicator() {
        const active = pillGroup.querySelector('.pill.active');
        if (!active || !active.offsetWidth) return;
        pillIndicator.style.width = `${active.offsetWidth}px`;
        pillIndicator.style.height = `${active.offsetHeight}px`;
        pillIndicator.style.transform = `translate(${active.offsetLeft}px, ${active.offsetTop}px)`;
    }

    function showMode(mode) {
        pauseIndexRetry();
        activeMode = mode;
        for (const pill of pillGroup.querySelectorAll('.pill')) {
            pill.classList.toggle('active', pill.dataset.value === mode);
        }
        for (const panel of document.querySelectorAll('.player-mode')) {
            panel.hidden = panel.dataset.mode !== mode;
        }
        moveIndicator();
        if (!isOffline()) {
            const retried = retryIndex();
            if (mode === 'browse' && offline && !browseLoaded && !retried) loadFolder(currentFolder);
            if (mode === 'search' && !window.matchMedia('(pointer: coarse)').matches) $('playerSearch').focus();
            if (mode === 'playlists' && !playlistsLoaded) loadPlaylists();
            if (mode === 'history') loadHistory();
        }
        onShowMode(mode);
    }

    for (const pill of pillGroup.querySelectorAll('.pill')) {
        pill.addEventListener('click', () => showMode(pill.dataset.value));
    }

    window.addEventListener('resize', moveIndicator);
    if (!offline) {
        window.addEventListener('offline', pauseIndexRetry);
        window.addEventListener('online', retryIndex);
    }

    function setLibraryVisible(visible) {
        libraryVisible = visible;
        scheduleIndexRetry();
        shell.classList.toggle('library-hidden', !visible);
        $('playerLibraryToggle').setAttribute('aria-pressed', String(visible));
        storageSet('mg_player_library', visible ? '1' : '0');
        onVisibilityChange();
        requestAnimationFrame(moveIndicator);
    }

    $('playerLibraryToggle').addEventListener('click', () => {
        setLibraryVisible(shell.classList.contains('library-hidden'));
    });


    // Saved markers on the rows already drawn, after a save or a removal,
    // without fetching the view again.
    function refreshSavedMarks() {
        if (!saveTracks) return;
        for (const row of document.querySelectorAll('.player-list .player-row')) {
            const track = rowTracks.get(row);
            if (!track || isSaved(track.path) === row.classList.contains('is-saved')) continue;
            row.classList.toggle('is-saved', isSaved(track.path));
            row.querySelector('.np-save-btn, .np-saved-mark')?.replaceWith(saveCell(track));
        }
    }

    return {
        setVisible: setLibraryVisible, showMode, loadFolder, playRequestedPlaylist, refreshSavedMarks,
        currentMode,
        pauseIndexRetry,
        reconnected: () => showMode(currentMode()),
        refreshPlaylists: () => { playlistsLoaded = false; if (!$('playerPlaylistList').closest('.player-mode').hidden) loadPlaylists(); },
        refreshHistory: () => { if ($('playerHistoryList') && !$('playerHistoryList').closest('.player-mode').hidden) loadHistory(); },
    };
}

export {
    $, withRoot, storageGet, storageSet, currentUser, api, OfflineError, ensurePlaybackCookie, fileStem, streamUrl, streamUrlFor, offlineUrl, artUrl,
    el, icon, formatTime, toast, getStreamQuality, setStreamQuality, getOfflineQuality, setOfflineQuality, reducedFormat, streamedFormatOf, filterArtists, onSignedOut,
    notReadyText,
};
