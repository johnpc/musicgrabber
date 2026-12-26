"""Native lyrics in Chromium, with generated audio and an isolated library."""
import io
import wave
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui

ORIGIN = "http://musicgrabber.test"
TRACKS = [
    {"path": f"Fixtures/{title}.wav", "title": title, "artist": "Test Pilots",
     "duration": 40, "codec": "wav"}
    for title in ("Timed", "Plain", "Missing")
]
TIMED = [{"time": second, "text": f"Lyric at {second}s"} for second in range(0, 40, 2)]
PLAIN = "First verse\n\nSecond verse <em>as written</em>"


@pytest.fixture
def lyrics_page():
    playwright_api = pytest.importorskip("playwright.sync_api")
    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(
                executable_path=executable, args=["--autoplay-policy=no-user-gesture-required"])) as browser:
            page = browser.new_page(viewport={"width": 375, "height": 800}, service_workers="block")
            requests = []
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
                if url.path == "/api/player/track/lyrics":
                    path = parse_qs(url.query)["path"][0]
                    requests.append(path)
                    lyrics = {
                        TRACKS[0]["path"]: {"source": "sidecar", "text": "", "lines": TIMED},
                        TRACKS[1]["path"]: {"source": "embedded", "text": PLAIN, "lines": []},
                        TRACKS[2]["path"]: None,
                    }
                    return route.fulfill(json={"lyrics": lyrics[path]})
                return route.fulfill(json={})

            page.route("**/*", serve)
            page.goto(f"{ORIGIN}/player2")
            yield page, playwright_api.expect, requests


def test_native_lyrics_follow_playback_and_allow_reading_ahead(lyrics_page):
    page, expect, requests = lyrics_page
    panel = page.locator("#nativeLyrics")
    transcript = page.locator("#nativeLyricsTranscript")
    toggle = page.locator("#nativeLyricsToggle")
    follow = page.locator("#nativeLyricsFollow")
    active = panel.locator('[aria-current="true"]')

    page.locator("#playerBrowseList .player-row-main", has_text="Timed").click()
    expect(page.locator("#nativePlay")).to_have_accessible_name("Pause")
    page.locator("#nativePlay").click()
    expect(panel).to_be_hidden()
    assert requests == []

    toggle.click()
    expect(active).to_have_text("Lyric at 0s")
    assert requests == [TRACKS[0]["path"]]
    expect(page.locator("#nativeTitle")).to_have_text("Timed")
    expect(page.locator("#nativePlay")).to_have_accessible_name("Play")
    for width in (1280, 375):
        page.set_viewport_size({"width": width, "height": 800})
        assert panel.evaluate("""panel => {
            const display = panel.parentElement.getBoundingClientRect();
            const lyrics = panel.getBoundingClientRect();
            const track = document.querySelector('#nativeNow').getBoundingClientRect();
            const transport = document.querySelector('.np-transport').getBoundingClientRect();
            return lyrics.top >= track.bottom && lyrics.bottom <= display.bottom &&
                display.bottom <= transport.top && document.documentElement.scrollWidth <= innerWidth;
        }"""), f"Lyrics or transport are clipped at {width}px"

    transcript.evaluate("box => { box.scrollTop = box.scrollHeight; }")
    expect(follow).to_be_visible()
    read_ahead_position = transcript.evaluate("box => box.scrollTop")

    # Seek through the real transport whilst looking ahead. The active lyric
    # moves but the reader's scroll position stays put until they ask to follow.
    page.locator("#nativeSeek").evaluate("""seek => {
        seek.value = 250;
        seek.dispatchEvent(new Event('change', { bubbles: true }));
    }""")
    expect(active).to_have_text("Lyric at 10s")
    assert transcript.evaluate("box => box.scrollTop") == read_ahead_position
    follow.click()
    expect(follow).to_be_hidden()
    expect(active).to_be_in_viewport()

    panel.get_by_role("button", name="Lyric at 12s").click()
    expect(page.locator("#nativeElapsed")).to_have_text("0:12")
    expect(active).to_have_text("Lyric at 12s")

    # The view follows the queue and displays literal text from embedded tags.
    page.locator("#nativeNext").click()
    expect(transcript).to_have_text(PLAIN)
    expect(transcript.locator("em")).to_have_count(0)
    expect(follow).to_be_hidden()
    page.locator("#nativeNext").click()
    expect(page.locator("#nativeLyricsStatus")).to_have_text("No lyrics for this track")
    assert requests == [track["path"] for track in TRACKS]

    page.locator("#playerVisualiserToggle").click()
    expect(panel).to_be_hidden()


def test_a_slow_lyrics_response_cannot_replace_the_next_tracks_lyrics(lyrics_page):
    page, expect, _requests = lyrics_page
    first_path = TRACKS[0]["path"]
    pending = []

    # Simulate the response still arriving even though the view has moved on.
    page.evaluate("""() => {
        const fetch = window.fetch.bind(window);
        window.fetch = async (url, options) => {
            if (!String(url).includes('/api/player/track/lyrics?') || !String(url).includes('Timed.wav')) {
                return fetch(url, options);
            }
            const response = await fetch(url, { ...options, signal: undefined });
            const json = response.json.bind(response);
            response.json = async () => {
                const data = await json();
                requestAnimationFrame(() => { window.oldLyricsReceived = true; });
                return data;
            };
            return response;
        };
    }""")

    def hold_first(route):
        if parse_qs(urlsplit(route.request.url).query)["path"][0] == first_path:
            pending.append(route)
        else:
            route.fallback()

    page.route("**/api/player/track/lyrics?*", hold_first)
    page.locator("#playerBrowseList .player-row-main", has_text="Timed").click()
    expect(page.locator("#nativeTitle")).to_have_text("Timed")
    with page.expect_request(lambda req: "/api/player/track/lyrics?" in req.url):
        page.locator("#nativeLyricsToggle").click()
    expect(page.locator("#nativeLyricsStatus")).to_contain_text("Loading")

    page.locator("#nativeNext").click()
    transcript = page.locator("#nativeLyricsTranscript")
    expect(transcript).to_have_text(PLAIN)
    pending.pop().fulfill(json={
        "lyrics": {"source": "sidecar", "text": "Stale lyric",
                   "lines": [{"time": 0, "text": "Stale lyric"}]}
    })
    page.wait_for_function("window.oldLyricsReceived")
    expect(transcript).to_have_text(PLAIN)
