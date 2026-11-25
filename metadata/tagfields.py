"""
MusicGrabber - Tag fields

The one list of every tag MusicGrabber writes, for the Queue's full tag editor:
each field's key, label, group, and where it lives in each format (Vorbis
comment names for FLAC/Ogg/Opus, ID3 frames for MP3/AIFF, MP4 atoms for M4A).

The album and MusicBrainz fields are not written out again here. They are built
from BASIC_TAGS and _MB_TAG_FORMATS, the tables the writers themselves use, so a
tag added to either arrives in the editor on its own (with a plain label until
someone gives it a nicer one; tests/test_tag_fields.py will say so). What the
writers set without those tables, namely title, artist, comment, compilation,
the SOURCE* and file-ID tags, and ReplayGain, is listed below.

Reading and writing go through the same list. Album and MusicBrainz fields are
written by write_basic_tags and write_musicbrainz_tags, which already know the
awkward parts (ID3 keeps a track number and total in one frame, MP4 keeps them
in a pair); the rest are written here. Everything in a file that no field
claims comes back as "other", read-only, so nothing is hidden and nothing
unknown is edited.
"""

from dataclasses import dataclass
from pathlib import Path

from metadata.tags import (
    _BASIC_ID3, _BASIC_MP4, _BASIC_PAIRS, _BASIC_VORBIS, _MB_TAG_FORMATS, _MB_UFID_OWNER, BASIC_TAGS,
    read_basic_tags, read_embedded_cover, read_musicbrainz_tags, write_basic_tags, write_musicbrainz_tags,
)

# One editable value is shown as text. Several values in a file (a track by two
# artists has two MusicBrainz artist IDs) are joined with this, and split on it again.
MULTI_SEPARATOR = "; "

# Formats the writers can put tags into; anything else is shown but not editable.
SUPPORTED_SUFFIXES = frozenset({".flac", ".ogg", ".oga", ".opus", ".mp3", ".aif", ".aiff", ".m4a", ".mp4"})
_VORBIS_SUFFIXES = (".flac", ".ogg", ".oga", ".opus")
_ID3_SUFFIXES = (".mp3", ".aif", ".aiff")
_MP4_SUFFIXES = (".m4a", ".mp4")

NUMBER_FIELDS = ("tracknumber", "tracktotal", "discnumber", "disctotal")
MAX_VALUE_LENGTH = 1000

_MB_FREEFORM = "----:com.apple.iTunes:"
_MG_FREEFORM = "----:com.musicgrabber:"


class TagFieldError(Exception):
    """A value the editor cannot accept, or a file the writers could not change."""


@dataclass(frozen=True)
class TagField:
    key: str
    label: str
    group: str
    backend: str  # "basic" and "mb" are written by the writers in metadata.tags; "own" is written here
    vorbis: tuple = ()
    id3: tuple = ()  # "TIT2", "TXXX:desc", "UFID:owner", or "COMM::" for a comment with no description
    mp4: tuple = ()  # the full atom name, "----:ns:name" for a freeform one
    multi: bool = False


GROUPS = ("Track", "Album", "Release", "MusicBrainz IDs", "MusicGrabber", "ReplayGain")

# How the album tags read to a human, and where they sit.
_BASIC_META = {
    "album": ("Album", "Album"),
    "albumartist": ("Album artist", "Album"),
    "artist": ("Artist", "Track"),
    "date": ("Date", "Album"),
    "tracknumber": ("Track number", "Track"),
    "tracktotal": ("Total tracks", "Track"),
    "discnumber": ("Disc number", "Track"),
    "disctotal": ("Total discs", "Track"),
}

