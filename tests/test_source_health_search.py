"""A source is healthy when its search finds something, not when its site says hello."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sources
from sources.base import HEALTH_SEARCH_QUERY, finds_something


def _up():
    return True, ""


def test_a_search_that_finds_something_is_healthy():
    asked = []

    def search(query, limit):
        asked.append((query, limit))
        return [{"title": "Bohemian Rhapsody"}]

    assert finds_something(search, _up)() == (True, "")
    assert asked == [(HEALTH_SEARCH_QUERY, 3)]


def test_a_site_that_is_up_but_finds_nothing_is_unhealthy():
    calls = []

    def search(query, limit):
        calls.append(query)
        return []

    healthy, reason = finds_something(search, _up)()

    assert not healthy and "found nothing" in reason
    assert len(calls) == 2  # asked again before it counted


def test_one_empty_answer_is_forgiven():
    answers = iter([[], [{"title": "Bohemian Rhapsody"}]])

    assert finds_something(lambda q, n: next(answers), _up)() == (True, "")


def test_a_site_that_is_down_is_not_searched():
    def search(query, limit):
        raise AssertionError("searched a site that was down")

    assert finds_something(search, lambda: (False, "HTTP 503"))() == (False, "HTTP 503")


def test_a_search_that_raises_says_why():
    def search(query, limit):
        raise RuntimeError("kaboom")

    assert finds_something(search, _up)() == (False, "search failed (kaboom)")


def test_the_scraped_sources_use_it():
    for source_id in ("youtube", "zvu4no", "freemp3cloud"):
        assert sources.get(source_id).health.__qualname__.startswith("finds_something"), source_id
