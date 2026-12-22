"""The library health scan: one pass, one report, and a careful hand with empty files.

The provenance report used to open every file in the library itself. It is now
built from the library index, which has already read them, so these tests run
the real index over a real folder and count how often anything is opened. The
empty-file tidy is the only part of the scan that moves anything, and most of
what follows is about the many ways it declines to.
"""

import contextlib
import os
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from library import audio_provenance as audit
from library import health, library_index

_AUDIT_SCHEMA = """
CREATE TABLE audio_audit_runs (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL DEFAULT '', music_root TEXT NOT NULL,
    criteria_version TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'running',
    is_current INTEGER NOT NULL DEFAULT 0, total_files INTEGER NOT NULL DEFAULT 0,
    scanned_files INTEGER NOT NULL DEFAULT 0, classified_files INTEGER NOT NULL DEFAULT 0,
    unreadable_files INTEGER NOT NULL DEFAULT 0, excluded_paths INTEGER NOT NULL DEFAULT 0,
    started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, completed_at TIMESTAMP, error TEXT,
    empty_note TEXT
);
CREATE TABLE audio_audit_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
    user_id TEXT NOT NULL DEFAULT '', path TEXT NOT NULL, filename TEXT NOT NULL,
    file_size INTEGER, mtime REAL, container TEXT, codec TEXT, bitrate_kbps INTEGER,
    duration REAL, sample_rate_hz INTEGER, bits_per_sample INTEGER, channels INTEGER,
    source TEXT, source_quality TEXT, source_codec TEXT, source_bitrate_kbps INTEGER,
    file_id TEXT, artist TEXT, title TEXT, stored_quality TEXT NOT NULL,
    effective_quality TEXT NOT NULL, effective_tier INTEGER, classification TEXT NOT NULL,
    classification_label TEXT NOT NULL, evidence_json TEXT NOT NULL DEFAULT '[]',
    caveats_json TEXT NOT NULL DEFAULT '[]', read_error TEXT,
    lossless_check TEXT, lossless_check_label TEXT, lossless_check_detail TEXT,
    UNIQUE(run_id, path)
);
"""

A_WHILE_AGO = time.time() - 3 * 86400


@pytest.fixture
def audit_db(tmp_path, monkeypatch):
    db_path = tmp_path / "audit.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(_AUDIT_SCHEMA)

    @contextlib.contextmanager
    def connection():
        test_conn = sqlite3.connect(db_path)
        try:
            yield test_conn
            if test_conn.in_transaction:
                test_conn.rollback()
        finally:
            test_conn.close()

    monkeypatch.setattr(audit, "db_conn", connection)
    monkeypatch.setattr(health, "db_conn", connection)
    return db_path


def _probe(path):
    """Stands in for mutagen: nothing in an empty file, a verdict from the name otherwise."""
    if path.stat().st_size == 0:
        return None
    origin = "mp3" if "transcode" in path.name else "flac"
    return {"codec": "flac", "bitrate_kbps": 900, "duration": 180.0, "source": "test",
            "source_quality": None, "source_codec": origin, "source_bitrate_kbps": 128 if origin == "mp3" else 0,
            "file_id": None, "artist": "Artist", "title": path.stem, "album": None}


@pytest.fixture
def library(tmp_path, monkeypatch, audit_db):
    """A real folder, a real index over it, a pretend bin, and no upgrades."""
    root = tmp_path / "music"
    root.mkdir()
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    library_index.reset_for_tests()

    opened = []

    def probe(path):
        opened.append(path.name)
        return _probe(path)

    monkeypatch.setattr(library_index, "probe_file", probe)

    settings = {"music_dir": str(root)}
    monkeypatch.setattr(health, "get_setting", lambda key, default="", user_id=None: settings.get(key, default))
    monkeypatch.setattr(health, "get_trash_dir", lambda user_id=None: tmp_path / "trash")
    monkeypatch.setattr(health.upgrades, "scan_user_library", lambda user_id=None: {"eligible": 0, "below_target": 0})
    # The lossless check is off unless a test says otherwise, and never runs the real engine.
    monkeypatch.setattr(health.lossless_check, "enabled", lambda: False)

    binned = []

    def fake_bin(path, user_id=None):
        dest = tmp_path / "trash" / path.name
        dest.parent.mkdir(exist_ok=True)
        os.replace(path, dest)
        binned.append(path.name)
        return dest

    monkeypatch.setattr(health, "move_to_trash", fake_bin)

    def add(rel, data=b"audio", age=A_WHILE_AGO):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (age, age))
        return path

    yield SimpleNamespace(root=root, settings=settings, opened=opened, binned=binned, add=add)
    library_index.reset_for_tests()


