# Usenet and Torrents

Whole albums from your own Usenet indexers and torrent trackers, through
[Prowlarr](https://prowlarr.com/). [SABnzbd](https://sabnzbd.org/) downloads Usenet
releases, [qBittorrent](https://www.qbittorrent.org/) downloads torrents, and
MusicGrabber checks, files and tags the tracks. Both are off by default, and both
are for albums: the album downloads from the Artists tab, album links in Bulk
Import, and followed artists' new albums. Neither ever takes part in the Tracks
search.

They are also where an album's Dolby Atmos version comes from, when you ask for one;
see [the Dolby Atmos version](albums.md#the-dolby-atmos-version).

An album is tried on Usenet first, then as a whole
[Soulseek folder](albums.md#whole-albums-from-soulseek) or Monochrome's matches to
the release, then as a torrent, and whatever is still missing after that is found
track by track; see [where an album comes from](albums.md#where-an-album-comes-from).

## Setting it up

Prowlarr does the searching, but it never downloads anything itself: it hands what
it picks to a download client. MusicGrabber then talks to that client directly, to
watch the download and pick up the files when it finishes. So Prowlarr on its own is
not enough; each route needs Prowlarr, its download client, and that client's folder
mounted into MusicGrabber.

| For | You need |
|-----|----------|
| Usenet | Prowlarr with Usenet indexers, SABnzbd, and SABnzbd's completed folder mounted read-write |
| Torrents | Prowlarr with torrent indexers, qBittorrent, and qBittorrent's download folder mounted (read-only is fine) |

Set up either or both. Only SABnzbd and qBittorrent are supported: NZBGet,
Transmission, Deluge and the rest are not, even though Prowlarr will happily send
to them.

### 1. Prowlarr

- **Indexers:** add your Usenet and/or torrent indexers under Indexers, Add Indexer. MusicGrabber searches Prowlarr's Audio category, so an indexer with no music section finds nothing.
- **Download clients:** under Settings, Download Clients, add SABnzbd (for Usenet) and/or qBittorrent (for torrents), with each one's address and key or login. **This is the one most often missed**: Prowlarr has its own list of download clients, separate from Lidarr's or Sonarr's, and MusicGrabber's grabs go through Prowlarr's. Each client has a Category; the default, `prowlarr`, is fine.
- **API key:** Settings, General, Security, API Key. MusicGrabber needs it.

### 2. SABnzbd, for Usenet

- **API key:** Config, General, Security, API Key.
- **Unpacking:** under Config, Categories, set the category Prowlarr sends to (`prowlarr` unless you changed it) to a Processing of **+Unpack** or **+Delete**. A category SABnzbd has never heard of follows the Default (`*`) row. MusicGrabber never unpacks anything itself, so a release left packed is no use to it.
- **Completed folder:** Config, Folders, Completed Download Folder. This is the folder to mount into MusicGrabber, **read-write**, because tracks are moved out of it.

### 3. qBittorrent, for torrents

- **Web UI:** switched on under Tools, Options, Web UI (it already is in most Docker images). Note its port, and its username and password, or let MusicGrabber's network in without a login under "Bypass authentication for clients in whitelisted IP subnets".
- **Download folder:** Tools, Options, Downloads, Default Save Path. Mount it into MusicGrabber; **read-only** is best, because tracks are only ever copied out so the torrents keep seeding. qBittorrent reports paths from inside its own container, and MusicGrabber works out where they are under the folder you mounted by asking qBittorrent where it saves, so the two paths need not match.

### 4. Mount the folders and fill it in

Mounting SABnzbd's completed folder at the same path SABnzbd itself uses is easiest,
because SABnzbd's paths then need no translating:

```yaml
musicgrabber:
  volumes:
    - /srv/music:/music
    - /srv/downloads/complete:/srv/downloads/complete   # SABnzbd's completed folder
    - /srv/torrents:/torrents:ro                        # qBittorrent's download folder
  environment:
    - SOURCE_PROWLARR_ENABLED=true          # Usenet
    - SOURCE_TORRENTS_ENABLED=true          # torrents
    - PROWLARR_URL=http://prowlarr:9696
    - PROWLARR_API_KEY=your-prowlarr-api-key
    - SABNZBD_URL=http://sabnzbd:8080
    - SABNZBD_API_KEY=your-sabnzbd-api-key
    - SABNZBD_DOWNLOADS_PATH=/srv/downloads/complete
    - QBITTORRENT_URL=http://qbittorrent:8080
    - QBITTORRENT_USERNAME=admin          # leave both empty if qBittorrent
    - QBITTORRENT_PASSWORD=your-password  # lets your network in without a login
    - QBITTORRENT_DOWNLOADS_PATH=/torrents
```

Leave out whichever half you do not use. All of it can be set in Settings instead:
the addresses, keys and folders under Connections, "Prowlarr, SABnzbd and
qBittorrent", and the two switches, **Prowlarr** and **Torrents**, under Downloads,
Search Sources. The addresses are as MusicGrabber's container reaches them; if a
client sits behind a VPN container, that usually means the VPN container's address
(see [Networking](networking.md)).

### 5. Press the Test buttons

- **Test Prowlarr** checks the key, and that at least one kind of indexer has a download client in Prowlarr to send its grabs to. It warns if Prowlarr could send grabs to a client MusicGrabber cannot watch, such as NZBGet or Transmission.
- **Test SABnzbd** checks the key, that the completed folder is visible and writable, and that the category Prowlarr sends to unpacks.
- **Test qBittorrent** checks the address, the login, and that the download folder is readable.

### When it does not work

- **"none of its indexers has a download client"**: add SABnzbd or qBittorrent under Settings, Download Clients in **Prowlarr**, not just in Lidarr.
- **"which MusicGrabber cannot watch"**: Prowlarr has a download client other than SABnzbd or qBittorrent switched on. Switch it off in Prowlarr, or add the supported one; a grab sent to it would never be picked up.
- **"never turned up in qBittorrent"**: Prowlarr sent the torrent somewhere else. Check that Prowlarr's torrent download client is the qBittorrent MusicGrabber is pointed at. The same goes for SABnzbd.
- **An album says it "arrived packed"**: SABnzbd's category is set not to unpack; see step 2.
- **"cannot see" or "cannot write to" the folder**: the mount is missing, points at the wrong place, or (for SABnzbd) is read-only.
- **Prowlarr finds nothing for anything**: Prowlarr rests an indexer for hours after a run of errors; check Indexers in Prowlarr. The album's line in the Queue says so when every Usenet indexer is resting.

## Prowlarr and SABnzbd

For single tracks Usenet is only ever the last resort (see
[single tracks, as a last resort](#single-tracks-as-a-last-resort)).

Setting it up is [above](#setting-it-up).

### What happens when an album is downloaded

1. Prowlarr searches for `Artist Album`. Only releases of that artist's album count: "True Faith" is not *Faith*, "Grace Around the World" is not *Grace*, and live, remixed, instrumental, EP and single, surround (5.1, DTS, SACD), one-file image and video (Blu-ray, DVD) releases are left out unless the album's own title asks for them. A compilation, or a DJ mix MusicBrainz credits to the DJ (any album where most tracks are by somebody else), is searched for by its title alone, since it is posted as `VA-Deep_And_Chilled_Euphoria_(Mixed_By_Red_Jerry)` or `Ministry of Sound - Ibiza Annual 2012`; when the name says who mixed it, that has to be the album's DJ. An album MusicBrainz names in another language (Kraftwerk's *Computer World* is filed as *Computerwelt*) is searched for under the chosen pressing's own title as well, and its releases tried as one list.
2. Each release is labelled CD, WEB or Vinyl, and they are tried in this order: CD and WEB FLAC, then 24-bit FLAC, then MP3, then vinyl rips last. The plain album comes before its special editions.
3. Prowlarr hands the release to SABnzbd, which keeps Prowlarr's grab history honest, and MusicGrabber watches the job in SABnzbd until it finishes.
4. The finished folder, subfolders and all, is checked before anything leaves it. Each file is matched to the album's tracklist by its tags (or its filename). Where two files answer to the same title, MusicBrainz's length picks the one the album means (the album cut, not the live take on disc two). Lengths never turn a file away, though, and these tracks skip the after-download MusicBrainz length check: a release is one rip of one pressing, and a pressing's lengths on MusicBrainz are sometimes guesses off the sleeve, or a DJ mix's edits. If a quarter or more of the album is missing, it is the wrong release, or the wrong edition, and counts as a failed attempt.
5. Each track becomes its own Queue job and is moved out of SABnzbd's folder into MusicGrabber's staging, then checked, tagged and filed like any other download. A track the release lacks is found track by track from your other sources.

### Releases that are passed over

A download finishing is not the same as it holding the album, so a release is passed
over, and nothing taken from it, when it turns out to be:

- **a fake**: it carries a program (`.exe`, `.scr`, `.lnk` and friends), which no music release has any business doing;
- **not really audio**: a file only counts as a track if it reads as audio with a length, so a renamed picture, an empty file or macOS's `._` shadow files never stand in for one;
- **one file per side or for the whole album, with no cue sheet**: with one (`.cue`, or `.cue.txt` as Lidarr leaves them), the image is read as the tracks the sheet lists, and each track is cut out of it as FLAC when it downloads, to the sample. The image itself is only read, and stays where it is;
- **a format MusicGrabber does not import**: DSD, WMA, TAK and the like. WavPack (vinyl rips often arrive as WavPack, disguised as `.wv.wvp`), APE, WAV and AIFF are imported, as your conversion format or, with conversion off, as FLAC;
- **still packed**: rar, zip or 7z that SABnzbd did not unpack. If SABnzbd's history shows it never tried, because the category Prowlarr sends to is set to download without unpacking, MusicGrabber says so and stops asking Usenet for that album, since every release would arrive the same way (**Test SABnzbd** warns of this before the first grab). Set the category's Processing to +Unpack (or +Delete) in SABnzbd. MusicGrabber does not unpack anything itself; SABnzbd already does rar, zip and 7z, nested ones included.

### Failed releases, and what counts against your indexer

A release that fails (old Usenet posts are often taken down, which SABnzbd reports
within seconds) moves on to the next one, and the next one's line in the Queue says
what became of the last ("the last one was a disc image ..."). After three grabs
that come to nothing the album goes to your other sources, the Soulseek folder and
Monochrome first; with Prowlarr as the only source switched on, every release gets
its turn. Each grab counts against that indexer's daily limit, followed artists' new
albums included, so these cost nothing and are not one of the three:

- a release already sitting in SABnzbd, which is looked at again rather than grabbed;
- an indexer refusing a grab, for example because a paid membership lapsed, after which its other releases are skipped;
- **a post SABnzbd has already failed**, which is never grabbed again. Posts are told apart by their indexer page, so a repost under the same name still gets its turn, and reposts often live.

If SABnzbd holds a job for a human (a password-protected post, a duplicate, a file
on its unwanted list, a job over its size limit: it pauses these and labels them in
its queue), that release is given up at once with SABnzbd's reason, and the job is
left paused there for you. If SABnzbd's whole queue is paused, the album says so and
waits.

When Prowlarr finds nothing at all because it is resting every Usenet indexer after
errors (it backs off for hours after a run of failures), the album says that, and
roughly for how long, rather than implying the album was never posted.

A release that takes longer than `TIMEOUT_PROWLARR_DOWNLOAD` seconds (default an
hour) to finish is given up on and the next one tried; the job is left in SABnzbd.

### Nothing is ever deleted from SABnzbd

**MusicGrabber never deletes anything from SABnzbd.** Not a job, not a history
entry, not a file. Tracks it imports are moved out of SABnzbd's folder; the nfo, the
artwork, and any bonus track the album did not want stay exactly where SABnzbd put
them, for you or your own clean-up to deal with. A move on the same mount is a
rename; across mounts the copy is checked by size and SHA-256 before SABnzbd's copy
is removed, and if the check fails the original stays put.

### What you see while it works

A Usenet download can take a minute or several before any track has a Queue card,
so the album says what it is doing until then: "Usenet: downloading
George_Michael-Faith-CD-FLAC-1987, 45%", then unpacking, then matching. It shows at
the top of the Queue, in the album panel you downloaded it from, and above the
waiting tracks in Bulk Import. The Queue's summary line counts it as well ("1 album
arriving whole"), so the Queue never claims to be caught up while one is. A restart halfway through picks the same SABnzbd job
back up rather than grabbing the release again.

## Single tracks, as a last resort

In bulk imports, watched playlists and an album's missing tracks, once every other
source has failed on a track (nothing found, nothing by the right artist, or every
candidate turned down after downloading), MusicGrabber looks on Usenet for a single,
EP or CD single of that track, before giving up on it. It searches by the title as
asked and by the song it is a version of, since "Waves (Robin Schulz Radio Edit)" is
posted as the single "Waves". A release counts only if it opens with the track's
artist (a second one may follow, as in
`Calvin_Harris_and_Clementine_Douglas-Blessings`), its name says single, EP, CDS or
the like or it is no bigger than 150 MB, and it is not live, acoustic or a video; the
plain single is tried before one named for another mix. The track is taken from the
single by its title, so the radio edit you asked for never comes as the extended mix
beside it, and unlike an album's tracks it is still held to MusicBrainz's length
after it lands. Up to three grabs, like an album.

It costs one quick search when a track is missing, and a grab only when there is a
single to grab. Most use for old CD singles (their single versions and radio edits,
often in FLAC) and dance remixes released as singles; most modern singles are on
Monochrome already. Never an album for one track, never torrents, and never the
Tracks search, which stays quick. Each single is a grab against your indexer, which
matters only on one with a daily limit.

## Torrents through Prowlarr and qBittorrent

The same as Usenet, with qBittorrent doing the downloading, and two big differences:
a torrent can take hours where Usenet takes minutes, and the files stay seeding. So
torrents are asked after Usenet and the Soulseek folder search, never before them,
and tracks are **copied** out of qBittorrent's folder, never moved. Nothing in
qBittorrent is ever stopped, removed or deleted by MusicGrabber.

Setting it up is [above](#setting-it-up).

Torrents are read and checked exactly as Usenet releases are (the same names, the
same CD before MP3 before vinyl, the same look inside before anything is taken). On
top of that:

- More seeders go first among torrents of the same quality. Ones reporting no seeders at all go last rather than never, because indexers' counts are often stale. A torrent with fewer files than the album has tracks is a disc image or one file per side, which is only any use with a cue sheet, so it is tried after the torrents of the same quality that have a file per track. One without a sheet is turned down from its file names within seconds of the grab, costing one of the album's three attempts but no download.
- As soon as qBittorrent knows what a torrent holds, its file names are checked against the tracklist, so a fake, a packed release or the wrong album is turned down in seconds, not after the download.
- **When it gives up on a torrent:** nobody answers within 10 minutes; nothing arrives for 20 minutes; nobody in the swarm has a whole copy for 20 minutes, so it could never finish; or 3 hours pass, however it is going. Waiting in qBittorrent's own queue, or stopped there by you, is not held against the swarm, though the 3 hours still apply. Each give-up is one of the album's three attempts, and its reason rides on the next one's line in the Queue.
- **A torrent MusicGrabber gives up on is left running in qBittorrent.** If it finishes later, asking for the album again picks it up for nothing. A torrent already in qBittorrent never costs an attempt.
- While it works, the album's line says how it is going: "Torrents: downloading Kraftwerk - Computer World (1981) [FLAC], 45%, 3 seeds, 1.2 MB/s, about 12 min left (attempt 1 of 3)".
- Mind qBittorrent's own housekeeping: a share limit set to remove torrents and their files takes them away on its own schedule, which can be before a late finisher is picked up. MusicGrabber copies as soon as a torrent finishes, so what it imports is never affected.
