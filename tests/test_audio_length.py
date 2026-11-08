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
SILENCE = "anullsrc=r=44100:cl=stereo:d={}"
PEAKING_AT = "aevalsrc={amp}*sin(2*PI*440*t):s=44100:d={{}}"  # sine= peaks at -18 dBFS, not 0
DITHER = "anoisesrc=d={}:c=white:a=0.00003:r=44100"  # a sample either side of zero


def _ffmpeg(*args, stdout=None):
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
                   check=True, stdout=stdout)


def _make(path: Path, codec: list[str], seconds=12, fmt: list[str] = (), to_pipe=False,
          sound=SINE) -> Path:
    source = ["-f", "lavfi", "-i", sound.format(seconds), "-ac", "2", *codec, *fmt]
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


@pytest.mark.parametrize("name,codec", [
    ("silent.flac", FLAC_CODEC),
    ("silent.mp3", ["-c:a", "libmp3lame", "-q:a", "2"]),
    ("silent.opus", ["-c:a", "libopus", "-b:a", "128k"]),
    ("silent.m4a", ["-c:a", "aac", "-b:a", "192k"]),
])
def test_a_file_silent_from_start_to_finish_is_refused(tmp_path, name, codec):
    song = _make(tmp_path / name, codec, sound=SILENCE)
    assert audio_length.verify_length(song) == (
        False, "Silent from start to finish: 0:12 without a sound in it", pytest.approx(12, abs=0.05))


def test_dither_alone_is_still_silence(tmp_path):
    """16-bit dither is how a quiet master stores nothing; it is not a sound."""
    song = _make(tmp_path / "dither.flac", FLAC_CODEC, sound=DITHER)
    assert not audio_length.verify_length(song)[0]


@pytest.mark.parametrize("name,codec", [
    ("quiet.flac", FLAC_CODEC),
    ("quiet.mp3", ["-c:a", "libmp3lame", "-q:a", "2"]),
])
@pytest.mark.parametrize("dbfs,audible", [(-45, True), (-55, False)])
def test_silence_is_anything_below_the_threshold_the_silence_check_uses(tmp_path, name, codec,
                                                                        dbfs, audible):
    """-50 dBFS, as for the mid-track check: a whisper is a sound, a murmur under it is not."""
    song = _make(tmp_path / name, codec, sound=PEAKING_AT.format(amp=10 ** (dbfs / 20)))
    assert audio_length.verify_length(song)[0] is audible


def test_a_hidden_track_after_a_long_silence_is_heard(tmp_path):
    """The sound arrives three reads into the decode, and still counts."""
    song = tmp_path / "hidden.flac"
    _ffmpeg("-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=40", "-f", "lavfi", "-i", SINE.format(5),
            "-filter_complex", "[0][1]concat=n=2:v=0:a=1", *FLAC_CODEC, str(song))
    ok, reason, seconds = audio_length.verify_length(song)
    assert (ok, reason) == (True, "") and seconds == pytest.approx(45, abs=0.01)


def test_silence_passes_when_the_caller_knows_it_is_the_track(tmp_path):
    song = _make(tmp_path / "silence.flac", FLAC_CODEC, seconds=1, sound=SILENCE)
    ok, reason, seconds = audio_length.verify_length(song, silent_ok=True)
    assert (ok, reason) == (True, "") and seconds == pytest.approx(1, abs=0.01)


@pytest.mark.parametrize("mb_title,passes", [
    ("[silence]", True),
    (" [Silence] ", True),
    (None, False),
    ("Pig / [silence] / [unknown]", False),
    ("4′33″", False),
])
def test_only_a_track_musicbrainz_calls_silence_may_be_silent(tmp_path, mb_title, passes):
    """Broken's tracks 7 to 97 are a second of nothing each, and meant to be."""
    from downloads import checks
    song = _make(tmp_path / "silence.flac", FLAC_CODEC, seconds=1, sound=SILENCE)
    ok, reason, _ = checks._validate_audio_integrity(song, mb_title=mb_title)
    assert ok is passes
    assert passes or reason.startswith("Silent from start to finish")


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
