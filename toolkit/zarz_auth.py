"""One isolated SeleniumBase process obtains a Zarz verification grant.

Called by zarz_session, never by a route. Stdout carries the result privately to
the parent; neither a Turnstile token nor a session secret belongs in a log.
"""

import asyncio
import base64
import json
import os
import shutil
import time
from urllib.parse import urlencode

from core.constants import ZARZ_API_URL


def main():
    import mycdp
    from seleniumbase import SB

    challenge_id = os.environ.get("ZARZ_CHALLENGE_ID", "")
    if not challenge_id or not all(c.isalnum() or c in "_-" for c in challenge_id):
        raise ValueError("Invalid verification challenge")
    options = dict(uc=True, test=True, xvfb=True, locale="en",
                   chromium_arg="no-sandbox,disable-dev-shm-usage")
    if not shutil.which("google-chrome") and shutil.which("chromium"):
        options.update(use_chromium=True, binary_location=shutil.which("chromium"))
    url = ZARZ_API_URL + "/challenge?" + urlencode({"id": challenge_id})
    captured = {}
    watched = set()
    with SB(**options) as sb:
        sb.activate_cdp_mode("about:blank")

        async def on_response(event, tab):
            if event.response.url.startswith(ZARZ_API_URL + "/challenge/verify"):
                watched.add(event.request_id)

        async def on_finished(event, tab):
            if event.request_id not in watched:
                return
            try:
                body, encoded = await tab.send(mycdp.network.get_response_body(event.request_id))
                if encoded:
                    body = base64.b64decode(body).decode()
                grant = json.loads(body).get("grant")
                if grant:
                    captured["grant"] = grant
            except Exception:
                pass

        # The page can close itself 250 ms after verification. Capture its
        # actual response before polling the DOM loses the grant with the tab.
        sb.cdp.add_handler(mycdp.network.ResponseReceived, on_response)
        sb.cdp.add_handler(mycdp.network.LoadingFinished, on_finished)
        sb.cdp.get(url)
        deadline = time.monotonic() + 45
        clicked = False
        while time.monotonic() < deadline:
            sb.cdp.loop.run_until_complete(asyncio.sleep(1))
            grant = captured.get("grant") or sb.cdp.evaluate("window.zarzGrant || ''")
            if grant:
                print(json.dumps({"grant": grant}), flush=True)
                return
            status = sb.cdp.evaluate("document.querySelector('#status')?.textContent || ''")
            if "expired" in status.lower() or "temporarily blocked" in status.lower():
                break
            if not clicked:
                sb.sleep(3)
                sb.cdp.gui_click_captcha()
                clicked = True
            sb.sleep(1)
    raise RuntimeError("Zarz verification did not complete")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Browser exceptions can contain the live verification URL.
        print(json.dumps({"error": "Zarz browser verification failed",
                          "error_type": type(error).__name__}))
        raise SystemExit(1)
