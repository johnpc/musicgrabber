"""
MusicGrabber - Audio processing

Probing quality, converting to the target format (and refusing pointless
lossy-to-lossy trips), loudness normalisation and ReplayGain.
"""

import json
import math
import re
import subprocess
import threading
from pathlib import Path

from core.constants import (
    LOSSLESS_TO_FLAC_EXTENSIONS, TIMEOUT_FFMPEG_CONVERT, LOUDNORM_TARGET_I, LOUDNORM_TARGET_TP, LOUDNORM_TARGET_LRA,
    LOUDNORM_SKIP_DELTA_LU, TIMEOUT_LOUDNORM, REPLAYGAIN_REFERENCE_LUFS,
    REPLAYGAIN_MAX_ALBUM_TRACKS,
)
from core.settings import get_setting, get_setting_bool
from downloads.jobs import _update_job
from metadata.tags import apply_replaygain_tags, read_replaygain_tags
import sources


def probe_audio_quality(
    file_path: Path,
    source_info: tuple[str, int] | None = None,
    encoded_bitrate_kbps: int | None = None,
) -> tuple[str | None, int]:
    """Use ffprobe to extract audio quality info.

    Returns (human_readable_string, bitrate_kbps). For lossless formats like
    FLAC the bitrate is reported as 0 (lossless always passes quality gates).

    source_info is an optional (codec_label, bitrate_kbps) tuple describing
    the original format before conversion. When the final file is FLAC but
    the source was lossy, the display string honestly notes the conversion
    (e.g. "FLAC (from MP3 128kbps)") and the returned bitrate is the SOURCE
    bitrate so the quality gate can reject lipstick-on-a-pig transcodes.

    encoded_bitrate_kbps is the exact CBR rate we just told ffmpeg to encode
    at (e.g. from an "-b:a 256k" conversion), used only as a fallback when
    ffprobe can't read a bitrate back out of the file it just wrote. Ogg
    Opus is the main offender: it doesn't declare a nominal stream bitrate,
    so a lossless-sourced Opus file would otherwise report "OPUS (from
    FLAC)" with no number anywhere, and every quality-tier comparison that
    depends on a digit in this string sees an unknown, not an upgrade.
    """
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name,bit_rate,sample_rate,bits_per_raw_sample,bits_per_sample",
             "-of", "json", str(file_path)],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode != 0:
            return None, 0
        info = json.loads(result.stdout)
        stream = info.get("streams", [{}])[0]
        codec = (stream.get("codec_name") or "").upper()
        sample_rate = int(stream.get("sample_rate") or 0)
        bit_rate = int(stream.get("bit_rate") or 0)
        bit_depth = int(stream.get("bits_per_raw_sample") or stream.get("bits_per_sample") or 0)
        bitrate_kbps = bit_rate // 1000

        sample_khz = f"{sample_rate / 1000:.1f}kHz".replace(".0kHz", "kHz") if sample_rate else ""

        if codec == "FLAC" or (file_path.suffix.lower() in (".aif", ".aiff") and codec.startswith("PCM_")):
            label_codec = "AIFF" if file_path.suffix.lower() in (".aif", ".aiff") else "FLAC"
            # Check if this FLAC was converted from a lossy source
            if source_info:
                src_codec, src_bitrate = source_info
                if src_codec and src_codec.upper() not in _LOSSLESS_CODECS:
                    src_kbps = f" {src_bitrate}kbps" if src_bitrate else ""
                    label = f"{label_codec} (from {src_codec}{src_kbps})"
                    return label, src_bitrate  # Source bitrate for quality gate

            # Genuinely lossless
            parts = [label_codec, sample_khz]
            if bit_depth:
                parts.append(f"{bit_depth}bit")
            return " ".join(p for p in parts if p), 0  # Lossless  -  always passes
        else:
            bitrate_kbps = bitrate_kbps or (encoded_bitrate_kbps or 0)
            kbps = f"{bitrate_kbps}kbps" if bitrate_kbps else ""
            label = " ".join(p for p in [codec, kbps] if p) or None
            if source_info:
                src_codec, src_bitrate = source_info
                if src_codec and src_codec.upper() != codec:
                    src_kbps = f" {src_bitrate}kbps" if src_bitrate else ""
                    label = f"{label} (from {src_codec}{src_kbps})"
                    if src_codec.upper() not in _LOSSLESS_CODECS:
                        return label, src_bitrate
            return label, bitrate_kbps
    except Exception:
        return None, 0


