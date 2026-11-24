"""The reading font: Settings, System, Appearance.

Four choices, kept per browser in localStorage under `font`, set on <html> as
`data-font` by theme.js before first paint, and turned into `--font-sans` by
style.css. The list lives in four places (theme.js, core.js, the select, the
CSS), so most of this is checking they still agree, and that theme.js shrugs
off a value it does not know rather than painting the page in nothing at all.
"""

import json
import re
import shutil
import subprocess
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app_source import ROOT, app_js

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

NODE = shutil.which("node")
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
THEME_JS = (ROOT / "static" / "theme.js").read_text(encoding="utf-8")

# 'elms' is the default, and is no attribute rather than a rule of its own.
CHOICES = ["elms", "system", "atkinson", "dyslexic"]


def _select_options() -> list[str]:
    match = re.search(r'<select id="settingFont"[^>]*>(.*?)</select>', HTML, re.S)
    assert match, "#settingFont is missing from index.html"
    return re.findall(r'<option value="([^"]+)"', match.group(1))


def test_the_select_offers_the_four_choices_default_first():
    assert _select_options() == CHOICES


def test_core_js_knows_the_same_four():
    match = re.search(r"const FONT_CHOICES = \[([^\]]*)\]", app_js())
    assert match, "FONT_CHOICES is missing from the app's JavaScript"
    assert re.findall(r"'([^']+)'", match.group(1)) == CHOICES


def test_theme_js_applies_every_non_default_choice():
    match = re.search(r"\[([^\]]*)\]\.includes\(font\)", THEME_JS)
    assert match, "theme.js no longer checks the saved font against a list"
    assert re.findall(r"'([^']+)'", match.group(1)) == CHOICES[1:]


def test_every_non_default_choice_has_a_css_rule_and_nothing_else_does():
    rules = re.findall(r':root\[data-font="([^"]+)"\]\s*\{([^}]*)\}', CSS)
    assert [name for name, _ in rules] == CHOICES[1:]
    for name, body in rules:
        assert "--font-sans:" in body, name
        # The monospace font is IDs, paths, and times; it stays put on purpose.
        assert "--font-mono" not in body, name
        assert body.rstrip().rstrip(";").endswith("sans-serif"), f"{name} has no generic fallback"


def test_the_new_faces_are_declared_and_their_files_are_there():
    faces = re.findall(r"@font-face\s*\{([^}]*)\}", CSS)
    families = {}
    for face in faces:
        family = re.search(r"font-family:\s*'([^']+)'", face).group(1)
        for url in re.findall(r"url\('([^']+)'\)", face):
            assert (ROOT / "static" / url).is_file(), f"{url} is named in style.css but not on disk"
            families.setdefault(family, []).append(url)
    assert len(families.get("Atkinson Hyperlegible Next", [])) == 2, "latin and latin-ext"
    assert len(families.get("OpenDyslexic", [])) == 2, "regular and bold"
    for family, needle in (("Atkinson Hyperlegible Next", "atkinson"), ("OpenDyslexic", "dyslexic")):
        rule = re.search(rf':root\[data-font="{needle}"\]\s*\{{([^}}]*)\}}', CSS).group(1)
        assert f"'{family}'" in rule, f"the {needle} rule does not use the face it ships"


def test_the_new_fonts_come_with_their_licences():
    fonts = ROOT / "static" / "fonts"
    for name in ("OFL-atkinson-hyperlegible-next.txt", "OFL-opendyslexic.txt"):
        assert "SIL Open Font License" in (fonts / name).read_text(encoding="utf-8"), name
    readme = (fonts / "README.md").read_text(encoding="utf-8")
    for woff in fonts.glob("*.woff2"):
        if woff.name.startswith(("atkinson", "opendyslexic")):
            assert woff.name in readme, f"{woff.name} is not accounted for in static/fonts/README.md"


def test_every_page_loads_theme_js_so_the_font_follows():
    for page in ("index.html", "player.html", "player2.html"):
        text = (ROOT / "static" / page).read_text(encoding="utf-8")
        head = text[:text.index("</head>")]
        assert "/static/theme.js" in head, f"{page} would ignore the chosen font"


def test_the_font_is_not_a_saved_setting():
    # It applies on change and lives in the browser. In the settings map, it
    # would light up the Save bar and be posted to a server that has no idea.
    js = app_js()
    assert not re.search(r":\s*'settingFont'", js), "settingFont has found its way into the settings map"
    assert "getElementById('settingFont')" in js, "nothing wires the select up"


