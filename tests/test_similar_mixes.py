"""Native mixes against a throwaway database, library index, and playlist folder."""

import queue
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import HTTPException
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import db
from core.models import SimilarMixRequest
from downloads.jobs import insert_job
from ingest import bulk_import
from library import library_index, playlist_files, similar_mix_acquisition, songs_like
from routes import player


@pytest.fixture
def music(tmp_path, monkeypatch):
    root = tmp_path / "music"
    root.mkdir()
    monkeypatch.setenv("MUSIC_DIR", str(root))
    monkeypatch.setenv("PLAYLISTS_SUBDIR", "Mixes")
    monkeypatch.setattr(similar_mix_acquisition, "has_download_sources", lambda: False)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "app.db")
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(db._DB_POOL_SIZE))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    db.init_db()
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(library_index, "configured_roots", lambda: [str(root)])
    library_index.reset_for_tests()
    for name in ("Seed", "Match", "Vanished"):
        (root / f"{name}.flac").write_bytes(b"audio")
    library_index.reconcile(root, probe=lambda path: {
        "artist": path.stem, "title": path.stem, "codec": "flac", "duration": 180,
    })
    (root / "Vanished.flac").unlink()

    def rank_fixture(user_id, seed, *, size, new_slots):
        # The ranker's own tests cover which tracks sound alike. Here the
        # selection is fixed so these checks only exercise the mix lifecycle.
        paths = sorted(row["relative_path"] for row in library_index.indexed_files(root) or [])
        if seed not in paths:
            return None
        tracks = library_index.tracks_by_path(root, paths)
        ordered = [{**tracks[seed], "reasons": ["your pick"]}]
        ordered.extend(tracks[path] for path in paths if path != seed and path in tracks)
        count = size - new_slots
        return {"owned": ordered[:count], "reserve": ordered[count:], "signals": "tags"}

    monkeypatch.setattr(songs_like, "owned_mix", rank_fixture)
    yield root
    library_index.reset_for_tests()


def account(user_id=None, role="admin"):
    return Request({"type": "http", "state": {"user_id": user_id, "user": {"role": role}}})


def press(key="press", request=None, seed="Seed.flac"):
    return player.create_similar_mix(SimilarMixRequest(seed_path=seed, request_id=key), request or account())


def test_concurrent_presses_share_only_their_own_saved_playlist(music):
    with ThreadPoolExecutor(4) as pool:
        same, retry, other, fourth = list(pool.map(press, ("one", "one", "two", "four")))
    assert same == retry
    assert len({m["playlist_path"] for m in (same, other, fourth)}) == 3
    m3u = music / same["playlist_path"]
    assert m3u.parent == music / "Mixes"
    assert "Songs like Seed (Seed)" in m3u.name
    assert m3u.read_text().splitlines() == ["#EXTM3U", "../Seed.flac", "../Match.flac"]
    assert same["tracks"][0]["reasons"] == ["your pick"]
    assert [t["path"] for t in same["tracks"]] == ["Seed.flac", "Match.flac"]
    m3u.unlink()
    assert press("one") == same
    assert not m3u.exists()
    assert player.similar_mix(same["id"], account()) == same
    with pytest.raises(HTTPException) as exc:
        player.similar_mix(same["id"], account("another-user"))
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        press("one", seed="Match.flac")
    assert exc.value.status_code == 409


def test_peon_playback_and_independent_playlist_failure(music, monkeypatch):
    def refuse(*args, **kwargs):
        raise playlist_files.PlaylistFileError(500, "Playlist folder is read-only")

    monkeypatch.setattr(playlist_files, "create_playlist", refuse)
    peon = press(request=account("listener", "peon"))
    assert peon["playlist_path"] is None and "playlist_error" not in peon
    owner = press()
    assert owner["playlist_error"] == "Playlist folder is read-only"
    assert owner["status"] == peon["status"] == "settled"
    assert owner["tracks"] == peon["tracks"]
    assert owner["id"] != peon["id"]


def test_stream_guards_apply_to_mixes(music):
    for path, status in (("../other.flac", 400), ("Unindexed.flac", 404), ("Vanished.flac", 404)):
        with pytest.raises(HTTPException) as exc:
            press(seed=path)
        assert exc.value.status_code == status
    (music / "Match.flac").unlink()
    (music / "Match.flac").symlink_to(music / "Seed.flac")
    assert [t["path"] for t in press()["tracks"]] == ["Seed.flac"]


