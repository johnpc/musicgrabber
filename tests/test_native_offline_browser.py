"""The Native player in Chromium: install its service worker, save a track, lose
the signal, and play the saved track anyway.

A service worker only registers in a secure context, and a Playwright route on
a made-up origin is not one, so this serves the real app on 127.0.0.1 (which
browsers treat as secure) through a small stdlib HTTP server that hands each
request to FastAPI's in-process client. No uvicorn, no container, no network.

The library is one generated WAV, so the browser can decode it with no
converting, and offline quality is set to Original so saving needs no ffmpeg.
"""

import json
import math
import os
import re
import shutil
import sqlite3
import struct
import sys
import threading
import wave
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from playwright.sync_api import expect, sync_playwright
except ModuleNotFoundError as exc:
    if exc.name != "playwright":
        raise
    pytest.skip("Playwright is missing. Run tests/run_tests.sh to install it.", allow_module_level=True)

from core import middleware
from core import utils as core_utils
from library import library_index
from routes import player

pytestmark = pytest.mark.ui

TONE = "Tone.wav"


def _write_tone(path: Path, seconds: float = 10.0, rate: int = 22050):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(b"".join(
            struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / rate))) for i in range(int(seconds * rate))))


class Probe:
    def __call__(self, path):
        return {
            "artist": "Test Pilots", "title": "Tone", "album": "Calibration", "codec": "wav",
            "bitrate_kbps": 352, "duration": 10.0, "source": None, "source_quality": None,
            "source_codec": None, "source_bitrate_kbps": 0, "file_id": "fid-tone",
        }


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    monkeypatch.setattr(library_index, "library_problem", lambda: None)
    library_index.reset_for_tests()
    root = tmp_path / "music"
    root.mkdir()
    _write_tone(root / TONE)
    shutil.copyfile(Path(__file__).resolve().parents[1] / "static/icons/pwa-192.png", root / "cover.png")
    summary = library_index.reconcile(root, probe=Probe())
    assert not summary.get("error"), summary
    music_dir = lambda key, default="", user_id=None: str(root) if key == "music_dir" else default
    monkeypatch.setattr(player, "get_setting", music_dir)
    monkeypatch.setattr(core_utils, "get_setting", music_dir)
    yield root
    library_index.reset_for_tests()


