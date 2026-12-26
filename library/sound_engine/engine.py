"""The sound analyser for Songs like this one: listens to a track, says what it heard.

Runs under its own Python, /opt/sound-analyser/bin/python, with numpy and tract
and nothing else; the app never imports it. The worker starts it once per pass:

    nice -n 19 ionice -c3 /opt/sound-analyser/bin/python engine.py --models DIR [--basic]

The first stdout line says whether it is ready and in which mode. After that it
reads one JSON request per stdin line and answers each with exactly one JSON
line, in order, until stdin closes. Nothing else ever reaches stdout; grumbles
go to stderr. The contract the worker builds against is in the AM-ABUF engine
contract, and the formulas behind `intensity` and `mood` are versioned with
ENGINE_VERSION (core.constants.SOUND_ENGINE_VERSION must match it).

Full mode runs Discogs-EffNet and its heads from Essentia (UPF, Music Technology
Group; weights CC BY-NC-SA 4.0, fetched by the worker, never shipped). Basic mode,
for when tract or the weights are absent, measures tempo, loudness, dynamics,
brightness, and onset rate in plain numpy.

Audio is decoded by ffmpeg a slice at a time, seeking to each: a song is never
decoded whole.
"""

import os
import platform

# One core each, please: this runs at the lowest priority on boxes as small as
# a Pi, and a BLAS that spreads one small matrix product over every core is
# not being helpful.
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_var, "1")
# On an arm64 that claims SVE, numpy's OpenBLAS picks its Neoverse kernels, and
# under QEMU (an arm64 image built or tested on a PC) those multiply matrices
# into numbers like -9e28. The plain ARMv8 kernels are right everywhere, and
# the matrices here are far too small for the difference in speed to show.
if platform.machine().lower() in ("aarch64", "arm64"):
    os.environ.setdefault("OPENBLAS_CORETYPE", "ARMV8")

import argparse  # noqa: E402
import base64  # noqa: E402
import hashlib  # noqa: E402
import importlib.util  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import subprocess  # nosec B404 - ffmpeg and ffprobe, argument lists only  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402

import mel  # noqa: E402

ENGINE_VERSION = "1"
SR = mel.SR
MANIFEST = Path(__file__).with_name("models.json")

DECODE_TIMEOUT = 60
DEFAULT_WINDOWS = 8
MAX_WINDOWS = 32
SHORT_CLIP = 40.0           # under this (a 30-second preview), windows tile the whole clip
BASICS_SECONDS = 30.0
WINDOW_SAMPLES = mel.PATCH_SAMPLES          # one EffNet patch: 32768 samples, 2.048 s
PREROLL = mel.N // 2                        # half a frame of real audio before each window
TEMPO_MIN, TEMPO_MAX = 70.0, 140.0
# An onset envelope never rising above this (dB of flux, averaged over the
# bands) has no onsets in it, only rounding error: a held tone, or silence.
FLUX_FLOOR = 0.5

# The basic measurements' own analysis: 64 ms frames every 10 ms.
B_N = 1024
B_HOP = 160
B_FPS = SR / B_HOP
_B_WIN = np.hanning(B_N).astype(np.float32)
_B_FREQS = np.arange(B_N // 2 + 1) * SR / B_N
_B_MEL = mel.filterbank(n=B_N, bands=64).astype(np.float32)

# Heads kept per window, so a song that starts quiet and ends heavy can say so.
WINDOW_HEADS = ("mood_aggressive", "mood_relaxed", "mood_happy", "mood_sad")


class Failed(Exception):
    """A track we cannot analyse. Says so in the response; the process carries on."""


def log(msg):
    print(f"sound engine: {msg}", file=sys.stderr, flush=True)


# =============================================================================
# Decoding
# =============================================================================

def probe_duration(path):
    """The length in seconds, from ffprobe: the container's figure, else the stream's."""
    cmd = ["ffprobe", "-v", "error", "-select_streams", "a:0",
           "-show_entries", "format=duration:stream=duration", "-of", "default=nw=1:nk=1", path]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=DECODE_TIMEOUT)  # nosec B603
    except subprocess.TimeoutExpired:
        raise Failed("ffprobe timed out")
    for line in res.stdout.decode("utf-8", "replace").split():
        try:
            value = float(line)
        except ValueError:
            continue
        if math.isfinite(value) and value > 0:
            return value
    err = res.stderr.decode("utf-8", "replace").strip().splitlines()
    raise Failed(f"no audio length: {err[-1] if err else 'ffprobe found no audio'}")