def _run_theme_js(stored):
    """theme.js in Node against a stub page; returns the <html> attributes it set."""
    if not NODE:
        pytest.skip("Node.js is required to run theme.js")
    script = """
const vm = require('node:vm');
const fs = require('node:fs');
const [file, stored] = process.argv.slice(1);
const attrs = {};
const store = JSON.parse(stored);
const context = {
    localStorage: store === 'throw'
        ? { getItem() { throw new Error('private window'); } }
        : { getItem: (key) => (key in store ? store[key] : null) },
    window: { matchMedia: () => ({ matches: false }) },
    document: { documentElement: { setAttribute: (k, v) => { attrs[k] = v; } } },
};
vm.runInNewContext(fs.readFileSync(file, 'utf8'), context);
process.stdout.write(JSON.stringify(attrs));
"""
    result = subprocess.run(
        [NODE, "-e", script, str(ROOT / "static" / "theme.js"), json.dumps(stored)],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("font", CHOICES[1:])
def test_theme_js_sets_a_saved_font(font):
    assert _run_theme_js({"font": font})["data-font"] == font


@pytest.mark.parametrize("stored", [{}, {"font": "elms"}, {"font": "comic-sans"}, {"font": ""}])
def test_theme_js_leaves_the_default_alone(stored):
    attrs = _run_theme_js(stored)
    assert "data-font" not in attrs
    assert attrs["data-theme"] == "dark", "the theme still has to be applied"


def test_theme_js_survives_a_browser_with_no_storage():
    assert _run_theme_js("throw") == {}


def test_the_font_applies_without_saving_and_fits_narrow_layouts():
    playwright_api = pytest.importorskip("playwright.sync_api")
    origin = "http://musicgrabber.test"
    pages = {"/": "index.html", "/player2": "player2.html"}

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "musicgrabber.test":
            return route.abort()
        if url.path in pages:
            html = (ROOT / "static" / pages[url.path]).read_text(encoding="utf-8")
            html = html.replace("__ROOT_PATH__", "").replace("__CACHE_BUST__", "test")
            return route.fulfill(content_type="text/html", body=html)
        if url.path.startswith("/static/"):
            path = ROOT / url.path.lstrip("/")
            return route.fulfill(path=path) if path.is_file() else route.fulfill(status=404)
        data = {
            "/api/config": {"users_exist": False, "volume_mounted": True, "default_convert_audio": False},
            "/api/settings": {"settings": {"player_type": "native"}},
            "/api/jobs": {"jobs": [], "total": 0},
        }
        route.fulfill(json=data.get(url.path, {}))

    def open_appearance(page):
        page.get_by_role("button", name="Menu", exact=True).click()
        page.get_by_role("button", name="Settings", exact=True).click()
        page.get_by_role("button", name="System", exact=True).click()
        return page.get_by_label("Font", exact=True)

    def fits(element):
        return element.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")

    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(executable_path=executable)) as browser:
            context = browser.new_context(viewport={"width": 320, "height": 900}, service_workers="block")
            context.route("**/*", serve)
            page = context.new_page()
            page.goto(origin)
            font = open_appearance(page)
            page.wait_for_function("() => settingsLoaded")
            playwright_api.expect(font).to_have_value("elms")
            assert fits(font.locator(".."))

            font.select_option("dyslexic")
            page.evaluate("document.fonts.ready.then(() => true)")
            assert "OpenDyslexic" in page.locator("body").evaluate("(el) => getComputedStyle(el).fontFamily")
            assert not page.evaluate("hasUnsavedSettings()")
            assert fits(page.locator("#settingsModePills"))

            page.locator('[data-tab="queue"]').click()
            assert fits(page.locator("#queueTabContainer .queue-header"))

            page.reload()
            font = open_appearance(page)
            playwright_api.expect(font).to_have_value("dyslexic")

            native = context.new_page()
            native.set_viewport_size({"width": 1024, "height": 900})
            native.goto(f"{origin}/player2")
            playwright_api.expect(native.locator("html")).to_have_attribute("data-font", "dyslexic")
            toolbar = native.locator(".player-bar")
            toolbar.evaluate("""(bar) => {
                for (const id of ['nativeInstall', 'nativeLockScreen', 'playerSignOut']) {
                    bar.querySelector('#' + id).hidden = false;
                }
            }""")
            native.evaluate("document.fonts.ready.then(() => true)")
            assert fits(toolbar)

            font.select_option("elms")
            assert page.locator("html").get_attribute("data-font") is None
