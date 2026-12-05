"""Clock-controlled unit coverage for the shared watched playlist/artist scheduler."""

import os
import sqlite3
import sys
from contextlib import contextmanager

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ingest import watch_scheduler as ws
from ingest import watched_artists as wa
from ingest import watched_playlists as wp
from routes import watched_artists as artist_routes
from routes import watched_playlists as playlist_routes


def _scheduler_db(tmp_path):
    db_file = tmp_path / "scheduler.db"
    conn = sqlite3.connect(db_file)
    for table in ("watched_playlists", "watched_artists"):
        conn.execute(
            f"""CREATE TABLE {table} (
                   id TEXT PRIMARY KEY,
                   name TEXT,
                   enabled INTEGER,
                   refresh_interval_hours REAL,
                   last_checked TEXT,
                   refresh_state TEXT,
                   refresh_started_at TEXT
               )"""
        )
    conn.commit()
    conn.close()

    @contextmanager
    def fake_db_conn():
        connection = sqlite3.connect(db_file)
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    return fake_db_conn


@pytest.fixture
def fake_db(tmp_path, monkeypatch):
    fake_db_conn = _scheduler_db(tmp_path)
    monkeypatch.setattr(ws, "db_conn", fake_db_conn)
    monkeypatch.setattr(ws, "WATCHED_PLAYLIST_CHECK_HOURS", 24)
    return fake_db_conn


def test_next_deadline_honours_fractional_playlist_and_artist_intervals(fake_db):
    with fake_db() as conn:
        conn.execute(
            "INSERT INTO watched_playlists (id, name, enabled, refresh_interval_hours, last_checked) VALUES ('p1', 'Half hourly', 1, 0.5, datetime('now'))"
        )
        conn.execute(
            "INSERT INTO watched_artists (id, name, enabled, refresh_interval_hours, last_checked) VALUES ('a1', 'Half hourly', 1, 0.5, datetime('now'))"
        )

    assert 1795 <= ws.seconds_until_next_check("watched_playlists") <= 1805
    assert 1795 <= ws.seconds_until_next_check("watched_artists") <= 1805


def test_next_deadline_is_immediate_for_never_checked_and_bounded_globally(fake_db):
    with fake_db() as conn:
        conn.execute("INSERT INTO watched_playlists (id, name, enabled, refresh_interval_hours, last_checked) VALUES ('new', 'New', 1, 0.5, NULL)")
    assert ws.seconds_until_next_check("watched_playlists") == 1.0

    with fake_db() as conn:
        conn.execute("UPDATE watched_playlists SET last_checked = datetime('now'), refresh_interval_hours = 48")
    assert 86395 <= ws.seconds_until_next_check("watched_playlists") <= 86400


def test_refresh_all_due_refreshes_only_due_rows_in_turn(fake_db):
    with fake_db() as conn:
        conn.executemany(
            "INSERT INTO watched_artists (id, name, enabled, refresh_interval_hours, last_checked) VALUES (?, ?, ?, ?, ?)",
            [
                ("never", "Never checked", 1, 24, None),
                ("overdue", "Overdue", 1, 1, "2000-01-01 00:00:00"),
                ("fresh", "Just checked", 1, 24, "2999-01-01 00:00:00"),
                ("paused", "Paused", 0, 1, None),
            ],
        )

    seen = []

    def refresh(row_id):
        seen.append(row_id)
        return {"id": row_id, "new_tracks": 1}

    results = ws.refresh_all_due("watched_artists", refresh)

    assert sorted(seen) == ["never", "overdue"]
    assert [r["id"] for r in results] == seen, "results come back in refresh order, all of them"


@pytest.mark.parametrize("table", ["watched_playlists", "watched_artists"])
def test_due_refresh_waits_for_a_live_claim_and_recovers_a_stale_one(fake_db, monkeypatch, table):
    monkeypatch.setattr(ws, "WATCHED_REFRESH_STALE_SECONDS", 300)
    with fake_db() as conn:
        conn.execute(
            f"INSERT INTO {table} VALUES ('active', 'Active', 1, .5, NULL, 'running', datetime('now', '-1 minute'))"
        )

    assert ws.due_rows(table) == []
    assert 238 <= ws.seconds_until_next_check(table) <= 242

    with fake_db() as conn:
        conn.execute(f"UPDATE {table} SET refresh_started_at = datetime('now', '-6 minutes')")

    assert [row['id'] for row in ws.due_rows(table)] == ['active']
    assert ws.seconds_until_next_check(table) == 1.0


