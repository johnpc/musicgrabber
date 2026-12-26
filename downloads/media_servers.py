"""
MusicGrabber - Media servers

Talking to whatever plays the library: Navidrome, Jellyfin and Plex rescans,
duplicate checks against Navidrome and Lidarr, and the auto-import copy.
"""

import re
import shutil
import threading
from pathlib import Path
from typing import Optional

import httpx

from core.constants import TIMEOUT_HTTP_REQUEST
from core.settings import get_setting
from core.utils import (
    subsonic_auth_params, artist_credit_lookup_variants, artist_credit_match_score,
    artist_credits_match, duplicate_album_key,
)


def trigger_navidrome_scan(user_id: str | None = None):
    """Trigger a Navidrome library scan via API"""
    navidrome_url = get_setting("navidrome_url", user_id=user_id)
    navidrome_user = get_setting("navidrome_user", user_id=user_id)
    navidrome_pass = get_setting("navidrome_pass", user_id=user_id)

    if not (navidrome_url and navidrome_user and navidrome_pass):
        return

    try:
        params = subsonic_auth_params(navidrome_user, navidrome_pass)

        with httpx.Client(timeout=TIMEOUT_HTTP_REQUEST) as client:
            client.get(
                f"{navidrome_url}/rest/startScan",
                params=params
            )
    except Exception:
        pass  # Non-critical, scan will happen on schedule anyway


