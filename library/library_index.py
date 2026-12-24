"""
MusicGrabber - Persistent library index

A disposable, rebuildable cache of facts about every audio file beneath a
library root: size, mtime, inode, codec, bitrate, duration, artist, title, and
whether the file carries our SOURCE tag.

Four things in MusicGrabber used to walk the library independently and open the
same files to learn overlapping subsets of one mutagen parse. This is that parse,
done once, written down.

Design rules, in descending order of how cross you should be if one is broken:

1. **It is a cache.** The filesystem is the source of truth. A missing,
   locked, corrupt or never-completed index is an unavailable optional hint, never an
   error. Nothing in here may raise into a caller, delay a download, or fail an
   API request. Every public function returns a "cannot help you" value instead.
2. **It lives in its own database file.** Its own connections, no ATTACH, no
   shared lock domain with the primary database. A reconciliation write cannot
   block a download, and the recovery procedure for a corrupt index is to delete
   the file and let it rebuild.
3. **It is keyed on the library root, not on the user.** A file's size, codec and
   tags are facts about the file; they do not change depending on who is asking.
   Users sharing a root share the rows. Isolation is enforced where it always
   was, by `authoritative_audio_file` checking containment on the way out.
4. **Files MusicGrabber did not download get a row too**, with `source` NULL.
   That negative cache is most of the point. On a real library 98% of the files
   are not ours, and without a row saying so we open every one of them on every
   scan, forever, to rediscover it.
"""

import functools
import hashlib
import math
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from library import audio_probe
from library.library_mount import library_problem
from core.constants import (
    LIBRARY_AUDIO_EXTENSIONS,
    LIBRARY_INDEX_BUSY_TIMEOUT_MS,
    LIBRARY_INDEX_DB_PATH,
    LIBRARY_INDEX_DELETE_FLOOR,
    LIBRARY_INDEX_PROGRESS_SECONDS,
    LIBRARY_INDEX_RECONCILE_HOURS,
    LIBRARY_INDEX_START_DELAY,
    LIBRARY_INDEX_WRITE_BATCH,
    MUSIC_DIR,
)
from core.settings import get_setting
from core.utils import iter_library_audio_files, path_has_excluded_scan_dir
from toolkit.matching import sequence_clash, strip_accents

# 3: duplicate keys now keep version brackets ("(Instrumental)", "(Live at
# Wembley)") and drop the rest. Same table shape, new key formula, so version 2
# is re-keyed in place rather than rebuilt (see _rekey_tag_identities).
# 4: track and disc numbers, so the player can put an album in album order.
# Two new columns, added in place; the rows are then marked stale so the next
# reconciliation reads every file's tags again while the index stays in use
# (see _add_sound_tags, which took over from _add_track_numbers).
# 5: the stale marker moved from an mtime of 0 to -1 (see _STALE_MTIME).
# 6: genre, tempo tag, and MusicBrainz recording ID, for "Songs like this one".
# Three more columns, added in place and every row marked stale again, the same
# trick as 4 (see _add_sound_tags).
# 7: embedded lyrics, collected on the same pass as the other audio tags.
# 8: duplicate keys keep numbered instalments too ("(Vol. 6)", "(Part 2)"), so
# volume 10 of a mix series is no longer "already in the library" because
# volume 6 is. Same shape, new key formula: re-keyed in place, like 3.
# 9: keep live annotations that share a bracket with uploader wording.
# 10: album artist, release and original years, the MusicBrainz release ID, the
# compilation flag, and the sample rate, bit depth, and channels, so the player
# can group, date, and describe albums properly. Added in place, every row marked
# stale, the same trick as 4 and 6 (see _add_sound_tags).
# 11: duplicate keys fold accents, and drop "- 2004 Remaster" endings and guests
# named in the title. New key formula only: re-keyed in place, like 3 and 8.
SCHEMA_VERSION = 11

