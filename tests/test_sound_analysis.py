"""The sound analysis worker: what it analyses, in what order, what it keeps, and how it behaves.

The real engine lives in its own environment and is built separately. Here it
is stood in by tests/fixtures/fake_sound_engine.py, a small script that obeys
the same stdin/stdout contract and "hears" the first line of each file, so a
retag (same sound, new bytes) and a replacement (new sound, same length) can be
told apart honestly. The index database is a throwaway file per test.
"""

import hashlib
import http.server
import json
import os
import sqlite3
import sys
import threading
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from library import library_index, sound_analysis

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import fake_sound_engine as fake  # noqa: E402  (its vectors stand in for the engine's)

FAKE_ENGINE = Path(__file__).resolve().parent / "fixtures" / "fake_sound_engine.py"


class _Probe:
    """What the index's tag reader would say. Title is the file's stem, so a moved file keeps it."""

    def __call__(self, path):
        return {"codec": "flac", "bitrate_kbps": 900, "duration": 200.0, "source": None,
                "source_quality": None, "source_codec": None, "source_bitrate_kbps": 0,
                "file_id": None, "artist": "Artist", "title": path.stem}


class _Library:
    def __init__(self, root):
        self.root = root
        self._tick = 1_700_000_000_000_000_000

    def put(self, rel, token, tags=""):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"audio:{token}\n{tags}".encode())
        self._tick += 10_000_000_000
        os.utime(path, ns=(self._tick, self._tick))

    def scan(self):
        library_index.reconcile(self.root, probe=_Probe())

    def rows(self):
        with library_index.index_conn() as conn:
            conn.row_factory = sqlite3.Row
            return {r["relative_path"]: dict(r) for r in conn.execute("SELECT * FROM track_sound")}

    def asked(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def run(self):
        sound_analysis._pass = {"started": 0, "analysed": 0, "reused": 0, "failed": 0, "worked": 0.0,
                                "processed": 0, "mode": None, "paused": None, "restarts": 0}
        state = sound_analysis._pass
        sound_analysis._run_pass([str(self.root)])
        return state


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    library_index.reset_for_tests()
    root = tmp_path / "music"
    (root / "Singles").mkdir(parents=True)
    library = _Library(root)
    library.log = tmp_path / "engine.log"
    monkeypatch.setenv("FAKE_ENGINE_LOG", str(library.log))

    def command(basic):
        return [sys.executable, str(FAKE_ENGINE)] + (["--basic"] if basic else [])

    monkeypatch.setattr(sound_analysis, "_engine_command", command)
    monkeypatch.setattr(sound_analysis, "available", lambda: True)
    monkeypatch.setattr(sound_analysis, "enabled", lambda: True)
    monkeypatch.setattr(sound_analysis, "whole_library", lambda: True)
    monkeypatch.setattr(sound_analysis, "ensure_models", lambda: True)
    monkeypatch.setattr(sound_analysis, "busy_reason", lambda: None)
    monkeypatch.setattr(sound_analysis, "_play_counts", lambda: {})
    monkeypatch.setattr(sound_analysis, "PAUSE_POLL_SECONDS", 0)
    monkeypatch.setattr(sound_analysis, "_sleep", lambda seconds: None)
    sound_analysis._pass = None
    yield library
    sound_analysis._pass = None
    library_index.reset_for_tests()


def _three(lib):
    for name in ("a", "b", "c"):
        lib.put(f"Singles/{name}.flac", f"tune-{name}")
    lib.scan()


# =============================================================================
# Order, and the record
# =============================================================================

def test_most_played_first_then_most_recently_indexed_then_the_rest(lib, monkeypatch):
    for name in ("a", "b", "c", "d", "e"):
        lib.put(f"Singles/{name}.flac", f"tune-{name}")
    lib.scan()
    stamps = {"a": "2026-01-01", "b": "2026-01-02", "c": "2026-01-03", "d": "2026-01-04", "e": "2026-01-04"}
    with library_index.index_conn() as conn:
        for name, stamp in stamps.items():
            conn.execute("UPDATE library_files SET indexed_at = ? WHERE relative_path = ?",
                         (stamp, f"Singles/{name}.flac"))
        conn.commit()
    monkeypatch.setattr(sound_analysis, "_play_counts",
                        lambda: {"Singles/a.flac": 2, "Singles/b.flac": 9})

    order = [item["rel"] for item in sound_analysis.pending([str(lib.root)])]

    # Played (b twice as hard as a), then newest indexed (d and e tie, so by path), then c.
    assert order == ["Singles/b.flac", "Singles/a.flac", "Singles/d.flac", "Singles/e.flac", "Singles/c.flac"]
    assert len(sound_analysis.pending([str(lib.root)], 2)) == 2  # batched


def test_the_pilot_listens_only_to_the_tracks_most_worth_doing(lib, monkeypatch):
    for name in ("a", "b", "c", "d"):
        lib.put(f"Singles/{name}.flac", f"tune-{name}")
    lib.scan()
    monkeypatch.setattr(sound_analysis, "whole_library", lambda: False)
    monkeypatch.setattr(sound_analysis, "PILOT_TRACKS", 2)
    monkeypatch.setattr(sound_analysis, "_play_counts", lambda: {"Singles/c.flac": 5, "Singles/a.flac": 1})

    lib.run()

    # The two most played, and then it stops rather than moving on to the next two.
    assert sorted(lib.rows()) == ["Singles/a.flac", "Singles/c.flac"]
    assert sound_analysis.pending([str(lib.root)]) == []
    status = sound_analysis.status([str(lib.root)])
    assert (status["total"], status["library_total"], status["whole_library"]) == (2, 4, False)

    monkeypatch.setattr(sound_analysis, "whole_library", lambda: True)
    assert [item["rel"] for item in sound_analysis.pending([str(lib.root)])] == ["Singles/b.flac", "Singles/d.flac"]


def test_the_pilot_is_the_default_with_an_env_override(monkeypatch):
    from core import settings
    assert settings.SETTINGS_SCHEMA["sound_analysis_whole_library"]["default"] is False
    assert settings.SETTINGS_SCHEMA["sound_analysis_whole_library"]["env"] == "SOUND_ANALYSIS_WHOLE_LIBRARY"


def test_a_pass_records_each_track_once_with_one_engine(lib):
    _three(lib)

    state = lib.run()

    rows = lib.rows()
    assert sorted(rows) == ["Singles/a.flac", "Singles/b.flac", "Singles/c.flac"]
    row = rows["Singles/a.flac"]
    assert row["status"] == "ok" and row["analyser_version"] == sound_analysis.SOUND_ENGINE_VERSION
    assert len(row["embedding"]) == 2560 and len(row["probe_embedding"]) == 2560  # float16, 1,280 values
    assert row["probe_start"] == 24.5 and row["tempo"] == 77.1 and row["duration"] == 200.0
    assert row["artist_key"] and row["title_key"]
    assert json.loads(row["heads_json"])["styles"][0][0] == "Electronic---Trip Hop"
    assert json.loads(row["windows_json"])[0]["start"] == 24.5
    assert state["analysed"] == 3 and sound_analysis._pass is None
    assert len({entry["pid"] for entry in lib.asked()}) == 1  # one long-lived engine
    assert sound_analysis.pending([str(lib.root)]) == []

    lib.log.unlink()
    lib.run()
    assert lib.asked() == []  # nothing changed, nothing asked


def test_a_failed_response_is_recorded_and_not_asked_again(lib):
    lib.put("Singles/bad.flac", "FAIL")
    lib.scan()

    lib.run()

    assert lib.rows()["Singles/bad.flac"]["status"] == "failed"
    assert lib.rows()["Singles/bad.flac"]["error"] == "undecodable"
    assert sound_analysis.pending([str(lib.root)]) == []


def test_unusable_embeddings_are_stored_as_a_failure_not_an_exception(lib):
    _three(lib)
    item = sound_analysis.pending([str(lib.root)])[0]
    status = sound_analysis.record(item, {"status": "ok", "embedding": "AAAA", "probe_embedding": "AAAA",
                                          "probe_start": 1.0})
    assert status == "failed"


# =============================================================================
# When an analysis still counts
# =============================================================================

def test_a_retag_keeps_the_analysis_after_one_window_matches(lib):
    _three(lib)
    lib.run()
    before = lib.rows()["Singles/b.flac"]
    lib.log.unlink()

    lib.put("Singles/b.flac", "tune-b", tags="a new comment, the length of which has changed")
    lib.scan()
    assert [i["rel"] for i in sound_analysis.pending([str(lib.root)])] == ["Singles/b.flac"]
    state = lib.run()

    assert [(e["op"], Path(e["path"]).name) for e in lib.asked()] == [("probe", "b.flac")]
    after = lib.rows()["Singles/b.flac"]
    assert state["reused"] == 1 and state["analysed"] == 0
    assert after["embedding"] == before["embedding"] and after["analysed_at"] == before["analysed_at"]
    assert after["size_bytes"] == (lib.root / "Singles/b.flac").stat().st_size != before["size_bytes"]
    assert sound_analysis.pending([str(lib.root)]) == []


def test_a_same_length_replacement_is_analysed_afresh(lib):
    _three(lib)
    lib.run()
    before = lib.rows()["Singles/b.flac"]
    lib.log.unlink()

    lib.put("Singles/b.flac", "tune-z")  # same byte length, same duration, different recording
    lib.scan()
    state = lib.run()

    assert [e["op"] for e in lib.asked()] == ["probe", "analyse"]
    after = lib.rows()["Singles/b.flac"]
    assert state["reused"] == 0 and state["analysed"] == 1
    assert after["embedding"] != before["embedding"]
    assert after["mtime_ns"] == (lib.root / "Singles/b.flac").stat().st_mtime_ns


def test_a_different_duration_is_not_even_probed(lib):
    _three(lib)
    lib.run()
    lib.log.unlink()
    lib.put("Singles/b.flac", "tune-b", tags="remastered")
    lib.scan()
    with library_index.index_conn() as conn:
        conn.execute("UPDATE library_files SET duration = 203.0 WHERE relative_path = 'Singles/b.flac'")
        conn.commit()

    lib.run()

    assert [e["op"] for e in lib.asked()] == ["analyse"]


def test_a_moved_file_is_refound_by_artist_title_and_duration(lib):
    _three(lib)
    lib.run()
    before = lib.rows()["Singles/c.flac"]
    lib.log.unlink()

    (lib.root / "Albums").mkdir()
    (lib.root / "Singles/c.flac").rename(lib.root / "Albums/c.flac")
    lib.scan()
    state = lib.run()

    assert [e["op"] for e in lib.asked()] == ["probe"]
    rows = lib.rows()
    assert "Singles/c.flac" not in rows and state["reused"] == 1
    assert rows["Albums/c.flac"]["embedding"] == before["embedding"]
    assert sound_analysis.pending([str(lib.root)]) == []


def test_a_copy_does_not_steal_the_analysis_of_a_file_still_in_the_library(lib):
    _three(lib)
    lib.run()
    lib.log.unlink()

    (lib.root / "Albums").mkdir()
    (lib.root / "Albums/c.flac").write_bytes((lib.root / "Singles/c.flac").read_bytes())
    lib.scan()
    lib.run()

    assert [e["op"] for e in lib.asked()] == ["analyse"]
    assert {"Singles/c.flac", "Albums/c.flac"} <= set(lib.rows())


def test_a_new_engine_version_means_a_new_analysis(lib, monkeypatch):
    _three(lib)
    lib.run()
    lib.log.unlink()

    monkeypatch.setattr(sound_analysis, "SOUND_ENGINE_VERSION", "2")
    assert len(sound_analysis.pending([str(lib.root)])) == 3


# =============================================================================
# Orphans
# =============================================================================

def test_orphans_are_pruned_after_a_pass_that_finished(lib):
    _three(lib)
    lib.run()
    (lib.root / "Singles/a.flac").unlink()
    lib.scan()
    assert "Singles/a.flac" in lib.rows()  # until a pass has finished

    lib.run()

    assert sorted(lib.rows()) == ["Singles/b.flac", "Singles/c.flac"]


def test_orphans_are_kept_when_the_pass_stopped_early(lib, monkeypatch):
    _three(lib)
    lib.run()
    (lib.root / "Singles/a.flac").unlink()
    lib.scan()
    lib.put("Singles/d.flac", "tune-d")
    lib.scan()
    monkeypatch.setattr(sound_analysis, "enabled", lambda: False)

    lib.run()

    assert "Singles/a.flac" in lib.rows()


def test_pruning_refuses_to_empty_a_table_the_index_has_lost(lib, monkeypatch):
    _three(lib)
    lib.run()
    for name in ("a", "b"):
        (lib.root / f"Singles/{name}.flac").unlink()
    lib.scan()
    monkeypatch.setattr(sound_analysis, "PRUNE_SHARE_FLOOR", 0)

    assert sound_analysis._prune_orphans([str(lib.root)]) == 0
    assert len(lib.rows()) == 3


def test_a_file_that_vanishes_before_its_turn_does_not_stall_the_pass(lib):
    _three(lib)
    (lib.root / "Singles/b.flac").unlink()  # the index has not noticed yet

    state = lib.run()

    assert sorted(lib.rows()) == ["Singles/a.flac", "Singles/c.flac"]
    assert state["analysed"] == 2 and sound_analysis._pass is None


# =============================================================================
# The engine misbehaving
# =============================================================================

def test_a_crashing_engine_fails_one_track_and_is_restarted(lib):
    lib.put("Singles/a.flac", "tune-a")
    lib.put("Singles/b.flac", "CRASH")
    lib.put("Singles/c.flac", "tune-c")
    lib.scan()

    state = lib.run()

    rows = lib.rows()
    assert rows["Singles/b.flac"]["status"] == "failed" and "stopped" in rows["Singles/b.flac"]["error"]
    assert rows["Singles/a.flac"]["status"] == rows["Singles/c.flac"]["status"] == "ok"
    assert len({entry["pid"] for entry in lib.asked()}) == 2  # one restart
    assert state["restarts"] == 1


def test_a_hung_engine_is_killed_at_the_track_timeout(lib, monkeypatch):
    monkeypatch.setattr(sound_analysis, "TRACK_TIMEOUT_SECONDS", 1)
    lib.put("Singles/a.flac", "HANG")
    lib.put("Singles/b.flac", "tune-b")
    lib.scan()

    lib.run()

    rows = lib.rows()
    assert rows["Singles/a.flac"]["status"] == "failed" and "no answer" in rows["Singles/a.flac"]["error"]
    assert rows["Singles/b.flac"]["status"] == "ok"


def test_an_engine_that_cannot_start_stops_the_pass_without_marking_anything(lib, monkeypatch):
    _three(lib)
    monkeypatch.setattr(sound_analysis, "_engine_command", lambda basic: ["/nonexistent/engine"])

    lib.run()

    assert lib.rows() == {} and sound_analysis._pass is None


def test_an_engine_that_dies_every_time_gives_up(lib, monkeypatch):
    monkeypatch.setattr(sound_analysis, "MAX_CONSECUTIVE_CRASHES", 2)
    for name in "abcd":
        lib.put(f"Singles/{name}.flac", "CRASH")
    lib.scan()

    lib.run()

    assert len(lib.rows()) == 2 and sound_analysis._pass is None


def test_the_engine_is_run_under_nice_and_ionice_when_there_is_one(monkeypatch):
    monkeypatch.setattr(sound_analysis.shutil, "which", lambda name: "/usr/bin/ionice")
    command = sound_analysis._engine_command(basic=True)
    assert command[:6] == ["nice", "-n", "19", "ionice", "-c3", sound_analysis.SOUND_ANALYSER_PYTHON]
    assert command[-3:] == ["--models", str(sound_analysis.SOUND_MODELS_DIR), "--basic"]

    monkeypatch.setattr(sound_analysis.shutil, "which", lambda name: None)
    command = sound_analysis._engine_command(basic=False)
    assert command[:4] == ["nice", "-n", "19", sound_analysis.SOUND_ANALYSER_PYTHON]
    assert "ionice" not in command and "--basic" not in command


# =============================================================================
# Manners
# =============================================================================

def test_the_pass_waits_while_something_else_is_busy_then_carries_on(lib, monkeypatch):
    _three(lib)
    answers = iter(["downloads are running", "downloads are running", "a Bulk Import is running"])
    asked_while_busy = []
    pauses = []
    monkeypatch.setattr(sound_analysis, "busy_reason", lambda: next(answers, None))
    monkeypatch.setattr(sound_analysis, "_sleep", lambda seconds: (pauses.append(seconds), asked_while_busy.append(len(lib.asked()))))

    state = lib.run()

    assert len(pauses) == 3 and asked_while_busy == [0, 0, 0]  # nothing analysed during the wait
    assert state["analysed"] == 3


def test_busy_reason_reads_each_signal_and_survives_one_that_will_not_answer(monkeypatch):
    from library import lossless_check
    monkeypatch.setattr(sound_analysis, "_downloads_active", lambda: False)
    monkeypatch.setattr(sound_analysis, "_bulk_import_active", lambda: False)
    monkeypatch.setattr(sound_analysis, "_transcode_active", lambda: False)
    assert sound_analysis.busy_reason() is None

    monkeypatch.setattr(sound_analysis, "_downloads_active", lambda: True)
    assert "downloads" in sound_analysis.busy_reason()

    def locked():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sound_analysis, "_downloads_active", locked)
    monkeypatch.setattr(sound_analysis, "_bulk_import_active", lambda: True)
    assert "Bulk Import" in sound_analysis.busy_reason()

    monkeypatch.setattr(sound_analysis, "_bulk_import_active", lambda: False)
    monkeypatch.setattr(sound_analysis, "_transcode_active", lambda: True)
    assert "transcode" in sound_analysis.busy_reason()

    monkeypatch.setattr(sound_analysis, "_transcode_active", lambda: False)
    monkeypatch.setitem(lossless_check._passes, "/music", {"checked": 0})
    assert "lossless" in sound_analysis.busy_reason()


