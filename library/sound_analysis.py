"""
MusicGrabber - Sound analysis: teaching the library to listen

"Songs like this one" needs to know what each song sounds like. This is the
slow, polite half of that: a background pass that feeds every track in the
library to the sound engine (library/sound_engine/engine.py, which lives in its
own Python environment so its numpy never meets ours) and keeps what it hears
in the library index database, in two side tables:

- track_sound, one row per library file;
- preview_sound, the same measurements for Apple Music's 30 second previews.

They are side tables, like lossless_checks, because an index rebuild drops only
library_files and library_roots. Hours of analysis on a Pi should not be lost
to a column change. Nothing is ever written into the user's files.

The shape follows library/lossless_check.py: the table is created on first use,
the pending list is just "files with no analysis that still fits them", the
setting is asked again before every track so switching it off stops within one
track, and a restart simply starts again where the data says it left off.

What it adds:

- One long-lived engine process per pass (model loading is paid once), spoken
  to over stdin and stdout, one JSON line each way. The contract is in
  .agent-room/AM-ABUF-engine-contract.md and the engine's own docstring.
- Reuse. A retag changes a file's size and mtime without changing a note, so
  when the path matches and the duration is within half a second, the engine
  is asked to listen to one window again. If it hears what it heard before
  (cosine 0.99 or better) the old analysis is kept and restamped; otherwise
  the track is analysed afresh. A moved file is re-found by artist, title, and
  duration and given the same single-window test.
- Manners. Most-played tracks first, then the most recently indexed, then the
  rest. The pass waits while downloads, a Bulk Import, a lossless check, or a
  player transcode are going, and carries on by itself afterwards.
- Weights. The models are downloaded once, checked against pinned sha256
  sums, and without them the engine measures the basics only. The button
  still works on tags in that case; it is just less clever about it.

Models: Essentia (Discogs-EffNet and the mood heads) by the Music Technology
Group, Universitat Pompeu Fabra, licensed CC BY-NC-SA 4.0. Credited in Settings.
"""

from __future__ import annotations

import base64
import binascii
import collections
import hashlib
import json
import os
import queue
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from core import constants as _constants
from core.constants import DB_PATH
from core.db import db_conn
from core.settings import get_setting_bool
from core.utils import spawn_daemon_thread
from library import library_index, lossless_check, player_transcode
from library.library_mount import library_problem

# The engine agent adds these to core/constants.py. Read with fallbacks so this
# module stands on its own until both halves are merged; the values are the
# ones the contract names.
SOUND_ANALYSER_PYTHON = getattr(_constants, "SOUND_ANALYSER_PYTHON", "/opt/sound-analyser/bin/python")
SOUND_ENGINE = getattr(_constants, "SOUND_ENGINE", "/opt/musicgrabber/library/sound_engine/engine.py")
SOUND_ENGINE_VERSION = str(getattr(_constants, "SOUND_ENGINE_VERSION", "1"))
SOUND_MODELS_DIR = Path(getattr(_constants, "SOUND_MODELS_DIR", DB_PATH.parent / "models" / "sound"))

MANIFEST_PATH = Path(__file__).resolve().parent / "sound_engine" / "models.json"

# A re-heard window this close to the stored one is the same recording.
REUSE_COSINE = 0.99
# Same path, same song: a retag never moves the end of a track by more than this.
REUSE_DURATION_SLACK = 0.5
WINDOWS = 8
EMBEDDING_VALUES = 1280
EMBEDDING_BYTES = EMBEDDING_VALUES * 2  # float16

BATCH = 50
READY_TIMEOUT_SECONDS = 120
TRACK_TIMEOUT_SECONDS = 240
PROBE_TIMEOUT_SECONDS = 60
# An engine that dies this many tracks running is broken, not unlucky.
MAX_CONSECUTIVE_CRASHES = 5
# Waiting for downloads and friends. Short enough to resume promptly, long
# enough that a paused pass costs nothing.
PAUSE_POLL_SECONDS = 15
# A pass that has been paused this long lets go of the engine's memory.
ENGINE_IDLE_CLOSE_SECONDS = 300
# A transcode's partial file younger than this means one is under way.
TRANSCODE_RECENT_SECONDS = 120
MODEL_RETRY_SECONDS = 3600
PREVIEW_KEEP_DAYS = 90
# Orphan pruning refuses to take more than this share of a big table in one go:
# a library that has momentarily vanished (an unmounted share) is not a library
# of songs that no longer exist.
PRUNE_MAX_SHARE = 0.5
PRUNE_SHARE_FLOOR = 200

# Until someone switches on the whole library, only this many tracks are listened
# to: the most played, then the newest. Enough to try "Songs like this one" on and
# to tune it against, without spending a Pi's week on settings that may change.
PILOT_TRACKS = 400

SCHEDULER_START_DELAY_SECONDS = 90
SCHEDULER_CHECK_SECONDS = 900

