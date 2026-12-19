"""
MusicGrabber - Staging and placement

Where a file sits while it is worked on and where it ends up. Every download is
fetched, converted, checked, tagged and given its lyrics inside a private staging
folder; the final path (normalised artist, auto-routed album, track-number name)
is merely worked out along the way; and place_in_library then makes the one move
into the library, last of all, so a track that fails anywhere earlier leaves
nothing in the library at all.
"""

import glob
import os
import shutil
import tempfile
import threading
from pathlib import Path

from core.constants import AUDIO_EXTENSIONS, MUSIC_DIR, STAGING_DIR_NAME
from core.settings import get_setting, get_setting_bool, get_download_dir, get_albums_dir, get_singles_dir
from core.utils import (
    album_variant_stem, duplicate_album_key, lead_artist as lead_of, sanitize_filename, set_file_permissions,
    move_to_trash,
)
from downloads import name_templates
from downloads.m3u import _watched_playlist_m3u_disabled
from downloads.naming import (
    _numbered_output_stem, album_folder_name, album_stem_unique, existing_album_folder,
    is_other_album,
)
from library.library_mount import library_problem
from metadata.tags import read_basic_tags


# One placement at a time: "is something already there?" and "put this there"
# must not be separated by another job's placement of the same name. The held
# section is a rename, or at worst a copy, so nobody waits long.
_placement_lock = threading.Lock()


def _stage_beside(source: Path, dest: Path) -> Path:
    """Bring source into dest's own folder under a scratch name, whole or not at all.

    A rename where the filesystem allows one. Where it will not (staging on
    another volume, or a NAS share that rejects rename()), a copy whose size is
    checked against the original (which is left for the caller to remove, once
    it knows the placement worked). Either way, what comes back is a complete
    file that can be renamed over dest atomically, because it sits in the same
    folder; nothing short ever carries dest's name.
    """
    fd, scratch_name = tempfile.mkstemp(dir=dest.parent, prefix=".mg-", suffix=".part")
    os.close(fd)
    scratch = Path(scratch_name)
    try:
        try:
            os.replace(source, scratch)
            return scratch
        except OSError as rename_error:
            shutil.copy2(source, scratch)
            if scratch.stat().st_size != source.stat().st_size:
                raise OSError(f"copy of {source.name} came out the wrong size")
            print(f"Recovered from rename failure with copy fallback: {source} -> {dest} ({rename_error})")
            return scratch
    except OSError:
        scratch.unlink(missing_ok=True)
        raise


def _bin_what_is_there(path: Path, user_id: str | None) -> bool:
    """Move an existing library file (and its lyrics) to the bin, or refuse to go on.

    Returns whether there was anything to bin.
    """
    if not path.exists():
        return False
    if move_to_trash(path, user_id=user_id) is None or path.exists():
        raise Exception(f"Could not bin the existing {path.name} to make way for the new one; left alone")
    print(f"Placement: existing {path.name} binned to make way for the new download")
    return True


def _keep_other_album(path: Path, album: str) -> Path:
    """Choose a filename without displacing another album's audio or lyrics."""
    album_key = duplicate_album_key(album)

    def occupied_by_other(candidate: Path) -> bool:
        for ext in AUDIO_EXTENSIONS:
            sibling = candidate.with_name(candidate.stem + ext)
            if sibling.is_symlink():
                return True
            if sibling.exists() and duplicate_album_key(read_basic_tags(sibling)["album"]) != album_key:
                return True
        return False

    if not occupied_by_other(path):
        return path
    stem = album_variant_stem(path.stem, album)
    candidate = path.with_name(stem + path.suffix)
    number = 2
    while occupied_by_other(candidate):
        candidate = path.with_name(f"{stem} ({number}){path.suffix}")
        number += 1
    return candidate


