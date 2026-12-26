# Albums

MusicGrabber is a singles tool at heart, but it does the odd full album properly:
the right pressing from MusicBrainz, tracks numbered and tagged with album context,
cover files, and an optional album-local M3U. There is no separate Albums tab;
albums are browsed from **Artists** and **Bulk Import**, and the album browser is
hidden altogether with **Singles-only mode**. Already have most of an album?
[Incomplete albums](queue.md#incomplete-albums) finds the gaps and fills them.

<img src="../assets/AlbumMode.png" alt="An album's tracklist in the Artists tab, every missing track ticked, ready to download" width="560">

## Downloading an album

1. In **Artists**, search an artist, pick the right MusicBrainz candidate, and choose **Download an Album** (or **Follow for Albums** to tick several at once). Or, in **Bulk Import**, search by album name, or paste an album link
2. Pick an album and look over its tracklist; tracks already on disk are marked
   and greyed out. Every missing track is ticked: untick any you don't want (Untick
   all, then tick a couple, is the quick way to take two songs off a long album)
3. Choose whether to write an album M3U and, with Prowlarr or Torrents on, whether to fetch [the Dolby Atmos version](#the-dolby-atmos-version) too. Keep source or Convert to follows the switch in the header
4. Download Album. Only the ticked missing tracks are queued, each as its own Queue job,
   still numbered by its place on the album

The album lands in `Albums/Artist/Album/`. Equivalent folders and numbered or fuzzy
track names inside the configured Albums tree are reused rather than downloaded
again. Multi-disc and Various Artists groups choose the most complete official
release (passing over Blu-ray, DVD and surround editions) and keep the canonical
release-group credit and title. Artist browsing filters release groups by type, so
it is not a list of every release MusicBrainz has ever heard of.

### Albums as individual tracks

If something else files your music after MusicGrabber has downloaded it (beets,
say, moving each album from a staging folder into a read-only library), the album
folder never holds the songs for long, so every album looks missing and comes down
again. An admin can switch on **Albums as individual tracks** under Settings,
Library, Layout (or `ALBUM_TRACKS_FROM_LIBRARY`), and then:

- A track counts as already there if it is anywhere in the library, found the same way a single's duplicate check finds it, by name or by its artist and title tags. The tracklist marks it, and Download Album skips it.
- Each track is asked again just before it is searched for, since a whole-album download from Usenet or torrents can take a while and the song may have arrived meanwhile. A track skipped that way says **Already in your library**, and where, in Bulk Import.
- Every source is still tried, whole albums first, as above. New tracks still get the album's tags and track numbers, and land in the album's folder for your organiser to pick up.
- A followed artist's album counts what its import found and fetched, rather than what is in the folder.

It means one copy of each song: a track you already have on a compilation counts,
and an album that lists the same title twice gets it once. The Dolby Atmos version
is never affected, since your stereo songs are not its Atmos mix. The library has to
be inside the music folder MusicGrabber indexes, which is where it looks.

### Tracks that are pure silence

MusicBrainz titles a track that is nothing but silence `[silence]`. Nine Inch Nails'
*Broken* has 91 of them, a second each, before its two hidden tracks. Searching for
one only ever finds somebody else's song, so MusicGrabber makes them instead: digital
silence of exactly the length MusicBrainz gives, then converted, tagged, numbered and
filed like any other track. They show in the Queue with the source **silence**, and
their metadata comes from the **MusicBrainz tracklist**; nothing is searched, matched
or looked up for them, and Albums as individual tracks never takes one for another.

Only a title that is exactly `[silence]` counts. "Pig / [silence] / [unknown]" has a
song in it, so it is searched for as normal, as are silences on a Dolby Atmos import
or on an album from a source's own listing rather than MusicBrainz.

Album search in Bulk Import does not need an artist, so soundtracks and
various-artists compilations work, and album links from MusicBrainz, Spotify, Apple
Music, YouTube Music, Amazon Music, Beatport, Tidal, Monochrome and Qobuz go down the same
pipeline; see [Bulk Import](bulk-import.md#album-links-and-album-names). Followed
artists can also collect new albums as they come out; see
[Watched Artists](watched-artists.md).

Music MusicBrainz has never heard of, such as most film soundtracks, can come from
JioSaavn instead: the album link on one of its search results opens JioSaavn's own
tracklist, and Download Album takes each track off that album. See
[JioSaavn](search-and-download.md#jiosaavn).

## Where an album comes from

An album is fetched whole where it can be, so it arrives as one rip of one pressing
rather than a patchwork of eleven different people's ideas of *Rumours*:

1. **Usenet**, with Prowlarr switched on, is asked first; see [Usenet and Torrents](usenet-and-torrents.md)
2. **A whole Soulseek folder**, with Soulseek switched on, and **Monochrome's matches to the release** are next; see [below](#whole-albums-from-soulseek)
3. **Torrents**, with Torrents switched on, come last of the whole-album routes, since a swarm can take hours where the others answer in seconds
4. **Anything still missing** is found track by track from your enabled sources, as for any single

The first complete, lossless answer wins outright. Otherwise lossless beats lossy and
more tracks beat fewer.

### The Dolby Atmos version

With Prowlarr or Torrents switched on, the album page offers **Also the Dolby Atmos
version, if Usenet or torrents have one**. Tick it and the album is fetched a second
time, as its Atmos release, beside the stereo one:

- It goes in its own folder, `Albums/Artist/Album (Dolby Atmos)/`, and its tracks are tagged with that album name, so Plex and Navidrome keep the two versions apart rather than listing every song twice.
- It is left exactly as it arrives, never converted.
- Its tracklist is the album as it first came out, since that is what an Atmos mix is of, even when the stereo download takes a bigger anniversary edition.
- Only Usenet and torrents are asked, and only for a release whose name says Atmos. If neither has one, its tracks say so in the Queue; nothing is ever searched for track by track, because that would only find the stereo songs again.
- What turns up as Atmos in the audio category is almost always "Dolby Atmos for Headphones": a binaural render, ordinary stereo FLAC that plays on anything and sounds spacious on headphones. Multichannel Atmos (E-AC-3 or TrueHD) mostly comes on concert-film Blu-rays, which are passed over like any video.

Atmos releases are scarce, so expect "no Dolby Atmos version" more often than not.

### Whole albums from Soulseek

Album downloads (from the Artists tab, album links in Bulk Import, and followed
artists' new albums) ask Soulseek for the album as a whole. A folder qualifies only
if it is one person's copy of that artist's album, holds every track still missing
(or, for three tracks or more, all but one), and is one encoding throughout: all
lossless (FLAC, WAV, AIFF, APE or WavPack), or all MP3 320. A disc's folder inside
the album's ("Album/CD2") or beside its siblings ("Album (CD1)", "Album (CD2)")
counts as part of one album. A vinyl rip numbered by side ("A1. Airbag", then
"B1. Karma Police") and a multi-disc folder numbered run together ("0104 Otherside",
disc 1 track 4) count like any other folder, with nothing added or taken off for
being vinyl. Bonus tracks and artwork in the folder are ignored; a
folder whose name says live or remix does not count for the studio album. A
complete folder beats one a track short of the same quality. MusicGrabber then picks
in this order:

1. A complete lossless Soulseek folder, for the whole album.
2. Otherwise, whichever lossless answer holds the most tracks, such as a lossless folder one track short.
3. If nothing lossless matched, an MP3 320 Soulseek folder can supply the release. Monochrome's release matches prefer official FLAC and can use Indiachrome AAC or MP3 as backup. Its pinned tracks compete with ordinary per-track search at their actual quality: the FLAC as lossless, the backup at 320 kbps, so equivalent JioSaavn results precede a backup AAC or MP3.
4. Anything still unmatched, the missing track from a short folder included, is searched track by track, as before.

Each track remains its own Queue job, so retry, Choose version and repair work as
usual. If one file from the folder fails, that track falls back to another Soulseek
peer and then to your other enabled sources; the rest of the album carries on from
the folder. The folder search adds about half a minute before the first track
starts, which is a fair price for not getting eleven different people's ideas of
*Rumours*.

With Prowlarr switched on, a Usenet release is asked for before any of this; see
[Prowlarr and SABnzbd](usenet-and-torrents.md#prowlarr-and-sabnzbd).

## What lands on disk

```text
/music/Albums/Artist Name/Album Name/
    01 - Track One.flac
    02 - Track Two.flac
    cover.jpg
    folder.jpg
    Album Name.m3u
    .albuminfo
```

The extension follows Keep source or Convert to; `.flac` is just an example. The
numbered names assume an albums [naming template](file-organisation.md#naming-templates)
with `{track}` in it, such as `{Album}/{track} - {Title}`; without it, album tracks
keep their plain titles except where noted below.

- Tracks on a multi-disc album always get a disc and track prefix (`02-01 - Track.flac`), so the same title on two discs cannot land on one filename
- On a single disc, only titles that would share a filename (three "Interlude"s, say) get a track number (`02 - Interlude.flac`); every other track keeps its plain name, unless the template numbers every track
- The folder and file names come from the albums naming template, `{Album} ({Year})` for Lidarr's layout; an album that already has a folder keeps using it whatever the template says
- The `.albuminfo` sidecar records the chosen pressing, for later browsing and repairs
- Tags carry the album artist, release year, disc and track numbers, and track totals

An album already on disk from before MusicBrainz IDs (or from Lidarr, or filed by
hand) can be tagged from a chosen release afterwards, with a preview first; see
[Apply a release to an album folder](audio-quality-and-metadata.md#apply-a-release-to-an-album-folder).

## Repairing an album track

Open the album track list in **Artists** or **Bulk Import**, then choose **Search
replacement** beside the wrong or missing track. If a copy is present, confirm
moving it to the **bin** first. MusicGrabber searches using that track's credited
performer and title, then shows an album repair banner in **Tracks**. Preview the
results and download the correct recording there.

The repair keeps the actual album folder, including an equivalent folder already on
disk, and uses the pressing saved in its `.albuminfo` sidecar. The album artist,
title, year, per-disc track number and disc number come from that album context,
even if the source or a fresh metadata lookup suggests a single instead. The context
also survives Queue retries. Multi-disc replacements use a `disc-track` filename
prefix to distinguish repeated titles on different discs. Existing album-local M3Us
are refreshed after trashing and after the replacement lands, ordered by disc and
track; restoring the old copy refreshes them too. No new M3U is created just because
you repaired a track.

**Cancel** clears the repair destination for subsequent downloads. It does not
restore the old copy: use **Manage, Bin** to restore it if you abandon the repair.
A failed search or download leaves that copy in the bin. Repair refuses ambiguous
local matches, an album with active downloads, a stale track selection, and paths
outside the configured Albums tree. It also refuses to overwrite an earlier copy
already in the bin. MusicBrainz must be reachable to validate the selected pressing.

## Singles that belong on an album

**Auto-album routing** (`AUTO_ALBUM_SINGLES`, off by default) files singles and
playlist tracks into `Albums/Artist/Album/` when MusicBrainz resolves an album, the
same place a full album download goes. See
[File Organisation](file-organisation.md#auto-album-routing).

## From a script

Queue an album with `POST /api/albums/download`:

```json
{
  "artist": "Pink Floyd",
  "album_title": "The Wall",
  "release_mbid": "<concrete MusicBrainz release UUID>",
  "make_m3u": true,
  "convert_audio": false
}
```

It wants `album_title`, not `album`, and a concrete release MBID. An album-name
search (`/api/albums/search-release`) returns release groups, so resolve the chosen
one through `POST /api/albums/resolve` with its `release_group_mbid` first, and use
the `release_mbid` from the `match` it returns. A repair starts with
`POST /api/albums/repair-track`, and the `selection` it returns is passed as
`album_repair` to `POST /api/download`. The full list is in
[API Reference](api.md#album-downloads).
