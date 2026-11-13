"""Nothing downloads into a library that is not the library.

On brick2 the container started seven seconds before the NAS share mounted, so
Docker bound the bare folder underneath it, and for months of such boots songs
were downloaded onto the local disk where nobody could see them. Asking "is
/music mounted?" from inside the container says yes either way; what differs is
the filesystem behind it. library/library_mount.py remembers that, and when it
changes, downloads wait at the door, watched refreshes and library sweeps sit
it out, and every tab shows a red banner until the library is back or an admin
says it moved on purpose.

A fake /proc/self/mountinfo and a throwaway database; no server, no network.
"""

import os
import queue
import sys
import threading
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db
from library import library_mount


OVERLAY = "878 694 0:63 / / rw,relatime - overlay overlay rw,lowerdir=/var/lib/docker/l/A\n"
DATA = "886 878 259:2 /srv/mg/data /data rw,relatime - ext4 /dev/nvme0n1p2 rw\n"
NAS = "889 878 0:140 / /music rw,relatime - cifs //192.168.0.190/music rw,vers=3.0\n"
NAS_MOVED_HOUSE = "889 878 0:141 / /music rw,relatime - cifs //192.168.0.191/music rw,vers=3.0\n"
# The boot race: the host's /mnt/music folder, on the host's own disk.
BARE_FOLDER = "889 878 259:2 /mnt/music /music rw,relatime - ext4 /dev/nvme0n1p2 rw\n"

ADMIN = SimpleNamespace(state=SimpleNamespace(user_id=None, is_admin=True))
PEON = SimpleNamespace(state=SimpleNamespace(user_id="u2", is_admin=False))


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    """A real MusicGrabber schema on a throwaway file, with a cold pool."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "library-mount.db")
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=db._DB_POOL_SIZE))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    return db.db_conn


@pytest.fixture
def mounts(monkeypatch, tmp_path, fresh_db):
    """Write the container's mount table; music_dir is /music, believed afresh."""
    path = tmp_path / "mountinfo"
    monkeypatch.setattr(library_mount, "MOUNTINFO", str(path))
    monkeypatch.setenv("MUSIC_DIR", "/music")
    monkeypatch.setattr(library_mount, "LIBRARY_MOUNT_RECHECK_SECONDS", 0)
    monkeypatch.setattr(library_mount, "LIBRARY_MOUNT_CHECK", True)
    monkeypatch.setattr(library_mount, "_last", {"at": 0.0, "path": None, "problem": None})

    def write(*lines):
        path.write_text("".join(lines))

    return write


A_PROBLEM = {
    "path": "/music",
    "expected": {"type": "cifs", "source": "//nas/music", "root": "/", "mount_point": "/music"},
    "found": {"type": "ext4", "source": "/dev/sda1", "root": "/mnt/music", "mount_point": "/music"},
}


# ---------------------------------------------------------------------------
# Reading the mount table
# ---------------------------------------------------------------------------

def test_the_mount_holding_the_library_is_the_longest_match(mounts):
    mounts(OVERLAY, DATA, NAS)

    found = library_mount.filesystem_behind("/music/Singles")

    assert found == {"type": "cifs", "source": "//192.168.0.190/music",
                     "mount_point": "/music", "root": "/"}


def test_a_mount_stacked_on_top_is_the_one_a_path_reaches(mounts):
    mounts(OVERLAY, BARE_FOLDER, NAS)

    assert library_mount.filesystem_behind("/music")["type"] == "cifs"


def test_escaped_spaces_in_the_mount_table_are_read_back(mounts):
    mounts(OVERLAY, "900 878 0:150 / /my\\040music rw - nfs4 nas:/export/my\\040music rw\n")

    found = library_mount.filesystem_behind("/my music")

    assert found["mount_point"] == "/my music" and found["source"] == "nas:/export/my music"


def test_no_mount_table_means_cannot_tell_and_nothing_is_held(mounts, monkeypatch):
    monkeypatch.setattr(library_mount, "MOUNTINFO", "/nonexistent/mountinfo")

    assert library_mount.filesystem_behind("/music") is None
    assert library_mount.library_problem() is None


# ---------------------------------------------------------------------------
# Learning the library, and noticing when it is not the one it was
# ---------------------------------------------------------------------------

def test_the_first_look_is_remembered_and_the_same_library_is_fine(mounts):
    mounts(OVERLAY, NAS)

    assert library_mount.library_problem() is None
    assert library_mount.library_problem() is None


def test_the_boot_race_is_caught(mounts):
    mounts(OVERLAY, NAS)
    library_mount.library_problem()

    mounts(OVERLAY, BARE_FOLDER)
    problem = library_mount.library_problem()

    assert problem["expected"]["type"] == "cifs"
    assert problem["found"] == {"type": "ext4", "source": "/dev/nvme0n1p2",
                                "mount_point": "/music", "root": "/mnt/music"}


