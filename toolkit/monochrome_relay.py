"""Monochrome audio through Indiachrome's fixed relay protocol.

Deezer identifies the requested ISRC. The relay matches its title, artist,
album, duration, and explicit flag, then issues a temporary stream URL. Unlike
the retired tracks API, it does not expose the matched recording's ISRC, so
we also check the real audio header, bitrate, and duration before offering the
result. Anonymous playback prefers the 320 kbps AAC its own player streams
(`/catalog-resolve`, an MP4 with its index up front) and falls back to the
320 kbps MP3 rendition (`/match` then `/resolve`).
"""

from collections import OrderedDict
from io import BytesIO
from pathlib import Path
import re
import threading
import time
from urllib.parse import urljoin, urlsplit

import httpx
from mutagen.mp3 import MP3, BitrateMode
from mutagen.mp4 import MP4

from core.constants import (
    MONOCHROME_RELAY_API_URL,
    MONOCHROME_STREAM_CACHE_SIZE,
    MONOCHROME_STREAM_CACHE_TTL,
    MONOCHROME_STREAM_PROBE_BYTES,
    TIMEOUT_MONOCHROME_SEARCH,
    TIMEOUT_MONOCHROME_STREAM_PROBE,
)
from toolkit import deezer

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
    "Accept": "application/json",
    "X-Relay-Client": "relay/2",
}
_ISRC_RE = re.compile(r"[A-Z]{2}[A-Z0-9]{3}\d{7}\Z")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{1,4096}\Z")
_RETRY_STATUSES = {429, 502, 503, 504}
_AAC_PROBE_BYTES = 524288
_cache_lock = threading.Lock()
_streams: OrderedDict[str, tuple[dict, float]] = OrderedDict()


class RecordingMismatch(ValueError):
    """The relay answered, but its audio is not a usable match."""


def api_base() -> str:
    return MONOCHROME_RELAY_API_URL


def _request(method: str, path: str, **kwargs) -> dict:
    for attempt in range(3):
        response = httpx.request(
            method, f"{api_base()}{path}", headers=_HEADERS,
            timeout=TIMEOUT_MONOCHROME_SEARCH, **kwargs,
        )
        if response.status_code not in _RETRY_STATUSES or attempt == 2:
            break
        time.sleep(0.2 * (attempt + 1))
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict) or body.get("error"):
        raise RuntimeError("Indiachrome relay returned an invalid response")
    return body


def _stream_url(value) -> str:
    """Only the relay's opaque stream handles are part of this protocol."""
    if not isinstance(value, str):
        return ""
    url = urljoin(f"{api_base()}/", value)
    parsed, base = urlsplit(url), urlsplit(api_base())
    if ((parsed.scheme, parsed.netloc) != (base.scheme, base.netloc)
            or parsed.query or parsed.fragment
            or not re.fullmatch(r"/s/[A-Za-z0-9_-]{1,4096}", parsed.path)):
        return ""
    return url


def _check_duration(actual: float, expected: float) -> None:
    # Deezer rounds to whole seconds. More slack than this invites radio edits
    # and thirty-second tasters to impersonate the album recording.
    if expected <= 0 or actual <= 0 or abs(actual - expected) > max(2, expected * 0.01):
        raise RecordingMismatch(f"Audio duration {actual:.1f}s does not match {expected:.1f}s")


def _check_mp3(audio: MP3, size: int, duration: float) -> None:
    """Check the actual encoding and size, including misleading full-length headers."""
    info = audio.info
    if (info.sketchy or info.layer != 3 or info.bitrate < 300000
            or info.bitrate_mode not in (BitrateMode.CBR, BitrateMode.UNKNOWN)):
        raise RecordingMismatch("Relay stream is not a constant-bitrate 320 kbps MP3")
    # A stale Xing/Info header can still claim the original duration after a
    # server has shortened the body to a preview. Check the bytes as well.
    _check_duration((size - info.frame_offset) * 8 / info.bitrate, duration)


def _check_aac(audio: MP4, size: int, duration: float) -> None:
    """Check the codec, bitrate and duration, and that the body is all there."""
    info = audio.info
    if not str(info.codec or "").startswith("mp4a") or info.bitrate < 300000:
        raise RecordingMismatch("Relay stream is not a 320 kbps AAC")
    _check_duration(info.length, duration)
    # The index states the full length even when the body has been cut down to a
    # preview, so the bytes have to add up as well. Container overhead only adds.
    if size * 8 < info.bitrate * duration * 0.95:
        raise RecordingMismatch(f"Relay AAC is {size // 1024} KB, too short for {duration:.0f}s")


