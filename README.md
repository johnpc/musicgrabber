> **Fork notice:** this is [johnpc/musicgrabber](https://github.com/johnpc/musicgrabber), [MusicGrabber](https://gitlab.com/g33kphr33k/musicgrabber) plus strict artist matching for album, bulk and watched downloads (**Strict Artist Match** in Settings, see [Audio quality and metadata](guide/audio-quality-and-metadata.md)). Docker image: `mrorbitman/musicgrabber` (`:latest`, `:johnpc`, `:sha-<short>`). Everything else is upstream.

# Music Grabber
**v4.8.0 (2026-12-24)**

Search for a song, tap it, and the best copy going lands in your music library:
identified, tagged, with cover art and lyrics, and filed where it belongs. That is
the heart of it, and quick enough to do from your phone while the song is still playing.

It also handles whole albums, fills the gaps in the ones you have, follows artists and
playlists, and plays your collection in the browser or in MG Player for Android.
Self-hosted in Docker.

| Search & Results | Albums | Queue |
|:---:|:---:|:---:|
| ![Search and Results](assets/SearchAndResults.png) | ![Albums](assets/AlbumMode.png) | ![Queue](assets/Queue.png) |

**[Quick start](#quick-start)** · **[What it does](#what-it-does)** · **[The guide](guide/README.md)** · **[Changelog](CHANGELOG.md)**

If you find it useful, consider buying me a coffee: https://ko-fi.com/geekphreek

## Why?

It started as the "I want one song, not a commitment" tool: Lidarr's great for albums, but grabbing a single track you heard on the radio shouldn't require navigating menus or pulling an artist's entire discography. Search, tap, done; that's still the heart of it.

It has since grown well past that brief. Watched Playlists and Watched Artists keep your library current on their own, checking ten playlist platforms plus MusicBrainz for new singles so you don't have to remember to. Multi-source search now reaches Monochrome and lossless Soulseek alongside YouTube and SoundCloud; Album mode handles full releases and fills the holes in the ones you already have; two built-in players and an Android app play the lot; and track upgrades, provenance auditing, and multi-user support round out the rest. It's not trying to become Lidarr (see below); it just turns out "grab one song" was the thin end of a much bigger wedge.

## How it works

You search, or paste a list or a playlist link. MusicGrabber asks every source you
have switched on at once, ranks the right recording first and the best quality
second, and downloads your pick into a private staging folder. There it is checked
(previews, silence-padded fakes and wrong-length impostors are turned away),
fingerprinted with AcoustID, tagged from MusicBrainz, optionally converted, given
cover art and lyrics, and only then moved into your library in one go:

```
/music/
├── Singles/
│   └── Artist Name/
│       ├── Track Title.flac
│       └── Track Title.lrc
├── Playlists/
│   ├── Road Trip.m3u
│   └── Road Trip/
│       └── Artist Name - Track Title.flac
└── Albums/
    └── Artist Name/
        └── Album Name/
            ├── Track Title.flac
            └── cover.jpg
```

Your media server is told to rescan, and the job sits in the Queue with every
attempt, source and decision written down, in case you ever want to know why.

## What it does

**Find it**
- **Seven sources at once:** YouTube, SoundCloud, zvu4no, JioSaavn, and Zarz (lossless from Tidal and Amazon Music) out of the box, plus Monochrome and Soulseek when you switch them on, with results streaming in as each one answers
- **The right song first:** covers, tributes, namesakes and stray remixes rank below the real recording, however lossless they are
- **Optional protected SoundCloud downloads:** supply your own private `.wvd` file in the data mount; [setup and limits](guide/integrations.md#soundcloud-protected-downloads)
- **Previews** on hover or tap, before anything downloads
- **Lyric search:** half-remember a line? Tap the music note in the search box and find it in your own library, or get song suggestions to search for
- **Find New Artists:** suggestions drawn from what you actually play, each with a thirty-second taster

**Grab a lot at once**
- **Bulk Import** a pasted track list, a Spotify artist discography, or a playlist from Spotify, Apple Music, YouTube, Amazon Music, SoundCloud, Tidal, Beatport, Monochrome, Qobuz, Deezer, ListenBrainz, or the UK Official Charts
- **Browse your YouTube Music library** to import saved playlists, Liked Music, saved songs, and albums
- **Whole albums** from MusicBrainz, numbered and tagged properly, taken whole from Usenet, a single Soulseek peer, or a torrent where possible, track by track where not, with **Incomplete albums** to fill the gaps in the ones you have; Usenet and torrents come through your own [Prowlarr, SABnzbd, and qBittorrent](guide/usenet-and-torrents.md)
- **Long DJ mixes** on YouTube cut into proper tracks, by chapters or cue sheet

**Keep it current**
- **Watched playlists** download new additions on a schedule and keep an M3U in step, appending or mirroring; the UK Top 40 and friends are one tap away, and a Telegram channel that posts music can be watched too
- **Watched artists** bring in new singles, and new albums if you like, without ever hoovering up the back catalogue

**Look after the library**
- **Keep the source format, or convert** to FLAC, AIFF, ALAC, AAC, Opus or MP3
- **Name it your way:** Lidarr-style [naming templates](guide/file-organisation.md#naming-templates) for folders and files, from a preset or built from click-to-add tokens, with a live preview
- **Nothing half-made** ever reaches the library, and nothing is deleted outright: it goes to the bin, one click from restored
- **Duplicate checks** against your files, Navidrome and Lidarr before anything downloads
- **Track upgrades** find better copies of what you have, and a daily **library health scan** tells you which "lossless" files really are, and bins the empty ones
- **Retag** a whole album or one file from MusicBrainz, with a preview before writing. [How to retag](guide/audio-quality-and-metadata.md#apply-a-release-to-an-album-folder)
- **A lossless check**, by FraysKosher's [FLAC Verifier](https://github.com/FraysKosher/flac-verifier), reads the audio to catch an MP3 dressed up as a FLAC, and offers it an upgrade
- **ReplayGain**, loudness normalisation, and synced lyrics, all optional
- **A player built in:** a spacious native player with gapless playback, synced lyrics, an equaliser, Milkdrop, and its own play history, or Winamp at the flick of a toggle, in a window of its own or a tab on a phone
- **The player in your pocket:** install the native player on a phone or tablet and save music to play with no signal; [how](guide/player.md#installing-the-player-and-listening-offline)
- **Songs like this one:** start a Native mix from any track, hear matches from your library, and add new finds as they download; [how it works](guide/player.md#songs-like-this-one)
- **Fix this track:** compare a replacement at matched volume, see which playlists use the track, and keep the original available to restore; [how it works](guide/player.md#fix-this-track)

**Play nicely with others**
- **Navidrome, Jellyfin and Plex** rescans, and a macOS Music import folder
- **Scrobbling** what the native player plays to ListenBrainz (or a compatible server) and Last.fm, per account; [set it up](guide/integrations.md#scrobbling-listenbrainz-and-lastfm)
- **Notifications** through Apprise (Gotify, ntfy, Discord and about 50 more), Telegram, email or a webhook
- **Check my config** tests every connection you've set up at once, and spots settings that don't work together
- **Multi-user**, with admin, user and peon roles, and an API for everything the UI does
- **Mobile-friendly**, in light and dark, following your system

The full tour is in [the guide](guide/README.md).

## Playing it

Your library plays in the browser, with nothing else to install.

<img src="assets/NativePlayer.png" alt="The native player: a spectrum analyser over the playing track, the queue beside it, and a library search on the right" width="720">

1. Press the **headphones** button at the top of MusicGrabber (on a phone, **Player** in the menu)
2. **Search** your library, and tap a song to play it or **+** to queue it
3. Not there? **Find "..." to download** opens the main search. Pick a result, and it joins the queue once it has downloaded
4. On a phone, install the player and save music for when there is no signal

The [player guide](guide/player.md#a-quick-tour-of-native) has the full tour, phone pictures included. This is Native, the default; prefer Winamp? Switch in **Settings, System, Player**.

**On Android**, [MG Player](https://gitlab.com/g33kphr33k/musicgrabberplayer) plays the same
library as a proper app: screen off, lock screen, Bluetooth, DLNA speakers, and offline.

<img src="assets/MGPlayer.png" alt="MG Player, three screens: Now Playing with visuals and the queue, finding a song to download, and a playlist playing with no signal" width="720">

## What this project is not

MusicGrabber does more than it used to, but finding and downloading one track comes first. It is **not**:

- **A replacement for Lidarr** (it does albums, but it does not monitor every release by every artist you own)
- **A back-catalogue hoover by default** (Watched Artists starts from new releases. To collect a Spotify back catalogue, give Bulk Import or Watched Playlists the artist's discography link)
- **A streaming server** (your library plays in the browser and in MG Player for Android; use Navidrome, Jellyfin or another music server for any other app)
- **A DJ/pro-audio workflow tool** (no Atmos/spatial-audio specialist pipeline)

## Quick start

1. **Create a `docker-compose.yml`**
   ```yaml
   services:
     music-grabber:
       image: g33kphr33k/musicgrabber:latest
       container_name: music-grabber
       restart: unless-stopped
       shm_size: '2gb'   # for the headless browser that reads big Spotify playlists
       ports:
         - "38274:8080"
       volumes:
         - /path/to/your/music:/music
         - ./data:/data
       environment:
         - MUSIC_DIR=/music
         - DB_PATH=/data/music_grabber.db
         # Files are written as 1000:1000; match your library's owner if it differs
         # - PUID=1000
         # - PGID=1000
   ```

2. **Run it**
   ```bash
   docker compose up -d
   ```

3. **Open** `http://your-server:38274`, and set the rest up in the Settings tab.

`:latest` is the latest release. `:dev` is the latest published development build,
which may lag behind the `dev` branch. This README and [the guide](guide/README.md)
follow the code in this checkout, so on `dev` they describe unreleased work too; to
run exactly that, [build from source](guide/installation.md#option-c-build-from-source).

Unraid, Windows, Nix, Proxmox, ZimaOS, file ownership and updating are all in
[Installation](guide/installation.md).

## Screenshots

| Find New Artists | Down the Rabbit Hole |
|:---:|:---:|
| ![Find New Artists](assets/FindNewArtists.png) | ![Down the Rabbit Hole](assets/RabbitHole.png) |

| Native Player | Winamp Player |
|:---:|:---:|
| ![Native Player](assets/NativePlayer.png) | ![Winamp Player](assets/WinampPlayer.png) |

| Watched Playlists | Bulk Import | Settings |
|:---:|:---:|:---:|
| ![Watched Playlists](assets/WatchedPlaylists.png) | ![Bulk Import](assets/BulkImport.png) | ![Settings](assets/SettingsTab.png) |

| Connections | Notifications | Dark & Light Theme |
|:---:|:---:|:---:|
| ![Connections](assets/IntegrationsAndCookies.png) | ![Notifications](assets/Notifications.png) | ![Dark and Light Theme](assets/NightAndDay.png) |

## Documentation

Everything else lives in [the guide](guide/README.md), one page per area:

| | |
|---|---|
| **Setting up** | [Installation](guide/installation.md) · [Configuration](guide/configuration.md) · [Networking](guide/networking.md) |
| **Using it** | [Search and Download](guide/search-and-download.md) · [Bulk Import](guide/bulk-import.md) · [Albums](guide/albums.md) · [Usenet and Torrents](guide/usenet-and-torrents.md) · [Watched Playlists](guide/watched-playlists.md) · [Watched Artists](guide/watched-artists.md) · [Manage and Stats](guide/queue.md) |
| **Your library** | [File Organisation](guide/file-organisation.md) · [Audio Quality and Metadata](guide/audio-quality-and-metadata.md) · [Library Index and Scans](guide/library-index.md) · [Player](guide/player.md) |
| **Connecting things** | [Integrations](guide/integrations.md) · [Notifications](guide/notifications.md) · [Multi-User and Security](guide/security.md) |
| **Reference** | [API Reference](guide/api.md) · [Troubleshooting](guide/troubleshooting.md) · [Changelog](CHANGELOG.md) |

## AI Use

MusicGrabber is human-directed and AI-assisted. At this point, pretty much any
originally human-written starter code has been replaced or heavily rewritten,
so the current codebase is roughly **90% AI-written code**, maybe more.

The project direction, feature choices, code checks, manual QA testing, release
decisions, and day-to-day use are all human. This is not a throwaway generated
demo; it is personally used and maintained.

## Contributors

- **Geekphreek:** Creator, Programmer, Prompter and Maintainer
- **Claude:** AI Grump with too many ethics
- **Codex:** AI Agreeable, who's learning to be ethical
- **Neon:** AI API hunter who cares less.

## Licence

Do whatever you want with it.

That covers MusicGrabber's own code. The Docker image includes FraysKosher's FLAC Verifier (AGPL-3.0-or-later), which runs unmodified as a separate program. The image contains the release's program and its licence in `/opt/flac-verifier`. See the [lossless check guide](guide/audio-quality-and-metadata.md#lossless-check) for the pinned upstream source archive.
