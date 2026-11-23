"""Playback order must stay predictable as the native queue changes underneath it."""
import re
import shutil
import subprocess

import pytest

from app_source import ROOT

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui


def test_queue_order_history_duplicates_and_end_of_playback():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for native player queue checks")
    script = r"""
import assert from 'node:assert/strict';
import { PlayerQueue } from './static/js/player-queue.mjs';
const tracks = ['a', 'b', 'c', 'd'].map(path => ({ path }));
const q = new PlayerQueue();
q.replace(tracks, 1);
assert.equal(q.current.path, 'b');
assert.equal(q.peekNext().path, 'c');
assert.equal(q.peekNext().path, 'c');
assert.equal(q.current.path, 'b'); // Preparing the next track must not advance the queue.
assert.equal(q.previous().path, 'a');
assert.equal(q.next().path, 'b');
q.move(1, 1);
assert.equal(q.index, 2); // Reordering keeps the playing entry, not the row number.
assert.equal(q.next().path, 'd');
assert.equal(q.next(true), null);
q.repeat = 'one';
assert.equal(q.next(true).path, 'd');
assert.equal(q.next(false), null); // The Next button ignores repeat-one.
q.repeat = 'all';
assert.equal(q.next(true).path, 'a');
q.replace([tracks[0], tracks[0], tracks[1]]);
assert.notEqual(q.tracks[0], q.tracks[1]); // Duplicates are separate queue entries.
q.next();
q.remove(0);
assert.equal(q.index, 0);
q.remove(0);
assert.equal(q.current.path, 'b');
q.replace(tracks);
q.repeat = 'off';
q.setShuffle(true);
const first = q.current;
const second = q.next();
assert.notEqual(second, first);
assert.equal(q.previous(), first);
assert.equal(q.next(), second); // Previous then Next retraces the actual listening order.
const heard = new Set([first, second]);
while (true) {
    const next = q.next();
    if (!next) break;
    assert.ok(!heard.has(next), 'shuffle repeated a track before exhausting the queue');
    heard.add(next);
}
assert.equal(heard.size, tracks.length);
q.append([{ path: 'e' }]);
assert.equal(q.next().path, 'e');
q.repeat = 'all';
assert.ok(q.next());
q.replace([]);
assert.equal(q.next(), null);
assert.equal(q.previous(), null);
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=ROOT, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_the_queue_holds_five_hundred_and_counts_what_did_not_fit():
    """Whole libraries were being loaded into a list that redraws itself on every change."""
    _run_node(r"""
import assert from 'node:assert/strict';
import { PlayerQueue, MAX_QUEUE } from './static/js/player-queue.mjs';
assert.equal(MAX_QUEUE, 500);
const many = n => Array.from({ length: n }, (_, i) => ({ path: `t${i}` }));
const q = new PlayerQueue();

// Replacing keeps the first 500 and reports the rest.
assert.equal(q.replace(many(1200)), 700);
assert.equal(q.tracks.length, 500);
assert.equal(q.tracks[499].path, 't499');
assert.equal(q.current.path, 't0');
assert.equal(q.replace(many(500)), 0); // Exactly the limit is not over it.
assert.equal(q.tracks.length, 500);
assert.equal(q.replace(many(1200), 499), 700);
assert.equal(q.current.path, 't499'); // A start inside the window keeps its place.

// A start beyond the first 500 opens the window there, so "play from here" plays from there.
assert.equal(q.replace(many(1200), 700), 700);
assert.equal(q.tracks.length, 500);
assert.equal(q.tracks[0].path, 't700');
assert.equal(q.current.path, 't700');
assert.equal(q.replace(many(600), 550), 550); // Near the end the window is simply shorter.
assert.equal(q.tracks.length, 50);
assert.equal(q.current.path, 't550');
assert.equal(q.replace(many(10), 999), 0); // A start that is not in the list is no reason to empty it.
assert.equal(q.tracks.length, 10);
assert.equal(q.current.path, 't0');
assert.equal(q.replace([]), 0);
assert.equal(q.current, null);

// Duplicates stay separate entries under the limit too.
const same = { path: 'same' };
q.replace(Array.from({ length: 600 }, () => same));
assert.equal(new Set(q.tracks).size, 500);

