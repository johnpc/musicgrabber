"""A playlist's own track lengths, carried from the read to the finished file.

A playlist states exactly how long the version you saved runs. These pin down
that the length survives every hop (importer, watched playlist row, bulk import
row, search, ranking, job), that it goes by position rather than by name, and
that it is held to far tighter bands than a MusicBrainz guess.

Real schema via db.init_db() where a database is involved; no server, no network.
"""

import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db
from platforms.base import PlaylistRead, read_lengths, read_scraped, with_details
from toolkit.scoring import parse_duration_string, positive_seconds


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    """A real MusicGrabber schema on a throwaway file, with a cold pool."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "lengths.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    return db.db_conn


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value,scale,expected", [
    (214.789, 1, 214.789),
    (214, 1, 214),
    (214789, 1000, 214.789),
    (None, 1, None),
    (0, 1, None),
    (-5, 1, None),
    ("214", 1, None),
    ("x", 1, None),
    (True, 1, None),
    (float("nan"), 1, None),
    (float("inf"), 1, None),
])
def test_positive_seconds_only_believes_a_positive_number(value, scale, expected):
    assert positive_seconds(value, scale=scale) == expected


@pytest.mark.parametrize("text,expected", [
    ("3:34", 214),
    ("1:02:03", 3723),
    ("0:00", None),
    ("", None),
    (None, None),
    (214, None),
    ("soon", None),
    ("1:2:3:4", None),
])
def test_parse_duration_string(text, expected):
    assert parse_duration_string(text) == expected


def test_lengths_go_by_position_not_by_name():
    """An artist with " - " in the name splits differently from the item's own
    artist and title, but the length is the same track's all the same."""
    read = read_scraped({
        "tracks": ["Earth, Wind & Fire - Live - September", "Blur - Song 2"],
        "items": [
            {"artist": "Earth, Wind & Fire - Live", "title": "September", "duration_seconds": 215.4},
            {"artist": "Blur", "title": "Song 2", "duration_seconds": None},
        ],
        "playlist_name": "Mix",
    })

    assert read.tracks[0] == ("Earth, Wind & Fire", "Live - September")
    assert read_lengths(read) == [215.4, None]


def test_misaligned_or_missing_details_give_no_lengths_at_all():
    plain = PlaylistRead([("A", "One"), ("B", "Two")], "Mix", None, [None, None])
    short = with_details(plain, [{"duration_seconds": 100}])

    assert read_lengths(plain) == [None, None]
    assert read_lengths(short) == [None, None]
    # A plain tuple standing in for a read still answers.
    assert read_lengths(([("A", "One")], "Mix", None, [None])) == [None]


# ---------------------------------------------------------------------------
# Search scoring
# ---------------------------------------------------------------------------

def test_playlist_bands_are_far_tighter_than_musicbrainz():
    from search import engine as search

    results = [
        {"video_id": "exact", "duration": "4:00", "relevance_score": 100},
        {"video_id": "close", "duration": "4:06", "relevance_score": 100},
        {"video_id": "plausible", "duration": "4:15", "relevance_score": 100},
        {"video_id": "off", "duration": "4:50", "relevance_score": 100},
        {"video_id": "live", "duration": "6:10", "relevance_score": 100},
        {"video_id": "unknown", "duration": "", "relevance_score": 100},
    ]
    search._apply_playlist_duration_scores(results, 240.0)

    scores = {r["video_id"]: r["relevance_score"] for r in results}
    assert scores == {"exact": 160, "close": 130, "plausible": 100, "off": 40, "live": 10, "unknown": 100}
    assert "playlist_duration=+60" in results[0]["score_breakdown"]
    assert "score_breakdown" not in results[2] and "score_breakdown" not in results[5]


