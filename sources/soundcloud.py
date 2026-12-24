"""
MusicGrabber - SoundCloud Source

Downloads and previews go through yt-dlp (the toolkit in ytdlp.py). Search asks
SoundCloud's own api-v2 directly, with the public client_id its web player uses,
because the answer says which tracks can be downloaded at all.

The public API identifies protected and preview-only streams before results
reach the UI. Without a configured Widevine device those tracks stay hidden.
A valid device enables the isolated DRM helper for supported CTR/AAC streams;
ordinary uploads continue through the normal yt-dlp pipeline.
"""

import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import httpx

from core.constants import (
    SEARCH_MAX_PER_SOURCE_SOUNDCLOUD, TIER_LOSSY_192, TIMEOUT_SOUNDCLOUD_SEARCH,
    SOUNDCLOUD_SEARCH_MULTIPLIER, SOUNDCLOUD_SEARCH_MIN_FETCH, TIMEOUT_YTDLP_DOWNLOAD,
)
from toolkit.matching import volume_clash
from toolkit.scoring import parse_duration, score_search_result_with_breakdown
from sources.base import Source, hosts, http_alive
from toolkit.ytdlp import stream_url
from toolkit import soundcloud_drm

owns_soundcloud_url = hosts("soundcloud.com", "snd.sc")
# The web player's script bundles, one of which carries the client_id.
_is_soundcloud_asset = hosts("sndcdn.com")

_SITE_URL = "https://soundcloud.com/"
_SEARCH_URL = "https://api-v2.soundcloud.com/search/tracks"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36",
}
_RE_SCRIPT_SRC = re.compile(r'<script[^>]+src="([^"]+)"')
_RE_CLIENT_ID = re.compile(r'client_id\s*:\s*"([0-9a-zA-Z]{32})"')
# "-large.jpg" is 100px; the same artwork comes at 500px for the asking.
_RE_ARTWORK_SIZE = re.compile(r"-large\.(?:jpg|png)$")

_client_id = ""
_client_id_lock = threading.Lock()


def _scrape_client_id() -> str:
    """The client_id SoundCloud's web player uses, read out of its own scripts.

    yt-dlp's trick, and like yt-dlp we read the bundles from the end, where the
    key usually lives.
    """
    page = httpx.get(_SITE_URL, headers=_HEADERS, timeout=TIMEOUT_SOUNDCLOUD_SEARCH, follow_redirects=True)
    page.raise_for_status()
    for src in reversed(_RE_SCRIPT_SRC.findall(page.text)):
        if not _is_soundcloud_asset(src):
            continue
        try:
            script = httpx.get(src, headers=_HEADERS, timeout=TIMEOUT_SOUNDCLOUD_SEARCH)
        except httpx.HTTPError:
            continue
        if match := _RE_CLIENT_ID.search(script.text):
            return match.group(1)
    raise LookupError("no client_id in SoundCloud's scripts")


def _get_client_id(stale: str = "") -> str:
    """The cached client_id, scraped afresh when there is none or `stale` was turned away.

    Passing the refused key along means two searches refused at once scrape once.
    """
    global _client_id
    with _client_id_lock:
        if not _client_id or _client_id == stale:
            _client_id = _scrape_client_id()
        return _client_id


def _search_tracks(query: str, limit: int) -> list[dict]:
    def ask(client_id: str) -> httpx.Response:
        return httpx.get(
            _SEARCH_URL,
            params={"q": query, "limit": limit, "client_id": client_id},
            headers=_HEADERS,
            timeout=TIMEOUT_SOUNDCLOUD_SEARCH,
        )

    client_id = _get_client_id()
    resp = ask(client_id)
    if resp.status_code in (401, 403):
        # The key changes when SoundCloud deploys; read the new one and ask again.
        resp = ask(_get_client_id(stale=client_id))
    resp.raise_for_status()
    return resp.json().get("collection") or []


def _downloadable(track: dict, *, allow_drm: bool = False) -> bool:
    """At least one stream yt-dlp can fetch in full.

    Label tracks come only as ctr-/cbc-encrypted HLS (Widevine, FairPlay), and
    Go+ tracks only as a 30-second snippet to anyone not paying; one is a
    failure and the other a very short song. A geo-blocked track lists none.
    """
    for transcoding in (track.get("media") or {}).get("transcodings") or []:
        protocol = (transcoding.get("format") or {}).get("protocol") or ""
        if transcoding.get("snipped"):
            continue
        if not protocol.startswith(("ctr-", "cbc-")):
            return True
        if allow_drm and protocol == "ctr-encrypted-hls" and (transcoding.get("preset") or "").startswith("aac"):
            return True
    return False


def _result_of(track: dict, query: str | None) -> dict:
    """One api-v2 track as a search result."""
    user = track.get("user") or {}
    title = track.get("title") or "Unknown"
    channel = user.get("username") or "Unknown"
    duration_secs = (track.get("duration") or 0) / 1000
    relevance_score, score_breakdown = score_search_result_with_breakdown(
        title, channel, query,
        duration_seconds=duration_secs or None,
        view_count=track.get("playback_count"),
    )
    artwork = track.get("artwork_url") or user.get("avatar_url") or ""
    return {
        "video_id": str(track.get("id", "")),
        "title": title,
        "channel": channel,
        "duration": parse_duration(duration_secs) if duration_secs else "",
        "thumbnail": _RE_ARTWORK_SIZE.sub("-t500x500.jpg", artwork),
        "is_playlist": False,
        "video_count": None,
        "source": "soundcloud",
        "source_url": track.get("permalink_url") or "",
        "quality": None,
        "relevance_score": relevance_score,
        "score_breakdown": score_breakdown,
        "slskd_username": None,
        "slskd_filename": None,
        "slskd_size": None,
    }


