"""Songs like this one: pick and order owned tracks that sound like a seed.

STAGE 1 STUB. The signatures and return shapes here are final, so the Native
player's mix endpoints can be built against them; the picking is not. Today it
returns the seed, one more by the same artist, and a stable shuffle of the rest
of the library with the artist rules applied, which is about as similar as a
pub jukebox. Genre tags, the sound analysis and the journey ordering replace
the inside of owned_mix() later without changing what callers see.

The design lives in ~/.agent-room/AM-ABUF-design.md (Part B, sections 5 and 6).
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from core.constants import MUSIC_DIR
from core.settings import get_setting
from library import library_index

# At most this many tracks by one artist in a mix, the seed included.
MAX_PER_ARTIST = 2


def _music_root(user_id: str | None) -> str:
    return str(Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id)))


def _stable_order(seed_rel_path: str, rel: str) -> str:
    return hashlib.blake2s(f"{seed_rel_path}\0{rel}".encode(), digest_size=8).hexdigest()


def _track(row: dict, reasons: list[str], confidence: float) -> dict:
    """An indexed row in the player's track shape, plus why it was picked."""
    track = {
        "path": row["relative_path"],
        "artist": row.get("artist") or "",
        "title": row.get("title") or "",
        "album": row.get("album") or "",
        "duration": float(row.get("duration") or 0.0),
        "codec": row.get("codec") or "",
        "bitrate_kbps": row.get("bitrate_kbps"),
        "rev": library_index.track_rev(row.get("size_bytes"), row.get("mtime_ns")),
    }
    track["reasons"] = reasons
    track["confidence"] = confidence
    return track


def owned_mix(
    user_id: str | None,
    seed_rel_path: str,
    *,
    preset: str = "similar",
    size: int = 25,
    new_slots: int = 8,
) -> dict | None:
    """The owned part of a mix, local only: never calls an external service.

    Returns None when the seed is not in the index (or the index cannot answer),
    otherwise:

        {"owned":   [seed, ...picks in play order],   at most size - new_slots tracks
         "reserve": [ranked owned tracks for topping up a shortfall],
         "signals": "full" | "basic" | "tags"}

    Each track is the player's track shape (path, artist, title, album,
    duration, codec, bitrate_kbps, rev) plus "reasons" (short display strings)
    and "confidence" (0 to 1). The seed is always first. `preset` is "similar"
    or, later, "underplayed".
    """
    root = _music_root(user_id)
    rows = library_index.indexed_files(root)
    if not rows:
        return None
    by_path = {row["relative_path"]: row for row in rows if row.get("relative_path")}
    seed = by_path.get(seed_rel_path)
    if seed is None:
        return None

    def artist_of(row: dict) -> str:
        return row.get("artist_key") or (row.get("artist") or "").casefold()

    playable = [
        row for row in by_path.values()
        if row["relative_path"] != seed_rel_path and row.get("title") and (row.get("size_bytes") or 0) > 0
    ]
    playable.sort(key=lambda row: _stable_order(seed_rel_path, row["relative_path"]))
    seed_artist = artist_of(seed)
    same_artist = [row for row in playable if artist_of(row) == seed_artist]
    others = [row for row in playable if artist_of(row) != seed_artist]

    want_owned = max(1, size - new_slots)
    counts: dict[str, int] = {seed_artist: 1}
    picked: list[dict] = [_track(seed, ["your pick"], 1.0)]
    reserve: list[dict] = []
    last_artist = seed_artist
    for row in [*same_artist[:1], *others]:
        artist = artist_of(row)
        if counts.get(artist, 0) >= MAX_PER_ARTIST:
            continue
        reason = ["same artist"] if artist == seed_artist else []
        if len(picked) < want_owned:
            if artist == last_artist and artist != seed_artist:
                continue
            picked.append(_track(row, reason, 0.1))
            counts[artist] = counts.get(artist, 0) + 1
            last_artist = artist
        elif len(reserve) < size:
            reserve.append(_track(row, reason, 0.1))
            counts[artist] = counts.get(artist, 0) + 1
        else:
            break
    return {"owned": picked, "reserve": reserve, "signals": "tags"}


def new_candidates(
    user_id: str | None,
    seed_rel_path: str,
    owned_mix_result: dict,
    *,
    limit: int = 8,
    budget_s: float = 10.0,
) -> list[dict]:
    """New tracks worth fetching for this mix, best first. May call Deezer and
    ListenBrainz, so call it from the background job, never the request.

    Each item: {"artist", "title", "album", "duration", "isrc", "deezer_id",
    "reasons", "confidence"}, already filtered against the library, Made for
    you dismissals, and the mix's artist rules. Stub: none yet.
    """
    return []
