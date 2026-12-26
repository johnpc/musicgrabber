"""Persistent acquisition ledger and automatic quality-ladder regressions."""

import os
import queue
import sqlite3
import sys
import threading
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ingest import acquisition
from ingest import bulk_import
from core import db
from package_view import downloads
from core import notifications
from search import engine as search


def _candidate(source, video_id, quality, score=80, title="Track", artist="Artist"):
    return {
        "source": source,
        "video_id": video_id,
        "quality": quality,
        "relevance_score": score,
        "title": f"{artist} - {title}",
        "artist": artist,
        "channel": artist,
    }


def _capture_notifications(monkeypatch):
    """Record what would actually be sent, and send none of it."""
    sent = []

    def should_notify(notification_type, status, error=None, user_id=None):
        sent.append((notification_type, status, error))
        return False

    monkeypatch.setattr(notifications, "_should_notify", should_notify)
    return sent


def _worker_fails(job_id, error):
    """What a real worker does on failure: mark the job and announce it."""
    downloads._update_job(job_id, status="failed", error=error)
    downloads.send_notification(
        notification_type="error", title="Track", artist="Artist",
        status="failed", error=error,
    )


def test_automatic_ladder_keeps_lossless_ahead_of_lossy_preference():
    candidates = [
        _candidate("jiosaavn", "mp3", "320kbps", score=99),
        _candidate("monochrome", "flac", "LOSSLESS", score=70),
    ]

    ranked, rejected = acquisition.rank_automatic_candidates(
        candidates, "Artist", "Track", priority_source="jiosaavn"
    )

    assert rejected == []
    assert [candidate["video_id"] for candidate in ranked] == ["flac", "mp3"]


@pytest.mark.parametrize(("preference", "ids"), [
    ("explicit", ["explicit", "unknown", "clean"]),
    ("clean", ["clean", "unknown", "explicit"]),
    ("none", ["clean", "explicit", "unknown"]),
])
def test_lyrics_preference_orders_only_matching_candidates(preference, ids):
    candidates = [
        _candidate("monochrome", "clean", "LOSSLESS") | {"explicit": False},
        _candidate("zvu4no", "explicit", "MP3", title="Track (Explicit)"),
        _candidate("youtube", "unknown", None),
        _candidate("monochrome", "wrong", "LOSSLESS", title="Another Song", artist="Other") | {"explicit": True},
    ]
    ranked, rejected = acquisition.rank_automatic_candidates(
        candidates, "Artist", "Track", lyrics_preference=preference,
    )
    assert [candidate["video_id"] for candidate in ranked] == ids
    assert [candidate["video_id"] for candidate in rejected] == ["wrong"]


def test_a_title_label_overrides_the_saved_lyrics_preference():
    candidates = [
        _candidate("monochrome", "explicit", "LOSSLESS") | {"explicit": True},
        _candidate("zvu4no", "clean", "MP3", title="Track [Clean Edit]"),
    ]
    ranked, _ = acquisition.rank_automatic_candidates(
        candidates, "Artist", "Track (Clean)", lyrics_preference="explicit",
    )
    assert [candidate["video_id"] for candidate in ranked] == ["clean", "explicit"]


def test_preferred_source_breaks_tie_inside_quality_tier():
    candidates = [
        _candidate("soulseek", "peer-a", "FLAC", score=95),
        _candidate("monochrome", "mono", "LOSSLESS", score=80),
    ]

    ranked, _ = acquisition.rank_automatic_candidates(
        candidates, "Artist", "Track", priority_source="monochrome"
    )

    assert [candidate["video_id"] for candidate in ranked] == ["mono", "peer-a"]


def test_wrong_lossless_recording_is_rejected_before_quality_ranking():
    candidates = [
        _candidate("monochrome", "wrong", "LOSSLESS", title="Different Song", artist="Other"),
        _candidate("youtube", "right", None, title="Track", artist="Artist"),
    ]

    ranked, rejected = acquisition.rank_automatic_candidates(
        candidates, "Artist", "Track"
    )

    assert [candidate["video_id"] for candidate in ranked] == ["right"]
    assert [candidate["video_id"] for candidate in rejected] == ["wrong"]


def test_unknown_lossy_sources_fall_through_direct_then_soundcloud_then_youtube():
    candidates = [
        _candidate("youtube", "yt", None),
        _candidate("soundcloud", "sc", None),
        _candidate("zvu4no", "direct", "MP3"),
    ]

    ranked, _ = acquisition.rank_automatic_candidates(candidates, "Artist", "Track")

    assert [candidate["video_id"] for candidate in ranked] == ["direct", "sc", "yt"]


def test_automatic_search_can_rank_every_capped_source_result(monkeypatch):
    def fake_events(*args, **kwargs):
        yield {"type": "start", "query": "Artist - Track", "sources": ["a", "b"]}
        yield {"type": "source", "source": "a", "status": "done", "results": [
            {"video_id": "a1", "relevance_score": 100},
            {"video_id": "a2", "relevance_score": 90},
        ]}
        yield {"type": "source", "source": "b", "status": "done", "results": [
            {"video_id": "b1", "relevance_score": 80},
        ]}
        yield {"type": "done"}

    monkeypatch.setattr(search, "_search_all_events", fake_events)

    ordinary, _ = search.search_all("Artist - Track", limit=1)
    automatic, _ = search.search_all(
        "Artist - Track", limit=1, return_all_source_results=True
    )

    assert [result["video_id"] for result in ordinary] == ["a1"]
    assert [result["video_id"] for result in automatic] == ["a1", "a2", "b1"]


def test_exact_album_resolution_honours_monochrome_exclusion(monkeypatch):
    monkeypatch.setattr(
        bulk_import,
        "db_conn",
        lambda: (_ for _ in ()).throw(
            AssertionError("excluded Monochrome shortcut touched the database")
        ),
    )

    assert bulk_import._resolve_album_up_front(
        "import-1", "/music/Albums/Artist/Album", ["youtube", "soundcloud"]
    ) == {}