def _scan(user_id=None):
    run_id = audit.claim_scan(user_id, "test")
    assert run_id
    return health.run_health_scan(user_id, run_id)


def _rows(audit_db, classification):
    with sqlite3.connect(audit_db) as conn:
        return conn.execute(
            "SELECT path, evidence_json FROM audio_audit_files f JOIN audio_audit_runs r ON r.id=f.run_id "
            "WHERE r.is_current=1 AND f.classification=? ORDER BY path",
            (classification,),
        ).fetchall()


# =============================================================================
# The report
# =============================================================================

def test_the_report_comes_from_the_index_and_nothing_is_opened_twice(library):
    library.add("Albums/A/recorded.flac")
    library.add("Singles/transcode.flac")

    status = _scan()
    assert status["current"]["total_files"] == 2
    assert status["summary"]["counts"]["recorded_lossless"] == 1
    assert status["summary"]["counts"]["known_lossy_transcode"] == 1
    assert sorted(library.opened) == ["recorded.flac", "transcode.flac"]

    # The old audit opened every file again on every run. Now a second scan of
    # an unchanged library opens nothing at all.
    library.opened.clear()
    status = _scan()
    assert library.opened == []
    assert status["summary"]["total"] == 2


def test_the_old_report_stays_current_until_the_new_one_is_finished(library, audit_db, monkeypatch):
    library.add("one.flac")
    library.add("two.flac")
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "INSERT INTO audio_audit_runs (id,user_id,music_root,criteria_version,status,is_current) "
            "VALUES ('old','','/old','1','completed',1)"
        )

    seen_current = []
    real_classify = audit.classify_indexed

    def watching(row, outcome=None):
        with sqlite3.connect(audit_db) as conn:
            seen_current.append(conn.execute("SELECT id FROM audio_audit_runs WHERE is_current=1").fetchone()[0])
        return real_classify(row, outcome)

    monkeypatch.setattr(audit, "classify_indexed", watching)
    status = _scan()
    assert seen_current == ["old", "old"]
    assert status["current"]["id"] != "old"


def test_the_report_filters_still_work(library):
    library.add("recorded.flac")
    library.add("transcode.flac")
    _scan()

    transcodes = audit.get_audit_files(None, {"classification": "known_lossy_transcode"})
    assert transcodes["total"] == 1
    assert transcodes["items"][0]["path"] == "transcode.flac"
    assert transcodes["items"][0]["container"] == "flac"
    assert transcodes["items"][0]["evidence"]

    recorded = audit.get_audit_files(None, {"lossless_only": "recorded"})
    assert [item["path"] for item in recorded["items"]] == ["recorded.flac"]


def test_a_staging_folder_inside_the_library_is_not_the_library(library):
    library.add("Albums/Burial/Rival Dealer.flac")
    library.add("slskd-staging/half-done/Partial.flac")
    library.add("slskd-staging/half-done/Not started yet.flac", data=b"")
    library.settings["slskd_downloads_path"] = str(library.root / "slskd-staging")

    status = _scan()
    assert status["current"]["total_files"] == 1
    assert status["current"]["excluded_paths"] == 1
    assert library.binned == []


def test_a_failed_upgrade_ranking_still_publishes_the_report(library, monkeypatch):
    library.add("one.flac")

    def broken(user_id=None):
        raise RuntimeError("the candidates table has gone for a walk")

    monkeypatch.setattr(health.upgrades, "scan_user_library", broken)
    assert _scan()["current"]["total_files"] == 1


def test_a_missing_library_fails_without_replacing_the_report(library, audit_db):
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "INSERT INTO audio_audit_runs (id,user_id,music_root,criteria_version,status,is_current) "
            "VALUES ('trusted','','/old','1','completed',1)"
        )
    library.settings["music_dir"] = str(library.root.parent / "missing")

    status = _scan()
    assert status["current"]["id"] == "trusted"
    assert "not available" in status["last_failed"]["error"]


