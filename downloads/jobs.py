"""
MusicGrabber - Download jobs

The job row: status updates, cancellation, the album context a job was queued
with, which sources it may fall back to, and its source history.
"""

import json
import re
import sqlite3
import uuid
from pathlib import Path

from core.db import db_conn
from downloads.naming import _derive_names_from_override_dir
from library import library_index
from library.library_mount import wait_for_library
import sources
import sources as sources_registry  # the local name 'sources' is taken below


# Job statuses that mean "the audio is where it is going to stay".
_INDEXABLE_JOB_STATUSES = frozenset({"completed", "completed_with_errors"})


def _default_metadata_source(source: str) -> str:
    """Metadata fallback label when no AcoustID/MusicBrainz match is available."""
    registered = sources.get(source or "youtube")
    return registered.metadata_label if registered else "youtube_guessed"


def _is_slskd_job(source: str | None) -> bool:
    """Does this job travel the slskd pipeline rather than the URL-driven ones?"""
    registered = sources.get(source)
    return bool(registered and registered.pipeline == "slskd")


def _bulk_album_context(job_id: str) -> dict:
    """Album context for a job queued by an Albums-tab bulk import, or {}.

    Prefers the track's place on the release, stored since v4.3.1. Older rows
    only know their line in the import, which is right for a full single-disc
    album and wrong for anything else, but it is all they have.
    """
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        bi_row = conn.execute(
            """
            SELECT bi.override_dir, bi.album_release_mbid, bi.total_tracks,
                   bi.album_total_tracks, bi.album_year, bi.album_title, bi.album_artist,
                   bit.artist AS track_artist, bit.song AS track_title, bit.line_num,
                   bit.album_track_number, bit.album_track_total,
                   bit.album_disc_number, bit.album_disc_total
            FROM bulk_import_tracks bit
            JOIN bulk_imports bi ON bi.id = bit.import_id
            WHERE bit.job_id = ?
              AND bi.override_dir IS NOT NULL
              AND bi.override_dir != ''
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()
    if not bi_row:
        return {}
    override_dir = (bi_row["override_dir"] or "").strip() or None
    album_artist, album_name = _derive_names_from_override_dir(override_dir)
    # The folder may be "Album (2004)", ours or Lidarr's, and the year is no
    # part of the album's name. The sidecar written at queue time knows better;
    # where there is none, as in Lidarr's folders or a set's "CD 02", the import does.
    try:
        info = json.loads((Path(override_dir) / ".albuminfo").read_text(encoding="utf-8")) if override_dir else {}
    except (OSError, ValueError):
        info = {}
    album_artist = (info.get("artist") or "").strip() or (bi_row["album_artist"] or "").strip() or album_artist
    album_name = (info.get("album") or "").strip() or (bi_row["album_title"] or "").strip() or album_name
    track_number = bi_row["album_track_number"] or bi_row["line_num"]
    track_total = bi_row["album_track_total"] or bi_row["album_total_tracks"] or bi_row["total_tracks"]
    return {
        "override_dir": override_dir,
        "release_mbid": (bi_row["album_release_mbid"] or "").strip() or None,
        "album_artist": album_artist,
        "album_name": album_name or None,
        "track_artist": (bi_row["track_artist"] or "").strip() or album_artist,
        "track_title": (bi_row["track_title"] or "").strip() or None,
        "track_number": int(track_number) if track_number else None,
        "track_total": int(track_total) if track_total else None,
        "disc_number": bi_row["album_disc_number"],
        "disc_total": bi_row["album_disc_total"],
        "year": (bi_row["album_year"] or "").strip() or None,
    }


def _get_job_album_context(job_id: str) -> dict:
    """Return album-routing context stored on a single download job."""
    if not job_id:
        return {}

    def _year_from_albuminfo(override_dir: str | None) -> str | None:
        """Read the album year out of the folder's .albuminfo sidecar.

        "Add to album..." singles set the jobs.album_* columns rather than
        creating a bulk_imports row, so there is no album_year to inherit and
        the track lands with an empty DATE tag while its neighbours all carry
        one. The sidecar written when the album was first downloaded knows the
        answer and is sitting in the very folder the file is about to land in.
        """
        if not override_dir:
            return None
        try:
            sidecar = Path(override_dir) / ".albuminfo"
            if not sidecar.exists():
                return None
            data = json.loads(sidecar.read_text())
            return (str(data.get("year") or "").strip()) or None
        except Exception:
            return None

    try:
        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT *
                FROM jobs
                WHERE id = ?
                LIMIT 1
                """,
                (job_id,),
            ).fetchone()
        if row and row["download_type"] == "upgrade":
            # Track Upgrades points override_dir at a scratch staging folder, not a
            # real Artist/Album path, so deriving names from it would be a shot in
            # the dark. perform_upgrade() reapplies the original artist/title itself
            # once the file lands, so there's nothing useful for us to add here.
            return {}
        if row and "album_context" in row.keys() and row["album_context"]:
            return json.loads(row["album_context"])
        if not row:
            return _bulk_album_context(job_id)

        override_dir = (row["override_dir"] or "").strip() or None
        release_mbid = (row["album_release_mbid"] or "").strip() or None
        album_name = (row["album_name"] or "").strip() or None
        track_title = (row["album_track_title"] or "").strip() or None
        track_number = int(row["album_track_number"]) if row["album_track_number"] else None
        track_total = int(row["album_track_total"]) if row["album_track_total"] else None

        # An album import's own jobs carry none of this; the import row does. A
        # rescue of one names the folder and release (from its acquisition
        # target) and nothing else, so the import row it now serves still fills
        # in the track artist, title, disc, and year, and its own columns win.
        bulk_context = _bulk_album_context(job_id)
        if bulk_context:
            own = {
                "override_dir": override_dir, "release_mbid": release_mbid, "album_name": album_name,
                "track_title": track_title, "track_number": track_number, "track_total": track_total,
            }
            return {**bulk_context, **{key: value for key, value in own.items() if value is not None}}

        album_artist, album_name_from_dir = _derive_names_from_override_dir(override_dir)
        return {
            "override_dir": (row["override_dir"] or "").strip() or None,
            "release_mbid": release_mbid,
            "album_artist": album_artist,
            "album_name": album_name or album_name_from_dir or None,
            "selected_album": (row["selected_album"] or "").strip() if "selected_album" in row.keys() else "",
            "track_title": track_title,
            "track_number": track_number,
            "track_total": track_total,
            "year": _year_from_albuminfo(override_dir),
        }
    except Exception:
        return {}


