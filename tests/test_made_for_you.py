"""The weekly "Made for you" list: a mix of new artists and gaps in artists you play,
nothing already owned, nothing repeated, and "Not for me" meaning it.

Deezer, the taste signal and the library index are stood in for by `World`, so
the suite stays offline and deterministic, but the selection, the memory and
the storage are the real thing, against a real (temporary) SQLite file.

The calendar is pinned to Monday 23 November 2026, ISO week 48.
"""

import re
import sys
import sqlite3
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import auth, db, middleware
from core.utils import bare_title_key
from library import discovery, made_for_you

MONDAY = date(2026, 11, 23)
NEXT_MONDAY = date(2026, 11, 30)
MUCH_LATER = date(2027, 1, 25)

@pytest.fixture
def store(tmp_path, monkeypatch):
    """Use the application's real schema in a temporary SQLite file."""
    path = tmp_path / "made_for_you.db"

    @contextmanager
    def conn():
        connection = sqlite3.connect(path)
        try:
            yield connection
        finally:
            connection.close()

    monkeypatch.setattr(made_for_you, "db_conn", conn)
    monkeypatch.setattr(auth, "db_conn", conn)
    monkeypatch.setattr(db, "db_conn", conn)
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(made_for_you, "_today", lambda: MONDAY)
    db.init_db()
    with conn() as connection:
        connection.executemany("INSERT INTO users (id, username, password_hash) VALUES (?, ?, '')",
                               [("alice", "alice"), ("bob", "bob")])
        connection.commit()
    return conn


def _id(name):
    return zlib.crc32(name.encode())


class World:
    """Deezer, the taste signal and the library, answering from plain dicts.

    Ten seeds, each with six lookalikes and five best-known tracks, none of it
    owned: enough that a list is never short unless a test makes it so.
    """

    def __init__(self, monkeypatch, seeds=10, similar=6, tops=5):
        self.calls = []
        self.signal = "native"
        self.owned = set()          # lower-cased (artist, title); None = the index cannot answer
        self.fail = False           # the taste signal blows up
        self.fail_tops = False      # Deezer's top tracks blow up
        self.taster_owned = set()   # cached flags may be out of date
        self.seeds = [
            {"artist": f"Seed {i}", "reason": f"Because you have been playing Seed {i}", "weight": 100 - i}
            for i in range(seeds)
        ]
        self.similar = {s["artist"]: [f"{s['artist']} fan {j}" for j in range(similar)] for s in self.seeds}
        self.tops = {s["artist"]: [f"{s['artist']} hit {k}" for k in range(tops)] for s in self.seeds}

        monkeypatch.setattr(discovery, "taste_seeds", self._taste_seeds)
        monkeypatch.setattr(discovery, "resolve_artist", self._resolve)
        monkeypatch.setattr(discovery, "similar_artists", self._similar)
        monkeypatch.setattr(discovery, "artist_taster", self._taster)
        monkeypatch.setattr(made_for_you.deezer, "artist_top_tracks", self._top)
        monkeypatch.setattr(made_for_you.library_index, "find_by_tags", self._find)
        monkeypatch.setattr(made_for_you.library_index, "find_near_misses", self._near_misses)
        monkeypatch.setattr(made_for_you.library_index, "titles_by_credit", self._titles_by_credit)
        monkeypatch.setattr(made_for_you.library_index, "is_ready", lambda root: self.owned is not None)
        monkeypatch.setattr(made_for_you.library_index, "known_artists", lambda root: set())
        monkeypatch.setattr(made_for_you, "get_setting", lambda key, default=None, user_id=None: "/music")

    def upstream(self):
        """Calls that went to Deezer or the taste signal, not to the local index."""
        return len([c for c in self.calls if not c.startswith("find:")])

    def _taste_seeds(self, user_id=None, limit=12):
        self.calls.append("seeds")
        if self.fail:
            raise RuntimeError("taste signal on fire")
        return list(self.seeds[:limit]), self.signal

    def _resolve(self, name):
        self.calls.append(f"resolve:{name}")
        return {"id": _id(name), "name": name} if name in self.tops else None

    def _similar(self, name, limit=25, *, user_id=None, exclude_owned=True):
        self.calls.append(f"similar:{name}")
        return [{"artist": a, "deezer_id": _id(a), "picture": None}
                for a in self.similar.get(name, [])][:limit]

    def _taster(self, name, *, deezer_id=None, user_id=None):
        self.calls.append(f"taster:{name}")
        title = f"{name} taster"
        return {
            "artist": name, "title": title, "preview_url": f"http://preview/{deezer_id}.mp3",
            "deezer_id": deezer_id, "track_id": (deezer_id or 0) * 10, "duration": 201,
            "cover": "http://cover/x",
            "owned": (name.lower(), title.lower()) in self.taster_owned,
        }

    def _top(self, artist_id, limit):
        self.calls.append(f"top:{artist_id}")
        if self.fail_tops:
            raise RuntimeError("deezer on fire")
        name = next(n for n in self.tops if _id(n) == artist_id)
        return [{"id": _id(t), "title": t, "preview": f"http://preview/{_id(t)}.mp3", "duration": 210,
                 "album": {"cover_medium": "http://cover/y"}} for t in self.tops[name]]

    def _find(self, root, artists, title):
        self.calls.append(f"find:{artists}:{title}")
        if self.owned is None:
            return None
        return [Path("/music/owned.flac") for artist in artists if (artist.lower(), title.lower()) in self.owned]

    def _titles_by_credit(self, root, artist):
        if self.owned is None:
            return None
        return [title for credit, title in self.owned
                if artist.lower() in re.split(r"\s*(?:&|,|feat\.)\s*", credit)]

    def _near_misses(self, root, artists, title):
        credits = {artist.lower() for artist in artists}
        return [{"artist": artist, "title": owned_title} for artist, owned_title in self.owned
                if artist in credits and bare_title_key(owned_title) == bare_title_key(title)]


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def _keys(tracks):
    return {(t["artist"], t["title"]) for t in tracks}


