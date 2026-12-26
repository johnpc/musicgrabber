"""Regression guards for the zvu4no provider: its hostname and its search page."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sources import zvu4no


def test_zvu4no_uses_current_site_hostname():
    assert zvu4no._BASE_URL == "https://zvu4it.org"


def test_zvu4no_download_hostname_is_recognised():
    assert zvu4no.is_zvu4no_url("https://data.zvu4it.org/download-track/example.mp3")
    assert zvu4no.is_zvu4no_url("https://h1.zvu4it.org/mp3-download/abc/def/example.mp3")
    assert not zvu4no.is_zvu4no_url("https://data.zvu4no.org/download-track/example.mp3")
    assert not zvu4no.is_zvu4no_url("https://zvu4it.org.example.com/download-track/example.mp3")


def _block(artist: str, title: str, href: str, duration: str = "02:01") -> str:
    """One result as the search page renders it (November 2026), trimmed."""
    return f"""<div class="f-table">
<div class="f-row">
<div class="f-cell f-max"><div class="c-img"><img src="//img.zvu4it.org/img/cover.jpg" alt="{artist}"></div></div>
<div class="f-cell">
<div class="f-row">
<div class="f-cell">
<div class="artist-name"><a href="/tracks/{artist}">{artist}</a></div>
<div class="track-name">{title}</div>
</div>
</div>
<div class="f-row">
<div class="f-cell">
<div class="download-container">
<a class="mp3" href="{href}" title="download mp3" target="_blank">
<div class="download-text">download</div>
</a>
</div>
</div>
</div>
</div>
<div class="f-cell f-max-add">
<div class="time-container">
<div class="time-text">{duration}</div>
</div>
</div>
</div>
</div>
"""


def _search_page(*blocks: str) -> str:
    # The list now ends in a paginator, not the markers the old block pattern
    # waited for, which is how the final result went missing.
    return "<html><body>" + "".join(blocks) + '\n</div>\n\n<div id="site-paginator">1 2 3</div></body></html>'


class _Page:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


def _search(monkeypatch, page: str) -> list[dict]:
    monkeypatch.setattr(zvu4no.httpx, "get", lambda *a, **k: _Page(page))
    return zvu4no.search_zvu4no("Blur Song 2", 50)


NEW_LINK = "//h1.zvu4it.org/mp3-download/3336373437/68309fedfe/Blur%20-%20Song%202.mp3"


def test_search_reads_the_current_download_links(monkeypatch):
    results = _search(monkeypatch, _search_page(_block("Blur", "Song 2", NEW_LINK)))

    assert len(results) == 1
    result = results[0]
    assert result["source_url"] == "https:" + NEW_LINK
    assert (result["channel"], result["title"], result["source"]) == ("Blur", "Song 2", "zvu4no")
    assert result["thumbnail"] == "https://img.zvu4it.org/img/cover.jpg"


def test_search_keeps_the_last_result_on_the_page(monkeypatch):
    results = _search(monkeypatch, _search_page(
        _block("Blur", "Song 2", NEW_LINK),
        _block("Blur", "Song 2 (Live)", "//h1.zvu4it.org/mp3-download/99/68309fedfe/Blur%20-%20Song%202%20Live.mp3", "02:40"),
    ))

    assert sorted(r["title"] for r in results) == ["Song 2", "Song 2 (Live)"]


def test_search_still_reads_the_old_download_links(monkeypatch):
    old = "//data.zvu4it.org/download-track/12345/Blur%20-%20Song%202.mp3"
    results = _search(monkeypatch, _search_page(_block("Blur", "Song 2", old)))

    assert [r["source_url"] for r in results] == ["https:" + old]


def test_search_drops_links_off_the_sites_own_hosts(monkeypatch):
    results = _search(monkeypatch, _search_page(
        _block("Blur", "Song 2", "//h1.zvu4it.org.example.com/mp3-download/1/2/Song%202.mp3"),
        _block("Blur", "Song 2", "//10.0.0.5/mp3-download/1/2/Song%202.mp3"),
        _block("Blur", "Song 2", NEW_LINK),
    ))

    assert [r["source_url"] for r in results] == ["https:" + NEW_LINK]
