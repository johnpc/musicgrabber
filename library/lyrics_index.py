"""
MusicGrabber - Lyric search over sidecar files and embedded tags

Half-remembering a line of a song you own is a common way to lose an evening.
metadata/lyrics.py saves synced lyrics as a .lrc next to each track (the audio
file's path with the extension swapped), so this reads those into the library
index database alongside lyrics collected by the audio tag scan, and lets the
Tracks tab ask "which of mine goes like this?".

Two tables live beside the library index's own, created on first use the way
library/sound_analysis.py does it, and untouched by an index rebuild:

  track_lyrics  one row per track with lyrics: the source fingerprints and the
                plain lyric text (timestamps and [ar:] style tags stripped)
  lyrics_fts    an FTS5 index over that text, kept in step by triggers

Refreshing is gentle on purpose (a big library is 21,000 tracks and 15,000
.lrc files, and some people run this on a Raspberry Pi): stat each sibling .lrc,
read it only if its size or mtime moved, pause every few hundred files, and never
run two passes over one root at once. Searching never passes the user's words to
FTS5 as syntax; every token is quoted.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import threading
import time
import unicodedata
from pathlib import Path

from core.constants import (
    LYRICS_MAX_LRC_BYTES, LYRICS_REFRESH_BATCH, LYRICS_REFRESH_PAUSE_SECONDS, LYRICS_STARTUP_DELAY_SECONDS,
)
from core.utils import spawn_daemon_thread
from library import library_index
from library.library_mount import library_problem

REFRESH_BATCH = LYRICS_REFRESH_BATCH
REFRESH_PAUSE_SECONDS = LYRICS_REFRESH_PAUSE_SECONDS
MAX_LRC_BYTES = LYRICS_MAX_LRC_BYTES
STARTUP_DELAY_SECONDS = LYRICS_STARTUP_DELAY_SECONDS

# Rows written to the database in one go. Small, so the index's one writer lock is
# never held for long and a download finishing mid-refresh does not queue behind it.
WRITE_BATCH = 100
# Words of a remembered line worth searching on. A whole verse typed in is not a line.
MAX_QUERY_WORDS = 12
# How far apart (in words) the pieces of a line may be in the NEAR fallback, on
# top of the words themselves: room for the one or two you got wrong.
NEAR_SLACK = 6
MAX_LYRIC_LINE_CHARS = 200

_TABLES = (
    """CREATE TABLE IF NOT EXISTS track_lyrics (
        id            INTEGER PRIMARY KEY,
        root_path     TEXT NOT NULL,
        relative_path TEXT NOT NULL,
        lrc_size      INTEGER NOT NULL,
        lrc_mtime_ns  INTEGER NOT NULL,
        embedded_signature TEXT,
        text          TEXT NOT NULL,
        UNIQUE (root_path, relative_path)
    )""",
    # External content: FTS5 holds only its index and reads the text back from
    # track_lyrics by id. An explicit id (not the implicit rowid) because a
    # VACUUM is allowed to renumber the latter, which would quietly marry every
    # lyric to the wrong song.
    """CREATE VIRTUAL TABLE IF NOT EXISTS lyrics_fts USING fts5(
        text, content='track_lyrics', content_rowid='id',
        tokenize='unicode61 remove_diacritics 2'
    )""",
    """CREATE TRIGGER IF NOT EXISTS track_lyrics_ai AFTER INSERT ON track_lyrics BEGIN
        INSERT INTO lyrics_fts(rowid, text) VALUES (new.id, new.text);
    END""",
    """CREATE TRIGGER IF NOT EXISTS track_lyrics_ad AFTER DELETE ON track_lyrics BEGIN
        INSERT INTO lyrics_fts(lyrics_fts, rowid, text) VALUES ('delete', old.id, old.text);
    END""",
    """CREATE TRIGGER IF NOT EXISTS track_lyrics_au AFTER UPDATE ON track_lyrics BEGIN
        INSERT INTO lyrics_fts(lyrics_fts, rowid, text) VALUES ('delete', old.id, old.text);
        INSERT INTO lyrics_fts(rowid, text) VALUES (new.id, new.text);
    END""",
)

_UPSERT = """
INSERT INTO track_lyrics (root_path, relative_path, lrc_size, lrc_mtime_ns, embedded_signature, text)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(root_path, relative_path) DO UPDATE SET
    lrc_size = excluded.lrc_size,
    lrc_mtime_ns = excluded.lrc_mtime_ns,
    embedded_signature = excluded.embedded_signature,
    text = excluded.text
