# Player

MusicGrabber can play what it grabbed. **Native**, the spacious MusicGrabber
player with a graphic equaliser, a queue, and audio-driven visuals, is the default;
**Winamp**, powered by [Webamp](https://github.com/captbaritone/webamp), is a toggle away.
Both browse the same library and play the same original files.

It lives in the browser, and on Android there is also **MG Player**, an app that plays
the same library. It is not a general streaming server, though: it does not speak
Subsonic, so other music apps cannot connect to it. For those, Navidrome, Jellyfin and
friends are still the people to see.

<img src="../assets/NativePlayer.png" alt="The native player: a spectrum analyser over the playing track, the queue beside it, and the library on the right" width="560">

<img src="../assets/WinampPlayer.png" alt="Winamp in the MusicGrabber skin: the main window, equaliser, and playlist beside a Milkdrop visualisation, with the library on the right" width="560">

## A quick tour of Native

1. **Open it.** Press the **headphones** button at the top of MusicGrabber (on a phone, **Player** in the menu). On a computer it opens in its own window, so the music carries on whatever you do in the main app. If Winamp opens instead, turn off **Classic Winamp Player** in **Settings, System, Player**
2. **Find a song.** In the library panel, choose **Search** and type a few words: an artist, a title, or a line of the lyrics. Tap the song to play it, or **+** to put it at the end of the queue

   <img src="../assets/NativePlayerFind.png" alt="Searching the library for Everlong: each match with save, more, and add buttons, and a Find Everlong to download row at the end" width="300">

3. **Don't have it?** The last row, **Find "..." to download**, searches for it in MusicGrabber. Pick a result there, and it joins the end of your queue once it has downloaded
4. **Do more with it.** The **⋯** button beside a song has **Songs like this one**, which starts a mix from it, **Fix this track**, for a dodgy copy, and **Add to playlist**. The list button above **Up next** saves the whole queue as a playlist
5. **Make it yours.** The buttons along the top show or hide the **Equaliser**, **Visuals**, **Lyrics**, **Queue**, and **Library**, and the quality list beside them sends smaller copies when the connection is slow
6. **Take it with you.** On a phone it all stacks into one page. **Install** puts the player on your home screen, and the download button on a song, folder, or playlist saves it to play with no signal. Both need a secure address, which nearly always means `https://`; see [Installing the player](#installing-the-player-and-listening-offline)

<img src="../assets/NativePlayerPhone.png" alt="Native on a phone, three views: a song playing, searching the library, and the graphic equaliser" width="720">

## MG Player for Android

[MG Player](https://gitlab.com/g33kphr33k/musicgrabberplayer) is Native's sibling: an app
for Android 14 or later that plays the same library with the screen off, from the lock
screen, over Bluetooth, on a DLNA speaker, and with no signal. It can also search
MusicGrabber's sources and download a song you do not have.

For a speaker, Bluetooth is the easy way: pair it in Android's settings and press play.
The app's cast button is for DLNA (UPnP) speakers, TVs, and amplifiers on your network
only; Chromecast, Roku, and Alexa casting are not supported. The app's
[README](https://gitlab.com/g33kphr33k/musicgrabberplayer#readme) has a step-by-step tour.

<img src="../assets/MGPlayer.png" alt="MG Player, three screens: Now Playing with visuals and the queue, finding a song to download, and a playlist playing with no signal" width="720">

The rest of this page is the web players in detail, for when you want it.

## Opening it

On supported Android devices, **Player** offers **MG Player** the first time
you open it after a compatible APK becomes available. Choose **Download APK**
to get the Android app from GitLab, or **Open web player** to carry on in the
browser. Nothing installs automatically. The offer can appear again after
30 days, per account and browser. Clearing site data resets that timer.

The app needs Android 14 or later, and the offer needs **Check for Updates**
enabled. Over plain `http://` Chrome will not say which Android it is on, so
the offer appears anyway and tells you what the app needs. If the release check is still running or fails,
the web player opens as usual. iPhones, iPads, and desktop browsers skip the
offer, as do direct track and playlist actions.

The **headphones** button in the header (on a phone, **Player** in the menu at the
top right) opens Native. If you would rather not see it, turn off **Show the player**
in **Settings, System, Player** and press **Save Settings**: the button disappears
for your account only, along with the other ways in (**Play** on watched playlists
and M3U files, and **Play** and **+** on lyric search results). That hides buttons
and nothing more; `/player` and
`/player2` still work if you go to them, and other accounts keep theirs.
`PLAYER_ENABLED` can lock it for everyone. To have it open Winamp instead, turn on **Classic Winamp
Player** in **Settings, System, Player** and press **Save Settings**; turn it off
to go back. The choice belongs to your account
(or the shared settings in single-user mode); `PLAYER_TYPE` can lock it for everyone.

- **On a computer** it opens in a window of its own, so the music carries on
  whatever you do in the main app. Press the button again and the window you
  already have comes to the front; it is not reloaded, so nothing stops.
- **On a phone** it opens in a new tab, with the library underneath. Native
  rearranges its controls to fit. Winamp fits its controls and a compact playlist
  above the library. Swipe in the library below Browse, Search, and Playlists to
  scroll its controls and results. In Safari on iPhone, drag the playlist by its
  title bar. Hide the library with the list button to give Winamp more room.

Winamp is also at `/player`, and Native at `/player2` (after your `ROOT_PATH`, if
you set one). You can bookmark either, regardless of the selected default.
Both use your MusicGrabber sign-in. Winamp wants you signed in to the main app
first; Native asks for your username and password itself if it needs them (see
[Signing in from the player](#signing-in-from-the-player)).
Saving a different player does not interrupt music. The next headphones click
switches the player window to your choice, stopping the old player and its queue.

If nothing appears, your browser has probably blocked the pop-up: allow pop-ups for
MusicGrabber and press the button again.

A **Play** button also sits on each watched playlist that writes an M3U (on the
[Watched](watched-playlists.md) tab) and on every row under **Manage, Playlists**.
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
  type. You can paste `Artist - Song` to find a track. **Play all** and **Add all**
  take the results. Type three words or more and songs whose lyrics contain them
  appear below as **Lyrics that match**, each showing the line it matched, which
  finds the song you can sing but not name. Search checks `.lrc` files and lyrics
  in audio tags. See [lyric search](search-and-download.md#finding-a-song-by-a-line-of-its-lyrics).
  The last row, **Find "..."
  to download**, is for when the library does not have it: it sends your words to
  the Tracks search in the main app, in a MusicGrabber tab you already have open
  or a new one, where you pick a result to download as usual. Whatever you
  download from that search is added to the end of the player's queue when it
  arrives, if there is room, without interrupting what is playing. The player
  tells you if the download failed or the queue is full. Searching for something
  else in the main app yourself ends that, so only the results the player asked
  for are sent back.
- **Playlists** lists your M3U files, the same ones the
  [M3U editor](queue.md#playlists-m3u-files) knows. Tap one to play it, or **+** to add it
  to the playback queue. That includes playlists filed outside your playlist folders,
  which you can add to and bin as well unless **Edit playlists anywhere in the library**
  is off in Settings, when they only play. In Native, use the
  bin button to move an ordinary playlist file to **Manage → Bin**, where you can
  restore it. The audio stays in your library. Watched playlists are managed from
  **Watched**.
  Entries that are not in your library (missing files, or paths from another
  machine) are left out, and the player says how many. Peons can browse and play
  playlists too, but cannot save or change them. A playlist with
  [earlier versions](watched-playlists.md#append-or-mirror) kept shows how many
  (a watched one keeps a version when a refresh drops or reorders tracks; an
  ordinary one when an edit does, from the M3U editor or an app syncing its
  offline copy, so an edit made somewhere else never loses anything for good),
  and its clock button opens them, newest first: tap one to play it, **+** to add
  it, or the copy button to save it as an ordinary playlist that no refresh will
  touch. Tracks that have since left the library are counted and left out.
- **Played** (Native only) is your listening history: **Recent**, newest first,
  **Most played**, and **By time**, which turns a night into a playlist. Tap a
  track to play from there. See
  [Play history](#play-history) below.

A folder that holds one album (every file names the same album and has a track
number) is listed and played in disc and track order, whatever the filenames say.
Any other folder keeps filename order. Track numbers arrive with the first
[library index](library-index.md) scan after upgrading, so an album may sit in
filename order until that scan has passed.

In Winamp, Webamp's own menus know about MusicGrabber too: right-click the main window and
**Play, MusicGrabber library...** opens the Folders view, and the playlist window's
**Load list** opens Playlists. **Save list**, beside it, asks for a name and saves the
playlist window's tracks as an M3U in your playlists folder, the same as saving Native's
queue. Anything dropped onto Webamp from your computer rather than played from the
library is left out, and the message says how many. Peon accounts cannot save playlists.

In Winamp, the list button at the top right hides the library, for when you just
want the player. The wand beside it shows or hides **Milkdrop**; right-click Milkdrop's window
and choose **Fullscreen** to fill the screen, or **Desktop Mode** to turn it into
the wallpaper behind the other windows. Right-click the wallpaper and choose
Desktop Mode again to put it back in its window. Milkdrop only moves while
something is playing. It cycles through two dozen hand-picked presets rather than
the hundred-odd Webamp ships with; `static/milkdrop/README.md` says how to change them.

## Native player

Native uses the app's fonts, colours, and light or dark theme, with panels that
resize for a large monitor. It uses the browser's [font choice](configuration.md#font-choice)
when it opens, even offline. An installed copy with its own browser storage uses
Elms Sans. No magnified bitmap buttons from the last millennium.

- **Playback**: previous, play/pause, next, a seek bar, volume, and mute. Space
  toggles playback when focus is outside a control or text field. Your browser's
  media keys and lock-screen controls are supported where available.
  On a phone or an iPad held upright, the controls take two rows. Tap the speaker
  to show the vertical volume slider. Drag it up or down, and use the small
  speaker beneath it to mute. Tap outside or press Escape to close the slider.
- **Gapless** is automatic for buffered tracks. Native decodes the current file
  and prepares the next one, then schedules the join on the audio clock. It
  does not crossfade or trim intentional silence. On Android, choose
  **Unlock** or **Always On** for gapless playback.
- **Queue**: tracks play in order. Move them up or down, remove one, or clear the
  lot. Removing the playing track selects the following track, or the preceding
  one at the end; a paused player stays paused. Adding tracks queues them without
  interrupting playback. The queue, the playing track, and your place in it are
  remembered per account in this browser: after a reload the player comes back
  paused where it was, and Play carries on. **Save as playlist** opens a dialog showing how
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
  on the end of an existing M3U playlist. To add a different track, open its
  **⋯** menu in the library or queue and choose **Add to playlist**. Pick the
  playlist and press **OK**. A track already in that playlist is skipped. Watched
  playlists are listed but cannot be picked, because every refresh rewrites
  them. Standard users and admins can add tracks while online.
  In a window at least 1280 px wide (960 px with the library hidden), the queue
  has a full-height column of its own between the player and the library. Drag
  the divider between the player and queue to give either more room. The divider
  also works with the left and right arrow keys, and the browser remembers the
  width. The button at the top right of the queue moves it underneath the player
  and back. Smaller windows show it underneath. On phones, **Up next** has a
  taller, independently scrollable list. Click the track title to play
  it, or open its **…** menu to move, remove, or save it. Play/Pause stays
  centred in the player as the extra controls wrap.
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
- **Lyrics**, beside **Visuals**, opens a scrollable transcript in Now Playing
  and stays open as the queue advances. Timed lyrics highlight the current line
  and scroll as the song plays. Select a timed line to seek to it. Scroll by
  hand to read ahead, then choose **Follow playback** to return to the current
  line. Plain lyrics stay still, and a track without lyrics says so.
  Native reads a matching `.lrc` file beside the audio or lyrics from audio tags
  picked up by the [library scan](library-index.md). It prefers timed lyrics,
  and uses the `.lrc` file when both sources have the same kind. A track with
  neither gets one try at [LRClib](https://lrclib.net) when **Lyrics** is on in
  Settings, and anything found is saved as its `.lrc` file, so the next play
  reads it locally. An existing `.lrc` is never replaced, even an empty one, and
  a track LRClib knows nothing about is left alone for six hours. The view loads
  lyrics while it is open and connected to your MusicGrabber server. Lyrics are
  available for saved tracks while the player is connected.
- **Library**, **Queue**, and **Equaliser** let you show only the panes you need.

Volume, equaliser values and bypass, visualiser style and visibility, and where
the queue sits are remembered per account in this browser. A song title too long
for the display stays still for a few seconds, glides left to its last letter,
rests a moment, and flicks back to the start. With reduced motion enabled, the
title stays still with its usual "..." and visuals start off until you choose otherwise. Rendering stops while paused, hidden, or switched
off; visualisers run at up to 30 fps with a bounded canvas resolution to avoid
asking an UltraHD monitor to double as a space heater. Milkdrop needs WebGL 2;
if it cannot start, the player falls back to Spectrum and keeps playing.
If a playlist opens in a fresh window and the browser blocks automatic playback,
the display asks you to press Play. One tap starts the queued music.

### Screen modes

On a phone or tablet, tap the padlock in the header to cycle through the
following modes. The icon shows the current mode. Native remembers your choice
on this device and keeps your old padlock setting after an update.

- **Lock** (closed padlock, the default) is for listening with the screen off.
  On Android, Native plays each song through the same audio element so Chrome
  can show the current title, artist, and controls on the lock screen and over
  Bluetooth. **STREAMING** is normal even for saved songs, which still work
  offline. There can be a short gap between songs.
- **Unlock** (open padlock) lets the screen time out as usual and supports
  gapless joins. Try this if Lock makes the sound stutter.
- **Always On** (sun) uses the same gapless playback as Unlock and asks the
  device to keep the screen awake while music plays and the player is visible.
  Handy for lyrics and visuals. Pausing, finishing the queue, or switching apps
  releases the screen. Native asks again when you resume or return to the
  playing window. Opening lyrics alone leaves your screen setting alone.

**Always On** needs a browser with screen wake lock support and a secure
connection (normally HTTPS). Otherwise the button skips it. Keeping the screen
lit uses more battery. If the device refuses or withdraws the request, a warning
icon appears and playback continues. Manually locking the phone still works.
In **Unlock** and **Always On**, music may stop behind a locked screen.

If the Android media card is missing after updating, close all player windows
and tabs, reopen the player online, select **Lock**, and press Play. Android
and the browser control whether the card appears and whether playback can
continue in the background.

For diagnosis, `/player2?sink=direct` forces direct output and
`/player2?sink=element` forces the hidden audio element. On Android the latter
uses the previous silent companion for lock-screen controls. With that older
route, `?media-session=off` disables the companion and
`?media-session=companion` forces it on.

### Carry on from another device

The player and MG Player, the Android app, keep your place on MusicGrabber: the
track, how far in, and the queue around it, saved every 15 seconds while playing
and straight away when you pause, change queue, or leave. Open one after using the
other and it offers **Carry on from MG Player on Pixel: Song at 2:13?** with
**Carry on** and **Not now**. It never starts playing by itself, and simply
opening the player does not overwrite the other device's place: only playing
something does. One place per account, so whichever player you used last wins.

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
account removes its history. Winamp records plays by the same rule, so they show up
here, count towards Made for you, and are scrobbled; it has no offline outbox, so a
play heard while MusicGrabber is unreachable is not kept.

**By time** turns an evening back into music. Pick **From** and **To** (it starts
on this evening from 18:00, or last night's if it is not 18:00 yet), and you get
what you heard in the order you heard it, each song once, at its first play, with
the time beside it. Anything up to a week works. **Play all** queues the lot, and
**Save as playlist** saves it as a playlist named after the day, or whatever you
type instead. Songs no longer in the library are counted and left out. Peons can
play a night but not save it.

Your history is also what Find New Artists listens to: once the last 30 days hold at
least 20 plays, they decide whose lookalikes you are shown and what goes on your
weekly [Made for you](watched-artists.md#made-for-you) list. Clearing the history
takes that signal away again.

### Gapless limits

On Android these joins apply in **Unlock** and **Always On**.

**GAPLESS READY** means the following track has been decoded and scheduled.
Seeking, pausing, editing the queue, changing shuffle, or changing repeat rebuilds
that schedule. The EQ and visualiser stay on the same audio path across the join.

A song you press play on starts straight away. If it is not already decoded (the
next song in the queue usually is), it streams while the following track is
prepared behind it, and **STREAMING** shows until it ends. About two seconds from
the end, the next song is booked on the audio clock to start as this one runs
out, so the join is still gapless; from then on, playback carries on from decoded
buffers. A seek or a stall in those last two seconds cancels the booking, which is
made again once the song plays on.

Only the current and following track are retained. Each decoded track is limited
to 256 MiB (about 11½ minutes of stereo audio at a 48 kHz output rate), and each
download to 128 MiB. The player estimates decoded size from the indexed duration
before fetching and checks the actual buffer afterwards. Unknown durations,
oversized recordings, and formats a browser can stream but cannot decode into a
buffer stream from start to finish, and a message says the join into them is not
gapless. This avoids loading an hour-long mix into browser RAM.
Temporary download and decoder allocations use additional memory.

The next file must arrive and decode before the boundary. If it does not, the
player buffers and retries at the boundary rather than skipping the track or
overlapping its audio. Lossy files also need correct encoder-delay and padding
metadata, and a browser decoder that honours it. FLAC and other lossless formats
avoid that padding issue. Silence already recorded in a file stays in the file;
gapless does not guess which quiet bits an artist meant to keep.

## Fix this track

Open the **…** menu beside the controls for the playing track and choose **Fix
this track**. Search your enabled sources and pick a candidate to prepare in a
temporary folder. Play the clips, and switch between **A · Original** and
**B · Candidate** without changing position. Both clips play at matched volume.
You can load another section by entering a time in seconds. The same time can
land at a different musical moment in versions with different intros.

Native lists the managed playlists that use the original file. **Replace and
keep undo** installs the candidate and keeps the original in **Watched →
Upgrades → Quarantine**, where you can restore it. An extension change also
updates matching playlist entries. Closing the dialog before applying leaves
the library alone. This action requires a connection and is available to
standard users and admins.

The same dialog opens from **Wrong version?** beside any song in
[Manage, Library](queue.md#wrong-version), with no need to play it first.

## Songs like this one

Open a track’s menu in Native and choose **Songs like this one**. The selected
track starts a new mix with up to 19 matches after it. If it is already playing, it carries on
from its current position. The mix starts with music in your library and turns
shuffle off so the tracks play in the recommended order. Pick the same action on
another track to start from there. The queue names the track the mix started
from, and the full reason appears beneath each pick when available.

MusicGrabber saves a dated M3U in your configured playlist folder. When it can
find new music, it sends up to eight picks to Bulk Import and adds playable
arrivals to the end. If fewer arrive, it fills the remaining space with owned
matches when available. The saved M3U can continue to fill after you close the
player or start another mix. Peon accounts get an owned-only mix in the queue.
Switch off **Settings, Player, Find new music for Songs like this**
(`MIX_FIND_NEW_MUSIC`, per user) and every mix is owned-only: up to 20 songs
from your library, ready at once, with nothing downloaded. Switching it off
mid-mix keeps what has arrived and fetches no more.
The action is available while Native can reach MusicGrabber.

Native uses your local play history to favour less recently played songs when
matches are close. Accounts connected to public ListenBrainz can also get picks
from its catalogue of related artists. Those picks use the same local ranking.

### How it picks the tracks

MusicGrabber compares every track in your library with the one you chose. Once
[sound analysis](library-index.md#sound-analysis) has listened to them, it goes
by how they actually sound: the overall sound, the mood (dark, dreamy,
melancholic, and so on), how calm or intense, how sad or happy, the energy, and
the tempo. Shared genres count too, and a rare one you have little of counts
for more than a common one. A track sound analysis has not reached yet is
matched on its genre tag instead, so the action works from day one and gets
better as the analysis gets further.

- The first few tracks are the closest matches, to set the sound. After that,
  each track is chosen to follow on smoothly from the one before, so the mix
  drifts rather than lurches.
- Nothing that sounds clearly different gets in just to make up the numbers. A
  short mix is a sign your library has few close matches for that track.
- At most two tracks by any one artist (yours included), never two in a row,
  and never the same song twice. One cover of your chosen song is allowed, and
  says so.
- No live versions, remixes, or instrumentals unless you started from one, and
  nothing under a minute and a half.
- Anything you told Made for you was **Not for me** stays out.
- Your own plays in Native only settle a close call: of two equally good
  matches, the one you have not heard lately goes first. They never push a
  better match out.
- New tracks come from Apple Music's public catalogue, with no account needed:
  top songs by your chosen artist, by similar artists, and by the artists of your
  closest matches. MusicGrabber listens to their short previews where there is
  time, and the same rules apply.

The short reasons beside a pick ("sounds close", "melancholic, acoustic",
"about 78 BPM", "shares trip hop") appear only when MusicGrabber is sure of
them.

## What it will play

Only files in the [library index](library-index.md). Downloads join it the moment
they land, and anything else turns up after the next index scan. When the index cannot
answer, the panel says why: it is being built (with a count of files so far), the
first scan has not started (opening the player starts one for a music folder nobody
has scanned yet), the last scan failed (the MusicGrabber log says why), or the index
could not be read just then. Either way it asks again by itself, every 10 seconds
(every minute after a failure), so the library turns up without a reload, and
**Try again** asks straight away.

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

## Installing the player and listening offline

Native can live on a phone or tablet's home screen like an app, keep music on the
device, and play it with no signal at all: on a train, on a plane, or in the
basement where the Wi-Fi gave up years ago. Winamp does none of this.

**It needs HTTPS.** Browsers only let a web app install itself, keep music, and
open with no network over an `https://` address (or `localhost` on the machine
itself). Behind a reverse proxy, Tailscale HTTPS, or a tunnel, it all works. On a
plain `http://192.168.x.x` address the player works exactly as before, the
Install button stays hidden, and the **Saved** view says why it is empty.

### Installing it

- **Android (Chrome)**: press **Install** in the player's header, or use Chrome's
  own menu, **Add to Home screen**.
- **iPad and iPhone (Safari)**: press **Install** for a reminder, which is this:
  tap **Share**, then **Add to Home Screen**. Switch on **Open as Web App** if
  offered, then tap **Add**.
- **Android (Firefox)**: open Firefox's menu and choose **Install** (some versions
  say **Add app to Home screen**). The player's **Install** button says the same.
- **A computer**: Chrome and Edge offer **Install** in the address bar. On macOS
  Sonoma or later, Safari has **Add to Dock** in the **File** menu. On Windows,
  Firefox 143 or later (150 or later from the Microsoft Store) has a **web apps**
  button in the address bar. On Linux and macOS, Firefox can keep the player in a
  pinned tab with saved music and offline play.

In a secure browser tab, the player's **Install** button opens the browser's
install prompt when available, or shows the steps for that browser.

The installed player opens on its own, full screen, from its icon. When a new
version of MusicGrabber is out, the player fetches it quietly and says so; it
takes over the next time you open the player, never in the middle of a song.

### Saving music

Every track in the library panel has a **download** button, and Browse (a folder,
an artist, or an album), Search, and each playlist have **Save all**. The
**download** button beside **Add to playlist** saves the track that is playing.
A strip under the header counts them in, with **Cancel**. Nothing downloads unless
you asked: there is no automatic caching.

To keep whatever is in the queue, press **Save to device** at the top of **Up
next**. It saves every track not already on the device, starting at the playing
one and going round to the start, so what plays next is safe first. Each unsaved
row in the queue also has **Save to device** in its **…** menu, and a track on
its way shows a spinner. If the
queue looks too big for the room left, the player says so before starting, with
a rough size, and offers to save the first few that fit, or cancel. The size is
a guess from each track's length, so lossless files at **Original** can come out
a little different; saving still stops at the limit if the guess was short.
**Save to device** and **Save as playlist** shrink to icons on a narrow screen
or when the queue is docked beside the player.

Saved tracks wear a tick, in the library and in the queue, and the **Saved** view
(beside **Played**) lists them by artist, album, and track, with **Play all**,
**Add all**, a bin button on each, and **Remove all** (press twice). It shows:

- **Offline quality**: how new saves are stored on this device. **Medium**
  (Opus at 160 kbps, about 4 MB a track) is the default; **Original** keeps your
  files exactly as they are, FLAC and all. It is separate from the streaming
  quality, so a phone can stream Original at home and still save Medium. A file
  already that small (your Opus collection, say) is stored as it is. Changing
  it affects new saves only.
- **Room for**: the most saved music this device keeps, 2 GB unless you pick
  512 MB, 1, 4, or 8 GB. Saving stops when the next track would go over, and
  says so.
- Whether the browser has agreed to keep it (below).

Saving only runs while the player is open. iPads and iPhones give web apps no
downloads in the background, so leave the player on screen until the strip has
gone.

A saved track is a copy of the file as it was. When you open **Saved** with a
signal, the player checks the library at most once a minute. It checks again
when the signal comes back while **Saved** is open. A banner shows any changes:

- **Changed in the library**: the file was retagged or re-encoded where it
  stands. **Update saved copies** saves each one again at your offline quality.
  The old copy keeps playing until the new one has fully arrived, so a failed or
  cancelled update loses nothing.
- **No longer in the library**: the file was deleted, or upgraded to a new name
  (an MP3 that became a FLAC, say). The copy still plays from the device until
  you press **Remove those** (twice). The upgraded file is an ordinary track in
  the library, ready to save like any other.

Nothing downloads until you press the button. The check reads the library index,
so a file changed a moment ago shows up once the index has noticed it. Until the
library has finished its first scan the player says nothing, rather than claim
your whole collection has left. Tracks saved before this check existed show as
changed once, and are up to date after one update.

Saved music belongs to your account on that device. Signing out keeps it, ready
for when you sign back in; **Remove all** is how to get the space back.

### With no signal

When the device has no signal or cannot reach MusicGrabber, the header shows
**OFFLINE**, and the player carries on with what is on the device:

- Saved tracks play with the equaliser and visuals. The same [gapless limits](#gapless-limits) apply.
  The format line under the title reads `SAVED`, then what was stored.
- In the queue, tracks that are not saved are greyed and left where they are.
  Next, Previous, shuffle, and the end of a song pass over them; they play
  again once the signal is back.
- Browse, Search, Playlists, and Played need the server, so they say so. Opened
  with no signal, the player starts on **Saved**.
- Saving, **Add to playlist**, saving the queue, and **Find ... to download**
  wait for a signal.
- Saving a track also keeps its cover on the device when the image is available,
  fits under the cap, and is at most 1 MB. The player shows the record icon when
  there is no saved cover.

Plays still count while offline. Each one waits on the device with the time it
was heard, and goes to MusicGrabber when the signal comes back, so **Played**,
Find New Artists, and your [scrobbles](integrations.md#scrobbling-listenbrainz-and-lastfm)
all see them at the time you listened. Last.fm turns away scrobbles more than
about two weeks old, so a long holiday offline may lose the oldest there;
ListenBrainz and your own history keep them. Up to 1,000 plays wait; beyond that
the oldest go.

### Keeping it safe

A browser may clear a website's storage when the device runs short of space,
unless it has agreed to keep it. The player asks the first time you save
something, and the **Saved** view says whether the answer was yes. Installed
apps are usually allowed. Safari also clears the storage of a site left unused
for a week, but not of an installed app, which is the best reason to install
the player on an iPad or iPhone. Clearing the browser's data for MusicGrabber
removes the saved music too.

### Signing in from the player

If the player needs a sign-in, it asks for your username and password itself,
with the **single sign-on** button underneath when your server offers one.
An app installed on an iPad or iPhone keeps its storage apart from Safari's, so
it needs this once even if Safari is signed in already; Android shares Chrome's,
so it usually finds you signed in. An account with a temporary password changes
it in the main app first.

Single sign-on from an installed iPad or iPhone app is **not yet confirmed**: the
provider's pages may open outside the app, leaving the session in Safari. If
that happens, the password form still works. The **sign-out** button at the
right of the header signs out on this device, which also signs out the main app
in the same browser.

With no signal and a sign-in already stored, the player carries on as signed in.

## Winamp skins

Winamp wears the MusicGrabber skin: green on black, Milkdrop's window included,
with the playlist set in the app's own font, unless you choose otherwise.

The palette button in the header opens **Winamp skins**. Pick the skin Winamp opens
with: **MusicGrabber**, **Base skin** (Webamp's own, for anyone who misses 1998), or one
of yours. **Add a skin** takes a classic `.wsz` from your computer (a zip with a
`main.bmp` in it, 16 MB at most) and keeps it on the server, in the data folder under
`skins/`, in a folder of your own: nobody else sees your skins, and each person picks
their own default. The bin icon beside one of yours deletes it. Your skins also appear
in Webamp's own menu (right-click any Webamp window, then **Skins**), where picking one
changes the skin for now without changing your default. **Load Skin...** in that menu
still tries on a `.wsz` without keeping it. Peon accounts can choose a skin but not
add one.

## Things it does not do (yet)

- **Gapless in Winamp**: Webamp still leaves a short gap between tracks. Native
  provides scheduled gapless playback within the buffering limits above.
- **Installing or saving music in Winamp**: that is Native's job. See
  [Installing the player](#installing-the-player-and-listening-offline).
- **Reaching the installed app from the main app**: on an iPad or iPhone, the
  main app's **Play** buttons and the player's **Find ... to download** cannot
  reach the installed player, because Safari and the installed app do not share
  storage. They open a browser tab instead.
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
`eval()` of scripts, and only on `/player` and `/player2`. The same pages add
`worker-src 'self'` and `manifest-src 'self'`, for the installable app's service
worker and manifest, which are refused by default otherwise. Webamp is served by
MusicGrabber (`static/vendor/webamp/`); Native loads standalone Butterchurn and
presets from `static/vendor/butterchurn/`, and its icons from
`static/vendor/fontawesome/`, so the installed app has them with no signal.
Neither fetches player code from a CDN.

The service worker (`/player2-sw.js`) keeps the page, its scripts, styles, and
fonts. Saved music and covers live in the browser's IndexedDB, written and read
by the page itself under the current account.
Native uses Web Audio's decoded buffers and scheduled sources for gapless playback,
with the browser's audio element as its bounded-memory streaming fallback. Both
feed the same EQ, volume, and signal analysis. The only server-side conversion is
the copy made for a format your browser cannot play, and the original files are
unchanged.

The audio and cover art requests use the same short-lived playback cookie as the
Queue's play buttons, and the player renews it while it plays. The stream only
serves files the library index holds for your account, whatever path is asked for.
The endpoints are listed in the [API reference](api.md#player).
