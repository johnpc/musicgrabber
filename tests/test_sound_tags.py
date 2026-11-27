"""Stage 1 of "Songs like this one": genre, tempo, and recording ID in the index,
and a genre written on new downloads.

Real files from ffmpeg for the readers and the writer, a throwaway index database
for the schema upgrades, and canned MusicBrainz and Deezer answers (nobody is
asked anything).
"""

import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from library import library_index
from library.audio_probe import probe_file
from metadata import lookup, musicbrainz
from metadata.tags import write_genre_tag, write_musicbrainz_tags
from package_view import downloads

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")

FORMATS = [".flac", ".ogg", ".opus", ".mp3", ".m4a", ".aiff"]
MBID = "44444444-0000-0000-0000-000000000006"


# --- helpers -----------------------------------------------------------------

def _audio(tmp_path: Path, ext: str, name: str = "track") -> Path:
    path = tmp_path / f"{name}{ext}"
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", "anullsrc=r=44100:cl=mono", "-t", "0.5", "-y", str(path)],
            check=True,
        )
    except Exception:
        pytest.skip(f"ffmpeg could not produce {ext}")
    return path


def _tag(path: Path, genres=None, bpm=None) -> None:
    """Write a genre and a tempo the way each format's own taggers do, with Mutagen directly."""
    suffix = path.suffix.lower()
    if suffix in (".mp3", ".aiff"):
        from mutagen.id3 import ID3, ID3NoHeaderError, TBPM, TCON
        if suffix == ".mp3":
            try:
                id3 = ID3(str(path))
            except ID3NoHeaderError:
                id3 = ID3()
            container = None
        else:
            from mutagen.aiff import AIFF
            container = AIFF(str(path))
            if container.tags is None:
                container.add_tags()
            id3 = container.tags
        if genres:
            id3.add(TCON(encoding=3, text=genres))
        if bpm:
            id3.add(TBPM(encoding=3, text=[str(bpm)]))
        if container is not None:
            container.save()
        else:
            id3.save(str(path))
    elif suffix == ".m4a":
        from mutagen.mp4 import MP4
        audio = MP4(str(path))
        if genres:
            audio["\xa9gen"] = genres
        if bpm:
            audio["tmpo"] = [int(float(bpm))]
        audio.save()
    else:
        import mutagen
        audio = mutagen.File(str(path))
        if genres:
            audio["GENRE"] = genres
        if bpm:
            audio["BPM"] = [str(bpm)]
        audio.save()


# --- the probe reads genre, tempo, and recording ID --------------------------

@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_probe_reads_genre_tempo_and_recording_id(tmp_path, ext):
    path = _audio(tmp_path, ext)
    _tag(path, genres=["Trip Hop", "Electronic"], bpm=128)
    assert write_musicbrainz_tags(path, {"musicbrainz_trackid": MBID})

    info = probe_file(path)
    # ID3 as MusicGrabber saves it (v2.3) joins several genres with "/", the others keep each value.
    assert library_index.genre_terms(info["genre"]) == ["trip hop", "electronic"]
    if ext not in (".mp3", ".aiff"):
        assert info["genre"] == "Trip Hop; Electronic"
    assert info["bpm_tag"] == 128.0
    assert info["recording_mbid"] == MBID


@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_probe_of_a_bare_file_reports_none_not_junk(tmp_path, ext):
    info = probe_file(_audio(tmp_path, ext))
    assert info["genre"] is None
    assert info["bpm_tag"] is None
    assert info["recording_mbid"] is None


@needs_ffmpeg
def test_probe_makes_a_tempo_of_what_taggers_write(tmp_path):
    path = _audio(tmp_path, ".flac")
    for written, wanted in (("128.5", 128.5), ("120 BPM", 120.0), ("0", None), ("9000", None), ("fast", None)):
        _tag(path, bpm=written)
        assert probe_file(path)["bpm_tag"] == wanted, written


@needs_ffmpeg
def test_probe_ignores_a_recording_id_that_is_not_one(tmp_path):
    path = _audio(tmp_path, ".flac")
    write_musicbrainz_tags(path, {"musicbrainz_trackid": "not-a-uuid"})
    assert probe_file(path)["recording_mbid"] is None


@needs_ffmpeg
def test_probe_expands_an_id3v1_genre_number(tmp_path):
    path = _audio(tmp_path, ".mp3")
    _tag(path, genres=["(17)"])
    assert probe_file(path)["genre"] == "Rock"


# --- genre_terms -------------------------------------------------------------

