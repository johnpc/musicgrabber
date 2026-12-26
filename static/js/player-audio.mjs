// Gapless playback: decoded buffers meet on the audio clock, independently of UI timers.
// Only the current and upcoming files are retained. Large recordings keep streaming.
const MAX_BUFFER_BYTES = 256 * 1024 * 1024;
const MAX_DOWNLOAD_BYTES = 128 * 1024 * 1024;
const START_LEAD = .02;
// A song not decoded by then starts on the <audio> element instead, so pressing
// play never waits for a whole download.
const QUICK_START_MS = 250;
// How close to its end a streaming song books the next one on the audio clock.
const HANDOVER_LEAD = 2;

export class StreamingRequired extends Error {}

// The address each decoded buffer was fetched from, so the page can say what
// is actually playing (a smaller copy, say) rather than what it would fetch now.
const fetchedFrom = new WeakMap();
// Buffers decoded from a copy saved on this device rather than the network.
const fromDevice = new WeakSet();

export class TrackBufferLoader {
    // local(track) answers { blob, source } for a track saved on this device,
    // or null. It is asked first, before the playback cookie, because with no
    // signal the cookie request fails and would take a saved song down with it.
    constructor(context, { urlFor, authorise, local = null, fetchFile = globalThis.fetch.bind(globalThis) }) {
        this.context = context;
        this.urlFor = urlFor;
        this.authorise = authorise;
        this.local = local;
        this.fetchFile = fetchFile;
        this.cache = new Map();
    }

    get(track) {
        if (this.cache.has(track.path)) return this.cache.get(track.path).promise;
        // decodeAudioData needs a complete file. Avoid allocating hour-long PCM
        // buffers, even when the compressed recording itself is fairly small.
        const estimated = track.duration * this.context.sampleRate * 2 * 4;
        if (!Number.isFinite(estimated) || estimated <= 0 || estimated > MAX_BUFFER_BYTES) {
            return Promise.reject(new StreamingRequired('This recording needs streaming to keep memory use bounded.'));
        }
        const controller = new AbortController();
        const entry = { controller };
        entry.promise = this.decode(track, controller.signal).catch(error => {
            if (this.cache.get(track.path) === entry) this.cache.delete(track.path);
            throw error;
        });
        this.cache.set(track.path, entry);
        return entry.promise;
    }

    async decode(track, signal) {
        const saved = this.local ? await this.local(track).catch(() => null) : null;
        if (signal.aborted) throw new DOMException('Cancelled', 'AbortError');
        let encoded, url;
        if (saved) {
            if (saved.blob.size > MAX_DOWNLOAD_BYTES) throw new StreamingRequired('This file is too large to decode ahead safely.');
            encoded = await saved.blob.arrayBuffer();
            url = saved.source || '';
        } else {
            ({ encoded, url } = await this.download(track, signal));
        }
        if (signal.aborted) throw new DOMException('Cancelled', 'AbortError');
        const buffer = await this.context.decodeAudioData(encoded);
        if (signal.aborted) throw new DOMException('Cancelled', 'AbortError');
        if (buffer.length * buffer.numberOfChannels * 4 > MAX_BUFFER_BYTES) {
            throw new StreamingRequired('This recording needs streaming to keep memory use bounded.');
        }
        if (!buffer.length) throw new Error('This file decoded to no audio.');
        fetchedFrom.set(buffer, url);
        if (saved) fromDevice.add(buffer);
        return buffer;
    }