def test_a_share_that_mounts_later_clears_it_by_itself(mounts):
    mounts(OVERLAY, NAS)
    library_mount.library_problem()
    mounts(OVERLAY, BARE_FOLDER)
    assert library_mount.library_problem()

    mounts(OVERLAY, NAS)

    assert library_mount.library_problem() is None


def test_a_nas_with_a_new_address_is_still_the_library(mounts):
    mounts(OVERLAY, NAS)
    library_mount.library_problem()

    mounts(OVERLAY, NAS_MOVED_HOUSE)

    assert library_mount.library_problem() is None


def test_a_second_disk_that_failed_to_mount_is_caught_though_both_are_ext4(mounts):
    mounts(OVERLAY, "889 878 8:17 / /music rw - ext4 /dev/sdb1 rw\n")
    library_mount.library_problem()

    mounts(OVERLAY, BARE_FOLDER)

    assert library_mount.library_problem()["found"]["root"] == "/mnt/music"


def test_a_plain_local_folder_never_trips(mounts):
    mounts(OVERLAY, "889 878 259:2 /home/me/Music /music rw - ext4 /dev/nvme0n1p2 rw\n")

    for _ in range(3):
        assert library_mount.library_problem(fresh=True) is None


def test_no_volume_at_all_is_not_remembered_so_adding_one_later_is_fine(mounts):
    mounts(OVERLAY)
    assert library_mount.library_problem() is None

    mounts(OVERLAY, NAS)

    assert library_mount.library_problem() is None


def test_a_volume_that_goes_away_is_caught(mounts):
    mounts(OVERLAY, NAS)
    library_mount.library_problem()

    mounts(OVERLAY)

    assert library_mount.library_problem()["found"]["mount_point"] == "/"


def test_a_new_music_dir_is_learned_afresh(mounts, monkeypatch):
    mounts(OVERLAY, NAS)
    library_mount.library_problem()

    monkeypatch.setenv("MUSIC_DIR", "/data")

    assert library_mount.library_problem() is None


def test_a_look_is_believed_for_the_recheck_window(mounts, monkeypatch):
    monkeypatch.setattr(library_mount, "LIBRARY_MOUNT_RECHECK_SECONDS", 3600)
    mounts(OVERLAY, NAS)
    library_mount.library_problem()
    mounts(OVERLAY, BARE_FOLDER)

    assert library_mount.library_problem() is None
    assert library_mount.library_problem(fresh=True)


def test_moving_on_purpose_learns_the_new_library(mounts):
    mounts(OVERLAY, NAS)
    library_mount.library_problem()
    mounts(OVERLAY, "889 878 0:150 / /music rw - nfs4 newnas:/music rw\n")
    assert library_mount.library_problem()

    library_mount.accept_current()

    assert library_mount.library_problem() is None
    mounts(OVERLAY, NAS)
    assert library_mount.library_problem()["expected"]["type"] == "nfs4"


def test_switched_off_it_never_trips_and_holds_nothing(mounts, monkeypatch):
    mounts(OVERLAY, NAS)
    library_mount.library_problem()
    mounts(OVERLAY, BARE_FOLDER)
    monkeypatch.setattr(library_mount, "LIBRARY_MOUNT_CHECK", False)

    assert library_mount.library_problem(fresh=True) is None
    assert library_mount.status() is None
    assert library_mount.wait_for_library(lambda stage: pytest.fail("held while switched off"))

    # Switched back on, it still remembers the library it learned first.
    monkeypatch.setattr(library_mount, "LIBRARY_MOUNT_CHECK", True)
    assert library_mount.library_problem(fresh=True)["expected"]["type"] == "cifs"


def test_only_a_plain_no_switches_it_off():
    """A typo in the compose file leaves the guard on rather than quietly off."""
    import subprocess
    child = (
        "import importlib, os, core.constants as c\n"
        "for value in ['false', 'FALSE', ' Off ', '0', 'no', 'true', '1', '', 'flase']:\n"
        "    os.environ['LIBRARY_MOUNT_CHECK'] = value\n"
        "    print(importlib.reload(c).LIBRARY_MOUNT_CHECK)\n"
    )
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = subprocess.run([sys.executable, "-c", child], cwd=root, capture_output=True,
                         text=True, check=True).stdout.split()

    assert out == ["False"] * 5 + ["True"] * 4


