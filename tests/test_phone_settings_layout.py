"""The Settings and Watched layout on a phone stays readable.

Three things went wrong at 360px and none of them threw an error, which is
how they lasted: the five Settings pills wrapped into a ragged 3 + 2, the
placeholders in the inside-button inputs were cut off mid-word,
and a long label beside a toggle squeezed the toggle's track to nothing.

The album browser tests cover a workflow. These layout tests read the stylesheet
and the page, like test_inline_spacing.py, to check the relevant rules and
make sure their spacing values still agree.
"""

import re
from html.parser import HTMLParser

import pytest

from app_source import ROOT

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

# How many characters of placeholder fit beside the compact phone button at
# 360px, the narrowest iPhone. Measured by eye rather than derived, so keep a
# little in hand.
PLACEHOLDER_LIMIT = 20


def _css() -> str:
    text = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def _blocks(css: str, query: str) -> list[str]:
    """The body of every `@media (<query>) { ... }` in the stylesheet."""
    found = []
    for match in re.finditer(r"@media \(" + re.escape(query) + r"\)\s*\{", css):
        depth, start = 1, match.end()
        for index in range(start, len(css)):
            depth += {"{": 1, "}": -1}.get(css[index], 0)
            if depth == 0:
                found.append(css[start:index])
                break
    return found


def _block_with(css: str, query: str, needle: str) -> str:
    blocks = [block for block in _blocks(css, query) if needle in block]
    assert blocks, f"No @media ({query}) block mentions {needle}"
    return blocks[0]


def _rule(css: str, selector: str) -> str:
    """The declarations of the rule whose selector list ends with `selector`."""
    match = re.search(r"(?:^|[\s,}])" + re.escape(selector) + r"\s*\{([^{}]*)\}", css)
    assert match, f"No rule for {selector}"
    return match.group(1)


def _px(css: str, name: str) -> int:
    match = re.search(r"^\s*" + re.escape(name) + r":\s*(\d+)px", css, flags=re.M)
    assert match, f"{name} is not set in px"
    return int(match.group(1))


def test_a_long_label_cannot_squeeze_its_toggle():
    css = _css()
    assert re.search(r"flex:\s*none|flex-shrink:\s*0", _rule(css, ".toggle-switch"))
    assert "column-gap: var(--space-3)" in _rule(css, ".settings-label")


def test_the_five_settings_pills_wrap_as_a_balanced_grid_on_a_phone():
    block = _block_with(_css(), "max-width: 560px", "#settingsModePills")
    group = _rule(block, "#settingsModePills")
    assert "display: grid" in group
    assert "repeat(6, 1fr)" in group
    # Three on the top row, two on the bottom, so spans of 2 and 3 in six columns.
    assert "grid-column: span 2" in _rule(block, "#settingsModePills .pill:nth-child(-n+3)")
    assert "grid-column: span 3" in _rule(block, "#settingsModePills .pill:nth-child(n+4):nth-child(-n+5)")


def test_the_settings_pill_grid_still_matches_the_number_of_pills():
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    group = re.search(r'id="settingsModePills".*?</div>', html, flags=re.S)
    assert group, "settingsModePills has gone missing"
    pills = re.findall(r'<button[^>]*class="pill[ "]', group.group(0))
    assert len(pills) == 5, (
        "The phone grid in style.css is built for five Settings pills (spans of 2, 2, 2, 3, 3). "
        "Changed the number? Change the spans."
    )


def test_inside_button_inputs_reserve_only_what_their_button_can_take_on_a_phone():
    css = _css()
    base_button = _rule(css, ".input-action > .input-action-btn")
    base_input = _rule(css, ".input-action > select")
    block = _block_with(css, "max-width: 480px", ".input-action")

    cap = _px(_rule(block, ".input-action"), "--input-action-btn-max")
    reserve = cap + _px(css, "--space-3")
    offset = _px(base_button, "right")

    # The button's own cap, the 8px it sits in from the edge, and a gap to the text.
    assert "max-width: var(--input-action-btn-max)" in _rule(block, ".input-action > .input-action-btn")
    reserve_rule = _rule(block, ".input-action > select")
    assert "calc(var(--input-action-btn-max) + var(--space-3))" in reserve_rule
    assert reserve >= cap + offset + _px(css, "--space-1")
    assert reserve < _px(base_input, "padding-right"), "A phone should reserve less than a desktop"


def test_inside_button_class_is_only_styled_inside_its_input():
    """The Settings Show/Clear icons once borrowed .input-action-btn for a bare
    34px rule, and every inside-button on every tab shrank to match: "Find
    Artist" became "nd Art". Anything styling the class must go through
    .input-action, or take a name of its own."""
    selectors = [
        selector.strip()
        for head in re.findall(r"([^{}]+)\{", _css())
        for selector in head.split(",")
        if re.search(r"\.input-action-btn\b", selector)
    ]
    assert selectors, ".input-action-btn has gone missing from style.css"
    stray = [selector for selector in selectors if ".input-action >" not in selector]
    assert not stray, f"These style .input-action-btn outside an .input-action wrapper: {stray}"


class _InsideButtonInputs(HTMLParser):
    """Placeholders of the inputs sitting inside an .input-action, anywhere on the page."""

    def __init__(self):
        super().__init__()
        self.stack: list[bool] = []  # is an .input-action, per open <div>
        self.found: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div":
            self.stack.append("input-action" in (attrs.get("class") or "").split())
        elif tag == "input" and self.stack and self.stack[-1]:
            self.found.append(attrs.get("placeholder") or "")

    def handle_endtag(self, tag):
        if tag == "div" and self.stack:
            self.stack.pop()


def _inside_button_placeholders(html: str) -> list[str]:
    parser = _InsideButtonInputs()
    parser.feed(html)
    return parser.found


def test_inside_button_placeholders_fit_beside_their_button_on_a_phone():
    """Watched was fixed first; Bulk Import's 65-character placeholder and
    Artists' "Recommend based on..." were still losing their ends at 360px."""
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    placeholders = _inside_button_placeholders(html)
    # Watched's five (Playlist URL, ListenBrainz user, M3U name, Retag folder and
    # release), plus Bulk Import's URL and Artists' Find Similar at the least.
    assert len(placeholders) >= 7, f"Expected every inside-button input, found {placeholders}"
    too_long = [text for text in placeholders if len(text) > PLACEHOLDER_LIMIT]
    assert not too_long, (
        f"Inside-button placeholders over {PLACEHOLDER_LIMIT} characters get cut off on a phone: "
        f"{too_long}. Shorten them; anything longer belongs in the paragraph above the field."
    )


def test_the_placeholder_guard_actually_catches_something():
    # A guard that never fires looks identical to one that works.
    sample = (
        '<div class="input-action"><input placeholder="Short"></div>'
        '<div class="input-action"><input placeholder="Playlist URL (Spotify, YouTube, Apple Music and more)"></div>'
        '<div class="settings-row"><input placeholder="No button beside it, so room to ramble"></div>'
    )
    found = _inside_button_placeholders(sample)
    assert found == ["Short", "Playlist URL (Spotify, YouTube, Apple Music and more)"]
    assert [text for text in found if len(text) > PLACEHOLDER_LIMIT] == [found[1]]
