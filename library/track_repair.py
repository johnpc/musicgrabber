"""One explicitly selected candidate, staged away from the playing library."""

import shutil
import subprocess
import tempfile
import threading
import time
import wave
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import sources
from core.constants import DB_PATH, LIBRARY_AUDIO_EXTENSIONS, SEARCH_SLOT_WAIT_INTERACTIVE
from core.db import db_conn
from core.utils import authoritative_audio_file, spawn_daemon_thread
from library import library_index, upgrades
from library.audio_probe import probe_file
from search.engine import SourceSearchBusy, search_all

CLIP_SECONDS = 20
_TTL = 30 * 60
_LIMIT = 32
_tasks = {}
_tasks_lock = threading.Lock()
_sweep_timer = None


class RepairError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class Repair:
    user: str | None
    root: Path
    original: Path
    track: dict
    signature: tuple
    candidates: list[dict] = field(default_factory=list)
    status: str = "choices"
    error: str = ""
    touched: float = field(default_factory=time.monotonic)
    lock: threading.Lock = field(default_factory=threading.Lock)
    directory: Path | None = None
    staged: Path | None = None
    job: str | None = None
    original_hash: str | None = None
    staged_hash: str | None = None
    result: dict | None = None
    duration: float | None = None


def _signature(path):
    # Not st_ctime: on an SMB share the server moves it when the file is merely
    # read, so hashing the original "changed" it and every first repair failed.
    # A swapped or edited file still shows in the inode, size or mtime, and the
    # content hash is checked again before anything is replaced.
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _cleanup(task, replacement=None):
    if task.job:
        try:
            with db_conn() as conn:
                if replacement:
                    conn.execute("UPDATE jobs SET final_path=?, override_dir=NULL WHERE id=?", (replacement, task.job))
                else:
                    conn.execute("DELETE FROM jobs WHERE id=?", (task.job,))
                conn.commit()
        except Exception as error:
            print(f"Track repair job cleanup failed: {type(error).__name__}")
        task.job = None
    if task.directory:
        shutil.rmtree(task.directory, ignore_errors=True)
        task.directory = None


def _current(task):
    original = authoritative_audio_file(str(task.original), user_id=task.user, extensions=LIBRARY_AUDIO_EXTENSIONS)
    if original is None:
        raise RepairError(409, "The original has moved or been removed. Open Fix this track again.")
    try:
        same = _signature(original) == task.signature
    except OSError:
        same = False
    if not same:
        raise RepairError(409, "The original changed. Open Fix this track again.")
    return original


def _sweep():
    global _sweep_timer
    expired = []
    with _tasks_lock:
        _sweep_timer = None
        for key, task in list(_tasks.items()):
            if task.status != "staging" and time.monotonic() - task.touched > _TTL and task.lock.acquire(False):
                expired.append(_tasks.pop(key))
        _schedule_sweep()
    for task in expired:
        try:
            _cleanup(task)
        finally:
            task.lock.release()


def _schedule_sweep():
    global _sweep_timer
    if _tasks and _sweep_timer is None:
        _sweep_timer = threading.Timer(60, _sweep)
        _sweep_timer.daemon = True
        _sweep_timer.start()


def search(user, root, original, query):
    rel = original.relative_to(root).as_posix()
    track = library_index.tracks_by_path(root, [rel]).get(rel)
    if not track:
        raise RepairError(404, "This track is no longer in the library index.")
    query = (query or " - ".join(filter(None, (track.get("artist"), track.get("title")))) or original.stem).strip()
    try:
        task = Repair(user, root, original, track, _signature(original))
    except OSError as error:
        raise RepairError(409, "The original is no longer available.") from error
    allowed = [key for key, source in sources.SOURCES.items() if source.enabled(user_id=user)]
    try:
        results, _ = search_all(query, 12, sources=allowed, include_slow=True,
                                slot_wait=SEARCH_SLOT_WAIT_INTERACTIVE, timeout_secs=22,
                                expected_duration_secs=track.get("duration") or None)
    except SourceSearchBusy as error:
        raise RepairError(503, "Search is busy. Try again in a moment.") from error
    task.candidates = [result for result in results if not result.get("is_playlist") and result.get("source") in allowed][:12]
    key = uuid4().hex
    with _tasks_lock:
        if len(_tasks) >= _LIMIT:
            raise RepairError(503, "Too many track repairs are open. Close one and try again.")
        _tasks[key] = task
        _schedule_sweep()
    return {"id": key, "track": track, "query": query, "candidates": [
        {"index": index, **{field: result.get(field) for field in ("title", "artist", "duration", "source", "quality", "album")}}
        for index, result in enumerate(task.candidates)
    ]}


def get(user, root, key):
    with _tasks_lock:
        item = _tasks.get(key)
        if not item or item.user != user or item.root != root:
            raise RepairError(404, "Track repair not found. Open Fix this track again.")
        if item.status != "staging" and time.monotonic() - item.touched > _TTL:
            raise RepairError(410, "The prepared copy expired. Open Fix this track again.")
        item.touched = time.monotonic()
        return item


