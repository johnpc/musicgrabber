"""Tidal's public catalogue, with lossless delivery through api.zarz.moe."""

import functools
import re
import time
from threading import Lock
from urllib.parse import urlsplit

import httpx

from core.constants import (
    SEARCH_MAX_PER_SOURCE_ZARZ, SERVICECHECK_TIMEOUT, TIDAL_API_BASE,
    TIDAL_API_COUNTRY, TIDAL_API_PAGE_SIZE, TIDAL_API_TOKENS, TIDAL_AUTH_RETRY_DELAY,
    TIDAL_AUTH_URL, TIDAL_CATALOGUE_URL, TIDAL_CLIENT_ID, TIDAL_CLIENT_SECRET,
    LOSSLESS_SOURCE_BONUS, TIER_LOSSLESS, TIMEOUT_TIDAL_API_SEARCH,
    TIMEOUT_TIDAL_BROWSER_SEARCH, TIMEOUT_ZARZ_HTTP, ZARZ_ALBUM_TRACKS_CACHE,
    ZARZ_SEARCH_ALBUMS_COOLDOWN, ZARZ_SEARCH_ALBUMS_MAX, ZARZ_SEARCH_ALBUMS_TIMEOUT,
)
from toolkit.scoring import parse_duration, score_search_result_with_breakdown
from toolkit import tidal_search, zarz_session
from toolkit.zarz import download_tidal
from sources.base import Source, Verification, hosts

_tidal_audio = hosts("audio.tidal.com")
_tidal_artwork = hosts("tidal.com", "tidalhifi.com")
_LOSSLESS = ("LOSSLESS", "HI_RES", "HI_RES_LOSSLESS")
_CATALOGUE_DURATION = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)(?:\.\d+)?S)?")
# tidal.com/track/<id>, tidal.com/browse/track/<id>, listen.tidal.com/track/<id>,
# with or without the share link's trailing /u or ?u.
_TIDAL_TRACK_LINK = re.compile(
    r"https?://(?:www\.|listen\.)?tidal\.com/(?:browse/)?track/(\d{1,20})(?:/u)?/?(?:\?[^\s#]*)?(?:#\S*)?",
    re.IGNORECASE | re.ASCII)
# Album lookups stay off until this moment (monotonic) once Tidal says 429.
_albums_paused_until = 0.0


# The public token Tidal last answered for; asked first from then on.
_token = TIDAL_API_TOKENS[0]
_catalogue_token = ("", 0.0)
_catalogue_retry_at = 0.0
_catalogue_auth_lock = Lock()


def _budget(timeout, deadline):
    remaining = min(timeout, deadline - time.monotonic())
    if remaining <= 0:
        raise httpx.TimeoutException("Tidal catalogue request timed out")
    return remaining


def _catalogue_access_token(deadline, *, rejected=""):
    """Reuse a developer token and let one caller at a time request a fresh one."""
    global _catalogue_token, _catalogue_retry_at
    if not _catalogue_auth_lock.acquire(timeout=_budget(TIMEOUT_TIDAL_API_SEARCH, deadline)):
        raise httpx.TimeoutException("Tidal catalogue authorisation timed out")
    try:
        now = time.monotonic()
        token, expires = _catalogue_token
        if token != rejected and now < expires:
            return token
        if now < _catalogue_retry_at:
            return ""
        timeout = _budget(TIMEOUT_TIDAL_API_SEARCH, deadline)
        try:
            response = httpx.post(TIDAL_AUTH_URL, auth=(TIDAL_CLIENT_ID, TIDAL_CLIENT_SECRET),
                                  data={"grant_type": "client_credentials"}, timeout=timeout)
            response.raise_for_status()
            grant = response.json()
            token = grant["access_token"]
            lifetime = grant["expires_in"]
            if not isinstance(token, str) or not token or not isinstance(lifetime, int) or lifetime <= 0:
                raise ValueError("Unexpected Tidal token response")
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            _catalogue_token = ("", 0.0)
            _catalogue_retry_at = time.monotonic() + TIDAL_AUTH_RETRY_DELAY
            print("Zarz: Tidal developer authorisation failed; using browser search")
            return ""
        # Counting from before the request also covers time spent waiting for it.
        _catalogue_token = (token, now + lifetime - min(60, lifetime / 2))
        return token
    finally:
        _catalogue_auth_lock.release()