// Appending fills the room that is left, and a full queue takes nothing.
q.replace(many(450));
assert.equal(q.append(many(100)), 50);
assert.equal(q.tracks.length, 500);
assert.equal(q.append(many(3)), 3);
assert.equal(q.append([]), 0);
assert.equal(q.tracks.length, 500);

// The shuffle only ever learns about the entries that got in.
q.replace(many(498));
q.setShuffle(true);
assert.equal(q.append(many(5)), 3);
assert.equal(q.tracks.length, 500);
assert.equal(q.pending.length, 499); // Everything but the playing track.
assert.equal(new Set(q.pending).size, 499);
for (const entry of q.pending) assert.ok(q.tracks.includes(entry));

const next = q.peekNext();
q.randomise = () => assert.fail('Refusing an add must preserve shuffle order');
assert.equal(q.append(many(1)), 1);
assert.equal(q.peekNext(), next);
""")


def test_the_player_says_when_the_queue_would_not_take_everything():
    """Play, Add, and a queue restored from an older visit all meet the same ceiling, out loud."""
    source = (ROOT / "static" / "js" / "player2.js").read_text()
    functions = "\n".join(
        re.search(rf"^(?:async )?function {name}\(.*?^\}}", source, re.S | re.M).group(0)
        for name in ("rememberPlace", "rememberQueue", "restoreQueue", "playTracks", "addTracks"))
    _run_node(r"""
import assert from 'node:assert/strict';
import { PlayerQueue, MAX_QUEUE } from './static/js/player-queue.mjs';
const queue = new PlayerQueue();
const many = n => Array.from({ length: n }, (_, i) => ({ path: `t${i}` }));
const toasts = [], calls = [];
const toast = message => toasts.push(message);
const audio = { sync() {}, refreshNext() { calls.push('refreshNext'); } };
const renderQueue = () => calls.push('renderQueue');
const renderCurrent = () => calls.push('renderCurrent');
const rememberQueueSoon = () => calls.push('remember');
const ensureAudio = () => Promise.resolve();
const loadCurrent = async () => { calls.push('load'); };
const status = () => {};
const showQueueModes = () => {};
const clamp = (value, min, max, fallback = min) => Number.isFinite(Number(value)) ? Math.max(min, Math.min(max, Number(value))) : fallback;
const queueKey = 'queue', placeKey = 'place';
let stored = {};
const storageGet = key => stored[key] || '';
const storageSet = (key, value) => { stored[key] = value; };
let queueSaveTimer = 0;
let resumePoint = null;
""" + functions + r"""
// Add: it all fits, so it is said the way it always was.
addTracks(many(3));
assert.deepEqual(toasts.splice(0), ['Added 3 tracks to the queue']);

// Add: only some fits. The rest is counted, and the list is redrawn once.
queue.replace(many(498));
calls.length = 0;
addTracks(many(5));
assert.equal(queue.tracks.length, 500);
assert.equal(toasts.pop(), 'Added 2 of 5 tracks. The queue is full at 500 tracks.');
assert.deepEqual(calls, ['refreshNext', 'renderQueue', 'remember']);

// The library might already have limited the selection.
queue.replace(many(499));
addTracks(many(500), true);
assert.equal(toasts.pop(), 'Added 1 of the first 500 tracks. The queue is full at 500 tracks.');
queue.replace([]);
addTracks(many(500), true);
assert.equal(toasts.pop(), 'Added the first 500 tracks. The queue is full at 500 tracks.');

// Add: full. Nothing changed, so nothing is redrawn or saved.
calls.length = 0;
addTracks(many(1));
assert.match(toasts.pop(), /full at 500 tracks/);
assert.deepEqual(calls, []);
assert.equal(queue.tracks.length, 500);

// Play: trimmed, and from where the listener pointed.
await playTracks(many(1200), 700);
assert.equal(queue.tracks.length, 500);
assert.equal(queue.current.path, 't700');
assert.equal(toasts.pop(), 'Queued 500 of 1200 tracks. The queue holds up to 500.');
assert.ok(calls.includes('load'));

