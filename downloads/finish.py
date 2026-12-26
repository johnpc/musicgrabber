"""
MusicGrabber - Finishing a track

Every download worker used to carry its own copy of everything that happens
once the audio is on disk: conversion, metadata, tagging, routing, lyrics,
ReplayGain, and the job's ending. Four copies drifted exactly as copies do:
the direct worker never met the unwanted-version backstop, kept watched
tracks that turned out to be the wrong song, and recorded every match as a
guess. Now each worker does only what is genuinely its own (getting the
bytes, and deciding what to try next when they are wrong) and hands the rest
to _finish_track, so a check added here applies to every download.
_complete_single_job then ends the job.

Everything _finish_track does, it does to a file in staging. The library is
touched exactly once, at the very end, by place_in_library.
"""

import json
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from core.db import get_album_track_lock, complete_album_track_lock
from core.notifications import send_notification
from core.settings import (
    get_setting, get_setting_bool, get_setting_int, get_download_dir, get_playlists_dir,
    resolve_custom_subdir,
)
from core.utils import (
    _normalise_duplicate_stem, artist_credits_match, check_duplicate, duplicate_album_key,
    move_to_trash, sanitize_playlist_name,
)
from metadata.coverart import (
    fetch_cover_art, fetch_stated_cover, get_album_art_context, ensure_album_cover_files, cache_cover_art,
    _fetch_caa_cover,
)
import sources
from downloads.artist_gate import (
    RequestedTrack, SourceClaim, artist_gate, requested_track, strict_artist_match_enabled,
)
from downloads.audio import (
    _FORMAT_CODEC_MAP, _apply_album_replaygain, _apply_replaygain, _cbr_target_kbps,
    _enforce_target_format, _get_lossy_codec_args, _normalise_loudness, _probe_duration_secs,
    probe_audio_quality,
)
from downloads.checks import (
    _check_duration_against_mb, _check_duration_against_playlist,
    _check_manual_download_completeness, _note_blacklist_entry,
    _reject_if_unwanted_version, job_playlist_duration,
)
from downloads.jobs import (
    _default_metadata_source, _get_album_track_tag_context,
    _get_job_album_context, _local_final_path, _update_job, stated_album_for_job,
)
from downloads.m3u import _append_to_physical_m3u, _refresh_album_m3u_if_present
from downloads.media_servers import (
    _copy_to_auto_import, check_lidarr_duplicate, check_navidrome_duplicate,
    trigger_jellyfin_scan, trigger_navidrome_scan, trigger_plex_scan,
)
from downloads.naming import (
    _album_repair_output_stem, _display_path, _output_stem, _playlist_album_tags,
    _playlist_stem, _resolve_track_number, album_lock_title,
)
from downloads.staging import place_in_library, plan_final_path
from downloads.watched import _mark_watched_artist_track_downloaded, _mark_watched_track_downloaded
from library import lossless_check
from metadata.lookup import lookup_metadata
from metadata.lyrics import fetch_lyrics, save_lyrics_file
from metadata.musicbrainz import lookup_musicbrainz_by_isrc
from metadata import mbtags
from metadata.tags import MB_ALL_TAGS, MB_ID_TAGS, apply_metadata_to_file, write_genre_tag, write_musicbrainz_tags
from metadata.versions import _title_has_live_annotation

_destination_lock = threading.Lock()
_active_destinations: Counter[Path] = Counter()


def _names_the_same(artist: str, title: str, found: dict) -> bool:
    """Is what a lookup *found* this very recording, version words and all?"""
    return (
        _normalise_duplicate_stem(found.get("title") or title) == _normalise_duplicate_stem(title)
        and artist_credits_match(artist, found.get("artist") or artist)
    )


@contextmanager
def _download_destination(path: Path):
    # final_path in the Queue records where the file landed. Retag needs to
    # know where an active download will land, without publishing it in Queue.
    key = path.resolve()
    with _destination_lock:
        _active_destinations[key] += 1
    try:
        yield
    finally:
        with _destination_lock:
            _active_destinations[key] -= 1
            if not _active_destinations[key]:
                del _active_destinations[key]


@contextmanager
def retag_download_destination(path: Path):
    """Guard a single-file retag against downloads planning to write that file."""
    key = path.resolve()
    with _destination_lock:
        yield bool(_active_destinations[key])


@contextmanager
def retag_download_destinations(paths: list[Path]):
    """The same guard for several files at once; yields those a download is about to write."""
    with _destination_lock:
        yield {path for path in paths if _active_destinations[path.resolve()]}


class WrongRecording(Exception):
    """The bytes are audio, but the wrong length for the recording, or not shown to be
    by the artist that was asked for (see downloads.artist_gate).

    Already binned (and the exact result blacklisted) when raised. The worker
    decides whether an alternate is worth a go before the job fails.
    """