@pytest.mark.parametrize("raw,terms", [
    ("Trip Hop; Electronic, Rock", ["trip hop", "electronic", "rock"]),
    ("Rap/Hip Hop", ["rap", "hip hop"]),
    ("  ROCK  ;  rock ", ["rock"]),
    ("Music", []),
    ("Other; Rock", ["rock"]),
    ("Unknown, , ;", []),
    ("(17)", []),
    ("Drum  &  Bass", ["drum & bass"]),
    ("", []),
    (None, []),
])
def test_genre_terms(raw, terms):
    assert library_index.genre_terms(raw) == terms


# --- the index: schema 6 -----------------------------------------------------

@pytest.fixture
def index(tmp_path, monkeypatch):
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    library_index.reset_for_tests()
    yield library_index
    library_index.reset_for_tests()


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "music"
    (root / "Massive Attack").mkdir(parents=True)
    return root


class Probe:
    """A probe_file stand-in that counts, and reports the new tags."""

    def __init__(self):
        self.calls = []

    def __call__(self, path):
        self.calls.append(str(path))
        return {
            "artist": "Massive Attack", "title": Path(path).stem, "album": "Mezzanine",
            "codec": "flac", "bitrate_kbps": 900, "duration": 300.0,
            "source": None, "source_quality": None, "source_codec": None,
            "source_bitrate_kbps": 0, "file_id": None, "track_no": 1, "disc_no": 1,
            "genre": "Trip Hop; Electronic", "bpm_tag": 88.0, "recording_mbid": MBID,
        }


def _track(root, name, payload=b"audio"):
    path = root / "Massive Attack" / name
    path.write_bytes(payload)
    return path


def _columns(index):
    with sqlite3.connect(str(index.LIBRARY_INDEX_DB_PATH)) as conn:
        return {row[1] for row in conn.execute("PRAGMA table_info(library_files)")}


def _age_the_index(index, version):
    """Turn a current index into the shape an older version left behind."""
    with sqlite3.connect(str(index.LIBRARY_INDEX_DB_PATH)) as conn:
        gone = ["genre", "bpm_tag", "recording_mbid"]
        if version <= 3:
            gone += ["track_no", "disc_no"]
        for column in gone:
            conn.execute(f"ALTER TABLE library_files DROP COLUMN {column}")
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    library_index.reset_for_tests()


def test_a_fresh_index_has_the_new_columns(index, library):
    _track(library, "Angel.flac")
    index.reconcile(library, probe=Probe())
    assert {"genre", "bpm_tag", "recording_mbid"} <= _columns(index)
    with sqlite3.connect(str(index.LIBRARY_INDEX_DB_PATH)) as conn:
        row = conn.execute("SELECT genre, bpm_tag, recording_mbid FROM library_files").fetchone()
    assert row == ("Trip Hop; Electronic", 88.0, MBID)


