"""The "Made for you" card on Find New Artists, checked without a browser.

The card is wired by id and class name across three files (index.html, artists.js,
style.css) and talks to three routes. A rename in one of them fails quietly in
the browser: a button that does nothing, a card that never leaves its spinner.
These checks make that loud instead.
"""

import re
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app_source import ROOT

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "static" / "js" / "artists.js").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
ROUTES = (ROOT / "routes" / "discover.py").read_text(encoding="utf-8")


def _weekly_js():
    """The part of artists.js that belongs to the card."""
    start = JS.index("// Made for you: this week's track list")
    end = JS.index("async function loadDiscoverRows")
    return JS[start:end]


def test_every_element_the_card_looks_up_is_in_the_page():
    ids = set(re.findall(r"getElementById\('(madeForYou\w+)'\)", _weekly_js()))

    assert ids, "the card no longer looks anything up, so this test has stopped testing"
    missing = sorted(i for i in ids if f'id="{i}"' not in HTML)
    # The retry button is written into the card's own markup when a load fails.
    assert missing == ["madeForYouRetryBtn"], missing


def test_the_card_sits_above_the_manual_search_in_the_find_new_artists_panel():
    panel = HTML[HTML.index('id="findNewArtistsPanel"'):]

    assert panel.index('id="madeForYouCard"') < panel.index('id="discoverSimilarInput"')
    assert panel.index('id="madeForYouCard"') < panel.index('id="discoverRowsContainer"')


def test_every_route_the_card_calls_exists():
    # Parentheses too, or the dismiss URL stops short at `encodeURIComponent(`.
    calls = set(re.findall(r"/api/discover/weekly[\w/${}.()]*", _weekly_js()))

    assert "/api/discover/weekly" in calls and "/api/discover/weekly/rebuild" in calls
    assert any(c.endswith("/dismiss") for c in calls)
    assert '@router.get("/api/discover/weekly")' in ROUTES
    assert '@router.post("/api/discover/weekly/rebuild")' in ROUTES
    assert '@router.post("/api/discover/weekly/{track_id}/dismiss")' in ROUTES


def test_the_card_is_loaded_with_the_panel_and_wired_once():
    init = JS[JS.index("function initDiscoverPanel"):JS.index("// Made for you: this week's track list")]

    assert "loadMadeForYou()" in init
    assert "wireMadeForYou()" in init
    # The artist rows' retry re-runs initDiscoverPanel; listeners must not stack up.
    assert "_madeForYouWired" in _weekly_js()


def test_grab_the_lot_sends_one_dated_playlist_with_each_tracks_length():
    grab = _weekly_js()[_weekly_js().index("async function madeForYouGrabAll"):]

    assert "/api/bulk-import-async" in grab
    assert "create_playlist: true" in grab and "use_playlists_dir: true" in grab
    assert "playlist_durations: durations" in grab
    assert "Made for you, week" in grab and "dateSuffix" in grab
    # Rows you own, and ones already queued, are not asked for again.
    assert "row._track.owned" in _weekly_js() and "_madeForYouQueued.has(row._track.id)" in _weekly_js()


def test_one_track_and_one_artist_card_queue_through_the_same_path():
    assert "async function discoverQueueByQuery" in JS
    assert JS.count("await discoverQueueByQuery(") == 2


# Classes that exist only so the script or a test can find an element; no rule needed.
HOOKS_ONLY = {"made-for-you-body", "made-for-you-dismiss-btn"}


def test_every_class_the_card_builds_is_styled():
    classes = set(re.findall(r"made-for-you-[a-z-]+", _weekly_js() + HTML))

    unstyled = {c for c in classes if f".{c}" not in CSS}
    assert sorted(unstyled - HOOKS_ONLY) == []


def _card_css():
    return CSS[CSS.index(".made-for-you {"):CSS.index("/* Sticky, because new rows land at the bottom")]


def test_the_cards_css_stays_on_the_spacing_scale():
    offenders = []
    for line in _card_css().splitlines():
        match = re.match(r"\s*(margin|padding|gap)[a-z-]*\s*:\s*([^;]*);", line)
        if not match:
            continue
        for length in re.findall(r"(?<![\w.-])(\d+(?:\.\d+)?(?:px|rem|em))(?!\w)", match.group(2)):
            if length != "1px":
                offenders.append(line.strip())

    assert offenders == [], "Raw spacing in the Made for you CSS, use var(--space-N):\n" + "\n".join(offenders)


def test_weekly_card_refreshes_ownership_and_grabs_only_remaining_tracks():
    playwright_api = pytest.importorskip("playwright.sync_api")
    origin = "http://musicgrabber.test"
    weekly_calls = []
    searches = []
    playlists = []
    tracks = [
        {"id": i, "artist": "Jay-Z", "title": title, "duration": 200 + i, "owned": False, "kind": "missing"}
        for i, title in enumerate(["First track", "Second track", "Third track"], start=1)
    ]

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "musicgrabber.test":
            return route.abort()
        if url.path == "/":
            html = HTML.replace("__ROOT_PATH__", "").replace("__CACHE_BUST__", "test")
            return route.fulfill(content_type="text/html", body=html)
        if url.path.startswith("/static/"):
            path = ROOT / url.path.lstrip("/")
            return route.fulfill(path=path) if path.is_file() else route.fulfill(status=404)

        data = {}
        if url.path == "/api/config":
            data = {"users_exist": False, "volume_mounted": True, "default_convert_audio": False}
        elif url.path in ("/api/sources", "/api/sources/health"):
            data = {"sources": []}
        elif url.path == "/api/discover/rows":
            data = {"rows": [], "signal": "none"}
        elif url.path == "/api/discover/weekly":
            weekly_calls.append(url.path)
            data = {"week_number": 48, "tracks": tracks}
        elif url.path == "/api/search":
            searches.append(route.request.post_data_json["query"])
            data = {"results": [{"video_id": "test-track", "title": "First track", "source": "youtube"}]}
        elif url.path == "/api/bulk-import-async":
            playlists.append(route.request.post_data_json)
        route.fulfill(json=data)

    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(executable_path=executable)) as browser:
            page = browser.new_page(service_workers="block")
            page.route("**/*", serve)
            page.goto(origin)
            playwright_api.expect(page.locator("#bootPanel")).to_have_count(0)
            page.locator('[data-tab="artists"]').click()
            page.get_by_role("button", name="Find New Artists").click()

            first = page.locator(".made-for-you-track").filter(has_text="First track")
            playwright_api.expect(first).to_be_visible()
            assert not searches and not playlists
            first.get_by_role("button", name="Grab it").click()
            playwright_api.expect(first.get_by_role("button", name="Queued")).to_be_disabled()
            assert searches == ["Jay-Z - First track"]

            page.get_by_role("button", name="Followed Artists").click()
            tracks[1]["owned"] = True
            page.get_by_role("button", name="Find New Artists").click()
            playwright_api.expect(page.get_by_text("In library", exact=True)).to_be_visible()
            playwright_api.expect(first.get_by_role("button", name="Queued")).to_be_disabled()
            assert len(weekly_calls) == 2

            page.locator("#madeForYouGrabAllBtn").click()
            playwright_api.expect(page.locator("#madeForYouGrabAllBtn")).to_have_text("Queued 1")
            assert len(playlists) == 1
            assert playlists[0]["songs"] == "Jay-Z - Third track"
            assert playlists[0]["playlist_durations"] == {"Jay-Z - Third track": 203}
            assert playlists[0]["create_playlist"] and playlists[0]["use_playlists_dir"]