_MB_META = {
    "musicbrainz_trackid": ("Recording ID", "MusicBrainz IDs"),
    "musicbrainz_releasetrackid": ("Release track ID", "MusicBrainz IDs"),
    "musicbrainz_albumid": ("Release ID", "MusicBrainz IDs"),
    "musicbrainz_releasegroupid": ("Release group ID", "MusicBrainz IDs"),
    "musicbrainz_artistid": ("Artist ID", "MusicBrainz IDs"),
    "musicbrainz_albumartistid": ("Album artist ID", "MusicBrainz IDs"),
    "isrc": ("ISRC", "Track"),
    "artistsort": ("Artist sort name", "Track"),
    "albumartistsort": ("Album artist sort name", "Album"),
    "originaldate": ("Original date", "Album"),
    "label": ("Label", "Release"),
    "catalognumber": ("Catalogue number", "Release"),
    "barcode": ("Barcode", "Release"),
    "releasecountry": ("Release country", "Release"),
    "releasestatus": ("Release status", "Release"),
    "releasetype": ("Release type", "Release"),
    "media": ("Media", "Release"),
}
_MB_MULTI = ("musicbrainz_artistid", "musicbrainz_albumartistid", "isrc")

# What the writers set that neither table covers. The first spelling of each
# name is the one written; the rest are read, and removed when the field is.
_OWN_FIELDS = (
    TagField("title", "Title", "Track", "own", ("TITLE",), ("TIT2",), ("\xa9nam",)),
    TagField("comment", "Comment", "Track", "own", ("COMMENT",), ("COMM::",), ("\xa9cmt",)),
    TagField("compilation", "Compilation (1 for yes)", "Album", "own", ("COMPILATION",), ("TCMP",), ("cpil",)),
    TagField("source", "Source", "MusicGrabber", "own", ("SOURCE",), ("TXXX:SOURCE",), (_MG_FREEFORM + "SOURCE",)),
    TagField("source_quality", "Source quality", "MusicGrabber", "own", ("SOURCE_QUALITY",),
             ("TXXX:SOURCE_QUALITY",), (_MG_FREEFORM + "SOURCE_QUALITY",)),
    TagField("source_codec", "Source codec", "MusicGrabber", "own", ("SOURCE_CODEC",),
             ("TXXX:SOURCE_CODEC",), (_MG_FREEFORM + "SOURCE_CODEC",)),
    TagField("source_bitrate", "Source bitrate (kbps)", "MusicGrabber", "own", ("SOURCE_BITRATE",),
             ("TXXX:SOURCE_BITRATE",), (_MG_FREEFORM + "SOURCE_BITRATE",)),
    TagField("musicgrabber_file_id", "MusicGrabber file ID", "MusicGrabber", "own", ("MUSICGRABBER_FILE_ID",),
             ("TXXX:MUSICGRABBER_FILE_ID",), (_MG_FREEFORM + "FILE_ID",)),
    *(
        TagField(key, label, "ReplayGain", "own", (key.upper(),), (f"TXXX:{key}",), (f"{_MB_FREEFORM}{key}",))
        for key, label in (
            ("replaygain_track_gain", "Track gain"),
            ("replaygain_track_peak", "Track peak"),
            ("replaygain_album_gain", "Album gain"),
            ("replaygain_album_peak", "Album peak"),
            ("replaygain_reference_loudness", "Reference loudness"),
        )
    ),
)

# Display order within each group; anything not named here follows, in table order.
_ORDER = (
    "title", "artist", "artistsort", "tracknumber", "tracktotal", "discnumber", "disctotal", "isrc", "comment",
    "album", "albumartist", "albumartistsort", "date", "originaldate", "compilation",
)


def _basic_field(key: str) -> TagField:
    label, group = _BASIC_META.get(key, (key.replace("_", " ").capitalize(), "Album"))
    slot = next((pair for pair, keys in _BASIC_PAIRS.items() if key in keys), key)
    return TagField(key, label, group, "basic", tuple(_BASIC_VORBIS.get(key, ())),
                    (_BASIC_ID3[slot],) if slot in _BASIC_ID3 else (),
                    (_BASIC_MP4[slot],) if slot in _BASIC_MP4 else ())


def _mb_claim_id3(frame: tuple) -> str:
    if frame[0] == "UFID":
        return f"UFID:{_MB_UFID_OWNER}"
    return f"TXXX:{frame[1]}" if frame[0] == "TXXX" else frame[0]


def _mb_field(key: str) -> TagField:
    vorbis, id3, (kind, name) = _MB_TAG_FORMATS[key]
    label, group = _MB_META.get(key, (key.replace("_", " ").capitalize(), "Release"))
    return TagField(key, label, group, "mb", (vorbis,), (_mb_claim_id3(id3),),
                    (f"{_MB_FREEFORM}{name}" if kind == "free" else name,), multi=key in _MB_MULTI)


