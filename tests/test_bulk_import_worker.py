"""The bulk import worker, driven in-process.

Most of the worker is exercised through the running app; these are the parts
that matter and are awkward to provoke there: an Atmos import for an album with
no Atmos release, and the small safety nets that keep a database or source
hiccup from taking the whole import down.
"""

import json
import os
import queue
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db
from ingest import bulk_import
from sources.base import Source


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "worker.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()


def _import(tmp_path, titles, **columns):
    columns = {"status": "pending", "total_tracks": len(titles), **columns}
    names = ", ".join(["id", *columns])
    marks = ", ".join("?" * (len(columns) + 1))
    with db.db_conn() as conn:
        conn.execute(f"INSERT INTO bulk_imports ({names}) VALUES ({marks})", ("imp", *columns.values()))
        for line, title in enumerate(titles, 1):
            conn.execute("INSERT INTO bulk_import_tracks (import_id, line_num, artist, song, status) "
                         "VALUES ('imp', ?, 'R.E.M.', ?, 'pending')", (line, title))
        conn.commit()


def _state():
    with db.db_conn() as conn:
        imp = conn.execute("SELECT status, searched, failed, error FROM bulk_imports WHERE id = 'imp'").fetchone()
        tracks = conn.execute("SELECT song, status, error FROM bulk_import_tracks WHERE import_id = 'imp' ORDER BY line_num").fetchall()
    return dict(zip(("status", "searched", "failed", "error"), imp)), [tuple(t) for t in tracks]


def test_an_atmos_import_with_no_atmos_release_fails_every_track_without_searching(fresh_db, tmp_path, monkeypatch):
    """Searching track by track would only bring back the stereo songs."""
    _import(tmp_path, ["Drive", "Try Not to Breathe"], atmos=1, override_dir=str(tmp_path), album_release_mbid="mbid-1")
    monkeypatch.setattr(bulk_import, "_resolve_album_up_front", lambda *a, **k: {})
    monkeypatch.setattr(bulk_import, "search_all_cached", lambda *a, **k: pytest.fail("searched track by track"))

    bulk_import.process_bulk_import_worker("imp")

    imp, tracks = _state()
    assert tracks == [("Drive", "failed", "No Dolby Atmos version of this album on Usenet or torrents"),
                      ("Try Not to Breathe", "failed", "No Dolby Atmos version of this album on Usenet or torrents")]
    assert (imp["searched"], imp["failed"]) == (2, 2)
    assert imp["status"] not in ("pending", "processing")


def test_an_import_cancelled_before_it_starts_does_nothing_at_all(fresh_db, tmp_path, monkeypatch):
    _import(tmp_path, ["Drive"], cancel_requested=1)
    monkeypatch.setattr(bulk_import, "search_all_cached", lambda *a, **k: pytest.fail("searched"))

    bulk_import.process_bulk_import_worker("imp")

    imp, tracks = _state()
    assert imp["status"] == "cancelled" and "Cancelled" in imp["error"]
    assert tracks == [("Drive", "pending", None)]


def test_an_import_that_does_not_exist_is_ignored(fresh_db):
    bulk_import.process_bulk_import_worker("nobody")


# ---------------------------------------------------------------------------
# A source or a database having a bad moment is not the import's problem
# ---------------------------------------------------------------------------

def test_a_source_that_falls_over_reading_its_album_picks_nothing_and_the_search_carries_on(fresh_db, tmp_path, monkeypatch):
    _import(tmp_path, ["Tum Hi Ho"])
    (tmp_path / ".albuminfo").write_text(json.dumps({"source": "jiosaavn", "source_album_id": "1139549"}))
    monkeypatch.setattr(Source, "enabled", lambda self, user_id=None: True)

    def boom(album_id, titles):
        raise RuntimeError("JioSaavn is having a moment")
    monkeypatch.setattr(bulk_import, "_source_album_of", lambda override_dir: (SourceStub(boom), "1139549"))

    assert bulk_import._source_album_picks("imp", str(tmp_path), None) == {}


class SourceStub:
    id = "jiosaavn"
    label = "JioSaavn"

    def __init__(self, album_picks):
        self.album_picks = album_picks

    def enabled(self):
        return True


def test_an_import_with_no_source_album_picks_nothing(tmp_path):
    assert bulk_import._source_album_picks("imp", str(tmp_path), None) == {}


def test_the_album_details_fall_back_quietly_when_the_database_is_unreadable(monkeypatch, capsys):
    def broken():
        raise RuntimeError("database is locked")

    class Broken:
        def __enter__(self):
            broken()

        def __exit__(self, *exc):
            return False
    monkeypatch.setattr(bulk_import, "db_conn", lambda: Broken())

    assert bulk_import._album_artist_of("imp") == ""
    assert bulk_import._other_titles_of("imp", "Album") == ()
    assert bulk_import._album_title_of("imp", "Folder Name") == "Folder Name"
    assert "could not read" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The last resort: a track nothing else has, that Usenet has a single of
# ---------------------------------------------------------------------------

class _Pool:
    """A download pool that records what it was asked to do and does none of it."""

    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args, **kwargs):
        from concurrent.futures import Future
        self.submitted.append((fn.__name__, args, kwargs))
        future = Future()
        future.set_result(None)
        return future


