"""
MusicGrabber - Search routes

Searching (blocking and streamed), Soulseek search, previews and artwork, and
the search log that feeds the Stats tab.
"""

import json
import re
import secrets
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from core.constants import (
    TIMEOUT_SLSKD_SEARCH, SEARCH_SLOT_WAIT_INTERACTIVE, PREVIEW_STREAM_TTL_SECONDS, SEARCH_ALL_DEADLINE,
    LYRIC_SUGGEST_TIMEOUT_SECONDS, LYRIC_MIN_WORDS,
)
from core.db import db_conn
from core.models import SearchRequest, SearchResult
from core.settings import get_setting
from downloads.media_servers import check_navidrome_duplicate, check_lidarr_duplicate
from library import lyrics_index
from library.health import music_root
from metadata.coverart import fetch_cover_art_url
from routes.common import _app_path
from routes.sources import _parked_enabled_sources
from search import lyric_suggestions
from search.engine import (
    search_source, search_all, _search_all_events, project_search_result, SourceSearchBusy,
    apply_lyrics_preference,
)
import sources
from toolkit.scoring import parse_duration, _parse_query_artist_title, lyrics_search_query, result_explicit
from toolkit.slskd import slskd_enabled, search_slskd


router = APIRouter()


def _extract_search_artist(query: str) -> str | None:
    """Best-effort artist extraction from common search query formats."""
    q = (query or "").strip()
    if not q:
        return None

    # "Artist - Song", "Artist – Song", "Artist  -  Song"
    split_match = re.split(r"\s*[-–—]\s*", q, maxsplit=1)
    if len(split_match) == 2 and split_match[0].strip():
        return split_match[0].strip()[:120]

    # Fallback: first 3 words is usually artist-ish, avoids giant free text blobs
    words = q.split()
    if not words:
        return None
    return " ".join(words[:3])[:120]


def _log_search(query: str, result_count: int, source: str = "youtube", user_id: str | None = None) -> str:
    """Log search requests for dashboard analytics and return tracking token."""
    artist = _extract_search_artist(query)
    search_token = uuid.uuid4().hex
    with db_conn() as conn:
        conn.execute(
            "INSERT INTO search_logs (query, artist, result_count, source, search_token, user_id) VALUES (?, ?, ?, ?, ?, ?)",
            (query.strip(), artist, int(result_count), source, search_token, user_id)
        )
        conn.commit()
    return search_token


def _validated_search_token(search_token: str | None, user_id: str | None = None) -> str | None:
    """Only accept server-issued search tokens that exist in search_logs, scoped to the user."""
    token = (search_token or "").strip().lower()
    if not token or not re.fullmatch(r"[0-9a-f]{32}", token):
        return None

    with db_conn() as conn:
        if user_id is not None:
            row = conn.execute(
                "SELECT 1 FROM search_logs WHERE search_token = ? AND user_id = ? LIMIT 1",
                (token, user_id)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM search_logs WHERE search_token = ? LIMIT 1",
                (token,)
            ).fetchone()
    return token if row else None


def _search_duplicate_notice(query: str, user_id: str | None = None) -> dict | None:
    """Return a best-effort library duplicate notice for Artist - Title searches."""
    artist, title = _parse_query_artist_title(query)
    if not artist or not title:
        return None

    matches = []
    nav_path = check_navidrome_duplicate(artist, title, user_id=user_id)
    if nav_path:
        matches.append({"source": "Navidrome", "path": str(nav_path)})

    lidarr_path = check_lidarr_duplicate(artist, title, user_id=user_id)
    if lidarr_path:
        matches.append({"source": "Lidarr", "path": str(lidarr_path)})

    if not matches:
        return None

    sources = [m["source"] for m in matches]
    source_text = sources[0] if len(sources) == 1 else ", ".join(sources[:-1]) + f" and {sources[-1]}"

    return {
        "artist": artist,
        "title": title,
        "sources": matches,
        "message": (
            f"{artist} - {title} already appears to be in {source_text}. "
            "You can still download it again if you want another copy."
        ),
    }