def _probe(url: str, duration: float, required: int = 65536, fmt: str = "mp3") -> tuple[int, float]:
    """Read bounded audio and check its encoding and complete stream size."""
    # An MP4's index grows with the track (about 45 KB for four minutes), so the
    # AAC probe reads enough to hold it whole for anything under three-quarters
    # of an hour.
    keep = _AAC_PROBE_BYTES if fmt == "aac" else 65536
    required = max(required, keep)
    started = time.monotonic()
    received = 0
    prefix = b""
    with httpx.stream(
        "GET", url, headers={**_HEADERS, "Accept": "*/*", "Range": f"bytes=0-{required - 1}"},
        timeout=TIMEOUT_MONOCHROME_STREAM_PROBE, follow_redirects=True,
    ) as response:
        response.raise_for_status()
        content_range = re.fullmatch(r"bytes 0-\d+/(\d+)", response.headers.get("content-range", ""))
        size = (int(content_range[1]) if content_range else
                int(response.headers.get("content-length", "0")) if response.status_code == 200 else 0)
        for chunk in response.iter_bytes(chunk_size=65536):
            received += len(chunk)
            if len(prefix) < keep:
                prefix = (prefix + chunk)[:keep]
            if time.monotonic() - started > TIMEOUT_MONOCHROME_STREAM_PROBE:
                raise TimeoutError(f"Monochrome audio too slow: {received // 1024} KB received")
            if received >= required:
                break
    if received < required:
        raise RecordingMismatch(f"Monochrome audio broke off after {received // 1024} KB")
    try:
        if fmt == "aac":
            _check_aac(MP4(BytesIO(prefix)), size, duration)
        else:
            _check_mp3(MP3(BytesIO(prefix)), size, duration)
    except RecordingMismatch:
        raise
    except Exception as exc:
        raise RecordingMismatch(f"Relay stream is not a usable {fmt.upper()}") from exc
    return received, time.monotonic() - started


def _normalise(track: dict, url: str, fmt: str = "mp3") -> dict:
    album = track.get("album") or {}
    return {
        "id": str(track.get("id") or ""), "isrc": track["isrc"].strip().upper(),
        "title": track["title"], "artistNames": [track["artist"]["name"]],
        "artwork": album.get("cover_big") or album.get("cover") or "",
        "duration": track["duration"] * 1000, "playable": True, "_stream_url": url, "_quality": f"{fmt.upper()} 320kbps", "_provider": "indiachrome", "_format": fmt,
    }


def _resolve_aac(track: dict, payload: dict) -> dict | None:
    """Ask for the 320 kbps AAC the relay's own player streams; None if it has none."""
    resolved = _request("POST", "/catalog-resolve", json={**payload, "isrc": track["isrc"].strip().upper()})
    url = _stream_url(resolved.get("url"))
    if (str(resolved.get("format") or "").lower() != "aac"
            or str(resolved.get("bitrate")) != "320000" or not url):
        return None
    _probe(url, payload["duration"], fmt="aac")
    return _normalise(track, url, "aac")


def _resolve_track(track: dict) -> dict | None:
    """Request anonymous 320 kbps AAC, then MP3, trying the secondary match when necessary."""
    artist = (track.get("artist") or {}).get("name") or ""
    duration = track.get("duration") or 0
    if not (track.get("title") and artist and duration > 0):
        return None
    payload = {
        "title": track["title"], "artist": artist,
        "album": (track.get("album") or {}).get("title") or "", "duration": duration,
    }
    if isinstance(track.get("explicit_lyrics"), bool):
        payload["explicit"] = track["explicit_lyrics"]
    failure = None
    try:
        aac = _resolve_aac(track, payload)
        if aac:
            return aac
    except (RecordingMismatch, RuntimeError):
        pass  # no usable AAC, or an error body saying so; the MP3 may still be there
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code not in (403, 404, 410, 422):
            failure = exc
    except (httpx.TransportError, TimeoutError) as exc:
        failure = exc
    match = _request("POST", "/match", json=payload)
    tokens = [value for value in (match.get("id"), match.get("fallbackId")) if isinstance(value, str)]
    for token in dict.fromkeys(tokens):
        if not _TOKEN_RE.fullmatch(token):
            continue
        try:
            resolved = _request("GET", "/resolve", params={"id": token, "q": "320"})
            if str(resolved.get("format") or "").lower() != "mp3":
                continue
            url = _stream_url(resolved.get("url"))
            if not url:
                continue
            _probe(url, duration)
            return _normalise(track, url)
        except RecordingMismatch:
            continue
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (403, 404, 410, 422):
                continue
            failure = exc
        except (httpx.TransportError, TimeoutError) as exc:
            failure = exc
    if failure:
        raise failure
    return None


