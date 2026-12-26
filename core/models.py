"""
MusicGrabber - Pydantic Request/Response Models
"""

import re
from pathlib import PurePosixPath
from datetime import date as _date
from typing import Literal, Optional
from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator
from core.constants import DEFAULT_CONVERT_AUDIO, MAX_SEARCH_QUERY_LENGTH, SAVED_CHECK_LIMIT

_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)


def _convert_audio_field(default=DEFAULT_CONVERT_AUDIO, *, prefix=""):
    """Canonical conversion flag with the pre-v4 name as an input alias.

    `prefix` covers the settings-level spelling (`default_convert_audio`), which
    was renamed at the same time and for the same reason.
    """
    return Field(
        default=default,
        validation_alias=AliasChoices(f"{prefix}convert_audio", f"{prefix}convert_to_flac"),
    )


def _validate_mbid(v: str | None) -> str | None:
    if v and not _UUID_RE.match(v):
        raise ValueError("Invalid MBID format (expected UUID)")
    return v


_SOURCE_REF_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _validate_source_ref(v: str | None) -> str | None:
    """A source's id or its album id: plain word characters, because both end up in paths and URLs."""
    if v and not _SOURCE_REF_RE.match(v):
        raise ValueError("Invalid source album reference")
    return v


def _validate_subdir(v: str | None) -> str | None:
    """Keep a custom destination relative, and pointing inwards.

    "Subdir" is doing a lot of quiet work in that field name: an absolute path or
    a couple of ".." hops walks straight out of the music library and into the
    rest of the container. Refuse both here so the user is told immediately,
    rather than discovering it when a download lands somewhere surprising.
    settings._join_within_music_dir() checks containment again at write time,
    which is what catches values stored before this validator existed.
    """
    if v is None:
        return v
    cleaned = v.strip()
    if not cleaned:
        # Empty stays empty rather than becoming None: callers treat None as
        # "field not supplied", so folding the two together would quietly remove
        # the user's ability to clear the setting again.
        return cleaned
    # Windows-style separators get normalised first, otherwise "..\\.." sails past.
    parts = cleaned.replace("\\", "/").split("/")
    if cleaned.startswith(("/", "~")):
        raise ValueError("Folder must be relative to your music directory, not an absolute path")
    if ".." in parts:
        raise ValueError("Folder cannot contain '..'")
    return cleaned


def _validate_from_date(v: str | None) -> str | None:
    """A from_date is compared against MusicBrainz release dates as a plain string,
    so anything that is not a real ISO date sorts somewhere daft and quietly filters
    out either everything or nothing. Better to refuse it at the door."""
    if v is None:
        return v
    try:
        _date.fromisoformat(v)
    except ValueError:
        raise ValueError("Invalid from_date (expected YYYY-MM-DD)")
    return v


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=MAX_SEARCH_QUERY_LENGTH)
    limit: int = 15
    source: str = "all"  # Registry source ID, or "all"
    # The most a multi-source search may take, for callers that would rather have
    # what has arrived by then than wait for the slowest source. Anything above
    # SEARCH_ALL_DEADLINE is capped to it by the search; absent means no limit
    # beyond that deadline, which is how every search behaved before.
    timeout_secs: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)

class AlbumTrackSelection(BaseModel):
    artist: str = Field(min_length=1)
    album_title: str = Field(min_length=1)
    release_mbid: str
    _validate_release_mbid = field_validator("release_mbid")(_validate_mbid)
    track_index: int = Field(ge=0)
    album_dir: Optional[str] = None
    track_title: Optional[str] = None
    disc_number: Optional[int] = Field(default=None, ge=1)
    track_number: Optional[int] = Field(default=None, ge=1)


class AlbumTrackRepairRequest(AlbumTrackSelection):
    trash_existing: bool = False