    async download(track, signal) {
        await this.authorise();
        if (signal.aborted) throw new DOMException('Cancelled', 'AbortError');
        const url = this.urlFor(track);
        const response = await this.fetchFile(url, { signal });
        if (!response.ok) throw new Error(response.status === 401 ? 'Sign in to MusicGrabber again.' : `Could not load audio (${response.status}).`);
        if (Number(response.headers.get('content-length')) > MAX_DOWNLOAD_BYTES) {
            await response.body?.cancel();
            throw new StreamingRequired('This file is too large to decode ahead safely.');
        }
        let encoded;
        if (response.body) {
            // Write straight into one buffer sized from Content-Length, rather than
            // collecting chunks and joining them, which briefly holds the file twice.
            // Without a usable length it grows by doubling.
            const declared = Number(response.headers.get('content-length'));
            let bytes = new Uint8Array(declared > 0 ? declared : 4 * 1024 * 1024);
            let length = 0;
            const reader = response.body.getReader();
            try {
                while (true) {
                    const { value, done } = await reader.read();
                    if (done) break;
                    if (length + value.byteLength > MAX_DOWNLOAD_BYTES) {
                        await reader.cancel();
                        throw new StreamingRequired('This file is too large to decode ahead safely.');
                    }
                    if (length + value.byteLength > bytes.length) {
                        const grown = new Uint8Array(Math.min(MAX_DOWNLOAD_BYTES, Math.max(bytes.length * 2, length + value.byteLength)));
                        grown.set(bytes.subarray(0, length));
                        bytes = grown;
                    }
                    bytes.set(value, length);
                    length += value.byteLength;
                }
            } finally { reader.releaseLock(); }
            encoded = length === bytes.length ? bytes.buffer : bytes.slice(0, length).buffer;
        } else {
            encoded = await response.arrayBuffer();
            if (encoded.byteLength > MAX_DOWNLOAD_BYTES) throw new StreamingRequired('This file is too large to decode ahead safely.');
        }
        return { encoded, url };
    }

    forget(path, { abort = true } = {}) {
        if (abort) this.cache.get(path)?.controller.abort();
        this.cache.delete(path);
    }

    retain(paths) {
        for (const path of this.cache.keys()) if (!paths.includes(path)) this.forget(path);
    }
}

// A small media-like interface keeps the transport, visualisers, and media keys
// independent of whether a track uses scheduled PCM or the streaming fallback.
export class GaplessAudio extends EventTarget {
    constructor(media, { urlFor, authorise, nextTrack, warning = () => {}, loadBuffer = null, local = null }) {
        super();
        this.media = media;
        this.urlFor = urlFor;
        this.authorise = authorise;
        this.local = local;
        // The blob: address a saved song streams from, revoked on reset.
        this.objectUrl = null;
        this.streamSource = '';
        this.streamSaved = false;
        this.nextTrack = nextTrack;
        this.warning = warning;
        this.customLoader = loadBuffer;
        this.context = null;
        this.output = null;
        this.track = null;
        this.buffer = null;
        this.slot = null;
        this.upcoming = null;
        this.mode = 'buffered';
        this.offset = 0;
        this._paused = true;
        this._ended = false;
        this.generation = 0;
        this.nextGeneration = 0;
        this.error = null;
        this.timer = null;
        this.handoverTimer = null;
        for (const type of ['playing', 'pause', 'waiting', 'ended', 'error', 'loadedmetadata', 'durationchange', 'timeupdate', 'seeked']) {
            media.addEventListener(type, () => {
                if (this.mode !== 'streaming') return;
                // The next song is already booked on the audio clock: it takes over
                // from there, not from this event's place in the task queue.
                if (type === 'ended' && this.upcoming?.slot && this.context?.state !== 'suspended') { this.sync(); return; }
                // An element reaching its end fires 'pause' first, which is no reason to drop the booking.
                if ((type === 'pause' && !media.ended) || type === 'waiting') this.cancelHandover();
                this.error = media.error;
                if (type === 'playing') this.refreshNext();
                if (type === 'playing' || type === 'timeupdate') this.armHandover();
                this.emit(type);
            });
        }
    }

    connect(context, output) {
        this.context = context;
        this.output = output;
        this.loader = new TrackBufferLoader(context, { urlFor: this.urlFor, authorise: this.authorise, local: this.local });
    }

    emit(type, detail) {
        const event = new Event(type);
        event.detail = detail;
        this.dispatchEvent(event);
    }

