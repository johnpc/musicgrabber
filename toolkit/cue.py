"""
MusicGrabber - Splitting a one-file album by its cue sheet

Vinyl rips and old CD images come as one file per album, or per side, with a
cue sheet saying where each track starts. This reads the sheet, pairs it with
the file it describes, and cuts a track out with ffmpeg when one is wanted.

The image is only ever read. A cut is a new file in the job's staging folder,
so the download client's copy stays exactly where it was, and a torrent keeps
seeding. A track's handle names the image and carries its start and end after
a "#" (which quote() always escapes in a path, so it can only mean this).
"""

import re
import subprocess
from pathlib import Path

from core.constants import INCOMING_AUDIO_EXTENSIONS, TIMEOUT_FFMPEG_CONVERT

# Lidarr's leftovers keep theirs as ".cue.txt".
_CUE_SUFFIXES = (".cue", ".cue.txt")
_FRAMES_PER_SECOND = 75
_COMMAND_RE = re.compile(r"^\s*([A-Za-z]+)\s*(.*?)\s*$")
_INDEX_RE = re.compile(r"^(\d+)\s+(\d+):(\d{1,2}):(\d{1,2})$")


def is_cue_sheet(path: Path) -> bool:
    return path.name.lower().endswith(_CUE_SUFFIXES)


def _text(path: Path) -> str:
    """A cue sheet's text. Most are UTF-8 or Windows-1252, whatever they claim."""
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def _quoted(value: str) -> str:
    """The first quoted string in value, or value itself if nothing is quoted."""
    if value.startswith('"'):
        end = value.find('"', 1)
        return value[1:end] if end > 0 else value[1:]
    return value


def parse_cue(text: str) -> list[dict]:
    """Every audio track the sheet lists, in order:
    {"file", "number", "title", "performer", "start"}, start in seconds.

    A track's start is its INDEX 01; the pregap before it (INDEX 00) stays
    with the track before, as most rippers and players have it. A track
    with no INDEX 01 is no use, and left out. Titles typed as "01 - Tim
    McGraw" lose their own track number.
    """
    tracks, file, current = [], "", None
    for line in text.splitlines():
        match = _COMMAND_RE.match(line)
        if not match:
            continue
        command, value = match.group(1).upper(), match.group(2)
        if command == "FILE":
            # FILE "Side A.flac" WAVE: the name may hold spaces, the type never does.
            file = _quoted(value) if value.startswith('"') else value.rsplit(" ", 1)[0]
            current = None
        elif command == "TRACK":
            words = value.split()
            if len(words) < 2 or words[1].upper() != "AUDIO":
                current = {}  # a data track: its lines are read, and dropped
                continue
            current = {"file": file, "number": int(words[0]) if words[0].isdigit() else len(tracks) + 1,
                       "title": "", "performer": "", "start": None}
            tracks.append(current)
        elif command in ("TITLE", "PERFORMER") and current:
            current[command.lower()] = _quoted(value)
        elif command == "INDEX" and current:
            index = _INDEX_RE.match(value)
            if index and int(index.group(1)) == 1:
                minutes, seconds, frames = (int(part) for part in index.groups()[1:])
                current["start"] = minutes * 60 + seconds + frames / _FRAMES_PER_SECOND
    for track in tracks:
        own_number = rf"^0*{track['number']}\s*[-–.)]\s*"
        track["title"] = re.sub(own_number, "", track["title"].strip()).strip()
    return [track for track in tracks if track["start"] is not None]


def _bare(name: str) -> str:
    """A file name without its audio suffixes: "Side A.wv.wvp" -> "side a"."""
    path = Path(name.replace("\\", "/")).name.lower()
    while Path(path).suffix in INCOMING_AUDIO_EXTENSIONS:
        path = Path(path).stem
    return path


def _image_for(sheet: Path, name: str, audio: list[Path], files_named: int) -> Path | None:
    """The audio file a sheet's FILE line means. Sheets are often written for
    the WAV that was later turned into FLAC, so the name without its suffix is
    enough; and a sheet naming one file, beside one audio file, means that one."""
    beside = [path for path in audio if path.parent == sheet.parent]
    wanted = _bare(name)
    for path in beside:
        if _bare(path.name) == wanted:
            return path
    if files_named == 1 and len(beside) == 1:
        return beside[0]
    return None


def segments(location: Path, audio: list[Path]) -> list[dict]:
    """Every track the cue sheets under location describe, paired with its image:
    {"image", "number", "title", "performer", "start", "end"}, end None for a
    track that runs to the end of its image. Tracks whose image cannot be
    found are left out."""
    if not location.is_dir():
        return []
    sheets = sorted(path for path in location.rglob("*") if path.is_file() and is_cue_sheet(path))
    # Two sheets for the same images (one written for the WAVs, one for the
    # WavPacks) list every track twice; once is plenty.
    found, seen = [], set()
    for sheet in sheets:
        try:
            tracks = parse_cue(_text(sheet))
        except OSError as exc:
            print(f"Cue: could not read {sheet.name}: {exc}")
            continue
        names = list(dict.fromkeys(track["file"] for track in tracks))
        images = {name: _image_for(sheet, name, audio, len(names)) for name in names}
        for n, track in enumerate(tracks):
            image = images[track["file"]]
            if image is None or (image, track["start"]) in seen:
                continue
            seen.add((image, track["start"]))
            following = tracks[n + 1] if n + 1 < len(tracks) else None
            end = following["start"] if following and following["file"] == track["file"] else None
            found.append({"image": image, "number": track["number"], "title": track["title"],
                          "performer": track["performer"], "start": track["start"], "end": end})
    return found


def handle(path_handle: str, start: float, end: float | None) -> str:
    """A track's handle: its image's, with where it starts and ends."""
    return f"{path_handle}#{start:.6f}-{'' if end is None else f'{end:.6f}'}"


def split_handle(source_url: str) -> tuple[str, tuple[float, float | None] | None]:
    """(the image's handle, (start, end) or None if it names a whole file)."""
    base, mark, cut = (source_url or "").partition("#")
    if not mark:
        return base, None
    start, _dash, end = cut.partition("-")
    return base, (float(start), float(end) if end else None)


def describe(segment: tuple[float, float | None]) -> str:
    """"3:01.33-7:45.00", or "7:45.00-end" for a track that runs to its image's end."""
    return "-".join("end" if s is None else f"{int(s // 60)}:{s % 60:05.2f}" for s in segment)


def cut(image: Path, start: float, end: float | None, dest: Path) -> None:
    """One track out of an image, as FLAC, into dest. The image is only read.
    Raises, leaving nothing at dest, if ffmpeg could not do it."""
    cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.6f}", "-i", str(image)]
    if end is not None:
        cmd += ["-t", f"{end - start:.6f}"]
    # The first audio stream only: an image's embedded cover is a "video" stream.
    cmd += ["-map", "0:a:0", "-c:a", "flac", "-f", "flac", str(dest)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_FFMPEG_CONVERT)
    except subprocess.TimeoutExpired:
        dest.unlink(missing_ok=True)
        raise Exception(f"cutting a track out of {image.name} timed out")
    if result.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        raise Exception(f"could not cut a track out of {image.name}: {(result.stderr or '').strip()[:200]}")
