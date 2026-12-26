"""
MusicGrabber - YouTube playlists and YouTube Music library browsing

Read with yt-dlp's flat-playlist listing, which also hands back each track's
original video ID, aligned with the tracks. Pasted YouTube Music album links use
the same yt-dlp call. The Bulk Import library picker reads the signed-in YouTube
Music library and its track previews with ytmusicapi.
"""

import json
import re
import time
from contextlib import contextmanager

from fastapi import HTTPException

from core.constants import TIMEOUT_YTDLP_PLAYLIST
from core.settings import get_setting, get_user_settings
from core.utils import extract_artist_title
from platforms.base import Platform, PlaylistRead, length_item, with_details
from toolkit.scoring import positive_seconds
from toolkit.ytdlp import (
    _ytdlp_base_args,
    classify_ytdlp_failure,
    is_personalised_youtube_playlist,
    resolve_cookie_file,
    run_ytdlp_with_retries,
    youtube_playlist_link,
)

# YouTube's auto-generated album playlists are the ones prefixed OLAK5uy_, on
# either the music. or www. host. That prefix is the whole signal: an ordinary
# user playlist (PL...) or a mix (RD...) is not an album and must not be
# treated as one. Album *browse* URLs (music.youtube.com/browse/MPREb_...) are
# not matched, because yt-dlp cannot read that shape.
_ALBUM_RE = re.compile(
    r'^https?://(?:music|www)\.youtube\.com/(?:playlist|watch)\?'
    r'(?:[^#]*&)?list=(OLAK5uy_[A-Za-z0-9_-]+)(?:[&#].*)?$',
    re.IGNORECASE,
)
_LIBRARY_PLAYLIST_ID = re.compile(r"[A-Za-z0-9_-]{2,128}")
_LIBRARY_AUTH_ERROR = (
    "YouTube Music could not verify your account. Export fresh cookies from "
    "music.youtube.com while signed into the account you want, then upload them in Settings."
)


def _match_playlist(url: str) -> str | None:
    link = youtube_playlist_link(url)
    return link.playlist_id if link else None


def _read_playlist(url: str, user_id: str | None) -> PlaylistRead:
    # Use yt-dlp to get playlist info
    # Checked here as well as when the link is matched: a watched playlist's
    # saved link comes straight here on every refresh.
    link = youtube_playlist_link(url)
    if not link:
        raise HTTPException(status_code=400, detail="That is not a YouTube playlist link")
    playlist_id = link.playlist_id

    # Mix/Radio playlists (RD prefix) only work when seeded with the original video  - 
    # YouTube refuses the bare /playlist?list=RD... form. Personalised playlists keep
    # their own host too, music.youtube.com and all, because rewriting them to
    # www.youtube.com is one more way to lose the account context. Either way the
    # address is rebuilt from checked parts, never the text that was pasted.
    personalised = is_personalised_youtube_playlist("", playlist_id)
    if playlist_id.startswith("RD") or personalised:
        ytdlp_url = link.url
    else:
        ytdlp_url = f"https://www.youtube.com/playlist?list={playlist_id}"

    # An account-personalised playlist has no meaningful anonymous answer: YouTube
    # will happily hand back somebody else's recommendations with a straight face.
    # Refuse to guess rather than quietly importing a stranger's taste.
    if personalised and not resolve_cookie_file(user_id, allow_global_fallback=False):
        raise HTTPException(
            status_code=401,
            detail=(
                "This is a personalised YouTube Music playlist and needs your YouTube "
                "cookies to enumerate. Add them in Settings, then refresh."
            ),
        )

    info_cmd = [
        "yt-dlp",
        *_ytdlp_base_args(user_id=user_id, require_cookies=personalised),
        "--dump-json",
        "--flat-playlist",
        "--no-warnings",
        "--", ytdlp_url,
    ]

    result, timed_out = run_ytdlp_with_retries(
        info_cmd,
        TIMEOUT_YTDLP_PLAYLIST,
        # Never drop cookies and retry anonymously for a personalised playlist.
        # A cookieless retry "succeeds", which is the whole problem: we would
        # enqueue generic recommendations and mark them as the user's playlist.
        allow_cookie_fallback=not personalised,
        operation=f"YouTube playlist metadata lookup for {playlist_id}",
    )
    if timed_out:
        raise HTTPException(status_code=504, detail="Timeout fetching YouTube playlist")

    if result is None or result.returncode != 0:
        # A bad/missing/private playlist is the caller's mistake (404), not an
        # upstream gateway failure (502). yt-dlp tells us which in stderr: a
        # dud or malformed list id makes YouTube's API answer "400 Bad
        # Request", a deleted/private one says so outright. Anything else
        # (timeouts, transient network) stays a 502.
        stderr = result.stderr if result is not None else ""
        stderr_lc = stderr.lower()
        # Personalised playlists are the one case where "private" and friends
        # mean "your session was not accepted", not "this playlist is gone".
        # Say so plainly instead of sending the user off to check a URL that
        # is perfectly fine.
        if personalised:
            raise HTTPException(
                status_code=401,
                detail=(
                    "YouTube would not enumerate this personalised playlist with your "
                    "cookies. They may have expired or belong to a different account; "
                    "re-export them in Settings. Nothing has been queued or changed."
                ),
            )
        client_error_signs = (
            "does not exist", "unavailable", "private", "has been removed",
            "this playlist does not exist or is private",
            "http error 400", "bad request",
            "not a valid url", "incomplete youtube id",
        )
        if (
            classify_ytdlp_failure(stderr) == "missing"
            or any(s in stderr_lc for s in client_error_signs)
        ):
            raise HTTPException(status_code=404, detail="YouTube playlist not found (it may have been deleted, made private, or the URL is wrong)")
        raise HTTPException(status_code=502, detail="Failed to fetch YouTube playlist")

    tracks = []
    original_video_ids = []
    items = []
    playlist_name = "YouTube Playlist"

    for line in result.stdout.strip().split('\n'):
        if not line:
            continue
        try:
            data = json.loads(line)
            # First entry often has playlist title
            if data.get("playlist_title") and playlist_name == "YouTube Playlist":
                playlist_name = data["playlist_title"]

            if data.get("id"):
                title = data.get("title", "Unknown")
                channel = data.get("channel", data.get("uploader", "Unknown"))
                artist, clean_title_val = extract_artist_title(title, channel)
                tracks.append((artist, clean_title_val))
                original_video_ids.append(data["id"])
                # Flat entries carry the video's length in seconds, when YouTube
                # bothers to say; a missing one is just None.
                items.append(length_item(artist, clean_title_val, positive_seconds(data.get("duration"))))
        except json.JSONDecodeError:
            continue

    if not tracks:
        raise HTTPException(status_code=422, detail="No tracks found in YouTube playlist")

    return with_details(PlaylistRead(tracks, playlist_name, None, original_video_ids), items)


