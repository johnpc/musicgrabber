"""Playback order must stay predictable as the native queue changes underneath it."""
import shutil
import subprocess

import pytest

from app_source import ROOT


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
