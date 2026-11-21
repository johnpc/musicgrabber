"""
toolkit/ffprobe.py: the one place MusicGrabber asks ffprobe anything (review D5).

Mostly faked subprocess calls; one real-binary case, skipped without ffmpeg,
pins the reason it is JSON and never CSV.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from toolkit import ffprobe  # noqa: E402


def _ffprobe_says(monkeypatch, *, stdout="", returncode=0, stderr="", raises=None):
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if raises:
            raise raises
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(ffprobe.subprocess, "run", run)
    return calls


def test_probe_stream_asks_for_the_first_audio_stream_in_json(monkeypatch):
    calls = _ffprobe_says(monkeypatch, stdout=json.dumps({"streams": [{"codec_name": "flac"}]}))
    ffprobe.probe_stream(Path("song.flac"), "codec_name", "bit_rate", timeout=7)
    cmd, kwargs = calls[0]
    assert cmd == ["ffprobe", "-v", "error", "-select_streams", "a:0",
                   "-show_entries", "stream=codec_name,bit_rate", "-of", "json", "song.flac"]
    assert kwargs["timeout"] == 7


def test_probe_stream_returns_only_what_was_asked_for_untouched(monkeypatch):
    _ffprobe_says(monkeypatch, stdout=json.dumps({"streams": [
        {"codec_name": "aac", "sample_rate": "44100", "bits_per_sample": 0, "profile": "LC"},
    ]}))
    assert ffprobe.probe_stream(Path("x.m4a"), "codec_name", "bits_per_sample", "bit_rate") == {
        "codec_name": "aac", "bits_per_sample": 0,
    }


@pytest.mark.parametrize("fake", [
    {"returncode": 1, "stderr": "Invalid data found when processing input"},
    {"stdout": "this is not json"},
    {"stdout": json.dumps({"streams": []})},
    {"stdout": json.dumps({"streams": {"codec_name": "flac"}})},
    {"stdout": json.dumps({})},
    {"raises": subprocess.TimeoutExpired("ffprobe", 10)},
    {"raises": FileNotFoundError("ffprobe")},
])
def test_probe_stream_is_none_when_there_is_no_answer(monkeypatch, fake):
    _ffprobe_says(monkeypatch, **fake)
    assert ffprobe.probe_stream(Path("x.mp3"), "codec_name") is None


def test_ffprobe_json_can_look_at_every_stream_and_the_format(monkeypatch):
    payload = {"streams": [{"codec_type": "video"}, {"codec_type": "audio"}], "format": {"start_time": "0.0"}}
    calls = _ffprobe_says(monkeypatch, stdout=json.dumps(payload))
    assert ffprobe.ffprobe_json(Path("x.flac"), "format=start_time:stream=codec_type", audio_only=False) == payload
    assert "-select_streams" not in calls[0][0]


@pytest.mark.parametrize("fake, reason", [
    ({"raises": OSError("no such file")}, "ffprobe execution failed: no such file"),
    ({"returncode": 1, "stderr": "  moov atom not found\n"}, "ffprobe failed: moov atom not found"),
    ({"returncode": 1}, "ffprobe failed: unknown ffprobe error"),
    ({"stdout": "{broken"}, "ffprobe returned invalid JSON"),
    ({"stdout": "[]"}, "ffprobe returned invalid JSON"),
])
def test_ffprobe_json_failures_carry_the_reason_the_integrity_check_reports(monkeypatch, fake, reason):
    _ffprobe_says(monkeypatch, **fake)
    with pytest.raises(ffprobe.ProbeError) as error:
        ffprobe.ffprobe_json(Path("x.flac"), "stream=codec_name")
    assert str(error.value) == reason


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg")
def test_a_replaygain_tag_does_not_spoil_the_sample_rate(tmp_path):
    # ffprobe reports ReplayGain as side data, which turns a CSV answer into
    # "44100," and used to cost a tagged file its -ar on loudness normalisation.
    song = tmp_path / "tagged.flac"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=44100",
         "-metadata", "REPLAYGAIN_TRACK_GAIN=-3.00 dB", "-metadata", "REPLAYGAIN_TRACK_PEAK=0.9", str(song)],
        check=True, capture_output=True, timeout=30,
    )
    assert ffprobe.probe_stream(song, "sample_rate", "codec_name") == {"sample_rate": "44100", "codec_name": "flac"}
