"""
MusicGrabber - Apply a MusicBrainz release to an album folder

GitLab #114 part 3. Downloads have carried MusicBrainz IDs since 4.7.0, and an
album folder of older tracks deliberately keeps newcomers ID-less too, so that
one tagged track does not become an album of its own. This is the other half:
pick the release a folder is, see what would change, and tag the lot at once.
Or one file of it: a single lives in a folder of unrelated songs, so it is
tagged on its own, and only from a release it is actually on. Or several such
files picked together, each held to the same rule, so three singles from one
album cost one release lookup rather than three. The front cover can come
along too, or go.

A plan is worked out from the files and the release, shown, and worked out
again from scratch when applied, so nothing the browser sends back is trusted
as a description of what is on disk. Each field has one policy for the whole
folder: keep (never overwrite a value, but fill a blank), overwrite, or clear.

Changing an album or recording ID changes what Navidrome thinks the album or
track is, and play counts and stars can stay behind with the old one. So the
IDs default to keep, and replacing one that is already there has to be asked
for twice.
"""

import contextlib
import json
import unicodedata
import os
import tempfile
from pathlib import Path

from mutagen import File as MutagenFile

from core.utils import set_file_permissions
from metadata.mbtags import _find_track, release_tags, track_title_keys
from metadata.releases import video_or_surround_medium
from metadata.tags import (
    BASIC_TAGS, MB_ALL_TAGS, MB_ID_TAGS, read_artist_title, read_basic_tags, read_embedded_cover,
    read_musicbrainz_tags, write_basic_tags, write_cover, write_musicbrainz_tags,
)
from toolkit.matching import normalise_string

# Where both writers can put tags. webm and friends belong to yt-dlp.
WRITABLE_EXTENSIONS = (".flac", ".ogg", ".opus", ".mp3", ".aif", ".aiff", ".m4a", ".mp4")

# (key, label, group), in the order the preview shows them.
FIELDS = (
    ("album", "Album", "album"),
    ("albumartist", "Album artist", "album"),
    ("artist", "Artist", "album"),
    ("date", "Year", "album"),
    ("tracknumber", "Track number", "album"),
    ("tracktotal", "Track total", "album"),
    ("discnumber", "Disc number", "album"),
    ("disctotal", "Disc total", "album"),
    ("musicbrainz_albumid", "Album ID", "ids"),
    ("musicbrainz_releasegroupid", "Release group ID", "ids"),
    ("musicbrainz_albumartistid", "Album artist ID", "ids"),
    ("musicbrainz_trackid", "Recording ID", "ids"),
    ("musicbrainz_releasetrackid", "Release track ID", "ids"),
    ("musicbrainz_artistid", "Artist ID", "ids"),
    ("isrc", "ISRC", "ids"),
    ("label", "Label", "release"),
    ("catalognumber", "Catalogue number", "release"),
    ("barcode", "Barcode", "release"),
    ("releasecountry", "Country", "release"),
    ("releasestatus", "Release status", "release"),
    ("releasetype", "Release type", "release"),
    ("media", "Media", "release"),
    ("originaldate", "Original date", "release"),
    ("albumartistsort", "Album artist sort", "release"),
    ("artistsort", "Artist sort", "release"),
)
FIELD_KEYS = tuple(key for key, _label, _group in FIELDS)
POLICIES = ("keep", "overwrite", "clear")
COVER_CHOICES = ("keep", "replace", "remove")
# The fields Navidrome builds its album and track identity from.
_ID_KEYS = set(MB_ID_TAGS)
# Track-level: an unmatched file must not be given someone else's.
_TRACK_KEYS = {"artist", "tracknumber", "tracktotal", "discnumber", "musicbrainz_trackid",
               "musicbrainz_releasetrackid", "musicbrainz_artistid", "isrc", "media", "artistsort"}
_NUMBER_KEYS = {"tracknumber", "tracktotal", "discnumber", "disctotal"}


# The artist names a retag writes, when it writes one: as the release credits
# them, the artist's own MusicBrainz name, or their English (else Latin-script)
# alias. 竹内まりや, 竹内まりや, and Mariya Takeuchi, on Variety (GitLab #114).
NAME_CHOICES = ("credited", "musicbrainz", "alias")
# The names a file already has are usually the ones the rest of the library
# uses, so they stay unless asked; a blank one is filled.
_NAME_KEYS = {"albumartist", "artist"}


# These name the release itself, so they follow the one picked: a file with the
# US CD's details and the Russian CD's ID is still the Russian CD to everything
# that asks. Picking the release a file already names changes none of them.
_RELEASE_ID_KEYS = {"musicbrainz_albumid", "musicbrainz_releasegroupid", "musicbrainz_releasetrackid"}


