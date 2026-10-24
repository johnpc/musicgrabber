"""
Splitting a one-file album by its cue sheet (toolkit/cue.py).

Half the vinyl leftovers in SABnzbd's completed folder were one FLAC per album
or per side with a cue sheet (a ".cue.txt", as often as not) beside it, and
were turned away as images. The sheets here are the shapes those had. Cutting
uses the real ffmpeg, since sample-exact is the whole point.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from toolkit import cue  # noqa: E402
from toolkit.release_files import NotTheAlbum, album_tracks, check_file_names  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")

SHEET = '''REM GENRE Electronic
REM DATE 1981
PERFORMER "Kraftwerk"
TITLE "Computer World"
FILE "Kraftwerk - Computer World.wav" WAVE
  TRACK 01 AUDIO
    TITLE "Computer World"
    PERFORMER "Kraftwerk"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Pocket Calculator"
    INDEX 00 00:04:70
    INDEX 01 00:05:00
  TRACK 03 AUDIO
    TITLE "Numbers"
    INDEX 01 00:08:37
'''
TITLES = ["Computer World", "Pocket Calculator", "Numbers"]


def _image(path: Path, seconds: float = 12.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={seconds}:sample_rate=44100", "-c:a", "flac", str(path)],
                   check=True)
    return path


def _samples(path: Path) -> int:
    return int(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=duration_ts", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True).stdout.strip())


# --- Reading the sheet ---

def test_a_sheet_lists_its_tracks_starting_at_index_01():
    tracks = cue.parse_cue(SHEET)

    assert [(t["number"], t["title"], round(t["start"], 3)) for t in tracks] == [
        (1, "Computer World", 0.0),
        (2, "Pocket Calculator", 5.0),       # its pregap (INDEX 00) stays with track 1
        (3, "Numbers", round(8 + 37 / 75, 3)),
    ]
    assert {t["file"] for t in tracks} == {"Kraftwerk - Computer World.wav"}
    assert tracks[0]["performer"] == "Kraftwerk"


def test_a_title_loses_its_own_track_number_and_stray_spaces():
    """As typed on a real Taylor Swift vinyl rip's sheet, and Pink's "Hustle "."""
    sheet = ('FILE "a.flac" WAVE\n  TRACK 01 AUDIO\n    TITLE "01 - Tim McGraw"\n    INDEX 01 00:00:00\n'
             '  TRACK 02 AUDIO\n    TITLE "Hustle "\n    INDEX 01 01:00:00\n'
             '  TRACK 03 AUDIO\n    TITLE "22"\n    INDEX 01 02:00:00\n'
             '  TRACK 04 AUDIO\n    TITLE "7 Rings"\n    INDEX 01 03:00:00\n')

    assert [t["title"] for t in cue.parse_cue(sheet)] == ["Tim McGraw", "Hustle", "22", "7 Rings"]


def test_two_sheets_for_the_same_images_list_each_track_once(tmp_path):
    image = tmp_path / "Album.wv.wvp"
    image.write_bytes(b"x")
    (tmp_path / "Album.cue.txt").write_text(SHEET.replace("Kraftwerk - Computer World.wav", "Album.wav"))
    (tmp_path / "Album WV.cue.txt").write_text(SHEET.replace("Kraftwerk - Computer World.wav", "Album.wv"))

    assert [s["title"] for s in cue.segments(tmp_path, [image])] == TITLES


def test_data_tracks_and_tracks_without_a_start_are_left_out():
    sheet = '''FILE "a.flac" WAVE
  TRACK 01 AUDIO
    TITLE "One"
    INDEX 01 00:00:00
  TRACK 02 MODE1/2352
    TITLE "Enhanced CD stuff"
    INDEX 01 01:00:00
  TRACK 03 AUDIO
    TITLE "No index"
  TRACK 04 AUDIO
    TITLE "Only a pregap"
    INDEX 00 02:00:00
'''
    assert [t["title"] for t in cue.parse_cue(sheet)] == ["One"]


def test_a_sheet_in_windows_1252_or_with_a_bom_reads_the_same(tmp_path):
    sheet = 'FILE "a.flac" WAVE\n  TRACK 01 AUDIO\n    TITLE "Café del Mar"\n    INDEX 01 00:00:00\n'
    latin = tmp_path / "latin.cue"
    latin.write_bytes(sheet.encode("cp1252"))
    bom = tmp_path / "bom.cue"
    bom.write_bytes(sheet.encode("utf-8-sig"))

    assert cue.parse_cue(cue._text(latin))[0]["title"] == "Café del Mar"
    assert cue.parse_cue(cue._text(bom))[0]["title"] == "Café del Mar"


# --- Pairing the sheet with its image ---

def test_a_sheet_written_for_the_wav_finds_the_flac_it_became(tmp_path):
    image = tmp_path / "Kraftwerk - Computer World.flac"
    image.write_bytes(b"x")
    (tmp_path / "Kraftwerk - Computer World.cue.txt").write_text(SHEET)

    found = cue.segments(tmp_path, [image])

    assert [(s["image"], s["title"], s["end"]) for s in found] == [
        (image, "Computer World", 5.0),
        (image, "Pocket Calculator", pytest.approx(8 + 37 / 75)),
        (image, "Numbers", None),            # runs to the end of the image
    ]


def test_one_sheet_beside_one_image_go_together_whatever_they_are_called(tmp_path):
    image = tmp_path / "CDImage.wv.wvp"
    image.write_bytes(b"x")
    (tmp_path / "rip.cue").write_text(SHEET)

    assert {s["image"] for s in cue.segments(tmp_path, [image])} == {image}


def test_one_sheet_can_describe_both_sides_of_a_record(tmp_path):
    side_a, side_b = tmp_path / "Side A.flac", tmp_path / "Side B.flac"
    for side in (side_a, side_b):
        side.write_bytes(b"x")
    (tmp_path / "album.cue").write_text(
        'FILE "Side A.flac" WAVE\n  TRACK 01 AUDIO\n    TITLE "One"\n    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n    TITLE "Two"\n    INDEX 01 04:00:00\n'
        'FILE "Side B.flac" WAVE\n  TRACK 03 AUDIO\n    TITLE "Three"\n    INDEX 01 00:00:00\n')

    found = cue.segments(tmp_path, [side_a, side_b])

    assert [(s["image"].name, s["title"], s["start"], s["end"]) for s in found] == [
        ("Side A.flac", "One", 0.0, 240.0),
        ("Side A.flac", "Two", 240.0, None),     # the end of side A, not the start of side B
        ("Side B.flac", "Three", 0.0, None),
    ]


def test_a_sheet_whose_image_is_missing_finds_nothing(tmp_path):
    other = tmp_path / "Something Else.flac"
    other.write_bytes(b"x")
    (tmp_path / "album.cue").write_text(SHEET)
    (tmp_path / "Another.flac").write_bytes(b"x")

    assert cue.segments(tmp_path, [other, tmp_path / "Another.flac"]) == []


# --- Handles ---

def test_a_handle_carries_the_cut_and_gives_it_back():
    base = "prowlarr://" + quote("Album #1/Side A.flac")   # a "#" in a path is always escaped

    assert cue.split_handle(cue.handle(base, 5.0, 8.493333)) == (base, (5.0, 8.493333))
    assert cue.split_handle(cue.handle(base, 240.0, None)) == (base, (240.0, None))
    assert cue.split_handle(base) == (base, None)
    assert cue.describe((185.5, None)) == "3:05.50-end"


# --- Cutting ---

@needs_ffmpeg
def test_a_cut_is_sample_exact_and_the_image_is_only_read(tmp_path):
    image = _image(tmp_path / "image.flac")
    before = image.read_bytes()

    cue.cut(image, 5.0, 8.0, tmp_path / "two.flac")
    cue.cut(image, 8.0, None, tmp_path / "three.flac")

    assert _samples(tmp_path / "two.flac") == 3 * 44100
    assert _samples(tmp_path / "three.flac") == 4 * 44100
    assert image.read_bytes() == before


@needs_ffmpeg
def test_a_cut_that_fails_leaves_nothing_behind(tmp_path):
    image = tmp_path / "image.flac"
    image.write_bytes(b"not audio at all")

    with pytest.raises(Exception, match="could not cut a track out of image.flac"):
        cue.cut(image, 0.0, 1.0, tmp_path / "out.flac")
    assert not (tmp_path / "out.flac").exists()


# --- Releases ---

@needs_ffmpeg
def test_an_image_with_its_sheet_is_the_album(tmp_path):
    release = tmp_path / "Kraftwerk-Computer_World-VINYL-FLAC-1981"
    image = _image(release / "Kraftwerk - Computer World.flac")
    (release / "Kraftwerk - Computer World.cue.txt").write_text(SHEET)
    (release / "folder.jpg").write_bytes(b"jpeg")

    picks = album_tracks(release, "Kraftwerk", TITLES, [5, 3, 4])

    assert {i: (t["path"], t["start"], t["end"], t["seconds"]) for i, (t, _c) in picks.items()} == {
        0: (image, 0.0, 5.0, 5),
        1: (image, 5.0, pytest.approx(8 + 37 / 75), 3),
        2: (image, pytest.approx(8 + 37 / 75), None, 4),
    }


@needs_ffmpeg
def test_an_image_whose_sheet_is_short_of_the_album_says_that_instead(tmp_path):
    """A 12-track vinyl rip of a 16-track deluxe edition is the wrong edition."""
    release = tmp_path / "release"
    _image(release / "Kraftwerk - Computer World.flac", seconds=21 * 60)
    (release / "Kraftwerk - Computer World.cue").write_text(SHEET)

    with pytest.raises(NotTheAlbum, match="had only 3 of the 5 tracks"):
        album_tracks(release, "Kraftwerk", [*TITLES, "Computer Love", "It's More Fun to Compute"])


@needs_ffmpeg
def test_an_image_without_a_sheet_says_so(tmp_path):
    release = tmp_path / "release"
    _image(release / "Side A.flac", seconds=21 * 60)

    with pytest.raises(NotTheAlbum, match="with no cue sheet to split it by"):
        album_tracks(release, "Kraftwerk", TITLES)


def test_a_torrent_with_a_cue_sheet_is_let_through_on_its_audio():
    """Its file names say nothing of the tracks until the sheet is here to read."""
    check_file_names(["Album/Album.flac", "Album/Album.cue", "Album/cover.jpg"], "Kraftwerk", TITLES)
    with pytest.raises(NotTheAlbum, match="has none of the 3 tracks"):
        check_file_names(["Album/Album.flac", "Album/cover.jpg"], "Kraftwerk", TITLES)


@needs_ffmpeg
@pytest.mark.parametrize("module_name,scheme", [("prowlarr", "prowlarr://"), ("torrents", "torrent://")])
def test_a_cue_track_downloads_as_a_cut_and_the_image_stays(tmp_path, monkeypatch, module_name, scheme):
    import importlib
    source = importlib.import_module(f"sources.{module_name}")
    root = tmp_path / "downloads"
    image = _image(root / "Album" / "Side A.flac")
    monkeypatch.setattr(source, "_downloads_root", lambda: root)
    url = cue.handle(scheme + quote("Album/Side A.flac"), 5.0, 8.0)
    staged = tmp_path / "staging" / f"track{source._download_ext(url)}"
    staged.parent.mkdir()

    source.download(url, staged)

    assert staged.suffix == ".flac" and _samples(staged) == 3 * 44100
    assert image.is_file(), "the image stays in the client's folder, whole"
