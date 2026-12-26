"""Applying a MusicBrainz release to an album folder, or one file of it, already in the library (GitLab #114 part 3).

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
    BASIC_TAGS, MB_ALL_TAGS, apply_metadata_to_file, read_basic_tags, read_embedded_cover, read_musicbrainz_tags,
    write_basic_tags, write_cover, write_musicbrainz_tags,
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
    assert read_basic_tags(f)["artist"] == "Radiohead"
    assert write_basic_tags(f, {"album": "New", "albumartist": "Radiohead", "artist": "Thom Yorke", "date": "1997",
                                "tracktotal": 12, "discnumber": 1, "disctotal": 2})
    assert read_basic_tags(f) == {"album": "New", "albumartist": "Radiohead", "artist": "Thom Yorke",
                                  "date": "1997", "tracknumber": "2", "tracktotal": "12", "discnumber": "1",
                                  "disctotal": "2"}
    assert write_basic_tags(f, {}, clear=["album", "artist", "tracktotal", "disctotal"])
    after = read_basic_tags(f)
    assert (after["album"], after["artist"], after["tracktotal"], after["disctotal"]) == ("", "", "", "")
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

def test_policy_defaults_follow_the_release_but_keep_the_recording_and_artist_ids():
    policy = retag.default_policy()
    kept = {key for key, value in policy.items() if value == "keep"}
    assert kept == {"albumartist", "artist", "musicbrainz_albumartistid", "musicbrainz_trackid",
                    "musicbrainz_artistid", "isrc"}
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
    plan = retag.build_plan([blank, tagged], RELEASE, {"musicbrainz_albumid": "keep"})
    files = _by_name(plan)
    assert files["01.flac"]["fields"]["musicbrainz_albumid"]["action"] == "write"
    assert files["02.flac"]["fields"]["musicbrainz_albumid"]["action"] == "keep"
    assert plan["replaces_ids"] == 0
    assert any("1 file(s) will keep their old release ID" in w for w in plan["warnings"])
    # Still split across two album IDs afterwards, and the preview says so.
    assert any("different album IDs" in w for w in plan["warnings"])
    retag.apply_plan(plan)
    assert read_musicbrainz_tags(tagged)["musicbrainz_albumid"] == [OTHER_ALBUM_ID]
    assert read_musicbrainz_tags(blank)["musicbrainz_albumid"] == [RELEASE_ID]


@needs_ffmpeg
def test_picking_another_release_moves_the_whole_album_to_it(tmp_path):
    # A deluxe edition's IDs, the plain CD picked, and one bonus track.
    album = tmp_path / "OK Computer"
    song = _audio(album, "01", title="Airbag", track=1)
    bonus = _audio(album, "02", title="Lull (B-side)", track=9)
    old_track, recording = "55555555-0000-0000-0000-00000000000", "44444444-0000-0000-0000-000000000001"
    for n, path in enumerate((song, bonus)):
        write_musicbrainz_tags(path, {"musicbrainz_albumid": OTHER_ALBUM_ID, "isrc": "USWB10300001",
                                      "musicbrainz_releasetrackid": f"{old_track}{n}",
                                      **({"musicbrainz_trackid": recording} if path == song else {})})
    plan = retag.build_plan([song, bonus], RELEASE)
    assert plan["replaces_ids"] == 2 and any("play counts" in w for w in plan["warnings"])
    assert not any("old release ID" in w or "different album IDs" in w for w in plan["warnings"])
    retag.apply_plan(plan)

    tags, extra = read_musicbrainz_tags(song), read_musicbrainz_tags(bonus)
    assert tags["musicbrainz_albumid"] == extra["musicbrainz_albumid"] == [RELEASE_ID]
    assert tags["musicbrainz_releasegroupid"] == extra["musicbrainz_releasegroupid"] == [GROUP_ID]
    assert tags["musicbrainz_releasetrackid"] != [f"{old_track}0"]
    assert "musicbrainz_releasetrackid" not in extra
    assert tags["musicbrainz_trackid"] == [recording] and tags["isrc"] == extra["isrc"] == ["USWB10300001"]
    assert retag.build_plan([song, bonus], RELEASE)["replaces_ids"] == 0


@needs_ffmpeg
def test_a_bonus_dvd_does_not_make_the_folder_look_short(tmp_path):
    release = copy.deepcopy(RELEASE)
    release["media"].append({"position": 2, "format": "DVD-Video", "track-count": 1, "tracks": []})
    files = [_audio(tmp_path / "OK Computer", f"0{n}", title=t["title"], track=n)
             for n, t in enumerate(RELEASE["media"][0]["tracks"], 1)]
    assert not any("The folder has" in w for w in retag.build_plan(files, release)["warnings"])
    assert any("has 2 track(s) and this release has 3" in w for w in retag.build_plan(files[:2], release)["warnings"])


def test_defaults_saved_before_4_8_let_go_of_the_release_ids():
    old = {**retag.default_policy(), "musicbrainz_albumid": "keep", "musicbrainz_releasegroupid": "keep",
           "musicbrainz_releasetrackid": "clear", "label": "keep", "cover": "replace", "names": "credited"}
    policy = retag.parse_defaults(json.dumps(old), saved_in_app=True)["policy"]
    assert policy["musicbrainz_albumid"] == policy["musicbrainz_releasegroupid"] == "overwrite"
    assert policy["musicbrainz_releasetrackid"] == "clear" and policy["label"] == "keep"
    # Chosen since, or spelt out in the environment: that is a decision, and it stands.
    assert retag.parse_defaults(json.dumps(old))["policy"]["musicbrainz_albumid"] == "keep"
    text = retag.dump_defaults({"musicbrainz_albumid": "keep"}, "keep", "credited")
    assert retag.parse_defaults(text, saved_in_app=True)["policy"]["musicbrainz_albumid"] == "keep"
    assert json.loads(text) == {"musicbrainz_albumid": "keep", "cover": "keep", "names": "credited"}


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
    assert retag.apply_plan(plan) == {"written": [], "failed": [], "unchanged": 1, "skipped": []}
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
    monkeypatch.setattr(retag_routes, "get_singles_dir", lambda user_id: root / "Singles")
    monkeypatch.setattr(retag_routes, "get_albums_dir", lambda user_id: root / "Albums")
    monkeypatch.setattr(retag_routes, "fetch_release_for_tags",
                        lambda mbid: copy.deepcopy(RELEASE) if mbid == RELEASE_ID else None)
    monkeypatch.setattr(retag_routes, "_download_in_progress", lambda folder, file=None: False)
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
    monkeypatch.setattr(retag_routes, "_download_in_progress", lambda folder, file=None: True)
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


# --- one file on its own, and folders of more than one album -------------------

SINGLES = "Singles/Radiohead"
# The same recording twice: a bonus disc repeating the opener.
TWICE = {**copy.deepcopy(RELEASE), "media": copy.deepcopy(RELEASE["media"]) + [
    {"position": 2, "format": "CD", "track-count": 1, "tracks": [
        {**_track(1, "Airbag"), "id": "33333333-0000-0000-0000-000000000009", "position": 1}]}]}


@needs_ffmpeg
def test_a_single_is_matched_by_recording_then_a_title_found_once(tmp_path):
    by_id = _audio(tmp_path, "a", title="Not What MusicBrainz Calls It", track=7)
    write_musicbrainz_tags(by_id, {"musicbrainz_trackid": "44444444-0000-0000-0000-000000000002"})
    by_title = _audio(tmp_path, "b", title="Subterranean Homesick Alien")
    assert retag.build_plan([by_id], RELEASE, single=True)["files"][0]["track"]["position"] == 2
    assert retag.build_plan([by_title], RELEASE, single=True)["files"][0]["track"]["position"] == 3


@needs_ffmpeg
def test_a_singles_own_track_number_is_no_place_on_the_release(tmp_path):
    # Track 1 of its own single; folder mode would call it Airbag. One file must
    # not: it is offered the whole tracklist, with nothing picked or written.
    stranger = _audio(tmp_path, "creep", title="Creep", track=1, album="Creep")
    plan = retag.build_plan([stranger], RELEASE, single=True)
    choice = plan["track_choice"]
    assert choice["unmatched"] and choice["basis"] == "none" and choice["track_mbid"] is None
    assert choice["file_title"] == "Creep"
    assert len(choice["options"]) == 3  # every track on the release
    entry = plan["files"][0]
    assert entry["skipped"] and entry["reason"] == "Pick which track this is"
    assert plan["changes"] == 0 and not entry["matched"]


@needs_ffmpeg
def test_a_file_the_release_does_not_name_can_be_told_which_track_it_is(tmp_path):
    stranger = _audio(tmp_path, "creep", title="Creep", track=1, album="Creep")
    first = RELEASE["media"][0]["tracks"][0]
    for selector in ({"position": 1}, {"track_mbid": first["id"]}):
        plan = retag.build_plan([stranger], RELEASE, single=True, **selector)
        assert plan["track_choice"]["basis"] == "chosen" and plan["track_choice"]["unmatched"]
        assert plan["files"][0]["track"]["position"] == 1 and plan["changes"] == 1
    for selector, message in (({"disc": 2, "position": 1}, "no disc 2, track 1"),
                              ({"track_mbid": "99999999-0000-0000-0000-000000000000"}, "isn't on this release")):
        with pytest.raises(ValueError, match=message):
            retag.build_plan([stranger], RELEASE, single=True, **selector)


@needs_ffmpeg
def test_a_recording_on_the_release_twice_has_to_be_chosen(tmp_path):
    f = _audio(tmp_path, "airbag", title="Airbag")
    write_musicbrainz_tags(f, {"musicbrainz_trackid": "44444444-0000-0000-0000-000000000001"})
    guessed = retag.build_plan([f], TWICE, single=True)["track_choice"]
    assert [(o["disc"], o["position"]) for o in guessed["options"]] == [(1, 1), (2, 1)]
    assert guessed["same_recording"] and guessed["basis"] != "chosen"
    by_place = retag.build_plan([f], TWICE, single=True, disc=2, position=1)["files"][0]
    assert by_place["track"]["disc"] == 2
    assert by_place["fields"]["musicbrainz_releasetrackid"]["new"] == "33333333-0000-0000-0000-000000000009"
    by_id = retag.build_plan([f], TWICE, single=True, track_mbid="33333333-0000-0000-0000-000000000001")
    assert by_id["files"][0]["track"]["disc"] == 1
    assert by_id["track_choice"]["basis"] == "chosen"
    assert by_id["track_choice"]["track_mbid"] == "33333333-0000-0000-0000-000000000001"
    for selector in ({"disc": 3, "position": 1}, {"disc": 1, "position": 2},
                     {"track_mbid": RELEASE["media"][0]["tracks"][1]["id"]}):
        with pytest.raises(ValueError, match="does not match this file"):
            retag.build_plan([f], TWICE, single=True, **selector)
    title_only = _audio(tmp_path, "untagged-airbag", title="Airbag")
    assert not retag.build_plan([title_only], TWICE, single=True)["track_choice"]["same_recording"]
    plan = retag.build_plan([title_only], TWICE, single=True, disc=2, position=1)
    assert plan["files"][0]["track"]["disc"] == 2
    assert retag.build_plan([title_only], RELEASE, single=True)["track_choice"] is None


# "Levitating" twice on Future Nostalgia (GitLab #114): an original and a remix
# under one title, no recording ID in the file, and nothing in the UI could say which.
def _twins(first_ms: int | None, second_ms: int | None) -> dict:
    release = copy.deepcopy(RELEASE)
    tracks = release["media"][0]["tracks"]
    tracks[2] = {**_track(3, "Airbag"), "length": second_ms}
    tracks[0]["length"] = first_ms
    return release


@needs_ffmpeg
@pytest.mark.parametrize("own_track, lengths, picked, basis", [
    (3, (500, 520), 3, "position"),        # its own track number says track 3
    (7, (240_000, 500), 3, "length"),      # 0.5 s of file: track 3 is clearly nearer
    (None, (500, 520), 1, ""),             # a whisker apart, so it has to ask
    (None, (None, 500), 1, ""),            # no length to compare
])
def test_two_tracks_of_one_title_are_guessed_but_never_presumed(tmp_path, own_track, lengths, picked, basis):
    f = _audio(tmp_path, "levitating", title="Airbag", track=own_track)
    plan = retag.build_plan([f], _twins(*lengths), single=True)
    choice = plan["track_choice"]
    assert [o["position"] for o in choice["options"]] == [1, 3]
    assert plan["files"][0]["track"]["position"] == picked and choice["basis"] == basis
    assert choice["track_mbid"] == f"33333333-0000-0000-0000-00000000000{picked}"
    assert choice["length"] == pytest.approx(0.5, abs=0.1)


@needs_ffmpeg
def test_apply_will_not_write_a_guess_between_two_tracks(library, client, monkeypatch):
    from routes import retag as retag_routes

    monkeypatch.setattr(retag_routes, "fetch_release_for_tags", lambda mbid: _twins(500, 520))
    f = _audio(library / SINGLES, "Levitating", title="Airbag", track=3)
    before = f.read_bytes()
    body = {"file": f"{SINGLES}/Levitating.flac", "release_mbid": RELEASE_ID}
    preview = client.post("/api/retag/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["track_choice"]["basis"] == "position"
    refused = client.post("/api/retag/apply", json=body)
    assert refused.status_code == 400 and "2 times; say which" in refused.json()["detail"]
    assert f.read_bytes() == before
    chosen = client.post("/api/retag/apply", json={**body, "track_mbid": "33333333-0000-0000-0000-000000000001"})
    assert chosen.status_code == 200, chosen.text
    assert read_musicbrainz_tags(f)["musicbrainz_releasetrackid"] == ["33333333-0000-0000-0000-000000000001"]


@needs_ffmpeg
def test_a_single_skips_the_folder_warnings_but_not_the_ids_one(tmp_path):
    f = _audio(tmp_path, "airbag", title="Airbag", album="Airbag / How Am I Driving?")
    write_musicbrainz_tags(f, {"musicbrainz_albumid": OTHER_ALBUM_ID})
    plan = retag.build_plan([f], RELEASE, {"musicbrainz_albumid": "overwrite"}, single=True)
    assert plan["single"] and plan["replaces_ids"] == 1
    assert any("replace or remove" in w for w in plan["warnings"])
    assert not any("The folder has" in w or "different album IDs" in w for w in plan["warnings"])
    with pytest.raises(ValueError):
        retag.build_plan([f, f], RELEASE, single=True)


@needs_ffmpeg
def test_a_folder_of_several_albums_leaves_what_is_not_on_the_release_alone(tmp_path):
    folder = tmp_path / SINGLES
    airbag = _audio(folder, "Airbag", title="Airbag", album="OK Computer")
    creep = _audio(folder, "Creep", title="Creep", track=1, album="Pablo Honey")
    before = creep.read_bytes()
    plan = retag.build_plan(sorted(folder.iterdir()), RELEASE)
    entries = _by_name(plan)
    assert plan["mixed"]
    assert entries["Airbag.flac"]["matched"] and entries["Airbag.flac"]["changes"]
    assert entries["Creep.flac"]["skipped"] and entries["Creep.flac"]["changes"] == 0
    assert any("left alone" in w for w in plan["warnings"])
    assert not any("could not be matched" in w for w in plan["warnings"])
    retag.apply_plan(plan)
    assert creep.read_bytes() == before
    assert read_musicbrainz_tags(airbag)["musicbrainz_albumid"] == [RELEASE_ID]


@needs_ffmpeg
def test_different_release_ids_mark_a_folder_as_mixed_even_with_the_same_album_name(tmp_path):
    folder = tmp_path / SINGLES
    airbag = _audio(folder, "Airbag", title="Airbag", album="Singles")
    creep = _audio(folder, "Creep", title="Creep", album="Singles", track=1)
    write_musicbrainz_tags(airbag, {"musicbrainz_albumid": RELEASE_ID})
    write_musicbrainz_tags(creep, {"musicbrainz_albumid": OTHER_ALBUM_ID})
    files = sorted(folder.iterdir())
    assert retag.folder_summary(files, folder)["mixed"]
    plan = retag.build_plan(files, RELEASE)
    assert plan["mixed"]
    assert _by_name(plan)["Airbag.flac"]["matched"]
    assert _by_name(plan)["Creep.flac"]["skipped"]


@needs_ffmpeg
def test_the_folder_summary_lists_its_files_and_says_when_it_is_several_albums(tmp_path):
    folder = tmp_path / SINGLES
    _audio(folder, "Airbag", title="Airbag", album="OK Computer")
    _audio(folder, "Creep", title="Creep", album="Pablo Honey")
    summary = retag.folder_summary(sorted(folder.iterdir()), folder)
    assert summary["mixed"]
    assert [(f["name"], f["title"], f["album"]) for f in summary["files"]] == [
        ("Airbag.flac", "Airbag", "OK Computer"), ("Creep.flac", "Creep", "Pablo Honey")]
    album = tmp_path / "OK Computer"
    _audio(album, "01", title="Airbag", track=1)
    _audio(album, "02", title="Paranoid Android", track=2)
    assert not retag.folder_summary(sorted(album.iterdir()), album)["mixed"]


def _release_on(group_id: str, title: str, primary: str, secondary=(), date="2000", rid=None):
    return {"id": rid or f"{group_id[:8]}-0000-0000-0000-{date:0>12}", "title": title, "date": date,
            "artist-credit": [{"name": "Radiohead"}], "media": [{"format": "CD", "track-count": 12}],
            "release-group": {"id": group_id, "title": title, "primary-type": primary,
                              "secondary-types": list(secondary), "first-release-date": date}}


def test_the_albums_a_recording_is_on_come_grouped_with_the_studio_album_first():
    recording = {"id": "44444444-0000-0000-0000-000000000001", "releases": [
        _release_on("55555555-0000-0000-0000-000000000003", "Greatest Hits", "Album", ["Compilation"], "2008"),
        _release_on("55555555-0000-0000-0000-000000000002", "Airbag", "Single", (), "1998"),
        _release_on("55555555-0000-0000-0000-000000000001", "OK Computer", "Album", (), "1997-06-16"),
        _release_on("55555555-0000-0000-0000-000000000001", "OK Computer", "Album", (), "1997-05-21"),
    ]}
    groups = retag.group_recording_releases(recording)
    assert [g["title"] for g in groups] == ["OK Computer", "Airbag", "Greatest Hits"]
    assert [r["date"] for r in groups[0]["releases"]] == ["1997-05-21", "1997-06-16"]
    assert groups[0]["releases"][0]["track_count"] == 12 and groups[0]["artist"] == "Radiohead"
    assert retag.group_recording_releases({"releases": []}) == []


@pytest.fixture
def singles(library):
    folder = library / SINGLES
    airbag = _audio(folder, "Airbag", title="Airbag", album="OK Computer")
    creep = _audio(folder, "Creep", title="Creep", track=1, album="Pablo Honey")
    (folder / ".albuminfo").write_text('{"release_mbid": "untouched"}')
    return folder, airbag, creep


@needs_ffmpeg
def test_one_file_previewed_then_applied_through_the_api(library, client, singles):
    folder, airbag, creep = singles
    creep_before, info_before = creep.read_bytes(), (folder / ".albuminfo").read_text()
    body = {"file": f"{SINGLES}/Airbag.flac", "release_mbid": RELEASE_ID}

    summary = client.get("/api/retag/folder", params={"folder": SINGLES})
    assert summary.status_code == 200, summary.text
    assert summary.json()["mixed"] and len(summary.json()["files"]) == 2
    about = client.get("/api/retag/file", params={"file": body["file"]})
    assert about.status_code == 200, about.text
    assert (about.json()["title"], about.json()["album"]) == ("Airbag", "OK Computer")

    preview = client.post("/api/retag/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["file"] == body["file"] and len(preview.json()["files"]) == 1
    assert read_basic_tags(airbag)["albumartist"] == ""

    applied = client.post("/api/retag/apply", json=body)
    assert applied.status_code == 200, applied.text
    assert applied.json()["written"] == 1 and applied.json()["albuminfo_updated"] is False
    assert read_musicbrainz_tags(airbag)["musicbrainz_albumid"] == [RELEASE_ID]
    assert creep.read_bytes() == creep_before
    assert (folder / ".albuminfo").read_text() == info_before
    assert [p.name for p in library.reindexed] == ["Airbag.flac"]
    assert len(library.scans) == 3


@needs_ffmpeg
def test_a_file_not_on_the_release_is_a_400_and_untouched_until_told_which_track(library, client, singles):
    _folder, _airbag, creep = singles
    before = creep.read_bytes()
    body = {"file": f"{SINGLES}/Creep.flac", "release_mbid": RELEASE_ID}
    preview = client.post("/api/retag/preview", json=body)
    assert preview.status_code == 200
    assert preview.json()["track_choice"]["basis"] == "none" and preview.json()["changes"] == 0
    for selector, detail in (({}, "goes by this file's name"), ({"disc": 4, "position": 1}, "no disc 4")):
        r = client.post("/api/retag/apply", json={**body, **selector})
        assert r.status_code == 400 and detail in r.json()["detail"]
    assert creep.read_bytes() == before
    r = client.post("/api/retag/apply", json={**body, "track_mbid": RELEASE["media"][0]["tracks"][0]["id"]})
    assert r.status_code == 200 and r.json()["written"] == 1
    assert read_basic_tags(creep)["tracknumber"] == "1"


@needs_ffmpeg
def test_singles_with_the_same_fallback_album_are_a_shared_folder(library, client):
    folder = library / SINGLES
    airbag = _audio(folder, "Airbag", title="Airbag", album="Singles")
    creep = _audio(folder, "Creep", title="Creep", track=1, album="Singles")
    before = creep.read_bytes()
    sidecar = folder / ".albuminfo"
    sidecar.write_text('{"release_mbid": "untouched"}')

    summary = client.get("/api/retag/folder", params={"folder": SINGLES})
    assert summary.status_code == 200, summary.text
    assert summary.json()["mixed"]
    applied = client.post("/api/retag/apply", json={"folder": SINGLES, "release_mbid": RELEASE_ID})
    assert applied.status_code == 200, applied.text
    assert applied.json()["written"] == 1
    assert not applied.json()["albuminfo_updated"]
    assert read_basic_tags(airbag)["album"] == "OK Computer"
    assert creep.read_bytes() == before
    assert sidecar.read_text() == '{"release_mbid": "untouched"}'


@needs_ffmpeg
def test_a_file_directly_in_the_library_can_be_retagged(library, client):
    file = _audio(library, "Airbag", title="Airbag")
    summary = client.get("/api/retag/file", params={"file": file.name})
    assert summary.status_code == 200, summary.text
    assert summary.json()["file"] == file.name
    applied = client.post("/api/retag/apply", json={"file": file.name, "release_mbid": RELEASE_ID})
    assert applied.status_code == 200, applied.text
    assert applied.json()["written"] == 1


@pytest.mark.parametrize("body", [
    {},
    {"folder": ALBUM, "file": f"{ALBUM}/01.flac"},
    {"folder": ALBUM, "track_mbid": RELEASE_ID},
    {"folder": ALBUM, "position": 2},
    {"file": f"{ALBUM}/01.flac", "disc": 2},
    {"file": f"{ALBUM}/01.flac", "track_mbid": "not-a-uuid"},
    {"folder": ALBUM, "files": [f"{ALBUM}/01.flac"]},
    {"file": f"{ALBUM}/01.flac", "files": [f"{ALBUM}/01.flac"]},
    {"files": []},
    {"files": [f"{ALBUM}/01.flac"], "position": 2},
    {"files": [""]},
    {"folder": ALBUM, "cover": "frame it"},
])
def test_exactly_one_of_folder_file_or_files_is_wanted(library, client, body):
    r = client.post("/api/retag/preview", json={"release_mbid": RELEASE_ID, **body})
    assert r.status_code == 422, r.text


@needs_ffmpeg
def test_nothing_but_a_real_audio_file_inside_the_library_is_accepted(library, client, tmp_path):
    outside = tmp_path / "elsewhere"
    _audio(outside, "01", title="Airbag", track=1)
    real = library / SINGLES
    _audio(real, "Airbag", title="Airbag")
    (real / "cover.jpg").write_bytes(b"jpeg")
    (real / "Linked.flac").symlink_to(outside / "01.flac")
    (library / "Singles" / "Linked").symlink_to(outside, target_is_directory=True)
    (library / "Alias").symlink_to(library / "Singles", target_is_directory=True)
    for file in ("../elsewhere/01.flac", f"{SINGLES}/../../../elsewhere/01.flac", "/etc/passwd",
                 f"{SINGLES}/cover.jpg", f"{SINGLES}/Linked.flac", "Singles/Linked/01.flac",
                 "Alias/Radiohead/Airbag.flac", f"{SINGLES}/Missing.flac", f"{SINGLES}", f"{SINGLES}/Airbag.flac\x00"):
        for r in (client.get("/api/retag/file", params={"file": file}),
                  client.post("/api/retag/apply", json={"file": file, "release_mbid": RELEASE_ID})):
            assert r.status_code in (400, 404, 422), f"{file!r} answered {r.status_code}"
    assert read_basic_tags(outside / "01.flac")["albumartist"] == ""


@needs_ffmpeg
def test_one_file_waits_only_for_a_download_of_that_file(library, client, singles, monkeypatch):
    from routes import retag as retag_routes
    _folder, airbag, _creep = singles
    asked = []
    monkeypatch.setattr(retag_routes, "_download_in_progress",
                        lambda folder, file=None: asked.append(file) or file == airbag)
    r = client.post("/api/retag/apply", json={"file": f"{SINGLES}/Airbag.flac", "release_mbid": RELEASE_ID})
    assert r.status_code == 409 and "file" in r.json()["detail"]
    assert asked == [airbag]


@needs_ffmpeg
def test_single_file_retag_waits_only_for_an_active_download_to_its_path(library, client, singles):
    from downloads.finish import _download_destination

    _folder, airbag, creep = singles
    body = {"file": f"{SINGLES}/Airbag.flac", "release_mbid": RELEASE_ID}
    with _download_destination(airbag):
        r = client.post("/api/retag/apply", json=body)
        assert r.status_code == 409, r.text
    with _download_destination(creep):
        r = client.post("/api/retag/apply", json=body)
        assert r.status_code == 200, r.text
        assert r.json()["written"] == 1


def test_the_download_check_for_a_file_looks_at_that_file_alone(tmp_path, monkeypatch):
    import contextlib
    import sqlite3
    from routes import retag as retag_routes
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE jobs (final_path TEXT, override_dir TEXT, status TEXT)")
    conn.execute("CREATE TABLE bulk_imports (override_dir TEXT, status TEXT)")
    folder = tmp_path / SINGLES
    conn.execute("INSERT INTO jobs VALUES (?, ?, 'downloading')", (str(folder / "Creep.flac"), str(folder)))
    conn.execute("INSERT INTO jobs VALUES (NULL, NULL, 'queued')")  # a single with nowhere to go yet
    monkeypatch.setattr(retag_routes, "db_conn", contextlib.contextmanager(lambda: (yield conn)))
    assert retag_routes._download_in_progress(folder, folder / "Creep.flac")
    assert not retag_routes._download_in_progress(folder, folder / "Airbag.flac")
    assert retag_routes._download_in_progress(folder)  # the whole folder still waits


@needs_ffmpeg
def test_the_albums_a_files_recording_is_on(library, client, singles, monkeypatch):
    from metadata import musicbrainz
    _folder, airbag, _creep = singles
    recording_id = "44444444-0000-0000-0000-000000000001"
    write_musicbrainz_tags(airbag, {"musicbrainz_trackid": recording_id})
    fetched, searched = [], []
    recording = {"id": recording_id, "title": "Airbag", "releases": [
        _release_on(GROUP_ID, "OK Computer", "Album", (), "1997-05-21", rid=RELEASE_ID)]}
    monkeypatch.setattr(musicbrainz, "get_setting_bool", lambda key, default: True)
    monkeypatch.setattr(musicbrainz, "_mb_fetch_recording_with_releases",
                        lambda mbid, headers: fetched.append(mbid) or recording)
    monkeypatch.setattr(musicbrainz, "_mb_find_best_recording",
                        lambda artist, title, headers: searched.append((artist, title)) or recording)
    r = client.get("/api/retag/recordings", params={"file": f"{SINGLES}/Airbag.flac"})
    assert r.status_code == 200, r.text
    assert fetched == [recording_id] and not searched
    assert r.json()["groups"][0]["release_group_mbid"] == GROUP_ID

    assert client.get("/api/retag/recordings", params={"artist": "Radiohead", "title": "Creep"}).status_code == 200
    assert fetched == [recording_id, recording_id] and searched == [("Radiohead", "Creep")]

    monkeypatch.setattr(musicbrainz, "_mb_fetch_recording_with_releases", lambda *a: None)
    assert client.get("/api/retag/recordings", params={"artist": "Radiohead", "title": "Creep"}).status_code == 503
    assert client.get("/api/retag/recordings", params={"artist": "Radiohead"}).status_code == 400


def test_recording_releases_browse_past_the_lookup_cap(monkeypatch):
    from metadata import musicbrainz

    recording_id = "44444444-0000-0000-0000-000000000001"
    initial = [{"id": f"compilation-{n}"} for n in range(25)]
    album = {"id": RELEASE_ID}
    monkeypatch.setattr(musicbrainz, "get_setting_bool", lambda key, default: True)
    monkeypatch.setattr(musicbrainz, "_mb_fetch_recording_with_releases",
                        lambda mbid, headers: {"id": mbid, "releases": initial})
    monkeypatch.setattr("time.sleep", lambda delay: None)
    offsets = []

    def browse(url, *, params, **kwargs):
        import httpx

        assert url.endswith("/release/") and params["recording"] == recording_id
        offset = params["offset"]
        offsets.append(offset)
        return httpx.Response(200, json={"release-count": 26, "releases": [album] if offset else initial})

    monkeypatch.setattr(musicbrainz, "_mb_get_with_retry", browse)
    result = musicbrainz.recording_with_releases(recording_id)
    assert offsets == [0, 25]
    assert result["releases"] == initial + [album]


# --- several singles from one release ------------------------------------------


@needs_ffmpeg
def test_selected_files_each_need_their_own_track_and_the_rest_still_go(tmp_path):
    airbag = _audio(tmp_path, "Airbag", title="Airbag", track=7, album="Singles")
    android = _audio(tmp_path, "Paranoid Android", title="Paranoid Android", album="Singles")
    creep = _audio(tmp_path, "Creep", title="Creep", track=1, album="Pablo Honey")
    before = creep.read_bytes()

    plan = retag.build_plan([airbag, android, creep], copy.deepcopy(RELEASE), selected=True)
    files = _by_name(plan)
    assert files["Airbag.flac"]["matched"] and files["Airbag.flac"]["track"]["position"] == 1
    assert files["Paranoid Android.flac"]["matched"]
    assert files["Creep.flac"]["skipped"] and files["Creep.flac"]["reason"] == "Not on this release"
    assert plan["selected"] and not plan["mixed"]
    assert any("cannot be matched" in w for w in plan["warnings"])
    assert not any("The folder has" in w or "different album IDs" in w for w in plan["warnings"])

    result = retag.apply_plan(plan)
    assert sorted(p.name for p in result["written"]) == ["Airbag.flac", "Paranoid Android.flac"]
    assert result["skipped"] == [{"name": "Creep.flac", "reason": "Not on this release"}]
    assert creep.read_bytes() == before
    assert read_basic_tags(airbag)["tracknumber"] == "1"


@needs_ffmpeg
def test_a_selected_file_on_the_release_twice_waits_to_be_retagged_alone(tmp_path):
    release = copy.deepcopy(RELEASE)
    release["media"].append({"position": 2, "format": "CD", "track-count": 1,
                             "tracks": [copy.deepcopy(release["media"][0]["tracks"][0])]})
    airbag = _audio(tmp_path, "Airbag", title="Airbag")
    plan = retag.build_plan([airbag], release, selected=True)
    entry = _by_name(plan)["Airbag.flac"]
    assert entry["skipped"] and "retag it on its own" in entry["reason"]


@needs_ffmpeg
def test_selected_files_previewed_then_applied_through_the_api(library, client, monkeypatch):
    from routes import retag as retag_routes

    folder = library / SINGLES
    airbag = _audio(folder, "Airbag", title="Airbag", album="Singles")
    android = _audio(folder, "Paranoid Android", title="Paranoid Android", album="Singles")
    creep = _audio(folder, "Creep", title="Creep", album="Pablo Honey")
    busy = _audio(folder, "Subterranean Homesick Alien", title="Subterranean Homesick Alien", album="Singles")
    (folder / ".albuminfo").write_text('{"release_mbid": "untouched"}')
    names = [f"{SINGLES}/{p.name}" for p in (airbag, android, creep, busy)]
    body = {"files": names, "release_mbid": RELEASE_ID}

    preview = client.post("/api/retag/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["files"][0]["name"] == "Airbag.flac" and preview.json()["selected"]
    assert sum(1 for f in preview.json()["files"] if f.get("skipped")) == 1

    monkeypatch.setattr(retag_routes, "_download_in_progress",
                        lambda folder, file=None: file is not None and file.name == busy.name)
    before = busy.read_bytes(), creep.read_bytes()
    applied = client.post("/api/retag/apply", json=body)
    assert applied.status_code == 200, applied.text
    data = applied.json()
    assert data["written"] == 2 and data["files"] == names
    assert {s["name"]: s["reason"] for s in data["skipped"]} == {
        "Creep.flac": "Not on this release",
        "Subterranean Homesick Alien.flac": "A download is writing this file",
    }
    assert (busy.read_bytes(), creep.read_bytes()) == before
    assert read_musicbrainz_tags(android)["musicbrainz_albumid"] == [RELEASE_ID]
    assert (folder / ".albuminfo").read_text() == '{"release_mbid": "untouched"}'


# --- the cover ------------------------------------------------------------------

NEW_COVER = (b"\xff\xd8\xff\xe0" + b"new cover" * 40, "image/jpeg")
OLD_COVER = (b"\x89PNG\r\n\x1a\n" + b"old cover" * 40, "image/png")


@needs_ffmpeg
@pytest.mark.parametrize("ext", FORMATS)
def test_a_cover_is_replaced_and_removed_in_every_format(tmp_path, ext):
    f = _audio(tmp_path, "track", ext)
    assert write_cover(f, OLD_COVER)
    assert read_embedded_cover(f) == OLD_COVER
    assert write_cover(f, NEW_COVER)
    assert read_embedded_cover(f) == NEW_COVER, "the old picture must not linger beside the new one"
    assert read_basic_tags(f)["album"] == "OK Computer"
    assert write_cover(f, None)
    assert read_embedded_cover(f) is None


@needs_ffmpeg
def test_the_cover_choice_is_planned_file_by_file(tmp_path):
    bare = _audio(tmp_path, "01 - Airbag", title="Airbag", track=1)
    pictured = _audio(tmp_path, "02 - Paranoid Android", title="Paranoid Android", track=2)
    write_cover(pictured, NEW_COVER)
    release = copy.deepcopy(RELEASE)

    replace = _by_name(retag.build_plan([bare, pictured], release, cover="replace",
                                        art=(*NEW_COVER, "Cover Art Archive")))
    assert replace["01 - Airbag.flac"]["cover"] == {"action": "write", "had": False}
    assert replace["02 - Paranoid Android.flac"]["cover"] == {"action": "same", "had": True}

    remove = retag.build_plan([bare, pictured], release, cover="remove")
    assert [e["cover"]["action"] for e in remove["files"]] == ["none", "clear"]

    nothing_found = retag.build_plan([bare], release, cover="replace", art=None)
    assert nothing_found["files"][0]["cover"]["action"] == "keep"
    assert any("No cover was found" in w for w in nothing_found["warnings"])
    assert "_art" not in retag.public_plan(nothing_found)

    with pytest.raises(ValueError):
        retag.build_plan([bare], release, cover="frame it")


@needs_ffmpeg
def test_a_cover_alone_is_a_change_worth_writing(tmp_path):
    airbag = _audio(tmp_path, "01 - Airbag", title="Airbag", track=1)
    release = copy.deepcopy(RELEASE)
    retag.apply_plan(retag.build_plan([airbag], release))
    assert retag.build_plan([airbag], release)["changes"] == 0
    plan = retag.build_plan([airbag], release, cover="replace", art=(*NEW_COVER, "iTunes"))
    assert plan["changes"] == 1 and plan["cover"]["source"] == "iTunes"
    assert [p.name for p in retag.apply_plan(plan)["written"]] == ["01 - Airbag.flac"]
    assert read_embedded_cover(airbag) == NEW_COVER


@needs_ffmpeg
def test_an_album_folder_gets_its_folder_images_replaced_too(library, client, monkeypatch):
    from routes import retag as retag_routes

    monkeypatch.setattr(retag_routes, "fetch_release_cover",
                        lambda mbid, artist, album: (*NEW_COVER, "Cover Art Archive"))
    folder = library / ALBUM
    airbag = _audio(folder, "01 - Airbag", title="Airbag", track=1)
    (folder / "cover.png").write_bytes(OLD_COVER[0])
    body = {"folder": ALBUM, "release_mbid": RELEASE_ID, "cover": "replace"}

    preview = client.post("/api/retag/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["cover"]["folder_files"] == ["cover.png"]
    assert any("cover.jpg and folder.jpg will be replaced" in w for w in preview.json()["warnings"])
    assert "_art" not in preview.json()

    applied = client.post("/api/retag/apply", json=body)
    assert applied.status_code == 200, applied.text
    assert applied.json()["cover_files_replaced"] is True
    assert read_embedded_cover(airbag) == NEW_COVER
    assert not (folder / "cover.png").exists()
    assert (folder / "cover.jpg").read_bytes() == (folder / "folder.jpg").read_bytes() == NEW_COVER[0]


@needs_ffmpeg
def test_a_single_gets_an_embedded_cover_and_its_shared_folder_none(library, client, singles, monkeypatch):
    from routes import retag as retag_routes

    monkeypatch.setattr(retag_routes, "fetch_release_cover",
                        lambda mbid, artist, album: (*NEW_COVER, "Deezer"))
    folder, airbag, creep = singles
    applied = client.post("/api/retag/apply", json={"file": f"{SINGLES}/Airbag.flac",
                                                    "release_mbid": RELEASE_ID, "cover": "replace"})
    assert applied.status_code == 200, applied.text
    assert applied.json()["cover_files_replaced"] is False
    assert read_embedded_cover(airbag) == NEW_COVER
    assert read_embedded_cover(creep) is None
    assert not list(folder.glob("cover.*")) and not list(folder.glob("folder.*"))


def test_the_release_cover_is_served_with_where_it_came_from(library, client, monkeypatch):
    from routes import retag as retag_routes

    monkeypatch.setattr(retag_routes, "fetch_release_cover",
                        lambda mbid, artist, album: (*NEW_COVER, "Cover Art Archive") if album == "OK Computer" else None)
    r = client.get("/api/retag/cover", params={"release_mbid": RELEASE_ID})
    assert r.status_code == 200, r.text
    assert r.content == NEW_COVER[0] and r.headers["x-cover-source"] == "Cover Art Archive"
    assert r.headers["content-type"] == "image/jpeg"
    assert client.get("/api/retag/cover", params={"release_mbid": "nope"}).status_code == 400
    monkeypatch.setattr(retag_routes, "fetch_release_cover", lambda *a: None)
    assert client.get("/api/retag/cover", params={"release_mbid": RELEASE_ID}).status_code == 404


# --- two names for one track, and whose name to write (GitLab #114) -----------

_TAKEUCHI = {"id": "a1000000-0000-0000-0000-000000000001", "name": "竹内まりや", "sort-name": "Takeuchi, Mariya",
             "aliases": [{"name": "Maria Takeuchi"}, {"name": "竹内まりや", "locale": "ja", "primary": True},
                         {"name": "Mariya Takeuchi", "locale": "en", "primary": True}]}
_CREDIT = [{"name": "竹内まりや", "joinphrase": "", "artist": _TAKEUCHI}]


def _named(n, release_title, recording_title):
    return {"id": f"55555555-0000-0000-0000-00000000000{n}", "position": n, "title": release_title,
            "artist-credit": _CREDIT, "length": 200000 + n,
            "recording": {"id": f"66666666-0000-0000-0000-00000000000{n}", "title": recording_title}}


VARIETY = {
    "id": "310e0f91-d5a5-4bcc-981e-601299844655", "title": "Variety", "date": "1984-04-25",
    "artist-credit": _CREDIT, "release-group": {"id": GROUP_ID},
    "media": [{"position": 1, "format": "Digital Media", "track-count": 3, "tracks": [
        _named(1, "War Pigs", "War Pigs / Luke’s Wall"),
        _named(2, "Plastic Love", "プラスティック・ラブ"),
        _named(3, "Mouichido", "もう一度"),
    ]}],
}


@pytest.mark.parametrize("title, position", [
    ("Plastic Love", 2), ("プラスティック・ラブ", 2), ("War Pigs", 1), ("War Pigs / Luke's Wall", 1),
])
def test_a_track_answers_to_its_release_title_and_its_recording_title(title, position):
    from metadata.mbtags import _find_track
    same, named = retag._by_identity(VARIETY, None, title)
    assert not same and [t["position"] for t, _m in named] == [position]
    assert retag._selected_track(VARIETY, None, title)[0]["position"] == position
    assert _find_track(VARIETY, None, title, None, None)[0]["position"] == position


def test_two_titles_that_name_two_tracks_are_ambiguous_not_a_coin_toss():
    # Track 1 is printed "Mouichido"; track 3's recording is called that.
    release = {**VARIETY, "media": [{**VARIETY["media"][0], "tracks": [
        _named(1, "Mouichido", "War Pigs"), _named(2, "Plastic Love", "x"), _named(3, "Other", "Mouichido")]}]}
    from metadata.mbtags import _find_track
    assert _find_track(release, None, "Mouichido", None, None) == (None, None)
    assert "2 times" in retag._selected_track(release, None, "Mouichido")[2]


@needs_ffmpeg
def test_artist_names_are_kept_by_default_and_a_blank_one_is_filled(tmp_path):
    f = _audio(tmp_path, "plastic", title="Plastic Love")
    apply_metadata_to_file(f, "Mariya Takeuchi", "Plastic Love")
    write_basic_tags(f, {"albumartist": "Mariya Takeuchi"})
    entry = retag.build_plan([f], VARIETY, single=True)["files"][0]
    assert entry["track"]["position"] == 2
    assert entry["fields"]["albumartist"] == {"old": "Mariya Takeuchi", "new": "竹内まりや", "action": "keep"}
    assert entry["fields"]["artist"]["action"] == "keep"
    write_basic_tags(f, {}, clear=["albumartist"])
    assert retag.build_plan([f], VARIETY, single=True)["files"][0]["fields"]["albumartist"]["action"] == "write"


@needs_ffmpeg
@pytest.mark.parametrize("names, written", [
    ("credited", "竹内まりや"), ("musicbrainz", "竹内まりや"), ("alias", "Mariya Takeuchi"),
])
def test_overwritten_artist_names_follow_the_name_choice(tmp_path, names, written):
    f = _audio(tmp_path, "plastic", title="Plastic Love")
    plan = retag.build_plan([f], VARIETY, {"albumartist": "overwrite", "artist": "overwrite"},
                            single=True, names=names)
    fields = plan["files"][0]["fields"]
    assert fields["albumartist"]["new"] == fields["artist"]["new"] == written
    assert plan["names"] == names
    retag.apply_plan(plan)
    assert (read_basic_tags(f)["albumartist"], read_basic_tags(f)["artist"]) == (written, written)


def test_the_alias_choice_falls_back_sensibly():
    assert retag._alias({"name": "Black Sabbath"}) == "Black Sabbath"
    assert retag._alias({"name": "竹内まりや", "aliases": [{"name": "Takeuchi Mariya", "primary": True}]}) \
        == "Takeuchi Mariya"
    assert retag._alias({"name": "竹内まりや"}) == ""
    credit = [{"name": "竹内まりや", "artist": {"name": "竹内まりや"}, "joinphrase": " & "},
              {"name": "Tatsuro", "artist": {"name": "山下達郎", "aliases": [
                  {"name": "Tatsuro Yamashita", "locale": "en_GB"}]}}]
    assert retag._credit_name(credit, "alias") == "竹内まりや & Tatsuro Yamashita"
    assert retag._credit_name(credit, "musicbrainz") == "竹内まりや & 山下達郎"
    assert retag._credit_name(credit) == "竹内まりや & Tatsuro"


def test_an_unmatched_track_is_never_given_an_artist():
    assert "artist" in retag._TRACK_KEYS


def test_saved_defaults_round_trip_and_refuse_nonsense():
    assert retag.parse_defaults("") == retag.builtin_defaults()
    saved = retag.parse_defaults('{"label": "keep", "cover": "replace", "names": "alias"}')
    assert saved["policy"]["label"] == "keep" and saved["policy"]["album"] == "overwrite"
    assert (saved["cover"], saved["names"]) == ("replace", "alias")
    assert retag.parse_defaults(retag.dump_defaults(saved["policy"], "replace", "alias")) == saved
    for text, message in (("{", "not valid JSON"), ("[]", "JSON object"), ('{"nope": "keep"}', "Unknown field"),
                          ('{"label": "maybe"}', "Unknown policy"), ('{"cover": "frame"}', "Unknown cover"),
                          ('{"names": "nickname"}', "Unknown artist name")):
        with pytest.raises(ValueError, match=message):
            retag.parse_defaults(text)
    # The saved defaults sit under what the person picks for this one retag.
    assert retag.normalise_policy({"label": "clear"}, saved["policy"])["label"] == "clear"
    assert retag.normalise_policy({}, saved["policy"])["label"] == "keep"


@needs_ffmpeg
def test_a_pasted_recording_says_which_track_a_file_is(tmp_path):
    f = _audio(tmp_path, "weird name", title="Totally Different")
    plan = retag.build_plan([f], VARIETY, single=True, recording_mbid="66666666-0000-0000-0000-000000000003")
    assert plan["files"][0]["track"]["position"] == 3 and plan["track_choice"] is None
    assert plan["files"][0]["fields"]["musicbrainz_trackid"]["new"] == "66666666-0000-0000-0000-000000000003"


@pytest.fixture
def saved(monkeypatch, library):
    """Retag's defaults setting, kept in a dict; env holds RETAG_DEFAULT_POLICY."""
    from routes import retag as retag_routes
    store, env = {}, {}
    real = retag_routes.get_setting

    def get_setting(key, default="", user_id=None):
        if key == "retag_default_policy":
            return env.get("value", store.get(key, default))
        return real(key, default, user_id=user_id)

    monkeypatch.setattr(retag_routes, "get_setting", get_setting)
    monkeypatch.setattr(retag_routes, "set_setting", lambda key, value: store.__setitem__(key, value))
    monkeypatch.setattr(retag_routes, "set_user_setting", lambda user, key, value: store.__setitem__(key, value))
    monkeypatch.setattr(retag_routes, "_is_env_override", lambda key, user_id=None: "value" in env)
    return store, env


