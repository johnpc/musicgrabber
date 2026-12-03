"""The Lyrics switch and its two lists, checked without a browser.

The feature is wired by id and class name across index.html, search.js, and
style.css, and talks to one route. A rename in one of them fails quietly in the
browser: a switch that does nothing, a button that never searches.
"""

import re
import shutil
import subprocess

import pytest

from app_source import ROOT

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "static" / "js" / "search.js").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
ROUTES = (ROOT / "routes" / "search.py").read_text(encoding="utf-8")
CONSTANTS = (ROOT / "core" / "constants.py").read_text(encoding="utf-8")
CORE_JS = (ROOT / "static" / "js" / "core.js").read_text(encoding="utf-8")
PLAYER_JS = (ROOT / "static" / "js" / "player-library.js").read_text(encoding="utf-8")
PLAYER_CSS = (ROOT / "static" / "player.css").read_text(encoding="utf-8")
PLAYER_ROUTES = (ROOT / "routes" / "player.py").read_text(encoding="utf-8")


def _lyric_js():
    start = JS.index("// ----- Lyric search -----")
    return JS[start:JS.index("// The player hands over a search it could not answer")]


def test_every_element_the_lyric_code_looks_up_is_in_the_page():
    ids = set(re.findall(r"getElementById\('(lyric\w+)'\)", _lyric_js()))

    assert "lyricSearchToggle" in ids
    assert all(f'id="{i}"' in HTML for i in ids), ids


def test_the_switch_is_a_button_inside_the_search_box_and_starts_off():
    box = HTML[HTML.index('id="singleTrackSearch"'):HTML.index('id="sourceHealthStrip"')]
    toggle = re.search(r'<button[^>]*id="lyricSearchToggle"[^>]*>', box)

    assert toggle, "the lyrics button lives inside the search box, not on a row of its own"
    assert 'aria-pressed="false"' in toggle.group(0), "off on every load, or searching for a song name becomes baffling"
    assert 'aria-label="Search by lyrics"' in toggle.group(0)
    assert "lyric-search-row" not in HTML


def test_the_lyrics_button_does_not_cover_typed_text_or_the_clear_button():
    def rule(selector, block=CSS):
        return block[block.index(selector + " {"):].split("}", 1)[0]

    def right(selector, block=CSS):
        return int(re.search(r"right:\s*(\d+)px", rule(selector, block)).group(1))

    def padding(block=CSS):
        return int(re.search(r"padding-right:\s*(\d+)px", rule(".search-input", block)).group(1))

    assert right(".search-clear-btn") >= right(".search-lyric-btn") + 28
    assert padding() >= right(".search-clear-btn") + 28
    phone = CSS[CSS.index("/* Clear the 44px button and its 8px offset, with a gap */"):]
    assert right(".search-clear-btn", phone) >= right(".search-lyric-btn", phone) + 28
    assert padding(phone) >= right(".search-clear-btn", phone) + 28
    assert '.search-lyric-btn[aria-pressed="true"]' in CSS, "the on state has to be obvious"


def test_search_branches_to_lyrics_only_when_the_switch_is_on():
    search = JS[JS.index("async function search()"):JS.index("// Streaming search:")]

    assert "if (!isTrackLink && lyricModeOn())" in search and "await searchLyrics(query)" in search
    # Track links stay in Tracks and album and playlist links go to Bulk Import.
    assert search.index("isSearchableTrackLink(query)") < search.index("lyricModeOn()")