"""

_table_ready_for: str | None = None
_table_lock = threading.Lock()
_unavailable_logged = False

_run_lock = threading.Lock()
_running: set[str] = set()
_rerun: set[str] = set()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


# =============================================================================
# Plain lyric text
# =============================================================================

# [mm:ss.xx], [m:ss], [mm:ss:xx]: any number of them per line.
_TIMESTAMP_RE = re.compile(r"\[\s*(\d+)\s*:\s*(\d+)(?:\s*[.:]\s*(\d+))?\s*\]")
# <mm:ss.xx>: the word-by-word stamps of enhanced LRC.
_WORD_STAMP_RE = re.compile(r"<\s*\d+\s*:\s*\d+(?:\s*[.:]\s*\d+)?\s*>")
# [ar:Artist], [ti:Title], [offset:+300], [length: 03:30]: a whole line of metadata.
_TAG_LINE_RE = re.compile(r"^\[\s*[A-Za-z][A-Za-z0-9_]*\s*:[^\]]*\]$")
_OFFSET_RE = re.compile(r"\[\s*offset\s*:\s*([+-]?\d{1,9})\s*\]", re.IGNORECASE)


def strip_lrc(raw: str) -> str:
    """The words of an .lrc, one lyric line per text line, nothing else."""
    lines = []
    for line in (raw or "").lstrip("﻿").splitlines():
        line = _WORD_STAMP_RE.sub("", _TIMESTAMP_RE.sub("", line))
        line = " ".join(line.split())
        if not line or _TAG_LINE_RE.match(line):
            continue
        lines.append(line)
    return "\n".join(lines)


def display_lyrics(raw: str | None, source: str) -> dict | None:
    """Keep the transcript and any line timings, including empty cues for rests."""
    if not raw:
        return None
    transcript = []
    cues = []
    offset_ms = 0
    cue_budget = MAX_LRC_BYTES
    for raw_line in raw.lstrip("\ufeff").splitlines():
        line = raw_line.strip()
        offset_tag = _OFFSET_RE.fullmatch(line)
        if offset_tag:
            offset_ms = int(offset_tag[1])
        if _TAG_LINE_RE.fullmatch(line):
            continue

        stamps = []
        position = 0
        while stamp := _TIMESTAMP_RE.match(line, position):
            minutes, seconds, fraction = stamp.groups()
            if len(minutes) <= 6 and len(seconds) <= 2 and int(seconds) < 60:
                milliseconds = int((fraction or "")[:3].ljust(3, "0"))
                stamps.append(int(minutes) * 60_000 + int(seconds) * 1000 + milliseconds)
            position = stamp.end()
            while position < len(line) and line[position].isspace():
                position += 1
        text = _WORD_STAMP_RE.sub("", line[position:]).strip()
        if _TAG_LINE_RE.fullmatch(text):
            continue
        if text or not position:
            transcript.append(text)
        # Repeated timestamps share one source line. Bound their expanded size
        # too, so an unusually repetitive sidecar can still be read as plain text.
        cue_budget -= len(stamps) * (len(text.encode("utf-8")) + 64)
        if cue_budget >= 0:
            cues.extend((stamp_ms, text) for stamp_ms in stamps)

    text = "\n".join(transcript).strip()
    if not text:
        return None
    lines = []
    if cue_budget >= 0 and any(line for _, line in cues):
        cues.sort(key=lambda cue: cue[0])
        # In LRC, a positive offset makes the lyrics appear earlier.
        lines = [{"time": max(0, stamp_ms - offset_ms) / 1000, "text": line} for stamp_ms, line in cues]
    return {"source": source, "text": text, "lines": lines}


# =============================================================================
# Words in, FTS5 query out
# =============================================================================

# Letters and digits only. Underscore is a word character to \w but a separator
# to FTS5's tokenizer, and quotes, asterisks, colons, and emoji are not words to
# either, so nothing that is FTS5 syntax can survive into a query.
_WORD_RE = re.compile(r"[^\W_]+")


def _fold(text: str) -> str:
    """Lower-case with the accents taken off, as the index's tokenizer sees words."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def words(text: str, limit: int | None = None) -> list[str]:
    found = _WORD_RE.findall(_fold(text))
    return found[:limit] if limit else found


