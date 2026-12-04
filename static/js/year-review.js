        // Year in review: the signed-in account's calendar year as a run of cards,
        // with the commentary it deserves. The numbers come from
        // /api/year-in-review (library/year_review.py), only ever your own.
        //
        // It turns up by itself once per browser session from 1 December until
        // Twelfth Night, when the decorations come down. The rest of the year it
        // hides behind five clicks on the footer at the bottom of Settings, System.

        const YEAR_REVIEW_SESSION_KEY = 'yearReviewShown';
        const YEAR_REVIEW_TAPS_NEEDED = 5;
        const YEAR_REVIEW_TAP_WINDOW_MS = 2500;
        const YEAR_REVIEW_MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July',
            'August', 'September', 'October', 'November', 'December'];

        let yearReviewSlides = [];
        let yearReviewIndex = 0;
        let yearReviewTaps = [];

        function yearReviewInSeason(now = new Date()) {
            return now.getMonth() === 11 || (now.getMonth() === 0 && now.getDate() <= 6);
        }

        function yrNumber(n) {
            return Number(n || 0).toLocaleString('en-GB');
        }

        function yrPlural(n, one, many) {
            return `${yrNumber(n)} ${Number(n) === 1 ? one : (many || one + 's')}`;
        }

        function yrDate(iso) {
            const d = new Date(String(iso).replace(' ', 'T') + (String(iso).length <= 10 ? 'T00:00:00Z' : 'Z'));
            return isNaN(d) ? String(iso) : d.toLocaleDateString('en-GB', { day: 'numeric', month: 'long', timeZone: 'UTC' });
        }

        // A title in quotes, without a full stop of its own to clash with ours.
        function yrQuote(title) {
            return `"${escapeHtml(String(title || 'something').replace(/[.]+$/, ''))}"`;
        }

        function yrHour(h) {
            const suffix = h < 12 ? 'am' : 'pm';
            return `${h % 12 === 0 ? 12 : h % 12}${suffix}`;
        }

        // Each card is a kicker (small, above), a big figure, and lines of
        // commentary. Everything from the server goes through escapeHtml.
        function buildYearReviewSlides(r) {
            const e = escapeHtml;
            const d = r.downloads;
            const slides = [];

            const haul = d.completed > 5000 ? "That's not a library, that's a hoarding problem with metadata."
                : d.completed > 1000 ? 'Somebody has been busy. Somebody should probably go outside.'
                : d.completed > 100 ? 'A respectable haul. Your hard drive sends its regards.'
                : d.completed > 0 ? 'Modest. Tasteful, even. We are almost suspicious.'
                : 'Nothing. Not a single song. Were you even here?';
            slides.push({
                kicker: `Your ${r.year}, reviewed`,
                big: yrNumber(d.completed),
                lines: [
                    `${d.completed === 1 ? 'song' : 'songs'} downloaded. ${haul}`,
                    r.complete ? '' : "And the year isn't even over. Steady on.",
                ],
            });

            if (d.first) {
                const binned = d.completed - d.still_here;
                const lines = [`It all started on ${e(yrDate(d.first.created_at))} with ${e(d.first.artist || 'someone')}, ${yrQuote(d.first.title)}. No regrets, presumably.`];
                if (binned > 0) {
                    lines.push(`${yrNumber(d.still_here)} ${d.still_here === 1 ? 'is' : 'are'} still in your library. The other ${yrNumber(binned)} are in the bin or never made it home. We don't judge. We do count.`);
                }
                slides.push({ kicker: 'Where it began', big: e(d.first.artist || 'Someone'), lines });
            }

            if (d.busiest_hour || d.busiest_day) {
                const lines = [];
                const peak = d.by_month.indexOf(Math.max(...d.by_month));
                if (d.by_month[peak] > 0) {
                    lines.push(`${YEAR_REVIEW_MONTHS[peak]} was your busiest month, with ${yrPlural(d.by_month[peak], 'download')}.`);
                }
                if (d.busiest_day) {
                    lines.push(`On ${e(yrDate(d.busiest_day.date))} you grabbed ${yrPlural(d.busiest_day.count, 'song')} in a single day. Are you alright?`);
                }
                let big = '';
                if (d.busiest_hour) {
                    const h = d.busiest_hour.hour;
                    big = yrHour(h);
                    lines.push(h < 5 ? `Your favourite time to download was ${yrHour(h)}. Nothing good happens at ${yrHour(h)}, apart from this, apparently.`
                        : h < 9 ? `Your favourite time to download was ${yrHour(h)}. An early bird. Insufferable, but organised.`
                        : h < 18 ? `Your favourite time to download was ${yrHour(h)}. During working hours. Your employer would love to hear about this.`
                        : `Your favourite time to download was ${yrHour(h)}, like a civilised person with no other hobbies.`);
                }
                slides.push({ kicker: 'When you did it', big, lines });
            }

            if (r.top_artists.length) {
                const top = r.top_artists[0];
                slides.push({
                    kicker: 'Your favourite artists',
                    big: e(top.artist),
                    list: r.top_artists.map(a => `${e(a.artist)} <span class="year-review-muted">${yrPlural(a.count, 'song')}, mostly from ${e(a.source)}</span>`),
                    lines: [`${e(top.artist)} topped the lot. Seek help, or more ${e(top.artist)}.`],
                });
            }

            if (r.sources.length) {
                const total = r.sources.reduce((sum, s) => sum + s.count, 0) || 1;
                const lead = r.sources[0];
                const share = Math.round(lead.count / total * 100);
                const lossy = ['youtube', 'soundcloud', 'jiosaavn'].includes(lead.id);
                slides.push({
                    kicker: 'Where it came from',
                    big: `${share}%`,
                    list: r.sources.slice(0, 5).map(s => `${e(s.label)} <span class="year-review-muted">${yrNumber(s.count)}</span>`),
                    lines: [lossy
                        ? `${e(lead.label)} did most of the heavy lifting. Audiophiles, look away now.`
                        : `${e(lead.label)} carried the team. Someone give it a pay rise.`],
                });
            }

            const q = r.quality;
            const graded = q.lossless + q.lossy + q.fake_lossless;
            if (graded > 0) {
                const lines = [];
                lines.push(q.lossless > 0
                    ? `${yrPlural(q.lossless, 'track')} arrived properly lossless. Your speakers are delighted.`
                    : 'Not one genuinely lossless track. Bold choice.');
                if (q.fake_lossless > 0) {
                    lines.push(`${yrPlural(q.fake_lossless, 'FLAC was', 'FLACs were')} really MP3s in a nice suit. We checked.`);
                }
                if (q.top_format) {
                    lines.push(`Your format of choice was ${e(q.top_format.format)}, ${yrPlural(q.top_format.count, 'time')} over.`);
                }
                const lowestKbps = Number((q.lowest ? q.lowest.quality.match(/(\d+)\s*kbps/i) : null)?.[1]);
                if (lowestKbps && lowestKbps < 192) {
                    lines.push(`The lowest of the low: ${yrPlural(q.lowest.count, 'track')} at ${e(q.lowest.quality)}. Your ears are owed an apology.`);
                }
                slides.push({ kicker: 'The quality, such as it was', big: `${Math.round(q.lossless / graded * 100)}%`, lines: ['lossless.', ...lines] });
            }

            const s = r.searches;
            if (s.total > 0) {
                const lines = [`${yrPlural(s.total, 'search', 'searches')}, of which ${yrNumber(s.found_nothing)} found absolutely nothing.`];
                if (s.top_artist) lines.push(`You looked for ${e(s.top_artist.artist)} ${yrPlural(s.top_artist.n, 'time')}. They know.`);
                if (s.last_empty) lines.push(`Most recently, ${yrQuote(s.last_empty)} came back empty. It's out there somewhere. Probably.`);
                slides.push({ kicker: 'The hunt', big: yrNumber(s.total), lines });
            }

            const p = r.plays;
            if (p.count > 0) {
                const lines = [`${yrPlural(p.count, 'play')} in MusicGrabber's own player, ${p.hours} hours of your one wild and precious life.`];
                if (p.top_track && p.top_track.n > 1) lines.push(`On repeat: ${e(p.top_track.artist)}, ${yrQuote(p.top_track.title)}, ${yrPlural(p.top_track.n, 'time')}.`);
                else if (p.top_track) lines.push('Nothing on repeat. Commendably restless.');
                if (p.top_artist) lines.push(`Most played artist: ${e(p.top_artist.artist)}.`);
                if (p.players.winamp) lines.push(`${yrNumber(p.players.winamp)} of those were in Winamp, because somewhere it is still 1998.`);
                slides.push({ kicker: 'What you actually played', big: `${p.hours}h`, lines });
            } else if (d.completed > 0) {
                slides.push({
                    kicker: 'What you actually played',
                    big: '0',
                    lines: [`You downloaded ${yrPlural(d.completed, 'song')} and played none of them here. Very Victorian: collect everything, enjoy nothing.`],
                });
            }

            if (r.listenbrainz && r.listenbrainz.length) {
                const top = r.listenbrainz[0];
                slides.push({
                    kicker: 'Meanwhile, elsewhere',
                    big: e(top.artist),
                    list: r.listenbrainz.map(a => `${e(a.artist)} <span class="year-review-muted">${yrPlural(a.listens, 'listen')}</span>`),
                    lines: ['ListenBrainz has been keeping notes on everything else you play. So that is where you have been.'],
                });
            }

            slides.push({
                kicker: `That was ${r.year}`,
                big: '&#127873;',
                lines: ['Same again next year, but with better bitrates?'],
            });
            return slides;
        }

        function yearReviewIsEmpty(r) {
            return !r.downloads.completed && !r.searches.total && !r.plays.count;
        }

        function renderYearReviewSlide() {
            const slide = yearReviewSlides[yearReviewIndex];
            if (!slide) return;
            const body = document.getElementById('yearReviewBody');
            body.innerHTML = `<div class="year-review-slide">` +
                `<div class="year-review-kicker">${escapeHtml(slide.kicker)}</div>` +
                (slide.big ? `<div class="year-review-big">${slide.big}</div>` : '') +
                (slide.list ? `<ol class="year-review-list">${slide.list.map(item => `<li>${item}</li>`).join('')}</ol>` : '') +
                slide.lines.filter(Boolean).map(line => `<p class="year-review-line">${line}</p>`).join('') +
                `</div>`;
            document.getElementById('yearReviewDots').innerHTML = yearReviewSlides
                .map((_, i) => `<span class="${i === yearReviewIndex ? 'active' : ''}"></span>`).join('');
            document.getElementById('yearReviewBackBtn').disabled = yearReviewIndex === 0;
            document.getElementById('yearReviewNextBtn').textContent =
                yearReviewIndex === yearReviewSlides.length - 1 ? 'Done' : 'Next';
        }

        async function openYearInReview({ automatic = false } = {}) {
            let review;
            try {
                const resp = await apiFetch('/api/year-in-review');
                if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                review = await resp.json();
                if (!review || !review.downloads) throw new Error('not a year in review');
            } catch (error) {
                if (!automatic) showToast('The year in review could not be added up. Try again in a moment.', true);
                return;
            }
            // Nothing to say is not worth interrupting anyone for.
            if (automatic && yearReviewIsEmpty(review)) return;
            yearReviewSlides = buildYearReviewSlides(review);
            yearReviewIndex = 0;
            document.getElementById('yearReviewTitle').textContent = `${review.year} in review`;
            renderYearReviewSlide();
            document.getElementById('yearReviewOverlay').style.display = 'flex';
            document.getElementById('yearReviewNextBtn').focus();
        }

        function closeYearInReview() {
            document.getElementById('yearReviewOverlay').style.display = 'none';
        }

        function yearReviewNext() {
            if (yearReviewIndex >= yearReviewSlides.length - 1) return closeYearInReview();
            yearReviewIndex++;
            renderYearReviewSlide();
        }

        function yearReviewBack() {
            if (yearReviewIndex === 0) return;
            yearReviewIndex--;
            renderYearReviewSlide();
        }

        // Once per browser session, in season, and never on top of the release
        // notes: if those are up, closing them brings this on afterwards.
        function maybeShowYearInReview() {
            if (!yearReviewInSeason() || sessionStorage.getItem(YEAR_REVIEW_SESSION_KEY)) return;
            if (document.getElementById('releaseNotesOverlay').style.display === 'flex') return;
            sessionStorage.setItem(YEAR_REVIEW_SESSION_KEY, '1');
            openYearInReview({ automatic: true });
        }

        function yearReviewFooterTap() {
            const now = Date.now();
            yearReviewTaps = yearReviewTaps.filter(t => now - t < YEAR_REVIEW_TAP_WINDOW_MS);
            yearReviewTaps.push(now);
            if (yearReviewTaps.length >= YEAR_REVIEW_TAPS_NEEDED) {
                yearReviewTaps = [];
                openYearInReview();
            }
        }

        document.getElementById('yearReviewOverlay').addEventListener('click', (e) => {
            if (e.target === e.currentTarget) closeYearInReview();
        });

        document.addEventListener('keydown', (e) => {
            if (document.getElementById('yearReviewOverlay').style.display !== 'flex') return;
            if (e.key === 'Escape') closeYearInReview();
            else if (e.key === 'ArrowRight') yearReviewNext();
            else if (e.key === 'ArrowLeft') yearReviewBack();
        });
