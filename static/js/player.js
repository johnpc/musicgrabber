// Webamp player. The library browser is shared with the native player at /player2.
import { $, withRoot, storageGet, storageSet, ensurePlaybackCookie, fileStem, streamUrl, artUrl, el, toast, initLibrary, getStreamQuality, setStreamQuality, api, currentUser } from './player-library.js';
const WEBAMP_URL = '../vendor/webamp/webamp.butterchurn-bundle.min.mjs?v=2.3.1';

// Webamp's windows are fixed pixel art: 275x116 each, resized in 25x29 steps.
const WIN_W = 275;
const WIN_H = 116;
const SEG_W = 25;
const SEG_H = 29;
// The gap round Webamp's windows on a computer: the library panel's own top
// padding (var(--space-3)), so the two line up across the page.
const STAGE_PAD = 12;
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

// Milkdrop's presets: a hand-picked two dozen from the hundred-odd Webamp bundles,
// classics from Geiss, Flexi, Martin and friends, in place of the full sack.
// Each is a JSON file in static/milkdrop, fetched only when Milkdrop gets to it.
// To change the line-up, see static/milkdrop/README.md.
const MILKDROP_PRESETS = [
    ["Flexi - mindblob [shiny mix]", 'flexi-mindblob-shiny-mix'],
    ["Flexi + Martin - astral projection", 'flexi-martin-astral-projection'],
    ["Flexi - alien fish pond", 'flexi-alien-fish-pond'],
    ["Flexi - predator-prey-spirals", 'flexi-predator-prey-spirals'],
    ["flexi - what is the matrix", 'flexi-what-is-the-matrix'],
    ["Flexi, fishbrain, Geiss + Martin - tokamak witchery", 'flexi-fishbrain-geiss-martin-tokamak-witchery'],
    ["Geiss - Reaction Diffusion 2", 'geiss-reaction-diffusion-2'],
    ["Geiss - Cauldron - painterly 2 (saturation remix)", 'geiss-cauldron-painterly-2-saturation-remix'],
    ["_Geiss - Desert Rose 2", 'geiss-desert-rose-2'],
    ["Geiss - Spiral Artifact", 'geiss-spiral-artifact'],
    ["martin - castle in the air", 'martin-castle-in-the-air'],
    ["martin - angel flight", 'martin-angel-flight'],
    ["martin - frosty caves 2", 'martin-frosty-caves-2'],
    ["martin - stormy sea (2010 update)", 'martin-stormy-sea-2010-update'],
    ["martin - glass corridor", 'martin-glass-corridor'],
    ["martin - mandelbox explorer - high speed demo version", 'martin-mandelbox-explorer-high-speed-demo-version'],
    ["Eo.S. + Zylot - skylight (Stained Glass Majesty mix)", 'eo-s-zylot-skylight-stained-glass-majesty-mix'],
    ["cope + martin - mother-of-pearl", 'cope-martin-mother-of-pearl'],
    ["Rovastar + Loadus + Geiss - FractalDrop (Triple Mix)", 'rovastar-loadus-geiss-fractaldrop-triple-mix'],
    ["Zylot - True Visionary (Final Mix)", 'zylot-true-visionary-final-mix'],
    ["Unchained - Rewop", 'unchained-rewop'],
    ["shifter - escape (sigur ros)", 'shifter-escape-sigur-ros'],
    ["Aderrasi - Potion of Spirits", 'aderrasi-potion-of-spirits'],
    ["Phat+fiShbRaiN+Eo.S_Mandala_Chasers_remix", 'phat-fishbrain-eo-s-mandala-chasers-remix'],
];

function milkdropPresets() {
    return Promise.resolve(MILKDROP_PRESETS.map(([name, file]) => ({
        name,
        butterchurnPresetUrl: withRoot(`/static/milkdrop/${file}.json?v=${encodeURIComponent(BUILD)}`),
    })));
}

// Each person's own skins (library/winamp_skins.py): offered in Webamp's Skins
// menu beside the house skin, and the one they chose opens Winamp. Webamp fetches
// a skin itself, so a skin of theirs needs the playback cookie first.
const HOUSE_SKIN = 'musicgrabber';
const BASE_SKIN = 'base';
let skinListing = { skins: [], default: HOUSE_SKIN };

// Whatever the server says, in a shape the rest can trust.
function takeSkins(listing) {
    const skins = Array.isArray(listing?.skins) ? listing.skins : [];
    const chosen = listing?.default;
    const known = chosen === HOUSE_SKIN || chosen === BASE_SKIN || skins.some((skin) => skin.name === chosen);
    skinListing = { skins, default: known ? chosen : HOUSE_SKIN };
}