_SOUND_COLUMNS = """
    size_bytes       INTEGER NOT NULL,
    mtime_ns         INTEGER NOT NULL,
    duration         REAL,
    artist_key       TEXT,
    title_key        TEXT,
    analyser_version TEXT NOT NULL,
    analysed_at      TEXT NOT NULL,
    status           TEXT NOT NULL,
    error            TEXT,
    tempo            REAL,
    tempo_conf       REAL,
    loudness         REAL,
    dynamics         REAL,
    brightness       REAL,
    onset_rate       REAL,
    intensity        REAL,
    mood             REAL,
    heads_json       TEXT,
    windows_json     TEXT,
    embedding        BLOB,
    embedding_128    BLOB,
    probe_start      REAL,
    probe_embedding  BLOB
"""
_TABLES = (
    f"""CREATE TABLE IF NOT EXISTS track_sound (
        root_path     TEXT NOT NULL,
        relative_path TEXT NOT NULL,
        {_SOUND_COLUMNS},
        PRIMARY KEY (root_path, relative_path)
    )""",
    "CREATE INDEX IF NOT EXISTS track_sound_identity ON track_sound (root_path, artist_key, title_key)",
    f"""CREATE TABLE IF NOT EXISTS preview_sound (
        deezer_track_id TEXT PRIMARY KEY,
        {_SOUND_COLUMNS}
    )""",
)
# The measurement columns, shared by both tables and by `record`.
_MEASURES = (
    "tempo", "tempo_conf", "loudness", "dynamics", "brightness", "onset_rate",
)

# An analysis counts while the file is the one that was analysed (same path,
# size, and mtime), by the engine version now installed, and not a basic
# measurement when full ones are on offer. Parameters: version, full (1 or 0).
_VALID = (
    "c.root_path = f.root_path AND c.relative_path = f.relative_path "
    "AND c.size_bytes = f.size_bytes AND c.mtime_ns = f.mtime_ns "
    "AND c.analyser_version = ? AND (c.status != 'basic' OR ? = 0)"
)
_ELIGIBLE = "f.size_bytes > 0 AND f.mtime_ns >= 0"

_table_ready_for: str | None = None
_table_lock = threading.Lock()
_pass_lock = threading.Lock()
_pass: dict | None = None
_scheduler_running = False

_models_lock = threading.Lock()
_models: dict = {"state": "unknown", "error": None, "last_attempt": 0.0}
_verified: dict[str, tuple[int, int]] = {}


class EngineUnavailable(RuntimeError):
    """The engine could not be started at all, so there is no point asking again."""


class EngineError(RuntimeError):
    """The engine died or stalled on one request; the next track may be fine."""


# =============================================================================
# Switches and signals
# =============================================================================

def available() -> bool:
    return Path(SOUND_ANALYSER_PYTHON).is_file() and Path(SOUND_ENGINE).is_file()


def enabled() -> bool:
    return get_setting_bool("sound_analysis_enabled", True)


def whole_library() -> bool:
    """False means the pilot: only the PILOT_TRACKS most worth doing."""
    return get_setting_bool("sound_analysis_whole_library", False)


def _downloads_active() -> bool:
    with db_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM jobs WHERE status IN ('queued', 'downloading') LIMIT 1"
        ).fetchone() is not None


def _bulk_import_active() -> bool:
    with db_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM bulk_imports WHERE status IN ('pending', 'processing', 'cancelling') LIMIT 1"
        ).fetchone() is not None


def _transcode_active() -> bool:
    """A player transcode writes `<name>.part` and renames it when done, so a
    fresh one is the cheapest sign that ffmpeg is busy on somebody's behalf."""
    try:
        cutoff = time.time() - TRANSCODE_RECENT_SECONDS
        return any(p.stat().st_mtime >= cutoff for p in player_transcode.cache_dir().glob("*.part"))
    except OSError:
        return False


def busy_reason() -> str | None:
    """Why the machine has better things to do than listen to music, or None.

    Every signal is cheap (a dict, one indexed look, one LIMIT 1 query, a glob),
    and any that cannot be read counts as "not busy" rather than stalling the
    pass on a locked database.
    """
    if lossless_check._passes:
        return "a lossless check is running"
    for reason, check in (
        ("downloads are running", _downloads_active),
        ("a Bulk Import is running", _bulk_import_active),
        ("a player transcode is running", _transcode_active),
    ):
        try:
            if check():
                return reason
        except Exception:
            continue
    return None


# =============================================================================
# Storage
# =============================================================================

def _ensure_tables() -> bool:
    """Create the side tables in the index database, once per database."""
    global _table_ready_for
    database = str(library_index.LIBRARY_INDEX_DB_PATH)
    if _table_ready_for == database:
        return True
    with _table_lock:
        if _table_ready_for == database:
            return True
        if not library_index.init_index():
            return False
        with library_index.index_conn() as conn:
            for statement in _TABLES:
                conn.execute(statement)
            conn.commit()
        _table_ready_for = database
        return True


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _decode_vector(text) -> bytes | None:
    """A base64 float16 embedding as the bytes we store, or None if it is not one."""
    if not isinstance(text, str):
        return None
    try:
        raw = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error):
        return None
    return raw if len(raw) == EMBEDDING_BYTES else None


