"""
MusicGrabber - Player routes

The Webamp player: its page, the library as it sees it (folders, search, M3U
playlists), and the stream and cover art its <audio> element and the lock
screen point at.

It only knows the library index. Anything the index does not hold is not ours
to stream, which is what keeps /api/player/stream from being a polite way to
read any file on the box.
"""

import base64
import hashlib
import json
import mimetypes
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from core.constants import LIBRARY_AUDIO_EXTENSIONS, LYRIC_MIN_WORDS, MUSIC_DIR
from core.middleware import CONTENT_SECURITY_POLICY
from core.paths import clean_relative
from core.settings import get_setting, get_setting_bool
from core.utils import authoritative_audio_file, set_file_permissions
from core.models import (
    CastLinkRequest, PlayedRequest, PlaylistAddRequest, QueuePlaylistRequest, ResumeRequest, SavedCheckRequest,
    SimilarMixRequest, TrackRepairChoice, TrackRepairSearch,
)
from library import cast_links, library_index, lyrics_index, play_history, player_transcode, playlist_files, playlist_snapshots, resume, scrobbles, similar_mixes, track_repair, winamp_skins
from metadata import lyrics as lyrics_fetch
from metadata.tags import read_embedded_cover
from routes.basic import _static_cache_bust, page_shell
from core.db import db_conn
from routes.common import _AUDIO_MIME_TYPES, _forbid_peons, _request_root_path, _user_scope


router = APIRouter()

# Milkdrop compiles its presets to WebAssembly, which the app-wide policy does
# not allow. 'wasm-unsafe-eval' permits WebAssembly compilation and nothing
# else: no eval(), no new Function(). Only the player pages get it. The middleware
# sets the usual policy with setdefault, so a header set here stands.
# The Native player also installs as an app: its service worker and manifest
# are refused by default-src 'none' unless named, and both come from here alone.
PLAYER_CSP = CONTENT_SECURITY_POLICY.replace(
    "script-src 'self';", "script-src 'self' 'wasm-unsafe-eval';", 1,
) + "; worker-src 'self'; manifest-src 'self'"

# The pages' import map is inline, and the policy allows no inline script. It
# names this build's module addresses, so it changes with every release and
# root path: it is allowed by its own hash, worked out as the page goes out.
_IMPORT_MAP = re.compile(rb'<script type="importmap">(.*?)</script>', re.DOTALL)


def _player_page(request: Request, name: str) -> HTMLResponse:
    page = page_shell(request, name)
    hashes = "".join(
        f" 'sha256-{base64.b64encode(hashlib.sha256(found).digest()).decode()}'"
        for found in _IMPORT_MAP.findall(page.body)
    )
    policy = PLAYER_CSP.replace("script-src 'self'", f"script-src 'self'{hashes}", 1)
    if name == "player2.html":
        policy = policy.replace("img-src 'self' https: data:;", "img-src 'self' https: data: blob:;", 1)
    page.headers["Content-Security-Policy"] = policy
    return page


# A folder of everything plays well enough; a folder of 21,000 things is a
# request to make Webamp's playlist window cry. Enough for any album or playlist
# folder, and the response says when it stopped short. The native player's queue
# holds the same number and no more (MAX_QUEUE in static/js/player-queue.mjs),
# and a test keeps the two in step.
FOLDER_TRACK_LIMIT = 500
# Keep accepting larger M3U exports from existing API clients.
PLAYLIST_EXPORT_LIMIT = 2000
SEARCH_LIMIT = 200

_COVER_NAMES = ("cover", "folder", "front", "album")
_COVER_EXTS = (".jpg", ".jpeg", ".png", ".webp")


def _music_root(user_id: str | None) -> Path:
    return Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))


