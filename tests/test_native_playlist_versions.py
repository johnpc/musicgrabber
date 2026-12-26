"""Earlier versions of a watched playlist in Native's Playlists (Karl, room #261/#272)."""
import json
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui


def _track(name):
    return {"path": f"Singles/Artist - {name}.flac", "title": name, "artist": "Artist", "album": "", "duration": 200}


def test_a_watched_playlist_opens_its_earlier_versions_to_play_or_copy():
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
        if url.path == "/api/player/playlists":
            return route.fulfill(json={"playlists": [
                {"path": "Singles/Daily Jams.m3u", "name": "Daily Jams", "folder": "Singles", "entries": 2, "missing": 0, "watched": True, "versions": 1},
                {"path": "Singles/Mine.m3u", "name": "Mine", "folder": "Singles", "entries": 1, "missing": 0, "watched": False, "versions": 0},
            ]})
        if url.path == "/api/player/playlist-versions":
            asked.append(parse_qs(url.query)["path"][0])
            return route.fulfill(json={"versions": [{"id": 7, "name": "Daily Jams", "taken_at": "2026-11-28 06:00:00", "entries": 3}]})
        if url.path == "/api/player/playlist-versions/7":
            return route.fulfill(json={"name": "Daily Jams", "taken_at": "2026-11-28 06:00:00", "tracks": [_track("One"), _track("Three")], "skipped": 1})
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
            page.locator("#playerPlaylistsPill").click()
            expect = playwright_api.expect

            jams = page.locator("#playerPlaylistList > .player-row").filter(has_text="Daily Jams")
            expect(jams.locator(".player-row-sub")).to_contain_text("1 earlier version")
            # Only a playlist with versions offers them.
            mine = page.locator("#playerPlaylistList > .player-row").filter(has_text="Mine")
            expect(mine.get_by_role("button", name="Earlier versions of Mine")).to_have_count(0)

            toggle = jams.get_by_role("button", name="Earlier versions of Daily Jams")
            toggle.click()
            expect(toggle).to_have_attribute("aria-expanded", "true")
            assert asked == ["Singles/Daily Jams.m3u"]
            version = page.locator(".player-version")
            expect(version).to_have_count(1)
            expect(version.locator(".player-row-title")).to_have_text("Sat 28 Nov 2026, 06:00")
            expect(version.locator(".player-row-sub")).to_have_text("3 tracks")

            # Pressed again, it closes; and opens again.
            toggle.click()
            expect(page.locator(".player-version")).to_have_count(0)
            expect(toggle).to_have_attribute("aria-expanded", "false")
            toggle.click()
            expect(version).to_have_count(1)

            # Play it: the two tracks still here go in the queue, and the gone one is mentioned.
            version.locator(".player-row-main").click()
            expect(page.locator("#playerToast")).to_contain_text("1 track has left the library since")
            expect(page.locator("#nativeQueueCount")).to_have_text("2 tracks")

            version.get_by_role("button", name="Save a copy of the Sat 28 Nov 2026, 06:00 version").click()
            expect(page.locator("#playerToast")).to_contain_text("Saved Daily Jams (Sat 28 Nov 2026) with 2 tracks")
            assert saved == [{"name": "Daily Jams (Sat 28 Nov 2026)", "paths": ["Singles/Artist - One.flac", "Singles/Artist - Three.flac"]}]
            # The list is fetched again, so the new copy shows up in it.
            expect(page.locator(".player-version")).to_have_count(0)
