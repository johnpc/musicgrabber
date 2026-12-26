"""
MusicGrabber - Settings Management

Environment variable > DB value > default hierarchy.
Per-user settings layer sits between env vars and global DB values.
"""

import contextlib
import os
import re
import shutil
from pathlib import Path

from core.constants import (
    BOT_BACKOFF_MIN_SECONDS, BOT_BACKOFF_MAX_SECONDS,
    TIMEOUT_SPOTIFY_BROWSER, SPOTIFY_BROWSER_STALL_SECONDS,
    MUSIC_DIR, DB_PATH, SOUNDCLOUD_DEVICE_DEFAULT,
)
from core.db import db_conn
from core.paths import inside


# Settings whose environment variable has been renamed. The old spelling still
# works so nobody's docker-compose quietly changes behaviour on upgrade; the
# current spelling takes precedence when both are present.
LEGACY_ENV_ALIASES = {
    "default_convert_audio": "DEFAULT_CONVERT_TO_FLAC",
}


# Signed-in accounts opt in with their own scrobbling credentials.
_SINGLE_USER_ENV_KEYS = {
    "listenbrainz_token", "listenbrainz_url", "listenbrainz_user",
    "lastfm_session_key", "lastfm_user",
}


# Media-server credentials and the URL each one belongs to. The shared key goes
# to the shared server and nowhere else (GitLab #125).
_SERVER_CREDENTIALS = {
    "navidrome_user": "navidrome_url", "navidrome_pass": "navidrome_url",
    "jellyfin_api_key": "jellyfin_url",
    "plex_token": "plex_url",
    "lidarr_api_key": "lidarr_url",
}


def _own_server(key: str, user_id: str | None) -> bool:
    """True when this account points the credential's service at a server of its own.

    Such an account gets only the credential it saved itself. Inheriting the
    shared one meant any signed-in user could set their Jellyfin URL to a box
    they control, press Test, and read the admin's API key off the request.
    """
    url_key = _SERVER_CREDENTIALS.get(key)
    if not (user_id and url_key):
        return False
    mine = get_setting(url_key, user_id=user_id).strip().rstrip("/")
    return bool(mine) and mine != get_setting(url_key).strip().rstrip("/")


def _env_setting(key: str, user_id: str | None) -> str | None:
    if user_id is not None and key in _SINGLE_USER_ENV_KEYS:
        return None
    if _own_server(key, user_id):
        return None
    env_key = SETTINGS_SCHEMA.get(key, {}).get("env", key.upper().replace(".", "_"))
    value = os.getenv(env_key)
    legacy_env_key = LEGACY_ENV_ALIASES.get(key)
    if value is None and legacy_env_key:
        value = os.getenv(legacy_env_key)
    return value


def get_setting(key: str, default: str = "", user_id: str | None = None) -> str:
    """Get a setting value.

    Lookup order:
    1. Environment variable, where applicable to this account
    2. user_settings table (if user_id provided and key is a user-scoped setting).
       An empty value there means "use the shared one", except for private keys
       and the few where empty is itself a choice (USER_EMPTY_MEANS_OFF)
    3. Global settings table
    4. Schema default / provided default
    """
    env_value = _env_setting(key, user_id)
    if env_value is not None:
        return env_value

    # Per-user setting (only for user-scoped keys when a user_id is given)
    if user_id and key in USER_SETTINGS_KEYS:
        try:
            with db_conn() as conn:
                row = conn.execute(
                    "SELECT value FROM user_settings WHERE user_id = ? AND key = ?",
                    (user_id, key)
                ).fetchone()
            # Clearing a field stores an empty value rather than removing the row,
            # which used to hide the global one for good: an account with a blank
            # Lidarr URL never asked Lidarr anything, while the URL sat right there.
            if row and row[0] is not None and (
                row[0] != "" or key in USER_PRIVATE_KEYS or key in USER_EMPTY_MEANS_OFF
            ):
                return row[0]
        except Exception:
            pass
        # Private keys don't inherit from global settings; new users start blank.
        # Nor does a server credential once the account has its own server.
        if key in USER_PRIVATE_KEYS or _own_server(key, user_id):
            return default

    # Fall back to global database
    try:
        with db_conn() as conn:
            cursor = conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
            row = cursor.fetchone()
        if row and row[0] is not None:
            return row[0]
    except Exception:
        pass

    return default


def get_setting_bool(key: str, default: bool = False, user_id: str | None = None) -> bool:
    value = get_setting(key, str(default).lower(), user_id=user_id)
    return value.lower() in ("true", "1", "yes", "on")


def get_setting_int(key: str, default: int = 0, user_id: str | None = None) -> int:
    value = get_setting(key, str(default), user_id=user_id)
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def set_setting(key: str, value: str) -> None:
    """Set a global setting value in the database."""
    set_account_settings(None, {key: value})


def set_user_setting(user_id: str, key: str, value: str) -> None:
    """Set a per-user setting in the user_settings table."""
    set_account_settings(user_id, {key: value})


