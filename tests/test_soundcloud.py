"""Tests for the SoundCloud source: its own search, and leaving out what cannot be downloaded."""

import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sources import soundcloud

PLAIN = [("hls", "aac_160k"), ("hls", "aac_96k"), ("hls", "abr_sq")]
# What api-v2 listed for Daft Punk's own "Around the World" on 2026-11-02.
DRM = [
    ("cbc-encrypted-hls", "aac_160k"), ("cbc-encrypted-hls", "aac_96k"),
    ("ctr-encrypted-hls", "aac_160k"), ("ctr-encrypted-hls", "aac_96k"),
]


def _track(title="Around the World", user="Daft Punk", transcodings=PLAIN, snipped=False,
           track_id=254112221, artwork="https://i1.sndcdn.com/artworks-abc123-large.jpg"):
    return {
        "kind": "track",
        "id": track_id,
        "title": title,
        "duration": 429579,
        "playback_count": 2203911,
        "permalink_url": f"https://soundcloud.com/{user.lower().replace(' ', '')}/{track_id}",
        "artwork_url": artwork,
        "user": {"username": user, "avatar_url": "https://i1.sndcdn.com/avatars-xyz-large.jpg"},
        "media": {"transcodings": [
            {"preset": preset, "snipped": snipped, "format": {"protocol": protocol}}
            for protocol, preset in transcodings
        ]},
    }


@pytest.fixture(autouse=True)
def fresh_client_id(monkeypatch):
    monkeypatch.setattr(soundcloud, "_client_id", "")
    monkeypatch.setattr(soundcloud.soundcloud_drm, "available", lambda: False)


def test_plain_hls_is_downloadable():
    assert soundcloud._downloadable(_track())


def test_aes_hls_is_downloadable():
    # Plain AES-128 HLS is not DRM; yt-dlp decrypts it with the key the playlist names.
    assert soundcloud._downloadable(_track(transcodings=[("encrypted-hls", "mp3_0_0")]))


def test_drm_only_is_not():
    assert not soundcloud._downloadable(_track(transcodings=DRM))


def test_a_go_plus_snippet_is_not():
    assert not soundcloud._downloadable(_track(snipped=True))


def test_a_track_with_no_streams_is_not():
    assert not soundcloud._downloadable(_track(transcodings=[]))


def test_search_leaves_out_drm_and_shapes_the_rest(monkeypatch):
    tracks = [
        _track(transcodings=DRM),
        _track(title="Daft Punk - Around The World", user="g-r-f", track_id=171951429),
        {"kind": "playlist", "id": 1, "title": "Daft Punk Essentials"},
    ]
    monkeypatch.setattr(soundcloud, "_search_tracks", lambda query, limit: tracks)

    results = soundcloud.search_soundcloud("daft punk around the world", 5)

    assert [r["video_id"] for r in results] == ["171951429"]
    result = results[0]
    assert result["channel"] == "g-r-f"
    assert result["duration"] == "7:09"
    assert result["thumbnail"] == "https://i1.sndcdn.com/artworks-abc123-t500x500.jpg"
    assert result["source"] == "soundcloud"
    assert soundcloud.owns_soundcloud_url(result["source_url"])


def test_artwork_falls_back_to_the_uploaders_avatar(monkeypatch):
    monkeypatch.setattr(soundcloud, "_search_tracks", lambda query, limit: [_track(artwork=None)])
    [result] = soundcloud.search_soundcloud("daft punk", 5)
    assert result["thumbnail"] == "https://i1.sndcdn.com/avatars-xyz-t500x500.jpg"


def test_ready_device_includes_supported_protected_tracks_but_not_snippets(monkeypatch):
    monkeypatch.setattr(soundcloud.soundcloud_drm, "available", lambda: True)
    tracks = [_track(transcodings=DRM), _track(transcodings=DRM, snipped=True, track_id=2)]
    monkeypatch.setattr(soundcloud, "_search_tracks", lambda query, limit: tracks)
    assert [result["video_id"] for result in soundcloud.search_soundcloud("daft punk", 5)] == ["254112221"]


