"""
MusicGrabber - Trash routes

The bin: listing, previewing, restoring and emptying it.
"""

import os
import sqlite3
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from core.db import db_conn
from core.settings import get_albums_dir
from downloads.m3u import _refresh_album_m3u_if_present
from routes.common import _AUDIO_MIME_TYPES, _user_scope


router = APIRouter()


@router.get("/api/trash")
def list_trash(http_request: Request):
    """List all files sitting in the trash bin."""
    from core.settings import get_trash_dir
    user_id = http_request.state.user_id
    trash_dir = get_trash_dir(user_id=user_id)
    if not trash_dir.exists():
        return {"files": [], "total_size": 0}

    files = []
    total_size = 0
    walk_errors = []

    def _on_walk_error(err):
        walk_errors.append(str(err))
        print(f"[trash] Failed to read {getattr(err, 'filename', trash_dir)}: {err}")

    for dirpath, _dirnames, filenames in os.walk(trash_dir, onerror=_on_walk_error):
        for fname in filenames:
            fp = Path(dirpath) / fname
            if fp.suffix.lower() == ".lrc":
                continue
            try:
                rel = fp.relative_to(trash_dir)
                stat = fp.stat()
                size = stat.st_size
                total_size += size
                files.append({
                    "path": str(rel),
                    "name": fp.stem,
                    "ext": fp.suffix,
                    "size": size,
                    "modified": stat.st_mtime,
                })
            except OSError as e:
                print(f"[trash] Failed to inspect {fp}: {e}")
                continue

    if walk_errors and not files:
        raise HTTPException(status_code=500, detail="Trash exists but could not be read")

    # Sort newest first so the most recently trashed files appear at the top
    files.sort(key=lambda f: f["modified"], reverse=True)
    return {"files": files, "total_size": total_size}


