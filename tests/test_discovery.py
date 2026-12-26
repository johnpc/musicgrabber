"""Discovery: does it find artists you do not already have, and the right ones?

The identity cases here are not invented. Every one is a real failure observed
while researching this, including the day discovery recommended Spanish-language
worship music because a compilation credit called "Jay Burnett" was matched to
"Marcos Brunet" on popularity alone.

Apple's answers are stubbed so the suite stays offline and deterministic, but the
matching, ranking and de-duplication are the real thing.
"""

import os
import sys
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from library import discovery
from core import db


@pytest.fixture(autouse=True)
def _no_native_plays(monkeypatch):
    """Native's own play history is the first taste signal, so a test of any other
    one must not be answered by whatever the real database happens to hold. The
    Native tests below put their own plays back."""
    monkeypatch.setattr(discovery.play_history, "top_artists", lambda user_id, days=0, limit=50: [])


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


def _apple(monkeypatch, *, search=None, related=None, top=None, fail=False, owned=None):
    """Stand in for Apple and the library, recording what was asked for.

    `related` is one list for everybody, or a dict of lists by artist id. `owned`
    is the set of artist identities the library holds; None means the index could
    not answer, which is a different thing entirely and is tested.
    """
    calls = []

    def fake_get(path, params=None):
        calls.append(path)
        if fail:
            raise discovery.apple_catalogue.AppleCatalogueError("Apple is having a day")
        if path == "/search":
            return {"results": {"artists": {"data": search or []}}}
        if "/similar-artists" in path:
            found = related.get(path.split("/")[2]) if isinstance(related, dict) else related
            return {"data": found or []}
        if "/top-songs" in path:
            return {"data": top or []}
        return {}

    monkeypatch.setattr(discovery.apple_catalogue, "get", fake_get)
    monkeypatch.setattr(discovery, "_listenbrainz_related", lambda name: [])
    monkeypatch.setattr(discovery, "get_setting",
                        lambda key, default=None, user_id=None: "/music")
    monkeypatch.setattr(discovery.library_index, "known_artists", lambda root: owned)
    monkeypatch.setattr(discovery.library_index, "find_by_tags",
                        lambda root, artist, title: None)
    discovery.reset_cache()
    return calls


def _artist(name, id="1"):
    return {"id": str(id), "attributes": {"name": name, "artwork": {"url": f"http://img/{id}/{{w}}x{{h}}.jpg"}}}


def _names(entries):
    return [e["artist"] for e in entries]


def _track(title, id="1", preview="http://preview/x.m4a", artist="X"):
    return {"id": str(id), "attributes": {
        "name": title, "artistName": artist, "durationInMillis": 200_000,
        "previews": [{"url": preview}] if preview else [],
        "artwork": {"url": "http://cover/{w}x{h}.jpg"}}}


# ---------------------------------------------------------------------------
# Identity: the bugs that made discovery embarrassing
# ---------------------------------------------------------------------------

def test_the_best_known_of_two_equal_names_is_the_one_you_meant(monkeypatch):
    """Apple lists the best known first, and nothing here may reshuffle that."""
    _apple(monkeypatch, search=[
        _artist("Pendulum", 118007099), _artist("Pendulum", 76981412), _artist("Gaias Pendulum", 582195)])

    assert discovery.resolve_artist("Pendulum")["id"] == "118007099"


def test_a_different_band_with_a_similar_name_is_not_the_one_you_meant(monkeypatch):
    _apple(monkeypatch, search=[_artist("Nirvana Tribute Band", 1), _artist("Nirvana", 2)])

    assert discovery.resolve_artist("Nirvana")["id"] == "2"


def test_a_name_nobody_has_is_refused_rather_than_guessed(monkeypatch):
    """The worship-music incident, pinned down.

    "Jay Burnett" is a compilation producer with no presence to speak of. Picking the
    most popular near-miss gave Marcos Brunet, and from there an entire row of
    Spanish-language worship music off the back of one compilation credit.
    """
    _apple(monkeypatch, search=[
        _artist("Marcos Brunet", 146114),
        _artist("Jay Bennett", 66),
        _artist("Haley Bennett", 239),
    ])

    assert discovery.resolve_artist("Jay Burnett") is None


def test_a_leading_the_does_not_make_it_a_different_band(monkeypatch):
    _apple(monkeypatch, search=[_artist("Chemical Brothers", 7)])

    assert discovery.resolve_artist("The Chemical Brothers")["id"] == "7"


def test_an_obscure_but_correct_match_beats_a_popular_wrong_one(monkeypatch):
    """Popularity only breaks ties between genuine matches; it never overrules."""
    _apple(monkeypatch, search=[
        _artist("Gotan Project", 117850),
        _artist("PF Project", 144),
    ])

    assert discovery.resolve_artist("PF Project")["name"] == "PF Project"


