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

import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, NamedTuple

from fastapi import HTTPException

from toolkit.matching import parse_query
from toolkit.scoring import positive_seconds

class PlaylistRead(NamedTuple):
    """Tracklist and its completeness, separate from any informational warning."""

    tracks: list[tuple[str, str]]
    name: str
    warning: str | None
    video_ids: list[str | None]  # Original YouTube IDs, or a pinned source's own URLs, aligned with tracks.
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

    # False for an importer that only does one-off imports so far: its links
    # are turned away from Watched Playlists with a reason, not half-watched.
    watchable: bool = True

    # True for a list that forgets its own past, as a feed drops old episodes:
    # watching it is always append, since mirror would forget them too.
    append_only: bool = False

    # True when reading it uses an account the administrator connected for the
    # whole server, so nobody else may name what it reads.
    admin_only: bool = False

    # channel_link(channel id, first post) -> the link to watch, for a service
    # whose playlists are picked from a list rather than pasted (Telegram).
    channel_link: Callable[[int, int], str] | None = None

    # Optional, account-scoped browsing for Bulk Import.
    read_library: Callable[[str | None], dict] | None = None
    read_library_tracks: Callable[[str, str | None], PlaylistRead] | None = None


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


_BROWSER_SCRIPT = (Path(__file__).parent / "browserpage.py").resolve()


def load_page_in_browser(
    label: str, url: str, marker: str, *, wait: int, timeout: int,
    scratch: str, timeout_detail: str | None = None,
) -> str:
    """One page's HTML as SeleniumBase rendered it, or an HTTPException.

    Runs browserpage.py as its own process. `marker` is the text that says the
    page has drawn what the caller wants, waited for up to `wait` seconds (the
    page is handed back regardless, and the caller says what is wrong with it);
    `timeout` is how long the whole process may take. `label` names the site in
    messages, `scratch` prefixes the throwaway directory, and `timeout_detail`
    overrides the 504's wording.
    """
    # SeleniumBase writes locks and diagnostics relative to its cwd, so it gets
    # private scratch space, and the page lands there too rather than on stdout.
    with tempfile.TemporaryDirectory(prefix=f"mg-{scratch}-") as work_dir:
        out = Path(work_dir) / "page.html"
        env = {
            **os.environ,
            "BROWSERPAGE_URL": url, "BROWSERPAGE_OUT": str(out), "BROWSERPAGE_MARKER": marker,
            "BROWSERPAGE_WAIT": str(wait), "BROWSERPAGE_LABEL": label,
        }
        try:
            result = subprocess.run(
                ["python3", str(_BROWSER_SCRIPT)],
                capture_output=True, text=True, env=env, cwd=work_dir, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail=timeout_detail or f"Timed out loading the {label} page.")
        if result.stderr:
            print(f"[{label}] browser stderr: {result.stderr[:500]}")
        # SeleniumBase chatters on stdout, so the verdict is the last JSON line.
        verdict = None
        for line in reversed((result.stdout or "").strip().splitlines()):
            if line.strip().startswith("{"):
                try:
                    verdict = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        if not (verdict and verdict.get("success")) or not out.exists():
            error = (verdict or {}).get("error") or (result.stdout or "no answer")[-200:]
            raise HTTPException(status_code=502, detail=f"Could not load the {label} page: {error}")
        return out.read_text(encoding="utf-8", errors="ignore")