# Format codec map for validation and lossless formats. MP3/Opus use _get_lossy_codec_args
# so their quality is read from settings at runtime rather than baked in here.
_FORMAT_CODEC_MAP = {
    "flac": ("flac", [], ".flac"),
    "aiff": ("pcm_s24be", [], ".aiff"),
    "mp3": ("libmp3lame", ["-q:a", "2"], ".mp3"),   # default; overridden by _get_lossy_codec_args
    "opus": ("libopus", ["-b:a", "256k"], ".opus"),  # default; overridden by _get_lossy_codec_args
    "alac": ("alac", [], ".m4a"),
}


def _get_lossy_codec_args(fmt: str, user_id: str | None = None) -> tuple[str, list, str]:
    """Return (ffmpeg_codec, extra_args, file_extension) for the given audio format.

    For MP3 and Opus, reads the quality/bitrate setting so the user's preference is
    respected at every conversion site. Falls back to _FORMAT_CODEC_MAP for lossless.
    """
    if fmt == "mp3":
        q = get_setting("mp3_bitrate", "v2", user_id=user_id)
        if q.startswith("v"):
            extra = ["-q:a", q[1]]   # "v2" -> ["-q:a", "2"] (VBR)
        else:
            extra = ["-b:a", q]       # "320k" -> ["-b:a", "320k"] (CBR)
        return "libmp3lame", extra, ".mp3"
    if fmt == "opus":
        q = get_setting("opus_bitrate", "256k", user_id=user_id)
        if q == "320k":
            q = "256k"
        return "libopus", ["-b:a", q], ".opus"
    if fmt == "alac":
        # Sneaky little dual-purpose: "alac" plus a kbps means lossy AAC in an .m4a
        # wrapper (the user asked for ALAC-style ergonomics, ALAC's lossless nature
        # be damned). "lossless" gets you proper Apple Lossless.
        q = get_setting("alac_bitrate", "lossless", user_id=user_id)
        if q == "lossless":
            return "alac", [], ".m4a"
        return "aac", ["-b:a", q], ".m4a"
    return _FORMAT_CODEC_MAP[fmt]


def _cbr_target_kbps(fmt: str, user_id: str | None = None) -> int | None:
    """The exact kbps we just told ffmpeg to encode at, for a fixed-rate format.

    None for VBR (MP3 Vn presets) or a lossless target, where there's no single
    number to offer as a fallback when ffprobe can't read one back out of the
    file (see probe_audio_quality's encoded_bitrate_kbps).
    """
    _codec, extra_args, _ext = _get_lossy_codec_args(fmt, user_id=user_id)
    if len(extra_args) == 2 and extra_args[0] == "-b:a":
        try:
            return int(extra_args[1].rstrip("kK"))
        except ValueError:
            return None
    return None


# Codecs ffprobe reports for genuinely lossless audio. Shared with
# probe_audio_quality's own "was this really a lossless source" check below,
# so the two never quietly disagree about what "lossless" means.
_LOSSLESS_CODECS = {"FLAC", "ALAC", "WAV", "AIFF", "PCM_S16LE", "PCM_S24LE", "PCM_S32LE",
                    "PCM_S16BE", "PCM_S24BE", "PCM_S32BE"}


def _target_format_is_lossy(fmt: str, user_id: str | None = None) -> bool:
    """Whether the configured convert-to format is itself a lossy encode."""
    if fmt in ("mp3", "opus"):
        return True
    if fmt == "alac":
        return get_setting("alac_bitrate", "lossless", user_id=user_id) != "lossless"
    return False  # FLAC, AIFF, or true ALAC


def _skip_lossy_to_lossy(source_codec: str | None, target_fmt: str, user_id: str | None = None) -> bool:
    """True when "Convert lossless sources only" should leave this file alone.

    Only ever declines a conversion that would otherwise happen: a source
    that's already lossy, about to be re-encoded into a different lossy
    format, with the setting on. A lossless target (FLAC, real ALAC) is
    untouched by this - upconverting a lossy source into a lossless
    container was never what GitLab #92 asked for, only the pointless
    lossy-to-lossy hop was.
    """
    if not get_setting_bool("convert_lossless_only", False, user_id=user_id):
        return False
    if not _target_format_is_lossy(target_fmt, user_id=user_id):
        return False
    return bool(source_codec) and source_codec.upper() not in _LOSSLESS_CODECS


