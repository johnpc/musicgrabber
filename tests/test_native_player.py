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
let similarMix = null;
const clearSimilarMix = () => { similarMix = null; };
let stored = {};
const storageGet = key => stored[key] || '';
const storageSet = (key, value) => { stored[key] = value; };
// Carry on across devices: sharing goes to the server, which this harness has none of.
let queueUnshared = true;
const sharePlace = () => {};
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


def test_a_song_still_downloading_streams_at_once_and_hands_over_on_the_audio_clock():
    # Karl #156: pressing play waited for the whole file to download and decode.
    _run_node(r"""
import assert from 'node:assert/strict';
import { GaplessAudio } from './static/js/player-audio.mjs';
const settle = () => new Promise(resolve => setImmediate(resolve));
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
class Media extends EventTarget {
    paused = true; ended = false; seeking = false; readyState = 4; duration = 200; currentTime = 0; src = '';
    pause() { this.paused = true; } load() {} play() { this.paused = false; this.fire('playing'); return Promise.resolve(); }
    removeAttribute(name) { if (name === 'src') this.src = ''; } getAttribute(name) { return name === 'src' ? this.src : null; }
    fire(type) { this.dispatchEvent(new Event(type)); }
}
const context = {
    sampleRate: 48000, currentTime: 10, state: 'running', nodes: [],
    createBufferSource() {
        const node = { connect() {}, disconnect() {}, stopped: false, start(...args) { this.started = args; }, stop() { this.stopped = true; } };
        this.nodes.push(node); return node;
    },
    createMediaElementSource() { return { connect() {} }; },
};
const a = { path: 'a', duration: 200 }, b = { path: 'b', duration: 3 }, c = { path: 'c', duration: 3 };
const order = [a, b, c];
let current = a;
const decoded = { duration: 3, length: 144000, sampleRate: 48000, numberOfChannels: 2 };
let slowA;
const media = new Media();
const warnings = [], changes = [], gapless = [];
const player = new GaplessAudio(media, {
    urlFor: track => `/stream?path=${track.path}`, authorise: async () => {},
    nextTrack: () => order[order.indexOf(current) + 1] || null,
    warning: message => warnings.push(message),
    // 'a' is a big download still on its way; 'b' arrives at once.
    loadBuffer: track => track.path === 'a' ? new Promise(resolve => { slowA = resolve; }) : Promise.resolve(decoded),
});
player.connect(context, {});
player.addEventListener('trackchange', event => { current = event.detail.track; changes.push(current.path); });
player.addEventListener('gapless', event => gapless.push(event.detail.mode));

// Pressing play on a song still downloading starts it streaming, quietly.
const started = Date.now();
await player.loadTrack(a);
assert.ok(Date.now() - started < 1000);
assert.equal(player.mode, 'streaming');
assert.equal(media.src, '/stream?path=a');
assert.deepEqual(warnings, [], 'a quick start is normal, not a fallback worth a toast');
await player.play(); await settle();
assert.equal(player.upcoming.track, b);
assert.ok(player.upcoming.buffer, 'the next song is decoded while this one streams');
assert.equal(player.upcoming.slot, null, 'nothing booked with minutes still to go');

// Two seconds from the end, the next song is booked on the audio clock.
media.currentTime = 198.5; media.fire('timeupdate');
const booked = player.upcoming.slot;
assert.ok(booked);
assert.equal(booked.when, 11.5);
assert.equal(booked.node.started[0], 11.5);
assert.equal(gapless.at(-1), 'ready');

// A stall drops the booking; playing again books it afresh.
media.fire('waiting');
assert.equal(booked.node.stopped, true);
assert.equal(player.upcoming.slot, null);
media.currentTime = 199; media.fire('playing'); await settle();
const rebooked = player.upcoming.slot;
assert.equal(rebooked.when, 11);

// The element ends a hair early: its 'pause' and 'ended' neither cancel the
// booking nor skip ahead through the page.
const ended = [];
player.addEventListener('ended', () => ended.push('ended'));
context.currentTime = 10.995;
media.paused = true; media.ended = true; media.fire('pause'); media.fire('ended');
assert.equal(rebooked.node.stopped, false);
assert.deepEqual(ended, []);
assert.equal(player.mode, 'streaming');

// The clock reaches the booking: ordinary gapless playback from here.
context.currentTime = 11.01; player.sync(); await settle();
assert.deepEqual(changes, ['b']);
assert.equal(player.mode, 'buffered');
assert.equal(player.slot, rebooked);
assert.equal(media.src, '', 'the element lets go of the old stream');
assert.ok(Math.abs(player.currentTime - .01) < 1e-9);
assert.equal(player.upcoming.track, c, 'and the song after is prepared as usual');
assert.equal(player.paused, false);

// A late download for the song that started streaming changes nothing.
slowA(decoded);
await settle();
assert.equal(player.track, b);

// A seek while streaming drops any booking.
player.reset(); current = a;
await player.loadTrack(a); await player.play(); await settle();
media.currentTime = 199; media.fire('timeupdate');
const seekBooked = player.upcoming.slot;
player.currentTime = 20;
assert.equal(seekBooked.node.stopped, true);

// A suspended clock (a phone screen locking) never strands the ending song.
media.currentTime = 199; media.paused = false; media.ended = false; media.fire('timeupdate');
assert.ok(player.upcoming.slot);
context.state = 'suspended';
media.paused = true; media.ended = true; media.fire('pause'); media.fire('ended');
assert.deepEqual(ended, ['ended']);
player.reset();
process.exit(0);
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


def test_a_library_that_is_not_ready_says_why_and_fills_itself_in_when_it_is():
    """The old message was fixed text that stayed put after the index finished,
    because nothing asked again and Browse counted the refusal as loaded."""
    _run_node(r"""
import assert from 'node:assert/strict';

class Element extends EventTarget {
    classList = { add() {}, remove() {}, toggle() {} };
    children = [];
    value = '';
    append(child) { this.children.push(child); }
    prepend(child) { this.children.unshift(child); }
    replaceChildren(...children) { this.children = children; }
    setAttribute() {}
    querySelector() { return null; }
    querySelectorAll() { return []; }
}
const elements = new Map();
globalThis.document = {
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => new Element(),
    addEventListener() {},
    getElementById(id) {
        if (id === 'playerHistoryList') return null;
        if (!elements.has(id)) elements.set(id, new Element());
        return elements.get(id);
    },
};
globalThis.window = Object.assign(new EventTarget(), { matchMedia: () => ({ matches: true }) });
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.location = { pathname: '/player2' };

// The retries wait 10 s (60 s after a failure); keep those to run by hand.
const retries = new Map();
const realSetTimeout = globalThis.setTimeout;
const realClearTimeout = globalThis.clearTimeout;
globalThis.setTimeout = (callback, delay, ...rest) => {
    if (delay >= 10000) {
        const id = Symbol();
        retries.set(id, { callback, delay });
        return id;
    }
    return realSetTimeout(callback, delay, ...rest);
};
globalThis.clearTimeout = id => typeof id === 'symbol' ? retries.delete(id) : realClearTimeout(id);
const scheduledRetry = () => {
    assert.equal(retries.size, 1);
    return [...retries.values()][0];
};

const answers = { browse: [], artists: [], artist: [], search: [] };
const asked = { browse: 0, artists: 0, artist: 0, search: 0 };
const json = data => ({ ok: true, json: async () => data });
globalThis.fetch = async path => {
    const kind = path.match(/^\/api\/player\/(browse|artists|artist|search)\b/)?.[1];
    if (!kind) return { status: 401 };
    asked[kind] += 1;
    return json(answers[kind].shift());
};
const tick = () => new Promise(resolve => setImmediate(resolve));

const { $, initLibrary, notReadyText } = await import('./static/js/player-library.js');
let offline = false;
const library = initLibrary({ playTracks() {}, addTracks() {}, offline: () => offline });
const list = $('playerBrowseList');

// Building: says so, with the count, and offers a retry.
answers.browse.push({ index_ready: false, index_state: 'building', index_files: 1234, folders: [], tracks: [] });
await library.loadFolder('');
const message = list.children[0];
assert.match(message.className, /player-not-ready/);
assert.equal(message.children[0].textContent,
    `The library index is being built: ${(1234).toLocaleString()} files so far. This fills itself in when it is done.`);
assert.equal(message.children[1].textContent, 'Try again');
assert.equal(scheduledRetry().delay, 10000);

// Other tabs cancel the timer. Coming back to Browse asks again.
library.showMode('search');
assert.equal(retries.size, 0, 'no Browse timer remains in Search');
assert.equal(asked.browse, 1);
answers.browse.push({ index_ready: false, index_state: 'building', index_files: 2000, folders: [], tracks: [] });
library.showMode('browse');
await tick();
assert.equal(asked.browse, 2, 'Browse asked again rather than keeping the refusal');

// The scan finishes; the retry fills the list without a click.
answers.browse.push({ index_ready: true, folder: '', folders: [{ name: 'Albums', path: 'Albums', tracks: 2 }], tracks: [] });
scheduledRetry().callback();
await tick();
assert.equal(asked.browse, 3);
assert.match(list.children[0].className, /is-folder/);
library.showMode('browse');
await tick();
assert.equal(asked.browse, 3, 'once loaded, Browse stays loaded');

// A failed scan retries slowly, and Try again asks at once.
answers.artists.push({ index_ready: false, index_state: 'failed', index_files: 0, artists: [] });
$('playerBrowseArtists').dispatchEvent(new Event('click'));
await tick();
assert.equal(list.children[0].children[0].textContent, notReadyText({ index_state: 'failed' }));
assert.equal(scheduledRetry().delay, 60000);
answers.artists.push({ index_ready: false, index_state: 'failed', index_files: 0, artists: [] });
list.children[0].children[1].dispatchEvent(new Event('click'));
await tick();
assert.equal(asked.artists, 2);

// The artist view survives going offline, with no scheduled work until reconnection.
offline = true;
library.pauseIndexRetry();
assert.equal(retries.size, 0);
offline = false;
answers.artists.push({ index_ready: true, artists: [{ key: 'blur', name: 'Blur', tracks: 1, albums: 0 }] });
library.reconnected();
await tick();
assert.equal(asked.artists, 3);
assert.match(list.children[0].className, /is-folder/);

// An unavailable artist is shown as a retry, not an empty discography.
answers.artist.push({ index_ready: false, index_state: 'unavailable', tracks: [] });
list.children[0].children[0].dispatchEvent(new Event('click'));
await tick();
assert.equal(list.children[0].children[0].textContent, notReadyText({ index_state: 'unavailable' }));
answers.artist.push({ index_ready: true, tracks: [{ path: 'song.flac', title: 'Song 2' }] });
scheduledRetry().callback();
await tick();
assert.equal(asked.artist, 2);
assert.match(list.children[0].className, /player-row/);
assert.equal(retries.size, 0);

// Search has its own pending read and resumes the same query when reopened.
library.showMode('search');
answers.search.push({ index_ready: false, index_state: 'waiting', tracks: [] });
$('playerSearch').value = 'blur';
$('playerSearch').dispatchEvent(new Event('input'));
await new Promise(resolve => realSetTimeout(resolve, 300));
assert.equal(asked.search, 1);
assert.equal(scheduledRetry().delay, 10000);
library.showMode('browse');
assert.equal(retries.size, 0);
answers.search.push({ index_ready: true, tracks: [{ path: 'song.flac', title: 'Song 2' }] });
library.showMode('search');
await tick();
assert.equal(asked.search, 2);
assert.match($('playerSearchList').children[0].className, /player-row/);

// Every reason has its own words, and an older server still gets a sentence.
const texts = ['building', 'waiting', 'failed', 'unavailable', undefined].map(state => notReadyText({ index_state: state }));
assert.equal(new Set(texts).size, texts.length);
assert.match(notReadyText({}), /still being built/);
assert.doesNotMatch(texts.join(' '), /Give it a minute/);
process.exit(0);
""")


def test_the_install_dialog_knows_what_each_browser_can_do():
    """Firefox and Safari fire no install prompt, so the button used to go missing there."""
    _run_node(r"""
import assert from 'node:assert/strict';
import { installSteps, stepParts } from './static/js/player-install.mjs';
const ua = {
    ipad: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15',
    iphoneFirefox: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) FxiOS/120.0 Mobile/15E148 Safari/605.1.15',
    androidChrome: 'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36',
    androidFirefox: 'Mozilla/5.0 (Android 14; Mobile; rv:120.0) Gecko/120.0 Firefox/120.0',
    linuxFirefox: 'Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0',
    windowsFirefox: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:150.0) Gecko/20100101 Firefox/150.0',
    windowsEdge: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36 Edg/120.0',
    macSafari: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15',
    unknown: 'SomeBrowser/1.0',
};
const text = help => help.steps.join(' ');

