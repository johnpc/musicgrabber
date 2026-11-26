"""
MusicGrabber - Browser page loader

Standalone script that opens one web page in a real browser and saves what it
rendered. Receives everything via environment, writes the page's HTML to the
file it is given, and prints JSON to stdout: {success} or {success, error}.

    BROWSERPAGE_URL     the page to open
    BROWSERPAGE_OUT     the file to write the HTML to
    BROWSERPAGE_MARKER  text that says the page has drawn what the caller wants
    BROWSERPAGE_WAIT    seconds to wait for the marker before handing back
                        whatever the page holds; the caller says plainly if
                        that is not what it hoped for
    BROWSERPAGE_LABEL   the site's name, for the error message

Why a browser: Beatport and the UK Official Charts sit behind firewalls that
turn away anything that does not look like one, and Qobuz draws a listener's
playlist name by script. Each caller (beatport.py, officialcharts.py,
qobuz.py) says what it is waiting for through load_page_in_browser() in
base.py, which is the other half of this file.

Imports nothing from the project, like the Amazon scripts beside it: it runs
as its own process, so SeleniumBase's event loop stays out of uvicorn's.
"""

import json
import os
import shutil
import time


def _browser_options() -> dict:
    options = {
        "uc": True,
        "test": True,
        "xvfb": True,
        "locale": "en",
        "chromium_arg": "no-sandbox,disable-dev-shm-usage",
    }
    if not shutil.which("google-chrome") and shutil.which("chromium"):
        options["use_chromium"] = True
        options["binary_location"] = shutil.which("chromium")
    return options


def main() -> None:
    url = os.environ.get("BROWSERPAGE_URL", "").strip()
    out = os.environ.get("BROWSERPAGE_OUT", "").strip()
    marker = os.environ.get("BROWSERPAGE_MARKER", "")
    label = os.environ.get("BROWSERPAGE_LABEL", "").strip() or "Page"
    try:
        wait = float(os.environ.get("BROWSERPAGE_WAIT", "") or 20)
    except ValueError:
        wait = 20
    if not (url and out and marker):
        print(json.dumps({"success": False, "error": "Missing BROWSERPAGE_URL, BROWSERPAGE_OUT, or BROWSERPAGE_MARKER"}))
        return

    try:
        from seleniumbase import SB
    except Exception as exc:
        print(json.dumps({"success": False, "error": f"SeleniumBase unavailable: {exc}"}))
        return

    try:
        with SB(**_browser_options()) as sb:
            sb.activate_cdp_mode(url)
            page = ""
            deadline = time.time() + wait
            while time.time() < deadline:
                page = sb.get_page_source() or ""
                if marker in page:
                    break
                time.sleep(1)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(page)
        print(json.dumps({"success": True}))
    except Exception as exc:
        print(json.dumps({"success": False, "error": f"{label} browser failed: {exc}"}))


if __name__ == "__main__":
    main()
