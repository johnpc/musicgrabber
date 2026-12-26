"""The Queue's tag editor in Chromium: the Full view, from toggle to save.

The page and static files go through an in-process FastAPI app. The two tag
routes are stand-ins, but the "full" one answers with the real field list read
from a real file, so what renders is what the server would send. No network, no
container, and nothing in anyone's library.
"""

import os
import shutil
import subprocess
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
from metadata.tagfields import describe_tag_fields
from metadata.tags import apply_metadata_to_file, write_musicbrainz_tags
from routes import basic

try:
    from playwright.sync_api import expect, sync_playwright
except ModuleNotFoundError as exc:
    if exc.name != "playwright":
        raise
    pytest.skip("Playwright is missing. Run tests/run_tests.sh to install it.", allow_module_level=True)

pytestmark = [pytest.mark.ui, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")]

ORIGIN = "http://musicgrabber.test"
JOB = {"jobId": "job1", "artist": "Knife Party", "title": "Ghost Train", "album": "Lost Souls"}
GROUPS = ["Track", "Album", "Release", "MusicBrainz IDs", "MusicGrabber", "ReplayGain", "Cover art", "Other tags"]


@pytest.fixture
def track(tmp_path):
    path = tmp_path / "Ghost Train.flac"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
         "-t", "0.5", "-y", str(path)], check=True)
    apply_metadata_to_file(path, "Knife Party", "Ghost Train", album="Lost Souls", year="2012", track_number=3,
                           track_total=11, album_artist="Knife Party", source="monochrome")
    write_musicbrainz_tags(path, {"label": "Earstorm"})
    from mutagen.flac import FLAC
    audio = FLAC(str(path))
    audio["MYCUSTOMTAG"] = ["kept as found"]
    audio.save()
    return path


@pytest.fixture
def saved():
    return []


@pytest.fixture
def app_client(monkeypatch, track, saved):
    monkeypatch.chdir(ROOT)
    app = FastAPI()
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    app.get("/")(basic.root)

    @app.middleware("http")
    async def single_user_with_security_headers(request: Request, call_next):
        request.state.user_id = None
        request.state.user = {"role": "admin"}
        request.state.is_admin = True
        return _apply_security_headers(request, await call_next(request))

    @app.get("/api/config")
    def config():
        return {"version": "0.0.0-test", "users_exist": False, "volume_mounted": True,
                "default_convert_audio": False, "audio_format": "flac"}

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

    @app.get("/api/jobs/job1/tags")
    def get_tags(full: bool = False):
        if full:
            return describe_tag_fields(track)
        return {"album": "Lost Souls", "album_artist": "Knife Party", "year": "2012", "track_number": 3,
                "track_total": 11}

    @app.patch("/api/jobs/job1/tags")
    async def patch_tags(request: Request):
        body = await request.json()
        saved.append(body)
        return {"success": True, "artist": body["artist"], "title": body["title"],
                "album": (body.get("fields") or {}).get("album", body.get("album", ""))}

    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        yield client


@pytest.fixture
def browser():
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


def open_editor(page):
    page.evaluate("job => openTagEditor(job)", JOB)
    expect(page.locator("#tagEditorOverlay")).to_be_visible()


def go_full(page):
    page.locator('#tagEditorModePills .pill[data-value="full"]').click()
    expect(page.locator("#tagEditorFull")).to_be_visible()
    expect(page.locator("#tagEditorFull .tag-editor-group-title").first).to_be_visible()


def test_the_editor_opens_simple_and_full_lists_every_group(page):
    open_editor(page)
    expect(page.locator("#tagEditorCompact")).to_be_visible()
    expect(page.locator("#tagEditorFull")).to_be_hidden()

    go_full(page)

    expect(page.locator("#tagEditorCompact")).to_be_hidden()
    expect(page.locator("#tagEditorFull .tag-editor-group-title")).to_have_text(GROUPS)
    field = lambda key: page.locator(f'#tagEditorFull input[data-key="{key}"]')  # noqa: E731
    expect(field("album")).to_have_value("Lost Souls")
    expect(field("source")).to_have_value("monochrome")
    expect(field("label")).to_have_value("Earstorm")
    expect(field("musicbrainz_artistid")).to_have_attribute("placeholder", "Separate several with ;")
    # The unknown tag is shown as found, with no input to edit it by.
    other = page.locator(".tag-editor-other-row", has_text="MYCUSTOMTAG")
    expect(other).to_contain_text("kept as found")
    expect(page.locator('#tagEditorFull input[data-key="mycustomtag"]')).to_have_count(0)
    expect(page.locator("#tagEditorFull")).to_contain_text("MusicGrabber does not manage these")
    expect(page.locator("#tagEditorFull")).to_contain_text("no embedded picture")
    expect(page.locator("#tagEditorGuessBtn")).to_be_hidden()

    page.locator('#tagEditorModePills .pill[data-value="simple"]').click()
    expect(page.locator("#tagEditorCompact")).to_be_visible()
    expect(page.locator("#tagEditorGuessBtn")).to_be_visible()


