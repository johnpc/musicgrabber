"""Tablets and sideways phones: room for the page, and buttons a thumb can hit."""

from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui

STATIC = ROOT / "static"
SIZES = {"ipad-landscape": (1180, 820), "ipad-portrait": (820, 1180), "phone-portrait": (390, 844),
         "phone-landscape": (844, 390), "small-phone-landscape": (667, 375)}


@pytest.fixture(scope="module")
def browser():
    playwright_api = pytest.importorskip("playwright.sync_api")
    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(executable_path=executable)) as running:
            yield running


def _open(browser, size, page_name):
    """The page's own markup and styles, without its scripts."""
    html = (STATIC / page_name).read_text(encoding="utf-8")
    html = html.replace("__ROOT_PATH__", "").replace("__CACHE_BUST__", "test")

    def serve(route):
        url = urlsplit(route.request.url)
        path = ROOT / url.path.lstrip("/")
        if url.path == "/":
            return route.fulfill(content_type="text/html", body=html)
        if url.path.endswith(".js") or not url.path.startswith("/static/") or not path.is_file():
            return route.abort()
        return route.fulfill(path=path)

    width, height = SIZES[size]
    context = browser.new_context(viewport={"width": width, "height": height}, has_touch=True,
                                  is_mobile=True, service_workers="block")
    page = context.new_page()
    page.route("**/*", serve)
    page.goto("http://musicgrabber.test/")
    page.evaluate("document.getElementById('bootPanel')?.remove()")
    page.evaluate("document.fonts.ready")
    return page


def _box(page, selector):
    return page.locator(selector).bounding_box()


@pytest.mark.parametrize("size", SIZES)
def test_header_and_save_bar_leave_room_for_the_page(browser, size):
    with closing(_open(browser, size, "index.html")) as page:
        page.evaluate("document.getElementById('settingsFloatingBar').style.display = ''")
        assert _box(page, ".header-home h1")["height"] < 40, "the title wrapped"
        for button in page.locator(".settings-floating-bar-inner > :is(.btn, .donation-link):visible").all():
            assert button.bounding_box()["height"] <= 48, button.inner_text()
        if SIZES[size][1] <= 500:
            assert _box(page, "header")["height"] <= 50
            assert _box(page, "#settingsFloatingBar")["height"] <= 56
        for tab in page.locator(".tabs .tab:visible").all():
            assert tab.bounding_box()["height"] >= 40


@pytest.mark.parametrize("size", SIZES)
def test_small_buttons_are_big_enough_to_tap(browser, size):
    with closing(_open(browser, size, "index.html")) as page:
        page.evaluate("""document.getElementById('app').insertAdjacentHTML('afterbegin', `<div id="probe">
            <button class="btn btn-sm">Grab it</button><button class="preview-btn">Preview</button>
            <button class="watched-action-btn">Pause</button><button class="row-action-btn is-compact">Save</button>
            <select class="watched-card-select"><option>Daily</option></select></div>`)""")
        for control in page.locator("#probe > *").all():
            box = control.bounding_box()
            assert min(box["width"], box["height"]) >= 36, control.get_attribute("class")


@pytest.mark.parametrize("size", SIZES)
def test_the_player_library_names_fit(browser, size):
    with closing(_open(browser, size, "player2.html")) as page:
        page.evaluate("""for (const mode of document.querySelectorAll('.player-mode'))
            mode.hidden = mode.dataset.mode !== 'history'""")
        cut = page.locator("#playerModePills .pill").evaluate_all(
            "pills => pills.filter(p => p.scrollWidth > p.clientWidth).map(p => p.textContent)")
        assert cut == []
        recent, clear = _box(page, "#playerHistoryRecent"), _box(page, "#playerHistoryClear")
        assert clear["y"] == recent["y"], "Clear dropped to a row of its own"
        assert clear["x"] + clear["width"] <= SIZES[size][0]
