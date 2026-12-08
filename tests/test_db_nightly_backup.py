"""Nightly snapshots include committed WAL data and restore as standalone files."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import shutil
import sqlite3
import stat

import pytest

from core import db_backup


@pytest.fixture
def path(tmp_path, monkeypatch):
    path = tmp_path / "custom database.db"
    monkeypatch.setattr(db_backup, "DB_PATH", path)
    return path


def test_snapshot_restores_committed_wal_and_runs_once_per_utc_day(path):
    with closing(sqlite3.connect(path)) as live:
        assert live.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        live.execute("CREATE TABLE watched (title TEXT)")
        live.execute("INSERT INTO watched VALUES ('Keep me')")
        live.commit()
        assert path.with_name(path.name + "-wal").stat().st_size > 0
        live.execute("INSERT INTO watched VALUES ('Still uncommitted')")

        before = datetime(2026, 12, 8, 2, 59, tzinfo=timezone.utc)
        assert db_backup.backup_nightly(before) is None
        assert not (path.parent / "backups").exists()

        due = before + timedelta(minutes=1)
        snapshot = db_backup.backup_nightly(due)
        live.commit()
        assert db_backup.backup_nightly(due + timedelta(hours=8)) is None

    assert snapshot == path.parent / "backups" / "custom database-nightly-2026-12-08.db"
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
    assert list(snapshot.parent.iterdir()) == [snapshot]
    restored = path.parent / "restored.db"
    shutil.copyfile(snapshot, restored)
    with closing(sqlite3.connect(restored)) as copy:
        assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert copy.execute("SELECT title FROM watched").fetchall() == [("Keep me",)]
        assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_only_seven_daily_copies_rotate_and_a_failed_copy_keeps_them(path):
    with closing(sqlite3.connect(path)) as live:
        live.execute("CREATE TABLE watched (title TEXT)")
    first = datetime(2026, 12, 1, 3, tzinfo=timezone.utc)
    snapshots = [db_backup.backup_nightly(first + timedelta(days=offset)) for offset in range(8)]
    other = snapshots[1].parent / "manual.db"
    other.touch()
    assert set(other.parent.iterdir()) == {*snapshots[1:], other}

    path.unlink()
    with pytest.raises(sqlite3.OperationalError):
        db_backup.backup_nightly(first + timedelta(days=8))
    assert not path.exists()
    assert set(other.parent.iterdir()) == {*snapshots[1:], other}


def test_failed_copy_is_cleaned_up_without_replacing_a_snapshot(tmp_path):
    class InterruptedSource:
        def backup(self, destination, *, pages):
            destination.execute("CREATE TABLE incomplete (id INTEGER)")
            raise sqlite3.OperationalError("interrupted")

    target = tmp_path / "snapshot.db"
    target.write_bytes(b"existing snapshot")
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        db_backup.write_database_backup(InterruptedSource(), target)
    assert target.read_bytes() == b"existing snapshot"
    assert list(tmp_path.iterdir()) == [target]