function ownSkin(name) {
    return { url: withRoot(`/api/player/skin?name=${encodeURIComponent(name)}`), name };
}

function availableSkins() {
    return [SKIN, ...skinListing.skins.map((skin) => ownSkin(skin.name))];
}

async function openingSkin() {
    try {
        takeSkins(await api('/api/player/skins'));
    } catch (error) {
        return SKIN;
    }
    if (skinListing.default === BASE_SKIN) return undefined;
    if (skinListing.default === HOUSE_SKIN) return SKIN;
    await ensurePlaybackCookie().catch(() => {});
    return ownSkin(skinListing.default);
}

function wearSkin(choice) {
    if (!webamp) return;
    if (choice === BASE_SKIN) {
        toast('Winamp opens in the base skin from now on. Right-click it and choose Skins, <Base Skin> to change now.');
        return;
    }
    const skin = choice === HOUSE_SKIN ? SKIN : ownSkin(choice);
    ensurePlaybackCookie().catch(() => {}).finally(() => webamp.setSkinFromUrl(skin.url));
}

function renderSkins() {
    const peon = currentUser()?.role === 'peon';
    const choices = [
        { value: HOUSE_SKIN, label: 'MusicGrabber', note: 'the house skin' },
        { value: BASE_SKIN, label: 'Base skin', note: 'as seen in 1998' },
        ...skinListing.skins.map((skin) => ({ value: skin.name, label: skin.name, own: true })),
    ];
    $('playerSkinsList').replaceChildren(...choices.map((choice) => el('li', {},
        el('label', {},
            el('input', {
                type: 'radio', name: 'playerSkin', value: choice.value,
                checked: skinListing.default === choice.value,
                onchange: () => chooseSkin(choice.value),
            }),
            el('span', { text: choice.label }),
            choice.note ? el('span', { class: 'player-skins-note', text: choice.note }) : null),
        choice.own ? el('button', {
            type: 'button', class: 'btn btn-sm btn-ghost', title: `Delete ${choice.label}`,
            'aria-label': `Delete ${choice.label}`, onclick: () => deleteSkin(choice.value),
        }, el('i', { class: 'fa-solid fa-trash', 'aria-hidden': 'true' })) : null,
    )));
    $('playerSkinsActions').hidden = peon;
}

function updateWebampSkins() {
    if (webamp) webamp.store.dispatch({ type: 'SET_AVAILABLE_SKINS', skins: availableSkins() });
}

async function chooseSkin(choice) {
    try {
        takeSkins(await api(`/api/player/skins/default?skin=${encodeURIComponent(choice)}`, { method: 'PUT' }));
        renderSkins();
        wearSkin(choice);
    } catch (error) {
        toast(error.message);
    }
}

async function deleteSkin(name) {
    if (!window.confirm(`Delete the skin "${name}"? It cannot be put back, short of adding it again.`)) return;
    try {
        const wasDefault = skinListing.default === name;
        takeSkins(await api(`/api/player/skins?name=${encodeURIComponent(name)}`, { method: 'DELETE' }));
        renderSkins();
        updateWebampSkins();
        if (wasDefault) wearSkin(HOUSE_SKIN);
        toast(`Deleted ${name}`);
    } catch (error) {
        toast(error.message);
    }
}

async function addSkin(file) {
    try {
        const added = await api(`/api/player/skins?name=${encodeURIComponent(file.name)}`, {
            method: 'POST', body: file, headers: { 'Content-Type': 'application/octet-stream' },
        });
        takeSkins(added);
        renderSkins();
        updateWebampSkins();
        toast(`Added ${added.name}. Pick it above to open with it.`);
    } catch (error) {
        toast(error.message);
    }
}

$('playerSkinsToggle').addEventListener('click', async () => {
    try {
        takeSkins(await api('/api/player/skins'));
    } catch (error) {
        toast(error.message);
        return;
    }
    renderSkins();
    $('playerSkinsDialog').showModal();
});
$('playerSkinsClose').addEventListener('click', () => $('playerSkinsDialog').close());
// A click outside the dialog's box (on the backdrop) closes it.
$('playerSkinsDialog').addEventListener('click', (event) => {
    const box = event.currentTarget.getBoundingClientRect();
    const outside = event.clientX < box.left || event.clientX > box.right
        || event.clientY < box.top || event.clientY > box.bottom;
    if (event.target === event.currentTarget && outside) event.currentTarget.close();
});
$('playerSkinsAdd').addEventListener('click', () => $('playerSkinsFile').click());
$('playerSkinsFile').addEventListener('change', (event) => {
    const [file] = event.target.files;
    event.target.value = '';
    if (file) addSkin(file);
});

const stage = $('playerStage');
const stageNote = $('playerStageNote');
const shell = $('playerShell');

