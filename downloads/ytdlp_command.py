"""
MusicGrabber - yt-dlp downloads

Building the yt-dlp download command, reading what it says when it falls over,
and recovering from the failures that leave a perfectly good file behind.
Shared by the single-track and playlist workers.
"""

import subprocess
from pathlib import Path

from core.constants import TIMEOUT_FFMPEG_CONVERT
from core.settings import get_setting
from core.utils import set_file_permissions
from downloads.audio import _skip_lossy_to_lossy
from downloads.checks import _find_downloaded_audio_or_raise, _validate_audio_integrity
from downloads.staging import _cleanup_temp_files
from search.source_urls import is_valid_source_url
import sources
from toolkit.ytdlp import _ytdlp_base_args, _is_ytdlp_403, run_ytdlp_with_retries


def _extract_source_format_from_info(info: dict) -> tuple[str, int]:
    """Extract the source audio codec and bitrate from yt-dlp info JSON.

    Returns (codec_label, bitrate_kbps). The top-level 'acodec' and 'abr'
    fields describe what yt-dlp actually selected to download, before any
    post-processing conversion.
    """
    acodec = (info.get("acodec") or "").strip().lower()
    abr = info.get("abr")  # Already in kbps (float or None)

    codec_map = {
        "mp3": "MP3", "aac": "AAC", "opus": "OPUS", "vorbis": "VORBIS",
        "flac": "FLAC", "alac": "ALAC", "pcm_s16le": "WAV", "pcm_s24le": "WAV",
        "mp4a.40.2": "AAC", "mp4a.40.5": "AAC",
    }

    codec_label = codec_map.get(acodec, acodec.upper() if acodec else "")
    bitrate_kbps = int(abr) if abr else 0

    return codec_label, bitrate_kbps


def youtube_cookies_apply(source_url: str | None) -> bool:
    """Whether YouTube cookies belong on a job with this source_url.

    Cookies are for YouTube and nowhere else. The original gate said precisely
    that, as "not is_soundcloud". v2.0.0 rewrote it to "not is_url_source",
    which was harmless at the time because YouTube jobs carried no source_url;
    v2.3.0 then started synthesising one for every YouTube job "for tracking"
    and sprang the trap. From that day every YouTube download ran with no
    cookies and no player-client override: no Premium formats for the people
    paying for them, and no defence against "sign in to confirm you're not a
    bot" for anybody. Reported by dynAdZ as GitLab issue #90, six months later.

    Lives on its own so the rule is stated once and can be tested directly,
    rather than retyped in a test that would happily agree with a broken copy.
    """
    if not source_url:
        return True
    return bool(is_valid_source_url("youtube", source_url))