def stated_album_for_job(job_id: str) -> dict:
    """The album the importer said this job's track is from (see StatedAlbum), or {}.

    Found through the acquisition target, which a retry or rescue job shares.
    """
    try:
        with db_conn() as conn:
            row = conn.execute(
                """SELECT t.stated_album FROM jobs j
                   JOIN bulk_import_tracks t ON t.acquisition_target_id = j.acquisition_target_id
                   WHERE j.id = ? AND t.stated_album IS NOT NULL LIMIT 1""",
                (job_id,),
            ).fetchone()
    except sqlite3.OperationalError:
        return {}  # a hand-built or older table without the column
    return json.loads(row[0]) if row else {}


def _get_album_track_tag_context(job_id: str) -> tuple[int | None, int | None]:
    """Return (track_number, track_total) for album-mode bulk-import jobs."""
    if not job_id:
        return None, None
    job_ctx = _get_job_album_context(job_id)
    track_number = job_ctx.get("track_number")
    track_total = job_ctx.get("track_total")
    if track_number is not None or track_total is not None:
        if track_number is not None and track_number <= 0:
            track_number = None
        if track_total is not None and track_total <= 0:
            track_total = None
        return track_number, track_total
    try:
        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT bit.line_num AS track_number,
                       COALESCE(bi.album_total_tracks, bi.total_tracks) AS track_total
                FROM bulk_import_tracks bit
                JOIN bulk_imports bi ON bi.id = bit.import_id
                WHERE bit.job_id = ?
                  AND bi.override_dir IS NOT NULL
                  AND bi.override_dir != ''
                LIMIT 1
                """,
                (job_id,),
            ).fetchone()
        if not row:
            return None, None
        track_number = int(row["track_number"]) if row["track_number"] else None
        track_total = int(row["track_total"]) if row["track_total"] else None
        if track_number is not None and track_number <= 0:
            track_number = None
        if track_total is not None and track_total <= 0:
            track_total = None
        return track_number, track_total
    except Exception:
        return None, None


def _normalise_source_allowlist(raw_sources) -> set[str] | None:
    """Return a normalised source allow-list, or None when every source is allowed."""
    if raw_sources is None:
        return None
    if isinstance(raw_sources, str):
        values = raw_sources.split(",")
    else:
        values = raw_sources
    sources = {
        str(source).strip().lower()
        for source in values
        if source is not None and str(source).strip()
    }
    if not sources or "all" in sources:
        return None
    return sources_registry.with_routes(sources)


def get_job_source_allowlist(job_id: str) -> set[str] | None:
    """Recover the watched import's source snapshot for a queued job.

    Bulk imports own the authoritative snapshot. Jobs queued by the manual
    watched-track picker have no bulk row, so they fall back to the playlist's
    current selection. Ordinary jobs return None and may use every source.
    """
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT bi.preferred_sources
               FROM bulk_import_tracks bit
               JOIN bulk_imports bi ON bi.id = bit.import_id
               WHERE bit.job_id = ?
               LIMIT 1""",
            (job_id,),
        ).fetchone()
        if not row:
            row = conn.execute(
                """SELECT wp.preferred_sources
                   FROM watched_playlist_tracks wpt
                   JOIN watched_playlists wp ON wp.id = wpt.playlist_id
                   WHERE wpt.job_id = ?
                   LIMIT 1""",
                (job_id,),
            ).fetchone()
    return _normalise_source_allowlist(row["preferred_sources"] if row else None)


