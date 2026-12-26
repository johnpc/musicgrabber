"""
MusicGrabber - The library health scan

One pass over the library where there used to be two that never spoke. The
upgrade scan walked Singles and Playlists every day; the provenance audit opened
every file in the library whenever someone pressed its button, on four threads,
for as long as that took over SMB. Both were working out the codecs, bitrates
and SOURCE tags the library index had already written down.

A health scan, for one user:

1. Brings the library index up to date. When nothing has changed that is a
   stat of every file: nine seconds for Karl's 21,100 tracks over SMB.
2. Re-ranks Track Upgrades candidates, if Track Upgrades is on. Ranking hashes
   each new MusicGrabber file in Singles and Playlists once, which is a full
   read, so nobody who never asked for upgrades pays for it.
3. Moves empty (0 byte) audio files to Trash: a few at a time, old ones only,
   and nothing at all if there are suspiciously many (see `tidy_empty_files`).
4. Publishes the provenance report, built from the index's rows.

It runs on its own for every non-peon once per `UPGRADE_SCAN_INTERVAL_HOURS`,
and whenever someone presses Scan Library on Watched, Upgrades or Audit.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path

from core.constants import (
    DB_PATH,
    EMPTY_FILE_LIMIT,
    EMPTY_FILE_MAX_SHARE,
    EMPTY_FILE_MIN_AGE_HOURS,
    LIBRARY_MOUNT_RECHECK_SECONDS,
    MUSIC_DIR,
    UPGRADE_SCAN_INTERVAL_HOURS,
)
from core.db import db_conn
from core.settings import get_setting, get_setting_int, get_trash_dir
from core.utils import move_to_trash, spawn_daemon_thread
from library import audio_provenance, library_index, lossless_check, sound_analysis, upgrades
from library.library_mount import library_problem

SCHEDULER_START_DELAY_SECONDS = 45
SCHEDULER_CHECK_SECONDS = 3600

_scheduler_running = False
_scheduler_lock = threading.Lock()


def music_root(user_id: str | None) -> Path:
    """The library root, spelt exactly as the index keys it, so its rows are ours."""
    return Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))


def _own_folders_inside(user_id: str | None, root: Path) -> list[str]:
    """Our own folders that sit inside the library, as root-relative prefixes.

    Trash and the upgrade quarantine normally live under /data, out of the way,
    but a Soulseek staging folder (or a bin pointed into the share) can sit
    inside the library. Nothing in there is part of the library yet, and an
    empty file in staging is usually a download that has not started.
    """
    candidates = {get_trash_dir(user_id), DB_PATH.parent / ".upgrade_quarantine"}
    staging = get_setting("slskd_downloads_path", "", user_id=user_id).strip()
    if staging:
        candidates.add(Path(staging))
    try:
        resolved_root = root.resolve()
    except OSError:
        return []
    prefixes = []
    for candidate in candidates:
        try:
            rel = candidate.resolve().relative_to(resolved_root)
        except (OSError, ValueError):
            continue
        if rel.parts:
            prefixes.append(rel.as_posix() + "/")
    return prefixes


def _fresh_index_rows(root: Path) -> list[dict]:
    """Bring the index up to date for this root and return its rows.

    Raises with a message fit for the report's status line when the index cannot
    vouch for the library, because everything after this trusts what it says.
    """
    if not root.is_dir():
        raise RuntimeError(f"Music directory is not available: {root}")
    summary = library_index.reconcile(root)
    if summary["delete_skipped"]:
        raise RuntimeError(
            "the library looks far smaller than it did last time, so nothing was "
            "touched. Check the mount"
        )
    # The daily index pass may simply be running already. Its last published
    # rows are at most a day old, and anything acted on is checked on disk first.
    if summary["error"] and not library_index.reconcile_in_progress(root):
        raise RuntimeError(f"the library index could not be brought up to date ({summary['error']})")
    rows = library_index.indexed_files(root)
    if rows is None:
        raise RuntimeError(
            "the library index has not finished its first pass yet. It will, and "
            "the next scan will have something to say"
        )
    return rows


def _files(count: int) -> str:
    return f"{count} empty file" + ("" if count == 1 else "s")


def tidy_empty_files(user_id: str | None, root: Path, rows: list[dict]) -> tuple[str | None, dict[str, str]]:
    """Move empty audio files to the bin, within limits. Returns (note, outcomes).

    An empty file is never music; it is a download or a copy that died before
    the first byte. But a mount having a bad day can report every size as 0, and
    "the scan binned my library" is not a sentence anybody should get to say. So
    if there are more than EMPTY_FILE_LIMIT of them, or they make up
    EMPTY_FILE_MAX_SHARE of the library or more, nothing moves and the note says
    why. Each file is checked on disk again first, and one changed within the
    last EMPTY_FILE_MIN_AGE_HOURS is left alone, since it may still be arriving.
    Trash, not deletion, so a wrong call costs a restore.

    `outcomes` maps each empty file's relative path to what happened to it.
    """
    empties = [row["relative_path"] for row in rows if not row.get("size_bytes")]
    if not empties:
        return None, {}

    count = len(empties)
    if count > EMPTY_FILE_LIMIT or count >= len(rows) * EMPTY_FILE_MAX_SHARE:
        note = (
            f"{_files(count)} found, more than the scan will move on its own (at most "
            f"{EMPTY_FILE_LIMIT}, and under {EMPTY_FILE_MAX_SHARE:.0%} of the library). "
            "Nothing was moved: check the mount, then clear them out yourself."
        )
        reason = "Left in place: too many empty files at once to rule out a mount problem"
        return note, {rel: reason for rel in empties}

    cutoff = time.time() - EMPTY_FILE_MIN_AGE_HOURS * 3600
    outcomes: dict[str, str] = {}
    for rel in empties:
        path = root / rel
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            outcomes[rel] = "Already gone"
            continue
        except OSError as exc:
            outcomes[rel] = f"Left in place: it could not be checked ({exc.strerror or exc})"
            continue
        if not stat.S_ISREG(st.st_mode):
            outcomes[rel] = "Left in place: not a regular file"
        elif st.st_size:
            outcomes[rel] = "Left in place: it is not empty any more"
        elif st.st_mtime > cutoff:
            outcomes[rel] = (
                f"Left in place: changed in the last {EMPTY_FILE_MIN_AGE_HOURS} hours, "
                "so it may still be arriving"
            )
        elif move_to_trash(path, user_id):
            outcomes[rel] = "Moved to the bin"
        else:
            outcomes[rel] = "Left in place: it could not be moved to the bin"

    moved = sum(1 for outcome in outcomes.values() if outcome == "Moved to the bin")
    left = sum(1 for outcome in outcomes.values() if outcome.startswith("Left in place"))
    parts = []
    if moved:
        parts.append(f"{_files(moved)} moved to the bin")
    if left:
        parts.append(f"{_files(left)} left in place (see Empty file below)")
    return (". ".join(parts) + "." if parts else None), outcomes


def run_health_scan(user_id: str | None, run_id: str) -> dict:
    """One full health scan for one user, under a run claimed beforehand."""
    root = music_root(user_id)
    try:
        rows = _fresh_index_rows(root)
        prefixes = _own_folders_inside(user_id, root)
        if prefixes:
            rows = [row for row in rows if not row["relative_path"].startswith(tuple(prefixes))]

        ranked = None
        try:
            ranked = upgrades.scan_user_library(user_id)
        except Exception as exc:
            # The report is still worth having without the candidates.
            print(f"Library health: the upgrade ranking failed for {user_id or 'the default user'}: {exc}")

        empty_note, outcomes = tidy_empty_files(user_id, root, rows)
        audio_provenance.publish_report(
            user_id,
            run_id,
            rows,
            outcomes=outcomes,
            excluded_paths=sum(1 for prefix in prefixes if (root / prefix).is_dir()),
            empty_note=empty_note,
            checks=lossless_check.current(root),
        )
        # Anything new since the last pass, checked in the background. No-op
        # when the check is off, already going, or has nothing left to do.
        lossless_check.start_pass(root)
        below = f", {ranked['below_target']} below upgrade target" if ranked and ranked.get("eligible") else ""
        print(
            f"Library health: {user_id or 'default user'}: {len(rows)} files{below}"
            f"{'. ' + empty_note if empty_note else ''}"
        )
    except Exception as exc:
        audio_provenance.fail_scan(user_id, run_id, str(root), str(exc))
        print(f"Library health: {user_id or 'default user'}: scan failed: {exc}")
    finally:
        audio_provenance.release_scan(user_id)
    return audio_provenance.get_audit_status(user_id)


def start_health_scan(user_id: str | None) -> dict:
    """Start a scan in the background, unless this user already has one going."""
    run_id = audio_provenance.claim_scan(user_id, str(music_root(user_id)))
    if run_id is None:
        return {
            "status": "already_running",
            "scan": audio_provenance.get_audit_status(user_id).get("running"),
        }
    spawn_daemon_thread(run_health_scan, user_id, run_id)
    return {"status": "started", "scan": {"id": run_id, "status": "running"}}


# =============================================================================
# Scheduling
# =============================================================================

def _eligible_user_ids() -> list[str | None]:
    """Non-peon users to scan, or None alone for single-user mode."""
    try:
        with db_conn() as conn:
            ids = [row[0] for row in conn.execute("SELECT id FROM users WHERE role != 'peon'").fetchall()]
    except Exception:
        ids = []
    return ids if ids else [None]


def _scanned_within(user_id: str | None, hours: int) -> bool:
    """Whether this user has a completed scan younger than `hours`.

    Asked every hour rather than sleeping a whole interval, so a restart does
    not cost everybody a fresh scan, and a scan that failed is tried again
    within the hour rather than tomorrow.
    """
    with db_conn() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM audio_audit_runs
            WHERE user_id=? AND status='completed' AND completed_at > datetime('now', ?)
            LIMIT 1
            """,
            (user_id or "", f"-{hours} hours"),
        ).fetchone()
    return row is not None