    get paused() { return this.mode === 'streaming' ? this.media.paused : this._paused; }
    get ended() { return this.mode === 'streaming' ? this.media.ended : this._ended; }
    get playbackRate() { return 1; }
    get duration() { return this.mode === 'streaming' ? this.media.duration : this.buffer?.duration || NaN; }
    getAttribute(name) { return name === 'src' && this.track ? this.urlFor(this.track) : null; }
    // Where the playing audio actually came from, which may predate a change of
    // stream quality; empty before anything has loaded.
    get playingSrc() { return this.mode === 'streaming' ? this.streamSource || this.media.getAttribute('src') || '' : fetchedFrom.get(this.buffer) || ''; }
    // Whether what is playing came off this device rather than the network.
    get playingSaved() { return this.mode === 'streaming' ? this.streamSaved : Boolean(this.buffer && fromDevice.has(this.buffer)); }

    get currentTime() {
        // sync() first, so a read just past a gapless boundary reports the new
        // track; it may fire 'trackchange' from inside this getter.
        this.sync();
        if (this.mode === 'streaming') return this.media.currentTime;
        return this.slot && !this._paused ? Math.max(0, Math.min(this.buffer.duration, this.slot.offset + this.context.currentTime - this.slot.when)) : this.offset;
    }

    set currentTime(value) {
        if (!Number.isFinite(value)) return;
        if (this.mode === 'streaming') { this.cancelHandover(); this.media.currentTime = value; return; }
        this.sync();
        this.offset = Math.max(0, Math.min(this.buffer?.duration || 0, value));
        this.stopSlot(this.slot); this.slot = null;
        this.cancelScheduledNext();
        this._ended = false;
        if (!this._paused && this.buffer) this.startBuffered();
        this.emit('timeupdate'); this.emit('seeked');
    }

    stopSlot(slot) {
        if (!slot) return;
        slot.node.onended = null;
        try { slot.node.stop(); } catch { /* already stopped */ }
        slot.node.disconnect();
    }

    cancelScheduledNext() {
        if (this.upcoming?.slot) { this.stopSlot(this.upcoming.slot); this.upcoming.slot = null; }
    }

    cancelHandover() {
        clearTimeout(this.handoverTimer); this.handoverTimer = null;
        if (this.mode === 'streaming') this.cancelScheduledNext();
    }

    // Streaming and nearly done, with the next song decoded: book it to start the
    // moment this one runs out. Booked late, not early, so a stall or a seek
    // costs little to undo.
    armHandover() {
        const next = this.upcoming;
        if (this.mode !== 'streaming' || !next?.buffer || next.slot) return;
        if (this.media.paused || this.media.seeking || this.media.readyState < 3) return;
        const remaining = this.media.duration - this.media.currentTime;
        if (!Number.isFinite(remaining) || remaining > HANDOVER_LEAD) return;
        const when = this.context.currentTime + Math.max(START_LEAD, remaining);
        next.slot = this.makeSlot(next.track, next.buffer, when);
        clearTimeout(this.handoverTimer);
        this.handoverTimer = setTimeout(() => this.sync(), (when - this.context.currentTime) * 1000);
        this.emit('gapless', { mode: 'ready' });
    }

    // The booked song has started: from here on it is ordinary gapless playback.
    takeOver(next) {
        clearTimeout(this.handoverTimer); this.handoverTimer = null;
        this.mode = 'buffered';
        this.media.pause(); this.media.removeAttribute('src'); this.media.load();
        if (this.objectUrl) { URL.revokeObjectURL(this.objectUrl); this.objectUrl = null; }
        this.streamSource = ''; this.streamSaved = false; this.error = null;
        this.slot = next.slot;
        this.track = next.track; this.buffer = next.buffer;
        this.offset = 0; this.upcoming = null;
        this._paused = false; this._ended = false;
        if (!this.timer) this.timer = setInterval(() => { this.sync(); this.emit('timeupdate'); }, 100);
        this.emit('trackchange', { track: this.track });
        this.emit('loadedmetadata');
        this.emit('gapless', { mode: 'buffered' });
        this.refreshNext();
    }

