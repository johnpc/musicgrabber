"""Find and deliver tracks for a saved Native mix, independently of its browser."""

import json
import sqlite3
import threading
from pathlib import Path

from core.auth import get_user_by_id
from core.constants import LIBRARY_AUDIO_EXTENSIONS, MUSIC_DIR
from core.db import db_conn
from core.settings import get_setting, get_setting_bool
from core.utils import authoritative_audio_file, spawn_daemon_thread
from ingest.bulk_import import start_bulk_import_for_tracks
from library import library_index, made_for_you, playlist_files, songs_like
from search.engine import get_available_sources

MIX_SIZE = 20  # The selected track plus up to 19 matches.
NEW_SLOTS = 8
_TICK_SECONDS = 3
_INDEX_GRACE = "-5 minutes"
_PLAYLIST_ATTEMPTS = 3
_wake = threading.Event()
_start_lock = threading.Lock()
_started = False


def has_download_sources() -> bool:
    return any(
        source["enabled"] and not source["albums_only"] and not source["pinned_only"]
        for source in get_available_sources()
    )


def wake() -> None:
    _wake.set()


def _account_allows_acquisition(mix: sqlite3.Row) -> bool:
    user_id = mix["user_id"]
    if user_id is not None:
        account = get_user_by_id(user_id)
        if not account or account["role"] == "peon":
            return False
    # Switched off mid-mix: what has already arrived stays, nothing more is fetched.
    if not get_setting_bool("mix_find_new_music", True, user_id=user_id):
        return False
    root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    return str(root) == mix["root_path"]


def _discover(mix: sqlite3.Row) -> bool:
    """Attach one Bulk Import atomically. Return False when discovery is exhausted."""
    if not has_download_sources():
        return False
    owned = json.loads(mix["owned_json"])
    reserve = json.loads(mix["reserve_json"])
    selection = {"owned": owned, "reserve": reserve, "signals": mix["signals"]}
    candidates = songs_like.new_candidates(mix["user_id"], mix["seed_path"], selection, limit=NEW_SLOTS)
    candidates = [candidate for candidate in candidates if candidate.get("artist") and candidate.get("title")]
    candidates = candidates[:NEW_SLOTS]
    if not candidates or not _account_allows_acquisition(mix):
        return False

    def link(conn: sqlite3.Connection, import_id: str) -> None:
        linked = conn.execute(
            """UPDATE similar_mixes SET bulk_import_id = ?, candidates_json = ?
               WHERE id = ? AND status = 'pending' AND bulk_import_id IS NULL""",
            (import_id, json.dumps(candidates), mix["id"]),
        ).rowcount
        if not linked:
            raise RuntimeError("Mix acquisition was already linked")

    start_bulk_import_for_tracks(
        [(candidate["artist"], candidate["title"]) for candidate in candidates],
        get_setting_bool("default_convert_audio", user_id=mix["user_id"]),
        user_id=mix["user_id"],
        track_isrcs=[candidate.get("isrc") for candidate in candidates],
        track_seconds=[candidate.get("duration") for candidate in candidates],
        link_import=link,
    )
    return True


def _import_results(import_id: str) -> tuple[bool, list[sqlite3.Row]]:
    """Read the import and its job outcomes from one database snapshot."""
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        batch = conn.execute("SELECT status FROM bulk_imports WHERE id = ?", (import_id,)).fetchone()
        if not batch:
            return True, []
        rows = conn.execute(
            """SELECT t.line_num, t.status AS track_status, j.status AS job_status,
                      CASE WHEN j.status IN ('completed', 'completed_with_errors') THEN j.final_path
                           WHEN t.status = 'skipped' THEN t.resolved_path END AS audio_path,
                      COALESCE(j.completed_at, t.resolved_at) >= datetime('now', ?) AS recent
               FROM bulk_import_tracks t LEFT JOIN jobs j ON j.id = t.job_id
               WHERE t.import_id = ?
               ORDER BY COALESCE(j.completed_at, t.resolved_at), t.line_num""",
            (_INDEX_GRACE, import_id),
        ).fetchall()
    settled = batch["status"] not in ("pending", "processing") and not any(
        row["job_status"] in ("queued", "downloading", "processing", "searching") for row in rows
    )
    return settled, rows