def _clean_rel(value: str, *, allow_empty: bool = False) -> str:
    """A client-supplied path beneath the music folder, or a 400.

    Lookups are exact matches against the index, so this is belt and braces:
    no '..', no '.', no empty segments, no NUL.
    """
    try:
        rel = clean_relative(value, strict=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path")
    if not rel and not allow_empty:
        raise HTTPException(status_code=400, detail="No path given")
    return rel


def _indexed_file(user_id: str | None, path: str) -> Path:
    """The file a player request names, provided the index holds it for this user."""
    rel = _clean_rel(path)
    root = _music_root(user_id)
    if rel not in library_index.tracks_by_path(root, [rel]):
        raise HTTPException(status_code=404, detail="Not in the library index")
    # The same guard as every other route that serves a file: a regular file,
    # not a symlink swapped in since the index last looked, inside the root.
    full = authoritative_audio_file(str(root / rel), user_id=user_id, extensions=LIBRARY_AUDIO_EXTENSIONS)
    if not full:
        raise HTTPException(status_code=404, detail="File not found on disk")
    return full


# Peons may look at playlists and play them, but not write to them: the
# Playlists folder is often shared, and that rope stays coiled.
_NO_PLAYLISTS = "Saving playlists is not available to this account"


# =============================================================================
# The page
# =============================================================================

@router.get("/player", response_class=HTMLResponse)
def player_page(request: Request):
    """The player page. Public like '/', since it is a shell: every byte of the
    library behind it still asks for a login."""
    return _player_page(request, "player.html")


@router.get("/player2", response_class=HTMLResponse)
def native_player_page(request: Request):
    """The native player, sharing the library, stream, and Milkdrop policy."""
    return _player_page(request, "player2.html")


# =============================================================================
# The native player as an installable app: its manifest and service worker
# =============================================================================
#
# Both are public, like the page: a browser fetches them with no say over
# headers, and neither holds anything but addresses of public static files.
# The worker is served from the root, not /static, so it may control /player2
# without a Service-Worker-Allowed header.

_ASSET_REF = re.compile(r'(?:href|src)="([^"]+)"')
_CSS_URL = re.compile(r"""url\(\s*['"]?([^'")]+?)['"]?\s*\)""")


def _shell_assets(page: bytes, root: str) -> list[str]:
    """Every file the native player's page needs to open with no network.

    Worked out from the page as it goes out, its import map, and the url()s in
    its stylesheets, so a new module or font cannot be left off a hand-kept
    list. A stylesheet naming a file that is not on disk (Font Awesome's
    unused brands font, say) is skipped rather than failing the install.
    Butterchurn is not here: it is cached the first time Milkdrop is chosen.
    """
    import posixpath

    refs = _ASSET_REF.findall(page.decode("utf-8"))
    for block in _IMPORT_MAP.findall(page):
        refs.extend(json.loads(block).get("imports", {}).values())
    prefix = f"{root}/static/"
    found = [f"{root}/player2"]
    for ref in refs:
        if not ref.startswith(prefix):
            continue  # the home link, the manifest, anything not a static file
        found.append(ref)
        rel = ref[len(prefix):].split("?")[0]
        if not rel.endswith(".css"):
            continue
        sheet = Path("static", rel)
        try:
            text = sheet.read_text(encoding="utf-8")
        except OSError:
            continue
        for target in _CSS_URL.findall(text):
            target = target.strip().split("?")[0].split("#")[0]
            if not target or target.startswith(("data:", "http:", "https:", "/")):
                continue
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(rel), target))
            if not resolved.startswith("..") and Path("static", resolved).is_file():
                found.append(f"{prefix}{resolved}")
    return list(dict.fromkeys(found))


