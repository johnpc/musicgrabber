"""Where each account left off listening, so another player can carry on.

One row per account, written by whichever player was used last: the track, how far
in, and the queue around it. Players read it when they open and offer to carry on;
nothing here starts any music by itself.
"""

import json
import time

from core.db import db_conn


def _key(user_id: str | None) -> str:
    return user_id or ""


def save(user_id: str | None, *, device_id: str, device: str, path: str, position_ms: int,
         queue: list[str] | None, index: int) -> None:
    """Record where this account is. A None queue keeps the queue already stored."""
    with db_conn() as conn:
        if queue is None:
            row = conn.execute("SELECT queue, queue_index FROM player_resume WHERE user_key = ?", (_key(user_id),)).fetchone()
            stored, index = (row[0], row[1]) if row else ("[]", 0)
        else:
            stored = json.dumps(queue)
        conn.execute(
            """INSERT INTO player_resume (user_key, device_id, device, path, position_ms, queue, queue_index, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_key) DO UPDATE SET
                   device_id = excluded.device_id, device = excluded.device, path = excluded.path,
                   position_ms = excluded.position_ms, queue = excluded.queue,
                   queue_index = excluded.queue_index, updated_at = excluded.updated_at""",
            (_key(user_id), device_id, device, path, position_ms, stored, index, time.time()),
        )
        conn.commit()


def load(user_id: str | None) -> dict | None:
    """The account's last saved place, or None if no player has saved one."""
    with db_conn() as conn:
        row = conn.execute(
            "SELECT device_id, device, path, position_ms, queue, queue_index, updated_at FROM player_resume WHERE user_key = ?",
            (_key(user_id),),
        ).fetchone()
    if not row:
        return None
    try:
        queue = [p for p in json.loads(row[4]) if isinstance(p, str)]
    except (TypeError, ValueError):
        queue = []
    return {
        "device_id": row[0], "device": row[1], "path": row[2], "position_ms": row[3],
        "queue": queue, "index": row[5], "updated_at": row[6],
    }