def check_navidrome_duplicate(
    artist: str, title: str, user_id: str | None = None, *, album: str = "",
) -> Optional[Path]:
    """Check if a track already exists in Navidrome via the Subsonic search2 API.

    Only runs when Navidrome is configured and navidrome_dupe_check is enabled.
    Returns the Path to the file on disk if found (from Navidrome's 'path' field),
    or None if not found / check is disabled / Navidrome is unreachable.
    Silently swallows all errors  -  this is a best-effort check, not a blocker.
    """
    from core.settings import get_setting_bool
    if not get_setting_bool("navidrome_dupe_check", True, user_id=user_id):
        return None

    navidrome_url = get_setting("navidrome_url", user_id=user_id)
    navidrome_user = get_setting("navidrome_user", user_id=user_id)
    navidrome_pass = get_setting("navidrome_pass", user_id=user_id)

    if not (navidrome_url and navidrome_user and navidrome_pass):
        return None

    try:
        artist_variants = artist_credit_lookup_variants(artist) or [artist or ""]
        songs = []
        with httpx.Client(timeout=TIMEOUT_HTTP_REQUEST) as client:
            for artist_variant in artist_variants:
                params = subsonic_auth_params(navidrome_user, navidrome_pass)
                query = (
                    f"{artist_variant} {title}".strip()
                    if artist_variant else title
                )
                params.update({
                    "query": query,
                    "artistCount": 0,
                    "albumCount": 0,
                    # Common titles (Numb, Back In Black, etc.) need a wider net.
                    "songCount": 100,
                })
                response = client.get(
                    f"{navidrome_url.rstrip('/')}/rest/search2", params=params
                )
                if response.status_code != 200:
                    continue
                data = response.json().get("subsonic-response", {})
                if data.get("status") == "ok":
                    songs.extend(
                        data.get("searchResult2", {}).get("song", [])
                    )

        # Normalise punctuation so "Guns N' Roses" == "Guns N' Roses", etc.
        # Collapse all apostrophe/quote variants and strip non-alphanumeric noise.
        _punct_re = re.compile(r"[''`´\u2018\u2019\u201b\u02bc]")

        def _norm(s: str) -> str:
            return _punct_re.sub("'", (s or "").strip()).casefold()

        title_norm = _norm(title)
        # Strip trailing version qualifiers (Remaster, Live, Radio Edit, etc.) from a title
        # so "Everytime (Remastered)" and "Everytime" are treated as the same song,
        # but "Everytime [Remix]" is kept distinct  -  remixes are different recordings.
        _version_re = re.compile(
            r'[\s\(\[]+(?:remaster(?:ed)?|remastered \d{4}|\d{4} remaster|'
            r'radio edit|single (?:version|edit)|album (?:version|edit)|'
            r'original (?:version|mix)|mono|stereo|explicit|clean)([\s\)\]]+|$)',
            re.IGNORECASE
        )

        def _base_title(t: str) -> str:
            t = _version_re.sub("", t).strip()
            # Strip common promo/session suffixes so
            # "A Couple Minutes | A COLORS SHOW" matches "A Couple Minutes".
            t = re.sub(
                r'(?:\s*\|\s*|\s+)(?:a\s+colors?\s+show|colors?\s+show|'
                r'(?:official\s+)?(?:music\s+)?(?:video|audio)|'
                r'lyric(?:\s+video|s)?|visuali[sz]er|(?<!live\s)session)\s*$',
                '',
                t,
                flags=re.IGNORECASE,
            )
            return t.strip().casefold()

        title_base = _base_title(title)
        album_key = duplicate_album_key(album)

        # Albums whose names contain these keywords are covers/tributes/karaoke  - 
        # definitely not the same recording even if artist and title match.
        _covers_re = re.compile(
            r'\b(?:cover[s]?|tribute|karaoke|piano version|instrumental version|'
            r'made famous|in the style of|as made|acoustic version)\b',
            re.IGNORECASE
        )

        for song in songs:
            song_raw_title = (song.get("title") or "").strip()
            song_title_norm = _norm(song_raw_title)
            song_title_base = _base_title(song_raw_title)
            song_album = (song.get("album") or "")
            if album_key and duplicate_album_key(song_album) != album_key:
                continue

            # Reject covers/tribute/karaoke albums outright
            if _covers_re.search(song_album):
                continue

            # Track artist OR album artist matching is enough  -  requiring both breaks
            # tracks on compilations where albumArtist is "Various Artists".
            artist_match = not (artist or "").strip() or (
                artist_credits_match(artist, song.get("artist") or "")
                or artist_credits_match(
                    artist,
                    song.get("albumArtist") or song.get("artist") or "",
                )
            )

            # Exact title match always wins; also match if both titles share the same base
            # (e.g. we want "Everytime" and Navidrome has "Everytime (Remastered 2004)").
            # Remix/version titles in the search query must match exactly  -  they are distinct recordings.
            title_match = (song_title_norm == title_norm) or (song_title_base == title_base and title_base == title_norm)

            if title_match and artist_match:
                raw_path = song.get("path") or ""
                if raw_path.startswith("/"):
                    # Real path mode is on  -  absolute path we can actually use
                    return Path(raw_path)
                # Synthetic path (e.g. "Artist/Album/01-Track.mp3")  -  tells us the track
                # exists but is useless as a filesystem reference. Return a sentinel that is
                # truthy (so callers block re-downloads) but won't pass .exists() (so M3U
                # builders skip it rather than writing garbage into the playlist).
                return Path(title)

        return None

    except Exception:
        return None  # Never let a dupe check failure block a download


