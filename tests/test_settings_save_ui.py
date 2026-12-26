"""Save Settings stays off until the settings have actually arrived.

Save sends every field that differs from what was loaded. With nothing loaded,
that is all of them: one press after a failed load used to write a blank form,
passwords included, over the real thing.
"""

from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui

HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")


def test_save_waits_for_the_settings_and_a_failed_load_tries_again():
    playwright_api = pytest.importorskip("playwright.sync_api")
    expect = playwright_api.expect
    server = {"status": 429}
    saved, folder_requests = [], []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "musicgrabber.test":
            return route.abort()
        if url.path == "/":
            return route.fulfill(content_type="text/html",
                                 body=HTML.replace("__ROOT_PATH__", "").replace("__CACHE_BUST__", "test"))
        if url.path.startswith("/static/"):
            path = ROOT / url.path.lstrip("/")
            return route.fulfill(path=path) if path.is_file() else route.fulfill(status=404)
        if url.path == "/api/config":
            return route.fulfill(json={"users_exist": False, "volume_mounted": True})
        if url.path == "/api/settings":
            if route.request.method != "GET":
                saved.append(route.request.post_data_json)
                return route.fulfill(json={"updated": [], "settings": {}})
            if server["status"] != 200:
                return route.fulfill(status=server["status"], json={})
            return route.fulfill(json={"settings": {"singles_subdir": "Loose", "albums_subdir": "Records",
                                                    "navidrome_url": "http://nav:4533"},
                                       "env_overrides": [], "sensitive_fields": []})
        if url.path == "/api/music-dirs" and not folder_requests:
            folder_requests.append(route)  # Held back, as a big library would
            return None
        return route.fulfill(json={})

    with playwright_api.sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        with closing(playwright.chromium.launch(executable_path=executable)) as browser:
            page = browser.new_page(service_workers="block")
            page.route("**/*", serve)
            page.goto("http://musicgrabber.test")
            save = page.locator("#saveSettingsBtn")
            tab = "tab => document.querySelector(`.tab[data-tab=${tab}]`).click()"

            page.evaluate(tab, "settings")
            expect(page.locator("#settingsSaveResult")).to_contain_text("Save is off")
            expect(save).to_be_disabled()

            server["status"] = 200
            page.evaluate(tab, "results")
            page.evaluate(tab, "settings")
            expect(page.locator("#settingNavidromeUrl")).to_have_value("http://nav:4533")
            expect(page.locator("#settingsSaveResult")).to_be_empty()
            expect(save).to_be_disabled()  # The folder pickers are still on their way

            folder_requests[0].fulfill(json={"directories": []})
            expect(save).to_be_enabled()
            page.evaluate("document.getElementById('settingNavidromeUrl').value = 'http://new:4533'")
            page.evaluate("document.getElementById('saveSettingsBtn').click()")
            expect(page.locator("#settingsSaveResult")).to_contain_text("Saved")

    assert len(saved) == 1
    assert saved[0]["navidrome_url"] == "http://new:4533"
    assert (saved[0]["singles_subdir"], saved[0]["albums_subdir"]) == ("Loose", "Records")
    assert "navidrome_pass" not in saved[0]
