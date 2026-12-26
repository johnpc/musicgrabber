"""
Unit tests for the track-upgrades scan (Phase 1).

Pure unit tests, no running MusicGrabber and no DB needed. The tier logic is
pure; target_tier reads settings, so we monkeypatch the setting getters; the
tag round-trip generates tiny real audio files with ffmpeg and checks our
SOURCE/SOURCE_QUALITY markers survive apply_metadata_to_file -> probe_file.
"""

import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from library import library_index
from library import upgrades
from library.upgrades import (
    tier_of,
    target_tier,
    upgrade_output_profile,
    probe_file,
    _kbps_to_tier,
    _setting_to_kbps,
    _estimate_result_tier,
    effective_tier,
    content_sha256,
    list_quarantine,
    restore_from_quarantine,
    delete_quarantine_entry,
    delete_orphaned_quarantine_file,
    TIER_LOSSLESS,
    TIER_LOSSY_320,
    TIER_LOSSY_256,
    TIER_LOSSY_192,
    TIER_LOSSY_128,
)
from metadata.tags import apply_metadata_to_file


# --- tier_of -----------------------------------------------------------------

@pytest.mark.parametrize("codec", ["flac", "FLAC", "alac", "wav", "wavpack"])
def test_lossless_codecs_are_top_tier(codec):
    assert tier_of(codec, 0) == TIER_LOSSLESS


@pytest.mark.parametrize("bitrate,expected", [
    (320, TIER_LOSSY_320),
    (300, TIER_LOSSY_320),
    (299, TIER_LOSSY_256),
    (256, TIER_LOSSY_256),
    (245, TIER_LOSSY_256),
    (240, TIER_LOSSY_256),
    (239, TIER_LOSSY_192),
    (192, TIER_LOSSY_192),
    (190, TIER_LOSSY_192),
    (170, TIER_LOSSY_192),
    (169, TIER_LOSSY_128),
    (128, TIER_LOSSY_128),
    (64, TIER_LOSSY_128),
])
def test_lossy_bitrate_buckets(bitrate, expected):
    assert tier_of("mp3", bitrate) == expected
    assert _kbps_to_tier(bitrate) == expected


def test_lossless_outranks_every_lossy():
    for br in (128, 192, 256, 320):
        assert tier_of("flac", 0) > tier_of("mp3", br)


# --- _setting_to_kbps --------------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    ("v0", 245),
    ("v2", 190),
    ("320k", 320),
    ("256", 256),
    ("192k", 192),
    ("lossless", None),
    ("0", None),
    ("", None),
])
def test_setting_to_kbps(value, expected):
    assert _setting_to_kbps(value) == expected


# --- target_tier (settings-derived, no separate knob) ------------------------

def _patch_settings(monkeypatch, values):
    monkeypatch.setattr(upgrades, "get_setting_bool",
                        lambda k, d=False, user_id=None: values.get(k, d))
    monkeypatch.setattr(upgrades, "get_setting",
                        lambda k, d="", user_id=None: values.get(k, d))


def test_target_tier_conversion_uses_selected_format(monkeypatch):
    _patch_settings(monkeypatch, {"default_convert_audio": True,
                                  "audio_format": "opus", "opus_bitrate": "256k"})
    assert target_tier() == TIER_LOSSY_256


def test_target_tier_flac_format_is_lossless(monkeypatch):
    _patch_settings(monkeypatch, {"default_convert_audio": False, "audio_format": "flac"})
    assert target_tier() == TIER_LOSSLESS


def test_target_tier_alac_is_lossless(monkeypatch):
    _patch_settings(monkeypatch, {"default_convert_audio": False, "audio_format": "alac",
                                  "alac_bitrate": "lossless"})
    assert target_tier() == TIER_LOSSLESS


def test_target_tier_mp3_320(monkeypatch):
    _patch_settings(monkeypatch, {"default_convert_audio": False, "audio_format": "mp3",
                                  "mp3_bitrate": "320"})
    assert target_tier() == TIER_LOSSY_320


def test_target_tier_mp3_v2_default(monkeypatch):
    _patch_settings(monkeypatch, {"default_convert_audio": False, "audio_format": "mp3",
                                  "mp3_bitrate": "v2"})
    assert target_tier() == TIER_LOSSY_192


def test_target_tier_opus_320(monkeypatch):
    _patch_settings(monkeypatch, {"default_convert_audio": False, "audio_format": "opus",
                                  "opus_bitrate": "320k"})
    assert target_tier() == TIER_LOSSY_320


def test_upgrade_output_profile_makes_lossy_conversion_explicit(monkeypatch):
    _patch_settings(monkeypatch, {"default_convert_audio": True,
                                  "audio_format": "opus", "opus_bitrate": "256k"})
    assert upgrade_output_profile() == {
        "upgrade_conversion_enabled": True,
        "upgrade_output_format": "opus",
        "upgrade_output_label": "Opus 256 kbps",
    }


def test_upgrade_output_profile_describes_mp3_vbr(monkeypatch):
    _patch_settings(monkeypatch, {"default_convert_audio": True,
                                  "audio_format": "mp3", "mp3_bitrate": "v2"})
    assert upgrade_output_profile()["upgrade_output_label"] == "MP3 V2 (~190 kbps)"


def test_upgrade_output_profile_distinguishes_lossy_aac_from_alac(monkeypatch):
    _patch_settings(monkeypatch, {"default_convert_audio": True,
                                  "audio_format": "alac", "alac_bitrate": "192k"})
    assert upgrade_output_profile()["upgrade_output_label"] == "AAC 192 kbps (.m4a)"


def test_upgrade_output_profile_says_when_conversion_is_off(monkeypatch):
    _patch_settings(monkeypatch, {"default_convert_audio": False,
                                  "audio_format": "opus", "opus_bitrate": "256k"})
    assert upgrade_output_profile() == {
        "upgrade_conversion_enabled": False,
        "upgrade_output_format": None,
        "upgrade_output_label": "Keep source format",
    }


def test_below_target_flagging(monkeypatch):
    # Lossless target: a 128 MP3 is below, a FLAC is not.
    _patch_settings(monkeypatch, {"default_convert_audio": True, "audio_format": "flac"})
    tgt = target_tier()
    assert tier_of("mp3", 128) < tgt
    assert tier_of("flac", 0) >= tgt


# --- effective_tier (sees through a lossless container around lossy audio) ---

def test_effective_tier_genuine_flac_is_lossless():
    assert effective_tier("flac", 0, "FLAC 44.1kHz 16bit") == TIER_LOSSLESS
    assert effective_tier("flac", 0, None) == TIER_LOSSLESS


def test_effective_tier_flac_from_lossy_is_tiered_by_origin():
    # The crux: a YouTube grab converted to FLAC must be flagged as lossy.
    assert effective_tier("flac", 0, "FLAC (from OPUS 130kbps)") == TIER_LOSSY_128
    assert effective_tier("flac", 0, "FLAC (from MP3 320kbps)") == TIER_LOSSY_320
    assert effective_tier("alac", 0, "ALAC (from AAC 256kbps)") == TIER_LOSSY_256