const ipad = installSteps({ userAgent: ua.ipad, platform: 'MacIntel', maxTouchPoints: 5 });
assert.match(text(ipad), /Add to Home Screen/, 'an iPad calls itself a Mac, touch screen and all');
assert.match(text(installSteps({ userAgent: ua.iphoneFirefox, platform: 'iPhone' })), /Share/);
assert.match(text(installSteps({ userAgent: ua.androidChrome, platform: 'Linux armv8l' })), /Install app/);
const androidFirefox = installSteps({ userAgent: ua.androidFirefox, platform: 'Linux armv8l' });
assert.match(text(androidFirefox), /Firefox's/);
assert.match(text(androidFirefox), /Install/);
const linuxFirefox = installSteps({ userAgent: ua.linuxFirefox });
assert.match(linuxFirefox.title, /Firefox cannot install/);
assert.match(text(linuxFirefox), /Chrome.*Edge/);
const windowsFirefox = installSteps({ userAgent: ua.windowsFirefox });
assert.match(text(windowsFirefox), /web apps.*address bar/);
assert.match(windowsFirefox.note, /Microsoft Store.*150/);
assert.match(text(installSteps({ userAgent: ua.windowsFirefox.replaceAll('150.0', '142.0') })), /Update Firefox/);
assert.match(text(installSteps({ userAgent: ua.windowsEdge, platform: 'Win32' })), /address bar/);
assert.match(text(installSteps({ userAgent: ua.macSafari, platform: 'MacIntel', maxTouchPoints: 0 })), /Add to Dock/);
assert.match(text(installSteps({ userAgent: ua.unknown })), /browser's.*menu/);

assert.deepEqual(stepParts('Choose **Add to Home Screen**, then **Add**.'), [
    { text: 'Choose ', bold: false }, { text: 'Add to Home Screen', bold: true },
    { text: ', then ', bold: false }, { text: 'Add', bold: true }, { text: '.', bold: false },
]);
""")


def test_the_install_button_shows_without_a_browser_prompt():
    _run_node(r"""
import assert from 'node:assert/strict';

class Element extends EventTarget {
    classList = { add() {}, remove() {}, toggle() {} };
    children = [];
    hidden = true;
    textContent = '';
    append(child) { this.children.push(child); }
    replaceChildren(...children) { this.children = children; }
    setAttribute() {}
    showModal() { this.open = true; }
    close() { this.open = false; }
}
const elements = new Map();
globalThis.document = {
    querySelector: () => null,
    createElement: () => new Element(),
    addEventListener() {},
    body: new Element(),
    getElementById(id) {
        if (!elements.has(id)) elements.set(id, new Element());
        return elements.get(id);
    },
};
globalThis.window = new EventTarget();
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.location = { pathname: '/player2', href: 'https://box/player2' };
globalThis.isSecureContext = true;
globalThis.matchMedia = () => ({ matches: false });
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {
    userAgent: 'Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0',
    platform: 'Linux x86_64', maxTouchPoints: 0,
} });

