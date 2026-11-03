"""
MusicGrabber - Album routes

Finding an album (by artist, release, release group or pasted URL), comparing
it with what is on disk, repairing and matching tracks, and queueing the rest.
"""

import json
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from core.constants import MUSIC_DIR
from core.db import db_conn
from core.models import (
    PlaylistFetchRequest, AlbumTrackRepairRequest, AlbumDownloadRequest,
    ReleaseGroupResolveRequest,
)
from core.settings import get_setting, get_albums_dir
from core.utils import sanitize_filename
from downloads.m3u import _refresh_album_m3u_if_present
from downloads.naming import remember_release_tracks
from ingest.album_urls import resolve_album_url
from ingest.albums import (
    album_track_status, resolve_album_track_repair, album_repair_files, queue_album_download, queue_atmos_album,
    album_on_disk, AlbumTracklistUnavailable, _normalise_album_match_text, album_track_numbers,
    fetch_source_album,
)
from library.audio_provenance import prioritise_over_audio_audit
from metadata.artists import search_artist_mbid, fetch_artist_albums
from metadata.musicbrainz import MusicBrainzUnavailable
from metadata.releases import (
    fetch_album_tracks, fetch_album_release, resolve_album_release,
    parse_musicbrainz_release_url, fetch_release_summary, search_release_groups,
)
from routes.common import _enforce_peon_format


router = APIRouter()


@router.get("/api/albums/search-artist")
def albums_search_artist(q: str):
    """Search MusicBrainz for an artist by name.

    Returns up to 5 candidates with mbid, name, disambiguation, and score.
    Returns 503 when MB is unreachable so the UI can show a Retry button
    instead of pretending the artist does not exist.
    """
    if not q or not q.strip():
        raise HTTPException(status_code=400, detail="Query parameter 'q' is required")
    try:
        results = search_artist_mbid(q.strip())
    except MusicBrainzUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}. Try again in a moment.")
    return {"artists": results}


@router.get("/api/albums/artist/{mbid}/albums")
def albums_list_artist_albums(mbid: str, http_request: Request, artist_name: str = ""):
    """Fetch studio albums for a MusicBrainz artist MBID.

    Returns [{title, year, release_mbid, release_group_mbid}, ...] sorted by year.
    Pass ?artist_name= and each album also carries `on_disk`, so a tickable album
    list can grey out the ones already sitting in the library rather than inviting
    you to download your own record collection back to yourself. That check is
    pure filesystem, no extra MusicBrainz traffic.
    503 on MB unavailable.
    """
    if not mbid or not mbid.strip():
        raise HTTPException(status_code=400, detail="Artist MBID is required")
    try:
        albums = fetch_artist_albums(mbid.strip())
    except MusicBrainzUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}. Try again in a moment.")

    artist_name = (artist_name or "").strip()
    if artist_name:
        user_id = http_request.state.user_id
        for album in albums:
            album["on_disk"] = album_on_disk(artist_name, album.get("title") or "", user_id=user_id)
    return {"albums": albums}


@router.get("/api/albums/release/{release_mbid}/tracks")
def albums_get_tracklist(release_mbid: str):
    """Fetch the tracklist for a MusicBrainz release MBID.

    Returns [{position, title}, ...] in track order.
    503 on MB unavailable.
    """
    if not release_mbid or not release_mbid.strip():
        raise HTTPException(status_code=400, detail="Release MBID is required")
    try:
        tracks = fetch_album_tracks(release_mbid.strip())
    except MusicBrainzUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}. Try again in a moment.")
    if not tracks:
        raise HTTPException(status_code=404, detail="No tracks found for this release")
    return {"tracks": tracks}


@router.get("/api/albums/source/{source_id}/{album_id}/tracks")
def albums_source_tracklist(source_id: str, album_id: str):
    """The tracklist of an album a source lists itself (JioSaavn's soundtracks).

    For music MusicBrainz has no record of, so the album link on such a search
    result has somewhere to go. Returns {title, artist, year, thumbnail, tracks}.
    404 when the source does not know the album.
    """
    try:
        album = fetch_source_album(source_id.strip(), album_id.strip())
    except AlbumTracklistUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {
        "title": album["title"], "artist": album["artist"], "year": album["year"],
        "thumbnail": album.get("thumbnail"), "tracks": album["tracks"],
    }


