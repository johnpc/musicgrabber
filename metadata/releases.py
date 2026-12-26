"""
MusicGrabber - MusicBrainz releases

Albums as MusicBrainz sees them: choosing the representative release of a
release group, its tracklist and identity, release URLs, release-group search,
and matching an album name found elsewhere to MusicBrainz.
"""

import re

from core.constants import TIMEOUT_MUSICBRAINZ_ARTIST
from core.settings import get_setting_bool
from metadata.mbclient import MB_HEADERS
from metadata.musicbrainz import MusicBrainzUnavailable, _mb_get_with_retry
from toolkit.matching import similarity, clean_title, clean_artist, fold_script, is_junk_artist


def resolve_album_release(release_group_mbid: str) -> str | None:
    """Resolve a release-group MBID to one representative release MBID.

    `fetch_artist_albums` now lists release-groups without a specific pressing
    attached (see its docstring for why); this is where that gets decided,
    on demand, for the one album a user actually opened. Reuses
    `_resolve_representative_release`'s picking logic rather than reinventing it.
    """
    headers = MB_HEADERS
    return _resolve_representative_release(release_group_mbid, headers)


def fetch_album_release(release_mbid: str) -> dict:
    """Fetch a release from MusicBrainz as {"year": "1973", "tracks": [...]}.

    Same single HTTP call as `fetch_album_tracks`, which is the point: the
    release date is sitting right there in the response we already ask for, so
    there is no excuse for a second round trip just to learn what year it is.
    `year` is the date of *this* pressing, so a 2015 remaster says 2015, and is
    "" when MusicBrainz is coy about it.

    Raises MusicBrainzUnavailable when MB is unreachable after retries.
    """
    headers = MB_HEADERS
    params = {"inc": "recordings+isrcs+artist-credits+release-groups", "fmt": "json"}
    empty = {"year": "", "tracks": [], "release_group_mbid": None, "first_release_year": ""}
    response = _mb_get_with_retry(
        f"https://musicbrainz.org/ws/2/release/{release_mbid}",
        params=params, headers=headers, timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
    )
    if response.status_code != 200:
        print(f"MusicBrainz tracklist fetch failed for {release_mbid}: HTTP {response.status_code}")
        return empty
    try:
        data = response.json()
    except Exception as e:
        print(f"MusicBrainz tracklist parse error for {release_mbid}: {e}")
        return empty
    return _album_release_from_response(data)


def _album_release_from_response(data: dict) -> dict:
    """Read a release's tracks from either a lookup or a release-group browse."""
    # MB dates come as "1973", "1973-05" or "1973-05-25"; we only ever want the front.
    year_match = re.match(r"(\d{4})", data.get("date") or "")
    year = year_match.group(1) if year_match else ""
    # The release group is the album itself, every pressing of it included, so
    # it is what tells "Weezer (1994)" from "Weezer (2001)" when the names agree.
    group = data.get("release-group") or {}
    group_year_match = re.match(r"(\d{4})", group.get("first-release-date") or "")
    release_credit = data.get("artist-credit") or []
    tracks: list[dict] = []
    media = data.get("media", [])
    for disc_index, medium in enumerate(media, 1):
        for track in medium.get("tracks", []):
            recording = track.get("recording") or {}
            title = recording.get("title") or track.get("title", "")
            position = str(track.get("position") or track.get("number") or "")
            # Track-level credit first: it is the one specific to this pressing,
            # and it is what differs on a compilation. Recording, then release,
            # pick up the slack.
            credits = (
                track.get("artist-credit")
                or recording.get("artist-credit")
                or release_credit
                or []
            )
            artist = "".join(
                (ac.get("name") or ac.get("artist", {}).get("name", ""))
                + (ac.get("joinphrase") or "")
                for ac in credits
                if isinstance(ac, dict)
            ).strip()
            # MusicBrainz hands back a list of ISRCs per recording; take the first
            # populated one. Most studio recordings have exactly one.
            isrc = next((code.strip() for code in (recording.get("isrcs") or []) if (code or "").strip()), None)
            # This pressing's length first, then the recording's.
            length_ms = track.get("length") or recording.get("length")
            if title:
                tracks.append({
                    "position": position,
                    "title": title,
                    "artist": artist,
                    "isrc": isrc,
                    "recording_mbid": recording.get("id") or None,
                    "disc_number": medium.get("position") or disc_index,
                    "disc_total": len(media),
                    "track_total": len(medium.get("tracks", [])),
                    "seconds": round(length_ms / 1000) if length_ms else None,
                    "video": bool(recording.get("video")),
                })
    return {
        "year": year,
        "tracks": tracks,
        # This pressing's own title, which is not always the album's: the
        # group may be named in another language.
        "title": data.get("title") or "",
        "release_group_mbid": group.get("id") or None,
        "first_release_year": group_year_match.group(1) if group_year_match else "",
    }


