"""The full tag editor through the Queue's routes: GET ?full=1 and PATCH with "fields".

Real files from ffmpeg, a real database, and the same file-finding and scoping
rules as the compact editor. What matters here is that the old behaviour
survives: a new artist renames the file and takes the track's own MusicBrainz
IDs with it, a new album takes them all, and nobody edits another account's tags.
"""
import os
import queue
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db
from core.models import PatchTagsRequest
from metadata.tagfields import read_field_values
from metadata.tags import apply_metadata_to_file, write_musicbrainz_tags
from routes import jobs

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")

ALBUM_ID = "11111111-1111-1111-1111-111111111111"
TRACK_ID = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "tags.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()


@pytest.fixture
def library(monkeypatch, tmp_path):
    """Vetting stands in for 'a real file inside the music root'; the library and media servers are not asked."""
    monkeypatch.setattr(jobs, "authoritative_audio_file",
                        lambda raw, user_id=None: tmp_path / raw if raw and (tmp_path / raw).is_file() else None)
    monkeypatch.setattr(jobs, "spawn_daemon_thread", lambda *a, **k: None)
    monkeypatch.setattr(jobs.library_index, "remove_file", lambda path: None)
    monkeypatch.setattr(jobs.library_index, "index_file", lambda path: None)
    return tmp_path


def _track(folder, name="Ghost Train.flac"):
    path = folder / name
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
         "-t", "0.5", "-y", str(path)], check=True)
    apply_metadata_to_file(path, "Knife Party", "Ghost Train", album="Lost Souls", year="2012",
                           track_number=3, track_total=11, album_artist="Knife Party", source="monochrome")
    write_musicbrainz_tags(path, {"musicbrainz_albumid": ALBUM_ID, "musicbrainz_trackid": TRACK_ID,
                                  "label": "Earstorm"})
    return path


def _request(user_id=None, role="admin"):
    return SimpleNamespace(state=SimpleNamespace(user_id=user_id, is_admin=role == "admin", user={"role": role}))


def _add_job(job_id="job1", *, final_path="Ghost Train.flac", user_id=None):
    with db.db_conn() as conn:
        conn.execute(
            "INSERT INTO jobs (id, video_id, artist, title, album_name, status, final_path, user_id) "
            "VALUES (?, 'video', 'Knife Party', 'Ghost Train', 'Lost Souls', 'completed', ?, ?)",
            (job_id, final_path, user_id),
        )
        conn.commit()


def _patch(job_id="job1", *, artist="Knife Party", title="Ghost Train", fields=None, request=None):
    body = PatchTagsRequest(artist=artist, title=title, fields=fields)
    return jobs.patch_job_tags(job_id, body, request or _request())


def _job_row(job_id="job1"):
    with db.db_conn() as conn:
        return dict(zip(("artist", "title", "album_name", "final_path"), conn.execute(
            "SELECT artist, title, album_name, final_path FROM jobs WHERE id = ?", (job_id,)).fetchone()))


def test_the_full_view_lists_every_field_the_unknown_tags_and_the_cover(fresh_db, library):
    path = _track(library)
    _add_job()

    described = jobs.get_job_tags("job1", _request(), full=True)

    by_key = {field["key"]: field for field in described["fields"]}
    assert by_key["album"]["value"] == "Lost Souls" and by_key["source"]["value"] == "monochrome"
    assert by_key["musicbrainz_albumid"]["value"] == ALBUM_ID and by_key["label"]["value"] == "Earstorm"
    assert not {item["key"] for item in described["other"]} & set(by_key)  # unknown means not in the list above
    assert described["cover"] is False
    assert path.exists()


def test_the_compact_view_is_unchanged(fresh_db, library):
    _track(library)
    _add_job()

    assert jobs.get_job_tags("job1", _request()) == {
        "album": "Lost Souls", "album_artist": "Knife Party", "year": "2012", "track_number": 3, "track_total": 11}


