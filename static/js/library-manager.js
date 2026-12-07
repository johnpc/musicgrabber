        // Manage, Library (GitLab #122): find an artist or a song, listen, and move
        // tracks, or one album, to the bin. MusicGrabber never deletes anything here;
        // the bin keeps it until its owner empties it, and Restore puts it back.
        //
        // The ceiling is one album: the page only ever offers tracks of one artist's
        // one album (or that artist's loose tracks), and /api/library/bin refuses
        // anything wider, so a stray click can never take an artist with it.
        // Reads come from the same index endpoints Native uses.

        const libraryManage = {
            artists: null,       // every artist, once loaded: [{key, name, tracks, albums}]
            artist: null,        // the open artist: {key, name, tracks}
            query: '',
            binning: false,      // a bin request is in flight
            searchToken: 0,
            tracks: new Map(),   // path -> track, for whatever is on screen
        };
        const LIBRARY_ARTIST_LIST_LIMIT = 300;
        const LIBRARY_SONG_RESULTS = 50;

        function _libraryList() { return document.getElementById('libraryManageList'); }

        function _libraryNotReady(data) {
            return data && data.index_ready === false;
        }

        function _libraryDuration(seconds) {
            const s = Math.round(Number(seconds) || 0);
            if (!s) return '';
            const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = String(s % 60).padStart(2, '0');
            return h ? `${h}:${String(m).padStart(2, '0')}:${r}` : `${m}:${r}`;
        }

        function _libraryTrackMeta(track, { withAlbum = false } = {}) {
            const bits = [];
            if (withAlbum) bits.push(track.artist || 'Unknown artist', track.album || 'Single');
            if (track.codec) bits.push(String(track.codec).toUpperCase() + (track.bitrate_kbps ? ` ${track.bitrate_kbps} kbps` : ''));
            const length = _libraryDuration(track.duration);
            if (length) bits.push(length);
            return bits.map(escapeHtml).join(' &middot; ');
        }

        async function loadLibraryManager() {
            const list = _libraryList();
            if (!list) return;
            if (libraryManage.artist) return renderLibraryArtist();
            if (libraryManage.query) return runLibrarySearch(libraryManage.query);
            if (!libraryManage.artists) list.innerHTML = '<p class="watched-empty-text">Loading&hellip;</p>';
            try {
                const resp = await apiFetch('/api/player/artists');
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
                if (_libraryNotReady(data)) {
                    list.innerHTML = '<p class="watched-empty-text">The library index is still being built. Give it a minute, or run Scan Library under Watched, Upgrades.</p>';
                    return;
                }
                libraryManage.artists = data.artists || [];
                if (!libraryManage.artist && !libraryManage.query) renderLibraryArtists();
            } catch (e) {
                list.innerHTML = `<p class="watched-empty-text">Could not load your library: ${escapeHtml(e.message || 'unknown error')}</p>`;
            }
        }

        function _libraryArtistRows(artists) {
            return artists.map(a => `
                <button type="button" class="job-item has-details library-manage-row" data-artist-key="${escapeAttr(a.key)}" data-artist-name="${escapeAttr(a.name)}">
                    <div class="job-info">
                        <div class="job-title">${escapeHtml(a.name)}</div>
                        <div class="job-meta">${a.tracks} track${a.tracks === 1 ? '' : 's'}${a.albums ? ` &middot; ${a.albums} album${a.albums === 1 ? '' : 's'}` : ''}</div>
                    </div>
                    <i class="fa-solid fa-chevron-right library-manage-chevron" aria-hidden="true"></i>
                </button>`).join('');
        }

        function renderLibraryArtists() {
            const list = _libraryList();
            const artists = libraryManage.artists || [];
            if (!artists.length) {
                list.innerHTML = '<p class="watched-empty-text">No tagged tracks in your library yet.</p>';
                return;
            }
            const shown = artists.slice(0, LIBRARY_ARTIST_LIST_LIMIT);
            list.innerHTML = `
                <div class="trash-summary">${artists.length} artist${artists.length === 1 ? '' : 's'}${artists.length > shown.length ? `, the first ${shown.length} shown. Type a name to find the rest.` : ''}</div>
                ${_libraryArtistRows(shown)}`;
        }

        function _libraryTrackRow(track, { checkbox = false, withAlbum = false } = {}) {
            libraryManage.tracks.set(track.path, track);
            const path = escapeAttr(track.path);
            return `
                <div class="job-item is-static library-manage-track" data-path="${path}">
                    ${checkbox ? `<input type="checkbox" class="library-manage-tick" data-path="${path}" aria-label="Select ${escapeAttr(track.title || track.path)}">` : ''}
                    <div class="job-info">
                        <div class="job-title">${escapeHtml(track.title || track.path.split('/').pop())}</div>
                        <div class="job-meta">${_libraryTrackMeta(track, { withAlbum })}</div>
                        <div class="job-meta library-manage-path">${escapeHtml(track.path)}</div>
                    </div>
                    <div class="trash-actions">
                        <button type="button" class="library-play-btn row-action-btn is-accent" data-library-play="${path}" aria-label="Play or stop" title="Play or stop"><i class="fa-solid fa-play"></i></button>
                        <button type="button" class="row-action-btn" data-library-repair="${path}" title="Grabbed a live version, a remix, or a bad rip? Find a better copy and swap it in, with undo">Wrong version?</button>
                        <button type="button" class="row-action-btn is-danger" data-library-bin-track="${path}" title="Move this track to the bin">Bin</button>
                    </div>
                </div>`;
        }

        async function runLibrarySearch(query) {
            const list = _libraryList();
            const token = ++libraryManage.searchToken;
            const words = query.toLowerCase().split(/\s+/).filter(Boolean);
            const artists = (libraryManage.artists || [])
                .filter(a => words.every(w => a.name.toLowerCase().includes(w)))
                .slice(0, 20);
            let songs = [], songNote = '';
            try {
                const resp = await apiFetch(`/api/player/search?q=${encodeURIComponent(query)}&limit=${LIBRARY_SONG_RESULTS}`);
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
                if (_libraryNotReady(data)) songNote = 'The library index is still being built.';
                songs = data.tracks || [];
            } catch (e) {
                songNote = `Song search failed: ${e.message || 'unknown error'}`;
            }
            if (token !== libraryManage.searchToken || libraryManage.artist) return;
            libraryManage.tracks.clear();
            list.innerHTML = `
                ${artists.length ? `<div class="related-title">Artists</div>${_libraryArtistRows(artists)}` : ''}
                <div class="related-title">Songs</div>
                ${songNote ? `<p class="watched-empty-text">${escapeHtml(songNote)}</p>` : ''}
                ${songs.length ? songs.map(t => _libraryTrackRow(t, { withAlbum: true })).join('')
                               : (songNote ? '' : '<p class="watched-empty-text">No songs match that.</p>')}
                ${songs.length >= LIBRARY_SONG_RESULTS ? `<p class="watched-empty-text">Showing the first ${LIBRARY_SONG_RESULTS}. Add a word to narrow it down.</p>` : ''}`;
        }

        async function openLibraryArtist(key, name) {
            stopLibraryPlayback();
            libraryManage.artist = { key, name, tracks: null };
            const list = _libraryList();
            list.innerHTML = '<p class="watched-empty-text">Loading&hellip;</p>';
            try {
                const resp = await apiFetch(`/api/player/artist?key=${encodeURIComponent(key)}`);
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
                if (libraryManage.artist?.key !== key) return;
                libraryManage.artist.tracks = data.tracks || [];
                libraryManage.artist.truncated = !!data.truncated;
                renderLibraryArtist();
            } catch (e) {
                list.innerHTML = `<p class="watched-empty-text">Could not open ${escapeHtml(name)}: ${escapeHtml(e.message || 'unknown error')}</p>`;
            }
        }

        // Albums by their tag, case-insensitively, the same grouping the server
        // checks; loose tracks (no album) come last as Singles.
        function _libraryAlbumGroups(tracks) {
            const groups = new Map();
            for (const track of tracks) {
                const id = (track.album || '').toLowerCase();
                if (!groups.has(id)) groups.set(id, { album: track.album || '', tracks: [] });
                groups.get(id).tracks.push(track);
            }
            return [...groups.values()].sort((a, b) => (!a.album) - (!b.album));
        }

        function renderLibraryArtist() {
            const list = _libraryList();
            const artist = libraryManage.artist;
            if (!artist || !artist.tracks) return;
            const groups = _libraryAlbumGroups(artist.tracks);
            libraryManage.groups = groups;
            libraryManage.tracks.clear();
            list.innerHTML = `
                <div class="library-manage-crumb">
                    <button type="button" class="btn btn-ghost btn-sm" data-library-back><i class="fa-solid fa-chevron-left" aria-hidden="true"></i> All artists</button>
                    <span class="library-manage-crumb-name">${escapeHtml(artist.name)}</span>
                </div>
                ${artist.truncated ? '<p class="watched-empty-text">This artist has more tracks than one page shows; search for a song to reach the rest.</p>' : ''}
                ${groups.length ? '' : '<p class="watched-empty-text">Nothing left here.</p>'}
                ${groups.map((group, index) => `
                    <section class="library-manage-album" data-group="${index}">
                        <div class="library-manage-album-head">
                            <div class="job-info">
                                <div class="job-title">${escapeHtml(group.album || 'Singles')}</div>
                                <div class="job-meta">${group.tracks.length} track${group.tracks.length === 1 ? '' : 's'}${group.album ? '' : ' without an album'}</div>
                            </div>
                            <div class="trash-actions">
                                <button type="button" class="row-action-btn is-danger" data-library-bin-selected="${index}" disabled>Bin selected</button>
                                ${group.album ? `<button type="button" class="row-action-btn is-danger" data-library-bin-album="${index}" title="Move every track of this album to the bin">Bin album</button>` : ''}
                            </div>
                        </div>
                        ${group.tracks.map(t => _libraryTrackRow(t, { checkbox: true })).join('')}
                    </section>`).join('')}`;
        }

        function _librarySelectedIn(section) {
            return [...section.querySelectorAll('.library-manage-tick:checked')].map(box => box.dataset.path);
        }

        // Ask the server; a watched owner means asking the user first, then again.
        async function binLibraryPaths(paths, label, note = '') {
            if (!paths.length) return;
            if (!confirm(`Move ${label} to the bin?${note ? `\n\n${note}` : ''}\n\nNothing is deleted. Restore it from Manage, Bin whenever you like.`)) return;
            // An album copies from the library share to /data, which can take a while:
            // say so, and ignore a second click until the first has landed.
            if (libraryManage.binning) return showToast('Still moving the last lot to the bin');
            stopLibraryPlayback();
            libraryManage.binning = true;
            showToast(`Moving ${paths.length} track${paths.length === 1 ? '' : 's'} to the bin...`);
            try {
                await _binLibraryPaths(paths);
            } finally {
                libraryManage.binning = false;
            }
        }

        async function _binLibraryPaths(paths) {
            let watched = null;
            for (;;) {
                let resp, data;
                try {
                    resp = await apiFetch('/api/library/bin', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ paths, watched }),
                    });
                    data = await resp.json().catch(() => ({}));
                } catch (e) {
                    showToast('Could not reach MusicGrabber to bin that', true);
                    return;
                }
                const detail = data?.detail;
                if (resp.status === 409 && detail?.reason === 'watched' && watched === null) {
                    watched = await askLibraryWatchedChoice(detail, paths.length === 1);
                    if (watched === 'repair') return openLibraryTrackRepair(paths[0]);
                    if (!watched) return;
                    continue;
                }
                if (!resp.ok) {
                    showToast((typeof detail === 'string' ? detail : detail?.message) || 'Could not move that to the bin', true);
                    return;
                }
                const binned = data.binned?.length || 0;
                const failed = data.failed || [];
                if (binned) {
                    showToast(`Moved ${binned} track${binned === 1 ? '' : 's'} to the bin.${failed.length ? ` ${failed.length} could not be moved and stayed put.` : ' Restore from Manage, Bin.'}`, !!failed.length);
                } else {
                    showToast(failed[0]?.reason || 'Nothing was moved', true);
                }
                _libraryForget(new Set((data.binned || []).map(item => item.path)));
                return;
            }
        }

        // Drop binned tracks from what is on screen and from the artist counts.
        function _libraryForget(gone) {
            if (!gone.size) return;
            const artist = libraryManage.artist;
            if (artist?.tracks) {
                artist.tracks = artist.tracks.filter(t => !gone.has(t.path));
                const entry = libraryManage.artists?.find(a => a.key === artist.key);
                if (entry) entry.tracks = artist.tracks.length;
                renderLibraryArtist();
            } else {
                gone.forEach(path => _libraryList().querySelector(`.library-manage-track[data-path="${CSS.escape(path)}"]`)?.remove());
            }
        }

        function openLibraryTrackRepair(path, trigger = null) {
            const track = libraryManage.tracks.get(path) || { path, artist: '', title: path.split('/').pop() };
            if (typeof window.openLibraryRepair !== 'function') {
                showToast('Find another is still loading. Try again in a moment.', true);
                return;
            }
            stopLibraryPlayback();
            window.openLibraryRepair(track, trigger);
        }

        // After Find another swaps a file in, show the library as it now is.
        async function refreshLibraryAfterRepair() {
            const artist = libraryManage.artist;
            if (artist) return openLibraryArtist(artist.key, artist.name);
            if (libraryManage.query) return runLibrarySearch(libraryManage.query);
        }

        function askLibraryWatchedChoice(detail, single) {
            const dialog = document.getElementById('libraryBinDialog');
            document.getElementById('libraryBinRepair').hidden = !single;
            const owners = detail.owners || [];
            const names = owners.map(o => `${o.type === 'artist' ? 'the watched artist' : 'the watched playlist'} <strong>${escapeHtml(o.name || 'unnamed')}</strong>`);
            const count = new Set(owners.flatMap(o => o.paths || [])).size;
            document.getElementById('libraryBinBody').innerHTML = `
                <p>${count === 1 ? 'This track belongs' : `${count} of these tracks belong`} to ${names.join(' and ')}.
                Binned, ${count === 1 ? 'it looks' : 'they look'} missing, and the next refresh would fetch ${count === 1 ? 'it' : 'them'} again.</p>
                <p>Clearing out something you don't want? Don't fetch it again. Binning a bad copy so a fresh one arrives? Fetch it again.${single ? ' Got a live version or a remix by mistake? Find another swaps in a better copy without binning anything.' : ''}</p>`;
            return new Promise(resolve => {
                const finish = choice => { dialog.onclick = null; dialog.oncancel = null; if (dialog.open) dialog.close(); resolve(choice); };
                dialog.onclick = event => {
                    const button = event.target.closest('[data-bin-choice]');
                    if (button) finish(button.dataset.binChoice || null);
                    else if (event.target === dialog) finish(null);
                };
                dialog.oncancel = event => { event.preventDefault(); finish(null); };
                dialog.showModal();
            });
        }

        document.getElementById('libraryManageSearch')?.addEventListener('input', (() => {
            let timer = null;
            return (event) => {
                clearTimeout(timer);
                const query = event.target.value.trim();
                timer = setTimeout(() => {
                    libraryManage.query = query.length >= 2 ? query : '';
                    libraryManage.artist = null;
                    stopLibraryPlayback();
                    if (libraryManage.query) runLibrarySearch(libraryManage.query);
                    else if (libraryManage.artists) renderLibraryArtists();
                    else loadLibraryManager();
                }, 250);
            };
        })());

        _libraryList()?.addEventListener('click', (event) => {
            const target = event.target;
            const artistRow = target.closest('[data-artist-key]');
            if (artistRow) return openLibraryArtist(artistRow.dataset.artistKey, artistRow.dataset.artistName);
            if (target.closest('[data-library-back]')) {
                libraryManage.artist = null;
                stopLibraryPlayback();
                return libraryManage.query ? runLibrarySearch(libraryManage.query) : renderLibraryArtists();
            }
            const play = target.closest('[data-library-play]');
            if (play) {
                const path = play.dataset.libraryPlay;
                if (_libraryPlayingId === 'library:' + path) return stopLibraryPlayback();
                return _startLibraryStream('library:' + path, `/api/player/stream?path=${encodeURIComponent(path)}`, play);
            }
            const repair = target.closest('[data-library-repair]');
            if (repair) return openLibraryTrackRepair(repair.dataset.libraryRepair, repair);
            const one = target.closest('[data-library-bin-track]');
            if (one) {
                const row = one.closest('.library-manage-track');
                const title = row?.querySelector('.job-title')?.textContent || 'this track';
                return binLibraryPaths([one.dataset.libraryBinTrack], `"${title}"`);
            }
            const selected = target.closest('[data-library-bin-selected]');
            if (selected) {
                const section = selected.closest('.library-manage-album');
                const paths = _librarySelectedIn(section);
                const group = libraryManage.groups?.[Number(selected.dataset.libraryBinSelected)];
                return binLibraryPaths(paths, `${paths.length} track${paths.length === 1 ? '' : 's'} from ${group?.album ? `"${group.album}"` : 'Singles'}`);
            }
            const album = target.closest('[data-library-bin-album]');
            if (album) {
                const group = libraryManage.groups?.[Number(album.dataset.libraryBinAlbum)];
                // Only what is listed here goes: on a compilation, that is this
                // artist's tracks, not the album's other artists'.
                const n = group?.tracks.length || 0;
                const count = n === 1 ? 'the 1 track' : n === 2 ? 'both tracks' : `all ${n} tracks`;
                if (group) return binLibraryPaths(group.tracks.map(t => t.path),
                    `${count} of "${group.album}" listed under ${libraryManage.artist?.name || 'this artist'}`,
                    'Its cover art goes too, once no music is left in its folder.');
            }
        });

        _libraryList()?.addEventListener('change', (event) => {
            if (!event.target.classList.contains('library-manage-tick')) return;
            const section = event.target.closest('.library-manage-album');
            const count = _librarySelectedIn(section).length;
            const button = section.querySelector('[data-library-bin-selected]');
            button.disabled = !count;
            button.textContent = count ? `Bin selected (${count})` : 'Bin selected';
        });
