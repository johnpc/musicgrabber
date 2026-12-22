"""Exercise the headphones button without contacting GitLab or downloading an APK."""

from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app_source import ROOT

pytestmark = pytest.mark.ui


def test_android_offer_on_first_launch_then_after_thirty_days():
    api = pytest.importorskip("playwright.sync_api")
    html = (ROOT / "static/index.html").read_text().replace("__ROOT_PATH__", "").replace("__CACHE_BUST__", "test")
    apk = "https://gitlab.com/example.apk"
    checks = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "musicgrabber.test":
            return route.abort()
        if url.path == "/":
            return route.fulfill(content_type="text/html", body=html)
        if url.path.startswith("/static/"):
            path = ROOT / url.path.lstrip("/")
            return route.fulfill(path=path) if path.is_file() else route.fulfill(status=404)
        if url.path == "/api/config":
            return route.fulfill(json={"users_exist": False, "volume_mounted": True})
        if url.path == "/api/update-check":
            checks.append(url.query)
            return route.fulfill(json={"android": {"min_android": 14, "version": "0.1.0", "url": apk}})
        return route.fulfill(json={"sources": []})

    with api.sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Chromium missing")
        with closing(pw.chromium.launch(executable_path=pw.chromium.executable_path)) as browser:
            for ua in ("Android 10", "Linux; Android 10; K", "Linux; Android 10; Pixel", "iPhone OS 18", "Android 13", "Linux x86_64"):
                page = browser.new_page(user_agent=ua, service_workers="block", viewport={"width": 375, "height": 740})
                page.route("**/*", serve)
                page.add_init_script("""window.open = () => { window.launches++; return null; };
                    window.launches = 0;
                    if (navigator.userAgent === 'Android 10') Object.defineProperty(navigator, 'userAgentData', {
                        value: {platform:'Android', getHighEntropyValues: async () => ({platformVersion:'14.0.0'})}
                    });""")
                with page.expect_response(lambda r: "/api/update-check" in r.url):
                    page.goto("http://musicgrabber.test")
                page.wait_for_function("document.getElementById('bootPanel') === null")
                def launch():
                    if not page.locator("#playerLaunch").is_visible():
                        page.locator("#headerMenuBtn").click()
                    page.locator("#playerLaunch").click()

                offer = page.locator("#androidOffer")
                if ua in ("Android 10", "Linux; Android 10; K"):  # the second is Chrome over plain http
                    page.wait_for_function("!!androidRelease")
                    assert checks[-1] == "android=true"
                    launch()
                    api.expect(offer).to_be_visible()
                    api.expect(page.locator("#androidOfferDownload")).to_have_attribute("href", apk)
                    api.expect(offer).to_contain_text("Needs Android 14 or later")
                    page.locator("#androidOfferWeb").click()
                    assert page.evaluate("launches") == 1
                    launch()
                    assert page.evaluate("launches") == 2
                    page.evaluate("localStorage.setItem(userStorageKey('androidOfferSeen'), Date.now()-30*86400000)")
                    launch()
                    api.expect(offer).to_be_visible()
                    page.keyboard.press("Escape")
                    page.evaluate("androidRelease = null; localStorage.removeItem(userStorageKey('androidOfferSeen'))")
                    launch()
                    assert page.evaluate("launches") == 3
                else:
                    assert not checks[-1]
                    launch()
                    assert page.evaluate("launches") == 1
                api.expect(offer).not_to_be_visible()
                page.close()
