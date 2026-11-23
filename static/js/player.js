// Webamp player. The library browser is shared with the native player at /player2.
import { $, withRoot, storageGet, storageSet, ensurePlaybackCookie, fileStem, streamUrl, artUrl, el, toast, initLibrary, getStreamQuality, setStreamQuality } from './player-library.js';
const WEBAMP_URL = '../vendor/webamp/webamp.butterchurn-bundle.min.mjs?v=2.3.1';

// Webamp's windows are fixed pixel art: 275x116 each, resized in 25x29 steps.
const WIN_W = 275;
const WIN_H = 116;
const SEG_W = 25;
const SEG_H = 29;
// The gap round Webamp's windows on a computer: the library panel's own top
// padding (var(--space-3)), so the two line up across the page.
const STAGE_PAD = 12;
const PHONE_PLAYLIST_ROWS = 3;
const PHONE_MILKDROP_ROWS = 3;

const narrowQuery = window.matchMedia('(max-width: 720px)');

// The house skin, and the one Webamp opens in. Its own base skin stays in the
// Skins menu for anyone who misses 1998. The build stamp busts the cache when a
// new version of the skin ships.
const BUILD = document.querySelector('meta[name="musicgrabber-build"]')?.content || '';
const SKIN = {
    url: withRoot(`/static/skins/musicgrabber.wsz?v=${encodeURIComponent(BUILD)}`),
    name: 'MusicGrabber',
};

const stage = $('playerStage');
const stageNote = $('playerStageNote');
const shell = $('playerShell');

let webamp = null;
let milkdropOpen = false;

function toWebampTrack(track) {
    const title = track.title || fileStem(track.path);
    const metaData = { artist: track.artist || '', title, albumArtUrl: artUrl(track) };
    if (track.album) metaData.album = track.album;
    const item = {
        url: streamUrl(track),
        defaultName: track.artist ? `${track.artist} - ${title}` : title,
        metaData,
    };
    if (track.duration > 0) item.duration = track.duration;
    return item;
}

async function playTracks(tracks, startAt = 0) {
    if (!webamp || !tracks.length) return;
    await ensurePlaybackCookie().catch(() => {});
    reopenIfClosed();
    // The whole list goes in, so an album played from track three still has
    // tracks one and two above it, then playback jumps to the one you picked.
    webamp.setTracksToPlay(tracks.map(toWebampTrack));
    if (startAt > 0) webamp.setCurrentTrack(startAt);
}

async function addTracks(tracks, truncated = false) {
    if (!webamp || !tracks.length) return;
    await ensurePlaybackCookie().catch(() => {});
    reopenIfClosed();
    webamp.appendTracks(tracks.map(toWebampTrack));
    if (truncated) toast(`Added the first ${tracks.length} tracks to the playlist.`);
    else toast(tracks.length === 1 ? 'Added to the playlist' : `Added ${tracks.length} tracks to the playlist`);
}

function reopenIfClosed() {
    if (webamp && webamp.getPlayerMediaStatus?.() === 'CLOSED') {
        webamp.reopen();
        stageNote.hidden = true;
    }
}



const { setVisible: setLibraryVisible, showMode, loadFolder, playRequestedPlaylist } = initLibrary({ playTracks, addTracks, onVisibilityChange: fitStage });

// Webamp takes a track's address when it is queued, so a new quality reaches
// the tracks added after the change, not the ones already in its playlist.
$('playerQuality').value = getStreamQuality();
$('playerQuality').addEventListener('change', event => {
    setStreamQuality(event.target.value);
    toast(getStreamQuality() === 'original' ? 'Tracks you add from now on stream as they are.' : 'Tracks you add from now on stream as a smaller copy.');
});

$('playerVisualiserToggle').addEventListener('click', () => {
    if (!webamp) return;
    reopenIfClosed();
    webamp.store.dispatch({ type: 'TOGGLE_WINDOW', windowId: 'milkdrop' });
});

// On a phone the windows are scaled up to fill the width (zoom keeps the
// layout and the pointer maths in step, which a transform would not), and the
// stage is as tall as the windows that are open. With the library showing,
// the windows get at most this share of the height, so a short screen keeps
// some library to tap rather than a one-pixel strip of it.
const PHONE_STAGE_SHARE = 0.6;

function fitStage() {
    if (!narrowQuery.matches) {
        stage.style.zoom = '';
        stage.style.height = '';
        return;
    }
    const byWidth = document.documentElement.clientWidth / WIN_W;
    if (shell.classList.contains('library-hidden')) {
        stage.style.zoom = String(Math.max(1, Math.min(byWidth, 3)));
        stage.style.height = '';
        return;
    }
    let height = WIN_H + WIN_H + SEG_H * PHONE_PLAYLIST_ROWS;
    if (milkdropOpen) height += WIN_H + SEG_H * PHONE_MILKDROP_ROWS;
    const byHeight = (shell.clientHeight * PHONE_STAGE_SHARE) / height;
    stage.style.zoom = String(Math.max(1, Math.min(byWidth, byHeight, 3)));
    stage.style.height = `${height}px`;
}

window.addEventListener('resize', fitStage);

// Milkdrop's Desktop Mode puts the visualiser in a div of Webamp's own on
// <body>, where nothing here can reach it, so player.css pins that div to the
// stage by these properties. The stage only moves by changing size (the
// library going, the window resizing, the phone layout growing), so watching
// its size is enough.
function pinDesktopToStage() {
    const { top, left, width, height } = stage.getBoundingClientRect();
    const style = document.body.style;
    style.setProperty('--player-stage-top', `${top}px`);
    style.setProperty('--player-stage-left', `${left}px`);
    style.setProperty('--player-stage-width', `${width}px`);
    style.setProperty('--player-stage-height', `${height}px`);
}