const { initInstall } = await import('./static/js/player-app.js');
initInstall();
const $ = id => document.getElementById(id);
assert.equal($('nativeInstall').hidden, false, 'Firefox fires no beforeinstallprompt, and still gets the button');
assert.equal($('nativeInstallTitle').textContent, 'Firefox cannot install the player');
assert.equal($('nativeInstallSteps').children.length, 2);
assert.equal($('nativeInstallSteps').children[0].children.some(part => part.textContent === 'Chrome'), true, 'bold parts become <strong>');
assert.equal($('nativeInstallNote').hidden, true, 'no note to show');
$('nativeInstall').dispatchEvent(new Event('click'));
await new Promise(resolve => setImmediate(resolve));
assert.equal($('nativeInstallDialog').open, true, 'with no prompt to hand, the button opens the explanation');
$('nativeInstallOk').dispatchEvent(new Event('click'));
const install = new Event('beforeinstallprompt', { cancelable: true });
let prompted = false;
install.prompt = async () => { prompted = true; };
install.userChoice = Promise.resolve({ outcome: 'accepted' });
window.dispatchEvent(install);
$('nativeInstall').dispatchEvent(new Event('click'));
await new Promise(resolve => setImmediate(resolve));
assert.equal(install.defaultPrevented, true);
assert.equal(prompted, true);
assert.equal($('nativeInstallDialog').open, false);
assert.equal($('nativeInstall').hidden, true);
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
let screenMode = 'lock', sinkChoice = null, androidPlayer = false;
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
screenMode = 'unlock';
routeOutput();
assert.deepEqual([...master.links], ['speakers']); // Switched off: straight out, mid-track.
assert.equal(sinkElement, null);
assert.equal(sinkAudio.paused, true); // and the idle sink stays quiet.
screenMode = 'lock';
routeOutput();
assert.deepEqual([...master.links], ['sink']);
assert.equal(playing.length, 2); // Back on, the same element plays again; nothing is rebuilt.
sinkChoice = 'direct';
routeOutput();
assert.deepEqual([...master.links], ['speakers']); // The diagnostic address still wins.
sinkChoice = null; screenMode = 'awake';
assert.equal(wantsSink(), false); // Always On keeps the gapless route.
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