def set_account_settings(user_id: str | None, values: dict[str, str]) -> None:
    """Write related settings together to the same account's settings."""
    with db_conn() as conn:
        if user_id is None:
            conn.executemany("""
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
            """, values.items())
        else:
            conn.executemany("""
                INSERT INTO user_settings (user_id, key, value, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
            """, [(user_id, key, value) for key, value in values.items()])
        conn.commit()


def get_user_settings(user_id: str) -> dict:
    """Get all settings for a specific user from user_settings table."""
    with db_conn() as conn:
        cursor = conn.execute(
            "SELECT key, value FROM user_settings WHERE user_id = ?", (user_id,)
        )
        return {row[0]: row[1] for row in cursor.fetchall()}


def get_all_settings(user_id: str | None = None) -> dict:
    """Get all settings from the database. If user_id given, user_settings override global ones."""
    with db_conn() as conn:
        cursor = conn.execute("SELECT key, value FROM settings")
        result = {row[0]: row[1] for row in cursor.fetchall()}

    if user_id:
        with db_conn() as conn:
            cursor = conn.execute(
                "SELECT key, value FROM user_settings WHERE user_id = ?", (user_id,)
            )
            for row in cursor.fetchall():
                result[row[0]] = row[1]

    return result


def get_private_account_settings(user_id: str | None, *keys: str) -> tuple[str, ...]:
    """Read related private settings from one snapshot, with environment overrides."""
    saved = get_all_settings() if user_id is None else get_user_settings(user_id)
    values = []
    for key in keys:
        env_value = _env_setting(key, user_id)
        values.append(env_value if env_value is not None else (saved.get(key) or ""))
    return tuple(values)


# Settings that belong to each user (stored in user_settings table)
USER_SETTINGS_KEYS = {
    "player_type", "player_enabled",
    "singles_subdir", "playlists_subdir", "albums_subdir", "singles_template", "albums_template", "organise_by_artist", "include_track_number_in_filename", "auto_album_singles", "album_folder_year", "playlist_album_as_name", "edit_any_playlist", "mix_find_new_music",
    "audio_format", "mp3_bitrate", "opus_bitrate", "alac_bitrate", "convert_lossless_only", "normalise_lossy_audio", "auto_import_dir",
    "enable_replaygain", "replaygain_replace_existing",
    "navidrome_url", "navidrome_user", "navidrome_pass", "navidrome_dupe_check",
    "jellyfin_url", "jellyfin_api_key",
    "plex_url", "plex_token",
    "lidarr_url", "lidarr_api_key",
    "notify_on", "telegram_webhook_url", "apprise_url",
    "smtp_host", "smtp_port", "smtp_user", "smtp_pass", "smtp_from", "smtp_to", "smtp_tls",
    "youtube_cookies",
    "spotify_cookies", "spotify_cookies_expired",
    "apple_music_user_token",
    "webhook_url",
    "listenbrainz_token", "listenbrainz_url", "listenbrainz_user",
    "lastfm_session_key", "lastfm_user",
    "retag_default_policy",
}

# These user-scoped keys are personal credentials; a new user with no explicit value
# should get a blank default rather than inheriting whatever the global setting says.
# (Navidrome/Jellyfin/Plex are NOT in this set: shared server, shared library.)
USER_PRIVATE_KEYS = {
    "notify_on", "telegram_webhook_url", "apprise_url",
    "smtp_host", "smtp_port", "smtp_user", "smtp_pass", "smtp_from", "smtp_to", "smtp_tls",
    "webhook_url",
    "youtube_cookies",
    "spotify_cookies", "spotify_cookies_expired",
    "apple_music_user_token",
    "listenbrainz_token", "listenbrainz_url", "listenbrainz_user",
    "lastfm_session_key", "lastfm_user",
}

# User-scoped keys where an empty value is a choice, not an absence: no separate
# Playlists folder, no Music import. Every other non-private key falls back to
# the global value when a user's own is empty.
USER_EMPTY_MEANS_OFF = {"playlists_subdir", "auto_import_dir"}