def _relative_audio(root: Path, audio_path: str, user_id: str | None) -> str | None:
    path = authoritative_audio_file(audio_path, user_id, extensions=LIBRARY_AUDIO_EXTENSIONS)
    if path is None:
        return None
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return None


def _select_deliveries(mix: sqlite3.Row, root: Path, rows: list[sqlite3.Row], settled: bool) -> tuple[list[dict], bool]:
    owned = json.loads(mix["owned_json"])
    deliveries = json.loads(mix["deliveries_json"])
    candidates = json.loads(mix["candidates_json"])
    seen_paths = {track["path"] for track in [*owned, *deliveries]}
    seen_songs: set[tuple[str, str]] = set()
    artists: dict[str, int] = {}
    for track in [*owned, *deliveries]:
        artist, title = made_for_you.dismissal_keys(track["artist"], track["title"])
        if artist:
            artists[artist] = artists.get(artist, 0) + 1
        if artist and title:
            seen_songs.add((artist, title))
    user_id = mix["user_id"]
    blocked_artists, blocked_tracks = made_for_you.dismissed(user_id)

    landed = [(row, _relative_audio(root, row["audio_path"], user_id)) for row in rows if row["audio_path"]]
    indexed = library_index.tracks_by_path(root, [rel for _, rel in landed if rel]) if landed else {}
    ready = []
    for row, rel in landed:
        if not rel:
            continue
        if rel not in indexed:
            if row["recent"]:
                settled = False
                break  # Preserve completion order while the first file is being indexed.
            continue
        line_num = row["line_num"]
        if 1 <= line_num <= len(candidates):
            candidate = candidates[line_num - 1]
            ready.append({**indexed[rel], "reasons": candidate.get("reasons", []), "confidence": candidate.get("confidence")})

    if settled:
        reserve = json.loads(mix["reserve_json"])
        available = library_index.tracks_by_path(root, [track["path"] for track in reserve]) if reserve else {}
        for track in reserve:
            if track["path"] in available and _relative_audio(root, str(root / track["path"]), user_id):
                ready.append({**track, **available[track["path"]]})

    # Preserve arrival order unless the next eligible track shares the tail's
    # artist. Revisit it after adding a track by someone else.
    choices = [(track, made_for_you.dismissal_keys(track["artist"], track["title"])) for track in ready]
    tail = deliveries[-1] if deliveries else owned[-1]
    tail_artist, _ = made_for_you.dismissal_keys(tail["artist"], tail["title"])
    while choices and len(owned) + len(deliveries) < MIX_SIZE:
        position = next((i for i, (_, (artist, _)) in enumerate(choices) if not artist or artist != tail_artist), None)
        if position is None:
            break
        track, song = choices.pop(position)
        artist, title = song
        if (track["path"] in seen_paths or song in seen_songs or artist in blocked_artists
                or song in blocked_tracks or (artist and artists.get(artist, 0) >= songs_like.MAX_PER_ARTIST)):
            continue
        deliveries.append(track)
        tail_artist = artist
        seen_paths.add(track["path"])
        if artist:
            artists[artist] = artists.get(artist, 0) + 1
        if artist and title:
            seen_songs.add(song)
    return deliveries, settled


def _deliver(mix: sqlite3.Row, settled: bool, rows: list[sqlite3.Row]) -> None:
    root = Path(mix["root_path"])
    deliveries, settled = _select_deliveries(mix, root, rows, settled)
    if settled or len(deliveries) != len(json.loads(mix["deliveries_json"])):
        playlist_pending = bool(mix["playlist_path"] and mix["playlist_synced"] < len(deliveries)
                                and mix["playlist_attempts"] < _PLAYLIST_ATTEMPTS)
        with db_conn() as conn:
            conn.execute(
                "UPDATE similar_mixes SET deliveries_json = ?, status = ?, playlist_pending = ? WHERE id = ?",
                (json.dumps(deliveries), "settled" if settled else "pending", int(playlist_pending), mix["id"]),
            )
            conn.commit()
    _sync_playlist(mix, deliveries)


