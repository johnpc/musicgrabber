"""The restored official catalogue: exact identity, genuine FLAC, bounded probes."""

from types import SimpleNamespace

import httpx
import pytest

from toolkit import monochrome_tracks as tracks
from toolkit import monochrome_streams

ISRC = "GBAYE9200070"
TRACK = {
    "id": "154049681742106624", "isrc": ISRC, "title": "Creep", "duration": 238640,
    "artistNames": ["Radiohead"], "playable": True,
}


def flac(duration=238.64, size=1024 * 1024, sample_rate=44100, bits=16):
    """Standard FLAC STREAMINFO, followed by filler for a bounded header probe."""
    packed = ((sample_rate << 44) | (1 << 41) | ((bits - 1) << 36)
              | round(duration * sample_rate))
    info = b"\x10\x00\x10\x00" + b"\x00" * 6 + packed.to_bytes(8, "big") + b"\x00" * 16
    header = b"fLaC\x80\x00\x00\x22" + info
    return header + b"\x00" * (size - len(header))


@pytest.fixture(autouse=True)
def isolate(monkeypatch, request):
    tracks._streams.clear()
    if request.node.get_closest_marker("slow"):
        return
    monkeypatch.setattr(tracks, "MONOCHROME_TRACKS_API_URL", "https://tracks.test")
    monkeypatch.setattr(tracks.time, "sleep", lambda _seconds: None)


def catalogue(monkeypatch, by_query=None, statuses=None):
    calls = []
    replies = iter(statuses) if statuses else None
    def get(url, **kwargs):
        calls.append((url, kwargs))
        status = next(replies) if replies else 200
        query = kwargs.get("params", {}).get("q", "")
        found = by_query.get(query, []) if by_query is not None else [dict(TRACK)]
        return httpx.Response(status, json={"tracks": found}, request=httpx.Request("GET", url))
    monkeypatch.setattr(tracks.httpx, "get", get)
    return calls


class Stream:
    def __init__(self, data=None, *, broken=None, status=206, chunks=None):
        self.chunks = chunks if chunks is not None else [flac() if data is None else data]
        self.broken = broken
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def raise_for_status(self):
        httpx.Response(self.status, request=httpx.Request("GET", "https://tracks.test/track/1")).raise_for_status()

    def iter_bytes(self, chunk_size=None):
        yield from self.chunks
        if self.broken:
            raise self.broken


