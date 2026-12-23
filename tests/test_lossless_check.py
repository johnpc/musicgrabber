"""The lossless check: reading the FLAC Verifier's verdicts, and what they are allowed to change.

The engine itself never runs here (it is a binary that only the image carries);
its answers are stood in by result lines shaped like the ones it gave on Karl's
library in the trials of 2026-11-16 and 2026-12-03. The slow suite runs the real one.
"""

import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.constants import TIER_LOSSLESS, TIER_LOSSY_128, TIER_LOSSY_192
from library import library_index, lossless_check
from library.upgrades import effective_tier


def _raw(verdict, families=(), lattice=None, problems=(), score=0.5, error=None, ceiling=20000, nyquist=22050,
         codes=()):
    if error:
        return {"error": error}
    return {
        "veredicto": verdict, "score": score, "problemas": list(problems),
        "evidencias_forenses": ["Spectral ceiling 20.0 kHz"],
        # finding_codes arrived in v2.10.3, typed beside the problems; a few name the codec.
        "esp": {"familias_evidencia_lossy": list(families), "mdct_lattice_family": lattice,
                "techo_hz": ceiling, "nyquist": nyquist, "finding_codes": list(codes)},
    }


# =============================================================================
# Reading a verdict
# =============================================================================

def _convicted(families=(), action="convicted_lossy", codes=("album_lossy_consistency",)):
    raw = _raw("PROBABLE UPSCALE", families, codes=codes)
    if action:
        raw["album_coherence_action"] = action
    return raw


@pytest.mark.parametrize("raw, verdict", [
    # The FLAC Verifier's author, reviewing album mode: coherence convicts a
    # borderline track on a lossy album without adding a lossy family to it,
    (_convicted(), "transcode"),
    (_convicted(["bit_depth_container"]), "transcode"),  # a 24-bit file is still convicted,
    (_convicted(action=None), "transcode"),  # and the finding code alone says so too.
    # A hi-res upscale conviction is a lossless master padded up: Padded is right.
    (_convicted(action="convicted_hires_upscale", codes=()), "padded"),
])
def test_a_track_its_lossy_album_convicts_is_a_transcode(raw, verdict):
    check = lossless_check.interpret(raw)
    assert check["verdict"] == verdict
    if verdict == "transcode":
        assert check["codec"] == "lossy"
        assert check["detail"].startswith("Borderline on its own, but the rest of its album is lossy")


@pytest.mark.parametrize("raw, verdict, codec", [
    (_raw("GENUINE LOSSLESS", score=0.92), "genuine", None),
    (_raw("PROBABLY LOSSLESS"), "probably_genuine", None),
    (_raw("PROBABLE UPSCALE", ["filterbank_lattice", "spectral_cutoff"], "PQMF-576 (MP3)"), "transcode", "mp3"),
    (_raw("PROBABLE UPSCALE", ["filterbank_lattice"], "MDCT-1024 (Vorbis/AAC)"), "transcode", "vorbis/aac"),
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
    # What v2.10.6 said on 2026-11-23 about a real CD rip and about MP3-128 and
    # Opus-96 fakes made from real FLACs, exactly as v2.9.9 said it before. The
    # MP3 fake names no lattice, but its sfb21 islands name MP3 all the same.
    (_raw("PROBABLE UPSCALE", ["spectral_cutoff", "temporal_modulation", "bit_depth_container"],
          score=0.0, ceiling=15956,
          codes=["artificial_cutoff", "cutoff_jitter", "mp3_sfb21_islands", "container_not_backed"]),
     "transcode", "mp3"),
    (_raw("PROBABLE UPSCALE", ["temporal_modulation", "filterbank_lattice", "bit_depth_container"],
          "CELT-960 (Opus)", score=0.0, ceiling=18971,
          codes=["psychoacoustic_mod_20k", "lapped_codec_lattice", "container_not_backed"]),
     "transcode", "opus"),
    (_raw("GENUINE LOSSLESS", score=1.0, ceiling=21447), "genuine", None),
    # Engine 17's harmonic exciter and AI bandwidth extension family is a lossy
    # source too, not a padded one,
    (_raw("PROBABLE UPSCALE", ["spectral_envelope"], codes=["spectral_folding_bwe"]), "transcode", "lossy"),
    # and it spoils the upsampled-CD excuse a bare cut-off would get.
    (_raw("PROBABLE UPSCALE", ["spectral_cutoff", "spectral_envelope"], ceiling=21141, nyquist=48000),
     "transcode", "lossy"),
    # What v4.1.3 said on 2026-12-03 about a hi-res Cat Power FLAC that v2.10.6
    # could only call lossy: the lattice turned up as well.
    (_raw("PROBABLE UPSCALE", ["spectral_cutoff", "filterbank_lattice"], "MDCT-1024 (Vorbis/AAC)", score=0.0,
          codes=["hires_below_cd", "hires_no_ultrasonic", "nyquist_brickwall", "hires_upscale_cutoff",
                 "lapped_codec_lattice"]),
     "transcode", "vorbis/aac"),
])
def test_engine_verdicts_in_our_words(raw, verdict, codec):
    check = lossless_check.interpret(raw)
    assert check["verdict"] == verdict
    assert check["codec"] == codec