# Versions whose rows only need their artist/title keys recomputing from the
# tags they already store. Anything else is a shape change and starts again.
# Every version since 2 keyed rows with an older formula than the current one.
_REKEYABLE_VERSIONS = {2, 3, 4, 5, 6, 7, 8, 9, 10}
# Versions that predate some tag columns but are otherwise the right shape.
# _add_sound_tags adds whichever columns are missing.
# Version 4 marked a row "read me again" with an mtime of 0, which a file whose
# real mtime is 0 (the epoch: some rippers and archives leave them that way)
# matches exactly, so those were never read again and never got their track
# numbers. Version 5 uses a value no file has. Both are in this set, so moving
# either up marks every row with the value no file has, epoch files included,
# which is why the old zero-mark branch is gone: it has nothing left to do.
_UNTAGGED_VERSIONS = {2, 3, 4, 5, 6, 7, 8, 9}
_STALE_MTIME = -1
# The columns added after the table's first shape, for _add_sound_tags to give
# whichever version it is handed.
_ADDED_COLUMNS = (
    ("track_no", "INTEGER"), ("disc_no", "INTEGER"),
    ("genre", "TEXT"), ("bpm_tag", "REAL"), ("recording_mbid", "TEXT"), ("embedded_lyrics", "TEXT"),
    ("album_artist", "TEXT"), ("year", "INTEGER"), ("original_year", "INTEGER"),
    ("release_mbid", "TEXT"), ("compilation", "INTEGER"),
    ("sample_rate_hz", "INTEGER"), ("bits_per_sample", "INTEGER"), ("channels", "INTEGER"),
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS library_roots (
    root_path             TEXT PRIMARY KEY,
    last_complete_scan_at TEXT,
    last_attempt_at       TEXT,
    last_error            TEXT,
    file_count            INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS library_files (
    root_path           TEXT NOT NULL,
    relative_path       TEXT NOT NULL,
    size_bytes          INTEGER NOT NULL,
    mtime_ns            INTEGER NOT NULL,
    dev                 INTEGER,
    ino                 INTEGER,
    artist              TEXT,
    title               TEXT,
    artist_key          TEXT,
    title_key           TEXT,
    album               TEXT,
    codec               TEXT,
    bitrate_kbps        INTEGER,
    duration            REAL,
    source              TEXT,
    source_quality      TEXT,
    source_codec        TEXT,
    source_bitrate_kbps INTEGER,
    file_id             TEXT,
    track_no            INTEGER,
    disc_no             INTEGER,
    genre               TEXT,
    bpm_tag             REAL,
    recording_mbid      TEXT,
    embedded_lyrics     TEXT,
    album_artist        TEXT,
    year                INTEGER,
    original_year       INTEGER,
    release_mbid        TEXT,
    compilation         INTEGER,
    sample_rate_hz      INTEGER,
    bits_per_sample     INTEGER,
    channels            INTEGER,
    indexed_at          TEXT NOT NULL,
    PRIMARY KEY (root_path, relative_path)
);

CREATE INDEX IF NOT EXISTS library_files_identity
    ON library_files (root_path, artist_key, title_key);
CREATE INDEX IF NOT EXISTS library_files_fingerprint
    ON library_files (root_path, size_bytes, mtime_ns);
CREATE INDEX IF NOT EXISTS library_files_file_id
    ON library_files (root_path, file_id);

-- Every playlist file the last complete pass came across, wherever it was
-- filed. The player lists them without walking a NAS to find them again.
CREATE TABLE IF NOT EXISTS library_playlists (
    root_path     TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    PRIMARY KEY (root_path, relative_path)
);
"""

# Picked up on the walk the index already makes, so finding them costs nothing.
PLAYLIST_EXTENSIONS = (".m3u", ".m3u8")

_PARSED_COLUMNS = (
    "artist", "title", "artist_key", "title_key", "album", "codec",
    "bitrate_kbps", "duration", "source", "source_quality", "source_codec",
    "source_bitrate_kbps", "file_id", "track_no", "disc_no",
    "genre", "bpm_tag", "recording_mbid", "embedded_lyrics",
    "album_artist", "year", "original_year", "release_mbid", "compilation",
    "sample_rate_hz", "bits_per_sample", "channels",
)
probe_file = functools.partial(audio_probe.probe_file, include_lyrics=True)

_init_lock = threading.Lock()
_initialised = False
_unavailable_logged = False

_scan_state_lock = threading.Lock()
_scans_running: set[str] = set()

# Roots the player asked to have scanned, and when (monotonic). Keeps a root
# that cannot be scanned from getting a fresh attempt on every request.
_first_scans_asked: dict[str, float] = {}
_FIRST_SCAN_RETRY_SECONDS = 600

_scheduler_running = False
_scheduler_thread: threading.Thread | None = None


# =============================================================================
# Plumbing
# =============================================================================

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# How long the player's lookups wait on a busy index. Download-facing reads do
# not wait at all, because they have a fallback; the player's only fallback is
# telling someone their track does not exist, which during a long scan's write
# is simply untrue.
PLAYER_WAIT_MS = 3000


@contextmanager
def index_conn(*, read_only: bool = False, wait_ms: int = 0):
    """A short-lived connection to the index database.

    No pool. Index reads are small and infrequent next to the primary database's
    traffic, and opening a SQLite connection costs a fraction of a millisecond;
    a second pool would be a second thing to get subtly wrong for no measurable
    gain. Writers hold one of these for a whole batch, not for a whole scan.
    Download-facing reads use read_only=True: no database creation or lock wait,
    unless the caller asks for one with wait_ms.
    """
    busy_timeout = wait_ms if read_only else LIBRARY_INDEX_BUSY_TIMEOUT_MS
    database = (
        Path(LIBRARY_INDEX_DB_PATH).absolute().as_uri() + "?mode=ro"
        if read_only else str(LIBRARY_INDEX_DB_PATH)
    )
    conn = sqlite3.connect(database, timeout=busy_timeout / 1000, uri=read_only)
    try:
        conn.execute(f"PRAGMA busy_timeout = {busy_timeout}")
        yield conn
    finally:
        try:
            conn.close()
        except Exception:
            pass


def init_index() -> bool:
    """Create the index database if needed. False means carry on without one."""
    global _initialised, _unavailable_logged
    if _initialised:
        return True
    with _init_lock:
        if _initialised:
            return True
        try:
            Path(LIBRARY_INDEX_DB_PATH).parent.mkdir(parents=True, exist_ok=True)
            with index_conn() as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                found = conn.execute("PRAGMA user_version").fetchone()[0]
                if found in _REKEYABLE_VERSIONS:
                    changed = _rekey_tag_identities(conn)
                    print(f"Library index schema {found} re-keyed ({changed} rows changed)")
                if found in _UNTAGGED_VERSIONS:
                    stale = _add_sound_tags(conn)
                    print(
                        f"Library index schema {found} gained tag columns; "
                        f"{stale} files will have their tags read again on the next scan"
                    )
                elif found and found != SCHEMA_VERSION and found not in _REKEYABLE_VERSIONS:
                    # A disposable cache does not get migration scripts. If the
                    # shape has moved on, throw the contents away and let the
                    # next reconciliation rebuild them from the disk, which is
                    # the only source of truth any of this ever had. Re-keying
                    # above is the one exception, because it never reads the
                    # disk; a rebuild leaves duplicate checks half-blind for
                    # as long as a cold build takes, which on a big library is
                    # long enough for a watched playlist to re-download things.
                    print(
                        f"Library index schema {found} is not {SCHEMA_VERSION}; "
                        "discarding and rebuilding from disk"
                    )
                    conn.executescript(
                        "DROP TABLE IF EXISTS library_files;"
                        "DROP TABLE IF EXISTS library_roots;"
                    )
                conn.executescript(_SCHEMA)
                # The player's queries read the lossless check's verdicts, so the
                # table has to exist even where the check has never run. Imported
                # late: lossless_check imports this module.
                from library.lossless_check import _TABLE as lossless_table
                conn.execute(lossless_table)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.commit()
            _initialised = True
            _unavailable_logged = False
            return True
        except Exception as exc:
            if not _unavailable_logged:
                print(f"Library index unavailable, carrying on without it: {exc}")
                _unavailable_logged = True
            return False


def reset_for_tests() -> None:
    """Forget the "already initialised" flag. Tests only."""
    global _initialised, _unavailable_logged
    with _init_lock:
        _initialised = False
        _unavailable_logged = False
    with _scan_state_lock:
        _scans_running.clear()
        _first_scans_asked.clear()


def _rekey_tag_identities(conn) -> int:
    """Recompute every row's artist/title keys from the tags it already stores.

    For when only the normalisation rules changed. Seconds rather than a cold
    rebuild's tens of minutes, no file is touched, and rows whose keys come
    out the same are not written. Returns how many rows changed.
    """
    updates = []
    for root, rel, artist, title, artist_key, title_key in conn.execute(
        "SELECT root_path, relative_path, artist, title, artist_key, title_key FROM library_files"
    ):
        new_artist_key, new_title_key = _tag_keys(artist, title)
        if (new_artist_key, new_title_key) != (artist_key, title_key):
            updates.append((new_artist_key, new_title_key, root, rel))
    conn.executemany(
        "UPDATE library_files SET artist_key = ?, title_key = ? WHERE root_path = ? AND relative_path = ?",
        updates,
    )
    # Sound analysis keeps its own copy of the keys, to recognise a moved file.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'track_sound'").fetchone():
        conn.executemany(
            "UPDATE track_sound SET artist_key = ?, title_key = ? WHERE rowid = ?",
            [(strip_accents(artist_key), strip_accents(title_key), rowid) for rowid, artist_key, title_key in conn.execute(
                "SELECT rowid, artist_key, title_key FROM track_sound "
                "WHERE artist_key IS NOT NULL AND title_key IS NOT NULL").fetchall()],
        )
    return len(updates)


def _add_sound_tags(conn) -> int:
    """Add the columns an older index lacks: track and disc numbers (before
    schema 4), genre, tempo, and MusicBrainz recording ID (schema 6),
    embedded lyrics (schema 7), and the album and audio details (schema 10).

    These live in the files, not in the rows, so every file has to be read
    again. An impossible stored mtime makes the next reconciliation see
    each one as changed and do exactly that, in the background, while the
    rows stay put: duplicate checks and the player keep working throughout,
    which a discard-and-rebuild would not allow. Only columns the table does
    not have yet are added, so a half-finished earlier attempt is picked up
    where it stopped rather than tripping over its own ALTER. Returns how
    many rows were marked.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(library_files)")}
    for column, kind in _ADDED_COLUMNS:
        if column not in columns:
            conn.execute(f"ALTER TABLE library_files ADD COLUMN {column} {kind}")
    return conn.execute("UPDATE library_files SET mtime_ns = ?", (_STALE_MTIME,)).rowcount


def _tag_keys(artist: str | None, title: str | None) -> tuple[str | None, str | None]:
    """Normalised Artist/Title keys, using the same rules as duplicate checks.

    Imported late: utils will import this module back once duplicate detection
    starts reading the index, and circular imports at module scope are a
    memorable way to break start-up.
    """
    from core.utils import _tag_identity

    if not artist or not title:
        return None, None
    key = _tag_identity(artist, title)
    if not all(key):
        return None, None
    return key


def _relative_to(root: str, path: Path | str) -> str | None:
    """`path` expressed beneath `root`, or None if it does not live there."""
    try:
        rel = Path(path).relative_to(root)
    except (ValueError, TypeError):
        return None
    return rel.as_posix()


def _signed64(value):
    """Reinterpret an unsigned 64-bit stat field as the signed one SQLite stores.

    SQLite's INTEGER is signed 64-bit. Most filesystems hand out inode numbers
    that fit comfortably, but CIFS synthesises them by hashing the file handle
    when the server will not supply real ones, and those use the full unsigned
    range. About one file in 150 on such a mount then overflows, which used to
    take the entire reconciliation down with it, every day, forever.

    Storing the same 64 bits read as signed keeps every value distinct, which is
    the only thing the hardlink grouping in `storage_totals` ever asks of them.
    Found on Karl's VM, where the mount hashes; invisible on the host beside it,
    where the very same NAS hands over real inode numbers. Filesystems, eh.
    """
    if value is None:
        return None
    value &= 0xFFFFFFFFFFFFFFFF
    return value - 0x10000000000000000 if value >= 0x8000000000000000 else value


def _prefix_range(prefix: str) -> tuple[str, str]:
    """Bounds for "every relative path inside this subdirectory".

    A range scan on the primary key, which beats LIKE both for speed and for not
    having to think about what a '%' in somebody's album title would do.
    """
    start = prefix if prefix.endswith("/") else prefix + "/"
    # '/' is 0x2F, so 0x30 ('0') is the first string that sorts past the subtree.
    return start, start[:-1] + "0"


# =============================================================================
# Reading
# =============================================================================

def root_state(root: Path | str) -> dict | None:
    """What the index knows about a root, or None if it knows nothing."""
    if not init_index():
        return None
    try:
        with index_conn() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM library_roots WHERE root_path = ?", (str(root),)
            ).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def is_ready(root: Path | str) -> bool:
    """True once a complete walk of this root has been published."""
    state = root_state(root)
    return bool(state and state.get("last_complete_scan_at"))


def storage_totals(directories) -> dict | None:
    """`{storage_bytes, file_count}` for these directories, or None if we cannot.

    None means "ask the disk yourself": no index, no complete scan yet, or a
    directory that sits outside every root we have indexed. The caller keeps its
    existing walk for exactly that case.
    """
    if not init_index():
        return None
    try:
        roots = _indexed_roots_ready()
        if not roots:
            return None

        clauses, params = [], []
        for directory in directories:
            if directory is None:
                continue
            target = str(directory)
            owner = _owning_root(roots, target)
            if owner is None:
                return None  # Not covered by any index; the walk is still correct.
            rel = _relative_to(owner, target)
            if rel is None or rel == ".":
                clauses.append("root_path = ?")
                params.append(owner)
            else:
                start, end = _prefix_range(rel)
                clauses.append(
                    "(root_path = ? AND ((relative_path >= ? AND relative_path < ?)))"
                )
                params.extend([owner, start, end])
        if not clauses:
            return {"storage_bytes": 0, "file_count": 0}

        # Hardlinks are counted once, matching the walk this replaces. Rows with
        # no inode recorded fall back to their own path, so they can never
        # collapse into each other by accident.
        sql = f"""
            SELECT COUNT(*) AS files, COALESCE(SUM(size_bytes), 0) AS total FROM (
                SELECT size_bytes FROM library_files
                WHERE {' OR '.join(clauses)}
                GROUP BY CASE
                    WHEN dev IS NULL OR ino IS NULL THEN root_path || '/' || relative_path
                    ELSE dev || ':' || ino
                END
            )
        """
        with index_conn() as conn:
            row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        return {"storage_bytes": int(row[1] or 0), "file_count": int(row[0] or 0)}
    except Exception as exc:
        print(f"Library index storage lookup failed, falling back to a walk: {exc}")
        return None


def _indexed_roots_ready() -> list[str]:
    """Roots with a complete published scan, longest first for owner matching."""
    with index_conn() as conn:
        rows = conn.execute(
            "SELECT root_path FROM library_roots WHERE last_complete_scan_at IS NOT NULL"
        ).fetchall()
    return sorted((r[0] for r in rows), key=len, reverse=True)


def _owning_root(roots: list[str], target: str) -> str | None:
    """The indexed root that contains `target`, preferring the most specific."""
    for root in roots:
        if target == root or _relative_to(root, target) is not None:
            return root
    return None


def find_by_tags(root: Path | str, artist: str | list[str], title: str) -> list[Path] | None:
    """Matching candidates in credit preference order, or None if unavailable.

    An empty list is a completed index's honest miss. Age and an active refresh
    do not invalidate its answers. Callers must validate paths before reuse.
    """
    try:
        variants = [artist] if isinstance(artist, str) else artist
        identities = [_tag_keys(variant, title) for variant in variants]
        keys = list(dict.fromkeys(key[0] for key in identities if key[0]))
        title_key = next((key[1] for key in identities if key[1]), None)
        # The download path must neither initialise/migrate the cache nor wait
        # behind an exclusive lock. Startup and the scheduler own that work.
        with index_conn(read_only=True) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                return None
            state = conn.execute(
                "SELECT last_complete_scan_at FROM library_roots WHERE root_path = ?",
                (str(root),),
            ).fetchone()
            if not state or not state[0]:
                return None
            if not keys or not title_key:
                return []
            placeholders = ','.join('?' for _ in keys)
            rows = conn.execute(
                f"""SELECT artist_key, relative_path FROM library_files
                    WHERE root_path = ? AND artist_key IN ({placeholders}) AND title_key = ?""",
                (str(root), *keys, title_key),
            ).fetchall()
        priority = {key: rank for rank, key in enumerate(keys)}
        # SQL ORDER BY relative_path tempts SQLite to scan the whole root's
        # primary key instead of seeking by identity. Sort only the few hits.
        rows.sort(key=lambda row: (priority[row[0]], row[1]))
        return [Path(root) / row[1] for row in rows]
    except Exception:
        return None


def find_with_guests(root: Path | str, variants: list[str], title: str) -> list[tuple[Path, str]]:
    """Files of this title whose credit starts with one of these names and goes on.

    Each comes with its Artist tag, for the caller to judge: "Queen Latifah"
    starts with "Queen" too. Empty when the index cannot answer.
    """
    try:
        found = {}
        with index_conn(read_only=True) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION or not _root_is_published(conn, str(root)):
                return []
            for variant in variants:
                artist_key, title_key = _tag_keys(variant, title)
                if not artist_key:
                    continue
                # '!' is the next character after a space, so this is every longer
                # name beginning with these words, straight off the identity index.
                for rel, credit in conn.execute(
                    """SELECT relative_path, artist FROM library_files
                       WHERE root_path = ? AND artist_key > ? AND artist_key < ? AND title_key = ?""",
                    (str(root), f"{artist_key} ", f"{artist_key}!", title_key),
                ):
                    found[rel] = credit
        return [(Path(root) / rel, credit) for rel, credit in sorted(found.items())]
    except Exception:
        return []


def find_near_misses(root: Path | str, artist: str | list[str], title: str) -> list[dict] | None:
    """The artist's files whose title matches only once versions are ignored.

    For an Unsure job (GitLab #109): "Song (Live)" when "Song" was asked for,
    which the duplicate check rightly refuses to call the same recording. Each
    hit carries the file's own Artist, Title and Album tags, so a human can
    tell. None when the index cannot answer; callers must vet paths before use.
    """
    from core.utils import bare_title_key

    wanted = bare_title_key(title)
    if not wanted:
        return []
    try:
        variants = [artist] if isinstance(artist, str) else artist
        keys = list(dict.fromkeys(
            key for key in (_tag_keys(variant, title)[0] for variant in variants) if key
        ))
        with index_conn(read_only=True) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                return None
            state = conn.execute(
                "SELECT last_complete_scan_at FROM library_roots WHERE root_path = ?",
                (str(root),),
            ).fetchone()
            if not state or not state[0]:
                return None
            if not keys:
                return []
            placeholders = ','.join('?' for _ in keys)
            rows = conn.execute(
                f"""SELECT artist_key, relative_path, artist, title, album FROM library_files
                    WHERE root_path = ? AND artist_key IN ({placeholders})""",
                (str(root), *keys),
            ).fetchall()
        priority = {key: rank for rank, key in enumerate(keys)}
        # Vol. 6 when Vol. 4 was asked for is not "nearly" the same; it is the
        # next one along, and asking a human about every volume is a chore.
        hits = [row for row in rows if bare_title_key(row[3]) == wanted and not sequence_clash(title, row[3] or "")]
        hits.sort(key=lambda row: (priority[row[0]], row[1]))
        return [
            {"path": Path(root) / row[1], "artist": row[2] or "", "title": row[3] or "", "album": row[4] or ""}
            for row in hits
        ]
    except Exception:
        return None


# Where one credited artist ends and the next begins: "CamelPhat & Elderbrook",
# "PF Project feat. Ewan McGregor", "Sigala, Ella Eyre".
_CREDIT_SPLIT_RE = re.compile(
    r"\s*(?:,|;|&|\+|/|\bfeat\.?|\bft\.?|\bfeaturing\b|\bwith\b|\bvs\.?|\bx\b|\band\b)\s*",
    re.IGNORECASE,
)


def titles_by_credit(root: Path | str, artist: str) -> list[str] | None:
    """Titles of files credited to `artist`, alone or alongside anyone else.

    find_by_tags wants the credit as tagged, so "CamelPhat" never finds a file
    tagged "CamelPhat & Elderbrook", and Made for you kept offering songs that
    were on the shelf under a shared credit. None when the index cannot answer.
    """
    wanted = _tag_keys(artist, "x")[0]
    if not wanted:
        return []
    try:
        with index_conn(read_only=True) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                return None
            if not _root_is_published(conn, str(root)):
                return None
            # LIKE narrows it cheaply; the split below decides.
            rows = conn.execute(
                "SELECT artist, title FROM library_files "
                "WHERE root_path = ? AND artist LIKE ? ESCAPE '\\' AND title IS NOT NULL",
                (str(root), f"%{_like_escape(artist.strip())}%"),
            ).fetchall()
    except Exception:
        return None
    titles = []
    for credit, title in rows:
        members = [credit, *_CREDIT_SPLIT_RE.split(credit or "")]
        if any(_tag_keys(member, "x")[0] == wanted for member in members if member):
            titles.append(title)
    return titles


_HINT_SQL = """
SELECT size_bytes, mtime_ns, artist, title, album, codec, bitrate_kbps,
       duration, source, source_quality, source_codec, source_bitrate_kbps,
       file_id
FROM library_files WHERE root_path = ? AND relative_path = ?
"""


def known_artists(root: Path | str) -> set[str] | None:
    """Every artist identity the library holds under `root`, or None if we cannot say.

    Returned as `_tag_keys` identities rather than display names, so callers can
    ask "do they own this?" about a name spelled differently somewhere else. None
    means the index cannot answer and the caller should not pretend the library is
    empty; an empty set would be a claim, and a wrong one.

    This exists for discovery, which is useless without it: suggesting artists
    somebody already owns is the single fastest way to make a recommendation
    feature look stupid. On a real library 61% of raw suggestions were already on
    the shelf.
    """
    # Same late import as _tag_keys, for the same reason: utils imports us back.
    from core.utils import artist_credit_lookup_variants

    if not init_index():
        return None
    try:
        target = str(root)
        if target not in _indexed_roots_ready():
            return None
        with index_conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT artist FROM library_files "
                "WHERE root_path = ? AND artist IS NOT NULL AND artist != ''",
                (target,),
            ).fetchall()
        # Expanded through the credit variants, because the tag on disk is a
        # credit and not an identity. A library holding "Pendulum feat. Jasmine
        # Yee" does own Pendulum, and without this we would cheerfully offer them
        # Pendulum as a discovery. Worth 307 extra keys on a real library, found
        # Duke Dumont and The Qemists hiding inside collaborations, and costs a
        # tenth of a second once an hour.
        artists: set[str] = set()
        for (credit,) in rows:
            for variant in (artist_credit_lookup_variants(credit) or [credit]):
                key = _tag_keys(variant, "x")[0]
                if key:
                    artists.add(key)
        return artists
    except Exception as exc:
        print(f"Library index could not list artists: {exc}")
        return None


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _root_is_published(conn, root: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM library_roots WHERE root_path = ? AND last_complete_scan_at IS NOT NULL",
        (root,),
    ).fetchone() is not None


