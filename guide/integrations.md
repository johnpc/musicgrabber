# Integrations

MusicGrabber gets on with the rest of a home media setup: it tells your media server
when new music arrives, asks it what you already have, and can fetch from Soulseek
through slskd. Everything here can be set in **Settings, Connections**, each with its
own Test button, or by environment variable. Prowlarr, SABnzbd and qBittorrent have
their own page: [Usenet and Torrents](usenet-and-torrents.md).

<img src="../assets/IntegrationsAndCookies.png" alt="Settings, Connections: Navidrome, Jellyfin and Plex, each with a Test Connection button" width="560">

## Navidrome

Navidrome integration gives you:
- **Duplicate checks before downloading:** if Navidrome already has the track, the download is skipped, and its existing path is used for playlist M3Us instead
- **A heads-up in search:** results warn when a track is already in the library, including when a playlist says `Primary Artist, Guest` but the library quite reasonably files it under `Primary Artist`
- **A library rescan** after downloads complete

```yaml
environment:
  - NAVIDROME_URL=http://navidrome:4533
  - NAVIDROME_USER=admin
  - NAVIDROME_PASS=yourpassword
```

If running on the same Docker network as Navidrome, use the container name as the
hostname. `NAVIDROME_DUPE_CHECK=false` keeps the rescans but leaves Navidrome out of
duplicate detection.

When you choose a track result with an album, Navidrome and Lidarr must also
match the album before they can skip the download.

### Real paths, for accurate M3U entries

Also add this to your **Navidrome** docker-compose:

```yaml
environment:
  ND_SUBSONIC_DEFAULTREPORTREALPATH: "true"
```

By default, Navidrome's API returns synthetic paths (`Artist/Album/01-Track.mp3`)
rather than real filesystem paths. This env var makes it return actual absolute
paths, which MusicGrabber needs to correctly populate M3U playlists when a track is
found in Navidrome rather than downloaded fresh. The Settings, Connections, Navidrome "Test
Connection" button will warn you if this isn't set. The file must also be reachable
inside MusicGrabber's own music folder; real paths do not fix two containers
mounting the library in different places.

### Stale Navidrome records

