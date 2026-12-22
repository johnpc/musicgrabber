// MusicGrabber's native player. Browser decoding, real EQ, and audio-driven visuals.
// Signing in comes first: it may be finishing a single sign-on before anyone reads who is signed in.
import { initSignIn } from './player-signin.js';
import { $, api, withRoot, storageGet, storageSet, currentUser, ensurePlaybackCookie, fileStem, streamUrl, offlineUrl, artUrl, el, icon, toast, initLibrary, getStreamQuality, setStreamQuality, streamedFormatOf, getOfflineQuality, reducedFormat } from './player-library.js';
import { PlayerQueue, MAX_QUEUE } from './player-queue.mjs';
import { GaplessAudio } from './player-audio.mjs';
import { SavedStore, Outbox, idbBackend } from './player-store.mjs';
import { SaveQueue, queueSaveOrder, estimateBytes, fitInRoom } from './player-saved.mjs';
import { canSave, standalone, isOffline, onConnectivity, initConnectivity, registerWorker, initInstall, askToKeepStorage, checkServer } from './player-app.js';
import { initSavedView, capBytes, formatBytes } from './player-saved-view.js';
import { initTrackRepair } from './player-repair.js';
import { initLyrics } from './player-lyrics.mjs';

const user = currentUser();
const preferenceKey = `mg_native_player_${user?.id || user?.username || 'default'}`;
// Saved music and the plays waiting for a signal, per account, on this device.
// Opened before the queue is restored, so its saved markers are right at once.
let saved = null;
let outbox = null;
if (canSave) {
    const backend = idbBackend();
    try {
        saved = await new SavedStore(backend, user?.id || user?.username || 'default').load();
        outbox = new Outbox(backend, user?.id || user?.username || 'default');
    } catch (error) {
        console.warn('Saved music is unavailable in this browser', error);
        saved = null;
    }
}
const isSaved = path => Boolean(saved?.has(path));
const queue = new PlayerQueue();
// Offline, only what is saved can play; Next and the end of a song skip the rest.
queue.playable = track => !isOffline() || isSaved(track.path);
const audio = new GaplessAudio($('nativeAudio'), {
    urlFor: streamUrl, authorise: ensurePlaybackCookie, nextTrack: () => queue.peekNext(true), warning: toast,
    local: track => (saved?.has(track.path) ? saved.get(track.path) : Promise.resolve(null)),
});
const saver = saved ? new SaveQueue({
    store: saved, urlFor: offlineUrl, authorise: ensurePlaybackCookie, capBytes,
    online: () => !isOffline(),
    loadCover: async (track, signal) => {
        const timeout = AbortSignal.timeout?.(4000);
        const response = await fetch(artUrl(track), { cache: 'reload', signal: timeout ? AbortSignal.any?.([signal, timeout]) || signal : signal });
        if (!response.ok || !response.headers.get('content-type')?.startsWith('image/')) return null;
        const limit = 1024 ** 2;
        if (Number(response.headers.get('content-length')) > limit) return null;
        const cover = await response.blob();
        return cover.size <= limit ? cover : null;
    },
}) : null;
saver?.addEventListener('updated', event => audio.savedCopyUpdated(event.detail));
let prefs = {};
try { prefs = JSON.parse(storageGet(preferenceKey) || '{}') || {}; } catch { /* fresh settings */ }
const clamp = (value, min, max, fallback = min) => Number.isFinite(Number(value)) ? Math.max(min, Math.min(max, Number(value))) : fallback;
let volume = clamp(prefs.volume, 0, 1, .8);
let muted = false;
let visualEnabled = prefs.visualEnabled !== false;
let visualMode = ['spectrum', 'waveform', 'milkdrop'].includes(prefs.visualMode) ? prefs.visualMode : 'spectrum';
let lyricsOpen = false;
const lyrics = initLyrics({
    panel: $('nativeLyrics'), transcript: $('nativeLyricsTranscript'),
    status: $('nativeLyricsStatus'), follow: $('nativeLyricsFollow'),
    load: (track, signal) => api(`/api/player/track/lyrics?path=${encodeURIComponent(track.path)}`, { signal }),
    position: playbackPosition,
    seek: seekToLyric,
});
let eqEnabled = prefs.eqEnabled === true;
const frequencies = [60, 170, 310, 600, 1000, 3000, 6000, 12000, 14000, 16000];
let eqValues = frequencies.map((_, i) => clamp(prefs.eq?.[i], -12, 12, 0));
let preampDb = clamp(prefs.preamp, -12, 6, 0);
let queueDock = prefs.queueDock === 'below' ? 'below' : 'side';
let queueWidth = Number(prefs.queueWidth) > 0 && Number.isFinite(Number(prefs.queueWidth)) ? Number(prefs.queueWidth) : null;
let audioContext, preamp, headroom, master, analyser, channelAnalysers;
let filters = [];
let trackSerial = 0;
let seeking = false;
let frame = 0;
let lastFrame = 0;
let milkdrop = null;
let milkdropLoad = null;
let presets = [];
let presetIndex = -1;
let presetBusy = false;
let presetChangedAt = 0;
let visualCanvas = $('nativeVisualiser');
let drawing = visualCanvas.getContext('2d');
let frequencyData, waveformData, channelData;
const peaks = new Float32Array(64);
const barLevels = new Float32Array(64);
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
// The scrolling now-playing title (fitTitle).
const TITLE_HOLD_MS = 3000;
const TITLE_END_MS = 1200;
const TITLE_FLICK_MS = 400;
const TITLE_PX_PER_SECOND = 40;
let titleScroll = null;
let titleFitted = '';
let visualWanted = false;
let loadingTrack = false;
let lastLoadFailed = false;
// Where a restored or interrupted track should pick up, for the entry it names.
let resumePoint = null;
// Set when the phone, not the listener, stopped the music (lock screen, a call).
let interrupted = false;
// The <audio> element carrying the mix out while the lock-screen route is in
// use, null while it goes straight to the speakers (see routeOutput).
let sinkElement = null;
let sinkNode = null;
let sinkAudio = null;
// Read on arrival: a ?playlist= hand-over clears the address before the first tap builds the audio.
const playerOptions = new URLSearchParams(location.search);
const sinkChoice = playerOptions.get('sink');
const mediaSessionMode = playerOptions.get('media-session');
const androidDevice = navigator.userAgentData?.platform === 'Android' || /Android/i.test(navigator.userAgent);
const mediaSessionCompanion = $('nativeMediaSessionCompanion');
// Give Chrome one regular media element playing the actual songs. Switching
// from a stream to decoded buffers removes the element Chrome was following.
// Keep the old MediaStream route available for comparison and other platforms.
const androidPlayer = androidDevice && !sinkChoice && !mediaSessionMode;
const touchDevice = androidDevice || matchMedia('(pointer: coarse)').matches;
// At 900px and under the speaker opens a vertical volume slider instead of
// muting, and the mute button lives inside it. Keep in step with player2.css.
const compactControls = matchMedia('(max-width: 900px)');
const lockScreenKey = 'mg_player_lock_screen';
const canStayAwake = touchDevice && typeof navigator.wakeLock?.request === 'function';
const screenModes = {
    lock: { label: 'Lock', icon: 'fa-lock', next: 'unlock' },
    unlock: { label: 'Unlock', icon: 'fa-unlock', next: canStayAwake ? 'awake' : 'lock' },
    awake: { label: 'Always On', icon: 'fa-sun', next: 'lock' },
};
const savedScreen = storageGet(lockScreenKey);
let screenMode = savedScreen === 'awake' && canStayAwake ? 'awake'
    : savedScreen === '0' || !touchDevice ? 'unlock' : 'lock';
let screenLock = null;
let requestingLock = false;
let wakeFailed = false;
const queueKey = `${preferenceKey}_queue`;
const placeKey = `${preferenceKey}_queue_place`;
let queueSaveTimer = 0;
const similarMixUrl = '/api/player/similar-mixes';
const mixPollInterval = 4000;
let similarMix = null;
let mixCreation = null;
let mixPollTimer;
let mixPollRequest;
let mixPageActive = true;

function remember() {
    storageSet(preferenceKey, JSON.stringify({ volume, visualEnabled, visualMode, eqEnabled, eq: eqValues, preamp: preampDb, queueDock, queueWidth }));
}

// The queue outlives a reload: an accidental refresh, or a phone throwing the
// tab away behind a lock screen, comes back paused where it was.
// The place is kept apart from the list: it is saved every few seconds, and
// rewriting the entire queue each time to move one number would be rude.
function rememberPlace() {
    if (!queue.tracks.length) return;
    const position = resumePoint?.track === queue.current ? resumePoint.position : audio.track && audio.track === queue.current ? audio.currentTime : 0;
    storageSet(placeKey, JSON.stringify({ index: queue.index, position }));
    sharePlace(position);
}

// Carry on across devices: where this player is, kept on MusicGrabber for the
// account (GET/PUT /api/player/resume), so the app or another browser can offer to
// carry on from here. At most every 15 seconds while playing, at once on a pause,
// a new queue, or leaving the page.
const deviceId = storageGet('mg_device_id') || (() => {
    const id = crypto.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    storageSet('mg_device_id', id);
    return id;
})();
let placeShareAt = 0;
let queueUnshared = true;
// Only once something has played here: opening the page and glancing away must not
// overwrite where the phone got to with this browser's place from last week.
let playedHere = false;

function sharePlace(position, { now = false } = {}) {
    const track = queue.current;
    if (!playedHere || !track?.path || isOffline()) return;
    if (!now && !queueUnshared && Date.now() - placeShareAt < 15000) return;
    // Library paths only: anything else is not ours to hand to another player.
    const shareable = queue.tracks.filter(t => typeof t?.path === 'string' && t.path && !/^[a-z]+:/i.test(t.path));
    const body = { device_id: deviceId, device: 'Web player', path: track.path, position_ms: Math.round(Math.max(0, position) * 1000) };
    const withQueue = queueUnshared;
    if (withQueue) {
        body.queue = shareable.slice(0, MAX_QUEUE).map(t => t.path);
        body.index = Math.max(0, body.queue.indexOf(track.path));
    }
    placeShareAt = Date.now();
    queueUnshared = false;
    storageSet('mg_place_shared_at', String(placeShareAt));
    api('/api/player/resume', {
        method: 'PUT', keepalive: true, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    }).catch(() => { if (withQueue) queueUnshared = true; });
}

function sharePlaceNow() {
    const position = resumePoint?.track === queue.current ? resumePoint.position : audio.track && audio.track === queue.current ? audio.currentTime : 0;
    sharePlace(position, { now: true });
}

/** If another player was used more recently, offer to carry on from there. Never plays by itself. */
async function offerCarryOn() {
    if (isOffline()) return;
    let place;
    try { place = (await api('/api/player/resume')).resume; } catch { return; }
    if (!place || place.device_id === deviceId || !audio.paused) return;
    if (Date.parse(place.updated_at) <= (Number(storageGet('mg_place_shared_at')) || 0)) return;
    const at = Math.floor(place.position_ms / 1000);
    const clock = `${Math.floor(at / 60)}:${String(at % 60).padStart(2, '0')}`;
    $('nativeCarryOnText').textContent = `Carry on from ${place.device || 'another player'}: ${place.track.title || fileStem(place.track.path)} at ${clock}?`;
    const card = $('nativeCarryOn');
    card.hidden = false;
    $('nativeCarryOnDismiss').onclick = () => { card.hidden = true; };
    $('nativeCarryOnPlay').onclick = () => {
        card.hidden = true;
        clearSimilarMix();
        queue.replace(place.queue, place.index);
        resumePoint = { track: queue.current, position: place.position_ms / 1000 };
        queueUnshared = true;
        renderCurrent(); renderQueue(); rememberQueue();
        togglePlay();
    };
}

function rememberQueue() {
    clearTimeout(queueSaveTimer); queueSaveTimer = 0;
    if (!queue.tracks.length) { storageSet(queueKey, ''); storageSet(placeKey, ''); return; }
    const mix = similarMix && { ...similarMix, seen: [...similarMix.seen] };
    storageSet(queueKey, JSON.stringify({ tracks: queue.tracks, shuffle: queue.shuffle, repeat: queue.repeat, mix }));
    queueUnshared = true;
    rememberPlace();
}

