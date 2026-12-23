"""
MusicGrabber - Search

The multi-source fan-out: per-source admission slots, a wall-clock deadline,
result merging, blacklist filtering and the MusicBrainz duration rescoring.
Which sources exist, and how each one searches, is the registry's business
(sources/); this module never names one.
"""

import contextvars
import re
import threading
import time
from collections import OrderedDict
from copy import deepcopy
from concurrent.futures import (
    ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeoutError,
)

from search import servicecheck
import sources
import sources as registry  # where a parameter called sources hides the module
from core.constants import (
    SEARCH_ALL_DEADLINE,
    SEARCH_SLOT_WAIT_INTERACTIVE,
    SEARCH_SLOT_WAIT_AUTOMATED,
    AUTOMATED_SEARCH_CACHE_TTL_SECONDS, AUTOMATED_SEARCH_CACHE_MAX_ENTRIES,
    PLAYLIST_LENGTH_EXACT_SECS, PLAYLIST_LENGTH_EXACT_RATIO,
    PLAYLIST_LENGTH_CLOSE_SECS, PLAYLIST_LENGTH_CLOSE_RATIO,
    PLAYLIST_LENGTH_PLAUSIBLE_SECS, PLAYLIST_LENGTH_PLAUSIBLE_RATIO,
    PLAYLIST_LENGTH_WAY_OFF_RATIO,
    TIER_UNKNOWN, TIER_LOSSY_320, TIER_LOSSLESS, kbps_to_tier,
    FALLBACK_MATCH_CONFIDENCE_FLOOR,
)
from core.db import get_blacklisted_video_ids, get_blacklisted_uploaders
from metadata.artists import search_artist_mbid
from metadata.musicbrainz import fetch_mb_expected_duration, lookup_musicbrainz
from toolkit.scoring import (
    format_score_breakdown, parse_duration_string, positive_seconds, within_length,
    _parse_query_artist_title, _query_has_variation,
    lyrics_preference_rank, lyrics_search_query, result_explicit,
)
from toolkit.matching import compute_match_confidence
from core.settings import get_setting_int
from sources.base import Source

# Penalty large enough to push blacklisted uploaders to the bottom of results
# without hiding them entirely  -  the user might still want to see them
_BLACKLIST_UPLOADER_PENALTY = 500


_AUTOMATED_SEARCH_CACHE: OrderedDict[tuple, tuple[float, list[dict], dict | None]] = OrderedDict()
_AUTOMATED_SEARCH_CACHE_LOCK = threading.Lock()
_SOURCE_SEARCH_SLOTS: dict[str, tuple[int, threading.BoundedSemaphore]] = {}
_SOURCE_SEARCH_SLOTS_LOCK = threading.Lock()


class SourceSearchBusy(RuntimeError):
    """Raised when a provider was still busy when we ran out of patience.

    Emphatically NOT the same as "this provider has nothing for you". Treating
    the two alike is how a bulk import once wrote "No results found" against
    thirteen tracks it had never actually got round to searching for.
    """


def _source_search_slot(source_name: str) -> threading.BoundedSemaphore:
    """Return the bounded admission gate shared by searches for a provider."""
    try:
        configured = get_setting_int("search_concurrency", 1)
    except Exception:
        configured = 1
    limit = max(1, min(configured, 5))
    with _SOURCE_SEARCH_SLOTS_LOCK:
        existing = _SOURCE_SEARCH_SLOTS.get(source_name)
        if existing and existing[0] == limit:
            return existing[1]
        # A changed limit gets a fresh gate. In-flight holders finish against
        # the old object; new searches use the new bound without over-releasing
        # or mutating a live semaphore's private state.
        slot = threading.BoundedSemaphore(limit)
        _SOURCE_SEARCH_SLOTS[source_name] = (limit, slot)
        return slot


def _run_source_search(source: Source, query: str, limit: int,
                       alone: bool = True,
                       slot_wait: float = 0.0, deep: bool = False) -> list[dict]:
    """Run one provider, queueing politely for its slot rather than barging in.

    The slot stops several searches hammering one provider at once. It used to be
    a non-blocking grab, which suited an impatient user retyping their query and
    nobody else: every other caller got an instant refusal that was
    indistinguishable from a genuine miss. *slot_wait* lets each caller say how
    long it is prepared to queue, which is all the difference between a search
    that works and one that fails for no reason the user can see.

    slot_wait <= 0 keeps the original barge-in-or-give-up behaviour.

    *alone* says nobody else is searching alongside this source. A source that
    asks for it (Soulseek: a term can come back empty when the files plainly
    exist, and a fresh search reaches different peers) gets one more go after an
    empty answer, but only then; with other sources in play the wait would hold
    up a page that is already filling.

    *deep* is for a person at the search box: a source with a search_deep uses
    it, spending a few extra requests to find what its plain search misses.
    """
    slot = _source_search_slot(source.id)
    acquired = slot.acquire(timeout=slot_wait) if slot_wait > 0 else slot.acquire(blocking=False)
    if not acquired:
        raise SourceSearchBusy(
            f"{source.id} was still busy after waiting {slot_wait:.0f}s"
            if slot_wait > 0 else
            f"{source.id} still has a search in progress"
        )
    search = source.search_deep if deep and source.search_deep else source.search
    try:
        results = search(query, limit)
        if not results and alone and source.retry_empty_after > 0:
            time.sleep(source.retry_empty_after)
            results = search(query, limit)
        return results
    finally:
        slot.release()


