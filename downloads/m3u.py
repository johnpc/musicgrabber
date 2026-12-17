"""
MusicGrabber - M3U playlists

Writing the playlist files: album M3Us, bulk import playlists, watched playlist
M3Us, and appending a single track to a physical playlist. Also the comment tag
that lists every playlist a track belongs to.
"""

import os
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

from core.constants import AUDIO_EXTENSIONS, MUSIC_DIR, PLAYLIST_WAIT_MAX, PLAYLIST_WAIT_INTERVAL
from core.db import db_conn
from core.settings import (
    get_setting, get_setting_bool, get_singles_dir, get_playlists_dir, resolve_custom_subdir,
)
from core.utils import sanitize_playlist_name, check_duplicate, set_file_permissions, spawn_daemon_thread
from downloads.checks import _watched_track_matches_expected
from downloads.media_servers import check_lidarr_duplicate, check_navidrome_duplicate
from downloads.naming import _playlist_stem
from library import playlist_snapshots
from library.library_mount import library_problem
from toolkit.matching import words_only


# One lock per M3U, so an append cannot interleave with a rebuild (or another
# append) of the same file. Keyed on the resolved path; the registry only ever
# holds one small lock per playlist file, which is not worth pruning.
_M3U_LOCKS: dict[str, threading.Lock] = {}
_M3U_LOCKS_GUARD = threading.Lock()


def m3u_lock(path) -> threading.Lock:
    """The lock guarding writes to this M3U. Not reentrant: hold it around a write, not around a rebuild's thinking."""
    key = os.path.realpath(path)
    with _M3U_LOCKS_GUARD:
        return _M3U_LOCKS.setdefault(key, threading.Lock())


def write_m3u(m3u_path: Path, lines: list[str]) -> None:
    """Write a whole M3U via a temp file and a rename, under the file's lock.

    A truncating open() leaves an empty or half-written playlist for anything
    that looks mid-write (a Navidrome scan, a crash). This leaves the old file
    in place until the new one is complete. Permissions go on the temp file
    first, so the playlist is never briefly unreadable to anyone else.
    """
    data = ("\n".join(lines) + "\n").encode("utf-8")
    with m3u_lock(m3u_path):
        _replace_m3u(m3u_path, data)


