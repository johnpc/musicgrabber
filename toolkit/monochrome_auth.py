"""One isolated SeleniumBase process passes Monochrome's playback check.

Called by monochrome_session, never by a route. Monochrome's challenge page
hands its token only to the desktop app that frames it, so this reads it from
Turnstile directly once the box is ticked. Stdout carries the token privately
to the parent; it never belongs in a log.
"""

import json
import shutil
import time

from core.constants import MONOCHROME_CHALLENGE_URL

_CLICK_AT = (8, 20, 32)  # seconds after the page opens
_TOKEN_JS = ("(window.turnstile && turnstile.getResponse && turnstile.getResponse()) || "
             "document.querySelector('[name=\"cf-turnstile-response\"]')?.value || ''")


def main():
    from seleniumbase import SB

    options = dict(uc=True, test=True, xvfb=True, locale="en",
                   chromium_arg="no-sandbox,disable-dev-shm-usage")
    if not shutil.which("google-chrome") and shutil.which("chromium"):
        options.update(use_chromium=True, binary_location=shutil.which("chromium"))
    with SB(**options) as sb:
        sb.activate_cdp_mode(MONOCHROME_CHALLENGE_URL)
        started = time.monotonic()
        clicks = 0
        while time.monotonic() - started < 60:
            sb.sleep(1)
            token = sb.cdp.evaluate(_TOKEN_JS)
            if token:
                print(json.dumps({"token": token}), flush=True)
                return
            # The check is "interaction-only": a browser Cloudflare trusts gets
            # no box at all. Ours usually does, and the widget hides where the
            # page cannot see it, so the clicks go by the clock: a real mouse
            # click on the virtual display at 8 seconds (at 4, a slower host had
            # not drawn the box yet), one through the browser itself at 20 (some
            # containers swallow the first kind, GitLab #113), and a last mouse
            # click at 32.
            elapsed = time.monotonic() - started
            if clicks < len(_CLICK_AT) and elapsed >= _CLICK_AT[clicks]:
                (sb.cdp.solve_captcha if clicks == 1 else sb.cdp.gui_click_captcha)()
                clicks += 1
    raise Unverified("the Turnstile check never passed, after mouse, browser, and mouse clicks")


class Unverified(Exception):
    """A check that ran to the end and lost; the message is safe to log."""


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"error": "Monochrome playback check failed",
                          "reason": str(error) if isinstance(error, Unverified)
                          else f"the browser stopped with {type(error).__name__}"}))
        raise SystemExit(1)
