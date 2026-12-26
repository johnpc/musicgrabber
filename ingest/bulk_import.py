"""
MusicGrabber - Bulk Import Logic

Line cleaning, import job creation, and background worker.
"""

import json
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Optional

from core.constants import (
    BULK_IMPORT_SEARCH_ATTEMPTS,
    BULK_IMPORT_SEARCH_DELAY,
    BULK_IMPORT_SEARCH_RETRY_DELAY,
    BULK_IMPORT_SEARCH_RETRY_MAX_DELAY,
    BULK_IMPORT_LIBRARY_CHECK_WORKERS,
    TIER_LOSSLESS,
)
from core.db import db_conn, upsert_album_track_lock
from downloads import silence
from downloads.acquisition_cycle import process_acquisition_cycle
from downloads.artist_gate import automatic_reject_keywords
from downloads.finish import find_owned_copy
from downloads.jobs import insert_job, new_job_id
from downloads.m3u import _tag_track_comment, create_bulk_playlist, rebuild_watched_playlist_m3u
from downloads.naming import album_lock_title
from ingest.acquisition import (
    acquisition_candidate_summary,
    begin_acquisition_cycle,
    ensure_acquisition_target,
    finish_acquisition_cycle,
    rank_automatic_candidates,
)
from core.notifications import send_notification
import sources
from search.engine import search_all_cached, log_ranked_results, quality_tier_of_result
from core.settings import get_setting, get_setting_bool, get_setting_int
from core.utils import check_duplicate, check_near_miss, hash_track, spawn_daemon_thread
from library.library_mount import wait_for_library
from toolkit.matching import clean_artist, fold_script, normalise_string
from toolkit.scoring import positive_seconds

# Limits concurrent downloads spawned by bulk imports to avoid overwhelming
# YouTube with simultaneous requests and starving the DB connection pool.
_download_pool = None
_download_pool_size = 0
TRACKS_PER_IMPORT = 2


def _get_download_pool() -> ThreadPoolExecutor:
    """Return the download pool, recreating it if the configured size changed."""
    global _download_pool, _download_pool_size
    wanted = max(1, min(get_setting_int("max_concurrent_downloads", 3), 10))
    if _download_pool is None or wanted != _download_pool_size:
        if _download_pool is not None:
            _download_pool.shutdown(wait=False)
        _download_pool = ThreadPoolExecutor(max_workers=wanted)
        _download_pool_size = wanted
    return _download_pool


def _cancel_imports_with_conn(
    conn: sqlite3.Connection,
    *,
    import_id: str | None = None,
    watch_playlist_id: str | None = None,
) -> dict:
    """Request cancellation inside the caller's transaction."""
    if not import_id and not watch_playlist_id:
        raise ValueError("import_id or watch_playlist_id is required")
    selector = "id = ?" if import_id else "watch_playlist_id = ?"
    value = import_id or watch_playlist_id
    rows = conn.execute(
        f"""SELECT id FROM bulk_imports
            WHERE {selector}
              AND status IN ('pending', 'processing', 'cancelling')""",
        (value,),
    ).fetchall()
    import_ids = [row[0] for row in rows]
    if not import_ids:
        return {"imports": 0, "tracks": 0, "jobs": 0, "active": 0}

    placeholders = ",".join("?" * len(import_ids))
    conn.execute(
        f"""UPDATE bulk_imports
            SET cancel_requested = 1,
                status = 'cancelling',
                error = 'Cancellation requested; active downloads may finish',
                progress_at = datetime('now')
            WHERE id IN ({placeholders})""",
        import_ids,
    )

    # Work that has not started is cancelled immediately, an Unsure question
    # included: nobody need answer for an import that has been called off.
    # Queue rows remain as history; only their lifecycle state changes.
    job_cursor = conn.execute(
        f"""UPDATE jobs
            SET status = 'cancelled',
                error = 'Cancelled before download started',
                progress_stage = NULL,
                completed_at = datetime('now')
            WHERE status IN ('queued', 'unsure')
              AND id IN (
                  SELECT job_id FROM bulk_import_tracks
                  WHERE import_id IN ({placeholders}) AND job_id IS NOT NULL
              )""",
        import_ids,
    )
    track_cursor = conn.execute(
        f"""UPDATE bulk_import_tracks
            SET status = 'cancelled', error = 'Cancelled before download started'
            WHERE import_id IN ({placeholders})
              AND (
                  status IN ('pending', 'searching')
                  OR (status IN ('queued', 'unsure') AND job_id IN (
                      SELECT id FROM jobs WHERE status = 'cancelled'
                  ))
              )""",
        import_ids,
    )
    conn.execute(
        f"""UPDATE acquisition_attempts
            SET status = 'cancelled', error = 'Cancelled before download started',
                completed_at = datetime('now')
            WHERE status = 'attempting'
              AND job_id IN (
                  SELECT bit.job_id FROM bulk_import_tracks bit
                  JOIN jobs j ON j.id = bit.job_id
                  WHERE bit.import_id IN ({placeholders})
                    AND j.status = 'cancelled'
              )""",
        import_ids,
    )
    conn.execute(
        f"""UPDATE acquisition_targets
            SET status = 'cancelled', last_error = 'Cancelled before download started',
                updated_at = datetime('now')
            WHERE id IN (
                SELECT acquisition_target_id FROM bulk_import_tracks
                WHERE import_id IN ({placeholders})
                  AND status = 'cancelled'
                  AND acquisition_target_id IS NOT NULL
            )""",
        import_ids,
    )
    active = conn.execute(
        f"""SELECT COUNT(*)
            FROM bulk_import_tracks bit
            JOIN jobs j ON j.id = bit.job_id
            WHERE bit.import_id IN ({placeholders}) AND j.status = 'downloading'""",
        import_ids,
    ).fetchone()[0]
    if not active:
        conn.execute(
            f"""UPDATE bulk_imports
                SET status = 'cancelled', completed_at = datetime('now'),
                    error = 'Cancelled; completed files and Queue history retained'
                WHERE id IN ({placeholders})""",
            import_ids,
        )
    return {
        "imports": len(import_ids),
        "tracks": track_cursor.rowcount,
        "jobs": job_cursor.rowcount,
        "active": active,
    }