def test_a_fresh_transcode_part_file_counts_as_busy(tmp_path, monkeypatch):
    from library import player_transcode
    monkeypatch.setattr(player_transcode, "cache_dir", lambda: tmp_path)
    assert not sound_analysis._transcode_active()
    (tmp_path / "abc.mp3.part").write_bytes(b"x")
    assert sound_analysis._transcode_active()
    os.utime(tmp_path / "abc.mp3.part", (1, 1))
    assert not sound_analysis._transcode_active()


def test_switching_it_off_stops_within_one_track(lib, monkeypatch):
    _three(lib)
    monkeypatch.setattr(sound_analysis, "enabled", lambda: len(lib.asked()) < 1)

    lib.run()

    assert len(lib.rows()) == 1 and sound_analysis._pass is None


def test_start_pass_needs_the_setting_the_engine_and_something_to_do(lib, monkeypatch):
    _three(lib)
    started = []
    monkeypatch.setattr(sound_analysis, "spawn_daemon_thread", lambda fn, *args: started.append(args))
    monkeypatch.setattr(sound_analysis, "models_ready", lambda: True)
    roots = [str(lib.root)]

    monkeypatch.setattr(sound_analysis, "enabled", lambda: False)
    assert not sound_analysis.start_pass(roots)
    monkeypatch.setattr(sound_analysis, "enabled", lambda: True)
    monkeypatch.setattr(sound_analysis, "available", lambda: False)
    assert not sound_analysis.start_pass(roots)
    monkeypatch.setattr(sound_analysis, "available", lambda: True)
    assert not sound_analysis.start_pass([])
    assert sound_analysis.start_pass(roots)
    assert not sound_analysis.start_pass(roots)  # one pass at a time
    assert started == [(roots,)]


