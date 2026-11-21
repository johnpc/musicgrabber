"""Inline style="..." attributes in the UI only ever go down (review C3).

test_inline_spacing.py keeps inline spacing on the --space-N scale. This is
the other half: an inline style is a rule that style.css cannot see, a skin
cannot override, and the next person cannot reuse, so each file has a ceiling
and new markup reaches for a class instead.

What is allowed to stay inline: values worked out at runtime (a bar's width,
a source's colour) and the style="display:none" that JS toggles through
el.style.display. All 99 inline styles in index.html are display toggles.

Made one of those go away? Lower its number here. The test will not do it for
you, and it will not thank you either, but it will stop the number creeping
back.
"""

import re
from html.parser import HTMLParser

import pytest

from app_source import ROOT, app_js_files

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

CEILINGS = {
    # Only runtime values and display toggles left, everywhere.
    "stats.js": 5,
    "queue.js": 3,
    "watched.js": 2,
    "artists.js": 3,
    "bulk.js": 2,
    "album-browser.js": 10,
    "index.html": 99,
    # Clean as a whistle; anything here is new.
    "core.js": 0,
    "search.js": 0,
    "settings.js": 0,
}


class _InlineStyles(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = []

    def handle_starttag(self, tag, attrs):
        self.values.extend(value for name, value in attrs if name == "style")


def _html_styles(text):
    parser = _InlineStyles()
    parser.feed(text)
    return parser.values


def _over_ceiling(name, text):
    count = len(_html_styles(text)) if name == "index.html" else text.count('style="')
    ceiling = CEILINGS.get(name, 0)
    if count > ceiling:
        return f"{name}: {count} inline styles, ceiling {ceiling}"
    return None


def test_inline_styles_do_not_creep_back():
    paths = app_js_files() + [ROOT / "static" / "index.html"]
    offenders = [o for p in paths if (o := _over_ceiling(p.name, p.read_text(encoding="utf-8")))]
    assert not offenders, (
        "New inline style=\"...\" attributes; give them a class in style.css:\n"
        + "\n".join(offenders)
    )


# The whole of a style attribute that is nothing but a display toggle.
DISPLAY_TOGGLE = re.compile(r"\s*display\s*:\s*none\s*;?\s*", re.IGNORECASE)


def test_index_html_keeps_only_display_toggles():
    # 99 is a lot to take on trust, so check what they are. A margin tucked in
    # beside a display:none is exactly how the quality rows got in.
    text = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    extras = [value for value in _html_styles(text) if not DISPLAY_TOGGLE.fullmatch(value or "")]
    assert not extras, f"index.html inline styles that are not a display toggle: {extras}"


def test_every_ceiling_names_a_real_file():
    # A renamed file would otherwise leave a stale entry and slip the guard.
    names = {p.name for p in app_js_files()} | {"index.html"}
    assert set(CEILINGS) <= names, f"Ceilings for files that no longer load: {set(CEILINGS) - names}"


def test_the_guard_actually_catches_something():
    # A guard that never fires looks identical to one that works.
    sample = '<div style="display:none;"></div>' * (CEILINGS["watched.js"] + 1)
    assert _over_ceiling("watched.js", sample)
    assert _over_ceiling("brand-new.js", '<span style="color:red">')
    assert _over_ceiling("watched.js", '<span class="tone-bad">') is None

    html = "<div STYLE = 'display:none;margin:0'></div><span style=display:none></span>"
    assert _over_ceiling("index.html", html * CEILINGS["index.html"])
    assert _html_styles(html) == ["display:none;margin:0", "display:none"]
