"""Year in review: one account's calendar year, added up.

The real schema in a temporary SQLite file, a handful of rows per test, and
ListenBrainz stood in for. What matters is that it counts the right rows: the
caller's own, inside the year, and for the catalogue only what is still on disk.
"""

import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import auth, db
from library import year_review
from routes import stats

NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "year.db"

    @contextmanager
    def conn():
        connection = sqlite3.connect(path)
        try:
            yield connection
        finally:
            connection.close()

    for module in (year_review, auth, db):
        monkeypatch.setattr(module, "db_conn", conn)
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(year_review, "get_setting", lambda key, default="", user_id=None: default)
    db.init_db()
    return conn


_n = 0


def _job(store, artist="Blur", title="Song 2", user="alice", when="2026-06-01 12:00:00",
         status="completed", source="youtube", quality=None, deleted=0):
    global _n
    _n += 1
    with store() as c:
        c.execute("INSERT INTO jobs (id, artist, title, status, source, audio_quality, user_id, "
                  "created_at, file_deleted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (f"j{_n}", artist, title, status, source, quality, user, when, deleted))
        c.commit()


def _play(store, artist="Hole", title="Celebrity Skin", user="alice", when="2026-06-01 12:00:00",
          listened=200.0, player="native"):
    with store() as c:
        c.execute("INSERT INTO plays (user_id, relative_path, artist, title, listened_seconds, player, played_at) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?)", (user, f"{artist}/{title}.flac", artist, title, listened, player, when))
        c.commit()


def _search(store, query, artist=None, results=3, user="alice", when="2026-06-01 12:00:00"):
    with store() as c:
        c.execute("INSERT INTO search_logs (query, artist, result_count, user_id, created_at) VALUES (?, ?, ?, ?, ?)",
                  (query, artist, results, user, when))
        c.commit()


def test_only_the_callers_rows_count(store):
    _job(store, user="alice")
    _job(store, user="bob")
    _job(store, user=None)
    assert year_review.build("alice", 2026, now=NOW)["downloads"]["completed"] == 1


def test_an_admin_also_gets_the_legacy_rows(store):
    _job(store, user="alice")
    _job(store, user="bob")
    _job(store, user=None)
    assert year_review.build("alice", 2026, include_legacy=True, now=NOW)["downloads"]["completed"] == 2


def test_only_the_calendar_year_counts(store):
    _job(store, when="2025-12-31 23:59:59")
    _job(store, when="2026-01-01 00:00:00")
    _job(store, when="2026-12-31 23:59:59")
    _job(store, when="2027-01-01 00:00:00")
    review = year_review.build("alice", 2026, now=NOW)
    assert review["downloads"]["completed"] == 2
    assert review["downloads"]["by_month"][0] == 1 and review["downloads"]["by_month"][11] == 1


def test_the_catalogue_is_what_is_still_on_disk(store):
    _job(store, artist="Me at the zoo", deleted=1)
    _job(store, artist="Me at the zoo", deleted=1)
    _job(store, artist="Blur")
    review = year_review.build("alice", 2026, now=NOW)
    assert review["downloads"]["completed"] == 3
    assert review["downloads"]["still_here"] == 1
    assert [a["artist"] for a in review["top_artists"]] == ["Blur"]


def test_failures_and_cancellations_are_counted_but_not_catalogued(store):
    _job(store, status="failed")
    _job(store, status="cancelled")
    _job(store, status="completed_with_errors")
    review = year_review.build("alice", 2026, now=NOW)
    assert review["downloads"]["completed"] == 1
    assert review["downloads"]["failed"] == 1 and review["downloads"]["cancelled"] == 1


def test_artists_group_by_name_and_carry_their_favourite_source(store):
    for _ in range(2):
        _job(store, artist="Radiohead", source="monochrome")
    _job(store, artist="radiohead", source="youtube")
    _job(store, artist="Lorde", source="soulseek")
    top = year_review.build("alice", 2026, now=NOW)["top_artists"]
    assert top[0] == {"artist": "Radiohead", "count": 3, "source": "Monochrome"}
    assert top[1]["artist"] == "Lorde"


def test_amazon_counts_as_zarz_and_a_retired_source_keeps_its_name(store):
    _job(store, source="zarz")
    _job(store, source="amazon")
    _job(store, source="freemp3cloud")
    by_id = {s["id"]: s for s in year_review.build("alice", 2026, now=NOW)["sources"]}
    assert by_id["zarz"]["count"] == 2 and "amazon" not in by_id
    assert by_id["freemp3cloud"]["label"] == "Freemp3cloud"


def test_quality_sorts_real_lossless_from_the_fakes(store):
    _job(store, quality="FLAC 44.1kHz 16bit")
    _job(store, quality="FLAC 44.1kHz 24bit, checked: probable mp3 transcode")
    _job(store, quality="OPUS 256kbps (from FLAC)")
    _job(store, quality="MP3 112kbps")
    _job(store, quality="MP3 112kbps")
    _job(store, quality=None)
    q = year_review.build("alice", 2026, now=NOW)["quality"]
    assert (q["lossless"], q["fake_lossless"], q["lossy"], q["unknown"]) == (1, 1, 3, 1)
    assert q["converted_from_lossless"] == 1
    assert q["lowest"] == {"quality": "MP3 112kbps", "count": 2}
    assert q["top_format"]["format"] in ("FLAC", "MP3")


def test_searches_count_the_empty_ones_and_the_favourite_artist(store):
    _search(store, "Radiohead Creep", artist="Radiohead")
    _search(store, "radiohead nude", artist="radiohead")
    _search(store, "Blondie Heart of Glass", artist="Blondie", results=0)
    s = year_review.build("alice", 2026, now=NOW)["searches"]
    assert s["total"] == 3 and s["found_nothing"] == 1
    assert s["top_artist"]["n"] == 2
    assert s["last_empty"] == "Blondie Heart of Glass"


def test_plays_add_up_by_track_artist_and_player(store):
    _play(store, listened=1800)
    _play(store, title="CELEBRITY SKIN", listened=1800, player="winamp")
    _play(store, artist="Blur", title="Tender", listened=3600)
    _play(store, user="bob")
    p = year_review.build("alice", 2026, now=NOW)["plays"]
    assert p["count"] == 3 and p["hours"] == 2.0
    assert p["players"] == {"native": 2, "winamp": 1}
    assert p["top_track"]["n"] == 2 and p["top_artist"]["artist"] == "Hole"


def test_an_empty_year_is_zeroes_not_an_error(store):
    review = year_review.build("alice", 2026, now=NOW)
    assert review["downloads"]["completed"] == 0
    assert review["downloads"]["first"] is None and review["top_artists"] == []
    assert review["plays"]["top_track"] is None and review["listenbrainz"] is None


def test_january_reviews_the_year_just_gone():
    assert year_review.default_year(datetime(2027, 1, 10, tzinfo=timezone.utc)) == 2026
    assert year_review.default_year(datetime(2026, 12, 4, tzinfo=timezone.utc)) == 2026


@pytest.mark.parametrize("year, stats_range", [(2026, "this_year"), (2025, "year"), (2024, None)])
def test_listenbrainz_is_asked_for_the_matching_year(store, monkeypatch, year, stats_range):
    monkeypatch.setattr(year_review, "get_setting",
                        lambda key, default="", user_id=None: "rob" if key == "listenbrainz_user" else default)
    asked = []

    def top(user, count, stats_range="week"):
        asked.append(stats_range)
        return [("Lorde", 40)]

    monkeypatch.setattr(year_review.listenbrainz, "top_artists", top)
    result = year_review.build("alice", year, now=NOW)["listenbrainz"]
    assert asked == ([stats_range] if stats_range else [])
    assert result == ([{"artist": "Lorde", "listens": 40}] if stats_range else None)


def test_a_compatible_server_or_a_failure_means_no_listenbrainz(store, monkeypatch):
    settings = {"listenbrainz_user": "rob", "listenbrainz_url": "https://maloja.example/apis/listenbrainz"}
    monkeypatch.setattr(year_review, "get_setting", lambda key, default="", user_id=None: settings.get(key, default))
    monkeypatch.setattr(year_review.listenbrainz, "top_artists", lambda *a, **k: pytest.fail("asked Maloja"))
    assert year_review.build("alice", 2026, now=NOW)["listenbrainz"] is None

    settings.pop("listenbrainz_url")
    monkeypatch.setattr(year_review.listenbrainz, "top_artists", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert year_review.build("alice", 2026, now=NOW)["listenbrainz"] is None


def _request(user_id="alice", is_admin=False):
    return SimpleNamespace(state=SimpleNamespace(user_id=user_id, is_admin=is_admin))


@pytest.mark.parametrize("year", [1999, 2999])
def test_the_route_refuses_a_year_that_cannot_have_data(year):
    with pytest.raises(HTTPException) as refused:
        stats.get_year_in_review(_request(), year=year)
    assert refused.value.status_code == 400


def test_the_route_passes_the_caller_and_their_role(monkeypatch):
    seen = {}
    monkeypatch.setattr(stats.year_review, "build",
                        lambda user_id, year, include_legacy=False: seen.update(u=user_id, y=year, l=include_legacy))
    stats.get_year_in_review(_request("karl", is_admin=True), year=2026)
    assert seen == {"u": "karl", "y": 2026, "l": True}
