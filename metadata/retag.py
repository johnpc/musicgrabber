"""
MusicGrabber - Apply a MusicBrainz release to an album folder

GitLab #114 part 3. Downloads have carried MusicBrainz IDs since 4.6.2, and an
album folder of older tracks deliberately keeps newcomers ID-less too, so that
one tagged track does not become an album of its own. This is the other half:
pick the release a folder is, see what would change, and tag the lot at once.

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
import os
import tempfile
from pathlib import Path

from core.utils import set_file_permissions
from metadata.mbtags import _find_track, release_tags
from metadata.tags import (
    BASIC_TAGS, MB_ALL_TAGS, MB_ID_TAGS, read_artist_title, read_basic_tags, read_musicbrainz_tags,
    write_basic_tags, write_musicbrainz_tags,
)

# Where both writers can put tags. webm and friends belong to yt-dlp.
WRITABLE_EXTENSIONS = (".flac", ".ogg", ".opus", ".mp3", ".aif", ".aiff", ".m4a", ".mp4")

# (key, label, group), in the order the preview shows them.
FIELDS = (
    ("album", "Album", "album"),
    ("albumartist", "Album artist", "album"),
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
# The fields Navidrome builds its album and track identity from.
_ID_KEYS = set(MB_ID_TAGS)
# Track-level: an unmatched file must not be given someone else's.
_TRACK_KEYS = {"tracknumber", "tracktotal", "discnumber", "musicbrainz_trackid",
               "musicbrainz_releasetrackid", "musicbrainz_artistid", "isrc", "media", "artistsort"}
_NUMBER_KEYS = {"tracknumber", "tracktotal", "discnumber", "disctotal"}


def default_policy() -> dict:
    """IDs keep what a file has and fill what it lacks; everything else follows the release."""
    return {key: ("keep" if group == "ids" else "overwrite") for key, _label, group in FIELDS}


def normalise_policy(policy: dict | None) -> dict:
    """The default policy with the caller's choices on top. ValueError for nonsense."""
    result = default_policy()
    for key, value in (policy or {}).items():
        if key not in result:
            raise ValueError(f"Unknown field: {key}")
        if value not in POLICIES:
            raise ValueError(f"Unknown policy for {key}: {value}")
        result[key] = value
    return result


def _credit_name(credits) -> str:
    return "".join(
        (c.get("name") or (c.get("artist") or {}).get("name") or "") + (c.get("joinphrase") or "")
        for c in credits or [] if isinstance(c, dict)
    ).strip()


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
        "labels": list(dict.fromkeys((i.get("label") or {}).get("name") for i in labels
                                     if (i.get("label") or {}).get("name"))),
        "catalogue_numbers": list(dict.fromkeys(i.get("catalog-number") for i in labels if i.get("catalog-number"))),
    }


def _release_album_values(release: dict, track: dict | None, medium: dict | None) -> dict:
    """Album, album artist, year and positions, as the downloads write them: a
    four-digit year, and disc numbers only when there is more than one disc."""
    media = release.get("media") or []
    date = (release.get("date") or "")[:4]
    values = {
        "album": release.get("title") or "",
        "albumartist": _credit_name(release.get("artist-credit")),
        "date": date if date.isdigit() else "",
    }
    if len(media) > 1:
        values["disctotal"] = str(len(media))
    if track and medium:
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