def _get(path, timeout=TIMEOUT_ZARZ_HTTP, *, deadline=float("inf"), **params):
    """A catalogue lookup. A 401 means Tidal has closed this route to that token, so try the next."""
    global _token
    preferred = _token
    for token in (preferred, *(other for other in TIDAL_API_TOKENS if other != preferred)):
        response = httpx.get(TIDAL_API_BASE + path,
            params={"countryCode": TIDAL_API_COUNTRY, **params},
            headers={"X-Tidal-Token": token, "Accept": "application/json"},
            timeout=_budget(timeout, deadline))
        if response.status_code != 401:
            break
    if response.is_success:
        _token = token
    response.raise_for_status()
    return response.json()


def _related(resource, name, included):
    """Resolve JSON:API linkage in the order returned by Tidal."""
    relationship = (resource.get("relationships") or {}).get(name, {})
    for item in relationship.get("data") or []:
        related = included.get((item["type"], item["id"]))
        if related is not None:
            yield related


def _catalogue_item(resource, included):
    item = dict(resource["attributes"], id=int(resource["id"]))
    item["artists"] = [artist["attributes"] for artist in _related(resource, "artists", included)]
    return item


def _catalogue_track(resource, included):
    track = _catalogue_item(resource, included)
    duration = _CATALOGUE_DURATION.fullmatch(track.get("duration") or "")
    if duration:
        hours, minutes, seconds = (int(part or 0) for part in duration.groups())
        track["duration"] = hours * 3600 + minutes * 60 + seconds
    else:
        track["duration"] = 0
    tags = track.get("mediaTags") or []
    track["audioQuality"] = "LOSSLESS" if "LOSSLESS" in tags or "HIRES_LOSSLESS" in tags else ""
    album = next(_related(resource, "albums", included), None)
    if album is not None:
        artwork = next(_related(album, "coverArt", included), {})
        files = artwork.get("attributes", {}).get("files") or []
        track["album"] = {
            "id": int(album["id"]),
            "title": album["attributes"]["title"],
            "thumbnail": next((file["href"] for file in files if _tidal_artwork(file["href"])), ""),
        }
    return track


def _catalogue_api_search(query, limit, *, deep, deadline):
    if not TIDAL_CLIENT_ID or not TIDAL_CLIENT_SECRET or len(query) > 256:
        return None
    include = "tracks.artists,tracks.albums.coverArt"
    if deep:
        include += ",albums.artists"
    params = {"filter[query]": query, "countryCode": TIDAL_API_COUNTRY, "include": include}
    token = _catalogue_access_token(deadline)
    if not token:
        return None
    for attempt in range(2):
        response = httpx.get(TIDAL_CATALOGUE_URL + "/searchResults", params=params,
            headers={"Accept": "application/vnd.api+json", "Authorization": f"Bearer {token}"},
            timeout=_budget(TIMEOUT_TIDAL_API_SEARCH, deadline))
        if response.status_code != 401 or attempt == 1:
            break
        token = _catalogue_access_token(deadline, rejected=token)
        if not token:
            return None
    response.raise_for_status()
    try:
        answer = response.json()
        result, = answer["data"]
        if result["type"] != "searchResults":
            raise ValueError("Unexpected Tidal catalogue resource")
        included = {(item["type"], item["id"]): item for item in answer.get("included", [])}
        tracks = [_catalogue_track(item, included) for item in _related(result, "tracks", included)]
        albums = [_catalogue_item(item, included) for item in _related(result, "albums", included)] if deep else []
        # Linkage with no matching included content is an incomplete response.
        for name, items in (("tracks", tracks), ("albums", albums)) if deep else (("tracks", tracks),):
            linkage = result["relationships"][name]["data"]
            if linkage and not items:
                raise ValueError("Missing Tidal catalogue resources")
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError("Unexpected Tidal catalogue response") from error
    return tracks[:limit], albums[:limit]


def _track_id(handle):
    parts = urlsplit(handle or "")
    track_id = parts.path.removeprefix("/")
    if (parts.scheme != "zarz" or parts.netloc != "tidal" or not track_id.isascii()
            or not track_id.isdigit() or len(track_id) > 20 or parts.query or parts.fragment):
        raise ValueError("Invalid Zarz Tidal track handle")
    return track_id


def _owns(handle):
    try:
        _track_id(handle)
        return True
    except (ValueError, AttributeError):
        return False


@functools.lru_cache(maxsize=256)
def _track(track_id):
    return _get(f"/tracks/{track_id}")


def _artist(track):
    return ", ".join(item["name"] for item in track.get("artists") or [] if item.get("name")) or (track.get("artist") or {}).get("name", "")