_RELEASE_GROUP_CACHE: dict[str, str] = {}


def release_group_of(release_mbid: str) -> str | None:
    """The release group MBID a release belongs to, or None when MusicBrainz cannot say.

    Answers are cached for the life of the process (a release never changes
    group); failures are not, so a MusicBrainz wobble is not remembered as
    "this release has no album".
    """
    release_mbid = (release_mbid or "").strip()
    if not release_mbid:
        return None
    if release_mbid in _RELEASE_GROUP_CACHE:
        return _RELEASE_GROUP_CACHE[release_mbid]
    headers = MB_HEADERS
    try:
        response = _mb_get_with_retry(
            f"https://musicbrainz.org/ws/2/release/{release_mbid}",
            params={"inc": "release-groups", "fmt": "json"},
            headers=headers, timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
        )
        group_id = ((response.json() or {}).get("release-group") or {}).get("id") if response.status_code == 200 else None
    except Exception as exc:
        print(f"MusicBrainz release-group lookup failed for {release_mbid}: {exc}")
        return None
    if group_id:
        _RELEASE_GROUP_CACHE[release_mbid] = group_id
    return group_id or None


def fetch_album_tracks(release_mbid: str) -> list[dict]:
    """Fetch the tracklist for a specific release from MusicBrainz.

    Returns [{position, title, artist, isrc, recording_mbid}, ...] in track order.
    Position is a string (e.g. "1", "A1") as MusicBrainz provides it.
    The ISRC pins the exact studio recording so the album download path can grab
    that specific cut rather than a live take; recording_mbid is for the
    post-download fingerprint check. Both are None when MusicBrainz has nothing.

    `artist` is the performer credited on that track, which on a normal album is
    just the album artist repeated, and on a compilation is the entire point.
    Without it every track on a soundtrack goes looking for "Various Artists -
    Whatever", which is not a recording anyone has ever released, and album
    mode's strict artist gate then rejects the real one when it turns up.
    Empty when MusicBrainz declines to say; callers fall back to the release
    credit.

    Raises MusicBrainzUnavailable when MB is unreachable after retries.
    """
    return fetch_album_release(release_mbid)["tracks"]


# ---------------------------------------------------------------------------
# MusicBrainz release URLs
#
# The cheapest possible album input: the URL already contains the MBID, so there
# is no scraping, no fuzzy matching and no guessing which "Greatest Hits" was
# meant. Paste a link, get that exact release.
# ---------------------------------------------------------------------------

_MB_URL_RE = re.compile(
    r"""^https?://
        (?:beta\.)?
        (?:musicbrainz\.org|mbrainz\.org)
        /(release-group|release)
        /([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})
    """,
    re.IGNORECASE | re.VERBOSE,
)


def parse_musicbrainz_release_url(url: str) -> tuple[str, str] | None:
    """Return ("release"|"release-group", mbid) for a MusicBrainz album URL.

    None for anything else, including recording and artist URLs, which are not
    albums however much they might wish to be.
    """
    match = _MB_URL_RE.match((url or "").strip())
    if not match:
        return None
    return match.group(1).lower(), match.group(2).lower()


