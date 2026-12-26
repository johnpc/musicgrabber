"""Turn a night into a playlist (Karl, room #261): Native's Played, By time.

Pick when, see what you heard in the order you heard it, each song once,
then play it again or save it as a playlist through the queue's own route.
"""
import json
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui


def _track(name):
    return {"path": f"Singles/{name}.flac", "title": name, "artist": "Test Artist", "album": "", "duration": 200}


PLAYS = [
    {"path": "Singles/First.flac", "title": "First", "artist": "Test Artist", "duration": 200, "played_at": "2026-11-28 19:05:00", "track": _track("First")},
    {"path": "Singles/Gone.flac", "title": "Gone", "artist": "Test Artist", "duration": 200, "played_at": "2026-11-28 19:40:00", "track": None},
    {"path": "Singles/Second.flac", "title": "Second", "artist": "Test Artist", "duration": 200, "played_at": "2026-11-28 20:10:00", "track": _track("Second")},
    # Played twice in one night: it goes in once, at its first play.
    {"path": "Singles/First.flac", "title": "First", "artist": "Test Artist", "duration": 200, "played_at": "2026-11-28 22:00:00", "track": _track("First")},
]


def test_a_night_reads_in_order_once_each_and_saves_as_a_playlist():
    playwright_api = pytest.importorskip("playwright.sync_api")
    asked, saved = [], []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "musicgrabber.test":
            return route.abort()
        if url.path == "/player2":
            html = (ROOT / "static" / "player2.html").read_text(encoding="utf-8")
            return route.fulfill(content_type="text/html", body=html.replace("__ROOT_PATH__", "").replace("__CACHE_BUST__", "test"))
        if url.path.startswith("/static/"):
            path = ROOT / url.path.lstrip("/")
            return route.fulfill(path=path) if path.is_file() else route.fulfill(status=404)
        if url.path == "/api/player/history":
            query = parse_qs(url.query)
            if "since" in query:
                asked.append((query["since"][0], query["until"][0]))
                return route.fulfill(json={"plays": PLAYS})
            return route.fulfill(json={"plays": []})
        if url.path == "/api/player/queue-playlist":
            body = json.loads(route.request.post_data)
            saved.append(body)
            return route.fulfill(json={"name": body["name"], "entries": len(body["paths"]), "skipped": 0})
        if url.path == "/api/config":
            return route.fulfill(json={"users_exist": False, "volume_mounted": True})
        route.fulfill(json={})

    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(executable_path=executable)) as browser:
            context = browser.new_context(viewport={"width": 1400, "height": 900}, service_workers="block", timezone_id="Europe/London")
            context.route("**/*", serve)
            page = context.new_page()
            page.goto("http://musicgrabber.test/player2")
            page.locator('#playerModePills [data-value="history"]').click()
            page.locator("#playerHistoryNight").click()

            expect = playwright_api.expect
            expect(page.locator("#playerNight")).to_be_visible()
            expect(page.locator("#playerHistoryNight")).to_have_attribute("aria-pressed", "true")
            # It starts on this evening, from six.
            assert page.locator("#playerNightFrom").input_value().endswith("T18:00")

            page.locator("#playerNightFrom").fill("2026-11-28T18:00")
            page.locator("#playerNightTo").fill("2026-11-28T23:30")
            with page.expect_response(lambda response: "since=2026-11-28" in response.url):
                page.locator("#playerNightTo").dispatch_event("change")
            expect(page.locator("#playerNightSummary")).to_have_text("3 songs, 1 no longer in the library")
            # The browser's local times go to the server as UTC (London is on GMT in November).
            assert asked[-1] == ("2026-11-28T18:00:00.000Z", "2026-11-28T23:30:00.000Z")

            rows = page.locator("#playerHistoryList .player-row")
            expect(rows).to_have_count(3)
            assert rows.locator(".player-row-title").all_inner_texts() == ["First", "Gone", "Second"]
            assert "19:05" in rows.first.locator(".player-row-sub").inner_text()

            # The end before the start is refused before anything is asked.
            calls = len(asked)
            page.locator("#playerNightTo").fill("2026-11-28T17:00")
            page.locator("#playerNightTo").dispatch_event("change")
            expect(page.locator("#playerNightSummary")).to_have_text("Pick a start, and an end after it.")
            page.wait_for_timeout(400)  # past the debounce, in case it asked anyway
            assert len(asked) == calls

            page.locator("#playerNightTo").fill("2026-11-28T23:30")
            with page.expect_response(lambda response: "since=2026-11-28" in response.url):
                page.locator("#playerNightTo").dispatch_event("change")
            expect(page.locator("#playerNightActions")).to_be_visible()
            page.locator("#playerNightSave").click()
            expect(page.locator("#playerNightName")).to_have_value("Played Sat 28 Nov 2026")
            page.locator("#playerNightName").fill("Saturday night")
            page.locator("#playerNightSaveOk").click()
            expect(page.locator("#playerToast")).to_contain_text("Saved Saturday night with 2 tracks")
            assert saved == [{"name": "Saturday night", "paths": ["Singles/First.flac", "Singles/Second.flac"]}]
            expect(page.locator("#playerNightSaveForm")).to_be_hidden()
