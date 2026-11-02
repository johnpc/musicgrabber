"""Album duplicate matching stays fuzzy inside Albums and nowhere else."""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ingest import albums


def _album_root(monkeypatch, tmp_path: Path) -> Path:
    root = tmp_path / "Albums"
    root.mkdir()
    monkeypatch.setattr(albums, "get_albums_dir", lambda user_id=None: root)
    # Every album setting on, except albums as individual tracks, which would
    # send each missing track off to the real library; it has its own tests.
    monkeypatch.setattr(
        albums,
        "get_setting_bool",
        lambda name, default=False, user_id=None: name != "album_tracks_from_library",
    )
    return root


# ---------------------------------------------------------------------------
# Albums as individual tracks (GitLab #105)
# ---------------------------------------------------------------------------

_DIVA = [
    {"position": "1", "title": "Why", "isrc": None},
    {"position": "2", "title": "Walking on Broken Glass", "isrc": None},
    {"position": "3", "title": "Precious", "isrc": None},
]


def test_a_song_anywhere_in_the_library_counts_when_albums_are_individual_tracks(monkeypatch, tmp_path):
    """The report: beets had moved Diva's tracks out of the album folder, so
    every one of them was queued again."""
    root = _album_root(monkeypatch, tmp_path)
    album_dir = root / "Annie Lennox" / "Diva"
    album_dir.mkdir(parents=True)
    (album_dir / "Why.flac").write_bytes(b"audio")
    elsewhere = tmp_path / "Music" / "Annie Lennox" / "Diva" / "02 Walking on Broken Glass.flac"
    monkeypatch.setattr(albums, "check_duplicate",
                        lambda artist, title, user_id=None: elsewhere if title == "Walking on Broken Glass" else None)

    status = albums.album_track_status("Annie Lennox", "Diva", _DIVA, from_library=True)

    flags = [(t["title"], t["exists"], t["in_library"]) for t in status["tracks"]]
    assert flags == [("Why", True, False),
                     ("Walking on Broken Glass", True, True),
                     ("Precious", False, False)]
    assert [t["title"] for t in status["missing_tracks"]] == ["Precious"]


def test_the_library_is_not_asked_when_the_setting_is_off(monkeypatch, tmp_path):
    _album_root(monkeypatch, tmp_path)
    monkeypatch.setattr(albums, "check_duplicate",
                        lambda *a, **k: pytest.fail("asked the library with the setting off"))

    status = albums.album_track_status("Annie Lennox", "Diva", _DIVA)

    assert len(status["missing_tracks"]) == 3
    assert not any(t["in_library"] for t in status["tracks"])


def test_the_setting_switches_it_on_without_the_caller_asking(monkeypatch, tmp_path):
    _album_root(monkeypatch, tmp_path)
    monkeypatch.setattr(albums, "get_setting_bool", lambda name, default=False, user_id=None: True)
    monkeypatch.setattr(albums, "check_duplicate", lambda *a, **k: tmp_path / "somewhere.flac")

    status = albums.album_track_status("Annie Lennox", "Diva", _DIVA)

    assert status["missing_tracks"] == []


def test_equivalent_album_folder_and_numbered_track_are_reused(monkeypatch, tmp_path):
    root = _album_root(monkeypatch, tmp_path)
    existing_dir = root / "Knife Party" / "Lost Souls EP"
    existing_dir.mkdir(parents=True)
    existing_file = existing_dir / "01 - Ghost Train.flac"
    existing_file.write_bytes(b"audio")

    status = albums.album_track_status(
        "Knife Party",
        "Lost Souls",
        [{"position": "1", "title": "Ghost Train", "isrc": None}],
    )

    assert status["album_dir"] == existing_dir
    assert status["existing_tracks"][0]["title"] == "Ghost Train"
    assert albums.find_existing_album_track(
        "Knife Party", "Lost Souls", "Ghost Train"
    ) == existing_file


def test_punctuation_only_artist_and_album_differences_match(monkeypatch, tmp_path):
    root = _album_root(monkeypatch, tmp_path)
    existing_dir = root / "AC DC" / "Back-in Black"
    existing_dir.mkdir(parents=True)
    track = existing_dir / "Hells Bells.mp3"
    track.write_bytes(b"audio")

    assert albums.find_existing_album_track(
        "AC/DC", "Back in Black", "Hell's Bells"
    ) == track


