"""A YouTube link pasted into Tracks: the video itself, and the song to search for."""

import json
from types import SimpleNamespace

import pytest

from sources import youtube


@pytest.mark.parametrize("link", [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
    "https://www.youtube.com/watch?feature=share&v=dQw4w9WgXcQ",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1234567890",
    "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://music.youtube.com/watch?v=dQw4w9WgXcQ&si=abc",
    "https://youtu.be/dQw4w9WgXcQ",
    "https://youtu.be/dQw4w9WgXcQ?si=xyz",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ",
    "  https://youtu.be/dQw4w9WgXcQ  ",
])
def test_video_links_are_recognised(link):
    match = youtube._VIDEO_LINK.fullmatch(link.strip())
    assert match and match.group(1) == "dQw4w9WgXcQ"


@pytest.mark.parametrize("text", [
    "Rick Astley - Never Gonna Give You Up",
    "https://www.youtube.com/playlist?list=PL1234567890",
    "https://www.youtube.com/@RickAstleyYT",
    "https://example.com/watch?v=dQw4w9WgXcQ",
    "https://youtu.be/short",
])
def test_anything_else_is_not_claimed_and_costs_no_request(monkeypatch, text):
    monkeypatch.setattr(youtube, "run_ytdlp_with_retries", lambda *a, **k: pytest.fail("no yt-dlp call"))
    assert youtube.resolve_link(text) is None


@pytest.mark.parametrize("data, expected", [
    # YouTube Music's own tags win
    ({"artist": "Rick Astley", "track": "Never Gonna Give You Up", "title": "whatever", "channel": "x"},
     "Rick Astley - Never Gonna Give You Up"),
    ({"artist": "Daft Punk, Pharrell Williams", "track": "Get Lucky", "title": "x"}, "Daft Punk - Get Lucky"),
    # then the title, once the official-video noise is off
    ({"title": "Rick Astley - Never Gonna Give You Up (Official Music Video)", "channel": "Rick Astley"},
     "Rick Astley - Never Gonna Give You Up"),
    # then the channel for the artist, minus its branding
    ({"title": "Never Gonna Give You Up", "channel": "RickAstleyVEVO"}, "RickAstley - Never Gonna Give You Up"),
    ({"title": "Get Lucky", "channel": "Daft Punk - Topic"}, "Daft Punk - Get Lucky"),
])
def test_the_song_to_search_for(data, expected):
    assert youtube._link_search_text(data) == expected


def test_a_link_is_answered_with_that_video_and_the_song(monkeypatch):
    video = {"id": "dQw4w9WgXcQ", "title": "Rick Astley - Never Gonna Give You Up (Official Video)",
             "channel": "Rick Astley", "duration": 213,
             "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}
    seen = {}

    def fake_run(cmd, timeout, operation=""):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout=json.dumps(video) + "\n", stderr=""), False

    monkeypatch.setattr(youtube, "run_ytdlp_with_retries", fake_run)
    [result] = youtube.resolve_link("https://youtu.be/dQw4w9WgXcQ?si=share")
    assert result["video_id"] == "dQw4w9WgXcQ" and result["source"] == "youtube"
    assert result["search_also"] == "Rick Astley - Never Gonna Give You Up"
    assert "--no-playlist" in seen["cmd"]
    assert seen["cmd"][-1] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "the share link's tracking is dropped"


def test_an_unreadable_video_is_claimed_but_empty(monkeypatch):
    monkeypatch.setattr(youtube, "run_ytdlp_with_retries",
                        lambda *a, **k: (SimpleNamespace(returncode=1, stdout="", stderr="Private video"), False))
    assert youtube.resolve_link("https://youtu.be/dQw4w9WgXcQ") == []


def test_youtube_registers_the_link_reader():
    assert youtube.SOURCE.resolve_link is youtube.resolve_link
