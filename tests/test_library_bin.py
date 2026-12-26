"""Binning songs from the library: one album at a time, to the bin, never a delete.

A throwaway music root, bin, database and library index; nothing here touches
Karl's real Zz Top, and no media server is rung.
"""

import queue
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import db, utils
from core.constants import MANAGE_BIN_MAX_TRACKS
from core.models import LibraryBinRequest
from library import library_bin, library_index
from routes import library as library_routes

ALBUM = "Albums/Artist One/First Album"
OTHER_ALBUM = "Albums/Artist One/Second Album"
ELSEWHERE = "Albums/Artist Two/First Album"
TRACKS = [f"{ALBUM}/0{n} - Song {n}.flac" for n in (1, 2, 3)]


def _probe(root):
    def probe(path):
        rel = Path(path).relative_to(root).parts
        album = rel[2] if len(rel) >= 4 else ""
        artist = rel[1] if len(rel) >= 3 else "Loose Artist"
        if rel[0] == "Singles":
            artist, album = rel[1], ""
        return {"artist": artist, "title": Path(path).stem, "album": album, "codec": "flac", "duration": 200}
    return probe


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = tmp_path / "music"
    bin_dir = tmp_path / "bin"
    root.mkdir()
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "app.db")
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(db._DB_POOL_SIZE))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    db.init_db()
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(library_index, "configured_roots", lambda: [str(root)])
    monkeypatch.setattr(library_index, "library_problem", lambda: None)
    library_index.reset_for_tests()

    music_dir = lambda key, default="", user_id=None: str(root) if key == "music_dir" else default
    monkeypatch.setattr(library_bin, "get_setting", music_dir)
    monkeypatch.setattr(utils, "get_setting", music_dir)
    monkeypatch.setattr(utils, "get_trash_dir", lambda user_id=None: bin_dir)

    rang = []
    for name in ("trigger_navidrome_scan", "trigger_jellyfin_scan", "trigger_plex_scan"):
        monkeypatch.setattr(library_bin, name, lambda user_id=None, _n=name: rang.append(_n))

    class Lib:
        pass

    lib = Lib()
    lib.root, lib.bin, lib.rang = root, bin_dir, rang

    def make(*rels):
        for rel in rels:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x:" + rel.encode())

    def scan():
        summary = library_index.reconcile(root, probe=_probe(root))
        assert not summary.get("error"), summary

    lib.make, lib.scan = make, scan
    yield lib
    library_index.reset_for_tests()


def account(role="admin", user_id=None):
    return Request({"type": "http", "state": {"user_id": user_id, "user": {"role": role}}})


def call(paths, watched=None, request=None):
    return library_routes.bin_library_tracks(LibraryBinRequest(paths=paths, watched=watched), request or account())


def refused(paths, watched=None, request=None):
    with pytest.raises(HTTPException) as failure:
        call(paths, watched, request)
    return failure.value


def binned_files(lib):
    return sorted(p.relative_to(lib.bin).as_posix() for p in lib.bin.rglob("*") if p.is_file())


def seed_watched_playlist(track_paths, *, make_m3u=0, downloaded=True, removed=False):
    """One watched playlist whose tracks were fetched by jobs landing at these absolute paths."""
    with db.db_conn() as conn:
        conn.execute(
            "INSERT INTO watched_playlists (id, url, name, platform, make_m3u, user_id) "
            "VALUES ('wp1', 'https://example.test/p', 'Road Trip', 'spotify', ?, NULL)", (make_m3u,),
        )
        for n, path in enumerate(track_paths, 1):
            conn.execute(
                "INSERT INTO jobs (id, artist, title, status, final_path) VALUES (?, 'A', 'T', 'completed', ?)",
                (f"job{n}", str(path)),
            )
            conn.execute(
                "INSERT INTO watched_playlist_tracks (playlist_id, track_hash, artist, title, downloaded_at, job_id, removed_at) "
                "VALUES ('wp1', ?, 'A', 'T', ?, ?, ?)",
                (f"hash{n}", "2026-01-01" if downloaded else None, f"job{n}", "2026-02-01" if removed else None),
            )
        conn.commit()


def track_row():
    with db.db_conn() as conn:
        return conn.execute(
            "SELECT track_hash, downloaded_at, ignored_at FROM watched_playlist_tracks ORDER BY track_hash"
        ).fetchall()


# ---------------------------------------------------------------------------
# The happy paths
# ---------------------------------------------------------------------------

