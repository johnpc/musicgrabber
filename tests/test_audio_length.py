"""Every download is decoded to the end, because a header can say anything.

Real ffmpeg on real files, so what is tested is what runs.
"""

import base64
import shutil
import subprocess
from pathlib import Path

import pytest

mutagen = pytest.importorskip("mutagen")
from mutagen.flac import FLAC  # noqa: E402
from mutagen.mp3 import MP3  # noqa: E402

from toolkit import audio_length  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")

SINE = "sine=frequency=440:duration={}:sample_rate=44100"


def _ffmpeg(*args, stdout=None):
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
                   check=True, stdout=stdout)


def _make(path: Path, codec: list[str], seconds=12, fmt: list[str] = (), to_pipe=False) -> Path:
    source = ["-f", "lavfi", "-i", SINE.format(seconds), "-ac", "2", *codec, *fmt]
    if to_pipe:
        with path.open("wb") as out:
            _ffmpeg(*source, "pipe:1", stdout=out)
    else:
        _ffmpeg(*source, str(path))
    return path


def _pcm(path: Path) -> bytes:
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-"],
                          capture_output=True, check=True).stdout


FLAC_CODEC = ["-c:a", "flac", "-sample_fmt", "s16"]
FRAGMENTED = ["-f", "mp4", "-movflags", "+empty_moov+frag_keyframe+default_base_moof"]


def _zero_count_flac(tmp_path: Path) -> Path:
    """A FLAC encoded to a pipe, whose header says it holds no samples."""
    return _make(tmp_path / "zero.flac", FLAC_CODEC, fmt=["-f", "flac"], to_pipe=True)


def test_a_sound_file_passes_untouched(tmp_path):
    song = _make(tmp_path / "song.flac", FLAC_CODEC)
    before = song.read_bytes()
    ok, reason, seconds = audio_length.verify_length(song)
    assert (ok, reason) == (True, "") and seconds == pytest.approx(12, abs=0.01)
    assert song.read_bytes() == before


@pytest.mark.parametrize("name,codec", [
    ("tagged.flac", FLAC_CODEC),
    ("tagged.mp3", ["-c:a", "libmp3lame", "-q:a", "2"]),
])
def test_replaygain_side_data_does_not_hide_the_sample_rate(tmp_path, name, codec):
    """ReplayGain tags become side data, which once made the rate unreadable."""
    song = _make(tmp_path / name, [*codec, "-metadata", "REPLAYGAIN_TRACK_GAIN=-6.00 dB",
                                   "-metadata", "REPLAYGAIN_TRACK_PEAK=0.98"])
    ok, reason, seconds = audio_length.verify_length(song)
    assert (ok, reason) == (True, "") and seconds == pytest.approx(12, abs=0.1)


def test_a_flac_claiming_no_samples_gets_its_count_and_keeps_its_audio(tmp_path):
    song = _zero_count_flac(tmp_path)
    assert FLAC(song).info.total_samples == 0
    audio_before = _pcm(song)

    ok, _, seconds = audio_length.verify_length(song)

    assert ok and seconds == pytest.approx(12, abs=0.01)
    assert FLAC(song).info.total_samples == 12 * 44100
    assert _pcm(song) == audio_before, "not one sample of audio may change"


def test_a_flac_copied_out_of_dash_fragments_is_repaired_too(tmp_path):
    fragments = _make(tmp_path / "frag.mp4", FLAC_CODEC, fmt=FRAGMENTED)
    song = tmp_path / "song.flac"
    _ffmpeg("-i", str(fragments), "-map", "0:a:0", "-c:a", "copy", str(song))
    assert FLAC(song).info.total_samples == 0
    assert audio_length.verify_length(song)[0]
    assert FLAC(song).info.length == pytest.approx(12, abs=0.01)


def test_a_fragmented_m4a_is_repackaged_with_a_real_length(tmp_path):
    song = _make(tmp_path / "song.m4a", ["-c:a", "aac", "-b:a", "128k"], fmt=FRAGMENTED)
    assert mutagen.File(song).info.length == 0
    assert audio_length.verify_length(song)[0]
    assert mutagen.File(song).info.length == pytest.approx(12, abs=0.1)
    assert not list(tmp_path.glob(".*relength*")), "the temporary copy is cleaned up"