class UnwantedVersion(Exception):
    """AcoustID confidently identified a version nobody asked for: a live take,
    something on the user's reject list, or (stricter matching) another song.

    Already binned and blacklisted when raised. The job fails quietly, without a
    failure notification, because the retry is expected to find the right one.
    *path* is where the track would have lived: the file itself never left staging.
    """

    def __init__(self, reason: str, path: Path):
        super().__init__(reason)
        self.path = path


@dataclass
class TrackJob:
    """What a job knows about where its track is going and what to call it.

    `album` is the album-routing context stored on the job (forced album, artist,
    title, year, disc and track positions); empty for an ordinary single.
    `mb_title` is the track's title on its MusicBrainz release, known before any
    bytes arrive only for an album track (see _mb_track_title); None otherwise.
    `reports_progress` is False for the YouTube playlist worker, whose one job row
    stands for a whole playlist and must not wear each track's artist and title.
    `playlist_duration_secs` is the exact length an imported playlist gave for
    the track; when known, the finished file is held to it instead of MusicBrainz.
    `requested` is who and what an automatic download was asked for: the file is
    verified against it and tagged with it. None for a result picked by hand.
    `stated_album` is the album the importer says the track is from (see
    core.models.StatedAlbum). It beats a looked-up one, which may be a compilation.
    """

    job_id: str
    user_id: str | None = None
    convert_audio: bool = True
    playlist_name: str | None = None
    use_playlists_dir: bool = False
    custom_subdir: str | None = None
    override_dir: str | None = None
    skip_dupe_check: bool = False
    album: dict = field(default_factory=dict)
    track_number: int | None = None
    track_total: int | None = None
    art_bytes: bytes | None = None
    art_mime: str | None = None
    mb_title: str | None = None
    # Where the track will live and what it will be called, settled by
    # _destination (or by the playlist worker) before the download starts.
    dest_dir: Path | None = None
    stem: str | None = None
    playlists_dir: Path | None = None
    pl_album: str | None = None
    pl_album_artist: str | None = None
    pl_compilation: bool = False
    reports_progress: bool = True
    playlist_duration_secs: float | None = None
    requested: RequestedTrack | None = None
    stated_album: dict = field(default_factory=dict)

    def names(self, artist: str, title: str) -> tuple[str, str]:
        """What to call the track: as requested, else as the source has it."""
        if self.requested:
            artist, title = self.requested.artist, self.requested.title or title
        return self.album.get("track_artist") or artist, self.album.get("track_title") or title

    def stage(self, text: str) -> None:
        if self.reports_progress:
            _update_job(self.job_id, progress_stage=text)


@dataclass
class FinishedTrack:
    path: Path
    artist: str
    title: str
    audio_quality: str | None
    metadata_source: str


def _album_art_from_sidecar(override_dir: str | None) -> tuple[bytes | None, str | None]:
    """Cover art for a folder whose .albuminfo names the release.

    A single sent to an album folder via "Add to..." has no bulk import row, so
    the usual lookup finds no MBID; the folder's own sidecar still knows it.
    """
    sidecar = Path(override_dir) / ".albuminfo" if override_dir else None
    if not (sidecar and sidecar.is_file()):
        return None, None
    try:
        release_mbid = (json.loads(sidecar.read_text()).get("release_mbid") or "").strip()
        if release_mbid:
            fetched = _fetch_caa_cover(release_mbid)
            if fetched:
                cache_cover_art(release_mbid, fetched)
                return fetched
    except Exception:
        pass
    return None, None


def _mb_track_title(album: dict) -> str | None:
    """The track's title on its MusicBrainz release, or None if the job has none.

    Only an album track knows it this early: the context names the release, and
    the title is the one on its tracklist (a rescued one's included, since its
    context is filled in from the import row it serves). A single meets
    MusicBrainz in _finish_track, too late here.
    """
    if not album.get("release_mbid"):
        return None
    return album.get("track_title") or None


