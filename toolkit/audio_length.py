"""
MusicGrabber - How long a file really is

A header can claim anything. A FLAC encoded to a pipe, or copied out of DASH
fragments, says it holds no samples at all; a fragmented M4A says it lasts no
time; an MP3 with no Xing header leaves every reader to guess from its first
frame; and a download cut off halfway still claims the whole song. Decoding to
the end is the only honest answer, so every downloaded file is decoded.

A header that undersells the audio is rewritten to match without touching a
frame of it: a FLAC has its sample count filled in, an MP3 or M4A is repackaged
exactly as it stands. A header that knows its length and promises more than
decodes belongs to a file cut short, and that file is refused.
"""

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

from core.constants import LENGTH_AGREEMENT_RATIO, LENGTH_AGREEMENT_SECS, TIMEOUT_LENGTH_DECODE

# Repackaged by stream copy when the header undersells: a fresh moov for an
# MP4, a Xing header for an MP3. A FLAC's sample count is written in place.
_REMUX_OPTIONS = {
    ".m4a": ["-movflags", "+faststart"],
    ".mp4": ["-movflags", "+faststart"],
    ".mp3": ["-write_xing", "1"],
}


def verify_length(path) -> tuple[bool, str, float]:
    """Decode a file to the end and make its header tell the truth.

    Returns (ok, reason, seconds that decode). Not ok when nothing decodes, or
    when a header that knows its length promises more than the file holds.
    """
    path = Path(path)
    counted = _decoded_samples(path)
    if counted is None:
        return False, "Decoding the audio to check its length timed out", 0.0
    samples, rate = counted
    if not samples:
        return False, "No audio decodes from this file, so it would not play", 0.0
    seconds = samples / rate
    claimed = _header_seconds(path)
    if claimed is None or _agrees(claimed, seconds):
        # None: no reader for this container (WebM), so there is no header to fix.
        return True, "", seconds
    if claimed > seconds and not _header_guesses(path):
        return False, (f"File is cut short: it says {_mmss(claimed)} "
                       f"but the audio stops at {_mmss(seconds)}"), seconds
    fixed = _rewrite_header(path, samples, rate)
    print(f"Length check: {path.name} said {claimed:.1f}s and plays {seconds:.1f}s; "
          f"{'header rewritten to match' if fixed else 'header left as it was'}")
    return True, "", seconds


def _decoded_samples(path: Path) -> tuple[int, int] | None:
    """(samples, rate) of the first audio stream, decoded to the end; None on timeout.

    One byte per sample, mono, at the stream's own rate, counted as it streams
    past, so a two-hour mix never sits in memory and a FLAC's count is exact.
    """
    rate = _sample_rate(path)
    if not rate:
        return 0, 0
    proc = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "quiet", "-i", str(path), "-map", "0:a:0",
         "-ac", "1", "-ar", str(rate), "-f", "u8", "-acodec", "pcm_u8", "pipe:1"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    watchdog = threading.Timer(TIMEOUT_LENGTH_DECODE, proc.kill)
    watchdog.start()
    samples = 0
    try:
        while chunk := proc.stdout.read(1 << 20):
            samples += len(chunk)
        proc.wait()
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        proc.stdout.close()
    if proc.returncode < 0:
        return None
    return samples, rate


def _sample_rate(path: Path) -> int:
    # JSON, not CSV: ReplayGain arrives as side data, which turns the CSV line
    # into "44100," and would have every tagged file refused as unplayable.
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=sample_rate", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        streams = json.loads(result.stdout or "{}").get("streams") or [{}]
        return int(streams[0].get("sample_rate") or 0)
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        return 0


def _header_seconds(path: Path) -> float | None:
    """The length the file's header gives, as tag readers and players see it.

    0.0 when it gives none; None when mutagen has no reader for the container.
    """
    try:
        import mutagen
        audio = mutagen.File(str(path))
    except Exception:
        return 0.0
    if audio is None:
        return None
    return float(getattr(audio.info, "length", 0) or 0)


def _header_guesses(path: Path) -> bool:
    """An MP3 with no Xing, Info or VBRI header: its length is a guess, not a claim."""
    if path.suffix.lower() != ".mp3":
        return False
    try:
        from mutagen.mp3 import MP3, BitrateMode
        return MP3(str(path)).info.bitrate_mode == BitrateMode.UNKNOWN
    except Exception:
        return False


def _agrees(claimed: float, seconds: float) -> bool:
    return abs(claimed - seconds) <= max(LENGTH_AGREEMENT_SECS, seconds * LENGTH_AGREEMENT_RATIO)


def _rewrite_header(path: Path, samples: int, rate: int) -> bool:
    suffix = path.suffix.lower()
    if suffix == ".flac":
        try:
            from mutagen.flac import FLAC
            audio = FLAC(str(path))
            if audio.info.sample_rate != rate:
                return False
            audio.info.total_samples = samples
            audio.save()
        except Exception:
            return False
    elif suffix in _REMUX_OPTIONS:
        if not _remux(path, _REMUX_OPTIONS[suffix]):
            return False
    else:
        return False
    claimed = _header_seconds(path)
    return claimed is not None and _agrees(claimed, samples / rate)


def _remux(path: Path, options: list[str]) -> bool:
    """Repackage by stream copy beside the original, then swap it in."""
    temp = path.with_name(f".{path.stem}.relength{path.suffix}")
    try:
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(path),
             "-map", "0", "-c", "copy", "-map_metadata", "0", *options, str(temp)],
            capture_output=True, timeout=TIMEOUT_LENGTH_DECODE,
        )
        if result.returncode or not temp.exists() or temp.stat().st_size == 0:
            return False
        shutil.copymode(path, temp)
        os.replace(temp, path)
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False
    finally:
        temp.unlink(missing_ok=True)


def _mmss(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"