def test_nothing_at_all_is_an_answer(monkeypatch):
    _apple(monkeypatch, search=[])
    assert discovery.resolve_artist("zzqqxx no such artist") is None
    assert discovery.resolve_artist("") is None
    assert discovery.resolve_artist(None) is None


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------

def test_similar_artists_returns_the_related_list(monkeypatch):
    _apple(monkeypatch,
            search=[_artist("Pendulum", 281)],
            related=[_artist("The Qemists", 1), _artist("Camo & Krooked", 2),
                     _artist("Sub Focus", 3)])

    assert _names(discovery.similar_artists("Pendulum")) == [
        "The Qemists", "Camo & Krooked", "Sub Focus"]


def test_the_artist_you_asked_about_is_not_a_discovery(monkeypatch):
    _apple(monkeypatch,
            search=[_artist("Orbital", 9)],
            related=[_artist("Orbital", 9), _artist("The Orb", 10)])

    assert _names(discovery.similar_artists("Orbital")) == ["The Orb"]


def test_listenbrainz_fills_in_when_apple_has_nothing(monkeypatch):
    """The old source earns its keep on artists Apple has never heard of."""
    _apple(monkeypatch, search=[])
    monkeypatch.setattr(discovery, "_listenbrainz_related",
                        lambda name: [{"artist": "Some Obscure Act", "apple_id": None, "picture": None},
                                      {"artist": "Another One", "apple_id": None, "picture": None}])

    assert _names(discovery.similar_artists("Whoever")) == ["Some Obscure Act", "Another One"]


def test_enough_from_apple_saves_troubling_anybody_else(monkeypatch):
    """MusicBrainz asks for one request a second; do not spend that for nothing."""
    calls = _apple(monkeypatch,
                   search=[_artist("Pendulum", 281)],
                   related=[_artist(f"Act {i}", i) for i in range(20)])
    called = []
    monkeypatch.setattr(discovery, "_listenbrainz_related",
                        lambda name: called.append(name) or [])

    discovery.similar_artists("Pendulum", limit=8)

    assert called == []
    assert len([c for c in calls if "/similar-artists" in c]) == 1


def test_a_short_list_is_filled_with_the_artists_like_those_artists(monkeypatch):
    """The Prodigy's twenty lookalikes left one artist not already in the library.

    Owned artists are still asked for theirs: they are a poor suggestion but a
    perfectly good signpost.
    """
    _apple(monkeypatch,
           search=[_artist("The Prodigy", 1)],
           related={"1": [_artist("Orbital", 2), _artist("Overseer", 3)],
                    "2": [_artist("The Prodigy", 1), _artist("Leftfield", 4), _artist("Underworld", 5)],
                    "3": [_artist("Hybrid", 6), _artist("Leftfield", 4)]},
           owned={"orbital"})

    assert _names(discovery.similar_artists("The Prodigy")) == [
        "Overseer", "Hybrid", "Leftfield", "Underworld"]


def test_duplicates_across_sources_appear_once(monkeypatch):
    _apple(monkeypatch,
            search=[_artist("Pendulum", 281)],
            related=[_artist("Netsky", 100)])
    monkeypatch.setattr(discovery, "_listenbrainz_related",
                        lambda name: [{"artist": "netsky", "apple_id": None, "picture": None},
                                      {"artist": "Sub Focus", "apple_id": None, "picture": None}])

    assert _names(discovery.similar_artists("Pendulum", limit=10)) == ["Netsky", "Sub Focus"]


def test_the_limit_is_honoured(monkeypatch):
    _apple(monkeypatch,
            search=[_artist("X", 1)],
            related=[_artist(f"Act {i}", i) for i in range(20)])

    assert len(discovery.similar_artists("X", limit=5)) == 5


def test_a_cached_short_request_does_not_limit_a_later_larger_request(monkeypatch):
    _apple(monkeypatch, search=[_artist("Pendulum", 100)], related=[_artist("Netsky", 100)])
    monkeypatch.setattr(discovery, "_listenbrainz_related", lambda name: [{"artist": "Sub Focus"}])

    assert _names(discovery.similar_artists("Pendulum", limit=1)) == ["Netsky"]
    assert _names(discovery.similar_artists("Pendulum", limit=2)) == ["Netsky", "Sub Focus"]


# ---------------------------------------------------------------------------
# Rule 4: discovery is a nicety and must never break the page
# ---------------------------------------------------------------------------

def test_an_upstream_on_fire_is_an_empty_list_not_an_exception(monkeypatch):
    _apple(monkeypatch, fail=True)

    assert discovery.resolve_artist("Pendulum") is None
    assert discovery.similar_artists("Pendulum") == []
    assert discovery.artist_taster("Pendulum") is None
    assert discovery.artist_taster("Pendulum", apple_id="281") is None


