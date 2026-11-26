"""
Beatport's fetch, now that Cloudflare stands in front of it (GitLab #115).

A plain request that Cloudflare refuses goes to the browser loader instead;
anything else Beatport says no to is still reported as Beatport saying no.
The live check is in test_fetch_playlists.py.
"""

import io
import json
import urllib.error

import pytest

beatport = pytest.importorskip("platforms.beatport")
base = pytest.importorskip("platforms.base")
HTTPException = pytest.importorskip("fastapi").HTTPException

_PAGE = (
    '<html><script id="__NEXT_DATA__" type="application/json">'
    + json.dumps({"props": {"pageProps": {"tracks": [
        {"name": "Feel The Power", "artists": [{"name": "IDEMI"}]},
        {"name": "So Fly", "artists": [{"name": "Riton"}, {"name": "Kid Enigma"}]},
    ]}}})
    + "</script></html>"
)


def _refuse(code):
    def urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, code, "no", {}, io.BytesIO(b"Just a moment..."))
    return urlopen


@pytest.mark.parametrize("code", [403, 503])
def test_a_cloudflare_refusal_is_retried_in_a_browser(monkeypatch, code):
    asked = []
    monkeypatch.setattr(beatport.urllib.request, "urlopen", _refuse(code))
    monkeypatch.setattr(beatport, "_load_in_browser", lambda url: asked.append(url) or _PAGE)

    result = beatport.fetch_beatport_playlist("https://www.beatport.com/top-100")

    assert asked == ["https://www.beatport.com/top-100"]
    assert result["tracks"] == ["IDEMI - Feel The Power", "Riton, Kid Enigma - So Fly"]
    assert result["playlist_name"] == "Beatport Top 100"


def test_a_missing_page_is_not_sent_to_the_browser(monkeypatch):
    monkeypatch.setattr(beatport.urllib.request, "urlopen", _refuse(404))
    monkeypatch.setattr(beatport, "_load_in_browser", lambda url: pytest.fail("no browser for a 404"))

    with pytest.raises(HTTPException) as exc:
        beatport.fetch_beatport_playlist("https://www.beatport.com/chart/gone/1")
    assert exc.value.status_code == 502 and "HTTP 404" in exc.value.detail


class _Ran:
    def __init__(self, stdout, stderr=""):
        self.stdout, self.stderr = stdout, stderr


def test_the_browser_page_is_read_from_the_file_it_wrote(monkeypatch):
    def run(cmd, env, cwd, **kw):
        assert cmd[-1].endswith("browserpage.py")
        assert env["BROWSERPAGE_URL"] == "https://www.beatport.com/top-100"
        with open(env["BROWSERPAGE_OUT"], "w") as fh:
            fh.write(_PAGE)
        # SeleniumBase talks first; the verdict is the last JSON line.
        return _Ran("==== 1 passed in 9.1s ====\n{\"success\": true}\n")

    monkeypatch.setattr(base.subprocess, "run", run)
    assert beatport._load_in_browser("https://www.beatport.com/top-100") == _PAGE


def test_a_browser_that_fails_says_why(monkeypatch):
    monkeypatch.setattr(base.subprocess, "run",
                        lambda cmd, **kw: _Ran('{"success": false, "error": "SeleniumBase unavailable: nope"}'))
    with pytest.raises(HTTPException) as exc:
        beatport._load_in_browser("https://www.beatport.com/top-100")
    assert exc.value.status_code == 502
    assert "SeleniumBase unavailable" in exc.value.detail


def test_a_browser_that_hangs_times_out(monkeypatch):
    def run(cmd, **kw):
        raise base.subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    monkeypatch.setattr(base.subprocess, "run", run)
    with pytest.raises(HTTPException) as exc:
        beatport._load_in_browser("https://www.beatport.com/top-100")
    assert exc.value.status_code == 504


@pytest.mark.parametrize("og, name", [
    ("10 FAV CHART Chart by yofellas on Beatport | Music Download &amp; Streaming on Beatport",
     "10 FAV CHART Chart by yofellas"),
    ("Deep &amp; Dark | Beatport", "Deep & Dark"),
    ("Just A Name", "Just A Name"),
])
def test_a_chart_is_named_without_the_marketing(og, name):
    page = f'<meta property="og:title" content="{og}">'
    assert beatport._extract_page_title(page, "https://www.beatport.com/chart/x/1") == name