def test_effective_tier_prefers_structured_lossless_provenance():
    # A stale/ambiguous display label must not demote a source explicitly recorded as FLAC.
    assert effective_tier(
        "flac", 622, "FLAC (from UNKNOWN 622kbps)", "FLAC", 622
    ) == TIER_LOSSLESS


def test_effective_tier_uses_structured_lossy_provenance():
    assert effective_tier(
        "flac", 622, "FLAC 44.1kHz 16bit", "MP3", 128
    ) == TIER_LOSSY_128


def test_effective_tier_lossy_transcode_is_capped_by_input_and_output():
    assert effective_tier(
        "opus", 256, "OPUS 256kbps (from MP3 128kbps)", "MP3", 128
    ) == TIER_LOSSY_128
    assert effective_tier(
        "opus", 128, "OPUS 128kbps (from MP3 320kbps)", "MP3", 320
    ) == TIER_LOSSY_128


def test_effective_tier_flac_from_lossy_no_bitrate_defaults_mid():
    assert effective_tier("flac", 0, "FLAC (from AAC)") == TIER_LOSSY_192


def test_effective_tier_lossy_falls_back_to_source_quality_kbps():
    # Opus often reports bitrate 0 via mutagen; lean on SOURCE_QUALITY.
    assert effective_tier("opus", 0, "OPUS 130kbps") == TIER_LOSSY_128
    assert effective_tier("mp3", 320, "MP3 320kbps") == TIER_LOSSY_320


# --- _estimate_result_tier (verified vs needs-download) ----------------------

@pytest.mark.parametrize("quality, tier", [
    # Older saved candidates say LOSSLESS or "FLAC, 320kbps grade"; the FLAC route
    # serves genuine lossless again (2026-12-14), so all of them rank as lossless.
    ("FLAC", TIER_LOSSLESS), ("FLAC, 320kbps grade", TIER_LOSSLESS), ("LOSSLESS", TIER_LOSSLESS),
    ("HI_RES_LOSSLESS", TIER_LOSSLESS),
    ("AAC 320kbps", TIER_LOSSY_320), ("MP3 320kbps", TIER_LOSSY_320), ("HIGH", TIER_LOSSY_320),
])
def test_estimate_monochrome_ranks_its_route(quality, tier):
    estimated, verified = _estimate_result_tier({"source": "monochrome", "quality": quality})
    assert estimated == tier and verified is True


def test_estimate_soulseek_flac_is_lossless_but_unverified():
    tier, verified = _estimate_result_tier({"source": "soulseek", "quality": "FLAC"})
    assert tier == TIER_LOSSLESS and verified is False


def test_estimate_soulseek_bitrate_parsed():
    tier, verified = _estimate_result_tier({"source": "soulseek", "quality": "320 kbps MP3"})
    assert tier == TIER_LOSSY_320 and verified is False


def test_estimate_youtube_low_and_unverified():
    tier, verified = _estimate_result_tier({"source": "youtube", "quality": None})
    assert tier == TIER_LOSSY_192 and verified is False


# --- tag round-trip (SOURCE eligibility marker survives, all formats) --------

_FFMPEG = shutil.which("ffmpeg")

_FORMATS = [
    ("flac", ["-c:a", "flac"], "flac"),
    ("mp3", ["-c:a", "libmp3lame", "-b:a", "128k"], "mp3"),
    ("m4a", ["-c:a", "aac", "-b:a", "256k"], "aac"),
    ("opus", ["-c:a", "libopus", "-b:a", "128k"], "opus"),
    ("ogg", ["-c:a", "libvorbis", "-q:a", "3"], "vorbis"),
]


def _gen(path, args):
    subprocess.run(
        ["ffmpeg", "-v", "quiet", "-y", "-f", "lavfi",
         "-i", "sine=frequency=440:duration=2"] + args + [str(path)],
        check=True,
    )


@pytest.mark.skipif(_FFMPEG is None, reason="ffmpeg not available")
@pytest.mark.parametrize("ext,args,expected_codec", _FORMATS)
def test_source_tag_roundtrip(tmp_path, ext, args, expected_codec):
    p = tmp_path / f"track.{ext}"
    _gen(p, args)
    apply_metadata_to_file(p, "Artist X", "Title Y",
                           source="monochrome", source_quality="FLAC 44.1kHz 16bit")
    info = probe_file(p)
    assert info is not None
    assert info["source"] == "monochrome"
    assert info["artist"] == "Artist X"
    assert info["title"] == "Title Y"
    assert info["codec"] == expected_codec
    assert info["file_id"]
    assert info["source_codec"] == "FLAC"


@pytest.mark.skipif(_FFMPEG is None, reason="ffmpeg not available")
def test_untagged_file_is_ineligible(tmp_path):
    # No SOURCE tag => not ours => probe reports no source => scan skips it.
    p = tmp_path / "users_own.flac"
    _gen(p, ["-c:a", "flac"])
    info = probe_file(p)
    assert info is not None
    assert info["source"] is None


@pytest.mark.skipif(_FFMPEG is None, reason="ffmpeg not available")
def test_source_quality_does_not_clobber_when_not_provided(tmp_path):
    # Re-tagging without source must preserve an existing SOURCE marker.
    p = tmp_path / "track.flac"
    _gen(p, ["-c:a", "flac"])
    apply_metadata_to_file(p, "A", "B", source="youtube")
    apply_metadata_to_file(p, "A", "B Renamed")  # no source passed
    assert probe_file(p)["source"] == "youtube"


@pytest.mark.skipif(_FFMPEG is None, reason="ffmpeg not available")
def test_transcode_origin_tags_roundtrip(tmp_path):
    p = tmp_path / "track.opus"
    _gen(p, ["-c:a", "libopus", "-b:a", "256k"])
    apply_metadata_to_file(
        p, "A", "B", source="youtube",
        source_quality="OPUS 320kbps (from MP3 128kbps)",
    )
    info = probe_file(p)
    assert info["source_codec"] == "MP3"
    assert info["source_bitrate_kbps"] == 128
    assert effective_tier(
        info["codec"],
        info["bitrate_kbps"],
        info["source_quality"],
        info["source_codec"],
        info["source_bitrate_kbps"],
    ) == TIER_LOSSY_128


@pytest.mark.skipif(_FFMPEG is None, reason="ffmpeg not available")
def test_content_hash_detects_same_path_replacement(tmp_path):
    p = tmp_path / "track.flac"
    _gen(p, ["-c:a", "flac"])
    before = content_sha256(p)
    _gen(p, ["-c:a", "flac", "-af", "volume=0.5"])
    assert content_sha256(p) != before


# --- Quarantine management (restore / delete) ---------------------------------

