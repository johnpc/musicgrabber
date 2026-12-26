"""
MusicGrabber - MusicBrainz recordings

Finding the canonical recording for an artist and title (or an MBID, or an
ISRC): the retrying wrapper over mbclient's queue, recording search and
scoring, release-group fallback, and the tag guesses offered in the Queue's tag
editor.
"""

import math
import re
from pathlib import Path
from typing import Optional

import httpx

from core.constants import (
    TIMEOUT_HTTP_REQUEST, MIN_SONG_DURATION_SECS, TIMEOUT_MUSICBRAINZ_ARTIST,
    MB_RECORDING_SEARCH_LIMIT, MB_TEXT_SCORE_FLOOR, MB_RECORDING_SPREAD_WEIGHT,
    MB_ALT_TAKE_PENALTY, MB_TITLE_MISMATCH_PENALTY, MB_STUDIO_ALBUM_FILTER,
    MB_RELEASE_GROUP_FALLBACK_MAX_RELEASES,
)
from core.settings import get_setting_bool
from toolkit.matching import normalise_string
from metadata.mbclient import MB_HEADERS, mb_get
from metadata.acoustid import (
    _lookup_acoustid, _release_group_is_poor_album_context, _run_fpcalc, _score_release_group,
)


class MusicBrainzUnavailable(Exception):
    """Raised when MusicBrainz is unreachable after retries (timeout, connect
    error, or persistent 5xx/429). Distinct from "MB returned a valid empty
    result" so the API layer can show a sensible 'try again' message instead
    of pretending the artist or album simply doesn't exist."""


