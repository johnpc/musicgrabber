"""
MusicGrabber - Beatport page loader

Standalone script that opens one beatport.com page in a real browser and saves
what it rendered. Receives the URL and the file to write via environment,
writes the page's HTML there, and prints JSON to stdout: {success} or
{success, error}.

Why a browser: Beatport put Cloudflare's "Just a moment..." challenge in front
of its pages in November 2026 (GitLab #115), so a plain request gets a 403 and
no chart. A browser passes the challenge and gets the same page, __NEXT_DATA__
and all, that beatport.py has always read.

Imports nothing from the project, like the Official Charts and Amazon scripts
beside it: it runs as its own process, so SeleniumBase's event loop stays out
of uvicorn's.
"""

import json
import os
import shutil
import time

# How long to wait for the page's data to appear before handing back whatever
# the page holds; the importer says plainly if that is no chart.
RENDER_WAIT = 30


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
    url = os.environ.get("BEATPORT_URL", "").strip()
    out = os.environ.get("BEATPORT_OUT", "").strip()
    if not (url and out):
        print(json.dumps({"success": False, "error": "Missing BEATPORT_URL or BEATPORT_OUT"}))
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
                if 'id="__NEXT_DATA__"' in page:
                    break
                time.sleep(1)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(page)
        print(json.dumps({"success": True}))
    except Exception as exc:
        print(json.dumps({"success": False, "error": f"Beatport browser failed: {exc}"}))


if __name__ == "__main__":
    main()
