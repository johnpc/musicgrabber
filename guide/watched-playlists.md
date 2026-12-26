# Watched Playlists

Point MusicGrabber at a playlist on Spotify, YouTube (Mixes included), Apple Music,
Amazon Music, SoundCloud, Tidal, Beatport, Monochrome, Qobuz or ListenBrainz, a
UK Official Chart, or a song-of-the-day RSS feed, and it checks
for new tracks on a schedule and downloads them as they appear. Set it once, and new
additions turn up in your library without any further help from you.

<img src="../assets/WatchedPlaylists.png" alt="The Watched tab, with playlists from ListenBrainz, Spotify and Tidal kept current" width="560">

## Adding a watched playlist

1. Open the **Watched** tab
2. Paste a playlist URL. For ListenBrainz's weekly playlists, press **ListenBrainz** beside **Or add** and give a username instead
3. Choose its options:
   - **Sync mode:** Append or Mirror (see [below](#append-or-mirror))
   - **Check interval:** 30 minutes, hourly, 6 or 12 hours, daily, weekly, or monthly
   - **Generate M3U:** write a `.m3u` file and keep it current
   - **Keep source / Convert to:** keep the original audio, or use your configured output format
   - **Folder:** the standard Playlists directory, or a custom subfolder under your music root
   - **Sources and preferred source:** which sources it may use, and which wins a tie
   - **Re-download missing files:** inherit the global setting, or override it for this playlist
4. Click **Watch** (or **Add**, for a ListenBrainz username)

What each option does once the playlist is running:

- **Limit allowed sources**, useful when a SoundCloud set must stay on SoundCloud. The selection remains strict during automatic fallback and manual job retry; if every selected source is disabled or unavailable, the track fails instead of wandering off to another provider
- **Preferred source** is a same-quality tie-breaker. It never moves a lossy result ahead of an allowed, confident lossless candidate; if lossless sources are disabled or excluded, acquisition naturally starts at the best remaining lossy tier
- **Missing-file policy:** inherit the global **Re-download Missing Files** setting, re-download vanished files, or leave previously downloaded tracks alone after an external organiser moves them

Private Spotify playlists need your Spotify cookies, and private Apple Music library
playlists your user token; see [Bulk Import](bulk-import.md#spotify-private-playlists-and-personal-library).

## Spotify artist discographies

Paste a Spotify artist's `https://open.spotify.com/artist/<artist_id>/discography/all`
link into **Watched**. MusicGrabber treats the releases in Spotify's
**Discography → All** view as one track list and checks it on the normal watch
schedule. If a refresh only reads part of the discography, the watch warns you
and keeps previously known tracks, including in Mirror mode. Use **Bulk Import**
for a one-off download.

## SoundCloud Likes

To watch a profile's track Likes, paste `https://soundcloud.com/PROFILE/likes`
using the profile's SoundCloud handle. Use the public profile address in place
of the `/you/likes` shortcut in your SoundCloud library. MusicGrabber follows
individual track Likes. If SoundCloud returns an incomplete list, the refresh
keeps previously known tracks and warns that some entries could not be read.

## UK Official Charts

New and not sure what to watch first? Press **UK Official Charts** under the URL box
and tap a chart: the UK Top 40, the Top 100, the End of Year chart, or the Dance, Rock
& Metal, and Hip Hop & R&B singles charts. It is watched straight away with **Sync**
set to Mirror and **Generate M3U** on (you can see both change in the form), so the
playlist follows the chart week by week. Songs that drop out of the chart drop out of
the M3U and stay in your library. Nothing is added unless you tap.

Any other song chart on officialcharts.com can be pasted in like a playlist link,
including a past week's chart (`/charts/singles-chart/20261023/7501/`), which never
changes. Album, film and video charts list things a playlist cannot hold, and are
turned away with a note saying so.

The site only answers browsers, so each check opens the page in the bundled headless
Chromium. It takes about five seconds. The site writes every name in capitals, which
are turned into title case for the Watched list; tags come from MusicBrainz as usual,
which knows that it is Tate McRae and not Tate Mcrae.

## RSS and Atom feeds

Radio stations and music blogs publish a song a day as a feed: The Current's
[Song of the Day](https://feeds.publicradio.org/public_feeds/song-of-the-day),
[KUTX's](https://kutkutx.studio/category/song-of-the-day/feed), or
[Obscure Sound](https://www.obscuresound.com/feed/). Paste the feed's address like
a playlist link: the RSS or Atom feed itself (often ending `/feed` or `.xml`, or
behind the site's RSS icon), not the web page that shows the songs. Each item's
title names a song, and that song goes through the normal search, so you get a proper copy instead of the station's 128k MP3 with
"Minnesota Public Radio" as the artist. The feed's own audio is never downloaded.

- **What counts as a song:** a title that reads `Artist - Title`, `Artist: “Title”`
  or `Artist – “Title”`. A session tag such as `[Live In Studio 1A]` is dropped and
  the studio version fetched. A title that names only the song, or buries it in a
  sentence, cannot be read and is skipped. A feed where no title can be read, or a
  web page rather than a feed, is turned away when you add it
- **What is skipped:** EPs and albums (`Artist – ‘Name’ EP`), "Various Artists"
  posts, and shows with several songs an episode. The refresh says how many it
  skipped rather than guessing at them
- **Always Append:** a feed forgets old episodes as new ones arrive, so a feed is
  always watched in Append mode and its card has no Sync choice. Mirror would
  forget last week's songs the moment the station did
- **The first check takes the whole feed**, like any playlist. Most feeds hold a
  week or two; KUTX's goes back more than a year, so expect a few hundred
- **A feed that disappears** (its site answers 404 or 410) is paused after a few
  checks, like a deleted playlist, rather than failing every hour

Feeds are only read from the public internet: an address on your own network,
or a feed that redirects to one, is turned away. Bulk Import does not take feeds.

## Telegram channels

A Telegram channel that posts music can be watched like a playlist, and the songs
downloaded are the channel's own files. An administrator connects a Telegram account
first, then picks the channel and how many of its latest songs to start with. See
[Telegram account connection](integrations.md#telegram-account-connection).

### Watch a Telegram channel

1. Join the broadcast channel in Telegram using the account you connected to
   MusicGrabber. For a private channel, accept its invite in Telegram first.
2. As a MusicGrabber administrator, open **Watched → Playlists**, select
   **Telegram channel** under the URL box, and pick the channel. If you need to sign in first,
   open **Settings → Connections → Telegram**.
3. Set **Songs to start with**, then select **Watch Channel**. Start with about five
   on a busy channel, since the first check can download everything in that
   selection that is missing from your library. This sets a fixed starting
   post, so later checks also pick up new posts beyond those first few songs.
4. To test the full flow, post an audio file you own or have permission to use
   that is new to your library, with a filename such as `Artist - Title.flac`.
   Post a non-music file alongside it. Click **Refresh** on the watched playlist
   and check the queue and playlist folder. The song should be filed and the
   other file ignored.

### What gets filed

- **It only ever adds.** A failed song can be retried while it is still within
  the range covered by the check
- **A post needs an artist and a title**, in the file's details or in a name such as
  `Artist - Title.flac` or `07-Artist-Song_Title.mp3`. Audio posts with neither are skipped, and the playlist says how many
- **Every file is checked before it is filed**: it has to be music whatever its name
  says, whole, about as long as the post claims, and no bigger than 500 MB. If the post's file will
  not do, the song is looked for in your other sources instead, unless
  **Fallback** is off in Settings
- **Songs you already own are not fetched again**, whatever the channel's copy is like
- **Channels whose owner has turned off saving are refused**
- **Administrators only**, as it reads through the account connected for the whole server
- The newest 2,000 songs are read; beyond that the playlist says it is only part of the channel, and older ones that failed are no longer retried

## Append or Mirror

**Append** (the default): new tracks are downloaded and added to the M3U. Tracks
removed from the upstream playlist stay in your library and in the M3U, so it grows
over time. Use this to keep everything that was ever on the playlist.

**Mirror:** the M3U follows the upstream playlist's current state. A track removed
upstream drops out of the M3U on the next rebuild, and comes back if it reappears.
The audio file itself is never deleted, only its M3U entry. Audio left behind this
way can be swept into Singles by hand; see [Playlist housekeeping](#playlist-housekeeping).
Or switch on **Move departed to Singles** on a Mirror playlist's card and that happens
on its own: after each complete refresh, the files of tracks that left upstream move to
Singles. Only those files; anything you put in the folder yourself stays. A file is
also left in place when another watched playlist, a watched artist, or any M3U still
uses it, or when Singles already has a file of that name. A refresh that could only
read part of the playlist moves nothing. Each move and skip is written to the log.
It applies only to a playlist filed in its own folder (the Playlists folder or a
custom one); a playlist saving into Singles has nothing to move.

**Earlier versions:** with **Generate M3U** on, whenever a refresh is about to drop
tracks from the M3U or change their order, MusicGrabber keeps what the file held
first. Yesterday's Daily Jams, or a mirrored playlist's old running order, can then
be played again from **Playlists** in the [Native player](player.md). New downloads
joining the list do not count as a change worth keeping. The newest 30 versions of
each playlist are kept, in MusicGrabber's database rather than as files, so your
media server does not find a pile of extra playlists. Deleting the watch deletes its
versions.

If an importer reports a partial tracklist, MusicGrabber keeps existing tracks in
both modes and still queues additions it can see. Tracks missing from that list
are only marked as removed after a complete refresh. For example,
when Tidal's API is unavailable, its embed fallback exposes at most 50 tracks;
track 51 onwards stays in a mirror M3U until a complete refresh can confirm what
has actually left. Refreshing a single playlist shows the warning, and scheduled
checks log it. An informational warning, such as Qobuz being unable to read a
playlist's name, does not prevent confirmed departures from being recorded.

## How checking works

1. Add a playlist URL in the "Watched" tab
2. MusicGrabber fetches the current tracklist and stores a fingerprint of each track
3. A built-in scheduler checks each playlist at its selected interval
4. New tracks are queued for download, searching only the selected sources for the best quality available
5. If "Generate M3U" is enabled, a `.m3u` file is created and updated on every refresh as new tracks are downloaded

When the source supplies a track length, MusicGrabber saves it and uses it to
match the recording during automatic downloads and **Retry**. Existing watched
tracks pick up missing lengths on refresh, including when a ListenBrainz weekly
playlist rotates. If two versions share the same watched track identity, the
first occurrence supplies its initial length.

Each card shows live refresh state and stage: starting, fetching, diffing,
reconciling history, queueing, finalising, rebuilding the M3U, and done.

Automatic Bulk, Watch, Artist, and Album tracks use a persistent acquisition ledger.
Each owning refresh opens one bounded cycle through the currently healthy allowed
sources, tries confident lossless candidates before lossy ones, and records every
source attempt with its time and error. If the complete cycle fails, the next
scheduled refresh may open a fresh cycle in case availability has changed. The
earlier Queue rows and attempt history remain in place. Manual single-track result
selections are different by design: MusicGrabber honours the chosen service and does
not silently swap it for another one; Soulseek may try another peer for the same
recording before admitting defeat.

### Already in your library

Every track a refresh queues, all of them on a playlist's first import, is checked
against the library before anything is searched for. One you already have is marked
downloaded on the spot and goes into the M3U, without a Queue card. One the library
only nearly has ("Song (Live)" for "Song") waits in the Queue as
[Unsure](queue.md#unsure-might-already-be-in-your-library) until you say same or
different, and counts as pending meanwhile; later refreshes leave it alone rather
than queue it again.

A service that rewords a credit between refreshes does not unsettle the playlist
either. Amazon serves one of two page layouts per visit, and one says "Lady Gaga"
where the other says "Lady Gaga & Bruno Mars". When a track seems to leave just as
one with the same title and the same artist plus or minus guests arrives, it is
treated as the same track and keeps the wording the playlist first knew it by, so
nothing is downloaded again and mirror mode removes nothing.

Artist guest lists are not required to agree word-for-word across Spotify,
Navidrome, Lidarr, and the file on disk. MusicGrabber tries the complete credit
first, then falls back to the primary artist when a service has written
`Primary Artist, Guest` or `Primary Artist feat. Guest`. If a manual Search download
discovers that the primary-artist copy already exists, the watched row is reconciled
too: it leaves Missing, gains the reusable path where available, and joins the next
M3U rebuild. The guest artist has not been erased from history; the databases have
merely stopped arguing over the seating plan.

Filename matching is only the fast path. When that misses, MusicGrabber queries the
persistent Artist and Title index for audio beneath `music_dir`, excluding trash and
system folders. External renames, moves and retags become visible at the next daily
reconciliation (`LIBRARY_INDEX_RECONCILE_HOURS`). Until then, a renamed file may
escape the tag check. MusicGrabber's own file changes update the index immediately,
so a download, trashing, restore, upgrade swap or Queue retag is reflected at once
rather than at the next pass. If no usable completed index exists, the background
fallback retains its five-minute cache and refresh-on-missing-path behaviour, but
declines to start its own walk while the index's own first reconciliation is already
running for that root, so the two never end up racing each other over the same disk.
See [Library Index and Scans](library-index.md).

With missing-file re-downloads disabled, playlist and watched-artist cards show how
many previously downloaded tracks are no longer findable. Append playlists include
their retained historical tracks in that count, not just the tracks still present
upstream; those departed tracks remain historical and are never re-queued
automatically. Unresolved tracks that have left an Append playlist are rechecked
against your library no more often than `WATCHED_HISTORY_RECHECK_HOURS` (default 24).

### The schedule

The scheduler runs automatically inside the container. Control it with:

```yaml
environment:
  - WATCHED_PLAYLIST_CHECK_HOURS=24  # Maximum sweep interval (default)
  # Shorter per-playlist/per-artist deadlines wake sooner; 0 disables automation
```

Each playlist and watched artist has its own interval. The scheduler sleeps until
the earliest enabled item is due, without exceeding the global sweep interval above.
Adding, resuming, or changing an interval wakes it immediately to recalculate; there
is no restart ritual and no need to leave a sacrificial playlist by the router.

An item already refreshing waits for that run to finish. A refresh claim older
than `WATCHED_REFRESH_STALE_SECONDS` (default 1800) can be taken over by a new
check, so a crashed refresh cannot block a playlist for ever.

### Checking now

Click **Check All Now** to check enabled playlists whose refresh is due. It waits
for the checks to finish. Click **Refresh** on an individual playlist to check it
regardless of its interval. Both actions are available over the API (see
[API Reference](api.md)):

```bash
curl -X POST http://localhost:38274/api/watched-playlists/check-all
curl -X POST http://localhost:38274/api/watched-playlists/{id}/refresh
```

## Missing tracks

Each card shows the total, downloaded and missing counts. **Missing** lists the
tracks that never made it, and, when the missing-file policy is leaving vanished
files alone, the ones that downloaded once but whose file a refresh could no longer
find. Those are marked **not on disk**, and they are the tracks the card's "can no
longer be found on disk" warning counts. Each has:

- **Retry**, which searches again automatically
- **Ignore**, which stops MusicGrabber fetching the track: any running job is cancelled and refreshes skip it. Ignored tracks drop off Missing and sit in their own section of **Tracks**, each with **Unignore**
- **Search**, which shows candidate results to pick from by hand
- **From Library**, which matches a missing track to a file already in your library, and is the way to tell MusicGrabber where another tool has moved a file. The chosen file is recorded as the track's file, exactly as a download would be, so it joins the M3U and later refreshes leave it alone. If its tags disagree with the playlist you are asked to confirm, not refused. The match takes effect straight away and the card's warning count drops with it; the M3U is rebuilt in the background a moment later

**Tracks** shows the full list, with each track's status; a downloaded track whose
file has gone shows **not on disk** rather than a tick.

A track that has failed five automatic acquisition cycles is marked **gave up** and
refreshes stop requeueing it, since every source has already tried and failed it five
times and a sixth lap only wastes an evening. Retry still has another go whenever you
like. Clearing the Queue does not reset the count; the track's history lives with
the track, not the Queue row.

A download whose artist or title disagrees with what the playlist asked for goes to
the bin rather than into the playlist, so you can listen before deciding; see
[Watch Mismatches](queue.md#watch-mismatches).

<a id="listenbrainz-weekly-playlists"></a>

## ListenBrainz Created for You playlists

ListenBrainz reissues Daily Jams daily and Weekly Jams and Weekly Exploration
each Monday. Add a playlist by URL, or add your ListenBrainz username to watch
all its **Created for You** playlists. Adding by username defaults to Mirror and
uses a daily check for Daily Jams and a weekly check for the weekly playlists.
MusicGrabber follows the newest issue of the same playlist when the current
issue goes stale or its URL returns 404. If a watch has already paused, re-enable
it in Watched to resume checking.

The playlist's name carries the issue date, so its default folder and M3U are
dated. In **Mirror** mode, each issue has its own M3U, with earlier M3Us kept
beside it. In **Append** mode, the newest M3U accumulates the tracks added since
you started watching. Both modes keep the audio files and reuse tracks already
in your library.

## M3U files

With **Generate M3U** on, the playlist's `.m3u` is updated as each track finishes,
rather than when the whole refresh is done, and rebuilt after every refresh. Entries
are written relative to the M3U, including tracks reused from elsewhere in your
library or filed into Albums, so the playlist works wherever the library is mounted.
Navidrome's real-path mode helps MusicGrabber find a file Navidrome already has; see
[Navidrome](integrations.md#navidrome).

Once the file exists, **Play** on the playlist's card opens it in the
[player](player.md); every row under **Manage, Playlists** has a play button too.

### Editing M3U files

Playlist files are edited under **Manage, Playlists**: reorder, prune, add tracks you
already own, or bin the file. See [Playlists (M3U files)](queue.md#playlists-m3u-files).

## Playlist housekeeping

- **Orphaned audio:** find audio left behind by Mirror-mode removals and move it safely into Singles. **Move departed to Singles** does the same for one Mirror playlist after every refresh; see [Append or Mirror](#append-or-mirror)
- **Comment tags:** optionally stamp watched-playlist names into each track's Comment tag (`PLAYLIST_COMMENT_TAGGING`), for macOS Music smart playlists. To tag files you already have, call `POST /api/watched-playlists/tag-all-playlists-comment`

## Renaming a watched playlist

**Rename** on a playlist's card gives it a name of your own, which is handy when you
follow several DJs' playlists and want to know whose is whose. The card, the Tracks
tab's playlist picker, and its M3U take the new name, and so do its Comment tags from
the next refresh if comment tagging is on. Its folder keeps the original name, so
nothing already downloaded moves, and a refresh never puts the old name back. Hover
over the name on the card to see the original. To restore it, clear the name in the
**Rename watched playlist** dialog and choose **Save**.

With **Generate M3U** on, the existing `.m3u` is renamed to match, its entries
untouched, since the folder they point into has not moved. If a file of the new name
is already there, a playlist you made yourself perhaps, the rename is refused rather
than writing over it. A renamed ListenBrainz weekly playlist keeps a single M3U under
its new name instead of starting a dated one each week.

## Removing a watched playlist

Removing one cancels its refresh and any untouched import work; up to two active
downloads may finish. The audio and the Queue history stay.

## From a script

These are request sketches; add authentication when your install needs it. The API
uses `refresh_interval_hours` and `make_m3u`:

```http
POST /api/watched-playlists
{
  "url": "https://open.spotify.com/playlist/...",
  "sync_mode": "append",
  "refresh_interval_hours": 24,
  "make_m3u": true,
  "convert_audio": false
}

GET  /api/watched-playlists/{id}/missing
POST /api/watched-playlists/{id}/retry-track
{"artist": "ABBA", "title": "Dancing Queen"}
POST /api/watched-playlists/{id}/tracks/{track_hash}/ignore
POST /api/watched-playlists/{id}/tracks/{track_hash}/unignore
```

The full list is in [API Reference](api.md#watched-playlists).