def match_queries(query_words: list[str]) -> list[str]:
    """FTS5 queries for these words, strictest first: the phrase, then NEAR.

    Every word is double-quoted, and a word cannot contain a double quote (see
    _WORD_RE), so the user's text is only ever data. NEAR, AND, OR, and NOT
    typed into the search box are therefore lyrics, which on a good day they are.
    """
    if not query_words:
        return []
    quoted = [f'"{w}"' for w in query_words]
    queries = [f'"{" ".join(query_words)}"']
    if len(query_words) > 1:
        queries.append(f"NEAR({' '.join(quoted)}, {len(query_words) + NEAR_SLACK})")
    return queries


def best_line(text: str, query_words: list[str]) -> str:
    """The one stored lyric line sharing most with the query, whole and as written."""
    wanted = set(query_words)
    best, best_key = "", None
    for line in (text or "").splitlines():
        found = set(words(line))
        if not found:
            continue
        # Most words shared first; among equals, the line closest in length to the query.
        key = (len(wanted & found), -abs(len(found) - len(wanted)))
        if best_key is None or key > best_key:
            best, best_key = line, key
    return best[:MAX_LYRIC_LINE_CHARS]


# =============================================================================
# Storage
# =============================================================================

def _ensure_tables() -> bool:
    """Create the tables in the index database, once per database. False: no lyric search."""
    global _table_ready_for, _unavailable_logged
    database = str(library_index.LIBRARY_INDEX_DB_PATH)
    if _table_ready_for == database:
        return True
    with _table_lock:
        if _table_ready_for == database:
            return True
        if not library_index.init_index():
            return False
        try:
            with library_index.index_conn() as conn:
                for statement in _TABLES:
                    conn.execute(statement)
                columns = {row[1] for row in conn.execute("PRAGMA table_info(track_lyrics)")}
                if "embedded_signature" not in columns:
                    conn.execute("ALTER TABLE track_lyrics ADD COLUMN embedded_signature TEXT")
                conn.commit()
        except sqlite3.Error as exc:
            # Most likely an SQLite built without FTS5. Everything else carries on.
            if not _unavailable_logged:
                print(f"Lyric search unavailable, carrying on without it: {exc}")
                _unavailable_logged = True
            return False
        _table_ready_for = database
        return True


def reset_for_tests() -> None:
    """Forget the "tables are ready" flag. Tests only."""
    global _table_ready_for, _unavailable_logged
    with _table_lock:
        _table_ready_for = None
        _unavailable_logged = False


def _flush(upserts: list[tuple], removals: list[tuple]) -> None:
    if not upserts and not removals:
        return
    with library_index.index_conn() as conn:
        if removals:
            conn.executemany("DELETE FROM track_lyrics WHERE root_path = ? AND relative_path = ?", removals)
        if upserts:
            conn.executemany(_UPSERT, upserts)
        conn.commit()


# =============================================================================
# Refresh
# =============================================================================

def _lrc_of(root: str, relative_path: str) -> str:
    """Where metadata/lyrics.py saves the lyrics for this audio file."""
    return os.path.join(root, str(Path(relative_path).with_suffix(".lrc")))


