"""The database is copied aside before a new version changes it.

Karl's idea (2026-10-27): rather than only telling people to back up before
upgrading, do it for them, and name the copy for the version they were running,
so going back is a matter of renaming one file.
"""

import os
import queue
import sqlite3
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db


@pytest.fixture
def data_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "music_grabber.db")
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=db._DB_POOL_SIZE))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    monkeypatch.setattr(db, "VERSION", "4.5.0")
    return tmp_path


def _old_database(path, **stamps):
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    conn.executemany("INSERT INTO settings VALUES (?, ?)", list(stamps.items()))
    conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO jobs VALUES ('a job worth keeping')")
    conn.commit()
    conn.close()


def _backups(data_dir):
    return sorted(p.name for p in data_dir.glob("music_grabber-*.db"))


def test_a_v4_4_3_database_is_kept_as_v4_4_3(data_dir):
    _old_database(db.DB_PATH, db_version="22")

    backup = db.backup_before_upgrade()

    assert backup.name == "music_grabber-v4.4.3.db"
    copy = sqlite3.connect(str(backup))
    assert copy.execute("SELECT id FROM jobs").fetchall() == [("a job worth keeping",)]
    copy.close()


def test_from_v4_5_0_the_stamped_version_names_it(data_dir, monkeypatch):
    _old_database(db.DB_PATH, db_version="27", app_version="4.5.0")
    monkeypatch.setattr(db, "VERSION", "4.5.1")

    assert db.backup_before_upgrade().name == "music_grabber-v4.5.0.db"


def test_a_database_with_no_recognisable_stamp_is_named_for_the_upgrade(data_dir):
    _old_database(db.DB_PATH, db_version="27")  # A v4.5.0 dev build, before the stamp

    assert db.backup_before_upgrade().name == "music_grabber-before-v4.5.0.db"


def test_the_same_version_starting_again_copies_nothing(data_dir):
    _old_database(db.DB_PATH, db_version="27", app_version="4.5.0")

    assert db.backup_before_upgrade() is None
    assert _backups(data_dir) == []


def test_a_fresh_install_copies_nothing(data_dir):
    assert db.backup_before_upgrade() is None
    db.DB_PATH.touch()
    assert db.backup_before_upgrade() is None
    assert _backups(data_dir) == []


def test_only_the_newest_three_are_kept(data_dir):
    for i, name in enumerate(("v4.2.4", "v4.4.0", "v4.4.1")):
        old = data_dir / f"music_grabber-{name}.db"
        old.write_bytes(b"old")
        os.utime(old, (time.time() - 1000 + i, time.time() - 1000 + i))
    _old_database(db.DB_PATH, db_version="22")

    db.backup_before_upgrade()

    assert _backups(data_dir) == ["music_grabber-v4.4.0.db", "music_grabber-v4.4.1.db", "music_grabber-v4.4.3.db"]


def test_init_db_stamps_the_version_so_the_next_start_copies_nothing(data_dir):
    _old_database(db.DB_PATH, db_version="22")

    db.init_db()
    assert _backups(data_dir) == ["music_grabber-v4.4.3.db"]
    with db.db_conn() as conn:
        stamp = conn.execute("SELECT value FROM settings WHERE key = 'app_version'").fetchone()[0]
    assert stamp == "4.5.0"

    assert db.backup_before_upgrade() is None