def test_saving_the_queue_on_this_device_warns_first_when_it_will_not_fit():
    """One press saves Up next from the playing track on; too big, and a dialog offers what fits."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for native player checks")
    source = (ROOT / "static" / "js" / "player2.js").read_text()
    html = (ROOT / "static" / "player2.html").read_text()
    assert "confirm(" not in source
    assert re.search(r'<dialog\b[^>]*id="nativeQueueRoomDialog"', html)
    for element in ("nativeQueueDevice", "nativeQueueRoomText", "nativeQueueRoomOk", "nativeQueueRoomCancel", "nativeQueueRoomClose"):
        assert f'id="{element}"' in html, element
    # Two Saves side by side would be a trap: the playlist one says what it is.
    assert re.search(r'id="nativeQueueSave"[^>]*>.*?<span>Save as playlist</span>', html)
    functions = "\n".join(
        re.search(rf"^function {name}\(.*?^\}}", source, re.S | re.M).group(0)
        for name in ("syncQueueDevice", "saveQueueToDevice", "closeQueueRoom", "confirmQueueRoom"))
    helpers = "\n".join(re.search(rf"^const {name} = .*$", source, re.M).group(0) for name in ("queueToSave", "offlineEstimate"))
    bindings = source[source.index("$('nativeQueueDevice').addEventListener"):source.index("$('nativeQueueSave').addEventListener")]
    script = r"""
