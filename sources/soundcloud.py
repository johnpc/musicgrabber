"""
MusicGrabber - SoundCloud Source

Search and download both go through yt-dlp (the toolkit in ytdlp.py), so this
is mostly facts: whose URLs these are, and how to coax a browser-playable
preview out of a site that prefers HLS.
"""

import json

from core.constants import (
    SEARCH_MAX_PER_SOURCE_SOUNDCLOUD, TIER_LOSSY_192, TIMEOUT_YTDLP_SEARCH,
    SOUNDCLOUD_SEARCH_MULTIPLIER, SOUNDCLOUD_SEARCH_MIN_FETCH,
)
from toolkit.scoring import parse_duration, score_search_result_with_breakdown
from sources.base import Source, hosts, http_alive
from toolkit.ytdlp import run_ytdlp_with_retries, stream_url

owns_soundcloud_url = hosts("soundcloud.com", "snd.sc")


def parse_soundcloud_search_results(stdout: str, query: str | None = None) -> list[dict]:
    """Parse yt-dlp JSON output from an scsearch query."""
    results = []
    for line in stdout.strip().split("\n"):
        if not line:
            continue
        try:
            data = json.loads(line)
            # SoundCloud sets are 'playlist' type  -  skip them for single-track search
            is_playlist = data.get("_type") == "playlist"
            if is_playlist:
                continue

            title = data.get("title", "Unknown")
            # SoundCloud uses 'uploader' rather than 'channel'
            channel = data.get("uploader", data.get("channel", "Unknown"))
            duration_secs = data.get("duration") or 0
            views = data.get("view_count")
            relevance_score, score_breakdown = score_search_result_with_breakdown(
                title, channel, query,
                duration_seconds=duration_secs or None,
                view_count=views,
            )

            results.append({
                "video_id": data.get("id", ""),
                "title": title,
                "channel": channel,
                "duration": parse_duration(duration_secs) if duration_secs else "",
                "thumbnail": data.get("thumbnail", ""),
                "is_playlist": False,
                "video_count": None,
                "source": "soundcloud",
                "source_url": data.get("webpage_url", data.get("url", "")),
                "quality": None,
                "relevance_score": relevance_score,
                "score_breakdown": score_breakdown,
                "slskd_username": None,
                "slskd_filename": None,
                "slskd_size": None,
            })
        except json.JSONDecodeError:
            continue
    return results


def search_soundcloud(query: str, limit: int) -> list[dict]:
    """Search SoundCloud via yt-dlp and return normalised results."""
    try:
        fetch_limit = max(limit * SOUNDCLOUD_SEARCH_MULTIPLIER, SOUNDCLOUD_SEARCH_MIN_FETCH)

        cmd = [
            "yt-dlp",
            "--dump-json",
            "--flat-playlist",
            "--no-warnings",
            f"scsearch{fetch_limit}:{query}",
        ]

        result, timed_out = run_ytdlp_with_retries(
            cmd,
            TIMEOUT_YTDLP_SEARCH,
            allow_cookie_fallback=False,
            operation=f"SoundCloud search for '{query}'",
        )

        if timed_out or result is None or result.returncode != 0:
            return []

        results = parse_soundcloud_search_results(result.stdout, query=query)
        results.sort(key=lambda x: x["relevance_score"], reverse=True)
        return results[:limit]

    except Exception as e:
        print(f"SoundCloud search error: {e}")
        return []


def _preview(video_id: str, source_url: str, artist: str = "", title: str = "") -> str:
    if not source_url:
        raise ValueError("SoundCloud preview requires url parameter")
    # Preview fetches from inside the container too, so it gets the same
    # doorman as downloads.
    if not owns_soundcloud_url(source_url):
        raise ValueError("source_url does not belong to soundcloud (expected soundcloud.com, snd.sc)")
    # SoundCloud returns HLS (.m3u8) for bestaudio which browsers can't
    # play natively, so prefer the direct HTTP MP3 stream for previews.
    # Format IDs vary by track: older ones use http_mp3_1_0, newer ones
    # use http_mp3_standard. Both resolve to a direct .mp3 on cf-media.sndcdn.com.
    # No cookies: those are YouTube's business.
    return stream_url(source_url, "http_mp3_1_0/http_mp3_standard/bestaudio[protocol=http]/best")


SOURCE = Source(
    id="soundcloud",
    label="SoundCloud",
    badge="SC",
    colour="#ff5500",
    pipeline="ytdlp",
    search=search_soundcloud,
    health=lambda: http_alive("https://soundcloud.com", method="HEAD"),
    # Search returns the track permalink; yt-dlp does the rest.
    owns_url=owns_soundcloud_url,
    expected_hosts="soundcloud.com, snd.sc",
    estimate_tier=lambda result: (TIER_LOSSY_192, False),
    max_per_search=SEARCH_MAX_PER_SOURCE_SOUNDCLOUD,
    preview=_preview,
    normalise_loudness=True,
    unknown_quality_rank=60,
)
