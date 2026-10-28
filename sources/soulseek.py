"""
MusicGrabber - Soulseek Source

The source facts and the search; everything that talks to slskd (auth, search
plumbing, transfers, whole-album folder matching) is the client in slskd.py.
Opt-in: off by default, and it needs a working slskd to talk to.
"""

import hashlib

from core.constants import (
    SEARCH_MAX_PER_SOURCE_SOULSEEK, SLSKD_EMPTY_RETRY_DELAY, TIMEOUT_SLSKD_SEARCH,
    TIER_LOSSLESS, TIER_LOSSY_320, kbps_to_tier,
)
from toolkit.scoring import parse_duration
from toolkit.slskd import get_slskd_token, resolve_album_folder, search_slskd, slskd_enabled, slskd_handle
from sources.base import Source, declared_kbps, scheme


def search_soulseek(query: str, limit: int = 10) -> list[dict]:
    """Search Soulseek via slskd and return normal search-result dictionaries.

    Soulseek's distributed search is moody: a term can come back empty even
    when the files plainly exist. The one retry that deserves lives in the
    search fan-out (retry_empty_after below), which knows whether anyone else
    is searching too.
    """
    if not slskd_enabled():
        return []

    raw = search_slskd(query, timeout_secs=TIMEOUT_SLSKD_SEARCH)
    results = []
    for item in raw[:limit]:
        duration_raw = item.get("duration", "0")
        try:
            duration = parse_duration(int(duration_raw))
        except (TypeError, ValueError):
            duration = str(duration_raw or "")
        result = dict(item)
        # Fallback id mirrors slskd.py's stable recipe (same file, same id
        # across searches); a positional slskd_0 would mean a different
        # "identity" every search, and blacklists would never stick.
        result["video_id"] = item.get("id") or (
            "slskd_" + hashlib.md5(
                f"{item.get('slskd_username', '')}|{item.get('slskd_filename', '')}".encode(),
                usedforsecurity=False,
            ).hexdigest()[:12]
        )
        result["duration"] = duration
        result["thumbnail"] = ""
        result["source_url"] = slskd_handle(item.get("slskd_username", ""), item.get("slskd_filename", ""))
        result["slskd_size"] = item.get("slskd_size") or item.get("size")
        results.append(result)
    return results


def _health() -> tuple[bool, str]:
    """Not enabled is simply out of play (healthy); if it IS enabled, a token
    round-trip proves slskd is reachable and auth works."""
    if not slskd_enabled():
        return True, ""  # disabled by toggle, not unhealthy; handled by the source filter
    try:
        token = get_slskd_token()
    except Exception as exc:
        return False, f"slskd unreachable ({exc})"
    if token:
        return True, ""
    return False, "slskd unreachable or auth failed"


def _estimate_tier(result: dict) -> tuple[int, bool]:
    """Peers declare the format and bitrate; believed, but confirmed only on arrival."""
    quality = (result.get("quality") or "").upper()
    if any(word in quality for word in ("FLAC", "WAV", "ALAC")):
        return TIER_LOSSLESS, False
    kbps = declared_kbps(quality)
    if kbps:
        return kbps_to_tier(kbps), False
    return TIER_LOSSY_320, False


def _resolve_album(artist: str, album_title: str, titles: list[str], *, various: bool = False,
                   other_titles: tuple[str, ...] = ()) -> dict[int, dict]:
    """One peer's folder, complete or one track short, lossless or MP3 320 throughout, or nothing.
    An album with another name is looked for under that too, if the first finds nothing."""
    for title in (album_title, *other_titles):
        found = resolve_album_folder(artist, title, titles, various)
        if found:
            return found[0]
    return {}


SOURCE = Source(
    id="soulseek",
    label="Soulseek",
    badge="SLK",
    colour="#4a9eff",
    pipeline="slskd",
    search=search_soulseek,
    health=_health,
    owns_url=scheme("soulseek"),
    expected_hosts="a soulseek:// handle",
    estimate_tier=_estimate_tier,
    max_per_search=SEARCH_MAX_PER_SOURCE_SOULSEEK,
    default_enabled=False,
    services=("slskd",),
    # A network-wide peer search takes tens of seconds, too slow for the
    # interactive all-sources search; background work includes it.
    quick=False,
    retry_empty_after=SLSKD_EMPTY_RETRY_DELAY,
    resolve_album=_resolve_album,
    identified_by="slskd",
    unknown_quality_rank=70,
)