def _build_fields() -> tuple:
    found = [_basic_field(key) for key in BASIC_TAGS]
    found += [_mb_field(key) for key in _MB_TAG_FORMATS]
    found += list(_OWN_FIELDS)

    def position(item):
        index, field = item
        named = _ORDER.index(field.key) if field.key in _ORDER else len(_ORDER)
        return (GROUPS.index(field.group) if field.group in GROUPS else len(GROUPS), named, index)

    return tuple(field for _index, field in sorted(enumerate(found), key=position))


FIELDS = _build_fields()
FIELD_BY_KEY = {field.key: field for field in FIELDS}


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _id3_matches(hashkey: str, claims: tuple) -> bool:
    """Whether an ID3 frame (by its HashKey) is one of *claims*, case-insensitively where it is a description."""
    lowered = hashkey.lower()
    return any(lowered == claim.lower() or (claim.endswith("::") and lowered.startswith(claim.lower()))
               for claim in claims)


def _open_id3(file_path: Path, create: bool):
    """(AIFF container to save, or None for a plain MP3; the ID3 tags, or None when absent and not creating)."""
    from mutagen.id3 import ID3, ID3NoHeaderError
    if file_path.suffix.lower() == ".mp3":
        try:
            return None, ID3(str(file_path))
        except ID3NoHeaderError:
            return None, (ID3() if create else None)
    from mutagen.aiff import AIFF
    container = AIFF(str(file_path))
    if container.tags is None and create:
        container.add_tags()
    return container, container.tags


def _mp4_text(value) -> str:
    if isinstance(value, bool):
        return "1" if value else ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, tuple):
        return "/".join(str(part) for part in value if part)
    return str(value)


def _frame_text(frame) -> list:
    text = getattr(frame, "text", None)
    if text is not None:
        return [str(item) for item in text]
    return []


def _read_own(file_path: Path) -> dict:
    """The "own" fields as {key: [values]}, only those the file carries."""
    suffix = file_path.suffix.lower()
    own = [field for field in FIELDS if field.backend == "own"]
    found: dict = {}
    if suffix in _VORBIS_SUFFIXES:
        import mutagen
        audio = mutagen.File(str(file_path))
        if audio is None or audio.tags is None:
            return {}
        for field in own:
            for name in field.vorbis:
                values = [str(v) for v in (audio.get(name) or []) if str(v)]
                if values:
                    found[field.key] = values
                    break
    elif suffix in _ID3_SUFFIXES:
        _container, id3 = _open_id3(file_path, create=False)
        if id3 is None:
            return {}
        for field in own:
            values = [text for key, frame in id3.items() if _id3_matches(key, field.id3)
                      for text in _frame_text(frame) if text]
            if values:
                found[field.key] = values
    elif suffix in _MP4_SUFFIXES:
        from mutagen.mp4 import MP4
        audio = MP4(str(file_path))
        for field in own:
            claims = {atom.lower() for atom in field.mp4}
            values = [text for key, raw in (audio.tags or {}).items() if key.lower() in claims
                      for text in (_mp4_text(item) for item in (raw if isinstance(raw, list) else [raw])) if text]
            if values:
                found[field.key] = values
    return found


def read_field_values(file_path: Path) -> dict:
    """Every field's current value as text, "" when the file does not carry it.

    Several values are joined with "; ". Never raises: a file we cannot read
    shows as a file with nothing in it.
    """
    values = {field.key: "" for field in FIELDS}
    if file_path.suffix.lower() not in SUPPORTED_SUFFIXES:
        return values
    try:
        for key, value in read_basic_tags(file_path).items():
            if key in values:
                values[key] = str(value or "")
    except Exception:
        pass
    try:
        id3 = file_path.suffix.lower() in _ID3_SUFFIXES
        for key, items in read_musicbrainz_tags(file_path).items():
            if key in values:
                if id3 and FIELD_BY_KEY[key].multi:
                    # ID3v2.3, which is what the writers save, has no list of values:
                    # several are one frame separated by a slash, IDs and ISRCs having none of their own.
                    items = [part.strip() for item in items for part in item.split("/") if part.strip()]
                values[key] = MULTI_SEPARATOR.join(items)
    except Exception:
        pass
    try:
        for key, items in _read_own(file_path).items():
            values[key] = MULTI_SEPARATOR.join(items)
    except Exception:
        pass
    return values


