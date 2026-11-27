"""The sound analyser (library/sound_engine/engine.py), run as the worker runs it.

It lives in the image's own /opt/sound-analyser; here it runs under whichever
Python has numpy: MG_SOUND_PYTHON, then the image's analyser, then this test
venv's (run_tests.sh gives it numpy). Synthetic audio from ffmpeg stands in
for music: click tracks at known tempos, a held sine, and some pink noise.

Full mode needs tract and the Essentia weights, so it runs only when
MG_SOUND_MODELS names a directory holding them (and MG_SOUND_PYTHON one with
tract), and skips otherwise.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.constants import SOUND_ENGINE_VERSION

ENGINE_DIR = Path(__file__).resolve().parent.parent / "library" / "sound_engine"
ENGINE = ENGINE_DIR / "engine.py"
BASICS_KEYS = {"tempo", "tempo_conf", "loudness", "dynamics", "brightness", "onset_rate"}
YES_NO_HEADS = {"mood_happy", "mood_sad", "mood_aggressive", "mood_relaxed", "mood_party", "mood_acoustic",
                "mood_electronic", "danceability", "voice_instrumental"}


def _has(python, module):
    return subprocess.run([python, "-c", f"import {module}"], capture_output=True).returncode == 0


def _python():
    for candidate in (os.environ.get("MG_SOUND_PYTHON"), "/opt/sound-analyser/bin/python", sys.executable):
        if candidate and os.path.exists(candidate) and _has(candidate, "numpy"):
            return candidate
    return None


PYTHON = _python()
pytestmark = [
    pytest.mark.skipif(PYTHON is None, reason="no Python with numpy to run the sound engine under"),
    pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg"),
]


def _clicks(path, period, seconds):
    expr = f"if(lt(mod(t\\,{period})\\,0.01)\\,sin(2*PI*1000*t)\\,0)"
    _ffmpeg(path, f"aevalsrc='{expr}':s=44100:d={seconds}")


def _ffmpeg(path, source):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", source, str(path)], check=True)


@pytest.fixture(scope="module")
def audio(tmp_path_factory):
    d = tmp_path_factory.mktemp("sound")
    _clicks(d / "click100.flac", 0.6, 60)          # 100 BPM, a full-length "song"
    _clicks(d / "click120.mp3", 0.5, 25)           # 120 BPM, a preview-length clip
    _clicks(d / "click160.flac", 0.375, 50)        # 160 BPM, which folds to 80
    _ffmpeg(d / "sine.flac", "sine=frequency=440:duration=50")
    _ffmpeg(d / "noise.ogg", "anoisesrc=d=45:c=pink:a=0.3:seed=7")
    return d


class Engine:
    """The engine as the worker sees it: a ready line, then one answer per request."""

    def __init__(self, *args):
        self.proc = subprocess.Popen([PYTHON, str(ENGINE), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
        self.ready = json.loads(self.proc.stdout.readline())

    def ask(self, **req):
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def close(self):
        out, _ = self.proc.communicate(timeout=30)
        return self.proc.returncode, out


@pytest.fixture(scope="module")
def basic():
    engine = Engine("--basic")
    yield engine
    engine.close()


def test_engine_version_matches_the_constant():
    assert re.search(r'^ENGINE_VERSION = "([^"]+)"', ENGINE.read_text(), re.M).group(1) == SOUND_ENGINE_VERSION


def test_ready_line_in_basic_mode(basic):
    assert basic.ready == {"ready": True, "mode": "basic", "engine_version": SOUND_ENGINE_VERSION,
                           "reason": "basic mode requested"}


def test_basic_analysis_has_basics_and_nothing_else(basic, audio):
    res = basic.ask(id="song", op="analyse", path=str(audio / "click100.flac"), windows=8)
    assert set(res) == {"id", "status", "error", "duration", "basics"}
    assert res["id"] == "song" and res["status"] == "basic" and res["error"] is None
    assert res["duration"] == pytest.approx(60.0, abs=0.1)
    assert set(res["basics"]) == BASICS_KEYS
    assert res["basics"]["tempo"] == pytest.approx(100.0, rel=0.02)
    assert res["basics"]["tempo_conf"] > 0.4
    assert res["basics"]["onset_rate"] == pytest.approx(100 / 60, rel=0.05)


@pytest.mark.parametrize("name, bpm", [("click120.mp3", 120.0), ("click160.flac", 80.0)])
def test_tempo_on_a_click_track_folds_into_one_octave(basic, audio, name, bpm):
    res = basic.ask(id=name, op="analyse", path=str(audio / name))
    assert res["status"] == "basic"
    assert res["basics"]["tempo"] == pytest.approx(bpm, rel=0.02)


def test_held_tone_and_noise_have_no_confident_beat(basic, audio):
    sine = basic.ask(id="s", op="analyse", path=str(audio / "sine.flac"))["basics"]
    assert sine["tempo"] is None and sine["onset_rate"] == 0
    assert sine["dynamics"] == pytest.approx(0, abs=0.5)
    noise = basic.ask(id="n", op="analyse", path=str(audio / "noise.ogg"))["basics"]
    assert noise["tempo_conf"] < 0.2
    assert noise["brightness"] > sine["brightness"]


def test_failures_are_answers_not_crashes(basic, audio):
    assert basic.ask(id="gone", op="analyse", path=str(audio / "missing.flac")) == {
        "id": "gone", "status": "failed", "error": "file not found"}
    assert basic.ask(id="rel", op="analyse", path="click100.flac")["error"] == "path must be absolute"
    assert basic.ask(id="what", op="dance", path=str(audio / "sine.flac"))["status"] == "failed"
    not_audio = audio / "not-audio.mp3"
    not_audio.write_text("certainly not an mp3")
    assert basic.ask(id="junk", op="analyse", path=str(not_audio))["status"] == "failed"
    # Still listening, and still in order.
    assert basic.ask(id="after", op="analyse", path=str(audio / "click120.mp3"))["id"] == "after"


def test_probe_needs_the_model(basic, audio):
    res = basic.ask(id="p", op="probe", path=str(audio / "click100.flac"), start=12.0)
    assert res["status"] == "failed" and res["id"] == "p" and res["error"]


def test_stdout_is_answers_only_and_eof_ends_it(audio):
    proc = subprocess.run([PYTHON, str(ENGINE), "--basic"], capture_output=True, text=True, timeout=60,
                          input="\nnot json\n" + json.dumps({"id": 1, "op": "analyse",
                                                              "path": str(audio / "sine.flac")}) + "\n")
    assert proc.returncode == 0
    lines = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [line.get("id") for line in lines] == [None, None, 1]   # ready, the bad line, the request
    assert lines[1] == {"id": None, "status": "failed", "error": "request is not valid JSON"}


def test_missing_models_mean_basic_mode_with_a_reason(tmp_path):
    engine = Engine("--models", str(tmp_path))
    assert engine.ready["mode"] == "basic"
    assert re.search(r"model missing|tract", engine.ready["reason"])
    assert engine.close()[0] == 0


def test_window_placement():
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import engine; "
            "print(json.dumps([engine.window_starts(245.0, 8), engine.window_starts(30.0, 8), "
            "engine.window_starts(1.5, 3), engine.WINDOW_SAMPLES]))")
    song, preview, tiny, samples = json.loads(subprocess.run(
        [PYTHON, "-c", code, str(ENGINE_DIR)], capture_output=True, text=True, check=True).stdout)
    span = samples / 16000
    assert samples == 32768
    assert len(song) == 8 and song[0] == 24.5 and song[-1] == pytest.approx(245 * 0.9 - span, abs=0.001)
    assert all(b > a for a, b in zip(song, song[1:]))
    assert preview[0] == 0 and preview[-1] == pytest.approx(30 - span, abs=0.001)    # a preview is tiled whole
    assert tiny == [0.0]


# =============================================================================
# Full mode: only with tract and the weights to hand
# =============================================================================

MODELS = os.environ.get("MG_SOUND_MODELS")
full_only = pytest.mark.skipif(not (MODELS and os.path.isdir(MODELS) and PYTHON and _has(PYTHON, "tract")),
                               reason="full mode needs MG_SOUND_MODELS and a Python with tract")


def _vector(b64):
    import struct
    raw = base64.b64decode(b64)
    assert len(raw) == 1280 * 2
    return struct.unpack("<1280e", raw)


def _cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    return dot / (sum(x * x for x in a) ** 0.5 * sum(y * y for y in b) ** 0.5)


@full_only
def test_full_mode_analysis_and_probe(audio):
    engine = Engine("--models", MODELS)
    try:
        assert engine.ready == {"ready": True, "mode": "full", "engine_version": SOUND_ENGINE_VERSION,
                                "reason": None}
        res = engine.ask(id="full", op="analyse", path=str(audio / "click100.flac"), windows=8)
        assert res["status"] == "ok" and res["error"] is None
        assert set(res["basics"]) == BASICS_KEYS
        heads = res["heads"]
        assert YES_NO_HEADS <= set(heads) and all(0 <= heads[h] <= 1 for h in YES_NO_HEADS)
        assert len(heads["moodtheme"]) == 56 and {"dark", "melancholic", "calm"} <= set(heads["moodtheme"])
        assert len(heads["styles"]) == 5 and all("---" in label for label, _ in heads["styles"])
        assert 0 <= res["intensity"] <= 1 and 0 <= res["mood"] <= 1
        assert len(res["windows"]) == 8 and res["windows"][0]["start"] == res["probe_start"] == 6.0
        assert set(res["windows"][0]["heads"]) == {"mood_aggressive", "mood_relaxed", "mood_happy", "mood_sad"}
        mean, first = _vector(res["embedding"]), _vector(res["probe_embedding"])
        again = engine.ask(id="probe", op="probe", path=str(audio / "click100.flac"), start=res["probe_start"])
        assert set(again) == {"id", "status", "error", "embedding"} and again["status"] == "ok"
        assert _cos(_vector(again["embedding"]), first) > 0.999
        assert _cos(mean, first) > 0.5
        preview = engine.ask(id="preview", op="analyse", path=str(audio / "click120.mp3"))
        assert preview["status"] == "ok" and preview["probe_start"] == 0.0
    finally:
        engine.close()


@full_only
def test_a_tampered_weight_means_basic_mode(tmp_path):
    for entry in json.loads((ENGINE_DIR / "models.json").read_text()):
        (tmp_path / entry["file"]).symlink_to(Path(MODELS) / entry["file"])
    head = tmp_path / "mood_sad-discogs-effnet-1.onnx"
    head.unlink()
    head.write_bytes(b"\0" * 514093)
    engine = Engine("--models", str(tmp_path))
    assert engine.ready["mode"] == "basic"
    assert engine.ready["reason"] == "checksum mismatch: mood_sad-discogs-effnet-1.onnx"
    engine.close()
