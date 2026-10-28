"""
MusicGrabber - JioSaavn Source

India's largest streaming service, asked directly through the same api.php its
own web player uses. No account, no token, no Cloudflare. Most tracks come as
320 kbps AAC in an MP4 container, straight off JioSaavn's CDN.

Two things worth knowing before you go looking for bugs that are not bugs:

- JioSaavn filters search by country, and outside India the Western catalogue
  is mostly missing: from the UK, "Nirvana Lithium" finds two karaoke covers
  and no Nirvana. It takes the country from X-Forwarded-For, so search calls
  claim an Indian address and get the whole catalogue. Downloads come off the
  CDN, which never asked. If JioSaavn stops trusting the header, the health
  probe searches for a Western track precisely so it goes red rather than
  quietly serving karaoke.
- Stream links arrive DES-encrypted with a key that has been public for years.
  Decrypting gives a 96 kbps CDN link; swapping the suffix gives the 320 or 160
  kbps rendition of the same file. The links are unsigned and do not expire.

Hayasaka (hayasaka.8man.in), which is how this source came to our attention, is
a front end for the same API through someone else's proxy. We skip the proxy.
"""

import base64
import functools
import html
import re
from pathlib import Path

import httpx
# JioSaavn's own links are DES-encrypted with a key that has been public for years (see the
# top of this file); decrypting them is not something we get to choose the cipher for.
from Crypto.Cipher import DES  # nosec B413
from Crypto.Util.Padding import unpad  # nosec B413

from core.constants import (
    SEARCH_MAX_PER_SOURCE_JIOSAAVN, TIER_LOSSY_320,
    TIMEOUT_JIOSAAVN_DOWNLOAD, TIMEOUT_JIOSAAVN_SEARCH,
    kbps_to_tier,
)
from toolkit.matching import normalise_string
from toolkit.scoring import score_search_result_with_breakdown, parse_duration
from sources.base import Source, declared_kbps, hosts, stream_url_preview

_API_URL = "https://www.jiosaavn.com/api.php"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36",
}
# A Reliance Jio address, which is about as Indian as an IP gets. Only the API
# sees it; the CDN serves anyone.
_INDIAN_IP = "49.36.0.1"
_DES_KEY = b"38346591"
_SEARCH_FETCH = 20

# JioSaavn repeats version annotations: "Blitzkrieg Bop (1999 Remaster) (1999 Remaster)".
_RE_REPEATED_ANNOTATION = re.compile(r"(\s*[(\[][^()\[\]]+[)\]])\1+")


# Search runs on jiosaavn.com; the AAC files come off aac.saavncdn.com.
is_jiosaavn_url = hosts("saavncdn.com")


