"""The Lyrics switch and its two lists, checked without a browser.

The feature is wired by id and class name across index.html, search.js, and
style.css, and talks to one route. A rename in one of them fails quietly in the
browser: a switch that does nothing, a button that never searches.
"""

import re

import pytest

from app_source import ROOT

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "static" / "js" / "search.js").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
ROUTES = (ROOT / "routes" / "search.py").read_text(encoding="utf-8")


def _lyric_js():
    start = JS.index("// ----- Lyric search -----")
    return JS[start:JS.index("// The player hands over a search it could not answer")]


def test_every_element_the_lyric_code_looks_up_is_in_the_page():
    ids = set(re.findall(r"getElementById\('(lyric\w+)'\)", _lyric_js()))

    assert {"lyricSearchToggle", "lyricSearchHint"} <= ids
    assert all(f'id="{i}"' in HTML for i in ids), ids


def test_the_switch_sits_just_below_the_search_box_and_starts_off():
    after_box = HTML[HTML.index('id="singleTrackSearch"'):]

    assert after_box.index('id="lyricSearchToggle"') < after_box.index('id="sourceHealthStrip"')
    toggle = re.search(r'<input[^>]*id="lyricSearchToggle"[^>]*>', HTML).group(0)
    assert "checked" not in toggle, "off on every load, or searching for a song name becomes baffling"
    assert 'id="lyricSearchHint" hidden' in HTML


def test_search_branches_to_lyrics_only_when_the_switch_is_on():
    search = JS[JS.index("async function search()"):JS.index("// Streaming search:")]

    assert "if (lyricModeOn())" in search and "await searchLyrics(query)" in search
    # After the link check, so a pasted URL still goes to Bulk Import.
    assert search.index("isSearchableTrackLink(query)") < search.index("lyricModeOn()")


def test_the_route_the_code_calls_exists_with_the_three_word_rule():
    assert "/api/search/lyrics?q=${encodeURIComponent(query)}" in _lyric_js()
    assert '@router.get("/api/search/lyrics")' in ROUTES
    assert "LYRIC_MIN_WORDS = 3" in _lyric_js() and "LYRIC_MIN_WORDS = 3" in ROUTES


def test_suggestions_hand_back_to_the_normal_search_with_lyrics_off():
    handoff = _lyric_js()[_lyric_js().index("function searchForSuggestion"):]

    assert "setLyricMode(false)" in handoff
    assert "`${song.artist} - ${song.title}`" in handoff
    assert handoff.index("setSearchValue") < handoff.index("search();")
    assert "Search for this" in _lyric_js()


def test_the_player_hand_off_is_always_a_song_search():
    search_for = JS[JS.index("function searchFor(query)"):]

    assert "setLyricMode(false)" in search_for[:search_for.index("search();")]


def test_the_empty_states_speak_plainly():
    assert "No song in your library has that line." in _lyric_js()
    assert "YouTube had no idea either." in _lyric_js()
    assert "In your library" in _lyric_js() and "Suggestions" in _lyric_js()


def test_user_text_reaches_the_page_only_through_escapeHtml():
    rendered = _lyric_js()[_lyric_js().index("function renderLyricResults"):_lyric_js().index("// Back to a normal search")]
    lines = [ln for ln in rendered.splitlines() if "${" in ln and re.search(r"track\.|song\.|data\.warning", ln)]

    assert lines
    assert all("escapeHtml(" in ln for ln in lines), lines


def test_every_class_the_lyric_code_writes_has_a_style():
    classes = set(re.findall(r'class="([^"]*)"', _lyric_js())) | {"lyric-search-row", "lyric-search-toggle", "lyric-search-hint"}
    # lyric-search-for is a hook for querySelectorAll; the button is styled as a .btn.
    wanted = {c for group in classes for c in group.split() if c.startswith("lyric")} - {"lyric-search-for"}

    assert wanted
    assert all(f".{c}" in CSS for c in wanted), sorted(c for c in wanted if f".{c}" not in CSS)


def test_the_lyric_css_uses_the_spacing_scale():
    block = CSS[CSS.index("/* Lyric search: the Lyrics switch"):CSS.index(".source-health-strip {")]
    offenders = re.findall(r"\b(?:margin|padding|gap)[a-z-]*\s*:\s*([^;]*);", block)

    assert offenders
    for value in offenders:
        for length in re.findall(r"(?<![\w.-])(\d+(?:\.\d+)?px)", value):
            assert length == "1px", f"raw spacing in the lyric CSS: {value}"
        assert value.strip() in {"0"} or "var(--space-" in value, value
