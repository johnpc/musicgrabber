"""Amazon Music catalogue search, ISRC pinning, and downloads through Zarz."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import time

import httpx
import pytest

from sources import amazon as source
from toolkit import amazon_catalogue
from toolkit import zarz_amazon as audio
from toolkit import zarz_amazon_session as session
from toolkit.zarz_diagnostics import TrackUnavailable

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
    "amazon://track/B0ABCDEFGH?url=http://127.0.0.1", "amazon://track/B0ABCDEFGH?d=-1", "amazon://track/B0ABCDEFGH?e=2",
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


def test_amazon_uses_catalogue_search_instead_of_song_link():
    assert source.SOURCE.resolve_isrc is None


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
    "https://music.amazon.com/albums/B0ALBUM000X",
    "https://music.amazon.co.uk.example.org/tracks/B0TRACK00Y",
])
def test_anything_else_is_not_a_claimed_link(text):
    assert source.resolve_link(text) is None


def test_catalogue_search_returns_deduplicated_downloadable_tracks(monkeypatch):
    track = {
        "interface": "Web.WidgetsInterface.SquareHorizontalItemElement",
        "primaryText": {"text": "Get Lucky"},
        "secondaryText": {"text": "Daft Punk"},
        "image": "https://m.media-amazon.com/cover.jpg",
        "primaryLink": {"deeplink": "/albums/B0ALBUM000X?trackAsin=B0TRACK00Y"},
    }
    table_track = {
        **track,
        "interface": "Web.WidgetsInterface.DescriptiveRowItemElement",
        "primaryTextLink": {"deeplink": "/tracks/B0TRACK00Y"},
        "secondaryText3": {"text": "3:45"},
    }
    album = {**track, "primaryLink": {"deeplink": "/albums/B0ALBUM000X"}}
    other_track = {
        **track,
        "primaryText": {"text": "One More Time"},
        "primaryLink": {"deeplink": "/tracks/B0TRACK00Z"},
    }
    monkeypatch.setattr(amazon_catalogue, "search", lambda query: {
        "widgets": [{"items": [other_track, track, table_track, album]}],
    })

    results = source.search("Daft Punk - Get Lucky", 10)
    assert [result["video_id"] for result in results] == ["amazon_B0TRACK00Y", "amazon_B0TRACK00Z"]
    assert source.search("Daft Punk - Get Lucky", 1) == results[:1]
    assert results[0]["channel"] == "Daft Punk"
    assert results[0]["duration"] == "3:45"
    assert results[0]["source_url"] == "amazon://track/B0TRACK00Y?d=225"
    assert source.SOURCE.owns_url(results[0]["source_url"])


def test_catalogue_search_retries_an_expired_session_once(monkeypatch):
    requests = []
    monkeypatch.setattr(amazon_catalogue, "_session", None)
    monkeypatch.setattr(amazon_catalogue, "_expires", 0)

    def post(url, **kwargs):
        requests.append((url, kwargs))
        if url.endswith("/config.json"):
            payload = {"deviceId": "device", "sessionId": str(len(requests)), "version": "1",
                       "csrf": {"token": "anonymous", "rnd": "12", "ts": "34"}}
        else:
            template = "DialogTemplate" if len(requests) == 2 else "SearchTemplate"
            payload = {"methods": [{"template": {"interface": template}}]}
        return httpx.Response(200, request=httpx.Request("POST", url), json=payload)

    monkeypatch.setattr(amazon_catalogue.httpx, "post", post)
    assert amazon_catalogue.search("Daft Punk") == {"interface": "SearchTemplate"}
    assert amazon_catalogue.search("another query") == {"interface": "SearchTemplate"}
    assert [url.rsplit("/", 1)[-1] for url, _ in requests] == [
        "config.json", "showSearch", "config.json", "showSearch", "showSearch",
    ]
    body = json.loads(requests[3][1]["content"])
    assert json.loads(body["keyword"])["keyword"] == "Daft Punk"
    assert json.loads(body["headers"])["x-amzn-session-id"] == "3"


# --- the signed session ----------------------------------------------------

@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setattr(session, "DB_PATH", tmp_path / "music.db")
    monkeypatch.setattr(session, "_retry_at", 0)
    monkeypatch.setattr(session, "_rate_limited_until", 0)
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


def test_a_revoked_amazon_session_reverifies_and_saves_the_download(state, monkeypatch):
    session._save(state)
    fresh = {**state, "session_id": "fresh-session"}
    calls = []

    def post(url, **kwargs):
        calls.append(url.rsplit("/v2", 1)[-1])
        if url.endswith("/session/exchange"):
            return httpx.Response(200, json=fresh)
        if url.endswith("/tickets"):
            return httpx.Response(200, json={"ticket_id": "amz-ticket"})
        if calls.count("/dl/amazeamazeamaze") == 1:
            return httpx.Response(428, json={"code": "VERIFICATION_REQUIRED"})
        return httpx.Response(200, json=[_good_media()])

    monkeypatch.setattr(session.httpx, "post", post)
    monkeypatch.setattr(session.httpx, "get", lambda *a, **k: httpx.Response(200, json={"challenge_id": "c"}))
    monkeypatch.setattr(session, "_browser_grant", lambda challenge: "grant")
    assert session.resolve_amazon("B0ABCDEFGH")[0]["audio"]["url"] == GOOD_URL
    assert calls.count("/tickets") == 2 and calls.count("/session/exchange") == 1
    assert session._load()["session_id"] == "fresh-session"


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


def test_search_reads_missing_lengths_off_the_album_page_and_ranks_lossless(monkeypatch):
    tile = {
        "interface": "Web.WidgetsInterface.SquareHorizontalItemElement",
        "primaryText": {"text": "Weird Fishes / Arpeggi"},
        "secondaryText": "Radiohead",
        "primaryLink": {"deeplink": "/albums/B01F0MEAM6?trackAsin=B01F0MEGV6"},
    }
    asked = []
    monkeypatch.setattr(amazon_catalogue, "search", lambda query: {"items": [tile]})
    monkeypatch.setattr(amazon_catalogue, "album_lengths",
                        lambda album: asked.append(album) or {"B01F0MEGV6": 318})
    [result] = source.search("Radiohead Weird Fishes", 6)
    assert asked == ["B01F0MEAM6"]
    assert result["duration"] == "5:18"
    assert result["source_url"] == "amazon://track/B01F0MEGV6?d=318"
    assert "source_quality=+40 (lossless)" in result["score_breakdown"]


def test_an_album_that_will_not_answer_leaves_the_length_out(monkeypatch):
    tile = {
        "interface": "Web.WidgetsInterface.SquareHorizontalItemElement",
        "primaryText": {"text": "Song"}, "secondaryText": "Band",
        "primaryLink": {"deeplink": "/albums/B0ALBUM000X?trackAsin=B0TRACK00Y"},
    }
    monkeypatch.setattr(amazon_catalogue, "search", lambda query: {"items": [tile]})

    def refuse(album):
        raise httpx.ConnectError("no")
    monkeypatch.setattr(amazon_catalogue, "album_lengths", refuse)
    [result] = source.search("Band Song", 6)
    assert result["duration"] == "" and result["source_url"] == "amazon://track/B0TRACK00Y"


def test_album_lengths_maps_track_rows_and_is_cached(monkeypatch):
    calls = []
    page = {"widgets": [{"items": [
        {"interface": "X.DescriptiveRowItemElement", "primaryTextLink": {"deeplink": "/tracks/B01F0MEC6K"},
         "secondaryText3": "03:57"},
        {"interface": "X.DescriptiveRowItemElement", "primaryTextLink": {"deeplink": "/tracks/B01F0MEGV6"},
         "secondaryText3": "1:05:18"},
        {"interface": "X.DescriptiveRowItemElement", "primaryTextLink": {"deeplink": "/artists/B001E36OLG"},
         "secondaryText3": "03:00"},
    ]}]}
    monkeypatch.setattr(amazon_catalogue, "_album_lengths", amazon_catalogue.OrderedDict())
    monkeypatch.setattr(amazon_catalogue, "_ask", lambda *args: calls.append(args) or page)
    assert amazon_catalogue.album_lengths("B01F0MEAM6") == {"B01F0MEC6K": 237, "B01F0MEGV6": 3918}
    amazon_catalogue.album_lengths("B01F0MEAM6")
    assert len(calls) == 1
    assert calls[0][0] == "showCatalogAlbum" and calls[0][2] == {"id": "B01F0MEAM6"}


def test_preview_prefers_the_named_recording_and_rejects_wrong_lengths(monkeypatch):
    clips = [
        {"title": "Other", "artist": "Other", "duration": 370, "preview": "https://cdn/wrong.m4a"},
        {"title": "Get Lucky (Radio Edit)", "artist": "Daft Punk", "duration": 369, "preview": "https://cdn/edit.m4a"},
        {"title": "Get Lucky", "artist": "Daft Punk", "duration": 364, "preview": "https://cdn/album.m4a"},
    ]
    monkeypatch.setattr(source.apple_catalogue, "search_songs", lambda query, limit: clips)
    handle = "amazon://track/B00CRMX83K"
    for suffix in ("?d=370", ""):
        assert source.preview("amazon_B00CRMX83K", handle + suffix, "Daft Punk", "Get Lucky") == "https://cdn/album.m4a"
    with pytest.raises(LookupError):
        source.preview("amazon_B00CRMX83K", handle + "?d=200", "Daft Punk", "Get Lucky")
    clips[:] = clips[:1]
    with pytest.raises(LookupError):
        source.preview("amazon_B00CRMX83K", handle + "?d=370", "Daft Punk", "Get Lucky")


@pytest.mark.parametrize("status,code,retryable,missing", [
    (404, "TRACK_NOT_FOUND", False, True),
    (404, "TRACK_NOT_FOUND", True, False),
    (404, "UNKNOWN", False, False),
    (503, "TRACK_UNAVAILABLE", False, False),
    # What the gateway really sends for an ASIN that is not there (2026-12-23).
    (404, {"error": "Upstream request failed"}, None, True),
    (404, {"error": "Upstream request failed", "retryable": True}, None, False),
    (502, {"error": "Upstream request failed"}, None, False),
    (404, {}, None, False),
])
def test_a_retired_listing_is_told_from_a_bad_day(status, code, retryable, missing):
    response = httpx.Response(status, json=code if isinstance(code, dict) else {"code": code, "retryable": retryable})
    with pytest.raises(RuntimeError) as exc:
        session._response(response, session._DL_PATH)
    assert isinstance(exc.value, TrackUnavailable) is missing


OLD, NEW = "B0AAAAAAA1", "B0AAAAAAA2"


def _listing(asin, title="Song", artist="Act", duration=200, explicit=False):
    return source._result(asin, title, artist, duration=duration, explicit=explicit)


def _download_with_listings(monkeypatch, tmp_path, listed, error=TrackUnavailable, known="?d=200&e=0"):
    calls = []

    def fetch(asin, path, seconds):
        calls.append(asin)
        if asin == OLD:
            raise error("gone")

    monkeypatch.setattr(source, "download_amazon", fetch)
    monkeypatch.setattr(source, "search", lambda query, limit: listed)
    try:
        source.download(f"amazon://track/{OLD}{known}", tmp_path / "a.flac", artist="Act", title="Song")
    except RuntimeError as failed:
        assert str(failed) == "gone"
    return calls


def test_a_retired_listing_is_swapped_for_the_same_recording(monkeypatch, tmp_path):
    assert _download_with_listings(monkeypatch, tmp_path, [_listing(OLD), _listing(NEW, duration=201)]) == [OLD, NEW]
    assert _download_with_listings(monkeypatch, tmp_path, [_listing(NEW)]) == [OLD, NEW]


@pytest.mark.parametrize("listed", [
    [_listing(OLD)],
    [_listing(OLD), _listing(NEW, title="Song (Live)")],
    [_listing(OLD), _listing(NEW, artist="Tribute Act")],
    [_listing(OLD), _listing(NEW, duration=230)],
    [_listing(OLD), _listing(NEW, duration=0)],
    [_listing(NEW, explicit=True)],
    [_listing(NEW, explicit=None)],
    [_listing(NEW), _listing("B0AAAAAAA3")],
])
def test_a_listing_that_might_be_another_recording_is_left_alone(monkeypatch, tmp_path, listed):
    assert _download_with_listings(monkeypatch, tmp_path, listed) == [OLD]


def test_other_failures_and_unknown_details_do_not_swap_listings(monkeypatch, tmp_path):
    listed = [_listing(OLD), _listing(NEW)]
    assert _download_with_listings(monkeypatch, tmp_path, listed, error=RuntimeError) == [OLD]
    assert _download_with_listings(monkeypatch, tmp_path, listed, known="?e=0") == [OLD]
    assert _download_with_listings(monkeypatch, tmp_path, listed, known="?d=200") == [OLD]


def test_the_amazon_road_reports_its_own_rate_limit(state):
    with pytest.raises(session.RateLimited) as limited:
        session._response(httpx.Response(429, headers={"Retry-After": "900"}), "/tickets")
    assert "about 15 minutes" in limited.value.plain
    assert session.verification_status()["rate_limited_until"] > time.time()


@pytest.mark.parametrize("badge,rating", [
    ({"tags": ["E"]}, True), ({"tags": []}, False), ({}, None),
    ({"tags": [], "details": {"explicitAriaLabel": "Explicit Content"}}, True),
])
def test_amazon_search_reads_the_rating_from_the_row(monkeypatch, badge, rating):
    row = {"interface": "Web.WidgetsInterface.DescriptiveRowItemElement",
           "primaryText": "Song", "secondaryText": "Band",
           "primaryTextLink": {"deeplink": "/tracks/B0TRACK00Y"}, **badge}
    monkeypatch.setattr(amazon_catalogue, "search", lambda query: [row])
    assert source.search("Band - Song", 1)[0]["explicit"] is rating


@pytest.mark.parametrize("version", ["", " (Remastered 2019)", " (Scream Team Remix)"])
def test_preview_queries_the_lead_artist_without_repeating_the_guest(monkeypatch, version):
    def search(term, limit):
        assert term == "Massive Attack Teardrop" + version
        return [{"artist": "Massive Attack", "title": "Teardrop" + version,
                 "duration": 331, "preview": "https://cdn/clip.m4a"}]

    monkeypatch.setattr(source.apple_catalogue, "search_songs", search)
    clip = source.preview("amazon_B001J1HOC6", "amazon://track/B001J1HOC6?d=331",
                          "Massive Attack feat. Elizabeth Fraser", f"Teardrop{version} [feat. Elizabeth Fraser]")
    assert clip == "https://cdn/clip.m4a"