def _api(call: str, timeout: float = TIMEOUT_JIOSAAVN_SEARCH, **params) -> dict:
    resp = httpx.get(
        _API_URL,
        params={
            "__call": call,
            "_format": "json",
            "_marker": "0",
            "api_version": "4",
            "ctx": "web6dot0",
            **params,
        },
        headers={**_HEADERS, "X-Forwarded-For": _INDIAN_IP},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


def _clean_text(value: str) -> str:
    value = html.unescape(value or "").strip()
    return _RE_REPEATED_ANNOTATION.sub(r"\1", value)


def _decrypt_media_url(encrypted: str) -> str:
    """encrypted_media_url -> the 96 kbps CDN link it hides."""
    raw = DES.new(_DES_KEY, DES.MODE_ECB).decrypt(base64.b64decode(encrypted))  # nosec B304
    return unpad(raw, DES.block_size).decode("utf-8").replace("http://", "https://", 1)


def _stream_url(more_info: dict) -> tuple[str, int] | None:
    """Best rendition JioSaavn admits to having, as (url, kbps). None if no stream."""
    encrypted = more_info.get("encrypted_media_url")
    if not encrypted:
        return None  # DRM-only track; nothing we can fetch
    try:
        url = _decrypt_media_url(encrypted)
    except Exception:
        return None
    if "_96." not in url or not is_jiosaavn_url(url):
        return None
    kbps = 320 if str(more_info.get("320kbps", "")).lower() == "true" else 160
    return url.replace("_96.", f"_{kbps}."), kbps


def _artist_of(song: dict) -> str:
    primary = (song.get("more_info") or {}).get("artistMap", {}).get("primary_artists") or []
    names = [_clean_text(a.get("name", "")) for a in primary if a.get("name")]
    if names:
        return ", ".join(names)
    # Older entries without an artist map carry "Artist - Album" in the subtitle.
    return _clean_text((song.get("subtitle") or "").split(" - ")[0])


def _result_of(song: dict, title: str, artist: str, duration_secs: int, stream_url: str,
               kbps: int, relevance_score: int, score_breakdown: list[str]) -> dict:
    """A search result for one song, as a search and an album's tracklist both hand them out."""
    more_info = song.get("more_info") or {}
    thumbnail = (song.get("image") or "").replace("150x150", "500x500")
    return {
        "video_id": f"js_{song.get('id', '')}",
        "title": title,
        "channel": artist,
        "album": _clean_text(more_info.get("album") or ""),
        # What the album link needs to open JioSaavn's own tracklist, which
        # MusicBrainz has no say in.
        "album_id": str(more_info.get("album_id") or ""),
        "year": str(song.get("year") or ""),
        "duration": parse_duration(duration_secs) if duration_secs else "",
        "thumbnail": thumbnail,
        "is_playlist": False,
        "video_count": None,
        "source": "jiosaavn",
        "source_url": stream_url,
        "quality": f"AAC {kbps}kbps",
        "relevance_score": relevance_score,
        "score_breakdown": score_breakdown,
        "slskd_username": None,
        "slskd_filename": None,
        "slskd_size": None,
    }


def search_jiosaavn(query: str, limit: int) -> list[dict]:
    """Search JioSaavn and return normalised result dicts."""
    try:
        data = _api("search.getResults", q=query, p=1, n=_SEARCH_FETCH)
        results = []
        for song in data.get("results") or []:
            more_info = song.get("more_info") or {}
            stream = _stream_url(more_info)
            if not stream:
                continue
            stream_url, kbps = stream

            title = _clean_text(song.get("title", ""))
            artist = _artist_of(song)
            if not title:
                continue
            try:
                duration_secs = int(more_info.get("duration") or 0)
            except (TypeError, ValueError):
                duration_secs = 0

            combined_title = f"{artist} - {title}" if artist else title
            relevance_score, score_breakdown = score_search_result_with_breakdown(
                combined_title, artist, query,
                duration_seconds=duration_secs or None,
                view_count=None,
            )
            # Every JioSaavn track is the label's own release, which YouTube has
            # to earn with "official" (+30) and "Official Audio" (+35) in the
            # title. +70 out-earns that stack, so a 320 beats YouTube's ~128.
            relevance_score += 70
            score_breakdown.append("label_release=+70")
            # Same nudges as FreeMp3Cloud's HQ and non-HQ tiers: a declared 320
            # is worth something, the 160 fallback only just.
            if kbps == 320:
                relevance_score += 30
                score_breakdown.append("source_quality=+30 (320kbps)")
            else:
                relevance_score += 5
                score_breakdown.append("source_quality=+5 (160kbps)")

            results.append(_result_of(song, title, artist, duration_secs, stream_url, kbps,
                                      relevance_score, score_breakdown))

        results.sort(key=lambda x: x["relevance_score"], reverse=True)
        return results

    except Exception as e:
        print(f"JioSaavn search error: {e}")
        return []


def check_health() -> tuple[bool, str]:
    """A real search for a Western track, which only turns up from India.

    Karaoke covers alone mean the Indian-address header has stopped working and
    we are back to the local catalogue, which is a failure worth seeing.
    """
    try:
        data = _api("search.getResults", q="nirvana lithium", p=1, n=5)
    except Exception as e:
        return False, f"unreachable ({e})"
    songs = data.get("results") or []
    for song in songs:
        if "nirvana" in _artist_of(song).lower() and _stream_url(song.get("more_info") or {}):
            return True, ""
    if songs:
        return False, "search is geo-filtered again (only covers came back)"
    return False, "search answered without a playable stream"


def download_jiosaavn_track(download_url: str, output_path: Path) -> None:
    """Stream a JioSaavn track (AAC in MP4) directly to output_path."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with httpx.stream(
        "GET",
        download_url,
        headers=_HEADERS,
        timeout=TIMEOUT_JIOSAAVN_DOWNLOAD,
        follow_redirects=True,
    ) as resp:
        resp.raise_for_status()
        expected_size = int(resp.headers.get("content-length", 0))
        with open(output_path, "wb") as f:
            for chunk in resp.iter_bytes(chunk_size=16384):
                f.write(chunk)

    actual_size = output_path.stat().st_size
    if actual_size == 0:
        output_path.unlink(missing_ok=True)
        raise RuntimeError("JioSaavn download produced an empty file")
    if expected_size > 0 and actual_size < expected_size:
        output_path.unlink(missing_ok=True)
        raise RuntimeError(f"JioSaavn download truncated: got {actual_size} of {expected_size} bytes")


def _estimate_tier(result: dict) -> tuple[int, bool]:
    """It declares AAC 320kbps or 160kbps up front; believed, not verified."""
    kbps = declared_kbps(result.get("quality") or "")
    return (kbps_to_tier(kbps) if kbps else TIER_LOSSY_320), False


def _download(source_url: str, output_path: Path, artist: str = "", title: str = "") -> None:
    download_jiosaavn_track(source_url, output_path)


@functools.lru_cache(maxsize=64)
def _album_details(album_id: str) -> dict:
    """An album as JioSaavn files it: its songs, in order, and its own artists.

    Cached: an album's tracks ask in a row, and so does the page showing it.
    """
    return _api("content.getAlbumDetails", albumid=album_id)


def _album_artist(album_id: str) -> str:
    """The album's own artists, the same for every track on it.

    A song's singers differ from track to track on a soundtrack, and Plexamp files
    albums by album artist, so tagging each track with its singers would scatter
    one film's songs across a dozen albums.
    """
    names = ((_album_details(album_id).get("more_info") or {}).get("artistMap") or {}).get("primary_artists") or []
    return ", ".join(_clean_text(n.get("name") or "").strip() for n in names if (n.get("name") or "").strip())


def _seconds_of(song: dict) -> int | None:
    try:
        return int((song.get("more_info") or {}).get("duration") or 0) or None
    except (TypeError, ValueError):
        return None


def album_of(album_id: str) -> dict | None:
    """JioSaavn's own tracklist for an album, for music MusicBrainz has not got.

    Soundtracks are the usual case: *Aashiqui 2* is filed under neither of its
    composers there. JioSaavn numbers nothing, so the order of its list is the
    tracklist.
    """
    album_id = (album_id or "").strip()
    if not album_id.isdigit():
        return None
    try:
        album = _album_details(album_id)
    except Exception as exc:
        print(f"JioSaavn: could not read album {album_id}: {exc}")
        return None
    songs = [s for s in album.get("list") or [] if _clean_text(s.get("title", ""))]
    if not songs:
        return None
    return {
        "title": _clean_text(album.get("title") or ""),
        "artist": _album_artist(album_id),
        "year": str(album.get("year") or ""),
        "thumbnail": (album.get("image") or "").replace("150x150", "500x500"),
        "tracks": [
            {"title": _clean_text(song["title"]), "artist": _artist_of(song), "seconds": _seconds_of(song)}
            for song in songs
        ],
    }


def album_picks(album_id: str, titles: list[str]) -> dict[int, dict]:
    """Each of `titles` pinned to JioSaavn's own copy on that album, by index.

    The titles came from album_of, so they match exactly; anything that does
    not (a song with no stream, here or in this country) is left out and takes
    the ordinary search like any other track.
    """
    try:
        songs = _album_details((album_id or "").strip()).get("list") or []
    except Exception as exc:
        print(f"JioSaavn: could not read album {album_id}: {exc}")
        return {}
    by_title: dict[str, list[dict]] = {}
    for song in songs:
        by_title.setdefault(normalise_string(_clean_text(song.get("title", ""))), []).append(song)
    picks: dict[int, dict] = {}
    for index, wanted in enumerate(titles):
        candidates = by_title.get(normalise_string(wanted)) or []
        if not candidates:
            continue
        # The same title twice on one album: hand them out in album order.
        song = candidates.pop(0)
        stream = _stream_url(song.get("more_info") or {})
        if not stream:
            continue
        stream_url, kbps = stream
        picks[index] = _result_of(
            song, _clean_text(song.get("title", "")), _artist_of(song), _seconds_of(song) or 0,
            stream_url, kbps, 1000, ["album_pick=its own copy of the album's track"],
        )
    return picks


def tags_of(result_id: str) -> dict:
    """Album, year and album artist as JioSaavn files the song, or {}.

    MusicBrainz is thin on Indian music, and without this a JioSaavn download it
    did not know came out as an album of one called "Singles" (Reddit, 2026-10-26).
    """
    song_id = result_id.removeprefix("js_")
    if not song_id or song_id == result_id:
        return {}
    try:
        song = (_api("song.getDetails", pids=song_id).get("songs") or [{}])[0]
        more_info = song.get("more_info") or {}
        tags = {"album": _clean_text(more_info.get("album") or ""), "year": str(song.get("year") or "")}
        if more_info.get("album_id"):
            tags["album_artist"] = _album_artist(str(more_info["album_id"]))
        return {key: value for key, value in tags.items() if value}
    except Exception as exc:
        print(f"JioSaavn: could not read the album for {song_id}: {exc}")
        return {}


SOURCE = Source(
    id="jiosaavn",
    label="JioSaavn",
    badge="JS",
    colour="#2bc5b4",
    pipeline="direct",
    search=search_jiosaavn,
    health=check_health,
    owns_url=is_jiosaavn_url,
    expected_hosts="saavncdn.com",
    estimate_tier=_estimate_tier,
    max_per_search=SEARCH_MAX_PER_SOURCE_JIOSAAVN,
    download=_download,
    tags_of=tags_of,
    album_of=album_of,
    album_picks=album_picks,
    preview=stream_url_preview,
    download_ext=".m4a",
    normalise_loudness=True,
    unknown_quality_rank=85,
)