def search_soundcloud(query: str, limit: int) -> list[dict]:
    """Search SoundCloud, leaving out the tracks it will not let anyone download."""
    try:
        fetch_limit = max(limit * SOUNDCLOUD_SEARCH_MULTIPLIER, SOUNDCLOUD_SEARCH_MIN_FETCH)
        tracks = _search_tracks(query, fetch_limit)
    except Exception as e:
        print(f"SoundCloud search error: {e}")
        return []

    allow_drm = soundcloud_drm.available()
    results = [
        _result_of(track, query) for track in tracks
        if track.get("kind") == "track"
        and not volume_clash(query, track.get("title") or "")
        and _downloadable(track, allow_drm=allow_drm)
    ]
    results.sort(key=lambda x: x["relevance_score"], reverse=True)
    return results[:limit]


def _health() -> tuple[bool, str]:
    """The site answers and its client_id can be read, which is what search breaks on first."""
    alive, reason = http_alive(_SITE_URL, method="HEAD")
    if not alive:
        return alive, reason
    try:
        _get_client_id()
    except Exception as exc:
        return False, f"cannot read SoundCloud's client_id ({exc})"
    return True, ""


def _preview(video_id: str, source_url: str, artist: str = "", title: str = "") -> str:
    if not source_url:
        raise ValueError("SoundCloud preview requires url parameter")
    # Preview fetches from inside the container too, so it gets the same
    # doorman as downloads.
    if not owns_soundcloud_url(source_url):
        raise ValueError("source_url does not belong to soundcloud (expected soundcloud.com, snd.sc)")
    # A direct HTTP MP3 when a track still has one (http_mp3_1_0 on older
    # tracks, http_mp3_standard on newer). By 2026-11-02 none did, so this
    # lands on the HLS AAC (.m3u8), which Chrome (156 checked), Edge and
    # Safari play natively and Firefox does not.
    # No cookies: those are YouTube's business.
    try:
        return stream_url(source_url, "http_mp3_1_0/http_mp3_standard/bestaudio[protocol=http]/best")
    except RuntimeError:
        if soundcloud_drm.available():
            raise LookupError("SoundCloud preview unavailable. Protected tracks can be downloaded to listen.") from None
        raise


_diagnostic_lock = threading.Lock()


def run_download_diagnostic(verify_audio, query: str = "") -> dict:
    """Check the private device and a complete protected download, then remove it."""
    started = time.monotonic()
    steps = []
    if not _diagnostic_lock.acquire(blocking=False):
        return {"success": False, "busy": True, "message": "A SoundCloud test is already running.",
                "steps": [], "hint": "", "elapsed": 0}
    try:
        ready, detail = soundcloud_drm.device_status()
        steps.append({"name": "Device file", "status": "ok" if ready else "fail", "detail": detail})
        if not ready:
            return {"success": False, "message": "SoundCloud protected downloads are not configured.",
                    "steps": steps, "hint": detail, "elapsed": round(time.monotonic() - started, 1)}
        with tempfile.TemporaryDirectory(prefix="mg-soundcloud-test-") as folder:
            command = soundcloud_drm.command([
                "yt-dlp", "--no-playlist", "-f", "bestaudio", "--no-warnings",
                "-o", str(Path(folder) / "probe.%(ext)s"),
                "--", "https://soundcloud.com/da-fokin/sonnenfinsternis",
            ])
            result = subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT_YTDLP_DOWNLOAD)
            if result.returncode:
                raise RuntimeError("Protected download failed. The device may be rejected or the track unavailable.")
            target = next(Path(folder).glob("*.m4a"), None)
            if target is None:
                raise RuntimeError("SoundCloud returned no audio file.")
            steps.append({"name": "Protected audio downloaded", "status": "ok",
                          "detail": f"{target.stat().st_size / 1048576:.1f} MB; licence and decryption completed"})
            valid, detail = verify_audio(target)
            steps.append({"name": "Audio verified", "status": "ok" if valid else "fail", "detail": detail})
        return {"success": valid, "message": "SoundCloud protected downloads are working." if valid else "SoundCloud audio failed verification.",
                "steps": steps, "hint": "", "elapsed": round(time.monotonic() - started, 1)}
    except Exception as error:
        detail = "SoundCloud test timed out." if isinstance(error, subprocess.TimeoutExpired) else str(error)
        steps.append({"name": "Protected download", "status": "fail", "detail": detail})
        return {"success": False, "message": "SoundCloud test failed.", "steps": steps,
                "hint": "Check the device file, network, and whether SoundCloud still accepts the device.",
                "elapsed": round(time.monotonic() - started, 1)}
    finally:
        _diagnostic_lock.release()


SOURCE = Source(
    id="soundcloud",
    label="SoundCloud",
    badge="SC",
    colour="#ff5500",
    pipeline="ytdlp",
    search=search_soundcloud,
    health=_health,
    # Search returns the track permalink; yt-dlp does the rest.
    owns_url=owns_soundcloud_url,
    expected_hosts="soundcloud.com, snd.sc",
    estimate_tier=lambda result: (TIER_LOSSY_192, False),
    max_per_search=SEARCH_MAX_PER_SOURCE_SOUNDCLOUD,
    preview=_preview,
    ytdlp_command=soundcloud_drm.command,
    diagnostic=run_download_diagnostic,
    normalise_loudness=True,
    unknown_quality_rank=60,
)
