"""
MusicGrabber - Metadata lookup

Where a download asks who it is: fingerprint first, then MusicBrainz by name,
and Apple Music to fill in an album MusicBrainz could not name.
"""

import re
from pathlib import Path
from typing import Optional

from core.constants import (
    MIN_SONG_DURATION_SECS, DEEZER_METADATA_MATCH_FLOOR, DEEZER_METADATA_SEARCH_LIMIT,
)
from core.settings import get_setting_bool
from metadata.acoustid import _lookup_acoustid, _run_fpcalc
from metadata.musicbrainz import _lookup_musicbrainz_by_id, lookup_musicbrainz
from toolkit import apple_catalogue
from toolkit.matching import compute_match_confidence


# Keep compilations and live packages out of automatic studio album folders.
_NONCANONICAL_ALBUM_RE = re.compile(
    r"\b(greatest hits|best of|the hits|hits collection|anthology|essentials?|"
    r"compilation|unplugged|in concert|karaoke|tribute|soundtrack|"
    r"original score|o\.?s\.?t\.?)\b"
    # A concert, not any title with the word in it: "Live Through This" is a studio album.
    r"|[(\[]live\b|\blive\s+(?:at|from|in|on|sessions?|version|recordings?|album)\b|\blive\s+\d"
    r"|(?<!long )\blive\W*$",
    re.IGNORECASE,
)


def lookup_apple_album(artist: str, title: str) -> Optional[dict]:
    """Fill a MusicBrainz gap from a confident track match and its own release."""
    if not artist or not title or not get_setting_bool("enable_deezer_metadata", True):
        return None
    try:
        songs = apple_catalogue.search_songs(f"{artist} {title}", DEEZER_METADATA_SEARCH_LIMIT)
        best, best_conf = None, 0.0
        for song in songs:
            if not song.get("album_id") or not song.get("artist") or not song.get("title"):
                continue
            name = song.get("album") or ""
            if name.casefold().endswith(" - single") or _NONCANONICAL_ALBUM_RE.search(name):
                continue
            confidence, _ = compute_match_confidence(artist, title, song["title"], song["artist"], catalogue=True)
            if confidence > best_conf:
                best, best_conf = song, confidence
        if not best or best_conf < DEEZER_METADATA_MATCH_FLOOR:
            return None

        album = apple_catalogue.album_by_id(best["album_id"])
        if not album or album.get("is_single") or album.get("is_compilation"):
            return None
        name = (album.get("title") or "").strip()
        if not name or name.casefold().endswith(" - single") or _NONCANONICAL_ALBUM_RE.search(name):
            return None
        meta = {"album": name.removesuffix(" - EP"), "metadata_source": "apple_album"}
        # A guest credit must not split one release across several folders (#132).
        if album.get("artist"):
            meta["album_artist"] = album["artist"]
        year = (album.get("release_date") or "")[:4]
        if len(year) == 4 and year.isdigit():
            meta["year"] = year
        genre = album.get("genre")
        if genre and genre.casefold() not in ("all", "music", "n/a"):
            meta["genres"] = [genre]
        number, total = best.get("track_number"), album.get("track_count")
        if number and (best.get("disc_number") or 1) > 1:
            # Apple starts again at 1 on each disc but counts the album whole, and
            # "6 of 31" is a song on disc one. Use the running order instead.
            try:
                order = [track["id"] for track in apple_catalogue.album_tracks(best["album_id"])]
            except Exception:
                order = []  # the album is still worth having without the number
            number = order.index(best["id"]) + 1 if best.get("id") in order else None
        if number and total and 0 < number <= total:
            meta["track_number"] = number
            meta["track_total"] = total
        return meta
    except Exception as exc:
        print(f"Apple album lookup failed for {artist} - {title}: {type(exc).__name__}")
        return None


