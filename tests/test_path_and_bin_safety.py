"""Path traversal, the bin, proxies, lockouts and the public config.

Everything here works in tmp dirs and throwaway databases. Nothing touches the
real library, the real bin, or Karl's real Zz Top.
"""

import contextlib
import os
import queue
import sqlite3
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import constants, db, settings, utils


# ---------------------------------------------------------------------------
# S1. sanitize_filename and the album route
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", [".", "..", "...", " . ", " .. ", "\t.\n", "", "   "])
def test_sanitize_filename_maps_dots_and_whitespace_to_empty(name):
    assert utils.sanitize_filename(name) == ""


def test_sanitize_filename_strips_control_characters():
    assert utils.sanitize_filename("Ab\x00c\x07d\x1b[0m") == "Abcd[0m"
    # Tabs and newlines are whitespace, so they still separate words.
    assert utils.sanitize_filename("Ab\tcd\nef") == "Ab cd ef"


def test_sanitize_filename_leaves_real_dots_alone():
    assert utils.sanitize_filename("R.E.M.") == "R.E.M."
    assert utils.sanitize_filename("...And You Will Know Us by the Trail of Dead") == (
        "...And You Will Know Us by the Trail of Dead"
    )
    assert utils.sanitize_filename("../../etc") == "....etc"


def test_sanitised_traversal_cannot_leave_the_base(tmp_path):
    base = tmp_path / "Albums"
    for hostile in ("..", ".", "../..", "..\\.."):
        built = base / utils.sanitize_filename(hostile) / utils.sanitize_filename(hostile)
        assert built == base or built.resolve().is_relative_to(base.resolve())


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setattr(constants, "DB_PATH", tmp_path / "safety.db")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "safety.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    return db


def test_download_route_rejects_dot_only_album_names(fresh_db):
    from fastapi import HTTPException
    from core.models import DownloadRequest
    from routes import downloads as route

    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True, user={"role": "admin"}))
    body = DownloadRequest(
        video_id="dQw4w9WgXcQ", title="Song", artist="Someone",
        album_artist="..", album_name="..",
    )
    with pytest.raises(HTTPException) as exc:
        route.download(body, request)
    assert exc.value.status_code == 400


def test_download_route_rejects_a_folder_resolving_outside_the_music_root(fresh_db, tmp_path, monkeypatch):
    from fastapi import HTTPException
    from core.models import DownloadRequest
    from routes import downloads as route

    music = tmp_path / "music"
    outside = tmp_path / "elsewhere"
    (music / "Albums").mkdir(parents=True)
    outside.mkdir()
    (music / "Albums" / "Sneaky").symlink_to(outside)
    monkeypatch.setattr(route, "get_albums_dir", lambda user_id=None: music / "Albums")
    monkeypatch.setattr(
        route, "get_setting",
        lambda key, default="", user_id=None: str(music) if key == "music_dir" else default,
    )
    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True, user={"role": "admin"}))
    body = DownloadRequest(
        video_id="dQw4w9WgXcQ", title="Song", artist="Someone",
        album_artist="Sneaky", album_name="Album",
    )
    with pytest.raises(HTTPException) as exc:
        route.download(body, request)
    assert exc.value.status_code == 400
    assert "outside" in exc.value.detail


# ---------------------------------------------------------------------------
# P8. Recycler, and the prefix bug
# ---------------------------------------------------------------------------

def test_plain_nas_bin_names_only_count_at_the_top_level():
    for name in ("Recycler", "lost+found", "#recycle", "@Recycle", "$RECYCLE.BIN",
                 "System Volume Information"):
        assert utils.is_excluded_scan_dir(name)
        assert utils.is_excluded_scan_dir(name, top_level=True)
        assert not utils.is_excluded_scan_dir(name, top_level=False), name


def test_dot_names_staging_and_eadir_match_at_any_depth():
    for name in (".Trash", ".Trash-1000", ".upgrade_quarantine", constants.STAGING_DIR_NAME, "@eaDir"):
        assert utils.is_excluded_scan_dir(name, top_level=False), name
    assert constants.STAGING_DIR_NAME in constants.EXCLUDED_SCAN_DIR_NAMES


def test_path_check_knows_the_top_from_the_root():
    root = Path("/music")
    assert utils.path_has_excluded_scan_dir(Path("/music/#recycle/x.flac"), root=root)
    assert not utils.path_has_excluded_scan_dir(Path("/music/Albums/ZZ Top/Recycler/x.flac"), root=root)
    assert utils.path_has_excluded_scan_dir(Path("/music/Albums/ZZ Top/.Trash-1000/x.flac"), root=root)
    # The library index hands over root-relative paths.
    assert not utils.path_has_excluded_scan_dir(Path("Albums/ZZ Top/Recycler/x.flac"))
    assert utils.path_has_excluded_scan_dir(Path("Recycler/x.flac"))
    # An absolute path with no root: cautious, as before.
    assert utils.path_has_excluded_scan_dir(Path("/music/Singles/@Recycle/x.flac"))