new ResizeObserver(pinDesktopToStage).observe(stage);

function windowLayout() {
    if (narrowQuery.matches) {
        const playlistHeight = WIN_H + SEG_H * PHONE_PLAYLIST_ROWS;
        return {
            main: { position: { top: 0, left: 0 } },
            playlist: { position: { top: WIN_H, left: 0 }, size: { extraHeight: PHONE_PLAYLIST_ROWS, extraWidth: 0 } },
            milkdrop: { position: { top: WIN_H + playlistHeight, left: 0 }, size: { extraHeight: PHONE_MILKDROP_ROWS, extraWidth: 0 }, closed: true },
        };
    }
    const { playlistRows, milkdropRows, milkdropCols } = desktopFit();
    return {
        main: { position: { top: 0, left: 0 } },
        equalizer: { position: { top: WIN_H, left: 0 } },
        playlist: { position: { top: WIN_H * 2, left: 0 }, size: { extraHeight: playlistRows, extraWidth: 0 } },
        milkdrop: { position: { top: 0, left: WIN_W }, size: { extraHeight: milkdropRows, extraWidth: milkdropCols } },
    };
}

// On a computer the windows fill the stage: main, equaliser and a playlist
// stretched to the full height down the left, Milkdrop as tall as all three
// and as wide as the rest. Webamp only grows in 25x29 steps, so up to a step
// is left over, which Webamp shares out by centring; `spareX`/`spareY` say how
// much, so a pop-out can take it off its own size and line up to the pixel.
function desktopFit() {
    const height = stage.clientHeight - STAGE_PAD * 2;
    const width = stage.clientWidth - STAGE_PAD * 2;
    const playlistRows = Math.max(0, Math.floor((height - WIN_H * 3) / SEG_H));
    const columnHeight = WIN_H * 3 + SEG_H * playlistRows;
    // Two windows are exactly eight steps (232 = 8 x 29), so Milkdrop matches
    // the column to the pixel.
    const milkdropRows = (columnHeight - WIN_H) / SEG_H;
    const milkdropCols = Math.max(0, Math.floor((width - WIN_W * 2) / SEG_W));
    return {
        playlistRows, milkdropRows, milkdropCols,
        spareX: Math.max(0, width - (WIN_W * 2 + SEG_W * milkdropCols)),
        spareY: Math.max(0, height - columnHeight),
    };
}

// A pop-out we opened may resize itself, so it trims the odd pixels Webamp
// cannot fill and the bottom and right edges meet the page square as well as
// the top and left. A tab cannot, and keeps up to a step spare at the bottom
// and right. The window manager has the last word on the size (one in testing
// applied a third of it, and late), which is fine: the windows are pinned top
// left in a box of their own size, so a late or partial trim moves nothing.
async function trimPopOut() {
    if (!window.opener || narrowQuery.matches) return;
    const { spareX, spareY } = desktopFit();
    if (!spareX && !spareY) return;
    const resized = new Promise((resolve) => {
        window.addEventListener('resize', resolve, { once: true });
        setTimeout(resolve, 400);
    });
    try { window.resizeBy(-spareX, -spareY); } catch { return; }
    await resized;
}


// =============================================================================
// Start-up
// =============================================================================

async function startWebamp() {
    let Webamp;
    try {
        ({ default: Webamp } = await import(WEBAMP_URL));
    } catch (error) {
        console.error('Webamp failed to load', error);
        stageNote.textContent = 'Webamp would not load. A hard refresh usually sorts it.';
        return;
    }
    if (!Webamp.browserIsSupported()) {
        stageNote.textContent = 'This browser is missing something Webamp needs. A current Chrome, Firefox, Edge or Safari will do.';
        return;
    }

    await trimPopOut();
    const webampBox = $('playerWebamp');
    if (!narrowQuery.matches) {
        const fit = desktopFit();
        webampBox.style.width = `${STAGE_PAD * 2 + WIN_W * 2 + SEG_W * fit.milkdropCols}px`;
        webampBox.style.height = `${STAGE_PAD * 2 + WIN_H * 3 + SEG_H * fit.playlistRows}px`;
    }
    webamp = new Webamp({
        windowLayout: windowLayout(),
        initialSkin: SKIN,
        availableSkins: [SKIN],
        enableMediaSession: true,
        // Global hotkeys would fire while you type in the search box.
        enableHotkeys: false,
        zIndex: 10,
        filePickers: [{
            contextMenuName: 'MusicGrabber library...',
            filePicker: async () => {
                setLibraryVisible(true);
                showMode('browse');
                return [];
            },
            requiresNetwork: true,
        }],
        handleLoadListEvent: () => {
            setLibraryVisible(true);
            showMode('playlists');
            return null;
        },
    });

    webamp.onClose(() => {
        stageNote.replaceChildren(
            'Webamp has been closed. ',
            el('button', { type: 'button', class: 'btn btn-sm', text: 'Open it again', onclick: () => reopenIfClosed() }),
        );
        stageNote.hidden = false;
    });
    webamp.onTrackDidChange(() => { ensurePlaybackCookie().catch(() => {}); });

    webamp.store.subscribe(() => {
        const open = !!webamp.store.getState().windows?.genWindows?.milkdrop?.open;
        if (open !== milkdropOpen) {
            milkdropOpen = open;
            fitStage();
        }
    });

    try {
        await webamp.renderInto(webampBox);
        stageNote.hidden = true;
    } catch (error) {
        console.error('Webamp failed to render', error);
        stageNote.textContent = 'Webamp fell over on the way in. The browser console will say why.';
    }
}

setLibraryVisible(storageGet('mg_player_library') !== '0');
showMode('browse');
loadFolder('');
ensurePlaybackCookie().catch(() => {});
await startWebamp();
await playRequestedPlaylist();
