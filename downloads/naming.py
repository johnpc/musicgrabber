"""
MusicGrabber - File and folder names

What a downloaded track is called and which folder it lives in: filename stems,
track-number prefixes, album folder names and the .albuminfo identity that tells
two albums with the same name apart.
"""

import json
import os
import re
import tempfile
import unicodedata
from collections import Counter
from pathlib import Path

from core.settings import get_setting_bool
from core.utils import clean_title, sanitize_filename, cap_filename_stem, set_file_permissions
from downloads import name_templates
from toolkit.matching import words_only
from metadata.releases import fetch_album_release, release_group_of
from metadata.tags import read_existing_track_number


def _normalise_album_match_text(text: str) -> str:
    """Normalise track titles for album-track matching."""
    t = clean_title(text or "")
    t = t.replace("’", "'").replace("‘", "'").replace("`", "'")
    t = unicodedata.normalize("NFKD", t)
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    t = re.sub(r"\b(?:feat\.?|ft\.?|featuring)\b.*$", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*[\(\[].*?[\)\]]", "", t)
    return words_only(t.lower())


def _safe_sanitized_title(title: str, fallback: str) -> str:
    """Return a filesystem-safe non-empty title for output templates/lookup."""
    cleaned = sanitize_filename(title or "")
    if cleaned:
        return cleaned
    fallback_cleaned = sanitize_filename(fallback or "")
    return fallback_cleaned or "Unknown Title"


def _output_stem(artist: str, title: str, fallback: str, user_id: str | None = None) -> str:
    """Return the output filename stem for a track.

    In flat (no-artist-subfolder) mode: 'Artist - Title'
    In organised mode: 'Title'

    The artist prefix in flat mode saves you from a directory full of files
    called 'Track 1.flac' with no idea who they belong to.
    """
    safe_title = _safe_sanitized_title(title, fallback)
    if not get_setting_bool("organise_by_artist", True, user_id=user_id):
        safe_artist = sanitize_filename(artist or "") or "Unknown Artist"
        return cap_filename_stem(f"{safe_artist} - {safe_title}")
    return cap_filename_stem(safe_title)


def _playlist_stem(artist: str, title: str, fallback: str) -> str:
    """Return 'Artist - Title' filename stem for tracks inside a playlist folder.

    Always flat  -  no organise_by_artist logic needed since the playlist folder
    itself provides the organisational context.
    """
    safe_artist = sanitize_filename(artist or "") or "Unknown Artist"
    safe_title = _safe_sanitized_title(title, fallback)
    return cap_filename_stem(f"{safe_artist} - {safe_title}")


def _numbered_output_stem(
    artist: str,
    title: str,
    fallback: str,
    track_number: int | None,
    track_total: int | None = None,
    user_id: str | None = None,
    playlist_routed: bool = False,
    disc_number: int | None = None,
    disc_total: int | None = None,
) -> str | None:
    """Return the final filename stem when track-number filenames are enabled."""
    if not track_number:
        return None
    try:
        track_number = int(track_number)
    except (TypeError, ValueError):
        return None
    if track_number <= 0:
        return None

    # Pad to the album's own width (so a 120-track box set gets "007", not "07"
    # squeezed in among "112"), falling back to the everyday two digits so
    # "01 - Track" sorts before "10 - Track" like a filesystem expects.
    try:
        track_total = int(track_total) if track_total else None
    except (TypeError, ValueError):
        track_total = None
    pad_width = max(2, len(str(track_total))) if track_total else 2

    safe_title = _safe_sanitized_title(title, fallback)
    numbered_title = f"{track_number:0{pad_width}d} - {safe_title}"
    if disc_number and (disc_total or 1) > 1:
        numbered_title = f"{disc_number:02d}-{numbered_title}"
    if playlist_routed or not get_setting_bool("organise_by_artist", True, user_id=user_id):
        safe_artist = sanitize_filename(artist or "") or "Unknown Artist"
        return cap_filename_stem(f"{safe_artist} - {numbered_title}")
    return cap_filename_stem(numbered_title)


def album_folder_name(album: str, year: str | None, user_id: str | None = None,
                      album_artist: str | None = None, with_year: bool = False) -> str:
    """Folder name for a new album, from the albums naming template.

    The default template gives "Album", or "Album (2004)" with the old Year on
    Album Folders toggle on, since Lidarr's layout carries the year and without
    it a library Lidarr organised grows a second, yearless copy of every album.
    *with_year* is for an album whose name a different album already holds:
    it gets its year whatever the template says.
    """
    template = name_templates.albums_template(user_id)
    year = str(year or "").strip()[:4]
    year = year if len(year) == 4 and year.isdigit() else ""
    name = name_templates.album_folder(template, {"album": album, "album artist": album_artist, "year": year})
    if with_year and year and not name_templates.uses(template.split("/", 1)[0], "year"):
        name = f"{name} ({year})"
    return name


def album_folder_identity(folder: Path) -> str | None:
    """The release group (the album, any pressing) a folder holds, or None if unknown.

    Read from the .albuminfo sidecar album downloads leave behind. Sidecars from
    before v4.4.0 only name the pressing, so the group is looked up once and
    written back. Folders we never wrote (Lidarr's, hand-made ones) have no
    sidecar and no identity, and get matched by name as they always were.
    """
    info_path = folder / ".albuminfo"
    if info_path.is_symlink() or not info_path.is_file():
        return None
    try:
        info = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    group = (info.get("release_group_mbid") or "").strip()
    if group:
        return group
    group = release_group_of(info.get("release_mbid") or "")
    if not group:
        return None
    info["release_group_mbid"] = group
    try:
        tmp_fd, tmp_path = tempfile.mkstemp(dir=folder, suffix=".albuminfo.tmp")
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(info, ensure_ascii=False, indent=2))
        Path(tmp_path).replace(info_path)
        set_file_permissions(info_path)
    except OSError as exc:
        # Unwritable is fine; we just ask MusicBrainz again next time.
        print(f"Could not record the release group in {info_path}: {exc}")
    return group


