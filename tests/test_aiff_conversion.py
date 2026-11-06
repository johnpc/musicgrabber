"""Real AIFF conversion and tag round-trips, kept outside the music library."""

import base64
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from downloads import audio, ytdlp_command
from library.audio_probe import probe_file
from library.audio_provenance import classify_provenance
from library import upgrades
from library.upgrades import effective_tier
from metadata import tags
from core.constants import TIER_LOSSY_128, TIER_LOSSLESS

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setattr(audio, "get_setting", lambda key, default="", **kw: "aiff" if key == "audio_format" else default)
    monkeypatch.setattr(audio, "get_setting_bool", lambda key, default=False, **kw: default)
    monkeypatch.setattr(tags, "set_file_permissions", lambda path: None)


def tone(path, codec, rate=44100):
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=997:duration=1",
        "-ar", str(rate), "-c:a", codec, str(path),
    ], check=True)
    return path


def samples(path):
    return subprocess.run([
        "ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0",
        "-c:a", "pcm_s32le", "-f", "s32le", "-",
    ], capture_output=True, check=True).stdout


@pytest.mark.parametrize("depth,rate", [(16, 44100), (24, 96000), (32, 48000)])
def test_aiff_preserves_integer_samples_rate_and_precision(tmp_path, depth, rate):
    source = tone(tmp_path / "source.wav", f"pcm_s{depth}le", rate)
    original = samples(source)

    result = audio._enforce_target_format(source, True)

    assert result.suffix == ".aiff"
    assert not source.exists()
    assert samples(result) == original
    info = probe_file(result)
    assert info["codec"] == "aiff"
    assert info["sample_rate_hz"] == rate
    assert info["bits_per_sample"] == depth
    quality, bitrate = audio.probe_audio_quality(result)
    assert quality.startswith("AIFF ") and f"{depth}bit" in quality
    assert bitrate == 0
    assert effective_tier("aiff", info["bitrate_kbps"], None) == TIER_LOSSLESS


def test_an_aiff_already_in_the_target_format_is_not_rewritten(tmp_path):
    source = tone(tmp_path / "source.aiff", "pcm_s16be")
    original = source.read_bytes()
    assert audio._enforce_target_format(source, True) == source
    assert source.read_bytes() == original


def test_a_lossy_source_can_convert_to_aiff_without_becoming_lossless_origin(tmp_path, monkeypatch):
    source = tone(tmp_path / "source.mp3", "libmp3lame")
    monkeypatch.setattr(audio, "get_setting_bool", lambda key, default=False, **kw: True)
    result = audio._enforce_target_format(source, True)

    assert result.suffix == ".aiff"
    assert probe_file(result)["bits_per_sample"] == 24
    assert audio.probe_audio_quality(result, source_info=("MP3", 128)) == ("AIFF (from MP3 128kbps)", 128)
    assert effective_tier("aiff", 2116, "AIFF (from MP3 128kbps)") == TIER_LOSSY_128


def test_aiff_metadata_cover_and_provenance_survive_an_id3_round_trip(tmp_path):
    from mutagen.aiff import AIFF

    target = tone(tmp_path / "tagged.aiff", "pcm_s24be")
    original = samples(target)
    cover = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=")
    tags.apply_metadata_to_file(
        target, "Björk", "Test Track", album="Test Album", year="2026", album_artist="Various Artists",
        track_number=2, track_total=12, disc_number=1, disc_total=2, compilation=True,
        album_art_bytes=cover, album_art_mime="image/png", source="youtube",
        source_quality="AIFF (from MP3 128kbps)", source_codec="MP3", source_bitrate_kbps=128,
        file_id="stable-aiff-id",
    )

    assert tags.read_artist_title(target) == ("Björk", "Test Track")
    assert tags.read_editable_tags(target) == {
        "album": "Test Album", "album_artist": "Various Artists", "year": "2026",
        "track_number": 2, "track_total": 12,
    }
    stored = AIFF(str(target))
    assert stored.tags["TPOS"].text == ["1/2"]
    assert stored.tags["TCMP"].text == ["1"]
    assert stored.tags.getall("APIC")[0].data == cover
    info = probe_file(target)
    assert info["file_id"] == "stable-aiff-id"
    assert info["source_codec"] == "MP3"
    assert info["source_bitrate_kbps"] == 128
    assert classify_provenance(info)["classification"] == "known_lossy_transcode"
    assert samples(target) == original


def test_aiff_probe_failure_keeps_the_original_download(tmp_path, monkeypatch):
    source = tmp_path / "original.flac"
    source.write_bytes(b"original download")
    monkeypatch.setattr(audio, "_aiff_pcm_codec", lambda path: (_ for _ in ()).throw(RuntimeError("probe failed")))
    assert audio._enforce_target_format(source, True) == source
    assert source.read_bytes() == b"original download"
    assert list(tmp_path.iterdir()) == [source]


def test_a_failed_aiff_encode_of_wav_falls_back_to_supported_flac(tmp_path, monkeypatch):
    source = tone(tmp_path / "source.wav", "pcm_s16le")
    original = samples(source)
    monkeypatch.setattr(audio, "_aiff_pcm_codec", lambda path: (_ for _ in ()).throw(RuntimeError("probe failed")))
    result = audio._enforce_target_format(source, True)
    assert result.suffix == ".flac"
    assert samples(result) == original
    assert list(tmp_path.iterdir()) == [result]


def test_ytdlp_leaves_aiff_conversion_to_the_shared_pcm_stage(monkeypatch):
    monkeypatch.setattr(ytdlp_command, "get_setting", lambda key, default="", **kw: "aiff" if key == "audio_format" else default)
    command = ytdlp_command._build_ytdlp_download_cmd("video", "/tmp/track.%(ext)s", True, use_cookies=False)
    assert "--audio-format" not in command
    assert "-x" in command
    assert audio._target_format_is_lossy("aiff") is False


def test_aiff_is_a_lossless_upgrade_target_and_preserves_pcm_provenance(monkeypatch):
    monkeypatch.setattr(upgrades, "get_setting", lambda key, default="", **kw: "aiff" if key == "audio_format" else default)
    monkeypatch.setattr(upgrades, "get_setting_bool", lambda *a, **kw: True)
    assert upgrades.target_tier() == TIER_LOSSLESS
    assert upgrades.upgrade_output_profile() == {
        "upgrade_conversion_enabled": True, "upgrade_output_format": "aiff",
        "upgrade_output_label": "AIFF uncompressed PCM",
    }
    assert effective_tier("aiff", 2116, None, source_codec="PCM_S24LE") == TIER_LOSSLESS
    info = {"codec": "aiff", "source_codec": "PCM_S24LE", "source": "soulseek"}
    assert classify_provenance(info)["classification"] == "recorded_lossless"