def place_in_library(
    staged: Path, final_path: Path, user_id: str | None = None, *, selected_album: str = "",
) -> Path:
    """The last step of every download: staging to the library, in one move.

    If final_path is already taken, the file that is there goes to the bin (with
    its .lrc) rather than being overwritten, so a re-download costs a Restore,
    never a library. The exception is the very same file, which is left be.
    A picked album gets another filename if the existing file belongs elsewhere.
    Creates the folders, carries the staged .lrc along, and applies the usual
    permissions.

    The new file is first brought alongside its destination under a scratch name,
    whole or not at all, so the only thing that can go wrong after the old file
    has been binned is one rename within a folder. Raises if it cannot place the
    track, with the staged file back in staging.
    """
    staged_lrc = staged.with_suffix(".lrc")
    final_path.parent.mkdir(parents=True, exist_ok=True)
    with _placement_lock:
        if duplicate_album_key(selected_album):
            final_path = _keep_other_album(final_path, selected_album)
        final_lrc = final_path.with_suffix(".lrc")
        if not (final_path.exists() and os.path.samefile(staged, final_path)):
            scratch = _stage_beside(staged, final_path)
            try:
                _bin_what_is_there(final_path, user_id)
                # Whatever lyrics sit there belong to the old track, not the new
                # one, whether or not the newcomer brings words of its own.
                _bin_what_is_there(final_lrc, user_id)
                os.replace(scratch, final_path)
            except BaseException:
                # A rename took the newcomer out of staging; put it back, as it is
                # not to be lost to a placement that did not happen. A copy left
                # the original there, so the scratch file is all that goes.
                try:
                    if staged.exists():
                        scratch.unlink(missing_ok=True)
                    else:
                        os.replace(scratch, staged)
                except OSError as exc:
                    print(f"Could not tidy up after a failed placement of {final_path.name}: {exc}")
                raise
            staged.unlink(missing_ok=True)
        if staged_lrc.exists() and not final_lrc.exists():
            try:
                os.replace(_stage_beside(staged_lrc, final_lrc), final_lrc)
                staged_lrc.unlink(missing_ok=True)
            except OSError as exc:
                # Words are a nicety; a whole track is not to be failed over them.
                print(f"Could not place lyrics {final_lrc.name}: {exc}")
    set_file_permissions(final_path)
    if final_lrc.exists():
        set_file_permissions(final_lrc)
    return final_path


def _cleanup_temp_files(artist_dir: Path, sanitized_title: str) -> int:
    """Remove yt-dlp .temp.* leftover files for a given track. Returns count removed.

    The title is escaped first: sanitize_filename keeps brackets, and "Love [Live]"
    read as a pattern would never find its own leftovers.
    """
    removed = 0
    for temp_file in artist_dir.glob(f"{glob.escape(sanitized_title)}.temp.*"):
        try:
            temp_file.unlink()
            removed += 1
            print(f"Cleaned up temp file: {temp_file.name}")
        except OSError:
            pass
    return removed


def _make_staging_dir(job_id: str, user_id: str | None = None) -> Path:
    """Give one download its own private directory to make a mess in.

    yt-dlp writes a `.part`, a `.webp`, and assorted temp files alongside the
    final audio, all named after the track. Two jobs for the same track pointed
    at the same folder will therefore happily delete each other's working files
    mid-flight, which surfaces as a baffling "No such file or directory" on
    whichever file the loser happened to reach for first. Staging each job
    separately makes that collision structurally impossible rather than merely
    unlikely.

    Lives under the music root so the finished file moves into the library with
    a rename rather than a copy. Everything is done to the file in here, and
    place_in_library has the only say in what reaches the library. Pair with
    _clear_staging_dir() in a finally.
    """
    music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    # Jobs wait at the door for a missing library (_wait_for_library); this is
    # for anything that came in another way, or a library that left mid-job.
    if library_problem():
        raise Exception(
            f"Not downloading into {music_dir}: it is not the music library it was. "
            "See the warning at the top of the page."
        )
    staging = music_dir / STAGING_DIR_NAME / job_id
    try:
        # A job handed on to an alternate source arrives here a second time with
        # the first attempt's leftovers still in the folder; start clean.
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        # Read-only or unmountable music dir; the download was doomed regardless,
        # but fail here with something that actually explains itself.
        why = staging_refusal(music_dir)
        if not why and isinstance(e, PermissionError):
            why = (f"MusicGrabber runs as UID {os.getuid()}: set PUID and PGID to the "
                   "library's owner, or fix the folder's permissions")
        raise Exception(f"Could not create staging directory {staging}: {e}" + (f". {why}" if why else ""))
    return staging


