"""
MusicGrabber - YouTube Source

The search and the source facts. Everything yt-dlp-shaped (cookies, retries,
bot backoff) is the toolkit in ytdlp.py, which plenty besides this source use.
"""

import json

from core.constants import (
    SEARCH_MAX_PER_SOURCE_YOUTUBE, TIER_LOSSY_192, TIMEOUT_YTDLP_SEARCH,
    YOUTUBE_SEARCH_MULTIPLIER, YOUTUBE_SEARCH_MIN_FETCH,
)
from toolkit.scoring import parse_duration, score_search_result_with_breakdown
from sources.base import Source, finds_something, hosts, http_alive
from core.utils import is_valid_youtube_id
from toolkit.ytdlp import _is_ytdlp_403, _ytdlp_base_args, classify_ytdlp_failure, run_ytdlp_with_retries, stream_url


def parse_youtube_search_results(stdout: str, query: str | None = None) -> list[dict]:
    results = []
    for line in stdout.strip().split('\n'):
        if not line:
            continue
        try:
            data = json.loads(line)
            is_playlist = data.get("_type") == "playlist" or "playlist" in data.get("ie_key", "").lower()
            video_count = data.get("playlist_count") or data.get("n_entries")

            title = data.get("title", "Unknown")
            channel = data.get("channel", data.get("uploader", "Unknown"))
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
                "duration": parse_duration(data.get("duration", 0) or 0) if not is_playlist else "",
                "thumbnail": data.get("thumbnail", f"https://i.ytimg.com/vi/{data.get('id')}/mqdefault.jpg"),
                "is_playlist": is_playlist,
                "video_count": video_count,
                "source": "youtube",
                "source_url": data.get("webpage_url") or (
                    f"https://www.youtube.com/watch?v={data.get('id')}" if data.get("id") else ""
                ),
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


def search_youtube(query: str, limit: int) -> list[dict]:
    """Search YouTube and return normalized results"""
    try:
        fetch_limit = max(limit * YOUTUBE_SEARCH_MULTIPLIER, YOUTUBE_SEARCH_MIN_FETCH)

        cmd = [
            "yt-dlp",
            *_ytdlp_base_args(),
            "--dump-json",
            "--flat-playlist",
            "--no-warnings",
            f"ytsearch{fetch_limit}:{query}",
        ]

        result, timed_out = run_ytdlp_with_retries(
            cmd,
            TIMEOUT_YTDLP_SEARCH,
            operation=f"YouTube search for '{query}'",
        )

        if timed_out or result is None or result.returncode != 0:
            stderr = result.stderr if result is not None else ""
            lower = stderr.lower()

            def _reason(err_lower: str) -> str:
                if not err_lower.strip():
                    return "unknown provider error"
                if "sign in to confirm your age" in err_lower or "age-restricted" in err_lower:
                    return "age-restricted content requires valid cookies"
                if "private video" in err_lower:
                    return "private video"
                if "video unavailable" in err_lower:
                    return "video unavailable or region-restricted"
                if "http error 429" in err_lower or "too many requests" in err_lower:
                    return "rate-limited by YouTube"
                if _is_ytdlp_403(err_lower):
                    return "request blocked (403)"
                if "unable to extract" in err_lower or "failed to extract" in err_lower:
                    return "metadata extraction failed"
                if "unable to download webpage" in err_lower or "timed out" in err_lower:
                    return "provider/network timeout"
                if "requested format is not available" in err_lower:
                    return "format manifest unavailable"
                return "provider rejected the request"

            reason = _reason(lower)
            if timed_out:
                reason = "provider/network timeout"
            print(
                f"YouTube search failed for '{query}': {reason} "
                f"({classify_ytdlp_failure(stderr, timed_out=timed_out)})"
            )
            return []

        results = parse_youtube_search_results(result.stdout, query=query)
        results.sort(key=lambda x: x["relevance_score"], reverse=True)
        return results[:limit]

    except Exception as e:
        print(f"YouTube search error: {e}")
        return []


def _preview(video_id: str, source_url: str, artist: str = "", title: str = "") -> str:
    if not is_valid_youtube_id(video_id):
        raise ValueError("Invalid YouTube video ID")
    return stream_url(
        f"https://www.youtube.com/watch?v={video_id}",
        "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best",
        _ytdlp_base_args(),
    )


SOURCE = Source(
    id="youtube",
    label="YouTube",
    badge="YT",
    colour="#ff0000",
    pipeline="ytdlp",
    search=search_youtube,
    # If YouTube responds, yt-dlp can work; no need to run a real search.
    health=finds_something(search_youtube, lambda: http_alive("https://www.youtube.com", method="HEAD")),
    # Identified by video ID at the API, but search results carry a webpage_url
    # that reaches the download worker, so it needs hosts like the rest.
    owns_url=hosts("youtube.com", "youtu.be", "youtube-nocookie.com"),
    expected_hosts="youtube.com, youtu.be, youtube-nocookie.com",
    # Lossy, rarely an upgrade; estimate low until the bytes say otherwise.
    estimate_tier=lambda result: (TIER_LOSSY_192, False),
    max_per_search=SEARCH_MAX_PER_SOURCE_YOUTUBE,
    preview=_preview,
    normalise_loudness=True,
    identified_by="video_id",
    unknown_quality_rank=50,
)
