"""Read-only audio inspection shared by upgrades and provenance auditing.

This module only opens files through Mutagen.  It never writes tags or calls
``save()``, which is an important (if rather unglamorous) part of the audit's
contract.
"""

import re
from pathlib import Path

import mutagen

from core.constants import LYRICS_MAX_LRC_BYTES


def _digits_to_int(value: str) -> int:
    """Largest number in a string, else 0. Largest (not first) so codec-name digits
    don't win: 'FLAC (from MP3 320kbps)' -> 320, not the 3 in 'MP3'."""
    numbers = [int(number) for number in re.findall(r"\d+", value or "")]
    return max(numbers) if numbers else 0


def _decode_tag_value(value):
    if value is None:
        return None
    if isinstance(value, list):
        if not value:
            return None
        value = value[0]
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "ignore")
    return str(value)


def _read_tag(tags, vorbis_key: str, mp4_key: str, id3: str | None = None):
    """Read one tag across Vorbis, ID3/TXXX, and MP4 freeform layouts."""
    for key in (vorbis_key, vorbis_key.lower(), mp4_key):
        try:
            value = tags.get(key)
        except Exception:
            value = None
        if value:
            return _decode_tag_value(value)

    try:
        if id3:
            frame = tags.get(id3)
            if frame is not None:
                return _decode_tag_value(getattr(frame, "text", None))
        frames = tags.getall(f"TXXX:{vorbis_key}")
        if frames:
            return _decode_tag_value(getattr(frames[0], "text", None))
    except Exception:
        pass
    return None


def _read_number(tags, vorbis_key: str, mp4_key: str, id3: str) -> int | None:
    """A track or disc number: "3", "3/12", or MP4's (3, 12). None if absent or silly."""
    try:
        value = tags.get(mp4_key)
        if value and isinstance(value[0], tuple):
            number = int(value[0][0])
            return number if 0 < number < 10000 else None
    except Exception:
        pass
    text = _read_tag(tags, vorbis_key, mp4_key, id3=id3)
    digits = (text or "").strip().split("/")[0].strip()
    if not digits.isdigit():
        return None
    number = int(digits)
    return number if 0 < number < 10000 else None


def _read_lyrics(tags) -> str | None:
    """Read unsynchronised ID3 lyrics, Vorbis LYRICS, or the MP4 lyric atom."""
    if tags is None:
        return None
    try:
        if hasattr(tags, "getall"):
            text = "\n".join(frame.text for frame in tags.getall("USLT") if frame.text)
        else:
            text = _read_tag(tags, "LYRICS", "\xa9lyr")
        return text if text and len(text.encode("utf-8")) <= LYRICS_MAX_LRC_BYTES else None
    except Exception:
        return None


_MBID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_MB_UFID_OWNER = "http://musicbrainz.org"


def _read_genre(tags) -> str | None:
    """Every genre a file names, as one string with "; " between them.

    Raw text, not normalised: splitting and tidying it is the ranking's job
    (`library_index.genre_terms`), so that a rule change never needs a re-read.
    Vorbis and MP4 can hold several values; ID3's TCON can hold several too, and
    its "(17)" ID3v1 references are expanded to names by Mutagen's `genres`.
    """
    values: list[str] = []
    try:
        if hasattr(tags, "getall"):
            for frame in tags.getall("TCON"):
                values.extend(getattr(frame, "genres", None) or frame.text)
        else:
            for key in ("GENRE", "genre", "\xa9gen"):
                found = tags.get(key)
                if found:
                    values.extend(found if isinstance(found, list) else [found])
                    break
    except Exception:
        return None
    cleaned = []
    for value in values:
        text = (value.decode("utf-8", "ignore") if isinstance(value, (bytes, bytearray)) else str(value)).strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return "; ".join(cleaned) or None


def _read_bpm(tags) -> float | None:
    """The tempo tag (TBPM, BPM, or MP4's tmpo) as beats per minute, or None.

    Taggers write "128", "128.5", and "128 BPM" with equal confidence, and 0
    for "I do not know". Anything outside 20 to 400 is not a tempo.
    """
    text = _read_tag(tags, "BPM", "tmpo", id3="TBPM")
    match = re.search(r"\d+(?:\.\d+)?", text or "")
    if not match:
        return None
    bpm = float(match.group(0))
    return bpm if 20 <= bpm <= 400 else None


