"""
MusicGrabber - Album Download Pipeline

Everything involved in turning a MusicBrainz release into a queued bulk import:
existing/missing track comparison, the .albuminfo sidecar, the in-flight
duplicate guard, and handing the missing tracks to the bulk importer.

This used to live inline in app.py's /api/albums/download route. It moved here
so watched_artists.py (artist album-following) can call the same pipeline
without app.py importing watched_artists.py importing app.py in a circle that
would make Python very cross indeed.
"""

import contextlib
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

from core.constants import AUDIO_EXTENSIONS
from core.db import db_conn
from core.paths import resolve_inside
from downloads.m3u import rebuild_album_m3u
from downloads.naming import (
    _normalise_album_match_text, album_folder_name, album_stem_counts, album_stem_key,
    album_title_counts, album_title_key, album_title_unique, is_other_album, remember_release_tracks,
)
from metadata.releases import fetch_album_release, original_release_of_group
from core.settings import get_albums_dir, get_setting_bool
from downloads import name_templates
from core.utils import check_duplicate, sanitize_filename, sanitize_playlist_name, set_file_permissions
import sources


class AlbumTracklistUnavailable(ValueError):
    """Raised when MusicBrainz has no tracklist for the requested release.

    A plain exception rather than an HTTPException, since this module has no
    business knowing about FastAPI. The route translates it back into the same
    404 it always returned.
    """


def fetch_source_album(source_id: str, album_id: str) -> dict:
    """A source's own album, in the shape fetch_album_release hands out.

    For music MusicBrainz has never heard of, which a film soundtrack often is.
    There is no release or release group to name, so folders and sidecars go by
    the album's name, as they do for any album MusicBrainz knows nothing about.
    Raises AlbumTracklistUnavailable if the source has no such album.
    """
    source = sources.get(source_id)
    if not (source and source.album_of):
        raise AlbumTracklistUnavailable(f"{source_id} does not list albums")
    album = source.album_of(album_id)
    if not album or not album.get("tracks"):
        raise AlbumTracklistUnavailable(f"{source.label} has no tracklist for that album")
    total = len(album["tracks"])
    return {
        "title": album["title"],
        "artist": album["artist"],
        "year": album.get("year") or "",
        "thumbnail": album.get("thumbnail"),
        "release_group_mbid": None,
        "first_release_year": None,
        "tracks": [
            {
                "position": number, "title": track["title"], "artist": track.get("artist") or album["artist"],
                "disc_number": 1, "disc_total": 1, "track_total": total,
                "seconds": track.get("seconds"), "isrc": None,
            }
            for number, track in enumerate(album["tracks"], 1)
        ],
    }


def _album_track_stem(artist: str, title: str, user_id: str | None = None, *,
                      album_artist: str | None = None, album: str = "", year: str | None = None,
                      track_number: int | None = None, track_total: int | None = None,
                      disc_number: int | None = None, disc_total: int | None = None) -> str:
    """The filename stem the albums naming template gives an album track."""
    values = {
        "artist": artist or "Unknown Artist", "album artist": album_artist or artist or "Unknown Artist",
        "album": album, "title": title, "year": year,
        "track": track_number, "track_total": track_total, "disc": disc_number, "disc_total": disc_total,
    }
    return name_templates.album_file_stem(
        name_templates.albums_template(user_id), values, "Unknown Title",
        force_number=(disc_total or 1) > 1,
    )


_ALBUM_FOLDER_DECORATION = {
    "album", "ep", "lp", "deluxe", "edition", "expanded", "anniversary",
    "remaster", "remastered", "reissue", "bonus", "disc", "disk", "cd",
}


def _strip_album_folder_decoration(value: str) -> str:
    words = _normalise_album_match_text(value).split()
    # A year a naming template put before or after the name: "1997 - OK Computer".
    if len(words) > 1 and re.fullmatch(r"(19|20)\d\d", words[0]):
        words = words[1:]
    if len(words) > 1 and re.fullmatch(r"(19|20)\d\d", words[-1]):
        words = words[:-1]
    while words and (
        words[-1] in _ALBUM_FOLDER_DECORATION
        or words[-1].isdigit() and len(words) > 1 and words[-2] in {"disc", "disk", "cd"}
    ):
        words.pop()
    return " ".join(words)


