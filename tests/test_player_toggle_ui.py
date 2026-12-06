"""The Show the player setting: a toggle in Settings, and a headphones button that can go."""

import re

import pytest

from app_source import ROOT, app_js

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
JS = app_js()


def test_the_toggle_sits_above_winamp_and_is_wired_to_the_setting():
    assert HTML.index('id="settingPlayerEnabled"') < HTML.index('id="settingPlayerWinamp"')
    assert re.search(r"'player_enabled':\s*'settingPlayerEnabled'", JS)


def test_config_and_save_both_apply_the_choice():
    assert "applyPlayerEnabled(config.player_enabled)" in JS
    assert "applyPlayerEnabled(value)" in JS


def test_hidden_wins_over_the_phone_menus_display_flex():
    assert re.search(r"#playerLaunch\[hidden\]", CSS)