def check_lidarr_duplicate(
    artist: str,
    title: str,
    user_id: str | None = None,
    cache: dict | None = None,
    *,
    album: str = "",
) -> Optional[Path]:
    """Check if a track already exists in Lidarr via its REST API.

    Fetches the artist list, fuzzy-matches the requested artist, then checks
    their tracks for a title match with hasFile=True. When found, resolves the
    real file path via the trackfile endpoint so M3U entries can use it.

    ``cache`` is an optional caller-scoped dictionary. Batch reconciliation can
    reuse the expensive artist catalogue and per-artist track payloads without
    retaining credentials or stale Lidarr state globally.

    Returns the Path to the file if found, or None if not found / Lidarr is
    unconfigured / anything goes wrong.
    """
    lidarr_url = get_setting("lidarr_url", user_id=user_id)
    lidarr_api_key = get_setting("lidarr_api_key", user_id=user_id)

    if not (lidarr_url and lidarr_api_key):
        return None

    headers = {"X-Api-Key": lidarr_api_key}
    base = lidarr_url.rstrip("/")

    _punct_re = re.compile(r"[''`´\u2018\u2019\u201b\u02bc]")

    def _norm(s: str) -> str:
        return _punct_re.sub("'", (s or "").strip()).casefold()

    _version_re = re.compile(
        r'[\s\(\[]+(?:remaster(?:ed)?|remastered \d{4}|\d{4} remaster|'
        r'radio edit|single (?:version|edit)|album (?:version|edit)|'
        r'original (?:version|mix)|mono|stereo|explicit|clean)([\s\)\]]+|$)',
        re.IGNORECASE
    )

    def _base_title(t: str) -> str:
        return _version_re.sub("", t).strip().casefold()

    try:
        with httpx.Client(timeout=TIMEOUT_HTTP_REQUEST) as client:
            artists_cache_key = ("lidarr_artists", base, user_id)
            if cache is not None:
                cache_lock_key = ("lidarr_cache_lock", base, user_id)
                cache_lock = cache.setdefault(cache_lock_key, threading.Lock())
                with cache_lock:
                    if artists_cache_key in cache:
                        artists = cache[artists_cache_key]
                    else:
                        artists_resp = client.get(
                            f"{base}/api/v1/artist", headers=headers
                        )
                        if artists_resp.status_code != 200:
                            return None
                        artists = artists_resp.json()
                        cache[artists_cache_key] = artists
            else:
                artists_resp = client.get(f"{base}/api/v1/artist", headers=headers)
                if artists_resp.status_code != 200:
                    return None
                artists = artists_resp.json()

            artist_norm = _norm(artist)
            matched_artist = next(
                (
                    entry for entry in artists
                    if _norm(entry.get("artistName", "")) == artist_norm
                ),
                None,
            )
            if not matched_artist:
                compatible = [
                    (
                        artist_credit_match_score(
                            artist, entry.get("artistName", "")
                        ),
                        entry,
                    )
                    for entry in artists
                ]
                matched_artist = max(
                    compatible,
                    key=lambda item: item[0],
                    default=(0.0, None),
                )[1]
                if (
                    matched_artist is not None
                    and artist_credit_match_score(
                        artist, matched_artist.get("artistName", "")
                    ) <= 0
                ):
                    matched_artist = None

            if not matched_artist:
                return None

            artist_id = matched_artist["id"]
            payload_cache_key = ("lidarr_artist_payload", base, user_id, artist_id)
            if cache is not None and payload_cache_key in cache:
                tracks, trackfile_map = cache[payload_cache_key]
            else:
                # Trackfiles have the real paths; tracks tell us which
                # trackFileId matched.
                tracks_resp = client.get(
                    f"{base}/api/v1/track",
                    headers=headers,
                    params={"artistId": artist_id},
                )
                trackfiles_resp = client.get(
                    f"{base}/api/v1/trackfile",
                    headers=headers,
                    params={"artistId": artist_id},
                )
                if tracks_resp.status_code != 200:
                    return None

                tracks = tracks_resp.json()
                trackfile_map: dict[int, str] = {}
                if trackfiles_resp.status_code == 200:
                    for tf in trackfiles_resp.json():
                        if tf.get("path"):
                            trackfile_map[tf["id"]] = tf["path"]
                if cache is not None:
                    cache[payload_cache_key] = (tracks, trackfile_map)

            title_norm = _norm(title)
            title_base = _base_title(title)
            matches = []
            for track in tracks:
                raw = (track.get("title") or "").strip()
                if track.get("hasFile") and (
                    _norm(raw) == title_norm or (_base_title(raw) == title_base and title_base == title_norm)
                ):
                    matches.append(track)

            album_key = duplicate_album_key(album)
            if album_key and matches:
                albums_resp = client.get(f"{base}/api/v1/album", headers=headers, params={"artistId": artist_id})
                if albums_resp.status_code != 200:
                    return None
                album_ids = {
                    entry["id"] for entry in albums_resp.json()
                    if duplicate_album_key(entry.get("title") or "") == album_key
                }
                matches = [track for track in matches if track.get("albumId") in album_ids]

            for track in matches:
                raw_path = trackfile_map.get(track.get("trackFileId", -1), "")
                if raw_path.startswith("/"):
                    return Path(raw_path)
                # Lidarr knows it exists but path isn't on our filesystem  -  sentinel
                return Path(title)

        return None

    except Exception:
        return None  # Never let a dupe check failure block a download


