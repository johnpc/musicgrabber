"""Conservative audio provenance reporting.

The report describes what can be observed and what MusicGrabber previously
recorded.  It does not attempt the rather more theatrical trick of proving that
a lossless-looking file has never met a lossy encoder.

It used to open every file in the library itself, on four threads, behind a
gate that paused it whenever someone wanted the NAS for anything else. The
library index had already read all of those files and written the answers
down, so the health scan (`library.health`) now hands this module the index's
rows and it classifies those: the same verdicts, in seconds rather than hours.
This module owns the verdicts, the run records, and the report; the health
scan owns the walking.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from pathlib import Path, PurePosixPath

from library.audio_probe import _container_for_path
from core.db import db_conn


# 2: built from the library index, and empty files have a class of their own.
CRITERIA_VERSION = "2"
REPORT_WRITE_BATCH = 500
READ_ONLY_NOTICE = (
    "Report only: no audio files were renamed, retagged, replaced, or otherwise "
    "improved by vigorous staring. The scan's one change is moving the odd empty "
    "(0 byte) file to the bin, and each one it moved is listed under Empty file."
)

CLASSIFICATIONS = {
    "known_lossy_transcode": "Known lossy transcode",
    "native_lossy": "Native lossy acquisition",
    "lossy_derivative": "Lossy derivative of recorded lossless",
    "recorded_lossless": "Recorded lossless acquisition",
    "historical_unknown": "Historical or unknown provenance",
    "unreadable": "Unreadable audio file",
    "empty": "Empty file (0 bytes)",
}

LOSSLESS_CODECS = {
    "aiff",
    "alac",
    "ape",
    "flac",
    "pcm",
    "tak",
    "wav",
    "wave",
    "wavpack",
}
LOSSY_CODECS = {
    "aac",
    "ac3",
    "eac3",
    "mp3",
    "mp4a",
    "opus",
    "vorbis",
    "wma",
    # Written by the lossless check for a transcode whose codec it could not name,
    # and for one it could narrow only to Vorbis or AAC.
    "lossy",
    "vorbis/aac",
}
LOSSY_PROVIDERS = {
    "freemp3cloud",
    "jiosaavn",
    "mp3phoenix",
    "soundcloud",
    "youtube",
    "zvu4no",
}

_CODEC_ALIASES = {
    "m4a": "aac",
    "mp4a": "aac",
    "ogg": "vorbis",
    "oga": "vorbis",
    # Normalising strips the slash; this puts it back.
    "vorbisaac": "vorbis/aac",
    "wave": "wav",
    "wv": "wavpack",
}
_scan_lock = threading.Lock()
_active_users: set[str] = set()


def _norm_user(user_id: str | None) -> str:
    return user_id or ""


def _normalise_codec(value: str | None) -> str | None:
    if not value:
        return None
    codec = re.sub(r"[^a-z0-9]+", "", value.strip().lower())
    if codec.startswith("pcm"):
        return "pcm"
    return _CODEC_ALIASES.get(codec, codec) or None


def _quality_kind(codec: str | None) -> str:
    if codec in LOSSLESS_CODECS:
        return "lossless"
    if codec in LOSSY_CODECS:
        return "lossy"
    return "unknown"


def _numbers(value: str | None) -> list[int]:
    return [int(number) for number in re.findall(r"\d+", value or "")]


def _bitrate_bucket(kbps: int) -> tuple[str, int | None]:
    if not kbps:
        return "lossy_unknown", None
    if kbps >= 300:
        return "lossy_320", 4
    if kbps >= 240:
        return "lossy_256", 3
    if kbps >= 170:
        return "lossy_192", 2
    return "lossy_128", 1


def _recorded_origin(info: dict) -> tuple[str | None, int, list[dict]]:
    """Return recorded/inferred origin codec, bitrate, and supporting evidence."""
    evidence: list[dict] = []
    structured_codec = _normalise_codec(info.get("source_codec"))
    structured_bitrate = int(info.get("source_bitrate_kbps") or 0)
    if structured_codec:
        evidence.append({
            "kind": "recorded_metadata",
            "field": "SOURCE_CODEC",
            "label": "Recorded acquisition codec",
            "value": structured_codec.upper(),
            "meaning": "MusicGrabber recorded this codec at acquisition time.",
        })
        if structured_bitrate:
            evidence.append({
                "kind": "recorded_metadata",
                "field": "SOURCE_BITRATE",
                "label": "Recorded acquisition bitrate",
                "value": f"{structured_bitrate} kbps",
                "meaning": "This is recorded provenance, not a fresh measurement.",
            })
        return structured_codec, structured_bitrate, evidence

    source_quality = (info.get("source_quality") or "").strip()
    from_match = re.search(r"\bfrom\s+([a-z0-9]+)", source_quality, re.I)
    if from_match:
        codec = _normalise_codec(from_match.group(1))
        from_part = re.split(r"\bfrom\b", source_quality, maxsplit=1, flags=re.I)[-1]
        bitrate = max(_numbers(from_part), default=0)
        evidence.append({
            "kind": "legacy_metadata",
            "field": "SOURCE_QUALITY",
            "label": "Legacy recorded acquisition quality",
            "value": source_quality,
            "meaning": "The older human-readable tag records a conversion origin.",
        })
        return codec, bitrate, evidence

    # Older MusicGrabber files often carry only SOURCE + SOURCE_QUALITY.  A
    # leading codec can still be used as recorded evidence, but only when the
    # SOURCE marker confirms this is one of ours.
    source = (info.get("source") or "").strip()
    leading = re.match(r"^\s*([a-z0-9]+)", source_quality, re.I)
    if source and leading:
        codec = _normalise_codec(leading.group(1))
        if codec in LOSSLESS_CODECS | LOSSY_CODECS:
            bitrate = max(_numbers(source_quality), default=0)
            evidence.append({
                "kind": "legacy_metadata",
                "field": "SOURCE_QUALITY",
                "label": "Legacy recorded acquisition quality",
                "value": source_quality,
                "meaning": "A MusicGrabber source marker accompanies this older quality tag.",
            })
            return codec, bitrate, evidence

    upper_quality = source_quality.upper()
    if source and ("LOSSLESS" in upper_quality or "HI_RES" in upper_quality):
        evidence.append({
            "kind": "legacy_metadata",
            "field": "SOURCE_QUALITY",
            "label": "Legacy recorded acquisition quality",
            "value": source_quality,
            "meaning": "The provider result was recorded as lossless; this is not forensic proof.",
        })
        return "flac", 0, evidence

    provider = source.lower()
    if provider in LOSSY_PROVIDERS:
        evidence.append({
            "kind": "provider_record",
            "field": "SOURCE",
            "label": "Recorded acquisition service",
            "value": source,
            "meaning": "This MusicGrabber provider path supplies lossy audio.",
        })
        return "unknown_lossy", 0, evidence

    return None, 0, evidence


def classify_provenance(info: dict) -> dict:
    """Classify one successfully probed file and explain every conclusion."""
    stored_codec = _normalise_codec(info.get("codec"))
    stored_kind = _quality_kind(stored_codec)
    stored_bitrate = int(info.get("bitrate_kbps") or 0)
    origin_codec, origin_bitrate, origin_evidence = _recorded_origin(info)
    origin_kind = (
        "lossy" if origin_codec == "unknown_lossy" else _quality_kind(origin_codec)
    )

    evidence = [{
        "kind": "observed_file",
        "field": "codec",
        "label": "Stored codec",
        "value": (stored_codec or "unknown").upper(),
        "meaning": (
            "Observed from the file structure. This describes storage, not the "
            "quality of every earlier generation."
        ),
    }]
    if stored_bitrate:
        evidence.append({
            "kind": "observed_file",
            "field": "bitrate_kbps",
            "label": "Observed average bitrate",
            "value": f"{stored_bitrate} kbps",
            "meaning": "Useful for describing a lossy file, never proof of a lossless origin.",
        })
    evidence.extend(origin_evidence)

    source = (info.get("source") or "").strip()
    if source and not any(item["field"] == "SOURCE" for item in evidence):
        evidence.append({
            "kind": "recorded_metadata",
            "field": "SOURCE",
            "label": "Recorded acquisition source",
            "value": source,
            "meaning": "MusicGrabber recorded the service used to acquire this file.",
        })

    if stored_kind == "lossless" and origin_kind == "lossy":
        classification = "known_lossy_transcode"
        effective_quality, effective_tier = _bitrate_bucket(origin_bitrate)
    elif stored_kind == "lossy" and origin_kind == "lossy":
        classification = "native_lossy"
        rates = [rate for rate in (stored_bitrate, origin_bitrate) if rate]
        effective_quality, effective_tier = _bitrate_bucket(min(rates) if rates else 0)
    elif stored_kind == "lossy" and origin_kind == "lossless":
        classification = "lossy_derivative"
        effective_quality, effective_tier = _bitrate_bucket(stored_bitrate)
    elif stored_kind == "lossless" and origin_kind == "lossless":
        classification = "recorded_lossless"
        effective_quality, effective_tier = "recorded_lossless", 5
    else:
        classification = "historical_unknown"
        if stored_kind == "lossy":
            # A lossy wrapper gives an honest upper bound even when its earlier
            # history is unknown.
            effective_quality, effective_tier = _bitrate_bucket(stored_bitrate)
        else:
            effective_quality, effective_tier = "unknown", None
        evidence.append({
            "kind": "missing_evidence",
            "field": "provenance",
            "label": "Provenance gap",
            "value": "No decisive acquisition codec was recorded",
            "meaning": "The file remains unknown rather than being promoted by appearance.",
        })

    caveats = [
        (
            "Codec, container, bitrate, tags, and spectral analysis (the lossless "
            "check included) cannot prove that a file is genuinely lossless."
        )
    ]
    if classification == "recorded_lossless":
        caveats.append(
            "Recorded lossless means the acquisition metadata says lossless; it is not a forensic guarantee."
        )
    elif classification == "historical_unknown":
        caveats.append(
            "Missing or ambiguous history is deliberately left unknown."
        )

    return {
        "classification": classification,
        "classification_label": CLASSIFICATIONS[classification],
        "stored_quality": stored_kind,
        "effective_quality": effective_quality,
        "effective_tier": effective_tier,
        "origin_codec": origin_codec,
        "origin_bitrate_kbps": origin_bitrate,
        "evidence": evidence,
        "caveats": caveats,
    }


def _unreadable_result() -> dict:
    return {
        "classification": "unreadable",
        "classification_label": CLASSIFICATIONS["unreadable"],
        "stored_quality": "unknown",
        "effective_quality": "unknown",
        "effective_tier": None,
        "origin_codec": None,
        "origin_bitrate_kbps": 0,
        "evidence": [{
            "kind": "read_error",
            "field": "file",
            "label": "Inspection failed",
            "value": "Mutagen could not read this audio file",
            "meaning": "No quality or provenance conclusion was made.",
        }],
        "caveats": ["The file was not modified while inspection failed."],
    }


def _empty_result(outcome: str | None) -> dict:
    """An empty file, and what the health scan did about it."""
    evidence = [{
        "kind": "observed_file",
        "field": "file_size",
        "label": "File size",
        "value": "0 bytes",
        "meaning": "There is no audio in it to judge; usually a download or copy that never finished.",
    }]
    if outcome:
        evidence.append({
            "kind": "action",
            "field": "empty_file",
            "label": "What the scan did",
            "value": outcome,
            "meaning": "Anything moved to the bin can be restored from Manage, Bin.",
        })
    return {
        "classification": "empty",
        "classification_label": CLASSIFICATIONS["empty"],
        "stored_quality": "unknown",
        "effective_quality": "unknown",
        "effective_tier": None,
        "origin_codec": None,
        "origin_bitrate_kbps": 0,
        "evidence": evidence,
        "caveats": [],
    }


def classify_indexed(row: dict, outcome: str | None = None) -> dict:
    """Classify one library index row. `outcome` is the empty-file verdict, if any.

    The index records a file mutagen could not read as a row with no codec, so
    that is "unreadable", unless it is empty, which deserves its own name.
    """
    if not row.get("size_bytes"):
        return _empty_result(outcome)
    if not row.get("codec"):
        return _unreadable_result()
    return classify_provenance(row)


def scan_running(user_id: str | None) -> bool:
    with _scan_lock:
        return _norm_user(user_id) in _active_users


def claim_scan(user_id: str | None, music_root: str) -> str | None:
    """Record a new running scan for this user and return its id.

    None means one is already running. Whoever gets an id must hand it back
    through `release_scan`, however the scan ends.
    """
    uid = _norm_user(user_id)
    with _scan_lock:
        if uid in _active_users:
            return None
        _active_users.add(uid)

    run_id = str(uuid.uuid4())
    try:
        with db_conn() as conn:
            conn.execute(
                """
                UPDATE audio_audit_runs
                SET status='failed', error='Scan interrupted before completion',
                    completed_at=CURRENT_TIMESTAMP
                WHERE user_id=? AND status='running'
                """,
                (uid,),
            )
            conn.execute(
                """
                INSERT INTO audio_audit_runs
                    (id, user_id, music_root, criteria_version, status)
                VALUES (?, ?, ?, ?, 'running')
                """,
                (run_id, uid, music_root, CRITERIA_VERSION),
            )
            conn.commit()
    except Exception:
        release_scan(user_id)
        raise
    return run_id


def release_scan(user_id: str | None) -> None:
    with _scan_lock:
        _active_users.discard(_norm_user(user_id))


def _insert_report_row(conn, run_id: str, uid: str, row: dict, result: dict, check: dict | None = None) -> None:
    rel = row["relative_path"]
    mtime_ns = row.get("mtime_ns")
    check = check or {}
    conn.execute(
        """
        INSERT INTO audio_audit_files (
            run_id, user_id, path, filename, file_size, mtime, container, codec,
            bitrate_kbps, duration, source, source_quality, source_codec,
            source_bitrate_kbps, file_id, artist, title, stored_quality,
            effective_quality, effective_tier, classification, classification_label,
            evidence_json, caveats_json, read_error,
            lossless_check, lossless_check_label, lossless_check_detail
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                  ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            uid,
            rel,
            PurePosixPath(rel).name,
            row.get("size_bytes"),
            mtime_ns / 1e9 if mtime_ns is not None else None,
            # The probe never looked inside for this either; it is the extension.
            _container_for_path(Path(rel)),
            row.get("codec"),
            row.get("bitrate_kbps"),
            row.get("duration"),
            row.get("source"),
            row.get("source_quality"),
            result.get("origin_codec") or row.get("source_codec"),
            result.get("origin_bitrate_kbps") or row.get("source_bitrate_kbps"),
            row.get("file_id"),
            row.get("artist"),
            row.get("title"),
            result["stored_quality"],
            result["effective_quality"],
            result["effective_tier"],
            result["classification"],
            result["classification_label"],
            json.dumps(result["evidence"], ensure_ascii=False),
            json.dumps(result["caveats"], ensure_ascii=False),
            "Mutagen could not read this audio file" if result["classification"] == "unreadable" else None,
            check.get("verdict"),
            check.get("label"),
            check.get("detail"),
        ),
    )