def _age_everything(store):
    """Make every remembered offer older than the eight weeks it is remembered for."""
    with store() as conn:
        conn.execute("UPDATE made_for_you SET created_at = datetime('now', '-100 days')")
        conn.commit()


# ---------------------------------------------------------------------------
# The week
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("day, expected", [
    (date(2026, 11, 23), "2026-W48"),     # Monday starts the week
    (date(2026, 11, 29), "2026-W48"),     # and Sunday still belongs to it
    (date(2026, 11, 30), "2026-W49"),
    (date(2027, 1, 1), "2026-W53"),       # the ISO year, not the calendar one
])
def test_the_week_is_the_iso_week(day, expected):
    assert made_for_you.week_key(day) == expected


# ---------------------------------------------------------------------------
# What a list is made of
# ---------------------------------------------------------------------------

def test_a_list_is_two_thirds_new_artists_and_one_third_gaps_in_artists_you_play(store, world):
    data = made_for_you.weekly(None)

    kinds = [t["kind"] for t in data["tracks"]]
    assert len(kinds) == 25
    assert (kinds.count("new_artist"), kinds.count("missing")) == (17, 8)
    assert (data["week"], data["week_number"], data["signal"]) == ("2026-W48", 48, "native")


def test_a_gap_says_which_artist_you_play_and_a_new_artist_says_why(store, world):
    tracks = made_for_you.weekly(None)["tracks"]

    gap = next(t for t in tracks if t["kind"] == "missing")
    assert gap["reason"] == f"You play {gap['artist']}, but you have not got this one"
    assert gap["preview_url"] and gap["cover_url"] == "http://cover/y" and gap["duration"] == 210

    new = next(t for t in tracks if t["kind"] == "new_artist")
    assert new["reason"] == f"Because you have been playing {new['seed']}"
    assert new["preview_url"] and new["duration"] == 201


def test_new_artists_are_drawn_from_every_seed_in_turn(store, world):
    """Seed 0's six lookalikes must not take the list while Seed 9 gets nothing."""
    new = [t for t in made_for_you.weekly(None)["tracks"] if t["kind"] == "new_artist"]

    assert len({t["seed"] for t in new[:10]}) == 10


def test_an_artist_is_suggested_once_and_a_gap_comes_at_most_twice_from_one_artist(store, world):
    tracks = made_for_you.weekly(None)["tracks"]

    new = [t["artist"] for t in tracks if t["kind"] == "new_artist"]
    assert len(new) == len(set(new))
    gaps = [t["artist"] for t in tracks if t["kind"] == "missing"]
    assert max(gaps.count(a) for a in set(gaps)) == 2


