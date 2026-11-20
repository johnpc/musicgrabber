"""Exercise queue polling with delayed responses, without touching the library."""

import shutil
import subprocess
from pathlib import Path

import pytest

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui


@pytest.mark.parametrize("outcome", ["success", "failure"])
@pytest.mark.parametrize("next_term,next_status", [("new", ""), ("", ""), ("old", "failed"), ("new", "failed")])
def test_changed_search_discards_old_response_and_fetches_latest(outcome, next_term, next_status):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the queue browser regression check")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const source = require('./tests/app_source.js')();
const start = source.indexOf('        async function loadJobs(');
const end = source.indexOf('        function secondsSince(', start);
assert(start >= 0 && end > start);
let queueLoadInFlight = false, queueSearchTerm = 'old', queueStatusFilter = '', allQueueJobs = [];
let queueTotals = null, queueLastUpdatedAt = 0, queuePage = 1, queueTotalMatches = 0;
let queueHistorySortMode = 'recent', queueJumpTarget = null;
const queuePageSize = () => 10;
const expandedJobIds = new Set(), showToast = () => {}, highlightQueueJob = () => {};
const queueTab = {innerHTML: ''};
const pending = [], rendered = [];
const apiFetch = url => new Promise((resolve, reject) => pending.push({url, resolve, reject}));
const renderQueueSummary = () => {};
const renderQueuePage = () => rendered.push({term: queueSearchTerm, status: queueStatusFilter, jobs: allQueueJobs});
eval(source.slice(start, end));
(async () => {
    const first = loadJobs();
    queueSearchTerm = process.argv[2];
    queueStatusFilter = process.argv[3];
    await loadJobs(false);
    assert.equal(pending.length, 1, 'requests should stay serial');
    if (process.argv[1] === 'failure') pending[0].reject(new Error('old request failed'));
    else pending[0].resolve({ok: true, json: async () => ({jobs: [{id: 'old'}]})});
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(rendered, [], 'outdated results must never render');
    assert(!queueTab.innerHTML.includes('Failed to load queue'));
    assert.equal(pending.length, 2, 'latest search must run as soon as the old request finishes');
    assert.equal(pending[1].url, '/api/jobs?page=1&per_page=10&sort=recent' + (queueSearchTerm ? `&q=${queueSearchTerm}` : '')
                 + (queueStatusFilter ? '&status=failed' : '') + '&slim=1');  // a retry is a background poll
    pending[1].resolve({ok: true, json: async () => ({jobs: [{id: 'latest'}], queue_totals: {completed: 1}, total: 1, page: 1})});
    await first;
    assert.deepEqual(rendered, [{term: queueSearchTerm, status: queueStatusFilter, jobs: [{id: 'latest'}]}]);
    assert.equal(queueLoadInFlight, false);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, "-e", script, outcome, next_term, next_status],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("stats_count,yours,term,expect,unexpected", [
    (3, 3, "", "<strong>3</strong> failed downloads across your whole queue.", "every account"),
    (5, 3, "", "Stats counts every account's failures; this list only holds yours.", None),
    (3, 3, "boards", "failed downloads matching &ldquo;boards&rdquo;", "every account"),
])
def test_stats_failed_click_lands_on_a_failed_filter(stats_count, yours, term, expect, unexpected):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the queue browser regression check")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const source = require('./tests/app_source.js')();
const start = source.indexOf('        function queueFailedFilterStatus(');
const end = source.indexOf('        function qualityDetailRows(', start);
assert(start >= 0 && end > start);
const [statsCount, yours, term, expect, unexpected] = process.argv.slice(1);
let queueStatusFilter = '', queueStatsFailedCount = null, queuePage = 4;
let queueSearchTerm = term;
const escapeHtml = s => s;
const clicked = [], loads = [];
const document = {querySelector: sel => ({click: () => clicked.push(sel)})};
const loadJobs = () => loads.push({status: queueStatusFilter, term: queueSearchTerm});
eval(source.slice(start, end));
showQueueFailures(Number(statsCount));
assert.deepEqual(clicked, ['[data-tab="queue"]', '#queueModePills .pill[data-value="queue"]'],
                 'lands on the Download Queue pill, not wherever the Queue tab was left');
assert.equal(queueStatusFilter, 'failed');
assert.equal(queuePage, 1);
assert.equal(queueSearchTerm, term, 'the search must survive the trip');
// What the Queue then fetched back: only this user's failures.
let queueTotalMatches = Number(yours);
let queueTotals = {failed: Number(yours), completed: 9};
const html = queueFailedFilterStatus();
assert(html.includes(expect), html);
if (unexpected !== 'None') assert(!html.includes(unexpected), html);
assert(html.includes('data-queue-clear-status'));
clearQueueStatusFilter();
assert.deepEqual(loads, [{status: '', term}], 'Show everything keeps the search');
assert.equal(queueStatsFailedCount, null);
"""
    result = subprocess.run(
        [node, "-e", script, str(stats_count), str(yours), term, expect, str(unexpected)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_crossing_the_desktop_breakpoint_keeps_the_first_job_on_screen():
    """25 to a page on a computer, 10 on a phone; turning the tablet round must
    not swap page 100's jobs for whatever page 100 means at the other size."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the queue browser regression check")
    script = r"""
const assert = require('node:assert/strict');
const source = require('./tests/app_source.js')();
const start = source.indexOf('        function queuePageSize(');
const end = source.indexOf('        function stopQueuePolling(', start);
assert(start >= 0 && end > start);
const QUEUE_PAGE_SIZE_PHONE = 10, QUEUE_PAGE_SIZE_DESKTOP = 25;
let handler = null;
const queueDesktopQuery = {matches: true, addEventListener: (type, fn) => { assert.equal(type, 'change'); handler = fn; }};
let queuePage = 100, currentTab = 'queue', queueMode = 'queue';
const loads = [];
const loadJobs = () => loads.push(queuePage);
eval(source.slice(start, end));
assert.equal(queuePageSize(), 25);
// Page 100 at 25 starts with job 2,475; at 10 a page, that job is on page 248.
queueDesktopQuery.matches = false;
handler({matches: false});
assert.equal(queuePageSize(), 10);
assert.equal(queuePage, 248);
// And back: job 2,470 is on page 99 at 25 a page.
queueDesktopQuery.matches = true;
handler({matches: true});
assert.equal(queuePage, 99);
assert.deepEqual(loads, [248, 99]);
// Somewhere else in the app, the switch only remembers where to land.
currentTab = 'settings';
queueDesktopQuery.matches = false;
handler({matches: false});
assert.deepEqual(loads, [248, 99]);
"""
    result = subprocess.run(
        [node, "-e", script],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
