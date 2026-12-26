"""Exercise the album browser in Chromium with MusicBrainz, the library, and the queue faked.

The page and static files go through an in-process FastAPI app with the real
album routes and security headers. Playwright forwards same-origin requests to
that app, so HTTP methods, paths, validation, and JSON all go through FastAPI.
The test runs without network access or a MusicGrabber container.
"""

import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app_source import ROOT
from core.middleware import _apply_security_headers
from metadata.musicbrainz import MusicBrainzUnavailable
from routes import albums, basic

try:
    from playwright.sync_api import expect, sync_playwright
except ModuleNotFoundError as exc:
    if exc.name != "playwright":
        raise
    pytest.skip("Playwright is missing. Run tests/run_tests.sh to install it.", allow_module_level=True)

pytestmark = pytest.mark.ui

ORIGIN = "http://musicgrabber.test"
ARTIST_QUERY = "test pilots"
ARTIST = {
    "mbid": "9d1a7c3e-4b5f-4c6d-8e7f-0a1b2c3d4e5f",
    "name": "The Test Pilots", "disambiguation": "UK indie band", "score": 100,
}
FIRST_LIGHT_GROUP = "5e7b9c1a-2d3f-4a6b-8c9d-0e1f2a3b4c5d"
FIRST_LIGHT_RELEASE = "a1b2c3d4-e5f6-4a7b-8c9d-1e2f3a4b5c6d"
SECOND_WIND_GROUP = "7c8d9e0f-1a2b-4c3d-9e4f-5a6b7c8d9e0f"

# Release groups only, as fetch_artist_albums gives them: the pressing to
# download is not chosen until an album is opened.
ALBUMS = [
    {"title": "First Light", "year": "1999", "release_mbid": "",
     "release_group_mbid": FIRST_LIGHT_GROUP, "primary_type": "Album"},
    {"title": "Second Wind", "year": "2003", "release_mbid": "",
     "release_group_mbid": SECOND_WIND_GROUP, "primary_type": "EP"},
]
TRACKS = [
    {"position": str(number), "title": title, "artist": ARTIST["name"], "isrc": None, "recording_mbid": None,
     "disc_number": 1, "disc_total": 1, "track_total": 3, "seconds": 200 + number}
    for number, title in enumerate(["Runway", "Crosswind", "Touchdown"], start=1)
]
ON_DISK = {"Crosswind"}
IMPORT_ID = 7

CONFIG = {
    "version": "0.0.0-test",
    "users_exist": False,
    "volume_mounted": True,
    "default_convert_audio": False,
    "audio_format": "flac",
}


class FakeAlbumServices:
    def __init__(self, album_dir):
        self.album_dir = album_dir
        self.search_failures = 0
        self.searches = []
        self.queued = []

    def search_artist(self, query):
        self.searches.append(query)
        if self.search_failures:
            self.search_failures -= 1
            raise MusicBrainzUnavailable("timed out")
        return [dict(ARTIST)] if query == ARTIST_QUERY else []

    def track_status(self, artist, album_title, tracks, **identity):
        assert (artist, album_title) == (ARTIST["name"], "First Light")
        status = [dict(track, exists=track["title"] in ON_DISK, in_library=False) for track in tracks]
        return {
            "album_dir": self.album_dir,
            "tracks": status,
            "existing_tracks": [track for track in status if track["exists"]],
            "missing_tracks": [track for track in status if not track["exists"]],
            "m3u_files": [],
        }

    def queue(self, artist, album_title, release_mbid, **options):
        self.queued.append(dict(artist=artist, album_title=album_title, release_mbid=release_mbid, **options))
        return {
            "import_id": IMPORT_ID,
            "album_dir": str(self.album_dir),
            "queued_count": len(options["track_indexes"]),
        }