def test_missing_tracks_are_spread_through_the_list_not_stacked():
    fresh = [{"n": f"f{i}"} for i in range(17)]
    missing = [{"n": f"m{i}"} for i in range(8)]

    out = made_for_you._interleave(fresh, missing)

    assert len(out) == 25
    flags = [r["n"].startswith("m") for r in out]
    assert not any(a and b for a, b in zip(flags, flags[1:]))
    assert [r["n"] for r in out if r["n"].startswith("f")] == [f"f{i}" for i in range(17)]
    assert [r["n"] for r in out if r["n"].startswith("m")] == [f"m{i}" for i in range(8)]
    assert made_for_you._interleave(fresh, []) == fresh
    assert made_for_you._interleave([], missing) == missing


# ---------------------------------------------------------------------------
# Never offer what is already owned
# ---------------------------------------------------------------------------

def test_a_track_you_already_own_is_never_offered(store, world):
    world.owned = {
        ("seed 0", "seed 0 hit 0"), ("seed 0", "seed 0 hit 1"),      # a gap that is not one
        ("seed 0 fan 0", "seed 0 fan 0 taster"),                      # a new artist's taster, owned
    }

    tracks = made_for_you.weekly(None)["tracks"]

    titles = {t["title"] for t in tracks}
    assert "Seed 0 hit 0" not in titles and "Seed 0 hit 1" not in titles
    assert "Seed 0 fan 0 taster" not in titles
    seed_0_gaps = [t["title"] for t in tracks if t["kind"] == "missing" and t["artist"] == "Seed 0"]
    assert seed_0_gaps == ["Seed 0 hit 2", "Seed 0 hit 3"]
    assert not any(t["owned"] for t in tracks)


def test_a_remaster_or_edit_of_something_you_own_is_not_a_gap_but_a_live_version_is(store, world):
    """Deezer says "Song - 2011 Remaster"; the library has "Song". Any studio cut
    of a song counts as owning it. A live take is a different recording, and is
    still a fair thing to offer."""
    world.tops = {"Seed 0": ["Seed 0 hit 0 - 2011 Remaster", "Seed 0 hit 1 - Live Version",
                             "Seed 0 hit 2", "Seed 0 hit 3 - Radio Edit"]}
    world.owned = {("seed 0", "seed 0 hit 0"), ("seed 0", "seed 0 hit 1"),
                   ("seed 0", "seed 0 hit 2 - remastered 2011"), ("seed 0", "seed 0 hit 3")}

    gaps = [t["title"] for t in made_for_you.weekly(None)["tracks"]
            if t["kind"] == "missing" and t["artist"] == "Seed 0"]

    assert gaps == ["Seed 0 hit 1 - Live Version"]


def test_a_song_owned_under_a_shared_credit_and_a_named_edit_is_not_a_gap(store, world):
    """The VM offered CamelPhat's Cola to someone with the whole album it is on."""
    world.tops = {"Seed 0": ["Seed 0 hit 0", "Seed 0 hit 1", "Seed 0 hit 2"]}
    world.owned = {("seed 0 & elderbrook", "seed 0 hit 0 (dark matter edit)"),
                   ("seed 0 feat. ewan mcgregor", "seed 0 hit 1")}

    gaps = [t["title"] for t in made_for_you.weekly(None)["tracks"]
            if t["kind"] == "missing" and t["artist"] == "Seed 0"]

    assert gaps == ["Seed 0 hit 2"]


def test_one_list_carries_one_version_of_a_song(store, world):
    world.tops = {"Seed 0": ["Seed 0 hit 0", "Seed 0 hit 0 (Original 12'' Mix)", "Seed 0 hit 1"]}

    gaps = [t["title"] for t in made_for_you.weekly(None)["tracks"]
            if t["kind"] == "missing" and t["artist"] == "Seed 0"]

    assert gaps == ["Seed 0 hit 0", "Seed 0 hit 1"]


@pytest.mark.parametrize("title, song", [
    ("Cola (Dark Matter edit)", ("cola", ())),
    ("Choose Life (Original 12'' Mix)", ("choose life", ())),
    ("Song - 2011 Remaster", ("song", ())),
    ("Song (Club Mix)", ("song", ())),
    ("Losing My Religion (Live / Acoustic)", ("losing my religion", ("live", "acoustic"))),
    ("Song - Live at Wembley", ("song", ("live",))),
    ("Song (Someone Remix)", ("song", ("remix",))),
    ("Song (Instrumental)", ("song", ("instrumental",))),
    ("Live and Let Die", ("live and let die", ())),
])
def test_studio_cuts_fold_together_and_other_takes_stay_apart(title, song):
    assert made_for_you._song_key(title) == song