def _load_track_job(
    job_id: str, *,
    user_id: str | None = None,
    convert_audio: bool = True,
    playlist_name: str | None = None,
    use_playlists_dir: bool = False,
    custom_subdir: str | None = None,
    override_dir: str | None = None,
    skip_dupe_check: bool = False,
) -> TrackJob:
    """Gather a single-track job's album context and artwork.

    The album's cover files are not written here: nothing goes into a library
    folder until the track that earned it has been placed.
    """
    album = _get_job_album_context(job_id)
    if not override_dir and album.get("override_dir"):
        override_dir = album["override_dir"]
    track_number, track_total = _get_album_track_tag_context(job_id)
    art_bytes, art_mime = get_album_art_context(job_id)
    if not art_bytes and override_dir:
        art_bytes, art_mime = _album_art_from_sidecar(override_dir)
    return TrackJob(
        job_id=job_id, user_id=user_id, convert_audio=convert_audio,
        playlist_name=playlist_name, use_playlists_dir=use_playlists_dir,
        custom_subdir=custom_subdir, override_dir=override_dir,
        skip_dupe_check=skip_dupe_check, album=album,
        track_number=track_number, track_total=track_total,
        art_bytes=art_bytes, art_mime=art_mime,
        mb_title=_mb_track_title(album),
        playlist_duration_secs=job_playlist_duration(job_id),
        requested=requested_track(job_id, album),
        stated_album={} if override_dir else stated_album_for_job(job_id),
    )


def find_owned_copy(
    artist: str,
    title: str,
    user_id: str | None = None,
    *,
    for_playlist: bool = False,
    lidarr_cache: dict | None = None,
    album: str = "",
) -> Path | None:
    """Where the library already has this track: local files, Navidrome, then Lidarr.

    The one rule for "do we already have it", shared by a download job and by an
    import asking before it searches (GitLab #109), so the two cannot disagree.
    for_playlist: Navidrome's sentinel paths prove existence but cannot go in an
    M3U, so a track bound for a playlist folder downloads its own copy rather
    than claiming one it cannot list.
    """
    album_filter = {"album": album} if album else {}
    existing = check_duplicate(artist, title, user_id=user_id, **album_filter)
    if not existing:
        existing = check_navidrome_duplicate(artist, title, user_id=user_id, **album_filter)
    if not existing:
        cached = {"cache": lidarr_cache} if lidarr_cache is not None else {}
        existing = check_lidarr_duplicate(artist, title, user_id=user_id, **cached, **album_filter)
    if for_playlist and existing and not (existing.is_absolute() or existing.exists()):
        return None
    return existing


def _complete_if_already_have(job: TrackJob, artist: str, title: str) -> bool:
    """Finish the job without downloading when the library already has the track.

    Local files first, then Navidrome, then Lidarr. A playlist job still gets the
    existing copy added to its M3U, as long as there is a real path to write.
    """
    user_id = job.user_id
    if job.skip_dupe_check or not get_setting_bool("skip_dupes", True, user_id=user_id):
        return False
    # An album track whose lock is still in flight is this job's to fetch; a
    # retry spawned without skip_dupe_check must not find its own half-arrival.
    # Only album tracks have locks, so an ordinary single need not ask.
    if job.album.get("release_mbid") or job.album.get("album_name"):
        lock = get_album_track_lock(
            job.album.get("release_mbid"),
            album_lock_title(job.album, job.album.get("track_title") or title),
            job.album.get("album_name"),
        )
        if lock and lock["status"] != "completed":
            return False

    selected_album = job.album.get("selected_album") or ""
    album_filter = {"album": selected_album} if selected_album else {}
    existing = find_owned_copy(artist, title, user_id, for_playlist=bool(job.playlist_name), **album_filter)
    if not existing:
        return False

    if job.playlist_name:
        where = "library" if existing.exists() else "Navidrome / Lidarr"
        error = f"Already exists in {where}: {_display_path(existing)} (added to playlist)"
    else:
        error = f"Already exists: {_display_path(existing)}"
    _update_job(
        job.job_id,
        status="completed",
        completed_at=datetime.now(timezone.utc).isoformat(),
        final_path=_local_final_path(existing),
        error=error,
    )
    real_existing = existing if existing.is_absolute() and existing.exists() else None
    marked = _mark_watched_track_downloaded(job.job_id, resolved_path=real_existing, skip_mismatch=True)
    if job.playlist_name and marked and (existing.is_absolute() or existing.exists()):
        _append_to_physical_m3u(
            existing, job.playlist_name, job.use_playlists_dir,
            user_id=user_id, custom_subdir=job.custom_subdir,
        )
    return True


def _complete_if_existing_album_track(
    job_id: str,
    album_ctx: dict,
    user_id: str | None = None,
) -> bool:
    """Skip an album job when its track already exists in configured Albums."""
    album_artist = (album_ctx.get("album_artist") or "").strip()
    album_name = (album_ctx.get("album_name") or "").strip()
    track_title = (album_ctx.get("track_title") or "").strip()
    if not (album_ctx.get("override_dir") and album_artist and album_name and track_title):
        return False
    try:
        from ingest.albums import find_existing_album_track
        existing = find_existing_album_track(
            album_artist,
            album_name,
            track_title,
            user_id=user_id,
            track_context=album_ctx,
        )
    except Exception as exc:
        print(f"Album duplicate check failed for {album_artist} - {album_name}: {exc}")
        return False
    if not existing:
        return False

    _update_job(
        job_id,
        status="completed",
        error=f"Already exists in Albums: {_display_path(existing)}",
        final_path=_local_final_path(existing),
        progress_stage=None,
        completed_at=datetime.now(timezone.utc).isoformat(),
    )
    _mark_watched_track_downloaded(job_id, resolved_path=existing, skip_mismatch=True)
    _mark_watched_artist_track_downloaded(job_id, resolved_path=existing)
    complete_album_track_lock(
        album_ctx.get("release_mbid"),
        album_lock_title(album_ctx, track_title),
        album_name,
    )
    print(f"Album duplicate: retained existing track {existing}")
    return True