def test_a_library_that_lost_most_of_its_files_touches_nothing(library):
    for n in range(10):
        library.add(f"track{n}.flac")
    library.add("empty.flac", data=b"")
    first = _scan()["current"]["id"]

    # A share half-mounted: most of the library has vanished, the empty file has not.
    for n in range(9):
        (library.root / f"track{n}.flac").unlink()
    library.binned.clear()

    status = _scan()
    assert status["current"]["id"] == first
    assert "far smaller" in status["last_failed"]["error"]
    assert library.binned == []


def test_an_interrupted_scan_is_recovered_as_a_failure(audit_db):
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "INSERT INTO audio_audit_runs (id,user_id,music_root,criteria_version,status) "
            "VALUES ('interrupted','','/music','1','running')"
        )
    audit.release_scan(None)
    status = audit.get_audit_status(None)
    assert status["running"] is None
    assert status["last_failed"]["id"] == "interrupted"
    assert "interrupted" in status["last_failed"]["error"].lower()


def test_only_one_scan_per_user_at_a_time(audit_db):
    first = audit.claim_scan("alice", "/music")
    try:
        assert first
        assert audit.claim_scan("alice", "/music") is None
        assert audit.claim_scan("bob", "/music")
    finally:
        audit.release_scan("alice")
        audit.release_scan("bob")


# =============================================================================
# Empty files
# =============================================================================

def test_a_few_old_empty_files_go_to_trash_and_the_report_says_so(library, audit_db, monkeypatch):
    monkeypatch.setattr(health, "EMPTY_FILE_MAX_SHARE", 0.5)
    for n in range(4):
        library.add(f"track{n}.flac")
    library.add("Singles/Paramore - miracle.m4a", data=b"")
    library.add("Albums/X/never-finished.flac", data=b"")

    status = _scan()
    assert sorted(library.binned) == ["Paramore - miracle.m4a", "never-finished.flac"]
    assert not (library.root / "Singles" / "Paramore - miracle.m4a").exists()
    assert status["current"]["empty_note"] == "2 empty files moved to the bin."
    assert status["summary"]["counts"]["empty"] == 2
    assert all("Moved to the bin" in evidence for _path, evidence in _rows(audit_db, "empty"))


def test_more_empty_files_than_the_limit_moves_none(library, audit_db, monkeypatch):
    monkeypatch.setattr(health, "EMPTY_FILE_MAX_SHARE", 0.9)
    monkeypatch.setattr(health, "EMPTY_FILE_LIMIT", 2)
    library.add("real.flac")
    for n in range(3):
        library.add(f"empty{n}.flac", data=b"")

    status = _scan()
    assert library.binned == []
    assert "Nothing was moved" in status["current"]["empty_note"]
    assert all("Left in place" in evidence for _path, evidence in _rows(audit_db, "empty"))


def test_empty_files_making_up_a_percent_of_the_library_move_none(library):
    # The real limits: one empty file in ten is 10%, which is a mount problem
    # until proven otherwise.
    for n in range(9):
        library.add(f"track{n}.flac")
    library.add("empty.flac", data=b"")

    status = _scan()
    assert library.binned == []
    assert "under 1% of the library" in status["current"]["empty_note"]


def test_a_fresh_empty_file_is_left_to_finish_arriving(library, audit_db, monkeypatch):
    monkeypatch.setattr(health, "EMPTY_FILE_MAX_SHARE", 0.9)
    library.add("real.flac")
    library.add("arriving.flac", data=b"", age=time.time() - 60)

    status = _scan()
    assert library.binned == []
    assert status["current"]["empty_note"] == "1 empty file left in place (see Empty file below)."
    assert "may still be arriving" in _rows(audit_db, "empty")[0][1]


def test_a_file_that_filled_up_since_the_index_looked_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "EMPTY_FILE_MAX_SHARE", 0.9)
    monkeypatch.setattr(health, "move_to_trash", lambda *a, **k: pytest.fail("binned a file with music in it"))
    (tmp_path / "late.flac").write_bytes(b"it got there in the end")
    os.utime(tmp_path / "late.flac", (A_WHILE_AGO, A_WHILE_AGO))
    rows = [{"relative_path": "late.flac", "size_bytes": 0}, {"relative_path": "x.flac", "size_bytes": 5}]

    note, outcomes = health.tidy_empty_files(None, tmp_path, rows)
    assert outcomes == {"late.flac": "Left in place: it is not empty any more"}
    assert note == "1 empty file left in place (see Empty file below)."


