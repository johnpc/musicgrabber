"""
MusicGrabber - What is in a downloaded release

A Usenet release arrives as a folder: the tracks, perhaps in disc subfolders,
next to an nfo, an sfv, par2 leftovers and a scan of the sleeve. This finds
the audio among it and works out which file is which track of the album that
was asked for. Everything else in the folder is ignored, never imported.

What else is in there still matters, for saying why a release was no use:
archives SABnzbd never unpacked, audio in a format we do not import (vinyl
rips arrive as WavPack disguised as `.wv.wvp`), or a program, which no music
release has any business carrying.

It only looks. Nothing here moves, renames or deletes a thing.
"""

import os
import re
from pathlib import Path

import mutagen

from core.constants import AUDIO_EXTENSIONS, MB_DURATION_TOLERANCE
from toolkit.matching import album_track_title_score, normalise_string

_LOSSLESS_SUFFIXES = {".flac", ".wav"}

_ARCHIVE_RE = re.compile(r"\.(rar|zip|7z|r\d\d|\d{3})$", re.IGNORECASE)
# SABnzbd's own list of unwanted extensions, and then some.
_PROGRAM_SUFFIXES = {
    ".exe", ".com", ".bat", ".cmd", ".scr", ".pif", ".msi", ".lnk", ".vbs",
    ".js", ".jar", ".ps1", ".dll", ".apk",
}
# Audio, but not in a format we import, by what to call it.
_OTHER_AUDIO = {
    ".wv": "WavPack", ".wvp": "WavPack", ".ape": "Monkey's Audio", ".wav": "WAV",
    ".aif": "AIFF", ".aiff": "AIFF", ".dsf": "DSD", ".dff": "DSD", ".wma": "WMA",
    ".tak": "TAK", ".tta": "TTA", ".mpc": "Musepack",
}


def _walk(folder: Path):
    """Every file under folder, in name order, never through a symlink and
    never one that is. Hidden files and folders are skipped: they are macOS's
    `._01 Song.flac` shadows and NAS thumbnail caches, never the music."""
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and not (here / d).is_symlink()
        )
        for name in sorted(filenames):
            path = here / name
            if not name.startswith(".") and not path.is_symlink():
                yield path


def audio_files(folder: Path) -> list[Path]:
    """Every audio file under folder, subfolders included, in name order.

    Symlinks are neither followed nor returned, so nothing found here can be
    somewhere other than inside folder.
    """
    return [path for path in _walk(folder) if path.suffix.lower() in AUDIO_EXTENSIONS]


def other_contents(folder: Path) -> dict:
    """What else is in the release, for explaining why it was no use.

    {"archives": [...], "programs": [...], "formats": ["WavPack", ...]}: names
    of archives and programs, and the audio formats we do not import.
    """
    found = {"archives": [], "programs": [], "formats": []}
    for path in _walk(folder):
        suffix = path.suffix.lower()
        if _ARCHIVE_RE.search(path.name):
            found["archives"].append(path.name)
        elif suffix in _PROGRAM_SUFFIXES:
            found["programs"].append(path.name)
        elif suffix in _OTHER_AUDIO and _OTHER_AUDIO[suffix] not in found["formats"]:
            found["formats"].append(_OTHER_AUDIO[suffix])
    return found


def _tag(tags, key: str) -> str:
    value = tags.get(key) if tags else None
    if isinstance(value, list):
        value = value[0] if value else None
    return str(value).strip() if value else ""


def _number(text: str) -> int | None:
    """"3/12" -> 3, "" -> None."""
    match = re.match(r"\s*(\d+)", text or "")
    return int(match.group(1)) if match else None


def _title_from_filename(path: Path, artist: str) -> str:
    """"01-george_michael-faith.flac" or "01 - Faith.flac" -> "faith".

    Untagged releases are rare (scene rules require tags), so this only has to
    cope with the usual shapes: a track number, perhaps the artist, the title.
    """
    words = normalise_string(path.stem).split()
    artist_words = normalise_string(artist).split()
    if words and words[0].isdigit():
        words = words[1:]
    if artist_words and words[:len(artist_words)] == artist_words:
        words = words[len(artist_words):]
    if words and words[0].isdigit():
        words = words[1:]
    return " ".join(words)