def _ffmpeg(cmd):
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=DECODE_TIMEOUT)  # nosec B603
    except subprocess.TimeoutExpired:
        raise Failed("ffmpeg timed out")
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace").strip().splitlines()
        raise Failed(f"ffmpeg failed: {err[-1] if err else res.returncode}")
    return np.frombuffer(res.stdout[: len(res.stdout) // 4 * 4], dtype="<f4").astype(np.float32)


def decode(path, start, seconds):
    """Mono 16 kHz float32 PCM for `seconds` from `start`, by ffmpeg on a pipe."""
    return _ffmpeg(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{max(0.0, start):.3f}", "-t", f"{seconds:.3f}",
                    "-i", path, "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"])


def window_starts(duration, count):
    """Where the windows go, rounded to the millisecond so a probe can repeat one exactly.

    Spread evenly from 10% to 90% of the song; a clip under 40 s is tiled whole.
    """
    span = WINDOW_SAMPLES / SR
    if duration < SHORT_CLIP:
        lo, hi = 0.0, max(0.0, duration - span)
    else:
        lo, hi = duration * 0.1, max(duration * 0.1, duration * 0.9 - span)
    if count == 1:
        return [round((lo + hi) / 2, 3)]
    return sorted({round(float(s), 3) for s in np.linspace(lo, hi, count)})   # a clip shorter than a window has one


def window_patches(path, starts):
    """[(start, EffNet patch (128, 96), the window's audio)] for each window that has sound in it.

    One ffmpeg for all of them, the file opened once per window and each one
    seeked to on its own, so the song is still never decoded whole: starting
    ffmpeg costs more than decoding two seconds, eight times over. Each window
    is padded or trimmed to an exact length, so the output splits without
    guesswork. Each also starts 256 samples early, so its first frame is
    centred on `start` with real audio either side, as it would be in a
    whole-file run; a window at the very top of the file gets zeros there,
    as Essentia does.
    """
    pre = PREROLL / SR
    full = WINDOW_SAMPLES + PREROLL
    lengths = [full if s >= pre else WINDOW_SAMPLES for s in starts]
    cmd, chains = ["ffmpeg", "-nostdin", "-v", "error"], []
    for i, (s, n) in enumerate(zip(starts, lengths)):
        cmd += ["-ss", f"{s - pre if n == full else s:.3f}", "-t", f"{n / SR + 0.05:.3f}", "-i", path]
        chains.append(f"[{i}:a:0]aresample={SR},apad=whole_len={n},atrim=end_sample={n}[a{i}]")
    graph = ";".join(chains) + ";" + "".join(f"[a{i}]" for i in range(len(starts)))
    cmd += ["-filter_complex", f"{graph}concat=n={len(starts)}:v=0:a=1[out]", "-map", "[out]",
            "-ac", "1", "-f", "f32le", "-"]
    x = _ffmpeg(cmd)
    if len(x) != sum(lengths):
        raise Failed(f"ffmpeg gave {len(x)} samples for {len(starts)} windows")
    out, at = [], 0
    for s, n in zip(starts, lengths):
        w = np.concatenate([np.zeros(full - n, np.float32), x[at:at + n]])
        at += n
        # Under 20 ms of anything but zeros is padding past the real end of a
        # file whose length was a fib, or true digital silence: nothing to hear.
        if np.count_nonzero(w[PREROLL:]) >= SR // 50:
            out.append((s, mel.mel_frames(w, centre=False)[: mel.PATCH_FRAMES], w[PREROLL:]))
    return out


# =============================================================================
# Basic measurements, in plain numpy
# =============================================================================

def _frames(x):
    if len(x) < B_N:
        x = np.pad(x, (0, B_N - len(x)))
    return np.lib.stride_tricks.sliding_window_view(x, B_N)[::B_HOP]


def _db(values, floor):
    db = 10.0 * np.log10(np.maximum(values, floor))
    return np.maximum(db, db.max() - 80.0)


def loudness_db(x):
    """Short-term loudness: RMS of 64 ms frames in dB below full scale, 80 dB of range."""
    rms = np.sqrt(np.mean(np.square(_frames(x), dtype=np.float64), axis=1))
    return _db(rms ** 2, 1e-10)


def onset_envelope(mag):
    """Spectral flux on a 64-band log-mel spectrum: how much louder each band just got."""
    m = _db((mag ** 2) @ _B_MEL.T, 1e-10)
    return np.maximum(0.0, np.diff(m, axis=0)).mean(axis=1)


def count_onsets(env):
    """Peaks in the onset envelope, picked the way librosa's onset_detect does at its defaults."""
    if len(env) < 3 or env.max() < FLUX_FLOOR:
        return 0
    e = (env - env.min()) / (env.max() - env.min())
    pre_max, post_max = round(0.03 * B_FPS), 1
    pre_avg, post_avg = round(0.10 * B_FPS), round(0.10 * B_FPS) + 1
    wait = round(0.03 * B_FPS)
    big = np.pad(e, (pre_max, post_max), constant_values=-np.inf)
    local_max = np.lib.stride_tricks.sliding_window_view(big, pre_max + post_max)[: len(e)].max(axis=1)
    csum = np.concatenate([[0.0], np.cumsum(e)])
    idx = np.arange(len(e))
    lo, hi = np.maximum(0, idx - pre_avg), np.minimum(len(e), idx + post_avg)
    local_avg = (csum[hi] - csum[lo]) / (hi - lo)
    count, last = 0, -np.inf
    for n in np.flatnonzero((e >= local_max) & (e >= local_avg + 0.07)):
        if n > last + wait:
            count += 1
            last = n
    return count


def fold_tempo(bpm):
    while bpm >= TEMPO_MAX:
        bpm /= 2.0
    while 0 < bpm < TEMPO_MIN:
        bpm *= 2.0
    return bpm


def estimate_tempo(env):
    """Tempo from the onset envelope's autocorrelation, folded into 70 to 140 BPM.

    Each candidate in the octave is scored by the autocorrelation at its own
    period and at its doubles and halves (30 to 300 BPM), since folding makes
    them all the same answer anyway. Confidence is that score as an average
    correlation, 0 to 1: a click track gets most of the way, noise gets nearly none.
    """
    if len(env) < B_FPS * 4 or env.max() < FLUX_FLOOR:
        return None, 0.0
    e = env - env.mean()
    n = len(e)
    spec = np.fft.rfft(e, 2 * n)
    ac = np.fft.irfft(spec * np.conj(spec))[:n]
    if ac[0] <= 0:
        return None, 0.0
    ac = ac / ac[0]
    bpms = np.arange(TEMPO_MIN, TEMPO_MAX, 0.1)
    score = np.zeros_like(bpms)
    terms = np.zeros_like(bpms)
    for octave in (0.25, 0.5, 1.0, 2.0):
        cand = bpms * octave
        ok = (cand >= 30) & (cand <= 300)
        lags = 60.0 * B_FPS / cand
        ok &= lags < n - 1
        score[ok] += np.interp(lags[ok], np.arange(n), ac)
        terms[ok] += 1
    score = score / np.maximum(terms, 1)
    best = int(np.argmax(score))
    return float(bpms[best]), float(np.clip(score[best], 0.0, 1.0))


def basics(x):
    """The basic measurements of a slice: tempo, loudness, dynamics, brightness, onset rate."""
    if len(x) < SR:
        raise Failed("under a second of audio")
    frames = _frames(x)
    mag = np.abs(np.fft.rfft(frames * _B_WIN, axis=1))
    loud = loudness_db(x)
    total = mag.sum(axis=1)
    voiced = total > 1e-6 * max(1e-12, total.max())
    centroid = (mag[voiced] @ _B_FREQS) / total[voiced] if voiced.any() else np.zeros(1)
    env = onset_envelope(mag)
    tempo, conf = estimate_tempo(env)
    return {
        "tempo": _num(fold_tempo(tempo) if tempo else None, 1),
        "tempo_conf": _num(conf, 2),
        "loudness": _num(loud.mean(), 1),
        "dynamics": _num(np.percentile(loud, 95) - np.percentile(loud, 10), 1),
        "brightness": _num(centroid.mean(), 0),
        "onset_rate": _num(count_onsets(env) / (len(x) / SR), 2),
    }


# =============================================================================
# The two dials (versioned with ENGINE_VERSION)
# =============================================================================

def _loud_norm(db):
    return float(np.clip((db + 35.0) / 27.0, 0.0, 1.0))      # -35 dB quiet, -8 dB brick-walled


def _onset_norm(rate):
    return float(np.clip(rate / 5.0, 0.0, 1.0))


def dial_intensity(aggressive, relaxed, loudness, onset_rate):
    """Calm (0) to intense (1): mostly aggressive against relaxed, then loudness and onset rate."""
    heads = 0.5 + 0.5 * (aggressive - relaxed)
    return float(np.clip(0.6 * heads + 0.2 * _loud_norm(loudness) + 0.2 * _onset_norm(onset_rate), 0.0, 1.0))


def dial_mood(happy, sad):
    """Sad (0) to happy (1)."""
    return float(np.clip(0.5 + 0.5 * (happy - sad), 0.0, 1.0))


# =============================================================================
# Models
# =============================================================================

class Models:
    """Discogs-EffNet and its heads, checked against the manifest and loaded once."""

    def __init__(self, models_dir):
        import tract  # only here: basic mode must work without it

        manifest = json.loads(MANIFEST.read_text())
        for entry in manifest:
            path = Path(models_dir) / entry["file"]
            if not path.is_file():
                raise Failed(f"model missing: {entry['file']}")
            if path.stat().st_size != entry["bytes"] or _sha256(path) != entry["sha256"]:
                raise Failed(f"checksum mismatch: {entry['file']}")
        self.heads = {}
        for entry in manifest:
            runnable = tract.onnx().load(str(Path(models_dir) / entry["file"])).into_model().into_runnable()
            if entry["kind"] == "embedding":
                self.effnet, self.styles = runnable, entry["labels"]
            else:
                self.heads[entry["name"]] = (runnable, entry)
        if not hasattr(self, "effnet"):
            raise Failed("manifest names no embedding model")

    def embed(self, patches):
        """(n, 128, 96) patches to (style activations (n, 400), embeddings (n, 1280))."""
        out = self.effnet.run([np.ascontiguousarray(patches, dtype=np.float32)])
        return out[0].to_numpy(), out[1].to_numpy()

    def run_heads(self, embeddings):
        """Every head on (n, 1280), as per-window arrays: (n,) for a yes/no head, (n, k) otherwise."""
        result = {}
        for name, (runnable, entry) in self.heads.items():
            p = runnable.run([np.ascontiguousarray(embeddings, dtype=np.float32)])[0].to_numpy()
            if entry.get("positive"):
                result[name] = p[:, entry["labels"].index(entry["positive"])]
            else:
                result[name] = p
        return result


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _num(value, digits):
    if value is None:
        return None
    value = float(value)
    return round(value, digits) if math.isfinite(value) else None


def _b64_f16(vector):
    return base64.b64encode(np.asarray(vector, dtype="<f2").tobytes()).decode("ascii")


# =============================================================================
# Requests
# =============================================================================

def _path_of(req):
    path = req.get("path")
    if not isinstance(path, str) or not os.path.isabs(path):
        raise Failed("path must be absolute")
    if not os.path.isfile(path):
        raise Failed("file not found")
    return path


def analyse(req, models):
    path = _path_of(req)
    count = req.get("windows", DEFAULT_WINDOWS)
    if not isinstance(count, int) or isinstance(count, bool):
        count = DEFAULT_WINDOWS
    count = max(1, min(MAX_WINDOWS, count))
    duration = probe_duration(path)

    if duration < SHORT_CLIP:
        slice_start, slice_len = 0.0, duration
    else:
        slice_start, slice_len = max(0.0, duration / 2 - BASICS_SECONDS / 2), BASICS_SECONDS
    measured = basics(decode(path, slice_start, slice_len))
    response = {"status": "basic", "error": None, "duration": _num(duration, 2), "basics": measured}
    if models is None:
        return response

    kept = window_patches(path, window_starts(duration, count))
    if not kept:
        raise Failed("no audio in any window")
    starts = [start for start, _, _ in kept]
    patches = [patch for _, patch, _ in kept]
    window_loud = [float(loudness_db(audio).mean()) for _, _, audio in kept]
    styles, emb = models.embed(np.stack(patches))
    heads = models.run_heads(emb)

    loudness = measured["loudness"] if measured["loudness"] is not None else -35.0
    onset_rate = measured["onset_rate"] or 0.0
    track = {name: float(v.mean()) for name, v in heads.items() if v.ndim == 1}
    out_heads = {name: _num(v, 4) for name, v in track.items()}
    theme = heads.get("mtg_jamendo_moodtheme")
    if theme is not None:
        labels = models.heads["mtg_jamendo_moodtheme"][1]["labels"]
        out_heads["moodtheme"] = {label: _num(v, 4) for label, v in zip(labels, theme.mean(axis=0))}
    style_means = styles.mean(axis=0)
    out_heads["styles"] = [[models.styles[i], _num(style_means[i], 4)] for i in np.argsort(-style_means)[:5]]

    windows = []
    for i, start in enumerate(starts):
        w = {name: float(heads[name][i]) for name in WINDOW_HEADS if name in heads}
        windows.append({
            "start": start,
            "intensity": _num(dial_intensity(w.get("mood_aggressive", 0.5), w.get("mood_relaxed", 0.5),
                                             window_loud[i], onset_rate), 4),
            "mood": _num(dial_mood(w.get("mood_happy", 0.5), w.get("mood_sad", 0.5)), 4),
            "heads": {name: _num(v, 4) for name, v in w.items()},
        })

    response.update({
        "status": "ok",
        "intensity": _num(dial_intensity(track.get("mood_aggressive", 0.5), track.get("mood_relaxed", 0.5),
                                         loudness, onset_rate), 4),
        "mood": _num(dial_mood(track.get("mood_happy", 0.5), track.get("mood_sad", 0.5)), 4),
        "heads": out_heads,
        "windows": windows,
        "embedding": _b64_f16(emb.mean(axis=0)),
        "probe_start": starts[0],
        "probe_embedding": _b64_f16(emb[0]),
    })
    return response


def probe(req, models):
    if models is None:
        raise Failed("no model loaded (basic mode)")
    path = _path_of(req)
    start = req.get("start")
    if isinstance(start, bool) or not isinstance(start, (int, float)) or not math.isfinite(start) or start < 0:
        raise Failed("start must be a number of seconds")
    kept = window_patches(path, [round(float(start), 3)])
    if not kept:
        raise Failed("no audio at that point")
    _, emb = models.embed(kept[0][1][None])
    return {"status": "ok", "error": None, "embedding": _b64_f16(emb[0])}


def handle(line, models):
    rid = None
    try:
        try:
            req = json.loads(line)
        except ValueError:
            raise Failed("request is not valid JSON")
        if not isinstance(req, dict):
            raise Failed("request must be a JSON object")
        rid = req.get("id")
        op = req.get("op")
        if op == "analyse":
            result = analyse(req, models)
        elif op == "probe":
            result = probe(req, models)
        else:
            raise Failed(f"unknown op: {op!r}")
    except Failed as exc:
        result = {"status": "failed", "error": str(exc)}
    except Exception as exc:  # one bad track must never take the pass down with it
        log(f"{type(exc).__name__} on {line[:200]}")
        result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]}
    return {"id": rid, **result}


