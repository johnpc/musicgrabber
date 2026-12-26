"""
MusicGrabber - zvu4no Source

Russian MP3 portal with server-rendered search pages and direct MP3 links.
No auth required. Search results include artist, title, duration, optional
thumbnail, and a direct MP3 link on a subdomain of the site (h1.zvu4it.org in
November 2026, data.zvu4it.org before that).
"""

import hashlib
import html
import re
from pathlib import Path
from urllib.parse import quote

import httpx

from core.constants import (
    SEARCH_MAX_PER_SOURCE_ZVU4NO, TIER_LOSSY_320,
    TIMEOUT_ZVU4NO_DOWNLOAD, TIMEOUT_ZVU4NO_SEARCH,
)
from toolkit.scoring import score_search_result_with_breakdown, parse_duration
from sources.base import Source, clock_seconds, finds_something, hosts, html_text, http_alive, stream_url_preview

_BASE_URL = "https://zvu4it.org"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
    "Referer": _BASE_URL + "/",
}

# Each result opens with this div. Splitting on it, rather than matching up to
# whatever follows the last result, means a new footer cannot quietly eat the
# final track: the old pattern waited for one that had been replaced by a
# paginator, and every search came back one result short.
_BLOCK_START = '<div class="f-table">'
_RE_ARTIST = re.compile(r'<div class="artist-name">\s*<a [^>]*>(.*?)</a>\s*</div>', re.DOTALL)
_RE_TITLE = re.compile(r'<div class="track-name">(.*?)</div>', re.DOTALL)
_RE_DUR = re.compile(r'<div class="time-text">(.*?)</div>', re.DOTALL)
# Host- and path-agnostic: the site rebranded from zvu4no.org to zvu4it.org,
# then moved its links from //data.<host>/download-track/<file>.mp3 to
# //h1.<host>/mp3-download/<token>/<hash>/<file>.mp3, each time under our feet.
# Take any MP3 link the download button points at, then keep only those on
# the site's own hosts (`is_zvu4no_url`), since automatic picks fetch a result
# without passing the browser's source_url check.
_RE_HREF = re.compile(r'<a class="mp3" href="(//[a-z0-9.-]+/[^"]+\.mp3)"', re.DOTALL)
_RE_IMG = re.compile(r'<img src="(//img\.[a-z0-9.-]+/[^"]+)"', re.DOTALL)


# The site rebranded from zvu4no.org and serves audio off its own subdomains.
is_zvu4no_url = hosts("zvu4it.org")


def search_zvu4no(query: str, limit: int) -> list[dict]:
    """Search the current zvu4no host and return normalised result dicts."""
    try:
        url = f"{_BASE_URL}/tracks/{quote(query)}"
        resp = httpx.get(url, headers=_HEADERS, timeout=TIMEOUT_ZVU4NO_SEARCH, follow_redirects=True)
        resp.raise_for_status()

        results = []
        seen_urls = set()
        for block in resp.text.split(_BLOCK_START)[1:]:
            artist_m = _RE_ARTIST.search(block)
            title_m = _RE_TITLE.search(block)
            dur_m = _RE_DUR.search(block)
            href_m = _RE_HREF.search(block)
            if not (artist_m and title_m and href_m):
                continue

            artist = html_text(artist_m.group(1))
            title = html_text(title_m.group(1))
            dur = html_text(dur_m.group(1)) if dur_m else ""
            href = "https:" + html.unescape(href_m.group(1))
            if href in seen_urls or not is_zvu4no_url(href):
                continue
            seen_urls.add(href)

            duration_secs = clock_seconds(dur)
            combined_title = f"{artist} - {title}" if artist else title
            relevance_score, score_breakdown = score_search_result_with_breakdown(
                combined_title, artist, query,
                duration_seconds=duration_secs or None,
                view_count=None,
            )
            # Direct MP3s are useful, but observed bitrate varies. Keep this modest
            # and let existing title/duration scoring do the real work.
            relevance_score += 10
            score_breakdown.append("source_quality=+10")

            img_m = _RE_IMG.search(block)
            thumb = "https:" + html.unescape(img_m.group(1)) if img_m else ""
            video_id = "zv_" + hashlib.md5(href.encode(), usedforsecurity=False).hexdigest()[:12]

            results.append({
                "video_id": video_id,
                "title": title,
                "channel": artist,
                "duration": parse_duration(duration_secs) if duration_secs else dur,
                "thumbnail": thumb,
                "is_playlist": False,
                "video_count": None,
                "source": "zvu4no",
                "source_url": href,
                "quality": "MP3",
                "relevance_score": relevance_score,
                "score_breakdown": score_breakdown,
                "slskd_username": None,
                "slskd_filename": None,
                "slskd_size": None,
            })

        results.sort(key=lambda x: x["relevance_score"], reverse=True)
        return results

    except Exception as e:
        print(f"zvu4no search error: {e}")
        return []


def download_zvu4no_track(download_url: str, output_path: Path) -> None:
    """Stream a zvu4no track directly to output_path."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with httpx.stream(
        "GET",
        download_url,
        headers=_HEADERS,
        timeout=TIMEOUT_ZVU4NO_DOWNLOAD,
        follow_redirects=True,
    ) as resp:
        resp.raise_for_status()
        expected_size = int(resp.headers.get("content-length", 0))
        with open(output_path, "wb") as f:
            for chunk in resp.iter_bytes(chunk_size=16384):
                f.write(chunk)

    actual_size = output_path.stat().st_size
    if actual_size == 0:
        output_path.unlink(missing_ok=True)
        raise RuntimeError("zvu4no download produced an empty file")
    if expected_size > 0 and actual_size < expected_size:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(f"zvu4no download truncated: got {actual_size} of {expected_size} bytes")


def _download(source_url: str, output_path: Path, artist: str = "", title: str = "") -> None:
    download_zvu4no_track(source_url, output_path)


SOURCE = Source(
    id="zvu4no",
    label="zvu4no",
    badge="ZV",
    colour="#7a6aee",
    pipeline="direct",
    search=search_zvu4no,
    health=finds_something(search_zvu4no, lambda: http_alive(_BASE_URL)),
    owns_url=is_zvu4no_url,
    expected_hosts="zvu4it.org",
    # It says "MP3" and nothing about the bitrate, so this is a guess.
    estimate_tier=lambda result: (TIER_LOSSY_320, False),
    max_per_search=SEARCH_MAX_PER_SOURCE_ZVU4NO,
    download=_download,
    preview=stream_url_preview,
    normalise_loudness=True,
    unknown_quality_rank=80,
)