def test_a_playlist_length_replaces_the_musicbrainz_lookup(monkeypatch):
    """Not asked, so a "live" title (which MusicBrainz skips) is scored too, at once."""
    from search import engine as search
    from source_fakes import like

    def quick(_query, limit):
        return [
            {"video_id": "studio", "source": "jiosaavn", "duration": "5:55", "relevance_score": 190},
            {"video_id": "other", "source": "jiosaavn", "duration": "3:38", "relevance_score": 200},
        ]

    asked = []
    monkeypatch.setattr(search, "get_setting_int", lambda *_a, **_k: 1)
    with search._SOURCE_SEARCH_SLOTS_LOCK:
        search._SOURCE_SEARCH_SLOTS.clear()
    monkeypatch.setattr(search, "_enabled_sources", lambda include_slow=False: {"jiosaavn": like("jiosaavn", search=quick)})
    monkeypatch.setattr(search, "_apply_blacklist_filter", lambda items, source=None: items)
    monkeypatch.setattr(search, "_mb_duration_lookup", lambda query: asked.append(query) or 214.0)
    monkeypatch.setattr(search, "_mb_album_lookup", lambda query: None)
    monkeypatch.setattr(search.servicecheck, "record_search_success", lambda source: None)

    events = list(search._search_all_events(
        "Queen - Bohemian Rhapsody (Live)", 10, enforce_availability=False,
        expected_duration_secs=355.0,
    ))

    with search._SOURCE_SEARCH_SLOTS_LOCK:
        search._SOURCE_SEARCH_SLOTS.clear()
    assert asked == []
    assert "rescore" not in [e["type"] for e in events]
    batch = next(e for e in events if e["type"] == "source" and e["status"] == "done")["results"]
    assert {r["video_id"]: r["relevance_score"] for r in batch} == {"studio": 250, "other": 110}


def test_the_automated_cache_keeps_different_lengths_apart(monkeypatch):
    from search import engine as search

    monkeypatch.setattr(search, "_enabled_sources", lambda include_slow=False: {})
    key = search._automated_search_cache_key

    assert key("A - B", 10, None, False, True, 240.4) != key("A - B", 10, None, False, True, 240.2)
    assert key("A - B", 10, None, False, True, 240.4) != key("A - B", 10, None, False, True, 300.0)
    assert key("A - B", 10, None, False, True, None) != key("A - B", 10, None, False, True, 240.0)


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------

def _candidate(source, video_id, quality, duration):
    return {"source": source, "video_id": video_id, "quality": quality, "duration": duration,
            "relevance_score": 80, "title": "Artist - Track", "artist": "Artist", "channel": "Artist"}


def test_a_lossless_wrong_length_sorts_after_a_lossy_right_one():
    from ingest import acquisition

    candidates = [
        _candidate("monochrome", "flac-live", "LOSSLESS", "6:10"),
        _candidate("jiosaavn", "mp3-studio", "320kbps", "4:01"),
    ]

    ranked, _ = acquisition.rank_automatic_candidates(candidates, "Artist", "Track", expected_seconds=240.0)
    assert [c["video_id"] for c in ranked] == ["mp3-studio", "flac-live"], "kept, but only as a last resort"

    ranked, _ = acquisition.rank_automatic_candidates(candidates, "Artist", "Track")
    assert [c["video_id"] for c in ranked] == ["flac-live", "mp3-studio"], "no length, no change"


def test_a_candidate_that_does_not_say_how_long_it_is_keeps_its_place():
    from ingest import acquisition

    candidates = [
        _candidate("monochrome", "flac-unknown", "LOSSLESS", ""),
        _candidate("jiosaavn", "mp3-studio", "320kbps", "4:01"),
    ]

    ranked, _ = acquisition.rank_automatic_candidates(candidates, "Artist", "Track", expected_seconds=240.0)
    assert [c["video_id"] for c in ranked] == ["flac-unknown", "mp3-studio"]


# ---------------------------------------------------------------------------
# The post-download check
# ---------------------------------------------------------------------------

def _jobs_table(monkeypatch, rows, with_column=True):
    from downloads import checks

    conn = sqlite3.connect(":memory:")
    if with_column:
        conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, search_token TEXT, playlist_duration_secs REAL)")
        conn.executemany("INSERT INTO jobs VALUES (?, ?, ?)", rows)
    else:
        conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, search_token TEXT)")
        conn.executemany("INSERT INTO jobs VALUES (?, ?)", [row[:2] for row in rows])

    @contextmanager
    def fake_db_conn():
        yield conn

    monkeypatch.setattr(checks, "db_conn", fake_db_conn)
    return checks