# The lossless check's verdict counts only while the file is the one it checked
# (same size and modification time), as everywhere else that reads it.
_PLAYER_COLUMNS = (
    "relative_path, artist, title, album, duration, codec, bitrate_kbps, size_bytes, mtime_ns, "
    "track_no, disc_no, album_artist, year, original_year, sample_rate_hz, bits_per_sample, channels, "
    "artist_key, title_key, recording_mbid, "
    "(SELECT c.verdict FROM lossless_checks c WHERE c.root_path = library_files.root_path "
    "AND c.relative_path = library_files.relative_path AND c.size_bytes = library_files.size_bytes "
    "AND c.mtime_ns = library_files.mtime_ns) AS lossless, "
    "(SELECT c.codec FROM lossless_checks c WHERE c.root_path = library_files.root_path "
    "AND c.relative_path = library_files.relative_path AND c.size_bytes = library_files.size_bytes "
    "AND c.mtime_ns = library_files.mtime_ns AND c.verdict = 'transcode') AS lossless_from"
)


def _search(root: Path | str, query: str, limit: int, track_from_row, *, wait_ms: int,
            convert_rows=None) -> list[dict] | None:
    """Match every word across the artist, title, album and path of each file.

    `convert_rows(conn, rows)`, when given, turns the lot into tracks on the same
    connection, for a conversion that has more to look up.
    """
    words = [w for w in (query or "").split() if w][:8]
    if not words:
        return []
    if not init_index():
        return None
    try:
        target = str(root)
        clauses = []
        params: list = [target]
        for word in words:
            pattern = f"%{_like_escape(word)}%"
            clauses.append(
                "(artist LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\' "
                "OR album LIKE ? ESCAPE '\\' OR relative_path LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern] * 4)
        params.append(int(limit))
        with index_conn(read_only=True, wait_ms=wait_ms) as conn:
            if not _root_is_published(conn, target):
                return None
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"""SELECT {_PLAYER_COLUMNS}
                    FROM library_files
                    WHERE root_path = ? AND {' AND '.join(clauses)}
                    ORDER BY artist COLLATE NOCASE, album COLLATE NOCASE, title COLLATE NOCASE
                    LIMIT ?""",
                params,
            ).fetchall()
            if convert_rows is not None:
                return convert_rows(conn, rows)
        return [track_from_row(row) for row in rows]
    except Exception as exc:
        print(f"Library index search failed: {exc}")
        return None


def search_files(root: Path | str, query: str, limit: int = 50, *, wait_ms: int = 0) -> list[dict] | None:
    """Matching files for the M3U editor and its missing-track picker, or None."""
    def picker_track(row):
        return {
            "path": str(Path(root) / row["relative_path"]),
            "relative_path": row["relative_path"],
            "artist": row["artist"],
            "title": row["title"],
            "album": row["album"],
            "codec": row["codec"],
            "duration": float(row["duration"] or 0.0),
        }

    return _search(root, query, limit, picker_track, wait_ms=wait_ms)


# A dash standing on its own between spaces: hyphen, en dash, or em dash.
_LONE_DASHES = {"-", "\u2013", "\u2014"}


def search_tracks(root: Path | str, query: str, limit: int = 50) -> list[dict] | None:
    """Matching player tracks, with tags and bitrate read in the search itself.

    The dash people type between artist and title ("Portishead - Glory Box") is
    dropped first: as a required word it hid every track with no hyphen in its
    tags or path. Hyphens inside a word (Jay-Z) and punctuation-only names (!!!)
    still count.
    """
    query = " ".join(w for w in (query or "").split() if w not in _LONE_DASHES)
    return _search(root, query, limit, _player_track, wait_ms=PLAYER_WAIT_MS,
                   convert_rows=lambda conn, rows: _player_tracks(root, rows, conn=conn))


def describe_files(paths) -> dict[str, dict]:
    """Artist, title, album and duration for each path the index holds.

    Keyed by the path string given. Display only, so unlike `probe_hints` it
    does not insist the file is unchanged since it was read: a playlist row
    showing last week's tags beats one showing a bare filename. Paths the index
    has never seen are simply absent, and an unavailable index is an empty dict.
    """
    found: dict[str, dict] = {}
    try:
        if not init_index():
            return found
        roots = _indexed_roots_ready()
        if not roots:
            return found
        with index_conn(read_only=True) as conn:
            conn.row_factory = sqlite3.Row
            for path in paths:
                owner = _owning_root(roots, str(path))
                rel = _relative_to(owner, path) if owner else None
                if rel is None:
                    continue
                row = conn.execute(
                    "SELECT artist, title, album, duration FROM library_files "
                    "WHERE root_path = ? AND relative_path = ?",
                    (owner, rel),
                ).fetchone()
                if row:
                    found[str(path)] = {
                        "artist": row["artist"],
                        "title": row["title"],
                        "album": row["album"],
                        "duration": float(row["duration"] or 0.0),
                    }
    except Exception as exc:
        print(f"Library index could not describe playlist files: {exc}")
    return found