def read_track(path: Path, artist: str = "") -> dict:
    """Title, track and disc number, length and quality, from the file's tags
    and header, with the filename standing in for a missing title.

    "audio" is False when the file does not read as audio with a length: a
    renamed picture, an empty file, a fake. Such a file is never a track.
    """
    track = {
        "path": path, "title": "", "track": None, "disc": None,
        "seconds": 0, "lossless": path.suffix.lower() in _LOSSLESS_SUFFIXES, "quality": "",
        "album": "", "year": "", "audio": False,
    }
    try:
        audio = mutagen.File(path, easy=True)
    except Exception:
        audio = None
    if audio is not None:
        tags = audio.tags
        track["title"] = _tag(tags, "title")
        track["track"] = _number(_tag(tags, "tracknumber"))
        track["disc"] = _number(_tag(tags, "discnumber"))
        track["album"] = _tag(tags, "album")
        track["year"] = _tag(tags, "date")[:4]
        info = audio.info
        length = getattr(info, "length", 0) or 0
        track["seconds"] = int(length)
        track["audio"] = length > 0
        codec = (getattr(info, "codec", "") or "").lower()
        if codec == "alac":
            track["lossless"] = True
        bits = getattr(info, "bits_per_sample", 0) or 0
        rate = getattr(info, "sample_rate", 0) or 0
        kbps = (getattr(info, "bitrate", 0) or 0) // 1000
        fmt = "ALAC" if codec == "alac" else path.suffix.lstrip(".").upper()
        if track["lossless"] and bits and rate:
            track["quality"] = f"{fmt} {bits}/{rate / 1000:g}"
        elif kbps:
            track["quality"] = f"{fmt} {kbps}kbps"
        else:
            track["quality"] = fmt
    if not track["title"]:
        track["title"] = _title_from_filename(path, artist)
    return track


def length_agrees(seconds: int, expected: int | None) -> bool:
    """Is a file of this length the track MusicBrainz knows? Within the same
    tolerance the per-track check uses; unknown on either side passes."""
    if not (seconds and expected):
        return True
    return abs(seconds - expected) <= expected * MB_DURATION_TOLERANCE


def match_tracklist(tracks: list[dict], titles: list[str],
                    lengths: list[int | None] | None = None) -> dict[int, tuple[dict, float]]:
    """{index into titles: (track, confidence)} for every title a file answers to.

    Each file is used once. Identical titles (an album with three Interludes)
    go by position, and where a release carries a track in both FLAC and MP3
    the FLAC wins. If the picks are a mixture, only the lossless ones are kept,
    because one rip is the point and the lossy stragglers can be found elsewhere.

    lengths, aligned with titles, are the tracks' lengths in seconds where
    known. A file the wrong length for its title is not that track, whatever
    it is called: a preview, a truncated file, the live cut on disc two.
    """
    # Each file's place in the album, disc by disc, to settle ties by position.
    order = sorted(
        range(len(tracks)),
        key=lambda n: (tracks[n]["disc"] or 1, tracks[n]["track"] or 10_000, str(tracks[n]["path"])),
    )
    position = {n: place for place, n in enumerate(order)}

    picks: dict[int, tuple[dict, float]] = {}
    used: set[int] = set()
    for index, title in enumerate(titles):
        expected = lengths[index] if lengths and index < len(lengths) else None
        best = None
        for n, track in enumerate(tracks):
            if n in used or not length_agrees(track["seconds"], expected):
                continue
            score = album_track_title_score(title, track["title"])
            if score <= 0.0:
                continue
            key = (score, track["lossless"], -abs(position[n] - index))
            if best is None or key > best[0]:
                best = (key, n)
        if best is not None:
            used.add(best[1])
            picks[index] = (tracks[best[1]], best[0][0])

    if any(track["lossless"] for track, _ in picks.values()):
        picks = {i: pick for i, pick in picks.items() if pick[0]["lossless"]}
    return picks
