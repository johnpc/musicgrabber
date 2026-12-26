# Configuration

Almost everything is set in the **Settings tab**, and nothing needs a
`docker-compose.yml` edit unless you want it locked there. This page covers how
settings are layered, what each Settings pill holds, and every environment
variable.

## How settings are layered

Each setting is looked up in this order, and the first answer wins:

```
Environment variable  (highest priority, locks the UI field)
        ↓
Per-user value        (for user-scoped settings, on multi-user installs)
        ↓
Global value          (set via the Settings tab, stored in the database)
        ↓
Built-in default
```

Settings are stored in the database and persist across container restarts. If you
set a value via environment variable, it takes precedence over the database value
and appears as "locked" in the UI.

### Per-user settings

On a [multi-user install](security.md), each account edits its own slice, which
overrides the shared (global) value for that account alone, and admins also edit the
shared values themselves (see below). Peons use the shared values. Each standard
user, and each admin, can have their own:

- **Library layout:** Singles, Playlists and Albums subfolders, organise by artist,
  track-number filenames, auto-album routing, years on album folders, and
  playlist compilation tagging
- **Audio:** output format and bitrates, convert lossless only, loudness
  normalisation, and ReplayGain
- **Player:** show or hide the headphones button; Native or Classic Winamp for it to open
- **Media servers:** Navidrome, Jellyfin, Plex and Lidarr connections, and the
  Navidrome duplicate check
- **Notifications:** triggers, Apprise, Telegram, webhook and SMTP
- **Credentials:** YouTube and Spotify cookies, and the Apple Music user token
- **Scrobbling:** the ListenBrainz token and server, and the Last.fm connection
  (the Last.fm API key and secret are shared and admin-only)

The music folder itself is shared; each user's subfolders sit inside it.
Notifications, credentials, and scrobbling are private: a user who has not set their own gets a
blank, never the admin's. Everything else falls back to the global value whenever a
user's own is empty, so clearing a field means "use the shared one". That suits the
media-server connections in particular, since it is one server and one library
either way. Point your Navidrome, Jellyfin, Plex or Lidarr URL at a different server,
though, and that connection only uses the API key, token or login you save for it
yourself: the shared credential, environment variable included, never goes to a
server it was not set up for. The exceptions are the Playlists folder and the Music import folder,
where empty means "none". The Music import folder copies outside the library and
replaces same-named files there, so only an admin can set it. An environment
variable still beats everyone.

Once there is a second account, Save writes each person's own values, admins
included. To change a shared value, an admin picks **Shared defaults** at the top of
Settings (beside **My settings**, which is where it starts): the form then shows and
saves what every account uses where it has no value of its own. Settings that are
not per-account (sources, matching, the scheduler and the like) are the same in both
views. Leaving the Settings tab while it shows the shared defaults puts it back on
your own, unless there are unsaved changes. Over the API, it is `?scope=shared` on
`GET` and `PUT /api/settings`, for admins only.

## The Settings tab

On a phone the tabs move to a bar along the bottom of the screen, and Settings and
Stats, which it has no room for, are in the menu at the top right, along with the
player, the theme, the version, and Sign out.

The Settings tab is split into five pills, which stay at the top of the screen as
you scroll, and your browser remembers which one you were last in. Every setting
stays in the page whichever pill is showing, so **Save Settings** always saves the
lot. On desktop, the **Back to top** arrow appears at the right of the save bar
once you scroll down. It takes you to the top with the same pill selected.

**Save Settings** stays off until your settings have loaded, so a bad connection cannot
save a blank form over them. If they fail to load, open another tab and come back to
try again.

<img src="../assets/SettingsTab.png" alt="The Settings tab, on its Downloads pill" width="560">

**Downloads**
- **Search**: the desktop Preview button, plus the search sources: enable/disable YouTube, SoundCloud, zvu4no, JioSaavn, Soulseek, Monochrome, and Zarz, plus Prowlarr (Usenet) and Torrents for whole albums only; configure cross-source fallback, automatic health checks, and a per-provider search limit from 1–5 (default 1). Soulseek, Prowlarr and Torrents are disabled by default. An off-by-default YouTube playlist option can use the exact upstream video only after every confident alternative fails. Download concurrency remains deliberately internal and conservative
- **Matching and Metadata** (admin only): duplicate skipping, re-downloading missing files, MusicBrainz and Apple Music metadata, lyrics fetching, playlist names in the Comment tag, live-version and other-version rejection, and the AcoustID key
- **Audio**: Keep source or convert to FLAC, AIFF, ALAC/AAC-in-M4A, Opus, or MP3 (with MP3/Opus/ALAC quality presets), optional loudness normalisation, ReplayGain tags, minimum bitrate, and track upgrades (scan the library for files below the configured quality tier, and how often)
- **Blacklist** (admin only): view and manage reported tracks and blocked uploaders

