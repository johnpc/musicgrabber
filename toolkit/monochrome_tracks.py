"""Monochrome's public tracks API: search, match the exact ISRC, fetch FLAC.

Restored from the client before b1ca4fd: the official catalogue and direct
audio endpoints are answering again. Indiachrome now requires an account even
for its former guest MP3 route. These are different playback protocols, so the
retired frontend URL overrides remain ignored.
"""

from collections import OrderedDict
from pathlib import Path
import re
import threading
import time

import httpx
from mutagen.flac import FLAC, StreamInfo

from core.constants import (
    MONOCHROME_TRACKS_API_URL,
    MONOCHROME_STREAM_CACHE_SIZE,
    MONOCHROME_STREAM_CACHE_TTL,
    MONOCHROME_STREAM_PROBE_BYTES,
    TIMEOUT_MONOCHROME_SEARCH,
    TIMEOUT_MONOCHROME_STREAM_PROBE,
)

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
    "Accept": "application/json",
}
_ISRC_RE = re.compile(r"[A-Z]{2}[A-Z0-9]{3}\d{7}\Z")
_RETRY_STATUSES = {429, 502, 503, 504}
_cache_lock = threading.Lock()
_streams: OrderedDict[str, tuple[dict, float]] = OrderedDict()


class RecordingMismatch(ValueError):
    """The catalogue answered, but its audio is not a usable match."""


def api_base() -> str:
    return MONOCHROME_TRACKS_API_URL


def _request(path: str, **kwargs) -> dict:
    for attempt in range(3):
        response = httpx.get(
            f"{api_base()}{path}", headers=_HEADERS,
            timeout=TIMEOUT_MONOCHROME_SEARCH, follow_redirects=True, **kwargs,
        )
        if response.status_code not in _RETRY_STATUSES or attempt == 2:
            break
        time.sleep(0.2 * (attempt + 1))
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict) or body.get("error"):
        raise RuntimeError("Monochrome tracks API returned an invalid response")
    return body


def search_tracks(query: str, limit: int = 25) -> list[dict]:
    """Raw catalogue search, with brief retries for transient gateway failures."""
    body = _request("/search/tracks", params={"q": query, "limit": max(1, min(limit, 50))})
    tracks = body.get("tracks")
    return tracks if isinstance(tracks, list) else []


def _query_variants(artist: str, title: str) -> list[str]:
    """Artist and title first, then title alone; preserve letters in every script."""
    variants = []
    for value in (f"{artist} {title}", title):
        query = re.sub(r"\s+", " ", re.sub(r"[\W_]+", " ", value or "")).strip()
        if query and query.lower() not in [item.lower() for item in variants]:
            variants.append(query)
    return variants


def track_id(track: dict) -> str:
    """Release listings use trackId; searches can use id."""
    value = str(track.get("trackId") or track.get("id") or "").strip()
    return value if re.fullmatch(r"[0-9]+", value) else ""


def find_track(isrc: str, artist: str, title: str) -> dict | None:
    """Only an exact, playable ISRC match counts; outages raise rather than miss."""
    isrc = (isrc or "").strip().upper()
    if not (_ISRC_RE.fullmatch(isrc) and title):
        return None
    with _cache_lock:
        cached = _streams.get(isrc)
        if cached and time.monotonic() - cached[1] < MONOCHROME_STREAM_CACHE_TTL:
            _streams.move_to_end(isrc)
            return dict(cached[0])
        _streams.pop(isrc, None)
    for query in _query_variants(artist, title):
        for track in search_tracks(query):
            if ((track.get("isrc") or "").strip().upper() != isrc
                    or track.get("playable") is False or not track_id(track)
                    or not isinstance(track.get("duration"), (int, float))
                    or track["duration"] <= 0):
                continue
            result = {**track, "isrc": isrc,
                      "_stream_url": f"{api_base()}/track/{track_id(track)}",
                      "_quality": "LOSSLESS", "_provider": "tracks"}
            with _cache_lock:
                _streams[isrc] = (result, time.monotonic())
                while len(_streams) > MONOCHROME_STREAM_CACHE_SIZE:
                    _streams.popitem(last=False)
            return dict(result)
    return None