function rememberQueueSoon() {
    if (!queueSaveTimer) queueSaveTimer = setTimeout(rememberQueue, 400);
}

function restoreQueue() {
    let stored, place;
    try { stored = JSON.parse(storageGet(queueKey) || 'null'); place = JSON.parse(storageGet(placeKey) || 'null') || {}; } catch { return; }
    const tracks = Array.isArray(stored?.tracks) ? stored.tracks.filter(track => track && typeof track.path === 'string') : [];
    if (!tracks.length) return;
    const dropped = queue.replace(tracks, clamp(place.index, 0, tracks.length - 1, 0));
    if (stored.mix?.id && Array.isArray(stored.mix.seen)) {
        const seedPath = stored.mix.seen[0];
        const seed = tracks.find(track => track.path === seedPath);
        similarMix = {
            ...stored.mix, seen: new Set(stored.mix.seen),
            seedLabel: stored.mix.seedLabel || (seed ? mixSeedLabel(seed) : seedPath ? fileStem(seedPath) : ''),
        };
        scheduleMixPoll();
    }
    if (stored.shuffle === true) queue.setShuffle(true);
    if (['all', 'one'].includes(stored.repeat)) queue.repeat = stored.repeat;
    const position = Number(place.position);
    if (position > 0) resumePoint = { track: queue.current, position };
    showQueueModes();
    renderCurrent(); renderQueue();
    status('PRESS PLAY TO CARRY ON');
    if (dropped) {
        toast(`Your saved queue exceeded the ${MAX_QUEUE}-track limit. Kept ${queue.tracks.length} tracks and your place.`);
        rememberQueueSoon();
    }
}

function showQueueModes() {
    $('nativeShuffle').setAttribute('aria-pressed', String(queue.shuffle));
    const label = `Repeat ${queue.repeat}`;
    $('nativeRepeat').title = label;
    $('nativeRepeat').setAttribute('aria-label', label);
    $('nativeRepeat').setAttribute('aria-pressed', String(queue.repeat !== 'off'));
    $('nativeRepeatOne').hidden = queue.repeat !== 'one';
}

// Our own scrobbling. A track counts once it has been heard for half its
// length or four minutes (and is over thirty seconds long), which is the rule
// everybody else settled on. Time is counted while it plays, so skipping to
// the last ten seconds does not make a listen of it.
let listen = { track: null, seconds: 0, reported: false };

function beginListen(track) { listen = { track, seconds: 0, reported: false }; }

setInterval(() => {
    if (!listen.track || listen.reported || listen.track !== queue.current || audio.paused || loadingTrack) return;
    listen.seconds += 1;
    const duration = listen.track.duration || (Number.isFinite(audio.duration) ? audio.duration : 0);
    if (duration <= 30 || listen.seconds < Math.min(240, duration / 2)) return;
    listen.reported = true;
    reportPlay({ path: listen.track.path, listened_seconds: listen.seconds, duration });
}, 1000);

// One play to the server: 'sent', 'drop' (refused for good, say the file has
// left the library), or 'retry' (no signal, the server busy, or signed out).
async function postPlay(play) {
    const token = storageGet('sessionToken') || '';
    let response;
    try {
        response = await fetch(withRoot('/api/player/played'), {
            method: 'POST', body: JSON.stringify(play), signal: AbortSignal.timeout?.(8000),
            headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
        });
    } catch { return 'retry'; }
    if (response.ok) return 'sent';
    return response.status >= 500 || response.status === 401 || response.status === 429 ? 'retry' : 'drop';
}

// A play heard with no signal waits in the outbox with the moment it counted,
// and goes once there is one; the server backdates it to then.
async function reportPlay(play) {
    play = { ...play, played_at: Date.now() / 1000 };
    const outcome = isOffline() ? 'retry' : await postPlay(play);
    if (outcome === 'sent') { library.refreshHistory(); flushPlays(); return; }
    if (outcome === 'retry' && outbox) {
        try { await outbox.add(play); } catch { /* a missed scrobble is not worth interrupting the music for */ }
    }
}

async function flushPlays() {
    if (!outbox || isOffline()) return;
    try {
        const before = (await outbox.list()).length;
        if (!before) return;
        await outbox.flush(item => postPlay({ path: item.path, listened_seconds: item.listened_seconds, duration: item.duration, played_at: item.played_at }));
        if ((await outbox.list()).length < before) library.refreshHistory();
    } catch { /* tried; the next signal tries again */ }
}

// Saving music onto this device. Explicit only: nothing downloads unless asked.
let askedToKeep = false;
function saveTracks(tracks) {
    if (!saver) { toast('Saving music needs MusicGrabber on an HTTPS address.'); return; }
    if (isOffline()) { toast('You are offline. Saving has to wait for a signal.'); return; }
    if (!askedToKeep) { askedToKeep = true; askToKeepStorage(); }
    const added = saver.add(tracks);
    if (added) renderQueue();
    if (added) toast(`Saving ${added} ${added === 1 ? 'track' : 'tracks'} on this device`);
    else toast(tracks.length === 1 ? 'Already saved on this device' : 'Those are already saved on this device');
}

// After a save or a removal: markers on the queue, the library, the playing
// track, and the Saved view itself.
function savedChanged() {
    renderQueue();
    library.refreshSavedMarks();
    syncSaveTrack();
    if (library.currentMode() === 'saved') savedView.render();
    renderArtwork(queue.current);
    audio.refreshNext();
}

function syncSaveTrack() {
    const button = $('nativeSaveTrack');
    const track = queue.current;
    button.hidden = !saver;
    const done = Boolean(track && isSaved(track.path));
    button.disabled = !track || done || isOffline();
    button.replaceChildren(icon(done ? 'fa-circle-check' : 'fa-download'));
    const label = done ? 'Saved on this device' : 'Save this track on this device';
    button.title = label;
    button.setAttribute('aria-label', label);
}

// The whole queue onto this device in one press, from the playing track on and
// then round to the start, so what plays next is safe first. If the lot will
// not fit in the room left, a dialog says so first and offers what does. The
// tracks are taken on the press, so the queue moving on changes nothing.
let savingToDevice = null;

const queueToSave = () => queueSaveOrder(queue.tracks, queue.index, path => isSaved(path) || Boolean(saver?.isQueued(path)));
const offlineEstimate = track => estimateBytes(track, reducedFormat(track, getOfflineQuality())?.kbps ?? null);

function syncQueueDevice() {
    const button = $('nativeQueueDevice');
    button.hidden = !saver;
    if (!saver) return;
    const allSaved = queue.tracks.length > 0 && queue.tracks.every(track => isSaved(track.path));
    button.disabled = !queue.tracks.length || isOffline() || !queueToSave().length;
    const label = allSaved ? 'Everything in the queue is saved on this device' : 'Save the queue on this device';
    button.replaceChildren(icon(allSaved ? 'fa-circle-check' : 'fa-download'), el('span', { text: allSaved ? 'Saved' : 'Save to device' }));
    button.title = label;
    button.setAttribute('aria-label', label);
}

function saveQueueToDevice() {
    const dialog = $('nativeQueueRoomDialog');
    if (!saver || dialog.open) return;
    if (isOffline()) { toast('You are offline. Saving has to wait for a signal.'); return; }
    const tracks = queueToSave();
    if (!tracks.length) { toast('Everything in the queue is saved on this device, or on its way'); return; }
    const { fits, needed, room } = fitInRoom(tracks, capBytes() - saver.estimatedUsage(offlineEstimate), offlineEstimate);
    if (fits.length === tracks.length) { saveTracks(tracks); return; }
    savingToDevice = fits;
    const size = `${tracks.length === 1 ? 'The remaining track needs' : `The remaining ${tracks.length} tracks need`} about ${formatBytes(needed)}`;
    $('nativeQueueRoomText').textContent = fits.length
        ? `${size}, and there is about ${formatBytes(room)} of room left. The first ${fits.length} should fit. For more, raise Room for under Saved.`
        : `${size}, and there is ${room ? `only about ${formatBytes(room)}` : 'no room'} left. Remove some saved music, or raise Room for under Saved.`;
    $('nativeQueueRoomOk').hidden = !fits.length;
    $('nativeQueueRoomOk').textContent = fits.length === 1 ? 'Save the first one' : `Save the first ${fits.length}`;
    $('nativeQueueRoomCancel').textContent = fits.length ? 'Cancel' : 'Close';
    dialog.showModal();
}

function closeQueueRoom() {
    savingToDevice = null;
    const dialog = $('nativeQueueRoomDialog');
    if (dialog.open) {
        dialog.close();
        $('nativeQueueDevice')?.focus();
    }
}

function confirmQueueRoom() {
    const tracks = savingToDevice;
    closeQueueRoom();
    if (tracks?.length) saveTracks(tracks);
}

// The queue, saved as a new playlist. The paths are taken when the dialog
// opens, so the queue moving on whilst a name is typed changes nothing, which
// is what the browser's own prompt box used to give us by freezing the page.
let savingQueue = null;

function showQueueSaveError(message) {
    $('nativeQueueSaveError').textContent = message;
    $('nativeQueueSaveError').hidden = !message;
}

function saveQueueAsPlaylist() {
    const dialog = $('nativeQueueSaveDialog');
    if (dialog.open || !queue.tracks.length) return;
    if (!savingQueue) {
        savingQueue = { paths: queue.tracks.map(track => track.path), busy: false };
        const count = savingQueue.paths.length;
        $('nativeQueueSaveCount').textContent = `${count} ${count === 1 ? 'track' : 'tracks'}`;
        showQueueSaveError('');
        $('nativeQueueSaveName').value = '';
        $('nativeQueueSaveOk').disabled = true;
    }
    dialog.showModal();
}

function closeQueueSave() {
    if (!savingQueue?.busy) savingQueue = null;
    const dialog = $('nativeQueueSaveDialog');
    if (dialog.open) {
        dialog.close();
        $('nativeQueueSave')?.focus();
    }
}

async function confirmSaveQueue() {
    const dialog = $('nativeQueueSaveDialog');
    const input = $('nativeQueueSaveName');
    const submit = $('nativeQueueSaveOk');
    const name = input.value.trim();
    if (!dialog.open || !savingQueue || savingQueue.busy || !name) return;
    savingQueue.busy = true;
    input.readOnly = true;
    submit.disabled = true;
    showQueueSaveError('');
    let made;
    try {
        made = await api('/api/player/queue-playlist', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name, paths: savingQueue.paths }) });
    } catch (error) {
        const message = error.message || 'Could not save the playlist';
        if (dialog.open) {
            showQueueSaveError(message);
            submit.disabled = false;
            input.focus();
        } else {
            toast(message);
        }
        return;
    } finally {
        savingQueue.busy = false;
        input.readOnly = false;
        if (!dialog.open) savingQueue = null;
    }
    closeQueueSave();
    toast(`Saved ${made.name} with ${made.entries} ${made.entries === 1 ? 'track' : 'tracks'}${made.skipped ? `; ${made.skipped} no longer in the library` : ''}`);
    library.refreshPlaylists();
}

// Pin the selected track when the picker opens, even if playback moves on.
let picking = null;

function closePlaylistPicker() {
    if (!picking) return;
    const { trigger } = picking;
    picking = null;
    $('nativePlaylistPicker').hidden = true;
    (trigger?.isConnected ? trigger : $('nativeAddToPlaylist'))?.focus();
}

function pickPlaylist(playlist, button) {
    if (picking.busy) return;
    picking.choice = playlist;
    for (const other of $('nativePlaylistPickerList').querySelectorAll('[aria-pressed]')) other.setAttribute('aria-pressed', String(other === button));
    $('nativePlaylistPickerOk').disabled = false;
}

function pickerRow(playlist) {
    const bits = playlist.watched
        ? ['Watched, so rebuilt on every refresh']
        : [`${playlist.entries} ${playlist.entries === 1 ? 'track' : 'tracks'}`, playlist.folder].filter(Boolean);
    const button = el('button', { type: 'button', class: 'player-row-main', 'aria-pressed': 'false', disabled: playlist.watched,
        title: playlist.watched ? 'A watched playlist is rewritten on every refresh, so it cannot take extra tracks' : undefined },
        el('span', { class: 'player-row-icon' }, icon(playlist.watched ? 'fa-eye' : 'fa-list')),
        el('span', { class: 'player-row-text' },
            el('span', { class: 'player-row-title', text: playlist.name }),
            el('span', { class: 'player-row-sub', text: bits.join(' · ') })));
    button.addEventListener('click', () => pickPlaylist(playlist, button));
    button.addEventListener('dblclick', () => { if (!playlist.watched) confirmAddToPlaylist(); });
    return el('li', { class: 'player-row' }, button);
}