def test_a_second_ask_does_not_hit_the_network_again(monkeypatch):
    """The whole point is clicking artist to artist; do not pay each time."""
    calls = _apple(monkeypatch,
                    search=[_artist("Pendulum", 281)],
                    related=[_artist("Netsky", 1)])

    discovery.similar_artists("Pendulum")
    after_first = len(calls)
    discovery.similar_artists("Pendulum")

    assert len(calls) == after_first


# ---------------------------------------------------------------------------
# A suggestion you already own is not a discovery
# ---------------------------------------------------------------------------

def test_artists_already_in_the_library_are_not_offered_as_new(monkeypatch):
    """The complaint that prompted this: "I have tons of that already".

    Asking about Therapy? suggested Nirvana, Faith No More and The Smashing
    Pumpkins, all of which were sitting in the library. Measured across eight
    real seeds, 61% of raw suggestions were already owned, rising to 90% for
    Taylor Swift.
    """
    _apple(monkeypatch,
            search=[_artist("Therapy?", 1)],
            related=[_artist("Nirvana", 2), _artist("Life of Agony", 3),
                     _artist("Faith No More", 4), _artist("L7", 5)],
            owned={"nirvana", "faith no more"})

    assert _names(discovery.similar_artists("Therapy?")) == ["Life of Agony", "L7"]


def test_an_index_that_cannot_answer_does_not_empty_the_page(monkeypatch):
    """None is "I could not look", not "they own nothing".

    Treating the two the same would either suggest their whole collection back
    at them or, here, filter everything away and show a blank page. Showing a few
    familiar names is the better failure.
    """
    _apple(monkeypatch,
            search=[_artist("Therapy?", 1)],
            related=[_artist("Nirvana", 2), _artist("L7", 3)],
            owned=None)

    assert _names(discovery.similar_artists("Therapy?")) == ["Nirvana", "L7"]


def test_ownership_filtering_can_be_turned_off(monkeypatch):
    _apple(monkeypatch,
            search=[_artist("Therapy?", 1)],
            related=[_artist("Nirvana", 2), _artist("L7", 3)],
            owned={"nirvana"})

    assert _names(discovery.similar_artists("Therapy?", exclude_owned=False)) == ["Nirvana", "L7"]


def test_owning_a_collaboration_counts_as_owning_the_artist(monkeypatch):
    """The library tags a credit, not an identity.

    A library holding "Pendulum feat. Jasmine Yee" does own Pendulum, and
    `known_artists` expands credits to identities so this lines up. Real cases:
    Duke Dumont and The Qemists were both hiding inside collaborations.
    """
    _apple(monkeypatch,
            search=[_artist("Sub Focus", 1)],
            related=[_artist("Pendulum", 2), _artist("Netsky", 3)],
            owned={"pendulum"})     # as expanded from "Pendulum feat. Jasmine Yee"

    assert _names(discovery.similar_artists("Sub Focus")) == ["Netsky"]


# ---------------------------------------------------------------------------
# A track to introduce them by
# ---------------------------------------------------------------------------

def test_the_taster_skips_a_track_you_already_have(monkeypatch):
    """Not simply the biggest hit.

    The famous one is the one they are most likely to already own, and a track
    they own is a wasted introduction. Real case: Radiohead moves off "Creep",
    which was in the library, onto "Let Down", which was not.
    """
    _apple(monkeypatch,
            search=[_artist("Radiohead", 1)],
            top=[_track("Creep", id=10), _track("Let Down", id=11)])
    have = {"creep"}
    monkeypatch.setattr(discovery.library_index, "find_by_tags",
                        lambda root, artist, title: ["/x"] if title.casefold() in have else [])

    taster = discovery.artist_taster("Radiohead")

    assert taster["title"] == "Let Down"
    assert taster["preview_url"] == "http://preview/x.m4a"


def test_owning_the_whole_top_ten_still_gets_you_a_track(monkeypatch):
    """Karl owns all ten of Nirvana's top tracks. Verified, not assumed.

    At that point digging for an obscurity nobody chose is worse than saying
    plainly that they have it.
    """
    _apple(monkeypatch,
            search=[_artist("Nirvana", 1)],
            top=[_track("Smells Like Teen Spirit", id=10), _track("Lithium", id=11)])
    monkeypatch.setattr(discovery.library_index, "find_by_tags",
                        lambda root, artist, title: ["/x"])

    taster = discovery.artist_taster("Nirvana")

    assert taster["title"] == "Smells Like Teen Spirit"
    assert taster["owned"] is True


def test_a_track_without_a_preview_is_no_use_for_hovering(monkeypatch):
    _apple(monkeypatch,
            search=[_artist("X", 1)],
            top=[_track("Silent One", id=10, preview=""), _track("Audible One", id=11)])

    assert discovery.artist_taster("X")["title"] == "Audible One"


def test_a_known_apple_id_skips_the_lookup(monkeypatch):
    """The rabbit hole already has the id; do not pay to find it again."""
    calls = _apple(monkeypatch, top=[_track("Run You")])

    taster = discovery.artist_taster("The Qemists", apple_id="4242")

    assert taster["title"] == "Run You"
    assert taster["cover"] == "http://cover/300x300.jpg" and taster["duration"] == 200
    assert "/search" not in calls


