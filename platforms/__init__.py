"""
MusicGrabber - The playlist importer registry

The only door between ingest and the importers, built like the source
registry next door. Each importer module is imported inside a try/except, so
one that fails to load (a syntax slip, a dependency missing from the image, a
module deleted outright) is set aside with its reason, and only playlists from
that service stop refreshing. Everyone else's carry on.

Adding an importer: write the module with a PLATFORMS tuple (see
platforms/base.py), add its line to _MODULES. Retiring one: delete both.
Watched playlists still carrying its id then report it unavailable on refresh,
which is the truth.
"""

import html
import importlib

from fastapi import HTTPException

from platforms.base import Platform

# Link detection order. The shapes barely overlap (each is pinned to its own
# host), but the order is kept as the old if-chain had it all the same.
_MODULES = (
    "spotify",
    "youtube",
    "apple",
    "amazon",
    "listenbrainz",
    "soundcloud",
    "tidal",
    "beatport",
    "officialcharts",
    "qobuz",
    "deezer",
    "telegram",
    # Last, always: feed links have no shape of their own, so it fetches any
    # link nobody above claimed to see whether it is RSS or Atom.
    "rss",
)

PLATFORMS: dict[str, Platform] = {}
# module name -> why it could not be loaded
UNAVAILABLE: dict[str, str] = {}


def _load() -> None:
    for name in _MODULES:
        try:
            module = importlib.import_module(f"platforms.{name}")
            entries = module.PLATFORMS
        except Exception as exc:
            UNAVAILABLE[name] = f"{type(exc).__name__}: {exc}"
            print(f"[platforms] {name} could not be loaded and is out of play: {UNAVAILABLE[name]}")
            continue
        for entry in entries:
            PLATFORMS[entry.id] = entry


_load()


def get(platform_id: str | None) -> Platform | None:
    """The importer behind this id, or None if it is unknown or would not load."""
    return PLATFORMS.get((platform_id or "").strip().lower())


def require(platform_id: str | None) -> Platform:
    """The importer behind this id, or a 503 owning up that it is not here.

    Deliberately not a 404: a refresh counts 404s towards auto-pausing a
    playlist as gone, and a playlist is not gone because its importer is.
    """
    platform = get(platform_id)
    if platform is None:
        raise HTTPException(
            status_code=503,
            detail=f"The {platform_id} importer is not available in this build; the start-up log says why.",
        )
    return platform


def detect_playlist(url: str) -> tuple[str, str] | None:
    """(platform id, the id to file it under) for a playlist link, or None."""
    for platform in PLATFORMS.values():
        if platform.match_playlist:
            matched = platform.match_playlist(url)
            if matched:
                return platform.id, matched
    return None


def parse_album(url: str) -> dict | None:
    """{"service", "id", "artist", "album"} for an album link, or None.

    None for anything that is not an album page, including a playlist or a
    single track on the same services; those are a different job.
    """
    for platform in PLATFORMS.values():
        if platform.parse_album:
            parsed = platform.parse_album(url)
            if parsed is not None:
                # Album names scraped from HTML can arrive as "Mumford &amp; Sons".
                for key in ("artist", "album"):
                    if isinstance(parsed.get(key), str):
                        parsed[key] = html.unescape(parsed[key])
                return {"service": platform.id, **parsed}
    return None