def resolve_stream_url(isrc: str, artist: str, title: str) -> str | None:
    track = find_track(isrc, artist, title)
    return track["_stream_url"] if track else None


def stream_recording(stream_url: str) -> dict:
    """Snapshot identity before downloading; another search may evict the cache."""
    with _cache_lock:
        expected = next((row[0] for row in _streams.values()
                         if row[0]["_stream_url"] == stream_url), None)
    if not expected:
        raise RecordingMismatch("Stream metadata expired; resolve the recording again")
    return {"isrc": expected["isrc"], "duration": expected["duration"]}


def _check_duration(actual: float, expected: float) -> None:
    if expected <= 0 or actual <= 0 or abs(actual - expected) > max(2, expected * 0.01):
        raise RecordingMismatch(f"Audio duration {actual:.1f}s does not match {expected:.1f}s")


def _check_flac(info, duration: float) -> None:
    if info.bits_per_sample < 16 or info.sample_rate < 44100:
        raise RecordingMismatch("Monochrome stream is below CD-quality FLAC")
    _check_duration(info.length, duration)


def _probe(url: str, duration: float) -> tuple[int, float]:
    """Read a bounded megabyte and validate FLAC's mandatory STREAMINFO block.

    Parsing just STREAMINFO avoids needing a complete embedded picture in this
    small probe. The download pipeline decodes the whole file afterwards.
    """
    started = time.monotonic()
    received = 0
    prefix = b""
    with httpx.stream(
        "GET", url,
        headers={**_HEADERS, "Accept": "*/*", "Range": f"bytes=0-{MONOCHROME_STREAM_PROBE_BYTES - 1}"},
        timeout=TIMEOUT_MONOCHROME_STREAM_PROBE, follow_redirects=True,
    ) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes(chunk_size=65536):
            received += len(chunk)
            prefix = (prefix + chunk)[:42]
            if time.monotonic() - started > TIMEOUT_MONOCHROME_STREAM_PROBE:
                raise TimeoutError(f"Monochrome audio too slow: {received // 1024} KB received")
            if received >= MONOCHROME_STREAM_PROBE_BYTES:
                break
    if received < MONOCHROME_STREAM_PROBE_BYTES:
        raise RecordingMismatch(f"Monochrome audio broke off after {received // 1024} KB")
    if (len(prefix) != 42 or prefix[:4] != b"fLaC" or prefix[4] & 0x7f
            or prefix[5:8] != b"\x00\x00\x22"):
        raise RecordingMismatch("Monochrome stream is not a usable FLAC")
    _check_flac(StreamInfo(prefix[8:42]), duration)
    return received, time.monotonic() - started


def validate_download(path: Path, expected: dict) -> None:
    """Check encoding, recording length, and any ISRC before the file is retagged."""
    audio = FLAC(path)
    _check_flac(audio.info, expected["duration"] / 1000)
    embedded = audio.get("isrc") or []
    if embedded and expected["isrc"] not in [value.strip().upper() for value in embedded]:
        raise RecordingMismatch("Downloaded FLAC carries a different ISRC")


def fetch_release_info(release_id: str) -> dict:
    """Artist and title for pasted monochrome.st release links."""
    if not re.fullmatch(r"[0-9]+", str(release_id)):
        raise ValueError("Invalid Monochrome release id")
    body = _request(f"/releases/{release_id}")
    artists = body.get("artists") or []
    artist = (artists[0].get("name") or artists[0].get("displayName")) if artists else None
    return {"artist": artist or None, "album": body.get("title") or None}


def health() -> tuple[bool, str]:
    """Prove the exact probe recording and a megabyte of real FLAC audio."""
    try:
        track = find_track("GBAYE9200070", "Radiohead", "Creep")
        if not track:
            return False, "Monochrome tracks API has no playable probe recording"
        received, elapsed = _probe(track["_stream_url"], track["duration"] / 1000)
    except Exception as exc:
        return False, f"Monochrome tracks audio failed: {type(exc).__name__}: {exc}"
    return True, f"Monochrome tracks API answering, first {received // 1024} KB of FLAC in {elapsed:.1f}s"
