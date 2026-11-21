"""
MusicGrabber - Asking ffprobe one question at a time, in one place

Nine corners of the downloader used to build their own ffprobe command, each
with its own idea of a timeout and what a failure looks like. They all ask
here now.

Always JSON, never CSV: ReplayGain arrives as side data, which turns a CSV
line into "44100," and quietly fails every isdigit() that reads it.
"""

import json
import subprocess
from pathlib import Path


class ProbeError(Exception):
    """ffprobe could not answer. str(error) is a reason fit for a job's log."""


def ffprobe_json(path: Path, entries: str, *, audio_only: bool = True, timeout: float = 10) -> dict:
    """Run ffprobe for *entries* (its -show_entries syntax) and return the parsed JSON.

    *audio_only* limits the streams to the first audio one. Raises ProbeError
    when ffprobe cannot be run, fails, or returns something that is not JSON.
    """
    cmd = ["ffprobe", "-v", "error"]
    if audio_only:
        cmd += ["-select_streams", "a:0"]
    cmd += ["-show_entries", entries, "-of", "json", str(path)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        raise ProbeError(f"ffprobe execution failed: {e}") from e
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise ProbeError(f"ffprobe failed: {stderr or 'unknown ffprobe error'}")
    try:
        info = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as e:
        raise ProbeError("ffprobe returned invalid JSON") from e
    if not isinstance(info, dict):
        raise ProbeError("ffprobe returned invalid JSON")
    return info


def probe_stream(path: Path, *fields: str, timeout: float = 10) -> dict | None:
    """The requested fields of the file's first audio stream, as ffprobe reports them.

    Values are left exactly as ffprobe gives them (mostly strings, but
    bits_per_sample is a number, and its 0 must stay falsy); a field it does
    not report is left out.
    None when ffprobe fails, times out, or finds no audio stream at all.
    """
    try:
        info = ffprobe_json(path, "stream=" + ",".join(fields), timeout=timeout)
    except ProbeError:
        return None
    streams = info.get("streams")
    if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
        return None
    stream = streams[0]
    return {field: stream[field] for field in fields if stream.get(field) is not None}