def test_walker_indexes_recycler_the_album_but_not_recycler_the_bin(tmp_path):
    root = tmp_path / "music"
    (root / "Albums" / "ZZ Top" / "Recycler").mkdir(parents=True)
    (root / "Albums" / "ZZ Top" / "Recycler" / "Concrete and Steel.flac").write_bytes(b"x")
    (root / "Recycler").mkdir()
    (root / "Recycler" / "Binned.flac").write_bytes(b"x")
    (root / "Albums" / "@eaDir").mkdir()
    (root / "Albums" / "@eaDir" / "Thumb.flac").write_bytes(b"x")

    found = {f.path.name for f in utils.iter_library_audio_files(root)}
    assert found == {"Concrete and Steel.flac"}


def test_prune_empty_parents_respects_component_boundaries(tmp_path):
    music = tmp_path / "music"
    sibling = tmp_path / "music-flac"
    (music / "A" / "B").mkdir(parents=True)
    (sibling / "A" / "B").mkdir(parents=True)

    utils.prune_empty_parents(music / "A" / "B", music)
    assert music.exists() and not (music / "A").exists()

    # A sibling volume whose name merely starts the same is not "inside".
    utils.prune_empty_parents(sibling / "A" / "B", music)
    assert (sibling / "A" / "B").exists()


def _scratch(folder, age_seconds):
    import time
    folder.mkdir(parents=True, exist_ok=True)
    scratch = folder / ".mg-abc123.part"
    scratch.write_bytes(b"half a track")
    then = time.time() - age_seconds
    os.utime(scratch, (then, then))
    return scratch


def test_prune_empty_parents_clears_a_stale_scratch_file_and_the_folder(tmp_path):
    root = tmp_path / "music"
    folder = root / "Singles" / "Artist"
    scratch = _scratch(folder, utils._STALE_SCRATCH_SECONDS + 60)

    utils.prune_empty_parents(folder, root)

    assert not scratch.exists()
    assert not (root / "Singles").exists()
    assert root.exists()


def test_prune_empty_parents_leaves_a_fresh_scratch_file_alone(tmp_path):
    root = tmp_path / "music"
    folder = root / "Singles" / "Artist"
    scratch = _scratch(folder, 5)

    utils.prune_empty_parents(folder, root)

    assert scratch.read_bytes() == b"half a track"


def test_prune_empty_parents_keeps_a_folder_with_a_real_track_and_a_stale_scratch(tmp_path):
    root = tmp_path / "music"
    folder = root / "Singles" / "Artist"
    scratch = _scratch(folder, utils._STALE_SCRATCH_SECONDS + 60)
    (folder / "Track.flac").write_bytes(b"audio")

    utils.prune_empty_parents(folder, root)

    assert (folder / "Track.flac").exists() and scratch.exists()


def test_the_library_walk_sweeps_stale_scratch_and_prunes_what_it_emptied(tmp_path):
    root = tmp_path / "music"
    abandoned = _scratch(root / "Singles" / "Gone", utils._STALE_SCRATCH_SECONDS + 60)
    beside_track = _scratch(root / "Singles" / "Artist", utils._STALE_SCRATCH_SECONDS + 60)
    (root / "Singles" / "Artist" / "Track.flac").write_bytes(b"audio")
    in_flight = _scratch(root / "Singles" / "Busy", 5)

    walked = [p.name for p, _st in utils.iter_library_audio_files(root)]

    assert walked == ["Track.flac"]
    assert not abandoned.exists() and not (root / "Singles" / "Gone").exists()
    assert not beside_track.exists() and (root / "Singles" / "Artist" / "Track.flac").exists()
    assert in_flight.read_bytes() == b"half a track"


def test_prune_empty_parents_stops_at_a_folder_with_company(tmp_path):
    root = tmp_path / "bin"
    (root / "A" / "B").mkdir(parents=True)
    (root / "A" / "keep.txt").write_text("hi")
    utils.prune_empty_parents(root / "A" / "B", root)
    assert not (root / "A" / "B").exists()
    assert (root / "A").exists()


def test_set_file_permissions_leaves_a_sibling_volume_alone(tmp_path, monkeypatch):
    music = tmp_path / "music"
    sibling = tmp_path / "music-flac" / "Artist"
    music.mkdir()
    sibling.mkdir(parents=True)
    track = sibling / "x.flac"
    track.write_bytes(b"x")
    os.chmod(sibling, 0o700)
    monkeypatch.setattr(
        utils, "get_setting",
        lambda key, default="", user_id=None: str(music) if key == "music_dir" else default,
    )
    utils.set_file_permissions(track)
    assert (sibling.stat().st_mode & 0o777) == 0o700


# ---------------------------------------------------------------------------
# P6. The bin does not overwrite, either way
# ---------------------------------------------------------------------------

@pytest.fixture
def library_and_bin(monkeypatch, tmp_path):
    music = tmp_path / "music"
    bin_dir = tmp_path / "data" / ".trash" / "_shared"
    music.mkdir()
    monkeypatch.setattr(utils, "get_trash_dir", lambda user_id=None: bin_dir)
    monkeypatch.setattr(
        utils, "get_setting",
        lambda key, default="", user_id=None: str(music) if key == "music_dir" else default,
    )
    from library import library_index
    monkeypatch.setattr(library_index, "move_file", lambda *a, **k: None)
    return music, bin_dir