async function openPlaylistPicker(track, trigger) {
    if (!track || picking || isOffline() || user?.role === 'peon') return;
    const picker = { track, trigger, choice: null, busy: false };
    picking = picker;
    const list = $('nativePlaylistPickerList');
    $('nativePlaylistPickerTrack').textContent = `${trackName(track)}${track.artist ? ` · ${track.artist}` : ''}`;
    $('nativePlaylistPickerOk').disabled = true;
    list.replaceChildren(el('li', { class: 'player-empty', text: 'Fetching playlists...' }));
    $('nativePlaylistPicker').hidden = false;
    $('nativePlaylistPickerCancel').focus();
    let data;
    try { data = await api('/api/player/playlists'); } catch (error) {
        if (picking === picker) list.replaceChildren(el('li', { class: 'player-empty', text: error.message || 'Could not fetch the playlists' }));
        return;
    }
    if (picking !== picker) return;
    // One filed outside the playlist folders is played but never written to.
    const mine = data.playlists.filter(playlist => playlist.editable !== false);
    list.replaceChildren(...(mine.length
        ? mine.map(pickerRow)
        : [el('li', { class: 'player-empty', text: 'No playlists yet. Save the queue as one first, then come back.' })]));
    list.querySelector('.player-row-main:not(:disabled)')?.focus();
}

async function confirmAddToPlaylist() {
    const picker = picking;
    if (!picker?.choice || picker.busy) return;
    const { track, choice } = picker;
    picker.busy = true;
    $('nativePlaylistPickerOk').disabled = true;
    try {
        const made = await api('/api/player/playlist-add', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path: choice.path, track: track.path }) });
        toast(made.added ? `Added ${trackName(track)} to ${made.name}` : `${trackName(track)} is already in ${made.name}`);
        if (made.added) library.refreshPlaylists();
        if (picking === picker) closePlaylistPicker();
    } catch (error) {
        toast(error.message || 'Could not add to the playlist');
        if (picking === picker) $('nativePlaylistPickerOk').disabled = false;
    } finally {
        picker.busy = false;
    }
}

function clock(seconds) {
    const value = Math.max(0, Math.floor(seconds || 0));
    const hours = Math.floor(value / 3600);
    return `${hours ? `${hours}:` : ''}${hours ? String(Math.floor(value / 60) % 60).padStart(2, '0') : Math.floor(value / 60)}:${String(value % 60).padStart(2, '0')}`;
}

function status(message) { $('nativeStatus').textContent = message; }

// Chrome on Android needs a regular media element to show the music session
// when the gapless mix leaves through a MediaStream.
function playMediaSessionCompanion() {
    const enabled = 'mediaSession' in navigator && mediaSessionMode !== 'off'
        && (mediaSessionMode === 'companion' || (androidDevice && sinkElement));
    if (!enabled) {
        pauseMediaSessionCompanion();
        return;
    }
    if (mediaSessionCompanion.paused) mediaSessionCompanion.play().catch(() => {});
}

// Our own pauses of the companion, told apart from the system's.
let pausingCompanion = false;
// The music stopped because the system stopped the companion.
let pausedWithCompanion = false;

function pauseMediaSessionCompanion() {
    if (mediaSessionCompanion.paused) return;
    pausingCompanion = true;
    mediaSessionCompanion.pause();
}

// Swiping the lock-screen notification away (or a call taking the audio)
// pauses the companion, not the Web Audio mix. Left alone, the music plays on
// with no session, Android stops treating the tab as playing, and it dies a
// few minutes later. So the music follows: paused with it, and resumed only if
// the system starts the companion again by itself, as it does after a call.
mediaSessionCompanion.addEventListener('pause', () => {
    if (pausingCompanion) { pausingCompanion = false; return; }
    if (audio.paused || loadingTrack) return;
    pausedWithCompanion = true;
    audio.pause();
});
mediaSessionCompanion.addEventListener('play', () => {
    if (!pausedWithCompanion) return;
    pausedWithCompanion = false;
    if (audio.paused && queue.current) resumeInterrupted(true);
});

// Initialised synchronously in the user gesture, before any authenticated fetch.
function ensureAudio() {
    if (!audioContext) {
        const AudioContext = window.AudioContext || window.webkitAudioContext;
        if (!AudioContext) throw new Error('This browser does not support Web Audio. Try the Winamp player or a current browser.');
        audioContext = new AudioContext();
        preamp = audioContext.createGain();
        headroom = audioContext.createGain();
        master = audioContext.createGain();
        analyser = audioContext.createAnalyser();
        analyser.fftSize = 4096;
        analyser.smoothingTimeConstant = .78;
        frequencyData = new Uint8Array(analyser.frequencyBinCount);
        waveformData = new Uint8Array(analyser.fftSize);
        filters = frequencies.map(frequency => {
            const filter = audioContext.createBiquadFilter();
            filter.type = 'peaking';
            filter.frequency.value = frequency;
            filter.Q.value = 1.1;
            return filter;
        });
        audio.connect(audioContext, preamp);
        let tail = preamp;
        for (const node of [...filters, headroom, master, analyser]) {
            tail.connect(node);
            tail = node;
        }
        routeOutput();
        const splitter = audioContext.createChannelSplitter(2);
        master.connect(splitter);
        channelAnalysers = [0, 1].map(channel => {
            const node = audioContext.createAnalyser();
            node.fftSize = 256;
            splitter.connect(node, channel);
            return node;
        });
        channelData = new Float32Array(256);
        updateEQ();
        updateVolume();
        audioContext.addEventListener('statechange', () => { handleInterruption(); syncVisuals(); });
    }
    if (sinkElement?.paused) sinkElement.play().catch(() => {});
    return audioContext.state === 'suspended' ? audioContext.resume() : Promise.resolve();
}

// On Android the padlock keeps each song on nativeAudio. Other touch
// devices send the finished mix through a MediaStream to a second <audio>
// element to keep gapless playback alive. On some phones that route
// is the very thing that stutters (Chrome on Android plays it through its
// WebRTC call audio; one cut out for a second every five), so the Lock screen
// button turns it off for that device. ?sink=direct and ?sink=element still
// override everything, to tell the two apart or hear the phone route on a desktop.
function wantsSink() {
    if (sinkChoice === 'element') return true;
    if (sinkChoice === 'direct') return false;
    return screenMode === 'lock';
}

// Rewired as it plays, so the button needs no reload and no lost place.
function routeOutput() {
    if (!audioContext) return;
    const useSink = !androidPlayer && wantsSink() && Boolean(audioContext.createMediaStreamDestination);
    if (useSink && !sinkNode) {
        sinkNode = audioContext.createMediaStreamDestination();
        sinkAudio = new Audio();
        sinkAudio.srcObject = sinkNode.stream;
    }
    try { master.disconnect(audioContext.destination); } catch { /* was not connected */ }
    if (sinkNode) try { master.disconnect(sinkNode); } catch { /* was not connected */ }
    if (useSink) {
        master.connect(sinkNode);
        sinkElement = sinkAudio;
        if (!audio.paused) sinkElement.play().catch(() => {});
    } else {
        master.connect(audioContext.destination);
        sinkAudio?.pause();
        sinkElement = null;
    }
}

function syncLockScreen() {
    const button = $('nativeLockScreen');
    button.hidden = !touchDevice && !sinkChoice;
    const mode = screenModes[sinkChoice ? (wantsSink() ? 'lock' : 'unlock') : screenMode];
    const label = wakeFailed ? 'Always On unavailable' : mode.label;
    button.querySelector('i').className = 'fa-solid ' + (wakeFailed ? 'fa-circle-exclamation' : mode.icon);
    button.querySelector('span').textContent = label;
    button.dataset.mode = screenMode;
    button.disabled = Boolean(sinkChoice) || (androidPlayer && loadingTrack);
    button.title = sinkChoice ? `${label} set by ?sink=${sinkChoice}`
        : `Screen mode: ${label}. Tap for ${screenModes[mode.next].label}.`;
    button.setAttribute('aria-label', button.title);
}

function wantsWakeLock() {
    return screenMode === 'awake' && !sinkChoice && !document.hidden
        && !audio.paused && !audio.ended && !lastLoadFailed;
}

function wakeUnavailable() {
    if (!wantsWakeLock()) return;
    wakeFailed = true;
    syncLockScreen();
    toast('Always On unavailable. Your device may turn the screen off.');
}

async function syncWakeLock() {
    if (!wantsWakeLock()) {
        const previous = screenLock;
        screenLock = null;
        if (previous) previous.release().catch(() => {});
        if (wakeFailed) { wakeFailed = false; syncLockScreen(); }
        return;
    }
    if (screenLock || requestingLock || wakeFailed) return;
    requestingLock = true;
    try {
        const lock = await navigator.wakeLock.request('screen');
        // Playback or the selected mode can change while the browser decides.
        if (!wantsWakeLock()) { await lock.release(); return; }
        if (lock.released) { wakeUnavailable(); return; }
        screenLock = lock;
        lock.addEventListener('release', () => {
            if (screenLock !== lock) return;
            screenLock = null;
            wakeUnavailable();
        }, { once: true });
    } catch { wakeUnavailable(); }
    finally { requestingLock = false; }
}

// If the system stops the audio clock under a playing track, park the track
// where it was, and carry on from there when the listener is back. Without
// this the clock and the schedule disagree, and the song starts again.
function handleInterruption() {
    if (audioContext.state === 'running') { resumeInterrupted(); return; }
    if (audioContext.state === 'closed' || audio.paused || loadingTrack) return;
    interrupted = true;
    audio.pause();
}

async function resumeInterrupted(withCompanion = false) {
    if (!withCompanion && (!interrupted || document.hidden)) return;
    interrupted = false;
    try {
        await ensureAudio();
        if (audio.mode === 'streaming' && !audio.playingSaved) await ensurePlaybackCookie();
        if (audio.paused && queue.current) await audio.play();
    } catch { status('PRESS PLAY TO CARRY ON'); }
}

function setParam(param, value) { param.setTargetAtTime(value, audioContext.currentTime, .015); }

function updateEQ() {
    // Measure the combined filter response, including overlap between adjacent bands.
    // Reserve that much headroom rather than clipping a boosted signal.
    let correctionDb = 0;
    if (audioContext) {
        filters.forEach((filter, i) => setParam(filter.gain, eqEnabled ? eqValues[i] : 0));
        if (eqEnabled) {
            const sampleFrequencies = Float32Array.from({ length: 256 }, (_, i) => 20 * (Math.min(20000, audioContext.sampleRate * .49) / 20) ** (i / 255));
            const total = new Float32Array(256);
            filters.forEach((filter, i) => {
                // A temporary filter evaluates the target gains without waiting for their ramp.
                const probe = audioContext.createBiquadFilter();
                probe.type = filter.type;
                probe.frequency.value = filter.frequency.value;
                probe.Q.value = filter.Q.value;
                probe.gain.value = eqValues[i];
                const magnitude = new Float32Array(256), phase = new Float32Array(256);
                probe.getFrequencyResponse(sampleFrequencies, magnitude, phase);
                magnitude.forEach((value, j) => { total[j] += 20 * Math.log10(Math.max(value, 1e-6)); });
            });
            correctionDb = Math.max(0, preampDb + Math.max(...total));
        }
        setParam(preamp.gain, eqEnabled ? 10 ** (preampDb / 20) : 1);
        setParam(headroom.gain, 10 ** (-correctionDb / 20));
    }
    $('nativeEqBypass').setAttribute('aria-pressed', String(!eqEnabled));
    $('nativeEqBypass').textContent = eqEnabled ? 'EQ on' : 'Bypassed';
    $('nativeEqNote').textContent = !eqEnabled ? 'Bypassed. The equaliser is leaving your music alone.' : correctionDb > .05 ? `${correctionDb.toFixed(1)} dB of automatic headroom to keep boosts from clipping.` : 'Flat response. Headroom adjusts automatically when you boost a band.';
    remember();
}

