"""
MusicGrabber - Artist gate

Album imports, bulk imports and watched playlists say who a track is by before
anything is downloaded. This holds the file to that: _finish_track asks here
before it tags or files anything. The decision table is pure and lives in
metadata.artist_match; this module gathers the evidence and deals with the
consequences (Bin, mismatch log, blacklist).
"""

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from core.db import db_conn
from core.settings import get_setting, get_setting_bool
from core.utils import move_to_trash
from downloads.checks import _normalise_watched_match_text, _note_blacklist_entry, _picked_by_hand
from ingest.acquisition import acquisition_context_for_job
from metadata.artist_match import artist_match_score, effective_reject_keywords, evaluate_artist_match


@dataclass(frozen=True)
class RequestedTrack:
    """The artist and title an automatic download was asked for."""

    artist: str
    title: str | None


@dataclass(frozen=True)
class SourceClaim:
    """What the source says it served: evidence for the gate, never a tag.

    provider_artist is structured metadata (yt-dlp's ``artist``, present on
    " - Topic" uploads). uploader and title are free text.
    """

    uploader: str | None = None
    title: str | None = None
    provider_artist: str | None = None


def strict_artist_match_enabled(user_id: str | None) -> bool:
    """Whether album, bulk and watched downloads must verify the artist."""
    return get_setting_bool("strict_artist_match", True, user_id=user_id)


def automatic_reject_keywords(user_id: str | None) -> list[str]:
    """Version keywords an automatic download must refuse: the user's own list,
    or the built-in one when strict artist matching is on and they wrote none."""
    return effective_reject_keywords(
        get_setting("reject_version_keywords", "", user_id=user_id),
        strict=strict_artist_match_enabled(user_id),
    )


def requested_track(job_id: str, album: dict) -> RequestedTrack | None:
    """Who an automatic download is supposed to be by, or None for a manual pick.

    Stated on the acquisition target or, for older rows, by the album context or
    the watched-track link. A result somebody chose by hand, from Search or
    Choose version, has nothing to prove.
    """
    try:
        if _picked_by_hand(job_id):
            return None
        context = acquisition_context_for_job(job_id)
        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT user_chosen FROM jobs WHERE id = ?", (job_id,)).fetchone()
            link = conn.execute(
                "SELECT artist, title FROM watched_playlist_tracks WHERE job_id = ? LIMIT 1", (job_id,),
            ).fetchone()
    except sqlite3.OperationalError:
        # A hand-built or older jobs table: not knowing is no reason to fail a download.
        return None
    if (row and row["user_chosen"]) or (context and context.get("mode") == "manual"):
        return None

    stated = context or (dict(link) if link else {})
    artist, title = stated.get("artist"), stated.get("title")
    if album.get("track_artist"):
        # Albums know the performer per track, which beats the import-wide artist
        # for compilations and guest spots.
        artist, title = album["track_artist"], album.get("track_title") or title
    artist = (artist or "").strip()
    return RequestedTrack(artist, (title or "").strip() or None) if artist else None


def _identified_recording(
    expected_artist: str, mb_metadata: dict | None, contrary: list[dict],
) -> tuple[str | None, str | None]:
    """(artist, title) of what the audio itself was identified as, if it was.

    contrary holds the recordings of a sure fingerprint that did not match the
    request. One may still credit the right artist, so the closest one speaks.
    """
    found = mb_metadata or {}
    if found.get("metadata_source") == "acoustid_fingerprint":
        return found.get("artist"), found.get("title")
    credits = [(" & ".join(n for n in rec.get("artists") or [] if n), rec.get("title")) for rec in contrary]
    credits = [credit for credit in credits if credit[0]]
    if not credits:
        return None, None
    return max(credits, key=lambda credit: artist_match_score(expected_artist, credit[0]))


def artist_gate(
    job_id: str,
    audio_file: Path,
    wanted: RequestedTrack,
    claim: SourceClaim,
    *,
    source: str,
    result_id: str | None,
    mb_metadata: dict | None,
    acoustid_contrary: list[dict],
    duration_secs: float,
    expected_duration_secs: float | None,
    user_id: str | None,
    bin_as: Path,
) -> str | None:
    """Verify an automatic download is by the artist that was asked for.

    Returns None when the file may be kept. Otherwise it has been binned (as
    *bin_as*, so Restore returns it to its library path) and logged as a
    mismatch, a confident wrong identification has been blacklisted, and the
    reason is what this attempt fails with; the next candidate then gets a go.
    """
    recording_artist, recording_title = _identified_recording(wanted.artist, mb_metadata, acoustid_contrary)
    verdict = evaluate_artist_match(
        wanted.artist,
        expected_title=wanted.title,
        recording_artist=recording_artist,
        recording_title=recording_title,
        provider_artist=claim.provider_artist,
        uploader=claim.uploader,
        video_title=claim.title,
        actual_duration_secs=duration_secs,
        expected_duration_secs=expected_duration_secs,
        strict=strict_artist_match_enabled(user_id),
    )
    print(
        f"Artist check for {wanted.artist} - {wanted.title or '?'} [{source}:{result_id or '-'}]: "
        f"{verdict.decision} ({verdict.reason}); " + "; ".join(verdict.evidence)
    )
    if verdict.accepted:
        return None

    _log_mismatch(
        job_id, wanted,
        recording_artist or claim.provider_artist or claim.uploader or "",
        recording_title or claim.title or "",
    )
    if verdict.rejected and result_id:
        _note_blacklist_entry(
            source=source, reason="wrong_artist", note=verdict.reason,
            job_id=job_id, video_id=result_id, uploader=claim.uploader,
        )
    move_to_trash(audio_file, user_id=user_id, as_path=bin_as)
    headline = "Artist mismatch" if verdict.rejected else "Artist unverified"
    return f"{headline}: {verdict.reason}. The file is in the Bin; restore it to keep it."


def _log_mismatch(job_id: str, wanted: RequestedTrack, actual_artist: str, actual_title: str) -> None:
    from downloads.watched import log_match_mismatch
    with db_conn() as conn:
        link = conn.execute(
            "SELECT playlist_id FROM watched_playlist_tracks WHERE job_id = ? LIMIT 1", (job_id,),
        ).fetchone()
    normalise = _normalise_watched_match_text
    log_match_mismatch(
        job_id=job_id,
        playlist_id=link[0] if link else None,
        expected_artist=wanted.artist,
        expected_title=wanted.title or "",
        actual_artist=actual_artist,
        actual_title=actual_title,
        exp_normalised=f"{normalise(wanted.artist)} - {normalise(wanted.title or '')}",
        got_normalised=f"{normalise(actual_artist)} - {normalise(actual_title)}",
    )
