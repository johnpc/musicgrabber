"""Three tracks called "Interlude" are three tracks, not one track and two ghosts."""

import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mutagen
from core import db
from downloads import naming, name_templates
from ingest import albums

RELEASE = "11111111-2222-3333-4444-555555555555"

TAGS: dict[str, int] = {}

SINGLE_DISC = [
    {"position": "1", "title": "Intro", "disc_number": 1, "disc_total": 1, "track_total": 5},
    {"position": "2", "title": "Interlude", "disc_number": 1, "disc_total": 1, "track_total": 5},
    {"position": "3", "title": "Song", "disc_number": 1, "disc_total": 1, "track_total": 5},
    {"position": "4", "title": "interlude", "disc_number": 1, "disc_total": 1, "track_total": 5},
    {"position": "5", "title": "Interlude", "disc_number": 1, "disc_total": 1, "track_total": 5},
]


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch):
    monkeypatch.setattr(naming, "_RELEASE_TITLE_COUNTS", {})
    monkeypatch.setattr(naming, "get_setting_bool", lambda name, default=False, user_id=None: name == "organise_by_artist")
    # Nobody gets to phone MusicBrainz from a unit test.
    monkeypatch.setattr(naming, "fetch_album_release", lambda mbid: (_ for _ in ()).throw(OSError("offline")))


def _context(track, **extra):
    return {
        "release_mbid": RELEASE, "track_artist": "Artist", "track_title": track["title"],
        "track_number": int(track["position"]), "track_total": track["track_total"],
        "disc_number": track["disc_number"], "disc_total": track["disc_total"], **extra,
    }


def test_three_interludes_get_three_distinct_stems():
    naming.remember_release_tracks(RELEASE, SINGLE_DISC)
    stems = [naming._album_repair_output_stem(_context(t), "job", None) for t in SINGLE_DISC]
    # Case is no disguise, and the unique titles keep today's plain names (None = no override).
    assert stems == [None, "02 - Interlude", None, "04 - interlude", "05 - Interlude"]
    assert len({s.lower() for s in stems if s}) == 3


def test_flat_layout_puts_the_artist_in_front_of_the_number(monkeypatch):
    naming.remember_release_tracks(RELEASE, SINGLE_DISC)
    monkeypatch.setattr(naming, "get_setting_bool", lambda name, default=False, user_id=None: False)
    assert naming._album_repair_output_stem(_context(SINGLE_DISC[1]), "job", None) == "Artist - 02 - Interlude"


def test_unique_titles_keep_their_exact_old_names():
    unique = [dict(t, title=f"Song {t['position']}") for t in SINGLE_DISC]
    naming.remember_release_tracks(RELEASE, unique)
    assert all(naming._album_repair_output_stem(_context(t), "job", None) is None for t in unique)


def test_multi_disc_is_numbered_with_its_disc_as_before():
    tracks = [
        {"position": "1", "title": "Same Song", "disc_number": 1, "disc_total": 2, "track_total": 2},
        {"position": "1", "title": "Same Song", "disc_number": 2, "disc_total": 2, "track_total": 2},
        {"position": "2", "title": "Different", "disc_number": 2, "disc_total": 2, "track_total": 2},
    ]
    naming.remember_release_tracks(RELEASE, tracks)
    assert [naming._album_repair_output_stem(_context(t), "job", None) for t in tracks] == [
        "01-01 - Same Song", "02-01 - Same Song", "02-02 - Different",
    ]


def test_an_unknown_release_is_treated_as_unique_not_as_an_error():
    # The fixture's fetch raises: MusicBrainz is "down". Old behaviour, no crash.
    context = {"release_mbid": "nope", "track_title": "Interlude", "track_number": 2}
    assert naming.album_title_unique(context) is True
    assert naming._album_repair_output_stem(context, "job", None) is None
    assert naming.album_lock_title(context, "Interlude") == "Interlude"