def _read_recording_mbid(tags) -> str | None:
    """The MusicBrainz recording ID, from wherever Picard, Lidarr, or we put it.

    Vorbis calls it MUSICBRAINZ_TRACKID (the release's track is the RELEASETRACKID),
    ID3 keeps it in a UFID frame owned by musicbrainz.org, and MP4 in an iTunes
    freeform atom. Only a well-formed ID counts; the rest is somebody's typo.
    """
    try:
        if hasattr(tags, "getall"):
            frame = tags.get(f"UFID:{_MB_UFID_OWNER}")
            text = frame.data.decode("ascii", "ignore") if frame is not None else None
        else:
            text = _read_tag(
                tags, "MUSICBRAINZ_TRACKID", "----:com.apple.iTunes:MusicBrainz Track Id"
            )
    except Exception:
        return None
    text = (text or "").strip().lower()
    return text if _MBID_RE.match(text) else None


def _read_year(text: str | None) -> int | None:
    """The year at the front of a date tag: "1995", "1995-10-02", "1995-10-02T00:00".

    Anything that does not start with a plausible four-digit year is somebody's
    "unknown" or a typo, and counts as no year at all.
    """
    match = re.match(r"\s*(\d{4})", text or "")
    if not match:
        return None
    year = int(match.group(1))
    return year if 1000 <= year <= 2999 else None


def _read_years(tags) -> tuple[int | None, int | None]:
    """The release year and the original release year, as Picard and we write them.

    The release date is DATE (Vorbis), TDRC (ID3; Mutagen turns v2.3's TYER into
    it), or ©day (MP4). The original is ORIGINALDATE or ORIGINALYEAR, TDOR (TORY in
    v2.3, likewise upgraded), or an iTunes freeform ORIGINALDATE. A 2011 remaster
    of a 1995 album says 2011 and 1995, which is why both are kept.
    """
    year = _read_year(_read_tag(tags, "DATE", "\xa9day", id3="TDRC")) or _read_year(_read_tag(tags, "YEAR", "\xa9day"))
    original = None
    for vorbis, mp4 in (("ORIGINALDATE", "----:com.apple.iTunes:ORIGINALDATE"),
                        ("ORIGINALYEAR", "----:com.apple.iTunes:ORIGINALYEAR")):
        original = _read_year(_read_tag(tags, vorbis, mp4, id3="TDOR"))
        if original:
            break
    return year, original


def _read_release_mbid(tags) -> str | None:
    """The MusicBrainz release ID (the "Album Id" in every tagger's naming), or None.

    MUSICBRAINZ_ALBUMID in Vorbis, a TXXX called "MusicBrainz Album Id" in ID3,
    and an iTunes freeform atom of the same name in MP4. Only a well-formed ID
    counts, as for the recording ID.
    """
    try:
        if hasattr(tags, "getall"):
            frames = tags.getall("TXXX:MusicBrainz Album Id")
            text = _decode_tag_value(getattr(frames[0], "text", None)) if frames else None
        else:
            text = _read_tag(tags, "MUSICBRAINZ_ALBUMID", "----:com.apple.iTunes:MusicBrainz Album Id")
    except Exception:
        return None
    text = (text or "").strip().lower()
    return text if _MBID_RE.match(text) else None


def _read_compilation(tags) -> bool | None:
    """The "part of a compilation" flag: COMPILATION, TCMP, or MP4's cpil.

    True or False when the file says, None when it does not. Taggers write "1",
    "0", and MP4 a real boolean; anything else says nothing useful.
    """
    try:
        value = tags.get("cpil") if not hasattr(tags, "getall") else None
        if isinstance(value, bool):
            return value
    except Exception:
        pass
    text = (_read_tag(tags, "COMPILATION", "cpil", id3="TCMP") or "").strip().lower()
    if text in ("1", "true", "yes"):
        return True
    if text in ("0", "false", "no"):
        return False
    return None


def _container_for_path(path: Path) -> str:
    suffix = path.suffix.lower().lstrip(".")
    return {
        "m4a": "mp4",
        "oga": "ogg",
        "wave": "wav",
        "aif": "aiff",
        "wv": "wavpack",
    }.get(suffix, suffix or "unknown")