def is_other_album(folder: Path, release_group_mbid: str | None) -> bool:
    """True when the folder demonstrably holds a different album from this one.

    Unknown on either side is not a difference: no identity means falling back
    to the name match, which is what kept Lidarr's folders reusable.
    """
    if not release_group_mbid:
        return False
    identity = album_folder_identity(folder)
    return bool(identity and identity != release_group_mbid)


def existing_album_folder(artist_dir: Path, album: str,
                          release_group_mbid: str | None = None, *, year: str | None = None,
                          album_artist: str | None = None, user_id: str | None = None) -> Path | None:
    """An album folder already in artist_dir, by today's template or yesterday's names.

    The name the albums template gives it first, then the plain name, then any
    "(Year)" version, so changing the template or the year setting keeps using
    the folder you already have rather than starting a twin beside it. A folder
    whose sidecar says it holds a different album with the same name (Weezer's
    Blue and Green albums are both just "Weezer") is passed over.
    """
    name = sanitize_filename(album)
    if not artist_dir.is_dir():
        return None
    templated = artist_dir / album_folder_name(album, year, user_id=user_id, album_artist=album_artist)
    plain = artist_dir / name
    with_year = re.compile(rf"^{re.escape(name)} \(\d{{4}}\)$")
    candidates = [d for d in dict.fromkeys([templated, plain]) if d.is_dir()] + [
        d for d in sorted(artist_dir.iterdir()) if d.is_dir() and with_year.match(d.name)
    ]
    return next((d for d in candidates if not is_other_album(d, release_group_mbid)), None)


def _derive_names_from_override_dir(override_dir: str | None) -> tuple[str | None, str | None]:
    if not override_dir:
        return None, None
    try:
        p = Path(override_dir)
        album_name = p.name.strip() if p.name else None
        album_artist = p.parent.name.strip() if p.parent and p.parent.name else None
        return album_artist or None, album_name or None
    except Exception:
        return None, None