@pytest.mark.parametrize("actual,ok", [
    (240.0, True),
    (243.9, True),     # inside max(4s, 3%) = 7.2s
    (247.0, True),
    (248.0, False),    # a live take 8s longer: inside MusicBrainz's 10%, not inside this
    (232.5, False),
])
def test_a_file_is_held_to_the_playlist_length(monkeypatch, actual, ok):
    checks = _jobs_table(monkeypatch, [("auto", None, 240.0)])

    passed, reason = checks._check_duration_against_playlist(actual, 240.0, "Artist", "Song", job_id="auto")

    assert passed is ok
    assert bool(reason) is (not ok)
    if not ok:
        assert "the playlist says 240s" in reason


def test_a_short_track_still_gets_a_few_seconds_either_way(monkeypatch):
    checks = _jobs_table(monkeypatch, [("auto", None, 90.0)])
    assert checks._check_duration_against_playlist(93.9, 90.0, "A", "B", job_id="auto")[0] is True
    assert checks._check_duration_against_playlist(94.5, 90.0, "A", "B", job_id="auto")[0] is False


def test_a_hand_picked_result_is_kept_whatever_its_length(monkeypatch):
    checks = _jobs_table(monkeypatch, [("manual", "server-token", 240.0)])
    assert checks._check_duration_against_playlist(420.0, 240.0, "A", "B", job_id="manual") == (True, "")


def test_the_job_s_playlist_length_is_read_back_and_tolerates_an_old_table(monkeypatch):
    checks = _jobs_table(monkeypatch, [("with", None, 240.5), ("without", None, None)])
    assert checks.job_playlist_duration("with") == 240.5
    assert checks.job_playlist_duration("without") is None
    assert checks.job_playlist_duration(None) is None

    checks = _jobs_table(monkeypatch, [("old", None, None)], with_column=False)
    assert checks.job_playlist_duration("old") is None


# ---------------------------------------------------------------------------
# Storage: bulk import rows, the manual import route, watched playlists
# ---------------------------------------------------------------------------

def test_start_bulk_import_stores_each_track_s_length(fresh_db, monkeypatch):
    from ingest import acquisition, bulk_import

    monkeypatch.setattr(acquisition, "db_conn", db.db_conn)
    monkeypatch.setattr(bulk_import, "db_conn", db.db_conn)
    monkeypatch.setattr(bulk_import, "spawn_daemon_thread", lambda *a, **k: None)

    import_id = bulk_import.start_bulk_import_for_tracks(
        [("Blur", "Song 2"), ("Pulp", "Common People"), ("Oasis", "Live Forever")],
        convert_audio=False,
        track_seconds=[121.5, "nonsense"],  # short, and the second is rubbish
    )

    with fresh_db() as conn:
        rows = conn.execute(
            "SELECT song, playlist_seconds FROM bulk_import_tracks WHERE import_id = ? ORDER BY line_num",
            (import_id,),
        ).fetchall()
    assert [tuple(r) for r in rows] == [("Song 2", 121.5), ("Common People", None), ("Live Forever", None)]


def test_the_manual_import_route_matches_lengths_and_lyrics_ratings_by_line_text(fresh_db, monkeypatch):
    """A line the server drops must not shift every later length onto the wrong song."""
    from core.models import AsyncBulkImportRequest
    from routes import bulk

    monkeypatch.setattr(bulk, "spawn_daemon_thread", lambda *a, **k: None)
    monkeypatch.setattr(bulk, "_enforce_peon_format", lambda *a, **k: None)
    body = AsyncBulkImportRequest(
        songs="Blur - Song 2\nthis line has no separator\nPulp - Common People\nOasis - Live Forever",
        playlist_durations={"Blur - Song 2": 121.0, "Pulp - Common People": 251.5, "Oasis - Live Forever": None},
        playlist_explicit={"Blur - Song 2": False, "Pulp - Common People": True},
    )
    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))

    response = bulk.bulk_import_async(body, request)

    with fresh_db() as conn:
        rows = conn.execute(
            "SELECT song, playlist_seconds, playlist_explicit FROM bulk_import_tracks WHERE import_id = ? ORDER BY line_num",
            (response["import_id"],),
        ).fetchall()
    assert [tuple(r) for r in rows] == [("Song 2", 121.0, 0), ("Common People", 251.5, 1), ("Live Forever", None, None)]


