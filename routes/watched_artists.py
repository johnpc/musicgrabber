"""
MusicGrabber - Watched artist routes

Following artists: finding them, adding and editing them, their tracks and
albums, and retrying what is missing.
"""

import sqlite3
import uuid

from fastapi import APIRouter, HTTPException, Request

from core.db import db_conn
from core.models import WatchedArtistRequest, WatchedArtistUpdate, RetryMissingTrackRequest
from core.settings import get_setting_bool
from core.utils import spawn_daemon_thread
from ingest.albums import album_audio_file_count, watched_album_display_state
from ingest.bulk_import import start_bulk_import_for_tracks
from ingest.job_control import set_watched_track_ignored
from ingest.watched_artists import refresh_watched_artist, wake_artist_scheduler, seed_artist_albums
from metadata.musicbrainz import MusicBrainzUnavailable
from routes.common import _enforce_peon_format, _expose_conversion_intent, _is_peon, _user_scope, _require_admin


router = APIRouter()


@router.post("/api/watched-artists")
def add_watched_artist(body: WatchedArtistRequest, http_request: Request):
    """Add an artist to watch. Seeds all known singles then queues any after from_date."""
    _enforce_peon_format(http_request, body)
    user_id = http_request.state.user_id

    # Singles and albums are independent follows, so arriving here for an artist
    # you already watch is no longer an error: it means "and albums too, please".
    # Switch on whichever mode was asked for and leave the other one exactly as it
    # was; nobody wants to lose their singles history by browsing an album list.
    with db_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM watched_artists WHERE mbid = ? AND (user_id = ? OR (user_id IS NULL AND ? IS NULL))",
            (body.mbid, user_id, user_id)
        ).fetchone()

    if existing:
        artist_id = existing[0]
        with db_conn() as conn:
            if body.watch_singles:
                # Re-following for singles re-applies the from_date the user just
                # picked; that is the whole point of the form they filled in.
                conn.execute(
                    "UPDATE watched_artists SET watch_singles = 1, from_date = ?, enabled = 1 WHERE id = ?",
                    (body.from_date, artist_id)
                )
            conn.commit()
        already_watched = True
    else:
        artist_id = str(uuid.uuid4())[:8]
        already_watched = False
        with db_conn() as conn:
            conn.execute(
                """INSERT INTO watched_artists
                   (id, name, mbid, from_date, refresh_interval_hours, convert_audio,
                    watch_singles, user_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (artist_id, body.name, body.mbid, body.from_date,
                 body.refresh_interval_hours, int(body.convert_audio),
                 int(body.watch_singles), user_id)
            )
            conn.commit()

    # If auto_add_albums was requested, seed the current album list as
    # already-seen BEFORE flipping the flag on, so the first refresh (spawned
    # below) can never mistake the whole back catalogue for new arrivals. If
    # MusicBrainz is unreachable right now, the artist is still created and
    # watched for singles as normal; auto_add_albums simply stays off and the
    # warning tells the user to flip the toggle again once MB is back.
    auto_add_albums_warning = None
    already_auto_adding = False
    if already_watched:
        with db_conn() as conn:
            row = conn.execute(
                "SELECT auto_add_albums FROM watched_artists WHERE id = ?", (artist_id,)
            ).fetchone()
            already_auto_adding = bool(row and row[0])
    if body.auto_add_albums and not already_auto_adding:
        try:
            seed_artist_albums(artist_id, body.mbid, user_id=user_id)
            with db_conn() as conn:
                conn.execute("UPDATE watched_artists SET auto_add_albums = 1 WHERE id = ?", (artist_id,))
                conn.commit()
        except MusicBrainzUnavailable as e:
            auto_add_albums_warning = (
                f"Could not seed the current album list ({e}); auto-add-albums was left off. "
                "Try the toggle again once MusicBrainz is reachable."
            )

    # The first refresh seeds the entire back-catalogue from MusicBrainz, which
    # for a prolific artist (Radiohead, looking at you) can take a couple of
    # minutes. Run it in the background so the request returns immediately; the UI
    # already polls refresh_state/refresh_stage to show progress. Running it inline
    # would leave the HTTP request hanging long enough to trip client/proxy timeouts.
    spawn_daemon_thread(refresh_watched_artist, artist_id)
    response = {
        "id": artist_id,
        "name": body.name,
        "mbid": body.mbid,
        "from_date": body.from_date,
        "auto_add_albums": (bool(body.auto_add_albums) or already_auto_adding) and auto_add_albums_warning is None,
        "watch_singles": bool(body.watch_singles),
        "already_watched": already_watched,
        "refresh_state": "running",
        "seeding": True,
    }
    if auto_add_albums_warning:
        response["warning"] = auto_add_albums_warning
    return response


@router.get("/api/watched-artists")
def list_watched_artists(http_request: Request):
    """List all watched artists with track counts."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        rows = conn.execute(
            f"""SELECT wa.*,
                (SELECT COUNT(*) FROM watched_artist_tracks wat WHERE wat.artist_id = wa.id) as tracked_count,
                (SELECT COUNT(*) FROM watched_artist_tracks wat WHERE wat.artist_id = wa.id AND wat.downloaded_at IS NOT NULL) as downloaded_count
               FROM watched_artists wa
               WHERE {_scope_frag}
               ORDER BY wa.name COLLATE NOCASE""",
            _scope_params
        ).fetchall()
    return {"artists": [_expose_conversion_intent(dict(r)) for r in rows]}


