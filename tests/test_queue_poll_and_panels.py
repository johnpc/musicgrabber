"""Queue poll cost, queue card diffing, and watched panels that stay open.

The JavaScript checks run the real functions out of static/js/ under Node
with a deliberately tiny fake DOM, so no browser, container, or library is
needed. They prove the logic; they cannot prove it looks right.
"""

import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from app_source import app_js

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = Path(__file__).resolve().parents[1]
APP_JS = app_js()


# ---------------------------------------------------------------- server side

def test_file_still_there_trusts_a_hit_for_the_ttl_then_looks_again(tmp_path, monkeypatch):
    from routes import jobs as jobs_routes

    target = tmp_path / "song.flac"
    target.write_text("x")
    monkeypatch.setattr(jobs_routes, "_file_exists_seen", {})
    clock = [1000.0]
    monkeypatch.setattr(jobs_routes.time, "monotonic", lambda: clock[0])
    stats = []
    real_exists = Path.exists

    def counting_exists(self):
        stats.append(str(self))
        return real_exists(self)

    monkeypatch.setattr(jobs_routes._Path, "exists", counting_exists)

    assert jobs_routes._file_still_there(str(target)) is True
    assert jobs_routes._file_still_there(str(target)) is True
    clock[0] += jobs_routes._FILE_EXISTS_TTL - 1
    assert jobs_routes._file_still_there(str(target)) is True
    assert len(stats) == 1, "a present file is statted once inside the TTL"

    target.unlink()
    assert jobs_routes._file_still_there(str(target)) is True, "still trusted inside the TTL"
    clock[0] += 2
    assert jobs_routes._file_still_there(str(target)) is False, "gone once the TTL lapses"
    assert str(target) not in jobs_routes._file_exists_seen


def test_file_still_there_cache_is_bounded(tmp_path, monkeypatch):
    from routes import jobs as jobs_routes

    monkeypatch.setattr(jobs_routes, "_file_exists_seen", {})
    monkeypatch.setattr(jobs_routes, "_FILE_EXISTS_CACHE_MAX", 3)
    for i in range(10):
        f = tmp_path / f"{i}.mp3"
        f.write_text("x")
        assert jobs_routes._file_still_there(str(f)) is True
    assert len(jobs_routes._file_exists_seen) <= 3