def _per_source_result_cap(source: Source, result_limit: int, active_source_count: int) -> int:
    """Return a balanced merge cap for the current number of sources.

    The source-specific caps keep a prolific provider from flooding a normal
    multi-source search. When only a few sources are enabled (or healthy), raise
    that cap to an even share of the requested result count so they can still
    fill the page between them.
    """
    configured_cap = source.max_per_search
    if active_source_count <= 0:
        return 0
    fair_share = (result_limit + active_source_count - 1) // active_source_count
    return min(result_limit, max(configured_cap, fair_share))


def _mb_duration_lookup(query: str) -> float | None:
    """Return the MusicBrainz canonical duration for an artist/title query, or None.

    Only fires when the query contains a ' - ' separator AND doesn't request a
    specific variation (remix, live, etc.). Silent on any failure.
    """
    if _query_has_variation(query):
        return None
    artist, title = _parse_query_artist_title(query)
    if not artist or not title:
        return None
    return fetch_mb_expected_duration(artist, title)


def _mb_album_lookup(query: str) -> dict | None:
    """Find the MusicBrainz album a track belongs to, if we can figure it out.

    Parses "Artist - Title" from the query, then does a proper recording search
    via MusicBrainz (artist + title) and picks the best-scored release using the
    same release-group heuristics as post-download tagging. Much more reliable
    than fuzzy-matching a track title against an artist's album discography.

    Returns {artist_name, artist_mbid, album_title, release_mbid} or None.
    """
    if _query_has_variation(query):
        return None
    artist, title = _parse_query_artist_title(query)
    if not artist or not title:
        return None

    mb = lookup_musicbrainz(artist, title)
    if not mb or not mb.get("album") or not mb.get("release_mbid"):
        return None

    # Get the artist MBID for the frontend album browser
    artists = search_artist_mbid(artist)
    artist_mbid = artists[0]["mbid"] if artists else None
    artist_name = artists[0]["name"] if artists else (mb.get("artist") or artist)

    return {
        "artist_name": artist_name,
        "artist_mbid": artist_mbid,
        "album_title": mb["album"],
        "release_mbid": mb["release_mbid"],
    }


# What each source is prepared to tell us about quality *before* we download it,
# which is a shorter list than you might hope:
#
#   Soulseek     "FLAC", "FLAC 24bit/96kHz", "MP3 320", "AAC 256", "WAV", ...
#   JioSaavn     "AAC 320kbps" or "AAC 160kbps"
#   Monochrome   "FLAC", "AAC 320kbps" or "MP3 320kbps"
#   zvu4no       "MP3"                                  (format only, no bitrate)
#   YouTube      nothing at all
#   SoundCloud   nothing at all
#
# So a "minimum bitrate" filter cannot be honest about every source. We bucket
# into the same 1-5 tier scale the upgrades scanner already uses, and anything
# that declines to say gets tier 0, "unknown", which the UI treats separately
# rather than silently guessing on the user's behalf.
_LOSSLESS_QUALITY_WORDS = ("flac", "wav", "alac", "lossless", "aiff", "ape", "wavpack")


def quality_tier_of_result(result: dict) -> int:
    """Bucket a search result's declared quality into the shared 1-5 tier scale.

    Returns TIER_UNKNOWN (0) when the source did not say, which is not the same
    as "bad": a YouTube result is simply an unknown quantity until it lands.
    """
    label = (result.get("quality") or "").strip()
    if not label:
        return TIER_UNKNOWN

    lowered = label.lower()
    # A source that knows its lossless container usually holds lossy audio says so
    # ("FLAC, 320kbps grade"), and the grade outranks the container's good name.
    graded = re.search(r"(\d{2,4})\s*kbps grade", lowered)
    if graded:
        return kbps_to_tier(int(graded.group(1)))
    if any(word in lowered for word in _LOSSLESS_QUALITY_WORDS):
        return TIER_LOSSLESS

    # Older results can carry the streaming service's "HIGH" tier (320 kbps).
    if lowered == "high":
        return TIER_LOSSY_320

    kbps_match = re.search(r"(\d{2,4})\s*(?:kbps)?", lowered)
    if kbps_match:
        try:
            return kbps_to_tier(int(kbps_match.group(1)))
        except ValueError:
            return TIER_UNKNOWN

    # A bare format name ("MP3") tells us the container and nothing else.
    return TIER_UNKNOWN