def _name_album(playlist_id: str) -> dict:
    """Read a YouTube Music OLAK5uy_ album playlist's title and credited artist.

    The playlist title is the album name on these auto-generated lists. The
    artist comes from the first entry's uploader, which on an album playlist is
    the artist's (usually "- Topic") channel rather than a random uploader.
    """
    artist, album = None, None
    try:
        cmd = [
            "yt-dlp",
            *_ytdlp_base_args(),
            "--dump-single-json",
            "--flat-playlist",
            "--no-warnings",
            "--", f"https://music.youtube.com/playlist?list={playlist_id}",
        ]
        result, timed_out = run_ytdlp_with_retries(
            cmd,
            TIMEOUT_YTDLP_PLAYLIST,
            operation=f"YouTube album metadata lookup for {playlist_id}",
        )
        if not timed_out and result is not None and result.returncode == 0:
            data = json.loads(result.stdout)
            album = (data.get("title") or "").strip() or None
            entries = data.get("entries") or []
            if entries:
                first = entries[0] or {}
                artist = (first.get("uploader") or first.get("channel") or "").strip() or None
            # "Album - Topic" channels are YouTube's own plumbing, not a credit.
            if artist:
                artist = re.sub(r'\s*-\s*Topic$', '', artist).strip() or None
    except Exception as exc:
        print(f"YouTube album lookup failed for {playlist_id}: {exc}")

    return {"id": playlist_id, "artist": artist, "album": album}


def _parse_album(url: str) -> dict | None:
    found = _ALBUM_RE.match(url)
    return _name_album(found.group(1)) if found else None


def _library_cookie_header(user_id: str | None) -> str:
    # YOUTUBE_COOKIES can override every user's yt-dlp cookies. A private
    # library must only use the current account's own upload in multi-user mode.
    if user_id is None:
        saved = get_setting("youtube_cookies", "")
    else:
        saved = get_user_settings(user_id).get("youtube_cookies") or ""
    if not saved.strip():
        raise HTTPException(422, "Upload your own YouTube cookies in Settings to browse your library.")

    now = time.time()
    cookies = {}
    for line in saved.splitlines():
        fields = line.removeprefix("#HttpOnly_").split("\t")
        if len(fields) != 7:
            continue
        domain, subdomains, path, _, expires, name, value = fields
        if path != "/" or not (
            domain.lstrip(".").lower() == "music.youtube.com"
            or (domain.lower() == ".youtube.com" and subdomains.upper() == "TRUE")
        ):
            continue
        if not expires.isascii() or not expires.isdecimal() or len(expires) > 15:
            continue
        if int(expires) and int(expires) <= now:
            continue
        if re.fullmatch(r"[A-Za-z0-9_!#$%&'*+.^`|~-]+", name) and re.fullmatch(r"[!-~]*", value) and ";" not in value:
            # Prefer host-specific cookies when both domains have the same name.
            if domain.lower() != ".youtube.com" or name not in cookies:
                cookies[name] = value
    if not cookies.get("__Secure-3PAPISID"):
        raise HTTPException(422, _LIBRARY_AUTH_ERROR)
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