def _title(track):
    title = track.get("title", "")
    version = track.get("version", "")
    if version and version.casefold() not in title.casefold():
        title += f" ({version})"
    return title


def _result(track, query):
    title = _title(track)
    artist = _artist(track)
    duration = int(track.get("duration") or 0)
    score, breakdown = score_search_result_with_breakdown(
        f"{artist} - {title}", artist, query, duration_seconds=duration or None,
        view_count=None, catalogue=True,
    )
    score += 70 + LOSSLESS_SOURCE_BONUS
    breakdown += ["label_release=+70", f"source_quality=+{LOSSLESS_SOURCE_BONUS} (lossless)"]
    album = track.get("album") or {}
    cover = str(album.get("cover") or "").replace("-", "/")
    return {
        "video_id": f"zarz_{track['id']}", "title": title, "channel": artist,
        "album": album.get("title", ""), "duration": parse_duration(duration),
        "explicit": track.get("explicit") if isinstance(track.get("explicit"), bool) else None,
        "thumbnail": album.get("thumbnail") or (f"https://resources.tidal.com/images/{cover}/320x320.jpg" if cover else ""),
        "is_playlist": False, "video_count": None, "source": "zarz",
        "source_url": f"zarz://tidal/{track['id']}", "quality": "FLAC",
        "relevance_score": score, "score_breakdown": breakdown,
        "slskd_username": None, "slskd_filename": None, "slskd_size": None,
    }


def _usable(track):
    return bool(track.get("id") and track.get("title") and track.get("duration")
                and track.get("audioQuality") in _LOSSLESS)


def _ranked(results):
    return sorted(results, key=lambda item: item["relevance_score"], reverse=True)


def _catalogue_items(query, limit, *, deep=False, deadline=float("inf")):
    """Try Tidal's developer API, then submit the public web search if it is unavailable."""
    api_deadline = min(deadline, time.monotonic() + TIMEOUT_TIDAL_API_SEARCH)
    try:
        answer = _catalogue_api_search(query, limit, deep=deep, deadline=api_deadline)
        if answer is not None:
            return answer
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        # A rejected query or a rate limit should end the search here.
        if status < 500 and status not in (401, 403, 404, 405, 410):
            raise
    except (httpx.RequestError, ValueError):
        pass

    timeout = min(TIMEOUT_TIDAL_BROWSER_SEARCH, deadline - time.monotonic())
    if timeout <= 0:
        raise tidal_search.TidalSearchError("Tidal catalogue search timed out")
    answer = tidal_search.search(query, timeout=timeout)
    return answer["tracks"]["items"], answer["albums"]["items"]


def _search_catalogue(query, limit, deep=False):
    """Rank Tidal's tracks, with optional catalogue album lookups."""
    query = " ".join(query.split())
    if not query:
        return []
    limit = max(1, min(limit, 30))
    try:
        tracks, albums = _catalogue_items(query, limit, deep=deep)
    except (httpx.HTTPError, OSError, tidal_search.TidalSearchError) as error:
        reason = str(error) if isinstance(error, tidal_search.TidalSearchError) else type(error).__name__
        print(f"Zarz catalogue search failed: {reason}")
        return []
    tracks = [track for track in tracks if isinstance(track, dict)]
    results = _ranked([_result(track, query) for track in tracks if _usable(track)])[:limit]
    if deep:
        albums = [album for album in albums if isinstance(album, dict)]
        return _ranked(results + _from_albums(query, tracks, albums))
    return results


def search(query, limit):
    return _search_catalogue(query, limit)


def _words(text):
    """Lower case, bracketed versions and punctuation dropped: "Is It a Crime (Remastered)" -> "is it a crime"."""
    text = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", (text or "").casefold())
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def _named(phrase, query_words):
    """The phrase appears in the query as whole words. One letter is never enough:
    an artist called "A" is not named by "Is It A Crime"."""
    words = _words(phrase)
    return len(words) >= 2 and f" {words} " in f" {query_words} "


def _without(query_words, phrases):
    """The query with these phrases taken out, unless that would leave nothing:
    for "Radiohead Creep", the single called Creep must not take the song with it."""
    for phrase in phrases:
        words = _words(phrase)
        rest = " ".join(f" {query_words} ".replace(f" {words} ", " ").split()) if len(words) >= 2 else query_words
        if rest:
            query_words = rest
    return query_words