def test_one_track_is_binned_and_the_rest_of_the_album_stays(lib):
    lib.make(*TRACKS, f"{ALBUM}/cover.jpg")
    lib.scan()

    result = call([TRACKS[0]])

    assert result == {"binned": [{"path": TRACKS[0]}], "swept": [], "failed": []}
    assert binned_files(lib) == [TRACKS[0]]
    assert not (lib.root / TRACKS[0]).exists()
    assert (lib.root / TRACKS[1]).exists() and (lib.root / f"{ALBUM}/cover.jpg").exists()
    assert lib.rang == ["trigger_navidrome_scan", "trigger_jellyfin_scan", "trigger_plex_scan"]


def test_whole_album_goes_with_its_cover_and_m3u_and_the_folder_vanishes(lib):
    lib.make(*TRACKS, f"{ALBUM}/cover.jpg", f"{ALBUM}/Album.m3u", f"{ALBUM}/Artwork/back.png")
    (lib.root / TRACKS[0]).with_suffix(".lrc").write_text("[00:00.00]hello")
    lib.make("Albums/Artist One/Keep Me/01.flac")
    lib.scan()

    result = call(TRACKS)

    assert [b["path"] for b in result["binned"]] == TRACKS
    assert sorted(result["swept"]) == sorted([f"{ALBUM}/Album.m3u", f"{ALBUM}/Artwork/back.png", f"{ALBUM}/cover.jpg"])
    assert result["failed"] == []
    assert not (lib.root / ALBUM).exists()
    # Restore can bring the lot back: the sidecar rode along with its track, the extras sit beside them.
    assert f"{ALBUM}/cover.jpg" in binned_files(lib) and TRACKS[0].replace(".flac", ".lrc") in binned_files(lib)
    # The artist's other album is none of its business.
    assert (lib.root / "Albums/Artist One/Keep Me/01.flac").exists()
    assert lib.rang == ["trigger_navidrome_scan", "trigger_jellyfin_scan", "trigger_plex_scan"]


def test_a_multi_disc_album_takes_its_parent_folder_too(lib):
    discs = [f"{ALBUM}/CD1/01 - A.flac", f"{ALBUM}/CD2/01 - B.flac"]
    lib.make(*discs, f"{ALBUM}/cover.jpg")
    lib.scan()

    result = call(discs)

    assert result["swept"] == [f"{ALBUM}/cover.jpg"]
    assert not (lib.root / ALBUM).exists()
    assert (lib.root / "Albums" / "Artist One").exists() is False  # nothing else lived there


def test_loose_tracks_of_one_artist_are_allowed(lib):
    loose = ["Singles/Solo Artist/One.flac", "Singles/Solo Artist/Two.flac"]
    lib.make(*loose, "Singles/Solo Artist/Three.flac")
    lib.scan()

    result = call(loose)

    assert [b["path"] for b in result["binned"]] == loose
    assert (lib.root / "Singles/Solo Artist/Three.flac").exists()


def test_a_depth_one_folder_is_never_swept(lib):
    lib.make("Singles/Only.flac", "Singles/notes.txt")
    lib.scan()

    result = call(["Singles/Only.flac"])

    assert result["binned"] == [{"path": "Singles/Only.flac"}] and result["swept"] == []
    assert (lib.root / "Singles/notes.txt").exists()


def test_audio_deeper_down_keeps_a_folder_from_being_swept(lib):
    lib.make(*TRACKS, f"{ALBUM}/cover.jpg", f"{ALBUM}/Bonus/Hidden.flac")
    lib.scan()

    result = call(TRACKS)

    assert result["swept"] == []
    assert (lib.root / f"{ALBUM}/cover.jpg").exists()


# ---------------------------------------------------------------------------
# Refusals: every one of them before the first file moves
# ---------------------------------------------------------------------------

def test_two_albums_are_refused_and_nothing_moves(lib):
    other = f"{OTHER_ALBUM}/01.flac"
    lib.make(*TRACKS, other)
    lib.scan()

    failure = refused([TRACKS[0], other])

    assert failure.status_code == 409 and failure.detail["reason"] == "mixed"
    assert failure.detail["message"]
    assert binned_files(lib) == [] and (lib.root / TRACKS[0]).exists()
    assert lib.rang == []


def test_album_names_are_compared_without_regard_to_case(lib):
    one, two = f"{ALBUM}/01.flac", "Albums/Artist One/FIRST ALBUM/02.flac"
    lib.make(one, two)
    lib.scan()

    assert len(call([one, two])["binned"]) == 2


def test_two_artists_are_refused(lib):
    other = f"{ELSEWHERE}/01.flac"
    lib.make(*TRACKS, other)
    lib.scan()

    failure = refused([TRACKS[0], other])

    assert failure.status_code == 409 and failure.detail["reason"] == "mixed"
    assert binned_files(lib) == []