def default_policy() -> dict:
    """The recording and artist IDs, the ISRC, and artist names keep what a file
    has and fill what it lacks; everything else follows the release."""
    return {key: ("keep" if key in _NAME_KEYS or (group == "ids" and key not in _RELEASE_ID_KEYS) else "overwrite")
            for key, _label, group in FIELDS}


def normalise_policy(policy: dict | None, base: dict | None = None) -> dict:
    """*base* (the saved defaults, else the built-in ones) with the caller's
    choices on top. ValueError for nonsense."""
    result = {**default_policy(), **(base or {})}
    for key, value in (policy or {}).items():
        if key not in result:
            raise ValueError(f"Unknown field: {key}")
        if value not in POLICIES:
            raise ValueError(f"Unknown policy for {key}: {value}")
        result[key] = value
    return result


def builtin_defaults() -> dict:
    return {"policy": default_policy(), "cover": "keep", "names": "credited"}


def parse_defaults(text: str | None, *, saved_in_app: bool = False) -> dict:
    """Saved defaults, from the setting or RETAG_DEFAULT_POLICY: one JSON object
    of field policies, with "cover" and "names" alongside if wanted, such as
    {"label": "keep", "cover": "replace", "names": "alias"}. Anything left out
    takes the built-in default. ValueError for anything else.

    *saved_in_app*: before 4.8.0 Save as default wrote out every field, so its
    Keep on a release ID was the built-in of the day and nobody's decision."""
    defaults = builtin_defaults()
    if not (text or "").strip():
        return defaults
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError("The saved retag defaults are not valid JSON")
    if not isinstance(data, dict):
        raise ValueError("The saved retag defaults should be a JSON object of field policies")
    data = dict(data)
    cover, names = data.pop("cover", "keep"), data.pop("names", "credited")
    if saved_in_app and data.keys() >= set(FIELD_KEYS):
        data = {k: v for k, v in data.items() if k not in _RELEASE_ID_KEYS or v != "keep"}
    if cover not in COVER_CHOICES:
        raise ValueError(f"Unknown cover choice: {cover}")
    if names not in NAME_CHOICES:
        raise ValueError(f"Unknown artist name choice: {names}")
    return {"policy": normalise_policy(data), "cover": cover, "names": names}


def dump_defaults(policy: dict | None, cover: str, names: str) -> str:
    """The setting's text for these choices, checked as parse_defaults checks it.
    Only what differs from the built-in defaults, so a saved field is a chosen one."""
    if cover not in COVER_CHOICES:
        raise ValueError(f"Unknown cover choice: {cover}")
    if names not in NAME_CHOICES:
        raise ValueError(f"Unknown artist name choice: {names}")
    builtin = default_policy()
    chosen = {key: value for key, value in normalise_policy(policy).items() if value != builtin[key]}
    return json.dumps({**chosen, "cover": cover, "names": names}, sort_keys=True)


