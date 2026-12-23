"""
MusicGrabber - Watched Playlists

Playlist refresh and the background scheduler. Recognising and reading a
playlist link is the importers' job (platforms/), reached through their registry.
"""

import html
import pathlib
import re
import shutil
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from fastapi import HTTPException

from core.constants import (
    WATCHED_HISTORY_RECHECK_HOURS,
    WATCHED_GONE_STRIKES_BEFORE_PAUSE,
    AUDIO_EXTENSIONS,
    MAX_AUTO_ACQUISITION_CYCLES,
)
from core.auth import account_is_admin
from core.db import db_conn
from ingest.watch_scheduler import (
    WatchScheduler, acquire_refresh_lock, deleted_mid_refresh, finish_error,
    finish_success, running_state, set_stage,
)
from ingest.bulk_import import start_bulk_import_for_tracks
from library.library_mount import library_problem
import platforms
from platforms.base import PlaylistRead, read_lengths, with_details
from downloads.m3u import rebuild_watched_playlist_m3u
from core.settings import (
    get_playlists_dir, get_setting_bool, get_download_dir,
    resolve_custom_subdir,
)
from core.utils import (
    hash_track, sanitize_filename,
    check_duplicate, file_title_answers, sanitize_playlist_name,
)
from downloads.m3u import _tag_track_comment
from downloads.media_servers import check_navidrome_duplicate, check_lidarr_duplicate
from toolkit.matching import artist_within, core_string


# What may follow the lead artist in a longer credit: "Lady Gaga & Bruno Mars",
# "A, B", "A and B", "A x B".
_CREDIT_JOINER = re.compile(r"^\s*(?:[,&;/+]|and\b|x\b|with\b)", re.IGNORECASE)


def _title_key(title: str) -> str:
    return " ".join((title or "").lower().split())


def _same_credit_bar_guests(one: str, other: str) -> bool:
    """True when one artist credit is the other with more names on the end."""
    short, long = sorted(((one or "").strip().lower(), (other or "").strip().lower()), key=len)
    return bool(short) and long.startswith(short) and bool(_CREDIT_JOINER.match(long[len(short):]))


def keep_known_credits(tracks: list[tuple[str, str]], tracked: dict) -> list[tuple[str, str]]:
    """Give a track the artist wording this playlist already knows it by.

    A service can credit one track two ways from one visit to the next (Amazon's
    two page layouts: "Lady Gaga" on one, "Lady Gaga & Bruno Mars" on the other).
    Tracks are identified by artist and title, so the reworded credit would read
    as one track removed and another added, and in mirror mode the file would
    go with it. When an incoming track is unknown, and exactly one known track
    with the same title has just vanished and differs only by guests on the end
    of the credit, it is the same track: carry on under the stored wording.
    """
    incoming = {hash_track(artist, title) for artist, title in tracks}
    vanished: dict[str, list] = {}
    for track_hash, row in tracked.items():
        if track_hash not in incoming and row["artist"] and row["title"]:
            vanished.setdefault(_title_key(row["title"]), []).append(row)
    if not vanished:
        return tracks

    kept = []
    for artist, title in tracks:
        if hash_track(artist, title) not in tracked:
            matches = [
                row for row in vanished.get(_title_key(title), [])
                if _same_credit_bar_guests(artist, row["artist"])
            ]
            if len(matches) == 1:
                row = matches[0]
                vanished[_title_key(title)].remove(row)
                artist, title = row["artist"], row["title"]
        kept.append((artist, title))
    return kept


def _same_act(one: str, other: str) -> bool:
    return core_string(one) == core_string(other) != "" or artist_within(one, other)


_FILE_NUMBER_RE = re.compile(r"^\d{1,3}[.\s]+(?:-\s+)?")


def _filed_as(stem: str, artist: str, title: str) -> bool:
    """Whether an "Artist - Title" file name is this track, allowing for a track
    number or the artist's name in front of the title."""
    # With the number and without: "10 Oasis - Wonderwall", but also "50 Cent - Candy Shop".
    # Nothing in a name tells those apart, so an act called just "Cent" would be handed
    # 50 Cent's file, if they ever shared a title. Refusing would refetch numbered folders.
    for name in dict.fromkeys((stem, _FILE_NUMBER_RE.sub("", stem))):
        f_artist, dash, f_title = name.partition(" - ")
        if not dash or not _same_act(artist, f_artist):
            continue
        titles = [f_title, re.sub(r"^\d{1,3}\s+-\s+", "", f_title)]
        head, dash, tail = titles[1].partition("- ")
        if dash and _same_act(artist, head):
            titles.append(tail)
        if titles[1].casefold().startswith(f_artist.casefold() + " "):
            titles.append(titles[1][len(f_artist):])
        if any(file_title_answers(title, name) for name in titles):
            return True
    return False


def _find_track_in_dir(track_dir: pathlib.Path, artist: str, title: str) -> pathlib.Path | None:
    """Find a track's file in a folder by exact stem, then fuzzy match. None if absent."""
    if not track_dir.exists():
        return None

    stem = f"{sanitize_filename(artist or 'Unknown Artist')} - {sanitize_filename(title or 'Unknown Title')}"
    for ext in AUDIO_EXTENSIONS:
        candidate = track_dir / f"{stem}{ext}"
        if candidate.exists():
            return candidate

    # Looser fallback so metadata wobble does not hide real files. The song and
    # its version must still agree: a live "Drive" is not the studio one.
    if not artist or not title:
        return None
    for ext in AUDIO_EXTENSIONS:
        for p in track_dir.glob(f"*{ext}"):
            if _filed_as(p.stem, artist, title):
                return p
    return None


def _find_playlist_file(playlist_name: str, artist: str, title: str, user_id: str | None = None) -> pathlib.Path | None:
    """Find a track's file inside Playlists/<playlist_name>/, or None if absent."""
    playlists_dir = get_playlists_dir(user_id=user_id)
    if not playlists_dir:
        return None
    return _find_track_in_dir(playlists_dir / sanitize_filename(playlist_name), artist, title)