def test_lookalike_single_outside_albums_is_never_considered(monkeypatch, tmp_path):
    _album_root(monkeypatch, tmp_path)
    unrelated = tmp_path / "Singles" / "Knife Party"
    unrelated.mkdir(parents=True)
    (unrelated / "Ghost Train.mp3").write_bytes(b"audio")

    assert albums.find_existing_album_track(
        "Knife Party", "Lost Souls", "Ghost Train"
    ) is None
    assert albums.album_on_disk("Knife Party", "Lost Souls") is False


def test_album_audio_count_is_confined_to_matching_album_folder(monkeypatch, tmp_path):
    root = _album_root(monkeypatch, tmp_path)
    album_dir = root / "RAYE" / "My 21st Century Blues"
    album_dir.mkdir(parents=True)
    (album_dir / "Escapism.flac").write_bytes(b"audio")
    (album_dir / "Hard Out Here.opus").write_bytes(b"audio")
    (album_dir / "cover.jpg").write_bytes(b"image")
    unrelated = root / "RAYE" / "Another Album"
    unrelated.mkdir()
    (unrelated / "Elsewhere.mp3").write_bytes(b"audio")

    assert albums.album_audio_file_count("RAYE", "My 21st Century Blues") == 2
    assert albums.album_on_disk("RAYE", "My 21st Century Blues") is True


@pytest.mark.parametrize(
    ("raw_status", "import_status", "actual", "expected", "display_status"),
    [
        ("queued", "completed", 15, 15, "complete"),
        ("queued", "completed", 12, 15, "incomplete"),
        ("queued", "processing", 12, 15, "downloading"),
        ("queued", "pending", 0, 15, "queued"),
        ("seen", None, 9, None, "on_disk"),
        ("queued", "completed", 0, 15, "failed"),
        ("queued", "cancelled", 0, 15, "cancelled"),
    ],
)
def test_watched_album_display_state_uses_live_disk_and_import_truth(
    raw_status, import_status, actual, expected, display_status
):
    state = albums.watched_album_display_state(
        raw_status, import_status, actual, expected
    )

    assert state["display_status"] == display_status
    assert state["audio_file_count"] == actual
    assert state["expected_track_count"] == expected
    assert state["on_disk"] is (actual > 0)


def test_completed_album_replaces_historical_queued_label():
    state = albums.watched_album_display_state(
        "queued", "completed", 17, 17
    )

    assert state == {
        "display_status": "complete",
        "status_detail": "17/17 tracks on disk",
        "on_disk": True,
        "audio_file_count": 17,
        "expected_track_count": 17,
    }


def test_track_numbers_use_musicbrainz_positions_as_given():
    """MusicBrainz's position is an integer even on a 12" LP; "A1" is its `number`."""
    tracks = [{"position": str(n), "disc_number": 1} for n in range(1, 12)]
    assert albums.album_track_numbers(tracks) == list(range(1, 12))


def test_side_letter_positions_count_along_their_disc_instead_of_crashing():
    """A tracklist from somewhere other than MusicBrainz may say A1, B1."""
    tracks = (
        [{"position": p, "disc_number": 1} for p in ("A1", "A2", "B1", "B2")]
        + [{"position": p, "disc_number": 2} for p in ("C1", "D1")]
        + [{"disc_number": 2}]  # no position at all
    )
    assert albums.album_track_numbers(tracks) == [1, 2, 3, 4, 1, 2, 3]


def test_a_multi_disc_vinyl_release_lists_rather_than_crashing(monkeypatch, tmp_path):
    root = _album_root(monkeypatch, tmp_path)
    (root / "Pink Floyd" / "The Wall").mkdir(parents=True)
    tracks = [
        {"position": "A1", "title": "In the Flesh?", "disc_number": 1, "disc_total": 2},
        {"position": "C1", "title": "Hey You", "disc_number": 2, "disc_total": 2},
    ]

    status = albums.album_track_status("Pink Floyd", "The Wall", tracks)

    assert [t["title"] for t in status["missing_tracks"]] == ["In the Flesh?", "Hey You"]


# ---------------------------------------------------------------------------
# Identity: the .albuminfo sidecar has the final say over folder names
# ---------------------------------------------------------------------------

BLUE, GREEN = "rg-weezer-1994", "rg-weezer-2001"


def _sidecar(folder: Path, **info):
    import json
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".albuminfo").write_text(json.dumps(info), encoding="utf-8")