def run_due_health_scans() -> int:
    """Scan every eligible user whose last scan is older than the interval."""
    interval = get_setting_int("upgrade_scan_interval_hours", UPGRADE_SCAN_INTERVAL_HOURS)
    if interval <= 0:
        interval = UPGRADE_SCAN_INTERVAL_HOURS
    ran = 0
    for user_id in _eligible_user_ids():
        if _scanned_within(user_id, interval):
            continue
        run_id = audio_provenance.claim_scan(user_id, str(music_root(user_id)))
        if run_id is None:
            continue  # They pressed the button first; theirs will do.
        run_health_scan(user_id, run_id)
        ran += 1
    start_lossless_checks()
    return ran


def start_lossless_checks() -> None:
    """Start the lossless check on every library that has FLACs waiting for one.

    It is switched on in Settings rather than by a scan, and a restart stops a
    pass part-way, so the settings save and the hourly look both call this.
    Does nothing when the check is off or has nothing left to do.
    """
    for root in {str(music_root(user_id)) for user_id in _eligible_user_ids()}:
        lossless_check.start_pass(root)


def library_roots() -> list[str]:
    """Every distinct library root, as the index keys them."""
    return sorted({str(music_root(user_id)) for user_id in _eligible_user_ids()})


def start_sound_analysis() -> None:
    """Start the sound analysis pass over every library with unanalysed tracks.

    Called from the settings save when it is switched on; the scheduler in
    library/sound_analysis.py makes the same call on its own timer.
    """
    sound_analysis.start_pass(library_roots())


def health_scan_scheduler():
    print(f"Library health scheduler started (each library every {UPGRADE_SCAN_INTERVAL_HOURS}h by default)")
    time.sleep(SCHEDULER_START_DELAY_SECONDS)
    while _scheduler_running:
        # A library that is not there has no health to report; wait for it.
        if library_problem():
            time.sleep(LIBRARY_MOUNT_RECHECK_SECONDS)
            continue
        try:
            run_due_health_scans()
        except Exception as exc:
            print(f"Library health scheduler error: {exc}")
        slept = 0
        while slept < SCHEDULER_CHECK_SECONDS and _scheduler_running:
            time.sleep(60)
            slept += 60


def start_health_scheduler():
    """Start the scheduler once. Safe to call more than once."""
    global _scheduler_running
    with _scheduler_lock:
        if _scheduler_running:
            return
        _scheduler_running = True
    spawn_daemon_thread(health_scan_scheduler)