def _probe_shaped(row) -> dict:
    """One indexed row wearing `probe_file`'s clothes.

    Deliberately not every key `probe_file` returns: the index has never stored
    sample rate, bit depth or channels because nothing that reads it has ever
    asked for them. Anybody who needs those wants a real probe, and should say
    so by calling one.

    The numeric coercions are fidelity, not fudging. `probe_file` hands back
    integers and floats here rather than None, so a hint that returned NULL
    would be a subtly different shape for callers to trip over later.
    """
    return {
        "artist": row["artist"],
        "title": row["title"],
        "album": row["album"],
        "codec": row["codec"],
        "bitrate_kbps": int(row["bitrate_kbps"] or 0),
        "duration": float(row["duration"] or 0.0),
        "source": row["source"],
        "source_quality": row["source_quality"],
        "source_codec": row["source_codec"],
        "source_bitrate_kbps": int(row["source_bitrate_kbps"] or 0),
        "file_id": row["file_id"],
    }


def _hint_reader(conn, roots: list[str]):
    """Build the per-file lookup used by `probe_hints`."""

    def hint(path, st):
        try:
            owner = _owning_root(roots, str(path))
            if owner is None:
                return None
            rel = _relative_to(owner, path)
            if rel is None:
                return None
            row = conn.execute(_HINT_SQL, (owner, rel)).fetchone()
            if row is None:
                return None
            # The same fingerprint the reconciliation itself trusts, and a
            # stricter one than the callers' own caches use: nanoseconds, not
            # whole seconds. A file that has moved on since the last pass simply
            # gets no answer, and the caller opens it exactly as it always did.
            if row["size_bytes"] != st.st_size or row["mtime_ns"] != st.st_mtime_ns:
                return None
            return _probe_shaped(row)
        except Exception:
            return None

    return hint


@contextmanager
def probe_hints():
    """One held-open reader answering "do I really need to open this file?".

    Yields a callable `hint(path, stat)` returning a probe-shaped dict, or None
    meaning "no idea, open it yourself". None is always a safe answer, so a
    missing, locked or half-migrated index costs the caller nothing but the
    speed it had before.

    This is the negative cache finally being spent. On a real library 98% of the
    files are not ours (19,874 of 20,371 on Karl's) and can never become upgrade
    candidates, yet every scan opened all the ones in its scope to rediscover
    that, at roughly 24 ms a file over SMB, to learn nothing whatsoever. For the
    upgrade scan that was 1,287 of the 1,673 files it walks, and 31.4 of the
    33.6 seconds it took.

    The connection is opened once and reused, because at twenty thousand files a
    connection per lookup would have quietly eaten a good chunk of the winnings.
    The lookups themselves are read-only, so they cannot wait behind anybody's
    lock; unlike the download path this will happily create the database on a
    fresh install first, because background housekeeping can afford to.

    A returned dict with `codec` None is how the index records "mutagen could not
    read this one either". The row exists precisely so that nobody tries again.
    """
    def unavailable(path, st):
        return None

    hint = unavailable
    with ExitStack() as stack:
        try:
            if init_index():
                conn = stack.enter_context(index_conn(read_only=True))
                conn.row_factory = sqlite3.Row
                if conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                    roots = [
                        r[0] for r in conn.execute(
                            "SELECT root_path FROM library_roots "
                            "WHERE last_complete_scan_at IS NOT NULL"
                        ).fetchall()
                    ]
                    if roots:
                        hint = _hint_reader(conn, sorted(roots, key=len, reverse=True))
        except Exception:
            hint = unavailable
        yield hint


def paths_under(directory: Path | str) -> list[Path] | None:
    """Every indexed audio file beneath a directory, or None if we cannot say.

    None means "walk it yourself": no index, no completed scan, or a directory
    that sits outside every root we hold. An empty list is therefore always an
    honest "that folder has no audio in it", never a shrug, which matters
    because the caller creates database rows from what comes back.
    """
    if not init_index():
        return None
    try:
        roots = _indexed_roots_ready()
        if not roots:
            return None
        target = str(directory)
        owner = _owning_root(roots, target)
        if owner is None:
            return None
        rel = _relative_to(owner, target)
        with index_conn() as conn:
            if rel is None or rel == ".":
                rows = conn.execute(
                    "SELECT relative_path FROM library_files WHERE root_path = ?",
                    (owner,),
                ).fetchall()
            else:
                start, end = _prefix_range(rel)
                rows = conn.execute(
                    "SELECT relative_path FROM library_files WHERE root_path = ? "
                    "AND relative_path >= ? AND relative_path < ?",
                    (owner, start, end),
                ).fetchall()
        base = Path(owner)
        return [base / row[0] for row in rows]
    except Exception as exc:
        print(f"Library index path listing failed, falling back to a walk: {exc}")
        return None


def track_rev(size_bytes: int | None, mtime_ns: int | None) -> str:
    """A short fingerprint of a file's size and mtime, as the index last saw them.

    The native player keeps it with each saved copy, so it can tell when the
    file behind a copy has been retagged or re-encoded since. Opaque on
    purpose: the player only ever compares two for equality. Empty when the
    index does not know (a row marked stale, waiting for its tags to be read
    again), which the player takes as "cannot say", not as "changed".
    """
    if size_bytes is None or mtime_ns is None or mtime_ns < 0:
        return ""
    return hashlib.blake2s(f"{size_bytes}:{mtime_ns}".encode(), digest_size=6).hexdigest()


def _player_track(row) -> dict:
    """One indexed row as the player wants it: a path beneath the root, tags, and its rev."""
    return {
        "path": row["relative_path"],
        "artist": row["artist"] or "",
        "title": row["title"] or "",
        "album": row["album"] or "",
        "duration": float(row["duration"] or 0.0),
        "codec": row["codec"] or "",
        "bitrate_kbps": row["bitrate_kbps"],
        "rev": track_rev(row["size_bytes"], row["mtime_ns"]),
        "track_no": row["track_no"],
        "disc_no": row["disc_no"],
        "album_artist": row["album_artist"] or "",
        "year": row["year"],
        "original_year": row["original_year"],
        "sample_rate_hz": row["sample_rate_hz"],
        "bits_per_sample": row["bits_per_sample"],
        "channels": row["channels"],
        "lossless": row["lossless"],
        # The lossy codec a probable transcode came from, when the check could tell.
        "lossless_from": row["lossless_from"] if row["lossless_from"] != "lossy" else None,
        "better": None,
    }


# Lossless codecs, for ranking copies of a song (as player_transcode has them).
_LOSSLESS_CODECS = {"alac", "flac", "wav", "aiff", "ape", "wavpack"}
# Two files are one song only if their lengths agree this closely: a radio edit
# or an extended mix shares the artist and title but is not the same recording.
_SAME_SONG_SECONDS = 2.0


def _copy_rank(row) -> tuple:
    """How good one copy of a song is, best highest.

    Lossless the lossless check calls genuine (or probably so) first, hi-res
    before CD quality; then lossless nobody has checked, by resolution; then
    lossless the check finds suspicious; then lossy, by bitrate; and last, a
    probable transcode, which is lossy audio in a lossless coat and loses to the
    honest lossy file it was made from. Padded hi-res is 16-bit underneath, so it
    ranks as what it really is.
    """
    codec = (row["codec"] or "").lower()
    verdict = row["lossless"]
    bits = row["bits_per_sample"] or 16
    rate = row["sample_rate_hz"] or 44100
    if codec not in _LOSSLESS_CODECS:
        return (2, row["bitrate_kbps"] or 0, 0)
    if verdict == "transcode":
        return (1, 0, 0)
    if verdict == "padded":
        return (5, 16, 44100)
    if verdict in ("genuine", "probably_genuine"):
        return (5, bits, rate)
    if verdict == "suspicious":
        return (3, bits, rate)
    return (4, bits, rate)


def _same_song(a, b) -> bool:
    """Same artist and title (version brackets and all), near enough the same
    length, and no MusicBrainz recording IDs that say otherwise."""
    if a["relative_path"] == b["relative_path"] or not a["artist_key"] or not a["title_key"]:
        return False
    if (a["artist_key"], a["title_key"]) != (b["artist_key"], b["title_key"]):
        return False
    if abs(float(a["duration"] or 0.0) - float(b["duration"] or 0.0)) > _SAME_SONG_SECONDS:
        return False
    return not (a["recording_mbid"] and b["recording_mbid"] and a["recording_mbid"] != b["recording_mbid"])


def _player_tracks(root: Path | str, rows, conn=None) -> list[dict]:
    """Player tracks for these rows, each with `better`: the best other copy of
    the same song the library holds, when one outranks it, else None.

    The player plays the better copy in its place, wherever the track was found.
    One indexed query per distinct artist and title, on `conn` if given. If the
    index cannot answer, the tracks come back without better copies rather than
    not at all.
    """
    tracks = [_player_track(row) for row in rows]
    pairs = {(row["artist_key"], row["title_key"]) for row in rows if row["artist_key"] and row["title_key"]}

    def lookup(db) -> dict[tuple[str, str], list]:
        db.row_factory = sqlite3.Row
        return {
            pair: db.execute(
                f"SELECT {_PLAYER_COLUMNS} FROM library_files "
                "WHERE root_path = ? AND artist_key = ? AND title_key = ?",
                (str(root), *pair),
            ).fetchall()
            for pair in pairs
        }

    def finish(db) -> None:
        if pairs:
            try:
                copies = lookup(db)
            except Exception as exc:
                print(f"Library index better-copy lookup failed: {exc}")
                copies = {}
            for row, track in zip(rows, tracks):
                others = [other for other in copies.get((row["artist_key"], row["title_key"]), ()) if _same_song(row, other)]
                best = max(others, key=_copy_rank, default=None)
                if best is not None and _copy_rank(best) > _copy_rank(row):
                    track["better"] = _player_track(best)
        _add_loudness(db, root, tracks + [t["better"] for t in tracks if t["better"]])

    try:
        if conn is not None:
            finish(conn)
        else:
            with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as db:
                finish(db)
    except Exception as exc:
        print(f"Library index track extras failed: {exc}")
    return tracks


# Sound analysis readings below this are silence or a failed measurement, not music.
_QUIETEST_REAL = -70.0