def test_a_fresh_library_read_overrides_a_cached_taster_flag(store, world):
    world.owned = {("seed 0 fan 0", "seed 0 fan 0 taster - 2011 remaster")}
    world.taster_owned = {("seed 1 fan 0", "seed 1 fan 0 taster")}

    artists = {track["artist"] for track in made_for_you.weekly(None)["tracks"]}

    assert "Seed 0 fan 0" not in artists
    assert "Seed 1 fan 0" in artists


def test_an_index_that_cannot_answer_drops_the_gaps_and_new_artists_fill_the_list(store, world):
    """None is "I could not look", never "they own nothing": without a reliable
    answer there is no such thing as a missing track, only a guess."""
    world.owned = None

    data = made_for_you.weekly(None)

    assert data["missing_skipped"] is True
    assert len(data["tracks"]) == 25
    assert {t["kind"] for t in data["tracks"]} == {"new_artist"}


def test_ownership_is_checked_again_on_every_read(store, world):
    """Grabbed on Tuesday, in the library by Wednesday: the list should say so."""
    first = made_for_you.weekly(None)
    arrived = first["tracks"][3]
    world.owned = {(arrived["artist"].lower(), arrived["title"].lower())}

    flags = {t["id"]: t["owned"] for t in made_for_you.weekly(None)["tracks"]}

    assert flags[arrived["id"]] is True
    assert sum(flags.values()) == 1


# ---------------------------------------------------------------------------
# A week is a week
# ---------------------------------------------------------------------------

def test_the_same_week_reads_the_stored_list_without_asking_anyone_again(store, world):
    first = made_for_you.weekly(None)
    asked = world.upstream()

    again = made_for_you.weekly(None)

    assert world.upstream() == asked
    assert [t["id"] for t in again["tracks"]] == [t["id"] for t in first["tracks"]]
    assert again["signal"] is None


def test_nothing_offered_in_the_last_eight_weeks_comes_round_again(store, world, monkeypatch):
    first = made_for_you.weekly(None)
    monkeypatch.setattr(made_for_you, "_today", lambda: NEXT_MONDAY)

    second = made_for_you.weekly(None)

    assert second["week"] == "2026-W49"
    assert len(second["tracks"]) == 25
    assert not _keys(first["tracks"]) & _keys(second["tracks"])


def test_what_was_offered_long_ago_may_come_round_again(store, world, monkeypatch):
    first = made_for_you.weekly(None)
    _age_everything(store)
    monkeypatch.setattr(made_for_you, "_today", lambda: MUCH_LATER)

    second = made_for_you.weekly(None)

    assert _keys(second["tracks"]) == _keys(first["tracks"])


def test_a_failed_build_is_not_stored_so_the_next_visit_tries_again(store, world):
    world.fail = True
    broken = made_for_you.weekly(None)
    assert broken["tracks"] == [] and broken["signal"] == "error"

    world.fail = False
    assert len(made_for_you.weekly(None)["tracks"]) == 25


def test_nothing_to_go_on_is_an_empty_list_and_is_not_stored(store, world):
    world.seeds, world.signal = [], "none"

    data = made_for_you.weekly(None)

    assert (data["tracks"], data["signal"]) == ([], "none")
    with store() as conn:
        assert conn.execute("SELECT COUNT(*) FROM made_for_you").fetchone()[0] == 0


def test_a_dead_deezer_is_a_shorter_list_not_an_error(store, world):
    world.fail_tops = True

    data = made_for_you.weekly(None)

    assert len(data["tracks"]) == 25
    assert {t["kind"] for t in data["tracks"]} == {"new_artist"}
    assert data["missing_skipped"] is False      # Deezer failing is not the index failing


# ---------------------------------------------------------------------------
# Rebuild
# ---------------------------------------------------------------------------

