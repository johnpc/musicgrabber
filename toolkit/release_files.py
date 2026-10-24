"""
MusicGrabber - What is in a downloaded release

A Usenet or torrent release arrives as a folder (or, now and then, a lone
file): the tracks, perhaps in disc subfolders,
next to an nfo, an sfv, par2 leftovers and a scan of the sleeve. This finds
the audio among it and works out which file is which track of the album that
was asked for. Everything else in the folder is ignored, never imported.

What else is in there still matters, for saying why a release was no use:
archives SABnzbd never unpacked, audio in a format we do not import (DSD,
WMA and the like; WavPack, APE, WAV and AIFF are imported, as FLAC), or a
program, which no music release has any business carrying.

It only looks. Nothing here moves, renames or deletes a thing.
"""

import os
import re
from pathlib import Path

import mutagen

from core.constants import INCOMING_AUDIO_EXTENSIONS, MB_DURATION_TOLERANCE, PROWLARR_MIN_TRACK_SHARE
from toolkit import cue
from toolkit.matching import album_track_title_score, normalise_string

_LOSSLESS_SUFFIXES = {".flac", ".wav", ".aif", ".aiff", ".ape", ".wv", ".wvp"}

_ARCHIVE_RE = re.compile(r"\.(rar|zip|7z|r\d\d|\d{3})$", re.IGNORECASE)
# SABnzbd's own list of unwanted extensions, and then some.
_PROGRAM_SUFFIXES = {
    ".exe", ".com", ".bat", ".cmd", ".scr", ".pif", ".msi", ".lnk", ".vbs",
    ".js", ".jar", ".ps1", ".dll", ".apk",
}
# Audio, but not in a format we import, by what to call it. WavPack, APE, WAV
# and AIFF are imported, as FLAC (see LOSSLESS_TO_FLAC_EXTENSIONS).
_OTHER_AUDIO = {
    ".dsf": "DSD", ".dff": "DSD", ".wma": "WMA", ".tak": "TAK", ".tta": "TTA", ".mpc": "Musepack",
}


# A file this long, in a release with fewer files than the album has tracks,
# is a side of vinyl or the whole album in one: an image for a cue sheet.
IMAGE_SECONDS = 20 * 60