@contextmanager
def _library_client(user_id: str | None):
    cookie_header = _library_cookie_header(user_id)
    try:
        from requests import Session, Timeout
        from ytmusicapi import YTMusic
        from ytmusicapi.exceptions import YTMusicServerError, YTMusicUserError
    except ImportError:
        raise HTTPException(503, "YouTube Music library browsing is unavailable in this build.") from None

    with Session() as session:
        send_request = session.request
        deadline = time.monotonic() + TIMEOUT_YTDLP_PLAYLIST

        def request(*args, **kwargs):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Timeout()
            kwargs.update(timeout=min(15, remaining), allow_redirects=False)
            return send_request(*args, **kwargs)

        # ytmusicapi's browser client derives fresh authorisation from the cookie.
        session.request = request
        try:
            client = YTMusic(auth={
                "accept": "*/*",
                "authorization": "SAPISIDHASH",
                "content-type": "application/json",
                "cookie": cookie_header,
                "origin": "https://music.youtube.com",
                "x-origin": "https://music.youtube.com",
            }, requests_session=session)
            try:
                account = client.get_account_info()
            except (KeyError, IndexError):
                raise HTTPException(422, _LIBRARY_AUTH_ERROR) from None
            if not account.get("accountName"):
                raise HTTPException(422, _LIBRARY_AUTH_ERROR)
            yield client, account
        except HTTPException:
            raise
        except Timeout:
            raise HTTPException(504, "YouTube Music took too long to respond. Try again.") from None
        except (YTMusicUserError, YTMusicServerError) as exc:
            if isinstance(exc, YTMusicUserError) or re.match(r"Server returned HTTP (401|403)\b", str(exc)):
                raise HTTPException(422, _LIBRARY_AUTH_ERROR) from None
            raise HTTPException(502, "YouTube Music could not read this library item. Try again.") from None
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            raise HTTPException(502, "YouTube Music returned an unreadable response. Try again.") from None


def _read_library(user_id: str | None) -> dict:
    with _library_client(user_id) as (client, account):
        playlists = {"LM": "Liked Music", "saved-songs": "Saved songs"}
        for item in client.get_library_playlists(limit=None):
            playlist_id = item.get("playlistId") or ""
            if item.get("title") and _LIBRARY_PLAYLIST_ID.fullmatch(playlist_id) and playlist_id != "SE":
                playlists.setdefault(playlist_id, item["title"])
        albums = [
            {
                "id": item["browseId"],
                "title": item["title"],
                "artist": next((artist["name"] for artist in item.get("artists") or [] if artist.get("name")), ""),
            }
            for item in client.get_library_albums(limit=None)
            if item.get("browseId") and item.get("title")
        ]
    return {
        "account": {"name": account["accountName"], "handle": account.get("channelHandle")},
        "playlists": [{"id": playlist_id, "title": title} for playlist_id, title in playlists.items()],
        "albums": albums,
    }


def _read_library_tracks(playlist_id: str, user_id: str | None) -> PlaylistRead:
    if not _LIBRARY_PLAYLIST_ID.fullmatch(playlist_id):
        raise HTTPException(400, "Invalid YouTube Music playlist ID.")
    with _library_client(user_id) as (client, _):
        if playlist_id == "saved-songs":
            playlist = {"title": "Saved songs", "tracks": client.get_library_songs(limit=None)}
        else:
            playlist = client.get_playlist(playlist_id, limit=None)

    tracks, items, video_ids = [], [], []
    for entry in playlist["tracks"]:
        video_id = entry.get("videoId")
        title = " ".join((entry.get("title") or "").split())
        if not video_id or not title or entry.get("isAvailable") is False:
            continue
        artists = ", ".join(" ".join(artist["name"].split()) for artist in entry.get("artists") or [] if artist.get("name"))
        tracks.append((artists or "Unknown", title))
        items.append(length_item(artists or "Unknown", title, positive_seconds(entry.get("duration_seconds"))))
        video_ids.append(video_id)
    if not tracks:
        raise HTTPException(422, "No available tracks were found in this YouTube Music list.")
    name = "Liked Music" if playlist_id == "LM" else playlist.get("title") or "YouTube Music"
    skipped = len(playlist["tracks"]) - len(tracks)
    warning = f"Skipped {skipped} unavailable or unidentified tracks." if skipped else None
    return with_details(PlaylistRead(tracks, name, warning, video_ids), items)


PLATFORMS = (
    Platform(
        "youtube", match_playlist=_match_playlist, read_playlist=_read_playlist, parse_album=_parse_album,
        read_library=_read_library, read_library_tracks=_read_library_tracks,
    ),
)