class DownloadRequest(BaseModel):
    video_id: str
    title: str
    artist: Optional[str] = None
    search_token: Optional[str] = None
    # Duration advertised by the exact search result the user clicked. This is
    # independent of canonical MusicBrainz duration, so intentional live/remix
    # choices remain valid while CDN samples can be recognised after download.
    selected_duration_secs: Optional[float] = Field(
        default=None, gt=0, le=86400, allow_inf_nan=False,
    )
    selected_album: Optional[str] = Field(default=None, max_length=500)
    download_type: str = "single"  # "single" or "playlist"
    convert_audio: bool = _convert_audio_field()
    # Source routing
    source: str = "youtube"  # Registry source ID
    source_url: Optional[str] = None  # Full URL for non-YouTube sources (e.g. SoundCloud/zvu4no)
    # Soulseek-specific fields
    slskd_username: Optional[str] = None
    slskd_filename: Optional[str] = None
    slskd_size: Optional[int] = None
    # Playlist routing  -  optional, defaults to Singles
    playlist_name: Optional[str] = None  # Name of target playlist (M3U stem)
    use_playlists_dir: bool = False  # Route into Playlists dir instead of Singles
    # Album routing (search results -> selected album track)
    album_release_mbid: Optional[str] = None
    _validate_album_release_mbid = field_validator("album_release_mbid")(_validate_mbid)
    album_artist: Optional[str] = None
    album_name: Optional[str] = None
    album_track_title: Optional[str] = None
    album_track_number: Optional[int] = None
    album_track_total: Optional[int] = None
    # Which disc that track is on, so repeated titles and multi-disc releases get
    # the right filename and lock. Absent means "unknown", as it always did.
    album_disc_number: Optional[int] = None
    album_disc_total: Optional[int] = None
    # An explicit album rescue selection; metadata and destination are resolved
    # again by the server rather than trusting a candidate's album tags.
    album_repair: Optional[AlbumTrackSelection] = None

class PlaylistFetchRequest(BaseModel):
    url: str  # Spotify, YouTube, Apple Music, Amazon Music, SoundCloud, etc. playlist URL
    # Answer fast with what the quick read gives (Spotify: the first 100 tracks, in under a
    # second, instead of scrolling the whole playlist in a browser) and say so with partial.
    quick: bool = False


class LongformDetectRequest(BaseModel):
    url: str  # A single YouTube video URL, checked for chapters/cue-sheet-comment split candidacy


class LongformSegmentInput(BaseModel):
    start_seconds: float
    end_seconds: float
    title: str
    artist: Optional[str] = None


class LongformSplitRequest(BaseModel):
    url: str
    video_title: str
    album_artist: str
    segments: list[LongformSegmentInput]


class StatedAlbum(BaseModel):
    """The album an importer already knows a track is from, so nothing has to guess it."""

    name: str = Field(min_length=1, max_length=500)
    artist: Optional[str] = Field(default=None, max_length=500)
    year: Optional[str] = Field(default=None, pattern=r"^\d{4}$")
    track_number: Optional[int] = Field(default=None, ge=1, le=999)
    disc_number: Optional[int] = Field(default=None, ge=1, le=99)
    artwork_url: Optional[str] = None

    @field_validator("artwork_url", mode="before")
    @classmethod
    def _only_apples_image_host(cls, value):
        """The server fetches this, so anywhere else is dropped; the cover is then looked up as usual."""
        ok = isinstance(value, str) and re.fullmatch(r"https://[a-z0-9-]+\.mzstatic\.com/[^\s\\]{1,900}", value)
        return value if ok else None


class AsyncBulkImportRequest(BaseModel):
    songs: str  # Multi-line text with "Artist - Song" format
    create_playlist: bool = False
    playlist_name: Optional[str] = None
    playlist_source_url: Optional[str] = None
    convert_audio: bool = _convert_audio_field()
    use_playlists_dir: bool = False  # Save files to Playlists folder instead of Singles
    preferred_sources: Optional[str] = None  # Comma-separated source IDs or "all"
    priority_source: Optional[str] = None  # Tie-breaker within the same automatic quality tier
    # The YouTube video each "Artist - Title" line came from, keyed by line text
    # for the same reason as playlist_durations below.
    original_youtube_video_ids: Optional[dict[str, Optional[str]]] = None
    # A playlist read's own lengths in seconds, keyed by the "Artist - Title"
    # line as the read gave it. Keyed by text rather than position so a line the
    # user edits or deletes, or the server skips, cannot shift every length after it.
    playlist_durations: Optional[dict[str, Optional[float]]] = None
    playlist_explicit: Optional[dict[str, bool | None]] = None
    # The album each line is from, keyed by line text like the rest.
    track_albums: Optional[dict[str, StatedAlbum]] = None

