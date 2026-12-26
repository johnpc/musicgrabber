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
    # An album track's lock asks the release whether its title repeats, and
    # "mbid-1" is no release MusicBrainz has heard of. An empty tracklist means
    # nothing repeats, as the failed lookup did, without leaving the building.
    from downloads import naming
    monkeypatch.setattr(naming, "fetch_album_release", lambda mbid: {"tracks": []})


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
    # The library has nothing, unless a test says otherwise (_library_has).
    monkeypatch.setattr(bulk_import, "find_owned_copy", lambda *a, **k: None)
    monkeypatch.setattr(bulk_import, "check_near_miss", lambda *a, **k: None)
    return pool


def _job_rows():
    with db.db_conn() as conn:
        return conn.execute("SELECT source, title, artist FROM jobs").fetchall()


@pytest.mark.parametrize("has_jiosaavn", [True, False])
@pytest.mark.parametrize("pinned_by", ["album", "isrc"])
def test_monochrome_flac_pins_outrank_jiosaavn(nothing_else_has_it, tmp_path, monkeypatch,
                                                  has_jiosaavn, pinned_by):
    _import(tmp_path, ["Drive"], override_dir=str(tmp_path), album_release_mbid="mbid-1")
    with db.db_conn() as conn:
        track_id = conn.execute("SELECT id FROM bulk_import_tracks").fetchone()[0]
        conn.execute("UPDATE bulk_import_tracks SET isrc='GBAYE9200070'")
        conn.commit()
    mono = {"source": "monochrome", "video_id": "mono_drive", "title": "Drive", "channel": "R.E.M.",
            "source_url": "monochrome://1?isrc=GBAYE9200070", "quality": "LOSSLESS", "relevance_score": 100}
    js = {**mono, "source": "jiosaavn", "video_id": "js_drive", "quality": "AAC 320kbps", "relevance_score": 170,
          "source_url": "https://aac.saavncdn.com/drive.mp4"}
    monkeypatch.setattr(bulk_import, "_resolve_album_up_front",
                        lambda *a, **kw: {track_id: mono} if pinned_by == "album" else {})
    monkeypatch.setattr(bulk_import.sources, "resolve_isrc", lambda *a, **kw: mono)
    monkeypatch.setattr(bulk_import, "search_all_cached", lambda *a, **kw: ([js] if has_jiosaavn else [], {}))

    bulk_import.process_bulk_import_worker("imp")

    assert [tuple(row) for row in _job_rows()] == [
        ("monochrome", "Drive", "R.E.M.")]
    (name, args, _kwargs), = nothing_else_has_it.submitted
    assert name == "process_acquisition_cycle"
    assert args[1]["source"] == ("monochrome")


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


def _broken(tmp_path, monkeypatch, **columns):
    """Broken's middle: a song, then two of its one-second "[silence]" tracks."""
    from downloads import naming
    titles = ["Gave Up", "[silence]", "[silence]"]
    tracks = [{"title": title} for title in titles]
    # Known up front, as queue_album_download leaves it, so no lock asks MusicBrainz.
    monkeypatch.setitem(naming._RELEASE_TITLE_COUNTS, "accfc6f5",
                        (naming.album_title_counts(tracks), naming.album_stem_counts(tracks)))
    _import(tmp_path, titles, override_dir=str(tmp_path / "Albums"), **columns)
    with db.db_conn() as conn:
        conn.execute("UPDATE bulk_import_tracks SET album_track_seconds = "
                     "CASE song WHEN '[silence]' THEN 1 ELSE 249 END")
        conn.commit()
    _albums_as_tracks(monkeypatch)
    monkeypatch.setattr(bulk_import, "_singles_for", lambda artist, song, allowed: {})
    searched = []
    monkeypatch.setattr(bulk_import, "search_all_cached",
                        lambda query, *a, **k: (searched.append(query), ([], {}))[1])
    return searched


def test_an_album_s_silences_are_made_and_never_searched_for_or_asked_of_the_library(
        nothing_else_has_it, tmp_path, monkeypatch):
    """A search would find somebody's "Silence", and the library would answer
    every one of Broken's 91 with whichever silence was made first."""
    searched = _broken(tmp_path, monkeypatch, album_release_mbid="accfc6f5")
    # What a Soulseek album folder offered for both silences on the live run:
    # somebody else's song, which must lose to the silence that is made.
    leaden = {"source": "soulseek", "video_id": "", "title": "A Leaden Silence", "channel": "sanya567xxx",
              "slskd_username": "sanya567xxx", "slskd_filename": "20. A Leaden Silence.flac"}
    with db.db_conn() as conn:
        ids = [row[0] for row in conn.execute("SELECT id FROM bulk_import_tracks WHERE song = '[silence]'")]
    monkeypatch.setattr(bulk_import, "_resolve_album_up_front", lambda *a, **k: dict.fromkeys(ids, leaden))
    monkeypatch.setattr(bulk_import, "check_duplicate", lambda artist, title, user_id=None: (
        tmp_path / "Albums" / "07 - [silence].flac" if title == "[silence]" else None))

    bulk_import.process_bulk_import_worker("imp")

    assert searched == ["R.E.M. - Gave Up"]
    made = [args[1] for name, args, _kw in nothing_else_has_it.submitted]
    assert [(c["source"], c["source_url"]) for c in made] == [("silence", "silence:1")] * 2
    assert sorted(tuple(row) for row in _job_rows()) == [("silence", "[silence]", "R.E.M.")] * 2