@needs_ffmpeg
def test_saved_defaults_are_used_until_the_person_says_otherwise(library, client, singles, saved):
    store, _env = saved
    got = client.get("/api/retag/defaults").json()
    assert (got["cover"], got["names"], got["locked"], got["saved"]) == ("keep", "credited", False, False)
    assert got["policy"]["albumartist"] == "keep" and got["policy"]["album"] == "overwrite"

    r = client.put("/api/retag/defaults", json={"policy": {"album": "keep"}, "names": "alias"})
    assert r.status_code == 200 and r.json()["saved"] and r.json()["names"] == "alias"
    assert '"album": "keep"' in store["retag_default_policy"]

    body = {"file": f"{SINGLES}/Airbag.flac", "release_mbid": RELEASE_ID}
    plan = client.post("/api/retag/preview", json=body).json()
    assert plan["names"] == "alias" and plan["policy"]["album"] == "keep"
    plan = client.post("/api/retag/preview", json={**body, "names": "credited", "policy": {"album": "clear"}}).json()
    assert plan["names"] == "credited" and plan["policy"]["album"] == "clear"

    assert client.put("/api/retag/defaults", json={"policy": {"album": "maybe"}}).status_code == 400
    assert client.put("/api/retag/defaults", json={"names": "nickname"}).status_code == 422
    assert client.delete("/api/retag/defaults").json()["saved"] is False
    assert client.post("/api/retag/preview", json=body).json()["names"] == "credited"