def test_saving_in_full_sends_only_what_changed(page, saved):
    open_editor(page)
    go_full(page)

    page.locator('#tagEditorFull input[data-key="label"]').fill("Ministry of Sound")
    page.locator('#tagEditorFull input[data-key="source"]').fill("")
    page.locator('#tagEditorFull input[data-key="musicbrainz_artistid"]').fill("a-id; b-id")
    page.locator("#tagEditorSaveBtn").click()

    expect(page.locator("#tagEditorOverlay")).to_be_hidden()
    assert saved == [{
        "artist": "Knife Party", "title": "Ghost Train",
        "fields": {"label": "Ministry of Sound", "source": "", "musicbrainz_artistid": "a-id; b-id"},
    }]


def test_full_refuses_a_bad_number_without_asking_the_server(page, saved):
    open_editor(page)
    go_full(page)

    page.locator('#tagEditorFull input[data-key="discnumber"]').fill("two")
    page.locator("#tagEditorSaveBtn").click()
    expect(page.locator("#tagEditorError")).to_contain_text("whole number")
    page.locator('#tagEditorFull input[data-key="discnumber"]').fill("")
    page.locator('#tagEditorFull input[data-key="tracknumber"]').fill("99")
    page.locator("#tagEditorSaveBtn").click()
    expect(page.locator("#tagEditorError")).to_contain_text("Track number cannot be greater")

    assert saved == []
    expect(page.locator("#tagEditorOverlay")).to_be_visible()


def test_typing_carries_between_simple_and_full(page, saved):
    open_editor(page)
    expect(page.locator("#tagEditorAlbum")).to_have_value("Lost Souls")
    page.locator("#tagEditorAlbum").fill("Abandon Ship")
    page.locator("#tagEditorYear").fill("2014")

    go_full(page)
    expect(page.locator('#tagEditorFull input[data-key="album"]')).to_have_value("Abandon Ship")
    expect(page.locator('#tagEditorFull input[data-key="date"]')).to_have_value("2014")
    page.locator('#tagEditorFull input[data-key="albumartist"]').fill("Knife Party and Friends")

    page.locator('#tagEditorModePills .pill[data-value="simple"]').click()
    expect(page.locator("#tagEditorAlbumArtist")).to_have_value("Knife Party and Friends")

    page.locator('#tagEditorModePills .pill[data-value="full"]').click()
    page.locator("#tagEditorSaveBtn").click()
    expect(page.locator("#tagEditorOverlay")).to_be_hidden()
    assert saved[0]["fields"] == {"album": "Abandon Ship", "date": "2014", "albumartist": "Knife Party and Friends"}


def test_reopening_starts_simple_again_and_reset_restores_the_file(page):
    open_editor(page)
    go_full(page)
    page.locator('#tagEditorFull input[data-key="label"]').fill("Changed")
    page.locator("#tagEditorResetBtn").click()
    expect(page.locator('#tagEditorFull input[data-key="label"]')).to_have_value("Earstorm")
    page.locator("#tagEditorOverlay .modal-close-btn").click()
    expect(page.locator("#tagEditorOverlay")).to_be_hidden()

    open_editor(page)

    expect(page.locator("#tagEditorCompact")).to_be_visible()
    expect(page.locator("#tagEditorFull")).to_be_hidden()
    expect(page.locator('#tagEditorModePills .pill[data-value="simple"]')).to_have_class("pill active")


def test_full_fits_a_phone(browser, app_client):
    context = browser.new_context(viewport={"width": 360, "height": 740}, service_workers="block")

    def serve(route):
        url = urlsplit(route.request.url)
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            route.abort()
            return
        response = app_client.request(route.request.method, route.request.url, headers=route.request.headers,
                                      content=route.request.post_data_buffer)
        route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

    context.route("**/*", serve)
    page = context.new_page()
    try:
        page.goto(ORIGIN + "/")
        expect(page.locator("#bootPanel")).to_have_count(0)
        open_editor(page)
        go_full(page)

        card = page.locator(".tag-editor-card")
        box = card.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= 360
        assert page.evaluate(
            "() => { const b = document.getElementById('tagEditorOverlay').querySelector('.tag-editor-body');"
            " return b.scrollWidth <= b.clientWidth; }")
        assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        context.close()
