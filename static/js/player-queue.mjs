// The most the queue will hold, so "add my whole library" cannot become a
// two-thousand-row page. routes/player.py's FOLDER_TRACK_LIMIT is the same
// number, and tests/test_player.py fails if the two ever drift apart.
export const MAX_QUEUE = 500;

// Queue order and shuffle history are independent of the browser's audio element.
export class PlayerQueue {
    tracks = [];
    current = null;
    shuffle = false;
    repeat = 'off';
    history = [];
    pending = [];
    // Which entries can play right now. Always yes, except offline, where the
    // page says only saved tracks can: Next, Previous, and the end of a song
    // then pass over the rest instead of stopping at the first one.
    playable = () => true;

    get index() { return this.tracks.indexOf(this.current); }

    // Returns how many of the given tracks did not fit. Past the limit the first
    // MAX_QUEUE are kept, unless the chosen start lies beyond them: then the
    // window opens at that track, so "play from here" still plays from there.
    replace(tracks, start = 0, keepCurrent = false) {
        const from = start >= MAX_QUEUE && start < tracks.length ? start : 0;
        const kept = tracks.slice(from, from + MAX_QUEUE);
        // Copies make duplicate occurrences of the same track distinct queue entries.
        const current = this.current;
        this.tracks = kept.map((track, index) =>
            keepCurrent && index === start - from && track.path === current?.path ? current : { ...track });
        this.current = this.tracks[start - from] || this.tracks[0] || null;
        this.history = [];
        this.resetPending();
        return tracks.length - kept.length;
    }

    // Returns how many of the given tracks did not fit; a full queue takes none.
    append(tracks) {
        const room = MAX_QUEUE - this.tracks.length;
        if (room <= 0 || !tracks.length) return tracks.length;
        const entries = tracks.slice(0, room).map(track => ({ ...track }));
        this.tracks.push(...entries);
        this.pending.push(...entries);
        if (this.shuffle) this.randomise(this.pending);
        return tracks.length - entries.length;
    }

    randomise(list) {
        for (let i = list.length - 1; i > 0; i--) {
            const j = Math.floor(Math.random() * (i + 1));
            [list[i], list[j]] = [list[j], list[i]];
        }
        return list;
    }

    resetPending() {
        this.pending = this.randomise(this.tracks.filter(track => track !== this.current));
    }

    setShuffle(enabled) {
        this.shuffle = enabled;
        this.history = [];
        this.resetPending();
    }

    select(index) {
        const next = this.tracks[index];
        if (!next) return null;
        if (this.current && next !== this.current) this.history.push(this.current);
        this.current = next;
        this.pending = this.pending.filter(track => track !== next);
        return next;
    }

    peekNext(automatic = true) {
        if (!this.tracks.length) return null;
        const playable = track => this.playable(track);
        if (automatic && this.repeat === 'one' && this.current && playable(this.current)) return this.current;
        if (!this.current) return this.tracks.find(playable) || null;
        if (this.shuffle) {
            // Not a pure peek, on purpose: when repeat-all runs the shuffle dry, the
            // reshuffle has to happen here, once, so the track the gapless engine
            // preloads is the same one next() then selects.
            if (!this.pending.some(playable) && this.repeat === 'all') this.resetPending();
            return this.pending.find(playable) || (this.repeat === 'all' && playable(this.current) ? this.current : null);
        }
        // Onwards from here, round to the top for repeat-all, and the first
        // entry that can play wins. With everything playable that is simply
        // the next one, or the first once the end is reached.
        const from = this.index;
        for (let step = 1; step <= this.tracks.length; step++) {
            let index = from + step;
            if (index >= this.tracks.length) {
                if (this.repeat !== 'all') return null;
                index -= this.tracks.length;
            }
            if (playable(this.tracks[index])) return this.tracks[index];
        }
        return null;
    }

    next(automatic = false) {
        const next = this.peekNext(automatic);
        return next ? this.select(this.tracks.indexOf(next)) : null;
    }

    previous() {
        if (!this.current) return null;
        const playable = track => this.playable(track);
        if (this.shuffle) {
            // What was actually heard, newest first, passing over any that
            // cannot play now; those stay in the history for when they can.
            const at = this.history.findLastIndex(playable);
            if (at < 0) return playable(this.current) ? this.current : null;
            const [previous] = this.history.splice(at, 1);
            if (!this.pending.includes(this.current)) this.pending.unshift(this.current);
            this.current = previous;
            return previous;
        }
        const from = this.index;
        for (let step = 1; step < this.tracks.length; step++) {
            let index = from - step;
            if (index < 0) {
                if (this.repeat !== 'all') break;
                index += this.tracks.length;
            }
            if (playable(this.tracks[index])) return this.select(index);
        }
        // Nothing earlier can play: Previous starts this one again, as it
        // always has on the first track.
        return playable(this.current) ? this.select(from) : null;
    }

    remove(index) {
        if (index < 0 || index >= this.tracks.length) return null;
        const [removed] = this.tracks.splice(index, 1);
        this.history = this.history.filter(track => track !== removed);
        this.pending = this.pending.filter(track => track !== removed);
        if (removed === this.current) {
            this.current = this.tracks[index] || this.tracks[index - 1] || null;
            this.pending = this.pending.filter(track => track !== this.current);
        }
        return removed;
    }

    move(index, offset) {
        const target = index + offset;
        if (index < 0 || index >= this.tracks.length || target < 0 || target >= this.tracks.length) return;
        const [entry] = this.tracks.splice(index, 1);
        this.tracks.splice(target, 0, entry);
    }
}