def cosine(a: bytes, b: bytes) -> float:
    """Cosine similarity of two float16 blobs. Pure Python: 1,280 numbers is nothing."""
    if len(a) != len(b) or not a:
        return 0.0
    n = len(a) // 2
    xs = struct.unpack(f"<{n}e", a)
    ys = struct.unpack(f"<{n}e", b)
    dot = sum(x * y for x, y in zip(xs, ys))
    na = sum(x * x for x in xs) ** 0.5
    nb = sum(y * y for y in ys) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def _stored_values(item: dict, response: dict) -> dict:
    """One engine analyse response as the columns of a row. Raises ValueError if it is unusable."""
    status = response.get("status")
    duration = item.get("duration") if item.get("duration") is not None else response.get("duration")
    values = {
        "size_bytes": item["size"], "mtime_ns": item["mtime_ns"], "duration": duration,
        "artist_key": item.get("artist_key"), "title_key": item.get("title_key"),
        "analyser_version": SOUND_ENGINE_VERSION, "analysed_at": _now(),
        "status": status, "error": None,
    }
    if status == "failed":
        values["error"] = str(response.get("error") or "The engine could not analyse this file")[:300]
        return values
    if status not in ("ok", "basic"):
        raise ValueError(f"unknown status {status!r}")
    basics = response.get("basics") or {}
    for key in _MEASURES:
        values[key] = basics.get(key)
    if status == "basic":
        return values
    embedding = _decode_vector(response.get("embedding"))
    probe = _decode_vector(response.get("probe_embedding"))
    if embedding is None or probe is None or response.get("probe_start") is None:
        raise ValueError("the engine's embeddings were not 1,280 float16 values")
    values.update(
        intensity=response.get("intensity"), mood=response.get("mood"),
        heads_json=json.dumps(response.get("heads") or {}, separators=(",", ":")),
        windows_json=json.dumps(response.get("windows") or [], separators=(",", ":")),
        embedding=embedding, probe_start=float(response["probe_start"]), probe_embedding=probe,
    )
    return values


def _write_row(table: str, key: dict, values: dict) -> None:
    columns = {**key, **values}
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    with library_index.index_conn() as conn:
        conn.execute(f"INSERT OR REPLACE INTO {table} ({names}) VALUES ({marks})", tuple(columns.values()))
        conn.commit()


def record(item: dict, response: dict) -> str:
    """Store one analysis against the file it was made from. Returns the status stored.

    A response we cannot make sense of is stored as a failure rather than
    raised, so a bad track costs one row and not the pass.
    """
    try:
        values = _stored_values(item, response)
    except ValueError as exc:
        values = _stored_values(item, {"status": "failed", "error": str(exc)})
    _write_row("track_sound", {"root_path": item["root"], "relative_path": item["rel"]}, values)
    return values["status"]


def record_failure(item: dict, error: str) -> None:
    record(item, {"status": "failed", "error": error})


def record_preview(track_key: str, response: dict, duration: float | None = None) -> str:
    """Store the analysis of a preview. Kept for PREVIEW_KEEP_DAYS."""
    if not _ensure_tables():
        return "failed"
    item = {"size": 0, "mtime_ns": 0, "duration": duration}
    try:
        values = _stored_values(item, response)
    except ValueError as exc:
        values = _stored_values(item, {"status": "failed", "error": str(exc)})
    _write_row("preview_sound", {"deezer_track_id": str(track_key)}, values)
    return values["status"]


def _prune_orphans(roots: list[str]) -> int:
    """Forget analyses of files that are no longer in the library, and stale previews.

    Run only after a pass that found nothing left to do, so a moved file has
    already been re-found and its row carried across. Only for a root whose
    last scan completed, and never more than PRUNE_MAX_SHARE of a big table at
    once: an index that is half empty is more likely mid-rebuild or a share
    that went away than a library that really lost half its songs.
    """
    removed = 0
    with library_index.index_conn() as conn:
        for root in roots:
            scanned = conn.execute(
                "SELECT file_count FROM library_roots WHERE root_path = ? "
                "AND last_complete_scan_at IS NOT NULL AND last_error IS NULL", (root,),
            ).fetchone()
            if not scanned or not scanned[0]:
                continue
            total = conn.execute("SELECT COUNT(*) FROM track_sound WHERE root_path = ?", (root,)).fetchone()[0]
            orphans = conn.execute(
                """SELECT COUNT(*) FROM track_sound c WHERE c.root_path = ? AND NOT EXISTS (
                       SELECT 1 FROM library_files f
                       WHERE f.root_path = c.root_path AND f.relative_path = c.relative_path)""",
                (root,),
            ).fetchone()[0]
            if orphans and orphans > PRUNE_SHARE_FLOOR and orphans > total * PRUNE_MAX_SHARE:
                print(f"Sound analysis: not pruning {orphans} of {total} rows under {root}; the index looks incomplete")
                continue
            removed += conn.execute(
                """DELETE FROM track_sound WHERE root_path = ? AND NOT EXISTS (
                       SELECT 1 FROM library_files f
                       WHERE f.root_path = track_sound.root_path
                         AND f.relative_path = track_sound.relative_path)""",
                (root,),
            ).rowcount
        cutoff = (datetime.now(timezone.utc) - timedelta(days=PREVIEW_KEEP_DAYS)).isoformat(timespec="seconds")
        conn.execute("DELETE FROM preview_sound WHERE analysed_at < ?", (cutoff,))
        conn.commit()
    return removed


# =============================================================================
# What to analyse next
# =============================================================================

def _play_counts() -> dict[str, int]:
    """Local plays per relative path, all accounts. Empty if the history cannot be read."""
    try:
        with db_conn() as conn:
            return dict(conn.execute("SELECT relative_path, COUNT(*) FROM plays GROUP BY relative_path").fetchall())
    except Exception:
        return {}


