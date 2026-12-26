"""The full tag editor's field list (GitLab #114): one list, shared with the writers.

Real tiny files from ffmpeg, a round trip through every format, and drift
guards: a tag a writer gains that the list does not claim shows up as an
"other" tag in a file the writers just finished with, and these tests say so.
"""
import inspect
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from metadata import tagfields
from metadata.tagfields import (
    FIELD_BY_KEY, FIELDS, GROUPS, MULTI_SEPARATOR, TagFieldError, check_pairs, clean_changes, describe_tag_fields,
    read_field_values, read_other_tags, write_tag_fields,
)
from metadata.tags import (
    BASIC_TAGS, MB_ALL_TAGS, _MB_TAG_FORMATS, apply_metadata_to_file, apply_replaygain_tags, read_embedded_cover,
    set_playlist_comment, write_basic_tags, write_musicbrainz_tags,
)

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")

FORMATS = [".flac", ".aiff", ".mp3", ".m4a", ".ogg", ".opus"]
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82")

RELEASE_ID = "11111111-1111-1111-1111-111111111111"
ARTIST_ID_1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
ARTIST_ID_2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def _make(tmp_path: Path, ext: str) -> Path:
    path = tmp_path / f"track{ext}"
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", "anullsrc=r=44100:cl=mono", "-t", "0.5", "-y", str(path)],
            check=True,
        )
    except Exception:
        pytest.skip(f"ffmpeg could not produce {ext}")
    return path


def _everything_the_writers_set(path: Path) -> None:
    """Drive every writer with every argument it has, so any tag it can set is set."""
    apply_metadata_to_file(
        path, "Radiohead", "Airbag", album="OK Computer", year="1997", track_number=1, track_total=12,
        album_art_bytes=PNG, album_art_mime="image/png", album_artist="Radiohead", source="monochrome",
        source_quality="FLAC 16/44.1", file_id="file-id-1", source_codec="FLAC", source_bitrate_kbps=900,
        compilation=True, disc_number=1, disc_total=2,
    )
    write_basic_tags(path, {key: "2" if key.endswith(("number", "total")) else "1997-05-21" if key == "date"
                            else "x" for key in BASIC_TAGS})
    # ID3 dates must look like dates, or the writer's v2.3 conversion rightly drops them.
    write_musicbrainz_tags(path, {key: ["1997-05-21" if key == "originaldate" else "value-" + key]
                                  for key in MB_ALL_TAGS})
    apply_replaygain_tags(path, 1.5, 0.9, 2.5, 0.8, -18.0, replace_existing=True)
    set_playlist_comment(path, ["Driving"])


# ---------------------------------------------------------------------------
# The list itself
# ---------------------------------------------------------------------------

def test_the_list_is_well_formed():
    keys = [field.key for field in FIELDS]
    assert len(keys) == len(set(keys))
    assert {field.group for field in FIELDS} <= set(GROUPS)
    assert all(field.label and field.vorbis and field.id3 and field.mp4 for field in FIELDS)
    # Groups come out in order, so the editor can draw them as it meets them.
    positions = [GROUPS.index(field.group) for field in FIELDS]
    assert positions == sorted(positions)


def test_every_writer_table_entry_is_in_the_list():
    assert set(BASIC_TAGS) <= set(FIELD_BY_KEY)
    assert set(_MB_TAG_FORMATS) == set(MB_ALL_TAGS) <= set(FIELD_BY_KEY)


def test_every_table_entry_has_a_proper_label_and_place():
    """A new tag works in the editor at once, under a plain label; this asks someone to name it properly."""
    assert set(BASIC_TAGS) <= set(tagfields._BASIC_META), "give the new album tag a label in tagfields._BASIC_META"
    assert set(_MB_TAG_FORMATS) <= set(tagfields._MB_META), "give the new MusicBrainz tag a label in tagfields._MB_META"


def test_the_writers_arguments_are_all_accounted_for():
    """A new argument to apply_metadata_to_file is a new tag, or a new reason to read tagfields.py."""
    handled = {
        "file_path", "artist", "title", "album", "year", "track_number", "track_total", "album_artist", "source",
        "source_quality", "file_id", "source_codec", "source_bitrate_kbps", "compilation", "disc_number",
        "disc_total",
        "album_art_bytes", "album_art_mime",  # the cover, which the editor reports but does not edit
    }
    assert set(inspect.signature(apply_metadata_to_file).parameters) == handled
    replaygain = {"file_path", "track_gain_db", "track_peak", "album_gain_db", "album_peak", "reference_lufs",
                  "replace_existing"}
    assert set(inspect.signature(apply_replaygain_tags).parameters) == replaygain


