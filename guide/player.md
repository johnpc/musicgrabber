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
  rearranges its controls to fit; Winamp scales its classic windows.

Winamp is also at `/player`, and Native at `/player2` (after your `ROOT_PATH`, if
you set one). You can bookmark either, regardless of the selected default.
Both use your MusicGrabber sign-in, so sign in to the main app first.
Saving a different player does not interrupt music. The next headphones click
switches the player window to your choice, stopping the old player and its queue.

If nothing appears, your browser has probably blocked the pop-up: allow pop-ups for
MusicGrabber and press the button again.

## Finding something to play

The library panel beside either player (underneath it on a phone) has three views.

- **Folders** walks your music folder as it is filed: Albums, Singles, your playlist
  folders, and so on. Tap a track to play its folder from that track; **+** adds just
  that one to the end of the playlist. **Play folder** and **Add folder** take
  everything in the folder you are looking at and below it, up to 2,000 tracks.
- **Search** finds tracks whose artist, title, album or path contain every word you
  type. **Play all** and **Add all** take the results.
- **Playlists** lists your M3U files, the same ones the
  [M3U editor](watched-playlists.md) knows. Tap one to play it, or **+** to add it.
  Entries that are not in your library (missing files, or paths from another
  machine) are left out, and the player says how many. Not shown to peons, for the
  same reason the M3U editor is not.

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
  interrupting playback. The queue lives in this window and resets on reload.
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

Your browser does the decoding, so a few formats depend on which browser you use:

- **ALAC** (Apple Lossless in an `.m4a`) plays in Safari only.
- **Opus** plays in Chrome, Edge and Firefox; in Safari it depends on the version.
- FLAC, MP3 and AAC play everywhere.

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
  word, especially on an iPhone, where Web Audio may be suspended when the screen
  locks. Media controls are provided where supported; Native has not yet been
  verified on a physical phone.

## For the curious

Both player pages run under a slightly looser Content Security Policy than the rest
of the app: `script-src` adds `'wasm-unsafe-eval'`, because Milkdrop compiles its
visualiser presets to WebAssembly. That allows WebAssembly and nothing else, no
`eval()` of scripts, and only on `/player` and `/player2`. Webamp is served by
MusicGrabber (`static/vendor/webamp/`); Native loads standalone Butterchurn and
presets from `static/vendor/butterchurn/`. Neither fetches player code from a CDN.
Native uses Web Audio's decoded buffers and scheduled sources for gapless playback,
with the browser's audio element as its bounded-memory streaming fallback. Both
feed the same EQ, volume, and signal analysis. There is no server-side transcoding,
and the original files are unchanged.

The audio and cover art requests use the same short-lived playback cookie as the
Queue's play buttons, and the player renews it while it plays. The stream only
serves files the library index holds for your account, whatever path is asked for.
The endpoints are listed in the [API reference](api.md#player).
