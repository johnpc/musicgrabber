// Saving music onto this device: a small download queue, two at a time, that
// fetches each track at the offline quality and hands it to SavedStore.
//
// It only runs while the player is open. iPadOS and iOS give a web app no
// background downloads, and the Android-only API was not worth a second path.
// No DOM here, so tests can drive it in Node.

// Why a round of saving stopped early, for the page to say in words.
export const STOP_REASONS = {
    full: 'the storage cap is reached',
    quota: 'this device has no more room for the player',
    offline: 'the connection went',
    cancelled: 'you cancelled it',
};

class SaveStopped extends Error {
    constructor(reason) { super(STOP_REASONS[reason] || reason); this.reason = reason; }
}

export class SaveQueue extends EventTarget {
    constructor({ store, urlFor, authorise = async () => {}, fetchFile = (...args) => globalThis.fetch(...args),
        capBytes = () => Infinity, loadCover = async () => null, online = () => globalThis.navigator?.onLine !== false, concurrency = 2 }) {
        super();
        Object.assign(this, { store, urlFor, authorise, fetchFile, capBytes, loadCover, online, concurrency });
        this.pending = [];
        this.active = new Map();
        // Paths being saved again over an older copy: "Update saved copies".
        this.replacing = new Set();
        this.writing = Promise.resolve();
        this.resetCounts();
    }

    resetCounts() { this.done = 0; this.updated = 0; this.failed = 0; this.total = 0; this.stopped = ''; this.replacing.clear(); }

    get busy() { return this.pending.length > 0 || this.active.size > 0; }

    state() {
        return { done: this.done, updated: this.updated, failed: this.failed, total: this.total, busy: this.busy, stopped: this.stopped, waiting: this.pending.length + this.active.size };
    }

    emit(type, detail = this.state()) {
        const event = new Event(type);
        event.detail = detail;
        this.dispatchEvent(event);
    }

    isQueued(path) { return this.active.has(path) || this.pending.some((track) => track.path === path); }

    // A new batch waits behind these saves, so account for the room they are
    // likely to take. An update only needs the room beyond its old copy.
    estimatedUsage(estimate) {
        let used = this.store.usage();
        const tracks = this.pending.concat(Array.from(this.active.values(), ({ track }) => track));
        for (const track of tracks) {
            if (!this.replacing.has(track.path) && this.store.has(track.path)) continue;
            const held = this.store.records.get(track.path)?.bytes || 0;
            used += Math.max(0, estimate(track) - held);
        }
        return used;
    }

    // Returns how many tracks joined; saved and already-waiting ones are skipped.
    // With replace, saved ones are fetched again and take the old copy's place,
    // which stays put (and playable) until the new one has fully arrived.
    add(tracks, { replace = false } = {}) {
        if (!this.busy) this.resetCounts();
        const seen = new Set();
        const fresh = tracks.filter((track) => {
            if (!track?.path || seen.has(track.path) || this.isQueued(track.path)) return false;
            if (replace ? !this.store.has(track.path) : this.store.has(track.path)) return false;
            seen.add(track.path);
            return true;
        });
        if (!fresh.length) return 0;
        if (replace) for (const track of fresh) this.replacing.add(track.path);
        this.pending.push(...fresh);
        this.total += fresh.length;
        this.emit('change');
        this.pump();
        return fresh.length;
    }

    cancel() { if (this.busy) this.stop('cancelled'); }

    // Room in use, not counting a copy that this save is about to replace.
    usageFor(path) {
        const held = this.replacing.has(path) ? (this.store.records.get(path)?.bytes || 0) : 0;
        return this.store.usage() - held;
    }

    stop(reason) {
        if (!this.stopped) this.stopped = reason;
        for (const track of this.pending) this.replacing.delete(track.path);
        this.pending = [];
        if (reason === 'cancelled') for (const { controller } of this.active.values()) controller.abort();
        this.emit('change');
        // 'done' comes from pump(), once the downloads still running have finished.
    }