# ---------------------------------------------------------------------------
# Real files
# ---------------------------------------------------------------------------

@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_nothing_the_writers_set_is_left_unclaimed_and_every_field_is_found(tmp_path, ext):
    path = _make(tmp_path, ext)
    before = {item["key"] for item in read_other_tags(path)}

    _everything_the_writers_set(path)

    stray = [item for item in read_other_tags(path) if item["key"] not in before]
    assert stray == [], f"the writers set tags that no field claims in {ext}: {stray}"
    values = read_field_values(path)
    missing = [key for key, value in values.items() if not value]
    assert missing == [], f"fields the writers set but the list could not find in {ext}: {missing}"
    assert describe_tag_fields(path)["cover"] is True


@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_a_file_with_nothing_in_it_reads_as_empty_fields(tmp_path, ext):
    path = _make(tmp_path, ext)

    described = describe_tag_fields(path)

    assert [field["key"] for field in described["fields"]] == [field.key for field in FIELDS]
    assert not any(field["value"] for field in described["fields"] if field["key"] != "title")
    assert all(field["editable"] for field in described["fields"])
    assert described["cover"] is False


def _add_unknown_tags(path: Path) -> None:
    suffix = path.suffix.lower()
    if suffix in (".flac", ".ogg", ".opus"):
        import mutagen
        audio = mutagen.File(str(path))
        audio["GENRE"] = ["Trip Hop"]
        audio["MYCUSTOMTAG"] = ["one", "two"]
        audio.save()
    elif suffix in (".mp3", ".aiff"):
        from mutagen.id3 import ID3, TCON, TXXX, ID3NoHeaderError
        from mutagen.aiff import AIFF
        if suffix == ".aiff":
            audio = AIFF(str(path))
            if audio.tags is None:
                audio.add_tags()
            tags = audio.tags
        else:
            try:
                tags = ID3(str(path))
            except ID3NoHeaderError:
                tags = ID3()
        tags.add(TCON(encoding=3, text=["Trip Hop"]))
        tags.add(TXXX(encoding=3, desc="MYCUSTOMTAG", text=["one"]))
        audio.save(v2_version=3) if suffix == ".aiff" else tags.save(str(path), v2_version=3)
    else:
        from mutagen.mp4 import MP4
        audio = MP4(str(path))
        audio["\xa9gen"] = ["Trip Hop"]
        audio["----:com.example:MYCUSTOMTAG"] = [b"one"]
        audio.save()


def _other(path: Path) -> dict:
    return {item["key"]: item["value"] for item in read_other_tags(path)}


@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_read_edit_clear_read_again_with_unknown_tags_and_cover_untouched(tmp_path, ext):
    path = _make(tmp_path, ext)
    apply_metadata_to_file(path, "Radiohead", "Airbag", album="OK Computer", year="1997", track_number=1,
                           track_total=12, album_art_bytes=PNG, album_art_mime="image/png",
                           source="monochrome", source_quality="FLAC 16/44.1")
    _add_unknown_tags(path)
    unknown = {key: value for key, value in _other(path).items()
               if "MYCUSTOMTAG" in key.upper() or key.lower().endswith("gen") or key.upper() in ("GENRE", "TCON")}
    assert len(unknown) == 2
    cover = read_embedded_cover(path)
    assert cover is not None

    # Read.
    values = read_field_values(path)
    assert (values["artist"], values["title"], values["album"]) == ("Radiohead", "Airbag", "OK Computer")
    assert (values["tracknumber"], values["tracktotal"], values["source"]) == ("1", "12", "monochrome")

    # Edit: one of each kind of field, a multi-valued one, and a number pair half.
    write_tag_fields(path, clean_changes({
        "album": "Kid A", "date": "2000-10-02", "tracktotal": "10", "source": "qobuz",
        "label": "Parlophone", "musicbrainz_albumid": RELEASE_ID,
        "musicbrainz_artistid": f"{ARTIST_ID_1}; {ARTIST_ID_2}", "comment": "Hello",
        "compilation": "1", "replaygain_track_gain": "-3.00 dB", "discnumber": "2",
    }))
    values = read_field_values(path)
    assert values["album"] == "Kid A" and values["date"] == "2000-10-02"
    assert (values["tracknumber"], values["tracktotal"]) == ("1", "10")
    assert values["discnumber"] == "2"
    assert values["source"] == "qobuz" and values["source_quality"] == "FLAC 16/44.1"
    assert values["label"] == "Parlophone" and values["musicbrainz_albumid"] == RELEASE_ID
    assert values["musicbrainz_artistid"] == f"{ARTIST_ID_1}{MULTI_SEPARATOR}{ARTIST_ID_2}"
    assert values["comment"] == "Hello" and values["compilation"] == "1"
    assert values["replaygain_track_gain"] == "-3.00 dB"
    assert (values["artist"], values["title"]) == ("Radiohead", "Airbag")

    # Clear: the emptied ones go, their neighbours stay.
    write_tag_fields(path, clean_changes({
        "album": "", "source": "", "label": "", "musicbrainz_artistid": "", "comment": "", "compilation": "",
        "replaygain_track_gain": "", "tracknumber": "", "discnumber": "",
    }))
    values = read_field_values(path)
    for key in ("album", "source", "label", "musicbrainz_artistid", "comment", "compilation",
                "replaygain_track_gain", "tracknumber", "discnumber"):
        assert values[key] == "", f"{key} should have gone from {ext}"
    assert values["date"] == "2000-10-02"
    assert values["source_quality"] == "FLAC 16/44.1"
    assert values["musicbrainz_albumid"] == RELEASE_ID
    assert (values["artist"], values["title"]) == ("Radiohead", "Airbag")

    # What nobody asked us to touch is as it was.
    assert {key: value for key, value in _other(path).items() if key in unknown} == unknown
    assert read_embedded_cover(path) is not None
    assert describe_tag_fields(path)["cover"] is True