def test_an_album_and_the_artists_loose_tracks_are_refused(lib):
    loose = "Singles/Artist One/Loose.flac"
    lib.make(*TRACKS, loose)
    lib.scan()

    assert refused([TRACKS[0], loose]).detail["reason"] == "mixed"


def test_a_path_the_index_does_not_hold_is_a_404_and_nothing_moves(lib):
    lib.make(*TRACKS)
    lib.scan()
    lib.make(f"{ALBUM}/04 - New.flac")  # on disk, not yet indexed

    failure = refused([TRACKS[0], f"{ALBUM}/04 - New.flac"])

    assert failure.status_code == 404
    assert binned_files(lib) == []


def test_an_indexed_file_that_has_gone_from_disk_is_a_404(lib):
    lib.make(*TRACKS)
    lib.scan()
    (lib.root / TRACKS[1]).unlink()

    assert refused([TRACKS[0], TRACKS[1]]).status_code == 404
    assert binned_files(lib) == []


def test_a_symlink_swapped_in_since_the_scan_is_a_404(lib, tmp_path):
    lib.make(*TRACKS)
    lib.scan()
    outside = tmp_path / "outside.flac"
    outside.write_bytes(b"not yours")
    (lib.root / TRACKS[0]).unlink()
    (lib.root / TRACKS[0]).symlink_to(outside)

    failure = refused([TRACKS[0]])

    assert failure.status_code == 404
    assert outside.read_bytes() == b"not yours" and binned_files(lib) == []


@pytest.mark.parametrize("paths", [
    [],
    ["../etc/passwd.flac"],
    ["Albums//x.flac"],
    ["/"],
    [TRACKS[0], TRACKS[0]],
    [f"x{n}.flac" for n in range(MANAGE_BIN_MAX_TRACKS + 1)],
])
def test_bad_lists_are_a_400(lib, paths):
    assert refused(paths).status_code == 400


def test_a_bad_watched_answer_is_a_400(lib):
    lib.make(*TRACKS)
    lib.scan()

    assert refused([TRACKS[0]], watched="delete").status_code == 400
    assert binned_files(lib) == []


def test_peons_get_nothing(lib):
    lib.make(*TRACKS)
    lib.scan()

    failure = refused([TRACKS[0]], request=account("peon", "listener"))

    assert failure.status_code == 403
    assert binned_files(lib) == []


# ---------------------------------------------------------------------------
# Jobs, and the watched playlists and artists behind them
# ---------------------------------------------------------------------------

def test_a_job_whose_file_is_binned_is_marked_deleted(lib):
    lib.make(*TRACKS)
    lib.scan()
    with db.db_conn() as conn:
        for n, rel in enumerate(TRACKS[:2]):
            conn.execute(
                "INSERT INTO jobs (id, artist, title, status, final_path) VALUES (?, 'A', 'T', 'completed', ?)",
                (f"j{n}", str(lib.root / rel)),
            )
        conn.commit()

    call([TRACKS[0]])

    with db.db_conn() as conn:
        assert dict(conn.execute("SELECT id, file_deleted FROM jobs").fetchall()) == {"j0": 1, "j1": 0}


def test_watched_owner_without_an_answer_is_a_409_naming_who_and_what(lib):
    lib.make(*TRACKS)
    lib.scan()
    seed_watched_playlist([lib.root / TRACKS[0], lib.root / TRACKS[1]])

    failure = refused([TRACKS[0], TRACKS[2]])
    assert failure.status_code == 409
    assert failure.detail["reason"] == "watched"
    assert failure.detail["owners"] == [
        {"type": "playlist", "id": "wp1", "name": "Road Trip", "paths": [TRACKS[0]]},
    ]
    assert "Road Trip" in failure.detail["message"]
    assert binned_files(lib) == [] and all(row[1] for row in track_row())
    assert lib.rang == []


def test_a_watched_artist_is_an_owner_too_through_the_resolved_path(lib):
    lib.make(*TRACKS)
    lib.scan()
    with db.db_conn() as conn:
        conn.execute("INSERT INTO watched_artists (id, name, mbid, from_date) VALUES ('wa1', 'Artist One', 'mb1', '2020-01-01')")
        conn.execute(
            "INSERT INTO watched_artist_tracks (artist_id, track_hash, artist, title, downloaded_at, resolved_path) "
            "VALUES ('wa1', 'h1', 'Artist One', 'Song 1', '2026-01-01', ?)", (str(lib.root / TRACKS[0]),),
        )
        conn.commit()

    failure = refused([TRACKS[0]])
    assert failure.detail["owners"] == [{"type": "artist", "id": "wa1", "name": "Artist One", "paths": [TRACKS[0]]}]

    call([TRACKS[0]], watched="refetch")
    with db.db_conn() as conn:
        assert conn.execute("SELECT downloaded_at, ignored_at FROM watched_artist_tracks").fetchone() == (None, None)


