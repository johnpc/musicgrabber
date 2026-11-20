"""Indiachrome's guest relay: identity metadata, full AACs and MP3s, bounded probes."""

from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest

from toolkit import monochrome_relay as tracks

ISRC = "GBAYE9200070"
PROBE = "USGF19942505"  # what health() asks the relay for
TRACK = {
    "id": 138547415, "isrc": ISRC, "title": "Creep", "duration": 238,
    "artist": {"name": "Radiohead"}, "album": {"title": "Pablo Honey"},
    "explicit_lyrics": True,
}


def mp3(duration=238.64, size=65536, bitrate=320):
    """Real MPEG frame and Info headers; no decoder is asked to play the filler."""
    index = {320: 14, 128: 9}[bitrate]
    frame_size = 144000 * bitrate // 44100
    frame = b"\xff\xfb" + bytes([index << 4, 0]) + b"\x00" * (frame_size - 4)
    first = bytearray(frame)
    first[36:52] = (b"Info" + (3).to_bytes(4, "big")
                    + int(duration * 44100 / 1152).to_bytes(4, "big")
                    + int(duration * bitrate * 125).to_bytes(4, "big"))
    return (bytes(first) + frame * (size // frame_size + 1))[:size]


@pytest.fixture(autouse=True)
def isolate(monkeypatch, request):
    with tracks._cache_lock:
        tracks._streams.clear()
    if request.node.get_closest_marker("slow"):
        return
    monkeypatch.setattr(tracks, "MONOCHROME_RELAY_API_URL", "https://relay.test")
    monkeypatch.setattr(tracks.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(tracks.deezer, "get", lambda path: {**TRACK, "isrc": path.rsplit(":", 1)[-1]})


class Stream:
    def __init__(self, data=None, *, broken=None, status=206, chunks=None, total=None):
        self.chunks = chunks if chunks is not None else [mp3() if data is None else data]
        self.broken = broken
        self.status = status
        self.status_code = status
        if total is None:
            try:
                info = tracks.MP3(BytesIO(b"".join(self.chunks))).info
                total = round(info.length * info.bitrate / 8)
            except Exception:
                total = 9545600
        self.headers = {"content-range": f"bytes 0-65535/{total}"}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def raise_for_status(self):
        httpx.Response(self.status, request=httpx.Request("GET", "https://relay.test/s/secret")).raise_for_status()

    def iter_bytes(self, chunk_size=None):
        yield from self.chunks
        if self.broken:
            raise self.broken


def relay(monkeypatch, *, match=None, resolutions=None, stream=None, aac=None):
    """A fake relay. `aac` is the /catalog-resolve answer: none by default, as for Creep."""
    calls = []
    resolutions = resolutions or {"primary": {"url": "/s/audio", "format": "mp3"}}

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith("/catalog-resolve"):
            body = aac if aac is not None else {}
        elif url.endswith("/match"):
            body = match if match is not None else {"id": "primary"}
        else:
            body = resolutions[kwargs["params"]["id"]]
        if isinstance(body, int):
            return httpx.Response(body, request=httpx.Request(method, url))
        return httpx.Response(200, json=body, request=httpx.Request(method, url))

    monkeypatch.setattr(tracks.httpx, "request", request)
    monkeypatch.setattr(tracks.httpx, "stream", lambda *a, **kw: stream or Stream())
    return calls


def test_fixed_route_ignores_retired_address_overrides(monkeypatch):
    monkeypatch.setenv("MONOCHROME_WEB_URL", "https://old.test")
    monkeypatch.setenv("MONOCHROME_TRACKS_API_URL", "https://old-api.test")
    assert tracks.api_base() == "https://relay.test"


def test_isrc_metadata_drives_full_recording_match(monkeypatch):
    calls = relay(monkeypatch)
    assert tracks.resolve_stream_url(ISRC.lower(), "Wrong hint", "Wrong hint") == "https://relay.test/s/audio"
    identity = {
        "title": "Creep", "artist": "Radiohead", "album": "Pablo Honey",
        "duration": 238, "explicit": True,
    }
    assert calls[0][1].endswith("/catalog-resolve")
    assert calls[0][2]["json"] == {**identity, "isrc": ISRC}
    assert calls[1][2]["json"] == identity
    assert calls[2][2]["params"] == {"id": "primary", "q": "320"}
    assert all(call[2]["headers"]["X-Relay-Client"] == "relay/2" for call in calls)


def test_deezer_isrc_mismatch_never_reaches_the_relay(monkeypatch):
    monkeypatch.setattr(tracks.deezer, "get", lambda path: {**TRACK, "isrc": "GBZZZ9900001"})
    calls = relay(monkeypatch)
    assert tracks.find_track(ISRC, "Radiohead", "Creep") is None
    assert calls == []


@pytest.mark.parametrize("code,title", [("invalid", "Creep"), (ISRC, "")])
def test_invalid_lookup_is_a_clean_miss(monkeypatch, code, title):
    calls = relay(monkeypatch)
    assert tracks.find_track(code, "Radiohead", title) is None
    assert calls == []


def test_unknown_isrc_is_a_clean_miss(monkeypatch):
    def missing(path):
        raise tracks.deezer.DeezerError("Deezer API error: {'code': 800, 'message': 'no data'}")
    monkeypatch.setattr(tracks.deezer, "get", missing)
    assert tracks.find_track(ISRC, "Radiohead", "Creep") is None


def test_empty_match_is_a_clean_miss(monkeypatch):
    relay(monkeypatch, match={})
    assert tracks.find_track(ISRC, "Radiohead", "Creep") is None


@pytest.mark.parametrize("format", ["flac", "aac", "ogg", "", None])
def test_unexpected_formats_are_refused(monkeypatch, format):
    relay(monkeypatch, resolutions={"primary": {"url": "/s/audio", "format": format}})
    assert tracks.find_track(ISRC, "Radiohead", "Creep") is None


@pytest.mark.parametrize("url", [
    "https://elsewhere.test/s/audio", "http://relay.test/s/audio", "//elsewhere.test/s/audio",
    "/s/audio?token=secret", "/s/audio#fragment", "/anything", None,
])
def test_unexpected_stream_url_is_refused(monkeypatch, url):
    relay(monkeypatch, resolutions={"primary": {"url": url, "format": "mp3"}})
    assert tracks.find_track(ISRC, "Radiohead", "Creep") is None


@pytest.mark.parametrize("data", [b"not MP3" * 10000, mp3(30), mp3(200), mp3(bitrate=128)],
                         ids=["invalid", "preview", "wrong-length", "lower-bitrate"])
def test_format_lies_and_wrong_recording_lengths_are_refused(monkeypatch, data):
    relay(monkeypatch, stream=Stream(data))
    assert tracks.find_track(ISRC, "Radiohead", "Creep") is None


def test_fallback_match_is_tried_when_primary_has_an_unexpected_format(monkeypatch):
    calls = relay(monkeypatch, match={"id": "primary", "fallbackId": "secondary"}, resolutions={
        "primary": {"url": "/s/low", "format": "aac"},
        "secondary": {"url": "/s/good", "format": "mp3"},
    })
    assert tracks.resolve_stream_url(ISRC, "Radiohead", "Creep") == "https://relay.test/s/good"
    assert len(calls) == 4


def test_inaccessible_primary_does_not_hide_a_working_fallback(monkeypatch):
    relay(monkeypatch, match={"id": "primary", "fallbackId": "secondary"}, resolutions={
        "primary": 403, "secondary": {"url": "/s/good", "format": "mp3"},
    })
    assert tracks.resolve_stream_url(ISRC, "Radiohead", "Creep") == "https://relay.test/s/good"


def test_gateway_blips_get_bounded_retries(monkeypatch):
    replies = iter([503, 502, 200])
    seen = []
    def request(method, url, **kwargs):
        status = next(replies)
        seen.append(status)
        return httpx.Response(status, json={"id": "primary"}, request=httpx.Request(method, url))
    monkeypatch.setattr(tracks.httpx, "request", request)
    assert tracks._request("POST", "/match", json={}) == {"id": "primary"}
    assert seen == [503, 502, 200]


def test_outage_is_not_mistaken_for_an_absent_recording(monkeypatch):
    relay(monkeypatch, resolutions={"primary": 503})
    with pytest.raises(httpx.HTTPStatusError):
        tracks.find_track(ISRC, "Radiohead", "Creep")


def test_refused_guest_request_is_not_treated_as_a_missing_track(monkeypatch):
    calls = relay(monkeypatch, match={"id": "primary", "fallbackId": "secondary"},
                  resolutions={"primary": 401, "secondary": 401})
    with pytest.raises(httpx.HTTPStatusError):
        tracks.find_track(ISRC, "Radiohead", "Creep")
    assert len(calls) == 4
    assert not tracks._streams


def test_health_rejects_an_unauthorised_guest_request(monkeypatch):
    relay(monkeypatch, resolutions={"primary": 401})
    ok, detail = tracks.health()
    assert not ok
    assert "HTTPStatusError" in detail
    assert "secret" not in detail


def test_short_lived_cache_avoids_repeated_resolution(monkeypatch):
    clock = [10]
    monkeypatch.setattr(tracks, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None))
    calls = relay(monkeypatch)
    first = tracks.find_track(ISRC, "Radiohead", "Creep")
    first["title"] = "changed by caller"
    assert tracks.find_track(ISRC, "Radiohead", "Creep")["title"] == "Creep"
    assert len(calls) == 3
    clock[0] += tracks.MONOCHROME_STREAM_CACHE_TTL + 1
    assert tracks.find_track(ISRC, "Radiohead", "Creep")
    assert len(calls) == 6


def test_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(tracks, "MONOCHROME_STREAM_CACHE_SIZE", 1)
    relay(monkeypatch)
    tracks.find_track(ISRC, "Radiohead", "Creep")
    second = "GBZZZ9900001"
    monkeypatch.setattr(tracks.deezer, "get", lambda _: {**TRACK, "isrc": second})
    tracks.find_track(second, "Radiohead", "Creep")
    assert list(tracks._streams) == [second]


def test_audio_probe_checks_header_split_across_chunks(monkeypatch):
    relay(monkeypatch, stream=Stream(chunks=[mp3()[:5], mp3()[5:]]))
    assert tracks.find_track(ISRC, "Radiohead", "Creep")


def test_health_checks_a_megabyte_of_audio(monkeypatch):
    relay(monkeypatch, stream=Stream(mp3(size=1024 * 1024)))
    ok, detail = tracks.health()
    assert ok
    assert "1024 KB" in detail


def test_health_rejects_a_cached_stream_replaced_by_a_thirty_second_clip(monkeypatch):
    relay(monkeypatch)
    assert tracks.find_track(PROBE, "Nirvana", "Lithium")
    monkeypatch.setattr(tracks.httpx, "stream", lambda *a, **kw: Stream(mp3(30, 1024 * 1024)))

    ok, detail = tracks.health()
    assert not ok
    assert "RecordingMismatch" in detail


def test_health_fails_when_audio_breaks_off(monkeypatch):
    relay(monkeypatch, stream=Stream(mp3(size=65536)))
    ok, _detail = tracks.health()
    assert not ok


def test_health_fails_when_audio_stalls(monkeypatch):
    relay(monkeypatch)
    assert tracks.find_track(PROBE, "Nirvana", "Lithium")
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(tracks, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    ok, _detail = tracks.health()
    assert not ok


def test_health_hides_opaque_tokens_on_failure(monkeypatch):
    relay(monkeypatch)
    assert tracks.find_track(PROBE, "Nirvana", "Lithium")
    monkeypatch.setattr(tracks.httpx, "stream", lambda *a, **kw: Stream(status=403))
    ok, detail = tracks.health()
    assert not ok
    assert "secret" not in detail


def test_complete_download_rejects_a_conflicting_embedded_isrc(monkeypatch, tmp_path):
    relay(monkeypatch)
    url = tracks.resolve_stream_url(ISRC, "Radiohead", "Creep")
    monkeypatch.setattr(tracks, "MP3", lambda _: SimpleNamespace(
        info=SimpleNamespace(length=238.64), tags={"TSRC": ["GBZZZ9900001"]}))
    monkeypatch.setattr(tracks, "_check_mp3", lambda *a: None)
    target = tmp_path / "audio.mp3"
    target.write_bytes(b"audio")
    with pytest.raises(tracks.RecordingMismatch, match="different ISRC"):
        tracks.validate_download(target, tracks.stream_recording(url))


def test_complete_download_accepts_matching_isrc(monkeypatch, tmp_path):
    relay(monkeypatch)
    url = tracks.resolve_stream_url(ISRC, "Radiohead", "Creep")
    monkeypatch.setattr(tracks, "MP3", lambda _: SimpleNamespace(
        info=SimpleNamespace(length=238.64), tags={"TSRC": [ISRC.lower()]}))
    monkeypatch.setattr(tracks, "_check_mp3", lambda *a: None)
    target = tmp_path / "audio.mp3"
    target.write_bytes(b"audio")
    tracks.validate_download(target, tracks.stream_recording(url))


def test_search_without_inline_isrc_fetches_detail(monkeypatch):
    relay(monkeypatch)
    monkeypatch.setattr(tracks.deezer, "search_tracks", lambda *a: [{"id": TRACK["id"], "title": "Creep"}])
    monkeypatch.setattr(tracks.deezer, "track", lambda _: TRACK)
    found = tracks.search_tracks("Radiohead Creep", 1)
    assert found[0]["isrc"] == ISRC
    assert found[0]["duration"] == 238000


@pytest.mark.slow
def test_indiachrome_downloads_a_complete_real_recording_when_available(tmp_path):
    """Use the real adapter, outside the library, and decode the whole file.

    Lithium, because the relay has its AAC; Creep has none, and its MP3 wants a sign-in.
    """
    import subprocess
    ok, detail = tracks.health()
    if not ok:
        pytest.skip(f"Indiachrome backup currently unavailable: {detail}")
    url = tracks.resolve_stream_url(PROBE, "Nirvana", "Lithium")
    expected = tracks.stream_recording(url)
    target = tmp_path / ("indiachrome.m4a" if expected["format"] == "aac" else "indiachrome.mp3")
    with httpx.stream("GET", url, timeout=60, follow_redirects=True) as response:
        response.raise_for_status()
        target.write_bytes(response.read())
    tracks.validate_download(target, expected)
    audio = tracks.MP4(target) if target.suffix == ".m4a" else tracks.MP3(target)
    assert 255 <= audio.info.length <= 260
    assert audio.info.bitrate >= 300000
    assert target.stat().st_size > 1024 * 1024
    decoded = subprocess.run(["ffmpeg", "-v", "error", "-i", str(target), "-f", "null", "-"],
                             capture_output=True, timeout=60)
    assert decoded.returncode == 0, decoded.stderr.decode(errors="replace")


def test_deezer_outage_is_not_mistaken_for_a_missing_isrc(monkeypatch):
    def outage(_path):
        raise tracks.deezer.DeezerError("Deezer HTTP 503")
    monkeypatch.setattr(tracks.deezer, "get", outage)
    with pytest.raises(tracks.deezer.DeezerError, match="503"):
        tracks.find_track(ISRC, "Radiohead", "Creep")


def test_download_validation_survives_cache_eviction(monkeypatch, tmp_path):
    relay(monkeypatch)
    url = tracks.resolve_stream_url(ISRC, "Radiohead", "Creep")
    expected = tracks.stream_recording(url)
    with tracks._cache_lock:
        tracks._streams.clear()
    monkeypatch.setattr(tracks, "MP3", lambda _: SimpleNamespace(
        info=SimpleNamespace(length=238.64), tags={"TSRC": [ISRC]}))
    monkeypatch.setattr(tracks, "_check_mp3", lambda *a: None)
    target = tmp_path / "audio.mp3"
    target.write_bytes(b"audio")
    tracks.validate_download(target, expected)


def test_complete_download_rejects_a_preview_with_a_full_length_info_header(tmp_path):
    target = tmp_path / "preview.mp3"
    target.write_bytes(mp3(size=30 * 40000))
    with pytest.raises(tracks.RecordingMismatch, match="duration"):
        tracks.validate_download(target, {"isrc": ISRC, "duration": 238000})


def test_partial_audio_without_a_total_size_is_refused(monkeypatch):
    stream = Stream()
    stream.headers = {"content-length": "65536"}
    relay(monkeypatch, stream=stream)
    assert tracks.find_track(ISRC, "Radiohead", "Creep") is None


# =============================================================================
# The AAC its own player streams, preferred over the MP3
# =============================================================================

AAC = {"url": "/s/aac", "format": "aac", "bitrate": 320000, "expiresAt": 9999999999}
AAC_SIZE = 9600000  # 238 s at 320 kbps, plus a little index


def fake_mp4(monkeypatch, *, codec="mp4a.40.2", bitrate=321000, length=238.0):
    monkeypatch.setattr(tracks, "MP4", lambda _source: SimpleNamespace(
        info=SimpleNamespace(codec=codec, bitrate=bitrate, length=length)))


def aac_stream(total=AAC_SIZE, size=None):
    return Stream(b"\x00" * (size or tracks._AAC_PROBE_BYTES), total=total)


def test_aac_is_preferred_and_the_mp3_ladder_is_never_asked(monkeypatch):
    fake_mp4(monkeypatch)
    calls = relay(monkeypatch, aac=AAC, stream=aac_stream())
    found = tracks.find_track(ISRC, "Radiohead", "Creep")
    assert found["_stream_url"] == "https://relay.test/s/aac"
    assert found["_quality"] == "AAC 320kbps"
    assert tracks.stream_recording(found["_stream_url"])["format"] == "aac"
    assert [call[1].rsplit("/", 1)[-1] for call in calls] == ["catalog-resolve"]


@pytest.mark.parametrize("answer", [
    {**AAC, "format": "mp3"}, {**AAC, "bitrate": 128000}, {**AAC, "url": "https://elsewhere.test/s/aac"},
    {**AAC, "url": None}, 404, 403,
], ids=["not-aac", "lower-bitrate", "foreign-url", "no-url", "missing", "refused"])
def test_an_unusable_aac_falls_back_to_the_mp3(monkeypatch, answer):
    calls = relay(monkeypatch, aac=answer)
    found = tracks.find_track(ISRC, "Radiohead", "Creep")
    assert found["_quality"] == "MP3 320kbps"
    assert tracks.stream_recording(found["_stream_url"])["format"] == "mp3"
    assert any(call[1].endswith("/match") for call in calls)


@pytest.mark.parametrize("mp4,total", [
    ({"codec": "alac"}, AAC_SIZE), ({"bitrate": 160000}, AAC_SIZE),
    ({"length": 30.0}, AAC_SIZE), ({}, 30 * 40000),
], ids=["not-aac", "lower-bitrate", "wrong-length", "preview-body"])
def test_aac_audio_that_fails_its_checks_falls_back_to_the_mp3(monkeypatch, mp4, total):
    fake_mp4(monkeypatch, **mp4)
    streams = iter([aac_stream(total), Stream()])
    relay(monkeypatch, aac=AAC)
    monkeypatch.setattr(tracks.httpx, "stream", lambda *a, **kw: next(streams))
    assert tracks.find_track(ISRC, "Radiohead", "Creep")["_quality"] == "MP3 320kbps"


def test_an_aac_outage_with_no_mp3_is_not_a_missing_track(monkeypatch):
    relay(monkeypatch, aac=503, match={})
    with pytest.raises(httpx.HTTPStatusError):
        tracks.find_track(ISRC, "Radiohead", "Creep")


def test_an_aac_outage_does_not_hide_a_working_mp3(monkeypatch):
    relay(monkeypatch, aac=503)
    assert tracks.find_track(ISRC, "Radiohead", "Creep")["_quality"] == "MP3 320kbps"


def test_health_probes_the_aac_when_that_is_what_is_served(monkeypatch):
    fake_mp4(monkeypatch)
    relay(monkeypatch, aac=AAC, stream=aac_stream(size=1024 * 1024))
    ok, detail = tracks.health()
    assert ok
    assert "AAC 320kbps" in detail


def test_complete_aac_download_is_checked_again(monkeypatch, tmp_path):
    target = tmp_path / "audio.m4a"
    target.write_bytes(b"\x00" * AAC_SIZE)
    fake_mp4(monkeypatch)
    tracks.validate_download(target, {"isrc": ISRC, "duration": 238000})
    fake_mp4(monkeypatch, length=30.0)
    with pytest.raises(tracks.RecordingMismatch, match="duration"):
        tracks.validate_download(target, {"isrc": ISRC, "duration": 238000})


def test_a_truncated_aac_download_is_refused(monkeypatch, tmp_path):
    target = tmp_path / "audio.m4a"
    target.write_bytes(b"\x00" * (30 * 40000))
    fake_mp4(monkeypatch)
    with pytest.raises(tracks.RecordingMismatch, match="too short"):
        tracks.validate_download(target, {"isrc": ISRC, "duration": 238000})
