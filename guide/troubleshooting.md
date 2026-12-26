# Troubleshooting

Start with **Check my config**, beside Save Settings: it tests every saved
connection, the music folder and the notification channels at once, and says what
is wrong with each; see [Check my config](configuration.md#check-my-config).

Then the logs, which usually say what went wrong in fairly plain English:

```bash
docker compose logs music-grabber
docker compose logs --follow music-grabber   # live tail
```

## Installation and access

### Downloads staying inside the container, or not appearing in the mounted volume

- Ensure your volume mount matches the `MUSIC_DIR` environment variable
- The default is `MUSIC_DIR=/music`, so mount your music folder to `/music`:
  ```yaml
  volumes:
    - /path/to/your/music:/music  # This MUST match MUSIC_DIR
  environment:
    - MUSIC_DIR=/music
  ```
- Check inside the container: `docker exec music-grabber ls -la /music/Singles/`

If MusicGrabber shows a warning that the music directory doesn't appear to be
mounted, this is the fix: until it is, downloads land inside the container and are
lost when it is recreated.

### Downloads paused because the music library is not the one it was

MusicGrabber remembers what it first found behind the music folder, such as a
share from your NAS or a second disk. When it later finds something else there,
a red banner says so and work that touches the library waits:

- Downloads wait their turn in the Queue.
- Watched playlists and artists skip their refreshes.
- The library index, the upgrade scan, and the tidy-up that notices deleted files all sit it out.

Nothing is lost, and all of it carries on by itself once the library is back.

The usual cause is a network share that mounted after the container started, at
boot for instance. Docker then binds the empty folder the share mounts over, and
the container keeps seeing that folder until it is restarted. Once the share is
mounted, restart the container:

```bash
docker compose restart music-grabber
```

To stop it happening at boot, make Docker wait for the share. For a share in
`/etc/fstab`, mounted at `/mnt/music`:

```bash
sudo systemctl edit docker.service
# then add, and save:
[Unit]
RequiresMountsFor=/mnt/music
```

If you moved the library on purpose (a new NAS, a new disk), an admin can press
**It moved on purpose** on the banner, and MusicGrabber remembers the new one
instead. Only do that for a deliberate move: pressed while a share is simply late,
it makes the empty folder the library.

A plain folder on the same disk as everything else never trips this, and neither
does a NAS that changes its address.

If the banner keeps coming back after **It moved on purpose**, your setup shows a
different filesystem behind the music folder from one start to the next, and the
check cannot tell that apart from a missing library. Set `LIBRARY_MOUNT_CHECK=false`
in the container's environment and recreate it to switch the check off. That also
switches off the protection, so a late share goes back to receiving downloads
underneath it. A [GitLab issue](https://gitlab.com/g33kphr33k/musicgrabber/-/issues)
with the two filesystems the banner named would help fix it properly.

Before this check existed, downloads in that state went to the host's own disk,
under the mount point, where the share hides them once it is mounted. To look for
any without unmounting the share, bind the host's root filesystem somewhere else,
which shows it without the share on top:

```bash
sudo mkdir -p /mnt/under && sudo mount --bind / /mnt/under
ls -la /mnt/under/mnt/music     # anything here is hidden under the share
sudo umount /mnt/under
```

### Files created as root, or permission denied

- By default, the application runs as UID/GID `1000:1000`; older releases defaulted to root. The entrypoint repairs `/data` ownership before dropping privileges
- Set `PUID` and `PGID` to match your host user (like the *arr stack):
  ```yaml
  environment:
    - PUID=1000
    - PGID=1000
  ```
- Find your UID/GID with: `id $USER`
- Library writable, yet every download fails with `Permission denied` on `.mg_staging`? Each download starts in that folder at the top of the library, and an install that once ran as root can leave it behind owned by root. Delete it on the host (`sudo rm -rf /path/to/music/.mg_staging`, with no downloads running) and MusicGrabber makes a fresh one. **Check my config** spots this
- Double-check the values are correct; a wrong `PUID`/`PGID` can also break Spotify playlist imports (Chromium won't launch if it can't write to its temp directories)
- TrueNAS commonly uses service UID/GID `568`. Debian may print `useradd warning: ... outside of the UID_MIN ... range` when the container creates that account. This is cosmetic: low numeric IDs are supported. Check that the container becomes healthy and that the host dataset grants `568:568` write access; changing the IDs merely to silence the warning usually swaps a harmless complaint for a real permissions problem

See [Container user and file ownership](installation.md#container-user-and-file-ownership)
before upgrading an older install.

### Can't access it from a phone

- Ensure port 38274 is open on your firewall
- If using a reverse proxy, check the configuration; see [Networking](networking.md)
- Check the container is running and healthy: `docker compose ps`
- Sharing a VPN container's network? The port is published on the VPN container, not MusicGrabber; see [VPN-container networking](networking.md#vpn-container-networking)

### Changes missing after editing the source

Application files are copied into the image, so a plain restart does not pick up
edits. Rebuild and recreate, then wait for `healthy`:

```bash
docker compose up -d --build music-grabber
docker compose ps
```

That is for a source build. An image-based install pulls and recreates instead; see
[Updating](installation.md#updating).

### Want to go back to single-user mode after enabling multi-user?

- You don't need to wipe the database. Run this command **on the host** to drop all user accounts from inside the container:
  ```bash
  docker exec music-grabber python3 -c "
  import sqlite3
  conn = sqlite3.connect('/data/music_grabber.db')
  conn.execute('DELETE FROM users')
  conn.execute('DELETE FROM sessions')
  conn.commit()
  print('Done')
  "
  ```
- The app detects the change within 30 seconds, no restart needed. All your jobs, watched playlists, and settings are preserved.
- Single-user mode has no login, so set an API key first if anyone else can reach it; see [Multi-User and Security](security.md#api-key)
- To go back fully from scratch, stop the container, delete `/data/music_grabber.db`, and start it again. **That deletes every job, watch list and setting**, not just the accounts.

## Downloads

### Downloads failing with 403 errors

- YouTube's bot detection may be blocking requests
- Go to Settings, Connections, YouTube and upload browser cookies (export from a browser where you're signed into YouTube); see [YouTube cookies](integrations.md#youtube-cookies)
- Cookies expire periodically; re-export if downloads start failing again

### Downloads failing for other reasons

- Check `docker compose logs music-grabber`
- YouTube may have changed something; try [updating yt-dlp](installation.md#updating-yt-dlp)
- Some videos are region-locked or age-restricted
- A source may be down or parked: the source strip on Tracks shows each one's health, and admins get a **Re-check** button there

### SoundCloud protected downloads fail

Without a usable device, search hides protected and preview-only streams. To
configure the optional route, follow [SoundCloud setup](integrations.md#soundcloud-protected-downloads)
and run **Settings, Connections, SoundCloud, Test Downloads** after saving any path
change. The test distinguishes a missing/invalid device from a failed download or
unusable audio. Check that the path is inside the container and readable by its
runtime user. SoundCloud can reject a device that loaded locally; replacing it
with a usable device does not need a restart.

A device does not unlock Go+ subscriptions, private tracks, or a full recording
where SoundCloud offers only a snippet. Protected browser previews remain
unavailable; the downloaded file can be played from the library.

### Monochrome downloads always failing

Run **Test Downloads** under Settings, Connections, Monochrome. It reports the
health of the official FLAC API and Indiachrome MP3 backup and the playback
check, then searches, downloads, and verifies a complete recording. If the
**Playback session** step fails, MusicGrabber's browser could not pass
Monochrome's "Verify you are human" check from your server. Choose **Verify in Your
Browser**, play the track, and use the **Send to MusicGrabber** bookmark as described in
[Monochrome's playback check](search-and-download.md#monochromes-playback-check). A warning about the standby does
not mean the working primary is unavailable. Indiachrome currently asks for
sign-in even on its guest MP3 resolver; MusicGrabber does not support that login.

A working homepage or catalogue does not prove audio delivery works. Automatic
health checks test the primary's actual audio, then the backup's if necessary.
An interrupted transfer or a connection that stalls for 30 seconds can retry
if time remains, resuming only with a matching strong ETag and valid byte
range. A full response starts the transfer afresh. A second retry can resume
if the first saved more bytes. If primary delivery still
fails, Indiachrome gets a turn. Full encoding, duration, embedded ISRC, and audio
decoding checks apply before a file is accepted. A successful MP3 backup is
saved and labelled as MP3, even if the original search result promised FLAC.

If neither instance works, normal cross-source fallback
(`SOURCE_OFFLINE_FALLBACK`, on by default) can try another enabled source.
Different frontends use different protocols; the old URL overrides remain
ignored. See [Monochrome](search-and-download.md#monochrome).

### Zarz finds nothing at all

If the Zarz health check in Settings reports that catalogue search is
unavailable, check the log. `Zarz: Tidal developer authorisation failed` means
MusicGrabber could not get a token. Check that `TIDAL_CLIENT_ID` and
`TIDAL_CLIENT_SECRET` belong to the same registered app, then recreate the
container after changing them. The bundled browser handles search when the
API is unavailable. `Tidal blocked the search browser` means Tidal rejected
the browser request. Track links go directly to their catalogue lookup.
See [Zarz search setup](search-and-download.md#zarz).

### Zarz results appear, but the download fails

Catalogue search and audio delivery are separate: Tidal can answer a search
whilst Zarz is unavailable or its Cloudflare verification is being refused.
The first download after a session expires runs browser verification
automatically. If that fails, wait at least five minutes before retrying;
rate-limit responses can ask for a longer wait. The usual cross-source fallback
can use another enabled source meanwhile.

If Zarz is **rate-limiting** MusicGrabber (it has been asked for a lot in a short
time), the **Zarz** chip under the search bar turns amber, and hovering it says how
long until it lifts and whether songs are coming through the other road meanwhile.
A song that fails for that reason says so in the Queue, with roughly how long to
wait. Nothing is broken and nothing needs doing: wait it out, and other sources
carry on in the meantime.

If a download reports **Zarz's Tidal download service is temporarily
unavailable** (`PROVIDER_UNAVAILABLE`), Zarz could not serve the audio.
MusicGrabber retries the same download once after ten seconds if Zarz marks
it safe to retry within that time. This error can still appear with a verified
session and a green source badge. The download then looks for the same song
through Zarz's Amazon road and carries on there; the Queue card says
**Zarz (Amazon)** when it does. Otherwise, try again later or use another source.

Verification runs a real Chrome on a virtual display inside the container. If
it fails, the log line beginning `Zarz: browser verification failed` says how
far it got (for example, that the Turnstile checkbox never ticked) and what
the browser last complained about. A container run as a user with no account
(`--user`, or rootless Podman) gets a writable home in `/tmp` automatically,
since Chrome will not start without one. If Cloudflare refuses the browser
from your network every time, verify by hand under **Settings, Connections,
Zarz**, ticking the box in your own browser (see
[Zarz](search-and-download.md#zarz)); the session is refreshed in the
background after that, so it is rarely needed twice. Or set
`SOURCE_ZARZ_ENABLED=false` (or switch Zarz off under Settings, Downloads,
Search) and let the other sources carry on.

Keep the data mount writable by the configured runtime user so sessions can be
saved beside the database under `zarz/`. A green source badge checks catalogue
access and the gateway's reported Tidal status, rather than a complete download.
Lossy responses and short clips are refused. See
[Zarz](search-and-download.md#zarz) for the supported route.

### The wrong version arrived (a remix, a live take, and so on)

- Report it from its Queue card. A blacklisted video or uploader stays out of future searches
- **Choose version** on the card lists the other candidates found, or searches again; see [Manage and Stats](queue.md#when-a-download-goes-wrong)
- To turn away live recordings or named versions automatically, see `REJECT_LIVE_VERSIONS` and `REJECT_VERSION_KEYWORDS`, and for somebody else's song entirely `REJECT_WRONG_SONGS`, in [Audio Quality and Metadata](audio-quality-and-metadata.md#checks-every-download-passes)
- If it was on an album, use [Search replacement](albums.md#repairing-an-album-track) so the album keeps its folder and numbering

### A track went straight to the bin after downloading

It was turned away as the wrong recording. It may be the wrong length for the
playlist or MusicBrainz, a version you asked to reject, or a watched-playlist track
whose artist or title did not match. Play it from **Manage, Bin**. If it is right
after all, **Restore** keeps it and marks the job completed; if not, delete it and retry. See
[Checks every download passes](audio-quality-and-metadata.md#checks-every-download-passes).

### Metadata quality issues

- Ensure `ENABLE_MUSICBRAINZ=true` in environment variables (or enable it in the Settings tab)
- AcoustID fingerprinting identifies most well-known tracks automatically; MusicBrainz text search is the fallback
- Both are confidence-gated; low-confidence matches are rejected rather than applied, so no metadata is better than wrong metadata
- AcoustID lookup is skipped for clips shorter than 30 seconds; MusicBrainz text lookup and source metadata remain available
- Obscure or newly released tracks may not be in AcoustID or MusicBrainz yet. With `ENABLE_DEEZER_METADATA=true`, Apple Music can fill missing album details after a confident artist/title match; cleaned source metadata remains the fallback
- If fingerprinting stops working, the shared built-in AcoustID key may have hit its rate limit. Register a free personal key at [acoustid.org](https://acoustid.org/login) and enter it in Settings, Downloads, Matching and Metadata, AcoustID API Key (or set `ACOUSTID_API_KEY` env var)
- A single wrong tag can be fixed with **Edit tags** on its Queue card

## Playlists and imports

### Browser fallbacks failing

- Large Spotify playlists need extra shared memory:
  ```yaml
  shm_size: '2gb'
  ```
  Add this to the `music-grabber` service block in `docker-compose.yml`
- If you see a truncation warning in the UI, the headless browser crashed; the error message should tell you why
- On ARM (NAS, Raspberry Pi) or low-RAM hosts, Chromium can silently crash even with `shm_size` set. Spotify then returns the embed result (up to ~100 tracks)
- Wrong `PUID`/`PGID` values can also prevent Chromium from launching; check those first

### SoundCloud set or Likes says SoundCloud refused the request (HTTP 403)

SoundCloud's firewall blocks some internet addresses outright, VPN exits and
hosting providers (VPS, cloud servers) especially. Nothing about the link is wrong,
and trying again straight away from the same address rarely helps; a VPN may fare
better once it moves to another exit, and better still is your home connection
rather than the VPN. The same block also stops SoundCloud search and downloads
from that address while it lasts.

If most of a set loads and a few tracks are missing, those few are usually
region-locked; the import says it is partial and carries on with the rest.

### Private Spotify playlist returns "not found" or "expired cookies"

- Private playlists require authentication cookies; see [Spotify private playlists](bulk-import.md#spotify-private-playlists-and-personal-library)
- If you had working cookies and they've stopped, Spotify invalidated the session (logout, password change, or long inactivity). Re-export from `open.spotify.com` and upload them in Settings, Connections, Spotify
- An amber warning banner appears in Settings when MusicGrabber detects the cookies have expired; it clears automatically when valid cookies are saved

### Watched playlist says tracks are downloaded, but the M3U is missing some entries

- First check Navidrome for stale missing-file records. A normal scan does not always purge deleted entries.
- In Navidrome, go to `Settings -> Missing Files`, then `Select All -> Remove From Database`
- Trigger a full library scan in Navidrome after that cleanup
- In MusicGrabber, refresh the watched playlist again (or remove and re-add it if you want a clean retest)
- Check Navidrome has `ND_SUBSONIC_DEFAULTREPORTREALPATH=true`; see [Navidrome](integrations.md#real-paths-for-accurate-m3u-entries)
- Short version: if Navidrome keeps ghosts, playlist routing gets confused

### Tracks routing to Singles instead of the playlist folder

- Check the watched playlist's own folder, and the Singles and Playlists folders in Settings, Library, Folders
- Auto-album routing may have filed the track with its album on purpose; the M3U still points at it there. See [Auto-album routing](file-organisation.md#auto-album-routing)
- A watched playlist with Generate M3U off keeps its tracks in its own folder

### Bulk import not finding songs

- Check the format is "Artist - Song" (with a dash separator)
- Try more specific search terms
- Some obscure tracks may not be on any of your enabled sources
- Check the results summary for failed searches

## Soulseek

### Soulseek results appear, but downloads never import

MusicGrabber must be able to see slskd's completed-downloads folder: the same host
folder mounted into both containers, with `SLSKD_DOWNLOADS_PATH` set to where it
appears inside MusicGrabber. Keep it outside the music library and every slskd share.
The full example is in [Soulseek (slskd)](integrations.md#searching-and-downloading).

New Soulseek accounts may also have downloads refused by peers until they have built
some reputation by sharing.

### Soulseek results are missing

- Switch Soulseek on in Settings, Downloads, Search Sources (or `SOURCE_SOULSEEK_ENABLED=true`); credentials alone do not enable it
- `SLSKD_REQUIRE_FREE_SLOT=true` (the default) hides peers with no free upload slot; set it to `false` if that leaves too little
- Soulseek searches listen for 12 seconds (30 for a whole album folder) and keep whatever has answered by then, so very slow peers can miss the boat
- Check slskd itself is running and connected to the Soulseek network

## Media servers

### Navidrome not seeing new files

- Verify the volume mount paths match
- Check Navidrome's scan interval if auto-rescan isn't configured
- Manually trigger a scan in Navidrome's UI
- If auto-rescan is configured, check MusicGrabber's logs for the rescan request failing

### Navidrome duplicate check reporting wrong paths

Set `ND_SUBSONIC_DEFAULTREPORTREALPATH=true` in Navidrome's environment. Without it,
Navidrome's API returns made-up paths (`Artist/Album/Track.mp3`) rather than real
ones, which breaks M3U entries for tracks Navidrome already had.

## Usenet and torrents

### Every Usenet release arrives packed

SABnzbd's category for Prowlarr's grabs is set not to unpack. Set its Processing to
+Unpack (or +Delete) in SABnzbd; **Test SABnzbd** in Settings warns about this. See
[Releases that are passed over](usenet-and-torrents.md#releases-that-are-passed-over).

### An album says Prowlarr found nothing

If Prowlarr is resting your Usenet indexers after a run of errors, the album says so,
and roughly for how long. Otherwise the album may simply not be posted under a name
MusicGrabber recognises as that album; the other sources take over either way.