def staging_refusal(music_dir: Path) -> str | None:
    """Why no download can start in this library's staging folder, or None.

    The usual culprit is a .mg_staging made by an install that ran as root
    (PUID defaulted to 0 before v4.4.1). The library itself lets the container
    user in, so it passes for writable, and every download still dies here.
    """
    staging_root = music_dir / STAGING_DIR_NAME
    try:
        if not staging_root.is_dir() or os.access(staging_root, os.W_OK | os.X_OK):
            return None
        owner = staging_root.stat().st_uid
    except OSError:
        return None
    left_by = ", probably left behind by an install that ran as root" if owner == 0 else ""
    return (f"MusicGrabber runs as UID {os.getuid()} and cannot write to {staging_root}, "
            f"where every download starts. It belongs to UID {owner}{left_by}. "
            "Delete it on the host and MusicGrabber will make a fresh one")


def _clear_staging_dir(staging: Path | None) -> None:
    """Bin a job's staging directory, and the parent once the last job is done."""
    if not staging:
        return
    shutil.rmtree(staging, ignore_errors=True)
    # Tidy the parent when it empties, so the music root isn't left wearing an
    # empty hidden folder forever. Fails harmlessly while a sibling is still busy.
    try:
        staging.parent.rmdir()
    except OSError:
        pass


def sweep_staging_dirs() -> int:
    """Bin any staging directories left behind by a hard restart. Returns the count.

    The finally in process_download clears these on the way out, so anything
    still here belongs to a job that was killed mid-download and is now scrap.
    """
    staging_root = Path(get_setting("music_dir", str(MUSIC_DIR))) / STAGING_DIR_NAME
    if not staging_root.is_dir():
        return 0
    removed = 0
    for leftover in staging_root.iterdir():
        if leftover.is_dir():
            shutil.rmtree(leftover, ignore_errors=True)
            removed += 1
    try:
        staging_root.rmdir()
    except OSError:
        pass
    if removed:
        print(f"Cleared {removed} abandoned download staging director{'y' if removed == 1 else 'ies'}")
    return removed




def _auto_album_folder(
    mb_metadata: dict, artist: str, user_id: str | None, playlist_name: str | None,
) -> tuple[Path, str] | None:
    """With album routing on, the Albums/Artist/Album/ folder this track belongs in.

    Returns (folder, album_artist), or None when routing is off, the playlist
    keeps no M3U to remember it by, or MusicBrainz knows no album. Works the
    folder out only; nothing is created until the track is placed.
    """
    if not get_setting_bool("auto_album_singles", False, user_id=user_id):
        return None
    if playlist_name and _watched_playlist_m3u_disabled(playlist_name, user_id):
        return None

    album = (mb_metadata.get("album") or "").strip()
    if not album:
        return None

    album_artist = (mb_metadata.get("album_artist") or artist or "").strip()
    artist_dir = get_albums_dir(user_id=user_id) / sanitize_filename(album_artist)
    group = mb_metadata.get("release_group_mbid")
    year = mb_metadata.get("year")
    album_dir = existing_album_folder(
        artist_dir, album, group, year=year, album_artist=album_artist, user_id=user_id,
    ) or artist_dir / album_folder_name(album, year, user_id=user_id, album_artist=album_artist)
    if is_other_album(album_dir, group) and year:
        # The name already belongs to a different album with the same title;
        # this one gets its year rather than moving in with it.
        album_dir = artist_dir / album_folder_name(
            album, year, user_id=user_id, album_artist=album_artist, with_year=True)
    return album_dir, album_artist