def test_a_guest_spot_is_not_an_introduction(monkeypatch):
    """Apple files Ed Sheeran's "Bad Habits" among Bring Me The Horizon's own."""
    _apple(monkeypatch, top=[
        _track("Bad Habits (feat. Bring Me The Horizon)", artist="Ed Sheeran"),
        _track("Kingslayer", artist="Bring Me The Horizon & BABYMETAL")])

    assert discovery.artist_taster("Bring Me The Horizon", apple_id="1")["title"] == "Kingslayer"


def test_an_artist_with_no_tracks_is_no_taster(monkeypatch):
    _apple(monkeypatch, search=[_artist("X", 1)], top=[])
    assert discovery.artist_taster("X") is None


def test_a_taster_is_not_fetched_twice(monkeypatch):
    calls = _apple(monkeypatch, top=[_track("Run You")])
    discovery.artist_taster("Q", apple_id="7")
    first = len(calls)
    discovery.artist_taster("Q", apple_id="7")
    assert len(calls) == first


def test_resolving_the_same_name_twice_does_not_ask_twice(monkeypatch):
    """The rabbit hole resolves the same artists over and over."""
    calls = _apple(monkeypatch, search=[_artist("Pendulum", 281)])
    discovery.resolve_artist("Pendulum")
    first = len(calls)
    discovery.resolve_artist("Pendulum")
    assert len(calls) == first


def test_a_name_that_resolves_to_nobody_is_remembered_as_such(monkeypatch):
    """"No such artist" is an answer worth caching too."""
    calls = _apple(monkeypatch, search=[_artist("Marcos Brunet", 146114)])
    assert discovery.resolve_artist("Jay Burnett") is None
    first = len(calls)
    assert discovery.resolve_artist("Jay Burnett") is None
    assert len(calls) == first


def test_a_failing_upstream_is_not_cached_as_an_answer(monkeypatch):
    """A 503 is a bad moment, not a fact about the artist."""
    calls = _apple(monkeypatch, search=[_artist("Pendulum", 281)], fail=True)
    discovery.resolve_artist("Pendulum")
    first = len(calls)
    discovery.resolve_artist("Pendulum")
    assert len(calls) > first, "a transient failure must not be remembered"


# ---------------------------------------------------------------------------
# Taste seeds: Navidrome, then Plex, then the library, then downloads, never blended
# ---------------------------------------------------------------------------

def _settings(values):
    """A fake get_setting that answers from a dict, falling back to the schema default.

    Real get_setting also consults env vars and the DB; taste_seeds only cares
    that it gets a string back for a given key, so this is all the tests need.
    """
    def fake(key, default="", user_id=None):
        return values.get(key, default)
    return fake


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeConn:
    """Stands in for a sqlite3 connection; every query gets the same canned rows.

    Fine here because each test only ever runs one query through a given fake
    connection: the library-artist tally or the jobs-artist tally, never both.
    """
    def __init__(self, rows):
        self._rows = rows

    def execute(self, query, params=None):
        return _FakeCursor(self._rows)


def _fake_index_conn(rows):
    @contextmanager
    def _ctx(*, read_only=False):
        yield _FakeConn(rows)
    return _ctx


def _fake_db_conn(rows):
    @contextmanager
    def _ctx():
        yield _FakeConn(rows)
    return _ctx


def _broken_index_conn(*, read_only=False):
    raise RuntimeError("no library index in this test")


def _broken_db_conn():
    raise RuntimeError("no database in this test")


def test_navidrome_seeds_win_when_available(monkeypatch):
    """Navidrome, when configured at all, beats the library and downloads outright.

    Play counts are the cleanest weighted signal on offer (see
    docs/music-discovery-research.md section 9), so it goes first and, if it
    answers, nothing else gets a look-in.
    """
    monkeypatch.setattr(discovery, "get_setting", _settings({
        "navidrome_url": "http://nav.example",
        "navidrome_user": "karl",
        "navidrome_pass": "hunter2",
    }))
    payload = {
        "subsonic-response": {
            "status": "ok",
            "albumList2": {"album": [
                {"artist": "Pendulum", "playCount": 12},
                {"artist": "Pendulum", "playCount": 3},
                {"artist": "Various Artists", "playCount": 999},
                {"artist": "Chase & Status", "playCount": 5},
            ]},
        }
    }
    monkeypatch.setattr(discovery.httpx, "get", lambda *a, **k: _Resp(payload))

    seeds, signal = discovery.taste_seeds()

    assert signal == "navidrome"
    # Order is a random draw (see pick_seeds), so ask whether it is there, not
    # where. Both artists are in a pool far shorter than the twelve requested,
    # so both must come back regardless of the draw.
    assert {
        "artist": "Pendulum",
        "reason": "Because you listen to Pendulum",
        "weight": 15,
    } in seeds
    assert all(s["artist"] != "Various Artists" for s in seeds)