    reset() {
        ++this.generation; ++this.nextGeneration;
        this.mode = 'buffered';
        this.media.pause(); this.media.removeAttribute('src'); this.media.load();
        if (this.objectUrl) { URL.revokeObjectURL(this.objectUrl); this.objectUrl = null; }
        this.streamSource = ''; this.streamSaved = false;
        this.stopSlot(this.slot); this.cancelScheduledNext();
        this.slot = null; this.upcoming = null;
        this.track = null; this.buffer = null;
        this.offset = 0; this._paused = true; this._ended = false;
        this.error = null;
        clearInterval(this.timer); this.timer = null;
        clearTimeout(this.handoverTimer); this.handoverTimer = null;
        this.emit('gapless', { mode: 'idle' });
    }

    decode(track) { return this.customLoader ? this.customLoader(track) : this.loader.get(track); }

    async loadTrack(track, { streamOnly = false } = {}) {
        this.reset();
        this.track = track;
        const generation = this.generation;
        this.streamOnly = streamOnly;
        if (streamOnly) {
            this.loader?.retain([]);
            return this.loadStream(track, generation);
        }
        const candidate = this.nextTrack();
        this.loader?.retain([track.path, candidate?.path]);
        let warn = false;
        let quickStart;
        try {
            // Already decoded (prepared as the next song, say) wins outright;
            // anything still downloading streams rather than keeping you waiting.
            const decoding = this.decode(track);
            decoding.catch(() => {});
            const buffer = await Promise.race([decoding, new Promise(resolve => { quickStart = setTimeout(resolve, QUICK_START_MS, null); })]);
            if (generation !== this.generation) throw new DOMException('Cancelled', 'AbortError');
            if (buffer) {
                this.buffer = buffer;
                this.emit('loadedmetadata');
                this.emit('gapless', { mode: 'buffered' });
                return;
            }
            this.loader?.forget(track.path);
        } catch (error) {
            if (generation !== this.generation || error.name === 'AbortError') throw new DOMException('Cancelled', 'AbortError');
            // Some browsers support a codec through <audio> but not decodeAudioData.
            if (!(error instanceof StreamingRequired) && error.name !== 'EncodingError' && error.name !== 'NotSupportedError') throw error;
            warn = true;
        } finally {
            clearTimeout(quickStart);
        }
        await this.loadStream(track, generation);
        if (warn) this.warning('This recording is streaming. Gapless joins are unavailable for this track.');
    }

    async loadStream(track, generation) {
        if (!this.mediaSource) {
            this.mediaSource = this.context.createMediaElementSource(this.media);
            this.mediaSource.connect(this.output);
        }
        // A saved copy streams from the device instead.
        const saved = this.local ? await this.local(track).catch(() => null) : null;
        if (generation !== this.generation) throw new DOMException('Cancelled', 'AbortError');
        // The element-only route never goes through the buffer loader, which
        // would normally refresh the playback cookie before fetching a song.
        if (!saved && this.streamOnly) {
            await this.authorise();
            if (generation !== this.generation) throw new DOMException('Cancelled', 'AbortError');
        }
        this.mode = 'streaming';
        if (saved) {
            this.objectUrl = URL.createObjectURL(saved.blob);
            this.streamSource = saved.source || '';
            this.streamSaved = true;
        } else {
            this.streamSource = this.urlFor(track);
        }
        this.media.src = this.objectUrl || this.streamSource;
        this.media.load();
        this.emit('gapless', { mode: 'streaming' });
    }

    makeSlot(track, buffer, when, offset = 0) {
        const node = this.context.createBufferSource();
        node.buffer = buffer;
        node.connect(this.output);
        const slot = { node, track, buffer, when, offset, end: when + buffer.duration - offset };
        node.onended = () => {
            node.disconnect();
            if (this.upcoming?.slot === slot) this.sync();
            if (this.slot !== slot) return;
            this.sync();
            if (this.slot === slot) {
                this.offset = buffer.duration;
                this.slot = null; this._paused = true; this._ended = true;
                clearInterval(this.timer); this.timer = null;
                this.emit('timeupdate');
                this.emit('ended');
            }
        };
        node.start(when, offset);
        return slot;
    }