def _build_ytdlp_download_cmd(
    video_id: str,
    output_template: str,
    convert_audio: bool,
    source_url: str = None,
    use_cookies: bool = True,
    user_id: str | None = None,
    source_codec: str | None = None,
) -> list[str]:
    """Build yt-dlp args for audio extraction, metadata, and thumbnail embedding.

    source_url overrides the default YouTube URL (used for SoundCloud etc.).
    use_cookies=False skips cookie/player-client args (not needed for SoundCloud).
    user_id picks up the per-user format choice, so yt-dlp converts straight to
    the right format rather than transcoding twice (lossy-to-lossy is a war crime).
    source_codec, when known from a prior --dump-json lookup's acodec field,
    lets "Convert lossless sources only" skip forcing a second lossy codec on
    a source that was never lossless to begin with; omit it and this call
    simply has nothing for that setting to act on.
    """
    if convert_audio:
        fmt = get_setting("audio_format", "opus", user_id=user_id)
        fmt = fmt if fmt in ("flac", "aiff", "opus", "mp3", "alac") else "opus"
        if _skip_lossy_to_lossy(source_codec, fmt, user_id=user_id):
            # Already lossy, and the user asked not to hop it into another
            # lossy codec. -x below still extracts the audio track; simply
            # not forcing --audio-format leaves it exactly as delivered.
            fmt = None
            format_args = []
        # ALAC with a non-lossless bitrate means "lossy AAC in an .m4a container".
        # yt-dlp has no first-class option for that, so we ask it for "m4a" and
        # let the AAC encoder do its thing at the chosen kbps.
        elif fmt == "alac" and get_setting("alac_bitrate", "lossless", user_id=user_id) != "lossless":
            format_args = ["--audio-format", "m4a"]
        elif fmt == "aiff":
            # yt-dlp has no AIFF target. Extract the source audio, then let the
            # shared conversion stage choose PCM precision and write the AIFF.
            format_args = []
        else:
            format_args = ["--audio-format", fmt]
    else:
        fmt = None
        format_args = []  # Keep original format from source
    # yt-dlp's FFmpegExtractAudioPP runs float_or_none() on this, then treats
    # values >10 as kbps and 0-10 as a VBR quality digit. So a trailing "k" is
    # poison; strip it. "v2" -> "2" (VBR), "320k" -> "320" (CBR kbps).
    if fmt == "mp3":
        q = get_setting("mp3_bitrate", "v2", user_id=user_id)
        audio_quality = q[1] if q.startswith("v") else q.rstrip("kK")
    elif fmt == "opus":
        q = get_setting("opus_bitrate", "256k", user_id=user_id)
        if q == "320k":
            q = "256k"
        audio_quality = q.rstrip("kK")
    elif fmt == "alac":
        q = get_setting("alac_bitrate", "lossless", user_id=user_id)
        # "lossless" -> best (true ALAC); kbps -> CBR for the AAC fallback.
        audio_quality = "0" if q == "lossless" else q.rstrip("kK")
    else:
        audio_quality = "0"  # best for FLAC
    base_args = _ytdlp_base_args(user_id) if use_cookies else []
    url = source_url or f"https://www.youtube.com/watch?v={video_id}"
    command = [
        "yt-dlp",
        *base_args,
        # Prefer standard WebM/Opus or M4A/AAC audio-only streams. Avoids Premium-only
        # manifest entries that YouTube serves to logged-in users, which look great in
        # the format list but 403 on actual download because the session isn't Premium.
        "-f", "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio/best",
        "-x",
        *format_args,
        "--audio-quality", audio_quality,
        "--embed-metadata",
        "--embed-thumbnail",
        "--convert-thumbnails", "jpg",
        "--ppa", "ffmpeg:-c:v mjpeg -vf crop=\"'if(gt(ih,iw),iw,ih)':'if(gt(iw,ih),ih,iw)'\"",
        "--add-metadata",
        "--parse-metadata", "%(artist,channel,uploader)s:%(meta_artist)s",
        "--parse-metadata", "%(track,title)s:%(meta_title)s",
        "-o", output_template,
        "--no-warnings",
        url,
    ]
    owner = sources.owner_of(source_url) if source_url else None
    if owner is not None and owner.ytdlp_command is not None:
        return owner.ytdlp_command(command, user_id=user_id)
    return command