class WatchedPlaylistRequest(BaseModel):
    url: str  # Spotify, YouTube, Apple Music, Amazon Music, SoundCloud, etc. playlist URL
    refresh_interval_hours: float = 24
    convert_audio: bool = _convert_audio_field()
    make_m3u: bool = False
    use_playlists_dir: bool = False  # Save files to Playlists folder instead of Singles
    sync_mode: str = "append"  # "append" = grow forever; "mirror" = track upstream removals in M3U
    preferred_sources: str = "all"  # Comma-separated source IDs or "all"
    priority_source: Optional[str] = None  # Tie-breaker within the same automatic quality tier
    custom_subdir: Optional[str] = None  # Override destination folder (relative to music_dir)
    redownload_missing_files: Optional[bool] = None  # None inherits the global setting

    _validate_custom_subdir = field_validator("custom_subdir")(_validate_subdir)

class WatchedPlaylistUpdate(BaseModel):
    refresh_interval_hours: Optional[float] = None
    enabled: Optional[bool] = None
    convert_audio: Optional[bool] = _convert_audio_field(None)
    make_m3u: Optional[bool] = None
    use_playlists_dir: Optional[bool] = None
    sync_mode: Optional[str] = None  # "append" or "mirror"
    preferred_sources: Optional[str] = None  # Comma-separated source IDs or "all"
    priority_source: Optional[str] = None  # Same-tier tie-breaker; empty string clears it
    custom_subdir: Optional[str] = None  # Override destination folder (relative to music_dir)
    redownload_missing_files: Optional[bool] = None  # Explicit null restores global inheritance
    custom_name: Optional[str] = Field(None, max_length=200)  # Its own name for it; "" goes back to the source's
    auto_move_orphans: Optional[bool] = None  # Mirror only: move departed tracks' files to Singles after a refresh

    _validate_custom_subdir = field_validator("custom_subdir")(_validate_subdir)

