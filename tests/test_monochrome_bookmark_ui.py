"""Exercise the saved bookmark with a fake clock and throwaway playback passes."""

import subprocess

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui


def test_monochrome_bookmark():
    subprocess.run(["node", "-e", """
        const assert = require('node:assert/strict');
        const js = require('fs').readFileSync('static/js/settings.js', 'utf8');
        const send = eval('(' + js.slice(js.indexOf('async function sendMonochromeSession'),
            js.indexOf('const monochromeBookmark =')) + ')');
        global.location = {origin: 'https://monochrome.st'};
        let now = 10000, reads = 0, message, copied;
        Date.now = () => now;
        global.alert = text => message = text;
        global.confirm = () => true;
        global.prompt = (_, value) => copied = value;
        global.localStorage = {getItem: () => ++reads === 1 ? '{"session":"old","expires":1}' : 'fresh'};
        global.setTimeout = (fn, ms) => {
            if (ms === 500) { now += ms; fn(); }
            else return require('timers').setTimeout(fn, 250);
        };
        const target = 'https://music.example';
        global.window = {opener: {postMessage(data, origin, ports) {
            assert.equal(origin, target);
            assert.equal(data.grant, 'fresh');
            ports[0].postMessage('received');
        }}};
        (async () => {
            await send(target);
            assert.equal(reads, 2);
            assert.match(message, /received/);
            window.opener.postMessage = () => {};
            await send(target);
            assert.equal(copied, 'fresh');
            localStorage.getItem = () => null;
            await send(target);
            assert.match(message, /two minutes/);
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """], cwd=ROOT, check=True, timeout=10)