@pytest.mark.parametrize(("routes", "kind", "summary"), [
    (playlist_routes, "playlist", {"total_new_tracks": 2, "total_queued": 1}),
    (artist_routes, "artist", {"total_new_tracks": 2}),
])
def test_check_all_waits_for_refresh_results(fake_db, monkeypatch, routes, kind, summary):
    app = FastAPI()
    app.include_router(routes.router)

    @app.middleware("http")
    async def set_admin(request: Request, call_next):
        request.state.is_admin = True
        return await call_next(request)

    with fake_db() as conn:
        conn.execute(f"INSERT INTO watched_{kind}s (id, name, enabled, refresh_interval_hours, last_checked) VALUES ('fixture', 'Fixture', 1, 24, NULL)")

    refreshed = {f"{kind}_id": "fixture", "new_tracks": 2, "queued": 1}

    def refresh(row_id):
        assert row_id == "fixture"
        with fake_db() as conn:
            conn.execute(f"UPDATE watched_{kind}s SET last_checked = datetime('now') WHERE id = ?", (row_id,))
        return refreshed

    monkeypatch.setattr(routes, f"refresh_watched_{kind}", refresh)

    with TestClient(app) as client:
        url = f"/api/watched-{kind}s/check-all"
        first = client.post(url)
        second = client.post(url)

    assert first.status_code == 200
    assert first.json() == {"checked": 1, **summary, "results": [refreshed]}
    assert second.status_code == 200
    assert second.json() == {"checked": 0, "message": f"No {kind}s due for refresh", "results": []}


def test_an_unknown_table_never_reaches_the_sql():
    with pytest.raises(ValueError):
        ws.due_rows("users; DROP TABLE jobs")
    with pytest.raises(ValueError):
        ws.WatchScheduler("jobs", "job", "Job scheduler", lambda _id: {}, start_delay=0)


def test_scheduler_runs_two_consecutive_half_hour_deadlines_without_restart(fake_db, monkeypatch):
    with fake_db() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, name, enabled, refresh_interval_hours, last_checked)
               VALUES ('probe', '30-minute probe', 1, 0.5, datetime('now', '-31 minutes'))"""
        )

    refreshes = []
    scheduler = None

    def fake_refresh(playlist_id):
        refreshes.append(playlist_id)
        with fake_db() as conn:
            conn.execute(
                "UPDATE watched_playlists SET last_checked = datetime('now') WHERE id = ?",
                (playlist_id,),
            )
        if len(refreshes) == 2:
            scheduler.running = False
        return {"new_tracks": 0}

    class AdvancingEvent:
        def __init__(self):
            self.waits = []

        def clear(self):
            pass

        def set(self):
            pass

        def wait(self, timeout):
            self.waits.append(timeout)
            # Advance the database clock representation to the next due point;
            # no wall-clock sleeping belongs in a unit test.
            with fake_db() as conn:
                conn.execute(
                    "UPDATE watched_playlists SET last_checked = datetime('now', '-31 minutes') WHERE id = 'probe'"
                )
            return False

    monkeypatch.setattr(ws, "library_problem", lambda: None)
    monkeypatch.setattr(ws.time, "sleep", lambda _seconds: None)
    scheduler = ws.WatchScheduler(
        "watched_playlists", "playlist", "Scheduler", fake_refresh, start_delay=10,
    )
    event = AdvancingEvent()
    scheduler.wake_event = event
    scheduler.running = True
    scheduler.run()

    assert refreshes == ["probe", "probe"]
    assert len(event.waits) == 1
    assert 1795 <= event.waits[0] <= 1805


def test_each_module_wakes_its_own_scheduler(monkeypatch):
    class RecordingEvent:
        signalled = False

        def set(self):
            self.signalled = True

    playlist_event = RecordingEvent()
    artist_event = RecordingEvent()
    monkeypatch.setattr(wp._scheduler, "wake_event", playlist_event)
    monkeypatch.setattr(wa._scheduler, "wake_event", artist_event)

    wp.wake_scheduler()
    assert playlist_event.signalled and not artist_event.signalled
    wa.wake_artist_scheduler()
    assert artist_event.signalled


def test_the_scheduler_refreshes_through_the_module_function_at_call_time(monkeypatch):
    # The lambda indirection is what lets a patched refresh be the one called.
    monkeypatch.setattr(wp, "refresh_watched_playlist", lambda pid: {"patched": pid})
    monkeypatch.setattr(wa, "refresh_watched_artist", lambda aid: {"patched": aid})
    assert wp._scheduler.refresh("p1") == {"patched": "p1"}
    assert wa._scheduler.refresh("a1") == {"patched": "a1"}
