"""
MusicGrabber - AcoustID fingerprinting

Fingerprints the audio with fpcalc, asks AcoustID who it is, and picks the
release group that best describes the recording.
"""

import json
import re
import subprocess
from pathlib import Path
from typing import Optional

import httpx

from core.constants import (
    VERSION, TIMEOUT_HTTP_REQUEST, TIMEOUT_FPCALC, ACOUSTID_MIN_SCORE, ACOUSTID_STRICT_SCORE,
    MB_DURATION_TOLERANCE,
)
from core.settings import get_setting


def _run_fpcalc(file_path: Path) -> Optional[tuple[int, str]]:
    """Run fpcalc on an audio file and return (duration, fingerprint).

    Returns None if fpcalc isn't installed, the file is unreadable,
    or the audio is too short to fingerprint (happens with previews
    and other sad little clips).
    """
    try:
        result = subprocess.run(
            ["fpcalc", "-json", str(file_path)],
            capture_output=True, text=True,
            timeout=TIMEOUT_FPCALC
        )
        if result.returncode != 0:
            return None

        data = json.loads(result.stdout)
        duration = int(data.get("duration", 0))
        fingerprint = data.get("fingerprint", "")

        if not fingerprint or duration < 1:
            return None

        return duration, fingerprint

    except (subprocess.TimeoutExpired, json.JSONDecodeError, Exception):
        return None


def _score_recording(recording: dict, expected_artist: str, expected_title: str) -> int:
    """Score how well an AcoustID recording matches what we think we downloaded.

    AcoustID returns a pile of recordings for a fingerprint  -  covers, remasters,
    compilations, and occasionally Kylie Minogue. This picks the one that
    actually matches what we asked for.
    """
    score = 0
    artist_names = [a.get("name", "").lower() for a in recording.get("artists", [])]
    rec_title = (recording.get("title") or "").lower()
    exp_artist = expected_artist.lower()
    exp_title = expected_title.lower()

    # Artist match is the strongest signal
    if any(exp_artist in name or name in exp_artist for name in artist_names):
        score += 10

    # Title match  -  bonus for exact match, smaller bonus for substring
    if exp_title == rec_title:
        score += 8
    elif exp_title in rec_title or rec_title in exp_title:
        score += 5

    # Penalise covers, remixes, and karaoke  -  we want the real deal
    if "cover" in rec_title or "karaoke" in rec_title or "tribute" in rec_title:
        score -= 8

    # Penalise remastered/live/session versions  -  prefer the original
    if "remaster" in rec_title or "live" in rec_title or "session" in rec_title:
        score -= 2

    # Slight bonus for having release groups (means it's well-catalogued)
    if recording.get("releasegroups"):
        score += 1

    return score


# Secondary types that disqualify a release from deciding what album a track
# belongs to. Scoring already penalises these, but a penalty only helps when
# there is something better to lose to: max() over a single dreadful candidate
# still returns the dreadful candidate. "Promo Only: Mainstream Radio, January
# 2010" scored -20 and was picked anyway, purely because it was the only release
# MusicBrainz knew about for that recording, and a Paramore single duly acquired
# a track number from a radio promo compilation.
_POOR_ALBUM_CONTEXT_SECONDARY = {
    "compilation", "live", "remix", "soundtrack",
    "dj-mix", "mixtape/street", "demo", "interview",
}


def _release_group_is_poor_album_context(rg: dict) -> bool:
    """True when a release group should not be trusted for album name or track position.

    Deliberately categorical rather than a score threshold: "is this a compilation"
    is a fact MusicBrainz already tells us, whereas "is -8 bad enough" is a number
    somebody has to keep re-tuning every time the scorer changes.
    """
    secondary = [t.lower() for t in (rg.get("secondary-types") or rg.get("secondarytypes") or [])]
    if any(t in _POOR_ALBUM_CONTEXT_SECONDARY for t in secondary):
        return True
    for ac in rg.get("artist-credit") or []:
        if isinstance(ac, dict):
            name = (ac.get("name") or (ac.get("artist") or {}).get("name") or "").lower()
            if "various" in name:
                return True
    return False