class SettingsUpdate(BaseModel):
    """Settings that can be updated via the UI"""
    # General
    player_type: Optional[Literal["winamp", "native"]] = None
    player_enabled: Optional[bool] = None
    music_dir: Optional[str] = None
    enable_musicbrainz: Optional[bool] = None
    enable_deezer_metadata: Optional[bool] = None
    musicbrainz_full_tags: Optional[bool] = None
    write_genre_tag: Optional[bool] = None
    enable_lyrics: Optional[bool] = None
    update_check_enabled: Optional[bool] = None
    default_convert_audio: Optional[bool] = _convert_audio_field(None, prefix="default_")
    audio_format: Optional[str] = None  # "flac", "aiff", "alac", "opus", or "mp3"
    mp3_bitrate: Optional[str] = None    # "v0", "v2", or "320k"/"256k"/"192k"/"128k"
    opus_bitrate: Optional[str] = None   # "320k"/"256k"/"192k"/"128k"/"96k"
    alac_bitrate: Optional[str] = None   # "lossless" (true ALAC) or AAC kbps "320k"/"256k"/"192k"/"128k"
    convert_lossless_only: Optional[bool] = None
    min_audio_bitrate: Optional[int] = None
    normalise_lossy_audio: Optional[bool] = None
    enable_replaygain: Optional[bool] = None
    replaygain_replace_existing: Optional[bool] = None
    auto_import_dir: Optional[str] = None
    reject_live_versions: Optional[bool] = None
    lyrics_preference: Optional[Literal["none", "explicit", "clean"]] = None
    reject_version_keywords: Optional[str] = None
    strict_artist_match: Optional[bool] = None
    reject_wrong_songs: Optional[bool] = None
    playlist_comment_tagging: Optional[bool] = None
    redownload_missing_files: Optional[bool] = None
    enable_track_upgrades: Optional[bool] = None
    auto_upgrade_album_tracks: Optional[bool] = None
    lossless_check_enabled: Optional[bool] = None
    sound_analysis_enabled: Optional[bool] = None
    sound_analysis_whole_library: Optional[bool] = None
    upgrade_scan_interval_hours: Optional[int] = None
    singles_subdir: Optional[str] = None
    playlists_subdir: Optional[str] = None
    albums_subdir: Optional[str] = None
    # These three are user-scoped, so they are every bit as user-supplied as a
    # watched playlist's custom folder, and get the same treatment.
    _validate_library_subdirs = field_validator(
        "singles_subdir", "playlists_subdir", "albums_subdir"
    )(_validate_subdir)
    singles_template: Optional[str] = None
    albums_template: Optional[str] = None
    organise_by_artist: Optional[bool] = None
    include_track_number_in_filename: Optional[bool] = None
    auto_album_singles: Optional[bool] = None
    album_folder_year: Optional[bool] = None
    playlist_album_as_name: Optional[bool] = None
    edit_any_playlist: Optional[bool] = None
    mix_find_new_music: Optional[bool] = None
    singles_only_mode: Optional[bool] = None
    album_tracks_from_library: Optional[bool] = None
    file_permissions: Optional[str] = None

    @field_validator("file_permissions")
    @classmethod
    def validate_file_permissions(cls, v):
        if v is not None and v not in ("666", "777"):
            raise ValueError("file_permissions must be 666 or 777")
        return v

    # Search sources
    source_youtube_enabled: Optional[bool] = None
    source_soundcloud_enabled: Optional[bool] = None
    soundcloud_device_file: Optional[str] = None

    @field_validator("soundcloud_device_file")
    @classmethod
    def validate_soundcloud_device_file(cls, value):
        if value is None or not value.strip():
            return value
        value = value.strip()
        if not PurePosixPath(value).is_absolute() or not value.lower().endswith('.wvd') or ';' in value or '\x00' in value:
            raise ValueError('Use an absolute .wvd path inside the container, or leave it blank to disable protected downloads')
        return value
    source_zvu4no_enabled: Optional[bool] = None
    source_jiosaavn_enabled: Optional[bool] = None
    source_soulseek_enabled: Optional[bool] = None
    source_monochrome_enabled: Optional[bool] = None
    source_zarz_enabled: Optional[bool] = None
    source_prowlarr_enabled: Optional[bool] = None
    source_torrents_enabled: Optional[bool] = None
    source_offline_fallback: Optional[bool] = None
    youtube_requested_video_fallback: Optional[bool] = None
    source_health_checks_enabled: Optional[bool] = None
    source_health_check_interval_minutes: Optional[int] = None
    source_health_cooldown_minutes: Optional[int] = None
    search_concurrency: Optional[int] = Field(default=None, ge=1, le=5)
    # Soulseek/slskd
    slskd_url: Optional[str] = None
    slskd_user: Optional[str] = None
    slskd_pass: Optional[str] = None
    slskd_downloads_path: Optional[str] = None
    slskd_move_completed: Optional[bool] = None
    prowlarr_url: Optional[str] = None
    prowlarr_api_key: Optional[str] = None
    sabnzbd_url: Optional[str] = None
    sabnzbd_api_key: Optional[str] = None
    sabnzbd_downloads_path: Optional[str] = None
    qbittorrent_url: Optional[str] = None
    qbittorrent_username: Optional[str] = None
    qbittorrent_password: Optional[str] = None
    qbittorrent_downloads_path: Optional[str] = None
    # Duplicate checking
    skip_dupes: Optional[bool] = None
    navidrome_dupe_check: Optional[bool] = None
    # Navidrome
    navidrome_url: Optional[str] = None
    navidrome_user: Optional[str] = None
    navidrome_pass: Optional[str] = None
    # Jellyfin
    jellyfin_url: Optional[str] = None
    jellyfin_api_key: Optional[str] = None
    # Plex
    plex_url: Optional[str] = None
    plex_token: Optional[str] = None
    # Lidarr
    lidarr_url: Optional[str] = None
    lidarr_api_key: Optional[str] = None
    # Scrobbling (the Last.fm session is set by connecting, not typed)
    listenbrainz_token: Optional[str] = None
    listenbrainz_url: Optional[str] = None
    listenbrainz_user: Optional[str] = None
    lastfm_api_key: Optional[str] = None
    lastfm_api_secret: Optional[str] = None
    # Notifications
    notify_on: Optional[str] = None
    telegram_webhook_url: Optional[str] = None
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    smtp_user: Optional[str] = None
    smtp_pass: Optional[str] = None
    smtp_from: Optional[str] = None
    smtp_to: Optional[str] = None
    smtp_tls: Optional[bool] = None
    # Apprise notifications
    apprise_url: Optional[str] = None
    # YouTube
    youtube_cookies: Optional[str] = None
    spotify_browser_timeout_seconds: Optional[int] = None
    spotify_browser_stall_seconds: Optional[int] = None
    # Spotify
    spotify_cookies: Optional[str] = None
    # Apple Music
    apple_music_user_token: Optional[str] = None
    # Security
    api_key: Optional[str] = None