def _replace_m3u(m3u_path: Path, data: bytes) -> None:
    """The temp-file-and-rename half of write_m3u. The caller holds m3u_lock."""
    fd, tmp = tempfile.mkstemp(dir=m3u_path.parent, prefix=f".{m3u_path.stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        set_file_permissions(Path(tmp))
        os.replace(tmp, m3u_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def merge_into_m3u(m3u_path: Path, lines: list[str]) -> None:
    """Write `lines` into an M3U, keeping whatever it already lists.

    A bulk import named after an existing playlist adds to it. It used to
    replace it, which left the old tracks in the folder and gone from the
    playlist. What was there stays where it was, #EXTINF and all; the new
    lines follow in the order given, each once. A brand-new playlist, or one
    holding only this import's own tracks (appended as they landed), comes
    out in import order exactly as before. Written back in the file's own
    encoding, so a Latin-1 playlist stays one.
    """
    from library.playlist_files import encode_m3u, m3u_encoding, parse_m3u

    incoming = list(dict.fromkeys(lines))
    with m3u_lock(m3u_path):
        try:
            raw = m3u_path.read_bytes()
        except FileNotFoundError:
            _replace_m3u(m3u_path, ("\n".join(["#EXTM3U", *incoming]) + "\n").encode("utf-8"))
            return
        encoding = m3u_encoding(raw)
        text = raw.decode(encoding, errors="surrogateescape")
        header, entries, trailer = parse_m3u(text.encode("utf-8", errors="surrogateescape"))
        wanted = set(incoming)
        meta = {entry["line"]: entry["meta"] for entry in entries}
        out = list(header) or ["#EXTM3U"]
        for entry in entries:
            if entry["line"] not in wanted:
                out.extend(entry["meta"])
                out.append(entry["line"])
        for line in incoming:
            out.extend(meta.get(line, []))
            out.append(line)
        out.extend(trailer)
        _replace_m3u(m3u_path, encode_m3u("\n".join(out) + "\n", encoding))


def _all_playlist_names_for_track(conn, artist: str, title: str) -> list[str]:
    """Every watched-playlist name a downloaded track appears on.

    Used so the COMMENT tag can carry the full set when a track sits on more than
    one playlist. Artist credits are compared with the same collaborator-tolerant
    rules used by watched downloads, so ``Primary, Guest`` can find a file tagged
    as simply ``Primary``. Uses the caller's connection.
    """
    if not (artist and title):
        return []
    try:
        rows = conn.execute(
            """SELECT DISTINCT COALESCE(wp.custom_name, wp.name), wpt.artist, wpt.title
               FROM watched_playlist_tracks wpt
               JOIN watched_playlists wp ON wp.id = wpt.playlist_id
               WHERE wpt.downloaded_at IS NOT NULL
                 AND LOWER(wpt.title) = LOWER(?)""",
            (title,),
        ).fetchall()
    except Exception:
        return []
    return sorted({
        row[0]
        for row in rows
        if row[0]
        and _watched_track_matches_expected(
            row[1] or "", row[2] or "", artist, title
        )
    })


def _tag_track_comment(file_path, artist: str, title: str, conn=None) -> None:
    """Idempotently stamp a track's COMMENT with all the watched playlists it sits on.

    Gated behind the playlist_comment_tagging setting, so it is a cheap no-op when
    off. Pass an open conn to reuse it (completion path), or leave it None and we open
    our own (M3U rebuild path, where the caller's connection has already closed).
    set_playlist_comment only rewrites the file when the COMMENT actually changes, so
    calling this on every rebuild does not churn unchanged files.
    """
    if not get_setting_bool("playlist_comment_tagging", False):
        return
    try:
        p = Path(file_path)
        if not p.exists():
            return
        if conn is not None:
            names = _all_playlist_names_for_track(conn, artist, title)
        else:
            with db_conn() as own:
                own.row_factory = sqlite3.Row
                names = _all_playlist_names_for_track(own, artist, title)
        if names:
            from metadata.tags import set_playlist_comment
            set_playlist_comment(p, names)
    except Exception as e:
        print(f"Playlist COMMENT tag failed for {file_path}: {e}")


def _m3u_entry(audio_file: Path, m3u_dir: Path, user_id: str | None = None) -> str:
    """How an M3U living in m3u_dir should refer to audio_file.

    Our own files are written relative to the M3U, so the playlist still works
    when the library is mounted somewhere else (Navidrome, Plex, a laptop), and
    a playlist track routed off to Albums comes out as ../Albums/Artist/Album/.
    Paths from outside the music folder, which is what Navidrome and Lidarr hand
    back, are theirs to interpret and stay exactly as given.
    """
    music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    try:
        audio_file.relative_to(music_dir)
        m3u_dir.relative_to(music_dir)
    except ValueError:
        return str(audio_file)
    return os.path.relpath(audio_file, m3u_dir)


def rebuild_album_m3u(album_dir: Path, playlist_name: str | None = None) -> Path | None:
    """Build/update an album-local M3U from audio files in the album directory."""
    try:
        album_dir = Path(album_dir)
        if not album_dir.exists() or not album_dir.is_dir():
            return None

        def _audio_meta(file_path: Path) -> tuple[int | None, int, str, int]:
            """Return track number, duration, title and disc number from tags."""
            try:
                from mutagen import File as MutagenFile
                audio = MutagenFile(str(file_path), easy=True)
                if not audio:
                    return None, -1, file_path.stem, 1
                # Track number
                track_no = None
                vals = audio.get("tracknumber") or audio.get("TRACKNUMBER") or []
                if vals:
                    m = re.match(r"\s*(\d+)", str(vals[0]))
                    if m:
                        track_no = int(m.group(1))
                # Duration
                duration = -1
                if hasattr(audio, "info") and audio.info and hasattr(audio.info, "length"):
                    duration = int(audio.info.length)
                # Display title: prefer title tag, fall back to stem
                title_vals = audio.get("title") or audio.get("TITLE") or []
                display = str(title_vals[0]).strip() if title_vals else file_path.stem
                disc_vals = audio.get("discnumber") or audio.get("DISCNUMBER") or []
                disc_match = re.match(r"(\d+)", str(disc_vals[0])) if disc_vals else None
                disc_no = int(disc_match.group(1)) if disc_match else 1
                return track_no, duration, display, disc_no
            except Exception:
                return None, -1, file_path.stem, 1

        audio_files = [p for p in album_dir.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS]
        if not audio_files and not any(album_dir.glob("*.m3u")):
            return None

        meta_cache = {p: _audio_meta(p) for p in audio_files}
        audio_files.sort(
            key=lambda p: (
                meta_cache[p][3],
                meta_cache[p][0] is None,
                meta_cache[p][0] if meta_cache[p][0] is not None else 10_000,
                p.name.casefold(),
            )
        )

        playlist_base = (playlist_name or "").strip()
        if playlist_base.lower().endswith(".m3u"):
            playlist_base = playlist_base[:-4]
        safe_playlist = sanitize_playlist_name(playlist_base, album_dir.name)
        m3u_path = album_dir / f"{safe_playlist}.m3u"
        lines = ["#EXTM3U"]
        for p in audio_files:
            _, duration, display, _ = meta_cache[p]
            lines.append(f"#EXTINF:{duration},{display}")
            lines.append(p.name)
        write_m3u(m3u_path, lines)
        return m3u_path
    except Exception as e:
        print(f"Warning: failed to rebuild album M3U in {album_dir}: {e}")
        return None


def _refresh_album_m3u_if_present(override_dir: str | None) -> None:
    """Rebuild existing album-local M3U files after album-routed track downloads."""
    if not override_dir:
        return
    try:
        album_dir = Path(override_dir)
        if not album_dir.exists() or not album_dir.is_dir():
            return
        existing_m3us = [
            p for p in album_dir.iterdir()
            if p.is_file() and p.suffix.lower() == ".m3u"
        ]
        for m3u_path in existing_m3us:
            rebuild_album_m3u(album_dir, m3u_path.stem)
    except Exception as e:
        print(f"Warning: failed to refresh album M3U(s) in {override_dir}: {e}")


def create_bulk_playlist(
    bulk_import_id: str,
    playlist_name: str,
    use_playlists_dir: bool = False,
    user_id: str | None = None,
):
    """Create an M3U playlist from a bulk import after all downloads complete

    Waits until no job with the matching playlist_name is still queued or downloading,
    whether the rest succeeded or failed, then generates the M3U file.
    When use_playlists_dir is True and playlists_subdir is configured, the M3U and its
    relative track paths are written into the Playlists folder instead of Singles.
    """
    with db_conn() as conn:
        row = conn.execute(
            "SELECT override_dir FROM bulk_imports WHERE id = ?",
            (bulk_import_id,),
        ).fetchone()
    override_dir = (row[0] if row and row[0] else None)
    if override_dir:
        rebuild_album_m3u(Path(override_dir), playlist_name)
        return

    # Wait until nothing is still in flight (with timeout). This used to wait
    # for every job to be 'completed', which a failed one never is, so a single
    # dud in a fifty-track import held the M3U back for the full hour.
    max_wait_time = PLAYLIST_WAIT_MAX
    check_interval = PLAYLIST_WAIT_INTERVAL
    waited = 0

    while waited < max_wait_time:
        with db_conn() as conn:
            in_flight = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE playlist_name = ? AND status IN ('queued', 'downloading')",
                (bulk_import_id,)
            ).fetchone()[0]

        if not in_flight:
            break

        time.sleep(check_interval)
        waited += check_interval

    # Everything that downloaded, plus what the library already had: those are
    # skipped before they ever get a job (GitLab #109). Import order, so a
    # track rescued later still lands where it was asked for. `known` is the
    # file each one is already known to be, where there is one.
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """SELECT artist, title, known FROM (
                   SELECT COALESCE(t.line_num, 1000000000) AS pos, j.created_at AS at,
                          j.artist AS artist, j.title AS title, j.final_path AS known
                   FROM jobs j LEFT JOIN bulk_import_tracks t ON t.job_id = j.id
                   WHERE j.playlist_name = ? AND j.status = 'completed'
                   UNION ALL
                   SELECT t.line_num, t.created_at, t.artist, t.song, t.resolved_path
                   FROM bulk_import_tracks t
                   WHERE t.import_id = ? AND t.status = 'skipped'
               ) ORDER BY pos, at""",
            (bulk_import_id, bulk_import_id)
        )
        jobs = [dict(row) for row in cursor.fetchall()]

    if not jobs:
        return  # No successful downloads

    # Determine whether to write into the Playlists folder
    playlists_dir = get_playlists_dir(user_id=user_id) if use_playlists_dir else None
    safe_playlist = sanitize_playlist_name(playlist_name, bulk_import_id)
    m3u_dir = playlists_dir or get_singles_dir(user_id=user_id)

    # Build M3U playlist
    playlist_files = []
    for job in jobs:
        artist = job.get("artist", "Unknown")
        title = job.get("title", "Unknown")

        # A file the job already names wins over a lookup by name. "Same, keep
        # mine" on an Unsure track keeps "Drive (Live)" for "Drive", which the
        # name lookup would never find, so the track fell out of the playlist.
        known = Path(job["known"]) if job.get("known") else None
        if known and known.is_absolute() and known.is_file():
            playlist_files.append(_m3u_entry(known, m3u_dir, user_id=user_id))
            continue

        if playlists_dir:
            # Tracks were downloaded into Playlists/PlaylistName/
            track_dir = playlists_dir / safe_playlist
            stem = _playlist_stem(artist, title, title)
            found = False
            for ext in AUDIO_EXTENSIONS:
                candidate = track_dir / f"{stem}{ext}"
                if candidate.exists():
                    # Path in M3U is relative to the M3U file (which sits one level up)
                    playlist_files.append(f"{safe_playlist}/{stem}{ext}")
                    found = True
                    break
            if not found:
                # Album-routed, or already in the library (duplicate skip): include
                # it from wherever it lives.
                audio_file = check_duplicate(artist, title, user_id=user_id)
                if audio_file:
                    playlist_files.append(_m3u_entry(audio_file, m3u_dir, user_id=user_id))
        else:
            audio_file = check_duplicate(artist, title, user_id=user_id)
            if audio_file:
                playlist_files.append(_m3u_entry(audio_file, m3u_dir, user_id=user_id))

    if playlist_files:
        m3u_path = m3u_dir / f"{safe_playlist}.m3u"
        if playlists_dir:
            playlists_dir.mkdir(parents=True, exist_ok=True)
        merge_into_m3u(m3u_path, playlist_files)
        if playlists_dir:
            # The playlist pickers cache this folder's listing for minutes; a new
            # playlist should be there to add to from the next import, not later.
            from library.library_scans import snapshots
            snapshots.forget(("playlists", user_id, str(playlists_dir)))