@pytest.fixture
def services(monkeypatch, tmp_path):
    fake = FakeAlbumServices(tmp_path / "Albums" / ARTIST["name"] / "First Light")

    def tracks_for_release(release):
        return [dict(track) for track in TRACKS] if release == FIRST_LIGHT_RELEASE else []

    def release_details(release):
        return {
            "tracks": tracks_for_release(release),
            "year": "1999",
            "release_group_mbid": FIRST_LIGHT_GROUP,
            "first_release_year": "1999",
        }

    def unexpected_side_effect(*args, **kwargs):
        pytest.fail("The album browser tried to access the real library, database, or Atmos queue")

    monkeypatch.setattr(albums, "search_artist_mbid", fake.search_artist)
    monkeypatch.setattr(albums, "fetch_artist_albums",
                        lambda mbid: [dict(album) for album in ALBUMS] if mbid == ARTIST["mbid"] else [])
    monkeypatch.setattr(albums, "resolve_album_release",
                        lambda group: FIRST_LIGHT_RELEASE if group == FIRST_LIGHT_GROUP else None)
    monkeypatch.setattr(albums, "fetch_album_tracks", tracks_for_release)
    monkeypatch.setattr(albums, "fetch_album_release", release_details)
    monkeypatch.setattr(albums, "album_track_status", fake.track_status)
    monkeypatch.setattr(albums, "queue_album_download", fake.queue)
    monkeypatch.setattr(albums, "album_on_disk", unexpected_side_effect)
    monkeypatch.setattr(albums, "db_conn", unexpected_side_effect)
    monkeypatch.setattr(albums, "queue_atmos_album", unexpected_side_effect)
    return fake


@pytest.fixture
def app_client(monkeypatch, services):
    monkeypatch.chdir(ROOT)
    app = FastAPI()
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    app.get("/")(basic.root)

    # Mount the workflow's existing route declarations. Other album features
    # can reach the real library or network, so the test app does not expose them.
    workflow = {
        albums.albums_search_artist,
        albums.albums_list_artist_albums,
        albums.albums_get_tracklist_by_group,
        albums.albums_missing_tracks,
        albums.albums_download,
    }
    app.router.routes.extend(route for route in albums.router.routes if route.endpoint in workflow)

    @app.middleware("http")
    async def single_user_with_security_headers(request: Request, call_next):
        request.state.user_id = None
        request.state.user = {"role": "admin"}
        request.state.is_admin = True
        return _apply_security_headers(request, await call_next(request))

    @app.get("/api/config")
    def config():
        return CONFIG

    @app.get("/api/sources")
    @app.get("/api/sources/health")
    def sources():
        return {"sources": []}

    @app.get("/api/playlists")
    def playlists():
        return {"playlists": [], "scan_state": "ready"}

    @app.get("/api/update-check")
    def update_check():
        return {}

    @app.get(f"/api/bulk-import/{IMPORT_ID}/status")
    def import_status():
        assert len(services.queued) == 1
        total = len(services.queued[0]["track_indexes"])
        return {"complete": True, "completed": total, "failed": 0, "total_tracks": total}

    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        yield client


@pytest.fixture
def browser():
    # Playwright's sync API keeps an asyncio loop running on this thread until
    # it exits. Close it before tests that start their own event loop run.
    with sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium is missing. Run tests/run_tests.sh to install it.")
        chromium = playwright.chromium.launch(executable_path=executable)
        try:
            yield chromium
        finally:
            chromium.close()


@pytest.fixture
def page(browser, app_client):
    """Load the app and check for uncaught errors and CSP violations."""
    context = browser.new_context(viewport={"width": 1280, "height": 900}, service_workers="block")

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()
            return
        response = app_client.request(request.method, request.url, headers=request.headers,
                                      content=request.post_data_buffer)
        route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

    context.route("**/*", serve)
    page = context.new_page()
    problems = []
    page.on("pageerror", lambda error: problems.append(f"uncaught: {error}"))
    page.on("console", lambda message: problems.append(f"CSP: {message.text}")
            if message.type == "error" and "Content Security Policy" in message.text else None)
    try:
        page.goto(ORIGIN + "/")
        expect(page.locator("#bootPanel")).to_have_count(0)
        yield page
    finally:
        context.close()
    assert not problems, "The page misbehaved:\n" + "\n".join(problems)