@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_unknown_tags_are_listed_read_only_and_never_claimed(tmp_path, ext):
    path = _make(tmp_path, ext)
    apply_metadata_to_file(path, "A", "B", album="C")
    _add_unknown_tags(path)

    described = describe_tag_fields(path)

    other = {item["key"]: item["value"] for item in described["other"]}
    assert any("Trip Hop" in value for value in other.values())
    assert any("MYCUSTOMTAG" in key.upper() for key in other)
    assert not set(other) & {field["key"] for field in described["fields"]}


@needs_ffmpeg
def test_several_musicbrainz_artist_ids_are_several_values_in_the_file(tmp_path):
    path = _make(tmp_path, ".flac")

    write_tag_fields(path, clean_changes({"musicbrainz_artistid": f"{ARTIST_ID_1} ;  {ARTIST_ID_2};"}))

    from mutagen.flac import FLAC
    assert list(FLAC(str(path))["MUSICBRAINZ_ARTISTID"]) == [ARTIST_ID_1, ARTIST_ID_2]


@needs_ffmpeg
def test_an_empty_edit_touches_nothing(tmp_path):
    path = _make(tmp_path, ".flac")
    before = path.read_bytes()

    write_tag_fields(path, {})

    assert path.read_bytes() == before


@needs_ffmpeg
@pytest.mark.parametrize("ext", [".wav", ".webm"])
def test_a_file_type_the_writers_cannot_tag_is_shown_but_not_editable(tmp_path, ext):
    path = tmp_path / f"track{ext}"
    path.write_bytes(b"not really audio")

    described = describe_tag_fields(path)

    assert described["fields"] and not any(field["editable"] for field in described["fields"])
    with pytest.raises(TagFieldError):
        write_tag_fields(path, {"album": "Nope"})


# ---------------------------------------------------------------------------
# Checking what the editor sends
# ---------------------------------------------------------------------------

def test_clean_changes_rejects_unknown_fields_and_bad_numbers():
    with pytest.raises(TagFieldError, match="Unknown tag field"):
        clean_changes({"genre": "Trip Hop"})
    for bad in ("0", "-1", "x", "1.5", "10000"):
        with pytest.raises(TagFieldError, match="whole number"):
            clean_changes({"tracknumber": bad})
    with pytest.raises(TagFieldError, match="too long"):
        clean_changes({"comment": "x" * 1001})
    assert clean_changes({"tracknumber": " 3 ", "album": " Kid A ", "label": ""}) == \
        {"tracknumber": "3", "album": "Kid A", "label": ""}


def test_a_track_cannot_pass_its_total():
    current = {"tracknumber": "3", "tracktotal": "12", "discnumber": "", "disctotal": ""}
    check_pairs(current, {"tracknumber": "12"})
    with pytest.raises(TagFieldError, match="Track number"):
        check_pairs(current, {"tracktotal": "2"})
    with pytest.raises(TagFieldError, match="Disc number"):
        check_pairs(current, {"discnumber": "3", "disctotal": "2"})
