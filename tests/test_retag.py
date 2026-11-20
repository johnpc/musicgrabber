"""Applying a MusicBrainz release to an album folder already in the library (GitLab #114 part 3).

Destructive by design, so the tests lean on what must not happen: keep never
overwrites, an unmatched file never gets another track's IDs, IDs a file
already has are not replaced without being asked twice, and nothing outside
the library is touched. Real files from ffmpeg, a canned release, and
MusicBrainz is never asked.
"""
import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from metadata import retag
from metadata.tags import (
    BASIC_TAGS, MB_ALL_TAGS, apply_metadata_to_file, read_basic_tags, read_musicbrainz_tags,
    write_basic_tags, write_musicbrainz_tags,
)

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")

FORMATS = [".flac", ".aiff", ".mp3", ".m4a", ".ogg", ".opus"]
RELEASE_ID = "11111111-1111-1111-1111-111111111111"
GROUP_ID = "22222222-2222-2222-2222-222222222222"
OTHER_ALBUM_ID = "99999999-9999-9999-9999-999999999999"


def _track(n: int, title: str) -> dict:
    return {"id": f"33333333-0000-0000-0000-00000000000{n}", "position": n, "title": title,
            "recording": {"id": f"44444444-0000-0000-0000-00000000000{n}", "title": title,
                          "isrcs": [f"GBAYE970012{n}"]}}


RELEASE = {
    "id": RELEASE_ID,
    "title": "OK Computer",
    "date": "1997-05-21",
    "country": "GB",
    "status": "Official",
    "artist-credit": [{"name": "Radiohead", "joinphrase": "",
                       "artist": {"id": "a74b1b7f-71a5-4011-9441-d0b5e4122711", "sort-name": "Radiohead"}}],
    "release-group": {"id": GROUP_ID, "primary-type": "Album", "secondary-types": [],
                      "first-release-date": "1997-05-21"},
    "label-info": [{"catalog-number": "NODATA 02", "label": {"name": "Parlophone"}}],
    "media": [{"position": 1, "format": "CD", "track-count": 3, "tracks": [
        _track(1, "Airbag"), _track(2, "Paranoid Android"), _track(3, "Subterranean Homesick Alien"),
    ]}],
}


def _gen(path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "anullsrc=r=44100:cl=mono", "-t", "0.5", "-y", str(path)],
        check=True,
    )


def _audio(folder: Path, name: str, ext: str = ".flac", *, title: str | None = None,
           track: int | None = None, album: str = "OK Computer", year: str | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}{ext}"
    try:
        _gen(path)
    except Exception:
        pytest.skip(f"ffmpeg could not produce {ext}")
    apply_metadata_to_file(path, "Radiohead", title or name, album=album, year=year, track_number=track)
    return path


def _by_name(plan: dict) -> dict:
    return {entry["name"]: entry for entry in plan["files"]}


# --- the album tag writer ------------------------------------------------------

def test_the_policy_table_covers_every_tag_both_writers_know():
    assert set(retag.FIELD_KEYS) == set(BASIC_TAGS) | set(MB_ALL_TAGS)
    assert len(retag.FIELD_KEYS) == len(set(retag.FIELD_KEYS))


@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_album_tags_are_written_and_cleared_in_every_format(tmp_path, ext):
    f = _audio(tmp_path, "track", ext, track=2)
    assert write_basic_tags(f, {"album": "New", "albumartist": "Radiohead", "date": "1997",
                                "tracktotal": 12, "discnumber": 1, "disctotal": 2})
    assert read_basic_tags(f) == {"album": "New", "albumartist": "Radiohead", "date": "1997",
                                  "tracknumber": "2", "tracktotal": "12", "discnumber": "1", "disctotal": "2"}
    assert write_basic_tags(f, {}, clear=["album", "tracktotal", "disctotal"])
    after = read_basic_tags(f)
    assert (after["album"], after["tracktotal"], after["disctotal"]) == ("", "", "")
    # Clearing a total leaves its number standing, in the formats that pair them too.
    assert (after["tracknumber"], after["discnumber"], after["albumartist"]) == ("2", "1", "Radiohead")


@needs_ffmpeg
def test_fields_not_named_are_left_exactly_as_they_were(tmp_path):
    f = _audio(tmp_path, "track", year="1997-05-21", track=4)
    assert write_basic_tags(f, {"album": "Something Else"})
    tags = read_basic_tags(f)
    assert tags["date"] == "1997-05-21"
    assert tags["tracknumber"] == "4"


