"""Persistent automatic-acquisition policy and attempt ledger.

Queue jobs are individual pieces of work. Watched tracks outlive those jobs, so
their acquisition target and source-attempt history live here instead of being
folded into whichever Queue row happens to be newest.
"""

from __future__ import annotations

import json
import hashlib
import sqlite3
import uuid
from sqlite3 import Connection

import sources
from core.constants import (
    FALLBACK_MATCH_CONFIDENCE_FLOOR,
    PLAYLIST_LENGTH_PLAUSIBLE_RATIO,
    PLAYLIST_LENGTH_PLAUSIBLE_SECS,
)
from core.db import db_conn
from core.settings import get_setting
from core.utils import version_named
from metadata.artist_match import channel_trust, unwanted_version_keyword
from toolkit.matching import compute_match_confidence, volume_clash, words_only
from toolkit.scoring import (
    lyrics_preference_rank, lyrics_search_query, parse_duration_string, version_kinds, within_length,
)
from search.engine import quality_tier_of_result


_RESCUE_CANDIDATE_FIELDS = (
    "video_id", "title", "artist", "channel", "duration", "thumbnail",
    "source", "source_url", "quality", "quality_tier", "relevance_score",
    "score_breakdown", "slskd_username", "slskd_filename", "slskd_size",
    "size", "album", "year", "bitrate", "size_bytes", "match_confidence",
    "explicit",
)


def acquisition_candidate_summary(candidate: dict) -> dict:
    """Keep enough candidate data to explain, preview and later rescue a job."""
    summary = {
        field: candidate.get(field)
        for field in _RESCUE_CANDIDATE_FIELDS
        if candidate.get(field) is not None
    }
    summary.setdefault("video_id", "")
    summary.setdefault("title", "")
    summary.setdefault("channel", "")
    summary.setdefault("source", "youtube")
    # Preserve the historical rationale field names used by the Queue panel.
    summary["score"] = candidate.get("relevance_score", candidate.get("score"))
    summary["breakdown"] = candidate.get(
        "score_breakdown", candidate.get("breakdown", [])
    )
    return summary


def acquisition_candidate_key(candidate: dict) -> str:
    """Stable opaque identity for selecting a server-stored rescue candidate."""
    source = str(candidate.get("source") or "youtube").strip().lower()
    identity = "\x1f".join(
        str(candidate.get(field) or "").strip()
        for field in ("video_id", "source_url", "slskd_username", "slskd_filename")
    )
    return hashlib.sha256(f"{source}\x1f{identity}".encode("utf-8")).hexdigest()[:24]


def stored_rescue_candidates(conn: Connection, target_id: str) -> list[dict]:
    """Return de-duplicated candidates saved across every job for one target."""
    rows = conn.execute(
        """SELECT sd.decision_json, j.video_id, j.source, j.source_url,
                  j.slskd_username, j.slskd_filename, j.slskd_size
           FROM search_decisions sd
           JOIN jobs j ON j.id = sd.job_id
           WHERE j.acquisition_target_id = ?
           ORDER BY sd.created_at DESC, sd.id DESC""",
        (target_id,),
    ).fetchall()
    candidates: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        try:
            decision = json.loads(row[0] or "{}")
        except (TypeError, ValueError):
            continue
        for raw in [decision.get("selected"), *(decision.get("runners_up") or [])]:
            if not isinstance(raw, dict):
                continue
            candidate = dict(raw)
            if (
                str(candidate.get("video_id") or "") == str(row[1] or "")
                and str(candidate.get("source") or "youtube").lower()
                == str(row[2] or "youtube").lower()
            ):
                candidate.setdefault("source_url", row[3])
                candidate.setdefault("slskd_username", row[4])
                candidate.setdefault("slskd_filename", row[5])
                candidate.setdefault("slskd_size", row[6])
            if "relevance_score" not in candidate and candidate.get("score") is not None:
                candidate["relevance_score"] = candidate["score"]
            if "score_breakdown" not in candidate and candidate.get("breakdown") is not None:
                candidate["score_breakdown"] = candidate["breakdown"]
            key = acquisition_candidate_key(candidate)
            if key in seen:
                continue
            candidate["candidate_key"] = key
            candidates.append(candidate)
            seen.add(key)
    return candidates