class SearchResult(BaseModel):
    video_id: str
    title: str
    artist: Optional[str] = None
    channel: str
    duration: str
    thumbnail: str
    is_playlist: bool = False
    video_count: Optional[int] = None
    # Multi-source support
    source: str = "youtube"  # Registry source ID
    source_url: Optional[str] = None  # Full URL for non-YouTube sources
    quality: Optional[str] = None  # e.g., None for YouTube, format string for others
    relevance_score: int = 40  # Artist/title/duration/source rank; higher is better
    pinned: bool = False  # the pasted link's own result, shown first whatever its score
    # 0 = source declined to say (YouTube/SoundCloud), 1-5 = the shared tier
    # scale in constants.py. Drives the UI's minimum-quality filter.
    quality_tier: int = 0
    slskd_username: Optional[str] = None
    slskd_filename: Optional[str] = None
    slskd_size: Optional[int] = None
    album: Optional[str] = None
    album_id: Optional[str] = None  # the source's own id for it, where the source lists albums
    year: Optional[int] = None
    size_bytes: Optional[int] = None  # File size where the source declares one
    bitrate: Optional[int] = None     # kbps, declared or worked out from size/duration
    match_confidence: Optional[float] = None  # 0.0-1.0, Soulseek path scoring only
    queue_length: Optional[int] = None  # Soulseek peer queue depth at search time
    explicit: Optional[bool] = None

class BlacklistRequest(BaseModel):
    """Report a bad track / block an uploader."""
    job_id: Optional[str] = None
    video_id: Optional[str] = None
    uploader: Optional[str] = None
    source: str = "youtube"  # Registry source ID
    reason: str = "other"  # wrong_track, poor_quality, slowed_pitched, contentid, other
    note: Optional[str] = None  # Optional free-text detail
    block_uploader: bool = False  # Also blacklist the uploader

class TestSlskdRequest(BaseModel):
    url: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    downloads_path: Optional[str] = None

class TestProwlarrRequest(BaseModel):
    url: Optional[str] = None
    api_key: Optional[str] = None

class TestSabnzbdRequest(BaseModel):
    url: Optional[str] = None
    api_key: Optional[str] = None
    downloads_path: Optional[str] = None

class TestQbittorrentRequest(BaseModel):
    url: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    downloads_path: Optional[str] = None

class TestNavidromeRequest(BaseModel):
    url: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None

class TestListenbrainzRequest(BaseModel):
    token: Optional[str] = None
    url: Optional[str] = None

class LastfmFinishRequest(BaseModel):
    """The token Last.fm handed out at Connect, now approved (we hope) by its owner."""
    token: str = Field(min_length=1, max_length=128)

class TestJellyfinRequest(BaseModel):
    url: Optional[str] = None
    api_key: Optional[str] = None

class TestPlexRequest(BaseModel):
    url: Optional[str] = None
    token: Optional[str] = None

