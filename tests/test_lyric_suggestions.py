"""Turning YouTube video titles into song suggestions, and the route around them.

The titles are invented but built to the shapes real uploads come in: official
videos, lyric videos, en and em dashes, pipe tails, trailing quoted phrases,
topic channels, karaoke, live cuts, and uploads of the typed words themselves.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from library import lyrics_index
from search import lyric_suggestions
from search.lyric_suggestions import parse_video_title, suggestions_from_results


@pytest.mark.parametrize("title, channel, expected", [
    ("The Imaginary Band - Kettle Song (Official Video)", "TheImaginaryBandVEVO", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band - Kettle Song (Official Music Video)", "x", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band - Kettle Song (Lyrics)", "x", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band - Kettle Song (Official Lyric Video)", "x", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band - Kettle Song [HD]", "x", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band - Kettle Song (Audio)", "x", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band - Kettle Song (2011 Remaster)", "x", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band - Kettle Song (4K Remaster) [Official Video]", "x", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band - Kettle Song Lyrics Video", "x", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band – Kettle Song (Official Video)", "x", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band \u2014 Kettle Song (Sub. Espa\u00f1ol / Lyrics)", "x", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band - Kettle Song | Tram Records (released)", "x", ("The Imaginary Band", "Kettle Song")),
    ('The Imaginary Band - Kettle Song (Lyrics) "the kettle sings of trams"', "x", ("The Imaginary Band", "Kettle Song")),
    ('The Imaginary Band - Kettle Song (Lyrics) "a quoted phrase " [Tiktok Song]', "x", ("The Imaginary Band", "Kettle Song")),
    ("The Imaginary Band - (Is That) A Toaster (Official Video)", "x", ("The Imaginary Band", "(Is That) A Toaster")),
    # No split: the channel is the artist, less its packaging.
    ("Kettle Song", "The Imaginary Band - Topic", ("The Imaginary Band", "Kettle Song")),
    ("Kettle Song (Official Audio)", "TheImaginaryBandVEVO", ("TheImaginaryBand", "Kettle Song")),
    ("Kettle Song", "The Imaginary Band Official", ("The Imaginary Band", "Kettle Song")),
])
def test_titles_become_artist_and_song(title, channel, expected):
    assert parse_video_title(title, channel) == expected


@pytest.mark.parametrize("title, channel", [
    ("The Imaginary Band - Kettle Song (Karaoke Version)", "Sing Along"),
    ("The Imaginary Band - Kettle Song (Live at the Tram Depot 1985)", "x"),
    ("The Imaginary Band - Kettle Song [1 HOUR LOOP]", "x"),
    ("The Imaginary Band - Kettle Song (Toaster Remix) (Lyrics)", "x"),
    ("Kettle Song", None),                                    # nobody to credit
    ("Kettle Song", "Unknown"),
    ("Kettle Song", "Various Artists"),
    ("Kettle Song Lyrics", "Lyrics Of The Week"),              # a lyrics channel is not an artist
    ("Kettle Song Flashmob at the station", "Some Person"),
    ("", "The Imaginary Band"),
    ("The Imaginary Band - " + "very long " * 20, "x"),
])
def test_titles_that_are_not_usable_songs_are_dropped(title, channel):
    assert parse_video_title(title, channel) is None


def _results(*pairs):
    return [{"title": title, "channel": channel} for title, channel in pairs]


def test_suggestions_keep_order_dedupe_and_stop_at_five():
    results = _results(
        ("The Imaginary Band - Kettle Song (Official Video)", "A"),
        ("the imaginary band - kettle song (lyrics)", "B"),             # same song again
        ("Kettle Song", "The Imaginary Band - Topic"),                  # and again, from the channel
        ("The Tribute Act - Kettle Song (Official Video)", "C"),         # a cover keeps its own entry
        ("Second Fiddle - Biscuit Waltz", "D"),
        ("Third Wheel - Toaster Tango", "E"),
        ("Fourth Wall - Umbrella Blues", "F"),
        ("Fifth Column - Lighthouse Rock", "G"),
        ("Sixth Sense - Teapot Polka", "H"),
    )

    found = suggestions_from_results(results, "the kettle sings of distant trams")

    assert [(s["artist"], s["title"]) for s in found] == [
        ("The Imaginary Band", "Kettle Song"),
        ("The Tribute Act", "Kettle Song"),
        ("Second Fiddle", "Biscuit Waltz"),
        ("Third Wheel", "Toaster Tango"),
        ("Fourth Wall", "Umbrella Blues"),
    ]
    assert found[0]["video_title"] == "The Imaginary Band - Kettle Song (Official Video)"


def test_an_upload_of_the_typed_words_themselves_is_not_a_song():
    results = _results(
        ("The kettle sings of distant trams", "Some Uploader"),
        ("The Imaginary Band - Kettle Song", "x"),
    )

    found = suggestions_from_results(results, "the kettle sings of distant trams")

    assert [s["title"] for s in found] == ["Kettle Song"]


# ---------------------------------------------------------------------------
# suggest(): through the registry, and what happens when it cannot
# ---------------------------------------------------------------------------

def test_suggest_searches_the_configured_source_through_the_registry(monkeypatch):
    asked = []
    monkeypatch.setattr(lyric_suggestions.sources, "get", lambda name: SimpleNamespace(
        label="Fake Tube", enabled=lambda: True))
    monkeypatch.setattr(lyric_suggestions, "search_plain", lambda source, query, limit: asked.append(
        (source, query, limit)) or _results(("The Imaginary Band - Kettle Song (Official Video)", "x")))

    found = lyric_suggestions.suggest("the kettle sings of distant trams")

    assert asked == [("youtube", "the kettle sings of distant trams", 8)]
    assert found[0]["artist"] == "The Imaginary Band"


def test_suggest_says_so_when_the_source_is_switched_off(monkeypatch):
    monkeypatch.setattr(lyric_suggestions.sources, "get", lambda name: SimpleNamespace(
        label="Fake Tube", enabled=lambda: False))

    with pytest.raises(lyric_suggestions.SuggestionsUnavailable, match="Fake Tube is switched off"):
        lyric_suggestions.suggest("the kettle sings of distant trams")


# ---------------------------------------------------------------------------
# The route
# ---------------------------------------------------------------------------

def _request(user_id=None):
    return SimpleNamespace(state=SimpleNamespace(user_id=user_id))


@pytest.fixture
def route(monkeypatch, tmp_path):
    from routes import search as search_routes
    monkeypatch.setattr(search_routes, "music_root", lambda user_id: tmp_path)
    return search_routes


def test_the_route_wants_three_words(route):
    for too_short in ("", "   ", "kettle sings", "kettle, sings!", "\U0001F3B5 kettle sings"):
        with pytest.raises(HTTPException) as caught:
            route.search_lyrics(_request(), too_short)
        assert caught.value.status_code == 400
        assert "at least 3 words" in caught.value.detail


def test_the_route_returns_both_lists(route, monkeypatch):
    hit = {"path": "Kettle Song.flac", "title": "Kettle Song", "lyric_line": "the kettle sings of distant trams"}
    monkeypatch.setattr(route.lyrics_index, "search", lambda root, line: [hit])
    monkeypatch.setattr(route.lyric_suggestions, "suggest", lambda line: [
        {"artist": "The Imaginary Band", "title": "Kettle Song", "video_title": "v"}])

    result = route.search_lyrics(_request(), "  the kettle   sings of distant trams ")

    assert result == {"library": [hit], "suggestions": [
        {"artist": "The Imaginary Band", "title": "Kettle Song", "video_title": "v"}]}


def test_a_youtube_failure_keeps_the_library_hits_and_adds_a_warning(route, monkeypatch):
    hit = {"path": "Kettle Song.flac", "title": "Kettle Song", "lyric_line": "x"}
    monkeypatch.setattr(route.lyrics_index, "search", lambda root, line: [hit])

    def broken(line):
        raise RuntimeError("yt-dlp fell over")
    monkeypatch.setattr(route.lyric_suggestions, "suggest", broken)

    result = route.search_lyrics(_request(), "the kettle sings of distant trams")

    assert result["library"] == [hit] and result["suggestions"] == []
    assert "suggestions did not come back" in result["warning"]


def test_a_switched_off_source_is_explained(route, monkeypatch):
    monkeypatch.setattr(route.lyrics_index, "search", lambda root, line: [])

    def off(line):
        raise route.lyric_suggestions.SuggestionsUnavailable("YouTube is switched off, so there are no song suggestions.")
    monkeypatch.setattr(route.lyric_suggestions, "suggest", off)

    result = route.search_lyrics(_request(), "the kettle sings of distant trams")

    assert result["warning"] == "YouTube is switched off, so there are no song suggestions."


def test_an_unready_library_index_is_a_warning_not_a_miss(route, monkeypatch):
    monkeypatch.setattr(route.lyrics_index, "search", lambda root, line: None)
    monkeypatch.setattr(route.lyric_suggestions, "suggest", lambda line: [])

    result = route.search_lyrics(_request(), "the kettle sings of distant trams")

    assert result["library"] == [] and "not searchable yet" in result["warning"]


def test_the_route_counts_words_the_way_the_index_does():
    assert len(lyrics_index.words("kettle sings of")) == 3