import assert from 'node:assert/strict';
import { queueSaveOrder, estimateBytes, fitInRoom } from './static/js/player-saved.mjs';
const elements = {};
let focused = null;
const $ = id => elements[id] ||= {
    hidden: false, open: false, disabled: false, textContent: '', title: '', children: [], attributes: {}, listeners: {},
    addEventListener(type, listener) { this.listeners[type] = listener; },
    setAttribute(name, value) { this.attributes[name] = value; },
    replaceChildren(...children) { this.children = children; },
    focus() { focused = id; },
    showModal() { this.open = true; },
    close() { this.open = false; },
};
const dispatch = (id, type, target = $(id)) => {
    const event = { currentTarget: $(id), target, preventDefault() { this.defaultPrevented = true; } };
    $(id).listeners[type](event);
    return event;
};
const el = (tag, props = {}) => ({ tag, ...props });
const icon = name => ({ icon: name });
const MB = 1_000_000;
const formatBytes = bytes => `${Math.round(bytes / MB)} MB`;
let offline = false, toasts = [], sent = [], used = 0, reserved = 0, cap = 100 * MB;
const savedPaths = new Set(), queued = new Set();
const isOffline = () => offline;
const toast = message => toasts.push(message);
const isSaved = path => savedPaths.has(path);
let saver = { isQueued: path => queued.has(path), estimatedUsage: () => used + reserved };
const capBytes = () => cap;
const getOfflineQuality = () => 'medium';
const reducedFormat = (track, quality) => (track.codec === 'flac' && quality === 'medium' ? { codec: 'opus', kbps: 160 } : null);
const saveTracks = tracks => sent.push(tracks.map(track => track.path));
// 400 seconds at 160 kbps: 8 MB each.
const song = path => ({ path, codec: 'flac', bitrate_kbps: 900, duration: 400 });
const queue = { tracks: ['a', 'b', 'c', 'd'].map(song), index: 2 };
const dialog = $('nativeQueueRoomDialog');
let savingToDevice = null;
""" + helpers + "\n" + functions + "\n" + bindings + r"""
syncQueueDevice();
assert.equal($('nativeQueueDevice').hidden, false);
assert.equal($('nativeQueueDevice').disabled, false);
assert.equal($('nativeQueueDevice').title, 'Save the queue on this device');

// Room for all of it: no questions, from the playing track on.
dispatch('nativeQueueDevice', 'click');
assert.equal(dialog.open, false);
assert.deepEqual(sent, [['c', 'd', 'a', 'b']]);

