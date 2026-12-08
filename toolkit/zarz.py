"""Fetch original lossless Tidal bytes resolved by the Zarz gateway."""

import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

import httpx
from mutagen.flac import FLAC

from core.constants import (
    TIMEOUT_ZARZ_DOWNLOAD, TIMEOUT_ZARZ_HTTP, ZARZ_MAX_SEGMENTS,
    ZARZ_SEGMENT_CONCURRENCY,
)
from toolkit.audio_length import verify_length
from toolkit.zarz_diagnostics import transport_failure
from toolkit.zarz_session import resolve_tidal


def _cdn_url(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or parts.username or parts.password
            or parts.port not in (None, 443)
            or not any(host == domain or host.endswith("." + domain)
                       for domain in ("audio.tidal.com", "manifest.tidal.com"))):
        raise ValueError("Zarz returned an unexpected audio host")
    return url


def _segments(raw):
    """Accept the unencrypted FLAC SegmentTemplate contract, with bounded work.

    Fetch segments ourselves so ffmpeg only opens a local file. A remote
    manifest never gets to ask ffmpeg to fetch URLs of its own choosing.
    """
    # The XML is a stranger's, and ElementTree is safe with it: it never fetches an
    # external entity, and the image's expat (2.9) caps entity expansion, so a
    # billion laughs ends in a ParseError (tested in test_zarz.py).
    root = ET.fromstring(raw)  # nosec B314 - expat caps entity expansion, see above
    reps = root.findall(".//{*}Representation")
    if len(reps) != 1 or reps[0].get("codecs", "").lower() != "flac":
        raise ValueError("Zarz manifest is not a single FLAC stream")
    if root.findall(".//{*}ContentProtection"):
        raise ValueError("Zarz returned an encrypted stream")
    template = reps[0].find("{*}SegmentTemplate")
    if template is None:
        raise ValueError("Zarz returned an unsupported audio manifest")
    first = int(template.get("startNumber", "1"))
    media = template.get("media", "")
    if first < 0 or "$Number$" not in media or "$" in media.replace("$Number$", ""):
        raise ValueError("Zarz returned an unsupported segment template")
    count = 0
    for segment in template.findall("{*}SegmentTimeline/{*}S"):
        repeat = int(segment.get("r", "0"))
        if repeat < 0 or int(segment.get("d", "0")) <= 0:
            raise ValueError("Zarz returned an unbounded segment timeline")
        count += repeat + 1
        if count > ZARZ_MAX_SEGMENTS:
            raise ValueError("Zarz audio manifest is too large")
    if not count:
        raise ValueError("Zarz audio manifest contains no segments")
    return [_cdn_url(template.get("initialization", ""))] + [
        _cdn_url(media.replace("$Number$", str(number)))
        for number in range(first, first + count)
    ]


def _fetch(client, url, deadline):
    if time.monotonic() >= deadline:
        raise RuntimeError("Zarz audio transfer timed out")
    response = client.get(_cdn_url(url))
    response.raise_for_status()
    if not response.content:
        raise RuntimeError("Zarz returned an empty audio segment")
    return response.content


def download_tidal(track_id, output_path, expected_duration):
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = resolve_tidal(track_id).get("data") or {}
        if data.get("assetPresentation") != "FULL" or data.get("audioQuality") != "LOSSLESS":
            raise RuntimeError("Zarz Tidal stream lookup did not supply full lossless audio")
        encoded = data.get("manifest", "")
        if not isinstance(encoded, str) or len(encoded) > 1024 * 1024:
            raise ValueError("Zarz Tidal stream lookup returned an invalid audio manifest")
        raw = base64.b64decode(encoded, validate=True)
        deadline = time.monotonic() + TIMEOUT_ZARZ_DOWNLOAD
        with httpx.Client(timeout=TIMEOUT_ZARZ_HTTP, follow_redirects=False) as client:
            if raw.lstrip().startswith(b"<"):
                urls = _segments(raw)
                with tempfile.TemporaryDirectory(prefix="zarz-", dir=path.parent) as scratch:
                    assembled = Path(scratch) / "audio.mp4"
                    with assembled.open("wb") as file, ThreadPoolExecutor(max_workers=ZARZ_SEGMENT_CONCURRENCY) as pool:
                        # Small batches bound memory; map preserves manifest order.
                        for start in range(0, len(urls), ZARZ_SEGMENT_CONCURRENCY):
                            batch = urls[start:start + ZARZ_SEGMENT_CONCURRENCY]
                            for chunk in pool.map(lambda url: _fetch(client, url, deadline), batch):
                                file.write(chunk)
                    result = subprocess.run(
                        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                         "-i", str(assembled), "-map", "0:a:0", "-c:a", "copy", str(path)],
                        capture_output=True, timeout=max(1, deadline - time.monotonic()),
                    )
                    if result.returncode:
                        raise RuntimeError("Zarz Tidal audio assembly failed")
            else:
                manifest = json.loads(raw)
                if (manifest.get("encryptionType", "NONE") != "NONE"
                        or manifest.get("codecs", "").lower() != "flac"
                        or len(manifest.get("urls") or []) != 1):
                    raise ValueError("Zarz Tidal stream lookup returned an unsupported lossless stream")
                with client.stream("GET", _cdn_url(manifest["urls"][0])) as response:
                    response.raise_for_status()
                    with path.open("wb") as file:
                        for chunk in response.iter_bytes(65536):
                            if time.monotonic() >= deadline:
                                raise RuntimeError("Zarz audio transfer timed out")
                            file.write(chunk)
        # Decoded rather than read off the header: an init segment that never
        # states the length leaves the copy claiming no samples at all, which
        # verify_length fills in (GitLab #105). Silence is left to the integrity
        # check that runs next, which knows whether the tracklist calls for it.
        whole, reason, seconds = verify_length(path, silent_ok=True)
        if not whole:
            raise RuntimeError(f"Zarz Tidal audio validation failed its length check ({reason})")
        info = FLAC(path).info
        if info.bits_per_sample < 16 or info.sample_rate < 44100:
            raise RuntimeError("Zarz Tidal audio validation found audio below CD quality")
        if not expected_duration or abs(seconds - expected_duration) > max(5, expected_duration * 0.02):
            raise RuntimeError("Zarz Tidal audio validation found a duration mismatch for the requested recording")
    except Exception as error:
        path.unlink(missing_ok=True)
        if isinstance(error, httpx.HTTPError):
            raise transport_failure("Zarz Tidal audio transfer", error) from None
        if isinstance(error, subprocess.TimeoutExpired):
            raise RuntimeError("Zarz Tidal audio assembly timed out") from None
        raise
