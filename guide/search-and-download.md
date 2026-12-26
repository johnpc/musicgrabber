# Search and Download

Open **Tracks**, type an artist and title, tap a result, and it downloads. That is
still the heart of MusicGrabber; the rest of this page is what happens in between.
`Artist - Title` gives matching a clearer target than a title on its own.

<img src="../assets/SearchAndResults.png" alt="Search results from every source at once, the right recording first and lossless ahead of lossy" width="560">

## Using the Tracks tab

1. **Search:** type a song and press Enter. Every enabled source is searched in parallel, and results arrive as each one answers
2. **Preview:** on desktop, hover over a result for 2 seconds to hear a preview where the source supports it. Enable **Preview Button on Desktop** under Settings, Downloads, Search if you prefer an explicit button; that disables hover-start on that browser. Phones and tablets always use the button. Starting another preview cancels the request already in flight, and pressing a loading button again cancels it. Soulseek is the only source without previews; Zarz plays Tidal's own 30-second clip rather than the whole track, and Amazon Music plays Apple Music's clip of the same recording. While a preview plays, or your mouse is on the results, the list holds still: sources that answer late wait behind a **Show more results** button, so the song you press is the song you get
3. **Minimum quality:** filter results to 192/256/320 kbps or lossless. Soulseek, Monochrome, JioSaavn, and Zarz declare a quality before download; YouTube and SoundCloud declare nothing, so they count as *undeclared* and are hidden as soon as you set a minimum. Tick "Keep undeclared" to keep them. Note that results are ordered by search relevance, not audio quality, so an undeclared YouTube result with an exact title match will otherwise outrank genuine lossless ones. The choice is remembered between searches
4. **Download:** tap or click a result. It shows "Processing..." immediately, then "Added to queue", and the job appears in the [Queue](queue.md)
5. **Send it somewhere other than Singles:** once results are showing, **+ Add to...** under the search bar picks a destination for the downloads that follow. **Playlist** takes any watched playlist or existing `.m3u` file, or a new one; see [File Organisation](file-organisation.md#playlists-and-m3us). **Album** takes an album folder already in your library: if its `.albuminfo` names a MusicBrainz release, the download gets that album's tags and track number, matched automatically or picked from the tracklist with **Pick track...**; without one it just lands in the folder, untagged by album

The single-song search collapses when you leave Tracks, keeping the other
workspaces focused on their own jobs. To start over from anywhere, click the
MusicGrabber logo or name at the top: it opens an empty Tracks tab, clears the
search box and results, stops any preview, and drops a search still in progress.

When a result names its album, duplicate skipping looks for that album in your
library. This lets the live “Fuel” from *S&M* sit alongside the studio recording
from *Reload*. A live annotation in the track title also distinguishes the
recordings. An ordinary request without an album still checks by artist and
title.

**Lyrics preference (Best effort)** in **Settings → Matching and Metadata** can
favour explicit or clean editions. Search gives credible matches a nudge based
on source ratings or clear labels such as `(Explicit)` and `[Clean Edit]`.
Add one of those labels to a query to override the setting for that search.
Unknown ratings stay in the results, and a download can still use another
edition if the preferred one is unavailable.

### Pasting a YouTube link

Found the song on YouTube but not by name? Paste the video's link (`youtube.com/watch?v=`,
`youtu.be/`, `music.youtube.com`, or a Short) into the search box. That exact video comes
back first, marked **Your link**, and it stays at the top whatever it scores. MusicGrabber
then reads the video's artist and title (YouTube Music's own tags where it has them,
otherwise the title with the "(Official Video)" taken off) and searches every source for
the song as if you had typed it. A proper release often turns up underneath, and it
usually sounds a good deal better than the video. Reading the link takes a few seconds
before anything appears.

