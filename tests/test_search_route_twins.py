"""Zarz and Amazon Music finding the same song share one search card.

Both are routes through the same gateway and both say FLAC, so two cards for
one song was a choice with nothing to choose between. Run in Node, because the
grouping is the part that could merge the wrong things.
"""

import shutil
import subprocess

import pytest

from app_source import ROOT

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

JS = (ROOT / "static" / "js" / "search.js").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")


def _run(checks):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the route grouping check")
    grouping = JS[JS.index("const GATEWAY_ROUTES"):JS.index("function routeChips")]
    duration = JS[JS.index("function resultDurationSeconds"):JS.index("async function downloadTrack")]
    prelude = "const assert = require('node:assert/strict');\n"
    result = subprocess.run([node, "-e", prelude + duration + grouping + checks],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_the_same_song_from_both_routes_becomes_one_card_led_by_zarz_on_a_tie():
    _run("""
        const results = [
            {source: 'amazon', channel: 'Daft Punk, Pharrell Williams & Nile Rodgers', title: 'Get Lucky', duration: '6:10', relevance_score: 250},
            {source: 'zarz', channel: 'Daft Punk, Pharrell Williams, Nile Rodgers', title: 'Get Lucky (feat. Pharrell Williams and Nile Rodgers)', duration: '6:09', relevance_score: 250},
            {source: 'jiosaavn', channel: 'Daft Punk', title: 'Get Lucky', duration: '6:10', relevance_score: 240},
        ];
        const {primaries, twins} = findRouteTwins(results);
        assert.deepEqual([...primaries.entries()], [[1, [0]]]);
        assert.deepEqual([...twins], [0]);
    """)


def test_a_higher_score_leads_and_other_versions_stay_apart():
    _run("""
        const results = [
            {source: 'amazon', channel: 'Radiohead', title: 'Weird Fishes / Arpeggi', duration: '5:18', relevance_score: 260},
            {source: 'zarz', channel: 'Radiohead', title: 'Weird Fishes / Arpeggi', duration: '5:18', relevance_score: 250},
            {source: 'zarz', channel: 'Daft Punk', title: 'Get Lucky (Radio Edit)', duration: '4:08', relevance_score: 250},
            {source: 'amazon', channel: 'Daft Punk', title: 'Get Lucky (Radio Edit)', duration: '6:10', relevance_score: 250},
            {source: 'zarz', channel: 'Lianne La Havas', title: 'Weird Fishes', duration: '5:55', relevance_score: 210},
            {source: 'amazon', channel: 'Lianne La Havas', title: 'Weird Fishes', duration: '', relevance_score: 210},
        ];
        const {primaries, twins} = findRouteTwins(results);
        // Amazon leads Radiohead on score; the radio edit differs by two
        // minutes; a missing length is never a match.
        assert.deepEqual([...primaries.entries()], [[0, [1]]]);
        assert.deepEqual([...twins], [1]);
    """)


def test_two_results_from_one_route_never_merge():
    _run("""
        const results = [
            {source: 'amazon', channel: 'Radiohead', title: 'Weird Fishes / Arpeggi', duration: '5:18', relevance_score: 250},
            {source: 'amazon', channel: 'Radiohead', title: 'Weird Fishes / Arpeggi', duration: '5:18', relevance_score: 250},
        ];
        assert.equal(findRouteTwins(results).twins.size, 0);
    """)


def test_twins_keep_their_index_and_the_chip_downloads_them():
    render = JS[JS.index("function renderResults(results)"):JS.index("function resultDurationSeconds")]
    assert "if (routes.twins.has(index)) return '';" in render
    assert "routeChips(results, routes.primaries.get(index))" in render
    assert "downloadTrack(twin, item)" in render
    assert ".source-badge.route-alt" in CSS
