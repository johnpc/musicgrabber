"""A YouTube video link typed into Tracks searches there (GitLab #120).

Before this, search.js sent every URL that was not a Tidal or Amazon track to Bulk
Import before the search could see it, so the server side worked and the box did
not. Checked without a browser: the classifier runs in Node.
"""

import json
import re
import shutil
import subprocess

import pytest

from app_source import ROOT
from core.constants import LONGFORM_SPLIT_THRESHOLD_SECONDS
from sources import youtube

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

JS = (ROOT / "static" / "js" / "search.js").read_text(encoding="utf-8")
BULK = (ROOT / "static" / "js" / "bulk.js").read_text(encoding="utf-8")

VIDEOS = [
    "https://www.youtube.com/watch?v=x1o2NuPWRCg",
    "https://youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
    "https://www.youtube.com/watch?feature=share&v=dQw4w9WgXcQ",
    "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://music.youtube.com/watch?v=dQw4w9WgXcQ&si=abc",
    "https://youtu.be/dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ?si=xyz",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ",
]
# Bulk Import keeps these: playlist shares (even ones opening on a video), and
# anything that is not a single video.
NOT_VIDEOS = [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1234567890",
    "https://youtu.be/dQw4w9WgXcQ?list=PL1234567890",
    "https://www.youtube.com/playlist?list=PL1234567890",
    "https://music.youtube.com/browse/MPREb_abcdefghijk",
    "https://www.youtube.com/@RickAstleyYT",
    "https://example.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be/short",
]


def _classify(links):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the browser link check")
    code = JS[JS.index("const YOUTUBE_VIDEO_LINK"):JS.index("async function search()")]
    code += f"\nconsole.log(JSON.stringify({json.dumps(links)}.map(isSearchableTrackLink)));"
    result = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_single_videos_stay_in_tracks_and_the_rest_go_to_bulk():
    assert _classify(VIDEOS) == [True] * len(VIDEOS)
    assert _classify(NOT_VIDEOS) == [False] * len(NOT_VIDEOS)


def test_the_browser_and_the_server_agree_on_what_a_video_link_is():
    """Every link the box keeps, the YouTube source must claim, or Tracks searches
    for a URL as if it were a song title."""
    for link in VIDEOS:
        assert youtube._VIDEO_LINK.fullmatch(link), link


def test_a_long_video_is_offered_to_bulk_import_for_splitting():
    assert f"LONGFORM_SPLIT_THRESHOLD_SECONDS = {LONGFORM_SPLIT_THRESHOLD_SECONDS};" in JS
    start = JS[JS.index("case 'start':"):JS.index("case 'source':")]
    assert re.search(r"resultDurationSeconds\(linked\.duration\).*>= LONGFORM_SPLIT_THRESHOLD_SECONDS", start, re.S)
    assert "offerLongformSplit(query)" in start and "currentSearchToken++" in start


def test_the_offer_cannot_bounce_the_link_back_to_tracks():
    """Bulk Import sends single-track links to Tracks, and Tracks sent long ones to
    Bulk Import: the first cut of this restarted the search every three seconds,
    for ever. The offer only detects and shows the panel; it routes nothing."""
    start = JS[JS.index("case 'start':"):JS.index("case 'source':")]
    assert "sendLinkToBulk" not in start and "fetchSpotifyPlaylist" not in start
    offer = BULK[BULK.index("async function offerLongformSplit"):BULK.index("function playlistDurationsByLine")]
    assert "tryLongformDetect(url)" in offer
    for router in ("fetchSpotifyPlaylist", "search(", "setSearchValue", "isSearchableTrackLink"):
        assert router not in offer, router


def test_bulk_import_spots_every_kind_of_long_video_link():
    """youtu.be and m. links reach the split check too, not just youtube.com/watch."""
    fetch = BULK[BULK.index("async function fetchSpotifyPlaylist"):]
    check = fetch[:fetch.index("tryLongformDetect(url)")]
    assert "isYoutubeVideoLink(url)" in check
