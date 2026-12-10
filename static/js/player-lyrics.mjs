// Lyrics follow the same clock as the seek bar, including gapless handovers.
export function initLyrics({ panel, transcript, status, follow, load, position, seek }) {
    let track;
    let wasOffline;
    let request;
    let cues = [];
    let active = -1;
    let following = true;
    let followedScrollTop = 0;

    function reset() {
        request?.abort();
        request = null;
        cues = [];
        active = -1;
        following = true;
        follow.hidden = true;
        transcript.replaceChildren();
        transcript.hidden = true;
        transcript.scrollTop = 0;
        followedScrollTop = 0;
    }

    function centreCurrentLine() {
        const button = cues[active]?.button;
        if (!button) return;
        // Scroll only the transcript. scrollIntoView can also move the player
        // and put the transport out of reach on a phone.
        transcript.scrollTop = button.offsetTop + (button.offsetHeight - transcript.clientHeight) / 2;
        followedScrollTop = transcript.scrollTop;
    }

    function sync(time) {
        if (!cues.length) return;
        let low = 0;
        let high = cues.length;
        while (low < high) {
            const middle = Math.floor((low + high) / 2);
            if (cues[middle].time <= time) low = middle + 1;
            else high = middle;
        }
        const next = low - 1;
        if (next === active) return;
        cues[active]?.button?.removeAttribute('aria-current');
        active = next;
        cues[active]?.button?.setAttribute('aria-current', 'true');
        if (following) centreCurrentLine();
    }

    // An actual scroll can come from touch, a wheel, the keyboard, or a
    // scrollbar drag. Our own scrolls end at the last recorded position.
    transcript.addEventListener('scroll', () => {
        if (!cues.length || Math.abs(transcript.scrollTop - followedScrollTop) < 1) return;
        following = false;
        follow.hidden = false;
    });
    follow.addEventListener('click', () => {
        transcript.focus({ preventScroll: true });
        following = true;
        follow.hidden = true;
        centreCurrentLine();
    });

    async function show(nextTrack, offline) {
        panel.hidden = false;
        if (track === nextTrack && wasOffline === offline) return;
        reset();
        track = nextTrack;
        wasOffline = offline;
        if (!track || offline) {
            status.textContent = track ? 'Lyrics are unavailable offline.' : 'Choose a track to see its lyrics.';
            return;
        }
        status.textContent = 'Loading lyrics…';
        const controller = new AbortController();
        request = controller;
        try {
            const { lyrics } = await load(track, controller.signal);
            if (controller.signal.aborted) return;
            if (!lyrics) {
                status.textContent = 'No lyrics for this track';
                return;
            }
            status.textContent = '';
            transcript.hidden = false;
            if (!lyrics.lines.length) {
                const text = document.createElement('p');
                text.className = 'np-lyrics-text';
                text.textContent = lyrics.text;
                transcript.append(text);
                return;
            }
            const fragment = document.createDocumentFragment();
            cues = lyrics.lines.map(({ time, text }) => {
                if (!text) return { time };
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'np-lyric-line';
                button.textContent = text;
                button.addEventListener('click', () => seek(time, nextTrack));
                fragment.append(button);
                return { time, button };
            });
            transcript.append(fragment);
            sync(position());
        } catch {
            if (!controller.signal.aborted) status.textContent = 'Could not load lyrics. Close and reopen Lyrics to try again.';
        } finally {
            if (request === controller) request = null;
        }
    }

    function hide() {
        reset();
        track = undefined;
        wasOffline = undefined;
        panel.hidden = true;
    }

    return { show, hide, sync };
}
