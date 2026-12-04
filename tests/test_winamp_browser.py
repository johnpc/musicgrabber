"""Exercise the Winamp layout in Chromium without touching the local library."""

import io
import json
import wave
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


def _silence(seconds):
    """A quiet little WAV, so Webamp has something real to play."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(1)
        out.setframerate(8000)
        out.writeframes(b"\x80" * 8000 * seconds)
    return buffer.getvalue()


def test_winamp_reports_plays_and_saves_its_playlist_as_an_m3u():
    """Backlog Winamp extras: plays count as Native counts them, and Save list
    writes an M3U through the route Native's queue uses."""
    playwright_api = pytest.importorskip("playwright.sync_api")
    audio = _silence(40)
    posted = {}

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
            if not folder:
                return route.fulfill(json={"index_ready": True, "folders": [
                    {"name": "Boards of Canada", "path": "Boards of Canada", "tracks": 1}], "tracks": []})
            return route.fulfill(json={"index_ready": True, "folders": [], "tracks": [
                {"path": "Boards of Canada/Roygbiv.wav", "title": "Roygbiv", "artist": "Boards of Canada",
                 "duration": 31, "codec": "pcm"}]})
        if url.path == "/api/player/stream":
            return route.fulfill(content_type="audio/wav", body=audio)
        if url.path in ("/api/player/played", "/api/player/queue-playlist"):
            posted[url.path] = json.loads(route.request.post_data or "{}")
            return route.fulfill(json={"recorded": True} if url.path.endswith("played")
                                 else {"name": "Night drive", "entries": 1, "skipped": 0})
        return route.fulfill(json={})

    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(
                executable_path=executable, args=["--autoplay-policy=no-user-gesture-required"])) as browser:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.route("**/*", serve)
            page.goto(f"{ORIGIN}/player")
            expect = playwright_api.expect
            expect(page.locator("#webamp #main-window")).to_be_visible()

            page.get_by_role("button", name="Boards of Canada", exact=True).click()
            page.locator("#playerBrowseList .player-row-main", has_text="Roygbiv").click()
            # Real time, because Webamp keeps its own: a 31-second track counts
            # once half of it has been heard, about sixteen seconds in.
            with page.expect_request("**/api/player/played", timeout=40_000):
                pass
            page.wait_for_timeout(200)
            assert posted["/api/player/played"]["path"] == "Boards of Canada/Roygbiv.wav"
            assert posted["/api/player/played"]["listened_seconds"] >= 15.5
            assert posted["/api/player/played"]["duration"] == 31

            page.once("dialog", lambda dialog: dialog.accept("Night drive"))
            # Webamp's menus ignore a pointer pressed by a robot; a scripted click is the same handler.
            page.evaluate("document.querySelector('#playlist-list-menu').click()")
            page.evaluate("document.querySelector('#playlist-list-menu .save-list').click()")
            expect(page.get_by_text("Saved Night drive with 1 track")).to_be_visible()
            assert posted["/api/player/queue-playlist"] == {"name": "Night drive", "paths": ["Boards of Canada/Roygbiv.wav"]}



def test_winamp_opens_in_your_skin_and_plays_the_hand_picked_presets():
    """Each person's skins and default (library/winamp_skins.py), and Milkdrop's
    curated presets from static/milkdrop rather than the bundle's hundred-odd."""
    playwright_api = pytest.importorskip("playwright.sync_api")
    house = (STATIC / "skins" / "musicgrabber.wsz").read_bytes()
    listing = {"skins": [{"name": "Bento", "size": len(house)}], "default": "Bento"}
    seen = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "musicgrabber.test":
            return route.abort()
        query = parse_qs(url.query)
        if url.path.startswith("/api/") or url.path.startswith("/static/milkdrop/"):
            seen.append((route.request.method, url.path, query))
        if url.path == "/player":
            html = (STATIC / "player.html").read_text(encoding="utf-8")
            html = html.replace("__ROOT_PATH__", "").replace("__CACHE_BUST__", "test")
            return route.fulfill(content_type="text/html", body=html)
        if url.path.startswith("/static/"):
            path = STATIC / url.path.removeprefix("/static/")
            return route.fulfill(path=path) if path.is_file() else route.fulfill(status=404)
        if url.path == "/api/player/skins" and route.request.method == "GET":
            return route.fulfill(json=listing)
        if url.path == "/api/player/skin":
            return route.fulfill(body=house, content_type="application/zip")
        if url.path == "/api/player/skins/default":
            return route.fulfill(json={**listing, "default": query["skin"][0]})
        if url.path == "/api/player/skins" and route.request.method == "POST":
            name = query["name"][0].removesuffix(".wsz")
            return route.fulfill(json={"name": name, "default": "musicgrabber",
                                       "skins": listing["skins"] + [{"name": name, "size": 1}]})
        if url.path == "/api/auth/stream-token":
            return route.fulfill(json={"expires_in": 300})
        return route.fulfill(json={})

    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(executable_path=executable)) as browser:
            page = browser.new_page(viewport={"width": 1400, "height": 900})
            page.route("**/*", serve)
            page.goto(f"{ORIGIN}/player")
            expect = playwright_api.expect
            expect(page.locator("#webamp #main-window")).to_be_visible()

            paths = [path for _, path, _ in seen]
            # Webamp fetches the skin itself, so the cookie comes first.
            assert "/api/player/skin" in paths
            assert paths.index("/api/auth/stream-token") < paths.index("/api/player/skin")
            assert [q["name"] for _, p, q in seen if p == "/api/player/skin"][0] == ["Bento"]

            if not any(p.startswith("/static/milkdrop/") for p in paths):
                page.locator("#playerVisualiserToggle").click()
            page.wait_for_timeout(3000)
            presets = [p for _, p, _ in seen if p.startswith("/static/milkdrop/")]
            assert presets, "Milkdrop never asked for a preset"
            assert all((STATIC / p.removeprefix("/static/")).is_file() for p in presets)

            page.locator("#playerSkinsToggle").click()
            dialog = page.locator("#playerSkinsDialog")
            expect(dialog).to_be_visible()
            radios = dialog.locator('input[name="playerSkin"]')
            expect(radios).to_have_count(3)
            expect(dialog.locator('input[value="Bento"]')).to_be_checked()
            dialog.locator('input[value="musicgrabber"]').check()
            page.wait_for_timeout(300)
            assert ("PUT", "/api/player/skins/default", {"skin": ["musicgrabber"]}) in seen

            dialog.locator("#playerSkinsFile").set_input_files(
                {"name": "Winamp Classic.wsz", "mimeType": "application/zip", "buffer": house})
            expect(dialog.locator('input[value="Winamp Classic"]')).to_have_count(1)
            assert any(m == "POST" and p == "/api/player/skins" and q["name"] == ["Winamp Classic.wsz"]
                       for m, p, q in seen)
            page.locator("#playerSkinsClose").click()
            expect(dialog).to_be_hidden()
