"""
MusicGrabber - Album Gaps (Manage, Library, Incomplete albums)

Which albums in the library are missing tracks, and fetching only those.

A gap needs two things: what is on disk, which the library index knows, and what
should be, which is the album's MusicBrainz tracklist. Tracklists are fetched once,
in the background when asked, and kept; the gaps are worked out afresh every time
from the two, so a track that lands closes its own gap with nothing to update.

Being wrong costs the owner a second copy of a song, so doubt counts as present.
Nothing here downloads anything until fill_album() is called for one album.
"""

import json
import re
import sqlite3
import threading
from collections import Counter
from pathlib import Path

from core.constants import (
    ALBUM_GAP_GIVE_UP_AFTER, ALBUM_GAP_MIN_TRACKS, ALBUM_GAP_RETRY_DAYS, MUSIC_DIR,
)
from core.db import db_conn
from core.paths import resolve_inside
from core.settings import get_playlists_dir, get_setting, get_setting_bool, get_singles_dir
from core.utils import _normalise_duplicate_stem, artist_credit_match_score, file_title_answers, spawn_daemon_thread
from ingest.albums import album_track_numbers
from library import library_index
from metadata.musicbrainz import MusicBrainzUnavailable
from metadata.releases import browse_album_editions, fetch_album_release
from toolkit.matching import core_string


