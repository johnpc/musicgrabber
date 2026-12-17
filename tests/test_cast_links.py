"""Cast links: a speaker plays one track by a link that is its own credential, and nothing else."""

import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import middleware
from test_player import RIGHT_HERE, SONG_2, client, library  # noqa: F401  (fixtures)


@pytest.fixture
def links(tmp_path, monkeypatch):
    from library import cast_links

    db = tmp_path / "cast.db"
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE cast_links (token TEXT PRIMARY KEY, user_id TEXT, path TEXT NOT NULL,
            quality TEXT NOT NULL DEFAULT '', transcode INTEGER NOT NULL DEFAULT 0, expires_at TIMESTAMP NOT NULL)""")

    @contextmanager
    def conn():
        connection = sqlite3.connect(db)
        try:
            yield connection
        finally:
            connection.close()
    monkeypatch.setattr(cast_links, "db_conn", conn)
    return db


def _link(client, path=RIGHT_HERE, **extra):
    r = client.post("/api/player/cast-link", json={"path": path, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_cast_link_plays_its_track_with_ranges_and_dlna_headers(library, client, links):
    made = _link(client)
    assert made["url"].startswith("api/player/cast/") and made["url"].endswith(".flac")
    assert made["expires_in"] == 6 * 60 * 60 and made["mime"] == "audio/flac"
    r = client.get("/" + made["url"], headers={"Range": "bytes=0-5"})
    assert r.status_code == 206 and r.content == b"audio:"
    assert r.headers["transferMode.dlna.org"] == "Streaming"
    assert r.headers["content-type"] == "audio/flac"
    assert client.head("/" + made["url"]).status_code == 200


def test_the_link_needs_no_login_but_everything_else_still_does(library, client, links, monkeypatch):
    made = _link(client)
    monkeypatch.setattr(middleware, "_check_users_exist", lambda: True)
    assert client.get("/" + made["url"]).status_code == 200
    assert client.get("/api/player/stream", params={"path": RIGHT_HERE}).status_code == 401
    assert client.post("/api/player/cast-link", json={"path": RIGHT_HERE}).status_code == 401
    assert client.get("/api/player/cast/").status_code in (401, 404)


def test_an_unknown_expired_or_revoked_link_is_a_404(library, client, links):
    made = _link(client)
    assert client.get("/api/player/cast/not-a-token/x.flac").status_code == 404
    with sqlite3.connect(links) as conn:
        conn.execute("UPDATE cast_links SET expires_at = datetime('now', '-1 second')")
    assert client.get("/" + made["url"]).status_code == 404
    again = _link(client)
    assert client.delete("/api/player/cast-link").json() == {"revoked": 1}  # the expired one was swept
    assert client.get("/" + again["url"]).status_code == 404


def test_only_an_indexed_track_gets_a_link(library, client, links):
    (library / "Singles" / "Blur" / "Sneaky.flac").write_bytes(b"shh")
    for path in ("Singles/Blur/Sneaky.flac", "../index.db", "notes.txt"):
        assert client.post("/api/player/cast-link", json={"path": path}).status_code in (400, 404), path
    assert client.post("/api/player/cast-link", json={"path": SONG_2, "quality": "loud"}).status_code == 400