@pytest.fixture
def nothing_else_has_it(fresh_db, tmp_path, monkeypatch):
    pool = _Pool()
    monkeypatch.setattr(bulk_import, "_get_download_pool", lambda: pool)
    monkeypatch.setattr(bulk_import, "search_all_cached", lambda *a, **k: ([], {}))
    monkeypatch.setattr(bulk_import, "BULK_IMPORT_SEARCH_ATTEMPTS", 1)
    monkeypatch.setattr(bulk_import, "BULK_IMPORT_SEARCH_DELAY", 0)
    return pool


def _job_rows():
    with db.db_conn() as conn:
        return conn.execute("SELECT source, title, artist FROM jobs").fetchall()


def test_a_track_no_search_finds_is_fetched_from_a_usenet_single(nothing_else_has_it, tmp_path, monkeypatch):
    _import(tmp_path, ["Radio Free Europe"])
    release = {"title": "R.E.M.-Radio_Free_Europe-CDS-FLAC-1981-X"}
    asked = []
    monkeypatch.setattr(bulk_import, "_singles_for", lambda artist, song, allowed: (asked.append((artist, song)) or {"prowlarr": [release]}))

    bulk_import.process_bulk_import_worker("imp")

    assert asked == [("R.E.M.", "Radio Free Europe")]
    assert [tuple(row) for row in _job_rows()] == [("prowlarr", "Radio Free Europe", "R.E.M.")]
    (name, args, _kwargs), = nothing_else_has_it.submitted
    assert name == "process_acquisition_cycle"
    assert args[1] is None, "no pinned search result: the cycle goes and finds the single itself"
    imp, tracks = _state()
    assert imp["searched"] == 1 and tracks[0][1] != "pending"


def test_a_track_nobody_has_fails_with_the_reason_and_nothing_is_queued(nothing_else_has_it, tmp_path, monkeypatch):
    _import(tmp_path, ["Radio Free Europe"])
    monkeypatch.setattr(bulk_import, "_singles_for", lambda artist, song, allowed: {})

    bulk_import.process_bulk_import_worker("imp")

    imp, tracks = _state()
    assert tracks == [("Radio Free Europe", "failed", "No results found")]
    assert (imp["searched"], imp["failed"]) == (1, 1)
    assert nothing_else_has_it.submitted == [] and _job_rows() == []


# ---------------------------------------------------------------------------
# Albums as individual tracks (GitLab #105): each album track asks the library
# ---------------------------------------------------------------------------

def _albums_as_tracks(monkeypatch, on=True):
    monkeypatch.setattr(bulk_import, "get_setting_bool",
                        lambda name, default=False, user_id=None: on if name == "album_tracks_from_library" else default)
    monkeypatch.setattr(bulk_import, "_resolve_album_up_front", lambda *a, **k: {})


def test_an_album_track_already_in_the_library_is_skipped_before_any_search(nothing_else_has_it, tmp_path, monkeypatch):
    """Whatever the whole-album sources brought, a song the library already has
    is not searched for, downloaded, or filed a second time."""
    _import(tmp_path, ["Drive", "Nightswimming"], override_dir=str(tmp_path / "Albums"), album_release_mbid="mbid-1")
    _albums_as_tracks(monkeypatch)
    owned = tmp_path / "Music" / "R.E.M." / "Drive.flac"
    monkeypatch.setattr(bulk_import, "check_duplicate",
                        lambda artist, title, user_id=None: owned if title == "Drive" else None)
    searched = []
    monkeypatch.setattr(bulk_import, "search_all_cached",
                        lambda query, *a, **k: (searched.append(query), ([], {}))[1])

    bulk_import.process_bulk_import_worker("imp")

    imp, tracks = _state()
    assert tracks[0] == ("Drive", "skipped", f"Already in your library: found at {owned}")
    assert tracks[1][:2] == ("Nightswimming", "failed")
    assert searched and all("Drive" not in q for q in searched)
    with db.db_conn() as conn:
        assert conn.execute("SELECT skipped FROM bulk_imports WHERE id = 'imp'").fetchone()[0] == 1
    assert imp["searched"] == 2


def test_with_the_setting_off_album_tracks_never_ask_the_library(nothing_else_has_it, tmp_path, monkeypatch):
    _import(tmp_path, ["Drive"], override_dir=str(tmp_path / "Albums"), album_release_mbid="mbid-1")
    _albums_as_tracks(monkeypatch, on=False)
    monkeypatch.setattr(bulk_import, "check_duplicate", lambda *a, **k: pytest.fail("asked the library"))

    bulk_import.process_bulk_import_worker("imp")

    assert _state()[1][0][:2] == ("Drive", "failed")


def test_an_atmos_album_never_takes_a_stereo_song_for_its_own(fresh_db, tmp_path, monkeypatch):
    _import(tmp_path, ["Drive"], atmos=1, override_dir=str(tmp_path), album_release_mbid="mbid-1")
    _albums_as_tracks(monkeypatch)
    monkeypatch.setattr(bulk_import, "check_duplicate", lambda *a, **k: pytest.fail("asked the library for Atmos"))

    bulk_import.process_bulk_import_worker("imp")

    assert _state()[1][0][:2] == ("Drive", "failed")


def test_a_plain_bulk_import_is_not_an_album_and_is_left_alone(nothing_else_has_it, tmp_path, monkeypatch):
    """Ordinary imports already get the singles check inside the download job."""
    _import(tmp_path, ["Drive"])
    _albums_as_tracks(monkeypatch)
    monkeypatch.setattr(bulk_import, "check_duplicate", lambda *a, **k: pytest.fail("asked the library"))

    bulk_import.process_bulk_import_worker("imp")

    assert _state()[1][0][:2] == ("Drive", "failed")
