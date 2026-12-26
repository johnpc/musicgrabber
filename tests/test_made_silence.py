"""Silence MusicGrabber makes itself, for the tracks MusicBrainz says are nothing else.

Nine Inch Nails' Broken has 91 of them between "Gave Up" and "Physical", a
second apiece. A search finds somebody's "Silence"; ffmpeg writes the real
thing. Real ffmpeg and the real integrity check where they are the point, and
a scratch ledger for the acquisition cycle.
"""

import os
import queue
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db  # noqa: E402
from downloads import silence  # noqa: E402
from downloads.finish import TrackJob  # noqa: E402
from ingest import acquisition  # noqa: E402
from package_view import downloads  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")


@pytest.mark.parametrize("title,seconds,made", [
    ("[silence]", 1, True),
    (" [Silence] ", 4, True),
    ("[silence]", None, False),
    ("[silence]", 0, False),
    ("Pig / [silence] / [unknown]", 507, False),
    ("Silence", 1, False),
    ("Enjoy the Silence", 373, False),
])
def test_only_a_track_that_is_silence_and_has_a_length_is_made(title, seconds, made):
    found = silence.candidate(title, seconds)
    assert (found is not None) is made
    if made:
        assert (found["source"], found["source_url"]) == ("silence", f"silence:{seconds}")


# ---------------------------------------------------------------------------
# Making it
# ---------------------------------------------------------------------------

@pytest.fixture
def broken_track_seven(monkeypatch, tmp_path):
    """Everything around make_silence faked except ffmpeg and the integrity check."""
    job = TrackJob(job_id="job-7", convert_audio=False, mb_title="[silence]",
                   album={"release_mbid": "accfc6f5", "track_title": "[silence]"})
    staging = tmp_path / "staging"
    seen = {"failed": [], "cleared": []}

    def destination(job, artist, title, stem_fallback):
        job.dest_dir, job.stem = tmp_path / "Broken", "Nine Inch Nails - Broken - 07 - [silence]"
        return job.dest_dir, job.stem

    def finish(job, path, **kwargs):
        pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-"],
                             capture_output=True, check=True).stdout
        seen.update(kwargs, suffix=path.suffix, pcm=pcm)
        return SimpleNamespace(artist="Nine Inch Nails", title="[silence]")

    monkeypatch.setattr(silence, "_job_was_cancelled", lambda job_id: False)
    monkeypatch.setattr(silence, "_load_track_job", lambda job_id, **kw: job)
    monkeypatch.setattr(silence, "_update_job", lambda job_id, **kw: None)
    monkeypatch.setattr(silence, "_destination", destination)
    monkeypatch.setattr(silence, "_make_staging_dir", lambda job_id, user_id=None: staging.mkdir() or staging)
    monkeypatch.setattr(silence, "_finish_track", finish)
    monkeypatch.setattr(silence, "_complete_single_job", lambda job, done, source: True)
    monkeypatch.setattr(silence, "_fail_job", lambda job_id, error: seen["failed"].append(error))
    monkeypatch.setattr(silence, "_clear_staging_dir", lambda path: seen["cleared"].append(path))
    return job, seen


@needs_ffmpeg
def test_a_second_of_silence_is_made_lossless_and_finished_without_a_lookup(broken_track_seven):
    _job, seen = broken_track_seven

    silence.make_silence("job-7", "silence:1", "Nine Inch Nails", "[silence]", convert_audio=False)

    assert seen["failed"] == []
    assert (seen["source"], seen["look_up"], seen["suffix"]) == ("silence", False, ".flac")
    assert seen["duration_secs"] == pytest.approx(1.0, abs=0.001)
    assert len(seen["pcm"]) == 44100 * 2 * 2, "one second, stereo, 16-bit"
    assert set(seen["pcm"]) == {0}, "every sample digital silence"
    assert len(seen["cleared"]) == 1


@needs_ffmpeg
def test_without_a_musicbrainz_title_even_made_silence_is_refused(broken_track_seven):
    """The integrity check is the same as for a download; nothing is waved through."""
    job, seen = broken_track_seven
    job.mb_title = None

    silence.make_silence("job-7", "silence:1", "Nine Inch Nails", "[silence]", convert_audio=False)

    assert seen["failed"] == [
        "The silence MusicGrabber made failed its own check: "
        "Silent from start to finish: 0:01 without a sound in it"]
    assert "look_up" not in seen
    assert len(seen["cleared"]) == 1


@pytest.mark.parametrize("handle", ["silence:", "silence:-4", "silence:loud"])
def test_a_handle_with_no_length_fails_the_job_rather_than_guessing(broken_track_seven, handle):
    _job, seen = broken_track_seven
    silence.make_silence("job-7", handle, "Nine Inch Nails", "[silence]", convert_audio=False)
    assert seen["failed"] and "No length to make silence to" in seen["failed"][0]


# ---------------------------------------------------------------------------
# The acquisition cycle hands it over, and never goes searching instead
# ---------------------------------------------------------------------------

@pytest.fixture
def silence_job(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "silence.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    monkeypatch.setattr(acquisition, "db_conn", db.db_conn)
    monkeypatch.setattr(downloads, "db_conn", db.db_conn)
    db.init_db()
    target_id = acquisition.ensure_acquisition_target(
        owner_type="album", owner_key="imp:7", mode="automatic",
        artist="Nine Inch Nails", title="[silence]", user_id="user-1",
    )
    cycle = acquisition.begin_acquisition_cycle(target_id)
    with db.db_conn() as conn:
        conn.execute(
            """INSERT INTO jobs (id, video_id, artist, title, status, source, acquisition_target_id, acquisition_cycle)
               VALUES ('job-7', '', 'Nine Inch Nails', '[silence]', 'queued', 'silence', ?, ?)""",
            (target_id, cycle),
        )
        conn.commit()
    monkeypatch.setattr(downloads, "get_setting_bool", lambda *a, **k: True)
    monkeypatch.setattr(downloads, "process_download", lambda *a, **k: pytest.fail("silence is never downloaded"))
    monkeypatch.setattr(downloads, "_find_alternate_search_candidate",
                        lambda *a, **k: pytest.fail("silence is never searched for"))
    monkeypatch.setattr(downloads.sources, "single_fetchers", lambda allowed: pytest.fail("nor fetched as a single"))
    return target_id, cycle


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_the_cycle_makes_silence_and_never_looks_for_it_elsewhere(monkeypatch, silence_job, outcome):
    target_id, cycle = silence_job
    asked = []

    def make(job_id, source_url, artist, title, convert_audio, **kwargs):
        asked.append((job_id, source_url, artist, title, kwargs["override_dir"]))
        downloads._update_job(job_id, status=outcome,
                              error=None if outcome == "completed" else "ffmpeg is on strike")
    monkeypatch.setattr(silence, "make_silence", make)

    downloads.process_acquisition_cycle(
        "job-7", silence.candidate("[silence]", 1), "Nine Inch Nails", "[silence]",
        target_id=target_id, cycle=cycle, automatic=True, convert_audio=False,
        override_dir="/music/Albums/Nine Inch Nails/Broken",
    )

    assert asked == [("job-7", "silence:1", "Nine Inch Nails", "[silence]",
                      "/music/Albums/Nine Inch Nails/Broken")]
    with db.db_conn() as conn:
        attempts = conn.execute("SELECT source, status FROM acquisition_attempts").fetchall()
        target = conn.execute("SELECT status FROM acquisition_targets").fetchone()[0]
    assert attempts == [("silence", outcome)] and target == outcome