def test_falls_back_to_the_library_when_navidrome_is_not_configured(monkeypatch):
    monkeypatch.setattr(discovery, "get_setting", _settings({}))
    rows = [("Metallica", 200), ("Various Artists", 999), ("Green Day", 150)]
    monkeypatch.setattr(discovery.library_index, "index_conn", _fake_index_conn(rows))

    seeds, signal = discovery.taste_seeds()

    assert signal == "library"
    assert {
        "artist": "Metallica",
        "reason": "Because your library is full of Metallica",
        "weight": 200,
    } in seeds
    assert all(s["artist"] != "Various Artists" for s in seeds)


def test_falls_back_to_downloads_when_neither_navidrome_nor_the_library_answer(monkeypatch):
    """The weakest signal, but a real one. On a real box `jawed`, a YouTube test
    video, topped this list, which is exactly why it is tried last."""
    monkeypatch.setattr(discovery, "get_setting", _settings({}))
    monkeypatch.setattr(discovery.library_index, "index_conn", _broken_index_conn)
    rows = [("jawed", 1078), ("Various Artists", 40), ("Test Artist", 12)]
    monkeypatch.setattr(db, "db_conn", _fake_db_conn(rows))

    seeds, signal = discovery.taste_seeds()

    assert signal == "downloads"
    assert {
        "artist": "jawed",
        "reason": "Because you downloaded jawed",
        "weight": 1078,
    } in seeds
    assert all(s["artist"] != "Various Artists" for s in seeds)


def test_a_navidrome_error_falls_through_to_the_library_rather_than_giving_up(monkeypatch):
    """Rule 5 again: a dead Navidrome must not sink the library seed too."""
    monkeypatch.setattr(discovery, "get_setting", _settings({
        "navidrome_url": "http://nav.example",
        "navidrome_user": "karl",
        "navidrome_pass": "hunter2",
    }))

    def exploding_get(*a, **k):
        raise RuntimeError("Navidrome is having a day")

    monkeypatch.setattr(discovery.httpx, "get", exploding_get)
    monkeypatch.setattr(discovery.library_index, "index_conn",
                        _fake_index_conn([("Metallica", 200)]))

    seeds, signal = discovery.taste_seeds()

    assert signal == "library"
    assert [s["artist"] for s in seeds] == ["Metallica"]


PLEX = {"plex_url": "http://plex.example:32400/", "plex_token": "tok"}


def _fake_plex(monkeypatch, sections, tracks_by_section, asked=None):
    """Stand in for Plex: its sections, then each section's most-played tracks."""
    class Client:
        def __init__(self, timeout=None, headers=None):
            self.headers = headers

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url, params=None):
            if asked is not None:
                asked.append((url, params, self.headers.get("X-Plex-Token")))
            if url.endswith("/library/sections"):
                return _Resp({"MediaContainer": {"Directory": sections}})
            key = url.split("/library/sections/")[1].split("/")[0]
            return _Resp({"MediaContainer": {"Metadata": tracks_by_section.get(key, [])}})

    monkeypatch.setattr(discovery.httpx, "Client", Client)


def test_plex_play_counts_seed_discovery_when_navidrome_is_not_there(monkeypatch):
    """Tracks fold into album artists by play count, featured guests and all.
    A compilation's songs count for whoever sang them (originalTitle), never
    for "Various Artists"."""
    monkeypatch.setattr(discovery, "get_setting", _settings(PLEX))
    asked = []
    _fake_plex(monkeypatch, [{"key": "3", "type": "artist"}, {"key": "1", "type": "movie"}], {"3": [
        {"grandparentTitle": "Pendulum", "viewCount": 12},
        {"grandparentTitle": "Pendulum", "viewCount": 3},
        # What a real Plex sends for a track tagged with a guest on the band's own album.
        {"grandparentTitle": "Pendulum", "originalTitle": "Pendulum feat. Liam Howlett", "viewCount": 4},
        {"grandparentTitle": "Various Artists", "originalTitle": "Chase & Status", "viewCount": 5},
        {"grandparentTitle": "Various Artists", "viewCount": 99},
        {"grandparentTitle": "Never Played"},
    ]}, asked)

    seeds, signal = discovery.taste_seeds()

    assert signal == "plex"
    assert {"artist": "Pendulum", "reason": "Because you listen to Pendulum", "weight": 19} in seeds
    assert {"artist": "Chase & Status", "reason": "Because you listen to Chase & Status", "weight": 5} in seeds
    assert {s["artist"] for s in seeds} == {"Pendulum", "Chase & Status"}
    # Only the music section, its tracks, most played first; the films are left alone.
    urls = [url for url, _, _ in asked]
    assert urls == ["http://plex.example:32400/library/sections",
                    "http://plex.example:32400/library/sections/3/all"]
    assert asked[1][1]["type"] == 10 and asked[1][1]["sort"] == "viewCount:desc"
    assert all(token == "tok" for _, _, token in asked)


