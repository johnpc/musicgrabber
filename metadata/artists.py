"""
MusicGrabber - MusicBrainz artists

Finding an artist's MBID and listing their singles and albums, for watched
artists and the album browser.
"""

import httpx

from core.constants import VERSION, MB_ARTIST_SEARCH_LIMIT, TIMEOUT_MUSICBRAINZ_ARTIST
from metadata.musicbrainz import MusicBrainzUnavailable, _mb_get_with_retry


def search_artist_mbid(name: str) -> list[dict]:
    """Search MusicBrainz for an artist by name.

    Returns up to MB_ARTIST_SEARCH_LIMIT candidates ordered by match score,
    each as {mbid, name, disambiguation, score}. Empty list when MB returned
    a valid empty result; raises MusicBrainzUnavailable when MB is unreachable
    so the API layer can tell the user to retry instead of pretending the
    artist does not exist.
    """
    headers = {"User-Agent": f"MusicGrabber/{VERSION} (https://gitlab.com/g33kphr33k/musicgrabber)"}
    params = {
        "query": name,
        "limit": MB_ARTIST_SEARCH_LIMIT,
        "fmt": "json",
    }
    response = _mb_get_with_retry(
        "https://musicbrainz.org/ws/2/artist",
        params=params, headers=headers, timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
    )
    if response.status_code != 200:
        # 4xx (bad query etc) -- definitive, not a network problem.
        return []
    artists = response.json().get("artists", [])
    results = []
    for a in artists:
        results.append({
            "mbid": a.get("id", ""),
            "name": a.get("name", ""),
            "disambiguation": a.get("disambiguation", ""),
            "score": int(a.get("score", 0)),
        })
    # Artists whose name actually matches come first, then everything else.
    # Within each group MusicBrainz's own relevance score leads, with exact
    # capitalisation as the tiebreak; that still keeps "SiR" above "Sir" when
    # the two score alike, without letting case pedantry decide the whole
    # ordering. It used to: searching "Raye" put three obscure 85-scoring
    # artists literally called "Raye" above RAYE the English singer, who
    # scores 100 but spells herself in capitals. Being upstaged by an
    # unnamed feature credit on a Dead Prez record is no way to be found.
    name_lower = name.lower()
    results.sort(key=lambda r: (
        0 if r["name"].lower() == name_lower else 1,
        -r["score"],
        0 if r["name"] == name else 1,
    ))
    return results


def fetch_artist_singles(mbid: str) -> list[dict]:
    """Fetch singles credited to this artist at release level in MusicBrainz.

    Shared release credits qualify regardless of the artist's position. There
    is no track_artist browse or remixer-relationship lookup: track-only guest
    appearances do not qualify. Exclusions use release-group secondary types,
    not title text, so an untyped remix can still be returned.

    Returns a flat list of track dicts: {title, artist, release_date, release_mbid}.
    Singles with multiple tracks (A-side + B-side) are each returned as separate rows.
    Release date may be an empty string if MusicBrainz doesn't know it yet.
    Paginates automatically; sleeps 1 second between pages to respect rate limits.
    """
    import time as _time
    headers = {"User-Agent": f"MusicGrabber/{VERSION} (https://gitlab.com/g33kphr33k/musicgrabber)"}
    tracks: list[dict] = []
    offset = 0
    limit = 100
    total = None

    # Secondary types that disqualify a release from being a plain single.
    # MusicBrainz uses these on the release-group to tag remixes, live cuts,
    # compilations, soundtracks and the like.
    _EXCLUDED_SECONDARY_TYPES = {
        "Remix", "Live", "Compilation", "Soundtrack", "Interview",
        "Spokenword", "Audiobook", "Audio drama", "DJ-mix", "Mixtape/Street",
    }

    try:
        while True:
            params = {
                "artist": mbid,
                "type": "single",
                "limit": limit,
                "offset": offset,
                "inc": "recordings artist-credits release-groups",
                "fmt": "json",
            }
            with httpx.Client(timeout=TIMEOUT_MUSICBRAINZ_ARTIST) as client:
                response = client.get("https://musicbrainz.org/ws/2/release", params=params, headers=headers)
            if response.status_code != 200:
                print(f"MusicBrainz singles fetch failed for {mbid}: HTTP {response.status_code}")
                break
            data = response.json()
            if total is None:
                total = data.get("release-count", 0)
            releases = data.get("releases", [])
            if not releases:
                break

            for release in releases:
                # Skip anything with a disqualifying secondary type
                rg = release.get("release-group") or {}
                secondary_types = rg.get("secondary-types") or []
                if any(t in _EXCLUDED_SECONDARY_TYPES for t in secondary_types):
                    continue

                release_mbid = release.get("id", "")
                release_date = release.get("date") or release.get("first-release-date") or ""
                # Flatten all recordings on the release to individual track rows
                for medium in release.get("media", []):
                    for track in medium.get("tracks", []):
                        recording = track.get("recording", {})
                        rec_title = recording.get("title") or track.get("title") or release.get("title", "")
                        # Prefer the credited artist on the recording; fall back to release artist
                        artist_credits = (
                            recording.get("artist-credit")
                            or release.get("artist-credit")
                            or []
                        )
                        artist_name = "".join(
                            (ac.get("name") or ac.get("artist", {}).get("name", ""))
                            + (ac.get("joinphrase") or "")
                            for ac in artist_credits
                            if isinstance(ac, dict)
                        ).strip() or ""
                        if rec_title:
                            tracks.append({
                                "title": rec_title,
                                "artist": artist_name,
                                "release_date": release_date,
                                "release_mbid": release_mbid,
                            })
            offset += len(releases)
            if offset >= total:
                break
            _time.sleep(1)  # MusicBrainz rate limit: 1 req/sec
    except Exception as e:
        print(f"MusicBrainz singles fetch error for {mbid}: {e}")

    return tracks


