"""The Native player's now-playing title scrolls when it is too long to fit (Karl, room #239).

Still for a few seconds, a smooth glide left to the very last letter, a moment
there, a flick back, and round again. Short titles, and devices that ask for
less motion, stay still with the usual ellipsis.
"""
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui

LONG = "Nobody Expects the Exceedingly Long Extended Twelve Inch Club Remix of a Song Title (Live at Wembley, Remastered)"
SHORT = "Hurt"


def _track(title):
    return {"path": f"Singles/{title[:20]}.flac", "title": title, "artist": "Test Artist", "album": "Test Album", "duration": 200}


def _open(playwright_api, playwright, *, reduced_motion="no-preference", width=1280):
    executable = playwright.chromium.executable_path
    if not Path(executable).is_file():
        pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
    browser = playwright.chromium.launch(executable_path=executable)

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "musicgrabber.test":
            return route.abort()
        if url.path == "/player2":
            html = (ROOT / "static" / "player2.html").read_text(encoding="utf-8")
            html = html.replace("__ROOT_PATH__", "").replace("__CACHE_BUST__", "test")
            return route.fulfill(content_type="text/html", body=html)
        if url.path.startswith("/static/"):
            path = ROOT / url.path.lstrip("/")
            return route.fulfill(path=path) if path.is_file() else route.fulfill(status=404)
        if url.path == "/api/player/track":
            title = LONG if "long" in parse_qs(url.query).get("path", [""])[0] else SHORT
            return route.fulfill(json={"track": _track(title)})
        if url.path == "/api/config":
            return route.fulfill(json={"users_exist": False, "volume_mounted": True})
        route.fulfill(json={})

    context = browser.new_context(viewport={"width": width, "height": 900}, service_workers="block", reduced_motion=reduced_motion)
    context.route("**/*", serve)
    return browser, context.new_page()


def _play(page, playwright_api, which):
    page.goto(f"http://musicgrabber.test/player2?track={which}")
    playwright_api.expect(page.locator("#nativeTitle")).to_contain_text(LONG if which == "long" else SHORT)
    page.evaluate("document.fonts.ready.then(() => true)")


def _transform_at(page, ms):
    return page.locator("#nativeTitle .np-title-text").evaluate(
        """(text, ms) => {
            const [scroll] = text.getAnimations();
            scroll.pause();
            scroll.currentTime = ms;
            return new DOMMatrix(getComputedStyle(text).transform).m41;
        }""",
        ms,
    )


def test_a_long_title_holds_glides_to_its_last_letter_and_flicks_back():
    playwright_api = pytest.importorskip("playwright.sync_api")
    with playwright_api.sync_playwright() as playwright:
        browser, page = _open(playwright_api, playwright)
        with closing(browser):
            _play(page, playwright_api, "long")
            title = page.locator("#nativeTitle")
            playwright_api.expect(title).to_have_class("is-scrolling")
            shape = title.evaluate(
                """(box) => {
                    const text = box.firstElementChild;
                    const [scroll] = text.getAnimations();
                    const timing = scroll.effect.getTiming();
                    return {
                        count: text.getAnimations().length,
                        distance: text.offsetWidth - box.clientWidth,
                        duration: timing.duration,
                        iterations: timing.iterations,
                        offsets: scroll.effect.getKeyframes().map(frame => frame.offset),
                        willChange: getComputedStyle(text).willChange,
                    };
                }"""
            )
            assert shape["count"] == 1
            assert shape["distance"] > 0
            assert shape["iterations"] == float("inf")
            assert shape["willChange"] == "transform", "the compositor should own the movement"
            duration = shape["duration"]
            hold, glide_end, end_hold = (offset * duration for offset in shape["offsets"][1:4])

            # Still for the first few seconds.
            assert hold >= 2500
            assert _transform_at(page, 0) == 0
            assert _transform_at(page, hold - 10) == 0
            # Part way through the glide it is moving left.
            assert -shape["distance"] < _transform_at(page, (hold + glide_end) / 2) < 0
            # It stops with the last letter exactly at the edge, and rests there.
            assert _transform_at(page, glide_end) == pytest.approx(-shape["distance"], abs=0.5)
            assert _transform_at(page, end_hold - 10) == pytest.approx(-shape["distance"], abs=0.5)
            # Karl (#246): the last letter stops clear of the edge, and tails (y, j, g) are not shaved off.
            room = title.evaluate(
                """(box) => {
                    const text = box.firstElementChild;
                    const range = document.createRange();
                    range.selectNodeContents(text);
                    const line = range.getBoundingClientRect();
                    const edge = box.getBoundingClientRect();
                    const style = getComputedStyle(box);
                    const pen = document.createElement('canvas').getContext('2d');
                    pen.font = `${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
                    const tails = pen.measureText('yjgpq');
                    const inkBottom = line.bottom - tails.fontBoundingBoxDescent + tails.actualBoundingBoxDescent;
                    return { right: edge.right - line.right, below: edge.bottom - inkBottom };
                }"""
            )
            assert room["right"] >= 8, room
            assert room["below"] >= 0, room
            # The flick back is quick, and it starts again from the beginning.
            assert duration - end_hold <= 600
            assert _transform_at(page, duration - 1) == pytest.approx(0, abs=1)


def test_a_title_that_fits_stays_still():
    playwright_api = pytest.importorskip("playwright.sync_api")
    with playwright_api.sync_playwright() as playwright:
        browser, page = _open(playwright_api, playwright)
        with closing(browser):
            _play(page, playwright_api, "short")
            title = page.locator("#nativeTitle")
            assert "is-scrolling" not in (title.get_attribute("class") or "")
            assert title.evaluate("(box) => box.firstElementChild.getAnimations().length") == 0


def test_less_motion_keeps_the_ellipsis_and_a_narrower_space_measures_again():
    playwright_api = pytest.importorskip("playwright.sync_api")
    with playwright_api.sync_playwright() as playwright:
        browser, page = _open(playwright_api, playwright, reduced_motion="reduce")
        with closing(browser):
            _play(page, playwright_api, "long")
            title = page.locator("#nativeTitle")
            assert "is-scrolling" not in (title.get_attribute("class") or "")
            assert title.evaluate("(box) => getComputedStyle(box).textOverflow") == "ellipsis"
            assert title.evaluate("(box) => box.firstElementChild.getAnimations().length") == 0

            still_height = title.evaluate("(box) => box.getBoundingClientRect().height")

            # Asking for motion again starts it, without a reload, and without nudging the artist line.
            page.emulate_media(reduced_motion="no-preference")
            playwright_api.expect(title).to_have_class("is-scrolling")
            assert title.evaluate("(box) => box.getBoundingClientRect().height") == pytest.approx(still_height, abs=0.5)

            # The queue divider can narrow the title without the window changing size.
            before = title.evaluate("(box) => box.firstElementChild.offsetWidth - box.clientWidth")
            title.evaluate("(box) => { box.style.maxWidth = (box.clientWidth / 2) + 'px'; }")
            page.wait_for_function(
                """(before) => {
                    const box = document.getElementById('nativeTitle');
                    const [scroll] = box.firstElementChild.getAnimations();
                    if (!scroll) return false;
                    const frames = scroll.effect.getKeyframes();
                    return Math.abs(new DOMMatrix(frames[2].transform).m41) > before + 50;
                }""",
                arg=before,
            )