# Combinations of typed findings from transcodes with no lattice.
_CUT = ["spectral_cutoff", "temporal_modulation"]


@pytest.mark.parametrize("codes, codec", [
    # An Opus-64 fake made from a real FLAC: the 20 kHz shelf, and no lattice.
    (["artificial_cutoff", "psychoacoustic_mod_20k", "opus_20k_cutoff", "container_not_backed"], "opus"),
    # An SBR finding the verifier reported on a library FLAC of unknown origin.
    (["sbr_replica"], "aac"),
    (["artificial_cutoff", "mp3_sfb21_islands"], "mp3"),
    # The engine raises the 20 kHz shelf for MP3 and AAC too once their own
    # signature is there, so the shelf never outvotes them,
    (["mp3_sfb21_islands", "opus_20k_cutoff"], "mp3"),
    (["sbr_replica", "opus_20k_cutoff"], "aac"),
    # but two codecs at once is no answer at all.
    (["mp3_sfb21_islands", "sbr_replica"], "lossy"),
    (["mp3_sfb21_islands", "sbr_replica", "opus_20k_cutoff"], "lossy"),
    # A cut-off and some jitter say lossy without saying which (an MP3-192 fake).
    (["artificial_cutoff", "cutoff_jitter", "container_not_backed"], "lossy"),
    ([], "lossy"),
])
def test_finding_codes_name_the_codec_when_the_lattice_does_not(codes, codec):
    assert lossless_check.interpret(_raw("PROBABLE UPSCALE", _CUT, codes=codes))["codec"] == codec


def test_sbr_evidence_blocks_opus_when_the_exciter_finding_hides_the_sbr_code():
    raw = _raw("PROBABLE UPSCALE", _CUT, codes=["exciter_rectification", "opus_20k_cutoff"])
    raw["esp"]["sbr_qmf_detectado"] = True
    assert lossless_check.interpret(raw)["codec"] == "lossy"


def test_the_lattice_outranks_the_finding_codes():
    # An MP3-320 fake: the lattice says MP3, and the engine's 20 kHz shelf rode along.
    raw = _raw("PROBABLE UPSCALE", ["filterbank_lattice", "temporal_modulation", "spectral_cutoff"],
               "PQMF-576 (MP3)", codes=["psychoacoustic_mod_20k", "lapped_codec_lattice", "opus_20k_cutoff"])
    assert lossless_check.interpret(raw)["codec"] == "mp3"
    raw = _raw("PROBABLE UPSCALE", ["filterbank_lattice"], "MDCT-1024 (Vorbis/AAC)", codes=["mp3_sfb21_islands"])
    assert lossless_check.interpret(raw)["codec"] == "vorbis/aac"


def test_the_shared_shelf_does_not_relabel_a_musepack_lattice_as_opus():
    raw = _raw("PROBABLE UPSCALE", ["filterbank_lattice", "spectral_cutoff"],
               "PQMF-32 (Musepack)", codes=["lapped_codec_lattice", "opus_20k_cutoff"])
    assert lossless_check.interpret(raw)["codec"] == "lossy"


def test_finding_codes_from_an_older_engine_or_none_at_all():
    raw = _raw("PROBABLE UPSCALE", _CUT)
    del raw["esp"]["finding_codes"]  # before v2.10.3
    assert lossless_check.interpret(raw)["codec"] == "lossy"
    raw["esp"]["finding_codes"] = None
    assert lossless_check.interpret(raw)["codec"] == "lossy"


def test_a_codec_is_named_only_for_a_transcode():
    for verdict in ("GENUINE LOSSLESS", "SUSPICIOUS", "PROBABLY LOSSLESS"):
        check = lossless_check.interpret(_raw(verdict, ["temporal_modulation"], codes=["mp3_sfb21_islands"]))
        assert check["codec"] is None
    check = lossless_check.interpret(_raw("PROBABLE UPSCALE", ["bit_depth_container"], codes=["opus_20k_cutoff"]))
    assert check["verdict"] == "padded" and check["codec"] is None