def audio(monkeypatch, stream=None):
    calls = []
    def serve(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return stream or Stream()
    monkeypatch.setattr(tracks.httpx, "stream", serve)
    return calls


def test_fixed_route_ignores_retired_address_overrides(monkeypatch):
    monkeypatch.setenv("MONOCHROME_WEB_URL", "https://old.test")
    monkeypatch.setenv("MONOCHROME_TRACKS_API_URL", "https://old-api.test")
    assert tracks.api_base() == "https://tracks.test"


def test_only_an_exact_playable_isrc_match_counts(monkeypatch):
    catalogue(monkeypatch, {"Radiohead Creep": [
        {**TRACK, "id": "1", "isrc": "GBAYE9300465"},
        {**TRACK, "id": "2", "playable": False},
        {**TRACK, "id": "3", "isrc": ISRC.lower()},
    ]})
    assert tracks.resolve_stream_url(ISRC, "Radiohead", "Creep") == "https://tracks.test/track/3"


@pytest.mark.parametrize("item", [
    {**TRACK, "id": "../elsewhere"}, {**TRACK, "duration": 0}, {**TRACK, "duration": None},
])
def test_unusable_catalogue_entries_are_skipped(monkeypatch, item):
    catalogue(monkeypatch, {"Radiohead Creep": [item]})
    assert tracks.find_track(ISRC, "Radiohead", "Creep") is None


def test_title_alone_rescues_differently_credited_artist(monkeypatch):
    calls = catalogue(monkeypatch, {"Get Lucky": [{**TRACK, "isrc": "USQX91300108"}]})
    assert tracks.resolve_stream_url("USQX91300108", "Daft Punk & Pharrell Williams", "Get Lucky")
    assert [kwargs["params"]["q"] for _, kwargs in calls] == [
        "Daft Punk Pharrell Williams Get Lucky", "Get Lucky"]


def test_query_variants_preserve_other_scripts():
    assert tracks._query_variants("Молчат Дома", "Судно") == ["Молчат Дома Судно", "Судно"]


@pytest.mark.parametrize("code,title", [("invalid", "Creep"), (ISRC, "")])
def test_invalid_lookup_is_a_clean_miss(monkeypatch, code, title):
    calls = catalogue(monkeypatch)
    assert tracks.find_track(code, "Radiohead", title) is None
    assert calls == []


def test_a_catalogue_miss_is_none(monkeypatch):
    catalogue(monkeypatch, {})
    assert tracks.find_track(ISRC, "Radiohead", "Creep") is None


def test_gateway_blips_get_bounded_retries(monkeypatch):
    calls = catalogue(monkeypatch, statuses=[503, 502, 200])
    assert tracks.find_track(ISRC, "Radiohead", "Creep")
    assert len(calls) == 3


def test_outage_is_not_mistaken_for_an_absent_recording(monkeypatch):
    calls = catalogue(monkeypatch, statuses=[503, 503, 503])
    with pytest.raises(httpx.HTTPStatusError):
        tracks.find_track(ISRC, "Radiohead", "Creep")
    assert len(calls) == 3


def test_unauthorised_catalogue_is_not_retried(monkeypatch):
    calls = catalogue(monkeypatch, statuses=[401])
    with pytest.raises(httpx.HTTPStatusError):
        tracks.find_track(ISRC, "Radiohead", "Creep")
    assert len(calls) == 1


def test_short_lived_cache_avoids_repeated_searches(monkeypatch):
    clock = [10]
    monkeypatch.setattr(monochrome_streams, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    calls = catalogue(monkeypatch)
    first = tracks.find_track(ISRC, "Radiohead", "Creep")
    first["title"] = "changed by caller"
    assert tracks.find_track(ISRC, "Radiohead", "Creep")["title"] == "Creep"
    assert len(calls) == 1
    clock[0] += monochrome_streams.MONOCHROME_STREAM_CACHE_TTL + 1
    assert tracks.find_track(ISRC, "Radiohead", "Creep")
    assert len(calls) == 2


def test_cache_is_bounded_and_download_snapshot_survives_eviction(monkeypatch):
    monkeypatch.setattr(monochrome_streams, "MONOCHROME_STREAM_CACHE_SIZE", 1)
    catalogue(monkeypatch)
    url = tracks.resolve_stream_url(ISRC, "Radiohead", "Creep")
    expected = tracks.stream_recording(url)
    second = "GBZZZ9900001"
    catalogue(monkeypatch, {"Other Track": [{**TRACK, "isrc": second, "id": "2"}]})
    tracks.find_track(second, "Other", "Track")
    assert list(tracks._streams) == [second]
    assert expected == {"isrc": ISRC, "duration": 238640}


def test_health_checks_a_megabyte_of_flac(monkeypatch):
    catalogue(monkeypatch)
    calls = audio(monkeypatch)
    ok, detail = tracks.health()
    assert ok
    assert "1024 KB" in detail and "FLAC" in detail
    assert calls[0][2]["headers"]["Range"] == "bytes=0-1048575"


@pytest.mark.parametrize("data", [b"not FLAC" * 200000, flac(30), flac(200), flac(bits=8)],
                         ids=["invalid", "preview", "wrong-length", "lower-quality"])
def test_health_rejects_encoding_and_recording_length_lies(monkeypatch, data):
    catalogue(monkeypatch)
    audio(monkeypatch, Stream(data))
    assert tracks.health()[0] is False


def test_audio_probe_checks_header_split_across_chunks(monkeypatch):
    catalogue(monkeypatch)
    data = flac()
    audio(monkeypatch, Stream(chunks=[data[:5], data[5:]]))
    assert tracks.health()[0] is True


def test_health_fails_when_audio_breaks_off(monkeypatch):
    catalogue(monkeypatch)
    audio(monkeypatch, Stream(flac(size=65536), broken=httpx.RemoteProtocolError("peer closed")))
    ok, detail = tracks.health()
    assert not ok
    assert "peer closed" in detail


def test_health_fails_when_audio_stalls(monkeypatch):
    catalogue(monkeypatch)
    tracks.find_track(ISRC, "Radiohead", "Creep")
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(tracks, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    audio(monkeypatch, Stream(chunks=[flac(size=65536)] * 16))
    assert tracks.health()[0] is False


@pytest.mark.parametrize("embedded,accepted", [(ISRC.lower(), True), ("GBZZZ9900001", False)])
def test_complete_download_checks_embedded_isrc(tmp_path, embedded, accepted):
    target = tmp_path / "audio.flac"
    target.write_bytes(flac())
    audio_file = tracks.FLAC(target)
    audio_file["isrc"] = [embedded]
    audio_file.save()
    if accepted:
        tracks.validate_download(target, {"isrc": ISRC, "duration": 238640})
    else:
        with pytest.raises(tracks.RecordingMismatch, match="different ISRC"):
            tracks.validate_download(target, {"isrc": ISRC, "duration": 238640})


def test_complete_download_rejects_a_short_preview(tmp_path):
    target = tmp_path / "preview.flac"
    target.write_bytes(flac(30))
    with pytest.raises(tracks.RecordingMismatch, match="duration"):
        tracks.validate_download(target, {"isrc": ISRC, "duration": 238640})


@pytest.mark.slow
def test_monochrome_downloads_a_complete_real_flac(tmp_path):
    """Use the real adapter, outside the library, and decode the whole file."""
    import subprocess
    from sources import monochrome
    from downloads.checks import verify_downloaded_audio
    target = tmp_path / "monochrome.flac"
    # Old MP3 handles must also resolve through the restored lossless route.
    monochrome.download_monochrome_track(
        f"monochrome://138547415?isrc={ISRC}&quality=MP3+320kbps", target,
        artist_hint="Radiohead", title_hint="Creep",
    )
    audio_file = tracks.FLAC(target)
    assert 236 <= audio_file.info.length <= 241
    assert audio_file.info.bits_per_sample >= 16
    assert target.stat().st_size > 1024 * 1024
    ok, detail = verify_downloaded_audio(target)
    assert ok, detail
    decoded = subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(target), "-f", "null", "-"],
                             capture_output=True, timeout=60)
    assert decoded.returncode == 0, decoded.stderr.decode(errors="replace")
