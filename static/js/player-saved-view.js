// The Native player's Saved view: what is on this device, how much room it
// takes, and the two settings that govern it (offline quality and the cap).
// Also the slim progress strip shown while a round of saving runs, and the
// banner offering to update copies whose files have changed in the library.
import { $, api, el, icon, fileStem, formatTime, toast, storageGet, storageSet, getOfflineQuality, setOfflineQuality } from './player-library.js';
import { canSave, standalone, storageStatus, isOffline } from './player-app.js';
import { STOP_REASONS } from './player-saved.mjs';
import { compareSaved } from './player-store.mjs';

const CAP_KEY = 'mg_player_saved_cap_mb';
const CAP_CHOICES_MB = [512, 1024, 2048, 4096, 8192];
const DEFAULT_CAP_MB = 2048;

export function capBytes() {
    const chosen = Number(storageGet(CAP_KEY));
    return (CAP_CHOICES_MB.includes(chosen) ? chosen : DEFAULT_CAP_MB) * 1024 * 1024;
}

export function formatBytes(bytes) {
    if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(bytes >= 10 * 1024 ** 3 ? 0 : 1)} GB`;
    if (bytes >= 1024 ** 2) return `${Math.round(bytes / 1024 ** 2)} MB`;
    return `${Math.max(0, Math.round(bytes / 1024))} KB`;
}

const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`;
// Opening Saved again within this long does not ask the server again.
const CHECK_EVERY_MS = 60 * 1000;
const CHECK_BATCH_SIZE = 5000; // The saved-check API's limit per request.

// Two presses, as Played's Clear: the first arms the button, the second means it.
function twoPress(button, idle, armed, action) {
    let timer;
    function reset() {
        clearTimeout(timer);
        timer = undefined;
        button.textContent = idle;
    }
    button.addEventListener('click', async () => {
        if (timer === undefined) {
            button.textContent = armed;
            timer = setTimeout(reset, 4000);
            return;
        }
        reset();
        await action();
    });
    return reset;
}