def _album_rows(monkeypatch, titles=("One", "Two"), seconds=(None, None), artists=None, album_artist=None):
    """An album import's tracks, in an in-memory database."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE bulk_import_tracks (id INTEGER PRIMARY KEY, import_id TEXT, line_num INTEGER, "
                 "artist TEXT, song TEXT, album_track_seconds INTEGER)")
    conn.execute("CREATE TABLE bulk_imports (id TEXT PRIMARY KEY, stage TEXT, album_title TEXT, album_artist TEXT, "
                 "album_release_title TEXT, progress_at TIMESTAMP, cancel_requested INTEGER DEFAULT 0)")
    conn.execute("INSERT INTO bulk_imports (id, album_artist) VALUES ('import-1', ?)", (album_artist,))
    artists = artists or ["Artist"] * len(titles)
    conn.executemany(
        "INSERT INTO bulk_import_tracks (id, import_id, line_num, artist, song, album_track_seconds) "
        "VALUES (?, 'import-1', ?, ?, ?, ?)",
        [(100 + n, n, artist, title, length)
         for n, (artist, title, length) in enumerate(zip(artists, titles, seconds), 1)],
    )

    @contextmanager
    def fake_db_conn():
        yield conn

    monkeypatch.setattr(bulk_import, "db_conn", fake_db_conn)
    return conn


def _album_sources(monkeypatch, *, folder=None, monochrome=None, usenet=None, usenet_lossless=True,
                   asked_lengths=None, torrent=None, asked_artists=None, asked_atmos=None):
    """Stand in for every album resolver, recording who was asked.

    *folder* is what Soulseek's folder search finds, as (picks, lossless);
    *monochrome* is what Monochrome pins; *usenet* is what Prowlarr's release
    holds. Core judges lossless from each result's declared quality, so the
    picks carry the labels the real sources put on them.
    """
    import dataclasses
    import sources
    from sources.base import Source

    asked = []
    asked_lengths = asked_lengths if asked_lengths is not None else []
    asked_artists = asked_artists if asked_artists is not None else []
    asked_atmos = asked_atmos if asked_atmos is not None else []

    def fake_folder(artist, album, titles, *, various=False, other_titles=()):
        asked.append("soulseek")
        asked_artists.append((artist, various))
        if not folder:
            return {}
        picks, lossless = folder
        quality = "FLAC" if lossless else "MP3 320"
        return {idx: {**pick, "quality": quality} for idx, pick in picks.items()}

    def fake_monochrome(artist, album, titles, *, various=False, other_titles=()):
        asked.append("monochrome")
        return {idx: {**pick, "quality": "LOSSLESS"} for idx, pick in (monochrome or {}).items()}

    def fake_usenet(artist, album, titles, *, lengths=None, alone=False, various=False, other_titles=(), progress=None, atmos=False):
        asked.append(("prowlarr", alone))
        asked_lengths.append(lengths)
        asked_atmos.append(atmos)
        if progress is not None:
            progress("Usenet: downloading Artist-Album-CD-FLAC, 40%")
        quality = "FLAC 16/44.1" if usenet_lossless else "MP3 320kbps"
        return {idx: {**pick, "quality": quality} for idx, pick in (usenet or {}).items()}

    monkeypatch.setitem(sources.SOURCES, "soulseek",
                        dataclasses.replace(sources.get("soulseek"), resolve_album=fake_folder))
    monkeypatch.setitem(sources.SOURCES, "monochrome",
                        dataclasses.replace(sources.get("monochrome"), resolve_album=fake_monochrome))
    def fake_torrents(artist, album, titles, *, lengths=None, alone=False, various=False, other_titles=(), progress=None, atmos=False):
        asked.append("torrents")
        asked_atmos.append(atmos)
        return {idx: {**pick, "quality": "FLAC 16/44.1"} for idx, pick in (torrent or {}).items()}

    monkeypatch.setitem(sources.SOURCES, "prowlarr",
                        dataclasses.replace(sources.get("prowlarr"), fetch_album=fake_usenet))
    monkeypatch.setitem(sources.SOURCES, "torrents",
                        dataclasses.replace(sources.get("torrents"), fetch_album=fake_torrents))
    monkeypatch.setattr(Source, "enabled", lambda self, user_id=None: True)
    return asked


def _picks(source):
    return {0: {"source": source, "video_id": f"{source}-0"}, 1: {"source": source, "video_id": f"{source}-1"}}


def _ids(resolved):
    return {key: result["video_id"] for key, result in resolved.items()}


def test_album_takes_a_complete_lossless_soulseek_folder_first(monkeypatch):
    _album_rows(monkeypatch)
    asked = _album_sources(monkeypatch, folder=(_picks("soulseek"), True), monochrome=_picks("monochrome"))

    resolved = bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album")

    assert {r["source"] for r in resolved.values()} == {"soulseek"}
    assert sorted(resolved) == [101, 102]
    assert asked == [("prowlarr", False), "soulseek"]


def test_album_prefers_monochrome_over_an_mp3_folder(monkeypatch):
    _album_rows(monkeypatch)
    _album_sources(monkeypatch, folder=(_picks("soulseek"), False), monochrome={0: _picks("monochrome")[0]})

    resolved = bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album")

    # Monochrome pinned one track; the other goes per-track, not to the MP3 folder.
    assert _ids(resolved) == {101: "monochrome-0"}


def test_album_falls_back_to_an_mp3_folder_when_monochrome_has_nothing(monkeypatch):
    _album_rows(monkeypatch)
    _album_sources(monkeypatch, folder=(_picks("soulseek"), False), monochrome={})

    resolved = bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album")

    assert {r["source"] for r in resolved.values()} == {"soulseek"}


def test_album_folder_search_honours_a_soulseek_exclusion(monkeypatch):
    _album_rows(monkeypatch)
    asked = _album_sources(monkeypatch, folder=(_picks("soulseek"), True), monochrome=_picks("monochrome"))

    resolved = bulk_import._resolve_album_up_front(
        "import-1", "/music/Albums/Artist/Album", ["monochrome", "youtube"]
    )

    assert asked == ["monochrome"]
    assert {r["source"] for r in resolved.values()} == {"monochrome"}


def test_album_asks_usenet_first_and_a_complete_lossless_release_settles_it(monkeypatch):
    _album_rows(monkeypatch)
    asked = _album_sources(
        monkeypatch, usenet=_picks("prowlarr"),
        folder=(_picks("soulseek"), True), monochrome=_picks("monochrome"),
    )

    resolved = bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album")

    assert {r["source"] for r in resolved.values()} == {"prowlarr"}
    assert asked == [("prowlarr", False)]


def test_an_mp3_release_still_gives_way_to_a_lossless_folder(monkeypatch):
    """Usenet goes first, but the quality rule is the same for everyone."""
    _album_rows(monkeypatch)
    _album_sources(monkeypatch, usenet=_picks("prowlarr"), usenet_lossless=False,
                   folder=(_picks("soulseek"), True))

    resolved = bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album")

    assert {r["source"] for r in resolved.values()} == {"soulseek"}


def test_torrents_wait_until_the_quick_album_sources_have_had_their_say(monkeypatch):
    """A torrent can take hours; Soulseek's folder search takes seconds."""
    _album_rows(monkeypatch)
    asked = _album_sources(monkeypatch, usenet={}, folder=(_picks("soulseek"), False), torrent=_picks("torrents"))

    resolved = bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album")

    assert asked == [("prowlarr", False), "soulseek", "monochrome", "torrents"]
    # A complete lossless torrent beats the MP3 folder found before it.
    assert {r["source"] for r in resolved.values()} == {"torrents"}