def project_search_result(item: dict) -> dict:
    """Project a raw source result into the browser/API result contract.

    Keeping this beside the source normalisation makes it usable by both the
    blocking and streaming endpoints without importing ``app`` (which starts
    schedulers as a module side effect).  In particular, do not discard an
    explicit artist: for Soulseek, ``channel`` is the peer sharing the file,
    not the performer.
    """
    return {
        "video_id": item["video_id"],
        "title": item["title"],
        "artist": item.get("artist"),
        "channel": item["channel"],
        "duration": item["duration"],
        "thumbnail": item["thumbnail"],
        "is_playlist": item.get("is_playlist", False),
        "video_count": item.get("video_count"),
        "source": item["source"],
        "source_url": item.get("source_url"),
        "quality": item["quality"],
        "relevance_score": item["relevance_score"],
        "pinned": bool(item.get("pinned")),
        "quality_tier": item.get("quality_tier", quality_tier_of_result(item)),
        "slskd_username": item["slskd_username"],
        "slskd_filename": item["slskd_filename"],
        "slskd_size": item.get("slskd_size") or item.get("size"),
        # Detail the card shows when the source bothered to tell us. Soulseek
        # supplies size and bitrate per file and a match confidence per path;
        # every other source leaves these None and the card simply omits them.
        "album": item.get("album") or None,
        # The source's own id for that album, for the sources that list albums
        # themselves; the album link opens their tracklist instead of MusicBrainz's.
        "album_id": item.get("album_id") or None,
        "year": item.get("year"),
        "size_bytes": item.get("size") or item.get("slskd_size"),
        "bitrate": item.get("bitrate"),
        "match_confidence": item.get("match_confidence"),
        "queue_length": item.get("queue_length"),
        "explicit": result_explicit(item),
    }


def _stamp_quality_tiers(results: list[dict]) -> None:
    """Add quality_tier to each result in place, for the UI's quality filter."""
    for result in results:
        result["quality_tier"] = quality_tier_of_result(result)


def _apply_mb_duration_scores(results: list[dict], expected_duration_secs: float) -> None:
    """Mutate relevance_score on each result based on delta from MB expected duration.

    Operates in-place  -  call after blacklist filtering, before final sort.
    """
    for r in results:
        # duration field is stored as "M:SS" or "H:MM:SS" string
        secs = parse_duration_string(r.get("duration"))
        if not secs:
            continue
        delta_ratio = abs(secs - expected_duration_secs) / expected_duration_secs
        if delta_ratio <= 0.02:
            r["relevance_score"] += 40
            r.setdefault("score_breakdown", []).append("mb_search_duration=+40")
        elif delta_ratio <= 0.05:
            r["relevance_score"] += 20
            r.setdefault("score_breakdown", []).append("mb_search_duration=+20")
        elif delta_ratio <= 0.10:
            pass
        elif delta_ratio <= 0.25:
            r["relevance_score"] -= 30
            r.setdefault("score_breakdown", []).append("mb_search_duration=-30")
        else:
            r["relevance_score"] -= 60
            r.setdefault("score_breakdown", []).append("mb_search_duration=-60")


def _apply_playlist_duration_scores(results: list[dict], playlist_secs: float) -> None:
    """Score results in place against the length the playlist itself states.

    The playlist knows the exact version that was saved, so this replaces the
    MusicBrainz score outright and is much less forgiving: the live version that
    MusicBrainz waves through at 8% over is exactly what this is here to sink.
    A result that does not say how long it is gets neither bonus nor penalty.
    """
    for r in results:
        secs = parse_duration_string(r.get("duration"))
        if not secs:
            continue
        if within_length(secs, playlist_secs, PLAYLIST_LENGTH_EXACT_SECS, PLAYLIST_LENGTH_EXACT_RATIO):
            delta = 60
        elif within_length(secs, playlist_secs, PLAYLIST_LENGTH_CLOSE_SECS, PLAYLIST_LENGTH_CLOSE_RATIO):
            delta = 30
        elif within_length(secs, playlist_secs, PLAYLIST_LENGTH_PLAUSIBLE_SECS, PLAYLIST_LENGTH_PLAUSIBLE_RATIO):
            continue
        elif abs(secs - playlist_secs) / playlist_secs <= PLAYLIST_LENGTH_WAY_OFF_RATIO:
            delta = -60
        else:
            delta = -90
        r["relevance_score"] += delta
        r.setdefault("score_breakdown", []).append(f"playlist_duration={delta:+d}")


def _rescore_event(results: list[dict], expected_duration_secs: float) -> dict | None:
    """Apply the MB duration score to results already shown, and say what moved.

    Fast sources answer before MusicBrainz does, so their batches go out without
    the duration bonus or penalty. Once MB lands, this scores them in place
    (search_all's merged list holds the same dicts) and returns a 'rescore' event
    so the browser can move the cards it already drew. None if nothing changed.
    """
    before = [r["relevance_score"] for r in results]
    _apply_mb_duration_scores(results, expected_duration_secs)
    changed = [
        {"source": r["source"], "video_id": r["video_id"], "relevance_score": r["relevance_score"]}
        for r, old in zip(results, before)
        if r["relevance_score"] != old
    ]
    return {"type": "rescore", "results": changed} if changed else None