def _ordered(rows, plays: dict[str, int]) -> list:
    """Most-played (local plays), then most recently indexed, then the rest by path."""
    rows = sorted(rows, key=lambda row: row[1])
    rows.sort(key=lambda row: row[7] or "", reverse=True)
    rows.sort(key=lambda row: -plays.get(row[1], 0))
    return rows


def pending(roots: list[str], limit: int = BATCH, full: bool = True, exclude: set | None = None) -> list[dict]:
    """Library files with no analysis that still fits them, most worth doing first.

    Most-played (local plays), then most recently indexed, then the rest by
    path. During the pilot only the first PILOT_TRACKS of that order count,
    analysed or not, so finishing them does not simply move the line along.
    `exclude` holds (root, rel, size, mtime) tuples this pass has already
    tried, so a file that cannot be analysed is not asked for again forever.
    """
    if not roots or not _ensure_tables():
        return []
    marks = ",".join("?" for _ in roots)
    try:
        with library_index.index_conn() as conn:
            rows = conn.execute(
                f"""SELECT f.root_path, f.relative_path, f.size_bytes, f.mtime_ns, f.duration,
                           f.artist_key, f.title_key, f.indexed_at, c.relative_path IS NULL
                    FROM library_files f LEFT JOIN track_sound c ON {_VALID}
                    WHERE f.root_path IN ({marks}) AND {_ELIGIBLE}""",
                (SOUND_ENGINE_VERSION, 1 if full else 0, *roots),
            ).fetchall()
    except sqlite3.Error as exc:
        print(f"Sound analysis: could not list unanalysed files: {exc}")
        return []
    plays = _play_counts()
    rows = _ordered(rows, plays)
    if not whole_library():
        rows = rows[:PILOT_TRACKS]
    rows = [row for row in rows if row[8]]
    if exclude:
        rows = [row for row in rows if (row[0], row[1], row[2], row[3]) not in exclude]
    return [
        {"root": r[0], "rel": r[1], "size": r[2], "mtime_ns": r[3], "duration": r[4],
         "artist_key": r[5], "title_key": r[6], "plays": plays.get(r[1], 0)}
        for r in rows[:limit]
    ]


def _usable_row(row, duration: float | None) -> bool:
    """A stored analysis worth testing against a new revision of the file."""
    _, stored_duration, probe_start, probe, status, version = row
    return (
        status == "ok" and version == SOUND_ENGINE_VERSION and probe is not None
        and probe_start is not None and duration is not None and stored_duration is not None
        and abs(stored_duration - duration) <= REUSE_DURATION_SLACK
    )


def reuse_candidate(item: dict) -> dict | None:
    """The stored analysis that might still describe this file, if there is one.

    Same path first (a retag, or a replacement of the same length). Failing
    that, a moved file: the same artist and title keys and duration at a path
    the library no longer has. Either is only a candidate; the engine's probe
    decides.
    """
    columns = "relative_path, duration, probe_start, probe_embedding, status, analyser_version"
    with library_index.index_conn() as conn:
        same = conn.execute(
            f"SELECT {columns} FROM track_sound WHERE root_path = ? AND relative_path = ?",
            (item["root"], item["rel"]),
        ).fetchone()
        if same:
            return _candidate(same) if _usable_row(same, item.get("duration")) else None
        if not item.get("artist_key") or not item.get("title_key"):
            return None
        for row in conn.execute(
            f"""SELECT {columns} FROM track_sound c
                WHERE root_path = ? AND artist_key = ? AND title_key = ? AND relative_path != ?
                  AND NOT EXISTS (SELECT 1 FROM library_files f
                                  WHERE f.root_path = c.root_path AND f.relative_path = c.relative_path)""",
            (item["root"], item["artist_key"], item["title_key"], item["rel"]),
        ).fetchall():
            if _usable_row(row, item.get("duration")):
                return _candidate(row)
    return None


def _candidate(row) -> dict:
    return {"rel": row[0], "probe_start": row[2], "probe_embedding": row[3]}


def _keep_old_analysis(item: dict, candidate: dict) -> None:
    """Restamp a verified analysis with the file's new revision (and path, if it moved)."""
    with library_index.index_conn() as conn:
        conn.execute(
            """UPDATE track_sound SET relative_path = ?, size_bytes = ?, mtime_ns = ?, duration = ?,
                   artist_key = ?, title_key = ?
               WHERE root_path = ? AND relative_path = ?""",
            (item["rel"], item["size"], item["mtime_ns"], item.get("duration"),
             item.get("artist_key"), item.get("title_key"), item["root"], candidate["rel"]),
        )
        conn.commit()


def _has_good_analysis(item: dict) -> bool:
    with library_index.index_conn() as conn:
        return conn.execute(
            "SELECT 1 FROM track_sound WHERE root_path = ? AND relative_path = ? AND status = 'ok'",
            (item["root"], item["rel"]),
        ).fetchone() is not None


# =============================================================================
# The engine, as a subprocess
# =============================================================================

def _engine_command(basic: bool) -> list[str]:
    """nice, then ionice if the machine has it, around the engine."""
    prefix = ["nice", "-n", "19"]
    if shutil.which("ionice"):
        prefix += ["ionice", "-c3"]
    command = [*prefix, SOUND_ANALYSER_PYTHON, SOUND_ENGINE, "--models", str(SOUND_MODELS_DIR)]
    if basic:
        command.append("--basic")
    return command


