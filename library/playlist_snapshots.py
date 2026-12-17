"""
MusicGrabber - Playlist snapshots

Earlier versions of a watched playlist, so last week's Daily Jams or the order
a mirrored playlist used to have can be played again after a refresh moves on.

Just before a watched playlist's M3U is rewritten, what the file held is kept,
but only when the rewrite drops a track or changes the order. New downloads
landing in the list add tracks without taking any away, and a version per
download would push the interesting ones out within a day.

Ordinary playlists get the same when someone saves an edit (playlist_id is
NULL for those), and always when a phone settles a conflict with its offline
copy: that is the recovery bin for a playlist edited in two places at once.

Versions live in the database as library-relative paths, never as files, so a
media server scanning the library does not find a drawer full of extra
playlists. The newest KEEP per playlist file are kept.
"""

import json
import os
import sqlite3
from pathlib import Path

from core.constants import MUSIC_DIR
from core.db import db_conn
from core.settings import get_setting

KEEP = 30


def entries(text: str) -> list[str]:
    """The track lines of an M3U, in order: everything that is not blank or a # line."""
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def _kept_in_order(old: list[str], new: list[str]) -> bool:
    """True when every old entry is still in new, in the same order (extras allowed)."""
    remaining = iter(new)
    return all(entry in remaining for entry in old)


def _music_root(user_id: str | None) -> Path:
    return Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))


def _library_relative(entry: str, m3u_dir: Path, root: Path) -> str | None:
    """An M3U line as a path beneath the music folder, or None for anything outside it."""
    target = Path(os.path.normpath(m3u_dir / entry))
    try:
        return target.relative_to(os.path.normpath(root)).as_posix()
    except ValueError:
        return None


def keep_outgoing(playlist_id: str | None, user_id: str | None, m3u_path: Path, new_entries: list[str],
                  *, always: bool = False, m3u_rel: str | None = None) -> bool:
    """Keep what m3u_path holds now if writing new_entries would drop or reorder any of it.

    Called just before a write: by the watched playlist rebuild (with its id), and
    by a saved edit to an ordinary playlist (id None, and `always` when a phone is
    settling a conflict, so even an addition keeps what was there). Unchanged
    files are never kept. Never raises: a version not kept is a shame, a write
    that fails over it is a bug."""
    try:
        if not m3u_path.is_file():
            return False
        old = entries(m3u_path.read_text(encoding="utf-8", errors="replace"))
        if not old or old == new_entries or (not always and _kept_in_order(old, new_entries)):
            return False
        root = _music_root(user_id)
        paths = [rel for rel in (_library_relative(entry, m3u_path.parent, root) for entry in old) if rel]
        m3u_rel = m3u_rel or _library_relative(str(m3u_path), m3u_path.parent, root)
        if not paths or not m3u_rel:
            return False
        with db_conn() as conn:
            conn.execute(
                """INSERT INTO watched_playlist_snapshots (playlist_id, user_id, m3u_path, name, paths)
                   VALUES (?, ?, ?, ?, ?)""",
                (playlist_id, user_id, m3u_rel, m3u_path.stem, json.dumps(paths)),
            )
            # Only the newest KEEP of this file; older ones go.
            conn.execute(
                """DELETE FROM watched_playlist_snapshots
                   WHERE user_id IS ? AND m3u_path = ? AND id NOT IN (
                       SELECT id FROM watched_playlist_snapshots
                       WHERE user_id IS ? AND m3u_path = ?
                       ORDER BY taken_at DESC, id DESC LIMIT ?)""",
                (user_id, m3u_rel, user_id, m3u_rel, KEEP),
            )
            conn.commit()
        print(f"Kept the earlier version of '{m3u_path.stem}' ({len(paths)} tracks)")
        return True
    except Exception as e:
        print(f"Could not keep the earlier version of '{m3u_path.name}': {type(e).__name__}: {e}")
        return False


def counts(user_id: str | None) -> dict[str, int]:
    """How many earlier versions each playlist file has, keyed by its library-relative path.

    An extra on the Playlists list, so a failure here leaves the counts off
    rather than taking the list down with it."""
    try:
        with db_conn() as conn:
            rows = conn.execute(
                "SELECT m3u_path, COUNT(*) FROM watched_playlist_snapshots WHERE user_id IS ? GROUP BY m3u_path",
                (user_id,),
            ).fetchall()
    except Exception as e:
        print(f"Could not count earlier playlist versions: {type(e).__name__}: {e}")
        return {}
    return {path: count for path, count in rows}


def versions(user_id: str | None, m3u_path: str) -> list[dict]:
    """The earlier versions of one playlist file, newest first, without their tracks."""
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT id, name, taken_at, paths FROM watched_playlist_snapshots
               WHERE user_id IS ? AND m3u_path = ? ORDER BY taken_at DESC, id DESC""",
            (user_id, m3u_path),
        ).fetchall()
    return [{"id": row["id"], "name": row["name"], "taken_at": row["taken_at"],
             "entries": len(json.loads(row["paths"]))} for row in rows]


def get(user_id: str | None, snapshot_id: int) -> dict | None:
    """One earlier version with its paths, or None if it is not this account's."""
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """SELECT id, name, m3u_path, taken_at, paths FROM watched_playlist_snapshots
               WHERE id = ? AND user_id IS ?""",
            (snapshot_id, user_id),
        ).fetchone()
    if not row:
        return None
    return {**dict(row), "paths": json.loads(row["paths"])}