@needs_ffmpeg
def test_the_env_var_locks_the_defaults_and_a_broken_one_says_so(library, client, singles, saved):
    _store, env = saved
    env["value"] = '{"cover": "remove", "label": "clear"}'
    got = client.get("/api/retag/defaults").json()
    assert got["locked"] and got["cover"] == "remove" and got["policy"]["label"] == "clear"
    assert client.put("/api/retag/defaults", json={}).status_code == 409
    assert client.delete("/api/retag/defaults").status_code == 409

    env["value"] = '{"label": "sometimes"}'
    got = client.get("/api/retag/defaults").json()
    assert "RETAG_DEFAULT_POLICY could not be used" in got["error"] and got["policy"]["label"] == "overwrite"
    plan = client.post("/api/retag/preview", json={"file": f"{SINGLES}/Airbag.flac", "release_mbid": RELEASE_ID})
    assert plan.status_code == 200 and "RETAG_DEFAULT_POLICY could not be used" in plan.json()["warnings"][0]


def test_a_pasted_recording_link_lists_its_albums(library, client, monkeypatch):
    from routes import retag as retag_routes
    asked = []
    monkeypatch.setattr(retag_routes, "recording_with_releases",
                        lambda mbid, isrc, artist, title: asked.append(mbid) or {"id": mbid, "title": "x"})
    monkeypatch.setattr(retag_routes.retag, "group_recording_releases", lambda recording: [])
    link = "https://musicbrainz.org/recording/A5EFCC7D-B28A-4917-BC4C-A23B6C59DEE2?tab=releases"
    r = client.get("/api/retag/recordings", params={"recording": link})
    assert r.status_code == 200 and asked == ["a5efcc7d-b28a-4917-bc4c-a23b6c59dee2"]
    assert client.get("/api/retag/recordings", params={"recording": "https://musicbrainz.org/release/x"}).status_code == 400
    assert client.post("/api/retag/preview", json={
        "folder": ALBUM, "release_mbid": RELEASE_ID, "recording_mbid": "a5efcc7d-b28a-4917-bc4c-a23b6c59dee2",
    }).status_code == 422


def test_a_bonus_dvd_is_not_counted_as_audio():
    from metadata.retag import release_summary
    summary = release_summary({"media": [{"format": "CD", "track-count": 13}, {"format": "DVD-Video", "track-count": 1}]})
    assert (summary["track_count"], summary["audio_track_count"]) == (14, 13)
