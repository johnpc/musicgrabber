# Audio Quality and Metadata

MusicGrabber keeps the source's audio quality and the format you store it in as two
separate facts. A lossy track converted to FLAC is still lossy, merely in a larger
coat. This page covers formats and conversion, the checks every download passes,
how files are identified and tagged, loudness, track upgrades, and the provenance
audit.

## Source format and conversion

MusicGrabber keeps the provider's source format by default. This avoids unnecessary
re-encoding and prevents a lossy web download from turning up in a FLAC overcoat
pretending it has always summered in the south of France.

If you prefer a uniform library, choose **Convert to** and select FLAC, AIFF, ALAC, Opus,
or MP3. Opus, MP3, and the bitrate-limited AAC-in-M4A choices are lossy; when one is
selected the Settings screen warns that converting a lossless source will
permanently discard quality. FLAC, AIFF, and true ALAC preserve genuinely lossless input,
but converting YouTube, SoundCloud, MP3, AAC, or Opus audio to a lossless container
cannot restore information that has already gone missing. Zarz, Soulseek, Usenet, and torrents
may provide native lossless files; MusicGrabber records the known source and stored
formats separately so the distinction survives the trip into your library.

| Output | Quality setting |
|--------|-----------------|
| FLAC | Lossless |
| AIFF | Uncompressed PCM in `.aiff`; preserves sample rate and known integer precision at 16, 24, or 32 bits. Sources without a declared bit depth use 24 bits |
| ALAC in M4A | `ALAC_BITRATE=lossless` (the default) |
| AAC in M4A | `ALAC_BITRATE` of `320k`, `256k`, `192k` or `128k` |
| Opus | `OPUS_BITRATE`, default `256k` |
| MP3 | `MP3_BITRATE`, default `v2`, or `v0`, `320k`, `256k`, `192k`, `128k` |

Conversion is off for new installs (`DEFAULT_CONVERT_AUDIO=false`); switched on, it
converts to `AUDIO_FORMAT`, whose default is `opus`.

When the chosen target format is itself lossy, the **Convert lossless sources only**
toggle (`CONVERT_LOSSLESS_ONLY`) skips the re-encode for a source that was already
lossy: an MP3 or AAC file, or a track already delivered as Opus, is kept exactly as
downloaded rather than being hopped into a different lossy codec for no quality
gain. Only genuinely lossless sources (FLAC, ALAC, WAV, AIFF, APE, and WavPack)
are converted. Off by default, and irrelevant when the target format is FLAC, AIFF,
or true ALAC, since those never had anything to skip.

WAV, AIFF, APE and WavPack (from Soulseek, Usenet or torrents) end up in your
conversion format like everything else, or as FLAC if you keep source formats.
With AIFF selected, these files convert directly to AIFF; an existing `.aiff`
file is kept without rewriting its audio. AIFF files are larger than compressed
lossless formats such as FLAC and ALAC, and browser playback depends on the
browser's AIFF support. Metadata, embedded artwork, playlist comments, ReplayGain,
library indexing, and provenance tags are supported. A lossy source in an AIFF
file is still recorded and assessed as lossy.

What each source supplies:

| Source | Quality |
|--------|---------|
| Monochrome | Official catalogue matches rank as lossless. Most arrive as FLAC, some as 320 kbps AAC. Indiachrome offers AAC or MP3 at 320 kbps when available. The actual format and duration are checked. Only the official catalogue confirms the matched ISRC |
| Zarz | Full CD-quality FLAC through `api.zarz.moe`; actual codec, precision, sample rate, and catalogue duration checked. DASH audio is assembled without re-encoding; [verification and limits](search-and-download.md#zarz) |
| YouTube, SoundCloud | Lossy web audio; converting it to FLAC cannot restore anything |
| JioSaavn | Usually 320 kbps AAC, sometimes 160, saved as `.m4a` |
| zvu4no | MP3; quality depends on the file |
| Soulseek, Usenet, torrents | Whatever the uploader had, FLAC included; a `.flac` extension is a claim, so the bytes are checked |

## Checks every download passes

Before a file reaches the library it must be a non-empty, readable audio stream, and it
is checked for the tricks a bad upload plays:

- **It plays, all the way through:** every file is decoded to the end, because a header can say anything. A file that decodes to nothing is refused, as is one that holds less than its own header promises: a download cut off partway, or a 30-second preview wearing a full-length header. A header that undersells the audio is corrected without touching the audio itself. A FLAC encoded to a pipe, or copied out of streaming fragments, says it holds no samples, so the true count is written in; a fragmented M4A, or an MP3 with no Xing header, is repackaged as it stands so players show the right length. The length every later check uses is the one that decodes
- **Not a sound in it:** a file that never rises above -50 dB from start to finish is refused, the same threshold as the silence padding check below. An album track whose MusicBrainz title is exactly "[silence]", like the 91 one-second tracks on Nine Inch Nails' Broken, is the one exception, and MusicGrabber makes those itself rather than searching ([Albums](albums.md#tracks-that-are-pure-silence)); a title that only includes it, such as "Pig / [silence] / [unknown]", is not
- **Preview segments:** audio starting more than 1 second in is treated as a preview or shifted segment, not the full track
- **Silence padding:** 8 or more continuous seconds below -50 dB within the first 60% of the track, ignoring anything that starts in the first 15 seconds, flags a sabotaged upload (the classic ContentID dodge). The last 40% is left alone for hidden tracks. An album track whose MusicBrainz title lists a deliberate silence, such as Coal Chamber's "Pig / [silence] / [unknown]", skips this one check. A single has no MusicBrainz title yet when it is checked, so it is always scanned
- **Wrong length.** For an automatic pick with a known playlist length, the recording must be within 4 seconds or 3% of that length, whichever is wider. A playlist mismatch rejects the download for that playlist. With no playlist length, MusicBrainz's expected duration, when available, has a 10% tolerance. Tracks from a matched whole release skip this check.
- **Short manual picks.** Choosing a specific result bypasses the playlist or MusicBrainz duration check. The independent completeness check still rejects audio shorter than the selected result's advertised duration by more than both 10% and 15 seconds. Files still pass the usual integrity checks when the source supplied no duration.
- **Unwanted versions** (opt-in): `REJECT_LIVE_VERSIONS` bins a confidently identified live recording when you did not ask for one, and `REJECT_VERSION_KEYWORDS` does the same for words such as `demo, acoustic, radio edit, remix`, matched only inside a version annotation so "Demolition Man" survives the word "demo"
- **Wrong song** (opt-in): `REJECT_WRONG_SONGS` (**Reject Wrong Songs** in Settings) bins a download when AcoustID's fingerprint is at least 90% sure and every recording it is filed under has a different artist *and* a different title from the one asked for. One recording that shares a word with what you asked for, a near spelling, a "Various Artists" credit, or names in two different scripts keeps the file, as does a result you picked by hand from search. The result is blacklisted (Soulseek files are only binned, so one mislabelled track does not ban a peer) and a watched playlist's retry looks elsewhere. It needs MusicBrainz lookups on, and an ISRC match (Monochrome) skips fingerprinting, so has nothing to contradict. Strict on purpose: a rare track whose fingerprint someone submitted under the wrong name is binned too, and the Bin can give it back
- **Right artist** (`STRICT_ARTIST_MATCH`, on by default in this fork): album, bulk and watched downloads already know who the track is by, and the file has to prove it. A fingerprint that names the artist is proof; so is the expected length together with the uploader or title naming them, or YouTube Music's own artist metadata. A fingerprint naming somebody else, or another song by the same artist, is rejected and the result blacklisted. A file nothing can confirm goes to the Bin, where you can restore it, and the next result is tried. These downloads are tagged with the artist and title you asked for, never the uploader or video title. Tracks you pick by hand are never affected.
- **Minimum bitrate** (opt-in): `MIN_AUDIO_BITRATE` rejects lossy files below a threshold; lossless always passes
- **Really lossless?** (opt-in): with the [lossless check](#lossless-check) on, a lossless download (FLAC, WAV, AIFF, APE, WavPack, or ALAC) is read for the marks a lossy encoder leaves, before it is converted to anything. Nothing is rejected on the answer; a probable transcode is recorded as lossy, so the Audit and Track Upgrades treat it as what it is

A file turned away as the wrong recording (the wrong length, an unwanted version, or
a watched-playlist mismatch) is moved to the [bin](queue.md#the-bin) rather than
deleted, so you can listen and restore it if the check was wrong. One that fails the
basic integrity checks is discarded with its staging folder, and the job moves on to
the next candidate or fails.

## Identifying and tagging

With `ENABLE_MUSICBRAINZ=true`:
1. Fingerprints the downloaded audio with AcoustID/Chromaprint to identify the actual recording
2. If AcoustID matches confidently (a score of 0.8 or better), uses the correct artist, title, album, and year from MusicBrainz. One fingerprint is often tied to several recordings that fit equally well (the studio take, and bootlegs that reused its audio); a tie goes to a recording whose length fits the file, then to the one released most widely other than live
3. Falls back to a text-based MusicBrainz search if fingerprinting fails or scores too low. For bootleg-heavy catalogues where the best search hit appears on only a handful of releases, it checks the exact-title single/EP release group and follows the recording reused across its official editions back to a studio album; well-supported results keep the normal two-request path
4. Falls back to cleaned source metadata if neither lookup finds anything. With `ENABLE_DEEZER_METADATA=true` (the default), Apple Music can fill missing album details after a confident artist/title match
5. Uses the album the source itself files the track under, where it knows one: JioSaavn does, with the album's year and its own artists as the album artist, so a soundtrack's songs stay one album in Plex however many singers it has
6. Sets album to "Singles" by default when no album is found
7. Fetches proper cover art using Cover Art Archive, then iTunes/Apple Music fallbacks, keeping source thumbnails as the last resort. Album cards use Apple Music's album search endpoint rather than sending an album name through its track search

Clips under 30 seconds are too short to fingerprint, so they skip straight to the
text search. Every step is confidence-gated: no metadata is better than wrong
metadata. Album downloads and repairs carry their release with them, which takes
priority for the album artist, title, year and numbering.

Whichever step finds the album, the album artist is the album's own, never the
track's credit: "tv off" by Kendrick Lamar & Lefty GunPlay is tagged with Kendrick
Lamar as the album artist, like the rest of GNX, so a music server shows one album
rather than one per guest.

A shared AcoustID key is built in, but it **may hit rate limits**. Register a free
key at [acoustid.org](https://acoustid.org/login) and set it in Settings or with
`ACOUSTID_API_KEY`; see [Integrations](integrations.md#acoustid).

Tags include the artist, title, album, year, track and disc numbers where known,
cover art, and where the file came from: MusicGrabber writes `SOURCE`,
`SOURCE_QUALITY`, `SOURCE_CODEC` and `SOURCE_BITRATE` tags, which the
[provenance audit](#audio-provenance-audit) and [track upgrades](#track-upgrades)
read later. The Queue shows each job's metadata provenance.

### MusicBrainz IDs

A track MusicBrainz identified also gets its MusicBrainz IDs, under the names
Picard uses: the recording (`MUSICBRAINZ_TRACKID`, a `UFID` frame in MP3s), the
track on the release, the release (`MUSICBRAINZ_ALBUMID`), its release group, the
artists and album artists, and the ISRC. Navidrome, Jellyfin, and Plex group an
album by its release ID before anything else, so an album stays one album even
when one track's name, album artist, or date is spelt a little differently.

That is also why the album ID is handled with care, since one wrong ID on one
track shows the album twice:

- **An album download** uses the release it was downloaded from, for every track
- **A single** uses the release MusicBrainz matched, but only when the track is tagged with that release's album. A track filed under a playlist name, or under an album from the source or Apple Music, gets its recording ID and no album ID
- **An album folder that already holds tracks decides for itself.** A new track takes the album ID the tracks already there carry, whoever wrote it (MusicGrabber, Picard, Lidarr, or beets). If they carry none, the new track gets none either, so it groups with them by name as before rather than becoming an album of its own
- **IDs a downloaded file arrived with are replaced**, because a Soulseek rip tagged against some other pressing would otherwise carry that pressing's album ID into your library. A blank beats a wrong ID
- **Track Upgrades keep the original file's IDs**, so the upgrade stays in its album and Navidrome keeps its play count
- **The tag editor** removes the IDs a change makes stale: a new album or album artist clears them all, and a new artist or title clears the track's own. Its Full view can also set or remove any ID by hand, and an ID typed in the same save as a new album is kept

Files already in your library are not touched by a download. To tag them, use
[Apply a release to an album folder](#apply-a-release-to-an-album-folder). With
**Full MusicBrainz Tags** (`MUSICBRAINZ_FULL_TAGS`, off by default) a download
also gets the release's label, catalogue number, barcode, country, type, status,
media, original release date, and artist sort names. The year tag stays a plain
year either way.

A track tagged with the album Tidal gives it, because MusicBrainz had none or you
picked that album yourself, takes the album artist and year from Tidal's album
too. With Full MusicBrainz Tags on it also gets Tidal's barcode, unless the track
claims a MusicBrainz release, whose own barcode is the only one that belongs there.

### Genre

A download gets a genre tag when the lookup it already made found one: MusicBrainz's
genres for the recording, or, where MusicBrainz had no album and Apple Music was asked
instead, the genre Apple Music gives that album. Nothing extra is looked up for it, so a
track whose lookup found no genre simply has none. A genre the file arrived with is
never replaced. Switch it off with **Write Genre Tag** (`WRITE_GENRE_TAG`, on by
default). Several genres go in as several values (MP3 and AIFF files, saved as
ID3v2.3, join them with `/`).

### Apply a release to an album folder

Albums from before MusicBrainz IDs arrived, or ones Lidarr or you filed by hand,
can be tagged in one go from **Manage, Retag** (not available to peon accounts):

1. **Pick the folder.** Type its path inside your music folder (for example
   `Albums/Radiohead/OK Computer`), or use **Find it in your library** and pick
   any track from the album. Only the audio files directly in that folder are
   included, and symlinks are skipped. To do one song on its own, see
   [One file at a time](#one-file-at-a-time)
2. **Pick the release.** Search by album name, or paste a MusicBrainz release or
   release-group link, then choose the album and the exact pressing from the
   dropdowns: date, country, format, label, and track count are listed so you can
   tell the 12-track CD from the 3-disc anniversary box. Pressings with as many
   audio tracks as your folder come first, or if there are none, the largest that
   fits in it, so an album with a bonus track added still finds the original. If the folder's tracks or its `.albuminfo` already name
   a release, that one is picked for you
3. **Check the preview.** Every track shows the release track it was matched to
   (by its recording ID, then its disc and track number, then a title that is
   unique on the release) and each field that would change, old against new. A
   title counts if it matches either the name the release prints or the
   recording's own: *Plastic Love* on an English-language pressing is
   プラスティック・ラブ as a recording, and *War Pigs* is the medley
   *War Pigs / Luke's Wall*, and both are found
4. **Apply.** The tags are written, the library index re-reads the files, an
   existing `.albuminfo` is pointed at the new release, and your media servers are
   asked to rescan

Each field has one setting for the whole folder, under **Which fields change,
and how**:

| Setting | What it does |
|---|---|
| **Keep** | Leaves a value the file already has, and only fills a blank |
| **Overwrite** | Replaces it with the release's value. If the release has nothing for that field, the file's value stays |
| **Clear** | Removes it |

The fields are the album, album artist, artist, year, track and disc numbers and
totals, every MusicBrainz ID and the ISRC, and the full-tag set above (label,
catalogue number, and so on), whether or not Full MusicBrainz Tags is on. The
recording and artist IDs, the ISRC, album artist, and artist default to **Keep**,
and everything else to **Overwrite**. That includes the three IDs that name the
release itself (Album ID, Release group ID, and Release track ID), so picking a
different release really does move the album to it. Set Album ID to Keep and the
preview says that the files will still count as the old release. Filenames are not
changed.

**Artist names.** A release can credit an artist differently from how your
library names them: *Variety* credits 竹内まりや, where your files may say
Mariya Takeuchi. Album artist and artist stay as the files have them unless you
set them to Overwrite (a blank one is filled either way), and **Artist names**
says what goes in when one is written:

| Choice | Writes |
|---|---|
| **As the release credits them** (the default) | The name on the release, 竹内まりや |
| **The artist's MusicBrainz name** | The artist's own name in MusicBrainz, whatever this release calls them |
| **Their English or Latin-script name** | Their English alias in MusicBrainz, else a Latin-script one, else the credited name: Mariya Takeuchi |

The artist IDs and sort names come from the same credit whichever you choose.

**Saving your choices.** **Save as default** keeps the field settings, the
artist names, and the cover choice for every retag after this one, for your
account; **Reset to default** goes back to the built-in ones. Anything can
still be changed for a single retag. To set them in your compose file instead,
put the same choices in `RETAG_DEFAULT_POLICY` as one JSON object, for example
`{"artist": "overwrite", "albumartist": "overwrite", "names": "alias", "cover": "replace"}`;
fields left out keep the built-in default. The variable wins and locks the
buttons, like other settings set from the environment. If it cannot be read,
the built-in defaults apply and the preview says why.

> **Navidrome and play counts.** Navidrome identifies albums and tracks by their
> MusicBrainz IDs, so replacing IDs a file already carries can leave its play
> counts and stars attached to the old album or track. That is why the preview
> counts the files whose IDs would be replaced or removed, and why applying them
> asks you to confirm. To leave Navidrome's records alone, set Album ID, Release
> group ID, and Release track ID to Keep, and Save as default if you always want
> that. There is no undo.

A track that cannot be matched to the release, such as a bonus track, still gets
the album's details and IDs, so the album stays in one piece, but no track number
or track IDs, and it loses the release track ID of a release it has left. Two files
that match the same release track (usually a duplicate copy) are both treated as
unmatched. The preview also warns when the folder and the release have different
track counts, and when the tracks would still carry different album IDs
afterwards, which music servers show as separate albums. Folders with an album
download still in progress are refused until it finishes.

Retag offers one file at a time, or several ticked files, in the configured
Singles subfolder and in folders whose files carry different album names or
release IDs. If you use the
API to retag a shared folder, it matches by recording ID or unique title and
skips files it cannot match. A shared folder's `.albuminfo` stays as it is.

#### One file at a time

Singles share a folder with unrelated songs, so they are retagged one file at a
time, or a few ticked together. Open the folder, then pick the song from its file
list underneath. For a
shared folder, the list is all you get. **Find it in your library** opens the
track you picked when it lives in a shared folder, directly in the music
folder, or in a folder too large to retag as one album. For a single file:

- MusicGrabber asks MusicBrainz which albums the song is on, using the recording
  ID or ISRC the file already carries, otherwise its artist and title. Studio
  albums come first, then EPs and singles, with compilations last. Pick the album,
  then the exact pressing as usual. Searching by album name or pasting a release
  link still works, and so does pasting a MusicBrainz **recording** link
  (`musicbrainz.org/recording/...`): that lists the albums that recording is on,
  and the file is treated as that recording, so the track is found by its ID
  whatever the file's tags say
- The file is matched by its recording ID, then by a title that appears once on
  the release; its own track number is ignored, since that came from wherever it
  was last tagged. If no track on the release goes by that name, the preview
  offers the whole tracklist instead and waits: pick the track it is, and the
  preview fills in. Nothing is written until you have picked one
- When the release has the song more than once, an original and a remix both
  called *Levitating* say, the preview asks which one the file is, with each
  track's number and length. It preselects the likeliest: the track matching the
  file's own disc and track number, or the one clearly nearest in length, and it
  says when the two are too close to call. Nothing is written until you have seen
  that choice, and switching it shows the preview again for the other track
- The other files in the folder and the folder's `.albuminfo` are not touched, and
  the track-count and album-ID warnings are skipped, since the folder was never
  one album. The warning about replacing MusicBrainz IDs, and its second yes, stay
- Only a download writing to that very file holds it up, so another song by the
  same artist landing in `Singles` is no reason to wait

**Several singles from one album.** Three songs from *Promise* in
`Singles/Sade` need not mean three searches. Tick them in the file list and
press **Retag selected**, then pick the release once. Each file is held to the
single-file rule: it must be on the release, matched by its recording ID or a
title that appears once. One that is not on it, or is on it twice, is left
alone with the reason shown, and the others go ahead; retag such a file on its
own to choose which track it is. A file still being
downloaded waits, and the rest do not.

#### The cover

Under **Cover** in the preview, a retag can also **Keep** the pictures the files
have (the default), **Replace** them with the release's front cover, or
**Remove** them. Replace looks on the Cover Art Archive for the exact release
first, then iTunes and Apple Music by album artist and album, and the preview shows
the current picture beside the new one with where it came from, so a wrong one
can be turned down. No cover found means the files keep theirs, and the preview
says so.

For a whole album folder, Replace also swaps its `cover.*` and `folder.*`
images for the new one, because music servers that prefer a folder image (as
Navidrome does out of the box) would otherwise go on showing the old picture.
A single, or several, only ever get the embedded picture: a shared folder's
images belong to nobody in particular. Remove takes out embedded pictures only,
and the preview names any folder images left behind. Changing the cover does not
change what Navidrome thinks the album is, so it needs no second yes.

### Lyrics

Lyrics come from LRClib (`ENABLE_LYRICS`, on by default) and are saved beside the
audio as `.lrc` files: synced lyrics where LRClib has them, plain where it does not.
Lyric search also reads lyrics already stored in audio tags, including FLAC
`LYRICS`, MP3 `USLT`, and MP4 lyrics.

## Loudness

### Loudness normalisation

Off by default. `NORMALISE_LOSSY_AUDIO=true` applies two-pass EBU R128
normalisation to downloads from lossy web sources, bringing them to -14 LUFS.
Lossless sources are never touched; their masters stay exactly as mastered. This
rewrites the audio at its original sample rate, including when ReplayGain tags
are already present. If the sample rate cannot be read, the file is left alone.

### ReplayGain

Off by default. With `ENABLE_REPLAYGAIN=true` (or the Settings toggle), each
finished download is measured and tagged with ReplayGain 2.0 values:

- **Track gain and peak** are written against the spec's -18 LUFS reference. The measurement reuses the same EBU R128 pass as loudness normalisation
- **Nothing is re-encoded.** Only tags are written, so this is safe on lossless files and undone by deleting four tags. It is the non-destructive alternative to `NORMALISE_LOSSY_AUDIO`, which does rewrite the audio
- **Album gain and peak** are added once every track of an album has landed, calculated across the whole record so quiet tracks stay quiet relative to loud ones rather than being levelled individually
- **Existing tags are preserved** unless `REPLAYGAIN_REPLACE_EXISTING=true`
- **Supported containers:** FLAC, AIFF, MP3, M4A/MP4, Ogg, Opus. WebM has nowhere to put the tags and is skipped

If both `NORMALISE_LOSSY_AUDIO` and `ENABLE_REPLAYGAIN` are on, normalisation runs
first and ReplayGain measures the result, so the tags describe the file as it
actually sits on disk.

## Library health scan

One scan looks after the library as a whole. For each account (peons excepted) it:

1. Brings the [library index](library-index.md) up to date. When nothing has changed
   that is a quick look at every file's size and date, not a read of it.
2. Re-ranks [Track upgrades](#track-upgrades) candidates, if Track Upgrades is on.
3. Moves empty (0 byte) audio files to the bin, within strict limits (below).
4. Rebuilds the [Audio Provenance Audit](#audio-provenance-audit) report from the
   index, opening nothing the index has already read.
5. Starts the [lossless check](#lossless-check) on any FLACs it has not checked yet,
   if it is on. That carries on in the background after the scan has finished.

It runs by itself once every `UPGRADE_SCAN_INTERVAL_HOURS` (default 24, also under
Settings as Library Scan Interval) for any account whose last scan is older than
that, so restarting the container does not set it off again. **Scan Library**, on
both **Watched → Upgrades** and **Watched → Audit**, runs one now for your library.
On a 21,100 track library over SMB it takes about eleven seconds; the very first scan
waits for the index's first build, which reads every file once.

### Empty files

An empty audio file is never music, just a download or copy that died before its
first byte. The scan moves them to the bin, where **Manage, Bin** can restore them,
but only when it is safe to assume that is what they are:

- **At most 10 at once, and under 1% of the library.** A mount having a bad day can
  report every file as 0 bytes. Find more than that and the scan moves none of them,
  and says so in the Audit's status line.
- **Untouched for 24 hours.** A file still being written is left to finish.
- **Still empty when checked.** Each one is looked at on disk again just before it moves.

A scan that finds the library far smaller than it was last time (half of it gone,
say) changes nothing at all and fails with a note to check the mount, leaving the
previous report in place. Our own folders inside the library, such as a Soulseek
staging folder, are not part of it, so nothing in them is ever counted or moved.
Each empty file appears in the Audit under **Empty file**, with what the scan did
about it.

## Track upgrades

Opt-in (`ENABLE_TRACK_UPGRADES`). The [library health scan](#library-health-scan)
flags files below your quality tier, follows tagged files moved inside the library,
and the original is revalidated immediately before any safe, recoverable
replacement. Only files MusicGrabber downloaded (the ones carrying its `SOURCE`
tags) in Singles and playlist folders are considered for ordinary quality
upgrades. With the [lossless check](#lossless-check) on, a FLAC it judges a
probable lossy transcode can also be considered, including tracks in Albums and
Artists. With Track Upgrades off, the scan skips candidate ranking.

Files whose size and modification time are unchanged since the last pass are
re-ranked from cached data rather than re-opened and re-hashed, so a settled library
costs one `stat` per file instead of a full read of every track. The exception is a
lossy file cached without a bitrate, which is looked at again rather than ranked as
the lowest tier forever. Proposals
distinguish the quality of the downloaded source from the configured stored output,
so a lossless source headed for Opus, MP3, or AAC is clearly labelled as a lossy
converted result.

The proposals are listed under **Watched → Upgrades**, which looks for a better copy
of each row on the page as you view it. Applying one is up to you, one at a time or
with **Upgrade All**, which takes on every row with a better copy found so far (the
confirmation says how many) and runs in the background. While it runs the button
counts through them, a line under the introduction names the track in hand and the
source it is coming from, and each row shows its result as it lands; leave the tab
and come back, and it picks the progress up again. When it finishes it lists what
happened to each track.

Every attempt that falls short leaves its reason on the row. A rejected copy (the
wrong length, a different recording, a download that never arrived) offers **Force
anyway** and is skipped by Upgrade All until a search turns up a different copy; one
that failed for another reason is simply tried again next time. A row whose file
turns out to be at your target already, once looked at afresh, leaves the list.

Album tracks qualify only when the published verdict is **Probable lossy
transcode**. MusicGrabber downloads a possible replacement separately, checks
its fingerprint against the original, and verifies it with the same analyser
before offering it. The replacement stays lossless and the album checks cannot
be overridden with **Force anyway**. Turn on **Upgrade flagged album tracks
automatically** (`AUTO_UPGRADE_ALBUM_TRACKS`, off by default) to apply qualifying
replacements as albums finish being checked.

A replaced original goes into quarantine, where it can be restored
(which quarantines the replacement instead) or deleted for good. Peons cannot use
upgrades. How the scan keeps its cost down is covered in
[Library Index and Scans](library-index.md).

## Audio Provenance Audit

A report on the complete configured music directory, Albums and historical files
included, rebuilt by every [library health scan](#library-health-scan). It
distinguishes the stored format from recorded acquisition history, explains every
classification, leaves uncertain lossless-looking files unknown, and exports
filtered CSV/JSON reports. Peons cannot use it.

Open **Watched → Audit**; press **Scan Library** for a fresh one. The report covers
every file the library index holds beneath the configured music directory, including
Singles, Playlists, Albums, and older files MusicGrabber did not download: FLAC,
Opus, M4A, MP4, WebM, MP3, Ogg, Oga, AIFF, WAV, WMA, APE, WavPack, and AAC. Symlinks and known trash, upgrade-quarantine,
and acquisition-staging directories are excluded, as are NAS-generated bins
(`@Recycle`, `#recycle`, `.Trash-1000`, `$RECYCLE.BIN`) and metadata folders
(`@eaDir`, `System Volume Information`, `lost+found`, the macOS Spotlight caches).
The same exclusion list is shared by the index, the track-upgrades scan, and the
Stats storage figure, so none of them count files you deleted weeks ago that the NAS
has quietly held on to. Album folders genuinely named *Trash* are unaffected; only
the hidden bin names above are skipped. The undotted NAS names (`@Recycle`,
`#recycle`, `$RECYCLE.BIN`, `Recycler`, `System Volume Information`, `lost+found`)
only count at the top of the music folder, where NAS firmware puts them, so ZZ Top's
*Recycler* three folders down is read like any other album. Dotted names and
`@eaDir` are skipped at any depth. A new report only becomes current when the whole
scan has completed, so a failed scan cannot replace the last complete one.

The report keeps three ideas separate:

- **Stored format** is what the file is now: its container (from the extension), codec, and observed bitrate.
- **Recorded provenance** comes from MusicGrabber's `SOURCE`, `SOURCE_QUALITY`, `SOURCE_CODEC`, and `SOURCE_BITRATE` tags, including the older human-readable tag format.
- **Effective quality** is a conservative conclusion from those two sets of evidence. A lossy input converted to FLAC remains lossy; a historical FLAC with no decisive provenance remains unknown.

Each file is placed in one of these classes:

| Classification | Meaning |
|---|---|
| Known lossy transcode | A lossless codec now stores audio whose recorded acquisition codec was lossy |
| Native lossy acquisition | Both the stored file and recorded acquisition are lossy |
| Lossy derivative of recorded lossless | A lossy file was made from an acquisition recorded as lossless |
| Recorded lossless acquisition | Both stored and acquisition codecs were recorded as lossless |
| Historical or unknown provenance | The available history is missing or too ambiguous for a firmer conclusion |
| Unreadable audio file | The extension is supported but Mutagen could not inspect the file |
| Empty file (0 bytes) | Nothing in it to judge; the evidence says whether the scan moved it to the bin, and if not, why |

"Recorded lossless" is intentionally not called "genuine lossless." Container,
bitrate, metadata, and spectral analysis cannot prove that a file has never passed
through a lossy encoder. The classifications above go on recorded history alone.
The opt-in [lossless check](#lossless-check) adds evidence from the audio itself, in
a column of its own beside them, and never promotes a file's classification. A
1,000 kbps FLAC can wear a very impressive waistcoat and still know nothing about
its childhood.

Filter by classification, container, codec, acquisition source, effective quality,
or use the two deliberately separate lossless views:

- **Stored in a lossless codec** includes unknown-history lossless-looking files.
- **Recorded lossless acquisition** includes only files whose acquisition metadata records a lossless codec.

**Lossless check** filters by the check's verdict, including FLACs it has not reached yet.

CSV and JSON exports include the scan version, filters, evidence, caveats, and a
notice of what the scan changed. The report itself never renames, retags, moves,
deletes, or replaces audio; the scan's one change is the empty files above. The
classifications feed nothing into Watched Upgrades; only the lossless check's
probable transcodes do, and only while the check is on.

## Lossless check

A FLAC is a lossless container, not a lossless recording. An MP3 converted to FLAC
is a large file of MP3-quality audio, and nothing in its tags or bitrate says so;
many libraries have a few from an enthusiastic "convert everything to FLAC" phase.
The lossless check reads the audio itself for the marks a lossy encoder leaves: the
cut-off above which an encoder throws everything away, the quantisation patterns
MP3, AAC and Opus stamp on what they touch, and the like.

It is the [FLAC Verifier](https://github.com/FraysKosher/flac-verifier) by
FraysKosher, bundled in the image as the release's static Linux program for amd64
or arm64, pinned to one version (currently v4.3.1, Engine 18.0), and run
unmodified as a separate program. It is licensed AGPL-3.0-or-later. The image
keeps the program and its licence in `/opt/flac-verifier/`. The
[pinned source archive](https://codeload.github.com/FraysKosher/flac-verifier/tar.gz/b76be0ee3c153049ca1bb53f8fbfb7b79f476400)
contains the exact version used by the image. An image built for any other
architecture goes without, and the Audit says the check is not installed.
Many thanks to its author for writing it and for sharing it.

Off by default. An admin turns it on in **Settings**, under Track Upgrades
(**Lossless Check**), or with `LOSSLESS_CHECK_ENABLED=true`. Then:

- **Your library:** each new or changed FLAC under the music folder is checked in
  the background. It takes two or three seconds of CPU a
  file, two files at a time (`LOSSLESS_CHECK_WORKERS`), so a library of 9,000 FLACs
  takes a few hours the first time; a small NAS may want `LOSSLESS_CHECK_WORKERS=1`.
  Turning it off stops a pass within about a minute, and a restart picks up where it
  left off.
- **Albums are judged as albums:** a FLAC in an album folder under your Albums
  folder (`Albums/` unless `ALBUMS_SUBDIR` says otherwise) or `Artists/` is checked
  on its own first, then weighed with the rest of its album. An Albums folder of `.`
  keeps albums loose beside Singles, where there is no telling an album folder from
  a singles artist's, so only `Artists/` gets album mode then.
  A quiet or low-treble track (a piano ballad, an interlude) can look suspicious on
  its own, but if the rest of its album shows it comes from the same genuine master,
  it is called probably lossless and **Why this classification?** says the album
  vouched for it. A track that looks like a real lossy fake stays flagged whatever
  its album says, and it works the other way too: a borderline track on an album
  that is otherwise lossy is called a probable transcode, so Track Upgrades can
  look for a better copy. Each folder is one album, so the discs of a multi-disc set
  (`CD 01`, `CD 02`) are judged apart, and a track alone in its folder keeps its own
  verdict. Singles and playlist folders are mixed bags where the neighbours vouch
  for nothing, so their tracks are judged alone, as before. A new track joining an
  album is the only one read; the album is then weighed again from what is already
  known, which takes a moment. When an album download's last track lands, the check
  starts on it straight away rather than at the next hourly look. The first update
  with album mode checks every album FLAC once more in the background, about as long
  as a first pass over those folders.
- **After an update that brings a newer checker:** every FLAC is checked once more,
  in the background, so the new version's improvements reach the files you already
  have. Until a file's turn comes, the Audit and Track Upgrades keep using its old
  verdict. Files with a previous verdict still count as checked in the Audit
  whilst the pass runs. The re-check takes about as long as the first pass. When a
  newer version only changes its mind about some files, only those are checked
  again, which is much quicker: v4.3.1 is more careful with hi-res files, so only what
  v4.1.3 to v4.2.2 flagged or could not check is.
- **Watched → Audit** says how far it has got and what it found, shows each FLAC's
  verdict, and filters by it. A verdict sits beside the file's classification and
  never changes it; **Why this classification?** shows the check's reasons.
- **Track Upgrades:** a FLAC judged a probable transcode can become an upgrade
  candidate. Album candidates require extra verification before an upgrade is
  offered (see [Track upgrades](#track-upgrades)).
- **Downloads:** a lossless download is checked as it lands, before conversion. Its
  `SOURCE_QUALITY` tag gains the verdict (for example `FLAC 44.1kHz 16bit, checked:
  genuine lossless`), and a probable transcode has the detected codec written as
  its `SOURCE_CODEC`. Vorbis and AAC leave the same transform pattern, so a fake
  from either is named `vorbis/aac` ("Probable Vorbis/AAC transcode") rather
  than guessed. The check never rejects a download.
  For WAV, AIFF, APE, WavPack, and ALAC, the checker reads a temporary FLAC copy
  that is deleted after the check. The check skips files whose samples FLAC
  cannot represent exactly, such as floating-point WAVs, and lossy formats
  such as AAC `.m4a`. The verdict tags are written whatever format the download
  ends up in. The Audit and the background pass only check FLACs in your library.

| Verdict | Meaning |
|---|---|
| Genuine lossless | Full bandwidth and no lossy marks |
| Probably lossless | Clean, with a conservative ceiling on the score |
| Suspicious | Something odd, not enough to call it; shown, never acted on |
| Probable lossy transcode | The audio shows signs of a lossy encode, or of treble painted back on afterwards by a harmonic exciter or AI bandwidth extension. The label names MP3, AAC, or Opus when the checker can suggest a codec |
| Padded hi-res | 16-bit audio in a 24-bit file, or a high sample rate with nothing up there. Still lossless, just not hi-res; never treated as lossy |
| Could not check | Unreadable, not quite a FLAC (an ID3 tag stuck on the front, say), or nothing the checker could measure, such as audio too short to judge |

The codec name usually comes from a quantisation pattern. When that gives no
name, other findings can suggest MP3, Opus, or HE-AAC (shown as AAC). Ambiguous
findings keep the generic label and use `lossy` for `SOURCE_CODEC`. The name
does not affect the upgrade tier. A verdict already saved by the current checker
keeps its label until the file changes or a newer checker runs.

It is a strong hint, not proof. In a trial on a real library it caught every one
of 24 known transcodes (MP3 320, AAC 256 and Opus 160 turned back into FLAC) and
passed every recorded-lossless FLAC from torrents. It also flagged several tracks
bought as lossless from streaming catalogues, which may be false alarms or masters
that were themselves made from lossy files; nobody can tell from here.