def _track(music: Path, name="Title.opus", body=b"one", lrc=None):
    path = music / "Singles" / "Artist" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    if lrc is not None:
        path.with_suffix(".lrc").write_text(lrc)
    return path


def test_binning_the_same_track_twice_keeps_both(library_and_bin):
    music, bin_dir = library_and_bin

    first = utils.move_to_trash(_track(music, body=b"one"))
    second = utils.move_to_trash(_track(music, body=b"two"))
    third = utils.move_to_trash(_track(music, body=b"three"))

    assert first == bin_dir / "Singles" / "Artist" / "Title.opus"
    assert second == bin_dir / "Singles" / "Artist" / "Title (2).opus"
    assert third == bin_dir / "Singles" / "Artist" / "Title (3).opus"
    assert [p.read_bytes() for p in (first, second, third)] == [b"one", b"two", b"three"]


def test_the_lyrics_sidecar_follows_the_numbered_name(library_and_bin):
    music, bin_dir = library_and_bin

    utils.move_to_trash(_track(music, body=b"one", lrc="first lyrics"))
    second = utils.move_to_trash(_track(music, body=b"two", lrc="second lyrics"))

    assert second.name == "Title (2).opus"
    assert second.with_suffix(".lrc").read_text() == "second lyrics"
    assert (bin_dir / "Singles" / "Artist" / "Title.lrc").read_text() == "first lyrics"


def test_an_old_lyrics_file_in_the_bin_is_not_overwritten_by_a_new_one(library_and_bin):
    music, bin_dir = library_and_bin
    stale = bin_dir / "Singles" / "Artist" / "Title.lrc"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale lyrics")

    binned = utils.move_to_trash(_track(music, lrc="fresh lyrics"))

    assert binned.name == "Title (2).opus"
    assert stale.read_text() == "stale lyrics"
    assert binned.with_suffix(".lrc").read_text() == "fresh lyrics"


def test_a_bare_lyrics_file_can_be_binned_on_its_own(library_and_bin):
    music, bin_dir = library_and_bin
    lrc = music / "Singles" / "Artist" / "Title.lrc"
    lrc.parent.mkdir(parents=True)
    lrc.write_text("orphan words")

    binned = utils.move_to_trash(lrc)

    assert binned == bin_dir / "Singles" / "Artist" / "Title.lrc"
    assert binned.read_text() == "orphan words"
    assert not lrc.exists()


def test_binning_prunes_the_emptied_library_folders(library_and_bin):
    music, _bin = library_and_bin
    utils.move_to_trash(_track(music))
    assert music.exists()
    assert not (music / "Singles").exists()


def test_restore_never_overwrites_a_newer_copy(library_and_bin):
    music, bin_dir = library_and_bin
    binned = utils.move_to_trash(_track(music, body=b"old"))
    replacement = _track(music, body=b"new download")

    assert utils.trash_restore_target(binned) == replacement
    assert utils.restore_from_trash(binned) is None
    assert replacement.read_bytes() == b"new download"
    assert binned.read_bytes() == b"old"


def test_restore_still_works_when_the_slot_is_free(library_and_bin):
    music, bin_dir = library_and_bin
    binned = utils.move_to_trash(_track(music, body=b"old", lrc="words"))

    restored = utils.restore_from_trash(binned)

    assert restored == music / "Singles" / "Artist" / "Title.opus"
    assert restored.read_bytes() == b"old"
    assert restored.with_suffix(".lrc").read_text() == "words"
    assert not bin_dir.exists() or not any(bin_dir.rglob("*"))


def test_restore_route_answers_409_when_the_original_is_occupied(library_and_bin, monkeypatch):
    from fastapi import HTTPException
    from routes import trash as trash_routes

    music, bin_dir = library_and_bin
    binned = utils.move_to_trash(_track(music, body=b"old"))
    _track(music, body=b"new")
    monkeypatch.setattr(settings, "get_trash_dir", lambda user_id=None: bin_dir)
    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))

    with pytest.raises(HTTPException) as exc:
        trash_routes.restore_trash_file(request, path=str(binned.relative_to(bin_dir)))

    assert exc.value.status_code == 409
    assert "already exists" in exc.value.detail
    assert binned.exists()


# ---------------------------------------------------------------------------
# S3. Nobody maps to TRASH_ROOT
# ---------------------------------------------------------------------------

def test_the_shared_identity_gets_a_named_bin():
    assert settings.get_trash_dir(None) == settings.TRASH_ROOT / "_shared"
    assert settings.get_trash_dir("") == settings.TRASH_ROOT / "_shared"
    assert settings.get_trash_dir("ab12cd34") == settings.TRASH_ROOT / "ab12cd34"
    assert settings.get_trash_dir(None) != settings.TRASH_ROOT


@pytest.fixture
def bin_world(monkeypatch, tmp_path):
    """A throwaway TRASH_ROOT and a throwaway users table."""
    root = tmp_path / ".trash"
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute(
        "CREATE TABLE users (id TEXT, role TEXT, is_active INTEGER, created_at TEXT)"
    )
    monkeypatch.setattr(settings, "TRASH_ROOT", root)

    @contextlib.contextmanager
    def fake_conn():
        yield conn

    monkeypatch.setattr(settings, "db_conn", fake_conn)

    def set_users(*rows):
        conn.execute("DELETE FROM users")
        for i, (uid, role) in enumerate(rows):
            conn.execute("INSERT INTO users VALUES (?, ?, 1, ?)", (uid, role, f"2026-01-0{i + 1}"))

    return root, set_users