def open_album_browser(page):
    """Bulk Import's copy of the album browser, opened."""
    page.locator('.tab[data-tab="bulk"]').click()
    page.locator("#bulkAlbumBrowseToggleBtn").click()
    mount = page.locator("#bulkAlbumBrowserMount")
    expect(mount.locator(".search-input")).to_be_visible()
    return mount


def test_youtube_music_library_previews_tracks_and_searches_saved_albums(page):
    library_url = ORIGIN + "/api/bulk-import/youtube-music-library"
    track = "Test Pilots - Runway"
    queued = []

    page.route(library_url, lambda route: route.fulfill(json={
        "account": {"name": "Alice", "handle": "@alice"},
        "playlists": [{"id": "PL_private", "title": "Private mix"}],
        "albums": [{"id": "MPREb_fake", "title": "First Light", "artist": "Test Pilots"}],
    }))
    page.route(library_url + "/PL_private", lambda route: route.fulfill(json={
        "tracks": [track], "platform": "youtube", "playlist_name": "Private mix",
        "original_youtube_video_ids": ["testvideo01"],
        "items": [{"duration_seconds": 201, "explicit": False}],
    }))

    def record_import(route):
        queued.append(route.request.post_data_json)
        route.fulfill(status=400, json={"detail": "Test captured the import"})

    page.route("**/api/bulk-import-async", record_import)
    page.route("**/api/albums/search-release?*", lambda route: route.fulfill(json={
        "releases": [dict(ALBUMS[0], artist="Test Pilots")],
    }))

    page.locator('.tab[data-tab="bulk"]').click()
    page.get_by_role("button", name="Browse YouTube Music library").click()
    expect(page.get_by_role("status").filter(has_text="@alice")).to_be_visible()
    picker = page.get_by_role("combobox", name="YouTube Music library item")
    picker.select_option(label="Private mix")
    page.get_by_role("button", name="Load tracks").click()
    expect(page.locator("#bulkInput")).to_have_value(track)
    assert not queued

    with page.expect_response("**/api/bulk-import-async"):
        page.locator("#bulkImportBtn").click()
    assert queued[0]["playlist_durations"] == {track: 201}
    assert queued[0]["playlist_explicit"] == {track: False}
    assert queued[0]["original_youtube_video_ids"] == {track: "testvideo01"}

    picker.select_option(label="Test Pilots - First Light")
    with page.expect_request("**/api/albums/search-release?*") as search:
        page.get_by_role("button", name="Find album").click()
    assert urlsplit(search.value.url).query == "q=First+Light&artist=Test+Pilots"
    expect(page.locator("#albumMatchPanel")).to_contain_text("First Light")
    assert len(queued) == 1