# Pressings whose discs carry the album more than once: a Blu-ray with Atmos,
# 5.1 and stereo mixes of every song, a DVD of the same, a hybrid SACD listing
# its CD and SACD layers as two discs. Counted as tracks, that is the album two
# or three times over, and "most tracks wins" crowned a 33-track Atmos Blu-ray
# as Jeff Buckley's Grace. Matched as words in MusicBrainz's medium format.
_VIDEO_OR_SURROUND_FORMATS = ("blu-ray", "dvd", "vhs", "laserdisc", "vcd", "sacd layer", "multichannel")


def video_or_surround_medium(medium: dict) -> bool:
    return any(word in (medium.get("format") or "").lower() for word in _VIDEO_OR_SURROUND_FORMATS)


def _video_or_surround(release: dict) -> bool:
    return any(video_or_surround_medium(medium) for medium in release.get("media") or [])


def _sortable_date(release: dict) -> str:
    """A release's date, padded so it sorts properly against the others.

    A bare "1998" sorts before "1998-10-12" as a string, which would hand the
    prize to the vaguest entry in the group. Imprecise dates go to the end of
    their year, and no date at all to the very end.
    """
    date = (release.get("date") or "").strip()
    if len(date) == 4:
        return date + "-12-31"
    if len(date) == 7:
        return date + "-31"
    return date or "9999-12-31"


def original_release_of_group(release_group_mbid: str) -> str | None:
    """The album as it first came out: the group's earliest official release,
    video and surround pressings aside. None if MusicBrainz will not say.

    Not what an album download picks (the biggest pressing, so a 3CD anniversary
    set beats the 12-track original), but what an Atmos mix is nearly always of:
    R.E.M.'s Automatic for the People has a 45-track box and a 12-track Atmos.
    """
    headers = MB_HEADERS
    candidates = [
        r for r in _browse_group_releases(release_group_mbid, headers)
        if r.get("id") and (r.get("status") or "").lower() == "official" and not _video_or_surround(r)
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda r: (_sortable_date(r), len(r.get("media") or []))).get("id")


def _pick_release_from_group(releases: list[dict]) -> dict | None:
    """Choose one release to represent a release group.

    A popular album can have two dozen pressings. Prefer an official release with
    the largest complete tracklist/media set, then the earliest pressing. This
    keeps a two-disc compilation from collapsing into an early one-disc fragment.
    Country is deliberately ignored; picking a favourite nation is a good way to
    start an argument and a bad way to choose a tracklist. Video and surround
    pressings only count when the group has nothing else, such as a concert film.
    """
    def _track_count(release: dict) -> int:
        explicit = release.get("track-count") or release.get("track_count")
        try:
            explicit_count = int(explicit or 0)
        except (TypeError, ValueError):
            explicit_count = 0
        media_count = 0
        for medium in release.get("media") or []:
            try:
                media_count += int(
                    medium.get("track-count")
                    or medium.get("track_count")
                    or len(medium.get("tracks") or [])
                    or 0
                )
            except (TypeError, ValueError):
                continue
        return max(explicit_count, media_count)

    def _score(release: dict) -> tuple:
        official = (release.get("status") or "").lower() == "official"
        media_count = len(release.get("media") or [])
        return (0 if official else 1, -_track_count(release), -media_count, _sortable_date(release))

    candidates = [r for r in releases if r.get("id")]
    candidates = [r for r in candidates if not _video_or_surround(r)] or candidates
    return min(candidates, key=_score) if candidates else None


def _release_track_count(release: dict) -> int:
    """Total tracks across every medium in a full MusicBrainz release."""
    total = 0
    for medium in release.get("media") or []:
        try:
            total += int(
                medium.get("track-count")
                or medium.get("track_count")
                or len(medium.get("tracks") or [])
                or 0
            )
        except (TypeError, ValueError):
            continue
    if total:
        return total
    try:
        return int(release.get("track-count") or release.get("track_count") or 0)
    except (TypeError, ValueError):
        return 0