_ALLOWED_JOB_COLS = frozenset({
    "video_id", "title", "artist", "status", "error", "download_type",
    "playlist_name", "total_tracks", "completed_tracks", "failed_tracks",
    "skipped_tracks", "m3u_path", "source", "slskd_username", "slskd_filename", "slskd_size",
    "convert_audio", "source_url", "file_deleted", "metadata_source",
    "final_path",
    "override_dir", "album_release_mbid", "album_name", "album_track_title",
    "album_track_number", "album_track_total", "completed_at", "uploader",
    "audio_quality", "progress_stage", "source_history", "requested_video_fallback",
})


def _next_source_history(existing: str | list | None, current_source: str | None,
                         new_source: str | None) -> list[str]:
    """Return source history with a genuine source transition appended once."""
    if isinstance(existing, str):
        try:
            history = json.loads(existing)
        except (TypeError, ValueError):
            history = []
    elif isinstance(existing, list):
        history = list(existing)
    else:
        history = []
    history = [str(source) for source in history if source]
    if current_source and not history:
        history.append(current_source)
    if new_source and (not history or history[-1] != new_source):
        history.append(new_source)
    return history


# A column name, as opposed to anything else someone might smuggle into an
# f-string of SQL. SQLite turns away names that are not columns by itself.
_JOB_COLUMN_SHAPE = re.compile(r"^[a-z_][a-z0-9_]*$")


def new_job_id() -> str:
    """A fresh job ID: 16 hex characters of a uuid4.

    It used to be 8, which is 32 bits and a birthday-paradox coin toss once a
    jobs table passes about 50,000 rows, at which point an insert fails with
    an IntegrityError. 64 bits puts that comfortably past the heat death of
    anyone's music library, and it is still short enough to read in a log.
    Older 8-character rows are left exactly as they are."""
    return uuid.uuid4().hex[:16]


def insert_job(conn: sqlite3.Connection, job_id: str, *, user_id: str | None, **fields) -> None:
    """Insert one jobs row on the caller's connection. Does not commit.

    ``user_id`` is required on purpose: a job nobody owns is invisible to its
    owner's Queue, so writing ``user_id=None`` has to be a decision rather
    than an oversight. Everything else is whichever columns the caller sets;
    the schema's defaults (status 'queued', download_type 'single',
    created_at) cover the rest."""
    bad = [name for name in fields if not _JOB_COLUMN_SHAPE.match(name)]
    if bad or "id" in fields:
        raise ValueError(f"insert_job: bad column name(s): {bad or ['id']}")
    columns = ["id", "user_id", *fields]
    conn.execute(
        f"INSERT INTO jobs ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
        (job_id, user_id, *fields.values()),
    )