@pytest.mark.parametrize("columns", [{}, {"album_release_mbid": "accfc6f5", "atmos": 1}])
def test_silence_is_only_made_for_a_musicbrainz_release_in_stereo(nothing_else_has_it, tmp_path, monkeypatch,
                                                                 columns):
    """No release, no MusicBrainz title to trust; an Atmos album is Atmos or nothing."""
    searched = _broken(tmp_path, monkeypatch, **columns)
    monkeypatch.setattr(bulk_import, "check_duplicate", lambda *a, **k: None)

    bulk_import.process_bulk_import_worker("imp")

    assert nothing_else_has_it.submitted == []
    assert searched == ([] if columns.get("atmos") else
                        ["R.E.M. - Gave Up", "R.E.M. - [silence]", "R.E.M. - [silence]"])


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


# ---------------------------------------------------------------------------
# Every other import asks the library before it searches (GitLab #109)
# ---------------------------------------------------------------------------

def _library_has(monkeypatch, owned=None, near=None):
    owned, near = owned or {}, near or {}
    monkeypatch.setattr(bulk_import, "find_owned_copy",
                        lambda artist, title, user_id=None, **kw: owned.get(title))
    monkeypatch.setattr(bulk_import, "check_near_miss",
                        lambda artist, title, user_id=None: near.get(title))


def _with_targets():
    """Give each track the acquisition target an import would have given it."""
    from ingest.acquisition import ensure_acquisition_target
    with db.db_conn() as conn:
        rows = conn.execute("SELECT id, line_num, artist, song FROM bulk_import_tracks WHERE import_id = 'imp'").fetchall()
        for track_id, line, artist, song in rows:
            target = ensure_acquisition_target(
                owner_type="bulk_import", owner_key=f"imp:{line}", mode="automatic",
                artist=artist, title=song, user_id=None, conn=conn,
            )
            conn.execute("UPDATE bulk_import_tracks SET acquisition_target_id = ? WHERE id = ?", (target, track_id))
        conn.commit()


def test_a_track_the_library_has_is_skipped_before_any_search_and_never_queued(nothing_else_has_it, tmp_path, monkeypatch):
    _import(tmp_path, ["Drive", "Nightswimming"])
    owned = tmp_path / "Music" / "R.E.M." / "Drive.flac"
    _library_has(monkeypatch, owned={"Drive": owned})
    searched = []
    monkeypatch.setattr(bulk_import, "search_all_cached",
                        lambda query, *a, **k: (searched.append(query), ([], {}))[1])

    bulk_import.process_bulk_import_worker("imp")

    imp, tracks = _state()
    assert tracks[0] == ("Drive", "skipped", f"Already in your library: found at {owned}")
    assert tracks[1][:2] == ("Nightswimming", "failed")
    assert searched and all("Drive" not in q for q in searched)
    assert _job_rows() == [], "no Queue row for a track nobody needed to fetch"
    assert imp["searched"] == 2


def test_a_near_miss_becomes_an_unsure_job_holding_the_library_copy(nothing_else_has_it, tmp_path, monkeypatch):
    _import(tmp_path, ["Drive"], create_playlist=1)
    _with_targets()
    live = tmp_path / "Music" / "R.E.M." / "Drive (Live).flac"
    _library_has(monkeypatch, near={"Drive": {"path": live, "artist": "R.E.M.", "title": "Drive (Live)", "album": "Unplugged"}})
    monkeypatch.setattr(bulk_import, "search_all_cached", lambda *a, **k: pytest.fail("searched for an Unsure track"))

    bulk_import.process_bulk_import_worker("imp")

    with db.db_conn() as conn:
        job = conn.execute("SELECT id, status, title, artist, final_path, error, playlist_name FROM jobs").fetchone()
        track = conn.execute("SELECT status, job_id, acquisition_target_id FROM bulk_import_tracks").fetchone()
    assert job[1:5] == ("unsure", "Drive", "R.E.M.", str(live)), "Play plays the library's copy"
    assert job[5] == "Might already be in your library as R.E.M. - Drive (Live) (Unplugged)"
    assert job[6] == "imp", "an answer given later still lands in the import's playlist"
    assert track[:2] == ("unsure", job[0]) and track[2]
    assert nothing_else_has_it.submitted == []