function updateVolume() {
    if (master) setParam(master.gain, muted ? 0 : volume);
    $('nativeVolume').value = Math.round(volume * 100);
    $('nativeVolumeValue').value = muted ? '0' : String(Math.round(volume * 100));
    const speaker = muted || volume === 0 ? 'fa-volume-xmark' : volume < .5 ? 'fa-volume-low' : 'fa-volume-high';
    const action = muted ? 'Unmute' : 'Mute';
    // Compact, the speaker only opens the slider; the button inside it mutes.
    const label = compactControls.matches ? 'Volume' : action;
    $('nativeMute').replaceChildren(icon(speaker));
    $('nativeMute').setAttribute('aria-label', label);
    $('nativeMute').title = label;
    $('nativeMutePop').replaceChildren(icon(speaker));
    $('nativeMutePop').setAttribute('aria-label', action);
    $('nativeMutePop').title = action;
    remember();
}

function setVolumePop(open) {
    const pop = $('nativeVolumePop');
    pop.classList.toggle('is-open', open);
    // A disclosure only where there is something to disclose: wide, the slider is always on show.
    if (compactControls.matches) {
        $('nativeMute').setAttribute('aria-controls', 'nativeVolumePop');
        $('nativeMute').setAttribute('aria-expanded', String(open));
    } else {
        $('nativeMute').removeAttribute('aria-controls');
        $('nativeMute').removeAttribute('aria-expanded');
    }
    if (open) {
        // The popover can open behind the sticky header or above the tablet's scrolling panel.
        const main = $('nativeMain');
        const header = document.querySelector('.player-bar');
        const visibleTop = Math.max(main.getBoundingClientRect().top, header.getBoundingClientRect().bottom);
        const clipped = Math.ceil(visibleTop - pop.getBoundingClientRect().top);
        if (clipped > 0) {
            const scroller = main.scrollTop ? main : window;
            scroller.scrollBy(0, -clipped);
        }
    }
}

function closeVolumePopOnEscape(event) {
    if (event.key !== 'Escape' || !$('nativeVolumePop').classList.contains('is-open')) return;
    event.stopPropagation();
    setVolumePop(false);
    $('nativeMute').focus();
}

function trackName(track) { return track.title || fileStem(track.path); }
function mixSeedLabel(track) { return [track.artist, trackName(track)].filter(Boolean).join(' – '); }

async function loadCurrent(autoplay = true, keepListen = false) {
    const track = queue.current;
    const serial = ++trackSerial;
    audio.reset();
    lastLoadFailed = false;
    loadingTrack = !!track;
    interrupted = false;
    pausedWithCompanion = false;
    if (resumePoint && resumePoint.track !== track) resumePoint = null;
    rememberQueueSoon();
    if (!track) {
        audio.loader?.retain([]);
        loadingTrack = false;
        renderCurrent();
        renderQueue();
        status('READY TO PLAY');
        syncTransport();
        return;
    }
    if (!keepListen) beginListen(track);
    renderCurrent();
    renderQueue();
    status('LOADING');
    syncTransport();
    try {
        const resume = ensureAudio();
        if (autoplay) playMediaSessionCompanion();
        await audio.loadTrack(track, { streamOnly: androidPlayer && wantsSink() });
        if (serial !== trackSerial) return;
        loadingTrack = false;
        if (resumePoint?.track === track) audio.currentTime = resumePoint.position;
        resumePoint = null;
        // A playlist handed to a fresh window may have no user activation. Some
        // browsers leave resume() pending indefinitely rather than rejecting it.
        const resumed = await Promise.race([
            resume.then(() => true),
            new Promise(resolve => setTimeout(() => resolve(false), 1200)),
        ]);
        if (serial !== trackSerial) return;
        if (autoplay && !resumed) status('PRESS PLAY TO LISTEN');
        else if (autoplay) await audio.play();
        else status('PAUSED');
    } catch (error) {
        if (serial !== trackSerial || error.name === 'AbortError') return;
        loadingTrack = false;
        if (error.name === 'NotAllowedError') {
            status('PRESS PLAY TO LISTEN');
            toast('Your browser needs a tap on Play to start the music.');
        } else {
            lastLoadFailed = true;
            status('COULD NOT PLAY');
            toast(error.message || 'Could not play this track. Try the next one.');
        }
    }
    syncTransport();
}

function stopMixPolling() {
    clearTimeout(mixPollTimer);
    mixPollTimer = undefined;
    mixPollRequest?.abort();
    mixPollRequest = null;
}

function cancelMixCreation() {
    mixCreation?.abort();
    mixCreation = null;
}

function clearSimilarMix() {
    cancelMixCreation();
    stopMixPolling();
    similarMix = null;
}

function renderMixStatus() {
    const heading = $('nativeSimilarMixTitle');
    const title = similarMix?.seedLabel ? `Songs like ${similarMix.seedLabel}` : '';
    if (heading.textContent !== title) heading.textContent = title;
    heading.hidden = !title;
    const node = $('nativeSimilarMixStatus');
    const message = mixCreation ? 'Finding similar songs…'
        : similarMix?.status !== 'pending' ? ''
        : isOffline() ? 'Waiting for a connection to check for more songs'
        : 'Finding more songs to add…';
    if (node.textContent !== message) node.textContent = message;
    node.hidden = !message;
}

function scheduleMixPoll() {
    if (mixPollTimer !== undefined || mixPollRequest || mixCreation || !mixPageActive || similarMix?.status !== 'pending' || isOffline()) return;
    mixPollTimer = setTimeout(pollSimilarMix, mixPollInterval);
}

function showMixPlaylistResult(result, previousError) {
    if (result.playlist_error && result.playlist_error !== previousError) {
        toast(typeof result.playlist_error === 'string' ? result.playlist_error : 'Could not save the mix as a playlist.');
    }
}

async function pollSimilarMix() {
    mixPollTimer = undefined;
    const mix = similarMix;
    if (mix?.status !== 'pending' || isOffline()) return;
    const request = new AbortController();
    mixPollRequest = request;
    const timeout = setTimeout(() => request.abort(), 10000);
    try {
        const result = await api(`${similarMixUrl}/${encodeURIComponent(mix.id)}`, { signal: request.signal, cache: 'no-store' });
        if (similarMix !== mix || request.signal.aborted || isOffline() || String(result.id) !== mix.id) return;
        audio.sync();
        const queued = new Set(queue.tracks.map(track => track.path));
        const arrivals = [];
        for (const track of result.tracks) {
            if (mix.seen.has(track.path)) continue;
            mix.seen.add(track.path);
            if (!queued.has(track.path)) arrivals.push(track);
        }
        const dropped = queue.append(arrivals);
        showMixPlaylistResult(result, mix.playlistError);
        mix.playlistError = result.playlist_error;
        mix.status = result.status;
        if (arrivals.length > dropped) {
            audio.refreshNext();
            renderQueue();
        }
        renderMixStatus();
        rememberQueue();
    } catch (error) {
        if (similarMix === mix && !request.signal.aborted && [401, 403, 404, 410].includes(error.status)) {
            mix.status = 'settled';
            renderMixStatus();
            rememberQueue();
        }
    } finally {
        clearTimeout(timeout);
        if (mixPollRequest === request) {
            mixPollRequest = null;
            scheduleMixPoll();
        }
    }
}

async function startSimilarMix(track) {
    if (isOffline()) return;
    // Unlock audio during the press, before waiting for the owned matches.
    try { ensureAudio().catch(() => {}); } catch (error) { toast(error.message); return; }
    cancelMixCreation();
    stopMixPolling();
    const request = new AbortController();
    mixCreation = request;
    const timeout = setTimeout(() => request.abort(), 10000);
    renderMixStatus();
    try {
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        // randomUUID is unavailable over plain HTTP, where Native still plays.
        bytes[6] = (bytes[6] & 15) | 64;
        bytes[8] = (bytes[8] & 63) | 128;
        const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
        const requestId = [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
        const result = await api(similarMixUrl, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: request.signal,
            body: JSON.stringify({ seed_path: track.path, request_id: requestId }),
        });
        if (mixCreation !== request || isOffline()) return;
        if (result.tracks?.[0]?.path !== track.path) throw new Error('The mix could not start with this track.');
        audio.sync();
        const keepCurrent = queue.current?.path === track.path;
        queue.replace(result.tracks, 0, keepCurrent);
        if (queue.shuffle) queue.setShuffle(false);
        showQueueModes();
        similarMix = {
            id: String(result.id), status: result.status,
            seedLabel: mixSeedLabel(result.tracks[0]),
            seen: new Set(result.tracks.map(entry => entry.path)), playlistError: result.playlist_error,
        };
        mixCreation = null;
        rememberQueue();
        showMixPlaylistResult(result);
        if (result.playlist_path) library.refreshPlaylists();
        if (keepCurrent) {
            audio.refreshNext();
            renderQueue();
            if (!loadingTrack && (audio.paused || audio.ended || lastLoadFailed)) await togglePlay();
        } else await loadCurrent();
    } catch (error) {
        if (mixCreation === request) toast(error.message || 'Could not start the mix');
    } finally {
        clearTimeout(timeout);
        if (mixCreation === request) mixCreation = null;
        renderMixStatus();
        scheduleMixPoll();
    }
}

async function playTracks(tracks, startAt = 0) {
    if (!tracks.length) return;
    // Unlock the context before loadCurrent reaches its first network wait.
    try { ensureAudio().catch(() => {}); } catch (error) { toast(error.message); return; }
    clearSimilarMix();
    const dropped = queue.replace(tracks, startAt);
    rememberQueue();
    if (dropped) toast(`Queued ${queue.tracks.length} of ${tracks.length} tracks. The queue holds up to ${MAX_QUEUE}.`);
    await loadCurrent();
}

function addTracks(tracks, truncated = false) {
    if (!tracks.length) return;
    audio.sync();
    const dropped = queue.append(tracks);
    const added = tracks.length - dropped;
    if (!added) { toast(`The queue is full at ${MAX_QUEUE} tracks. Remove some to make room.`); return; }
    audio.refreshNext();
    renderQueue();
    rememberQueueSoon();
    if (dropped) toast(`Added ${added} of ${truncated ? 'the first ' : ''}${tracks.length} tracks. The queue is full at ${MAX_QUEUE} tracks.`);
    else if (truncated) toast(`Added the first ${added} tracks. The queue is full at ${MAX_QUEUE} tracks.`);
    else toast(tracks.length === 1 ? 'Added to the queue' : `Added ${tracks.length} tracks to the queue`);
}

async function togglePlay() {
    if (loadingTrack) return;
    if (!audio.getAttribute('src') || lastLoadFailed) {
        if (!queue.current || !queue.playable(queue.current)) {
            if (!queue.next()) {
                const index = queue.tracks.findIndex(queue.playable);
                if (index < 0) { toast(isOffline() ? 'There are no saved tracks in the queue.' : 'Pick a track from your library first.'); return; }
                queue.select(index);
            }
        }
        await loadCurrent();
        return;
    }
    if (!queue.current) { toast('Pick a track from your library first.'); return; }
    if (!audio.paused) { interrupted = false; pausedWithCompanion = false; audio.pause(); return; }
    interrupted = false;
    pausedWithCompanion = false;
    try {
        const resume = ensureAudio();
        playMediaSessionCompanion();
        if (audio.mode === 'streaming' && !audio.playingSaved) await ensurePlaybackCookie();
        await resume;
        if (audio.ended) audio.currentTime = 0;
        await audio.play();
    } catch (error) { toast(error.message || 'Press Play again to start listening.'); syncTransport(); }
}

async function nextTrack(automatic = false) {
    audio.sync();
    if (queue.next(automatic)) await loadCurrent();
    else if (automatic) { audio.pause(); quietSink(); pauseMediaSessionCompanion(); status(isOffline() ? 'NOTHING SAVED TO PLAY NEXT' : 'QUEUE FINISHED'); syncTransport(); }
    else toast(isOffline() ? 'Nothing further on in the queue is saved on this device.' : 'You have reached the end of the queue.');
}