class _Engine:
    """One engine process, kept for the whole pass.

    Its stdout is read by a thread into a queue, so "one response, within a
    timeout" is a plain queue.get(timeout=...) and a hung engine can be killed
    without blocking on a read that will never finish.
    """

    def __init__(self, basic: bool, ready_timeout: float = READY_TIMEOUT_SECONDS):
        self.mode = None
        self.reason = None
        self._lines: queue.Queue = queue.Queue()
        self._stderr: collections.deque = collections.deque(maxlen=20)
        try:
            self._proc = subprocess.Popen(
                _engine_command(basic), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, bufsize=1, cwd=tempfile.gettempdir(),
            )
        except OSError as exc:
            raise EngineUnavailable(str(exc)) from exc
        for target, stream in ((self._read_stdout, self._proc.stdout), (self._drain_stderr, self._proc.stderr)):
            threading.Thread(target=target, args=(stream,), daemon=True).start()
        try:
            ready = self._next_json(ready_timeout)
        except EngineError as exc:
            self.kill()
            raise EngineUnavailable(str(exc)) from exc
        if not ready.get("ready"):
            self.kill()
            raise EngineUnavailable(f"the engine did not say it was ready: {ready}")
        self.mode = ready.get("mode")
        self.reason = ready.get("reason")

    def _read_stdout(self, stream) -> None:
        try:
            for line in stream:
                self._lines.put(line)
        finally:
            self._lines.put(None)

    def _drain_stderr(self, stream) -> None:
        for line in stream:
            self._stderr.append(line.rstrip())

    def _tail(self) -> str:
        return " | ".join(list(self._stderr)[-2:])[:300] or f"exit {self._proc.poll()}"

    def _next_json(self, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                self.kill()
                raise EngineError(f"no answer within {timeout:.0f} seconds") from None
            if line is None:
                raise EngineError(f"the engine stopped: {self._tail()}")
            try:
                parsed = json.loads(line)
            except ValueError:
                continue  # The contract says stdout is JSON only; ignore anything else.
            if isinstance(parsed, dict):
                return parsed

    def request(self, payload: dict, timeout: float) -> dict:
        try:
            self._proc.stdin.write(json.dumps(payload) + "\n")
            self._proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise EngineError(f"the engine stopped: {self._tail()}") from exc
        while True:
            response = self._next_json(timeout)
            if response.get("id") == payload["id"]:
                return response

    def kill(self) -> None:
        try:
            self._proc.kill()
        except OSError:
            pass
        self._reap()

    def _reap(self) -> None:
        try:
            self._proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def close(self) -> None:
        """EOF on stdin is how the engine is told the queue is empty."""
        try:
            self._proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            self._proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self._proc.kill()
        self._reap()


# =============================================================================
# The weights
# =============================================================================

def _manifest() -> list[dict]:
    try:
        entries = json.loads(MANIFEST_PATH.read_text())
    except (OSError, ValueError):
        return []
    good = []
    for entry in entries if isinstance(entries, list) else []:
        # A file name only: the manifest is ours, but a path is not a name.
        if isinstance(entry, dict) and entry.get("file") and Path(entry["file"]).name == entry["file"] \
                and entry.get("url") and entry.get("sha256"):
            good.append(entry)
    return good


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _model_ok(entry: dict) -> bool:
    """Whether this weights file is present and is the one the manifest pins.

    The hash of a good file is remembered (by size and mtime) so it is read
    once per run rather than once per pass.
    """
    path = SOUND_MODELS_DIR / entry["file"]
    try:
        stat = path.stat()
    except OSError:
        return False
    if entry.get("bytes") and stat.st_size != entry["bytes"]:
        return False
    stamp = (stat.st_size, stat.st_mtime_ns)
    if _verified.get(str(path)) == stamp:
        return True
    try:
        good = _sha256(path) == entry["sha256"].lower()
    except OSError:
        return False
    if good:
        _verified[str(path)] = stamp
    return good


def _download_model(entry: dict) -> None:
    """Fetch one weights file: to a temporary name, hashed as it arrives, renamed only if right."""
    SOUND_MODELS_DIR.mkdir(parents=True, exist_ok=True)
    dest = SOUND_MODELS_DIR / entry["file"]
    partial = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    try:
        with httpx.stream("GET", entry["url"], follow_redirects=True,
                          timeout=httpx.Timeout(30.0, read=120.0)) as response:
            response.raise_for_status()
            with open(partial, "wb") as handle:
                for block in response.iter_bytes(1 << 20):
                    digest.update(block)
                    handle.write(block)
        if digest.hexdigest() != entry["sha256"].lower():
            raise ValueError(f"{entry['file']} did not match its checksum")
        os.replace(partial, dest)
    finally:
        try:
            partial.unlink()
        except OSError:
            pass


def models_ready() -> bool:
    manifest = _manifest()
    return bool(manifest) and all(_model_ok(entry) for entry in manifest)


def ensure_models() -> bool:
    """Download any missing weights. True if every model is in place and checked.

    After a failure it does not try again for MODEL_RETRY_SECONDS, so a
    machine with no route to the weights is not hammering a CDN every pass.
    """
    manifest = _manifest()
    with _models_lock:
        if not manifest:
            _models.update(state="none", error="No weights manifest in this build")
            return False
        missing = [entry for entry in manifest if not _model_ok(entry)]
        if not missing:
            _models.update(state="ready", error=None)
            return True
        if _models["error"] and time.monotonic() - _models["last_attempt"] < MODEL_RETRY_SECONDS:
            return False
        _models.update(state="downloading", error=None, last_attempt=time.monotonic())
    problem = None
    for entry in missing:
        if not enabled():
            problem = "Switched off while downloading"
            break
        try:
            _download_model(entry)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            problem = f"{entry['file']}: {exc}"[:300]
            break
    with _models_lock:
        if problem:
            _models.update(state="failed", error=problem, last_attempt=time.monotonic())
            print(f"Sound analysis: could not fetch the models ({problem}); measuring basics only for now")
            return False
        _models.update(state="ready", error=None)
    return True


def _retry_due() -> bool:
    with _models_lock:
        return not _models["error"] or time.monotonic() - _models["last_attempt"] >= MODEL_RETRY_SECONDS


# =============================================================================
# The pass
# =============================================================================

def _has_work(roots: list[str]) -> bool:
    full = models_ready()
    if pending(roots, 1, full):
        return True
    # Everything is done at basic quality: worth a pass only if weights could now be had.
    return bool(not full and _manifest() and _retry_due() and pending(roots, 1, True))


def start_pass(roots: list[str] | None = None) -> bool:
    """Analyse the library in the background. False if off, busy, unavailable, or done."""
    global _pass
    if not (enabled() and available()):
        return False
    roots = sorted({str(root) for root in roots or []})
    if not roots or not _has_work(roots):
        return False
    with _pass_lock:
        if _pass is not None:
            return False
        _pass = {"started": time.time(), "analysed": 0, "reused": 0, "failed": 0, "worked": 0.0,
                 "processed": 0, "mode": None, "paused": None, "restarts": 0}
    spawn_daemon_thread(_run_pass, roots)
    return True


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _wait_while_busy(state: dict, engine: "_Engine | None") -> "_Engine | None":
    """Hold still while something more important is going on. Returns the engine, or
    None if it was let go; the caller starts a fresh one when work resumes."""
    paused_since = None
    while enabled():
        reason = busy_reason()
        state["paused"] = reason
        if not reason:
            return engine
        paused_since = paused_since or time.monotonic()
        if engine is not None and time.monotonic() - paused_since >= ENGINE_IDLE_CLOSE_SECONDS:
            engine.close()
            engine = None
        _sleep(PAUSE_POLL_SECONDS)
    state["paused"] = None
    return engine


def _handle(engine: "_Engine", item: dict, full: bool, state: dict) -> None:
    """Analyse one file, or keep an earlier analysis that still holds."""
    path = Path(item["root"]) / item["rel"]
    if not path.is_file():
        return  # Gone since the index looked; the index drops it, and so do we.
    if not full and _has_good_analysis(item):
        return  # Never replace a full analysis with a basic one.
    candidate = reuse_candidate(item) if full else None
    if candidate:
        probe = engine.request(
            {"id": f"probe:{item['rel']}", "op": "probe", "path": str(path), "start": candidate["probe_start"]},
            PROBE_TIMEOUT_SECONDS,
        )
        heard = _decode_vector(probe.get("embedding")) if probe.get("status") == "ok" else None
        if heard is not None and cosine(heard, candidate["probe_embedding"]) >= REUSE_COSINE:
            _keep_old_analysis(item, candidate)
            state["reused"] += 1
            return
    response = engine.request(
        {"id": f"analyse:{item['rel']}", "op": "analyse", "path": str(path), "windows": WINDOWS},
        TRACK_TIMEOUT_SECONDS,
    )
    if record(item, response) == "failed":
        state["failed"] += 1
    else:
        state["analysed"] += 1


def _run_pass(roots: list[str]) -> None:
    global _pass
    state = _pass
    started = time.time()
    engine = None
    tried: set = set()
    crashes = 0
    clean = False
    try:
        full = ensure_models()
        state["mode"] = "full" if full else "basic"
        while enabled():
            batch = pending(roots, BATCH, full, tried)
            if not batch:
                clean = True
                break
            mode_changed = False
            for item in batch:
                engine = _wait_while_busy(state, engine)
                if not enabled():
                    break
                tried.add((item["root"], item["rel"], item["size"], item["mtime_ns"]))
                began = time.monotonic()
                try:
                    if engine is None:
                        engine = _Engine(basic=not full)
                        if full and engine.mode != "full":
                            # Weights present but the engine would not use them (it checks the sums too).
                            print(f"Sound analysis: engine fell back to basic ({engine.reason})")
                            full, mode_changed = False, True
                            state["mode"] = "basic"
                            with _models_lock:
                                _models.update(state="failed", error=str(engine.reason or "the engine rejected the models"),
                                               last_attempt=time.monotonic())
                            tried.discard((item["root"], item["rel"], item["size"], item["mtime_ns"]))
                            break
                    _handle(engine, item, full, state)
                    crashes = 0
                except EngineError as exc:
                    crashes += 1
                    state["restarts"] += 1
                    print(f"Sound analysis: engine failed on {item['rel']} ({exc})")
                    record_failure(item, str(exc))
                    state["failed"] += 1
                    engine.kill()
                    engine = None
                    if crashes >= MAX_CONSECUTIVE_CRASHES:
                        raise EngineUnavailable(f"the engine failed {crashes} tracks in a row") from exc
                state["processed"] += 1
                state["worked"] += time.monotonic() - began
            if mode_changed and engine is not None:
                engine.close()
                engine = None
    except EngineUnavailable as exc:
        print(f"Sound analysis: the engine could not run, stopping ({exc})")
    except Exception as exc:
        print(f"Sound analysis: pass failed: {exc}")
    finally:
        if engine is not None:
            engine.close()
        pruned = 0
        if clean:
            try:
                pruned = _prune_orphans(roots)
            except Exception as exc:
                print(f"Sound analysis: could not prune: {exc}")
        done = state["analysed"] + state["reused"] + state["failed"]
        with _pass_lock:
            _pass = None
    if done:
        print(
            f"Sound analysis: {state['analysed']} analysed, {state['reused']} kept, "
            f"{state['failed']} failed in {time.time() - started:.0f}s"
            f"{f', {pruned} orphans pruned' if pruned else ''}"
        )


# =============================================================================
# Previews (for Songs like this one's new tracks)
# =============================================================================

PREVIEW_DOWNLOAD_WORKERS = 4
PREVIEW_DOWNLOAD_TIMEOUT_SECONDS = 8.0
PREVIEW_MAX_BYTES = 6_000_000  # Apple's clips commonly run past 3 MB
# Previews come from Apple's CDN and nowhere else.
_PREVIEW_HOSTS = (".itunes.apple.com",)


def preview_rows(track_keys) -> dict[str, dict]:
    """Stored preview analyses by track key (the column still says Deezer), as dicts of the measurement columns.

    Only analyses by the engine now installed, and not a basic one when the
    full models are in place (it is worth hearing again). Empty if the table
    cannot be read.
    """
    ids = list(dict.fromkeys(str(i) for i in track_keys if i))
    if not ids or not _ensure_tables():
        return {}
    full = models_ready()
    marks = ",".join("?" for _ in ids)
    try:
        with library_index.index_conn() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"""SELECT deezer_track_id, status, tempo, tempo_conf, loudness, onset_rate,
                           intensity, mood, heads_json, embedding
                    FROM preview_sound WHERE analyser_version = ? AND status IN ('ok', 'basic')
                    AND deezer_track_id IN ({marks})""",
                (SOUND_ENGINE_VERSION, *ids),
            ).fetchall()
    except sqlite3.Error:
        return {}
    return {row["deezer_track_id"]: dict(row) for row in rows if not (full and row["status"] == "basic")}