def _start_duplicate_notice(
    query: str, user_id: str | None, deadline_at: float | None,
) -> Callable[[], dict | None]:
    """Begin the library duplicate check, and return a callable that collects it.

    Without a caller's limit the check simply runs when collected, as it always
    has. With one, it starts now, alongside the search (it needs nothing the
    search finds). Navidrome and Lidarr can make several requests. Collecting
    the notice waits only until the deadline, and the check can finish in the
    background.
    """
    if deadline_at is None:
        return lambda: _search_duplicate_notice(query, user_id=user_id)

    def _check():
        notice = _search_duplicate_notice(query, user_id=user_id)
        # Logging or streaming can delay collection until the check has already
        # finished. Its completion still has to fall within the search deadline.
        return notice if time.monotonic() <= deadline_at else None

    # A context manager would wait for the worker before returning to the search.
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(_check)
    pool.shutdown(wait=False)

    def _collect():
        try:
            return future.result(timeout=max(0.0, deadline_at - time.monotonic()))
        except FuturesTimeoutError:
            print("search: duplicate notice missed the caller's deadline")
            return None

    return _collect


@router.get("/api/preview/{video_id}")
def get_preview_url(http_request: Request, video_id: str, source: str = "youtube",
                    url: str = None, artist: str = "", title: str = ""):
    """Get a streamable audio URL for preview playback."""
    registered = sources.get(source)
    if registered is None or registered.preview is None:
        raise HTTPException(status_code=400, detail=f"Preview not supported for source: {source}")
    try:
        audio_url = registered.preview(video_id, url or "", artist, title)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except (KeyError, IndexError) as e:
        # LookupErrors too, but these are bugs, not "nothing to play".
        print(f"preview error: {e!r}")
        raise HTTPException(status_code=500, detail="Failed to get preview URL")
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e) or "No audio stream found")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Preview request timed out")
    except Exception as e:
        print(f"preview error: {e}")
        raise HTTPException(status_code=500, detail="Failed to get preview URL")
    if urlparse(audio_url).path.endswith(".m3u8"):
        key = _remember_hls_preview(audio_url, http_request.state.user_id)
        audio_url = _app_path(f"/api/preview/{key}/stream", http_request)
    return {"url": audio_url, "video_id": video_id}


# HLS previews (all SoundCloud has left) play natively in Chrome and Safari but
# not in Firefox, so the browser gets one of our own addresses instead and ffmpeg
# repackages the AAC as plain ADTS on the way through, untouched. The key stands
# for a URL the server resolved itself, so the browser never chooses what the
# server fetches.
_hls_previews: dict[str, tuple[str, str | None, float]] = {}
_hls_previews_lock = threading.Lock()


class _ClosingStreamingResponse(StreamingResponse):
    """A StreamingResponse that closes its generator however the response ends.

    When the listener hangs up, Starlette cancels the response and leaves the
    generator for the garbage collector, which on a quiet server can take all
    day. With ffmpeg on the other end, that is a process per abandoned preview.
    """

    def __init__(self, chunks, **kwargs):
        super().__init__(chunks, **kwargs)
        self._chunks = chunks

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._chunks.close()


def _remember_hls_preview(url: str, user_id: str | None) -> str:
    now = time.monotonic()
    key = secrets.token_urlsafe(16)
    with _hls_previews_lock:
        for stale in [k for k, (_, _, expires) in _hls_previews.items() if expires <= now]:
            del _hls_previews[stale]
        _hls_previews[key] = (url, user_id, now + PREVIEW_STREAM_TTL_SECONDS)
    return key