def note_lossless_check(root: str, rel: str, verdict: str, label: str, detail: str | None) -> None:
    """Write a fresh lossless check verdict into every current report for this library.

    The check works through a big library over hours, long after the day's
    report was published, so each verdict goes straight into it rather than
    waiting a day for the next scan to pick it up.
    """
    with db_conn() as conn:
        conn.execute(
            """
            UPDATE audio_audit_files
            SET lossless_check=?, lossless_check_label=?, lossless_check_detail=?
            WHERE path=? AND run_id IN (
                SELECT id FROM audio_audit_runs WHERE is_current=1 AND music_root=?
            )
            """,
            (verdict, label, detail, rel, root),
        )
        conn.commit()


def publish_report(
    user_id: str | None,
    run_id: str,
    rows: list[dict],
    *,
    outcomes: dict[str, str] | None = None,
    excluded_paths: int = 0,
    empty_note: str | None = None,
    checks: dict[str, dict] | None = None,
) -> None:
    """Classify these index rows and publish them as the user's current report.

    The rows are written under a run that is not current yet, and only become
    the report once the last one is in, so a scan that dies half-way can never
    pass for a finished one. `outcomes` maps a relative path to what the scan
    did about that empty file. `checks` maps a relative path to its lossless
    check verdict, with its label, for the FLACs that have one.
    """
    uid = _norm_user(user_id)
    outcomes = outcomes or {}
    checks = checks or {}
    with db_conn() as conn:
        conn.execute(
            """
            UPDATE audio_audit_runs SET total_files=?, excluded_paths=?, empty_note=?
            WHERE id=? AND user_id=?
            """,
            (len(rows), excluded_paths, empty_note, run_id, uid),
        )
        conn.commit()

    no_verdict = 0
    for start in range(0, len(rows), REPORT_WRITE_BATCH):
        batch = rows[start:start + REPORT_WRITE_BATCH]
        with db_conn() as conn:
            for row in batch:
                result = classify_indexed(row, outcomes.get(row["relative_path"]))
                no_verdict += result["classification"] in ("unreadable", "empty")
                _insert_report_row(conn, run_id, uid, row, result, checks.get(row["relative_path"]))
            scanned = start + len(batch)
            conn.execute(
                """
                UPDATE audio_audit_runs
                SET scanned_files=?, classified_files=?, unreadable_files=?
                WHERE id=? AND user_id=?
                """,
                (scanned, scanned - no_verdict, no_verdict, run_id, uid),
            )
            conn.commit()

    with db_conn() as conn:
        conn.execute(
            "UPDATE audio_audit_runs SET is_current=0 WHERE user_id=?",
            (uid,),
        )
        conn.execute(
            """
            UPDATE audio_audit_runs
            SET status='completed', is_current=1,
                completed_at=CURRENT_TIMESTAMP
            WHERE id=? AND user_id=?
            """,
            (run_id, uid),
        )
        # Keep the current report plus yesterday's for diagnosis; it is not
        # exposed as a selectable report. This was two predecessors when the
        # audit only ran when asked, but a daily run is about 20 MB of rows on
        # a twenty thousand track library, and a week of those is a lot of
        # database to keep for a comparison nobody has made yet.
        old_ids = [
            row[0]
            for row in conn.execute(
                """
                SELECT id FROM audio_audit_runs
                WHERE user_id=? AND is_current=0 AND status!='running'
                ORDER BY started_at DESC LIMIT -1 OFFSET 1
                """,
                (uid,),
            ).fetchall()
        ]
        if old_ids:
            conn.executemany(
                "DELETE FROM audio_audit_runs WHERE id=? AND user_id=?",
                [(old_id, uid) for old_id in old_ids],
            )
        conn.commit()