def find_track(isrc: str, artist: str, title: str) -> dict | None:
    """Identify an ISRC, then prove that the relay serves a matching 320 kbps AAC or MP3."""
    isrc = (isrc or "").strip().upper()
    if not (_ISRC_RE.fullmatch(isrc) and title):
        return None
    with _cache_lock:
        cached = _streams.get(isrc)
        if cached and time.monotonic() - cached[1] < MONOCHROME_STREAM_CACHE_TTL:
            _streams.move_to_end(isrc)
            return dict(cached[0])
        _streams.pop(isrc, None)
    try:
        track = deezer.get(f"/track/isrc:{isrc}")
    except deezer.DeezerError as exc:
        # Deezer's DataException 800 means an unknown recording. A catalogue
        # outage is different and must reach the source as a transport failure.
        if re.search(r"['\"]code['\"]:\s*800\b", str(exc)):
            return None
        raise
    if str(track.get("isrc") or "").strip().upper() != isrc:
        return None
    result = _resolve_track(track)
    if result:
        with _cache_lock:
            _streams[isrc] = (result, time.monotonic())
            while len(_streams) > MONOCHROME_STREAM_CACHE_SIZE:
                _streams.popitem(last=False)
    return dict(result) if result else None


def track_id(track: dict) -> str:
    value = str(track.get("trackId") or track.get("id") or "").strip()
    return value if value.isdigit() else ""


def search_tracks(query: str, limit: int = 25) -> list[dict]:
    """A plain Deezer search, with the relay checking each recording's audio."""
    results = []
    for item in deezer.search_tracks(query, max(1, min(limit, 50))):
        isrc = item.get("isrc") or ""
        if not isrc and item.get("id"):
            item = deezer.track(item["id"])
            isrc = item.get("isrc") or ""
        found = find_track(isrc, "", item.get("title") or "")
        if found:
            results.append(found)
    return results


def resolve_stream_url(isrc: str, artist: str, title: str) -> str | None:
    track = find_track(isrc, artist, title)
    return track["_stream_url"] if track else None


def stream_recording(stream_url: str) -> dict:
    """Snapshot identity before downloading; other searches may evict the cache."""
    with _cache_lock:
        expected = next((row[0] for row in _streams.values()
                         if row[0]["_stream_url"] == stream_url), None)
    if not expected:
        raise RecordingMismatch("Stream metadata expired; resolve the recording again")
    return {"isrc": expected["isrc"], "duration": expected["duration"],
            "format": expected.get("_format", "mp3")}


def validate_download(path: Path, expected: dict) -> None:
    """Recheck the complete file before the pipeline can retag it as requested."""
    if path.suffix == ".m4a":
        _check_aac(MP4(path), path.stat().st_size, expected["duration"] / 1000)
        return
    audio = MP3(path)
    _check_mp3(audio, path.stat().st_size, expected["duration"] / 1000)
    _check_duration(audio.info.length, expected["duration"] / 1000)
    embedded = (audio.tags or {}).get("TSRC") or []
    if embedded and expected["isrc"] not in [value.strip().upper() for value in embedded]:
        raise RecordingMismatch("Downloaded MP3 carries a different ISRC")


def fetch_release_info(release_id: str) -> dict:
    """Legacy monochrome.st release links still belong to its retired catalogue."""
    response = httpx.get(
        f"https://tracks.monochrome.st/releases/{release_id}", headers=_HEADERS,
        timeout=TIMEOUT_MONOCHROME_SEARCH, follow_redirects=True,
    )
    response.raise_for_status()
    body = response.json()
    artists = body.get("artists") or []
    artist = (artists[0].get("name") or artists[0].get("displayName")) if artists else None
    return {"artist": artist or None, "album": body.get("title") or None}


def health() -> tuple[bool, str]:
    """Prove the current resolver and the first megabyte of actual AAC or MP3 audio."""
    try:
        # Creep has no AAC on the relay, and its MP3 wants a sign-in these days.
        track = find_track("USGF19942505", "Nirvana", "Lithium")
        if not track:
            return False, "Indiachrome relay has no matching 320 kbps AAC or MP3 for the probe track"
        received, elapsed = _probe(track["_stream_url"], track["duration"] / 1000,
                                   MONOCHROME_STREAM_PROBE_BYTES, track.get("_format", "mp3"))
    except Exception as exc:
        # Never include a temporary stream token in logs or the source-health API.
        return False, f"Indiachrome relay audio failed: {type(exc).__name__}"
    return True, f"Indiachrome relay answering, first {received // 1024} KB of {track['_quality']} in {elapsed:.1f}s"