def test_navidrome_still_comes_before_plex(monkeypatch):
    monkeypatch.setattr(discovery, "get_setting", _settings({
        **PLEX, "navidrome_url": "http://nav.example", "navidrome_user": "karl", "navidrome_pass": "hunter2",
    }))
    monkeypatch.setattr(discovery.httpx, "get", lambda *a, **k: _Resp({"subsonic-response": {
        "status": "ok", "albumList2": {"album": [{"artist": "Metallica", "playCount": 4}]}}}))
    _fake_plex(monkeypatch, [{"key": "3", "type": "artist"}],
               {"3": [{"grandparentTitle": "Pendulum", "viewCount": 12}]})

    seeds, signal = discovery.taste_seeds()

    assert signal == "navidrome"
    assert [s["artist"] for s in seeds] == ["Metallica"]


def test_a_plex_with_nothing_played_falls_through_to_the_library(monkeypatch):
    monkeypatch.setattr(discovery, "get_setting", _settings(PLEX))
    _fake_plex(monkeypatch, [{"key": "3", "type": "artist"}], {"3": [{"grandparentTitle": "Pendulum"}]})
    monkeypatch.setattr(discovery.library_index, "index_conn", _fake_index_conn([("Metallica", 200)]))

    assert discovery.taste_seeds()[1] == "library"


def test_a_plex_error_falls_through_to_the_library_rather_than_giving_up(monkeypatch):
    monkeypatch.setattr(discovery, "get_setting", _settings(PLEX))

    class Exploding:
        def __init__(self, *a, **k):
            raise RuntimeError("Plex is having a day")

    monkeypatch.setattr(discovery.httpx, "Client", Exploding)
    monkeypatch.setattr(discovery.library_index, "index_conn", _fake_index_conn([("Metallica", 200)]))

    assert discovery.taste_seeds()[1] == "library"


def _native_plays(monkeypatch, rows):
    """Native's play history as `play_history.top_artists` reports it, recording the question."""
    asked = {}

    def fake(user_id, days=0, limit=50):
        asked.update(user_id=user_id, days=days)
        return rows

    monkeypatch.setattr(discovery.play_history, "top_artists", fake)
    return asked


def test_native_plays_lead_once_there_are_enough_of_them(monkeypatch):
    """Our own scrobbles are this account's listening and the most recent signal
    on offer, so with enough of them they beat everything else outright."""
    asked = _native_plays(monkeypatch, [
        {"artist": "Pendulum", "plays": 15, "tracks": 6, "last_played": "2026-11-20"},
        {"artist": "Chase & Status", "plays": 8, "tracks": 4, "last_played": "2026-11-19"},
    ])

    seeds, signal = discovery.taste_seeds(user_id="karl")

    assert signal == "native"
    assert {
        "artist": "Pendulum",
        "reason": "Because you have been playing Pendulum",
        "weight": 15,
    } in seeds
    assert len(seeds) == 2
    assert asked == {"user_id": "karl", "days": 30}      # this account, the last thirty days


def test_native_comes_before_navidrome(monkeypatch):
    monkeypatch.setattr(discovery, "get_setting", _settings({
        "navidrome_url": "http://nav.example",
        "navidrome_user": "karl",
        "navidrome_pass": "hunter2",
    }))
    monkeypatch.setattr(discovery.httpx, "get", lambda *a, **k: pytest.fail("Navidrome was asked"))
    _native_plays(monkeypatch, [{"artist": "Pendulum", "plays": 25}])

    assert discovery.taste_seeds()[1] == "native"


def test_a_thin_native_history_is_left_to_the_rest_of_the_chain(monkeypatch):
    """Nineteen plays is a few test plays, not a taste. A media server with years
    of counts must not be outvoted by a fresh install."""
    monkeypatch.setattr(discovery, "get_setting", _settings({}))
    monkeypatch.setattr(discovery.library_index, "index_conn", _fake_index_conn([("Metallica", 200)]))
    _native_plays(monkeypatch, [{"artist": "Pendulum", "plays": 19}])

    seeds, signal = discovery.taste_seeds()

    assert signal == "library"
    assert all(s["artist"] != "Pendulum" for s in seeds)


def test_twenty_plays_is_enough(monkeypatch):
    _native_plays(monkeypatch, [{"artist": "Pendulum", "plays": 12}, {"artist": "Netsky", "plays": 8}])

    assert discovery.taste_seeds()[1] == "native"


