// Queue order and shuffle history are independent of the browser's audio element.
export class PlayerQueue {
    tracks = [];
    current = null;
    shuffle = false;
    repeat = 'off';
    history = [];
    pending = [];

    get index() { return this.tracks.indexOf(this.current); }

    replace(tracks, start = 0) {
        // Copies make duplicate occurrences of the same track distinct queue entries.
        this.tracks = tracks.map(track => ({ ...track }));
        this.current = this.tracks[start] || this.tracks[0] || null;
        this.history = [];
        this.resetPending();
    }

    append(tracks) {
        const entries = tracks.map(track => ({ ...track }));
        this.tracks.push(...entries);
        this.pending.push(...entries);
        if (this.shuffle) this.randomise(this.pending);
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
        if (automatic && this.repeat === 'one' && this.current) return this.current;
        if (!this.current) return this.tracks[0];
        if (this.shuffle) {
            // Not a pure peek, on purpose: when repeat-all runs the shuffle dry, the
            // reshuffle has to happen here, once, so the track the gapless engine
            // preloads is the same one next() then selects.
            if (!this.pending.length && this.repeat === 'all') this.resetPending();
            return this.pending[0] || (this.repeat === 'all' ? this.current : null);
        }
        const index = this.index + 1;
        return this.tracks[index] || (this.repeat === 'all' ? this.tracks[0] : null);
    }

    next(automatic = false) {
        const next = this.peekNext(automatic);
        return next ? this.select(this.tracks.indexOf(next)) : null;
    }

    previous() {
        if (!this.current) return null;
        if (this.shuffle) {
            const previous = this.history.pop();
            if (!previous) return this.current;
            if (!this.pending.includes(this.current)) this.pending.unshift(this.current);
            this.current = previous;
            return previous;
        }
        const index = this.index - 1;
        return this.select(index < 0 ? (this.repeat === 'all' ? this.tracks.length - 1 : 0) : index);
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
