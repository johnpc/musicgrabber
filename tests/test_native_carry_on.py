"""Carry on from another player (Karl, room AM-TJ5T #114): offered on opening, never automatic."""
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui


def _track(name):
    return {"path": f"Singles/Artist - {name}.flac", "title": name, "artist": "Artist", "album": "", "duration": 200}


def _place(device_id="phone-1"):
    return {"resume": {
        "device_id": device_id, "device": "MG Player on Pixel", "track": _track("Two"), "position_ms": 133_000,
        "queue": [_track("One"), _track("Two")], "index": 1, "updated_at": "2099-01-01T00:00:00+00:00",
    }}


def _open(playwright_api, place, device_id=None):
    shared = []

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
        if url.path == "/api/player/resume":
            if route.request.method == "PUT":
                shared.append(route.request.post_data)
                return route.fulfill(json={"saved": True})
            return route.fulfill(json=place)
        if url.path == "/api/config":
            return route.fulfill(json={"users_exist": False, "volume_mounted": True})
        route.fulfill(json={})

    playwright = playwright_api.sync_playwright().start()
    executable = playwright.chromium.executable_path
    if not Path(executable).is_file():
        playwright.stop()
        pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
    browser = playwright.chromium.launch(executable_path=executable)
    context = browser.new_context(viewport={"width": 1400, "height": 900}, service_workers="block")
    if device_id:
        context.add_init_script(f"localStorage.setItem('mg_device_id', '{device_id}')")
    context.route("**/*", serve)
    page = context.new_page()
    page.goto("http://musicgrabber.test/player2")
    return playwright, browser, page, shared


def test_a_newer_place_elsewhere_is_offered_and_carried_on_only_when_asked():
    playwright_api = pytest.importorskip("playwright.sync_api")
    expect = playwright_api.expect
    playwright, browser, page, shared = _open(playwright_api, _place())
    try:
        card = page.locator("#nativeCarryOn")
        expect(card).to_be_visible()
        expect(card).to_contain_text("Carry on from MG Player on Pixel: Two at 2:13?")
        # Offered, not done: the queue is untouched until asked.
        expect(page.locator("#nativeQueueCount")).not_to_have_text("2 tracks")
        page.locator("#nativeCarryOnPlay").click()
        expect(card).to_be_hidden()
        expect(page.locator("#nativeQueueCount")).to_have_text("2 tracks")
        # Nothing has played here, so nothing went back to the server to overwrite the phone's place.
        assert shared == []
    finally:
        browser.close()
        playwright.stop()


def test_not_now_leaves_everything_as_it_was():
    playwright_api = pytest.importorskip("playwright.sync_api")
    expect = playwright_api.expect
    playwright, browser, page, shared = _open(playwright_api, _place())
    try:
        expect(page.locator("#nativeCarryOn")).to_be_visible()
        page.locator("#nativeCarryOnDismiss").click()
        expect(page.locator("#nativeCarryOn")).to_be_hidden()
        expect(page.locator("#nativeQueueCount")).not_to_have_text("2 tracks")
        assert shared == []
    finally:
        browser.close()
        playwright.stop()


def test_its_own_place_is_not_offered_back():
    playwright_api = pytest.importorskip("playwright.sync_api")
    expect = playwright_api.expect
    playwright, browser, page, _ = _open(playwright_api, _place(device_id="this-browser"), device_id="this-browser")
    try:
        page.wait_for_timeout(500)
        expect(page.locator("#nativeCarryOn")).to_be_hidden()
    finally:
        browser.close()
        playwright.stop()