def _browse_group_releases(group_mbid: str, headers: dict) -> list[dict]:
    """Fetch release candidates with media counts in one MusicBrainz request."""
    try:
        response = _mb_get_with_retry(
            "https://musicbrainz.org/ws/2/release/",
            params={
                "release-group": group_mbid,
                "inc": "media artist-credits release-groups",
                "limit": 100,
                "fmt": "json",
            },
            headers=headers,
            timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
        )
        if response.status_code == 200:
            return response.json().get("releases") or []
    except Exception as exc:
        # The group lookup already supplied basic releases, so a browse wobble
        # is allowed to fall back to those rather than losing the whole album.
        print(f"MusicBrainz release completeness lookup failed for {group_mbid}: {exc}")
    return []


def browse_release_pressings(group_mbid: str) -> list[dict]:
    """Every release (pressing) in a release group, labels and media included,
    oldest first, for someone choosing exactly which one their files are.

    Unlike the album download, which picks a pressing for you, this is the whole
    list, so a failure is a failure: MusicBrainzUnavailable, not an empty list
    that looks like a group with no releases.
    """
    headers = MB_HEADERS
    response = _mb_get_with_retry(
        "https://musicbrainz.org/ws/2/release/",
        params={"release-group": group_mbid, "inc": "media artist-credits release-groups labels",
                "limit": 100, "fmt": "json"},
        headers=headers, timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
    )
    if response.status_code == 404:
        return []
    if response.status_code != 200:
        raise MusicBrainzUnavailable(f"HTTP {response.status_code}")
    try:
        releases = response.json().get("releases") or []
    except ValueError as exc:
        raise MusicBrainzUnavailable(str(exc))
    return sorted((r for r in releases if r.get("id")), key=_sortable_date)


def browse_album_editions(group_mbid: str):
    """Yield official audio editions and their tracklists in bounded pages."""
    page_size = 50
    offset = 0
    while True:
        response = _mb_get_with_retry(
            "https://musicbrainz.org/ws/2/release/",
            params={"release-group": group_mbid, "inc": "recordings+media+artist-credits",
                    "limit": page_size, "offset": offset, "fmt": "json"},
            headers=MB_HEADERS, timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
        )
        if response.status_code == 404:
            return
        if response.status_code != 200:
            raise MusicBrainzUnavailable(f"HTTP {response.status_code}")
        try:
            page = response.json()
        except ValueError as exc:
            raise MusicBrainzUnavailable(str(exc)) from exc
        releases = page.get("releases") or []
        for data in releases:
            if (data.get("id") and (data.get("status") or "").lower() == "official"
                    and not _video_or_surround(data)):
                yield data["id"], _album_release_from_response(data)
        offset += len(releases)
        if len(releases) < page_size or offset >= int(page.get("release-count") or offset):
            return