def _preview_url_ok(url) -> bool:
    try:
        parsed = httpx.URL(url)
    except Exception:
        return False
    return parsed.scheme == "https" and any(parsed.host.endswith(host) for host in _PREVIEW_HOSTS)


def _download_preview(url: str, dest: Path, deadline: float) -> Path | None:
    """One preview clip to `dest`, or None. Never past the deadline, never huge."""
    timeout = min(PREVIEW_DOWNLOAD_TIMEOUT_SECONDS, deadline - time.monotonic())
    if timeout <= 0 or not _preview_url_ok(url):
        return None
    try:
        written = 0
        with httpx.stream("GET", url, follow_redirects=False, timeout=timeout) as response:
            if response.status_code != 200:
                return None
            with open(dest, "wb") as handle:
                for block in response.iter_bytes(1 << 16):
                    written += len(block)
                    if written > PREVIEW_MAX_BYTES or time.monotonic() > deadline:
                        return None
                    handle.write(block)
        return dest if written else None
    except (httpx.HTTPError, OSError):
        return None


def analyse_previews(previews: list[tuple[str, str]], budget_s: float) -> int:
    """Hear as many previews as `budget_s` seconds allow, in the order given.

    `previews` is [(track key, preview_url)]. Downloads them to a
    temporary folder (a few at once) while one engine process starts, then
    analyses them one by one and stores each with record_preview, so the next
    mix finds it cached. Stops the moment the budget runs out, kills the engine
    if it is mid-track, and never raises. Returns how many were stored.
    """
    deadline = time.monotonic() + max(0.0, budget_s)
    if not previews or budget_s <= 0:
        return 0
    try:
        if not (enabled() and available()) or not _ensure_tables():
            return 0
        full = models_ready()
    except Exception:
        return 0
    stored = 0
    engine = None
    pool = ThreadPoolExecutor(max_workers=PREVIEW_DOWNLOAD_WORKERS)
    with tempfile.TemporaryDirectory(prefix="mg-previews-", ignore_cleanup_errors=True) as tmp:
        try:
            futures = [
                (track_id, pool.submit(_download_preview, url, Path(tmp) / f"{i}.m4a", deadline))
                for i, (track_id, url) in enumerate(previews)
            ]
            engine = _Engine(basic=not full, ready_timeout=max(0.1, deadline - time.monotonic()))
            for track_id, future in futures:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    path = future.result(timeout=left)
                except Exception:
                    continue
                left = deadline - time.monotonic()
                if path is None or left <= 0:
                    continue
                response = engine.request(
                    {"id": f"preview:{track_id}", "op": "analyse", "path": str(path), "windows": WINDOWS}, left,
                )
                if record_preview(track_id, response) != "failed":
                    stored += 1
        except (EngineUnavailable, EngineError) as exc:
            print(f"Sound analysis: previews stopped ({exc})")
        except Exception as exc:
            print(f"Sound analysis: previews failed ({type(exc).__name__}: {exc})")
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            if engine is not None:
                engine.kill()
    return stored