def _setup_quarantine_db(monkeypatch):
    """In-memory sqlite with just the upgrade_quarantine table, wired to upgrades.db_conn."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE upgrade_quarantine (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL DEFAULT '',
            quarantine_path TEXT NOT NULL,
            original_path TEXT NOT NULL,
            replaced_by_path TEXT NOT NULL,
            artist TEXT,
            title TEXT,
            file_size INTEGER,
            quarantined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    @contextmanager
    def fake_db_conn():
        yield conn

    monkeypatch.setattr(upgrades, "db_conn", fake_db_conn)
    monkeypatch.setattr(upgrades, "scan_user_library", lambda user_id=None: None)
    return conn


def test_list_quarantine_scopes_to_the_requesting_user(monkeypatch):
    conn = _setup_quarantine_db(monkeypatch)
    conn.execute(
        "INSERT INTO upgrade_quarantine (user_id, quarantine_path, original_path, replaced_by_path, artist, title) "
        "VALUES (?,?,?,?,?,?)",
        ("alice", "/data/.upgrade_quarantine/1__a.mp3", "/music/a.mp3", "/music/a.flac", "A", "A Song"),
    )
    conn.execute(
        "INSERT INTO upgrade_quarantine (user_id, quarantine_path, original_path, replaced_by_path, artist, title) "
        "VALUES (?,?,?,?,?,?)",
        ("bob", "/data/.upgrade_quarantine/2__b.mp3", "/music/b.mp3", "/music/b.flac", "B", "B Song"),
    )
    conn.commit()

    alice_items = list_quarantine("alice")
    assert len(alice_items) == 1
    assert alice_items[0]["artist"] == "A"

    admin_items = list_quarantine("alice", is_admin=True)
    assert {i["artist"] for i in admin_items} == {"A", "B"}


def test_list_quarantine_admin_surfaces_untracked_files_as_delete_only(monkeypatch, tmp_path):
    qdir = tmp_path / ".upgrade_quarantine"
    qdir.mkdir()
    monkeypatch.setattr(upgrades, "_quarantine_dir", lambda: qdir)
    (qdir / "20260101000000__Orphan Track.mp3").write_bytes(b"data")
    _setup_quarantine_db(monkeypatch)

    assert list_quarantine("alice") == []

    admin_items = list_quarantine("alice", is_admin=True)
    assert len(admin_items) == 1
    assert admin_items[0]["restorable"] is False
    assert admin_items[0]["title"] == "Orphan Track.mp3"


def test_restore_from_quarantine_swaps_files_and_bumps_the_replacement(monkeypatch, tmp_path):
    qdir = tmp_path / ".upgrade_quarantine"
    qdir.mkdir()
    monkeypatch.setattr(upgrades, "_quarantine_dir", lambda: qdir)
    conn = _setup_quarantine_db(monkeypatch)

    original = tmp_path / "music" / "Artist" / "Song.mp3"
    original.parent.mkdir(parents=True)
    replaced_by = tmp_path / "music" / "Artist" / "Song.flac"
    quarantined = qdir / "20260101000000__Song.mp3"
    quarantined.write_bytes(b"old mp3 bytes")
    replaced_by.write_bytes(b"new flac bytes")

    conn.execute(
        "INSERT INTO upgrade_quarantine (user_id, quarantine_path, original_path, replaced_by_path, artist, title) "
        "VALUES (?,?,?,?,?,?)",
        ("alice", str(quarantined), str(original), str(replaced_by), "Artist", "Song"),
    )
    conn.commit()
    entry_id = conn.execute("SELECT id FROM upgrade_quarantine").fetchone()["id"]

    result = restore_from_quarantine("alice", entry_id)

    assert result["status"] == "restored"
    assert original.exists() and original.read_bytes() == b"old mp3 bytes"
    assert not replaced_by.exists()
    assert not quarantined.exists()

    rows = conn.execute("SELECT * FROM upgrade_quarantine").fetchall()
    assert len(rows) == 1, "the restored row should be gone, replaced by one for the bumped file"
    bumped = rows[0]
    assert bumped["original_path"] == str(replaced_by)
    assert Path(bumped["quarantine_path"]).read_bytes() == b"new flac bytes"


def test_restore_from_quarantine_rejects_other_users_entry(monkeypatch, tmp_path):
    qdir = tmp_path / ".upgrade_quarantine"
    qdir.mkdir()
    monkeypatch.setattr(upgrades, "_quarantine_dir", lambda: qdir)
    conn = _setup_quarantine_db(monkeypatch)
    conn.execute(
        "INSERT INTO upgrade_quarantine (user_id, quarantine_path, original_path, replaced_by_path) "
        "VALUES (?,?,?,?)",
        ("alice", str(qdir / "x.mp3"), str(tmp_path / "x.mp3"), str(tmp_path / "x.flac")),
    )
    conn.commit()
    entry_id = conn.execute("SELECT id FROM upgrade_quarantine").fetchone()["id"]

    result = restore_from_quarantine("bob", entry_id)
    assert result["status"] == "error"
    assert result["reason"] == "Quarantine entry not found"


def test_restore_from_quarantine_cleans_up_row_when_file_already_gone(monkeypatch, tmp_path):
    qdir = tmp_path / ".upgrade_quarantine"
    qdir.mkdir()
    monkeypatch.setattr(upgrades, "_quarantine_dir", lambda: qdir)
    conn = _setup_quarantine_db(monkeypatch)
    conn.execute(
        "INSERT INTO upgrade_quarantine (user_id, quarantine_path, original_path, replaced_by_path) "
        "VALUES (?,?,?,?)",
        ("alice", str(qdir / "gone.mp3"), str(tmp_path / "x.mp3"), str(tmp_path / "x.flac")),
    )
    conn.commit()
    entry_id = conn.execute("SELECT id FROM upgrade_quarantine").fetchone()["id"]

    result = restore_from_quarantine("alice", entry_id)

    assert result["status"] == "error"
    assert conn.execute("SELECT * FROM upgrade_quarantine").fetchall() == []


def test_delete_quarantine_entry_removes_file_and_row(monkeypatch, tmp_path):
    qdir = tmp_path / ".upgrade_quarantine"
    qdir.mkdir()
    monkeypatch.setattr(upgrades, "_quarantine_dir", lambda: qdir)
    conn = _setup_quarantine_db(monkeypatch)
    f = qdir / "delete_me.mp3"
    f.write_bytes(b"junk")
    conn.execute(
        "INSERT INTO upgrade_quarantine (user_id, quarantine_path, original_path, replaced_by_path) "
        "VALUES (?,?,?,?)",
        ("alice", str(f), str(tmp_path / "x.mp3"), str(tmp_path / "x.flac")),
    )
    conn.commit()
    entry_id = conn.execute("SELECT id FROM upgrade_quarantine").fetchone()["id"]

    result = delete_quarantine_entry("alice", entry_id)

    assert result["status"] == "deleted"
    assert not f.exists()
    assert conn.execute("SELECT * FROM upgrade_quarantine").fetchall() == []


def test_delete_orphaned_quarantine_file_refuses_path_traversal(tmp_path, monkeypatch):
    qdir = tmp_path / ".upgrade_quarantine"
    qdir.mkdir()
    monkeypatch.setattr(upgrades, "_quarantine_dir", lambda: qdir)
    secret = tmp_path / "secret.txt"
    secret.write_text("do not delete me")

    result = delete_orphaned_quarantine_file("../secret.txt")

    assert result["status"] == "error"
    assert secret.exists()


def test_delete_orphaned_quarantine_file_deletes_a_real_orphan(tmp_path, monkeypatch):
    qdir = tmp_path / ".upgrade_quarantine"
    qdir.mkdir()
    monkeypatch.setattr(upgrades, "_quarantine_dir", lambda: qdir)
    f = qdir / "Breakin' Outta Hell.opus"
    f.write_bytes(b"junk")

    result = delete_orphaned_quarantine_file(f.name)

    assert result["status"] == "deleted"
    assert not f.exists()


# --- Scan change detection (size + mtime gating) -------------------------------

_CANDIDATES_DDL = """
    CREATE TABLE upgrade_candidates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL DEFAULT '',
        path TEXT NOT NULL,
        mtime REAL,
        file_size INTEGER,
        codec TEXT,
        bitrate_kbps INTEGER,
        duration REAL,
        file_tier INTEGER,
        target_tier INTEGER,
        below_target INTEGER DEFAULT 0,
        source TEXT,
        artist TEXT,
        title TEXT,
        dismissed INTEGER DEFAULT 0,
        dismissed_mtime REAL,
        upgrade_state TEXT DEFAULT 'none',
        last_scanned TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        file_id TEXT,
        content_sha256 TEXT,
        source_quality TEXT,
        source_codec TEXT,
        source_bitrate_kbps INTEGER,
        album_candidate INTEGER NOT NULL DEFAULT 0,
        album_verified INTEGER NOT NULL DEFAULT 0,
        found_at TIMESTAMP,
        found_searched INTEGER DEFAULT 0,
        found_source TEXT,
        found_quality TEXT,
        found_tier INTEGER,
        found_confidence REAL,
        found_verified INTEGER DEFAULT 0,
        found_video_id TEXT,
        found_source_url TEXT,
        found_slskd_username TEXT,
        found_slskd_filename TEXT,
        found_slskd_size INTEGER,
        upgrade_reason TEXT,
        UNIQUE(user_id, path)
    );