def test_rebuild_swaps_the_list_and_never_hands_back_what_it_threw_away(store, world):
    first = made_for_you.weekly(None)

    rebuilt = made_for_you.rebuild(None)

    assert rebuilt["rebuilt"] is True
    assert not _keys(first["tracks"]) & _keys(rebuilt["tracks"])
    assert _keys(made_for_you.weekly(None)["tracks"]) == _keys(rebuilt["tracks"])
    with store() as conn:
        statuses = dict(conn.execute("SELECT status, COUNT(*) FROM made_for_you GROUP BY status").fetchall())
    assert statuses == {"live": 25, "replaced": 25}


def test_a_rebuild_that_finds_nothing_keeps_the_list_you_had(store, world):
    first = made_for_you.weekly(None)
    world.seeds, world.signal = [], "none"

    kept = made_for_you.rebuild(None)

    assert kept["rebuilt"] is False
    assert [t["id"] for t in kept["tracks"]] == [t["id"] for t in first["tracks"]]


# ---------------------------------------------------------------------------
# Not for me
# ---------------------------------------------------------------------------

def test_a_dismissed_track_leaves_the_list_and_cannot_be_dismissed_twice(store, world):
    gone = made_for_you.weekly(None)["tracks"][0]

    assert made_for_you.dismiss(None, gone["id"]) is True
    assert made_for_you.dismiss(None, gone["id"]) is False
    assert gone["id"] not in [t["id"] for t in made_for_you.weekly(None)["tracks"]]


def test_dismissing_every_track_keeps_the_week_empty_until_rebuild(store, world):
    for row in made_for_you.weekly(None)["tracks"]:
        assert made_for_you.dismiss(None, row["id"])
    upstream = world.upstream()

    assert made_for_you.weekly(None)["tracks"] == []
    assert world.upstream() == upstream
    assert made_for_you.rebuild(None)["tracks"]


def test_last_weeks_rows_cannot_be_dismissed(store, world, monkeypatch):
    row_id = made_for_you.weekly(None)["tracks"][0]["id"]
    monkeypatch.setattr(made_for_you, "_today", lambda: NEXT_MONDAY)

    assert made_for_you.dismiss(None, row_id) is False