def test_nothing_measurable_is_could_not_check_not_suspicious():
    raw = _raw("indeterminate", score=0.0)
    raw["notes"] = ["Spectral analysis skipped: Audio too short"]
    check = lossless_check.interpret(raw)
    assert check == {"verdict": "unreadable", "score": None, "codec": None,
                     "detail": "Spectral analysis skipped: Audio too short"}
    raw = _raw("indeterminate", score=0.0)
    raw["evidencias_forenses"] = []
    assert lossless_check.interpret(raw)["detail"] == "The checker could not judge this file"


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
    assert lossless_check.label({"verdict": "transcode", "codec": "vorbis/aac"}) == "Probable Vorbis/AAC transcode"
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
    assert argv[:4] == ["nice", "-n", "19", lossless_check.LOSSLESS_CHECK_BINARY]
    assert argv[argv.index("--workers") + 1] == "1"
    assert "--no-cache" in argv and str(tmp_path / "song.flac") in argv
    assert kwargs["timeout"] == lossless_check.LOSSLESS_CHECK_TIMEOUT_SECONDS


@pytest.mark.parametrize("returncode", [0, 1])
def test_an_engine_that_gives_no_verdict_is_broken_not_a_bad_file(monkeypatch, tmp_path, returncode):
    # The Rust engine reports a bad path on stdout and still exits 0.
    _engine_says(monkeypatch, _lines({"tipo": "error", "mensaje": "Invalid path"}), returncode=returncode)
    with pytest.raises(lossless_check.EngineUnavailable):
        lossless_check.check_file(tmp_path / "song.flac")

    _engine_says(monkeypatch, raises=FileNotFoundError("no engine here"))
    with pytest.raises(lossless_check.EngineUnavailable):
        lossless_check.check_file(tmp_path / "song.flac")


def test_a_file_that_takes_too_long_is_unreadable_not_fatal(monkeypatch, tmp_path):
    _engine_says(monkeypatch, raises=subprocess.TimeoutExpired("flac-verifier-rs", 300))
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
# Non-FLAC lossless downloads, asked through a throwaway FLAC
# =============================================================================

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not available")
GENUINE = {"verdict": "genuine", "score": 0.9, "codec": None, "detail": "Spectral ceiling 22.0 kHz"}


def _sine(path, codec_args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "sine=frequency=440:duration=0.3", *codec_args, str(path)], check=True)
    return path


def _check_on(monkeypatch, verdict=GENUINE):
    """Switch the check on and stand in for the engine, noting what it was handed."""
    asked = []

    def engine(path):
        asked.append({"path": path, "existed": path.is_file(), "magic": path.read_bytes()[:4]})
        return dict(verdict)

    monkeypatch.setattr(lossless_check, "available", lambda: True)
    monkeypatch.setattr(lossless_check, "enabled", lambda: True)
    monkeypatch.setattr(lossless_check, "check_file", engine)
    return asked


@pytest.mark.parametrize("name", ["a.flac", "a.FLAC", "a.wav", "a.aif", "a.aiff", "a.ape", "a.wv", "a.wvp"])
def test_lossless_extensions_are_checkable(tmp_path, name):
    assert lossless_check.checkable(tmp_path / name)


@pytest.mark.parametrize("name", ["a.mp3", "a.opus", "a.ogg", "a.aac"])
def test_lossy_extensions_are_not(tmp_path, name):
    assert not lossless_check.checkable(tmp_path / name)


@needs_ffmpeg
def test_an_m4a_is_checkable_only_when_it_is_alac(tmp_path):
    assert lossless_check.checkable(_sine(tmp_path / "alac.m4a", ["-c:a", "alac"]))
    assert not lossless_check.checkable(_sine(tmp_path / "aac.m4a", ["-c:a", "aac"]))
    # Unreadable is not lossless.
    (tmp_path / "junk.m4a").write_bytes(b"not an mp4 at all")
    assert not lossless_check.checkable(tmp_path / "junk.m4a")


@needs_ffmpeg
@pytest.mark.parametrize("name, codec_args", [
    ("Track.wav", ["-c:a", "pcm_s24le"]),
    ("Track.wav", ["-c:a", "pcm_s32le"]),
    ("Track.aiff", ["-c:a", "pcm_s24be"]),
    ("Track.wv", ["-c:a", "wavpack"]),
    # Usenet's vinyl rips arrive as ".wv.wvp", staged under the last suffix.
    ("Track.wvp", ["-c:a", "wavpack", "-f", "wv"]),
    ("Track.m4a", ["-c:a", "alac"]),
])
def test_a_non_flac_download_is_checked_through_a_throwaway_flac(monkeypatch, tmp_path, name, codec_args):
    source = _sine(tmp_path / name, codec_args)
    before = source.read_bytes()
    asked = _check_on(monkeypatch)

    assert lossless_check.check_download(source) == GENUINE
    [seen] = asked
    assert seen["path"] != source and seen["path"].suffix == ".flac"
    assert seen["existed"] and seen["magic"] == b"fLaC"
    # The download is only read, and the copy leaves nothing behind it.
    assert source.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == [name]