def start_models(args):
    """(models or None, reason or None). Any doubt at all means basic mode."""
    if args.basic:
        return None, "basic mode requested"
    if not args.models:
        return None, "no models directory given"
    if importlib.util.find_spec("tract") is None:
        return None, "tract is not installed for this machine"
    try:
        return Models(args.models), None
    except Failed as exc:
        return None, str(exc)
    except Exception as exc:
        log(f"model load failed: {exc!r}")
        return None, f"model load failed: {type(exc).__name__}"


def main(argv=None):
    parser = argparse.ArgumentParser(description="MusicGrabber sound analyser")
    parser.add_argument("--models", help="directory holding the weights named in models.json")
    parser.add_argument("--basic", action="store_true", help="basic measurements only, no models")
    args = parser.parse_args(argv)

    # The real stdout is for answers alone. Anything a library prints, from
    # Python or from C, lands on stderr instead of in the middle of a reply.
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    def emit(obj):
        out.write(json.dumps(obj, allow_nan=False) + "\n")
        out.flush()

    models, reason = start_models(args)
    if reason:
        log(f"basic mode: {reason}")
    try:
        emit({"ready": True, "mode": "full" if models else "basic", "engine_version": ENGINE_VERSION,
              "reason": reason})
        for line in sys.stdin:
            line = line.strip()
            if line:
                emit(handle(line, models))
    except BrokenPipeError:
        pass     # the worker has gone; so shall we
    return 0


if __name__ == "__main__":
    sys.exit(main())