def test_an_atmos_album_is_asked_of_usenet_and_torrents_only_and_as_atmos(monkeypatch):
    """Soulseek and Monochrome only ever have the stereo album, so they are not asked."""
    _album_rows(monkeypatch)
    atmos = []
    asked = _album_sources(monkeypatch, usenet={}, folder=(_picks("soulseek"), True),
                           monochrome=_picks("monochrome"), torrent=_picks("torrents"), asked_atmos=atmos)

    # Every source allowed: atmos on its own is what keeps the stereo-only ones out.
    resolved = bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album (Dolby Atmos)",
                                                   None, atmos=True)

    assert asked == [("prowlarr", False), "torrents"]
    assert atmos == [True, True]
    assert {r["source"] for r in resolved.values()} == {"torrents"}


def test_usenet_is_given_each_tracks_length_to_check_the_release_against(monkeypatch):
    _album_rows(monkeypatch, titles=("One", "Two"), seconds=(241, None))
    lengths = []
    _album_sources(monkeypatch, usenet={}, asked_lengths=lengths)

    bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album")

    assert lengths == [[241, None]]


def test_a_release_is_matched_by_its_songs_not_by_the_silences_that_get_made(monkeypatch):
    """Broken's 91 one-second "[silence]" tracks are made locally, so no release
    is asked for them or judged short for lacking them. Physical keeps its pick key."""
    _album_rows(monkeypatch, titles=("Gave Up", "[silence]", "[silence]", "Physical"),
                seconds=(249, 1, 1, 330))
    lengths = []
    asked = _album_sources(monkeypatch, usenet={1: {"source": "prowlarr", "video_id": "physical"}},
                           asked_lengths=lengths)

    resolved = bulk_import._resolve_album_up_front("import-1", "/music/Albums/Nine Inch Nails/Broken")

    assert lengths == [[249, 330]] and asked
    assert _ids(resolved) == {104: "physical"}


def test_an_album_of_nothing_but_silence_asks_no_source_at_all(monkeypatch):
    _album_rows(monkeypatch, titles=("[silence]", "[silence]"), seconds=(1, 1))
    asked = _album_sources(monkeypatch, usenet={})

    assert bulk_import._resolve_album_up_front("import-1", "/music/Albums/Nine Inch Nails/Broken") == {}
    assert asked == []


def test_usenet_is_told_when_nothing_else_could_fetch_the_album(monkeypatch):
    _album_rows(monkeypatch)
    asked = _album_sources(monkeypatch, usenet={})

    bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album", ["prowlarr"])

    assert asked == [("prowlarr", True)]


def test_the_import_says_what_it_is_doing_until_the_album_is_resolved(monkeypatch):
    conn = _album_rows(monkeypatch)
    _album_sources(monkeypatch, usenet={})
    seen = []
    real_set_stage = bulk_import._set_import_stage

    def recording(import_id, stage):
        seen.append(stage)
        return real_set_stage(import_id, stage)
    monkeypatch.setattr(bulk_import, "_set_import_stage", recording)

    bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album")

    assert "Usenet: downloading Artist-Album-CD-FLAC, 40%" in seen
    assert "Looking for the whole album on Soulseek" in seen
    # Cleared once the tracks are about to get jobs of their own.
    assert seen[-1] is None
    assert conn.execute("SELECT stage, progress_at IS NOT NULL FROM bulk_imports").fetchone() == (None, 1)


@pytest.mark.parametrize("artists,album_artist,asked_as", [
    # A DJ mix: MusicBrainz credits the DJ, every track somebody else.
    (["Schiller", "Moby"], "Red Jerry", ("Red Jerry", True)),
    (["Schiller", "Moby"], "Various Artists", ("Various Artists", True)),
    (["George Michael", "George Michael"], "George Michael", ("George Michael", False)),
    # Guests on a track or two do not make it a compilation.
    (["Eminem", "Eminem feat. Rihanna"], "Eminem", ("Eminem", False)),
    # Queued before the album's artist was kept: the first track's will do.
    (["Schiller", "Moby", "Delerium"], None, ("Schiller", True)),
])
def test_usenet_is_asked_for_the_album_by_the_albums_own_artist(monkeypatch, artists, album_artist, asked_as):
    import dataclasses
    import sources

    _album_rows(monkeypatch, titles=[f"Track {n}" for n in range(len(artists))],
                seconds=[None] * len(artists), artists=artists, album_artist=album_artist)
    folder_asked_as = []
    asked = _album_sources(monkeypatch, folder=(_picks("soulseek"), False), asked_artists=folder_asked_as)
    asked_for = []

    def record(artist, album, titles, *, lengths=None, alone=False, various=False, other_titles=(), progress=None, atmos=False):
        asked_for.append((artist, various))
        return {}
    monkeypatch.setitem(sources.SOURCES, "prowlarr",
                        dataclasses.replace(sources.get("prowlarr"), fetch_album=record))

    bulk_import._resolve_album_up_front("import-1", "/music/Albums/Someone/Album")

    assert asked_for == [asked_as]
    assert "soulseek" in asked and folder_asked_as == [asked_as]  # Soulseek's folder search the same way


@pytest.mark.parametrize("pressing,other_titles", [
    # MusicBrainz files Computer World as Computerwelt; the pressing picked is English.
    ("Computer World", ("Computer World",)),
    ("Computerwelt", ()),
    ("COMPUTERWELT", ()),
    # Queued before the pressing's title was kept.
    (None, ()),
])
def test_an_album_is_asked_for_by_its_pressings_title_too(monkeypatch, pressing, other_titles):
    import dataclasses
    import sources

    conn = _album_rows(monkeypatch)
    conn.execute("UPDATE bulk_imports SET album_title = 'Computerwelt', album_release_title = ?", (pressing,))
    _album_sources(monkeypatch)
    asked = []

    def usenet(artist, album, titles, *, lengths=None, alone=False, various=False, other_titles=(), progress=None, atmos=False):
        asked.append(("prowlarr", album, other_titles))
        return {}

    def folder(artist, album, titles, *, various=False, other_titles=()):
        asked.append(("soulseek", album, other_titles))
        return {}
    monkeypatch.setitem(sources.SOURCES, "prowlarr", dataclasses.replace(sources.get("prowlarr"), fetch_album=usenet))
    monkeypatch.setitem(sources.SOURCES, "soulseek", dataclasses.replace(sources.get("soulseek"), resolve_album=folder))

    bulk_import._resolve_album_up_front("import-1", "/music/Albums/Kraftwerk/Computerwelt (1981)")

    assert ("prowlarr", "Computerwelt", other_titles) in asked
    assert ("soulseek", "Computerwelt", other_titles) in asked


