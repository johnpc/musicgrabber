"""The lock-screen companion in Chromium: when the system stops it, the music follows.

Android pauses the silent companion element when the notification is swiped
away or a call takes the audio. The Web Audio mix would play on regardless,
without a session, until Android kills the tab. Here the page pauses and plays
the companion itself, standing in for the system.
"""
import io
import wave
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui

ORIGIN = "http://musicgrabber.test"
TRACKS = [{"path": "Fixtures/Hum.wav", "title": "Hum", "artist": "Test Pilots", "duration": 40, "codec": "wav"}]


@pytest.fixture
def companion_page():
    playwright_api = pytest.importorskip("playwright.sync_api")
    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(
                executable_path=executable, args=["--autoplay-policy=no-user-gesture-required"])) as browser:
            page = browser.new_page(viewport={"width": 375, "height": 800}, service_workers="block")
            audio = io.BytesIO()
            with wave.open(audio, "wb") as recording:
                recording.setparams((1, 2, 8_000, 0, "NONE", "not compressed"))
                recording.writeframes(bytes(40 * 8_000 * 2))

            def serve(route):
                url = urlsplit(route.request.url)
                if url.netloc != "musicgrabber.test":
                    return route.abort()
                if url.path == "/player2":
                    html = (ROOT / "static/player2.html").read_text(encoding="utf-8")
                    html = html.replace("__ROOT_PATH__", "").replace("__CACHE_BUST__", "test")
                    return route.fulfill(content_type="text/html", body=html)
                if url.path.startswith("/static/"):
                    path = ROOT / url.path.lstrip("/")
                    return route.fulfill(path=path) if path.is_file() else route.fulfill(status=404)
                if url.path == "/api/config":
                    return route.fulfill(json={"users_exist": False, "volume_mounted": True})
                if url.path == "/api/player/browse":
                    return route.fulfill(json={"index_ready": True, "folders": [], "tracks": TRACKS})
                if url.path == "/api/player/stream":
                    return route.fulfill(content_type="audio/wav", body=audio.getvalue())
                return route.fulfill(json={})

            page.route("**/*", serve)
            page.goto(f"{ORIGIN}/player2?media-session=companion")
            yield page, playwright_api.expect


def test_the_music_follows_the_companion_when_the_system_stops_it(companion_page):
    page, expect = companion_page
    play = page.locator("#nativePlay")
    companion = page.locator("#nativeMediaSessionCompanion")

    page.locator("#playerBrowseList .player-row-main", has_text="Hum").click()
    expect(play).to_have_accessible_name("Pause")
    page.wait_for_function("() => !document.querySelector('#nativeMediaSessionCompanion').paused")

    # The notification swiped away: the system pauses the companion, and the music stops too.
    companion.evaluate("element => element.pause()")
    expect(play).to_have_accessible_name("Play")

    # After a call the system starts it again by itself, and the music carries on.
    companion.evaluate("element => element.play()")
    expect(play).to_have_accessible_name("Pause")

    # Our own pause and play leave the companion in step without fighting it.
    play.click()
    expect(play).to_have_accessible_name("Play")
    page.wait_for_function("() => document.querySelector('#nativeMediaSessionCompanion').paused")
    page.wait_for_timeout(300)
    expect(play).to_have_accessible_name("Play")
    play.click()
    expect(play).to_have_accessible_name("Pause")
    page.wait_for_function("() => !document.querySelector('#nativeMediaSessionCompanion').paused")