"""


def _setup_scan(monkeypatch, tmp_path, target=TIER_LOSSLESS):
    """Wire scan_user_library to one real file, an in-memory DB, and no disk reads.

    probe_file and content_sha256 are replaced with counters that explode if the
    scan opens a file it had no business opening. That is the entire point of the
    change under test: an unchanged library should cost stat calls and nothing else.
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_CANDIDATES_DDL)

    @contextmanager
    def fake_db_conn():
        yield conn

    track = tmp_path / "Fatboy Slim - Praise You.mp3"
    track.write_bytes(b"not really an mp3, but it has a size and an mtime")

    calls = {"probe": 0, "hash": 0}

    def fake_probe(path):
        calls["probe"] += 1
        return {
            "codec": "mp3", "bitrate_kbps": 128, "duration": 200.0,
            "source": "youtube", "source_quality": None, "source_codec": None,
            "source_bitrate_kbps": 0, "file_id": "fid-1",
            "artist": "Fatboy Slim", "title": "Praise You",
        }

    def fake_hash(path):
        calls["hash"] += 1
        return "deadbeef"

    monkeypatch.setattr(
        library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "library-index.db"
    )
    library_index.reset_for_tests()
    monkeypatch.setattr(upgrades, "db_conn", fake_db_conn)
    monkeypatch.setattr(upgrades, "probe_file", fake_probe)
    monkeypatch.setattr(upgrades, "content_sha256", fake_hash)
    monkeypatch.setattr(upgrades, "get_setting_bool", lambda *a, **kw: True)
    monkeypatch.setattr(upgrades, "target_tier", lambda user_id=None: target)
    monkeypatch.setattr(upgrades, "get_singles_dir", lambda user_id=None: tmp_path)
    monkeypatch.setattr(upgrades, "get_playlists_dir", lambda user_id=None: None)
    monkeypatch.setattr(
        upgrades, "_iter_audio_files", lambda d: iter([(track, track.stat())])
    )
    monkeypatch.setattr(
        upgrades, "_upgrades_still_on", lambda user_id=None: True
    )
    return conn, track, calls


def _seed_cached_row(conn, track, **overrides):
    st = track.stat()
    row = {
        "user_id": "alice", "path": str(track), "mtime": st.st_mtime,
        "file_size": st.st_size, "codec": "mp3", "bitrate_kbps": 128,
        "duration": 200.0, "file_tier": TIER_LOSSY_128, "target_tier": TIER_LOSSLESS,
        "below_target": 1, "source": "youtube", "artist": "Fatboy Slim",
        "title": "Praise You", "dismissed": 0, "dismissed_mtime": None,
        "file_id": "fid-1", "content_sha256": "deadbeef", "source_quality": None,
        "source_codec": None, "source_bitrate_kbps": 0, "found_searched": 1,
        "found_source": "slskd",
    }
    row.update(overrides)
    cols = ", ".join(row)
    conn.execute(
        f"INSERT INTO upgrade_candidates ({cols}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )
    conn.commit()


def test_scan_leaves_unchanged_files_on_disk(monkeypatch, tmp_path):
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    _seed_cached_row(conn, track)

    summary = upgrades.scan_user_library("alice")

    assert calls == {"probe": 0, "hash": 0}
    assert summary["skipped_unchanged"] == 1
    assert summary["eligible"] == 1
    assert summary["below_target"] == 1
    assert summary["scrubbed"] == 0


def test_scan_reprobes_when_mtime_moves(monkeypatch, tmp_path):
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    _seed_cached_row(conn, track, mtime=track.stat().st_mtime - 500)

    summary = upgrades.scan_user_library("alice")

    assert calls == {"probe": 1, "hash": 1}
    assert summary["skipped_unchanged"] == 0


def test_scan_reprobes_when_size_changes(monkeypatch, tmp_path):
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    _seed_cached_row(conn, track, file_size=track.stat().st_size + 1)

    summary = upgrades.scan_user_library("alice")

    assert calls == {"probe": 1, "hash": 1}
    assert summary["skipped_unchanged"] == 0


def test_scan_probes_files_it_has_never_seen(monkeypatch, tmp_path):
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)

    summary = upgrades.scan_user_library("alice")

    assert calls == {"probe": 1, "hash": 1}
    assert summary["skipped_unchanged"] == 0
    assert summary["eligible"] == 1


def test_scan_reranks_unchanged_file_when_target_tier_moves(monkeypatch, tmp_path):
    # The file has not budged, but the user has stopped wanting lossless. The row
    # must follow the new target without anyone opening the file to ask.
    conn, track, calls = _setup_scan(monkeypatch, tmp_path, target=TIER_LOSSY_128)
    _seed_cached_row(conn, track)

    summary = upgrades.scan_user_library("alice")

    assert calls == {"probe": 0, "hash": 0}
    assert summary["below_target"] == 0
    row = conn.execute("SELECT * FROM upgrade_candidates").fetchone()
    assert row["below_target"] == 0
    assert row["target_tier"] == TIER_LOSSY_128
    assert row["file_tier"] == TIER_LOSSY_128