@pytest.mark.parametrize("discover", [False, True])
def test_mix_keeps_the_seed_and_at_most_nineteen_matches(music, monkeypatch, discover):
    for number in range(30):
        (music / f"Pick {number}.flac").write_bytes(b"audio")
    library_index.reconcile(music, probe=lambda path: {
        "artist": path.stem, "title": path.stem, "codec": "flac", "duration": 180,
    })
    monkeypatch.setattr(similar_mix_acquisition, "has_download_sources", lambda: discover)
    monkeypatch.setattr(songs_like, "new_candidates", lambda *args, **kwargs: [])

    mix = press()
    assert mix["tracks"][0]["path"] == "Seed.flac"
    if discover:
        assert mix["status"] == "pending"
        assert len(mix["tracks"]) == 12
        similar_mix_acquisition.reconcile_pending()
        mix = player.similar_mix(mix["id"], account())

    assert mix["status"] == "settled"
    paths = [track["path"] for track in mix["tracks"]]
    assert paths[0] == "Seed.flac"
    assert len(paths) == len(set(paths)) == 20
    playlist = (music / mix["playlist_path"]).read_text().splitlines()
    assert playlist == ["#EXTM3U", *[f"../{path}" for path in paths]]


def test_initial_reserve_respects_artist_spacing(music, monkeypatch):
    for name in ("Match", "Another"):
        (music / f"{name}.flac").write_bytes(b"different audio")
    library_index.reconcile(music, probe=lambda path: {
        "artist": "Other" if path.stem == "Another" else "Seed",
        "title": path.stem, "codec": "flac", "duration": 180,
    })
    monkeypatch.setattr(songs_like, "owned_mix", lambda *args, **kwargs: {
        "owned": [{"path": "Seed.flac"}], "reserve": [{"path": "Match.flac"}, {"path": "Another.flac"}],
        "signals": "tags",
    })
    assert [t["path"] for t in press()["tracks"]] == ["Seed.flac", "Another.flac", "Match.flac"]


def test_pick_up_bulk_import_after_player_has_moved_on(music, monkeypatch):
    monkeypatch.setattr(similar_mix_acquisition, "has_download_sources", lambda: True)
    monkeypatch.setattr(bulk_import, "spawn_daemon_thread", lambda *args: None)
    monkeypatch.setattr(songs_like, "new_candidates", lambda *args, **kwargs: [
        {"artist": "New artist", "title": "New song", "isrc": "USABC2600001", "duration": 180,
         "reasons": ["similar sound"]},
        {"artist": "Missing artist", "title": "Missing song"},
    ])
    first = press("one")
    assert first["status"] == "pending"
    similar_mix_acquisition.reconcile_pending()
    second = press("two", seed="Match.flac")
    assert second["id"] != first["id"]
    with db.db_conn() as conn:
        import_id = conn.execute("SELECT bulk_import_id FROM similar_mixes WHERE id = ?", (first["id"],)).fetchone()[0]
        assert import_id
        assert conn.execute(
            "SELECT isrc, playlist_seconds FROM bulk_import_tracks WHERE import_id = ? AND line_num = 1", (import_id,),
        ).fetchone() == ("USABC2600001", 180)
        new_audio = music / "New.flac"
        new_audio.write_bytes(b"audio")
        insert_job(conn, "new-job", user_id=None, artist="New artist", title="New song", status="completed",
                   final_path=str(new_audio))
        conn.execute("UPDATE jobs SET completed_at = CURRENT_TIMESTAMP WHERE id = 'new-job'")
        conn.execute(
            """UPDATE bulk_import_tracks SET status = 'completed', job_id = 'new-job'
               WHERE import_id = ? AND line_num = 1""", (import_id,),
        )
        conn.execute("UPDATE bulk_import_tracks SET status = 'failed' WHERE import_id = ? AND line_num = 2", (import_id,))
        conn.execute("UPDATE bulk_imports SET status = 'completed' WHERE id = ?", (import_id,))
        conn.commit()

    similar_mix_acquisition.reconcile_pending()
    assert player.similar_mix(first["id"], account())["status"] == "pending"
    library_index.reconcile(music, probe=lambda path: {
        "artist": path.stem, "title": path.stem, "codec": "flac", "duration": 180,
    })
    similar_mix_acquisition.reconcile_pending()
    similar_mix_acquisition.reconcile_pending()
    received = player.similar_mix(first["id"], account())
    assert received["status"] == "settled"
    assert [track["path"] for track in received["tracks"]] == ["Seed.flac", "Match.flac", "New.flac"]
    assert received["tracks"][-1]["reasons"] == ["similar sound"]
    assert (music / first["playlist_path"]).read_text().splitlines().count("../New.flac") == 1
    assert "New.flac" not in (music / second["playlist_path"]).read_text()


