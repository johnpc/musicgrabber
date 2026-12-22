"""
MusicGrabber - Converted copies for the player

A browser decodes what it decodes: ALAC plays in Safari and nowhere else,
Opus is patchy on older Safari, and so on. When the player says it cannot
play a file, it gets a converted copy instead: FLAC for a lossless original,
so nothing is lost, and MP3 for a lossy one, since everything plays MP3.

A device on a slow connection can also ask for a smaller copy: Opus at one
of three bitrates (MP3 at the same bitrate for a browser without Opus), so a
FLAC over a thin home uplink plays instead of stuttering. Never upwards: a
lossy file already that small goes as it is.

The copy is a temporary file, not a stream, so seeking and range requests
work as they do for an original. A small cache keeps the last few, which
covers an album on repeat; the library itself is never touched.
"""

import hashlib
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from core.constants import PLAYER_TRANSCODE_CACHE_FILES, PLAYER_TRANSCODE_TIMEOUT_SECONDS

# What an original is converted to. Anything not listed here is lossy.
_LOSSLESS = {"alac", "flac", "wav", "aiff", "ape", "wavpack"}

_TARGETS = {
    "flac": (".flac", "audio/flac", ["-c:a", "flac", "-compression_level", "0"]),
    "mp3": (".mp3", "audio/mpeg", ["-c:a", "libmp3lame", "-q:a", "0"]),
}

# The player's streaming quality presets, in kbps.
QUALITIES = {"high": 256, "medium": 160, "low": 96}

_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}


class TranscodeError(Exception):
    pass


def cache_dir() -> Path:
    return Path(tempfile.gettempdir()) / "musicgrabber-player"


def target_for(codec: str | None) -> str:
    return "flac" if (codec or "").lower() in _LOSSLESS else "mp3"


def worth_reducing(codec: str | None, bitrate_kbps: int | None, quality: str) -> bool:
    """Lossless always is; a lossy file only when it is bigger than asked for.

    A lossy file of unknown bitrate is converted, since the preset is small
    enough that it will very likely shrink, and guessing wrong costs a few
    seconds of ffmpeg rather than a stutter.
    """
    if (codec or "").lower() in _LOSSLESS:
        return True
    return not bitrate_kbps or bitrate_kbps > QUALITIES[quality]


def _key_lock(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def _prune(keep: Path) -> None:
    """Keep the few copies wanted most recently. The one just made is never the casualty."""
    try:
        files = sorted(
            (p for p in cache_dir().iterdir() if p.is_file() and p != keep),
            key=lambda p: p.stat().st_atime_ns, reverse=True,
        )
    except OSError:
        return
    for stale in files[max(0, PLAYER_TRANSCODE_CACHE_FILES - 1):]:
        try:
            stale.unlink()
        except OSError:
            pass


def converted_copy(source: Path, codec: str | None) -> tuple[Path, str]:
    """A playable copy of `source` and its media type, made if not already cached."""
    return _copy(source, *_TARGETS[target_for(codec)], label="compat")


def converted_type(codec: str | None) -> tuple[str, str]:
    """The suffix and media type converted_copy will produce for this codec."""
    suffix, mime, *_rest = _TARGETS[target_for(codec)]
    return suffix, mime


def reduced_copy(source: Path, quality: str, target: str = "opus") -> tuple[Path, str]:
    """A smaller copy for a slow connection: Opus, or MP3 where Opus will not play."""
    kbps = QUALITIES[quality]
    if target == "mp3":
        spec = (".mp3", "audio/mpeg", ["-c:a", "libmp3lame", "-b:a", f"{kbps}k"])
    else:
        spec = (".opus", "audio/ogg", ["-c:a", "libopus", "-b:a", f"{kbps}k", "-vbr", "on"])
    return _copy(source, *spec, label=f"{target}{kbps}")


def _copy(source: Path, suffix: str, mime: str, codec_args: list[str], label: str) -> tuple[Path, str]:
    """Make (or reuse) the copy. Keyed on the file's path, size and mtime, so an
    upgraded or retagged original gets a fresh copy rather than yesterday's, and
    on the label, so a 96 kbps copy is never handed to someone who asked for 256."""
    st = source.stat()
    key = hashlib.sha256(f"{source}\0{st.st_size}\0{st.st_mtime_ns}\0{label}".encode()).hexdigest()[:32]
    out = cache_dir() / f"{key}{suffix}"
    with _key_lock(key):
        if out.is_file() and out.stat().st_size > 0:
            # Recently wanted: last in the queue for pruning. Only the access time
            # moves, because the ETag comes from the modified time, and a new one
            # makes a player start the download again instead of carrying on.
            os.utime(out, ns=(time.time_ns(), out.stat().st_mtime_ns))
            return out, mime
        cache_dir().mkdir(parents=True, exist_ok=True)
        partial = out.with_name(f"{out.name}.part")
        try:
            done = subprocess.run(
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                 "-i", str(source), "-map", "0:a:0", "-vn", "-map_metadata", "-1",
                 *codec_args, "-f", suffix.lstrip("."), str(partial)],
                capture_output=True, timeout=PLAYER_TRANSCODE_TIMEOUT_SECONDS,
            )
            if done.returncode != 0 or not partial.is_file() or partial.stat().st_size == 0:
                detail = (done.stderr or b"").decode("utf-8", "ignore").strip().splitlines()
                raise TranscodeError(detail[-1] if detail else "ffmpeg produced nothing")
            os.replace(partial, out)
        except subprocess.TimeoutExpired:
            raise TranscodeError("converting this file took too long")
        except OSError as exc:
            raise TranscodeError(str(exc))
        finally:
            try:
                partial.unlink()
            except OSError:
                pass
    _prune(out)
    return out, mime