def test_the_ui_hears_where_it_was_mounted_from_only_if_admin(mounts):
    mounts(OVERLAY, NAS)
    library_mount.library_problem()
    mounts(OVERLAY, BARE_FOLDER)

    admin = library_mount.status(with_source=True)["message"]
    other = library_mount.status(with_source=False)["message"]

    assert "//192.168.0.190/music" in admin and "/mnt/music" in admin
    assert "192.168" not in other and "/dev/" not in other
    assert other.startswith("/music is not the music library it was")


# ---------------------------------------------------------------------------
# Waiting at the door
# ---------------------------------------------------------------------------

def test_a_wait_says_why_then_clears_its_stage_when_the_library_returns(monkeypatch):
    answers = iter([A_PROBLEM, A_PROBLEM, None])
    monkeypatch.setattr(library_mount, "library_problem", lambda: next(answers))
    monkeypatch.setattr(library_mount, "LIBRARY_MOUNT_RECHECK_SECONDS", 0)
    said = []

    assert library_mount.wait_for_library(lambda stage: said.append(stage) or True) is True
    assert said == [library_mount.WAITING_STAGE, library_mount.WAITING_STAGE, None]


def test_a_wait_with_nothing_wrong_says_nothing(monkeypatch):
    monkeypatch.setattr(library_mount, "library_problem", lambda: None)
    said = []

    assert library_mount.wait_for_library(lambda stage: said.append(stage) or True) is True
    assert said == []


def test_a_job_cancelled_while_it_waits_never_starts(fresh_db, monkeypatch):
    from downloads import jobs
    monkeypatch.setattr(library_mount, "library_problem", lambda: A_PROBLEM)
    monkeypatch.setattr(library_mount, "LIBRARY_MOUNT_RECHECK_SECONDS", 0)
    with fresh_db() as conn:
        conn.execute("INSERT INTO jobs (id, video_id, status) VALUES ('j1', 'v', 'cancelled')")
        conn.commit()

    assert jobs._wait_for_library("j1") is False


def test_a_held_job_shows_why_and_carries_on_when_the_library_returns(fresh_db, monkeypatch):
    from downloads import jobs
    answers = iter([A_PROBLEM, None])
    monkeypatch.setattr(library_mount, "library_problem", lambda: next(answers))
    monkeypatch.setattr(library_mount, "LIBRARY_MOUNT_RECHECK_SECONDS", 0)
    stages = []
    real_update = jobs._update_job
    monkeypatch.setattr(jobs, "_update_job",
                        lambda job_id, **f: stages.append(f.get("progress_stage")) or real_update(job_id, **f))
    with fresh_db() as conn:
        conn.execute("INSERT INTO jobs (id, video_id, status) VALUES ('j1', 'v', 'queued')")
        conn.commit()

    assert jobs._wait_for_library("j1") is True
    assert stages == [library_mount.WAITING_STAGE, None]


def test_a_download_waits_before_it_does_anything(monkeypatch):
    from downloads import worker_ytdlp
    monkeypatch.setattr(worker_ytdlp, "_wait_for_library", lambda job_id: False)

    def must_not_be_reached(*_a, **_k):
        raise AssertionError("the job went ahead without its library")

    monkeypatch.setattr(worker_ytdlp.sources, "owner_of", must_not_be_reached)

    assert worker_ytdlp.process_download("j1", "v") is None


def test_an_import_waits_before_it_asks_the_library_anything(monkeypatch, fresh_db):
    from ingest import bulk_import
    asked = []
    monkeypatch.setattr(bulk_import, "wait_for_library", lambda say: asked.append(say) or True)

    bulk_import.process_bulk_import_worker("no-such-import")

    assert len(asked) == 1 and callable(asked[0])


def test_staging_refuses_a_library_that_is_not_the_library(monkeypatch, tmp_path):
    from downloads import staging
    monkeypatch.setenv("MUSIC_DIR", str(tmp_path))
    monkeypatch.setattr(staging, "library_problem", lambda: A_PROBLEM)

    with pytest.raises(Exception, match="not the music library it was"):
        staging._make_staging_dir("j1")
    assert not (tmp_path / ".mg_staging").exists()


# ---------------------------------------------------------------------------
# Refreshes and sweeps sit it out
# ---------------------------------------------------------------------------

def test_a_watched_playlist_is_not_refreshed_against_a_missing_library(fresh_db, monkeypatch):
    from ingest import watched_playlists as wp
    monkeypatch.setattr(wp, "library_problem", lambda: A_PROBLEM)
    with fresh_db() as conn:
        conn.execute(
            """INSERT INTO watched_playlists (id, url, name, platform)
               VALUES ('pl1', 'https://example.test/pl', 'Chart', 'spotify')"""
        )
        conn.commit()

    result = wp.refresh_watched_playlist("pl1")

    assert result["library_missing"] is True and "not the one it was" in result["error"]
    with fresh_db() as conn:
        state = conn.execute(
            "SELECT refresh_state, last_checked FROM watched_playlists WHERE id = 'pl1'"
        ).fetchone()
    assert tuple(state) == ("idle", None), "a declined refresh must stay due, not look done"