def fetch_artist_albums(mbid: str) -> list[dict]:
    """Fetch studio albums and EPs for an artist from MusicBrainz.

    Returns [{title, year, release_mbid, release_group_mbid, primary_type}, ...]
    sorted by year ascending. `release_mbid` comes back empty; see below.
    Filters out compilations, live albums, soundtracks and other non-studio releases.

    EPs count. Ask MusicBrainz for `type=album` alone and Knife Party's entire
    discography comes back as one record, because Haunted House, Rage Valley and
    the rest are all typed EP; whole genres would look like they had never
    released anything. Singles stay out, or a prolific artist's list becomes a
    hundred one-track entries you have to scroll past.

    Browses release-groups (distinct albums), not raw releases. The previous
    approach paginated over every pressing, remaster and regional reissue
    MusicBrainz has ever catalogued for the artist -- a back catalogue with
    heavy fan documentation could run to hundreds of raw releases behind a
    couple of dozen actual albums, turning "load the list" into several
    seconds of enforced one-request-per-second pagination before a single
    title appeared. Browsing release-groups instead asks for the albums
    directly, so most artists fit in a single request.

    The trade-off: a release-group has no release MBID of its own, so we no
    longer know which specific pressing to download at list time. That gets
    resolved lazily, one album at a time, only once a user actually opens it
    (see `resolve_album_release`) -- resolving it here for the whole list
    would just relocate the rate limit rather than avoid it.

    Paginates automatically (rare in practice; MusicBrainz caps browses at 100
    per page); sleeps 1 second between pages to respect rate limits. Raises
    MusicBrainzUnavailable when MB is unreachable on the very first page (so
    the UI can show a retry prompt). If MB dies partway through pagination we
    keep whatever we already collected -- a partial list beats nothing.
    """
    import time as _time
    headers = {"User-Agent": f"MusicGrabber/{VERSION} (https://gitlab.com/g33kphr33k/musicgrabber)"}
    albums: list[dict] = []
    offset = 0
    limit = 100
    total = None

    _EXCLUDED_SECONDARY_TYPES = {
        "Compilation", "Live", "Remix", "Soundtrack", "Interview",
        "Spokenword", "Audiobook", "Audio drama", "DJ-mix", "Mixtape/Street",
        "Demo",
    }

    while True:
        params = {
            "artist": mbid,
            "type": "album|ep",
            "limit": limit,
            "offset": offset,
            "fmt": "json",
        }
        try:
            response = _mb_get_with_retry(
                "https://musicbrainz.org/ws/2/release-group",
                params=params, headers=headers, timeout=TIMEOUT_MUSICBRAINZ_ARTIST,
            )
        except MusicBrainzUnavailable:
            if offset == 0:
                # Nothing collected yet -- bubble up so the UI prompts a retry.
                raise
            # Partial data is better than none; stop here and return what we have.
            print(f"MusicBrainz albums fetch for {mbid} stopped after partial pagination (offset={offset})")
            break
        if response.status_code != 200:
            print(f"MusicBrainz albums fetch failed for {mbid}: HTTP {response.status_code}")
            break
        try:
            data = response.json()
        except Exception as e:
            print(f"MusicBrainz albums fetch parse error for {mbid}: {e}")
            break
        if total is None:
            total = data.get("release-group-count", 0)
        groups = data.get("release-groups", [])
        if not groups:
            break

        for rg in groups:
            secondary_types = rg.get("secondary-types") or []
            if any(t in _EXCLUDED_SECONDARY_TYPES for t in secondary_types):
                continue
            title = (rg.get("title") or "").strip()
            if not title:
                continue
            date = rg.get("first-release-date") or ""
            albums.append({
                "title": title,
                "year": date[:4] if date else "",
                "release_mbid": "",
                "release_group_mbid": rg.get("id", ""),
                "primary_type": rg.get("primary-type") or "",
            })

        offset += len(groups)
        if offset >= total:
            break
        _time.sleep(1)  # MusicBrainz rate limit: 1 req/sec

    albums.sort(key=lambda a: a["year"] or "9999")
    return albums