def test_a_missing_track_artist_does_not_stop_a_manual_add_being_numbered():
    naming.remember_release_tracks(RELEASE, SINGLE_DISC)
    # What "Add to album..." builds from the jobs columns: no artist, no disc.
    context = {"release_mbid": RELEASE, "track_title": "Interlude", "track_number": 2, "track_total": 5}
    assert naming._album_repair_output_stem(context, "job", None) == "02 - Interlude"


def test_a_dotty_artist_falls_back_after_sanitising(monkeypatch):
    monkeypatch.setattr(naming, "get_setting_bool", lambda name, default=False, user_id=None: False)
    monkeypatch.setattr(albums, "get_setting_bool", lambda name, default=False, user_id=None: False)
    # The album filename comes from the albums template, which the old flat
    # toggle still describes until someone sets one.
    monkeypatch.setattr(name_templates, "get_setting_bool", lambda name, default=False, user_id=None: False)
    monkeypatch.setattr(name_templates, "get_setting", lambda name, default=None, user_id=None: default)
    assert naming._output_stem("...", "Title", "fb") == "Unknown Artist - Title"
    assert naming._playlist_stem("..", "Title", "fb") == "Unknown Artist - Title"
    assert naming._numbered_output_stem("...", "Title", "fb", 3) == "Unknown Artist - 03 - Title"
    assert albums._album_track_stem("...", "Title") == "Unknown Artist - Title"


# ── What is on disk ──────────────────────────────────────────────────────


@pytest.fixture
def album_folder(monkeypatch, tmp_path):
    root = tmp_path / "Albums"
    folder = root / "Artist" / "Record"
    folder.mkdir(parents=True)
    monkeypatch.setattr(albums, "get_albums_dir", lambda user_id=None: root)
    monkeypatch.setattr(albums, "get_setting_bool", lambda name, default=False, user_id=None: name == "organise_by_artist")

    # The files are not audio. Their track tag is whatever the test says
    # (TAGS, by file name), else the number at the front of the name.
    TAGS.clear()

    def fake_tags(path, easy=False):
        name = Path(path).name
        if name in TAGS:
            return {"tracknumber": [str(TAGS[name])]}
        match = re.match(r"(\d+) - ", name)
        return {"tracknumber": [match.group(1)]} if match else None

    monkeypatch.setattr(mutagen, "File", fake_tags)
    return folder


def _statuses(tracks=SINGLE_DISC):
    status = albums.album_track_status("Artist", "Record", tracks)
    return {t["position"]: t["exists"] for t in status["tracks"]}


def test_every_interlude_counts_as_present_once_each_has_its_file(album_folder):
    for name in ("Intro", "02 - Interlude", "Song", "04 - interlude", "05 - Interlude"):
        (album_folder / f"{name}.flac").write_bytes(b"audio")
    assert _statuses() == {"1": True, "2": True, "3": True, "4": True, "5": True}


def test_one_interlude_on_disk_does_not_vouch_for_its_namesakes(album_folder):
    for name in ("Intro", "02 - Interlude", "Song"):
        (album_folder / f"{name}.flac").write_bytes(b"audio")
    assert _statuses() == {"1": True, "2": True, "3": True, "4": False, "5": False}


def test_a_lone_tagged_interlude_counts_only_for_the_track_it_is_tagged_as(album_folder):
    """A library from before the fix holds one Interlude, tagged as whichever landed last."""
    (album_folder / "5 - Interlude.flac").write_bytes(b"audio")
    assert _statuses() == {"1": False, "2": False, "3": False, "4": False, "5": True}


def test_find_existing_album_track_tells_namesakes_apart(album_folder):
    (album_folder / "02 - Interlude.flac").write_bytes(b"audio")
    naming.remember_release_tracks(RELEASE, SINGLE_DISC)

    def find(number):
        return albums.find_existing_album_track(
            "Artist", "Record", "Interlude", track_context=_context(SINGLE_DISC[number - 1]),
        )

    assert find(2) == album_folder / "02 - Interlude.flac"
    assert find(5) is None
    # Without a context it is the old title-only question, as it is for singles.
    assert albums.find_existing_album_track("Artist", "Record", "Interlude") is not None


