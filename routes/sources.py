"""
MusicGrabber - Source routes

Which sources exist and whether they are healthy, a manual re-check, and a
source's own download diagnostic.
"""

from fastapi import APIRouter, HTTPException, Request

from core.utils import spawn_daemon_thread
from downloads.checks import verify_downloaded_audio
from library import library_mount
from routes.basic import _static_cache_bust
from search import servicecheck
from search.engine import get_available_sources
import sources


router = APIRouter()


@router.post("/api/sources/{source_id}/diagnostic")
def run_source_diagnostic(source_id: str, http_request: Request):
    """Run a source's full download diagnostic and report it step by step.

    Deliberately end-to-end (Monochrome's searches, resolves through every leg,
    downloads a real track to a temp file, probes the bytes, then bins the lot).
    Slow, but the only way to answer "does this actually work here?" honestly.

    Tests the SAVED settings, not whatever is currently typed into the form, so
    save before testing.
    """
    if not http_request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    registered = sources.get(source_id)
    if registered is None or registered.diagnostic is None:
        raise HTTPException(status_code=404, detail=f"No download diagnostic for {source_id}")
    return registered.diagnostic(verify_downloaded_audio)


@router.get("/api/sources")
def list_sources():
    """Return available search sources for the frontend source selector."""
    return {"sources": get_available_sources()}


@router.get("/api/sources/health")
def sources_health(http_request: Request):
    """Per-source health snapshot; parked sources carry their cooldown reason.

    Also carries the static build token. Every open tab polls this, so it is how
    a tab left open across a redeploy finds out it is running yesterday's scripts,
    and how every tab hears that the music library has gone missing (`library`,
    null while it is fine; where it was mounted from is for admins' eyes)."""
    return {
        "sources": servicecheck.health_snapshot(),
        "build": _static_cache_bust(),
        "library": library_mount.status(with_source=http_request.state.is_admin),
    }


@router.post("/api/sources/health/recheck")
def recheck_sources_health(http_request: Request):
    """Ask every source for a fresh verdict without holding the HTTP request open."""
    if not http_request.state.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    spawn_daemon_thread(servicecheck.check_all_sources, True)
    return {"status": "checking"}


def _parked_enabled_sources() -> list[dict]:
    """Switched-on sources currently parked as unhealthy, so the UI can explain the gaps."""
    return [
        u for u in servicecheck.unavailable_sources()
        if (registered := sources.get(u["id"])) is not None and registered.enabled()
    ]
