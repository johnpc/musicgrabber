"""Safe request details for Zarz logs and download errors."""

import httpx

from core.constants import ZARZ_API_URL

VERIFICATION_CODES = frozenset({
    "SESSION_EXPIRED", "SESSION_REVOKED", "INVALID_SESSION", "SESSION_INVALID",
    "SESSION_NOT_FOUND", "VERIFICATION_REQUIRED", "VERIFY_REQUIRED",
})
MISSING_TRACK_CODES = frozenset({"TRACK_NOT_FOUND", "TRACK_UNAVAILABLE", "TRACK_NOT_AVAILABLE"})
_REPORTABLE_CODES = VERIFICATION_CODES | MISSING_TRACK_CODES | {
    "PROVIDER_UNAVAILABLE", "INVALID_CODEC",
}


class TrackUnavailable(RuntimeError):
    """The gateway rejected this release permanently."""


def permanently_missing(status, data, code):
    """The track itself is gone, rather than the service having a bad day.

    The gateway often says so with a bare 404 and {"error": "Upstream request
    failed"}: no code at all. A 404 whose code we do not know is something else.
    """
    if data.get("retryable", False) is not False:
        return False
    if status in (400, 404, 410, 422) and code in MISSING_TRACK_CODES:
        return True
    return status == 404 and bool(data.get("error")) and not data.get("code")


def gateway_stage(path):
    if path == "/tickets":
        return "Zarz download ticket"
    if path.startswith("/dl/"):
        return "Zarz stream lookup"
    return "Zarz verification"


def gateway_detail(path, status, code=""):
    detail = f"/v2{path}, HTTP {status}"
    if code in _REPORTABLE_CODES:
        detail += f", {code}"
    return detail


def transport_failure(stage, error):
    """HTTP exceptions can contain signed URLs, so use only their safe fields."""
    if isinstance(error, httpx.HTTPStatusError):
        return RuntimeError(f"{stage} failed (HTTP {error.response.status_code})")
    if isinstance(error, httpx.TimeoutException):
        return RuntimeError(f"{stage} timed out")
    return RuntimeError(f"{stage} failed ({type(error).__name__})")


def gateway_request(send, path, **kwargs):
    try:
        return send(ZARZ_API_URL + path, **kwargs)
    except httpx.HTTPError as error:
        raise transport_failure(gateway_stage(path), error) from None
