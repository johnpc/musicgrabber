"""
A caller's own time limit on the multi-source search (`timeout_secs`).

A media server searching on every pause in someone's typing cannot wait for the
slowest source, or for MusicBrainz, to finish the full SEARCH_ALL_DEADLINE. It
asks for an answer within a few seconds and takes whatever has arrived. These
tests pin the three promises that makes: the answer really does come back on
time, a source cut off by the caller's impatience is not marked down for it (three
strikes would park it for everyone), and nobody who leaves the field out notices
any difference at all.
"""

import math
import os
import sys
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from search import engine as search
from core.models import SearchRequest
from source_fakes import fake_source


@pytest.fixture(autouse=True)
def clean_slots(monkeypatch):
    # Admission slots, not the settings database, are what these searches pass
    # through; pin the limit and start every test with empty gates.
    monkeypatch.setattr(search, "get_setting_int", lambda *_a, **_k: 1)
    with search._SOURCE_SEARCH_SLOTS_LOCK:
        search._SOURCE_SEARCH_SLOTS.clear()
    yield
    with search._SOURCE_SEARCH_SLOTS_LOCK:
        search._SOURCE_SEARCH_SLOTS.clear()


@pytest.fixture
def dawdle():
    """A gate the slow fakes wait on, opened at the end so no thread outlives its test."""
    gate = threading.Event()
    yield gate
    gate.set()


def _fanout(monkeypatch, active, mb_duration=lambda _q: None):
    """Point the fan-out at made-up sources, and keep a note of every strike."""
    strikes = []
    monkeypatch.setattr(search, "_enabled_sources", lambda include_slow=False: active)
    monkeypatch.setattr(search.servicecheck, "refresh_sources_async", lambda *a, **k: [])
    monkeypatch.setattr(search.servicecheck, "is_source_available", lambda _n: True)
    monkeypatch.setattr(search.servicecheck, "record_search_success", lambda _n: None)
    monkeypatch.setattr(search.servicecheck, "record_search_timeout", strikes.append)
    monkeypatch.setattr(search, "_mb_duration_lookup", mb_duration)
    monkeypatch.setattr(search, "_mb_album_lookup", lambda _q: None)
    # Blacklisting and tier stamping want the database, which has nothing to do
    # with timing and would drag a schema into a threading test.
    monkeypatch.setattr(search, "_apply_blacklist_filter", lambda results, source=None: results)
    monkeypatch.setattr(search, "_stamp_quality_tiers", lambda _batch: None)
    return strikes


def _quick(source_id):
    return fake_source(source_id, lambda q, n: [
        {"video_id": f"{source_id}-1", "source": source_id, "duration": "3:00", "relevance_score": 100},
    ])


def _slow(source_id, gate):
    def _search(_query, _limit):
        gate.wait(timeout=10)
        return [{"video_id": f"{source_id}-late", "source": source_id, "relevance_score": 999}]
    return fake_source(source_id, _search)


def _timed_search(**kwargs):
    status = {}
    started = time.perf_counter()
    results, _album = search.search_all("Artist - Track", 10, status_out=status, **kwargs)
    return results, status, time.perf_counter() - started


# ---------------------------------------------------------------------------
# The caller's limit
# ---------------------------------------------------------------------------

def test_a_slow_source_is_left_behind_at_the_callers_limit(monkeypatch, dawdle):
    _fanout(monkeypatch, {"quick": _quick("quick"), "slow": _slow("slow", dawdle)})

    results, status, took = _timed_search(timeout_secs=0.5)

    assert [r["video_id"] for r in results] == ["quick-1"]
    assert status["timeout"] == ["slow"]
    assert took < 2.5, f"took {took:.2f}s for a 0.5s limit"


def test_the_callers_limit_is_not_a_strike_against_the_source(monkeypatch, dawdle):
    """Three of these would otherwise park YouTube for everyone by lunchtime."""
    # Each straggler keeps its slot until the gate opens, so allow all three in
    # at once; with one slot the later searches would be "busy", not cut off.
    monkeypatch.setattr(search, "get_setting_int", lambda *_a, **_k: 5)
    strikes = _fanout(monkeypatch, {"quick": _quick("quick"), "slow": _slow("slow", dawdle)})

    for _ in range(3):
        _results, status, _took = _timed_search(timeout_secs=0.3)
        assert status["timeout"] == ["slow"]

    assert strikes == []


def test_a_search_queueing_for_its_slot_goes_home_with_its_caller(monkeypatch):
    """Someone typing stacks searches up behind a slow source; the stale ones must never start."""
    ran = threading.Event()

    def _search(_query, _limit):
        ran.set()
        return []

    strikes = _fanout(monkeypatch, {"quick": _quick("quick"), "queued": fake_source("queued", _search)})
    held = search._source_search_slot("queued")
    assert held.acquire(blocking=False)
    try:
        results, _status, _took = _timed_search(timeout_secs=0.3, slot_wait=5)
        # Well past the caller's limit, well inside the five seconds it offered to queue.
        time.sleep(0.5)
    finally:
        held.release()

    assert [r["video_id"] for r in results] == ["quick-1"]
    assert not ran.wait(timeout=0.5), "the queued search started after its caller had gone"
    assert strikes == []