def test_an_album_goes_from_artist_search_to_a_queued_download(page, services):
    mount = open_album_browser(page)

    # Search, and pick the artist.
    mount.locator(".search-input").fill(ARTIST_QUERY)
    mount.locator(".search-btn").click()
    artist = mount.locator(".album-artist-btn")
    expect(artist).to_have_count(1)
    expect(artist).to_contain_text("The Test Pilots")
    expect(artist).to_contain_text("UK indie band")
    artist.click()

    # The albums: an EP says so, an album does not.
    expect(mount.get_by_role("heading", name="Albums by The Test Pilots")).to_be_visible()
    albums_listed = mount.locator(".album-list-btn")
    expect(albums_listed).to_have_count(2)
    expect(albums_listed.nth(0)).to_contain_text("First Light")
    expect(albums_listed.nth(0)).to_contain_text("1999")
    expect(albums_listed.nth(1)).to_contain_text("Second Wind")
    expect(albums_listed.nth(1)).to_contain_text("(EP)")
    albums_listed.nth(0).click()

    # The tracklist, once the on-disk check is in: Crosswind is already here, so it
    # is dimmed, unticked, and cannot be ticked; the other two are ticked.
    expect(mount.get_by_role("heading", name="First Light (1999)")).to_be_visible()
    tracks = mount.locator(".album-track-item")
    expect(tracks).to_have_count(3)
    expect(mount.locator(".album-track-existing")).to_have_count(1)
    expect(mount.locator(".album-track-missing")).to_have_count(2)
    on_disk = mount.locator(".album-track-existing .album-track-pick")
    expect(on_disk).to_be_disabled()
    expect(on_disk).not_to_be_checked()
    expect(mount.locator(".album-track-existing .album-track-title")).to_have_text("Crosswind")
    for box in mount.locator(".album-track-missing .album-track-pick").all():
        expect(box).to_be_checked()
    expect(mount.locator(".album-track-legend")).to_contain_text("already on disk")
    expect(mount.locator(".album-existing-warning")).to_have_text(
        f"1/3 track(s) already exist in {services.album_dir}. "
        "Only 2 missing track(s) will be queued.")

    # The Download button follows the ticks.
    download = mount.locator(".album-download-btn")
    tick_all = mount.locator(".album-tick-all-btn")
    first, third = tracks.nth(0).locator(".album-track-pick"), tracks.nth(2).locator(".album-track-pick")
    expect(download).to_have_text("Download Album")
    first.uncheck()
    expect(download).to_have_text("Download 1 Track")
    expect(tick_all).to_have_text("Tick all")
    third.uncheck()
    expect(download).to_have_text("Tick a track to download")
    expect(download).to_be_disabled()
    tick_all.click()
    expect(download).to_have_text("Download Album")
    expect(first).to_be_checked()
    expect(third).to_be_checked()
    first.uncheck()
    expect(download).to_have_text("Download 1 Track")

    # Download: the third track only, with a playlist, from the release the page resolved.
    mount.get_by_label("Generate M3U playlist").check()
    download.click()
    expect(mount.locator(".album-download-progress")).to_contain_text(
        f"Saving to: {services.album_dir}")
    assert services.queued == [{
        "artist": "The Test Pilots", "album_title": "First Light", "release_mbid": FIRST_LIGHT_RELEASE,
        "make_m3u": True, "m3u_name": "", "convert_audio": False, "track_indexes": [2],
        "user_id": None, "source_id": None, "source_album_id": None,
    }]

    # The poll reports it finished; the browser offers to start again, and means it.
    expect(download).to_have_text("Downloaded")
    expect(mount.locator(".album-download-progress")).to_contain_text("Done: 1/1 tracks")
    again = mount.locator(".album-reset-btn")
    expect(again).to_be_visible()
    again.click()
    expect(mount.locator(".search-input")).to_have_value("")
    expect(mount.locator(".search-input")).to_be_focused()
    expect(mount.get_by_role("heading", name="First Light (1999)")).to_be_hidden()
    expect(mount.locator(".album-list-btn")).to_have_count(0)


def test_a_failed_artist_search_offers_a_retry_that_works(page, services):
    services.search_failures = 1
    mount = open_album_browser(page)

    mount.locator(".search-input").fill(ARTIST_QUERY)
    mount.locator(".search-btn").click()
    results = mount.locator(".album-artist-results")
    expect(results).to_contain_text("Search failed: MusicBrainz unreachable: timed out")
    expect(mount.locator(".album-artist-btn")).to_have_count(0)

    results.get_by_role("button", name="Retry").click()
    expect(mount.locator(".album-artist-btn")).to_have_count(1)
    expect(mount.locator(".album-artist-btn")).to_contain_text("The Test Pilots")
    assert services.searches == [ARTIST_QUERY, ARTIST_QUERY]