@pytest.fixture
def origin(library, monkeypatch, tmp_path):
    """The app at http://127.0.0.1:<port>, in single-user mode."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import app
    from routes import basic

    monkeypatch.setattr(middleware, "_check_users_exist", lambda: False)
    monkeypatch.setattr(middleware, "get_setting", lambda key, default="": default)
    monkeypatch.setattr(middleware, "_check_rate_limit", lambda ip: (True, 1))
    db = tmp_path / "config.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE users (id TEXT)")
    monkeypatch.setattr(basic, "db_conn", lambda: closing(sqlite3.connect(db)))

    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    client = TestClient(app.app, base_url=base, follow_redirects=False, raise_server_exceptions=False)
    lock = threading.Lock()
    skip = {"content-length", "transfer-encoding", "connection", "content-encoding"}

    class Bridge(BaseHTTPRequestHandler):
        def forward(self):
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length) if length else None
            headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length", "connection")}
            with lock:
                client.cookies.clear()
                response = client.request(self.command, self.path, headers=headers, content=body)
            self.send_response(response.status_code)
            for key, value in response.headers.multi_items():
                if key.lower() not in skip:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(response.content)

        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = forward

        def log_message(self, *args):
            pass

    server.RequestHandlerClass = Bridge
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield base
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def browser():
    with sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        chromium = playwright.chromium.launch(executable_path=executable, args=["--autoplay-policy=no-user-gesture-required"])
        try:
            yield chromium
        finally:
            chromium.close()


@pytest.mark.parametrize("android", [False, True])
def test_a_saved_track_plays_with_the_signal_gone(origin, browser, android):
    context = browser.new_context(viewport={"width": 1280, "height": 900}, service_workers="allow")
    if android:
        context.add_init_script("Object.defineProperty(navigator, 'userAgent', { value: 'Android' })")
    # Original, so saving a WAV is a straight copy and needs no ffmpeg on the test machine.
    context.add_init_script("localStorage.setItem('mg_player_offline_quality', 'original')")
    page = context.new_page()
    problems = []
    page.on("pageerror", lambda error: problems.append(f"uncaught: {error}"))
    page.on("console", lambda message: problems.append(f"CSP: {message.text}")
            if message.type == "error" and "Content Security Policy" in message.text else None)
    try:
        page.goto(f"{origin}/player2")
        # The first activation claims the page as soon as its shell is cached.
        assert page.evaluate("""() => Promise.race([
            navigator.serviceWorker.controller || new Promise(resolve =>
                navigator.serviceWorker.addEventListener('controllerchange', () => resolve(true), { once: true })),
            new Promise(resolve => setTimeout(() => resolve(false), 10000)),
        ]).then(Boolean)""")
        page.reload()

        row = page.locator("#playerBrowseList .player-row", has_text="Tone")
        expect(row).to_have_count(1)
        row.locator(".np-save-btn").click()
        expect(page.locator("#playerBrowseList .player-row.is-saved")).to_have_count(1)

        # Wi-Fi can still be up when the server cannot be reached.
        page.route("**/api/config", lambda route: route.fulfill(status=503))
        page.reload()
        expect(page.locator("#nativeOffline")).to_be_visible()
        assert page.evaluate("navigator.onLine")
        expect(page.locator('#playerModePills .pill.active[data-value="saved"]')).to_have_count(1)
        page.unroute("**/api/config")

        page.set_viewport_size({"width": 375, "height": 800})
        context.set_offline(True)
        page.reload()
        expect(page.locator("#nativeOffline")).to_be_visible()
        assert page.evaluate("document.querySelector('.player-bar').scrollWidth <= innerWidth")
        expect(page.locator('#playerModePills .pill.active[data-value="saved"]')).to_have_count(1)
        saved = page.locator("#playerSavedList .player-row")
        expect(saved).to_have_count(1)
        saved.locator(".player-row-main").click()
        expect(page.locator("#nativeFormat")).to_contain_text("SAVED")
        expect(page.locator("#nativeStatus")).to_have_text("NOW PLAYING")
        if android:
            expect(page.locator("#nativeAudio")).to_have_attribute("src", re.compile(r"^blob:"))
            assert page.evaluate("navigator.mediaSession.playbackState") == "playing"
        expect(page.locator("#nativeArt")).to_be_visible()
        expect(page.locator("#nativeArt")).to_have_attribute("src", re.compile(r"^blob:"))
        assert page.evaluate("caches.match('/api/player/art?path=Tone.wav').then(response => !response)")
    except Exception as error:
        error.add_note(f"Browser errors: {problems!r}\nLast toast: {page.locator('#playerToast').text_content()!r}")
        raise
    finally:
        context.close()
    assert not problems, "The page misbehaved:\n" + "\n".join(problems)


def test_the_queue_saves_on_this_device_from_its_header_or_a_row(origin, browser):
    """Up next's Save to device takes the whole queue; the row menu takes one track."""
    problems = []
    for use_row in (False, True):
        # A fresh context each time: its own IndexedDB, so nothing is saved yet.
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        context.add_init_script("localStorage.setItem('mg_player_offline_quality', 'original')")
        page = context.new_page()
        page.on("pageerror", lambda error: problems.append(f"uncaught: {error}"))
        header = page.locator("#nativeQueueDevice")
        queued = page.locator("#nativeQueue .np-queue-row")
        try:
            page.goto(f"{origin}/player2")
            expect(page.locator("#nativeQueueSave")).to_have_accessible_name("Save the queue as a playlist")
            expect(header).to_be_visible()
            expect(header).to_be_disabled()  # Nothing queued, nothing to save.
            page.locator("#playerBrowseList .player-row", has_text="Tone").get_by_role("button", name="Add Tone to the playback queue").click()
            expect(queued).to_have_count(1)
            expect(header).to_be_enabled()
            for width in (768, 900, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                queue_head = page.locator("#nativeQueuePanel .np-panel-head")
                assert queue_head.evaluate("""head => {
                    const heading = head.querySelector('h2').getBoundingClientRect();
                    const actions = head.querySelector('.np-queue-actions').getBoundingClientRect();
                    return heading.right <= actions.left && actions.right <= head.getBoundingClientRect().right;
                }"""), f"Queue header controls overlap or clip at {width}px"
            if use_row:
                queued.first.get_by_role("button", name="Track actions for Tone").click()
                page.locator("#nativeTrackMenu").get_by_role("button", name="Save to device").click()
            else:
                header.click()
            expect(page.locator("#nativeQueue .np-queue-row.is-saved")).to_have_count(1)
            queued.first.get_by_role("button", name="Track actions for Tone").click()
            expect(page.locator("#nativeTrackMenu").get_by_role("button", name="Save to device")).to_have_count(0)
            expect(header).to_be_disabled()
            expect(header).to_have_attribute("title", "Everything in the queue is saved on this device")
            expect(page.locator("#playerBrowseList .player-row.is-saved")).to_have_count(1)
            expect(page.locator("#nativeQueueRoomDialog")).not_to_be_visible()  # Ten seconds of tone fits.
        except Exception as error:
            error.add_note(f"Browser errors: {problems!r}\nLast toast: {page.locator('#playerToast').text_content()!r}")
            raise
        finally:
            context.close()
    assert not problems, "The page misbehaved:\n" + "\n".join(problems)


def test_a_saved_copy_whose_file_changed_or_left_is_offered_an_update_or_removal(library, origin, browser):
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    context.add_init_script("localStorage.setItem('mg_player_offline_quality', 'original')")
    page = context.new_page()
    problems = []
    page.on("pageerror", lambda error: problems.append(f"uncaught: {error}"))
    saved_pill = '#playerModePills .pill[data-value="saved"]'
    check_url = "**/api/player/saved-check"
    banner = page.locator("#playerSavedUpdates")
    rows = page.locator("#playerSavedList .player-row")
    duration = page.locator("#nativeDuration")
    try:
        page.goto(f"{origin}/player2")
        page.locator("#playerBrowseList .player-row", has_text="Tone").locator(".np-save-btn").click()
        expect(page.locator("#playerBrowseList .player-row.is-saved")).to_have_count(1)

        # Nothing has changed yet, so the check finds nothing to say.
        with page.expect_response(check_url) as first_check:
            page.locator(saved_pill).click()
        assert first_check.value.json()["index_ready"]
        expect(rows).to_have_count(1)
        expect(banner).to_be_hidden()
        rows.first.locator(".player-row-main").click()
        expect(duration).to_have_text("0:10")

        # Retagged in place: same path, new bytes and mtime.
        context.set_offline(True)
        expect(page.locator("#nativeOffline")).to_be_visible()
        tone = library / TONE
        _write_tone(tone, seconds=12.0)
        stat = tone.stat()
        os.utime(tone, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        assert not library_index.reconcile(library, probe=Probe()).get("error")
        # Reconnecting while Saved is open checks again, even within the throttle.
        context.set_offline(False)
        expect(page.locator("#playerSavedChanged")).to_be_visible()
        expect(page.locator("#playerSavedChangedText")).to_contain_text("1 saved track has changed")
        expect(page.locator("#playerSavedGone")).to_be_hidden()
        expect(rows.first).to_contain_text("Changed in the library")
        page.locator("#playerSavedUpdate").click()
        expect(banner).to_be_hidden()
        expect(rows).to_have_count(1)
        expect(rows.first).not_to_contain_text("Changed in the library")
        expect(duration).to_have_text("0:10")
        rows.first.locator(".player-row-main").click()
        expect(duration).to_have_text("0:12")

        # Upgraded to a new path: the old copy is an orphan, kept until removed.
        tone.rename(library / "Tone (upgraded).wav")
        assert not library_index.reconcile(library, probe=Probe()).get("error")
        page.reload()
        page.locator(saved_pill).click()
        expect(page.locator("#playerSavedGone")).to_be_visible()
        expect(page.locator("#playerSavedGoneText")).to_contain_text("1 saved track is no longer in your library")
        expect(page.locator("#playerSavedChanged")).to_be_hidden()
        expect(rows.first).to_contain_text("No longer in the library")
        remove = page.locator("#playerSavedRemoveGone")
        remove.click()
        expect(remove).to_have_text("Really remove them?")
        expect(rows).to_have_count(1)

        # Connection loss clears the old verdict and its removal confirmation.
        context.set_offline(True)
        expect(banner).to_be_hidden()
        page.route(check_url, lambda route: route.fulfill(status=503))
        with page.expect_response(check_url) as failed_check:
            context.set_offline(False)
        assert failed_check.value.status == 503
        expect(banner).to_be_hidden()
        expect(rows).to_have_count(1)
        context.set_offline(True)
        expect(page.locator("#nativeOffline")).to_be_visible()
        page.unroute(check_url)
        context.set_offline(False)
        expect(remove).to_have_text("Remove those")
        remove.click()
        expect(remove).to_have_text("Really remove them?")
        expect(rows).to_have_count(1)
        remove.click()
        expect(rows).to_have_count(0)
        expect(banner).to_be_hidden()
    except Exception as error:
        error.add_note(f"Browser errors: {problems!r}\nLast toast: {page.locator('#playerToast').text_content()!r}")
        raise
    finally:
        context.close()
    assert not problems, "The page misbehaved:\n" + "\n".join(problems)


def test_compact_playback_controls_fit_and_follow_the_two_rows(origin, browser):
    context = browser.new_context(viewport={"width": 320, "height": 700}, is_mobile=True, has_touch=True)
    try:
        page = context.new_page()
        page.goto(f"{origin}/player2")
        speaker = page.locator("#nativeMute")
        slider = page.locator("#nativeVolume")
        readout = page.locator("#nativeVolumeValue")
        mute = page.locator("#nativeMutePop")
        save = page.locator("#nativeSaveTrack")
        expect(speaker).to_have_attribute("aria-expanded", "false")
        expect(save).to_be_visible()
        expect(slider).to_be_hidden()

        # Check the actual layout both with the Save button and without it.
        for width in (320, 390, 768, 900):
            page.set_viewport_size({"width": width, "height": 700})
            for show_save in (True, False):
                save.evaluate("(button, show) => { button.hidden = !show; }", show_save)
                upper = [page.locator(f"#native{button}").bounding_box() for button in ("Previous", "Play", "Next")]
                lower = [page.locator(f"#native{button}").bounding_box()
                         for button in ("Shuffle", "Repeat", "AddToPlaylist", "SaveTrack", "Mute")
                         if button != "SaveTrack" or show_save]
                assert max(box["y"] + box["height"] for box in upper) < min(box["y"] for box in lower)
                assert all(box["width"] >= 44 and box["height"] >= 44 for box in upper + lower)
                assert all(left["x"] + left["width"] < right["x"] for left, right in zip(lower, lower[1:]))
                assert 0 <= lower[0]["x"] and lower[-1]["x"] + lower[-1]["width"] <= width

        page.set_viewport_size({"width": 390, "height": 700})
        page.locator("#nativePrevious").focus()
        for button in ("Play", "Next", "Shuffle", "Repeat", "Mute"):
            page.keyboard.press("Tab")
            expect(page.locator(f"#native{button}")).to_be_focused()
        page.keyboard.press("Enter")
        expect(speaker).to_have_attribute("aria-expanded", "true")
        expect(readout).to_have_text("80")
        page.keyboard.press("Tab")
        expect(slider).to_be_focused()
        page.keyboard.press("Escape")
        expect(slider).to_be_hidden()
        expect(speaker).to_be_focused()

        # The speaker can be just below the sticky header when the page is scrolled.
        speaker.evaluate("""button => {
            const header = document.querySelector('.player-bar');
            window.scrollBy(0, button.getBoundingClientRect().top - header.getBoundingClientRect().bottom - 8);
        }""")
        speaker.tap()
        box = slider.bounding_box()
        header = page.locator(".player-bar").bounding_box()
        assert readout.bounding_box()["y"] >= header["y"] + header["height"]
        assert box["height"] > box["width"]
        assert box["y"] + box["height"] < speaker.bounding_box()["y"]
        x = box["x"] + box["width"] / 2
        page.touchscreen.tap(x, box["y"] + box["height"] * .75)
        quieter = int(slider.input_value())
        page.touchscreen.tap(x, box["y"] + box["height"] * .25)
        louder = int(slider.input_value())
        assert 0 < quieter < louder < 100
        expect(readout).to_have_text(str(louder))

        touch = context.new_cdp_session(page)
        scroll = page.evaluate("scrollY")
        touch.send("Input.dispatchTouchEvent", {
            "type": "touchStart", "touchPoints": [{"x": x, "y": box["y"] + box["height"] * .25}],
        })
        touch.send("Input.dispatchTouchEvent", {
            "type": "touchMove", "touchPoints": [{"x": x, "y": box["y"] + box["height"] * .75}],
        })
        touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        assert page.evaluate("scrollY") == scroll
        dragged = int(slider.input_value())
        assert dragged < louder

        mute.tap()
        expect(mute).to_have_attribute("aria-label", "Unmute")
        expect(readout).to_have_text("0")
        mute.tap()
        expect(readout).to_have_text(str(dragged))
        page.locator("#nativeShuffle").tap()
        expect(slider).to_be_hidden()

        # At tablet widths the player panel is the scrolling container.
        page.set_viewport_size({"width": 768, "height": 450})
        main = page.locator("#nativeMain")
        main.evaluate("panel => { panel.scrollTop = panel.scrollHeight; }")
        speaker.tap()
        assert readout.bounding_box()["y"] >= main.bounding_box()["y"]

        page.set_viewport_size({"width": 1024, "height": 768})
        expect(speaker).to_have_attribute("aria-label", "Mute")
        expect(mute).to_be_hidden()
        expect(slider).to_be_visible()
        assert page.locator("#nativeShuffle").bounding_box()["x"] < page.locator("#nativePlay").bounding_box()["x"]
        box = slider.bounding_box()
        assert box["width"] > box["height"]
        speaker.tap()
        expect(speaker).to_have_attribute("aria-label", "Unmute")
        expect(readout).to_have_text("0")
    finally:
        context.close()


def test_a_similar_mix_keeps_the_seed_playing_and_resumes_pending_arrivals(origin, browser):
    context = browser.new_context(viewport={"width": 390, "height": 844}, service_workers="block")
    page = context.new_page()
    problems = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    seed = {"path": TONE, "title": "Tone", "artist": "Test Pilots", "duration": 10, "codec": "wav"}
    first = {"path": "Harmony.wav", "title": "Harmony", "reasons": ["Shares dream pop"]}
    next_track = {"path": "Refrain.wav", "title": "Refrain"}
    requests = []

    def mix_route(route):
        if route.request.method == "POST":
            requests.append(route.request.post_data_json)
            route.fulfill(json={"id": "mix-1", "tracks": [seed, first], "status": "pending"})
        else:
            route.fulfill(json={"id": "mix-1", "tracks": [seed, first, next_track, next_track], "status": "settled"})

    page.route("**/api/player/similar-mixes*", mix_route)
    page.route("**/api/player/similar-mixes/*", mix_route)
    try:
        page.goto(f"{origin}/player2")
        row = page.locator("#playerBrowseList .player-row", has_text="Tone")
        row.locator(".player-row-main").click()
        expect(page.locator("#nativeStatus")).to_have_text("NOW PLAYING")
        # A reset of the playing track would drop back to the beginning.
        seek = page.locator("#nativeSeek")
        seek.evaluate("(slider) => { slider.value = 200; slider.dispatchEvent(new Event('change')); }")
        expect(page.locator("#nativeElapsed")).to_have_text("0:02")
        row.get_by_role("button", name="Track actions for Tone").click()
        page.get_by_role("button", name="Songs like this one").click()
        expect(page.locator("#nativeQueue")).to_contain_text("Shares dream pop")
        expect(page.locator("#nativeSimilarMixStatus")).to_be_visible()
        expect(page.locator("#nativeSimilarMixTitle")).to_have_text("Songs like Test Pilots – Tone")
        assert int(seek.input_value()) >= 200
        expect(page.locator("#nativeStatus")).to_have_text("NOW PLAYING")
        assert len(requests) == 1
        assert requests[0]["seed_path"] == TONE
        assert re.fullmatch(r"[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}", requests[0]["request_id"])

        page.reload()
        expect(page.locator("#nativeQueue .player-row-title")).to_have_text(["Tone", "Harmony", "Refrain"], timeout=8000)
        expect(page.locator("#nativeSimilarMixStatus")).to_be_hidden()
        expect(page.locator("#nativeSimilarMixTitle")).to_have_text("Songs like Test Pilots – Tone")
        expect(page.locator("#nativeStatus")).to_have_text("PRESS PLAY TO CARRY ON")
        expect(page.locator("#nativeQueue .np-mix-reason")).to_have_text("Shares dream pop")

        page.locator("#nativeTrackActions").click()
        expect(page.get_by_role("button", name="More like this")).to_be_visible()
        context.set_offline(True)
        expect(page.locator("#nativeTrackActions")).to_be_hidden()
        expect(page.locator("#nativeTrackMenu")).to_be_hidden()
    finally:
        context.close()
    assert not problems


def test_desktop_queue_resizes_without_stealing_the_title_or_play_centre(origin, browser):
    context = browser.new_context(viewport={"width": 1280, "height": 900}, service_workers="block")
    seed = {"path": TONE, "title": "A track with a long title that has to wrap in the mix heading", "artist": "Test Pilots"}
    reason = "Shares the same dream pop sound, quiet arrangement, slower tempo, and dark mood"
    pick = {"path": TONE, "title": "Second Tone", "artist": "Test Pilots", "reasons": [reason]}
    stored = {"tracks": [seed, pick], "mix": {"id": "restored", "status": "settled", "seen": [TONE]}}
    context.add_init_script("""
        if (!localStorage.getItem('mg_native_player_default_queue')) {
            localStorage.setItem('mg_native_player_default_queue', JSON.stringify(%s));
        }
    """ % json.dumps(stored))
    page = context.new_page()

    def assert_centred():
        button = page.locator("#nativePlay").bounding_box()
        bar = page.locator(".np-control-row").bounding_box()
        assert abs((button["x"] + button["width"] / 2) - (bar["x"] + bar["width"] / 2)) < 1

    try:
        page.goto(f"{origin}/player2")
        divider = page.get_by_role("separator", name="Resize player and queue")
        queue = page.locator("#nativeQueuePanel")
        expect(divider).to_be_visible()
        expect(page.locator("#nativeSimilarMixTitle")).to_have_text(f"Songs like Test Pilots – {seed['title']}")
        assert_centred()

        start = divider.bounding_box()
        start_width = queue.bounding_box()["width"]
        page.mouse.move(start["x"] + start["width"] / 2, start["y"] + start["height"] / 2)
        page.mouse.down()
        page.mouse.move(start["x"] - 88, start["y"] + start["height"] / 2, steps=5)
        page.mouse.up()
        assert queue.bounding_box()["width"] > start_width + 70
        assert_centred()
        divider.press("Home")
        narrow_width = queue.bounding_box()["width"]
        assert narrow_width < start_width
        assert_centred()

        page.reload()
        expect(divider).to_be_visible()
        assert abs(queue.bounding_box()["width"] - narrow_width) < 1
        title = page.locator('#nativeQueue button[title="Play Second Tone"]')
        before = title.bounding_box()
        title.hover()
        assert title.bounding_box() == before
        expect(page.locator("#nativeQueue .np-mix-reason")).to_have_text(reason)
        assert page.locator("#nativeQueue .np-mix-reason").evaluate("el => el.scrollWidth <= el.clientWidth")
        title.click()
        expect(page.locator("#nativeTitle")).to_have_text("Second Tone")

        page.get_by_role("button", name="Track actions for Second Tone").click()
        page.get_by_role("button", name="Move up").click()
        expect(page.locator("#nativeQueue .player-row-title").first).to_have_text("Second Tone")
        page.get_by_role("button", name="Track actions for Second Tone").click()
        page.get_by_role("button", name="Remove from queue").click()
        expect(page.locator("#nativeQueue .player-row-title")).to_have_text([seed["title"]])
        assert_centred()

        page.get_by_role("button", name="Move the queue under the player").click()
        expect(divider).to_be_hidden()
        assert_centred()
        page.set_viewport_size({"width": 390, "height": 844})
        expect(divider).to_be_hidden()
        assert_centred()
    finally:
        context.close()


def test_fix_this_track_compares_both_copies_before_explicit_replacement(library, origin, browser):
    context = browser.new_context(viewport={"width": 1280, "height": 900}, service_workers="block")
    page = context.new_page()
    requests = []
    wav = (library / TONE).read_bytes()

    def repair_route(route):
        request = route.request
        path = request.url.partition("/api/player/track-repairs")[2]
        requests.append((request.method, path))
        if not path:
            route.fulfill(json={"id": "repair", "candidates": [{"index": 0, "title": "Tone alternate", "source": "fixture"}]})
        elif request.method == "DELETE":
            route.fulfill(json={"status": "discarded"})
        elif path.endswith("/stage"):
            route.fulfill(status=202, json={"status": "staging"})
        elif path.endswith("/apply"):
            route.fulfill(json={"path": TONE})
        elif "/clip/" in path:
            route.fulfill(content_type="audio/wav", body=wav)
        else:
            route.fulfill(json={"status": "ready", "duration": 10, "clip_seconds": 20,
                               "playlists": [{"path": "Mixes/Night.m3u", "entries": 1}]})

    page.route(re.compile(r"/api/player/track-repairs(?:[/?]|$)"), repair_route)
    try:
        page.goto(f"{origin}/player2")
        page.locator("#playerBrowseList .player-row", has_text="Tone").locator(".player-row-main").click()
        expect(page.locator("#nativeStatus")).to_have_text("NOW PLAYING")
        page.locator("#nativeTrackActions").click()
        page.get_by_role("button", name="Fix this track").click()
        dialog = page.get_by_role("dialog", name="Fix this track")
        dialog.get_by_role("button", name="Find copies").click()
        expect(dialog.locator("#nativeRepairChoice option")).to_contain_text("Tone alternate")
        dialog.get_by_role("button", name="Prepare comparison").click()
        expect(dialog.get_by_text("Mixes/Night.m3u")).to_be_visible()
        dialog.get_by_role("button", name="Play clips").click()
        expect(dialog.get_by_role("button", name="Pause clips")).to_be_visible()
        dialog.get_by_role("button", name="B · Candidate").click()
        expect(dialog.get_by_role("button", name="B · Candidate")).to_have_attribute("aria-pressed", "true")
        assert ("POST", "/repair/apply") not in requests
        assert sum("/clip/" in path for _, path in requests) == 2
        dialog.get_by_role("button", name="Replace and keep undo").click()
        expect(dialog).to_be_hidden()
        assert requests.count(("POST", "/repair/apply")) == 1
        expect(page.locator("#playerToast")).to_contain_text("upgrade quarantine")
    finally:
        context.close()
