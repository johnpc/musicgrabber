"""The Manage tab (GitLab #122): the old Queue tab, now holding everything that
looks after files already on disk.

Inside it is still data-tab="queue" and #queueTabContainer, so links, the Stats
"failed" shortcut and the phone menu keep working. Playlists (M3U files) and
Retag moved over from Watched; Trash is called the Bin.
"""

import re

import pytest

from app_source import ROOT, app_js

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
JS = app_js()


def _between(text, start, end):
    return text[text.index(start):text.index(end, text.index(start))]


MANAGE = _between(HTML, 'id="queueTabContainer"', 'id="statsTabContainer"')
WATCHED = _between(HTML, 'id="watchedTabContainer"', 'id="queueTabContainer"')


def test_the_tab_is_called_manage_but_keeps_its_old_name_inside():
    assert re.search(r'<button class="tab" data-tab="queue">.*?Manage</button>', HTML)
    assert ">Queue</button>" not in HTML


def test_manage_pills_in_order_with_the_file_tools_kept_from_peons():
    pills = re.findall(r'<button type="button" class="pill([^"]*)" data-value="([^"]+)">([^<]+)</button>',
                       _between(MANAGE, 'id="queueModePills"', "pill-indicator"))
    assert [(value, label) for _, value, label in pills] == [
        ("queue", "Download Queue"), ("library", "Library"), ("m3u", "Playlists"), ("retag", "Retag"),
        ("downloadable", "Save to Device"), ("trash", "Bin"),
    ]
    for classes, value, _ in pills:
        assert ("peon-hide" in classes) == (value in ("library", "m3u", "retag")), value


def test_playlists_and_retag_moved_house_whole():
    for panel in ('id="m3uFilesPanel"', 'id="retagPanel"', 'id="m3uRefreshBtn"'):
        assert panel in MANAGE and panel not in WATCHED, panel
    assert 'data-value="m3u"' not in WATCHED and 'data-value="retag"' not in WATCHED


def test_manage_loads_them_and_watched_no_longer_does():
    load = _between(JS, "function loadQueueMode()", "function scheduleQueuePoll()")
    assert "queueMode === 'm3u'" in load and "loadM3uFiles()" in load
    assert "queueMode === 'retag'" in load and "loadRetagMode()" in load
    watched = _between(JS, "function loadWatchedMode(mode)", "function setWatchedMode(mode)")
    assert "loadM3uFiles" not in watched and "loadRetagMode" not in watched


def test_a_peon_sat_on_a_hidden_manage_pill_is_sent_to_the_queue():
    assert re.search(r"#queueModePills \.pill\.peon-hide\[data-value=\"\$\{queueMode\}\"\]", JS)


def test_the_bin_is_called_the_bin():
    assert 'id="emptyTrashBtn">Empty Bin</button>' in MANAGE
    assert "Trash" not in re.sub(r'id="[^"]*"|data-[a-z-]+="[^"]*"|<!--.*?-->', "", MANAGE, flags=re.S)