def test_various_artists_is_neither_a_native_seed_nor_a_native_play(monkeypatch):
    """A hundred plays of a compilation is not a taste, and must not count towards
    having enough of one either."""
    monkeypatch.setattr(discovery, "get_setting", _settings({}))
    monkeypatch.setattr(discovery.library_index, "index_conn", _fake_index_conn([("Metallica", 200)]))
    _native_plays(monkeypatch, [
        {"artist": "Various Artists", "plays": 100},
        {"artist": "Pendulum", "plays": 5},
    ])

    seeds, signal = discovery.taste_seeds()

    assert signal == "library"
    assert all(s["artist"] != "Various Artists" for s in seeds)


def test_a_native_history_that_cannot_be_read_falls_through_rather_than_giving_up(monkeypatch):
    """Rule 5 again: a broken play history must not sink the library seed too."""
    monkeypatch.setattr(discovery, "get_setting", _settings({}))
    monkeypatch.setattr(discovery.library_index, "index_conn", _fake_index_conn([("Metallica", 200)]))

    def broken(user_id, days=0, limit=50):
        raise RuntimeError("no database in this test")

    monkeypatch.setattr(discovery.play_history, "top_artists", broken)

    assert discovery.taste_seeds()[1] == "library"


def test_a_totally_dead_set_of_sources_returns_the_none_signal(monkeypatch):
    monkeypatch.setattr(discovery, "get_setting", _settings({}))
    monkeypatch.setattr(discovery.library_index, "index_conn", _broken_index_conn)
    monkeypatch.setattr(db, "db_conn", _broken_db_conn)

    assert discovery.taste_seeds() == ([], "none")


# ---------------------------------------------------------------------------
# Picking seeds: the same five rows every visit is how a feature goes stale
# ---------------------------------------------------------------------------

def _pool(n):
    return [{"artist": f"Artist {i}", "reason": "r", "weight": n - i} for i in range(n)]


def test_the_same_pool_does_not_produce_the_same_five_every_time():
    """The whole point. Twenty visits to a forty-artist pool must not be
    twenty identical pages."""
    draws = {tuple(s["artist"] for s in discovery.pick_seeds(_pool(40), 5)) for _ in range(20)}
    assert len(draws) > 1, "seed selection is deterministic, which is what we just fixed"

    seen = {a for draw in draws for a in draw}
    assert len(seen) > 5, f"only ever saw {seen}, which is the old behaviour wearing a hat"


def test_the_draw_still_favours_what_you_actually_listen_to():
    """Random, but not indifferent: your top artist should turn up far more
    often than your fortieth, or this is just a shuffle of everything you own."""
    pool = _pool(40)
    counts = {"Artist 0": 0, "Artist 39": 0}
    for _ in range(400):
        for seed in discovery.pick_seeds(pool, 5):
            if seed["artist"] in counts:
                counts[seed["artist"]] += 1
    assert counts["Artist 0"] > counts["Artist 39"] * 3, counts


def test_a_draw_never_repeats_an_artist():
    for _ in range(50):
        picked = [s["artist"] for s in discovery.pick_seeds(_pool(40), 12)]
        assert len(picked) == len(set(picked))


def test_a_pool_smaller_than_the_draw_comes_back_whole():
    """Three artists and a request for twelve is a new install, not an error."""
    picked = discovery.pick_seeds(_pool(3), 12)
    assert sorted(s["artist"] for s in picked) == ["Artist 0", "Artist 1", "Artist 2"]
    assert discovery.pick_seeds([], 12) == []


def test_seeds_are_drawn_from_a_pool_deeper_than_the_page_needs(monkeypatch):
    """Asking the library for five and drawing five from it would change nothing;
    the depth is where the variety comes from."""
    asked = []
    monkeypatch.setattr(discovery, "get_setting", _settings({}))
    monkeypatch.setattr(discovery, "_library_seeds",
                        lambda user_id, limit: asked.append(limit) or _pool(40))

    seeds, signal = discovery.taste_seeds(limit=5)

    assert asked == [discovery._SEED_POOL]
    assert discovery._SEED_POOL > 5
    assert len(seeds) == 5


# ---------------------------------------------------------------------------
# Discovery rows: one row of suggestions per seed
# ---------------------------------------------------------------------------

def test_discovery_rows_skips_a_seed_whose_suggestions_are_all_filtered_out(monkeypatch):
    """A seed `similar_artists` had nothing new to offer for should not become
    an empty row; it should simply not appear."""
    monkeypatch.setattr(discovery, "taste_seeds", lambda user_id=None, limit=12: (
        [
            {"artist": "Fully Owned Artist", "reason": "Because you listen to Fully Owned Artist", "weight": 10},
            {"artist": "Pendulum", "reason": "Because you listen to Pendulum", "weight": 5},
        ],
        "navidrome",
    ))

    def fake_similar(name, limit=25, *, user_id=None, exclude_owned=True):
        if name == "Fully Owned Artist":
            return []          # everything on offer was already in the library
        return [{"artist": "The Qemists", "apple_id": "1", "picture": None}]

    monkeypatch.setattr(discovery, "similar_artists", fake_similar)

    rows, signal = discovery.discovery_rows(limit=5)

    assert signal == "navidrome"
    assert [r["seed"] for r in rows] == ["Pendulum"]
    assert rows[0]["reason"] == "Because you listen to Pendulum"
    assert rows[0]["artists"] == [{"artist": "The Qemists", "apple_id": "1", "picture": None}]


