// What the Native player keeps on this device beyond its settings: saved music
// and plays waiting to be sent. IndexedDB, because a few hundred songs do not
// fit in localStorage and should not try.
//
// Everything is keyed by account, so two people sharing a tablet keep their
// own. The queue and preferences stay in localStorage (player2.js): the same
// eviction rules cover both, and navigator.storage.persist() protects both.
//
// No DOM here, so tests can drive it in Node with a backend of their own.

const DB_NAME = 'musicgrabber-player';
const DB_VERSION = 1;
// Metadata apart from the audio, so listing what is saved never reads a song.
export const STORES = ['saved_meta', 'saved_blobs', 'outbox'];
// Plays waiting for a signal. A month of heavy listening, give or take; past
// it the oldest go, rather than the device filling up with a diary.
export const OUTBOX_LIMIT = 1000;

// The backend is three calls: get, getAll, and write (one transaction across
// stores, so a song and its record arrive or vanish together).
export function idbBackend(factory = globalThis.indexedDB) {
    let opening = null;
    const open = () => {
        opening ??= new Promise((resolve, reject) => {
            const request = factory.open(DB_NAME, DB_VERSION);
            request.onupgradeneeded = () => {
                for (const name of STORES) {
                    if (!request.result.objectStoreNames.contains(name)) request.result.createObjectStore(name);
                }
            };
            request.onsuccess = () => resolve(request.result);
            request.onerror = () => reject(request.error);
            request.onblocked = () => reject(new Error('Another window is updating the player\'s storage. Close it and try again.'));
        }).catch((error) => { opening = null; throw error; });
        return opening;
    };
    const read = (store, call) => open().then((db) => new Promise((resolve, reject) => {
        const request = call(db.transaction(store).objectStore(store));
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
    }));
    return {
        get: (store, key) => read(store, (s) => s.get(key)).then((value) => value ?? null),
        getAll: (store) => read(store, (s) => s.getAll()),
        async write(ops) {
            const db = await open();
            const tx = db.transaction([...new Set(ops.map((op) => op.store))], 'readwrite');
            for (const op of ops) {
                const store = tx.objectStore(op.store);
                if (op.delete) store.delete(op.key); else store.put(op.value, op.key);
            }
            await new Promise((resolve, reject) => {
                tx.oncomplete = () => resolve();
                tx.onerror = () => reject(tx.error);
                tx.onabort = () => reject(tx.error || new DOMException('The write was abandoned', 'AbortError'));
            });
        },
    };
}

// Artist, album, disc, track: an album saved in one go plays back in order.
export function savedOrder(a, b) {
    const text = (record, field) => String(record.track[field] || '').toLocaleLowerCase();
    const number = (record, field) => Number(record.track[field]) || 0;
    return text(a, 'artist').localeCompare(text(b, 'artist'))
        || text(a, 'album').localeCompare(text(b, 'album'))
        || number(a, 'disc_no') - number(b, 'disc_no')
        || number(a, 'track_no') - number(b, 'track_no')
        || a.path.localeCompare(b.path);
}

// Saved copies against the library as it is now. `fresh` is what
// /api/player/saved-check returned for `asked` (the paths sent): a track per
// path still in the library, each with its current rev. `asked` holds the saved
// records at the time of the check, so a new copy never gets an older verdict.
// A path that did not come back has left the library ("gone"); one whose
// rev differs was retagged or re-encoded since it was saved ("changed", with
// the fresh track to save in its place). A copy saved before revs existed has
// none, so it counts as changed and is refreshed once. An empty fresh rev
// means the index cannot say just now, so that copy is left alone.
export function compareSaved(records, fresh, asked) {
    const current = new Map(fresh.map((track) => [track.path, track]));
    const changed = [];
    const gone = [];
    for (const record of records) {
        if (asked.get(record.path) !== record) continue;
        const now = current.get(record.path);
        if (!now) gone.push(record.path);
        else if (now.rev && now.rev !== record.track.rev) changed.push(now);
    }
    return { changed, gone };
}

