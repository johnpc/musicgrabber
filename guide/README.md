# MusicGrabber guide

Everything the [project README](../README.md) leaves out, one page per area. The
README is the shop window; this is the stockroom, with the price tags still on.

These pages live beside the code and change in the same commit as the behaviour
they describe. On `main` they describe the latest release; on `dev`, the
development build, unreleased features and all.

## Getting started

| Page | What's in it |
|------|--------------|
| [Installation](installation.md) | Docker Compose, Unraid, Windows, Nix, Proxmox, ZimaOS, building from source, file ownership, and updating |
| [Configuration](configuration.md) | The Settings tab, how settings are layered, and every environment variable |
| [Networking](networking.md) | Reverse proxies, serving from a subpath, and sharing a VPN container's network |

## Using it

| Page | What's in it |
|------|--------------|
| [Search and Download](search-and-download.md) | The Tracks tab, the sources and their health, ranking, previews, the quality filter, and sending a download to a playlist or album |
| [Bulk Import](bulk-import.md) | Track lists, playlist links, album links, and splitting long YouTube mixes |
| [Albums](albums.md) | Downloading an album, where whole albums come from, the Dolby Atmos version, made-to-measure silence, and repairing a single track |
| [Usenet and Torrents](usenet-and-torrents.md) | Whole albums through Prowlarr, with SABnzbd or qBittorrent doing the downloading |
| [Watched Playlists](watched-playlists.md) | Playlists that keep themselves current, and the M3U editor |
| [Watched Artists](watched-artists.md) | The Artists tab: following artists for new singles and albums, and Find New Artists |
| [Manage and Stats](queue.md) | The download queue, retries, tag editing, binning or replacing songs in your library, playlist files, the bin, and the Stats tab |

## Your library

| Page | What's in it |
|------|--------------|
| [File Organisation](file-organisation.md) | Where files land, M3Us, duplicate detection, and the bin |
| [Audio Quality and Metadata](audio-quality-and-metadata.md) | Formats and conversion, download checks, tagging, ReplayGain, the library health scan, track upgrades, and the provenance audit |
| [Library Index and Scans](library-index.md) | How MusicGrabber keeps up with a large library without reading all of it every day |
| [Player](player.md) | The spacious native player or Winamp, with equalisers, Milkdrop, folders, search, and your M3U playlists |

## Connecting things

| Page | What's in it |
|------|--------------|
| [Integrations](integrations.md) | Navidrome, Jellyfin, Plex, Lidarr, Soulseek, AcoustID, and YouTube cookies |
| [Notifications](notifications.md) | Apprise, Telegram, email, and webhooks |
| [Multi-User and Security](security.md) | Accounts and roles, API keys, sessions, and putting it on the internet |

## Reference

| Page | What's in it |
|------|--------------|
| [API Reference](api.md) | Every endpoint, grouped by area |
| [Troubleshooting](troubleshooting.md) | Common problems and what fixes them |

Spotted something here that no longer matches the app? That's a bug, and a
[GitLab issue](https://gitlab.com/g33kphr33k/musicgrabber/-/issues) is the place for it.
