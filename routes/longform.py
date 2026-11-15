"""
MusicGrabber - Long-form splitting routes

Detecting, splitting and following a long YouTube video cut into tracks.
"""

import sqlite3

from fastapi import APIRouter, HTTPException, Request

from core.db import db_conn
from core.models import LongformDetectRequest, LongformSplitRequest
from ingest.longform_split import (
    detect_longform_candidate, validate_segments, create_longform_split, cancel_longform_split,
)
from routes.common import _user_scope
from toolkit.ytdlp import canonical_youtube_video_url


router = APIRouter()


def _video_url(url: str) -> str:
    canonical = canonical_youtube_video_url(url)
    if not canonical:
        raise HTTPException(status_code=400, detail="Long-form splitting needs a single YouTube video link")
    return canonical


@router.post("/api/longform/detect")
def longform_detect(body: LongformDetectRequest, request: Request):
    """Probe a single YouTube video for long-form split eligibility. No download."""
    user_id = request.state.user_id
    return detect_longform_candidate(_video_url(body.url), user_id=user_id)


@router.post("/api/longform/split")
def longform_split(body: LongformSplitRequest, request: Request):
    """Confirm a split: download the video once, then cut/tag each segment."""
    user_id = request.state.user_id
    segments = [s.model_dump() for s in body.segments]
    error = validate_segments(segments)
    if error:
        raise HTTPException(status_code=400, detail=error)
    split_id = create_longform_split(
        _video_url(body.url), body.video_title.strip(), body.album_artist.strip(), segments, user_id=user_id,
    )
    return {"split_id": split_id, "total_segments": len(segments), "status": "pending"}


@router.get("/api/longform/{split_id}/status")
def longform_status(split_id: str, http_request: Request):
    """Poll a long-form split's progress."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        scope_frag, scope_params = _user_scope(user_id, is_admin)
        split_row = conn.execute(
            f"SELECT * FROM longform_splits WHERE id = ? AND {scope_frag}",
            (split_id, *scope_params),
        ).fetchone()
        if not split_row:
            raise HTTPException(status_code=404, detail="Split not found")
        segments = conn.execute(
            "SELECT segment_index, title, artist, status, error, final_path FROM longform_split_segments "
            "WHERE split_id = ? ORDER BY segment_index",
            (split_id,),
        ).fetchall()

    split_row = dict(split_row)
    complete = split_row["status"] in ("completed", "completed_with_errors", "failed", "cancelled")
    return {
        "split_id": split_id,
        "status": split_row["status"],
        "video_title": split_row["video_title"],
        "total_segments": split_row["total_segments"],
        "completed_segments": split_row["completed_segments"],
        "failed_segments": split_row["failed_segments"],
        "error": split_row["error"],
        "segments": [dict(s) for s in segments],
        "complete": complete,
    }


@router.post("/api/longform/{split_id}/cancel")
def longform_cancel(split_id: str, http_request: Request):
    """Ask an in-progress split to stop before its next segment."""
    user_id = http_request.state.user_id
    is_admin = http_request.state.is_admin
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        scope_frag, scope_params = _user_scope(user_id, is_admin)
        split_row = conn.execute(
            f"SELECT id FROM longform_splits WHERE id = ? AND {scope_frag}",
            (split_id, *scope_params),
        ).fetchone()
    if not split_row:
        raise HTTPException(status_code=404, detail="Split not found")
    cancelled = cancel_longform_split(split_id)
    return {"split_id": split_id, "cancelled": cancelled}
