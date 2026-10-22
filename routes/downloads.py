"""
MusicGrabber - Download route

Queueing a single download from a search result.
"""

import json
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from core.constants import MUSIC_DIR
from core.db import db_conn, upsert_album_track_lock
from core.models import DownloadRequest
from core.settings import get_albums_dir, get_setting
from core.utils import hash_track, sanitize_filename, spawn_daemon_thread
from downloads.acquisition_cycle import process_acquisition_cycle
from downloads.jobs import _get_job_album_context
from downloads.naming import album_lock_title
from downloads.worker_playlist import process_playlist_download
from ingest.acquisition import (
    attach_job_to_acquisition, begin_acquisition_cycle, ensure_acquisition_target,
)
from ingest.albums import resolve_album_track_repair, album_repair_files
from metadata.musicbrainz import MusicBrainzUnavailable
from routes.albums import _ensure_album_repair_idle
from routes.common import _enforce_peon_format, _job_source_url
from routes.search import _validated_search_token
import sources


router = APIRouter()


@router.post("/api/download")
def download(body: DownloadRequest, http_request: Request):
    """Queue a download job"""
    _enforce_peon_format(http_request, body)
    job_id = str(uuid.uuid4())[:8]
    user_id = http_request.state.user_id

    # Extract artist/title if not provided
    artist = body.artist
    title = body.title
    repair_context = None
    if body.album_repair:
        if body.download_type != "single" or body.playlist_name or body.use_playlists_dir:
            raise HTTPException(status_code=400, detail="Album repair cannot be combined with playlist routing")
        try:
            repair_context = resolve_album_track_repair(
                **body.album_repair.model_dump(), user_id=user_id,
            )
        except MusicBrainzUnavailable as exc:
            raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        artist = repair_context["track_artist"]
        title = repair_context["track_title"]

    # Create job record
    with db_conn() as conn:
        if repair_context:
            conn.execute("BEGIN IMMEDIATE")
            _ensure_album_repair_idle(conn, repair_context["override_dir"])
            if album_repair_files(repair_context):
                raise HTTPException(status_code=409, detail="A copy of this album track is present; use Search replacement again before downloading")
        # Determine source type
        source = body.source or "youtube"
        if sources.pipeline_of(source) == "slskd" and not (body.slskd_username and body.slskd_filename):
            source = "youtube"  # Fallback if slskd fields missing
        # An albums-only source's handles name files in a download client's
        # folder, and only an album import ever hands one out. Nothing a browser
        # sends here has any business naming one.
        registered = sources.get(source)
        if registered is not None and registered.albums_only:
            raise HTTPException(status_code=400, detail=f"{registered.label} only fetches whole albums; download the album instead")

        # Validate against how the source identifies its results, and work out
        # the URL to record. A retired source (MP3Phoenix, most recently) can
        # still turn up from a browser tab opened before the upgrade; that is a
        # 400, not a fall through to YouTube and a baffling "truncated YouTube ID".
        try:
            source_url = _job_source_url(
                source, video_id=body.video_id, source_url=body.source_url,
                slskd_username=body.slskd_username, slskd_filename=body.slskd_filename,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if body.download_type == "playlist" and sources.get(source).identified_by == "video_id":
            source_url = f"https://www.youtube.com/playlist?list={body.video_id}"

        album_release_mbid = (body.album_release_mbid or "").strip() or None
        album_artist = (body.album_artist or "").strip() or None
        album_name = (body.album_name or "").strip() or None
        album_track_title = (body.album_track_title or "").strip() or None
        album_track_number = int(body.album_track_number) if body.album_track_number else None
        album_track_total = int(body.album_track_total) if body.album_track_total else None
        if album_track_number is not None and album_track_number <= 0:
            album_track_number = None
        if album_track_total is not None and album_track_total <= 0:
            album_track_total = None
        album_disc_number = body.album_disc_number if (body.album_disc_number or 0) > 0 else None
        album_disc_total = body.album_disc_total if (body.album_disc_total or 0) > 0 else None
        override_dir = None

        album_fields_present = any([album_release_mbid, album_artist, album_name, album_track_title, album_track_number, album_track_total])
        if album_fields_present:
            if body.download_type == "playlist":
                raise HTTPException(status_code=400, detail="Album routing cannot be used with playlist downloads")
            # Full album routing requires MBID + name + track title.
            # Exception: no_mbid folder-only routing just needs album_name + album_artist.
            if album_release_mbid and (not album_name or not album_track_title):
                raise HTTPException(status_code=400, detail="album_name and album_track_title are required when album_release_mbid is provided")
            if not album_release_mbid and not album_name:
                raise HTTPException(status_code=400, detail="album_name is required for album folder routing")
            route_artist = album_artist or (artist or "").strip()
            if not route_artist:
                raise HTTPException(status_code=400, detail="album_artist (or artist) is required for album routing")
            safe_artist = sanitize_filename(route_artist)
            safe_album = sanitize_filename(album_name)
            if not safe_artist or not safe_album:
                raise HTTPException(status_code=400, detail="album_artist and album_name need to be more than dots and whitespace")
            override_path = get_albums_dir(user_id=user_id) / safe_artist / safe_album
            # Belt and braces: whatever the names did to it, the folder must still
            # resolve to somewhere inside this user's music root.
            music_root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id)).resolve()
            try:
                override_path.resolve().relative_to(music_root)
            except (ValueError, OSError):
                raise HTTPException(status_code=400, detail="Album folder falls outside the music library")
            override_dir = str(override_path)
            # album_name is the folder picked in "Add to album...", which may be
            # "Album (2004)". The year belongs on the folder, not in the ALBUM tag:
            # take the name from the sidecar, or drop a Lidarr-style year without one.
            try:
                info = json.loads((Path(override_dir) / ".albuminfo").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                info = {}
            album_name = (info.get("album") or "").strip() or re.sub(r"\s\(\d{4}\)$", "", album_name)

        if repair_context:
            override_dir = repair_context["override_dir"]
            album_release_mbid = repair_context["release_mbid"]
            album_artist = repair_context["album_artist"]
            album_name = repair_context["album_name"]
            album_track_title = repair_context["track_title"]
            album_track_number = repair_context["track_number"]
            album_track_total = repair_context["track_total"]

        valid_search_token = _validated_search_token(body.search_token, user_id=user_id)
        # Only a server-issued search token turns this client-supplied value into
        # manual-result evidence. API callers without a preceding search cannot
        # accidentally make an automated download use the manual bypass/gate.
        selected_duration_secs = (
            float(body.selected_duration_secs)
            if valid_search_token and body.selected_duration_secs
            else None
        )

        if body.download_type == "playlist":
            conn.execute(
                """INSERT INTO jobs
                   (id, video_id, title, status, download_type, playlist_name, source, convert_audio, source_url, search_token, selected_duration_secs, user_id,
                    override_dir, album_release_mbid, album_name, album_track_title, album_track_number, album_track_total)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    job_id, body.video_id, title, "queued", "playlist", title, "youtube", int(body.convert_audio), source_url, valid_search_token, None, user_id,
                    None, None, None, None, None, None,
                )
            )
        else:
            conn.execute(
                """INSERT INTO jobs
                   (id, video_id, title, artist, status, download_type, source, slskd_username, slskd_filename, slskd_size, convert_audio, source_url, search_token, selected_duration_secs, user_id,
                    override_dir, album_release_mbid, album_name, album_track_title, album_track_number, album_track_total)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    job_id, body.video_id, title, artist or "", "queued", "single", source,
                    body.slskd_username, body.slskd_filename, body.slskd_size, int(body.convert_audio), source_url, valid_search_token, selected_duration_secs, user_id,
                    override_dir, album_release_mbid, album_name, album_track_title, album_track_number, album_track_total,
                )
            )
            if body.playlist_name:
                # The manual Search route routes the file correctly via
                # playlist_name/use_playlists_dir, but until now never linked
                # the job to its watched_playlist_tracks row, leaving that to
                # _mark_watched_track_downloaded's after-the-fact artist/title
                # healing once the download finished. Link it here instead, so
                # Retry, Replace and the M3U rebuild can all find this job by
                # job_id from the moment it's queued rather than waiting for
                # the download to finish and heal itself. A playlist_name with
                # no matching watched row (a one-off manual playlist) simply
                # matches nothing here, which is fine.
                track_hash = hash_track(artist or "", title)
                conn.execute(
                    """UPDATE watched_playlist_tracks
                       SET job_id = ?, downloaded_at = NULL
                       WHERE track_hash = ?
                         AND playlist_id IN (
                             SELECT id FROM watched_playlists WHERE user_id IS ? AND name = ?
                         )""",
                    (job_id, track_hash, user_id, body.playlist_name),
                )
        if repair_context:
            conn.execute("UPDATE jobs SET album_context = ? WHERE id = ?", (json.dumps(repair_context), job_id))
        conn.commit()

    # The jobs row has no disc columns, so a track that knows its disc keeps the
    # context the worker would have built, with the disc added, as its album_context.
    if override_dir and not repair_context and (album_disc_number or album_disc_total):
        album_context = _get_job_album_context(job_id)
        if album_context:
            album_context.update(disc_number=album_disc_number, disc_total=album_disc_total)
            with db_conn() as conn:
                conn.execute("UPDATE jobs SET album_context = ? WHERE id = ?", (json.dumps(album_context), job_id))
                conn.commit()

    acquisition_target_id = None
    acquisition_cycle = None
    selected_candidate = None
    if body.download_type != "playlist":
        acquisition_target_id = ensure_acquisition_target(
            owner_type="manual",
            owner_key=job_id,
            mode="manual",
            artist=artist or "",
            title=title,
            user_id=user_id,
            allowed_sources={source},
            priority_source=source,
            convert_audio=body.convert_audio,
            destination={
                "playlist_name": body.playlist_name,
                "use_playlists_dir": bool(body.use_playlists_dir),
                "override_dir": override_dir,
                "album_release_mbid": album_release_mbid,
            },
        )
        acquisition_cycle = begin_acquisition_cycle(acquisition_target_id)
        attach_job_to_acquisition(job_id, acquisition_target_id, acquisition_cycle)
        selected_candidate = {
            "video_id": body.video_id,
            "title": title,
            "artist": artist or "",
            "channel": artist or "",
            "source": source,
            "source_url": source_url,
            "slskd_username": body.slskd_username,
            "slskd_filename": body.slskd_filename,
            "slskd_size": body.slskd_size,
        }

    # If this is an album-routed single track, register a lock so any retry
    # can skip dupe check without relying on the transient skip_dupe_check flag.
    if override_dir and album_track_title:
        _route_artist = album_artist or (artist or "").strip()
        _lock_context = repair_context or {
            "release_mbid": album_release_mbid, "track_title": album_track_title,
            "track_number": album_track_number, "disc_number": album_disc_number,
        }
        upsert_album_track_lock(
            album_release_mbid, album_name or "", _route_artist,
            album_lock_title(_lock_context, album_track_title), job_id,
        )

    # Queue the download based on source
    if body.download_type == "playlist":
        spawn_daemon_thread(process_playlist_download, job_id, body.video_id, title, body.convert_audio, True,
                            user_id=user_id)
    else:
        spawn_daemon_thread(
            process_acquisition_cycle,
            job_id,
            selected_candidate,
            artist or "",
            title,
            body.convert_audio,
            target_id=acquisition_target_id,
            cycle=acquisition_cycle,
            automatic=False,
            allowed_sources={source},
            priority_source=source,
            playlist_name=body.playlist_name,
            use_playlists_dir=body.use_playlists_dir,
            user_id=user_id,
            override_dir=override_dir,
            skip_dupe_check=bool(override_dir),
        )

    return {"job_id": job_id, "status": "queued"}