@needs_ffmpeg
def test_a_32_bit_wav_retains_all_its_pcm_bits(monkeypatch, tmp_path):
    source = tmp_path / "Track.wav"
    samples = struct.pack("<4096i", *(n * 1000001 - 2048000000 for n in range(4096)))
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "s32le", "-ar", "44100", "-ac", "1",
         "-i", "pipe:0", "-c:a", "pcm_s32le", str(source)],
        input=samples, check=True,
    )
    _check_on(monkeypatch)

    def engine(path):
        decoded = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", str(path), "-f", "s32le", "pipe:1"],
        )
        assert decoded == samples
        return GENUINE

    monkeypatch.setattr(lossless_check, "check_file", engine)
    assert lossless_check.check_download(source) == GENUINE


@needs_ffmpeg
def test_floating_point_wav_is_skipped_to_avoid_changing_its_samples(monkeypatch, tmp_path):
    source = _sine(tmp_path / "Track.wav", ["-c:a", "pcm_f32le"])
    asked = _check_on(monkeypatch)
    assert lossless_check.check_download(source) is None
    assert asked == []
    assert list(tmp_path.iterdir()) == [source]


@needs_ffmpeg
def test_a_transcode_verdict_comes_back_from_the_copy(monkeypatch, tmp_path):
    source = _sine(tmp_path / "Track.wav", ["-c:a", "pcm_s16le"])
    _check_on(monkeypatch, {"verdict": "transcode", "score": 0.1, "codec": "mp3", "detail": "PQMF-576"})
    check = lossless_check.check_download(source)
    assert lossless_check.is_transcode(check) and check["codec"] == "mp3"


def test_an_ape_download_is_copied_by_ffmpeg_with_its_first_audio_stream(monkeypatch, tmp_path):
    """ffmpeg cannot write APE, so there is no real one to hand; its command line is checked instead."""
    source = tmp_path / "Track.ape"
    source.write_bytes(b"MAC fake")
    asked = _check_on(monkeypatch)
    calls = []

    def ffmpeg(argv, **kwargs):
        calls.append((argv, kwargs))
        Path(argv[-1]).write_bytes(b"fLaC fake")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(lossless_check, "probe_stream", lambda *a: {"sample_fmt": "s16p"})
    monkeypatch.setattr(lossless_check.subprocess, "run", ffmpeg)
    assert lossless_check.check_download(source) == GENUINE
    [(argv, kwargs)] = calls
    assert argv[argv.index("-i") + 1] == str(source)
    assert argv[argv.index("-c:a") + 1] == "flac" and argv[argv.index("-map") + 1] == "0:a:0"
    assert kwargs["timeout"] == lossless_check.TIMEOUT_FFMPEG_CONVERT
    assert asked[0]["path"] == Path(argv[-1])
    assert [p.name for p in tmp_path.iterdir()] == ["Track.ape"]


@needs_ffmpeg
def test_a_wav_ffmpeg_cannot_read_gets_no_verdict_and_no_error(monkeypatch, tmp_path):
    source = tmp_path / "Track.wav"
    source.write_bytes(b"RIFF and nothing else")
    asked = _check_on(monkeypatch)
    assert lossless_check.check_download(source) is None
    assert asked == []
    assert [p.name for p in tmp_path.iterdir()] == ["Track.wav"]


@pytest.mark.parametrize("failure", [
    pytest.param(subprocess.TimeoutExpired("ffmpeg", 120), id="timeout"),
    pytest.param(OSError("no ffmpeg"), id="missing"),
    pytest.param(None, id="decode-error"),
])
def test_ffmpeg_failure_discards_a_partial_copy(monkeypatch, tmp_path, failure):
    source = tmp_path / "Track.wv"
    source.write_bytes(b"wvpk")
    asked = _check_on(monkeypatch)

    def ffmpeg(argv, **kwargs):
        Path(argv[-1]).write_bytes(b"half a FLAC")
        if failure is not None:
            raise failure
        return SimpleNamespace(returncode=1, stderr="Error while decoding")

    monkeypatch.setattr(lossless_check, "probe_stream", lambda *a: {"sample_fmt": "s32p"})
    monkeypatch.setattr(lossless_check.subprocess, "run", ffmpeg)
    assert lossless_check.check_download(source) is None
    assert asked == []
    assert [p.name for p in tmp_path.iterdir()] == ["Track.wv"]


@needs_ffmpeg
def test_the_engine_failing_on_the_copy_is_not_fatal_and_tidies_up(monkeypatch, tmp_path):
    source = _sine(tmp_path / "Track.wav", ["-c:a", "pcm_s16le"])
    _check_on(monkeypatch)

    def broken(path):
        raise lossless_check.EngineUnavailable("exit 1")

    monkeypatch.setattr(lossless_check, "check_file", broken)
    assert lossless_check.check_download(source) is None
    assert [p.name for p in tmp_path.iterdir()] == ["Track.wav"]


