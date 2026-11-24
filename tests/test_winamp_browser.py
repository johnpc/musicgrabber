"""Exercise the Winamp layout in Chromium without touching the local library."""

from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest


pytestmark = pytest.mark.ui
STATIC = Path(__file__).resolve().parents[1] / "static"
ORIGIN = "http://musicgrabber.test"


@pytest.mark.parametrize("width,height", [(360, 635), (320, 460)])
def test_winamp_phone_library_scrolls_inside_the_viewport(width, height):
    playwright_api = pytest.importorskip("playwright.sync_api")

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "musicgrabber.test":
            return route.abort()
        if url.path == "/player":
            html = (STATIC / "player.html").read_text(encoding="utf-8")
            html = html.replace("__ROOT_PATH__", "").replace("__CACHE_BUST__", "test")
            return route.fulfill(content_type="text/html", body=html)
        if url.path.startswith("/static/"):
            path = STATIC / url.path.removeprefix("/static/")
            return route.fulfill(path=path) if path.is_file() else route.fulfill(status=404)
        if url.path == "/api/player/browse":
            folder = parse_qs(url.query).get("folder", [""])[0]
            folders = [
                {"name": f"Folder {index:02}", "path": f"Folder {index:02}", "tracks": 1}
                for index in range(1, 21)
            ] if not folder else []
            tracks = [{"path": f"{folder}/Track.flac", "title": "Track"}] if folder else []
            return route.fulfill(json={"index_ready": True, "folders": folders, "tracks": tracks})
        return route.fulfill(json={})

    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(executable_path=executable)) as browser:
            page = browser.new_page(viewport={"width": width, "height": height}, is_mobile=True, has_touch=True)
            page.route("**/*", serve)
            page.goto(f"{ORIGIN}/player")
            expect = playwright_api.expect
            expect(page.locator("#webamp #main-window")).to_be_visible()
            expect(page.locator("#playerLibraryToggle")).to_be_in_viewport(ratio=1)
            expect(page.locator("#playerBrowseList .player-row")).to_have_count(20)

            assert page.evaluate("document.scrollingElement.scrollHeight === innerHeight")
            assert page.evaluate("document.scrollingElement.scrollWidth === innerWidth")
            library = page.locator("#playerLibrary")
            assert library.bounding_box()["height"] >= page.locator("#playerStage").bounding_box()["height"]

            browse = page.locator('[data-mode="browse"]')
            bounds = browse.bounding_box()
            x = round(bounds["x"] + bounds["width"] / 2)
            start_y = round(bounds["y"] + bounds["height"] - 15)
            session = page.context.new_cdp_session(page)
            session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": start_y}]})
            for step in range(1, 7):
                session.send("Input.dispatchTouchEvent", {
                    "type": "touchMove", "touchPoints": [{"x": x, "y": start_y - step * 15}],
                })
            session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
            page.wait_for_function("document.querySelector('[data-mode=browse]').scrollTop > 0")
            assert page.evaluate("scrollY") == 0

            page.get_by_role("button", name="Folder 20", exact=True).tap()
            expect(page.get_by_role("button", name="Track", exact=True)).to_be_in_viewport(ratio=1)
            assert browse.evaluate("element => element.scrollTop") == 0

            page.locator("#playerLibraryToggle").tap()
            expect(library).to_be_hidden()
            page.locator("#playerLibraryToggle").tap()
            expect(page.get_by_role("button", name="Track", exact=True)).to_be_in_viewport(ratio=1)
