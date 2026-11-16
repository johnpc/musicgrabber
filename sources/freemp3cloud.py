"""
MusicGrabber - FreeMp3Cloud Source

MP3 search portal (g2.freemp3cloud.com) backed by the meln.top CDN. The site
is server-rendered ASP.NET: a search is a form POST that needs a session cookie
plus an antiforgery token harvested from the landing page first. The HTML it
returns lists tracks with artist, title, duration, a direct cdnm.meln.top MP3
download link, and  -  crucially  -  an "HQ" label on the good ones.

Quality is the whole story here: HQ-tagged results are 320 kbps (some 256) and
even ship embedded cover art; the un-tagged ones are a sad 128 kbps. We score
HQ at the top lossy tier and demote the rest so they only ever win when
nothing better exists.

The download URL carries its own session_key + hash, so it works later from the
download thread with no cookie needed; only the search step needs the session.
"""

import hashlib
import html
import re
from pathlib import Path

import httpx

from core.constants import (
    SEARCH_MAX_PER_SOURCE_FREEMP3CLOUD, TIER_LOSSY_320,
    TIMEOUT_FREEMP3CLOUD_SEARCH,
    TIMEOUT_FREEMP3CLOUD_DOWNLOAD,
    kbps_to_tier,
)
from toolkit.scoring import score_search_result_with_breakdown, parse_duration
from sources.base import Source, clock_seconds, declared_kbps, finds_something, hosts, html_text, http_alive, stream_url_preview

_BASE_URL = "https://g2.freemp3cloud.com"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
    "Referer": _BASE_URL + "/",
}