def _add_loudness(db, root: Path | str, tracks: list[dict]) -> None:
    """Each track's `loudness` (dB, from sound analysis) and `album_loudness`, the
    power average of the analysed tracks of the same album in the same folder, so
    a player can even out volume by track or by album. Both stay None for a track
    not analysed (or with sound analysis off), and the player leaves it be.
    """
    for track in tracks:
        track.setdefault("loudness", None)
        track.setdefault("album_loudness", None)
    if not tracks:
        return
    try:
        db.row_factory = sqlite3.Row
        root = str(root)
        paths = list({t["path"] for t in tracks})
        loud: dict[str, float] = {}
        for i in range(0, len(paths), 500):
            chunk = paths[i:i + 500]
            placeholders = ",".join("?" * len(chunk))  # one ? per path; the paths are bound
            for row in db.execute(
                "SELECT relative_path, loudness FROM track_sound WHERE root_path = ? "
                f"AND relative_path IN ({placeholders}) AND loudness IS NOT NULL",
                (root, *chunk),
            ):
                loud[row["relative_path"]] = row["loudness"]
        albums: dict[tuple[str, str], float | None] = {}
        for folder, album in {(t["path"].rpartition("/")[0], t["album"]) for t in tracks if t["album"]}:
            prefix = f"{folder}/" if folder else ""
            values = [
                row["loudness"] for row in db.execute(
                    "SELECT lf.relative_path, ts.loudness FROM library_files lf "
                    "JOIN track_sound ts ON ts.root_path = lf.root_path AND ts.relative_path = lf.relative_path "
                    "WHERE lf.root_path = ? AND lf.album = ? AND lf.relative_path >= ? AND lf.relative_path < ? "
                    "AND ts.loudness IS NOT NULL",
                    (root, album, prefix, prefix + "\U0010ffff"),
                )
                if row["relative_path"].rpartition("/")[0] == folder and row["loudness"] > _QUIETEST_REAL
            ]
            albums[(folder, album)] = (
                round(10 * math.log10(sum(10 ** (v / 10) for v in values) / len(values)), 2) if values else None
            )
    except sqlite3.OperationalError:
        return  # no track_sound table: sound analysis has never run here
    for track in tracks:
        value = loud.get(track["path"])
        track["loudness"] = round(value, 2) if value is not None and value > _QUIETEST_REAL else None
        if track["album"]:
            track["album_loudness"] = albums.get((track["path"].rpartition("/")[0], track["album"]))


def _in_album_order(rows) -> list:
    """Rows sorted by path, except that a folder holding one album goes in
    disc and track order.

    "One album" means every file in the folder names the same album and has a
    track number. Anything else (a Singles folder, a playlist folder, an album
    with a stray untagged file) keeps the order its filenames give it, which
    is what the listener sees on disk and so the least surprising answer.
    """
    folders: dict[str, list] = {}
    for row in rows:
        folders.setdefault(row["relative_path"].rpartition("/")[0], []).append(row)
    ordered = []
    for folder in sorted(folders):
        files = folders[folder]
        albums = {(row["album"] or "").casefold() for row in files}
        if len(files) > 1 and len(albums) == 1 and "" not in albums and all(row["track_no"] for row in files):
            files.sort(key=lambda row: (row["disc_no"] or 1, row["track_no"], row["relative_path"]))
        else:
            files.sort(key=lambda row: row["relative_path"])
        ordered.extend(files)
    return ordered


def tracks_under(root: Path | str, folder: str = "") -> list[dict] | None:
    """Every indexed file in `folder` (relative to `root`) and below it, or None.

    The player's folder browser reads this. Sorted by folder, then album order
    where a folder is one album and path order where it is not. None means no finished scan of this root,
    or no index at all, so the caller can say "still indexing" rather than
    "empty", which would be a fib with consequences for someone's evening.
    """
    if not init_index():
        return None
    try:
        target = str(root)
        with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as conn:
            if not _root_is_published(conn, target):
                return None
            conn.row_factory = sqlite3.Row
            if folder:
                start, end = _prefix_range(folder)
                rows = conn.execute(
                    f"SELECT {_PLAYER_COLUMNS} "
                    "FROM library_files WHERE root_path = ? "
                    "AND relative_path >= ? AND relative_path < ?",
                    (target, start, end),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_PLAYER_COLUMNS} "
                    "FROM library_files WHERE root_path = ?",
                    (target,),
                ).fetchall()
        return _player_tracks(target, _in_album_order(rows))
    except Exception as exc:
        print(f"Library index folder listing failed: {exc}")
        return None


def artists(root: Path | str) -> list[dict] | None:
    """Every artist the tags name, with track and album counts, or None.

    Grouped on the normalised artist key the duplicate checks use, so "Blur"
    and "blur" are one row. `key` is what tracks_by_artist() takes back.
    """
    if not init_index():
        return None
    try:
        target = str(root)
        with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as conn:
            if not _root_is_published(conn, target):
                return None
            rows = conn.execute(
                "SELECT artist_key, MAX(artist), COUNT(*), "
                "COUNT(DISTINCT CASE WHEN album != '' THEN lower(album) END) "
                "FROM library_files WHERE root_path = ? AND artist_key IS NOT NULL AND artist_key != '' "
                "GROUP BY artist_key",
                (target,),
            ).fetchall()
        found = [{"key": key, "name": name or key, "tracks": tracks, "albums": albums}
                 for key, name, tracks, albums in rows]
        found.sort(key=lambda a: a["name"].casefold())
        return found
    except Exception as exc:
        print(f"Library index artist listing failed: {exc}")
        return None


def tracks_by_artist(root: Path | str, artist_key: str) -> list[dict] | None:
    """One artist's tracks: albums by name, each in disc and track order, with
    loose tracks (no album tag) last, by title."""
    if not init_index():
        return None
    try:
        target = str(root)
        with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as conn:
            if not _root_is_published(conn, target):
                return None
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"SELECT {_PLAYER_COLUMNS} "
                "FROM library_files WHERE root_path = ? AND artist_key = ?",
                (target, artist_key),
            ).fetchall()
        rows.sort(key=lambda row: (
            not row["album"], (row["album"] or "").casefold(),
            row["disc_no"] or 1, row["track_no"] or 10000,
            (row["title"] or "").casefold(), row["relative_path"],
        ))
        return _player_tracks(target, rows)
    except Exception as exc:
        print(f"Library index artist lookup failed: {exc}")
        return None


# A disc of a multi-disc set filed in a folder of its own ("CD 1", "Disc 02")
# belongs to the folder above it, so the set lists as one album, not two.
_DISC_FOLDER = re.compile(r"(?:cd|disc|disk)[\s._-]*\d{1,2}", re.IGNORECASE)


def _album_folder(relative_path: str) -> str:
    folder = relative_path.rpartition("/")[0]
    parent, _, last = folder.rpartition("/")
    return parent if parent and _DISC_FOLDER.fullmatch(last) else folder


def _album_order(row) -> tuple:
    """Disc, then the disc's own folder (for sets whose discs are untagged), then track."""
    path = row["relative_path"]
    return (row["disc_no"] or 1, path.rpartition("/")[0], row["track_no"] or 10000, path)


# How taggers spell "no single artist" in an album artist tag.
_VARIOUS = {"various artists", "various", "va", "v.a.", "v/a"}
_ALBUM_COLUMNS = (
    "relative_path, artist, artist_key, album, duration, track_no, disc_no, "
    "album_artist, year, original_year, release_mbid, compilation"
)
# An album's tracks, with the release they belong to for telling two releases apart.
_ALBUM_TRACK_COLUMNS = _PLAYER_COLUMNS + ", release_mbid"


def _album_groups(rows) -> dict[tuple[str, str, str], list]:
    """Rows grouped into albums: (folder, album name folded, release ID or "").

    An album is the files in one folder naming the same album. Where those files
    carry two or more different MusicBrainz release IDs, they are that many
    albums (a 1995 and a 2014 "Definitely Maybe" filed side by side); files
    with no ID join the biggest of them. One ID, or none, is one album.
    """
    by_name: dict[tuple[str, str], list] = {}
    for row in rows:
        by_name.setdefault((_album_folder(row["relative_path"]), row["album"].casefold()), []).append(row)
    groups: dict[tuple[str, str, str], list] = {}
    for (folder, name), files in by_name.items():
        releases = Counter(row["release_mbid"] for row in files if row["release_mbid"])
        if len(releases) < 2:
            release = next(iter(releases), "")
            groups[(folder, name, release)] = files
            continue
        biggest = releases.most_common(1)[0][0]
        for row in files:
            groups.setdefault((folder, name, row["release_mbid"] or biggest), []).append(row)
    return groups


def _majority(values) -> tuple[object, int]:
    """The commonest value that is not empty, with its count; (None, 0) if none."""
    counts = Counter(value for value in values if value not in (None, ""))
    return counts.most_common(1)[0] if counts else (None, 0)


def _album_entry(folder: str, release: str, files: list) -> dict:
    """One album as the player lists it.

    The artist is the album artist most of its files name; failing that,
    "Various Artists" when most are flagged as part of a compilation; failing
    that, the track artist most of them name, or "Various Artists" when none
    has a majority. `artist_key` is for /api/player/artist (None for Various).
    `year` is the original release year where the tags give one, else the
    release year, by majority. `cover` is the first track in play order.
    """
    files.sort(key=_album_order)
    half = len(files) / 2
    album_artist, count = _majority(row["album_artist"] for row in files)
    if album_artist and count > half and album_artist.strip().casefold() not in _VARIOUS:
        artist = album_artist
        key = _tag_keys(album_artist, album_artist)[0]
    elif (album_artist and count > half) or sum(1 for row in files if row["compilation"]) > half:
        artist, key = "Various Artists", None
    else:
        key, most = _majority(row["artist_key"] for row in files)
        if key and most > half:
            artist = next(row["artist"] for row in files if row["artist_key"] == key) or key
        else:
            key, artist = None, "Various Artists"
    year, _ = _majority((row["original_year"] or row["year"]) for row in files)
    return {
        "name": files[0]["album"], "artist": artist, "artist_key": key,
        "folder": folder, "release": release, "year": year,
        "tracks": len(files),
        "duration": round(sum(float(row["duration"] or 0.0) for row in files), 1),
        "cover": files[0]["relative_path"],
    }


def albums(root: Path | str) -> list[dict] | None:
    """Every album in the library, sorted by name, or None.

    Grouped by `_album_groups`, so two "Greatest Hits" by different artists
    stay two albums and a compilation stays one; described by `_album_entry`.
    Files with no album tag are on no album.
    """
    if not init_index():
        return None
    try:
        target = str(root)
        with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as conn:
            if not _root_is_published(conn, target):
                return None
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"SELECT {_ALBUM_COLUMNS} "
                "FROM library_files WHERE root_path = ? AND album IS NOT NULL AND album != ''",
                (target,),
            ).fetchall()
        found = [_album_entry(folder, release, files)
                 for (folder, _name, release), files in _album_groups(rows).items()]
        found.sort(key=lambda a: (a["name"].casefold(), a["artist"].casefold(), a["folder"], a["year"] or 0, a["release"]))
        return found
    except Exception as exc:
        print(f"Library index album listing failed: {exc}")
        return None


