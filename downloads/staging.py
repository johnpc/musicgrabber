"""
MusicGrabber - Staging and placement

Where a file sits while it is worked on and where it ends up: staging folders,
promotion into the library, the track-number rename, moving to the canonical
artist, and auto-routing a single into its album folder.
"""

import shutil
from pathlib import Path

from core.constants import MUSIC_DIR, STAGING_DIR_NAME
from core.settings import get_setting, get_setting_bool, get_download_dir, get_albums_dir
from core.utils import sanitize_filename, set_file_permissions
from downloads.jobs import _update_job
from downloads.m3u import _watched_playlist_m3u_disabled
from downloads.naming import (
    _numbered_output_stem, _output_stem, _resolve_track_number, album_folder_name,
    existing_album_folder, is_other_album,
)
from metadata.tags import apply_metadata_to_file


def _move_completed_file(source: Path, dest: Path) -> Path:
    """Move a completed file, falling back for NAS shares that reject rename()."""
    if source == dest:
        return dest

    try:
        source.rename(dest)
        return dest
    except OSError as exc:
        if dest.exists() and not source.exists():
            return dest
        if dest.exists():
            raise

        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(source, dest)
            if source.exists() and dest.stat().st_size == source.stat().st_size:
                source.unlink()
                print(f"Recovered from rename failure with copy fallback: {source} -> {dest} ({exc})")
                return dest
        except OSError:
            if dest.exists():
                try:
                    dest.unlink()
                except OSError:
                    pass
        raise


def _rename_with_track_number_if_enabled(
    audio_file: Path,
    artist: str,
    title: str,
    fallback: str,
    track_number: int | None,
    track_total: int | None = None,
    user_id: str | None = None,
    playlist_routed: bool = False,
    disc_number: int | None = None,
    disc_total: int | None = None,
) -> Path:
    """Rename a tagged file to include its resolved track number, when configured."""
    if not get_setting_bool("include_track_number_in_filename", False, user_id=user_id):
        return audio_file

    new_stem = _numbered_output_stem(
        artist, title, fallback, track_number, track_total,
        user_id=user_id, playlist_routed=playlist_routed,
        disc_number=disc_number, disc_total=disc_total,
    )
    if not new_stem or audio_file.stem == new_stem:
        return audio_file

    new_path = audio_file.with_name(f"{new_stem}{audio_file.suffix}")
    if new_path.exists():
        print(f"Track-number rename: target already exists, skipping: {new_path}")
        return audio_file

    _move_completed_file(audio_file, new_path)
    set_file_permissions(new_path)

    old_lrc = audio_file.with_suffix(".lrc")
    if old_lrc.exists():
        new_lrc = new_path.with_suffix(".lrc")
        _move_completed_file(old_lrc, new_lrc)
        set_file_permissions(new_lrc)

    return new_path


def _cleanup_temp_files(artist_dir: Path, sanitized_title: str) -> int:
    """Remove yt-dlp .temp.* leftover files for a given track. Returns count removed."""
    removed = 0
    for temp_file in artist_dir.glob(f"{sanitized_title}.temp.*"):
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
    a rename rather than a copy. Pair with _clear_staging_dir() in a finally.
    """
    music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    staging = music_dir / STAGING_DIR_NAME / job_id
    try:
        staging.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        # Read-only or unmountable music dir; the download was doomed regardless,
        # but fail here with something that actually explains itself.
        raise Exception(f"Could not create staging directory {staging}: {e}")
    return staging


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


def _promote_from_staging(audio_file: Path, dest_dir: Path) -> Path:
    """Move a finished download out of staging and into the library."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    final_path = dest_dir / audio_file.name
    shutil.move(str(audio_file), str(final_path))
    return final_path