def log_ranked_results(context: str, query: str, results: list[dict], top_n: int = 3) -> None:
    """Print the top scored candidates with their main score reasons."""
    if not results:
        print(f"{context}: no candidates for '{query}'")
        return
    print(f"{context}: top {min(top_n, len(results))} candidates for '{query}'")
    for idx, r in enumerate(results[:top_n], start=1):
        title = (r.get("title") or "").strip() or "Unknown"
        channel = (r.get("channel") or "").strip() or "Unknown"
        source = r.get("source") or "unknown"
        score = r.get("relevance_score")
        breakdown = format_score_breakdown(r.get("score_breakdown") or [])
        print(f"  {idx}. [{source}] {channel} - {title} (score {score}) :: {breakdown}")


def _apply_blacklist_filter(results: list[dict], source: str | None = None) -> list[dict]:
    """Remove blacklisted videos and penalise blacklisted uploaders.

    Loads the blacklist once per call (not per result)  -  the lists are small
    so this is cheap and avoids hammering the DB.
    """
    blocked_ids = get_blacklisted_video_ids()
    # Collect blocked uploaders for all relevant sources in one pass
    sources_to_check = {source} if source else {r.get("source", "youtube") for r in results}
    blocked_uploaders: dict[str, set[str]] = {}
    for s in sources_to_check:
        blocked_uploaders[s] = get_blacklisted_uploaders(s)

    filtered = []
    for r in results:
        if r.get("video_id") in blocked_ids:
            continue
        r_source = r.get("source", "youtube")
        channel = (r.get("channel") or "").lower()
        if channel and channel in blocked_uploaders.get(r_source, set()):
            r["relevance_score"] = r.get("relevance_score", 0) - _BLACKLIST_UPLOADER_PENALTY
        filtered.append(r)
    return filtered


def _enabled_sources(include_slow: bool = False) -> dict[str, Source]:
    """The registered sources currently switched on in settings.

    Sources too slow for the interactive all-sources search (Soulseek) only join
    when *include_slow* says the caller can wait for them. Albums-only sources
    (Prowlarr) never join: they have no tracks to offer.
    """
    return {
        source_id: source for source_id, source in sources.SOURCES.items()
        if (include_slow or source.quick) and source.enabled() and not source.albums_only and not source.pinned_only
    }


def _claimed_link(query: str, candidates: dict[str, Source]) -> tuple[str, list[dict]] | None:
    """(source id, its results) when one of *candidates* owns the pasted link.

    A link names one track on one service, so searching every other source for
    the text of a URL would only fill the page with nonsense. None when nobody
    claims it, and the text is searched like any other.
    """
    for name, source in candidates.items():
        if source.resolve_link is None:
            continue
        results = source.resolve_link(query)
        if results is not None:
            return name, results
    return None


def _search_also(batch: list[dict], query: str) -> str:
    """The song a claimed link asks to be searched for as well, or "" for none."""
    also = next((r.get("search_also") for r in batch if r.get("search_also")), "")
    also = str(also or "").strip()
    return "" if also.casefold() == (query or "").strip().casefold() else also


def _pinned_first(result: dict) -> tuple:
    """Sort key: a pasted link's own result first, then by relevance."""
    return (bool(result.get("pinned")), result.get("relevance_score") or 0)


def apply_lyrics_preference(results: list[dict], query: str, preference: str) -> None:
    """Nudge search relevance for a rated result that plausibly matches."""
    if preference not in ("explicit", "clean"):
        return
    artist, title = _parse_query_artist_title(query)
    for result in results:
        rank = lyrics_preference_rank(result, preference)
        if not rank or result.get("pinned") or result.get("is_playlist"):
            continue
        if artist and title:
            confidence, _ = compute_match_confidence(
                artist, title, result.get("title") or "",
                candidate_artist=result.get("artist") or result.get("channel"),
                query=query,
            )
            if confidence < FALLBACK_MATCH_CONFIDENCE_FLOOR:
                continue
        delta = rank * 50
        result["relevance_score"] += delta
        result.setdefault("score_breakdown", []).append(f"lyrics_preference={delta:+d}")


def search_source(source: str, query: str, limit: int,
                  slot_wait: float = SEARCH_SLOT_WAIT_INTERACTIVE,
                  deep: bool = False, *, lyrics_preference: str = "none") -> list[dict]:
    """Search a single registered source.

    Unlike the multi-source fan-out there is nothing to fall back on here, so a
    busy provider is worth waiting for. If it is still busy afterwards the
    SourceSearchBusy propagates, and the route turns it into an honest "try again
    shortly" rather than pretending the server broke.
    """
    registered = sources.get(source)
    if registered is None:
        raise ValueError(f"Unknown search source: {source}")
    if not registered.enabled() or registered.albums_only or registered.pinned_only:
        return []
    if deep:
        claimed = _claimed_link(query, {source: registered})
        if claimed is not None:
            batch = claimed[1][:limit]
            also = _search_also(batch, query)
            if not also:
                return batch
            for result in batch:
                result["pinned"] = True
            pinned = {(r.get("source"), r.get("video_id")) for r in batch}
            rest = [r for r in search_source(
                        source, also, limit, slot_wait=slot_wait, deep=deep, lyrics_preference=lyrics_preference,
                    )
                    if (r.get("source"), r.get("video_id")) not in pinned]
            return (batch + rest)[:limit]

    query, lyrics_preference = lyrics_search_query(query, lyrics_preference)
    # Fire MB duration lookup in parallel with the source search so it doesn't
    # add any latency  -  both finish before we sort and return.
    with ThreadPoolExecutor(max_workers=2) as pool:
        search_future = pool.submit(
            _run_source_search, registered, query, limit, slot_wait=slot_wait, deep=deep
        )
        # The copied context tells the MusicBrainz queue whether a person is waiting.
        mb_future = pool.submit(contextvars.copy_context().run, _mb_duration_lookup, query)
        results = search_future.result()
        expected_dur = mb_future.result()

    results = _apply_blacklist_filter(results, source=source)
    apply_lyrics_preference(results, query, lyrics_preference)
    if expected_dur:
        _apply_mb_duration_scores(results, expected_dur)
    results.sort(key=lambda x: x["relevance_score"], reverse=True)
    return results[:limit]