def analyse_one(root: str, rel: str) -> str | None:
    """Analyse one library file now, outside the background pass, and say how it went.

    For the rating tool: a seed outside the pilot should be judged on its sound,
    not just its tags. Returns the stored status ("ok", "basic", "failed"),
    "already" if a valid analysis exists, or None if it cannot be done.
    """
    if not available() or not _ensure_tables():
        return None
    rows = library_index.indexed_files(root) or []
    row = next((r for r in rows if r.get("relative_path") == rel), None)
    if row is None:
        return None
    item = {"root": str(root), "rel": rel, "size": row.get("size_bytes"), "mtime_ns": row.get("mtime_ns"),
            "duration": row.get("duration"), "artist_key": row.get("artist_key"),
            "title_key": row.get("title_key"), "plays": 0}
    full = models_ready()
    with library_index.index_conn() as conn:
        valid = conn.execute(
            """SELECT 1 FROM track_sound WHERE root_path = ? AND relative_path = ? AND size_bytes = ?
                 AND mtime_ns = ? AND analyser_version = ? AND status IN ('ok', 'basic')
                 AND (status != 'basic' OR ? = 0)""",
            (str(root), rel, item["size"], item["mtime_ns"], SOUND_ENGINE_VERSION, 1 if full else 0),
        ).fetchone()
    if valid:
        return "already"
    state = {"analysed": 0, "reused": 0, "failed": 0}
    engine = None
    try:
        engine = _Engine(basic=not full)
        _handle(engine, item, full, state)
    except (EngineUnavailable, EngineError) as exc:
        print(f"Sound analysis: could not analyse {rel} ({exc})")
        return None
    finally:
        if engine is not None:
            engine.kill()
    with library_index.index_conn() as conn:
        found = conn.execute(
            "SELECT status FROM track_sound WHERE root_path = ? AND relative_path = ?", (str(root), rel),
        ).fetchone()
    return found[0] if found else None