def test_an_mp3_with_no_xing_header_gets_one(tmp_path):
    song = _make(tmp_path / "song.mp3", ["-c:a", "libmp3lame", "-q:a", "2", "-write_xing", "0"])
    assert MP3(song).info.length < 6, "the reader's guess is miles out"
    assert audio_length.verify_length(song)[0]
    assert MP3(song).info.length == pytest.approx(12, abs=0.1)


@pytest.mark.parametrize("name,codec", [
    ("song.flac", FLAC_CODEC),
    ("song.mp3", ["-c:a", "libmp3lame", "-q:a", "2"]),
])
def test_a_download_cut_off_halfway_is_refused(tmp_path, name, codec):
    whole = _make(tmp_path / f"whole{Path(name).suffix}", codec, seconds=60)
    cut = tmp_path / name
    data = whole.read_bytes()
    cut.write_bytes(data[: len(data) // 2])

    ok, reason, seconds = audio_length.verify_length(cut)

    assert not ok
    assert reason.startswith("File is cut short: it says 1:00 but the audio stops at 0:")
    assert 25 < seconds < 35


@pytest.mark.parametrize("content", [b"", b"\x00" * 5000, b"fLaC" + b"\x7f" * 20000])
def test_a_file_that_will_not_play_is_refused(tmp_path, content):
    broken = tmp_path / "broken.m4a"
    broken.write_bytes(content)
    ok, reason, _ = audio_length.verify_length(broken)
    assert not ok and "would not play" in reason


def test_the_integrity_check_now_passes_a_zero_count_flac_and_fails_a_cut_one(tmp_path):
    from downloads import checks
    zero = _zero_count_flac(tmp_path)
    assert checks._validate_audio_integrity(zero)[:2] == (True, "")

    whole = _make(tmp_path / "whole.flac", FLAC_CODEC, seconds=60)
    cut = tmp_path / "cut.flac"
    cut.write_bytes(whole.read_bytes()[: whole.stat().st_size // 2])
    ok, reason, _ = checks._validate_audio_integrity(cut)
    assert not ok and "cut short" in reason


def test_zarz_keeps_a_dash_flac_whose_init_segment_never_said_how_long(monkeypatch, tmp_path):
    """GitLab #105: the copy claimed no samples and a perfectly good file was binned."""
    from toolkit import zarz

    fragments = _make(tmp_path / "frag.mp4", FLAC_CODEC, fmt=FRAGMENTED)
    mpd = ('<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet>'
           '<Representation codecs="flac"><SegmentTemplate startNumber="1"'
           ' initialization="https://a.audio.tidal.com/init.mp4"'
           ' media="https://a.audio.tidal.com/$Number$.mp4"><SegmentTimeline>'
           '<S d="44100"/></SegmentTimeline></SegmentTemplate>'
           '</Representation></AdaptationSet></Period></MPD>')
    monkeypatch.setattr(zarz, "resolve_tidal", lambda track_id: {"data": {
        "assetPresentation": "FULL", "audioQuality": "LOSSLESS",
        "manifest": base64.b64encode(mpd.encode()).decode(),
    }})
    monkeypatch.setattr(zarz, "_fetch", lambda client, url, deadline: (
        fragments.read_bytes() if url.endswith("init.mp4") else b""))

    out = tmp_path / "out" / "track.flac"
    zarz.download_tidal("123", out, 12)

    assert FLAC(out).info.total_samples == 12 * 44100


def test_a_length_check_that_times_out_fails_rather_than_waving_it_through(monkeypatch, tmp_path):
    song = _make(tmp_path / "song.flac", FLAC_CODEC)
    monkeypatch.setattr(audio_length, "_decoded_samples", lambda path: None)
    assert audio_length.verify_length(song) == (False, "Decoding the audio to check its length timed out", 0.0)
