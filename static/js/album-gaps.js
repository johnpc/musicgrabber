        // Manage, Library, Incomplete albums: albums at least half here with tracks
        // missing, and a Fill button each. Checking only reads MusicBrainz tracklists;
        // nothing downloads until Fill is pressed, one album at a time.

        const ALBUM_GAPS_POLL_MS = 5000;
        let albumGapsTimer = null;
        let albumGapsData = null;

        function _albumGapsList() { return document.getElementById('albumGapsList'); }

        function _albumGapsOpen() {
            return !!_albumGapsList()?.offsetParent;
        }

        async function loadAlbumGaps() {
            clearTimeout(albumGapsTimer);
            const list = _albumGapsList();
            if (!list) return;
            if (!albumGapsData) list.innerHTML = '<p class="watched-empty-text">Loading&hellip;</p>';
            try {
                const resp = await apiFetch('/api/library/incomplete-albums');
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
                albumGapsData = data;
                renderAlbumGaps();
            } catch (e) {
                if (!albumGapsData) list.innerHTML = `<p class="watched-empty-text">Could not look for incomplete albums: ${escapeHtml(e.message || 'unknown error')}</p>`;
            }
            const busy = albumGapsData?.running || albumGapsData?.albums?.some(a => a.filling)
                || albumGapsData?.edition_extras?.some(a => a.filling);
            if (busy && _albumGapsOpen()) albumGapsTimer = setTimeout(() => _albumGapsOpen() && loadAlbumGaps(), ALBUM_GAPS_POLL_MS);
        }

        function _albumGapsStatus(data) {
            const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
            if (data.running) {
                return data.to_do ? `Checking your albums: ${data.done} of ${data.to_do}. Carry on elsewhere, it keeps going.` : 'Checking your albums&hellip;';
            }
            const bits = [];
            if (data.checked) bits.push(`${plural(data.albums.length, 'incomplete album')} out of ${data.checked} checked.`);
            if (data.complete_other_edition) bits.push(`${plural(data.complete_other_edition, 'album')} matched a complete smaller edition.`);
            if (data.unchecked) {
                const minutes = Math.ceil(data.unchecked / 50);
                bits.push(`${plural(data.unchecked, 'album')} still to check, about ${plural(minutes, 'minute')} or more.`);
            }
            if (data.unidentified) bits.push(`${plural(data.unidentified, 'album')} left out: MusicBrainz has no tracklist for ${data.unidentified === 1 ? 'it' : 'them'}, or the files do not say which release they are. Retag can fix that.`);
            return bits.map(escapeHtml).join(' ') || 'No albums of three tracks or more in your library yet.';
        }

        function _albumGapTracks(album) {
            return album.missing.map(t => {
                const place = `${t.discs > 1 ? `${t.disc}-` : ''}${String(t.number).padStart(2, '0')}`;
                const artist = t.artist && t.artist !== album.artist ? ` &middot; ${escapeHtml(t.artist)}` : '';
                return `<div class="job-meta">${place} ${escapeHtml(t.title)}${artist}</div>`;
            }).join('');
        }

        // No "Deluxe" or "Remaster" here: MusicBrainz often gives both editions the same name.
        function _albumGapSummary(album) {
            const size = album.complete_tracks;
            if (!size) return `${album.have} of ${album.total} tracks`;
            const extra = Math.max(0, album.have - size);
            const owned = extra ? `, plus ${extra} extra${extra === 1 ? '' : 's'}` : '';
            return `Complete album, ${size} tracks${owned}. A bigger edition has ${album.missing.length} more.`;
        }

        function renderAlbumGaps() {
            const data = albumGapsData, list = _albumGapsList();
            if (!data.index_ready) {
                list.innerHTML = '<p class="watched-empty-text">The library index is still being built. Give it a minute, or run Scan Library under Watched, Upgrades.</p>';
                return;
            }
            const open = new Set([...list.querySelectorAll('details[open]')].map(d => d.dataset.gapKey));
            const rows = (albums, extras = false) => albums.map((album, index) => {
                    const key = `${album.folder}|${album.album}`, n = album.missing.length;
                    return `
                    <div class="job-item is-static library-manage-track">
                        <div class="job-info">
                            <div class="job-title">${escapeHtml(album.album)}</div>
                            <div class="job-meta">${escapeHtml(album.artist)} &middot; ${_albumGapSummary(album)}</div>
                            <details data-gap-key="${escapeAttr(key)}"${open.has(key) ? ' open' : ''}>
                                <summary class="job-meta">${n} ${extras ? 'extras available' : 'missing'}</summary>
                                ${_albumGapTracks(album)}
                                <div class="job-meta library-manage-path">${escapeHtml(album.folder)}</div>
                            </details>
                        </div>
                        <div class="trash-actions">
                            <button type="button" class="row-action-btn is-accent" data-gap-fill="${index}"${extras ? ' data-gap-extras' : ''}${album.filling ? ' disabled' : ''}>${album.filling ? 'Filling&hellip;' : extras ? 'Fill extras' : 'Fill'}</button>
                        </div>
                    </div>`;
                }).join('');
            const extras = data.edition_extras || [];
            list.innerHTML = `
                <div class="library-manage-crumb">
                    <div class="trash-summary album-gaps-status" role="status">${_albumGapsStatus(data)}${data.error ? ` ${escapeHtml(data.error)}` : ''}</div>
                    ${data.unchecked && !data.running ? '<button type="button" class="btn accent-btn" data-gaps-check>Check albums</button>' : ''}
                </div>
                ${rows(data.albums)}
                ${extras.length ? `<h3>Complete editions with optional extras</h3>${rows(extras, true)}` : ''}`;
        }

        async function _albumGapsPost(path, body) {
            const resp = await apiFetch(path, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body || {}),
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
            return data;
        }

        _albumGapsList()?.addEventListener('click', async (event) => {
            const check = event.target.closest('[data-gaps-check]');
            const fill = event.target.closest('[data-gap-fill]');
            if (!check && !fill) return;
            (check || fill).disabled = true;
            try {
                if (check) {
                    await _albumGapsPost('/api/library/incomplete-albums/check');
                } else {
                    const extras = fill.hasAttribute('data-gap-extras');
                    const albums = extras ? albumGapsData.edition_extras : albumGapsData.albums;
                    const album = albums[Number(fill.dataset.gapFill)];
                    const { queued } = await _albumGapsPost('/api/library/incomplete-albums/fill', {
                        folder: album.folder, album: album.album, include_extras: extras,
                    });
                    showToast(`Fetching ${queued} missing track${queued === 1 ? '' : 's'} for "${album.album}"`);
                }
            } catch (e) {
                showToast(e.message || 'Could not do that', true);
            }
            loadAlbumGaps();
        });

        initPillGroup(document.getElementById('libraryViewPills'));
        document.getElementById('libraryViewPills')?.addEventListener('pillchange', (event) => {
            const panel = document.getElementById('libraryManagePanel');
            const gaps = event.detail.value === 'incomplete';
            panel.querySelectorAll('[data-library-view]').forEach(el => { el.hidden = (el.dataset.libraryView === 'incomplete') !== gaps; });
            clearTimeout(albumGapsTimer);
            if (gaps) {
                stopLibraryPlayback();
                loadAlbumGaps();
            }
        });