# Define all configurable settings with their types and defaults
SETTINGS_SCHEMA = {
    # General
    "player_type": {"type": "str", "default": "native", "env": "PLAYER_TYPE"},
    # Off hides the headphones button for that account (GitLab #122). Hiding only.
    "player_enabled": {"type": "bool", "default": True, "env": "PLAYER_ENABLED"},
    "music_dir": {"type": "str", "default": "/music", "env": "MUSIC_DIR"},
    "enable_musicbrainz": {"type": "bool", "default": True, "env": "ENABLE_MUSICBRAINZ"},
    # Release details (label, catalogue number, barcode, original date, sort
    # names and friends) alongside the MusicBrainz IDs every download gets.
    "musicbrainz_full_tags": {"type": "bool", "default": False, "env": "MUSICBRAINZ_FULL_TAGS"},
    # A genre tag on each download, from what the MusicBrainz or Apple Music lookup
    # already found, and never over a genre the file already has. "Songs like
    # this one" ranks on genre, so this is on unless someone says otherwise.
    "write_genre_tag": {"type": "bool", "default": True, "env": "WRITE_GENRE_TAG"},
    # Retag's defaults (GitLab #114): field policies, plus "cover" and "names",
    # as one JSON object. Saved from the Retag panel; the env var locks it.
    "retag_default_policy": {"type": "str", "default": "", "env": "RETAG_DEFAULT_POLICY"},
    "enable_deezer_metadata": {"type": "bool", "default": True, "env": "ENABLE_DEEZER_METADATA"},
    "enable_lyrics": {"type": "bool", "default": True, "env": "ENABLE_LYRICS"},
    # Ask GitLab, at most twice a day, whether a newer release exists, and say so
    # above the search box. On by default; off means MusicGrabber never asks.
    "update_check_enabled": {"type": "bool", "default": True, "env": "UPDATE_CHECK_ENABLED"},
    "default_convert_audio": {"type": "bool", "default": False, "env": "DEFAULT_CONVERT_AUDIO"},
    "audio_format": {"type": "str", "default": "opus", "env": "AUDIO_FORMAT"},
    "mp3_bitrate": {"type": "str", "default": "v2", "env": "MP3_BITRATE"},
    "opus_bitrate": {"type": "str", "default": "256k", "env": "OPUS_BITRATE"},
    "alac_bitrate": {"type": "str", "default": "lossless", "env": "ALAC_BITRATE"},
    # When converting, leave already-lossy sources (MP3, AAC, an existing Opus...)
    # exactly as delivered rather than re-encoding them into another lossy format.
    # Only lossless sources (FLAC, ALAC, WAV) get converted. Off by default, since
    # "Convert to" has always meant "convert everything" until now (GitLab #92).
    "convert_lossless_only": {"type": "bool", "default": False, "env": "CONVERT_LOSSLESS_ONLY"},
    "min_audio_bitrate": {"type": "int", "default": 0, "env": "MIN_AUDIO_BITRATE"},
    "lyrics_preference": {"type": "str", "default": "none", "env": "LYRICS_PREFERENCE"},
    # Reject live versions. Off by default; opt-in, and deliberately so since it's
    # destructive (bins a confidently-identified live recording and tries again).
    "reject_live_versions": {"type": "bool", "default": False, "env": "REJECT_LIVE_VERSIONS"},
    # Same idea, but for whatever else the user cannot be doing with: a comma-separated
    # list such as "demo, acoustic, radio edit, remix". Only matched inside a version
    # annotation, so "Demolition Man" survives the word "demo" (GitLab #96).
    "reject_version_keywords": {"type": "str", "default": "", "env": "REJECT_VERSION_KEYWORDS"},
    # Album, bulk and watched downloads already know who the track is by. Strict
    # mode refuses to file one under that artist unless a fingerprint, the expected
    # length or the source's own metadata confirms it. Manual picks are never
    # affected. The fingerprint verdict applies even when this is off.
    "strict_artist_match": {"type": "bool", "default": True, "env": "STRICT_ARTIST_MATCH"},
    # Stricter matching: bin a file AcoustID confidently names as somebody else's song
    # entirely, different artist and different title. Off by default, because a false
    # reject bins a legitimate obscure track whose fingerprint was filed under the wrong
    # name by whoever submitted it.
    "reject_wrong_songs": {"type": "bool", "default": False, "env": "REJECT_WRONG_SONGS"},
    # Bake EBU R128 loudness normalisation into downloads from lossy web sources
    # (YouTube et al are all over the shop volume-wise). Lossless sources are never
    # touched; their masters stay exactly as mastered. Off by default.
    "normalise_lossy_audio": {"type": "bool", "default": False, "env": "NORMALISE_LOSSY_AUDIO"},
    # Write ReplayGain 2.0 tags on new downloads. Unlike the setting above this
    # never touches a single audio sample; it measures the file and writes the
    # numbers, leaving the player to do the actual turning-down. Off by default.
    "enable_replaygain": {"type": "bool", "default": False, "env": "ENABLE_REPLAYGAIN"},
    # By default existing ReplayGain tags are left well alone, on the grounds
    # that whoever wrote them probably meant it. Turn this on to overwrite.
    "replaygain_replace_existing": {"type": "bool", "default": False, "env": "REPLAYGAIN_REPLACE_EXISTING"},
    # Copy each finished download into this folder (e.g. a mounted macOS Music
    # "Automatically Add to Music" folder) so it imports itself. Empty = off.
    "auto_import_dir": {"type": "str", "default": "", "env": "AUTO_IMPORT_DIR"},
    # Stamp watched-playlist names into the COMMENT tag so macOS Music can build
    # smart playlists off them. Off by default; it writes to every playlist file.
    "playlist_comment_tagging": {"type": "bool", "default": False, "env": "PLAYLIST_COMMENT_TAGGING"},
    # Watched playlists and artists re-fetch a track whose file has vanished from
    # the library. Grand when you have binned a duff rip on purpose; considerably
    # less grand when an external organiser (MusicBee, beets and friends) moves or
    # renames files out from under us, and every refresh dutifully downloads them
    # all over again, forever. Turn this off and a track downloaded once stays
    # downloaded; the Missing panel's per-track Retry is still there if you want
    # one back. On by default, so nothing changes unless you say so.
    "redownload_missing_files": {"type": "bool", "default": True, "env": "REDOWNLOAD_MISSING_FILES"},
    # Track upgrades (Lidarr-style). Off by default; opt-in. The scan flags library
    # files sitting below the quality you already download at, ready for a manual upgrade.
    "enable_track_upgrades": {"type": "bool", "default": False, "env": "ENABLE_TRACK_UPGRADES"},
    "upgrade_scan_interval_hours": {"type": "int", "default": 24, "env": "UPGRADE_SCAN_INTERVAL_HOURS"},
    "auto_upgrade_album_tracks": {"type": "bool", "default": False, "env": "AUTO_UPGRADE_ALBUM_TRACKS"},
    # Ask the FLAC Verifier whether each FLAC is really lossless (library/lossless_check.py).
    # Off by default: about three seconds of CPU a file, and a big library has thousands.
    "lossless_check_enabled": {"type": "bool", "default": False, "env": "LOSSLESS_CHECK_ENABLED"},
    # Listen to the library in the background so "Songs like this one" can tell what sounds
    # like what (library/sound_analysis.py). On by default: it runs at the lowest priority
    # and stands aside for downloads.
    "sound_analysis_enabled": {"type": "bool", "default": True, "env": "SOUND_ANALYSIS_ENABLED"},
    # Off: a pilot of the 400 most-played tracks only, while "Songs like this one" is
    # tuned. Hours of listening on settings that may yet change helps nobody.
    "sound_analysis_whole_library": {"type": "bool", "default": False, "env": "SOUND_ANALYSIS_WHOLE_LIBRARY"},
    "singles_subdir": {"type": "str", "default": "Singles", "env": "SINGLES_SUBDIR"},
    "playlists_subdir": {"type": "str", "default": "", "env": "PLAYLISTS_SUBDIR"},
    "albums_subdir": {"type": "str", "default": "Albums", "env": "ALBUMS_SUBDIR"},
    # Naming templates. Empty means "whatever the old toggles below describe",
    # so an account that never touched one keeps its layout; see
    # downloads/name_templates.py. The toggles stay for that, and for env vars.
    "singles_template": {"type": "str", "default": "", "env": "SINGLES_TEMPLATE"},
    "albums_template": {"type": "str", "default": "", "env": "ALBUMS_TEMPLATE"},
    "organise_by_artist": {"type": "bool", "default": True, "env": "ORGANISE_BY_ARTIST"},
    "include_track_number_in_filename": {"type": "bool", "default": False, "env": "INCLUDE_TRACK_NUMBER_IN_FILENAME"},
    "auto_album_singles": {"type": "bool", "default": False, "env": "AUTO_ALBUM_SINGLES"},
    "album_folder_year": {"type": "bool", "default": False, "env": "ALBUM_FOLDER_YEAR"},
    "playlist_album_as_name": {"type": "bool", "default": False, "env": "PLAYLIST_ALBUM_AS_NAME"},
    # Playlists filed outside the playlist folders: edit and bin them like your own (on),
    # or play them and leave them exactly as their owner made them (off).
    "edit_any_playlist": {"type": "bool", "default": True, "env": "EDIT_ANY_PLAYLIST"},
    # Songs like this one: also fetch new music for the mix (on), or keep it to the library (off).
    "mix_find_new_music": {"type": "bool", "default": True, "env": "MIX_FIND_NEW_MUSIC"},
    "singles_only_mode": {"type": "bool", "default": False, "env": "SINGLES_ONLY_MODE"},
    # Albums as individual tracks (GitLab #105). Global and admin-only: it is a
    # property of how the library is laid out, not of who is asking.
    "album_tracks_from_library": {"type": "bool", "default": False, "env": "ALBUM_TRACKS_FROM_LIBRARY"},
    "file_permissions": {"type": "str", "default": "666", "env": "FILE_PERMISSIONS"},
    # Soulseek/slskd
    "slskd_url": {"type": "str", "default": "", "env": "SLSKD_URL"},
    "slskd_user": {"type": "str", "default": "", "env": "SLSKD_USER"},
    "slskd_pass": {"type": "str", "default": "", "env": "SLSKD_PASS", "sensitive": True},
    "slskd_downloads_path": {"type": "str", "default": "", "env": "SLSKD_DOWNLOADS_PATH"},
    # Off by default: taking the file out of slskd's completed folder also takes it
    # out of what you share back to Soulseek, which is a decision for the user, not us.
    "slskd_move_completed": {"type": "bool", "default": False, "env": "SLSKD_MOVE_COMPLETED"},
    # Prowlarr finds album releases on your indexers; SABnzbd downloads them.
    # Imported tracks are moved out of SABnzbd's folder; nothing is ever deleted.
    "prowlarr_url": {"type": "str", "default": "", "env": "PROWLARR_URL"},
    "prowlarr_api_key": {"type": "str", "default": "", "env": "PROWLARR_API_KEY", "sensitive": True},
    "sabnzbd_url": {"type": "str", "default": "", "env": "SABNZBD_URL"},
    "sabnzbd_api_key": {"type": "str", "default": "", "env": "SABNZBD_API_KEY", "sensitive": True},
    "sabnzbd_downloads_path": {"type": "str", "default": "", "env": "SABNZBD_DOWNLOADS_PATH"},
    # qBittorrent downloads the torrents Prowlarr finds. Imported tracks are
    # copied out, never moved, so everything keeps seeding.
    "qbittorrent_url": {"type": "str", "default": "", "env": "QBITTORRENT_URL"},
    "qbittorrent_username": {"type": "str", "default": "", "env": "QBITTORRENT_USERNAME"},
    "qbittorrent_password": {"type": "str", "default": "", "env": "QBITTORRENT_PASSWORD", "sensitive": True},
    "qbittorrent_downloads_path": {"type": "str", "default": "", "env": "QBITTORRENT_DOWNLOADS_PATH"},
    # Navidrome
    "navidrome_url": {"type": "str", "default": "", "env": "NAVIDROME_URL"},
    "navidrome_user": {"type": "str", "default": "", "env": "NAVIDROME_USER"},
    "navidrome_pass": {"type": "str", "default": "", "env": "NAVIDROME_PASS", "sensitive": True},
    # Jellyfin
    "jellyfin_url": {"type": "str", "default": "", "env": "JELLYFIN_URL"},
    "jellyfin_api_key": {"type": "str", "default": "", "env": "JELLYFIN_API_KEY", "sensitive": True},
    # Plex
    "plex_url": {"type": "str", "default": "", "env": "PLEX_URL"},
    "plex_token": {"type": "str", "default": "", "env": "PLEX_TOKEN", "sensitive": True},
    # Lidarr
    "lidarr_url": {"type": "str", "default": "", "env": "LIDARR_URL"},
    "lidarr_api_key": {"type": "str", "default": "", "env": "LIDARR_API_KEY", "sensitive": True},

    # External scrobbling. The token, server, and Last.fm session are each account's
    # own; the Last.fm API key and secret belong to the install and an admin sets them.
    "listenbrainz_token": {"type": "str", "default": "", "env": "LISTENBRAINZ_TOKEN", "sensitive": True},
    "listenbrainz_url": {"type": "str", "default": "", "env": "LISTENBRAINZ_URL"},
    "listenbrainz_user": {"type": "str", "default": "", "env": "LISTENBRAINZ_USER"},
    "lastfm_api_key": {"type": "str", "default": "", "env": "LASTFM_API_KEY", "sensitive": True},
    "lastfm_api_secret": {"type": "str", "default": "", "env": "LASTFM_API_SECRET", "sensitive": True},
    "lastfm_session_key": {"type": "str", "default": "", "env": "LASTFM_SESSION_KEY", "sensitive": True},
    "lastfm_user": {"type": "str", "default": "", "env": "LASTFM_USER"},
    # Duplicate checking
    "skip_dupes": {"type": "bool", "default": True, "env": "SKIP_DUPES"},
    "navidrome_dupe_check": {"type": "bool", "default": True, "env": "NAVIDROME_DUPE_CHECK"},
    # Notifications
    "notify_on": {"type": "str", "default": "playlists,bulk,errors", "env": "NOTIFY_ON"},
    "telegram_webhook_url": {"type": "str", "default": "", "env": "TELEGRAM_WEBHOOK_URL", "sensitive": True},
    "apprise_url": {"type": "str", "default": "", "env": "APPRISE_URL", "sensitive": True},
    "smtp_host": {"type": "str", "default": "", "env": "SMTP_HOST"},
    "smtp_port": {"type": "int", "default": 587, "env": "SMTP_PORT"},
    "smtp_user": {"type": "str", "default": "", "env": "SMTP_USER"},
    "smtp_pass": {"type": "str", "default": "", "env": "SMTP_PASS", "sensitive": True},
    "smtp_from": {"type": "str", "default": "", "env": "SMTP_FROM"},
    "smtp_to": {"type": "str", "default": "", "env": "SMTP_TO"},
    "smtp_tls": {"type": "bool", "default": True, "env": "SMTP_TLS"},
    # AcoustID fingerprinting
    "acoustid_api_key": {"type": "str", "default": "0NILMQojj4", "env": "ACOUSTID_API_KEY"},
    # Search sources
    "source_youtube_enabled": {"type": "bool", "default": True, "env": "SOURCE_YOUTUBE_ENABLED"},
    "source_soundcloud_enabled": {"type": "bool", "default": True, "env": "SOURCE_SOUNDCLOUD_ENABLED"},
    "soundcloud_device_file": {"type": "str", "default": str(SOUNDCLOUD_DEVICE_DEFAULT), "env": "SOUNDCLOUD_DEVICE_FILE"},
    "source_zvu4no_enabled": {"type": "bool", "default": True, "env": "SOURCE_ZVU4NO_ENABLED"},
    "source_jiosaavn_enabled": {"type": "bool", "default": True, "env": "SOURCE_JIOSAAVN_ENABLED"},
    "source_soulseek_enabled": {"type": "bool", "default": False, "env": "SOURCE_SOULSEEK_ENABLED"},
    "source_monochrome_enabled": {"type": "bool", "default": False, "env": "SOURCE_MONOCHROME_ENABLED"},
    "source_zarz_enabled": {"type": "bool", "default": True, "env": "SOURCE_ZARZ_ENABLED"},
    "source_prowlarr_enabled": {"type": "bool", "default": False, "env": "SOURCE_PROWLARR_ENABLED"},
    "source_torrents_enabled": {"type": "bool", "default": False, "env": "SOURCE_TORRENTS_ENABLED"},
    "source_offline_fallback": {"type": "bool", "default": True, "env": "SOURCE_OFFLINE_FALLBACK"},
    "youtube_requested_video_fallback": {"type": "bool", "default": False, "env": "YOUTUBE_REQUESTED_VIDEO_FALLBACK"},
    "source_health_checks_enabled": {"type": "bool", "default": True, "env": "SOURCE_HEALTH_CHECKS_ENABLED"},
    "source_health_check_interval_minutes": {"type": "int", "default": 10, "env": "SOURCE_HEALTH_CHECK_INTERVAL_MINUTES"},
    "source_health_cooldown_minutes": {"type": "int", "default": 10, "env": "SOURCE_HEALTH_COOLDOWN_MINUTES"},
    "search_concurrency": {"type": "int", "default": 1, "env": "SEARCH_CONCURRENCY"},
    # YouTube
    "youtube_cookies": {"type": "str", "default": "", "env": "YOUTUBE_COOKIES", "sensitive": True},
    "youtube_bot_backoff_min": {"type": "int", "default": BOT_BACKOFF_MIN_SECONDS, "env": "YOUTUBE_BOT_BACKOFF_MIN"},
    # Spotify
    "spotify_cookies": {"type": "str", "default": "", "sensitive": True},
    "spotify_cookies_expired": {"type": "bool", "default": False},
    # Apple Music
    "apple_music_user_token": {"type": "str", "default": "", "sensitive": True},
    "youtube_bot_backoff_max": {"type": "int", "default": BOT_BACKOFF_MAX_SECONDS, "env": "YOUTUBE_BOT_BACKOFF_MAX"},
    "spotify_browser_timeout_seconds": {
        "type": "int",
        "default": TIMEOUT_SPOTIFY_BROWSER,
        "env": "SPOTIFY_BROWSER_TIMEOUT_SECONDS",
    },
    "spotify_browser_stall_seconds": {
        "type": "int",
        "default": SPOTIFY_BROWSER_STALL_SECONDS,
        "env": "SPOTIFY_BROWSER_STALL_SECONDS",
    },
    # Webhooks
    "webhook_url": {"type": "str", "default": "", "env": "WEBHOOK_URL", "sensitive": True},
    # Downloads
    "max_concurrent_downloads": {"type": "int", "default": 3, "env": "MAX_CONCURRENT_DOWNLOADS"},
    # Security
    "api_key": {"type": "str", "default": "", "env": "API_KEY", "sensitive": True},
}