@router.get("/api/trash/stream")
def stream_trash_file(http_request: Request, path: str = ""):
    """Stream a trashed audio file for in-browser playback. Have a listen before you decide."""
    from core.settings import get_trash_dir
    user_id = http_request.state.user_id
    if not path:
        raise HTTPException(status_code=400, detail="No path specified")

    trash_dir = get_trash_dir(user_id=user_id)
    trash_path = trash_dir / path

    try:
        trash_path.resolve().relative_to(trash_dir.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path")

    if not trash_path.exists():
        raise HTTPException(status_code=404, detail="File not found in trash")

    mime = _AUDIO_MIME_TYPES.get(trash_path.suffix.lower(), "audio/mpeg")
    return FileResponse(path=str(trash_path), media_type=mime)


def _complete_restored_failed_job(
    restored: Path, user_id: str | None, is_admin: bool, artist: str, title: str
) -> str | None:
    """Mark the one failed Queue job represented by a restored audio file complete.

    Newer rejected downloads keep their intended final path, which is an exact
    match after Restore. Older rows did not record that path, so they get a
    conservative artist/title fallback only when it identifies one job.
    """
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        scope_frag, scope_params = _user_scope(user_id, is_admin)
        rows = conn.execute(
            f"""SELECT id FROM jobs
                WHERE status = 'failed' AND final_path = ? AND {scope_frag}""",
            (str(restored), *scope_params),
        ).fetchall()
        if not rows and artist and title:
            rows = conn.execute(
                f"""SELECT id FROM jobs
                    WHERE status = 'failed'
                      AND (final_path IS NULL OR final_path = '')
                      AND artist = ? COLLATE NOCASE
                      AND title = ? COLLATE NOCASE
                      AND {scope_frag}
                    LIMIT 2""",
                (artist, title, *scope_params),
            ).fetchall()
        if len(rows) != 1:
            return None
        job_id = rows[0]["id"]
        conn.execute(
            """UPDATE jobs
               SET status = 'completed', error = NULL, final_path = ?,
                   file_deleted = 0, progress_stage = NULL, completed_at = datetime('now')
               WHERE id = ?""",
            (str(restored), job_id),
        )
        conn.commit()
    return job_id


@router.post("/api/trash/restore")
def restore_trash_file(http_request: Request, path: str = ""):
    """Restore a specific file from the trash to its original library location."""
    from core.utils import restore_from_trash, trash_restore_target
    from core.settings import get_trash_dir
    user_id = http_request.state.user_id
    if not path:
        raise HTTPException(status_code=400, detail="No path specified")

    trash_dir = get_trash_dir(user_id=user_id)
    trash_path = trash_dir / path

    # Safety: make sure the resolved path is actually inside the trash dir
    try:
        trash_path.resolve().relative_to(trash_dir.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path")

    if not trash_path.exists():
        raise HTTPException(status_code=404, detail="File not found in trash")

    # Never overwrite. Bin a track, download it again, restore the old one: the
    # new copy is the one in the library and it stays there.
    try:
        occupied = trash_restore_target(trash_path, user_id=user_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path")
    if occupied.exists() or occupied.is_symlink():
        raise HTTPException(
            status_code=409,
            detail=f"Not restored: {occupied.name} already exists in your library. "
                   "Delete or rename that one first if you want the binned copy back.",
        )

    restored = restore_from_trash(trash_path, user_id=user_id)
    if not restored:
        raise HTTPException(status_code=500, detail="Failed to restore file")

    # A restored rejected download is a deliberate acceptance of that version.
    # Keep the Queue and watched-track state honest instead of leaving a red failed
    # card behind for a file the user has explicitly put back in their library.
    restored_job_id = None
    restored_artist = restored_title = ""
    try:
        from metadata.tags import read_artist_title
        restored_artist, restored_title = read_artist_title(restored)
        restored_job_id = _complete_restored_failed_job(
            restored, user_id, False, restored_artist, restored_title
        )
        if restored_job_id:
            # Choosing this copy settles any name mismatch logged against it.
            with db_conn() as conn:
                conn.execute("DELETE FROM watched_match_mismatches WHERE job_id = ?", (restored_job_id,))
                conn.commit()
            from downloads.watched import (
                _mark_watched_track_downloaded, _mark_watched_artist_track_downloaded,
            )
            _mark_watched_track_downloaded(restored_job_id, resolved_path=restored, skip_mismatch=True)
            _mark_watched_artist_track_downloaded(restored_job_id, resolved_path=restored)
    except Exception as e:
        # The restore itself already succeeded. A queue-reconciliation hiccup must
        # not pretend otherwise or trap the file in the bin.
        print(f"Restore Queue reconciliation failed for {restored}: {e}")

    # Re-stamp the playlist COMMENT tag: a restore just moves the file back, so a
    # track that was wrongly binned would otherwise come back untagged until the
    # next manual playlist refresh. Read the artist/title off the file and let the
    # shared helper (a no-op when the setting's off) put the playlist names back.
    try:
        from downloads.m3u import _tag_track_comment
        if restored_artist and restored_title:
            _tag_track_comment(restored, restored_artist, restored_title)
    except Exception as e:
        print(f"Restore COMMENT re-tag failed for {restored}: {e}")

    # Abandoning an album repair must put the old copy back into its M3Us too.
    try:
        album_relative = restored.parent.resolve().relative_to(get_albums_dir(user_id=user_id).resolve())
    except ValueError:
        album_relative = None
    if album_relative is not None and len(album_relative.parts) == 2:
        with db_conn() as conn:
            conn.execute("UPDATE jobs SET file_deleted = 0 WHERE final_path = ? AND user_id IS ?", (str(restored), user_id))
            conn.commit()
        _refresh_album_m3u_if_present(str(restored.parent))

    return {"restored": str(restored.name), "path": str(restored), "job_id": restored_job_id}


@router.delete("/api/trash")
def empty_trash(http_request: Request):
    """Permanently delete everything in your own trash bin. No coming back from this one.

    Bins are per-account now, so this empties the caller's, not the whole house's.
    No admin gate: that made sense when the bin was one shared heap, but a bin
    you cannot empty is a bin with a lock on the lid. Same trust model as
    /api/trash/file, which has always let you bin your own one at a time.
    """
    from core.settings import get_trash_dir
    import shutil
    user_id = http_request.state.user_id
    trash_dir = get_trash_dir(user_id=user_id)
    if not trash_dir.exists():
        return {"deleted": 0}

    count = sum(1 for _ in trash_dir.rglob("*") if _.is_file())
    shutil.rmtree(trash_dir, ignore_errors=True)
    return {"deleted": count}


@router.delete("/api/trash/file")
def delete_trash_file(http_request: Request, path: str = ""):
    """Permanently delete a single file from the trash. Truly gone this time."""
    from core.settings import get_trash_dir
    from core.utils import prune_empty_parents
    user_id = http_request.state.user_id
    if not path:
        raise HTTPException(status_code=400, detail="No path specified")

    trash_dir = get_trash_dir(user_id=user_id)
    trash_path = trash_dir / path

    try:
        trash_path.resolve().relative_to(trash_dir.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path")

    if not trash_path.exists():
        raise HTTPException(status_code=404, detail="File not found in trash")

    try:
        trash_path.unlink()
        # Also remove the lyrics sidecar if present
        lrc = trash_path.with_suffix(".lrc")
        if lrc.exists():
            lrc.unlink()
        # Clean up empty directories
        prune_empty_parents(trash_path.parent, trash_dir)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete: {e}")

    return {"deleted": trash_path.name}
