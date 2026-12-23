"""MusicBrainz IDs in downloaded files (GitLab #114).

The writer and reader over real files from ffmpeg, the rule that an album
folder's existing tracks decide the album ID, and finding a track on a release.
Offline: MusicBrainz is never asked; releases are canned.
"""
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from metadata import mbtags
from metadata.tags import (
    MB_ALL_TAGS, MB_ID_TAGS, apply_metadata_to_file, read_musicbrainz_album_id,
    read_musicbrainz_tags, write_musicbrainz_tags,
)

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")

FORMATS = [".flac", ".aiff", ".mp3", ".m4a", ".ogg", ".opus"]

RELEASE = {
    "id": "11111111-1111-1111-1111-111111111111",
    "title": "OK Computer",
    "barcode": "724385522925",
    "country": "GB",
    "status": "Official",
    "artist-credit": [{"name": "Radiohead", "joinphrase": "",
                       "artist": {"id": "a74b1b7f-71a5-4011-9441-d0b5e4122711", "sort-name": "Radiohead"}}],
    "release-group": {"id": "22222222-2222-2222-2222-222222222222", "primary-type": "Album",
                      "secondary-types": [], "first-release-date": "1997-05-21"},
    "label-info": [{"catalog-number": "NODATA 02", "label": {"name": "Parlophone"}}],
    "media": [{"position": 1, "format": "CD", "tracks": [
        {"id": "33333333-0000-0000-0000-000000000001", "position": 1, "title": "Airbag",
         "recording": {"id": "44444444-0000-0000-0000-000000000001", "title": "Airbag",
                       "isrcs": ["GBAYE9700121"]}},
        {"id": "33333333-0000-0000-0000-000000000006", "position": 6, "title": "Karma Police",
         "recording": {"id": "44444444-0000-0000-0000-000000000006", "title": "Karma Police",
                       "isrcs": ["GBAYE9700126"]}},
    ]}],
}


def _gen(path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "anullsrc=r=44100:cl=mono", "-t", "0.5", "-y", str(path)],
        check=True,
    )


def _audio(tmp_path: Path, ext: str, name: str = "track") -> Path:
    path = tmp_path / f"{name}{ext}"
    try:
        _gen(path)
    except Exception:
        pytest.skip(f"ffmpeg could not produce {ext}")
    return path


@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_ids_round_trip_and_survive_the_ordinary_tag_write(tmp_path, ext):
    f = _audio(tmp_path, ext)
    apply_metadata_to_file(f, "Radiohead", "Karma Police", album="OK Computer", year="1997")
    tags = mbtags.release_tags(RELEASE, track_title="Karma Police", track_number=6, disc_number=1, full=True)
    assert write_musicbrainz_tags(f, tags, clear=MB_ALL_TAGS)

    found = read_musicbrainz_tags(f)
    assert found["musicbrainz_albumid"] == [RELEASE["id"]]
    assert found["musicbrainz_trackid"] == ["44444444-0000-0000-0000-000000000006"]
    assert found["musicbrainz_releasetrackid"] == ["33333333-0000-0000-0000-000000000006"]
    assert found["musicbrainz_releasegroupid"] == ["22222222-2222-2222-2222-222222222222"]
    assert found["musicbrainz_albumartistid"] == ["a74b1b7f-71a5-4011-9441-d0b5e4122711"]
    assert found["isrc"] == ["GBAYE9700126"]
    assert found["label"] == ["Parlophone"]
    assert found["catalognumber"] == ["NODATA 02"]
    assert found["releasetype"] == ["album"]
    assert found["albumartistsort"] == ["Radiohead"]
    assert read_musicbrainz_album_id(f) == RELEASE["id"]

    # A later ordinary write (Track Upgrades, the tag editor) leaves them be.
    apply_metadata_to_file(f, "Radiohead", "Karma Police", album="OK Computer")
    assert read_musicbrainz_album_id(f) == RELEASE["id"]


@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_stale_ids_from_a_rip_are_cleared(tmp_path, ext):
    f = _audio(tmp_path, ext)
    write_musicbrainz_tags(f, {"musicbrainz_albumid": "99999999-9999-9999-9999-999999999999",
                               "musicbrainz_trackid": "88888888-8888-8888-8888-888888888888",
                               "label": "Bootleg Records"}, clear=())
    write_musicbrainz_tags(f, {"musicbrainz_trackid": "44444444-0000-0000-0000-000000000006"}, clear=MB_ID_TAGS)

    found = read_musicbrainz_tags(f)
    assert "musicbrainz_albumid" not in found
    assert found["musicbrainz_trackid"] == ["44444444-0000-0000-0000-000000000006"]
    # Release details are only managed with full tags on.
    assert found["label"] == ["Bootleg Records"]


