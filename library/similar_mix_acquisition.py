"""Find and deliver tracks for a saved Native mix, independently of its browser."""

import json
import sqlite3
import threading
from pathlib import Path

from core.auth import get_user_by_id
from core.constants import MUSIC_DIR
from core.db import db_conn
from core.settings import get_setting, get_setting_bool
from core.utils import spawn_daemon_thread
from ingest.bulk_import import start_bulk_import_for_tracks
from library import library_index, made_for_you, playlist_files, songs_like
from search.engine import get_available_sources

MIX_SIZE = 25
NEW_SLOTS = 8
_TICK_SECONDS = 3
_INDEX_GRACE = "-5 minutes"
_wake = threading.Event()
_start_lock = threading.Lock()
_started = False


def has_download_sources() -> bool:
    return any(source["enabled"] and not source["albums_only"] for source in get_available_sources())


def wake() -> None:
    _wake.set()


def _account_allows_acquisition(mix: sqlite3.Row) -> bool:
    user_id = mix["user_id"]
    if user_id is not None:
        account = get_user_by_id(user_id)
        if not account or account["role"] == "peon":
            return False
    root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    return root.resolve() == Path(mix["root_path"]).resolve()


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
    if not candidates:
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


def _relative_audio(root: Path, audio_path: str) -> str | None:
    path = Path(audio_path)
    try:
        if not path.is_file():
            return None
        rel = path.relative_to(root).as_posix()
        path.resolve().relative_to(root.resolve())
        return rel
    except (OSError, ValueError):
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
    blocked_artists, blocked_tracks = made_for_you.dismissed(mix["user_id"])

    def accept(track: dict) -> None:
        artist, title = made_for_you.dismissal_keys(track["artist"], track["title"])
        song = (artist, title)
        if (track["path"] in seen_paths or song in seen_songs or artist in blocked_artists
                or song in blocked_tracks or (artist and artists.get(artist, 0) >= songs_like.MAX_PER_ARTIST)
                or len(owned) + len(deliveries) >= MIX_SIZE):
            return
        deliveries.append(track)
        seen_paths.add(track["path"])
        if artist:
            artists[artist] = artists.get(artist, 0) + 1
        if artist and title:
            seen_songs.add(song)

    landed = [(row, _relative_audio(root, row["audio_path"])) for row in rows if row["audio_path"]]
    indexed = library_index.tracks_by_path(root, [rel for _, rel in landed if rel]) if landed else {}
    for row, rel in landed:
        if not rel:
            continue
        if rel not in indexed:
            if row["recent"]:
                settled = False
                break  # Preserve completion order while the first file is being indexed.
            continue
        candidate = candidates[row["line_num"] - 1]
        accept({**indexed[rel], "reasons": candidate.get("reasons", []), "confidence": candidate.get("confidence")})

    if settled:
        reserve = json.loads(mix["reserve_json"])
        available = library_index.tracks_by_path(root, [track["path"] for track in reserve]) if reserve else {}
        for track in reserve:
            if track["path"] in available and _relative_audio(root, str(root / track["path"])):
                accept({**track, **available[track["path"]]})
    return deliveries, settled


def _deliver(mix: sqlite3.Row, settled: bool, rows: list[sqlite3.Row]) -> None:
    # Persist the order before touching the playlist. If the process dies after
    # that write, the next pass reapplies the same append without duplicates.
    root = Path(mix["root_path"])
    deliveries, settled = _select_deliveries(mix, root, rows, settled)
    if len(deliveries) != len(json.loads(mix["deliveries_json"])):
        with db_conn() as conn:
            conn.execute("UPDATE similar_mixes SET deliveries_json = ? WHERE id = ?", (json.dumps(deliveries), mix["id"]))
            conn.commit()

    synced = mix["playlist_synced"]
    playlist_error = mix["playlist_error"]
    if mix["playlist_path"] and len(deliveries) > synced:
        try:
            for track in deliveries[synced:]:
                audio_path = str(root / track["path"])
                if _relative_audio(root, audio_path):
                    playlist_files.append_to_playlist(mix["user_id"], mix["playlist_path"], audio_path)
            playlist_error = None
        except (OSError, playlist_files.PlaylistFileError):
            playlist_error = "The mix could not update its saved playlist."
        # If the user removed the playlist, leave it removed. Playback is
        # independent of the saved file and can continue with the accepted picks.
        synced = len(deliveries)

    if settled or synced != mix["playlist_synced"]:
        with db_conn() as conn:
            conn.execute(
                "UPDATE similar_mixes SET status = ?, playlist_synced = ?, playlist_error = ? WHERE id = ?",
                ("settled" if settled else "pending", synced, playlist_error, mix["id"]),
            )
            conn.commit()


def reconcile_pending() -> None:
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        mixes = conn.execute(
            "SELECT * FROM similar_mixes WHERE status = 'pending' ORDER BY bulk_import_id IS NULL, created_at"
        ).fetchall()
    for mix in mixes:
        try:
            if not _account_allows_acquisition(mix):
                with db_conn() as conn:
                    conn.execute("UPDATE similar_mixes SET status = 'settled' WHERE id = ?", (mix["id"],))
                    conn.commit()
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
                    if not linked:
                        _deliver(mix, True, [])
        except Exception as exc:
            print(f"Mix {mix['id']} reconciliation failed: {type(exc).__name__}")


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
            _started = True
            spawn_daemon_thread(_run)
