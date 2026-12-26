"""
MusicGrabber - The source registry

The only door between core and the sources. Each source module is imported
inside a try/except, so one that fails to load (a syntax slip, a dependency
missing from the image, a module deleted outright) is set aside with its reason
and everything else carries on. A source falling over is a source being
unavailable, not the application refusing to start.

Retiring a source: delete its module and its line in _MODULES. Adding one:
write the module with a SOURCE, add its line. See sources/base.py for what a
SOURCE carries.
"""

import importlib
import time

from core.constants import SOURCE_KEEPALIVE_INTERVAL

from sources.base import Source

# Display order, which is also the order the Sources strip shows them in.
_MODULES = (
    "youtube",
    "soundcloud",
    "zvu4no",
    "jiosaavn",
    "soulseek",
    "monochrome",
    "zarz",
    "amazon",
    "prowlarr",
    "torrents",
    "telegram",
)

SOURCES: dict[str, Source] = {}
# module name -> why it could not be loaded
UNAVAILABLE: dict[str, str] = {}


def _load() -> None:
    for name in _MODULES:
        try:
            module = importlib.import_module(f"sources.{name}")
            source = module.SOURCE
        except Exception as exc:
            UNAVAILABLE[name] = f"{type(exc).__name__}: {exc}"
            print(f"[sources] {name} could not be loaded and is out of play: {UNAVAILABLE[name]}")
            continue
        SOURCES[source.id] = source


_load()


def get(source_id: str | None) -> Source | None:
    """The source with this id, or None for an unknown or unloadable one.

    Old queue rows carry the ids of retired sources (mp3phoenix, qbdlx), so an
    unknown id is a normal thing to be asked about, not an error.
    """
    return SOURCES.get((source_id or "").strip().lower())


def with_routes(source_ids):
    """The ids given plus every route into them, so a person who picked Zarz
    gets its Amazon road as well. None (every source) stays None."""
    if source_ids is None:
        return None
    ids = set(source_ids)
    return ids | {source.id for source in SOURCES.values() if source.route_of in ids}


def owner_of(url: str | None) -> Source | None:
    """The source a source_url belongs to, by each source's own owns_url."""
    if not url:
        return None
    for source in SOURCES.values():
        if source.owns_url(url):
            return source
    return None


def pinned_original(url: str | None, artist: str, title: str) -> dict | None:
    """The pick for a track whose playlist carries the file itself, or None."""
    source = owner_of(url)
    if not (source and source.pinned_only):
        return None
    return {"video_id": "", "source": source.id, "source_url": url, "artist": artist, "title": title, "channel": artist}


def whole_release_of(source_id: str | None, handle: str = "") -> bool:
    """Did this track come from one rip of a whole release?"""
    source = get(source_id)
    return bool(source and source.whole_release and source.whole_release(handle or ""))


def single_fetchers(allowed: set[str] | list[str] | None = None) -> list:
    """Switched-on sources that can fetch one track as a last resort, among
    those allowed (None allows all)."""
    return [
        source for source in SOURCES.values()
        if source.find_single and source.fetch_single and source.enabled()
        and (allowed is None or source.id in allowed)
    ]


def keep_sessions_alive() -> None:
    """Forever, in its own thread: let each switched-on source that keeps a
    verified session refresh it before it lapses. One quiet request per
    session every few hours, and never a new verification."""
    while True:
        time.sleep(SOURCE_KEEPALIVE_INTERVAL)
        for source in list(SOURCES.values()):
            if source.verification and source.verification.keep_alive and source.enabled():
                try:
                    source.verification.keep_alive()
                except Exception as exc:
                    print(f"[sources] {source.id} could not refresh its session: {type(exc).__name__}")


def waiting_for_a_person() -> list[dict]:
    """Switched-on sources stuck until someone verifies by hand: their own
    automatic attempt failed, so nothing more happens without a person."""
    waiting = []
    for source in list(SOURCES.values()):
        if not (source.verification and source.enabled()):
            continue
        try:
            if source.verification.status().get("needs_person"):
                waiting.append({"id": source.id, "label": source.label})
        except Exception:
            pass  # A status that cannot be read is no reason to nag anyone
    return waiting


def rate_limited_until(source_id: str) -> float:
    """When a source's own rate limit lifts (a unix time), or 0 if it has none.
    Only sources with a verified session (Zarz's roads) can say."""
    source = get(source_id)
    if not (source and source.verification):
        return 0.0
    try:
        return float(source.verification.status().get("rate_limited_until") or 0)
    except Exception:
        return 0.0  # A status that cannot be read is no reason to paint anything amber


def pipeline_of(source_id: str | None) -> str | None:
    """Which download pipeline a source's jobs travel, or None if it is gone."""
    source = get(source_id)
    return source.pipeline if source else None


def resolve_isrc(isrc: str, artist: str, title: str,
                 allowed: set[str] | list[str] | None = None) -> dict | None:
    """Ask each source that can pin an exact recording by ISRC, in registry order.

    The first hit wins. A source that is switched off, outside *allowed*, or
    falls over while asking simply does not answer.
    """
    if not (isrc or "").strip():
        return None
    for source in SOURCES.values():
        if not source.resolve_isrc or (allowed is not None and source.id not in allowed):
            continue
        if not source.enabled():
            continue
        try:
            hit = source.resolve_isrc(isrc, artist, title)
        except Exception as exc:
            print(f"[sources] {source.id} ISRC lookup failed for {artist} - {title}: {exc}")
            continue
        if hit:
            return hit
    return None