def fetch_release_summary(kind: str, mbid: str) -> dict | None:
    """Resolve a MusicBrainz release or release-group MBID to album basics.

    Returns {artist, album_title, release_mbid, year, track_count} ready to hand
    to the album download endpoint, or None if MusicBrainz has never heard of it.
    Raises MusicBrainzUnavailable when MusicBrainz is unreachable after retries.
    """
    if not get_setting_bool("enable_musicbrainz", True):
        return None
    headers = MB_HEADERS

    group = None
    requested_group_mbid = mbid if kind == "release-group" else None
    if kind == "release-group":
        response = _mb_get_with_retry(
            f"https://musicbrainz.org/ws/2/release-group/{mbid}",
            params={"inc": "releases artist-credits", "fmt": "json"},
            headers=headers, timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
        )
        if response.status_code != 200:
            return None
        group = response.json()
        detailed_releases = _browse_group_releases(mbid, headers)
        release = _pick_release_from_group(
            detailed_releases or group.get("releases") or []
        )
        if not release:
            return None
        mbid = release["id"]
        # Fall through and look the chosen release up properly, so the title and
        # credit come from the pressing we are actually going to download.

    # `media` is what carries the per-disc track counts; without it the caller
    # gets a confident "0 tracks", which is not the sort of confidence anyone needs.
    response = _mb_get_with_retry(
        f"https://musicbrainz.org/ws/2/release/{mbid}",
        params={"inc": "artist-credits release-groups media", "fmt": "json"},
        headers=headers, timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
    )
    if response.status_code != 200:
        return None
    data = response.json()

    # A direct release URL can point at a one-disc fragment whose release-group
    # represents the complete record. Resolve the group and switch only when a
    # demonstrably more complete official release exists. If completeness data
    # is unavailable, preserve the exact release the user pasted.
    embedded_group = data.get("release-group") or {}
    group_mbid = requested_group_mbid or embedded_group.get("id")
    if group is None and group_mbid:
        try:
            group_response = _mb_get_with_retry(
                f"https://musicbrainz.org/ws/2/release-group/{group_mbid}",
                params={"inc": "releases artist-credits", "fmt": "json"},
                headers=headers,
                timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
            )
            if group_response.status_code == 200:
                group = group_response.json()
        except Exception as exc:
            print(f"MusicBrainz release-group context lookup failed for {group_mbid}: {exc}")

        candidates = _browse_group_releases(group_mbid, headers)
        best = _pick_release_from_group(candidates)
        if (
            best
            and best.get("id") != data.get("id")
            and _release_track_count(best) > _release_track_count(data)
        ):
            better_response = _mb_get_with_retry(
                f"https://musicbrainz.org/ws/2/release/{best['id']}",
                params={"inc": "artist-credits release-groups media", "fmt": "json"},
                headers=headers,
                timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
            )
            if better_response.status_code == 200:
                data = better_response.json()

    # Join with "" not " ": MusicBrainz puts the separator in each credit's
    # joinphrase (" & ", " feat. "), so adding our own gives "Underworld &  Iggy Pop".
    release_artist = "".join(
        (ac.get("name") or ac.get("artist", {}).get("name", "")) + (ac.get("joinphrase") or "")
        for ac in (data.get("artist-credit") or [])
        if isinstance(ac, dict)
    ).strip()
    group_artist = _join_artist_credit((group or {}).get("artist-credit") or [])
    artist = group_artist or release_artist
    # The release-group title is canonical. It removes pressing decoration such
    # as "(disc 1)" only when MusicBrainz itself says the undecorated group title
    # is the record's identity; legitimate titles containing "disc" survive.
    album_title = ((group or {}).get("title") or data.get("title") or "").strip()
    if not artist or not album_title:
        return None

    year = ""
    year_match = re.match(r"(\d{4})", data.get("date") or "")
    if year_match:
        year = year_match.group(1)

    # Multi-disc releases report a count per medium; the album has the lot.
    track_count = _release_track_count(data)

    return {
        "artist": artist,
        "album_title": album_title,
        "release_mbid": data.get("id") or mbid,
        "year": year,
        "track_count": track_count,
    }


# ---------------------------------------------------------------------------
# Album-name search and fuzzy album matching
#
# Bulk Import's job is to accept "whatever the user pasted or typed", which
# includes an album name with no artist attached. Trainspotting, Now That's
# What I Call Music 42, the Guardians of the Galaxy soundtrack: all perfectly
# reasonable things to type, none of them owned by a single artist. This
# search deliberately does NOT apply the studio-album filtering that
# fetch_artist_albums uses; that filter exists to keep an artist's own
# discography free of noise, which is the opposite of what a browse surface
# for compilations and soundtracks needs.
# ---------------------------------------------------------------------------

def _join_artist_credit(credits: list) -> str:
    """Join a MusicBrainz artist-credit array into a display string.

    MusicBrainz stores the separator inside each credit's own joinphrase
    (" & ", " feat. "), so we join with "" rather than a space; a plain space
    join gives "Underworld &  Iggy Pop", extra space and all.
    """
    return "".join(
        (ac.get("name") or ac.get("artist", {}).get("name", "")) + (ac.get("joinphrase") or "")
        for ac in (credits or [])
        if isinstance(ac, dict)
    ).strip()