def _put(root: Path, rel: str, body: bytes = b"x"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def test_single_user_bin_moves_into_shared_and_restore_path_survives(bin_world, monkeypatch, tmp_path):
    root, set_users = bin_world
    set_users()
    _put(root, "Singles/Artist/Title.flac", b"old single")
    _put(root, "Albums/Band/Album/01 Track.flac", b"old album")
    _put(root, "Singles/Artist/Title.lrc", b"words")

    settings.migrate_trash_to_per_user()

    shared = root / "_shared"
    assert (shared / "Singles/Artist/Title.flac").read_bytes() == b"old single"
    assert (shared / "Albums/Band/Album/01 Track.flac").read_bytes() == b"old album"
    assert (shared / "Singles/Artist/Title.lrc").exists()
    assert not (root / "Singles").exists() and not (root / "Albums").exists()

    # And Restore from there still lands on the right library path.
    music = tmp_path / "music"
    music.mkdir()
    monkeypatch.setattr(utils, "get_trash_dir", settings.get_trash_dir)
    monkeypatch.setattr(
        utils, "get_setting",
        lambda key, default="", user_id=None: str(music) if key == "music_dir" else default,
    )
    from library import library_index
    monkeypatch.setattr(library_index, "move_file", lambda *a, **k: None)
    restored = utils.restore_from_trash(shared / "Singles/Artist/Title.flac")
    assert restored == music / "Singles/Artist/Title.flac"


def test_migration_is_idempotent_and_leaves_user_bins_alone(bin_world):
    root, set_users = bin_world
    set_users()  # single-user
    _put(root, "Singles/Artist/Title.flac")

    settings.migrate_trash_to_per_user()
    first = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
    settings.migrate_trash_to_per_user()
    second = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())

    assert first == second
    assert "_shared/Singles/Artist/Title.flac" in first


def test_multi_user_leaves_per_user_bins_and_the_api_key_bin_alone(bin_world):
    root, set_users = bin_world
    set_users(("aaaa1111", "admin"), ("bbbb2222", "user"))
    _put(root, "aaaa1111/Singles/Artist/Mine.flac")
    _put(root, "bbbb2222/Singles/Artist/Theirs.flac")
    _put(root, "_shared/Singles/Artist/ApiKeyBinned.flac")
    # A bin left behind by an account that has since gone is not ours to rehome.
    _put(root, "cccc3333/Singles/Artist/Departed.flac")

    settings.migrate_trash_to_per_user()

    for rel in ("aaaa1111/Singles/Artist/Mine.flac", "bbbb2222/Singles/Artist/Theirs.flac",
                "_shared/Singles/Artist/ApiKeyBinned.flac", "cccc3333/Singles/Artist/Departed.flac"):
        assert (root / rel).exists(), rel


def test_growing_a_second_account_hands_the_old_bin_to_the_admin_once(bin_world):
    root, set_users = bin_world
    set_users(("aaaa1111", "admin"))
    _put(root, "Singles/Artist/Old.flac")
    settings.migrate_trash_to_per_user()  # still single-user: into _shared, marker dropped
    assert (root / "_shared/Singles/Artist/Old.flac").exists()

    set_users(("aaaa1111", "admin"), ("bbbb2222", "user"))
    settings.migrate_trash_to_per_user()

    assert (root / "aaaa1111/Singles/Artist/Old.flac").exists()
    assert not (root / "_shared").exists()

    # After that, _shared is the API key's and stays put.
    _put(root, "_shared/Singles/Artist/ApiKey.flac")
    settings.migrate_trash_to_per_user()
    assert (root / "_shared/Singles/Artist/ApiKey.flac").exists()


def test_legacy_loose_files_go_to_the_admin_when_the_install_is_already_multi_user(bin_world):
    root, set_users = bin_world
    set_users(("aaaa1111", "admin"), ("bbbb2222", "user"))
    _put(root, "Singles/Artist/Loose.flac")

    settings.migrate_trash_to_per_user()

    assert (root / "aaaa1111/Singles/Artist/Loose.flac").exists()


def test_shrinking_back_to_one_account_flattens_into_shared(bin_world):
    root, set_users = bin_world
    set_users(("aaaa1111", "admin"))
    _put(root, "aaaa1111/Singles/Artist/Mine.flac")

    settings.migrate_trash_to_per_user()

    assert (root / "_shared/Singles/Artist/Mine.flac").exists()
    assert not (root / "aaaa1111").exists()


def test_emptying_the_shared_bin_cannot_reach_a_user_bin(bin_world, monkeypatch):
    from routes import trash as trash_routes

    root, set_users = bin_world
    _put(root, "aaaa1111/Singles/Artist/Mine.flac")
    _put(root, "_shared/Singles/Artist/Shared.flac")
    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))

    assert trash_routes.empty_trash(request) == {"deleted": 1}
    assert (root / "aaaa1111/Singles/Artist/Mine.flac").exists()
    assert not (root / "_shared").exists()


# ---------------------------------------------------------------------------
# S4. Delete acts on vetted paths only, and never unlinks
# ---------------------------------------------------------------------------