def request_bulk_import_cancellation(
    import_id: str | None = None,
    *,
    watch_playlist_id: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """Cancel untouched import work while allowing active files to finish."""
    if conn is not None:
        return _cancel_imports_with_conn(
            conn, import_id=import_id, watch_playlist_id=watch_playlist_id
        )
    with db_conn() as owned_conn:
        result = _cancel_imports_with_conn(
            owned_conn, import_id=import_id, watch_playlist_id=watch_playlist_id
        )
        owned_conn.commit()
        return result


def _normalise_candidate_match_text(text: str) -> str:
    """Normalise text for loose artist matching in search candidates."""
    return normalise_string(text or "")


def _candidate_mentions_expected_artist(candidate: dict, expected_artist: str) -> bool:
    """Return True when candidate title/artist/channel appears to include expected artist.

    For multi-artist credits like 'OGUZ, Nyctonian', passes if ANY of the
    comma-separated artists is mentioned. Requiring the full combined string
    rejects otherwise good results from sources that only show a primary artist.
    """
    if not expected_artist:
        return False

    # A Soulseek file called "01 - Boom Boom.flac" carries its artist in the
    # parsed "artist" field, not the title, and its "channel" is only the peer
    # sharing it, so read the one and skip the other (GitLab #116).
    channel = "" if sources.pipeline_of(candidate.get("source")) == "slskd" else candidate.get("channel", "")
    combined = " ".join(
        _normalise_candidate_match_text(text)
        for text in (candidate.get("title", ""), candidate.get("artist", ""), channel)
    ).strip()
    # Same text, Cyrillic folded to Latin, so an upload titled "Молчат Дома -
    # Фильмы" still mentions the act an import asked for as "Molchat Doma".
    combined_folded = fold_script(combined)

    # Split comma-separated multi-artist credits and check each one separately.
    # 'OGUZ, Nyctonian' becomes ['OGUZ', 'Nyctonian']; single-artist strings
    # become a one-element list, so the behaviour is identical for the common case.
    artists = [a.strip() for a in expected_artist.split(",") if a.strip()]
    for artist in artists:
        artist_norm = _normalise_candidate_match_text(artist)
        if not artist_norm:
            continue
        artist_folded = fold_script(artist_norm)
        if artist_norm in combined or artist_folded in combined_folded:
            return True
        # Fallback: all significant tokens must appear for multi-word artist names.
        tokens = [t for t in artist_folded.split() if len(t) > 1]
        if len(tokens) > 1 and all(t in combined_folded for t in tokens):
            return True

    return False


def _candidate_looks_like_cover(candidate: dict) -> bool:
    """Return True for obvious cover/tribute/karaoke style uploads."""
    combined = _normalise_candidate_match_text(
        f"{candidate.get('title', '')} {candidate.get('channel', '')}"
    )
    markers = (
        "cover",
        "tribute",
        "karaoke",
        "instrumental",
        "for piano",
        "piano version",
    )
    return any(marker in combined for marker in markers)


def _candidate_channel_matches_expected_artist(candidate: dict, expected_artist: str) -> bool:
    """Strict artist-channel match used for album-mode imports."""
    expected_norm = _normalise_candidate_match_text(expected_artist)
    if not expected_norm:
        return False

    # A Soulseek "channel" is whoever happens to be sharing the file, and
    # "xX_flacgoblin_Xx" is rarely Radiohead. The artist read out of their
    # folder path is the honest equivalent.
    if sources.pipeline_of(candidate.get("source")) == "slskd":
        channel = candidate.get("artist", "")
    else:
        channel = candidate.get("channel", "")
    channel_norm = _normalise_candidate_match_text(channel)
    if not channel_norm:
        return False

    # Compare the script-folded pair as well: MusicBrainz credits this album's
    # artist as "Молчат Дома" while the YouTube channel is "Molchat Doma -
    # Topic", and a strict gate that only knew Latin threw every candidate away
    # ("No strict artist match found") for a whole album it had just matched.
    expected_folded = fold_script(expected_norm)
    channel_folded = fold_script(channel_norm)

    if channel_norm == expected_norm or channel_folded == expected_folded:
        return True

    allowed_suffixes = {"topic", "official", "music", "records", "channel"}
    for expected_base, channel_base in (
        (expected_norm, channel_norm),
        (expected_folded, channel_folded),
    ):
        if not expected_base or not channel_base.startswith(f"{expected_base} "):
            continue
        suffix_tokens = channel_base[len(expected_base):].strip().split()
        if suffix_tokens and all(tok in allowed_suffixes for tok in suffix_tokens):
            return True

    compact_suffixes = ("vevo", "official")
    return any(
        channel_base == f"{expected_base}{suffix}"
        for expected_base, channel_base in (
            (expected_norm, channel_norm),
            (expected_folded, channel_folded),
        )
        for suffix in compact_suffixes
    )


def clean_bulk_import_line(line: str) -> str:
    """Clean a line from bulk import text

    Removes common prefixes like:
    - Numbers: "1.", "1)", "01."
    - Bullets: "•", "-", "*"
    - Comments: "#"
    - Extra whitespace and tabs
    """
    # Strip whitespace
    line = line.strip()

    # Skip comments
    if line.startswith('#'):
        return ""

    # Remove common list prefixes: "1. ", "1) ", "01. ", etc.
    line = re.sub(r'^\d+[\.\)]\s*', '', line)

    # Remove bullet points at start. "*" and "-" need a space after them, or *NSYNC loses its star.
    line = re.sub(r'^(?:•\s*|[\-\*]\s+)', '', line)

    # Remove common music symbols
    line = re.sub(r'[♫♪🎵🎶]', '', line)

    # Normalise multiple spaces/tabs to single space
    line = re.sub(r'\s+', ' ', line)

    return line.strip()


def start_bulk_import_for_tracks(
    tracks: list[tuple[str, str]],
    convert_audio: bool,
    watch_playlist_id: Optional[str] = None,
    use_playlists_dir: bool = False,
    watch_artist_id: Optional[str] = None,
    user_id: Optional[str] = None,
    preferred_sources: Optional[str] = None,
    override_dir: Optional[str] = None,
    album_release_mbid: Optional[str] = None,
    album_total_tracks: Optional[int] = None,
    album_year: Optional[str] = None,
    custom_subdir: Optional[str] = None,
    priority_source: Optional[str] = None,
    *,
    track_isrcs: Optional[list[str | None]] = None,
    original_youtube_video_ids: Optional[list[str | None]] = None,
    track_positions: Optional[list[dict | None]] = None,
    track_seconds: Optional[list[float | None]] = None,
    album_title: Optional[str] = None,
    album_artist: Optional[str] = None,
    album_release_title: Optional[str] = None,
    atmos: bool = False,
    link_import: Callable[[sqlite3.Connection, str], None] | None = None,
) -> str:
    """Create a bulk import job from a list of (artist, title) tuples.

    priority_source, when set, breaks ties inside the same quality tier. It does
    not promote a lossy source ahead of a confident allowed lossless result.

    track_isrcs, when provided, is a per-track list aligned by index with
    tracks; the matching ISRC is stored against each row so the worker can try
    a precise ISRC-first lookup before falling back to free-text search. Only
    the Albums tab passes this; every other caller leaves it None and each row
    gets a NULL isrc, behaving exactly as before.

    track_positions, likewise Albums-tab only and aligned the same way, holds
    each track's place on the release ({track_number, track_total, disc_number,
    disc_total}), so tags and filenames follow the record, not the import order,
    and its length in seconds where MusicBrainz knows it, so a downloaded
    release can be checked against it.

    track_seconds, aligned the same way, is the exact length a playlist states
    for each track. Search scores candidates against it and the finished file
    is held to it; None (or a missing entry) falls back to MusicBrainz.

    link_import can attach the import to its caller's record in the same
    transaction, before the worker can start and expose any results.
    """
    import_id = str(uuid.uuid4())[:8]

    # Normalise priority_source: empty string and "any" both mean "no preference".
    _priority = (priority_source or "").strip().lower() or None
    if _priority in ("any", "all", "none"):
        _priority = None

    with db_conn() as conn:
        conn.execute(
            """INSERT INTO bulk_imports
               (id, status, total_tracks, create_playlist, playlist_name, convert_audio,
                watch_playlist_id, use_playlists_dir, watch_artist_id, user_id, preferred_sources,
                override_dir, album_release_mbid, album_total_tracks, album_year, custom_subdir,
                priority_source, album_title, album_artist, album_release_title, atmos)
               VALUES (?, 'pending', ?, 0, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (import_id, len(tracks), int(convert_audio), watch_playlist_id,
             int(use_playlists_dir), watch_artist_id, user_id, preferred_sources or "all",
             override_dir, album_release_mbid, album_total_tracks, album_year or None,
             custom_subdir or None, _priority, album_title or None, album_artist or None,
             album_release_title or None, int(atmos))
        )

        for line_num, (artist, song) in enumerate(tracks, 1):
            # Guard the index in case track_isrcs is shorter than tracks; a
            # missing entry just means "no ISRC", same as not passing the list.
            _isrc = (
                track_isrcs[line_num - 1]
                if track_isrcs and line_num - 1 < len(track_isrcs)
                else None
            )
            _original_video_id = (
                original_youtube_video_ids[line_num - 1]
                if original_youtube_video_ids and line_num - 1 < len(original_youtube_video_ids)
                else None
            )
            _position = (
                track_positions[line_num - 1]
                if track_positions and line_num - 1 < len(track_positions)
                else None
            ) or {}
            _playlist_seconds = positive_seconds(
                track_seconds[line_num - 1]
                if track_seconds and line_num - 1 < len(track_seconds)
                else None
            )
            track_hash = hash_track(artist, song)
            if watch_playlist_id:
                owner_type = "watched_playlist"
                owner_key = f"{watch_playlist_id}:{track_hash}"
            elif watch_artist_id:
                owner_type = "watched_artist"
                owner_key = f"{watch_artist_id}:{track_hash}"
            elif override_dir:
                owner_type = "album"
                owner_key = f"{import_id}:{line_num}"
            else:
                owner_type = "bulk_import"
                owner_key = f"{import_id}:{line_num}"
            target_id = ensure_acquisition_target(
                owner_type=owner_type,
                owner_key=owner_key,
                mode="automatic",
                artist=artist,
                title=song,
                user_id=user_id,
                allowed_sources=preferred_sources or "all",
                priority_source=_priority,
                convert_audio=convert_audio,
                isrc=_isrc,
                destination={
                    "watch_playlist_id": watch_playlist_id,
                    "watch_artist_id": watch_artist_id,
                    "use_playlists_dir": bool(use_playlists_dir),
                    "custom_subdir": custom_subdir,
                    "override_dir": override_dir,
                    "album_release_mbid": album_release_mbid,
                },
                conn=conn,
            )
            conn.execute(
                """INSERT INTO bulk_import_tracks
                   (import_id, line_num, artist, song, status, isrc,
                    original_youtube_video_id, acquisition_target_id,
                    album_track_number, album_track_total, album_disc_number, album_disc_total,
                    album_track_seconds, playlist_seconds)
                   VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (import_id, line_num, artist, song, _isrc, _original_video_id, target_id,
                 _position.get("track_number"), _position.get("track_total"),
                 _position.get("disc_number"), _position.get("disc_total"),
                 _position.get("seconds"), _playlist_seconds)
            )

        if link_import is not None:
            link_import(conn, import_id)
        conn.commit()

    spawn_daemon_thread(process_bulk_import_worker, import_id)

    return import_id


def _album_title_from_folder(override_dir: str) -> str:
    """An album import's title, read back off its folder name.

    The folder is the MusicBrainz title sanitised for the filesystem, which the
    matchers shrug off, perhaps with "(1987)" on the end from the year-in-folder
    setting, or "(1987, CD)" from a Lidarr folder being reused. That has to go:
    Deezer has no album called "Faith (1987)", so Monochrome's whole-album lookup
    found nothing and every track went its own way.
    """
    return re.sub(r"\s*\((?:19|20)\d\d[^)]*\)$", "", Path(override_dir).name).strip()


def _set_import_stage(import_id: str, stage: str | None) -> bool:
    """Say what an import is doing, for the user, and whether to carry on.

    Bumps the heartbeat too, so a Usenet download taking its time is not
    mistaken for a dead worker. Returns False once the import is cancelled.
    """
    try:
        with db_conn() as conn:
            conn.execute(
                "UPDATE bulk_imports SET stage = ?, progress_at = datetime('now') WHERE id = ?",
                (stage, import_id),
            )
            row = conn.execute(
                "SELECT cancel_requested FROM bulk_imports WHERE id = ?", (import_id,)
            ).fetchone()
            conn.commit()
    except Exception as exc:
        print(f"Bulk import {import_id}: could not record stage '{stage}': {exc}")
        return True
    return not (row and row[0])


def _album_title_of(import_id: str, override_dir: str) -> str:
    """The album's own title, as MusicBrainz has it.

    Imports since v4.5.0 carry it; older ones fall back to the folder name,
    year and all trimmed off (see _album_title_from_folder).
    """
    try:
        with db_conn() as conn:
            row = conn.execute("SELECT album_title FROM bulk_imports WHERE id = ?", (import_id,)).fetchone()
        if row and (row[0] or "").strip():
            return row[0].strip()
    except Exception as exc:
        print(f"Bulk import {import_id}: could not read the album title, using the folder name: {exc}")
    return _album_title_from_folder(override_dir)


def _album_artist_of(import_id: str) -> str:
    """The album's own artist as MusicBrainz credits it, or "" for imports
    queued before v4.5.0 kept it."""
    try:
        with db_conn() as conn:
            row = conn.execute("SELECT album_artist FROM bulk_imports WHERE id = ?", (import_id,)).fetchone()
        return (row[0] or "").strip() if row else ""
    except Exception as exc:
        print(f"Bulk import {import_id}: could not read the album artist: {exc}")
        return ""


def _other_titles_of(import_id: str, album_title: str) -> tuple[str, ...]:
    """The album's other name, if it has one: the chosen pressing's own title
    where MusicBrainz names the album's group differently. Kraftwerk's Computer
    World is filed as "Computerwelt", and most uploads say "Computer World".
    Empty for imports queued before v4.5.0 kept it."""
    try:
        with db_conn() as conn:
            row = conn.execute("SELECT album_release_title FROM bulk_imports WHERE id = ?", (import_id,)).fetchone()
    except Exception as exc:
        print(f"Bulk import {import_id}: could not read the pressing's title: {exc}")
        return ()
    other = (row[0] or "").strip() if row else ""
    if not other or normalise_string(other) == normalise_string(album_title):
        return ()
    return (other,)


def _singles_for(artist: str, song: str, allowed: list[str] | None) -> dict[str, list]:
    """Each last-resort source's singles of this track (Usenet's), looked for
    once the ordinary search has nothing worth taking: {source id: releases},
    {} when none has any. One quick search each, nothing downloaded, so a
    track nobody has costs a moment rather than a failed Queue card."""
    found = {}
    for source in sources.single_fetchers(allowed):
        releases = source.find_single(artist or "", song or "")
        if releases:
            found[source.id] = releases
    return found


def _tracks_by_others(album_artist: str, track_artists: list[str]) -> bool:
    """True when most of an album's tracks are credited to somebody other than
    the album's artist: a Various Artists compilation, or a DJ mix credited to
    the DJ. Such albums are posted under VA or their title, not the artist.

    Deliberately not MusicBrainz's "Compilation" type, which Queen's Greatest
    Hits has too, and asking an indexer for "Greatest Hits" alone is hopeless.
    """
    own = normalise_string(clean_artist(album_artist))
    if not own:
        return False
    others =sum(1 for name in track_artists if own not in normalise_string(name or ""))
    return others * 2 > len(track_artists)


def _source_album_of(override_dir: str | None) -> tuple["sources.Source", str] | None:
    """The source and album an import was queued from, when the album is the source's own.

    Written into the folder's .albuminfo when a source lists an album itself
    (JioSaavn's soundtracks), which is where the import finds it again after a
    restart. A source that is gone, or has stopped listing albums, is as good
    as no source.
    """
    if not override_dir:
        return None
    try:
        info = json.loads((Path(override_dir) / ".albuminfo").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    source = sources.get(info.get("source")) if isinstance(info, dict) else None
    album_id = str(info.get("source_album_id") or "") if isinstance(info, dict) else ""
    if not (source and source.album_picks and album_id):
        return None
    return source, album_id


def _source_album_picks(import_id: str, override_dir: str, allowed_sources: list[str] | None) -> dict[int, dict]:
    """Each track of the import pinned to the source's own copy on its album.

    Whatever it cannot pin takes the ordinary search, like any other track.
    """
    pinned = _source_album_of(override_dir)
    if not pinned:
        return {}
    source, album_id = pinned
    if (allowed_sources is not None and source.id not in allowed_sources) or not source.enabled():
        return {}
    try:
        with db_conn() as conn:
            rows = conn.execute(
                "SELECT id, song FROM bulk_import_tracks WHERE import_id = ? ORDER BY line_num",
                (import_id,),
            ).fetchall()
        found = source.album_picks(album_id, [r[1] or "" for r in rows]) or {}
    except Exception as exc:
        print(f"Bulk import {import_id}: {source.label} album could not be read: {exc}")
        return {}
    return {rows[index][0]: result for index, result in found.items()}


def _resolve_album_up_front(
    import_id: str,
    override_dir: str,
    allowed_sources: list[str] | None = None,
    atmos: bool = False,
) -> dict[int, dict]:
    """Pin an album import's tracks to a single release before the loop starts.

    Searching for each track on its own is how "Fin." off the 2023 album ends up
    being "Fin." off the 2025 one: same artist, same title, and nothing in a
    free-text query to separate them. Matching the album as a whole settles that
    once, and spares us N chances of catching a provider mid-wobble.

    A source that downloads a whole release to answer (Prowlarr's fetch_album)
    is asked first, so a Usenet copy of the album takes priority. Then every
    source that can resolve an album (its resolve_album), in registry order.
    Then one whose download can take hours (torrents, fetch_album_last), so a
    Soulseek folder that answers in seconds is not kept waiting behind a swarm.
    The first complete, lossless answer wins outright: one Usenet release, or
    one Soulseek peer's FLAC folder, the whole album as one rip. Otherwise
    lossless beats lossy and more tracks beat fewer. Monochrome's MP3 pins
    compete with other lossy answers, and its tracks then compete with normal
    search results. A Soulseek folder is whole
    or one track short, never a sampler, so an album never ends up half one
    peer's rip and half another's.

    Throughout, the import's stage says which of them is being asked, because
    until this returns no track has a Queue card to show for itself, and a
    Usenet download can take minutes.

    Returns {bulk_import_tracks.id: result} for whatever matched. Anything absent
    takes the ordinary per-track route, so a complete miss costs only the lookup.

    An Atmos import (atmos) asks only the sources that fetch whole releases, for
    the album's Dolby Atmos release; nothing else has one to give.
    """
    # A strict source selection must apply before this shortcut as well as
    # during the ordinary search.
    in_play = [
        source for source in sources.SOURCES.values()
        if (allowed_sources is None or source.id in allowed_sources) and source.enabled()
    ]
    askers = (
        [s for s in in_play if s.fetch_album and not s.fetch_album_last]
        + [s for s in in_play if s.resolve_album and not s.fetch_album and not atmos]
        + [s for s in in_play if s.fetch_album and s.fetch_album_last]
    )
    if not askers:
        return {}

    try:
        with db_conn() as conn:
            rows = conn.execute(
                "SELECT id, artist, song, album_track_seconds FROM bulk_import_tracks "
                "WHERE import_id = ? ORDER BY line_num",
                (import_id,),
            ).fetchall()
    except Exception as exc:
        print(f"Bulk import {import_id}: could not read tracks for album resolution: {exc}")
        return {}
    if not atmos:
        # Silence is made rather than matched (downloads.silence), and a release
        # should be found by its songs, not judged short for lacking 91 silences.
        rows = [r for r in rows if not silence.candidate(r[2], r[3])]
    if not rows:
        return {}

    artist = next((r[1] for r in rows if (r[1] or "").strip()), "")
    album_title = _album_title_of(import_id, override_dir)
    if not (artist and album_title):
        return {}
    # A whole release is found by the album's artist, which on a compilation is
    # not the first track's. Imports from before it was kept make do.
    album_artist = _album_artist_of(import_id) or artist
    various = _tracks_by_others(album_artist, [r[1] for r in rows])
    other_titles = _other_titles_of(import_id, album_title)

    titles = [r[2] or "" for r in rows]
    lengths = [r[3] for r in rows]

    cancelled = False

    def report(stage: str) -> bool:
        nonlocal cancelled
        cancelled = cancelled or not _set_import_stage(import_id, stage)
        return not cancelled

    best_rank = None
    resolved: dict[int, dict] = {}
    try:
        for source in askers:
            if source.fetch_album:
                # Alone means nothing else could fetch the album afterwards, so
                # it may keep trying past its usual limit.
                alone = len(in_play) == 1
                ask = partial(source.fetch_album, album_artist, lengths=lengths, alone=alone,
                              various=various, other_titles=other_titles, progress=report, atmos=atmos)
            else:
                ask = partial(source.resolve_album, album_artist, various=various, other_titles=other_titles)
                report(f"Looking for the whole album on {source.label}")
            if cancelled:
                return {}
            try:
                found = ask(album_title, titles) or {}
            except Exception as exc:
                print(f"Bulk import {import_id}: {source.label} album resolution failed: {exc}")
                continue
            if cancelled:
                return {}
            if not found:
                continue
            lossless = all(quality_tier_of_result(r) == TIER_LOSSLESS for r in found.values())
            if lossless and len(found) == len(titles):
                resolved = found
                break  # one complete lossless rip; nobody else need be asked
            rank = (lossless, len(found))
            if best_rank is None or rank > best_rank:
                best_rank, resolved = rank, found
    finally:
        _set_import_stage(import_id, None)

    return {rows[idx][0]: result for idx, result in resolved.items()}


def _unsure_note(near: dict) -> str:
    """What an Unsure job says the library has, so a human can say same or not."""
    who = " - ".join(part for part in (near.get("artist"), near.get("title")) if part)
    album = f" ({near['album']})" if near.get("album") else ""
    return f"Might already be in your library as {who or Path(near['path']).name}{album}"


def _ask_the_library_first(
    import_id: str,
    *,
    user_id: str | None,
    for_playlist: bool,
    create_playlist: bool,
    convert_audio: bool,
    watch_playlist_id: str | None,
) -> None:
    """Sort an import's tracks out before any of them is searched for (GitLab #109).

    A track the library already has is skipped on the spot, not after a search,
    a wait for a download slot and a metadata lookup to say so, and never gets a
    Queue row at all. One the library only nearly has ("Song (Live)" for "Song")
    becomes an Unsure job instead, holding the file it might be, and waits there
    for somebody to say same or different. Everything else is searched as ever.
    """
    with db_conn() as conn:
        rows = conn.execute(
            """SELECT id, artist, song, acquisition_target_id FROM bulk_import_tracks
               WHERE import_id = ? AND status = 'pending' ORDER BY line_num""",
            (import_id,),
        ).fetchall()
    if not rows:
        return

    lidarr_cache: dict = {}

    def ask(row):
        _track_id, artist, song, target_id = row
        owned = find_owned_copy(
            artist, song, user_id, for_playlist=for_playlist, lidarr_cache=lidarr_cache
        )
        # "Download it" goes through the rescue machinery, which needs the
        # track's acquisition target; a legacy row without one is just searched.
        near = None if owned or not target_id else check_near_miss(artist, song, user_id=user_id)
        return row, owned, near

    with ThreadPoolExecutor(max_workers=min(BULK_IMPORT_LIBRARY_CHECK_WORKERS, len(rows))) as pool:
        answers = list(pool.map(ask, rows))

    owned_count = unsure_count = 0
    to_tag = []
    with db_conn() as conn:
        for (track_id, artist, song, target_id), owned, near in answers:
            if owned:
                # Still pending, or a cancellation got there first and wins.
                if not conn.execute(
                    """UPDATE bulk_import_tracks
                       SET status = 'skipped', error = ?, resolved_path = ?, resolved_at = CURRENT_TIMESTAMP
                       WHERE id = ? AND status = 'pending'""",
                    (f"Already in your library: found at {owned}", str(owned), track_id),
                ).rowcount:
                    continue
                conn.execute(
                    "UPDATE bulk_imports SET searched = searched + 1, skipped = skipped + 1, progress_at = datetime('now') WHERE id = ?",
                    (import_id,),
                )
                owned_count += 1
                if watch_playlist_id:
                    real = owned if owned.is_absolute() and owned.exists() else None
                    conn.execute(
                        """UPDATE watched_playlist_tracks
                           SET downloaded_at = datetime('now'), resolved_path = COALESCE(?, resolved_path)
                           WHERE playlist_id = ? AND track_hash = ?""",
                        (str(real) if real else None, watch_playlist_id, hash_track(artist, song)),
                    )
                    if real:
                        to_tag.append((real, artist, song))
            elif near:
                job_id = new_job_id()
                if not conn.execute(
                    "UPDATE bulk_import_tracks SET status = 'unsure', job_id = ? WHERE id = ? AND status = 'pending'",
                    (job_id, track_id),
                ).rowcount:
                    continue
                # final_path is the library's file, not this job's: it is what
                # Play plays, so "is it the same?" can be answered by ear.
                insert_job(
                    conn, job_id, user_id=user_id,
                    video_id="", title=song, artist=artist, status="unsure",
                    download_type="single",
                    playlist_name=import_id if create_playlist else None, source=None,
                    convert_audio=int(convert_audio), acquisition_target_id=target_id,
                    final_path=str(near["path"]), error=_unsure_note(near),
                )
                conn.execute(
                    "UPDATE bulk_imports SET searched = searched + 1, progress_at = datetime('now') WHERE id = ?",
                    (import_id,),
                )
                if watch_playlist_id:
                    conn.execute(
                        "UPDATE watched_playlist_tracks SET job_id = ? WHERE playlist_id = ? AND track_hash = ?",
                        (job_id, watch_playlist_id, hash_track(artist, song)),
                    )
                unsure_count += 1
        conn.commit()

    if owned_count or unsure_count:
        print(
            f"Bulk import {import_id}: {owned_count} already in the library, "
            f"{unsure_count} unsure, {len(rows) - owned_count - unsure_count} to search"
        )
    for path, artist, song in to_tag:
        _tag_track_comment(path, artist, song)
    if watch_playlist_id and owned_count:
        # Nothing may ever download for this playlist, so nothing else would
        # write these tracks into its M3U.
        with db_conn() as conn:
            row = conn.execute(
                """SELECT name, use_playlists_dir, sync_mode, user_id, custom_subdir
                   FROM watched_playlists WHERE id = ? AND make_m3u = 1""",
                (watch_playlist_id,),
            ).fetchone()
        if row:
            rebuild_watched_playlist_m3u(
                watch_playlist_id, row[0],
                use_playlists_dir=bool(row[1]),
                sync_mode=row[2] or "append",
                user_id=row[3],
                custom_subdir=row[4] or None,
            )


def process_bulk_import_worker(import_id: str):
    """Background worker processing up to two import tracks concurrently.

    Searches all available sources in parallel
    via search_all() and picks the best result by relevance score.
    """
    # Nothing is asked of a missing library, or searched for on its behalf, until
    # it is back. A cancellation while waiting is picked up just below.
    wait_for_library(lambda stage: _set_import_stage(import_id, stage))

    # Load import details
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute("SELECT * FROM bulk_imports WHERE id = ?", (import_id,))
        import_row = cursor.fetchone()
        if not import_row:
            return
        if bool(import_row["cancel_requested"]):
            conn.execute(
                """UPDATE bulk_imports
                   SET status = 'cancelled', completed_at = datetime('now'),
                       error = 'Cancelled; completed files and Queue history retained'
                   WHERE id = ?""",
                (import_id,),
            )
            conn.commit()
            return

        convert_audio = bool(import_row["convert_audio"])
        atmos = bool(import_row["atmos"])
        create_playlist = bool(import_row["create_playlist"])
        playlist_name = import_row["playlist_name"]
        watch_playlist_id = import_row["watch_playlist_id"]
        watch_artist_id = import_row["watch_artist_id"]
        use_playlists_dir = bool(import_row["use_playlists_dir"])
        user_id = import_row["user_id"]
        override_dir = import_row["override_dir"]  # absolute path string or None
        custom_subdir = (import_row["custom_subdir"] or "").strip() or None
        album_release_mbid = (import_row["album_release_mbid"] or "").strip() or None
        lyrics_preference = "none" if override_dir else get_setting("lyrics_preference", "none")
        _preferred_sources_raw = import_row["preferred_sources"] or "all"
        # Parse "youtube,soundcloud" into ["youtube", "soundcloud"], or None for "all"
        preferred_sources_list = (
            None if _preferred_sources_raw == "all"
            else sorted(sources.with_routes(s.strip() for s in _preferred_sources_raw.split(",") if s.strip()))
        )
        # priority_source is a same-quality tie-breaker. It never promotes a
        # lower-quality candidate ahead of an allowed confident lossless one.
        try:
            _priority_source = import_row["priority_source"]
        except (IndexError, KeyError):
            _priority_source = None  # Pre-migration row, column missing
        priority_source = (_priority_source or "").strip().lower() or None

        # For watched playlist imports, playlist_name is stored as NULL in bulk_imports.
        # Fetch the actual name from watched_playlists so folder routing works correctly.
        if (use_playlists_dir or custom_subdir) and not playlist_name and watch_playlist_id:
            row = conn.execute(
                "SELECT name FROM watched_playlists WHERE id = ?", (watch_playlist_id,)
            ).fetchone()
            if row:
                playlist_name = row["name"]

        # Start the heartbeat now, so a worker that dies before its first track
        # is judged from when it actually began rather than when it was queued.
        conn.execute(
            "UPDATE bulk_imports SET status = 'processing', progress_at = datetime('now') WHERE id = ?",
            (import_id,)
        )
        conn.commit()

    base_delay = BULK_IMPORT_SEARCH_DELAY

    # Everything that is not an album asks the library about every track before
    # it searches for any (GitLab #109). Albums compare themselves against the
    # disk before they are queued, and a watched artist only brings new singles.
    if (
        not override_dir
        and not watch_artist_id
        and get_setting_bool("skip_dupes", True, user_id=user_id)
    ):
        try:
            _ask_the_library_first(
                import_id,
                user_id=user_id,
                for_playlist=bool((use_playlists_dir or custom_subdir) and playlist_name),
                create_playlist=create_playlist,
                convert_audio=convert_audio,
                watch_playlist_id=watch_playlist_id,
            )
        except Exception as exc:
            # Each download job still asks for itself, so this costs time, not copies.
            print(f"Bulk import {import_id}: library check failed, searching every track: {exc}")

    # Albums as individual tracks: each album track asks the library first, the
    # way a single does, and one already there anywhere is skipped before it
    # costs a search. Never for Atmos, whose stereo songs are not the Atmos copy.
    album_tracks_from_library = bool(
        override_dir and not atmos and get_setting_bool("album_tracks_from_library", False)
    )

    # Album imports get one go at matching the whole release before we start
    # picking tracks off individually. Empty dict is a perfectly normal answer.
    album_picks: dict[int, dict] = {}
    if override_dir and _source_album_of(override_dir):
        # A source's own album, such as a soundtrack MusicBrainz lacks: every
        # track comes off that album, rather than wherever a search says.
        album_picks = _source_album_picks(import_id, override_dir, preferred_sources_list)
    elif override_dir and album_release_mbid:
        album_picks = _resolve_album_up_front(
            import_id, override_dir, preferred_sources_list, atmos=atmos
        )

    active_downloads = {}

    def reap_downloads(wait_for_one: bool) -> None:
        """Persist completed futures, optionally waiting for one to finish."""
        completed = []
        while active_downloads:
            completed = [future for future in active_downloads if future.done()]
            if completed:
                break
            if not wait_for_one:
                return
            with db_conn() as heartbeat_conn:
                heartbeat_conn.execute(
                    "UPDATE bulk_imports SET progress_at = datetime('now') WHERE id = ?",
                    (import_id,),
                )
                heartbeat_conn.commit()
            time.sleep(0.5)

        for future in completed:
            context = active_downloads.pop(future)
            track_id = context["track_id"]
            job_id = context["job_id"]
            target_id = context["target_id"]
            try:
                future.result()
            except Exception as exc:
                # Keep one broken worker leg from abandoning the other active
                # track or the untouched remainder of the import.
                with db_conn() as conn:
                    conn.execute(
                        "UPDATE jobs SET status = 'failed', error = ?, completed_at = datetime('now') WHERE id = ?",
                        (str(exc)[:500], job_id),
                    )
                    conn.commit()
                try:
                    finish_acquisition_cycle(target_id, "failed", str(exc))
                except Exception as ledger_error:
                    print(
                        f"Bulk import {import_id}: failed to close acquisition target "
                        f"{target_id}: {ledger_error}"
                    )

            with db_conn() as conn:
                job_state = conn.execute(
                    "SELECT status, error FROM jobs WHERE id = ?", (job_id,)
                ).fetchone()
                state = job_state[0] if job_state else "failed"
                error = job_state[1] if job_state else "Download job disappeared"
                track_state = (
                    "completed"
                    if state in ("completed", "completed_with_errors")
                    else "cancelled" if state == "cancelled" else "failed"
                )
                conn.execute(
                    "UPDATE bulk_import_tracks SET status = ?, error = ? WHERE id = ?",
                    (track_state, error, track_id),
                )
                conn.execute(
                    "UPDATE bulk_imports SET progress_at = datetime('now') WHERE id = ?",
                    (import_id,),
                )
                conn.commit()

    try:
        while True:
            reap_downloads(wait_for_one=False)
            if len(active_downloads) >= TRACKS_PER_IMPORT:
                reap_downloads(wait_for_one=True)
                continue

            # Get next pending track
            with db_conn() as conn:
                conn.row_factory = sqlite3.Row
                import_state = conn.execute(
                    "SELECT cancel_requested FROM bulk_imports WHERE id = ?",
                    (import_id,),
                ).fetchone()
                if not import_state or bool(import_state["cancel_requested"]):
                    track = None
                    cancelled = True
                else:
                    cancelled = False
                cursor = conn.execute(
                    "SELECT * FROM bulk_import_tracks WHERE import_id = ? AND status = 'pending' ORDER BY line_num LIMIT 1",
                    (import_id,)
                )
                track = None if cancelled else cursor.fetchone()
                # Materialise before releasing connection
                track = dict(track) if track else None

            if not track:
                if active_downloads:
                    reap_downloads(wait_for_one=True)
                    continue
                break

            track_id = track["id"]
            artist = track["artist"]
            song = track["song"]
            # The exact length the playlist gives for this track, if it gave one.
            # Search, ranking and the post-download check all prefer it to a
            # MusicBrainz guess.
            playlist_seconds = positive_seconds(track.get("playlist_seconds"))
            playlist_rating = track.get("playlist_explicit")
            track_preference = lyrics_preference
            if lyrics_preference in ("explicit", "clean") and playlist_rating is not None:
                track_preference = "explicit" if playlist_rating else "clean"
            # A track MusicBrainz says is pure silence is made, not searched for.
            # Never asked of the library either: Broken's 91 share one title, and
            # the first one made would answer for all the rest.
            made_silence = (
                silence.candidate(song, track.get("album_track_seconds"))
                if override_dir and album_release_mbid and not atmos else None
            )

            if album_tracks_from_library and not made_silence:
                # Asked now rather than only at queue time: the whole-album
                # sources above may have taken an hour, and beets may have
                # filed this very song from another album in the meantime.
                owned = check_duplicate(artist, song, user_id=user_id)
                if owned:
                    with db_conn() as conn:
                        conn.execute(
                            """UPDATE bulk_import_tracks
                               SET status = 'skipped', error = ?, resolved_path = ?, resolved_at = CURRENT_TIMESTAMP
                               WHERE id = ?""",
                            (f"Already in your library: found at {owned}", str(owned), track_id),
                        )
                        conn.execute(
                            "UPDATE bulk_imports SET searched = searched + 1, skipped = skipped + 1, progress_at = datetime('now') WHERE id = ?",
                            (import_id,),
                        )
                        conn.commit()
                    continue

            target_id = track.get("acquisition_target_id")
            if not target_id:
                track_hash = hash_track(artist, song)
                if watch_playlist_id:
                    owner_type = "watched_playlist"
                    owner_key = f"{watch_playlist_id}:{track_hash}"
                elif watch_artist_id:
                    owner_type = "watched_artist"
                    owner_key = f"{watch_artist_id}:{track_hash}"
                elif override_dir:
                    owner_type = "album"
                    owner_key = f"{import_id}:{track.get('line_num') or track_id}"
                else:
                    owner_type = "bulk_import"
                    owner_key = f"{import_id}:{track.get('line_num') or track_id}"
                target_id = ensure_acquisition_target(
                    owner_type=owner_type,
                    owner_key=owner_key,
                    mode="automatic",
                    artist=artist,
                    title=song,
                    user_id=user_id,
                    allowed_sources=_preferred_sources_raw,
                    priority_source=priority_source,
                    convert_audio=convert_audio,
                    isrc=track.get("isrc"),
                    destination={
                        "watch_playlist_id": watch_playlist_id,
                        "watch_artist_id": watch_artist_id,
                        "use_playlists_dir": use_playlists_dir,
                        "custom_subdir": custom_subdir,
                        "override_dir": override_dir,
                        "album_release_mbid": album_release_mbid,
                    },
                )
            acquisition_cycle = begin_acquisition_cycle(target_id)

            with db_conn() as conn:
                conn.execute(
                    """UPDATE bulk_import_tracks
                       SET status = 'searching', acquisition_target_id = ?, acquisition_cycle = ?
                       WHERE id = ?""",
                    (target_id, acquisition_cycle, track_id),
                )
                conn.commit()

            # Search preferred (or all) sources in parallel, ranked by relevance score
            try:
                search_query = f"{artist} - {song}"

                # Layer 0: the album pick, settled before the loop began. Already
                # tied to one release, which is the only reliable way to tell two
                # identically-titled tracks on different albums apart.
                # Made silence first: it is exact by construction, and an album
                # pick's matcher has been known to call "A Leaden Silence" one.
                # And a playlist that carries the file itself (a Telegram channel) has
                # already said which one it means; a search is only for when it fails.
                best_match = made_silence or album_picks.get(track_id) or sources.pinned_original(
                    track.get("original_youtube_video_id"), artist, song)
                # Usenet's singles of the track, when nothing else would do (see _singles_for).
                singles: dict[str, list] = {}

                # An Atmos import is the album's Atmos release or nothing: searching
                # track by track would only bring the stereo songs back again.
                if atmos and not best_match:
                    failure_reason = "No Dolby Atmos version of this album on Usenet or torrents"
                    with db_conn() as conn:
                        conn.execute(
                            "UPDATE bulk_import_tracks SET status = 'failed', error = ? WHERE id = ?",
                            (failure_reason, track_id)
                        )
                        conn.execute(
                            "UPDATE bulk_imports SET searched = searched + 1, failed = failed + 1, progress_at = datetime('now') WHERE id = ?",
                            (import_id,)
                        )
                        conn.commit()
                    finish_acquisition_cycle(target_id, "failed", failure_reason)
                    continue

                # Layer 1: ISRC-first. If the Albums tab handed us an ISRC for this
                # track, ask the sources that can pin a recording by ISRC
                # for that recording. A source can opt to rank its lossy pins
                # alongside normal search results, so an exact metadata match
                # does not let an MP3 bypass a better source. A miss (or no ISRC)
                # leaves best_match None and the normal free-text leg runs below.
                isrc = (track.get("isrc") or "").strip()
                if not best_match and isrc:
                    best_match = sources.resolve_isrc(isrc, artist, song, preferred_sources_list)

                pinned_candidate = None
                picked_source = sources.get((best_match or {}).get("source"))
                if (best_match and picked_source and picked_source.rank_picks_with_search
                        and quality_tier_of_result(best_match) != TIER_LOSSLESS):
                    pinned_candidate, best_match = best_match, None

                if best_match:
                    # Precise pick: the decision log only needs the query for context.
                    search_results = [best_match]
                    log_ranked_results(f"Bulk import {import_id}", search_query, search_results)
                else:
                    # An empty result is far more often a wobble than a verdict:
                    # a second import holding a provider's admission slot, a proxy
                    # having a moment, someone rate-limiting us. Since a track
                    # marked 'failed' is never looked at again, give it a few goes
                    # with a widening pause before writing it off.
                    search_results = []
                    search_status: dict = {}
                    for attempt in range(1, BULK_IMPORT_SEARCH_ATTEMPTS + 1):
                        search_results, _ = search_all_cached(
                            search_query,
                            limit=10,
                            sources=preferred_sources_list,
                            include_slow=True,
                            status_out=search_status,
                            return_all_source_results=True,
                            expected_duration_secs=playlist_seconds,
                        )
                        if search_results or pinned_candidate or attempt >= BULK_IMPORT_SEARCH_ATTEMPTS:
                            break
                        pause = min(
                            BULK_IMPORT_SEARCH_RETRY_DELAY * (2 ** (attempt - 1)),
                            BULK_IMPORT_SEARCH_RETRY_MAX_DELAY,
                        )
                        print(
                            f"Bulk import {import_id}: nothing for '{search_query}' "
                            f"(attempt {attempt}/{BULK_IMPORT_SEARCH_ATTEMPTS}), "
                            f"retrying in {pause:.0f}s"
                        )
                        time.sleep(pause)

                    if pinned_candidate and not any(
                        row.get("video_id") == pinned_candidate.get("video_id")
                        and row.get("source") == pinned_candidate.get("source")
                        for row in search_results
                    ):
                        search_results.append(pinned_candidate)

                    # Within plausible matches and the same lyrics rating
                    # group, lossless leads and the source preference breaks
                    # ties inside each quality tier.
                    search_results, rejected_results = rank_automatic_candidates(
                        search_results,
                        artist or "",
                        song or "",
                        priority_source=priority_source,
                        expected_seconds=playlist_seconds,
                        lyrics_preference=track_preference,
                        reject_keywords=automatic_reject_keywords(user_id),
                    )

                    log_ranked_results(f"Bulk import {import_id}", search_query, search_results)

                    if not search_results:
                        # Say which of the two happened. "No results found" for a
                        # source we never actually got to ask is how thirteen
                        # tracks were written off as missing while sitting on
                        # Monochrome the whole time.
                        stuck = search_status.get("busy") or []
                        stalled = search_status.get("timeout") or []
                        if stuck or stalled:
                            unreachable = ", ".join(sorted(set(stuck) | set(stalled)))
                            failure_reason = f"Sources never answered after {BULK_IMPORT_SEARCH_ATTEMPTS} attempts: {unreachable}"
                        else:
                            failure_reason = (
                                "No candidate passed the recording match gate"
                                if rejected_results else "No results found"
                            )
                        singles = _singles_for(artist, song, preferred_sources_list)
                    if not search_results and not singles:
                        with db_conn() as conn:
                            conn.execute(
                                "UPDATE bulk_import_tracks SET status = 'failed', error = ? WHERE id = ?",
                                (failure_reason, track_id)
                            )
                            conn.execute(
                                "UPDATE bulk_imports SET searched = searched + 1, failed = failed + 1, progress_at = datetime('now') WHERE id = ?",
                                (import_id,)
                            )
                            conn.commit()
                        finish_acquisition_cycle(target_id, "failed", failure_reason)
                        time.sleep(base_delay)
                        continue

                    # Results are already sorted by relevance_score descending.
                    # None when nothing was worth taking but Usenet has a single of it.
                    best_match = search_results[0] if search_results else None
                    if search_results and override_dir and artist:
                        # Album mode: be strict on artist to avoid tribute/cover uploads.
                        strict_matches = [
                            c for c in search_results
                            if not _candidate_looks_like_cover(c)
                            and _candidate_channel_matches_expected_artist(c, artist)
                        ]
                        if strict_matches:
                            best_match = strict_matches[0]
                        elif singles := _singles_for(artist, song, preferred_sources_list):
                            best_match, search_results = None, []
                        else:
                            with db_conn() as conn:
                                conn.execute(
                                    "UPDATE bulk_import_tracks SET status = 'failed', error = ? WHERE id = ?",
                                    ("No strict artist match found", track_id)
                                )
                                conn.execute(
                                    "UPDATE bulk_imports SET searched = searched + 1, failed = failed + 1, progress_at = datetime('now') WHERE id = ?",
                                    (import_id,)
                                )
                                conn.commit()
                            print(
                                f"Album import {import_id}: no strict artist match for "
                                f"'{artist} - {song}', skipping track"
                            )
                            finish_acquisition_cycle(
                                target_id, "failed", "No strict artist match found"
                            )
                            time.sleep(base_delay)
                            continue
                    elif search_results and (watch_playlist_id or watch_artist_id) and artist:
                        # Watched imports: prefer a result that mentions the expected artist.
                        # If nothing matches, fail rather than downloading a random top result
                        # that could be a completely different song.
                        matched = next(
                            (c for c in search_results if _candidate_mentions_expected_artist(c, artist)), None
                        )
                        if matched:
                            best_match = matched
                        elif singles := _singles_for(artist, song, preferred_sources_list):
                            best_match, search_results = None, []
                        else:
                            wid = watch_playlist_id or watch_artist_id
                            top_title = search_results[0].get("title", "?")
                            top_channel = search_results[0].get("channel", "?")
                            print(
                                f"Watched import {wid}: no candidate matched "
                                f"expected artist '{artist}' for '{song}', "
                                f"refusing top result '{top_title}' by {top_channel}"
                            )
                            with db_conn() as conn:
                                no_match_error = (
                                    f"No artist match (top result was '{top_title}' by {top_channel})"
                                )
                                conn.execute(
                                    "UPDATE bulk_import_tracks SET status = 'failed', error = ? WHERE id = ?",
                                    (no_match_error, track_id)
                                )
                                conn.execute(
                                    "UPDATE bulk_imports SET searched = searched + 1, failed = failed + 1, progress_at = datetime('now') WHERE id = ?",
                                    (import_id,)
                                )
                                conn.commit()
                            finish_acquisition_cycle(target_id, "failed", no_match_error)
                            time.sleep(base_delay)
                            continue

                # Cancellation may arrive while a provider search is running.
                # Re-check before creating a Queue row or scheduling any bytes.
                with db_conn() as conn:
                    cancel_row = conn.execute(
                        "SELECT cancel_requested FROM bulk_imports WHERE id = ?",
                        (import_id,),
                    ).fetchone()
                    if cancel_row and bool(cancel_row[0]):
                        conn.execute(
                            "UPDATE bulk_import_tracks SET status = 'cancelled', error = ? WHERE id = ?",
                            ("Cancelled before download started", track_id),
                        )
                        conn.commit()
                        finish_acquisition_cycle(
                            target_id, "cancelled", "Cancelled before download started"
                        )
                        while active_downloads:
                            reap_downloads(wait_for_one=True)
                        break

                # No candidate means a single of it on Usenet, fetched by the
                # acquisition cycle, which says how it is going on the job's line.
                chosen = best_match or {"video_id": "", "source": next(iter(singles))}
                video_id = chosen["video_id"]
                source = chosen.get("source", "youtube")
                source_url = chosen.get("source_url")
                slskd_username = chosen.get("slskd_username")
                slskd_filename = chosen.get("slskd_filename")
                slskd_size = chosen.get("slskd_size") or chosen.get("size")
                if watch_playlist_id or watch_artist_id:
                    wid = watch_playlist_id or watch_artist_id
                    print(
                        f"Watched import {wid}: selected {source} for "
                        f"'{artist} - {song}' ({video_id})"
                    )

                # Create download job and update tracking
                job_id = new_job_id()

                with db_conn() as conn:
                    # The three shapes this used to come in differed only in
                    # which columns they bothered to mention.
                    job_extras = (
                        {"slskd_username": slskd_username, "slskd_filename": slskd_filename,
                         "slskd_size": slskd_size}
                        if sources.pipeline_of(source) == "slskd" else {}
                    )
                    if playlist_seconds:
                        # The finished file is held to this, not to MusicBrainz.
                        job_extras["playlist_duration_secs"] = playlist_seconds
                    insert_job(
                        conn, job_id, user_id=user_id,
                        video_id=video_id, title=song, artist=artist, status="queued",
                        download_type="single",
                        playlist_name=import_id if create_playlist else None,
                        source=source, source_url=source_url, convert_audio=int(convert_audio),
                        acquisition_target_id=target_id, acquisition_cycle=acquisition_cycle,
                        **job_extras,
                    )

                    conn.execute(
                        "UPDATE bulk_import_tracks SET status = 'queued', job_id = ?, video_id = ? WHERE id = ?",
                        (job_id, video_id, track_id)
                    )
                    if watch_playlist_id:
                        track_hash = hash_track(artist, song)
                        conn.execute(
                            "UPDATE watched_playlist_tracks SET job_id = ? WHERE playlist_id = ? AND track_hash = ?",
                            (job_id, watch_playlist_id, track_hash)
                        )
                    if watch_artist_id:
                        track_hash = hash_track(artist, song)
                        conn.execute(
                            "UPDATE watched_artist_tracks SET job_id = ? WHERE artist_id = ? AND track_hash = ?",
                            (job_id, watch_artist_id, track_hash)
                        )
                    conn.execute(
                        "UPDATE bulk_imports SET searched = searched + 1, queued = queued + 1, progress_at = datetime('now') WHERE id = ?",
                        (import_id,)
                    )

                    # Record why the scorer picked this candidate over its rivals.
                    # Done inside the same transaction to avoid "database is locked"
                    # from a second connection fighting for the write lock.
                    import json as _json
                    try:
                        _blob = _json.dumps({
                            "selected": acquisition_candidate_summary(chosen),
                            "runners_up": [
                                acquisition_candidate_summary(r)
                                for r in search_results[:4]
                                if r.get("video_id") != chosen.get("video_id")
                            ][:3],
                        })
                        conn.execute(
                            "INSERT INTO search_decisions (job_id, query, decision_json) VALUES (?, ?, ?)",
                            (job_id, search_query, _blob),
                        )
                    except Exception as e:
                        print(f"Failed to save search decision: {e}")

                    conn.commit()

                _pname = playlist_name if (use_playlists_dir or custom_subdir) else None
                # Album downloads (override_dir set) bypass dupe checks; you picked the album
                # intentionally, and the track lives in Albums/ not Singles/ anyway.
                _skip_dupes = bool(override_dir)

                # Register the album track lock so retries stay dupe-check-free
                # even if the thread that spawned them lost the skip_dupe_check flag.
                if override_dir:
                    _od = Path(override_dir)
                    _album_name_lock = _od.name or ""
                    _album_artist_lock = _od.parent.name or ""
                    # Same context the job will rebuild, so its lock title comes out the same.
                    _lock_title = album_lock_title({
                        "release_mbid": album_release_mbid, "track_title": song,
                        "track_number": track.get("album_track_number") or track.get("line_num"),
                        "disc_number": track.get("album_disc_number"),
                    }, song)
                    upsert_album_track_lock(
                        album_release_mbid, _album_name_lock, _album_artist_lock, _lock_title, job_id
                    )
                download_future = _get_download_pool().submit(
                    process_acquisition_cycle,
                    job_id,
                    best_match,
                    artist,
                    song,
                    convert_audio,
                    target_id=target_id,
                    cycle=acquisition_cycle,
                    automatic=True,
                    candidate_pool=search_results,
                    allowed_sources=(
                        set(preferred_sources_list)
                        if preferred_sources_list is not None else None
                    ),
                    priority_source=priority_source,
                    playlist_name=_pname,
                    use_playlists_dir=use_playlists_dir,
                    user_id=user_id,
                    override_dir=override_dir,
                    skip_dupe_check=_skip_dupes,
                    custom_subdir=custom_subdir,
                    original_youtube_video_id=track.get("original_youtube_video_id"),
                    singles_found=singles or None,
                )
                active_downloads[download_future] = {
                    "track_id": track_id,
                    "job_id": job_id,
                    "target_id": target_id,
                }

            except Exception as e:
                # Recording the failure must never become the failure. If this
                # write itself blows up (a locked database used to do it), the
                # exception escaped the loop and abandoned every remaining
                # track, which is a rotten way to repay one bad row.
                try:
                    with db_conn() as conn:
                        conn.execute(
                            "UPDATE bulk_import_tracks SET status = 'failed', error = ? WHERE id = ?",
                            (str(e)[:200], track_id)
                        )
                        conn.execute(
                            "UPDATE bulk_imports SET searched = searched + 1, failed = failed + 1, progress_at = datetime('now') WHERE id = ?",
                            (import_id,)
                        )
                        conn.commit()
                except Exception as bookkeeping_error:
                    print(
                        f"Bulk import {import_id}: failed to record failure for track "
                        f"{track_id} ({e}): {bookkeeping_error}"
                    )
                try:
                    finish_acquisition_cycle(target_id, "failed", str(e))
                except Exception as ledger_error:
                    print(
                        f"Bulk import {import_id}: failed to close acquisition target "
                        f"{target_id}: {ledger_error}"
                    )

            # Standard delay between searches
            time.sleep(base_delay)

        # All tracks processed, or cancellation stopped the untouched tail.
        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            cancellation = conn.execute(
                "SELECT cancel_requested FROM bulk_imports WHERE id = ?", (import_id,)
            ).fetchone()
            was_cancelled = bool(cancellation and cancellation["cancel_requested"])
            conn.execute(
                """UPDATE bulk_imports
                   SET status = ?, completed_at = CURRENT_TIMESTAMP,
                       error = CASE WHEN ? THEN 'Cancelled; completed files and Queue history retained' ELSE error END
                   WHERE id = ?""",
                ("cancelled" if was_cancelled else "completed", int(was_cancelled), import_id)
            )
            conn.commit()

            # Get final counts for notification
            cursor = conn.execute(
                """
                SELECT total_tracks, queued, failed, skipped, create_playlist, playlist_name
                FROM bulk_imports
                WHERE id = ?
                """,
                (import_id,)
            )
            final_row = cursor.fetchone()
            final_queued = final_row["queued"] if final_row else 0
            final_failed = final_row["failed"] if final_row else 0
            final_skipped = final_row["skipped"] if final_row else 0
            final_total = final_row["total_tracks"] if final_row else 0
            # Re-read these flags at completion to avoid a race where API updates
            # create_playlist/playlist_name immediately after worker start.
            if final_row:
                create_playlist = bool(final_row["create_playlist"])
                playlist_name = final_row["playlist_name"]

        # Send notification for a completed import. Cancellation is an expected
        # user action, not a failure alert.
        if not was_cancelled:
            bulk_status = "completed_with_errors" if final_failed > 0 else "completed"
            send_notification(
                notification_type="bulk",
                title=playlist_name or f"Bulk import {import_id}",
                status=bulk_status,
                track_count=final_total,
                failed_count=final_failed,
                skipped_count=final_skipped,
                user_id=user_id,
            )

        # Create playlist if requested
        # Tracks the library already had belong in the playlist as much as
        # the ones that downloaded, even when they were all it had.
        if not was_cancelled and create_playlist and (final_queued > 0 or final_skipped > 0):
            spawn_daemon_thread(
                create_bulk_playlist,
                import_id,
                playlist_name or f"Playlist {import_id}",
                use_playlists_dir,
                user_id,
            )

    except Exception as e:
        with db_conn() as conn:
            conn.execute(
                "UPDATE bulk_imports SET status = 'error', error = ? WHERE id = ?",
                (str(e)[:500], import_id)
            )
            conn.commit()

        # Send notification for bulk import failure
        send_notification(
            notification_type="error",
            title=playlist_name or f"Bulk import {import_id}",
            status="failed",
            error=str(e),
            user_id=user_id,
        )