def _resolve_representative_release(release_group_mbid: str, headers: dict) -> str | None:
    """Pick a representative official release MBID for a release-group.

    Same picking logic fetch_release_summary uses for a release-group MBID
    (_pick_release_from_group), reused rather than reinvented. Deliberately
    skips the second full-release lookup fetch_release_summary makes after
    that, since search_release_groups already has title/artist/year from the
    search hit itself and doesn't need to re-confirm them.
    """
    response = _mb_get_with_retry(
        f"https://musicbrainz.org/ws/2/release-group/{release_group_mbid}",
        params={"inc": "releases", "fmt": "json"},
        headers=headers, timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
    )
    if response.status_code != 200:
        return None
    try:
        group = response.json()
    except Exception:
        return None
    detailed_releases = _browse_group_releases(release_group_mbid, headers)
    release = _pick_release_from_group(
        detailed_releases or group.get("releases") or []
    )
    return release.get("id") if release else None


def search_release_groups(
    query: str, artist: str | None = None, limit: int = 10, resolve_releases: bool = True
) -> list[dict]:
    """Search MusicBrainz release-groups by title, optionally narrowed by artist.

    This is a browse surface, not the artist-albums poller: compilations,
    soundtracks and Various Artists releases are NOT filtered out here on
    purpose, since a user typing "Trainspotting" or "Now That's What I Call
    Music 42" with no artist in mind is exactly who this is for. Secondary
    types come back verbatim so the caller can label what it's showing rather
    than pretending everything is a plain studio album.

    Each result: {title, artist, year, release_group_mbid, release_mbid,
    primary_type, secondary_types, score}. release_mbid is a representative
    official release for the group, resolved the same way fetch_release_summary
    resolves a release-group MBID (see _resolve_representative_release); it's
    None when MusicBrainz has no releases catalogued yet for that group, or
    when resolving it hit a wobble (a candidate missing its release_mbid still
    beats losing the whole search over one bad apple).

    Raises MusicBrainzUnavailable only if the initial search itself cannot
    reach MusicBrainz, so the caller can offer a Retry.

    resolve_releases controls how much work a search costs. Resolving a
    representative release means one extra MusicBrainz request per candidate,
    each courteously spaced a second apart, so a default search goes from one
    request to eleven and from instant to over ten seconds. A browse list does
    not need it: nobody needs the release MBID of the nine albums they are not
    going to pick. Pass False for interactive search and resolve the single
    chosen candidate afterwards with fetch_release_summary("release-group", id);
    candidates then come back with release_mbid set to None. It defaults True
    so existing callers keep the behaviour they were written against.
    """
    if not get_setting_bool("enable_musicbrainz", True):
        return []
    query = (query or "").strip()
    if not query:
        return []

    headers = MB_HEADERS
    lucene_query = f'releasegroup:"{query}"'
    if artist and artist.strip():
        lucene_query += f' AND artist:"{artist.strip()}"'

    response = _mb_get_with_retry(
        "https://musicbrainz.org/ws/2/release-group/",
        params={"query": lucene_query, "fmt": "json", "limit": limit},
        headers=headers, timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
    )
    if response.status_code != 200:
        return []
    try:
        groups = response.json().get("release-groups") or []
    except Exception:
        return []

    results = []
    for rg in groups[:limit]:
        rg_id = rg.get("id")
        title = rg.get("title") or ""
        if not title or not rg_id:
            continue

        date = rg.get("first-release-date") or ""
        year = date[:4] if date[:4].isdigit() else ""

        release_mbid = None
        if resolve_releases:
            try:
                release_mbid = _resolve_representative_release(rg_id, headers)
            except MusicBrainzUnavailable:
                # One candidate's release resolution having a wobble shouldn't
                # sink the whole browse list.
                release_mbid = None

        results.append({
            "title": title,
            "artist": _join_artist_credit(rg.get("artist-credit") or []),
            "year": year,
            "release_group_mbid": rg_id,
            "release_mbid": release_mbid,
            "primary_type": rg.get("primary-type") or "",
            "secondary_types": rg.get("secondary-types") or [],
            "score": int(rg.get("score", 0)),
        })

    return results