// The saved music of one account. load() once; after that has(), usage() and
// list() answer from memory, which the queue's markers need on every render.
export class SavedStore {
    constructor(backend, user) {
        this.backend = backend;
        this.user = String(user || 'default');
        this.records = new Map();
        this.loading = null;
    }

    key(path) { return `${this.user}\n${path}`; }

    load() {
        this.loading ??= this.backend.getAll('saved_meta').then((rows) => {
            for (const row of rows || []) if (row?.user === this.user && row.path) this.records.set(row.path, row);
            return this;
        });
        return this.loading;
    }

    has(path) { return this.records.has(path); }
    get count() { return this.records.size; }
    usage() { let total = 0; for (const record of this.records.values()) total += record.bytes || 0; return total; }
    list() { return [...this.records.values()].sort(savedOrder); }
    tracks() { return this.list().map((record) => record.track); }

    // The song itself, with the address it was fetched from (which says what
    // quality it is), or null if it is not saved.
    async get(path) {
        const record = this.records.get(path);
        if (!record) return null;
        const blob = await this.backend.get('saved_blobs', this.key(path));
        return blob ? { blob, source: record.source, record } : null;
    }

    cover(path) { return this.backend.get('saved_blobs', this.coverKey(path)); }

    coverKey(path) { return `\n${this.key(path)}`; }

    async put(track, blob, source, cover = null) {
        const record = { user: this.user, path: track.path, track: { ...track }, bytes: blob.size + (cover?.size || 0), type: blob.type || '', source, savedAt: Date.now() };
        const key = this.key(track.path);
        await this.backend.write([
            { store: 'saved_blobs', key, value: blob },
            { store: 'saved_meta', key, value: record },
            { store: 'saved_blobs', key: this.coverKey(track.path), value: cover, delete: !cover },
        ]);
        this.records.set(track.path, record);
        return record;
    }

    async remove(paths) {
        const gone = paths.filter((path) => this.records.has(path));
        if (!gone.length) return 0;
        await this.backend.write(gone.flatMap((path) => [
            { store: 'saved_blobs', key: this.key(path), delete: true },
            { store: 'saved_meta', key: this.key(path), delete: true },
            { store: 'saved_blobs', key: this.coverKey(path), delete: true },
        ]));
        for (const path of gone) this.records.delete(path);
        return gone.length;
    }

    removeAll() { return this.remove([...this.records.keys()]); }
}

// Plays heard with no signal, oldest first, until the server takes them.
// Their order key only ever goes up: the clock in microseconds, nudged past
// the last one when two plays land in the same instant.
let lastSequence = 0;
export class Outbox {
    constructor(backend, user) {
        this.backend = backend;
        this.user = String(user || 'default');
        this.flushing = null;
    }

    async list() {
        const rows = await this.backend.getAll('outbox');
        return (rows || []).filter((row) => row?.user === this.user).sort((a, b) => a.seq - b.seq);
    }

    async add(play) {
        const seq = lastSequence = Math.max(Date.now() * 1000, lastSequence + 1);
        const item = { ...play, user: this.user, seq, key: `${this.user}\n${seq}` };
        const waiting = await this.list();
        const overflow = waiting.slice(0, Math.max(0, waiting.length + 1 - OUTBOX_LIMIT));
        await this.backend.write([
            ...overflow.map((old) => ({ store: 'outbox', key: old.key, delete: true })),
            { store: 'outbox', key: item.key, value: item },
        ]);
        return item;
    }

    // send(play) answers 'sent', 'drop' (the server refused it for good: a
    // track no longer in the library, say), or 'retry' (no signal). The first
    // 'retry' stops the round, so a dead connection costs one request, not a
    // thousand. Resolves true when nothing is left waiting.
    flush(send) {
        this.flushing ??= (async () => {
            try {
                for (const item of await this.list()) {
                    const outcome = await send(item);
                    if (outcome === 'retry') return false;
                    await this.backend.write([{ store: 'outbox', key: item.key, delete: true }]);
                }
                return true;
            } finally { this.flushing = null; }
        })();
        return this.flushing;
    }
}