def probe_file(path: Path, *, include_lyrics: bool = False) -> dict | None:
    """Inspect an audio file without modifying it.

    ``None`` means Mutagen could not recognise/read the file.  A successful
    result deliberately reports observed properties and recorded tags only; it
    makes no claim that a lossless-looking container contains lossless-origin
    audio.
    """
    try:
        audio = mutagen.File(str(path))
    except Exception:
        return None
    if audio is None:
        return None

    info = getattr(audio, "info", None)
    tags = audio.tags

    cls = type(audio).__name__.lower()
    codec = None
    if "flac" in cls:
        codec = "flac"
    elif "mp3" in cls or "easymp3" in cls:
        codec = "mp3"
    elif "opus" in cls:
        codec = "opus"
    elif "vorbis" in cls or "oggvorbis" in cls:
        codec = "vorbis"
    elif "wave" in cls or cls == "wav":
        codec = "wav"
    elif "aiff" in cls:
        codec = "aiff"
    elif "monkey" in cls:
        codec = "ape"
    elif "wavpack" in cls:
        codec = "wavpack"
    elif "mp4" in cls or "m4a" in cls:
        mp4_codec = (getattr(info, "codec", "") or "").lower()
        codec = "alac" if "alac" in mp4_codec else "aac"
    else:
        codec = cls or None

    source = source_quality = title = artist = album = album_artist = file_id = source_codec = source_bitrate = None
    track_no = disc_no = genre = bpm_tag = recording_mbid = None
    year = original_year = release_mbid = compilation = None
    if tags is not None:
        year, original_year = _read_years(tags)
        release_mbid = _read_release_mbid(tags)
        compilation = _read_compilation(tags)
        track_no = _read_number(tags, "TRACKNUMBER", "trkn", "TRCK")
        disc_no = _read_number(tags, "DISCNUMBER", "disk", "TPOS")
        source = _read_tag(tags, "SOURCE", "----:com.musicgrabber:SOURCE")
        source_quality = _read_tag(
            tags, "SOURCE_QUALITY", "----:com.musicgrabber:SOURCE_QUALITY"
        )
        title = _read_tag(tags, "TITLE", "\xa9nam", id3="TIT2")
        artist = _read_tag(tags, "ARTIST", "\xa9ART", id3="TPE1")
        album = _read_tag(tags, "ALBUM", "\xa9alb", id3="TALB")
        album_artist = _read_tag(tags, "ALBUMARTIST", "aART", id3="TPE2")
        genre = _read_genre(tags)
        bpm_tag = _read_bpm(tags)
        recording_mbid = _read_recording_mbid(tags)
        file_id = _read_tag(
            tags, "MUSICGRABBER_FILE_ID", "----:com.musicgrabber:FILE_ID"
        )
        source_codec = _read_tag(
            tags, "SOURCE_CODEC", "----:com.musicgrabber:SOURCE_CODEC"
        )
        source_bitrate = _read_tag(
            tags, "SOURCE_BITRATE", "----:com.musicgrabber:SOURCE_BITRATE"
        )

    result = {
        "container": _container_for_path(path),
        "codec": codec,
        "bitrate_kbps": int((getattr(info, "bitrate", 0) or 0) / 1000),
        "duration": float(getattr(info, "length", 0) or 0),
        "sample_rate_hz": int(getattr(info, "sample_rate", 0) or 0),
        "bits_per_sample": int(
            (
                getattr(info, "bits_per_sample", 0)
                or getattr(info, "bit_depth", 0)
                or 0
            )
        ),
        "channels": int(getattr(info, "channels", 0) or 0),
        "source": source,
        "source_quality": source_quality,
        "artist": artist,
        "title": title,
        "album": album,
        "album_artist": album_artist,
        "track_no": track_no,
        "disc_no": disc_no,
        "genre": genre,
        "bpm_tag": bpm_tag,
        "recording_mbid": recording_mbid,
        "year": year,
        "original_year": original_year,
        "release_mbid": release_mbid,
        "compilation": compilation,
        "file_id": file_id,
        "source_codec": source_codec,
        "source_bitrate_kbps": _digits_to_int(source_bitrate or ""),
    }
    if include_lyrics:
        result["embedded_lyrics"] = _read_lyrics(tags)
    return result