def _copy_to_auto_import(final_file: Path | None, user_id: str | None = None) -> None:
    """Drop a copy of a freshly finished download into the auto-import folder (opt-in).

    Point auto_import_dir at a mounted macOS Music "Automatically Add to Music"
    folder and finished tracks import themselves, no clicking required. Copy, not
    move: Music consumes whatever lands in that folder, and the library copy stays
    put. The copy goes in under a dotfile name first so Music never grabs a
    half-written file, then gets renamed into view.
    """
    target_dir = get_setting("auto_import_dir", "", user_id=user_id).strip()
    if not target_dir:
        return
    if not final_file or not final_file.exists():
        return
    try:
        dest_dir = Path(target_dir)
        if not dest_dir.is_dir():
            print(f"Auto-import folder missing or not mounted, skipping copy: {target_dir}")
            return
        staging = dest_dir / f".{final_file.name}.importing"
        shutil.copy2(final_file, staging)
        staging.replace(dest_dir / final_file.name)
        print(f"Auto-import: copied {final_file.name} to {target_dir}")
    except Exception as e:
        print(f"Auto-import copy failed for {final_file}: {e}")


def jellyfin_auth_headers(api_key: str) -> dict[str, str]:
    """Build Jellyfin's supported authorization header for API tokens."""
    return {"Authorization": f'MediaBrowser Token="{api_key}"'}


def trigger_jellyfin_scan(user_id: str | None = None):
    """Trigger a Jellyfin library scan via API"""
    jellyfin_url = get_setting("jellyfin_url", user_id=user_id)
    jellyfin_api_key = get_setting("jellyfin_api_key", user_id=user_id)

    if not (jellyfin_url and jellyfin_api_key):
        return

    try:
        with httpx.Client(timeout=TIMEOUT_HTTP_REQUEST) as client:
            client.post(
                f"{jellyfin_url}/Library/Refresh",
                headers=jellyfin_auth_headers(jellyfin_api_key)
            )
    except Exception:
        pass  # Non-critical, scan will happen on schedule anyway


def trigger_plex_scan(user_id: str | None = None):
    """Trigger a Plex library scan via API.

    Unlike Navidrome/Jellyfin, Plex refreshes are scoped to a library section
    rather than the whole server, so we ask it which sections exist and
    refresh every one tagged "artist" (i.e. a music library).
    """
    plex_url = get_setting("plex_url", user_id=user_id)
    plex_token = get_setting("plex_token", user_id=user_id)

    if not (plex_url and plex_token):
        return

    try:
        headers = {"X-Plex-Token": plex_token, "Accept": "application/json"}
        with httpx.Client(timeout=TIMEOUT_HTTP_REQUEST) as client:
            sections_resp = client.get(f"{plex_url}/library/sections", headers=headers)
            sections = sections_resp.json().get("MediaContainer", {}).get("Directory", [])
            for section in sections:
                if section.get("type") == "artist":
                    client.get(f"{plex_url}/library/sections/{section['key']}/refresh", headers=headers)
    except Exception:
        pass  # Non-critical, scan will happen on schedule anyway
