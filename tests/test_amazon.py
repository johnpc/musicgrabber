"""Amazon Music through Zarz: its own scoped session, ISRC pinning, and a
decrypt-in-place download. No free-text search yet (phase two)."""

from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from sources import amazon as source
from toolkit import zarz_amazon as audio
from toolkit import zarz_amazon_session as session

GOOD_KEY = "0123456789abcdef0123456789abcdef"
GOOD_URL = "https://d111.cloudfront.net/audio.mp4"


# --- handles ---------------------------------------------------------------

@pytest.mark.parametrize("handle,asin,isrc,duration", [
    ("amazon://track/B0ABCDEFGH", "B0ABCDEFGH", "", 0),
    ("amazon://track/B0ABCDEFGH?isrc=GBAYE0601498&d=215", "B0ABCDEFGH", "GBAYE0601498", 215),
    ("amazon://track/B0ABCDEFGH?d=215", "B0ABCDEFGH", "", 215),
])
def test_a_handle_round_trips(handle, asin, isrc, duration):
    assert source._parse(handle) == (asin, isrc, duration)
    assert source.SOURCE.owns_url(handle)
    assert source.isrc_of(handle) == isrc


@pytest.mark.parametrize("handle", [
    "amazon://album/B0ABCDEFGH", "amazon://track/b0abcdefgh", "amazon://track/NOTANASIN",
    "amazon://track/B0ABCDEFGH#x", "amazon://track/B0ABCDEFGH?isrc=nope",
    "amazon://track/B0ABCDEFGH?url=http://127.0.0.1", "amazon://track/B0ABCDEFGH?d=-1",
    "https://music.amazon.com/tracks/B0ABCDEFGH", "zarz://tidal/123", "",
])
def test_a_bad_handle_is_not_owned(handle):
    assert not source.SOURCE.owns_url(handle)


# --- ISRC and links --------------------------------------------------------

@pytest.mark.parametrize("url,asin", [
    ("https://music.amazon.com/albums/B0ALBUM000X?trackAsin=B0TRACK00Y", "B0TRACK00Y"),
    ("https://music.amazon.co.uk/tracks/B0TRACK00Y", "B0TRACK00Y"),
    ("https://music.amazon.de/albums/B0ALBUM000X", ""),  # an album, no track asin
    ("https://example.com/tracks/B0TRACK00Y", ""),       # not Amazon
])
def test_asin_is_read_from_an_amazon_url(url, asin):
    assert source._asin_from_amazon_url(url) == asin


def test_resolve_isrc_pins_the_amazon_track(monkeypatch):
    monkeypatch.setattr(source.deezer, "get", lambda path: {
        "id": 3135556, "title": "Harder Better Faster Stronger", "duration": 224,
        "artist": {"name": "Daft Punk"}, "album": {"title": "Discovery", "cover_medium": "cover.jpg"},
    } if path == "/track/isrc:GBDUW0000059" else {})

    def odesli(url, params=None, timeout=None, follow_redirects=True):
        assert "deezer.com/track/3135556" in params["url"]
        return httpx.Response(200, request=httpx.Request("GET", url), json={"linksByPlatform": {"amazonMusic": {
            "url": "https://music.amazon.com/albums/B0ALBUM000X?trackAsin=B0TRACK00Y"}}})
    monkeypatch.setattr(source.httpx, "get", odesli)

    result = source.resolve_isrc("gbduw0000059", "Daft Punk", "Harder Better Faster Stronger")
    assert result["source_url"] == "amazon://track/B0TRACK00Y?isrc=GBDUW0000059&d=224"
    assert result["video_id"] == "amazon_B0TRACK00Y" and result["channel"] == "Daft Punk"
    assert result["album"] == "Discovery" and result["quality"] == "FLAC"
    assert source.SOURCE.estimate_tier(result) == (source.TIER_LOSSLESS, False)


