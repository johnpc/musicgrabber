"""
MusicGrabber - Metadata lookup

Where a download asks who it is: fingerprint first, then MusicBrainz by name,
and Deezer to fill in an album MusicBrainz could not name.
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
from toolkit import deezer
from toolkit.matching import compute_match_confidence


# Deezer lists up to a handful of genres per album; two is plenty to tag a track with.
DEEZER_GENRE_LIMIT = 2

# Deezer occasionally files a track under a greatest-hits or live package even
# when record_type says "album", and the title usually gives it away. Belt and
# braces alongside the record_type check so we don't route a studio single into
# "The Very Best Of...".
_DEEZER_NONCANONICAL_ALBUM_RE = re.compile(
    r"\b(greatest hits|best of|the hits|hits collection|anthology|essentials?|"
    r"compilation|live|unplugged|in concert|karaoke|tribute|soundtrack|"
    r"original score|o\.?s\.?t\.?)\b",
    re.IGNORECASE,
)


def lookup_deezer_album(artist: str, title: str) -> Optional[dict]:
    """Ask Deezer which album a track belongs to, to fill MusicBrainz's gaps.

    MusicBrainz is canonical but slow to ingest new releases, so plenty of fresh
    singles come back album-less and never get routed out of Singles/. Deezer's
    catalogue is bang up to date and hands us the album inline, so we use it
    purely to plug that hole: only when MB gave us no album, and only if Deezer
    is confident it's the same track AND the album looks like a real studio
    release (record_type album/ep, not a 'Now 87' compilation).

    Returns a dict with 'album' (+ optional year/track_number/track_total), or
    None. Deliberately does NOT return a duration, so it never trips the
    MusicBrainz duration sanity check on a path that previously had no album.
    """
    if not get_setting_bool("enable_deezer_metadata", True):
        return None
    if not (artist and title):
        return None

    def _search(query: str) -> list[dict]:
        try:
            return deezer.search_tracks(query, DEEZER_METADATA_SEARCH_LIMIT)
        except Exception as exc:
            print(f"Deezer album lookup search failed for {artist} - {title}: {exc}")
            return []

    try:
        # Advanced query keeps Deezer honest about which field is which; if
        # that's too strict to match, fall back to a loose free-text search.
        items = _search(f'artist:"{deezer.phrase(artist)}" track:"{deezer.phrase(title)}"')
        if not items:
            items = _search(f"{artist} {title}")
        if not items:
            return None

        # Shared confidence scorer picks the best track and the version-aware
        # penalty keeps a remix/live cut from sneaking past a plain query.
        best, best_conf = None, 0.0
        for item in items:
            cand_title = item.get("title") or ""
            cand_artist = (item.get("artist") or {}).get("name") or ""
            conf, _ = compute_match_confidence(artist, title, cand_title, cand_artist)
            if conf > best_conf:
                best, best_conf = item, conf
        if not best or best_conf < DEEZER_METADATA_MATCH_FLOOR:
            return None

        album_obj = best.get("album") or {}
        album_id = album_obj.get("id")
        album_title = (album_obj.get("title") or "").strip()
        if not album_id or not album_title:
            return None

        # One more call to learn the album's type, year and track count.
        # Only ever runs on the MB-miss path, so it's cheap in aggregate.
        album = deezer.album(album_id)

        record_type = (album.get("record_type") or "").lower()
        if record_type not in ("album", "ep"):
            # Singles and compilations don't earn a folder of their own.
            return None
        if _DEEZER_NONCANONICAL_ALBUM_RE.search(album_title):
            return None

        meta = {"album": album_title, "metadata_source": "deezer_album"}
        # The album's own artist, not the one we searched for: "tv off" by
        # Kendrick Lamar & Lefty GunPlay is on Kendrick Lamar's GNX, and an album
        # artist per guest splits the album in a music server (GitLab #132).
        album_artist = ((album.get("artist") or {}).get("name") or "").strip()
        if album_artist:
            meta["album_artist"] = album_artist
        release_date = album.get("release_date") or ""
        if len(release_date) >= 4 and release_date[:4].isdigit():
            meta["year"] = release_date[:4]
        # The album object we already fetched names its genres; "All" and "N/A"
        # are Deezer's way of saying it has not decided.
        genres = [
            str(g.get("name")).strip() for g in (album.get("genres") or {}).get("data") or []
            if isinstance(g, dict) and g.get("name") and str(g["name"]).strip().lower() not in ("all", "n/a")
        ]
        if genres:
            meta["genres"] = genres[:DEEZER_GENRE_LIMIT]
        nb_tracks = album.get("nb_tracks")
        if isinstance(nb_tracks, int) and nb_tracks > 0:
            meta["track_total"] = nb_tracks
        # Deezer's album tracklist comes back in running order but doesn't carry
        # an explicit track_position, so the track's index in the list is its
        # number. Correct for single-disc albums (the overwhelming majority of
        # the new-single case this path serves); only set track_total alongside
        # it so we never write a bare "/11" with no number.
        track_id = best.get("id")
        tracklist = (album.get("tracks") or {}).get("data") or []
        for idx, entry in enumerate(tracklist):
            if entry.get("id") == track_id:
                meta["track_number"] = idx + 1
                break
        else:
            meta.pop("track_total", None)
        return meta

    except Exception as e:
        print(f"Deezer album lookup failed for {artist} - {title}: {e}")
        return None


def lookup_metadata(artist: str, title: str, file_path: Path = None,
                    acoustid_contrary: Optional[list] = None) -> Optional[dict]:
    """Look up track metadata, trying audio fingerprinting first.

    The hierarchy of increasingly desperate measures:
    1. Fingerprint the file with fpcalc -> query AcoustID
    2. If AcoustID matches, fetch the release date from MusicBrainz by recording ID
    3. If fingerprinting fails or scores too low, fall back to text-based MusicBrainz search
    4. If MusicBrainz still gave us no album, ask Deezer to fill that one field

    Returns a dict with 'title', 'artist', 'album', 'year' or None.

    *acoustid_contrary* collects the recordings of a sure fingerprint that
    named something other than what was asked for (see `_lookup_acoustid`), so
    stricter matching can judge the file without a second lookup.
    """
    result = _lookup_metadata_musicbrainz(artist, title, file_path, acoustid_contrary)

    # Step 4: MusicBrainz couldn't pin down an album (common for brand-new
    # releases it hasn't ingested yet). Deezer usually can, so let it fill the
    # one field auto-album routing actually needs. We never overwrite anything
    # MusicBrainz was sure about; Deezer only adds what's missing.
    if get_setting_bool("enable_deezer_metadata", True) and (not result or not result.get("album")):
        deezer = lookup_deezer_album(artist, title)
        if deezer and deezer.get("album"):
            if result is None:
                result = {"title": title, "artist": artist}
            for key in ("album", "year", "track_number", "track_total", "album_artist", "genres"):
                if deezer.get(key) and not result.get(key):
                    result[key] = deezer[key]
            result.setdefault("metadata_source", deezer.get("metadata_source", "deezer_album"))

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
