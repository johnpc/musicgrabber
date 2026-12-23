# File Organisation

Where downloads land, how they are named, how playlists find them, and how
MusicGrabber avoids fetching what you already have. Paths below are inside the
configured music folder, `/music` by default. The extension follows Keep source or
Convert to; `.flac` in the examples is just an example.

## The layout

```
/music/
├── Singles/
│   ├── Artist Name/              # The default singles template, {Artist}/{Title}
│   │   └── Track Title.flac
│   └── Playlist Name.m3u
├── Playlists/                    # Optional, when PLAYLISTS_SUBDIR is set
│   ├── Playlist Name.m3u
│   └── Playlist Name/
│       └── Artist Name - Track Title.flac
└── Albums/
    └── Artist Name/              # Always the album artist
        └── Album Name/           # The default albums template, {Album}/{Title}
            ├── Track Title.flac
            ├── cover.jpg
            └── Album Name.m3u
```

How singles and album tracks are named is up to you: see
[Naming templates](#naming-templates). Playlist folders always use plain
`Artist - Title` names, since the folder is the playlist.

- Set `PLAYLISTS_SUBDIR` or use Settings, Library, Folders to put playlist-routed downloads under a dedicated Playlists folder
- Album downloads reuse whichever folder an album already has; see [Albums](albums.md#what-lands-on-disk) for disc and track numbering
- Artist and title are extracted from source metadata, with YouTube and SoundCloud titles parsed when needed. Common patterns like "Artist - Title" are parsed automatically, and YouTube annotations (Official Audio, Lyrics, etc.) are cleaned from titles
- Lyrics sit beside the audio with the same name and a `.lrc` extension

### The folders

| Setting | Default | |
|---------|---------|---|
| `SINGLES_SUBDIR` | `Singles` | Normal single-track downloads. `.` means the music folder itself |
| `PLAYLISTS_SUBDIR` | *(empty)* | Playlist-routed downloads. Empty means playlist files use the Singles layout |
| `ALBUMS_SUBDIR` | `Albums` | Album downloads. `.` means the music folder itself |
| `SINGLES_TEMPLATE` | *(from the old switches)* | How singles are named, inside the Singles folder. See [Naming templates](#naming-templates) |
| `ALBUMS_TEMPLATE` | *(from the old switches)* | How album folders and tracks are named, inside `Albums/Album Artist/` |

All five can be changed in **Settings, Library, Folders**, and on a multi-user
install each user can have their own. Folder paths that resolve outside the music
folder, `..` included, are refused.

## Naming templates

**Settings, Library, Folders** has a **Singles Naming** and an **Albums Naming**
template. Pick a preset, or build your own: click a token to add it where the
cursor is, and type whatever you like around it. The preview underneath shows
where an example track would land, and what is wrong if the template cannot be
used. It uses Lidarr's syntax with shorter names, and Lidarr's own long names work
too, so a format pasted from Lidarr does what it says.

| Token | Lidarr's name also works | |
|-------|------|---|
| `{Artist}` | `{Artist Name}` | The track's artist, guests and all |
| `{Lead Artist}` | *(ours; Lidarr has none)* | The track's lead artist: the first one MusicBrainz credits, so `Kendrick Lamar & Lefty GunPlay` is `Kendrick Lamar`, and `Simon & Garfunkel`, one act, stays whole. A track MusicBrainz could not identify just loses any `feat.` guest |
| `{Album Artist}` | `{Album Artist Name}` | The album's artist, or the track's when there is none |
| `{Album}` | `{Album Title}` | The album |
| `{Title}` | `{Track Title}` | The track's title. Every template needs it in the file name |
| `{Year}` | `{Release Year}` | The release year |
| `{track}` | | The track number, padded to two digits, or three on a 100-track box set. `{track:00}` always pads to two, `{track:0}` never pads |
| `{disc}` | `{medium}` | The disc number, and blank on a one-disc release. `{disc:00}` pads to two |

Names are case-insensitive. A token with nothing to say takes its brackets and
separators with it: `{Album} ({Year})` with no year is `Album`, not `Album ()`,
and `{disc}-{track} - {Title}` on a one-disc album is `06 - Title`. Names follow
the tags MusicBrainz gave the track, so the spelling in the file name is the
spelling in the tags.

- **Singles** are named inside the Singles folder, and can be up to two folders deep: `{Artist}/{Title}` (the default), `{Artist} - {Title}` for one flat folder, or `{Artist}/{Album}/{track} - {Title}`
- **`{Lead Artist}/{Title}`** keeps an artist's songs together when some have guests: with `{Artist}`, "Kendrick Lamar & Lefty GunPlay" gets a folder of their own beside `Kendrick Lamar`. The preview shows where a song with a guest would go. Only MusicBrainz's list of credited artists splits a credit at a comma or an "&", since text alone cannot tell a guest from Earth, Wind & Fire
- **Albums** name the album folder and the file inside it, like `{Album} ({Year})/{track} - {Title}`. Each album artist always keeps a folder of their own above that, because the album browser, repairs, and rescues all know an album as `Albums/Artist/Album`. The album folder can use `{Album}`, `{Album Artist}`, and `{Year}`, since it is named before any track arrives
- A track that would share a file name with another on its album (three "Interlude"s), or any track of a multi-disc album, gets its number, and its disc where there is more than one, whatever the template says
- A single routed to its album by [auto-album routing](#auto-album-routing) is named by the albums template
- **A new template applies to new downloads only.** Nothing already in your library moves, and an album that already has a folder keeps using it, so changing the template never splits a record in two
- A template the preview rejects is refused on save, with the reason. On a multi-user install each user has their own, and an admin can set the shared default for everyone

Until a template is saved, each user's is whatever the old switches described,
so an upgrade changes nothing: Organise by Artist, Include Track Number in
Filename, and Year on Album Folders are gone from Settings, but their values (and
`ORGANISE_BY_ARTIST`, `INCLUDE_TRACK_NUMBER_IN_FILENAME`, and `ALBUM_FOLDER_YEAR`)
still decide the template you start with. `INCLUDE_TRACK_NUMBER_IN_FILENAME` still
numbers playlist-folder tracks, which have no template.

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
by hand in **Manage, Playlists**; see
[Playlists (M3U files)](queue.md#playlists-m3u-files).

## Duplicate detection

Before downloading, MusicGrabber checks whether the track already exists:

- Exact filename match
- Case-insensitive matching
- One-level-deep artist/album folders created by auto-album routing
- The persistent library index, by Artist and Title tags, including featured-artist credit variants; see [Library Index and Scans](library-index.md)
- Optional Navidrome/Subsonic lookup, if configured, and Lidarr lookups; see [Integrations](integrations.md)
- Titles are compared without their presentation brackets, so "Song (feat. Someone)", "Song [Explicit]", and "Song (Single Version)" all count as "Song". A bracket naming a different recording stays part of the title: "(Instrumental)", "(Live at Wembley)", a named remix, and a numbered instalment such as "(Vol. 6)", "(Part 2)", or "Pt. II", so owning volume 6 of a mix series never makes volume 10 look owned
- A dash works like a bracket for endings that change nothing, so Spotify's "Dreams - 2004 Remaster" and "Rock with You - Single Version" count as the plain song. "- Live" and "- Acoustic" do not
- Accents make no difference: "Beyonce" finds Beyoncé
- A guest named on only one side makes no difference either: "Rihanna, Calvin Harris" on your file answers a search for "Rihanna". The artist you asked for has to come first, so a cover *featuring* Dolly Parton is not taken for hers, the guests must not disagree, and an orchestra on the file counts as a different recording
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

## The bin and quarantine

The bin lives beside the database, at `/data/.trash/` by default: it follows
`DB_PATH`, not `MUSIC_DIR`, so it is outside your library and Navidrome never indexes
it. A single-user install has one bin; a multi-user install gives each account its
own. Using it is covered in [Manage and Stats](queue.md#the-bin).

[Track upgrades](audio-quality-and-metadata.md#track-upgrades) keep each replaced
original in a separate quarantine, recoverable until you explicitly delete it.
Nothing purges it automatically.