def _folder_names_equivalent(expected: str, actual: str, *, album: bool) -> bool:
    expected_n = _normalise_album_match_text(expected)
    actual_n = _normalise_album_match_text(actual)
    if not expected_n or not actual_n:
        return False
    if expected_n == actual_n:
        return True
    if album and _strip_album_folder_decoration(expected_n) == _strip_album_folder_decoration(actual_n):
        return True
    # Punctuation/transliteration differences should not create another copy,
    # but the threshold stays deliberately high: this is a duplicate check,
    # not a general "albums vaguely like this" browser.
    return SequenceMatcher(None, expected_n, actual_n).ratio() >= (0.88 if album else 0.92)


def _matching_album_dirs(
    artist: str,
    album_title: str,
    user_id: str | None = None,
    release_group_mbid: str | None = None,
) -> list[Path]:
    """Equivalent existing album folders, confined to configured Albums.

    Names decide which folders are candidates; a folder's .albuminfo, when it
    has one, then has the final say. "Weezer (1994)" and "Weezer (2001)" are the
    same name once the brackets go, and two different albums. A folder with no
    sidecar (Lidarr's, a hand-made one) is matched on its name alone, as before.
    """
    albums_root = get_albums_dir(user_id=user_id)
    if not albums_root.exists():
        return []

    exact_artist = albums_root / sanitize_filename(artist)
    artist_dirs = []
    if exact_artist.is_dir():
        artist_dirs.append(exact_artist)
    for candidate in albums_root.iterdir():
        if (
            candidate.is_dir()
            and candidate not in artist_dirs
            and _folder_names_equivalent(artist, candidate.name, album=False)
        ):
            artist_dirs.append(candidate)

    exact_album_name = sanitize_filename(album_title)
    matches = []
    for artist_dir in artist_dirs:
        exact_album = artist_dir / exact_album_name
        if exact_album.is_dir() and exact_album not in matches:
            matches.append(exact_album)
        for candidate in artist_dir.iterdir():
            if (
                candidate.is_dir()
                and candidate not in matches
                and _folder_names_equivalent(album_title, candidate.name, album=True)
            ):
                matches.append(candidate)
    return [m for m in matches if not is_other_album(m, release_group_mbid)]


def _album_file_matches_track(file_path: Path, artist: str, title: str) -> bool:
    wanted = _normalise_album_match_text(title)
    if not wanted:
        return False
    stem = _normalise_album_match_text(file_path.stem)
    if not stem:
        return False
    # Common album filenames start with a track/disc number or, in flat mode,
    # the artist credit. Remove only those structural prefixes.
    stem = re.sub(r"^(?:cd\s*)?\d+(?:\s+\d+)?\s+", "", stem)
    artist_n = _normalise_album_match_text(artist)
    if artist_n and stem.startswith(f"{artist_n} "):
        stem = stem[len(artist_n):].strip()
    if stem == wanted or stem.endswith(f" {wanted}"):
        return True
    return (
        min(len(stem), len(wanted)) >= 5
        and SequenceMatcher(None, wanted, stem).ratio() >= 0.90
    )


def iter_album_track_matches(
    artist: str,
    album_title: str,
    title: str,
    user_id: str | None = None,
    track_context: dict | None = None,
):
    """Yield every track-shaped file inside the configured Albums tree, lazily.

    track_context, when the caller has the track's place on the release (an
    album job's context), lets a title that repeats on the release be told from
    its namesakes: finding "an Interlude" is no use when it is somebody else's.
    """
    repeated = bool(track_context) and not album_title_unique(track_context)
    for album_dir in _matching_album_dirs(artist, album_title, user_id=user_id):
        if repeated:
            yield from album_repair_files({
                **track_context, "override_dir": str(album_dir), "track_artist": artist,
                "track_title": title, "title_unique": False,
                "disc_number": track_context.get("disc_number") or 1,
            })
            continue
        for file_path in album_dir.iterdir():
            if (
                file_path.is_file()
                and file_path.suffix.lower() in AUDIO_EXTENSIONS
                and _album_file_matches_track(file_path, artist, title)
            ):
                yield file_path