@needs_ffmpeg
def test_a_vorbis_track_number_with_its_total_inside_is_read_and_rewritten_plainly(tmp_path):
    from mutagen.flac import FLAC
    f = _audio(tmp_path, "track")
    audio = FLAC(str(f))
    audio["TRACKNUMBER"] = "02/11"
    for name in ("TRACKTOTAL", "TOTALTRACKS"):
        if name in audio:
            del audio[name]
    audio.save()
    assert (read_basic_tags(f)["tracknumber"], read_basic_tags(f)["tracktotal"]) == ("2", "11")
    assert write_basic_tags(f, {"tracktotal": "12"})
    assert FLAC(str(f))["TRACKNUMBER"] == ["2"]
    assert read_basic_tags(f)["tracktotal"] == "12"


def test_a_format_with_nowhere_to_put_tags_says_so(tmp_path):
    f = tmp_path / "video.webm"
    f.write_bytes(b"not really")
    assert write_basic_tags(f, {"album": "x"}) is False


# --- the plan ------------------------------------------------------------------

def test_policy_defaults_keep_the_ids_and_follow_the_release_for_the_rest():
    policy = retag.default_policy()
    assert policy["musicbrainz_albumid"] == policy["musicbrainz_trackid"] == policy["isrc"] == "keep"
    assert policy["album"] == policy["label"] == "overwrite"
    assert retag.normalise_policy({"label": "clear"})["label"] == "clear"


@pytest.mark.parametrize("policy", [{"genre": "keep"}, {"album": "obliterate"}])
def test_a_policy_that_makes_no_sense_is_refused(policy):
    with pytest.raises(ValueError):
        retag.normalise_policy(policy)


@needs_ffmpeg
def test_tracks_are_matched_by_recording_then_position_then_title(tmp_path):
    album = tmp_path / "OK Computer"
    by_id = _audio(album, "a", title="Wrong Title", track=9)
    write_musicbrainz_tags(by_id, {"musicbrainz_trackid": "44444444-0000-0000-0000-000000000002"})
    _audio(album, "b", title="Something", track=1)
    _audio(album, "c", title="Subterranean Homesick Alien")
    plan = _by_name(retag.build_plan(sorted(album.iterdir()), RELEASE))
    assert plan["a.flac"]["track"]["position"] == 2
    assert plan["b.flac"]["track"]["position"] == 1
    assert plan["c.flac"]["track"]["position"] == 3
    assert plan["a.flac"]["fields"]["tracknumber"] == {"old": "9", "new": "2", "action": "write"}


@needs_ffmpeg
def test_an_unmatched_file_gets_the_album_but_never_a_tracks_identity(tmp_path):
    album = tmp_path / "OK Computer"
    stranger = _audio(album, "bonus", title="Lull (B-side)")
    plan = retag.build_plan([stranger], RELEASE)
    entry = plan["files"][0]
    assert not entry["matched"]
    assert entry["fields"]["musicbrainz_albumid"]["new"] == RELEASE_ID
    for key in ("musicbrainz_trackid", "musicbrainz_releasetrackid", "isrc", "tracknumber", "artistsort"):
        assert key not in entry["fields"] or entry["fields"][key]["new"] == "", key
    assert any("could not be matched" in w for w in plan["warnings"])
    retag.apply_plan(plan)
    tags = read_musicbrainz_tags(stranger)
    assert tags["musicbrainz_albumid"] == [RELEASE_ID]
    assert "musicbrainz_trackid" not in tags


@needs_ffmpeg
def test_two_files_claiming_one_track_get_neither_its_ids(tmp_path):
    album = tmp_path / "OK Computer"
    _audio(album, "01 - Airbag", title="Airbag", track=1)
    _audio(album, "01 - Airbag (copy)", title="Airbag", track=1)
    plan = retag.build_plan(sorted(album.iterdir()), RELEASE)
    assert all(not e["matched"] and e.get("clash") for e in plan["files"])
    assert any("matched a track another file also matched" in w for w in plan["warnings"])