def album_files(root: Path | str) -> dict[tuple[str, str], list[dict]] | None:
    """Files by (album folder, album name folded), whatever release each names, or None.

    For Incomplete albums, which compares them with the tracklist.
    """
    if not init_index():
        return None
    try:
        target = str(root)
        with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as conn:
            if not _root_is_published(conn, target):
                return None
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT relative_path, artist, title, album, album_artist, track_no, disc_no, "
                "release_mbid, recording_mbid, duration FROM library_files "
                "WHERE root_path = ? AND album IS NOT NULL AND album != '' ORDER BY relative_path",
                (target,),
            ).fetchall()
        found: dict[tuple[str, str], list[dict]] = {}
        for row in rows:
            found.setdefault((_album_folder(row["relative_path"]), row["album"].casefold()), []).append(dict(row))
        return found
    except Exception as exc:
        print(f"Library index album files failed: {exc}")
        return None


def album_tracks(root: Path | str, folder: str, album: str, release: str = "") -> list[dict] | None:
    """One album's tracks in play order, as albums() groups them, or None.

    `release` is the album's `release` from the list: needed only to pick one
    of two albums with the same name in the same folder. Empty when no such
    album is indexed.
    """
    if not init_index():
        return None
    try:
        target = str(root)
        wanted = album.casefold()
        with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as conn:
            if not _root_is_published(conn, target):
                return None
            conn.row_factory = sqlite3.Row
            if folder:
                start, end = _prefix_range(folder)
                rows = conn.execute(
                    f"SELECT {_ALBUM_TRACK_COLUMNS} "
                    "FROM library_files WHERE root_path = ? AND album IS NOT NULL AND album != '' "
                    "AND relative_path >= ? AND relative_path < ?",
                    (target, start, end),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_ALBUM_TRACK_COLUMNS} "
                    "FROM library_files WHERE root_path = ? AND album IS NOT NULL AND album != ''",
                    (target,),
                ).fetchall()
        rows = [row for row in rows
                if row["album"].casefold() == wanted and _album_folder(row["relative_path"]) == folder]
        groups = _album_groups(rows)
        if release:
            rows = groups.get((folder, wanted, release.strip().lower()), [])
        elif len(groups) == 1:
            rows = next(iter(groups.values()))
        else:
            # Asked without a release for a name that is two albums: the biggest, as the old list showed one.
            rows = max(groups.values(), key=len, default=[])
        rows = sorted(rows, key=_album_order)
        return _player_tracks(target, rows)
    except Exception as exc:
        print(f"Library index album lookup failed: {exc}")
        return None


def tracks_by_path(root: Path | str, relative_paths, *, better: bool = False) -> dict[str, dict]:
    """The indexed tracks among these paths (relative to `root`), keyed by path.

    Paths the index does not hold are simply absent, which is the point: the
    player streams only what is in here. An unavailable index is an empty dict.
    With `better`, each track names its better copy, as player listings do
    (see _player_tracks); off by default, since most callers only want to know
    the file is there.
    """
    return _tracks_by_path(root, relative_paths, published_only=False, better=better) or {}


def playlist_paths(root: Path | str) -> list[str]:
    """Every playlist file the last complete pass found under `root`, relative to it.

    As of that pass: one added since turns up after the next, one deleted since is
    still named until then, so check the disk before trusting a name. An
    unavailable index is an empty list.
    """
    try:
        if not init_index():
            return []
        with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as conn:
            return [row[0] for row in conn.execute(
                "SELECT relative_path FROM library_playlists WHERE root_path = ? ORDER BY relative_path",
                (str(root),),
            )]
    except Exception as exc:
        print(f"Library index playlist lookup failed: {exc}")
        return []


def groups_by_path(root: Path | str, relative_paths) -> dict[str, tuple[str, str]]:
    """(artist_key, album) of the indexed files among these paths, keyed by path.

    What "which album is this in" is judged on: the tags the index holds, not
    the folder names. Paths the index does not hold are absent; an unavailable
    index is an empty dict. Missing tags come back as "".
    """
    found: dict[str, tuple[str, str]] = {}
    try:
        if not init_index():
            return found
        target = str(root)
        with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as conn:
            for rel in relative_paths:
                row = conn.execute(
                    "SELECT artist_key, album FROM library_files WHERE root_path = ? AND relative_path = ?",
                    (target, rel),
                ).fetchone()
                if row:
                    found[rel] = (row[0] or "", row[1] or "")
    except Exception as exc:
        print(f"Library index group lookup failed: {exc}")
    return found


def published_tracks_by_path(root: Path | str, relative_paths) -> dict[str, dict] | None:
    """As tracks_by_path(), but None unless the answer can be trusted for absence.

    The native player asks this whether its saved copies are still in the
    library. "Not here" has to mean the file has gone, so a root with no
    finished scan, or an index that could not answer just now, is None
    rather than an empty dict that would read as "every one of them vanished".
    """
    return _tracks_by_path(root, relative_paths, published_only=True)


def _tracks_by_path(root: Path | str, relative_paths, *, published_only: bool,
                    better: bool = False) -> dict[str, dict] | None:
    found: dict[str, dict] = {}
    rows: dict[str, sqlite3.Row] = {}
    try:
        if not init_index():
            return None
        target = str(root)
        with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as conn:
            if published_only:
                # Judge every path against the same snapshot as the published-root check.
                conn.execute("BEGIN")
                if not _root_is_published(conn, target):
                    return None
            conn.row_factory = sqlite3.Row
            for rel in relative_paths:
                row = conn.execute(
                    f"SELECT {_PLAYER_COLUMNS} "
                    "FROM library_files WHERE root_path = ? AND relative_path = ?",
                    (target, rel),
                ).fetchone()
                if row:
                    rows[rel] = row
        if better:
            tracks = _player_tracks(root, list(rows.values()))
        else:
            tracks = [_player_track(row) for row in rows.values()]
            try:
                with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as db:
                    _add_loudness(db, root, tracks)
            except Exception as exc:
                print(f"Library index loudness lookup failed: {exc}")
        found.update(zip(rows, tracks))
    except Exception as exc:
        print(f"Library index track lookup failed: {exc}")
        if published_only:
            return None
    return found


def indexed_files(root: Path | str) -> list[dict] | None:
    """Every row the index holds for a root, as dicts, or None if we cannot say.

    The health scan builds its whole report from this instead of opening twenty
    thousand files. None means no finished scan of this root, or no index at
    all, so the caller can say "not yet" rather than publish an empty library.
    """
    if not init_index():
        return None
    try:
        target = str(root)
        if target not in _indexed_roots_ready():
            return None
        with index_conn(read_only=True) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"SELECT relative_path, size_bytes, mtime_ns, {', '.join(_PARSED_COLUMNS)} "
                "FROM library_files WHERE root_path = ? ORDER BY relative_path",
                (target,),
            ).fetchall()
        return [dict(row) for row in rows]
    except Exception as exc:
        print(f"Library index could not list {root}: {exc}")
        return None


# What taggers put in the genre box when they have nothing to say. "music" and
# "other" are the two Karl's library is full of; the rest are their cousins.
_JUNK_GENRES = frozenset({
    "music", "other", "unknown", "misc", "miscellaneous", "none", "n/a", "na",
    "genre", "various", "unclassifiable", "undefined", "blank",
})


_BARE_NUMBER_RE = re.compile(r"^\(?\d+\)?$")


def genre_terms(text: str | None) -> list[str]:
    """A raw genre tag as a clean list of lower-case terms, for ranking to weigh.

    Splits on ";", ",", and "/", lower-cases, collapses stray whitespace, and
    drops junk ("Music", "Other") and bare numbers (an ID3v1 index nobody
    expanded). Order is kept and repeats are not. "Trip Hop; Electronic, Rock"
    gives ["trip hop", "electronic", "rock"].

    Splitting on "/" turns "Rap/Hip Hop" into two terms, which is what a shared
    "hip hop" should be worth, and costs "R&B/Soul" its pairing, which nobody
    was ranking on anyway. Pure and cheap: it is applied at ranking time, so a
    change to these rules never needs a re-read of the library.
    """
    terms: list[str] = []
    for part in re.split(r"[;,/]", text or ""):
        term = " ".join(part.lower().split())
        if term and term not in _JUNK_GENRES and not _BARE_NUMBER_RE.match(term) and term not in terms:
            terms.append(term)
    return terms


def sound_tags(root: Path | str) -> dict[str, dict] | None:
    """What "Songs like this one" can rank on, for every file under `root`, or None.

    Keyed by path relative to the root. Each value holds `genre_terms` (a list,
    see genre_terms), `bpm` (the tempo tag, or None), `mbid` (the MusicBrainz
    recording ID, or None), `artist_key` and `title_key` (the duplicate checks'
    identities, or None), and `duration` in seconds. One query for the whole
    root, because ranking asks about every track at once and a query per file
    would be a poor way to spend twenty thousand round trips.

    None means the index cannot answer (no finished scan of this root, or no
    index at all), so the caller can fall back rather than rank an empty library.
    Rows not yet re-read since schema 6 simply have no genre, tempo, or ID.
    """
    if not init_index():
        return None
    try:
        target = str(root)
        if target not in _indexed_roots_ready():
            return None
        with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT relative_path, genre, bpm_tag, recording_mbid, artist_key, title_key, duration "
                "FROM library_files WHERE root_path = ?",
                (target,),
            ).fetchall()
        return {
            row["relative_path"]: {
                "genre_terms": genre_terms(row["genre"]),
                "bpm": row["bpm_tag"],
                "mbid": row["recording_mbid"],
                "artist_key": row["artist_key"],
                "title_key": row["title_key"],
                "duration": float(row["duration"] or 0.0),
            }
            for row in rows
        }
    except Exception as exc:
        print(f"Library index sound tags failed: {exc}")
        return None


def reconcile_in_progress(root: Path | str) -> bool:
    """Whether a reconciliation of this root is running right now."""
    with _scan_state_lock:
        return str(root) in _scans_running