def test_empty_discovery_tops_up_owned_and_leaves_deleted_m3u_alone(music, monkeypatch):
    monkeypatch.setattr(similar_mix_acquisition, "has_download_sources", lambda: True)
    monkeypatch.setattr(songs_like, "new_candidates", lambda *args, **kwargs: [])
    for number in range(18):
        (music / f"Extra {number}.flac").write_bytes(b"audio")
    library_index.reconcile(music, probe=lambda path: {
        "artist": path.stem, "title": path.stem, "codec": "flac", "duration": 180,
    })
    added = press()
    assert len(added["tracks"]) == 12
    path = music / added["playlist_path"]
    path.unlink()
    similar_mix_acquisition.reconcile_pending()
    finished = player.similar_mix(added["id"], account())
    assert finished["status"] == "settled"
    assert len(finished["tracks"]) == 20
    assert not path.exists()


def test_retry_saved_playlist_after_queue_has_settled(music, monkeypatch):
    monkeypatch.setattr(similar_mix_acquisition, "has_download_sources", lambda: True)
    monkeypatch.setattr(songs_like, "new_candidates", lambda *args, **kwargs: [])
    for number in range(16):
        (music / f"Extra {number}.flac").write_bytes(b"audio")
    library_index.reconcile(music, probe=lambda path: {
        "artist": path.stem, "title": path.stem, "codec": "flac", "duration": 180,
    })
    added = press()
    append = playlist_files.append_to_playlist

    def busy(*args, **kwargs):
        raise OSError("Share temporarily busy")

    monkeypatch.setattr(playlist_files, "append_to_playlist", busy)
    similar_mix_acquisition.reconcile_pending()
    finished = player.similar_mix(added["id"], account())
    assert finished["status"] == "settled"
    assert finished["playlist_error"]
    assert len(finished["tracks"]) == 18

    monkeypatch.setattr(playlist_files, "append_to_playlist", append)
    similar_mix_acquisition.reconcile_pending()
    similar_mix_acquisition.reconcile_pending()
    assert "playlist_error" not in player.similar_mix(added["id"], account())
    playlist_text = (music / added["playlist_path"]).read_text().splitlines()
    assert playlist_text == ["#EXTM3U", *[f"../{track['path']}" for track in finished["tracks"]]]


def test_a_queue_only_mix_saves_no_playlist_but_still_fetches_new_music(music, monkeypatch):
    for number in range(30):
        (music / f"Pick {number}.flac").write_bytes(b"audio")
    library_index.reconcile(music, probe=lambda path: {
        "artist": path.stem, "title": path.stem, "codec": "flac", "duration": 180,
    })
    monkeypatch.setattr(similar_mix_acquisition, "has_download_sources", lambda: True)
    monkeypatch.setattr(songs_like, "new_candidates", lambda *args, **kwargs: [])

    mix = player.create_similar_mix(
        SimilarMixRequest(seed_path="Seed.flac", request_id="queue-only", save_playlist=False), account())
    assert mix["playlist_path"] is None and "playlist_error" not in mix
    assert mix["status"] == "pending"
    assert not (music / "Mixes").exists() or not any((music / "Mixes").iterdir())

    similar_mix_acquisition.reconcile_pending()
    mix = player.similar_mix(mix["id"], account())
    assert mix["status"] == "settled" and len(mix["tracks"]) == 20
    assert mix["playlist_path"] is None


def _thirty_more(music, monkeypatch):
    for number in range(30):
        (music / f"Pick {number}.flac").write_bytes(b"audio")
    library_index.reconcile(music, probe=lambda path: {
        "artist": path.stem, "title": path.stem, "codec": "flac", "duration": 180,
    })
    monkeypatch.setattr(similar_mix_acquisition, "has_download_sources", lambda: True)
    monkeypatch.setattr(songs_like, "new_candidates", lambda *args, **kwargs: [])


def test_with_new_music_switched_off_a_mix_is_the_library_alone(music, monkeypatch):
    _thirty_more(music, monkeypatch)
    monkeypatch.setenv("MIX_FIND_NEW_MUSIC", "false")

    mix = press("library-only")
    assert mix["status"] == "settled"
    assert len(mix["tracks"]) == 20 and mix["tracks"][0]["path"] == "Seed.flac"
    assert mix["playlist_path"]  # saving a playlist is a separate choice


def test_switching_new_music_off_mid_mix_stops_the_fetching(music, monkeypatch):
    _thirty_more(music, monkeypatch)
    mix = press("then-off")
    assert mix["status"] == "pending"

    monkeypatch.setenv("MIX_FIND_NEW_MUSIC", "false")
    similar_mix_acquisition.reconcile_pending()
    assert player.similar_mix(mix["id"], account())["status"] == "settled"
