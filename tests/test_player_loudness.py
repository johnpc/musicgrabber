"""Player tracks carry their loudness from sound analysis, so an app can even out volume."""

import math
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from library import library_index


def _db(with_sound: bool = True):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE library_files (root_path TEXT, relative_path TEXT, album TEXT)")
    if with_sound:
        db.execute("CREATE TABLE track_sound (root_path TEXT, relative_path TEXT, loudness REAL)")
    files = [
        ("Oasis/Morning Glory/01.flac", "Morning Glory", -8.0),
        ("Oasis/Morning Glory/02.flac", "Morning Glory", -14.0),
        ("Oasis/Morning Glory/03.flac", "Morning Glory", None),        # not analysed yet
        ("Oasis/Morning Glory/Bonus/04.flac", "Morning Glory", -2.0),  # another folder
        ("Singles/Quiet.flac", "", -100.0),                            # a failed reading
    ]
    for path, album, loud in files:
        db.execute("INSERT INTO library_files VALUES ('/music', ?, ?)", (path, album))
        if with_sound and loud is not None:
            db.execute("INSERT INTO track_sound VALUES ('/music', ?, ?)", (path, loud))
    return db


def _track(path, album=""):
    return {"path": path, "album": album}


def test_each_track_gets_its_loudness_and_its_albums_power_average():
    tracks = [_track("Oasis/Morning Glory/01.flac", "Morning Glory"), _track("Oasis/Morning Glory/03.flac", "Morning Glory")]
    library_index._add_loudness(_db(), "/music", tracks)
    album = round(10 * math.log10((10 ** -0.8 + 10 ** -1.4) / 2), 2)  # 01 and 02 only: same folder, analysed
    assert tracks[0] == {**_track("Oasis/Morning Glory/01.flac", "Morning Glory"), "loudness": -8.0, "album_loudness": album}
    assert tracks[1]["loudness"] is None and tracks[1]["album_loudness"] == album


def test_silence_and_albumless_tracks_say_nothing():
    tracks = [_track("Singles/Quiet.flac")]
    library_index._add_loudness(_db(), "/music", tracks)
    assert tracks[0]["loudness"] is None and tracks[0]["album_loudness"] is None


def test_no_sound_analysis_leaves_the_fields_empty_rather_than_failing():
    tracks = [_track("Oasis/Morning Glory/01.flac", "Morning Glory")]
    library_index._add_loudness(_db(with_sound=False), "/music", tracks)
    assert tracks[0]["loudness"] is None and tracks[0]["album_loudness"] is None
