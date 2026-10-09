"""Unit tests for balancing merged search results across enabled sources."""

import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from search import engine as search
from core.models import SearchResult
from source_fakes import fake_source, like


@pytest.fixture(autouse=True)
def fixed_search_admission_setting(monkeypatch):
    """These admission tests do not need the live settings database."""
    monkeypatch.setattr(search, "get_setting_int", lambda *_a, **_k: 1)
    with search._SOURCE_SEARCH_SLOTS_LOCK:
        search._SOURCE_SEARCH_SLOTS.clear()
    yield
    with search._SOURCE_SEARCH_SLOTS_LOCK:
        search._SOURCE_SEARCH_SLOTS.clear()


def test_search_result_contract_names_the_rank_as_relevance():
    payload = SearchResult(
        video_id="result-1",
        title="Track",
        channel="Artist",
        duration="3:30",
        thumbnail="",
    ).model_dump()

    assert payload["relevance_score"] == 40
    assert "quality_score" not in payload


def test_browser_projection_keeps_soulseek_artist_separate_from_peer():
    payload = search.project_search_result({
        "video_id": "slskd_deadbeef",
        "title": "Ignorance",
        "artist": "Paramore",
        "channel": "2jqll9htuy62asp1wu",
        "duration": "3:39",
        "thumbnail": "",
        "source": "soulseek",
        "quality": "FLAC",
        "relevance_score": 300,
        "slskd_username": "2jqll9htuy62asp1wu",
        "slskd_filename": r"@@kvkwm\Music\Paramore\Brand New Eyes\2. Ignorance.flac",
        "slskd_size": 40_000_000,
        "queue_length": 7,
    })

    assert payload["artist"] == "Paramore"
    assert payload["channel"] == payload["slskd_username"] == "2jqll9htuy62asp1wu"
    assert payload["queue_length"] == 7