@pytest.mark.parametrize("isrc", ["", "not-an-isrc", "GB123"])
def test_resolve_isrc_refuses_a_bad_isrc_without_asking(monkeypatch, isrc):
    monkeypatch.setattr(source.deezer, "get", lambda *a, **k: pytest.fail("no Deezer call for junk"))
    assert source.resolve_isrc(isrc, "A", "B") is None


def test_resolve_isrc_is_none_when_amazon_has_no_match(monkeypatch):
    monkeypatch.setattr(source.deezer, "get", lambda path: {"id": 1, "title": "x", "artist": {"name": "y"}})
    monkeypatch.setattr(source.httpx, "get", lambda url, **k: httpx.Response(
        200, request=httpx.Request("GET", url), json={"linksByPlatform": {}}))
    assert source.resolve_isrc("GBDUW0000059", "y", "x") is None


@pytest.mark.parametrize("link,asin", [
    ("https://music.amazon.com/tracks/B0TRACK00Y", "B0TRACK00Y"),
    ("https://music.amazon.co.uk/albums/B0ALBUM000X?trackAsin=B0TRACK00Y", "B0TRACK00Y"),
])
def test_a_pasted_amazon_link_is_that_track(link, asin):
    results = source.resolve_link(link)
    assert [r["video_id"] for r in results] == [f"amazon_{asin}"]
    assert results[0]["source_url"] == f"amazon://track/{asin}"


@pytest.mark.parametrize("text", [
    "Daft Punk Get Lucky", "https://tidal.com/track/1", "https://music.amazon.com/artists/B0X",
])
def test_anything_else_is_not_a_claimed_link(text):
    assert source.resolve_link(text) is None


def test_search_is_not_here_yet():
    assert source.search("anything", 10) == []


# --- the signed session ----------------------------------------------------

@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setattr(session, "DB_PATH", tmp_path / "music.db")
    monkeypatch.setattr(session, "_retry_at", 0)
    monkeypatch.setattr(session, "_refresh_retry_at", 0)
    return {"install_id": "amz-install", "session_id": "amz-session",
            "session_secret": "amz-secret",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()}


def test_the_session_is_scoped_to_amazon_not_tidal(state, monkeypatch):
    captured = {}
    monkeypatch.setattr(session.httpx, "post",
                        lambda url, **kwargs: captured.update(kwargs) or httpx.Response(200, json={"ok": True}))
    session._post(state, "/tickets", {"provider": "amazeamazeamaze"})
    headers = captured["headers"]
    assert headers["X-Zarz-App-Version"] == "amzn@2.3.12"
    assert headers["X-Zarz-Body-Sha256"] == hashlib.sha256(captured["content"]).hexdigest()


def test_resolve_amazon_mints_a_ticket_then_asks_for_the_media(state, monkeypatch):
    session._save(state)
    calls = []

    def post(url, *, content, headers, timeout):
        calls.append((url, content, headers.get("X-Zarz-Ticket")))
        if url.endswith("/tickets"):
            return httpx.Response(200, json={"ticket_id": "amz-ticket"})
        return httpx.Response(200, json=[{"audio": {"url": GOOD_URL, "key": GOOD_KEY, "codec": "flac"}}])

    monkeypatch.setattr(session.httpx, "post", post)
    media = session.resolve_amazon("B0ABCDEFGH", "flac")
    assert media[0]["audio"]["url"] == GOOD_URL
    assert calls[0][0].endswith("/tickets")
    assert calls[1][0].endswith("/dl/amazeamazeamaze") and calls[1][2] == "amz-ticket"
    # The ticket's resource hash is what the gateway re-derives from the ASIN.
    import json as _json
    assert _json.loads(calls[0][1])["resource_hash"] == hashlib.sha256(b"amazeamazeamaze:track:b0abcdefgh").hexdigest()


# --- the decrypting download -----------------------------------------------

def _good_media(**over):
    audio_fields = {"url": GOOD_URL, "key": GOOD_KEY, "codec": "flac",
                    "sampleRate": 44100, "bitDepth": 16}
    audio_fields.update(over)
    return {"audio": audio_fields}


class _Stream:
    def __init__(self, chunks): self._chunks = chunks
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def raise_for_status(self): pass
    def iter_bytes(self, _size): yield from self._chunks