def search_plain(source: str, query: str, limit: int, slot_wait: float = SEARCH_SLOT_WAIT_INTERACTIVE) -> list[dict]:
    """One source's own results as it ranks them, and nothing else.

    No MusicBrainz duration lookup and no blacklist re-ranking: for callers whose
    query is not a song name (a lyric line) and who only want to read the titles.
    It still queues for the provider's slot like any other search. An unknown or
    switched-off source is an empty list, as search_source does it.
    """
    registered = sources.get(source)
    if registered is None:
        raise ValueError(f"Unknown search source: {source}")
    if not registered.enabled() or registered.albums_only or registered.pinned_only:
        return []
    return _run_source_search(registered, query, limit, slot_wait=slot_wait)


def _search_all_events(
    query: str,
    limit: int,
    sources: list[str] | None = None,
    include_slow: bool = False,
    enforce_availability: bool = True,
    slot_wait: float = 0.0,
    timeout_secs: float | None = None,
    deep: bool = False,
    *,
    deadline_at: float | None = None,
    expected_duration_secs: float | None = None,
    lyrics_preference: str = "none",
):
    """Run the multi-source fan-out, yielding progress events as sources land.

    This is the single source of truth for multi-source search. The blocking
    search_all() drains it into a merged list; the streaming search endpoint
    forwards the very same events to the browser as NDJSON, so the two never
    drift apart. Events (one dict per yield):

      {"type": "start", "query": ..., "sources": [names]}
      {"type": "source", "source": name, "status": "skipped", "reason": ...}
      {"type": "source", "source": name, "status": "done", "count": n, "results": [...]}
      {"type": "source", "source": name, "status": "timeout"}
      {"type": "source", "source": name, "status": "busy"}
      {"type": "source", "source": name, "status": "error"}
      {"type": "rescore", "results": [{source, video_id, relevance_score}]}
      {"type": "album_suggestion", <album fields>}
      {"type": "done"}

    Per-source results are already blacklist-filtered, capped and scored. The MB
    duration score is applied to each batch if MusicBrainz has answered by then;
    sources quicker than MusicBrainz (JioSaavn answers in under half a second, MB
    takes one to five) are scored when it lands, announced by a 'rescore' event
    carrying the new scores. A consumer sorts the union, and re-sorts on rescore.

    *enforce_availability* gates the servicecheck parking: True for the normal
    multi-source search, False when the caller explicitly asked for a specific
    source and should get it even if it's currently parked.

    *timeout_secs* is the caller's own limit, for one that would rather have what
    has arrived than wait for everybody (a media server searching as its user
    types). It shortens SEARCH_ALL_DEADLINE, never lengthens it, and covers the
    trailing MusicBrainz wait too. A source cut off by it was not given the full
    deadline, so it gets no timeout strike: otherwise three impatient searches
    would park a merely leisurely source for everyone. Queueing for a source's
    admission slot stops at the same limit, so a search nobody is waiting for
    never starts. `deadline_at` lets the API share its monotonic cutoff with
    the library duplicate check.

    *deep* says a person typed this into the search box, and nobody is searching
    as they type: sources may use their search_deep, and a pasted link to a
    track is answered by the source that owns it, alone. Automated flows leave
    it off, so a bulk import never pays for either.

    *expected_duration_secs* is the exact length a playlist says the track runs
    to. When given, it scores every batch the moment it lands and MusicBrainz is
    not asked at all: a text search for a length cannot beat being told it, and
    it would have skipped a "live" or "remix" title anyway.
    """
    playlist_secs = positive_seconds(expected_duration_secs)
    deadline = SEARCH_ALL_DEADLINE
    caller_cut_short = timeout_secs is not None and timeout_secs < SEARCH_ALL_DEADLINE
    if caller_cut_short:
        deadline = timeout_secs
        slot_wait = min(slot_wait, deadline)

    active = _enabled_sources(include_slow=include_slow)
    if sources is not None:
        # An explicit source list is an allow-list, not a preference. If none of
        # its sources are currently enabled, return no results rather than quietly
        # widening the search to every enabled provider.
        requested = registry.with_routes({
            str(name).strip().lower()
            for name in sources
            if name is not None and str(name).strip()
        })
        active = {k: v for k, v in active.items() if k in requested}

    if deep:
        # Before the parking filter: a link is an explicit request for one
        # track, and the download says plainly if the source cannot deliver.
        try:
            claimed = _claimed_link(query, active)
        except Exception as e:
            print(f"search_all: link lookup failed: {e}")
            claimed = None
        if claimed is not None:
            name, results = claimed
            batch = results[:limit]
            _stamp_quality_tiers(batch)
            also = _search_also(batch, query)
            if also:
                # A link to something that is rarely the best copy (a YouTube
                # video): pin it first, then search for the song like anyone
                # typing its name would, so a proper release can turn up below.
                for result in batch:
                    result["pinned"] = True
                pinned = {(r.get("source"), r.get("video_id")) for r in batch}
                for ev in _search_all_events(
                    also, limit, sources=sources, include_slow=include_slow,
                    enforce_availability=enforce_availability, slot_wait=slot_wait,
                    timeout_secs=timeout_secs, deep=deep, deadline_at=deadline_at,
                    expected_duration_secs=expected_duration_secs,
                    lyrics_preference=lyrics_preference,
                ):
                    if ev["type"] == "start":
                        ev = {**ev, "pinned": batch}
                    elif ev["type"] == "source" and ev.get("results"):
                        kept = [r for r in ev["results"] if (r.get("source"), r.get("video_id")) not in pinned]
                        ev = {**ev, "results": kept, "count": len(kept)}
                    yield ev
                return
            yield {"type": "start", "query": query, "sources": [name]}
            yield {"type": "source", "source": name, "status": "done",
                   "count": len(batch), "results": batch}
            yield {"type": "done"}
            return

    query, lyrics_preference = lyrics_search_query(query, lyrics_preference)
    parked: list[str] = []
    if enforce_availability:
        # Park the sources last seen unhealthy so their results don't show up
        # only to fall over at play or download time. Stale verdicts refresh in
        # a background thread; a probe must NEVER block the search itself, or a
        # a slow Monochrome playback probe turns every search into dead air
        # (this happened; nobody enjoyed it).
        servicecheck.refresh_sources_async(set(active))
        available = {n: c for n, c in active.items() if servicecheck.is_source_available(n)}
        parked = [n for n in active if n not in available]
        active = available

    yield {"type": "start", "query": query, "sources": list(active)}
    for name in parked:
        yield {"type": "source", "source": name, "status": "skipped", "reason": "offline"}

    if not active:
        yield {"type": "done"}
        return

    if deadline_at is not None and time.monotonic() >= deadline_at:
        for name in active:
            yield {"type": "source", "source": name, "status": "timeout"}
        yield {"type": "done"}
        return

    # NOTE: do NOT wrap this pool in a `with` block. Exiting a ThreadPoolExecutor
    # context manager calls shutdown(wait=True), which blocks until every source
    # has finished, slowest included, which would defeat the whole point of the
    # wall-clock deadline below. We collect with a hard deadline and walk away
    # from any source still dawdling past it.
    futures = {}
    pool = ThreadPoolExecutor(max_workers=len(active) + 2)
    expected_dur = None
    mb_settled = False
    unscored: list[dict] = []  # results that went out before MusicBrainz answered
    started = time.monotonic()
    album_suggestion = None
    try:
        alone = len(active) == 1
        for name, source in active.items():
            source_slot_wait = slot_wait
            if deadline_at is not None:
                source_slot_wait = min(slot_wait, max(0.0, deadline_at - time.monotonic()))
            futures[
                pool.submit(
                    _run_source_search,
                    source,
                    query,
                    limit,
                    alone,
                    slot_wait=source_slot_wait,
                    deep=deep,
                )
            ] = name
        # MB lookups run alongside the source searches at no extra cost. A
        # playlist length makes the duration lookup pointless, so skip it.
        if playlist_secs:
            mb_future = None
            mb_settled = True
        else:
            mb_future = pool.submit(contextvars.copy_context().run, _mb_duration_lookup, query)
        # The copied context tells the MusicBrainz queue whether a person is waiting.
        mb_album_future = pool.submit(contextvars.copy_context().run, _mb_album_lookup, query)

        timed_out = False
        try:
            remaining = deadline if deadline_at is None else max(0.0, deadline_at - time.monotonic())
            for future in as_completed(futures, timeout=remaining):
                source_name = futures[future]
                # Grab the MB duration the instant it's ready so this and every
                # later batch gets the duration score, and catch up the batches
                # that beat it here.
                if not mb_settled and mb_future.done():
                    mb_settled = True
                    try:
                        expected_dur = mb_future.result()
                    except Exception:
                        expected_dur = None
                    if expected_dur and unscored:
                        rescore = _rescore_event(unscored, expected_dur)
                        if rescore:
                            yield rescore
                    unscored = []
                try:
                    source_results = future.result()
                except SourceSearchBusy as e:
                    # Distinct from an error on purpose. We never got to ask this
                    # provider anything, so its silence says nothing about whether
                    # it has the track, and the caller must not read it as a miss.
                    print(f"search_all: {source_name} busy: {e}")
                    yield {"type": "source", "source": source_name, "status": "busy"}
                    continue
                except Exception as e:
                    print(f"search_all: {source_name} failed: {e}")
                    yield {"type": "source", "source": source_name, "status": "error"}
                    continue
                # Keep the normal per-source flood protection, but let a small
                # enabled/healthy source set collectively fill the requested page.
                per_source_cap = _per_source_result_cap(active[source_name], limit, len(active))
                if lyrics_preference in ("explicit", "clean"):
                    batch = _apply_blacklist_filter(source_results, source=source_name)
                    apply_lyrics_preference(batch, query, lyrics_preference)
                    batch.sort(key=_pinned_first, reverse=True)
                    batch = batch[:per_source_cap]
                else:
                    batch = _apply_blacklist_filter(source_results[:per_source_cap], source=source_name)
                _stamp_quality_tiers(batch)
                if playlist_secs:
                    _apply_playlist_duration_scores(batch, playlist_secs)
                elif expected_dur:
                    _apply_mb_duration_scores(batch, expected_dur)
                elif not mb_settled:
                    unscored.extend(batch)
                batch.sort(key=lambda x: x["relevance_score"], reverse=True)
                servicecheck.record_search_success(source_name)
                yield {
                    "type": "source",
                    "source": source_name,
                    "status": "done",
                    "count": len(batch),
                    "results": batch,
                }
        except FuturesTimeoutError:
            # Deadline hit. The laggards keep running in the background with nobody
            # waiting on them; tell the client which ones didn't make it.
            timed_out = True

        if timed_out:
            for f, name in futures.items():
                if not f.done():
                    # Three consecutive deadline blow-outs and servicecheck parks
                    # the source, so a limping platform can't bleed a 500-track
                    # bulk import 30 seconds at a time. Only the full deadline
                    # counts; a caller's shorter limit says nothing about health.
                    if not caller_cut_short:
                        servicecheck.record_search_timeout(name)
                    yield {"type": "source", "source": name, "status": "timeout"}
            whose = "caller's " if caller_cut_short else ""
            print(f"search_all: {whose}{deadline:g}s deadline hit")

        # Every source answered before MusicBrainz did. The cards are already on
        # screen, so only the progress panel notices the wait, and automatic
        # downloads picking the top result very much want the right order. Give
        # MB what is left of the deadline, then catch up what went out unscored.
        if not mb_settled and unscored:
            cutoff = started + deadline if deadline_at is None else deadline_at
            remaining = max(0.0, cutoff - time.monotonic())
            try:
                expected_dur = mb_future.result(timeout=remaining)
            except Exception:
                expected_dur = None
            if expected_dur:
                rescore = _rescore_event(unscored, expected_dur)
                if rescore:
                    yield rescore

        # MB album suggestion is best-effort; if it hasn't landed by now, skip it.
        try:
            album_suggestion = mb_album_future.result(timeout=0.01) if mb_album_future.done() else None
        except Exception:
            album_suggestion = None
        if album_suggestion:
            yield {"type": "album_suggestion", **album_suggestion}
    finally:
        # wait=False so a stuck source can't re-introduce the very hang we killed;
        # cancel_futures tidies up anything that never got to start.
        pool.shutdown(wait=False, cancel_futures=True)

    yield {"type": "done"}


