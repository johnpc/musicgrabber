"""
MusicGrabber - What a playlist importer is

Every importer module in platforms/ exports PLATFORMS: one Platform per kind
of link it reads. Most have one; Spotify has two (playlists and albums, then
liked songs), ListenBrainz two (a playlist, and a user whose "Created for You"
playlists are all wanted), and tidal.py carries Monochrome too, whose shares
are Tidal ids on somebody else's host.

A Platform's id is what watched_playlists.platform stores, so an id is never
renamed: rows from years ago still carry it.
"""

from dataclasses import dataclass
from typing import Callable, NamedTuple

from toolkit.matching import parse_query
from toolkit.scoring import positive_seconds

class PlaylistRead(NamedTuple):
    """Tracklist and its completeness, separate from any informational warning."""

    tracks: list[tuple[str, str]]
    name: str
    warning: str | None
    video_ids: list[str | None]  # Original YouTube IDs, aligned with tracks.
    partial: bool = False


class _DetailedRead(PlaylistRead):
    """A PlaylistRead that also says what the source knew about each track.

    An ordinary subclass, so it is still the same five-field tuple that every
    caller already unpacks; the extra rides along as an attribute.
    """

    details: list[dict] | None = None


def with_details(read: PlaylistRead, details: list[dict] | None) -> PlaylistRead:
    """`read` plus per-track details ({"artist", "title", "duration_seconds",
    "spotify_id", ...}, aligned with its tracks), or `read` itself when the
    source had nothing beyond the names or the list does not line up."""
    if not details or len(details) != len(read.tracks):
        return read
    detailed = _DetailedRead(*read)
    detailed.details = details
    return detailed


def read_lengths(read: PlaylistRead) -> list[float | None]:
    """Each track's length in seconds as the source states it, aligned with
    read.tracks; None where it said nothing (or nothing sensible).

    Taken by position, never by matching the details' own artist and title:
    those can disagree with the tracks' split when an artist's name contains
    " - ", and with_details has already refused any list that does not line up.
    """
    tracks = read[0]  # also copes with a plain tuple standing in for a read
    details = getattr(read, "details", None) or []
    if len(details) != len(tracks):
        return [None] * len(tracks)
    return [
        positive_seconds(item.get("duration_seconds")) if isinstance(item, dict) else None
        for item in details
    ]


def length_item(artist: str, title: str, seconds) -> dict:
    """One track's details for an importer that knows only its length."""
    return {"artist": artist, "title": title, "duration_seconds": seconds}


@dataclass(frozen=True)
class Platform:
    id: str

    # match_playlist(url) -> the id to file the link under (a playlist id, a
    # username, or the url itself when nothing shorter identifies it), or None
    # if the link is not one of ours. read_playlist(url, user_id) reads it.
    match_playlist: Callable[[str], str | None] | None = None
    read_playlist: Callable[[str, str | None], PlaylistRead] | None = None

    # parse_album(url) -> {"id", "artist", "album"} when the link is one of our
    # album pages, else None. Naming the album is best effort: a failed scrape
    # leaves artist and album as None, but the link is still recognised, since
    # that judgement is a pattern match and not the network call.
    parse_album: Callable[[str], dict | None] | None = None

    # read_playlist_quick(url, user_id): the same, but fast and possibly short; the
    # PlaylistRead it returns says partial when it is. Optional: a service without
    # one is simply read in full.
    read_playlist_quick: Callable[[str, str | None], PlaylistRead] | None = None

    # A link naming several playlists at once: expand(matched id) -> a list of
    # {"playlist_url", "name", "tracks", ...}, one per playlist.
    expand: Callable[[str], list[dict]] | None = None

    # The source a new watched playlist from here prefers when the user has not
    # picked one: a SoundCloud set is best fetched from SoundCloud.
    preferred_source: str | None = None


def split_tracks(track_strings: list[str]) -> list[tuple[str, str]]:
    """The scrapers' "Artist - Title" strings back into (artist, title) pairs."""
    tracks = []
    for track_str in track_strings:
        if " - " in track_str:
            artist, title = track_str.split(" - ", 1)
            tracks.append((artist.strip(), title.strip()))
        else:
            tracks.append(("Unknown", track_str.strip()))
    return tracks


def read_scraped(result: dict) -> PlaylistRead:
    """Adapt a scraper's dict, preserving its explicit partial-read flag."""
    tracks = split_tracks(result["tracks"])
    items = result.get("items")
    return with_details(PlaylistRead(
        tracks, result["playlist_name"], result.get("warning"),
        [None] * len(tracks), partial=bool(result.get("partial")),
    ), items if isinstance(items, list) else None)


def first_track_artist(tracks: list[str]) -> str | None:
    """Best-guess album artist: the artist half of the first scraped track.

    Good enough for the overwhelming majority of albums, which have a single
    artist. A genuine Various Artists compilation just comes back with
    whichever act happens to sit first in the tracklist; that's fine because
    match_album_to_musicbrainz already treats a "Various Artists" credit as
    legitimate rather than something to gate on, and the album title carries
    most of the matching weight anyway.
    """
    if not tracks:
        return None
    artist, _ = parse_query(tracks[0])
    return artist or None
