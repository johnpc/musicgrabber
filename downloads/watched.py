"""
MusicGrabber - Watched playlist and artist bookkeeping

Marking a watched playlist's or artist's track as downloaded, and keeping the
playlist's M3U and the track's playlist comment tag in step.
"""

import sqlite3
from pathlib import Path
from typing import Optional

from core.db import db_conn, log_match_mismatch
from downloads.checks import _normalise_watched_match_text, _watched_track_matches_expected
from downloads.m3u import _tag_track_comment, rebuild_watched_playlist_m3u


def _mark_watched_track_downloaded(job_id: str, resolved_path: Optional[Path] = None, skip_mismatch: bool = False) -> bool:
    """Mark a watched playlist track as downloaded and rebuild the M3U if enabled.

    resolved_path, when provided, is stored on the track record so M3U rebuilds can
    use the actual on-disk path instead of reconstructing it from artist/title metadata.

    skip_mismatch bypasses the title comparison entirely, used when the track was
    found via duplicate check (already on disk from a different playlist/download)
    so there is no freshly-downloaded file to verify.
    This matters when Spotify sends non-ASCII names (e.g. '山下達郎') but the file
    lands on disk with a romanised name ('Tatsuro Yamashita').

    Returns False when the final downloaded metadata does not match the expected
    watched track for this job.
    """
    rebuild_playlist_ids: set[str] = set()
    rebuild_rows = []
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        job = conn.execute(
            "SELECT artist, title, user_id, user_chosen FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if not job:
            return True

        link = conn.execute(
            """SELECT wpt.playlist_id, wpt.artist AS expected_artist,
                      wpt.title AS expected_title
               FROM watched_playlist_tracks wpt
               WHERE wpt.job_id = ?
               LIMIT 1""",
            (job_id,),
        ).fetchone()

        got_artist_raw = job["artist"] or ""
        got_title_raw = job["title"] or ""
        if link:
            # Found via duplicate check: already on disk, no fresh file to verify.
            if skip_mismatch:
                print(f"Mismatch check skipped for job {job_id} (duplicate-skip)")
            elif job["user_chosen"]:
                # Picked by hand from Choose version / Find Versions: the
                # human has already compared it, and outranks the regex.
                skip_mismatch = True
                print(f"Mismatch check skipped for job {job_id} (version chosen by hand)")

            exp_artist_raw = link["expected_artist"] or ""
            exp_title_raw = link["expected_title"] or ""
            if not skip_mismatch and not _watched_track_matches_expected(
                exp_artist_raw, exp_title_raw, got_artist_raw, got_title_raw
            ):
                msg = (
                    f"Watched track mismatch: expected '{exp_artist_raw} - {exp_title_raw}', "
                    f"got '{got_artist_raw or 'Unknown'} - {got_title_raw or 'Unknown'}'"
                )
                print(msg)
                log_match_mismatch(
                    job_id=job_id,
                    playlist_id=link["playlist_id"],
                    expected_artist=exp_artist_raw,
                    expected_title=exp_title_raw,
                    actual_artist=got_artist_raw,
                    actual_title=got_title_raw,
                    exp_normalised=f"{_normalise_watched_match_text(exp_artist_raw)} - {_normalise_watched_match_text(exp_title_raw)}",
                    got_normalised=f"{_normalise_watched_match_text(got_artist_raw)} - {_normalise_watched_match_text(got_title_raw)}",
                )
                old = conn.execute(
                    "SELECT error FROM jobs WHERE id = ?", (job_id,)
                ).fetchone()
                old_error = (old[0] or "").strip() if old else ""
                merged_error = f"{old_error} | {msg}" if old_error else msg
                conn.execute(
                    "UPDATE jobs SET status = 'completed_with_errors', error = ? WHERE id = ?",
                    (merged_error, job_id),
                )
                conn.commit()
                return False

            linked_rows = conn.execute(
                """SELECT DISTINCT playlist_id
                   FROM watched_playlist_tracks
                   WHERE job_id = ?""",
                (job_id,),
            ).fetchall()
            rebuild_playlist_ids.update(row[0] for row in linked_rows)
            conn.execute(
                """UPDATE watched_playlist_tracks
                   SET downloaded_at = datetime('now'), resolved_path = ?
                   WHERE job_id = ?""",
                (str(resolved_path) if resolved_path else None, job_id),
            )

        # The full Search button routes a download into the right physical
        # playlist, but unlike Retry it does not link that job to the watched
        # database row. Reconcile any equivalent unresolved rows for this user
        # when a job succeeds (or is skipped as an existing duplicate). This
        # also heals the same song across several watched playlists at once.
        unresolved = conn.execute(
            """SELECT wpt.playlist_id, wpt.track_hash, wpt.artist, wpt.title
               FROM watched_playlist_tracks wpt
               JOIN watched_playlists wp ON wp.id = wpt.playlist_id
               LEFT JOIN jobs linked_job ON linked_job.id = wpt.job_id
               WHERE wpt.downloaded_at IS NULL
                 AND wp.user_id IS ?
                 AND (
                     linked_job.status IS NULL
                     OR linked_job.status NOT IN ('queued', 'downloading')
                 )""",
            (job["user_id"],),
        ).fetchall()
        for row in unresolved:
            if not _watched_track_matches_expected(
                row["artist"] or "",
                row["title"] or "",
                got_artist_raw,
                got_title_raw,
            ):
                continue
            conn.execute(
                """UPDATE watched_playlist_tracks
                   SET downloaded_at = datetime('now'), resolved_path = ?
                   WHERE playlist_id = ? AND track_hash = ?""",
                (
                    str(resolved_path) if resolved_path else None,
                    row["playlist_id"],
                    row["track_hash"],
                ),
            )
            rebuild_playlist_ids.add(row["playlist_id"])

        conn.commit()

        # macOS Music smart-playlist support: stamp every now-matching watched
        # playlist into COMMENT. The helper performs its own opt-in check.
        if resolved_path and rebuild_playlist_ids:
            _tag_track_comment(
                resolved_path, got_artist_raw, got_title_raw, conn=conn
            )

        if rebuild_playlist_ids:
            placeholders = ",".join("?" for _ in rebuild_playlist_ids)
            rebuild_rows = conn.execute(
                f"""SELECT id, name, make_m3u, use_playlists_dir, sync_mode,
                           custom_subdir, user_id
                    FROM watched_playlists
                    WHERE make_m3u = 1
                      AND id IN ({placeholders})
                    ORDER BY id""",
                tuple(sorted(rebuild_playlist_ids)),
            ).fetchall()

    for row in rebuild_rows:
        rebuild_watched_playlist_m3u(
            row["id"], row["name"],
            use_playlists_dir=bool(row["use_playlists_dir"]),
            sync_mode=row["sync_mode"] or "append",
            user_id=row["user_id"],
            custom_subdir=row["custom_subdir"] or None,
        )
    return True


def _mark_watched_artist_track_downloaded(job_id: str, resolved_path: Optional[Path] = None) -> None:
    """Mark a watched artist track as downloaded.

    Called alongside _mark_watched_track_downloaded at every successful download
    completion point. No-ops silently if no watched_artist_tracks row links this job.
    """
    resolved_path_str = str(resolved_path) if resolved_path else None
    with db_conn() as conn:
        conn.execute(
            """UPDATE watched_artist_tracks
               SET downloaded_at = datetime('now'), resolved_path = ?
               WHERE job_id = ?""",
            (resolved_path_str, job_id),
        )
        conn.commit()