# Confidence gate for treating a scraped artist/album pair as a solid
# MusicBrainz match. Below this, the caller MUST ask the user to confirm
# rather than guessing; a wrong album match downloads an entire wrong album's
# worth of tracks, a much bigger mess than a wrong single track, so the bar
# sits well above the sort of confidence a single-track match would settle
# for. Picked by feel rather than measurement; move to constants.py if it
# ever needs tuning against real-world data.
ALBUM_MATCH_CONFIDENCE_THRESHOLD = 0.75

# How well the artist has to match before any album match counts as confident,
# however the search was narrowed. A weighted score alone cannot express "this
# is a different act": "Ryuichi Sakamoto" against MusicBrainz's "Ryuichi
# Sakamoto & Jess Gillam" scores 0.73, which is 0.90 confidence on an exact
# title, and that release is a different album. At 0.85 the artist has to be
# the same act or a typo of it, not merely "a name that shares a word". The
# cost of being wrong here is a whole wrong album's worth of downloads.
ALBUM_MATCH_ARTIST_FLOOR = 0.85


def _album_artist_score(expected_artist: str, candidate_artist: str) -> float:
    """Artist half of an album match score.

    Reuses matching.py's normalisation and similarity(), but deliberately does
    NOT apply its junk-artist gate: "Various Artists" is a legitimate, correct
    MusicBrainz credit for compilations and soundtracks, not noise to zero out.
    Track matching zeroes it because nobody wants a single track mistagged
    "Various Artists"; album matching has the opposite problem, since that IS
    the right credit for a chunk of what this function exists to find. A VA
    candidate is scored as a decent-but-not-perfect match instead, so the
    album title carries the real weight of the decision.
    """
    if is_junk_artist(candidate_artist):
        return 0.6
    if not expected_artist:
        return 0.5  # Nothing supplied to compare against.
    expected_norm = clean_artist(expected_artist)
    candidate_norm = clean_artist(candidate_artist or "")
    score = similarity(expected_norm, candidate_norm)
    if score < 1.0:
        # "t.A.T.u." normalises to "t a t u" while MusicBrainz credits "Тату",
        # which folds to "tatu": the same act once the spacing goes. The track
        # scorer already compares squashed artist names for exactly this, and
        # an album that misses it by 0.02 sits just under the confidence gate.
        # Both sides are folded, so it works whichever one is in Cyrillic, and
        # a leading "The" is ignored: "Beatles" is not a different band from
        # "The Beatles", just a more casual one, and it sat under the floor.
        squashed_expected = _squashed_artist(expected_norm)
        if squashed_expected and squashed_expected == _squashed_artist(candidate_norm):
            return 1.0
    return score


def _squashed_artist(name: str) -> str:
    """An artist name with its script folded, a leading "the" dropped, and no spaces."""
    return re.sub(r"^the\s+", "", fold_script(name)).replace(" ", "")


