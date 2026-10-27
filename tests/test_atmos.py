"""The album's Dolby Atmos version, queued beside the stereo one (Karl, 2026-10-27).

Its own folder and album tag, so Plex keeps the two apart; never converted;
fetched whole from Usenet or torrents or not at all.
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ingest import albums  # noqa: E402
from sources.base import Source  # noqa: E402

TRACKS = [
    {"title": "Drive", "disc_number": 1, "disc_total": 1, "seconds": 271},
    {"title": "Try Not to Breathe", "disc_number": 1, "disc_total": 1, "seconds": 230},
]


@pytest.fixture
def queued(monkeypatch, tmp_path):
    album_dir = tmp_path / "Albums" / "R.E.M" / "Automatic for the People (1992)"
    monkeypatch.setattr(albums, "fetch_album_release", lambda mbid: {
        "tracks": [dict(t) for t in TRACKS], "year": "1992", "title": "Automatic for the People",
        "release_group_mbid": "rg-1", "first_release_year": "1992"})
    monkeypatch.setattr(albums, "album_track_status", lambda *a, **k: {
        "album_dir": album_dir, "tracks": [dict(t) for t in TRACKS],
        "existing_tracks": [], "missing_tracks": [dict(t) for t in TRACKS]})
    monkeypatch.setattr(albums, "remember_release_tracks", lambda *a: None)
    monkeypatch.setattr(albums, "original_release_of_group", lambda group: None)
    monkeypatch.setattr(Source, "enabled", lambda self, user_id=None: self.id in ("prowlarr", "torrents"))
    calls = []

    def start(**kwargs):
        calls.append(kwargs)
        return "atmos-import"
    import ingest.bulk_import
    monkeypatch.setattr(ingest.bulk_import, "start_bulk_import_for_tracks", start)
    return album_dir, calls


def test_the_atmos_version_gets_its_own_folder_and_album(queued):
    album_dir, calls = queued

    result = albums.queue_atmos_album("R.E.M.", "Automatic for the People", "mbid-1")

    atmos_dir = album_dir.with_name("Automatic for the People (1992) (Dolby Atmos)")
    assert result == {"atmos_import_id": "atmos-import", "atmos_dir": str(atmos_dir)}
    # The tag the tracks get, so Plex never files both copies as one album.
    assert json.loads((atmos_dir / ".albuminfo").read_text())["album"] == "Automatic for the People (Dolby Atmos)"
    (call,) = calls
    assert call["atmos"] is True and call["convert_audio"] is False
    assert call["override_dir"] == str(atmos_dir)
    assert call["album_title"] == "Automatic for the People"  # searched for by its plain title
    assert set(call["preferred_sources"].split(",")) == {"prowlarr", "torrents"}
    assert [title for _artist, title in call["tracks"]] == ["Drive", "Try Not to Breathe"]


def test_an_atmos_folder_with_music_in_it_is_left_alone(queued):
    album_dir, calls = queued
    atmos_dir = album_dir.with_name(album_dir.name + " (Dolby Atmos)")
    atmos_dir.mkdir(parents=True)
    (atmos_dir / "01 - Drive.flac").write_bytes(b"x")

    result = albums.queue_atmos_album("R.E.M.", "Automatic for the People", "mbid-1")

    assert result["atmos_import_id"] is None and "already" in result["atmos_warning"]
    assert calls == []


def test_without_usenet_or_torrents_there_is_nowhere_to_look(queued, monkeypatch):
    _album_dir, calls = queued
    monkeypatch.setattr(Source, "enabled", lambda self, user_id=None: self.id == "monochrome")

    result = albums.queue_atmos_album("R.E.M.", "Automatic for the People", "mbid-1")

    assert result["atmos_import_id"] is None and "Prowlarr or Torrents" in result["atmos_warning"]
    assert calls == []


def test_only_whole_release_sources_are_offered_the_atmos_import(queued, monkeypatch):
    """Monochrome and Soulseek match albums too, but only ever have the stereo one."""
    _album_dir, calls = queued
    monkeypatch.setattr(Source, "enabled", lambda self, user_id=None: True)

    albums.queue_atmos_album("R.E.M.", "Automatic for the People", "mbid-1")

    assert set(calls[0]["preferred_sources"].split(",")) == {"prowlarr", "torrents"}


def test_the_atmos_version_is_of_the_original_album_not_the_anniversary_box(queued, monkeypatch):
    """Album downloads take the biggest pressing; an Atmos mix is of the record."""
    album_dir, calls = queued
    box = [dict(TRACKS[0]), dict(TRACKS[1])] + [{"title": f"Demo {n}", "disc_number": 2, "disc_total": 3} for n in range(40)]
    original = [dict(TRACKS[0]), dict(TRACKS[1])]
    monkeypatch.setattr(albums, "fetch_album_release", lambda mbid: {
        "tracks": box if mbid == "box" else original, "year": "2017" if mbid == "box" else "1992",
        "title": "Automatic for the People", "release_group_mbid": "rg-1", "first_release_year": "1992"})
    monkeypatch.setattr(albums, "original_release_of_group", lambda group: "original-1992")

    albums.queue_atmos_album("R.E.M.", "Automatic for the People", "box")

    (call,) = calls
    assert call["album_release_mbid"] == "original-1992" and call["album_year"] == "1992"
    assert [title for _artist, title in call["tracks"]] == ["Drive", "Try Not to Breathe"]
    # Still beside the stereo album's folder, wherever that is.
    assert call["override_dir"] == str(album_dir.with_name(album_dir.name + " (Dolby Atmos)"))
