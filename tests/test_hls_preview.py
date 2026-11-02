"""HLS previews, remuxed for browsers that cannot play HLS themselves.

SoundCloud stopped offering a plain MP3, so its previews became .m3u8 playlists,
which Chrome and Safari play and Firefox does not. The preview route now hands
back one of our own addresses for those, and that address streams the same AAC
through ffmpeg. These tests hold the two promises that matter: the browser never
gets to choose what the server fetches, and ffmpeg never outlives the listener.
"""

import asyncio
import io
import os
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import ClientDisconnect

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from routes import search

PLAYLIST = "https://playback.media-streaming.soundcloud.cloud/x/aac_160k/y/playlist.m3u8?expires=1"


def _request(user_id="u1"):
    return SimpleNamespace(state=SimpleNamespace(user_id=user_id), scope={})


@pytest.fixture(autouse=True)
def no_leftover_previews(monkeypatch):
    monkeypatch.setattr(search, "_hls_previews", {})


@pytest.fixture
def source_answers(monkeypatch):
    def answer(url):
        source = SimpleNamespace(preview=lambda video_id, source_url, artist, title: url)
        monkeypatch.setattr(search.sources, "get", lambda source_id: source)
    return answer


class _FakeFfmpeg:
    instances = []

    def __init__(self, args, **kwargs):
        self.args = args
        self.stdout = io.BytesIO(b"\xff\xf1" + b"a" * 200_000)
        self.killed = self.waited = False
        _FakeFfmpeg.instances.append(self)

    def kill(self):
        self.killed = True

    def wait(self):
        self.waited = True


@pytest.fixture
def ffmpeg(monkeypatch):
    _FakeFfmpeg.instances = []
    monkeypatch.setattr(search.subprocess, "Popen", _FakeFfmpeg)


def _play(response, hang_up_at=None):
    """Send the response to a listener that hangs up at the given message.

    ASGI 2.4, as uvicorn speaks it: a send to a closed connection raises.
    """
    sent = []

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        if len(sent) == hang_up_at:
            raise OSError("listener gone")
        sent.append(message)

    try:
        asyncio.run(response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send))
    except ClientDisconnect:
        pass
    return b"".join(m.get("body", b"") for m in sent)


def _stream_key(url):
    return url.split("/api/preview/")[1].split("/stream")[0]


# ---------------------------------------------------------------------------
# Resolving the preview
# ---------------------------------------------------------------------------

def test_an_hls_preview_becomes_our_own_address(source_answers):
    source_answers(PLAYLIST)
    url = search.get_preview_url(_request(), "sc1", source="soundcloud", url="https://soundcloud.com/a/b")["url"]
    assert url.startswith("/api/preview/") and url.endswith("/stream")
    assert PLAYLIST not in url
    assert search._hls_previews[_stream_key(url)][:2] == (PLAYLIST, "u1")


def test_a_reverse_proxy_prefix_is_kept(source_answers):
    source_answers(PLAYLIST)
    request = SimpleNamespace(state=SimpleNamespace(user_id=None), scope={"root_path": "/music"})
    url = search.get_preview_url(request, "sc1", source="soundcloud")["url"]
    assert url.startswith("/music/api/preview/")


def test_a_plain_stream_is_handed_over_untouched(source_answers):
    source_answers("https://cdn.example/song.mp3?sig=1")
    assert search.get_preview_url(_request(), "x", source="jiosaavn")["url"] == "https://cdn.example/song.mp3?sig=1"
    assert search._hls_previews == {}


def _expire(key):
    url, user_id, _ = search._hls_previews[key]
    search._hls_previews[key] = (url, user_id, search.time.monotonic() - 1)


def test_expired_keys_are_swept_out_as_new_ones_arrive():
    old = search._remember_hls_preview(PLAYLIST, "u1")
    _expire(old)
    new = search._remember_hls_preview(PLAYLIST, "u1")
    assert set(search._hls_previews) == {new}
    assert old != new


# ---------------------------------------------------------------------------
# Playing it
# ---------------------------------------------------------------------------

def test_the_stream_is_the_resolved_playlist_remuxed_not_reencoded(ffmpeg):
    key = search._remember_hls_preview(PLAYLIST, "u1")
    response = search.stream_hls_preview(key, _request())
    assert response.media_type == "audio/aac"
    assert response.headers["cache-control"] == "no-store"
    body = _play(response)
    assert body.startswith(b"\xff\xf1") and len(body) == 200_002
    args = _FakeFfmpeg.instances[0].args
    assert args[args.index("-i") + 1] == PLAYLIST
    assert args[args.index("-c") + 1] == "copy"
    assert args[args.index("-f") + 1] == "adts"
    assert args[args.index("-protocol_whitelist") + 1] == "https,tls,tcp"


def test_ffmpeg_is_stopped_the_moment_the_listener_goes(ffmpeg):
    """Stopping a preview drops the connection halfway through the song.

    Starlette would leave the generator to the garbage collector, and ffmpeg
    blocked on a pipe nobody reads; this was seen in the container, not imagined.
    """
    key = search._remember_hls_preview(PLAYLIST, "u1")
    body = _play(search.stream_hls_preview(key, _request()), hang_up_at=2)
    assert 0 < len(body) < 200_002
    proc = _FakeFfmpeg.instances[0]
    assert proc.killed and proc.waited


def test_nothing_starts_for_a_request_dropped_before_the_first_byte(ffmpeg):
    key = search._remember_hls_preview(PLAYLIST, "u1")
    _play(search.stream_hls_preview(key, _request()), hang_up_at=0)
    assert _FakeFfmpeg.instances == []


@pytest.mark.parametrize("key, user_id", [
    ("never-issued", "u1"),
    (None, "u2"),      # someone else's preview
])
def test_unknown_or_other_peoples_keys_get_nothing(ffmpeg, key, user_id):
    key = key or search._remember_hls_preview(PLAYLIST, "u1")
    with pytest.raises(HTTPException) as refused:
        search.stream_hls_preview(key, _request(user_id))
    assert refused.value.status_code == 404
    assert _FakeFfmpeg.instances == []


def test_an_expired_key_gets_nothing(ffmpeg):
    key = search._remember_hls_preview(PLAYLIST, "u1")
    _expire(key)
    with pytest.raises(HTTPException) as refused:
        search.stream_hls_preview(key, _request())
    assert refused.value.status_code == 404