def _no_musicbrainz(monkeypatch, answers=None):
    from package_view import downloads
    monkeypatch.setattr(downloads, "release_group_of", lambda mbid: (answers or {}).get(mbid))
    monkeypatch.setattr(downloads, "set_file_permissions", lambda *a, **k: None)


def test_a_different_album_with_the_same_name_gets_its_own_folder(monkeypatch, tmp_path):
    """Weezer's Blue and Green albums are both just "Weezer"."""
    root = _album_root(monkeypatch, tmp_path)
    _no_musicbrainz(monkeypatch)
    blue = root / "Weezer" / "Weezer"
    _sidecar(blue, release_mbid="rel-blue", release_group_mbid=BLUE)
    (blue / "01 - Buddy Holly.flac").write_bytes(b"audio")

    status = albums.album_track_status(
        "Weezer", "Weezer", [{"position": "1", "title": "Buddy Holly"}],
        year="2001", release_group_mbid=GREEN, first_release_year="2001",
    )

    assert status["album_dir"] == root / "Weezer" / "Weezer (2001)"
    assert status["existing_tracks"] == []  # Blue's Buddy Holly is not Green's


def test_the_same_album_is_reused_whatever_the_pressing(monkeypatch, tmp_path):
    root = _album_root(monkeypatch, tmp_path)
    _no_musicbrainz(monkeypatch)
    folder = root / "Radiohead" / "OK Computer (1997)"
    _sidecar(folder, release_mbid="rel-1997", release_group_mbid="rg-okc")

    status = albums.album_track_status(
        "Radiohead", "OK Computer", [{"position": "1", "title": "Airbag"}],
        year="2016", release_group_mbid="rg-okc", first_release_year="1997",
    )

    assert status["album_dir"] == folder


def test_a_folder_without_a_sidecar_is_still_matched_by_name(monkeypatch, tmp_path):
    """Lidarr's folders, and hand-made ones, have no identity to consult."""
    root = _album_root(monkeypatch, tmp_path)
    _no_musicbrainz(monkeypatch)
    lidarr = root / "Radiohead" / "OK Computer (1997)"
    lidarr.mkdir(parents=True)

    status = albums.album_track_status(
        "Radiohead", "OK Computer", [{"position": "1", "title": "Airbag"}],
        year="2016", release_group_mbid="rg-okc",
    )

    assert status["album_dir"] == lidarr


def test_an_old_sidecar_learns_its_album_once_and_remembers(monkeypatch, tmp_path):
    import json
    from package_view import downloads

    root = _album_root(monkeypatch, tmp_path)
    asked = []
    monkeypatch.setattr(downloads, "release_group_of", lambda mbid: asked.append(mbid) or BLUE)
    monkeypatch.setattr(downloads, "set_file_permissions", lambda *a, **k: None)
    blue = root / "Weezer" / "Weezer"
    _sidecar(blue, artist="Weezer", album="Weezer", release_mbid="rel-blue", year="1994")

    assert downloads.album_folder_identity(blue) == BLUE
    assert downloads.album_folder_identity(blue) == BLUE
    assert asked == ["rel-blue"]
    info = json.loads((blue / ".albuminfo").read_text(encoding="utf-8"))
    assert info["release_group_mbid"] == BLUE
    assert info["year"] == "1994"  # everything else left as it was


def test_unknown_identity_is_not_treated_as_a_different_album(monkeypatch, tmp_path):
    """MusicBrainz down, or a sidecar naming nothing: fall back to the name."""
    from package_view import downloads

    _no_musicbrainz(monkeypatch)
    folder = tmp_path / "Weezer"
    _sidecar(folder, release_mbid="rel-unknown")

    assert downloads.is_other_album(folder, GREEN) is False
    assert downloads.is_other_album(folder, None) is False


def test_auto_routing_passes_over_a_different_album_of_the_same_name(monkeypatch, tmp_path):
    from package_view import downloads

    _no_musicbrainz(monkeypatch)
    artist_dir = tmp_path / "Weezer"
    _sidecar(artist_dir / "Weezer", release_group_mbid=BLUE)

    assert downloads.existing_album_folder(artist_dir, "Weezer", GREEN) is None
    assert downloads.existing_album_folder(artist_dir, "Weezer", BLUE) == artist_dir / "Weezer"
    assert downloads.existing_album_folder(artist_dir, "Weezer") == artist_dir / "Weezer"
