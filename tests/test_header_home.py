"""The header's logo and name go home: an empty Tracks tab, as if just arrived.

Karl asked for it (AM-4J4B #57). The live behaviour (abandoned searches stay
abandoned, the Search button comes back) was checked in a browser; these keep
the wiring from quietly coming apart.
"""

import re

import pytest

from app_source import ROOT, app_js

pytestmark = pytest.mark.ui

HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")


def test_the_logo_and_name_are_one_home_link():
    header = re.search(r"<header>(.*?)</header>", HTML, re.S).group(1)
    link = re.search(r'<a [^>]*class="header-home"[^>]*>(.*?)</a>', header, re.S)
    assert link, "the logo and title are no longer wrapped in .header-home"
    assert 'data-ui-click="goHome"' in link.group(0)
    assert 'class="logo"' in link.group(1) and "<h1>" in link.group(1)


def test_go_home_opens_tracks_and_resets_the_search():
    js = app_js()
    action = re.search(r"goHome: function\(event, args\) \{(.*?)\n            \},", js, re.S)
    assert action, "goHome is missing from the UI action allowlist"
    assert 'data-tab="results"' in action.group(1)
    assert "resetSearch()" in action.group(1)


def test_reset_abandons_a_running_search_and_frees_the_button():
    js = app_js()
    body = re.search(r"function resetSearch\(\) \{(.*?)\n        \}", js, re.S).group(1)
    assert "currentSearchToken++" in body, "a running search would land after the reset"
    assert "searchInput.value = ''" in body
    assert "resultsTab.innerHTML = ''" in body
    assert "searchBtn.disabled = false" in body
