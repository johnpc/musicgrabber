"""
MusicGrabber - Naming templates

What a download's folders and file are called, from a template such as
"{Artist}/{track} - {Title}". Lidarr's syntax, with shorter names: Lidarr's own
long ones ("{Artist Name}", "{Track Title}", "{medium:00}") work too, so a
format pasted from Lidarr does what it says.

Two templates. Singles are relative to the Singles folder and may be up to two
folders deep. Albums are relative to Albums/<Album Artist>/ and are exactly an
album folder and a file, because the album browser, repairs, rescues and the
folder matching all know an album as Albums/Artist/Album.

A token with nothing to say takes its brackets and separators with it, so
"{Album} ({Year})" with no year is "Album", not "Album ()".
"""

import re

from core.settings import get_setting, get_setting_bool
from core.utils import cap_filename_stem, sanitize_filename

# Every name a token answers to, lower case, mapped to the one it means.
_ALIASES = {
    "artist": "artist", "artist name": "artist", "track artist": "artist", "track artist name": "artist",
    "lead artist": "lead artist",
    "album artist": "album artist", "album artist name": "album artist",
    "album": "album", "album title": "album",
    "title": "title", "track title": "title",
    "year": "year", "release year": "year",
    "track": "track", "track number": "track",
    "disc": "disc", "disc number": "disc", "medium": "disc", "cd": "disc",
}
# Tokens that take a padding modifier, {track:00}.
_NUMBERED = {"track", "disc"}
# What an album folder is named at queue time, before any track has a title.
_ALBUM_FOLDER_TOKENS = {"album", "album artist", "year"}

_TOKEN_RE = re.compile(r"\{([^{}]*)\}")
_ILLEGAL_LITERAL_RE = re.compile(r'[<>:"|?*\\]')
# A run of separators left behind by empty tokens, keeping the first.
_SEPARATOR_RUN_RE = re.compile(r"(\s*[-_,]\s*)(?:[-_,]\s*)+")
_EMPTY_BRACKETS_RE = re.compile(r"\(\s*\)|\[\s*\]")
_EDGE = " -_,."
# A token's rendered value sits behind this placeholder while the literal text
# around it is tidied, so a dash inside "Re-Up" can never be tidied away.
_MARK = ""

SINGLES_MAX_SEGMENTS = 3

SINGLES_PRESETS = [
    "{Artist}/{Title}",
    "{Lead Artist}/{Title}",
    "{Artist} - {Title}",
    "{Artist}/{track} - {Title}",
    "{Artist}/{Album}/{track} - {Title}",
]
ALBUMS_PRESETS = [
    "{Album}/{Title}",
    "{Album}/{track} - {Title}",
    "{Album} ({Year})/{track} - {Title}",
    "{Year} - {Album}/{disc}-{track} - {Title}",
    "{Album} ({Year})/{Album Artist} - {Album} - {track} - {Title}",
]

EXAMPLE_VALUES = {
    "artist": "Radiohead", "lead artist": "Radiohead", "album artist": "Radiohead", "album": "OK Computer",
    "title": "Karma Police", "year": "1997", "track": 6, "track_total": 12,
    "disc": 1, "disc_total": 1,
}


def _parse(token: str) -> tuple[str | None, str | None]:
    """(canonical name, modifier) for a token's inside, name None if unknown."""
    name, _, modifier = token.partition(":")
    canonical = _ALIASES.get(" ".join(name.split()).lower())
    return canonical, (modifier.strip() if _ else None)


def _legacy_number_part() -> str:
    return "{disc:00}-{track} - "


def default_singles_template(user_id: str | None = None) -> str:
    """The template the old Organise by Artist and Track Number toggles describe.

    An account that never touched a template keeps exactly the layout it had,
    env vars (ORGANISE_BY_ARTIST, INCLUDE_TRACK_NUMBER_IN_FILENAME) included.
    """
    numbered = _legacy_number_part() if get_setting_bool(
        "include_track_number_in_filename", False, user_id=user_id) else ""
    if get_setting_bool("organise_by_artist", True, user_id=user_id):
        return "{Artist}/" + numbered + "{Title}"
    return "{Artist} - " + numbered + "{Title}"


def default_albums_template(user_id: str | None = None) -> str:
    """The template the old toggles describe for albums, Year on Album Folders too."""
    folder = "{Album} ({Year})" if get_setting_bool("album_folder_year", False, user_id=user_id) else "{Album}"
    numbered = _legacy_number_part() if get_setting_bool(
        "include_track_number_in_filename", False, user_id=user_id) else ""
    artist = "" if get_setting_bool("organise_by_artist", True, user_id=user_id) else "{Album Artist} - "
    return f"{folder}/{artist}{numbered}{{Title}}"


def singles_template(user_id: str | None = None) -> str:
    template = (get_setting("singles_template", "", user_id=user_id) or "").strip()
    return template if template and not validate("singles", template) else default_singles_template(user_id)


def albums_template(user_id: str | None = None) -> str:
    template = (get_setting("albums_template", "", user_id=user_id) or "").strip()
    return template if template and not validate("albums", template) else default_albums_template(user_id)