def find_existing_album_track(
    artist: str,
    album_title: str,
    title: str,
    user_id: str | None = None,
    track_context: dict | None = None,
) -> Path | None:
    """Find one matching track inside the configured Albums tree only."""
    return next(iter_album_track_matches(artist, album_title, title, user_id, track_context), None)


def album_audio_file_count(artist: str, album_title: str, user_id: str | None = None) -> int:
    """Count audio files in equivalent folders inside the configured Albums tree."""
    return sum(
        1
        for album_dir in _matching_album_dirs(artist, album_title, user_id=user_id)
        for path in album_dir.iterdir()
        if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS
    )


def album_on_disk(artist: str, album_title: str, user_id: str | None = None) -> bool:
    """Cheap already-have-it check: does the album folder contain any audio?

    Unlike album_track_status, this never touches MusicBrainz. Used by list views
    (e.g. GET /api/watched-artists/{id}/albums) where fetching every release's
    tracklist just to render a badge would hammer MB for nothing.
    """
    return album_audio_file_count(artist, album_title, user_id=user_id) > 0


def watched_album_display_state(
    raw_status: str | None,
    import_status: str | None,
    audio_file_count: int,
    expected_track_count: int | None,
) -> dict:
    """Derive the current album state shown by the followed-artist panel.

    ``watched_artist_albums.status`` records the event that introduced the row:
    seen, queued, or failed. It was never advanced when the linked bulk import
    finished, so presenting it as live state left completed albums saying
    "Queued" forever. Disk contents are authoritative here; the linked import
    supplies expected size and distinguishes waiting from finished-but-partial.
    """
    raw = (raw_status or "seen").strip().lower()
    current_import = (import_status or "").strip().lower()
    actual = max(0, int(audio_file_count or 0))
    try:
        expected = int(expected_track_count) if expected_track_count is not None else None
    except (TypeError, ValueError):
        expected = None
    if expected is not None and expected <= 0:
        expected = None

    detail = f"{actual}/{expected} tracks on disk" if expected else (
        f"{actual} track{'s' if actual != 1 else ''} on disk" if actual else ""
    )

    if expected and actual >= expected:
        display_status = "complete"
    elif current_import == "processing":
        display_status = "downloading"
    elif current_import == "cancelling":
        display_status = "cancelling"
    elif current_import == "pending":
        display_status = "queued"
    elif actual:
        display_status = "incomplete" if expected else "on_disk"
    elif current_import == "cancelled":
        display_status = "cancelled"
    elif current_import in {"completed", "completed_with_errors", "error"}:
        display_status = "failed"
    else:
        display_status = raw

    return {
        "display_status": display_status,
        "status_detail": detail,
        "on_disk": actual > 0,
        "audio_file_count": actual,
        "expected_track_count": expected,
    }


def album_track_numbers(tracks: list[dict]) -> list[int]:
    """Each track's number on its disc, in tracklist order.

    MusicBrainz's `position` is a plain integer even on vinyl (the "A1" lives in
    its separate `number` field), so this is usually just int(position). A
    tracklist from anywhere else may hand over "A1" or nothing at all, and those
    count along their disc instead of crashing the album listing, so side B's
    first track on a ten-track LP is 6, not "B1".
    """
    per_disc: Counter = Counter()
    numbers = []
    for t in tracks:
        disc = t.get("disc_number") or 1
        per_disc[disc] += 1
        position = str(t.get("position") or "").strip()
        numbers.append(int(position) if position.isdigit() else per_disc[disc])
    return numbers


