"""Album artist, years, release ID, compilation flag, and the audio's own details,
read on a scan and handed to the player (index schema 10).

Real files from ffmpeg for the tag readers, a throwaway index for the upgrade,
and the player's routes over a fake probe for the album grouping.
"""

import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from library import library_index
from library.audio_probe import _read_year, probe_file
from test_player import client, library  # noqa: F401  (fixtures)

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")

RELEASE_A = "aaaaaaaa-0000-0000-0000-000000000001"
RELEASE_B = "bbbbbbbb-0000-0000-0000-000000000002"


# --- the probe reads them ------------------------------------------------------

@pytest.mark.parametrize("text, year", [
    ("1995", 1995), ("1995-10-02", 1995), ("1995-10-02T00:00:00", 1995), (" 2011", 2011),
    ("", None), (None, None), ("unknown", None), ("0000", None), ("95", None),
])
def test_a_year_is_the_four_digits_at_the_front(text, year):
    assert _read_year(text) == year


def _audio(tmp_path: Path, ext: str) -> Path:
    path = tmp_path / f"track{ext}"
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", "anullsrc=r=48000:cl=stereo", "-t", "0.5", "-y", str(path)],
            check=True,
        )
    except Exception:
        pytest.skip(f"ffmpeg could not produce {ext}")
    return path


def _tag(path: Path) -> None:
    """A 2011 remaster of a 1995 compilation, the way Picard tags each format."""
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        from mutagen.id3 import ID3, ID3NoHeaderError, TCMP, TDOR, TDRC, TPE2, TXXX
        try:
            id3 = ID3(str(path))
        except ID3NoHeaderError:
            id3 = ID3()
        id3.add(TPE2(encoding=3, text=["Various Artists"]))
        id3.add(TDRC(encoding=3, text=["2011-03-07"]))
        id3.add(TDOR(encoding=3, text=["1995"]))
        id3.add(TCMP(encoding=3, text=["1"]))
        id3.add(TXXX(encoding=3, desc="MusicBrainz Album Id", text=[RELEASE_A]))
        id3.save(str(path))
    elif suffix == ".m4a":
        from mutagen.mp4 import MP4, MP4FreeForm
        audio = MP4(str(path))
        audio["aART"] = ["Various Artists"]
        audio["\xa9day"] = ["2011-03-07"]
        audio["cpil"] = True
        audio["----:com.apple.iTunes:ORIGINALDATE"] = [MP4FreeForm(b"1995")]
        audio["----:com.apple.iTunes:MusicBrainz Album Id"] = [MP4FreeForm(RELEASE_A.encode())]
        audio.save()
    else:
        import mutagen
        audio = mutagen.File(str(path))
        audio["ALBUMARTIST"] = ["Various Artists"]
        audio["DATE"] = ["2011-03-07"]
        audio["ORIGINALDATE"] = ["1995"]
        audio["COMPILATION"] = ["1"]
        audio["MUSICBRAINZ_ALBUMID"] = [RELEASE_A]
        audio.save()


@needs_ffmpeg
@pytest.mark.parametrize("ext", [".flac", ".opus", ".mp3", ".m4a"])
def test_probe_reads_the_album_details(tmp_path, ext):
    path = _audio(tmp_path, ext)
    _tag(path)
    info = probe_file(path)
    assert info["album_artist"] == "Various Artists"
    assert (info["year"], info["original_year"]) == (2011, 1995)
    assert info["release_mbid"] == RELEASE_A
    assert info["compilation"] is True
    assert info["channels"] == 2
    if ext != ".opus":  # Opus always decodes at 48 kHz, and Mutagen reports no rate for it
        assert info["sample_rate_hz"] == 48000


@needs_ffmpeg
def test_a_bare_file_has_no_album_details_rather_than_junk(tmp_path):
    info = probe_file(_audio(tmp_path, ".flac"))
    assert (info["year"], info["original_year"], info["release_mbid"], info["compilation"]) == (None, None, None, None)


# --- the index stores them, and an older index catches up ----------------------

NEW_COLUMNS = {"album_artist", "year", "original_year", "release_mbid", "compilation",
               "sample_rate_hz", "bits_per_sample", "channels"}


class DetailProbe:
    def __call__(self, path):
        return {
            "artist": "Oasis", "title": Path(path).stem, "album": "Definitely Maybe",
            "codec": "flac", "bitrate_kbps": 900, "duration": 200.0, "file_id": None,
            "album_artist": "Oasis", "year": 2014, "original_year": 1994,
            "release_mbid": RELEASE_A, "compilation": False,
            "sample_rate_hz": 96000, "bits_per_sample": 24, "channels": 2,
        }


def _columns(db):
    with sqlite3.connect(str(db)) as conn:
        return {row[1] for row in conn.execute("PRAGMA table_info(library_files)")}