class AlbumGapError(Exception):
    """Something to tell the user, with the HTTP status that suits it."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


# One check per music root at a time: {root: {"done": n, "total": n, "error": str | None}}
_checks: dict[str, dict] = {}
_checks_lock = threading.Lock()


def _root(user_id: str | None) -> str:
    return str(Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id)))


def _skipped_folders(user_id: str | None, root: str) -> list[str]:
    """Playlists and Singles hold loose songs that name an album, not albums."""
    skipped = []
    for folder in (get_playlists_dir(user_id=user_id), get_singles_dir(user_id=user_id)):
        found = resolve_inside(folder, root) if folder else None
        if found and found[0] != found[1]:
            skipped.append(found[0].relative_to(found[1]).as_posix() + "/")
    return skipped


def _sidecar_release(folder: Path) -> str:
    try:
        return str(json.loads((folder / ".albuminfo").read_text(encoding="utf-8")).get("release_mbid") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _library_albums(user_id: str | None) -> list[dict] | None:
    """Albums on disk with enough tracks to call an album, or None with no index."""
    root = _root(user_id)
    files = library_index.album_files(root)
    if files is None:
        return None
    skipped = tuple(_skipped_folders(user_id, root))
    albums = []
    for (folder, _name), rows in files.items():
        if len(rows) < ALBUM_GAP_MIN_TRACKS or not folder or f"{folder}/".startswith(skipped):
            continue
        # A folder whose files disagree on the release is still one album here: a
        # stray ID on two tracks must not make them look missing.
        release = Counter(r["release_mbid"] for r in rows if r["release_mbid"]).most_common(1)
        albums.append({
            "folder": folder, "album": rows[0]["album"], "files": rows,
            "release": release[0][0] if release else _sidecar_release(Path(root) / folder),
        })
    return albums


def _tracklists() -> dict[str, dict]:
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT release_mbid, year, title, tracks, edition_checks, "
            "fetched_at < datetime('now', ?) AS stale FROM album_tracklists",
            (f"-{ALBUM_GAP_RETRY_DAYS} days",),
        ).fetchall()
    return {r["release_mbid"]: {"year": r["year"], "title": r["title"], "stale": bool(r["stale"]),
                                "tracks": json.loads(r["tracks"]),
                                "edition_checks": json.loads(r["edition_checks"])} for r in rows}


def _needs_fetching(album: dict, known: dict[str, dict]) -> bool:
    """Never asked, or asked long enough ago to be worth asking again after no answer."""
    entry = known.get(album["release"])
    if not album["release"]:
        return False
    if entry is None or not entry["tracks"]:
        return entry is None or entry["stale"]
    return _needs_edition_check(album, entry)


def _same_edition_tracks(tracks: list[dict], files: list[dict]) -> bool:
    """Require a distinct file for every track, allowing different numbering."""
    if not tracks or len(tracks) > len(files):
        return False
    remaining = list(files)
    unresolved = []
    for track in tracks:
        recording = track.get("recording_mbid")
        file = next((f for f in remaining if recording and f.get("recording_mbid") == recording), None)
        if file is None:
            unresolved.append(track)
        else:
            remaining.remove(file)
    for track in unresolved:
        wanted = _normalise_duplicate_stem(track["title"])
        matches = [f for f in remaining if wanted and wanted == _normalise_duplicate_stem(f["title"] or "")
                   and artist_credit_match_score(track["artist"], f["artist"]) >= 1.0
                   and _compatible_edition_recording(track, f)]
        if len(matches) != 1:
            return False
        remaining.remove(matches[0])
    return True


def _compatible_edition_recording(track: dict, file: dict) -> bool:
    """Different MusicBrainz recording IDs need corroborating running times."""
    if not (track.get("recording_mbid") and file.get("recording_mbid")):
        return True
    expected, actual = track.get("seconds"), file.get("duration")
    return bool(expected and actual and abs(expected - actual) <= 3)


def _possible_smaller_edition(album: dict, release: dict) -> bool:
    count = len(album["files"])
    wanted = _wanted_tracks(release)
    if len(wanted) <= count:
        return False
    missing = _missing(wanted, album["files"])
    return bool(missing) and (len(wanted) - len(missing)) * 2 >= len(wanted)


def _needs_edition_check(album: dict, release: dict) -> bool:
    return (str(len(album["files"])) not in release.get("edition_checks", {})
            and _possible_smaller_edition(album, release) and not _complete_edition_size(album, release))


def _missing(tracks: list[dict], files: list[dict]) -> list[dict]:
    """The tracks of a release that no file answers for.

    Each file answers for one track: by recording ID, then title and place, then
    title, then place alone (a title filed in another alphabet, say). If as many
    files are left over as tracks, they are most likely those tracks under names
    we cannot read, and nothing is missing. A second copy of a song we did place
    is not one of those.

    Two kinds of doubt are left out. A song filed joined to its neighbour ("Hard
    Feelings/Loveless") is here. And a title the release repeats, once we have one
    of them, is an instrumental or another session that nothing in the title tells
    apart: fetching it would bring a second copy of the song already here.
    """
    left = list(files)
    open_tracks = list(tracks)

    def settle(answers) -> None:
        for track in list(open_tracks):
            file = next((f for f in left if answers(track, f)), None)
            if file is not None:
                left.remove(file)
                open_tracks.remove(track)

    def same_title(track, file) -> bool:
        wanted, filed = track["title"], file["title"] or ""
        return bool(filed) and (file_title_answers(wanted, filed) or file_title_answers(filed, wanted))

    def same_place(track, file) -> bool:
        return (file["disc_no"] or 1, file["track_no"]) == (track["disc_number"], track["track_number"])

    def same_recording(track, file) -> bool:
        return bool(track.get("recording_mbid")) and track["recording_mbid"] == file["recording_mbid"]

    settle(same_recording)
    settle(lambda t, f: same_place(t, f) and same_title(t, f))
    settle(same_title)
    settle(same_place)
    unread = [f for f in left if not any(same_recording(t, f) or same_title(t, f) for t in tracks)]
    if len(unread) >= len(open_tracks):
        return []

    def parts(title) -> set[str]:
        return {core_string(part) for part in (title or "").split("/")} - {""}

    joined = set().union(*(parts(f["title"]) for f in files if "/" in (f["title"] or "")))
    whole = {core_string(f["title"] or "") for f in files}
    placed = {core_string(t["title"]) for t in tracks if t not in open_tracks}
    return [t for t in open_tracks
            if core_string(t["title"]) not in joined | placed
            and not ("/" in t["title"] and parts(t["title"]) & whole)]


def _wanted_tracks(release: dict) -> list[dict]:
    """The songs of a release, numbered: no videos, and none of a CD's data tracks."""
    tracks = [dict(t) for t in release["tracks"]]
    for track, number in zip(tracks, album_track_numbers(tracks)):
        track["track_number"] = number
    return [t for t in tracks if not t.get("video") and core_string(t["title"]) != "datatrack"]


def _gap(album: dict, release: dict, user_id: str | None, root: str, from_library: bool) -> dict | None:
    """This album's missing tracks, or None when it is whole or barely begun."""
    wanted = _wanted_tracks(release)
    missing = _missing(wanted, album["files"])
    if not missing or (len(wanted) - len(missing)) * 2 < len(wanted):
        return None
    if from_library:
        # Owned on another album counts, when that is how this library is set up.
        missing = [t for t in missing if not library_index.find_by_tags(root, t["artist"], t["title"])]
        if not missing:
            return None
    return {"have": len(wanted) - len(missing), "total": len(wanted), "missing": missing}


def _complete_edition_size(album: dict, release: dict) -> int:
    """How many tracks the biggest edition this folder holds all of has, or 0 for none."""
    files, size = album["files"], 0
    for count, candidates in release.get("edition_checks", {}).items():
        if int(count) > len(files):
            continue
        for edition in candidates:
            tracks = _wanted_tracks(edition)
            # A three-song sampler of the album is an edition too, and owning its
            # songs must not hide the ones missing here.
            if len(tracks) * 2 >= len(files) and _same_edition_tracks(tracks, files):
                size = max(size, len(tracks))
    return size


def _album_artist(files: list[dict]) -> str:
    named = Counter(f["album_artist"] for f in files if f["album_artist"]).most_common(1)
    if named:
        return named[0][0]
    artist, count = Counter(f["artist"] for f in files if f["artist"]).most_common(1)[0] \
        if any(f["artist"] for f in files) else ("", 0)
    return artist if count * 2 > len(files) else "Various Artists"


def _filling() -> set[str]:
    with db_conn() as conn:
        return {r[0] for r in conn.execute(
            "SELECT override_dir FROM bulk_imports WHERE override_dir IS NOT NULL "
            "AND completed_at IS NULL AND status IN ('pending', 'processing')")}


def list_gaps(user_id: str | None) -> dict:
    """Every album at least half here with tracks missing, and how much is unchecked."""
    root = _root(user_id)
    with _checks_lock:
        check = dict(_checks.get(root) or {})
    running = bool(check) and not check.get("finished")
    base = {"index_ready": True, "running": running, "done": check.get("done", 0),
            "to_do": check.get("total", 0), "error": check.get("error")}
    albums = _library_albums(user_id)
    if albums is None:
        return {**base, "index_ready": False, "albums": [], "edition_extras": [],
                "unchecked": 0, "unidentified": 0, "checked": 0,
                "complete_other_edition": 0}
    known, filling = _tracklists(), _filling()
    from_library = get_setting_bool("album_tracks_from_library", False)
    found, extras = [], []
    unchecked, unidentified, checked, complete_other_edition = 0, 0, 0, 0
    for album in albums:
        release = known.get(album["release"]) if album["release"] else None
        if _needs_fetching(album, known):
            unchecked += 1
        elif not release or not release["tracks"]:
            unidentified += 1
        else:
            checked += 1
            complete = _complete_edition_size(album, release)
            gap = _gap(album, release, user_id, root, from_library)
            if gap:
                if complete:
                    complete_other_edition += 1
                folder = str(Path(root) / album["folder"])
                (extras if complete else found).append({
                    "folder": album["folder"], "album": album["album"], "artist": _album_artist(album["files"]),
                    "release": album["release"], "have": gap["have"], "total": gap["total"],
                    "complete_tracks": complete,
                    # From the files: `have` also counts repeated titles _missing was unsure about.
                    "extra_tracks": max(0, min(gap["have"], len(album["files"])) - complete) if complete else 0,
                    "filling": any(d == folder or d.startswith(f"{folder}/") for d in filling),
                    "missing": [{"disc": t["disc_number"], "discs": t["disc_total"], "number": t["track_number"],
                                 "title": t["title"], "artist": t["artist"]} for t in gap["missing"]],
                })
    for items in (found, extras):
        items.sort(key=lambda a: (a["artist"].casefold(), a["album"].casefold(), a["folder"]))
    return {**base, "albums": found, "edition_extras": extras,
            "unchecked": unchecked, "unidentified": unidentified, "checked": checked,
            "complete_other_edition": complete_other_edition}


def start_check(user_id: str | None) -> bool:
    """Fetch the tracklists not seen yet, in the background. False if already at it."""
    root = _root(user_id)
    with _checks_lock:
        if root in _checks and not _checks[root].get("finished"):
            return False
        _checks[root] = {"done": 0, "total": 0, "error": None}
    spawn_daemon_thread(_check, user_id, root)
    return True


def _check(user_id: str | None, root: str) -> None:
    progress = _checks[root]
    try:
        known = _tracklists()
        releases: dict[str, list[dict]] = {}
        for album in _library_albums(user_id) or []:
            if _needs_fetching(album, known):
                releases.setdefault(album["release"], []).append(album)
        progress["total"] = len(releases)
        failures = 0
        for release_mbid in releases:
            try:
                release = fetch_album_release(release_mbid)
                if not release["tracks"] and known.get(release_mbid, {}).get("tracks"):
                    # This refresh is for edition evidence. A missing upstream
                    # response must not throw away the tracklist we already have.
                    raise MusicBrainzUnavailable("MusicBrainz returned no tracks for a cached release")
                editions = _check_editions(release_mbid, release, releases[release_mbid], known)
                failures = 0
            except MusicBrainzUnavailable:
                failures += 1
                if failures >= ALBUM_GAP_GIVE_UP_AFTER:
                    progress["error"] = "MusicBrainz stopped answering. Check again later to carry on from here."
                    return
                continue
            with db_conn() as conn:
                conn.execute(
                    """INSERT INTO album_tracklists (release_mbid, year, title, tracks, edition_checks, fetched_at)
                       VALUES (?, ?, ?, ?, ?, datetime('now'))
                       ON CONFLICT(release_mbid) DO UPDATE SET year=excluded.year, title=excluded.title,
                           tracks=excluded.tracks, fetched_at=excluded.fetched_at,
                           edition_checks=json_patch(album_tracklists.edition_checks, excluded.edition_checks)""",
                    (release_mbid, release.get("year") or "", release.get("title") or "",
                     json.dumps(release["tracks"]), json.dumps(editions)))
                conn.commit()
            progress["done"] += 1
    except Exception as exc:
        print(f"Album gap check failed: {exc}")
        progress["error"] = "The check stopped early. Try it again."
    finally:
        progress["finished"] = True


def _check_editions(release_mbid: str, release: dict, albums: list[dict], known: dict) -> dict:
    if not release["tracks"]:
        return {}
    previous = known.get(release_mbid, {}).get("edition_checks", {})
    counts = {str(len(a["files"])) for a in albums if _possible_smaller_edition(a, release)} - previous.keys()
    if not counts:
        return {}
    group = release.get("release_group_mbid")
    checked = {count: [] for count in counts}
    seen = set()
    for candidate, edition in browse_album_editions(group) if group else ():
        tracks = _wanted_tracks(edition)
        edition_size = len(tracks)
        relevant = [count for count in counts if ALBUM_GAP_MIN_TRACKS <= edition_size <= int(count)]
        if candidate == release_mbid or not relevant:
            continue
        # Country and format variants frequently repeat exactly the same recordings.
        key = tuple((t["disc_number"], t["track_number"], t.get("recording_mbid"),
                     t["title"], t["artist"]) for t in tracks)
        if key not in seen:
            seen.add(key)
            for count in relevant:
                checked[count].append({"tracks": edition["tracks"]})
    return checked


def _disc_folder(album_dir: Path, album: dict, disc: int) -> Path:
    """Where this disc's tracks live: beside its other tracks, in a set filed by disc."""
    parents = {int(f["disc_no"] or 1): Path(f["relative_path"]).parent.name
               for f in album["files"] if Path(f["relative_path"]).parent.as_posix() != album["folder"]}
    if not parents:
        return album_dir
    if disc in parents:
        return album_dir / parents[disc]
    # A disc with nothing here yet: name it as its neighbour is named ("CD 01" -> "CD 02").
    return album_dir / re.sub(r"\d+", lambda m: str(disc).zfill(len(m[0])), next(iter(parents.values())), count=1)


def fill_album(user_id: str | None, folder: str, album_name: str, *, include_extras: bool = False) -> dict:
    """Queue one album's missing tracks into the folder the album already lives in."""
    from ingest.bulk_import import start_bulk_import_for_tracks

    root = _root(user_id)
    album = next((a for a in _library_albums(user_id) or []
                  if a["folder"] == folder and a["album"].casefold() == album_name.casefold()), None)
    release = _tracklists().get(album["release"]) if album else None
    if release and release["tracks"] and _needs_edition_check(album, release):
        raise AlbumGapError(409, "Check albums to confirm which edition this folder contains before filling it")
    complete = bool(release and _complete_edition_size(album, release))
    if complete and not include_extras:
        raise AlbumGapError(404, "This folder already contains a complete edition of the album")
    if include_extras and not complete:
        raise AlbumGapError(409, "The complete edition could not be confirmed. Check albums again.")
    gap = _gap(album, release, user_id, root, get_setting_bool("album_tracks_from_library", False)) \
        if release and release["tracks"] else None
    if not gap:
        raise AlbumGapError(404, "Nothing is missing from that album any more")
    album_dir = Path(root) / album["folder"]
    if not resolve_inside(album_dir, root) or not album_dir.is_dir():
        raise AlbumGapError(409, "That album's folder has gone. Scan the library, then try again.")

    by_folder: dict[Path, list[dict]] = {}
    for track in gap["missing"]:
        by_folder.setdefault(_disc_folder(album_dir, album, track["disc_number"]), []).append(track)
    queued = 0
    for target, tracks in by_folder.items():
        try:
            start_bulk_import_for_tracks(
                tracks=[(t["artist"] or _album_artist(album["files"]), t["title"]) for t in tracks],
                track_isrcs=[t.get("isrc") for t in tracks],
                track_positions=[{key: t.get(key) for key in (
                    "track_number", "track_total", "disc_number", "disc_total", "seconds")} for t in tracks],
                convert_audio=get_setting_bool("default_convert_audio", False, user_id=user_id),
                user_id=user_id,
                override_dir=str(target),
                album_release_mbid=album["release"],
                album_total_tracks=len(release["tracks"]),
                album_year=release["year"],
                # Named as the files beside it are, or players would show two albums.
                album_title=album["album"],
                album_artist=_album_artist(album["files"]),
                album_release_title=release["title"],
            )
        except sqlite3.IntegrityError:
            continue  # Already on its way: the database allows one import per folder
        queued += len(tracks)
    if not queued:
        raise AlbumGapError(409, "That album is already being filled")
    return {"queued": queued}