def player_root_state(root: Path | str) -> dict:
    """Why the index might not be able to answer for this root, and how far along it is.

    For the player, which used to say "still being built" whatever the actual
    reason was, including a scan that failed a fortnight ago and a database
    that was merely busy. `state` is one of:

    - ready: a complete scan is published. If a lookup still came back empty-
      handed, that lookup failed (busy, locked, broken), which the caller says.
    - building: a scan of this root is running now; `files` is rows so far.
    - failed: no complete scan, and the last attempt left an error.
    - waiting: never scanned, and nothing scanning it yet.
    - unavailable: the index itself cannot be opened or read.

    Never raises.
    """
    target = str(root)
    try:
        if not init_index():
            return {"state": "unavailable", "files": 0}
        with index_conn(read_only=True, wait_ms=PLAYER_WAIT_MS) as conn:
            row = conn.execute(
                "SELECT last_complete_scan_at, last_error FROM library_roots WHERE root_path = ?",
                (target,),
            ).fetchone()
            files = int(conn.execute(
                "SELECT COUNT(*) FROM library_files WHERE root_path = ?", (target,)
            ).fetchone()[0])
    except Exception as exc:
        print(f"Library index state lookup failed for {target}: {exc}")
        return {"state": "unavailable", "files": 0}
    if row and row[0]:
        state = "ready"
    elif reconcile_in_progress(target):
        state = "building"
    elif row and row[1]:
        state = "failed"
    else:
        state = "waiting"
    return {"state": state, "files": files}


def start_first_scan(root: Path | str) -> bool:
    """Scan a root nobody has scanned yet, now, because someone is waiting on it.

    Otherwise a new account's own music folder, or one whose first scan never
    ran, waits for the next daily pass: up to 24 hours of "still being built".
    Only for a root in the `waiting` state, and at most once every ten minutes
    per root, so a folder that cannot be scanned is not retried per request.
    The start-up delay exists to keep the first pass off the mount while the
    upgrade scan settles; someone actually looking at the player is worth that,
    and reconcile() still refuses a library that is not the one it was.
    True means a scan was started.
    """
    target = str(root)
    if player_root_state(target)["state"] != "waiting":
        return False
    now = time.monotonic()
    with _scan_state_lock:
        if target in _scans_running:
            return False
        asked = _first_scans_asked.get(target)
        if asked is not None and now - asked < _FIRST_SCAN_RETRY_SECONDS:
            return False
        _first_scans_asked[target] = now
    try:
        threading.Thread(target=_first_scan, args=(target,), daemon=True,
                         name="library-index-first-scan").start()
    except RuntimeError as exc:
        print(f"Library index: could not start the first scan of {target}: {exc}")
        return False
    return True


def _first_scan(root: str) -> None:
    if player_root_state(root)["state"] != "waiting":
        return
    summary = reconcile(root)
    if summary["error"]:
        print(f"Library index: first scan of {root}: {summary['error']}")
        # reconcile() turns some roots away before it starts (not a directory,
        # not the library it was) without writing anything down, which would
        # leave the player saying "waiting" for ever. Say "failed" instead,
        # unless another scan got there first and is running or has finished.
        if not summary["ran"] and player_root_state(root)["state"] == "waiting":
            _record_failure(root, summary["error"])
    elif summary["ran"]:
        print(f"Library index: first scan of {root}: {summary['walked']} files")


def file_count(root: Path | str) -> int:
    """Rows held for a root. Diagnostics and tests."""
    if not init_index():
        return 0
    try:
        with index_conn() as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM library_files WHERE root_path = ?", (str(root),)
                ).fetchone()[0]
            )
    except Exception:
        return 0


# =============================================================================
# Reconciliation
# =============================================================================

def _row_values(info: dict | None) -> tuple:
    """The parsed columns, in `_PARSED_COLUMNS` order, from one probe result.

    `info is None` means mutagen could not read the file. That still earns a
    row: remembering "this one is not worth opening" is the entire point of the
    negative cache, and a file we cannot parse is the clearest case of it.
    """
    if info is None:
        return (None,) * len(_PARSED_COLUMNS)
    artist = info.get("artist")
    title = info.get("title")
    artist_key, title_key = _tag_keys(artist, title)
    return (
        artist, title, artist_key, title_key, info.get("album"), info.get("codec"),
        info.get("bitrate_kbps"), info.get("duration"), info.get("source"),
        info.get("source_quality"), info.get("source_codec"),
        info.get("source_bitrate_kbps"), info.get("file_id"),
        info.get("track_no"), info.get("disc_no"),
        info.get("genre"), info.get("bpm_tag"), info.get("recording_mbid"),
        info.get("embedded_lyrics"),
        info.get("album_artist"), info.get("year"), info.get("original_year"),
        info.get("release_mbid"), None if info.get("compilation") is None else int(bool(info.get("compilation"))),
        info.get("sample_rate_hz") or None, info.get("bits_per_sample") or None, info.get("channels") or None,
    )


_UPSERT = f"""
INSERT INTO library_files
    (root_path, relative_path, size_bytes, mtime_ns, dev, ino,
     {', '.join(_PARSED_COLUMNS)}, indexed_at)
VALUES ({', '.join('?' * (6 + len(_PARSED_COLUMNS) + 1))})
ON CONFLICT(root_path, relative_path) DO UPDATE SET
    size_bytes = excluded.size_bytes,
    mtime_ns = excluded.mtime_ns,
    dev = excluded.dev,
    ino = excluded.ino,
    {', '.join(f'{c} = excluded.{c}' for c in _PARSED_COLUMNS)},
    indexed_at = excluded.indexed_at
"""


# Callbacks told the root's path each time a reconciliation of it finishes
# cleanly. Registered once at start-up (app.py), so the unit tests, which call
# reconcile() a few hundred times, do not each set a background thread off.
_pass_listeners: list = []


def add_pass_listener(listener) -> None:
    """Have `listener(root)` called after every clean reconciliation. Must not block."""
    if listener not in _pass_listeners:
        _pass_listeners.append(listener)


def _tell_pass_listeners(root: str) -> None:
    for listener in list(_pass_listeners):
        try:
            listener(root)
        except Exception as exc:
            print(f"Library index: a pass listener failed for {root}: {exc}")


def reconcile(root: Path | str, *, walker=None, probe=None) -> dict:
    """Bring one library root's index back in line with what is on disk.

    Returns a summary dict. Never raises; a failure is reported in `error` and
    leaves every previously published row exactly where it was.
    """
    summary = {
        "root": str(root), "walked": 0, "unchanged": 0, "renamed": 0, "probed": 0,
        "deleted": 0, "delete_skipped": False, "ran": False, "error": None,
    }
    if not init_index():
        summary["error"] = "index unavailable"
        return summary

    root_str = str(root)
    try:
        if not Path(root_str).is_dir():
            summary["error"] = f"root is not a directory: {root_str}"
            return summary
    except OSError as exc:
        summary["error"] = f"root unavailable: {exc}"
        return summary
    problem = library_problem()
    if problem and Path(problem["path"]) == Path(root_str):
        summary["error"] = "skipped: the music library is not the one it was"
        return summary

    with _scan_state_lock:
        if root_str in _scans_running:
            summary["error"] = "a reconciliation is already running for this root"
            return summary
        _scans_running.add(root_str)
    try:
        summary["ran"] = True
        finished = _reconcile_locked(root_str, summary, walker=walker, probe=probe)
        if not finished["error"]:
            _tell_pass_listeners(root_str)
        return finished
    except Exception as exc:
        summary["error"] = str(exc)
        _record_failure(root_str, str(exc))
        print(f"Library index reconciliation failed for {root_str}: {exc}")
        return summary
    finally:
        with _scan_state_lock:
            _scans_running.discard(root_str)


def _reconcile_locked(root: str, summary: dict, *, walker=None, probe=None) -> dict:
    walk = walker or functools.partial(
        iter_library_audio_files, extensions=[*LIBRARY_AUDIO_EXTENSIONS, *PLAYLIST_EXTENSIONS],
    )
    probe_fn = probe or probe_file
    started = _now()

    with index_conn() as conn:
        conn.row_factory = sqlite3.Row
        existing = {
            r["relative_path"]: r
            for r in conn.execute(
                "SELECT * FROM library_files WHERE root_path = ?", (root,)
            ).fetchall()
        }
        previous = conn.execute(
            "SELECT file_count FROM library_roots WHERE root_path = ?", (root,)
        ).fetchone()
        previous_count = int(previous["file_count"]) if previous else 0

    # Fingerprint index for rename detection: an organiser that moved a file
    # without touching it leaves size and mtime exactly where they were.
    by_fingerprint: dict[tuple[int, int], list[str]] = {}
    for rel, row in existing.items():
        by_fingerprint.setdefault((row["size_bytes"], row["mtime_ns"]), []).append(rel)

    upserts: list[tuple] = []
    seen: set[str] = set()
    playlists: list[str] = []
    # Orphan rows already claimed by a rename. Kept separate from `seen`, which
    # means "still on disk at this path": a claimed orphan is neither, and it
    # still needs pruning at the end.
    consumed: set[str] = set()

    def flush():
        if not upserts:
            return
        with index_conn() as conn:
            conn.executemany(_UPSERT, upserts)
            conn.commit()
        upserts.clear()

    # Progress reporting, so a twenty minute cold build is distinguishable from
    # a twenty minute hang. Borrowed from Michael Strong's persistent-library-index
    # branch, which had the good manners to say something while it worked.
    last_progress = time.monotonic()

    for entry in walk(Path(root), strict=True):
        path, st = entry.path, entry.stat
        rel = _relative_to(root, path)
        if rel is None:
            continue
        if path.suffix.lower() in PLAYLIST_EXTENSIONS:
            playlists.append(rel)
            continue
        summary["walked"] += 1
        seen.add(rel)
        cached = existing.get(rel)

        if (
            cached is not None
            and cached["size_bytes"] == st.st_size
            and cached["mtime_ns"] == st.st_mtime_ns
        ):
            # Nothing to say and nobody to say it to. A row that still matches
            # the disk needs no write: the prune below works from `seen`, which
            # is already in hand, so recording "still here" 20,000 times would
            # be 20,000 writes nothing ever reads.
            summary["unchanged"] += 1
        else:
            parsed = None
            if cached is None:
                parsed = _rename_of(root, existing, by_fingerprint, seen, consumed, st)
            if parsed is not None:
                summary["renamed"] += 1
            else:
                parsed = _row_values(probe_fn(path))
                summary["probed"] += 1
            upserts.append(
                (root, rel, st.st_size, st.st_mtime_ns,
             _signed64(st.st_dev), _signed64(st.st_ino))
                + tuple(parsed) + (started,)
            )

        if len(upserts) >= LIBRARY_INDEX_WRITE_BATCH:
            flush()

        now = time.monotonic()
        if now - last_progress >= LIBRARY_INDEX_PROGRESS_SECONDS:
            last_progress = now
            print(
                f"Library index: {root}: {summary['walked']} files seen, "
                f"{summary['probed']} read, {summary['renamed']} moved, "
                f"{summary['unchanged']} unchanged so far",
                flush=True,
            )

    flush()

    # The delete guard. Everything above degrades to "slower than it could be";
    # this is the one step that can quietly leave the user without an index.
    stale = [rel for rel in existing if rel not in seen]
    floor = previous_count * LIBRARY_INDEX_DELETE_FLOOR
    if stale and previous_count > 0 and summary["walked"] < floor:
        summary["delete_skipped"] = True
        message = (
            f"refused to prune {len(stale)} rows: the walk saw {summary['walked']} "
            f"files where the last complete scan saw {previous_count}. The index is "
            f"unchanged; check the mount."
        )
        print(f"Library index: {message}")
        _record_failure(root, message, attempted_at=started)
        return summary

    if stale:
        with index_conn() as conn:
            conn.executemany(
                "DELETE FROM library_files WHERE root_path = ? AND relative_path = ?",
                [(root, rel) for rel in stale],
            )
            conn.commit()
        summary["deleted"] = len(stale)

    with index_conn() as conn:
        conn.execute("DELETE FROM library_playlists WHERE root_path = ?", (root,))
        conn.executemany(
            "INSERT OR IGNORE INTO library_playlists (root_path, relative_path) VALUES (?, ?)",
            [(root, rel) for rel in playlists],
        )
        conn.execute(
            """INSERT INTO library_roots
                   (root_path, last_complete_scan_at, last_attempt_at, last_error, file_count)
               VALUES (?, ?, ?, NULL, ?)
               ON CONFLICT(root_path) DO UPDATE SET
                   last_complete_scan_at = excluded.last_complete_scan_at,
                   last_attempt_at = excluded.last_attempt_at,
                   last_error = NULL,
                   file_count = excluded.file_count""",
            (root, _now(), started, summary["walked"]),
        )
        conn.commit()
    return summary