@needs_ffmpeg
def test_keep_fills_a_blank_but_never_replaces_an_id(tmp_path):
    album = tmp_path / "OK Computer"
    blank = _audio(album, "01", title="Airbag", track=1)
    tagged = _audio(album, "02", title="Paranoid Android", track=2)
    write_musicbrainz_tags(tagged, {"musicbrainz_albumid": OTHER_ALBUM_ID})
    plan = retag.build_plan([blank, tagged], RELEASE)
    files = _by_name(plan)
    assert files["01.flac"]["fields"]["musicbrainz_albumid"]["action"] == "write"
    assert files["02.flac"]["fields"]["musicbrainz_albumid"]["action"] == "keep"
    assert plan["replaces_ids"] == 0
    # Still split across two album IDs afterwards, and the preview says so.
    assert any("different album IDs" in w for w in plan["warnings"])
    retag.apply_plan(plan)
    assert read_musicbrainz_tags(tagged)["musicbrainz_albumid"] == [OTHER_ALBUM_ID]
    assert read_musicbrainz_tags(blank)["musicbrainz_albumid"] == [RELEASE_ID]


@needs_ffmpeg
def test_overwriting_an_id_that_is_there_is_flagged_as_a_replacement(tmp_path):
    tagged = _audio(tmp_path / "OK Computer", "02", title="Paranoid Android", track=2)
    write_musicbrainz_tags(tagged, {"musicbrainz_albumid": OTHER_ALBUM_ID})
    plan = retag.build_plan([tagged], RELEASE, {"musicbrainz_albumid": "overwrite"})
    assert plan["replaces_ids"] == 1
    assert plan["files"][0]["replaces_ids"]
    assert any("play counts" in w for w in plan["warnings"])
    assert not any("different album IDs" in w for w in plan["warnings"])


@needs_ffmpeg
def test_clear_removes_and_overwrite_with_nothing_to_offer_leaves_alone(tmp_path):
    f = _audio(tmp_path / "OK Computer", "01", title="Airbag", track=1)
    write_musicbrainz_tags(f, {"label": "Parlophone", "barcode": "724385522925", "media": "Vinyl"})
    plan = retag.build_plan([f], RELEASE, {"media": "clear"})
    fields = plan["files"][0]["fields"]
    assert fields["media"]["action"] == "clear"
    assert fields["barcode"]["action"] == "keep"  # the release has no barcode to offer
    assert fields["label"]["action"] == "same"
    retag.apply_plan(plan)
    tags = read_musicbrainz_tags(f)
    assert "media" not in tags
    assert tags["barcode"] == ["724385522925"]


@needs_ffmpeg
def test_a_full_date_already_naming_the_year_is_not_cut_down(tmp_path):
    f = _audio(tmp_path / "OK Computer", "01", title="Airbag", track=1, year="1997-05-21")
    plan = retag.build_plan([f], RELEASE)
    assert plan["files"][0]["fields"]["date"]["action"] == "same"


@needs_ffmpeg
def test_applying_twice_has_nothing_left_to_do(tmp_path):
    album = tmp_path / "OK Computer"
    files = [_audio(album, f"0{n}", title=title, track=n, album="Ok Computer (Remaster)")
             for n, title in ((1, "Airbag"), (2, "Paranoid Android"), (3, "Subterranean Homesick Alien"))]
    plan = retag.build_plan(files, RELEASE)
    assert plan["changes"] == 3
    result = retag.apply_plan(plan)
    assert len(result["written"]) == 3 and not result["failed"]
    again = retag.build_plan(files, RELEASE)
    assert again["changes"] == 0
    tags = read_basic_tags(files[1])
    assert (tags["album"], tags["albumartist"], tags["tracktotal"]) == ("OK Computer", "Radiohead", "3")
    mb = read_musicbrainz_tags(files[1])
    assert mb["musicbrainz_trackid"] == ["44444444-0000-0000-0000-000000000002"]
    assert mb["catalognumber"] == ["NODATA 02"]


@needs_ffmpeg
def test_a_folder_that_does_not_fit_the_release_is_warned_about(tmp_path):
    f = _audio(tmp_path / "OK Computer", "01", title="Airbag", track=1)
    plan = retag.build_plan([f], RELEASE)
    assert any("has 1 track(s) and this release has 3" in w for w in plan["warnings"])