def _is_the_song(track, query_words, album_title):
    """The track's title is most of what the query asks for, once its artist and
    album are taken out: "Is It a Crime" for "Sade Promise Is It A Crime", but
    not "Crime", which is merely one of its words."""
    artists = [artist.get("name", "") for artist in track.get("artists") or []]
    wanted = _without(query_words, [*artists, album_title])
    title = _words(track.get("title", ""))
    return _named(title, wanted) and 2 * len(title.split()) > len(wanted.split())


@functools.lru_cache(maxsize=ZARZ_ALBUM_TRACKS_CACHE)
def _album_tracks(album_id):
    # A release's track list does not change, so asking twice is just rude.
    return tuple(_get(f"/albums/{album_id}/tracks", timeout=ZARZ_SEARCH_ALBUMS_TIMEOUT,
                      limit=TIDAL_API_PAGE_SIZE).get("items") or [])


def _albums_to_open(albums, tracks, query_words):
    """The searched artist's albums that might hold a release the track search left out.

    Only albums by an artist the query names, and not one that already gave us
    the song. An album the query names (Promise, or a single named after the
    song) goes first, then the oldest: what the track search leaves out is
    usually the original album, while the remasters and best-ofs that came
    later turn up by themselves. Tidal's own album order shuffles between one
    search and the next, which is no way to spend a budget of three.
    """
    answered = {(track.get("album") or {}).get("id") for track in tracks
                if _is_the_song(track, query_words, (track.get("album") or {}).get("title", ""))}
    albums = [album for album in albums
              if album.get("id") and album["id"] not in answered
              and any(_named(artist.get("name", ""), query_words) for artist in album.get("artists") or [])]
    albums.sort(key=lambda album: (not _named(album.get("title", ""), query_words),
                                   album.get("releaseDate") or "9999"))
    return albums[:ZARZ_SEARCH_ALBUMS_MAX]


def _from_albums(query, tracks, albums):
    """Tracks of the searched song found on the artist's albums rather than by the track search.

    Tidal's track search returns one or two releases of a song and never the
    rest: Sade's "Is It a Crime" comes back from three compilations and a live
    set, never from Promise, the album it was written for. Rationed (see
    ZARZ_SEARCH_ALBUMS_MAX), one album at a time, and a 429 or a slow answer
    stops it, because the track search results are worth more than these.
    """
    global _albums_paused_until
    if time.monotonic() < _albums_paused_until:
        return []
    query_words = _words(query)
    known = {track.get("id") for track in tracks}
    found = []
    for album in _albums_to_open(albums, tracks, query_words):
        try:
            listed = _album_tracks(album["id"])
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 429:
                _albums_paused_until = time.monotonic() + ZARZ_SEARCH_ALBUMS_COOLDOWN
                print(f"Zarz: Tidal rate-limited the album lookups; tracks only for {ZARZ_SEARCH_ALBUMS_COOLDOWN // 60} minutes")
                break
            continue
        except Exception as error:
            print(f"Zarz: album lookup gave up: {type(error).__name__}")
            break
        for track in listed:
            if (track.get("id") in known or not _usable(track)
                    or not _is_the_song(track, query_words, album.get("title", ""))):
                continue
            known.add(track["id"])
            found.append(_result(track, query))
    return found


def search_deep(query, limit):
    """Use the albums returned by the catalogue search to fill gaps in track search."""
    return _search_catalogue(query, limit, deep=True)


def resolve_link(text):
    """A pasted Tidal track link, answered with exactly that track."""
    match = _TIDAL_TRACK_LINK.fullmatch((text or "").strip())
    if not match:
        return None
    try:
        track = _track(match.group(1))
    except httpx.HTTPStatusError as error:
        if error.response.status_code in (400, 404):
            return []
        raise
    if not _usable(track):
        return []
    return [_result(track, f"{_artist(track)} - {track.get('title', '')}")]


def health():
    deadline = time.monotonic() + SERVICECHECK_TIMEOUT + 4
    try:
        response = httpx.get("https://api.zarz.moe/v1/health", timeout=SERVICECHECK_TIMEOUT)
        response.raise_for_status()
        if not response.json().get("services", {}).get("tidal", {}).get("ok"):
            return False, "Zarz reports its Tidal provider unavailable"
        if not _get("/tracks/20115564", timeout=SERVICECHECK_TIMEOUT, deadline=deadline).get("id"):
            return False, "Tidal catalogue is unavailable"
    except Exception:
        return False, "Zarz gateway or Tidal catalogue is unreachable"
    # Lookup and search can fail independently.
    try:
        tracks, _ = _catalogue_items("nirvana lithium", 5, deadline=deadline)
        if any(isinstance(track, dict) and _usable(track) for track in tracks):
            return True, ""
    except (httpx.HTTPError, OSError, tidal_search.TidalSearchError):
        pass
    return False, "Tidal catalogue search is unavailable"