def test_the_import_route_keeps_each_lines_stated_album(fresh_db, monkeypatch):
    from core.models import AsyncBulkImportRequest
    from routes import bulk

    monkeypatch.setattr(bulk, "spawn_daemon_thread", lambda *a, **k: None)
    monkeypatch.setattr(bulk, "_enforce_peon_format", lambda *a, **k: None)
    body = AsyncBulkImportRequest(
        songs="# a comment\nQueen - Under Pressure\nBlur - Song 2",
        track_albums={"Queen - Under Pressure": {"name": "Hot Space", "year": "1982"}},
    )

    response = bulk.bulk_import_async(body, SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True)))

    with fresh_db() as conn:
        rows = conn.execute(
            "SELECT song, stated_album FROM bulk_import_tracks WHERE import_id = ? ORDER BY line_num",
            (response["import_id"],),
        ).fetchall()
    assert [tuple(r) for r in rows] == [("Under Pressure", '{"name":"Hot Space","year":"1982"}'), ("Song 2", None)]


def test_the_manual_import_route_matches_youtube_ids_by_line_text(fresh_db, monkeypatch):
    """A blank, comment, or unparseable line must not hand a track its neighbour's video id."""
    from core.models import AsyncBulkImportRequest
    from routes import bulk

    monkeypatch.setattr(bulk, "spawn_daemon_thread", lambda *a, **k: None)
    monkeypatch.setattr(bulk, "_enforce_peon_format", lambda *a, **k: None)
    body = AsyncBulkImportRequest(
        songs=(
            "\n# a comment\nBlur - Song 2\n\nthis line has no separator\n"
            "Pulp - Common People\nOasis - Live Forever"
        ),
        original_youtube_video_ids={"Blur - Song 2": "idBLUR", "Pulp - Common People": "idPULP"},
    )
    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))

    response = bulk.bulk_import_async(body, request)

    with fresh_db() as conn:
        rows = conn.execute(
            "SELECT song, original_youtube_video_id FROM bulk_import_tracks WHERE import_id = ? ORDER BY line_num",
            (response["import_id"],),
        ).fetchall()
    assert [tuple(r) for r in rows] == [("Song 2", "idBLUR"), ("Common People", "idPULP"), ("Live Forever", None)]