@router.get("/api/preview/{key}/stream")
def stream_hls_preview(key: str, http_request: Request):
    """Play an HLS preview as plain AAC, for browsers with no HLS of their own."""
    with _hls_previews_lock:
        entry = _hls_previews.get(key)
    if entry is None or entry[2] <= time.monotonic() or entry[1] != http_request.state.user_id:
        raise HTTPException(status_code=404, detail="Preview expired")
    playlist_url = entry[0]

    def _chunks():
        # Started here rather than up front: a request that is dropped before the
        # first byte never runs this, and would otherwise leave ffmpeg behind.
        proc = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
             "-protocol_whitelist", "https,tls,tcp", "-rw_timeout", "15000000",
             "-i", playlist_url, "-map", "0:a:0", "-c", "copy", "-f", "adts", "pipe:1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        try:
            while chunk := proc.stdout.read1(65536):
                yield chunk
        finally:
            # Stop, skip, or a closed tab: ffmpeg would otherwise carry on
            # fetching a song nobody is listening to.
            proc.kill()
            proc.wait()

    return _ClosingStreamingResponse(_chunks(), media_type="audio/aac",
                                     headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post("/api/search")
def search(request: SearchRequest, http_request: Request):
    """Search for music across configured sources."""
    started = time.monotonic()
    try:
        source = request.source
        lyrics_preference = get_setting("lyrics_preference", "none")
        album_suggestion = None
        # A caller searching as its user types (Plunderfin) sets timeout_secs;
        # the extra requests of a deep search would go out on every keystroke.
        deep = request.timeout_secs is None
        if source == "all":
            # Only a multi-source search honours the caller's limit, so only
            # that one holds the duplicate check to it too.
            deadline_at = (
                started + min(request.timeout_secs, SEARCH_ALL_DEADLINE)
                if request.timeout_secs is not None else None
            )
            duplicate_notice = _start_duplicate_notice(
                request.query, http_request.state.user_id, deadline_at,
            )
            raw_results, album_suggestion = search_all(
                request.query, request.limit, include_slow=False,
                slot_wait=SEARCH_SLOT_WAIT_INTERACTIVE,
                timeout_secs=request.timeout_secs, deep=deep, deadline_at=deadline_at,
                lyrics_preference=lyrics_preference,
            )
        elif sources.get(source) is not None:
            raw_results = search_source(
                source, request.query, request.limit, deep=deep, lyrics_preference=lyrics_preference,
            )
            duplicate_notice = _start_duplicate_notice(request.query, http_request.state.user_id, None)
        else:
            raise HTTPException(status_code=400, detail=f"Unknown source: {source}")

        # One projection for both the blocking and streaming search endpoints.
        # These were duplicated, which is exactly how an artist fix could have
        # landed in one response path and silently missed the other.
        final_results = [
            SearchResult(**project_search_result(item))
            for item in raw_results[:request.limit]
        ]

        search_token = None
        try:
            search_token = _log_search(request.query, len(final_results), source=source, user_id=http_request.state.user_id)
        except Exception as log_error:
            print(f"search log error: {log_error}")

        # Surface any enabled-but-parked sources so the UI can explain the gaps.
        parked = _parked_enabled_sources()
        resp = {
            "results": final_results,
            "slskd_enabled": slskd_enabled(),
            "search_token": search_token,
            "unavailable_sources": parked,
            "duplicate_notice": duplicate_notice(),
        }
        if album_suggestion:
            resp["album_suggestion"] = album_suggestion
        return resp

    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Search timed out")
    except HTTPException:
        raise
    except SourceSearchBusy as e:
        # We waited and it is still occupied. Nothing has broken, so a 500 would
        # be a lie and an alarming one; 503 plus a Retry-After says what is
        # actually true, which is "ask me again in a moment".
        print(f"search busy: {e}")
        raise HTTPException(
            status_code=503,
            detail="That source is busy with another search. Try again in a moment.",
            headers={"Retry-After": "3"},
        )
    except Exception as e:
        print(f"search error: {e}")
        raise HTTPException(status_code=500, detail="Search failed")


@router.post("/api/search/stream")
def search_stream(request: SearchRequest, http_request: Request):
    """Live multi-source search: NDJSON stream, one event per line.

    Same inputs as /api/search, but instead of blocking until the slowest source
    answers, it streams progress as it happens: a 'start', a 'source' event per
    source as it lands (or times out / is skipped), an optional 'album_suggestion',
    and a terminal 'done' carrying the search_token and any parked sources. The
    browser renders results progressively and ticks off the source status panel.

    Soulseek rides along here like any other source (gated on its Search Sources
    toggle, as the Settings help has always advised), retiring the old bespoke
    slskd fetch-and-merge dance.
    """
    source = request.source
    if source != "all" and sources.get(source) is None:
        raise HTTPException(status_code=400, detail=f"Unknown source: {source}")

    # "all" gets the availability filter (park dead sources); an explicit single
    # source is honoured even if parked, mirroring the old single-source search.
    requested_sources = None if source == "all" else [source]
    enforce_availability = source == "all"
    user_id = getattr(http_request.state, "user_id", None)

    def _event_lines():
        try:
            # The stream honours timeout_secs for a single source too, so the
            # duplicate check keeps to it either way.
            deadline_at = (
                time.monotonic() + min(request.timeout_secs, SEARCH_ALL_DEADLINE)
                if request.timeout_secs is not None else None
            )
            duplicate_notice = _start_duplicate_notice(request.query, user_id, deadline_at)
            for ev in _search_all_events(
                request.query,
                request.limit,
                sources=requested_sources,
                include_slow=True,
                enforce_availability=enforce_availability,
                slot_wait=SEARCH_SLOT_WAIT_INTERACTIVE,
                timeout_secs=request.timeout_secs,
                deep=request.timeout_secs is None,
                deadline_at=deadline_at,
                lyrics_preference=get_setting("lyrics_preference", "none"),
            ):
                if ev["type"] == "source" and ev["status"] == "done":
                    ev = {**ev, "results": [project_search_result(r) for r in ev["results"]]}
                elif ev["type"] == "start" and ev.get("pinned"):
                    ev = {**ev, "pinned": [project_search_result(r) for r in ev["pinned"]]}
                elif ev["type"] == "done":
                    search_token = None
                    try:
                        # result_count is informational on the log row; the client
                        # already counted what it rendered, so a rough total is fine.
                        search_token = _log_search(request.query, 0, source=source, user_id=user_id)
                    except Exception as log_error:
                        print(f"search log error: {log_error}")
                    parked = _parked_enabled_sources()
                    ev = {
                        **ev,
                        "search_token": search_token,
                        "unavailable_sources": parked,
                        "slskd_enabled": slskd_enabled(),
                        "duplicate_notice": duplicate_notice(),
                    }
                yield json.dumps(ev) + "\n"
        except Exception as e:
            print(f"search stream error: {e}")
            yield json.dumps({"type": "error", "detail": "Search failed"}) + "\n"

    # nginx buffers responses by default, which would hold every source's results
    # back until the slowest had answered. This asks it not to, so nobody has to
    # remember proxy_buffering off.
    return StreamingResponse(_event_lines(), media_type="application/x-ndjson",
                             headers={"X-Accel-Buffering": "no"})


@router.post("/api/search/slskd")
def search_slskd_endpoint(request: SearchRequest):
    """Search Soulseek via slskd (slower, called separately)"""
    if not slskd_enabled():
        return {"results": [], "slskd_enabled": False}

    try:
        print(f"Searching slskd for: {request.query}")
        query, preference = lyrics_search_query(request.query, get_setting("lyrics_preference", "none"))
        slskd_results = search_slskd(query, timeout_secs=TIMEOUT_SLSKD_SEARCH)
        apply_lyrics_preference(slskd_results, query, preference)
        if preference in ("explicit", "clean"):
            slskd_results.sort(key=lambda result: result["relevance_score"], reverse=True)
        print(f"slskd returned {len(slskd_results)} results")

        final_results = []
        for r in slskd_results[:request.limit]:
            final_results.append(SearchResult(
                video_id=r["id"],
                title=r["title"],
                artist=r["artist"],
                channel=r["channel"],
                duration=parse_duration(int(r["duration"])) if r["duration"].isdigit() else r["duration"],
                thumbnail="",
                is_playlist=False,
                video_count=None,
                source="soulseek",
                quality=r["quality"],
                relevance_score=r["relevance_score"],
                slskd_username=r["slskd_username"],
                slskd_filename=r["slskd_filename"],
                slskd_size=r.get("slskd_size") or r.get("size"),
                album=r.get("album") or None,
                year=r.get("year"),
                size_bytes=r.get("size") or r.get("slskd_size"),
                bitrate=r.get("bitrate"),
                match_confidence=r.get("match_confidence"),
                queue_length=r.get("queue_length"),
                explicit=result_explicit(r),
            ))

        return {"results": final_results, "slskd_enabled": True}

    except Exception as e:
        print(f"slskd search error: {type(e).__name__}: {e}")
        return {"results": [], "slskd_enabled": True, "error": "Search failed  -  check server logs for details"}


@router.get("/api/search/artwork")
def search_artwork(artist: str, title: str = "", album: str = ""):
    """Return a cover art URL for display in search results.

    Pass ``album`` for a per-album cover; Soulseek results carry one parsed out
    of the shared file's path, so a page of results costs one lookup per album
    rather than one per row. Falls back to the track lookup when there is no
    album. Tries iTunes then Apple Music, and the result is cached, so the second
    result from the same album is free.

    Returns the remote URL so the browser loads it directly; no image bytes are
    proxied through MusicGrabber.
    """
    artist = (artist or "").strip()
    title = (title or "").strip()
    album = (album or "").strip()
    if not artist or not (album or title):
        return {"url": None}
    url = fetch_cover_art_url(artist, album or title, album=bool(album))
    return {"url": url}


# Lyric search needs a few words to go on; "love you" matches half the library.
LYRIC_MAX_CHARS = 200


@router.get("/api/search/lyrics")
def search_lyrics(http_request: Request, q: str = ""):
    """Find a song from a half-remembered line.

    "library" is owned tracks whose .lrc contains the line (with the matching
    line); "suggestions" is up to five songs a web search thinks it comes from.
    The two run side by side, and either can fail without taking the other down:
    the failure comes back as a plain-English "warning" beside whatever worked.
    """
    line = " ".join((q or "").split())[:LYRIC_MAX_CHARS]
    if len(lyrics_index.words(line)) < LYRIC_MIN_WORDS:
        raise HTTPException(
            status_code=400,
            detail=f"Give me at least {LYRIC_MIN_WORDS} words of the lyric, or half the library will answer.",
        )
    root = music_root(http_request.state.user_id)
    warnings = []

    pool = ThreadPoolExecutor(max_workers=2)
    try:
        library_future = pool.submit(lyrics_index.search, root, line)
        suggest_future = pool.submit(lyric_suggestions.suggest, line)
        try:
            library = library_future.result()
        except Exception as exc:
            print(f"Lyric search of the library failed: {exc}")
            library = None
        if library is None:
            library = []
            warnings.append("Your library's lyrics are not searchable yet; the index is still being built.")
        try:
            suggestions = suggest_future.result(timeout=LYRIC_SUGGEST_TIMEOUT_SECONDS)
        except lyric_suggestions.SuggestionsUnavailable as exc:
            suggestions = []
            warnings.append(str(exc))
        except Exception as exc:
            print(f"Lyric suggestions failed: {exc}")
            suggestions = []
            warnings.append("The song suggestions did not come back. Your library results are still here.")
    finally:
        # A suggestion search that outlives its patience finishes on its own; nobody waits for it.
        pool.shutdown(wait=False)

    result = {"library": library, "suggestions": suggestions}
    if warnings:
        result["warning"] = " ".join(warnings)
    return result