If Navidrome still holds records of files that have gone, its duplicate answers can
point at ghosts and confuse playlist routing. The fix is in
[Troubleshooting](troubleshooting.md#watched-playlist-says-tracks-are-downloaded-but-the-m3u-is-missing-some-entries).

## Jellyfin

To automatically trigger a Jellyfin library scan after downloads:

```yaml
environment:
  - JELLYFIN_URL=http://jellyfin:8096
  - JELLYFIN_API_KEY=your-api-key-here
```

Get your API key from Jellyfin: Dashboard, API Keys, Add.

MusicGrabber uses Jellyfin's current `Authorization: MediaBrowser` token header,
which works with Jellyfin 12 and older supported releases. Jellyfin 12 disables the
deprecated `X-Emby-Token` method by default; MusicGrabber does not require legacy
authorization to be enabled, nor does an existing API key need replacing.

Jellyfin is used for rescans only, not duplicate detection.

## Plex

To automatically trigger a Plex library scan after downloads, and to let your Plex
play counts choose the Artists tab's recommendations:

```yaml
environment:
  - PLEX_URL=http://plex:32400
  - PLEX_TOKEN=your-plex-token-here
```

Get your token via Plex's own "Finding an authentication token" support article.
Plex scopes rescans to a library section rather than the whole server, so
MusicGrabber asks Plex which sections exist and refreshes every one it finds tagged
as a music library; no separate section ID setting is needed.

The same connection feeds **Find New Artists** on the Artists tab: the 500
most-played tracks in each music library, by Plex's own play counts, are added up
by album artist, so a guest spot on a band's album counts for the band. On a
"Various Artists" compilation each track counts for its own artist instead, and
the rows are built from whoever you play most. Navidrome comes first when both are
connected. The plays are those of whichever Plex account the token belongs to. Plex
is not used for duplicate detection.

## Lidarr

MusicGrabber can check Lidarr's library for existing tracks and show duplicate
warnings in search. Automatic downloads can reuse an existing path when Lidarr
reports one MusicGrabber can access:

```yaml
environment:
  - LIDARR_URL=http://lidarr:8686
  - LIDARR_API_KEY=your-api-key-here
```

Lidarr is used for duplicate lookups only. MusicGrabber does not trigger a Lidarr
rescan after downloads; configure scanning in Lidarr itself.

## Scrobbling: ListenBrainz and Last.fm

The Native player can send what you listen to on to ListenBrainz, Last.fm, or
both. It is off until you connect an account, and each MusicGrabber account
connects its own: your listens go to your profile, never to a housemate's.

A track is sent once it counts as played, by the same rule as the player's own
[play history](player.md#play-history): half the track or four minutes, whichever
comes first, and only for tracks over 30 seconds. Only plays from the moment you
connect are sent; your existing history stays on your server. Winamp records no
plays, so it sends none either. Peons have no Settings, so they cannot connect.

Each listen carries the artist, title, album and length from the library's tags,
plus the MusicBrainz recording, release and artist IDs when the file has them
(every identified download does; see
[MusicBrainz IDs](audio-quality-and-metadata.md#musicbrainz-ids)). ListenBrainz
matches a listen to the right recording far more reliably with them.

If a service is down, or refuses your token, listens wait on your server and are
tried again after 1 minute, 5 minutes, 30 minutes, 2 hours, and then every 6
hours. **A listen still unsent after 14 days is dropped**, the point past which
Last.fm ignores scrobbles anyway. Settings, Connections shows how many are waiting
and why. A listen the service reads and refuses outright (a malformed name, say)
is dropped at once, without holding up the others.

### ListenBrainz

1. On listenbrainz.org, open **Settings**, and copy your **User token**
2. In **Settings, Connections, ListenBrainz**, paste it into **User Token** and
   press **Save Settings**
3. Press **Test Connection**, which checks the token and fills in your username

Clear the token (the × at the end of its field) to stop and drop any waiting ListenBrainz plays.
**Server** is blank for listenbrainz.org. To
send to a compatible server instead, such as Maloja, Koito, or your own
ListenBrainz, give its ListenBrainz API address: the part before
`/1/submit-listens`, e.g. `https://maloja.example.com/apis/listenbrainz`. Some
compatible servers cannot check a token, so Test Connection says it is untested
rather than calling it good; the waiting count in Settings tells you soon enough
whether listens are getting through.

```yaml
environment:
  - LISTENBRAINZ_TOKEN=your-user-token
  - LISTENBRAINZ_URL=https://maloja.example.com/apis/listenbrainz   # optional
```

These environment variables apply in single-user mode. On a shared install,
each account sets its own token and server in Settings.

### Last.fm

Last.fm wants every app that scrobbles to have an API key, and MusicGrabber does not
ship one, so an admin sets it up once for the whole server:

1. Create an API account at last.fm/api (any application name will do; the
   callback URL can stay empty)
2. In **Settings, Connections, Last.fm**, paste its **API Key** and **Shared
   Secret**, and press **Save Settings**

From 1 December 2026, the API key owner's Last.fm account needs a Pro
subscription. Each listener connects with their own Last.fm account.
[Last.fm's API key announcement](https://support.last.fm/t/api-keys-will-require-pro-from-1st-december/121030).

```yaml
environment:
  - LASTFM_API_KEY=your-api-key
  - LASTFM_API_SECRET=your-shared-secret
```

Then each account connects its own Last.fm:

1. Press **Connect Last.fm**. A Last.fm tab opens asking you to allow MusicGrabber
2. Allow it, come back, and press **I've Approved It**

Your Last.fm password is never typed into MusicGrabber, which also means accounts
that sign in to Last.fm with Google, Apple, or Facebook work fine. **Disconnect
Last.fm** stops it, and drops any listens still waiting to go there.

## Soulseek (slskd)

MusicGrabber can search [slskd](https://github.com/slskd/slskd) (a Soulseek daemon)
for higher quality sources. When enabled, search results from YouTube and Soulseek
are shown together, ranked by relevance. Soulseek's declared codec and bitrate
contribute to that rank and also feed the separate minimum-quality filter, so a good
FLAC match still receives its due without pretending audio quality and title
relevance are the same measurement. The peer's `queueLength` is shown on the card
and applies a small capped rank penalty; it is never an exclusion rule, so a busy
peer holding the only good copy remains available. The peer remains visible as the
source of the download but is kept separate from the artist. Filename format
decorations such as `[FLAC]`, `[1733 kbps]`, and `[16-44]` are removed from
displayed titles, full release dates are parsed as one value, and bracketed artist
shelf labels are matched against the artist that was searched.

Bulk and watched-playlist jobs check their known artist/title against the local
library, Navidrome, and Lidarr before asking a Soulseek peer for any bytes. A search
result may still initially infer an artist from the remote path; after download,
MusicGrabber validates the file in private staging and prefers its embedded `ARTIST`
tag before metadata lookup, tagging, a second safety-net duplicate check, or
choosing the library folder. Untagged files fall back to the path guess, since even
a folder called `Music (FLAC)` is occasionally all the evidence the internet has
volunteered.

Soulseek is disabled by default. Turn it on in Settings, Downloads, Search Sources, or set
`SOURCE_SOULSEEK_ENABLED=true`. Entering credentials alone does not enable it.

### Searching only

Just the API credentials are needed to see Soulseek results without downloading
anything:

```yaml
environment:
  - SOURCE_SOULSEEK_ENABLED=true
  - SLSKD_URL=http://slskd:5030
  - SLSKD_USER=your-slskd-username
  - SLSKD_PASS=your-slskd-password
```

### Searching and downloading

This is where most people get tripped up, so here is the plain English version of
what needs to happen.

When slskd finishes downloading a track, it saves it to a folder on your server.
MusicGrabber needs to be able to see that same folder so it can pick the file up,
validate it, and copy the finished version into your music library. The two
applications are separate Docker containers, so they cannot see each other's files
by default. You have to give them both access to the same staging folder on your
server.

You do that by adding the same host folder to the `volumes:` section of **both**
containers in your `docker-compose.yml`. The path on the **left** of the `:` is the
folder on your server. The path on the **right** is where that folder appears inside
that container. The container-side paths can differ; `SLSKD_DOWNLOADS_PATH` must
match the path inside MusicGrabber, while slskd's downloads setting must match its
own mount.

Keep the three jobs in separate host directories:

- `/srv/music` is the finished library.
- `/srv/slskd/downloads` is temporary, unverified acquisition staging.
- `/srv/slskd/shares` contains only files you have deliberately chosen to share.

Do **not** put the downloads directory inside the slskd shares directory or
configure it as a share. A Soulseek filename or `.flac` extension is a claim from a
stranger on the internet, not a sworn affidavit. MusicGrabber only validates the
file after slskd has downloaded it. Keep it out of the music library too, or your
media server will index slskd's leftover copies and duplicate detection will find
those instead.

Here is a complete safe-layout example. Both containers see the staging directory as
`/downloads`, but MusicGrabber receives read-only access to slskd's copy:

```yaml
services:
  slskd:
    image: slskd/slskd
    volumes:
      - /srv/slskd/downloads:/downloads
      - /srv/slskd/shares:/shares:ro
    environment:
      - SLSKD_DOWNLOADS_DIR=/downloads    # tell slskd to save completed files here

  musicgrabber:
    image: g33kphr33k/musicgrabber:latest
    volumes:
      - /srv/music:/music
      - /srv/slskd/downloads:/downloads:ro
    environment:
      - MUSIC_DIR=/music
      - SOURCE_SOULSEEK_ENABLED=true
      - SLSKD_URL=http://slskd:5030
      - SLSKD_USER=your-slskd-username
      - SLSKD_PASS=your-slskd-password
      - SLSKD_DOWNLOADS_PATH=/downloads   # must match the right-hand path above
```

Both containers mount the same host staging folder, using `/downloads` inside each
for convenience. `SLSKD_DOWNLOADS_PATH` tells MusicGrabber where to find it.
MusicGrabber copies the chosen file into its private per-job staging directory under
`/music/.mg_staging/`, checks audio integrity, reads the embedded artist, and does
all the conversion, checking and tagging there, so the file only reaches the library
in one final move once it has passed everything. The unverified slskd copy is never
part of the finished library or the deliberate share. You can set the downloads path
in the MusicGrabber Settings tab instead of using the environment variable.

Copying is the default, so slskd's original stays put. **Move completed files** in
Settings (`SLSKD_MOVE_COMPLETED=true`) removes that copy when the mount permits it.
On the same mount this uses a rename; across mounts it copies, verifies the size and
SHA-256, then deletes the source. A read-only mount leaves slskd's copy in place and
logs the failed removal without failing an otherwise successful delivery. Enable
moving only if you want MusicGrabber to remove completed files from slskd's
downloads directory.

slskd may file a finished download under an album or source folder rather than the
path it was asked for, so MusicGrabber searches the whole completed-downloads folder
for it.

**If slskd runs on a different machine**, expose only its downloads directory over
NFS or SMB and mount that read-only in MusicGrabber. Keep the slskd share
directories separate and unmounted.

### Whole albums

Albums can be taken from one peer's folder in one go; see
[Whole albums from Soulseek](albums.md#whole-albums-from-soulseek).

### Notes on Soulseek

Soulseek is a P2P network. Most users run slskd behind a VPN. This integration only
talks to your slskd instance; it does not connect directly to the Soulseek network.
New accounts may see rejected downloads until they build reputation by sharing files.

`SLSKD_REQUIRE_FREE_SLOT` (on by default) shows only results from peers with a free
upload slot; switch it off if you are seeing too few. Failed transfers are retried
up to `SLSKD_MAX_RETRIES` times (default 5).

## AcoustID

AcoustID fingerprints each download to identify the actual recording; see
[Audio Quality and Metadata](audio-quality-and-metadata.md#identifying-and-tagging).
A shared key is built in but **may hit rate limits**, since everyone running
MusicGrabber shares it. Register a free personal key at
[acoustid.org](https://acoustid.org/login) and enter it in **Settings, Downloads,
AcoustID API Key**, or:

```yaml
environment:
  - ACOUSTID_API_KEY=your-key-here
```

## YouTube cookies

YouTube's bot detection sometimes blocks downloads with a 403. Uploading browser
cookies in **Settings, Connections, YouTube** fixes that, and also unlocks your own
account-personalised YouTube Music playlists.

1. Install a cookie export extension such as "Get cookies.txt LOCALLY" (Chrome/Firefox)
2. Export cookies from a browser where you are signed into YouTube, as a Netscape-format `cookies.txt`
3. Upload it in **Settings, Connections, YouTube**, and test it there

Downloads and playlist fetching, watched-playlist refreshes included, use your own
cookie file when available, falling back to the shared cookie file otherwise. The
fallback is deliberately switched off for account-personalised playlists: borrowing
another account's jar there would return a confidently authenticated list of
somebody else's songs, so a signed-in user gets their own cookies or a clear error.
Account-personalised YouTube Music playlists (Discover Mix, My Supermix, Liked Music
and friends) require cookies and will not be enumerated without them, because
YouTube answers a logged-out request with somebody else's recommendations rather
than an error.

Cookies expire now and then; re-export them if downloads start failing again. The
contents can also go in `YOUTUBE_COOKIES` (the file's text, not a path), which
overrides account-specific cookies for yt-dlp. The [YouTube Music library picker](bulk-import.md#browse-your-youtube-music-library)
uses your own upload in multi-user mode, or accepts `YOUTUBE_COOKIES` in
single-user mode. Spotify has its own cookies; see
[Bulk Import](bulk-import.md#spotify-private-playlists-and-personal-library).

## SoundCloud protected downloads

SoundCloud works for ordinary uploads without any extra setup. To enable supported
protected tracks, supply your own provisioned Widevine `.wvd` device file. The
Docker image includes the downloader plugin and Bento4; it contains no device
credentials.

### The simple setup

With the standard `./data:/data` mount:

1. Create a `soundcloud` folder inside your host's MusicGrabber data folder.
2. Place your file there, named `device.wvd`. On the host this is
   `./data/soundcloud/device.wvd`; inside the container it is
   `/data/soundcloud/device.wvd`.
3. Open **Settings, Connections, SoundCloud**, and press **Test Downloads**.
   It checks the device, downloads and verifies a complete protected track, and
   deletes the test audio. No restart is needed after adding or replacing the file.

A valid file enables the route automatically. Without one, protected and
preview-only results stay hidden; normal SoundCloud downloads keep working. If
SoundCloud rejects the device, downloads can fall back to other enabled sources,
subject to the job's source restrictions. The test reports the failure.

The default follows the directory containing `DB_PATH`, which is `/data` in the
standard image setup. If your host calls that directory "config", that is fine:
use the folder mounted into MusicGrabber, rather than creating another volume.

### Another file location

Enter the **path inside the container** in the Device File field, then save.
`SOUNDCLOUD_DEVICE_FILE` can set the same path and locks the field. A blank path
disables protected downloads. The path must be an absolute `.wvd` filename outside
the music and static folders.

A separate read-only mount is also supported, for example:

```yaml
volumes:
  - ./data:/data
  - /private/musicgrabber/device.wvd:/run/secrets/soundcloud.wvd:ro
environment:
  - SOUNDCLOUD_DEVICE_FILE=/run/secrets/soundcloud.wvd
```

Give the application user read access. For the normal UID/GID 1000 setup, keep the
host folder private and the file readable only by its owner (`0700` for the folder,
`0600` for the file); see [container ownership](installation.md#container-user-and-file-ownership)
if you use a different `PUID`/`PGID`. Do not put the file in your music library,
web directory, Git repository, or Docker image. The configuration volume may be
included in your own backups, so treat those backups as private too.

### Supplying a device

MusicGrabber does not supply or fetch `.wvd` files. Users choosing this route can
start with the [Real Device CDMS discussion on VideoHelp](https://forum.videohelp.com/threads/415466-Real-Device-CDMS).

### What this enables

The optional helper supports full CTR-encrypted AAC streams advertised by
SoundCloud. It does not turn a preview into a full song, unlock Go+ subscriptions,
or grant private-account access. The tested public-track route does not require
cookies; MusicGrabber does not send your YouTube cookies to SoundCloud.

Protected tracks can be downloaded and played from your library. Browser previews
of those protected streams are not provided. Normal unprotected previews play in
every browser, Firefox included: MusicGrabber repackages SoundCloud's HLS stream
as plain AAC on the way through.

The plugin runs in a separate Python environment, isolated from normal yt-dlp and
YouTube. Content-key logging is suppressed and the helper's on-disk key cache is
disabled. The device stays in runtime configuration; its contents are never
returned by the Settings API. Host/Docker administrators can still read the file,
as can the running process that needs it; this is not encrypted storage.

## Testing connections

Each integration has a Test button in Settings, so you find out now rather than at
the first download. **Check my config**, beside Save Settings, runs the connection
checks and flags conflicting settings. The full SoundCloud and Monochrome download
diagnostics run only from their own **Test Downloads** buttons; see
[Check my config](configuration.md#check-my-config).

| Test | What it checks |
|------|----------------|
| Navidrome | Credentials work, and warns if real-path mode is off |
| Jellyfin | The API key works |
| Plex | The token works, and which music library sections it will rescan |
| Lidarr | The API key works |
| slskd | Credentials work and search answers |
| Prowlarr, SABnzbd, qBittorrent | See [Usenet and Torrents](usenet-and-torrents.md) |
| YouTube and Spotify cookies | The session is still valid |
| Apprise and email | A test notification arrives |
| Monochrome | **Test Downloads** proves the whole route: it searches, downloads and probes a real track, then deletes it |
| SoundCloud | **Test Downloads** checks your optional device file, downloads and verifies a protected track, then deletes it |

## Telegram account connection

### 1. Get an API ID and hash

Sign in to [my.telegram.org](https://my.telegram.org), open **API development
tools**, and fill in **Create application**. Give it a recognisable title, such
as MusicGrabber. This registers an API client with Telegram and gives you an
`api_id` and an `api_hash`. See [Telegram's setup instructions](https://core.telegram.org/api/obtaining_api_id).

### 2. Connect MusicGrabber

1. As a MusicGrabber administrator, open **Settings → Connections → Telegram**.
   Enter the number in **API ID** and the hash in **API hash**.
2. Select **Show sign-in QR code**. On your phone, switch to the Telegram account
   that belongs to the channel, then open **Settings → Devices → Link Desktop
   Device** and scan the code. The image renews while you wait. **Cancel QR sign-in**
   returns you to the sign-in options.
3. If prompted, enter your Telegram **Two-Step Verification** password. You can
   check whether it is enabled in Telegram under **Settings → Privacy and Security →
   Two-Step Verification**. When sign-in is complete, MusicGrabber says
   **Connected to Telegram**.

If you cannot scan, choose **Sign in with a code instead** and enter your
international phone number. Use the new code delivered by the method shown
in Settings. If Telegram says it sent the code to the app, look for its
service chat on a device already signed in. If the code never arrives, try
QR sign-in.

### 3. Add a channel

Follow [Watch a Telegram channel](watched-playlists.md#watch-a-telegram-channel)
to pick a channel, choose where to start, and check what it files.

Keep the API hash, QR image, sign-in code, and password private. MusicGrabber
stores the account session and API credentials on its data volume. Keep the
volume and backups private too. Each MusicGrabber server needs its own sign-in.
If two servers write to the same library, watch each channel on just one of them.

**Disconnect** removes the local session and asks Telegram to revoke it. If
Telegram is unavailable during disconnect, open **Settings → Devices** in the
Telegram app and end the session there.
