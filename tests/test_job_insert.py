"""One way into the jobs table (code review D7).

Eleven hand-written INSERTs, each with its own column list and its own 8-char
ID, became downloads/jobs.py's new_job_id() and insert_job(). These pin down
what the helper promises: longer IDs, an owner that has to be written down,
and no SQL smuggled in through a column name.

Real schema on a throwaway database; nothing is searched or downloaded.
"""

import os
import queue
import re
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db
from downloads.jobs import insert_job, new_job_id

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "job_insert.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    return db


def _row(job_id):
    with db.db_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def test_job_ids_are_sixteen_hex_characters_and_do_not_repeat():
    ids = [new_job_id() for _ in range(5000)]
    assert all(re.fullmatch(r"[0-9a-f]{16}", job_id) for job_id in ids)
    assert len(set(ids)) == len(ids)


def test_insert_job_writes_what_it_is_given_and_leaves_the_defaults(fresh_db):
    job_id = new_job_id()
    with db.db_conn() as conn:
        insert_job(conn, job_id, user_id="alice", title="Song 2", artist="Blur",
                   source="youtube", convert_audio=1, search_token="tok")
        conn.commit()
    row = _row(job_id)
    assert row["user_id"] == "alice"
    assert (row["title"], row["artist"], row["source"]) == ("Song 2", "Blur", "youtube")
    assert row["convert_audio"] == 1
    assert row["search_token"] == "tok"
    # The schema's defaults, not the caller's job.
    assert row["status"] == "queued"
    assert row["download_type"] == "single"
    assert row["created_at"]


def test_insert_job_does_not_commit_for_the_caller(fresh_db):
    job_id = new_job_id()
    with db.db_conn() as conn:
        insert_job(conn, job_id, user_id="alice", title="Beetlebum")
        conn.rollback()
    assert _row(job_id) is None


def test_the_owner_cannot_be_forgotten(fresh_db):
    with db.db_conn() as conn:
        with pytest.raises(TypeError):
            insert_job(conn, new_job_id(), title="Orphan")


def test_no_owner_has_to_be_said_out_loud(fresh_db):
    job_id = new_job_id()
    with db.db_conn() as conn:
        insert_job(conn, job_id, user_id=None, title="Nobody's")
        conn.commit()
    assert _row(job_id)["user_id"] is None


@pytest.mark.parametrize("name", ["title) VALUES ('x'); --", "Title", "1st", "id"])
def test_a_column_name_has_to_look_like_one(fresh_db, name):
    with db.db_conn() as conn:
        with pytest.raises(ValueError):
            insert_job(conn, new_job_id(), user_id="alice", **{name: "x"})


def test_an_unknown_column_is_refused_by_sqlite(fresh_db):
    with db.db_conn() as conn:
        with pytest.raises(sqlite3.OperationalError):
            insert_job(conn, new_job_id(), user_id="alice", no_such_column="x")


def test_a_duplicate_id_is_an_error_not_an_overwrite(fresh_db):
    job_id = new_job_id()
    with db.db_conn() as conn:
        insert_job(conn, job_id, user_id="alice", title="First")
        with pytest.raises(sqlite3.IntegrityError):
            insert_job(conn, job_id, user_id="bob", title="Second")
        conn.commit()
    assert _row(job_id)["title"] == "First"


def test_production_code_inserts_jobs_only_through_the_helper():
    """The library rebuild's executemany is the one documented exception."""
    allowed = {ROOT / "downloads" / "jobs.py", ROOT / "routes" / "settings.py"}
    offenders = []
    for path in ROOT.glob("**/*.py"):
        parts = path.relative_to(ROOT).parts
        # Hidden folders hold agent worktrees (.claude/worktrees, .kangentic)
        # carrying their own copies of everything, tests included.
        if parts[0] == "tests" or parts[0].startswith(".") or path in allowed:
            continue
        text = path.read_text(encoding="utf-8")
        if "INSERT INTO jobs" in text or "INTO jobs (" in text:
            offenders.append(str(path.relative_to(ROOT)))
        if re.search(r"job_id\s*=\s*str\(\s*\w*uuid\w*\.uuid4\(\)\s*\)\[:8\]", text):
            offenders.append(f"{path.relative_to(ROOT)} (8-char job ID)")
    assert not offenders, offenders
    rebuild = (ROOT / "routes" / "settings.py").read_text(encoding="utf-8")
    assert rebuild.count("INSERT INTO jobs") == 1