def build_plan(files: list[Path], release: dict, policy: dict | None = None) -> dict:
    """What applying *release* to these files would do, field by field.

    *files* are already vetted (inside the library, real files, not symlinks).
    Keys beginning with an underscore are for apply_plan; public_plan drops them.
    """
    policy = normalise_policy(policy)
    summary = release_summary(release)
    entries = []
    for path in files:
        entry = {"name": path.name, "_path": path, "matched": False, "track": None,
                 "fields": {}, "replaces_ids": False, "changes": 0}
        if path.suffix.lower() not in WRITABLE_EXTENSIONS:
            entry["unsupported"] = True
            entries.append(entry)
            continue
        current, basic, title = _file_values(path)
        recording = (current.get("musicbrainz_trackid") or [None])[0]
        track, medium = _find_track(release, recording, title,
                                    _int_or_none(basic.get("tracknumber")), _int_or_none(basic.get("discnumber")))
        entry.update(_current=current, _track=track, _medium=medium, _title=title)
        entries.append(entry)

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
            clashes += 1

    for entry in entries:
        if entry.get("unsupported"):
            continue
        track, medium, current = entry["_track"], entry["_medium"], entry["_current"]
        recording = (track or {}).get("recording") or {}
        if track:
            entry["matched"] = True
            entry["track"] = {
                "disc": (medium or {}).get("position") or 1,
                "position": track.get("position"),
                "title": recording.get("title") or track.get("title") or "",
            }
        isrc = (current.get("isrc") or [None])[0] if track else None
        new = {key: _as_list(value) for key, value in release_tags(
            release, recording_mbid=recording.get("id") if track else None, isrc=isrc,
            track_number=track.get("position") if track else None,
            disc_number=(medium or {}).get("position") if track else None,
            full=True,
        ).items()}
        new.update({key: _as_list(value) for key, value in _release_album_values(release, track, medium).items()})
        if not track:
            # Album-level fields only: enough to keep the album in one piece,
            # nothing that claims to know which recording this is.
            new = {key: value for key, value in new.items() if key not in _TRACK_KEYS}

        mb_write, mb_clear, basic_write, basic_clear = {}, [], {}, []
        for key in FIELD_KEYS:
            old, proposed = current.get(key) or [], new.get(key) or []
            action = _resolve(key, policy[key], old, proposed)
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

    return {
        "release": summary,
        "policy": policy,
        "fields": [{"key": key, "label": label, "group": group} for key, label, group in FIELDS],
        "files": entries,
        "warnings": _warnings(entries, summary, clashes),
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


def _warnings(entries: list[dict], summary: dict, clashes: int) -> list[str]:
    warnings = []
    usable = [e for e in entries if not e.get("unsupported")]
    unsupported = len(entries) - len(usable)
    if unsupported:
        warnings.append(f"{unsupported} file(s) are in a format that cannot be tagged here and will be left alone.")
    if summary["track_count"] and len(usable) != summary["track_count"]:
        warnings.append(f"The folder has {len(usable)} track(s) and this release has {summary['track_count']}. "
                        "Check it is the right pressing.")
    unmatched = sum(1 for e in usable if not e["matched"])
    if unmatched:
        warnings.append(f"{unmatched} file(s) could not be matched to a track on this release. They get the album's "
                        "details and IDs but no track numbers or track IDs.")
    if clashes:
        warnings.append(f"{clashes} file(s) matched a track another file also matched, so none of them are treated as "
                        "that track. Duplicate copies in the folder are the usual cause.")
    if len({_final_album_id(e) for e in usable}) > 1:
        warnings.append("Afterwards the tracks would still carry different album IDs, which music servers show as "
                        "separate albums. Set Album ID to overwrite to put them back together.")
    replacing = sum(1 for e in usable if e["replaces_ids"])
    if replacing:
        warnings.append(f"{replacing} file(s) already carry MusicBrainz IDs this would replace or remove. Navidrome "
                        "identifies albums and tracks by them, so play counts and stars may not follow.")
    return warnings


def public_plan(plan: dict) -> dict:
    """The plan without the parts meant only for apply_plan."""
    return {**plan, "files": [{k: v for k, v in e.items() if not k.startswith("_")} for e in plan["files"]]}


def apply_plan(plan: dict) -> dict:
    """Write what the plan says. Returns {written: [paths], failed: [names], unchanged: n}."""
    written, failed, unchanged = [], [], 0
    for entry in plan["files"]:
        if not entry.get("changes"):
            unchanged += 1
            continue
        path = entry["_path"]
        ok = True
        if entry["_mb_write"] or entry["_mb_clear"]:
            ok = write_musicbrainz_tags(path, entry["_mb_write"], clear=entry["_mb_clear"]) and ok
        if entry["_basic_write"] or entry["_basic_clear"]:
            ok = write_basic_tags(path, entry["_basic_write"], clear=entry["_basic_clear"]) and ok
        (written if ok else failed).append(path if ok else entry["name"])
    return {"written": written, "failed": failed, "unchanged": unchanged}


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


def folder_summary(files: list[Path], folder: Path) -> dict:
    """What the folder says about itself, to pre-fill the release picker."""
    album_ids: dict[str, int] = {}
    albums, artists = {}, {}
    for path in files:
        if path.suffix.lower() not in WRITABLE_EXTENSIONS:
            continue
        mb = read_musicbrainz_tags(path)
        for album_id in mb.get("musicbrainz_albumid") or []:
            album_ids[album_id] = album_ids.get(album_id, 0) + 1
        basic = read_basic_tags(path)
        if basic["album"]:
            albums[basic["album"]] = albums.get(basic["album"], 0) + 1
        artist = basic["albumartist"] or (read_artist_title(path)[0] or "")
        if artist:
            artists[artist] = artists.get(artist, 0) + 1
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
    }
