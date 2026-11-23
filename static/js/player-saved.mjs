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
        this.writing = Promise.resolve();
        this.resetCounts();
    }

    resetCounts() { this.done = 0; this.failed = 0; this.total = 0; this.stopped = ''; }

    get busy() { return this.pending.length > 0 || this.active.size > 0; }

    state() {
        return { done: this.done, failed: this.failed, total: this.total, busy: this.busy, stopped: this.stopped, waiting: this.pending.length + this.active.size };
    }

    emit(type) {
        const event = new Event(type);
        event.detail = this.state();
        this.dispatchEvent(event);
    }

    isQueued(path) { return this.active.has(path) || this.pending.some((track) => track.path === path); }

    // Returns how many tracks joined; saved and already-waiting ones are skipped.
    add(tracks) {
        if (!this.busy) this.resetCounts();
        const seen = new Set();
        const fresh = tracks.filter((track) => {
            if (!track?.path || seen.has(track.path) || this.store.has(track.path) || this.isQueued(track.path)) return false;
            seen.add(track.path);
            return true;
        });
        if (!fresh.length) return 0;
        this.pending.push(...fresh);
        this.total += fresh.length;
        this.emit('change');
        this.pump();
        return fresh.length;
    }

    cancel() { if (this.busy) this.stop('cancelled'); }

    stop(reason) {
        if (!this.stopped) this.stopped = reason;
        this.pending = [];
        if (reason === 'cancelled') for (const controller of this.active.values()) controller.abort();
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
            const remaining = this.capBytes() - this.store.usage() - blob.size;
            if (remaining < 0) throw new SaveStopped('full');
            await this.store.put(track, blob, url, cover?.size <= remaining ? cover : null);
        });
        this.writing = writing.catch(() => {});
        return writing;
    }

    async start(track) {
        const controller = new AbortController();
        this.active.set(track.path, controller);
        try {
            const cap = this.capBytes();
            if (this.store.usage() >= cap) throw new SaveStopped('full');
            await this.authorise();
            const url = this.urlFor(track);
            const response = await this.fetchFile(url, { signal: controller.signal, cache: 'no-store' });
            if (!response.ok) throw new Error(`Could not fetch ${track.path} (${response.status})`);
            const declared = Number(response.headers?.get?.('content-length')) || 0;
            if (declared && this.store.usage() + declared > cap) {
                await response.body?.cancel?.();
                throw new SaveStopped('full');
            }
            const blob = await response.blob();
            if (this.store.usage() + blob.size > this.capBytes()) throw new SaveStopped('full');
            const cover = await this.loadCover(track, controller.signal).catch(() => null);
            await this.save(track, blob, url, cover, controller.signal);
            this.done += 1;
        } catch (error) {
            if (error instanceof SaveStopped) this.stop(error.reason);
            else if (error?.name === 'AbortError') { /* cancelled: already counted as stopped */ }
            else if (error?.name === 'QuotaExceededError') this.stop('quota');
            else if (!this.online()) this.stop('offline');
            else this.failed += 1;
        } finally {
            this.active.delete(track.path);
            this.emit('change');
            this.pump();
        }
    }
}
