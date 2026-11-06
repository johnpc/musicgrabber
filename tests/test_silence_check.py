"""The mid-track silence check, and the one track it must leave alone.

The check refuses a file with a long stretch of nothing in its first 60%: the
Content ID fraud upload, padded with silence to the right length. MusicBrainz
writes a deliberate silence into the title instead ("Pig / [silence] /
[unknown]", Coal Chamber's 2005 reissue, #11), and then the check stands down.
Real ffmpeg on a real file, so what is tested is what runs.
"""

import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from downloads import audio, checks, finish  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")

COAL_CHAMBER = "Pig / [silence] / [unknown]"


@pytest.fixture
def song_then_nothing(tmp_path):
    """60s: a 20s song, 12s of nothing, then the hidden track. The silence starts
    past the 15s intro allowance and inside the 36s the check scans."""
    path = tmp_path / "Pig.flac"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
        "-f", "lavfi", "-i", "sine=frequency=660:duration=28",
        "-filter_complex", "[1]atrim=duration=12[gap];[0][gap][2]concat=n=3:v=0:a=1",
        "-ar", "44100", "-c:a", "flac", str(path),
    ], check=True)
    return path


# ---------------------------------------------------------------------------
# The integrity check, both sides
# ---------------------------------------------------------------------------

@needs_ffmpeg
@pytest.mark.parametrize("mb_title", [None, "", "Pig", "Enjoy the Silence"])
def test_mid_track_silence_still_fails_an_ordinary_track(song_then_nothing, mb_title):
    ok, reason, _ = checks._validate_audio_integrity(song_then_nothing, mb_title=mb_title)
    assert not ok
    assert reason.startswith("Suspicious silence detected at 20.")
    assert "possible Content ID fraud upload" in reason


@needs_ffmpeg
@pytest.mark.parametrize("mb_title", [COAL_CHAMBER, "[silence]", "Outro / [Silence]"])
def test_a_track_musicbrainz_lists_as_partly_silent_is_let_through(song_then_nothing, mb_title):
    ok, reason, duration = checks._validate_audio_integrity(song_then_nothing, mb_title=mb_title)
    assert (ok, reason) == (True, "")
    assert duration == pytest.approx(60.0, abs=0.5)


@needs_ffmpeg
def test_the_silence_scan_is_all_that_stands_down(tmp_path):
    """No audio is still no audio, whatever MusicBrainz calls the track."""
    picture = tmp_path / "Pig.flac"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=16x16:d=1",
        "-frames:v", "1", "-f", "image2", "-c:v", "png", str(picture),
    ], check=True)
    ok, reason, _ = checks._validate_audio_integrity(picture, mb_title=COAL_CHAMBER)
    assert not ok
    assert "Suspicious silence" not in reason


@pytest.mark.parametrize("title,silent", [
    (COAL_CHAMBER, True),
    ("[silence]", True),
    ("[SILENCE]", True),
    (None, False),
    ("", False),
    ("Silence", False),
    ("Enjoy the Silence", False),
    ("The Sound of Silence - CYRIL Remix", False),
    ("Pig (silence)", False),
    ("[untitled]", False),
])
def test_only_musicbrainz_silence_notation_counts(title, silent):
    assert checks._silence_on_the_tracklist(title) is silent


# ---------------------------------------------------------------------------
# Where the MusicBrainz title comes from
# ---------------------------------------------------------------------------

def test_an_album_track_knows_its_musicbrainz_title():
    album = {"release_mbid": "551e10bb", "track_title": COAL_CHAMBER}
    assert finish._mb_track_title("job-1", album) == COAL_CHAMBER


@pytest.mark.parametrize("album", [
    {},
    {"track_title": COAL_CHAMBER},  # an album folder with no release behind it
    {"override_dir": "/music/Albums/Coal Chamber/Coal Chamber", "track_title": COAL_CHAMBER},
])
def test_a_job_with_no_release_has_no_musicbrainz_title(monkeypatch, album):
    monkeypatch.setattr(finish, "_bulk_album_context", lambda job_id: pytest.fail("not asked"))
    assert finish._mb_track_title("job-1", album) is None


def test_a_rescued_album_track_finds_its_title_on_the_import_row(monkeypatch):
    """The VM's second try: the rescue's own row named the release, not the title."""
    monkeypatch.setattr(finish, "_bulk_album_context",
                        lambda job_id: {"track_title": COAL_CHAMBER} if job_id == "rescue-1" else {})
    album = {"release_mbid": "551e10bb", "track_title": None}
    assert finish._mb_track_title("rescue-1", album) == COAL_CHAMBER
    assert finish._mb_track_title("someone-else", album) is None


def test_a_database_hiccup_leaves_the_check_on(monkeypatch):
    def broken(job_id):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(finish, "_bulk_album_context", broken)
    assert finish._mb_track_title("rescue-1", {"release_mbid": "551e10bb"}) is None


def test_load_track_job_carries_the_title(monkeypatch):
    monkeypatch.setattr(finish, "_get_job_album_context",
                        lambda job_id: {"release_mbid": "551e10bb", "track_title": COAL_CHAMBER})
    monkeypatch.setattr(finish, "_get_album_track_tag_context", lambda job_id: (14, 20))
    monkeypatch.setattr(finish, "get_album_art_context", lambda job_id: (None, None))
    assert finish._load_track_job("job-1").mb_title == COAL_CHAMBER


# ---------------------------------------------------------------------------
# The conversion's own integrity check says the same thing
# ---------------------------------------------------------------------------

@needs_ffmpeg
@pytest.mark.parametrize("mb_title,suffix", [(COAL_CHAMBER, ".opus"), (None, ".flac")])
def test_conversion_honours_the_same_title(monkeypatch, song_then_nothing, mb_title, suffix):
    """Let in for its silence, it is not then refused its Opus for the same silence.
    An ordinary track's conversion still runs the scan, and keeps its source on a fail."""
    monkeypatch.setattr(audio, "get_setting", lambda key, default="", **kw: "opus" if key == "audio_format" else default)
    monkeypatch.setattr(audio, "get_setting_bool", lambda key, default=False, **kw: default)

    result = audio._enforce_target_format(song_then_nothing, True, mb_title=mb_title)

    assert result.suffix == suffix
    assert result.exists()