def test_a_legacy_track_without_a_target_is_searched_rather_than_asked_about(nothing_else_has_it, tmp_path, monkeypatch):
    """Download it goes through the rescue machinery, which needs the target."""
    _import(tmp_path, ["Drive"])
    monkeypatch.setattr(bulk_import, "check_near_miss", lambda *a, **k: pytest.fail("asked about a track it could not rescue"))

    bulk_import.process_bulk_import_worker("imp")

    assert _state()[1][0][:2] == ("Drive", "failed")


def test_with_skip_dupes_off_nothing_asks_the_library(nothing_else_has_it, tmp_path, monkeypatch):
    _import(tmp_path, ["Drive"])
    monkeypatch.setattr(bulk_import, "get_setting_bool",
                        lambda name, default=False, user_id=None: False if name == "skip_dupes" else default)
    monkeypatch.setattr(bulk_import, "find_owned_copy", lambda *a, **k: pytest.fail("asked the library"))

    bulk_import.process_bulk_import_worker("imp")

    assert _state()[1][0][:2] == ("Drive", "failed")


def test_a_playlist_folder_import_wants_a_copy_its_m3u_can_list(nothing_else_has_it, tmp_path, monkeypatch):
    _import(tmp_path, ["Drive"], use_playlists_dir=1, playlist_name="Mix")
    asked = []
    monkeypatch.setattr(bulk_import, "find_owned_copy",
                        lambda artist, title, user_id=None, **kw: asked.append(kw["for_playlist"]))

    bulk_import.process_bulk_import_worker("imp")

    assert asked == [True]


def test_a_library_check_that_falls_over_leaves_every_track_to_be_searched(nothing_else_has_it, tmp_path, monkeypatch):
    _import(tmp_path, ["Drive"])
    def boom(*a, **k):
        raise RuntimeError("the NAS has gone for a lie down")
    monkeypatch.setattr(bulk_import, "find_owned_copy", boom)

    bulk_import.process_bulk_import_worker("imp")

    assert _state()[1][0][:2] == ("Drive", "failed"), "searched and failed, not stuck pending"


def test_a_watched_playlists_owned_track_is_marked_downloaded_where_it_lives(nothing_else_has_it, tmp_path, monkeypatch):
    with db.db_conn() as conn:
        conn.execute("INSERT INTO watched_playlists (id, url, name, platform, make_m3u) VALUES ('wp', 'https://example.test/wp', 'Mix', 'spotify', 1)")
        conn.execute("INSERT INTO watched_playlist_tracks (playlist_id, track_hash, artist, title) VALUES ('wp', ?, 'R.E.M.', 'Drive')",
                     (bulk_import.hash_track("R.E.M.", "Drive"),))
        conn.commit()
    _import(tmp_path, ["Drive"], watch_playlist_id="wp")
    owned = tmp_path / "Drive.flac"
    owned.write_bytes(b"audio")
    _library_has(monkeypatch, owned={"Drive": owned})
    rebuilt, tagged = [], []
    monkeypatch.setattr(bulk_import, "rebuild_watched_playlist_m3u", lambda *a, **k: rebuilt.append(a))
    monkeypatch.setattr(bulk_import, "_tag_track_comment", lambda *a, **k: tagged.append(a))

    bulk_import.process_bulk_import_worker("imp")

    with db.db_conn() as conn:
        downloaded_at, resolved = conn.execute("SELECT downloaded_at, resolved_path FROM watched_playlist_tracks").fetchone()
    assert downloaded_at and resolved == str(owned)
    assert tagged == [(owned, "R.E.M.", "Drive")]
    assert rebuilt == [("wp", "Mix")], "nothing may ever download, so the M3U is written now"


def test_a_playlist_length_rides_from_the_track_row_to_the_search_and_the_job(nothing_else_has_it, tmp_path, monkeypatch):
    """Search scores against it, and the job keeps it for the post-download check."""
    _import(tmp_path, ["Drive"])
    _with_targets()
    with db.db_conn() as conn:
        conn.execute("UPDATE bulk_import_tracks SET playlist_seconds = 270.4")
        conn.commit()
    mono = {"source": "monochrome", "video_id": "mono_drive", "title": "Drive", "channel": "R.E.M.",
            "source_url": "monochrome://1", "quality": "LOSSLESS", "duration": "4:30", "relevance_score": 100}
    asked = []
    monkeypatch.setattr(bulk_import, "search_all_cached",
                        lambda query, *a, **kw: (asked.append(kw.get("expected_duration_secs")), ([mono], {}))[1])

    bulk_import.process_bulk_import_worker("imp")

    assert asked and set(asked) == {270.4}
    with db.db_conn() as conn:
        jobs = conn.execute("SELECT source, playlist_duration_secs FROM jobs").fetchall()
    assert [tuple(row) for row in jobs] == [("monochrome", 270.4)]