def test_the_musicbrainz_wait_stops_at_the_callers_limit_too(monkeypatch, dawdle):
    """Every source beat MusicBrainz; the answer goes out unscored rather than late."""
    def slow_mb(_query):
        dawdle.wait(timeout=10)
        return 180.0

    _fanout(monkeypatch, {"quick": _quick("quick")}, mb_duration=slow_mb)

    results, status, took = _timed_search(timeout_secs=0.5)

    assert [(r["video_id"], r["relevance_score"]) for r in results] == [("quick-1", 100)]
    assert status["timeout"] == []
    assert took < 2.5, f"took {took:.2f}s waiting on MusicBrainz past a 0.5s limit"


def test_a_limit_beyond_the_deadline_is_capped_and_counts_as_normal(monkeypatch, dawdle):
    """Asking for longer than the server allows gets the server's deadline, strikes and all."""
    monkeypatch.setattr(search, "SEARCH_ALL_DEADLINE", 0.5)
    strikes = _fanout(monkeypatch, {"quick": _quick("quick"), "slow": _slow("slow", dawdle)})

    results, status, took = _timed_search(timeout_secs=60)

    assert [r["video_id"] for r in results] == ["quick-1"]
    assert status["timeout"] == ["slow"]
    assert strikes == ["slow"]
    assert took < 2.5, f"took {took:.2f}s; the 0.5s deadline should have capped a 60s limit"


def test_source_collection_uses_the_time_left_after_setup(monkeypatch):
    active = {"quick": _quick("quick")}
    strikes = _fanout(monkeypatch, active)
    clock = SimpleNamespace(now=10.0)
    real_as_completed = search.as_completed

    def enabled_sources(**_kwargs):
        clock.now += 2.0
        return active

    def as_completed(futures, timeout):
        assert timeout == 1.0
        return real_as_completed(futures, timeout=timeout)

    monkeypatch.setattr(search, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(search, "_enabled_sources", enabled_sources)
    monkeypatch.setattr(search, "as_completed", as_completed)

    results, _, _ = _timed_search(timeout_secs=3, deadline_at=13.0)

    assert [result["video_id"] for result in results] == ["quick-1"]
    assert strikes == []


# ---------------------------------------------------------------------------
# Everyone else
# ---------------------------------------------------------------------------

def test_without_a_limit_the_full_deadline_still_records_a_strike(monkeypatch, dawdle):
    monkeypatch.setattr(search, "SEARCH_ALL_DEADLINE", 0.5)
    strikes = _fanout(monkeypatch, {"quick": _quick("quick"), "slow": _slow("slow", dawdle)})

    results, status, _took = _timed_search()

    assert [r["video_id"] for r in results] == ["quick-1"]
    assert status["timeout"] == ["slow"]
    assert strikes == ["slow"]


def test_without_a_limit_a_search_waits_for_the_slow_source(monkeypatch):
    """A source that takes longer than a hasty caller would allow still counts for everyone else."""
    def leisurely(_query, _limit):
        time.sleep(0.6)
        return [{"video_id": "slow-1", "source": "slow", "relevance_score": 50}]

    strikes = _fanout(monkeypatch, {"quick": _quick("quick"), "slow": fake_source("slow", leisurely)})

    results, status, _took = _timed_search()

    assert [r["video_id"] for r in results] == ["quick-1", "slow-1"]
    assert status["timeout"] == []
    assert strikes == []


# ---------------------------------------------------------------------------
# The request field and the route
# ---------------------------------------------------------------------------

def test_the_field_is_optional_and_absent_by_default():
    assert SearchRequest(query="Artist - Track").timeout_secs is None
    assert SearchRequest(query="Artist - Track", timeout_secs=None).timeout_secs is None
    assert SearchRequest(query="Artist - Track", timeout_secs=3).timeout_secs == 3.0
    assert SearchRequest(query="Artist - Track", timeout_secs=2.5).timeout_secs == 2.5
    # Above the deadline is the search's to cap, not the request's to refuse.
    assert SearchRequest(query="Artist - Track", timeout_secs=600).timeout_secs == 600.0


@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf, "soon"])
def test_a_limit_that_is_not_a_positive_number_is_refused(bad):
    with pytest.raises(ValidationError):
        SearchRequest(query="Artist - Track", timeout_secs=bad)


def test_the_search_route_passes_the_limit_through(monkeypatch):
    from routes import search as search_routes

    seen = {}

    def fake_search_all(query, limit, **kwargs):
        seen.update(kwargs)
        return [], None

    monkeypatch.setattr(search_routes, "search_all", fake_search_all)
    monkeypatch.setattr(search_routes, "_log_search", lambda *a, **k: None)
    monkeypatch.setattr(search_routes, "_parked_enabled_sources", lambda: [])
    monkeypatch.setattr(search_routes, "slskd_enabled", lambda: False)
    monkeypatch.setattr(search_routes, "_search_duplicate_notice", lambda *a, **k: None)
    monkeypatch.setattr(search_routes, "SEARCH_ALL_DEADLINE", 2)
    request = SimpleNamespace(state=SimpleNamespace(user_id=None))

    started = time.monotonic()
    search_routes.search(SearchRequest(query="Artist - Track", timeout_secs=3), request)
    assert seen["timeout_secs"] == 3.0
    assert started + 2 <= seen["deadline_at"] <= time.monotonic() + 2

    search_routes.search(SearchRequest(query="Artist - Track"), request)
    assert seen["timeout_secs"] is None
    assert seen["deadline_at"] is None


