"""Retag's album and pressing dropdowns, driven in a real browser with canned answers."""

from contextlib import closing

import pytest

from app_source import ROOT
from test_touch_layout_ui import _open, browser  # noqa: F401  (the fixture)

pytestmark = pytest.mark.ui

PRESSINGS = [
    {"release_mbid": "deluxe", "title": "Meteora", "artist": "Linkin Park", "date": "2023-04-07", "country": "US",
     "formats": ["CD", "CD"], "track_count": 24, "audio_track_count": 24, "labels": ["Warner"], "catalogue_numbers": ["W1"],
     "status": "Official", "disambiguation": "20th anniversary"},
    {"release_mbid": "cd", "title": "Meteora", "artist": "Linkin Park", "date": "2003-03-25", "country": "US",
     "formats": ["CD"], "track_count": 13, "audio_track_count": 13, "labels": ["Warner"], "catalogue_numbers": ["48186-2"],
     "status": "Official", "disambiguation": ""},
    {"release_mbid": "promo", "title": "Meteora <promo>", "artist": "Linkin Park", "date": "", "country": "",
     "formats": ["CD", "DVD-Video"], "track_count": 14, "audio_track_count": 13, "labels": [], "catalogue_numbers": [],
     "status": "Promotion", "disambiguation": ""},
]


def _slice(name, start, end):
    js = (ROOT / "static/js" / name).read_text(encoding="utf-8")
    return js[js.index(start):js.index(end)]


def _retag(browser, size="phone-portrait", files=13, file=""):  # noqa: F811
    page = _open(browser, size, "index.html")
    core = (ROOT / "static/js/core.js").read_text(encoding="utf-8")
    lines = [line for line in core.splitlines() if line.strip().startswith(("loadRetagGroup:", "selectRetagPressing:"))]
    page.add_script_tag(content=f"""
        window.asked = []; window.previews = [];
        const escapeHtml = t => {{ const d = document.createElement('div'); d.textContent = t ?? ''; return d.innerHTML; }};
        const escapeAttr = t => escapeHtml(t).replace(/"/g, '&quot;');
        const retagState = {{ file: {file!r}, files: Array({files}).fill({{}}), selected: [], pressings: [], releaseMbid: '', lookupSeq: 0 }};
        const _clearRetagPreview = () => {{ retagState.releaseMbid = ''; }};
        const previewRetag = async () => {{ previews.push(retagState.releaseMbid); }};
        const apiFetch = async url => {{ asked.push(url); return {{ ok: true, json: async () => window.answer }}; }};
        const uiActions = {{ {' '.join(lines)} }};
        {_slice("core.js", "function uiAction(", "// These two events do not bubble")}
        {_slice("watched.js", "// Popular albums have dozens", "function setRetagPolicy(")}
    """)
    page.evaluate("""() => {
        document.querySelectorAll('.mode-panel').forEach(p => p.classList.add('mode-hidden'));
        for (let el = document.getElementById('retagReleaseStep'); el && el !== document.body; el = el.parentElement) {
            el.hidden = false; el.classList.remove('mode-hidden'); el.style.display = 'block';
        }
    }""")
    page.evaluate("answer => { window.answer = answer; }", {"pressings": PRESSINGS})
    return page


def test_choosing_an_album_then_a_pressing(browser):  # noqa: F811
    with closing(_retag(browser)) as page:
        page.evaluate("_renderRetagGroups([{release_group_mbid: 'g1', text: 'Meteora'}, {release_group_mbid: 'g2', text: 'Live'}], 'Which album is it?')")
        page.select_option("#retagGroupSelect", "g1")
        page.wait_for_selector("#retagPressingSelect")
        assert page.evaluate("asked") == ["/api/retag/pressings?release_group=g1"]
        assert page.evaluate("previews") == []
        assert page.locator("#retagPressingDetail").is_hidden()

        groups = page.locator("#retagPressingSelect optgroup")
        assert groups.nth(0).get_attribute("label") == "Same number of tracks as your folder"
        assert groups.nth(0).locator("option").evaluate_all("els => els.map(e => e.value)") == ["cd", "promo"]
        assert groups.nth(1).locator("option").evaluate_all("els => els.map(e => e.value)") == ["deluxe"]
        assert "Meteora <promo>" in groups.nth(0).locator("option").nth(1).text_content()

        page.select_option("#retagPressingSelect", "cd")
        assert page.evaluate("previews") == ["cd"]
        assert page.locator("#retagPressingDetail").text_content() == \
            "Meteora by Linkin Park · 2003-03-25 · US · CD · 13 tracks · Warner 48186-2"
        select, step = page.locator("#retagPressingSelect").bounding_box(), page.locator("#retagReleaseStep").bounding_box()
        assert select["x"] + select["width"] <= step["x"] + step["width"]


def test_a_bonus_track_still_finds_the_original_not_the_dvd(browser):  # noqa: F811
    # Meteora with My December added: 14 files, and the only 14-track pressings are 13 songs and a DVD.
    with closing(_retag(browser, files=14)) as page:
        page.evaluate("loadRetagPressings({url: 'x'})")
        likely = page.locator("#retagPressingSelect optgroup").nth(0)
        assert likely.get_attribute("label") == "Closest to your folder"
        assert likely.locator("option").evaluate_all("els => els.map(e => e.value)") == ["cd", "promo"]
        assert "13 audio tracks, 14 in all" in likely.locator("option").nth(1).text_content()


def test_a_folder_smaller_than_every_pressing_gets_a_plain_list(browser):  # noqa: F811
    with closing(_retag(browser, files=5)) as page:
        page.evaluate("loadRetagPressings({url: 'x'})")
        assert page.locator("#retagPressingSelect optgroup").count() == 0
        assert page.locator("#retagPressingSelect option").count() == 4


def test_a_release_already_in_the_tags_arrives_chosen(browser):  # noqa: F811
    with closing(_retag(browser)) as page:
        page.evaluate("answer.selected_release_mbid = 'deluxe'")
        page.evaluate("loadRetagPressings({url: 'x'})")
        assert page.locator("#retagPressingSelect").input_value() == "deluxe"
        assert page.evaluate("previews") == ["deluxe"]
        assert "20th anniversary" in page.locator("#retagPressingDetail").text_content()


def test_one_file_has_no_track_count_to_go_by(browser):  # noqa: F811
    with closing(_retag(browser, file="song.mp3")) as page:
        page.evaluate("loadRetagPressings({url: 'x'})")
        assert page.locator("#retagPressingSelect option").count() == 4
        assert page.locator("#retagPressingSelect optgroup").count() == 0