def normalise_allowed_sources(value: str | list[str] | set[str] | None) -> str:
    """Return the stable comma-separated representation stored in the ledger."""
    if value is None:
        return "all"
    if isinstance(value, str):
        raw = value.split(",")
    else:
        raw = value
    sources = sorted({str(source).strip().lower() for source in raw if str(source).strip()})
    if not sources or "all" in sources:
        return "all"
    return ",".join(sources)


def parse_allowed_sources(value: str | None) -> set[str] | None:
    normalised = normalise_allowed_sources(value)
    if normalised == "all":
        return None
    return sources.with_routes(normalised.split(","))


def ensure_acquisition_target(
    *,
    owner_type: str,
    owner_key: str,
    mode: str,
    artist: str,
    title: str,
    user_id: str | None,
    allowed_sources: str | list[str] | set[str] | None = None,
    priority_source: str | None = None,
    convert_audio: bool = False,
    isrc: str | None = None,
    destination: dict | None = None,
    conn: Connection | None = None,
) -> str:
    """Create or refresh the durable identity for one requested recording."""
    target_id = str(uuid.uuid4())
    allowed = normalise_allowed_sources(allowed_sources)
    priority = (priority_source or "").strip().lower() or None
    destination_json = json.dumps(destination or {}, sort_keys=True)

    def _write(db: Connection) -> str:
        db.execute(
            """INSERT INTO acquisition_targets
               (id, user_id, owner_type, owner_key, mode, artist, title, isrc,
                allowed_sources, priority_source, convert_audio, destination_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(owner_type, owner_key) DO UPDATE SET
                   user_id = excluded.user_id,
                   mode = excluded.mode,
                   artist = excluded.artist,
                   title = excluded.title,
                   isrc = COALESCE(excluded.isrc, acquisition_targets.isrc),
                   allowed_sources = excluded.allowed_sources,
                   priority_source = excluded.priority_source,
                   convert_audio = excluded.convert_audio,
                   destination_json = excluded.destination_json,
                   updated_at = datetime('now')""",
            (
                target_id, user_id, owner_type, owner_key, mode, artist or "",
                title or "", (isrc or "").strip() or None, allowed, priority,
                int(bool(convert_audio)), destination_json,
            ),
        )
        row = db.execute(
            "SELECT id FROM acquisition_targets WHERE owner_type = ? AND owner_key = ?",
            (owner_type, owner_key),
        ).fetchone()
        return row[0]

    if conn is not None:
        return _write(conn)
    with db_conn() as db:
        result = _write(db)
        db.commit()
        return result


