"""Deep searches and pasted links: only a person at the search box pays for them.

A source's search_deep spends extra requests (Zarz opens the artist's albums),
so it must never run for a bulk import, a fallback, an upgrade, or a client
searching as its user types. A pasted track link is one source's business, and
the others must not be sent the text of a URL to search for.
"""

import pytest

from search import engine as search
from source_fakes import fake_source


@pytest.fixture(autouse=True)
def quiet_engine(monkeypatch):
    monkeypatch.setattr(search, "get_setting_int", lambda *_a, **_k: 1)
    with search._SOURCE_SEARCH_SLOTS_LOCK:
        search._SOURCE_SEARCH_SLOTS.clear()
    monkeypatch.setattr(search.servicecheck, "refresh_sources_async", lambda *a, **k: [])
    monkeypatch.setattr(search.servicecheck, "record_search_success", lambda _n: None)
    monkeypatch.setattr(search.servicecheck, "record_search_timeout", lambda _n: None)
    monkeypatch.setattr(search, "_mb_duration_lookup", lambda _q: None)
    monkeypatch.setattr(search, "_mb_album_lookup", lambda _q: None)
    monkeypatch.setattr(search, "_apply_blacklist_filter", lambda results, source=None: results)
    monkeypatch.setattr(search, "_stamp_quality_tiers", lambda _batch: None)
    yield
    with search._SOURCE_SEARCH_SLOTS_LOCK:
        search._SOURCE_SEARCH_SLOTS.clear()


def _result(source_id, tag):
    return {"video_id": f"{source_id}-{tag}", "source": source_id, "relevance_score": 100}


LINK = "https://tidal.com/browse/track/149575175"


def _sources(monkeypatch, asked, parked=()):
    def plain(source_id):
        def run(query, limit):
            asked.append((source_id, "search", query))
            return [_result(source_id, "plain")]
        return run

    def deep(query, limit):
        asked.append(("tidal", "deep", query))
        return [_result("tidal", "deep")]

    def link(text):
        asked.append(("tidal", "link", text))
        return [_result("tidal", "linked")] if text == LINK else None

    active = {
        "tidal": fake_source("tidal", plain("tidal"), search_deep=deep, resolve_link=link),
        "other": fake_source("other", plain("other")),
    }
    monkeypatch.setattr(search, "_enabled_sources", lambda include_slow=False: active)
    monkeypatch.setattr(search.servicecheck, "is_source_available", lambda name: name not in parked)
    monkeypatch.setattr(search.sources, "get", lambda name: active.get(name))
    return active


def test_automated_searches_never_go_deep_or_read_links(monkeypatch):
    asked = []
    _sources(monkeypatch, asked)
    results, _ = search.search_all("Sade - Is It A Crime", 10)
    assert {r["video_id"] for r in results} == {"tidal-plain", "other-plain"}
    assert not [a for a in asked if a[1] != "search"]


def test_a_person_at_the_search_box_gets_the_deep_search(monkeypatch):
    asked = []
    _sources(monkeypatch, asked)
    results, _ = search.search_all("Sade - Is It A Crime", 10, deep=True)
    assert {r["video_id"] for r in results} == {"tidal-deep", "other-plain"}
    assert ("tidal", "search", "Sade - Is It A Crime") not in asked


def test_lyrics_preference_is_shared_by_stream_and_blocking_search(monkeypatch):
    asked = []

    def search_editions(query, _limit):
        asked.append(query)
        return [
            _result("catalogue", "explicit") | {"title": "Track", "channel": "Artist", "explicit": True},
            _result("catalogue", "clean") | {"title": "Track", "channel": "Artist", "explicit": False},
        ]

    active = {"catalogue": fake_source("catalogue", search_editions)}
    monkeypatch.setattr(search, "_enabled_sources", lambda include_slow=False: active)
    monkeypatch.setattr(search.servicecheck, "is_source_available", lambda name: True)

    query = "Artist - Track [Clean Edit]"
    results, _ = search.search_all(query, 10, lyrics_preference="explicit")
    events = list(search._search_all_events(query, 10, lyrics_preference="explicit"))
    assert asked == ["Artist - Track", "Artist - Track"]
    assert [item["video_id"] for item in results] == ["catalogue-clean", "catalogue-explicit"]
    assert next(event["results"] for event in events if event["type"] == "source") == results


def test_lyrics_rating_does_not_guess_from_a_real_song_title():
    from toolkit.scoring import lyrics_search_query, result_explicit

    assert lyrics_search_query("Taylor Swift - Clean", "explicit") == ("Taylor Swift - Clean", "explicit")
    assert result_explicit({"title": "Taylor Swift - Clean"}) is None
    assert result_explicit({"title": "Track (Explicit)", "explicit": False}) is False


def test_a_pasted_link_is_answered_by_its_owner_alone(monkeypatch):
    asked = []
    _sources(monkeypatch, asked)
    events = list(search._search_all_events(LINK, 10, deep=True))
    assert events[0] == {"type": "start", "query": LINK, "sources": ["tidal"]}
    assert [r["video_id"] for r in events[1]["results"]] == ["tidal-linked"]
    assert events[-1] == {"type": "done"}
    assert not [a for a in asked if a[1] in ("search", "deep")], "nobody searches for the text of a URL"


def test_a_link_still_resolves_while_its_source_is_parked(monkeypatch):
    asked = []
    _sources(monkeypatch, asked, parked={"tidal"})
    results, _ = search.search_all(LINK, 10, deep=True)
    assert [r["video_id"] for r in results] == ["tidal-linked"]


