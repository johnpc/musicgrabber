"""Saved music on the device, and the Native player carrying on without a signal.

The modules behind it (static/js/player-store.mjs, player-saved.mjs, and the
offline parts of player-audio.mjs and player-queue.mjs) keep away from the DOM
so Node can drive them here. IndexedDB is not in Node, so the store runs on a
small in-memory backend with the same three calls; the real one is exercised
in a browser, by hand, on Karl's iPad and Android phone (see the task's
device checklist).
"""
import shutil
import subprocess

import pytest

from app_source import ROOT

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

# The backend's whole contract: get, getAll, and an all-or-nothing write.
MEMORY_BACKEND = r"""
export function memoryBackend({ failWrite = null } = {}) {
    const stores = new Map();
    const store = name => stores.get(name) ?? stores.set(name, new Map()).get(name);
    return {
        stores,
        get: async (name, key) => store(name).get(key) ?? null,
        getAll: async name => [...store(name).values()],
        async write(ops) {
            if (failWrite) throw failWrite();
            for (const op of ops) op.delete ? store(op.store).delete(op.key) : store(op.store).set(op.key, op.value);
        },
    };
}
"""


def _run_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for native player checks")
    result = subprocess.run(
        [node, "--input-type=module", "-e", script.replace("/*BACKEND*/", MEMORY_BACKEND)],
        cwd=ROOT, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_saved_music_is_kept_per_account_and_listed_in_album_order():
    _run_node(r"""
import assert from 'node:assert/strict';
import { SavedStore, savedOrder } from './static/js/player-store.mjs';
/*BACKEND*/
const backend = memoryBackend();
const mine = await new SavedStore(backend, 'u1').load();
const track = (path, extra = {}) => ({ path, artist: 'Blur', album: 'Parklife', ...extra });
await mine.put(track('b/02.flac', { track_no: 2 }), new Blob(['two!'], { type: 'audio/ogg' }), '/api/player/stream?path=b%2F02.flac&quality=medium');
await mine.put(track('b/01.flac', { track_no: 1 }), new Blob(['one'], { type: 'audio/ogg' }), '/s1', new Blob(['art']));
await mine.put(track('a/x.flac', { artist: 'Air', album: 'Moon Safari' }), new Blob(['x']), '/sx');
assert.ok(mine.has('b/01.flac'));
assert.equal(mine.count, 3);
assert.equal(mine.usage(), 11);
assert.deepEqual(mine.list().map(r => r.path), ['a/x.flac', 'b/01.flac', 'b/02.flac'], 'artist, album, then track');
assert.deepEqual(mine.tracks().map(t => t.path), ['a/x.flac', 'b/01.flac', 'b/02.flac']);

const got = await mine.get('b/02.flac');
assert.equal(await got.blob.text(), 'two!');
assert.equal(got.source, '/api/player/stream?path=b%2F02.flac&quality=medium');
assert.equal(await mine.get('not/saved.flac'), null);

// Another account on the same tablet sees none of it, and a fresh load sees it all again.
const theirs = await new SavedStore(backend, 'u2').load();
assert.equal(theirs.count, 0);
assert.equal(await theirs.cover('b/01.flac'), null);
const reopened = await new SavedStore(backend, 'u1').load();
assert.equal(reopened.count, 3);
assert.equal(await (await reopened.cover('b/01.flac')).text(), 'art');

// Removing takes the song and its record together.
assert.equal(await mine.remove(['b/01.flac', 'never.flac']), 1);
assert.ok(!mine.has('b/01.flac'));
assert.equal(await mine.cover('b/01.flac'), null);
assert.equal(backend.stores.get('saved_blobs').size, 2);
assert.equal(await mine.removeAll(), 2);
assert.equal(mine.usage(), 0);
assert.equal(backend.stores.get('saved_blobs').size, 0);
assert.equal(backend.stores.get('saved_meta').size, 0);

// Disc before track.
const rec = (path, t) => ({ path, track: { artist: 'A', album: 'B', ...t } });
assert.ok(savedOrder(rec('x', { disc_no: 1, track_no: 9 }), rec('y', { disc_no: 2, track_no: 1 })) < 0);
""")


def test_plays_wait_in_the_outbox_and_go_oldest_first_until_the_signal_drops():
    _run_node(r"""
import assert from 'node:assert/strict';
import { Outbox, OUTBOX_LIMIT } from './static/js/player-store.mjs';
/*BACKEND*/
const backend = memoryBackend();
const outbox = new Outbox(backend, 'u1');
for (const path of ['a', 'b', 'c', 'd']) await outbox.add({ path, listened_seconds: 150, duration: 300, played_at: 1000 });
await new Outbox(backend, 'u2').add({ path: 'theirs' });
assert.deepEqual((await outbox.list()).map(p => p.path), ['a', 'b', 'c', 'd']);

// 'b' is refused for good (gone from the library) and dropped; 'c' meets a dead signal.
const sent = [];
const answers = { a: 'sent', b: 'drop', c: 'retry' };
assert.equal(await outbox.flush(async play => { sent.push(play.path); return answers[play.path] || 'sent'; }), false);
assert.deepEqual(sent, ['a', 'b', 'c'], 'the first retry stops the round');
assert.deepEqual((await outbox.list()).map(p => p.path), ['c', 'd']);
assert.equal(await outbox.flush(async () => 'sent'), true);
assert.deepEqual(await outbox.list(), []);
assert.equal((await new Outbox(backend, 'u2').list()).length, 1, 'other accounts wait their turn');

// A month offline does not fill the device: past the limit the oldest go.
for (let i = 0; i < OUTBOX_LIMIT + 3; i++) await outbox.add({ path: `t${i}` });
const kept = await outbox.list();
assert.equal(kept.length, OUTBOX_LIMIT);
assert.equal(kept[0].path, 't3');
""")


def test_saving_fetches_at_the_offline_address_and_stops_at_the_cap():
    _run_node(r"""
import assert from 'node:assert/strict';
import { SavedStore } from './static/js/player-store.mjs';
import { SaveQueue } from './static/js/player-saved.mjs';
/*BACKEND*/
const settle = () => new Promise(resolve => setTimeout(resolve, 0));
const until = async test => { for (let i = 0; i < 200 && !test(); i++) await settle(); assert.ok(test(), 'timed out'); };
const response = (body, ok = true, status = 200) => ({ ok, status, headers: new Map([['content-length', String(body.length)]]), blob: async () => new Blob([body]) });

const store = await new SavedStore(memoryBackend(), 'u1').load();
const fetched = [];
let authorised = 0;
let cap = 10;
const queue = new SaveQueue({
    store, capBytes: () => cap, authorise: async () => { authorised += 1; },
    urlFor: track => `/stream?path=${track.path}&quality=medium`,
    fetchFile: async url => { fetched.push(url); return url.includes('broken') ? response('', false, 500) : response('abcd'); },
    online: () => true,
});
const done = [];
queue.addEventListener('done', event => done.push(event.detail));
assert.equal(queue.add([{ path: 'a' }, { path: 'b' }, { path: 'a' }, { path: 'broken' }]), 3, 'duplicates are skipped');
assert.equal(queue.estimatedUsage(() => 4), 12, 'counts both active fetches and pending tracks');
await until(() => done.length === 1);
assert.equal(queue.estimatedUsage(() => 4), 8, 'only the finished copies still take room');
assert.deepEqual(store.list().map(r => r.path), ['a', 'b']);
assert.equal(store.list()[0].source, '/stream?path=a&quality=medium');
assert.deepEqual(done[0], { done: 2, updated: 0, failed: 1, total: 3, busy: false, stopped: '', waiting: 0 });
assert.equal(authorised, 3);
assert.equal(queue.add([{ path: 'a' }]), 0, 'already saved');

// 8 bytes used of 10: the next 4-byte song would not fit, so the round stops there.
assert.equal(queue.add([{ path: 'c' }, { path: 'd' }]), 2);
await until(() => done.length === 2);
assert.equal(done[1].stopped, 'full');
assert.ok(!store.has('c') && !store.has('d'));

// Each overlapping fetch fits by itself, but only one can commit under the cap.
cap = 14;
assert.equal(queue.add([{ path: 'c' }, { path: 'd' }]), 2);
await until(() => done.length === 3);
assert.equal(done[2].done, 1);
assert.equal(done[2].stopped, 'full');
assert.equal(store.usage(), 12);

// A device that runs out of room says so rather than counting failures.
cap = Infinity;
const full = new SaveQueue({
    store: { has: () => false, usage: () => 0, put: async () => { throw new DOMException('No room', 'QuotaExceededError'); } },
    urlFor: t => t.path, fetchFile: async () => response('abcd'), online: () => true,
});
const fullDone = [];
full.addEventListener('done', event => fullDone.push(event.detail));
full.add([{ path: 'x' }, { path: 'y' }, { path: 'z' }]);
await until(() => fullDone.length === 1);
assert.equal(fullDone[0].stopped, 'quota');
assert.equal(fullDone[0].failed, 0);

// Losing the signal half way is a stop, not a pile of failures; cancel aborts what is running.
let online = true;
const flaky = new SaveQueue({
    store: await new SavedStore(memoryBackend(), 'u1').load(), urlFor: t => t.path, online: () => online,
    fetchFile: async (url, { signal }) => {
        if (url === 'slow') return new Promise((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('Cancelled', 'AbortError'))));
        online = false; throw new TypeError('Failed to fetch');
    },
});
const flakyDone = [];
flaky.addEventListener('done', event => flakyDone.push(event.detail));
flaky.add([{ path: 'slow' }, { path: 'gone' }, { path: 'never' }]);
await until(() => flaky.state().stopped === 'offline');
flaky.cancel();
await until(() => flakyDone.length === 1);
assert.equal(flakyDone[0].stopped, 'offline');
assert.equal(flakyDone[0].done, 0);
""")


def test_saved_copies_are_compared_with_the_library_as_it_is_now():
    _run_node(r"""
import assert from 'node:assert/strict';
import { SavedStore, compareSaved } from './static/js/player-store.mjs';
/*BACKEND*/
const store = await new SavedStore(memoryBackend(), 'u1').load();
const blob = () => new Blob(['x']);
await store.put({ path: 'same', rev: 'r1' }, blob(), '/s');
await store.put({ path: 'retagged', rev: 'r1', title: 'Old' }, blob(), '/s');
await store.put({ path: 'upgraded', rev: 'r1' }, blob(), '/s');
await store.put({ path: 'before-revs' }, blob(), '/s');
await store.put({ path: 'mid-rescan', rev: 'r1' }, blob(), '/s');
await store.put({ path: 'replaced-since', rev: 'r1' }, blob(), '/s');
const asked = new Map(store.records);
await store.put({ path: 'saved-since', rev: 'r1' }, blob(), '/s');
await store.put({ path: 'replaced-since', rev: 'r2' }, blob(), '/s');
const fresh = [
    { path: 'same', rev: 'r1' },
    { path: 'retagged', rev: 'r2', title: 'New' },
    { path: 'before-revs', rev: 'r9' },
    { path: 'mid-rescan', rev: '' },
];
const { changed, gone } = compareSaved(store.list(), fresh, asked);
// Changed comes back as the fresh track, new tags and rev included, ready to save.
assert.deepEqual(changed.map(t => [t.path, t.rev]).sort(), [['before-revs', 'r9'], ['retagged', 'r2']]);
assert.equal(changed.find(t => t.path === 'retagged').title, 'New');
// A copy added or replaced after the check is not judged.
assert.deepEqual(gone, ['upgraded']);
// An index that cannot say (empty rev) leaves the copy alone.
assert.ok(!changed.some(t => t.path === 'mid-rescan'));
// Nothing asked, nothing judged.
assert.deepEqual(compareSaved(store.list(), [], new Map()), { changed: [], gone: [] });
""")


def test_updating_a_saved_copy_replaces_it_only_once_the_new_one_has_arrived():
    _run_node(r"""
import assert from 'node:assert/strict';
import { SavedStore, compareSaved } from './static/js/player-store.mjs';
import { SaveQueue } from './static/js/player-saved.mjs';
/*BACKEND*/
const settle = () => new Promise(resolve => setTimeout(resolve, 0));
const until = async test => { for (let i = 0; i < 200 && !test(); i++) await settle(); assert.ok(test(), 'timed out'); };
const response = (body, ok = true, status = 200) => ({ ok, status, headers: new Map([['content-length', String(body.length)]]), blob: async () => new Blob([body]) });

const store = await new SavedStore(memoryBackend(), 'u1').load();
await store.put({ path: 'a', rev: 'old', title: 'Old A' }, new Blob(['aaaa']), '/s?path=a&quality=low');
await store.put({ path: 'b', rev: 'old' }, new Blob(['bbbb']), '/s?path=b');
let cap = 9;
let body = 'NEWA!';
const queue = new SaveQueue({
    store, capBytes: () => cap, urlFor: track => `/s?path=${track.path}&quality=medium`,
    fetchFile: async url => (url.includes('broken') || url.includes('path=b') ? response('', false, 500) : response(body)),
    online: () => true,
});
const done = [];
queue.addEventListener('done', event => done.push(event.detail));
const updated = [];
queue.addEventListener('updated', event => updated.push(event.detail));

// A plain save still skips what is saved; an update skips what is not.
assert.equal(queue.add([{ path: 'a', rev: 'new' }]), 0);
assert.equal(queue.add([{ path: 'never-saved', rev: 'new' }], { replace: true }), 0);

// 8 of 9 bytes used. The new 5-byte copy fits only because the old 4 make way.
assert.equal(queue.add([{ path: 'a', rev: 'new', title: 'New A' }], { replace: true }), 1);
assert.equal(queue.estimatedUsage(() => 5), 9, 'only the extra byte needs reserving');
assert.equal(queue.estimatedUsage(() => 2), 8, 'the old copy still needs its room until the update succeeds');
await until(() => done.length === 1);
assert.deepEqual([done[0].done, done[0].updated, done[0].failed, done[0].stopped], [1, 1, 0, '']);
assert.equal(store.usage(), 9);
const a = await store.get('a');
assert.equal(await a.blob.text(), 'NEWA!');
assert.equal(a.record.track.rev, 'new');
assert.equal(a.record.track.title, 'New A');
assert.equal(a.source, '/s?path=a&quality=medium');
assert.equal(queue.replacing.size, 0);
assert.deepEqual(compareSaved(store.list(), [{ path: 'a', rev: 'new' }, { path: 'b', rev: 'old' }], new Map(store.records)),
    { changed: [], gone: [] }, 'an updated copy drops out of the banner');

// A failed fetch leaves the old copy exactly where it was, still playable.
assert.equal(queue.add([{ path: 'b', rev: 'new' }], { replace: true }), 1);
await until(() => done.length === 2);
assert.deepEqual([done[1].done, done[1].updated, done[1].failed], [0, 0, 1]);
const b = await store.get('b');
assert.equal(await b.blob.text(), 'bbbb');
assert.equal(b.record.track.rev, 'old');

// Too big even with the old copy gone: the round stops at the cap and keeps the old one.
body = 'far too long for the cap';
assert.equal(queue.add([{ path: 'a', rev: 'newer' }], { replace: true }), 1);
await until(() => done.length === 3);
assert.equal(done[2].stopped, 'full');
assert.equal((await store.get('a')).record.track.rev, 'new');

// A cancelled round leaves no replacement pending behind it.
let release;
const slow = new SaveQueue({
    store, capBytes: () => Infinity, urlFor: track => track.path, online: () => true, concurrency: 1,
    fetchFile: (url, { signal }) => new Promise((resolve, reject) => {
        release = () => resolve(response('x'));
        signal.addEventListener('abort', () => reject(new DOMException('Cancelled', 'AbortError')));
    }),
});
const slowDone = [];
slow.addEventListener('done', event => slowDone.push(event.detail));
assert.equal(slow.add([{ path: 'a', rev: 'z' }, { path: 'b', rev: 'z' }], { replace: true }), 2);
await until(() => Boolean(release));
slow.cancel();
await until(() => slowDone.length === 1);
assert.equal(slow.replacing.size, 0);
assert.equal((await store.get('a')).record.track.rev, 'new', 'cancelled, so untouched');
assert.deepEqual(updated, ['a'], 'only a committed replacement invalidates playback');
""")


def test_a_saved_track_plays_without_the_network_or_the_playback_cookie():
    _run_node(r"""
import assert from 'node:assert/strict';
import { GaplessAudio, TrackBufferLoader } from './static/js/player-audio.mjs';
const settle = () => new Promise(resolve => setImmediate(resolve));
class Media extends EventTarget { paused = true; src = ''; pause() {} load() {} removeAttribute(name) { if (name === 'src') this.src = ''; } getAttribute(name) { return name === 'src' ? this.src || null : null; } }
const decoded = [];
const context = {
    sampleRate: 48000, currentTime: 10,
    createBufferSource() { return { connect() {}, disconnect() {}, start() {}, stop() {} }; },
    createMediaElementSource() { return { connect() {} }; },
    decodeAudioData: async bytes => { decoded.push(new TextDecoder().decode(bytes)); return { duration: 2, length: 96000, sampleRate: 48000, numberOfChannels: 2 }; },
};
const savedCopy = { blob: new Blob(['saved bytes']), source: '/api/player/stream?path=a&quality=medium' };
const local = async track => (track.path === 'a' ? savedCopy : null);

// The loader alone: no cookie, no fetch, for a saved track.
const loader = new TrackBufferLoader(context, {
    urlFor: t => `/stream?path=${t.path}`, local,
    authorise: async () => assert.fail('a saved track needs no cookie'),
    fetchFile: async () => assert.fail('a saved track needs no network'),
});
await loader.get({ path: 'a', duration: 2 });
assert.deepEqual(decoded, ['saved bytes']);

// Through the player: the saved copy is what plays, and it says so.
let authorised = 0;
const fetched = [];
const tracks = [{ path: 'a', duration: 2 }, { path: 'b', duration: 2 }];
const player = new GaplessAudio(new Media(), {
    urlFor: t => `/stream?path=${t.path}`, authorise: async () => { authorised += 1; }, nextTrack: () => tracks[1], local,
});
player.connect(context, {});
player.loader.fetchFile = async url => { fetched.push(url); return { ok: true, headers: new Map(), arrayBuffer: async () => new TextEncoder().encode('network').buffer }; };
await player.loadTrack(tracks[0]);
assert.equal(player.playingSaved, true);
assert.equal(player.playingSrc, savedCopy.source, 'the format line can still say what quality was saved');
await player.play(); await settle();
assert.deepEqual(fetched, ['/stream?path=b'], 'only the unsaved next track touches the network');
assert.equal(authorised, 1);
player.reset();

// Too long to decode ahead: it streams from the device through a blob: address, freed on reset.
const created = [], revoked = [];
URL.createObjectURL = blob => { created.push(blob); return 'blob:saved-1'; };
URL.revokeObjectURL = url => revoked.push(url);
const media = new Media();
const long = new GaplessAudio(media, { urlFor: t => `/stream?path=${t.path}`, authorise: async () => {}, nextTrack: () => null, local, warning() {} });
long.connect(context, {});
await long.loadTrack({ path: 'a', duration: 7200 });
assert.equal(long.mode, 'streaming');
assert.equal(media.src, 'blob:saved-1');
assert.equal(created[0], savedCopy.blob);
assert.equal(long.playingSaved, true);
assert.equal(long.playingSrc, savedCopy.source);
long.reset();
assert.deepEqual(revoked, ['blob:saved-1']);
await long.loadTrack({ path: 'b', duration: 7200 });
assert.equal(media.src, '/stream?path=b', 'an unsaved long track streams from the server as before');
assert.equal(long.playingSaved, false);
""")


def test_offline_the_queue_passes_over_what_is_not_saved():
    _run_node(r"""
import assert from 'node:assert/strict';
import { PlayerQueue } from './static/js/player-queue.mjs';
const tracks = ['a', 'b', 'c', 'd', 'e'].map(path => ({ path }));
const saved = new Set(['a', 'c', 'e']);
const q = new PlayerQueue();
q.replace(tracks, 0);
q.playable = track => saved.has(track.path);

assert.equal(q.peekNext().path, 'c');
assert.equal(q.next().path, 'c');
assert.equal(q.next().path, 'e');
assert.equal(q.next(), null, 'nothing saved further on');
q.repeat = 'all';
assert.equal(q.peekNext().path, 'a', 'repeat-all goes round to the first saved track');
assert.equal(q.previous().path, 'c');
assert.equal(q.previous().path, 'a');
assert.equal(q.previous().path, 'e', 'and back round the other way');
q.repeat = 'off';
q.select(0);
assert.equal(q.previous().path, 'a', 'nothing earlier: Previous starts this one again');

// Repeat-one keeps a saved track, but will not loop one that cannot play.
q.repeat = 'one';
q.select(2);
assert.equal(q.peekNext(true).path, 'c');
q.select(1);
assert.equal(q.peekNext(true).path, 'c');
q.repeat = 'off';

// Shuffle: only saved entries come up, and Previous skips history that cannot play.
q.replace(tracks, 0);
q.setShuffle(true);
const heard = [q.current.path];
for (let next; (next = q.next()); ) heard.push(next.path);
assert.deepEqual([...heard].sort(), ['a', 'c', 'e']);
q.history.push(tracks[1]); // something heard online before the signal went
const before = q.current.path;
const back = q.previous();
assert.ok(saved.has(back.path) && back.path !== before);
assert.ok(q.history.includes(tracks[1]), 'kept for when it can play again');

// Online again, everything plays, and the order is exactly as it always was.
q.setShuffle(false);
q.playable = () => true;
q.replace(tracks, 3);
assert.equal(q.peekNext().path, 'e');
assert.equal(q.previous().path, 'c');
q.repeat = 'all';
q.select(4);
assert.equal(q.peekNext().path, 'a');
q.select(0);
assert.equal(q.previous().path, 'e');

// Nothing playable at all: no next, and no endless loop looking for one.
q.playable = () => false;
assert.equal(q.peekNext(), null);
assert.equal(q.previous(), null);
q.setShuffle(true);
assert.equal(q.peekNext(), null);
assert.equal(q.previous(), null);
""")


def test_saved_music_has_its_own_quality_medium_unless_chosen():
    _run_node(r"""
import assert from 'node:assert/strict';
const store = new Map();
globalThis.localStorage = { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) };
globalThis.location = { href: 'http://box/player2', search: '', pathname: '/player2' };
globalThis.document = {
    querySelector: () => null, getElementById: () => null, addEventListener() {},
    createElement: () => ({ canPlayType: () => 'probably' }),
};
globalThis.window = globalThis;
const lib = await import('./static/js/player-library.js');
const flac = { path: 'A/b.flac', codec: 'flac', bitrate_kbps: 900 };
const opus = { path: 'A/c.opus', codec: 'opus', bitrate_kbps: 128 };
assert.equal(lib.getOfflineQuality(), 'medium');
assert.equal(lib.offlineUrl(flac), '/api/player/stream?path=A%2Fb.flac&quality=medium');
assert.equal(lib.offlineUrl(opus), '/api/player/stream?path=A%2Fc.opus', 'already smaller: stored as it is');
assert.equal(lib.streamUrl(flac), '/api/player/stream?path=A%2Fb.flac', 'streaming keeps its own setting');
lib.setOfflineQuality('original');
assert.equal(store.get('mg_player_offline_quality'), 'original');
assert.equal(lib.offlineUrl(flac), '/api/player/stream?path=A%2Fb.flac');
lib.setOfflineQuality('low');
assert.equal(lib.offlineUrl(opus), '/api/player/stream?path=A%2Fc.opus&quality=low');
lib.setOfflineQuality('nonsense');
assert.equal(lib.getOfflineQuality(), 'medium');
assert.equal(lib.streamUrlFor(flac, 'high'), '/api/player/stream?path=A%2Fb.flac&quality=high');
process.exit(0);
""")


def test_saving_the_queue_starts_at_the_playing_track_and_knows_what_fits():
    _run_node(r"""
import assert from 'node:assert/strict';
import { queueSaveOrder, estimateBytes, fitInRoom } from './static/js/player-saved.mjs';
const paths = list => list.map(track => track.path);
const tracks = ['a', 'b', 'c', 'd', 'e'].map(path => ({ path }));
const none = () => false;

// From the playing track to the end, then round to the start.
assert.deepEqual(paths(queueSaveOrder(tracks, 2, none)), ['c', 'd', 'e', 'a', 'b']);
assert.deepEqual(paths(queueSaveOrder(tracks, 0, none)), ['a', 'b', 'c', 'd', 'e']);
assert.deepEqual(paths(queueSaveOrder(tracks, -1, none)), ['a', 'b', 'c', 'd', 'e'], 'nothing playing: from the top');
assert.deepEqual(paths(queueSaveOrder(tracks, 9, none)), ['a', 'b', 'c', 'd', 'e']);
// Saved ones are left out, and a track queued twice is saved once.
const twice = [...tracks, { path: 'c' }, { path: null }];
assert.deepEqual(paths(queueSaveOrder(twice, 3, path => path === 'e')), ['d', 'c', 'a', 'b']);
assert.deepEqual(queueSaveOrder([], 0, none), []);

// Duration times bitrate: the smaller copy when there is one, else the file's own.
assert.equal(estimateBytes({ duration: 200, bitrate_kbps: 900 }, 160), 4_000_000);
assert.equal(estimateBytes({ duration: 200, bitrate_kbps: 128 }, null), 3_200_000, 'already small: stored as it is');
assert.equal(estimateBytes({ duration: 0, bitrate_kbps: 0 }, null), 4_800_000, 'unknown: four minutes at 160');
assert.equal(estimateBytes({ bitrate_kbps: 320 }, 96), 2_880_000);

// The longest run from the front that fits, and what the lot would need.
const sized = [{ path: 'x', size: 3 }, { path: 'y', size: 4 }, { path: 'z', size: 2 }];
const bySize = track => track.size;
assert.deepEqual(fitInRoom(sized, 9, bySize), { fits: sized, needed: 9, room: 9 }, 'an exact fit fits');
const partly = fitInRoom(sized, 8, bySize);
assert.deepEqual(paths(partly.fits), ['x', 'y']);
assert.equal(partly.needed, 9);
const front = fitInRoom(sized, 6, bySize);
assert.deepEqual(paths(front.fits), ['x'], 'z would fit after x, but saving keeps queue order');
const nothing = fitInRoom(sized, -50, bySize);
assert.deepEqual(nothing.fits, []);
assert.equal(nothing.room, 0, 'over the cap already: no room, not less than none');
process.exit(0);
""")


def test_the_page_carries_the_offline_furniture():
    html = (ROOT / "static" / "player2.html").read_text()
    for element in ('id="playerSignInDialog"', 'id="playerSignInSso"', 'id="playerSignOut"', 'id="nativeInstall"',
                    'id="nativeInstallDialog"', 'id="nativeOffline"', 'id="nativeSaveProgress"', 'id="nativeSaveTrack"',
                    'data-value="saved"', 'data-mode="saved"', 'id="playerOfflineQuality"', 'id="playerSavedCap"',
                    'id="playerSaveFolder"', 'id="playerSaveResults"'):
        assert element in html, f"player2.html lost {element}"
    # Medium is the default the code falls back to; the menu must offer it.
    assert '<option value="medium">' in html
    # Winamp shares the library module but none of this.
    winamp = (ROOT / "static" / "player.html").read_text()
    assert 'data-value="saved"' not in winamp and "player2-sw.js" not in winamp


def test_the_worker_template_never_caches_audio_or_the_api():
    worker = (ROOT / "static" / "player2-sw.js").read_text()
    assert "/api/player/stream" not in worker, "saved music lives in IndexedDB, not the worker's cache"
    assert "/api/player/art" not in worker, "saved covers belong to their account, like saved audio"
    assert "self.skipWaiting(" not in worker
    assert "__PRECACHE__" in worker and "__CACHE_BUST__" in worker and "__ROOT_PATH__" in worker