@pytest.mark.parametrize("stored,folder", [
    ("Faith", "/music/Albums/George Michael/Faith (1987)"),
    # Imports from before v4.5.0 have only the folder: the year-in-folder
    # setting's "(1987)", or a reused Lidarr folder's "(1987, CD)", comes off.
    (None, "/music/Albums/George Michael/Faith (1987)"),
    (None, "/music/Albums/George Michael/Faith (1987, CD)"),
])
def test_the_album_is_asked_for_by_its_title_not_its_folder_name(monkeypatch, stored, folder):
    import dataclasses
    import sources

    conn = _album_rows(monkeypatch)
    conn.execute("UPDATE bulk_imports SET album_title = ?", (stored,))
    _album_sources(monkeypatch)
    asked_for = []

    def record(artist, album, titles, *, lengths=None, alone=False, various=False, other_titles=(), progress=None, atmos=False):
        asked_for.append(album)
        return {}
    monkeypatch.setitem(sources.SOURCES, "prowlarr",
                        dataclasses.replace(sources.get("prowlarr"), fetch_album=record))

    bulk_import._resolve_album_up_front("import-1", folder)

    assert asked_for == ["Faith"]


@pytest.mark.parametrize("folder", [
    "/music/Albums/George Michael/Faith",
    # The year-in-folder setting, and a reused Lidarr folder.
    "/music/Albums/George Michael/Faith (1987)",
    "/music/Albums/George Michael/Faith (1987, CD)",
])
def test_the_album_is_asked_for_without_the_year_on_its_folder(monkeypatch, folder):
    """Deezer has no album called "Faith (1987)"; asked for one, Monochrome's
    whole-album lookup found nothing at all."""
    import dataclasses
    import sources

    _album_rows(monkeypatch)
    _album_sources(monkeypatch)
    asked_for = []

    def record(artist, album, titles, *, various=False, other_titles=()):
        asked_for.append(album)
        return {}
    monkeypatch.setitem(sources.SOURCES, "monochrome",
                        dataclasses.replace(sources.get("monochrome"), resolve_album=record))

    bulk_import._resolve_album_up_front("import-1", folder)

    assert asked_for == ["Faith"]


def test_cancelling_while_usenet_downloads_stops_the_album_resolution(monkeypatch):
    import dataclasses
    import sources

    conn = _album_rows(monkeypatch)
    asked = _album_sources(monkeypatch, folder=(_picks("soulseek"), True))
    answers = []

    def cancelled_mid_download(artist, album, titles, *, lengths=None, alone=False, various=False, other_titles=(), progress=None, atmos=False):
        conn.execute("UPDATE bulk_imports SET cancel_requested = 1")
        answers.append(progress("Usenet: downloading, 93%"))
        return {}
    monkeypatch.setitem(sources.SOURCES, "prowlarr",
                        dataclasses.replace(sources.get("prowlarr"), fetch_album=cancelled_mid_download))

    assert bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album") == {}
    assert answers == [False]  # told to stop
    assert "soulseek" not in asked  # and nobody else is bothered


def test_a_title_that_merely_contains_a_year_keeps_it():
    assert bulk_import._album_title_from_folder("/music/Albums/Prince/1999") == "1999"
    assert bulk_import._album_title_from_folder("/music/Albums/Bryan Adams/Summer of '69 (Live)") == "Summer of '69 (Live)"


def test_album_resolution_survives_a_source_that_falls_over(monkeypatch):
    """One resolver blowing up is that source not answering, not the import failing."""
    import dataclasses
    import sources

    _album_rows(monkeypatch)
    _album_sources(monkeypatch, folder=None, monochrome=_picks("monochrome"))

    def explode(artist, album, titles):
        raise RuntimeError("slskd fell in the river")
    monkeypatch.setitem(sources.SOURCES, "soulseek",
                        dataclasses.replace(sources.get("soulseek"), resolve_album=explode))

    resolved = bulk_import._resolve_album_up_front("import-1", "/music/Albums/Artist/Album")

    assert {r["source"] for r in resolved.values()} == {"monochrome"}


def test_requested_youtube_video_fallback_is_explicit_and_respects_allowlist(monkeypatch):
    monkeypatch.setattr(
        downloads,
        "get_setting_bool",
        lambda key, default=False, user_id=None: key == "youtube_requested_video_fallback",
    )

    candidate = downloads._requested_video_fallback_candidate(
        "abcdefghijk", "Artist", "Track", {"youtube", "monochrome"}, "user-1"
    )

    assert candidate == {
        "video_id": "abcdefghijk",
        "source": "youtube",
        "source_url": "https://www.youtube.com/watch?v=abcdefghijk",
        "artist": "Artist",
        "title": "Track",
        "requested_video_fallback": True,
    }
    assert downloads._requested_video_fallback_candidate(
        "abcdefghijk", "Artist", "Track", {"monochrome"}, "user-1"
    ) is None


