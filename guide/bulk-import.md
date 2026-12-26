# Bulk Import

Bulk Import takes almost anything: playlist URLs, pasted `Artist - Title` lists,
MusicBrainz release links, album URLs from Spotify, Apple Music, YouTube Music,
Amazon Music, Beatport, Tidal, Monochrome and Qobuz, or simply an album name typed in.
Anything recognised as an album is routed through the [album pipeline](albums.md)
rather than flattened into loose singles. Album search does not need an artist
first, so soundtracks and various-artists compilations work; uncertain matches ask
which release you meant instead of guessing.

<img src="../assets/BulkImport.png" alt="A pasted list of songs in Bulk Import, about to become a playlist" width="560">

## Track lists

With **Lyrics preference (Best effort)** enabled, automatic downloads favour
the preferred lyrics rating amongst plausible matches, then compare audio
quality. When a fetched playlist supplies a rating for a track, MusicGrabber
prefers the playlist's edition. A label you type into a line, such as
`Artist - Song (Clean)`, takes precedence. Existing library copies can still
satisfy an import, and other editions can be downloaded if the preferred one
cannot be found.

Upload a text file or paste a list of songs in the format:

```
ABBA – Dancing Queen
ABBA – Super Trouper
Backstreet Boys – I Want It That Way
```

Various dash formats are accepted: `-`, `–`, `--`.

