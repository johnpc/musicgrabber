"""What a Spotify playlist row shows besides the track's name (pure, no browser)."""

import re

_DURATION = re.compile(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})")
_TRACK_LINK = re.compile(r"/track/([A-Za-z0-9]{22})(?:[/?#]|$)")


def duration_seconds(parts: list[str]) -> int | None:
    """The row's length column: the last cell that is only a time, like 3:42 or 1:02:03."""
    for part in reversed(parts):
        found = _DURATION.fullmatch(part.strip())
        if found:
            hours, minutes, seconds = found.groups()
            if int(seconds) < 60:
                return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
    return None


def track_id(href: str | None) -> str | None:
    """The 22-character Spotify id from a row's /track/<id> link."""
    found = _TRACK_LINK.search(href or "")
    return found.group(1) if found else None


def row_details(artist: str, title: str, parts: list[str], href: str | None) -> dict:
    return {
        "artist": artist,
        "title": title,
        "duration_seconds": duration_seconds(parts),
        "spotify_id": track_id(href),
        "explicit": None,
    }