# Masked in GET /api/settings. The schema flag is the one source of truth; an
# Apprise or webhook URL carries a token as often as not.
SENSITIVE_SETTINGS = {key for key, schema in SETTINGS_SCHEMA.items() if schema.get("sensitive")}


def _get_typed_setting(key: str, user_id: str | None = None):
    """Get a setting with proper type conversion based on schema."""
    schema = SETTINGS_SCHEMA.get(key, {"type": "str", "default": ""})
    default = schema["default"]
    if schema["type"] == "bool":
        return get_setting_bool(key, default, user_id=user_id)
    elif schema["type"] == "int":
        return get_setting_int(key, default, user_id=user_id)
    return get_setting(key, default, user_id=user_id)


def _is_env_override(key: str, user_id: str | None = None) -> bool:
    """Check if a setting is being overridden by an environment variable."""
    return _env_setting(key, user_id) is not None


def _join_within_music_dir(music_dir: Path, subdir: str, label: str) -> Path:
    """Join a user-supplied subfolder onto the music root, and insist it stays there.

    Every one of these subdir strings is typed by a user, so "Singles" and
    "../../etc" arrive through exactly the same door. pathlib is no help on its
    own: joining an absolute path throws the root away entirely, and ".." hops
    are cheerfully honoured.

    Both sides are resolved before comparing, because a lexical prefix check
    believes whatever a symlink tells it. The path handed back is the unresolved
    join, though, so installs where /music is itself a symlink keep the paths
    they already have in the database.

    Raises ValueError rather than quietly rewriting the value; silently writing
    somewhere other than where you were asked to is how libraries go missing.
    """
    candidate = music_dir / subdir
    if not inside(candidate, music_dir):
        raise ValueError(
            f"{label} must stay inside the music directory "
            f"({subdir!r} lands outside {music_dir})"
        )
    return candidate