def watched_playlist_m3u_path(playlist_id: str, name: str | None, custom_name: str | None,
                              use_playlists_dir: bool, custom_subdir: str | None,
                              user_id: str | None = None) -> Path:
    """Where a watched playlist's M3U lives: beside its tracks, named for what it goes by.

    The folder keeps the source's name (a ListenBrainz weekly gets a new one each
    week); only the M3U takes a name somebody chose (GitLab #110).
    """
    if custom_subdir:
        m3u_dir = resolve_custom_subdir(custom_subdir, user_id=user_id)
    elif use_playlists_dir:
        m3u_dir = get_playlists_dir(user_id=user_id)
    else:
        m3u_dir = None
    m3u_dir = m3u_dir or get_singles_dir(user_id=user_id)
    return m3u_dir / f"{sanitize_playlist_name(custom_name or name, playlist_id)}.m3u"


def rebuild_watched_playlist_m3u(playlist_id: str, playlist_name: str, use_playlists_dir: bool = False, sync_mode: str = "append", user_id: str | None = None, custom_subdir: str | None = None) -> Path | None:
    """Rebuild the M3U file for a watched playlist from all tracks marked as downloaded.

    Walks every downloaded track in the playlist, resolves the file on disk, and
    writes (or overwrites) the M3U. Called after each refresh cycle so the playlist
    file grows in step with the library.

    In mirror mode, tracks that have been removed from the upstream playlist (removed_at IS NOT NULL)
    are excluded from the M3U. Audio files are never deleted  -  only the playlist file changes.

    Returns the M3U path on success, None if no files could be resolved.
    """
    # A relink can ask for this while the library share has gone missing, and
    # an M3U written then lands on the host disk underneath the mount point.
    if library_problem():
        print(f"M3U rebuild for watched playlist {playlist_id} skipped: the music library is not mounted")
        return None

    # The owning user, if none was passed, so we use the right music directory
    # and settings; and the name the playlist goes by, which names its M3U.
    with db_conn() as conn:
        row = conn.execute(
            "SELECT user_id, custom_name FROM watched_playlists WHERE id = ?", (playlist_id,)
        ).fetchone()
    if row and user_id is None:
        user_id = row[0]
    custom_name = row[1] if row else None

    def _normalise_m3u_match_text(text: str) -> str:
        """Loose normaliser for matching playlist rows to on-disk files.

        Strips punctuation and common metadata fluff (remaster/live/edit suffixes)
        so tiny naming drift does not cause silent M3U drops.
        """
        t = (text or "").lower()
        # Remove bracketed descriptors.
        t = re.sub(r"\s*[\(\[].*?[\)\]]", "", t)
        # Remove common suffix noise.
        t = re.sub(r"\b(remaster(?:ed)?|radio edit|album version|live)\b.*$", "", t).strip()
        # Drop punctuation (straight and curly quotes alike), keep letters in any script.
        return words_only(t)

    def _candidate_pairs(row: sqlite3.Row) -> list[tuple[str, str]]:
        """Return artist/title pairs to try, preferring resolved job metadata."""
        pairs = []
        for a, t in (
            (row["job_artist"], row["job_title"]),
            (row["wpt_artist"], row["wpt_title"]),
        ):
            a = (a or "").strip()
            t = (t or "").strip()
            if not a or not t:
                continue
            if (a, t) not in pairs:
                pairs.append((a, t))
        return pairs

    def _resolve_from_playlist_folder(track_dir: Path, pairs: list[tuple[str, str]]) -> str | None:
        """Resolve a path for tracks expected in Playlists/<name>/.

        First try exact stems, then a loose match pass for metadata drift.
        """
        # Exact stem pass
        for artist, title in pairs:
            stem = _playlist_stem(artist, title, title)
            for ext in AUDIO_EXTENSIONS:
                candidate = track_dir / f"{stem}{ext}"
                if candidate.exists():
                    return f"{safe_playlist}/{candidate.name}"

        # Loose match pass
        parsed_files = []
        for ext in AUDIO_EXTENSIONS:
            parsed_files.extend(track_dir.glob(f"*{ext}"))

        for candidate in parsed_files:
            stem = candidate.stem
            if " - " not in stem:
                continue
            file_artist, file_title = stem.split(" - ", 1)
            file_artist_n = _normalise_m3u_match_text(file_artist)
            file_title_n = _normalise_m3u_match_text(file_title)
            for artist, title in pairs:
                artist_n = _normalise_m3u_match_text(artist)
                title_n = _normalise_m3u_match_text(title)
                artist_ok = (
                    artist_n and file_artist_n and
                    (artist_n in file_artist_n or file_artist_n in artist_n)
                )
                title_ok = (
                    title_n and file_title_n and
                    (title_n in file_title_n or file_title_n in title_n)
                )
                if artist_ok and title_ok:
                    return f"{safe_playlist}/{candidate.name}"
        return None

    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        # In mirror mode, exclude tracks that have been removed from the upstream playlist.
        # In append mode, keep everything ever downloaded regardless of upstream state.
        if sync_mode == "mirror":
            rows = conn.execute(
                """SELECT wpt.artist AS wpt_artist, wpt.title AS wpt_title,
                          wpt.resolved_path AS resolved_path, wpt.file_missing_at,
                          j.artist AS job_artist, j.title AS job_title
                   FROM watched_playlist_tracks wpt
                   LEFT JOIN jobs j ON j.id = wpt.job_id
                   WHERE playlist_id = ? AND downloaded_at IS NOT NULL AND removed_at IS NULL
                   ORDER BY COALESCE(position, 999999), first_seen""",
                (playlist_id,)
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT wpt.artist AS wpt_artist, wpt.title AS wpt_title,
                          wpt.resolved_path AS resolved_path, wpt.file_missing_at,
                          j.artist AS job_artist, j.title AS job_title
                   FROM watched_playlist_tracks wpt
                   LEFT JOIN jobs j ON j.id = wpt.job_id
                   WHERE playlist_id = ? AND downloaded_at IS NOT NULL
                   ORDER BY COALESCE(position, 999999), first_seen""",
                (playlist_id,)
            ).fetchall()

    if custom_subdir:
        playlists_dir = resolve_custom_subdir(custom_subdir, user_id=user_id)
    elif use_playlists_dir:
        playlists_dir = get_playlists_dir(user_id=user_id)
    else:
        playlists_dir = None
    safe_playlist = sanitize_playlist_name(playlist_name, playlist_id)
    m3u_dir = playlists_dir or get_singles_dir(user_id=user_id)

    playlist_files = []
    seen_paths = set()
    unresolved_rows: list[tuple[str, str, str, str]] = []
    synthetic_path_rows: list[tuple[str, str]] = []  # Navidrome knows about it but can't give a real path
    stale_navidrome_rows: list[tuple[str, str]] = []  # Navidrome path exists in DB but file is gone on disk

    def _is_real_path(p: Path) -> bool:
        """True when we have a path we can actually write into an M3U."""
        return p.is_absolute() or p.exists()

    def _is_navidrome_sentinel(p: Path | None) -> bool:
        """True when Navidrome found the track but returned a synthetic (relative) path.

        The sentinel is Path(title)  -  it's truthy so download blocking works,
        but it's not absolute and won't exist on disk. If we see this we know real
        path mode is off in Navidrome and the user needs to fix their settings.
        """
        return p is not None and not _is_real_path(p)

    for row in rows:
        # Watched track's stored names, used to look up all playlists this track is on
        # for the COMMENT tag (matches how watched_playlist_tracks is keyed).
        _cm_artist = row["wpt_artist"] or row["job_artist"] or ""
        _cm_title = row["wpt_title"] or row["job_title"] or ""

        # Fast path: if we stored the actual on-disk path at download time, use it directly.
        # This bypasses the artist/title lookup entirely, which is exactly what we need for
        # non-ASCII names where Spotify sends '山下達郎' but the file is 'Tatsuro Yamashita'.
        stored_path_str = row["resolved_path"] if row["resolved_path"] else None
        if stored_path_str:
            stored_path = Path(stored_path_str)
            if stored_path.exists():
                # Inside the playlist folder, an earlier week's folder, Singles or
                # Albums: all ours, all relative to the M3U. Only a path from
                # outside the music folder stays absolute.
                entry = _m3u_entry(stored_path, m3u_dir, user_id=user_id)
                if entry not in seen_paths:
                    seen_paths.add(entry)
                    playlist_files.append(entry)
                _tag_track_comment(stored_path, _cm_artist, _cm_title)
                continue
            # Stored path exists in DB but file is gone (manually deleted etc.)  -
            # fall through to normal lookup so at least the unresolved warning fires.

        pairs = _candidate_pairs(row)
        if not pairs:
            continue

        if row["file_missing_at"]:
            # The last refresh already looked everywhere this would (and a
            # playlist folder besides) and came back empty-handed. Looking again
            # on every rebuild cost 11 of a 12-second rebuild for two such tracks
            # on a 210-track playlist, and every finished download pays it.
            unresolved_rows.append((
                row["wpt_artist"] or "",
                row["wpt_title"] or "",
                row["job_artist"] or "",
                row["job_title"] or "",
            ))
            continue

        if playlists_dir:
            track_dir = playlists_dir / safe_playlist
            resolved = _resolve_from_playlist_folder(track_dir, pairs)
            if resolved and resolved not in seen_paths:
                seen_paths.add(resolved)
                playlist_files.append(resolved)
                _tag_track_comment(track_dir / Path(resolved).name, _cm_artist, _cm_title)
                continue

            # Track wasn't resolved inside the playlist folder  -  fall back through
            # duplicate checks using both job metadata and original watched metadata.
            existing = None
            navidrome_sentinel_hit = False
            for artist, title in pairs:
                local = check_duplicate(artist, title, user_id=user_id)
                if local and _is_real_path(local):
                    existing = local
                    break
                nav = check_navidrome_duplicate(artist, title, user_id=user_id)
                if nav and _is_real_path(nav):
                    existing = nav
                    break
                lidarr = check_lidarr_duplicate(artist, title, user_id=user_id)
                if lidarr and _is_real_path(lidarr):
                    existing = lidarr
                    break
                if _is_navidrome_sentinel(nav) or (lidarr and not lidarr.is_absolute()):
                    navidrome_sentinel_hit = True

            if existing:
                existing_path = _m3u_entry(existing, m3u_dir, user_id=user_id)
                if existing_path not in seen_paths:
                    seen_paths.add(existing_path)
                    playlist_files.append(existing_path)
                    # Absolute path from Navidrome that doesn't exist on our filesystem = stale entry
                    if existing.is_absolute() and not existing.exists():
                        stale_navidrome_rows.append((row["wpt_artist"] or "", row["wpt_title"] or ""))
                _tag_track_comment(existing, _cm_artist, _cm_title)
            elif navidrome_sentinel_hit:
                synthetic_path_rows.append((row["wpt_artist"] or "", row["wpt_title"] or ""))
            else:
                unresolved_rows.append((
                    row["wpt_artist"] or "",
                    row["wpt_title"] or "",
                    row["job_artist"] or "",
                    row["job_title"] or "",
                ))
        else:
            audio_file = None
            navidrome_sentinel_hit = False
            for artist, title in pairs:
                local = check_duplicate(artist, title, user_id=user_id)
                if local and _is_real_path(local):
                    audio_file = local
                    break
                nav = check_navidrome_duplicate(artist, title, user_id=user_id)
                if nav and _is_real_path(nav):
                    audio_file = nav
                    break
                lidarr = check_lidarr_duplicate(artist, title, user_id=user_id)
                if lidarr and _is_real_path(lidarr):
                    audio_file = lidarr
                    break
                if _is_navidrome_sentinel(nav) or (lidarr and not lidarr.is_absolute()):
                    navidrome_sentinel_hit = True

            if audio_file:
                _tag_track_comment(audio_file, _cm_artist, _cm_title)
                entry = _m3u_entry(audio_file, m3u_dir, user_id=user_id)
                if entry not in seen_paths:
                    seen_paths.add(entry)
                    playlist_files.append(entry)
                    # Navidrome says it exists but our filesystem disagrees = stale DB entry
                    if not audio_file.exists():
                        stale_navidrome_rows.append((row["wpt_artist"] or "", row["wpt_title"] or ""))
            elif navidrome_sentinel_hit:
                synthetic_path_rows.append((row["wpt_artist"] or "", row["wpt_title"] or ""))
            else:
                unresolved_rows.append((
                    row["wpt_artist"] or "",
                    row["wpt_title"] or "",
                    row["job_artist"] or "",
                    row["job_title"] or "",
                ))

    if not playlist_files:
        return None

    # The tracks live under the source's name; the M3U answers to whatever the
    # playlist has been renamed to.
    m3u_path = m3u_dir / f"{sanitize_playlist_name(custom_name or playlist_name, playlist_id)}.m3u"
    if playlists_dir:
        playlists_dir.mkdir(parents=True, exist_ok=True)

    # Before a refresh drops or reorders what the file held, keep that as an
    # earlier version the player can play again (library/playlist_snapshots.py).
    playlist_snapshots.keep_outgoing(playlist_id, user_id, m3u_path, playlist_files)
    write_m3u(m3u_path, ["#EXTM3U", *playlist_files])

    # Persist stale path count so the frontend can warn the user
    stale_count = len(stale_navidrome_rows)
    with db_conn() as conn:
        conn.execute(
            "UPDATE watched_playlists SET stale_navidrome_paths = ? WHERE id = ?",
            (stale_count, playlist_id)
        )
    if stale_count:
        print(
            f"WARNING: {stale_count} track(s) in playlist '{playlist_name}' have stale Navidrome entries "
            f"(file deleted from disk but still in Navidrome's database). These are written into the M3U "
            f"but won't play. Fix: Navidrome > Settings > Missing Files > Select All > Remove from Database, "
            f"then re-scan your library."
        )
        for w_artist, w_title in stale_navidrome_rows[:20]:
            print(f"  stale path: '{w_artist} - {w_title}'")

    if synthetic_path_rows:
        print(
            f"WARNING: Navidrome returned synthetic (fake) paths for {len(synthetic_path_rows)} track(s) "
            f"in playlist '{playlist_name}'. These tracks exist in Navidrome but cannot be added to the "
            f"M3U because real path mode is disabled. Enable it in Navidrome Settings > Players, or run "
            f"'Test Connection' in MusicGrabber Settings to fix this automatically."
        )
        for w_artist, w_title in synthetic_path_rows[:20]:
            print(f"  synthetic path: '{w_artist} - {w_title}'")
    if unresolved_rows:
        print(
            f"Watched playlist M3U unresolved tracks: {len(unresolved_rows)} "
            f"(playlist '{playlist_name}')"
        )
        for w_artist, w_title, j_artist, j_title in unresolved_rows[:20]:
            print(
                f"  unresolved: expected '{w_artist} - {w_title}' | "
                f"job '{j_artist or 'Unknown'} - {j_title or 'Unknown'}'"
            )
    print(f"Watched playlist M3U updated: {m3u_path.name} ({len(playlist_files)} tracks)")
    return m3u_path


def rebuild_playlist_m3u_from_row(playlist_row) -> Path | None:
    """rebuild_watched_playlist_m3u for a watched_playlists row with id, name,
    use_playlists_dir, sync_mode, custom_subdir and user_id.

    custom_subdir and user_id matter: without them a playlist routed to its
    own folder gets rebuilt against the default Playlists dir instead, which
    writes the M3U somewhere nobody is looking. Every other caller passes both,
    and this is how the ones that hold a row do it.
    """
    return rebuild_watched_playlist_m3u(
        playlist_row["id"], playlist_row["name"],
        use_playlists_dir=bool(playlist_row["use_playlists_dir"]),
        sync_mode=playlist_row["sync_mode"] or "append",
        user_id=playlist_row["user_id"],
        custom_subdir=playlist_row["custom_subdir"] or None,
    )


# Playlists with a background rebuild under way, mapped to the arguments for one
# more pass if somebody asked again meanwhile (None if nobody has).
_SOON_REBUILDS: dict[str, tuple | None] = {}
_SOON_REBUILDS_GUARD = threading.Lock()


def rebuild_watched_playlist_m3u_soon(playlist_id: str, playlist_name: str, **kwargs) -> None:
    """rebuild_watched_playlist_m3u on a background thread, for callers who should not wait.

    Asking again while one is running does not start a second (two rebuilds
    racing to write the same file, the older one possibly last); it books one
    more pass after the current one, which reads the database afresh. Five
    quick relinks therefore cost two rebuilds, not five.
    """
    with _SOON_REBUILDS_GUARD:
        if playlist_id in _SOON_REBUILDS:
            _SOON_REBUILDS[playlist_id] = (playlist_name, kwargs)
            return
        _SOON_REBUILDS[playlist_id] = None

    def run(name: str, options: dict) -> None:
        while True:
            try:
                rebuild_watched_playlist_m3u(playlist_id, name, **options)
            except Exception as e:
                print(f"Background M3U rebuild failed for watched playlist {playlist_id}: {e}")
            with _SOON_REBUILDS_GUARD:
                again = _SOON_REBUILDS.get(playlist_id)
                if again is None:
                    _SOON_REBUILDS.pop(playlist_id, None)
                    return
                _SOON_REBUILDS[playlist_id] = None
            name, options = again

    spawn_daemon_thread(run, playlist_name, kwargs)


def _watched_playlist_m3u_disabled(playlist_name: str, user_id: str | None) -> bool:
    """True when a watched playlist owns this M3U and has "Create M3U" switched off.

    The per-download append and the full rebuild both write
    <playlists dir>/<playlist name>.m3u, so the rebuild's make_m3u check counted
    for very little while the append cheerfully created the file behind its back.
    Worse, it appended in download order, so the M3U drifted away from the
    upstream running order it was meant to mirror. If another playlist of the
    same name still wants an M3U they share the file, so somebody has to write
    it and the append stands.
    """
    if not playlist_name:
        return False
    try:
        with db_conn() as conn:
            rows = conn.execute(
                "SELECT make_m3u FROM watched_playlists WHERE user_id IS ? AND name = ?",
                (user_id, playlist_name),
            ).fetchall()
    except Exception as e:
        print(f"Warning: could not check make_m3u for playlist '{playlist_name}': {e}")
        return False
    if not rows:
        # Not a watched playlist at all (bulk import, manual routing); carry on.
        return False
    return not any(row[0] for row in rows)


def _watched_playlist_m3u_name(playlist_name: str, user_id: str | None) -> str:
    """The name a watched playlist's M3U goes by, once somebody has renamed it.

    Jobs carry the source's name, because that is what names the folder they
    land in. Anything that is not a renamed watched playlist keeps its own.
    """
    try:
        with db_conn() as conn:
            row = conn.execute(
                """SELECT custom_name FROM watched_playlists
                   WHERE user_id IS ? AND name = ? AND custom_name IS NOT NULL
                   ORDER BY id LIMIT 1""",
                (user_id, playlist_name),
            ).fetchone()
    except Exception:
        return playlist_name
    return row[0] if row else playlist_name


def _append_to_physical_m3u(audio_file: Path, playlist_name: str, use_playlists_dir: bool, user_id: str | None = None, custom_subdir: str | None = None) -> None:
    """Append a downloaded track's path to a physical .m3u file.

    Runs whenever a playlist_name is supplied, unless a watched playlist of that
    name has "Create M3U" turned off. When a Playlists folder (or custom subdir)
    is configured, the M3U lives there alongside the audio; otherwise we fall
    back to writing the M3U at the Singles root so the playlist still gets a
    file, matching how generate_playlist_m3u behaves for bulk imports.
    Avoids duplicating entries that are already in the file.
    """
    if not playlist_name:
        return

    # "Create M3U" off means exactly that: do not create one, do not touch an
    # existing one. Downloading tracks into the folder carries on as normal.
    if _watched_playlist_m3u_disabled(playlist_name, user_id):
        return

    if custom_subdir:
        playlists_dir = resolve_custom_subdir(custom_subdir, user_id=user_id)
    elif use_playlists_dir:
        playlists_dir = get_playlists_dir(user_id=user_id)
    else:
        playlists_dir = None

    safe_playlist = sanitize_playlist_name(_watched_playlist_m3u_name(playlist_name, user_id), playlist_name)
    if playlists_dir:
        m3u_path = playlists_dir / f"{safe_playlist}.m3u"
        try:
            playlists_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
    else:
        # No Playlists folder configured. Drop the M3U into Singles so the user
        # still gets a playlist file rather than a silent no-op.
        m3u_path = get_singles_dir(user_id=user_id) / f"{safe_playlist}.m3u"
    # Relative to the M3U (Rock Mix/Track.ext, ../Albums/...), so it stays portable
    # and matches what a full rebuild writes.
    relative_path = _m3u_entry(audio_file, m3u_path.parent, user_id=user_id)

    try:
        # Under the file's lock, so two first arrivals cannot both write the
        # header or both pass the duplicate check, and a rebuild cannot land
        # between the check and the append.
        with m3u_lock(m3u_path):
            # Write header if new file; avoid duplicate entries if it already exists
            if not m3u_path.exists():
                with m3u_path.open("w", encoding="utf-8") as f:
                    f.write(f"#EXTM3U\n{relative_path}\n")
                return
            # Not every M3U in the wild is UTF-8 (hello, Latin-1), so compare and
            # append in whatever the file is written in.
            from library.playlist_files import m3u_encoding, encode_m3u, _atomic_write
            raw = m3u_path.read_bytes()
            encoding = m3u_encoding(raw)
            existing = raw.decode(encoding, errors="surrogateescape")
            if relative_path in existing.splitlines():
                return
            line = f"{relative_path}\n"
            try:
                addition = line.encode(encoding)
            except UnicodeEncodeError:
                # A name the old code page cannot spell: the whole file moves to
                # UTF-8, rather than one line of it.
                _atomic_write(m3u_path, encode_m3u(existing + line, encoding))
                return
            with m3u_path.open("ab") as f:
                f.write(addition)
    except Exception as e:
        print(f"Warning: could not update {m3u_path}: {e}")