# What each release's tracklist says about repeated titles, remembered so the
# per-track questions (what is this file called, which lock is mine) do not each
# cost MusicBrainz a round trip. Seeded by the album queuer, which has the
# tracklist in hand anyway; anything else fetches on a miss. Two counts per
# release, because two different questions get asked of it (see below).
_RELEASE_TITLE_COUNTS: dict[str, tuple[Counter, Counter]] = {}
_RELEASE_TITLE_COUNTS_MAX = 64


def album_title_key(title: str) -> str:
    """How two titles are judged the same track when looking for its file.

    The matcher's own normalisation: "Interlude", "interlude" and "Interlude
    (Reprise)" are one title as far as finding a track on disk goes. Titles that
    normalise to nothing ("???") fall back to themselves rather than all
    counting as each other.
    """
    return _normalise_album_match_text(title or "") or (title or "").strip().casefold()


def album_stem_key(title: str) -> str:
    """How two titles are judged the same filename: sanitised, case-insensitively.

    Case-insensitive because NAS shares and Windows are, so "Interlude" and
    "interlude" would be one file there. "Song" and "Song (Acoustic)" are two.
    """
    return _safe_sanitized_title(title, "").casefold()


def album_title_counts(tracks: list[dict]) -> Counter:
    """How many times each title appears on a release, by album_title_key."""
    return Counter(album_title_key(t.get("title") or "") for t in tracks)


def album_stem_counts(tracks: list[dict]) -> Counter:
    """How many times each filename stem appears on a release, by album_stem_key."""
    return Counter(album_stem_key(t.get("title") or "") for t in tracks)


def remember_release_tracks(release_mbid: str | None, tracks: list[dict]) -> None:
    """Keep a release's title counts for album_title_unique and album_stem_unique."""
    if not release_mbid or not tracks:
        return
    if len(_RELEASE_TITLE_COUNTS) >= _RELEASE_TITLE_COUNTS_MAX:
        _RELEASE_TITLE_COUNTS.pop(next(iter(_RELEASE_TITLE_COUNTS)), None)
    _RELEASE_TITLE_COUNTS[release_mbid] = (album_title_counts(tracks), album_stem_counts(tracks))


def _repeats_on_release(context: dict, flag: str, which: int, key) -> bool:
    """Does this track's title repeat on its release, by one of the two counts?

    A context that already says (its `flag`, set by a repair or the album page)
    is believed; otherwise the release's tracklist is consulted. If MusicBrainz
    cannot be reached, or there is no release to ask about, nothing repeats,
    which is how every album has always been treated.
    """
    if flag in context:
        return not context[flag]
    release_mbid, title = context.get("release_mbid"), context.get("track_title")
    if not (release_mbid and title):
        return False
    counts = _RELEASE_TITLE_COUNTS.get(release_mbid)
    if counts is None:
        try:
            remember_release_tracks(release_mbid, fetch_album_release(release_mbid)["tracks"])
        except Exception as exc:
            print(f"Could not check {release_mbid} for repeated titles: {exc}")
            return False
        counts = _RELEASE_TITLE_COUNTS.get(release_mbid)
    return counts is not None and counts[which][key(title)] > 1


def album_title_unique(context: dict) -> bool:
    """Is this track's title the only one of its kind, as far as finding its file goes?

    The presence rule. When it is not, a file's name cannot say which track it
    is (the matcher takes "Song (Acoustic)" for "Song"), so the comparison also
    checks the track number tag. It changes no filename.
    """
    return not _repeats_on_release(context, "title_unique", 0, album_title_key)


def album_stem_unique(context: dict) -> bool:
    """Would this track's plain filename stem be its own, with no namesake on the release?

    The naming rule. A track whose stem is shared gets its track number in the
    name; every other track keeps the plain name it has always had. The lock
    key follows the same rule, so a lock and its file always agree.
    """
    return not _repeats_on_release(context, "stem_unique", 1, album_stem_key)