def _destination(job: TrackJob, artist: str, title: str, stem_fallback: str) -> tuple[Path, str]:
    """The folder a track will land in and the stem it is named by.

    A custom playlist folder, Playlists/Name/, the album folder, or the ordinary
    Singles/Artist/ layout, in that order. Also settles the playlist album tags,
    which depend on whether the track is playlist-routed. Nothing is created:
    the folder comes into being when the finished track is placed in it, so a
    download that fails leaves no empty Singles/Artist/ behind.
    """
    user_id = job.user_id
    if job.custom_subdir and job.playlist_name:
        job.playlists_dir = resolve_custom_subdir(job.custom_subdir, user_id=user_id)
    elif job.use_playlists_dir and job.playlist_name:
        job.playlists_dir = get_playlists_dir(user_id=user_id)
    else:
        job.playlists_dir = None
    job.pl_album, job.pl_album_artist, job.pl_compilation = _playlist_album_tags(
        job.playlist_name, bool(job.playlists_dir), user_id
    )
    forced_artist = job.album.get("album_artist")
    forced_title = job.album.get("track_title")
    if job.playlists_dir:
        folder = job.playlists_dir / sanitize_playlist_name(job.playlist_name, job.playlist_name)
        stem = _playlist_stem(forced_artist or artist, forced_title or title, stem_fallback)
    elif job.override_dir:
        folder = Path(job.override_dir)
        stem = _output_stem(forced_artist or artist, forced_title or title, stem_fallback, user_id=user_id)
    else:
        folder = get_download_dir(artist, user_id=user_id)
        stem = _output_stem(artist, forced_title or title, stem_fallback, user_id=user_id)
    stem = _album_repair_output_stem(job.album, job.job_id, user_id) or stem
    job.dest_dir, job.stem = folder, stem
    return folder, stem


def _encode_hint(job: TrackJob, audio_file: Path, encoded: bool) -> int | None:
    """The bitrate we asked the encoder for, when we (or yt-dlp for us) encoded this file.

    Lets the quality probe report a CBR target rather than guessing from a VBR
    average. None when the file is still whatever the provider served.
    """
    if not (job.convert_audio and encoded):
        return None
    audio_fmt = get_setting("audio_format", "opus", user_id=job.user_id)
    if audio_fmt not in _FORMAT_CODEC_MAP:
        audio_fmt = "opus"
    _codec, _extra, target_ext = _get_lossy_codec_args(audio_fmt, user_id=job.user_id)
    if audio_file.suffix.lower() != target_ext:
        return None
    return _cbr_target_kbps(audio_fmt, user_id=job.user_id)


def _write_musicbrainz_ids(
    job: TrackJob, audio_file: Path, final_path: Path, album_dir: Path | None,
    mb_metadata: dict | None, *, tag_album: str, tag_title: str,
    track_number: int | None, isrc: str, barcode: str = "",
) -> None:
    """Stamp the MusicBrainz IDs (and release details, with full tags on) that
    let a music server group the album by identity rather than by spelling.

    The album's release is the album job's own, or the looked-up one when its
    album is what the track got tagged with; a playlist-routed track has no
    album of MusicBrainz's to claim. mbtags then lets an album folder's
    existing tracks overrule both, so a new arrival cannot split them.

    *barcode* is the source's own, for the album it named. It is written only
    where no MusicBrainz release is claimed: two pressings can share a title,
    and one's barcode beside the other's ID describes a record nobody made.
    """
    lookup = mb_metadata or {}
    if job.playlists_dir or job.pl_album:
        album_folder, release_mbid = None, None
    else:
        album_folder = album_dir or (Path(job.override_dir) if job.override_dir else None)
        release_mbid = job.album.get("release_mbid") or (
            lookup.get("release_mbid") if tag_album and tag_album == lookup.get("album") else None)
    tags = mbtags.tags_for_download(
        album_folder=album_folder,
        album_release_mbid=release_mbid,
        recording_mbid=lookup.get("recording_id") or lookup.get("recording_mbid"),
        isrc=(isrc or "").strip().upper() or None,
        track_title=job.album.get("track_title") or tag_title,
        track_number=track_number,
        disc_number=job.album.get("disc_number"),
        replacing=final_path,
    )
    full = mbtags.full_tags_enabled()
    if full and barcode and not tags.get("musicbrainz_albumid") and not (job.playlists_dir or job.pl_album):
        tags["barcode"] = barcode
    write_musicbrainz_tags(audio_file, tags, clear=MB_ALL_TAGS if full else MB_ID_TAGS)