def begin_acquisition_cycle(target_id: str, conn=None) -> int:
    """Open the next bounded source pass for a target.

    One statement, not read-then-write: two threads retrying the same target at
    the same moment used to read the same cycle_count and both claim to be
    cycle 3, which quietly doubles the source budget the cycle limit exists to
    enforce. UPDATE ... RETURNING increments and reports back atomically, so the
    two callers get 3 and 4 like grown-ups.

    Pass `conn` to enlist in a caller's open transaction, so admitting a rescue
    and claiming its cycle number happen as one indivisible act.
    """
    def _write(db):
        row = db.execute(
            """UPDATE acquisition_targets
               SET cycle_count = COALESCE(cycle_count, 0) + 1,
                   status = 'processing',
                   updated_at = datetime('now'),
                   completed_at = NULL
               WHERE id = ?
               RETURNING cycle_count""",
            (target_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"Unknown acquisition target: {target_id}")
        return int(row[0])

    if conn is not None:
        return _write(conn)
    with db_conn() as db:
        cycle = _write(db)
        db.commit()
        return cycle


def attach_job_to_acquisition(job_id: str, target_id: str, cycle: int) -> None:
    with db_conn() as conn:
        conn.execute(
            "UPDATE jobs SET acquisition_target_id = ?, acquisition_cycle = ? WHERE id = ?",
            (target_id, cycle, job_id),
        )
        conn.commit()


def start_acquisition_attempt(
    target_id: str,
    cycle: int,
    job_id: str | None,
    candidate: dict,
) -> int:
    """Append one candidate attempt and return its ledger row ID."""
    source = (candidate.get("source") or "youtube").strip().lower()
    candidate_id = str(candidate.get("video_id") or "").strip() or None
    candidate_artist = (
        candidate.get("artist") or candidate.get("channel") or candidate.get("uploader") or ""
    )
    with db_conn() as conn:
        row = conn.execute(
            """SELECT COALESCE(MAX(sequence), 0) + 1
               FROM acquisition_attempts
               WHERE target_id = ? AND cycle_number = ?""",
            (target_id, cycle),
        ).fetchone()
        sequence = int(row[0] or 1)
        cursor = conn.execute(
            """INSERT INTO acquisition_attempts
               (target_id, cycle_number, job_id, sequence, source, candidate_id,
                candidate_title, candidate_artist, candidate_quality, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'attempting')""",
            (
                target_id, cycle, job_id, sequence, source, candidate_id,
                candidate.get("title") or "", candidate_artist,
                candidate.get("quality") or None,
            ),
        )
        conn.execute(
            """UPDATE acquisition_targets
               SET attempt_count = attempt_count + 1,
                   last_attempt_at = datetime('now'), status = 'processing',
                   updated_at = datetime('now')
               WHERE id = ?""",
            (target_id,),
        )
        conn.commit()
        return int(cursor.lastrowid)


def finish_acquisition_attempt(attempt_id: int, status: str, error: str | None = None) -> None:
    """Close one attempt and update the target's current summary."""
    clean_error = (error or "").strip()[:1000] or None
    with db_conn() as conn:
        row = conn.execute(
            "SELECT target_id FROM acquisition_attempts WHERE id = ?",
            (attempt_id,),
        ).fetchone()
        if not row:
            return
        target_id = row[0]
        conn.execute(
            """UPDATE acquisition_attempts
               SET status = ?, error = ?, completed_at = datetime('now')
               WHERE id = ?""",
            (status, clean_error, attempt_id),
        )
        target_status = "completed" if status == "completed" else "failed"
        conn.execute(
            """UPDATE acquisition_targets
               SET status = ?, last_error = ?, updated_at = datetime('now'),
                   completed_at = CASE WHEN ? = 'completed' THEN datetime('now') ELSE completed_at END
               WHERE id = ?""",
            (target_status, clean_error, target_status, target_id),
        )
        conn.commit()


def finish_acquisition_cycle(target_id: str, status: str, error: str | None = None) -> None:
    clean_error = (error or "").strip()[:1000] or None
    with db_conn() as conn:
        conn.execute(
            """UPDATE acquisition_targets
               SET status = ?, last_error = ?, updated_at = datetime('now'),
                   completed_at = CASE WHEN ? = 'completed' THEN datetime('now') ELSE completed_at END
               WHERE id = ?""",
            (status, clean_error, status, target_id),
        )
        conn.commit()


def acquisition_context_for_job(job_id: str) -> dict | None:
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT at.*, j.acquisition_cycle
               FROM jobs j
               JOIN acquisition_targets at ON at.id = j.acquisition_target_id
               WHERE j.id = ?""",
            (job_id,),
        ).fetchone()
    return dict(row) if row else None


def plausible_length(candidate: dict, expected_seconds: float | None) -> bool:
    """False only when both lengths are known and the candidate is clearly not it.

    A result that does not say how long it is gets the benefit of the doubt;
    the post-download check still measures the file itself.
    """
    if not expected_seconds or expected_seconds <= 0:
        return True
    secs = parse_duration_string(candidate.get("duration"))
    if not secs:
        return True
    return within_length(
        secs, expected_seconds, PLAYLIST_LENGTH_PLAUSIBLE_SECS, PLAYLIST_LENGTH_PLAUSIBLE_RATIO,
    )


def automatic_candidate_sort_key(
    candidate: dict,
    priority_source: str | None = None,
    expected_seconds: float | None = None,
    lyrics_preference: str = "none",
) -> tuple:
    """Order plausible lengths, preferred lyrics ratings, and then audio quality.

    Inside a quality tier, the artist's own channel (a matching " - Topic" upload,
    then VEVO/official) comes before a stranger's re-upload of the same song.

    With the playlist's own length known, a candidate clearly the wrong length
    sorts after every plausible one whatever its quality: a lossless live
    version is still the wrong song for a playlist that saved the studio cut.
    """
    source = (candidate.get("source") or "youtube").strip().lower()
    tier = int(candidate.get("quality_tier") or quality_tier_of_result(candidate) or 0)
    registered = sources.get(source)
    # Each source says where its undeclared results rank (unknown_quality_rank).
    quality_rank = tier * 100 if tier else (registered.unknown_quality_rank if registered else 0)
    # A route counts as the source it is a road into: preferring Zarz prefers
    # its Amazon road too.
    chip = (registered.route_of or source) if registered else source
    preferred = int(bool(priority_source) and chip == priority_source.strip().lower())
    return (
        int(plausible_length(candidate, expected_seconds)),
        lyrics_preference_rank(candidate, lyrics_preference),
        quality_rank,
        preferred,
        int(candidate.get("_acquisition_channel_trust") or 0),
        float(candidate.get("_acquisition_confidence") or 0),
        float(candidate.get("relevance_score") or 0),
    )


def _not_the_version(expected_title: str, candidate: dict) -> bool:
    """Whether the title asked for is a version (acoustic, a remix, an early take) and
    nothing about the candidate says it is that one. Nobody is watching an automatic
    pick, so no song beats the wrong one filed under the right name. The album
    counts: a plain title on "Live at Wembley" is live."""
    asked = version_named(expected_title)
    offered = f"{candidate.get('title') or ''} {candidate.get('album') or ''}"
    offered_words = set(words_only(offered.casefold()).split())
    remixer = asked - {"remix", "remixed", "rmx", "dub"}
    if remixer and remixer != asked:
        return not remixer & offered_words  # Somebody's remix has to be theirs
    return bool(asked) and not (asked & offered_words or version_kinds(expected_title) & version_kinds(offered))


def rank_automatic_candidates(
    candidates: list[dict],
    expected_artist: str,
    expected_title: str,
    priority_source: str | None = None,
    expected_seconds: float | None = None,
    *,
    lyrics_preference: str | None = None,
    reject_keywords: list[str] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Gate identity first, then order eligible candidates by rating and quality.

    The preferred source only breaks ties inside a quality tier. It cannot make
    a lossy candidate jump ahead of an allowed, confident lossless result.
    expected_seconds, a playlist's own length for the track, demotes candidates
    clearly the wrong length below the rest; they stay as a last resort.
    reject_keywords drops any candidate whose title carries one as a version
    annotation the requested title does not.
    """
    eligible: list[dict] = []
    rejected: list[dict] = []
    query = f"{expected_artist} - {expected_title}".strip(" -")
    if lyrics_preference is None:
        lyrics_preference = get_setting("lyrics_preference", "none")
    query, lyrics_preference = lyrics_search_query(query, lyrics_preference)
    for original in candidates:
        candidate = dict(original)
        # Quality and duration must never rescue a different volume, even
        # on a fallback source or with the confidence floor turned down.
        if volume_clash(expected_title, candidate.get("title") or ""):
            candidate["_acquisition_confidence"] = 0.0
            candidate["_acquisition_match_breakdown"] = ["volume_mismatch"]
            rejected.append(candidate)
            continue
        if _not_the_version(expected_title, candidate):
            candidate["_acquisition_confidence"] = 0.0
            candidate["_acquisition_match_breakdown"] = ["version_mismatch"]
            rejected.append(candidate)
            continue
        keyword = unwanted_version_keyword(candidate.get("title"), expected_title, reject_keywords or [])
        if keyword:
            candidate["_acquisition_confidence"] = 0.0
            candidate["_acquisition_match_breakdown"] = [f"reject_keyword={keyword!r}"]
            rejected.append(candidate)
            continue
        confidence, breakdown = compute_match_confidence(
            expected_artist,
            expected_title,
            candidate.get("title") or "",
            candidate_artist=(
                candidate.get("artist") or candidate.get("channel") or candidate.get("uploader")
            ),
            query=query,
        )
        candidate["_acquisition_confidence"] = confidence
        candidate["_acquisition_match_breakdown"] = breakdown
        candidate["_acquisition_channel_trust"] = channel_trust(
            expected_artist, candidate.get("channel") or candidate.get("uploader")
        )
        if confidence < FALLBACK_MATCH_CONFIDENCE_FLOOR:
            rejected.append(candidate)
        else:
            eligible.append(candidate)
    eligible.sort(
        key=lambda result: automatic_candidate_sort_key(result, priority_source, expected_seconds, lyrics_preference),
        reverse=True,
    )
    return eligible, rejected