def lookup_metadata(artist: str, title: str, file_path: Path = None,
                    acoustid_contrary: Optional[list] = None) -> Optional[dict]:
    """Look up track metadata, trying audio fingerprinting first.

    The hierarchy of increasingly desperate measures:
    1. Fingerprint the file with fpcalc -> query AcoustID
    2. If AcoustID matches, fetch the release date from MusicBrainz by recording ID
    3. If fingerprinting fails or scores too low, fall back to text-based MusicBrainz search
    4. If MusicBrainz still gave us no album, ask Apple Music to fill that one field

    Returns a dict with 'title', 'artist', 'album', 'year' or None.

    *acoustid_contrary* collects the recordings of a sure fingerprint that
    named something other than what was asked for (see `_lookup_acoustid`), so
    stricter matching can judge the file without a second lookup.
    """
    result = _lookup_metadata_musicbrainz(artist, title, file_path, acoustid_contrary)

    # Step 4: MusicBrainz couldn't pin down an album (common for brand-new
    # releases it hasn't ingested yet). Apple Music usually can, so let it fill the
    # one field auto-album routing actually needs. We never overwrite anything
    # MusicBrainz was sure about; Apple Music only adds what's missing.
    if get_setting_bool("enable_deezer_metadata", True) and (not result or not result.get("album")):
        extra = lookup_apple_album(artist, title)
        if extra and extra.get("album"):
            if result is None:
                result = {"title": title, "artist": artist}
            for key in ("album", "year", "track_number", "track_total", "album_artist", "genres"):
                if extra.get(key) and not result.get(key):
                    result[key] = extra[key]
            result.setdefault("metadata_source", extra.get("metadata_source", "apple_album"))

    return result


def _lookup_metadata_musicbrainz(artist: str, title: str, file_path: Path = None,
                                 acoustid_contrary: Optional[list] = None) -> Optional[dict]:
    """AcoustID + MusicBrainz half of lookup_metadata (steps 1-3)."""
    if not get_setting_bool("enable_musicbrainz", True):
        return None

    # Step 1: Try AcoustID fingerprinting (if we have a file to work with)
    if file_path and file_path.exists():
        fp_result = _run_fpcalc(file_path)
        if fp_result:
            duration, fingerprint = fp_result
            if duration < MIN_SONG_DURATION_SECS:
                # Clips this short fingerprint unreliably  -  AcoustID might return
                # a confident match for the correct song, but we'd be tagging the wrong
                # (too short) file with metadata that doesn't describe it. Skip it.
                print(
                    f"AcoustID skipped: file is only {duration}s "
                    f"(< {MIN_SONG_DURATION_SECS}s), too short to fingerprint reliably"
                )
                fp_result = None
        if fp_result:
            duration, fingerprint = fp_result
            if acoustid_contrary is None:
                acoustid_meta = _lookup_acoustid(duration, fingerprint, artist, title)
            else:
                acoustid_meta = _lookup_acoustid(
                    duration, fingerprint, artist, title, contrary=acoustid_contrary,
                )

            if acoustid_meta:
                acoustid_meta["metadata_source"] = "acoustid_fingerprint"
                # Step 2: Fill in release info (album, year, duration) from MusicBrainz
                recording_id = acoustid_meta.get("recording_id")
                if recording_id:
                    mb_extra = _lookup_musicbrainz_by_id(recording_id, expected_artist=artist)
                    if mb_extra:
                        if mb_extra.get("year") and not acoustid_meta.get("year"):
                            acoustid_meta["year"] = mb_extra["year"]
                        if mb_extra.get("album") and not acoustid_meta.get("album"):
                            acoustid_meta["album"] = mb_extra["album"]
                        # Only beside its own album: another release's artist
                        # would be a pairing nobody released.
                        if mb_extra.get("album_artist") and acoustid_meta.get("album") == mb_extra.get("album"):
                            acoustid_meta.setdefault("album_artist", mb_extra["album_artist"])
                        if mb_extra.get("track_number") and not acoustid_meta.get("track_number"):
                            acoustid_meta["track_number"] = mb_extra["track_number"]
                        if mb_extra.get("track_total") and not acoustid_meta.get("track_total"):
                            acoustid_meta["track_total"] = mb_extra["track_total"]
                        if mb_extra.get("expected_duration_secs") and not acoustid_meta.get("expected_duration_secs"):
                            acoustid_meta["expected_duration_secs"] = mb_extra["expected_duration_secs"]
                        if mb_extra.get("release_mbid") and not acoustid_meta.get("release_mbid"):
                            acoustid_meta["release_mbid"] = mb_extra["release_mbid"]
                        if mb_extra.get("genres") and not acoustid_meta.get("genres"):
                            acoustid_meta["genres"] = mb_extra["genres"]

                return acoustid_meta

    # Step 3: Fall back to text-based MusicBrainz search
    return lookup_musicbrainz(artist, title)