def _seed_watched(db_conn):
    from ingest import watched_playlists as wp

    with db_conn() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, url, name, platform, sync_mode, make_m3u)
               VALUES ('pl1', 'https://example.test/pl', 'Britpop', 'spotify', 'append', 0)"""
        )
        for artist, title in [("Blur", "Song 2"), ("Pulp", "Common People")]:
            conn.execute(
                """INSERT INTO watched_playlist_tracks
                   (playlist_id, track_hash, artist, title, downloaded_at)
                   VALUES ('pl1', ?, ?, ?, datetime('now'))""",
                (wp.hash_track(artist, title), artist, title),
            )
        # Already knew its length from an earlier read; a refresh leaves it be.
        conn.execute(
            "UPDATE watched_playlist_tracks SET playlist_seconds = 250 WHERE title = 'Common People'"
        )
        conn.commit()


def test_adding_and_retrying_a_watched_track_use_the_saved_length(fresh_db, monkeypatch):
    from core.models import RetryMissingTrackRequest, WatchedPlaylistRequest
    from routes import watched_playlists

    read = read_scraped({
        "tracks": ["Artist - Other Credit - Track", "Artist - Other Credit - Track (Live)"],
        "items": [
            {"artist": "Artist - Other Credit", "title": "Track", "duration_seconds": 214.789},
            {"artist": "Artist - Other Credit", "title": "Track (Live)", "duration_seconds": 280.0},
        ],
        "playlist_name": "Mix",
    })
    queued = []
    monkeypatch.setattr(watched_playlists, "detect_playlist_platform", lambda url: ("spotify", "id"))
    monkeypatch.setattr(watched_playlists, "fetch_playlist_tracks", lambda *a, **kw: read)
    monkeypatch.setattr(watched_playlists, "wake_scheduler", lambda: None)
    monkeypatch.setattr(
        watched_playlists, "start_bulk_import_for_tracks",
        lambda tracks, *a, **kw: queued.append((tracks, kw["track_seconds"])) or "import01",
    )
    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))
    body = WatchedPlaylistRequest(url="https://open.spotify.com/playlist/id", convert_audio=False)

    added = watched_playlists.add_watched_playlist(body, request)
    artist, title = read.tracks[0]
    watched_playlists.retry_missing_track(added["id"], RetryMissingTrackRequest(artist=artist, title=title), request)

    with fresh_db() as conn:
        rows = conn.execute(
            "SELECT artist, title, playlist_seconds FROM watched_playlist_tracks WHERE playlist_id = ?",
            (added["id"],),
        ).fetchall()
    assert [tuple(row) for row in rows] == [(artist, title, 214.789)]
    assert queued == [([(artist, title)], [214.789])] * 2


def test_a_refresh_stores_new_lengths_and_backfills_old_rows(fresh_db, monkeypatch):
    from ingest import watched_playlists as wp

    _seed_watched(fresh_db)
    upstream = [
        ("Blur & Guest", "Song 2"), ("Pulp", "Common People"),
        ("Oasis", "Live Forever"), ("Oasis", "Live Forever (Live)"),
    ]
    read = with_details(
        PlaylistRead(upstream, "Britpop", None, [None] * len(upstream)),
        [{"artist": a, "title": t, "duration_seconds": s} for (a, t), s in zip(upstream, (121.0, 251.4, 276.4, 301.0))],
    )
    queued = {}
    monkeypatch.setattr(wp, "fetch_playlist_tracks", lambda *a, **kw: read)
    monkeypatch.setattr(wp, "start_bulk_import_for_tracks", lambda tracks, *a, **kw: queued.update(kw, tracks=tracks) or "imp")
    monkeypatch.setattr(wp, "_locate_local_track_file", lambda name, use_dir, artist, title, *a, **kw:
                        (title != "Common People", None))
    monkeypatch.setattr(wp, "_resolve_unresolved_watched_track", lambda *a, **kw: (False, None, "", ""))
    monkeypatch.setattr(wp, "_tag_track_comment", lambda *a, **kw: None)

    result = wp.refresh_watched_playlist("pl1")

    with fresh_db() as conn:
        lengths = dict(conn.execute(
            "SELECT title, playlist_seconds FROM watched_playlist_tracks WHERE playlist_id = 'pl1'"
        ).fetchall())
    assert lengths == {"Song 2": 121.0, "Common People": 250, "Live Forever": 276.4}
    assert "error" not in result
    assert queued["tracks"] == [("Oasis", "Live Forever"), ("Pulp", "Common People")]
    assert queued["track_seconds"] == [276.4, 250.0]


# ---------------------------------------------------------------------------
# Importers: each length lines up with its track, skips and duplicates included
# ---------------------------------------------------------------------------

def _ytdlp(stdout):
    return subprocess.CompletedProcess(args=["yt-dlp"], returncode=0, stdout=stdout, stderr=""), False


def test_youtube_reads_each_video_s_length(monkeypatch):
    from platforms import youtube

    lines = [
        {"playlist_title": "Britpop", "id": "aaa", "title": "Blur - Song 2", "channel": "Blur", "duration": 122.0},
        {"title": "no id, not a track"},
        {"id": "bbb", "title": "Pulp - Common People", "channel": "Pulp"},
    ]
    monkeypatch.setattr(youtube, "is_personalised_youtube_playlist", lambda *a, **k: False)
    monkeypatch.setattr(youtube, "_ytdlp_base_args", lambda **k: [])
    monkeypatch.setattr(youtube, "run_ytdlp_with_retries",
                        lambda *a, **k: _ytdlp("\n".join(json.dumps(line) for line in lines)))

    read = youtube._read_playlist("https://www.youtube.com/playlist?list=PLabc", None)

    assert len(read.tracks) == 2
    assert read_lengths(read) == [122.0, None]


def test_soundcloud_reads_each_track_s_length_and_skips_with_its_duplicate(monkeypatch):
    from platforms import soundcloud

    payload = {"title": "Set", "entries": [
        {"id": 1, "title": "Song 2", "uploader": "Blur", "duration": 121.6},
        {"id": 2, "title": "Song 2", "uploader": "Blur", "duration": 300},  # duplicate
        {"title": "no id"},
        {"id": 3, "title": "Common People", "uploader": "Pulp"},
    ]}
    monkeypatch.setattr(soundcloud, "run_ytdlp_with_retries", lambda *a, **k: _ytdlp(json.dumps(payload)))

    read = soundcloud._read_playlist("https://soundcloud.com/someone/sets/set", None)

    assert len(read.tracks) == 2
    assert read_lengths(read) == [121.6, None]


def test_tidal_reads_each_track_s_length_from_the_api(monkeypatch):
    from platforms import tidal

    items = [
        {"type": "track", "item": {"title": "Song 2", "artist": {"name": "Blur"}, "duration": 122}},
        {"type": "video", "item": {"title": "A Video", "artist": {"name": "Blur"}, "duration": 200}},
        {"type": "track", "item": {"title": "", "artist": {"name": "Nobody"}, "duration": 99}},
        {"type": "track", "item": {"title": "Common People", "artist": {"name": "Pulp"}}},
    ]

    def fake_api(path, params, probe_uuid):
        if path.endswith("/items"):
            return {"totalNumberOfItems": len(items), "items": items[params["offset"]:]}
        return {"title": "Britpop", "numberOfTracks": 2}

    monkeypatch.setattr(tidal, "_api_get", fake_api)

    result = tidal.fetch_tidal_playlist("uuid")

    assert result["tracks"] == ["Blur - Song 2", "Pulp - Common People"]
    assert [i["duration_seconds"] for i in result["items"]] == [122, None]


def test_tidal_s_embed_fallback_claims_no_lengths(monkeypatch):
    from platforms import tidal

    def dead(uuid, **_kw):
        raise tidal._ApiUnavailable("simulated outage")

    monkeypatch.setattr(tidal, "_fetch_playlist_via_api", dead)
    monkeypatch.setattr(tidal, "_fetch_html", lambda url: "")
    monkeypatch.setattr(tidal, "_extract_playlist_name", lambda html: "Britpop")
    monkeypatch.setattr(tidal, "_extract_tracks", lambda html: ["Blur - Song 2"])

    assert "items" not in tidal.fetch_tidal_playlist("uuid")


def test_apple_reads_each_song_s_length_in_milliseconds(monkeypatch):
    from platforms import apple

    payload = {"data": [
        {"attributes": {"artistName": "Blur", "name": "Song 2", "durationInMillis": 121500}},
        {"attributes": {"artistName": "", "name": "No Artist", "durationInMillis": 1000}},
        {"attributes": {"artistName": "Pulp", "name": "Common People"}},
    ]}
    monkeypatch.setattr(apple, "_fetch_json", lambda url, headers=None: payload)

    items = []
    tracks = apple._fetch_all_tracks("gb", "playlists", "pl.abc", "token", None, items=items)

    assert tracks == ["Blur - Song 2", "Pulp - Common People"]
    assert [i["duration_seconds"] for i in items] == [121.5, None]


def test_listenbrainz_reads_each_track_s_jspf_length():
    from platforms import listenbrainz

    items = []
    tracks = listenbrainz._parse_listenbrainz_jspf_tracks({"track": [
        {"creator": "Blur", "title": "Song 2", "duration": 121000},
        {"creator": "", "title": "No Artist", "duration": 5000},
        {"creator": "Pulp", "title": "Common People", "duration": "a while"},
    ]}, items)

    assert tracks == [("Blur", "Song 2"), ("Pulp", "Common People")]
    assert [i["duration_seconds"] for i in items] == [121.0, None]


def test_listenbrainz_weekly_playlists_keep_lengths_at_add_and_rollover(fresh_db, monkeypatch):
    import httpx

    from core.models import WatchedPlaylistRequest
    from ingest import watched_playlists as watches
    from platforms import listenbrainz
    from routes import watched_playlists as routes

    old_id = "11111111-1111-1111-1111-111111111111"
    new_id = "22222222-2222-2222-2222-222222222222"
    editions = {
        old_id: ("2000-01-01", "Blur", "Song 2", 121500),
        new_id: ("2000-01-08", "Pulp", "Common People", 251250),
    }
    current_id = old_id

    def response(request):
        week, artist, title, duration = editions[current_id]
        playlist = {
            "identifier": f"https://listenbrainz.org/playlist/{current_id}/",
            "title": f"Weekly Jams for example, week of {week}",
        }
        if request.url.path.endswith("/createdfor"):
            return httpx.Response(200, json={"playlists": [{"playlist": playlist}]})
        assert request.url.path == f"/1/playlist/{current_id}"
        playlist["track"] = [{"creator": artist, "title": title, "duration": duration}]
        return httpx.Response(200, json={"playlist": playlist})

    client = httpx.Client
    monkeypatch.setattr(listenbrainz.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(response), **kwargs))
    monkeypatch.setattr(watches, "library_problem", lambda: None)
    monkeypatch.setattr(routes, "wake_scheduler", lambda: None)
    queued = []

    def capture_import(tracks, convert_audio, *, watch_playlist_id, track_seconds, **kwargs):
        queued.append((watch_playlist_id, tracks, track_seconds))
        return "imp"

    monkeypatch.setattr(routes, "start_bulk_import_for_tracks", capture_import)
    monkeypatch.setattr(watches, "start_bulk_import_for_tracks", capture_import)
    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))
    added = routes.add_watched_playlist(WatchedPlaylistRequest(url="example"), request)
    playlist_id = added["playlists"][0]["id"]

    current_id = new_id
    refreshed = watches.refresh_watched_playlist(playlist_id)

    assert refreshed["new_tracks"] == 1
    assert queued == [
        (playlist_id, [("Blur", "Song 2")], [121.5]),
        (playlist_id, [("Pulp", "Common People")], [251.25]),
    ]
    with fresh_db() as conn:
        rows = conn.execute(
            "SELECT title, playlist_seconds FROM watched_playlist_tracks WHERE playlist_id = ?",
            (playlist_id,),
        ).fetchall()
    assert dict(rows) == {"Song 2": 121.5, "Common People": 251.25}


def _listenbrainz_world(monkeypatch, editions, current):
    """createdfor and playlist endpoints serving `editions` {id: (title, artist, song)};
    `current` is a one-item list holding the ids createdfor lists right now."""
    import httpx

    from platforms import listenbrainz

    def response(request):
        if request.url.path.endswith("/createdfor"):
            return httpx.Response(200, json={"playlists": [
                {"playlist": {"identifier": f"https://listenbrainz.org/playlist/{pid}/", "title": editions[pid][0]}}
                for pid in current[0]
            ]})
        pid = request.url.path.rsplit("/", 1)[-1]
        if pid not in current[0]:
            return httpx.Response(404, json={"error": "gone"})
        title, artist, song = editions[pid]
        return httpx.Response(200, json={"playlist": {
            "identifier": f"https://listenbrainz.org/playlist/{pid}/", "title": title,
            "track": [{"creator": artist, "title": song, "duration": 200000}],
        }})

    client = httpx.Client
    monkeypatch.setattr(listenbrainz.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(response), **kwargs))


def _watch_listenbrainz(monkeypatch):
    from core.models import WatchedPlaylistRequest
    from ingest import watched_playlists as watches
    from routes import watched_playlists as routes

    monkeypatch.setattr(watches, "library_problem", lambda: None)
    monkeypatch.setattr(routes, "wake_scheduler", lambda: None)
    queued = []

    def capture_import(tracks, convert_audio, *, watch_playlist_id, track_seconds, **kwargs):
        queued.append(tracks)
        return "imp"

    monkeypatch.setattr(routes, "start_bulk_import_for_tracks", capture_import)
    monkeypatch.setattr(watches, "start_bulk_import_for_tracks", capture_import)
    request = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))
    added = routes.add_watched_playlist(WatchedPlaylistRequest(url="example"), request)
    return {p["name"]: p["id"] for p in added["playlists"]}, queued, watches


def test_listenbrainz_daily_jams_follows_its_daily_reissue(fresh_db, monkeypatch):
    """GitLab #119: Daily Jams has a date but no "week of", and is reissued every day."""
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    yesterday = today - timedelta(days=1)
    old, new = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    editions = {
        old: (f"Daily Jams for example, {yesterday} {yesterday:%a}", "Blur", "Song 2"),
        new: (f"Daily Jams for example, {today} {today:%a}", "Pulp", "Common People"),
    }
    current = [[old]]
    _listenbrainz_world(monkeypatch, editions, current)
    ids, queued, watches = _watch_listenbrainz(monkeypatch)
    playlist_id = ids[editions[old][0]]

    current[0] = [new]  # ListenBrainz has moved on a day, and the old one is gone
    refreshed = watches.refresh_watched_playlist(playlist_id)

    assert refreshed["new_tracks"] == 1
    assert queued[-1] == [("Pulp", "Common People")]
    with fresh_db() as conn:
        name, url, user = conn.execute(
            "SELECT name, url, lb_username FROM watched_playlists WHERE id = ?", (playlist_id,)).fetchone()
    assert name == editions[new][0] and new in url and user == "example"