def test_nowhere_to_put_the_copy_is_not_fatal(monkeypatch, tmp_path):
    source = tmp_path / "Track.wav"
    source.write_bytes(b"RIFF")
    asked = _check_on(monkeypatch)

    def no_room(*a, **k):
        raise PermissionError("read-only staging")

    monkeypatch.setattr(lossless_check, "probe_stream", lambda *a: {"sample_fmt": "s16"})
    monkeypatch.setattr(lossless_check.tempfile, "TemporaryDirectory", no_room)
    assert lossless_check.check_download(source) is None
    assert asked == []


def test_a_flac_download_is_still_checked_where_it_lies(monkeypatch, tmp_path):
    source = tmp_path / "Track.flac"
    source.write_bytes(b"fLaC fake")
    asked = _check_on(monkeypatch)
    monkeypatch.setattr(lossless_check.subprocess, "run",
                        lambda *a, **k: pytest.fail("a FLAC needs no copy"))
    assert lossless_check.check_download(source) == GENUINE
    assert asked[0]["path"] == source


def test_an_aac_m4a_is_never_handed_to_the_engine(monkeypatch, tmp_path):
    source = tmp_path / "Track.m4a"
    source.write_bytes(b"pretend AAC")
    asked = _check_on(monkeypatch)
    monkeypatch.setattr(lossless_check.audio_probe, "probe_file", lambda path: {"codec": "aac"})
    assert lossless_check.check_download(source) is None
    assert asked == []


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


def _engines(root):
    with library_index.index_conn() as conn:
        return {row[0] for row in conn.execute(
            "SELECT engine FROM lossless_checks WHERE root_path = ?", (str(root),))}


def _checked_by_an_older_engine(library, monkeypatch):
    """Check the library under a previous pin, then put the current pin back."""
    asked = _verdicts(monkeypatch)
    current_engine = lossless_check.LOSSLESS_CHECK_ENGINE_VERSION
    monkeypatch.setattr(lossless_check, "LOSSLESS_CHECK_ENGINE_VERSION", "flac-verifier 9e17f9f")
    _run(library.root)
    monkeypatch.setattr(lossless_check, "LOSSLESS_CHECK_ENGINE_VERSION", current_engine)
    asked.clear()
    return asked


def test_a_verdict_from_an_older_engine_is_checked_again_once(library, monkeypatch):
    asked = _checked_by_an_older_engine(library, monkeypatch)
    assert sorted(rel for rel, _size, _mtime in lossless_check.pending(library.root)) == [
        "Singles/fake.flac", "Singles/real.flac"]

    _run(library.root)
    assert sorted(asked) == ["fake.flac", "real.flac"]
    assert _engines(library.root) == {lossless_check.LOSSLESS_CHECK_ENGINE_VERSION}

    asked.clear()
    _run(library.root)
    assert asked == []  # one new engine, one re-check, not one a pass


def test_a_compatible_older_engine_has_only_its_flagged_files_checked_again(library, monkeypatch):
    # v4.1.4 only fixes false positives, so v4.1.3's clean verdicts stand and
    # only what it flagged is asked again: a few hundred files, not 9,000.
    asked = _verdicts(monkeypatch)
    current_engine = lossless_check.LOSSLESS_CHECK_ENGINE_VERSION
    monkeypatch.setattr(lossless_check, "LOSSLESS_CHECK_ENGINE_VERSION", "flac-verifier 4.1.3")
    _run(library.root)
    monkeypatch.setattr(lossless_check, "LOSSLESS_CHECK_ENGINE_VERSION", current_engine)
    asked.clear()

    assert [rel for rel, _size, _mtime in lossless_check.pending(library.root)] == ["Singles/fake.flac"]
    _run(library.root)
    assert asked == ["fake.flac"]
    assert lossless_check.pending(library.root) == []
    assert lossless_check.status(library.root)["counts"] == {"genuine": 1, "transcode": 1}


def test_an_engine_that_reads_more_files_has_only_the_unreadable_ones_checked_again(library, monkeypatch):
    # v4.2.2 changes no verdict but decodes FLACs v4.1.4 could not: its
    # transcode stands, its Could not check is asked again.
    asked = []

    def old_engine(path):
        asked.append(path.name)
        if path.name == "fake.flac":
            return {"verdict": "transcode", "score": 0.0, "codec": "mp3", "detail": "MP3 lattice"}
        return {"verdict": "unreadable", "score": None, "codec": None, "detail": "Rice escape not implemented"}

    monkeypatch.setattr(lossless_check, "check_file", old_engine)
    current_engine = lossless_check.LOSSLESS_CHECK_ENGINE_VERSION
    monkeypatch.setattr(lossless_check, "LOSSLESS_CHECK_ENGINE_VERSION", "flac-verifier 4.1.4")
    _run(library.root)
    monkeypatch.setattr(lossless_check, "LOSSLESS_CHECK_ENGINE_VERSION", current_engine)

    assert [rel for rel, _size, _mtime in lossless_check.pending(library.root)] == ["Singles/real.flac"]
    asked = _verdicts(monkeypatch)
    _run(library.root)
    assert asked == ["real.flac"]
    assert lossless_check.pending(library.root) == []
    assert lossless_check.status(library.root)["counts"] == {"genuine": 1, "transcode": 1}


