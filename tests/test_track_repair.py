"""The audition and explicit swap use an isolated library and genuine audio."""

import io
import math
import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest
from fastapi import HTTPException

from core import db
from core.models import TrackRepairChoice, TrackRepairSearch
from library import library_index, track_repair, upgrades
from routes import player
from test_similar_mixes import account, music  # noqa: F401


def _tone(path, amplitude):
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        output.writeframes(b"".join(
            struct.pack("<h", int(amplitude * math.sin(frame * 2 * math.pi * 440 / 8000)))
            for frame in range(16000)
        ))


@pytest.fixture
def repair(music, tmp_path, monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is required for a real audition")
    original = music / "Original.wav"
    _tone(original, 1000)
    candidate_tone = tmp_path / "New.wav"
    _tone(candidate_tone, 3000)
    candidate = tmp_path / "New.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(candidate_tone), str(candidate)], check=True)
    library_index.reconcile(music, probe=lambda path: {
        "artist": "Artist", "title": path.stem, "codec": path.suffix.lstrip("."), "duration": 2,
    })
    db_path = tmp_path / "app.db"
    monkeypatch.setattr(track_repair, "DB_PATH", db_path)
    quarantine = tmp_path / "quarantine"
    quarantine.mkdir()
    monkeypatch.setattr(upgrades, "_quarantine_dir", lambda: quarantine)
    monkeypatch.setattr(track_repair, "_tasks", {})
    monkeypatch.setattr(track_repair, "_schedule_sweep", lambda: None)
    monkeypatch.setattr(upgrades, "scan_user_library", lambda *args: None)
    monkeypatch.setattr(track_repair, "search_all", lambda *args, **kwargs: ([{
        "title": "Alternate version", "artist": "Artist", "source": "youtube", "video_id": "fixture",
    }], None))
    workers = []
    monkeypatch.setattr(track_repair, "spawn_daemon_thread", lambda action, *args: workers.append((action, args)))

    def fake_download(_user, _row, staging):
        path = staging / candidate.name
        shutil.copy(candidate, path)
        return path, None

    monkeypatch.setattr(upgrades, "_download_candidate_to_staging", fake_download)
    return original, workers


def _prepare(original, workers):
    result = player.search_track_repair(TrackRepairSearch(path=original.name), account())
    key = result["id"]
    assert result["candidates"][0]["title"] == "Alternate version"
    assert player.stage_track_repair(key, TrackRepairChoice(index=0), account()) == {"status": "staging"}
    assert player.track_repair_state(key, account())["status"] == "staging"
    action, args = workers.pop()
    action(*args)
    return key


def test_audition_leaves_original_in_place_until_apply_and_restore_repoints_playlists(repair):
    original, workers = repair
    before = original.read_bytes()
    mixes = original.parent / "Mixes"
    mixes.mkdir()
    playlist = mixes / "Example.m3u"
    playlist.write_text("#EXTM3U\n../Original.wav\n")
    key = _prepare(original, workers)
    status = player.track_repair_state(key, account())
    assert status["playlists"] == [{"path": "Mixes/Example.m3u", "name": "Example", "entries": 1}]
    for side in ("original", "candidate"):
        clip = player.track_repair_clip(key, side, account(), at=1)
        with wave.open(io.BytesIO(clip.body)) as audio:
            assert audio.getnchannels() == 2
            assert audio.getnframes() == 44100
    assert original.read_bytes() == before
    assert "../Original.wav" in playlist.read_text()

    assert player.apply_track_repair(key, account()) == {"path": "Original.flac"}
    assert player.apply_track_repair(key, account()) == {"path": "Original.flac"}
    assert not original.exists()
    assert "../Original.flac" in playlist.read_text()
    with db.db_conn() as conn:
        entry = conn.execute("SELECT id, quarantine_path FROM upgrade_quarantine").fetchone()
    assert Path(entry[1]).read_bytes() == before
    assert upgrades.restore_from_quarantine(None, entry[0])["status"] == "restored"
    assert original.read_bytes() == before
    assert "../Original.wav" in playlist.read_text()


def test_stale_original_and_wrong_account_cannot_apply(repair):
    original, workers = repair
    key = _prepare(original, workers)
    with pytest.raises(HTTPException) as failure:
        player.track_repair_state(key, account("someone-else"))
    assert failure.value.status_code == 404
    with pytest.raises(HTTPException) as failure:
        player.search_track_repair(TrackRepairSearch(path=original.name), account("listener", "peon"))
    assert failure.value.status_code == 403
    _tone(original, 4000)
    modified = original.read_bytes()
    with pytest.raises(HTTPException) as failure:
        player.apply_track_repair(key, account())
    assert failure.value.status_code == 409
    assert original.read_bytes() == modified
    assert not original.with_suffix(".flac").exists()
    task = track_repair.get(None, original.parent, key)
    staging = task.directory
    player.discard_track_repair(key, account())
    assert not staging.exists()


def test_a_change_time_bump_alone_is_not_a_changed_original(tmp_path):
    """On an SMB share reading a file moves its ctime, and the repair hashes the
    original before staging, so a ctime in the signature failed every first try
    with "The original changed". chmod bumps ctime the same way here."""
    import os
    import time
    from library.track_repair import _signature

    track = tmp_path / "song.flac"
    track.write_bytes(b"fLaC" + b"\0" * 64)
    before = _signature(track)
    time.sleep(0.01)
    os.chmod(track, 0o600)
    assert _signature(track) == before
    track.write_bytes(b"fLaC" + b"\1" * 64)
    assert _signature(track) != before
