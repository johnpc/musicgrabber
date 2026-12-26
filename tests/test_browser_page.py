"""The shared browser page loader: what each importer asks it for, and what it makes of the answer.

Beatport, the UK Official Charts and Qobuz all load a page the same way (browserpage.py
as its own process, a verdict on the last JSON line) and differ only in what they wait
for and for how long. The real script is not run here; its output file is written as it
would be. The live checks are in test_fetch_playlists.py.
"""

import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from fastapi import HTTPException

base = pytest.importorskip("platforms.base")
beatport = pytest.importorskip("platforms.beatport")
oc = pytest.importorskip("platforms.officialcharts")
qobuz = pytest.importorskip("platforms.qobuz")
constants = pytest.importorskip("core.constants")

_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "platforms", "browserpage.py")


class _Ran:
    def __init__(self, stdout='{"success": true}', stderr=""):
        self.stdout, self.stderr = stdout, stderr


def _call_beatport():
    return beatport._load_in_browser("https://www.beatport.com/top-100")


def _call_charts():
    return oc._load_page("https://www.officialcharts.com/charts/singles-chart/")


def _call_qobuz():
    return qobuz._share_page_name("42")


# What each importer waits for, and for how long, exactly as the three scripts did.
_EXPECTED = [
    pytest.param(
        _call_beatport, "https://www.beatport.com/top-100", 'id="__NEXT_DATA__"', "30", "Beatport",
        constants.TIMEOUT_BEATPORT_BROWSER, "mg-beatport-", id="beatport",
    ),
    pytest.param(
        _call_charts, "https://www.officialcharts.com/charts/singles-chart/", "chart-name", "20", "Official Charts",
        constants.TIMEOUT_OFFICIAL_CHARTS_BROWSER, "mg-officialcharts-", id="officialcharts",
    ),
    pytest.param(
        _call_qobuz, "https://open.qobuz.com/playlist/42", "heading__title", "20", "Qobuz",
        constants.TIMEOUT_QOBUZ_BROWSER, "mg-qobuz-", id="qobuz",
    ),
]


@pytest.mark.parametrize("call, url, marker, wait, label, timeout, scratch", _EXPECTED)
def test_each_importer_asks_the_one_script_for_its_own_page(monkeypatch, call, url, marker, wait, label, timeout, scratch):
    seen = {}

    def run(cmd, env, cwd, **kw):
        seen.update(cmd=cmd, env=env, cwd=cwd, timeout=kw.get("timeout"))
        with open(env["BROWSERPAGE_OUT"], "w", encoding="utf-8") as fh:
            fh.write("<html>page</html>")
        return _Ran("==== 1 passed in 9.1s ====\n{\"success\": true}\n")

    monkeypatch.setattr(base.subprocess, "run", run)
    call()

    assert seen["cmd"][0] == "python3" and seen["cmd"][-1].endswith(os.path.join("platforms", "browserpage.py"))
    assert (seen["env"]["BROWSERPAGE_URL"], seen["env"]["BROWSERPAGE_MARKER"]) == (url, marker)
    assert (seen["env"]["BROWSERPAGE_WAIT"], seen["env"]["BROWSERPAGE_LABEL"]) == (wait, label)
    assert seen["timeout"] == timeout
    # Private scratch space, which is the script's cwd and where the page is written.
    assert os.path.basename(seen["cwd"]).startswith(scratch)
    assert os.path.dirname(seen["env"]["BROWSERPAGE_OUT"]) == seen["cwd"]


def test_the_page_comes_back_as_written(monkeypatch):
    def run(cmd, env, cwd, **kw):
        with open(env["BROWSERPAGE_OUT"], "w", encoding="utf-8") as fh:
            fh.write("<h1>Café</h1>")
        return _Ran()

    monkeypatch.setattr(base.subprocess, "run", run)
    assert base.load_page_in_browser("X", "https://x.test/", "h1", wait=1, timeout=5, scratch="x") == "<h1>Café</h1>"


@pytest.mark.parametrize("call", [_call_beatport, _call_charts])
def test_a_browser_that_says_no_is_a_502_naming_the_site(monkeypatch, call):
    monkeypatch.setattr(base.subprocess, "run",
                        lambda cmd, **kw: _Ran('noise\n{"success": false, "error": "SeleniumBase unavailable: nope"}'))
    with pytest.raises(HTTPException) as exc:
        call()
    assert exc.value.status_code == 502
    assert "Could not load the" in exc.value.detail and "SeleniumBase unavailable: nope" in exc.value.detail


def test_no_verdict_at_all_quotes_what_it_did_say(monkeypatch):
    monkeypatch.setattr(base.subprocess, "run", lambda cmd, **kw: _Ran("chatter, no JSON"))
    with pytest.raises(HTTPException) as exc:
        base.load_page_in_browser("Site", "https://x.test/", "m", wait=1, timeout=5, scratch="x")
    assert exc.value.status_code == 502 and exc.value.detail == "Could not load the Site page: chatter, no JSON"


def test_a_success_with_no_file_is_still_a_failure(monkeypatch):
    monkeypatch.setattr(base.subprocess, "run", lambda cmd, **kw: _Ran())
    with pytest.raises(HTTPException) as exc:
        base.load_page_in_browser("Site", "https://x.test/", "m", wait=1, timeout=5, scratch="x")
    assert exc.value.status_code == 502


def test_a_hang_is_a_504_in_each_importers_own_words(monkeypatch):
    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

    monkeypatch.setattr(base.subprocess, "run", run)
    for call, words in [
        (_call_charts, "Timed out loading the Official Charts page."),
        (_call_beatport, "Timed out loading the Beatport page in a browser."),
    ]:
        with pytest.raises(HTTPException) as exc:
            call()
        assert exc.value.status_code == 504 and exc.value.detail == words


def test_qobuz_just_goes_without_a_name_when_the_browser_hangs(monkeypatch):
    def run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

    monkeypatch.setattr(base.subprocess, "run", run)
    assert qobuz._share_page_name("42") is None


def test_the_script_says_what_is_missing_without_starting_a_browser():
    clean = {k: v for k, v in os.environ.items() if not k.startswith("BROWSERPAGE_")}
    result = subprocess.run([sys.executable, _SCRIPT], capture_output=True, text=True, env=clean, timeout=30)
    verdict = json.loads(result.stdout.strip().splitlines()[-1])
    assert verdict["success"] is False and "BROWSERPAGE_URL" in verdict["error"]