def _locate_local_track_file(
    playlist_name: str,
    use_playlists_dir: bool,
    artist: str,
    title: str,
    job_artist: str = "",
    job_title: str = "",
    user_id: str | None = None,
    resolved_path: str | None = None,
    lidarr_cache: dict | None = None,
) -> tuple[bool, pathlib.Path | None]:
    """Resolve a local file for this watched track.

    Returns (found, local_path). found means "the track exists somewhere and should
    not be re-downloaded"; local_path is the actual on-disk file when we have one
    (so callers can store it and stamp COMMENT tags), or None when only Navidrome
    vouches for it (we can't tag a file we can't see).

    Checks the stored resolved_path first (covers tracks found in album folders or
    other non-Singles locations), then MusicGrabber's own library, then falls back
    to Navidrome and Lidarr. Synthetic relative paths still prove the track exists
    and block a duplicate download; absolute paths are retained for M3U rebuilding
    even when the media path is not mounted into this container.
    """
    # Fastest check: if we recorded exactly where the file landed, trust it
    if resolved_path:
        rp = pathlib.Path(resolved_path)
        if rp.is_absolute() and rp.exists():
            return True, rp

    pairs = []
    for a, t in ((job_artist, job_title), (artist, title)):
        a = (a or "").strip()
        t = (t or "").strip()
        if a and t and (a, t) not in pairs:
            pairs.append((a, t))

    for a, t in pairs:
        dupe = check_duplicate(a, t, user_id=user_id)
        if dupe:
            return True, dupe
        if use_playlists_dir:
            pf = _find_playlist_file(playlist_name, a, t, user_id=user_id)
            if pf:
                return True, pf

    # Search and download dedupe consult both services, so refresh must do the
    # same or a Lidarr-only track loops forever as "missing". An absolute path is
    # useful to an M3U even when MusicGrabber cannot stat it (different container
    # path namespace); a relative sentinel proves existence but is not writable.
    for a, t in pairs:
        external_path = check_navidrome_duplicate(a, t, user_id=user_id)
        if external_path is not None:
            usable_path = external_path if external_path.is_absolute() else None
            return True, usable_path

    for a, t in pairs:
        if lidarr_cache is None:
            external_path = check_lidarr_duplicate(a, t, user_id=user_id)
        else:
            external_path = check_lidarr_duplicate(
                a, t, user_id=user_id, cache=lidarr_cache
            )
        if external_path is not None:
            usable_path = external_path if external_path.is_absolute() else None
            return True, usable_path

    return False, None


class _PendingWrites:
    """Writes a refresh has decided on, held back until its slow lookups are done.

    The diff and reconcile passes walk the disk, ask Navidrome and Lidarr, and
    rewrite tags; none of it belongs inside a write transaction, because SQLite
    has exactly one writer and everyone else (login included) queues behind it.
    So those passes write here instead of to a connection, and flush() applies
    everything in short batches afterwards, as the watched artist refresh does.

    It quacks like enough of a connection (execute, commit) for the helpers that
    only ever write, so they take it as their conn unchanged.
    """

    BATCH = 50

    def __init__(self) -> None:
        self.writes: list[tuple[str, tuple]] = []
        self.tags: list[tuple[pathlib.Path, str, str]] = []

    def execute(self, sql: str, params: tuple = ()) -> None:
        self.writes.append((sql, params))

    def commit(self) -> None:
        """Nothing to commit yet; flush() does the real thing."""

    def tag_later(self, local_file: pathlib.Path, artist: str, title: str) -> None:
        self.tags.append((local_file, artist, title))

    def flush(self) -> None:
        with db_conn() as conn:
            for i in range(0, len(self.writes), self.BATCH):
                for sql, params in self.writes[i:i + self.BATCH]:
                    conn.execute(sql, params)
                conn.commit()
        self.writes.clear()
        # Tags read which playlists a track is downloaded on, so they wait until
        # the rows saying so are committed. A read connection takes no write lock.
        if self.tags:
            with db_conn() as conn:
                conn.row_factory = sqlite3.Row
                for local_file, artist, title in self.tags:
                    _tag_track_comment(local_file, artist, title, conn=conn)
        self.tags.clear()


def _resolve_unresolved_watched_track(
    playlist: dict,
    row,
    fallback_artist: str = "",
    fallback_title: str = "",
    lidarr_cache: dict | None = None,
) -> tuple[bool, pathlib.Path | None, str, str]:
    """Resolve one watched row without touching the caller's SQLite connection."""
    artist = row["artist"] or fallback_artist
    title = row["title"] or fallback_title
    found, local_file = _locate_local_track_file(
        playlist["name"],
        bool(playlist.get("use_playlists_dir", False)),
        artist,
        title,
        row["job_artist"] or "",
        row["job_title"] or "",
        user_id=playlist.get("user_id"),
        resolved_path=row["resolved_path"],
        lidarr_cache=lidarr_cache,
    )
    return found, local_file, artist, title


def _persist_healed_watched_track(
    conn: _PendingWrites,
    playlist: dict,
    track_hash: str,
    artist: str,
    title: str,
    local_file: pathlib.Path | None,
) -> None:
    """Queue a successful resolution, and its COMMENT tag, for the flush."""
    conn.execute(
        """UPDATE watched_playlist_tracks
           SET downloaded_at = datetime('now'),
               resolved_path = COALESCE(?, resolved_path)
           WHERE playlist_id = ? AND track_hash = ?""",
        (
            str(local_file) if local_file else None,
            playlist["id"],
            track_hash,
        ),
    )
    if local_file:
        conn.tag_later(local_file, artist, title)


def _reconcile_append_history(
    conn: _PendingWrites,
    playlist: dict,
    tracked: dict,
    current_hashes: set[str],
    lidarr_cache: dict | None = None,
) -> int:
    """Heal unresolved append-only rows that are absent from today's snapshot.

    Historical tracks are deliberately not queued again after leaving the source
    playlist. They are still retained by append mode and shown in its track list,
    though, so refresh must reconcile them against the local/Navidrome/Lidarr
    libraries just like current tracks.
    """
    candidates = []
    history_cutoff = datetime.fromtimestamp(
        time.time() - (WATCHED_HISTORY_RECHECK_HOURS * 3600),
        tz=timezone.utc,
    ).strftime("%Y-%m-%d %H:%M:%S")
    for track_hash, row in tracked.items():
        row_keys = row.keys()
        library_checked_at = (
            row["library_checked_at"] if "library_checked_at" in row_keys else None
        )
        if (
            track_hash in current_hashes
            or row["downloaded_at"]
            # removed_at is deliberately NOT a reason to skip: every historical
            # row here carries one now that departures are recorded in both
            # modes, and skipping them would quietly retire this whole function.
            or row["job_status"] in ("queued", "downloading", "unsure")
            or (
                library_checked_at
                and str(library_checked_at) >= history_cutoff
            )
        ):
            continue
        # Copy it before handing lookup-only work to a worker, in case a caller
        # passes sqlite3.Row objects from a connection on this thread.
        candidates.append((track_hash, dict(row)))

    def resolve_candidate(candidate):
        track_hash, row = candidate
        found, local_file, artist, title = _resolve_unresolved_watched_track(
            playlist, row, lidarr_cache=lidarr_cache
        )
        return track_hash, found, local_file, artist, title

    if len(candidates) <= 1:
        results = [resolve_candidate(item) for item in candidates]
    else:
        # External duplicate checks are independent HTTP calls. A small pool
        # keeps a long append history from making manual refresh feel hung while
        # avoiding a request burst against Navidrome or Lidarr.
        workers = min(6, len(candidates))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            results = list(executor.map(resolve_candidate, candidates))

    healed = 0
    for track_hash, found, local_file, artist, title in results:
        conn.execute(
            """UPDATE watched_playlist_tracks
               SET library_checked_at = datetime('now')
               WHERE playlist_id = ? AND track_hash = ?""",
            (playlist["id"], track_hash),
        )
        if not found:
            continue
        _persist_healed_watched_track(
            conn, playlist, track_hash, artist, title, local_file
        )
        healed += 1
    return healed


