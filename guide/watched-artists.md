# Watched Artists

The **Artists** tab does three things: follow an artist on MusicBrainz so their new
singles download as they appear, browse any artist's albums (followed or not), and
**Find New Artists**, which suggests people you have not got yet based on what you
actually listen to, topped by a weekly **Made for you** list of tracks.

## Following an artist

1. Search by name and pick the right one from up to five MusicBrainz candidates, disambiguation included. A name only one artist answers to is picked for you
2. Choose what you are there for:
   - **Follow for Singles**: set the from-date, which defaults to today so your back-catalogue stays put, a daily, weekly or monthly check, and Keep source or Convert to, then **Watch Artist**
   - **Follow for Albums**: tick the albums to grab now (Select all and Select none help) and, if you like, **Automatically download future albums**, then **Download selected**
   - **Download an Album**: one album, just this once, with nothing followed or remembered; see [Albums](albums.md)
3. The artist's card then refreshes, pauses and resumes, lists missing and all tracks, opens their albums, and switches singles on or off

An earlier from-date lets older qualifying singles in. A follow can be albums-only
by switching singles off.

**Automatically add new albums** (on the card's album list) is off by default. Switching it on marks everything
already released as seen, so ticking it never starts a back-catalogue download; it
only collects albums released from then on. Older albums sit underneath the card for
browsing and picking off individually. A transient failure while handing a new
album to the queue is recorded and retried once on the next artist check rather than
making the release permanently "known but abandoned". Tracks already on disk are
recognised immediately, and followed-album labels are derived from the current
import and actual audio count rather than preserving "Queued" until the sun burns
out. With [Albums as individual tracks](albums.md#albums-as-individual-tracks) on,
the count comes from the import instead, since the folder is not where the songs
end up.

Each artist has its own check interval, and the same scheduler as
[watched playlists](watched-playlists.md#the-schedule) wakes for it.

## What following includes

Following uses MusicBrainz's release-level artist credits, identified by artist MBID
rather than by splitting names or guessing what "feat." means. This is MusicBrainz's
[`artist` browse](https://musicbrainz.org/doc/MusicBrainz_API#Browse), without a
separate `track_artist` pass for track-only appearances.

| Credit or release | Followed? |
|-------------------|-----------|
| Single credited to `A feat. B & C` | Yes, when following A, B or C, subject to the from-date and release-type exclusions |
| Artist credited only on a track on somebody else's release | No; the artist must also be in the release-level credit |
| Compilation or Various Artists guest appearance | Compilations are excluded; track-only credits on a Various Artists release are not followed either |
| Artist linked only as remixer | No; remixer relationships are not browsed |
| Release group typed Remix, Live, Compilation or Soundtrack | No, even if the followed artist has a release-level credit |
| Remix title on an otherwise ordinary single | Can appear; discovery does not infer release types from title text |
| Multi-track single, including A-side and B-side | All tracks from the qualifying release are considered |
| Album or EP | Available through album following and browsing, with the exclusions below |

Singles exclude release groups with any of these secondary types: **Remix, Live,
Compilation, Soundtrack, Interview, Spokenword, Audiobook, Audio drama, DJ-mix,
Mixtape/Street**. Albums and EPs use the same exclusions plus **Demo**. These rules
depend on how contributors have catalogued the release in MusicBrainz. A remix track
on a qualifying single can therefore appear even when a separately typed Remix
release would be skipped. Recording artist credits are kept in full, including join
phrases and credited aliases, falling back to the release credit when the recording
has none. Duplicate detection may recognise featured-credit variants as the same
track; it does not rewrite the displayed credit.

Expand **What does following an artist include?** in the Artists tab to see these
boundaries before following or changing an existing follow.

## Missing and failed singles

Tracks already in your library are marked downloaded, and ones still in flight are
left alone. A single whose file later vanishes is fetched again, unless
**Re-download missing files** (`REDOWNLOAD_MISSING_FILES`, on by default) is
switched off, which is the setting to change if an external organiser moves your
files. **Missing** lists what never arrived, with a Retry for each and **Retry All
Missing** to queue the lot as one bulk import. **Ignore** stops a single being
fetched until you **Unignore** it; ignored singles stay in the list, greyed out, and
Retry All Missing passes them by. A single that has failed five automatic cycles is
no longer requeued by refreshes, though Retry still has another go. Unfollowing keeps
every file already downloaded.

## Browsing albums

You can browse any artist's albums without following them at all: search, pick the
artist, and their albums are listed underneath. Picking and downloading an album is
covered in [Albums](albums.md).

## Find New Artists

The Artists tab's second half works out who you actually listen to (Native's own
[play history](player.md#play-history) once the last 30 days hold at least 20 plays,
otherwise Navidrome play counts if you use it, otherwise Plex's, otherwise your
[ListenBrainz](integrations.md#scrobbling-listenbrainz-and-lastfm) top artists for the
last week, otherwise what fills your library, otherwise what you have downloaded) and lays out rows of artists like
them that you have not got, each row saying why it is there. The rows are drawn at random from the forty artists you play
most, weighted towards your favourites, so no two visits give quite the same page.
Every suggestion comes with a preview of up to 90 seconds, deliberately not their biggest
hit, since that is the one you most likely already own. Each card names that taster
track as it scrolls into view. **Grab it** fetches it, and **Grab the lot** takes a
whole row as a single playlist.
Click any artist's name and their own lookalikes appear as a new row, with a
breadcrumb back out, for as long as you care to keep going. To start from someone in
particular, name them in the box at the top and press **Find Similar**.

<img src="../assets/FindNewArtists.png" alt="Find New Artists: rows of lookalikes for the artists you play most, each with a preview and Grab it" width="560">

Apple Music's catalogue (no account needed) and ListenBrainz supply the suggestions and the previews, not the downloads;
those come from your enabled sources like anything else. For lookalikes of an artist
in your search results, use [Similar](search-and-download.md#similar-artists).

### Made for you

Above the rows sits **Made for you, week N** with up to 25 tracks, built the first time you
open Find New Artists in a new week (weeks start on Monday) and kept until the next
one, so it holds still while the rows below keep reshuffling. About two thirds are
one track each from new artists like the ones you play. The rest are popular tracks
by artists you already play that your library does not have; those are checked
against the [library index](library-index.md), and until its first scan has finished
they are left out, so the list is new artists only. Any studio version of a song you
own counts as owning it: an edit, a radio or club mix, or a remaster. So does a song
filed under a credit the artist shares, so "CamelPhat & Elderbrook - Cola (Dark Matter
edit)" means CamelPhat's Cola is not missing. A live, acoustic, instrumental, or
remixed take is a different recording and can still be offered. One list never
carries two versions of the same song.

The list skips tracks the library index already knows about. It checks again each
time you open it, so something you grabbed on Tuesday reads **In library** on Wednesday.
Nothing that was on your list in the last eight weeks comes round again.

Each track has a preview and **Grab it**. **Not for me** (the cross) is for
good: a dismissed new artist is never suggested again, and a dismissed gap rules out
just that track. Dismissing every track leaves the list empty until the next week or
until you rebuild. **Grab the lot** queues the remaining tracks as one playlist,
named for the week and the day, with each track's length so the importer can pick
the right edit. It shows up in the Native player's Playlists once the downloads land.
**Rebuild** throws the list away and draws another (it will not repeat what it
just threw out), and if nothing new turns up your list stays as it was. Nothing
downloads until you click. Every account has its own list, and removing an account
removes it.

## From a script

Follow an artist with `POST /api/watched-artists`:

```json
{
  "mbid": "a74b1b7f-71a5-4011-9441-d0b5e4122711",
  "name": "Radiohead",
  "from_date": "2026-10-25",
  "refresh_interval_hours": 24,
  "convert_audio": false,
  "watch_singles": true,
  "auto_add_albums": false
}
```

`from_date` is required over the API (the UI fills in today's date). The full list
is in [API Reference](api.md#watched-artists).