def test_two_dismissals_of_the_same_row_succeed_only_once(store, world):
    row_id = made_for_you.weekly(None)["tracks"][0]["id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: made_for_you.dismiss(None, row_id), range(2))) == [False, True]


def test_a_dismissed_new_artist_stays_dismissed_after_the_memory_has_expired(store, world, monkeypatch):
    """The eight-week memory forgets; "Not for me" does not."""
    first = made_for_you.weekly(None)["tracks"]
    new = [t for t in first if t["kind"] == "new_artist"]
    banned, kept = new[0], new[1]
    made_for_you.dismiss(None, banned["id"])
    _age_everything(store)
    monkeypatch.setattr(made_for_you, "_today", lambda: MUCH_LATER)

    second = made_for_you.weekly(None)["tracks"]

    artists = {t["artist"] for t in second if t["kind"] == "new_artist"}
    assert banned["artist"] not in artists
    assert kept["artist"] in artists         # control: the memory really had expired


def test_a_dismissed_gap_bans_only_that_track_not_the_artist(store, world, monkeypatch):
    first = made_for_you.weekly(None)["tracks"]
    gap = next(t for t in first if t["kind"] == "missing")
    made_for_you.dismiss(None, gap["id"])
    _age_everything(store)
    monkeypatch.setattr(made_for_you, "_today", lambda: MUCH_LATER)

    second = made_for_you.weekly(None)["tracks"]

    assert (gap["artist"], gap["title"]) not in _keys(second)
    assert any(t["kind"] == "missing" and t["artist"] == gap["artist"] for t in second)


def test_permanent_dismissal_keys_exclude_weekly_recency_and_other_accounts(store, world):
    rows = made_for_you.weekly("alice")["tracks"]
    artist = next(row for row in rows if row["kind"] == "new_artist")
    track = next(row for row in rows if row["kind"] == "missing")
    assert made_for_you.dismissed("alice") == (set(), set())
    assert made_for_you.dismiss("alice", artist["id"])
    assert made_for_you.dismiss("alice", track["id"])

    artist_key, _ = made_for_you.dismissal_keys(artist["artist"], artist["title"])
    recording_key = made_for_you.dismissal_keys(track["artist"], track["title"])
    assert made_for_you.dismissed("alice") == ({artist_key}, {recording_key})
    assert made_for_you.dismissed("bob") == (set(), set())
    assert made_for_you.dismissed(None) == (set(), set())


# ---------------------------------------------------------------------------
# Whose list is it
# ---------------------------------------------------------------------------

def test_accounts_keep_separate_lists_memories_and_dismissals(store, world):
    alice = made_for_you.weekly("alice")
    bob = made_for_you.weekly("bob")
    nobody = made_for_you.weekly(None)       # single-user mode has no account at all

    ids = [{t["id"] for t in d["tracks"]} for d in (alice, bob, nobody)]
    assert not (ids[0] & ids[1]) and not (ids[0] & ids[2]) and not (ids[1] & ids[2])
    # Alice having been offered these does not use them up for Bob.
    assert _keys(bob["tracks"]) == _keys(alice["tracks"])

    assert made_for_you.dismiss("bob", alice["tracks"][0]["id"]) is False
    assert made_for_you.dismiss("alice", alice["tracks"][0]["id"]) is True
    assert len(made_for_you.weekly("bob")["tracks"]) == 25
    assert len(made_for_you.weekly("alice")["tracks"]) == 24


def test_deleting_an_account_clears_its_list_and_refuses_to_recreate_it(store, world):
    alice = made_for_you.weekly("alice")["tracks"]
    assert made_for_you.dismiss("alice", alice[0]["id"])
    bob = made_for_you.weekly("bob")["tracks"]

    auth.delete_user("alice")

    assert made_for_you.weekly("alice")["tracks"] == []
    assert made_for_you.weekly("bob")["tracks"] == bob
    with store() as conn:
        assert conn.execute("SELECT COUNT(*) FROM made_for_you WHERE user_id = 'alice'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM made_for_you_dismissed WHERE user_id = 'alice'").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import app

    # Single-user mode with no API key: open, so these test the routes, not the login.
    monkeypatch.setattr(middleware, "_check_users_exist", lambda: False)
    monkeypatch.setattr(middleware, "get_setting", lambda key, default="": default)
    monkeypatch.setattr(middleware, "_check_rate_limit", lambda ip: (True, 1))
    return TestClient(app.app, raise_server_exceptions=False)


def test_the_weekly_route_returns_this_weeks_list(store, world, client):
    response = client.get("/api/discover/weekly")
    data = response.json()

    assert response.headers["Cache-Control"] == "private, no-store"
    assert len(data["tracks"]) == 25
    assert (data["week"], data["week_number"]) == ("2026-W48", 48)


def test_not_for_me_through_the_route(store, world, client):
    gone = client.get("/api/discover/weekly").json()["tracks"][0]["id"]

    assert client.post(f"/api/discover/weekly/{gone}/dismiss").json() == {"dismissed": True}
    assert client.post(f"/api/discover/weekly/{gone}/dismiss").status_code == 404
    assert client.post("/api/discover/weekly/999999/dismiss").status_code == 404
    assert gone not in [t["id"] for t in client.get("/api/discover/weekly").json()["tracks"]]


def test_rebuild_through_the_route(store, world, client):
    first = client.get("/api/discover/weekly").json()

    rebuilt = client.post("/api/discover/weekly/rebuild").json()

    assert rebuilt["rebuilt"] is True
    assert not _keys(first["tracks"]) & _keys(rebuilt["tracks"])


def test_weekly_bulk_payload_keeps_hyphenated_artist_and_track_durations(store, client, monkeypatch):
    from routes import bulk

    monkeypatch.setattr(bulk, "db_conn", store)
    monkeypatch.setattr(bulk, "spawn_daemon_thread", lambda *args: None)
    response = client.post("/api/bulk-import-async", json={
        "songs": "Jay-Z - Hard Knock Life\nRadiohead-Creep",
        "playlist_durations": {"Jay-Z - Hard Knock Life": 239, "Radiohead-Creep": 238},
        "create_playlist": True,
        "use_playlists_dir": True,
        "playlist_name": "Made for you, week 48",
    })

    assert response.status_code == 200, response.text
    with store() as conn:
        tracks = conn.execute("""SELECT artist, song, playlist_seconds FROM bulk_import_tracks
                                 WHERE import_id = ? ORDER BY line_num""", (response.json()["import_id"],)).fetchall()
    assert tracks == [("Jay-Z", "Hard Knock Life", 239), ("Radiohead", "Creep", 238)]