let webamp = null;
let milkdropOpen = false;
// Webamp only knows a track by its stream URL; this maps each back to the
// library track it came from, for play reporting and Save list.
const trackByUrl = new Map();

function toWebampTrack(track) {
    const title = track.title || fileStem(track.path);
    const metaData = { artist: track.artist || '', title, albumArtUrl: artUrl(track) };
    if (track.album) metaData.album = track.album;
    const url = streamUrl(track);
    trackByUrl.set(url, track);
    const item = {
        url,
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

// Fit the compact mobile stack to the available width and height. Zoom keeps
// layout and pointer coordinates in step. Reserve most of the height for the
// library whenever it is visible, even if the stack needs to scale below 1.
const PHONE_STAGE_SHARE = 0.45;

function fitStage() {
    if (!narrowQuery.matches) {
        stage.style.zoom = '';
        stage.style.height = '';
        return;
    }
    const libraryHidden = shell.classList.contains('library-hidden');
    const byWidth = shell.clientWidth / WIN_W;
    let height = WIN_H * 2;
    if (milkdropOpen) height += WIN_H + SEG_H * PHONE_MILKDROP_ROWS;
    const byHeight = shell.clientHeight * (libraryHidden ? 1 : PHONE_STAGE_SHARE) / height;
    stage.style.zoom = String(Math.min(byWidth, byHeight, 3));
    stage.style.height = libraryHidden ? '' : `${height}px`;
    pinDesktopToStage();
}

new ResizeObserver(fitStage).observe(shell);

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
        return {
            main: { position: { top: 0, left: 0 } },
            playlist: { position: { top: WIN_H, left: 0 }, size: { extraHeight: 0, extraWidth: 0 } },
            milkdrop: { position: { top: WIN_H * 2, left: 0 }, size: { extraHeight: PHONE_MILKDROP_ROWS, extraWidth: 0 }, closed: true },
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
// Plays and playlists
// =============================================================================

// Plays count as Native counts them: heard for half the track or four
// minutes, whichever comes first, on anything over thirty seconds, with time
// counted only while it plays, so skipping to the end is not a listen. They
// go to the same endpoint, so history, Made for you and scrobbling all hear
// about Winamp too.
let listen = { track: null, seconds: 0, reported: false };

function beginListen(current) {
    listen = { track: current ? trackByUrl.get(current.url) || null : null, seconds: 0, reported: false };
}

setInterval(() => {
    if (!webamp || !listen.track || listen.reported || webamp.getMediaStatus() !== 'PLAYING') return;
    listen.seconds += 1;
    const duration = listen.track.duration || 0;
    if (duration <= 30 || listen.seconds < Math.min(240, duration / 2)) return;
    listen.reported = true;
    api('/api/player/played', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: listen.track.path, listened_seconds: listen.seconds, duration }),
    }).catch(() => { /* a missed scrobble is not worth interrupting the music for */ });
}, 1000);

// Webamp's own Save list, writing an M3U into the playlists folder through the
// route Native's queue uses. Tracks that did not come from the library (a file
// dropped onto the window) cannot go in, and the toast says how many.
async function saveList(tracks) {
    if (currentUser()?.role === 'peon') {
        toast('Your account cannot save playlists.');
        return null;
    }
    const paths = tracks.map((track) => trackByUrl.get(track.url)?.path).filter(Boolean);
    if (!paths.length) {
        toast('Nothing in this playlist is from your library, so there is nothing to save.');
        return null;
    }
    const name = window.prompt('Save this playlist as', 'Winamp playlist')?.trim();
    if (!name) return null;
    try {
        const made = await api('/api/player/queue-playlist', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, paths }),
        });
        const left = made.skipped + (tracks.length - paths.length);
        toast(`Saved ${made.name} with ${made.entries} ${made.entries === 1 ? 'track' : 'tracks'}`
            + (left ? `; ${left} not in the library` : ''));
    } catch (error) {
        toast(error.message || 'Could not save the playlist');
    }
    return null;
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
    const initialSkin = await openingSkin();
    webamp = new Webamp({
        windowLayout: windowLayout(),
        initialSkin,
        availableSkins: availableSkins(),
        requireButterchurnPresets: milkdropPresets,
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
        handleSaveListEvent: saveList,
    });

    webamp.onClose(() => {
        stageNote.replaceChildren(
            'Webamp has been closed. ',
            el('button', { type: 'button', class: 'btn btn-sm', text: 'Open it again', onclick: () => reopenIfClosed() }),
        );
        stageNote.hidden = false;
    });
    webamp.onTrackDidChange((current) => {
        ensurePlaybackCookie().catch(() => {});
        beginListen(current);
    });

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