def search_all(query: str, limit: int, sources: list[str] | None = None,
               include_slow: bool = False, slot_wait: float = 0.0,
               status_out: dict | None = None,
               return_all_source_results: bool = False,
               timeout_secs: float | None = None,
               deep: bool = False,
               *,
               deadline_at: float | None = None,
               expected_duration_secs: float | None = None,
               lyrics_preference: str = "none") -> tuple[list[dict], dict | None]:
    """Search enabled sources in parallel, merge by relevance score.

    Thin blocking consumer of _search_all_events: it drains the progress events
    into one merged, score-sorted list. If *sources* is provided (list of source
    IDs), only those are used. If none are enabled, the result is empty; an
    explicit allow-list is never widened to other sources.

    Returns (results, album_suggestion) where album_suggestion is a dict with
    artist_name, artist_mbid, album_title, release_mbid, or None if the query
    didn't resolve to a known album.

    Pass *status_out* (an empty dict) to find out which sources never answered:
    it comes back with "busy" and "timeout" lists. An empty result with a
    non-empty "busy" means nobody has told you the track doesn't exist, only
    that we didn't manage to ask, which is a very different thing to act on.

    *timeout_secs* shortens the deadline for this one search, *deep* is for a
    person at the search box, and *expected_duration_secs* is a playlist's own
    length for the track; see _search_all_events for all three.
    """
    all_results: list[dict] = []
    album_suggestion = None
    busy: list[str] = []
    timed_out: list[str] = []
    for ev in _search_all_events(query, limit, sources=sources,
                                 include_slow=include_slow, slot_wait=slot_wait,
                                 timeout_secs=timeout_secs, deep=deep, deadline_at=deadline_at,
                                 expected_duration_secs=expected_duration_secs,
                                 lyrics_preference=lyrics_preference):
        if ev["type"] == "start":
            all_results.extend(ev.get("pinned") or [])
        elif ev["type"] == "source" and ev["status"] == "done":
            all_results.extend(ev["results"])
        elif ev["type"] == "source" and ev["status"] == "busy":
            busy.append(ev["source"])
        elif ev["type"] == "source" and ev["status"] == "timeout":
            timed_out.append(ev["source"])
        elif ev["type"] == "album_suggestion":
            album_suggestion = {k: v for k, v in ev.items() if k != "type"}
    if status_out is not None:
        status_out["busy"] = busy
        status_out["timeout"] = timed_out
    all_results.sort(key=_pinned_first, reverse=True)
    return (
        all_results if return_all_source_results else all_results[:limit],
        album_suggestion,
    )