def test_a_file_that_cannot_take_tags_is_listed_and_left_alone(tmp_path):
    video = tmp_path / "clip.webm"
    video.write_bytes(b"not really")
    plan = retag.build_plan([video], RELEASE)
    assert plan["files"][0]["unsupported"] and plan["changes"] == 0
    assert retag.apply_plan(plan) == {"written": [], "failed": [], "unchanged": 1}
    assert video.read_bytes() == b"not really"


def test_the_public_plan_carries_no_paths_or_working(tmp_path):
    video = tmp_path / "clip.webm"
    video.write_bytes(b"x")
    public = retag.public_plan(retag.build_plan([video], RELEASE))
    assert not any(key.startswith("_") for entry in public["files"] for key in entry)
    json.dumps(public)


def test_albuminfo_is_repointed_only_when_there_is_one(tmp_path):
    assert retag.update_albuminfo(tmp_path, RELEASE) is False
    assert not (tmp_path / ".albuminfo").exists()
    (tmp_path / ".albuminfo").write_text(json.dumps({"artist": "Radiohead", "album": "OK Computer",
                                                     "release_mbid": OTHER_ALBUM_ID, "year": 2017}))
    assert retag.update_albuminfo(tmp_path, RELEASE) is True
    info = json.loads((tmp_path / ".albuminfo").read_text())
    assert info == {"artist": "Radiohead", "album": "OK Computer", "release_mbid": RELEASE_ID,
                    "release_group_mbid": GROUP_ID, "year": 1997}


# --- the routes ----------------------------------------------------------------

class _Library(type(Path())):
    """A Path that can carry the reindex and rescan calls the fixture records."""


@pytest.fixture
def library(tmp_path, monkeypatch):
    from core import utils as core_utils
    from routes import retag as retag_routes

    root = _Library(tmp_path / "music")
    root.mkdir()
    music_dir = lambda key, default="", user_id=None: str(root) if key == "music_dir" else default
    monkeypatch.setattr(retag_routes, "get_setting", music_dir)
    monkeypatch.setattr(core_utils, "get_setting", music_dir)
    monkeypatch.setattr(retag_routes, "fetch_release_for_tags",
                        lambda mbid: copy.deepcopy(RELEASE) if mbid == RELEASE_ID else None)
    monkeypatch.setattr(retag_routes, "_download_in_progress", lambda folder: False)
    reindexed, scans = [], []
    monkeypatch.setattr(retag_routes.library_index, "remove_file", lambda path: None)
    monkeypatch.setattr(retag_routes.library_index, "index_file", lambda path: reindexed.append(path))
    monkeypatch.setattr(retag_routes, "spawn_daemon_thread", lambda target, **kw: scans.append(target))
    root.reindexed, root.scans = reindexed, scans
    return root