def _probe_codec_label(path: Path) -> str | None:
    """The codec name probe_audio_quality would report for this file, alone."""
    quality, _bitrate = probe_audio_quality(path)
    return quality.split()[0] if quality else None


def _m4a_codec(path: Path) -> str | None:
    """The audio codec inside an .m4a, lower case ("aac", "alac"), or None if unreadable.

    The extension says nothing: AAC and Apple Lossless both wear .m4a.
    """
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return (result.stdout.strip().splitlines() or [""])[0].strip().lower() or None


def _already_in_target_format(audio_file: Path, codec: str, target_ext: str) -> bool:
    """Whether this file is already what the conversion would produce.

    Extension decides, except for .m4a: a target of real ALAC must not wave an
    AAC through just because both are called .m4a, and an AAC target must not
    re-encode a perfectly good ALAC file only to land back where it started.
    """
    if audio_file.suffix.lower() != target_ext:
        return False
    if target_ext != ".m4a":
        return True
    have = _m4a_codec(audio_file)
    # Unreadable is the integrity check's problem, not a reason to re-encode.
    return have is None or have == codec


def _enforce_target_format(audio_file: Path, convert_audio: bool, user_id: str | None = None,
                           mb_title: str | None = None) -> Path:
    """If the downloaded file isn't in the target format, convert it.

    yt-dlp usually handles conversion via --audio-format, but if post-processing
    fails and we recover the raw file (e.g. Opus when user wants MP3), this catches it.
    Returns the path to the final file (may be different from audio_file).

    WAV, AIFF, APE and WavPack become FLAC first unless AIFF is the selected
    conversion target. With conversion off they stop at FLAC; otherwise the
    conversion below takes them on to the user's format. A file
    that will not convert sinks the track rather than landing in the library as
    something nothing else reads.

    Runs on a file in staging: ffmpeg writes to a scratch name beside it, the
    result has to pass the integrity check, and only then does it replace the
    original. Every way that can go wrong (ffmpeg failing, timing out, producing
    something undecodable) deletes the scratch file and keeps the original.
    *mb_title* goes to that check, so a track MusicBrainz lists as partly
    silent is not refused its conversion for the silence it was let in with.
    """
    target_fmt = get_setting("audio_format", "opus", user_id=user_id) if convert_audio else None
    if audio_file.suffix.lower() in LOSSLESS_TO_FLAC_EXTENSIONS and target_fmt != "aiff":
        flac = _convert(audio_file, "flac", [], ".flac", mb_title)
        if flac is None:
            raise Exception(f"{audio_file.name} would not convert to FLAC for the selected mode")
        audio_file = flac

    if not convert_audio:
        return audio_file

    if target_fmt not in _FORMAT_CODEC_MAP:
        target_fmt = "opus"

    codec, extra_args, target_ext = _get_lossy_codec_args(target_fmt, user_id=user_id)
    if _already_in_target_format(audio_file, codec, target_ext):
        return audio_file  # Already the right format

    if _skip_lossy_to_lossy(_probe_codec_label(audio_file), target_fmt, user_id=user_id):
        return audio_file  # Lossy source, lossy target: declined per "Convert lossless sources only"

    converted = _convert(audio_file, codec, extra_args, target_ext, mb_title)
    if converted:
        return converted
    # An AIFF target skipped the usual FLAC intermediate. If that conversion
    # failed, an incoming WAV/APE/WavPack still needs a supported library format.
    if audio_file.suffix.lower() in LOSSLESS_TO_FLAC_EXTENSIONS and audio_file.suffix.lower() not in (".aif", ".aiff"):
        flac = _convert(audio_file, "flac", [], ".flac", mb_title)
        if flac is None:
            raise Exception(f"{audio_file.name} would not convert to AIFF or FLAC")
        return flac
    return audio_file  # A failed encode must not lose a usable source file.