def test_target_survives_jobs_and_cycles_with_append_only_attempts(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE acquisition_targets (
            id TEXT PRIMARY KEY, user_id TEXT, owner_type TEXT NOT NULL,
            owner_key TEXT NOT NULL, mode TEXT NOT NULL, artist TEXT, title TEXT,
            isrc TEXT, allowed_sources TEXT, priority_source TEXT,
            convert_audio INTEGER, destination_json TEXT,
            cycle_count INTEGER DEFAULT 0, attempt_count INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending', last_attempt_at TIMESTAMP,
            last_error TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, completed_at TIMESTAMP,
            UNIQUE(owner_type, owner_key)
        );
        CREATE TABLE acquisition_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, target_id TEXT NOT NULL,
            cycle_number INTEGER NOT NULL, job_id TEXT, sequence INTEGER NOT NULL,
            source TEXT NOT NULL, candidate_id TEXT, candidate_title TEXT,
            candidate_artist TEXT, candidate_quality TEXT,
            status TEXT DEFAULT 'attempting', error TEXT,
            started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, completed_at TIMESTAMP,
            UNIQUE(target_id, cycle_number, sequence)
        );
    """)

    @contextmanager
    def fake_db_conn():
        yield conn

    monkeypatch.setattr(acquisition, "db_conn", fake_db_conn)

    target_id = acquisition.ensure_acquisition_target(
        owner_type="watched_playlist",
        owner_key="playlist-1:track-hash",
        mode="automatic",
        artist="Artist",
        title="Track",
        user_id="user-1",
        allowed_sources="monochrome,youtube",
    )
    assert acquisition.ensure_acquisition_target(
        owner_type="watched_playlist",
        owner_key="playlist-1:track-hash",
        mode="automatic",
        artist="Artist",
        title="Track",
        user_id="user-1",
        allowed_sources="youtube",
    ) == target_id

    first_cycle = acquisition.begin_acquisition_cycle(target_id)
    first_attempt = acquisition.start_acquisition_attempt(
        target_id, first_cycle, "job-old", _candidate("monochrome", "mono", "LOSSLESS")
    )
    acquisition.finish_acquisition_attempt(first_attempt, "failed", "proxy unavailable")

    second_cycle = acquisition.begin_acquisition_cycle(target_id)
    second_attempt = acquisition.start_acquisition_attempt(
        target_id, second_cycle, "job-new", _candidate("youtube", "yt", None)
    )
    acquisition.finish_acquisition_attempt(second_attempt, "completed")

    target = conn.execute(
        "SELECT cycle_count, attempt_count, status, allowed_sources FROM acquisition_targets"
    ).fetchone()
    attempts = conn.execute(
        "SELECT cycle_number, job_id, source, status, error FROM acquisition_attempts ORDER BY id"
    ).fetchall()

    assert target == (2, 2, "completed", "youtube")
    assert attempts == [
        (1, "job-old", "monochrome", "failed", "proxy unavailable"),
        (2, "job-new", "youtube", "completed", None),
    ]


def test_saved_candidates_keep_download_fields_for_manual_rescue():
    candidate = {
        "video_id": "direct-1",
        "title": "Artist - Track",
        "artist": "Artist",
        "channel": "Artist",
        "source": "jiosaavn",
        "source_url": "https://aac.saavncdn.com/audio/direct-1.mp4",
        "quality": "320kbps",
        "relevance_score": 91,
        "score_breakdown": ["title_match=100"],
    }

    summary = acquisition.acquisition_candidate_summary(candidate)

    assert summary["source_url"] == candidate["source_url"]
    assert summary["score"] == 91
    assert summary["breakdown"] == ["title_match=100"]
    assert acquisition.acquisition_candidate_key(summary) == acquisition.acquisition_candidate_key(candidate)


def test_stored_rescue_candidates_span_queue_rows_and_deduplicate():
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY, acquisition_target_id TEXT, video_id TEXT,
            source TEXT, source_url TEXT, slskd_username TEXT,
            slskd_filename TEXT, slskd_size INTEGER
        );
        CREATE TABLE search_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, query TEXT,
            decision_json TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO jobs VALUES (
            'job-1', 'target-1', 'yt-picked', 'youtube',
            'https://www.youtube.com/watch?v=yt-picked', NULL, NULL, NULL
        );
    """)
    selected = acquisition.acquisition_candidate_summary(
        _candidate("youtube", "yt-picked", None)
    )
    runner = acquisition.acquisition_candidate_summary(
        _candidate("monochrome", "mono-runner", "LOSSLESS")
        | {"source_url": "monochrome://track/mono-runner?isrc=GB123"}
    )
    conn.execute(
        "INSERT INTO search_decisions (job_id, query, decision_json) VALUES (?, ?, ?)",
        ("job-1", "Artist - Track", __import__("json").dumps({
            "selected": selected,
            "runners_up": [runner, runner],
        })),
    )

    candidates = acquisition.stored_rescue_candidates(conn, "target-1")

    assert [candidate["video_id"] for candidate in candidates] == [
        "yt-picked", "mono-runner"
    ]
    assert candidates[0]["source_url"].endswith("yt-picked")
    assert candidates[1]["source_url"].startswith("monochrome://")
    assert all(candidate["candidate_key"] for candidate in candidates)