def _update_job(job_id: str, **fields) -> None:
    """Update job fields in the database.

    Every update also bumps progress_at, the heartbeat the stale-job monitor
    watches; as long as a worker keeps touching its job, nobody calls the
    coroner on it."""
    if not fields:
        return
    unknown = set(fields) - _ALLOWED_JOB_COLS
    if unknown:
        raise ValueError(f"_update_job: unknown column(s): {unknown}")
    with db_conn() as conn:
        if "source" in fields and "source_history" not in fields:
            row = conn.execute(
                "SELECT source, source_history FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row:
                history = _next_source_history(row[1], row[0], fields.get("source"))
                fields["source_history"] = json.dumps(history)
        columns = ", ".join(f"{key} = ?" for key in fields)
        values = list(fields.values())
        # Cancelled stays cancelled: a worker that was mid-flight when the user
        # pulled the plug must not set it back to queued, downloading or failed,
        # or the acquisition loop takes that as permission to try the next
        # source. A file that finished landing anyway may still say completed.
        guard = (
            " AND status != 'cancelled'"
            if "status" in fields and fields["status"] not in _INDEXABLE_JOB_STATUSES
            else ""
        )
        conn.execute(
            f"UPDATE jobs SET {columns}, progress_at = datetime('now') WHERE id = ?{guard}",
            (*values, job_id),
        )
        conn.commit()

    # A job recording a local final path is the one moment we know for certain
    # where the file has ended up: after the promotion out of staging, after the
    # integrity check that might have deleted it again, after any relocation for
    # a name MusicBrainz spells better. Telling the index here rather than at the
    # move means it never holds a row for a file we thought better of.
    #
    # Deliberately not on failure, where final_path is written as breadcrumbs for
    # a file that may well have been binned. Playlist jobs point their final_path
    # at an .m3u, which the hook declines on sight.
    if fields.get("status") in _INDEXABLE_JOB_STATUSES and fields.get("final_path"):
        if library_index.index_file(fields["final_path"]):
            _judge_album_if_complete(job_id, fields["final_path"])


def _judge_album_if_complete(job_id: str, final_path: str) -> None:
    """The last FLAC of an album download has landed: weigh the album now.

    An album's tracks arrive as separate jobs sharing one folder. Once none of
    them is still queued or downloading, the lossless check is nudged to judge
    what is new straight away rather than at the next hourly look; it weighs
    each album together once its last track is checked. A nudge it does not
    need (switched off, or already busy) costs nothing.
    """
    if not str(final_path).lower().endswith(".flac"):
        return
    try:
        with db_conn() as conn:
            row = conn.execute("SELECT override_dir FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row or not row[0]:
                return
            waiting = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE override_dir = ? AND status IN ('queued', 'downloading')",
                (row[0],),
            ).fetchone()[0]
        if waiting:
            return
        from library import health  # imported here: health reaches back into downloads
        health.start_lossless_checks()
    except Exception as exc:
        print(f"Lossless check: could not start on a finished album ({exc})")


def _local_final_path(path: Path | str | None) -> str | None:
    """Return a stable absolute path only for a file visible on this host."""
    if not path:
        return None
    candidate = Path(path)
    if not candidate.is_absolute() or not candidate.exists():
        return None
    try:
        return str(candidate.resolve())
    except OSError:
        return str(candidate)


def _job_was_cancelled(job_id: str) -> bool:
    """True when cancellation won the race before a worker began."""
    if not job_id:
        return False
    with db_conn() as conn:
        row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return bool(row and row[0] == "cancelled")


def _wait_for_library(job_id: str) -> bool:
    """Hold a job at the door while the music library is missing.

    A job that starts while the share is unmounted would ask an empty folder
    what the library owns, then download into the local disk underneath it
    (library/library_mount.py). Waiting here, before either, costs nothing once
    the library is back. False if the job was cancelled while it waited.
    """
    def say(stage: str | None) -> bool:
        if _job_was_cancelled(job_id):
            return False
        _update_job(job_id, progress_stage=stage)
        return True

    return wait_for_library(say)