def fail_scan(user_id: str | None, run_id: str, music_root: str, message: str) -> None:
    """Mark a run failed. The previous complete report stays current."""
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO audio_audit_runs (
                id, user_id, music_root, criteria_version, status, error,
                completed_at
            ) VALUES (?, ?, ?, ?, 'failed', ?, CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET
                status='failed', error=excluded.error,
                completed_at=CURRENT_TIMESTAMP
            """,
            (run_id, _norm_user(user_id), music_root, CRITERIA_VERSION, message),
        )
        conn.commit()


def _run_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    result = dict(row)
    total = int(result.get("total_files") or 0)
    scanned = int(result.get("scanned_files") or 0)
    result["progress_percent"] = round(scanned * 100 / total) if total else 0
    return result


def _summary_for_run(conn: sqlite3.Connection, run_id: str) -> dict:
    counts = {
        row["classification"]: row["count"]
        for row in conn.execute(
            """
            SELECT classification, COUNT(*) AS count
            FROM audio_audit_files WHERE run_id=?
            GROUP BY classification
            """,
            (run_id,),
        ).fetchall()
    }
    checks = {
        (row[0] or "unchecked"): row[1]
        for row in conn.execute(
            """
            SELECT lossless_check, COUNT(*) FROM audio_audit_files
            WHERE run_id=? AND codec='flac' GROUP BY lossless_check
            """,
            (run_id,),
        ).fetchall()
    }
    return {
        "total": sum(counts.values()),
        "counts": {
            key: int(counts.get(key, 0))
            for key in CLASSIFICATIONS
        },
        "lossless_checks": checks,
    }


def _options_for_run(conn: sqlite3.Connection, run_id: str) -> dict:
    options: dict[str, list[str]] = {}
    for field in ("container", "codec", "source", "effective_quality"):
        options[field] = [
            row[0]
            for row in conn.execute(
                f"""
                SELECT DISTINCT {field} FROM audio_audit_files
                WHERE run_id=? AND {field} IS NOT NULL AND {field}!=''
                ORDER BY {field} COLLATE NOCASE
                """,
                (run_id,),
            ).fetchall()
        ]
    return options


def get_audit_status(user_id: str | None) -> dict:
    uid = _norm_user(user_id)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        # A daemon thread cannot survive a process/container restart. Turn any
        # orphaned row into an honest failure so the UI does not remain stuck on
        # "running" with a disabled button until the heat death of the universe.
        if uid not in _active_users:
            conn.execute(
                """
                UPDATE audio_audit_runs
                SET status='failed',
                    error='Scan interrupted before completion',
                    completed_at=CURRENT_TIMESTAMP
                WHERE user_id=? AND status='running'
                """,
                (uid,),
            )
            conn.commit()
        running = conn.execute(
            """
            SELECT * FROM audio_audit_runs
            WHERE user_id=? AND status='running'
            ORDER BY started_at DESC LIMIT 1
            """,
            (uid,),
        ).fetchone()
        current = conn.execute(
            """
            SELECT * FROM audio_audit_runs
            WHERE user_id=? AND is_current=1 AND status='completed'
            ORDER BY completed_at DESC LIMIT 1
            """,
            (uid,),
        ).fetchone()
        failed = conn.execute(
            """
            SELECT * FROM audio_audit_runs
            WHERE user_id=? AND status='failed'
            ORDER BY completed_at DESC LIMIT 1
            """,
            (uid,),
        ).fetchone()
        current_dict = _run_dict(current)
        summary = _summary_for_run(conn, current["id"]) if current else None
        options = _options_for_run(conn, current["id"]) if current else {}
    return {
        "criteria_version": CRITERIA_VERSION,
        "read_only_notice": READ_ONLY_NOTICE,
        "running": _run_dict(running),
        "current": current_dict,
        "last_failed": _run_dict(failed),
        "summary": summary,
        "options": options,
    }


def _current_run_id(conn: sqlite3.Connection, uid: str) -> str | None:
    row = conn.execute(
        """
        SELECT id FROM audio_audit_runs
        WHERE user_id=? AND is_current=1 AND status='completed'
        ORDER BY completed_at DESC LIMIT 1
        """,
        (uid,),
    ).fetchone()
    return row[0] if row else None


def _filtered_where(filters: dict) -> tuple[list[str], list]:
    clauses: list[str] = []
    params: list = []
    for field in (
        "classification",
        "container",
        "codec",
        "source",
        "effective_quality",
    ):
        value = (filters.get(field) or "").strip()
        if value:
            clauses.append(f"{field}=?")
            params.append(value)
    lossless_check = (filters.get("lossless_check") or "").strip()
    if lossless_check == "unchecked":
        clauses.append("codec='flac' AND lossless_check IS NULL")
    elif lossless_check:
        clauses.append("lossless_check=?")
        params.append(lossless_check)
    lossless_only = (filters.get("lossless_only") or "").strip()
    if lossless_only == "stored":
        clauses.append("stored_quality='lossless'")
    elif lossless_only == "recorded":
        clauses.append("effective_quality='recorded_lossless'")
    return clauses, params


def _decode_file_row(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["evidence"] = json.loads(item.pop("evidence_json") or "[]")
    item["caveats"] = json.loads(item.pop("caveats_json") or "[]")
    return item


def get_audit_files(
    user_id: str | None,
    filters: dict | None = None,
    page: int = 1,
    per_page: int = 25,
) -> dict:
    uid = _norm_user(user_id)
    filters = filters or {}
    page = max(1, page)
    per_page = min(100, max(1, per_page))
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        run_id = _current_run_id(conn, uid)
        if not run_id:
            return {"items": [], "total": 0, "page": 1, "pages": 0, "run_id": None}
        clauses, params = _filtered_where(filters)
        where = " AND " + " AND ".join(clauses) if clauses else ""
        total = conn.execute(
            f"SELECT COUNT(*) FROM audio_audit_files WHERE run_id=?{where}",
            (run_id, *params),
        ).fetchone()[0]
        pages = (total + per_page - 1) // per_page
        rows = conn.execute(
            f"""
            SELECT * FROM audio_audit_files
            WHERE run_id=?{where}
            ORDER BY path COLLATE NOCASE
            LIMIT ? OFFSET ?
            """,
            (run_id, *params, per_page, (page - 1) * per_page),
        ).fetchall()
    return {
        "items": [_decode_file_row(row) for row in rows],
        "total": total,
        "page": page,
        "pages": pages,
        "run_id": run_id,
    }


def get_audit_export(user_id: str | None, filters: dict | None = None) -> dict:
    """Return a complete filtered dry-run report suitable for JSON or CSV."""
    uid = _norm_user(user_id)
    filters = filters or {}
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        run_id = _current_run_id(conn, uid)
        if not run_id:
            return {
                "metadata": {
                    "criteria_version": CRITERIA_VERSION,
                    "read_only_notice": READ_ONLY_NOTICE,
                    "filters": filters,
                },
                "files": [],
            }
        run = conn.execute(
            "SELECT * FROM audio_audit_runs WHERE id=? AND user_id=?",
            (run_id, uid),
        ).fetchone()
        clauses, params = _filtered_where(filters)
        where = " AND " + " AND ".join(clauses) if clauses else ""
        rows = conn.execute(
            f"""
            SELECT * FROM audio_audit_files
            WHERE run_id=?{where}
            ORDER BY path COLLATE NOCASE
            """,
            (run_id, *params),
        ).fetchall()
    return {
        "metadata": {
            "scan": dict(run),
            "criteria_version": CRITERIA_VERSION,
            "read_only_notice": READ_ONLY_NOTICE,
            "filters": filters,
        },
        "files": [_decode_file_row(row) for row in rows],
    }