# ---------------------------------------------------------------------------
# The rest of the request keeps to the caller's limit too
# ---------------------------------------------------------------------------

def _route_with_duplicate_notice(monkeypatch, notice):
    """The search route with a quiet search and the given duplicate check."""
    from routes import search as search_routes

    monkeypatch.setattr(search_routes, "search_all", lambda q, n, **k: ([], None))
    monkeypatch.setattr(search_routes, "search_source", lambda s, q, n, **k: [])
    monkeypatch.setattr(search_routes, "_search_all_events",
                        lambda q, n, **k: iter([{"type": "start", "query": q, "sources": []}, {"type": "done"}]))
    monkeypatch.setattr(search_routes, "_log_search", lambda *a, **k: None)
    monkeypatch.setattr(search_routes, "_parked_enabled_sources", lambda: [])
    monkeypatch.setattr(search_routes, "slskd_enabled", lambda: False)
    monkeypatch.setattr(search_routes, "_search_duplicate_notice", notice)
    return search_routes, SimpleNamespace(state=SimpleNamespace(user_id=None))


def _slow_notice(gate):
    # Navidrome on a bad day: it answers, eventually.
    def _notice(_query, user_id=None):
        gate.wait(timeout=10)
        return {"message": "already in Navidrome"}
    return _notice


def test_a_slow_duplicate_check_does_not_outlast_the_callers_limit(monkeypatch, dawdle):
    search_routes, request = _route_with_duplicate_notice(monkeypatch, _slow_notice(dawdle))

    started = time.perf_counter()
    resp = search_routes.search(SearchRequest(query="Artist - Track", timeout_secs=0.3), request)
    took = time.perf_counter() - started

    assert took < 2
    assert resp["duplicate_notice"] is None


def test_a_prompt_duplicate_check_still_makes_it_within_the_limit(monkeypatch):
    notice = {"message": "already in Navidrome"}
    search_routes, request = _route_with_duplicate_notice(monkeypatch, lambda _q, user_id=None: notice)

    resp = search_routes.search(SearchRequest(query="Artist - Track", timeout_secs=3), request)

    assert resp["duplicate_notice"] == notice


def test_a_notice_that_finishes_late_is_omitted_even_if_ready_at_collection(monkeypatch):
    clock = SimpleNamespace(now=10.0)

    def notice(_query, user_id=None):
        clock.now += 2.0
        return {"message": "already in Navidrome"}

    class CompletedExecutor:
        def __init__(self, max_workers):
            pass

        def submit(self, check):
            future = Future()
            future.set_result(check())
            return future

        def shutdown(self, wait):
            pass

    search_routes, request = _route_with_duplicate_notice(monkeypatch, notice)
    monkeypatch.setattr(search_routes, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(search_routes, "ThreadPoolExecutor", CompletedExecutor)

    resp = search_routes.search(SearchRequest(query="Artist - Track", timeout_secs=1), request)

    assert resp["duplicate_notice"] is None


def test_without_a_limit_the_duplicate_check_is_waited_for(monkeypatch):
    # The search box sets no limit, and has always waited for the notice.
    def _leisurely(_query, user_id=None):
        time.sleep(0.4)
        return {"message": "already in Lidarr"}
    search_routes, request = _route_with_duplicate_notice(monkeypatch, _leisurely)
    monkeypatch.setattr(search_routes.sources, "get", lambda _s: object())

    # A single-source /api/search ignores timeout_secs, notice included.
    for body in (SearchRequest(query="Artist - Track"),
                 SearchRequest(query="Artist - Track", source="youtube", timeout_secs=0.1)):
        resp = search_routes.search(body, request)
        assert resp["duplicate_notice"] == {"message": "already in Lidarr"}


@pytest.mark.parametrize("source", ["all", "youtube"])
def test_the_stream_keeps_its_duplicate_check_to_the_limit(monkeypatch, dawdle, source):
    import asyncio
    import json

    search_routes, request = _route_with_duplicate_notice(monkeypatch, _slow_notice(dawdle))
    monkeypatch.setattr(search_routes.sources, "get", lambda _source: object())

    async def drain(lines):
        return [line async for line in lines]

    started = time.perf_counter()
    body = SearchRequest(query="Artist - Track", source=source, timeout_secs=0.3)
    lines = asyncio.run(drain(search_routes.search_stream(body, request).body_iterator))
    took = time.perf_counter() - started

    done = json.loads(lines[-1])
    assert done["type"] == "done"
    assert done["duplicate_notice"] is None
    assert took < 2