def test_get_jobs_polls_do_not_restat_and_only_flag_vanished_files_once(tmp_path, monkeypatch):
    from routes import jobs as jobs_routes

    here = tmp_path / "here.flac"
    here.write_text("x")
    gone = tmp_path / "gone.flac"

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY, artist TEXT, title TEXT, status TEXT, error TEXT,
            user_id TEXT, created_at TEXT, completed_at TEXT, progress_at TEXT,
            source TEXT, source_history TEXT, file_deleted INTEGER DEFAULT 0,
            final_path TEXT, convert_audio INTEGER DEFAULT 0,
            acquisition_target_id TEXT, acquisition_cycle INTEGER
        );
        CREATE TABLE watched_playlist_tracks (job_id TEXT, resolved_path TEXT);
        CREATE TABLE acquisition_targets (id TEXT, mode TEXT, cycle_count INT, attempt_count INT,
            status TEXT, last_attempt_at TEXT, last_error TEXT);
        CREATE TABLE acquisition_attempts (target_id TEXT);
        CREATE TABLE bulk_imports (id TEXT, status TEXT, stage TEXT, override_dir TEXT,
            album_title TEXT, user_id TEXT, created_at TEXT);
        CREATE TABLE bulk_import_tracks (import_id TEXT, line_num INT, artist TEXT, job_id TEXT);
    """)
    for job_id, path in (("a", here), ("b", gone)):
        conn.execute(
            "INSERT INTO jobs (id, artist, title, status, created_at, final_path) VALUES (?,?,?,?,?,?)",
            (job_id, "Artist", f"Song {job_id}", "completed", "2026-01-01 00:00:00", str(path)),
        )
    conn.commit()

    class NoCloseConn:
        """db_conn() yields a pooled connection; keep the in-memory one alive."""
        def __getattr__(self, name):
            return getattr(conn, name)

    @contextmanager
    def fake_db_conn():
        yield NoCloseConn()

    monkeypatch.setattr(jobs_routes, "db_conn", fake_db_conn)
    monkeypatch.setattr(jobs_routes, "_file_exists_seen", {})
    stats = []
    real_exists = Path.exists
    monkeypatch.setattr(
        jobs_routes._Path, "exists",
        lambda self: (stats.append(str(self)), real_exists(self))[1],
    )
    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))

    first = jobs_routes.get_jobs(limit=250, http_request=request)
    flags = {j["id"]: j["file_deleted"] for j in first["jobs"]}
    assert flags == {"a": 0, "b": 1}
    assert len(stats) == 2

    for _ in range(5):
        again = jobs_routes.get_jobs(limit=250, http_request=request)
    # "a" is cached; "b" was persisted as deleted, so neither is statted again.
    assert len(stats) == 2
    assert {j["id"]: j["file_deleted"] for j in again["jobs"]} == {"a": 0, "b": 1}
    assert conn.execute("SELECT file_deleted FROM jobs WHERE id='b'").fetchone()[0] == 1


def _realistic_jobs_db(rows=250):
    """In-memory jobs table with every column a real row carries, filled the way
    a finished download fills them, so payload sizes mean something."""
    import json as _json

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    cols = (
        "id video_id title artist status error download_type playlist_name total_tracks "
        "completed_tracks failed_tracks skipped_tracks m3u_path source source_history "
        "slskd_username slskd_filename slskd_size convert_audio source_url "
        "selected_duration_secs file_deleted final_path metadata_source override_dir "
        "album_release_mbid album_name album_track_title album_track_number "
        "album_track_total album_context created_at completed_at search_query "
        "search_token audio_quality uploader user_id progress_stage progress_at "
        "acquisition_target_id acquisition_cycle requested_video_fallback"
    ).split()
    assert len(cols) == 43
    conn.execute(f"CREATE TABLE jobs ({', '.join(c + ' ' + ('INTEGER' if c in ('file_deleted', 'convert_audio', 'acquisition_cycle') else 'TEXT') for c in cols)})")
    conn.executescript("""
        CREATE TABLE watched_playlist_tracks (job_id TEXT, resolved_path TEXT);
        CREATE TABLE acquisition_targets (id TEXT, mode TEXT, cycle_count INT, attempt_count INT,
            status TEXT, last_attempt_at TEXT, last_error TEXT);
        CREATE TABLE acquisition_attempts (target_id TEXT);
        CREATE TABLE bulk_imports (id TEXT, status TEXT, stage TEXT, override_dir TEXT,
            album_title TEXT, user_id TEXT, created_at TEXT);
        CREATE TABLE bulk_import_tracks (import_id TEXT, line_num INT, artist TEXT, job_id TEXT);
    """)
    for i in range(rows):
        uid = f"3f2b6c1e-8d4a-4b7e-9a51-{i:012d}"
        conn.execute(
            f"INSERT INTO jobs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            (
                uid, f"dQw4w9WgXc{i % 10}", f"A Reasonably Long Track Title {i}", "Some Artist Name",
                "completed", None, "single", "Road Trip Mix 2026", 40, 38, 1, 1,
                "/music/Playlists/Road Trip Mix 2026/Road Trip Mix 2026.m3u", "youtube",
                _json.dumps(["youtube"]), None, None, None, 0,
                f"https://www.youtube.com/watch?v=dQw4w9WgXc{i % 10}", 215.0, 0,
                f"/music/Singles/Some Artist Name/Some Artist Name - A Reasonably Long Track Title {i}.flac",
                "musicbrainz_text", None, "5b1c0f7e-2a64-4b0e-8e3d-1d2f9a7c6b10",
                "An Album With A Name", "A Reasonably Long Track Title", 3, 12,
                _json.dumps({"release_mbid": "5b1c0f7e-2a64-4b0e-8e3d-1d2f9a7c6b10", "disc": 1, "tracks": 12}),
                f"2026-10-0{1 + i % 9} 12:00:00", f"2026-10-0{1 + i % 9} 12:03:11",
                "some artist name a reasonably long track title official audio",
                "9e0f3b0a7c5d4e2f8a1b6c3d5e7f9012", "FLAC 16bit/44.1kHz (from Opus 160kbps)",
                "Some Artist Name - Topic", "4f1a2b3c-0000-4000-8000-000000000001", "Finished",
                f"2026-10-0{1 + i % 9} 12:03:11", None, None, 0,
            ),
        )
    conn.commit()
    return conn


def _call_get_jobs(jobs_routes, monkeypatch, conn, **kwargs):
    class NoCloseConn:
        def __getattr__(self, name):
            return getattr(conn, name)

    @contextmanager
    def fake_db_conn():
        yield NoCloseConn()

    monkeypatch.setattr(jobs_routes, "db_conn", fake_db_conn)
    monkeypatch.setattr(jobs_routes, "_file_exists_seen", {})
    # Pretend every library file is present; this is about payload, not disks.
    monkeypatch.setattr(jobs_routes, "_file_still_there", lambda path: True)
    request = SimpleNamespace(state=SimpleNamespace(user_id="4f1a2b3c-0000-4000-8000-000000000001", is_admin=True))
    return jobs_routes.get_jobs(http_request=request, **kwargs)


def test_slim_poll_drops_unread_columns_and_default_stays_complete(monkeypatch):
    import json as _json
    from routes import jobs as jobs_routes

    conn = _realistic_jobs_db()
    full = _call_get_jobs(jobs_routes, monkeypatch, conn, limit=250)
    slim = _call_get_jobs(jobs_routes, monkeypatch, conn, limit=250, slim=True)

    assert len(full["jobs"]) == len(slim["jobs"]) == 250
    assert full["queue_totals"] == slim["queue_totals"] == {"completed": 250}
    for field in jobs_routes._SLIM_DROP_FIELDS:
        assert field in full["jobs"][0], f"default response must keep {field}"
        assert field not in slim["jobs"][0]
    # Everything that is not on the drop list is identical.
    for a, b in zip(full["jobs"], slim["jobs"]):
        assert {k: v for k, v in a.items() if k not in jobs_routes._SLIM_DROP_FIELDS} == b

    full_bytes = len(_json.dumps(full, separators=(",", ":")))
    slim_bytes = len(_json.dumps(slim, separators=(",", ":")))
    print(f"\n/api/jobs 250 rows: default {full_bytes} B, slim {slim_bytes} B "
          f"({100 * (full_bytes - slim_bytes) / full_bytes:.0f}% smaller)")
    assert slim_bytes < full_bytes * 0.85


def test_queue_pages_reach_the_whole_history_in_the_queue_tabs_order(monkeypatch):
    """The Queue used to hold the newest 250 and page them itself; everything
    older was reachable only by search. Pages now come from the server."""
    from routes import jobs as jobs_routes

    conn = _realistic_jobs_db(rows=60)
    ids = [r[0] for r in conn.execute("SELECT id FROM jobs ORDER BY rowid")]
    created = dict(conn.execute("SELECT id, created_at FROM jobs"))
    conn.execute("UPDATE jobs SET status = 'failed' WHERE id IN (?, ?)", (ids[3], ids[40]))
    conn.execute("UPDATE jobs SET status = 'downloading' WHERE id = ?", (ids[10],))
    conn.execute("UPDATE jobs SET status = 'queued' WHERE id = ?", (ids[20],))
    conn.commit()
    get = lambda **kw: _call_get_jobs(jobs_routes, monkeypatch, conn, **kw)

    pages = [get(page=n, per_page=25) for n in (1, 2, 3)]
    seen = [job["id"] for page in pages for job in page["jobs"]]
    assert len(seen) == len(set(seen)) == 60, "every job exactly once, however many share a second"
    assert seen[:2] == [ids[10], ids[20]], "work in progress first, downloading before queued"
    history = [created[i] for i in seen[2:]]
    assert history == sorted(history, reverse=True), "then newest first"
    assert [(p["page"], p["total"], p["pages"]) for p in pages] == [(1, 60, 3), (2, 60, 3), (3, 60, 3)]
    assert get(page=1, per_page=25)["jobs"][5]["id"] == seen[5], "the same page twice is the same page"

    failed_first = [job["id"] for job in get(page=1, per_page=25, sort="failed")["jobs"]]
    assert failed_first[:4] == [ids[10], ids[20], ids[40], ids[3]]

    past_the_end = get(page=9, per_page=25)
    assert past_the_end["page"] == 3 and len(past_the_end["jobs"]) == 10

    found = get(page=1, per_page=25, find=seen[52])
    assert found["found"] is True and found["page"] == 3
    assert seen[52] in [job["id"] for job in found["jobs"]]
    missing = get(page=2, per_page=25, find="not-a-job")
    assert missing["found"] is False and missing["page"] == 2

    assert get(page=1, per_page=5000)["per_page"] == jobs_routes.QUEUE_MAX_PER_PAGE
    searched = get(page=1, per_page=5, q="Title 4")  # 4, then 40 to 49
    assert (searched["total"], searched["pages"], len(searched["jobs"])) == (11, 3, 5)
    assert searched["queue_totals"]["completed"] == 56, "the totals still cover the whole queue"


def test_slim_still_runs_the_stat_check_before_dropping_final_path(tmp_path, monkeypatch):
    from routes import jobs as jobs_routes

    conn = _realistic_jobs_db(rows=1)
    conn.execute("UPDATE jobs SET final_path = ?", (str(tmp_path / "vanished.flac"),))
    conn.commit()
    class NoCloseConn:
        def __getattr__(self, name):
            return getattr(conn, name)

    @contextmanager
    def fake_db_conn():
        yield NoCloseConn()

    monkeypatch.setattr(jobs_routes, "db_conn", fake_db_conn)
    monkeypatch.setattr(jobs_routes, "_file_exists_seen", {})
    request = SimpleNamespace(state=SimpleNamespace(user_id="4f1a2b3c-0000-4000-8000-000000000001", is_admin=True))
    out = jobs_routes.get_jobs(limit=10, slim=True, http_request=request)
    assert out["jobs"][0]["file_deleted"] == 1
    assert "final_path" not in out["jobs"][0]


def test_an_unsure_card_keeps_the_library_copy_through_a_slim_poll(tmp_path, monkeypatch):
    """GitLab #109: an Unsure job's final_path is the copy it might be, and the
    card shows where that lives, so the poll hands it over under its own name."""
    from routes import jobs as jobs_routes

    conn = _realistic_jobs_db(rows=1)
    conn.execute("UPDATE jobs SET status = 'unsure', final_path = '/music/R.E.M./Drive (Live).flac'")
    conn.commit()
    class NoCloseConn:
        def __getattr__(self, name):
            return getattr(conn, name)

    @contextmanager
    def fake_db_conn():
        yield NoCloseConn()

    monkeypatch.setattr(jobs_routes, "db_conn", fake_db_conn)
    request = SimpleNamespace(state=SimpleNamespace(user_id="4f1a2b3c-0000-4000-8000-000000000001", is_admin=True))
    job = jobs_routes.get_jobs(limit=10, slim=True, http_request=request)["jobs"][0]
    assert job["library_copy"] == "/music/R.E.M./Drive (Live).flac"
    assert "final_path" not in job


def test_app_js_never_reads_a_column_the_slim_poll_drops():
    import re
    from routes import jobs as jobs_routes

    index = (ROOT / "static" / "index.html").read_text()
    for field in jobs_routes._SLIM_DROP_FIELDS:
        pattern = re.compile(r"\b" + field + r"\b")
        assert not pattern.search(APP_JS), f"the UI reads {field}; take it off _SLIM_DROP_FIELDS"
        assert not pattern.search(index), f"index.html reads {field}"


def test_only_the_background_poll_asks_for_slim():
    assert "if (!showLoading) url += '&slim=1';" in APP_JS
    assert APP_JS.count("slim=1") == 1


# ---------------------------------------------------------------- source checks

def test_unused_jsstr_helper_is_gone_and_nothing_calls_it():
    assert "jsStr" not in APP_JS
    assert "jsStr" not in (ROOT / "static" / "index.html").read_text()


def test_rate_limit_is_tagged_and_explained_in_the_queue():
    assert "err.status = 429" in APP_JS
    assert "error.status === 429" in APP_JS


def test_artist_poll_has_an_in_flight_guard_and_playlist_poll_keeps_its_own():
    assert "artistLoadInFlight && !showLoading" in APP_JS
    assert "if (watchedLoadInFlight) return;" in APP_JS


# ---------------------------------------------------------------- client side

NODE = shutil.which("node")

FAKE_DOM = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const source = require('./tests/app_source.js')();
const slice = (from, to) => {
    const a = source.indexOf(from), b = source.indexOf(to, a);
    assert(a >= 0 && b > a, from);
    return source.slice(a, b);
};

class El {
    constructor(attrs = {}) {
        this.attrs = attrs; this.children = []; this.parentNode = null;
        this.style = {}; this.id = attrs.id || '';
        this.classes = new Set((attrs.class || '').split(/\s+/).filter(Boolean));
        this.classList = {
            toggle: (c, on) => { on ? this.classes.add(c) : this.classes.delete(c); },
            add: c => this.classes.add(c), remove: c => this.classes.delete(c),
            contains: c => this.classes.has(c),
        };
        this.dataset = {}; this.details = null; this.moves = 0; this.listeners = 0;
        this._innerHTML = '';
    }
    get firstElementChild() { return this.children[0] || null; }
    get nextElementSibling() {
        if (!this.parentNode) return null;
        const i = this.parentNode.children.indexOf(this);
        return this.parentNode.children[i + 1] || null;
    }
    get innerHTML() { return this._innerHTML; }
    set innerHTML(v) {
        for (const c of this.children) c.parentNode = null;
        this.children = []; this._innerHTML = v;
    }
    insertBefore(el, ref) {
        if (el.parentNode) el.parentNode.children.splice(el.parentNode.children.indexOf(el), 1);
        el.parentNode = this; el.moves++;
        const i = ref ? this.children.indexOf(ref) : -1;
        if (i < 0) this.children.push(el); else this.children.splice(i, 0, el);
    }
    remove() { if (this.parentNode) { this.parentNode.children.splice(this.parentNode.children.indexOf(this), 1); this.parentNode = null; } }
    replaceWith(el) { const p = this.parentNode, i = p.children.indexOf(this); this.parentNode = null; p.children.splice(i, 1, el); el.parentNode = p; }
    querySelector(sel) { return sel === '.job-details' ? this.details : null; }
    querySelectorAll() { return []; }
}
const document = {
    createElement: () => ({
        content: { get firstElementChild() { return null; } },
        set innerHTML(html) {
            const id = /data-job-id="([^"]*)"/.exec(html)[1];
            const el = new El({ id: 'card-' + id, class: 'job-item' });
            el.dataset.jobId = id;
            if (html.includes('class="job-details"')) el.details = new El();
            this.content = { firstElementChild: el };
        },
    }),
};
"""