def plan_final_path(
    job, staged: Path, *,
    artist: str, tag_artist: str, tag_title: str, tag_album_artist: str | None,
    mb_metadata: dict | None, track_number: int | None, track_total: int | None,
    stem_fallback: str, tag_album: str = "", year: str | None = None, lead_artist: str | None = None,
) -> tuple[Path, Path | None, str | None]:
    """Work out where a staged track will live. Moves nothing and makes nothing.

    A single is named by the singles template, with MusicBrainz's spelling of
    the artist (because MusicBrainz knows how to spell, unlike half the
    uploaders on YouTube). An album track, in the folder its job was given, is
    named by the albums template. A single goes to an Albums/Artist/Album/
    folder instead when album routing is on and MusicBrainz knows its album.
    Album downloads and compilation playlists already know where their tracks
    belong and skip the routing; a playlist track only goes to its album when
    the playlist keeps an M3U, since the M3U is what remembers the playlist once
    the audio has gone to live with its album. Playlist folders keep their own
    plain "Artist - Title" naming. *lead_artist* is MusicBrainz's first credited
    artist, for {Lead Artist}; without it the lead is read from *tag_artist*.

    Returns (final_path, album_dir, album_artist); the last two are None unless
    the track was routed into an album folder.
    """
    user_id = job.user_id
    suffix = staged.suffix.lower()
    disc_number, disc_total = job.album.get("disc_number"), job.album.get("disc_total")
    values = {
        "artist": tag_artist, "lead artist": lead_artist or lead_of(tag_artist),
        "album artist": tag_album_artist or tag_artist,
        "album": tag_album, "title": tag_title, "year": year,
        "track": track_number, "track_total": track_total,
        "disc": disc_number, "disc_total": disc_total,
    }

    def album_file(folder: Path, album_values: dict, force_number: bool = False) -> Path:
        stem = name_templates.album_file_stem(
            name_templates.albums_template(user_id), album_values, stem_fallback, force_number)
        return folder / f"{stem}{suffix}"

    if job.playlists_dir:
        final = _numbered_playlist_path(job, job.dest_dir / f"{job.stem}{suffix}", values, stem_fallback)
    elif job.override_dir:
        # An album's own track: its credited performer, and its number whenever
        # a namesake on the release (or a second disc) would otherwise share it.
        album_values = {**values, "artist": job.album.get("track_artist") or tag_artist,
                        "album artist": job.album.get("album_artist") or values["album artist"]}
        force = bool(job.album) and ((disc_total or 1) > 1 or not album_stem_unique(job.album))
        final = album_file(job.dest_dir, album_values, force)
    else:
        template = name_templates.singles_template(user_id)
        parts = name_templates.render(template, values, stem_fallback)
        if name_templates.singles_artist_folder(template):
            base = get_download_dir(tag_artist, user_id=user_id, lead=values["lead artist"])
            parts = parts[1:]
        else:
            base = get_singles_dir(user_id=user_id)
        final = base.joinpath(*parts[:-1]) / f"{parts[-1]}{suffix}"

    if mb_metadata and not job.override_dir and not job.pl_compilation:
        routed = _auto_album_folder(
            mb_metadata, tag_artist, user_id,
            job.playlist_name if job.playlists_dir else None,
        )
        if routed:
            album_dir, album_artist = routed
            routed_path = final if final.parent == album_dir else album_file(
                album_dir, {**values, "album artist": album_artist,
                            "album": (mb_metadata.get("album") or tag_album)})
            # Routing is opportunistic: the album folder may be Lidarr's, or hold an
            # earlier copy somebody chose. It never displaces anything, so a taken
            # name means the track stays where it would have been without routing.
            if not routed_path.exists():
                return routed_path, album_dir, album_artist
            print(f"Auto-album routing: {routed_path} already exists, not routing {tag_artist} - {tag_title}")
    return final, None, None


def _numbered_playlist_path(job, path: Path, values: dict, stem_fallback: str) -> Path:
    """A playlist folder's track, numbered when the old Track Number toggle says so.

    Playlist folders are not templated: the folder is the context, and the
    file is plain "Artist - Title", numbered as it always was.
    """
    if not get_setting_bool("include_track_number_in_filename", False, user_id=job.user_id):
        return path
    stem = _numbered_output_stem(
        values["album artist"], values["title"], stem_fallback, values["track"], values["track_total"],
        user_id=job.user_id, playlist_routed=True,
        disc_number=values["disc"], disc_total=values["disc_total"],
    )
    return path.with_name(f"{stem}{path.suffix}") if stem and path.stem != stem else path