def test_an_old_verdict_stands_until_the_new_engine_replaces_it(library, monkeypatch):
    _checked_by_an_older_engine(library, monkeypatch)
    assert lossless_check.transcodes(library.root) == {"Singles/fake.flac": "mp3"}
    assert lossless_check.status(library.root)["counts"] == {"genuine": 1, "transcode": 1}

    monkeypatch.setattr(lossless_check, "check_file", lambda path: {
        "verdict": "genuine", "score": 0.9, "codec": None, "detail": "",
    })
    _run(library.root)

    assert lossless_check.transcodes(library.root) == {}
    assert lossless_check.status(library.root)["counts"] == {"genuine": 2}


def test_an_engine_that_breaks_during_a_re_check_keeps_the_old_verdicts(library, monkeypatch):
    _checked_by_an_older_engine(library, monkeypatch)

    def broken(path):
        raise lossless_check.EngineUnavailable("exit 1: ModuleNotFoundError: scipy")

    monkeypatch.setattr(lossless_check, "check_file", broken)
    _run(library.root)
    assert lossless_check.transcodes(library.root) == {"Singles/fake.flac": "mp3"}
    assert _engines(library.root) == {"flac-verifier 9e17f9f"}
    assert len(lossless_check.pending(library.root)) == 2


def test_a_new_engine_starts_a_pass_on_a_library_with_nothing_new(library, monkeypatch):
    _checked_by_an_older_engine(library, monkeypatch)
    started = []
    monkeypatch.setattr(lossless_check, "spawn_daemon_thread", lambda fn, root: started.append(root))
    assert lossless_check.start_pass(library.root)
    lossless_check._passes.clear()
    assert started == [str(library.root)]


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
    root = Path(__file__).resolve().parent.parent
    dockerfile = (root / "Dockerfile").read_text()
    version = lossless_check.LOSSLESS_CHECK_ENGINE_VERSION.split()[-1]
    assert f"flac-verifier/releases/download/v{version}/flac-verifier-cli-{version}-" in dockerfile
    assert lossless_check.LOSSLESS_CHECK_BINARY.rsplit("/", 1)[-1] in dockerfile
    # The guide names the source commit the Dockerfile pins, for the AGPL's sake.
    commit = re.search(r"tagged\s+#?\s*commit ([0-9a-f]{40})", dockerfile).group(1)
    assert commit in (root / "guide" / "audio-quality-and-metadata.md").read_text()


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


# =============================================================================
# Album mode: tracks under Albums/ and Artists/ are weighed with their album
# =============================================================================

ALBUM = "Albums/Artist/Record"


@pytest.fixture
def albums(library, monkeypatch):
    for rel in (f"{ALBUM}/01 Loud.flac", f"{ALBUM}/02 Quiet.flac", f"{ALBUM}/03 Loud.flac",
                "Artists/Band/Set/CD 01/01 One.flac", "Artists/Band/Set/CD 02/01 Two.flac",
                "Albums/loose.flac"):
        path = library.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"audio")
    library_index.reconcile(library.root, probe=_Probe())
    asked, weighed, told = [], [], []

    def engine(path):
        asked.append(path.name)
        quiet = "Quiet" in path.name
        raw = _raw("SUSPICIOUS" if quiet else "GENUINE LOSSLESS", score=0.4 if quiet else 1.0)
        raw.update(ruta=str(path), notes=[])
        return raw

    def coherence(results):
        weighed.append(sorted(Path(r["ruta"]).name for r in results))
        rescued = []
        for result in results:
            result = dict(result)
            if result["veredicto"] == "SUSPICIOUS":
                result.update(veredicto="PROBABLY LOSSLESS", score=0.75,
                              notes=["Acoustic/low-HF track validated by album-level master consistency"])
            rescued.append(result)
        return rescued

    def singles(path):
        asked.append(path.name)
        return {"verdict": "genuine", "score": 0.9, "codec": None, "detail": ""}

    monkeypatch.setattr(lossless_check, "engine_result", engine)
    monkeypatch.setattr(lossless_check, "check_file", singles)
    monkeypatch.setattr(lossless_check, "_coherence", coherence)
    monkeypatch.setattr(lossless_check, "_tell_upgrades", lambda root, folder: told.append(folder))
    yield SimpleNamespace(root=library.root, asked=asked, weighed=weighed, told=told, noted=library.noted)