def test_scan_keeps_dismissal_and_search_cache_for_unchanged_file(monkeypatch, tmp_path):
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    _seed_cached_row(conn, track, dismissed=1, dismissed_mtime=track.stat().st_mtime)

    upgrades.scan_user_library("alice")

    row = conn.execute("SELECT * FROM upgrade_candidates").fetchone()
    assert calls["probe"] == 0
    assert row["dismissed"] == 1
    assert row["found_searched"] == 1
    assert row["found_source"] == "slskd"


def test_scan_does_not_scrub_the_row_it_skipped(monkeypatch, tmp_path):
    # An unchanged file still counts as "seen", or the prune at the end of the
    # scan would cheerfully delete the entire library's worth of candidates.
    conn, track, _ = _setup_scan(monkeypatch, tmp_path)
    _seed_cached_row(conn, track)

    upgrades.scan_user_library("alice")

    assert conn.execute("SELECT COUNT(*) FROM upgrade_candidates").fetchone()[0] == 1


def test_scan_reprobes_a_row_too_thin_to_rerank(monkeypatch, tmp_path):
    # Size and mtime match, but a row with no codec cannot be re-ranked from
    # cache, so it has to earn its keep the expensive way.
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    _seed_cached_row(conn, track, codec=None)

    upgrades.scan_user_library("alice")

    assert calls["probe"] == 1


# --- Phase 2: batched writes -------------------------------------------------

def _many_tracks(monkeypatch, tmp_path, count):
    """Point the scan at `count` real files and count the commits it makes."""
    conn, first, calls = _setup_scan(monkeypatch, tmp_path)
    tracks = [first]
    for n in range(1, count):
        extra = tmp_path / f"Fatboy Slim - Track {n:03d}.mp3"
        extra.write_bytes(b"also not really an mp3")
        tracks.append(extra)
    monkeypatch.setattr(
        upgrades,
        "_iter_audio_files",
        lambda d: iter([(t, t.stat()) for t in tracks]),
    )

    calls["commit"] = 0

    class CountingConn:
        """sqlite3.Connection will not let us patch commit, so wrap it instead."""

        def __getattr__(self, name):
            return getattr(conn, name)

        def __setattr__(self, name, value):
            setattr(conn, name, value)

        def commit(self):
            calls["commit"] += 1
            return conn.commit()

    counted = CountingConn()

    @contextmanager
    def counting_db_conn():
        yield counted

    monkeypatch.setattr(upgrades, "db_conn", counting_db_conn)
    return conn, tracks, calls


def test_scan_commits_in_batches_not_once_per_file(monkeypatch, tmp_path):
    """Twenty files used to mean twenty fsyncs. Now it means one."""
    monkeypatch.setattr(upgrades, "UPGRADE_SCAN_WRITE_BATCH", 500)
    conn, tracks, calls = _many_tracks(monkeypatch, tmp_path, 20)

    summary = upgrades.scan_user_library("alice")

    assert summary["eligible"] == 20
    assert calls["commit"] == 1
    assert conn.execute("SELECT COUNT(*) FROM upgrade_candidates").fetchone()[0] == 20


def test_scan_flushes_when_the_batch_fills(monkeypatch, tmp_path):
    monkeypatch.setattr(upgrades, "UPGRADE_SCAN_WRITE_BATCH", 5)
    conn, tracks, calls = _many_tracks(monkeypatch, tmp_path, 12)

    upgrades.scan_user_library("alice")

    # Two full batches of five, then the remaining two on the final flush.
    assert calls["commit"] == 3
    assert conn.execute("SELECT COUNT(*) FROM upgrade_candidates").fetchone()[0] == 12


def test_batched_inserts_still_survive_the_prune(monkeypatch, tmp_path):
    """Deferred inserts must still hand back their row IDs, or the scan eats them.

    The prune deletes every row it did not see. A batched INSERT does not have a
    rowid until it is flushed, so if the flush forgot to collect them the scan
    would insert the user's entire library and then immediately delete it again,
    which would be a memorable bug report.
    """
    monkeypatch.setattr(upgrades, "UPGRADE_SCAN_WRITE_BATCH", 3)
    conn, tracks, _ = _many_tracks(monkeypatch, tmp_path, 7)

    summary = upgrades.scan_user_library("alice")

    assert summary["scrubbed"] == 0
    assert conn.execute("SELECT COUNT(*) FROM upgrade_candidates").fetchone()[0] == 7


def test_cancelled_scan_keeps_the_work_it_had_already_done(monkeypatch, tmp_path):
    """Switching Track Upgrades off mid-scan should not throw away the batch."""
    monkeypatch.setattr(upgrades, "UPGRADE_SCAN_WRITE_BATCH", 500)
    conn, tracks, calls = _many_tracks(monkeypatch, tmp_path, 6)

    remaining = iter([True, True, True, False, False, False])
    monkeypatch.setattr(
        upgrades, "_upgrades_still_on", lambda user_id=None: next(remaining)
    )

    summary = upgrades.scan_user_library("alice")

    assert summary["cancelled"] is True
    assert conn.execute("SELECT COUNT(*) FROM upgrade_candidates").fetchone()[0] == 3


# --- Phase 3d: the index answers instead of the disk -------------------------

def _seed_index(tmp_path, source="youtube"):
    """Index the scan's library as if a reconciliation had already run."""
    library_index.reset_for_tests()
    summary = library_index.reconcile(tmp_path, probe=lambda path: {
        "artist": "Fatboy Slim", "title": "Praise You", "album": None,
        "codec": "mp3", "bitrate_kbps": 128, "duration": 200.0,
        "source": source, "source_quality": None, "source_codec": None,
        "source_bitrate_kbps": 0, "file_id": "fid-1",
    })
    assert summary["walked"] == 1, summary
    return summary


def test_scan_takes_the_indexs_word_that_a_file_is_not_ours(monkeypatch, tmp_path):
    """The 19,874-file case. Not ours, never will be, and now not reopened either."""
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    _seed_index(tmp_path, source=None)

    summary = upgrades.scan_user_library("alice")

    assert calls == {"probe": 0, "hash": 0}
    assert summary["from_index"] == 1
    assert summary["eligible"] == 0
    assert conn.execute("SELECT COUNT(*) FROM upgrade_candidates").fetchone()[0] == 0


def test_scan_builds_a_candidate_row_from_the_index_without_a_probe(monkeypatch, tmp_path):
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    _seed_index(tmp_path)

    summary = upgrades.scan_user_library("alice")

    # The hash still reads the bytes; only files that are genuinely ours pay it,
    # and only until they have a row of their own.
    assert calls == {"probe": 0, "hash": 1}
    assert summary["from_index"] == 1
    assert summary["eligible"] == 1
    row = conn.execute("SELECT * FROM upgrade_candidates").fetchone()
    assert row["codec"] == "mp3"
    assert row["source"] == "youtube"
    assert row["file_id"] == "fid-1"
    assert row["below_target"] == 1


def test_scan_ignores_the_index_once_the_file_has_changed(monkeypatch, tmp_path):
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    _seed_index(tmp_path, source=None)
    track.write_bytes(b"a completely different recording, and a different size too")

    summary = upgrades.scan_user_library("alice")

    assert calls["probe"] == 1
    assert summary["from_index"] == 0


