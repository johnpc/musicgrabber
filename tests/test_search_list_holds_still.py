"""Late results wait whilst a search card is being pointed at or played.

Sources answer over several seconds and each batch re-sorts the list, so a tap
could land on a different song from the one aimed at. Run in Node.
"""

import shutil
import subprocess

import pytest

from app_source import ROOT

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

JS = (ROOT / "static" / "js" / "search.js").read_text(encoding="utf-8")

PRELUDE = """
const assert = require('node:assert/strict');
let now = 10000, hasCards = true, currentSearchToken = 1, currentPreviewKey = null, previewRequestKey = null, tick = null;
const performance = { now: () => now }, toasts = [], shown = [];
const setInterval = fn => { tick = fn; return 1; }, clearInterval = () => { tick = null; };
let top = 0;
const card = { dataset: { videoId: 'v' }, getBoundingClientRect: () => ({ top }) };
const element = () => ({ on: {}, hidden: true, matches: () => false, querySelector: () => hasCards ? {} : null,
    querySelectorAll: () => hasCards ? [card] : [],
    addEventListener(name, fn) { this.on[name] = fn; } });
const resultsTab = element(), button = element(), window = element(), document = { getElementById: () => button };
const showToast = text => toasts.push(text), stopPreview = () => { currentPreviewKey = null; };
const point = () => resultsTab.on.pointermove({ pointerType: 'mouse', target: { closest: () => ({}) } });
const press = (on = '.result-item') => { let stopped = false; resultsTab.on.click({
    target: { closest: what => what === '.result-item' || what === on ? card : null }, stopPropagation() { stopped = true; }, preventDefault() {} }); return stopped; };
"""


def _run(checks):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the search list check")
    code = JS[JS.index("const LIST_POINTING_MS"):JS.index("// Streaming search: consume the NDJSON")]
    result = subprocess.run([node, "-e", PRELUDE + code + checks], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_nobody_looking_means_nothing_waits():
    _run("updateResultsWhenIdle('results', 1, () => shown.push('a')); assert.deepEqual(shown, ['a']); assert(button.hidden);")


def test_a_pointed_at_list_holds_still_then_catches_up_once():
    _run("""
        point();
        updateResultsWhenIdle('results', 1, () => shown.push('early'));
        updateResultsWhenIdle('results', 1, () => shown.push('late'));
        updateResultsWhenIdle('extras', 1, () => shown.push('extras'));
        tick(); assert.deepEqual(shown, []); assert(!button.hidden);
        now += 1600; tick();
        assert.deepEqual(shown, ['late', 'extras']); assert(button.hidden); assert.equal(tick, null);
    """)


def test_a_preview_holds_it_until_stopped_or_the_button_is_pressed():
    _run("""
        currentPreviewKey = 'x'; updateResultsWhenIdle('results', 1, () => shown.push('a'));
        now += 60000; tick(); assert.deepEqual(shown, []);
        button.on.click(); assert.deepEqual(shown, ['a']);
    """)


def test_a_press_just_after_the_list_moved_downloads_nothing():
    _run("""
        updateResultsWhenIdle('results', 1, () => { top = 116; });
        now += 100; assert(press()); assert.equal(toasts.length, 1);
        assert(!press('.preview-btn'), 'a preview is harmless');
        now += 400; assert(!press());
    """)


def test_a_card_that_stayed_put_can_be_pressed_at_once():
    _run("updateResultsWhenIdle('results', 1, () => {}); now += 100; assert(!press());")


def test_a_new_search_drops_what_was_waiting():
    _run("""
        point(); updateResultsWhenIdle('results', 1, () => shown.push('old'));
        currentSearchToken = 2; now += 1600; tick(); assert.deepEqual(shown, []);
    """)


def test_a_finger_down_holds_the_list_until_its_tap_has_landed():
    _run("""
        resultsTab.on.pointerdown({ pointerType: 'touch' });
        updateResultsWhenIdle('results', 1, () => shown.push('a'));
        now += 5000; tick(); assert.deepEqual(shown, []);
        window.on.pointerup(); tick(); assert.deepEqual(shown, [], 'the click comes after the finger lifts');
        now += 400; tick(); assert.deepEqual(shown, ['a']);
    """)