// Play: an ordinary request stays silent.
toasts.length = 0;
await playTracks(many(10), 3);
assert.deepEqual(toasts, []);
assert.equal(queue.current.path, 't3');

// Restore: a queue saved before the limit existed is trimmed, said once, and saved again trimmed.
stored = { [queueKey]: JSON.stringify({ tracks: many(650), shuffle: true, repeat: 'all' }), [placeKey]: JSON.stringify({ index: 600, position: 12 }) };
calls.length = 0;
restoreQueue();
assert.equal(queue.tracks.length, 50);
assert.equal(queue.current.path, 't600');
assert.equal(resumePoint.position, 12);
assert.equal(toasts.pop(), 'Your saved queue exceeded the 500-track limit. Kept 50 tracks and your place.');
assert.ok(calls.includes('remember'));
rememberQueue();
assert.deepEqual(JSON.parse(stored[placeKey]), { index: 0, position: 12 });
const saved = JSON.parse(stored[queueKey]);
assert.equal(saved.tracks.length, 50);
assert.equal(saved.shuffle, true);
assert.equal(saved.repeat, 'all');

// Reload the migrated queue. The warning and rewrite happen only once.
calls.length = 0;
restoreQueue();
assert.equal(queue.tracks.length, 50);
assert.equal(queue.current.path, 't600');
assert.equal(resumePoint.position, 12);
assert.deepEqual(toasts, []);
assert.ok(!calls.includes('remember'));
process.exit(0);
""")


def test_gapless_scheduling_and_cancellation_follow_the_audio_clock():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for native player audio checks")
    script = r"""
import assert from 'node:assert/strict';
import { GaplessAudio, TrackBufferLoader, StreamingRequired } from './static/js/player-audio.mjs';
import { PlayerQueue } from './static/js/player-queue.mjs';
const settle = () => new Promise(resolve => setImmediate(resolve));
class Media extends EventTarget {
    paused = true;
    pause() { this.paused = true; }
    load() {}
    removeAttribute() {}
}
const context = {
    sampleRate: 48000, currentTime: 10, nodes: [],
    createBufferSource() {
        const node = { connect() {}, disconnect() {}, stopped: false,
            start(...args) { this.started = args; }, stop() { this.stopped = true; } };
        this.nodes.push(node); return node;
    },
};
const q = new PlayerQueue();
q.replace(['a', 'b', 'c'].map(path => ({ path, duration: 2 })));
const buffers = new Map(q.tracks.map(track => [track.path, { duration: 2, length: 96000, sampleRate: 48000, numberOfChannels: 1 }]));
const player = new GaplessAudio(new Media(), {
    urlFor: track => track.path, authorise: async () => {}, nextTrack: () => q.peekNext(),
    loadBuffer: async track => buffers.get(track.path),
});
player.connect(context, {});
player.addEventListener('trackchange', event => q.select(q.tracks.indexOf(event.detail.track)));
await player.loadTrack(q.current);
await player.play(); await settle();
assert.equal(context.nodes.length, 2);
assert.equal(context.nodes[0].started[0], 10.02);
assert.equal(context.nodes[1].started[0], 12.02); // Scheduled before onended, with no UI-timer handoff.
assert.equal(q.current.path, 'a');
context.currentTime = 12.5; player.sync(); await settle();
assert.equal(q.current.path, 'b');
assert.ok(Math.abs(player.currentTime - .48) < 1e-9);
const staleNext = player.upcoming.slot.node;
player.pause();
assert.equal(staleNext.stopped, true);
assert.equal(player.paused, true);
assert.ok(Math.abs(player.currentTime - .48) < 1e-9);
context.currentTime = 20;
await player.play(); await settle();
assert.equal(player.upcoming.slot.when, player.slot.end);
player.currentTime = 1;
assert.equal(player.upcoming.slot.when, player.slot.end);
const discarded = player.upcoming.slot.node;
q.repeat = 'one'; await player.refreshNext();
assert.equal(discarded.stopped, true);
assert.equal(player.upcoming.track, q.current);
assert.equal(player.upcoming.buffer, player.buffer);
player.reset();
assert.equal(player.paused, true);
assert.ok(context.nodes.every(node => node.stopped || node.onended === null));
await player.refreshNext(); // Empty and uninitialised players must not try to decode.
const loader = new TrackBufferLoader(context, { urlFor: track => track.path, authorise: async () => {}, fetchFile: async () => { throw new Error('must not fetch'); } });
await assert.rejects(loader.get({ path: 'hour-long', duration: 3600 }), StreamingRequired);
await assert.rejects(loader.get({ path: 'unknown-length' }), StreamingRequired);
// A completed stale decode must never replace a newer selection's buffer.
let finishOld;
player.customLoader = track => track.path === 'old' ? new Promise(resolve => finishOld = resolve) : Promise.resolve(buffers.get('c'));
const old = player.loadTrack({ path: 'old', duration: 2 });
await player.loadTrack({ path: 'new', duration: 2 });
finishOld(buffers.get('a'));
await assert.rejects(old, { name: 'AbortError' });
assert.equal(player.track.path, 'new');
assert.equal(player.buffer, buffers.get('c'));
player.reset();
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=ROOT, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