def _write_genre(audio_file: Path, mb_metadata: dict | None, *, user_id: str | None) -> None:
    """Give the track a genre if the lookup already found one and the file has none.

    The genres come from the lookup's own answer (MusicBrainz's votes, or the
    album Deezer named when MusicBrainz had no album), so this asks nobody
    anything new; a track whose lookup found no genre simply gets none. A genre
    the file arrived with is never replaced. The "Songs like this one" feature
    ranks on genre, which is why this is on by default.
    """
    genres = (mb_metadata or {}).get("genres")
    if genres and get_setting_bool("write_genre_tag", True, user_id=user_id):
        write_genre_tag(audio_file, genres)


def _finish_track(
    job: TrackJob,
    audio_file: Path,
    *,
    artist: str,
    title: str,
    source: str,
    result_id: str | None,
    uploader: str | None,
    duration_secs: float,
    stem_fallback: str,
    source_format_info: tuple | None = None,
    encoded_upstream: bool = False,
    isrc: str = "",
    fallback_album: str = "",
    source_url: str = "",
    source_tags: dict | None = None,
    look_up: bool = True,
    claim: SourceClaim | None = None,
) -> FinishedTrack:
    """Everything that happens to a track once its audio is on disk, for every worker.

    audio_file sits in the job's staging folder, already integrity-checked by the
    worker that fetched it (each knows how to retry its own kind of acquisition),
    and job.dest_dir / job.stem say where it is going. From here, all of it done
    in staging: the manual-pick completeness gate, conversion, loudness, quality,
    metadata, the MusicBrainz duration check, the unwanted-version backstop,
    cover art, tags, lyrics and ReplayGain. The artist and album routing and the
    track-number filename only work out the final path. Then, last of all,
    place_in_library makes the one move, so a track that fails or is rejected
    leaves nothing in the library, and the returned path is where it really is.

    *artist* and *title* are what was asked for, which is what the unwanted-version
    backstop must hold the identified recording up against.
    *result_id* is the provider's own id for this exact result, used to blacklist
    it when it turns out wrong; Soulseek has none, and blacklists the peer only
    for corrupt or truncated files. *fallback_album* is the album tag when
    nothing better is known: direct MP3 sites say "Singles" over their own junk,
    while a Soulseek rip keeps whatever album its tags already carry.
    *source_url* is the source's handle for it, which says whether a Usenet
    track came from a whole album or from a single.
    *source_tags* is the album, year and album artist as the source files it
    (JioSaavn knows its own albums), used where MusicBrainz has none.
    *look_up* False is for a track MusicGrabber made itself from the album's
    MusicBrainz tracklist (downloads.silence): AcoustID, a text search and a
    lyrics site have nothing to add to it, and a looked-up length would only be
    another recording's length to wrongly hold it to.
    *claim* is what the source itself called the track, for the artist gate.

    Raises WrongRecording or UnwantedVersion (see each), or a plain Exception
    for anything else that sinks the track.
    """
    job_id, user_id = job.job_id, job.user_id
    progress_job_id = job_id if job.reports_progress else None
    if job.dest_dir is None or job.stem is None:
        raise Exception("Internal error: no destination was settled for this download")

    # A manual pick of a specific result came with its own length. Bytes much
    # shorter than that are a preview, not the track, and an explicit choice
    # of a live cut or remix is never quietly swapped for something else.
    manual_ok, manual_reason = _check_manual_download_completeness(duration_secs, job_id)
    if not manual_ok:
        audio_file.unlink(missing_ok=True)
        _note_blacklist_entry(
            source=source, reason="preview_audio", note=manual_reason,
            job_id=job_id, video_id=result_id, uploader=uploader,
        )
        raise Exception(manual_reason)

    # Check the delivered audio before conversion can change the evidence.
    check = lossless_check.check_download(
        audio_file, on_check=lambda: job.stage("Checking it is really lossless"),
    )

    job.stage("Converting audio")
    served = audio_file
    # Validated before it replaces the original, so a bad encode keeps the source.
    audio_file = _enforce_target_format(audio_file, job.convert_audio, user_id=user_id, mb_title=job.mb_title)
    if audio_file != served:
        duration_secs = _probe_duration_secs(audio_file) or duration_secs

    # Opt-in, and only for sources whose volume is a lottery.
    _normalise_loudness(audio_file, source, user_id=user_id, job_id=progress_job_id)

    job.stage("Probing quality")
    audio_quality, bitrate_kbps = probe_audio_quality(
        audio_file,
        source_info=source_format_info,
        encoded_bitrate_kbps=_encode_hint(job, audio_file, audio_file != served or encoded_upstream),
    )
    if check and check["verdict"] != "unreadable":
        # The label never says "from": the tag reader takes the word after it
        # for the origin codec, and the check's own finding goes in below.
        audio_quality = f"{audio_quality}, checked: {lossless_check.label(check).lower()}"
    min_bitrate = get_setting_int("min_audio_bitrate", 0, user_id=user_id)
    if min_bitrate and bitrate_kbps and bitrate_kbps < min_bitrate:
        audio_file.unlink(missing_ok=True)
        raise Exception(f"Audio quality too low ({bitrate_kbps}kbps, minimum is {min_bitrate}kbps)")

    # An ISRC (Monochrome hands us one) lets MusicBrainz be asked the exact
    # question, rather than AcoustID guessing between remasters and reissues.
    job.stage("Looking up metadata")
    mb_metadata = None
    # A sure fingerprint that named nobody we asked for, kept for stricter matching.
    acoustid_contrary: list = []
    if look_up and isrc:
        mb_metadata = lookup_musicbrainz_by_isrc(isrc, expected_artist=artist, expected_title=title)
    if look_up and not mb_metadata:
        mb_metadata = lookup_metadata(artist, title, audio_file, acoustid_contrary=acoustid_contrary)
    # An ISRC says what the source claims it served. For a download nobody is
    # watching, the audio itself still has to be heard.
    heard = mb_metadata
    if job.requested and mb_metadata and mb_metadata.get("metadata_source") == "musicbrainz_isrc":
        heard = lookup_metadata(artist, title, audio_file, acoustid_contrary=acoustid_contrary) or mb_metadata
    # A playlist that carries the file itself has already said what it is. A
    # fingerprint hears Seal in the piano instrumental and calls it the song, which
    # then "is owned already"; such an answer is about something else, album and all.
    owner = sources.get(source)
    if owner and owner.pinned_only and mb_metadata and not _names_the_same(artist, title, mb_metadata):
        print(f"Keeping the posted name {artist} - {title}, not '{mb_metadata.get('title')}'")
        mb_metadata = None
    metadata_source = (mb_metadata or {}).get("metadata_source") or (
        _default_metadata_source(source) if look_up else "musicbrainz_tracklist")

    # What the file will be tagged with, and so where it will live. Worked out
    # now so that a rejection below can say where the track would have gone.
    forced_title = job.album.get("track_title")
    tag_album_artist = job.album.get("album_artist")
    tag_lead_artist = None
    known = source_tags or {}
    if mb_metadata:
        # A request names its own artist and title. A text search can land on a
        # neighbouring recording, whose names must not end up on this file.
        wanted_artist, wanted_title = (job.requested.artist, job.requested.title) if job.requested else (None, None)
        tag_artist = job.album.get("track_artist") or wanted_artist or mb_metadata.get("artist") or artist
        # MusicBrainz lists a credit's artists one by one, so its first is the lead.
        if tag_artist == mb_metadata.get("artist"):
            tag_lead_artist = mb_metadata.get("lead_artist")
        tag_title = forced_title or wanted_title or mb_metadata.get("title") or title
        tag_album = job.album.get("album_name") or mb_metadata.get("album") or known.get("album") or fallback_album
        tag_album_artist = tag_album_artist or mb_metadata.get("album_artist")
        year = job.album.get("year") or mb_metadata.get("year") or known.get("year")
    else:
        tag_artist = artist
        tag_title = forced_title or title
        tag_album = job.album.get("album_name") or known.get("album") or fallback_album
        year = job.album.get("year") or known.get("year")
    # Only beside the source's own album: its album artist alongside MusicBrainz's
    # album would be a pairing nobody released.
    if not tag_album_artist and known.get("album") and tag_album == known.get("album"):
        tag_album_artist = known.get("album_artist")

    selected_album = "" if job.override_dir else (job.album.get("selected_album") or "")
    lookup_album_key = duplicate_album_key((mb_metadata or {}).get("album") or "")
    different_album = selected_album and duplicate_album_key(selected_album) != lookup_album_key
    if different_album:
        tag_album = selected_album
        tag_album_artist = known.get("album_artist")
        year = known.get("year")
    stated = job.stated_album
    if stated:
        tag_album, tag_album_artist = stated["name"], stated.get("artist") or tag_artist
        year = stated.get("year") or year
        if mb_metadata and duplicate_album_key(tag_album) != lookup_album_key:
            # The looked-up release is another record: its IDs, position and cover are not this one's.
            mb_metadata = {**mb_metadata, "album": tag_album, "album_artist": tag_album_artist, "year": year,
                           "release_mbid": None, "track_number": None, "track_total": None}
    if not forced_title and (
        selected_album or (_title_has_live_annotation(title) and not _title_has_live_annotation(tag_title))
    ):
        tag_title = title

    tag_track_num, tag_track_total = _resolve_track_number(
        audio_file, stated.get("track_number") or job.track_number, job.track_total, mb_metadata,
        compilation=job.pl_compilation,
    )
    final_path, album_dir, routed_album_artist = plan_final_path(
        job, audio_file,
        artist=artist, tag_artist=tag_artist, tag_title=tag_title,
        tag_album_artist=tag_album_artist, mb_metadata=None if different_album else mb_metadata,
        track_number=tag_track_num, track_total=tag_track_total,
        stem_fallback=stem_fallback, tag_album=tag_album, year=year, lead_artist=tag_lead_artist,
    )

    # Catches the wrong track that passed every integrity check but is wildly
    # the wrong length for the recording MusicBrainz knows. Not asked of a
    # track from a whole Usenet or torrent release: that is one rip of one
    # pressing, already matched to the album as a set, and a DJ mix's edit or
    # a CD's own timing is still the track. When the playlist it came from
    # said exactly how long it is, that beats MusicBrainz's text-search guess.
    if sources.whole_release_of(source, source_url):
        dur_ok, dur_reason = True, ""
    elif job.playlist_duration_secs:
        dur_ok, dur_reason = _check_duration_against_playlist(
            duration_secs, job.playlist_duration_secs, artist, title, job_id=job_id,
        )
    else:
        dur_ok, dur_reason = _check_duration_against_mb(duration_secs, mb_metadata, artist, title, job_id=job_id)
    if not dur_ok:
        move_to_trash(audio_file, user_id=user_id, as_path=final_path)
        # A different edit can be the right recording for another playlist.
        # The current acquisition already records this attempt as failed.
        if result_id and not job.playlist_duration_secs:
            _note_blacklist_entry(
                source=source, reason="wrong_duration", note=dur_reason,
                job_id=job_id, video_id=result_id, uploader=uploader,
            )
        print(dur_reason)
        raise WrongRecording(dur_reason)

    # An automatic download has to be by who was asked for. A track out of a whole
    # release was matched as part of its set, a posted file is what it says it is,
    # and one we made ourselves (look_up False) needs no telling.
    if job.requested and look_up and not (owner and owner.pinned_only) and not sources.whole_release_of(source, source_url):
        gate_reason = artist_gate(
            job_id, audio_file, job.requested, claim or SourceClaim(uploader=uploader, title=f"{artist} - {title}"),
            source=source, result_id=result_id,
            mb_metadata=heard, acoustid_contrary=acoustid_contrary,
            duration_secs=duration_secs,
            expected_duration_secs=job.playlist_duration_secs or (mb_metadata or {}).get("expected_duration_secs"),
            user_id=user_id, bin_as=final_path,
        )
        if gate_reason:
            raise WrongRecording(gate_reason)

    # Layer 3 backstop: a confident AcoustID fingerprint says this is a live
    # take, a version on the reject list, or (stricter matching) somebody else's
    # song altogether, that nobody asked for. It is held
    # against what was asked for (artist and title as they came in), not the
    # identified names, which would have it comparing the recording with itself.
    # Early, so a rejected file costs no cover art, tagging, or lyrics.
    rejection = _reject_if_unwanted_version(
        job_id, audio_file, mb_metadata,
        artist=artist, title=title,
        video_id=result_id, source=source, user_id=user_id, bin_as=final_path,
        **({"selected_album": selected_album} if selected_album else {}),
        **({"acoustid_contrary": acoustid_contrary} if acoustid_contrary else {}),
        **({"strict_defaults": strict_artist_match_enabled(user_id)} if job.requested else {}),
    )
    if rejection:
        raise UnwantedVersion(rejection, final_path)

    with _download_destination(final_path):
        job.stage("Tagging file")
        art_bytes, art_mime = job.art_bytes, job.art_mime
        if not art_bytes and stated.get("artwork_url"):
            art_bytes, art_mime = fetch_stated_cover(stated["artwork_url"]) or (None, None)
        if not art_bytes:
            cover = fetch_cover_art(
                artist, title,
                release_mbid=job.album.get("release_mbid") or (mb_metadata or {}).get("release_mbid"),
            )
            if cover:
                art_bytes, art_mime = cover

        apply_metadata_to_file(
            audio_file, tag_artist, tag_title,
            job.pl_album or tag_album,
            year,
            disc_number=stated.get("disc_number") or job.album.get("disc_number"), disc_total=job.album.get("disc_total"),
            track_number=tag_track_num,
            track_total=tag_track_total,
            album_art_bytes=art_bytes,
            album_art_mime=art_mime,
            # A single filed under an album's folder is that album's, by its artist.
            album_artist=job.pl_album_artist or tag_album_artist or routed_album_artist,
            source=source,
            source_quality=audio_quality,
            # A probable transcode is recorded as what the audio says it came from,
            # not what the source said it was.
            source_codec=check["codec"] if lossless_check.is_transcode(check) else None,
            compilation=job.pl_compilation,
        )
        _write_musicbrainz_ids(
            job, audio_file, final_path, album_dir, mb_metadata,
            tag_album=tag_album, tag_title=tag_title, track_number=tag_track_num, isrc=isrc,
            barcode=known.get("barcode", "") if tag_album and tag_album == known.get("album") else "",
        )
        _write_genre(audio_file, mb_metadata, user_id=user_id)

        job.stage("Fetching lyrics")
        lyrics = fetch_lyrics(tag_artist, tag_title) if look_up else None
        if lyrics:
            save_lyrics_file(audio_file, lyrics)
            print(f"Saved lyrics for {tag_artist} - {tag_title}")
        elif look_up:
            print(f"No lyrics found for {tag_artist} - {tag_title}")

        _apply_replaygain(audio_file, user_id=user_id, job_id=progress_job_id)

        # The one move into the library, and the first time anything is written there.
        job.stage("Saving to library")
        placement = {"selected_album": selected_album} if selected_album else {}
        audio_file = place_in_library(audio_file, final_path, user_id=user_id, **placement)
    ensure_album_cover_files(job.override_dir, job.art_bytes, job.art_mime)
    if album_dir:
        _update_job(job_id, override_dir=str(album_dir))
        print(f"Auto-album routing: {tag_artist} - {tag_title} -> {album_dir.parent.name}/{album_dir.name}/")
    if mb_metadata and job.reports_progress:
        _update_job(job_id, artist=tag_artist, title=tag_title)

    return FinishedTrack(
        path=audio_file, artist=tag_artist, title=tag_title,
        audio_quality=audio_quality, metadata_source=metadata_source,
    )