# =============================================================================
# For Settings
# =============================================================================

def status(roots: list[str]) -> dict:
    """Everything Settings shows: on or off, how far through, in what mode."""
    roots = sorted({str(root) for root in roots})
    running = _pass
    info = {
        "enabled": enabled(), "available": available(), "running": running is not None,
        "paused": (running or {}).get("paused"), "mode": None,
        "models": {"state": "unknown", "have": 0, "total": 0, "error": None},
        "analysed": 0, "failed": 0, "total": 0, "seconds_remaining": None,
        "whole_library": whole_library(), "pilot_tracks": PILOT_TRACKS, "library_total": 0,
    }
    manifest = _manifest()
    ready = models_ready()
    with _models_lock:
        info["models"].update(
            state="ready" if ready else (_models["state"] if _models["state"] != "ready" else "missing"),
            error=_models["error"], total=len(manifest),
        )
    info["models"]["have"] = sum(1 for entry in manifest if _model_ok(entry))
    if info["available"]:
        info["mode"] = (running or {}).get("mode") or ("full" if ready else "basic")
    if not roots:
        return info
    full = info["mode"] != "basic"
    marks = ",".join("?" for _ in roots)
    try:
        if not _ensure_tables():
            return info
        with library_index.index_conn() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM library_files f WHERE f.root_path IN ({marks}) AND {_ELIGIBLE}", roots,
            ).fetchone()[0]
            counts = dict(conn.execute(
                f"""SELECT c.status, COUNT(*) FROM library_files f JOIN track_sound c ON {_VALID}
                    WHERE f.root_path IN ({marks}) AND {_ELIGIBLE} GROUP BY c.status""",
                (SOUND_ENGINE_VERSION, 1 if full else 0, *roots),
            ).fetchall())
    except sqlite3.Error:
        return info
    info["library_total"] = total
    if not info["whole_library"]:
        total = min(total, PILOT_TRACKS)
    info["total"] = total
    info["failed"] = counts.get("failed", 0)
    info["analysed"] = counts.get("ok", 0) + counts.get("basic", 0)
    left = max(0, total - info["analysed"] - info["failed"])
    if running and running["processed"] >= 3 and left:
        info["seconds_remaining"] = int(left * running["worked"] / running["processed"])
    return info


# =============================================================================
# The scheduler
# =============================================================================

def _scheduler(roots_provider) -> None:
    print("Sound analysis scheduler started")
    time.sleep(SCHEDULER_START_DELAY_SECONDS)
    while _scheduler_running:
        # A library that is not there has nothing to listen to; wait for it.
        if not library_problem():
            try:
                start_pass(roots_provider())
            except Exception as exc:
                print(f"Sound analysis scheduler error: {exc}")
        slept = 0
        while slept < SCHEDULER_CHECK_SECONDS and _scheduler_running:
            time.sleep(60)
            slept += 60


def start_scheduler(roots_provider) -> None:
    """Start the scheduler once. Safe to call more than once.

    New downloads need no hook: they are library files with no analysis, so the
    next look finds them. `roots_provider` returns the library roots to cover.
    """
    global _scheduler_running
    with _pass_lock:
        if _scheduler_running:
            return
        _scheduler_running = True
    spawn_daemon_thread(_scheduler, roots_provider)