def _relocate_for_normalised_artist(audio_file: Path, old_artist: str, new_artist: str, user_id: str | None = None) -> Path:
    """Move a downloaded file to the correct artist directory after MusicBrainz normalisation.

    Because MusicBrainz actually knows how to spell, unlike half the uploaders on YouTube.
    Returns the new file path (or the original if no move was needed).
    """
    # Flat directory mode doesn't use artist names  -  nothing to shuffle
    if not get_setting_bool("organise_by_artist", True, user_id=user_id):
        return audio_file

    new_dir = get_download_dir(new_artist, user_id=user_id)
    old_dir = audio_file.parent

    if new_dir == old_dir:
        return audio_file

    new_dir.mkdir(parents=True, exist_ok=True)
    new_path = new_dir / audio_file.name

    # Don't trample an existing file  -  paranoia beats regret
    if new_path.exists():
        print(f"Artist normalisation: target already exists, skipping move: {new_path}")
        return audio_file

    _move_completed_file(audio_file, new_path)
    print(f"Artist normalised: {old_dir.name}/{audio_file.name} -> {new_dir.name}/{audio_file.name}")
    set_file_permissions(new_path)

    # Relocate any lyrics file that tagged along
    old_lrc = audio_file.with_suffix(".lrc")
    if old_lrc.exists():
        new_lrc = new_path.with_suffix(".lrc")
        _move_completed_file(old_lrc, new_lrc)
        set_file_permissions(new_lrc)

    # Tidy up the old directory if it's now gathering dust
    try:
        if old_dir.exists() and not any(old_dir.iterdir()):
            old_dir.rmdir()
            print(f"Removed empty artist directory: {old_dir.name}")
    except OSError:
        pass

    return new_path


def _auto_route_to_album(
    audio_file: Path, artist: str, title: str,
    mb_metadata: dict, job_id: str, user_id: str | None = None,
    playlist_name: str | None = None,
) -> tuple[Path, bool]:
    """With album routing on, move a finished track into Albums/Artist/Album/.

    Singles and playlist tracks go to the same place an album download would
    put them, so a song only ever has one home. A playlist track only moves
    when its playlist keeps an M3U, because the M3U is what remembers the
    playlist once the audio has gone to live with its album. Without one the
    playlist folder *is* the playlist, and the track stays in it. Pass
    playlist_name only for tracks that landed in a playlist folder.

    Callers keep album downloads (override_dir) and compilation playlists out
    of here: both already know exactly where their tracks belong.

    Returns (path, routed); routed is True when the track is in its album folder.
    Silent on fallback: new or obscure tracks with no MB album just stay put.
    """
    if not get_setting_bool("auto_album_singles", False, user_id=user_id):
        return audio_file, False
    if playlist_name and _watched_playlist_m3u_disabled(playlist_name, user_id):
        return audio_file, False

    album = (mb_metadata.get("album") or "").strip()
    if not album:
        return audio_file, False

    album_artist = (mb_metadata.get("album_artist") or artist or "").strip()
    artist_dir = get_albums_dir(user_id=user_id) / sanitize_filename(album_artist)
    group = mb_metadata.get("release_group_mbid")
    album_dir = existing_album_folder(artist_dir, album, group) or artist_dir / album_folder_name(
        album, mb_metadata.get("year"), user_id=user_id
    )
    if is_other_album(album_dir, group) and mb_metadata.get("year"):
        # The plain name already belongs to a different album with the same
        # title; this one gets its year rather than moving in with it.
        album_dir = artist_dir / f"{sanitize_filename(album)} ({mb_metadata['year']})"

    if audio_file.parent == album_dir:
        return audio_file, True

    album_dir.mkdir(parents=True, exist_ok=True)
    new_stem = _output_stem(album_artist, title, audio_file.stem, user_id=user_id)
    new_path = album_dir / f"{new_stem}{audio_file.suffix}"

    if new_path.exists():
        print(f"Auto-album routing: target already exists, skipping move: {new_path}")
        return audio_file, False

    _move_completed_file(audio_file, new_path)
    set_file_permissions(new_path)

    # Move any .lrc that came along for the ride
    old_lrc = audio_file.with_suffix(".lrc")
    if old_lrc.exists():
        new_lrc = new_path.with_suffix(".lrc")
        _move_completed_file(old_lrc, new_lrc)
        set_file_permissions(new_lrc)

    # Fill in the track position only where the file has nothing to say, same rule
    # as the main tagging pass. Taking mb_metadata at face value here was how a
    # source file's honest "2 of 14" became "15 of 16" on the trip into the folder.
    track_number, track_total = _resolve_track_number(new_path, None, None, mb_metadata)
    if track_number or track_total:
        apply_metadata_to_file(
            new_path, artist, title, album,
            mb_metadata.get("year"),
            track_number=track_number,
            track_total=track_total,
            album_artist=album_artist,
        )

    # Tidy up the old folder if it's now empty
    old_dir = audio_file.parent
    try:
        if old_dir.exists() and not any(old_dir.iterdir()):
            old_dir.rmdir()
    except OSError:
        pass

    _update_job(job_id, override_dir=str(album_dir))
    print(f"Auto-album routing: {artist} - {title} → {album_dir.parent.name}/{album_dir.name}/")
    return new_path, True