# ── Locks ────────────────────────────────────────────────────────────────


@pytest.fixture
def lock_db(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("""
        CREATE TABLE album_track_locks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, release_mbid TEXT,
            album_name TEXT NOT NULL, album_artist TEXT NOT NULL,
            track_title TEXT NOT NULL COLLATE NOCASE,
            status TEXT NOT NULL DEFAULT 'pending', job_id TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, completed_at TIMESTAMP)
    """)
    conn.execute("CREATE UNIQUE INDEX idx_atl_release_track ON album_track_locks (release_mbid, track_title)")

    @contextmanager
    def fake_db_conn():
        yield conn

    monkeypatch.setattr(db, "db_conn", fake_db_conn)
    return conn


def test_repeated_titles_hold_separate_locks(lock_db):
    naming.remember_release_tracks(RELEASE, SINGLE_DISC)
    interludes = [t for t in SINGLE_DISC if t["title"].lower() == "interlude"]
    keys = [naming.album_lock_title(_context(t), t["title"]) for t in interludes]
    assert keys == ["Interlude #1.2", "interlude #1.4", "Interlude #1.5"]

    for t, key, job in zip(interludes, keys, ("a", "b", "c")):
        db.upsert_album_track_lock(RELEASE, "Record", "Artist", key, job)
    db.complete_album_track_lock(RELEASE, keys[0], "Record")

    assert [db.get_album_track_lock(RELEASE, k, "Record")["status"] for k in keys] == [
        "completed", "downloading", "downloading",
    ]
    assert [db.get_album_track_lock(RELEASE, k, "Record")["job_id"] for k in keys] == ["a", "b", "c"]


def test_unique_titles_keep_locking_under_their_own_name(lock_db):
    naming.remember_release_tracks(RELEASE, SINGLE_DISC)
    intro = SINGLE_DISC[0]
    key = naming.album_lock_title(_context(intro), "Intro")
    assert key == "Intro"
    # A lock row written by an earlier version is found by the new one.
    db.upsert_album_track_lock(RELEASE, "Record", "Artist", "Intro", "old")
    assert db.get_album_track_lock(RELEASE, key, "Record")["job_id"] == "old"


def test_the_job_and_the_queuer_arrive_at_the_same_lock(lock_db):
    """Bulk import builds its context from the row, the worker from the job; both must agree."""
    naming.remember_release_tracks(RELEASE, SINGLE_DISC)
    from_queuer = naming.album_lock_title(
        {"release_mbid": RELEASE, "track_title": "Interlude", "track_number": 5, "disc_number": None}, "Interlude",
    )
    from_job = naming.album_lock_title(
        {"release_mbid": RELEASE, "track_title": "Interlude", "track_number": 5, "disc_number": 1, "disc_total": 1},
        "Interlude",
    )
    assert from_queuer == from_job == "Interlude #1.5"


# ── Names that merely look alike ─────────────────────────────────────────

ACOUSTIC = [
    {"position": "1", "title": "Song", "disc_number": 1, "disc_total": 1, "track_total": 4},
    {"position": "2", "title": "Song (Acoustic)", "disc_number": 1, "disc_total": 1, "track_total": 4},
    {"position": "3", "title": "Interlude", "disc_number": 1, "disc_total": 1, "track_total": 4},
    {"position": "4", "title": "Interlude (Reprise)", "disc_number": 1, "disc_total": 1, "track_total": 4},
]


def test_lookalike_titles_keep_their_plain_names_and_plain_locks():
    naming.remember_release_tracks(RELEASE, ACOUSTIC)
    for t in ACOUSTIC:
        assert naming._album_repair_output_stem(_context(t), "job", None) is None
        assert naming.album_lock_title(_context(t), t["title"]) == t["title"]


def test_lookalike_titles_are_told_apart_on_disk_by_their_tags(album_folder):
    """Plain names, one release: the matcher sees "Song" twice, the track tag says which is which."""
    for name, number in (("Song.flac", 1), ("Song (Acoustic).flac", 2)):
        (album_folder / name).write_bytes(b"audio")
        TAGS[name] = number
    assert _statuses(ACOUSTIC) == {"1": True, "2": True, "3": False, "4": False}


def test_only_one_lookalike_on_disk_does_not_vouch_for_the_other(album_folder):
    (album_folder / "Song.flac").write_bytes(b"audio")
    TAGS["Song.flac"] = 1
    assert _statuses(ACOUSTIC) == {"1": True, "2": False, "3": False, "4": False}


def test_stems_collide_case_insensitively():
    assert naming.album_stem_key("Interlude") == naming.album_stem_key("INTERLUDE")
    assert naming.album_stem_key("Song") != naming.album_stem_key("Song (Acoustic)")
    # A title that sanitises away entirely still has a name to collide on.
    assert naming.album_stem_key("...") == naming.album_stem_key("Unknown Title")


# ── Adding a repeated title to an album by hand ──────────────────────────


def test_match_track_needs_a_position_to_choose_between_namesakes():
    from routes import albums as routes_albums

    match = routes_albums._match_album_track
    assert match(SINGLE_DISC, "Interlude") is None
    assert match(SINGLE_DISC, "Interlude", track_number=5)["position"] == "5"
    assert match(SINGLE_DISC, "interlude", track_number=4)["position"] == "4"
    assert match(SINGLE_DISC, "Interlude", track_number=3) is None
    assert match(SINGLE_DISC, "Intro")["position"] == "1"


def test_match_track_uses_the_disc_when_numbers_repeat_across_discs():
    from routes import albums as routes_albums

    two_discs = [
        {"position": "1", "title": "Same Song", "disc_number": 1, "disc_total": 2},
        {"position": "1", "title": "Same Song", "disc_number": 2, "disc_total": 2},
    ]
    assert routes_albums._match_album_track(two_discs, "Same Song", track_number=1) is None
    assert routes_albums._match_album_track(two_discs, "Same Song", 1, 2) is two_discs[1]


def test_match_track_route_reports_the_disc_and_explains_ambiguity(monkeypatch):
    from fastapi import HTTPException
    from routes import albums as routes_albums

    monkeypatch.setattr(routes_albums, "fetch_album_tracks", lambda mbid: SINGLE_DISC)
    body = {"title": "Interlude"}
    with pytest.raises(HTTPException) as err:
        routes_albums.albums_match_track(RELEASE, dict(body))
    assert err.value.status_code == 422 and "more than once" in err.value.detail

    result = routes_albums.albums_match_track(RELEASE, dict(body, track_number=5))
    assert (result["track_number"], result["disc_number"], result["disc_total"]) == (5, 1, 1)
    assert routes_albums.albums_match_track(RELEASE, {"title": "Song"})["track_number"] == 3


def test_a_manual_add_on_a_double_disc_release_gets_its_disc_in_stem_and_lock():
    two_discs = [
        {"position": "1", "title": "Same Song", "disc_number": 1, "disc_total": 2, "track_total": 1},
        {"position": "1", "title": "Same Song", "disc_number": 2, "disc_total": 2, "track_total": 1},
    ]
    naming.remember_release_tracks(RELEASE, two_discs)
    # What the route stores for the job: the columns' context plus the disc.
    context = {
        "release_mbid": RELEASE, "track_title": "Same Song", "track_number": 1, "track_total": 1,
        "disc_number": 2, "disc_total": 2,
    }
    assert naming._album_repair_output_stem(context, "job", None) == "02-01 - Same Song"
    assert naming.album_lock_title(context, "Same Song") == "Same Song #2.1"