def album_track_status(
    artist: str, album_title: str, tracks: list[dict], user_id: str | None = None, year: str | None = None,
    release_group_mbid: str | None = None, first_release_year: str | None = None,
    from_library: bool | None = None,
) -> dict:
    """Return existing/missing status for tracklist against the target album directory.

    year names a brand-new folder when album_folder_year is on. An existing one
    is reused either way: folder matching ignores brackets, "(2004)" included,
    unless its .albuminfo says it holds a different album (release_group_mbid).
    When a different album already has the plain name, this one gets its year
    (first_release_year, else the pressing's) so the two never share a folder.

    from_library (default: the album_tracks_from_library setting) also counts a
    track as present when the singles duplicate check finds it anywhere in the
    library, for libraries where an organiser such as beets moves album tracks
    out of their folder. Such a track carries in_library=True.
    """
    if from_library is None:
        from_library = get_setting_bool("album_tracks_from_library", False)
    artist_root = get_albums_dir(user_id=user_id) / sanitize_filename(artist)
    target_dir = artist_root / album_folder_name(album_title, year, user_id=user_id, album_artist=artist)
    matched_dirs = _matching_album_dirs(
        artist, album_title, user_id=user_id, release_group_mbid=release_group_mbid,
    )
    disambiguating_year = first_release_year or year
    if (
        target_dir not in matched_dirs
        and is_other_album(target_dir, release_group_mbid)
        and disambiguating_year
    ):
        target_dir = artist_root / album_folder_name(
            album_title, disambiguating_year, user_id=user_id, album_artist=artist, with_year=True)
    # The folder the naming template gives this album is this album's, however
    # unlike the plain name it looks ("1997 - OK Computer [FLAC]").
    if target_dir not in matched_dirs and target_dir.is_dir() and not is_other_album(target_dir, release_group_mbid):
        matched_dirs.insert(0, target_dir)
    # Continue an equivalent existing folder rather than creating e.g.
    # "Lost Souls" beside "Lost Souls EP" and splitting the record in two.
    album_dir = target_dir if target_dir in matched_dirs or not matched_dirs else matched_dirs[0]
    audio_files = [
        p
        for existing_dir in matched_dirs
        for p in existing_dir.iterdir()
        if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS
    ]

    title_counts = album_title_counts(tracks)
    track_numbers = album_track_numbers(tracks)
    track_status = []
    for t, track_number in zip(tracks, track_numbers):
        title = (t.get("title") or "").strip()
        # The performer on this track, which is the release artist on a normal
        # album and somebody else entirely on a compilation.
        track_artist = (t.get("artist") or "").strip() or artist
        stem = _album_track_stem(
            track_artist, title, user_id=user_id, album_artist=artist, album=album_title, year=year,
            track_number=track_number, track_total=t.get("track_total"),
            disc_number=t.get("disc_number"), disc_total=t.get("disc_total"),
        )
        exists_exact = any(
            (existing_dir / f"{stem}{ext}").exists()
            for existing_dir in matched_dirs
            for ext in AUDIO_EXTENSIONS
        )
        exists = bool(
            exists_exact
            or any(_album_file_matches_track(path, track_artist, title) for path in audio_files)
        )
        title_unique = title_counts[album_title_key(title)] <= 1
        # Multi-disc stems are numbered, and a title the release repeats (or that
        # the matcher cannot tell from another: "Song", "Song (Acoustic)") cannot
        # be found by name alone, so the track number tag decides.
        if (t.get("disc_total") or 1) > 1 or not title_unique:
            exists = any(album_repair_files({
                "override_dir": str(folder), "track_artist": track_artist,
                "track_title": title, "track_number": track_number,
                "disc_number": t.get("disc_number") or 1,
                "title_unique": title_unique,
            }) for folder in matched_dirs)
        in_library = False
        if not exists and from_library:
            in_library = check_duplicate(track_artist, title, user_id=user_id) is not None
            exists = in_library
        track_status.append({
            "position": t.get("position"),
            "title": title,
            "artist": track_artist,
            "isrc": t.get("isrc"),
            "disc_number": t.get("disc_number", 1),
            "disc_total": t.get("disc_total", 1),
            "track_total": t.get("track_total"),
            "seconds": t.get("seconds"),
            "exists": exists,
            "in_library": in_library,
        })

    existing_tracks = [t for t in track_status if t["exists"]]
    missing_tracks = [t for t in track_status if not t["exists"]]
    m3u_files = sorted(
        {p.name for existing_dir in matched_dirs for p in existing_dir.glob("*.m3u") if p.is_file()},
        key=str.casefold,
    )
    return {
        "album_dir": album_dir,
        "tracks": track_status,
        "existing_tracks": existing_tracks,
        "missing_tracks": missing_tracks,
        "m3u_files": m3u_files,
    }