def _unresolved_downloaded_history(
    conn: _PendingWrites,
    playlist: dict,
    tracked: dict,
    current_hashes: set[str],
    lidarr_cache: dict | None = None,
) -> set[str]:
    """Retained append-history downloads whose files have wandered off.

    These tracks are no longer upstream, so they must never be queued again.
    When the missing-file policy says to leave downloads alone, they still belong
    in the card's unresolved count because append mode deliberately retains them.
    Returns their track hashes.
    """
    unresolved = set()
    for track_hash, row in tracked.items():
        if track_hash in current_hashes or not row["downloaded_at"]:
            continue
        found, local_file, artist, title = _resolve_unresolved_watched_track(
            playlist, row, lidarr_cache=lidarr_cache
        )
        if not found:
            unresolved.add(track_hash)
            continue
        if local_file and str(local_file) != (row["resolved_path"] or ""):
            _persist_healed_watched_track(
                conn, playlist, track_hash, artist, title, local_file
            )
    return unresolved


def _record_missing_files(conn: sqlite3.Connection, playlist_id: str, gone: set[str]) -> None:
    """Flag exactly the downloaded tracks this refresh could not find, and no others.

    The flag is what the card counts and the Missing panel lists. A track already
    flagged keeps the date it was first missed. Clearing is mostly the trigger's
    job (see migration v30), but a track that turned up again without either
    column changing, or one this pass did not look at, is cleared here.
    """
    for track_hash in gone:
        conn.execute(
            """UPDATE watched_playlist_tracks
               SET file_missing_at = COALESCE(file_missing_at, datetime('now'))
               WHERE playlist_id = ? AND track_hash = ?""",
            (playlist_id, track_hash),
        )
    flagged = conn.execute(
        """SELECT track_hash FROM watched_playlist_tracks
           WHERE playlist_id = ? AND file_missing_at IS NOT NULL""",
        (playlist_id,),
    ).fetchall()
    for (track_hash,) in flagged:
        if track_hash not in gone:
            conn.execute(
                """UPDATE watched_playlist_tracks SET file_missing_at = NULL
                   WHERE playlist_id = ? AND track_hash = ?""",
                (playlist_id, track_hash),
            )


def _playlist_track_dir(playlist: dict) -> pathlib.Path | None:
    """The on-disk folder a watched playlist's tracks land in, or None if it hasn't one."""
    custom = (playlist.get("custom_subdir") or "").strip()
    user_id = playlist.get("user_id")
    if custom:
        base = resolve_custom_subdir(custom, user_id=user_id)
    elif playlist.get("use_playlists_dir"):
        base = get_playlists_dir(user_id=user_id)
        if not base:
            return None
    else:
        return None
    return base / sanitize_playlist_name(playlist.get("name"), playlist.get("id"))


def find_orphaned_playlist_files(playlists: list[dict]) -> list[dict]:
    """Round up audio files in playlist folders that no playlist claims any more.

    Mirror-mode removals deliberately leave files on disk (we don't bin music just
    because a playlist changed its mind); this finds the leftovers so they can be
    rehomed. Only the top level of each current watched playlist's folder is
    scanned, and where several playlists share a folder (custom subdirs), a file
    claimed by any of them is safe. Folders of playlists no longer being watched
    at all are out of scope; we can't tell leftovers from keepsakes there.

    Append mode keeps its history on purpose, so a departed track there is still
    claimed and must never be offered up as an orphan. Only mirror mode disowns
    what has left the upstream playlist.
    """
    # Group playlists by folder so shared custom folders pool their claims
    folder_map: dict[pathlib.Path, list[dict]] = {}
    for pl in playlists:
        d = _playlist_track_dir(pl)
        if d and d.is_dir():
            folder_map.setdefault(d, []).append(pl)

    orphans: list[dict] = []
    for folder, pls in sorted(folder_map.items()):
        claimed: set[pathlib.Path] = set()
        for pl in pls:
            # Only mirror mode disowns a departed track; append keeps its history,
            # so those files are still claimed and must not be offered up.
            disowns_departures = (pl.get("sync_mode") or "append") == "mirror"
            with db_conn() as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    f"""SELECT wpt.artist, wpt.title, wpt.resolved_path,
                              j.artist AS job_artist, j.title AS job_title
                       FROM watched_playlist_tracks wpt
                       LEFT JOIN jobs j ON j.id = wpt.job_id
                       WHERE wpt.playlist_id = ?
                       {"AND wpt.removed_at IS NULL" if disowns_departures else ""}""",
                    (pl["id"],),
                ).fetchall()
            for row in rows:
                if row["resolved_path"]:
                    rp = pathlib.Path(row["resolved_path"])
                    if rp.exists():
                        claimed.add(rp)
                for a, t in ((row["job_artist"], row["job_title"]), (row["artist"], row["title"])):
                    if a and t:
                        hit = _find_track_in_dir(folder, a, t)
                        if hit:
                            claimed.add(hit)

        playlist_names = ", ".join(sorted({p["name"] for p in pls}))
        for f in sorted(folder.iterdir()):
            if not f.is_file() or f.suffix.lower() not in AUDIO_EXTENSIONS:
                continue
            if f in claimed:
                continue
            try:
                size_mb = round(f.stat().st_size / (1024 * 1024), 1)
            except OSError:
                size_mb = None
            orphans.append({
                "file": str(f),
                "name": f.name,
                "playlist": playlist_names,
                "size_mb": size_mb,
            })
    return orphans


