"""
MusicGrabber - Watch Scheduler

What watched playlists and watched artists share: when the next one is due,
which ones are due now, the per-row refresh lock and state columns, and the
background loop that refreshes each row when its own deadline comes round.

Two tables, one scheduler. It used to be two schedulers that had never met.
"""

import sqlite3
import threading
import time
from typing import Callable

from core.constants import (
    LIBRARY_MOUNT_RECHECK_SECONDS, WATCHED_PLAYLIST_CHECK_HOURS,
    WATCHED_REFRESH_STALE_SECONDS,
)
from core.db import db_conn
from core.utils import spawn_daemon_thread
from library.library_mount import library_problem


# Table names are interpolated into SQL, so only these two get through.
_TABLES = frozenset({"watched_playlists", "watched_artists"})


def _checked(table: str) -> str:
    if table not in _TABLES:
        raise ValueError(f"Not a watched table: {table!r}")
    return table


def _maximum_sleep() -> float:
    return max(60.0, WATCHED_PLAYLIST_CHECK_HOURS * 3600.0)


# =============================================================================
# Deadlines
# =============================================================================

def due_rows(table: str) -> list[sqlite3.Row]:
    """Enabled rows due for refresh whose refresh lock can be acquired."""
    table = _checked(table)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(f"""
            SELECT id, name FROM {table}
            WHERE enabled = 1
            AND (last_checked IS NULL
                 OR datetime(last_checked, '+' || refresh_interval_hours || ' hours') < datetime('now'))
            AND (refresh_state IS NULL OR refresh_state != 'running' OR refresh_started_at IS NULL
                 OR refresh_started_at < datetime('now', '-' || ? || ' seconds'))
        """, (WATCHED_REFRESH_STALE_SECONDS,)).fetchall()


def refresh_all_due(table: str, refresh: Callable[[str], dict]) -> list[dict]:
    """Refresh every due row, one after another, and return their results.

    Synchronous on purpose: Check All waits for the lot, and so does the
    scheduler's own pass.
    """
    return [refresh(row["id"]) for row in due_rows(table)]


def seconds_until_next_check(table: str) -> float:
    """Return the bounded delay until the earliest enabled row is due.

    ``WATCHED_PLAYLIST_CHECK_HOURS`` remains the maximum sweep interval (and its
    zero value still disables scheduling), but a row with a shorter interval
    must wake the scheduler sooner. An in-progress refresh cannot wake the
    scheduler until its lock goes stale or the refresh signals completion.
    """
    table = _checked(table)
    maximum = _maximum_sleep()
    with db_conn() as conn:
        row = conn.execute(f"""
            SELECT MIN(MAX(
                0.0,
                CASE WHEN last_checked IS NULL THEN 0.0 ELSE
                    (julianday(last_checked, '+' || refresh_interval_hours || ' hours')
                     - julianday('now')) * 86400.0 END,
                CASE
                    WHEN refresh_state = 'running' AND refresh_started_at IS NOT NULL THEN
                        COALESCE((julianday(refresh_started_at, '+' || ? || ' seconds')
                                  - julianday('now')) * 86400.0, 0.0)
                    ELSE 0.0
                END
            )) AS seconds_until_due
            FROM {table}
            WHERE enabled = 1
        """, (WATCHED_REFRESH_STALE_SECONDS,)).fetchone()

    next_due = row[0] if row else None
    if next_due is None:
        return maximum
    # One second avoids spinning at the exact SQLite timestamp boundary, where
    # the due predicate intentionally remains strictly less-than.
    return min(maximum, max(1.0, float(next_due) + 1.0))


# =============================================================================
# Refresh lock and state columns
# =============================================================================

def acquire_refresh_lock(conn: sqlite3.Connection, table: str, row_id: str) -> bool:
    """Atomically claim the row for a refresh; False if another one holds it.

    A "running" state older than ``WATCHED_REFRESH_STALE_SECONDS`` is taken
    over, so a crashed refresh cannot wedge the row for ever.
    """
    table = _checked(table)
    cursor = conn.execute(
        f"""UPDATE {table}
           SET refresh_state = 'running',
               refresh_stage = 'starting',
               refresh_started_at = datetime('now'),
               refresh_completed_at = NULL,
               refresh_error = NULL,
               refresh_import_id = NULL
           WHERE id = ?
           AND (
               refresh_state IS NULL
               OR refresh_state != 'running'
               OR refresh_started_at IS NULL
               OR refresh_started_at < datetime('now', '-' || ? || ' seconds')
           )""",
        (row_id, str(WATCHED_REFRESH_STALE_SECONDS))
    )
    conn.commit()
    return cursor.rowcount > 0


def running_state(conn: sqlite3.Connection, table: str, row_id: str) -> dict:
    """The stage and start time of the refresh that beat us to the lock."""
    table = _checked(table)
    row = conn.execute(
        f"SELECT refresh_stage, refresh_started_at FROM {table} WHERE id = ?",
        (row_id,)
    ).fetchone()
    return {
        "refresh_stage": row[0] if row else None,
        "refresh_started_at": row[1] if row else None,
    }