def _safe_library_dir(music_dir: Path, subdir: str, label: str, default: str) -> Path:
    """Contained join for a *settings*-derived folder, falling back if it escapes.

    These three run at import time (app.py makes the Singles directory before it
    does anything else), so raising here would stop a container booting over a
    setting nobody can reach the UI to fix. A stored value that escapes is a
    misconfiguration rather than an attack in progress, so we grumble loudly and
    use the default, which is still safely inside the music root.

    A per-playlist custom folder is different: that one raises, because it
    arrives with a specific job and that job should fail rather than land
    somewhere else entirely.
    """
    try:
        return _join_within_music_dir(music_dir, subdir, label)
    except ValueError as e:
        print(f"[settings] {e}; using the default {default!r} instead")
        return music_dir / default


def get_singles_dir(user_id: str | None = None) -> Path:
    """Get the singles download directory for a user (or global default).

    A value of "." means the music root itself (no subfolder).
    """
    music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    subdir = get_setting("singles_subdir", "Singles", user_id=user_id).strip() or "Singles"
    if subdir == ".":
        return music_dir
    return _safe_library_dir(music_dir, subdir, "Singles folder", "Singles")


def resolve_custom_subdir(custom_subdir: str, user_id: str | None = None) -> Path:
    """Resolve a per-playlist custom subdir string to an absolute path under music_dir."""
    music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    subdir = custom_subdir.strip()
    if subdir in ("", "."):
        return music_dir
    return _join_within_music_dir(music_dir, subdir, "Custom playlist folder")