def run_node(body, *args):
    if not NODE:
        pytest.skip("Node.js is required for the queue client checks")
    result = subprocess.run(
        [NODE, "-e", FAKE_DOM + body, *args],
        cwd=ROOT, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_render_jobs_swaps_only_changed_cards_and_keeps_order():
    # The real renderJobs builds ~100 lines of markup per card; swap in a tiny
    # renderCard so the test is about the diffing, not the markup.
    run_node(r"""
const queueTab = new El();
const expandedJobIds = new Set();
let queueStatusFilter = '', queueSearchTerm = '';
const escapeHtml = s => String(s ?? '');
const updateLiveQueueTimes = () => {};
const wired = [];
function wireJobCard(el) { wired.push(el.dataset.jobId); }
const jobCardCache = new WeakMap();
const body = slice('            let cards = jobCardCache.get(container);', '            updateLiveQueueTimes();\n        }\n\n        function formatJobStatus');
let renderCard;
function renderJobs(jobs, container = queueTab) { eval(body); }
renderCard = job => `<div class="job-item" data-job-id="${job.id}"><div class="job-details" style="display:none;">${job.status}</div>${job.status}</div>`;

const ids = () => queueTab.children.map(c => c.dataset.jobId);
const job = (id, status = 'completed') => ({ id, status });

renderJobs([job('a'), job('b'), job('c')]);
assert.deepEqual(ids(), ['a', 'b', 'c']);
const [a, b, c] = queueTab.children;
assert.deepEqual(wired, ['a', 'b', 'c']);

// Nothing changed: no node replaced, none moved, nothing re-wired.
const movesBefore = queueTab.children.map(x => x.moves);
renderJobs([job('a'), job('b'), job('c')]);
assert.deepEqual(queueTab.children, [a, b, c]);
assert.deepEqual(queueTab.children.map(x => x.moves), movesBefore);
assert.equal(wired.length, 3);

// Only b changed: a and c are the very same nodes, b is a new one in the same slot.
renderJobs([job('a'), job('b', 'failed'), job('c')]);
assert.equal(queueTab.children[0], a);
assert.equal(queueTab.children[2], c);
assert.notEqual(queueTab.children[1], b);
assert.equal(b.parentNode, null, 'the replaced card is detached');
assert.deepEqual(ids(), ['a', 'b', 'c']);
assert.equal(a.moves, movesBefore[0]);
assert.equal(c.moves, movesBefore[2], 'unchanged neighbours are not shuffled');

// A job arrives at the top, one leaves, another is reordered.
const b2 = queueTab.children[1];
renderJobs([job('z'), job('c'), job('a'), job('b', 'failed')]);
assert.deepEqual(ids(), ['z', 'c', 'a', 'b']);
assert.equal(queueTab.children[3], b2, 'unchanged card survives a reorder');

renderJobs([job('c')]);
assert.deepEqual(ids(), ['c']);
assert.equal(queueTab.children[0], c);

// Duplicate ids must not collapse into one node.
renderJobs([job('d'), job('d')]);
assert.equal(queueTab.children.length, 2);

// Foreign content (spinner, empty state) means a clean rebuild, not a stale cache.
queueTab.innerHTML = '<div class="empty-state">nothing</div>';
renderJobs([job('c'), job('d')]);
assert.deepEqual(ids(), ['c', 'd']);
assert.notEqual(queueTab.children[0], c, 'cache is not trusted once the container was overwritten');
""")


def test_expansion_follows_expanded_ids_not_the_markup():
    run_node(r"""
const queueTab = new El();
const expandedJobIds = new Set();
let queueStatusFilter = '', queueSearchTerm = '';
const updateLiveQueueTimes = () => {};
function wireJobCard() {}
const jobCardCache = new WeakMap();
const body = slice('            let cards = jobCardCache.get(container);', '            updateLiveQueueTimes();\n        }\n\n        function formatJobStatus');
let renderCard;
function renderJobs(jobs, container = queueTab) { eval(body); }
renderCard = job => `<div class="job-item" data-job-id="${job.id}"><div class="job-details" style="display:none;"></div></div>`;
const jobs = [{ id: 'a' }, { id: 'b' }];

renderJobs(jobs);
const [a, b] = queueTab.children;
assert.equal(a.details.style.display, 'none');

// What toggleJobDetails does, then a poll that changes nothing.
expandedJobIds.add('a'); a.details.style.display = 'block';
renderJobs(jobs);
assert.equal(queueTab.children[0], a, 'opening a card does not make it look changed');
assert.equal(a.details.style.display, 'block');
assert.equal(b.details.style.display, 'none');

// jumpToJob adds an id without touching the DOM; the next render opens it.
expandedJobIds.add('b');
renderJobs(jobs);
assert.equal(b.details.style.display, 'block');
assert(b.classes.has('expanded'));

// Collapsed by its own toggle, so the render keeps it that way.
expandedJobIds.delete('a'); a.details.style.display = 'none';
renderJobs(jobs);
assert.equal(a.details.style.display, 'none');
""")


def test_real_render_card_markup_ignores_the_ticking_clock():
    """The elapsed seconds are filled in by updateLiveQueueTimes, so the markup
    for an active job must be identical from one second to the next."""
    run_node(r"""
const queueTab = new El();
const expandedJobIds = new Set();
let queueStatusFilter = '', queueSearchTerm = '';
const escapeHtml = s => String(s ?? ''), escapeAttr = escapeHtml;
eval(slice('        function uiAction(', '        function dispatchUiAction('));
const getSourceLabel = s => s, getSourceBadge = s => s, formatDateYmd = t => t;
const formatDuration = () => '', formatMetadataSource = s => s, qualityDetailRows = () => '';
const formatJobStatus = s => s;
let now = 1000000;
const secondsSince = () => now;
const formatElapsedSeconds = n => `${n}s`;
const updateLiveQueueTimes = () => {};
const wired = [];
function wireJobCard(el) { wired.push(el); }
const jobCardCache = new WeakMap();
function renderJobs(jobs, container = queueTab) {
    eval(slice('            const renderCard = job => {', '            updateLiveQueueTimes();\n        }\n\n        function formatJobStatus'));
}
const active = { id: 'x', status: 'downloading', artist: 'A', title: 'T', created_at: '2026-01-01T00:00:00Z', progress_stage: 'Fetching' };
renderJobs([active]);
const first = queueTab.children[0];
now += 5;
renderJobs([active]);
assert.equal(queueTab.children[0], first, 'an elapsed-time tick is not a card change');
renderJobs([{ ...active, progress_stage: 'Tagging' }]);
assert.notEqual(queueTab.children[0], first, 'a real change still swaps the card');
""")


def test_watched_panels_survive_a_rerender():
    run_node(r"""
eval(slice('        function liftOpenPanels(', '        async function loadWatchedPlaylists('));
class Panel extends El {}
const mk = (id, display) => { const p = new Panel({ id }); p.style.display = display; return p; };
let doc = new Map();
document.getElementById = id => doc.get(id) || null;
const list = {
    panels: [],
    querySelectorAll() { return this.panels; },
};
const missingOpen = mk('missing-1', 'block'), tracksShut = mk('tracks-1', 'none');
const singles = mk('artist-singles-start-9', 'block');
list.panels = [missingOpen, tracksShut, singles];

const open = liftOpenPanels(list);
assert.deepEqual(open, [missingOpen, singles], 'only open panels are lifted');

// The re-render: fresh placeholders with the same ids, all closed.
const parent = new El();
const freshMissing = mk('missing-1', 'none'), freshTracks = mk('tracks-1', 'none'), freshSingles = mk('artist-singles-start-9', 'none');
for (const p of [freshMissing, freshTracks, freshSingles]) { p.parentNode = parent; parent.children.push(p); }
doc = new Map([[ 'missing-1', freshMissing ], [ 'tracks-1', freshTracks ], [ 'artist-singles-start-9', freshSingles ]]);

dropOpenPanelsBack(open);
assert.deepEqual(parent.children, [missingOpen, freshTracks, singles]);
assert.equal(missingOpen.style.display, 'block', 'the very same node, still open and loaded');
assert.equal(missingOpen.parentNode, parent);

// A card that no longer exists (playlist deleted) is simply dropped.
doc = new Map();
dropOpenPanelsBack([missingOpen]);
""")


# ---------------------------------------------------------------- server messages

def test_config_fetch_sends_the_session_token_without_using_apifetch():
    start = APP_JS.index("async function initApp()")
    block = APP_JS[start:start + 1500]
    assert "fetch(\n                    withRootPath('/api/config')" in block
    assert "Bearer ${sessionToken}" in block
    assert "apiFetch('/api/config')" not in APP_JS


def test_login_form_shows_the_lockout_detail_from_a_raw_fetch():
    start = APP_JS.index("async function doLogin()")
    block = APP_JS[start:APP_JS.index("async function doLogout()")]
    assert "fetch(withRootPath('/api/auth/login')" in block, "login must bypass apiFetch's generic 429"
    assert "data.detail || 'Invalid username or password.'" in block


@pytest.mark.parametrize("status,body,expected,is_error", [
    (200, {"deleted": [], "trashed": False, "message": "The file MusicGrabber downloaded is no longer there, so nothing was moved"},
     "The file MusicGrabber downloaded is no longer there, so nothing was moved", False),
    (200, {"deleted": [], "trashed": False}, "File was already missing, marked as deleted", False),
    (409, {"detail": "That file is no longer somewhere MusicGrabber can safely delete from, so it has been left alone"},
     "That file is no longer somewhere MusicGrabber can safely delete from, so it has been left alone", True),
    (500, {"detail": "Could not move the file to the Trash, so it has been left where it is"},
     "Could not move the file to the Trash, so it has been left where it is", True),
])
def test_delete_job_file_shows_the_servers_own_words(status, body, expected, is_error):
    run_node(r"""
const [status, bodyJson, expected, isError] = process.argv.slice(1);
const toasts = [];
const showToast = (m, err) => toasts.push([m, !!err]);
global.confirm = () => true;
const loadJobs = () => {}, loadTrash = () => {};
const apiFetch = async () => ({ ok: Number(status) < 400, status: Number(status), json: async () => JSON.parse(bodyJson) });
eval(slice('        async function deleteJobFile(', '        // ====').replace('async function deleteJobFile', 'globalThis.deleteJobFile = async function'));
(async () => {
    await globalThis.deleteJobFile('j1', 'Artist - Title');
    assert.deepEqual(toasts, [[expected, isError === 'true']]);
})().catch(e => { console.error(e); process.exitCode = 1; });
""", str(status), __import__("json").dumps(body), expected, str(is_error).lower())


def test_restore_conflict_shows_the_detail():
    detail = "Not restored: song.flac already exists in your library."
    run_node(r"""
const [detail] = process.argv.slice(1);
const toasts = [];
const showToast = (m, err) => toasts.push([m, !!err]);
const loadTrash = () => {};
const apiFetch = async () => ({ ok: false, status: 409, json: async () => ({ detail }) });
eval(slice('        async function restoreTrashFile(', '        async function deleteTrashFile(').replace('async function restoreTrashFile', 'globalThis.restoreTrashFile = async function'));
(async () => {
    await globalThis.restoreTrashFile('x/y.flac');
    assert.deepEqual(toasts, [[detail, true]]);
})().catch(e => { console.error(e); process.exitCode = 1; });
""", detail)