def test_track_found_by_recording_then_position_then_unique_title():
    by_recording = mbtags.release_tags(RELEASE, recording_mbid="44444444-0000-0000-0000-000000000001")
    assert by_recording["musicbrainz_releasetrackid"] == "33333333-0000-0000-0000-000000000001"

    by_position = mbtags.release_tags(RELEASE, track_number=6)
    assert by_position["musicbrainz_trackid"] == "44444444-0000-0000-0000-000000000006"

    by_title = mbtags.release_tags(RELEASE, track_title="karma police")
    assert by_title["musicbrainz_releasetrackid"] == "33333333-0000-0000-0000-000000000006"


def test_a_track_not_on_the_release_keeps_the_album_ids_and_its_own_recording():
    tags = mbtags.release_tags(RELEASE, recording_mbid="55555555-5555-5555-5555-555555555555",
                               track_title="Lift", isrc="GBAYE1700001")
    assert tags["musicbrainz_albumid"] == RELEASE["id"]
    assert tags["musicbrainz_trackid"] == "55555555-5555-5555-5555-555555555555"
    assert tags["isrc"] == "GBAYE1700001"
    assert "musicbrainz_releasetrackid" not in tags


def test_full_tags_only_when_asked():
    plain = mbtags.release_tags(RELEASE, track_number=1)
    assert set(plain) <= set(MB_ID_TAGS)
    full = mbtags.release_tags(RELEASE, track_number=1, full=True)
    assert full["originaldate"] == "1997-05-21"
    assert full["media"] == "CD"
    assert full["releasestatus"] == "official"


@pytest.fixture
def canned_release(monkeypatch):
    asked = []

    def fetch(mbid):
        asked.append(mbid)
        return dict(RELEASE, id=mbid)

    monkeypatch.setattr(mbtags, "fetch_release_for_tags", fetch)
    monkeypatch.setattr(mbtags, "full_tags_enabled", lambda: False)
    return asked


def _download(folder, release="11111111-1111-1111-1111-111111111111", replacing=None):
    return mbtags.tags_for_download(
        album_folder=folder, album_release_mbid=release,
        recording_mbid=None, isrc=None, track_title="Karma Police",
        track_number=6, disc_number=1, replacing=replacing,
    )


def test_an_empty_album_folder_takes_the_jobs_release(tmp_path, canned_release):
    tags = _download(tmp_path)
    assert tags["musicbrainz_albumid"] == "11111111-1111-1111-1111-111111111111"


@needs_ffmpeg
def test_an_album_folder_with_ids_overrules_the_lookup(tmp_path, canned_release):
    neighbour = _audio(tmp_path, ".flac", "01 - Airbag")
    write_musicbrainz_tags(neighbour, {"musicbrainz_albumid": "66666666-6666-6666-6666-666666666666"})
    tags = _download(tmp_path, release="77777777-7777-7777-7777-777777777777")
    assert tags["musicbrainz_albumid"] == "66666666-6666-6666-6666-666666666666"
    assert canned_release == ["66666666-6666-6666-6666-666666666666"]


@needs_ffmpeg
def test_an_album_folder_without_ids_gets_no_album_id(tmp_path, canned_release):
    _audio(tmp_path, ".flac", "01 - Airbag")
    tags = mbtags.tags_for_download(
        album_folder=tmp_path, album_release_mbid="11111111-1111-1111-1111-111111111111",
        recording_mbid="44444444-0000-0000-0000-000000000006", isrc="GBAYE9700126",
        track_title="Karma Police", track_number=6, disc_number=1,
    )
    assert tags == {"musicbrainz_trackid": "44444444-0000-0000-0000-000000000006", "isrc": "GBAYE9700126"}
    assert canned_release == []


@needs_ffmpeg
def test_the_file_being_replaced_is_not_its_own_neighbour(tmp_path, canned_release):
    old = _audio(tmp_path, ".flac", "06 - Karma Police")
    tags = _download(tmp_path, replacing=old)
    assert tags["musicbrainz_albumid"] == "11111111-1111-1111-1111-111111111111"


def test_singles_and_playlists_use_the_looked_up_release(canned_release):
    tags = _download(None)
    assert tags["musicbrainz_albumid"] == "11111111-1111-1111-1111-111111111111"
    assert _download(None, release=None) == {}


def _job(**overrides):
    base = dict(playlists_dir=None, pl_album=None, override_dir=None, album={})
    base.update(overrides)
    return SimpleNamespace(**base)