def get_playlists_dir(user_id: str | None = None) -> Path | None:
    """Get the playlists download directory for a user, or None if disabled."""
    music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    subdir = get_setting("playlists_subdir", "", user_id=user_id).strip()
    if not subdir:
        return None  # Feature disabled, fall back to Singles behaviour
    if subdir == ".":
        return music_dir
    try:
        return _join_within_music_dir(music_dir, subdir, "Playlists folder")
    except ValueError as e:
        # This one is opt-in, so the safe default is "off" rather than a guess
        # at which folder was meant.
        print(f"[settings] {e}; treating the playlists folder as disabled")
        return None


TRASH_ROOT = DB_PATH.parent / ".trash"

# The bin for requests with no account behind them: single-user mode, and the
# API key in multi-user mode. Named, so that no identity ever resolves to
# TRASH_ROOT itself (which holds everyone else's bins as subfolders).
SHARED_TRASH_NAME = "_shared"

# Dropped in TRASH_ROOT while the install is single-user, so a later second
# account can tell "the old single-user bin" from "the API key's bin".
_TRASH_SINGLE_USER_MARKER = ".single-user-bin"

# User ids are the first eight hex digits of a uuid.
_USER_ID_SHAPE = re.compile(r"^[0-9a-f]{8}$")


def get_trash_dir(user_id: str | None = None) -> Path:
    """Get the trash directory for a user.

    Lives under /data rather than the music volume to avoid FUSE/mergerfs
    filesystem quirks that prevent directory listing on some setups.

    Each account gets its own bin. It used to be one shared heap, which meant
    anyone with an account could browse, play, restore or permanently delete
    somebody else's deleted music; restoring was the really cheeky one, since it
    dropped their file into your library. Single-user mode and the API key have
    no user_id, so they share `_shared`. It is deliberately not TRASH_ROOT: that
    folder holds every account's bin, and the API key emptying it would empty
    all of them. migrate_trash_to_per_user() sorts out installs that predate
    this, or that grew a second account after the fact.
    """
    if not user_id:
        return TRASH_ROOT / SHARED_TRASH_NAME
    return TRASH_ROOT / str(user_id)


