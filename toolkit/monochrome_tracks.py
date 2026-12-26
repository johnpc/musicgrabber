"""Monochrome's public tracks API: search, match the exact ISRC, fetch FLAC.

Restored from the client before b1ca4fd: the official catalogue and direct
audio endpoints are answering again. Indiachrome now requires an account even
for its former guest MP3 route. These are different playback protocols, so the
retired frontend URL overrides remain ignored. Audio needs a playback session
(monochrome_session); stream URLs stay unsigned here and in the cache, and are
signed at the moment they are fetched, so a renewed session is always the one sent.
"""

from pathlib import Path
import re
import time

import httpx
from mutagen.flac import FLAC, StreamInfo
from mutagen.mp4 import MP4

from core.constants import (
    MONOCHROME_TRACKS_API_URL,
    MONOCHROME_STREAM_PROBE_BYTES,
    TIMEOUT_MONOCHROME_SEARCH,
    TIMEOUT_MONOCHROME_STREAM_PROBE,
)
from core.utils import artist_credit_match_score
from toolkit.matching import words_only
from toolkit.monochrome_streams import RecordingMismatch, StreamCache, check_aac, check_duration as _check_duration
from toolkit import monochrome_session

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
    "Accept": "application/json",
}
_ISRC_RE = re.compile(r"[A-Z]{2}[A-Z0-9]{3}\d{7}\Z")
_RETRY_STATUSES = {429, 502, 503, 504}
_streams = StreamCache()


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


# Stops at a dash or bracket: in "Drive feat. Guest - Live" the last word matters.
_FEAT_RE = re.compile(
    r"\s*(?:[(\[]\s*(?:feat|ft|featuring)\b[^)\]]*[)\]]"
    r"|\b(?:feat|ft|featuring)\b\.?\s(?:(?!\s[-\u2013]\s|\s*[(\[]).)*)", re.I)


def _same_recording(track: dict, artist: str, title: str, duration: float, explicit: bool | None) -> bool:
    """The one recording under a second ISRC: same title, same artist, same length.

    Stores disagree about ISRCs more than they should. Apple has Starburster as
    GBBKS2400090 and Monochrome as GBBKS2400079, both 221.45 seconds long. The
    clean and explicit cuts can match on all three, so their labels get a say.
    """
    def name(text: str) -> str:
        return words_only(_FEAT_RE.sub("", text or "")).casefold()

    names = track.get("artistNames") or []
    if isinstance(explicit, bool) and isinstance(track.get("explicit"), bool) and track["explicit"] is not explicit:
        return False
    return (abs(track["duration"] / 1000 - duration) <= 1
            and name(track.get("title")) == name(title)
            and any(artist_credit_match_score(artist, credit) >= 1 for credit in (" & ".join(names), *names[:1])))


def find_track(isrc: str, artist: str, title: str, *, duration: float | None = None,
               explicit: bool | None = None) -> dict | None:
    """The playable track with this exact ISRC; outages raise rather than miss.

    Given the recording's length in seconds as well, the same recording under
    another ISRC will do when the exact one is not stocked. The answer carries
    the ISRC Monochrome uses, so a download that asks for that gets it exactly.
    """
    isrc = (isrc or "").strip().upper()
    if not (_ISRC_RE.fullmatch(isrc) and title):
        return None
    if cached := _streams.get(isrc):
        return cached
    twin = None
    for query in _query_variants(artist, title):
        try:
            found = search_tracks(query)
        except Exception:
            if twin:
                break  # the exact ISRC might be there, but this will play
            raise
        for track in found:
            code = (track.get("isrc") or "").strip().upper()
            if (track.get("playable") is False or not track_id(track)
                    or not isinstance(track.get("duration"), (int, float))
                    or track["duration"] <= 0):
                continue
            if code == isrc:
                return _remember(track, code)
            if (twin is None and duration and _ISRC_RE.fullmatch(code)
                    and _same_recording(track, artist, title, duration, explicit)):
                twin = track
    return _remember(twin, twin["isrc"].strip().upper()) if twin else None


def _remember(track: dict, isrc: str) -> dict:
    result = {**track, "isrc": isrc,
              "_stream_url": f"{api_base()}/track/{track_id(track)}",
              "_quality": "LOSSLESS", "_provider": "tracks"}
    _streams.put(isrc, result)
    return dict(result)


def resolve_stream_url(isrc: str, artist: str, title: str) -> str | None:
    track = find_track(isrc, artist, title)
    return track["_stream_url"] if track else None


def stream_recording(stream_url: str) -> dict:
    """Snapshot identity before downloading; another search may evict the cache."""
    expected = _streams.recording(stream_url)
    return {"isrc": expected["isrc"], "duration": expected["duration"]}


def _check_flac(info, duration: float) -> None:
    if info.bits_per_sample < 16 or info.sample_rate < 44100:
        raise RecordingMismatch("Monochrome stream is below CD-quality FLAC")
    _check_duration(info.length, duration)


def _probe(url: str, duration: float) -> tuple[int, float]:
    """Read a bounded megabyte and validate FLAC's mandatory STREAMINFO block.

    Parsing just STREAMINFO avoids needing a complete embedded picture in this
    small probe. The download pipeline decodes the whole file afterwards. A
    session Monochrome turns away is dropped and replaced, once.
    """
    try:
        return _probe_once(monochrome_session.signed(url), duration)
    except httpx.HTTPStatusError as exc:
        if not monochrome_session.is_session_refusal(exc):
            raise
        monochrome_session.forget()
        return _probe_once(monochrome_session.signed(url), duration)


def _probe_once(url: str, duration: float) -> tuple[int, float]:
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


def primary_suffix(header: bytes) -> str:
    """Identify the container from its first eight bytes, before fetching the rest."""
    if header.startswith((b"fLaC", b"ID3")):
        return ".flac"
    if header[4:8] == b"ftyp":
        return ".m4a"
    raise RecordingMismatch("Monochrome returned neither FLAC nor AAC audio")


def validate_download(path: Path, expected: dict) -> Path:
    """The catalogue omits the codec. Some exact matches arrive as 320 kbps AAC."""
    with path.open("rb") as stream:
        suffix = primary_suffix(stream.read(8))
    duration = expected["duration"] / 1000
    if suffix == ".m4a":
        audio = MP4(path)
        check_aac(audio, path.stat().st_size, duration)
    else:
        audio = FLAC(path)
        _check_flac(audio.info, duration)
    embedded = audio.get("isrc") or []
    if embedded and expected["isrc"] not in [value.strip().upper() for value in embedded]:
        raise RecordingMismatch("Downloaded audio carries a different ISRC")
    return path if path.suffix == suffix else path.rename(path.with_suffix(suffix))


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