@router.get("/api/albums/source/{source_id}/{album_id}/missing")
def albums_source_missing_tracks(source_id: str, album_id: str, artist: str, album_title: str, request: Request):
    """Which tracks of a source's own album are already on disk, as for a MusicBrainz release."""
    artist = (artist or "").strip()
    album_title = (album_title or "").strip()
    if not artist or not album_title:
        raise HTTPException(status_code=400, detail="artist and album_title are required")
    try:
        album = fetch_source_album(source_id.strip(), album_id.strip())
    except AlbumTracklistUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    status = album_track_status(
        artist, album_title, album["tracks"], user_id=getattr(request.state, "user_id", None), year=album["year"],
    )
    return {
        "release_mbid": None,
        "artist": artist,
        "album_title": album_title,
        "album_dir": str(status["album_dir"]),
        "total_tracks": len(status["tracks"]),
        "tracks": status["tracks"],
        "existing_count": len(status["existing_tracks"]),
        "missing_count": len(status["missing_tracks"]),
        "existing_tracks": status["existing_tracks"],
        "missing_tracks": status["missing_tracks"],
        "has_existing_m3u": bool(status["m3u_files"]),
        "existing_m3u_files": status["m3u_files"],
    }


@router.get("/api/albums/release-group/{release_group_mbid}/tracks")
def albums_get_tracklist_by_group(release_group_mbid: str):
    """Resolve a release-group MBID to a representative release, then fetch its tracklist.

    The Albums browser lists release-groups now (see fetch_artist_albums), so
    it doesn't know which pressing to download until an album is actually
    opened. This does that resolution here, once, for the one album clicked,
    rather than for the whole list up front at one MusicBrainz request per
    second. Returns {release_mbid, tracks: [{position, title}, ...]} so the
    frontend can remember the resolved release for the rest of the session.
    503 on MB unavailable, 404 if nothing could be resolved.
    """
    if not release_group_mbid or not release_group_mbid.strip():
        raise HTTPException(status_code=400, detail="Release group MBID is required")
    try:
        release_mbid = resolve_album_release(release_group_mbid.strip())
    except MusicBrainzUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}. Try again in a moment.")
    if not release_mbid:
        raise HTTPException(status_code=404, detail="Could not find a release to download for this album")
    try:
        tracks = fetch_album_tracks(release_mbid)
    except MusicBrainzUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}. Try again in a moment.")
    if not tracks:
        raise HTTPException(status_code=404, detail="No tracks found for this release")
    return {"release_mbid": release_mbid, "tracks": tracks}


# _album_track_stem, album_track_status (formerly _album_track_status) and
# _normalise_album_match_text now live in albums.py, alongside the rest of the
# album pipeline (imported at the top of this file). _match_album_track below
# still leans on _normalise_album_match_text for its own fuzzy matching.


def _ensure_album_repair_idle(conn, album_dir: str) -> None:
    busy = conn.execute(
        """SELECT 1 FROM jobs WHERE override_dir = ? AND status IN ('queued', 'downloading')
           UNION ALL
           SELECT 1 FROM bulk_imports WHERE override_dir = ? AND status IN ('pending', 'processing')
           LIMIT 1""", (album_dir, album_dir),
    ).fetchone()
    if busy:
        raise HTTPException(status_code=409, detail="This album has a download in progress; wait for it to finish before repairing a track")


