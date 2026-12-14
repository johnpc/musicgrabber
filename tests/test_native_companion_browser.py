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
# Two short songs, and a browser that cannot decode them ahead: both stream, as
# a big FLAC does on a phone when it cannot arrive within the quick start.
STREAMED = [{"path": f"Fixtures/Short {n}.wav", "title": f"Short {n}", "artist": "Test Pilots", "duration": 3, "codec": "wav"}
            for n in (1, 2)]
NO_DECODING = "BaseAudioContext.prototype.decodeAudioData = () => Promise.reject(new DOMException('No', 'EncodingError'));"


@pytest.fixture
def companion_page(request):
    tracks, seconds, init_script, *options = getattr(request, "param", (TRACKS, 40, None))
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
                recording.writeframes(bytes(seconds * 8_000 * 2))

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
                    return route.fulfill(json={"index_ready": True, "folders": [], "tracks": tracks})
                if url.path == "/api/player/stream":
                    data = audio.getvalue()
                    requested = route.request.headers.get("range")
                    if requested:
                        start = int(requested.removeprefix("bytes=").split("-")[0])
                        headers = {"Accept-Ranges": "bytes", "Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}"}
                        return route.fulfill(status=206, headers=headers, content_type="audio/wav", body=data[start:])
                    return route.fulfill(content_type="audio/wav", body=data)
                return route.fulfill(json={})

            page.route("**/*", serve)
            if init_script:
                page.add_init_script(init_script)
            query = options[0] if options else "?media-session=companion"
            page.goto(f"{ORIGIN}/player2{query}")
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


@pytest.mark.parametrize("companion_page", [(STREAMED, 3, NO_DECODING)], indirect=True)
def test_a_streamed_track_ending_leaves_the_companion_playing(companion_page):
    """A track ending is not a pause. Pausing the companion between songs told a
    locked Android the music had stopped, and restarting it from a hidden page
    could fail, leaving the music playing on with no session."""
    page, expect = companion_page
    page.locator("#nativeMediaSessionCompanion").evaluate(
        "element => { window.companionEvents = []; for (const type of ['play', 'pause']) element.addEventListener(type, () => companionEvents.push(type)); }")

    page.locator("#playerBrowseList .player-row-main", has_text="Short 1").click()
    expect(page.locator("#nativeGapless")).to_have_text("STREAMING")
    expect(page.locator("#nativeStatus")).to_have_text("QUEUE FINISHED", timeout=15_000)

    # One play for the whole queue, and one pause when it runs out.
    assert page.evaluate("companionEvents") == ["play", "pause"]


ANDROID = """
Object.defineProperty(navigator, 'userAgent', { value: 'Android' });
window.states = [];
const state = Object.getOwnPropertyDescriptor(MediaSession.prototype, 'playbackState');
Object.defineProperty(navigator.mediaSession, 'playbackState', {
    get() { return state.get.call(this); },
    set(value) { states.push(value); state.set.call(this, value); }
});
"""


@pytest.mark.parametrize("companion_page", [(STREAMED, 6, ANDROID, "")], indirect=True)
def test_android_keeps_the_real_song_and_session_together(companion_page):
    page, expect = companion_page
    page.locator("#playerBrowseList .player-row-main", has_text="Short 1").click()
    media = page.locator("#nativeAudio")
    expect(page.locator("#nativePlay")).to_have_accessible_name("Pause")
    assert media.evaluate("el => !el.paused && el.currentSrc.includes('/api/player/stream')")
    assert page.evaluate("navigator.mediaSession.metadata.title") == "Short 1"
    page.evaluate("states.length = 0")
    page.wait_for_function("""() => navigator.mediaSession.metadata.title === 'Short 2'
        && document.querySelector('#nativeAudio').currentTime > 0.1""", timeout=12_000)
    assert page.evaluate("navigator.mediaSession.metadata.artist") == "Test Pilots"
    assert page.evaluate("navigator.mediaSession.playbackState") == "playing"
    assert "paused" not in page.evaluate("states")
    assert page.locator("#nativeMediaSessionCompanion").evaluate("el => el.paused")
    media.evaluate("el => el.pause()")
    expect(page.locator("#nativePlay")).to_have_accessible_name("Play")
    assert page.evaluate("navigator.mediaSession.playbackState") == "paused"
    page.locator("#nativePlay").click()
    expect(page.locator("#nativeStatus")).to_have_text("QUEUE FINISHED", timeout=10_000)
    assert page.evaluate("navigator.mediaSession.playbackState") == "paused"