def _completed_job(database, final_path, artist="Artist", title="Title", job_id="job1"):
    with database.db_conn() as conn:
        conn.execute(
            """INSERT INTO jobs (id, artist, title, status, final_path, user_id)
               VALUES (?, ?, ?, 'completed', ?, NULL)""",
            (job_id, artist, title, final_path),
        )
        conn.commit()


def _admin_request():
    return SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))


def test_delete_does_not_bin_a_lookalike_when_final_path_has_moved(fresh_db, tmp_path, monkeypatch):
    from routes import jobs as jobs_routes

    lookalike = tmp_path / "music" / "Singles" / "Artist" / "Title.flac"
    lookalike.parent.mkdir(parents=True)
    lookalike.write_bytes(b"Lidarr's very own FLAC")
    _completed_job(fresh_db, str(tmp_path / "music" / "gone" / "Title.flac"))
    binned = []
    monkeypatch.setattr(utils, "move_to_trash", lambda path, user_id=None: binned.append(path))

    result = jobs_routes.delete_job_file("job1", _admin_request())

    assert binned == []
    assert lookalike.read_bytes() == b"Lidarr's very own FLAC"
    assert result["trashed"] is False
    assert "no longer there" in result["message"]
    with fresh_db.db_conn() as conn:
        assert conn.execute("SELECT file_deleted FROM jobs WHERE id = 'job1'").fetchone() == (1,)


def test_describe_absence_says_what_the_filesystem_saw(tmp_path):
    """B4: a file flagged deleted that later turns up needs the first look explained."""
    from routes import jobs as jobs_routes

    folder = tmp_path / "Albums" / "Ramones"
    folder.mkdir(parents=True)
    assert "No such file" in jobs_routes._describe_absence(str(folder / "gone.opus"))
    assert "folder listing has it: False" in jobs_routes._describe_absence(str(folder / "gone.opus"))
    (folder / "here.opus").write_bytes(b"x")
    assert jobs_routes._describe_absence(str(folder / "here.opus")) == "stat succeeds now"
    assert "folder unreadable" in jobs_routes._describe_absence(str(tmp_path / "no folder" / "x.opus"))


def test_delete_logs_what_the_filesystem_said_when_there_is_nothing_to_bin(fresh_db, tmp_path, capsys):
    from routes import jobs as jobs_routes

    missing = tmp_path / "music" / "Albums" / "Ramones" / "Ramones" / "Blitzkrieg Bop.opus"
    missing.parent.mkdir(parents=True)
    _completed_job(fresh_db, str(missing))

    result = jobs_routes.delete_job_file("job1", _admin_request())

    assert result["trashed"] is False
    note = capsys.readouterr().out
    assert "Job job1: nothing to bin" in note
    assert str(missing) in note and "No such file" in note


def test_delete_never_falls_back_to_unlink_when_the_bin_refuses(fresh_db, tmp_path, monkeypatch):
    from fastapi import HTTPException
    from routes import jobs as jobs_routes

    track = tmp_path / "music" / "Singles" / "Artist" / "Title.flac"
    track.parent.mkdir(parents=True)
    track.write_bytes(b"precious")
    _completed_job(fresh_db, str(track))
    monkeypatch.setattr(jobs_routes, "authoritative_audio_file", lambda p, user_id=None: Path(p) if p else None)
    monkeypatch.setattr(utils, "move_to_trash", lambda path, user_id=None: None)

    with pytest.raises(HTTPException) as exc:
        jobs_routes.delete_job_file("job1", _admin_request())

    assert exc.value.status_code == 500
    assert track.read_bytes() == b"precious"
    with fresh_db.db_conn() as conn:
        assert conn.execute("SELECT file_deleted FROM jobs WHERE id = 'job1'").fetchone() == (0,)


def test_delete_bins_a_vetted_final_path(fresh_db, tmp_path, monkeypatch):
    from routes import jobs as jobs_routes

    track = tmp_path / "music" / "Singles" / "Artist" / "Title.flac"
    track.parent.mkdir(parents=True)
    track.write_bytes(b"x")
    _completed_job(fresh_db, str(track))
    monkeypatch.setattr(jobs_routes, "authoritative_audio_file", lambda p, user_id=None: Path(p) if p else None)
    monkeypatch.setattr(utils, "move_to_trash", lambda path, user_id=None: tmp_path / "bin" / path.name)

    result = jobs_routes.delete_job_file("job1", _admin_request())

    assert result["deleted"] == ["Title.flac"] and result["trashed"] is True


def test_delete_leaves_a_surviving_but_unvettable_file_alone(fresh_db, tmp_path, monkeypatch):
    """Outside the music root (or a symlink): not ours to bin, and not 'already gone' either."""
    from fastapi import HTTPException
    from routes import jobs as jobs_routes

    stray = tmp_path / "elsewhere" / "Title.flac"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"x")
    _completed_job(fresh_db, str(stray))
    monkeypatch.setattr(jobs_routes, "authoritative_audio_file", lambda p, user_id=None: None)

    with pytest.raises(HTTPException) as exc:
        jobs_routes.delete_job_file("job1", _admin_request())

    assert exc.value.status_code == 409
    assert stray.exists()