    pump() {
        while (this.active.size < this.concurrency && this.pending.length) this.start(this.pending.shift());
        if (!this.busy) this.emit('done');
    }

    save(track, blob, url, cover, signal) {
        // Downloads can overlap. Check the cap and commit one at a time so
        // each write accounts for the one that has just finished.
        const writing = this.writing.then(async () => {
            if (signal.aborted) throw new DOMException('Cancelled', 'AbortError');
            const remaining = this.capBytes() - this.usageFor(track.path) - blob.size;
            if (remaining < 0) throw new SaveStopped('full');
            await this.store.put(track, blob, url, cover?.size <= remaining ? cover : null);
        });
        this.writing = writing.catch(() => {});
        return writing;
    }

    async start(track) {
        const controller = new AbortController();
        this.active.set(track.path, { track, controller });
        try {
            const cap = this.capBytes();
            if (this.usageFor(track.path) >= cap) throw new SaveStopped('full');
            await this.authorise();
            const url = this.urlFor(track);
            const response = await this.fetchFile(url, { signal: controller.signal, cache: 'no-store' });
            if (!response.ok) throw new Error(`Could not fetch ${track.path} (${response.status})`);
            const declared = Number(response.headers?.get?.('content-length')) || 0;
            if (declared && this.usageFor(track.path) + declared > cap) {
                await response.body?.cancel?.();
                throw new SaveStopped('full');
            }
            const blob = await response.blob();
            if (this.usageFor(track.path) + blob.size > this.capBytes()) throw new SaveStopped('full');
            const cover = await this.loadCover(track, controller.signal).catch(() => null);
            await this.save(track, blob, url, cover, controller.signal);
            this.done += 1;
            if (this.replacing.has(track.path)) {
                this.updated += 1;
                this.emit('updated', track.path);
            }
        } catch (error) {
            if (error instanceof SaveStopped) this.stop(error.reason);
            else if (error?.name === 'AbortError') { /* cancelled: already counted as stopped */ }
            else if (error?.name === 'QuotaExceededError') this.stop('quota');
            else if (!this.online()) this.stop('offline');
            else this.failed += 1;
        } finally {
            this.active.delete(track.path);
            this.replacing.delete(track.path);
            this.emit('change');
            this.pump();
        }
    }
}

// --- saving the queue in one go ---------------------------------------------------

// The queue in the order its tracks are worth saving: the playing one to the
// end, then round to the ones before it, so what plays next is safe first.
// Saved tracks and repeats of a path already listed are left out.
export function queueSaveOrder(tracks, currentIndex, isSaved) {
    const start = currentIndex > 0 && currentIndex < tracks.length ? currentIndex : 0;
    const seen = new Set();
    return [...tracks.slice(start), ...tracks.slice(0, start)].filter((track) => {
        if (!track?.path || seen.has(track.path) || isSaved(track.path)) return false;
        seen.add(track.path);
        return true;
    });
}

// Guesses for a track the index knows little about: four minutes, Medium.
const GUESS_SECONDS = 240;
const GUESS_KBPS = 160;

// Roughly how many bytes saving a track takes. reducedKbps is the smaller copy
// the device will be sent, or null when the file goes as it is (Original, or
// already that small). A guess for lossless, which varies with the music.
export function estimateBytes(track, reducedKbps = null) {
    const seconds = track?.duration > 0 ? track.duration : GUESS_SECONDS;
    const kbps = reducedKbps > 0 ? reducedKbps : track?.bitrate_kbps > 0 ? track.bitrate_kbps : GUESS_KBPS;
    return Math.round(seconds * kbps * 125);
}

// The longest run from the front that fits in the room left. `needed` is
// what the lot would take, so the page can say how far over it is.
export function fitInRoom(tracks, roomBytes, estimate) {
    const room = Math.max(0, roomBytes);
    const fits = [];
    let needed = 0;
    let full = false;
    for (const track of tracks) {
        const bytes = estimate(track);
        needed += bytes;
        if (!full && needed <= room) fits.push(track);
        else full = true;
    }
    return { fits, needed, room };
}