def _remux_album_webm_for_tagging(audio_file: Path, override_dir: str | None) -> Path:
    """Remux album-routed WebM audio into a taggable container without re-encoding."""
    if not override_dir or audio_file.suffix.lower() != ".webm":
        return audio_file
    try:
        probe = subprocess.run(
            [
                "ffprobe",
                "-v", "quiet",
                "-select_streams", "a:0",
                "-show_entries", "stream=codec_name",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(audio_file),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        codec = (probe.stdout or "").strip().splitlines()[0].strip().lower() if probe.returncode == 0 else ""
        if codec == "opus":
            remuxed = audio_file.with_suffix(".opus")
        elif codec == "vorbis":
            remuxed = audio_file.with_suffix(".ogg")
        else:
            return audio_file

        remuxed.unlink(missing_ok=True)
        remux_result = subprocess.run(
            [
                "ffmpeg", "-y",
                "-i", str(audio_file),
                "-vn",
                "-c", "copy",
                str(remuxed),
            ],
            capture_output=True,
            text=True,
            timeout=TIMEOUT_FFMPEG_CONVERT,
        )
        if remux_result.returncode != 0 or not remuxed.exists() or remuxed.stat().st_size == 0:
            remuxed.unlink(missing_ok=True)
            return audio_file

        # Verify the remuxed file has a readable audio stream before we bin the original
        verify = subprocess.run(
            ["ffprobe", "-v", "quiet", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name",
             "-of", "default=noprint_wrappers=1:nokey=1", str(remuxed)],
            capture_output=True, text=True, timeout=10,
        )
        if verify.returncode != 0 or not (verify.stdout or "").strip():
            remuxed.unlink(missing_ok=True)
            return audio_file

        audio_file.unlink(missing_ok=True)
        set_file_permissions(remuxed)
        print(f"Album mode: remuxed WebM to {remuxed.suffix} for metadata/artwork support")
        return remuxed
    except Exception as e:
        print(f"Album mode WebM remux skipped: {e}")
        return audio_file


def _is_permission_error(stderr: str) -> bool:
    """Check if yt-dlp failed due to a permission denied error on rename."""
    return "Permission denied" in stderr and ".temp." in stderr


def _is_postprocess_conversion_failure(stderr: str) -> bool:
    """Return True when yt-dlp failed in postprocessing conversion."""
    s = (stderr or "").lower()
    return "postprocessing" in s and "conversion failed" in s


def _is_thumbnail_postprocess_failure(stderr: str) -> bool:
    """Return True when yt-dlp choked on the thumbnail rather than the audio.

    YouTube's thumbnail CDN is flaky, so the embed/convert step occasionally
    dies with a bare "[Errno 2] No such file or directory: '...webp'" even
    though the audio (and its metadata) downloaded perfectly. That error is
    fatal to yt-dlp but it shouldn't be fatal to us: losing a track over a
    missing bit of cover art would be daft. Treat it as recoverable so the
    existing salvage path keeps the audio.
    """
    s = (stderr or "").lower()
    if "thumbnail" in s:
        return True
    if "no such file or directory" in s and (".webp" in s or ".jpg" in s or ".png" in s):
        return True
    return False


def _strip_thumbnail_args(cmd: list[str]) -> list[str]:
    """Return the yt-dlp command with every trace of cover-art handling removed.

    That includes the `--ppa` crop, which exists solely to square off the
    embedded thumbnail and has nothing useful to contribute once there isn't
    one. It is the only `--ppa` we pass, so dropping it wholesale is safe.
    """
    stripped: list[str] = []
    skip_next = False
    for arg in cmd:
        if skip_next:
            skip_next = False
            continue
        if arg == "--embed-thumbnail":
            continue
        if arg in ("--convert-thumbnails", "--ppa"):
            skip_next = True  # these take a value; drop that too
            continue
        stripped.append(arg)
    return stripped


def _retry_ytdlp_without_thumbnail(
    download_cmd: list[str], timeout: int, has_cookies: bool, stderr: str
):
    """Retry a failed download with cover art switched off, if that is what broke it.

    `--convert-thumbnails` is a `before_dl` postprocessor, so yt-dlp runs it
    *before* fetching a single byte of audio. A missing thumbnail there raises a
    bare `FileNotFoundError`, which yt-dlp's own handler does not catch (it only
    catches PostProcessingError), so the download is abandoned with no audio file
    at all and the usual salvage path has nothing to rescue. Losing a track
    because a CDN fumbled a piece of cover art that we replace with proper album
    art moments later is a spectacularly bad trade, so have one more go without it.

    Returns (result, timed_out), or (None, False) when this was not a thumbnail
    failure and the caller should keep its original error.
    """
    if not _is_thumbnail_postprocess_failure(stderr):
        return None, False
    print("Download failed on cover art; retrying once without thumbnail embedding")
    return _run_ytdlp_with_retries(
        _strip_thumbnail_args(download_cmd), timeout, has_cookies
    )


def _recover_from_ytdlp_postprocess_failure(artist_dir: Path, sanitized_title: str, stderr: str,
                                             mb_title: str | None = None) -> Path | None:
    """Recover when yt-dlp reports conversion failure but a usable output exists.

    In some environments yt-dlp/ffmpeg can report a postprocess failure while a
    valid final file is already present (often with a leftover zero-byte temp file).
    If the resolved output passes integrity checks, continue and clean temp files.
    """
    if not (_is_postprocess_conversion_failure(stderr) or _is_thumbnail_postprocess_failure(stderr)):
        return None

    try:
        audio_file = _find_downloaded_audio_or_raise(artist_dir, sanitized_title)
    except Exception:
        return None

    valid_audio, integrity_reason, _duration = _validate_audio_integrity(audio_file, mb_title=mb_title)
    if not valid_audio:
        print(
            "yt-dlp reported conversion failure and output exists, "
            f"but integrity check failed: {integrity_reason}"
        )
        return None

    cleaned = _cleanup_temp_files(artist_dir, sanitized_title)
    if cleaned:
        print(f"Recovered from yt-dlp postprocess failure; removed {cleaned} temp file(s)")
    else:
        print("Recovered from yt-dlp postprocess failure using existing valid output file")
    return audio_file


def _summarise_ytdlp_stderr(stderr: str) -> str:
    """Return a short, user-safe failure reason from yt-dlp stderr."""
    lower = (stderr or "").lower()
    if not lower.strip():
        return "provider returned an unknown error"
    if "sign in to confirm your age" in lower or "age-restricted" in lower:
        return "age-restricted content requires valid account cookies"
    if "private video" in lower or "private track" in lower:
        return "track is private"
    if "geo" in lower and ("restrict" in lower or "block" in lower):
        return "track is geo-restricted"
    if "drm" in lower or "preview-only" in lower or "preview only" in lower:
        return "track is DRM/preview-only on this provider"
    if "video unavailable" in lower or "track unavailable" in lower or "no longer available" in lower:
        return "track is unavailable or region-restricted"
    if "http error 404" in lower or " 404:" in lower:
        return "track not found (404)"
    if "http error 410" in lower or " 410:" in lower:
        return "track removed by uploader (410)"
    if "http error 429" in lower or "too many requests" in lower:
        return "rate-limited by provider"
    if _is_ytdlp_403(stderr):
        return "request blocked (403)"
    if "unable to extract" in lower or "failed to extract" in lower:
        return "provider metadata extraction failed (yt-dlp may need an update)"
    if "unable to download webpage" in lower or "timed out" in lower:
        return "provider/network timeout"
    if "requested format is not available" in lower:
        return "format manifest unavailable for this request"
    # Last-ditch: surface the first real ERROR line from yt-dlp so the user sees
    # something actionable instead of the opaque "provider rejected" fallback.
    for line in (stderr or "").splitlines():
        line = line.strip()
        if line.lower().startswith("error:"):
            snippet = line[6:].strip()
            if snippet:
                return snippet[:160]
    return "provider rejected the request"


def _format_info_lookup_error(source_label: str, stderr: str, has_cookies: bool) -> str:
    """Build a concise, provider-specific info lookup error message."""
    src = (source_label or "youtube").lower()
    reason = _summarise_ytdlp_stderr(stderr)
    if src == "youtube":
        if _is_ytdlp_403(stderr):
            if has_cookies:
                return "YouTube info lookup blocked (403). Cookies may be stale, re-export in Settings."
            return "YouTube info lookup blocked (403). Add fresh cookies in Settings or retry later."
        return f"YouTube info lookup failed: {reason}"
    registered = sources.get(src)
    return f"{registered.label if registered else 'Source'} info lookup failed: {reason}"


def _run_ytdlp_with_retries(
    download_cmd: list[str],
    timeout_secs: int,
    has_cookies: bool
) -> tuple[subprocess.CompletedProcess | None, bool]:
    """Compatibility wrapper around the shared yt-dlp retry policy."""
    return run_ytdlp_with_retries(
        download_cmd,
        timeout_secs,
        allow_cookie_fallback=has_cookies,
        operation=f"yt-dlp download for {download_cmd[-1]}",
    )