@router.post("/api/albums/repair-track")
def albums_repair_track(body: AlbumTrackRepairRequest, request: Request):
    """Prepare a manual rescue, keeping the bad copy recoverable in Trash."""
    user_id = request.state.user_id
    selection = body.model_dump(exclude={"trash_existing"})
    try:
        context = resolve_album_track_repair(**selection, user_id=user_id)
    except MusicBrainzUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    files = album_repair_files(context)
    if len(files) > 1:
        raise HTTPException(status_code=409, detail="Several files match this album track; remove the unwanted copies through Queue before searching for a replacement")
    if files and not body.trash_existing:
        raise HTTPException(status_code=409, detail="This track is on disk; confirm moving the current copy to Trash before replacing it")
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_album_repair_idle(conn, context["override_dir"])
        if files:
            from core.settings import get_trash_dir
            music_root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
            trash_path = get_trash_dir(user_id=user_id) / files[0].relative_to(music_root)
            if trash_path.exists() or trash_path.with_suffix(".lrc").exists():
                raise HTTPException(status_code=409, detail="An earlier copy is already in Trash; restore or remove it before replacing this track again")
            from core.utils import move_to_trash
            if move_to_trash(files[0], user_id=user_id) is None:
                raise HTTPException(status_code=500, detail="Could not move the current copy to Trash; no replacement was prepared")
            conn.execute("UPDATE jobs SET file_deleted = 1 WHERE final_path = ? AND user_id IS ?", (str(files[0]), user_id))
        conn.commit()
    _refresh_album_m3u_if_present(context["override_dir"])
    selection.update({
        "album_dir": context["override_dir"], "track_title": context["track_title"],
        "disc_number": context["disc_number"], "track_number": context["track_number"],
    })
    return {"selection": selection, "context": context, "trashed": bool(files)}


def _match_album_track(
    tracks: list[dict], candidate_title: str,
    track_number: int | None = None, disc_number: int | None = None,
) -> dict | None:
    """Return a single best album track match for a candidate title.

    A title the album repeats has no single best match, so it needs the caller to
    say which one: track_number (and disc_number, where there is more than one
    disc) pick among the namesakes. Without them, the answer is still None.
    """
    cand = _normalise_album_match_text(candidate_title)
    if not cand:
        return None

    exact = [t for t in tracks if _normalise_album_match_text(t.get("title") or "") == cand]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        if not track_number:
            return None
        numbers = dict(zip(map(id, tracks), album_track_numbers(tracks)))
        placed = [
            t for t in exact
            if numbers[id(t)] == track_number
            and (not disc_number or (t.get("disc_number") or 1) == disc_number)
        ]
        return placed[0] if len(placed) == 1 else None

    cand_tokens = set(cand.split())
    fuzzy = []
    for t in tracks:
        tn = _normalise_album_match_text(t.get("title") or "")
        if not tn:
            continue
        t_tokens = set(tn.split())
        overlap = len(cand_tokens & t_tokens)
        # Require ≥80% of the shorter token set to overlap; floor at 2 tokens to
        # avoid matching on coincidental single words in short titles like "My Love".
        min_overlap = max(2, round(0.8 * min(len(cand_tokens), len(t_tokens))))
        if overlap >= min_overlap:
            fuzzy.append((overlap, t))
    if len(fuzzy) == 1:
        return fuzzy[0][1]
    return None


@router.post("/api/albums/release/{release_mbid}/match-track")
def albums_match_track(release_mbid: str, body: dict):
    """Match a candidate song to a specific track on the selected album."""
    title = (body.get("title") or "").strip()
    candidate_artist = (body.get("artist") or "").strip()
    album_artist = (body.get("album_artist") or "").strip()
    if not release_mbid or not release_mbid.strip():
        raise HTTPException(status_code=400, detail="Release MBID is required")
    if not title:
        raise HTTPException(status_code=400, detail="Track title is required")

    if candidate_artist and album_artist:
        cand_artist_n = _normalise_album_match_text(candidate_artist)
        album_artist_n = _normalise_album_match_text(album_artist)
        if cand_artist_n and album_artist_n:
            cand_tokens = {t for t in cand_artist_n.split() if len(t) > 1}
            album_tokens = {t for t in album_artist_n.split() if len(t) > 1}
            if album_tokens and not album_tokens.issubset(cand_tokens):
                raise HTTPException(
                    status_code=422,
                    detail=f"Result artist '{candidate_artist}' does not match selected album artist '{album_artist}'",
                )

    tracks = fetch_album_tracks(release_mbid.strip())
    if not tracks:
        raise HTTPException(status_code=404, detail="No tracks found for this release")
    # The download that follows asks whether the title repeats; answer from here.
    remember_release_tracks(release_mbid.strip(), tracks)

    def _position(key: str) -> int | None:
        try:
            value = int(body.get(key) or 0)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    matched = _match_album_track(tracks, title, _position("track_number"), _position("disc_number"))
    if not matched:
        repeats = sum(
            _normalise_album_match_text(t.get("title") or "") == _normalise_album_match_text(title)
            for t in tracks
        ) > 1
        raise HTTPException(
            status_code=422,
            detail=(
                f"'{title}' appears more than once on this album; choose the track by hand"
                if repeats else f"No album-track match found for '{title}'"
            ),
        )

    try:
        track_number = int((matched.get("position") or "").strip())
    except Exception:
        track_number = None

    return {
        "matched": True,
        "track_title": (matched.get("title") or "").strip(),
        "track_number": track_number,
        "track_total": len(tracks),
        "disc_number": matched.get("disc_number") or 1,
        "disc_total": matched.get("disc_total") or 1,
    }