class NotTheAlbum(Exception):
    """A release that turned out not to be the album. The message says what it
    was instead, worded to follow its name ("... was a fake: ..."); kind is
    fake, packed, format, empty, image or short, for a caller with more to say."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def _walk(folder: Path):
    """Every file under folder, in name order, never through a symlink and
    never one that is. Hidden files and folders are skipped: they are macOS's
    `._01 Song.flac` shadows and NAS thumbnail caches, never the music.
    A torrent of one file is that file, if it is not hidden or a symlink."""
    if folder.is_file():
        if not folder.name.startswith(".") and not folder.is_symlink():
            yield folder
        return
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
    return [path for path in _walk(folder) if path.suffix.lower() in INCOMING_AUDIO_EXTENSIONS]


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
    stem = path.stem
    # "01 - Faith.wv.wvp": WavPack in disguise has two suffixes, not one.
    if Path(stem).suffix.lower() in INCOMING_AUDIO_EXTENSIONS:
        stem = Path(stem).stem
    words = normalise_string(stem).split()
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
    known. They choose between files answering to the same title (the album
    cut over the live take on disc two), but never turn a file away: a release
    is one rip of one pressing, and MusicBrainz's lengths for a pressing are
    sometimes guesses off the sleeve. Computerwelt's 1981 German LP says
    "Nummern" is 180 seconds; the CD rip of it is 200, and is the track.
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
            if n in used:
                continue
            score = album_track_title_score(title, track["title"])
            if score <= 0.0:
                continue
            key = (score, length_agrees(track["seconds"], expected), track["lossless"], -abs(position[n] - index))
            if best is None or key > best[0]:
                best = (key, n)
        if best is not None:
            used.add(best[1])
            picks[index] = (tracks[best[1]], best[0][0])

    if any(track["lossless"] for track, _ in picks.values()):
        picks = {i: pick for i, pick in picks.items() if pick[0]["lossless"]}
    return picks


def album_tracks(location: Path, artist: str, titles: list[str],
                 lengths: list[int | None] | None = None) -> dict[int, tuple[dict, float]]:
    """{index into titles: (track, confidence)} when the release at location
    (a folder, or one file) holds the album.

    One file per side or for the whole album, with a cue sheet beside it, is
    read as the tracks the sheet lists: each comes back as its image with a
    "start" and "end" in seconds (end None to the image's end), to be cut out
    with toolkit.cue when it is wanted.

    Raises NotTheAlbum, saying what it turned out to be, when it does not: a
    fake, packed, a format we do not import, one file per side with no cue
    sheet, or too few of the tracks. A quarter missing is the wrong edition,
    or the wrong record.
    """
    other = other_contents(location)
    if other["programs"]:
        raise NotTheAlbum("fake", f"was a fake: it carried {', '.join(other['programs'][:3])}")
    tracks = [track for track in (read_track(path, artist) for path in audio_files(location)) if track["audio"]]
    if not tracks:
        if other["archives"]:
            raise NotTheAlbum("packed", "arrived packed")
        if other["formats"]:
            raise NotTheAlbum("format", f"was {' and '.join(other['formats'])}, which MusicGrabber does not import")
        raise NotTheAlbum("empty", "had no music in it")
    picks = match_tracklist(tracks, titles, lengths)
    split = []
    if len(picks) <= PROWLARR_MIN_TRACK_SHARE * len(titles) and (split := _cue_tracks(location, tracks)):
        picks = match_tracklist(split, titles, lengths)
    if len(picks) <= PROWLARR_MIN_TRACK_SHARE * len(titles):
        if not split and len(tracks) < len(titles) and any(track["seconds"] >= IMAGE_SECONDS for track in tracks):
            raise NotTheAlbum(
                "image", "was one file per side or for the whole album, with no cue sheet to split it by"
            )
        have = f"only {len(picks)}" if picks else "none"
        raise NotTheAlbum("short", f"had {have} of the {len(titles)} tracks")
    return picks


def _cue_tracks(location: Path, tracks: list[dict]) -> list[dict]:
    """The release's tracks with each image a cue sheet describes replaced by
    the tracks it holds, titled and numbered from the sheet and as long as the
    sheet says. [] when no sheet describes any of them."""
    by_path = {track["path"]: track for track in tracks}
    found = cue.segments(location, list(by_path))
    if not found:
        return []
    split = []
    for segment in found:
        image = by_path[segment["image"]]
        end = segment["end"] if segment["end"] is not None else image["seconds"]
        split.append({
            **image, "title": segment["title"], "track": segment["number"],
            "seconds": max(0, round(end - segment["start"])),
            "start": segment["start"], "end": segment["end"], "image_seconds": image["seconds"],
        })
    images = {segment["image"] for segment in found}
    return split + [track for track in tracks if track["path"] not in images]


def track_size(track: dict) -> int:
    """A track's size in bytes, or for one cut from an image, its share of the image's."""
    size = track["path"].stat().st_size
    whole = track.get("image_seconds")
    return round(size * track["seconds"] / whole) if whole else size


def check_file_names(names: list[str], artist: str, titles: list[str]) -> None:
    """Before a torrent downloads: does its file list look like the album?

    Only names to go on, so no lengths, tags or images, but a fake, a packed
    release, a format we do not import or a list that is plainly short of the
    album can be turned down without waiting for the whole thing. One with a
    cue sheet is let through on its audio alone: what the sheet holds is only
    known once it is here. Raises NotTheAlbum as album_tracks does, worded
    for something still arriving.
    """
    paths = [Path(name) for name in names
             if name and not any(part.startswith(".") for part in Path(name).parts)]
    programs = [path.name for path in paths if path.suffix.lower() in _PROGRAM_SUFFIXES]
    if programs:
        raise NotTheAlbum("fake", f"is a fake: it carries {', '.join(programs[:3])}")
    audio = [path for path in paths if path.suffix.lower() in INCOMING_AUDIO_EXTENSIONS]
    if not audio:
        if any(_ARCHIVE_RE.search(path.name) for path in paths):
            raise NotTheAlbum("packed", "is packed in archives, which MusicGrabber does not unpack")
        formats = sorted({_OTHER_AUDIO[path.suffix.lower()] for path in paths if path.suffix.lower() in _OTHER_AUDIO})
        if formats:
            raise NotTheAlbum("format", f"is {' and '.join(formats)}, which MusicGrabber does not import")
        raise NotTheAlbum("empty", "has no music in it")
    if any(cue.is_cue_sheet(path) for path in paths):
        return
    tracks = [
        {"path": path, "title": _title_from_filename(path, artist), "track": None, "disc": None,
         "seconds": 0, "lossless": path.suffix.lower() in _LOSSLESS_SUFFIXES}
        for path in audio
    ]
    picks = match_tracklist(tracks, titles)
    if len(picks) <= PROWLARR_MIN_TRACK_SHARE * len(titles):
        have = f"only {len(picks)}" if picks else "none"
        raise NotTheAlbum("short", f"has {have} of the {len(titles)} tracks, going by its file names")


def safely_inside(root: Path, path: Path) -> bool:
    """path is strictly inside root, and no folder on the way is a symlink.

    The rule for anything we take files out of: a symlink in a download
    client's folder pointing at /music or /etc must not turn an import into a raid.
    """
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    if not relative.parts or ".." in relative.parts:
        return False
    here = root
    for part in relative.parts:
        here = here / part
        if here.is_symlink():
            return False
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True
