# Player

MusicGrabber can play what it grabbed. The player is
[Webamp](https://github.com/captbaritone/webamp), a faithful remake of Winamp 2
in the browser, with its equaliser, its playlist window, and the Milkdrop
visualiser, fed from your library by MusicGrabber.

It is a player, not a streaming server: it lives in the browser, knows only your
library, and offers nothing to other apps. For listening on a phone app, a car, or a
smart speaker, Navidrome, Jellyfin and friends are still the people to see.

## Opening it

The **headphones** button in the header (on a phone, **Player** in the menu at the
top right) opens the player.

- **On a computer** it opens in a window of its own, so the music carries on
  whatever you do in the main app. Press the button again and the window you
  already have comes to the front; it is not reloaded, so nothing stops.
- **On a phone** it opens in a new tab, with the windows scaled up to the width of
  the screen and the library underneath.

The player is also at `/player` (after your `ROOT_PATH`, if you set one), and you
can bookmark it. It uses your MusicGrabber sign-in, so sign in to the main app first.

If nothing appears, your browser has probably blocked the pop-up: allow pop-ups for
MusicGrabber and press the button again.

## Finding something to play

The panel beside Webamp (underneath it on a phone) has three views.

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

Webamp's own menus know about MusicGrabber too: right-click the main window and
**Play, MusicGrabber library...** opens the Folders view, and the playlist window's
**Load list** opens Playlists.

The list button at the top right hides the library, for when you just want the
player. The wand beside it shows or hides **Milkdrop**; right-click Milkdrop's window
and choose **Fullscreen** to fill the screen, or **Desktop Mode** to turn it into
the wallpaper behind the other windows. Right-click the wallpaper and choose
Desktop Mode again to put it back in its window. Milkdrop only moves while
something is playing.

## What it will play

Only files in the [library index](library-index.md). Downloads join it the moment
they land, and anything else turns up after the next index scan. Until the index has
finished its first scan the panel says it is still being built.

Your browser does the decoding, so a few formats depend on which browser you use:

- **ALAC** (Apple Lossless in an `.m4a`) plays in Safari only.
- **Opus** plays in Chrome, Edge and Firefox; in Safari it depends on the version.
- FLAC, MP3 and AAC play everywhere.

## Skins

The player wears the MusicGrabber skin: green on black, Milkdrop's window included,
with the playlist set in the app's own font. Webamp's classic skin is still there for anyone who misses 1998.
Right-click any Webamp window, open **Skins**, and pick `<Base Skin>`.
**Load Skin...** in the same menu tries on a `.wsz` from your computer. Either choice
lasts until the page reloads, which puts the MusicGrabber skin back.

## Things it does not do (yet)

- **Gapless playback**: there is a short gap between tracks, which live albums
  notice.
- **A skins folder**: there is nowhere yet to drop your own `.wsz` files so the
  player offers them every time. That is on the way.
- **Playing on with the screen locked on an iPhone**: iOS tends to pause it.
  Android, with its lock-screen controls, is fine.

## For the curious

The player page runs under a slightly looser Content Security Policy than the rest
of the app: `script-src` adds `'wasm-unsafe-eval'`, because Milkdrop compiles its
visualiser presets to WebAssembly. That allows WebAssembly and nothing else, no
`eval()` of scripts, and only on `/player`. Webamp itself is served by MusicGrabber
(`static/vendor/webamp/`), never from a CDN.

The audio and cover art requests use the same short-lived playback cookie as the
Queue's play buttons, and the player renews it while it plays. The stream only
serves files the library index holds for your account, whatever path is asked for.
The endpoints are listed in the [API reference](api.md#player).