// Past the first three seconds, Previous means "from the top", as every player agrees.
function previousTrack() {
    audio.sync();
    if (audio.currentTime > 3) audio.currentTime = 0;
    else if (queue.previous()) loadCurrent();
}

// The file's own format, and what it was sent as when this device streams a
// smaller copy: "FLAC → OPUS / 160 KBPS", or "OPUS / 309 → 160 KBPS".
function showFormat() {
    const track = queue.current;
    if (!track) return;
    const codec = track.codec?.toUpperCase() || '';
    const original = [codec, track.bitrate_kbps > 0 ? `${track.bitrate_kbps} KBPS` : ''].filter(Boolean).join(' / ');
    const sent = audio.track === track ? streamedFormatOf(audio.playingSrc) : null;
    let shown = original;
    if (sent && codec === sent.codec.toUpperCase() && track.bitrate_kbps > 0) shown = `${codec} / ${track.bitrate_kbps} → ${sent.kbps} KBPS`;
    else if (sent) shown = `${codec || 'ORIGINAL'} → ${sent.codec.toUpperCase()} / ${sent.kbps} KBPS`;
    // Off this device rather than the network: "SAVED · OPUS / 160 KBPS".
    if (audio.track === track && audio.playingSaved) shown = `SAVED · ${sent ? `${sent.codec.toUpperCase()} / ${sent.kbps} KBPS` : original}`;
    $('nativeFormat').textContent = shown;
}

function renderCurrent() {
    const track = queue.current;
    $('nativeIdle').hidden = !!track;
    $('nativeNow').hidden = !track;
    $('nativeTrackActions').hidden = !track;
    if ($('nativeAddToPlaylist')) $('nativeAddToPlaylist').disabled = !track || isOffline();
    if (track) {
        $('nativeTitle').firstElementChild.textContent = trackName(track);
        $('nativeTitle').title = trackName(track);
        $('nativeArtist').textContent = track.artist || 'Unknown artist';
        $('nativeAlbum').textContent = track.album || 'NOW PLAYING';
        showFormat();
    }
    document.title = track ? `${trackName(track)} · MusicGrabber` : 'MusicGrabber Native Player';
    syncSaveTrack();
    renderArtwork(track);
    if (lyricsOpen) lyrics.show(track, isOffline());
    updateProgress();
    fitTitle();
}

// A title too long for its space stays still for a few seconds, glides left
// until its last letter shows, rests there a moment, flicks back, and goes
// round again. It is a transform on the compositor, so it stays smooth while
// the visualiser is busy and never reflows the player. Short titles, and anyone
// whose device asks for less motion, keep the plain ellipsis.
function fitTitle(force = false) {
    const box = $('nativeTitle');
    const text = box.firstElementChild;
    const key = `${text.textContent}|${box.clientWidth}|${text.offsetWidth}`;
    if (!force && key === titleFitted) return;
    titleFitted = key;
    titleScroll?.cancel();
    titleScroll = null;
    box.classList.remove('is-scrolling');
    if (reducedMotion.matches || box.scrollWidth - box.clientWidth < 2) return;
    box.classList.add('is-scrolling');
    const distance = text.offsetWidth - box.clientWidth;
    if (distance < 2) { box.classList.remove('is-scrolling'); return; }
    const glide = Math.max(1500, distance / TITLE_PX_PER_SECOND * 1000);
    const total = TITLE_HOLD_MS + glide + TITLE_END_MS + TITLE_FLICK_MS;
    const at = ms => ms / total;
    const start = 'translateX(0)';
    const end = `translateX(${-distance}px)`;
    titleScroll = text.animate([
        { offset: 0, transform: start },
        { offset: at(TITLE_HOLD_MS), transform: start, easing: 'ease-in-out' },
        { offset: at(TITLE_HOLD_MS + glide), transform: end },
        { offset: at(TITLE_HOLD_MS + glide + TITLE_END_MS), transform: end, easing: 'cubic-bezier(.3, 0, .2, 1)' },
        { offset: 1, transform: start },
    ], { duration: total, iterations: Infinity });
}
new ResizeObserver(() => fitTitle()).observe($('nativeTitle'));
document.fonts?.addEventListener('loadingdone', () => fitTitle(true));
reducedMotion.addEventListener('change', () => fitTitle(true));

function renderQueue() {
    const list = $('nativeQueue');
    if (list.contains(menuTrigger)) closeTrackActions();
    renderMixStatus();
    $('nativeQueueCount').textContent = `${queue.tracks.length} ${queue.tracks.length === 1 ? 'track' : 'tracks'}`;
    $('nativeQueueClear').disabled = !queue.tracks.length;
    if ($('nativeQueueSave')) $('nativeQueueSave').disabled = !queue.tracks.length || isOffline();
    syncQueueDevice();
    if (!queue.tracks.length) {
        list.replaceChildren(el('li', { class: 'player-empty', text: 'An empty queue. A world of questionable musical decisions awaits.' }));
        return;
    }
    const oldScroll = list.scrollTop;
    const offline = isOffline();
    list.replaceChildren(...queue.tracks.map((track, index) => {
        const current = track === queue.current;
        const onDevice = isSaved(track.path);
        // Offline, a track that is not saved cannot play; it stays put, greyed, for later.
        const unavailable = offline && !onDevice;
        const saving = saver?.isQueued(track.path);
        return el('li', { class: `np-queue-row${current ? ' is-current' : ''}${onDevice ? ' is-saved' : ''}${unavailable ? ' is-unavailable' : ''}`, 'aria-current': current ? 'true' : undefined },
            el('span', { class: 'np-queue-number', text: current ? '›' : String(index + 1) }),
            el('button', { type: 'button', class: 'player-row-main', disabled: unavailable, title: unavailable ? 'Not saved on this device, so it waits for a signal' : `Play ${trackName(track)}`, onclick: () => { cancelMixCreation(); scheduleMixPoll(); audio.sync(); queue.select(queue.tracks.indexOf(track)); loadCurrent(); } },
                el('span', { class: 'player-row-text' },
                    el('span', { class: 'player-row-title', text: trackName(track) }),
                    el('span', { class: 'player-row-sub', text: track.artist || 'Unknown artist' }),
                    mixReason(track))),
            onDevice ? el('span', { class: 'np-saved-dot', title: 'Saved on this device', role: 'img', 'aria-label': 'Saved on this device' }, icon('fa-circle-check'))
                : saving ? el('span', { class: 'np-saved-dot np-saving-dot', title: 'Saving on this device', role: 'img', 'aria-label': 'Saving on this device' }, icon('fa-spinner fa-spin')) : null,
            el('span', { class: 'player-row-meta', text: clock(track.duration) }),
            queueTrackActions(track, index, !onDevice && !saving && Boolean(saver)));
    }));
    list.scrollTop = oldScroll;
}

function playbackPosition() {
    if (audio.getAttribute('src') && !loadingTrack) return audio.currentTime;
    return resumePoint?.track === queue.current ? resumePoint.position : 0;
}

function seekToLyric(time, track) {
    audio.sync();
    if (track !== queue.current) return;
    if (audio.track === track && !loadingTrack && !lastLoadFailed) {
        audio.currentTime = Number.isFinite(audio.duration) ? Math.min(time, audio.duration) : time;
    } else {
        resumePoint = { track, position: track.duration > 0 ? Math.min(time, track.duration) : time };
    }
    updateProgress();
    rememberPlace();
}

function updateProgress() {
    audio.sync();
    const duration = Number.isFinite(audio.duration) ? audio.duration : (queue.current?.duration || 0);
    const time = playbackPosition();
    lyrics.sync(time);
    $('nativeElapsed').textContent = clock(time);
    $('nativeClock').textContent = clock(time).padStart(5, '0');
    $('nativeDuration').textContent = clock(duration);
    $('nativeSeek').disabled = loadingTrack || !duration || !audio.getAttribute('src');
    if (!seeking) $('nativeSeek').value = duration ? Math.round(time / duration * 1000) : 0;
    if ('mediaSession' in navigator && navigator.mediaSession.setPositionState) {
        try { navigator.mediaSession.setPositionState(duration > 0 && audio.getAttribute('src') ? { duration, playbackRate: audio.playbackRate, position: Math.min(time, duration) } : undefined); } catch { /* unsupported format */ }
    }
}

function syncTransport() {
    syncWakeLock();
    if (androidPlayer) syncLockScreen();
    const playing = !audio.paused && !audio.ended;
    if (playing) playMediaSessionCompanion();
    // A streamed track reaching its end is not a pause either (see quietSink).
    // Pausing the companion there told a locked Android the music had stopped,
    // and restarting it from a hidden page could fail, leaving the mix playing
    // on with no session at all. The queue running out pauses it in nextTrack.
    else if (!loadingTrack && !audio.ended) pauseMediaSessionCompanion();
    for (const id of ['nativePlay', 'nativeDisplayPlay']) {
        $(id).replaceChildren(icon(playing ? 'fa-pause' : 'fa-play'));
        $(id).setAttribute('aria-label', playing ? 'Pause' : 'Play');
        $(id).title = playing ? 'Pause' : 'Play';
    }
    $('nativeSignalDot').classList.toggle('is-playing', playing);
    // Keep the previous state while replacing the source. A transient
    // 'paused' here can drop Android's controls even with audio still running.
    if ('mediaSession' in navigator && !loadingTrack) navigator.mediaSession.playbackState = playing ? 'playing' : queue.current ? 'paused' : 'none';
    syncVisuals();
}

let coverSerial = 0;
let coverObjectUrl = '';
async function renderArtwork(track) {
    const serial = ++coverSerial;
    const image = $('nativeArt');
    image.hidden = true;
    image.removeAttribute('src');
    if (coverObjectUrl) URL.revokeObjectURL(coverObjectUrl);
    coverObjectUrl = '';
    let src = track && !isOffline() ? artUrl(track) : '';
    if (track && isSaved(track.path)) {
        updateMediaSession(track, '');
        const cover = await saved.cover(track.path).catch(() => null);
        if (serial !== coverSerial) return;
        if (cover) src = coverObjectUrl = URL.createObjectURL(cover);
    }
    if (src) {
        image.onload = () => { image.hidden = false; };
        image.onerror = () => { image.hidden = true; };
        image.src = src;
    }
    updateMediaSession(track, src);
}

function updateMediaSession(track, src) {
    if (!('mediaSession' in navigator) || !window.MediaMetadata) return;
    const artwork = src ? [{ src: new URL(src, location.href).href }] : [];
    navigator.mediaSession.metadata = track ? new MediaMetadata({ title: trackName(track), artist: track.artist || '', album: track.album || '', artwork }) : null;
}

// EQ controls use native range inputs, including keyboard and touch support.
const eqPresets = { flat: [0, 0, 0, 0, 0, 0, 0, 0, 0, 0], warm: [3, 2, 1, 0, 0, -1, -1, -2, -2, -2], bass: [5, 4, 2, 0, 0, 0, 0, 0, 0, 0], vocal: [-2, -1, 0, 2, 3, 3, 1, 0, -1, -1], bright: [-1, -1, 0, 0, 0, 1, 2, 3, 3, 2] };
function renderEQ() {
    const items = [{ label: 'PRE', value: preampDb, max: 6 }, ...frequencies.map((hz, i) => ({ label: hz >= 1000 ? `${hz / 1000}k` : String(hz), value: eqValues[i], max: 12 }))];
    $('nativeEqBands').replaceChildren(...items.map((item, index) => {
        const output = el('output', { text: `${item.value > 0 ? '+' : ''}${item.value}` });
        const input = el('input', { type: 'range', min: '-12', max: String(item.max), step: '1', value: String(item.value), 'aria-label': index === 0 ? 'Preamp in decibels' : `${frequencies[index - 1]} hertz gain in decibels` });
        input.addEventListener('input', () => {
            const value = Number(input.value);
            if (index === 0) preampDb = value; else eqValues[index - 1] = value;
            output.value = `${value > 0 ? '+' : ''}${value}`;
            eqEnabled = true;
            $('nativeEqPreset').value = 'custom';
            updateEQ();
        });
        return el('label', { class: 'np-eq-band' }, output, input, el('span', { text: item.label }));
    }));
    $('nativeEqPreset').value = Object.keys(eqPresets).find(key => preampDb === 0 && eqPresets[key].every((value, i) => value === eqValues[i])) || 'custom';
}