class TestLidarrRequest(BaseModel):
    url: Optional[str] = None
    api_key: Optional[str] = None

class TestAppriseRequest(BaseModel):
    url: Optional[str] = None

class TestEmailRequest(BaseModel):
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    smtp_user: Optional[str] = None
    smtp_pass: Optional[str] = None
    smtp_from: Optional[str] = None
    smtp_to: Optional[str] = None
    smtp_tls: Optional[bool] = None

class TestYouTubeCookiesRequest(BaseModel):
    cookies: Optional[str] = None

class TestSpotifyCookiesRequest(BaseModel):
    cookies: Optional[str] = None

class ConfigCheckRequest(BaseModel):
    changed: Optional[list[str]] = None  # setting keys just saved; None checks everything

class WatchedArtistRequest(BaseModel):
    mbid: str
    name: str
    from_date: str  # YYYY-MM-DD
    refresh_interval_hours: float = 24
    convert_audio: bool = _convert_audio_field()
    auto_add_albums: bool = False  # Seeds current albums as already-seen; only later arrivals get queued
    watch_singles: bool = True  # Off for an albums-only follow, so no singles get hoovered up
    _validate_mbid = field_validator("mbid")(_validate_mbid)

class WatchedArtistUpdate(BaseModel):
    enabled: Optional[bool] = None
    refresh_interval_hours: Optional[float] = None
    convert_audio: Optional[bool] = _convert_audio_field(None)
    from_date: Optional[str] = None
    auto_add_albums: Optional[bool] = None
    watch_singles: Optional[bool] = None
    _validate_from_date = field_validator("from_date")(_validate_from_date)

class AlbumDownloadRequest(BaseModel):
    artist: str
    album_title: str
    # Empty when the album is a source's own (source_id and source_album_id).
    release_mbid: str = ""
    make_m3u: bool = False
    m3u_name: Optional[str] = None
    convert_audio: bool = _convert_audio_field()
    # Set when the grab came from a followed artist's album list, so the album is
    # recorded as already dealt with and auto-add doesn't cheerfully queue it again.
    watch_artist_id: Optional[str] = None
    release_group_mbid: Optional[str] = None
    # Also fetch the album's Dolby Atmos release, into its own folder, if Usenet
    # or torrents have one.
    atmos: bool = False
    # An album a source lists itself, for music MusicBrainz lacks: the source's
    # id and its own id for the album, as a search result's "album_id" gave it.
    source_id: Optional[str] = None
    source_album_id: Optional[str] = None
    # The tracks ticked in the album browser, as places in the release's
    # tracklist (0-based). None means every missing track, as it always has.
    track_indexes: Optional[list[int]] = Field(default=None, max_length=500)
    _validate_release_mbid = field_validator("release_mbid")(_validate_mbid)
    _validate_source_ref = field_validator("source_id", "source_album_id")(_validate_source_ref)


class AlbumResolveRequest(BaseModel):
    """An album to identify: a pasted URL, or a release group already picked."""
    url: Optional[str] = None
    release_group_mbid: Optional[str] = None
    _validate_release_group_mbid = field_validator("release_group_mbid")(_validate_mbid)