def _fail_job(job_id: str, error: str | None, final_path: Path | None = None) -> None:
    fields = dict(status="failed", progress_stage=None, completed_at=datetime.now(timezone.utc).isoformat())
    if error is not None:
        fields["error"] = error
    if final_path is not None:
        fields["final_path"] = str(final_path)
    _update_job(job_id, **fields)


def _complete_single_job(job: TrackJob, done: FinishedTrack, source: str) -> bool:
    """The ending every single-track job shares: rescans, the job row, the album
    lock, watched-playlist bookkeeping, the M3U and the notification.

    Returns False when the watched playlist says this is somebody else's song
    entirely: the file goes to Trash for a listen and the job fails, so the
    playlist's retry gets another go.
    """
    job_id, user_id = job.job_id, job.user_id
    job.stage("Scanning library")
    trigger_navidrome_scan(user_id=user_id)
    trigger_jellyfin_scan(user_id=user_id)
    trigger_plex_scan(user_id=user_id)

    _update_job(
        job_id,
        status="completed",
        error=None,
        final_path=_local_final_path(done.path),
        audio_quality=done.audio_quality,
        metadata_source=done.metadata_source,
        progress_stage=None,
        completed_at=datetime.now(timezone.utc).isoformat(),
    )
    # The file is safely on disk, so later duplicate checks for this album track
    # find the real thing rather than waiting on a lock forever.
    if job.album.get("release_mbid") or job.album.get("album_name"):
        complete_album_track_lock(
            job.album.get("release_mbid"),
            album_lock_title(job.album, job.album.get("track_title") or done.title),
            job.album.get("album_name") or "",
        )

    marked = _mark_watched_track_downloaded(job_id, resolved_path=done.path)
    _mark_watched_artist_track_downloaded(job_id, resolved_path=done.path)
    if not marked:
        move_to_trash(done.path, user_id=user_id)
        _fail_job(job_id, None, final_path=done.path)
        return False

    _append_to_physical_m3u(
        done.path, job.playlist_name, job.use_playlists_dir,
        user_id=user_id, custom_subdir=job.custom_subdir,
    )
    _refresh_album_m3u_if_present(job.override_dir)
    _apply_album_replaygain(job.override_dir, user_id=user_id)
    _copy_to_auto_import(done.path, user_id=user_id)

    send_notification(
        notification_type="single",
        title=done.title,
        artist=done.artist,
        source=source,
        status="completed",
        user_id=user_id,
    )
    return True