def _finish_ids(monkeypatch, tmp_path, job, mb_metadata, tag_album="OK Computer", album_dir=None):
    from downloads import finish
    seen = {}
    monkeypatch.setattr(finish.mbtags, "tags_for_download", lambda **kw: seen.update(kw) or {})
    monkeypatch.setattr(finish, "write_musicbrainz_tags", lambda *a, **kw: True)
    finish._write_musicbrainz_ids(
        job, tmp_path / "staged.flac", tmp_path / "final.flac", album_dir, mb_metadata,
        tag_album=tag_album, tag_title="Karma Police", track_number=6, isrc="gbaye9700126",
    )
    return seen


LOOKUP = {"album": "OK Computer", "release_mbid": "11111111-1111-1111-1111-111111111111",
          "recording_id": "44444444-0000-0000-0000-000000000006"}


def test_a_single_claims_the_lookup_release_only_for_the_lookups_album(monkeypatch, tmp_path):
    seen = _finish_ids(monkeypatch, tmp_path, _job(), LOOKUP)
    assert seen["album_release_mbid"] == LOOKUP["release_mbid"]
    assert seen["recording_mbid"] == LOOKUP["recording_id"]
    assert seen["isrc"] == "GBAYE9700126"

    seen = _finish_ids(monkeypatch, tmp_path, _job(), LOOKUP, tag_album="Singles")
    assert seen["album_release_mbid"] is None


def test_an_album_job_uses_its_own_release_and_folder(monkeypatch, tmp_path):
    job = _job(override_dir=str(tmp_path), album={"release_mbid": "77777777-7777-7777-7777-777777777777",
                                                  "track_title": "Karma Police", "disc_number": 1})
    seen = _finish_ids(monkeypatch, tmp_path, job, LOOKUP, tag_album="OK Computer (Remastered)")
    assert seen["album_release_mbid"] == "77777777-7777-7777-7777-777777777777"
    assert seen["album_folder"] == tmp_path


def test_a_playlist_track_claims_no_album(monkeypatch, tmp_path):
    seen = _finish_ids(monkeypatch, tmp_path, _job(pl_album="Road Trip"), LOOKUP)
    assert seen["album_release_mbid"] is None and seen["album_folder"] is None
    assert seen["recording_mbid"] == LOOKUP["recording_id"]


def test_a_release_musicbrainz_will_not_serve_still_gives_its_album_id(monkeypatch):
    monkeypatch.setattr(mbtags, "fetch_release_for_tags", lambda mbid: None)
    monkeypatch.setattr(mbtags, "full_tags_enabled", lambda: False)
    tags = mbtags.tags_for_download(
        album_folder=None, album_release_mbid="11111111-1111-1111-1111-111111111111",
        recording_mbid="44444444-0000-0000-0000-000000000006", isrc=None,
        track_title="Karma Police", track_number=6, disc_number=1,
    )
    assert tags == {"musicbrainz_albumid": "11111111-1111-1111-1111-111111111111",
                    "musicbrainz_trackid": "44444444-0000-0000-0000-000000000006"}


def test_the_tag_editor_drops_the_ids_an_edit_makes_stale():
    from routes.jobs import _stale_musicbrainz_ids
    current = {"album": "OK Computer", "album_artist": "Radiohead"}
    assert _stale_musicbrainz_ids(current, "Kid A", "", False) == MB_ALL_TAGS
    assert _stale_musicbrainz_ids(current, "", "Thom Yorke", False) == MB_ALL_TAGS
    track_own = _stale_musicbrainz_ids(current, "OK Computer", "", True)
    assert "musicbrainz_trackid" in track_own and "musicbrainz_albumid" not in track_own
    # A year or track number fix, or saving it unchanged, keeps them all.
    assert _stale_musicbrainz_ids(current, "OK Computer", "Radiohead", False) == ()
    assert _stale_musicbrainz_ids(current, "", "", False) == ()


@pytest.mark.parametrize("full,looked_up,job,written", [
    (True, {}, {}, True),
    (False, {}, {}, False),                                      # release details are off
    (True, {"musicbrainz_albumid": "release"}, {}, False),       # could be another pressing
    (True, {}, {"pl_album": "Road Trip"}, False),                # tagged as the playlist
])
def test_a_sources_barcode_is_only_written_for_its_own_album(monkeypatch, tmp_path, full, looked_up, job, written):
    from downloads import finish
    tags = {}
    monkeypatch.setattr(finish.mbtags, "full_tags_enabled", lambda: full)
    monkeypatch.setattr(finish.mbtags, "tags_for_download", lambda **kw: dict(looked_up))
    monkeypatch.setattr(finish, "write_musicbrainz_tags", lambda path, found, **kw: tags.update(found))
    finish._write_musicbrainz_ids(
        _job(**job), tmp_path / "staged.flac", tmp_path / "final.flac", None, None,
        tag_album="Album", tag_title="Song", track_number=1, isrc="", barcode="886443927087",
    )
    assert ("barcode" in tags) is written