def validate(kind: str, template: str) -> str | None:
    """Why this template cannot be used, in words a person can act on, or None."""
    template = (template or "").strip()
    if not template:
        return "The template is empty"
    if len(template) > 255:
        return "The template is too long (255 characters at most)"
    if "\\" in template:
        return "Use / to separate folders"
    if template.startswith("/") or template.endswith("/"):
        return "The template cannot start or end with /"
    segments = template.split("/")
    if any(not s.strip() or s.strip() in (".", "..") for s in segments):
        return "Every folder needs a name: no empty parts, and no . or .."
    if _TOKEN_RE.sub("", template).count("{") or _TOKEN_RE.sub("", template).count("}"):
        return "A { or } is not matched"
    unknown = [t for t in _TOKEN_RE.findall(template) if _parse(t)[0] is None]
    if unknown:
        return "Unknown " + ", ".join("{" + t + "}" for t in dict.fromkeys(unknown))
    for token in _TOKEN_RE.findall(template):
        name, modifier = _parse(token)
        if modifier is not None and not (name in _NUMBERED and re.fullmatch(r"0{1,4}", modifier)):
            return "{" + token + "}: only {track} and {disc} take a padding, like {track:00}"
    if _ILLEGAL_LITERAL_RE.search(_TOKEN_RE.sub("", template)):
        return 'Folder and file names cannot contain < > : " | ? * or \\'
    if not any(_parse(t)[0] == "title" for t in _TOKEN_RE.findall(segments[-1])):
        return "The file name needs {Title}, or every track would have the same name"
    if kind == "singles":
        if len(segments) > SINGLES_MAX_SEGMENTS:
            return "Singles can be at most two folders deep"
    elif kind == "albums":
        if len(segments) != 2:
            return "An album template is an album folder and a file name, like {Album}/{Title}"
        folder_tokens = {_parse(t)[0] for t in _TOKEN_RE.findall(segments[0])}
        if "album" not in folder_tokens:
            return "The album folder needs {Album}"
        if folder_tokens - _ALBUM_FOLDER_TOKENS:
            return "The album folder can only use {Album}, {Album Artist} and {Year}"
    else:
        return "Unknown template kind"
    return None


def _value(name: str, modifier: str | None, values: dict) -> str:
    if name == "track":
        number = values.get("track")
        if not number:
            return ""
        total = values.get("track_total")
        width = len(modifier) if modifier is not None else max(2, len(str(total or "")))
        return str(int(number)).zfill(width)
    if name == "disc":
        number, total = values.get("disc"), values.get("disc_total")
        # Blank on a single-disc release, so "{disc}-{track}" is just "06".
        if not number or (total or 1) <= 1:
            return ""
        return str(int(number)).zfill(len(modifier) if modifier is not None else 1)
    if name in ("artist", "lead artist", "album artist"):
        # As it always was: an artist who sanitises to nothing ("...") is
        # somebody, just not somebody with a usable name.
        raw = values.get(name) or (values.get("artist") if name != "artist" else "")
        return sanitize_filename(str(raw or "")) or "Unknown Artist"
    return sanitize_filename(str(values.get(name) or ""))


def _render_segment(segment: str, values: dict) -> str:
    rendered: list[str] = []

    def place(match: re.Match) -> str:
        name, modifier = _parse(match.group(1))
        value = _value(name, modifier, values) if name else ""
        if not value:
            return ""
        rendered.append(value)
        return _MARK
    text = _TOKEN_RE.sub(place, segment)
    text = _EMPTY_BRACKETS_RE.sub("", text)
    text = _SEPARATOR_RUN_RE.sub(lambda m: m.group(1), text)
    text = re.sub(r"\s+", " ", text).strip(_EDGE)
    for value in rendered:
        text = text.replace(_MARK, value, 1)
    return sanitize_filename(text)


def render(template: str, values: dict, fallback: str = "") -> list[str]:
    """The folders and file stem a template gives these values.

    A folder that comes out empty (an {Album} folder for a single with no album)
    is left out rather than named "". The file stem falls back to *fallback*.
    """
    segments = [_render_segment(s, values) for s in template.split("/")]
    folders = [s for s in segments[:-1] if s]
    stem = segments[-1] or sanitize_filename(fallback) or "Unknown Title"
    return folders + [cap_filename_stem(stem)]


def uses(template: str, name: str) -> bool:
    return any(_parse(t)[0] == name for t in _TOKEN_RE.findall(template or ""))


def album_folder(template: str, values: dict) -> str:
    """The album folder an albums template names, for an album about to be queued."""
    return _render_segment(template.split("/", 1)[0], values) or sanitize_filename(values.get("album") or "")


def album_file_stem(template: str, values: dict, fallback: str = "", force_number: bool = False) -> str:
    """The file stem an albums template names for one album track.

    *force_number* is for a track whose name would collide with another on the
    release (three "Interlude"s), or any track of a multi-disc release: it gets
    its number, and disc where there is more than one, whatever the template
    says, exactly as album tracks always have.
    """
    file_template = template.split("/", 1)[-1]
    if force_number and values.get("track"):
        if not uses(file_template, "track"):
            file_template = _before(file_template, "title", "{disc:00}-{track} - ")
        elif not uses(file_template, "disc") and (values.get("disc_total") or 1) > 1:
            file_template = _before(file_template, "track", "{disc:00}-")
    return render(file_template, values, fallback)[-1]


def _before(file_template: str, name: str, prefix: str) -> str:
    """*prefix* just before the first *name* token: "Artist - 03 - Interlude", as ever."""
    for match in _TOKEN_RE.finditer(file_template):
        if _parse(match.group(1))[0] == name:
            return file_template[:match.start()] + prefix + file_template[match.start():]
    return prefix + file_template


def singles_artist_folder(template: str) -> str | None:
    """Which artist this singles template gives a folder of their own: "artist"
    (the whole credit), "lead artist" (its first name), or None for neither."""
    segments = template.split("/")
    if len(segments) < 2 or _TOKEN_RE.sub("", segments[0]).strip():
        return None
    tokens = [_parse(t)[0] for t in _TOKEN_RE.findall(segments[0])]
    return tokens[0] if tokens in (["artist"], ["lead artist"]) else None