def _score_release_group(rg: dict, expected_artist: str) -> int:
    """Score a MusicBrainz release group for use as the canonical album.

    Higher = better. Prefers studio albums by the actual artist; penalises
    compilations, promos, radio edits, deluxe/remaster editions, and Various
    Artists releases so we don't end up tagging everything as 'Promo Only
    Modern Rock Radio, Vol 47' or 'Astroworld X (Expanded Anniversary Remix)'.
    """
    score = 0
    primary_type  = (rg.get("type") or rg.get("primary-type") or "").lower()
    secondary_types = [t.lower() for t in (rg.get("secondary-types") or rg.get("secondarytypes") or [])]
    title = (rg.get("title") or "").lower()

    # Strongly prefer studio albums
    if primary_type == "album":
        score += 10
    elif primary_type == "single":
        score += 4
    elif primary_type == "ep":
        score += 3

    # Penalise compilations, soundtracks, remixes, live albums, promos
    _bad_secondary = {"compilation", "live", "remix", "soundtrack", "dj-mix", "mixtape/street", "demo"}
    if any(t in _bad_secondary for t in secondary_types):
        score -= 8

    # Penalise "Promo Only", "Radio", "Now That's What I Call Music", etc.
    _bad_title_fragments = ["promo only", "promo-only", "various artist", "radio edit",
                            "now that's what i call", "now that's what", "hits ", "greatest hits",
                            "best of", "collection", "the very best", "extracts from",
                            "extracts", "sampler", "advance", "promo sampler", "album sampler"]
    if any(frag in title for frag in _bad_title_fragments):
        score -= 10

    # Penalise reissues, deluxe editions, anniversary pressings, etc.
    # These are almost never the canonical release the user actually wants.
    _edition_fragments = ["deluxe", "remaster", "anniversary", "expanded",
                          "bonus track", "special edition", "collector",
                          "complete edition", "super deluxe"]
    if any(frag in title for frag in _edition_fragments):
        score -= 4

    # Slight preference for shorter titles; the original album is usually
    # "Astroworld" not "Astroworld X (Expanded Anniversary Edition)".
    # Cap the penalty so absurdly long names don't dominate the score.
    title_len = len(rg.get("title") or "")
    if title_len > 30:
        score -= min((title_len - 30) // 10, 3)  # -1 per 10 chars over 30, max -3

    # Prefer earlier releases; the original pressing is more likely canonical.
    # Works with both release-group `first-release-date` and individual
    # release `date` (callers may stash it under `_date` before scoring).
    date_str = rg.get("first-release-date") or rg.get("_date") or ""
    year_match = re.match(r'(\d{4})', date_str)
    if year_match:
        year = int(year_match.group(1))
        # Small bonus scaled so earlier years win ties but don't override
        # type-based scoring. 2000 -> +2, 2010 -> +1, 2020+ -> 0
        score += max(0, (2025 - year) // 10)

    # Check release group artist credits
    rg_artist_credit = rg.get("artist-credit") or []
    for ac in rg_artist_credit:
        if isinstance(ac, dict):
            artist_name = (ac.get("name") or ac.get("artist", {}).get("name") or "").lower()
            if "various" in artist_name:
                score -= 12
            elif expected_artist and expected_artist.lower() in artist_name:
                score += 6  # Artist's own release
            elif expected_artist and artist_name in expected_artist.lower():
                score += 4  # Close enough

    return score


def _extract_recording_metadata(recording: dict, expected_artist: str = "") -> dict:
    """Pull artist, title, album, and recording_id from an AcoustID recording."""
    metadata = {
        "title": recording.get("title"),
        "artist": None,
        "album": None,
        "year": None,
        "recording_id": recording.get("id"),
    }

    # AcoustID lists the credit's artists one by one, lead first.
    named = [a["name"] for a in recording.get("artists") or [] if a.get("name")]
    if named:
        metadata["artist"] = " & ".join(named)
        metadata["lead_artist"] = named[0]

    artist_for_scoring = metadata["artist"] or expected_artist

    # Extract album from release groups  -  prefer studio albums by the actual artist
    # Same rule as the by-id lookup: a compilation is not an album this track
    # belongs to, it is somewhere the track happens to also appear.
    releasegroups = [
        rg for rg in (recording.get("releasegroups", []) or [])
        if not _release_group_is_poor_album_context(rg)
    ]
    if releasegroups:
        album_rg = max(releasegroups, key=lambda rg: _score_release_group(rg, artist_for_scoring))
        metadata["album"] = album_rg.get("title")

    return metadata


def _lookup_acoustid(duration: int, fingerprint: str,
                     expected_artist: str = "", expected_title: str = "",
                     contrary: Optional[list] = None) -> Optional[dict]:
    """Ask AcoustID what this audio actually is.

    Returns a dict with title, artist, album, and recording_id
    if we get a confident match, or None if AcoustID shrugs.
    Uses the expected artist/title to pick the best recording from
    the (often chaotic) list AcoustID returns.

    *contrary*, when given, is filled in on one particular kind of None: a
    fingerprint AcoustID is sure of (ACOUSTID_STRICT_SCORE or better) whose
    recordings did not match what we asked for. Each entry is a dict of
    fp_score, title, artists and recording_id. Whether that adds up to a
    different song is for `metadata.versions.acoustid_names_another_song`.
    """
    try:
        headers = {"User-Agent": f"MusicGrabber/{VERSION} (https://gitlab.com/g33kphr33k/musicgrabber)"}

        params = {
            "client": get_setting("acoustid_api_key", "0NILMQojj4"),
            "duration": duration,
            "fingerprint": fingerprint,
            "meta": "recordings releasegroups",
        }

        with httpx.Client(timeout=TIMEOUT_HTTP_REQUEST) as client:
            response = client.get(
                "https://api.acoustid.org/v2/lookup",
                params=params, headers=headers
            )

        if response.status_code != 200:
            return None

        data = response.json()
        results = data.get("results", [])
        if not results:
            return None

        # Collect all recordings from results with a good fingerprint score
        all_recordings = []
        for result in results:
            fp_score = result.get("score", 0)
            if fp_score < ACOUSTID_MIN_SCORE:
                continue
            for rec in result.get("recordings", []):
                if rec.get("title"):
                    all_recordings.append((fp_score, rec))

        if not all_recordings:
            best_score = results[0].get("score", 0) if results else 0
            print(f"AcoustID: no usable recordings (best fingerprint score {best_score:.2f})")
            return None

        # Pick the recording that best matches what we think we downloaded.
        # One fingerprint is often tied to several recordings that score alike,
        # in no useful order: the studio take, and bootlegs whose uploaders
        # reused its audio. Taking the first of equals called Grace's studio
        # "So Real" a 1995 Hamburg gig, and binned it as live. So ties go first
        # to a recording whose length fits the file (within the duration check's
        # own tolerance; a 483-second Glastonbury set is not a 403-second file),
        # then to the one released most widely other than live: the studio
        # Blitzkrieg Bop is on 95 release groups, the bootlegs on one or two.
        # Nearest length is no tie-break; takes a second apart are the same take.
        def _rank(entry):
            rec = entry[1]
            length = rec.get("duration")
            fits = not length or abs(length - duration) <= length * MB_DURATION_TOLERANCE
            spread = sum(
                1 for group in rec.get("releasegroups") or []
                if "Live" not in (group.get("secondarytypes") or [])
            )
            return (_score_recording(rec, expected_artist, expected_title), fits, spread)

        best_rec = max(all_recordings, key=_rank)
        fp_score, recording = best_rec
        match_score = _score_recording(recording, expected_artist, expected_title)

        # Require a meaningful positive signal. Score breakdown: artist match=+10,
        # exact title=+8, partial title=+5, release groups=+1. A score of 0-9 means
        # the title matched but the artist didn't; that's not enough to trust, since
        # "Killing in the Name" will match any cover version. Require at least artist
        # OR (title + release group), i.e. a minimum of 10 to accept.
        if match_score < 10:
            print(f"AcoustID: best recording match score {match_score} is too low, skipping")
            if contrary is not None:
                contrary.extend(
                    {
                        "fp_score": score,
                        "title": rec.get("title") or "",
                        "artists": [a.get("name") or "" for a in rec.get("artists") or []],
                        "recording_id": rec.get("id"),
                    }
                    for score, rec in sorted(all_recordings, key=lambda entry: -entry[0])
                    if score >= ACOUSTID_STRICT_SCORE
                )
            return None

        metadata = _extract_recording_metadata(recording, expected_artist=expected_artist)

        print(f"AcoustID match (fp {fp_score:.2f}, match {match_score}): {metadata['artist']} - {metadata['title']}")
        return metadata

    except Exception as e:
        print(f"AcoustID lookup failed: {e}")
        return None