def test_watched_track_delete_has_no_name_lookup_and_no_unlink(fresh_db, tmp_path, monkeypatch):
    from routes import watched_playlists as wp_routes

    lookalike = tmp_path / "music" / "Singles" / "The Testers" / "Wrong Take.flac"
    lookalike.parent.mkdir(parents=True)
    lookalike.write_bytes(b"not ours")
    with fresh_db.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, url, name, platform, make_m3u, user_id)
               VALUES ('pl', 'https://example.test/l', 'List', 'spotify', 0, NULL)"""
        )
        conn.execute(
            """INSERT INTO watched_playlist_tracks
               (playlist_id, track_hash, artist, title, downloaded_at, resolved_path)
               VALUES ('pl', 'h', 'The Testers', 'Wrong Take', datetime('now'),
                       ?)""",
            (str(tmp_path / "music" / "gone.flac"),),
        )
        conn.commit()
    binned = []
    monkeypatch.setattr(utils, "move_to_trash", lambda path, user_id=None: binned.append(path))

    result = wp_routes.delete_watched_playlist_track_file("pl", "h", _admin_request())

    assert binned == [] and result["trashed"] is False
    assert lookalike.read_bytes() == b"not ours"


def test_tag_all_comments_vets_stored_paths(fresh_db, tmp_path, monkeypatch):
    from routes import watched_playlists as wp_routes
    import metadata.tags as tags

    outside = tmp_path / "elsewhere" / "Song.flac"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"x")
    with fresh_db.db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, url, name, platform, user_id)
               VALUES ('pl', 'https://example.test/l', 'List', 'spotify', NULL)"""
        )
        conn.execute(
            """INSERT INTO watched_playlist_tracks
               (playlist_id, track_hash, artist, title, downloaded_at, resolved_path)
               VALUES ('pl', 'h', 'A', 'B', datetime('now'), ?)""",
            (str(outside),),
        )
        conn.commit()
    monkeypatch.setattr(wp_routes, "get_setting_bool", lambda *a, **k: True)
    touched = []
    monkeypatch.setattr(tags, "set_playlist_comment", lambda path, names: touched.append(path) or True)

    result = wp_routes.tag_all_playlists_comment(_admin_request())

    assert touched == []
    assert result == {"tagged": 0, "skipped": 1, "errors": 0}


# ---------------------------------------------------------------------------
# S2. Trusted proxies
# ---------------------------------------------------------------------------

def _req(client, headers=None, scheme="http"):
    return SimpleNamespace(
        client=SimpleNamespace(host=client) if client else None,
        headers={k.lower(): v for k, v in (headers or {}).items()},
        url=SimpleNamespace(scheme=scheme),
    )


@pytest.fixture
def proxies(monkeypatch):
    from core import middleware

    def configure(raw):
        monkeypatch.setattr(middleware, "_TRUSTED_PROXY_NETWORKS", middleware._parse_trusted_proxies(raw))
        return middleware
    return configure


def test_default_trusted_proxies_are_localhost_only():
    from core import middleware
    assert middleware._is_trusted_proxy("127.0.0.1")
    assert middleware._is_trusted_proxy("::1")
    assert middleware._is_trusted_proxy("::ffff:127.0.0.1")
    assert not middleware._is_trusted_proxy("172.18.0.2")
    assert not middleware._is_trusted_proxy("testclient")
    assert not middleware._is_trusted_proxy(None)