def test_listenbrainz_resolver_never_hands_one_family_another_familys_playlist(fresh_db, monkeypatch):
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    yesterday = today - timedelta(days=1)
    old, weekly = "11111111-1111-1111-1111-111111111111", "33333333-3333-3333-3333-333333333333"
    editions = {
        old: (f"Daily Jams for example, {yesterday} {yesterday:%a}", "Blur", "Song 2"),
        weekly: (f"Daily Jams for example extra, week of {today} {today:%a}", "Oasis", "Wonderwall"),
    }
    current = [[old]]
    _listenbrainz_world(monkeypatch, editions, current)
    ids, queued, watches = _watch_listenbrainz(monkeypatch)
    playlist_id = ids[editions[old][0]]

    # Only a newer playlist from a different family is on offer: it must not be taken,
    # so the refresh counts a "not found" strike rather than importing Wonderwall.
    current[0] = [weekly]
    try:
        watches.refresh_watched_playlist(playlist_id)
    except Exception:
        pass
    assert queued == [[("Blur", "Song 2")]]
    with fresh_db() as conn:
        name = conn.execute("SELECT name FROM watched_playlists WHERE id = ?", (playlist_id,)).fetchone()[0]
    assert name == editions[old][0]


def test_listenbrainz_generated_names_are_the_only_ones_parsed():
    from ingest import watched_playlists as watches

    daily = watches.lb_name_parts("Daily Jams for itzatom, 2026-11-27 Fri")
    weekly = watches.lb_name_parts("Weekly Exploration for karl, week of 2026-11-23 Mon")
    assert daily[:2] == ("Daily Jams for itzatom", "itzatom") and daily[3] is False
    assert weekly[:2] == ("Weekly Exploration for karl", "karl") and weekly[3] is True
    assert watches.lb_name_parts("My road trip, 2026-11-27") is None
    assert watches.lb_name_parts("Daily Jams for itzatom, 2026-13-45 Fri") is None


