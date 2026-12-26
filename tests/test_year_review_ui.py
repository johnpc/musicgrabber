"""Year in review, in a browser with a stubbed server.

It turns up by itself once per session between 1 December and Twelfth Night,
from December 2027 on, never on top of the release notes, and never to tell
someone they did nothing. The rest of the time, this first December included,
it waits behind five clicks on the footer in Settings, System. The clock is
pinned so the season is not whatever day the suite runs.
"""

import copy
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui

HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
ORIGIN = "http://musicgrabber.test"

REVIEW = {
    "year": 2026, "complete": False,
    "downloads": {"completed": 1200, "still_here": 1100, "failed": 3, "cancelled": 0,
                  "first": {"artist": "RAYE", "title": "Escapism.", "created_at": "2026-02-03 09:00:00"},
                  "by_month": [0, 100, 0, 0, 0, 0, 0, 0, 0, 0, 1100, 0],
                  "busiest_hour": {"hour": 3, "count": 90}, "busiest_day": {"date": "2026-11-05", "count": 80}},
    "top_artists": [{"artist": "Blur", "count": 40, "source": "Monochrome"}],
    "sources": [{"id": "monochrome", "label": "Monochrome", "count": 1100}],
    "quality": {"lossless": 600, "lossy": 400, "unknown": 100, "fake_lossless": 7,
                "converted_from_lossless": 0, "top_format": {"format": "FLAC", "count": 600},
                "lowest": {"quality": "MP3 96kbps", "count": 2}},
    "searches": {"total": 50, "found_nothing": 5, "top_artist": {"artist": "Blur", "n": 9},
                 "last_empty": "Blondie Heart of Glass"},
    "plays": {"count": 0, "hours": 0, "players": {}, "top_track": None, "top_artist": None},
    "listenbrainz": [{"artist": "Lorde", "listens": 300}],
}


@contextmanager
def _page(when, review=REVIEW, seen_version=True):
    playwright_api = pytest.importorskip("playwright.sync_api")
    asked = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "musicgrabber.test":
            return route.abort()
        if url.path == "/":
            return route.fulfill(content_type="text/html",
                                 body=HTML.replace("__ROOT_PATH__", "").replace("__CACHE_BUST__", "test"))
        if url.path.startswith("/static/"):
            path = ROOT / url.path.lstrip("/")
            return route.fulfill(path=path) if path.is_file() else route.fulfill(status=404)
        data = {}
        if url.path == "/api/config":
            data = {"users_exist": False, "volume_mounted": True, "version": "4.7.1"}
        elif url.path in ("/api/sources", "/api/sources/health"):
            data = {"sources": []}
        elif url.path == "/api/year-in-review":
            asked.append(url.path)
            data = review
        route.fulfill(json=data)

    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(executable_path=executable)) as browser:
            page = browser.new_page(service_workers="block")
            page.clock.set_fixed_time(when)
            if seen_version:
                page.add_init_script("localStorage.setItem('seen_version', '4.7.1')")
            page.route("**/*", serve)
            page.goto(ORIGIN)
            playwright_api.expect(page.locator("#bootPanel")).to_have_count(0)
            yield page, playwright_api.expect, asked


def _december():
    return datetime(2027, 12, 4, 20, tzinfo=timezone.utc)


def test_in_december_it_arrives_once_per_session_and_walks_through():
    with _page(_december()) as (page, expect, asked):
        overlay = page.locator("#yearReviewOverlay")
        expect(overlay).to_be_visible()
        expect(page.locator("#yearReviewTitle")).to_have_text("2026 in review")
        expect(page.locator("#yearReviewBackBtn")).to_be_disabled()
        text = []
        for _ in range(20):
            text.append(page.locator("#yearReviewBody").inner_text())
            if page.locator("#yearReviewNextBtn").inner_text() == "Done":
                break
            page.locator("#yearReviewNextBtn").click()
        everything = "\n".join(text)
        assert "1,200" in everything and "Blur" in everything and "Lorde" in everything
        assert '"Escapism"' in everything  # its own full stop does not clash with ours
        assert "MP3 96kbps" in everything and "MP3s in a nice suit" in everything
        assert "played none of them" in everything
        assert "—" not in everything
        page.locator("#yearReviewNextBtn").click()
        expect(overlay).to_be_hidden()

        page.reload()
        expect(page.locator("#bootPanel")).to_have_count(0)
        page.wait_for_timeout(500)
        expect(overlay).to_be_hidden()
        assert len(asked) == 1


def test_it_waits_for_the_release_notes_to_close():
    with _page(_december(), seen_version=False) as (page, expect, asked):
        expect(page.locator("#releaseNotesOverlay")).to_be_visible()
        expect(page.locator("#yearReviewOverlay")).to_be_hidden()
        page.locator("#releaseNotesOverlay .modal-confirm-btn").click()
        expect(page.locator("#yearReviewOverlay")).to_be_visible()


def test_an_empty_year_does_not_interrupt_anyone():
    empty = copy.deepcopy(REVIEW)
    empty["downloads"].update(completed=0, still_here=0, first=None, busiest_hour=None, busiest_day=None)
    empty["searches"].update(total=0)
    with _page(_december(), review=empty) as (page, expect, asked):
        page.wait_for_timeout(800)
        assert asked == ["/api/year-in-review"]
        expect(page.locator("#yearReviewOverlay")).to_be_hidden()


@pytest.mark.parametrize("when", [datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
                                  datetime(2027, 1, 2, 12, tzinfo=timezone.utc)])
def test_before_launch_closing_release_notes_does_not_open_or_fetch_the_review(when):
    with _page(when, seen_version=False) as (page, expect, asked):
        expect(page.locator("#releaseNotesOverlay")).to_be_visible()
        expect(page.locator("#yearReviewOverlay")).to_be_hidden()
        page.locator("#releaseNotesOverlay .modal-confirm-btn").click()
        page.wait_for_timeout(500)
        assert asked == []
        expect(page.locator("#yearReviewOverlay")).to_be_hidden()


@pytest.mark.parametrize("when", [datetime(2026, 12, 5, 20, tzinfo=timezone.utc),
                                  datetime(2027, 1, 5, 12, tzinfo=timezone.utc),
                                  datetime(2027, 7, 1, 12, tzinfo=timezone.utc),
                                  datetime(2028, 1, 7, 12, tzinfo=timezone.utc)])
def test_out_of_season_it_hides_behind_five_clicks(when):
    with _page(when) as (page, expect, asked):
        page.wait_for_timeout(500)
        assert asked == []
        page.locator('.tab[data-tab="settings"]').click()
        page.locator('#settingsModePills .pill[data-value="system"]').click()
        footer = page.locator(".settings-footer")
        for _ in range(4):
            footer.click()
        page.wait_for_timeout(300)
        expect(page.locator("#yearReviewOverlay")).to_be_hidden()
        footer.click()
        expect(page.locator("#yearReviewOverlay")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("#yearReviewOverlay")).to_be_hidden()