def test_automatic_cycle_falls_through_and_records_each_source(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "cycle.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    monkeypatch.setattr(acquisition, "db_conn", db.db_conn)
    monkeypatch.setattr(downloads, "db_conn", db.db_conn)
    db.init_db()

    target_id = acquisition.ensure_acquisition_target(
        owner_type="watched_playlist",
        owner_key="playlist-1:track-hash",
        mode="automatic",
        artist="Artist",
        title="Track",
        user_id="user-1",
    )
    cycle = acquisition.begin_acquisition_cycle(target_id)
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO jobs
               (id, video_id, artist, title, status, source,
                acquisition_target_id, acquisition_cycle)
               VALUES ('job-1', 'mono', 'Artist', 'Track', 'queued',
                       'monochrome', ?, ?)""",
            (target_id, cycle),
        )
        conn.commit()

    def fake_provider(job_id, video_id, *args, source_url=None, **kwargs):
        if video_id == "mono":
            _worker_fails(job_id, "lossless unavailable")
        else:
            downloads._update_job(job_id, status="completed", error=None)

    next_candidates = iter([
        _candidate("youtube", "yt", None),
    ])
    monkeypatch.setattr(downloads, "process_download", fake_provider)
    monkeypatch.setattr(downloads, "get_setting_bool", lambda *args, **kwargs: True)
    sent = _capture_notifications(monkeypatch)
    monkeypatch.setattr(
        downloads,
        "_find_alternate_search_candidate",
        lambda *args, **kwargs: next(next_candidates, None),
    )

    downloads.process_acquisition_cycle(
        "job-1",
        _candidate("monochrome", "mono", "LOSSLESS"),
        "Artist",
        "Track",
        target_id=target_id,
        cycle=cycle,
        automatic=True,
        convert_audio=False,
    )

    with db.db_conn() as conn:
        target = conn.execute(
            "SELECT status, cycle_count, attempt_count, last_error FROM acquisition_targets"
        ).fetchone()
        attempts = conn.execute(
            "SELECT source, status, error FROM acquisition_attempts ORDER BY sequence"
        ).fetchall()
        job = conn.execute(
            "SELECT status, source, source_history FROM jobs WHERE id = 'job-1'"
        ).fetchone()

    assert target == ("completed", 1, 2, None)
    assert attempts == [
        ("monochrome", "failed", "lossless unavailable"),
        ("youtube", "completed", None),
    ]
    assert job == ("completed", "youtube", '["monochrome", "youtube"]')
    # Monochrome's failure was rescued, so nobody hears about it.
    assert sent == []


def test_a_route_the_worker_already_hopped_to_counts_as_tried(monkeypatch, tmp_path):
    """Zarz fails, the worker tries Amazon itself, Amazon fails: the cycle moves on."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "hop.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    monkeypatch.setattr(acquisition, "db_conn", db.db_conn)
    monkeypatch.setattr(downloads, "db_conn", db.db_conn)
    db.init_db()

    target_id = acquisition.ensure_acquisition_target(
        owner_type="watched_playlist", owner_key="playlist-1:hop", mode="automatic",
        artist="Artist", title="Track", user_id="user-1",
    )
    cycle = acquisition.begin_acquisition_cycle(target_id)
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO jobs (id, video_id, artist, title, status, source,
                                 acquisition_target_id, acquisition_cycle)
               VALUES ('job-1', 'zarz_1', 'Artist', 'Track', 'queued', 'zarz', ?, ?)""",
            (target_id, cycle),
        )
        conn.commit()

    def fake_provider(job_id, video_id, *args, **kwargs):
        if video_id == "zarz_1":
            downloads._update_job(job_id, source="amazon", video_id="amazon_1")
            _worker_fails(job_id, "Amazon is having a day too")
        else:
            downloads._update_job(job_id, status="completed", error=None)

    asked = []

    def find(query, attempted_ids, **kwargs):
        asked.append((set(attempted_ids), set(kwargs.get("exclude_sources") or ())))
        return _candidate("youtube", "yt", None) if len(asked) == 1 else None

    monkeypatch.setattr(downloads, "process_download", fake_provider)
    monkeypatch.setattr(downloads, "get_setting_bool", lambda *args, **kwargs: True)
    _capture_notifications(monkeypatch)
    monkeypatch.setattr(downloads, "_find_alternate_search_candidate", find)

    downloads.process_acquisition_cycle(
        "job-1", _candidate("zarz", "zarz_1", "LOSSLESS"), "Artist", "Track",
        target_id=target_id, cycle=cycle, automatic=True, convert_audio=False,
    )

    ids, excluded = asked[0]
    assert {"zarz_1", "amazon_1"} <= ids
    assert {"zarz", "amazon"} <= excluded


def test_manual_cycle_never_calls_cross_source_selector(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "manual.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    monkeypatch.setattr(acquisition, "db_conn", db.db_conn)
    monkeypatch.setattr(downloads, "db_conn", db.db_conn)
    db.init_db()

    target_id = acquisition.ensure_acquisition_target(
        owner_type="manual", owner_key="job-1", mode="manual",
        artist="Artist", title="Track", user_id="user-1",
        allowed_sources="soulseek",
    )
    cycle = acquisition.begin_acquisition_cycle(target_id)
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO jobs
               (id, video_id, artist, title, status, source,
                acquisition_target_id, acquisition_cycle)
               VALUES ('job-1', 'peer-file', 'Artist', 'Track', 'queued',
                       'soulseek', ?, ?)""",
            (target_id, cycle),
        )
        conn.commit()

    monkeypatch.setattr(
        downloads,
        "process_slskd_download",
        lambda job_id, *args, **kwargs: _worker_fails(job_id, "peer vanished"),
    )
    sent = _capture_notifications(monkeypatch)
    monkeypatch.setattr(
        downloads,
        "_find_alternate_search_candidate",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("manual selection crossed sources")
        ),
    )

    downloads.process_acquisition_cycle(
        "job-1",
        {
            **_candidate("soulseek", "peer-file", "FLAC"),
            "slskd_username": "peer",
            "slskd_filename": "Artist/Track.flac",
            "slskd_size": 123,
        },
        "Artist",
        "Track",
        target_id=target_id,
        cycle=cycle,
        automatic=False,
        convert_audio=False,
        allowed_sources={"soulseek"},
    )

    with db.db_conn() as conn:
        assert conn.execute(
            "SELECT status, attempt_count, last_error FROM acquisition_targets"
        ).fetchone() == ("failed", 1, "peer vanished")
    # One failure notice, from the cycle, not one per attempt.
    assert sent == [("error", "failed", "peer vanished")]


def _cycle_job(monkeypatch, tmp_path, source="monochrome", video_id="mono"):
    """A real ledger in a scratch database, with one queued job on it."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "singles.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    monkeypatch.setattr(acquisition, "db_conn", db.db_conn)
    monkeypatch.setattr(downloads, "db_conn", db.db_conn)
    db.init_db()
    target_id = acquisition.ensure_acquisition_target(
        owner_type="watched_playlist", owner_key="playlist-1:flagpole", mode="automatic",
        artist="Harvey Danger", title="Flagpole Sitta", user_id="user-1",
    )
    cycle = acquisition.begin_acquisition_cycle(target_id)
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO jobs (id, video_id, artist, title, status, source, acquisition_target_id, acquisition_cycle)
               VALUES ('job-1', ?, 'Harvey Danger', 'Flagpole Sitta', 'queued', ?, ?, ?)""",
            (video_id, source, target_id, cycle),
        )
        conn.commit()
    return target_id, cycle


class _UsenetSingles:
    """Stands in for the registry's last-resort sources: one, Usenet."""

    id, label = "prowlarr", "Prowlarr"

    def __init__(self, releases, result):
        self.releases, self.result, self.asked, self.fetched = releases, result, [], []

    def find_single(self, artist, title):
        self.asked.append((artist, title))
        return self.releases

    def fetch_single(self, artist, title, releases, progress=None):
        self.fetched.append(releases)
        progress("Usenet: downloading Harvey_Danger-Flagpole_Sitta-CDS-FLAC-1997-LoKET, 40%")
        return self.result


_SINGLE_RESULT = {**_candidate("prowlarr", "prowlarr_cds", "FLAC 16/44.1"),
                  "source_url": "prowlarr://single:Harvey_Danger-Flagpole_Sitta-CDS-FLAC-1997-LoKET/01.flac"}


