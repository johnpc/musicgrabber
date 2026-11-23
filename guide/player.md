# Player

MusicGrabber can play what it grabbed. **Native**, the spacious MusicGrabber
player with a graphic equaliser, a queue, and audio-driven visuals, is the default;
**Winamp**, powered by [Webamp](https://github.com/captbaritone/webamp), is a toggle away.
Both browse the same library and play the same original files.

It is a player, not a streaming server: it lives in the browser, knows only your
library, and offers nothing to other apps. For listening on a phone app, a car, or a
smart speaker, Navidrome, Jellyfin and friends are still the people to see.

## Opening it

The **headphones** button in the header (on a phone, **Player** in the menu at the
top right) opens Native. To have it open Winamp instead, turn on **Classic Winamp
Player** in **Settings, System, Player** and press **Save Settings**; turn it off
to go back. The choice belongs to your account
(or the shared settings in single-user mode); `PLAYER_TYPE` can lock it for everyone.

- **On a computer** it opens in a window of its own, so the music carries on
  whatever you do in the main app. Press the button again and the window you
  already have comes to the front; it is not reloaded, so nothing stops.
- **On a phone** it opens in a new tab, with the library underneath. Native
  rearranges its controls to fit. Winamp scales its classic windows. In Safari
  on iPhone, drag the playlist by its title bar. Hide the library with the list
  button to give the window more room to move.

Winamp is also at `/player`, and Native at `/player2` (after your `ROOT_PATH`, if
you set one). You can bookmark either, regardless of the selected default.
Both use your MusicGrabber sign-in, so sign in to the main app first.
Saving a different player does not interrupt music. The next headphones click
switches the player window to your choice, stopping the old player and its queue.

If nothing appears, your browser has probably blocked the pop-up: allow pop-ups for
MusicGrabber and press the button again.

A **Play** button also sits on each watched playlist that writes an M3U (on the
[Watched](watched-playlists.md) tab) and on every row under **Watched, M3U Files**.
It opens the player on that playlist; if the player is already open, the playlist
is handed over without reloading the window. An admin viewing another account's
playlist gets no button, because the player only reaches your own library.

## Finding something to play

The library panel beside either player (underneath it on a phone) has three views,
and Native adds a fourth.

- **Browse** has two ways in, chosen at the top. **Folders** walks your music
  folder as it is filed: Albums, Singles, your playlist folders, and so on. Tap a
  track to play its folder from that track; **+** adds just that one to the end of
  the playlist. **Artists** lists everyone your tags name; an artist opens into
  their albums, in track order, with tracks that have no album listed after them.
  Above the list, **Filter artists** keeps only the names containing every word
  you type, and **Hide one-track artists** drops anyone with a single track. The
  toggle is off by default, and the player remembers your choice on each device.
  Both players consider up to 500 tracks from a folder and its subfolders, or
  from an artist, for **Play all** and **Add all**. The player tells you when the
  selection was cut short.
- **Search** finds tracks whose artist, title, album or path contain every word you
  type. **Play all** and **Add all** take the results. The last row, **Find "..."
  to download**, is for when the library does not have it: it sends your words to
  the Tracks search in the main app, in a MusicGrabber tab you already have open
  or a new one, where you pick a result to download as usual. Whatever you
  download from that search is added to the end of the player's queue when it
  arrives, if there is room, without interrupting what is playing. The player
  tells you if the download failed or the queue is full. Searching for something
  else in the main app yourself ends that, so only the results the player asked
  for are sent back.
- **Playlists** lists your M3U files, the same ones the
  [M3U editor](watched-playlists.md) knows. Tap one to play it, or **+** to add it.
  Entries that are not in your library (missing files, or paths from another
  machine) are left out, and the player says how many. Peons can browse and play
  playlists too, but cannot save or change them.
- **Played** (Native only) is your listening history: **Recent**, newest first, and
  **Most played**. Tap a track to play from there. See
  [Play history](#play-history) below.

A folder that holds one album (every file names the same album and has a track
number) is listed and played in disc and track order, whatever the filenames say.
Any other folder keeps filename order. Track numbers arrive with the first
[library index](library-index.md) scan after upgrading, so an album may sit in
filename order until that scan has passed.

In Winamp, Webamp's own menus know about MusicGrabber too: right-click the main window and
**Play, MusicGrabber library...** opens the Folders view, and the playlist window's
**Load list** opens Playlists.

In Winamp, the list button at the top right hides the library, for when you just
want the player. The wand beside it shows or hides **Milkdrop**; right-click Milkdrop's window
and choose **Fullscreen** to fill the screen, or **Desktop Mode** to turn it into
the wallpaper behind the other windows. Right-click the wallpaper and choose
Desktop Mode again to put it back in its window. Milkdrop only moves while
something is playing.

## Native player

Native uses the app's fonts, colours, and light or dark theme, with panels that
resize for a large monitor. No magnified bitmap buttons from the last millennium.

- **Playback**: previous, play/pause, next, a seek bar, volume, and mute. Space
  toggles playback when focus is outside a control or text field. Your browser's
  media keys and lock-screen controls are supported where available.
- **Gapless** is automatic for buffered tracks. Native decodes the current file
  and prepares the next one, then schedules the join on the audio clock. It
  does not crossfade or trim intentional silence. The first track may take a
  little longer to start because it is downloaded and decoded before playing.
- **Queue**: tracks play in order. Move them up or down, remove one, or clear the
  lot. Removing the playing track selects the following track, or the preceding
  one at the end; a paused player stays paused. Adding tracks queues them without
  interrupting playback. The queue, the playing track, and your place in it are
  remembered per account in this browser: after a reload the player comes back
  paused where it was, and Play carries on. **Save** opens a dialog showing how
  many tracks will go into a new M3U in your playlists folder. Type a name and
  press Enter or **Save**. If the name is taken, the dialog keeps what you typed
  so you can change it and try again. The saved tracks are the ones in the queue
  when you opened the dialog. Saving is available to standard users and admins.
  **Clear** empties the queue.
  The queue holds 500 tracks at most. **Play** keeps the first 500 of what you
  picked. If you start beyond the first 500, it keeps up to 500 from that track
  onwards. **Add** fills the available space and tells you how many tracks fit
  or when the queue is full. The next time you open the player, any oversized
  queue saved in this browser is trimmed and keeps your track and playback position.
  The **Add to playlist** button beside Shuffle and Repeat puts the playing track
  on the end of a playlist you already have: pick one from the list and press
  **OK**. A track already in that playlist is not added twice. Watched playlists
  are listed but cannot be picked, because every refresh rewrites them. Not
  available to peons.
  In a window at least 1280 px wide (960 px with the library hidden), the queue
  has a full-height column of its own between the player and the library. The
  button at the top right of the queue moves it underneath the player and back.
  Smaller windows always show it underneath. Beside the player, a row's move and
  remove buttons appear when you point at it or reach it with the keyboard; on a
  touch screen they always show.
- **Shuffle** visits every queued entry before repeating; Previous retraces what
  you actually heard. **Repeat** cycles through off, all, and one. The Next button
  still advances when repeat-one is selected.
- **Equaliser** opens ten frequency bands and a preamp, with Flat, Warm, Bass lift,
  Vocals, and Bright presets. It starts bypassed, so there is no tone adjustment
  until you enable it or move a slider. Automatic headroom accounts for overlapping
  boosts to reduce clipping; this can make a boosted preset quieter overall.
- **Visuals** switches the visualiser on or off. Choose **Spectrum**, with peak
  hold, **Oscilloscope**, or **Milkdrop** above the display. All respond to the
  actual audio. Milkdrop loads only when selected, changes presets about every
  25 seconds, and has a next-preset button. The expand button opens fullscreen
  where the browser supports it; Escape leaves it.
  Fullscreen keeps previous, play/pause, and next controls above the display.
- **Library**, **Queue**, and **Equaliser** let you show only the panes you need.

Volume, equaliser values and bypass, visualiser style and visibility, and where
the queue sits are remembered per account in this browser. With reduced motion enabled, visuals start
off until you choose otherwise. Rendering stops while paused, hidden, or switched
off; visualisers run at up to 30 fps with a bounded canvas resolution to avoid
asking an UltraHD monitor to double as a space heater. Milkdrop needs WebGL 2;
if it cannot start, the player falls back to Spectrum and keeps playing.
If a playlist opens in a fresh window and the browser blocks automatic playback,
the display asks you to press Play. One tap starts the queued music.

On a phone or tablet, Native sends its sound out through a hidden audio element,
because that keeps the music going when the screen locks. On a few phones that
route is exactly what stutters, cutting out for a second every few seconds. If
yours does, turn off **Lock screen** in the header (the padlock): the sound goes
straight to the speakers from that moment, and the choice is remembered on that
device only. The catch is that the music may then stop when the screen locks.
The button appears only on touch screens. For diagnosis, `?sink=direct` and
`?sink=element` in the player's address (`/player2?sink=element`) override the
button either way, and `element` forces the phone route on a computer.

### Play history

Native keeps a record of what you have listened to, per account, on your own
server. Nothing leaves it unless you connect ListenBrainz or Last.fm in Settings,
Connections, and then only plays from that moment on; see
[Scrobbling](integrations.md#scrobbling-listenbrainz-and-lastfm).

A track counts as played once it has been playing for half its length or four
minutes, whichever comes first, and only if it is longer than 30 seconds. The
time is counted while the track plays, so seeking to the end does not count, and
a track skipped early leaves no trace. Repeating a track counts each listen.

The **Played** view shows it. Counts go by artist and title, so renaming a file,
or upgrading it to a better copy, keeps its count. A track whose file is no
longer where it was stays in the list, greyed, without a play button. **Clear**
(press twice) forgets your whole history; it cannot be undone, and it does not
unsend anything already scrobbled. Removing an
account removes its history. Winamp does not record plays.

Your history is also what Find New Artists listens to: once the last 30 days hold at
least 20 plays, they decide whose lookalikes you are shown and what goes on your
weekly [Made for you](watched-artists.md#made-for-you) list. Clearing the history
takes that signal away again.

### Gapless limits

**GAPLESS READY** means the following track has been decoded and scheduled.
Seeking, pausing, editing the queue, changing shuffle, or changing repeat rebuilds
that schedule. The EQ and visualiser stay on the same audio path across the join.

Only the current and following track are retained. Each decoded track is limited
to 256 MiB (about 11½ minutes of stereo audio at a 48 kHz output rate), and each
download to 128 MiB. The player estimates decoded size from the indexed duration
before fetching and checks the actual buffer afterwards. Unknown durations,
oversized recordings, and formats a browser can stream but cannot decode into a
buffer use the existing streaming path. **STREAMING / NO GAPLESS** and a message
make that fallback explicit. This avoids loading an hour-long mix into browser RAM.
Temporary download and decoder allocations use additional memory.

The next file must arrive and decode before the boundary. If it does not, the
player buffers and retries at the boundary rather than skipping the track or
overlapping its audio. Lossy files also need correct encoder-delay and padding
metadata, and a browser decoder that honours it. FLAC and other lossless formats
avoid that padding issue. Silence already recorded in a file stays in the file;
gapless does not guess which quiet bits an artist meant to keep.

## What it will play

Only files in the [library index](library-index.md). Downloads join it the moment
they land, and anything else turns up after the next index scan. Until the index has
finished its first scan the panel says it is still being built.

Your browser does the decoding, and not every browser decodes everything: ALAC
(Apple Lossless in an `.m4a`) is Safari only, and Opus on Safari depends on the
version; APE, WavPack, and WMA play nowhere. The player asks your browser whether it can play each track's format,
and when it cannot, MusicGrabber converts a copy on the way out: FLAC from a
lossless original, so nothing is lost, and MP3 from a lossy one. The first play
of such a track takes a moment longer while the copy is made. Formats your
browser can play are sent exactly as they are, and your files are never changed.
The copies are temporary: the newest 24 are kept in the container's temp folder.

### Streaming quality

Listening away from home, over a connection slower than your files? The
**signal** menu in either player's header picks how this device streams:

| Choice | Sends |
|--------|-------|
| **Original** (the default) | Your files exactly as they are, FLAC and all |
| **High** | Opus at 256 kbps |
| **Medium** | Opus at 160 kbps, which most ears cannot tell from lossless |
| **Low** | Opus at 96 kbps, for a poor mobile signal |

A 43 MB FLAC becomes about 4 MB at Medium, made in a couple of seconds the first
time it is played and reused after that. A file that is already lossy and no
bigger than the choice is sent as it is: conversion only ever goes downwards. A
browser that cannot play Opus (older Safari) gets MP3 at the same bitrate instead.

The choice belongs to the device, not your account: the desktop at home can stay
on Original while the phone on the train uses Medium. In Native it applies from
the next track, and the format line under the title shows what is actually being
sent, such as `FLAC → OPUS / 160 KBPS`. In Winamp it applies to tracks you add
afterwards, since Webamp holds an address for everything already in its playlist.
Gapless joins between reduced tracks depend on the browser honouring the Opus
or MP3 padding information, so a faint tick at a join is possible; Original is
unaffected.

## Winamp skins

Winamp wears the MusicGrabber skin: green on black, Milkdrop's window included,
with the playlist set in the app's own font. Webamp's classic skin is still there for anyone who misses 1998.
Right-click any Webamp window, open **Skins**, and pick `<Base Skin>`.
**Load Skin...** in the same menu tries on a `.wsz` from your computer. Either choice
lasts until the page reloads, which puts the MusicGrabber skin back.

## Things it does not do (yet)

- **Gapless in Winamp**: Webamp still leaves a short gap between tracks. Native
  provides scheduled gapless playback within the buffering limits above.
- **A Winamp skins folder**: there is nowhere yet to drop your own `.wsz` files so the
  player offers them every time. That is on the way.
- **Guaranteed phone background playback**: the browser and OS have the last
  word. On touch devices Native sends its sound out through a media element,
  which is what phones allow to keep playing behind a lock screen, and if the
  system stops it anyway the track waits where it was and carries on when you
  return, instead of starting again. Lock-screen playback has been confirmed
  for Native in Android Chrome, and for both Native and Winamp in iPhone
  Safari. In the iPhone test, Winamp also kept playing while switching apps,
  and lock-screen pause and resume worked.

## For the curious

Both player pages run under a slightly looser Content Security Policy than the rest
of the app: `script-src` adds `'wasm-unsafe-eval'`, because Milkdrop compiles its
visualiser presets to WebAssembly. That allows WebAssembly and nothing else, no
`eval()` of scripts, and only on `/player` and `/player2`. Webamp is served by
MusicGrabber (`static/vendor/webamp/`); Native loads standalone Butterchurn and
presets from `static/vendor/butterchurn/`. Neither fetches player code from a CDN.
Native uses Web Audio's decoded buffers and scheduled sources for gapless playback,
with the browser's audio element as its bounded-memory streaming fallback. Both
feed the same EQ, volume, and signal analysis. The only server-side conversion is
the copy made for a format your browser cannot play, and the original files are
unchanged.

The audio and cover art requests use the same short-lived playback cookie as the
Queue's play buttons, and the player renews it while it plays. The stream only
serves files the library index holds for your account, whatever path is asked for.
The endpoints are listed in the [API reference](api.md#player).
