"""FreeMp3Cloud sometimes serves an empty results page; one more go usually fixes it."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sources import freemp3cloud


def _answers(monkeypatch, *pages):
    calls = []
    queue = iter(pages)

    def once(query, limit):
        calls.append((query, limit))
        return next(queue)

    monkeypatch.setattr(freemp3cloud, "_search_once", once)
    return calls


def test_an_empty_page_is_asked_for_again(monkeypatch):
    calls = _answers(monkeypatch, [], [{"title": "Song 2"}])

    assert freemp3cloud.search_freemp3cloud("Blur Song 2", 5) == [{"title": "Song 2"}]
    assert calls == [("Blur Song 2", 5)] * 2


def test_results_first_time_are_not_asked_for_twice(monkeypatch):
    calls = _answers(monkeypatch, [{"title": "Song 2"}])

    assert freemp3cloud.search_freemp3cloud("Blur Song 2", 5) == [{"title": "Song 2"}]
    assert len(calls) == 1


def test_two_empty_pages_are_an_empty_search(monkeypatch):
    calls = _answers(monkeypatch, [], [])

    assert freemp3cloud.search_freemp3cloud("Blur Song 2", 5) == []
    assert len(calls) == 2
