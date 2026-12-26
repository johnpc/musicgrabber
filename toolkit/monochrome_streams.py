"""What both Monochrome routes share: the stream cache and the duration check.

The tracks API (monochrome_tracks) and the Indiachrome relay (monochrome_relay)
speak different protocols, but each finds a recording by ISRC, remembers it
briefly, and refuses audio that runs the wrong length. Each keeps its own
cache, so one route's stream handle is never offered as the other's.
"""

from collections import OrderedDict
import threading
import time

from mutagen.mp4 import MP4

from core.constants import MONOCHROME_STREAM_CACHE_SIZE, MONOCHROME_STREAM_CACHE_TTL


class RecordingMismatch(ValueError):
    """Monochrome answered, but its audio is not a usable match."""


def check_duration(actual: float, expected: float) -> None:
    # Lengths come rounded to whole seconds. More slack than this invites radio edits
    # and thirty-second tasters to impersonate the album recording.
    if expected <= 0 or actual <= 0 or abs(actual - expected) > max(2, expected * 0.01):
        raise RecordingMismatch(f"Audio duration {actual:.1f}s does not match {expected:.1f}s")


def check_aac(audio: MP4, size: int, duration: float) -> None:
    """Check the codec, bitrate and duration, and that the body is all there."""
    info = audio.info
    if not str(info.codec or "").startswith("mp4a") or info.bitrate < 300000:
        raise RecordingMismatch("Monochrome stream is not a 320 kbps AAC")
    check_duration(info.length, duration)
    # The index states the full length even when the body has been cut down to a
    # preview, so the bytes have to add up as well. Container overhead only adds.
    if size * 8 < info.bitrate * duration * 0.95:
        raise RecordingMismatch(f"Monochrome AAC is {size // 1024} KB, too short for {duration:.0f}s")


class StreamCache:
    """Recently resolved recordings by ISRC, oldest evicted first, each for a while."""

    def __init__(self):
        self._lock = threading.Lock()
        self._rows: OrderedDict[str, tuple[dict, float]] = OrderedDict()

    def get(self, isrc: str) -> dict | None:
        with self._lock:
            cached = self._rows.get(isrc)
            if cached and time.monotonic() - cached[1] < MONOCHROME_STREAM_CACHE_TTL:
                self._rows.move_to_end(isrc)
                return dict(cached[0])
            self._rows.pop(isrc, None)
        return None

    def put(self, isrc: str, result: dict) -> None:
        with self._lock:
            self._rows[isrc] = (result, time.monotonic())
            while len(self._rows) > MONOCHROME_STREAM_CACHE_SIZE:
                self._rows.popitem(last=False)

    def recording(self, stream_url: str) -> dict:
        """Snapshot identity before downloading; other searches may evict the cache."""
        with self._lock:
            expected = next((row[0] for row in self._rows.values()
                             if row[0]["_stream_url"] == stream_url), None)
        if not expected:
            raise RecordingMismatch("Stream metadata expired; resolve the recording again")
        return expected

    def clear(self) -> None:
        with self._lock:
            self._rows.clear()

    def __iter__(self):
        with self._lock:
            return iter(list(self._rows))

    def __len__(self) -> int:
        with self._lock:
            return len(self._rows)