def test_discovery_rows_honours_the_limit(monkeypatch):
    """Eight seeds all answer; only three rows should come back."""
    seeds = [
        {"artist": f"Artist {i}", "reason": f"Because you listen to Artist {i}", "weight": 10 - i}
        for i in range(8)
    ]
    monkeypatch.setattr(discovery, "taste_seeds", lambda user_id=None, limit=12: (seeds, "navidrome"))
    monkeypatch.setattr(
        discovery, "similar_artists",
        lambda name, limit=25, *, user_id=None, exclude_owned=True:
            [{"artist": f"{name} fan", "apple_id": "1", "picture": None}],
    )

    rows, signal = discovery.discovery_rows(limit=3)

    assert signal == "navidrome"
    assert len(rows) == 3


def test_the_rows_report_where_their_seeds_came_from(monkeypatch):
    """The empty-page message depends on knowing this.

    "You have not listened to anything yet" and "we found nothing new for you"
    are different problems with different answers, and the caller cannot tell
    them apart from an empty list alone. Returning the signal alongside the rows
    also stops the route picking seeds twice, which meant two trips to Navidrome
    or the database for an answer it already had.
    """
    monkeypatch.setattr(discovery, "taste_seeds",
                        lambda user_id=None, limit=12: ([], "none"))

    rows, signal = discovery.discovery_rows()

    assert rows == []
    assert signal == "none"


# --- ListenBrainz weekly top artists ------------------------------------------

LISTENBRAINZ = {"listenbrainz_user": "karl_listens"}


def _fake_listenbrainz(monkeypatch, status, artists=None):
    asked = {}

    def get(url, params=None, **kwargs):
        asked.update(url=url, params=params)
        return discovery.httpx.Response(status, json={"payload": {"artists": artists or []}},
                                        request=discovery.httpx.Request("GET", url))

    monkeypatch.setattr(discovery.listenbrainz.httpx, "get", get)
    return asked


def test_listenbrainz_top_artists_seed_discovery_below_plex(monkeypatch):
    monkeypatch.setattr(discovery, "get_setting", _settings(LISTENBRAINZ))
    asked = _fake_listenbrainz(monkeypatch, 200, [
        {"artist_name": "Boards of Canada", "listen_count": 41},
        {"artist_name": "Various Artists", "listen_count": 30},
        {"artist_name": "Bonobo", "listen_count": 12},
    ])
    monkeypatch.setattr(discovery.library_index, "index_conn",
                        lambda **k: pytest.fail("the library is asked only when ListenBrainz has nothing"))

    seeds, signal = discovery.taste_seeds()

    assert signal == "listenbrainz"
    assert sorted(s["artist"] for s in seeds) == ["Boards of Canada", "Bonobo"]
    assert asked["url"].endswith("/1/stats/user/karl_listens/artists")
    assert asked["params"]["range"] == "week"


def test_listenbrainz_without_stats_yet_falls_through_to_the_library(monkeypatch):
    monkeypatch.setattr(discovery, "get_setting", _settings(LISTENBRAINZ))
    _fake_listenbrainz(monkeypatch, 204)
    monkeypatch.setattr(discovery.library_index, "index_conn", _fake_index_conn([("Metallica", 200)]))
    assert discovery.taste_seeds()[1] == "library"


def test_a_compatible_scrobble_server_has_no_stats_to_ask(monkeypatch):
    monkeypatch.setattr(discovery, "get_setting", _settings(
        {**LISTENBRAINZ, "listenbrainz_url": "https://maloja.example/apis/listenbrainz"}))
    monkeypatch.setattr(discovery.listenbrainz.httpx, "get",
                        lambda *a, **k: pytest.fail("Maloja has no stats API"))
    monkeypatch.setattr(discovery.library_index, "index_conn", _fake_index_conn([("Metallica", 200)]))
    assert discovery.taste_seeds()[1] == "library"


def test_a_listenbrainz_error_falls_through_rather_than_giving_up(monkeypatch):
    monkeypatch.setattr(discovery, "get_setting", _settings(LISTENBRAINZ))
    _fake_listenbrainz(monkeypatch, 503)
    monkeypatch.setattr(discovery.library_index, "index_conn", _fake_index_conn([("Metallica", 200)]))
    assert discovery.taste_seeds()[1] == "library"


def test_an_odd_username_is_kept_inside_its_path_segment(monkeypatch):
    asked = _fake_listenbrainz(monkeypatch, 204)
    discovery.listenbrainz.top_artists("../admin?x=1", 5)
    assert asked["url"].endswith("/1/stats/user/..%2Fadmin%3Fx%3D1/artists")

