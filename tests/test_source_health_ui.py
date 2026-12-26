"""The Sources strip under the search box, when Zarz is rate-limiting us.

The chip goes amber rather than red (the source is fine, it just wants a
breather), says how long for, and names the road that still delivers.
"""

import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui

HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")


def _entry(sid, label, **extra):
    return {"id": sid, "label": label, "healthy": True, "reason": "", "checked_at": time.time(),
            "retry_at": 0, "available": True, "enabled": True, "rate_limited": {}, **extra}


def _strip(health):
    playwright_api = pytest.importorskip("playwright.sync_api")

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
        if url.path == "/api/config":
            return route.fulfill(json={"users_exist": False, "volume_mounted": True})
        if url.path == "/api/sources/health":
            return route.fulfill(json={"sources": health})
        return route.fulfill(json={})

    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(executable_path=executable)) as browser:
            page = browser.new_page(service_workers="block")
            page.route("**/*", serve)
            page.goto("http://musicgrabber.test")
            chip = page.locator(".source-health-chip", has_text="Zarz")
            playwright_api.expect(chip).to_be_visible()
            return {
                "class": chip.get_attribute("class"),
                "title": chip.get_attribute("title"),
                "summary": page.locator(".source-health-summary").inner_text(),
            }


def test_a_rate_limited_tidal_road_turns_the_zarz_chip_amber_and_names_amazon():
    soon = time.time() + 270
    chip = _strip([_entry("youtube", "YouTube"),
                   _entry("zarz", "Zarz", rate_limited={"zarz": soon}, routes=["zarz", "amazon"])])
    assert "limited" in chip["class"].split()
    assert chip["title"] == ("Zarz is rate-limiting us, back in about 5 minutes. "
                             "Songs come through Zarz's Amazon route meanwhile.")
    assert "1 rate-limited" in chip["summary"]


def test_both_roads_limited_says_other_sources_carry_on():
    soon = time.time() + 30
    chip = _strip([_entry("zarz", "Zarz", rate_limited={"zarz": soon, "amazon": soon}, routes=["zarz", "amazon"])])
    assert chip["title"].startswith("Zarz is rate-limiting us, back in about 1 minute.")
    assert chip["title"].endswith("Other sources carry on meanwhile.")


def test_a_limit_already_lifted_is_just_green():
    chip = _strip([_entry("zarz", "Zarz", rate_limited={"zarz": time.time() - 5}, routes=["zarz", "amazon"])])
    assert "healthy" in chip["class"].split()
    assert chip["title"].startswith("Zarz: available")