// 32 MB wanted, 20 MB free: ask first, offering the first two.
cap = 20 * MB;
dispatch('nativeQueueDevice', 'click');
assert.equal(dialog.open, true);
assert.equal(sent.length, 1, 'nothing starts before the answer');
assert.match($('nativeQueueRoomText').textContent, /^The remaining 4 tracks need about 32 MB, and there is about 20 MB of room left\. The first 2/);
assert.match($('nativeQueueRoomText').textContent, /Room for under Saved/);
assert.equal($('nativeQueueRoomOk').hidden, false);
assert.equal($('nativeQueueRoomOk').textContent, 'Save the first 2');
assert.equal($('nativeQueueRoomCancel').textContent, 'Cancel');
queue.tracks = [song('z')]; // The queue moves on whilst the dialog is open...
dispatch('nativeQueueRoomOk', 'click');
assert.deepEqual(sent[1], ['c', 'd'], '...and the press is what counts');
assert.equal(dialog.open, false);
assert.equal(focused, 'nativeQueueDevice');
queue.tracks = ['a', 'b', 'c', 'd'].map(song);

// Every way out saves nothing.
for (const close of [() => dispatch('nativeQueueRoomCancel', 'click'), () => dispatch('nativeQueueRoomClose', 'click'), () => dispatch('nativeQueueRoomDialog', 'click')]) {
    dispatch('nativeQueueDevice', 'click');
    assert.equal(dialog.open, true);
    close();
    assert.equal(dialog.open, false);
}
dispatch('nativeQueueDevice', 'click');
dispatch('nativeQueueRoomDialog', 'click', $('nativeQueueRoomText'));
assert.equal(dialog.open, true, 'a click inside the card is not a click on the backdrop');
assert.equal(dispatch('nativeQueueRoomDialog', 'cancel').defaultPrevented, true);
assert.equal(dialog.open, false);
dispatch('nativeQueueRoomOk', 'click');
assert.equal(sent.length, 2, 'a closed dialog has nothing left to save');

// Not even one fits: say so, and offer only Close.
used = 15 * MB;
dispatch('nativeQueueDevice', 'click');
assert.match($('nativeQueueRoomText').textContent, /there is only about 5 MB left\. Remove some saved music/);
assert.equal($('nativeQueueRoomOk').hidden, true);
assert.equal($('nativeQueueRoomCancel').textContent, 'Close');
dispatch('nativeQueueRoomCancel', 'click');
used = 25 * MB; // Over the cap already, after it was lowered.
dispatch('nativeQueueDevice', 'click');
assert.match($('nativeQueueRoomText').textContent, /there is no room left/);
dispatch('nativeQueueRoomCancel', 'click');
used = 0; cap = 100 * MB;

// Earlier downloads use some of the room before this batch starts.
cap = 40 * MB; reserved = 20 * MB;
dispatch('nativeQueueDevice', 'click');
assert.equal(dialog.open, true);
assert.equal($('nativeQueueRoomOk').textContent, 'Save the first 2');
dispatch('nativeQueueRoomCancel', 'click');
reserved = 0; cap = 100 * MB;

// Saved and already-saving tracks are not asked for again.
savedPaths.add('c'); queued.add('d');
dispatch('nativeQueueDevice', 'click');
assert.deepEqual(sent[2], ['a', 'b']);
syncQueueDevice();
assert.equal($('nativeQueueDevice').children[0].icon, 'fa-download', 'not all saved while d is on its way');

// Everything saved: a tick, and nothing left to press.
queued.clear();
for (const track of queue.tracks) savedPaths.add(track.path);
syncQueueDevice();
assert.equal($('nativeQueueDevice').disabled, true);
assert.equal($('nativeQueueDevice').children[0].icon, 'fa-circle-check');
assert.equal($('nativeQueueDevice').title, 'Everything in the queue is saved on this device');
assert.equal($('nativeQueueDevice').attributes['aria-label'], 'Everything in the queue is saved on this device');
dispatch('nativeQueueDevice', 'click');
assert.equal(sent.length, 3);
assert.match(toasts.at(-1), /Everything in the queue is saved/);

// Offline, or an empty queue: greyed, and a press only explains.
savedPaths.clear();
offline = true;
syncQueueDevice();
assert.equal($('nativeQueueDevice').disabled, true);
dispatch('nativeQueueDevice', 'click');
assert.match(toasts.at(-1), /offline/);
assert.equal(dialog.open, false);
offline = false;
queue.tracks = [];
syncQueueDevice();
assert.equal($('nativeQueueDevice').disabled, true);