def test_a_single_off_usenet_is_the_last_resort_once_every_source_has_failed(monkeypatch, tmp_path):
    target_id, cycle = _cycle_job(monkeypatch, tmp_path)
    usenet = _UsenetSingles(["the CD single"], _SINGLE_RESULT)
    monkeypatch.setattr(downloads.sources, "single_fetchers", lambda allowed: [usenet])
    stages = []
    real_update = downloads._update_job
    monkeypatch.setattr(downloads, "_update_job", lambda job_id, **f: stages.append(f.get("progress_stage")) or real_update(job_id, **f))

    def provider(job_id, video_id, *args, source_url=None, **kwargs):
        if video_id == "prowlarr_cds":
            downloads._update_job(job_id, status="completed", error=None)
        else:
            _worker_fails(job_id, "Duration mismatch")
    monkeypatch.setattr(downloads, "process_download", provider)
    monkeypatch.setattr(downloads, "get_setting_bool", lambda *args, **kwargs: True)
    monkeypatch.setattr(downloads, "_find_alternate_search_candidate", lambda *a, **k: None)
    sent = _capture_notifications(monkeypatch)

    downloads.process_acquisition_cycle(
        "job-1", _candidate("monochrome", "mono", "LOSSLESS"), "Harvey Danger", "Flagpole Sitta",
        target_id=target_id, cycle=cycle, automatic=True, convert_audio=False,
    )

    with db.db_conn() as conn:
        attempts = conn.execute("SELECT source, status FROM acquisition_attempts ORDER BY sequence").fetchall()
        job = conn.execute("SELECT status, source, source_url FROM jobs WHERE id = 'job-1'").fetchone()
    assert attempts == [("monochrome", "failed"), ("prowlarr", "completed")]
    assert job == ("completed", "prowlarr", _SINGLE_RESULT["source_url"])
    assert usenet.asked == [("Harvey Danger", "Flagpole Sitta")]
    assert "Usenet: downloading Harvey_Danger-Flagpole_Sitta-CDS-FLAC-1997-LoKET, 40%" in stages
    assert sent == []


def test_with_no_candidate_the_cycle_goes_straight_to_the_singles_it_was_handed(monkeypatch, tmp_path):
    """Bulk import found nothing worth taking but Usenet had a single: no second search."""
    target_id, cycle = _cycle_job(monkeypatch, tmp_path, source="prowlarr", video_id="")
    usenet = _UsenetSingles(["searched again"], _SINGLE_RESULT)
    monkeypatch.setattr(downloads.sources, "single_fetchers", lambda allowed: [usenet])
    ran = []
    monkeypatch.setattr(downloads, "process_download",
                        lambda job_id, video_id, *a, **k: ran.append(video_id) or downloads._update_job(job_id, status="completed"))

    downloads.process_acquisition_cycle(
        "job-1", None, "Harvey Danger", "Flagpole Sitta",
        target_id=target_id, cycle=cycle, automatic=True, convert_audio=False,
        singles_found={"prowlarr": ["the CD single"]},
    )

    assert usenet.asked == [] and usenet.fetched == [["the CD single"]]
    assert ran == ["prowlarr_cds"]


def test_no_single_either_fails_the_track_saying_so(monkeypatch, tmp_path):
    target_id, cycle = _cycle_job(monkeypatch, tmp_path, source="prowlarr", video_id="")
    monkeypatch.setattr(downloads.sources, "single_fetchers", lambda allowed: [_UsenetSingles([], None)])
    _capture_notifications(monkeypatch)

    downloads.process_acquisition_cycle(
        "job-1", None, "Harvey Danger", "Flagpole Sitta",
        target_id=target_id, cycle=cycle, automatic=True, convert_audio=False,
    )

    with db.db_conn() as conn:
        assert conn.execute("SELECT status, last_error FROM acquisition_targets").fetchone() == (
            "failed", "Nothing found anywhere, Usenet's singles included")
        assert conn.execute("SELECT status FROM jobs WHERE id = 'job-1'").fetchone() == ("failed",)


class _DeadSingle(_UsenetSingles):
    """Found, grabbed, and failed in SABnzbd: what "Flagpole Sitta" did on the VM."""

    def fetch_single(self, artist, title, releases, progress=None):
        self.fetched.append(releases)
        progress("Usenet: downloading Harvey_Danger-Flagpole_Sitta-CDS-FLAC-1997-LoKET, 0% (attempt 1 of 3)")
        progress("Usenet: nothing worked; the last one failed in SABnzbd (Aborted, cannot be completed)")
        return None


def test_a_dead_single_fails_the_job_saying_why_not_leaving_it_downloading(monkeypatch, tmp_path):
    """Seen on the VM, 2026-10-24: the job sat on "downloading, 0%" for good."""
    target_id, cycle = _cycle_job(monkeypatch, tmp_path, source="prowlarr", video_id="")
    monkeypatch.setattr(downloads.sources, "single_fetchers", lambda allowed: [_DeadSingle([], None)])
    _capture_notifications(monkeypatch)

    downloads.process_acquisition_cycle(
        "job-1", None, "Harvey Danger", "Flagpole Sitta",
        target_id=target_id, cycle=cycle, automatic=True, convert_audio=False,
        singles_found={"prowlarr": ["the CD single"]},
    )

    with db.db_conn() as conn:
        job = conn.execute("SELECT status, error, progress_stage FROM jobs WHERE id = 'job-1'").fetchone()
    assert job == ("failed", "No other source had it. Usenet: nothing worked; the last one failed in SABnzbd "
                   "(Aborted, cannot be completed)", None)


def test_after_every_source_failed_no_single_leaves_the_job_failed_as_it_was(monkeypatch, tmp_path):
    target_id, cycle = _cycle_job(monkeypatch, tmp_path)
    monkeypatch.setattr(downloads.sources, "single_fetchers", lambda allowed: [_UsenetSingles([], None)])
    monkeypatch.setattr(downloads, "process_download", lambda job_id, *a, **k: _worker_fails(job_id, "Duration mismatch"))
    monkeypatch.setattr(downloads, "get_setting_bool", lambda *args, **kwargs: True)
    monkeypatch.setattr(downloads, "_find_alternate_search_candidate", lambda *a, **k: None)
    _capture_notifications(monkeypatch)

    downloads.process_acquisition_cycle(
        "job-1", _candidate("monochrome", "mono", "LOSSLESS"), "Harvey Danger", "Flagpole Sitta",
        target_id=target_id, cycle=cycle, automatic=True, convert_audio=False,
    )

    with db.db_conn() as conn:
        assert conn.execute("SELECT status, error FROM jobs WHERE id = 'job-1'").fetchone() == ("failed", "Duration mismatch")


