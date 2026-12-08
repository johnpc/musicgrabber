"""Standalone SQLite snapshots and the nightly backup worker."""

from contextlib import closing
from datetime import datetime, timezone
import re
import sqlite3
import tempfile
import threading
from pathlib import Path

from core.constants import (
    DB_BUSY_TIMEOUT_MS, DB_NIGHTLY_BACKUP_CHECK_INTERVAL, DB_NIGHTLY_BACKUP_HOUR_UTC,
    DB_NIGHTLY_BACKUPS_KEPT, DB_PATH,
)

_nightly_lock = threading.Lock()


def write_database_backup(source: sqlite3.Connection, target: Path) -> None:
    """Publish a complete, private database file using SQLite's online backup."""
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".db-backup-") as scratch:
        temporary = Path(scratch) / target.name
        temporary.touch(mode=0o600)
        with closing(sqlite3.connect(temporary)) as destination:
            source.backup(destination, pages=256)
            # WAL mode is persistent SQLite metadata. Leave a single file that
            # can be copied back, including for restores from a read-only mount.
            destination.execute("PRAGMA journal_mode=DELETE").fetchone()
        temporary.replace(target)


def backup_nightly(now: datetime) -> Path | None:
    today = now.astimezone(timezone.utc)
    if today.hour < DB_NIGHTLY_BACKUP_HOUR_UTC:
        return None

    directory = DB_PATH.parent / "backups"
    prefix = f"{DB_PATH.stem}-nightly-"
    target = directory / f"{prefix}{today.date().isoformat()}{DB_PATH.suffix}"
    pattern = re.compile(rf"{re.escape(prefix)}[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}{re.escape(DB_PATH.suffix)}")

    with _nightly_lock:
        directory.mkdir(mode=0o700, exist_ok=True)
        created = not target.is_file()
        if created:
            # Open the existing live DB without taking a connection from the
            # app pool or risking an empty database if its path vanishes.
            uri = DB_PATH.absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=DB_BUSY_TIMEOUT_MS / 1000)) as source:
                write_database_backup(source, target)
            print(f"Nightly database backup written to {target}")

        # Retry pruning even if today's snapshot already exists. Leave
        # pre-upgrade backups and anything else in this directory alone.
        snapshots = sorted(
            (path for path in directory.iterdir()
             if pattern.fullmatch(path.name) and not path.is_symlink() and path.is_file()),
            reverse=True,
        )
        for old in snapshots[DB_NIGHTLY_BACKUPS_KEPT:]:
            old.unlink(missing_ok=True)
        return target if created else None


def run_nightly_backups(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            backup_nightly(datetime.now(timezone.utc))
        except (OSError, sqlite3.Error) as error:
            print(f"WARNING: nightly database backup failed: {error}")
        stop.wait(DB_NIGHTLY_BACKUP_CHECK_INTERVAL)