def _rename_of(root, existing, by_fingerprint, seen, consumed, st) -> tuple | None:
    """Parsed columns inherited from a file that merely moved, if this is one.

    A new path whose size and mtime match a row whose own file has since
    vanished is an organiser's rename, not a new file, so its tags are already
    known and there is nothing to open. Confirming the old path really is gone
    costs one stat, only ever on a genuinely new path, and it is what stops two
    coincidentally identical files swapping identities.
    """
    for candidate in by_fingerprint.get((st.st_size, st.st_mtime_ns), []):
        if candidate in seen or candidate in consumed:
            continue
        try:
            if (Path(root) / candidate).exists():
                continue
        except OSError:
            continue
        consumed.add(candidate)
        row = existing[candidate]
        return tuple(row[column] for column in _PARSED_COLUMNS)
    return None


def _record_failure(root: str, message: str, attempted_at: str | None = None) -> None:
    """Note that a pass did not publish. Published rows are left alone."""
    try:
        with index_conn() as conn:
            conn.execute(
                """INSERT INTO library_roots (root_path, last_attempt_at, last_error)
                   VALUES (?, ?, ?)
                   ON CONFLICT(root_path) DO UPDATE SET
                       last_attempt_at = excluded.last_attempt_at,
                       last_error = excluded.last_error""",
                (root, attempted_at or _now(), message[:500]),
            )
            conn.commit()
    except Exception:
        pass


# =============================================================================
# Hooks. Called the moment we move one of our own files, so the index does not
# spend a day believing yesterday's arrangement.
# =============================================================================

def _indexable(rel: str) -> bool:
    """Whether the walker would ever hand us this file.

    Not everything a completed job points at is audio. A watched playlist records
    its .m3u as the job's final path, and the download plumbing shuffles .lrc
    sidecars about with the same helpers as the music. The index holds rows for
    audio, so anything else is declined here rather than at every call site.

    The directory check is for libraries with a bin inside the share: MusicGrabber
    keeps its own trash and quarantine under /data, but Synology, QNAP and Windows
    all park deletions in a hidden folder within the share itself, and the walker
    skips those. A row for a file no scan will ever see again is a row the next
    reconciliation would only delete.

    Judged on the root-relative path deliberately. A share mounted beneath
    something like /mnt/@recycle is nobody's business but the mount's.
    """
    path = Path(rel)
    if path.suffix.lower() not in LIBRARY_AUDIO_EXTENSIONS:
        return False
    return not path_has_excluded_scan_dir(path)


def index_file(path: Path | str) -> bool:
    """Index one file immediately, so our own downloads do not wait for a scan.

    True means the index now describes this file, which includes the case where
    it already did and nothing needed reading. False means it does not, and the
    daily reconciliation will sort it out: no root owns the path, the path is not
    something a scan would ever yield, or the index is simply unavailable.
    """
    if not init_index():
        return False
    try:
        root = _owning_root(_known_roots(), str(path))
        if root is None:
            return False
        rel = _relative_to(root, path)
        if rel is None or not _indexable(rel):
            return False
        st = os.stat(path)
        with index_conn() as conn:
            known = conn.execute(
                "SELECT size_bytes, mtime_ns FROM library_files "
                "WHERE root_path = ? AND relative_path = ?",
                (root, rel),
            ).fetchone()
        # The same fingerprint gate the reconciliation and the upgrade hint both
        # use. A download that turned out to be a duplicate still records a
        # completed job, and reopening a file we already hold current facts about
        # would be exactly the work this whole index exists to stop; a bulk import
        # of mostly-owned tracks would pay 24ms a piece over SMB for nothing.
        # Anything that genuinely changed the file moves one of these two numbers,
        # and callers that changed a file on purpose remove the row first.
        if known and known[0] == st.st_size and known[1] == st.st_mtime_ns:
            return True
        values = (
            (root, rel, st.st_size, st.st_mtime_ns,
             _signed64(st.st_dev), _signed64(st.st_ino))
            + _row_values(probe_file(Path(path))) + (_now(),)
        )
        with index_conn() as conn:
            conn.execute(_UPSERT, values)
            conn.commit()
        return True
    except Exception as exc:
        print(f"Library index could not record {path}: {exc}")
        return False


def remove_file(path: Path | str) -> bool:
    """Forget one file. A miss is a success; the row was already gone."""
    if not init_index():
        return False
    try:
        root = _owning_root(_known_roots(), str(path))
        rel = _relative_to(root, path) if root else None
        if rel is None:
            return False
        with index_conn() as conn:
            conn.execute(
                "DELETE FROM library_files WHERE root_path = ? AND relative_path = ?",
                (root, rel),
            )
            conn.commit()
        return True
    except Exception as exc:
        print(f"Library index could not forget {path}: {exc}")
        return False


def move_file(old_path: Path | str, new_path: Path | str) -> bool:
    """Follow one of our own moves without reopening the file."""
    if not init_index():
        return False
    try:
        roots = _known_roots()
        old_root = _owning_root(roots, str(old_path))
        new_root = _owning_root(roots, str(new_path))
        old_rel = _relative_to(old_root, old_path) if old_root else None
        new_rel = _relative_to(new_root, new_path) if new_root else None
        # Not indexable is not indexed, which for a move means the same thing as
        # being outside the roots entirely, so a file moved into a bin the scans
        # skip is a departure rather than a rename.
        old_rel = old_rel if old_rel and _indexable(old_rel) else None
        new_rel = new_rel if new_rel and _indexable(new_rel) else None
        if old_rel is None or new_rel is None:
            # Moved in or out of the indexed world entirely; index the arrival
            # and forget the departure, rather than pretending it was a rename.
            removed = remove_file(old_path) if old_rel else False
            return index_file(new_path) if new_rel else removed
        with index_conn() as conn:
            conn.execute(
                "DELETE FROM library_files WHERE root_path = ? AND relative_path = ?",
                (new_root, new_rel),
            )
            conn.execute(
                """UPDATE library_files SET root_path = ?, relative_path = ?, indexed_at = ?
                   WHERE root_path = ? AND relative_path = ?""",
                (new_root, new_rel, _now(), old_root, old_rel),
            )
            conn.commit()
        return True
    except Exception as exc:
        print(f"Library index could not follow {old_path} to {new_path}: {exc}")
        return False


def _known_roots() -> list[str]:
    """Every root the index holds rows for, most specific first."""
    try:
        with index_conn() as conn:
            rows = conn.execute("SELECT root_path FROM library_roots").fetchall()
        return sorted((r[0] for r in rows), key=len, reverse=True)
    except Exception:
        return []


# =============================================================================
# Scheduling
# =============================================================================

def configured_roots() -> list[str]:
    """Every distinct music root across the global and per-user settings.

    Distinct, because the index is keyed on the root: three users pointed at the
    same library is one set of rows, not three identical ones.
    """
    roots = {str(Path(get_setting("music_dir", str(MUSIC_DIR))))}
    try:
        from core.db import db_conn

        with db_conn() as conn:
            user_ids = [r[0] for r in conn.execute("SELECT id FROM users").fetchall()]
        for user_id in user_ids:
            roots.add(str(Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))))
    except Exception as exc:
        print(f"Library index could not read per-user music roots: {exc}")
    return sorted(roots)


def reconcile_all() -> list[dict]:
    """One reconciliation per configured root."""
    return [reconcile(root) for root in configured_roots()]


def library_index_scheduler():
    """Background loop: reconcile each root against the disk, once a day."""
    print(
        f"Library index scheduler started (every {LIBRARY_INDEX_RECONCILE_HOURS}h, "
        f"first pass in {LIBRARY_INDEX_START_DELAY}s)"
    )
    slept = 0
    while slept < LIBRARY_INDEX_START_DELAY and _scheduler_running:
        time.sleep(5)
        slept += 5

    while _scheduler_running:
        try:
            for summary in reconcile_all():
                if summary["error"]:
                    print(f"Library index: {summary['root']}: {summary['error']}")
                elif summary["ran"]:
                    print(
                        f"Library index: {summary['root']}: {summary['walked']} files "
                        f"({summary['unchanged']} unchanged, {summary['renamed']} moved, "
                        f"{summary['probed']} read, {summary['deleted']} gone)"
                    )
        except Exception as exc:
            print(f"Library index scheduler error: {exc}")

        sleep_seconds = max(3600, LIBRARY_INDEX_RECONCILE_HOURS * 3600)
        elapsed = 0
        while elapsed < sleep_seconds and _scheduler_running:
            time.sleep(60)
            elapsed += 60


def start_library_index_scheduler() -> None:
    """Start the reconciliation loop once. Safe to call more than once."""
    global _scheduler_running, _scheduler_thread
    if _scheduler_running:
        return
    if not init_index():
        return
    _scheduler_running = True
    _scheduler_thread = threading.Thread(target=library_index_scheduler, daemon=True)
    _scheduler_thread.start()


def stop_library_index_scheduler() -> None:
    global _scheduler_running
    _scheduler_running = False