@pytest.mark.parametrize("version", [3, 4, 5])
def test_older_schemas_gain_the_columns_in_place_and_are_read_again(index, library, monkeypatch, version):
    """The index stays usable through the upgrade, every row is marked stale, and
    the next reconciliation reads each file once and fills the new columns."""
    _track(library, "Angel.flac")
    _track(library, "Teardrop.flac")
    epoch = _track(library, "Epoch.flac")
    os.utime(epoch, ns=(0, 0))  # a ripper's idea of a modification time
    index.reconcile(library, probe=Probe())
    _age_the_index(index, version)
    if version == 4:
        # Schema 4 marked "read me again" with a zero, and a file really at 0 looks the same.
        with sqlite3.connect(str(index.LIBRARY_INDEX_DB_PATH)) as conn:
            conn.execute("UPDATE library_files SET mtime_ns = 0 WHERE relative_path LIKE 'Massive Attack/Angel%'")
            conn.commit()

    monkeypatch.setattr(library_index, "probe_file",
                        lambda path: pytest.fail(f"the upgrade itself read a file: {path}"))
    assert index.init_index() is True
    assert {"genre", "bpm_tag", "recording_mbid", "track_no", "disc_no"} <= _columns(index)
    with sqlite3.connect(str(index.LIBRARY_INDEX_DB_PATH)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == library_index.SCHEMA_VERSION
        assert {r[0] for r in conn.execute("SELECT mtime_ns FROM library_files")} == {library_index._STALE_MTIME}
    # Usable meanwhile: rows kept, scan still published, duplicates still answered.
    assert index.file_count(library) == 3
    assert index.is_ready(library) is True
    assert len(index.find_by_tags(library, ["Massive Attack"], "Angel")) == 1

    probe = Probe()
    summary = index.reconcile(library, probe=probe)
    assert summary["probed"] == 3 and len(probe.calls) == 3, "epoch-dated file included"
    tags = index.sound_tags(library)
    assert all(t["genre_terms"] == ["trip hop", "electronic"] and t["bpm"] == 88.0 and t["mbid"] == MBID
               for t in tags.values())

    again = Probe()
    index.reconcile(library, probe=again)
    assert again.calls == [], "read once, and then left alone"


def test_a_half_finished_upgrade_picks_up_where_it_stopped(index, library):
    """A crash between the ALTERs and the version bump must not make the next start trip over a column it already has."""
    _track(library, "Angel.flac")
    index.reconcile(library, probe=Probe())
    _age_the_index(index, 5)
    with sqlite3.connect(str(index.LIBRARY_INDEX_DB_PATH)) as conn:
        conn.execute("ALTER TABLE library_files ADD COLUMN genre TEXT")
        conn.commit()
    assert index.init_index() is True
    assert {"genre", "bpm_tag", "recording_mbid"} <= _columns(index)
    assert index.file_count(library) == 1


def test_a_schema_that_is_not_ours_to_upgrade_is_still_rebuilt(index, library):
    _track(library, "Angel.flac")
    index.reconcile(library, probe=Probe())
    with sqlite3.connect(str(index.LIBRARY_INDEX_DB_PATH)) as conn:
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    library_index.reset_for_tests()
    assert index.init_index() is True
    assert index.file_count(library) == 0


@needs_ffmpeg
def test_a_real_scan_indexes_the_new_tags(index, library):
    path = library / "Massive Attack" / "Angel.flac"
    _audio(library / "Massive Attack", ".flac", "Angel")
    _tag(path, genres=["Trip Hop"], bpm=88)
    write_musicbrainz_tags(path, {"musicbrainz_trackid": MBID})
    index.reconcile(library)
    assert index.sound_tags(library)["Massive Attack/Angel.flac"]["mbid"] == MBID


# --- sound_tags --------------------------------------------------------------

def test_sound_tags_gives_ranking_what_it_needs(index, library):
    _track(library, "Angel.flac")
    index.reconcile(library, probe=Probe())
    tags = index.sound_tags(library)
    assert set(tags) == {"Massive Attack/Angel.flac"}
    assert tags["Massive Attack/Angel.flac"] == {
        "genre_terms": ["trip hop", "electronic"], "bpm": 88.0, "mbid": MBID,
        "artist_key": library_index._tag_keys("Massive Attack", "Angel")[0],
        "title_key": library_index._tag_keys("Massive Attack", "Angel")[1],
        "duration": 300.0,
    }


def test_sound_tags_of_an_untagged_row_are_empty_not_missing(index, library):
    _track(library, "Angel.flac")
    bare = Probe()
    bare_info = bare("Angel")
    bare_info.update(genre=None, bpm_tag=None, recording_mbid=None)
    probe = lambda path: dict(bare_info)  # noqa: E731
    index.reconcile(library, probe=probe)
    entry = index.sound_tags(library)["Massive Attack/Angel.flac"]
    assert entry["genre_terms"] == [] and entry["bpm"] is None and entry["mbid"] is None


def test_sound_tags_declines_before_the_first_complete_scan(index, library):
    assert index.sound_tags(library) is None


def test_sound_tags_declines_when_the_index_is_unusable(index, library, monkeypatch):
    _track(library, "Angel.flac")
    index.reconcile(library, probe=Probe())
    monkeypatch.setattr(library_index, "index_conn", lambda **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    assert index.sound_tags(library) is None


# --- writing a genre ---------------------------------------------------------

@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_a_genre_is_written_when_the_file_has_none(tmp_path, ext):
    path = _audio(tmp_path, ext)
    assert write_genre_tag(path, ["trip hop", "electronic"]) is True
    genre = probe_file(path)["genre"]
    assert library_index.genre_terms(genre) == ["trip hop", "electronic"]
    if ext not in (".mp3", ".aiff"):
        assert genre == "trip hop; electronic"


@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_a_genre_the_file_already_has_is_never_replaced(tmp_path, ext):
    path = _audio(tmp_path, ext)
    _tag(path, genres=["Shoegaze"])
    assert write_genre_tag(path, ["trip hop"]) is False
    assert probe_file(path)["genre"] == "Shoegaze"


@needs_ffmpeg
def test_a_blank_genre_counts_as_none(tmp_path):
    path = _audio(tmp_path, ".flac")
    _tag(path, genres=[" "])
    assert write_genre_tag(path, ["dub"]) is True
    assert probe_file(path)["genre"] == "dub"


@needs_ffmpeg
def test_writing_a_genre_leaves_the_other_tags_alone(tmp_path):
    path = _audio(tmp_path, ".mp3")
    _tag(path, bpm=90)
    write_musicbrainz_tags(path, {"musicbrainz_trackid": MBID})
    assert write_genre_tag(path, ["dub"]) is True
    info = probe_file(path)
    assert (info["bpm_tag"], info["recording_mbid"], info["genre"]) == (90.0, MBID, "dub")


def test_nothing_to_write_and_nowhere_to_write_it(tmp_path):
    assert write_genre_tag(tmp_path / "a.flac", []) is False
    assert write_genre_tag(tmp_path / "a.flac", None) is False
    assert write_genre_tag(tmp_path / "a.webm", ["dub"]) is False
    assert write_genre_tag(tmp_path / "missing.flac", ["dub"]) is False


# --- where the genre comes from ----------------------------------------------

def test_search_tags_are_filtered_down_to_genres():
    recording = {"tags": [
        {"name": "seen live", "count": 9}, {"name": "Rock", "count": 5}, {"name": "90s", "count": 4},
        {"name": "british", "count": 4}, {"name": "alternative rock", "count": 3},
        {"name": "trip hop", "count": 0}, {"name": "electronic", "count": 2}, {"name": "favourites", "count": 7},
        {"name": "dub", "count": 1},
    ]}
    assert musicbrainz.genre_names(recording) == ["rock", "alternative rock", "electronic"]
    assert musicbrainz.genre_names(recording, limit=1) == ["rock"]


def test_a_lookups_curated_genres_are_taken_as_they_come():
    entity = {"genres": [{"name": "Trip Hop", "count": 3}, {"name": "dub", "count": 9}],
              "tags": [{"name": "rock", "count": 50}]}
    assert musicbrainz.genre_names(entity) == ["dub", "trip hop"]


@pytest.mark.parametrize("entity", [None, {}, {"tags": None}, {"tags": ["rock"]}, {"tags": [{"count": 2}]},
                                    {"tags": [{"name": "rock", "count": "lots"}]}])
def test_no_genres_is_an_empty_list_not_an_error(entity):
    assert musicbrainz.genre_names(entity) == []


def test_a_text_search_hands_its_genres_to_the_metadata(monkeypatch):
    monkeypatch.setattr(musicbrainz, "get_setting_bool", lambda *a, **k: True)
    monkeypatch.setattr(musicbrainz, "_mb_find_best_recording", lambda *a, **k: {
        "id": MBID, "title": "Angel", "artist-credit": [{"name": "Massive Attack"}],
        "tags": [{"name": "trip hop", "count": 4}, {"name": "seen live", "count": 8}],
        "releases": [],
    })
    assert musicbrainz.lookup_musicbrainz("Massive Attack", "Angel")["genres"] == ["trip hop"]


def test_a_lookup_by_id_asks_for_genres_in_the_request_it_was_already_making(monkeypatch):
    """No new call: `genres` rides along in the include list of the existing request."""
    seen = {}

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"id": MBID, "genres": [{"name": "trip hop", "count": 2}], "releases": [
                {"id": "r1", "title": "Mezzanine", "date": "1998-04-20",
                 "release-group": {"id": "g1", "primary-type": "Album", "secondary-types": []},
                 "artist-credit": [{"name": "Massive Attack"}]}]}

    class Client:
        def __init__(self, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None, headers=None):
            seen["calls"] = seen.get("calls", 0) + 1
            seen["inc"] = params["inc"]
            return Response()

    monkeypatch.setattr(musicbrainz.httpx, "Client", Client)
    result = musicbrainz._lookup_musicbrainz_by_id(MBID, expected_artist="Massive Attack")
    assert seen["calls"] == 1 and "genres" in seen["inc"].split()
    assert result["genres"] == ["trip hop"]


def _deezer(monkeypatch, album):
    monkeypatch.setattr(lookup, "get_setting_bool", lambda *a, **k: True)
    monkeypatch.setattr(lookup.deezer, "search_tracks", lambda *a, **k: [
        {"id": 7, "title": "Angel", "artist": {"name": "Massive Attack"}, "album": {"id": 9, "title": "Mezzanine"}}])
    monkeypatch.setattr(lookup.deezer, "album", lambda album_id: album)


def test_deezer_names_the_album_genres_it_already_fetched(monkeypatch):
    _deezer(monkeypatch, {
        "record_type": "album", "release_date": "1998-04-20", "nb_tracks": 11,
        "genres": {"data": [{"id": 1, "name": "Electro"}, {"id": 2, "name": "Alternative"}, {"id": 3, "name": "Pop"}]},
    })
    meta = lookup.lookup_deezer_album("Massive Attack", "Angel")
    assert meta["genres"] == ["Electro", "Alternative"]


def test_deezer_saying_all_is_not_a_genre(monkeypatch):
    _deezer(monkeypatch, {"record_type": "album", "genres": {"data": [{"id": 0, "name": "All"}]}})
    assert "genres" not in lookup.lookup_deezer_album("Massive Attack", "Angel")


def test_deezer_genres_fill_a_gap_but_never_replace_musicbrainzs(monkeypatch):
    monkeypatch.setattr(lookup, "get_setting_bool", lambda *a, **k: True)
    monkeypatch.setattr(lookup, "lookup_deezer_album", lambda a, t: {"album": "Mezzanine", "genres": ["Electro"]})
    monkeypatch.setattr(lookup, "_lookup_metadata_musicbrainz", lambda *a, **k: {"title": "Angel", "genres": ["dub"]})
    assert lookup.lookup_metadata("Massive Attack", "Angel")["genres"] == ["dub"]
    monkeypatch.setattr(lookup, "_lookup_metadata_musicbrainz", lambda *a, **k: {"title": "Angel"})
    assert lookup.lookup_metadata("Massive Attack", "Angel")["genres"] == ["Electro"]


def test_deezer_is_not_asked_just_for_a_genre(monkeypatch):
    """MusicBrainz knew the album and had no genre: that is no reason for a Deezer call."""
    monkeypatch.setattr(lookup, "get_setting_bool", lambda *a, **k: True)
    monkeypatch.setattr(lookup, "lookup_deezer_album", lambda *a: pytest.fail("a new network call for a genre"))
    monkeypatch.setattr(lookup, "_lookup_metadata_musicbrainz", lambda *a, **k: {"title": "Angel", "album": "Mezzanine"})
    assert "genres" not in lookup.lookup_metadata("Massive Attack", "Angel")


# --- the setting, and the download path --------------------------------------

def test_the_setting_exists_and_is_on_by_default():
    from core.settings import SETTINGS_SCHEMA
    assert SETTINGS_SCHEMA["write_genre_tag"] == {"type": "bool", "default": True, "env": "WRITE_GENRE_TAG"}


@pytest.fixture
def written(monkeypatch):
    calls = []
    monkeypatch.setattr(downloads, "write_genre_tag", lambda path, genres: calls.append((path, genres)))
    return calls


def test_a_download_with_genres_gets_them_written(monkeypatch, written):
    monkeypatch.setattr(downloads, "get_setting_bool", lambda key, default=False, user_id=None: default)
    downloads._write_genre(Path("a.flac"), {"genres": ["trip hop"]}, user_id=None)
    assert written == [(Path("a.flac"), ["trip hop"])]


def test_the_setting_off_means_no_genre_is_written(monkeypatch, written):
    monkeypatch.setattr(downloads, "get_setting_bool",
                        lambda key, default=False, user_id=None: False if key == "write_genre_tag" else default)
    downloads._write_genre(Path("a.flac"), {"genres": ["trip hop"]}, user_id=None)
    assert written == []


@pytest.mark.parametrize("meta", [None, {}, {"genres": []}, {"album": "Mezzanine"}])
def test_a_lookup_that_found_no_genre_writes_none(monkeypatch, written, meta):
    monkeypatch.setattr(downloads, "get_setting_bool", lambda key, default=False, user_id=None: default)
    downloads._write_genre(Path("a.flac"), meta, user_id=None)
    assert written == []


@needs_ffmpeg
def test_the_whole_write_respects_a_genre_the_file_came_with(tmp_path, monkeypatch):
    monkeypatch.setattr(downloads, "get_setting_bool", lambda key, default=False, user_id=None: default)
    path = _audio(tmp_path, ".opus")
    _tag(path, genres=["Shoegaze"])
    downloads._write_genre(path, {"genres": ["trip hop"]}, user_id=None)
    assert probe_file(path)["genre"] == "Shoegaze"
    bare = _audio(tmp_path, ".opus", "bare")
    downloads._write_genre(bare, {"genres": ["trip hop"]}, user_id=None)
    assert probe_file(bare)["genre"] == "trip hop"