def _run_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for native player audio checks")
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=ROOT, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_a_quality_change_refetches_the_next_track_and_leaves_the_playing_one_alone():
    _run_node(r"""
import assert from 'node:assert/strict';
import { GaplessAudio } from './static/js/player-audio.mjs';
const settle = () => new Promise(resolve => setImmediate(resolve));
class Media extends EventTarget { paused = true; pause() {} load() {} removeAttribute() {} getAttribute() { return null; } }
const context = {
    sampleRate: 48000, currentTime: 10,
    createBufferSource() { return { connect() {}, disconnect() {}, start() {}, stop() {} }; },
    decodeAudioData: async () => ({ duration: 2, length: 96000, sampleRate: 48000, numberOfChannels: 2 }),
};
let quality = '';
const fetched = [];
const tracks = [{ path: 'a', duration: 2 }, { path: 'b', duration: 2 }];
const player = new GaplessAudio(new Media(), {
    urlFor: track => `/stream?path=${track.path}${quality}`, authorise: async () => {}, nextTrack: () => tracks[1],
});
player.connect(context, {});
player.loader.fetchFile = async url => { fetched.push(url); return { ok: true, headers: new Map([['content-length', '4']]), arrayBuffer: async () => new ArrayBuffer(4) }; };
await player.loadTrack(tracks[0]);
await player.play(); await settle();
assert.equal(player.playingSrc, '/stream?path=a');
assert.deepEqual(fetched, ['/stream?path=a', '/stream?path=b']);
quality = '&quality=medium';
player.forgetNext(); await settle(); await settle();
assert.equal(fetched.at(-1), '/stream?path=b&quality=medium');
assert.equal(player.playingSrc, '/stream?path=a', 'what is playing was fetched before the change');
assert.ok(player.upcoming?.slot, 'the refetched next track is scheduled again');
player.reset();
""")


def test_the_stream_address_follows_this_devices_quality_and_never_goes_upwards():
    _run_node(r"""
import assert from 'node:assert/strict';
const store = new Map();
globalThis.localStorage = { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) };
globalThis.location = { href: 'http://box/player2', search: '', pathname: '/player2' };
let opus = true;
globalThis.document = {
    querySelector: () => null, getElementById: () => null, addEventListener() {},
    createElement: () => ({ canPlayType: type => (type.includes('opus') ? (opus ? 'probably' : '') : 'probably') }),
};
globalThis.window = globalThis;
const lib = await import('./static/js/player-library.js');
const flac = { path: 'A/b.flac', codec: 'flac', bitrate_kbps: 900 };
const smallOpus = { path: 'A/c.opus', codec: 'opus', bitrate_kbps: 128 };
assert.equal(lib.streamUrl(flac), '/api/player/stream?path=A%2Fb.flac');
lib.setStreamQuality('medium');
assert.equal(store.get('mg_player_stream_quality'), 'medium');
assert.equal(lib.streamUrl(flac), '/api/player/stream?path=A%2Fb.flac&quality=medium');
assert.equal(lib.streamUrl(smallOpus), '/api/player/stream?path=A%2Fc.opus', '128 kbps is already under 160');
lib.setStreamQuality('low');
assert.equal(lib.streamUrl(smallOpus), '/api/player/stream?path=A%2Fc.opus&quality=low');
assert.deepEqual(lib.streamedFormatOf(lib.streamUrl(flac)), { codec: 'opus', kbps: 96 });
lib.setStreamQuality('nonsense');
assert.equal(lib.getStreamQuality(), 'original');
assert.equal(lib.streamedFormatOf(lib.streamUrl(flac)), null);
process.exit(0); // the module's own timers would otherwise keep Node waiting
""")


