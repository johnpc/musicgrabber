"""Search Tidal's signed-out web player through its visible search field."""

import base64
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit

from core.constants import TIMEOUT_TIDAL_BROWSER_SEARCH


# A public catalogue page with the global search field, available signed out.
_START_PAGE = "https://tidal.com/artist/nirvana/19368"
_SEARCH_FIELD = '[data-test="search-popover-search-field"]'
_BLOCK_PAGE = 'iframe[title="DataDome CAPTCHA"]'


class TidalSearchError(RuntimeError):
    """A search failure whose message is safe to show in logs."""


def search(query, timeout=TIMEOUT_TIDAL_BROWSER_SEARCH):
    """Run a fresh browser in a writable scratch directory with a hard deadline."""
    root = str(Path(__file__).resolve().parent.parent)
    with tempfile.TemporaryDirectory(prefix="musicgrabber-tidal-search-") as directory:
        env = {**os.environ, "HOME": directory}
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
        with subprocess.Popen(
            [sys.executable, "-m", "toolkit.tidal_search"],
            cwd=directory, env=env, start_new_session=True, encoding="utf-8",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as process:
            try:
                output, _ = process.communicate(query, timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise TidalSearchError("Tidal's search browser timed out") from None

    # SeleniumBase and ChromeDriver can also write to stdout.
    for line in reversed(output.splitlines()):
        try:
            reply = json.loads(line)
        except ValueError:
            continue
        if not isinstance(reply, dict):
            continue
        if process.returncode == 0 and isinstance(reply.get("result"), dict):
            return reply["result"]
        if process.returncode and isinstance(reply.get("error"), str):
            raise TidalSearchError(reply["error"])
    raise TidalSearchError("Tidal's search browser returned no reply")


def _search_response(driver, query, pending):
    """Read the public catalogue response that the search form requested."""
    for entry in driver.get_log("performance"):
        event = json.loads(entry["message"])["message"]
        params = event.get("params", {})
        request_id = params.get("requestId")
        if event["method"] == "Network.responseReceived":
            response = params["response"]
            url = urlsplit(response["url"])
            if (url.scheme != "https" or url.netloc != "tidal.com"
                    or url.path.rstrip("/") != "/v2/client-search"
                    or parse_qs(url.query).get("query") != [query]):
                continue
            if response["status"] != 200:
                raise TidalSearchError(f"Tidal's web search returned HTTP {int(response['status'])}")
            pending.add(request_id)
        elif event["method"] == "Network.loadingFailed":
            pending.discard(request_id)
        elif event["method"] == "Network.loadingFinished" and request_id in pending:
            response = driver.execute_cdp_cmd("Network.getResponseBody", {"requestId": request_id})
            body = base64.b64decode(response["body"]) if response["base64Encoded"] else response["body"]
            result = json.loads(body)
            if not isinstance(result, dict) or not all(
                isinstance(result.get(key), dict) and isinstance(result[key].get("items"), list)
                for key in ("tracks", "albums")
            ):
                raise TidalSearchError("Tidal's web search returned unexpected data")
            return {"tracks": result["tracks"], "albums": result["albums"]}


def _browser_search(query):
    from seleniumbase import SB
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support import expected_conditions as conditions
    from selenium.webdriver.support.ui import WebDriverWait

    options = dict(headed=True, xvfb=True, no_screenshot=True, log_cdp_events=True,
                   page_load_strategy="eager", window_size="1366,768",
                   chromium_arg="disable-dev-shm-usage")
    chromium = shutil.which("chromium")
    if not shutil.which("google-chrome") and chromium:
        options.update(use_chromium=True, binary_location=chromium)

    with SB(**options) as sb:
        driver = sb.driver
        driver.set_page_load_timeout(TIMEOUT_TIDAL_BROWSER_SEARCH)
        driver.execute_cdp_cmd("Network.enable", {})
        driver.get(_START_PAGE)
        visible_field = conditions.visibility_of_element_located((By.CSS_SELECTOR, _SEARCH_FIELD))
        pending = set()

        def wait_for(condition):
            def ready(page):
                if page.find_elements(By.CSS_SELECTOR, _BLOCK_PAGE):
                    raise TidalSearchError("Tidal blocked the search browser")
                return condition(page)
            return WebDriverWait(driver, TIMEOUT_TIDAL_BROWSER_SEARCH, poll_frequency=0.2).until(ready)

        field = wait_for(visible_field)
        field.click()
        # Insert the whole query as text, including characters outside the BMP.
        driver.execute_cdp_cmd("Input.insertText", {"text": query})
        submitted_query = field.get_property("value")
        field.send_keys(Keys.ENTER)
        return wait_for(lambda driver: _search_response(driver, submitted_query, pending))


if __name__ == "__main__":
    try:
        query = sys.stdin.buffer.read().decode("utf-8")
        print(json.dumps({"result": _browser_search(query)}))
    except Exception as error:
        reason = str(error) if isinstance(error, TidalSearchError) else type(error).__name__
        print(json.dumps({"error": reason}))
        raise SystemExit(1)