def test_a_manual_pick_never_reaches_for_a_single(monkeypatch, tmp_path):
    target_id, cycle = _cycle_job(monkeypatch, tmp_path)
    usenet = _UsenetSingles(["the CD single"], _SINGLE_RESULT)
    monkeypatch.setattr(downloads.sources, "single_fetchers", lambda allowed: [usenet])
    monkeypatch.setattr(downloads, "process_download", lambda job_id, *a, **k: _worker_fails(job_id, "gone"))
    _capture_notifications(monkeypatch)

    downloads.process_acquisition_cycle(
        "job-1", _candidate("monochrome", "mono", "LOSSLESS"), "Harvey Danger", "Flagpole Sitta",
        target_id=target_id, cycle=cycle, automatic=False, convert_audio=False,
    )

    assert usenet.asked == [] and usenet.fetched == []


def test_singles_are_looked_for_only_among_the_allowed_sources(monkeypatch):
    usenet = _UsenetSingles(["the CD single"], None)
    asked_with = []
    monkeypatch.setattr(bulk_import.sources, "single_fetchers", lambda allowed: asked_with.append(allowed) or [usenet])

    assert bulk_import._singles_for("Harvey Danger", "Flagpole Sitta", ["youtube", "prowlarr"]) == {
        "prowlarr": ["the CD single"]}
    assert asked_with == [["youtube", "prowlarr"]]
    usenet.releases = []
    assert bulk_import._singles_for("Harvey Danger", "Flagpole Sitta", None) == {}


def test_later_watched_refresh_reuses_target_without_reusing_queue_job(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "watched-cycles.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    monkeypatch.setattr(acquisition, "db_conn", db.db_conn)
    monkeypatch.setattr(bulk_import, "db_conn", db.db_conn)
    monkeypatch.setattr(bulk_import, "spawn_daemon_thread", lambda *args, **kwargs: None)
    db.init_db()

    first_import = bulk_import.start_bulk_import_for_tracks(
        [("Artist", "Track")],
        convert_audio=False,
        watch_playlist_id="playlist-1",
        user_id="user-1",
    )
    second_import = bulk_import.start_bulk_import_for_tracks(
        [("Artist", "Track")],
        convert_audio=False,
        watch_playlist_id="playlist-1",
        user_id="user-1",
    )

    with db.db_conn() as conn:
        rows = conn.execute(
            """SELECT import_id, acquisition_target_id
               FROM bulk_import_tracks ORDER BY id"""
        ).fetchall()
        target_count = conn.execute("SELECT COUNT(*) FROM acquisition_targets").fetchone()[0]

    assert [row[0] for row in rows] == [first_import, second_import]
    assert rows[0][1] == rows[1][1]
    assert target_count == 1


def test_a_shared_part_and_higher_quality_cannot_rescue_the_wrong_volume(monkeypatch):
    monkeypatch.setattr(acquisition, "FALLBACK_MATCH_CONFIDENCE_FLOOR", 0)
    wrong = _candidate("monochrome", "14", "LOSSLESS", title="Mix Volume #14 (Part 1)")
    right = _candidate("soundcloud", "4", None, title="Mix Vol. IV (Part 1)")
    ranked, rejected = acquisition.rank_automatic_candidates(
        [wrong, right], "Artist", "Mix Volume 4 (Part 1)", lyrics_preference="none",
    )
    assert [row["video_id"] for row in ranked] == ["4"]
    assert rejected[0]["_acquisition_match_breakdown"] == ["volume_mismatch"]


@pytest.mark.parametrize("wanted,offered,album,taken", [
    # What a real fill did: the "outtake" was the ordinary song, saved as the acoustic one.
    ("Fifteen Years (acoustic version)", "Fifteen Years (Outtake)", "", False),
    ("Fifteen Years (acoustic version)", "Fifteen Years", "", False),
    ("Fifteen Years (acoustic version)", "Fifteen Years (Live)", "", False),
    ("Fifteen Years (acoustic version)", "Fifteen Years (Acoustic)", "", True),
    ("Fifteen Years (acoustic version)", "Fifteen Years Acoustic", "", True),
    ("Fifteen Years - Live", "Fifteen Years", "", False),
    ("Fifteen Years - Live", "Fifteen Years", "Live at Glastonbury", True),
    ("Fifteen Years (Slacker's Magic mix)", "Fifteen Years", "", False),
    ("Fifteen Years (Slacker's Magic mix)", "Fifteen Years (Slackers Magic Remix)", "", True),
    ("Fifteen Years (11-09 version)", "Fifteen Years", "", False),
    ("Fifteen Years (multitrack)", "Fifteen Years", "", False),
    ("Fifteen Years (Jason Nevins radio edit)", "Fifteen Years", "", False),
    ("Fifteen Years (Style of Eye remix)", "Fifteen Years (Far Too Loud Remix)", "", False),
    ("Fifteen Years (Style of Eye remix)", "Fifteen Years (Style Of Eye Mix)", "", True),
    ("Fifteen Years (remix)", "Fifteen Years (Far Too Loud Remix)", "", True),
    ("Fifteen Years (Sequential One 1999 remix)", "Fifteen Years (Sequential One Mix)", "", True),
    # A subtitle is not a version, and these name the same recording, so the plain song will do.
    ("Fifteen Years (I Get Knocked Down)", "Fifteen Years", "", True),
    ("Fifteen Years (2019 Mix)", "Fifteen Years", "", True),
    ("Fifteen Years (Radio Edit)", "Fifteen Years", "", True),
    ("Fifteen Years (feat. Somebody)", "Fifteen Years", "", True),
    ("Fifteen Years - 2004 Remaster", "Fifteen Years", "", True),
    ("Live Forever", "Live Forever", "", True),
    ("Fifteen Years", "Fifteen Years", "", True),
])
def test_an_automatic_pick_is_the_version_asked_for(monkeypatch, wanted, offered, album, taken):
    """On its own, with the confidence floor out of the way."""
    monkeypatch.setattr(acquisition, "get_setting", lambda key, default=None, **_k: default)
    monkeypatch.setattr(acquisition, "FALLBACK_MATCH_CONFIDENCE_FLOOR", 0)
    candidate = {**_candidate("monochrome", "x", "FLAC"), "title": offered, "artist": "Levellers", "album": album}

    eligible, rejected = acquisition.rank_automatic_candidates([candidate], "Levellers", wanted)

    assert [len(eligible), len(rejected)] == ([1, 0] if taken else [0, 1])
    if not taken:
        assert rejected[0]["_acquisition_match_breakdown"] == ["version_mismatch"]