// Visualisers sleep while paused, switched off, or in a background tab.
function replaceCanvas() {
    const replacement = visualCanvas.cloneNode(false);
    visualCanvas.replaceWith(replacement);
    visualCanvas = replacement;
    drawing = visualCanvas.getContext('2d');
    resizeVisualiser();
}

function resizeVisualiser() {
    const rect = $('nativeDisplay').getBoundingClientRect();
    const ratio = Math.min(devicePixelRatio || 1, 2, 1920 / Math.max(1, rect.width), 1080 / Math.max(1, rect.height));
    const width = Math.max(1, Math.round(rect.width * ratio)), height = Math.max(1, Math.round(rect.height * ratio));
    if (visualCanvas.width !== width || visualCanvas.height !== height) {
        visualCanvas.width = width;
        visualCanvas.height = height;
        if (milkdrop) milkdrop.setRendererSize(width, height);
    }
    drawResting();
}

// Read once and again when the theme changes, not 30 times a second. The probe
// canvas normalises any CSS colour to #rrggbb or rgba(), so the faint gradient
// stop works however --accent happens to be written.
const colourProbe = document.createElement('canvas').getContext('2d');
let accent = { solid: '#22c55e', faint: '#22c55e10' };
function readAccent() {
    colourProbe.fillStyle = '#22c55e';
    colourProbe.fillStyle = getComputedStyle(document.documentElement).getPropertyValue('--accent').trim() || '#22c55e';
    const solid = colourProbe.fillStyle;
    accent = { solid, faint: solid.startsWith('#') ? `${solid}10` : solid.replace(/[\d.]+\)$/, '0.06)') };
}
readAccent();
function accentColour() { return accent.solid; }

function drawResting() {
    if (!drawing || milkdrop && visualMode === 'milkdrop') return;
    const { width, height } = visualCanvas;
    drawing.clearRect(0, 0, width, height);
    drawing.strokeStyle = accentColour();
    drawing.globalAlpha = .13;
    drawing.lineWidth = 1;
    for (let i = 1; i < 6; i++) {
        const y = height * (.16 + i * .115);
        drawing.beginPath(); drawing.moveTo(width * .04, y); drawing.lineTo(width * .96, y); drawing.stroke();
    }
    drawing.globalAlpha = 1;
}

async function prepareMilkdrop() {
    if (milkdrop) return milkdrop;
    if (milkdropLoad) return milkdropLoad;
    $('nativeVisualNote').hidden = false;
    $('nativeVisualNote').textContent = 'Warming up Milkdrop...';
    milkdropLoad = (async () => {
        const [{ default: butterchurn }, { default: pack }] = await Promise.all([
            import('../vendor/butterchurn/butterchurn.min.mjs'), import('../vendor/butterchurn/presets.mjs'),
        ]);
        if (!visualEnabled || visualMode !== 'milkdrop') return null;
        // Butterchurn draws with WebGL internally and copies to this 2D output canvas.
        milkdrop = butterchurn.createVisualizer(audioContext, visualCanvas, { width: visualCanvas.width, height: visualCanvas.height, pixelRatio: 1, textureRatio: 1, onlyUseWASM: true });
        milkdrop.connectAudio(master);
        presets = Object.entries(pack);
        await nextPreset();
        $('nativeVisualNote').hidden = true;
        return milkdrop;
    })().catch(error => {
        if (milkdrop) { milkdrop.disconnectAudio(master); milkdrop.loseGLContext(); milkdrop = null; }
        visualMode = 'spectrum';
        $('nativeVisualMode').value = visualMode;
        $('nativeVisualNote').hidden = false;
        $('nativeVisualNote').textContent = 'Milkdrop is unavailable in this browser. Spectrum is still ready to play.';
        console.warn('Milkdrop could not start', error);
        replaceCanvas();
        updateVisualControls();
        return null;
    }).finally(() => { milkdropLoad = null; });
    return milkdropLoad;
}

async function nextPreset() {
    if (!milkdrop || !presets.length || presetBusy) return;
    presetBusy = true;
    try {
        const next = (presetIndex + 1 + Math.floor(Math.random() * Math.max(1, presets.length - 1))) % presets.length;
        const [name, preset] = presets[next];
        await milkdrop.loadPreset(preset, presetIndex < 0 ? 0 : 2.5);
        presetIndex = next;
        presetChangedAt = performance.now();
        $('nativeVisualLabel').textContent = `MILKDROP / ${name}`;
    } finally { presetBusy = false; }
}

function drawSpectrum(time) {
    analyser.getByteFrequencyData(frequencyData);
    const width = visualCanvas.width, height = visualCanvas.height;
    drawing.clearRect(0, 0, width, height);
    const colour = accentColour();
    const gradient = drawing.createLinearGradient(0, height * .2, 0, height * .92);
    gradient.addColorStop(0, colour); gradient.addColorStop(1, accent.faint);
    const startX = width * .05, span = width * .9, baseline = height * .79;
    const count = Math.min(64, Math.max(24, Math.floor(width / 13)));
    const barWidth = span / count;
    for (let i = 0; i < count; i++) {
        const low = Math.max(1, Math.floor(35 * (16000 / 35) ** (i / count) * analyser.fftSize / audioContext.sampleRate));
        const high = Math.min(frequencyData.length, Math.max(low + 1, Math.ceil(35 * (16000 / 35) ** ((i + 1) / count) * analyser.fftSize / audioContext.sampleRate)));
        let energy = 0;
        for (let bin = low; bin < high; bin++) energy = Math.max(energy, frequencyData[bin]);
        const target = energy / 255;
        barLevels[i] += (target - barLevels[i]) * .35;
        peaks[i] = Math.max(barLevels[i], peaks[i] - .004);
        const h = barLevels[i] * height * .57;
        const x = startX + i * barWidth;
        drawing.fillStyle = gradient;
        drawing.fillRect(x, baseline - h, Math.max(1, barWidth - 3), h);
        drawing.fillStyle = colour; drawing.globalAlpha = .8;
        drawing.fillRect(x, baseline - peaks[i] * height * .57 - 3, Math.max(1, barWidth - 3), 2);
        drawing.globalAlpha = 1;
    }
    drawing.strokeStyle = colour; drawing.globalAlpha = .15;
    drawing.beginPath(); drawing.moveTo(startX, baseline + 3); drawing.lineTo(startX + span, baseline + 3); drawing.stroke();
    drawing.globalAlpha = 1;
}

function drawWaveform() {
    analyser.getByteTimeDomainData(waveformData);
    const width = visualCanvas.width, height = visualCanvas.height;
    drawing.clearRect(0, 0, width, height);
    drawing.strokeStyle = accentColour(); drawing.lineWidth = Math.max(1.5, width / 700);
    drawing.shadowColor = drawing.strokeStyle; drawing.shadowBlur = 8;
    drawing.beginPath();
    const count = Math.min(1600, waveformData.length);
    for (let i = 0; i < count; i++) {
        const x = width * (.04 + .92 * i / (count - 1));
        const y = height * .48 + (waveformData[i] / 128 - 1) * height * .34;
        if (!i) drawing.moveTo(x, y); else drawing.lineTo(x, y);
    }
    drawing.stroke(); drawing.shadowBlur = 0;
}

function updateMeters() {
    if (!channelAnalysers) return;
    channelAnalysers.forEach((node, index) => {
        node.getFloatTimeDomainData(channelData);
        let energy = 0;
        channelData.forEach(value => { energy += value * value; });
        const db = 20 * Math.log10(Math.max(1e-5, Math.sqrt(energy / channelData.length)));
        $(index ? 'nativeMeterR' : 'nativeMeterL').style.width = `${Math.max(0, Math.min(100, (db + 60) / 60 * 100))}%`;
    });
}

function animate(time) {
    frame = 0;
    if (!visualWanted) return;
    if (time - lastFrame >= 1000 / 30) {
        lastFrame = time;
        try {
            if (visualMode === 'milkdrop' && milkdrop) {
                milkdrop.render();
                if (time - presetChangedAt > 25000) nextPreset().catch(() => {});
            } else if (visualMode === 'waveform') drawWaveform();
            else drawSpectrum(time);
            updateMeters();
        } catch (error) {
            console.warn('Visualiser stopped', error);
            visualEnabled = false;
            $('nativeVisualNote').hidden = false;
            $('nativeVisualNote').textContent = 'The visualiser stopped. Playback is still running; use Visuals to try again.';
            updateVisualControls();
            return;
        }
    }
    frame = requestAnimationFrame(animate);
}

function syncVisuals() {
    visualWanted = !lyricsOpen && visualEnabled && !document.hidden && !audio.paused && !audio.ended && audioContext?.state === 'running';
    if (visualWanted && !frame) frame = requestAnimationFrame(animate);
    if (!visualWanted) {
        cancelAnimationFrame(frame); frame = 0;
        $('nativeMeterL').style.width = '0%'; $('nativeMeterR').style.width = '0%';
    }
}

function updateVisualControls() {
    $('nativeDisplay').classList.toggle('visuals-off', !visualEnabled);
    $('playerVisualiserToggle').setAttribute('aria-pressed', String(visualEnabled && !lyricsOpen));
    $('nativeVisualMode').value = visualMode;
    $('nativePresetNext').hidden = !visualEnabled || visualMode !== 'milkdrop';
    $('nativeVisualLabel').textContent = !visualEnabled ? 'VISUALISER OFF' : visualMode === 'milkdrop' ? 'MILKDROP' : visualMode === 'waveform' ? 'OSCILLOSCOPE' : 'SPECTRUM ANALYSER';
    remember(); syncVisuals();
}

function setLyricsOpen(open) {
    lyricsOpen = open;
    $('nativeDisplay').classList.toggle('lyrics-open', open);
    $('nativeLyricsToggle').setAttribute('aria-pressed', String(open));
    const fullscreen = open ? 'Fullscreen lyrics' : 'Fullscreen visualiser';
    $('nativeFullscreen').title = fullscreen;
    $('nativeFullscreen').setAttribute('aria-label', fullscreen);
    if (open) {
        lyrics.show(queue.current, isOffline());
        $('nativeDisplay').scrollIntoView({ block: 'center', behavior: 'smooth' });
    } else {
        lyrics.hide();
        if (visualEnabled && visualMode === 'milkdrop' && !audio.paused) prepareMilkdrop().then(syncVisuals);
    }
    updateVisualControls();
    fitTitle();
}

async function changeVisual() {
    visualMode = $('nativeVisualMode').value;
    visualEnabled = true;
    $('nativeVisualNote').hidden = true;
    if (milkdrop && visualMode !== 'milkdrop') { milkdrop.disconnectAudio(master); milkdrop.loseGLContext(); milkdrop = null; replaceCanvas(); }
    updateVisualControls();
    if (visualMode === 'milkdrop') {
        try { await ensureAudio(); await prepareMilkdrop(); } catch (error) { toast(error.message); }
    }
    syncVisuals();
}

// The queue is a list, and lists like being tall: when the window has room for
// a third column it gets one, between the player and the library. Underneath
// is the only choice on a smaller screen, and the swap button's other choice
// on a big one, so it only appears where there is a choice to make.
const queuePanel = $('nativeQueuePanel');
const queueDivider = $('nativeQueueDivider');
const queueShell = $('playerShell');
const queueLibrary = $('playerLibrary');
const queueSideRoom = { library: matchMedia('(min-width: 1280px)'), alone: matchMedia('(min-width: 960px)') };

function placeQueue() {
    const roomy = queueSideRoom[queueShell.classList.contains('library-hidden') ? 'alone' : 'library'].matches;
    const side = roomy && queueDock === 'side';
    const home = side ? queueShell : $('nativeMain');
    if (queuePanel.parentElement !== home) home.insertBefore(queuePanel, side ? queueLibrary : null);
    const resizable = side && !queuePanel.hidden;
    queueShell.classList.toggle('queue-side', resizable);
    queueDivider.hidden = !resizable;
    if (resizable) syncQueueDivider();
    const swap = $('nativeQueueDock');
    const label = side ? 'Move the queue under the player' : 'Move the queue beside the player';
    swap.hidden = !roomy;
    swap.title = label;
    swap.setAttribute('aria-label', label);
    // A window with its bar where the queue would go: the right, or the bottom.
    swap.firstElementChild.classList.toggle('fa-rotate-90', !side);
    swap.firstElementChild.classList.toggle('fa-rotate-180', side);
}