@pytest.mark.parametrize("rel, folder", [
    (f"{ALBUM}/01 Loud.flac", ALBUM),
    ("Artists/Band/Set/CD 02/01 Two.flac", "Artists/Band/Set/CD 02"),  # a disc is its own album
    ("Albums/loose.flac", None),  # loose in the root folder: no album to weigh it with
    ("Singles/Artist/Song.flac", None),
    ("Playlists/Mix/Song.flac", None),
    (f"{ALBUM}/cover.jpg", None),
])
def test_only_flacs_inside_an_album_folder_have_an_album(rel, folder):
    assert lossless_check.album_folder(rel) == folder


@pytest.mark.parametrize("subdir, roots", [
    ("Albums", ("Albums/", "Artists/")),
    ("Music/LPs/", ("Music/LPs/", "Artists/")),  # whatever ALBUMS_SUBDIR says, slashes and all
    (".", ("Artists/", "Artists/")),  # albums loose beside Singles: no telling them apart
    ("", ("Artists/", "Artists/")),
])
def test_album_mode_follows_the_albums_folder_setting(monkeypatch, subdir, roots):
    monkeypatch.setattr(lossless_check, "_roots_cache", None)
    monkeypatch.setattr(lossless_check, "get_setting", lambda key, default="": subdir)
    assert lossless_check.album_roots() == roots


def test_a_renamed_albums_folder_gets_album_mode(albums, monkeypatch):
    monkeypatch.setattr(lossless_check, "_roots_cache", None)
    monkeypatch.setattr(lossless_check, "get_setting", lambda key, default="": "LPs")
    for name in ("01 Loud.flac", "02 Quiet.flac"):
        path = albums.root / "LPs/Artist/Record" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"audio")
    library_index.reconcile(albums.root, probe=_Probe())
    assert lossless_check.album_folder("LPs/Artist/Record/01 Loud.flac") == "LPs/Artist/Record"
    assert lossless_check.album_folder(f"{ALBUM}/01 Loud.flac") is None  # the old name is just a folder now

    _run(albums.root)

    assert ["01 Loud.flac", "02 Quiet.flac"] in albums.weighed
    assert lossless_check.current(albums.root)["LPs/Artist/Record/02 Quiet.flac"]["verdict"] == "probably_genuine"


def test_a_quiet_track_is_cleared_by_the_rest_of_its_album(albums):
    _run(albums.root)

    checks = lossless_check.current(albums.root)
    quiet = checks[f"{ALBUM}/02 Quiet.flac"]
    assert quiet["verdict"] == "probably_genuine" and quiet["album"] is True
    assert quiet["detail"].startswith("Quiet or low-treble, but the rest of its album")
    assert albums.weighed == [["01 Loud.flac", "02 Quiet.flac", "03 Loud.flac"]]
    # The Audit hears the album's answer, not just the lonely one.
    assert [n[2] for n in albums.noted if n[1].endswith("02 Quiet.flac")] == ["suspicious", "probably_genuine"]
    assert ALBUM in albums.told


def test_singles_and_loose_files_are_judged_alone_as_before(albums):
    _run(albums.root)
    checks = lossless_check.current(albums.root)
    assert checks["Singles/real.flac"]["album"] is False
    assert checks["Albums/loose.flac"]["album"] is False
    assert all(["Albums/loose.flac" not in name for name in sum(albums.weighed, [])])


def test_a_disc_alone_in_its_folder_keeps_its_verdict_and_is_marked_done(albums):
    _run(albums.root)
    checks = lossless_check.current(albums.root)
    assert checks["Artists/Band/Set/CD 01/01 One.flac"] == {
        "verdict": "genuine", "score": 1.0, "codec": None, "detail": "Spectral ceiling 20.0 kHz",
        "album": True, "label": "Genuine lossless"}
    assert all(len(group) > 1 for group in albums.weighed)  # one track has nobody to be weighed against
    assert {"Artists/Band/Set/CD 01", "Artists/Band/Set/CD 02"} <= set(albums.told)


def test_a_new_track_is_judged_alone_then_the_album_is_weighed_from_what_is_kept(albums):
    _run(albums.root)
    albums.asked.clear()
    albums.weighed.clear()
    (albums.root / ALBUM / "04 Quiet.flac").write_bytes(b"audio")
    library_index.reconcile(albums.root, probe=_Probe())

    _run(albums.root)

    assert albums.asked == ["04 Quiet.flac"]  # nothing already known is read again
    assert albums.weighed == [["01 Loud.flac", "02 Quiet.flac", "03 Loud.flac", "04 Quiet.flac"]]
    assert lossless_check.current(albums.root)[f"{ALBUM}/04 Quiet.flac"]["verdict"] == "probably_genuine"


