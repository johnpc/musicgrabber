"""
MusicGrabber - Qobuz share page loader

Standalone script that opens one open.qobuz.com playlist share page in a real
browser and saves what it rendered. Receives the URL and the file to write via
environment, writes the page's HTML there, and prints JSON to stdout:
{success} or {success, error}.

Why a browser: the share page is the only public place a listener's own
playlist is named, and it is drawn by script. Everything else about a Qobuz
playlist is read over plain HTTP (see qobuz.py); this is only for the name.

Imports nothing from the project, like the Official Charts and Amazon scripts
beside it: it runs as its own process, so SeleniumBase's event loop stays out
of uvicorn's.
"""

import json
import os
import shutil
import time

# How long to wait for the playlist's heading before handing back whatever the
# page holds; the importer falls back to the playlist's id without one.
RENDER_WAIT = 20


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
    url = os.environ.get("QOBUZ_URL", "").strip()
    out = os.environ.get("QOBUZ_OUT", "").strip()
    if not (url and out):
        print(json.dumps({"success": False, "error": "Missing QOBUZ_URL or QOBUZ_OUT"}))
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
            deadline = time.time() + RENDER_WAIT
            while time.time() < deadline:
                page = sb.get_page_source() or ""
                if "heading__title" in page:
                    break
                time.sleep(1)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(page)
        print(json.dumps({"success": True}))
    except Exception as exc:
        print(json.dumps({"success": False, "error": f"Qobuz browser failed: {exc}"}))


if __name__ == "__main__":
    main()