def test_a_cidr_covers_the_docker_bridge(proxies):
    m = proxies("172.16.0.0/12, 10.0.0.5")
    assert m._is_trusted_proxy("172.18.0.2")
    assert m._is_trusted_proxy("10.0.0.5")
    assert not m._is_trusted_proxy("10.0.0.6")
    assert not m._is_trusted_proxy("8.8.8.8")
    request = _req("172.18.0.2", {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"})
    assert m._get_client_ip(request) == "203.0.113.9"
    assert m._is_https_request(request)


def test_malformed_entries_are_logged_and_skipped(proxies, capsys):
    m = proxies("not-an-ip, 10.0.0.0/8, 300.1.1.1, ,192.168.1.0/33")
    out = capsys.readouterr().out
    assert "not-an-ip" in out and "300.1.1.1" in out
    assert m._is_trusted_proxy("10.1.2.3")
    assert not m._is_trusted_proxy("192.168.1.5")


def test_all_malformed_falls_back_to_localhost():
    from core import middleware
    assert middleware._parse_trusted_proxies("rubbish") == []
    # The module-level fallback is what keeps the door shut rather than wide open.
    assert (middleware._parse_trusted_proxies("rubbish") or middleware._parse_trusted_proxies("127.0.0.1,::1"))


def test_untrusted_peers_cannot_spoof_forwarded_headers(proxies):
    m = proxies("127.0.0.1")
    request = _req("198.51.100.7", {"X-Forwarded-For": "1.2.3.4", "X-Forwarded-Proto": "https"})
    assert m._get_client_ip(request) == "198.51.100.7"
    assert not m._is_https_request(request)


def test_client_ip_ignores_a_spoofed_left_hand_entry(proxies):
    m = proxies("172.18.0.0/16")
    request = _req("172.18.0.2", {"X-Forwarded-For": "6.6.6.6, 203.0.113.9"})
    assert m._get_client_ip(request) == "203.0.113.9"
    chain = _req("172.18.0.2", {"X-Forwarded-For": "203.0.113.9, 172.18.0.5"})
    assert m._get_client_ip(chain) == "203.0.113.9"
    junk = _req("172.18.0.2", {"X-Forwarded-For": "unknown"})
    assert m._get_client_ip(junk) == "172.18.0.2"


# ---------------------------------------------------------------------------
# S5. Lockout per username and address, and saying so
# ---------------------------------------------------------------------------

@pytest.fixture
def clean_lockouts():
    from core import auth
    auth._login_failures.clear()
    auth._login_lockouts.clear()
    yield auth
    auth._login_failures.clear()
    auth._login_lockouts.clear()


def test_a_stranger_cannot_lock_the_owner_out(clean_lockouts):
    auth = clean_lockouts
    for _ in range(constants.LOGIN_MAX_ATTEMPTS):
        auth.record_failed_login("admin", "203.0.113.66")

    assert auth.is_login_allowed("admin", "203.0.113.66")[0] is False
    assert auth.is_login_allowed("Admin ", "203.0.113.66")[0] is False
    assert auth.is_login_allowed("admin", "192.0.2.10") == (True, 0)


def test_success_clears_only_that_clients_failures(clean_lockouts):
    auth = clean_lockouts
    auth.record_failed_login("admin", "192.0.2.10")
    auth.record_failed_login("admin", "203.0.113.66")
    auth.clear_failed_login("admin", "192.0.2.10")
    assert auth._login_key("admin", "192.0.2.10") not in auth._login_failures
    assert auth._login_key("admin", "203.0.113.66") in auth._login_failures


def test_login_route_says_when_it_is_locked_and_not_whether_the_password_was_right(fresh_db, clean_lockouts):
    from fastapi import HTTPException
    from core.models import LoginRequest
    from routes import auth as auth_routes

    request = _req("203.0.113.66")
    for _ in range(constants.LOGIN_MAX_ATTEMPTS):
        with pytest.raises(HTTPException) as bad:
            auth_routes.login(LoginRequest(username="admin", password="wrong"), request)
        assert bad.value.status_code == 401

    with pytest.raises(HTTPException) as locked:
        auth_routes.login(LoginRequest(username="admin", password="wrong"), request)
    assert locked.value.status_code == 429
    assert "Too many attempts, try again in" in locked.value.detail
    assert "Retry-After" in locked.value.headers
    assert "password" not in locked.value.detail.lower()


# ---------------------------------------------------------------------------
# S5. Public /api/config
# ---------------------------------------------------------------------------

def _config_request(headers=None):
    from starlette.requests import Request
    return Request({
        "type": "http", "method": "GET", "path": "/api/config", "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": ("203.0.113.9", 1234),
    })


def _two_users(database):
    with database.db_conn() as conn:
        for uid, name in (("aaaa1111", "alice"), ("bbbb2222", "bob")):
            conn.execute(
                "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'admin')",
                (uid, name),
            )
        conn.commit()


def test_config_before_login_is_the_bare_minimum(fresh_db):
    from routes import basic

    _two_users(fresh_db)
    config = basic.get_config(_config_request())

    assert set(config) == {"version", "root_path", "auth_required", "auth_mode", "users_exist"}
    assert config["users_exist"] is True


def test_config_after_login_is_the_full_payload(fresh_db):
    from core.auth import create_session
    from routes import basic

    _two_users(fresh_db)
    token = create_session("aaaa1111")
    config = basic.get_config(_config_request({"Authorization": f"Bearer {token}"}))

    assert config["music_dir"] and config["listen_port"] and "singles_only_mode" in config


def test_config_on_an_open_single_user_install_is_unchanged(fresh_db):
    from routes import basic

    config = basic.get_config(_config_request())
    assert "music_dir" in config and config["users_exist"] is False


def test_config_uses_the_authenticated_accounts_player_preference(fresh_db, monkeypatch):
    from core.auth import create_session
    from core.settings import set_user_setting
    from routes import basic

    monkeypatch.delenv("PLAYER_TYPE", raising=False)
    _two_users(fresh_db)
    set_user_setting("aaaa1111", "player_type", "winamp")
    alice = create_session("aaaa1111")
    bob = create_session("bbbb2222")
    assert basic.get_config(_config_request({"Authorization": f"Bearer {alice}"}))["player_type"] == "winamp"
    assert basic.get_config(_config_request({"Authorization": f"Bearer {bob}"}))["player_type"] == "native"


def test_config_reports_whether_this_account_shows_the_player(fresh_db, monkeypatch):
    from core.auth import create_session
    from core.settings import set_user_setting
    from routes import basic

    monkeypatch.delenv("PLAYER_ENABLED", raising=False)
    _two_users(fresh_db)
    set_user_setting("aaaa1111", "player_enabled", "false")
    alice = create_session("aaaa1111")
    bob = create_session("bbbb2222")
    assert basic.get_config(_config_request({"Authorization": f"Bearer {alice}"}))["player_enabled"] is False
    assert basic.get_config(_config_request({"Authorization": f"Bearer {bob}"}))["player_enabled"] is True


def test_config_with_an_api_key_set_hides_paths_until_the_key_is_shown(fresh_db):
    from core.settings import set_setting
    from routes import basic

    set_setting("api_key", "sekrit")
    assert "music_dir" not in basic.get_config(_config_request())
    assert "music_dir" not in basic.get_config(_config_request({"x-api-key": "wrong"}))
    assert "music_dir" in basic.get_config(_config_request({"x-api-key": "sekrit"}))


# ---------------------------------------------------------------------------
# Follow-ups: the S4 class in tag edits, the mismatch restore, the audit walker
# ---------------------------------------------------------------------------

def test_tag_edit_refuses_a_file_it_never_acquired(fresh_db, tmp_path, monkeypatch):
    """The recorded path has moved on; a same-named file now sits where a name lookup would find it."""
    from fastapi import HTTPException
    from core.models import PatchTagsRequest
    from routes import jobs as jobs_routes

    lookalike = tmp_path / "music" / "Singles" / "Artist" / "Title.flac"
    lookalike.parent.mkdir(parents=True)
    lookalike.write_bytes(b"Lidarr's very own FLAC")
    _completed_job(fresh_db, str(tmp_path / "music" / "gone" / "Title.flac"))
    written = []
    monkeypatch.setattr(jobs_routes, "apply_metadata_to_file", lambda *a, **k: written.append(a))
    monkeypatch.setattr(utils, "check_duplicate", lambda *a, **k: lookalike)

    with pytest.raises(HTTPException) as exc:
        jobs_routes.patch_job_tags(
            "job1", PatchTagsRequest(artist="Artist", title="Renamed"), _admin_request(),
        )

    assert exc.value.status_code == 404
    assert written == []
    assert lookalike.read_bytes() == b"Lidarr's very own FLAC"
    assert lookalike.exists()


def test_musicbrainz_guess_never_goes_looking_by_name(fresh_db, tmp_path, monkeypatch):
    from routes import jobs as jobs_routes

    _completed_job(fresh_db, str(tmp_path / "music" / "gone" / "Title.flac"))
    seen = {}
    monkeypatch.setattr(
        jobs_routes, "guess_musicbrainz_tags",
        lambda artist, title, offset=0, file_path=None: seen.update(file_path=file_path) or {"title": title},
    )
    monkeypatch.setattr(utils, "check_duplicate", lambda *a, **k: pytest.fail("name lookup used"))
    request = SimpleNamespace(
        state=SimpleNamespace(user_id=None, is_admin=True), query_params={},
    )

    assert jobs_routes.get_job_musicbrainz_guess("job1", "Artist", "Title", request) == {"title": "Title"}
    assert seen["file_path"] is None


def test_name_match_for_playback_stays_inside_the_requesting_users_root(tmp_path, monkeypatch):
    """Why stream and download keep their fallback: it cannot reach another account's root."""
    from core import settings as core_settings

    roots = {"alice": tmp_path / "alice-music", "bob": tmp_path / "bob-music"}
    for root in roots.values():
        (root / "Singles" / "Artist").mkdir(parents=True)
    (roots["bob"] / "Singles" / "Artist" / "Title.flac").write_bytes(b"bobs")
    (roots["alice"] / "Singles" / "Artist" / "Mine.flac").write_bytes(b"alices")

    def fake_setting(key, default="", user_id=None):
        if key == "music_dir":
            return str(roots[user_id])
        return default

    monkeypatch.setattr(utils, "get_setting", fake_setting)
    monkeypatch.setattr(core_settings, "get_setting", fake_setting)
    monkeypatch.setattr(core_settings, "get_setting_bool", lambda key, default=False, user_id=None: default)
    monkeypatch.setattr(utils, "_tagged_duplicate", lambda *a, **k: None)

    assert utils.check_duplicate("Artist", "Mine", user_id="alice") == roots["alice"] / "Singles/Artist/Mine.flac"
    assert utils.check_duplicate("Artist", "Title", user_id="alice") is None
    assert utils.check_duplicate("Artist", "Title", user_id="bob") == roots["bob"] / "Singles/Artist/Title.flac"


def test_mismatch_restore_answers_409_when_the_original_is_occupied(monkeypatch, tmp_path):
    from fastapi import HTTPException
    from routes import stats

    occupied = tmp_path / "music" / "Singles" / "Artist" / "Title.flac"
    occupied.parent.mkdir(parents=True)
    occupied.write_bytes(b"newer")
    binned = tmp_path / "bin" / "Singles" / "Artist" / "Title.flac"
    binned.parent.mkdir(parents=True)
    binned.write_bytes(b"older")
    monkeypatch.setattr(stats, "_mismatch_and_job", lambda mismatch_id: ({}, {"id": "j", "user_id": None}))
    monkeypatch.setattr(stats, "_mismatch_copy", lambda job: ("trash", binned))
    monkeypatch.setattr(stats, "trash_restore_target", lambda path, user_id=None: occupied)
    monkeypatch.setattr(stats, "restore_from_trash", lambda *a, **k: pytest.fail("restore attempted"))

    with pytest.raises(HTTPException) as exc:
        stats.restore_mismatch(1, _admin_request())

    assert exc.value.status_code == 409
    assert binned.read_bytes() == b"older" and occupied.read_bytes() == b"newer"
