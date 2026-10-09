"""
MusicGrabber - Blacklist routes

Reporting a bad result so it never comes back, and managing the list.
"""

import sqlite3

from fastapi import APIRouter, HTTPException, Request

from core.db import db_conn
from core.models import BlacklistRequest
from search.engine import clear_automated_search_cache


router = APIRouter()


@router.post("/api/blacklist")
def add_blacklist_entry(request: BlacklistRequest, http_request: Request):
    """Report a bad track and/or block an uploader."""
    if not http_request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    if not request.video_id and not request.uploader:
        raise HTTPException(status_code=400, detail="Need at least a video_id or uploader to blacklist")

    entries_created = []

    with db_conn() as conn:
        # Blacklist the specific video
        if request.video_id:
            # Upsert  -  if the same video_id is already blacklisted, update the reason
            existing = conn.execute(
                "SELECT id FROM blacklist WHERE video_id = ?", (request.video_id,)
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE blacklist SET reason = ?, note = ?, job_id = COALESCE(?, job_id) WHERE id = ?",
                    (request.reason, request.note, request.job_id, existing[0])
                )
                entries_created.append({"type": "video", "id": existing[0], "updated": True})
            else:
                cursor = conn.execute(
                    "INSERT INTO blacklist (video_id, source, reason, note, job_id) VALUES (?, ?, ?, ?, ?)",
                    (request.video_id, request.source, request.reason, request.note, request.job_id)
                )
                entries_created.append({"type": "video", "id": cursor.lastrowid})

        # Optionally blacklist the uploader too
        if request.block_uploader and request.uploader:
            uploader_lower = request.uploader.lower()
            existing = conn.execute(
                "SELECT id FROM blacklist WHERE lower(uploader) = ? AND source = ? AND (video_id IS NULL OR video_id = '')",
                (uploader_lower, request.source)
            ).fetchone()
            if not existing:
                cursor = conn.execute(
                    "INSERT INTO blacklist (uploader, source, reason, note, job_id) VALUES (?, ?, ?, ?, ?)",
                    (request.uploader, request.source, request.reason, request.note, request.job_id)
                )
                entries_created.append({"type": "uploader", "id": cursor.lastrowid})

        conn.commit()

    clear_automated_search_cache()
    return {"entries": entries_created}


@router.get("/api/blacklist")
def list_blacklist(http_request: Request, limit: int = 100, offset: int = 0):
    """List all blacklist entries for the management UI."""
    if not http_request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM blacklist ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (limit, offset)
        ).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM blacklist").fetchone()[0]

    return {
        "entries": [dict(r) for r in rows],
        "total": total
    }


@router.delete("/api/blacklist/{entry_id}")
def remove_blacklist_entry(entry_id: int, http_request: Request):
    """Remove a blacklist entry by ID."""
    if not http_request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    with db_conn() as conn:
        cursor = conn.execute("DELETE FROM blacklist WHERE id = ?", (entry_id,))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Blacklist entry not found")
        conn.commit()

    clear_automated_search_cache()
    return {"deleted": entry_id}