export function initSavedView({ store, saver, playTracks, addTracks, onChanged, trackActions = () => null }) {
    const list = $('playerSavedList');
    if (!list) return { render() {}, check() {}, disconnected() {} };

    $('playerOfflineQuality').value = getOfflineQuality();
    $('playerOfflineQuality').addEventListener('change', (event) => {
        setOfflineQuality(event.target.value);
        toast(getOfflineQuality() === 'original'
            ? 'New saves keep your files as they are. Already saved tracks stay as they were.'
            : 'New saves use the smaller copy. Already saved tracks stay as they were.');
    });
    $('playerSavedCap').value = String(capBytes() / 1024 / 1024);
    $('playerSavedCap').addEventListener('change', (event) => {
        storageSet(CAP_KEY, event.target.value);
        render();
    });

    const removing = new Set();
    const isUpdating = path => saver?.replacing.has(path);
    async function removeTracks(paths, message) {
        if (!paths.length || paths.some(path => removing.has(path) || isUpdating(path))) return;
        for (const path of paths) removing.add(path);
        try {
            await store.remove(paths);
            toast(message);
        } catch (error) {
            toast(error.message || 'Could not remove that from this device');
        } finally {
            for (const path of paths) removing.delete(path);
            onChanged();
        }
    }

    $('playerSavedPlay').addEventListener('click', () => playTracks(store.tracks()));
    $('playerSavedAdd').addEventListener('click', () => addTracks(store.tracks()));
    twoPress($('playerSavedClear'), 'Remove all', 'Really remove all?', async () => {
        const button = $('playerSavedClear');
        if (saver?.busy) {
            button.disabled = true;
            const done = new Promise(resolve => saver.addEventListener('done', resolve, { once: true }));
            saver.cancel();
            await done;
        }
        const count = store.count;
        removeTracks([...store.records.keys()], `Removed ${plural(count, 'track')} from this device`);
    });

    // What the last check found: the library's current track for each saved
    // path it asked about. Kept rather than the verdicts, so a copy that has
    // just been updated or removed drops out of the banner on the next render.
    let checked = null;
    let checkController = null;
    let lastCheck = 0;

    function outdated(records = store?.list()) {
        if (!checked || isOffline()) return { changed: [], gone: [] };
        return compareSaved(records, checked.fresh, checked.asked);
    }

    function disconnected() {
        checkController?.abort();
        checkController = null;
        checked = null;
        resetRemoveGone();
    }

    // Asks whether the files behind the saved copies have changed or gone.
    // Run on opening Saved and on getting a signal back; nothing downloads
    // until the banner's button is pressed.
    async function check({ force = false } = {}) {
        if (!store?.count || isOffline() || checkController) return;
        if (!force && Date.now() - lastCheck < CHECK_EVERY_MS) return;
        lastCheck = Date.now();
        checked = null;
        resetRemoveGone();
        const controller = new AbortController();
        checkController = controller;
        const timer = setTimeout(() => controller.abort(), 10000);
        const asked = new Map(store.records);
        const paths = [...asked.keys()];
        const fresh = [];
        try {
            for (let start = 0; start < paths.length; start += CHECK_BATCH_SIZE) {
                const data = await api('/api/player/saved-check', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: controller.signal,
                    body: JSON.stringify({ paths: paths.slice(start, start + CHECK_BATCH_SIZE) }),
                });
                // Every batch has to answer before an omitted path can count as gone.
                if (data?.index_ready !== true || !Array.isArray(data.tracks)) return;
                fresh.push(...data.tracks);
            }
            if (!controller.signal.aborted) checked = { fresh, asked };
        } catch { /* No answer. A later check can try again. */ }
        finally {
            clearTimeout(timer);
            if (checkController === controller) {
                checkController = null;
                render();
            }
        }
    }

    $('playerSavedUpdate').addEventListener('click', () => {
        const { changed } = outdated();
        const ready = changed.filter(track => !removing.has(track.path) && !isUpdating(track.path));
        if (!saver || !ready.length) return;
        const added = saver.add(ready, { replace: true });
        if (added && saver.busy) toast(`Updating ${plural(added, 'saved track')}`);
        render();
    });
    const resetRemoveGone = twoPress($('playerSavedRemoveGone'), 'Remove those', 'Really remove them?', async () => {
        const { gone } = outdated();
        if (gone.length) await removeTracks(gone, `Removed ${plural(gone.length, 'track')} that left the library`);
    });

    function row(record, index, tracks, note) {
        const track = record.track;
        const title = track.title || fileStem(track.path);
        const sub = [track.artist, track.album, formatBytes(record.bytes), note].filter(Boolean).join(' · ');
        return el('li', { class: 'player-row is-saved' },
            el('button', { type: 'button', class: 'player-row-main', title: 'Play from here', onclick: () => playTracks(tracks, index) },
                el('span', { class: 'player-row-icon' }, icon('fa-music')),
                el('span', { class: 'player-row-text' },
                    el('span', { class: 'player-row-title', text: title }),
                    el('span', { class: 'player-row-sub', text: sub }))),
            el('span', { class: 'player-row-meta', text: formatTime(track.duration) }),
            trackActions(track),
            el('button', { type: 'button', class: 'player-row-btn', disabled: isUpdating(track.path), title: 'Remove from this device', 'aria-label': `Remove ${title} from this device`,
                onclick: () => removeTracks([track.path], `Removed ${title} from this device`) }, icon('fa-trash-can')),
            el('button', { type: 'button', class: 'player-row-btn', title: 'Add to the queue', 'aria-label': `Add ${title} to the queue`, onclick: () => addTracks([track]) },
                icon('fa-plus')));
    }

    async function render() {
        if (!store) {
            $('playerSavedControls').hidden = true;
            $('playerSavedSummary').textContent = canSave ? 'Saved music is unavailable in this browser.' : 'Saving music needs MusicGrabber on an HTTPS address.';
            $('playerSavedNote').textContent = '';
            list.replaceChildren();
            return;
        }
        const records = store.list();
        const tracks = records.map((record) => record.track);
        const used = store.usage();
        $('playerSavedControls').hidden = false;
        $('playerSavedSummary').textContent = `${plural(records.length, 'track')}, ${formatBytes(used)} of ${formatBytes(capBytes())}`;
        for (const id of ['playerSavedPlay', 'playerSavedAdd', 'playerSavedClear']) $(id).disabled = !records.length;
        const { changed, gone } = outdated(records);
        const changedPaths = new Set(changed.map((track) => track.path));
        const gonePaths = new Set(gone);
        $('playerSavedUpdates').hidden = !changed.length && !gone.length;
        $('playerSavedChanged').hidden = !changed.length;
        $('playerSavedUpdate').disabled = changed.every(track => isUpdating(track.path));
        $('playerSavedChangedText').textContent = `${plural(changed.length, 'saved track')} ${changed.length === 1 ? 'has' : 'have'} changed in your library since ${changed.length === 1 ? 'it was' : 'they were'} saved.`;
        $('playerSavedGone').hidden = !gone.length;
        $('playerSavedRemoveGone').disabled = gone.some(isUpdating);
        $('playerSavedGoneText').textContent = `${plural(gone.length, 'saved track')} ${gone.length === 1 ? 'is' : 'are'} no longer in your library. ${gone.length === 1 ? 'It still plays' : 'They still play'} from this device.`;
        const noteFor = (path) => (gonePaths.has(path) ? 'No longer in the library' : changedPaths.has(path) ? 'Changed in the library' : '');
        list.replaceChildren(...(records.length
            ? records.map((record, index) => row(record, index, tracks, noteFor(record.path)))
            : [el('li', { class: 'player-empty', text: 'Nothing saved yet. Use the download button on a track, a folder, or a playlist, and it will play here with no signal.' })]));
        const { persisted, quota } = await storageStatus();
        const room = quota ? ` This browser allows the player about ${formatBytes(quota)} in all.` : '';
        $('playerSavedNote').textContent = persisted
            ? `Protected: the browser has agreed to keep this.${room}`
            : standalone
                ? `Not protected yet: the browser may clear this if the device runs short of space.${room}`
                : `Not protected: the browser may clear this if space runs short, and Safari clears it after a week unused. Installing the player keeps it safe.${room}`;
    }

    // The strip under the header while a round of saving runs.
    function progress(event) {
        const state = event.detail;
        const strip = $('nativeSaveProgress');
        if (state.busy) {
            strip.hidden = false;
            $('nativeSaveProgressText').textContent = `Saving ${Math.min(state.total, state.done + state.failed + 1)} of ${state.total}${state.stopped ? ', stopping' : ''}`;
            $('nativeSaveProgressBar').style.width = `${state.total ? Math.round((state.done + state.failed) / state.total * 100) : 0}%`;
        } else {
            strip.hidden = true;
        }
    }
    function finished(event) {
        const { done, updated, failed, stopped } = event.detail;
        const fresh = done - updated;
        const parts = [];
        if (fresh || !updated) parts.push(`Saved ${plural(fresh, 'track')} on this device`);
        if (updated) parts.push(`${parts.length ? 'updated' : 'Updated'} ${updated} saved ${updated === 1 ? 'copy' : 'copies'}`);
        if (failed) parts.push(`${failed} could not be fetched`);
        if (stopped && stopped !== 'cancelled') parts.push(`stopped because ${STOP_REASONS[stopped] || stopped}`);
        if (done || failed || stopped) toast(parts.join('; '));
        onChanged();
    }
    if (saver) {
        saver.addEventListener('change', (event) => { progress(event); if (event.detail.done) onChanged(); });
        saver.addEventListener('done', (event) => { progress(event); finished(event); });
        $('nativeSaveCancel').addEventListener('click', () => saver.cancel());
    }

    return { render, check, disconnected };
}