def test_a_track_the_upstream_playlist_dropped_has_no_say(lib):
    lib.make(*TRACKS)
    lib.scan()
    seed_watched_playlist([lib.root / TRACKS[0]], removed=True)

    assert len(call([TRACKS[0]])["binned"]) == 1


def test_refetch_bins_and_clears_downloaded_at_and_rebuilds_the_m3u(lib, monkeypatch):
    lib.make(*TRACKS)
    lib.scan()
    seed_watched_playlist([lib.root / TRACKS[0], lib.root / TRACKS[1]], make_m3u=1)
    rebuilt = []
    monkeypatch.setattr(library_bin, "rebuild_playlist_m3u_from_row", lambda row: rebuilt.append(row["id"]))

    result = call([TRACKS[0], TRACKS[1]], watched="refetch")

    assert len(result["binned"]) == 2
    assert track_row() == [("hash1", None, None), ("hash2", None, None)]
    assert rebuilt == ["wp1"]  # once per playlist, not per track


def test_ignore_bins_marks_the_track_ignored_and_rebuilds_the_m3u(lib, monkeypatch):
    lib.make(*TRACKS)
    lib.scan()
    seed_watched_playlist([lib.root / TRACKS[0], lib.root / TRACKS[1]], make_m3u=1)
    rebuilt = []
    monkeypatch.setattr(library_bin, "rebuild_playlist_m3u_from_row", lambda row: rebuilt.append(row["id"]))

    call([TRACKS[0]], watched="ignore")

    first, second = track_row()
    assert first[1] is None and first[2] is not None
    assert second[1] is not None and second[2] is None  # not binned, not touched
    assert rebuilt == ["wp1"]


def test_an_answer_with_no_owners_is_harmless(lib):
    lib.make(*TRACKS)
    lib.scan()

    assert len(call([TRACKS[0]], watched="ignore")["binned"]) == 1


def test_a_playlist_without_an_m3u_is_not_rebuilt(lib, monkeypatch):
    lib.make(*TRACKS)
    lib.scan()
    seed_watched_playlist([lib.root / TRACKS[0]], make_m3u=0)
    monkeypatch.setattr(library_bin, "rebuild_playlist_m3u_from_row", lambda row: pytest.fail("no M3U wanted"))

    call([TRACKS[0]], watched="refetch")


# ---------------------------------------------------------------------------
# Partial failure, and the media servers
# ---------------------------------------------------------------------------

def test_a_failed_move_is_reported_and_the_rest_still_go(lib, monkeypatch):
    lib.make(*TRACKS, f"{ALBUM}/cover.jpg")
    lib.scan()
    real = utils.move_to_trash
    stubborn = lib.root / TRACKS[1]
    monkeypatch.setattr(utils, "move_to_trash", lambda path, user_id=None: None if path == stubborn else real(path, user_id=user_id))
    seed_watched_playlist([lib.root / TRACKS[0], stubborn])

    result = call([TRACKS[0], TRACKS[1], TRACKS[2]], watched="refetch")

    assert [b["path"] for b in result["binned"]] == [TRACKS[0], TRACKS[2]]
    assert [f["path"] for f in result["failed"]] == [TRACKS[1]]
    assert result["failed"][0]["reason"]
    assert stubborn.exists() and result["swept"] == []  # a track is still home, so the folder is not swept
    # The failed one is not claimed as binned anywhere: its job and watched track are untouched.
    with db.db_conn() as conn:
        assert dict(conn.execute("SELECT id, file_deleted FROM jobs").fetchall()) == {"job1": 1, "job2": 0}
    assert track_row()[1][1] is not None


def test_everything_failing_is_a_200_that_says_so_and_rings_no_one(lib, monkeypatch):
    lib.make(*TRACKS)
    lib.scan()
    monkeypatch.setattr(utils, "move_to_trash", lambda path, user_id=None: None)

    result = call(TRACKS)

    assert result["binned"] == [] and len(result["failed"]) == 3
    assert lib.rang == []


def test_a_raising_media_server_does_not_fail_the_request(lib, monkeypatch):
    lib.make(*TRACKS)
    lib.scan()
    rang = []

    def boom(user_id=None):
        rang.append("navidrome")
        raise RuntimeError("Navidrome is having a lie down")

    monkeypatch.setattr(library_bin, "trigger_navidrome_scan", boom)

    result = call([TRACKS[0]])

    assert len(result["binned"]) == 1
    assert rang == ["navidrome"]
    assert lib.rang == ["trigger_jellyfin_scan", "trigger_plex_scan"]  # the others are still told