@pytest.fixture
def client(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from core import middleware
    import app

    monkeypatch.setattr(middleware, "_check_users_exist", lambda: False)
    monkeypatch.setattr(middleware, "get_setting", lambda key, default="": default)
    monkeypatch.setattr(middleware, "_check_rate_limit", lambda ip: (True, 1))
    return TestClient(app.app, raise_server_exceptions=False)


ALBUM = "Albums/Radiohead/OK Computer"


@needs_ffmpeg
def test_preview_then_apply_through_the_api(library, client):
    folder = library / ALBUM
    airbag = _audio(folder, "01 - Airbag", title="Airbag", track=1)
    android = _audio(folder, "02 - Paranoid Android", title="Paranoid Android", track=2)
    write_musicbrainz_tags(android, {"musicbrainz_albumid": OTHER_ALBUM_ID})

    info = client.get("/api/retag/folder", params={"folder": ALBUM})
    assert info.status_code == 200, info.text
    assert info.json()["suggested_release_mbid"] == OTHER_ALBUM_ID

    body = {"folder": ALBUM, "release_mbid": RELEASE_ID, "policy": {"musicbrainz_albumid": "overwrite"}}
    preview = client.post("/api/retag/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["replaces_ids"] == 1
    assert read_basic_tags(airbag)["albumartist"] == ""  # a preview writes nothing

    refused = client.post("/api/retag/apply", json=body)
    assert refused.status_code == 409
    assert read_musicbrainz_tags(android)["musicbrainz_albumid"] == [OTHER_ALBUM_ID]

    applied = client.post("/api/retag/apply", json={**body, "confirm_replace_ids": True})
    assert applied.status_code == 200, applied.text
    assert applied.json()["written"] == 2
    assert read_musicbrainz_tags(android)["musicbrainz_albumid"] == [RELEASE_ID]
    assert read_basic_tags(airbag)["albumartist"] == "Radiohead"
    assert sorted(p.name for p in library.reindexed) == ["01 - Airbag.flac", "02 - Paranoid Android.flac"]
    assert len(library.scans) == 3


@needs_ffmpeg
def test_a_bad_policy_is_a_400_not_a_500(library, client):
    _audio(library / ALBUM, "01", title="Airbag", track=1)
    r = client.post("/api/retag/preview", json={"folder": ALBUM, "release_mbid": RELEASE_ID,
                                                "policy": {"album": "obliterate"}})
    assert r.status_code == 400


@needs_ffmpeg
def test_a_release_musicbrainz_will_not_describe_writes_nothing(library, client):
    f = _audio(library / ALBUM, "01", title="Airbag", track=1)
    before = f.read_bytes()
    r = client.post("/api/retag/apply", json={"folder": ALBUM, "release_mbid": OTHER_ALBUM_ID})
    assert r.status_code == 503
    assert f.read_bytes() == before


@pytest.mark.parametrize("folder", ["", "..", "../outside", f"{ALBUM}/../../..", "/etc", "Albums//Radiohead",
                                    "Albums/./Radiohead", "Albums\x00"])
def test_nothing_but_a_folder_inside_the_library_is_accepted(library, client, folder):
    (library / "Albums" / "Radiohead").mkdir(parents=True)
    for r in (client.get("/api/retag/folder", params={"folder": folder}),
              client.post("/api/retag/apply", json={"folder": folder, "release_mbid": RELEASE_ID})):
        assert r.status_code in (400, 404, 422), f"{folder!r} answered {r.status_code}"


@needs_ffmpeg
def test_a_symlinked_folder_or_track_is_not_followed(library, client, tmp_path):
    outside = tmp_path / "elsewhere"
    _audio(outside, "01", title="Airbag", track=1)
    (library / "Albums").mkdir(parents=True, exist_ok=True)
    (library / "Albums" / "Linked").symlink_to(outside, target_is_directory=True)
    assert client.get("/api/retag/folder", params={"folder": "Albums/Linked"}).status_code == 404

    real = library / ALBUM
    _audio(real, "02", title="Paranoid Android", track=2)
    (real / "01.flac").symlink_to(outside / "01.flac")
    r = client.post("/api/retag/apply", json={"folder": ALBUM, "release_mbid": RELEASE_ID})
    assert r.status_code == 200, r.text
    assert r.json()["written"] == 1
    assert read_basic_tags(outside / "01.flac")["albumartist"] == ""


def test_an_album_still_downloading_is_not_retagged(library, client, monkeypatch):
    from routes import retag as retag_routes
    folder = library / ALBUM
    folder.mkdir(parents=True)
    (folder / "01.flac").write_bytes(b"x")
    monkeypatch.setattr(retag_routes, "_download_in_progress", lambda path: True)
    r = client.post("/api/retag/apply", json={"folder": ALBUM, "release_mbid": RELEASE_ID})
    assert r.status_code == 409
    assert (folder / "01.flac").read_bytes() == b"x"


def test_pressings_from_a_pasted_release_link_select_that_release(library, client, monkeypatch):
    from routes import retag as retag_routes
    sibling = {**copy.deepcopy(RELEASE), "id": OTHER_ALBUM_ID, "country": "US", "date": "1997-07-01"}
    asked = []
    monkeypatch.setattr(retag_routes, "browse_release_pressings",
                        lambda group: asked.append(group) or [copy.deepcopy(RELEASE), sibling])
    r = client.get("/api/retag/pressings", params={"url": f"https://musicbrainz.org/release/{RELEASE_ID}"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert asked == [GROUP_ID]
    assert data["selected_release_mbid"] == RELEASE_ID
    assert [p["country"] for p in data["pressings"]] == ["GB", "US"]
    assert data["pressings"][0]["labels"] == ["Parlophone"] and data["pressings"][0]["track_count"] == 3


@pytest.mark.parametrize("params", [{"url": "https://open.spotify.com/album/abc"}, {"release_group": "not-a-uuid"}, {}])
def test_pressings_need_a_musicbrainz_link_or_group(library, client, params):
    assert client.get("/api/retag/pressings", params=params).status_code == 400
