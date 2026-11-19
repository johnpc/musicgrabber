"""Stopping work the user no longer wants: cancelling one job, ignoring a track.

Cancel is about a single Queue row. Ignore is about the watched track behind
it, because a refresh will happily open a brand new job for a track whose last
one failed or was cancelled; only a mark on the track itself makes "stop
trying" stick.
"""

from __future__ import annotations

from sqlite3 import Connection

CANCELLED_BY_USER = "Cancelled by you"

# owner_type in acquisition_targets -> (table, owner column)
_WATCHED_TABLES = {
    "watched_playlist": ("watched_playlist_tracks", "playlist_id"),
    "watched_artist": ("watched_artist_tracks", "artist_id"),
}


def cancel_job(conn: Connection, job_id: str, reason: str = CANCELLED_BY_USER) -> bool:
    """Cancel one job inside the caller's transaction. False if it had already finished.

    A job mid-download is marked at once; its worker notices at the next
    checkpoint and no further source is tried. Bytes already arriving may
    still land, in which case the job says completed, because it did.
    """
    cursor = conn.execute(
        """UPDATE jobs
           SET status = 'cancelled', error = ?, progress_stage = NULL,
               completed_at = datetime('now')
           WHERE id = ? AND status IN ('queued', 'downloading', 'unsure')""",
        (reason, job_id),
    )
    if not cursor.rowcount:
        return False
    conn.execute(
        """UPDATE acquisition_attempts
           SET status = 'cancelled', error = ?, completed_at = datetime('now')
           WHERE job_id = ? AND status = 'attempting'""",
        (reason, job_id),
    )
    conn.execute(
        """UPDATE acquisition_targets
           SET status = 'cancelled', last_error = ?, updated_at = datetime('now')
           WHERE id = (SELECT acquisition_target_id FROM jobs WHERE id = ?)""",
        (reason, job_id),
    )
    conn.execute(
        """UPDATE bulk_import_tracks SET status = 'cancelled', error = ?
           WHERE job_id = ? AND status IN ('pending', 'searching', 'queued', 'unsure')""",
        (reason, job_id),
    )
    return True


def watched_track_of_job(conn: Connection, job_id: str) -> tuple[str, str, str] | None:
    """(owner_type, owner_id, track_hash) of the watched track a job was fetching, if any.

    The acquisition target is asked first: it outlives "Clear queue", which
    unlinks the track's job_id. The track's own job_id is the fallback for
    jobs that never had a target.
    """
    row = conn.execute(
        """SELECT at.owner_type, at.owner_key
           FROM jobs j JOIN acquisition_targets at ON at.id = j.acquisition_target_id
           WHERE j.id = ?""",
        (job_id,),
    ).fetchone()
    if row and row[0] in _WATCHED_TABLES and ":" in (row[1] or ""):
        owner_id, track_hash = row[1].rsplit(":", 1)
        table, column = _WATCHED_TABLES[row[0]]
        exists = conn.execute(
            f"SELECT 1 FROM {table} WHERE {column} = ? AND track_hash = ?",
            (owner_id, track_hash),
        ).fetchone()
        if exists:
            return row[0], owner_id, track_hash
    for owner_type, (table, column) in _WATCHED_TABLES.items():
        linked = conn.execute(
            f"SELECT {column}, track_hash FROM {table} WHERE job_id = ? LIMIT 1",
            (job_id,),
        ).fetchone()
        if linked:
            return owner_type, linked[0], linked[1]
    return None


def set_watched_track_ignored(
    conn: Connection, owner_type: str, owner_id: str, track_hash: str, ignored: bool
) -> bool:
    """Mark or unmark a watched track as ignored. Ignoring also cancels its active job.

    False when no such track exists.
    """
    table, column = _WATCHED_TABLES[owner_type]
    row = conn.execute(
        f"SELECT job_id FROM {table} WHERE {column} = ? AND track_hash = ?",
        (owner_id, track_hash),
    ).fetchone()
    if not row:
        return False
    conn.execute(
        f"""UPDATE {table}
            SET ignored_at = CASE WHEN ? THEN COALESCE(ignored_at, datetime('now')) END
            WHERE {column} = ? AND track_hash = ?""",
        (int(bool(ignored)), owner_id, track_hash),
    )
    if ignored and row[0]:
        cancel_job(conn, row[0], "Cancelled: track ignored")
    return True
