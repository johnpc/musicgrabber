"""
MusicGrabber - Audio audit routes

The read-only provenance audit over the whole library, and its CSV/JSON export.
"""

import csv
import io
import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from library.audio_provenance import (
    get_audit_export, get_audit_files, get_audit_status, start_audit_scan,
)
from routes.common import _is_peon


router = APIRouter()


def _audio_audit_filters(
    classification: str = "",
    container: str = "",
    codec: str = "",
    source: str = "",
    effective_quality: str = "",
    lossless_only: str = "",
) -> dict:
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
    }


@router.get("/api/audio-audit")
def audio_audit_status(http_request: Request):
    """Current trusted snapshot plus any in-progress read-only scan."""
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    return get_audit_status(http_request.state.user_id)


@router.post("/api/audio-audit/scans")
def start_audio_audit(http_request: Request):
    """Start a full-library provenance scan without changing any audio files."""
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    return start_audit_scan(http_request.state.user_id)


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
):
    """Paginated evidence rows from the last complete audit snapshot."""
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
    filters = _audio_audit_filters(
        classification,
        container,
        codec,
        source,
        effective_quality,
        lossless_only,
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
):
    """Download the filtered snapshot as an explicitly dry-run CSV or JSON report."""
    if _is_peon(http_request):
        raise HTTPException(status_code=403, detail="Not available for this account")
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
        "sample_rate_hz",
        "bits_per_sample",
        "source",
        "source_quality",
        "source_codec",
        "source_bitrate_kbps",
        "evidence",
        "caveats",
        "read_error",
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
            "sample_rate_hz": item.get("sample_rate_hz"),
            "bits_per_sample": item.get("bits_per_sample"),
            "source": item.get("source"),
            "source_quality": item.get("source_quality"),
            "source_codec": item.get("source_codec"),
            "source_bitrate_kbps": item.get("source_bitrate_kbps"),
            "evidence": json.dumps(item.get("evidence") or [], ensure_ascii=False),
            "caveats": json.dumps(item.get("caveats") or [], ensure_ascii=False),
            "read_error": item.get("read_error"),
        })
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )
