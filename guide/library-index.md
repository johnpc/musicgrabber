# Library Index and Scans

How MusicGrabber keeps track of a library of any size, including one on a slow
network share, without reading every file every day. Nothing here needs setting up;
it is here for the curious, and for anyone whose NAS has started making noises.

## What the index reads

Every FLAC, Opus, M4A, MP4, WebM, MP3, Ogg, Oga, AIFF, WAV, WMA, APE, WavPack, and
AAC file under your music folder, whoever put it there. That is wider than what
MusicGrabber writes, on purpose: the [audit](audio-quality-and-metadata.md), the
[player](player.md), and duplicate detection all read the index, so a WAV you
filed by hand is reported, playable, and counts as already having the track.
An `.mp4` is read for its audio like any other file, so a folder of music videos
kept inside the music folder will be indexed too.

## Library scans and slow network shares

The playlist destination selector and Stats storage totals refresh in the
background. Watched playlist names and database-backed statistics appear
immediately; physical playlist names and storage figures show a scanning indicator
until their first complete scan finishes. Later requests use the last complete
result while refreshing snapshots older than five minutes. Files added or removed
outside MusicGrabber can therefore take a refresh to appear. Failed refreshes keep
the previous result and show a failure message; reopen the view after at least 30
seconds to retry. `GET /api/playlists` includes `scan_state` (`refreshing`, `ready`,
or `error`) and `scan_ready`; `GET /api/stats` includes `storage_scan_state`, with
`storage_bytes` and `file_count` set to `null` until a complete result is available.

Duplicate detection checks familiar filenames first, then queries the persistent
library index by Artist and Title, including featured-artist credit variants and
spellings without the accents. A
completed index survives restarts and remains usable while old or being refreshed.
Matches are checked against real files inside the user's library; a vanished copy
does not hide another valid match. No whole-library tag crawl runs for hits or
misses while that root has a usable completed index.

If the index is missing, inaccessible, corrupt or has never completed a scan, the
filename checks are the whole answer until it can help; downloads never wait for a
build. During a first build, a file another program has renamed may escape duplicate
detection and be downloaded again. There used to be a second, in-memory crawl of
every tag in the library to cover that window, and on a large library it fought the
index's own first walk for the disk until neither finished, so it has gone.
Switching Track Upgrades off stops its active pass shortly.

The upgrade scan also stopped reading files it has already seen. It used to
re-probe and re-hash every eligible file on every pass, which meant pulling the
entire library across the network once a day to establish that nothing had
happened. A file whose size and modification time both match the previous scan is
now re-ranked against your current quality target from stored data alone, so only
genuinely new or changed files are opened. The stored hash is still verified against
the real file immediately before any replacement, where it matters and where it
costs one read rather than thousands. The trade-off: a replacement that preserves
both size and timestamp exactly will not be noticed until something else disturbs
the file.

Every full-library scan shares one walker, and that walker now reads directory
entries directly rather than asking the filesystem the same questions repeatedly. A
pass over 1,675 files went from 16,475 metadata operations to 2,547, which is 9.84
per file down to 1.52. The scans that benefit are the persistent index, Track
Upgrades, the Stats storage totals and the admin library rebuild. (The provenance
report no longer walks at all; it reads the index.) Nothing about what they find changes; symlinked files and directories are
still skipped and NAS bins are still excluded, so nothing a scan returns can have
left the music root.

The Track Upgrades scan also writes its results in batches rather than saving after
every file, which on a large library removes tens of thousands of database flushes
per pass. A crash mid-batch loses at most that batch; the next scan rebuilds it from
the files themselves.

## The persistent library index

MusicGrabber keeps a persistent index of the audio files beneath each configured
music root: one row per file holding its size, modification time, inode, codec,
bitrate, duration, Artist and Title tags, and whether MusicGrabber downloaded it. It
is stored separately from the main application database, at
`/data/music_grabber_library_index.db` by default (`LIBRARY_INDEX_DB_PATH`).

The index is a cache and nothing more. The filesystem remains the source of truth. A
missing, cold, locked or corrupt index is an unavailable optional hint, never an
error: consumers retain their fallback behaviour. A completed index remains usable
regardless of age or an active refresh. It shares no locks or transactions with the
database holding your jobs, settings and watch lists, so index work cannot block a
download, and if it is ever corrupted the recovery procedure is to delete the file
and let it rebuild (losing any [sound analysis](#sound-analysis) with it). Upgrades that change the index's shape usually discard its
contents and rebuild them from disk rather than migrating; a cache has nothing worth
migrating, and the disk always knows. The exception is a change that only adds to
what is read from each file, such as the track and disc numbers the player uses, and
the genre, tempo tag, and MusicBrainz recording ID that "Songs like this one" ranks on,
or the album artist, release and original years, MusicBrainz release ID, compilation
flag, sample rate, bit depth, and channel count that albums and the player's format
line use: there the rows stay in place and the next scan reads every file's tags again, so
that one scan takes as long as a first build but nothing goes blind while it runs.

### Keeping it current

Reconciliation runs once a day per root (`LIBRARY_INDEX_RECONCILE_HOURS`), starting a
few minutes after the other schedulers have settled (`LIBRARY_INDEX_START_DELAY`).
Opening the player can start a first scan sooner for a music folder that has never
been scanned. If that scan fails, the next scheduled pass can try again. A
file whose size and modification time both match the previous pass is not opened at
all. A file that appears at a new path with a size and timestamp matching one that
has vanished is treated as a rename and keeps everything already known about it, so
an external organiser reorganising the library overnight does not force a full
re-read. Only genuinely new or changed files are opened, and each is opened once.

MusicGrabber's own file changes do not wait for that daily pass. Completing a
download, moving a file to the trash, restoring it, replacing it with an upgrade,
undoing that replacement and correcting tags through the Queue each update the index
on the spot. An arrival is recorded when the job is recorded complete rather than
when the file first lands, because integrity and bitrate checks run after the move
and may still delete it; failed jobs and playlist `.m3u` paths are not recorded at
all. A tag correction replaces the row rather than moving it, since the file's
contents changed and not just its name, and that one matters: duplicate detection
trusts the index's Artist and Title outright, so a stale row would refuse an
unrelated download as a duplicate of a name the file no longer carries. Each hook is
a hint, not a promise. If the index is missing, locked or corrupt the hook does
nothing and the daily reconciliation picks the change up as it always did.

### What it holds, and for whom

Files MusicGrabber did not download are indexed too, recorded as not ours. This is
deliberate and is most of the value: on a typical library the great majority of
files were never downloaded by MusicGrabber, and without a row saying so they are
opened on every scan, forever, to rediscover that.

The index is keyed on the library root rather than on the user. A file's size, codec
and tags do not change depending on who is asking, so users sharing a music root
share the rows instead of building an identical copy each. Users with different
roots get different rows, and every lookup still passes its result through the
existing containment check, which is what enforces isolation.

### Safety

Deletions are published only after a walk that completes successfully. If a walk
returns fewer than half the files the previous complete scan saw
(`LIBRARY_INDEX_DELETE_FLOOR`), the pruning step is refused outright, the reason is
logged and recorded against the root, and the index is left exactly as it was for
the next pass. A half-mounted share or a permissions change on one subtree must never
be published as "the user deleted their library".

A full build of a large library takes a while and logs its progress every 30 seconds
(`LIBRARY_INDEX_PROGRESS_SECONDS`) so it can be told apart from a stall. A
reconciliation that finishes inside that window logs nothing.

### Rebuilding it

To force a complete rebuild, stop MusicGrabber, delete
`/data/music_grabber_library_index.db` along with any `-wal` and `-shm` files beside
it, and start it again. The file list is derived entirely from the audio on disk and
comes back on the next reconciliation, which reads every file once. The one thing that
does not come back quickly is [sound analysis](#sound-analysis), which lives in the same
file and has to listen to the library all over again.
**Do not delete the main database**, which is not derived from anything and is not so
forgiving.

### Who uses it

Stats storage figures, duplicate tag checks, the Track Upgrades scan and the admin
library rebuild all read from the index, retaining their existing scans as the
fallback for when it cannot answer. The library health scan's Audit report has no
fallback: it is built from the index alone, so it waits for the first build to finish.
On a real library over SMB that took a report from eighteen minutes to eleven seconds,
most of which is the index checking it is still up to date.

The Track Upgrades scan is the largest beneficiary. Most of a real library was never
downloaded by MusicGrabber and can never become an upgrade candidate, yet every pass
used to open all of it to rediscover that. A row carrying the same size and
nanosecond timestamp now answers instead. Measured on a real library over SMB, a
steady-state pass over 1,673 files went from 33.6 seconds to 2.2, with 1,287 file
reads replaced by index lookups.

The settings for all of this are under
[Scheduler and library index](configuration.md#scheduler-and-library-index).

## Sound analysis

Songs like this one needs to know what each track sounds like, so MusicGrabber listens
to your library itself, slowly, in the background, at the lowest CPU and disk priority
(`nice` and `ionice`, so a Pi is not rinsed). For each track it measures tempo,
loudness, and brightness, and, once its sound models are downloaded, a fingerprint of
the sound itself plus mood and style scores. It is on by default; an admin can switch it
off under **Settings**, Track Upgrades (**Sound Analysis**), or with
`SOUND_ANALYSIS_ENABLED=false`, and it stops within one track.

- **Order:** tracks you have played most in Native first, then the most recently
  indexed, then the rest, so the button gets good on the songs you actually press.
- **Pilot first:** for now it stops after your 400 most-played tracks (then the
  newest), while the feature is tuned. **Sound Analysis: whole library** in Settings, or
  `SOUND_ANALYSIS_WHOLE_LIBRARY=true`, lets it carry on through everything.
- **Manners:** it waits while downloads, a Bulk Import, a lossless check, or a player
  conversion are running, and carries on by itself afterwards. New downloads are simply
  tracks nobody has listened to yet, so they join the queue with no extra step.
- **Retags and moves:** a retag changes a file's size and modification time without
  changing a note, so before throwing an analysis away MusicGrabber listens to one
  short stretch of the track again. If it hears what it heard before, the analysis is
  kept; if the file was replaced by something different, the track is analysed afresh.
  A moved file is found again by its artist, title, and length.
- **Models:** downloaded once, the first time analysis runs, into `/data/models`
  (a few tens of megabytes, checked against pinned checksums). If they cannot be
  fetched it measures basics only and tries again later; Settings says which mode it is
  in, and the button still works from tags.
- **Where it lives:** in two side tables in the library index database, so a rebuild of
  the index does not throw away hours of listening. That makes the index database worth
  keeping once analysis has run: delete it and the analysis starts again from nothing.
  Your files are never touched.

Credit where due: the sound models are Essentia's, by the
[Music Technology Group](https://www.upf.edu/web/mtg), Universitat Pompeu Fabra, licensed
[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/).