def _describe_other_value(frame) -> str:
    texts = _frame_text(frame)
    if texts:
        return MULTI_SEPARATOR.join(texts)
    data = getattr(frame, "data", None)
    if isinstance(data, (bytes, bytearray)):
        try:
            decoded = bytes(data).decode("utf-8")
            if decoded.isprintable() and len(decoded) <= 300:
                return decoded
        except UnicodeDecodeError:
            pass
        return f"({len(data)} bytes of binary data)"
    return "(not shown)"


def read_other_tags(file_path: Path) -> list:
    """Tags in the file that no field claims, as [{"key", "value"}], in file order.

    Pictures are left out (the cover is reported separately).
    """
    suffix = file_path.suffix.lower()
    other: list = []
    try:
        if suffix in _VORBIS_SUFFIXES:
            import mutagen
            audio = mutagen.File(str(file_path))
            claimed = {name.lower() for field in FIELDS for name in field.vorbis}
            claimed |= {"metadata_block_picture", "coverart", "coverartmime"}
            grouped: dict = {}
            for key, value in (audio.tags if audio is not None and audio.tags is not None else []):
                if key.lower() not in claimed:
                    grouped.setdefault(key.upper(), []).append(str(value))
            other = [{"key": key, "value": MULTI_SEPARATOR.join(values)} for key, values in grouped.items()]
        elif suffix in _ID3_SUFFIXES:
            _container, id3 = _open_id3(file_path, create=False)
            claims = tuple(claim for field in FIELDS for claim in field.id3)
            for key, frame in (id3.items() if id3 is not None else []):
                if frame.FrameID != "APIC" and not _id3_matches(key, claims):
                    other.append({"key": key, "value": _describe_other_value(frame)})
        elif suffix in _MP4_SUFFIXES:
            from mutagen.mp4 import MP4
            audio = MP4(str(file_path))
            claimed = {atom.lower() for field in FIELDS for atom in field.mp4} | {"covr"}
            for key, raw in (audio.tags or {}).items():
                if key.lower() in claimed:
                    continue
                items = raw if isinstance(raw, list) else [raw]
                other.append({"key": key, "value": MULTI_SEPARATOR.join(_mp4_text(item) for item in items)})
    except Exception:
        pass
    return other


def describe_tag_fields(file_path: Path) -> dict:
    """What the full tag editor opens with: every field, the unknown tags, and whether there is a cover."""
    values = read_field_values(file_path)
    editable = file_path.suffix.lower() in SUPPORTED_SUFFIXES
    try:
        cover = read_embedded_cover(file_path) is not None
    except Exception:
        cover = False
    return {
        "fields": [
            {"key": field.key, "label": field.label, "group": field.group, "value": values[field.key],
             "editable": editable, "multi": field.multi}
            for field in FIELDS
        ],
        "other": read_other_tags(file_path),
        "cover": cover,
    }


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def clean_changes(raw: dict) -> dict:
    """The editor's {key: text} edits, checked and tidied, or a TagFieldError saying what is wrong.

    An empty string means "remove this tag". Numbers must be whole and above zero.
    """
    cleaned: dict = {}
    for key, value in (raw or {}).items():
        if key not in FIELD_BY_KEY:
            raise TagFieldError(f"Unknown tag field: {key}")
        text = str(value if value is not None else "").replace("\x00", "").strip()
        if len(text) > MAX_VALUE_LENGTH:
            raise TagFieldError(f"{FIELD_BY_KEY[key].label} is too long")
        if key in NUMBER_FIELDS and text and not (text.isdigit() and 0 < int(text) < 10000):
            raise TagFieldError(f"{FIELD_BY_KEY[key].label} must be a whole number above zero")
        cleaned[key] = text
    return cleaned


def check_pairs(current: dict, changes: dict) -> None:
    """A track (or disc) number cannot exceed its total once the edits are applied."""
    merged = {**current, **changes}
    for number, total in (("tracknumber", "tracktotal"), ("discnumber", "disctotal")):
        if merged.get(number, "").isdigit() and merged.get(total, "").isdigit() \
                and int(merged[number]) > int(merged[total]):
            raise TagFieldError(f"{FIELD_BY_KEY[number].label} cannot be greater than {FIELD_BY_KEY[total].label.lower()}")


