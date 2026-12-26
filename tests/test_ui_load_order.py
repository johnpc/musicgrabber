"""The web UI's scripts load in an order that works.

static/js/ is one file per tab. Code that runs while a file loads can only use
what earlier files declared, which function hoisting quietly forgave when it
was all one file. These load the scripts in Node against a stub DOM, in
index.html's order, and fail on any error, including in the start-up that
initApp kicks off once everything is in.
"""

import json
import shutil
import subprocess

import pytest

from app_source import ROOT, app_js, app_js_files

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

NODE = shutil.which("node")
PAGE_SCRIPTS = [ROOT / "static" / "release-notes.js", ROOT / "static" / "quips.js"]


def _load(files):
    if not NODE:
        pytest.skip("Node.js is required for the UI load-order check")
    result = subprocess.run(
        [NODE, str(ROOT / "tests" / "ui_load_harness.js"), *(str(f) for f in files)],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_the_ui_scripts_load_in_order_without_errors():
    report = _load(PAGE_SCRIPTS + app_js_files())
    assert report["errors"] == []
    assert report["listeners"] > 100, "the wiring never ran, so the check proved nothing"


def test_the_check_notices_a_file_that_never_arrived():
    """The negative control: a harness that cannot fail passes everything."""
    files = [f for f in app_js_files() if f.name != "watched.js"]
    report = _load(PAGE_SCRIPTS + files)
    assert any("is not defined" in error["message"] for error in report["errors"])


def test_bulk_import_omits_ambiguous_playlist_lengths(tmp_path):
    check = tmp_path / "check-playlist-durations.js"
    check.write_text("""
        const seconds = item => item?.duration_seconds > 0 ? item.duration_seconds : null;
        const rating = item => typeof item?.explicit === 'boolean' ? item.explicit : null;
        const lengths = playlistValuesByLine(
            ['Artist - Track', 'Artist - Other', 'Artist - Track', 'Artist - Track', 'Artist - Other'],
            [200, 180.5, 270, 200, 180.5].map(duration_seconds => ({ duration_seconds })),
            seconds
        );
        if (JSON.stringify(lengths) !== '{"Artist - Other":180.5}') {
            throw new Error('Conflicting durations must not be attached to an editable line');
        }
        if (Object.keys(playlistValuesByLine(['Artist - Other'], [], seconds)).length) {
            throw new Error('Misaligned items must not supply durations');
        }
        // Lyrics ratings ride the same rule: a clean and an explicit copy of
        // one line cannot say which is which, and false is a rating, not a gap.
        const ratings = playlistValuesByLine(
            ['Artist - Track', 'Artist - Clean', 'Artist - Track', 'Artist - Unrated'],
            [{ explicit: true }, { explicit: false }, { explicit: false }, {}],
            rating
        );
        if (JSON.stringify(ratings) !== '{"Artist - Clean":false}') {
            throw new Error('Ratings must keep false and drop conflicting or missing ones');
        }
    """, encoding="utf-8")

    report = _load(PAGE_SCRIPTS + app_js_files() + [check])

    assert report["errors"] == []


def test_boot_comes_last_and_is_what_starts_the_app():
    files = app_js_files()
    assert files[0].name == "core.js" and files[-1].name == "boot.js"
    assert "initApp();" in files[-1].read_text()
    assert "(async function initApp()" not in app_js(), "initApp must wait for boot.js"