def test_schema_9_gains_the_columns_in_place_and_is_read_again(tmp_path, monkeypatch):
    db = tmp_path / "index.db"
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", db)
    monkeypatch.setattr(library_index, "library_problem", lambda: None)
    library_index.reset_for_tests()
    root = tmp_path / "music"
    (root / "Oasis").mkdir(parents=True)
    (root / "Oasis" / "Live Forever.flac").write_bytes(b"audio")
    try:
        library_index.reconcile(root, probe=DetailProbe())
        with sqlite3.connect(str(db)) as conn:
            for column in NEW_COLUMNS:
                conn.execute(f"ALTER TABLE library_files DROP COLUMN {column}")
            conn.execute("PRAGMA user_version = 9")
            conn.commit()
        library_index.reset_for_tests()

        assert library_index.init_index() is True
        assert NEW_COLUMNS <= _columns(db)
        assert library_index.file_count(root) == 1, "kept and usable through the upgrade"
        probe = DetailProbe()
        calls = []
        summary = library_index.reconcile(root, probe=lambda p: calls.append(p) or probe(p))
        assert summary["probed"] == 1 and len(calls) == 1
        with sqlite3.connect(str(db)) as conn:
            row = conn.execute(
                "SELECT album_artist, year, original_year, release_mbid, compilation, "
                "sample_rate_hz, bits_per_sample, channels FROM library_files").fetchone()
        assert row == ("Oasis", 2014, 1994, RELEASE_A, 0, 96000, 24, 2)
    finally:
        library_index.reset_for_tests()


# --- the player groups and describes albums with them --------------------------

# path: (artist, album, album artist, year, original year, release, compilation)
TAGS = {
    # The album artist names the album, whoever sings each track.
    "Albums/Blur/Parklife/01 - Girls & Boys.flac": ("Blur", "Parklife", "Blur", 1994, None, None, None),
    "Albums/Blur/Parklife/02 - End of a Century.flac": ("Blur feat. Phil Daniels", "Parklife", "Blur", 1994, None, None, None),
    "Albums/Blur/Parklife/03 - Tracy Jacks.flac": ("Phil Daniels", "Parklife", "Blur", 1994, None, None, None),
    # Flagged as a compilation, no album artist: Various, even with a track-artist majority.
    "Albums/Hits/Now 31/01 - One.flac": ("Oasis", "Now 31", None, 1995, None, None, 1),
    "Albums/Hits/Now 31/02 - Two.flac": ("Oasis", "Now 31", None, 1995, None, None, 1),
    "Albums/Hits/Now 31/03 - Three.flac": ("Pulp", "Now 31", None, 1995, None, None, 1),
    # Two releases of one album in one folder: two albums. The untagged track joins the bigger.
    "Albums/Oasis/Definitely Maybe/01 - Rock n Roll Star.flac": ("Oasis", "Definitely Maybe", "Oasis", 1994, None, RELEASE_A, None),
    "Albums/Oasis/Definitely Maybe/02 - Shakermaker.flac": ("Oasis", "Definitely Maybe", "Oasis", 1994, None, RELEASE_A, None),
    "Albums/Oasis/Definitely Maybe/03 - Live Forever.flac": ("Oasis", "Definitely Maybe", "Oasis", 1994, None, None, None),
    "Albums/Oasis/Definitely Maybe/01 - Rock n Roll Star (Remastered).flac": ("Oasis", "Definitely Maybe", "Oasis", 2014, 1994, RELEASE_B, None),
}


class AlbumProbe:
    def __call__(self, path):
        rel = str(path).split("/music/", 1)[1]
        artist, album, album_artist, year, original, release, compilation = TAGS[rel]
        return {
            "artist": artist, "title": Path(rel).stem.split(" - ")[-1], "album": album,
            "codec": "flac", "bitrate_kbps": 900, "duration": 200.0, "file_id": None,
            "track_no": int(Path(rel).stem[:2]), "album_artist": album_artist,
            "year": year, "original_year": original, "release_mbid": release, "compilation": compilation,
            "sample_rate_hz": 44100, "bits_per_sample": 16, "channels": 2,
        }


@pytest.fixture
def details_library(library):  # noqa: F811
    shutil.rmtree(library)
    for rel in TAGS:
        path = library / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        # Padded past any size the `library` fixture's deleted files had, so none is
        # ever taken for a rename of one (see test_player's album_library).
        path.write_bytes(b"audio:" + rel.encode() + b"\0" * 1024)
    summary = library_index.reconcile(library, probe=AlbumProbe())
    assert not summary.get("error"), summary
    return library


