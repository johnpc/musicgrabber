"""Binning songs from the library: one album's worth at a time, and only ever to the bin.

MusicGrabber never deletes. `core.utils.move_to_trash` moves, Restore (the bin's
job) moves back, and this module is the "Manage" page's way of asking for the
first. It owns the rules the page cannot be trusted to keep:

1. **One album per request.** Tracks of one artist's one album, or one artist's
   loose tracks (no album tag). Judged on the index's `artist_key` and `album`,
   so a folder name cannot talk its way past it. Anything wider is a 409.
2. **Watched tracks need an answer.** A file a watched playlist or artist
   fetched would be fetched again at the next refresh, so the caller says
   "ignore" (never again) or "refetch" (let the refresh have another go), or
   gets a 409 listing who owns what.
3. **Nothing moves unless everything checks out.** Every 400, 403, 404 and 409
   comes before the first file leaves its folder.

After the audio, the leftovers (cover art, .cue, album .m3u) follow it into the
bin if the folder has no music left at any depth, so Restore brings the whole
album back and no husk of a folder is left behind.
"""

import os
import sqlite3
from pathlib import Path

from core import utils as core_utils
from core.constants import AUDIO_EXTENSIONS, LIBRARY_AUDIO_EXTENSIONS, MANAGE_BIN_MAX_TRACKS, MUSIC_DIR
from core.db import db_conn
from core.paths import clean_relative
from core.settings import get_setting
from downloads.m3u import rebuild_playlist_m3u_from_row
from downloads.media_servers import trigger_jellyfin_scan, trigger_navidrome_scan, trigger_plex_scan
from ingest.job_control import set_watched_track_ignored, watched_track_of_job
from library import library_index

WATCHED_ANSWERS = (None, "ignore", "refetch")

# Anything that is music to the library, or to MusicGrabber, keeps a folder from being swept.
_AUDIO_SUFFIXES = frozenset(AUDIO_EXTENSIONS) | frozenset(LIBRARY_AUDIO_EXTENSIONS)

# A folder is only swept this far below the music root or deeper: never the root,
# never Singles/ or any other top-level folder.
_SWEEP_MIN_DEPTH = 2
# Parents of an emptied folder (CD1, CD2) are looked at too, but only from here
# down, so the artist's own folder is never swept because its last album left.
_CLIMB_MIN_DEPTH = 3

_KINDS = {"watched_playlist": "playlist", "watched_artist": "artist"}
# Spelled out per kind rather than built from table names, so every query is plain to read.
_BY_PATH = {
    "watched_playlist": "SELECT playlist_id, track_hash FROM watched_playlist_tracks WHERE resolved_path = ?",
    "watched_artist": "SELECT artist_id, track_hash FROM watched_artist_tracks WHERE resolved_path = ?",
}
_BY_JOB = {
    "watched_playlist": "SELECT playlist_id, track_hash FROM watched_playlist_tracks WHERE job_id = ?",
    "watched_artist": "SELECT artist_id, track_hash FROM watched_artist_tracks WHERE job_id = ?",
}
_CLEAR_DOWNLOADED = {
    "watched_playlist": "UPDATE watched_playlist_tracks SET downloaded_at = NULL WHERE playlist_id = ? AND track_hash = ?",
    "watched_artist": "UPDATE watched_artist_tracks SET downloaded_at = NULL WHERE artist_id = ? AND track_hash = ?",
}


class BinError(ValueError):
    """A refusal, with the HTTP status for the route and a str or dict detail."""

    def __init__(self, status: int, detail):
        super().__init__(detail["message"] if isinstance(detail, dict) else detail)
        self.status = status
        self.detail = detail


def _clean(paths: list[str]) -> list[str]:
    if not paths:
        raise BinError(400, "Pick at least one track")
    if len(paths) > MANAGE_BIN_MAX_TRACKS:
        raise BinError(400, f"That is more than {MANAGE_BIN_MAX_TRACKS} tracks at once; pick fewer")
    cleaned = []
    for value in paths:
        try:
            rel = clean_relative(value, strict=True)
        except ValueError:
            raise BinError(400, "Invalid path") from None
        if not rel:
            raise BinError(400, "No path given")
        cleaned.append(rel)
    if len(set(cleaned)) != len(cleaned):
        raise BinError(400, "The same track is listed more than once")
    return cleaned


def _vet(user_id: str | None, root: Path, rels: list[str]) -> tuple[dict[str, Path], dict[str, tuple[str, str]]]:
    """Absolute file and (artist_key, album) per path, or a 404 for the first that fails."""
    groups = library_index.groups_by_path(root, rels)
    files = {}
    for rel in rels:
        if rel not in groups:
            raise BinError(404, f"Not in the library index: {rel}")
        # The same guard as every other route that touches a file: a regular
        # file, not a symlink swapped in since the index last looked, inside the root.
        full = core_utils.authoritative_audio_file(
            str(root / rel), user_id=user_id, extensions=LIBRARY_AUDIO_EXTENSIONS,
        )
        if not full:
            raise BinError(404, f"File not found on disk: {rel}")
        files[rel] = full
    return files, groups


