# Manage and Stats

The **Manage** tab (called Queue until 4.7.2) looks after what is already on its way
or on disk. Every download is a job in its Download Queue, from the moment it is asked
for until long after it lands. This page covers following jobs, rescuing the ones that
failed, correcting what arrived, your playlist files, the bin, and the **Stats** tab.

<img src="../assets/Queue.png" alt="The Download Queue, with work in progress on top and the history below" width="560">

## The Queue

- **Five pills:** Manage is split into **Download Queue**, **Playlists** (your M3U files, see [below](#playlists-m3u-files)), **Retag** (see [Apply a release to an album folder](audio-quality-and-metadata.md#apply-a-release-to-an-album-folder)), **Save to Device**, and **Bin**. Only the Download Queue refreshes itself while you watch; the rest load when you open them. Peons see the Download Queue, Save to Device, and Bin
- **View progress:** see queued, in-progress, completed, and failed jobs. A line at the top says what is happening right now (how many are on the workbench and how many are waiting, or all caught up) and how many seconds ago it last checked
- **The whole history, a page at a time:** pages come from the server, so every job is reachable by paging, not only the newest 250. Ten to a page on phones, 25 on a computer, where the cards take one line each. The sort (newest first, or a status first) applies to the whole history, with work in progress always on top. A "later succeeded on retry" link finds its job on whichever page it is on
- **Search:** a search box narrows the queue by artist, title, album or playlist name, and searches the whole job history rather than only the page on screen, so fixing one wrong track out of a 900-track import does not mean paging through the other 899
- **Save to Device:** every completed download, newest first, with a Save button that downloads the file to whatever you are browsing on
- **Job details:** click completed/failed jobs to see source, timestamps, download duration, audio quality, metadata provenance, numbered acquisition cycles, source attempts, and the last error from each leg
- **Play:** completed downloads have a play/stop button for instant in-browser preview, without leaving the tab
- **Why this result?:** automated downloads record the scorer's reasoning, including the winning score and a few near misses

Whole albums from Usenet or torrents can take minutes before any track has a card,
so the album's own progress line shows at the top of the Queue until they do; see
[Usenet and Torrents](usenet-and-torrents.md#what-you-see-while-it-works).

## Unsure: might already be in your library

Imports and watched playlists ask the library about every track before they search
for any. A track you already have is skipped there and then, and never appears in
the Queue (Bulk Import lists it as **Already in your library**, with where). A track
the library only *nearly* has gets an **Unsure** card instead, with a hollow amber
dot, and waits for you:

- **Nearly** means the same artist, and the same title once every bracket and " - " suffix is set aside: "Drive (Live)" when "Drive" was asked for, or "Drive - 2011 Remaster". The ordinary duplicate check rightly refuses to call those the same recording, so the import asks rather than guess either way. Only the [library index](library-index.md) is asked, so only files with Artist and Title tags take part
- **Play** plays the copy you have, so you can judge by ear. Click the card for where it lives
- **Same, keep mine** files the track as already in the library, exactly as a duplicate is filed: it joins its playlist's M3U, and a watched playlist marks it downloaded
- **Different, download it** searches for the track and downloads it the way its import would have (lossless first, same destination and sources), without the duplicate check that found your copy
- **Sort them out**, at the top of the Queue whenever any are waiting, shows only the Unsure cards, with **Keep all mine** and **Download them all** to answer every one at once. Downloads still take turns, so all of them at once respects `MAX_CONCURRENT_DOWNLOADS`

An Unsure track never times out. A watched playlist's refresh leaves it alone and
counts it as pending, cancelling its import withdraws the question, and
`SKIP_DUPES=false` turns the whole check off.

## When a download goes wrong

- **Cancel:** a queued or downloading job has a Cancel button on its card. No further source is tried. A Soulseek download stops within a few seconds and is removed from slskd. From other sources, a file already arriving may still land, and then the job says completed, because it did. **Clear Queue** clears cancelled jobs along with the failures
- **Ignore track:** a failed or cancelled job from a watched playlist or artist can ignore the track behind it, so refreshes stop fetching it until you press **Unignore track** (on the card, or in the watched playlist's track list or the artist's Missing list). Cancel alone would not stick: a refresh opens a new job for any track it still lacks
- **Retry next option:** failed automatic jobs open a new numbered acquisition cycle, keep the failed Queue row, and try saved untried candidates before performing a fresh quality-led search across the original allowed sources
- **Choose version:** inspect the candidates saved during automatic search, preview them where supported, explicitly retry one (including an option already attempted), or search the allowed sources again. Album/playlist destination, expected identity, conversion choice, and source exclusions survive the rescue
- **Re-download:** repeat a completed or manually source-pinned download. Manually selected tracks keep this ordinary source-pinned re-download rather than Retry next option
- **Report bad tracks:** flag wrong tracks, ContentID dodges, or poor quality. Blacklisted videos and uploaders are suppressed from future searches; admins manage the list under Settings, Downloads, Blacklist
- **Edit tags:** completed downloads can be retagged from the queue, including artist, title, album, album artist, year, and track number. The editor opens with what the file carries now, and a field left empty keeps the file's existing tag rather than clearing it. MusicBrainz can have a guess too, which is handy when the filename is doing its best impression of a ransom note. Changing the album or album artist removes the file's [MusicBrainz IDs](audio-quality-and-metadata.md#musicbrainz-ids), and changing the artist or title removes the track's own, so the music server stops filing it by the old ones
- **Edit tags, Full view:** the editor opens on **Simple**; switch to **Full** for every tag MusicGrabber writes, each with its value in the file. They are grouped as Track, Album, Release, MusicBrainz IDs, MusicGrabber (the source, quality, codec, bitrate, and file ID it stamps), and ReplayGain. Edit any of them and save; **an emptied field is removed from the file**, and only the fields you changed are written. Several values in one field (a track by two artists has two MusicBrainz artist IDs) are separated with `;`. Below the fields, **Other tags** lists everything else the file carries, such as genre or an encoder note, read-only and exactly as found, so nothing is hidden and nothing unknown is touched. Cover art is reported (embedded or not) but not edited here; [Retag](audio-quality-and-metadata.md#apply-a-release-to-an-album-folder) handles covers. Renaming and the stale-ID rules work as in Simple: a new artist or title renames the file and clears the track's own MusicBrainz IDs, and a new or removed album or album artist clears them all, unless you type new IDs in the same save. Anything you typed carries across when you switch between Simple and Full. Guess from MusicBrainz is a Simple-view button.

Refreshes also give up on their own. A watched track that has failed five automatic
acquisition cycles, every source having had a go each time, is no longer requeued;
the watched list marks it **gave up**, and Retry by hand still has another go.

A wrong track on an album has a better route, which keeps its folder, numbering and
M3Us; see [Repairing an album track](albums.md#repairing-an-album-track).

## The bin

Deleting a file moves it to the bin rather than removing it, so a mistake costs a
click rather than a re-download. The **Bin** pill lists everything in your bin,
with per-file Play, Restore, and permanent Delete buttons, and **Empty Bin** clears
your own bin in one go. MusicGrabber itself never empties it; only you can.

- Files that fail mismatch or duration checks during download land here automatically, under the path they would have had in the library, so Restore puts them in the right place and you can listen before they vanish. So does a file that a new download replaces (an album retry, say)
- Restoring a rejected download also marks its failed Queue row completed, because you have chosen that version after all
- Nothing in the bin is ever overwritten: a second copy of the same name becomes `Title (2)`, and Restore refuses rather than replace a file that is back in its old spot
- Lyrics files travel with their audio
- On a multi-user install each account has its own bin, and nobody can browse, restore or empty anyone else's

The bin lives beside the database, at `/data/.trash/` by default, outside your
music folder; see [File Organisation](file-organisation.md#the-bin-and-quarantine).
Permanent deletion cannot be undone.

## Playlists (M3U files)

**Manage, Playlists** (it lived under Watched until 4.7.2) lists every `.m3u` in your Playlists folder (any depth), or
at the top of Singles if no Playlists folder is set, which is where MusicGrabber
files playlists itself. Each shows its track count and how many entries point at a
file that is not there. Admins and normal users only; peons do not see it.

Open one to:

- **Reorder** by dragging the handle (touch works), or with the up and down buttons
- **Remove** tracks, or **Remove Missing** to drop every entry whose file has gone. Entries pointing outside your music folder, which is how Navidrome and Lidarr write paths, are marked "not checked" and left alone, since MusicGrabber cannot see them to judge
- **Add Tracks** from your library, searched by artist, title, album or folder through the [library index](library-index.md). New entries are written relative to the M3U, the same way downloads write them
- **Delete Playlist**, which moves the M3U file to the bin (restorable from **Manage, Bin**) and never touches the songs it lists

**New Playlist** creates an empty one in the Playlists folder (or Singles). Saving
writes a temporary file and renames it over the original, and entries you did not
touch go back exactly as they were, `#EXTINF` lines and odd character sets included.
If something else changed the file while you were editing, usually a download
appending a track, the save is refused; reopen it and redo the edit.

M3Us that a watched playlist with **Generate M3U** switched on writes are rebuilt
from the database on every refresh, so they open **read-only**. **Save as Copy**
makes an editable copy beside the original. Edit the suggested name in the
dialog and choose **Save**. To stop MusicGrabber writing the
original at all, switch off Generate M3U on the watched playlist. Album-local M3Us
and `.m3u8` files are not listed.

## Watch Mismatches

A watched-playlist download whose artist or title disagrees with what the playlist
asked for goes to the bin rather than into the playlist. Admins see them all on the
Stats tab's **Watch Mismatches** pill, with a count whenever there is something in
it: play the copy, then **Restore** to keep it (it goes into the playlist and the
track is done) or **Retry** to fetch another, with the name check still on. Everyone
can do the same with their own: the copy is in **Manage, Bin**, and Retry is
on its Download Queue card.

## Clearing history

Completed and failed rows remain available for inspection until someone deliberately
uses **Clear Queue**. The browser asks for confirmation and the API independently
requires `?confirm=true`, which keeps an enthusiastic script or test run from erasing
the lot by accident. Clearing history also removes its live links from
watched-playlist tracks; Replace uses the playlist track's own stable identity, so it
still works after the Queue row has gone. Admins clear everyone's rows, standard
users their own, and peons cannot clear it.

Clearing history never touches the audio. Admins can also clear selected Queue
states, along with other database tidying, under Settings, System, Maintenance.

## Stats

The **Stats** tab shows download counts, success rate, a daily chart, top artists,
storage used, and search analytics. Admins and standard users see it; peons do not.

- **Straight to the failures:** clicking the Failed count opens the Queue showing only failed downloads, older ones included, still inside your own account's jobs and keeping any Queue search you had typed. Stats counts failures from every account, so on a multi-user install the Queue says when some of them belong to someone else. **Show everything** in the line above the list drops the filter and keeps the search
- **Sources:** a bar showing which sources your downloads came from, in each source's own colour
- **Storage:** the library's size and file count, refreshed in the background; see [Library Index and Scans](library-index.md)
- **Watch Mismatches** (admin only): see [above](#watch-mismatches)

An admin can reset the statistics, which deletes completed and failed job history
and the search log.

### Year in review

Year in Review puts your calendar year into a few cards, with commentary nobody
asked for. Starting in December 2027, it opens once per browser session from
1 December through 6 January. Until then it is available as an Easter egg.
It covers:

- how much you downloaded, when you started, and your busiest month, day, and hour
- your favourite artists and the source that brought most of each one in
- which sources did the work, and what quality actually arrived, fake FLACs included
- your searches, including the ones that found nothing
- what you played in Native and Winamp, and, with ListenBrainz connected, what you played everywhere else

It only ever shows the signed-in account's own data, admins included; an admin's
review also counts the downloads from before accounts existed, as Stats does. Artists,
sources, and quality count what is still in your library, so anything binned since is
left out. In January it reviews the year just gone. Automatic opening requires
activity for the year. Close it with **Done**, the cross, or Escape. The arrow keys
move between cards.