def resolve_album_track_repair(
    artist: str, album_title: str, release_mbid: str, track_index: int,
    album_dir: str | None = None, user_id: str | None = None,
    track_title: str | None = None, disc_number: int | None = None,
    track_number: int | None = None,
) -> dict:
    """Resolve a rescue to one pressing, one track and a confined album folder."""
    if not artist.strip() or not album_title.strip() or not release_mbid or track_index < 0:
        raise ValueError("An artist, album, release and valid track selection are required")
    root = get_albums_dir(user_id=user_id)
    candidates = _matching_album_dirs(artist, album_title, user_id=user_id)
    target = Path(album_dir) if album_dir else (
        candidates[0] if candidates else root / sanitize_filename(artist) / sanitize_filename(album_title)
    )
    resolved = resolve_inside(target, root)
    if resolved is None:
        raise ValueError("Album destination must stay inside your Albums directory")
    target_resolved, root_resolved = resolved
    relative = target_resolved.relative_to(root_resolved)
    if len(relative.parts) != 2 or any(p.is_symlink() for p in (target, target.parent)):
        raise ValueError("Album destination must be an artist/album folder without symlinks")
    expected = root / sanitize_filename(artist) / sanitize_filename(album_title)
    if target != expected and target not in candidates:
        raise ValueError("Album destination does not match the selected artist and album")

    info_path = target / ".albuminfo"
    if info_path.is_symlink():
        raise ValueError("Album info must not be a symlink")
    info = json.loads(info_path.read_text(encoding="utf-8")) if info_path.exists() else {}
    if info.get("release_mbid") and info["release_mbid"] != release_mbid:
        raise ValueError("This folder belongs to a different pressing; reopen its album track list")
    release = fetch_album_release(release_mbid)
    tracks = release["tracks"]
    if track_index >= len(tracks):
        raise ValueError("The selected album track no longer exists; reload the track list")
    track = tracks[track_index]
    number = album_track_numbers(tracks)[track_index]
    resolved_disc = int(track.get("disc_number") or 1)
    disc_total = int(track.get("disc_total") or 1)
    if (
        track_title is not None and track_title != track["title"]
        or disc_number is not None and disc_number != resolved_disc
        or track_number is not None and track_number != number
    ):
        raise ValueError("The selected album track has changed; reload the track list")
    return {
        "override_dir": str(target), "release_mbid": release_mbid,
        "album_artist": info.get("artist") or artist,
        "album_name": info.get("album") or album_title,
        "track_artist": track.get("artist") or artist,
        "track_title": track["title"], "track_number": number,
        "track_total": int(track.get("track_total") or len(tracks)),
        "disc_number": resolved_disc, "disc_total": disc_total,
        "year": info.get("year") or release.get("year") or None,
        "title_unique": album_title_counts(tracks)[album_title_key(track["title"])] <= 1,
        "stem_unique": album_stem_counts(tracks)[album_stem_key(track["title"])] <= 1,
    }


def album_repair_files(context: dict) -> list[Path]:
    """Find this track only in its destination, distinguishing numbered discs."""
    from mutagen import File as MutagenFile
    from mutagen import MutagenError
    target = Path(context["override_dir"])
    matches = []
    if not target.exists():
        return matches
    for path in target.iterdir():
        if path.is_symlink() or not path.is_file() or path.suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        if not _album_file_matches_track(path, context["track_artist"], context["track_title"]):
            continue
        # A wrong recording can also have wrong numbering. A unique release
        # title identifies it without trusting those tags; repeated titles need
        # the extra disc/track evidence to distinguish their local copies.
        if context.get("title_unique"):
            matches.append(path)
            continue
        try:
            tags = MutagenFile(str(path), easy=True)
            for key, expected in (("tracknumber", context["track_number"]), ("discnumber", context["disc_number"])):
                values = tags.get(key) if tags else None
                if values and int(str(values[0]).split("/")[0]) != expected:
                    break
            else:
                matches.append(path)
        except (MutagenError, ValueError, OSError):
            # An untagged bad download can still be rescued by its filename.
            matches.append(path)
    return matches


