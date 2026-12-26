"""Exercise the library preview without a real account, database, or queue."""

import json
import sys
from pathlib import Path

import pytest
import requests
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from platforms import youtube
from routes import bulk


LIBRARY_URL = "/api/bulk-import/youtube-music-library"


@pytest.fixture
def client(monkeypatch):
    ytmusicapi = pytest.importorskip("ytmusicapi")
    app = FastAPI()
    app.include_router(bulk.router)

    @app.middleware("http")
    async def account(request: Request, call_next):
        request.state.user_id = "alice"
        request.state.user = {"role": request.headers.get("test-role", "admin")}
        return await call_next(request)

    def own_cookies(user_id):
        assert user_id == "alice"
        return {"youtube_cookies": "\n".join([
            "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\t__Secure-3PAPISID\taccount-cookie",
            ".youtube.com\tTRUE\t/\tTRUE\t1\tEXPIRED\told",
            "www.youtube.com\tFALSE\t/\tTRUE\t0\tWRONG_HOST\tother",
        ])}

    def request(self, method, url, **kwargs):
        assert url.startswith("https://music.youtube.com")
        assert kwargs["allow_redirects"] is False
        assert 0 < kwargs["timeout"] <= 15
        if method == "POST":
            assert "/account/account_menu?" in url
            assert kwargs["headers"]["Cookie"] == "__Secure-3PAPISID=account-cookie"
            assert kwargs["headers"]["Authorization"].startswith("SAPISIDHASH ")
            account_header = {
                "accountName": {"runs": [{"text": "Alice"}]},
                "channelHandle": {"runs": [{"text": "@alice"}]},
                "accountPhoto": {"thumbnails": [{"url": "https://example.test/avatar"}]},
            }
            response = {"actions": [{"openPopupAction": {"popup": {"multiPageMenuRenderer": {
                "header": {"activeAccountHeaderRenderer": account_header},
            }}}}]}
        else:
            response = {}
        return _json_response(response)

    def playlists(self, *, limit):
        assert limit is None
        return [
            {"playlistId": "LM", "title": "Your likes"},
            {"playlistId": "PL_private", "title": "Private mix"},
        ]

    def albums(self, *, limit):
        assert limit is None
        return [{"browseId": "MPREb_fake", "title": "First Light", "artists": [{"name": "Test Pilots"}]}]

    def playlist(self, playlist_id, *, limit):
        assert playlist_id == "PL_private"
        assert limit is None
        return {"title": "Private mix", "tracks": [
            {"title": "Missing", "videoId": "unavailable", "isAvailable": False},
            {"title": "Runway", "videoId": "testvideo01", "duration_seconds": 201,
             "artists": [{"name": "Test Pilots"}]},
        ]}

    monkeypatch.setenv("YOUTUBE_COOKIES", "shared cookies must never be read here")
    monkeypatch.setattr(youtube, "get_user_settings", own_cookies)
    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(ytmusicapi.YTMusic, "get_library_playlists", playlists)
    monkeypatch.setattr(ytmusicapi.YTMusic, "get_library_albums", albums)
    monkeypatch.setattr(ytmusicapi.YTMusic, "get_playlist", playlist)
    return TestClient(app)


def _json_response(content):
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(content).encode()
    return response


def test_lists_private_library_with_verified_account(client):
    response = client.get(LIBRARY_URL)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {
        "account": {"name": "Alice", "handle": "@alice"},
        "playlists": [
            {"id": "LM", "title": "Liked Music"},
            {"id": "saved-songs", "title": "Saved songs"},
            {"id": "PL_private", "title": "Private mix"},
        ],
        "albums": [{"id": "MPREb_fake", "title": "First Light", "artist": "Test Pilots"}],
    }


def test_previews_available_tracks_with_original_ids_and_lengths(client):
    response = client.get(LIBRARY_URL + "/PL_private")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["tracks"] == ["Test Pilots - Runway"]
    assert data["original_youtube_video_ids"] == ["testvideo01"]
    assert data["items"][0]["duration_seconds"] == 201
    assert data["warning"] == "Skipped 1 unavailable or unidentified tracks."


def test_saved_songs_reads_its_own_shelf(client, monkeypatch):
    from ytmusicapi import YTMusic

    def songs(self, *, limit):
        assert limit is None
        return [{"title": "Crosswind", "videoId": "testvideo02", "artists": [{"name": "Test Pilots"}]}]

    monkeypatch.setattr(YTMusic, "get_library_songs", songs)
    response = client.get(LIBRARY_URL + "/saved-songs")
    assert response.status_code == 200, response.text
    assert response.json()["tracks"] == ["Test Pilots - Crosswind"]


def test_missing_personal_cookies_use_no_shared_session(client, monkeypatch):
    monkeypatch.setattr(youtube, "get_user_settings", lambda user_id: {})
    assert client.get(LIBRARY_URL).status_code == 422
    assert client.get(LIBRARY_URL + "/LM").status_code == 422


def test_signed_out_youtube_does_not_return_a_library(client, monkeypatch):
    monkeypatch.setattr(requests.Session, "request", lambda *args, **kwargs: _json_response({}))
    assert client.get(LIBRARY_URL).status_code == 422


def test_peon_has_no_access_to_the_library(client, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("A peon tried to read YouTube Music account credentials")

    monkeypatch.setattr(youtube, "get_user_settings", unexpected)
    assert client.get(LIBRARY_URL, headers={"test-role": "peon"}).status_code == 403
    assert client.get(LIBRARY_URL + "/LM", headers={"test-role": "peon"}).status_code == 403