def album_lock_title(context: dict, title: str) -> str:
    """The title an album track's lock is filed under.

    Unique stems use the title itself, exactly as locks always have. A stem that
    repeats on the release gets its place appended, so three "Interlude"s hold
    three locks instead of sharing one.
    """
    number = context.get("track_number")
    if not number or album_stem_unique({**context, "track_title": context.get("track_title") or title}):
        return title
    return f"{title} #{context.get('disc_number') or 1}.{number}"


def _album_repair_output_stem(context: dict, fallback: str, user_id: str | None) -> str | None:
    """Keep repeated titles from sharing one output filename.

    A multi-disc release, or a track whose filename would collide with another
    on the release, gets its track number (and disc, where there is more than
    one) in the stem. Every other album track keeps the plain stem it has always
    had.
    """
    if (context.get("disc_total") or 1) <= 1 and album_stem_unique(context):
        return None
    return _numbered_output_stem(
        context.get("track_artist") or context.get("album_artist") or "",
        context.get("track_title") or "", fallback,
        context.get("track_number"), context.get("track_total"), user_id=user_id,
        disc_number=context.get("disc_number"), disc_total=context.get("disc_total"),
    )


def _display_path(p: Path) -> str:
    """Return a human-readable path for queue messages.

    Uses 'Artist/filename.flac' format so Navidrome paths like
    'Artist/Album/01-01 - Title.flac' show the artist rather than
    just the bare filename (which is useless for numbered tracks).
    """
    if p.parent and p.parent.name:
        return f"{p.parent.name}/{p.name}"
    return p.name


def _resolve_track_number(
    audio_file: Path,
    album_track_number: int | None,
    album_track_total: int | None,
    mb_metadata: dict | None,
    compilation: bool = False,
) -> tuple[int | None, int | None]:
    """Pick the best track number/total for tagging, without clobbering existing tags.

    Priority: explicit album context > existing file tags > MusicBrainz lookup.
    Some source files arrive with track info baked in; we don't want a MusicBrainz
    guess (which might be from a compilation) to overwrite that.

    When the track is being collapsed into a playlist-as-compilation, its original
    studio-album position ("8 of 13") is meaningless and would scramble ordering in
    Plex/Navidrome, so we suppress the number entirely and let the M3U/filename order
    the playlist instead.
    """
    if compilation:
        return None, None

    # Album downloads always win, the user picked the album intentionally
    if album_track_number is not None:
        return album_track_number, album_track_total

    # Check what the file already has.
    existing_num, existing_total = read_existing_track_number(audio_file)
    if existing_num is not None:
        return existing_num, existing_total

    # Fall back to MusicBrainz
    if mb_metadata:
        mb_num = mb_metadata.get("track_number")
        mb_total = mb_metadata.get("track_total")
        try:
            mb_num = int(mb_num) if mb_num else None
        except (ValueError, TypeError):
            mb_num = None
        try:
            mb_total = int(mb_total) if mb_total else None
        except (ValueError, TypeError):
            mb_total = None
        if mb_num:
            return mb_num, mb_total

    return None, None


def _playlist_album_tags(
    playlist_name: str | None, playlist_routed: bool, user_id: str | None = None
) -> tuple[str | None, str | None, bool]:
    """Album/album-artist/compilation overrides for playlist-routed tracks.

    When 'playlist_album_as_name' is enabled and a track is landing inside a
    playlist folder, return (playlist_name, "Various Artists", True) so the whole
    playlist collapses into one Various-Artists compilation. Otherwise returns
    (None, None, False) and the caller keeps its own album tags. This is what
    stops Plex spawning a separate one-track album per Shazam'd song.
    """
    if not playlist_routed or not playlist_name:
        return None, None, False
    if not get_setting_bool("playlist_album_as_name", False, user_id=user_id):
        return None, None, False
    name = playlist_name.strip()
    if name.lower().endswith(".m3u"):
        name = name[:-4].strip()
    if not name:
        return None, None, False
    return name, "Various Artists", True