@router.get("/api/albums/release/{release_mbid}/missing")
def albums_missing_tracks(release_mbid: str, artist: str, album_title: str, request: Request):
    """Report which tracks are already present on disk for a selected album."""
    artist = (artist or "").strip()
    album_title = (album_title or "").strip()
    if not release_mbid or not release_mbid.strip():
        raise HTTPException(status_code=400, detail="Release MBID is required")
    if not artist or not album_title:
        raise HTTPException(status_code=400, detail="artist and album_title are required")

    try:
        release = fetch_album_release(release_mbid.strip())
    except MusicBrainzUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}. Try again in a moment.")
    tracks = release["tracks"]
    if not tracks:
        raise HTTPException(status_code=404, detail="No tracks found for this release")

    user_id = getattr(request.state, "user_id", None)
    # The album's identity, so a folder holding a different album with the same
    # name (Weezer's Blue and Green) is not reported as this one, half-finished.
    identity = {
        "year": release.get("year"),
        "release_group_mbid": release.get("release_group_mbid"),
        "first_release_year": release.get("first_release_year"),
    }
    status = album_track_status(artist, album_title, tracks, user_id=user_id, **identity)
    # Existing albums belong to the pressing recorded when they were queued,
    # which may differ from today's representative release in the artist browser.
    info_path = status["album_dir"] / ".albuminfo"
    if info_path.is_file() and not info_path.is_symlink():
        try:
            info = json.loads(info_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = {}
        stored_release = info.get("release_mbid")
        if stored_release and stored_release != release_mbid:
            try:
                tracks = fetch_album_tracks(stored_release)
            except MusicBrainzUnavailable as exc:
                raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}. Try again in a moment.")
            if not tracks:
                raise HTTPException(status_code=404, detail="No tracks found for the album's stored release")
            release_mbid = stored_release
            status = album_track_status(artist, album_title, tracks, user_id=user_id, **identity)
    return {
        "release_mbid": release_mbid,
        "artist": artist,
        "album_title": album_title,
        "album_dir": str(status["album_dir"]),
        "total_tracks": len(status["tracks"]),
        "tracks": status["tracks"],
        "existing_count": len(status["existing_tracks"]),
        "missing_count": len(status["missing_tracks"]),
        "existing_tracks": status["existing_tracks"],
        "missing_tracks": status["missing_tracks"],
        "has_existing_m3u": bool(status["m3u_files"]),
        "existing_m3u_files": status["m3u_files"],
    }


@router.get("/api/albums/dirs")
@prioritise_over_audio_audit
def albums_list_artists(request: Request):
    """List artist folders found under the Albums directory on disk."""
    user_id = getattr(request.state, "user_id", None)
    base = get_albums_dir(user_id=user_id)
    if not base.exists():
        return {"artists": []}
    artists = sorted(
        [d.name for d in base.iterdir() if d.is_dir() and not d.name.startswith(".")],
        key=str.casefold,
    )
    return {"artists": artists}


@router.get("/api/albums/dirs/{artist}")
@prioritise_over_audio_audit
def albums_list_albums(artist: str, request: Request):
    """List album folders within an artist directory."""
    # sanitize_filename() blanks "." and friends, and base / "" is base itself.
    if ".." in artist or not sanitize_filename(artist):
        raise HTTPException(status_code=400, detail="Invalid artist name")
    user_id = getattr(request.state, "user_id", None)
    base = get_albums_dir(user_id=user_id)
    artist_dir = base / sanitize_filename(artist)
    if not artist_dir.exists():
        raise HTTPException(status_code=404, detail="Artist directory not found")
    albums = sorted(
        [d.name for d in artist_dir.iterdir() if d.is_dir() and not d.name.startswith(".")],
        key=str.casefold,
    )
    return {"albums": albums}