def _check_one_album(groups: dict[str, tuple[str, str]]) -> None:
    albums = {(artist_key, album.casefold()) for artist_key, album in groups.values()}
    if len(albums) > 1:
        artists = {artist_key for artist_key, _album in albums}
        what = "artists" if len(artists) > 1 else "albums"
        raise BinError(409, {
            "reason": "mixed",
            "message": (
                f"Those tracks span {len(albums)} different {what}. Pick tracks from one artist's "
                "one album (or one artist's loose tracks) and try again."
            ),
        })


def _track_owner_name(conn, owner_type: str, owner_id: str, track_hash: str) -> str | None:
    """The watched playlist or artist's name, if it still has this track on its books.

    A playlist track the upstream playlist has dropped (removed_at) is not coming
    back, so it has no say in what happens to its file.
    """
    if owner_type == "watched_playlist":
        row = conn.execute(
            """SELECT wp.name FROM watched_playlist_tracks t
               JOIN watched_playlists wp ON wp.id = t.playlist_id
               WHERE t.playlist_id = ? AND t.track_hash = ? AND t.removed_at IS NULL""",
            (owner_id, track_hash),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT wa.name FROM watched_artist_tracks t
               JOIN watched_artists wa ON wa.id = t.artist_id
               WHERE t.artist_id = ? AND t.track_hash = ?""",
            (owner_id, track_hash),
        ).fetchone()
    return None if row is None else (row[0] or owner_id)


def watched_owners(conn, file_path: Path) -> dict[tuple[str, str, str], str]:
    """{(owner_type, owner_id, track_hash): name} for the watched tracks behind a file.

    A file is tied to a watched track by the path the track last resolved to, by
    the job that fetched it (jobs.final_path -> the track's job_id), and by the
    acquisition target that job was created for, which outlives "Clear queue".
    A file nobody fetched on a watch's behalf has no owner.
    """
    path = str(file_path)
    job_ids = [row[0] for row in conn.execute("SELECT id FROM jobs WHERE final_path = ?", (path,))]
    found: set[tuple[str, str, str]] = set()
    for owner_type in _BY_PATH:
        queries = [(_BY_PATH[owner_type], path)] + [(_BY_JOB[owner_type], job_id) for job_id in job_ids]
        for sql, value in queries:
            for owner_id, track_hash in conn.execute(sql, (value,)):
                found.add((owner_type, owner_id, track_hash))
    for job_id in job_ids:
        linked = watched_track_of_job(conn, job_id)
        if linked:
            found.add(linked)
    owners = {}
    for owner_type, owner_id, track_hash in found:
        name = _track_owner_name(conn, owner_type, owner_id, track_hash)
        if name is not None:
            owners[(owner_type, owner_id, track_hash)] = name
    return owners


def _watched_conflict(by_path: dict[str, dict]) -> dict | None:
    """The 409 detail naming who owns what, or None when no path has an owner."""
    grouped: dict[tuple[str, str], dict] = {}
    for rel, owners in by_path.items():
        for (owner_type, owner_id, _hash), name in owners.items():
            entry = grouped.setdefault((owner_type, owner_id), {
                "type": _KINDS[owner_type], "id": owner_id, "name": name, "paths": [],
            })
            if rel not in entry["paths"]:
                entry["paths"].append(rel)
    if not grouped:
        return None
    owners = list(grouped.values())
    names = ", ".join(f"{o['name']} ({len(o['paths'])})" for o in owners)
    return {
        "reason": "watched",
        "message": (
            f"These tracks are kept up by a watched playlist or artist: {names}. Say whether to ignore "
            "them for good, or let the next refresh fetch them again."
        ),
        "owners": owners,
    }


def _record_binned(binned: dict[str, Path], by_path: dict[str, dict], watched: str | None) -> None:
    """Bring the database in line with the files that really left: jobs, then watched tracks, then M3Us."""
    tracks: dict[tuple[str, str, str], None] = {}
    for rel in binned:
        tracks.update(dict.fromkeys(by_path.get(rel, {})))
    playlists = set()
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        for full in binned.values():
            conn.execute("UPDATE jobs SET file_deleted = 1 WHERE final_path = ?", (str(full),))
        if watched:
            for owner_type, owner_id, track_hash in tracks:
                # Cleared either way: a refresh refetches what is not marked downloaded,
                # and an ignored track still must not linger in its playlist's M3U.
                conn.execute(_CLEAR_DOWNLOADED[owner_type], (owner_id, track_hash))
                if watched == "ignore":
                    set_watched_track_ignored(conn, owner_type, owner_id, track_hash, True)
                if owner_type == "watched_playlist":
                    playlists.add(owner_id)
        conn.commit()
        rows = [
            conn.execute(
                """SELECT wp.id, wp.name, wp.make_m3u, wp.use_playlists_dir, wp.sync_mode,
                          wp.custom_subdir, wp.user_id
                   FROM watched_playlists wp WHERE wp.id = ? AND wp.make_m3u = 1""",
                (playlist_id,),
            ).fetchone()
            for playlist_id in sorted(playlists)
        ]
    for row in filter(None, rows):
        try:
            rebuild_playlist_m3u_from_row(row)
        except Exception as error:
            # The files are already in the bin; a stubborn playlist file is not worth a 500.
            print(f"[library-bin] M3U rebuild for watched playlist {row['id']} failed: {type(error).__name__}: {error}")


def _depth(folder: Path, root: Path) -> int:
    return len(folder.relative_to(root).parts)


def _holds_audio(folder: Path) -> bool:
    for _dirpath, _dirs, names in os.walk(folder):
        if any(Path(name).suffix.lower() in _AUDIO_SUFFIXES for name in names):
            return True
    return False


def _sweep_candidates(root: Path, binned: list[Path]) -> list[Path]:
    """The folders that held binned files, and the disc folders' parents, deepest first."""
    folders = set()
    for full in binned:
        folder = full.parent
        while folder != root and folder.is_relative_to(root):
            folders.add(folder)
            if _depth(folder.parent, root) < _CLIMB_MIN_DEPTH:
                break
            folder = folder.parent
    return sorted(folders, key=lambda f: (-_depth(f, root), str(f)))


def _sweep(user_id: str | None, root: Path, binned: list[Path], failed: list[dict]) -> list[str]:
    swept = []
    for folder in _sweep_candidates(root, binned):
        # Pruned already when its last file went, or never was what we thought it was.
        if _depth(folder, root) < _SWEEP_MIN_DEPTH or folder.is_symlink() or not folder.is_dir():
            continue
        if _holds_audio(folder):
            continue
        leftovers = sorted(
            Path(dirpath) / name
            for dirpath, _dirs, names in os.walk(folder)
            for name in names
        )
        for leftover in leftovers:
            # A sidecar .lrc rides along with its track and may already have gone.
            if leftover.is_symlink() or not leftover.is_file():
                continue
            rel = leftover.relative_to(root).as_posix()
            if core_utils.move_to_trash(leftover, user_id=user_id):
                swept.append(rel)
            else:
                failed.append({"path": rel, "reason": "Left behind: MusicGrabber could not move it to the bin"})
        # Empty subfolders (move_to_trash only tidies the ones it emptied), then the folder and its empty parents.
        for dirpath, _dirs, _names in os.walk(folder, topdown=False):
            try:
                Path(dirpath).rmdir()
            except OSError:
                pass
        core_utils.prune_empty_parents(folder, root)
    return swept


def _tell_media_servers(user_id: str | None) -> None:
    for trigger in (trigger_navidrome_scan, trigger_jellyfin_scan, trigger_plex_scan):
        try:
            trigger(user_id=user_id)
        except Exception as error:
            print(f"[library-bin] {trigger.__name__} failed: {type(error).__name__}: {error}")


def bin_tracks(user_id: str | None, paths: list[str], watched: str | None = None) -> dict:
    """Move one album's selected tracks to the bin. Raises BinError before moving anything if the request is off."""
    if watched not in WATCHED_ANSWERS:
        raise BinError(400, "watched must be \"ignore\", \"refetch\", or left out")
    rels = _clean(paths)
    root = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    files, groups = _vet(user_id, root, rels)
    _check_one_album(groups)

    with db_conn() as conn:
        by_path = {rel: watched_owners(conn, full) for rel, full in files.items()}
    if watched is None:
        conflict = _watched_conflict(by_path)
        if conflict:
            raise BinError(409, conflict)

    binned: dict[str, Path] = {}
    failed: list[dict] = []
    for rel in rels:
        if core_utils.move_to_trash(files[rel], user_id=user_id):
            binned[rel] = files[rel]
        else:
            failed.append({"path": rel, "reason": "MusicGrabber could not move it to the bin, so it has been left where it is"})

    _record_binned(binned, by_path, watched)
    swept = _sweep(user_id, root, list(binned.values()), failed)
    if binned or swept:
        _tell_media_servers(user_id)
    print(f"[library-bin] binned {len(binned)}, swept {len(swept)}, failed {len(failed)}")
    return {"binned": [{"path": rel} for rel in binned], "swept": swept, "failed": failed}