The app will:
- Ask the library about every song before searching for any: one you already have is marked **Already in your library**, with where, and never takes a download slot; one it only nearly has ("Song (Live)" for "Song") waits in the Queue as [Unsure](queue.md#unsure-might-already-be-in-your-library) for you to say same or different
- Search enabled sources for each song automatically
- Reject uncertain recording matches, then queue candidates by lyrics preference, if set, and audio quality
- Use the preferred source to break ties within the same lyrics rating group and quality tier
- Download up to two tracks from one import concurrently, subject to the global `MAX_CONCURRENT_DOWNLOADS` worker limit
- Show a success/failure summary
- Offer **Cancel**, which lets up to two active files finish and cancels everything untouched without deleting Queue rows
- Optionally create a playlist and route files into Playlists or a custom watched-playlist folder, including the songs the library already had. The name box suggests the M3U files already in the Playlists folder: pick one and the import is added to the end of it, its existing tracks kept where they were, or type a new name for a new playlist. A line under the box says which it will be, warns when the name belongs to a watched playlist (whose M3U is rebuilt from its source on every refresh, so additions would not last), and points out when "Save files to Playlists folder" is off, since the playlist then goes to Singles instead

Each track gets its own row as the import works through the list. Once a track has
an actual download behind it, its row becomes the exact same job card the Queue tab
shows, complete with Retry, Re-download, Report and Edit Tags, so a stubborn track
can be sorted out without leaving the tab. A track still being searched shows a
simple placeholder row until it reaches that point. Reloading the page or coming
back later reconnects to a still-running import automatically rather than losing
track of it.

When every other source has failed on a track, and Prowlarr is switched on, Usenet
gets a last go at it; see [single tracks, as a last resort](usenet-and-torrents.md#single-tracks-as-a-last-resort).

## Playlist links

MusicGrabber can import tracks from Spotify, Apple Music, Amazon Music, YouTube,
SoundCloud, Tidal, Beatport, Monochrome, Qobuz, Deezer, and ListenBrainz playlists,
and UK Official Charts song charts. Paste a
supported URL in the Bulk Import tab to fetch the track list, then import them via
the enabled search sources. To keep a playlist topped up instead of importing it
once, watch it; see [Watched Playlists](watched-playlists.md).

When a playlist supplies a track length, MusicGrabber uses it to favour the
version you saved. A plausible match comes before a clearly different length,
even if the latter is lossless. The downloaded file then has to fit the
[playlist's duration check](audio-quality-and-metadata.md#checks-every-download-passes).
Bulk Import keeps the lengths for unchanged lines after you edit or reorder the
list. If two identical lines have conflicting lengths, those lines use the
usual matching rules. When the requested and offered titles both specify a
volume, automatic matching rejects a different volume, even if it has better
audio quality. The same check applies when a download tries another source.

YouTube, SoundCloud, Tidal, Apple Music, and ListenBrainz can supply lengths in
the preview. If a track has no length, or Apple Music or Tidal falls back to
reading the playlist page, matching continues with the details available.

**How it works by source:**

- **Spotify small playlists (under ~100 tracks)**: Uses Spotify's embed endpoint to quickly fetch track data
- **Spotify large playlists (over 100 tracks)**: Automatically falls back to headless browser scraping; see [below](#large-spotify-playlists). A playlist of exactly 100, a Top 100 say, is read from the embed alone when Spotify's page confirms that is all of it
- **Spotify artist discographies**: Paste the artist's `https://open.spotify.com/artist/<artist_id>/discography/all` link to load the tracks from the releases in Spotify's **Discography → All** view. Public discographies work without cookies. MusicGrabber shows a warning if it could read only part of the catalogue. Spotify supplies the track list, and your enabled sources find the audio. You can also [watch the same link](watched-playlists.md#spotify-artist-discographies)
- **YouTube and YouTube Music**: Read through yt-dlp, Mixes included
- **SoundCloud** reads sets and individual track Likes. For Likes, paste the public profile URL in the form `https://soundcloud.com/PROFILE/likes`. DRM-protected tracks still come in by name for your other sources to find. MusicGrabber reports when it can read only part of the list, and says so when SoundCloud refuses the connection altogether ([why](troubleshooting.md#soundcloud-set-or-likes-says-soundcloud-refused-the-request-http-403)).
- **Apple Music**: Fetches the public page, extracts Apple's current web MusicKit token from the site bundle, then paginates their `amp-api` track endpoint directly. Falls back to the server-rendered HTML when needed
- **Amazon Music**: Playwright bootstraps Amazon's anonymous web session, then reads the complete ordered playlist from the app's JSON response. This avoids the rendered page's virtualised scrolling on long playlists; DOM scraping remains as a fallback. Amazon currently serves one of two web players per visit, and both are read. On UK playlists they name every track identically; on some `.com` user playlists the older one credits only the first artist of a collaboration, so the same playlist can come back worded slightly differently from one fetch to the next, which a [watched playlist](watched-playlists.md) reads as a changed track
- **Tidal playlists**: Fetches Tidal's public API in pages of 100 items, using the public token from its embed player and refreshing that token on an authentication failure. If the API is unavailable, falls back to the embed page, which only exposes the first 50 tracks, and warns that the import may be incomplete. Try again later for the full list. Watched playlists keep existing tracks during a partial refresh, including mirror M3U entries beyond the fallback's limit. Downloads can use any enabled source
- **Beatport playlists**: Top 100, genre charts, and editorial charts read straight from the page's server-rendered JSON. Beatport sits behind a Cloudflare check that turns away plain requests, so when it does, the page is loaded in the bundled headless Chromium instead, which takes about five seconds. Folder names are derived from the URL (`/top-100` becomes "Beatport Top 100", `/genre/techno/6/top-100` becomes "Techno Top 100")
- **UK Official Charts**: any song chart on officialcharts.com, read from the page after it loads in the bundled headless Chromium (the site turns away anything that is not a browser), which takes about five seconds. Album charts are turned away. See [UK Official Charts](watched-playlists.md#uk-official-charts)
- **Monochrome playlists**: Public `indiachrome.pages.dev/playlist/...`, `monochrome.st/playlist/...` (and older `monochrome.tf`) URLs carry a Tidal playlist UUID, so they use the same paginated Tidal API and limited embed fallback as a Tidal link. Personal `/userplaylist/` links live in Monochrome's own accounts and are not supported
- **Qobuz playlists**: any public playlist, as a store link (`qobuz.com/gb-en/playlists/...`) or a share link (`open.qobuz.com/playlist/...`, `play.qobuz.com/playlist/...`), read from Qobuz's public store pages 50 tracks at a time, no account needed. A playlist Qobuz features is named by its store page; a listener's own playlist is named only on its share page, which opens in the bundled headless Chromium and adds about five seconds. If that fails, the tracks still come in, filed as "Qobuz playlist" and its number
- **Deezer playlists**: any public playlist, as a `deezer.com/playlist/...` link (with or without a locale such as `/en/`) or a share link from the app (`link.deezer.com/s/...`, or the older `deezer.page.link/...`), read from Deezer's public API 500 tracks at a time, in Deezer's order, no account needed. Long playlists come in whole: the 400-track limit of Deezer's playlist page does not apply. Track lengths and explicit ratings come along too. If Deezer stops answering partway through, the tracks read so far come in, marked as a partial list. Deezer is only where the list comes from; the audio comes from your enabled sources as usual. Deezer playlists are one-off imports for now and cannot be watched yet
- **ListenBrainz** reads a playlist URL or a username to fetch every **Created for You** playlist. [ListenBrainz Created for You playlists](watched-playlists.md#listenbrainz-created-for-you-playlists)

### Spotify private playlists and personal library

By default, only public Spotify content is accessible. To unlock private playlists,
liked songs playlists, and anything else that requires a login, upload your Spotify
browser cookies in **Settings, Connections, Spotify**.

1. Install a cookie export extension such as [Get cookies.txt LOCALLY](https://chrome.google.com/webstore/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc) (Chrome) or [cookies.txt](https://addons.mozilla.org/en-US/firefox/addon/cookies-txt/) (Firefox)
2. Log in to [open.spotify.com](https://open.spotify.com) in your browser
3. Use the extension to export cookies for `open.spotify.com` as a `cookies.txt` file (Netscape format)
4. In MusicGrabber, go to **Settings, Connections, Spotify**, click **Upload cookies.txt**, and select the file
5. Click **Test Cookies** to confirm the session is active
6. Private playlist URLs will now work in Bulk Import and Watched Playlists

The `sp_dc` session cookie is what grants access. It has a long expiry (typically
~1 year) but will be invalidated if you log out of Spotify or change your password.
If a private playlist suddenly returns an error, your cookies have expired;
re-export and upload them again. MusicGrabber shows an amber warning banner in
Settings when it detects the cookies have stopped working.

### Apple Music private library playlists

Public Apple Music playlists and albums work without credentials, at any length.
Only private `music.apple.com/library/...` playlists need your Apple Music user
token: add it in **Settings, Connections, Apple Music**. In DevTools the header is called
`media-user-token` (Apple's docs still call it `Music-User-Token`; same value, and
MusicGrabber sends both). MusicGrabber fetches the web bearer token automatically
from Apple's public bundle, trying each candidate in that bundle until amp-api
accepts one, because only some of them work and Apple does not say which. If Apple
refuses every one of them for a library playlist, your user token has almost
certainly expired, and MusicGrabber says so rather than handing you a status code.

You can also provide it as an environment variable:

```yaml
environment:
  - APPLE_MUSIC_USER_TOKEN=your-music-user-token
```

### YouTube Music personal playlists

Account-personalised YouTube Music playlists (Discover Mix, My Supermix, Liked Music
and friends) need your own YouTube cookies, and will not be read without them,
because YouTube answers a logged-out request with somebody else's recommendations
rather than an error. See [YouTube cookies](integrations.md#youtube-cookies).

### Browse your YouTube Music library

1. Export a Netscape-format `cookies.txt` from [YouTube Music](https://music.youtube.com) while signed into the account you want. Upload it in **Settings, Connections, YouTube**.
2. In **Bulk Import**, click **Browse YouTube Music library**. Check the account name shown above the picker.
3. Choose a saved playlist, **Liked Music**, or **Saved songs**, then click **Load tracks**. Review the list in the editor and start the import when ready. **Saved songs** is the Songs shelf in YouTube Music, which is separate from **Liked Music**.
4. For a saved album, choose **Find album**, then review the MusicBrainz matches before queuing it. Saved albums appear when album browsing is enabled.

Each selection is a one-off import. You can return to the picker after each
import without copying another URL. If YouTube Music cannot verify the account
or shows a different account, re-export from a browser session signed into the
intended YouTube Music account. In multi-user mode, the picker uses the cookies
uploaded for your own MusicGrabber account.

### Large Spotify playlists

Spotify's embed API only returns approximately 100 tracks. When it comes back full,
MusicGrabber first asks Spotify's public page how many tracks the playlist has; if the
embed already holds them all, that is the answer, with no browser needed. For larger playlists,
MusicGrabber launches a headless Chromium browser (via Playwright) that:

- Loads the full Spotify playlist page
- Automatically dismisses the cookie consent banner
- Scrolls through the entire tracklist to load all tracks (Spotify uses virtualised scrolling that lazy-loads content)
- Extracts track information incrementally during scrolling
- Filters out "Recommended" tracks at the bottom (only numbered playlist tracks are imported)

This process takes a few seconds for playlists with hundreds of tracks. Very large
playlists (1000+) may take 10-20 seconds. The browser gives up after
`SPOTIFY_BROWSER_TIMEOUT_SECONDS` (default 180), or after
`SPOTIFY_BROWSER_STALL_SECONDS` (default 30) without finding another track.

The headless browser needs extra shared memory, which is why the compose examples
include:

```yaml
shm_size: '2gb'  # Required for Chromium
```

Low memory, a crashed browser or a wrong `PUID`/`PGID` can still cut a fetch short,
so check for a truncation warning rather than assuming a fetch is complete; see
[Troubleshooting](troubleshooting.md#browser-fallbacks-failing).

## Album links and album names

Bulk Import also accepts **MusicBrainz release URLs**, which are handled
differently: rather than filling the track list, they queue the release straight
down the album pipeline.

### MusicBrainz album URLs

Paste a `https://musicbrainz.org/release/<mbid>` or
`https://musicbrainz.org/release-group/<mbid>` link into the Bulk Import URL box and
MusicGrabber queues it as a proper album download rather than a flat track list.
Files land in `Albums/Artist/Album/` with cover art, an `.albuminfo` sidecar, and
track numbers from the release itself; tracks you already own are skipped.

The MBID is already in the URL, so there is no scraping or fuzzy name matching.
Release-group URLs (what MusicBrainz search links to) prefer an official pressing,
then the largest tracklist, then the greatest number of discs, with the earliest
date breaking ties. Pressings with a Blu-ray, DVD or other video disc, multichannel
audio, or a hybrid SACD's two layers are passed over, since their track counts are
the same songs in several mixes; they are only chosen when the group has nothing
else. A direct release URL can also resolve to a more complete official pressing
from the same group when MusicBrainz supplies enough information to prove the
difference; otherwise the selected release is retained. The group's canonical title
and artist credit are used when available. If "Create playlist" is ticked, the album
M3U name comes from the playlist name field.

### Streaming service album URLs

Album links from Spotify, Apple Music, YouTube Music (the auto-generated `OLAK5uy_`
album playlists), Amazon Music, Beatport releases, Tidal, Monochrome and Qobuz are
recognised too, and go down the same album pipeline. Monochrome album links work on
`indiachrome.pages.dev`, `monochrome.st`, and the older `monochrome.tf`. Indiachrome
Tidal album links are named by Tidal, and its `/album/d:ID` links by Deezer, until
Deezer closes its public API in January 2027. Older
`.st` links to Monochrome’s own catalogue still need that catalogue’s original
tracks API to answer; Indiachrome cannot translate those catalogue release IDs. Unlike a
MusicBrainz link there is no MBID in the URL, so MusicGrabber reads the artist and
album name off the page and matches that against MusicBrainz behind a confidence
gate: a clear winner downloads, anything doubtful asks which release you meant
rather than guessing. The tracklist always comes from MusicBrainz, never the
streaming service, so all a service has to do is name the record.

Amazon is the awkward one and needs a real browser to answer at all, so an Amazon
album link takes a few seconds longer than the rest. An album Amazon will not serve,
whether delisted, region-locked or just a wrong link, fails honestly rather than
matching the wrong record.

### Album names

Type an album's name and MusicGrabber searches MusicBrainz for it, no artist needed,
so soundtracks and various-artists compilations work. Pick the release you meant
from the results. Browsing and downloading from there is covered in
[Albums](albums.md).

## Splitting long DJ mixes and compilation uploads

Paste a single YouTube video (a `youtube.com/watch`, `youtu.be`, or `music.youtube.com`
link) into the Bulk Import Fetch box and, if it runs over 12 minutes, MusicGrabber offers
to cut it up rather than download it as one blob. Pasting it into the Tracks search box
gets you here too. A shorter video goes to Tracks, which finds it and the song. It
never guesses a boundary: it prefers YouTube's own chapters, then a cue sheet hunted
out of the description or comments, and otherwise hands you an empty table (or a box
to paste your own cue sheet into) to fill in by hand. Either way you get an editable
start/end/title/artist preview before a single byte downloads.

Confirming it downloads the audio once, cuts each segment with ffmpeg, runs the
usual integrity check, and tags directly from the table, landing the lot in
`Albums/Album Artist/Video Title/` with cover art from the video thumbnail.

## From a script

A bulk import can be started over the API. These examples assume a single-user
install without an API key; add a bearer token or `X-API-Key` when one is needed
(see [API Reference](api.md)). The request takes one `songs` string of lines and a
comma-separated `preferred_sources` string, not arrays:

```bash
curl -X POST http://localhost:38274/api/bulk-import-async \
  -H 'Content-Type: application/json' \
  -d '{"songs":"ABBA - Dancing Queen\nABBA - Super Trouper","preferred_sources":"youtube,monochrome","convert_audio":false}'

curl http://localhost:38274/api/bulk-import/{import_id}/status
curl http://localhost:38274/api/bulk-imports
curl -X POST http://localhost:38274/api/bulk-import/{import_id}/cancel
```

To carry lengths over from a playlist read, include a `playlist_durations`
object with each trimmed `Artist - Title` line as a key and its length in
seconds as the value. Use the order of `tracks` and `items` from
`/api/fetch-playlist` to pair each line with its `duration_seconds`. This value
can include a fractional second, or be `null` when the length is unknown.