def test_the_full_view_is_scoped_to_its_owner(fresh_db, library):
    _track(library)
    _add_job("theirs", user_id="alice")

    with pytest.raises(HTTPException) as caught:
        jobs.get_job_tags("theirs", _request(user_id="bob", role="user"), full=True)

    assert caught.value.status_code == 404
    assert jobs.get_job_tags("theirs", _request(user_id="alice", role="user"), full=True)["fields"]


def test_full_edits_write_the_fields_and_leave_the_rest(fresh_db, library):
    path = _track(library)
    _add_job()

    result = _patch(fields={"label": "Ministry", "source": "", "comment": "Loud", "tracktotal": "12"})

    assert result["success"] and result["fields"] == ["comment", "label", "source", "tracktotal"]
    values = read_field_values(path)
    assert (values["label"], values["source"], values["comment"], values["tracktotal"]) == ("Ministry", "", "Loud", "12")
    # Untouched: the album and its IDs, since nothing about the album changed.
    assert (values["album"], values["tracknumber"], values["musicbrainz_albumid"]) == ("Lost Souls", "3", ALBUM_ID)
    assert _job_row()["album_name"] == "Lost Souls"


def test_a_new_album_takes_the_stale_ids_but_an_id_typed_beside_it_wins(fresh_db, library):
    path = _track(library)
    _add_job()
    new_release = "33333333-3333-3333-3333-333333333333"

    _patch(fields={"album": "Abandon Ship", "musicbrainz_albumid": new_release})

    values = read_field_values(path)
    assert values["album"] == "Abandon Ship"
    assert values["musicbrainz_albumid"] == new_release
    assert values["musicbrainz_trackid"] == ""  # the track's ID described the old album's pressing
    assert values["label"] == ""
    assert _job_row()["album_name"] == "Abandon Ship"


def test_removing_the_album_removes_its_ids_too(fresh_db, library):
    path = _track(library)
    _add_job()

    _patch(fields={"album": ""})

    values = read_field_values(path)
    assert values["album"] == "" and values["musicbrainz_albumid"] == ""
    assert _job_row()["album_name"] == ""


def test_a_new_artist_still_renames_the_file_and_drops_the_tracks_own_ids(fresh_db, library):
    path = _track(library)
    _add_job()

    _patch(artist="Knife Party feat. Pendulum", fields={"label": "Ministry"})

    renamed = library / "Knife Party feat. Pendulum - Ghost Train.flac"
    assert renamed.exists() and not path.exists()
    assert _job_row()["final_path"] == str(renamed)
    values = read_field_values(renamed)
    assert values["artist"] == "Knife Party feat. Pendulum" and values["label"] == "Ministry"
    assert values["musicbrainz_trackid"] == "" and values["musicbrainz_albumid"] == ALBUM_ID


def test_bad_edits_are_refused_before_anything_is_written(fresh_db, library):
    path = _track(library)
    _add_job()
    before = path.read_bytes()

    for fields, wanted in (
        ({"genre": "Trip Hop"}, "Unknown tag field"),
        ({"tracknumber": "abc"}, "whole number"),
        ({"tracktotal": "2"}, "Track number"),
        ({"artist": "Someone Else"}, "not as fields"),
    ):
        with pytest.raises(HTTPException) as caught:
            _patch(fields=fields)
        assert caught.value.status_code == 422 and wanted in caught.value.detail, fields

    assert path.read_bytes() == before


def test_one_account_cannot_edit_anothers_tags(fresh_db, library):
    path = _track(library)
    _add_job("theirs", user_id="alice")
    before = path.read_bytes()

    with pytest.raises(HTTPException) as caught:
        _patch("theirs", fields={"label": "Mine now"}, request=_request(user_id="bob", role="user"))

    assert caught.value.status_code == 404 and path.read_bytes() == before


def test_a_file_that_has_gone_is_a_404(fresh_db, library):
    _add_job(final_path="Missing.flac")

    with pytest.raises(HTTPException) as caught:
        _patch(fields={"label": "x"})

    assert caught.value.status_code == 404