def test_albums_use_the_album_artist_the_compilation_flag_and_the_release(details_library, client):  # noqa: F811
    albums = client.get("/api/player/albums").json()["albums"]
    listed = [(a["name"], a["artist"], a["year"], a["tracks"], a["release"]) for a in albums]
    assert listed == [
        ("Definitely Maybe", "Oasis", 1994, 3, RELEASE_A),
        ("Definitely Maybe", "Oasis", 1994, 1, RELEASE_B),
        ("Now 31", "Various Artists", 1995, 3, ""),
        ("Parklife", "Blur", 1994, 3, ""),
    ], "the remaster dates from its original year; Various by flag; Blur by album artist"
    parklife = albums[3]
    assert parklife["artist_key"] and albums[2]["artist_key"] is None


def test_an_album_plays_by_its_release_when_its_name_is_two_albums(details_library, client):  # noqa: F811
    folder = "Albums/Oasis/Definitely Maybe"
    a = client.get("/api/player/album", params={"folder": folder, "album": "Definitely Maybe", "release": RELEASE_A}).json()
    b = client.get("/api/player/album", params={"folder": folder, "album": "Definitely Maybe", "release": RELEASE_B}).json()
    assert [t["title"] for t in a["tracks"]] == ["Rock n Roll Star", "Shakermaker", "Live Forever"]
    assert [t["title"] for t in b["tracks"]] == ["Rock n Roll Star (Remastered)"]
    plain = client.get("/api/player/album", params={"folder": folder, "album": "Definitely Maybe"}).json()
    assert len(plain["tracks"]) == 3, "no release given: the bigger one, as before"


def test_a_track_carries_the_details_and_a_lossless_verdict_only_while_it_holds(details_library, client):  # noqa: F811
    rel = "Albums/Blur/Parklife/01 - Girls & Boys.flac"
    with library_index.index_conn() as conn:
        size, mtime = conn.execute(
            "SELECT size_bytes, mtime_ns FROM library_files WHERE relative_path = ?", (rel,)).fetchone()
        conn.execute(
            "INSERT INTO lossless_checks (root_path, relative_path, size_bytes, mtime_ns, verdict, engine, checked_at) "
            "VALUES (?, ?, ?, ?, 'genuine', 'test', '2026-12-16')", (str(details_library), rel, size, mtime))
        conn.execute(
            "INSERT INTO lossless_checks (root_path, relative_path, size_bytes, mtime_ns, verdict, engine, checked_at) "
            "VALUES (?, ?, ?, ?, 'transcode', 'test', '2026-12-16')",
            (str(details_library), "Albums/Blur/Parklife/03 - Tracy Jacks.flac", 1, 1))
        second, size2, mtime2 = conn.execute(
            "SELECT relative_path, size_bytes, mtime_ns FROM library_files "
            "WHERE relative_path LIKE 'Albums/Blur/Parklife/02%'").fetchone()
        conn.execute(
            "INSERT INTO lossless_checks (root_path, relative_path, size_bytes, mtime_ns, verdict, codec, engine, checked_at) "
            "VALUES (?, ?, ?, ?, 'transcode', 'mp3', 'test', '2026-12-16')", (str(details_library), second, size2, mtime2))
        conn.commit()
    tracks = client.get("/api/player/album", params={"folder": "Albums/Blur/Parklife", "album": "Parklife"}).json()["tracks"]
    first, middle, third = tracks
    assert (middle["lossless"], middle["lossless_from"]) == ("transcode", "mp3")
    assert first["lossless_from"] is None
    assert (first["track_no"], first["album_artist"], first["year"], first["sample_rate_hz"],
            first["bits_per_sample"], first["channels"]) == (1, "Blur", 1994, 44100, 16, 2)
    assert first["lossless"] == "genuine"
    assert third["lossless"] is None, "a verdict about a different size and time is about a different file"


# --- better copies -------------------------------------------------------------

def _rank_row(codec, kbps=0, bits=16, rate=44100, lossless=None):
    return {"codec": codec, "bitrate_kbps": kbps, "bits_per_sample": bits, "sample_rate_hz": rate, "lossless": lossless}


def test_copies_rank_genuine_hi_res_first_and_transcodes_last():
    order = [
        _rank_row("flac", 2800, 24, 96000, "genuine"),
        _rank_row("flac", 900, 16, 44100, "probably_genuine"),
        _rank_row("flac", 2800, 24, 96000, "padded"),
        _rank_row("flac", 2800, 24, 96000, None),
        _rank_row("flac", 900, 16, 44100, None),
        _rank_row("flac", 900, 16, 44100, "suspicious"),
        _rank_row("opus", 320),
        _rank_row("mp3", 128),
        _rank_row("flac", 900, 16, 44100, "transcode"),
    ]
    ranks = [library_index._copy_rank(row) for row in order]
    assert ranks == sorted(ranks, reverse=True)
    assert ranks[1] == ranks[2], "padded hi-res is CD quality underneath, whatever its container says"


