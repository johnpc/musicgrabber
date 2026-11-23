// The Native player's Saved view: what is on this device, how much room it
// takes, and the two settings that govern it (offline quality and the cap).
// Also the slim progress strip shown while a round of saving runs.
import { $, el, icon, fileStem, formatTime, toast, storageGet, storageSet, getOfflineQuality, setOfflineQuality } from './player-library.js';
import { canSave, standalone, storageStatus } from './player-app.js';
import { STOP_REASONS } from './player-saved.mjs';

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

export function initSavedView({ store, saver, playTracks, addTracks, onChanged }) {
    const list = $('playerSavedList');
    if (!list) return { render() {} };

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

    async function removeTracks(paths, message) {
        try {
            await store.remove(paths);
            toast(message);
        } catch (error) {
            toast(error.message || 'Could not remove that from this device');
        }
        onChanged();
    }

    $('playerSavedPlay').addEventListener('click', () => playTracks(store.tracks()));
    $('playerSavedAdd').addEventListener('click', () => addTracks(store.tracks()));
    $('playerSavedClear').addEventListener('click', async () => {
        // Two presses, as Played's Clear: the first arms it, the second means it.
        const button = $('playerSavedClear');
        if (button.dataset.armed !== '1') {
            button.dataset.armed = '1';
            button.textContent = 'Really remove all?';
            setTimeout(() => { button.dataset.armed = ''; button.textContent = 'Remove all'; }, 4000);
            return;
        }
        button.dataset.armed = ''; button.textContent = 'Remove all';
        if (saver?.busy) {
            button.disabled = true;
            const done = new Promise(resolve => saver.addEventListener('done', resolve, { once: true }));
            saver.cancel();
            await done;
        }
        const count = store.count;
        removeTracks([...store.records.keys()], `Removed ${plural(count, 'track')} from this device`);
    });

    function row(record, index, tracks) {
        const track = record.track;
        const title = track.title || fileStem(track.path);
        const sub = [track.artist, track.album, formatBytes(record.bytes)].filter(Boolean).join(' · ');
        return el('li', { class: 'player-row is-saved' },
            el('button', { type: 'button', class: 'player-row-main', title: 'Play from here', onclick: () => playTracks(tracks, index) },
                el('span', { class: 'player-row-icon' }, icon('fa-music')),
                el('span', { class: 'player-row-text' },
                    el('span', { class: 'player-row-title', text: title }),
                    el('span', { class: 'player-row-sub', text: sub }))),
            el('span', { class: 'player-row-meta', text: formatTime(track.duration) }),
            el('button', { type: 'button', class: 'player-row-btn', title: 'Remove from this device', 'aria-label': `Remove ${title} from this device`,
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
        list.replaceChildren(...(records.length
            ? records.map((record, index) => row(record, index, tracks))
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
        const { done, failed, stopped } = event.detail;
        const parts = [`Saved ${plural(done, 'track')} on this device`];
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

    return { render };
}
