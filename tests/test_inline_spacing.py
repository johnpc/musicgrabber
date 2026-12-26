"""Inline spacing in the UI's JavaScript stays on the --space-N scale.

style.css has used var(--space-N) for margin, padding, and gap since the
October overhaul. The template literals in static/js/ caught up later (review
C3). This keeps them caught up: a raw 14px in an inline style fails here
rather than surviving until someone squints at a screenshot.

1px is allowed, because a 1px optical nudge is not a spacing decision. The
boot panel's <style> block in index.html is not checked; it paints before
style.css exists, so it cannot lean on the scale.
"""

import re

import pytest

from app_source import ROOT, app_js_files

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

# A margin/padding/gap declaration in a style string: `padding: 6px 12px`.
DECLARATION = re.compile(r"\b(?:margin|padding|gap)[a-zA-Z-]*\s*:\s*([^;'\"`}]*)")
# The same thing set from script: `el.style.marginTop = '8px'`.
ASSIGNMENT = re.compile(
    r"\.style\.(?:margin|padding|gap|rowGap|columnGap)[A-Za-z]*\s*=\s*['\"`]([^'\"`]*)"
)
RAW_LENGTH = re.compile(r"(?<![\w.-])(\d+(?:\.\d+)?(?:px|rem|em))(?!\w)")
ALLOWED = {"1px"}


def _raw_lengths(path, text):
    found = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for pattern in (DECLARATION, ASSIGNMENT):
            for match in pattern.finditer(line):
                for length in RAW_LENGTH.findall(match.group(1)):
                    if length not in ALLOWED:
                        found.append(f"{path.relative_to(ROOT)}:{line_no}: {match.group(0).strip()}")
    return found


def test_js_templates_use_the_spacing_scale():
    offenders = []
    for path in app_js_files():
        offenders += _raw_lengths(path, path.read_text(encoding="utf-8"))
    assert not offenders, "Raw spacing in JS, use var(--space-N):\n" + "\n".join(offenders)


def test_index_html_inline_styles_use_the_spacing_scale():
    path = ROOT / "static" / "index.html"
    html = path.read_text(encoding="utf-8")
    # Blank the boot panel's <style> block but keep its newlines, so the
    # reported line numbers still match the file.
    html = re.sub(r"<style>.*?</style>", lambda m: "\n" * m.group(0).count("\n"), html, flags=re.S)
    offenders = _raw_lengths(path, html)
    assert not offenders, "Raw spacing in index.html, use var(--space-N):\n" + "\n".join(offenders)


def test_the_guard_actually_catches_something():
    # A guard that never fires looks identical to one that works.
    sample = "<div style=\"padding: 14px; margin-top:var(--space-2); border: 1px solid\">\n" \
             "el.style.marginTop = '8px';\n" \
             "<span style=\"padding:1px var(--space-1-5)\">"
    found = _raw_lengths(ROOT / "static" / "sample.js", sample)
    assert len(found) == 2
    assert ":1:" in found[0] and ":2:" in found[1]
