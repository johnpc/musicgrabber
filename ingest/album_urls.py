"""
MusicGrabber - Streaming album URL resolution

Detects whether a pasted URL points at a whole ALBUM, as opposed to a
playlist or a single track, on the services MusicGrabber already knows how to
scrape, then turns that into a MusicBrainz match ready for the album download
pipeline (or a confirmation prompt, if the match isn't confident enough).

Recognising the link and naming the album is each importer's own business
(platforms/, through the registry); every one of them borrows the scraper its
playlists already use, apart from Amazon, whose album pages need a browser of
their own (see platforms/amazonalbum.py, and docs/requests and bugs.md for the
approaches that did not work, so nobody re-runs them).

Note that all any of these has to produce is an artist and an album title.
The real tracklist comes from MusicBrainz once the album is matched, so a
scraper that can name the album has done its whole job here.
"""

import platforms
from metadata.releases import match_album_to_musicbrainz


def parse_album_url(url: str) -> dict | None:
    """Identify an ALBUM url on a supported service and scrape its artist/album.

    Returns {"service": ..., "id": ..., "artist": ..., "album": ...} when the
    url matches a known album shape, where service is the importer's id
    (spotify, apple, youtube, beatport, tidal, monochrome or amazon).
    artist/album are filled in on a best-effort basis: a scrape failure (dead
    link, private album, service hiccup) leaves them as None but the url is
    still "recognised", since that judgement is a pure pattern match and does
    not depend on the network call succeeding.

    Returns None when the url is not a recognised album url at all, including
    a *playlist* or *track* url from those same services; those are a different
    job (Bulk Import's ordinary playlist path already handles them).
    """
    url = (url or "").strip()
    if not url:
        return None
    return platforms.parse_album(url)


def resolve_album_url(url: str) -> dict:
    """Resolve a streaming album url all the way to a MusicBrainz match.

    Combines parse_album_url with metadata.match_album_to_musicbrainz so a
    caller can go straight from a pasted url to either the album download
    pipeline (confident match) or a confirmation prompt (not confident).

    Returns:
        {
            "recognised": bool,   # False: not a recognised album url at all
            "service": str | None,  # the importer's id, e.g. "spotify"
            "artist": str | None,  # as scraped from the streaming service
            "album": str | None,
            "match": dict | None,  # best MusicBrainz release-group candidate
            "confidence": float,
            "confident": bool,     # True -> caller may proceed to the album pipeline
            "candidates": list,    # offer these when not confident
        }

    Raises MusicBrainzUnavailable (from metadata.py) when MusicBrainz itself
    cannot be reached, so the caller can show a Retry rather than a false
    "no match found".
    """
    parsed = parse_album_url(url)
    if parsed is None:
        return {
            "recognised": False, "service": None, "artist": None, "album": None,
            "match": None, "confidence": 0.0, "confident": False, "candidates": [],
        }

    artist, album = parsed.get("artist"), parsed.get("album")
    if not album:
        # Recognised the url shape but couldn't scrape anything off it; no
        # album title means nothing sensible to match against.
        return {
            "recognised": True, "service": parsed["service"],
            "artist": artist, "album": album,
            "match": None, "confidence": 0.0, "confident": False, "candidates": [],
        }

    match_result = match_album_to_musicbrainz(artist or "", album)
    return {
        "recognised": True,
        "service": parsed["service"],
        "artist": artist,
        "album": album,
        **match_result,
    }