def set_stage(table: str, row_id: str, stage: str) -> None:
    table = _checked(table)
    with db_conn() as conn:
        conn.execute(
            f"""UPDATE {table}
               SET refresh_state = 'running',
                   refresh_stage = ?,
                   refresh_error = NULL
               WHERE id = ?""",
            (stage, row_id),
        )
        conn.commit()


def finish_success(table: str, row_id: str, import_id: str | None) -> None:
    """Finish the refresh and clear any playlist auto-pause strikes and note."""
    table = _checked(table)
    playlist_reset = (
        ", gone_strikes = 0, auto_paused = 0, pause_reason = NULL"
        if table == "watched_playlists" else ""
    )
    with db_conn() as conn:
        conn.execute(
            f"""UPDATE {table}
               SET refresh_state = 'idle',
                   refresh_stage = 'done',
                   refresh_error = NULL,
                   refresh_import_id = ?,
                   refresh_completed_at = datetime('now'){playlist_reset}
               WHERE id = ?""",
            (import_id, row_id),
        )
        conn.commit()


def finish_error(table: str, row_id: str, error_msg: str) -> None:
    table = _checked(table)
    with db_conn() as conn:
        conn.execute(
            f"""UPDATE {table}
               SET refresh_state = 'error',
                   refresh_stage = 'failed',
                   refresh_error = ?,
                   refresh_import_id = NULL,
                   refresh_completed_at = datetime('now')
               WHERE id = ?""",
            ((error_msg or "Refresh failed")[:800], row_id),
        )
        conn.commit()


def deleted_mid_refresh(table: str, row_id: str, error: Exception, label: str) -> bool:
    """Was this a foreign key failure because the row was deleted mid-refresh?

    A refresh looks things up for as long as it takes and writes at the end,
    so a row deleted in between makes its first insert fail. Not an error
    worth shouting about: the refresh has lost its reason to exist.
    """
    table = _checked(table)
    if not isinstance(error, sqlite3.IntegrityError):
        return False
    with db_conn() as conn:
        gone = conn.execute(
            f"SELECT 1 FROM {table} WHERE id = ?", (row_id,)
        ).fetchone() is None
    if gone:
        print(f"{label} {row_id} was removed mid-refresh; stopping quietly")
    return gone


# =============================================================================
# The background scheduler
# =============================================================================

class WatchScheduler:
    """A background thread that refreshes each row when its own deadline is due."""

    def __init__(self, table: str, noun: str, label: str,
                 refresh: Callable[[str], dict], start_delay: float):
        self.table = _checked(table)
        self.noun = noun            # "playlist" / "artist", for the log lines
        self.label = label          # "Scheduler" / "Artist scheduler"
        self.refresh = refresh
        self.start_delay = start_delay
        self.running = False
        self.lock = threading.Lock()
        self.wake_event = threading.Event()

    def wake(self) -> None:
        """Wake the scheduler so a changed deadline is applied immediately."""
        self.wake_event.set()

    def start(self) -> None:
        """Start the background thread if it is not already running."""
        if WATCHED_PLAYLIST_CHECK_HOURS <= 0:
            print(f"Watched {self.noun} scheduler disabled (WATCHED_PLAYLIST_CHECK_HOURS=0)")
            return
        with self.lock:
            if self.running:
                return
            self.running = True
        spawn_daemon_thread(self.run)

    def run(self) -> None:
        print(
            f"Watched {self.noun} scheduler started "
            f"(maximum sweep interval {WATCHED_PLAYLIST_CHECK_HOURS} hours)"
        )
        # Let the app finish starting, then catch up on anything overdue.
        time.sleep(self.start_delay)
        print(f"{self.label}: Running initial check for overdue {self.noun}s...")

        while self.running:
            # Clear before inspecting the database. If an API mutation arrives
            # during the pass it sets the event again and the wait below returns
            # immediately, so no changed deadline is lost.
            self.wake_event.clear()
            # Every refresh would decline and its deadline would still be due,
            # so sit the pass out instead of spinning.
            if library_problem():
                self.wake_event.wait(timeout=LIBRARY_MOUNT_RECHECK_SECONDS)
                continue
            try:
                print(f"{self.label}: Checking watched {self.noun}s...")
                results = refresh_all_due(self.table, self.refresh)
                if results:
                    total_new = sum(r.get("new_tracks", 0) for r in results)
                    print(
                        f"{self.label}: Checked {len(results)} {self.noun}(s), "
                        f"{total_new} new track(s) found"
                    )
                else:
                    print(f"{self.label}: No {self.noun}s due for refresh")
            except Exception as e:
                print(f"{self.label} error: {e}")

            if not self.running:
                break

            try:
                sleep_seconds = seconds_until_next_check(self.table)
            except Exception as e:
                print(f"{self.label} deadline error: {e}")
                sleep_seconds = _maximum_sleep()

            print(f"{self.label}: Next deadline check in {sleep_seconds / 60:.1f} minutes")
            self.wake_event.wait(timeout=sleep_seconds)
