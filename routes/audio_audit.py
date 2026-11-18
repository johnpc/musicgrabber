"""
MusicGrabber - Audio audit routes

The provenance report over the whole library, its CSV/JSON export, and the
button that starts a library health scan (which is what builds the report).
"""

import csv
import io
import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from library.lossless_check import LABELS as LOSSLESS_CHECK_LABELS, status as lossless_check_status
from library.audio_provenance import get_audit_export, get_audit_files, get_audit_status
from library.health import music_root, start_health_scan
from routes.common import _forbid_peons


router = APIRouter()


def _audio_audit_filters(
    classification: str = "",
    container: str = "",
    codec: str = "",
    source: str = "",
    effective_quality: str = "",
    lossless_only: str = "",
    lossless_check: str = "",
) -> dict:
    if lossless_check and lossless_check not in (*LOSSLESS_CHECK_LABELS, "unchecked"):
        raise HTTPException(status_code=400, detail="Unknown lossless_check verdict")
    if lossless_only not in ("", "stored", "recorded"):
        raise HTTPException(
            status_code=400,
            detail="lossless_only must be 'stored' or 'recorded'",
        )
    return {
        "classification": classification,
        "container": container,
        "codec": codec,
        "source": source,
        "effective_quality": effective_quality,
        "lossless_only": lossless_only,
        "lossless_check": lossless_check,
    }


@router.get("/api/audio-audit")
def audio_audit_status(http_request: Request):
    """The current report, plus any health scan in progress."""
    _forbid_peons(http_request)
    status = get_audit_status(http_request.state.user_id)
    status["lossless_check"] = lossless_check_status(music_root(http_request.state.user_id))
    return status


@router.post("/api/audio-audit/scans")
def start_audio_audit(http_request: Request):
    """Start a library health scan: index refresh, upgrade candidates, empty
    files, and a fresh report. Progress shows up in GET /api/audio-audit."""
    _forbid_peons(http_request)
    return start_health_scan(http_request.state.user_id)


@router.get("/api/audio-audit/files")
def audio_audit_files(
    http_request: Request,
    page: int = 1,
    per_page: int = 25,
    classification: str = "",
    container: str = "",
    codec: str = "",
    source: str = "",
    effective_quality: str = "",
    lossless_only: str = "",
    lossless_check: str = "",
):
    """Paginated evidence rows from the last complete audit snapshot."""
    _forbid_peons(http_request)
    filters = _audio_audit_filters(
        classification,
        container,
        codec,
        source,
        effective_quality,
        lossless_only,
        lossless_check,
    )
    return get_audit_files(
        http_request.state.user_id,
        filters=filters,
        page=page,
        per_page=per_page,
    )


@router.get("/api/audio-audit/export")
def export_audio_audit(
    http_request: Request,
    format: str = "csv",
    classification: str = "",
    container: str = "",
    codec: str = "",
    source: str = "",
    effective_quality: str = "",
    lossless_only: str = "",
    lossless_check: str = "",
):
    """Download the filtered report as CSV or JSON."""
    _forbid_peons(http_request)
    export_format = format.strip().lower()
    if export_format not in ("csv", "json"):
        raise HTTPException(status_code=400, detail="format must be 'csv' or 'json'")
    filters = _audio_audit_filters(
        classification,
        container,
        codec,
        source,
        effective_quality,
        lossless_only,
        lossless_check,
    )
    report = get_audit_export(http_request.state.user_id, filters)
    scan = report["metadata"].get("scan") or {}
    scan_id = scan.get("id") or "no-snapshot"
    headers = {
        "Content-Disposition": (
            f'attachment; filename="musicgrabber-audio-audit-{scan_id}.{export_format}"'
        )
    }

    if export_format == "json":
        body = json.dumps(report, ensure_ascii=False, indent=2, default=str)
        return StreamingResponse(
            iter([body]),
            media_type="application/json; charset=utf-8",
            headers=headers,
        )

    output = io.StringIO()
    fieldnames = [
        "criteria_version",
        "read_only_notice",
        "scan_id",
        "scan_completed_at",
        "path",
        "artist",
        "title",
        "classification",
        "classification_label",
        "stored_quality",
        "effective_quality",
        "container",
        "codec",
        "bitrate_kbps",
        "source",
        "source_quality",
        "source_codec",
        "source_bitrate_kbps",
        "evidence",
        "caveats",
        "read_error",
        "lossless_check",
        "lossless_check_label",
        "lossless_check_detail",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for item in report["files"]:
        writer.writerow({
            "criteria_version": report["metadata"]["criteria_version"],
            "read_only_notice": report["metadata"]["read_only_notice"],
            "scan_id": scan_id,
            "scan_completed_at": scan.get("completed_at"),
            "path": item.get("path"),
            "artist": item.get("artist"),
            "title": item.get("title"),
            "classification": item.get("classification"),
            "classification_label": item.get("classification_label"),
            "stored_quality": item.get("stored_quality"),
            "effective_quality": item.get("effective_quality"),
            "container": item.get("container"),
            "codec": item.get("codec"),
            "bitrate_kbps": item.get("bitrate_kbps"),
            "source": item.get("source"),
            "source_quality": item.get("source_quality"),
            "source_codec": item.get("source_codec"),
            "source_bitrate_kbps": item.get("source_bitrate_kbps"),
            "evidence": json.dumps(item.get("evidence") or [], ensure_ascii=False),
            "caveats": json.dumps(item.get("caveats") or [], ensure_ascii=False),
            "read_error": item.get("read_error"),
            "lossless_check": item.get("lossless_check"),
            "lossless_check_label": item.get("lossless_check_label"),
            "lossless_check_detail": item.get("lossless_check_detail"),
        })
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )
