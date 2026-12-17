"""
MusicGrabber - Cast links

A speaker or TV the player casts to (DLNA/UPnP) fetches the track itself, and it
cannot send a login: no header, no cookie. So the player asks for a cast link,
an address that is its own credential, and hands that to the speaker instead.

Each link is scoped as tightly as it can be: one track, read only, for the
account that asked, for six hours at most (a paused speaker may pick the track
up again much later), and revoked when the player stops casting. The token is
in the path, never the query string, and 256 random bits long. It is still a
secret in a URL, so it can end up in a proxy's access log; the scope is what
makes that tolerable.
"""

import secrets

from core.db import db_conn

TTL_SECONDS = 6 * 60 * 60


def create(user_id: str | None, path: str, quality: str = "", transcode: bool = False) -> str:
    """A new link's token for one library-relative path the caller has already vetted."""
    token = secrets.token_urlsafe(32)
    with db_conn() as conn:
        conn.execute("DELETE FROM cast_links WHERE expires_at <= datetime('now')")
        conn.execute(
            "INSERT INTO cast_links (token, user_id, path, quality, transcode, expires_at) "
            "VALUES (?, ?, ?, ?, ?, datetime('now', '+' || ? || ' seconds'))",
            (token, user_id, path, quality, 1 if transcode else 0, str(TTL_SECONDS)),
        )
        conn.commit()
    return token


def resolve(token: str) -> dict | None:
    """What a live link serves: user_id, path, quality and transcode. None if unknown or expired."""
    if not token:
        return None
    with db_conn() as conn:
        row = conn.execute(
            "SELECT user_id, path, quality, transcode FROM cast_links "
            "WHERE token = ? AND expires_at > datetime('now')",
            (token,),
        ).fetchone()
    if row is None:
        return None
    return {"user_id": row[0], "path": row[1], "quality": row[2] or "", "transcode": bool(row[3])}


def revoke(user_id: str | None, token: str | None = None) -> int:
    """End one of the caller's links, or all of them; how many went."""
    with db_conn() as conn:
        if token:
            cursor = conn.execute("DELETE FROM cast_links WHERE token = ? AND user_id IS ?", (token, user_id))
        else:
            cursor = conn.execute("DELETE FROM cast_links WHERE user_id IS ?", (user_id,))
        conn.commit()
        return cursor.rowcount