def test_scan_still_probes_when_there_is_no_index_at_all(monkeypatch, tmp_path):
    """An unavailable index must cost exactly the behaviour we had before it."""
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)

    summary = upgrades.scan_user_library("alice")

    assert calls == {"probe": 1, "hash": 1}
    assert summary["from_index"] == 0
    assert summary["eligible"] == 1


def test_a_cached_row_still_beats_the_index_to_it(monkeypatch, tmp_path):
    """No point asking the index about a file we were never going to open."""
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    _seed_index(tmp_path)
    _seed_cached_row(conn, track)

    summary = upgrades.scan_user_library("alice")

    assert calls == {"probe": 0, "hash": 0}
    assert summary["skipped_unchanged"] == 1
    assert summary["from_index"] == 0


def _untagged_flac(monkeypatch, tmp_path, detected):
    """The scan's one file as a FLAC nobody tagged, with or without a lossless check verdict."""
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    monkeypatch.setattr(upgrades, "probe_file", lambda path: {
        "codec": "flac", "bitrate_kbps": 900, "duration": 200.0,
        "source": None, "source_quality": None, "source_codec": None,
        "source_bitrate_kbps": 0, "file_id": None,
        "artist": "Fatboy Slim", "title": "Praise You",
    })
    monkeypatch.setattr(upgrades, "_detected_transcodes",
                        lambda user_id=None: {str(track): "mp3"} if detected else {})
    return conn, track


def test_an_untagged_flac_is_not_ours_to_upgrade(monkeypatch, tmp_path):
    _untagged_flac(monkeypatch, tmp_path, detected=False)
    assert upgrades.scan_user_library("alice")["eligible"] == 0


def test_an_untagged_flac_caught_passing_off_an_mp3_is_offered_an_upgrade(monkeypatch, tmp_path):
    conn, track = _untagged_flac(monkeypatch, tmp_path, detected=True)

    summary = upgrades.scan_user_library("alice")

    assert summary["eligible"] == 1
    assert summary["below_target"] == 1
    row = conn.execute("SELECT file_tier FROM upgrade_candidates WHERE path=?", (str(track),)).fetchone()
    assert row["file_tier"] == TIER_LOSSY_192


def test_the_scan_ignores_verdicts_once_the_check_is_off(monkeypatch, tmp_path):
    monkeypatch.setattr(upgrades.lossless_check, "enabled", lambda: False)
    monkeypatch.setattr(upgrades.lossless_check, "transcodes", lambda root: pytest.fail("asked for verdicts"))
    assert upgrades._detected_transcodes("alice") == {}


def test_upgrade_search_reads_soulseek_artist_not_username(monkeypatch):
    """Every Soulseek FLAC scored 13% and lost to jiosaavn AAC, because the
    candidate's artist was read from 'channel', the peer's username (GitLab #116)."""
    import search.engine
    import sources
    import sources.base

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_CANDIDATES_DDL)
    conn.execute(
        "INSERT INTO upgrade_candidates (id, user_id, path, file_tier, target_tier, below_target,"
        " artist, title, duration) VALUES (1, 'alice', '/m/Black Dog.opus', ?, ?, 1,"
        " 'Led Zeppelin', 'Black Dog', 295)",
        (TIER_LOSSY_128, TIER_LOSSLESS),
    )

    @contextmanager
    def fake_db_conn():
        yield conn

    results = [
        {"source": "jiosaavn", "title": "Black Dog", "artist": "Led Zeppelin",
         "channel": "Led Zeppelin", "quality": "AAC 320kbps", "relevance_score": 300,
         "duration": 295},
        {"source": "soulseek", "title": "Black Dog", "artist": "Led Zeppelin",
         "channel": "flacgoblin", "quality": "FLAC 24bit/96kHz", "relevance_score": 480,
         "duration": 295, "slskd_username": "flacgoblin",
         "slskd_filename": "Led Zeppelin/IV/01 - Black Dog.flac", "slskd_size": 90_000_000},
    ]
    monkeypatch.setattr(upgrades, "db_conn", fake_db_conn)
    monkeypatch.setattr(upgrades, "get_setting_bool", lambda *a, **kw: True)
    # The real sources, so each estimates its own tier, all switched on.
    monkeypatch.setattr(sources, "SOURCES", {sid: sources.get(sid) for sid in ("jiosaavn", "soulseek")})
    monkeypatch.setattr(sources.base, "get_setting_bool", lambda *a, **kw: True)
    monkeypatch.setattr(search.engine, "search_all", lambda *a, **kw: (results, {}))

    found = upgrades.search_candidate("alice", 1, force=True)

    assert found["found_source"] == "soulseek"
    assert found["found_tier"] == TIER_LOSSLESS
    assert found["found_slskd_filename"] == "Led Zeppelin/IV/01 - Black Dog.flac"
    assert found["found_confidence"] >= upgrades.UPGRADE_MATCH_FLOOR


# ---------------------------------------------------------------------------
# Upgrade All says what happened (2026-11-27). A run on Karl's library upgraded
# one of four and left the list looking untouched: one row was a phantom ranked
# from a stale 0 kbps, one a correct rejection retried forever, and one deleted
# mid-run by the rescan the phantom's rejection set off.
# ---------------------------------------------------------------------------

def _candidates_db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_CANDIDATES_DDL)

    @contextmanager
    def fake_db_conn():
        yield conn

    monkeypatch.setattr(upgrades, "db_conn", fake_db_conn)
    monkeypatch.setattr(upgrades, "upgrade_output_profile", lambda user_id=None: {})
    return conn