def test_a_browser_without_opus_gets_mp3_at_the_same_size():
    _run_node(r"""
import assert from 'node:assert/strict';
globalThis.localStorage = { getItem: () => 'high', setItem() {}, removeItem() {} };
globalThis.location = { href: 'http://box/player2', search: '', pathname: '/player2' };
globalThis.document = {
    querySelector: () => null, getElementById: () => null, addEventListener() {},
    createElement: () => ({ canPlayType: type => (type.includes('opus') ? '' : 'probably') }),
};
globalThis.window = globalThis;
const lib = await import('./static/js/player-library.js');
const url = lib.streamUrl({ path: 'x.flac', codec: 'flac', bitrate_kbps: 900 });
assert.equal(url, '/api/player/stream?path=x.flac&quality=high&target=mp3');
assert.deepEqual(lib.streamedFormatOf(url), { codec: 'mp3', kbps: 256 });
process.exit(0);
""")


def test_the_artists_filter_needs_every_word_and_can_hide_one_track_artists():
    _run_node(r"""
import assert from 'node:assert/strict';
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.location = { href: 'http://box/player2', search: '', pathname: '/player2' };
globalThis.document = {
    querySelector: () => null, getElementById: () => null, addEventListener() {},
    createElement: () => ({ canPlayType: () => 'probably' }),
};
globalThis.window = globalThis;
const { filterArtists } = await import('./static/js/player-library.js');
const artists = [
    { key: 'blur', name: 'Blur', tracks: 1 },
    { key: 'fatboy slim', name: 'Fatboy Slim', tracks: 2 },
    { key: 'slim smith', name: 'Slim Smith', tracks: 1 },
    { key: 'the smiths', name: 'The Smiths', tracks: 30 },
];
const names = list => list.map(artist => artist.name);
assert.deepEqual(names(filterArtists(artists)), names(artists), 'no filter, everyone stays');
assert.deepEqual(names(filterArtists(artists, '  ', false)), names(artists), 'blank text is no filter');
assert.deepEqual(names(filterArtists(artists, 'SLIM')), ['Fatboy Slim', 'Slim Smith'], 'case does not matter');
assert.deepEqual(names(filterArtists(artists, 'smith slim')), ['Slim Smith'], 'every word, in any order');
assert.deepEqual(names(filterArtists(artists, '', true)), ['Fatboy Slim', 'The Smiths'], 'one-track artists go');
assert.deepEqual(names(filterArtists(artists, 'smith', true)), ['The Smiths'], 'the two combine');
assert.deepEqual(filterArtists(artists, 'oasis'), []);
process.exit(0); // the module's own timers would otherwise keep Node waiting
""")