def test_listenbrainz_username_add_knows_daily_jams_is_daily_and_never_duplicates_it(fresh_db, monkeypatch):
    """Re-adding a username after the daily reissue must not watch Daily Jams twice."""
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    yesterday = today - timedelta(days=1)
    monday = today - timedelta(days=today.weekday())
    old, new, weekly = ("11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222",
                        "44444444-4444-4444-4444-444444444444")
    editions = {
        old: (f"Daily Jams for ex_ample, {yesterday} {yesterday:%a}", "Blur", "Song 2"),
        new: (f"Daily Jams for ex_ample, {today} {today:%a}", "Pulp", "Common People"),
        weekly: (f"Weekly Jams for ex_ample, week of {monday} Mon", "Oasis", "Wonderwall"),
    }
    current = [[old, weekly]]
    _listenbrainz_world(monkeypatch, editions, current)
    ids, queued, watches = _watch_listenbrainz(monkeypatch)
    with fresh_db() as conn:
        hours = dict(conn.execute("SELECT name, refresh_interval_hours FROM watched_playlists").fetchall())
    assert hours[editions[old][0]] < 168 and hours[editions[weekly][0]] >= 168

    current[0] = [new, weekly]
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as refused:
        _watch_listenbrainz(monkeypatch)
    assert refused.value.status_code == 409  # both families are already watched
    with fresh_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM watched_playlists").fetchone()[0] == 2