def test_no_empty_files_no_note(tmp_path):
    assert health.tidy_empty_files(None, tmp_path, [{"relative_path": "a.flac", "size_bytes": 9}]) == (None, {})


# =============================================================================
# The schedule
# =============================================================================

def test_the_schedule_skips_anyone_scanned_recently(audit_db, monkeypatch):
    with sqlite3.connect(audit_db) as conn:
        conn.execute(
            "INSERT INTO audio_audit_runs (id,user_id,music_root,criteria_version,status,is_current,completed_at) "
            "VALUES ('fresh','alice','/music','2','completed',1,CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO audio_audit_runs (id,user_id,music_root,criteria_version,status,is_current,completed_at) "
            "VALUES ('stale','bob','/music','2','completed',1,datetime('now','-2 days'))"
        )
    ran = []

    def fake_run(user_id, run_id):
        ran.append(user_id)
        audit.release_scan(user_id)

    monkeypatch.setattr(health, "_eligible_user_ids", lambda: ["alice", "bob", "carol"])
    monkeypatch.setattr(health, "get_setting", lambda key, default="", user_id=None: "/music" if key == "music_dir" else default)
    monkeypatch.setattr(health, "get_setting_int", lambda key, default=0, user_id=None: 24)
    monkeypatch.setattr(health, "run_health_scan", fake_run)

    assert health.run_due_health_scans() == 2
    assert ran == ["bob", "carol"]


# =============================================================================
# The lossless check in the report
# =============================================================================

def _index_row(root, rel):
    with library_index.index_conn() as conn:
        return conn.execute(
            "SELECT size_bytes, mtime_ns FROM library_files WHERE root_path=? AND relative_path=?",
            (str(root), rel),
        ).fetchone()


def test_lossless_verdicts_go_into_the_report_and_filter(library):
    from library import lossless_check
    library.add("recorded.flac")
    library.add("transcode.flac")
    _scan()  # builds the index, so there is a file for a verdict to fit
    size, mtime_ns = _index_row(library.root, "transcode.flac")
    lossless_check.record(library.root, "transcode.flac", size, mtime_ns,
                          {"verdict": "transcode", "score": 0.0, "codec": "mp3", "detail": "MP3 lattice"})

    status = _scan()
    assert status["summary"]["lossless_checks"] == {"transcode": 1, "unchecked": 1}
    caught = audit.get_audit_files(None, {"lossless_check": "transcode"})
    assert [item["path"] for item in caught["items"]] == ["transcode.flac"]
    assert caught["items"][0]["lossless_check_label"] == "Probable MP3 transcode"
    assert caught["items"][0]["lossless_check_detail"] == "MP3 lattice"
    # The verdict sits beside the classification; it never replaces it.
    assert caught["items"][0]["classification"] == "known_lossy_transcode"
    unchecked = audit.get_audit_files(None, {"lossless_check": "unchecked"})
    assert [item["path"] for item in unchecked["items"]] == ["recorded.flac"]


def test_a_verdict_that_arrives_later_is_written_into_the_current_report(library):
    library.add("recorded.flac")
    _scan()

    # _scan claims its run with "test" as the library root.
    audit.note_lossless_check("test", "recorded.flac", "genuine", "Genuine lossless", "No lossy marks")
    item = audit.get_audit_files(None, {"lossless_check": "genuine"})["items"][0]
    assert item["path"] == "recorded.flac"
    assert item["lossless_check_label"] == "Genuine lossless"
    # Another library's verdict on a file of the same name touches nothing here.
    audit.note_lossless_check("/elsewhere", "recorded.flac", "transcode", "Probable lossy transcode", None)
    assert audit.get_audit_files(None, {"lossless_check": "transcode"})["total"] == 0


def test_a_verdict_for_a_file_that_has_since_changed_no_longer_counts(library):
    from library import lossless_check
    path = library.add("song.flac")
    _scan()
    size, mtime_ns = _index_row(library.root, "song.flac")
    lossless_check.record(library.root, "song.flac", size, mtime_ns,
                          {"verdict": "transcode", "score": 0.0, "codec": "mp3", "detail": ""})
    assert lossless_check.transcodes(library.root) == {"song.flac": "mp3"}

    path.write_bytes(b"a better copy, now")
    _scan()
    assert lossless_check.current(library.root) == {}
    assert [rel for rel, _size, _mtime in lossless_check.pending(library.root)] == ["song.flac"]