def test_a_watched_artist_is_not_refreshed_against_a_missing_library(fresh_db, monkeypatch):
    from ingest import watched_artists as wa
    monkeypatch.setattr(wa, "library_problem", lambda: A_PROBLEM)
    with fresh_db() as conn:
        conn.execute(
            """INSERT INTO watched_artists (id, mbid, name, from_date)
               VALUES ('a1', 'mbid-1', 'Blur', '2026-01-01')"""
        )
        conn.commit()

    result = wa.refresh_watched_artist("a1")

    assert result["library_missing"] is True
    with fresh_db() as conn:
        state = conn.execute(
            "SELECT refresh_state, last_checked FROM watched_artists WHERE id = 'a1'"
        ).fetchone()
    assert state[0] != "running" and state[1] is None


def _completed_job_whose_file_is_gone(db_conn):
    with db_conn() as conn:
        conn.execute(
            """INSERT INTO jobs (id, video_id, status, artist, title, final_path)
               VALUES ('j1', 'v', 'completed', 'Blur', 'Song 2', '/nowhere/Blur/Song 2.flac')"""
        )
        conn.commit()


def test_the_boot_sweep_does_not_mark_everything_deleted_when_the_library_is_missing(fresh_db, monkeypatch):
    monkeypatch.setattr(library_mount, "library_problem", lambda: A_PROBLEM)
    _completed_job_whose_file_is_gone(fresh_db)

    assert db.reconcile_deleted_library_files() == (0, 0)
    with fresh_db() as conn:
        assert conn.execute("SELECT file_deleted FROM jobs WHERE id = 'j1'").fetchone()[0] in (0, None)


def test_the_boot_sweep_still_works_when_the_library_is_there(fresh_db, monkeypatch):
    monkeypatch.setattr(library_mount, "library_problem", lambda: None)
    _completed_job_whose_file_is_gone(fresh_db)

    assert db.reconcile_deleted_library_files()[0] == 1


def test_the_library_index_does_not_walk_a_missing_library(monkeypatch, tmp_path):
    from library import library_index
    monkeypatch.setattr(library_index, "init_index", lambda: True)
    monkeypatch.setattr(library_index, "library_problem", lambda: {**A_PROBLEM, "path": str(tmp_path)})

    def must_not_walk(*_a, **_k):
        raise AssertionError("walked a library that is not the library")

    summary = library_index.reconcile(tmp_path, walker=must_not_walk)

    assert summary["ran"] is False and summary["error"].startswith("skipped")


def test_the_library_index_still_walks_other_roots(monkeypatch, tmp_path):
    from library import library_index
    monkeypatch.setattr(library_index, "init_index", lambda: True)
    monkeypatch.setattr(library_index, "library_problem", lambda: A_PROBLEM)  # /music, not tmp_path
    monkeypatch.setattr(library_index, "_reconcile_locked", lambda root, summary, **_k: summary)

    assert library_index.reconcile(tmp_path)["ran"] is True


# ---------------------------------------------------------------------------
# Saying so
# ---------------------------------------------------------------------------

def test_every_tab_hears_about_it_through_the_health_poll(mounts, monkeypatch):
    from routes import sources as sources_routes
    monkeypatch.setattr(sources_routes.servicecheck, "health_snapshot", lambda: [])
    mounts(OVERLAY, NAS)
    assert sources_routes.sources_health(ADMIN)["library"] is None

    mounts(OVERLAY, BARE_FOLDER)

    assert "//192.168.0.190" in sources_routes.sources_health(ADMIN)["library"]["message"]
    assert "192.168" not in sources_routes.sources_health(PEON)["library"]["message"]


def test_only_an_admin_can_say_the_library_moved_on_purpose(mounts):
    from fastapi import HTTPException
    from routes import library as library_routes
    mounts(OVERLAY, NAS)
    library_mount.library_problem()
    mounts(OVERLAY, BARE_FOLDER)

    with pytest.raises(HTTPException) as refused:
        library_routes.accept_library_mount(PEON)
    assert refused.value.status_code == 403
    assert library_routes.accept_library_mount(ADMIN) == {"library": None}


def test_check_my_config_says_so_too(monkeypatch, tmp_path):
    from routes import config_check
    monkeypatch.setattr(config_check, "get_setting", lambda key, default="", user_id=None: str(tmp_path))
    monkeypatch.setattr(config_check.library_mount, "status",
                        lambda with_source=True: {"path": "/music", "message": "/music is not the music library it was."})

    found = config_check._music(ADMIN)

    assert found["status"] == "error" and "restart the container" in found["message"]
