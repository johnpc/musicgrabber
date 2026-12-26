"""
MusicGrabber - Copies that can be trusted

Soulseek moves across mounts, Usenet imports and torrent copies all hand a file
from one folder to another and need to know it arrived whole before anything
else happens to either copy.
"""

import hashlib
from pathlib import Path

from core.constants import COPY_HASH_CHUNK_BYTES


def _sha256_of(path: Path) -> str:
    """SHA-256 of a file, read in chunks so a 24-bit FLAC doesn't live in RAM."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(COPY_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_copy(source: Path, dest: Path) -> tuple[bool, str]:
    """Confirm a copy arrived intact. Size first (cheap), then SHA-256 (certain)."""
    try:
        source_size = source.stat().st_size
        dest_size = dest.stat().st_size
    except OSError as e:
        return False, f"could not stat both files ({e})"

    if source_size != dest_size:
        return False, f"size mismatch, {source_size} vs {dest_size} bytes"

    try:
        if _sha256_of(source) != _sha256_of(dest):
            return False, "SHA-256 mismatch"
    except OSError as e:
        return False, f"could not hash both files ({e})"

    return True, ""