@router.get("/api/albums/dirs/{artist}/{album}/info")
@prioritise_over_audio_audit
def albums_dir_info(artist: str, album: str, request: Request):
    """Read .albuminfo sidecar from an album directory and return MB tracklist."""
    if ".." in artist or ".." in album or not sanitize_filename(artist) or not sanitize_filename(album):
        raise HTTPException(status_code=400, detail="Invalid path")
    user_id = getattr(request.state, "user_id", None)
    base = get_albums_dir(user_id=user_id)
    album_dir = base / sanitize_filename(artist) / sanitize_filename(album)
    albuminfo_path = album_dir / ".albuminfo"
    if not albuminfo_path.exists():
        return {"found": False}
    try:
        data = json.loads(albuminfo_path.read_text(encoding="utf-8"))
        release_mbid = (data.get("release_mbid") or "").strip()
        tracks = fetch_album_tracks(release_mbid) if release_mbid else []
        return {
            "found": True,
            "artist": data.get("artist", ""),
            "album": data.get("album", ""),
            "release_mbid": release_mbid,
            "tracks": tracks,
        }
    except Exception:
        return {"found": False}


@router.post("/api/albums/resolve-url")
def albums_resolve_url(body: PlaylistFetchRequest, http_request: Request):
    """Turn a MusicBrainz release or release-group URL into album download fields.

    The MBID is right there in the URL, so there is nothing to scrape and nothing
    to guess: we resolve it to artist/title and hand back exactly what
    /api/albums/download wants. Release-group URLs (the ones MusicBrainz shows
    you when you search) are resolved to a representative official release.
    """
    url = (body.url or "").strip()
    parsed = parse_musicbrainz_release_url(url)
    if not parsed:
        raise HTTPException(
            status_code=400,
            detail="Not a MusicBrainz release URL. Expected musicbrainz.org/release/<mbid> or /release-group/<mbid>.",
        )
    kind, mbid = parsed
    try:
        summary = fetch_release_summary(kind, mbid)
    except MusicBrainzUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    if not summary:
        raise HTTPException(status_code=404, detail="MusicBrainz has no release at that URL")
    return summary


@router.get("/api/albums/search-release")
def albums_search_release(q: str, artist: str | None = None):
    """Search MusicBrainz for an album by name, with or without an artist.

    Deliberately does not require an artist first: soundtracks, compilations
    and Various Artists releases are first-class citizens here, not awkward
    edge cases. Somebody typing "Trainspotting" should not have to nominate
    which of its thirty-odd contributors counts as the owner.

    release_mbid comes back null on purpose. Resolving a representative
    release costs one rate-limited MusicBrainz request per candidate, and
    nobody needs that for the nine albums they are about to ignore; call
    /api/albums/resolve-release-group once the user has actually picked one.
    """
    if not q or not q.strip():
        raise HTTPException(status_code=400, detail="Query parameter 'q' is required")
    try:
        releases = search_release_groups(q.strip(), artist=(artist or "").strip() or None,
                                         resolve_releases=False)
    except MusicBrainzUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}. Try again in a moment.")
    return {"releases": releases}


@router.post("/api/albums/resolve-release-group")
def albums_resolve_release_group(body: ReleaseGroupResolveRequest):
    """Turn a chosen release-group into concrete album download fields.

    The other half of the lazy search above: one request, for the one album
    the user actually wants, handing back exactly what /api/albums/download
    expects.
    """
    rg_mbid = (body.release_group_mbid or "").strip()
    if not rg_mbid:
        raise HTTPException(status_code=400, detail="release_group_mbid is required")
    try:
        summary = fetch_release_summary("release-group", rg_mbid)
    except MusicBrainzUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}. Try again in a moment.")
    if not summary:
        raise HTTPException(status_code=404, detail="MusicBrainz has no usable release in that release group")
    return summary