def _add_proposal(conn, cid, artist, title, **extra):
    row = {"id": cid, "user_id": "alice", "path": f"/m/{artist} - {title}.mp3",
           "codec": "mp3", "bitrate_kbps": 128, "file_tier": TIER_LOSSY_128,
           "target_tier": TIER_LOSSLESS, "below_target": 1, "artist": artist, "title": title,
           "found_searched": 1, "found_source": "soulseek", "found_quality": "FLAC",
           "found_slskd_username": "peer", "found_slskd_filename": f"{artist}/{title}.flac",
           "found_slskd_size": 30_000_000}
    row.update(extra)
    conn.execute(f"INSERT INTO upgrade_candidates ({', '.join(row)}) "
                 f"VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    conn.commit()


def test_album_proposal_is_verified_before_display_and_reused_for_swap(monkeypatch, tmp_path):
    import search.engine

    conn = _candidates_db(monkeypatch)
    original = tmp_path / "Song.flac"
    original.write_bytes(b"original audio")
    _add_proposal(conn, 1, "Artist", "Song", path=str(original), duration=200,
                  codec="flac", album_candidate=1, found_source=None, found_searched=0,
                  content_sha256=upgrades.content_sha256(original))
    info = {"codec": "flac", "bitrate_kbps": 800, "duration": 200, "artist": "Artist", "title": "Song"}
    monkeypatch.setattr(upgrades, "probe_file", lambda path: info)
    monkeypatch.setattr(upgrades, "_album_original_is_flagged", lambda *_: True)
    monkeypatch.setattr(upgrades, "_detected_transcodes", lambda _: {str(original): "mp3"})
    monkeypatch.setattr(upgrades, "_estimate_result_tier", lambda _: (TIER_LOSSLESS, True))
    monkeypatch.setattr(upgrades, "_fpcalc_raw", lambda _: (200, [0] * 60))
    monkeypatch.setattr(upgrades, "_quarantine_dir", lambda: tmp_path / "quarantine")
    monkeypatch.setattr(upgrades.sources, "SOURCES", {})
    monkeypatch.setattr(search.engine, "search_all", lambda *a, **kw: ([
        {"source": "a", "title": "Song", "artist": "Artist", "duration": 200, "video_id": "bad", "relevance_score": 2},
        {"source": "b", "title": "Song", "artist": "Artist", "duration": 200, "video_id": "good", "relevance_score": 1},
    ], {}))
    downloads = []

    def download(_user, row, directory):
        downloads.append(row["found_video_id"])
        path = directory / f"{row['found_video_id']}.flac"
        path.write_bytes(b"candidate audio")
        return path, None

    monkeypatch.setattr(upgrades, "_download_candidate_to_staging", download)
    monkeypatch.setattr(upgrades.lossless_check, "check_download", lambda path: {
        "verdict": "genuine" if path.stem == "good" else "transcode",
    })
    swapped = []

    def swap(_user, current, staged, *_):
        swapped.append(staged.name)
        assert current == original and staged.read_bytes() == b"candidate audio"
        return {"status": "upgraded", "path": str(current), "quarantined": "old.flac"}

    monkeypatch.setattr(upgrades, "swap_staged_audio", swap)

    assert upgrades.perform_upgrade("alice", 1, force=True)["status"] != "upgraded"
    proposal = upgrades.search_candidate("alice", 1, force=True)
    assert proposal["album_verified"] == 1 and proposal["found_source"] == "b"
    assert downloads == ["bad", "good"] and swapped == []
    assert upgrades.perform_upgrade("alice", 1)["status"] == "upgraded"
    assert downloads == ["bad", "good"] and swapped == ["good.flac"]


def test_automatic_album_upgrade_requires_the_setting_at_swap_time(monkeypatch, tmp_path):
    conn = _candidates_db(monkeypatch)
    original = tmp_path / "Song.flac"
    original.write_bytes(b"original audio")
    _add_proposal(conn, 1, "Artist", "Song", path=str(original), album_candidate=1, album_verified=1)
    monkeypatch.setattr(upgrades, "_album_original_is_flagged", lambda *_: True)
    monkeypatch.setattr(upgrades, "_auto_upgrade_albums", lambda *_: False)
    assert upgrades.perform_upgrade("alice", 1, automatic=True)["status"] == "skipped"


def test_album_scan_uses_published_verdicts_and_keeps_unchanged_proposals(monkeypatch, tmp_path):
    from library import health

    conn = _candidates_db(monkeypatch)
    relative = "Albums/Artist/Album/Song.flac"
    original = tmp_path / relative
    original.parent.mkdir(parents=True)
    original.write_bytes(b"original audio")
    monkeypatch.setattr(health, "music_root", lambda _: tmp_path)
    monkeypatch.setattr(upgrades.lossless_check, "album_folder", lambda rel: (
        str(Path(rel).parent) if rel.startswith("Albums/") else None
    ), raising=False)
    monkeypatch.setattr(upgrades, "authoritative_audio_file", lambda path, *_a, **_kw: Path(path))

    @contextmanager
    def hints():
        yield lambda *_: {"codec": "flac", "bitrate_kbps": 800, "duration": 200}

    monkeypatch.setattr(upgrades.library_index, "probe_hints", hints)
    verdicts = {relative: {"verdict": "transcode"}, "Singles/Song.flac": {"verdict": "transcode"}}
    ids = upgrades._sync_album_candidates("alice", verdicts)
    assert len(ids) == 1
    conn.execute("UPDATE upgrade_candidates SET album_verified=1, found_source='other'")
    conn.commit()

    assert upgrades._sync_album_candidates("alice", verdicts) == ids
    assert tuple(conn.execute("SELECT album_candidate, album_verified FROM upgrade_candidates").fetchone()) == (1, 1)
    verdicts[relative] = {"verdict": "probably_genuine"}
    assert upgrades._sync_album_candidates("alice", verdicts) == []
    assert conn.execute("SELECT * FROM upgrade_candidates").fetchone() is None


def test_album_upgrades_ignore_standalone_verdicts(monkeypatch):
    monkeypatch.setattr(upgrades.lossless_check, "current", lambda _: {
        "old.flac": {"verdict": "transcode"},
        "album.flac": {"verdict": "transcode", "album": True},
    })
    assert set(upgrades._album_verdicts("/music")) == {"album.flac"}


def test_scan_reprobes_a_lossy_row_stored_at_zero_kbps(monkeypatch, tmp_path):
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    _seed_cached_row(conn, track, codec="opus", bitrate_kbps=0)

    upgrades.scan_user_library("alice")

    assert calls["probe"] == 1
    row = conn.execute("SELECT bitrate_kbps FROM upgrade_candidates").fetchone()
    assert row["bitrate_kbps"] == 128


def test_scan_still_trusts_a_lossless_row_without_a_bitrate(monkeypatch, tmp_path):
    conn, track, calls = _setup_scan(monkeypatch, tmp_path)
    _seed_cached_row(conn, track, codec="flac", bitrate_kbps=0)

    upgrades.scan_user_library("alice")

    assert calls == {"probe": 0, "hash": 0}


def test_already_at_target_puts_the_row_right_instead_of_rescanning(monkeypatch, tmp_path):
    conn = _candidates_db(monkeypatch)
    track = tmp_path / "Tacabro.opus"
    track.write_bytes(b"opus, honestly")
    fresh = {"codec": "opus", "bitrate_kbps": 314, "duration": 200.0, "source": "youtube",
             "source_quality": "OPUS", "source_codec": None, "source_bitrate_kbps": 0}
    tier = upgrades.effective_tier("opus", 314, "OPUS", None, 0)
    _add_proposal(conn, 1, "Anthony Alves", "Tacabro", path=str(track), codec="opus",
                  bitrate_kbps=0, file_tier=TIER_LOSSY_128, target_tier=tier,
                  found_source="youtube", content_sha256="abc")
    monkeypatch.setattr(upgrades, "probe_file", lambda path: dict(fresh))
    monkeypatch.setattr(upgrades, "content_sha256", lambda path: "abc")
    monkeypatch.setattr(upgrades, "_detected_transcodes", lambda user_id: {})

    def no_rescan(user_id=None):
        raise AssertionError("a whole-library rescan is what deleted Kryptonite mid-run")
    monkeypatch.setattr(upgrades, "scan_user_library", no_rescan)

    result = upgrades.perform_upgrade("alice", 1)

    assert result["status"] == "rejected" and result["at_target"]
    row = conn.execute("SELECT * FROM upgrade_candidates WHERE id=1").fetchone()
    assert (row["bitrate_kbps"], row["file_tier"], row["below_target"]) == (314, tier, 0)
    assert row["upgrade_state"] == "none" and row["upgrade_reason"] is None
    assert upgrades.get_candidates_page("alice")["total"] == 0


def test_upgrade_all_remembers_a_rejection_and_skips_it_next_time(monkeypatch):
    conn = _candidates_db(monkeypatch)
    _add_proposal(conn, 1, "Andrea Bocelli", "La voce del silenzio")
    _add_proposal(conn, 2, "Andre Rieu", "With a Little Bit of Luck")
    attempts = []

    def fake_attempt(user_id, cid, force=False):
        attempts.append(cid)
        if cid == 1:
            return {"status": "rejected", "reason": "Duration mismatch (296s vs 241s)"}
        return {"status": "upgraded", "new_quality": "OPUS", "still_below_target": False}
    monkeypatch.setattr(upgrades, "_perform_upgrade", fake_attempt)

    assert upgrades.get_candidates_page("alice")["ready"] == 2
    summary = upgrades.perform_upgrade_all("alice")

    # In the order the list shows them, so the status line walks down the page.
    assert attempts == [2, 1]
    assert summary == {"total": 2, "upgraded": 1, "rejected": 1, "errored": 0}
    progress = upgrades.get_upgrade_all_progress("alice")
    assert not progress["running"] and progress["current"] is None
    assert [(r["id"], r["status"], r["reason"]) for r in progress["results"]] == [
        (2, "upgraded", ""), (1, "rejected", "Duration mismatch (296s vs 241s)")]
    row = conn.execute("SELECT upgrade_state, upgrade_reason FROM upgrade_candidates WHERE id=1").fetchone()
    assert tuple(row) == ("rejected", "Duration mismatch (296s vs 241s)")

    # The rejected row stays listed with its reason, but Upgrade All leaves it be.
    assert upgrades.get_candidates_page("alice")["ready"] == 1
    attempts.clear()
    upgrades.perform_upgrade_all("alice")
    assert attempts == [2]


def test_upgrade_all_shows_the_track_in_hand(monkeypatch):
    conn = _candidates_db(monkeypatch)
    _add_proposal(conn, 1, "3 Doors Down", "Kryptonite")
    seen = []

    def fake_attempt(user_id, cid, force=False):
        seen.append(upgrades.get_upgrade_all_progress("alice")["current"])
        return {"status": "error", "reason": "Swap failed"}
    monkeypatch.setattr(upgrades, "_perform_upgrade", fake_attempt)

    upgrades.perform_upgrade_all("alice")

    assert seen == [{"id": 1, "artist": "3 Doors Down", "title": "Kryptonite", "source": "Soulseek"}]
    # An error is recorded, but not held against the copy: the next run tries again.
    row = conn.execute("SELECT upgrade_state, upgrade_reason FROM upgrade_candidates").fetchone()
    assert tuple(row) == ("error", "Swap failed")
    assert upgrades.get_candidates_page("alice")["ready"] == 1


def test_upgrade_all_rescans_once_at_the_end(monkeypatch):
    conn = _candidates_db(monkeypatch)
    _add_proposal(conn, 1, "A", "One")
    _add_proposal(conn, 2, "B", "Two")
    events = []

    def fake_attempt(user_id, cid, force=False):
        events.append(cid)
        return {"status": "error", "_rescan": True, "reason": "Original file changed"}
    monkeypatch.setattr(upgrades, "_perform_upgrade", fake_attempt)
    monkeypatch.setattr(upgrades, "scan_user_library", lambda user_id=None: events.append("scan"))

    upgrades.perform_upgrade_all("alice")

    assert events == [1, 2, "scan"]


def test_a_single_upgrade_still_rescans_straight_away(monkeypatch):
    _candidates_db(monkeypatch)
    events = []
    monkeypatch.setattr(upgrades, "_perform_upgrade",
                        lambda user_id, cid, force=False: {"status": "error", "_rescan": True,
                                                           "reason": "Original file changed"})
    monkeypatch.setattr(upgrades, "scan_user_library", lambda user_id=None: events.append("scan"))

    result = upgrades.perform_upgrade("alice", 1)

    assert events == ["scan"] and "_rescan" not in result and "needs_rescan" not in result


def test_a_different_copy_clears_a_rejection_and_the_same_one_keeps_it(monkeypatch):
    import search.engine
    import sources
    import sources.base

    conn = _candidates_db(monkeypatch)
    _add_proposal(conn, 1, "Andrea Bocelli", "La voce del silenzio", duration=296,
                  upgrade_state="rejected", upgrade_reason="Duration mismatch (296s vs 241s)",
                  found_slskd_filename="Duets/23. La Voce Del Silenzio.flac", found_slskd_size=50_339_647)
    same_file_other_peer = {
        "source": "soulseek", "title": "La voce del silenzio", "artist": "Andrea Bocelli",
        "quality": "FLAC", "relevance_score": 400, "duration": 296,
        "slskd_username": "someone_else", "slskd_filename": "Music\\Duets\\23. La Voce Del Silenzio.flac",
        "slskd_size": 50_339_647}
    results = [same_file_other_peer]
    monkeypatch.setattr(upgrades, "get_setting_bool", lambda *a, **kw: True)
    monkeypatch.setattr(sources, "SOURCES", {"soulseek": sources.get("soulseek")})
    monkeypatch.setattr(sources.base, "get_setting_bool", lambda *a, **kw: True)
    monkeypatch.setattr(search.engine, "search_all", lambda *a, **kw: (results, {}))

    assert upgrades.search_candidate("alice", 1, force=True)["upgrade_state"] == "rejected"

    results[:] = [{**same_file_other_peer, "slskd_filename": "Duets (30th)/05 La voce del silenzio.flac",
                   "slskd_size": 61_000_000}]
    found = upgrades.search_candidate("alice", 1, force=True)
    assert (found["upgrade_state"], found["upgrade_reason"]) == ("none", None)


def test_a_second_upgrade_all_press_joins_the_run_instead_of_starting_another(monkeypatch):
    from types import SimpleNamespace
    import routes.upgrades as route

    spawned = []
    monkeypatch.setattr(upgrades, "_upgrade_all_progress", {})
    monkeypatch.setattr(route, "_forbid_peons", lambda request: None)
    monkeypatch.setattr(route, "get_setting_bool", lambda *a, **kw: True)
    monkeypatch.setattr(route, "spawn_daemon_thread", lambda fn, *args: spawned.append(args))
    request = SimpleNamespace(state=SimpleNamespace(user_id="alice"))

    monkeypatch.setattr(route, "upgrade_all_running", lambda user_id: True)
    assert route.upgrade_all(request) == {"status": "running"}
    assert spawned == []

    monkeypatch.setattr(route, "upgrade_all_running", lambda user_id: False)
    assert route.upgrade_all(request) == {"status": "started"}
    assert spawned == [("alice",)]
    assert upgrades.get_upgrade_all_progress("alice")["running"] is True