@router.get("/player2.webmanifest", include_in_schema=False)
def native_player_manifest(request: Request):
    """What a phone needs to put the native player on its home screen."""
    root = _request_root_path(request)
    icons = f"{root}/static/icons"
    manifest = {
        "id": f"{root}/player2",
        "name": "MusicGrabber Player",
        "short_name": "MG Player",
        "description": "Your MusicGrabber library, in your pocket, with or without a signal.",
        "start_url": f"{root}/player2",
        "scope": f"{root}/player2",
        "display": "standalone",
        "background_color": "#0a0a0b",
        "theme_color": "#0a0a0b",
        "categories": ["music"],
        "icons": [
            {"src": f"{icons}/pwa-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": f"{icons}/pwa-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": f"{icons}/pwa-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    return JSONResponse(manifest, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


@router.get("/player2-sw.js", include_in_schema=False)
def native_player_worker(request: Request):
    """The native player's service worker, with this build's shell in it.

    The rendered shell contributes to the build stamp so an HTML-only change
    also gives the browser a new worker to install.
    """
    root = _request_root_path(request)
    page = page_shell(request, "player2.html").body
    stamp = f"{_static_cache_bust()}-{hashlib.sha256(page).hexdigest()[:12]}"
    template = Path("static", "player2-sw.js").read_text(encoding="utf-8")
    body = (template
            .replace("__PRECACHE__", json.dumps(_shell_assets(page, root)))
            .replace("__ROOT_PATH__", json.dumps(root))
            .replace("__CACHE_BUST__", stamp))
    return Response(content=body, media_type="text/javascript", headers={"Cache-Control": "no-cache"})


# =============================================================================
# The library, as the player sees it
# =============================================================================

# The last not-ready state logged per root, so a player retrying every ten
# seconds does not write the same line to the log six times a minute.
_logged_not_ready: dict[str, str] = {}


def _index_not_ready(root: Path, **empty) -> dict:
    """What the player gets when the index cannot answer: why, and how far along.

    `index_ready` stays for existing clients. The player also shows
    `index_state` and `index_files`.
    """
    status = library_index.player_root_state(root)
    state = status["state"]
    if state == "ready":
        # A published index that still could not answer was busy or broken
        # just now, not building. The lookup itself logged the exception.
        state = "unavailable"
    elif state == "waiting":
        library_index.start_first_scan(root)
    if _logged_not_ready.get(str(root)) != state:
        _logged_not_ready[str(root)] = state
        print(f"Player: library index for {root} is not ready ({state}, {status['files']} files indexed)")
    return {"index_ready": False, "index_state": state, "index_files": status["files"], **empty}


@router.get("/api/player/browse")
def browse(http_request: Request, folder: str = "", all: bool = False):
    """One folder of the library: its subfolders and the tracks directly in it.

    With all=1, every track in it and below instead, for "play this folder".
    """
    rel = _clean_rel(folder, allow_empty=True)
    root = _music_root(http_request.state.user_id)
    tracks = library_index.tracks_under(root, rel)
    if tracks is None:
        return _index_not_ready(root, folder=rel, folders=[], tracks=[])

    if all:
        return {
            "index_ready": True, "folder": rel, "folders": [],
            "tracks": tracks[:FOLDER_TRACK_LIMIT],
            "truncated": len(tracks) > FOLDER_TRACK_LIMIT,
        }

    prefix = f"{rel}/" if rel else ""
    counts: dict[str, int] = {}
    here = []
    for track in tracks:
        head, sep, _rest = track["path"][len(prefix):].partition("/")
        if sep:
            counts[head] = counts.get(head, 0) + 1
        else:
            here.append(track)
    folders = [
        {"name": name, "path": f"{prefix}{name}", "tracks": count}
        for name, count in sorted(counts.items(), key=lambda item: item[0].casefold())
    ]
    return {"index_ready": True, "folder": rel, "folders": folders, "tracks": here}


@router.get("/api/player/artists")
def artists(http_request: Request):
    """Every artist in the tags, with track and album counts."""
    root = _music_root(http_request.state.user_id)
    found = library_index.artists(root)
    if found is None:
        return _index_not_ready(root, artists=[])
    return {"index_ready": True, "artists": found}


@router.get("/api/player/artist")
def artist(http_request: Request, key: str = ""):
    """One artist's tracks, album by album; loose tracks come last."""
    if not key.strip():
        raise HTTPException(status_code=400, detail="No artist given")
    root = _music_root(http_request.state.user_id)
    tracks = library_index.tracks_by_artist(root, key)
    if tracks is None:
        return _index_not_ready(root, tracks=[])
    return {"index_ready": True, "tracks": tracks[:FOLDER_TRACK_LIMIT], "truncated": len(tracks) > FOLDER_TRACK_LIMIT}


@router.get("/api/player/albums")
def album_list(http_request: Request):
    """Every album in the library: one folder's files naming the same album."""
    root = _music_root(http_request.state.user_id)
    found = library_index.albums(root)
    if found is None:
        return _index_not_ready(root, albums=[])
    return {"index_ready": True, "albums": found}


@router.get("/api/player/album")
def album_tracks(http_request: Request, folder: str = "", album: str = "", release: str = ""):
    """One album's tracks in disc and track order, by the folder, name, and release the list gave."""
    if not album.strip():
        raise HTTPException(status_code=400, detail="No album given")
    rel = _clean_rel(folder, allow_empty=True)
    root = _music_root(http_request.state.user_id)
    tracks = library_index.album_tracks(root, rel, album, release)
    if tracks is None:
        return _index_not_ready(root, tracks=[])
    if not tracks:
        raise HTTPException(status_code=404, detail="No such album in the library index")
    return {"index_ready": True, "tracks": tracks[:FOLDER_TRACK_LIMIT], "truncated": len(tracks) > FOLDER_TRACK_LIMIT}


@router.get("/api/player/search")
def search(http_request: Request, q: str = "", limit: int = 100):
    """Tracks whose tags or path contain every word of q."""
    root = _music_root(http_request.state.user_id)
    found = library_index.search_tracks(root, q, limit=max(1, min(limit, SEARCH_LIMIT)))
    if found is None:
        return _index_not_ready(root, tracks=[])
    return {"index_ready": True, "tracks": found}


@router.get("/api/player/lyrics")
def search_lyrics(http_request: Request, q: str = "", limit: int = 20):
    """Tracks whose .lrc holds this line, each with the line that matched.

    The player asks on every pause in typing, so a short query is an empty
    answer rather than a 400: three words is where a line stops matching half
    the library. Library only; the main app's lyric search also asks YouTube.
    """
    line = " ".join((q or "").split())[:200]
    if len(lyrics_index.words(line)) < LYRIC_MIN_WORDS:
        return {"index_ready": True, "tracks": []}
    found = lyrics_index.search(_music_root(http_request.state.user_id), line, limit=max(1, min(limit, 50)))
    if found is None:
        return {"index_ready": False, "tracks": []}
    return {"index_ready": True, "tracks": found}


@router.get("/api/player/track")
def track(http_request: Request, path: str = ""):
    """One indexed track by its path: how the main app hands the player a song."""
    rel = _clean_rel(path)
    found = library_index.tracks_by_path(_music_root(http_request.state.user_id), [rel], better=True).get(rel)
    if not found:
        raise HTTPException(status_code=404, detail="That track is not in the library index")
    return {"track": found}


@router.get("/api/player/track/lyrics")
def track_lyrics(http_request: Request, response: Response, path: str = ""):
    """The local transcript and any line timings for one indexed track."""
    user_id = http_request.state.user_id
    full = _indexed_file(user_id, path)
    sidecar = authoritative_audio_file(str(full.with_suffix(".lrc")), user_id, extensions={".lrc"})
    response.headers["Cache-Control"] = "private, no-store"
    root = _music_root(user_id)
    found = lyrics_index.for_playback(root, full, sidecar)
    if found is None:
        found = _fetch_missing_lyrics(root, full)
    return {"lyrics": found}


# Tracks LRClib had nothing for, so reopening the panel does not ask again.
_LRCLIB_MISSES: dict[str, float] = {}
_LRCLIB_MISS_SECONDS = 6 * 3600
_LRCLIB_MISS_LIMIT = 5000


def _fetch_missing_lyrics(root: Path, full: Path) -> dict | None:
    """Ask LRClib for a track with no lyrics at all, keeping what it finds as the sidecar.

    Only when there is no .lrc of any kind, a symlink included, so nothing a
    person put there is overwritten and nothing is written through a link.
    """
    if not get_setting_bool("enable_lyrics", True):
        return None
    lrc = full.with_suffix(".lrc")
    key = str(full)
    if os.path.lexists(lrc) or time.monotonic() < _LRCLIB_MISSES.get(key, 0):
        return None
    rel = str(full.relative_to(root))
    track = library_index.tracks_by_path(root, [rel]).get(rel) or {}
    artist, title = track.get("artist") or "", track.get("title") or ""
    raw = lyrics_fetch.fetch_lyrics(artist, title) if artist and title else None
    found = lyrics_index.display_lyrics(raw, "lrclib")
    if not found:
        if len(_LRCLIB_MISSES) >= _LRCLIB_MISS_LIMIT:
            _LRCLIB_MISSES.clear()
        _LRCLIB_MISSES[key] = time.monotonic() + _LRCLIB_MISS_SECONDS
        return None
    try:
        fd = os.open(lrc, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw)
        set_file_permissions(lrc)
    except OSError as exc:
        # A read-only library still gets the lyrics, just not a copy of them.
        print(f"Could not save lyrics beside {rel}: {exc}")
    return found


@router.get("/api/player/playlists")
def playlists(http_request: Request):
    """The M3U files the player can load: the same ones the M3U editor lists."""
    try:
        found = playlist_files.list_playlists(http_request.state.user_id)
    except playlist_files.PlaylistFileError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    earlier = playlist_snapshots.counts(http_request.state.user_id)
    return {"playlists": [
        {"path": p["path"], "name": p["name"], "folder": p["folder"],
         "entries": p["entries"], "missing": p["missing"], "watched": p["watched"],
         "editable": p["editable"],
         "versions": earlier.get(p["path"], 0)}
        for p in found
    ]}


@router.get("/api/player/playlist-versions")
def playlist_versions(http_request: Request, path: str = ""):
    """Earlier versions of a watched playlist's M3U, newest first: when each was
    kept and how many tracks it had (library/playlist_snapshots.py)."""
    return {"versions": playlist_snapshots.versions(http_request.state.user_id, path.strip().lstrip("/"))}


@router.get("/api/player/playlist-versions/{snapshot_id}")
def playlist_version(snapshot_id: int, http_request: Request):
    """One earlier version as playable tracks, in its order. Files that have
    since left the library are counted, not guessed at."""
    user_id = http_request.state.user_id
    found = playlist_snapshots.get(user_id, snapshot_id)
    if not found:
        raise HTTPException(status_code=404, detail="That earlier version is not there any more")
    indexed = library_index.tracks_by_path(_music_root(user_id), set(found["paths"]), better=True)
    tracks = [indexed[rel] for rel in found["paths"] if rel in indexed]
    return {"name": found["name"], "taken_at": found["taken_at"],
            "tracks": tracks, "skipped": len(found["paths"]) - len(tracks)}


@router.get("/api/player/playlist")
def playlist(http_request: Request, path: str = ""):
    """One M3U as playable tracks, in its order. Entries the index does not
    hold (missing, external, or simply not indexed yet) are left out and counted."""
    user_id = http_request.state.user_id
    try:
        data = playlist_files.read_playlist(user_id, path)
    except playlist_files.PlaylistFileError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)

    root = _music_root(user_id)
    wanted = []
    for entry in data["entries"]:
        rel = None
        if entry["state"] == "ok" and entry["path"]:
            try:
                rel = Path(entry["path"]).relative_to(root).as_posix()
            except ValueError:
                rel = None
        wanted.append(rel)
    indexed = library_index.tracks_by_path(root, [rel for rel in wanted if rel], better=True)
    tracks = [indexed[rel] for rel in wanted if rel and rel in indexed]
    return {
        "name": data["name"], "path": data["path"],
        "tracks": tracks, "skipped": len(wanted) - len(tracks),
    }


@router.post("/api/player/similar-mixes")
def create_similar_mix(body: SimilarMixRequest, http_request: Request):
    user_id = http_request.state.user_id
    seed = _clean_rel(body.seed_path)
    peon = http_request.state.user.get("role") == "peon"
    try:
        return similar_mixes.create(
            user_id, _music_root(user_id), seed, body.request_id,
            write_playlist=not peon and body.save_playlist,
            acquire=not peon and get_setting_bool("mix_find_new_music", True, user_id=user_id),
        )
    except similar_mixes.MixError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e


@router.get("/api/player/similar-mixes/{mix_id}")
def similar_mix(mix_id: str, http_request: Request):
    user_id = http_request.state.user_id
    try:
        return similar_mixes.get(user_id, _music_root(user_id), mix_id)
    except similar_mixes.MixError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e


def _repair_call(request, action, *args, repair_id=None):
    _forbid_peons(request, "Fix this track is not available to this account")
    user = request.state.user_id
    root = _music_root(user)
    try:
        if repair_id is not None:
            return action(track_repair.get(user, root, repair_id), *args)
        path, query = args
        return action(user, root, _indexed_file(user, path), query)
    except track_repair.RepairError as error:
        raise HTTPException(status_code=error.status, detail=str(error)) from error


@router.post("/api/player/track-repairs")
def search_track_repair(body: TrackRepairSearch, request: Request):
    return _repair_call(request, track_repair.search, body.path, body.query)


@router.post("/api/player/track-repairs/{repair_id}/stage", status_code=202)
def stage_track_repair(repair_id: str, body: TrackRepairChoice, request: Request):
    return _repair_call(request, track_repair.stage, body.index, repair_id=repair_id)


@router.get("/api/player/track-repairs/{repair_id}")
def track_repair_state(repair_id: str, request: Request):
    return _repair_call(request, track_repair.state, repair_id=repair_id)


@router.get("/api/player/track-repairs/{repair_id}/clip/{side}")
def track_repair_clip(repair_id: str, side: str, request: Request, at: float = Query(0, ge=0, le=86400)):
    if side not in ("original", "candidate"):
        raise HTTPException(status_code=404, detail="Unknown comparison side")
    clip = _repair_call(request, track_repair.clip, side, at, repair_id=repair_id)
    return Response(clip, media_type="audio/wav", headers={"Cache-Control": "private, no-store"})


@router.post("/api/player/track-repairs/{repair_id}/apply")
def apply_track_repair(repair_id: str, request: Request):
    return _repair_call(request, track_repair.apply, repair_id=repair_id)


@router.delete("/api/player/track-repairs/{repair_id}")
def discard_track_repair(repair_id: str, request: Request):
    _repair_call(request, track_repair.discard, repair_id=repair_id)
    return {"status": "discarded"}


@router.post("/api/player/queue-playlist")
def save_queue_as_playlist(body: QueuePlaylistRequest, http_request: Request):
    """The player's queue, written out as a new M3U in the playlists folder.

    Only tracks the index holds go in; the rest are counted, not guessed at."""
    _forbid_peons(http_request, _NO_PLAYLISTS)
    user_id = http_request.state.user_id
    root = _music_root(user_id)
    rels = [_clean_rel(path) for path in body.paths[:PLAYLIST_EXPORT_LIMIT]]
    indexed = library_index.tracks_by_path(root, set(rels))
    entries = [{"file": str(root / rel)} for rel in rels if rel in indexed]
    if not entries:
        raise HTTPException(status_code=400, detail="Nothing in the queue is in the library")
    try:
        made = playlist_files.create_playlist(user_id, body.name, entries=entries)
    except playlist_files.PlaylistFileError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)
    return {**made, "skipped": len(body.paths) - len(entries)}


@router.post("/api/player/playlist-add")
def add_to_playlist(body: PlaylistAddRequest, http_request: Request):
    """The track that is playing, added to the end of an existing M3U.

    `added` is false when it was already there; a second copy helps nobody."""
    _forbid_peons(http_request, _NO_PLAYLISTS)
    user_id = http_request.state.user_id
    track = _indexed_file(user_id, body.track)
    try:
        return playlist_files.append_to_playlist(user_id, body.path, str(track))
    except playlist_files.PlaylistFileError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


@router.get("/api/player/job-track")
def job_track(http_request: Request, job_id: str = ""):
    """The track a download became, once it has landed and been indexed.

    The player asks this about a download started from a search it handed to
    the main app, so the result can join its queue. `state` is "waiting" until
    the file is in the library, then "ready" with the track, or "failed".
    """
    user_id = http_request.state.user_id
    scope, params = _user_scope(user_id, http_request.state.is_admin)
    with db_conn() as conn:
        row = conn.execute(
            f"SELECT status, final_path FROM jobs WHERE id = ? AND {scope}", (job_id, *params),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    status, final_path = row
    if status in ("failed", "cancelled"):
        return {"state": "failed", "track": None}
    if status not in ("completed", "completed_with_errors") or not final_path:
        return {"state": "waiting", "track": None}
    root = _music_root(user_id)
    try:
        rel = Path(final_path).relative_to(root).as_posix()
    except ValueError:
        return {"state": "failed", "track": None}
    track = library_index.tracks_by_path(root, [rel], better=True).get(rel)
    # Completed but not yet in the index: a moment's wait, not a failure.
    return {"state": "ready", "track": track} if track else {"state": "waiting", "track": None}


@router.post("/api/player/saved-check")
def saved_check(body: SavedCheckRequest, http_request: Request):
    """The current track, rev included, for each saved path still in the index.

    The native player sends the paths of the copies it keeps on the device and
    compares each rev with the one it saved: a different rev means the file was
    retagged or re-encoded since, and a path missing from the answer means it
    has left the library. So absence must be meant: with no finished scan, or
    an index that cannot answer, the reply is the usual not-ready one and the
    player flags nothing. A malformed path is simply not in the library.
    """
    root = _music_root(http_request.state.user_id)
    wanted = []
    for path in body.paths:
        try:
            rel = clean_relative(path, strict=True)
        except ValueError:
            continue
        if rel:
            wanted.append(rel)
    found = library_index.published_tracks_by_path(root, dict.fromkeys(wanted))
    if found is None:
        return _index_not_ready(root, tracks=[])
    return {"index_ready": True, "tracks": list(found.values())}


# =============================================================================
# Play history: our own scrobbles
# =============================================================================

def _with_playable(root: Path, rows: list[dict]) -> list[dict]:
    """History rows, each with the indexed track if the file is still there.

    A row whose file has gone (renamed, upgraded to another format, binned)
    keeps its tags and loses its play button."""
    indexed = library_index.tracks_by_path(root, {row["path"] for row in rows}, better=True)
    return [{**row, "track": indexed.get(row["path"])} for row in rows]


# A play heard offline arrives once the phone is back, carrying when it was
# reported. Older than this, or from the future, and the device's clock is
# not to be believed, so the play counts as now instead.
PLAYED_AT_OLDEST_SECONDS = 30 * 86400
PLAYED_AT_AHEAD_SECONDS = 60


def _played_at(value: float | None, now: float | None = None) -> float | None:
    """The moment a play was reported, if the client said and it is plausible."""
    if value is None:
        return None
    now = time.time() if now is None else now
    if now - PLAYED_AT_OLDEST_SECONDS <= value <= now + PLAYED_AT_AHEAD_SECONDS:
        return min(value, now)
    return None


@router.get("/api/player/resume")
def get_resume(http_request: Request):
    """Where this account left off: the track, how far in, and the queue around it.

    Tracks the library no longer holds are left out of the queue, and `index` follows
    the track that was playing. None when no player has saved a place, or when that
    track has gone too.
    """
    user_id = http_request.state.user_id
    place = resume.load(user_id)
    if not place:
        return {"resume": None}
    paths = [place["path"], *place["queue"]]
    indexed = library_index.tracks_by_path(_music_root(user_id), {p for p in paths if p}, better=True)
    track = indexed.get(place["path"])
    if not track:
        return {"resume": None}
    queue, index = [], 0
    for at, rel in enumerate(place["queue"]):
        if rel in indexed:
            if at == place["index"]:
                index = len(queue)
            queue.append(indexed[rel])
    if not queue or queue[index]["path"] != track["path"]:
        # The stored queue no longer holds the track (or never did): it plays alone.
        queue, index = [track], 0
    return {"resume": {
        "device_id": place["device_id"], "device": place["device"],
        "track": track, "position_ms": place["position_ms"],
        "queue": queue, "index": index,
        "updated_at": datetime.fromtimestamp(place["updated_at"], timezone.utc).isoformat(),
    }}


@router.put("/api/player/resume")
def put_resume(body: ResumeRequest, http_request: Request):
    """A player saying where it is now. Paths are checked for shape here and for
    existence when read back, so a track binned in between simply drops out."""
    path = _clean_rel(body.path)
    queue = None if body.queue is None else [_clean_rel(p) for p in body.queue]
    index = min(body.index, len(queue) - 1) if queue else 0
    resume.save(
        http_request.state.user_id, device_id=body.device_id, device=body.device.strip(),
        path=path, position_ms=body.position_ms, queue=queue, index=index,
    )
    return {"saved": True}


@router.post("/api/player/played")
def played(body: PlayedRequest, http_request: Request):
    """The native player reporting that a track was listened to, not just started.

    played_at is set when the play was heard offline and sent later."""
    user_id = http_request.state.user_id
    rel = _clean_rel(body.path)
    root = _music_root(user_id)
    track = library_index.tracks_by_path(root, [rel]).get(rel)
    if not track:
        raise HTTPException(status_code=404, detail="Not in the library index")
    duration = track["duration"] or body.duration
    if not play_history.counts_as_played(duration, body.listened_seconds):
        return {"recorded": False}
    track = {**track, "duration": duration}
    when = _played_at(body.played_at)
    recorded = play_history.record(user_id, track, body.listened_seconds, played_at=when)
    if recorded and http_request.state.user.get("role") != "peon":
        _pass_on(user_id, track, body.listened_seconds, root / rel, when)
    return {"recorded": recorded}


def _pass_on(user_id: str | None, track: dict, listened_seconds: float, file_path: Path,
             played_at: float | None = None) -> None:
    """Queue the play for ListenBrainz and Last.fm, if this account sends there.
    The play is already ours; a scrobbling hiccup must not turn that into an error."""
    try:
        scrobbles.enqueue(user_id, track, listened_seconds, file_path, played_at=played_at)
    except Exception as exc:
        print(f"Scrobble not queued: {type(exc).__name__}: {exc}")


# Turn a night into a playlist: a week is plenty of night, and a week of plays
# fits comfortably in one playlist.
HISTORY_RANGE_MAX = timedelta(days=7)
HISTORY_RANGE_LIMIT = 1000


def _moment(value: str, name: str) -> datetime:
    """An ISO 8601 time from the player. One without an offset is taken as UTC."""
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"'{name}' is not a time this player can read")
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


@router.get("/api/player/history")
def history(http_request: Request, limit: int = 100, since: str = "", until: str = ""):
    """What this account played lately, newest first.

    With `since` and `until` (ISO 8601), the plays between them instead, oldest
    first, so an evening reads in the order it was heard."""
    user_id = http_request.state.user_id
    if since or until:
        if not (since and until):
            raise HTTPException(status_code=400, detail="Give both a start and an end")
        start, end = _moment(since, "since"), _moment(until, "until")
        if end <= start:
            raise HTTPException(status_code=400, detail="The end has to come after the start")
        if end - start > HISTORY_RANGE_MAX:
            raise HTTPException(status_code=400, detail="Pick a week or less")
        rows = play_history.between(user_id, start, end, HISTORY_RANGE_LIMIT)
    else:
        rows = play_history.recent(user_id, max(1, min(limit, SEARCH_LIMIT)))
    return {"plays": _with_playable(_music_root(user_id), rows)}


@router.get("/api/player/most-played")
def most_played(http_request: Request, days: int = 0, limit: int = 100):
    """Tracks by play count. days=0 is all time."""
    user_id = http_request.state.user_id
    rows = play_history.top_tracks(user_id, max(0, days), max(1, min(limit, SEARCH_LIMIT)))
    return {"tracks": _with_playable(_music_root(user_id), rows)}


@router.get("/api/player/top-artists")
def top_artists(http_request: Request, days: int = 0, limit: int = 50):
    """Artists by play count. days=0 is all time."""
    return {"artists": play_history.top_artists(
        http_request.state.user_id, max(0, days), max(1, min(limit, SEARCH_LIMIT)))}


@router.delete("/api/player/history")
def clear_history(http_request: Request):
    """Forget this account's play history."""
    return {"deleted": play_history.clear(http_request.state.user_id)}


# =============================================================================
# What the <audio> element and the lock screen fetch (playback cookie)
# =============================================================================

@router.get("/api/player/stream")
def stream(http_request: Request, path: str = "", transcode: bool = False,
           quality: str = "", target: str = "opus"):
    """One indexed library file, with range requests so seeking works.

    With quality=high|medium|low, a smaller copy for a slow connection: Opus
    (target=mp3 for a browser without it), unless the file is already lossy and
    that small, in which case it goes as it is (or as below).
    With transcode=1, a converted copy instead, for a browser that has said it
    cannot play the original: FLAC from a lossless file, MP3 from a lossy one.
    """
    return _serve_track(http_request.state.user_id, path, transcode, quality, target)


def _serve_track(user_id: str | None, path: str, transcode: bool, quality: str, target: str,
                 extra_headers: dict | None = None):
    """The stream route's body, shared with cast links: same vetting, same copies."""
    full = _indexed_file(user_id, path)
    headers = {"Cache-Control": "private, no-store", **(extra_headers or {})}
    if quality and quality not in player_transcode.QUALITIES:
        raise HTTPException(status_code=400, detail="quality must be high, medium or low")
    if target not in ("opus", "mp3"):
        raise HTTPException(status_code=400, detail="target must be opus or mp3")
    if quality:
        rel = _clean_rel(path)
        entry = library_index.tracks_by_path(_music_root(user_id), [rel]).get(rel, {})
        if player_transcode.worth_reducing(entry.get("codec"), entry.get("bitrate_kbps"), quality):
            try:
                copy, mime = player_transcode.reduced_copy(full, quality, target)
            except player_transcode.TranscodeError as e:
                raise HTTPException(status_code=500, detail=f"Could not convert this file: {e}")
            return FileResponse(path=str(copy), media_type=mime, headers=headers)
    if transcode:
        rel = _clean_rel(path)
        codec = library_index.tracks_by_path(_music_root(user_id), [rel]).get(rel, {}).get("codec")
        try:
            copy, mime = player_transcode.converted_copy(full, codec)
        except player_transcode.TranscodeError as e:
            raise HTTPException(status_code=500, detail=f"Could not convert this file: {e}")
        return FileResponse(path=str(copy), media_type=mime, headers=headers)
    mime = (
        _AUDIO_MIME_TYPES.get(full.suffix.lower())
        or mimetypes.guess_type(full.name)[0]
        or "application/octet-stream"
    )
    return FileResponse(path=str(full), media_type=mime, headers=headers)


# What DLNA renderers look for: a plain stream they may seek in by bytes.
_DLNA_HEADERS = {
    "transferMode.dlna.org": "Streaming",
    "contentFeatures.dlna.org": "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000",
}


@router.post("/api/player/cast-link")
def create_cast_link(body: CastLinkRequest, http_request: Request):
    """A link a speaker can play one track from without a login (library/cast_links.py).

    `url` is relative to the server's own address; the player joins it to the
    address the speaker can reach."""
    user_id = http_request.state.user_id
    rel = _clean_rel(body.path)
    full = _indexed_file(user_id, rel)
    if body.quality and body.quality not in player_transcode.QUALITIES:
        raise HTTPException(status_code=400, detail="quality must be high, medium or low")
    # What the speaker will be sent, named to match: some renderers judge the format by
    # the file name, and all of them want the type in the metadata they are handed.
    entry = library_index.tracks_by_path(_music_root(user_id), [rel]).get(rel, {})
    if body.quality and player_transcode.worth_reducing(entry.get("codec"), entry.get("bitrate_kbps"), body.quality):
        suffix, mime = ".mp3", "audio/mpeg"
    elif body.transcode:
        suffix, mime = player_transcode.converted_type(entry.get("codec"))
    else:
        suffix = full.suffix.lower()
        mime = _AUDIO_MIME_TYPES.get(suffix) or mimetypes.guess_type(full.name)[0] or "application/octet-stream"
    token = cast_links.create(user_id, rel, body.quality, body.transcode)
    name = (re.sub(r"[^A-Za-z0-9._-]+", "_", full.stem)[-80:] or "track") + suffix
    return {"url": f"api/player/cast/{token}/{name}", "mime": mime, "expires_in": cast_links.TTL_SECONDS}


@router.delete("/api/player/cast-link")
def end_cast_links(http_request: Request, token: str = ""):
    """Revoke one cast link (by token), or all of the caller's: the player stopped casting."""
    return {"revoked": cast_links.revoke(http_request.state.user_id, token or None)}


@router.api_route("/api/player/cast/{token}/{name}", methods=["GET", "HEAD"])
def cast_stream(token: str, name: str):
    """The track behind a cast link, for the speaker. No login: the link is the credential."""
    link = cast_links.resolve(token)
    if link is None:
        raise HTTPException(status_code=404, detail="This cast link has expired or never existed")
    return _serve_track(link["user_id"], link["path"], link["transcode"], link["quality"], "mp3", _DLNA_HEADERS)


# Winamp skins: each account's own .wsz files (library/winamp_skins.py). The file
# itself is fetched by Webamp with no say over headers, so like the stream and the
# cover art it accepts the playback cookie (core/middleware.py).

def _skin_listing(user_id: str | None) -> dict:
    return {"skins": winamp_skins.list_skins(user_id), "default": winamp_skins.get_default(user_id)}


@router.get("/api/player/skins")
def list_skins(http_request: Request):
    return _skin_listing(http_request.state.user_id)


@router.post("/api/player/skins")
async def upload_skin(http_request: Request, name: str = ""):
    """A .wsz sent as the raw request body, its file name in ?name=."""
    _forbid_peons(http_request, "This account cannot add skins")
    declared = http_request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > winamp_skins.MAX_SKIN_BYTES:
        raise HTTPException(status_code=413, detail="That skin is too large to be a skin")
    data = bytearray()
    async for chunk in http_request.stream():
        data.extend(chunk)
        if len(data) > winamp_skins.MAX_SKIN_BYTES:
            raise HTTPException(status_code=413, detail="That skin is too large to be a skin")
    try:
        saved = winamp_skins.save(http_request.state.user_id, name, bytes(data))
    except winamp_skins.SkinRefused as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"name": saved, **_skin_listing(http_request.state.user_id)}


