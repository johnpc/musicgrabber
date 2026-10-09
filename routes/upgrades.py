"""
MusicGrabber - Upgrade routes

Files below the quality you asked for: the candidate list, searching for and
performing upgrades, and the quarantine the originals wait in.
"""

from fastapi import APIRouter, HTTPException, Request

from core.settings import get_setting_bool
from core.utils import spawn_daemon_thread
from library.upgrades import (
    run_scan_all, get_candidates_page, search_candidate, dismiss_candidate, perform_upgrade,
    perform_upgrade_all, get_upgrade_all_progress, mark_upgrade_all_starting, list_quarantine,
    restore_from_quarantine, delete_quarantine_entry, delete_orphaned_quarantine_file,
)
from routes.common import _is_peon


router = APIRouter()


@router.get("/api/upgrades/candidates")
def list_upgrade_candidates(http_request: Request, page: int = 1, per_page: int = 10):
    """Paginated list of library files sitting below target quality (Watched Upgrades).

    Read-only: each row carries any cached search result, but searching is triggered
    per-row by the client (see /search below). Hidden from peons.
    """
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    if not get_setting_bool("enable_track_upgrades", False):
        return {"enabled": False, "items": [], "total": 0, "page": 1, "pages": 0}
    data = get_candidates_page(http_request.state.user_id, page=page, per_page=per_page)
    data["enabled"] = True
    return data


@router.post("/api/upgrades/candidates/{candidate_id}/search")
def search_upgrade_candidate(candidate_id: int, http_request: Request, force: bool = False):
    """Search for a better copy of one candidate (network). Client calls this per row, ~1/s."""
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    if not get_setting_bool("enable_track_upgrades", False):
        raise HTTPException(status_code=400, detail="Track upgrades are disabled")
    result = search_candidate(http_request.state.user_id, candidate_id, force=force)
    if result is None:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return result


@router.post("/api/upgrades/candidates/{candidate_id}/dismiss")
def dismiss_upgrade_candidate(candidate_id: int, http_request: Request):
    """Stop suggesting an upgrade for this file (until the file itself changes)."""
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    if not dismiss_candidate(http_request.state.user_id, candidate_id):
        raise HTTPException(status_code=404, detail="Candidate not found")
    return {"status": "ok"}


@router.post("/api/upgrades/candidates/{candidate_id}/upgrade")
def upgrade_candidate(candidate_id: int, http_request: Request, force: bool = False):
    """Download the proposed copy, verify it, and swap it in if it passes every check.

    Synchronous: it downloads and fingerprints, so it can take a little while. The old
    file goes to quarantine (manual purge), never deleted. Hidden from peons.
    force=true skips the same-recording gates (still quarantines the old file).
    """
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    if not get_setting_bool("enable_track_upgrades", False):
        raise HTTPException(status_code=400, detail="Track upgrades are disabled")
    result = perform_upgrade(http_request.state.user_id, candidate_id, force=force)
    if result.get("status") == "error" and result.get("reason") == "Candidate not found":
        raise HTTPException(status_code=404, detail="Candidate not found")
    return result


@router.post("/api/upgrades/upgrade-all")
def upgrade_all(http_request: Request):
    """Best-effort upgrade of every below-target candidate that has a proposal.

    Runs in the background (downloads take time); the UI refreshes afterwards.
    """
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    if not get_setting_bool("enable_track_upgrades", False):
        raise HTTPException(status_code=400, detail="Track upgrades are disabled")
    user_id = http_request.state.user_id
    # Mark it live here, not in the thread, so the UI's first poll can't slip
    # into the gap and conclude the run already finished.
    mark_upgrade_all_starting(user_id)
    spawn_daemon_thread(perform_upgrade_all, user_id)
    return {"status": "started"}


@router.get("/api/upgrades/upgrade-all/status")
def upgrade_all_status(http_request: Request):
    """Progress of this user's background Upgrade All run, so the UI can poll it
    and refresh the list itself instead of asking the user to hit reload."""
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    return get_upgrade_all_progress(http_request.state.user_id)


@router.post("/api/upgrades/rescan")
def rescan_upgrades(http_request: Request):
    """Kick off an immediate library scan (admin only). Cheap and network-free."""
    if not http_request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin only")
    if not get_setting_bool("enable_track_upgrades", False):
        raise HTTPException(status_code=400, detail="Track upgrades are disabled")
    return {"status": "ok", "totals": run_scan_all()}


@router.get("/api/upgrades/quarantine")
def get_quarantine(http_request: Request):
    """List files a Track Upgrade swap displaced. Admins also see files sitting
    in the quarantine folder with no tracking row (predates this feature, or
    dropped in by hand); those are delete-only since their original library
    location was never recorded.
    """
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    items = list_quarantine(http_request.state.user_id, is_admin=http_request.state.is_admin)
    return {"items": items}


@router.delete("/api/upgrades/quarantine/orphaned")
def delete_orphaned_quarantine_entry(filename: str, http_request: Request):
    """Delete a quarantine-folder file with no tracking row (admin only).

    Registered before the /{entry_id} routes below: Starlette matches path
    routes in registration order, and "orphaned" is a syntactically valid
    (if not a numeric) value for {entry_id}, so this has to come first or it's
    unreachable, shadowed by the generic route.
    """
    if not http_request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin only")
    result = delete_orphaned_quarantine_file(filename)
    if result.get("status") == "error":
        raise HTTPException(status_code=404, detail=result.get("reason") or "File not found")
    return result


@router.post("/api/upgrades/quarantine/{entry_id}/restore")
def restore_quarantine_entry(entry_id: int, http_request: Request):
    """Undo one upgrade: put the quarantined file back where it lived.

    Whatever the upgrade put there instead is itself quarantined rather than
    deleted, so this can be undone too if it turns out to be the wrong call.
    """
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    result = restore_from_quarantine(
        http_request.state.user_id, entry_id, is_admin=http_request.state.is_admin
    )
    if result.get("status") == "error" and result.get("reason") == "Quarantine entry not found":
        raise HTTPException(status_code=404, detail="Quarantine entry not found")
    return result


@router.delete("/api/upgrades/quarantine/{entry_id}")
def delete_quarantine_entry_route(entry_id: int, http_request: Request):
    """Permanently discard a quarantined file. No undo past this point."""
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    result = delete_quarantine_entry(
        http_request.state.user_id, entry_id, is_admin=http_request.state.is_admin
    )
    if result.get("status") == "error" and result.get("reason") == "Quarantine entry not found":
        raise HTTPException(status_code=404, detail="Quarantine entry not found")
    return result