A link carrying a playlist (`list=` in it) still goes to [Bulk Import](bulk-import.md),
as before. So does a video over 12 minutes, but only if it can be split: Tracks searches
as usual while it checks, and if a split is possible it opens Bulk Import with the
[split table](bulk-import.md#splitting-long-dj-mixes-and-compilation-uploads) ready.
If not, you keep your search results.

### Finding a song by a line of its lyrics

Remember a line but not the song? Tap the music note inside the search box (it lights
up, and the box asks for a lyric line), type the line (at least three words;
the rest can be as vague as your memory), and search. Tap it again to go back to
searching for songs. It starts off every time the page loads, so searching for a song
name never goes wrong by surprise. Two short lists come back:

- **In your library:** songs you already own whose `.lrc` file or embedded lyric
  tags contain the line, with the matching lyric line shown under each. It tries the
  words as a phrase first, then as words that sit close together, so a line you
  have half-misremembered can still land. **Play** plays the song in the
  [player](player.md) straight away, opening the player if it is not already open,
  and **+** adds it to the end of the player's queue without interrupting what is
  playing. A song you own several copies of shows once per copy, each with its album
- **Suggestions:** up to five songs (artist and title) that a YouTube search thinks
  the line comes from. **Search for this** puts `Artist - Title` in the search box,
  turns lyric mode off, and runs the normal search across every source, so source
  choice and quality ranking are exactly what they always were

How it works, and where it stops:

- The library scan reads embedded lyrics with the other audio tags. A separate
  background pass checks for changes to `.lrc` files and makes lyrics from both
  sources searchable. Existing embedded lyrics appear after the next library scan
  and lyric refresh. A library whose index has yet to finish its first scan says so
- Suggestions need YouTube enabled under Settings, Downloads, Search Sources. If
  YouTube cannot be reached, the library list still comes back with a note saying so
- A line that is badly garbled will get you no suggestion, and a famous cover can
  outrank the original, which is why the list offers several songs rather than one
- The player's own **Search** checks your library's lyrics as well, once you type
  three words or more; it does not ask YouTube

## The sources

| Badge | Source | What it supplies | On by default |
|-------|--------|------------------|---------------|
| YT | YouTube | Lossy web audio through yt-dlp | Yes |
| SC | SoundCloud | Lossy web audio; optional device file enables supported protected AAC streams | Yes |
| ZV | zvu4no | MP3; bitrate depends on the file | Yes |
| JS | JioSaavn | Usually 320 kbps AAC (saved as `.m4a`), a few only 160 | Yes |
| MONO | Monochrome, with Indiachrome backup | FLAC or 320 kbps AAC, with AAC or MP3 on backup | No |
| ZARZ | Zarz | CD-quality FLAC from Tidal and Amazon Music, through one gateway | Yes |
| SLK | Soulseek | Whatever peers share, FLAC included; needs [slskd](integrations.md#soulseek-slskd) | No |
| NZB | Prowlarr | Whole albums from Usenet; never in the track search | No |
| TOR | Torrents | Whole albums through qBittorrent; never in the track search | No |

Switch them on and off in **Settings, Downloads, Search Sources**. Prowlarr and
Torrents never take part in this search: they fetch whole albums, and Usenet is
also the last resort for a song that every other source has failed on in a bulk
import, a watched playlist or an album; see [Usenet and Torrents](usenet-and-torrents.md).

Each source is self-contained: one that breaks outright, or fails to load at all,
drops out of play and the rest carry on searching and downloading.

### SoundCloud

SoundCloud searches its public track API and checks the advertised streams before
offering a result. Ordinary unprotected uploads work without extra setup.
Preview-only results stay hidden. Protected results also stay hidden unless a
compatible device is configured, which enables supported full CTR/AAC streams.
A green health badge confirms the website and public client ID, rather
than the availability of every recording.

For protected downloads, put your own `device.wvd` into the `soundcloud` folder in
your existing data mount, then use **Settings, Connections, SoundCloud, Test
Downloads**. Another container path can be entered there. The image contains the
optional plugin and Bento4, while your device file stays private runtime data.
See [SoundCloud setup](integrations.md#soundcloud-protected-downloads) for the file
location, permissions, and limits.

The route works with supported public streams without cookies. It does not grant
Go+ or private-account access. Protected tracks have no browser preview; download
them to listen. An unavailable stream or a rejected device can use the normal
cross-source fallback, subject to the job's source restrictions.

### Monochrome

New deployments start with Monochrome off. Upgrades keep the existing choice,
including the previous default of on. Enable Monochrome under **Settings,
Downloads, Search Sources**, or set `SOURCE_MONOCHROME_ENABLED=true`.

Monochrome tries two fixed playback routes in order, without an account or API key:

1. The official [monochrome.st](https://monochrome.st/) tracks API at
   `https://apiv2.monochrome.st`, usually serving **LOSSLESS** FLAC once its
   [playback check](#monochromes-playback-check) has been passed. Some
   recordings arrive as 320 kbps AAC. The catalogue does not specify the codec,
   so the FLAC label in search is an estimate until the audio arrives.
2. [Indiachrome](https://indiachrome.pages.dev/)'s guest relay as a backup,
   trying **AAC 320 kbps**, then **MP3 320 kbps**, when guest access is available.

The backup is tried when the primary cannot find or resolve the recording, or
when its audio download fails. This happens within the Monochrome source, before
normal cross-source fallback. Each new resolution prefers the official API, so
it returns to FLAC automatically when the primary recovers. Indiachrome can refuse guest requests,
leaving no backup. The primary remains usable in that case. MusicGrabber does not support Indiachrome accounts.

MusicGrabber searches Apple Music's catalogue for recording metadata; no Apple
account is needed. The official catalogue is
searched by artist and title and must provide an exact, playable ISRC match.
Indiachrome instead matches Apple's title, artist, album, duration, and explicit
flag; it does not disclose its matched ISRC. Its audio encoding, bitrate,
and complete advertised size are checked before offering a result. Matching
metadata and length cannot prove that two same-length masters are identical.
Monochrome's own catalogue search can also work when Apple's does not
answer; the Indiachrome route and album identification still need Apple's.

Automatic ranking treats a confirmed primary catalogue match as lossless.
The backup and unverified candidates rank at the 320 kbps tier. With conversion
off, MusicGrabber saves the format it actually verifies, using `.flac` for FLAC,
`.m4a` for AAC, and `.mp3` for MP3.

Matches are cached in memory for five minutes. Health checks test a megabyte of
real audio from the primary, then the backup if necessary; the source is parked
only when neither can serve the probe recording. A short probe cannot guarantee
that the rest of a file will arrive.

After 20 seconds of transfer, MusicGrabber checks whether the current speed
will get the file home before the [download timeout](configuration.md).
It can reconnect once for a slow transfer that supports resuming. After at least
40 seconds, the primary can give way to the backup if both the current and
overall speeds imply more than twice the remaining time is needed. In the
last minute, a projected missed deadline alone is enough. A connection with no data for 30 seconds can also retry.
Resuming requires a matching strong ETag and byte range. A full response
restarts the file. Beyond three attempts, each further retry requires at
least another MiB of resumable progress, up to eight attempts per transfer.
Failed transfers leave no partial file behind.

**Test Downloads** under Settings, Connections, Monochrome reports both routes'
health and the playback check, downloads and verifies a complete recording
through the available route, then deletes its temporary file. A failed standby
is shown as a warning when the primary is working.

Hovering over a Monochrome result or pressing **Preview** plays Apple
Music's clip, up to 90 seconds, when its ISRC matches the recording. If the lookup fails or
there’s no matching clip, MusicGrabber tries the usual Monochrome stream,
which can take longer to start. Downloads still use the full recording.

#### Monochrome's playback check

Since December 2026, monochrome.st asks for Cloudflare's "Verify you are human"
before it plays anything; searching needs nothing. Passing it buys a playback
session that lasts twelve hours. MusicGrabber passes the check itself, in the
same headless browser that verifies Zarz, the first time a download, preview or
health check needs it, so that first one takes up to a minute longer. It renews
the session when a download needs it within half an hour of expiry, and gets a
new one at once if Monochrome turns the old one away.

If Cloudflare will not let MusicGrabber's browser through, the banner asks an
admin to verify, and Monochrome is parked meanwhile; other sources carry on. In
**Settings, Connections, Monochrome**, choose **Verify in Your Browser** on a
desktop browser with the bookmarks bar visible.

1. Drag **Send to MusicGrabber** to the bookmarks bar once. You can reuse it with
   this MusicGrabber address.
2. In the Monochrome tab, press **Play**, complete any human check, and leave
   the tab open. If the tab did not open, use **Open Monochrome** in Settings.
3. With the Monochrome tab active, choose the saved **Send to MusicGrabber**
   bookmark. You can also use it before pressing Play. It waits up to two minutes
   for a pass. Replace older bookmarks to get this behaviour.
4. Once MusicGrabber confirms receipt, return to Settings to check whether
   Monochrome accepted the pass. If there is no receipt within three seconds,
   the bookmark offers to copy the pass. Only paste it into your own MusicGrabber.

If the bookmark says it copied the pass, open **Paste a copied pass** in Settings,
paste it, and choose **Use It**. MusicGrabber checks the pass on a real recording
before keeping it. A pass from your laptop also works on a server behind a VPN.
It lasts twelve hours, after which MusicGrabber tries its own browser again.

Different Monochrome frontends use different playback methods, so there is no
custom URL field. The former `MONOCHROME_WEB_URL` and `MONOCHROME_TRACKS_API_URL`
environment overrides remain retired and ignored. Adding another protocol needs
an integration update, not just a forwarding address and crossed fingers.

Monochrome results without an ISRC are ignored, because the playback route
cannot identify the requested recording and pretending otherwise just wastes everyone's afternoon.

### Zarz

Zarz searches Tidal's public catalogue and requests full CD-quality FLAC through
`api.zarz.moe`, the gateway used by Mornye. It is enabled by default under
**Settings, Downloads, Search Sources**. Browser search works without a
streaming account, API key, or separate service. The gateway has two roads,
Tidal and [Amazon Music](#zarzs-amazon-road), and Zarz's one switch, chip, and
health light cover both: the light stays green while either road delivers, and
its tooltip says which one is down. Choosing Zarz for a watched playlist, a
bulk import, or as the preferred source chooses both roads.

To make the Tidal catalogue API your primary search route, register an app in
the [Tidal Developer Portal](https://developer.tidal.com/dashboard/) and set
both [Tidal environment variables](configuration.md#sources-and-search) on
MusicGrabber. If either is missing, or the API cannot complete a search,
MusicGrabber searches the signed-out Tidal web player in the bundled browser.
The browser can add a few seconds. A valid empty result or a rate limit from
the catalogue search endpoint ends the search. Both routes return tracks and
albums for deep search.

When a download needs a new session, the bundled SeleniumBase browser completes
the gateway's Cloudflare verification automatically. That first download can
take longer. The installation's session is saved privately in
`/data/zarz/tidal-session.json` beside the database, and refreshed before expiry.
A running MusicGrabber refreshes a live session in the background as expiry
nears, so a quiet night costs no verification; one that has expired anyway is
verified again on the next download. Verification failures wait at least five
minutes before another attempt; gateway rate limits honour the returned
waiting period.

Some servers never pass Cloudflare's check automatically, whatever the browser
does, usually because of the network they sit on. For those, an admin can
verify by hand under **Settings, Connections, Zarz**: **Verify in Your Browser**
opens the gateway's verification page in a new tab, you tick the box yourself,
and the page hands the result straight back and closes. Opened the link on
another device instead? Its **Copy link** button gives you a `grant=...` line
to paste into the box under the button. The link works for five minutes, and
the saved session is replaced only once the new one has been issued.

You do not have to go looking for it. When MusicGrabber's own attempt has been
turned away, admins get a banner at the top of every page saying Zarz needs
you to verify, and its **Verify now** button opens Settings at the Zarz
section. The banner goes by itself once you have verified; dismissing it hides
it until the page is reloaded.

Tidal's own track search returns only some releases of a song, so a search typed
into **Tracks** also opens up to three of the searched artist's albums (any album
your words name first, then the oldest, since that is usually the original the
track search left out) and adds the song from those. "Sade - Is It A Crime"
finds the version on *Promise* that the track search never mentions. These are
requests to Tidal's public catalogue, never the Zarz gateway; each album's
track list is kept until the container restarts, and if Tidal ever says "slow
down", the album lookups stop for ten minutes and the ordinary search carries
on. Automated searches (Bulk Import, fallbacks, upgrades, watched lists) and
clients searching as their user types never open albums.

Track, album tracklist, and preview lookups use Tidal's public catalogue tokens.

Paste a Tidal track link (`tidal.com/track/<id>`, `tidal.com/browse/track/<id>`,
or `listen.tidal.com/track/<id>`) into **Tracks** and you get exactly that track
from Zarz, and nothing else. Pasted into Bulk Import, it is handed over to
Tracks. Album and playlist links still belong to Bulk Import. Zarz must be
enabled for the link to be answered.

Results declare FLAC from the catalogue; availability and actual quality are
confirmed during download. Short previews, lossy replies, encrypted streams,
and audio whose length differs from the catalogue recording are refused. DASH
segments are assembled without re-encoding, then pass through MusicGrabber's
normal integrity, metadata, and filing steps. Converting the result uses your
usual Audio settings. Hovering a Zarz result plays Tidal's 30-second preview
clip, fetched from the public catalogue rather than the gateway, so a preview
never spends a download ticket, starts verification, or counts towards a
rate limit.

The health badge checks the gateway's reported Tidal status, a catalogue
track lookup, and the same search path used for Tracks. Download verification
still happens when a download needs it.
An unavailable recording, rejected verification, or gateway outage first tries
the same song through [Amazon Music](#zarzs-amazon-road), the gateway's other route,
then the usual fallback to another enabled source, subject to the job's
restrictions.
The gateway's verification and session protocol can change independently of
MusicGrabber. To switch Zarz off, both roads together, use its toggle or
`SOURCE_ZARZ_ENABLED=false`.

#### Zarz's Amazon road

Amazon Music is the gateway's second road, so it needs no streaming account and
no decryption device on disk: the gateway resolves the Widevine licence itself
and returns the content key, and MusicGrabber decrypts the stream with ffmpeg. It
supplies lossless FLAC, and is on whenever Zarz is.

It joins the normal **Tracks** search with Zarz. It can find a recording two
ways:

- **By artist or title.** Type a query such as `Daft Punk - Get Lucky`. Amazon's
  signed-out US web catalogue supplies the results. They wear the **ZARZ**
  badge, and history labels them **Zarz (Amazon)**.
  Availability can differ from other Amazon storefronts.
- **By link.** Paste an Amazon Music track link
  (`music.amazon.<tld>/tracks/<ASIN>`, or an album link carrying `trackAsin=`).
  The track opens in **Tracks**. An album link on its own goes to **Bulk Import**.

Amazon sometimes retires a track's ID and lists the same recording under a new
one. When a download finds its track gone, MusicGrabber looks for a listing with
the same title, artist, length, and explicit badge, and fetches that before
trying Tidal. If more than one fits, or a detail is unknown, it goes straight to
Tidal rather than guess.

Amazon's search results carry no track lengths, so MusicGrabber reads them off
each result's album page (fetched side by side, and remembered while the app
runs). An album that is slow to answer leaves its tracks without a length for that
search only. Hovering an Amazon result plays an AAC preview from Apple Music
when available. An exact artist and title match allows up to six seconds of
difference in track length. Other confident matches must agree within two seconds.
Without an Amazon length, the names must match exactly. No Apple account is needed.

When Zarz and Amazon both find the same song (same artist, same title once
feature credits are set aside, lengths within two seconds), it shows as one card
with a second button. Clicking the card downloads through the higher-scoring
road, or Tidal on a tie; the button, **+ Amazon** or **+ Tidal**, downloads
through the other road instead. Both are FLAC, so the choice is about
which route is working today rather than about quality. You rarely need to make
it: when one route fails before any audio arrives (a rate limit, an outage, a
verification that will not pass), MusicGrabber searches the other for the same
song and downloads it from there, even for a result you picked by hand. The
replacement must pass the usual artist and title check. When both lengths are
known, they must agree within five seconds or 2%, whichever is greater. The
**Lyrics preference** setting favours the requested edition when a rating is
available. A failed route is not tried again for that job. Switching **Fallback**
off in Settings stops the switch between routes.

If Tidal reports a specific release as unavailable, MusicGrabber first tries
one other Tidal release, even with cross-source fallback off. It must match the
recording code (ISRC), artist, title, version, and explicit rating, with a
duration within two seconds. An outage or rate limit skips this extra search.

The download is a single DRM-protected MP4. MusicGrabber transfers it, decrypts
it to FLAC with the gateway's key, and then holds it to the usual length,
CD-quality, and duration checks before it is filed; a lossy or wrong-length
reply, an unexpected codec, or audio from an unexpected host is refused.

The Amazon road keeps its **own** gateway session, scoped to its own provider
contract, so it verifies separately from the Tidal road even though they share the
gateway. Verification works exactly as the Tidal road's: the bundled browser completes Cloudflare's check
automatically when a download needs a session, the session is saved privately in
`/data/zarz/amazon-session.json` beside the database and refreshed before expiry,
and an admin can verify by hand under **Settings, Connections, Zarz, Amazon Music
route** on the servers that never pass the check on their own.

Its health check (the download gateway and Amazon catalogue search) feeds the
Zarz light.

### JioSaavn

India's biggest streaming service, asked directly, with no account, token or proxy.
Most tracks are 320 kbps AAC (saved as `.m4a`), a few only 160, and results say
which before you download. Superb for Bollywood, Punjabi and other Indian music, and
decent for Western music too. JioSaavn filters search by country, so MusicGrabber's
searches present an Indian address to see the full catalogue; downloads come
straight off its CDN, which does not filter. If JioSaavn stops honouring that, the
source's health check goes red.

Results show the album and year JioSaavn files each song under, and a download
keeps them in its tags when MusicBrainz does not know the song, which for Indian
music is often. The album artist is the album's own (a soundtrack's composers),
the same on every track, so Plex and Navidrome keep the album together.

The album name under a JioSaavn result is a link, and it opens JioSaavn's own tracklist
for that album, not MusicBrainz's. That is the way in for music MusicBrainz lacks, soundtracks
above all: *Aashiqui 2* is filed there under neither of its composers. Download Album
takes every track off that very album, rather than searching for each song and
hoping, and anything JioSaavn cannot give (a track with no stream) falls back to the
ordinary search like any other. These albums are not on MusicBrainz, so there is no
Dolby Atmos offer and no replace-a-track button on them.

## Ranking

Results are relevance-ranked and include source badges and score explanations,
plus a separate audio-quality tier where the provider declares one. Ranking is the
right song first and quality second: the right title by the wrong artist (a cover,
a tribute, or a namesake such as "Nirvana (UK)"), a named mix, or a medley is pushed
below the real recording however lossless it is, unless your search asks for that
version. Official uploads, artist and title agreement, and a plausible duration help
a result; fan channels, altered audio and unwanted variants count against it.

For a numbered mix, include the volume in the title. SoundCloud search leaves
out conflicting volumes, so `Two Friends - 2F Big Bootie Mix, Volume 4` can
find the re-upload without offering Volume 14. `Vol. 04`, `Volume #4`, and
`Vol. IV` all mean Volume 4. An upload with no volume label can still appear.

A search without " - " (`Radiohead Weird Fishes`) cannot be split into artist and
title, so instead each word of it a result does not account for costs that result,
up to a cap. A cover by somebody else is usually missing the artist's name, and
sinks accordingly. Between two copies of the same song, genuine lossless (Zarz,
Amazon Music) earns more than AAC or MP3 320, which earns more than 160.

For "Artist - Title" queries, MusicBrainz's expected duration is used as a scoring
signal at search time, so a 1:41 DJ edit won't outrank the 3:31 original. Sources
that answer before MusicBrainz does are rescored when it lands, and the live list
re-sorts once.

Soulseek results also show the peer's current queue depth and use it as a bounded
ranking penalty, so an idle peer wins an otherwise equal contest without a busy peer
disappearing altogether.

The quality filter uses one scale for every source: undeclared, lossy 128, 192,
256 and 320, then lossless. Undeclared means the provider did not say, not that the
result is poor; the bytes are checked after download either way.

## Live progress and source health

Results stream in as each source answers, with live status for completed, slow,
parked, or unavailable sources. One multi-source search waits at most
`SEARCH_ALL_DEADLINE` seconds (default 30) before leaving slow sources behind, and
each provider admits `SEARCH_CONCURRENCY` searches at a time (default 1).

Repeated timeouts automatically bench an unhealthy source until a background probe
clears it, and a failed download re-checks its source before benching it, so one
missing track never parks a whole provider. The **Sources** strip under the search
bar shows every enabled source with a dot for its health, refreshed every 30
seconds; hover one to see why it is benched and when it is next tried. An amber
dot means the source is rate-limiting MusicGrabber for a while (Zarz does this after
heavy use): hover it for how long, and for which of its roads still delivers. Admins also
get **Re-check**, which asks them all again there and then. For YouTube and zvu4no, a healthy dot means a small test search actually found
something, not merely that the website answered: a site can be up while its
search page has changed shape underneath MusicGrabber, and that now shows as
"site is up, but a test search found nothing". yt-dlp searches and metadata lookups
share a bounded retry policy for throttling, timeouts, gateway failures, and reduced
format manifests, while genuinely private or deleted media fails immediately.

## What happens after you tap

The source that owns the result does the downloading, through one of three
pipelines: yt-dlp for YouTube and SoundCloud, slskd for Soulseek, and a direct
download for the rest. Before any bytes move, MusicGrabber checks the library (and
Navidrome or Lidarr, if configured) for a copy you already have. After they arrive,
the file is checked, identified, optionally converted, tagged, given cover art and
lyrics, and filed, all in a private staging folder, so the library only ever sees
the finished article. Media servers are told to rescan. The details are in
[Audio Quality and Metadata](audio-quality-and-metadata.md) and
[File Organisation](file-organisation.md).

A result you pick by hand is honoured: MusicGrabber downloads from the service you
chose rather than quietly swapping it for another, though Soulseek may try another
peer for the same recording before admitting defeat. Choosing a live version, remix
or edit is allowed to disagree with MusicBrainz, but MusicGrabber remembers the
duration shown on that exact result and rejects downloaded bytes that are
substantially shorter. A valid 30-second CDN preview can no longer dress up as the
four-minute track you clicked.

If a download fails, the Queue offers retries and other candidates; see
[Manage and Stats](queue.md). Replacing one wrong track on an album has its own
route that keeps the album intact; see
[Repairing an album track](albums.md#repairing-an-album-track).

## Similar artists

Hover any result and click **Similar** to explore related artists, via Apple Music's
catalogue first (no account, no key), then the artists like *those* artists when you own
most of the first lot, and ListenBrainz Labs for the ones Apple has never heard of.
Artists already in your library are dropped, since a recommendation you own is not a
recommendation. Download the lot in one go with "Download All", optionally saved as
a playlist. For recommendations drawn from what you actually listen to, see
[Find New Artists](watched-artists.md#find-new-artists).