def test_search_failure_returns_nothing(monkeypatch):
    def boom(query, limit):
        raise httpx.ConnectError("no route to SoundCloud")
    monkeypatch.setattr(soundcloud, "_search_tracks", boom)
    assert soundcloud.search_soundcloud("anything", 5) == []


def test_client_id_is_read_from_soundclouds_own_scripts_last_first(monkeypatch):
    fetched = []
    pages = {
        "https://soundcloud.com/": (
            '<script src="https://a-v2.sndcdn.com/assets/0-early.js"></script>'
            '<script src="https://www.googletagmanager.com/gtag.js"></script>'
            '<script src="https://a-v2.sndcdn.com/assets/1-late.js"></script>'
        ),
        "https://a-v2.sndcdn.com/assets/1-late.js": 'x={client_id:"' + "k" * 32 + '"}',
        "https://a-v2.sndcdn.com/assets/0-early.js": 'x={client_id:"' + "e" * 32 + '"}',
    }

    def fake_get(url, **kwargs):
        fetched.append(url)
        return httpx.Response(200, text=pages[url], request=httpx.Request("GET", url))
    monkeypatch.setattr(soundcloud.httpx, "get", fake_get)

    assert soundcloud._get_client_id() == "k" * 32
    assert "https://www.googletagmanager.com/gtag.js" not in fetched
    assert "https://a-v2.sndcdn.com/assets/0-early.js" not in fetched


def test_a_refused_client_id_is_read_afresh_once(monkeypatch):
    keys = iter(["old" + "0" * 29, "new" + "0" * 29])
    monkeypatch.setattr(soundcloud, "_scrape_client_id", lambda: next(keys))
    asked_with = []

    def fake_get(url, params=None, **kwargs):
        asked_with.append(params["client_id"])
        status = 401 if params["client_id"].startswith("old") else 200
        return httpx.Response(status, json={"collection": [_track()]}, request=httpx.Request("GET", url))
    monkeypatch.setattr(soundcloud.httpx, "get", fake_get)

    assert len(soundcloud._search_tracks("daft punk", 15)) == 1
    assert [key[:3] for key in asked_with] == ["old", "new"]
    # The new key is kept for the next search.
    assert soundcloud._get_client_id().startswith("new")


def test_health_goes_red_when_the_client_id_cannot_be_read(monkeypatch):
    monkeypatch.setattr(soundcloud, "http_alive", lambda url, method="GET": (True, ""))

    def nothing():
        raise LookupError("no client_id in SoundCloud's scripts")
    monkeypatch.setattr(soundcloud, "_scrape_client_id", nothing)

    healthy, reason = soundcloud._health()
    assert not healthy
    assert "client_id" in reason


@pytest.mark.parametrize("volume", ["Volume 4", "Vol. 04", "Volume #4", "vol IV"])
def test_soundcloud_filters_other_volumes_before_limiting(monkeypatch, volume):
    other = _track("2F Big Bootie Mix, Volume 14 - Two Friends", "Two Friends", track_id=14)
    wanted = _track("[Re-Upload] 2F Big Bootie Mix, Volume 4 - Two Friends", "Two Friends Mixes 3", track_id=4)
    tracks = [other, wanted]
    monkeypatch.setattr(soundcloud, "_search_tracks", lambda query, limit: tracks)
    query = f"Two Friends 2F Big Bootie Mix {volume}"
    assert [row["video_id"] for row in soundcloud.search_soundcloud(query, 1)] == ["4"]
    tracks.remove(wanted)
    assert soundcloud.search_soundcloud(query, 5) == []
    assert soundcloud.search_soundcloud("Two Friends 2F Big Bootie Mix", 5)
