"""Inline style="..." attributes in the UI only ever go down (review C3).

test_inline_spacing.py keeps inline spacing on the --space-N scale. This is
the other half: an inline style is a rule that style.css cannot see, a skin
cannot override, and the next person cannot reuse, so each file has a ceiling
and new markup reaches for a class instead.

What is allowed to stay inline: values worked out at runtime (a bar's height,
a source's colour) and the style="display:none" that JS toggles through
el.style.display. stats.js, queue.js, watched.js, and artists.js are down to
just those. The other files have not been cleaned yet; their ceilings are
simply today's count, so they cannot get worse while they wait.

Cleaned a file? Lower its number here. The test will not do it for you, and
it will not thank you either, but it will stop the number creeping back.
"""

import pytest

from app_source import ROOT, app_js_files

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

CEILINGS = {
    # Cleaned: only runtime values and display toggles left.
    "stats.js": 5,
    "queue.js": 3,
    "watched.js": 2,
    "artists.js": 3,
    # Not yet cleaned: pinned where they stand.
    "core.js": 10,
    "album-browser.js": 14,
    "search.js": 2,
    "bulk.js": 27,
    "settings.js": 25,
    "index.html": 101,
}


def _count(text):
    return text.count('style="')


def _over_ceiling(name, text):
    count = _count(text)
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