def test_start_pass_stays_quiet_once_everything_is_analysed(lib, monkeypatch):
    _three(lib)
    lib.run()
    monkeypatch.setattr(sound_analysis, "models_ready", lambda: True)
    assert not sound_analysis.start_pass([str(lib.root)])


# =============================================================================
# Weights, and basic mode
# =============================================================================

class _Weights:
    """A real local web server for the weights, so the real download code runs."""

    def __init__(self, files):
        self.files = files
        self.hits = []
        weights = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                weights.hits.append(self.path)
                body = weights.files.get(self.path.lstrip("/"))
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def manifest(self, **overrides):
        return [
            {"name": name, "file": f"{name}.pb", "url": f"{self.url}/{name}.pb",
             "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body), "kind": "head"}
            | overrides.get(name, {})
            for name, body in ((n.removesuffix(".pb"), b) for n, b in self.files.items())
        ]

    def close(self):
        self.server.shutdown()


@pytest.fixture
def weights(tmp_path, monkeypatch):
    server = _Weights({"effnet.pb": b"e" * 5000, "mood.pb": b"m" * 700})
    monkeypatch.setattr(sound_analysis, "SOUND_MODELS_DIR", tmp_path / "models")
    monkeypatch.setattr(sound_analysis, "_manifest", server.manifest)
    monkeypatch.setattr(sound_analysis, "_verified", {})
    monkeypatch.setattr(sound_analysis, "_models", {"state": "unknown", "error": None, "last_attempt": 0.0})
    yield server
    server.close()


def test_the_weights_are_downloaded_verified_and_renamed_into_place(weights, tmp_path, monkeypatch):
    monkeypatch.setattr(sound_analysis, "enabled", lambda: True)
    assert not sound_analysis.models_ready()

    assert sound_analysis.ensure_models()

    models = tmp_path / "models"
    assert sorted(p.name for p in models.iterdir()) == ["effnet.pb", "mood.pb"]  # no .part left behind
    assert (models / "effnet.pb").read_bytes() == b"e" * 5000
    assert sound_analysis.models_ready()
    hits = len(weights.hits)
    assert sound_analysis.ensure_models() and len(weights.hits) == hits  # nothing fetched twice


def test_a_corrupt_weights_file_is_replaced(weights, tmp_path, monkeypatch):
    monkeypatch.setattr(sound_analysis, "enabled", lambda: True)
    sound_analysis.ensure_models()
    (tmp_path / "models" / "mood.pb").write_bytes(b"x" * 700)  # right size, wrong bytes
    monkeypatch.setattr(sound_analysis, "_verified", {})
    assert not sound_analysis.models_ready()

    assert sound_analysis.ensure_models()
    assert (tmp_path / "models" / "mood.pb").read_bytes() == b"m" * 700


def test_a_download_that_fails_its_checksum_is_never_kept(weights, tmp_path, monkeypatch):
    monkeypatch.setattr(sound_analysis, "enabled", lambda: True)
    monkeypatch.setattr(sound_analysis, "_manifest", lambda: weights.manifest(mood={"sha256": "0" * 64}))

    assert not sound_analysis.ensure_models()

    assert not (tmp_path / "models" / "mood.pb").exists()
    assert not list((tmp_path / "models").glob("*.part"))
    assert "checksum" in sound_analysis._models["error"]
    # and no hammering: the retry waits
    hits = len(weights.hits)
    assert not sound_analysis.ensure_models() and len(weights.hits) == hits


def test_without_weights_the_engine_runs_basic_and_the_tracks_are_redone_when_they_arrive(
        tmp_path, monkeypatch, weights):
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    library_index.reset_for_tests()
    library = _Library(tmp_path / "music")
    library.log = tmp_path / "engine.log"
    monkeypatch.setenv("FAKE_ENGINE_LOG", str(library.log))
    commands = []

    def command(basic):
        commands.append(basic)
        return [sys.executable, str(FAKE_ENGINE)] + (["--basic"] if basic else [])

    monkeypatch.setattr(sound_analysis, "_engine_command", command)
    monkeypatch.setattr(sound_analysis, "enabled", lambda: True)
    monkeypatch.setattr(sound_analysis, "available", lambda: True)
    monkeypatch.setattr(sound_analysis, "busy_reason", lambda: None)
    monkeypatch.setattr(sound_analysis, "_play_counts", lambda: {})
    _three(library)

    # The weights cannot be reached.
    real_stream = httpx.stream

    def unreachable(*args, **kwargs):
        raise httpx.ConnectError("no route to the weights")

    monkeypatch.setattr(sound_analysis.httpx, "stream", unreachable)
    state = library.run()

    assert state["mode"] == "basic" and commands == [True]
    assert {row["status"] for row in library.rows().values()} == {"basic"}
    assert library.rows()["Singles/a.flac"]["embedding"] is None
    assert library.rows()["Singles/a.flac"]["tempo"] == 77.1
    roots = [str(library.root)]
    assert sound_analysis.pending(roots, full=False) == []  # basic is as good as it gets for now
    info = sound_analysis.status(roots)
    assert info["mode"] == "basic" and info["analysed"] == 3 and info["models"]["state"] == "failed"

    # Later, the weights are reachable and the retry window has passed.
    monkeypatch.setattr(sound_analysis.httpx, "stream", real_stream)
    sound_analysis._models["last_attempt"] = 0.0
    assert len(sound_analysis.pending(roots, full=True)) == 3
    state = library.run()

    assert state["mode"] == "full" and commands == [True, False]
    assert {row["status"] for row in library.rows().values()} == {"ok"}
    assert sound_analysis.status(roots)["mode"] == "full"
    library_index.reset_for_tests()


def test_an_engine_that_refuses_the_models_is_treated_as_basic(lib, monkeypatch):
    _three(lib)
    monkeypatch.setenv("FAKE_ENGINE_BASIC", "1")

    state = lib.run()

    assert state["mode"] == "basic"
    assert {row["status"] for row in lib.rows().values()} == {"basic"}


def test_a_basic_pass_never_replaces_a_full_analysis(lib, monkeypatch):
    _three(lib)
    lib.run()
    lib.put("Singles/a.flac", "tune-a", tags="retagged while the weights were away")
    lib.scan()
    monkeypatch.setattr(sound_analysis, "ensure_models", lambda: False)

    lib.run()

    assert lib.rows()["Singles/a.flac"]["status"] == "ok"


# =============================================================================
# For Settings
# =============================================================================

def test_status_counts_what_is_analysed_and_what_is_left(lib, monkeypatch):
    _three(lib)
    lib.put("Singles/bad.flac", "FAIL")
    lib.scan()
    monkeypatch.setattr(sound_analysis, "models_ready", lambda: True)
    roots = [str(lib.root)]

    before = sound_analysis.status(roots)
    assert (before["analysed"], before["failed"], before["total"], before["running"]) == (0, 0, 4, False)
    assert before["enabled"] and before["available"] and before["mode"] == "full"

    lib.run()
    after = sound_analysis.status(roots)
    assert (after["analysed"], after["failed"], after["total"]) == (3, 1, 4)


def test_status_gives_a_rough_time_remaining_once_it_has_a_pace(lib, monkeypatch):
    _three(lib)
    monkeypatch.setattr(sound_analysis, "models_ready", lambda: True)
    sound_analysis._pass = {"processed": 4, "worked": 20.0, "mode": "full", "paused": "downloads are running"}

    info = sound_analysis.status([str(lib.root)])

    assert info["running"] and info["paused"] == "downloads are running"
    assert info["seconds_remaining"] == 15  # three left at five seconds each


def test_previews_are_stored_in_their_own_table(lib):
    response = {"status": "ok", "duration": 30.0, "basics": {"tempo": 90.0}, "intensity": 0.5, "mood": 0.5,
                "heads": {}, "windows": [], "embedding": fake.vector("p", "mean"), "probe_start": 1.0,
                "probe_embedding": fake.vector("p", 1.0)}

    assert sound_analysis.record_preview("12345", response, 30.0) == "ok"

    with library_index.index_conn() as conn:
        assert conn.execute("SELECT status, tempo FROM preview_sound WHERE deezer_track_id = '12345'").fetchone() == ("ok", 90.0)
        conn.execute("UPDATE preview_sound SET analysed_at = '2020-01-01T00:00:00+00:00'")
        conn.commit()
    sound_analysis._prune_orphans([str(lib.root)])
    with library_index.index_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM preview_sound").fetchone()[0] == 0


def test_cosine_of_float16_blobs():
    import base64
    a = base64.b64decode(fake.vector("x", 1))
    assert sound_analysis.cosine(a, a) == pytest.approx(1.0, abs=1e-3)
    assert sound_analysis.cosine(a, base64.b64decode(fake.vector("y", 1))) < 0.2
    assert sound_analysis.cosine(a, b"") == 0.0


def test_the_setting_is_on_by_default_with_an_env_override():
    from core.settings import SETTINGS_SCHEMA
    assert SETTINGS_SCHEMA["sound_analysis_enabled"] == {
        "type": "bool", "default": True, "env": "SOUND_ANALYSIS_ENABLED",
    }


def test_analyse_one_hears_a_single_file_now_and_then_says_already(lib, monkeypatch):
    monkeypatch.setattr(sound_analysis, "models_ready", lambda: True)
    _three(lib)
    root = str(lib.root)

    assert sound_analysis.analyse_one(root, "Singles/b.flac") == "ok"
    assert sorted(lib.rows()) == ["Singles/b.flac"]
    assert sound_analysis.analyse_one(root, "Singles/b.flac") == "already"
    assert sound_analysis.analyse_one(root, "Singles/missing.flac") is None