def _mb_get_with_retry(url: str, *, params: dict, headers: dict, timeout: float, attempts: int = 3) -> httpx.Response:
    """GET against MusicBrainz with retry on timeouts, connection errors and
    transient HTTP statuses (429/5xx). Returns the final httpx.Response on
    success, or raises MusicBrainzUnavailable if every attempt fails.

    Each attempt queues in mb_get like any other request, so a retry waits its
    turn, and after a 503 or 429 it waits out the pause the queue gives everyone.
    """
    retriable_statuses = {429, 500, 502, 503, 504}
    last_error: Optional[str] = None

    for attempt in range(1, attempts + 1):
        try:
            resp = mb_get(url, params=params, headers=headers, timeout=timeout)
            if resp.status_code in retriable_statuses:
                last_error = f"HTTP {resp.status_code}"
            else:
                return resp
        except (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        except Exception:
            # Anything weirder, let the caller decide -- do not swallow.
            raise

    raise MusicBrainzUnavailable(
        f"MusicBrainz unreachable after {attempts} attempts ({last_error or 'unknown error'})"
    )


def _extract_track_position(release: dict) -> tuple[int | None, int | None]:
    """Pull (track number, track total) out of a release's media block.

    MusicBrainz cannot quite decide what to call things. The search API returns
    the one matched track under `track` (singular); the lookup API returns the
    same thing under `tracks` (plural). We read both, because arguing with a web
    service about its own schema is a fight nobody wins.

    Falls back to `track-offset + 1` when the printed number is not a plain
    integer, which is how vinyl ends up as "A1" instead of "3".
    """
    for medium in release.get("media") or []:
        entries = medium.get("track") or medium.get("tracks") or []
        if not entries:
            continue
        track = entries[0] or {}
        number = track.get("number") or track.get("position")
        if not str(number or "").strip().isdigit():
            offset = medium.get("track-offset")
            number = offset + 1 if isinstance(offset, int) else None
        if not number:
            continue
        try:
            number = int(str(number).strip())
        except (TypeError, ValueError):
            continue
        total = medium.get("track-count")
        try:
            total = int(total) if total else None
        except (TypeError, ValueError):
            total = None
        return number, total
    return None, None


# Tags MusicBrainz's users vote for that are not genres: how somebody feels about a
# recording, where it was heard, or who made it. Recording search hands back
# every tag with a vote, and without a filter "seen live" becomes a genre.
_MB_NOT_GENRES = frozenset({
    "seen live", "favorite", "favorites", "favourite", "favourites", "love", "loved", "good",
    "awesome", "best", "great", "catchy", "cover", "covers", "live", "remix", "remixes", "single",
    "singles", "album", "albums", "english", "american", "british", "female vocalists",
    "male vocalists", "female vocalist", "male vocalist", "female", "male", "vocal", "vocals",
    "instrumental", "soundtrack", "ost", "music", "other", "unknown", "all", "n/a",
})
_MB_DECADE_RE = re.compile(r"^(?:\d{4}|\d{2}s|\d{4}s|\d{2}'s)$")
_MB_GENRE_LIMIT = 3


def genre_names(entity: dict | None, limit: int = _MB_GENRE_LIMIT) -> list[str]:
    """The genres on a MusicBrainz recording, most-voted first, at most *limit*.

    A lookup with `inc=genres` returns "genres", the curated list, and those are
    taken as they come. A search result carries only "tags": every word anybody
    ever voted for, so those are filtered (no "seen live", no decades, nobody's
    nationality) and must have a positive vote. Both are read here, so a
    recording that arrives either way is handled by the one rule. Names are
    returned lower-case, as MusicBrainz spells its genres.
    """
    entity = entity or {}
    curated = entity.get("genres") or []
    candidates, vetted = (curated, True) if curated else (entity.get("tags") or [], False)
    ranked = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").lower().split())
        try:
            votes = int(item.get("count") or 0)
        except (TypeError, ValueError):
            votes = 0
        if not name or len(name) > 40 or votes < 1:
            continue
        if not vetted and (name in _MB_NOT_GENRES or _MB_DECADE_RE.match(name)):
            continue
        ranked.append((-votes, name))
    names = []
    for _votes, name in sorted(ranked):
        if name not in names:
            names.append(name)
    return names[:limit]


# Markers that say "this is not the canonical studio take". A recording called
# "Karma Police (Live at Glastonbury)" is a fine recording; it is just not the one
# anybody means when they ask for Karma Police.
_MB_ALT_TAKE_RE = re.compile(
    r"\b(live|remix|mix|demo|instrumental|acoustic|karaoke|edit|reprise|"
    r"radio version|alternate|rehearsal|session)\b", re.I)


def _mb_search_recordings(query: str, headers: dict) -> list[dict]:
    """One recording search. Returns [] on any unhappiness, because a failed
    second opinion should not sink the whole lookup."""
    try:
        response = mb_get(
            "https://musicbrainz.org/ws/2/recording/",
            params={
                "query": query,
                "fmt": "json",
                "limit": MB_RECORDING_SEARCH_LIMIT,
                "inc": "releases release-groups artist-credits",
            },
            headers=headers,
            timeout=TIMEOUT_HTTP_REQUEST,
        )
        if response.status_code != 200:
            return []
        return response.json().get("recordings") or []
    except Exception:
        return []


def _mb_merge_recordings(*batches: list[dict]) -> list[dict]:
    """Merge recording batches by id, unioning their release lists.

    The same recording arrives from different queries carrying different releases,
    because each query only returns the releases that matched it. Keeping the
    first copy and binning the rest throws away the studio album, which is a
    remarkably effective way to never find the studio album.
    """
    by_id: dict[str, dict] = {}
    order: list[str] = []
    for batch in batches:
        for rec in batch:
            if int(rec.get("score", 0)) < MB_TEXT_SCORE_FLOOR:
                continue
            rid = rec.get("id")
            existing = by_id.get(rid)
            if existing is None:
                merged = dict(rec)
                merged["releases"] = list(rec.get("releases") or [])
                by_id[rid] = merged
                order.append(rid)
                continue
            known = {r.get("id") for r in existing["releases"]}
            for rel in rec.get("releases") or []:
                if rel.get("id") not in known:
                    existing["releases"].append(rel)
                    known.add(rel.get("id"))
    return [by_id[rid] for rid in order]


def _normalise_track_title(value: str) -> str:
    """Lowercase, strip punctuation and squash spaces, for comparing titles.

    Script-agnostic on purpose: an ASCII-only squash turned every Cyrillic or
    CJK title into "", which made two unrelated recordings compare as a match
    (both empty) and the right one compare as a mismatch.
    """
    return normalise_string(value or "")


def _score_recording_canonicity(rec: dict, expected_artist: str,
                                expected_title: str = "") -> float:
    """How likely is this the canonical studio recording of the song?

    The strongest signal turns out to be sheer release count. The studio take ends
    up on the album, the single, the greatest hits and 200 compilations, while a
    given live version appears on exactly one bootleg. Counting where a recording
    turned up is a decent proxy for "this is the one people actually mean".

    The title is the other half of it. MusicBrainz is scrupulous about naming the
    odd ones out, so "Smells Like Teen Spirit (Boombox Rehearsals)" tells us
    exactly what it is, provided we bother to read it.
    """
    releases = rec.get("releases") or []
    if not releases:
        return -9999.0

    best_release = max(_release_score_for(rel, expected_artist) for rel in releases)
    # Diminishing returns, so a recording on 200 compilations doesn't automatically
    # trounce one on 30.
    spread = math.log1p(len(releases)) * MB_RECORDING_SPREAD_WEIGHT

    penalty = 0.0
    rec_title = rec.get("title") or ""
    if _MB_ALT_TAKE_RE.search(rec_title):
        penalty += MB_ALT_TAKE_PENALTY
    # Qualifiers bolted onto what we asked for ("(Boombox Rehearsals)",
    # "(unplugged)") mark a variant rather than the thing itself. A title that is
    # different all the way through is a different matter entirely: that is how a
    # romanised query legitimately lands on 夜に駆ける, and punishing it would undo
    # the alias fallback we just went to the trouble of adding.
    if expected_title:
        want = _normalise_track_title(expected_title)
        got = _normalise_track_title(rec_title)
        if want and got != want and want in got:
            penalty += MB_TITLE_MISMATCH_PENALTY

    return best_release + spread - penalty


def _release_score_for(rel: dict, expected_artist: str) -> int:
    """Score a release using the existing release-group scorer.

    Release-group data is sometimes thin in search results, so we top it up from
    the release itself before handing it over.
    """
    rg = dict(rel.get("release-group") or {})
    if not rg.get("artist-credit"):
        rg["artist-credit"] = rel.get("artist-credit") or []
    if rel.get("date") and not rg.get("first-release-date"):
        rg["_date"] = rel["date"]
    return _score_release_group(rg, expected_artist)


def _mb_resolve_recording_via_release_group(
    artist: str,
    title: str,
    headers: dict,
) -> Optional[dict]:
    """Resolve a weak text-search result through an exact-title release group.

    MusicBrainz does not support browsing release groups by recording. What it
    *does* provide is a useful three-link chain for songs released as singles:
    exact release-group search -> releases in that group -> releases containing
    the recurring recording. The recording used on most editions of the single
    is a much better studio-take signal than a page full of one-off bootlegs.

    This is deliberately a fallback. It costs three more rate-limited requests,
    and songs without an eponymous single/EP simply keep the ordinary result.
    """
    try:
        group_response = _mb_get_with_retry(
            "https://musicbrainz.org/ws/2/release-group/",
            params={
                "query": f'artist:"{artist}" AND releasegroup:"{title}"',
                "fmt": "json",
                "limit": 10,
            },
            headers=headers,
            timeout=TIMEOUT_HTTP_REQUEST,
        )
        if group_response.status_code != 200:
            return None

        wanted_title = _normalise_track_title(title)
        groups = [
            group for group in (group_response.json().get("release-groups") or [])
            if int(group.get("score", 0)) >= MB_TEXT_SCORE_FLOOR
            and _normalise_track_title(group.get("title") or "") == wanted_title
        ]
        if not groups:
            return None

        # A same-name single is the strongest evidence, followed by an EP. An
        # album named after its title track remains a useful last resort.
        type_order = {"Single": 3, "EP": 2, "Album": 1}
        group = max(groups, key=lambda item: (
            type_order.get(item.get("primary-type") or "", 0),
            int(item.get("score", 0)),
        ))

        group_releases_response = _mb_get_with_retry(
            "https://musicbrainz.org/ws/2/release/",
            params={
                "release-group": group.get("id"),
                "status": "official",
                "fmt": "json",
                "limit": 100,
                "inc": "recordings release-groups artist-credits",
            },
            headers=headers,
            timeout=TIMEOUT_HTTP_REQUEST,
        )
        if group_releases_response.status_code != 200:
            return None

        # Count distinct releases, rather than raw track appearances: a boxed
        # set with the same song on two discs should not get two votes.
        candidates: dict[str, dict] = {}
        for release in group_releases_response.json().get("releases") or []:
            release_id = release.get("id")
            seen_on_release: set[str] = set()
            for medium in release.get("media") or []:
                for track in medium.get("tracks") or []:
                    recording = track.get("recording") or {}
                    recording_id = recording.get("id")
                    if (
                        not recording_id
                        or recording_id in seen_on_release
                        or _normalise_track_title(recording.get("title") or track.get("title") or "")
                           != wanted_title
                    ):
                        continue
                    seen_on_release.add(recording_id)
                    entry = candidates.setdefault(recording_id, {
                        "recording": dict(recording),
                        "release_ids": set(),
                    })
                    if release_id:
                        entry["release_ids"].add(release_id)

        if not candidates:
            return None

        chosen = max(
            candidates.values(),
            key=lambda item: (
                len(item["release_ids"]),
                bool(item["recording"].get("length")),
                item["recording"].get("id") or "",
            ),
        )["recording"]

        # The release-group leg identifies the take, but its releases are all
        # singles/EPs. One stable browse by recording restores album context.
        recording_releases_response = _mb_get_with_retry(
            "https://musicbrainz.org/ws/2/release/",
            params={
                "recording": chosen.get("id"),
                "type": "album",
                "status": "official",
                "fmt": "json",
                "limit": 100,
                "inc": "release-groups artist-credits recordings",
            },
            headers=headers,
            timeout=TIMEOUT_HTTP_REQUEST,
        )
        if recording_releases_response.status_code == 200:
            releases = recording_releases_response.json().get("releases") or []
            if releases:
                # A release browse returns complete tracklists, whereas recording
                # search returns only the matched track. Trim it to the same shape
                # so _extract_track_position does not mistake album track 1 for
                # the song we actually resolved.
                matching_releases = []
                for release in releases:
                    matching_media = []
                    for medium in release.get("media") or []:
                        tracks = [
                            track for track in (medium.get("tracks") or [])
                            if (track.get("recording") or {}).get("id") == chosen.get("id")
                        ]
                        if not tracks:
                            continue
                        matched_medium = dict(medium)
                        matched_medium["tracks"] = tracks
                        matching_media.append(matched_medium)
                    if matching_media:
                        matched_release = dict(release)
                        matched_release["media"] = matching_media
                        matching_releases.append(matched_release)
                if matching_releases:
                    chosen["releases"] = matching_releases

        return chosen if chosen.get("releases") else None
    except Exception:
        # A costly second opinion must never turn otherwise usable metadata into
        # a failed lookup when MusicBrainz has a transient wobble.
        return None


def _mb_find_best_recording(artist: str, title: str, headers: dict) -> Optional[dict]:
    """Search MusicBrainz for the recording that best represents artist/title.

    Two searches: the plain one, plus a studio-album-filtered second opinion. Their
    recordings are merged, the most canonical-looking recording is chosen (by
    _score_recording_canonicity, not raw text relevance), and only then do we hand
    it back for a release to be picked from it. If both come back empty we try once
    more against aliases, which is the only way romanised non-English titles ever
    match.

    Shared by lookup_musicbrainz (ordinary downloads) and the "Guess Again" tag
    editor, so a rehearsal bootleg getting mistaken for the studio single only
    ever needs fixing in one place.
    """
    base = f'artist:"{artist}" AND recording:"{title}"'

    plain = _mb_search_recordings(base, headers)
    studio = _mb_search_recordings(base + MB_STUDIO_ALBUM_FILTER, headers)
    recordings = _mb_merge_recordings(plain, studio)

    if not recordings:
        # Nothing matched a recording title. Aliases carry transliterations, so
        # "Yoru ni Kakeru" can still find 夜に駆ける. Only worth a request when
        # we have nothing at all, since alias matching is looser.
        alias_query = f'artist:"{artist}" AND (recording:"{title}" OR alias:"{title}")'
        alias_hits = _mb_search_recordings(alias_query, headers)
        recordings = _mb_merge_recordings(alias_hits)
        plain = plain or alias_hits

    if not recordings:
        # Distinguish "MusicBrainz has never heard of this" from "it has, but
        # only at a confidence we refuse to act on". The second one is worth
        # saying out loud, since it means we kept the source metadata on purpose.
        if plain:
            best = max(int(r.get("score", 0)) for r in plain)
            print(f"MusicBrainz text search score too low ({best}) for "
                  f"{artist} - {title}, skipping")
        return None

    recording = max(recordings,
                    key=lambda rec: _score_recording_canonicity(rec, artist, title))

    # A popular studio take normally appears on many releases. When the best
    # search hit has only a few, recording search has probably handed us one
    # live bootleg from a catalogue full of them. Resolve the exact-title
    # release group only in that weak-evidence case; the ordinary two-request
    # path stays quick for well-behaved catalogues.
    if len(recording.get("releases") or []) <= MB_RELEASE_GROUP_FALLBACK_MAX_RELEASES:
        group_recording = _mb_resolve_recording_via_release_group(
            artist, title, headers,
        )
        if group_recording:
            recording = group_recording

    return recording


def lookup_musicbrainz(artist: str, title: str) -> Optional[dict]:
    """Look up track metadata from MusicBrainz.

    Delegates recording selection to _mb_find_best_recording, then picks the
    best-scoring release from whichever recording it settles on.
    """
    if not get_setting_bool("enable_musicbrainz", True):
        return None

    try:
        headers = MB_HEADERS
        recording = _mb_find_best_recording(artist, title, headers)
        if not recording:
            return None

        # Extract metadata
        lead = lead_credit(recording.get("artist-credit"))
        metadata = {
            "title": recording.get("title"),
            "artist": lead,
            "lead_artist": lead,
            "recording_id": recording.get("id"),
            "metadata_source": "musicbrainz_text",
        }
        genres = genre_names(recording)
        if genres:
            metadata["genres"] = genres

        # length is in milliseconds; convert to seconds for the duration check
        length_ms = recording.get("length")
        if length_ms:
            metadata["expected_duration_secs"] = length_ms / 1000.0

        # Get release information for album, date, and track position.
        # Score releases to avoid landing on 'Promo Only Radio Vol. 47' type junk.
        if recording.get("releases"):
            release = max(recording["releases"],
                          key=lambda rel: _release_score_for(rel, artist))
            metadata["release_mbid"] = release.get("id")
            metadata["release_group_mbid"] = (release.get("release-group") or {}).get("id")
            metadata["album"] = release.get("title")
            metadata["date"] = release.get("date")

            # Extract year from date
            if metadata.get("date"):
                year_match = re.match(r'(\d{4})', metadata["date"])
                if year_match:
                    metadata["year"] = year_match.group(1)

            # Track position within the release. The search API nests the matched
            # track under `track` (singular), not `tracks`, which is why singles
            # spent a long while arriving with no track number at all.
            track_num, track_total = _extract_track_position(release)
            if track_num:
                metadata["track_number"] = track_num
                metadata["track_total"] = track_total

        return metadata

    except Exception:
        # If MusicBrainz lookup fails, just continue without it
        return None


def lead_credit(credits) -> str | None:
    """The first artist a MusicBrainz credit names, which is the lead.

    MusicBrainz lists a credit's artists one by one, so "Kendrick Lamar & Lefty
    GunPlay" is two entries and "Simon & Garfunkel" is one, with no guessing
    about what an "&" means.
    """
    for credit in credits or []:
        if isinstance(credit, dict):
            return (credit.get("name") or (credit.get("artist") or {}).get("name") or "").strip() or None
    return None


def credit_name(credits) -> str:
    """A MusicBrainz credit as one name: "Kendrick Lamar & Lefty GunPlay".

    Joined with "", not " ": each entry's joinphrase brings its own separator.
    """
    return "".join(
        (c.get("name") or (c.get("artist") or {}).get("name") or "") + (c.get("joinphrase") or "")
        for c in credits or [] if isinstance(c, dict)
    ).strip()


def _build_musicbrainz_guess_for_release(
    recording: dict,
    release: dict | None,
    artist: str,
    title: str,
    headers: dict,
) -> dict:
    # Join with "" not " ": each credit's joinphrase already brings its own
    # separator (" & ", " feat. "), so adding ours gives "Underworld &  Iggy Pop".
    credited_artist = "".join(
        (ac.get("name") or ac.get("artist", {}).get("name", "")) + (ac.get("joinphrase") or "")
        for ac in (recording.get("artist-credit") or [])
        if isinstance(ac, dict)
    ).strip() or artist

    metadata = {
        "artist": credited_artist,
        "title": recording.get("title") or title,
        "album": "",
        "album_artist": credited_artist,
        "year": "",
        "track_number": None,
        "track_total": None,
        "release_mbid": None,
        "recording_mbid": recording.get("id"),
        "metadata_source": "musicbrainz_text",
    }

    if not release:
        return metadata

    release_id = release.get("id")
    metadata["release_mbid"] = release_id
    metadata["release_group_mbid"] = (release.get("release-group") or {}).get("id")
    metadata["album"] = release.get("title") or ""
    release_artist = "".join(
        (ac.get("name") or ac.get("artist", {}).get("name", "")) + (ac.get("joinphrase") or "")
        for ac in (release.get("artist-credit") or [])
        if isinstance(ac, dict)
    ).strip()
    if release_artist:
        metadata["album_artist"] = release_artist

    release_date = release.get("date") or ""
    year_match = re.match(r"(\d{4})", release_date)
    if year_match:
        metadata["year"] = year_match.group(1)

    if not release_id:
        return metadata

    release_resp = mb_get(
        f"https://musicbrainz.org/ws/2/release/{release_id}",
        params={"inc": "recordings artists", "fmt": "json"},
        headers=headers,
        timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
    )
    if release_resp.status_code != 200:
        return metadata

    release_data = release_resp.json()
    release_artist_credit = release_data.get("artist-credit") or []
    release_artist_name = "".join(
        (ac.get("name") or ac.get("artist", {}).get("name", "")) + (ac.get("joinphrase") or "")
        for ac in release_artist_credit
        if isinstance(ac, dict)
    ).strip()
    if release_artist_name:
        metadata["album_artist"] = release_artist_name
    if not metadata["album"]:
        metadata["album"] = release_data.get("title") or ""
    if not metadata["year"]:
        release_year_match = re.match(r"(\d{4})", release_data.get("date") or "")
        if release_year_match:
            metadata["year"] = release_year_match.group(1)

    recording_id = recording.get("id")
    fallback_track = None
    for medium in release_data.get("media") or []:
        track_total = medium.get("track-count")
        for track in medium.get("tracks") or []:
            track_recording = track.get("recording") or {}
            track_title = track_recording.get("title") or track.get("title") or ""
            matches_recording = recording_id and track_recording.get("id") == recording_id
            matches_title = (
                not fallback_track
                and track_title
                and track_title.strip().lower() == (metadata["title"] or "").strip().lower()
            )
            if matches_recording or matches_title:
                fallback_track = {
                    "track_number": track.get("position") or track.get("number"),
                    "track_total": track_total,
                }
                if matches_recording:
                    break
        if fallback_track and fallback_track.get("track_number"):
            break

    if fallback_track:
        try:
            metadata["track_number"] = int(fallback_track.get("track_number")) if fallback_track.get("track_number") else None
        except (TypeError, ValueError):
            metadata["track_number"] = None
        try:
            metadata["track_total"] = int(fallback_track.get("track_total")) if fallback_track.get("track_total") else None
        except (TypeError, ValueError):
            metadata["track_total"] = None

    return metadata


def guess_musicbrainz_tag_candidates(artist: str, title: str, file_path: Path = None) -> list[dict]:
    """Return ordered MusicBrainz tag candidates for a track.

    Tier 1, when the actual file is available: fingerprint it and ask AcoustID
    what it really is, then list that recording's releases as candidates. This
    is grounded in what the audio actually sounds like, so it cannot be fooled
    by a text search matching a rehearsal tape whose title happens to contain
    the words we searched for.

    Tier 2: the same canonicity-scored recording search lookup_musicbrainz uses
    for ordinary downloads, widening the net (or providing the only net, if
    fingerprinting found nothing to work with).
    """
    if not get_setting_bool("enable_musicbrainz", True):
        return []

    artist = (artist or "").strip()
    title = (title or "").strip()
    if not artist or not title:
        return []

    headers = MB_HEADERS
    candidates: list[dict] = []
    seen_release_ids: set[str] = set()
    seen_album_keys: set[tuple[str, str]] = set()

    def _add_release_candidates(recording: dict, releases: list[dict], source: str) -> None:
        sorted_releases = sorted(releases, key=lambda rel: _release_score_for(rel, artist), reverse=True)
        for release in sorted_releases:
            release_id = release.get("id")
            album_key = ((release.get("title") or "").strip().lower(), (release.get("date") or "")[:4])
            if release_id and release_id in seen_release_ids:
                continue
            if album_key in seen_album_keys:
                continue
            if release_id:
                seen_release_ids.add(release_id)
            seen_album_keys.add(album_key)
            candidate = _build_musicbrainz_guess_for_release(recording, release, artist, title, headers)
            candidate["metadata_source"] = source
            candidates.append(candidate)

    try:
        if file_path and file_path.exists():
            fp_result = _run_fpcalc(file_path)
            if fp_result:
                duration, fingerprint = fp_result
                if duration >= MIN_SONG_DURATION_SECS:
                    acoustid_meta = _lookup_acoustid(duration, fingerprint, artist, title)
                    recording_id = acoustid_meta.get("recording_id") if acoustid_meta else None
                    if recording_id:
                        data = _mb_fetch_recording_with_releases(recording_id, headers)
                        if data and data.get("releases"):
                            _add_release_candidates(data, data["releases"], "acoustid_fingerprint")
    except Exception as e:
        print(f"AcoustID candidate tier failed for '{artist} - {title}': {e}")

    try:
        recording = _mb_find_best_recording(artist, title, headers)
        if recording:
            releases = recording.get("releases") or []
            if releases:
                _add_release_candidates(recording, releases, "musicbrainz_text")
            elif not candidates:
                candidates.append(_build_musicbrainz_guess_for_release(recording, None, artist, title, headers))
    except Exception as e:
        print(f"MusicBrainz tag guess failed for '{artist} - {title}': {e}")

    return candidates


def guess_musicbrainz_tags(artist: str, title: str, offset: int = 0, file_path: Path = None) -> Optional[dict]:
    """Return one MusicBrainz tag guess for a track, by ordered candidate index."""
    candidates = guess_musicbrainz_tag_candidates(artist, title, file_path=file_path)
    if not candidates:
        return None
    if offset < 0 or offset >= len(candidates):
        return None
    guess = dict(candidates[offset])
    guess["candidate_index"] = offset
    guess["candidate_count"] = len(candidates)
    return guess


def _mb_fetch_recording_with_releases(recording_id: str, headers: dict) -> Optional[dict]:
    """Fetch a recording by MBID with its releases/release-groups/media attached.

    `media` is what makes a release carry its track listing; without it
    MusicBrainz cheerfully returns releases with no media block at all, and any
    track-number hunt over them finds precisely nothing.
    """
    try:
        url = f"https://musicbrainz.org/ws/2/recording/{recording_id}"
        params = {"inc": "releases release-groups artist-credits media genres", "fmt": "json"}
        response = mb_get(url, params=params, headers=headers, timeout=TIMEOUT_HTTP_REQUEST)
        if response.status_code != 200:
            return None
        return response.json()
    except Exception:
        return None


def _lookup_musicbrainz_by_id(recording_id: str, expected_artist: str = "") -> Optional[dict]:
    """Fetch release date from MusicBrainz using a recording MBID.

    AcoustID gives us the recording ID but not the release date,
    so we pop over to MusicBrainz to fill in that gap.
    """
    try:
        headers = MB_HEADERS

        data = _mb_fetch_recording_with_releases(recording_id, headers)
        if not data:
            return None

        releases = data.get("releases", [])
        if not releases:
            return None

        # Pick the best release rather than blindly taking the first.
        # Wraps the release in a fake release-group dict so _score_release_group can do its job.
        def _release_score(rel: dict) -> int:
            rg = rel.get("release-group") or {}
            # Fold release-level artist credit into the rg dict for scoring
            rg_for_score = dict(rg)
            if not rg_for_score.get("artist-credit"):
                rg_for_score["artist-credit"] = rel.get("artist-credit") or []
            # Stash release date so the scorer can prefer earlier pressings
            if rel.get("date") and not rg_for_score.get("first-release-date"):
                rg_for_score["_date"] = rel["date"]
            return _score_release_group(rg_for_score, expected_artist)

        release = max(releases, key=_release_score)
        result = {}

        # A recording that MusicBrainz only knows from a compilation gives us a
        # correct artist and title and a thoroughly misleading album. Take the
        # former and leave the latter: no album name, no track position, no
        # release id for cover art. Blank beats confidently wrong, because a blank
        # album tag is obviously missing whereas a wrong one gets believed.
        rg_for_context = dict(release.get("release-group") or {})
        if not rg_for_context.get("artist-credit"):
            rg_for_context["artist-credit"] = release.get("artist-credit") or []
        if _release_group_is_poor_album_context(rg_for_context):
            print(
                f"MB: ignoring album context from {release.get('title')!r} "
                f"(secondary types {rg_for_context.get('secondary-types')}); "
                "keeping artist/title only"
            )
        else:
            result["release_mbid"] = release.get("id")
            result["release_group_mbid"] = rg_for_context.get("id")
            # The album's own artist, not the track's: GNX is Kendrick Lamar's,
            # guest on "tv off" or not, and a music server files it as one album
            # only if every track agrees (GitLab #132).
            album_artist = credit_name(rg_for_context.get("artist-credit"))
            if album_artist:
                result["album_artist"] = album_artist

            date_str = release.get("date", "")
            if date_str:
                year_match = re.match(r'(\d{4})', date_str)
                if year_match:
                    result["year"] = year_match.group(1)

            if release.get("title"):
                result["album"] = release["title"]

            # Track position within the release
            track_num, track_total = _extract_track_position(release)
            if track_num:
                result["track_number"] = track_num
                result["track_total"] = track_total

        # Recording-level length (ms) is on the top-level recording object
        length_ms = data.get("length")
        if length_ms:
            result["expected_duration_secs"] = length_ms / 1000.0

        # Genres belong to the recording, so they are wanted even when the
        # release was too much of a compilation to trust for an album.
        genres = genre_names(data)
        if genres:
            result["genres"] = genres

        return result if result else None

    except Exception:
        return None


def lookup_musicbrainz_by_isrc(isrc: str, expected_artist: str = "", expected_title: str = "") -> Optional[dict]:
    """Look up a recording by ISRC.

    Tidal hands us a real ISRC at search time, so we can ask MusicBrainz the
    exact question instead of guessing by title and crossing our fingers.
    The ISRC endpoint returns the recording; we then reuse the by-ID release
    scoring to land on a sensible album/year/track number.

    An ISRC is not always a one-recording answer: MusicBrainz has plenty of
    cases where the same ISRC is attached to both the studio take and one of
    its umpteen bootleg live versions (data-entry error upstream, not ours to
    fix). Taking whichever the API lists first previously meant "Creep" could
    come back tagged as a 1998 Tibetan Freedom Concert bootleg. Score every
    candidate the same way the title-search path already does, and take the
    best one.
    """
    if not get_setting_bool("enable_musicbrainz", True):
        return None
    if not isrc:
        return None
    try:
        headers = MB_HEADERS
        url = f"https://musicbrainz.org/ws/2/isrc/{isrc}"
        params = {"inc": "artist-credits releases release-groups", "fmt": "json"}
        response = mb_get(url, params=params, headers=headers, timeout=TIMEOUT_HTTP_REQUEST)
        if response.status_code != 200:
            return None
        data = response.json()
        recordings = data.get("recordings") or []
        if not recordings:
            return None

        recording = max(
            recordings,
            key=lambda rec: _score_recording_canonicity(rec, expected_artist, expected_title),
        )
        recording_id = recording.get("id")
        artist_credit = recording.get("artist-credit") or []
        artist_name = "".join(
            (ac.get("name") or ac.get("artist", {}).get("name", "")) + (ac.get("joinphrase") or "")
            for ac in artist_credit
            if isinstance(ac, dict)
        ).strip() or expected_artist or None

        metadata = {
            "title": recording.get("title"),
            "artist": artist_name,
            "lead_artist": lead_credit(artist_credit),
            "recording_id": recording_id,
            "metadata_source": "musicbrainz_isrc",
        }
        length_ms = recording.get("length")
        if length_ms:
            metadata["expected_duration_secs"] = length_ms / 1000.0

        # Re-use the by-ID lookup so we get the same release-scoring as everyone else
        if recording_id:
            extra = _lookup_musicbrainz_by_id(recording_id, expected_artist=artist_name or expected_artist)
            if extra:
                for k, v in extra.items():
                    if v and not metadata.get(k):
                        metadata[k] = v
        return metadata

    except Exception as e:
        print(f"MusicBrainz ISRC lookup failed for {isrc}: {e}")
        return None


def recording_with_releases(recording_mbid: str = "", isrc: str = "", artist: str = "",
                            title: str = "") -> Optional[dict]:
    """A recording with every release it appears on, for Retag's "which album is this single from".

    Found by the recording ID a file carries, then its ISRC (the most canonical
    of the recordings sharing it, as lookup_musicbrainz_by_isrc chooses), then
    artist and title. None when MusicBrainz is switched off, cannot be reached,
    or has never heard of it.
    """
    if not get_setting_bool("enable_musicbrainz", True):
        return None
    headers = MB_HEADERS
    # Both come out of file tags and go into a URL path, so they must look the part.
    if not re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", recording_mbid or ""):
        recording_mbid = ""
    isrc = (isrc or "").replace("-", "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{12}", isrc):
        isrc = ""
    if not recording_mbid and isrc:
        try:
            response = mb_get(f"https://musicbrainz.org/ws/2/isrc/{isrc}",
                              params={"inc": "artist-credits", "fmt": "json"}, headers=headers,
                              timeout=TIMEOUT_HTTP_REQUEST)
            recordings = (response.json().get("recordings") or []) if response.status_code == 200 else []
        except Exception as e:
            print(f"MusicBrainz ISRC lookup for retag failed for {isrc}: {e}")
            recordings = []
        if recordings:
            recording_mbid = max(recordings, key=lambda rec: _score_recording_canonicity(rec, artist, title)).get("id") or ""
    if not recording_mbid and artist and title:
        try:
            recording_mbid = (_mb_find_best_recording(artist, title, headers) or {}).get("id") or ""
        except Exception as e:
            print(f"MusicBrainz recording search for retag failed for '{artist} - {title}': {e}")
    if not recording_mbid:
        return None
    recording = _mb_fetch_recording_with_releases(recording_mbid, headers)
    if not recording or len(recording.get("releases") or []) < 25:
        return recording

    # A recording lookup returns at most 25 linked releases, by ID. Browse by
    # recording so the original album is available even for popular recordings.
    releases = []
    try:
        while True:
            response = _mb_get_with_retry(
                "https://musicbrainz.org/ws/2/release/",
                params={"recording": recording_mbid, "inc": "media artist-credits release-groups",
                        "fmt": "json", "limit": 100, "offset": len(releases)},
                headers=headers, timeout=TIMEOUT_HTTP_REQUEST,
            )
            if response.status_code != 200:
                return None
            page = response.json()
            batch = page.get("releases") or []
            releases.extend(batch)
            if not batch or len(releases) >= page["release-count"]:
                break
    except (MusicBrainzUnavailable, ValueError, KeyError) as exc:
        print(f"MusicBrainz release browse for retag failed for {recording_mbid}: {exc}")
        return None
    return {**recording, "releases": releases}


def fetch_mb_expected_duration(artist: str, title: str) -> Optional[float]:
    """Quick MusicBrainz lookup to get the canonical duration for a track.

    Used at search time to score results by how close their duration is to
    what MusicBrainz considers the real thing. Returns seconds as a float,
    or None if MB is disabled, the track is unknown, or the lookup fails.
    No file required  -  text search only.
    """
    result = lookup_musicbrainz(artist, title)
    return result.get("expected_duration_secs") if result else None
