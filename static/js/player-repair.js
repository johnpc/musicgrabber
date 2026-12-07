const route = '/api/player/track-repairs';
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const post = data => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) });

function level(buffer) {
    let sum = 0;
    let peak = 0;
    for (let channel = 0; channel < buffer.numberOfChannels; channel++) {
        for (const sample of buffer.getChannelData(channel)) {
            sum += sample * sample;
            peak = Math.max(peak, Math.abs(sample));
        }
    }
    return { rms: Math.sqrt(sum / (buffer.length * buffer.numberOfChannels)), peak };
}

// Fix this track: search, prepare one candidate away from the library, A/B it
// at matched volume, then replace with undo. Native and the main app (Manage,
// Library's "Wrong version?") share it, so each page hands over its own helpers:
// $(id), api(path, options) resolving to JSON or throwing the server's detail,
// el(tag, props), storageGet(key), and withRoot(path). Both pages carry the
// same dialog markup, ids and all.
export function initTrackRepair({ pauseOriginal, applyReplacement, helpers }) {
    const { $, api, el, storageGet, withRoot } = helpers;
    const dialog = $('nativeRepair');
    const status = $('nativeRepairStatus');
    const choices = $('nativeRepairChoice');
    const play = $('nativeRepairPlay');
    const prepare = $('nativeRepairPrepare');
    const apply = $('nativeRepairApply');
    const load = $('nativeRepairLoad');
    const buttons = [$('nativeRepairA'), $('nativeRepairB')];
    let repair = null;

    const endpoint = item => `${route}/${item.id}`;
    const isCurrent = (item, version) => repair === item && item.version === version;
    const remove = id => api(`${route}/${id}`, { method: 'DELETE' }).catch(() => {});

    function stopClips(item, keepPlace = false) {
        if (!item.playing) return;
        const { context, playing } = item;
        item.position = keepPlace ? Math.min(item.length, item.position + Math.max(0, context.currentTime - playing.started)) : 0;
        item.playing = null;
        for (const source of playing.sources) { source.onended = null; source.stop(); source.disconnect(); }
        for (const gain of playing.gains) gain.disconnect();
        play.textContent = 'Play clips';
    }

    function selectSide(index) {
        repair.side = index;
        buttons.forEach((button, side) => button.setAttribute('aria-pressed', String(side === index)));
        if (repair.playing) {
            const at = repair.context.currentTime;
            repair.playing.gains.forEach((gain, side) => gain.gain.setTargetAtTime(side === index ? repair.levels[side] : 0, at, .012));
        }
    }

    async function playClips() {
        const item = repair;
        if (!item?.buffers) return;
        if (item.playing) { stopClips(item, true); return; }
        try {
            await item.context.resume();
            if (item !== repair || !item.buffers || item.playing) return;
            item.resumeOriginal ||= pauseOriginal();
            if (item.position >= item.length - .05) item.position = 0;
            const context = item.context;
            const gains = item.levels.map((gain, side) => {
                const node = context.createGain();
                node.gain.value = item.side === side ? gain : 0;
                node.connect(context.destination);
                return node;
            });
            const sources = item.buffers.map((buffer, side) => {
                const source = context.createBufferSource();
                source.buffer = buffer;
                source.connect(gains[side]);
                return source;
            });
            const started = context.currentTime + .03;
            item.playing = { sources, gains, started };
            sources[0].onended = () => stopClips(item);
            sources.forEach(source => source.start(started, item.position, item.length - item.position));
            play.textContent = 'Pause clips';
        } catch (error) {
            if (repair === item) status.textContent = error.message || 'Could not play both clips.';
        }
    }

    async function loadClips(item = repair) {
        const version = item.version;
        stopClips(item);
        item.buffers = null;
        item.position = 0;
        play.disabled = load.disabled = true;
        status.textContent = 'Reading both clips…';
        try {
            const at = Number($('nativeRepairAt').value);
            if (!Number.isFinite(at) || at < 0 || at >= item.duration) throw new Error('Choose a time that both copies contain.');
            item.context ||= new AudioContext();
            const headers = {};
            const token = storageGet('sessionToken');
            if (token) headers.Authorization = `Bearer ${token}`;
            const audio = await Promise.all(['original', 'candidate'].map(async side => {
                const response = await fetch(withRoot(`${endpoint(item)}/clip/${side}?at=${at}`), { headers });
                if (!response.ok) {
                    const error = await response.json().catch(() => ({}));
                    throw new Error(error.detail || 'Could not load an audio clip.');
                }
                return item.context.decodeAudioData(await response.arrayBuffer());
            }));
            if (!isCurrent(item, version)) return;
            const volumes = audio.map(level);
            const target = Math.min(.10, ...volumes.filter(value => value.rms > 0).map(value => .85 * value.rms / value.peak));
            item.levels = volumes.map(value => value.rms > 0 ? target / value.rms : 1);
            item.buffers = audio;
            item.length = Math.min(...audio.map(buffer => buffer.duration));
            play.disabled = false;
            status.textContent = 'Ready to compare.';
        } catch (error) {
            if (isCurrent(item, version)) status.textContent = error.message;
        } finally {
            if (isCurrent(item, version)) load.disabled = false;
        }
    }

    async function findCopies(event) {
        event.preventDefault();
        const item = repair;
        const version = ++item.version;
        if (item.id) { remove(item.id); item.id = null; }
        stopClips(item);
        prepare.hidden = $('nativeRepairOptions').hidden = $('nativeRepairCompare').hidden = true;
        apply.disabled = true;
        status.textContent = 'Searching enabled sources…';
        try {
            const query = $('nativeRepairQuery').value;
            const result = await api(route, post({ path: item.track.path, query }));
            if (!isCurrent(item, version)) { remove(result.id); return; }
            item.id = result.id;
            choices.replaceChildren(...result.candidates.map(candidate => el('option', {
                value: candidate.index,
                text: [candidate.artist, candidate.title, candidate.album, candidate.duration, candidate.quality, candidate.source].filter(Boolean).join(' · '),
            })));
            prepare.hidden = $('nativeRepairOptions').hidden = !result.candidates.length;
            prepare.disabled = false;
            choices.disabled = false;
            status.textContent = result.candidates.length ? 'Choose a copy to compare.' : 'No playable candidates found.';
        } catch (error) {
            if (isCurrent(item, version)) status.textContent = error.message;
        }
    }

    async function prepareCopy() {
        const item = repair;
        const version = ++item.version;
        stopClips(item);
        prepare.disabled = choices.disabled = apply.disabled = true;
        $('nativeRepairCompare').hidden = true;
        status.textContent = 'Preparing the candidate in a temporary folder…';
        try {
            await api(`${endpoint(item)}/stage`, post({ index: Number(choices.value) }));
            while (isCurrent(item, version)) {
                const result = await api(endpoint(item));
                if (!isCurrent(item, version)) return;
                if (result.status === 'failed') throw new Error(result.error);
                if (result.status === 'ready') {
                    item.duration = result.duration;
                    $('nativeRepairAt').value = Math.min(Math.floor(item.positionAtOpen), Math.max(0, Math.ceil(result.duration) - result.clip_seconds));
                    $('nativeRepairAt').max = Math.max(0, Math.ceil(result.duration) - 1);
                    const playlists = result.playlists;
                    $('nativeRepairImpact').textContent = playlists.length ? 'Playlists using this copy:' : 'No managed playlists use this copy.';
                    $('nativeRepairPlaylists').replaceChildren(...playlists.map(list => el('li', { text: list.path })));
                    $('nativeRepairCompare').hidden = false;
                    apply.disabled = false;
                    await loadClips(item);
                    return;
                }
                await delay(1200);
            }
        } catch (error) {
            if (isCurrent(item, version)) status.textContent = error.message;
        } finally {
            if (isCurrent(item, version)) prepare.disabled = choices.disabled = false;
        }
    }

    async function applyCopy() {
        const item = repair;
        stopClips(item);
        pauseOriginal();
        item.applying = true;
        apply.disabled = $('nativeRepairClose').disabled = $('nativeRepairCancel').disabled = true;
        $('nativeRepairSearch').querySelector('button').disabled = prepare.disabled = true;
        status.textContent = 'Replacing the file and keeping the original for undo…';
        try {
            const result = await api(`${endpoint(item)}/apply`, { method: 'POST' });
            item.resumeOriginal = null;
            await applyReplacement(item.track, result);
            dialog.close();
        } catch (error) {
            status.textContent = error.message;
            apply.disabled = false;
        } finally {
            item.applying = false;
            $('nativeRepairClose').disabled = $('nativeRepairCancel').disabled = false;
            $('nativeRepairSearch').querySelector('button').disabled = prepare.disabled = false;
        }
    }

    $('nativeRepairSearch').addEventListener('submit', findCopies);
    choices.addEventListener('change', () => {
        repair.version++;
        stopClips(repair);
        apply.disabled = true;
        $('nativeRepairCompare').hidden = true;
        status.textContent = 'Prepare this copy to compare it.';
    });
    play.addEventListener('click', playClips);
    prepare.addEventListener('click', prepareCopy);
    load.addEventListener('click', () => loadClips());
    apply.addEventListener('click', applyCopy);
    buttons.forEach((button, index) => button.addEventListener('click', () => selectSide(index)));
    for (const id of ['nativeRepairClose', 'nativeRepairCancel']) $(id).addEventListener('click', () => dialog.close());
    dialog.addEventListener('cancel', event => { if (repair?.applying) event.preventDefault(); });
    dialog.addEventListener('close', () => {
        const item = repair;
        repair = null;
        if (!item) return;
        stopClips(item);
        item.context?.close().catch(() => {});
        if (item.id) remove(item.id);
        item.resumeOriginal?.();
        item.trigger?.focus();
    });

    return (track, trigger, positionAtOpen) => {
        const title = [track.artist, track.title || track.path].filter(Boolean).join(' - ');
        repair = { track, trigger, positionAtOpen, version: 0, side: 0, position: 0 };
        $('nativeRepairOriginal').textContent = title;
        $('nativeRepairQuery').value = title.slice(0, 250);
        selectSide(0);
        prepare.hidden = $('nativeRepairOptions').hidden = $('nativeRepairCompare').hidden = true;
        apply.disabled = play.disabled = true;
        status.textContent = '';
        dialog.showModal();
        $('nativeRepairQuery').focus();
    };
}
