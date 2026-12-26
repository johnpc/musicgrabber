"""The provenance verdicts: deliberately conservative, and never promoted by appearance.

The scan that feeds them, and the report it publishes, are tests/test_library_health.py.
"""

import hashlib
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from library import audio_provenance as audit
from library.audio_probe import probe_file


def _info(codec, **extra):
    return {
        "codec": codec,
        "container": extra.pop("container", codec),
        "bitrate_kbps": extra.pop("bitrate_kbps", 0),
        "duration": 180,
        "sample_rate_hz": 44100,
        "bits_per_sample": 16 if codec == "flac" else 0,
        "channels": 2,
        "source": extra.pop("source", "musicgrabber-test"),
        "source_quality": extra.pop("source_quality", None),
        "source_codec": extra.pop("source_codec", None),
        "source_bitrate_kbps": extra.pop("source_bitrate_kbps", 0),
        "file_id": None,
        "artist": "Artist",
        "title": "Title",
        **extra,
    }


@pytest.mark.parametrize(
    "info,classification,effective",
    [
        (
            _info("flac", source_codec="mp3", source_bitrate_kbps=128),
            "known_lossy_transcode",
            "lossy_128",
        ),
        (
            _info("mp3", bitrate_kbps=320, source_codec="mp3", source_bitrate_kbps=320),
            "native_lossy",
            "lossy_320",
        ),
        (
            _info("opus", bitrate_kbps=256, source_codec="flac"),
            "lossy_derivative",
            "lossy_256",
        ),
        (
            _info("flac", source_codec="flac"),
            "recorded_lossless",
            "recorded_lossless",
        ),
        (
            # The lossless check's name for an MDCT-1024 lattice it cannot split.
            _info("flac", source_codec="vorbis/aac"),
            "known_lossy_transcode",
            "lossy_unknown",
        ),
        (
            _info("flac", source=None),
            "historical_unknown",
            "unknown",
        ),
    ],
)
def test_provenance_matrix(info, classification, effective):
    result = audit.classify_provenance(info)
    assert result["classification"] == classification
    assert result["effective_quality"] == effective
    assert result["evidence"]
    assert result["caveats"]


def test_untagged_flac_is_never_promoted_to_lossless():
    result = audit.classify_provenance(
        _info("flac", bitrate_kbps=922, source=None, source_quality=None)
    )
    assert result["classification"] == "historical_unknown"
    assert result["effective_quality"] == "unknown"
    assert "genuinely lossless" in result["caveats"][0]


def test_legacy_from_tag_records_lossy_origin():
    result = audit.classify_provenance(
        _info(
            "flac",
            source="youtube",
            source_quality="FLAC (from OPUS 130kbps)",
        )
    )
    assert result["classification"] == "known_lossy_transcode"
    assert result["origin_codec"] == "opus"
    assert result["origin_bitrate_kbps"] == 130
    assert any(item["kind"] == "legacy_metadata" for item in result["evidence"])


def test_lossy_file_without_provenance_has_only_an_upper_bound():
    result = audit.classify_provenance(
        _info("mp3", bitrate_kbps=320, source=None, source_quality=None)
    )
    assert result["classification"] == "historical_unknown"
    assert result["effective_quality"] == "lossy_320"


_FFMPEG = shutil.which("ffmpeg")


@pytest.mark.skipif(_FFMPEG is None, reason="ffmpeg not available")
def test_probe_is_byte_for_byte_read_only(tmp_path):
    path = tmp_path / "do-not-touch.flac"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "quiet",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:a",
            "flac",
            str(path),
        ],
        check=True,
    )
    before_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    before_mtime = path.stat().st_mtime_ns
    assert probe_file(path) is not None
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before_hash
    assert path.stat().st_mtime_ns == before_mtime


def test_an_index_row_is_classified_like_the_probe_it_came_from():
    row = {"relative_path": "Singles/a.flac", "size_bytes": 1234, **_info("flac", source_codec="mp3", source_bitrate_kbps=128)}
    assert audit.classify_indexed(row)["classification"] == "known_lossy_transcode"


def test_a_row_mutagen_could_not_read_is_unreadable():
    row = {"relative_path": "broken.flac", "size_bytes": 1234, "codec": None}
    result = audit.classify_indexed(row)
    assert result["classification"] == "unreadable"
    assert result["effective_tier"] is None


def test_an_empty_file_says_so_and_says_what_was_done_about_it():
    row = {"relative_path": "never-finished.m4a", "size_bytes": 0, "codec": None}
    result = audit.classify_indexed(row, "Moved to the bin")
    assert result["classification"] == "empty"
    assert result["evidence"][0]["value"] == "0 bytes"
    assert result["evidence"][1]["value"] == "Moved to the bin"
    # No verdict yet, no action line: an empty file the scan never got to.
    assert len(audit.classify_indexed(row)["evidence"]) == 1
