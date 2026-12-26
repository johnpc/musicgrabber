"""Names scraped out of HTML arrive decoded, or not at all.

Tidal's API timed out, its embed fallback scraped the page, and the page said
"Guess I&#39;m Fallin In Love". Stored as it came, that hashed differently from
the "Guess I'm Fallin In Love" the playlist had held since May, so the track
grew an undecoded twin, got downloaded again, and then failed its own match
check against the file that came down. Five tracks did this in one refresh.

Now the playlist and album funnels decode whatever any importer hands over,
the match check decodes what was stored before that, and migration 31 folds
the stored twins back into the rows they were copies of.

Real schema via db.init_db() against a throwaway database; no network.
"""

import os
import queue
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import platforms
from core import db
from core.utils import hash_track
from downloads.checks import _watched_track_matches_expected
from ingest import watched_playlists as wp
from platforms.base import Platform


def test_the_match_check_reads_through_an_entity():
    assert _watched_track_matches_expected(
        "Spoon", "Guess I&#39;m Fallin In Love", "Spoon", "Guess I'm Fallin in Love"
    )
    assert _watched_track_matches_expected("Mumford &amp; Sons", "Rushmere", "Mumford & Sons", "Rushmere")
    assert not _watched_track_matches_expected(
        "Spoon", "Guess I&#39;m Fallin In Love", "Spoon", "The Underdog"
    )


def test_every_playlist_importer_comes_out_decoded(monkeypatch):
    def reader(url, user_id):
        return ([("Mumford &amp; Sons", "Rushmere"), ("Spoon", "Guess I&#39;m Fallin In Love")],
                "Indie &amp; Party Hits", None, [None, None])

    monkeypatch.setitem(platforms.PLATFORMS, "scrapey", Platform("scrapey", read_playlist=reader))
    tracks, name, warning, video_ids, partial = wp.fetch_playlist_tracks("https://example.test/pl", "scrapey")
    assert tracks == [("Mumford & Sons", "Rushmere"), ("Spoon", "Guess I'm Fallin In Love")]
    assert name == "Indie & Party Hits"
    assert video_ids == [None, None]
    assert partial is False


def test_album_names_come_out_decoded(monkeypatch):
    def parse(url):
        return {"id": "1", "artist": "Mumford &amp; Sons", "album": "Sigh No More"} if "decode-me" in url else None

    monkeypatch.setattr(platforms, "PLATFORMS", {"scrapey": Platform("scrapey", parse_album=parse)})
    assert platforms.parse_album("https://example.test/decode-me") == {
        "service": "scrapey", "id": "1", "artist": "Mumford & Sons", "album": "Sigh No More",
    }


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "entities.db")
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=db._DB_POOL_SIZE))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    return db.db_conn


def test_upgrading_folds_undecoded_twins_into_the_real_rows(fresh_db):
    with fresh_db() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, url, name, platform, sync_mode, last_checked, enabled)
               VALUES ('pl', 'https://tidal.com/playlist/x', 'Rock &amp; Roll', 'tidal', 'mirror',
                       '2026-11-16 21:52:48', 1)"""
        )
        conn.execute(
            """INSERT INTO watched_playlists (id, url, name, platform, last_checked, enabled)
               VALUES ('clean', 'https://tidal.com/playlist/y', 'Clean', 'tidal', '2026-11-16 21:52:48', 1)"""
        )
        rows = [
            # The real row since May, which the same refresh then marked as gone
            # upstream, and the twin the embed fallback added in its place.
            ("pl", "Spoon", "Guess I'm Fallin In Love", "2026-05-17 19:00:18", "2026-11-16 21:52:48"),
            ("pl", "Spoon", "Guess I&#39;m Fallin In Love", None, None),
            # No real row to fold into: this one just gets its name fixed.
            ("pl", "Mumford &amp; Sons", "Rushmere", "2026-05-17 18:59:09", None),
            # Nothing to decode; left exactly as it was.
            ("pl", "Blur", "Song 2", None, None),
            ("clean", "Pulp", "Common People", None, None),
        ]
        for playlist_id, artist, title, downloaded, removed in rows:
            conn.execute(
                """INSERT INTO watched_playlist_tracks
                   (playlist_id, track_hash, artist, title, downloaded_at, removed_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (playlist_id, hash_track(artist, title), artist, title, downloaded, removed),
            )
        conn.execute("UPDATE settings SET value = '30' WHERE key = 'db_version'")
        conn.commit()

    db.init_db()

    with fresh_db() as conn:
        left = sorted(conn.execute(
            "SELECT track_hash, artist, title, downloaded_at, removed_at FROM watched_playlist_tracks WHERE playlist_id = 'pl'"
        ).fetchall())
        playlists = {row[0]: row[1:] for row in conn.execute("SELECT id, name, last_checked FROM watched_playlists")}
    assert left == sorted([
        # Back in the playlist, so back in the mirror's M3U.
        (hash_track("Spoon", "Guess I'm Fallin In Love"), "Spoon", "Guess I'm Fallin In Love", "2026-05-17 19:00:18", None),
        (hash_track("Mumford & Sons", "Rushmere"), "Mumford & Sons", "Rushmere", "2026-05-17 18:59:09", None),
        (hash_track("Blur", "Song 2"), "Blur", "Song 2", None, None),
    ])
    # The playlist it touched is due at once, to rebuild its M3U; the other is left be.
    assert playlists == {"pl": ("Rock & Roll", None), "clean": ("Clean", "2026-11-16 21:52:48")}