@pytest.mark.parametrize("companion_page", [(TRACKS, 40, ANDROID, "")], indirect=True)
def test_android_padlock_switches_from_gapless_without_losing_the_place(companion_page):
    page, expect = companion_page
    lock = page.locator("#nativeLockScreen")
    lock.click()
    page.locator("#playerBrowseList .player-row-main", has_text="Hum").click()
    expect(page.locator("#nativeGapless")).to_have_text("GAPLESS")
    page.wait_for_function("navigator.mediaSession.playbackState === 'playing'")
    page.wait_for_function("document.querySelector('#nativeElapsed').textContent === '0:01'")
    lock.click()
    expect(page.locator("#nativeGapless")).to_have_text("STREAMING")
    expect(page.locator("#nativeStatus")).to_have_text("NOW PLAYING")
    paused, position = page.locator("#nativeAudio").evaluate("el => [el.paused, el.currentTime]")
    assert not paused
    assert position >= 1


WAKE_LOCK = ANDROID + """
window.locks = [];
window.denyWake = false;
Object.defineProperty(navigator, 'wakeLock', { value: {
    async request(type) {
        if (type !== 'screen' || denyWake) throw new DOMException('Denied', 'NotAllowedError');
        const lock = new EventTarget();
        lock.release = async () => {
            lock.released = true;
            lock.dispatchEvent(new Event('release'));
        };
        locks.push(lock);
        return lock;
    }
}});
window.setHidden = hidden => {
    Object.defineProperty(document, 'hidden', { value: hidden, configurable: true });
    document.dispatchEvent(new Event('visibilitychange'));
};
"""


@pytest.mark.parametrize("companion_page", [(TRACKS, 40, WAKE_LOCK, "")], indirect=True)
def test_always_on_is_optional_and_follows_visible_playback(companion_page):
    page, expect = companion_page
    mode = page.locator("#nativeLockScreen")
    play = page.locator("#nativePlay")
    expect(mode).to_have_text("Lock")
    mode.click()
    expect(mode).to_have_text("Unlock")
    mode.click()
    expect(mode).to_have_text("Always On")
    page.reload()
    expect(mode).to_have_text("Always On")
    assert page.evaluate("locks.length") == 0
    page.locator("#playerBrowseList .player-row-main", has_text="Hum").click()
    expect(page.locator("#nativeGapless")).to_have_text("GAPLESS")
    page.wait_for_function("locks.length === 1")
    page.locator("#nativeLyricsToggle").click()
    assert page.evaluate("!locks[0].released")
    play.click()
    page.wait_for_function("locks[0].released")
    play.click()
    page.wait_for_function("locks.length === 2")
    page.evaluate("setHidden(true)")
    assert page.evaluate("locks[1].released")
    page.evaluate("setHidden(false)")
    page.wait_for_function("locks.length === 3")
    mode.click()
    expect(mode).to_have_text("Lock")
    assert page.evaluate("locks[2].released")
    expect(play).to_have_accessible_name("Pause")


@pytest.mark.parametrize("companion_page", [(TRACKS, 40, WAKE_LOCK, "")], indirect=True)
def test_always_on_reports_denial_and_system_release_without_stopping_music(companion_page):
    page, expect = companion_page
    mode = page.locator("#nativeLockScreen")
    mode.click()
    mode.click()
    page.evaluate("denyWake = true")
    page.locator("#playerBrowseList .player-row-main", has_text="Hum").click()
    expect(mode).to_have_text("Always On unavailable")
    expect(page.locator("#nativePlay")).to_have_accessible_name("Pause")
    page.evaluate("denyWake = false")
    page.evaluate("setHidden(true); setHidden(false)")
    page.wait_for_function("locks.length === 1")
    expect(mode).to_have_text("Always On")
    page.evaluate("locks[0].release()")
    expect(mode).to_have_text("Always On unavailable")
    expect(page.locator("#nativePlay")).to_have_accessible_name("Pause")