def _alternate_release(track_id, track):
    """Only a verified copy of this recording may stand in for a missing release."""
    code = (track.get("isrc") or "").upper()
    duration = float(track.get("duration") or 0)
    title, artist = _title(track), _artist(track)
    if (not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", code) or duration <= 0
            or not title or not artist or not isinstance(track.get("explicit"), bool)):
        return None
    deadline = time.monotonic() + TIMEOUT_TIDAL_API_SEARCH + TIMEOUT_TIDAL_BROWSER_SEARCH
    for query in (code, f"{title} {artist}"):
        tracks, _ = _catalogue_items(query, 12, deadline=deadline)
        for item in tracks[:12]:
            other = str(item.get("id", ""))
            if (other != track_id and re.fullmatch(r"[0-9]{1,20}", other) and _usable(item)
                    and (item.get("isrc") or "").upper() == code
                    and item.get("explicit") is track["explicit"]
                    and abs(float(item["duration"]) - duration) <= 2
                    and _title(item).casefold() == title.casefold()
                    and _artist(item).casefold() == artist.casefold()):
                return other
    return None


def download(handle, output_path, artist="", title=""):
    track_id = _track_id(handle)
    track = _track(track_id)
    duration = float(track.get("duration") or 0)
    try:
        download_tidal(track_id, output_path, duration)
    except zarz_session.TrackUnavailable:
        try:
            other = _alternate_release(track_id, track)
        except (httpx.HTTPError, OSError, tidal_search.TidalSearchError, ValueError, TypeError, AttributeError, KeyError):
            other = None
        if not other:
            raise
        print(f"Zarz: Tidal release {track_id} unavailable, trying verified release {other}")
        download_tidal(other, output_path, duration)


def preview(video_id, source_url, artist="", title=""):
    """Tidal's own 30-second clip, from the public catalogue, not the gateway.

    A resting mouse should not spend a download ticket, wake the verification
    browser, or earn a rate limit that then blocks the downloads people asked
    for. The FLAC can wait until somebody actually clicks.
    """
    try:
        url = _get(f"/tracks/{_track_id(source_url)}/previewurl").get("url") or ""
    except httpx.HTTPStatusError as error:
        if error.response.status_code < 500:
            raise LookupError("Tidal has no preview of this track") from None
        raise
    if not url.startswith("https://") or not _tidal_audio(url):
        raise LookupError("Tidal returned no playable preview")
    return url


def isrc_of(handle):
    return _track(_track_id(handle)).get("isrc", "")


def tags_of(result_id):
    track_id = result_id.removeprefix("zarz_")
    if not track_id.isascii() or not track_id.isdigit():
        return {}
    track = _track(track_id)
    album = track.get("album") or {}
    tags = {"album": album.get("title", ""), "album_artist": _artist(track)}
    # The track's own credit names its guests, and an album filed under a
    # different set of guests per song is not one album. The album knows better,
    # and knows its year and barcode too. The audio is already here, so a
    # catalogue having a moment costs these details and nothing else.
    try:
        details = _get(f"/albums/{album['id']}")
        barcode = str(details.get("upc") or "")
        tags.update({key: value for key, value in {
            "album_artist": _artist(details),
            "year": str(details.get("releaseDate") or "")[:4],
            "barcode": barcode if re.fullmatch(r"[0-9]{8,14}", barcode) else "",
        }.items() if value})
    except (httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError) as error:
        print(f"Zarz: could not read the album for {track_id}: {type(error).__name__}")
    return tags


SOURCE = Source(
    id="zarz", label="Zarz", badge="ZARZ", colour="#6366f1",
    pipeline="direct", search=search, search_deep=search_deep,
    resolve_link=resolve_link, health=health, owns_url=_owns,
    estimate_tier=lambda result: (TIER_LOSSLESS, False),
    max_per_search=SEARCH_MAX_PER_SOURCE_ZARZ,
    download=download, download_ext=".flac", preview=preview,
    alternate_route="amazon",
    duration_of=lambda handle: float(_track(_track_id(handle)).get("duration") or 0),
    isrc_of=isrc_of, tags_of=tags_of,
    expected_hosts="zarz://tidal/<track id>",
    verification=Verification(
        status=zarz_session.verification_status, start=zarz_session.start_verification,
        finish=zarz_session.finish_verification, keep_alive=zarz_session.keep_alive),
)