def test_amazon_track_links_stay_in_tracks():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the browser link check")
    classifier = JS[JS.index("function isSearchableTrackLink"):JS.index("async function search()")]
    checks = """
        const assert = require('node:assert/strict');
        assert.equal(isSearchableTrackLink('https://music.amazon.co.uk/tracks/B0TRACK00Y'), true);
        assert.equal(isSearchableTrackLink('https://music.amazon.de/albums/B0ALBUM000X?ref=share&trackAsin=B0TRACK00Y'), true);
        assert.equal(isSearchableTrackLink('https://music.amazon.com/albums/B0ALBUM000X'), false);
        assert.equal(isSearchableTrackLink('https://music.amazon.com/playlists/B0ALBUM000X'), false);
        assert.equal(isSearchableTrackLink('https://music.amazon.com.example.org/tracks/B0TRACK00Y'), false);
        assert.equal(isSearchableTrackLink('https://tidal.com/browse/track/12345'), true);
    """
    result = subprocess.run([node, "-e", classifier + checks], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_the_route_the_code_calls_exists_with_the_three_word_rule():
    assert "/api/search/lyrics?q=${encodeURIComponent(query)}" in _lyric_js()
    assert '@router.get("/api/search/lyrics")' in ROUTES
    assert "LYRIC_MIN_WORDS = 3" in _lyric_js() and "LYRIC_MIN_WORDS = 3" in CONSTANTS
    assert "LYRIC_MIN_WORDS" in ROUTES and "LYRIC_MIN_WORDS" in PLAYER_ROUTES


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
    classes = set(re.findall(r'class="([^"]*)"', _lyric_js()))
    # These are hooks for querySelectorAll; the buttons are styled as a .btn.
    hooks = {"lyric-search-for", "lyric-play", "lyric-queue"}
    wanted = {c for group in classes for c in group.split() if c.startswith("lyric")} - hooks

    assert wanted
    assert all(f".{c}" in CSS for c in wanted), sorted(c for c in wanted if f".{c}" not in CSS)


def test_the_lyric_css_uses_the_spacing_scale():
    block = CSS[CSS.index("/* Lyric search: the music-note button"):CSS.index(".source-health-strip {")]
    offenders = re.findall(r"\b(?:margin|padding|gap)[a-z-]*\s*:\s*([^;]*);", block)

    assert offenders
    for value in offenders:
        for length in re.findall(r"(?<![\w.-])(\d+(?:\.\d+)?px)", value):
            assert length == "1px", f"raw spacing in the lyric CSS: {value}"
        assert value.strip() in {"0"} or "var(--space-" in value, value


def test_a_library_hit_plays_or_queues_in_the_player():
    rendered = _lyric_js()[_lyric_js().index("function renderLyricResults"):]

    assert "lyric-play" in rendered and "lyric-queue" in rendered
    assert "openPlayer('', { path: track.path, add: button.classList.contains('lyric-queue') })" in rendered


def test_open_player_hands_a_track_over_by_address_or_channel():
    opener = CORE_JS[CORE_JS.index("function openPlayer("):CORE_JS.index("// DOM Elements")]

    assert "params.set('track', track.path)" in opener and "params.set('add', '1')" in opener
    assert "type: 'play-track', path: track.path, add: Boolean(track.add)" in opener


def test_the_player_takes_a_track_from_the_address_and_the_channel():
    assert "params.get('track')" in PLAYER_JS
    assert "message.type === 'play-track'" in PLAYER_JS
    assert "/api/player/track?path=${encodeURIComponent(path)}" in PLAYER_JS
    assert '@router.get("/api/player/track")' in PLAYER_ROUTES


def test_the_player_search_also_asks_the_lyrics_and_never_waits_on_failure():
    run = PLAYER_JS[PLAYER_JS.index("async function runSearch("):PLAYER_JS.index("function searchTheWeb(")]

    assert "/api/player/lyrics?q=${encodeURIComponent(query)}" in run
    assert ".catch(() => null)" in run, "a lyric failure must not break the normal search"
    assert "Lyrics that match" in run
    assert run.index("/api/player/lyrics") < run.index("/api/player/search"), "asked side by side, not after"
    assert '@router.get("/api/player/lyrics")' in PLAYER_ROUTES


def test_the_player_lyric_styles_exist_and_use_the_spacing_scale():
    for name in ("player-list-heading", "player-row-lyric"):
        assert f".{name} {{" in PLAYER_CSS and name in PLAYER_JS
    block = PLAYER_CSS[PLAYER_CSS.index(".player-list-heading {"):PLAYER_CSS.index(".player-empty {")]
    for value in re.findall(r"\b(?:margin|padding|gap)[a-z-]*\s*:\s*([^;]*);", block):
        assert "var(--space-" in value, value