def test_artist_controls_preserve_the_active_browse_view_and_sign_in_prompt():
    _run_node(r"""
import assert from 'node:assert/strict';

class Element extends EventTarget {
    classList = { add() {}, remove() {}, toggle() {} };
    children = [];
    value = '';
    append(child) { this.children.push(child); }
    replaceChildren(...children) { this.children = children; }
    cloneNode() { return Object.assign(new Element(), this); }
    setAttribute() {}
    querySelector() { return null; }
    querySelectorAll() { return []; }
}

const elements = new Map();
globalThis.document = {
    querySelector: () => null,
    createElement: () => new Element(),
    addEventListener() {},
    getElementById(id) {
        if (id === 'playerHistoryList') return null;
        if (!elements.has(id)) elements.set(id, new Element());
        return elements.get(id);
    },
};
globalThis.window = new EventTarget();
const store = new Map();
globalThis.localStorage = { getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value) };
globalThis.location = { pathname: '/player2' };
let resolveFolder;
const folderResponse = new Promise(resolve => { resolveFolder = resolve; });
const artists = [{ key: 'blur', name: 'Blur', tracks: 1, albums: 1 }];
const tracks = ['Song 2', 'Beetlebum'].map(name => ({ path: `Albums/Blur/${name}.flac`, album: 'Blur' }));
const response = data => ({ ok: true, json: async () => ({ index_ready: true, ...data }) });
globalThis.fetch = async path => {
    if (path === '/api/player/artists') return response({ artists });
    if (path === '/api/player/artist?key=blur' || path === '/api/player/browse?folder=Albums&all=1')
        return response({ tracks, truncated: true });
    if (path === '/api/auth/stream-token') return { status: 401 };
    return folderResponse;
};

const { $, ensurePlaybackCookie, initLibrary } = await import('./static/js/player-library.js');
const played = [], added = [];
const library = initLibrary({ playTracks: selection => played.push(selection), addTracks: (...args) => added.push(args) });
const click = async node => {
    node.dispatchEvent(new Event('click'));
    await new Promise(resolve => setImmediate(resolve));
};
const folderLoad = library.loadFolder('Albums');
await click($('playerBrowseArtists'));
assert.equal($('playerArtistFilter').hidden, false);
const artistRow = $('playerBrowseList').children[0];
assert.equal(artistRow.className, 'player-row is-folder');

resolveFolder({ ok: true, json: async () => ({ index_ready: true, folders: [], tracks: [] }) });
await folderLoad;
assert.equal($('playerBrowseList').children[0], artistRow);
assert.equal($('playerFolderActions').hidden, true);

// Artist row and bulk actions both pass on the server's truncation flag.
await click(artistRow.children[1]);
assert.deepEqual(played.pop(), tracks);
assert.equal($('playerToast').textContent, 'A big one. Playing the first 2 tracks.');
await click(artistRow.children[2]);
assert.deepEqual(added.pop(), [tracks, true]);
await click(artistRow.children[0]);
await click($('playerAddFolder'));
assert.deepEqual(added.pop(), [tracks, true]);
await library.loadFolder('Albums');
await click($('playerAddFolder'));
assert.deepEqual(added.pop(), [tracks, true]);
await click($('playerBrowseArtists'));

$('playerArtistSearch').value = 'Blur';
$('playerArtistSearch').dispatchEvent(new Event('input'));
$('playerHideSingles').dispatchEvent(new Event('click'));
assert.equal(store.get('mg_player_hide_single_artists'), '1');
const emptyRow = $('playerBrowseList').children[0];
assert.equal(emptyRow.textContent, 'No artists match that.');
await new Promise(resolve => setTimeout(resolve, 250));
assert.equal($('playerBrowseList').children[0], emptyRow, 'the toggle already applied the text filter');

$('playerArtistSearch').dispatchEvent(new Event('input'));
await assert.rejects(ensurePlaybackCookie(), /Sign in to MusicGrabber first/);
const signInRow = $('playerBrowseList').children[0];
assert.equal(signInRow.children[0].textContent, 'Sign in to MusicGrabber');
await new Promise(resolve => setTimeout(resolve, 250));
assert.equal($('playerArtistFilter').hidden, true);
assert.equal($('playerBrowseList').children[0], signInRow);
process.exit(0);
""")


def test_every_player_module_import_is_versioned_by_the_import_map():
    # Without a map entry, a module imported by another keeps last release's
    # copy in the browser cache, and a page importing a new export dies on load.
    import json
    import re
    pages = {"static/player.html": "static/js/player.js", "static/player2.html": "static/js/player2.js"}
    for page, entry in pages.items():
        html = (ROOT / page).read_text()
        mapped = json.loads(re.search(r'<script type="importmap">(.*?)</script>', html, re.S).group(1))["imports"]
        assert html.index('type="importmap"') < html.index('type="module"'), "the map must come first"
        seen, todo = set(), [ROOT / entry]
        while todo:
            module = todo.pop()
            for name in re.findall(r"""^import .* from '\./([^']+)'""", module.read_text(), re.M):
                if name not in seen:
                    seen.add(name)
                    todo.append(module.parent / name)
        for name in seen:
            key = f"__ROOT_PATH__/static/js/{name}"
            assert mapped.get(key) == f"{key}?v=__CACHE_BUST__", f"{page} does not version {name}"