function queueWidthLimits() {
    const styles = getComputedStyle(queueShell);
    const min = parseFloat(styles.getPropertyValue('--native-queue-min'));
    const player = parseFloat(styles.getPropertyValue('--native-player-min'));
    const max = queueShell.clientWidth - queueLibrary.offsetWidth - queueDivider.offsetWidth - player;
    return { min, max: Math.max(min, max) };
}

function currentQueueWidth() {
    return queuePanel.offsetWidth + parseFloat(getComputedStyle(queuePanel).marginRight);
}

function syncQueueDivider() {
    if (queueDivider.hidden) return;
    const { min, max } = queueWidthLimits();
    queueDivider.setAttribute('aria-valuemin', String(min));
    queueDivider.setAttribute('aria-valuemax', String(max));
    queueDivider.setAttribute('aria-valuenow', String(clamp(currentQueueWidth(), min, max)));
}

function resizeQueue(width) {
    const { min, max } = queueWidthLimits();
    queueWidth = Math.round(clamp(width, min, max));
    queueShell.style.setProperty('--native-queue-width', `${queueWidth}px`);
    syncQueueDivider();
}

if (queueWidth !== null) queueShell.style.setProperty('--native-queue-width', `${queueWidth}px`);
let queueDrag = null;
queueDivider.addEventListener('pointerdown', event => {
    if (event.button !== 0 || queueDrag) return;
    queueDrag = { pointerId: event.pointerId, x: event.clientX, width: currentQueueWidth() };
    queueDivider.setPointerCapture(event.pointerId);
    queueDivider.focus();
    queueDivider.classList.add('is-dragging');
    queueShell.classList.add('is-resizing-queue');
});
queueDivider.addEventListener('pointermove', event => {
    if (queueDrag?.pointerId === event.pointerId && !queueDivider.hidden) {
        resizeQueue(queueDrag.width + queueDrag.x - event.clientX);
    }
});
queueDivider.addEventListener('lostpointercapture', event => {
    if (queueDrag?.pointerId !== event.pointerId) return;
    queueDrag = null;
    queueDivider.classList.remove('is-dragging');
    queueShell.classList.remove('is-resizing-queue');
    remember();
});
queueDivider.addEventListener('keydown', event => {
    const { min, max } = queueWidthLimits();
    const width = currentQueueWidth();
    const target = { ArrowLeft: width + 24, ArrowRight: width - 24, Home: min, End: max }[event.key];
    if (target === undefined) return;
    event.preventDefault();
    resizeQueue(target);
    remember();
});
window.addEventListener('resize', syncQueueDivider);
for (const query of Object.values(queueSideRoom)) query.addEventListener('change', placeQueue);

const trackMenu = $('nativeTrackMenu');
const similarMixAction = $('nativeStartSimilarMix');
const fixTrackAction = $('nativeFixTrack');
const addToPlaylistAction = $('nativeTrackAddToPlaylist');
const queueTrackMenu = $('nativeQueueTrackActions');
let menuSeed = null;
let menuTrigger = null;

function openTrackActions(trigger, track, actions = []) {
    const offline = isOffline();
    if (!track || (offline && !actions.length)) return;
    if (typeof trackMenu.showPopover !== 'function') { startSimilarMix(track); return; }
    closeTrackActions();
    menuSeed = track;
    menuTrigger = trigger;
    similarMixAction.hidden = offline;
    fixTrackAction.hidden = offline || user?.role === 'peon' || trigger !== $('nativeTrackActions');
    addToPlaylistAction.hidden = offline || user?.role === 'peon';
    similarMixAction.lastElementChild.textContent = similarMix ? 'More like this' : 'Songs like this one';
    queueTrackMenu.hidden = !actions.length;
    queueTrackMenu.replaceChildren(...actions.map(action => queueActionButton(action, true)));
    trackMenu.style.visibility = 'hidden';
    trackMenu.showPopover({ source: trigger });
    const anchor = trigger.getBoundingClientRect();
    const menu = trackMenu.getBoundingClientRect();
    trackMenu.style.left = `${Math.max(0, Math.min(anchor.right - menu.width, innerWidth - menu.width))}px`;
    trackMenu.style.top = `${anchor.bottom + menu.height <= innerHeight ? anchor.bottom : Math.max(0, anchor.top - menu.height)}px`;
    trackMenu.style.visibility = '';
    trigger.setAttribute('aria-expanded', 'true');
    (offline ? queueTrackMenu.querySelector('button:not(:disabled)') : similarMixAction)?.focus();
}

function closeTrackActions() {
    if (menuTrigger && trackMenu.matches(':popover-open')) trackMenu.hidePopover();
    menuTrigger?.setAttribute('aria-expanded', 'false');
    menuTrigger = null;
    menuSeed = null;
}

function trackActions(track, actions = []) {
    const label = `${typeof trackMenu.showPopover === 'function' ? 'Track actions for' : 'Songs like'} ${trackName(track)}`;
    return el('button', {
        type: 'button', class: actions.length ? 'player-row-btn' : 'player-row-btn np-track-actions', title: label, 'aria-label': label,
        'aria-controls': 'nativeTrackMenu', 'aria-expanded': 'false',
        onclick: event => openTrackActions(event.currentTarget, track, actions),
    }, icon('fa-ellipsis'));
}

function queueActionButton([label, symbol, action, disabled = false], inMenu = false) {
    return el('button', {
        type: 'button', class: inMenu ? 'np-toolbar-btn' : 'player-row-btn', title: label, 'aria-label': label, disabled,
        onclick: () => {
            const trigger = menuTrigger;
            if (inMenu) { closeTrackActions(); trigger?.focus(); }
            action();
        },
    }, icon(symbol), inMenu ? el('span', { text: label }) : null);
}

function queueTrackActions(track, index, canSaveTrack) {
    const focusActions = rowIndex => $('nativeQueue').children[rowIndex]?.querySelector('.player-row-btn')?.focus();
    const move = direction => {
        audio.sync();
        queue.move(queue.tracks.indexOf(track), direction);
        audio.refreshNext();
        renderQueue();
        focusActions(queue.tracks.indexOf(track));
        rememberQueueSoon();
    };
    const remove = () => {
        audio.sync();
        const wasPlaying = !audio.paused;
        const isCurrent = track === queue.current;
        queue.remove(queue.tracks.indexOf(track));
        if (!queue.tracks.length) { clearSimilarMix(); rememberQueue(); }
        if (isCurrent) loadCurrent(wasPlaying);
        else { audio.refreshNext(); renderQueue(); rememberQueueSoon(); }
        focusActions(Math.min(index, queue.tracks.length - 1));
    };
    const actions = [
        ['Move up', 'fa-angle-up', () => move(-1), index === 0],
        ['Move down', 'fa-angle-down', () => move(1), index === queue.tracks.length - 1],
        ['Remove from queue', 'fa-xmark', remove],
    ];
    if (canSaveTrack && !isOffline()) actions.unshift(['Save to device', 'fa-download', () => saveTracks([track])]);
    if (typeof trackMenu.showPopover === 'function') return trackActions(track, actions);
    return el('span', { class: 'np-queue-actions-fallback' }, trackActions(track), ...actions.map(action => queueActionButton(action)));
}

function mixReason(track) {
    const reasons = Array.isArray(track.reasons) ? track.reasons.join(' · ') : track.reason;
    return reasons ? el('span', { class: 'player-row-sub np-mix-reason', text: reasons, title: reasons }) : null;
}

trackMenu.addEventListener('toggle', event => { if (event.newState === 'closed') closeTrackActions(); });
const openRepair = initTrackRepair({
    helpers: { $, api, el, storageGet, withRoot },
    pauseOriginal: () => {
        if (audio.paused) return null;
        const playing = queue.current;
        audio.pause();
        return () => { if (queue.current === playing && audio.paused) togglePlay(); };
    },
    applyReplacement: async (original, { path, warning }) => {
        const { track } = await api(`/api/player/track?path=${encodeURIComponent(path)}`);
        const refreshCurrent = queue.current?.path === original.path;
        for (const entry of queue.tracks) {
            if (entry.path === original.path) Object.assign(entry, track);
        }
        audio.loader?.forget(original.path);
        if (refreshCurrent) {
            resumePoint = null;
            await loadCurrent(false);
        } else {
            audio.refreshNext();
            renderQueue();
        }
        rememberQueue();
        library.refreshPlaylists();
        toast(warning || 'Track replaced. The original is in upgrade quarantine.');
    },
});
fixTrackAction.addEventListener('click', () => {
    const track = menuSeed;
    const trigger = menuTrigger;
    closeTrackActions();
    if (track) openRepair(track, trigger, audio.currentTime);
});
addToPlaylistAction.addEventListener('click', () => {
    const track = menuSeed;
    const trigger = menuTrigger;
    closeTrackActions();
    openPlaylistPicker(track, trigger);
});
similarMixAction.addEventListener('click', () => {
    const track = menuSeed;
    const trigger = menuTrigger;
    closeTrackActions();
    trigger?.focus();
    if (track) startSimilarMix(track);
});
$('nativeTrackActions').addEventListener('click', event => openTrackActions(event.currentTarget, queue.current));

