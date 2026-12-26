"""
MusicGrabber - Source routes

Which sources exist and whether they are healthy, a manual re-check, and a
source's own download diagnostic.
"""

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from core.utils import spawn_daemon_thread
from downloads.checks import verify_downloaded_audio
from library import library_mount
from routes.basic import _static_cache_bust
from search import servicecheck
from search.engine import get_available_sources
import sources
from routes.common import _require_admin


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
    _require_admin(http_request)
    registered = sources.get(source_id)
    if registered is None or registered.diagnostic is None:
        raise HTTPException(status_code=404, detail=f"No download diagnostic for {source_id}")
    return registered.diagnostic(verify_downloaded_audio)


def _verification_of(source_id: str):
    registered = sources.get(source_id)
    if registered is None or registered.verification is None:
        raise HTTPException(status_code=404, detail=f"{source_id} has no verification to do by hand")
    return registered.verification


@router.get("/api/sources/{source_id}/verification")
def verification_status(source_id: str, http_request: Request):
    """Whether the source holds a verified session, and until when."""
    _require_admin(http_request)
    return _verification_of(source_id).status()


@router.post("/api/sources/{source_id}/verification/start")
def start_verification(source_id: str, http_request: Request):
    """A challenge for a person to answer in their own browser: its link."""
    _require_admin(http_request)
    verification = _verification_of(source_id)
    try:
        return verification.start()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not start a verification: {exc}") from None


class VerificationAnswer(BaseModel):
    grant: str = Field(max_length=4096)


@router.post("/api/sources/{source_id}/verification/finish")
def finish_verification(source_id: str, answer: VerificationAnswer, http_request: Request):
    """What the challenge page gave the person, exchanged for a session."""
    _require_admin(http_request)
    verification = _verification_of(source_id)
    try:
        return verification.finish(answer.grant)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"The verification was not accepted: {exc}") from None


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
    null while it is fine; where it was mounted from is for admins' eyes).
    `verification` lists sources waiting for an admin to verify by hand; only
    admins can, so only admins are told."""
    is_admin = http_request.state.is_admin
    return {
        "sources": servicecheck.health_snapshot(),
        "build": _static_cache_bust(),
        "library": library_mount.status(with_source=is_admin),
        "verification": sources.waiting_for_a_person() if is_admin else [],
    }


@router.post("/api/sources/health/recheck")
def recheck_sources_health(http_request: Request):
    """Ask every source for a fresh verdict without holding the HTTP request open."""
    _require_admin(http_request)
    spawn_daemon_thread(servicecheck.check_all_sources, True)
    return {"status": "checking"}


def _parked_enabled_sources() -> list[dict]:
    """Switched-on sources currently parked as unhealthy, so the UI can explain the gaps."""
    return [
        u for u in servicecheck.unavailable_sources()
        if (registered := sources.get(u["id"])) is not None and registered.enabled()
    ]