def _move_trash_files(src: Path, dst: Path) -> int:
    """Move every file under src into the matching spot under dst, then tidy up.

    shutil.move on a directory would nest it inside an existing destination, and
    a trash bin full of `.trash/Singles/Singles/` helps nobody, so this walks
    files instead. Existing destination files win; a duplicate in the bin is not
    worth losing sleep, or the original, over.
    """
    moved = 0
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        target = dst / path.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            continue
        try:
            shutil.move(str(path), str(target))
            moved += 1
        except OSError as e:
            print(f"[trash] Could not migrate {path}: {e}")
    # Sweep up the empty shells left behind, deepest first.
    for path in sorted(src.rglob("*"), reverse=True):
        if path.is_dir():
            with contextlib.suppress(OSError):
                path.rmdir()
    return moved


def _move_trash_entries(entries: list[Path], dst: Path, *, strip_top: bool = False) -> int:
    """Move top-level bin entries (folders or loose files) into dst. Returns files moved.

    A loose `Singles/` keeps its name, because the path below the bin root is
    what Restore maps back into the library. A folder that was only ever a bin
    (a user's, or `_shared`) is `strip_top`: its contents move, its name does not.
    """
    total = 0
    for child in entries:
        if child.is_dir():
            total += _move_trash_files(child, dst if strip_top else dst / child.name)
            with contextlib.suppress(OSError):
                child.rmdir()
        elif child.is_file():
            target = dst / child.name
            if not target.exists():
                dst.mkdir(parents=True, exist_ok=True)
                with contextlib.suppress(OSError):
                    shutil.move(str(child), str(target))
                    total += 1
    return total