def _automated_search_cache_key(query: str, limit: int, sources: list[str] | None,
                                include_slow: bool,
                                return_all_source_results: bool = False,
                                expected_duration_secs: float | None = None) -> tuple:
    """Build a key that changes when the usable source selection changes."""
    active = _enabled_sources(include_slow=include_slow)
    requested = None
    if sources is not None:
        requested = tuple(sorted({
            str(name).strip().lower()
            for name in sources
            if name is not None and str(name).strip()
        }))
        active = {name: source for name, source in active.items() if name in requested}
    usable = tuple(sorted(
        name for name in active if servicecheck.is_source_available(name)
    ))
    return (
        (query or "").strip().casefold(), int(limit), requested, usable,
        bool(include_slow), bool(return_all_source_results),
        # Scored results differ by length: the same query for the album cut and
        # the extended mix must not share one cached ranking.
        positive_seconds(expected_duration_secs),
    )


def clear_automated_search_cache() -> None:
    """Clear cached automated searches, mainly useful to tests and maintenance."""
    with _AUTOMATED_SEARCH_CACHE_LOCK:
        _AUTOMATED_SEARCH_CACHE.clear()


def search_all_cached(query: str, limit: int, sources: list[str] | None = None,
                      include_slow: bool = False,
                      slot_wait: float = SEARCH_SLOT_WAIT_AUTOMATED,
                      status_out: dict | None = None,
                      return_all_source_results: bool = False,
                      expected_duration_secs: float | None = None) -> tuple[list[dict], dict | None]:
    """Search for an automated flow, reusing a recent identical result safely.

    Deep copies are returned and stored because bulk priority boosting mutates
    result scores. The short TTL keeps direct-download links fresh enough to use,
    while the bounded LRU prevents a large library becoming a second database.

    Automated callers queue properly for a busy provider by default. Nobody is
    watching a bulk import, and waiting a few seconds is enormously preferable to
    marking a track failed forever over a collision that lasted no time at all.
    """
    key = _automated_search_cache_key(
        query, limit, sources, include_slow, return_all_source_results,
        expected_duration_secs,
    )
    now = time.time()
    with _AUTOMATED_SEARCH_CACHE_LOCK:
        expired = [
            cached_key for cached_key, (created_at, _results, _album) in _AUTOMATED_SEARCH_CACHE.items()
            if now - created_at >= AUTOMATED_SEARCH_CACHE_TTL_SECONDS
        ]
        for cached_key in expired:
            _AUTOMATED_SEARCH_CACHE.pop(cached_key, None)
        cached = _AUTOMATED_SEARCH_CACHE.get(key)
        if cached:
            _AUTOMATED_SEARCH_CACHE.move_to_end(key)
            if status_out is not None:
                # A cache hit asked nobody, so nobody was busy.
                status_out["busy"] = []
                status_out["timeout"] = []
            return deepcopy(cached[1]), deepcopy(cached[2])

    results, album_suggestion = search_all(
        query, limit, sources=sources, include_slow=include_slow,
        slot_wait=slot_wait, status_out=status_out,
        return_all_source_results=return_all_source_results,
        expected_duration_secs=expected_duration_secs,
    )
    # An empty search is often a provider having a brief wobble. Caching that
    # would turn a momentary miss into fifteen minutes of determined failure.
    if results:
        with _AUTOMATED_SEARCH_CACHE_LOCK:
            _AUTOMATED_SEARCH_CACHE[key] = (
                now, deepcopy(results), deepcopy(album_suggestion)
            )
            _AUTOMATED_SEARCH_CACHE.move_to_end(key)
            while len(_AUTOMATED_SEARCH_CACHE) > AUTOMATED_SEARCH_CACHE_MAX_ENTRIES:
                _AUTOMATED_SEARCH_CACHE.popitem(last=False)
    return results, album_suggestion


def get_available_sources() -> list[dict]:
    """Source metadata for the frontend: the selector, badges and what each can do."""
    return [
        {
            "id": source.id,
            "label": source.label,
            "badge": source.badge,
            "colour": source.colour,
            "enabled": source.enabled(),
            "has_preview": source.preview is not None,
            "pipeline": source.pipeline,
            "albums_only": source.albums_only,
            "pinned_only": source.pinned_only,
            # Downloads whole releases (Usenet, torrents): what the album
            # browser's "also the Dolby Atmos version" needs to be there.
            "fetches_releases": source.fetch_album is not None,
            "lists_albums": source.album_of is not None,
            # A road into another source (Amazon through Zarz): it badges its
            # own results, but no picker, switch or chip offers it on its own.
            "route_of": source.route_of,
        }
        for source in sources.SOURCES.values()
    ]
