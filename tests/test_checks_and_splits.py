"""
Unit tests for downloads/checks.py (integrity probe, blacklist writes, watched
swap match) and the long-form split worker's library behaviour.

No network, no container: ffprobe/ffmpeg/yt-dlp are faked and the database is an
in-memory sqlite.
"""

import json
import os
import sqlite3
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from downloads import checks  # noqa: E402


# ---------------------------------------------------------------------------
# _validate_audio_integrity
# ---------------------------------------------------------------------------

def _fake_ffprobe(monkeypatch, streams, duration="215.3"):
    payload = {"streams": streams, "format": {"duration": duration, "start_time": "0.0"}}
    monkeypatch.setattr(
        checks.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr=""),
    )
    monkeypatch.setattr(checks, "_check_mid_track_silence", lambda *_a: None)
    monkeypatch.setattr(checks, "verify_length", lambda _p, **_: (True, "", float(duration)))


@pytest.fixture
def audio_file(tmp_path):
    path = tmp_path / "track.flac"
    path.write_bytes(b"not really audio, ffprobe is a fake")
    return path


def test_integrity_passes_audio_with_embedded_cover_art(monkeypatch, audio_file):
    _fake_ffprobe(monkeypatch, [
        {"codec_type": "audio", "codec_name": "flac", "duration": "215.3"},
        {"codec_type": "video", "codec_name": "mjpeg"},
    ])
    assert checks._validate_audio_integrity(audio_file) == (True, "", 215.3)


@pytest.mark.parametrize("codec", ["mjpeg", "png", "h264"])
def test_integrity_rejects_a_file_with_no_audio_stream(monkeypatch, audio_file, codec):
    _fake_ffprobe(monkeypatch, [{"codec_type": "video", "codec_name": codec}])
    ok, reason, _ = checks._validate_audio_integrity(audio_file)
    assert not ok
    assert reason == "No audio stream found"


def test_integrity_rejects_a_stream_with_a_codec_but_no_type(monkeypatch, audio_file):
    _fake_ffprobe(monkeypatch, [{"codec_name": "mp3"}])
    assert checks._validate_audio_integrity(audio_file)[0] is False


# ---------------------------------------------------------------------------
# _note_blacklist_entry
# ---------------------------------------------------------------------------