    startBuffered() {
        if (!this.buffer) return;
        this.slot = this.makeSlot(this.track, this.buffer, this.context.currentTime + START_LEAD, this.offset);
        this.scheduleNext();
        if (!this.timer) this.timer = setInterval(() => { this.sync(); this.emit('timeupdate'); }, 100);
    }

    async play() {
        if (this.mode === 'streaming') return this.media.play();
        if (!this.buffer || !this._paused) return;
        if (this._ended || this.offset >= this.buffer.duration) this.offset = 0;
        this._paused = false; this._ended = false;
        this.startBuffered();
        this.refreshNext();
        this.emit('playing');
    }

    pause() {
        if (this.mode === 'streaming') { this.media.pause(); return; }
        if (this._paused) return;
        this.offset = this.currentTime;
        this._paused = true;
        this.stopSlot(this.slot); this.slot = null;
        this.cancelScheduledNext();
        clearInterval(this.timer); this.timer = null;
        this.emit('pause');
    }

    sync() {
        const next = this.upcoming;
        if (this.mode === 'streaming') {
            if (next?.slot && this.context.currentTime + 1e-6 >= next.slot.when) this.takeOver(next);
            return;
        }
        if (this.mode !== 'buffered' || this._paused) return;
        if (!next?.slot || this.context.currentTime + 1e-6 < next.slot.when) return;
        const old = this.slot;
        this.slot = next.slot;
        this.track = next.track; this.buffer = next.buffer;
        this.offset = 0; this.upcoming = null;
        if (old) { old.node.onended = null; old.node.disconnect(); }
        this.emit('trackchange', { track: this.track });
        this.emit('loadedmetadata');
        this.refreshNext();
    }

    scheduleNext() {
        if (this.mode === 'streaming') { this.armHandover(); return; }
        const next = this.upcoming;
        if (!next?.buffer || next.slot || !this.slot || this._paused || this.mode !== 'buffered') return;
        if (this.slot.end <= this.context.currentTime) return; // Network missed the boundary: buffer visibly, never overlap tracks.
        next.slot = this.makeSlot(next.track, next.buffer, this.slot.end);
        this.emit('gapless', { mode: 'ready' });
    }

    // The stream quality changed: the prepared next track was fetched the old
    // way, so fetch it again. What is playing now carries on as it was.
    forgetNext() {
        if (!this.context || !this.track) return;
        this.cancelScheduledNext();
        this.upcoming = null;
        ++this.nextGeneration;
        this.loader?.retain([this.track.path]);
        this.refreshNext();
    }

    savedCopyUpdated(path) {
        this.sync();
        // Let the current track finish, including any decode already in flight.
        const current = path === this.track?.path;
        this.loader?.forget(path, { abort: !current });
        if (!current && this.upcoming?.track.path === path) this.forgetNext();
    }

    async refreshNext() {
        if (this.streamOnly || !this.context || !this.track) return;
        this.sync();
        const track = this.nextTrack();
        if (this.upcoming?.track === track) { this.scheduleNext(); return; }
        const generation = ++this.nextGeneration;
        this.cancelScheduledNext();
        this.upcoming = null;
        this.loader?.retain([this.track?.path, track?.path]);
        if (!track) { this.emit('gapless', { mode: this.mode }); return; }
        const next = { track, buffer: null, slot: null };
        this.upcoming = next;
        this.emit('gapless', { mode: this.mode === 'streaming' ? 'streaming' : 'preparing' });
        try {
            next.buffer = track.path === this.track?.path && this.buffer ? this.buffer : await this.decode(track);
            if (generation !== this.nextGeneration || this.upcoming !== next) return;
            this.scheduleNext();
        } catch (error) {
            if (generation !== this.nextGeneration || error.name === 'AbortError') return;
            this.emit('gapless', { mode: 'unavailable' });
            if (!(error instanceof StreamingRequired)) this.warning('The next track could not be prepared. Playback will retry it at the boundary.');
        }
    }
}