class RetagRequest(BaseModel):
    """Apply a MusicBrainz release to one album folder, or to one file (GitLab #114 part 3).

    Exactly one of folder, file, or files, each relative to the music folder.
    A file is a single, usually in a folder of unrelated songs, so it must be on
    the release; track_mbid (a release track ID), or disc and position, pick the
    track when the same recording appears on it twice. files is several singles
    given one release: each must be on it, and one that is not is left alone
    while the rest go ahead. policy maps a field to keep, overwrite, or clear;
    fields left out take the saved defaults. cover keeps the pictures, replaces
    them with the release's front cover, or removes them; names writes artist
    names as the release credits them, as MusicBrainz names the artist, or as
    the artist's English or Latin alias. Left out, both take the saved defaults
    too. recording_mbid, for one file, is the recording it is (a pasted
    recording link), in place of whatever the file carries. Replacing IDs a
    file already carries also needs confirm_replace_ids, because Navidrome
    files play counts under them.
    """
    folder: str | None = Field(None, min_length=1, max_length=1024)
    file: str | None = Field(None, min_length=1, max_length=1024)
    files: list[str] | None = Field(None, min_length=1, max_length=300)
    cover: Literal["keep", "replace", "remove"] | None = None
    names: Literal["credited", "musicbrainz", "alias"] | None = None
    release_mbid: str
    policy: dict[str, str] = Field(default_factory=dict)
    confirm_replace_ids: bool = False
    track_mbid: str | None = None
    recording_mbid: str | None = None
    disc: int | None = Field(None, ge=1, le=999)
    position: int | None = Field(None, ge=1, le=9999)
    _validate_release_mbid = field_validator("release_mbid")(_validate_mbid)
    _validate_track_mbid = field_validator("track_mbid")(_validate_mbid)
    _validate_recording_mbid = field_validator("recording_mbid")(_validate_mbid)

    @model_validator(mode="after")
    def _one_target(self):
        if sum(1 for target in (self.folder, self.file, self.files) if target) != 1:
            raise ValueError("Give exactly one of folder, file, or files")
        if any(not name or len(name) > 1024 for name in self.files or ()):
            raise ValueError("Each of files must be a path of 1 to 1024 characters")
        if not self.file and (self.track_mbid or self.disc or self.position or self.recording_mbid):
            raise ValueError("track_mbid, recording_mbid, disc and position only apply to a single file")
        if self.disc and not self.position:
            raise ValueError("A disc needs a position too")
        return self


class RetagDefaultsRequest(BaseModel):
    """Retag's saved defaults: field policies, the cover choice, and how artist
    names are written. Saved for this account; RETAG_DEFAULT_POLICY overrides."""
    policy: dict[str, str] = Field(default_factory=dict)
    cover: Literal["keep", "replace", "remove"] = "keep"
    names: Literal["credited", "musicbrainz", "alias"] = "credited"


class RetryMissingTrackRequest(BaseModel):
    artist: str
    title: str

class OrphanMoveRequest(BaseModel):
    """Absolute paths of orphaned playlist files to move into Singles"""
    files: list[str]


class MaintenanceRequest(BaseModel):
    action: str
    statuses: list[str] = Field(default_factory=list)
    confirm: bool = False

class QueueMissingTrackCandidateRequest(BaseModel):
    artist: str
    title: str
    video_id: str
    source: str = "youtube"
    source_url: Optional[str] = None
    slskd_username: Optional[str] = None
    slskd_filename: Optional[str] = None
    slskd_size: Optional[int] = None


class QueueRescueCandidateRequest(BaseModel):
    candidate_key: str = Field(..., min_length=8, max_length=64)


class ResolveUnsureRequest(BaseModel):
    """Same: the library's copy is the track. Different: go and get it.

    No job_ids means every Unsure job the caller can see.
    """
    verdict: Literal["same", "different"]
    job_ids: Optional[list[str]] = Field(None, max_length=2000)

class NamingPreviewRequest(BaseModel):
    """Templates and folders as the Settings form has them, unsaved."""
    singles_template: Optional[str] = Field(default=None, max_length=1000)
    albums_template: Optional[str] = Field(default=None, max_length=1000)
    singles_subdir: Optional[str] = Field(default=None, max_length=1000)
    albums_subdir: Optional[str] = Field(default=None, max_length=1000)


class PatchTagsRequest(BaseModel):
    artist: str = Field(..., min_length=1, max_length=200)
    title: str = Field(..., min_length=1, max_length=200)
    album: str = Field("", max_length=200)
    album_artist: str = Field("", max_length=200)
    year: str = Field("", max_length=4)
    track_number: Optional[int] = Field(None, ge=1, le=999)
    track_total: Optional[int] = Field(None, ge=1, le=999)
    # The full editor's edits, {field key: text}, only for fields that changed;
    # "" removes the tag. When present it replaces album, album_artist, year and
    # the track numbers above, which the full editor does not use.
    fields: Optional[dict[str, str]] = None