def _split(field: TagField, text: str) -> list:
    parts = text.split(";") if field.multi else [text]
    return [part.strip() for part in parts if part.strip()]


def _mp4_atom_keys(audio, atoms: tuple) -> list:
    wanted = {atom.lower() for atom in atoms}
    return [key for key in list((audio.tags or {}).keys()) if key.lower() in wanted]


def _write_own(file_path: Path, values: dict) -> None:
    """Set each {key: [values]} (an empty list removes the tag) for the "own" fields."""
    suffix = file_path.suffix.lower()
    if suffix in _VORBIS_SUFFIXES:
        import mutagen
        audio = mutagen.File(str(file_path))
        if audio is None:
            raise TagFieldError("The file's tags could not be opened")
        if audio.tags is None:
            audio.add_tags()
        for key, items in values.items():
            field = FIELD_BY_KEY[key]
            for name in field.vorbis:
                if name in audio:
                    del audio[name]
            if items:
                audio[field.vorbis[0]] = items
        audio.save()
    elif suffix in _ID3_SUFFIXES:
        from mutagen.id3 import COMM, TXXX, Frames
        container, id3 = _open_id3(file_path, create=True)
        for key, items in values.items():
            field = FIELD_BY_KEY[key]
            for frame_key in [k for k in id3.keys() if _id3_matches(k, field.id3)]:
                del id3[frame_key]
            if not items:
                continue
            claim = field.id3[0]
            if claim.startswith("TXXX:"):
                id3.add(TXXX(encoding=3, desc=claim[5:], text=items))
            elif claim == "COMM::":
                id3.add(COMM(encoding=3, lang="eng", desc="", text=items))
            else:
                id3.add(Frames[claim](encoding=3, text=items))
        if container is not None:
            container.save(v2_version=3)
        else:
            id3.save(str(file_path), v2_version=3)
    elif suffix in _MP4_SUFFIXES:
        from mutagen.mp4 import MP4
        audio = MP4(str(file_path))
        for key, items in values.items():
            field = FIELD_BY_KEY[key]
            for atom_key in _mp4_atom_keys(audio, field.mp4):
                del audio[atom_key]
            if not items:
                continue
            atom = field.mp4[0]
            if atom == "cpil":
                audio[atom] = items[0].lower() in ("1", "true", "yes")
            elif atom.startswith("----:"):
                audio[atom] = [item.encode("utf-8") for item in items]
            else:
                audio[atom] = items
        audio.save()
    else:
        raise TagFieldError("This file type has nowhere to keep these tags")


def write_tag_fields(file_path: Path, changes: dict) -> None:
    """Apply cleaned {key: text} edits: set the non-empty, remove the empty, touch nothing else.

    Raises TagFieldError when the file is not a type the writers can edit or a
    writer reports failure. Cover art is not a field and is never touched.
    """
    if not changes:
        return
    if file_path.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise TagFieldError("This file type has nowhere to keep these tags")

    def failed(what: str):
        return TagFieldError(f"The {what} tags could not be written")

    basic = {k: v for k, v in changes.items() if FIELD_BY_KEY[k].backend == "basic"}
    if basic and not write_basic_tags(
            file_path, {k: v for k, v in basic.items() if v}, clear=[k for k, v in basic.items() if not v]):
        raise failed("album")

    mb = {k: _split(FIELD_BY_KEY[k], v) for k, v in changes.items() if FIELD_BY_KEY[k].backend == "mb"}
    if mb and not write_musicbrainz_tags(
            file_path, {k: v for k, v in mb.items() if v}, clear=tuple(k for k, v in mb.items() if not v)):
        raise failed("MusicBrainz")

    own = {k: _split(FIELD_BY_KEY[k], v) for k, v in changes.items() if FIELD_BY_KEY[k].backend == "own"}
    if own:
        try:
            _write_own(file_path, own)
        except TagFieldError:
            raise
        except Exception as error:
            raise TagFieldError(f"The tags could not be written: {error}") from error
