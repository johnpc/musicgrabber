"""The per-folder duplicate check lists each folder once, and still matches the same files.

It used to glob every folder sixteen times (eight extensions, two passes), so a
track you did not have yet cost thousands of directory reads across the
playlist folders before anyone was told so.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from core import utils
from core.utils import _find_audio_match_in_dir


def _touch(directory: Path, *names: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_bytes(b"x")


def test_an_exact_name_matches(tmp_path):
    _touch(tmp_path, "Artist - Song.opus", "Other - Thing.flac")
    assert _find_audio_match_in_dir(tmp_path, ["Song", "Artist - Song"]) == tmp_path / "Artist - Song.opus"


def test_extension_priority_still_wins(tmp_path):
    _touch(tmp_path, "Song.mp3", "Song.flac")
    assert _find_audio_match_in_dir(tmp_path, ["Song"]) == tmp_path / "Song.flac"


def test_stem_order_beats_extension_order_in_the_exact_pass(tmp_path):
    _touch(tmp_path, "Song.mp3", "Artist - Song.flac")
    assert _find_audio_match_in_dir(tmp_path, ["Song", "Artist - Song"]) == tmp_path / "Song.mp3"


def test_case_is_ignored_on_the_second_pass(tmp_path):
    _touch(tmp_path, "ARTIST - SONG.mp3")
    assert _find_audio_match_in_dir(tmp_path, ["Artist - Song"]) == tmp_path / "ARTIST - SONG.mp3"


def test_presentation_brackets_are_ignored_on_the_third_pass(tmp_path):
    _touch(tmp_path, "Artist - Song (feat. Someone) [Explicit].flac")
    match = _find_audio_match_in_dir(tmp_path, ["Artist - Song"])
    assert match == tmp_path / "Artist - Song (feat. Someone) [Explicit].flac"


def test_a_different_recording_is_not_a_match(tmp_path):
    _touch(tmp_path, "Artist - Song (Instrumental).flac")
    assert _find_audio_match_in_dir(tmp_path, ["Artist - Song"]) is None


def test_a_non_audio_namesake_is_not_a_match(tmp_path):
    _touch(tmp_path, "Artist - Song.lrc", "Artist - Song.jpg", "Artist - Song.FLAC")
    assert _find_audio_match_in_dir(tmp_path, ["Artist - Song"]) is None


def test_a_missing_folder_or_a_file_is_simply_no_match(tmp_path):
    assert _find_audio_match_in_dir(tmp_path / "nope", ["Song"]) is None
    _touch(tmp_path, "Song.flac")
    assert _find_audio_match_in_dir(tmp_path / "Song.flac", ["Song"]) is None


def test_a_miss_lists_the_folder_exactly_once(tmp_path, monkeypatch):
    _touch(tmp_path, *(f"Artist {i} - Track {i}.{ext}" for i in range(20) for ext in ("flac", "opus", "mp3")))
    calls = []
    real_scandir = os.scandir

    def counting_scandir(path):
        calls.append(Path(path))
        return real_scandir(path)

    def no_glob(self, *args, **kwargs):
        raise AssertionError("globbed a folder the listing already covered")

    monkeypatch.setattr(utils.os, "scandir", counting_scandir)
    monkeypatch.setattr(Path, "glob", no_glob)
    monkeypatch.setattr(Path, "exists", lambda self, **kw: pytest.fail("stat'd a name the listing already covered"))

    assert _find_audio_match_in_dir(tmp_path, ["Nobody - Nothing", "Nothing"]) is None
    assert calls == [tmp_path]


def test_exact_match_skips_directories_and_broken_symlinks(tmp_path):
    (tmp_path / "Song.flac").mkdir()
    (tmp_path / "Song.opus").symlink_to(tmp_path / "missing")
    (tmp_path / "Song.m4a").symlink_to("Song.m4a")
    _touch(tmp_path, "Song.mp3")
    assert _find_audio_match_in_dir(tmp_path, ["Song"]) == tmp_path / "Song.mp3"


def test_a_symlink_to_an_audio_file_matches(tmp_path):
    _touch(tmp_path, "Target.flac")
    link = tmp_path / "Song.flac"
    link.symlink_to(tmp_path / "Target.flac")
    assert _find_audio_match_in_dir(tmp_path, ["Song"]) == link


def test_fallback_passes_skip_directories_and_broken_symlinks(tmp_path):
    (tmp_path / "SONG.flac").mkdir()
    (tmp_path / "SONG.opus").symlink_to(tmp_path / "missing")
    _touch(tmp_path, "SONG.mp3")
    assert _find_audio_match_in_dir(tmp_path, ["Song"]) == tmp_path / "SONG.mp3"
    assert _find_audio_match_in_dir(tmp_path, ["Song (feat. Someone)"]) == tmp_path / "SONG.mp3"
