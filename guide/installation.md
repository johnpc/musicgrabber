# Installation

MusicGrabber runs in Docker. Images are published to Docker Hub for `linux/amd64`
and `linux/arm64`. Pick whichever route suits your setup:

- [Option A: Docker Hub](#option-a-docker-hub-recommended), the usual route
- [Option B: Unraid](#option-b-unraid-community-applications)
- [Option C: Build from source](#option-c-build-from-source)
- [Option D: Windows 10+](#option-d-windows-10-one-click-setup)
- [Option E: Nix](#option-e-nix-community-package)
- [Option F: Proxmox VE](#option-f-proxmox-ve-unverified)
- [Option G: ZimaOS](#option-g-zimaos-unverified)

Then read [the things every install needs to get right](#volumes-shared-memory-and-file-ownership),
and [Updating](#updating) for later.

## Option A: Docker Hub (recommended)

This runs the latest released image. Use `g33kphr33k/musicgrabber:dev` instead for
the latest published development image, or [build from source](#option-c-build-from-source)
to include local changes.

1. **Create a docker-compose.yml**
   ```yaml
   services:
     music-grabber:
       image: g33kphr33k/musicgrabber:latest
       container_name: music-grabber
       restart: unless-stopped
       # Required for Spotify playlists over 100 tracks (headless browser)
       shm_size: '2gb'
       ports:
         - "38274:8080"
       volumes:
         - /path/to/your/music:/music
         - ./data:/data
       environment:
         - MUSIC_DIR=/music
         - DB_PATH=/data/music_grabber.db
         # Optional: serve behind a reverse-proxy subpath (proxy must strip the prefix)
         # - ROOT_PATH=/musicgrabber
         - ENABLE_MUSICBRAINZ=true
         # Optional: convert downloads instead of keeping the provider's source format
         # - DEFAULT_CONVERT_AUDIO=true
         # Optional: Run as specific user (like *arr stack) for correct file permissions
         # Default application UID/GID is 1000:1000; override for your shares
         # - PUID=1000
         # - PGID=1000
         # Optional: Custom bind address/port (useful for IPv6 or non-standard setups)
         # - LISTEN_ADDR=0.0.0.0
         # - LISTEN_PORT=8080
         # Optional: Navidrome auto-rescan
         # - NAVIDROME_URL=http://navidrome:4533
         # - NAVIDROME_USER=admin
         # - NAVIDROME_PASS=yourpassword
         # Optional: Jellyfin auto-rescan
         # - JELLYFIN_URL=http://jellyfin:8096
         # - JELLYFIN_API_KEY=your-jellyfin-api-key
         # Optional: Plex auto-rescan
         # - PLEX_URL=http://plex:32400
         # - PLEX_TOKEN=your-plex-token
         # Optional: Notifications
         # - NOTIFY_ON=playlists,bulk,errors
         # - TELEGRAM_WEBHOOK_URL=https://api.telegram.org/bot{token}/sendMessage?chat_id={chat_id}
         # - WEBHOOK_URL=https://your-webhook-endpoint.com/hook
         # - SMTP_HOST=smtp.example.com
         # - SMTP_PORT=587
         # - SMTP_USER=user@example.com
         # - SMTP_PASS=password
         # - SMTP_TO=you@example.com
   ```

2. **Run**
   ```bash
   docker compose up -d
   ```

3. **Open the UI** at `http://your-server:38274`

Almost everything else can be set in the Settings tab afterwards; see
[Configuration](configuration.md). Sharing a VPN container's network instead of
Docker's ordinary bridge? See [VPN-container networking](networking.md#vpn-container-networking);
the port mapping belongs on the VPN container, and `LISTEN_PORT` chooses
MusicGrabber's internal port.

## Option B: Unraid (Community Applications)

If you're running Unraid, the easiest way is via Community Applications. Search for
**MusicGrabber** and install directly from Docker Hub.

For manual setup, or if you want a reference for the XML config, here's a working
Unraid template:

```xml
<Config Name="Appdata" Target="/data" Default="" Mode="rw" Description="" Type="Path" Display="always" Required="false" Mask="false">/mnt/user/appdata/musicgrabber/</Config>
<Config Name="Music" Target="/music" Default="" Mode="rw" Description="" Type="Path" Display="always" Required="false" Mask="false">/mnt/user/media/music/</Config>
<Config Name="MUSIC_DIR" Target="MUSIC_DIR" Default="" Mode="" Description="" Type="Variable" Display="always" Required="false" Mask="false">/music</Config>
<Config Name="DB_PATH" Target="DB_PATH" Default="" Mode="" Description="" Type="Variable" Display="always" Required="false" Mask="false">/data/music_grabber.db</Config>
<Config Name="ENABLE_MUSICBRAINZ" Target="ENABLE_MUSICBRAINZ" Default="" Mode="" Description="" Type="Variable" Display="always" Required="false" Mask="false">true</Config>
<Config Name="DEFAULT_CONVERT_AUDIO" Target="DEFAULT_CONVERT_AUDIO" Default="" Mode="" Description="" Type="Variable" Display="always" Required="false" Mask="false">false</Config>
<Config Name="PUID" Target="PUID" Default="" Mode="" Description="" Type="Variable" Display="always" Required="false" Mask="false">99</Config>
<Config Name="PGID" Target="PGID" Default="" Mode="" Description="" Type="Variable" Display="always" Required="false" Mask="false">100</Config>
```

PUID `99` and PGID `100` are Unraid's standard `nobody`/`users`; these give the
container correct write access to your shares. Adjust if your setup differs.

For `container:<vpn-container-name>` networking, follow the
[Unraid VPN instructions](networking.md#unraid-with-a-vpn-container). Changing a host
port in MusicGrabber's template alone does not change its listening port.

## Option C: Build from source

The commands below check out `main`, the released source. Add `--branch dev` to the
clone for current development work, which is newer and less tested. If you already
have a checkout, build from that directory to include its local edits.

1. **Clone**
   ```bash
   git clone https://gitlab.com/g33kphr33k/musicgrabber.git
   cd musicgrabber
   ```

2. **Edit docker-compose.yml**

   Update the music volume path and optionally add Navidrome credentials. The
   example file also mounts a Soulseek downloads folder and a SABnzbd completed
   folder: if you use neither, remove both mounts and the `SLSKD_DOWNLOADS_PATH`
   entry. If you do use Soulseek, mount slskd's actual completed-downloads
   directory, preferably outside the finished library; see
   [Soulseek](integrations.md#soulseek-slskd). For SABnzbd, see
   [Usenet and Torrents](usenet-and-torrents.md).
   ```yaml
   volumes:
     - /path/to/your/music:/music  # <-- your music directory
     - ./data:/data                # <-- keep the job database
   ```
   ```yaml
   environment:
     - NAVIDROME_URL=http://navidrome:4533
     - NAVIDROME_USER=admin
     - NAVIDROME_PASS=yourpassword
   ```

3. **Build and run**
   ```bash
   docker compose up -d --build music-grabber
   ```

4. **Open the UI** at `http://your-server:38274` on your phone or browser.

After changing application files, rebuild with the same command and wait for
`docker compose ps music-grabber` to report **healthy**. The image contains a copy
of the source, so a plain restart does not pick up edits.

## Option D: Windows 10+ (one-click setup)

If you're running Windows and don't want to touch the command line, the `windows/`
folder has batch scripts that handle everything for you.

**Requirements:** Windows 10 or later. Docker Desktop will be installed
automatically if it isn't already.

1. **Download** the `windows/` folder from the repository (or clone the whole repo)
2. **Right-click `setup.bat`** and select **Run as administrator**

The setup script will:
- Check for Docker Desktop and download/install it if missing (requires a reboot; setup resumes automatically on next login)
- Wait for the Docker engine to finish starting
- Ask where you want your music saved (defaults to `%USERPROFILE%\Music\MusicGrabber`)
- Create a `docker-compose.yml` in `%APPDATA%\MusicGrabber`
- Pull the latest MusicGrabber image
- Optionally start MusicGrabber and open your browser to `http://localhost:38274`

**After setup:**

| Script | What it does |
|--------|-------------|
| `run.bat` | Starts Docker Desktop (if not running) and launches MusicGrabber |
| `stop.bat` | Stops the MusicGrabber container |

Both scripts are copied to `%APPDATA%\MusicGrabber` during setup. You can also put
`run.bat` on your Desktop for easy access.

**Configuration:** music is saved to the folder you chose during setup. The
database and config live in `%APPDATA%\MusicGrabber`. To change settings after
install, edit `%APPDATA%\MusicGrabber\docker-compose.yml` or use the Settings tab in
the web UI.

## Option E: Nix (community package)

[rrvsh](https://github.com/rrvsh) maintains a standalone Nix flake at
[github.com/rrvsh/musicgrabber-nix](https://github.com/rrvsh/musicgrabber-nix), for
`x86_64-linux`, `aarch64-linux`, and `aarch64-darwin`:

```console
nix run github:rrvsh/musicgrabber-nix
```

It is unofficial, so issues with the packaging belong over there, and it is pinned
to a specific release, which may lag behind the Docker images. It currently leaves
SeleniumBase out, so Amazon Music album naming is unavailable. It listens on
`127.0.0.1:8080` by default; see its README for the state and music paths.

## Option F: Proxmox VE (unverified)

> **Not tested.** This section was written from Proxmox's documented Docker routes,
> not from an install anyone here has run. It needs confirmation; if you run
> MusicGrabber this way, please say how it went in a GitLab issue so this note can go.

Proxmox does not run Docker on the host itself, so MusicGrabber goes inside a guest:

- **A VM (simplest).** Create a Debian or Ubuntu VM, install Docker in it, then
  follow [Option A](#option-a-docker-hub-recommended). Mount your music share
  inside the VM (NFS or SMB) and point the `/music` volume at it.
- **An LXC container.** Create a Debian container, enable **Options > Features >
  Nesting** (unprivileged containers usually want **keyctl** too), install Docker
  inside it, then follow Option A. To use storage from the Proxmox host, add a bind
  mount to `/etc/pve/lxc/<id>.conf`, for example `mp0: /mnt/music,mp=/mnt/music`.
  In an unprivileged container, host UIDs are shifted (container root is host UID
  100000), so set `PUID`/`PGID` to match the owner of the files as the container
  sees them, or the downloads will land somewhere MusicGrabber cannot write.

## Option G: ZimaOS (unverified)

> **Not tested.** Written from ZimaOS's custom-app route, not from a real install.
> It needs confirmation; reports welcome in a GitLab issue.

ZimaOS installs Docker Compose apps directly. In the App Store, choose the custom
install option and import the `docker-compose.yml` from
[Option A](#option-a-docker-hub-recommended), changing the volumes to ZimaOS's own
folders, for example `/DATA/Media/Music:/music` and
`/DATA/AppData/music-grabber:/data`. Keep `shm_size: '2gb'`, which large Spotify
playlists need.

## Volumes, shared memory, and file ownership

### The music volume must match MUSIC_DIR

`MUSIC_DIR` is the library's path **inside** the container, so it has to match the
right-hand side of your music mount. The default is `/music`:

```yaml
volumes:
  - /path/to/your/music:/music   # host path : container path
environment:
  - MUSIC_DIR=/music             # must match the container path above
```

If you mount it somewhere else (say `/mnt/nas/music`), change `MUSIC_DIR` to match,
or downloads end up inside the container rather than in your library.

### Shared memory for the headless browser

Spotify playlists over about 100 tracks, and Amazon Music playlists and albums, are
read with a headless Chromium browser, which needs extra shared memory:

```yaml
shm_size: '2gb'
```

Without it Chromium can fail, and Spotify then returns only what its embed shows,
about 100 tracks. Low-RAM and ARM hosts can still fail with it set, so watch for
truncation warnings. It makes no difference to ordinary downloads.

### Container user and file ownership

The entrypoint starts as root to update yt-dlp and prepare `/data` and `/app`, then
drops to UID/GID `1000:1000` before starting the application. Set `PUID` and `PGID`
to match your library's existing owner or NAS service account:

```yaml
environment:
  - PUID=1000
  - PGID=1000
```

Find your own IDs with `id $USER`. Application code stays root-owned. Docker's
explicit `user:` override is also honoured, but then you must prepare writable
mounts yourself because the entrypoint cannot change ownership.

A wrong `PUID`/`PGID` can also stop Chromium launching (it cannot write to its temp
directories), which breaks large Spotify imports. TrueNAS commonly uses service
UID/GID `568`; Debian may print a cosmetic `UID_MIN` warning when the container
creates that account. Low numeric IDs are supported, so check the container becomes
healthy and the dataset grants `568:568` write access rather than changing the IDs
to silence the warning.

**Upgrading an existing installation:** `/data` is recursively reassigned to the
chosen UID/GID at startup, including the database and its journal files. Mount only
MusicGrabber's own state there. `/music`, download-client mounts and files beneath
`/app` are never recursively reassigned. Check that your library, slskd downloads
and any existing runtime home files grant the chosen UID/GID the access your
workflows need; a formerly root-only library can otherwise become unwritable. Set
matching `PUID`/`PGID` or adjust the host permissions before upgrading. If a NAS
refuses ownership changes on `/data`, prepare it on the host and use Docker's
`user:` override. Explicit `PUID=0` opts back into a root application and gives up
this protection.

## Updating

### A Docker Hub installation

```bash
docker compose pull music-grabber
docker compose up -d music-grabber
```

### A source build

Pull the branch you use, then rebuild and recreate. A plain restart does not pick up
changed application files:

```bash
git pull --ff-only
docker compose up -d --build music-grabber
```

Wait for `docker compose ps` to report `healthy`.

### Your database is backed up for you

MusicGrabber makes an online copy of the main database from **03:00 UTC** each
day. If it was stopped at that time, it makes the copy when it starts again
later that day. Backups go into `/data/backups` by default, or into `backups` beside a
custom `DB_PATH`. The seven newest daily copies are kept. Each copy includes
the main database's settings, accounts, watched items, and playlist
snapshots. Keep the backup files private alongside the rest of `/data`.

Before a new version updates the database, MusicGrabber also makes a separate
copy named for the previous version, such as `/data/music_grabber-v4.4.3.db`.
It keeps the three newest pre-upgrade copies. Both kinds of copy live on the
same storage as the original. A separate backup of `/data` and your music
covers storage loss and includes files kept outside the database.

#### Restore a database backup

1. Stop MusicGrabber with `docker compose stop music-grabber`. Stop any other
   process that has the database open as well.
2. On the host, open the folder mounted as `/data` (usually `./data`), or the
   folder containing your custom `DB_PATH`. Move the current `music_grabber.db`
   and any matching `music_grabber.db-wal` and `music_grabber.db-shm` files
   together to a safe location.
3. Copy the chosen backup into the database folder under the original database
   filename. For example, from inside the default data folder:

   ```bash
   cp -p backups/music_grabber-nightly-2026-12-08.db music_grabber.db
   ```

   Ensure the restored file is writable by the user MusicGrabber runs as.
4. Start the service and check its health. When rolling back an upgrade, use the
   matching older image and its pre-upgrade database copy.

Restoring rolls database changes back to the time of the copy. Music files stay
on disk, and the separate [library index](library-index.md) can rebuild from
them.

### Updating yt-dlp

YouTube changes frequently, and yt-dlp keeps up. It updates itself every time the
container starts, bounded to 45 seconds and never fatal; set
`YTDLP_AUTO_UPDATE=false` to pin whatever the image shipped. To update it by hand
in a running container (as root, since yt-dlp is installed system-wide and the app
runs unprivileged):

```bash
docker compose exec -u root music-grabber yt-dlp -U
```

Or rebuild the image from scratch to pick up everything:

```bash
docker compose build --no-cache music-grabber
docker compose up -d music-grabber
```

## Next steps

- [Configuration](configuration.md): integrations, storage options and every setting
- [Search and Download](search-and-download.md): finding and fetching your first track
- [Integrations](integrations.md): Navidrome, Jellyfin, Plex, Lidarr and Soulseek