@router.post("/api/albums/resolve-album-url")
def albums_resolve_album_url(body: PlaylistFetchRequest):
    """Work out whether a pasted URL is an ALBUM on a supported service, and what it is.

    Spotify, Apple Music, YouTube Music, Beatport, Tidal, Monochrome and Qobuz.
    Returns recognised=False for anything else, including playlist and track
    URLs from those same services, so the caller can fall through to the
    ordinary playlist path without a fuss.

    The confidence gate matters here: `confident` false means the caller must
    ask the user which candidate they meant. Guessing wrong does not cost one
    duff track, it costs a whole duff album.
    """
    url = (body.url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    try:
        return resolve_album_url(url)
    except MusicBrainzUnavailable as exc:
        raise HTTPException(status_code=503, detail=f"MusicBrainz unreachable: {exc}. Try again in a moment.")


@router.post("/api/albums/download")
def albums_download(body: AlbumDownloadRequest, http_request: Request):
    """Queue a full album for download.

    Fetches tracklist from MusicBrainz, creates a bulk import job routed to
    Albums/Artist/Album/ instead of the normal Singles layout.
    Returns {import_id} for polling via /api/bulk-import/{id}/status.

    The actual pipeline (tracklist fetch, existing/missing diff, .albuminfo
    sidecar, in-flight guard, queueing) lives in albums.py so watched_artists.py
    can reuse it for auto-added albums without importing this whole file.
    """
    _enforce_peon_format(http_request, body)
    user_id = getattr(http_request.state, "user_id", None)

    artist = body.artist.strip()
    album_title = body.album_title.strip()
    release_mbid = body.release_mbid.strip()

    source_id = (body.source_id or "").strip()
    source_album_id = (body.source_album_id or "").strip()

    if not artist or not album_title or not (release_mbid or (source_id and source_album_id)):
        raise HTTPException(
            status_code=400,
            detail="artist, album_title, and release_mbid (or source_id and source_album_id) are required",
        )
    if body.track_indexes is not None and not body.track_indexes:
        raise HTTPException(status_code=400, detail="Tick at least one track to download")

    try:
        result = queue_album_download(
            artist,
            album_title,
            release_mbid,
            make_m3u=body.make_m3u,
            m3u_name=(body.m3u_name or "").strip(),
            convert_audio=body.convert_audio,
            user_id=user_id,
            source_id=source_id or None,
            source_album_id=source_album_id or None,
            track_indexes=body.track_indexes,
        )
    except AlbumTracklistUnavailable as e:
        raise HTTPException(status_code=404, detail=str(e))

    # The stereo album is queued whatever becomes of this; an Atmos hiccup is a
    # line in the reply, not a failed download.
    if body.atmos and release_mbid:
        try:
            result.update(queue_atmos_album(artist, album_title, release_mbid, user_id=user_id))
        except Exception as e:
            print(f"Could not queue the Dolby Atmos version of {artist} - {album_title}: {e}")
            result["atmos_warning"] = "Could not look for the Dolby Atmos version just now."

    # Picked by hand from a followed artist's album list? Record it as dealt with,
    # otherwise the auto-add diff spots it as a shiny new arrival on the next
    # refresh and queues the whole thing all over again.
    watch_artist_id = (body.watch_artist_id or "").strip()
    group_mbid = (body.release_group_mbid or "").strip() or release_mbid
    if watch_artist_id:
        try:
            with db_conn() as conn:
                conn.execute(
                    """INSERT INTO watched_artist_albums
                       (artist_id, release_group_mbid, release_mbid, title, year, status,
                        queued_at, import_id)
                       VALUES (?, ?, ?, ?, '', 'queued', datetime('now'), ?)
                       ON CONFLICT(artist_id, release_group_mbid) DO UPDATE SET
                           status = 'queued',
                           queued_at = datetime('now'),
                           import_id = excluded.import_id""",
                    (watch_artist_id, group_mbid, release_mbid, album_title,
                     result.get("import_id"))
                )
                conn.commit()
        except Exception as e:
            # Bookkeeping only. The album is already queued and that is the bit
            # the user cares about; worst case auto-add offers it again later.
            print(f"Could not record hand-picked album for artist {watch_artist_id}: {e}")

    return result