def _stat_lrc(path: str) -> os.stat_result | None:
    """The .lrc's stat, or None if there is not a usable regular file there.

    lstat, so a symlink dropped in beside the music cannot make us read
    something outside the library; and a file past MAX_LRC_BYTES is not lyrics.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_LRC_BYTES:
        return None
    return st


def _read_lrc(path: Path | str) -> str | None:
    try:
        # The file may have changed since it was vetted. Refuse symlinks, and
        # open without blocking on a FIFO before checking the opened file.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_LRC_BYTES:
                return None
            data = handle.read(MAX_LRC_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_LRC_BYTES:
        return None
    return data.decode("utf-8-sig", errors="replace")


def for_playback(root: Path, audio: Path, sidecar: Path | None) -> dict | None:
    """Read lyrics for a vetted library file, preferring timing and then the sidecar."""
    local = display_lyrics(_read_lrc(sidecar), "sidecar") if sidecar else None
    if local and local["lines"]:
        return local

    with library_index.index_conn(read_only=True, wait_ms=library_index.PLAYER_WAIT_MS) as conn:
        row = conn.execute(
            "SELECT embedded_lyrics FROM library_files WHERE root_path = ? AND relative_path = ?",
            (str(root), str(audio.relative_to(root))),
        ).fetchone()
    embedded = display_lyrics(row[0], "embedded") if row else None
    if embedded and embedded["lines"]:
        return embedded
    return local or embedded


def refresh(root: Path | str) -> dict | None:
    """Bring the lyric index for one root in line with the .lrc files on disk.

    Returns a summary, or None when it did not run: no usable index, a root the
    index has not finished scanning, a library that is not the one it was, or a
    pass already under way (which then goes round once more when it finishes, so
    the change that asked is not lost).
    """
    target = str(root)
    if not _ensure_tables() or not library_index.is_ready(target):
        return None
    problem = library_problem()
    if problem and Path(problem["path"]) == Path(target):
        return None
    if not Path(target).is_dir():
        return None
    with _run_lock:
        if target in _running:
            _rerun.add(target)
            return None
        _running.add(target)
    summary = None
    try:
        while True:
            summary = _refresh_once(target)
            with _run_lock:
                if target not in _rerun:
                    break
                _rerun.discard(target)
    except Exception as exc:
        print(f"Lyric index refresh failed for {target}: {exc}")
        summary = None
    finally:
        with _run_lock:
            _running.discard(target)
            _rerun.discard(target)
    return summary


def _refresh_once(root: str) -> dict:
    summary = {"root": root, "checked": 0, "read": 0, "unchanged": 0, "removed": 0}
    with library_index.index_conn(read_only=True, wait_ms=library_index.PLAYER_WAIT_MS) as conn:
        audio = conn.execute(
            """SELECT relative_path, size_bytes, mtime_ns, embedded_lyrics IS NOT NULL
               FROM library_files WHERE root_path = ?""", (root,)
        ).fetchall()
        stored = {r[0]: r[1:] for r in conn.execute(
            """SELECT relative_path, lrc_size, lrc_mtime_ns, embedded_signature
               FROM track_lyrics WHERE root_path = ?""", (root,)
        )}

        upserts: list[tuple] = []
        removals: list[tuple] = []
        seen = {row[0] for row in audio}

        for index, (rel, size, mtime, has_embedded) in enumerate(audio, start=1):
            summary["checked"] += 1
            path = _lrc_of(root, rel)
            st = _stat_lrc(path)
            sidecar_stamp = (st.st_size, st.st_mtime_ns) if st is not None else (-1, -1)
            embedded_stamp = f"{size}:{mtime}" if has_embedded else None
            if st is None and not has_embedded:
                if rel in stored:
                    removals.append((root, rel))
                    summary["removed"] += 1
            elif stored.get(rel) == (*sidecar_stamp, embedded_stamp):
                summary["unchanged"] += 1
            else:
                raw = _read_lrc(path) if st is not None else None
                sidecar = strip_lrc(raw) if raw is not None else None
                embedded = None
                if has_embedded:
                    row = conn.execute(
                        """SELECT embedded_lyrics FROM library_files
                           WHERE root_path = ? AND relative_path = ? AND size_bytes = ? AND mtime_ns = ?""",
                        (root, rel, size, mtime),
                    ).fetchone()
                    if row is None:
                        # This track changed in a concurrent library scan. Its refresh
                        # will take care of it with the new fingerprint.
                        continue
                    embedded = strip_lrc(row[0])
                if sidecar is None and embedded is None:
                    if rel in stored:
                        removals.append((root, rel))
                        summary["removed"] += 1
                else:
                    if sidecar is None:
                        sidecar_stamp = (-1, -1)  # Retry a sidecar that could not be read.
                    parts = dict.fromkeys(text for text in (sidecar, embedded) if text)
                    upserts.append((root, rel, *sidecar_stamp, embedded_stamp, "\n".join(parts)))
                    summary["read"] += 1
            if len(upserts) + len(removals) >= WRITE_BATCH:
                _flush(upserts, removals)
                upserts, removals = [], []
            if index % REFRESH_BATCH == 0 and REFRESH_PAUSE_SECONDS > 0:
                _sleep(REFRESH_PAUSE_SECONDS)

    # Rows for audio the index no longer holds: the track went, so its lyrics go.
    gone = [(root, rel) for rel in stored if rel not in seen]
    summary["removed"] += len(gone)
    _flush(upserts, removals + gone)
    return summary


def start_refresh(root: Path | str) -> None:
    """Refresh one root in a daemon thread. It is the listener library_index calls after a pass."""
    spawn_daemon_thread(refresh, root)


def _startup(roots_provider, delay: float) -> None:
    _sleep(delay)
    try:
        for root in roots_provider():
            refresh(root)
    except Exception as exc:
        print(f"Lyric index start-up refresh failed: {exc}")


def start_startup_refresh(roots_provider) -> None:
    """Once after boot, for every root whose index is already ready (the others get
    theirs when their first scan finishes). Waits a while so it is not part of the stampede."""
    spawn_daemon_thread(_startup, roots_provider, STARTUP_DELAY_SECONDS)


# =============================================================================
# Search
# =============================================================================

def search(root: Path | str, line: str, limit: int = 10) -> list[dict] | None:
    """Owned tracks whose lyrics contain this line, best match first.

    Each hit is the player-track dict (as library_index.tracks_by_path gives it)
    plus `lyric_line`, the stored line that matched best. [] means nothing
    matched; None means there is no lyric index to ask (no FTS5, or the library
    index has not finished its first scan), which is not the same thing.
    """
    query_words = words(line, MAX_QUERY_WORDS)
    if not query_words:
        return []
    target = str(root)
    if not _ensure_tables() or not library_index.is_ready(target):
        return None
    limit = max(1, int(limit))
    try:
        hits: list[tuple[str, str]] = []
        with library_index.index_conn(read_only=True, wait_ms=library_index.PLAYER_WAIT_MS) as conn:
            for query in match_queries(query_words):
                rows = conn.execute(
                    """SELECT l.relative_path, l.text
                       FROM lyrics_fts JOIN track_lyrics l ON l.id = lyrics_fts.rowid
                       WHERE lyrics_fts MATCH ? AND l.root_path = ?
                       ORDER BY lyrics_fts.rank
                       LIMIT ?""",
                    (query, target, limit),
                ).fetchall()
                if rows:
                    hits = [(r[0], r[1]) for r in rows]
                    break
    except sqlite3.Error as exc:
        print(f"Lyric search failed: {exc}")
        return None
    if not hits:
        return []
    tracks = library_index.tracks_by_path(root, [rel for rel, _ in hits], better=True)
    found = []
    for rel, text in hits:
        track = tracks.get(rel)
        if track:
            found.append({**track, "lyric_line": best_line(text, query_words)})
    return found