def stage(task, index):
    with task.lock:
        if task.status == "staging":
            return {"status": "staging"}
        if task.status not in ("choices", "ready", "failed"):
            raise RepairError(409, "This track repair is closed.")
        if not 0 <= index < len(task.candidates):
            raise RepairError(400, "Choose a candidate from this search.")
        candidate = task.candidates[index]
        source = sources.get(candidate.get("source"))
        if not source or not source.enabled(user_id=task.user):
            raise RepairError(409, "This source is no longer enabled.")
        _current(task)
        _cleanup(task)
        task.status = "staging"
        task.error = ""
        spawn_daemon_thread(_stage, task, candidate)
    return {"status": "staging"}


def _stage(task, candidate):
    try:
        original = _current(task)
        task.original_hash = upgrades.content_sha256(original)
        directory = Path(tempfile.mkdtemp(prefix=".repair-audition-", dir=DB_PATH.parent))
        task.directory = directory
        row = {"id": "repair-audition", "path": str(original),
               "artist": candidate.get("artist") or task.track["artist"],
               "title": candidate.get("title") or task.track["title"],
               **{f"found_{key}": candidate.get(key) for key in
                  ("source", "source_url", "video_id", "slskd_username", "slskd_filename", "slskd_size")}}
        staged, task.job = upgrades._download_candidate_to_staging(task.user, row, directory)
        if staged is None or staged.is_symlink() or not staged.resolve().is_relative_to(directory.resolve()):
            raise RepairError(422, "The source did not provide a playable copy. Choose another version.")
        info = probe_file(staged)
        if not info or not info.get("duration"):
            raise RepairError(422, "The staged copy could not be read. Choose another version.")
        _current(task)
        task.staged_hash = upgrades.content_sha256(staged)
        with task.lock:
            if task.status == "discarded":
                _cleanup(task)
            else:
                task.staged = staged
                task.duration = min(task.track.get("duration") or info["duration"], info["duration"])
                task.touched = time.monotonic()
                task.status = "ready"
    except Exception as error:
        with task.lock:
            _cleanup(task)
            if task.status != "discarded":
                task.status = "failed"
                task.error = str(error) if isinstance(error, RepairError) else "Could not prepare this copy. Choose another version."
                task.touched = time.monotonic()


def state(task):
    with task.lock:
        result = {"status": task.status, "error": task.error}
        if task.status == "ready":
            original = _current(task)
            result.update(duration=task.duration, clip_seconds=CLIP_SECONDS,
                          playlists=upgrades.playlists_referencing_track(task.user, original))
        return result


def clip(task, side, at):
    with task.lock:
        if task.status != "ready" or not task.staged:
            raise RepairError(409, "Prepare a candidate before comparing copies.")
        original = _current(task)
        path = original if side == "original" else task.staged
        if at >= task.duration:
            raise RepairError(400, "Choose a time that both copies contain.")
        try:
            result = subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe",
                 "-ss", str(at), "-i", str(path), "-t", str(CLIP_SECONDS),
                 "-map", "0:a:0", "-vn", "-ac", "2", "-ar", "44100", "-f", "s16le", "pipe:1"],
                capture_output=True, check=True, timeout=25,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RepairError(422, "Could not read that clip.") from error
        if not result.stdout:
            raise RepairError(422, "This section has no audio to compare.")
        buffer = BytesIO()
        with wave.open(buffer, "wb") as audio:
            audio.setparams((2, 2, 44100, 0, "NONE", "not compressed"))
            audio.writeframes(result.stdout)
        return buffer.getvalue()


def apply(task):
    with task.lock:
        if task.status == "applied":
            return task.result
        if task.status != "ready" or not task.staged:
            raise RepairError(409, "Prepare a candidate before replacing the track.")
        original = _current(task)
        original_info = probe_file(original)
        try:
            staged_valid = (task.directory is not None and not task.staged.is_symlink()
                            and task.staged.resolve().is_relative_to(task.directory.resolve())
                            and upgrades.content_sha256(task.staged) == task.staged_hash)
        except OSError:
            staged_valid = False
        if not original_info or not staged_valid:
            raise RepairError(409, "One of the copies changed. Prepare the comparison again.")
        result = upgrades.swap_staged_audio(task.user, original, task.staged, task.original_hash,
                                           original_info, task.track["artist"], task.track["title"],
                                           keep_recording_ids=False)
        if result["status"] != "upgraded":
            raise RepairError(409, result["reason"])
        task.result = {"path": Path(result["path"]).relative_to(task.root).as_posix()}
        if not result["playlists_updated"]:
            task.result["warning"] = "The track was replaced, but some playlists could not be updated."
        task.status = "applied"
        _cleanup(task, result["path"])
        return task.result


def discard(task):
    with task.lock:
        if task.status != "staging":
            _cleanup(task)
        task.status = "discarded"
    with _tasks_lock:
        key = next((key for key, item in _tasks.items() if item is task), None)
        if key:
            del _tasks[key]
