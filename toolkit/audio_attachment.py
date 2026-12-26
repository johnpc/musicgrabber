"""
MusicGrabber - Is this attachment really music?

A file somebody posted to a channel comes with a name, a type, and a length, all
of them typed in by whoever posted it. None of that is evidence. This reads the
file itself, in an order that matters: its size, then its first bytes, and only
then does ffmpeg get to open it. ffmpeg goes by content and not by name, so a
playlist renamed "song.mp3" would otherwise have it fetching whatever addresses,
or files on this server, the poster cared to list inside.

What this does not judge: a FLAC made from an MP3 is still music, and the
lossless check in the ordinary download path has the say on that.
"""

from pathlib import Path

from core.constants import SELECTED_RESULT_DURATION_TOLERANCE, SELECTED_RESULT_MIN_SHORTFALL_SECS
from toolkit.audio_length import verify_length
from toolkit.ffprobe import ProbeError, ffprobe_json

# Worth comparing with the size Telegram gives before downloading a byte.
MAX_ATTACHMENT_BYTES = 500 * 1024 * 1024

# Enough for the first Ogg page, which names its codec.
_HEAD_BYTES = 512

# Two spellings of one thing: no reason to rename.
_SAME_AS = {".aiff": (".aiff", ".aif")}


def check_attachment(path: Path, claimed_seconds: float | None = None) -> Path:
    """Check that *path* is a whole piece of music, about as long as its post said.

    Returns where it is now: an extension that does not suit its contents is
    put right, and first, since the length check goes by it. Raises ValueError,
    with a reason fit for the Queue, if the file should not be kept; it is then
    still at *path*, for the caller to clear away. A header that undersells its
    length is corrected (verify_length).
    """
    path = Path(path)
    try:
        size = path.stat().st_size
        if not size:
            raise ValueError("The attachment is empty")
        if size > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"The attachment is too big for one song: {size // 1024 ** 2} MB, "
                             f"and the limit is {MAX_ATTACHMENT_BYTES // 1024 ** 2} MB")
        known = _real_extension(path)
    except OSError as exc:
        raise ValueError("The attachment could not be read") from exc
    if not known:
        raise ValueError("The attachment is not a music file, whatever its name says")

    try:
        streams = ffprobe_json(
            path, "stream=codec_type:stream_disposition=attached_pic", audio_only=False, timeout=30,
        ).get("streams") or []
    except ProbeError as exc:
        raise ValueError("The attachment starts like a music file, but cannot be opened as one") from exc
    if any(s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic") for s in streams):
        raise ValueError("The attachment is a video, not a song")
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise ValueError("The attachment has no audio in it")

    if path.suffix.lower() in _SAME_AS.get(known, (known,)):
        _check_length(path, claimed_seconds)
        return path
    named = path.with_name(path.stem + known)
    if named.exists():
        raise ValueError(f"The attachment is really {known}, and there is already a file by that name")
    path.rename(named)
    try:
        _check_length(named, claimed_seconds)
    except BaseException:
        named.rename(path)
        raise
    return named


def _check_length(path: Path, claimed_seconds: float | None) -> None:
    whole, reason, seconds = verify_length(path)
    if not whole:
        raise ValueError(reason)
    if claimed_seconds and claimed_seconds > 0:
        allowed = max(SELECTED_RESULT_MIN_SHORTFALL_SECS, claimed_seconds * SELECTED_RESULT_DURATION_TOLERANCE)
        if abs(seconds - claimed_seconds) > allowed:
            raise ValueError(f"The attachment plays for {_mmss(seconds)}, but its post says {_mmss(claimed_seconds)}")


def _real_extension(path: Path) -> str | None:
    """The extension for what the file's first bytes say it is; None if that is not audio we know."""
    with path.open("rb") as file:
        start = 0
        # An ID3 tag can sit in front of anything, so what counts is what follows it.
        while (tag := file.read(10))[:3] == b"ID3" and len(tag) == 10:
            length = 0
            for byte in tag[6:]:
                length = length << 7 | byte & 0x7F
            start += 10 + length + (10 if tag[5] & 0x10 else 0)
            file.seek(start)
        file.seek(start)
        head = file.read(_HEAD_BYTES)
        # Some taggers leave padding beyond the end of the tag.
        while start and head and not head.strip(b"\0"):
            head = file.read(_HEAD_BYTES)
        if start:
            head = head.lstrip(b"\0") + file.read(_HEAD_BYTES)

    if head.startswith(b"fLaC"):
        return ".flac"
    if head.startswith(b"OggS"):
        return ".opus" if b"OpusHead" in head else ".ogg"
    if head[4:8] == b"ftyp":
        return ".m4a"
    if head[:4] in (b"RIFF", b"RF64") and head[8:12] == b"WAVE":
        return ".wav"
    if head.startswith(b"FORM") and head[8:12] in (b"AIFF", b"AIFC"):
        return ".aiff"
    if head.startswith(b"\x1aE\xdf\xa3"):
        return ".webm"
    if head.startswith(b"wvpk"):
        return ".wv"
    if head.startswith(b"MAC "):
        return ".ape"
    # An MPEG frame: eleven set bits, then Layer III.
    if len(head) > 1 and head[0] == 0xFF and head[1] & 0xE6 == 0xE2:
        return ".mp3"
    return None


def _mmss(seconds: float) -> str:
    return f"{round(seconds) // 60}:{round(seconds) % 60:02d}"