def test_the_lock_screen_route_can_be_switched_off_per_device_while_playing():
    """One Android phone cut out every five seconds through the sink; ?sink=direct cured it."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for native player checks")
    source = (ROOT / "static" / "js" / "player2.js").read_text()
    functions = "\n".join(
        re.search(rf"^function {name}\(\) \{{.*?^\}}", source, re.S | re.M).group(0)
        for name in ("wantsSink", "routeOutput"))
    script = r"""
import assert from 'node:assert/strict';
let stored = {}, sinkChoice = null, touchDevice = true;
const storageGet = key => stored[key] || '';
const lockScreenKey = 'mg_player_lock_screen';
const audio = { paused: false };
const playing = [];
globalThis.Audio = class { constructor() { this.paused = true; } play() { this.paused = false; playing.push(this); return Promise.resolve(); } pause() { this.paused = true; } };
const destination = { name: 'speakers' };
const audioContext = { destination, createMediaStreamDestination: () => ({ name: 'sink', stream: {} }) };
const master = { links: new Set(), connect(node) { this.links.add(node.name); }, disconnect(node) { if (!this.links.delete(node.name)) throw new Error('not connected'); } };
let sinkElement = null, sinkNode = null, sinkAudio = null;
""" + functions + r"""
routeOutput();
assert.deepEqual([...master.links], ['sink']); // A phone keeps playing behind the lock screen by default.
assert.equal(sinkElement.paused, false);
stored[lockScreenKey] = '0';
routeOutput();
assert.deepEqual([...master.links], ['speakers']); // Switched off: straight out, mid-track.
assert.equal(sinkElement, null);
assert.equal(sinkAudio.paused, true); // and the idle sink stays quiet.
stored[lockScreenKey] = '1';
routeOutput();
assert.deepEqual([...master.links], ['sink']);
assert.equal(playing.length, 2); // Back on, the same element plays again; nothing is rebuilt.
sinkChoice = 'direct';
routeOutput();
assert.deepEqual([...master.links], ['speakers']); // The diagnostic address still wins.
sinkChoice = null; stored = {}; touchDevice = false;
assert.equal(wantsSink(), false); // A desktop never needed it.
process.exit(0);
"""
    result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_saving_the_queue_asks_for_a_name_in_our_own_dialog():
    """prompt() froze the page and looked like 1998; the dialog keeps the name if the save fails."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for native player checks")
    source = (ROOT / "static" / "js" / "player2.js").read_text()
    html = (ROOT / "static" / "player2.html").read_text()
    assert "prompt(" not in source
    assert re.search(r'<dialog\b[^>]*id="nativeQueueSaveDialog"', html)
    assert re.search(r'<input\b[^>]*id="nativeQueueSaveName"[^>]*\bautofocus\b', html)
    for element in ("nativeQueueSaveDialog", "nativeQueueSaveForm", "nativeQueueSaveName", "nativeQueueSaveOk", "nativeQueueSaveCancel", "nativeQueueSaveClose", "nativeQueueSaveError", "nativeQueueSaveCount"):
        assert f'id="{element}"' in html, element
    functions = "\n".join(
        re.search(rf"^(?:async )?function {name}\(.*?^\}}", source, re.S | re.M).group(0)
        for name in ("showQueueSaveError", "saveQueueAsPlaylist", "closeQueueSave", "confirmSaveQueue"))
    binding_start = source.index("$('nativeQueueSave').addEventListener")
    binding_end = source.index("$('nativeAddToPlaylist').addEventListener", binding_start)
    bindings = source[binding_start:binding_end]
    script = r"""
import assert from 'node:assert/strict';
const elements = {};
const $ = id => elements[id] ||= {
    hidden: false, open: false, disabled: false, value: '', textContent: '', listeners: {},
    addEventListener(type, listener) { this.listeners[type] = listener; },
    focus() { focused = id; },
    showModal() { this.open = true; $('nativeQueueSaveName').focus(); },
    close() { this.open = false; },
};
const dispatch = (id, type, target = $(id)) => {
    const event = { currentTarget: $(id), target, preventDefault() { this.defaultPrevented = true; } };
    $(id).listeners[type](event);
    return event;
};
const dialog = $('nativeQueueSaveDialog');
let focused = null, toasts = [], refreshed = 0, posted = [], reply = null;
const toast = message => toasts.push(message);
const library = { refreshPlaylists: () => refreshed++ };
const api = async (url, options) => { posted.push({ url, body: JSON.parse(options.body) }); return reply(); };
const queue = { tracks: [{ path: 'a.flac' }, { path: 'b.flac' }] };
const user = { role: 'user' };
let savingQueue = null;
""" + functions + "\n" + bindings + r"""
dispatch('nativeQueueSave', 'click');
assert.equal(dialog.open, true);
assert.equal(focused, 'nativeQueueSaveName');
assert.equal($('nativeQueueSaveCount').textContent, '2 tracks');
assert.equal($('nativeQueueSaveOk').disabled, true); // No name, no save.
queue.tracks = [{ path: 'c.flac' }]; // The queue moves on whilst the name is typed...
$('nativeQueueSaveName').value = '   ';
dispatch('nativeQueueSaveName', 'input');
assert.equal($('nativeQueueSaveOk').disabled, true);
assert.equal(dispatch('nativeQueueSaveForm', 'submit').defaultPrevented, true);
assert.equal(posted.length, 0); // A blank name is not a name.
$('nativeQueueSaveName').value = '  Friday  ';
dispatch('nativeQueueSaveName', 'input');
assert.equal($('nativeQueueSaveOk').disabled, false);
reply = () => { throw new Error('A playlist called Friday already exists'); };
await confirmSaveQueue();
assert.deepEqual(posted[0], { url: '/api/player/queue-playlist', body: { name: 'Friday', paths: ['a.flac', 'b.flac'] } }); // ...but the snapshot is saved.
assert.equal(dialog.open, true); // A failure keeps the dialog and the typed name.
assert.equal($('nativeQueueSaveName').value, '  Friday  ');
assert.equal($('nativeQueueSaveError').hidden, false);
assert.match($('nativeQueueSaveError').textContent, /already exists/);
assert.equal($('nativeQueueSaveOk').disabled, false);
assert.equal(toasts.length, 0);
let finishSaving;
reply = () => new Promise(resolve => { finishSaving = resolve; });
assert.equal(dispatch('nativeQueueSaveForm', 'submit').defaultPrevented, true);
assert.equal($('nativeQueueSaveName').readOnly, true);
assert.equal($('nativeQueueSaveOk').disabled, true);
assert.equal(dispatch('nativeQueueSaveDialog', 'cancel').defaultPrevented, true);
assert.equal(dialog.open, false);
dispatch('nativeQueueSave', 'click');
assert.equal(dialog.open, true);
assert.equal($('nativeQueueSaveName').value, '  Friday  ');
dispatch('nativeQueueSaveForm', 'submit');
assert.equal(posted.length, 2); // Reopening during a save cannot start another request.
finishSaving({ name: 'Friday', entries: 2, skipped: 0 });
await new Promise(resolve => setImmediate(resolve));
assert.equal(dialog.open, false);
assert.equal($('nativeQueueSaveName').readOnly, false);
assert.equal(focused, 'nativeQueueSave');
assert.deepEqual(toasts, ['Saved Friday with 2 tracks']);
assert.equal(refreshed, 1);
dispatch('nativeQueueSave', 'click');
assert.equal($('nativeQueueSaveName').value, ''); // Opens fresh next time.
assert.equal($('nativeQueueSaveError').hidden, true);
dispatch('nativeQueueSaveDialog', 'click', $('nativeQueueSaveForm'));
assert.equal(dialog.open, true);
dispatch('nativeQueueSaveDialog', 'click');
assert.equal(dialog.open, false);
for (const button of ['nativeQueueSaveCancel', 'nativeQueueSaveClose']) {
    dispatch('nativeQueueSave', 'click');
    dispatch(button, 'click');
    assert.equal(dialog.open, false);
}
queue.tracks = [];
dispatch('nativeQueueSave', 'click');
assert.equal(dialog.open, false); // Nothing to save, nothing to name.
process.exit(0);
"""
    result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
