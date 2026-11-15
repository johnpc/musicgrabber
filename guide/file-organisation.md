# File Organisation

Where downloads land, how they are named, how playlists find them, and how
MusicGrabber avoids fetching what you already have. Paths below are inside the
configured music folder, `/music` by default. The extension follows Keep source or
Convert to; `.flac` in the examples is just an example.

## The layout

```
/music/
├── Singles/
│   ├── Artist Name/              # When "Organise by Artist" is on (default)
│   │   ├── Track Title.flac
│   │   └── 01 - Track Title.flac # With "Include Track Number in Filename" on
│   ├── Artist Name - Track Title.flac  # When "Organise by Artist" is off
│   └── Playlist Name.m3u
├── Playlists/                    # Optional, when PLAYLISTS_SUBDIR is set
│   ├── Playlist Name.m3u
│   └── Playlist Name/
│       └── Artist Name - Track Title.flac
└── Albums/
    └── Artist Name/
        └── Album Name/
            ├── 01 - Track Title.flac
            ├── cover.jpg
            └── Album Name.m3u
```

- By default, tracks go into `Singles/Artist/` directories
- Disable "Organise by Artist" in Settings, Library, Layout to put all tracks directly in `Singles/` with `Artist - Title` filenames
- Enable "Include Track Number in Filename" in the same place to prefix saved files with the resolved track number when MusicBrainz or source tags provide one, zero-padded so track 10 doesn't jump the queue
- Set `PLAYLISTS_SUBDIR` or use Settings, Library, Folders to put playlist-routed downloads under a dedicated Playlists folder
- Album downloads land under `Albums/Artist/Album/`, or `Albums/Artist/Album (2004)/` with "Year on album folders" on, reusing whichever folder an album already has; see [Albums](albums.md#what-lands-on-disk) for disc and track numbering
- Artist and title are extracted from source metadata, with YouTube and SoundCloud titles parsed when needed. Common patterns like "Artist - Title" are parsed automatically, and YouTube annotations (Official Audio, Lyrics, etc.) are cleaned from titles
- Lyrics sit beside the audio with the same name and a `.lrc` extension

### The folders

| Setting | Default | |
|---------|---------|---|
| `SINGLES_SUBDIR` | `Singles` | Normal single-track downloads. `.` means the music folder itself |
| `PLAYLISTS_SUBDIR` | *(empty)* | Playlist-routed downloads. Empty means playlist files use the Singles layout |
| `ALBUMS_SUBDIR` | `Albums` | Album downloads. `.` means the music folder itself |

All three can be changed in **Settings, Library, Folders**, and on a multi-user
install each user can have their own. Folder paths that resolve outside the music
folder, `..` included, are refused.

## Downloads arrive whole or not at all

Every download is fetched, converted, checked and tagged in a private staging folder
(`.mg_staging` inside the music folder), and only reaches the library in one final
move. A download that fails, is rejected, or is interrupted by a restart leaves no
half-made file or empty folder behind.

File permissions are set after each download (`FILE_PERMISSIONS`, default `666`;
`777` is there for stubborn NAS shares), and ownership follows `PUID`/`PGID`; see
[Installation](installation.md#container-user-and-file-ownership).

## Auto-album routing

Off by default (`AUTO_ALBUM_SINGLES`). Switched on, it files singles and playlist
tracks into `Albums/Artist/Album/` when MusicBrainz resolves an album, the same place
a full album download goes. Playlists follow their tracks there through the M3U; a
watched playlist with M3U generation off keeps its tracks in its own folder, and
compilation playlists always stay together. Album downloads ignore routing
altogether and land in their own album folder. Routing never displaces anything: if
the name is already taken in the album folder, the track stays where it would have
gone without routing.

## Playlists and M3Us

Downloads reach a playlist three ways:

- **Tracks:** the selector below the search bar routes downloads to any watched playlist or existing `.m3u` file, instead of Singles
- **Bulk Import:** its own playlist options create or extend a playlist; see [Bulk Import](bulk-import.md#track-lists)
- **Watched Playlists:** each has its own folder, the standard Playlists directory or a custom subfolder; see [Watched Playlists](watched-playlists.md)

Playlist downloads generate `.m3u` files with paths relative to the M3U itself,
including `../Albums/...` for tracks filed with their album, so the playlist still
works wherever the library is mounted. Paths Navidrome or Lidarr report from outside
the music folder are written as given. Watched playlists with M3U enabled keep their
`.m3u` updated as each track lands and on every refresh.

**Playlist compilation tagging** (`PLAYLIST_ALBUM_AS_NAME`) tags playlist-routed
tracks as one compilation, with the playlist's name as the album. M3Us can be edited
by hand in **Watched, M3U Files**; see
[Editing M3U files](watched-playlists.md#editing-m3u-files).

## Duplicate detection

Before downloading, MusicGrabber checks whether the track already exists:

- Exact filename match
- Case-insensitive matching
- One-level-deep artist/album folders created by auto-album routing
- The persistent library index, by Artist and Title tags, including featured-artist credit variants; see [Library Index and Scans](library-index.md)
- Optional Navidrome/Subsonic lookup, if configured, and Lidarr lookups; see [Integrations](integrations.md)
- Skips download and reports as duplicate, while still using the existing path for playlist M3U routing when possible
- Imports and watched playlists ask all of this for every track before they search for any, so a track you have never takes a download slot. A near-miss by the same artist (the same title once brackets and " - " suffixes are ignored) is not skipped but asked about, as [Unsure](queue.md#unsure-might-already-be-in-your-library)
- Album acquisitions, including albums discovered through Watched Artists, bypass the ordinary Singles/Navidrome/Lidarr duplicate gate and finish in their selected `Albums/Artist/Album/` folder. Album planning still leaves tracks already present in that exact album folder alone

Searches also warn when a track is already known to Navidrome or Lidarr, including
when a playlist says `Primary Artist, Guest` but the library quite reasonably files it
under `Primary Artist`. `SKIP_DUPES=false` stops a local match skipping the download,
and `NAVIDROME_DUPE_CHECK=false` leaves Navidrome out of it.

## Automatic Music import

Optionally copy each completed download into a mounted macOS Music "Automatically
Add to Music" folder (`AUTO_IMPORT_DIR`, or **Settings, Library, Folders**). On a
multi-user install only an admin can set it, since it writes outside the library.

## Trash and quarantine

The Trash lives beside the database, at `/data/.trash/` by default: it follows
`DB_PATH`, not `MUSIC_DIR`, so it is outside your library and Navidrome never indexes
it. A single-user install has one bin; a multi-user install gives each account its
own. Using it is covered in [Queue and Stats](queue.md#trash).

[Track upgrades](audio-quality-and-metadata.md#track-upgrades) keep each replaced
original in a separate quarantine, recoverable until you explicitly delete it.
Nothing purges it automatically.