def test_an_album_waits_for_its_last_track_before_it_is_weighed(albums, monkeypatch):
    monkeypatch.setattr(lossless_check, "BATCH", 2)
    real_pending = lossless_check.pending
    monkeypatch.setattr(lossless_check, "pending", lambda root, limit=2: real_pending(root, 2))
    _run(albums.root)
    # Batches of two split the album, but it is weighed once, whole.
    assert albums.weighed.count(["01 Loud.flac", "02 Quiet.flac", "03 Loud.flac"]) == 1
    assert all(len(group) != 2 or "CD" in group[0] for group in albums.weighed)


def test_album_tracks_judged_before_album_mode_are_checked_again_once(albums):
    _run(albums.root)
    with library_index.index_conn() as conn:
        conn.execute("UPDATE lossless_checks SET raw = NULL, album = 0")
        conn.commit()
    pending = sorted(rel for rel, _size, _mtime in lossless_check.pending(albums.root))
    assert pending == sorted([f"{ALBUM}/01 Loud.flac", f"{ALBUM}/02 Quiet.flac", f"{ALBUM}/03 Loud.flac",
                              "Artists/Band/Set/CD 01/01 One.flac", "Artists/Band/Set/CD 02/01 Two.flac",
                              "Albums/loose.flac"])  # Singles are left alone
    _run(albums.root)
    assert lossless_check.pending(albums.root) == []


def test_a_vanished_or_timed_out_album_track_is_not_rechecked_forever(albums, monkeypatch):
    monkeypatch.setattr(lossless_check, "engine_result", lambda path: None)  # took too long
    _run(albums.root)
    assert lossless_check.pending(albums.root) == []
    assert lossless_check.current(albums.root)[f"{ALBUM}/01 Loud.flac"]["verdict"] == "unreadable"


def test_an_album_the_engine_cannot_weigh_keeps_each_tracks_own_verdict(albums, monkeypatch):
    def broken(results):
        raise lossless_check.EngineUnavailable("album coherence: Expecting value")

    monkeypatch.setattr(lossless_check, "_coherence", broken)
    _run(albums.root)
    quiet = lossless_check.current(albums.root)[f"{ALBUM}/02 Quiet.flac"]
    assert quiet["verdict"] == "suspicious" and quiet["album"] is False


def test_the_engines_album_pass_is_read_from_its_single_reply(monkeypatch):
    seen = {}

    def run(cmd, **kwargs):
        seen.update(cmd=cmd, sent=json.loads(kwargs["input"]))
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"results": [{"ruta": "/m/a.flac"}], "updated": [0]}), "")

    monkeypatch.setattr(lossless_check.subprocess, "run", run)
    assert lossless_check._coherence([{"ruta": "/m/a.flac"}]) == [{"ruta": "/m/a.flac"}]
    assert seen["cmd"][1:] == ["--phase2-coherence"]
    assert seen["sent"] == [{"ruta": "/m/a.flac"}]

    monkeypatch.setattr(lossless_check.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "expected JSON array"))
    with pytest.raises(lossless_check.EngineUnavailable):
        lossless_check._coherence([])


def test_track_upgrades_hears_about_a_weighed_album_if_it_is_listening(monkeypatch):
    from library import upgrades
    heard = []
    monkeypatch.setattr(upgrades, "album_judged", lambda root, folder: heard.append((root, folder)), raising=False)
    lossless_check._tell_upgrades("/music", ALBUM)
    assert heard == [("/music", ALBUM)]

    def grumpy(root, folder):
        raise RuntimeError("not today")

    monkeypatch.setattr(upgrades, "album_judged", grumpy, raising=False)
    lossless_check._tell_upgrades("/music", ALBUM)  # its trouble is not the check's


def test_flac_in_an_m4a_is_repacked_and_a_bad_one_does_not_stop_the_pass(monkeypatch, tmp_path):
    """Twelve .m4a tracks at the front of the queue kept 1,110 FLACs from ever being
    checked: the engine turns them away by name, which looked like a broken engine."""
    asked = []

    def run(command, **_kwargs):
        if "ffmpeg" in command:
            if "bad.m4a" in command[command.index("-i") + 1]:
                return SimpleNamespace(returncode=1, stdout="", stderr="moov atom not found")
            assert command[command.index("-c:a") + 1] == "copy"  # the evidence must not change
            Path(command[-1]).write_bytes(b"flac")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        asked.append(command[command.index("--path") + 1])
        return SimpleNamespace(returncode=0, stdout='{"tipo": "resultado", "veredicto": "ok"}\n', stderr="")

    monkeypatch.setattr(lossless_check.subprocess, "run", run)
    assert lossless_check.engine_result(tmp_path / "good.m4a") == {
        "tipo": "resultado", "veredicto": "ok", "ruta": str(tmp_path / "good.m4a")}
    assert len(asked) == 1 and asked[0].endswith(".flac") and not Path(asked[0]).exists()
    assert lossless_check.check_file(tmp_path / "bad.m4a")["verdict"] == "unreadable"
    assert len(asked) == 1