@pytest.fixture
def blacklist_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE blacklist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id TEXT, uploader TEXT, source TEXT,
            reason TEXT, note TEXT, job_id TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        )
    """)

    @contextmanager
    def fake_db_conn():
        yield conn

    monkeypatch.setattr(checks, "db_conn", fake_db_conn)
    return conn


def _rows(conn):
    return conn.execute(
        "SELECT video_id, uploader, source, reason, note, job_id FROM blacklist ORDER BY id"
    ).fetchall()


def test_blacklist_video_is_inserted_then_updated_in_place(blacklist_db):
    checks._note_blacklist_entry(source="YouTube", reason="preview", note="first",
                                 job_id="job-1", video_id=" abc123 ", uploader="Some Channel")
    checks._note_blacklist_entry(source="youtube", reason="silence", note="second", video_id="abc123")
    # job_id survives a later write that does not supply one.
    assert _rows(blacklist_db) == [("abc123", "Some Channel", "youtube", "silence", "second", "job-1")]


def test_blacklist_video_ids_are_per_source(blacklist_db):
    checks._note_blacklist_entry(source="youtube", reason="r", note="n", video_id="same")
    checks._note_blacklist_entry(source="soundcloud", reason="r", note="n", video_id="same")
    assert len(_rows(blacklist_db)) == 2


def test_blacklist_uploader_only_matches_case_insensitively(blacklist_db):
    checks._note_blacklist_entry(source="youtube", reason="a", note="one", uploader="Fan Channel")
    checks._note_blacklist_entry(source="youtube", reason="b", note="two", uploader="FAN CHANNEL")
    assert _rows(blacklist_db) == [(None, "Fan Channel", "youtube", "b", "two", None)]


def test_blacklist_uploader_entry_is_not_a_video_entry(blacklist_db):
    checks._note_blacklist_entry(source="youtube", reason="r", note="n", video_id="vid1", uploader="Chan")
    checks._note_blacklist_entry(source="youtube", reason="r", note="n", uploader="Chan")
    assert len(_rows(blacklist_db)) == 2


def test_blacklist_with_nothing_to_identify_writes_nothing(blacklist_db):
    checks._note_blacklist_entry(source="youtube", reason="r", note="n", video_id="  ", uploader="")
    assert _rows(blacklist_db) == []


# ---------------------------------------------------------------------------
# _watched_track_matches_expected, swap detection
# ---------------------------------------------------------------------------

def test_watched_match_accepts_swapped_artist_and_title():
    assert checks._watched_track_matches_expected("Daft Punk", "Around The World",
                                                  "Around The World", "Daft Punk")


def test_watched_match_swap_survives_decoration():
    assert checks._watched_track_matches_expected("Daft Punk", "Around The World (Remastered)",
                                                  "Around the World [Official Audio]", "DAFT PUNK")


def test_watched_match_still_rejects_a_different_track():
    assert not checks._watched_track_matches_expected("Daft Punk", "Around The World",
                                                      "Moby", "Porcelain")


def test_watched_match_works_for_cyrillic_titles():
    """An ASCII-only squash left both sides empty, and the guard against empty
    titles then reported every Cyrillic watched track as a mismatch."""
    assert checks._watched_track_matches_expected("Молчат Дома", "Фильмы",
                                                  "Молчат Дома", "Фильмы")
    assert not checks._watched_track_matches_expected("Молчат Дома", "Фильмы",
                                                      "Молчат Дома", "Судно")


# ---------------------------------------------------------------------------
# process_longform_split: folder naming, no clobbering, indexing
# ---------------------------------------------------------------------------

@pytest.fixture
def split_env(monkeypatch, tmp_path):
    from downloads import staging, naming
    from ingest import longform_split as ls

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE longform_splits (
            id TEXT PRIMARY KEY, source_url TEXT, video_id TEXT, video_title TEXT,
            album_artist TEXT, override_dir TEXT, status TEXT, detected_via TEXT,
            total_segments INTEGER DEFAULT 0, completed_segments INTEGER DEFAULT 0,
            failed_segments INTEGER DEFAULT 0, master_staging_path TEXT,
            cancel_requested INTEGER DEFAULT 0, user_id TEXT, error TEXT,
            created_at TEXT, progress_at TEXT, completed_at TEXT
        );
        CREATE TABLE longform_split_segments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, split_id TEXT, segment_index INTEGER,
            start_seconds REAL, end_seconds REAL, title TEXT, artist TEXT,
            status TEXT DEFAULT 'pending', final_path TEXT, error TEXT
        );
    """)

    @contextmanager
    def fake_db_conn():
        yield conn

    albums = tmp_path / "Albums"
    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    indexed = []
    cuts = []

    def fake_staging(name, user_id=None):
        path = staging_root / name
        path.mkdir(exist_ok=True)
        return path

    def fake_ytdlp(cmd, *_a, **_k):
        out = next(c for c in cmd if "master." in c)
        open(out.replace("%(ext)s", "m4a"), "wb").write(b"master")
        return SimpleNamespace(returncode=0), False

    def fake_run(cmd, *_a, **_k):
        out = cmd[-1]
        cuts.append(out)
        with open(out, "wb") as fh:
            fh.write(b"fresh cut")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(ls, "db_conn", fake_db_conn)
    monkeypatch.setattr(ls, "get_albums_dir", lambda user_id=None: albums)
    monkeypatch.setattr(ls, "_run_ytdlp_json", lambda *a, **k: {})
    monkeypatch.setattr(ls, "run_ytdlp_with_retries", fake_ytdlp)
    monkeypatch.setattr(ls, "_ytdlp_base_args", lambda *_a, **_k: [])
    monkeypatch.setattr(ls.subprocess, "run", fake_run)
    monkeypatch.setattr(ls, "apply_metadata_to_file", lambda *a, **k: None)
    monkeypatch.setattr(staging, "set_file_permissions", lambda *_a, **_k: None)
    monkeypatch.setattr(ls.library_index, "index_file", lambda path: indexed.append(str(path)) or True)
    monkeypatch.setattr(staging, "_make_staging_dir", fake_staging)
    monkeypatch.setattr("downloads.checks._validate_audio_integrity", lambda p, **_: (True, "", 60.0))
    monkeypatch.setattr("downloads.audio.probe_audio_quality", lambda *a, **k: ("FLAC", None))
    monkeypatch.setattr("downloads.ytdlp_command._extract_source_format_from_info", lambda info: ("opus", 128))
    for name in ("trigger_navidrome_scan", "trigger_jellyfin_scan", "trigger_plex_scan"):
        monkeypatch.setattr(f"downloads.media_servers.{name}", lambda **_k: None)

    def seed(split_id="split-1", title="Deep Mix CD1", artist="Red Jerry", segments=2):
        conn.execute(
            "INSERT INTO longform_splits (id, source_url, video_title, album_artist, status, total_segments) "
            "VALUES (?, 'https://example.invalid/v', ?, ?, 'pending', ?)",
            (split_id, title, artist, segments),
        )
        for i in range(segments):
            conn.execute(
                "INSERT INTO longform_split_segments (split_id, segment_index, start_seconds, end_seconds, title) "
                "VALUES (?, ?, ?, ?, ?)",
                (split_id, i, i * 60.0, (i + 1) * 60.0, f"Track {i + 1}"),
            )
        conn.commit()
        return split_id

    return SimpleNamespace(ls=ls, conn=conn, albums=albums, indexed=indexed, cuts=cuts,
                           seed=seed, naming=naming)