class ExploreRequest(BaseModel):
    artist: str
    mode: str = "easy"   # easy / medium / hard
    limit: int = 25


# Auth and user management models

class LoginRequest(BaseModel):
    username: str
    password: str

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str

class CreateUserRequest(BaseModel):
    username: str
    password: str
    role: str = "user"

class SetUserPasswordRequest(BaseModel):
    new_password: str

class SetUserRoleRequest(BaseModel):
    role: str


class DownloadTokenRequest(BaseModel):
    job_id: str


class M3uEntryPick(BaseModel):
    """One row of an edited playlist: an existing entry by position, or a library file."""
    index: Optional[int] = None
    file: Optional[str] = None


class M3uSaveRequest(BaseModel):
    path: str
    mtime_ns: str
    entries: list[M3uEntryPick]
    # Keep the server's version as an earlier one even if this save only adds
    # tracks: a phone settling a conflict with its offline copy sends it.
    keep_version: bool = False


class M3uCreateRequest(BaseModel):
    name: str
    copy_from: Optional[str] = None
    mtime_ns: Optional[str] = None
    entries: Optional[list[M3uEntryPick]] = None


class CastLinkRequest(BaseModel):
    """A track to cast: the same choices as /api/player/stream, made once for the speaker."""
    path: str = Field(min_length=1)
    quality: str = ""
    transcode: bool = False


class ResumeRequest(BaseModel):
    """A player saying where it is, so another can carry on from there."""
    # A random id the player keeps, so it can tell its own record from another's,
    # and a name for people ("Web player", "Pixel 9").
    device_id: str = Field(min_length=1, max_length=64)
    device: str = Field(default="", max_length=60)
    path: str = Field(min_length=1, max_length=4096)
    position_ms: int = Field(default=0, ge=0, le=86_400_000)
    # The queue as library paths, and where the track sits in it. Left out on the
    # periodic position updates, which keep the queue last sent.
    queue: list[str] | None = Field(default=None, max_length=500)
    index: int = Field(default=0, ge=0, le=499)


class PlayedRequest(BaseModel):
    """The native player saying a track was heard: its path and for how long."""
    path: str
    listened_seconds: float = Field(ge=0, le=86400)
    # Only used when the index has no duration for the file.
    duration: float = Field(default=0, ge=0, le=86400)
    # When the play was reported, in seconds since the epoch, for one heard
    # offline and sent once the phone was back. Absent means now.
    played_at: float | None = Field(default=None, ge=0)


class SimilarMixRequest(BaseModel):
    seed_path: str = Field(min_length=1, max_length=4096)
    request_id: str = Field(min_length=1, max_length=128)
    # False plays the mix in the queue only, for the listener to save if they like it.
    save_playlist: bool = True


class TrackRepairSearch(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    query: str = Field(default="", max_length=250)


class TrackRepairChoice(BaseModel):
    index: int = Field(ge=0)


class QueuePlaylistRequest(BaseModel):
    """The player's queue, to be saved as an M3U of this name."""
    name: str
    paths: list[str]


class SavedCheckRequest(BaseModel):
    """The library paths of the native player's saved copies, to be checked against the index."""
    paths: list[str] = Field(max_length=SAVED_CHECK_LIMIT)


class PlaylistAddRequest(BaseModel):
    """One track (library-relative) for the end of an existing M3U (playlists-relative)."""
    path: str
    track: str


class AlbumFillRequest(BaseModel):
    """One album from the Incomplete albums list, as the list named it."""
    folder: str
    album: str
    include_extras: bool = False


class LibraryBinRequest(BaseModel):
    """Library-relative paths from one album (or one artist's loose tracks) for the bin.

    `watched` answers the 409 that names a watched playlist or artist as owner:
    "ignore" never fetches the tracks again, "refetch" lets the next refresh do so.
    The list is not length-capped here so the cap is the route's 400, not a 422.
    """
    paths: list[str]
    watched: Optional[str] = None


class LibraryMatchRequest(BaseModel):
    """Absolute path of a library file chosen to stand in for a missing watched track."""
    path: str