@router.put("/api/watched-artists/{artist_id}")
def update_watched_artist(artist_id: str, request: WatchedArtistUpdate, http_request: Request):
    """Update a watched artist's settings."""
    if _is_peon(http_request):
        request.convert_audio = None  # Peons cannot change conversion setting
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    _scope_frag, _scope_params = _user_scope(user_id, is_admin)

    updates: list[str] = []
    params: list = []
    if request.enabled is not None:
        updates.append("enabled = ?"); params.append(int(request.enabled))
    if request.refresh_interval_hours is not None:
        updates.append("refresh_interval_hours = ?"); params.append(request.refresh_interval_hours)
    if request.convert_audio is not None:
        updates.append("convert_audio = ?"); params.append(int(request.convert_audio))
    if request.from_date is not None:
        updates.append("from_date = ?"); params.append(request.from_date)

    # auto_add_albums: switching it ON seeds the artist's current albums as
    # already-seen BEFORE the flag itself is persisted below, so nothing reading
    # this flag (the scheduler included) can ever observe "on" without the seed
    # rows already in place. That is the anti-avalanche guarantee; flipping it
    # off, or leaving an already-on artist on, needs no reseed.
    if request.auto_add_albums is not None:
        with db_conn() as conn:
            row = conn.execute(
                f"SELECT auto_add_albums, mbid FROM watched_artists WHERE id = ? AND {_scope_frag}",
                (artist_id, *_scope_params)
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Artist not found")
        if request.auto_add_albums and not row[0]:
            try:
                seed_artist_albums(artist_id, row[1], user_id=user_id)
            except MusicBrainzUnavailable as e:
                raise HTTPException(
                    status_code=503,
                    detail=f"Could not seed the current album list: {e}. Try again in a moment.",
                )
        updates.append("auto_add_albums = ?"); params.append(int(request.auto_add_albums))

    if request.watch_singles is not None:
        updates.append("watch_singles = ?"); params.append(int(request.watch_singles))

    # Both switches off leaves a follow that follows nothing, which would sit in
    # the list quietly doing sod all forever. Refuse it and point at Delete, which
    # is what the user actually meant.
    if request.watch_singles is not None or request.auto_add_albums is not None:
        with db_conn() as conn:
            current = conn.execute(
                f"SELECT watch_singles, auto_add_albums FROM watched_artists WHERE id = ? AND {_scope_frag}",
                (artist_id, *_scope_params)
            ).fetchone()
        if not current:
            raise HTTPException(status_code=404, detail="Artist not found")
        next_singles = request.watch_singles if request.watch_singles is not None else bool(current[0])
        next_albums = request.auto_add_albums if request.auto_add_albums is not None else bool(current[1])
        if not next_singles and not next_albums:
            raise HTTPException(
                status_code=400,
                detail="An artist has to be followed for singles, albums or both. "
                       "To stop following them entirely, use Delete.",
            )

    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")

    with db_conn() as conn:
        conn.execute(
            f"UPDATE watched_artists SET {', '.join(updates)} WHERE id = ? AND {_scope_frag}",
            (*params, artist_id, *_scope_params)
        )
        conn.commit()
        conn.row_factory = sqlite3.Row
        updated = conn.execute(
            f"SELECT * FROM watched_artists WHERE id = ? AND {_scope_frag}",
            (artist_id, *_scope_params)
        ).fetchone()
    if not updated:
        raise HTTPException(status_code=404, detail="Artist not found")
    wake_artist_scheduler()
    return dict(updated)


@router.delete("/api/watched-artists/{artist_id}")
def delete_watched_artist(artist_id: str, http_request: Request):
    """Remove a watched artist and all its tracked tracks."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        artist = conn.execute(
            f"SELECT name FROM watched_artists WHERE id = ? AND {_scope_frag}",
            (artist_id, *_scope_params)
        ).fetchone()
        if not artist:
            raise HTTPException(status_code=404, detail="Artist not found")
        conn.execute("DELETE FROM watched_artist_tracks WHERE artist_id = ?", (artist_id,))
        conn.execute("DELETE FROM watched_artists WHERE id = ?", (artist_id,))
        conn.commit()
    wake_artist_scheduler()
    return {"success": True, "message": f"Stopped watching {artist[0]}"}


@router.post("/api/watched-artists/{artist_id}/refresh")
def refresh_single_artist(artist_id: str, http_request: Request):
    """Manually trigger a refresh for one watched artist."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        row = conn.execute(
            f"SELECT id FROM watched_artists WHERE id = ? AND {_scope_frag}",
            (artist_id, *_scope_params)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Artist not found")
    # Background, same as create: a manual refresh of a prolific artist would
    # otherwise hang the request for minutes. The UI polls refresh_state.
    spawn_daemon_thread(refresh_watched_artist, artist_id)
    return {"artist_id": artist_id, "refresh_state": "running", "started": True}


@router.get("/api/watched-artists/{artist_id}/tracks")
def get_watched_artist_tracks(artist_id: str, http_request: Request, limit: int = 50, offset: int = 0):
    """Return a page of tracked singles for a watched artist with job status.

    Prolific artists run to hundreds of singles, so the list is paginated for
    display ('cycles'). limit<=0 means "everything" for callers that still want
    the lot. Always returns the total so the UI can render a pager.
    """
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    # Clamp to sane bounds; limit<=0 is the "give me all of it" escape hatch.
    paged = limit > 0
    limit = min(limit, 500) if paged else -1
    offset = max(offset, 0)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        artist = conn.execute(
            f"SELECT name FROM watched_artists WHERE id = ? AND {_scope_frag}",
            (artist_id, *_scope_params)
        ).fetchone()
        if not artist:
            raise HTTPException(status_code=404, detail="Artist not found")
        total = conn.execute(
            "SELECT COUNT(*) FROM watched_artist_tracks WHERE artist_id = ?",
            (artist_id,)
        ).fetchone()[0]
        query = """SELECT wat.artist, wat.title, wat.release_date, wat.downloaded_at,
                      wat.resolved_path, wat.job_id, j.status as job_status, j.error as job_error
               FROM watched_artist_tracks wat
               LEFT JOIN jobs j ON wat.job_id = j.id
               WHERE wat.artist_id = ?
               ORDER BY wat.release_date DESC NULLS LAST, wat.title"""
        params: tuple = (artist_id,)
        if paged:
            query += " LIMIT ? OFFSET ?"
            params = (artist_id, limit, offset)
        tracks = conn.execute(query, params).fetchall()
    return {
        "artist": artist[0],
        "tracks": [dict(t) for t in tracks],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/api/watched-artists/{artist_id}/missing")
def get_missing_artist_tracks(artist_id: str, http_request: Request):
    """Return singles that haven't been downloaded and have no active job.

    Ignored singles are included, flagged by ignored_at, so the panel can offer
    Unignore; they are the one place left to find them once the Queue is cleared.
    """
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        artist = conn.execute(
            f"SELECT name FROM watched_artists WHERE id = ? AND {_scope_frag}",
            (artist_id, *_scope_params)
        ).fetchone()
        if not artist:
            raise HTTPException(status_code=404, detail="Artist not found")
        tracks = conn.execute(
            """SELECT wat.track_hash, wat.artist, wat.title, wat.release_date, wat.ignored_at,
                      j.status as job_status, j.error as job_error
               FROM watched_artist_tracks wat
               LEFT JOIN jobs j ON wat.job_id = j.id
               WHERE wat.artist_id = ?
                 AND wat.downloaded_at IS NULL
                 AND (j.status IS NULL OR j.status NOT IN ('queued', 'downloading'))
               ORDER BY wat.release_date DESC NULLS LAST, wat.title""",
            (artist_id,)
        ).fetchall()
    return {"artist": artist[0], "tracks": [dict(t) for t in tracks]}


@router.get("/api/watched-artists/{artist_id}/albums")
def get_watched_artist_albums(artist_id: str, http_request: Request):
    """Return known albums with both historical and current display state.

    ``status`` retains the event that introduced the row (seen/queued/failed),
    while ``display_status`` combines the linked import with a cheap on-disk
    count. Populated by seeding (on enabling
    auto_add_albums) and by refreshes once it's on; empty for artists that have
    never had the toggle switched on."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        artist = conn.execute(
            f"SELECT name FROM watched_artists WHERE id = ? AND {_scope_frag}",
            (artist_id, *_scope_params)
        ).fetchone()
        if not artist:
            raise HTTPException(status_code=404, detail="Artist not found")
        rows = conn.execute(
            """SELECT waa.title, waa.year, waa.release_mbid,
                      waa.release_group_mbid, waa.status, waa.queued_at,
                      waa.import_id, waa.attempt_count, waa.last_attempt_at,
                      waa.last_error, bi.status AS import_status,
                      bi.album_total_tracks AS expected_track_count,
                      bi.total_tracks AS import_track_count,
                      (SELECT COUNT(*) FROM bulk_import_tracks t
                         LEFT JOIN jobs j ON j.id = t.job_id
                        WHERE t.import_id = waa.import_id
                          AND (t.status = 'skipped'
                               OR j.status IN ('completed', 'completed_with_errors'))
                      ) AS import_owned_count
               FROM watched_artist_albums waa
               LEFT JOIN bulk_imports bi ON bi.id = waa.import_id
               WHERE waa.artist_id = ?
               ORDER BY year DESC NULLS LAST, title""",
            (artist_id,)
        ).fetchall()

    artist_name = artist["name"]
    from_library = get_setting_bool("album_tracks_from_library", False)
    out = []
    for r in rows:
        d = dict(r)
        # Cheap filesystem count only; no MusicBrainz call per row. The import's
        # album_total_tracks is the expected full release size, even when that
        # particular import only had to fetch a missing subset.
        audio_count = album_audio_file_count(
            artist_name, d["title"], user_id=user_id
        )
        if from_library and d.get("import_id") and d.get("expected_track_count"):
            # Albums as individual tracks: the folder proves nothing once an
            # organiser has moved the songs, so the import is the record. What
            # it did not have to queue was already owned; add what it skipped
            # as already in the library and what it downloaded.
            recorded = (
                int(d["expected_track_count"]) - int(d.get("import_track_count") or 0)
                + int(d.get("import_owned_count") or 0)
            )
            audio_count = max(audio_count, recorded)
        d.update(watched_album_display_state(
            d.get("status"),
            d.get("import_status"),
            audio_count,
            d.get("expected_track_count"),
        ))
        if from_library and not d.get("import_id") and d.get("status") == "queued" and not audio_count:
            # Queued with nothing to fetch: every song was already in the library.
            d.update({"display_status": "complete", "status_detail": "Already in your library"})
        for key in ("import_track_count", "import_owned_count"):
            d.pop(key, None)
        if d.get("status") == "failed" and d.get("last_error"):
            count = int(d.get("attempt_count") or 0)
            d["status_detail"] = (
                f"Queue attempt {count} failed: {d['last_error']}. "
                "It will retry on the next artist check."
            )
        out.append(d)
    return {"artist": artist_name, "albums": out}


@router.post("/api/watched-artists/{artist_id}/retry-track")
def retry_missing_artist_track(artist_id: str, request: RetryMissingTrackRequest, http_request: Request):
    """Retry downloading a specific missing single."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        artist = conn.execute(
            f"SELECT name, convert_audio FROM watched_artists WHERE id = ? AND {_scope_frag}",
            (artist_id, *_scope_params)
        ).fetchone()
        if not artist:
            raise HTTPException(status_code=404, detail="Artist not found")
    import_id = start_bulk_import_for_tracks(
        [(request.artist, request.title)],
        convert_audio=bool(artist[1]),
        watch_artist_id=artist_id,
        user_id=user_id,
    )
    return {"success": True, "import_id": import_id}


@router.post("/api/watched-artists/{artist_id}/retry-all-missing")
def retry_all_missing_artist_tracks(artist_id: str, http_request: Request):
    """Queue all undownloaded singles for this artist in one bulk import."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        _scope_frag, _scope_params = _user_scope(user_id, is_admin)
        artist = conn.execute(
            f"SELECT name, convert_audio FROM watched_artists WHERE id = ? AND {_scope_frag}",
            (artist_id, *_scope_params)
        ).fetchone()
        if not artist:
            raise HTTPException(status_code=404, detail="Artist not found")
        tracks = conn.execute(
            """SELECT artist, title FROM watched_artist_tracks
               WHERE artist_id = ?
                 AND downloaded_at IS NULL
                 AND ignored_at IS NULL
                 AND (job_id IS NULL OR job_id NOT IN (
                     SELECT id FROM jobs WHERE status IN ('queued', 'downloading')
                 ))
               ORDER BY release_date DESC NULLS LAST, title""",
            (artist_id,)
        ).fetchall()
    if not tracks:
        return {"success": True, "queued": 0, "import_id": None}
    import_id = start_bulk_import_for_tracks(
        [(t["artist"], t["title"]) for t in tracks],
        convert_audio=bool(artist["convert_audio"]),
        watch_artist_id=artist_id,
        user_id=user_id,
    )
    return {"success": True, "queued": len(tracks), "import_id": import_id}


def _set_artist_track_ignored(artist_id: str, track_hash: str, http_request: Request, ignored: bool) -> dict:
    with db_conn() as conn:
        _scope_frag, _scope_params = _user_scope(
            http_request.state.user_id, http_request.state.is_admin
        )
        owned = conn.execute(
            f"SELECT 1 FROM watched_artists WHERE id = ? AND {_scope_frag}",
            (artist_id, *_scope_params),
        ).fetchone()
        if not owned or not set_watched_track_ignored(
            conn, "watched_artist", artist_id, track_hash, ignored
        ):
            raise HTTPException(status_code=404, detail="Watched artist track not found")
        conn.commit()
    return {"artist_id": artist_id, "track_hash": track_hash, "ignored": ignored}


@router.post("/api/watched-artists/{artist_id}/tracks/{track_hash}/ignore")
def ignore_watched_artist_track(artist_id: str, track_hash: str, http_request: Request):
    """Stop downloading this single: its active job is cancelled and refreshes skip it."""
    return _set_artist_track_ignored(artist_id, track_hash, http_request, True)


@router.post("/api/watched-artists/{artist_id}/tracks/{track_hash}/unignore")
def unignore_watched_artist_track(artist_id: str, track_hash: str, http_request: Request):
    """Let refreshes chase this single again."""
    return _set_artist_track_ignored(artist_id, track_hash, http_request, False)


@router.post("/api/watched-artists/check-all")
def check_all_watched_artists(http_request: Request):
    """Trigger a refresh for all watched artists that are due."""
    _require_admin(http_request)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        artists = conn.execute("""
            SELECT id, name FROM watched_artists
            WHERE enabled = 1
            AND (last_checked IS NULL
                 OR datetime(last_checked, '+' || refresh_interval_hours || ' hours') < datetime('now'))
        """).fetchall()

    if not artists:
        return {"checked": 0, "message": "No artists due for refresh", "results": []}

    results = []
    for a in artists:
        result = refresh_watched_artist(a["id"])
        results.append(result)

    total_new = sum(r.get("new_tracks", 0) for r in results)
    return {
        "checked": len(results),
        "total_new_tracks": total_new,
        "results": results,
    }