**Library**
- **Layout**: auto-album routing, playlist compilation tagging, singles-only mode, and albums as individual tracks
- **Folders**: Singles, Playlists, and Albums subfolders, the [naming templates](file-organisation.md#naming-templates) for singles and albums, automatic Music import, and file permissions

**Connections**
- **Navidrome**: URL and credentials for library refresh
- **Jellyfin**: URL and API key for library refresh
- **Plex**: URL and token for library refresh
- **Lidarr**: URL and API key for duplicate lookups
- **ListenBrainz**: your user token, and optionally a compatible server, for [scrobbling](integrations.md#scrobbling-listenbrainz-and-lastfm) what Native plays
- **Last.fm**: connect your own Last.fm for scrobbling; the API key and shared secret it needs are an admin's to set
- **YouTube**: upload browser cookies for authenticated downloads and playlist fetching; see [YouTube cookies](integrations.md#youtube-cookies)
- **Spotify**: upload browser cookies to access private playlists, plus the advanced browser timeouts for very large playlists; see [Spotify private playlists](bulk-import.md#spotify-private-playlists-and-personal-library)
- **Apple Music**: add a user token for private library playlists
- **Soulseek (slskd)**: URL, credentials, downloads path, and whether to move completed files out of slskd rather than copy them
- **Prowlarr, SABnzbd and qBittorrent (albums)**: each one's address and key (or qBittorrent's login) with its own Test button, and SABnzbd's completed folder and qBittorrent's download folder as MusicGrabber sees them
- **SoundCloud**: an optional Device File path and Test Downloads button for protected audio. Drop your own `device.wvd` into the `soundcloud` folder in the data mount, or enter another container path; see [SoundCloud setup](integrations.md#soundcloud-protected-downloads)
- **Monochrome**: a Test Downloads button that checks both the official FLAC API and Indiachrome AAC/MP3 backup, then proves a complete download, and **Verify in Your Browser** for when MusicGrabber cannot pass Monochrome's [playback check](search-and-download.md#monochromes-playback-check) itself. There is no custom URL field; other frontends may use different protocols

**Notifications**
- Apprise URL, Telegram webhook, generic webhook URL, and SMTP settings; see [Notifications](notifications.md)

**System**
- **Appearance**: the font for the whole app and both players. It applies as soon as you pick it, needs no Save, and is kept per browser. See [Font choice](#font-choice)
- **Player**: **Show the player** (on by default) controls whether the headphones button appears in your header; off hides it, and the Play buttons on playlists and lyric results, for your account only. The button opens Native unless **Classic Winamp Player** is on. Save, then open the player to switch. Both are per-user choices; [Player](player.md) covers both interfaces
- **Updates** (admin only): whether to check GitLab for new releases
- **User Management** (admin only): create and manage user accounts, reset passwords
- **Security**: API key for authentication, and changing your own password
- **Maintenance** (admin only): preview and remove orphaned watched imports, clear selected Queue-history states, reconcile missing files, or rebuild path records from audio beneath the configured Singles, Playlists, and Albums folders. These actions change database records only; they never delete or move library audio
- **Server networking** (admin only): view the configured internal bind address and port, with instructions for changing `LISTEN_PORT` and sharing a VPN container's network; see [Networking](networking.md#vpn-container-networking)

## Check my config

**Check my config**, beside Save Settings, asks every saved setting whether it
actually works, all at once, and lists the answers above the button with any
problems first. **Go** on a problem takes you to the setting. It checks what is
saved, so save first if you have just changed something; it says so if you have
not.

- **Connections:** every one that is set up gets the same test as its own Test button, and the result also appears beside that button
- **Sources against connections:** a source switched on with nothing behind it (Prowlarr on, SABnzbd not set up) is a problem, and a connection set up for a source that is switched off is a warning, since credentials alone switch nothing on
- **The music folder:** that it is mounted from your server rather than living inside the container, that it is still the library it was (not the empty folder under a share that has not mounted; see [Downloads paused](troubleshooting.md#downloads-paused-because-the-music-library-is-not-the-one-it-was)), and that MusicGrabber can write to it, to the `.mg_staging` folder inside it where every download starts, and to the Singles, Albums and Playlists folders
- **Notifications, without sending any:** Apprise must recognise the URL, the mail server must accept the login, Telegram must know the bot and the chat, and a channel with nothing ticked under Notify on is pointed out. The Test buttons beside each channel still send a real one
- **Sources:** any switched-on source that is currently parked

Save Settings runs the same checks on whatever it has just saved, beside the
setting's own Test button, and a toast says when something needs a look. Admins
get everything; standard users get the checks for their own settings.

## Updates, release notes, and the theme

- **Update notice:** when a newer release is out, a banner above the tabs says so, with a link to the changelog. It checks GitLab's public list of release tags, caches successful answers for 12 hours, and retries failed checks after an hour. It sends nothing about you or your library. Dismiss it and it stays away until the next release; switch it off entirely with Check for Updates in Settings or `UPDATE_CHECK_ENABLED=false`. The comparison uses the running version number, so a development build ahead of the latest release sees no banner; an older development build can still see one
- **Release notes:** shown once after each update, and any time from the Settings tab
- **Theme:** follows your system's light or dark setting by default, changing with it; the header button cycles System, Light and Dark, and the choice is saved per browser

## Font choice

In **Settings, System, Appearance**, choose Elms Sans (the default), your system
font, Atkinson Hyperlegible, or OpenDyslexic. The page updates as soon as you pick,
with no Save. Other tabs and both players use the choice when opened or reloaded
in the same browser. Restricted accounts use the browser's current choice.

## Environment variables

Any of these can go in the `environment:` section of your compose file. A variable
that matches a Settings field locks that field in the UI. These are the ones you
are likely to want; a few dozen internal tuneables beyond them live in
[`core/constants.py`](../core/constants.py), and are best left alone unless you
enjoy finding out why they were set that way.

### Container and paths

| Variable | Default | Description |
|----------|---------|-------------|
| `PUID` | `1000` | User ID for file ownership (like *arr stack); low NAS service IDs such as TrueNAS `568` are supported |
| `PGID` | `1000` | Group ID for file ownership (like *arr stack); low NAS service IDs such as TrueNAS `568` are supported |
| `LISTEN_ADDR` | `0.0.0.0` | Bind address for the web service (set `::` for IPv6 environments). A specific address works too, and the container's health check follows it |
| `LISTEN_PORT` | `8080` | Internal web bind port, `1` to `65535`; recreate the container after changing it. With shared VPN networking, publish it on the VPN container. See [VPN-container networking](networking.md#vpn-container-networking) |
| `MUSIC_DIR` | `/music` | Music library root inside container |
| `DB_PATH` | `/data/music_grabber.db` | Main SQLite database path. Nightly snapshots go into the `backups` directory alongside this file |
| `ROOT_PATH` | *(empty)* | URL prefix when serving behind a reverse proxy subpath, e.g. `/musicgrabber`. Your proxy should strip this prefix before forwarding to MusicGrabber |
| `UPDATE_CHECK_ENABLED` | `true` | Check GitLab's public release tags and show a banner when a newer release is out. On Android 14 and later, also check for an [MG Player APK](player.md#opening-it). Successful answers are cached for 12 hours; failures for one hour. `false` means MusicGrabber never asks |
| `PLAYER_ENABLED` | `true` | Show the headphones button in the header. `false` hides it and the other Play buttons that open the player, and nothing else changes: `/player` and `/player2` still answer. Locks Settings, System, Show the player when set; otherwise each account can choose |
| `PLAYER_TYPE` | `native` | Player opened by the headphones button: `native` (`/player2`) or `winamp` (`/player`). Locks Settings, System, Player when set; otherwise each account can choose |

### Audio and conversion

| Variable | Default | Description |
|----------|---------|-------------|
| `DEFAULT_CONVERT_AUDIO` | `false` | Keep the provider's source format by default. Set to `true` to enable conversion to `AUDIO_FORMAT`. Renamed in v4.0.0; the old `DEFAULT_CONVERT_TO_FLAC` still works and never forced FLAC, which is exactly why it was renamed |
| `AUDIO_FORMAT` | `opus` | Output format when conversion is enabled: `flac`, `aiff`, `alac`, `opus`, or `mp3`. AIFF writes uncompressed PCM `.aiff` files, preserving sample rate and known 16/24/32-bit precision; sources without a declared bit depth use 24 bits |
| `MP3_BITRATE` | `v2` | MP3 quality preset: `v2`, `v0`, `320k`, `256k`, `192k`, or `128k` |
| `OPUS_BITRATE` | `256k` | Opus bitrate: `256k`, `192k`, `128k`, or `96k` |
| `ALAC_BITRATE` | `lossless` | ALAC/M4A quality: `lossless` for true ALAC, or `320k`, `256k`, `192k`, `128k` for AAC-in-M4A |
| `CONVERT_LOSSLESS_ONLY` | `false` | When conversion is enabled and the target format is lossy (Opus, MP3, or AAC-in-M4A ALAC), only re-encode lossless sources (FLAC, ALAC, WAV, AIFF, APE, or WavPack). A source that's already lossy is kept as delivered instead of being re-encoded into a different lossy format |
| `MIN_AUDIO_BITRATE` | `0` | Minimum audio bitrate in kbps. Downloads below this are rejected. 0 = disabled. Native lossless audio, including FLAC and AIFF, passes; a converted lossy source is still judged by its original bitrate |
| `REJECT_LIVE_VERSIONS` | `false` | Reject a confidently identified live recording when the query did not request one |
| `LYRICS_PREFERENCE` | `none` | Best-effort lyrics preference for search and automatic downloads. Set to `explicit`, `clean`, or `none`. Other editions can still be downloaded |
| `REJECT_VERSION_KEYWORDS` | - | Comma-separated versions to reject, e.g. `demo, acoustic, radio edit, remix`. Unset with strict artist matching on, automatic downloads use a built-in list: `cover, karaoke, tribute, live, acoustic, unplugged, remix, nightcore, slowed, sped up, 8d, instrumental, ai cover, suno` |
| `REJECT_WRONG_SONGS` | `false` | Reject a download AcoustID is sure is a different song, different artist and different title |
| `STRICT_ARTIST_MATCH` | `true` | Album, bulk and watched downloads must be confirmed as the requested artist (fingerprint, expected length or source metadata) before they are filed and tagged; unconfirmed files go to the Bin. Manual picks are unaffected. A fingerprint naming a different artist is rejected even when this is `false` |
| `STRICT_DURATION_TOLERANCE_SECS` | `8` | How far a strictly matched download may differ from the expected length, in seconds. The tighter of this and `STRICT_DURATION_TOLERANCE_FRAC` applies, with a 2 s floor |
| `STRICT_DURATION_TOLERANCE_FRAC` | `0.05` | The same tolerance as a fraction of the expected length |
| `NORMALISE_LOSSY_AUDIO` | `false` | Apply two-pass EBU R128 loudness normalisation to lossy web sources; lossless sources are untouched |
| `ENABLE_REPLAYGAIN` | `false` | Write ReplayGain 2.0 track gain/peak tags on new downloads. Tags only, the audio is never re-encoded. Album gain and peak are added once every track of an album has landed |
| `REPLAYGAIN_REPLACE_EXISTING` | `false` | Overwrite ReplayGain tags a file already carries. Off by default; existing tags are assumed to be deliberate |
| `REPLAYGAIN_REFERENCE_LUFS` | `-18.0` | ReplayGain reference loudness. The 2.0 spec's value; changing it makes your library disagree with everyone else's |

### Metadata

| Variable | Default | Description |
|----------|---------|-------------|
| `ENABLE_MUSICBRAINZ` | `true` | Enable MusicBrainz metadata lookups |
| `MUSICBRAINZ_FULL_TAGS` | `false` | Also write the release's label, catalogue number, barcode, country, type, status, media, original date, and sort names alongside the [MusicBrainz IDs](audio-quality-and-metadata.md#musicbrainz-ids) every identified download gets |
| `WRITE_GENRE_TAG` | `true` | Tag each download with a genre when the MusicBrainz or Apple Music lookup already found one (no extra lookups are made for it). Only fills a blank: a genre the file arrived with is never replaced. "Songs like this one" ranks on genre |
| `RETAG_DEFAULT_POLICY` | *(unset)* | Retag's defaults as one JSON object: field settings (`keep`, `overwrite` or `clear`), plus `"cover"` (`keep`, `replace` or `remove`) and `"names"` (`credited`, `musicbrainz` or `alias`). For example `{"artist": "overwrite", "names": "alias"}`. Fields left out keep the built-in default. Set, it locks **Save as default** in the Retag panel. See [Artist names](audio-quality-and-metadata.md#apply-a-release-to-an-album-folder) |
| `ENABLE_DEEZER_METADATA` | `true` | Fill album details from Apple Music when MusicBrainz has no suitable release metadata |
| `ENABLE_LYRICS` | `true` | Enable automatic lyrics fetching from LRClib |
| `ACOUSTID_API_KEY` | *(shared built-in)* | AcoustID API key for audio fingerprinting. A shared key is built in but **may hit rate limits**. Register a free key at [acoustid.org](https://acoustid.org/login) and set it here (or via Settings tab) to avoid sharing quota |

### Library layout

| Variable | Default | Description |
|----------|---------|-------------|
| `SINGLES_SUBDIR` | `Singles` | Subfolder under `MUSIC_DIR` for normal single-track downloads. Use `.` for the music root |
| `PLAYLISTS_SUBDIR` | *(empty)* | Optional subfolder under `MUSIC_DIR` for playlist-routed downloads. Empty means playlist files use the Singles layout |
| `ALBUMS_SUBDIR` | `Albums` | Subfolder under `MUSIC_DIR` for album-mode downloads. Use `.` for the music root |
| `SINGLES_TEMPLATE` | *(from the three below)* | How singles are named inside the Singles folder, e.g. `{Artist}/{track} - {Title}`. See [naming templates](file-organisation.md#naming-templates) |
| `ALBUMS_TEMPLATE` | *(from the three below)* | How album folders and tracks are named inside `Albums/Album Artist/`, e.g. `{Album} ({Year})/{track} - {Title}` |
| `ORGANISE_BY_ARTIST` | `true` | Older switch, no longer in Settings: decides the starting templates until one is saved. `false` gives `{Artist} - {Title}` for singles |
| `INCLUDE_TRACK_NUMBER_IN_FILENAME` | `false` | Older switch, no longer in Settings: decides the starting templates until one is saved (adding `{track}`), and still numbers playlist-folder tracks |
| `ALBUM_FOLDER_YEAR` | `false` | Older switch, no longer in Settings: decides the starting albums template until one is saved, giving `{Album} ({Year})` |
| `AUTO_ALBUM_SINGLES` | `false` | If MusicBrainz finds album context for a single or playlist track, move it into `Albums/Artist/Album/` automatically. Playlist tracks only move when the playlist keeps an M3U |
| `PLAYLIST_ALBUM_AS_NAME` | `false` | Tag playlist-routed tracks as one compilation using the playlist name as the album |
| `EDIT_ANY_PLAYLIST` | `true` | Edit, add to, and bin playlists filed outside the playlist folders, as well as play them. Off keeps them read-only |
| `MIX_FIND_NEW_MUSIC` | `true` | Per user. **Songs like this one** also downloads up to eight songs the library lacks. Off keeps a mix to the library: it is ready at once and downloads nothing |
| `SINGLES_ONLY_MODE` | `false` | Hide the album browsing surfaces (Artists and Bulk Import) while keeping single-track auto-album routing available |
| `ALBUM_TRACKS_FROM_LIBRARY` | `false` | Albums as individual tracks: an album download skips any song already anywhere in the library, the same check a single gets, rather than only looking in the album's folder. For libraries an organiser such as beets rearranges; see [Albums](albums.md#albums-as-individual-tracks). Global, admin-only in the UI |
| `FILE_PERMISSIONS` | `666` | File mode applied after downloads. `777` is available for stubborn NAS/share setups |
| `AUTO_IMPORT_DIR` | *(empty)* | Copy completed downloads into this directory, such as macOS Music's Automatically Add folder |
| `PLAYLIST_COMMENT_TAGGING` | `false` | Write watched-playlist names into each track's Comment tag |

### Duplicates and upgrades

| Variable | Default | Description |
|----------|---------|-------------|
| `SKIP_DUPES` | `true` | Skip downloads when a matching local file is already found. Imports also check every track before searching, and ask about near-misses as Unsure |
| `REDOWNLOAD_MISSING_FILES` | `true` | Re-download previously acquired watched-playlist and watched-artist tracks whose files have vanished. Watched playlists can override this individually; `false` leaves previously downloaded tracks alone and keeps manual Retry available |
| `NAVIDROME_DUPE_CHECK` | `true` | Use Navidrome/Subsonic as part of duplicate detection when Navidrome is configured |
| `ENABLE_TRACK_UPGRADES` | `false` | Enable scanning for library files below the configured output quality tier |
| `AUTO_UPGRADE_ALBUM_TRACKS` | `false` | Automatically swap probable lossy album tracks for verified lossless copies. Requires Track Upgrades and Lossless Check. The original goes into quarantine |
| `UPGRADE_SCAN_INTERVAL_HOURS` | `24` | Hours between library health scans for each account: upgrade candidates, the Audit report, and empty files. The name predates the health scan |
| `LOSSLESS_CHECK_ENABLED` | `false` | Check library FLACs and supported lossless downloads for signs they were once lossy ([Lossless check](audio-quality-and-metadata.md#lossless-check)). Two or three seconds of CPU per check, plus time to prepare a temporary FLAC for other formats |
| `LOSSLESS_CHECK_WORKERS` | `2` | FLACs the lossless check reads at once in its background pass over the library. Each is one CPU core while it works; `1` suits a small NAS |
| `SOUND_ANALYSIS_ENABLED` | `true` | Listen to the library in the background, at the lowest CPU and disk priority, so Songs like this one can match by sound ([Sound analysis](library-index.md#sound-analysis)). Waits while downloads, a Bulk Import, or a lossless check are running. Nothing is written to your files. Turn it off and it stops within one track |
| `SOUND_ANALYSIS_WHOLE_LIBRARY` | `false` | Off, sound analysis covers a pilot of your 400 most-played tracks (then the newest), enough to try Songs like this one. On, it works through the whole library, which on a big library and a small computer can take days. Off by default while the feature is tuned |

### Sources and search

| Variable | Default | Description |
|----------|---------|-------------|
| `SOURCE_YOUTUBE_ENABLED` | `true` | Enable YouTube search results |
| `SOURCE_SOUNDCLOUD_ENABLED` | `true` | Enable SoundCloud search results |
| `SOUNDCLOUD_DEVICE_FILE` | `/data/soundcloud/device.wvd` | Optional private device file inside the container; the default follows the directory containing `DB_PATH`. A usable file enables supported protected SoundCloud streams automatically; blank disables that route |
| `SOURCE_ZVU4NO_ENABLED` | `true` | Enable zvu4no search results |
| `SOURCE_JIOSAAVN_ENABLED` | `true` | Enable JioSaavn search results (320 kbps AAC, strongest on Indian music) |
| `SOURCE_SOULSEEK_ENABLED` | `false` | Enable Soulseek/slskd search results. Credentials alone do not enable Soulseek |
| `SOURCE_MONOCHROME_ENABLED` | `false` on new deployments | Enable Monochrome for searches and downloads. Upgrades keep saved settings or the previous default of on |
| `SOURCE_ZARZ_ENABLED` | `true` | Enable Zarz: CD-quality FLAC through the Zarz gateway by both its roads, Tidal and Amazon Music; automatic browser verification and saved sessions. See [Zarz](search-and-download.md#zarz) |
| `TIDAL_CLIENT_ID` | *(empty)* | Client ID of your registered Tidal developer app. Set both Tidal credentials to use the catalogue API as Zarz's primary search route |
| `TIDAL_CLIENT_SECRET` | *(empty)* | Client secret for the same Tidal developer app. Use your deployment's private environment configuration. Zarz searches the browser if either variable is empty |
| `SOURCE_PROWLARR_ENABLED` | `false` | Ask Prowlarr for a Usenet release first whenever an album is downloaded. Albums only; never part of the track search |
| `SOURCE_TORRENTS_ENABLED` | `false` | Ask Prowlarr for a torrent of an album, after Usenet and the Soulseek folder search, and download it through qBittorrent. Albums only; never part of the track search |
| `SOURCE_OFFLINE_FALLBACK` | `true` | Try another enabled source after a download source fails; watched-playlist and bulk-import source allow-lists are still enforced |
| `SOURCE_HEALTH_CHECKS_ENABLED` | `true` | Hide unhealthy sources until a background probe confirms recovery |
| `SOURCE_HEALTH_CHECK_INTERVAL_MINUTES` | `10` | Minutes between scheduled source health probes |
| `SOURCE_HEALTH_COOLDOWN_MINUTES` | `10` | Minimum time a failed source remains parked before it can be probed again |
| `SEARCH_CONCURRENCY` | `1` | Maximum simultaneous searches admitted per provider, from 1 to 5. This does not increase download concurrency |
| `SEARCH_ALL_DEADLINE` | `30` | Maximum collection time for one multi-source search before slow sources are left behind. Per-provider admission is bounded by `SEARCH_CONCURRENCY`, so abandoned calls cannot stack without limit |
| `MAX_CONCURRENT_DOWNLOADS` | `3` | Internal bulk/watched download-worker limit. Kept out of the normal Settings UI to discourage accidental provider hammering |

Monochrome prefers the official `https://apiv2.monochrome.st` API, behind a
[playback check](search-and-download.md#monochromes-playback-check), and uses
Indiachrome's guest relay as a backup: first the 320 kbps AAC its own player
streams, then its MP3. Both use their own fixed protocols; there is no instance
setting to maintain. The MP3 resolver currently requires sign-in, so a track the
relay has no AAC for has no backup. MusicGrabber does not support its accounts.
Primary matches rank as lossless, level with Zarz and Amazon. The primary
sometimes delivers 320 kbps AAC, which is checked and saved as M4A. Backup
matches rank at 320 kbps. A failing backup does not disable a working primary. The former `MONOCHROME_WEB_URL` and
`MONOCHROME_TRACKS_API_URL` environment overrides remain retired and ignored.
See [Monochrome](search-and-download.md#monochrome).

### YouTube and yt-dlp

| Variable | Default | Description |
|----------|---------|-------------|
| `YTDLP_PLAYER_CLIENT` | *(empty)* | Override yt-dlp YouTube player client (expert-only, e.g. `android`, `web,android`) |
| `YTDLP_AUTO_UPDATE` | `true` | Update yt-dlp when the container starts. Bounded to 45s and never fatal; set `false` to pin whatever the image shipped |
| `YOUTUBE_COOKIES` | *(empty)* | Netscape-format cookie file contents, not a file path. Overrides account-specific cookies for yt-dlp. Bulk Import's YouTube Music library picker uses uploaded account cookies in multi-user mode and accepts this setting in single-user mode |
| `YOUTUBE_BOT_BACKOFF_MIN` | `5` | Minimum backoff in seconds before retrying after YouTube bot-detection style failures |
| `YOUTUBE_BOT_BACKOFF_MAX` | `20` | Maximum backoff in seconds before retrying after YouTube bot-detection style failures |
| `YOUTUBE_REQUESTED_VIDEO_FALLBACK` | `false` | After confident alternatives fail for a YouTube playlist track, permit the exact upstream video as the final fallback |

### Spotify and Apple Music

| Variable | Default | Description |
|----------|---------|-------------|
| `SPOTIFY_BROWSER_TIMEOUT_SECONDS` | `180` | Maximum runtime for the headless Spotify playlist browser fallback |
| `SPOTIFY_BROWSER_STALL_SECONDS` | `30` | Abort Spotify browser scrolling after this many seconds without finding more tracks |
| `APPLE_MUSIC_USER_TOKEN` | - | Apple Music user token for private `music.apple.com/library/...` playlists |

### Media servers

| Variable | Default | Description |
|----------|---------|-------------|
| `NAVIDROME_URL` | - | Navidrome server URL (e.g., `http://navidrome:4533`) |
| `NAVIDROME_USER` | - | Navidrome username for API |
| `NAVIDROME_PASS` | - | Navidrome password for API |
| `JELLYFIN_URL` | - | Jellyfin server URL (e.g., `http://jellyfin:8096`) |
| `JELLYFIN_API_KEY` | - | Jellyfin API key for library refresh |
| `PLEX_URL` | - | Plex server URL (e.g., `http://plex:32400`) |
| `PLEX_TOKEN` | - | Plex authentication token for library refresh |
| `LIDARR_URL` | - | Lidarr server URL |
| `LIDARR_API_KEY` | - | Lidarr API key for duplicate lookups |

### Scrobbling

The personal scrobbling variables apply in single-user mode. On a shared
install, each account connects in Settings. The Last.fm API key and shared
secret apply to the whole server. [Scrobbling setup](integrations.md#scrobbling-listenbrainz-and-lastfm).

| Variable | Default | Description |
|----------|---------|-------------|
| `LISTENBRAINZ_TOKEN` | - | ListenBrainz user token; Native's plays are sent there once set |
| `LISTENBRAINZ_URL` | *(listenbrainz.org)* | ListenBrainz API address of a compatible server (Maloja, Koito, your own), the part before `/1/submit-listens` |
| `LISTENBRAINZ_USER` | - | Optional ListenBrainz username when managing the connection through environment variables |
| `LASTFM_API_KEY` | - | Last.fm API key from last.fm/api; without it and the secret nobody can connect Last.fm |
| `LASTFM_API_SECRET` | - | Last.fm shared secret for that key |
| `LASTFM_SESSION_KEY` | - | Existing Last.fm session key to use in single-user mode |
| `LASTFM_USER` | - | Optional Last.fm username when supplying the session key through environment variables |

### Soulseek

| Variable | Default | Description |
|----------|---------|-------------|
| `SLSKD_URL` | - | slskd API URL (e.g., `http://slskd:5030`) |
| `SLSKD_USER` | - | slskd username |
| `SLSKD_PASS` | - | slskd password |
| `SLSKD_DOWNLOADS_PATH` | *(empty)* | Completed-downloads directory as mounted inside MusicGrabber. Set this explicitly for Soulseek downloads; when empty, MusicGrabber tries `/slskd/downloads`, `/app/downloads` and `/downloads` |
| `SLSKD_MOVE_COMPLETED` | `false` | Move completed files out of slskd instead of copying them. Cross-mount moves verify size and SHA-256 before deleting the source. Requires write access to remove slskd's copy; a read-only mount keeps it. Moving removes that copy from slskd's downloads directory |
| `SLSKD_REQUIRE_FREE_SLOT` | `true` | Only show Soulseek results from users with free upload slots |
| `SLSKD_MAX_RETRIES` | `5` | Max retry attempts for failed Soulseek downloads |
| `SLSKD_MATCH_CONFIDENCE_FLOOR` | `0.55` | Minimum Soulseek filename/path match confidence from `0.0` to `1.0`; lower values allow looser matches |

### Usenet and torrents

| Variable | Default | Description |
|----------|---------|-------------|
| `PROWLARR_URL` | *(empty)* | Prowlarr's address, for example `http://prowlarr:9696` |
| `PROWLARR_API_KEY` | *(empty)* | Prowlarr's API key (Settings, General, Security in Prowlarr) |
| `SABNZBD_URL` | *(empty)* | SABnzbd's address, for example `http://sabnzbd:8080` |
| `SABNZBD_API_KEY` | *(empty)* | SABnzbd's API key (Config, General, Security in SABnzbd) |
| `SABNZBD_DOWNLOADS_PATH` | *(empty)* | SABnzbd's completed folder as mounted inside MusicGrabber. Imported tracks are moved out of it; nothing in it is ever deleted |
| `QBITTORRENT_URL` | *(empty)* | qBittorrent's Web UI address, for example `http://qbittorrent:8080` |
| `QBITTORRENT_USERNAME` | *(empty)* | qBittorrent's Web UI username. Leave empty if qBittorrent lets MusicGrabber's network in without a login |
| `QBITTORRENT_PASSWORD` | *(empty)* | qBittorrent's Web UI password |
| `QBITTORRENT_DOWNLOADS_PATH` | *(empty)* | qBittorrent's download folder as mounted inside MusicGrabber, read-only by choice. Tracks are copied out, never moved, so torrents keep seeding |
| `TIMEOUT_PROWLARR_DOWNLOAD` | `3600` | Seconds a Usenet release may take to finish before MusicGrabber gives up on it and tries the next. The job is left in SABnzbd |

### Scheduler and library index

| Variable | Default | Description |
|----------|---------|-------------|
| `WATCHED_PLAYLIST_CHECK_HOURS` | `24` | Maximum time between scheduler sweeps. Shorter per-playlist/per-artist intervals wake sooner; `0` disables automatic checks |
| `WATCHED_HISTORY_RECHECK_HOURS` | `24` | Minimum interval before retrying unresolved append-mode tracks that have left the upstream playlist |
| `WATCHED_REFRESH_STALE_SECONDS` | `1800` | How long before a stuck `running` refresh is auto-failed (seconds) |
| `LIBRARY_RECONCILE_INTERVAL` | `1800` | How often MusicGrabber reconciles deleted/renamed files against the job database (seconds) |
| `LIBRARY_INDEX_DB_PATH` | `/data/music_grabber_library_index.db` | Where the [library index](library-index.md) lives, beside the main database by default. Safe to delete; it rebuilds |
| `LIBRARY_INDEX_RECONCILE_HOURS` | `24` | Hours between reconciling each library root against the disk |
| `LIBRARY_INDEX_START_DELAY` | `300` | Seconds after start-up before the first reconciliation, so it does not race the other schedulers |
| `LIBRARY_INDEX_DELETE_FLOOR` | `0.5` | A walk finding fewer than this fraction of the previous scan's files is refused rather than published as deletions |
| `LIBRARY_INDEX_PROGRESS_SECONDS` | `30` | Seconds between progress lines in the log during a long index build |
| `LIBRARY_MOUNT_CHECK` | `true` | Pause downloads and library work when the music folder is no longer the filesystem it was, such as a NAS share that mounted late. `false` switches the check off, for a setup that trips it on every start; see [Downloads paused because the music library is not the one it was](troubleshooting.md#downloads-paused-because-the-music-library-is-not-the-one-it-was) |

### Notifications

| Variable | Default | Description |
|----------|---------|-------------|
| `NOTIFY_ON` | `playlists,bulk,errors` | Notification triggers (applies to all channels): `singles`, `playlists`, `bulk`, `errors` |
| `APPRISE_URL` | - | Apprise notification URL (covers Gotify, ntfy, Discord, Pushover, Slack, and ~50 others) |
| `TELEGRAM_WEBHOOK_URL` | - | Full Telegram webhook URL (see [Telegram](notifications.md#telegram)) |
| `WEBHOOK_URL` | - | Generic webhook URL; receives JSON POST on download completion/failure |
| `SMTP_HOST` | - | SMTP server hostname |
| `SMTP_PORT` | `587` | SMTP server port |
| `SMTP_USER` | - | SMTP username |
| `SMTP_PASS` | - | SMTP password |
| `SMTP_FROM` | - | From address (defaults to SMTP_USER) |
| `SMTP_TO` | - | Recipient address(es), comma-separated |
| `SMTP_TLS` | `true` | Use STARTTLS |

### Security

| Variable | Default | Description |
|----------|---------|-------------|
| `API_KEY` | - | API key for authentication (see [Multi-User and Security](security.md)) |
| `HTTPS_ONLY` | `false` | Reject non-HTTPS API requests. Useful behind a correctly configured reverse proxy |
| `TRUSTED_PROXIES` | `127.0.0.1,::1` | Comma-separated IPs and/or CIDRs of reverse proxies whose `X-Forwarded-For` and `X-Forwarded-Proto` MusicGrabber believes. Needed when the proxy runs in another container; see [Reverse proxy](networking.md#reverse-proxy). Malformed entries are logged and skipped |
| `OIDC_ENABLED` | `false` | Offer single sign-on through an OpenID Connect provider. Off unless this and `OIDC_ISSUER` and `OIDC_CLIENT_ID` are all set; see [Single sign-on](security.md#single-sign-on-oidc) |
| `OIDC_ISSUER` | - | The provider's issuer URL, no trailing slash, e.g. `https://auth.example.com`. Must match the `issuer` in its discovery document exactly |
| `OIDC_CLIENT_ID` | - | Client id registered with the provider |
| `OIDC_CLIENT_SECRET` | - | Only for a confidential client. Leave empty for a public client using PKCE |
| `OIDC_SCOPES` | `openid profile email` | Scopes requested at sign-in |
| `OIDC_LINK_USERNAME` | - | Pin sign-ins to this existing local account. The first identity to sign in is bound to it; a different identity is then refused. Needs `OIDC_ALLOWED_EMAILS`. The **Link Single Sign-On** button in Settings is usually the better way |
| `OIDC_MATCH_BY_CLAIM` | `false` | Match `OIDC_USERNAME_CLAIM` against existing local usernames. Off by default, because the claim is whatever the provider lets someone call themselves. Needs `OIDC_ALLOWED_EMAILS` |
| `OIDC_USERNAME_CLAIM` | `preferred_username` | The claim used for claim matching and for naming auto-created accounts |
| `OIDC_AUTO_CREATE` | `false` | Create an account for an identity nobody has linked. Never adopts an existing account with the same name |
| `OIDC_DEFAULT_ROLE` | `user` | Role for auto-created accounts: `admin`, `user` or `peon`. `admin` needs `OIDC_ALLOWED_EMAILS` |
| `OIDC_ALLOWED_EMAILS` | - | Optional comma-separated allow list. Only a verified email (`email_verified` true) counts. Required by `OIDC_LINK_USERNAME`, `OIDC_MATCH_BY_CLAIM` and an admin `OIDC_DEFAULT_ROLE` |
| `OIDC_BUTTON_LABEL` | `Sign in with SSO` | Text on the login button |
| `OIDC_REDIRECT_URI` | - | Set the callback URL explicitly. Otherwise it is built from the request, which behind a proxy needs `TRUSTED_PROXIES` |
| `HSTS_MAX_AGE` | `31536000` | HSTS max-age sent on HTTPS responses |
| `ALLOW_API_KEY_QUERY_PARAM` | `false` | Allow `?api_key=` fallback for legacy scripts. Prefer headers unless you enjoy secrets in logs |
| `LOGIN_MAX_ATTEMPTS` | `5` | Failed login attempts before temporary lockout |
| `LOGIN_LOCKOUT_SECONDS` | `900` | Login lockout duration |
| `LOGIN_ATTEMPT_WINDOW` | `900` | Window for counting failed logins |
| `DOWNLOAD_TOKEN_TTL_SECONDS` | `60` | Single-use browser download token lifetime |
| `STREAM_TOKEN_TTL_SECONDS` | `300` | HttpOnly playback cookie lifetime in seconds, clamped to 5–300. Renewed by the UI during playback |

### Timeouts

| Variable | Default | Description |
|----------|---------|-------------|
| `TIMEOUT_YTDLP_DOWNLOAD` | `300` | Timeout in seconds for yt-dlp to download a single track. Increase for long mixes or slow connections |
| `TIMEOUT_YTDLP_PREVIEW` | `30` | Timeout in seconds for resolving a preview URL. YouTube's player challenge is solved via Deno and can be slow when the answer is not cached |
| `TIMEOUT_FFMPEG_CONVERT` | `120` | Timeout in seconds for ffmpeg format conversion. Increase if long tracks are producing broken files |
| `TIMEOUT_ZVU4NO_DOWNLOAD` | `120` | Timeout in seconds for zvu4no direct MP3 downloads |
| `TIMEOUT_JIOSAAVN_DOWNLOAD` | `120` | Timeout in seconds for JioSaavn direct AAC downloads |
| `TIMEOUT_MONOCHROME_DOWNLOAD` | `300` | Total time budget in seconds for a Monochrome audio download, shared by both instance routes and their transfer retries. After 20 seconds, a slow transfer can reconnect if it is likely to miss the deadline. A 30-second stall also permits a retry. A persistently slow primary can [give way to the backup](search-and-download.md#monochrome) after 40 seconds, or sooner in the final minute |