def move_orphans_to_singles(files: list[str], playlists: list[dict]) -> dict:
    """Move orphaned playlist files into the Singles layout, .lrc riding along.

    Only files sitting directly in a currently-watched playlist folder are
    eligible, so a creatively crafted path can't winkle files out of anywhere
    else. Artist comes from the file's tags, falling back to the filename's
    "Artist - Title" stem; nothing is ever overwritten at the destination.
    """
    from metadata.tags import read_artist_title

    folder_owner: dict[pathlib.Path, str | None] = {}
    for pl in playlists:
        d = _playlist_track_dir(pl)
        if d:
            folder_owner[d.resolve()] = pl.get("user_id")

    moved: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    touched_users: set[str | None] = set()

    for raw in files:
        p = pathlib.Path(raw).resolve()
        parent = p.parent
        if parent not in folder_owner:
            skipped.append({"file": raw, "reason": "not in a watched playlist folder"})
            continue
        if not p.is_file() or p.suffix.lower() not in AUDIO_EXTENSIONS:
            skipped.append({"file": raw, "reason": "not an audio file"})
            continue
        user_id = folder_owner[parent]

        artist = None
        try:
            artist, _ = read_artist_title(p)
        except Exception:
            pass
        if not artist and " - " in p.stem:
            artist = p.stem.split(" - ", 1)[0].strip()

        dest_dir = get_download_dir(artist or "Unknown Artist", user_id=user_id)
        dest = dest_dir / p.name
        if dest.exists():
            skipped.append({"file": raw, "reason": "already exists in Singles"})
            continue
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dest))
            lrc = p.with_suffix(".lrc")
            if lrc.exists() and not dest.with_suffix(".lrc").exists():
                shutil.move(str(lrc), str(dest.with_suffix(".lrc")))
            moved.append({"file": raw, "to": str(dest)})
            touched_users.add(user_id)
        except Exception as e:
            errors.append({"file": raw, "reason": str(e)})

    if moved:
        from downloads.media_servers import (
            trigger_navidrome_scan, trigger_jellyfin_scan, trigger_plex_scan,
        )
        for uid in touched_users:
            trigger_navidrome_scan(user_id=uid)
            trigger_jellyfin_scan(user_id=uid)
            trigger_plex_scan(user_id=uid)

    return {"moved": moved, "skipped": skipped, "errors": errors}


def _referenced_elsewhere(path: pathlib.Path, playlist_id: str, user_id: str | None) -> str | None:
    """Why a departed file must stay put, or None when nothing else uses it.

    Another watched playlist counts if it still wants the file (append keeps
    everything, mirror only what is still upstream), a watched artist counts
    whenever it recorded the file, and so does any M3U at all, the playlist's
    own included: a mirror rebuild has already dropped departed tracks from it,
    so a stale copy still listing one is somebody's playlist we would break.
    """
    from library.upgrades import playlists_referencing_track

    target = str(path)
    with db_conn() as conn:
        other = conn.execute(
            """SELECT wp.name FROM watched_playlist_tracks wpt
               JOIN watched_playlists wp ON wp.id = wpt.playlist_id
               WHERE wpt.resolved_path = ? AND wpt.playlist_id != ?
                 AND (COALESCE(wp.sync_mode, 'append') != 'mirror' OR wpt.removed_at IS NULL)
               LIMIT 1""",
            (target, playlist_id),
        ).fetchone()
        if other:
            return f"still used by watched playlist '{other[0]}'"
        artist = conn.execute(
            "SELECT 1 FROM watched_artist_tracks WHERE resolved_path = ? LIMIT 1", (target,)
        ).fetchone()
        if artist:
            return "still used by a watched artist"
    listed = playlists_referencing_track(user_id, path)
    if listed:
        return f"still listed in {listed[0]['path']}"
    return None


def auto_move_departed_orphans(playlist: dict) -> dict:
    """After a complete mirror refresh, rehome the files of tracks that left upstream.

    Opt-in per playlist (auto_move_orphans). Only files belonging to this
    playlist's departed tracks are candidates, never anything else sitting in
    the folder: a file put there by hand is the user's business, and the manual
    Housekeeping panel still offers it. Each candidate must also be an orphan by
    find_orphaned_playlist_files' rules (no playlist sharing the folder claims
    it) and referenced by nothing else. move_orphans_to_singles does the rest,
    including never overwriting a file already in Singles.
    """
    folder = _playlist_track_dir(playlist)
    if not folder or not folder.is_dir():
        return {"moved": [], "skipped": [], "errors": []}
    playlist_id = playlist["id"]
    user_id = playlist.get("user_id")

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        departed = conn.execute(
            """SELECT wpt.artist, wpt.title, wpt.resolved_path,
                      j.artist AS job_artist, j.title AS job_title
               FROM watched_playlist_tracks wpt
               LEFT JOIN jobs j ON j.id = wpt.job_id
               WHERE wpt.playlist_id = ? AND wpt.removed_at IS NOT NULL""",
            (playlist_id,),
        ).fetchall()
        sharing = [dict(r) for r in conn.execute(
            """SELECT id, name, user_id, use_playlists_dir, custom_subdir, sync_mode
               FROM watched_playlists"""
        ).fetchall()]
    if not departed:
        return {"moved": [], "skipped": [], "errors": []}

    candidates: set[pathlib.Path] = set()
    for row in departed:
        rp = pathlib.Path(row["resolved_path"]) if row["resolved_path"] else None
        if rp and rp.parent == folder and rp.is_file():
            candidates.add(rp)
            continue
        for a, t in ((row["job_artist"], row["job_title"]), (row["artist"], row["title"])):
            if a and t:
                hit = _find_track_in_dir(folder, a, t)
                if hit:
                    candidates.add(hit)
                    break
    if not candidates:
        return {"moved": [], "skipped": [], "errors": []}

    same_folder = [p for p in sharing if _playlist_track_dir(p) == folder]
    orphaned = {pathlib.Path(o["file"]) for o in find_orphaned_playlist_files(same_folder)}

    to_move: list[str] = []
    skipped: list[dict] = []
    for path in sorted(candidates):
        if path not in orphaned:
            skipped.append({"file": str(path), "reason": "still claimed by a playlist in this folder"})
            continue
        reason = _referenced_elsewhere(path, playlist_id, user_id)
        if reason:
            skipped.append({"file": str(path), "reason": reason})
            continue
        to_move.append(str(path))

    result = move_orphans_to_singles(to_move, same_folder) if to_move else {
        "moved": [], "skipped": [], "errors": []}
    result["skipped"] = skipped + result["skipped"]

    name = playlist.get("custom_name") or playlist.get("name")
    for m in result["moved"]:
        print(f"Watched playlist '{name}': moved departed track to Singles: {m['file']} -> {m['to']}")
    for s in result["skipped"]:
        print(f"Watched playlist '{name}': left departed track in place ({s['reason']}): {s['file']}")
    for e in result["errors"]:
        print(f"Watched playlist '{name}': could not move departed track {e['file']}: {e['reason']}")
    return result


def detect_playlist_platform(url: str) -> tuple[str, str]:
    """Detect platform and extract ID from playlist URL

    Returns (platform, id) or raises HTTPException if invalid
    """
    found = platforms.detect_playlist(url)
    if found:
        return found
    unavailable = (
        f" (Not loaded in this build: {', '.join(sorted(platforms.UNAVAILABLE))}.)"
        if platforms.UNAVAILABLE else ""
    )
    raise HTTPException(
        status_code=400,
        detail="Invalid playlist URL. Supported: Spotify playlists/albums/liked songs, YouTube/YouTube Music playlists, Apple Music playlists/albums, Amazon Music playlists, ListenBrainz playlists or usernames, SoundCloud sets/likes, Tidal/Monochrome playlists, Beatport charts/Top 100, UK Official Charts song charts, Qobuz playlists, Deezer playlists (Bulk Import only), RSS or Atom feeds of single songs." + unavailable
    )


