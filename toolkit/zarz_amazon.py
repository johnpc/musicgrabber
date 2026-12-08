"""Fetch Amazon Music's lossless bytes resolved by the Zarz gateway, and decrypt.

Unlike the Tidal leg (toolkit/zarz.py), which is handed a clean FLAC manifest,
Amazon's stream is a single DRM-protected MP4. The gateway has already done the
Widevine licence exchange and returns the content key alongside the stream URL,
so there is no CDM here: we transfer the encrypted file and let ffmpeg decrypt
it in place with that key, exactly one local file at a time.
"""

import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from mutagen.flac import FLAC

from core.constants import (
    AMAZON_AUDIO_HOSTS, AMAZON_KEY_RE, TIMEOUT_ZARZ_DOWNLOAD, TIMEOUT_ZARZ_HTTP,
)
from toolkit.audio_length import verify_length
from toolkit.zarz_diagnostics import transport_failure
from toolkit.zarz_amazon_session import resolve_amazon

_KEY_RE = re.compile(AMAZON_KEY_RE)


def _cdn_url(url):
    """Accept only an https Amazon audio CDN URL, with no embedded credentials."""
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or parts.username or parts.password
            or parts.port not in (None, 443)
            or not any(host == domain or host.endswith("." + domain)
                       for domain in AMAZON_AUDIO_HOSTS)):
        raise ValueError("Zarz returned an unexpected Amazon audio host")
    return url


def _normalise_codec(codec):
    codec = str(codec or "").lower().strip()
    return codec.split(".")[0] if "." in codec else codec


def _media(asin, codec):
    """The gateway's one answer for this track, flattened and sanity-checked."""
    data = resolve_amazon(asin, codec)
    if isinstance(data, list):
        data = data[0] if data else {}
    audio = (data or {}).get("audio") or {}
    url = audio.get("url") or ""
    key = (audio.get("key") or "").strip().lower()
    reported = _normalise_codec(audio.get("codec")) or codec
    if reported != "flac":
        raise RuntimeError("Zarz Amazon stream lookup returned audio that is not the lossless FLAC requested")
    if not _KEY_RE.fullmatch(key):
        # Amazon's catalogue is DRM-protected; a FLAC stream without a usable
        # content key is not something we can turn into audio.
        raise RuntimeError("Zarz Amazon stream lookup returned no usable Amazon decryption key")
    return _cdn_url(url), key, audio


def download_amazon(asin, output_path, expected_duration, codec="flac"):
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        url, key, audio = _media(asin, codec)
        deadline = time.monotonic() + TIMEOUT_ZARZ_DOWNLOAD
        with tempfile.TemporaryDirectory(prefix="zarz-amz-", dir=path.parent) as scratch:
            encrypted = Path(scratch) / "audio.mp4"
            with httpx.Client(timeout=TIMEOUT_ZARZ_HTTP, follow_redirects=False) as client, \
                    client.stream("GET", url) as response:
                response.raise_for_status()
                with encrypted.open("wb") as file:
                    for chunk in response.iter_bytes(65536):
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Zarz Amazon transfer timed out")
                        file.write(chunk)
            if not encrypted.stat().st_size:
                raise RuntimeError("Zarz returned an empty Amazon stream")
            # ffmpeg only ever opens the one local file we just wrote, never a
            # URL of the manifest's choosing. The content key goes on its
            # command line because ffmpeg takes -decryption_key no other way;
            # the process is short-lived and the key is single-use per track.
            result = subprocess.run(
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                 "-decryption_key", key, "-i", str(encrypted),
                 "-map", "0:a:0", "-c:a", "copy", str(path)],
                capture_output=True, timeout=max(1, deadline - time.monotonic()),
            )
            if result.returncode or not path.exists():
                raise RuntimeError("Zarz Amazon audio decryption failed")
        whole, reason, seconds = verify_length(path, silent_ok=True)
        if not whole:
            raise RuntimeError(f"Zarz Amazon audio validation failed its length check ({reason})")
        info = FLAC(path).info
        if info.bits_per_sample < 16 or info.sample_rate < 44100:
            raise RuntimeError("Zarz Amazon audio validation found audio below CD quality")
        # A known duration (from the ISRC that pinned the track) gets an early
        # check; a bare ASIN carries none, and downloads/checks.py still holds
        # the bytes to MusicBrainz and the chosen result afterwards.
        if expected_duration and abs(seconds - expected_duration) > max(5, expected_duration * 0.02):
            raise RuntimeError("Zarz Amazon audio validation found a duration mismatch for the requested recording")
    except Exception as error:
        path.unlink(missing_ok=True)
        if isinstance(error, httpx.HTTPError):
            raise transport_failure("Zarz Amazon audio transfer", error) from None
        if isinstance(error, subprocess.TimeoutExpired):
            raise RuntimeError("Zarz Amazon audio decryption timed out") from None
        raise