# path: (codec, kbps, bits, rate, duration, recording ID, lossless verdict)
COPIES = {
    "Singles/Oasis/Wonderwall.mp3": ("mp3", 128, 0, 44100, 258.0, None, None),
    "Albums/Oasis/Morning Glory/03 - Wonderwall.flac": ("flac", 2800, 24, 96000, 259.0, None, "genuine"),
    "Albums/Oasis/Live/07 - Wonderwall.flac": ("flac", 900, 16, 44100, 300.0, None, None),
    "Singles/Oasis/Supersonic.mp3": ("mp3", 320, 0, 44100, 280.0, "11111111-0000-0000-0000-000000000001", None),
    "Albums/Oasis/Definitely Maybe/04 - Supersonic.flac": ("flac", 900, 16, 44100, 280.0, "22222222-0000-0000-0000-000000000002", None),
    "Singles/Oasis/Cigarettes.mp3": ("mp3", 320, 0, 44100, 290.0, None, None),
    "Albums/Oasis/Definitely Maybe/06 - Cigarettes.flac": ("flac", 900, 16, 44100, 290.0, None, "transcode"),
}


class CopyProbe:
    def __call__(self, path):
        rel = str(path).split("/music/", 1)[1]
        codec, kbps, bits, rate, duration, mbid, _ = COPIES[rel]
        title = Path(rel).stem.split(" - ")[-1]
        return {
            "artist": "Oasis", "title": title, "album": Path(rel).parent.name, "codec": codec,
            "bitrate_kbps": kbps, "duration": duration, "file_id": None, "recording_mbid": mbid,
            "sample_rate_hz": rate, "bits_per_sample": bits or None, "channels": 2,
        }


@pytest.fixture
def copies_library(library):  # noqa: F811
    shutil.rmtree(library)
    for rel in COPIES:
        path = library / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"audio:" + rel.encode() + b"\0" * 1024)
    summary = library_index.reconcile(library, probe=CopyProbe())
    assert not summary.get("error"), summary
    with library_index.index_conn() as conn:
        for rel, (*_, verdict) in COPIES.items():
            if verdict:
                size, mtime = conn.execute(
                    "SELECT size_bytes, mtime_ns FROM library_files WHERE relative_path = ?", (rel,)).fetchone()
                conn.execute(
                    "INSERT INTO lossless_checks (root_path, relative_path, size_bytes, mtime_ns, verdict, engine, checked_at) "
                    "VALUES (?, ?, ?, ?, ?, 'test', '2026-12-16')", (str(library), rel, size, mtime, verdict))
        conn.commit()
    return library


def _better(client, query):  # noqa: F811
    tracks = client.get("/api/player/search", params={"q": query}).json()["tracks"]
    return {t["path"]: (t["better"] or {}).get("path") for t in tracks}


def test_a_lossy_single_points_at_the_genuine_hi_res_album_copy(copies_library, client):  # noqa: F811
    found = _better(client, "wonderwall")
    assert found["Singles/Oasis/Wonderwall.mp3"] == "Albums/Oasis/Morning Glory/03 - Wonderwall.flac"
    assert found["Albums/Oasis/Morning Glory/03 - Wonderwall.flac"] is None, "the best has nothing better"
    assert found["Albums/Oasis/Live/07 - Wonderwall.flac"] is None, "42 seconds longer: another recording"


def test_clashing_recording_ids_are_two_songs_whatever_the_tags_say(copies_library, client):  # noqa: F811
    assert _better(client, "supersonic")["Singles/Oasis/Supersonic.mp3"] is None


def test_a_transcode_loses_to_the_honest_lossy_copy(copies_library, client):  # noqa: F811
    found = _better(client, "cigarettes")
    assert found["Albums/Oasis/Definitely Maybe/06 - Cigarettes.flac"] == "Singles/Oasis/Cigarettes.mp3"
    assert found["Singles/Oasis/Cigarettes.mp3"] is None


def test_album_and_playlist_listings_name_better_copies_too(copies_library, client):  # noqa: F811
    single = client.get("/api/player/track", params={"path": "Singles/Oasis/Wonderwall.mp3"}).json()
    assert single["track"]["better"]["path"].endswith("03 - Wonderwall.flac")
    album = client.get("/api/player/album", params={"folder": "Albums/Oasis/Definitely Maybe", "album": "Definitely Maybe"}).json()
    cig = next(t for t in album["tracks"] if t["title"] == "Cigarettes")
    assert cig["better"]["path"] == "Singles/Oasis/Cigarettes.mp3"
    assert cig["better"]["better"] is None, "one level deep, never a chain"
