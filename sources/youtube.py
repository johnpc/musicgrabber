"""
MusicGrabber - YouTube Source

The search and the source facts. Everything yt-dlp-shaped (cookies, retries,
bot backoff) is the toolkit in ytdlp.py, which plenty besides this source use.
"""

import json
import re

from core.constants import (
    SEARCH_MAX_PER_SOURCE_YOUTUBE, TIER_LOSSY_192, TIMEOUT_YTDLP_SEARCH,
    YOUTUBE_SEARCH_MULTIPLIER, YOUTUBE_SEARCH_MIN_FETCH,
)
from toolkit.scoring import parse_duration, parse_result_artist_title, score_search_result_with_breakdown
from sources.base import Source, finds_something, hosts, http_alive
from core.utils import clean_title, is_valid_youtube_id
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
                **({"album": data["album"]} if data.get("album") else {}),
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
            "--", f"ytsearch{fetch_limit}:{query}",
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


# watch?v=, youtu.be/, shorts/ and live/ on www, m. and music.; IDs are 11 characters.
_VIDEO_LINK = re.compile(
    r"https?://(?:(?:www|m|music)\.)?"
    r"(?:youtube\.com/(?:watch\?(?:[^#\s]*&)?v=|shorts/|live/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})(?:[?&#]\S*)?"
)
_CHANNEL_NOISE = re.compile(r"(?:\s*-\s*Topic|VEVO)$", re.I)


def _link_search_text(data: dict) -> str:
    """'Artist - Title' to look for everywhere else, from one video's details.

    YouTube Music's own artist and track tags when it has them, then the title
    if it splits as "Artist - Title" once the "(Official Video)" is off, then
    the channel (minus VEVO and " - Topic") for the artist.
    """
    artist = (data.get("artist") or "").split(",")[0].strip()
    track = (data.get("track") or "").strip()
    if artist and track:
        return f"{artist} - {track}"
    title = clean_title(data.get("title") or "")
    split_artist, split_title = parse_result_artist_title(title)
    if split_artist and split_title:
        return f"{split_artist} - {split_title}"
    channel = _CHANNEL_NOISE.sub("", data.get("channel") or data.get("uploader") or "").strip()
    return f"{channel} - {title}" if channel and title else title


def resolve_link(text):
    """A pasted YouTube video: that video first, then a search for the song.

    A video is rarely the best copy going, so the result carries search_also
    and every source is asked for the same song beneath it. Playlist links
    without a video are Bulk Import's business, so they are not claimed.
    """
    match = _VIDEO_LINK.fullmatch((text or "").strip())
    if not match:
        return None
    video_id = match.group(1)
    cmd = [
        "yt-dlp", *_ytdlp_base_args(), "--dump-json", "--no-playlist", "--skip-download",
        "--ignore-no-formats-error", "--no-warnings", "--", f"https://www.youtube.com/watch?v={video_id}",
    ]
    result, timed_out = run_ytdlp_with_retries(cmd, TIMEOUT_YTDLP_SEARCH, operation=f"YouTube link {video_id}")
    if timed_out or result is None or result.returncode != 0:
        stderr = result.stderr if result is not None else ""
        print(f"YouTube link {video_id} unreadable ({classify_ytdlp_failure(stderr, timed_out=timed_out)})")
        return []
    line = next((ln for ln in result.stdout.splitlines() if ln.strip()), "")
    parsed = parse_youtube_search_results(line)
    if not parsed:
        return []
    entry = parsed[0]
    entry["search_also"] = _link_search_text(json.loads(line))
    return [entry]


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
    resolve_link=resolve_link,
    normalise_loudness=True,
    identified_by="video_id",
    unknown_quality_rank=50,
)