class _Client:
    def __init__(self, **_): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def stream(self, _method, url): return _Stream([b"encrypted-bytes"])


def _decrypt_to_file(command, **_):
    """Stand in for ffmpeg: write the output file and report success."""
    Path(command[-1]).write_bytes(b"flac")
    return SimpleNamespace(returncode=0)


@pytest.fixture
def transfers(monkeypatch):
    monkeypatch.setattr(audio.httpx, "Client", _Client)
    monkeypatch.setattr(audio, "verify_length", lambda path, **_: (True, "", 30.0))
    monkeypatch.setattr(audio, "FLAC", lambda path: SimpleNamespace(
        info=SimpleNamespace(bits_per_sample=16, sample_rate=44100)))


def test_download_decrypts_the_local_file_with_the_content_key(transfers, monkeypatch, tmp_path):
    monkeypatch.setattr(audio, "resolve_amazon", lambda asin, codec: _good_media())
    seen = {}

    def ffmpeg(command, **kwargs):
        seen["command"] = command
        Path(command[-1]).write_bytes(b"flac")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(audio.subprocess, "run", ffmpeg)

    out = tmp_path / "track.flac"
    audio.download_amazon("B0ABCDEFGH", out, 30.0)
    command = seen["command"]
    assert command[command.index("-decryption_key") + 1] == GOOD_KEY
    local_input = command[command.index("-i") + 1]
    assert local_input.endswith("audio.mp4") and tmp_path in Path(local_input).parents
    assert command[-1] == str(out)


def test_download_refuses_a_non_lossless_codec(transfers, monkeypatch, tmp_path):
    monkeypatch.setattr(audio, "resolve_amazon", lambda asin, codec: _good_media(codec="eac3"))
    monkeypatch.setattr(audio.subprocess, "run", lambda *a, **k: pytest.fail("must not decrypt"))
    with pytest.raises(RuntimeError, match="not the lossless FLAC"):
        audio.download_amazon("B0ABCDEFGH", tmp_path / "t.flac", 30.0)


def test_download_refuses_a_missing_key_and_a_foreign_host(transfers, monkeypatch, tmp_path):
    monkeypatch.setattr(audio.subprocess, "run", lambda *a, **k: pytest.fail("must not decrypt"))
    monkeypatch.setattr(audio, "resolve_amazon", lambda asin, codec: _good_media(key=""))
    with pytest.raises(RuntimeError, match="no usable Amazon decryption key"):
        audio.download_amazon("B0ABCDEFGH", tmp_path / "t.flac", 30.0)
    monkeypatch.setattr(audio, "resolve_amazon", lambda asin, codec: _good_media(url="https://evil.example/x.mp4"))
    with pytest.raises(ValueError, match="unexpected Amazon audio host"):
        audio.download_amazon("B0ABCDEFGH", tmp_path / "t.flac", 30.0)


def test_download_rejects_below_cd_quality(transfers, monkeypatch, tmp_path):
    monkeypatch.setattr(audio, "resolve_amazon", lambda asin, codec: _good_media())
    monkeypatch.setattr(audio, "FLAC", lambda path: SimpleNamespace(
        info=SimpleNamespace(bits_per_sample=16, sample_rate=22050)))
    monkeypatch.setattr(audio.subprocess, "run", _decrypt_to_file)
    out = tmp_path / "track.flac"
    with pytest.raises(RuntimeError, match="below CD quality"):
        audio.download_amazon("B0ABCDEFGH", out, 30.0)
    assert not out.exists()


def test_download_without_a_known_duration_skips_the_duration_check(transfers, monkeypatch, tmp_path):
    monkeypatch.setattr(audio, "resolve_amazon", lambda asin, codec: _good_media())
    monkeypatch.setattr(audio.subprocess, "run", _decrypt_to_file)
    # verify_length reports 30s; a zero expected duration must not fail on it.
    audio.download_amazon("B0ABCDEFGH", tmp_path / "track.flac", 0.0)