def match_album_to_musicbrainz(artist: str, album: str) -> dict:
    """Fuzzy-match a scraped artist/album pair to a MusicBrainz release.

    Runs search_release_groups(album, artist=artist) and scores each result
    against the input using matching.py's existing similarity()/clean_title()/
    clean_artist() primitives (the same fuzzy stack the rest of MusicGrabber
    already trusts for tracks), rather than a new one invented for albums.

    When that name-narrowed search finds nothing and an artist was supplied,
    it asks again by title alone and lets the score decide, because the reason
    the first search failed is usually that MusicBrainz credits the act in
    another script ("Молчат Дома" for "Molchat Doma", "Кино" for "Kino") and
    the release-group index only searches the credit. similarity()'s
    transliteration fallback is what makes that score work. A widened result
    is only called confident when the artist also clears
    ALBUM_MATCH_ARTIST_FLOOR, which applies to every search, not just a
    widened one.

    Deliberately no artist-index lookup here: resolving "Kino" through
    /ws/2/artist returns a namesake ("Kino", British prog supergroup, score
    100) ahead of "Кино", and narrowing an album search by the wrong MBID
    finds nothing at all. The album title plus a cross-script artist score is
    the reliable pair; the artist index is not.

    Returns:
        {
            "match": the best candidate (search_release_groups shape) or None,
            "confidence": float 0.0-1.0,
            "confident": bool,  # True only once confidence clears
                                # ALBUM_MATCH_CONFIDENCE_THRESHOLD and the
                                # artist clears ALBUM_MATCH_ARTIST_FLOOR (or no
                                # artist was given to check against)
            "candidates": up to 5 candidates, best first, for the UI to offer
                          when not confident,
        }

    Raises MusicBrainzUnavailable when MusicBrainz cannot be reached at all
    (propagated straight from search_release_groups).
    """
    # Scoring only looks at title and artist, both of which the search hit
    # already carries, so there is no sense resolving a release for ten
    # candidates when nine of them are about to lose. The winner gets its
    # release resolved below.
    candidates = search_release_groups(album, artist=artist, limit=10, resolve_releases=False)
    if (
        not candidates
        and (artist or "").strip()
        and get_setting_bool("enable_musicbrainz", True)
    ):
        # Nothing under that exact artist name. The usual reason is not a
        # missing album but a script mismatch: the release is credited in the
        # act's own writing system ("Молчат Дома", "Кино") while the service
        # that named it romanised the same artist ("Molchat Doma", "Kino").
        # Ask by title alone and let the cross-script score pick the artist
        # out; only an empty result gets this second request, so the ordinary
        # path stays exactly one request.
        candidates = search_release_groups(album, limit=10, resolve_releases=False)
    if not candidates:
        return {"match": None, "confidence": 0.0, "confident": False, "candidates": []}

    scored = []
    for cand in candidates:
        title_score = similarity(clean_title(album or ""), clean_title(cand.get("title") or ""))
        artist_score = _album_artist_score(artist or "", cand.get("artist") or "")
        # Title carries most of the weight, same balance compute_match_confidence
        # strikes for tracks: the title is what the user actually typed/scraped.
        confidence = title_score * 0.65 + artist_score * 0.35
        scored.append((confidence, cand, artist_score))

    scored.sort(key=lambda entry: entry[0], reverse=True)
    best_confidence, best_candidate, best_artist_score = scored[0]

    # Resolve a real release for the winner only; the album pipeline needs a
    # release MBID, and one request beats ten. A wobble here leaves it None,
    # which the caller must treat as "cannot queue this yet" rather than a
    # match failure.
    if best_candidate.get("release_group_mbid") and not best_candidate.get("release_mbid"):
        headers = MB_HEADERS
        try:
            best_candidate["release_mbid"] = _resolve_representative_release(
                best_candidate["release_group_mbid"], headers
            )
        except MusicBrainzUnavailable:
            best_candidate["release_mbid"] = None

    return {
        "match": best_candidate,
        "confidence": round(best_confidence, 3),
        "confident": (
            best_confidence >= ALBUM_MATCH_CONFIDENCE_THRESHOLD
            and (
                not (artist or "").strip()
                or best_artist_score >= ALBUM_MATCH_ARTIST_FLOOR
                # A compilation asked for as "Various Artists" and credited
                # that way: _album_artist_score pins VA at 0.6 by design, so
                # the floor would refuse every soundtrack Spotify sends.
                or (is_junk_artist(artist) and is_junk_artist(best_candidate.get("artist", "")))
            )
        ),
        "candidates": [cand for _, cand, _ in scored[:5]],
    }