def _write_albuminfo(album_dir: Path, info: dict) -> None:
    """Write a .albuminfo sidecar so the picker can restore MBID context without
    a DB, unless one is there already. Atomic (mkstemp + rename), so a crash
    mid-write leaves nothing corrupt."""
    albuminfo_path = album_dir / ".albuminfo"
    if albuminfo_path.exists():
        return
    tmp_fd, tmp_path = tempfile.mkstemp(dir=album_dir, suffix=".albuminfo.tmp")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(info, indent=2))
        Path(tmp_path).rename(albuminfo_path)
        set_file_permissions(albuminfo_path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)


def queue_album_download(
    artist: str,
    album_title: str,
    release_mbid: str,
    make_m3u: bool = False,
    m3u_name: str = "",
    convert_audio: bool | None = None,
    user_id: str | None = None,
    *,
    source_id: str | None = None,
    source_album_id: str | None = None,
    track_indexes: list[int] | None = None,
) -> dict:
    """Queue a full album for download.

    Fetches the tracklist from MusicBrainz (or, with source_album_id, from the
    source that lists the album itself, and release_mbid is then empty),
    creates a bulk import job routed to
    Albums/Artist/Album/ instead of the normal Singles layout, and queues only
    the tracks not already present. Returns the same dict shape the
    /api/albums/download route has always returned (import_id, track_count,
    queued_count, existing_count, missing_count, album_dir, plus optional
    warning/m3u/already_queued fields).

    track_indexes, when given, are the places in the tracklist (0-based) that
    were ticked in the album browser; only missing tracks among them queue.

    Raises AlbumTracklistUnavailable if MusicBrainz has no tracklist for the
    release.
    """
    if source_album_id:
        release = fetch_source_album(source_id or "", source_album_id)
    else:
        release = fetch_album_release(release_mbid)
    tracks = release["tracks"]
    album_year = release["year"]
    if not tracks:
        raise AlbumTracklistUnavailable("Could not fetch tracklist from MusicBrainz")

    status = album_track_status(
        artist, album_title, tracks, user_id=user_id, year=album_year,
        release_group_mbid=release.get("release_group_mbid"),
        first_release_year=release.get("first_release_year"),
    )
    album_dir = status["album_dir"]
    missing_tracks = status["missing_tracks"]
    if track_indexes is not None:
        picked = set(track_indexes)
        missing_tracks = [
            t for i, t in enumerate(status["tracks"]) if not t["exists"] and i in picked
        ]
    # Missing, but left unticked: not on disk, and not wanted either.
    unpicked = len(status["missing_tracks"]) - len(missing_tracks)
    album_dir.mkdir(parents=True, exist_ok=True)
    # The workers will ask whether each title repeats; they need not ask MusicBrainz.
    remember_release_tracks(release_mbid, tracks)

    info = {
        "artist": artist,
        "album": album_title,
        "release_mbid": release_mbid or None,
        # The album itself, any pressing: what tells this folder
        # apart from another album that happens to share its name.
        "release_group_mbid": release.get("release_group_mbid"),
        "year": album_year,
    }
    if source_album_id:
        # Read back when the import starts, to take each track from that album.
        info.update({"source": source_id, "source_album_id": source_album_id})
    _write_albuminfo(album_dir, info)

    # Refuse to queue if an in-flight import is already targeting this album directory.
    # Catches double-clicks and impatient re-submissions before any files have landed.
    with db_conn() as conn:
        inflight = conn.execute(
            """SELECT id FROM bulk_imports
               WHERE override_dir = ?
                 AND status IN ('pending', 'processing')
                 AND completed_at IS NULL
               LIMIT 1""",
            (str(album_dir),),
        ).fetchone()
    if inflight:
        return {
            "import_id": inflight[0],
            "track_count": len(tracks),
            "queued_count": len(missing_tracks),
            "existing_count": len(status["existing_tracks"]),
            "missing_count": len(status["missing_tracks"]),
            "album_dir": str(album_dir),
            "warning": "Download already in progress for this album.",
            "already_queued": True,
        }

    # Queue only missing tracks; already-present tracks are left as-is.
    # ISRC list runs parallel to track_pairs (same list, same order) so the bulk
    # importer can try the exact studio recording before falling back to free text.
    # Search for the credited performer, not the sleeve. On a Various Artists
    # compilation the two are wildly different, and hunting for
    # "Various Artists - Song" finds precisely nothing.
    track_pairs = [(t.get("artist") or artist, t["title"]) for t in missing_tracks]
    track_isrcs = [t.get("isrc") for t in missing_tracks]
    # Each track's place on the release, so a top-up tags track 7 as 7 rather
    # than as the third thing it happened to queue.
    for t, number in zip(status["tracks"], album_track_numbers(status["tracks"])):
        t["track_number"] = number
    track_positions = [
        {
            "track_number": t["track_number"],
            "track_total": t.get("track_total"),
            "disc_number": t["disc_number"],
            "disc_total": t["disc_total"],
            "seconds": t.get("seconds"),
        }
        for t in missing_tracks
    ]

    if not track_pairs:
        updated_m3u = None
        if make_m3u:
            updated_m3u = rebuild_album_m3u(album_dir, m3u_name or f"{artist} - {album_title}")
        nothing = ("None of the ticked tracks are missing. Nothing queued." if unpicked
                   else "Album already exists on disk. Nothing queued.")
        return {
            "import_id": None,
            "track_count": len(tracks),
            "queued_count": 0,
            "existing_count": len(status["existing_tracks"]),
            "missing_count": len(status["missing_tracks"]),
            "album_dir": str(album_dir),
            "m3u_updated": bool(updated_m3u),
            "m3u_path": str(updated_m3u) if updated_m3u else None,
            "warning": nothing + (" Existing M3U updated." if updated_m3u else ""),
        }

    from ingest.bulk_import import start_bulk_import_for_tracks
    try:
        import_id = start_bulk_import_for_tracks(
            tracks=track_pairs,
            track_isrcs=track_isrcs,
            track_positions=track_positions,
            convert_audio=convert_audio,
            user_id=user_id,
            override_dir=str(album_dir),
            album_release_mbid=release_mbid or None,
            album_total_tracks=len(tracks),
            album_year=album_year,
            album_title=album_title,
            album_artist=artist,
            album_release_title=release.get("title"),
            priority_source=source_id if source_album_id else None,
        )
    except sqlite3.IntegrityError:
        # Someone else got there between our check above and this insert. The
        # partial unique index caught it, so report their import rather than
        # queueing the same album into the same folder twice.
        with db_conn() as conn:
            winner = conn.execute(
                """SELECT id FROM bulk_imports
                   WHERE override_dir = ?
                     AND status IN ('pending', 'processing')
                     AND completed_at IS NULL
                   LIMIT 1""",
                (str(album_dir),),
            ).fetchone()
        return {
            "import_id": winner[0] if winner else None,
            "track_count": len(tracks),
            "queued_count": len(missing_tracks),
            "existing_count": len(status["existing_tracks"]),
            "missing_count": len(status["missing_tracks"]),
            "album_dir": str(album_dir),
            "warning": "Download already in progress for this album.",
            "already_queued": True,
        }

    # If M3U requested, store the album details so create_bulk_playlist can pick it up.
    # We repurpose the existing create_playlist + playlist_name mechanism.
    if make_m3u:
        playlist_label = m3u_name or f"{artist} - {album_title}"
        if playlist_label.lower().endswith(".m3u"):
            playlist_label = playlist_label[:-4]
        playlist_label = sanitize_playlist_name(playlist_label, f"{artist} - {album_title}")
        with db_conn() as conn:
            conn.execute(
                "UPDATE bulk_imports SET create_playlist = 1, playlist_name = ? WHERE id = ?",
                (playlist_label, import_id)
            )
            conn.commit()

    warning = f"{len(status['existing_tracks'])} track(s) already existed; queued {len(track_pairs)} missing track(s)."
    if unpicked:
        warning += f" {unpicked} unticked track(s) left out."
    return {
        "import_id": import_id,
        "track_count": len(tracks),
        "queued_count": len(track_pairs),
        "existing_count": len(status["existing_tracks"]),
        "missing_count": len(status["missing_tracks"]),
        "album_dir": str(album_dir),
        "warning": warning,
    }