def test_split_lands_in_a_plain_album_folder_and_indexes_each_cut(split_env):
    env = split_env
    env.ls.process_longform_split(env.seed())

    album_dir = env.albums / "Red Jerry" / "Deep Mix CD1"
    assert sorted(p.name for p in album_dir.glob("*.flac")) == ["01 - Track 1.flac", "02 - Track 2.flac"]
    assert sorted(env.indexed) == sorted(str(p) for p in album_dir.glob("*.flac"))
    # Cuts were made in staging, never straight into the library.
    assert all(str(env.albums) not in c for c in env.cuts)
    split = env.conn.execute("SELECT status, completed_segments FROM longform_splits").fetchone()
    assert (split["status"], split["completed_segments"]) == ("completed", 2)


def test_split_reuses_an_existing_year_folder(split_env):
    env = split_env
    existing = env.albums / "Red Jerry" / "Deep Mix CD1 (2001)"
    existing.mkdir(parents=True)
    env.ls.process_longform_split(env.seed())

    assert (existing / "01 - Track 1.flac").exists()
    assert not (env.albums / "Red Jerry" / "Deep Mix CD1").exists()


def test_split_year_setting_does_not_invent_a_year(split_env, monkeypatch):
    # A video carries no release year, so album_folder_year has nothing to add.
    env = split_env
    monkeypatch.setattr(env.naming, "get_setting_bool", lambda *a, **k: True)
    env.ls.process_longform_split(env.seed())
    assert (env.albums / "Red Jerry" / "Deep Mix CD1" / "01 - Track 1.flac").exists()


def test_split_rerun_leaves_existing_cuts_alone(split_env):
    env = split_env
    album_dir = env.albums / "Red Jerry" / "Deep Mix CD1"
    album_dir.mkdir(parents=True)
    kept = album_dir / "01 - Track 1.flac"
    kept.write_bytes(b"retagged by hand, do not touch")

    env.ls.process_longform_split(env.seed())

    assert kept.read_bytes() == b"retagged by hand, do not touch"
    assert (album_dir / "02 - Track 2.flac").read_bytes() == b"fresh cut"
    assert env.indexed == [str(album_dir / "02 - Track 2.flac")]
    assert len(env.cuts) == 1  # the skipped one was not even cut

    segs = env.conn.execute("SELECT status, final_path FROM longform_split_segments ORDER BY segment_index").fetchall()
    assert [s["status"] for s in segs] == ["skipped", "completed"]
    assert segs[0]["final_path"] == str(kept)
    split = env.conn.execute("SELECT status, completed_segments, failed_segments FROM longform_splits").fetchone()
    assert (split["status"], split["completed_segments"], split["failed_segments"]) == ("completed", 2, 0)