def fetch_listenbrainz_createdfor(username: str) -> list[dict]:
    """Every "Created for You" playlist a ListenBrainz user has, tracks and all."""
    return platforms.require("listenbrainz_user").expand(username)


def fetch_playlist_tracks(url: str, platform: str, user_id: str | None = None, quick: bool = False) -> PlaylistRead:
    """Fetch tracks from a playlist URL

    Returns tracks, playlist name, warning, aligned original YouTube IDs,
    and whether the tracklist is partial.
    An importer that would not load is a 503 for its playlists alone.
    """
    importer = platforms.require(platform)
    # Every way of reading a playlist comes through here, refreshes included.
    if importer.admin_only and not account_is_admin(user_id):
        raise HTTPException(status_code=403, detail="Admin access required")
    reader = (importer.read_playlist_quick if quick else None) or importer.read_playlist
    if reader is None:
        raise HTTPException(status_code=400, detail=f"Unsupported platform: {platform}")
    result = reader(url, user_id)
    tracks, name, warning, video_ids = result[:4]
    partial = result[4] if len(result) > 4 else False
    details = getattr(result, "details", None)
    # Some importers read names straight out of HTML and forget to decode it.
    # Tidal's embed fallback handed over "Guess I&#39;m Fallin In Love", which
    # then failed its own match check against the very file it asked for.
    # Decoding here, once, covers every importer, present and future.
    def decode(text):
        return html.unescape(text) if text else text

    return with_details(PlaylistRead(
        [(decode(artist), decode(title)) for artist, title in tracks],
        decode(name), warning, video_ids, partial=partial,
    ), [{**d, "artist": decode(d.get("artist")), "title": decode(d.get("title"))} for d in details]
        if details else None)


def _deleted_mid_refresh(playlist_id: str, error: Exception) -> bool:
    """Was this a foreign key failure because the playlist was deleted mid-refresh?"""
    return deleted_mid_refresh("watched_playlists", playlist_id, error, "Watched playlist")


# ListenBrainz names its generated playlists "<Family> for <user>, <date>": the weekly
# ones "Weekly Jams for karl, week of 2026-11-23 Mon", the daily one "Daily Jams for
# karl, 2026-11-27 Fri" (GitLab #119). Only names of that shape are parsed, so a
# playlist someone named themselves is never mistaken for a dated issue.
_LB_GENERATED_NAME = re.compile(
    r"^(?P<family>.+ for (?P<user>[^,]+)), (?P<weekly>week of )?(?P<date>\d{4}-\d{2}-\d{2})\b"
)