def test_source_search_slot_rejects_overlap_and_recovers(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    def slow_search(_query, _limit):
        started.set()
        release.wait(timeout=5)
        return []

    unit = fake_source("unit", slow_search)
    worker = threading.Thread(
        target=search._run_source_search,
        args=(unit, "query", 5),
    )
    worker.start()
    assert started.wait(timeout=2)

    with pytest.raises(search.SourceSearchBusy):
        search._run_source_search(unit, "second query", 5)

    release.set()
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert search._run_source_search(fake_source("unit", lambda q, n: [q]), "third", 5) == ["third"]


def test_a_moody_source_gets_one_more_go_only_when_searching_alone(monkeypatch):
    """Soulseek can come back empty when the files plainly exist; a fresh search
    reaches different peers. Worth one retry alone, not with a page filling."""
    calls = []
    monkeypatch.setattr(search.time, "sleep", lambda _seconds: None)
    moody = fake_source("moody", lambda q, n: calls.append(1) or [], retry_empty_after=3.0)

    assert search._run_source_search(moody, "Artist - Track", 5, alone=False) == []
    assert len(calls) == 1

    assert search._run_source_search(moody, "Artist - Track", 5, alone=True) == []
    assert len(calls) == 3


def test_a_source_that_never_asked_is_never_retried(monkeypatch):
    calls = []
    monkeypatch.setattr(search.time, "sleep", lambda _seconds: pytest.fail("should not wait"))
    plain = fake_source("plain", lambda q, n: calls.append(1) or [])

    assert search._run_source_search(plain, "Artist - Track", 5, alone=True) == []
    assert len(calls) == 1


def test_soulseek_asks_for_its_retry():
    import sources
    assert sources.get("soulseek").retry_empty_after > 0
    assert sources.get("soulseek").quick is False


def test_single_source_can_fill_requested_result_page():
    assert search._per_source_result_cap(like("youtube"), 15, 1) == 15


def test_two_sources_split_requested_result_page():
    assert search._per_source_result_cap(like("youtube"), 15, 2) == 8
    assert search._per_source_result_cap(like("soundcloud"), 15, 2) == 8


def test_normal_multi_source_caps_are_preserved():
    assert search._per_source_result_cap(like("youtube"), 15, 4) == 6
    assert search._per_source_result_cap(like("soundcloud"), 15, 4) == 4


def test_event_stream_uses_expanded_cap_for_sparse_sources(monkeypatch):
    def results_for(source_name):
        def search_source(_query, limit):
            return [
                {"video_id": f"{source_name}-{i}", "relevance_score": 100 - i}
                for i in range(limit)
            ]
        return search_source

    active = {
        "youtube": like("youtube", search=results_for("youtube")),
        "soundcloud": like("soundcloud", search=results_for("soundcloud")),
    }
    monkeypatch.setattr(search, "_enabled_sources", lambda include_slow=False: active)
    monkeypatch.setattr(search, "_apply_blacklist_filter", lambda items, source=None: items)
    monkeypatch.setattr(search, "_mb_duration_lookup", lambda query: None)
    monkeypatch.setattr(search, "_mb_album_lookup", lambda query: None)
    monkeypatch.setattr(search.servicecheck, "record_search_success", lambda source: None)

    events = list(search._search_all_events(
        "Artist - Track",
        15,
        include_slow=True,
        enforce_availability=False,
    ))
    batches = [event for event in events if event.get("status") == "done"]

    assert len(batches) == 2
    assert {event["count"] for event in batches} == {8}


def test_automated_search_cache_returns_isolated_copies(monkeypatch):
    calls = []
    search.clear_automated_search_cache()
    monkeypatch.setattr(search, "_automated_search_cache_key", lambda *args: ("key",))

    def fake_search_all(*args, **kwargs):
        calls.append(1)
        return ([{"video_id": "one", "relevance_score": 10}], {"album_title": "Album"})

    monkeypatch.setattr(search, "search_all", fake_search_all)
    first, _ = search.search_all_cached("Artist - Track", 10)
    first[0]["relevance_score"] = 999
    second, album = search.search_all_cached("Artist - Track", 10)

    assert len(calls) == 1
    assert second[0]["relevance_score"] == 10
    assert album == {"album_title": "Album"}


def test_automated_search_cache_expires(monkeypatch):
    clock = {"now": 1000.0}
    calls = []
    search.clear_automated_search_cache()
    monkeypatch.setattr(search, "_automated_search_cache_key", lambda *args: ("key",))
    monkeypatch.setattr(search.time, "time", lambda: clock["now"])
    monkeypatch.setattr(search, "AUTOMATED_SEARCH_CACHE_TTL_SECONDS", 10)
    monkeypatch.setattr(
        search,
        "search_all",
        lambda *args, **kwargs: (calls.append(1) or [{"video_id": str(len(calls))}], None),
    )

    search.search_all_cached("Artist - Track", 10)
    clock["now"] += 11
    results, _ = search.search_all_cached("Artist - Track", 10)

    assert len(calls) == 2
    assert results[0]["video_id"] == "2"


def test_automated_search_cache_does_not_remember_empty_failures(monkeypatch):
    calls = []
    search.clear_automated_search_cache()
    monkeypatch.setattr(search, "_automated_search_cache_key", lambda *args: ("key",))

    def fake_search_all(*args, **kwargs):
        calls.append(1)
        return ([], None)

    monkeypatch.setattr(search, "search_all", fake_search_all)
    search.search_all_cached("Artist - Missing", 10)
    search.search_all_cached("Artist - Missing", 10)

    assert len(calls) == 2


def _race_setup(monkeypatch, mb_delay):
    """One quick source and a MusicBrainz lookup that takes its time."""
    def quick(_query, limit):
        return [
            {"video_id": "wrong-length", "source": "jiosaavn", "duration": "3:38", "relevance_score": 200},
            {"video_id": "right-length", "source": "jiosaavn", "duration": "5:55", "relevance_score": 190},
        ]

    def slow_mb(_query):
        time.sleep(mb_delay)
        return 355.0

    monkeypatch.setattr(search, "_enabled_sources", lambda include_slow=False: {"jiosaavn": like("jiosaavn", search=quick)})
    monkeypatch.setattr(search, "_apply_blacklist_filter", lambda items, source=None: items)
    monkeypatch.setattr(search, "_mb_duration_lookup", slow_mb)
    monkeypatch.setattr(search, "_mb_album_lookup", lambda query: None)
    monkeypatch.setattr(search.servicecheck, "record_search_success", lambda source: None)


def test_sources_quicker_than_musicbrainz_still_get_the_duration_score(monkeypatch):
    _race_setup(monkeypatch, mb_delay=0.3)

    events = list(search._search_all_events("Queen - Bohemian Rhapsody", 10, enforce_availability=False))
    kinds = [e["type"] for e in events]
    assert kinds.index("source") < kinds.index("rescore") < kinds.index("done")

    rescored = {r["video_id"]: r["relevance_score"] for r in next(e for e in events if e["type"] == "rescore")["results"]}
    assert rescored == {"wrong-length": 200 - 60, "right-length": 190 + 40}


def test_blocking_search_ranks_by_the_late_duration_score(monkeypatch):
    _race_setup(monkeypatch, mb_delay=0.3)
    monkeypatch.setattr(search.servicecheck, "refresh_sources_async", lambda names: None)
    monkeypatch.setattr(search.servicecheck, "is_source_available", lambda name: True)
    results, _ = search.search_all("Queen - Bohemian Rhapsody", 10)
    assert [r["video_id"] for r in results] == ["right-length", "wrong-length"]
