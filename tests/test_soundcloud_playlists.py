"""SoundCloud playlist responses through the shared Bulk and Watched reader."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ingest.watched_playlists import detect_playlist_platform, fetch_playlist_tracks
from platforms import soundcloud
from platforms.base import read_lengths


LIKES_URL = "https://soundcloud.com/example/likes"


def response(stdout, returncode=0, stderr=""):
    return subprocess.CompletedProcess(["yt-dlp"], returncode, stdout, stderr), False


@pytest.mark.parametrize("stdout", ["null", "[]", "false", '"playlist"', "{}", '{"entries":"no tracks"}', "not JSON"])
def test_soundcloud_likes_returns_a_provider_error_for_an_invalid_read(monkeypatch, stdout):
    monkeypatch.setattr(soundcloud, "run_ytdlp_with_retries", lambda *args, **kwargs: response(stdout, returncode=1))

    with pytest.raises(HTTPException) as exc:
        fetch_playlist_tracks(LIKES_URL, "soundcloud")

    assert exc.value.status_code == 502
    assert "public profile" in exc.value.detail


def test_soundcloud_likes_uses_named_profiles_and_preserves_track_metadata(monkeypatch):
    url = "https://www.soundcloud.com/example/likes/?ref=playlist"
    platform, _ = detect_playlist_platform(url)
    payload = {"title": "Example (Likes)", "entries": [
        {"id": "one", "title": "Song 2", "uploader": "Blur", "duration": 121.6},
        {"id": "set", "title": "A liked set", "uploader": "Someone", "_type": "playlist", "entries": []},
        {"id": "two", "title": "Common People", "uploader": "Pulp", "duration": 333},
    ]}

    def run(cmd, *args, **kwargs):
        assert "--ignore-errors" in cmd
        assert cmd[-1] == url
        return response(json.dumps(payload))

    monkeypatch.setattr(soundcloud, "run_ytdlp_with_retries", run)
    read = fetch_playlist_tracks(url, platform, quick=True)

    assert read.name == "Example (Likes)"
    assert read.tracks == [("Blur", "Song 2"), ("Pulp", "Common People")]
    assert read_lengths(read) == [121.6, 333]
    assert not read.partial and read.warning is None


@pytest.mark.parametrize("returncode, stderr", [(1, ""), (0, "ERROR: One track is unavailable"), (0, "")])
def test_soundcloud_likes_keeps_playable_entries_and_marks_a_partial_read(monkeypatch, returncode, stderr):
    entries = [{"id": "one", "title": "Song 2", "uploader": "Blur", "duration": 121.6}]
    if not returncode and not stderr:
        entries.extend([None, "invalid entry"])
    payload = json.dumps({"entries": entries})
    monkeypatch.setattr(soundcloud, "run_ytdlp_with_retries", lambda *args, **kwargs: response(payload, returncode, stderr))

    read = fetch_playlist_tracks(LIKES_URL, "soundcloud")

    assert read.tracks == [("Blur", "Song 2")]
    assert read_lengths(read) == [121.6]
    assert read.partial and read.warning


def test_soundcloud_account_library_shortcut_asks_for_the_profile_url(monkeypatch):
    url = "https://soundcloud.com/you/likes"
    platform, _ = detect_playlist_platform(url)
    monkeypatch.setattr(soundcloud, "run_ytdlp_with_retries", lambda *args, **kwargs: pytest.fail("No request needed"))

    with pytest.raises(HTTPException) as exc:
        fetch_playlist_tracks(url, platform)

    assert exc.value.status_code == 400
    assert "https://soundcloud.com/PROFILE/likes" in exc.value.detail


def test_soundcloud_likes_reports_a_complete_empty_page(monkeypatch):
    monkeypatch.setattr(soundcloud, "run_ytdlp_with_retries", lambda *args, **kwargs: response('{"entries":[]}'))

    with pytest.raises(HTTPException) as exc:
        fetch_playlist_tracks(LIKES_URL, "soundcloud")

    assert exc.value.status_code == 422