def _sync_playlist(mix: sqlite3.Row, deliveries: list[dict]) -> None:
    # The persisted delivery order is the outbox. If the process stops after
    # writing the file, replaying an append leaves the existing entry in place.
    synced = mix["playlist_synced"]
    attempts = mix["playlist_attempts"]
    if not mix["playlist_path"] or synced >= len(deliveries) or attempts >= _PLAYLIST_ATTEMPTS:
        return

    root = Path(mix["root_path"])
    error = None
    for track in deliveries[synced:]:
        try:
            audio_path = str(root / track["path"])
            if _relative_audio(root, audio_path, mix["user_id"]):
                playlist_files.append_to_playlist(mix["user_id"], mix["playlist_path"], audio_path)
        except (OSError, playlist_files.PlaylistFileError) as exc:
            # A deleted playlist stays deleted. Retry other filesystem errors.
            attempts = _PLAYLIST_ATTEMPTS if getattr(exc, "status", None) == 404 else attempts + 1
            error = "The mix could not update its saved playlist."
            break
        synced += 1
        attempts = 0

    with db_conn() as conn:
        conn.execute(
            """UPDATE similar_mixes SET playlist_synced = ?, playlist_attempts = ?, playlist_error = ?, playlist_pending = ?
               WHERE id = ?""",
            (synced, attempts, error, int(synced < len(deliveries) and attempts < _PLAYLIST_ATTEMPTS), mix["id"]),
        )
        conn.commit()


def reconcile_pending() -> None:
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        mixes = conn.execute(
            """SELECT * FROM similar_mixes WHERE status = 'pending' OR playlist_pending = 1
               ORDER BY bulk_import_id IS NULL, created_at""",
        ).fetchall()
    for mix in mixes:
        try:
            if not _account_allows_acquisition(mix):
                _stop_mix(mix["id"])
            elif mix["status"] == "settled":
                _sync_playlist(mix, json.loads(mix["deliveries_json"]))
            elif mix["bulk_import_id"]:
                settled, rows = _import_results(mix["bulk_import_id"])
                _deliver(mix, settled, rows)
            else:
                try:
                    linked = _discover(mix)
                except Exception as exc:
                    print(f"Mix {mix['id']} could not find new tracks: {type(exc).__name__}")
                    linked = False
                if not linked:
                    # Import creation can have committed before its worker start
                    # failed. Leave a linked import for Bulk Import recovery.
                    with db_conn() as conn:
                        linked = bool(conn.execute(
                            "SELECT bulk_import_id FROM similar_mixes WHERE id = ?", (mix["id"],)
                        ).fetchone()[0])
                    if not _account_allows_acquisition(mix):
                        _stop_mix(mix["id"])
                    elif not linked:
                        _deliver(mix, True, [])
        except Exception as exc:
            print(f"Mix {mix['id']} reconciliation failed: {type(exc).__name__}")


def _stop_mix(mix_id: str) -> None:
    with db_conn() as conn:
        conn.execute("UPDATE similar_mixes SET status = 'settled', playlist_pending = 0 WHERE id = ?", (mix_id,))
        conn.commit()


def _run() -> None:
    while True:
        _wake.clear()
        try:
            reconcile_pending()
        except Exception as exc:
            print(f"Mix reconciliation pass failed: {type(exc).__name__}")
        _wake.wait(_TICK_SECONDS)


def start_worker() -> None:
    global _started
    with _start_lock:
        if not _started:
            # A crash during the first playlist save must not lose discovery.
            # The interrupted save remains visible. Its path is not recreated.
            with db_conn() as conn:
                conn.execute("UPDATE similar_mixes SET status = 'pending' WHERE status = 'preparing'")
                conn.commit()
            _started = True
            spawn_daemon_thread(_run)