# Each result lives in a <div class="play-item"> ... </div>. We split on the
# opening tag and parse the fields out of each chunk individually.
_RE_TOKEN  = re.compile(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"')
_RE_ARTIST = re.compile(r'class="s-artist">(.*?)</div>', re.DOTALL)
_RE_TITLE  = re.compile(r'class="s-title">(.*?)</div>', re.DOTALL)
_RE_TIME   = re.compile(r'class="s-time">(.*?)</div>', re.DOTALL)
_RE_HREF   = re.compile(r'class="downl">\s*<a href="(https://[^"]+\.mp3[^"]*)"', re.DOTALL)
_RE_HQ     = re.compile(r'class="s-hq"')


def search_freemp3cloud(query: str, limit: int) -> list[dict]:
    """Search FreeMp3Cloud, asking a second time if the first page is empty.

    The site load-balances across subdomains and now and then one of them
    serves a results page with nothing on it, for a query that has nine results
    a moment before and after (seen three times on 2026-11-16). A fresh session
    is a fresh roll of that dice, and one retry costs a second.
    """
    results = _search_once(query, limit)
    if not results:
        results = _search_once(query, limit)
    return results


def _search_once(query: str, limit: int) -> list[dict]:
    """One search of FreeMp3Cloud, as normalised result dicts.

    On any error returns [] rather than raising  -  a flaky source should
    degrade gracefully, not sink the whole multi-source search.
    """
    try:
        with httpx.Client(
            headers=_HEADERS,
            timeout=TIMEOUT_FREEMP3CLOUD_SEARCH,
            follow_redirects=True,
        ) as client:
            # Step 1: landing page hands us the session cookie + antiforgery token.
            # g2 currently 301s to a2 (load-balanced subdomain, changes without
            # warning), and a POST to the pre-redirect URL gets silently downgraded
            # to a GET by the redirect follow, so post to wherever we actually
            # landed rather than back to _BASE_URL.
            landing = client.get(_BASE_URL + "/")
            landing.raise_for_status()
            token_m = _RE_TOKEN.search(landing.text)
            if not token_m:
                print("freemp3cloud: no antiforgery token on landing page")
                return []

            # Step 2: post the search; cookie travels on the client automatically.
            resp = client.post(
                str(landing.url),
                data={
                    "searchSong": query,
                    "__RequestVerificationToken": token_m.group(1),
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            resp.raise_for_status()

        results = []
        seen_urls = set()
        for block in resp.text.split('<div class="play-item">')[1:]:
            artist_m = _RE_ARTIST.search(block)
            title_m  = _RE_TITLE.search(block)
            href_m   = _RE_HREF.search(block)
            if not (title_m and href_m):
                continue

            href = html.unescape(href_m.group(1))
            if href in seen_urls:
                continue
            seen_urls.add(href)

            artist = html_text(artist_m.group(1)) if artist_m else ""
            title  = html_text(title_m.group(1))
            time_m = _RE_TIME.search(block)
            dur    = html_text(time_m.group(1)) if time_m else ""
            is_hq  = bool(_RE_HQ.search(block))

            duration_secs = clock_seconds(dur)
            combined_title = f"{artist} - {title}" if artist else title
            relevance_score, score_breakdown = score_search_result_with_breakdown(
                combined_title, artist, query,
                duration_seconds=duration_secs or None,
                view_count=None,
            )
            # HQ results are genuine 320 kbps, so they get the same top lossy
            # bonus as other 320kbps sources. The un-tagged ones are 128 kbps;
            # give them a token +5 so they only surface when nothing better turned up.
            if is_hq:
                relevance_score += 30
                score_breakdown.append("source_quality=+30 (HQ)")
                quality_label = "320kbps"
            else:
                relevance_score += 5
                score_breakdown.append("source_quality=+5 (non-HQ)")
                quality_label = "128kbps"

            video_id = "fmc_" + hashlib.md5(href.encode(), usedforsecurity=False).hexdigest()[:12]

            results.append({
                "video_id": video_id,
                "title": title,
                "channel": artist,
                "duration": parse_duration(duration_secs) if duration_secs else dur,
                "thumbnail": "",
                "is_playlist": False,
                "video_count": None,
                "source": "freemp3cloud",
                "source_url": href,
                "quality": quality_label,
                "relevance_score": relevance_score,
                "score_breakdown": score_breakdown,
                "slskd_username": None,
                "slskd_filename": None,
                "slskd_size": None,
            })

        if not results:
            # Say what came back, so an empty search can be told from a changed page.
            print(
                f"freemp3cloud: no results from {resp.url.host} for {query!r} "
                f"({len(resp.text)} bytes, {resp.text.count('play-item')} result blocks)"
            )
        results.sort(key=lambda x: x["relevance_score"], reverse=True)
        return results

    except Exception as e:
        print(f"freemp3cloud search error: {e}")
        return []


def download_freemp3cloud_track(download_url: str, output_path: Path) -> None:
    """Stream a FreeMp3Cloud track directly to output_path.

    The download URL embeds its own session_key + hash, so no cookie is needed
    here even though it was captured in a separate search session. Raises on any
    HTTP or I/O error.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with httpx.stream(
        "GET",
        download_url,
        headers=_HEADERS,
        timeout=TIMEOUT_FREEMP3CLOUD_DOWNLOAD,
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
        raise RuntimeError("FreeMp3Cloud download produced an empty file")
    if expected_size > 0 and actual_size < expected_size:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(f"FreeMp3Cloud download truncated: got {actual_size} of {expected_size} bytes")


def _estimate_tier(result: dict) -> tuple[int, bool]:
    """It declares 320kbps (HQ) or 128kbps up front; believed, not verified."""
    kbps = declared_kbps(result.get("quality") or "")
    return (kbps_to_tier(kbps) if kbps else TIER_LOSSY_320), False


def _download(source_url: str, output_path: Path, artist: str = "", title: str = "") -> None:
    download_freemp3cloud_track(source_url, output_path)


SOURCE = Source(
    id="freemp3cloud",
    label="FreeMp3Cloud",
    badge="FMC",
    colour="#3a2fd6",
    pipeline="direct",
    search=search_freemp3cloud,
    health=finds_something(search_freemp3cloud, lambda: http_alive(_BASE_URL)),
    # Search runs on freemp3cloud.com, the actual MP3s come off meln.top.
    owns_url=hosts("freemp3cloud.com", "meln.top"),
    expected_hosts="freemp3cloud.com, meln.top",
    estimate_tier=_estimate_tier,
    max_per_search=SEARCH_MAX_PER_SOURCE_FREEMP3CLOUD,
    download=_download,
    preview=stream_url_preview,
    normalise_loudness=True,
    unknown_quality_rank=90,
)