def test_a_link_nobody_claims_is_searched_as_text(monkeypatch):
    asked = []
    _sources(monkeypatch, asked)
    results, _ = search.search_all("https://example.com/track/1", 10, deep=True)
    assert {r["video_id"] for r in results} == {"tidal-deep", "other-plain"}


def test_an_allow_list_without_the_owner_does_not_resolve_its_links(monkeypatch):
    asked = []
    _sources(monkeypatch, asked)
    results, _ = search.search_all(LINK, 10, sources=["other"], deep=True)
    assert [r["video_id"] for r in results] == ["other-plain"]
    assert not [a for a in asked if a[0] == "tidal"]


def test_single_source_search_goes_deep_and_reads_links_only_when_asked(monkeypatch):
    asked = []
    _sources(monkeypatch, asked)
    assert [r["video_id"] for r in search.search_source("tidal", "Sade", 10)] == ["tidal-plain"]
    assert [r["video_id"] for r in search.search_source("tidal", "Sade", 10, deep=True)] == ["tidal-deep"]
    assert [r["video_id"] for r in search.search_source("tidal", LINK, 10, deep=True)] == ["tidal-linked"]
    assert ("tidal", "link", LINK) in asked


def test_the_routes_go_deep_only_without_a_callers_limit(monkeypatch):
    # Plunderfin searches as its user types, with timeout_secs; deep searches
    # would send their extra requests on every keystroke.
    import asyncio
    from types import SimpleNamespace
    from core.models import SearchRequest
    from routes import search as search_routes

    seen = []
    monkeypatch.setattr(search_routes, "search_all", lambda q, n, **k: (seen.append(k["deep"]), ([], None))[1])
    monkeypatch.setattr(search_routes, "search_source", lambda s, q, n, **k: (seen.append(k["deep"]), [])[1])
    monkeypatch.setattr(search_routes, "_search_all_events", lambda q, n, **k: (seen.append(k["deep"]), iter([]))[1])
    for name in ("_log_search", "_search_duplicate_notice"):
        monkeypatch.setattr(search_routes, name, lambda *a, **k: None)
    monkeypatch.setattr(search_routes, "_parked_enabled_sources", lambda: [])
    monkeypatch.setattr(search_routes, "slskd_enabled", lambda: False)
    request = SimpleNamespace(state=SimpleNamespace(user_id=None))

    search_routes.search(SearchRequest(query="Sade", timeout_secs=3), request)
    search_routes.search(SearchRequest(query="Sade"), request)
    search_routes.search(SearchRequest(query="Sade", source="zarz"), request)
    async def drain(lines):
        return [line async for line in lines]
    for body in (SearchRequest(query="Sade", timeout_secs=3), SearchRequest(query="Sade")):
        asyncio.run(drain(search_routes.search_stream(body, request).body_iterator))
    assert seen == [False, True, True, False, True]


VIDEO = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _video_sources(monkeypatch, asked):
    """A YouTube-ish owner whose link asks for the song to be searched too."""
    def plain(source_id):
        def run(query, limit):
            asked.append((source_id, "search", query))
            # the owner's own search turns up the very video again
            tag = "linked" if source_id == "tube" else "plain"
            return [{"video_id": f"{source_id}-{tag}", "source": source_id, "relevance_score": 300}]
        return run

    def link(text):
        if text != VIDEO:
            return None
        return [{"video_id": "tube-linked", "source": "tube", "relevance_score": 40,
                 "search_also": "Rick Astley - Never Gonna Give You Up"}]

    active = {
        "tube": fake_source("tube", plain("tube"), resolve_link=link),
        "flac": fake_source("flac", plain("flac")),
    }
    monkeypatch.setattr(search, "_enabled_sources", lambda include_slow=False: active)
    monkeypatch.setattr(search.servicecheck, "is_source_available", lambda name: True)
    monkeypatch.setattr(search.sources, "get", lambda name: active.get(name))


def test_a_pasted_video_comes_first_and_the_song_is_searched_beneath_it(monkeypatch):
    asked = []
    _video_sources(monkeypatch, asked)
    events = list(search._search_all_events(VIDEO, 10, deep=True))
    start = events[0]
    assert start["type"] == "start" and start["query"] == "Rick Astley - Never Gonna Give You Up"
    assert [r["video_id"] for r in start["pinned"]] == ["tube-linked"]
    assert start["pinned"][0]["pinned"] is True
    assert {a[2] for a in asked} == {"Rick Astley - Never Gonna Give You Up"}, "nobody searches for the URL text"
    batches = {ev["source"]: ev for ev in events if ev["type"] == "source"}
    assert batches["tube"]["results"] == [] and batches["tube"]["count"] == 0, "the pasted video is not listed twice"
    assert [r["video_id"] for r in batches["flac"]["results"]] == ["flac-plain"]


def test_the_pasted_video_stays_on_top_of_better_scored_copies(monkeypatch):
    _video_sources(monkeypatch, [])
    results, _ = search.search_all(VIDEO, 10, deep=True)
    assert [r["video_id"] for r in results] == ["tube-linked", "flac-plain"]
    assert search.project_search_result({
        **results[0], "title": "t", "channel": "c", "duration": "", "thumbnail": "", "quality": None,
        "slskd_username": None, "slskd_filename": None,
    })["pinned"] is True


def test_a_single_source_pasted_video_searches_that_source_too(monkeypatch):
    asked = []
    _video_sources(monkeypatch, asked)
    results = search.search_source("tube", VIDEO, 10, deep=True)
    assert [r["video_id"] for r in results] == ["tube-linked"]
    assert results[0]["pinned"] is True
    assert ("tube", "search", "Rick Astley - Never Gonna Give You Up") in asked