const library = initLibrary({
    playTracks, addTracks, onVisibilityChange: placeQueue,
    saveTracks: saver ? saveTracks : null, isSaved, offline: isOffline, trackActions,
    managePlaylists: user?.role !== 'peon',
    onShowMode: mode => { if (mode === 'saved') { savedView.check(); savedView.render(); } },
});
const savedView = initSavedView({ store: saved, saver, playTracks, addTracks, onChanged: savedChanged, trackActions });
$('nativeSaveTrack').addEventListener('click', () => { if (queue.current) saveTracks([queue.current]); });
$('nativePlay').addEventListener('click', togglePlay);
$('nativeDisplayPlay').addEventListener('click', togglePlay);
$('nativeDisplayNext').addEventListener('click', () => nextTrack());
$('nativeDisplayPrevious').addEventListener('click', previousTrack);
$('nativeNext').addEventListener('click', () => nextTrack());
$('nativePrevious').addEventListener('click', previousTrack);
$('nativeShuffle').addEventListener('click', () => {
    audio.sync();
    queue.setShuffle(!queue.shuffle);
    showQueueModes();
    audio.refreshNext();
    rememberQueueSoon();
});
$('nativeRepeat').addEventListener('click', () => {
    audio.sync();
    queue.repeat = ({ off: 'all', all: 'one', one: 'off' })[queue.repeat];
    showQueueModes();
    audio.refreshNext();
    rememberQueueSoon();
});
$('nativeQueueDevice').addEventListener('click', saveQueueToDevice);
$('nativeQueueRoomOk').addEventListener('click', confirmQueueRoom);
$('nativeQueueRoomCancel').addEventListener('click', closeQueueRoom);
$('nativeQueueRoomClose').addEventListener('click', closeQueueRoom);
$('nativeQueueRoomDialog').addEventListener('click', event => { if (event.target === event.currentTarget) closeQueueRoom(); });
$('nativeQueueRoomDialog').addEventListener('cancel', event => { event.preventDefault(); closeQueueRoom(); });
$('nativeQueueSave').addEventListener('click', saveQueueAsPlaylist);
if (user?.role === 'peon') $('nativeQueueSave').remove();
$('nativeQueueSaveForm').addEventListener('submit', event => { event.preventDefault(); confirmSaveQueue(); });
$('nativeQueueSaveName').addEventListener('input', () => {
    $('nativeQueueSaveOk').disabled = savingQueue?.busy || !$('nativeQueueSaveName').value.trim();
    showQueueSaveError('');
});
$('nativeQueueSaveCancel').addEventListener('click', closeQueueSave);
$('nativeQueueSaveClose').addEventListener('click', closeQueueSave);
$('nativeQueueSaveDialog').addEventListener('click', event => { if (event.target === event.currentTarget) closeQueueSave(); });
$('nativeQueueSaveDialog').addEventListener('cancel', event => { event.preventDefault(); closeQueueSave(); });
$('nativeAddToPlaylist').addEventListener('click', event => openPlaylistPicker(queue.current, event.currentTarget));
if (user?.role === 'peon') $('nativeAddToPlaylist').remove();
$('nativePlaylistPickerOk').addEventListener('click', confirmAddToPlaylist);
$('nativePlaylistPickerCancel').addEventListener('click', closePlaylistPicker);
$('nativePlaylistPickerClose').addEventListener('click', closePlaylistPicker);
$('nativePlaylistPicker').addEventListener('click', event => { if (event.target === event.currentTarget) closePlaylistPicker(); });
$('nativePlaylistPicker').addEventListener('keydown', event => { if (event.key === 'Escape') { event.stopPropagation(); closePlaylistPicker(); } });
$('nativeQueueClear').addEventListener('click', () => { clearSimilarMix(); queue.replace([]); rememberQueue(); loadCurrent(false); });
$('nativeQueueToggle').addEventListener('click', () => {
    const visible = $('nativeQueuePanel').hidden;
    $('nativeQueuePanel').hidden = !visible;
    $('nativeQueueToggle').setAttribute('aria-expanded', String(visible));
    placeQueue();
});
$('nativeQueueDock').addEventListener('click', () => {
    queueDock = queueDock === 'side' ? 'below' : 'side';
    remember();
    placeQueue();
    // Moving the panel takes the button with it, and a moved element loses focus.
    $('nativeQueueDock').focus();
});
$('nativeSeek').addEventListener('input', () => {
    seeking = true;
    const duration = Number.isFinite(audio.duration) ? audio.duration : queue.current?.duration || 0;
    $('nativeElapsed').textContent = clock(Number($('nativeSeek').value) / 1000 * duration);
});
$('nativeSeek').addEventListener('change', () => {
    if (Number.isFinite(audio.duration)) audio.currentTime = Number($('nativeSeek').value) / 1000 * audio.duration;
    seeking = false; updateProgress();
});
$('nativeVolume').addEventListener('input', () => { volume = Number($('nativeVolume').value) / 100; muted = false; updateVolume(); });
$('nativeMute').addEventListener('click', () => {
    if (compactControls.matches) setVolumePop(!$('nativeVolumePop').classList.contains('is-open'));
    else { muted = !muted; updateVolume(); }
});
$('nativeMutePop').addEventListener('click', () => { muted = !muted; updateVolume(); });
$('nativeMute').addEventListener('keydown', closeVolumePopOnEscape);
$('nativeVolumePop').addEventListener('keydown', closeVolumePopOnEscape);
// A tap anywhere else puts the slider away. The speaker is left to its own click, or it would close and reopen in one tap.
document.addEventListener('pointerdown', event => {
    if (!$('nativeVolumePop').classList.contains('is-open') || $('nativeVolumePop').contains(event.target) || $('nativeMute').contains(event.target)) return;
    setVolumePop(false);
});
compactControls.addEventListener('change', () => { setVolumePop(false); updateVolume(); });
$('nativeEqToggle').addEventListener('click', () => {
    const visible = $('nativeEqualiser').hidden;
    $('nativeEqualiser').hidden = !visible;
    $('nativeEqToggle').setAttribute('aria-expanded', String(visible));
    // On a phone the button stays in reach while the page scrolls, and the panel does not.
    if (visible) $('nativeEqualiser').scrollIntoView({ block: 'center', behavior: 'smooth' });
});
$('nativeEqBypass').addEventListener('click', () => { eqEnabled = !eqEnabled; updateEQ(); });
$('nativeEqPreset').addEventListener('change', () => {
    const values = eqPresets[$('nativeEqPreset').value];
    if (!values) return;
    eqValues = [...values]; preampDb = 0; eqEnabled = true;
    renderEQ(); updateEQ();
});
$('playerVisualiserToggle').addEventListener('click', async () => {
    if (lyricsOpen) {
        visualEnabled = true;
        setLyricsOpen(false);
    } else {
        visualEnabled = !visualEnabled;
        updateVisualControls();
    }
    if (visualEnabled && visualMode === 'milkdrop') {
        try { await ensureAudio(); await prepareMilkdrop(); } catch (error) { toast(error.message); }
    }
});
$('nativeLyricsToggle').addEventListener('click', () => setLyricsOpen(!lyricsOpen));
$('nativeVisualMode').addEventListener('change', changeVisual);
$('nativePresetNext').addEventListener('click', () => nextPreset().catch(error => toast(error.message)));
$('nativeFullscreen').addEventListener('click', async () => {
    try {
        if (document.fullscreenElement) await document.exitFullscreen();
        else if ($('nativeDisplay').requestFullscreen) await $('nativeDisplay').requestFullscreen();
        else toast('Fullscreen is unavailable in this browser.');
    } catch { toast('This browser could not open fullscreen.'); }
});
audio.addEventListener('trackchange', event => {
    const track = event.detail.track;
    const index = queue.tracks.indexOf(track);
    if (index < 0) { audio.reset(); return; }
    if (queue.current !== track) queue.select(index);
    beginListen(track);
    loadingTrack = false; lastLoadFailed = false;
    renderCurrent(); renderQueue();
    status('NOW PLAYING'); syncTransport();
    rememberQueueSoon();
});
audio.addEventListener('gapless', event => {
    const mode = event.detail.mode;
    const labels = { buffered: 'GAPLESS', ready: 'GAPLESS READY', preparing: 'PREPARING NEXT', unavailable: 'JOIN UNAVAILABLE', streaming: 'STREAMING' };
    $('nativeGapless').textContent = labels[mode] || '';
});
audio.addEventListener('playing', () => {
    if (!playedHere) { playedHere = true; sharePlaceNow(); }
    status('NOW PLAYING'); syncTransport();
    if (!lyricsOpen && visualEnabled && visualMode === 'milkdrop') prepareMilkdrop().then(syncVisuals);
});
// Left playing over silence, Safari's sink loops its last few milliseconds like
// a jackhammer. A track ending on its own is not a pause: the next one follows
// with no tap to restart the sink, perhaps behind a lock screen.
function quietSink() { sinkElement?.pause(); }
audio.addEventListener('pause', () => {
    // The browser sends pause just before ended. nextTrack settles the
    // transport once we know whether there is another song.
    if (audio.ended) return;
    quietSink();
    if (queue.current && !loadingTrack) status('PAUSED');
    syncTransport();
    rememberPlace();
    sharePlaceNow();
});
audio.addEventListener('waiting', () => { status('BUFFERING'); });
audio.addEventListener('ended', () => nextTrack(true));
audio.addEventListener('error', () => {
    if (!audio.getAttribute('src')) return;
    lastLoadFailed = true;
    status('COULD NOT PLAY');
    toast(audio.error?.code === 4 ? 'This format is not supported by your browser. Try another track or browser.' : 'Could not load this track. Check your connection, then press Play to retry.');
    syncTransport();
});
['timeupdate', 'loadedmetadata', 'durationchange', 'seeked'].forEach(event => audio.addEventListener(event, updateProgress));
audio.addEventListener('loadedmetadata', showFormat);
$('playerQuality').value = getStreamQuality();
$('nativeLockScreen').addEventListener('click', () => {
    const wasLocked = wantsSink();
    screenMode = screenModes[screenMode].next;
    const on = wantsSink();
    storageSet(lockScreenKey, screenMode === 'awake' ? 'awake' : on ? '1' : '0');
    if (on !== wasLocked && androidPlayer && audio.track && !loadingTrack) {
        if (on && audio.mode === 'buffered') {
            resumePoint = { track: queue.current, position: audio.currentTime };
            loadCurrent(!audio.paused, true);
        } else {
            // A stream can stay where it is. Cancel any booked buffer on
            // enabling the padlock, or prepare the next one on disabling it.
            audio.streamOnly = on;
            audio.forgetNext();
        }
    }
    if (on !== wasLocked) {
        routeOutput();
        if (!audio.paused) playMediaSessionCompanion();
    }
    syncLockScreen();
    if (screenMode === 'awake') toast('Always On. The screen stays awake while music plays here.');
    else if (on) toast('Lock. Keep playing behind the lock screen.');
    else toast('Unlock. Gapless playback, but music may stop when the screen locks.');
    syncWakeLock();
});
syncLockScreen();
$('playerQuality').addEventListener('change', event => {
    setStreamQuality(event.target.value);
    audio.forgetNext();
    toast(getStreamQuality() === 'original' ? 'Streaming your files as they are, from the next track.' : 'Streaming a smaller copy from the next track.');
});
document.addEventListener('visibilitychange', () => {
    syncWakeLock();
    syncVisuals();
    if (document.hidden) { if (queueSaveTimer) rememberQueue(); else rememberPlace(); sharePlaceNow(); }
    else if (interrupted) ensureAudio().then(resumeInterrupted).catch(() => {});
});
addEventListener('pagehide', () => {
    mixPageActive = false;
    cancelMixCreation();
    stopMixPolling();
    if (queueSaveTimer) rememberQueue(); else rememberPlace();
    sharePlaceNow();
});
addEventListener('pageshow', () => { mixPageActive = true; renderMixStatus(); scheduleMixPoll(); });
// Often enough that a tab killed without warning loses a few seconds, no more.
setInterval(() => { if (!audio.paused) rememberPlace(); }, 5000);
document.addEventListener('keydown', event => {
    if (event.code !== 'Space' || event.altKey || event.ctrlKey || event.metaKey || /^(INPUT|SELECT|TEXTAREA|BUTTON|A)$/.test(event.target.tagName) || event.target.isContentEditable) return;
    event.preventDefault(); togglePlay();
});
if ('mediaSession' in navigator) {
    const actions = { play: () => { if (audio.paused) togglePlay(); }, pause: () => audio.pause(), previoustrack: previousTrack, nexttrack: () => nextTrack(), seekto: details => { if (Number.isFinite(details.seekTime)) audio.currentTime = details.seekTime; }, seekbackward: details => { audio.currentTime = Math.max(0, audio.currentTime - (details.seekOffset || 10)); }, seekforward: details => { if (Number.isFinite(audio.duration)) audio.currentTime = Math.min(audio.duration, audio.currentTime + (details.seekOffset || 10)); } };
    for (const [action, handler] of Object.entries(actions)) { try { navigator.mediaSession.setActionHandler(action, handler); } catch { /* optional browser action */ } }
}
new ResizeObserver(resizeVisualiser).observe($('nativeDisplay'));
const themeChanged = () => { readAccent(); drawResting(); };
new MutationObserver(themeChanged).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', themeChanged);
library.setVisible(storageGet('mg_player_library') !== '0');
// Launched with no signal, the only music within reach is the saved music.
if (isOffline() && saver) library.showMode('saved');
else library.showMode('browse');
renderEQ(); updateEQ(); updateVolume(); setVolumePop(false); updateVisualControls(); renderQueue();
if (prefs.visualEnabled === undefined && reducedMotion.matches) { visualEnabled = false; updateVisualControls(); }
ensurePlaybackCookie().catch(() => {});
// What needs a signal is switched off without one, and back on with it.
let wasOffline = false;
function connectivityChanged(offline) {
    if (offline) {
        closeTrackActions();
        cancelMixCreation();
        stopMixPolling();
    } else scheduleMixPoll();
    renderCurrent();
    renderQueue();
    audio.refreshNext();
    if (offline && !wasOffline) toast(saver ? 'Offline. Saved music still plays; the rest waits for a signal.' : 'Offline. Music that is not already playing waits for a signal.');
    if (offline) {
        library.pauseIndexRetry();
        savedView.disconnected();
        if (library.currentMode() === 'saved') savedView.render();
    } else {
        if (wasOffline) {
            if (library.currentMode() === 'saved') savedView.check({ force: true });
            library.reconnected();
        }
        flushPlays();
        ensurePlaybackCookie().catch(() => {});
    }
    wasOffline = offline;
}
onConnectivity(connectivityChanged);
initConnectivity();
registerWorker();
initInstall();
initSignIn();
if (standalone && saver) askToKeepStorage();
checkServer().then(() => {
    if (isOffline() && saver && library.currentMode() === 'browse') library.showMode('saved');
});
if (!new URLSearchParams(location.search).get('playlist')) { restoreQueue(); offerCarryOn(); }
await library.playRequestedPlaylist();
