"""
MusicGrabber - Play history

What the native player has actually played, per account: our own scrobbles,
kept here so "what do I listen to" has an answer that does not depend on
ListenBrainz feeling well that week.

A play is recorded once, when the listener has heard enough of the track to
have meant it: the Last.fm rule, half the track or four minutes, and nothing
under thirty seconds long. The tags are copied in at the time, so the history
still reads properly after a file is renamed, upgraded, or binned.
"""

import sqlite3
from datetime import datetime, timezone

from core.db import db_conn
from library.library_index import _tag_keys

MIN_TRACK_SECONDS = 30.0
ENOUGH_SECONDS = 240.0
# A second report of the same file this soon is a retry or a double click.
_REPEAT_WINDOW_SECONDS = 30


def counts_as_played(duration: float, listened: float) -> bool:
    """Whether hearing `listened` seconds of a `duration`-second track is a play."""
    if duration <= MIN_TRACK_SECONDS:
        return False
    return listened >= min(ENOUGH_SECONDS, duration / 2)


def record(user_id: str | None, track: dict, listened: float, player: str = "native",
           played_at: float | None = None) -> bool:
    """Write one play. False when it was already written a moment ago.

    played_at (seconds since the epoch) backdates a play heard offline; the
    duplicate check then looks around that moment instead of now, so a play
    the phone sent twice (the reply lost on a bad signal) is still one play."""
    stamp = (datetime.fromtimestamp(played_at, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
             if played_at is not None else None)
    window = _REPEAT_WINDOW_SECONDS
    with db_conn() as conn:
        # Check and insert in one statement so two tabs replaying the same
        # outbox cannot both write the play and pass it on to scrobbling.
        inserted = conn.execute(
            """INSERT INTO plays (user_id, relative_path, artist, title, album,
                                  duration, listened_seconds, player, played_at)
               SELECT ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP)
               WHERE NOT EXISTS (
                   SELECT 1 FROM plays WHERE user_id IS ? AND relative_path = ?
                   AND played_at >= datetime(?, ?) AND played_at <= datetime(?, ?)
               )""",
            (user_id, track["path"], track.get("artist") or "", track.get("title") or "",
             track.get("album") or "", float(track.get("duration") or 0.0),
             float(listened), player, stamp, user_id, track["path"],
             stamp or "now", f"-{window} seconds", stamp or "now", f"+{window} seconds"),
        ).rowcount
        conn.commit()
    return inserted == 1


def recent(user_id: str | None, limit: int = 100) -> list[dict]:
    """The latest plays, newest first."""
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT relative_path AS path, artist, title, album, duration, played_at
               FROM plays WHERE user_id IS ? ORDER BY played_at DESC, id DESC LIMIT ?""",
            (user_id, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def between(user_id: str | None, since: datetime, until: datetime, limit: int = 1000) -> list[dict]:
    """Plays heard from `since` up to (not including) `until`, oldest first: an
    evening in the order it happened. Both are aware datetimes; the table keeps UTC."""
    utc = lambda moment: moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT relative_path AS path, artist, title, album, duration, played_at
               FROM plays WHERE user_id IS ? AND played_at >= ? AND played_at < ?
               ORDER BY played_at, id LIMIT ?""",
            (user_id, utc(since), utc(until), limit),
        ).fetchall()
    return [dict(row) for row in rows]


def _since(days: int) -> tuple[str, tuple]:
    if days > 0:
        return "AND played_at >= datetime('now', ?)", (f"-{int(days)} days",)
    return "", ()


def listen_key(path: str, artist: str | None = None, title: str | None = None) -> tuple[str, str] | str:
    """Match the same tagged recording after a move, or use its exact path."""
    artist_key, title_key = _tag_keys(artist, title)
    if artist_key and title_key:
        return artist_key, title_key
    return path


def listen_stats(user_id: str | None) -> dict[tuple[str, str] | str, tuple[int, str]]:
    """Local 90-day play counts and all-time latest UTC timestamps by listen key.

    A recording heard only before the window has a count of zero. A recording
    with no plays has no entry.
    """
    stats = {}
    with db_conn() as conn:
        rows = conn.execute(
            """SELECT relative_path, artist, title,
                       SUM(played_at >= datetime('now', '-90 days')), MAX(played_at)
               FROM plays WHERE user_id IS ? AND played_at IS NOT NULL
               GROUP BY relative_path, artist, title""",
            (user_id,),
        ).fetchall()
    for path, artist, title, plays, last_played in rows:
        key = listen_key(path, artist, title)
        prior_plays, prior_latest = stats.get(key, (0, last_played))
        stats[key] = (prior_plays + plays, max(prior_latest, last_played))
    return stats


def top_tracks(user_id: str | None, days: int = 0, limit: int = 100) -> list[dict]:
    """Most-played tracks, by artist and title so a moved or upgraded file keeps
    its count. `path` is wherever it was last played from. days=0 is all time."""
    clause, params = _since(days)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""SELECT relative_path AS path, artist, title, album, duration,
                       COUNT(*) AS plays, MAX(played_at) AS last_played
                FROM (SELECT * FROM plays WHERE user_id IS ? {clause} ORDER BY played_at)
                GROUP BY CASE WHEN artist != '' AND title != ''
                              THEN lower(artist) || char(31) || lower(title)
                              ELSE relative_path END
                ORDER BY plays DESC, last_played DESC LIMIT ?""",
            (user_id, *params, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def top_artists(user_id: str | None, days: int = 0, limit: int = 50) -> list[dict]:
    """Most-played artists: the raw material for suggesting more of the same."""
    clause, params = _since(days)
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""SELECT MAX(artist) AS artist, COUNT(*) AS plays,
                       COUNT(DISTINCT lower(title)) AS tracks, MAX(played_at) AS last_played
                FROM plays WHERE user_id IS ? AND artist != '' {clause}
                GROUP BY lower(artist) ORDER BY plays DESC, last_played DESC LIMIT ?""",
            (user_id, *params, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def clear(user_id: str | None) -> int:
    with db_conn() as conn:
        deleted = conn.execute("DELETE FROM plays WHERE user_id IS ?", (user_id,)).rowcount
        conn.commit()
    return deleted