def lb_name_parts(name: str | None) -> tuple[str, str, datetime, bool] | None:
    """(family, user, issue date, weekly) for a generated ListenBrainz name, else None."""
    m = _LB_GENERATED_NAME.match(name or "")
    if not m:
        return None
    try:
        issued = datetime.strptime(m["date"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return m["family"], m["user"].strip(), issued, bool(m["weekly"])


def refresh_watched_playlist(playlist_id: str) -> dict:
    """Fetch playlist and queue any new tracks for download

    Returns dict with refresh results. A pooled connection is borrowed for each
    short burst of reads or writes, never held across the upstream fetch (a
    Spotify scrape can take minutes): eight refreshes holding one each used to
    take the whole pool and leave every other request waiting.
    """
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row

        playlist = conn.execute(
            "SELECT * FROM watched_playlists WHERE id = ?", (playlist_id,)
        ).fetchone()

        if not playlist:
            return {"error": "Playlist not found", "playlist_id": playlist_id}

        # A refresh against a missing library finds every track gone, and with
        # redownload on, fetches the lot again onto the wrong disk.
        if library_problem():
            return {
                "error": "Not refreshed: the music library is not the one it was. "
                         "See the warning at the top of the page.",
                "playlist_id": playlist_id, "library_missing": True,
            }

        playlist = dict(playlist)
        sync_mode = playlist.get("sync_mode", "append")
        user_id = playlist.get("user_id")

        # Acquire an atomic per-playlist refresh lock.
        if not acquire_refresh_lock(conn, "watched_playlists", playlist_id):
            return {
                "playlist_id": playlist_id,
                "name": playlist["name"],
                "already_running": True,
                "message": "Refresh already in progress",
                **running_state(conn, "watched_playlists", playlist_id),
            }

    def write(sql: str, params: tuple) -> None:
        """One write on its own briefly borrowed connection."""
        with db_conn() as own:
            own.execute(sql, params)
            own.commit()

    def set_refresh_stage(stage: str) -> None:
        set_stage("watched_playlists", playlist_id, stage)

    def finish_refresh_success(import_id: str | None) -> None:
        finish_success("watched_playlists", playlist_id, import_id)
        wake_scheduler()

    def finish_refresh_error(error_msg: str) -> None:
        finish_error("watched_playlists", playlist_id, error_msg)
        wake_scheduler()

    try:
        # Fetch current tracks
        set_refresh_stage("fetching")
        fetch_warning = None
        partial = False
        # ListenBrainz "Created for You" playlists are reissued under a new ID: weekly ones
        # every Monday ("week of YYYY-MM-DD"), Daily Jams every day ("YYYY-MM-DD"). Check the
        # date in the name and re-resolve once an issue is out of date (see lb_name_parts).
        # Also re-resolves reactively on 404 in case the name date wasn't parseable.

        # Self-heal: playlists added before lb_username was introduced have NULL stored.
        # Extract the username from the name ("Weekly Exploration for USERNAME, week of ...") and
        # persist it so the re-resolution logic can do its job.
        if playlist["platform"] == "listenbrainz" and not playlist.get("lb_username"):
            _name_for_heal = playlist.get("name") or ""
            _heal = lb_name_parts(_name_for_heal)
            if _heal:
                _healed_username = _heal[1]
                write("UPDATE watched_playlists SET lb_username = ? WHERE id = ?",
                      (_healed_username, playlist_id))
                playlist["lb_username"] = _healed_username
                print(f"[lb] Self-healed lb_username='{_healed_username}' for '{_name_for_heal}'")

        if playlist["platform"] == "listenbrainz" and playlist.get("lb_username"):
            playlist_name = playlist["name"] or ""

            def _lb_needs_reresolution() -> bool:
                # A daily issue is stale the next day, a weekly one after six.
                parts = lb_name_parts(playlist_name)
                if not parts:
                    return False
                age_days = (datetime.now(timezone.utc) - parts[2]).days
                return age_days >= (6 if parts[3] else 1)

            def _lb_playlist_week_date(name: str) -> datetime:
                parts = lb_name_parts(name)
                return parts[2] if parts else datetime.min.replace(tzinfo=timezone.utc)

            def _lb_reresolution_fetch(prefer_latest: bool = False) -> dict:
                """Re-query the createdfor API and update the stored URL."""
                print(f"ListenBrainz playlist '{playlist_name}' appears stale, re-resolving via createdfor API")
                lb_playlists = fetch_listenbrainz_createdfor(playlist["lb_username"])
                # The same family exactly ("Daily Jams for karl"), never a name that
                # merely starts the same way.
                ours = lb_name_parts(playlist_name)
                same_family = [
                    p for p in lb_playlists
                    if ours and (theirs := lb_name_parts(p["name"])) and theirs[0] == ours[0]
                ]
                if prefer_latest and same_family:
                    matched = max(same_family, key=lambda p: _lb_playlist_week_date(p["name"]))
                else:
                    # For 404 self-healing, exact match is fine. For stale
                    # weekly playlists, exact match is the old playlist and
                    # must not win over the newer playlist with the same prefix.
                    matched = next((p for p in lb_playlists if p["name"] == playlist_name), None)
                    if not matched and same_family:
                        matched = max(same_family, key=lambda p: _lb_playlist_week_date(p["name"]))
                if not matched:
                    raise HTTPException(
                        status_code=404,
                        detail=f"ListenBrainz playlist '{playlist_name}' not found in current createdfor list for '{playlist['lb_username']}'"
                    )
                new_url = matched["playlist_url"]
                if new_url != playlist["url"]:
                    write("UPDATE watched_playlists SET url = ?, name = ? WHERE id = ?",
                          (new_url, matched["name"], playlist_id))
                    playlist["url"] = new_url
                    playlist["name"] = matched["name"]
                    print(f"Updated ListenBrainz URL for '{matched['name']}' to {new_url}")
                return matched

            if _lb_needs_reresolution():
                matched = _lb_reresolution_fetch(prefer_latest=True)
                tracks, lengths = matched["tracks"], matched["track_seconds"]
                original_video_ids = [None] * len(tracks)
            else:
                try:
                    fetched = fetch_playlist_tracks(playlist["url"], playlist["platform"], user_id=user_id)
                    tracks = fetched[0]
                    fetch_warning = fetched[2]
                    partial = fetched[4] if len(fetched) > 4 else False
                    original_video_ids = fetched[3] if len(fetched) > 3 else [None] * len(tracks)
                    lengths = read_lengths(fetched)
                except HTTPException as e:
                    if e.status_code != 404:
                        raise
                    matched = _lb_reresolution_fetch(prefer_latest=False)
                    tracks, lengths = matched["tracks"], matched["track_seconds"]
                    original_video_ids = [None] * len(tracks)
        else:
            fetched = fetch_playlist_tracks(playlist["url"], playlist["platform"], user_id=user_id)
            tracks = fetched[0]
            fetch_warning = fetched[2]
            partial = fetched[4] if len(fetched) > 4 else False
            original_video_ids = fetched[3] if len(fetched) > 3 else [None] * len(tracks)
            lengths = read_lengths(fetched)

        if partial:
            fetch_warning = (
                f"{fetch_warning or 'Only part of the playlist could be read.'} "
                "Existing tracks have been kept; "
                "upstream removals will be checked on a complete refresh."
            )
        if fetch_warning:
            print(f"Watched playlist '{playlist['name']}': {fetch_warning}")

        # Load existing track state (including job status and removal flag)
        set_refresh_stage("diffing")
        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            track_rows = conn.execute(
                """SELECT wpt.track_hash, wpt.downloaded_at,
                          wpt.library_checked_at, wpt.job_id, wpt.removed_at,
                          wpt.artist, wpt.title, wpt.resolved_path, j.status as job_status,
                          j.artist as job_artist, j.title as job_title,
                          wpt.ignored_at, wpt.playlist_seconds, at.cycle_count
                   FROM watched_playlist_tracks wpt
                   LEFT JOIN jobs j ON wpt.job_id = j.id
                   LEFT JOIN acquisition_targets at
                     ON at.owner_type = 'watched_playlist'
                    AND at.owner_key = wpt.playlist_id || ':' || wpt.track_hash
                   WHERE wpt.playlist_id = ?""",
                (playlist_id,)
            ).fetchall()
        # Plain dicts, because the connection goes back to the pool right here.
        tracked = {row["track_hash"]: dict(row) for row in track_rows}
        tracks = keep_known_credits(tracks, tracked)
        # A watched playlist stores one row per hash. The first occurrence
        # supplies its position, video ID, and length, as on initial add.
        track_positions = {}
        for index, (artist, title) in enumerate(tracks):
            track_positions.setdefault(hash_track(artist, title), index)
        current_hashes = set(track_positions)
        length_by_hash = {
            track_hash: lengths[index]
            for track_hash, index in track_positions.items()
            if lengths[index] is not None
        }

        # Everything from here to the flush walks the disk, asks Navidrome and
        # Lidarr, and rewrites tags. Holding a write transaction open across that
        # pins SQLite's only writer for as long as a big playlist takes, so the
        # writes are decided now and applied in short batches afterwards (the
        # watched artist refresh learned the same lesson first).
        pending = _PendingWrites()
        new_tracks = []
        missing_tracks = []
        removed_count = 0
        healed_history_count = 0
        # Downloaded once, file nowhere to be found, left alone by policy.
        files_gone: set[str] = set()
        lidarr_refresh_cache = {}
        # When this is off, a track downloaded once stays downloaded even if
        # we can no longer find the file. Stops the merry-go-round where an
        # external organiser moves files and we re-download them forever.
        global_redownload_missing = get_setting_bool("redownload_missing_files", True)
        playlist_redownload_missing = playlist.get("redownload_missing_files")
        redownload_missing = (
            global_redownload_missing
            if playlist_redownload_missing is None
            else bool(playlist_redownload_missing)
        )

        for track_hash, position in track_positions.items():
            artist, title = tracks[position]
            # Always keep positions current so M3U reflects upstream order
            pending.execute(
                "UPDATE watched_playlist_tracks SET position = ? WHERE playlist_id = ? AND track_hash = ?",
                (position, playlist_id, track_hash)
            )
            existing = tracked.get(track_hash)
            if not existing:
                new_tracks.append((artist, title, track_hash))
                continue

            # Track has reappeared upstream  -  clear the removal flag. Recorded
            # for both sync modes: removed_at is a fact about the upstream
            # playlist, not a mirror-mode opinion about what to do about it.
            if existing["removed_at"]:
                pending.execute(
                    "UPDATE watched_playlist_tracks SET removed_at = NULL WHERE playlist_id = ? AND track_hash = ?",
                    (playlist_id, track_hash)
                )

            if existing["downloaded_at"]:
                # File was deleted manually after being marked downloaded.
                # If we cannot resolve it locally anymore, treat it as missing and re-queue.
                found, local_file = _locate_local_track_file(
                    playlist["name"],
                    bool(playlist.get("use_playlists_dir", False)),
                    existing["artist"] or artist,
                    existing["title"] or title,
                    existing["job_artist"] or "",
                    existing["job_title"] or "",
                    user_id=user_id,
                    resolved_path=existing["resolved_path"],
                )
                if not found:
                    if existing["ignored_at"]:
                        continue
                    if not redownload_missing:
                        # Downloaded once, and that's that. The file has gone
                        # walkabout somewhere we cannot see; we note it and
                        # leave well alone rather than fetching a duplicate.
                        files_gone.add(track_hash)
                        continue
                    pending.execute(
                        "UPDATE watched_playlist_tracks SET downloaded_at = NULL WHERE playlist_id = ? AND track_hash = ?",
                        (playlist_id, track_hash)
                    )
                    missing_tracks.append((artist, title, track_hash))
                    continue
                if local_file:
                    # Heal the record while we're here: remember where the file
                    # actually lives, and make sure its COMMENT tag carries the
                    # playlist names (duplicate-skipped tracks used to miss out).
                    if str(local_file) != (existing["resolved_path"] or ""):
                        pending.execute(
                            "UPDATE watched_playlist_tracks SET resolved_path = ? WHERE playlist_id = ? AND track_hash = ?",
                            (str(local_file), playlist_id, track_hash)
                        )
                    pending.tag_later(local_file, existing["artist"] or artist, existing["title"] or title)
                continue

            job_status = existing["job_status"]
            if job_status == "completed":
                pending.execute(
                    "UPDATE watched_playlist_tracks SET downloaded_at = datetime('now') WHERE playlist_id = ? AND track_hash = ?",
                    (playlist_id, track_hash)
                )
                continue

            # Unsure is waiting on a human to say whether the library's
            # copy is this track (GitLab #109); queueing it again would
            # answer for them.
            if job_status in ("queued", "downloading", "unsure"):
                continue

            # Job failed (or never ran), but check if the file landed on disk anyway
            # (e.g. a manual download, or a previous sync via a different playlist).
            found, local_file, heal_artist, heal_title = _resolve_unresolved_watched_track(
                playlist, existing,
                fallback_artist=artist, fallback_title=title,
                lidarr_cache=lidarr_refresh_cache,
            )
            if found:
                _persist_healed_watched_track(
                    pending, playlist, track_hash, heal_artist, heal_title, local_file
                )
                continue

            # Told to stop, or has already had every source try and fail
            # often enough that another lap would only fail again in a new
            # format. Retry by hand still has another go.
            if existing["ignored_at"]:
                continue
            if (existing["cycle_count"] or 0) >= MAX_AUTO_ACQUISITION_CYCLES:
                print(
                    f"Watched playlist '{playlist['name']}': giving up on "
                    f"'{artist} - {title}' after {existing['cycle_count']} attempts; "
                    "Retry it by hand to try again"
                )
                continue

            missing_tracks.append((artist, title, track_hash))

        # Append mode intentionally keeps tracks after they leave the upstream
        # playlist. Reconcile unresolved historical rows too, otherwise a track
        # discovered later by Navidrome/Lidarr remains permanently "missing" in
        # the UI and never becomes eligible for the append-mode M3U.
        if sync_mode == "append":
            set_refresh_stage("reconciling_history")
            healed_history_count = _reconcile_append_history(
                pending, playlist, tracked, current_hashes,
                lidarr_cache=lidarr_refresh_cache,
            )
            if healed_history_count:
                print(
                    f"Watched playlist '{playlist['name']}': "
                    f"healed {healed_history_count} historical track(s) from the local library"
                )
            if not redownload_missing:
                files_gone |= _unresolved_downloaded_history(
                    pending, playlist, tracked, current_hashes,
                    lidarr_cache=lidarr_refresh_cache,
                )

        # Mark any tracked tracks that are no longer in the upstream playlist.
        # Both modes record it, because "this track left the playlist" is a
        # fact and the counts on the card need it; what each mode *does* about
        # it still differs. Mirror drops them from the M3U, append keeps them
        # (see rebuild_watched_playlist_m3u), and neither ever deletes audio.
        for track_hash, row in tracked.items():
            # A partial fetch is truncated. Absence from that list is
            # not evidence that a track has left the upstream playlist.
            if not partial and track_hash not in current_hashes and not row["removed_at"]:
                pending.execute(
                    "UPDATE watched_playlist_tracks SET removed_at = datetime('now') WHERE playlist_id = ? AND track_hash = ?",
                    (playlist_id, track_hash)
                )
                removed_count += 1

        if removed_count:
            _fate = "dropped from the M3U" if sync_mode == "mirror" else "kept"
            print(
                f"Watched playlist '{playlist['name']}' ({sync_mode}): "
                f"{removed_count} track(s) no longer upstream, {_fate}"
            )

        # Insert any new tracks so they are tracked before download
        original_video_by_hash = {
            track_hash: original_video_ids[index]
            for track_hash, index in track_positions.items()
        }
        for artist, title, track_hash in new_tracks:
            pending.execute("""
                INSERT INTO watched_playlist_tracks
                (playlist_id, track_hash, artist, title, position, original_youtube_video_id, playlist_seconds)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (playlist_id, track_hash, artist, title, track_positions.get(track_hash),
                  original_video_by_hash.get(track_hash), length_by_hash.get(track_hash)))
        # Tracks watched before anyone kept lengths pick theirs up now. Only
        # filled in, never overwritten: Spotify's embed says 214.789 where its
        # page says 214, and rewriting the row every refresh over that is silly.
        for track_hash, seconds in length_by_hash.items():
            if track_hash in tracked and tracked[track_hash].get("playlist_seconds") is None:
                pending.execute(
                    "UPDATE watched_playlist_tracks SET playlist_seconds = ? "
                    "WHERE playlist_id = ? AND track_hash = ? AND playlist_seconds IS NULL",
                    (seconds, playlist_id, track_hash),
                )
        pending.flush()

        tracks_to_import = [(artist, title) for artist, title, _ in new_tracks + missing_tracks]
        use_playlists_dir = bool(playlist.get("use_playlists_dir", False))
        custom_subdir = (playlist.get("custom_subdir") or "").strip() or None
        import_id = None
        if tracks_to_import:
            set_refresh_stage("queueing")
            import_id = start_bulk_import_for_tracks(
                tracks_to_import,
                bool(playlist["convert_audio"]),
                watch_playlist_id=playlist_id,
                use_playlists_dir=use_playlists_dir,
                user_id=user_id,
                preferred_sources=playlist.get("preferred_sources") or "all",
                priority_source=playlist.get("priority_source"),
                custom_subdir=custom_subdir,
                original_youtube_video_ids=[
                    original_video_by_hash.get(track_hash)
                    for _, _, track_hash in new_tracks + missing_tracks
                ],
                track_seconds=[
                    (tracked.get(track_hash) or {}).get("playlist_seconds")
                    or length_by_hash.get(track_hash)
                    for _, _, track_hash in new_tracks + missing_tracks
                ],
            )

        # Update playlist metadata
        set_refresh_stage("finalizing")
        with db_conn() as conn:
            conn.row_factory = sqlite3.Row
            if partial and sync_mode == "mirror":
                # Omitted tracks were not checked on this pass. Keep their
                # missing-file warnings until a fetch actually sees them.
                files_gone.update(
                    row["track_hash"] for row in conn.execute(
                        """SELECT track_hash FROM watched_playlist_tracks
                           WHERE playlist_id = ? AND file_missing_at IS NOT NULL
                             AND removed_at IS NULL AND downloaded_at IS NOT NULL""",
                        (playlist_id,),
                    ).fetchall()
                    if row["track_hash"] not in current_hashes
                )
            _record_missing_files(conn, playlist_id, files_gone)
            unresolved_count = len(files_gone)
            known_track_count = conn.execute(
                """SELECT COUNT(*) FROM watched_playlist_tracks
                   WHERE playlist_id = ? AND removed_at IS NULL""",
                (playlist_id,),
            ).fetchone()[0] if partial else len(tracks)
            conn.execute("""
                UPDATE watched_playlists
                SET last_checked = datetime('now'), last_track_count = ?,
                    unresolved_tracks = ?
                WHERE id = ?
            """, (known_track_count, unresolved_count, playlist_id))

            conn.commit()

        # Rebuild M3U from all tracks downloaded so far (new ones are still queued,
        # so they'll appear next refresh once marked downloaded)
        if playlist.get("make_m3u"):
            set_refresh_stage("rebuilding_m3u")
            rebuild_watched_playlist_m3u(
                playlist_id, playlist["name"],
                use_playlists_dir=use_playlists_dir,
                sync_mode=sync_mode,
                user_id=user_id,
                custom_subdir=custom_subdir,
            )

        # After the M3U rebuild on purpose: mirror has just dropped departed
        # tracks from it, so its own M3U no longer counts as a reference.
        # A partial read proves nothing left, so nothing moves on one.
        orphans_moved = 0
        if sync_mode == "mirror" and not partial and playlist.get("auto_move_orphans"):
            set_refresh_stage("moving_orphans")
            try:
                orphans_moved = len(auto_move_departed_orphans(playlist)["moved"])
            except Exception as e:
                print(f"Watched playlist '{playlist['name']}': moving departed tracks to Singles failed: {e}")

        if unresolved_count:
            print(
                f"Watched playlist '{playlist['name']}': {unresolved_count} downloaded track(s) "
                f"no longer findable on disk, left as-is (re-download of missing files is off)"
            )

        queued_count = len(tracks_to_import)
        if queued_count:
            print(
                f"Watched playlist '{playlist['name']}': {len(new_tracks)} new tracks, "
                f"{len(missing_tracks)} missing tracks, {queued_count} queued"
            )

        finish_refresh_success(import_id)
        return {
            "playlist_id": playlist_id,
            "name": playlist["name"],
            "total_tracks": len(tracks),
            "new_tracks": len(new_tracks),
            "missing_tracks": len(missing_tracks),
            "healed_history_tracks": healed_history_count,
            "unresolved_tracks": unresolved_count,
            "removed_tracks": removed_count,
            "orphans_moved": orphans_moved,
            "queued": queued_count,
            "import_id": import_id,
            "refresh_state": "idle",
            "refresh_stage": "done",
            **({"warning": fetch_warning} if fetch_warning else {}),
            "jobs": []
        }

    except HTTPException as e:
        err_msg = str(e.detail)
        # Spotify cookie expiry deserves a human-readable message and a notification
        if err_msg == "spotify_cookies_expired":
            err_msg = "Spotify cookies have expired. Update them in Settings to resume this playlist."
            try:
                from core.notifications import send_notification
                send_notification(
                    "error", playlist["name"], status="failed",
                    error=err_msg, playlist_name=playlist["name"],
                    user_id=user_id,
                )
            except Exception:
                pass
        write(
            "UPDATE watched_playlists SET last_checked = datetime('now') WHERE id = ?",
            (playlist_id,)
        )

        # A 404 means the upstream playlist came back "not found": it's been
        # deleted, made private, or the login token for that platform expired.
        # We can't tell which from one fetch, so we count consecutive strikes
        # and only auto-pause once it's clearly not a one-off blip. Pausing
        # (not deleting) leaves the user free to fix the source and Resume.
        auto_paused = False
        if e.status_code == 404:
            new_strikes = (playlist.get("gone_strikes") or 0) + 1
            if new_strikes >= WATCHED_GONE_STRIKES_BEFORE_PAUSE:
                auto_paused = True
                pause_note = (
                    f"Auto-paused after {new_strikes} consecutive 'not found' checks, "
                    "so this playlist looks deleted or made private upstream (or the login "
                    "token for that platform has expired). Check the source and your cookies, "
                    "then Resume to retry."
                )
                write(
                    """UPDATE watched_playlists
                       SET enabled = 0, auto_paused = 1, pause_reason = ?, gone_strikes = ?
                       WHERE id = ?""",
                    (pause_note, new_strikes, playlist_id)
                )
                err_msg = pause_note
                try:
                    from core.notifications import send_notification
                    send_notification(
                        "error", playlist["name"], status="failed",
                        error=pause_note, playlist_name=playlist["name"],
                        user_id=user_id,
                    )
                except Exception:
                    pass
                print(f"Watched playlist '{playlist['name']}' auto-paused: {pause_note}")
            else:
                write(
                    "UPDATE watched_playlists SET gone_strikes = ? WHERE id = ?",
                    (new_strikes, playlist_id)
                )
                print(
                    f"Watched playlist '{playlist['name']}' returned 'not found' "
                    f"(strike {new_strikes}/{WATCHED_GONE_STRIKES_BEFORE_PAUSE})"
                )

        finish_refresh_error(err_msg)
        return {
            "playlist_id": playlist_id,
            "name": playlist["name"],
            "error": err_msg,
            "auto_paused": auto_paused,
            "refresh_state": "error",
            "refresh_stage": "failed",
        }
    except Exception as e:
        if _deleted_mid_refresh(playlist_id, e):
            return {"error": "Playlist not found", "playlist_id": playlist_id}
        err_msg = str(e)
        write(
            "UPDATE watched_playlists SET last_checked = datetime('now') WHERE id = ?",
            (playlist_id,)
        )
        finish_refresh_error(err_msg)
        return {
            "playlist_id": playlist_id,
            "name": playlist["name"],
            "error": err_msg,
            "refresh_state": "error",
            "refresh_stage": "failed",
        }


# =============================================================================
# Background Scheduler for Watched Playlists
# =============================================================================

_scheduler = WatchScheduler(
    "watched_playlists", "playlist", "Scheduler",
    # Looked up at call time, so a patched refresh_watched_playlist is the one used.
    lambda playlist_id: refresh_watched_playlist(playlist_id),
    start_delay=10,
)
wake_scheduler = _scheduler.wake
start_scheduler = _scheduler.start