def _latin(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    return bool(letters) and all(unicodedata.name(ch, "").startswith("LATIN") for ch in letters)


def _alias(artist: dict) -> str:
    """An English name for the artist, else a Latin-script one, else ""."""
    aliases = [a for a in artist.get("aliases") or [] if isinstance(a, dict) and (a.get("name") or "").strip()]
    for wanted in (lambda a: (a.get("locale") or "").startswith("en") and a.get("primary"),
                   lambda a: (a.get("locale") or "").startswith("en"),
                   lambda a: a.get("primary") and _latin(a["name"])):
        found = next((a for a in aliases if wanted(a)), None)
        if found:
            return found["name"].strip()
    name = (artist.get("name") or "").strip()
    return name if _latin(name) else ""


def _credit_name(credits, names: str = "credited") -> str:
    def one(credit: dict) -> str:
        artist = credit.get("artist") or {}
        credited = credit.get("name") or artist.get("name") or ""
        if names == "musicbrainz":
            return artist.get("name") or credited
        if names == "alias":
            return _alias(artist) or credited
        return credited
    return "".join(one(c) + (c.get("joinphrase") or "") for c in credits or [] if isinstance(c, dict)).strip()


def _medium_track_count(medium: dict) -> int:
    return int(medium.get("track-count") or len(medium.get("tracks") or []) or 0)


def release_summary(release: dict) -> dict:
    """What the picker and the preview say about a release."""
    media = release.get("media") or []
    labels = release.get("label-info") or []
    return {
        "release_mbid": release.get("id") or "",
        "release_group_mbid": (release.get("release-group") or {}).get("id") or "",
        "title": release.get("title") or "",
        "artist": _credit_name(release.get("artist-credit")),
        "date": release.get("date") or "",
        "country": release.get("country") or "",
        "status": release.get("status") or "",
        "disambiguation": release.get("disambiguation") or "",
        "formats": [m.get("format") or "" for m in media],
        "track_count": sum(_medium_track_count(m) for m in media) or int(release.get("track-count") or 0),
        # Without the DVD: what a folder of music files can be held against.
        "audio_track_count": sum(_medium_track_count(m) for m in media if not video_or_surround_medium(m)),
        "labels": list(dict.fromkeys((i.get("label") or {}).get("name") for i in labels
                                     if (i.get("label") or {}).get("name"))),
        "catalogue_numbers": list(dict.fromkeys(i.get("catalog-number") for i in labels if i.get("catalog-number"))),
    }


def _release_album_values(release: dict, track: dict | None, medium: dict | None,
                          names: str = "credited") -> dict:
    """Album, artists, year and positions, as the downloads write them: a
    four-digit year, and disc numbers only when there is more than one disc.
    The artists are named as *names* says."""
    media = release.get("media") or []
    date = (release.get("date") or "")[:4]
    values = {
        "album": release.get("title") or "",
        "albumartist": _credit_name(release.get("artist-credit"), names),
        "date": date if date.isdigit() else "",
    }
    if len(media) > 1:
        values["disctotal"] = str(len(media))
    if track and medium:
        credits = (track.get("artist-credit") or (track.get("recording") or {}).get("artist-credit")
                   or release.get("artist-credit"))
        values["artist"] = _credit_name(credits, names)
        values["tracknumber"] = str(track.get("position") or "")
        values["tracktotal"] = str(_medium_track_count(medium) or "")
        if len(media) > 1:
            values["discnumber"] = str(medium.get("position") or "")
    return {key: value for key, value in values.items() if value}


def _as_list(value) -> list[str]:
    values = value if isinstance(value, (list, tuple)) else [value]
    return [str(v).strip() for v in values if v not in (None, "") and str(v).strip()]


def _same(key: str, old: list[str], new: list[str]) -> bool:
    if key in _NUMBER_KEYS:
        try:
            return [int(v) for v in old] == [int(v) for v in new]
        except ValueError:
            pass
    if key == "date" and len(old) == 1 and len(new) == 1:
        # "2003-05-12" already says 2003; swapping it for "2003" only loses the day.
        return old[0][:4] == new[0][:4]
    return [v.casefold() for v in old] == [v.casefold() for v in new]


def _resolve(key: str, policy: str, old: list[str], new: list[str]) -> str:
    """What happens to one field of one file: same, keep, write, clear, or none."""
    if policy == "clear":
        return "clear" if old else "none"
    if not new:
        return "none" if not old else "keep"
    if old and _same(key, old, new):
        return "same"
    if old and policy == "keep":
        return "keep"
    return "write"


def _file_values(path: Path) -> tuple[dict, dict, str | None]:
    """(current values by field, as lists; the file's own position; its title)."""
    basic = read_basic_tags(path)
    mb = read_musicbrainz_tags(path)
    current = {key: _as_list(basic.get(key)) for key in BASIC_TAGS}
    current.update({key: _as_list(mb.get(key)) for key in MB_ALL_TAGS})
    _artist, title = read_artist_title(path)
    return current, basic, title


def _int_or_none(text) -> int | None:
    try:
        number = int(str(text).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _where(entries: list[tuple[dict, dict]]) -> str:
    return ", ".join(f"disc {(m.get('position') or 1)} track {t.get('position')}" for t, m in entries)


def _by_identity(release: dict, recording: str | None, title: str | None) -> tuple[list, list]:
    """(tracks carrying this recording, tracks of this title) on the release."""
    entries = [(track, medium) for medium in release.get("media") or [] for track in medium.get("tracks") or []]
    same = [(t, m) for t, m in entries if recording and (t.get("recording") or {}).get("id") == recording]
    wanted = normalise_string(title or "")
    named = [(t, m) for t, m in entries if wanted and wanted in track_title_keys(t)]
    return same, named


def _loose_track(release: dict, recording: str | None, title: str | None) -> tuple[dict | None, dict | None]:
    """A file from a folder of several albums: its track number belongs to some
    other release, so only the recording or a title found once will do."""
    same, named = _by_identity(release, recording, title)
    if same:
        return same[0] if len(same) == 1 else (None, None)
    return named[0] if len(named) == 1 else (None, None)


def _file_length(path: Path) -> float | None:
    """The file's playing time in seconds, or None if mutagen cannot tell."""
    with contextlib.suppress(Exception):
        audio = MutagenFile(path)
        if audio is not None and audio.info and audio.info.length:
            return float(audio.info.length)
    return None


def _track_choice(track: dict, medium: dict) -> dict:
    length = track.get("length") or (track.get("recording") or {}).get("length")
    return {
        "track_mbid": track.get("id"),
        "disc": medium.get("position") or 1,
        "position": track.get("position"),
        # As the release prints it, which is what the person is looking at.
        "title": track.get("title") or (track.get("recording") or {}).get("title") or "",
        "length": round(length / 1000, 1) if length else None,
    }


# How much nearer in length one candidate must be than the next before the
# length alone picks it. Remixes and album edits are often a second apart.
LENGTH_DECIDES = 2.0


def _guess_track(matches: list, own_disc: int | None, own_position: int | None,
                 length: float | None) -> tuple[int, str]:
    """(index of the likeliest match, why). The file's own disc and track
    number first, then the nearest length when it is clearly nearest; failing
    both, the nearest anyway (or the first), with no reason, so it gets asked."""
    if own_position:
        same_place = [i for i, (t, m) in enumerate(matches)
                      if (m.get("position") or 1) == (own_disc or 1) and t.get("position") == own_position]
        if len(same_place) == 1:
            return same_place[0], "position"
    lengths = [(t.get("length") or (t.get("recording") or {}).get("length")) for t, _m in matches]
    if length and all(lengths):
        gaps = sorted((abs(ms / 1000 - length), i) for i, ms in enumerate(lengths))
        return gaps[0][1], "length" if gaps[1][0] - gaps[0][0] >= LENGTH_DECIDES else ""
    return 0, ""


def _single_track(release: dict, recording: str | None, title: str | None, *, track_mbid: str | None = None,
                  disc: int | None = None, position: int | None = None, own_disc: int | None = None,
                  own_position: int | None = None, length: float | None = None) -> tuple[dict, dict, dict | None]:
    """(track, medium, choice) for one file on *release*, or ValueError saying why not.

    A single's own track number came from whatever release it was tagged from
    before, so it is no evidence of a place on this one: the recording ID is
    proof, then a title that only appears once. When the release has the file
    more than once (an original and a remix both called "Levitating"), the
    caller can say which by ID or by disc and position; until it does, the
    likeliest is picked and *choice* carries the candidates and why that one,
    so the person can be asked. *choice* is None when there was nothing to ask.
    """
    same, named = _by_identity(release, recording, title)
    matches = same or named
    if not matches:
        return _unmatched_track(release, title, track_mbid=track_mbid, disc=disc, position=position,
                                length=length)
    picked = None
    if track_mbid:
        picked = next((i for i, (t, _m) in enumerate(matches) if t.get("id") == track_mbid), None)
        if picked is None:
            raise ValueError("That release track does not match this file")
    elif position:
        picked = next((i for i, (t, m) in enumerate(matches)
                       if (m.get("position") or 1) == (disc or 1) and t.get("position") == position), None)
        if picked is None:
            raise ValueError(f"Disc {disc or 1}, track {position} does not match this file")
    if len(matches) == 1:
        return (*matches[0], None)
    basis = "chosen"
    if picked is None:
        picked, basis = _guess_track(matches, own_disc, own_position, length)
    track, medium = matches[picked]
    choice = {
        "options": [_track_choice(t, m) for t, m in matches],
        "track_mbid": track.get("id"),
        "basis": basis,
        "length": round(length, 1) if length else None,
        "same_recording": bool(same),
    }
    return track, medium, choice


def _unmatched_track(release: dict, title: str | None, *, track_mbid: str | None, disc: int | None,
                     position: int | None, length: float | None) -> tuple[dict | None, dict | None, dict]:
    """No track of the release goes by the file's title or recording: the whole
    tracklist is offered instead, and nothing is written until one is picked.
    A file called "Plastic Lov" is still Plastic Love; it just has to be told."""
    entries = [(t, m) for m in release.get("media") or [] for t in m.get("tracks") or []]
    if not entries:
        raise ValueError("That release lists no tracks")
    found = None
    if track_mbid:
        found = next(((t, m) for t, m in entries if t.get("id") == track_mbid), None)
        if not found:
            raise ValueError("That track isn't on this release")
    elif position:
        found = next(((t, m) for t, m in entries
                      if (m.get("position") or 1) == (disc or 1) and t.get("position") == position), None)
        if not found:
            raise ValueError(f"This release has no disc {disc or 1}, track {position}")
    track, medium = found or (None, None)
    choice = {
        "options": [_track_choice(t, m) for t, m in entries],
        "track_mbid": (track or {}).get("id"),
        "basis": "chosen" if track else "none",
        "length": round(length, 1) if length else None,
        "same_recording": False,
        "unmatched": True,
        "file_title": title or "",
    }
    return track, medium, choice


def _selected_track(release: dict, recording: str | None, title: str | None) -> tuple[dict | None, dict | None, str]:
    """(track, medium, "") for one of several picked files, or (None, None, why not).

    The single-file rule, without the follow-up question: a file that would
    need telling which of two tracks it is waits to be retagged on its own.
    """
    same, named = _by_identity(release, recording, title)
    matches = same or named
    if not matches:
        return None, None, "Not on this release"
    if len(matches) > 1:
        return None, None, (f"On this release {len(matches)} times ({_where(matches)}); "
                            "retag it on its own to say which")
    track, medium = matches[0]
    return track, medium, ""


def _cover_action(path: Path, choice: str, art: tuple | None) -> tuple[str, bool]:
    """(what happens to one file's picture, whether it has one now)."""
    existing = read_embedded_cover(path)
    if choice == "remove":
        return ("clear" if existing else "none"), bool(existing)
    if not art:
        return "keep", bool(existing)
    if existing and existing[0] == art[0]:
        return "same", True
    return "write", bool(existing)


def _is_mixed(album_names, album_ids) -> bool:
    """Whether the non-blank album names or release IDs disagree."""
    return (len({name.strip().casefold() for name in album_names if name.strip()}) > 1
            or len({mbid.strip().casefold() for mbid in album_ids if mbid.strip()}) > 1)


def build_plan(files: list[Path], release: dict, policy: dict | None = None, *, single: bool = False,
               selected: bool = False, track_mbid: str | None = None, disc: int | None = None,
               position: int | None = None, shared_folder: bool = False, cover: str = "keep",
               art: tuple[bytes, str, str] | None = None, names: str = "credited",
               base_policy: dict | None = None, recording_mbid: str | None = None) -> dict:
    """What applying *release* to these files would do, field by field.

    *files* are already vetted (inside the library, real files, not symlinks).
    *single* is one file on its own, which has to be on the release: ValueError
    if it is not, rather than an album it does not belong to. In a folder that
    holds more than one album, a file that matches nothing is left alone for the
    same reason, and track numbers are no evidence, since each came from some
    other release. *selected* is several files picked one by one: each must be
    on the release as a single must, and one that is not is left alone with
    the reason, while the rest go ahead. *cover* keeps, replaces (with *art*,
    (bytes, mime, source), when a cover was found), or removes the pictures of
    every file that is not left alone. *names* says how artist names are
    written (NAME_CHOICES), and *base_policy* is the saved defaults the
    caller's *policy* goes on top of. *recording_mbid*, single files only, is
    the recording the person says this is (a pasted recording link), in place
    of whatever the file carries. Keys beginning with an underscore are for
    apply_plan; public_plan drops them.
    """
    policy = normalise_policy(policy, base_policy)
    if cover not in COVER_CHOICES:
        raise ValueError(f"Unknown cover choice: {cover}")
    if names not in NAME_CHOICES:
        raise ValueError(f"Unknown artist name choice: {names}")
    summary = release_summary(release)
    if single and len(files) != 1:
        raise ValueError("A single-file retag takes exactly one file")
    entries = []
    track_choice = None
    for path in files:
        entry = {"name": path.name, "_path": path, "matched": False, "track": None,
                 "fields": {}, "replaces_ids": False, "changes": 0}
        if path.suffix.lower() not in WRITABLE_EXTENSIONS:
            if single:
                raise ValueError("That file is in a format that cannot be tagged here")
            entry["unsupported"] = True
            if selected:
                entry["reason"] = "In a format that cannot be tagged here"
            entries.append(entry)
            continue
        current, basic, title = _file_values(path)
        entry.update(_current=current, _basic=basic, _title=title)
        entries.append(entry)
    usable = [e for e in entries if not e.get("unsupported")]
    mixed = not single and not selected and (shared_folder or _is_mixed(
        (name for e in usable for name in e["_current"]["album"]),
        (mbid for e in usable for mbid in e["_current"]["musicbrainz_albumid"]),
    ))
    for entry in usable:
        current, basic, title = entry["_current"], entry.pop("_basic"), entry["_title"]
        recording = (current.get("musicbrainz_trackid") or [None])[0]
        if single and recording_mbid:
            recording = recording_mbid
        if single:
            track, medium, track_choice = _single_track(
                release, recording, title, track_mbid=track_mbid, disc=disc, position=position,
                own_disc=_int_or_none(basic.get("discnumber")), own_position=_int_or_none(basic.get("tracknumber")),
                length=_file_length(entry["_path"]))
        elif selected:
            track, medium, reason = _selected_track(release, recording, title)
            if reason:
                entry["reason"] = reason
        elif mixed:
            track, medium = _loose_track(release, recording, title)
        else:
            track, medium = _find_track(release, recording, title, _int_or_none(basic.get("tracknumber")),
                                        _int_or_none(basic.get("discnumber")))
        entry.update(_track=track, _medium=medium)

    # Two files claiming one track on the release: neither can be trusted with
    # that track's IDs, so both are treated as unmatched.
    claimed: dict[str, int] = {}
    for entry in entries:
        if entry.get("_track"):
            claimed[entry["_track"].get("id")] = claimed.get(entry["_track"].get("id"), 0) + 1
    clashes = 0
    for entry in entries:
        track = entry.get("_track")
        if track and claimed.get(track.get("id"), 0) > 1:
            entry["_track"] = entry["_medium"] = None
            entry["clash"] = True
            if selected:
                entry["reason"] = "Another selected file matched the same track"
            clashes += 1

    skipped = 0
    for entry in entries:
        if entry.get("unsupported"):
            continue
        track, medium, current = entry["_track"], entry["_medium"], entry["_current"]
        if (mixed or selected) and not track:
            # Not on this release, in a folder of several albums or among
            # files picked one by one: whichever album it is, it is not this one.
            entry.update(skipped=True, _mb_write={}, _mb_clear=[], _basic_write={}, _basic_clear=[])
            skipped += 1
            continue
        if single and not track:
            # Nothing on the release goes by its name: it waits for the person
            # to say which track it is, rather than taking album details alone.
            entry.update(skipped=True, reason="Pick which track this is", _mb_write={}, _mb_clear=[],
                         _basic_write={}, _basic_clear=[])
            continue
        recording = (track or {}).get("recording") or {}
        if track:
            entry["matched"] = True
            entry["track"] = {
                "disc": (medium or {}).get("position") or 1,
                "position": track.get("position"),
                # As the release prints it, like the track picker.
                "title": track.get("title") or recording.get("title") or "",
            }
        isrc = (current.get("isrc") or [None])[0] if track else None
        new = {key: _as_list(value) for key, value in release_tags(
            release, recording_mbid=recording.get("id") if track else None, isrc=isrc,
            track_number=track.get("position") if track else None,
            disc_number=(medium or {}).get("position") if track else None,
            full=True, found=(track, medium) if track else None,
        ).items()}
        new.update({key: _as_list(value) for key, value in _release_album_values(release, track, medium, names).items()})
        if not track:
            # Album-level fields only: enough to keep the album in one piece,
            # nothing that claims to know which recording this is.
            new = {key: value for key, value in new.items() if key not in _TRACK_KEYS}

        # A bonus track moves to the new release with its album, and the old
        # release's track ID does not come with it.
        old_album_id = current.get("musicbrainz_albumid") or []
        left_behind = (not track and old_album_id and policy["musicbrainz_albumid"] == "overwrite"
                       and not _same("musicbrainz_albumid", old_album_id, new.get("musicbrainz_albumid") or []))
        mb_write, mb_clear, basic_write, basic_clear = {}, [], {}, []
        for key in FIELD_KEYS:
            old, proposed = current.get(key) or [], new.get(key) or []
            action = _resolve(key, policy[key], old, proposed)
            if left_behind and old and key == "musicbrainz_releasetrackid" and policy[key] == "overwrite":
                action = "clear"
            if old or proposed:
                entry["fields"][key] = {"old": "; ".join(old), "new": "; ".join(proposed), "action": action}
            if action in ("write", "clear") and old and key in _ID_KEYS:
                entry["replaces_ids"] = True
            is_basic = key in BASIC_TAGS
            if action == "write":
                (basic_write if is_basic else mb_write)[key] = proposed[0] if is_basic else proposed
            elif action == "clear":
                (basic_clear if is_basic else mb_clear).append(key)
        entry.update(_mb_write=mb_write, _mb_clear=mb_clear, _basic_write=basic_write, _basic_clear=basic_clear)
        entry["changes"] = len(mb_write) + len(mb_clear) + len(basic_write) + len(basic_clear)
        if cover != "keep":
            action, had = _cover_action(entry["_path"], cover, art)
            entry["cover"] = {"action": action, "had": had}
            entry["_cover"] = action
            entry["changes"] += action in ("write", "clear")

    return {
        "release": summary,
        "policy": policy,
        "fields": [{"key": key, "label": label, "group": group} for key, label, group in FIELDS],
        "files": entries,
        "warnings": _warnings(entries, summary, clashes, skipped, single=single, mixed=mixed,
                              selected=selected, cover=cover, cover_found=bool(art)),
        "single": single,
        "track_choice": track_choice,
        "selected": selected,
        "mixed": mixed,
        "cover": {"choice": cover, "found": bool(art), "source": art[2] if art else ""},
        "names": names,
        "_art": (art[0], art[1]) if art else None,
        "replaces_ids": sum(1 for e in entries if e["replaces_ids"]),
        "changes": sum(1 for e in entries if e["changes"]),
    }


def _final_album_id(entry: dict) -> str:
    field = entry["fields"].get("musicbrainz_albumid") or {}
    if field.get("action") == "write":
        return field.get("new") or ""
    if field.get("action") == "clear":
        return ""
    return field.get("old") or ""


def _warnings(entries: list[dict], summary: dict, clashes: int, skipped: int = 0, *,
              single: bool = False, mixed: bool = False, selected: bool = False,
              cover: str = "keep", cover_found: bool = False) -> list[str]:
    warnings = []
    usable = [e for e in entries if not e.get("unsupported")]
    unsupported = len(entries) - len(usable)
    if unsupported:
        warnings.append(f"{unsupported} file(s) are in a format that cannot be tagged here and will be left alone.")
    if selected and skipped:
        rest = sum(1 for e in usable if not e.get("skipped"))
        warnings.append(f"{skipped} of the selected files cannot be matched to one track on this release and will "
                        "be left alone; each one says why." + (" The rest go ahead." if rest else ""))
    if cover == "replace" and not cover_found:
        warnings.append("No cover was found for this release, so the files keep the pictures they have.")
    # One file of a shared folder, or files picked one by one: the folder's
    # shape says nothing about them.
    if not single and not selected:
        tracks = summary["audio_track_count"] or summary["track_count"]
        if not mixed and tracks and len(usable) not in (tracks, summary["track_count"]):
            warnings.append(f"The folder has {len(usable)} track(s) and this release has {tracks}. "
                            "Check it is the right pressing.")
        if skipped:
            warnings.append(f"{skipped} file(s) in this shared folder do not match the release and will be left "
                            "alone. Retag them one file at a time.")
        unmatched = sum(1 for e in usable if not e["matched"] and not e.get("skipped"))
        if unmatched:
            warnings.append(f"{unmatched} file(s) could not be matched to a track on this release. They get the "
                            "album's details and IDs but no track numbers or track IDs.")
        if clashes:
            warnings.append(f"{clashes} file(s) matched a track another file also matched, so none of them are "
                            "treated as that track. Duplicate copies in the folder are the usual cause.")
        if not mixed and len({_final_album_id(e) for e in usable}) > 1:
            warnings.append("Afterwards the tracks would still carry different album IDs, which music servers show "
                            "as separate albums. Set Album ID to overwrite to put them back together.")
    staying = sum(1 for e in usable if (e["fields"].get("musicbrainz_albumid") or {}).get("action") == "keep")
    if staying:
        warnings.append(f"{staying} file(s) will keep their old release ID, because Album ID is set to Keep, so "
                        "MusicGrabber and your music server will still take them for the old release. Set Album ID, "
                        "Release group ID, and Release track ID to Overwrite to change that.")
    replacing = sum(1 for e in usable if e["replaces_ids"])
    if replacing:
        warnings.append(f"{replacing} file(s) already carry MusicBrainz IDs this would replace or remove. Navidrome "
                        "identifies albums and tracks by them, so play counts and stars may not follow.")
    return warnings


def public_plan(plan: dict) -> dict:
    """The plan without the parts meant only for apply_plan."""
    return {**{k: v for k, v in plan.items() if not k.startswith("_")},
            "files": [{k: v for k, v in e.items() if not k.startswith("_")} for e in plan["files"]]}


def apply_plan(plan: dict) -> dict:
    """Write what the plan says.

    Returns {written: [paths], failed: [names], unchanged: n, skipped: [{name, reason}]}.
    Each file stands alone: one that fails is reported, and the others still go.
    """
    written, failed, unchanged, skipped = [], [], 0, []
    for entry in plan["files"]:
        if entry.get("skipped") or (entry.get("unsupported") and plan.get("selected")):
            skipped.append({"name": entry["name"], "reason": entry.get("reason") or "Not on this release"})
            continue
        if not entry.get("changes"):
            unchanged += 1
            continue
        path = entry["_path"]
        ok = True
        if entry["_mb_write"] or entry["_mb_clear"]:
            ok = write_musicbrainz_tags(path, entry["_mb_write"], clear=entry["_mb_clear"]) and ok
        if entry["_basic_write"] or entry["_basic_clear"]:
            ok = write_basic_tags(path, entry["_basic_write"], clear=entry["_basic_clear"]) and ok
        if entry.get("_cover") in ("write", "clear"):
            ok = write_cover(path, plan["_art"] if entry["_cover"] == "write" else None) and ok
        (written if ok else failed).append(path if ok else entry["name"])
    return {"written": written, "failed": failed, "unchanged": unchanged, "skipped": skipped}


def update_albuminfo(folder: Path, release: dict) -> bool:
    """Point an existing .albuminfo at the release now on the tracks.

    Only one that is already there: a folder Lidarr or a person made has none,
    and the picker copes without. Atomic like the original, so a crash leaves
    the old sidecar rather than half a new one.
    """
    path = folder / ".albuminfo"
    if path.is_symlink() or not path.is_file():
        return False
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(info, dict):
            return False
    except (OSError, ValueError):
        return False
    info["release_mbid"] = release.get("id") or info.get("release_mbid")
    info["release_group_mbid"] = (release.get("release-group") or {}).get("id") or info.get("release_group_mbid")
    year = (release.get("date") or "")[:4]
    if year.isdigit():
        info["year"] = int(year) if isinstance(info.get("year"), int) else year
    tmp_fd, tmp_path = tempfile.mkstemp(dir=folder, suffix=".albuminfo.tmp")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(info, indent=2))
        Path(tmp_path).replace(path)
        set_file_permissions(path)
        return True
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        return False


def folder_summary(files: list[Path], folder: Path, *, shared_folder: bool = False) -> dict:
    """What the folder says about itself, to pre-fill the release picker."""
    album_ids: dict[str, int] = {}
    albums, artists = {}, {}
    rows = []
    for path in files:
        if path.suffix.lower() not in WRITABLE_EXTENSIONS:
            rows.append({"name": path.name, "title": "", "artist": "", "album": "", "unsupported": True})
            continue
        mb = read_musicbrainz_tags(path)
        for album_id in mb.get("musicbrainz_albumid") or []:
            album_ids[album_id] = album_ids.get(album_id, 0) + 1
        basic = read_basic_tags(path)
        if basic["album"]:
            albums[basic["album"]] = albums.get(basic["album"], 0) + 1
        track_artist, title = read_artist_title(path)
        artist = basic["albumartist"] or (track_artist or "")
        if artist:
            artists[artist] = artists.get(artist, 0) + 1
        rows.append({"name": path.name, "title": title or "", "artist": track_artist or basic["albumartist"] or "",
                     "album": basic["album"]})
    albuminfo_release = ""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        info_path = folder / ".albuminfo"
        if info_path.is_file() and not info_path.is_symlink():
            albuminfo_release = (json.loads(info_path.read_text(encoding="utf-8")).get("release_mbid") or "").strip()

    def most(counts: dict) -> str:
        return max(counts, key=counts.get) if counts else ""

    return {
        "track_count": len(files),
        "album": most(albums) or folder.name,
        "artist": most(artists) or folder.parent.name,
        "album_ids": album_ids,
        "albuminfo_release_mbid": albuminfo_release,
        # The tracks win over the sidecar: they are what the music server reads.
        "suggested_release_mbid": most(album_ids) or albuminfo_release,
        "files": rows,
        # Singles/{Artist} and friends: offered one file at a time, never the lot.
        "mixed": shared_folder or _is_mixed(albums, album_ids),
    }


def file_summary(path: Path) -> dict:
    """What one file says about itself, to pre-fill the recording lookup."""
    basic = read_basic_tags(path)
    mb = read_musicbrainz_tags(path) if path.suffix.lower() in WRITABLE_EXTENSIONS else {}
    artist, title = read_artist_title(path)
    album_id = (mb.get("musicbrainz_albumid") or [""])[0]
    return {
        "name": path.name,
        "title": title or path.stem,
        "artist": artist or basic["albumartist"] or path.parent.name,
        "album": basic["album"],
        "recording_mbid": (mb.get("musicbrainz_trackid") or [""])[0],
        "isrc": (mb.get("isrc") or [""])[0],
        "album_id": album_id,
        "suggested_release_mbid": album_id,
        "writable": path.suffix.lower() in WRITABLE_EXTENSIONS,
    }


# Studio albums first, compilations last: someone retagging a single nearly
# always wants the album it came from, not the 2004 Now That's What I Call.
_TYPE_ORDER = {"Album": 0, "EP": 1, "Single": 2}


def _group_rank(group: dict) -> tuple:
    primary = group.get("primary_type") or ""
    rank = _TYPE_ORDER.get(primary, 3)
    if group.get("secondary_types"):
        rank = 4  # compilation, live, soundtrack, remix: still offered, just later
    return rank, group.get("first_release_date") or "9999", group.get("title") or ""


def group_recording_releases(recording: dict) -> list[dict]:
    """The releases a recording appears on, grouped by release group, albums first.

    *recording* is MusicBrainz's recording with its releases attached. Each
    group carries its releases in release_summary's shape, oldest first; the
    pressings list fills in the details once a group is picked.
    """
    groups: dict[str, dict] = {}
    for release in recording.get("releases") or []:
        group = release.get("release-group") or {}
        key = group.get("id") or release.get("id")
        if not key:
            continue
        entry = groups.setdefault(key, {
            "release_group_mbid": group.get("id") or "",
            "title": group.get("title") or release.get("title") or "",
            "artist": _credit_name(group.get("artist-credit") or release.get("artist-credit")
                                   or recording.get("artist-credit")),
            "primary_type": group.get("primary-type") or "",
            "secondary_types": list(group.get("secondary-types") or []),
            "first_release_date": group.get("first-release-date") or "",
            "releases": [],
        })
        entry["releases"].append(release_summary(release))
    for entry in groups.values():
        entry["releases"].sort(key=lambda r: r["date"] or "9999")
        if not entry["first_release_date"] and entry["releases"]:
            entry["first_release_date"] = entry["releases"][0]["date"]
    return sorted(groups.values(), key=_group_rank)