def _aiff_pcm_codec(audio_file: Path) -> str:
    """Preserve known integer precision; decoded lossy audio defaults to 24-bit PCM."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=bits_per_raw_sample,bits_per_sample", "-of", "json", str(audio_file)],
        capture_output=True, text=True, timeout=10,
    )
    result.check_returncode()
    stream = (json.loads(result.stdout).get("streams") or [{}])[0]
    depth = int(stream.get("bits_per_raw_sample") or stream.get("bits_per_sample") or 24)
    depth = 16 if depth <= 16 else 24 if depth <= 24 else 32
    return f"pcm_s{depth}be"


def _convert(audio_file: Path, codec: str, extra_args: list, target_ext: str,
             mb_title: str | None = None) -> Path | None:
    """ffmpeg audio_file into target_ext, replacing it once the result passes the
    integrity check. The new path, or None (original untouched) if it failed."""
    # An .m4a becoming an .m4a (AAC to ALAC or back) cannot write over itself.
    converted_path = audio_file.with_suffix(target_ext)
    scratch_path = audio_file.with_name(f"{audio_file.stem}.converting{target_ext}")
    try:
        if target_ext == ".aiff":
            codec = _aiff_pcm_codec(audio_file)
        convert_cmd = [
            "ffmpeg", "-y", "-v", "error", "-i", str(audio_file),
            *(["-map", "0:a:0", "-vn"] if target_ext == ".aiff" else []),
            "-c:a", codec, *extra_args, str(scratch_path),
        ]
        result = subprocess.run(convert_cmd, capture_output=True, text=True, timeout=TIMEOUT_FFMPEG_CONVERT)
        if result.returncode != 0 or not scratch_path.exists():
            print(f"Post-download format conversion failed: {(result.stderr or '').strip()}")
        else:
            # Imported here because checks imports this module for probe_audio_quality.
            from downloads.checks import _validate_audio_integrity
            valid, reason, _secs = _validate_audio_integrity(scratch_path, mb_title=mb_title)
            if valid:
                scratch_path.replace(converted_path)
                if converted_path != audio_file:
                    audio_file.unlink(missing_ok=True)
                print(f"Post-download format fix: {audio_file.suffix} -> {target_ext}")
                return converted_path
            print(f"Post-download format conversion produced a bad file ({reason}); keeping the original")
    except subprocess.TimeoutExpired:
        print(f"Post-download format conversion timed out ({audio_file.name})")
    except Exception as e:
        print(f"Post-download format conversion error: {e}")

    scratch_path.unlink(missing_ok=True)
    return None


def _carry_over_artwork(src: Path, dest: Path) -> None:
    """Best-effort copy of embedded cover art from src to dest (same container).

    The loudnorm re-encode maps audio only (FLAC's muxer gets sniffy about
    attached pictures), so any art yt-dlp embedded is ferried across with mutagen
    instead. Failure here is cosmetic; proper album art usually lands later via
    apply_metadata_to_file anyway.
    """
    try:
        suffix = src.suffix.lower()
        if suffix == ".flac":
            from mutagen.flac import FLAC
            pics = FLAC(str(src)).pictures
            if pics:
                out = FLAC(str(dest))
                out.clear_pictures()
                for pic in pics:
                    out.add_picture(pic)
                out.save()
        elif suffix == ".mp3":
            from mutagen.id3 import ID3
            from mutagen.mp3 import MP3
            apics = ID3(str(src)).getall("APIC")
            if apics:
                mp3 = MP3(str(dest))
                if mp3.tags is None:
                    mp3.add_tags()
                mp3.tags.delall("APIC")
                for frame in apics:
                    mp3.tags.add(frame)
                mp3.save()
        elif suffix in (".aif", ".aiff"):
            from mutagen.aiff import AIFF
            tags = AIFF(str(src)).tags
            apics = tags.getall("APIC") if tags is not None else []
            if apics:
                out = AIFF(str(dest))
                if out.tags is None:
                    out.add_tags()
                out.tags.delall("APIC")
                for frame in apics:
                    out.tags.add(frame)
                out.save()
        elif suffix == ".m4a":
            from mutagen.mp4 import MP4
            covr = (MP4(str(src)).tags or {}).get("covr")
            if covr:
                out = MP4(str(dest))
                if out.tags is None:
                    out.add_tags()
                out["covr"] = covr
                out.save()
        elif suffix in (".opus", ".ogg"):
            from mutagen import File as MutagenFile
            src_tags = MutagenFile(str(src))
            pic = (src_tags.tags or {}).get("metadata_block_picture") if src_tags else None
            if pic:
                out = MutagenFile(str(dest))
                if out is not None:
                    if out.tags is None:
                        out.add_tags()
                    out.tags["metadata_block_picture"] = pic
                    out.save()
    except Exception as e:
        print(f"Artwork carry-over failed for {dest.name}: {e}")


def _measure_loudness(audio_file: Path) -> dict | None:
    """Pass one of two-pass loudnorm: measure the file's loudness stats.

    loudnorm prints a JSON blob to stderr at the end of the run; fish it out.
    Returns None when ffmpeg fails or the JSON never shows up.
    """
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(audio_file),
        "-map", "a:0",
        "-af", f"loudnorm=I={LOUDNORM_TARGET_I}:TP={LOUDNORM_TARGET_TP}:LRA={LOUDNORM_TARGET_LRA}:print_format=json",
        "-f", "null", "-",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_LOUDNORM)
    # The JSON sits among other ffmpeg chatter, not at the end; take the last
    # brace-block that actually looks like loudnorm's report.
    matches = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", result.stderr or "")
    if result.returncode != 0 or not matches:
        return None
    try:
        return json.loads(matches[-1])
    except ValueError:
        return None


def _m4a_loudnorm_args(audio_file: Path) -> tuple[str, list] | None:
    """ffmpeg codec arguments that re-encode an .m4a as what it already is.

    ALAC stays ALAC. AAC stays AAC at about its own bitrate (256k when the file
    will not say). None for anything else, which is left alone.
    """
    codec = _m4a_codec(audio_file)
    if codec == "alac":
        return "alac", []
    if codec != "aac":
        return None
    kbps = 256
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=bit_rate", "-of", "csv=p=0", str(audio_file)],
            capture_output=True, text=True, timeout=10,
        )
        if probe.returncode == 0 and probe.stdout.strip().isdigit():
            kbps = max(64, int(probe.stdout.strip()) // 1000)
    except Exception:
        pass
    return "aac", ["-b:a", f"{kbps}k"]


def _normalise_loudness(audio_file: Path, source: str, user_id: str | None = None, job_id: str | None = None) -> None:
    """Bake EBU R128 loudness normalisation into a lossy-web download (opt-in).

    YouTube uploads famously range from whisper to jet engine, so when the
    normalise_lossy_audio setting is on we run ffmpeg's two-pass loudnorm (linear
    mode: pure gain, no pumping) against the targets in constants.py. Only fires
    for sources whose volume is a lottery (each says so itself, normalise_loudness);
    lossless masters and proper rips are never rewritten.
    Any failure leaves the original file untouched, unnormalised beats unplayable.
    """
    if not get_setting_bool("normalise_lossy_audio", False, user_id=user_id):
        return
    registered = sources.get(source)
    if not (registered and registered.normalise_loudness):
        return
    if job_id:
        _update_job(job_id, progress_stage="Normalising loudness")

    suffix = audio_file.suffix.lower()
    if suffix == ".flac":
        codec, extra_args = "flac", []
    elif suffix in (".aif", ".aiff"):
        codec, extra_args = "pcm_s24be", []
    elif suffix in (".mp3", ".opus"):
        codec, extra_args, _ext = _get_lossy_codec_args(suffix.lstrip("."), user_id=user_id)
    elif suffix == ".m4a":
        # Keep whatever is inside: an AAC download re-encoded as ALAC would swell
        # to many times its size for no gain in quality whatsoever.
        m4a_args = _m4a_loudnorm_args(audio_file)
        if not m4a_args:
            print(f"Loudness normalisation skipped for {audio_file.name}: unrecognised .m4a codec")
            return
        codec, extra_args = m4a_args
    else:
        print(f"Loudness normalisation skipped for {audio_file.name}: unsupported container {suffix}")
        return

    tmp_path = audio_file.parent / f"{audio_file.stem}.loudnorm{suffix}"
    try:
        if suffix in (".aif", ".aiff"):
            codec = _aiff_pcm_codec(audio_file)
        stats = _measure_loudness(audio_file)
        if not stats:
            print(f"Loudness measurement failed for {audio_file.name}; leaving as-is")
            return
        input_i = float(stats.get("input_i", "0"))
        input_tp = float(stats.get("input_tp", "0"))
        if input_i < -60:
            # Digital silence or as near as makes no difference; nothing to normalise
            return
        if abs(input_i - LOUDNORM_TARGET_I) <= LOUDNORM_SKIP_DELTA_LU and input_tp <= LOUDNORM_TARGET_TP:
            print(f"Loudness already at {input_i:.1f} LUFS for {audio_file.name}; skipping re-encode")
            return

        # Keep the original sample rate; loudnorm quietly upsamples to 192 kHz otherwise,
        # and nobody needs a 192 kHz remaster of a YouTube rip.
        sample_rate = None
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=sample_rate", "-of", "csv=p=0", str(audio_file)],
            capture_output=True, text=True, timeout=15,
        )
        if probe.returncode == 0 and probe.stdout.strip().isdigit():
            sample_rate = probe.stdout.strip()

        af = (
            f"loudnorm=I={LOUDNORM_TARGET_I}:TP={LOUDNORM_TARGET_TP}:LRA={LOUDNORM_TARGET_LRA}"
            f":measured_I={stats['input_i']}:measured_TP={stats['input_tp']}"
            f":measured_LRA={stats['input_lra']}:measured_thresh={stats['input_thresh']}"
            f":offset={stats.get('target_offset', '0.0')}:linear=true"
        )
        cmd = [
            "ffmpeg", "-y", "-v", "error", "-i", str(audio_file),
            "-map", "0:a:0", "-map_metadata", "0",
            "-af", af,
            *(["-ar", sample_rate] if sample_rate else []),
            "-c:a", codec, *extra_args,
            str(tmp_path),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_LOUDNORM)
        if result.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
            tmp_path.unlink(missing_ok=True)
            print(f"Loudness normalisation failed for {audio_file.name}: {(result.stderr or '').strip()[:300]}")
            return
        _carry_over_artwork(audio_file, tmp_path)
        tmp_path.replace(audio_file)
        print(f"Normalised {audio_file.name}: {input_i:.1f} -> {LOUDNORM_TARGET_I:.1f} LUFS")
    except subprocess.TimeoutExpired:
        tmp_path.unlink(missing_ok=True)
        print(f"Loudness normalisation timed out for {audio_file.name}; leaving as-is")
    except Exception as e:
        tmp_path.unlink(missing_ok=True)
        print(f"Loudness normalisation error for {audio_file.name}: {e}")


# ReplayGain writes tags into the container, so anything without a tag format
# worth the name is simply skipped rather than failed.
_REPLAYGAIN_EXTS = {".flac", ".aif", ".aiff", ".mp3", ".m4a", ".mp4", ".ogg", ".oga", ".opus"}

# One album folder at a time. Album tracks download in parallel, so without this
# the last two to finish would both decide they were the one to turn the lights
# off and measure the album twice.
_replaygain_album_lock = threading.Lock()


def _probe_duration_secs(audio_file: Path) -> float | None:
    """Track length in seconds, via mutagen's header read. None if unreadable.

    Deliberately not ffprobe: the album ReplayGain pass asks this of every track
    on the record, and spawning a subprocess per track to read a number that is
    sat right there in the header would be showing off.
    """
    try:
        import mutagen
        audio = mutagen.File(str(audio_file))
        length = float(getattr(getattr(audio, "info", None), "length", 0) or 0)
        return length if length > 0 else None
    except Exception:
        return None


def _measure_replaygain(audio_file: Path) -> tuple[float, float, float] | None:
    """Measure a file for ReplayGain. Returns (gain_db, peak_linear, lufs).

    Reuses the same EBU R128 measurement pass as loudness normalisation, because
    ReplayGain 2.0 is defined against R128 too; the only difference is that we
    write the answer down instead of acting on it.

    Gain is relative to REPLAYGAIN_REFERENCE_LUFS, peak is the linear true-peak
    value converted from dBTP. None if ffmpeg had nothing useful to say.
    """
    stats = _measure_loudness(audio_file)
    if not stats:
        return None
    try:
        lufs = float(stats.get("input_i", "0"))
        peak_dbtp = float(stats.get("input_tp", "0"))
    except (TypeError, ValueError):
        return None
    if lufs < -70:
        # Digital silence. Any "gain" we calculated would be a work of fiction.
        return None
    gain_db = REPLAYGAIN_REFERENCE_LUFS - lufs
    peak_linear = 10 ** (peak_dbtp / 20.0)
    return gain_db, peak_linear, lufs


def _apply_replaygain(audio_file: Path, user_id: str | None = None, job_id: str | None = None) -> None:
    """Write track-level ReplayGain tags on a finished download (opt-in).

    Tags only. The file's audio is left exactly as it arrived, which is rather
    the point: a player that understands ReplayGain turns it down on the way out,
    and one that does not carries on in blissful ignorance.
    """
    if not get_setting_bool("enable_replaygain", False, user_id=user_id):
        return
    if audio_file.suffix.lower() not in _REPLAYGAIN_EXTS:
        return

    replace = get_setting_bool("replaygain_replace_existing", False, user_id=user_id)
    if not replace and read_replaygain_tags(audio_file).get("replaygain_track_gain"):
        return

    if job_id:
        _update_job(job_id, progress_stage="Calculating ReplayGain")
    try:
        measured = _measure_replaygain(audio_file)
        if not measured:
            print(f"ReplayGain measurement failed for {audio_file.name}; leaving untagged")
            return
        gain_db, peak, lufs = measured
        if apply_replaygain_tags(
            audio_file,
            track_gain_db=gain_db,
            track_peak=peak,
            reference_lufs=REPLAYGAIN_REFERENCE_LUFS,
            replace_existing=replace,
        ):
            print(f"ReplayGain {audio_file.name}: {lufs:.1f} LUFS -> {gain_db:+.2f} dB track gain")
    except subprocess.TimeoutExpired:
        print(f"ReplayGain measurement timed out for {audio_file.name}; leaving untagged")
    except Exception as e:
        print(f"ReplayGain error for {audio_file.name}: {e}")


def _apply_album_replaygain(override_dir: str | None, user_id: str | None = None) -> None:
    """Add album-level ReplayGain tags once an album folder looks complete.

    Album gain is the gain that would bring the *album as a whole* to the
    reference level, so quiet interludes stay quiet relative to the loud bits
    instead of every track being levelled flat. We approximate the album's
    integrated loudness with a duration-weighted energy mean of its tracks,
    which is what you get from concatenating them without the bother of
    actually doing so. Album peak is simply the loudest peak on the record.

    Runs after each album track finishes and bails out as soon as it finds a
    file with no track gain yet, so only the last track home does the sums.
    Re-running as later tracks arrive keeps the numbers honest rather than
    stale.

    A permanently failed track therefore leaves the album with track gains but
    no album gain, which is the correct answer: album gain computed over a
    record with a hole in it would simply be wrong.
    """
    if not override_dir:
        return
    if not get_setting_bool("enable_replaygain", False, user_id=user_id):
        return

    album_dir = Path(override_dir)
    if not album_dir.is_dir():
        return

    with _replaygain_album_lock:
        try:
            tracks = sorted(
                p for p in album_dir.iterdir()
                if p.is_file() and p.suffix.lower() in _REPLAYGAIN_EXTS
            )
            if len(tracks) < 2 or len(tracks) > REPLAYGAIN_MAX_ALBUM_TRACKS:
                # One track is not an album, and sixty is not a normal one either.
                return

            energies: list[tuple[float, float]] = []  # (linear energy, duration)
            peak = 0.0
            for track in tracks:
                tags = read_replaygain_tags(track)
                gain_raw = tags.get("replaygain_track_gain")
                peak_raw = tags.get("replaygain_track_peak")
                if not gain_raw:
                    # A track we have not measured yet; the album is not done.
                    return
                try:
                    track_gain = float(str(gain_raw).split()[0])
                    peak = max(peak, float(peak_raw)) if peak_raw else peak
                except (TypeError, ValueError):
                    return
                lufs = REPLAYGAIN_REFERENCE_LUFS - track_gain
                duration = _probe_duration_secs(track) or 0.0
                if duration <= 0:
                    duration = 1.0  # Unknown length: count it as one unit, not zero.
                energies.append((10 ** (lufs / 10.0), duration))

            total_duration = sum(d for _, d in energies)
            if not energies or total_duration <= 0:
                return
            mean_energy = sum(e * d for e, d in energies) / total_duration
            if mean_energy <= 0:
                return
            album_lufs = 10 * math.log10(mean_energy)
            album_gain = REPLAYGAIN_REFERENCE_LUFS - album_lufs

            for track in tracks:
                apply_replaygain_tags(
                    track,
                    album_gain_db=album_gain,
                    album_peak=peak or None,
                    replace_existing=True,  # Album values change as tracks arrive
                )
            print(
                f"ReplayGain album {album_dir.name}: {len(tracks)} tracks, "
                f"{album_lufs:.1f} LUFS -> {album_gain:+.2f} dB album gain"
            )
        except Exception as e:
            print(f"ReplayGain album pass failed for {album_dir}: {e}")