@router.put("/api/player/skins/default")
def choose_default_skin(http_request: Request, skin: str = ""):
    try:
        winamp_skins.set_default(http_request.state.user_id, skin)
    except winamp_skins.SkinRefused as e:
        raise HTTPException(status_code=404, detail=str(e))
    return _skin_listing(http_request.state.user_id)


@router.delete("/api/player/skins")
def delete_skin(http_request: Request, name: str = ""):
    if not winamp_skins.delete(http_request.state.user_id, name):
        raise HTTPException(status_code=404, detail="You have no skin by that name")
    return _skin_listing(http_request.state.user_id)


@router.get("/api/player/skin")
def skin_file(http_request: Request, name: str = ""):
    path = winamp_skins.path_of(http_request.state.user_id, name)
    if path is None:
        raise HTTPException(status_code=404, detail="You have no skin by that name")
    return FileResponse(path=str(path), media_type="application/zip",
                        headers={"Cache-Control": "private, no-cache"})


@router.get("/api/player/art")
def art(http_request: Request, path: str = ""):
    """Cover art for one indexed file: its embedded picture, else the folder's cover."""
    full = _indexed_file(http_request.state.user_id, path)
    headers = {"Cache-Control": "private, max-age=86400", "Vary": "Cookie, Authorization, X-API-Key"}
    embedded = read_embedded_cover(full)
    if embedded:
        data, mime = embedded
        return Response(content=data, media_type=mime, headers=headers)
    cover = _folder_art(full.parent)
    if cover:
        return FileResponse(path=str(cover), headers=headers)
    raise HTTPException(status_code=404, detail="No cover art")


def _folder_art(folder: Path) -> Path | None:
    try:
        names = {p.name.lower(): p for p in folder.iterdir() if p.is_file()}
    except OSError:
        return None
    for stem in _COVER_NAMES:
        for ext in _COVER_EXTS:
            found = names.get(f"{stem}{ext}")
            if found:
                return found
    return None
