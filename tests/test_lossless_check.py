"""The lossless check: reading the FLAC Verifier's verdicts, and what they are allowed to change.

The engine itself never runs here (it lives in the image's own environment);
its answers are stood in by result lines shaped like the ones it gave on Karl's
library in the trial of 2026-11-16. The slow suite runs the real one.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.constants import TIER_LOSSLESS, TIER_LOSSY_128, TIER_LOSSY_192
from library import library_index, lossless_check
from library.upgrades import effective_tier


def _raw(verdict, families=(), lattice=None, problems=(), score=0.5, error=None, ceiling=20000, nyquist=22050):
    if error:
        return {"error": error}
    return {
        "veredicto": verdict, "score": score, "problemas": list(problems),
        "evidencias_forenses": ["Spectral ceiling 20.0 kHz"],
        "esp": {"familias_evidencia_lossy": list(families), "mdct_lattice_family": lattice,
                "techo_hz": ceiling, "nyquist": nyquist},
    }


# =============================================================================
# Reading a verdict
# =============================================================================

@pytest.mark.parametrize("raw, verdict, codec", [
    (_raw("GENUINE LOSSLESS", score=0.92), "genuine", None),
    (_raw("PROBABLY LOSSLESS"), "probably_genuine", None),
    (_raw("PROBABLE UPSCALE", ["filterbank_lattice", "spectral_cutoff"], "PQMF-576 (MP3)"), "transcode", "mp3"),
    (_raw("PROBABLE UPSCALE", ["filterbank_lattice"], "MDCT-1024 (Vorbis/AAC)"), "transcode", "aac"),
    (_raw("PROBABLE UPSCALE", ["filterbank_lattice"], "CELT-960 (Opus)"), "transcode", "opus"),
    # A cut-off says lossy without saying which codec.
    (_raw("PROBABLE UPSCALE", ["spectral_cutoff"]), "transcode", "lossy"),
    # 16-bit audio in a 24-bit file is still lossless, just not hi-res.
    (_raw("PROBABLE UPSCALE", ["bit_depth_container"]), "padded", None),
    (_raw("SUSPICIOUS", ["bit_depth_container"]), "padded", None),
    # A 96 kHz file that stops at CD bandwidth is an upsampled CD, not an MP3
    # (a Peel session in the trial: ceiling 21.1 kHz).
    (_raw("PROBABLE UPSCALE", ["spectral_cutoff"], ceiling=21141, nyquist=48000), "padded", None),
    # ...but a hi-res file cut off where encoders cut is still a transcode,
    (_raw("PROBABLE UPSCALE", ["spectral_cutoff"], ceiling=20004, nyquist=48000), "transcode", "lossy"),
    # and so is a 48 kHz Opus fake, whose Nyquist is no higher than Opus's own.
    (_raw("PROBABLE UPSCALE", ["spectral_cutoff"], ceiling=20027, nyquist=24000), "transcode", "lossy"),
    (_raw("SUSPICIOUS", ["temporal_modulation"]), "suspicious", None),
    (_raw(None, error="Not a valid FLAC signature"), "unreadable", None),
])
def test_engine_verdicts_in_our_words(raw, verdict, codec):
    check = lossless_check.interpret(raw)
    assert check["verdict"] == verdict
    assert check["codec"] == codec


def test_the_reason_is_the_engines_own_problems_or_else_its_evidence():
    assert lossless_check.interpret(_raw("SUSPICIOUS", problems=["Side channel collapses"]))["detail"] == "Side channel collapses"
    assert lossless_check.interpret(_raw("GENUINE LOSSLESS"))["detail"] == "Spectral ceiling 20.0 kHz"


def test_labels_never_say_from():
    # The label goes into SOURCE_QUALITY, where the tag reader takes the word
    # after "from" for the origin codec. "Lossy transcode from lossy" would be
    # read as a file whose origin codec is LOSSY, and so on.
    for verdict in lossless_check.LABELS:
        for codec in (None, "mp3", "lossy"):
            assert "from" not in lossless_check.label({"verdict": verdict, "codec": codec}).lower()
    assert lossless_check.label({"verdict": "transcode", "codec": "mp3"}) == "Probable MP3 transcode"
    assert lossless_check.label({"verdict": "transcode", "codec": "lossy"}) == "Probable lossy transcode"
    assert lossless_check.label(None) == "Not checked"


# =============================================================================
# Asking the engine
# =============================================================================

def _engine_says(monkeypatch, stdout="", returncode=0, stderr="", raises=None):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if raises:
            raise raises
        return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)

    monkeypatch.setattr(lossless_check.subprocess, "run", run)
    return calls


def _lines(*items):
    return "\n".join(json.dumps(item) for item in items)


def test_one_file_one_engine_run_low_priority_no_cache(monkeypatch, tmp_path):
    result = {"tipo": "resultado", **_raw("PROBABLE UPSCALE", ["filterbank_lattice"], "PQMF-576 (MP3)")}
    calls = _engine_says(monkeypatch, _lines({"tipo": "inicio", "total": 1}, result, {"tipo": "fin"}))

    check = lossless_check.check_file(tmp_path / "song.flac")

    assert check["verdict"] == "transcode"
    argv, kwargs = calls[0]
    assert argv[:3] == ["nice", "-n", "19"]
    assert "--no-cache" in argv and str(tmp_path / "song.flac") in argv
    assert kwargs["timeout"] == lossless_check.LOSSLESS_CHECK_TIMEOUT_SECONDS


def test_an_engine_that_gives_no_verdict_is_broken_not_a_bad_file(monkeypatch, tmp_path):
    _engine_says(monkeypatch, _lines({"tipo": "error", "mensaje": "Invalid path"}), returncode=1)
    with pytest.raises(lossless_check.EngineUnavailable):
        lossless_check.check_file(tmp_path / "song.flac")

    _engine_says(monkeypatch, raises=FileNotFoundError("no python here"))
    with pytest.raises(lossless_check.EngineUnavailable):
        lossless_check.check_file(tmp_path / "song.flac")


def test_a_file_that_takes_too_long_is_unreadable_not_fatal(monkeypatch, tmp_path):
    _engine_says(monkeypatch, raises=subprocess.TimeoutExpired("python", 300))
    assert lossless_check.check_file(tmp_path / "song.flac")["verdict"] == "unreadable"


def test_downloads_are_checked_only_when_asked_and_never_fail_over_it(monkeypatch, tmp_path):
    flac = tmp_path / "song.flac"
    monkeypatch.setattr(lossless_check, "available", lambda: True)
    monkeypatch.setattr(lossless_check, "enabled", lambda: False)
    assert lossless_check.check_download(flac) is None

    monkeypatch.setattr(lossless_check, "enabled", lambda: True)
    assert lossless_check.check_download(tmp_path / "song.opus") is None

    def broken(path):
        raise lossless_check.EngineUnavailable("exit 1")

    monkeypatch.setattr(lossless_check, "check_file", broken)
    assert lossless_check.check_download(flac) is None


# =============================================================================
# The background pass
# =============================================================================

class _Probe:
    def __call__(self, path):
        return {"codec": "flac" if path.suffix == ".flac" else "opus", "bitrate_kbps": 900,
                "duration": 200.0, "source": None, "source_quality": None, "source_codec": None,
                "source_bitrate_kbps": 0, "file_id": None, "artist": "Artist", "title": path.stem}


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", tmp_path / "index.db")
    library_index.reset_for_tests()
    root = tmp_path / "music"
    (root / "Singles").mkdir(parents=True)
    for name in ("fake.flac", "real.flac", "listening.opus"):
        (root / "Singles" / name).write_bytes(b"audio")
    library_index.reconcile(root, probe=_Probe())
    noted = []
    monkeypatch.setattr(lossless_check.audio_provenance, "note_lossless_check",
                        lambda *args: noted.append(args))
    monkeypatch.setattr(lossless_check, "available", lambda: True)
    monkeypatch.setattr(lossless_check, "enabled", lambda: True)
    yield SimpleNamespace(root=root, noted=noted)
    library_index.reset_for_tests()


def _verdicts(monkeypatch):
    asked = []

    def check(path):
        asked.append(path.name)
        if path.name == "fake.flac":
            return {"verdict": "transcode", "score": 0.0, "codec": "mp3", "detail": "MP3 lattice"}
        return {"verdict": "genuine", "score": 0.9, "codec": None, "detail": ""}

    monkeypatch.setattr(lossless_check, "check_file", check)
    return asked


def _run(root):
    lossless_check._passes[str(root)] = {"checked": 0}
    lossless_check._run_pass(str(root))


def test_a_pass_checks_each_flac_once_and_tells_the_report(library, monkeypatch):
    asked = _verdicts(monkeypatch)

    _run(library.root)

    assert sorted(asked) == ["fake.flac", "real.flac"]  # never the Opus
    assert lossless_check.transcodes(library.root) == {"Singles/fake.flac": "mp3"}
    assert sorted(note[2] for note in library.noted) == ["genuine", "transcode"]
    assert lossless_check.status(library.root)["counts"] == {"genuine": 1, "transcode": 1}
    assert str(library.root) not in lossless_check._passes

    asked.clear()
    _run(library.root)
    assert asked == []  # nothing new, nothing asked


def test_switching_the_check_off_stops_a_pass(library, monkeypatch):
    asked = _verdicts(monkeypatch)
    monkeypatch.setattr(lossless_check, "enabled", lambda: False)
    _run(library.root)
    assert asked == []


def test_a_broken_engine_stops_the_pass_instead_of_marking_every_file(library, monkeypatch):
    def broken(path):
        raise lossless_check.EngineUnavailable("exit 1: ModuleNotFoundError: numpy")

    monkeypatch.setattr(lossless_check, "check_file", broken)
    _run(library.root)
    assert lossless_check.current(library.root) == {}
    assert len(lossless_check.pending(library.root)) == 2


def test_a_pass_starts_only_when_on_installed_and_needed(library, monkeypatch):
    started = []
    monkeypatch.setattr(lossless_check, "spawn_daemon_thread", lambda fn, root: started.append(root))

    monkeypatch.setattr(lossless_check, "available", lambda: False)
    assert not lossless_check.start_pass(library.root)
    monkeypatch.setattr(lossless_check, "available", lambda: True)
    assert lossless_check.start_pass(library.root)
    assert not lossless_check.start_pass(library.root)  # one at a time
    lossless_check._passes.clear()
    assert started == [str(library.root)]


def test_a_file_gone_since_the_index_looked_is_not_put_to_the_engine(library, monkeypatch):
    asked = _verdicts(monkeypatch)
    (library.root / "Singles" / "fake.flac").unlink()
    _run(library.root)
    assert asked == ["real.flac"]
    assert lossless_check.current(library.root)["Singles/fake.flac"]["verdict"] == "unreadable"


# =============================================================================
# What a verdict changes: the upgrade tier
# =============================================================================

def test_a_probable_transcode_ranks_as_lossy():
    assert effective_tier("flac", 900, None) == TIER_LOSSLESS
    assert effective_tier("flac", 900, None, detected_codec="mp3") == TIER_LOSSY_192


def test_the_check_outranks_a_claim_of_lossless():
    # Soulseek said FLAC; the audio says MP3.
    assert effective_tier("flac", 900, "FLAC 44.1kHz 16bit", "flac", detected_codec="mp3") == TIER_LOSSY_192


def test_a_recorded_lossy_origin_keeps_what_it_knows():
    # Already known lossy, and at what bitrate; the check adds nothing.
    assert effective_tier("flac", 900, None, "opus", 130, detected_codec="mp3") == TIER_LOSSY_128


def test_a_checked_download_label_still_reads_as_lossless_when_it_is():
    label = f"FLAC 44.1kHz 16bit, checked: {lossless_check.label({'verdict': 'genuine'}).lower()}"
    assert effective_tier("flac", 900, label) == TIER_LOSSLESS


def test_the_audit_reads_a_detected_codec_as_lossy():
    from library.audio_provenance import classify_provenance
    for codec in ("mp3", "aac", "opus", "lossy"):
        result = classify_provenance({"codec": "flac", "source_codec": codec, "source": "soulseek",
                                      "source_quality": "FLAC 44.1kHz 16bit, checked: probable lossy transcode"})
        assert result["classification"] == "known_lossy_transcode", codec


def test_the_setting_is_off_unless_asked():
    from core.settings import SETTINGS_SCHEMA
    assert SETTINGS_SCHEMA["lossless_check_enabled"] == {
        "type": "bool", "default": False, "env": "LOSSLESS_CHECK_ENABLED",
    }


def test_the_pinned_engine_is_the_one_the_dockerfile_installs():
    dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text()
    commit = lossless_check.LOSSLESS_CHECK_ENGINE_VERSION.split()[-1]
    assert f"flac-verifier/tar.gz/{commit}" in dockerfile


def test_a_locked_index_costs_the_report_its_verdicts_not_the_report(library, monkeypatch):
    import sqlite3
    from contextlib import contextmanager

    @contextmanager
    def locked(**kwargs):
        raise sqlite3.OperationalError("database is locked")
        yield

    lossless_check._ensure_table()
    monkeypatch.setattr(lossless_check.library_index, "index_conn", locked)
    assert lossless_check.current(library.root) == {}
    assert lossless_check.pending(library.root) == []
    assert lossless_check.status(library.root)["checked"] == 0