// Plain http has no saved music at all, so no button.
saver = null;
syncQueueDevice();
assert.equal($('nativeQueueDevice').hidden, true);
assert.equal(sent.length, 3);
process.exit(0);
"""
    result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_on_a_small_screen_the_speaker_opens_a_volume_slider_and_mutes_from_inside_it():
    """Eight controls in one phone-width row pushed the slider off the edge. Compact, it lives behind the speaker."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for native player checks")
    source = (ROOT / "static" / "js" / "player2.js").read_text()
    html = (ROOT / "static" / "player2.html").read_text()
    pop = re.search(r'<div class="np-volume-pop" id="nativeVolumePop">(.*?)</div>', html, re.S).group(1)
    for element in ("nativeVolume", "nativeVolumeValue", "nativeMutePop"):
        assert f'id="{element}"' in pop, f"{element} belongs in the popover"
    assert 'id="nativeMute"' not in pop, "the speaker stays outside, or opening the slider would hide its own button"
    assert "const compactControls = matchMedia('(max-width: 900px)');" in source
    functions = "\n".join(
        re.search(rf"^function {name}\(.*?^\}}", source, re.S | re.M).group(0)
        for name in ("updateVolume", "setVolumePop", "closeVolumePopOnEscape"))
    binding_start = source.index("$('nativeVolume').addEventListener")
    binding_end = source.index("$('nativeEqToggle').addEventListener", binding_start)
    bindings = source[binding_start:binding_end]
    script = r"""
import assert from 'node:assert/strict';
const elements = {};
let focused = null;
const $ = id => elements[id] ||= {
    id, value: '', title: '', icon: null, attributes: {}, classes: new Set(), listeners: {}, inside: new Set([id]),
    classList: { toggle(name, on) { on ? elements[id].classes.add(name) : elements[id].classes.delete(name); }, contains(name) { return elements[id].classes.has(name); } },
    addEventListener(type, listener) { this.listeners[type] = listener; },
    setAttribute(name, value) { this.attributes[name] = value; },
    removeAttribute(name) { delete this.attributes[name]; },
    replaceChildren(child) { this.icon = child; },
    contains(target) { return this.inside.has(target.id); },
    focus() { focused = id; },
    getBoundingClientRect() { return { top: 0, bottom: 0 }; },
};
$('nativeVolumePop').inside.add('nativeVolume').add('nativeMutePop').add('nativeVolumeValue');
const documentListeners = {};
const document = {
    addEventListener(type, listener) { documentListeners[type] = listener; },
    querySelector() { return $('header'); },
};
const compactControls = { matches: true, listeners: {}, addEventListener(type, listener) { this.listeners[type] = listener; } };
const icon = name => name;
const remember = () => {};
const setParam = () => {};
let master = null, volume = .8, muted = false;
const click = id => $(id).listeners.click({ currentTarget: $(id) });
const key = (id, name) => { const event = { key: name, stopped: false, stopPropagation() { this.stopped = true; } }; $(id).listeners.keydown(event); return event; };
const tap = id => documentListeners.pointerdown({ target: $(id) });
const open = () => $('nativeVolumePop').classList.contains('is-open');
""" + functions + "\n" + bindings + r"""
updateVolume(); setVolumePop(false);
assert.equal($('nativeMute').attributes['aria-label'], 'Volume');
assert.equal($('nativeMute').attributes['aria-expanded'], 'false');
assert.equal($('nativeMute').attributes['aria-controls'], 'nativeVolumePop');
assert.equal($('nativeMutePop').attributes['aria-label'], 'Mute');

click('nativeMute');
assert.equal(open(), true);
assert.equal(muted, false); // Opening the slider is not muting.
assert.equal($('nativeMute').attributes['aria-expanded'], 'true');
click('nativeMute');
assert.equal(open(), false); // The speaker closes what it opened.

click('nativeMute');
$('nativeVolume').value = '30';
$('nativeVolume').listeners.input();
assert.equal(volume, .3);
assert.equal($('nativeVolumeValue').value, '30');
assert.equal($('nativeMute').icon, 'fa-volume-low');
click('nativeMutePop');
assert.equal(muted, true);
assert.equal(open(), true); // Stays open, so you can hear what you did.
assert.equal($('nativeMute').icon, 'fa-volume-xmark');
assert.equal($('nativeMutePop').icon, 'fa-volume-xmark');
assert.equal($('nativeMutePop').attributes['aria-label'], 'Unmute');
assert.equal($('nativeMute').attributes['aria-label'], 'Volume');
click('nativeMutePop');
assert.equal(muted, false);

tap('nativeVolume');
tap('nativeMutePop');
assert.equal(open(), true); // Taps inside leave it be.
tap('nativeMute');
assert.equal(open(), true); // The speaker's own click decides, or one tap would close and reopen it.
tap('nativeSeek');
assert.equal(open(), false); // Anywhere else puts it away.

click('nativeMute');
assert.equal(key('nativeVolumePop', 'Escape').stopped, true);
assert.equal(open(), false);
assert.equal(focused, 'nativeMute');
click('nativeMute');
key('nativeMute', 'Escape');
assert.equal(open(), false);
assert.equal(key('nativeMute', 'Escape').stopped, false); // Closed, Escape is someone else's business.

click('nativeMute');
compactControls.matches = false; // Turned the iPad sideways.
compactControls.listeners.change();
assert.equal(open(), false);
assert.equal('aria-expanded' in $('nativeMute').attributes, false);
assert.equal('aria-controls' in $('nativeMute').attributes, false);
assert.equal($('nativeMute').attributes['aria-label'], 'Mute');

click('nativeMute');
assert.equal(muted, true); // Wide, the speaker mutes as it always has.
assert.equal(open(), false);
assert.equal($('nativeMute').attributes['aria-label'], 'Unmute');
click('nativeMute');
assert.equal(muted, false);
process.exit(0);
"""
    result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_a_small_screen_gives_the_player_buttons_two_rows_and_room_to_press_them():
    css = re.sub(r"/\*.*?\*/", "", (ROOT / "static" / "player2.css").read_text(), flags=re.S)

    def media(query):
        match = re.search(r"@media \(" + re.escape(query) + r"\)\s*\{", css)
        depth, index = 1, match.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(css[index], 0)
            index += 1
        return css[match.end():index - 1]

    def rule(block, selector):
        return re.search(r"(?:^|\n)\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", block).group(1)

    compact = media("max-width: 900px")
    # Two rows: the big three wrap onto a line of their own, and the extras and
    # volume share the second, spread evenly as equals.
    row = rule(compact, ".np-control-row")
    assert "display: flex" in row and "flex-wrap: wrap" in row and "justify-content: space-between" in row
    assert "flex: 0 0 100%" in rule(compact, ".np-primary-controls")
    assert "display: contents" in rule(compact, ".np-extra-controls")
    assert "grid-area: primary" in rule(css, ".np-primary-controls")
    assert "grid-area: extras" in rule(css, ".np-extra-controls")
    assert "width: 44px; height: 44px" in rule(compact, ".np-transport .np-icon-btn")
    assert "display: none" in rule(compact, ".np-volume-pop")
    assert "display: flex" in rule(compact, ".np-volume-pop.is-open")
    slider = rule(compact, '.np-volume-pop input[type="range"]')
    assert "writing-mode: vertical-lr" in slider and "touch-action: none" in slider
    # Wide, the wrapper must vanish from the layout and never hide the slider.
    assert "display: contents" in rule(css, ".np-volume-pop")
    assert "display: none" in rule(css, "#nativeMutePop")

    phone = media("max-width: 720px")
    for gone in (".np-volume input", ".np-control-group", ".np-play", ".np-control-row"):
        assert not re.search(r"(?:^|\n)\s*" + re.escape(gone) + r"\s*\{", phone), f"{gone} at 720px undoes the compact layout"
    assert ".np-volume output" not in compact, "the popover shows the percentage"

    offenders = []
    for selector in (".np-control-row", ".np-primary-controls", ".np-volume-pop"):
        for match in re.finditer(r"\b(margin|padding|gap)[a-z-]*\s*:\s*([^;]*);", rule(compact, selector)):
            offenders += [f"{selector}: {match.group(0)}" for length in re.findall(r"(?<![\w.-])(\d+(?:\.\d+)?(?:px|rem|em))(?!\w)", match.group(2)) if length != "1px"]
    assert offenders == [], "Raw spacing in the compact controls, use var(--space-N):\n" + "\n".join(offenders)


def test_the_app_header_rule_leaves_the_players_headings_alone():
    """The players load style.css too. A bare `h1` in its phone header rule
    stretched the Native idle heading to fill its panel, pushing the eyebrow
    up under the visualiser picker and the line below down to the floor."""
    css = re.sub(r"/\*.*?\*/", "", (ROOT / "static" / "style.css").read_text(), flags=re.S)
    assert not re.search(r"(?:^|[\n}])\s*h1\s*\{[^}]*flex:", css)
    assert re.search(r"\.header-home h1\s*\{[^}]*flex: 1 1 auto", css)