def migrate_trash_to_per_user() -> None:
    """Reshape the trash bin to match how many accounts the install has.

    The bin used to be one shared pile, and before that the no-account identity
    used TRASH_ROOT itself. Now every identity has a named folder under it, which
    leaves installs needing a nudge, all idempotent and cheap enough to run at
    every boot:

    * single-user: loose entries at the root predate the `_shared` folder, and
      any per-account folders are left over from a time with more accounts. All
      of it goes into `_shared`, which is where single-user requests look.
    * grew a second account: loose entries at the root predate the split and have
      no owner recorded anywhere, so they go to the first admin. The alternative
      is leaving them on disk but invisible to every single user, which looks
      exactly like MusicGrabber ate them. The same goes for `_shared` if this
      install was single-user at its last boot (see the marker file); otherwise
      `_shared` is the API key's bin and is left well alone.

    Per-account bins are told apart from artist folders by id: a folder named
    for a known account is theirs, and anything shaped like an id (eight hex
    digits) belongs to somebody, so is not touched either.
    """
    try:
        with db_conn() as conn:
            # Every account, deliberately: middleware decides single-user mode
            # on a plain COUNT(*), and if the two disagree we would tidy the bin
            # into a shape the request path cannot find.
            users = conn.execute(
                "SELECT id, role FROM users ORDER BY created_at"
            ).fetchall()
    except Exception as e:
        print(f"[trash] Skipping migration, could not read users: {e}")
        return

    user_ids = {str(row[0]) for row in users}
    shared = TRASH_ROOT / SHARED_TRASH_NAME
    marker = TRASH_ROOT / _TRASH_SINGLE_USER_MARKER

    def loose_entries() -> list[Path]:
        if not TRASH_ROOT.exists():
            return []
        return sorted(
            child for child in TRASH_ROOT.iterdir()
            if child.name not in user_ids
            and child.name not in (SHARED_TRASH_NAME, _TRASH_SINGLE_USER_MARKER)
            and not _USER_ID_SHAPE.match(child.name)
        )

    if len(users) <= 1:
        # Single-user mode: everything belongs to the one account anyway.
        if TRASH_ROOT.exists():
            moved = _move_trash_entries(
                [child for child in sorted(TRASH_ROOT.iterdir()) if child.is_dir() and child.name in user_ids],
                shared,
                strip_top=True,
            )
            moved += _move_trash_entries(loose_entries(), shared)
            if moved:
                print(f"[trash] Moved {moved} file(s) into the shared bin")
        with contextlib.suppress(OSError):
            TRASH_ROOT.mkdir(parents=True, exist_ok=True)
            marker.touch()
        return

    # The first admin comes and collects them.
    admin_id = next((str(row[0]) for row in users if row[1] == "admin"), None)
    if not admin_id:
        return
    admin_dir = TRASH_ROOT / admin_id
    was_single_user = marker.exists()
    total = _move_trash_entries(loose_entries(), admin_dir)
    if was_single_user and shared.is_dir():
        total += _move_trash_entries([shared], admin_dir, strip_top=True)
    if total:
        print(f"[trash] Moved {total} unowned file(s) into the admin's bin")
    if was_single_user:
        with contextlib.suppress(OSError):
            marker.unlink()


def get_albums_dir(user_id: str | None = None) -> Path:
    """Get the albums download directory for a user.

    Files land at: albums_dir / Artist / Album / Track.flac
    Returns music_dir / albums_subdir (default "Albums").
    """
    music_dir = Path(get_setting("music_dir", str(MUSIC_DIR), user_id=user_id))
    subdir = get_setting("albums_subdir", "Albums", user_id=user_id).strip() or "Albums"
    if subdir == ".":
        return music_dir
    return _safe_library_dir(music_dir, subdir, "Albums folder", "Albums")


def get_download_dir(artist: str, user_id: str | None = None, lead: str | None = None) -> Path:
    """The artist's own folder in Singles, or Singles itself for a flat layout.

    /music/Singles/Artist Name/ when the singles naming template starts with an
    {Artist} folder (the default), /music/Singles/Lead Artist/ when it starts
    with {Lead Artist}, and /music/Singles/ when it starts with neither. *lead*
    is MusicBrainz's first credited artist, where the caller knows it; without
    it the lead is read from the credit's text.
    """
    from core.utils import lead_artist, sanitize_filename
    from downloads.name_templates import singles_artist_folder, singles_template
    base = get_singles_dir(user_id=user_id)
    folder = singles_artist_folder(singles_template(user_id))
    if folder == "lead artist":
        return base / sanitize_filename(lead or lead_artist(artist))
    if folder:
        return base / sanitize_filename(artist)
    return base