ATMOS_SUFFIX = " (Dolby Atmos)"


def queue_atmos_album(artist: str, album_title: str, release_mbid: str, user_id: str | None = None) -> dict:
    """Queue the album's Dolby Atmos release, beside the stereo one.

    Its own folder ("Album (Dolby Atmos)") and its own album tag, so Plex never
    merges the two copies of each song; untouched, never converted; and fetched
    whole from Usenet or torrents or not at all, since nothing else carries it
    and searching track by track would only find the stereo songs again.
    Returns {atmos_import_id, atmos_dir} and a warning when there is nothing
    to do: no source that fetches whole releases, the folder already holds
    audio, or one is already on its way.
    """
    from ingest.bulk_import import start_bulk_import_for_tracks
    fetchers = [s.id for s in sources.SOURCES.values() if s.fetch_album and s.enabled()]
    if not fetchers:
        return {"atmos_import_id": None,
                "atmos_warning": "No Dolby Atmos version: switch on Prowlarr or Torrents to look for one."}

    release = fetch_album_release(release_mbid)
    if not release["tracks"]:
        raise AlbumTracklistUnavailable("Could not fetch tracklist from MusicBrainz")
    # The folder sits beside the stereo album's, wherever that went. Only the
    # folder is wanted: the stereo songs in the library are not the Atmos copy.
    status = album_track_status(
        artist, album_title, release["tracks"], user_id=user_id, year=release["year"],
        release_group_mbid=release.get("release_group_mbid"),
        first_release_year=release.get("first_release_year"),
        from_library=False,
    )
    atmos_dir = status["album_dir"].with_name(status["album_dir"].name + ATMOS_SUFFIX)
    result = {"atmos_import_id": None, "atmos_dir": str(atmos_dir)}
    if atmos_dir.is_dir() and any(p.suffix.lower() in AUDIO_EXTENSIONS for p in atmos_dir.iterdir()):
        return {**result, "atmos_warning": "The Dolby Atmos version is already in its folder."}
    # But the tracklist is the original album's: an Atmos mix is of the record,
    # not of the anniversary box an album download prefers, and a 12-track Atmos
    # release against a 45-track box would be turned down as a quarter short.
    original = original_release_of_group(release["release_group_mbid"]) if release.get("release_group_mbid") else None
    if original and original != release_mbid:
        first = fetch_album_release(original)
        if first["tracks"]:
            release_mbid, release = original, first
    tracks = release["tracks"]
    atmos_dir.mkdir(parents=True, exist_ok=True)
    _write_albuminfo(atmos_dir, {
        "artist": artist,
        # The album tag the tracks get, so the two versions stay two albums.
        "album": album_title + ATMOS_SUFFIX,
        "release_mbid": release_mbid,
        "release_group_mbid": release.get("release_group_mbid"),
        "year": release["year"],
    })
    remember_release_tracks(release_mbid, tracks)

    numbers = album_track_numbers(tracks)
    try:
        import_id = start_bulk_import_for_tracks(
            tracks=[(t.get("artist") or artist, t["title"]) for t in tracks],
            track_positions=[{
                "track_number": number, "track_total": t.get("track_total"),
                "disc_number": t.get("disc_number"), "disc_total": t.get("disc_total"), "seconds": t.get("seconds"),
            } for t, number in zip(tracks, numbers)],
            convert_audio=False,
            user_id=user_id,
            preferred_sources=",".join(fetchers),
            override_dir=str(atmos_dir),
            album_release_mbid=release_mbid,
            album_total_tracks=len(tracks),
            album_year=release["year"],
            album_title=album_title,
            album_artist=artist,
            album_release_title=release.get("title"),
            atmos=True,
        )
    except sqlite3.IntegrityError:
        return {**result, "atmos_warning": "The Dolby Atmos version is already on its way."}
    return {**result, "atmos_import_id": import_id}
