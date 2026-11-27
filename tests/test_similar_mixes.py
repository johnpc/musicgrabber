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
from library import library_index, playlist_files
from routes import player


@pytest.fixture
def music(tmp_path, monkeypatch):
    root = tmp_path / "music"
    root.mkdir()
    monkeypatch.setenv("MUSIC_DIR", str(root))
    monkeypatch.setenv("PLAYLISTS_SUBDIR", "Mixes")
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
