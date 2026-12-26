"""The numpy mel front end Discogs-EffNet expects, standing in for Essentia's.

Essentia's TensorflowInputMusiCNN: 16 kHz mono, 512-sample frames on a hop of
256, a Hann window, the power spectrum through 96 Slaney mel bands from 0 to
8 kHz, then log10(1 + 10000x). Checked against essentia-tensorflow in spike 2
(docs/tools/songs-like-this-spike/): the embedding matched to 1.7e-5 and the
heads to four decimal places, provided the first frame is centred on sample 0
the way Essentia's FrameCutter does it, which is what `centre` is for.

Runs under the sound analyser's own Python (numpy only); the app never imports it.
"""

import numpy as np

SR = 16000
N = 512
HOP = 256
NB = 96
FMIN = 0.0
FMAX = 8000.0
PATCH_FRAMES = 128
# Samples making exactly one patch: with `centre`, 127 hops plus half a frame;
# without it (the caller supplies the half-frame of audio before the window
# itself), one hop more.
PATCH_SAMPLES = (PATCH_FRAMES - 1) * HOP + N // 2
_LOG_STEP = np.log(6.4) / 27.0


def hz2mel(f):
    """Slaney's mel scale: linear below 1 kHz, logarithmic above."""
    f = np.asarray(f, dtype=np.float64)
    lin = f / (200.0 / 3)
    return np.where(f >= 1000.0, 15.0 + np.log(np.maximum(f, 1e-9) / 1000.0) / _LOG_STEP, lin)


def mel2hz(m):
    m = np.asarray(m, dtype=np.float64)
    return np.where(m >= 15.0, 1000.0 * np.exp(_LOG_STEP * (m - 15.0)), m * (200.0 / 3))


def filterbank(n=N, sr=SR, bands=NB, fmin=FMIN, fmax=FMAX):
    """Triangular Slaney bands, area-normalised, as a (bands, n // 2 + 1) matrix.

    The defaults are EffNet's; the basic measurements borrow a coarser one.
    """
    nbin = n // 2 + 1
    fpts = mel2hz(np.linspace(hz2mel(fmin), hz2mel(fmax), bands + 2))
    freqs = np.arange(nbin) * sr / n
    fb = np.zeros((bands, nbin))
    for i in range(bands):
        lo, c, hi = fpts[i], fpts[i + 1], fpts[i + 2]
        up = (freqs - lo) / (c - lo)
        dn = (hi - freqs) / (hi - c)
        fb[i] = np.maximum(0, np.minimum(up, dn)) * (2.0 / (hi - lo))
    return fb


_W = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(N) / (N - 1))
_FB = filterbank()


def mel_frames(x, centre=True):
    """Log-mel frames, (frames, 96) float32.

    With `centre`, 256 zeros go in front so the first frame is centred on
    sample 0 (Essentia's way at the start of a file). Without it, the caller
    has already decoded those 256 samples of real audio before the window.
    """
    x = np.asarray(x, dtype=np.float32)
    if centre:
        x = np.concatenate([np.zeros(N // 2, np.float32), x])
        nfr = max(1, int(np.ceil((len(x) - N) / HOP)) + 1)
    else:
        nfr = max(1, int(np.ceil((len(x) - HOP) / HOP)))
    pad = np.zeros((nfr - 1) * HOP + N, dtype=np.float32)
    pad[:len(x)] = x[:len(pad)]
    idx = np.arange(N)[None, :] + HOP * np.arange(nfr)[:, None]
    mag = np.abs(np.fft.rfft(pad[idx] * _W, axis=1))
    mel = (mag ** 2) @ _FB.T
    return np.log10(10000.0 * mel + 1.0).astype(np.float32)


def patches(mel, size=PATCH_FRAMES, hop=62):
    """Cut frames into EffNet patches of 128, overlapping on a hop of 62 (Essentia's)."""
    out = []
    i = 0
    while i + size <= mel.shape[0]:
        out.append(mel[i:i + size])
        i += hop
    return np.stack(out)
