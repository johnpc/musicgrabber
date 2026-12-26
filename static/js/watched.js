        // Watched tab: playlists, Upgrades, the provenance Audit, M3U files, Retag and
        // the library picker.

        const watchedRefreshPending = new Map();
        let watchedRefreshPollInterval = null;
        let watchedLoadInFlight = false;
        document.getElementById('watchedModePills')
            ?.addEventListener('pillchange', (e) => setWatchedMode(e.detail.value));
        watchedList.addEventListener('click', (e) => {
            const btn = e.target.closest('button[data-action]');
            if (!btn || !watchedList.contains(btn)) return;

            const action = btn.dataset.action;
            if (action === 'retry-missing-track') {
                retryMissingTrack(
                    btn.dataset.playlistId || '',
                    btn.dataset.artist || '',
                    btn.dataset.title || '',
                    btn.dataset.rowId || ''
                );
                return;
            }

            if (action === 'ignore-watched-track' || action === 'unignore-watched-track') {
                setWatchedTrackIgnored(
                    btn.dataset.playlistId || '',
                    btn.dataset.trackHash || '',
                    action === 'ignore-watched-track',
                    btn
                );
                return;
            }

            if (action === 'search-missing-track') {
                searchMissingTrack(
                    btn.dataset.playlistId || '',
                    btn.dataset.playlistName || '',
                    btn.dataset.artist || '',
                    btn.dataset.title || ''
                );
                return;
            }

            if (action === 'match-missing-track-library') {
                matchMissingTrackFromLibrary(
                    btn.dataset.playlistId || '',
                    btn.dataset.trackHash || '',
                    btn.dataset.artist || '',
                    btn.dataset.title || '',
                    btn.dataset.rowId || ''
                );
                return;
            }

            if (action === 'find-missing-track-versions') {
                openMissingTrackVersionsModal(
                    btn.dataset.playlistId || '',
                    btn.dataset.playlistName || '',
                    btn.dataset.artist || '',
                    btn.dataset.title || '',
                    btn.dataset.rowId || ''
                );
                return;
            }

            if (action === 'replace-watched-track') {
                replaceTrack(
                    btn.dataset.playlistId || '',
                    btn.dataset.playlistName || '',
                    btn.dataset.artist || '',
                    btn.dataset.title || '',
                    btn.dataset.trackHash || '',
                    btn.dataset.rowId || ''
                );
                return;
            }

            if (action === 'play-watched-playlist') {
                openPlayer(btn.dataset.path || '');
                return;
            }

            if (action === 'refresh-watched-playlist') {
                refreshWatchedPlaylist(btn.dataset.playlistId || '');
                return;
            }

            if (action === 'toggle-missing-tracks') {
                toggleMissingTracks(btn.dataset.playlistId || '');
                return;
            }

            if (action === 'toggle-watched-playlist') {
                toggleWatchedPlaylist(
                    btn.dataset.playlistId || '',
                    btn.dataset.enabled === 'true' ? 'false' : 'true'
                );
                return;
            }

            if (action === 'toggle-playlist-track-list') {
                toggleTrackList(
                    btn.dataset.playlistId || '',
                    btn.dataset.playlistName || ''
                );
                return;
            }

            if (action === 'rename-watched-playlist') {
                renameWatchedPlaylist(
                    btn.dataset.playlistId || '',
                    btn.dataset.playlistName || '',
                    btn.dataset.customName || ''
                );
                return;
            }

            if (action === 'copy-watched-playlist-url') {
                copyWatchedPlaylistUrl(btn.dataset.url || '');
                return;
            }

            if (action === 'delete-watched-playlist') {
                deleteWatchedPlaylist(
                    btn.dataset.playlistId || '',
                    btn.dataset.playlistName || ''
                );
            }
        });
        // =============================================================================
        // Watched Playlists
        // =============================================================================

        // A re-render replaces the list's innerHTML, which would slam every open
        // Missing/Tracks panel shut and put "Loading..." back. Lift the open ones out
        // first and drop the same DOM nodes back over their fresh placeholders, so
        // content, button states, and any fetch still in flight (it holds the node)
        // all carry on as if nothing happened.
        function liftOpenPanels(listEl) {
            const open = [];
            listEl.querySelectorAll('.watched-card-expanded, .watched-singles-start').forEach(el => {
                if (el.id && el.style.display !== 'none') open.push(el);
            });
            return open;
        }

        function dropOpenPanelsBack(open) {
            for (const el of open) {
                const fresh = document.getElementById(el.id);
                if (fresh && fresh !== el) fresh.replaceWith(el);
            }
        }

        async function loadWatchedPlaylists(showLoading = true) {
            if (watchedLoadInFlight) return;
            watchedLoadInFlight = true;
            if (showLoading) {
                watchedList.innerHTML = '<div class="loading"><div class="spinner"></div></div>';
            }

            try {
                // Fetch schedule info and playlists in parallel
                const [scheduleRes, playlistsRes] = await Promise.all([
                    apiFetch('/api/watched-playlists/schedule'),
                    apiFetch('/api/watched-playlists')
                ]);

                // Update schedule info
                if (scheduleRes.ok) {
                    const schedule = await scheduleRes.json();
                    if (schedule.enabled) {
                        const hours = schedule.check_interval_hours;
                        let intervalText = `${hours} hours`;
                        if (hours === 24) intervalText = 'daily';
                        else if (hours === 168) intervalText = 'weekly';
                        else if (hours >= 720) intervalText = 'monthly';
                        watchedScheduleInfo.textContent = `Automatic checks follow each playlist's own interval. The global ${intervalText} setting is only the maximum time between scheduler sweeps.`;
                    } else {
                        watchedScheduleInfo.textContent = 'Automatic checks disabled. Use "Check All Now" or set WATCHED_PLAYLIST_CHECK_HOURS.';
                    }
                }

                if (!playlistsRes.ok) throw new Error('Failed to load watched playlists');

                const data = await playlistsRes.json();
                renderWatchedPlaylists(data.playlists);
                populateSourceChips();
            } catch (error) {
                if (showLoading) {
                    watchedList.innerHTML = `
                        <div class="empty-state">
                            <p class="tone-bad">Failed to load watched playlists</p>
                        </div>
                    `;
                }
            } finally {
                watchedLoadInFlight = false;
            }
        }

        function renderWatchedPlaylists(playlists) {
            if (!playlists || playlists.length === 0) {
                if (watchedRefreshPollInterval) {
                    clearInterval(watchedRefreshPollInterval);
                    watchedRefreshPollInterval = null;
                }
                watchedList.innerHTML = `
                    <div class="empty-state">
                        <div class="empty-state-icon"><i class="fa-solid fa-eye"></i></div>
                        <p>No watched playlists yet</p>
                        <p class="empty-state-hint">Add a Spotify or YouTube playlist above</p>
                    </div>
                `;
                return;
            }

            const openPanels = liftOpenPanels(watchedList);
            const scrollY = window.scrollY;
            watchedList.innerHTML = playlists.map(p => {
                const refreshState = p.refresh_state || 'idle';
                const localRefresh = watchedRefreshPending.get(p.id);
                const isRefreshing = refreshState === 'running' || !!localRefresh;
                const refreshStage = (refreshState === 'running' ? p.refresh_stage : null) || (localRefresh ? localRefresh.stage : null);
                const refreshStartedAt = (refreshState === 'running' ? p.refresh_started_at : null)
                    || (localRefresh ? localRefresh.startedAt : null);
                const platformIcons = {
                    spotify: '<i class="fa-brands fa-spotify" title="Spotify"></i>',
                    youtube: '<i class="fa-brands fa-youtube" title="YouTube"></i>',
                    apple: '<i class="fa-brands fa-apple" title="Apple Music"></i>',
                    amazon: '<i class="fa-brands fa-amazon" title="Amazon Music"></i>',
                    listenbrainz: '<img src="/static/images/ListenBrainzLogo.svg" title="ListenBrainz" class="source-logo">',
                    soundcloud: '<i class="fa-brands fa-soundcloud" title="SoundCloud"></i>',
                    tidal: '<img src="/static/images/tidal-round-black-icon.svg" title="Tidal" class="source-logo">',
                    monochrome: '<span title="Monochrome" class="source-text-logo">MONO</span>',
                    beatport: '<img src="/static/images/BeatPortLogo.svg" title="Beatport" class="source-logo">',
                    officialcharts: '<i class="fa-solid fa-ranking-star" title="UK Official Charts"></i>',
                    qobuz: '<span title="Qobuz" class="source-text-logo">QOBUZ</span>',
                    rss: '<i class="fa-solid fa-rss" title="Feed"></i>',
                    telegram: '<i class="fa-brands fa-telegram" title="Telegram"></i>'
                };
                const platformIcon = platformIcons[p.platform] || '<i class="fa-solid fa-list"></i>';
                const lastChecked = p.last_checked ? formatTimeAgo(p.last_checked) : 'Never';
                const lastCheckedExact = p.last_checked ? formatTimeExact(p.last_checked) : '';
                const statusColor = p.enabled ? 'var(--accent)' : 'var(--text-secondary)';
                const intervalText = p.refresh_interval_hours >= 720 ? 'monthly' :
                                     p.refresh_interval_hours === 168 ? 'weekly' :
                                     p.refresh_interval_hours === 24 ? 'daily' :
                                     p.refresh_interval_hours === 12 ? 'every 12h' :
                                     p.refresh_interval_hours === 6 ? 'every 6h' :
                                     p.refresh_interval_hours === 1 ? 'hourly' :
                                     p.refresh_interval_hours === 0.5 ? 'every 30min' :
                                     `every ${p.refresh_interval_hours}h`;
                const refreshLabel = isRefreshing
                    ? formatRefreshStage(refreshStage, refreshStartedAt, p.platform)
                    : '';
                // Tracks that have left the upstream playlist. Mirror mode has stopped
                // listing them, append mode is keeping them on purpose; either way they
                // are not part of "how big is this playlist", which is what the first
                // two figures answer.
                const departedCount = p.departed_count || 0;
                const departedText = departedCount
                    ? ` &middot; ${departedCount} ${p.sync_mode === 'mirror' ? 'no longer upstream' : 'kept from earlier'}`
                    : '';

                return `
                    <div class="watched-card">
                        <div class="watched-card-header">
                            <span>${platformIcon}</span>
                            <span class="watched-card-name"${p.custom_name ? ` title="Originally ${escapeAttr(p.name)}"` : ''}>${escapeHtml(p.custom_name || p.name)}</span>
                            ${isRefreshing ? `<span class="watched-card-refreshing"><span class="watched-refresh-spinner"></span>${escapeHtml(refreshLabel)}</span>` : ''}
                            ${!p.enabled ? '<span class="watched-card-paused">Paused</span>' : ''}
                        </div>
                        <div class="watched-card-meta">
                            ${p.tracked_count} tracks · ${p.downloaded_count || 0} downloaded${departedText} · ${intervalText} · Last checked: <span title="${escapeAttr(lastCheckedExact)}">${escapeHtml(lastChecked)}</span>
                        </div>
                        ${refreshState === 'error' && p.refresh_error && !isRefreshing ? `
                        <div class="watched-card-refresh-error">
                            <i class="fa-solid fa-circle-exclamation"></i>
                            <span>${escapeHtml(p.refresh_error)}</span>
                        </div>` : ''}
                        <div class="watched-card-settings">
                            <label class="watched-card-toggle" title="Choose whether new tracks keep their source format or are converted">
                                ${conversionChoiceLabel(p.convert_audio)}
                                <div class="toggle-switch">
                                    <input type="checkbox" ${p.convert_audio ? 'checked' : ''} ${uiAction('updateWatchedPlaylistConversion', [p.id], 'change')}>
                                    <span class="toggle-slider"></span>
                                </div>
                            </label>
                            <label class="watched-card-toggle" title="Generate and update a .m3u playlist file as tracks are downloaded. Switching this off stops MusicGrabber updating it; any .m3u already written stays where it is, for you to keep or delete. With auto-album routing on, the M3U is also what lets tracks go off to their album folders: without one they stay in the playlist folder.">
                                M3U
                                <div class="toggle-switch">
                                    <input type="checkbox" ${p.make_m3u ? 'checked' : ''} ${uiAction('updateWatchedPlaylistM3u', [p.id], 'change')}>
                                    <span class="toggle-slider"></span>
                                </div>
                            </label>
                            ${serverConfig.playlists_subdir ? `
                            <label class="watched-card-toggle" title="Save downloaded tracks to the Playlists folder instead of Singles">
                                Playlists folder
                                <div class="toggle-switch">
                                    <input type="checkbox" ${p.use_playlists_dir ? 'checked' : ''} ${uiAction('updateWatchedPlaylistUsePlaylists', [p.id], 'change')}>
                                    <span class="toggle-slider"></span>
                                </div>
                            </label>` : ''}
                            ${p.append_only ? `
                            <span class="watched-card-toggle" title="A feed drops old episodes as new ones arrive, so it is always Append: Mirror would drop their songs from the M3U too.">
                                Sync: Append
                            </span>` : `
                            <label class="watched-card-toggle" title="Append: M3U grows as new tracks arrive. Mirror: M3U stays in sync with upstream - removed tracks drop out (audio files kept).">
                                Sync
                                <select ${uiAction('updateWatchedPlaylistSyncMode', [p.id], 'change')} class="watched-card-select">
                                    <option value="append" ${(p.sync_mode || 'append') === 'append' ? 'selected' : ''}>Append</option>
                                    <option value="mirror" ${p.sync_mode === 'mirror' ? 'selected' : ''}>Mirror</option>
                                </select>
                            </label>
                            <label class="watched-card-toggle" id="watchedAutoOrphans-${escapeAttr(p.id)}" ${p.sync_mode === 'mirror' ? '' : 'hidden'} title="After each complete refresh, move the files of tracks that left the upstream playlist into Singles. Only for playlists filed in their own folder. A file another playlist, watched artist, or M3U still uses stays put, and nothing in Singles is ever overwritten.">
                                Move departed to Singles
                                <div class="toggle-switch">
                                    <input type="checkbox" ${p.auto_move_orphans ? 'checked' : ''} ${uiAction('updateWatchedPlaylistAutoOrphans', [p.id], 'change')}>
                                    <span class="toggle-slider"></span>
                                </div>
                            </label>`}
                            <label class="watched-card-toggle" title="Choose whether this playlist inherits the global missing-file policy, re-downloads vanished files, or leaves downloads alone after an external organiser moves them.">
                                Missing files
                                <select ${uiAction('updateWatchedPlaylistRedownloadMissing', [p.id], 'change')} class="watched-card-select">
                                    <option value="inherit" ${p.redownload_missing_files == null ? 'selected' : ''}>Global setting</option>
                                    <option value="true" ${p.redownload_missing_files === 1 || p.redownload_missing_files === true ? 'selected' : ''}>Re-download</option>
                                    <option value="false" ${p.redownload_missing_files === 0 || p.redownload_missing_files === false ? 'selected' : ''}>Leave alone</option>
                                </select>
                            </label>
                            <label class="watched-card-toggle" title="Which search sources to use when downloading new tracks for this playlist. Deselect all to search everything.">
                                Sources
                                <div class="watched-sources-chips" data-playlist-id="${p.id}" data-preferred="${escapeAttr(p.preferred_sources || 'all')}">
                                    ${renderSourceChips(p.id, p.preferred_sources || 'all')}
                                </div>
                            </label>
                            <label class="watched-card-toggle" title="Break ties in favour of this source within the same quality tier. Allowed lossless results still come before lossy ones.">
                                Preferred
                                <select ${uiAction('updateWatchedPlaylistPrioritySource', [p.id], 'change')} class="watched-card-select" data-priority-source="${escapeAttr(p.priority_source || '')}">
                                    ${renderPrioritySourceOptions(p.priority_source || '')}
                                </select>
                            </label>
                        </div>
                        ${p.unresolved_tracks > 0 ? `
                        <div class="watched-card-stale-warning">
                            <i class="fa-solid fa-circle-info"></i>
                            <span><strong>${p.unresolved_tracks} downloaded track${p.unresolved_tracks === 1 ? '' : 's'}</strong> can no longer be found on disk. This playlist's missing-file policy is leaving them alone rather than fetching duplicates, so they will not appear in the M3U. They are listed under Missing: if another tool has moved or renamed them, From Library points the playlist at their new home; if you deleted them on purpose, Retry fetches one back.</span>
                        </div>` : ''}
                        ${p.stale_navidrome_paths > 0 ? `
                        <div class="watched-card-stale-warning">
                            <i class="fa-solid fa-triangle-exclamation"></i>
                            <span><strong>${p.stale_navidrome_paths} track${p.stale_navidrome_paths === 1 ? '' : 's'}</strong> in the M3U point to files that no longer exist on disk but are still in Navidrome's database. To fix: open Navidrome, go to <strong>Settings &gt; Missing Files</strong>, select all, and click <strong>Remove from Database</strong>. Then trigger a library scan and refresh this playlist.</span>
                        </div>` : ''}
                        <div class="watched-card-actions">
                            ${p.m3u_file ? `<button type="button"
                                data-action="play-watched-playlist"
                                data-path="${escapeAttr(p.m3u_file)}"
                                class="watched-action-btn watched-action-play" title="Play this playlist in the player"><i class="fa-solid fa-play"></i> Play</button>` : ''}
                            <button type="button"
                                data-action="refresh-watched-playlist"
                                data-playlist-id="${escapeAttr(p.id)}"
                                class="watched-action-btn" title="${isRefreshing ? `Refresh in progress: ${escapeAttr(refreshLabel)}` : 'Check for new tracks now'}" ${isRefreshing ? 'disabled' : ''}>${isRefreshing ? 'Checking...' : 'Refresh'}</button>
                            <button type="button"
                                data-action="toggle-missing-tracks"
                                data-playlist-id="${escapeAttr(p.id)}"
                                class="watched-action-btn" title="Show tracks that failed to download, or whose file has gone">Missing</button>
                            <button type="button"
                                data-action="toggle-playlist-track-list"
                                data-playlist-id="${escapeAttr(p.id)}"
                                data-playlist-name="${escapeAttr(p.custom_name || p.name)}"
                                class="watched-action-btn" title="Show all tracks and their download status">Tracks</button>
                            <button type="button"
                                data-action="rename-watched-playlist"
                                data-playlist-id="${escapeAttr(p.id)}"
                                data-playlist-name="${escapeAttr(p.name)}"
                                data-custom-name="${escapeAttr(p.custom_name || '')}"
                                class="watched-action-btn" title="Give this playlist a name of your own. Its M3U takes the new name; its folder keeps the original">Rename</button>
                            <button type="button"
                                data-action="copy-watched-playlist-url"
                                data-url="${escapeAttr(p.url)}"
                                class="watched-action-btn" title="Copy playlist URL">Copy URL</button>
                            <button type="button"
                                data-action="toggle-watched-playlist"
                                data-playlist-id="${escapeAttr(p.id)}"
                                data-enabled="${p.enabled ? 'true' : 'false'}"
                                class="watched-action-btn watched-action-pause">${p.enabled ? 'Pause' : 'Resume'}</button>
                            <button type="button"
                                data-action="delete-watched-playlist"
                                data-playlist-id="${escapeAttr(p.id)}"
                                data-playlist-name="${escapeAttr(p.custom_name || p.name)}"
                                class="watched-action-btn watched-action-delete">Delete</button>
                        </div>
                        <div id="missing-${p.id}" class="watched-card-expanded" style="display: none;">Loading...</div>
                        <div id="tracks-${p.id}" class="watched-card-expanded" style="display: none;">Loading...</div>
                    </div>
                `;
            }).join('');
            dropOpenPanelsBack(openPanels);
            if (window.scrollY !== scrollY) window.scrollTo(0, scrollY);

            const anyRunning = playlists.some(p => p.refresh_state === 'running') || watchedRefreshPending.size > 0;
            if (currentTab === 'watched' && anyRunning && !watchedRefreshPollInterval) {
                watchedRefreshPollInterval = setInterval(() => {
                    loadWatchedPlaylists(false);
                }, 2000);
            } else if ((!anyRunning || currentTab !== 'watched') && watchedRefreshPollInterval) {
                clearInterval(watchedRefreshPollInterval);
                watchedRefreshPollInterval = null;
            }
        }

        function formatRefreshStage(stage, startedAt = null, platform = null) {
            const labels = {
                starting: 'Starting...',
                fetching: 'Fetching playlist...',
                diffing: 'Comparing tracks...',
                queueing: 'Queueing downloads...',
                finalizing: 'Finalizing...',
                rebuilding_m3u: 'Rebuilding M3U...',
                moving_orphans: 'Moving departed tracks...',
                done: 'Done',
                failed: 'Failed'
            };
            const base = !stage ? 'Checking...' : (labels[stage] || stage.replace(/_/g, ' '));

            if (!startedAt) return base;
            const normalized = /Z$|[+-]\d{2}:\d{2}$/.test(startedAt) ? startedAt : `${String(startedAt).replace(' ', 'T')}Z`;
            const startedMs = new Date(normalized).getTime();
            if (Number.isNaN(startedMs)) return base;
            const elapsedSec = Math.max(0, Math.floor((Date.now() - startedMs) / 1000));
            const mins = Math.floor(elapsedSec / 60);
            const secs = elapsedSec % 60;
            const elapsedText = mins > 0 ? `${mins}m ${String(secs).padStart(2, '0')}s` : `${secs}s`;

            if (stage === 'fetching' && platform === 'spotify' && elapsedSec >= 90) {
                return `${base} ${elapsedText} (large playlists can take a few minutes)`;
            }
            return `${base} ${elapsedText}`;
        }

        function formatTimeAgo(isoString) {
            if (!isoString) return '';
            const date = parseServerDate(isoString);
            if (Number.isNaN(date.getTime())) return '';
            const seconds = Math.max(0, Math.floor((Date.now() - date.getTime()) / 1000));
            if (seconds < 60) return 'just now';
            if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
            if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
            if (seconds < 604800) return `${Math.floor(seconds / 86400)}d ago`;
            return formatDateYmd(isoString);
        }

        function formatTimeExact(isoString) {
            if (!isoString) return '';
            const date = parseServerDate(isoString);
            return Number.isNaN(date.getTime()) ? '' : date.toLocaleString();
        }

        async function addWatchedPlaylist() {
            const url = watchedUrlInput.value.trim();
            if (!url) {
                watchedError.textContent = 'Please enter a playlist URL';
                watchedError.style.display = 'block';
                return;
            }

            // Detect platform so we can show helpful hints (e.g. Spotify large playlist warning)
            let platform = null;
            if (url.includes('spotify.com')) platform = 'spotify';
            else if (url.includes('youtube.com') || url.includes('youtu.be')) platform = 'youtube';
            else if (url.includes('music.apple.com')) platform = 'apple';
            else if (url.includes('amazon.') || url.includes('music.amazon')) platform = 'amazon';

            watchedError.style.display = 'none';
            addWatchedBtn.disabled = true;
            addWatchedBtn.textContent = 'Watch';

            const statusEl = document.getElementById('watchedAddStatus');
            const startedAt = new Date().toISOString();
            let timerInterval = null;

            function updateStatus(stage) {
                statusEl.innerHTML = `<span class="watched-card-refreshing"><span class="watched-refresh-spinner"></span>${escapeHtml(formatRefreshStage(stage, startedAt, platform))}</span>`;
                statusEl.style.display = 'block';
            }

            // Tick the elapsed timer every second while in-flight
            updateStatus('fetching');
            timerInterval = setInterval(() => updateStatus('fetching'), 1000);

            try {
                const response = await apiFetch('/api/watched-playlists', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        url: url,
                        refresh_interval_hours: parseFloat(watchedIntervalSelect.value),
                        convert_audio: watchedConvertAudio ? watchedConvertAudio.checked : convertAudioCheckbox.checked,
                        make_m3u: document.getElementById('watchedMakeM3u') ? document.getElementById('watchedMakeM3u').checked : false,
                        use_playlists_dir: document.getElementById('watchedUsePlaylistsDir') ? document.getElementById('watchedUsePlaylistsDir').checked : false,
                        sync_mode: document.getElementById('watchedSyncModeSelect') ? document.getElementById('watchedSyncModeSelect').value : 'append',
                        preferred_sources: getWatchedPreferredSources(),
                        priority_source: (document.getElementById('watchedPrioritySource')?.value || '') || null,
                        custom_subdir: (document.getElementById('watchedCustomSubdir')?.value || '').trim() || null
                    })
                });

                if (!response.ok) {
                    const ct = response.headers.get('content-type') || '';
                    if (ct.includes('application/json')) {
                        const error = await response.json();
                        if (error.detail === 'spotify_cookies_expired') {
                            throw new Error('Spotify cookies have expired. Go to Settings to update them.');
                        }
                        throw new Error(error.detail || 'Failed to add playlist');
                    }
                    const text = (await response.text()).slice(0, 200);
                    throw new Error(`Server error ${response.status}: ${text || response.statusText}`);
                }

                const data = await response.json();
                if (data.warning) {
                    watchedError.textContent = `Warning: ${data.warning}`;
                    watchedError.style.color = 'var(--warning, #f59e0b)';
                    watchedError.style.display = 'block';
                    showToast(`Now watching "${data.name}" (${data.track_count} tracks, truncated)`, true);
                } else {
                    showToast(`Now watching "${data.name}" (${data.track_count} tracks)`);
                }
                watchedUrlInput.value = '';
                const customSubdirInput = document.getElementById('watchedCustomSubdir');
                if (customSubdirInput) { customSubdirInput.value = ''; clearWatchedCustomSubdir(); }
                loadWatchedPlaylists();
            } catch (error) {
                watchedError.textContent = error.message;
                watchedError.style.color = 'var(--error)';
                watchedError.style.display = 'block';
            } finally {
                clearInterval(timerInterval);
                statusEl.style.display = 'none';
                addWatchedBtn.disabled = false;
                addWatchedBtn.textContent = 'Watch';
            }
        }

        // The easy adds under the link box: open one (or close it), and shut the others.
        function toggleQuickAdd(rowId, open) {
            document.querySelectorAll('.quick-add-row [aria-controls]').forEach(button => {
                const row = document.getElementById(button.getAttribute('aria-controls'));
                const show = row.id === rowId && (open ?? row.hidden);
                row.hidden = !show;
                button.setAttribute('aria-expanded', String(show));
            });
            if (document.getElementById(rowId).hidden) return;
            if (rowId === 'lbRow') document.getElementById('lbUsernameInput').focus();
            if (rowId === 'telegramRow') loadTelegramChannels();
        }

        // A chart changes every week, so its playlist mirrors it: the settings
        // change in the form where they can be seen, then it is watched as if
        // the link had been pasted.
        function watchChartPreset(url) {
            if (addWatchedBtn.disabled) return;
            watchedUrlInput.value = url;
            const syncMode = document.getElementById('watchedSyncModeSelect');
            if (syncMode) syncMode.value = 'mirror';
            const makeM3u = document.getElementById('watchedMakeM3u');
            if (makeM3u) makeM3u.checked = true;
            addWatchedPlaylist();
        }

        // Telegram channels, read through the account an administrator connected in Settings.
        async function telegramJson(path) {
            const response = await apiFetch('/api/telegram' + path);
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Telegram did not answer. Try again.');
            return data;
        }

        async function loadTelegramChannels() {
            const hint = document.getElementById('telegramRowHint');
            const pick = document.getElementById('telegramPickRow');
            const connect = document.getElementById('telegramConnectBtn');
            pick.hidden = connect.hidden = true;
            hint.textContent = 'Asking Telegram for your channels...';
            try {
                if ((await telegramJson('/connection')).status !== 'connected') {
                    hint.textContent = 'Connect a Telegram account in Settings first; its channels then appear here.';
                    connect.hidden = false;
                    return;
                }
                const { channels } = await telegramJson('/channels');
                if (!channels.length) {
                    hint.textContent = 'No channels found. Join one in Telegram with the connected account, then open this again.';
                    return;
                }
                document.getElementById('telegramChannelPicker')
                    .replaceChildren(...channels.map(channel => new Option(channel.title, channel.id)));
                hint.textContent = 'Songs you do not already own go straight into your library, so start small if the channel is new to you. New posts are added as they appear.';
                pick.hidden = false;
            } catch (error) {
                hint.textContent = error.message;
                connect.hidden = false;
            }
        }

        function goToTelegramSettings() {
            document.querySelector('.tab[data-tab="settings"]')?.click();
            document.querySelector('#settingsModePills [data-value="connections"]')?.click();
            document.getElementById('telegramConnection').scrollIntoView({ block: 'center' });
        }

        async function watchTelegramChannel() {
            const channel = document.getElementById('telegramChannelPicker').value;
            const lookback = document.getElementById('telegramLookback');
            const button = document.getElementById('telegramWatchBtn');
            if (!channel || !lookback.reportValidity() || addWatchedBtn.disabled) return;
            button.disabled = true;
            try {
                const { url } = await telegramJson(`/channels/${encodeURIComponent(channel)}/link?last=${lookback.value}`);
                watchedUrlInput.value = url;
                // A channel only ever grows; the server insists on it too.
                document.getElementById('watchedSyncModeSelect').value = 'append';
                await addWatchedPlaylist();
            } catch (error) {
                watchedError.textContent = error.message;
                watchedError.style.color = 'var(--error)';
                watchedError.style.display = 'block';
            } finally {
                button.disabled = false;
            }
        }

        // ---------------------------------------------------------------
        // Orphaned playlist tracks (mirror-mode leftovers)
        // ---------------------------------------------------------------
        async function findPlaylistOrphans() {
            const btn = document.getElementById('findOrphansBtn');
            const panel = document.getElementById('orphansResult');
            btn.disabled = true;
            btn.textContent = 'Scanning...';
            try {
                const response = await apiFetch('/api/watched-playlists/orphans');
                if (!response.ok) throw new Error('Scan failed');
                const data = await response.json();
                renderOrphans(data.orphans || []);
            } catch (e) {
                panel.style.display = 'block';
                panel.innerHTML = `<div class="form-error">Orphan scan failed: ${escapeHtml(e.message)}</div>`;
            } finally {
                btn.disabled = false;
                btn.textContent = 'Find Orphans';
            }
        }

        function renderOrphans(orphans) {
            const panel = document.getElementById('orphansResult');
            panel.style.display = 'block';
            if (!orphans.length) {
                panel.innerHTML = '<p class="watched-panel-text orphans-empty">No orphans found. Every file in your playlist folders is claimed by a playlist, as it should be.</p>';
                return;
            }
            const rows = orphans.map(o => `
                <div class="orphan-row" data-file="${escapeAttr(o.file)}">
                    <div class="orphan-info">
                        <div class="orphan-name" title="${escapeAttr(o.file)}">${escapeHtml(o.name)}</div>
                        <div class="orphan-meta">${escapeHtml(o.playlist)}${o.size_mb ? ` &middot; ${o.size_mb} MB` : ''}</div>
                    </div>
                    <button class="btn" data-ui-click="moveOrphan">Move to Singles</button>
                </div>`).join('');
            panel.innerHTML = `
                <div class="orphans-header">
                    <strong>${orphans.length} orphaned track${orphans.length === 1 ? '' : 's'}</strong>
                    <button class="btn btn-primary" data-ui-click="moveAllOrphans">Move All to Singles</button>
                </div>
                ${rows}`;
        }

        async function moveOrphans(files) {
            if (!files.length) return;
            try {
                const response = await apiFetch('/api/watched-playlists/orphans/move', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ files })
                });
                if (!response.ok) throw new Error('Move failed');
                const data = await response.json();
                const bits = [];
                if (data.moved.length) bits.push(`${data.moved.length} moved`);
                if (data.skipped.length) bits.push(`${data.skipped.length} skipped`);
                if (data.errors.length) bits.push(`${data.errors.length} failed`);
                showToast(`Orphans: ${bits.join(', ') || 'nothing to do'}`);
                findPlaylistOrphans(); // rescan so the list reflects reality
            } catch (e) {
                showToast(`Orphan move failed: ${e.message}`);
            }
        }

        async function addListenBrainzPlaylists() {
            const username = document.getElementById('lbUsernameInput').value.trim();
            if (!username) {
                watchedError.textContent = 'Please enter a ListenBrainz username';
                watchedError.style.display = 'block';
                return;
            }

            watchedError.style.display = 'none';
            const btn = document.getElementById('addLbBtn');
            btn.disabled = true;
            btn.textContent = 'Add';

            const statusEl = document.getElementById('watchedAddStatus');
            const startedAt = new Date().toISOString();
            let timerInterval = null;

            function updateStatus(stage) {
                statusEl.innerHTML = `<span class="watched-card-refreshing"><span class="watched-refresh-spinner"></span>${escapeHtml(formatRefreshStage(stage, startedAt, 'listenbrainz'))}</span>`;
                statusEl.style.display = 'block';
            }

            updateStatus('fetching');
            timerInterval = setInterval(() => updateStatus('fetching'), 1000);

            try {
                const response = await apiFetch('/api/watched-playlists', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        url: username,
                        refresh_interval_hours: parseFloat(watchedIntervalSelect.value),
                        convert_audio: watchedConvertAudio ? watchedConvertAudio.checked : convertAudioCheckbox.checked,
                        make_m3u: document.getElementById('watchedMakeM3u') ? document.getElementById('watchedMakeM3u').checked : false,
                        use_playlists_dir: document.getElementById('watchedUsePlaylistsDir') ? document.getElementById('watchedUsePlaylistsDir').checked : false,
                        sync_mode: 'mirror',
                        custom_subdir: (document.getElementById('watchedCustomSubdir')?.value || '').trim() || null
                    })
                });

                if (!response.ok) {
                    const ct = response.headers.get('content-type') || '';
                    if (ct.includes('application/json')) {
                        const error = await response.json();
                        throw new Error(error.detail || 'Failed to add ListenBrainz playlists');
                    }
                    const text = (await response.text()).slice(0, 200);
                    throw new Error(`Server error ${response.status}: ${text || response.statusText}`);
                }

                const data = await response.json();
                showToast(`Added ${data.created} ListenBrainz playlist(s)` + (data.skipped ? ` (${data.skipped} already watched)` : ''));
                document.getElementById('lbUsernameInput').value = '';
                toggleQuickAdd('lbRow', false);
                loadWatchedPlaylists();
            } catch (error) {
                watchedError.textContent = error.message;
                watchedError.style.display = 'block';
            } finally {
                clearInterval(timerInterval);
                statusEl.style.display = 'none';
                btn.disabled = false;
                btn.textContent = 'Add';
            }
        }

        async function refreshWatchedPlaylist(playlistId) {
            if (watchedRefreshPending.has(playlistId)) return;
            watchedRefreshPending.set(playlistId, { stage: 'starting', startedAt: new Date().toISOString() });
            loadWatchedPlaylists(false);
            try {
                showToast('Checking for new tracks...');
                const response = await apiFetch(`/api/watched-playlists/${playlistId}/refresh`, {
                    method: 'POST'
                });

                if (!response.ok) throw new Error('Refresh failed');

                const data = await response.json();
                if (data.already_running) {
                    showToast('Refresh already in progress');
                } else if (data.error) {
                    showToast(`Error: ${data.error}`, true);
                } else if (data.warning) {
                    showToast(data.warning, true);
                } else {
                    const newCount = data.new_tracks || 0;
                    const missingCount = data.missing_tracks || 0;
                    if (newCount > 0 || missingCount > 0) {
                        const parts = [];
                        if (newCount > 0) parts.push(`${newCount} new`);
                        if (missingCount > 0) parts.push(`${missingCount} missing`);
                        showToast(`Found ${parts.join(' + ')} tracks, queued ${data.queued} for download`);
                    } else {
                        showToast('No new tracks found');
                    }
                }
            } catch (error) {
                showToast('Failed to refresh playlist', true);
            } finally {
                watchedRefreshPending.delete(playlistId);
                loadWatchedPlaylists();
            }
        }

        async function copyWatchedPlaylistUrl(url) {
            try {
                if (navigator.clipboard && window.isSecureContext) {
                    await navigator.clipboard.writeText(url);
                } else {
                    const tempInput = document.createElement('input');
                    tempInput.value = url;
                    document.body.appendChild(tempInput);
                    tempInput.select();
                    document.execCommand('copy');
                    document.body.removeChild(tempInput);
                }
                showToast('Playlist URL copied');
            } catch (error) {
                showToast('Failed to copy playlist URL', true);
            }
        }

        async function toggleWatchedPlaylist(playlistId, enabled) {
            const isEnabled = enabled === true || enabled === 'true';
            try {
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enabled: isEnabled })
                });

                if (!response.ok) throw new Error('Update failed');

                loadWatchedPlaylists();
                showToast(isEnabled ? 'Playlist watching resumed' : 'Playlist watching paused');
            } catch (error) {
                showToast('Failed to update playlist', true);
            }
        }

        async function updateWatchedPlaylistConversion(playlistId, convertAudio) {
            try {
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ convert_audio: convertAudio })
                });

                if (!response.ok) throw new Error('Update failed');

                showToast(conversionChoiceLabel(convertAudio));
            } catch (error) {
                showToast('Failed to update format setting', true);
                loadWatchedPlaylists();
            }
        }

        async function updateWatchedPlaylistM3u(playlistId, makeM3u) {
            try {
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ make_m3u: makeM3u })
                });

                if (!response.ok) throw new Error('Update failed');

                showToast(makeM3u ? 'M3U generation enabled' : 'M3U generation disabled');
            } catch (error) {
                showToast('Failed to update M3U setting', true);
                loadWatchedPlaylists();
            }
        }

        async function updateWatchedPlaylistAutoOrphans(playlistId, autoMove) {
            try {
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ auto_move_orphans: autoMove })
                });

                if (!response.ok) throw new Error('Update failed');

                showToast(autoMove ? 'Departed tracks will move to Singles after each refresh' : 'Departed tracks will stay in the playlist folder');
            } catch (error) {
                showToast('Failed to update the departed-tracks setting', true);
                loadWatchedPlaylists();
            }
        }

        async function updateWatchedPlaylistUsePlaylists(playlistId, usePlaylists) {
            try {
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ use_playlists_dir: usePlaylists })
                });

                if (!response.ok) throw new Error('Update failed');

                showToast(usePlaylists ? 'Downloads going to Playlists folder' : 'Downloads going to Singles folder');
            } catch (error) {
                showToast('Failed to update Playlists folder setting', true);
                loadWatchedPlaylists();
            }
        }

        async function updateWatchedPlaylistRedownloadMissing(playlistId, value) {
            const setting = value === 'inherit' ? null : value === 'true';
            try {
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ redownload_missing_files: setting })
                });
                if (!response.ok) throw new Error('Update failed');
                showToast(value === 'inherit'
                    ? 'Missing files now follow the global setting'
                    : setting ? 'Missing files will be re-downloaded' : 'Missing files will be left alone');
                loadWatchedPlaylists(false);
            } catch (error) {
                showToast('Failed to update missing-file setting', true);
                loadWatchedPlaylists();
            }
        }

        // Downloaded once, file since vanished; listed under Missing, where it can be relinked.
        const FILE_GONE_CHIP = '<span class="track-status-chip track-status-fail" title="Downloaded once, but the file can no longer be found. Relink or retry it from Missing.">not on disk</span>';

        async function toggleMissingTracks(playlistId) {
            const panel = document.getElementById(`missing-${playlistId}`);
            if (!panel) return;

            if (panel.style.display !== 'none') {
                panel.style.display = 'none';
                return;
            }

            panel.style.display = 'block';
            panel.textContent = 'Loading...';

            try {
                const resp = await apiFetch(`/api/watched-playlists/${playlistId}/missing`);
                if (!resp.ok) throw new Error('Failed to fetch');
                const data = await resp.json();

                if (!data.count) {
                    panel.textContent = 'No missing tracks - everything downloaded successfully.';
                    return;
                }

                const rows = data.missing.map((t, i) => {
                    const removed = t.removed_at ? ' <span class="missing-track-removed">(removed upstream)</span>' : '';
                    const trackId = `missing-track-${playlistId}-${i}`;
                    return `<div id="${trackId}" class="missing-track-row">
                        <span class="missing-track-name">${escapeHtml(t.artist)} &ndash; ${escapeHtml(t.title)}${removed}</span>
                        <div class="missing-track-actions">
                            <span class="missing-track-status"${t.file_missing_at ? ' title="Downloaded once, but the file can no longer be found"' : ''}>${t.file_missing_at ? 'not on disk' : (t.gave_up ? `gave up after ${t.cycle_count} tries` : (t.job_status || 'not attempted'))}</span>
                            <button type="button"
                                data-action="retry-missing-track"
                                data-playlist-id="${escapeAttr(playlistId)}"
                                data-artist="${escapeAttr(t.artist)}"
                                data-title="${escapeAttr(t.title)}"
                                data-row-id="${escapeAttr(trackId)}"
                                class="mini-btn"
                                title="Auto-search and re-queue this track">Retry</button>
                            <button type="button"
                                data-action="search-missing-track"
                                data-playlist-id="${escapeAttr(playlistId)}"
                                data-playlist-name="${escapeAttr(data.playlist_name)}"
                                data-artist="${escapeAttr(t.artist)}"
                                data-title="${escapeAttr(t.title)}"
                                class="mini-btn"
                                title="Search manually and pick a result">Search</button>
                            <button type="button"
                                data-action="match-missing-track-library"
                                data-playlist-id="${escapeAttr(playlistId)}"
                                data-track-hash="${escapeAttr(t.track_hash)}"
                                data-artist="${escapeAttr(t.artist)}"
                                data-title="${escapeAttr(t.title)}"
                                data-row-id="${escapeAttr(trackId)}"
                                class="mini-btn"
                                title="Already own it? Pick the file from your library">From Library</button>
                            ${t.file_missing_at ? '' : `<button type="button"
                                data-action="ignore-watched-track"
                                data-playlist-id="${escapeAttr(playlistId)}"
                                data-track-hash="${escapeAttr(t.track_hash)}"
                                class="mini-btn"
                                title="Stop trying: refreshes skip this track until you unignore it">Ignore</button>`}
                        </div>
                    </div>`;
                }).join('');

                panel.innerHTML = `<div class="missing-track-heading">${data.count} missing track${data.count !== 1 ? 's' : ''}:</div>${rows}`;
            } catch (e) {
                panel.textContent = 'Could not load missing tracks.';
            }
        }

        async function retryMissingTrack(playlistId, artist, title, rowId) {
            const row = document.getElementById(rowId);
            const retryBtn = row?.querySelector('button');
            if (retryBtn) { retryBtn.disabled = true; retryBtn.textContent = 'Searching...'; }

            try {
                const resp = await apiFetch(`/api/watched-playlists/${playlistId}/retry-track`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ artist, title })
                });
                if (!resp.ok) throw new Error('Failed');
                showToast(`Queued search for ${artist} - ${title}`);
                if (retryBtn) { retryBtn.textContent = 'Queued'; }
            } catch (e) {
                showToast('Failed to retry track', true);
                if (retryBtn) { retryBtn.disabled = false; retryBtn.textContent = 'Retry'; }
            }
        }

        async function setWatchedTrackIgnored(playlistId, trackHash, ignored, btn) {
            if (btn) btn.disabled = true;
            try {
                const resp = await apiFetch(
                    `/api/watched-playlists/${playlistId}/tracks/${encodeURIComponent(trackHash)}/${ignored ? 'ignore' : 'unignore'}`,
                    { method: 'POST' }
                );
                if (!resp.ok) throw new Error('Failed');
                showToast(ignored ? 'Ignored: refreshes will leave it alone' : 'No longer ignored');
                // Redraw whichever list is open so the track moves to its new section.
                const tracksPanel = document.getElementById(`tracks-${playlistId}`);
                if (tracksPanel && tracksPanel.style.display !== 'none') {
                    tracksPanel.style.display = 'none';
                    toggleTrackList(playlistId);
                }
                const missingPanel = document.getElementById(`missing-${playlistId}`);
                if (missingPanel && missingPanel.style.display !== 'none') {
                    missingPanel.style.display = 'none';
                    toggleMissingTracks(playlistId);
                }
            } catch (e) {
                showToast(ignored ? 'Could not ignore that track' : 'Could not unignore that track', true);
                if (btn) btn.disabled = false;
            }
        }

        document.getElementById('cancelAlbumRepairBtn')?.addEventListener('click', _resetDestination);

        async function startAlbumTrackRepair(selection, track, button) {
            if (track.exists && !confirm(`Move the current copy of "${track.title}" to the bin and search for a replacement? You can restore it from Manage, Bin if you change your mind.`)) return;
            button.disabled = true;
            button.textContent = 'Preparing…';
            try {
                const response = await apiFetch('/api/albums/repair-track', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ ...selection, trash_existing: !!track.exists }),
                });
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || 'Could not prepare album repair');
                _resetDestination();
                _albumRepairSelection = data.selection;
                const context = data.context;
                document.getElementById('albumRepairLabel').textContent = `Repairing ${context.album_artist} / ${context.album_name}: disc ${context.disc_number}, track ${context.track_number}, ${context.track_title}`;
                document.getElementById('albumRepairBanner').style.display = 'block';
                track.exists = false;
                button.closest('li')?.classList.replace('album-track-existing', 'album-track-missing');
                setSearchValue(`${context.track_artist} - ${context.track_title}`);
                document.querySelector('.tab[data-tab="results"]')?.click();
                showToast(data.trashed ? 'Current copy moved to the bin. Choose the replacement below.' : 'Searching for this album track.');
                // An album rescue supersedes any Tracks search still in flight.
                ++currentSearchToken;
                searchBtn.disabled = false;
                search();
            } catch (error) {
                showToast(error.message || 'Could not prepare album repair', true);
            } finally {
                button.disabled = false;
                button.textContent = 'Search replacement';
            }
        }

        async function searchMissingTrack(playlistId, playlistName, artist, title) {
            _resetDestination();
            // Pre-fill the search input
            setSearchValue(`${artist} - ${title}`);

            // Open the destination picker in playlist mode and pre-select this playlist,
            // so the user can immediately download straight back into the right playlist.
            const sel = document.getElementById('playlistSelectorInput');
            const playlistPanel = document.getElementById('playlistSelector');
            const modePanel = document.getElementById('destinationModePanel');
            const pickerToggle = document.getElementById('destinationPickerToggle');
            if (sel && playlistName) {
                await loadPlaylists();
                let found = false;
                for (const opt of sel.options) {
                    if (opt.value === playlistName) {
                        sel.value = playlistName;
                        found = true;
                        break;
                    }
                }
                _destinationMode = 'playlist';
                if (modePanel) modePanel.style.display = 'none';
                if (playlistPanel) playlistPanel.style.display = 'flex';
                if (pickerToggle) {
                    pickerToggle.textContent = 'Adding to playlist';
                    pickerToggle.classList.add('active');
                }
                if (!found) sel.value = '';
                _updatePlaylistSelectorWarning();
            }

            // Switch to the Tracks tab (data-tab is still "results") and fire the search
            const resultsTabBtn = document.querySelector('.tab[data-tab="results"]');
            if (resultsTabBtn) resultsTabBtn.click();

            search();
        }

        async function toggleTrackList(playlistId, playlistName) {
            const panel = document.getElementById(`tracks-${playlistId}`);
            if (!panel) return;

            if (panel.style.display !== 'none') {
                panel.style.display = 'none';
                return;
            }

            panel.style.display = 'block';
            panel.textContent = 'Loading...';

            try {
                const resp = await apiFetch(`/api/watched-playlists/${playlistId}/tracks`);
                if (!resp.ok) throw new Error('Failed to fetch');
                const data = await resp.json();

                if (!data.total && !data.departed) {
                    panel.textContent = 'No tracks tracked yet.';
                    return;
                }

                const tracks = data.tracks;
                // Sections are mutually exclusive: a departed track belongs in its own
                // group whatever its download state, so the headings add up to the
                // summary line instead of counting the same track twice.
                const sections = {
                    downloaded: tracks.filter(t => t.downloaded_at && !t.removed_at),
                    failed: tracks.filter(t => !t.downloaded_at && !t.ignored_at && ['failed', 'completed_with_errors', 'cancelled', null].includes(t.job_status) && !t.removed_at),
                    pending: tracks.filter(t => !t.downloaded_at && ['queued', 'downloading', 'unsure'].includes(t.job_status) && !t.removed_at),
                    ignored: tracks.filter(t => !t.downloaded_at && t.ignored_at && !['queued', 'downloading', 'unsure'].includes(t.job_status) && !t.removed_at),
                    removed: tracks.filter(t => t.removed_at),
                };

                const departedSummary = data.departed
                    ? ` &middot; ${data.departed} ${data.sync_mode === 'mirror' ? 'no longer upstream' : 'kept from earlier'}`
                    : '';
                const ignoredSummary = data.ignored ? ` &middot; ${data.ignored} ignored` : '';
                let html = `<div class="track-list-summary">${data.downloaded} downloaded &middot; ${data.failed} failed &middot; ${data.pending} pending${ignoredSummary}${departedSummary}</div>`;

                function trackRow(t, i, actions) {
                    const rowId = `tl-track-${playlistId}-${i}`;
                    return `<div id="${rowId}" class="track-list-row">
                        <span class="track-list-label">${escapeHtml(t.artist)} &ndash; ${escapeHtml(t.title)}</span>
                        <div class="track-list-actions">${actions(t, rowId)}</div>
                    </div>`;
                }

                if (sections.downloaded.length) {
                    html += `<div class="track-list-section-header">Downloaded (${sections.downloaded.length})</div>`;
                    html += sections.downloaded.map((t, i) => trackRow(t, `d${i}`, (t, rowId) =>
                        `${t.file_missing_at ? FILE_GONE_CHIP : '<span class="track-status-chip track-status-ok">&#10003;</span>'}
                         ${t.job_id ? `<button ${uiAction('saveJobToDevice', [t.job_id])} title="Save this track to your device" class="track-action-btn">
                             <i class="fa-solid fa-download"></i></button>` : ''}
                         <button type="button"
                             data-action="replace-watched-track"
                             data-playlist-id="${escapeAttr(playlistId)}"
                             data-playlist-name="${escapeAttr(data.playlist_name)}"
                             data-artist="${escapeAttr(t.artist)}"
                             data-title="${escapeAttr(t.title)}"
                             data-track-hash="${escapeAttr(t.track_hash)}"
                             data-row-id="${escapeAttr(rowId)}"
                             class="track-replace-btn" title="Delete this file and search for the correct version">Replace</button>`
                    )).join('');
                }

                if (sections.failed.length) {
                    html += `<div class="track-list-section-header">Failed / Missing (${sections.failed.length})</div>`;
                    html += sections.failed.map((t, i) => trackRow(t, `f${i}`, (t, rowId) =>
                        `<span class="track-status-chip track-status-fail"${t.gave_up ? ` title="Refreshes gave up after ${escapeAttr(String(t.cycle_count))} tries; Retry has another go"` : ''}>${t.gave_up ? 'gave up' : '&#10007;'}</span>
                         <button type="button"
                             data-action="retry-missing-track"
                             data-playlist-id="${escapeAttr(playlistId)}"
                             data-playlist-name="${escapeAttr(data.playlist_name)}"
                             data-artist="${escapeAttr(t.artist)}"
                             data-title="${escapeAttr(t.title)}"
                             data-row-id="${escapeAttr(rowId)}"
                             class="track-action-btn" title="Auto-search and re-queue">Retry</button>
                         <button type="button"
                             data-action="find-missing-track-versions"
                             data-playlist-id="${escapeAttr(playlistId)}"
                             data-playlist-name="${escapeAttr(data.playlist_name)}"
                             data-artist="${escapeAttr(t.artist)}"
                             data-title="${escapeAttr(t.title)}"
                             data-row-id="${escapeAttr(rowId)}"
                             class="track-action-btn" title="Preview and pick from the top alternatives">Find Versions</button>
                         <button type="button"
                             data-action="search-missing-track"
                             data-playlist-id="${escapeAttr(playlistId)}"
                             data-playlist-name="${escapeAttr(data.playlist_name)}"
                             data-artist="${escapeAttr(t.artist)}"
                             data-title="${escapeAttr(t.title)}"
                             class="track-action-btn" title="Search manually">Search</button>
                         <button type="button"
                             data-action="match-missing-track-library"
                             data-playlist-id="${escapeAttr(playlistId)}"
                             data-track-hash="${escapeAttr(t.track_hash)}"
                             data-artist="${escapeAttr(t.artist)}"
                             data-title="${escapeAttr(t.title)}"
                             data-row-id="${escapeAttr(rowId)}"
                             class="track-action-btn" title="Already own it? Pick the file from your library">From Library</button>
                         <button type="button"
                             data-action="ignore-watched-track"
                             data-playlist-id="${escapeAttr(playlistId)}"
                             data-track-hash="${escapeAttr(t.track_hash)}"
                             class="track-action-btn" title="Stop trying: refreshes skip this track until you unignore it">Ignore</button>`
                    )).join('');
                }

                if (sections.ignored.length) {
                    html += `<div class="track-list-section-header">Ignored (${sections.ignored.length})</div>`;
                    html += sections.ignored.map((t, i) => trackRow(t, `i${i}`, (t) =>
                        `<span class="track-status-chip track-status-removed">ignored</span>
                         <button type="button"
                             data-action="unignore-watched-track"
                             data-playlist-id="${escapeAttr(playlistId)}"
                             data-track-hash="${escapeAttr(t.track_hash)}"
                             class="track-action-btn" title="Let refreshes fetch this track again">Unignore</button>`
                    )).join('');
                }

                if (sections.pending.length) {
                    html += `<div class="track-list-section-header">In Progress (${sections.pending.length})</div>`;
                    html += sections.pending.map((t, i) => trackRow(t, `p${i}`, () =>
                        `<span class="track-status-chip track-status-pending">&#8987;</span>`
                    )).join('');
                }

                if (sections.removed.length) {
                    const removedHeading = data.sync_mode === 'mirror'
                        ? `Removed Upstream (${sections.removed.length})`
                        : `No Longer Upstream, Kept (${sections.removed.length})`;
                    html += `<div class="track-list-section-header">${removedHeading}</div>`;
                    html += sections.removed.map((t, i) => trackRow(t, `r${i}`, (t) =>
                        t.file_missing_at && t.downloaded_at
                            ? FILE_GONE_CHIP
                            : `<span class="track-status-chip track-status-removed">${t.downloaded_at ? 'kept' : 'gone'}</span>`
                    )).join('');
                }

                panel.innerHTML = html;
            } catch (e) {
                panel.textContent = 'Could not load tracks.';
            }
        }

        async function replaceTrack(playlistId, playlistName, artist, title, trackHash, rowId) {
            const row = document.getElementById(rowId);
            const btn = row?.querySelector('.track-replace-btn');
            if (btn) { btn.disabled = true; btn.textContent = 'Binning...'; }

            try {
                // Trash (or unlink from playlist) the bad file and clear downloaded_at
                const resp = await apiFetch(
                    `/api/watched-playlists/${encodeURIComponent(playlistId)}/tracks/${encodeURIComponent(trackHash)}/file`,
                    { method: 'DELETE' }
                );
                if (!resp.ok) {
                    // A generic "Failed to trash file" told nobody anything. Pass on
                    // whatever the backend actually said instead.
                    const body = await resp.json().catch(() => null);
                    throw new Error(body?.detail || `HTTP ${resp.status}`);
                }
                const data = await resp.json();

                // Nothing left on disk to bin is reported in message; say that rather
                // than claim a trashing that never happened.
                showToast(!data.trashed && data.message
                    ? data.message
                    : `Binned ${artist} - ${title}. Pick the correct version below.`);

                // Update the row to show missing state with retry/search options
                if (row) {
                    const actionsEl = row.querySelector('.track-list-actions');
                    if (actionsEl) {
                        actionsEl.innerHTML = `<span class="track-status-chip track-status-fail">missing</span>
                            <button type="button"
                                data-action="retry-missing-track"
                                data-playlist-id="${escapeAttr(playlistId)}"
                                data-playlist-name="${escapeAttr(playlistName)}"
                                data-artist="${escapeAttr(artist)}"
                                data-title="${escapeAttr(title)}"
                                data-row-id="${escapeAttr(rowId)}"
                                class="track-action-btn">Retry</button>
                            <button type="button"
                                data-action="find-missing-track-versions"
                                data-playlist-id="${escapeAttr(playlistId)}"
                                data-playlist-name="${escapeAttr(playlistName)}"
                                data-artist="${escapeAttr(artist)}"
                                data-title="${escapeAttr(title)}"
                                data-row-id="${escapeAttr(rowId)}"
                                class="track-action-btn">Find Versions</button>
                            <button type="button"
                                data-action="search-missing-track"
                                data-playlist-id="${escapeAttr(playlistId)}"
                                data-playlist-name="${escapeAttr(playlistName)}"
                                data-artist="${escapeAttr(artist)}"
                                data-title="${escapeAttr(title)}"
                                class="track-action-btn">Search</button>
                            <button type="button"
                                data-action="match-missing-track-library"
                                data-playlist-id="${escapeAttr(playlistId)}"
                                data-track-hash="${escapeAttr(trackHash)}"
                                data-artist="${escapeAttr(artist)}"
                                data-title="${escapeAttr(title)}"
                                data-row-id="${escapeAttr(rowId)}"
                                class="track-action-btn">From Library</button>`;
                    }
                }

                // Route to search tab pre-filled with this track + playlist selected
                searchMissingTrack(playlistId, playlistName, artist, title);
            } catch (e) {
                showToast(`Failed to trash file: ${e.message || e}`, true);
                if (btn) { btn.disabled = false; btn.textContent = 'Replace'; }
            }
        }

        async function updateWatchedPlaylistSyncMode(playlistId, syncMode) {
            try {
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ sync_mode: syncMode })
                });

                if (!response.ok) throw new Error('Update failed');

                showToast(syncMode === 'mirror' ? 'Sync mode: Mirror (M3U tracks upstream)' : 'Sync mode: Append (M3U grows over time)');
                const orphanToggle = document.getElementById(`watchedAutoOrphans-${playlistId}`);
                if (orphanToggle) orphanToggle.hidden = syncMode !== 'mirror';
            } catch (error) {
                showToast('Failed to update sync mode', true);
                loadWatchedPlaylists();
            }
        }

        function clearWatchedCustomSubdir() {
            const input = document.getElementById('watchedCustomSubdir');
            const btn = document.getElementById('watchedClearDestBtn');
            const display = document.getElementById('watchedDestDisplay');
            if (input) input.value = '';
            if (btn) btn.style.display = 'none';
            if (display) display.textContent = '';
        }

        function updateWatchedDestDisplay() {
            const val = (document.getElementById('watchedCustomSubdir')?.value || '').trim();
            const display = document.getElementById('watchedDestDisplay');
            const clearBtn = document.getElementById('watchedClearDestBtn');
            const musicRoot = (serverConfig?.music_dir || '/music').replace(/\/+$/, '');
            if (display) display.textContent = val ? `${musicRoot}/${val}` : '';
            if (clearBtn) clearBtn.style.display = val ? 'inline-flex' : 'none';
        }

        async function updateWatchedPlaylistCustomSubdir(playlistId, value) {
            try {
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ custom_subdir: value || null })
                });
                if (!response.ok) throw new Error('Update failed');
                showToast(value ? `Destination: ${value}` : 'Destination reset to default');
                loadWatchedPlaylists();
            } catch (error) {
                showToast('Failed to update destination', true);
                loadWatchedPlaylists();
            }
        }

        // Source chips: render per-source toggle chips for a watched playlist card or the add form.
        // Switched-on sources that can fetch a single track. Albums-only ones
        // (Prowlarr) have no say in a playlist's tracks or a tie-break between them,
        // and a route (Amazon through Zarz) comes with the chip it is a road into.
        function _trackSources() {
            return (_cachedSources || []).filter(s => s.enabled && !s.albums_only && !s.pinned_only && !s.route_of);
        }

        function renderSourceChips(playlistId, preferredSources) {
            // Only show globally-enabled track sources; repopulate once sources load if cache is empty
            const sources = _trackSources();
            const active = preferredSources === 'all' ? [] : preferredSources.split(',').map(s => s.trim());
            return sources.map(s => {
                const on = active.length === 0 || active.includes(s.id);
                return `<button type="button" class="source-chip ${on ? 'on' : 'off'}" data-source="${escapeAttr(s.id)}"
                    ${uiAction('toggleSourceChip', [playlistId])}
                    title="${escapeAttr(s.label)}">${escapeHtml(s.badge)}</button>`;
            }).join('');
        }

        async function populateSourceChips() {
            await _fetchSources();
            // Re-render any chips containers that used stale/empty data
            document.querySelectorAll('.watched-sources-chips[data-playlist-id]').forEach(el => {
                const pid = el.dataset.playlistId;
                // Use the authoritative preferred_sources from the API, not the DOM chip state
                const pref = el.dataset.preferred || 'all';
                el.innerHTML = renderSourceChips(pid, pref);
            });
            // Same dance for per-playlist priority-source dropdowns: they may have
            // been rendered before _cachedSources populated, so the only option was
            // "No preference". Re-fill them now using the stored value as the default.
            document.querySelectorAll('select[data-priority-source]').forEach(sel => {
                const current = sel.dataset.prioritySource || '';
                sel.innerHTML = renderPrioritySourceOptions(current);
            });
            // Populate the add-form selector (only globally-enabled sources, all on by default)
            const formSel = document.getElementById('watchedSourcesSelector');
            if (formSel && formSel.children.length === 0) {
                const sources = _trackSources();
                formSel.innerHTML = sources.map(s =>
                    `<button type="button" class="source-chip on" data-source="${escapeAttr(s.id)}"
                        data-ui-click="toggleSourceClasses"
                        title="${escapeAttr(s.label)}">${escapeHtml(s.badge)}</button>`
                ).join('');
            }
            // Populate priority-source dropdowns (one in bulk import, one in watched add form)
            populatePrioritySourceDropdowns();
        }

        function populatePrioritySourceDropdowns() {
            const sources = _trackSources();
            const targets = ['bulkPrioritySource', 'watchedPrioritySource'];
            for (const id of targets) {
                const sel = document.getElementById(id);
                if (!sel || sel.options.length > 1) continue;  // already populated
                for (const s of sources) {
                    const opt = document.createElement('option');
                    opt.value = s.id;
                    opt.textContent = s.label;
                    sel.appendChild(opt);
                }
            }
        }

        function toggleSourceChip(btn, playlistId) {
            btn.classList.toggle('on');
            btn.classList.toggle('off');
            // Collect current state for this playlist
            const container = btn.closest('.watched-sources-chips');
            const chips = [...container.querySelectorAll('.source-chip')];
            const on = chips.filter(c => c.classList.contains('on')).map(c => c.dataset.source);
            // "all on" = send "all"; partial = comma list; none = "all" (fallback, don't allow locking out)
            const preferred = (on.length === 0 || on.length === chips.length) ? 'all' : on.join(',');
            container.dataset.preferred = preferred;
            updateWatchedPlaylistPreferredSources(playlistId, preferred);
        }

        function getWatchedPreferredSources() {
            const chips = [...document.querySelectorAll('#watchedSourcesSelector .source-chip')];
            if (chips.length === 0) return 'all';
            const on = chips.filter(c => c.classList.contains('on')).map(c => c.dataset.source);
            return (on.length === 0 || on.length === chips.length) ? 'all' : on.join(',');
        }

        function setWatchedPreferredSource(sourceId) {
            // Flip the add-form source chips to a single source, leaving others off
            const chips = [...document.querySelectorAll('#watchedSourcesSelector .source-chip')];
            chips.forEach(c => {
                const match = c.dataset.source === sourceId;
                c.classList.toggle('on', match);
                c.classList.toggle('off', !match);
            });
        }

        async function updateWatchedPlaylistPreferredSources(playlistId, preferred) {
            try {
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ preferred_sources: preferred })
                });
                if (!response.ok) throw new Error('Update failed');
                const label = preferred === 'all' ? 'all sources' : preferred;
                showToast(`Sources: ${label}`);
            } catch (error) {
                showToast('Failed to update sources', true);
                loadWatchedPlaylists();
            }
        }

        function renderPrioritySourceOptions(current) {
            const sources = _trackSources();
            const cur = (current || '').toLowerCase();
            const opts = [`<option value="" ${cur ? '' : 'selected'}>No preference</option>`];
            for (const s of sources) {
                const sel = cur === s.id ? 'selected' : '';
                opts.push(`<option value="${escapeAttr(s.id)}" ${sel}>${escapeHtml(s.label)}</option>`);
            }
            return opts.join('');
        }

        async function updateWatchedPlaylistPrioritySource(playlistId, priority) {
            try {
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ priority_source: priority || '' })
                });
                if (!response.ok) throw new Error('Update failed');
                showToast(priority ? `Preferred source: ${priority}` : 'Preferred source cleared');
            } catch (error) {
                showToast('Failed to update preferred source', true);
                loadWatchedPlaylists();
            }
        }

        function openWatchedNameDialog({ title, hint, initialName, allowBlank = false }, saveName) {
            const dialog = document.getElementById('watchedNameDialog');
            if (dialog.open) return;
            const form = dialog.querySelector('form');
            const input = document.getElementById('watchedNameInput');
            const save = document.getElementById('watchedNameSave');
            const error = document.getElementById('watchedNameError');
            const cancelButtons = dialog.querySelectorAll('[data-name-cancel]');
            const updateSave = () => {
                save.disabled = input.readOnly || (!allowBlank && !input.value.trim());
            };
            const showError = message => {
                error.textContent = message;
                error.hidden = !message;
            };

            document.getElementById('watchedNameTitle').textContent = title;
            document.getElementById('watchedNameHint').textContent = hint;
            input.value = initialName;
            showError('');
            updateSave();
            input.oninput = updateSave;
            dialog.onclick = event => {
                if (!input.readOnly && (event.target === dialog || event.target.closest('[data-name-cancel]'))) {
                    dialog.close();
                }
            };
            dialog.oncancel = event => {
                if (input.readOnly) event.preventDefault();
            };
            form.onsubmit = async event => {
                event.preventDefault();
                if (save.disabled) return;
                input.readOnly = true;
                cancelButtons.forEach(button => { button.disabled = true; });
                updateSave();
                showError('');
                try {
                    await saveName(input.value.trim());
                    dialog.close();
                } catch (error) {
                    showError(error.message || 'Could not save the playlist name');
                } finally {
                    input.readOnly = false;
                    cancelButtons.forEach(button => { button.disabled = false; });
                    updateSave();
                    if (dialog.open) input.focus();
                }
            };
            dialog.showModal();
            input.select();
        }

        // A name of your own (GitLab #110): the card and the M3U take it, the folder
        // keeps the source's. Empty goes back to the original.
        function renameWatchedPlaylist(playlistId, sourceName, customName) {
            const current = customName || sourceName;
            openWatchedNameDialog({
                title: 'Rename watched playlist',
                hint: `Leave the name blank to restore "${sourceName}".`,
                initialName: current,
                allowBlank: true,
            }, async name => {
                if (name === current) return;
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ custom_name: name })
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok) {
                    throw new Error(typeof data.detail === 'string' ? data.detail
                        : response.status === 422 ? 'That name is too long; 200 characters at most' : 'Rename failed');
                }
                const p = data.playlist || {};
                showToast(p.custom_name ? `Renamed to "${p.custom_name}"` : `Back to "${p.name || sourceName}"`);
                loadWatchedPlaylists(false);
                if (typeof loadPlaylists === 'function') loadPlaylists();
            });
        }

        async function deleteWatchedPlaylist(playlistId, name) {
            if (!confirm(`Stop watching "${name}"? This won't delete any downloaded files.`)) {
                return;
            }

            try {
                const response = await apiFetch(`/api/watched-playlists/${playlistId}`, {
                    method: 'DELETE'
                });

                if (!response.ok) throw new Error('Delete failed');

                showToast(`Stopped watching "${name}"`);
                loadWatchedPlaylists();
            } catch (error) {
                showToast('Failed to delete playlist', true);
            }
        }

        async function refreshAllWatched() {
            refreshAllWatchedBtn.disabled = true;
            refreshAllWatchedBtn.textContent = 'Checking...';

            try {
                const response = await apiFetch('/api/watched-playlists/check-all', {
                    method: 'POST'
                });

                if (!response.ok) throw new Error('Check failed');

                const data = await response.json();
                if (data.checked === 0) {
                    showToast('No playlists due for refresh');
                } else if (data.total_new_tracks > 0) {
                    showToast(`Checked ${data.checked} playlists: ${data.total_new_tracks} new tracks, ${data.total_queued} queued`);
                } else {
                    showToast(`Checked ${data.checked} playlists: no new tracks`);
                }
                loadWatchedPlaylists();
            } catch (error) {
                showToast('Failed to check playlists', true);
            } finally {
                refreshAllWatchedBtn.disabled = false;
                refreshAllWatchedBtn.textContent = 'Check All Now';
            }
        }

        // Event listeners for watched playlists
        addWatchedBtn.addEventListener('click', addWatchedPlaylist);
        watchedUrlInput.addEventListener('keypress', (e) => {
            if (e.key === 'Enter') addWatchedPlaylist();
        });
        document.getElementById('lbUsernameInput').addEventListener('keypress', (e) => {
            if (e.key === 'Enter') addListenBrainzPlaylists();
        });
        refreshAllWatchedBtn.addEventListener('click', refreshAllWatched);

        // Watched Upgrades pager. Scan Library is shared with the Audit view
        // (startLibraryScan, further down).
        (function wireUpgradeControls() {
            const prev = document.getElementById('upgradesPrevBtn');
            const next = document.getElementById('upgradesNextBtn');
            if (prev) prev.addEventListener('click', () => { if (upgradesPage > 1) { upgradesPage--; loadWatchedUpgrades(); } });
            if (next) next.addEventListener('click', () => { upgradesPage++; loadWatchedUpgrades(); });
        })();

        // Quarantine panel: files a Track Upgrade swap displaced. Collapsed by
        // default; loaded on every open so it never shows stale state.
        (function wireQuarantineControls() {
            const toggle = document.getElementById('quarantineToggleBtn');
            const panel = document.getElementById('quarantinePanel');
            if (!toggle || !panel) return;
            toggle.addEventListener('click', () => {
                const opening = panel.style.display === 'none';
                panel.style.display = opening ? '' : 'none';
                if (opening) loadQuarantine();
            });
        })();

        // =====================================================================
        // Watched Upgrades (track-upgrades Phase 2a: search + display, no swap yet)
        // =====================================================================
        const UPGRADES_PER_PAGE = 10;
        let upgradesPage = 1;
        let upgradesSearchToken = 0;  // bumped to abort an in-flight lazy-search sweep
        let upgradesReady = 0;        // rows Upgrade All would take on, from the last page load
        let upgradeAllPolling = false;

        function upgradeTierLabel(tier) {
            return { 5: 'Lossless', 4: '320', 3: '256', 2: '192', 1: '128' }[tier] || '?';
        }

        function upgradeCurrentQuality(item) {
            const codec = (item.codec || '?').toUpperCase();
            const storedRate = item.bitrate_kbps ? `${item.bitrate_kbps}kbps` : '';
            const stored = [codec, storedRate].filter(Boolean).join(' ');
            const sourceCodec = (item.source_codec || '').toUpperCase();
            const sourceRate = item.source_bitrate_kbps ? `${item.source_bitrate_kbps}kbps` : '';

            if (item.file_tier === 5) {
                return `${stored} stored · lossless source`;
            }

            // A lossless container can preserve a lossy input perfectly, but it cannot
            // restore quality the input had already discarded. Show both sides so a
            // FLAC-from-MP3 candidate does not look like FLAC is being compared by bitrate.
            if (sourceCodec && sourceCodec !== codec) {
                const source = [sourceCodec, sourceRate].filter(Boolean).join(' ');
                return `${stored} stored · source ${source} · effective ${upgradeTierLabel(item.file_tier)} tier`;
            }

            const legacyOrigin = (item.source_quality || '').match(/\bfrom\s+([^)]*)/i);
            if (legacyOrigin) {
                return `${stored} stored · source ${legacyOrigin[1].trim()} · effective ${upgradeTierLabel(item.file_tier)} tier`;
            }

            return `${stored} · effective ${upgradeTierLabel(item.file_tier)} tier`;
        }

        async function loadWatchedUpgrades() {
            const list = document.getElementById('watchedUpgradesList');
            const pager = document.getElementById('upgradesPager');
            const disabledNote = document.getElementById('upgradesDisabledNote');
            if (!list) return;
            upgradesSearchToken++;  // abort any previous sweep
            try {
                const resp = await apiFetch(`/api/upgrades/candidates?page=${upgradesPage}&per_page=${UPGRADES_PER_PAGE}`);
                if (!resp.ok) { list.innerHTML = ''; return; }
                const data = await resp.json();
                if (data.enabled === false) {
                    if (disabledNote) disabledNote.style.display = '';
                    list.innerHTML = '';
                    if (pager) pager.style.display = 'none';
                    return;
                }
                if (disabledNote) disabledNote.style.display = 'none';
                upgradesReady = data.ready || 0;
                // A run started before you left the tab (or reloaded) is still going
                // on the server; pick its progress back up rather than offering the
                // button as if nothing were happening.
                if (!upgradeAllPolling) resumeUpgradeAllIfRunning();

                if (!data.items.length) {
                    list.innerHTML = '<p class="watched-empty-text">No upgrade candidates. Either everything is already at target quality, or the library has not been scanned yet (try Scan Library).</p>';
                    if (pager) pager.style.display = 'none';
                    return;
                }

                list.innerHTML = data.items.map(renderUpgradeRow).join('');
                data.items.forEach(item => {
                    if (item.found_searched) {
                        renderProposedUpgrade(item);
                    }
                });

                // Pager
                if (pager) {
                    const info = document.getElementById('upgradesPageInfo');
                    if (info) info.textContent = `Page ${data.page} of ${data.pages} (${data.total} below target)`;
                    document.getElementById('upgradesPrevBtn').disabled = data.page <= 1;
                    document.getElementById('upgradesNextBtn').disabled = data.page >= data.pages;
                    pager.style.display = data.pages > 1 ? '' : 'none';
                }

                // Lazily search the rows that have no fresh cached result, ~1/s, this page only.
                lazySearchUpgrades(data.items, ++upgradesSearchToken);
            } catch (e) {
                list.innerHTML = '';
            }
        }

        function renderUpgradeRow(item) {
            const title = escapeHtml(item.title || item.filename || '');
            const artist = escapeHtml(item.artist || '');
            const current = escapeHtml(upgradeCurrentQuality(item));
            return `
                <div class="result-item upgrade-row" id="upgrade-row-${item.id}" data-id="${item.id}" data-album-candidate="${item.album_candidate ? 'true' : 'false'}">
                    <div class="upgrade-current">
                        <div class="upgrade-track"><strong>${artist}</strong>${artist ? ' &ndash; ' : ''}${title}</div>
                        <div class="upgrade-meta">Current: <span class="upgrade-quality-now">${current}</span></div>
                    </div>
                    <div class="upgrade-proposed" id="upgrade-proposed-${item.id}">
                        <span class="upgrade-searching">Checking for a better copy&hellip;</span>
                    </div>
                    <div class="upgrade-actions">
                        <button class="btn btn-ghost btn-sm" ${uiAction('dismissUpgrade', [item.id])} title="Stop suggesting this one">Dismiss</button>
                    </div>
                </div>`;
        }

        function renderProposedUpgrade(item) {
            const cell = document.getElementById(`upgrade-proposed-${item.id}`);
            if (!cell) return;
            // Stash the source_url on the row so the preview handler can reach it
            // (url-based sources need it; it isn't safe to inline into an attribute).
            const rowEl = document.getElementById(`upgrade-row-${item.id}`);
            if (rowEl) rowEl._foundSourceUrl = item.found_source_url || null;
            if (!item.found_source) {
                cell.innerHTML = '<span class="upgrade-none">No better copy found</span>';
                // Nothing to offer; the server won't list it again once this search is
                // cached, so drop the row now instead of leaving a permanent dead end.
                setTimeout(() => {
                    if (rowEl) rowEl.remove();
                    if (!document.querySelectorAll('#watchedUpgradesList .upgrade-row').length) loadWatchedUpgrades();
                }, 1500);
                return;
            }
            const badge = getSourceBadge(item.found_source);
            const tier = upgradeTierLabel(item.found_tier);
            const qual = escapeHtml(item.found_quality || tier);
            const output = escapeHtml(item.upgrade_output_label || 'Keep source format');
            const sourceDescription = `${qual} source`;
            const outputDescription = item.upgrade_conversion_enabled
                ? `${output} output`
                : 'kept in source format';
            const outputTitle = item.upgrade_conversion_enabled
                ? `MusicGrabber will convert this candidate and store ${output}. The source-quality label describes the download before conversion.`
                : 'Conversion is off, so MusicGrabber will keep the downloaded source format.';
            const conf = item.found_confidence != null ? Math.round(item.found_confidence * 100) + '%' : '';
            const verifiedBadge = item.album_verified
                ? '<span class="upgrade-verified" title="The downloaded copy passed the Lossless Check">lossless checked</span>'
                : item.found_verified
                ? '<span class="upgrade-verified" title="Quality confirmed by the source">verified</span>'
                : '<span class="upgrade-unverified" title="Estimated; confirmed only after download">needs download to confirm</span>';
            const canPreview = item.found_video_id && sourceHasPreview(item.found_source);
            const previewBtn = canPreview
                ? `<button class="btn btn-ghost btn-sm upgrade-preview"
                        ${uiAction('previewUpgrade', [item.found_video_id, item.found_source, item.id], 'mouseenter')}
                        data-ui-mouseleave="stopPreview"
                        ${uiAction('previewUpgrade', [item.found_video_id, item.found_source, item.id])}>&#9654; Preview</button>`
                : '';
            cell.innerHTML = `
                <span class="upgrade-arrow">&rarr;</span>
                <span class="source-badge ${item.found_source}">${badge}</span>
                <span class="upgrade-quality-new">${sourceDescription}</span>
                <span class="upgrade-conversion-arrow" aria-hidden="true">&rarr;</span>
                <span class="upgrade-output-label" title="${escapeAttr(outputTitle)}">${outputDescription}</span>
                ${conf ? `<span class="upgrade-conf" title="Match confidence">${conf}</span>` : ''}
                ${verifiedBadge}
                ${previewBtn}
                ${item.upgrade_state === 'rejected'
                    ? (item.album_candidate ? '' : upgradeForceButton(item.id))
                    : `<button class="btn btn-primary btn-sm upgrade-go" ${uiAction('upgradeOne', [item.id])} title="Download, verify, and swap in this copy">Upgrade</button>`}
                ${upgradeLastTryNote(item.upgrade_state, item.upgrade_reason)}`;
        }

        function upgradeForceButton(id) {
            return `<button class="btn btn-ghost btn-sm upgrade-force" ${uiAction('forceUpgrade', [id])} title="Swap it in anyway. The old file still goes to quarantine, so you can undo it.">Force anyway</button>`;
        }

        // A rejected copy keeps its reason on the row, and Upgrade All leaves it
        // alone until a search turns up a different one. An error is only a note:
        // it may well work next time.
        function upgradeLastTryNote(state, reason) {
            if (state === 'rejected') {
                return `<div class="upgrade-last-try">Last try rejected: ${escapeHtml(reason || 'failed checks')}. Upgrade All skips this copy until a different one turns up.</div>`;
            }
            if (state === 'error') {
                return `<div class="upgrade-last-try">Last try failed: ${escapeHtml(reason || 'unknown error')}. Upgrade All will try again.</div>`;
            }
            return '';
        }

        // Walk the visible rows one at a time (~1/s) searching for a better copy.
        // Aborts cleanly if the token changes (user paginated away or left the tab).
        async function lazySearchUpgrades(items, token) {
            for (const item of items) {
                if (token !== upgradesSearchToken) return;
                if (item.found_searched) continue;  // already have a cached result rendered
                try {
                    const resp = await apiFetch(`/api/upgrades/candidates/${item.id}/search`, { method: 'POST' });
                    if (token !== upgradesSearchToken) return;
                    if (resp.ok) {
                        const updated = await resp.json();
                        renderProposedUpgrade(updated);
                    }
                } catch (e) { /* leave the row as-is */ }
                await new Promise(r => setTimeout(r, 1000));  // rate limit, be kind to sources
            }
        }

        function previewUpgrade(videoId, source, element, id) {
            // Reuse the search-result preview machinery with a synthetic result object.
            const row = document.getElementById(`upgrade-row-${id}`);
            let sourceUrl = null;
            // source_url isn't in the DOM; the preview endpoint needs it for url-based sources.
            // For those, fall back to the cached candidate data attached to the row.
            if (row && row._foundSourceUrl) sourceUrl = row._foundSourceUrl;
            startPreview(videoId, element, { source, source_url: sourceUrl });
        }

        // Paint how an attempt went onto its row, if that row is on screen. Shared
        // by the single Upgrade button and by each result an Upgrade All run reports.
        function showUpgradeOutcome(id, data, force = false) {
            const row = document.getElementById(`upgrade-row-${id}`);
            const cell = document.getElementById(`upgrade-proposed-${id}`);
            if (row) row.classList.remove('is-upgrading');
            const fadeOut = () => setTimeout(() => {
                if (row) row.remove();
                if (!document.querySelectorAll('#watchedUpgradesList .upgrade-row').length) loadWatchedUpgrades();
            }, 1200);
            if (data.status === 'upgraded') {
                // A successful upgrade can still sit below your target tier (the
                // fetched copy was better, then convert-audio re-encoded it back
                // down). The backend keeps such a row on the list, so removing it
                // here would just make it "reappear" on the next load, looking
                // like the upgrade silently failed when it did no such thing.
                const stillBelow = data.still_below_target;
                const meta = row && row.querySelector('.upgrade-current .upgrade-meta');
                if (meta) {
                    meta.innerHTML = stillBelow
                        ? `<span class="upgrade-verified">Upgraded</span> to ${escapeHtml(data.new_quality || '')}, still below your target &middot; old file in quarantine`
                        : '<span class="upgrade-verified">Upgraded</span> old file moved to quarantine';
                }
                if (cell) {
                    cell.innerHTML = stillBelow
                        ? '<span class="upgrade-none">Still below target; search again for a better copy</span>'
                        : '<span class="upgrade-verified">Done</span>';
                }
                if (!stillBelow) {
                    if (row) row.classList.add('is-done');
                    fadeOut();
                }
            } else if (data.at_target) {
                // Ranked from stale facts; the fresh look found it good enough.
                if (cell) cell.innerHTML = '<span class="upgrade-none">Already at your target quality; off the list</span>';
                if (row) row.classList.add('is-done');
                fadeOut();
            } else if (data.status === 'rejected') {
                // Offer a force override; the old file still goes to quarantine, so it's recoverable.
                if (cell) cell.innerHTML = `<span class="upgrade-none">Rejected: ${escapeHtml(data.reason || 'failed checks')}</span> ${row?.dataset.albumCandidate === 'true' ? '' : upgradeForceButton(id)}`;
            } else if (cell) {
                cell.innerHTML = `<span class="upgrade-none">Failed: ${escapeHtml(data.reason || 'unknown error')}</span>
                    ${force ? upgradeForceButton(id) : `<button class="btn btn-primary btn-sm upgrade-go" ${uiAction('upgradeOne', [id])} title="Try this copy again">Try again</button>`}`;
            }
        }

        async function upgradeOne(id, btn, force = false) {
            if (btn) { btn.disabled = true; btn.textContent = force ? 'Forcing...' : 'Upgrading...'; }
            const row = document.getElementById(`upgrade-row-${id}`);
            if (row) row.classList.add('is-upgrading');
            stopPreview();
            try {
                const url = `/api/upgrades/candidates/${id}/upgrade${force ? '?force=true' : ''}`;
                const resp = await apiFetch(url, { method: 'POST' });
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok && !data.status) data.reason = data.reason || data.detail || `HTTP ${resp.status}`;
                showUpgradeOutcome(id, data, force);
                if (data.status === 'upgraded') {
                    showToast(data.still_below_target
                        ? 'Upgraded, but the result is still below your target quality'
                        : (force ? 'Force-upgraded; old file is in quarantine' : 'Upgraded; old file is in quarantine'));
                } else if (data.at_target) {
                    showToast('Already at your target quality, so nothing to do');
                } else if (data.status === 'rejected') {
                    showToast('Upgrade rejected: ' + (data.reason || 'failed checks'), true);
                } else {
                    showToast('Upgrade failed: ' + (data.reason || resp.status), true);
                }
            } catch (e) {
                if (row) row.classList.remove('is-upgrading');
                showToast('Upgrade failed', true);
                if (btn) { btn.disabled = false; btn.textContent = force ? 'Force anyway' : 'Upgrade'; }
            }
        }

        function forceUpgrade(id, btn) {
            if (!confirm('Force this upgrade? The proposed copy failed a same-recording check (e.g. different length), so it may be a different version. The old file goes to quarantine and can be restored.')) return;
            upgradeOne(id, btn, true);
        }

        async function upgradeAll() {
            const n = upgradesReady;
            if (!n) {
                showToast('Nothing ready to upgrade yet. Better copies are found as you page through the list.');
                return;
            }
            const tracks = n === 1 ? '1 track' : `${n} tracks`;
            if (!confirm(`Upgrade the ${tracks} with a better copy found so far? The rest are checked as you page through the list. Old files are moved to quarantine (recoverable), not deleted.`)) return;
            const btn = document.getElementById('upgradeAllBtn');
            try {
                const resp = await apiFetch('/api/upgrades/upgrade-all', { method: 'POST' });
                if (resp.ok) {
                    pollUpgradeAll(btn);
                } else if (resp.status === 400) {
                    showToast('Enable Track Upgrades in Settings first', true);
                }
            } catch (e) { showToast('Could not start upgrade-all', true); }
        }

        async function resumeUpgradeAllIfRunning() {
            try {
                const resp = await apiFetch('/api/upgrades/upgrade-all/status');
                if (!resp.ok) return;
                const data = await resp.json();
                if (data.running && !upgradeAllPolling) pollUpgradeAll(document.getElementById('upgradeAllBtn'), data);
            } catch (e) { /* the button simply stays as it was */ }
        }

        function upgradeAllTrackName(t) {
            return escapeHtml([t.artist, t.title].filter(Boolean).join(', '));
        }

        function upgradeAllResultLine(r) {
            const name = upgradeAllTrackName(r);
            if (r.status === 'upgraded') {
                return r.still_below_target
                    ? `${name}: upgraded to ${escapeHtml(r.new_quality || 'a better copy')}, still below your target`
                    : `${name}: upgraded`;
            }
            if (r.at_target) return `${name}: already at your target quality`;
            if (r.status === 'rejected') return `${name}: rejected, ${escapeHtml(r.reason || 'failed checks')}`;
            return `${name}: could not be done, ${escapeHtml(r.reason || 'unknown error')}`;
        }

        // Watch the background run: the button stays greyed with a count, the box
        // under the intro says which track is in hand and where it is coming from,
        // and each result is painted onto its row as it lands. A Soulseek download
        // can take minutes, and "2/4" on its own for that long looked like a hang.
        async function pollUpgradeAll(btn, first = null) {
            if (upgradeAllPolling) return;
            upgradeAllPolling = true;
            const box = document.getElementById('upgradeAllStatus');
            const originalLabel = 'Upgrade All';
            if (btn) { btn.disabled = true; btn.textContent = 'Starting'; }
            if (box) { box.hidden = false; box.innerHTML = 'Starting Upgrade All&hellip;'; }
            const restore = () => {
                upgradeAllPolling = false;
                if (btn) { btn.disabled = false; btn.textContent = originalLabel; }
            };
            let painted = 0;
            let highlighted = null;
            let misses = 0;
            let data = first;
            while (true) {
                if (!data) {
                    await new Promise(r => setTimeout(r, 2000));
                    try {
                        const resp = await apiFetch('/api/upgrades/upgrade-all/status');
                        if (!resp.ok) { restore(); return; }
                        data = await resp.json();
                    } catch (e) {
                        // A blip shouldn't abandon a run that's still going; several in a
                        // row probably means we're not getting it back.
                        if (++misses >= 3) {
                            restore();
                            if (box) box.innerHTML = 'Lost touch with the Upgrade All run. It carries on in the background; come back to this tab to see how it went.';
                            return;
                        }
                        continue;
                    }
                }
                misses = 0;
                const results = data.results || [];
                for (; painted < results.length; painted++) showUpgradeOutcome(results[painted].id, results[painted]);
                const cur = data.current;
                if (highlighted && (!cur || cur.id !== highlighted)) {
                    const old = document.getElementById(`upgrade-row-${highlighted}`);
                    if (old) old.classList.remove('is-upgrading');
                    highlighted = null;
                }
                if (cur && cur.id !== highlighted) {
                    const row = document.getElementById(`upgrade-row-${cur.id}`);
                    const cell = document.getElementById(`upgrade-proposed-${cur.id}`);
                    if (row) row.classList.add('is-upgrading');
                    if (cell) cell.innerHTML = `<span class="upgrade-searching">Upgrading now, fetching from ${escapeHtml(cur.source || 'its source')}&hellip;</span>`;
                    highlighted = cur.id;
                }
                const last = results.length ? `<div class="upgrade-all-last">Last: ${upgradeAllResultLine(results[results.length - 1])}</div>` : '';
                if (!data.running) {
                    restore();
                    const parts = [`${data.upgraded || 0} upgraded`];
                    if (data.rejected) parts.push(`${data.rejected} rejected`);
                    if (data.errored) parts.push(`${data.errored} could not be done`);
                    const lines = results.map(r => `<li>${upgradeAllResultLine(r)}</li>`).join('');
                    if (box) {
                        box.innerHTML = data.total
                            ? `<strong>Upgrade All finished:</strong> ${parts.join(', ')}.${lines ? `<ul class="upgrade-all-results">${lines}</ul>` : ''}`
                            : 'Nothing was ready to upgrade.';
                    }
                    showToast(`Upgrade All finished: ${parts.join(', ')}`);
                    upgradesPage = 1;
                    setTimeout(loadWatchedUpgrades, 1400);  // after the finished rows fade
                    return;
                }
                if (btn) btn.textContent = data.total ? `Upgrading ${Math.min(data.done + 1, data.total)} of ${data.total}` : 'Starting';
                if (box) {
                    const now = data.refreshing
                        ? 'Refreshing the library, nearly done&hellip;'
                        : cur
                            ? `Now: ${upgradeAllTrackName(cur)}, fetching from ${escapeHtml(cur.source || 'its source')}&hellip; downloads can take a few minutes`
                            : 'Working&hellip;';
                    box.innerHTML = `<div>${now}</div>${last}`;
                }
                data = null;
            }
        }

        async function dismissUpgrade(id) {
            try {
                const resp = await apiFetch(`/api/upgrades/candidates/${id}/dismiss`, { method: 'POST' });
                if (resp.ok) {
                    const row = document.getElementById(`upgrade-row-${id}`);
                    if (row) row.remove();
                    if (!document.querySelectorAll('#watchedUpgradesList .upgrade-row').length) {
                        loadWatchedUpgrades();
                    }
                }
            } catch (e) { showToast('Could not dismiss', true); }
        }

        async function loadQuarantine() {
            const list = document.getElementById('quarantineList');
            if (!list) return;
            list.innerHTML = '<p class="watched-empty-text">Loading&hellip;</p>';
            try {
                const resp = await apiFetch('/api/upgrades/quarantine');
                if (!resp.ok) { list.innerHTML = '<p class="watched-empty-text">Could not load quarantine.</p>'; return; }
                const data = await resp.json();
                if (!data.items.length) {
                    list.innerHTML = '<p class="watched-empty-text">Nothing in quarantine.</p>';
                    return;
                }
                list.innerHTML = data.items.map(renderQuarantineRow).join('');
            } catch (e) {
                list.innerHTML = '<p class="watched-empty-text">Could not load quarantine.</p>';
            }
        }

        function renderQuarantineRow(item) {
            const filename = item.quarantine_path.split('/').pop();
            const title = escapeHtml(item.title || filename);
            const artist = escapeHtml(item.artist || '');
            const size = item.file_size ? formatBytes(item.file_size) : '';
            const when = formatDateYmd(item.quarantined_at);
            const restoreBtn = item.restorable
                ? `<button class="btn btn-primary btn-sm" ${uiAction('restoreQuarantineEntry', [item.id])} title="Put this file back where it lived; whatever replaced it is quarantined in turn">Restore</button>`
                : `<span class="upgrade-none" title="No original library location was recorded for this file">no restore info</span>`;
            // Orphaned entries (no numeric id) carry their filename via a data
            // attribute rather than an inline-JS string argument: filenames routinely
            // contain apostrophes (e.g. "Breakin' Outta Hell"), which would otherwise
            // break out of the quoted data attribute.
            const deleteBtn = item.id != null
                ? `<button class="btn btn-danger btn-sm" ${uiAction('deleteQuarantineEntry', [item.id])} title="Delete this file for good">Delete</button>`
                : `<button class="btn btn-danger btn-sm" data-filename="${escapeAttr(filename)}" data-ui-click="deleteOrphanedQuarantineFile" title="Delete this file for good">Delete</button>`;
            return `
                <div class="result-item upgrade-row">
                    <div class="upgrade-current">
                        <div class="upgrade-track"><strong>${artist}</strong>${artist ? ' &ndash; ' : ''}${title}</div>
                        <div class="upgrade-meta">Quarantined ${when}${size ? ' · ' + size : ''}</div>
                    </div>
                    <div class="upgrade-actions">
                        ${restoreBtn}
                        ${deleteBtn}
                    </div>
                </div>`;
        }

        async function restoreQuarantineEntry(id, btn) {
            if (!confirm('Restore this file? Whatever replaced it will be quarantined in turn, so this can be undone too.')) return;
            if (btn) btn.disabled = true;
            try {
                const resp = await apiFetch(`/api/upgrades/quarantine/${id}/restore`, { method: 'POST' });
                const data = await resp.json().catch(() => ({}));
                if (resp.ok && data.status === 'restored') {
                    showToast('Restored');
                    loadQuarantine();
                    if (!document.querySelectorAll('#watchedUpgradesList .upgrade-row').length) loadWatchedUpgrades();
                } else {
                    showToast('Restore failed: ' + (data.reason || resp.status), true);
                    if (btn) btn.disabled = false;
                }
            } catch (e) {
                showToast('Restore failed', true);
                if (btn) btn.disabled = false;
            }
        }

        async function deleteQuarantineEntry(id, btn) {
            if (!confirm('Delete this file for good? There is no undo.')) return;
            if (btn) btn.disabled = true;
            try {
                const resp = await apiFetch(`/api/upgrades/quarantine/${id}`, { method: 'DELETE' });
                if (resp.ok) {
                    showToast('Deleted');
                    loadQuarantine();
                } else {
                    const data = await resp.json().catch(() => ({}));
                    showToast('Delete failed: ' + (data.detail || resp.status), true);
                    if (btn) btn.disabled = false;
                }
            } catch (e) {
                showToast('Delete failed', true);
                if (btn) btn.disabled = false;
            }
        }

        async function deleteOrphanedQuarantineFile(btn) {
            if (!confirm('Delete this file for good? There is no undo, and its original library location is not known.')) return;
            const filename = btn.dataset.filename;
            btn.disabled = true;
            try {
                const resp = await apiFetch(`/api/upgrades/quarantine/orphaned?filename=${encodeURIComponent(filename)}`, { method: 'DELETE' });
                if (resp.ok) {
                    showToast('Deleted');
                    loadQuarantine();
                } else {
                    const data = await resp.json().catch(() => ({}));
                    showToast('Delete failed: ' + (data.detail || resp.status), true);
                    if (btn) btn.disabled = false;
                }
            } catch (e) {
                showToast('Delete failed', true);
                if (btn) btn.disabled = false;
            }
        }

        // =====================================================================
        // Read-only Audio Provenance Audit
        // =====================================================================
        const AUDIO_AUDIT_PER_PAGE = 25;
        const AUDIO_AUDIT_CLASSIFICATIONS = {
            known_lossy_transcode: 'Known lossy transcode',
            native_lossy: 'Native lossy acquisition',
            lossy_derivative: 'Lossy derivative of recorded lossless',
            recorded_lossless: 'Recorded lossless acquisition',
            historical_unknown: 'Historical or unknown provenance',
            unreadable: 'Unreadable audio file',
            empty: 'Empty file (0 bytes)',
        };
        const AUDIO_AUDIT_QUALITY_LABELS = {
            recorded_lossless: 'Recorded lossless',
            lossy_320: 'Lossy, up to 320 tier',
            lossy_256: 'Lossy, up to 256 tier',
            lossy_192: 'Lossy, up to 192 tier',
            lossy_128: 'Lossy, up to 128 tier',
            lossy_unknown: 'Lossy, bitrate unknown',
            unknown: 'Unknown',
        };
        // The lossless check's verdicts (library/lossless_check.py), in the order worth reading.
        const AUDIO_AUDIT_CHECK_LABELS = {
            transcode: 'Probable lossy transcode',
            suspicious: 'Suspicious',
            padded: 'Padded hi-res',
            probably_genuine: 'Probably lossless',
            genuine: 'Genuine lossless',
            unreadable: 'Could not check',
        };
        let audioAuditPage = 1;
        let audioAuditPollTimer = null;
        let audioAuditCheckTimer = null;
        let audioAuditLastStatus = null;

        function audioAuditFilters() {
            return {
                classification: document.getElementById('audioAuditClassification')?.value || '',
                container: document.getElementById('audioAuditContainer')?.value || '',
                codec: document.getElementById('audioAuditCodec')?.value || '',
                source: document.getElementById('audioAuditSource')?.value || '',
                effective_quality: document.getElementById('audioAuditEffective')?.value || '',
                lossless_only: document.getElementById('audioAuditLossless')?.value || '',
                lossless_check: document.getElementById('audioAuditCheck')?.value || '',
            };
        }

        function audioAuditQuery(includeFormat = null) {
            const params = new URLSearchParams();
            Object.entries(audioAuditFilters()).forEach(([key, value]) => {
                if (value) params.set(key, value);
            });
            if (includeFormat) params.set('format', includeFormat);
            return params.toString();
        }

        function fillAudioAuditSelect(id, values, labelForValue = value => value) {
            const select = document.getElementById(id);
            if (!select) return;
            const selected = select.value;
            const first = select.options[0];
            const placeholder = first ? first.textContent : 'All';
            select.innerHTML = `<option value="">${escapeHtml(placeholder)}</option>` +
                (values || []).map(value =>
                    `<option value="${escapeHtml(String(value))}">${escapeHtml(String(labelForValue(value)))}</option>`
                ).join('');
            if ([...select.options].some(option => option.value === selected)) {
                select.value = selected;
            }
        }

        function populateAudioAuditFilters(status) {
            fillAudioAuditSelect(
                'audioAuditClassification',
                Object.keys(AUDIO_AUDIT_CLASSIFICATIONS),
                value => AUDIO_AUDIT_CLASSIFICATIONS[value]
            );
            const options = status.options || {};
            fillAudioAuditSelect('audioAuditContainer', options.container || [], value => String(value).toUpperCase());
            fillAudioAuditSelect('audioAuditCodec', options.codec || [], value => String(value).toUpperCase());
            fillAudioAuditSelect('audioAuditSource', options.source || []);
            fillAudioAuditSelect(
                'audioAuditEffective',
                options.effective_quality || [],
                value => AUDIO_AUDIT_QUALITY_LABELS[value] || value
            );
        }

        function renderAudioAuditSummary(summary) {
            const element = document.getElementById('audioAuditSummary');
            if (!element) return;
            if (!summary) {
                element.innerHTML = '';
                return;
            }
            const counts = summary.counts || {};
            const ordered = [
                'known_lossy_transcode',
                'native_lossy',
                'lossy_derivative',
                'recorded_lossless',
                'historical_unknown',
                'unreadable',
                'empty',
            ];
            element.innerHTML = ordered.map(key => `
                <div class="audio-audit-summary-card audit-${key}">
                    <span class="audio-audit-summary-count">${Number(counts[key] || 0).toLocaleString()}</span>
                    <span>${escapeHtml(AUDIO_AUDIT_CLASSIFICATIONS[key])}</span>
                </div>
            `).join('');
        }

        // One line on the lossless check: off, how far through, and what it found.
        function renderAudioAuditCheck(check) {
            const element = document.getElementById('audioAuditCheckStatus');
            if (!element || !check) return;
            element.hidden = false;
            if (!check.enabled) {
                element.innerHTML = isAdmin()
                    ? '<strong>Lossless check is off.</strong> Turn it on in Settings, under Track Upgrades, to find out which of your FLACs are really lossless.'
                    : '<strong>Lossless check is off.</strong> An admin can turn it on to find out which FLACs are really lossless.';
                return;
            }
            if (!check.available) {
                element.innerHTML = '<strong>Lossless check is on, but this build has no checker.</strong> The published images include it; a build from source needs the Dockerfile\'s flac-verifier step.';
                return;
            }
            const counts = check.counts || {};
            const found = Object.keys(AUDIO_AUDIT_CHECK_LABELS)
                .filter(key => counts[key])
                .map(key => `${Number(counts[key]).toLocaleString()} ${escapeHtml(AUDIO_AUDIT_CHECK_LABELS[key].toLowerCase())}`)
                .join(', ');
            const progress = `${Number(check.checked || 0).toLocaleString()} of ${Number(check.flac_files || 0).toLocaleString()} FLACs checked`;
            const state = check.running ? ' so far, and checking the rest in the background' : '';
            element.innerHTML = `<strong>Lossless check:</strong> ${progress}${state}.${found ? ` ${found}.` : ''}`;
        }

        function renderAudioAuditStatus(status) {
            const element = document.getElementById('audioAuditStatus');
            if (!element) return;
            const running = status.running;
            const current = status.current;
            setLibraryScanButtons(!!running);
            if (running) {
                const scanned = Number(running.scanned_files || 0).toLocaleString();
                const total = Number(running.total_files || 0).toLocaleString();
                if (!running.total_files) {
                    element.innerHTML = '<strong>Scanning:</strong> bringing the library index up to date (and ranking upgrade candidates, if Track Upgrades is on). Seconds, usually; longer the very first time.';
                    return;
                }
                const progress = running.total_files ? ` (${running.progress_percent || 0}%)` : '';
                const oldReport = current ? ' The previous complete report remains below until this finishes.' : '';
                element.innerHTML = `<strong>Scanning:</strong> ${scanned} / ${total} files${progress}.${escapeHtml(oldReport)}`;
                return;
            }
            if (current) {
                const when = current.completed_at ? new Date(`${current.completed_at}Z`).toLocaleString() : 'unknown time';
                const empty = current.empty_note ? ` <strong>${escapeHtml(current.empty_note)}</strong>` : '';
                element.innerHTML = `<strong>Complete:</strong> ${Number(current.total_files || 0).toLocaleString()} audio files checked at ${escapeHtml(when)}.${empty} ${escapeHtml(status.read_only_notice || '')}`;
                return;
            }
            if (status.last_failed) {
                element.innerHTML = `<strong>Last scan failed:</strong> ${escapeHtml(status.last_failed.error || 'Unknown error')}. No previous report was replaced.`;
                return;
            }
            element.textContent = 'No report yet. The daily library scan will make one, or press Scan Library to find out now what the tags actually remember.';
        }

        function renderAudioAuditRow(item) {
            const classification = AUDIO_AUDIT_CLASSIFICATIONS[item.classification] || item.classification;
            const effective = AUDIO_AUDIT_QUALITY_LABELS[item.effective_quality] || item.effective_quality;
            const storedParts = [
                item.container ? String(item.container).toUpperCase() + ' container' : '',
                item.codec ? String(item.codec).toUpperCase() + ' codec' : '',
                item.bitrate_kbps ? `${item.bitrate_kbps} kbps observed` : '',
            ].filter(Boolean);
            const identity = [item.artist, item.title].filter(Boolean).join(' – ');
            const evidence = (item.evidence || []).map(entry => `
                <li>
                    <strong>${escapeHtml(String(entry.label || entry.field || 'Evidence'))}:</strong>
                    ${escapeHtml(String(entry.value || ''))}
                    <span>${escapeHtml(String(entry.meaning || ''))}</span>
                </li>
            `).join('');
            const caveats = (item.caveats || []).map(caveat =>
                `<li>${escapeHtml(String(caveat))}</li>`
            ).join('');
            return `
                <div class="result-item audio-audit-row">
                    <div class="audio-audit-main">
                        <div class="audio-audit-path">${escapeHtml(String(item.path || item.filename || 'Unknown file'))}</div>
                        ${identity ? `<div class="audio-audit-identity">${escapeHtml(identity)}</div>` : ''}
                        <div class="audio-audit-meta">${escapeHtml(storedParts.join(' · ') || 'Stored format unknown')}</div>
                        <div class="audio-audit-meta">
                            Effective: <strong>${escapeHtml(String(effective || 'Unknown'))}</strong>
                            ${item.source ? ` · Acquisition source: ${escapeHtml(String(item.source))}` : ''}
                        </div>
                        ${item.lossless_check ? `
                        <div class="audio-audit-meta">
                            Lossless check: <strong class="audio-audit-check check-${escapeHtml(String(item.lossless_check))}">${escapeHtml(String(item.lossless_check_label || item.lossless_check))}</strong>
                        </div>` : ''}
                    </div>
                    <div class="audio-audit-result">
                        <span class="audio-audit-badge audit-${escapeHtml(String(item.classification))}">${escapeHtml(String(classification))}</span>
                        <details class="audio-audit-evidence">
                            <summary>Why this classification?</summary>
                            <h4>Evidence used</h4>
                            <ul>${evidence}</ul>
                            <h4>Caveats</h4>
                            <ul class="audio-audit-caveats">${caveats}</ul>
                            ${item.lossless_check_detail ? `
                            <h4>Lossless check</h4>
                            <p class="audio-audit-check-detail">${escapeHtml(String(item.lossless_check_detail))}</p>
                            <p class="audio-audit-check-detail">Evidence from the audio itself, by the <a href="https://github.com/FraysKosher/flac-verifier" target="_blank" rel="noopener">FLAC Verifier</a>. A strong hint, not proof, and it never changes the classification above.</p>` : ''}
                        </details>
                    </div>
                </div>
            `;
        }

        async function loadAudioAudit(refreshFilters = true) {
            const list = document.getElementById('audioAuditList');
            const pager = document.getElementById('audioAuditPager');
            if (!list || isPeon()) return;
            if (audioAuditPollTimer) {
                clearTimeout(audioAuditPollTimer);
                audioAuditPollTimer = null;
            }
            try {
                const statusResponse = await apiFetch('/api/audio-audit');
                if (!statusResponse.ok) throw new Error('Could not load audit status');
                const status = await statusResponse.json();
                audioAuditLastStatus = status;
                renderAudioAuditStatus(status);
                renderAudioAuditCheck(status.lossless_check);
                watchAudioAuditCheck(status.lossless_check);
                renderAudioAuditSummary(status.summary);
                if (refreshFilters) populateAudioAuditFilters(status);

                if (!status.current) {
                    list.innerHTML = status.running
                        ? '<p class="watched-empty-text">Building the first report.</p>'
                        : '<p class="watched-empty-text">No completed report yet.</p>';
                    if (pager) pager.style.display = 'none';
                } else {
                    const query = audioAuditQuery();
                    const separator = query ? '&' : '';
                    const filesResponse = await apiFetch(
                        `/api/audio-audit/files?page=${audioAuditPage}&per_page=${AUDIO_AUDIT_PER_PAGE}${separator}${query}`
                    );
                    if (!filesResponse.ok) throw new Error('Could not load audit files');
                    const data = await filesResponse.json();
                    if (!data.items.length) {
                        list.innerHTML = '<p class="watched-empty-text">No files match these filters.</p>';
                    } else {
                        list.innerHTML = data.items.map(renderAudioAuditRow).join('');
                    }
                    if (pager) {
                        const info = document.getElementById('audioAuditPageInfo');
                        if (info) info.textContent = `Page ${data.page} of ${data.pages} (${Number(data.total || 0).toLocaleString()} files)`;
                        document.getElementById('audioAuditPrevBtn').disabled = data.page <= 1;
                        document.getElementById('audioAuditNextBtn').disabled = data.page >= data.pages;
                        pager.style.display = data.pages > 1 ? 'flex' : 'none';
                    }
                }

                if (status.running && currentTab === 'watched' && watchedMode === 'audit') {
                    audioAuditPollTimer = setTimeout(() => loadAudioAudit(false), 2000);
                }
            } catch (error) {
                list.innerHTML = `<p class="watched-empty-text">Could not load the audit: ${escapeHtml(error.message || 'unknown error')}</p>`;
            }
        }

        // While the lossless check works through the library, keep its line
        // current. Only the line: redrawing the list would shut whatever
        // evidence someone had open.
        function watchAudioAuditCheck(check) {
            if (audioAuditCheckTimer) clearTimeout(audioAuditCheckTimer);
            audioAuditCheckTimer = null;
            if (!check?.running || currentTab !== 'watched' || watchedMode !== 'audit') return;
            audioAuditCheckTimer = setTimeout(async () => {
                try {
                    const response = await apiFetch('/api/audio-audit');
                    if (!response.ok) return;
                    const status = await response.json();
                    renderAudioAuditCheck(status.lossless_check);
                    watchAudioAuditCheck(status.lossless_check);
                } catch (e) { /* the next page load will say */ }
            }, 30000);
        }

        // Scan Library: one library health scan feeds both Upgrades and Audit,
        // so both views carry the same button and it reads the same everywhere.
        let libraryScanPollTimer = null;

        function setLibraryScanButtons(running) {
            document.querySelectorAll('.library-scan-btn').forEach(button => {
                button.disabled = running;
                button.textContent = running ? 'Scanning...' : 'Scan Library';
            });
        }

        // The Audit view polls through loadAudioAudit, which redraws the report as
        // it goes. Everywhere else this keeps the buttons honest and refreshes the
        // upgrade candidates once a scan we saw running has finished.
        async function pollLibraryScan(sawRunning = false) {
            clearTimeout(libraryScanPollTimer);
            libraryScanPollTimer = null;
            try {
                const response = await apiFetch('/api/audio-audit');
                if (!response.ok) return;
                const status = await response.json();
                setLibraryScanButtons(!!status.running);
                if (status.running) {
                    if (currentTab === 'watched' && watchedMode === 'upgrades') {
                        libraryScanPollTimer = setTimeout(() => pollLibraryScan(true), 2000);
                    }
                    return;
                }
                if (!sawRunning) return;
                const failed = status.last_failed;
                if (failed && (!status.current || failed.completed_at > status.current.completed_at)) {
                    showToast(`Library scan failed: ${failed.error || 'unknown error'}`, true);
                } else {
                    showToast(status.current?.empty_note ? `Library scan finished. ${status.current.empty_note}` : 'Library scan finished');
                }
                if (currentTab === 'watched' && watchedMode === 'upgrades') {
                    upgradesPage = 1;
                    loadWatchedUpgrades();
                }
            } catch (error) {
                // A missed poll is not worth a toast; the next press or visit catches up.
            }
        }

        async function startLibraryScan() {
            setLibraryScanButtons(true);
            try {
                const response = await apiFetch('/api/audio-audit/scans', { method: 'POST' });
                const data = await response.json().catch(() => ({}));
                if (!response.ok) throw new Error(data.detail || 'Could not start the scan');
                showToast(data.status === 'already_running' ? 'A library scan is already running' : 'Library scan started');
                if (watchedMode === 'audit') {
                    audioAuditPage = 1;
                    loadAudioAudit();
                } else {
                    pollLibraryScan(true);
                }
            } catch (error) {
                showToast(`Could not start the library scan: ${error.message}`, true);
                setLibraryScanButtons(false);
            }
        }

        function audioAuditFiltersChanged() {
            audioAuditPage = 1;
            loadAudioAudit(false);
        }

        function changeAudioAuditPage(delta) {
            audioAuditPage = Math.max(1, audioAuditPage + delta);
            loadAudioAudit(false);
            document.getElementById('audioAudit')?.scrollIntoView({ behavior: 'smooth' });
        }

        async function exportAudioAudit(format) {
            if (!audioAuditLastStatus?.current) {
                showToast('Run an audio audit before exporting it', true);
                return;
            }
            try {
                const response = await apiFetch(`/api/audio-audit/export?${audioAuditQuery(format)}`);
                if (!response.ok) throw new Error('Export failed');
                const blob = await response.blob();
                const disposition = response.headers.get('Content-Disposition') || '';
                const match = disposition.match(/filename="([^"]+)"/);
                const filename = match ? match[1] : `musicgrabber-audio-audit.${format}`;
                const url = URL.createObjectURL(blob);
                const link = document.createElement('a');
                link.href = url;
                link.download = filename;
                document.body.appendChild(link);
                link.click();
                link.remove();
                URL.revokeObjectURL(url);
            } catch (error) {
                showToast('Could not export the audio audit', true);
            }
        }

        // Audio format segmented buttons (FLAC/Opus) and header toggle are wired
        // through setAudioFormat() - no direct sync needed here.

        // =============================================================================
        // Watched tab pills: Playlists / Upgrades / Audit / M3U Files / Retag
        //
        // Same switch as the Artists tab. Each panel loads when you look at it
        // rather than all three firing every time the tab opens, which mattered
        // little until one of them was a census of the entire music library.
        // =============================================================================

        function loadWatchedMode(mode) {
            if (mode === 'playlists') {
                loadWatchedPlaylists();
                populateSourceChips();
            } else if (mode === 'upgrades') {
                loadWatchedUpgrades();
                pollLibraryScan();
            } else if (mode === 'audit') {
                loadAudioAudit();
            }
        }

        function setWatchedMode(mode) {
            watchedMode = mode;
            showPillMode(watchedTabContainer, mode);
            if (mode !== 'audit' && audioAuditPollTimer) {
                clearTimeout(audioAuditPollTimer);
                audioAuditPollTimer = null;
            }
            if (mode !== 'upgrades' && libraryScanPollTimer) {
                clearTimeout(libraryScanPollTimer);
                libraryScanPollTimer = null;
            }
            loadWatchedMode(mode);
        }

        async function _responseDetail(resp) {
            const body = await resp.json().catch(() => null);
            return body?.detail || `HTTP ${resp.status}`;
        }

        function _formatTrackLength(seconds) {
            const s = Math.round(Number(seconds) || 0);
            if (!s) return '';
            return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
        }

        // -----------------------------------------------------------------------
        // M3U Files pill: the list
        // -----------------------------------------------------------------------

        let m3uFiles = [];

        async function loadM3uFiles() {
            const list = document.getElementById('m3uFilesList');
            if (!list) return;
            if (!m3uFiles.length) list.innerHTML = '<p class="watched-empty-text">Loading&hellip;</p>';
            try {
                const resp = await apiFetch('/api/m3u');
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const data = await resp.json();
                m3uFiles = data.playlists || [];
                const info = document.getElementById('m3uFolderInfo');
                if (info) info.textContent = `New playlists are saved in ${data.default_dir}`;
                renderM3uFiles();
            } catch (e) {
                list.innerHTML = `<p class="watched-empty-text">Could not load playlist files: ${escapeHtml(e.message || 'unknown error')}</p>`;
            }
        }

        function renderM3uFiles() {
            const list = document.getElementById('m3uFilesList');
            if (!list) return;
            if (!m3uFiles.length) {
                list.innerHTML = '<p class="watched-empty-text">No M3U files yet. Name one above, or switch on Generate M3U for a watched playlist.</p>';
                return;
            }
            list.innerHTML = m3uFiles.map((f, i) => `
                <div class="m3u-file-item">
                <button type="button" class="m3u-file-row" data-index="${i}">
                    <span class="m3u-file-icon"><i class="fa-solid fa-list-ol"></i></span>
                    <span class="m3u-file-info">
                        <span class="m3u-file-name">${escapeHtml(f.name)}${f.watched ? ' <span class="m3u-badge" title="A watched playlist rebuilds this file on every refresh">watched</span>' : ''}${f.editable === false ? ' <span class="m3u-badge" title="Filed outside the playlist folders, so it is left as it is">read-only</span>' : ''}</span>
                        <span class="m3u-file-meta">${escapeHtml(f.folder)} &middot; ${f.entries} track${f.entries === 1 ? '' : 's'}${f.missing ? ` &middot; <span class="m3u-missing-count">${f.missing} missing</span>` : ''}</span>
                    </span>
                    <span class="m3u-file-open">${f.watched || f.editable === false ? 'View' : 'Edit'}</span>
                </button>
                ${f.entries > f.missing ? `<button type="button" class="m3u-file-play" data-play="${i}" title="Play this playlist in the player" aria-label="Play ${escapeAttr(f.name)}"><i class="fa-solid fa-play"></i></button>` : ''}
                </div>`).join('');
        }

        document.getElementById('m3uFilesList')?.addEventListener('click', (e) => {
            const play = e.target.closest('.m3u-file-play');
            if (play) {
                const wanted = m3uFiles[Number(play.dataset.play)];
                if (wanted) openPlayer(wanted.path);
                return;
            }
            const row = e.target.closest('.m3u-file-row');
            const file = row && m3uFiles[Number(row.dataset.index)];
            if (file) openM3uEditor(file.path);
        });

        document.getElementById('m3uNewNameInput')?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') createM3uFile();
        });

        async function createM3uFile() {
            const input = document.getElementById('m3uNewNameInput');
            const name = (input?.value || '').trim();
            if (!name) {
                input?.focus();
                showToast('Give the playlist a name first', true);
                return;
            }
            try {
                const resp = await apiFetch('/api/m3u', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name }),
                });
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const data = await resp.json();
                input.value = '';
                showToast(`Created ${data.name}. Now give it some tracks.`);
                await loadM3uFiles();
                openM3uEditor(data.path);
            } catch (e) {
                showToast(`Could not create the playlist: ${e.message}`, true);
            }
        }

        // -----------------------------------------------------------------------
        // M3U editor
        //
        // Rows remember where they came from: `index` for an entry already in
        // the file, `file` for one added from the library. Only those go back to
        // the server, which copies kept entries out of the file byte for byte,
        // so nothing we cannot display gets mangled on the round trip.
        // -----------------------------------------------------------------------

        const m3uEditor = { path: '', name: '', watched: false, readOnly: false, mtime: '', rows: [], dirty: false, nextKey: 0 };

        async function openM3uEditor(path) {
            try {
                const resp = await apiFetch(`/api/m3u/file?path=${encodeURIComponent(path)}`);
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const data = await resp.json();
                Object.assign(m3uEditor, {
                    path: data.path,
                    name: data.name,
                    watched: !!data.watched,
                    // Filed outside the playlist folders: played, never edited.
                    readOnly: !!data.watched || data.editable === false,
                    mtime: data.mtime_ns,
                    dirty: false,
                    rows: data.entries.map(e => ({ ...e, key: m3uEditor.nextKey++ })),
                });
            } catch (e) {
                showToast(`Could not open the playlist: ${e.message}`, true);
                return;
            }
            const ro = m3uEditor.readOnly;
            document.getElementById('m3uEditorTitle').textContent = m3uEditor.name;
            const notice = document.getElementById('m3uEditorNotice');
            notice.style.display = ro ? '' : 'none';
            notice.textContent = ro
                ? (m3uEditor.watched
                    ? 'A watched playlist rebuilds this file on every refresh, so any edit here would be quietly undone. Save as Copy gives you one of your own.'
                    : 'This playlist lives outside the playlist folders, so MusicGrabber leaves it exactly as it is. Save as Copy gives you one of your own.')
                : '';
            ['m3uAddBtn', 'm3uPruneBtn', 'm3uDeleteBtn', 'm3uSaveBtn'].forEach(id => {
                document.getElementById(id).style.display = ro ? 'none' : '';
            });
            _setM3uError('');
            renderM3uEditor();
            document.getElementById('m3uEditorOverlay').style.display = 'flex';
            document.getElementById('m3uEditorList').scrollTop = 0;
        }

        function closeM3uEditor(force = false) {
            if (!force && m3uEditor.dirty && !confirm('Discard your changes to this playlist?')) return;
            m3uEditor.dirty = false;
            document.getElementById('m3uEditorOverlay').style.display = 'none';
        }

        function _setM3uError(message) {
            const el = document.getElementById('m3uEditorError');
            el.textContent = message;
            el.style.display = message ? '' : 'none';
        }

        function _markM3uDirty() {
            m3uEditor.dirty = true;
            document.getElementById('m3uSaveBtn').disabled = false;
        }

        function renderM3uEditor() {
            const ro = m3uEditor.readOnly;
            const rows = m3uEditor.rows;
            const missing = rows.filter(r => r.state === 'missing').length;
            const folder = m3uEditor.path.includes('/') ? m3uEditor.path.slice(0, m3uEditor.path.lastIndexOf('/')) : '';
            document.getElementById('m3uEditorMeta').innerHTML =
                `${escapeHtml(folder)} &middot; ${rows.length} track${rows.length === 1 ? '' : 's'}` +
                (missing ? ` &middot; <span class="m3u-missing-count">${missing} missing</span>` : '');
            document.getElementById('m3uPruneBtn').disabled = !missing;
            document.getElementById('m3uSaveBtn').disabled = !m3uEditor.dirty;

            const list = document.getElementById('m3uEditorList');
            if (!rows.length) {
                list.innerHTML = `<div class="m3u-editor-empty">${ro ? 'This playlist is empty.' : 'Empty. Add Tracks to fill it from your library.'}</div>`;
                return;
            }
            list.innerHTML = rows.map((r, i) => {
                const heading = r.title || r.label;
                const sub = [r.artist, r.album].filter(Boolean).join(' · ');
                const stateNote = r.state === 'missing'
                    ? '<span class="m3u-row-flag m3u-row-flag-missing">missing</span>'
                    : r.state === 'external'
                        ? '<span class="m3u-row-flag" title="Points outside your music folder (Navidrome or Lidarr wrote it), so it cannot be checked from here">not checked</span>'
                        : r.isNew ? '<span class="m3u-row-flag m3u-row-flag-new">new</span>' : '';
                return `<div class="m3u-row m3u-row-${r.state}" data-key="${r.key}" title="${escapeHtml(r.line || r.path || '').replace(/"/g, '&quot;')}">
                    ${ro ? '' : '<span class="m3u-drag-handle" title="Drag to reorder"><i class="fa-solid fa-grip-vertical"></i></span>'}
                    <span class="m3u-row-num">${i + 1}</span>
                    <span class="m3u-row-text">
                        <span class="m3u-row-title">${escapeHtml(heading)} ${stateNote}</span>
                        ${sub ? `<span class="m3u-row-sub">${escapeHtml(sub)}</span>` : ''}
                    </span>
                    <span class="m3u-row-duration">${_formatTrackLength(r.duration)}</span>
                    ${ro ? '' : `<span class="m3u-row-actions">
                        <button type="button" class="m3u-row-btn" data-act="up" title="Move up" ${i === 0 ? 'disabled' : ''}><i class="fa-solid fa-chevron-up"></i></button>
                        <button type="button" class="m3u-row-btn" data-act="down" title="Move down" ${i === rows.length - 1 ? 'disabled' : ''}><i class="fa-solid fa-chevron-down"></i></button>
                        <button type="button" class="m3u-row-btn m3u-row-remove" data-act="remove" title="Remove from playlist (the file stays put)"><i class="fa-solid fa-xmark"></i></button>
                    </span>`}
                </div>`;
            }).join('');
        }

        function _m3uRowIndex(key) {
            return m3uEditor.rows.findIndex(r => String(r.key) === String(key));
        }

        document.getElementById('m3uEditorList')?.addEventListener('click', (e) => {
            const btn = e.target.closest('.m3u-row-btn');
            if (!btn || m3uEditor.readOnly) return;
            const i = _m3uRowIndex(btn.closest('.m3u-row').dataset.key);
            if (i < 0) return;
            const rows = m3uEditor.rows;
            const act = btn.dataset.act;
            if (act === 'remove') {
                rows.splice(i, 1);
            } else {
                const j = act === 'up' ? i - 1 : i + 1;
                if (j < 0 || j >= rows.length) return;
                [rows[i], rows[j]] = [rows[j], rows[i]];
            }
            _markM3uDirty();
            renderM3uEditor();
            // Keep the keyboard where it was so you can keep nudging the same row.
            if (act !== 'remove') {
                document.querySelector(`#m3uEditorList .m3u-row[data-key="${rows[act === 'up' ? i - 1 : i + 1].key}"] [data-act="${act}"]`)?.focus();
            }
        });

        // Drag to reorder. Pointer events, so a finger works as well as a mouse;
        // the handle has touch-action: none, the rest of the row still scrolls.
        (function initM3uDrag() {
            const list = document.getElementById('m3uEditorList');
            if (!list) return;
            let dragged = null;
            let scrollTimer = null;
            let lastY = 0;

            function placeAt(y) {
                const others = [...list.querySelectorAll('.m3u-row:not(.m3u-row-dragging)')];
                const before = others.find(r => {
                    const box = r.getBoundingClientRect();
                    return y < box.top + box.height / 2;
                });
                if (before) {
                    if (dragged.nextElementSibling !== before) list.insertBefore(dragged, before);
                } else if (list.lastElementChild !== dragged) {
                    list.appendChild(dragged);
                }
            }

            function autoScroll() {
                const box = list.getBoundingClientRect();
                const edge = 40;
                let step = 0;
                if (lastY < box.top + edge) step = -Math.ceil((box.top + edge - lastY) / 4);
                else if (lastY > box.bottom - edge) step = Math.ceil((lastY - box.bottom + edge) / 4);
                if (step) {
                    list.scrollTop += step;
                    placeAt(lastY);
                }
            }

            list.addEventListener('pointerdown', (e) => {
                const handle = e.target.closest('.m3u-drag-handle');
                if (!handle || m3uEditor.readOnly) return;
                e.preventDefault();
                dragged = handle.closest('.m3u-row');
                dragged.classList.add('m3u-row-dragging');
                handle.setPointerCapture(e.pointerId);
                lastY = e.clientY;
                scrollTimer = setInterval(autoScroll, 16);
            });

            list.addEventListener('pointermove', (e) => {
                if (!dragged) return;
                lastY = e.clientY;
                placeAt(e.clientY);
            });

            function finish() {
                if (!dragged) return;
                clearInterval(scrollTimer);
                dragged.classList.remove('m3u-row-dragging');
                dragged = null;
                const order = [...list.querySelectorAll('.m3u-row')].map(r => r.dataset.key);
                const before = m3uEditor.rows.map(r => String(r.key)).join(',');
                if (order.join(',') !== before) {
                    const byKey = new Map(m3uEditor.rows.map(r => [String(r.key), r]));
                    m3uEditor.rows = order.map(k => byKey.get(k));
                    _markM3uDirty();
                }
                renderM3uEditor();
            }
            list.addEventListener('pointerup', finish);
            list.addEventListener('pointercancel', finish);
        })();

        function removeMissingM3uEntries() {
            const before = m3uEditor.rows.length;
            m3uEditor.rows = m3uEditor.rows.filter(r => r.state !== 'missing');
            const removed = before - m3uEditor.rows.length;
            if (!removed) return;
            _markM3uDirty();
            renderM3uEditor();
            showToast(`Removed ${removed} dead entr${removed === 1 ? 'y' : 'ies'}. Save to make it stick.`);
        }

        function addM3uEntryFromLibrary(result) {
            m3uEditor.rows.push({
                key: m3uEditor.nextKey++,
                file: result.path,
                path: result.path,
                state: 'ok',
                isNew: true,
                title: result.title || '',
                artist: result.artist || '',
                album: result.album || '',
                duration: result.duration || 0,
                label: result.relative_path.split('/').pop(),
            });
            _markM3uDirty();
            renderM3uEditor();
            const list = document.getElementById('m3uEditorList');
            list.scrollTop = list.scrollHeight;
            return true;
        }

        function _m3uEntryPicks() {
            return m3uEditor.rows.map(r => (r.file ? { file: r.file } : { index: r.index }));
        }

        async function saveM3uFile() {
            const btn = document.getElementById('m3uSaveBtn');
            btn.disabled = true;
            _setM3uError('');
            try {
                const resp = await apiFetch('/api/m3u/file', {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ path: m3uEditor.path, mtime_ns: m3uEditor.mtime, entries: _m3uEntryPicks() }),
                });
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                showToast(`Saved ${m3uEditor.name}`);
                closeM3uEditor(true);
                loadM3uFiles();
            } catch (e) {
                _setM3uError(e.message);
                btn.disabled = false;
            }
        }

        function saveM3uAsCopy() {
            // A pending editor load can finish whilst the name is being entered.
            const copy = {
                copy_from: m3uEditor.path,
                mtime_ns: m3uEditor.mtime,
                entries: _m3uEntryPicks(),
            };
            openWatchedNameDialog({
                title: 'Save playlist as copy',
                hint: 'Choose a name for the new playlist.',
                initialName: `${m3uEditor.name} (copy)`,
            }, async name => {
                _setM3uError('');
                const resp = await apiFetch('/api/m3u', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name, ...copy }),
                });
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const data = await resp.json();
                showToast(`Saved a copy as ${data.name}`);
                m3uEditor.dirty = false;
                loadM3uFiles();
                openM3uEditor(data.path);
            });
        }

        async function deleteM3uFile() {
            if (!confirm(`Move the playlist "${m3uEditor.name}" to the trash? Only the playlist file goes; every track it lists stays exactly where it is.`)) return;
            try {
                const resp = await apiFetch(`/api/m3u/file?path=${encodeURIComponent(m3uEditor.path)}`, { method: 'DELETE' });
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                showToast(`${m3uEditor.name} is in the trash. Restore it from Queue if you change your mind.`);
                closeM3uEditor(true);
                loadM3uFiles();
            } catch (e) {
                _setM3uError(e.message);
            }
        }

        // -----------------------------------------------------------------------
        // Library picker: find a file you already own
        //
        // Shared by the M3U editor (add tracks, picker stays open) and by
        // missing watched tracks (match one, picker closes). onPick returns
        // false to keep the picker open, for "are you sure?" moments.
        // -----------------------------------------------------------------------

        const libraryPicker = { onPick: null, keepOpen: false, timer: null, seq: 0, results: [] };

        function openLibraryPicker({ onPick, keepOpen = false, query = '', title = 'Pick from Your Library', meta = '' }) {
            Object.assign(libraryPicker, { onPick, keepOpen, results: [] });
            document.getElementById('libraryPickerTitle').textContent = title;
            document.getElementById('libraryPickerMeta').textContent = meta;
            const input = document.getElementById('libraryPickerInput');
            input.value = query;
            document.getElementById('libraryPickerOverlay').style.display = 'flex';
            input.focus();
            input.select();
            searchLibraryPicker(query);
        }

        function closeLibraryPicker() {
            clearTimeout(libraryPicker.timer);
            libraryPicker.seq++;
            document.getElementById('libraryPickerOverlay').style.display = 'none';
        }

        async function searchLibraryPicker(query) {
            const box = document.getElementById('libraryPickerResults');
            const seq = ++libraryPicker.seq;
            if (query.trim().length < 2) {
                libraryPicker.results = [];
                box.innerHTML = '<div class="m3u-editor-empty">Type a couple of letters: artist, title, album, or folder. Every word has to match somewhere.</div>';
                return;
            }
            try {
                const resp = await apiFetch(`/api/library/search?q=${encodeURIComponent(query)}`);
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const data = await resp.json();
                if (seq !== libraryPicker.seq) return;
                libraryPicker.results = data.results || [];
                if (!data.index_ready) {
                    box.innerHTML = '<div class="m3u-editor-empty">The library index is still being built. Give it a few minutes and try again.</div>';
                    return;
                }
                if (!libraryPicker.results.length) {
                    box.innerHTML = '<div class="m3u-editor-empty">Nothing in your library matches that.</div>';
                    return;
                }
                box.innerHTML = libraryPicker.results.map((r, i) => {
                    const name = r.relative_path.split('/').pop();
                    const sub = [r.artist, r.album, (r.codec || '').toUpperCase(), _formatTrackLength(r.duration)].filter(Boolean).join(' · ');
                    return `<button type="button" class="library-picker-row" data-index="${i}">
                        <span class="library-picker-title">${escapeHtml(r.title || name)}</span>
                        ${sub ? `<span class="library-picker-sub">${escapeHtml(sub)}</span>` : ''}
                        <span class="library-picker-path">${escapeHtml(r.relative_path)}</span>
                    </button>`;
                }).join('');
            } catch (e) {
                if (seq === libraryPicker.seq) {
                    box.innerHTML = `<div class="m3u-editor-empty">Search failed: ${escapeHtml(e.message)}</div>`;
                }
            }
        }

        async function _pickLibraryResult(index, row) {
            const result = libraryPicker.results[index];
            if (!result || !libraryPicker.onPick || row?.classList.contains('library-picker-busy')) return;
            // Say something the moment a row is picked, however long the answer takes.
            row?.classList.add('library-picker-busy');
            let keep;
            try {
                keep = await libraryPicker.onPick(result);
            } finally {
                row?.classList.remove('library-picker-busy');
            }
            if (keep === false) return;
            if (libraryPicker.keepOpen) {
                row?.classList.add('library-picker-picked');
            } else {
                closeLibraryPicker();
            }
        }

        document.getElementById('libraryPickerInput')?.addEventListener('input', (e) => {
            clearTimeout(libraryPicker.timer);
            libraryPicker.timer = setTimeout(() => searchLibraryPicker(e.target.value), 200);
        });

        document.getElementById('libraryPickerInput')?.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                closeLibraryPicker();
            } else if (e.key === 'Enter' && libraryPicker.results.length) {
                _pickLibraryResult(0, document.querySelector('#libraryPickerResults .library-picker-row'));
            }
        });

        document.getElementById('libraryPickerResults')?.addEventListener('click', (e) => {
            const row = e.target.closest('.library-picker-row');
            if (row) _pickLibraryResult(Number(row.dataset.index), row);
        });

        // -----------------------------------------------------------------------
        // Missing watched track -> a file you already have
        // -----------------------------------------------------------------------

        function _looseKey(text) {
            return String(text || '').toLowerCase().replace(/\(.*?\)|\[.*?\]/g, '').replace(/[^\p{L}\p{N}]+/gu, '');
        }

        function _looselySame(a, b) {
            const x = _looseKey(a);
            const y = _looseKey(b);
            return !x || !y || x.includes(y) || y.includes(x);
        }

        function matchMissingTrackFromLibrary(playlistId, trackHash, artist, title, rowId) {
            // Brackets and featured credits make the every-word search too picky
            // to be a helpful starting point, so they are left off the prefill.
            const clean = (s) => String(s || '').replace(/\(.*?\)|\[.*?\]/g, ' ').replace(/\b(feat|ft|featuring)\b.*$/i, ' ').trim();
            openLibraryPicker({
                title: 'Match from Your Library',
                meta: `Missing: ${artist} – ${title}`,
                query: `${clean(artist)} ${clean(title)}`.replace(/\s+/g, ' ').trim(),
                onPick: async (result) => {
                    if ((result.title && !_looselySame(result.title, title)) || (result.artist && !_looselySame(result.artist, artist))) {
                        const tagged = `${result.artist || '?'} - ${result.title || '?'}`;
                        if (!confirm(`That file is tagged "${tagged}", not "${artist} - ${title}". Use it for this playlist anyway?`)) return false;
                    }
                    const row = document.getElementById(rowId);
                    const actions = row?.querySelector('.track-list-actions') || row?.lastElementChild;
                    const before = actions?.innerHTML;
                    if (actions) actions.innerHTML = '<span class="track-status-chip track-status-pending">linking&hellip;</span>';
                    try {
                        const resp = await apiFetch(
                            `/api/watched-playlists/${encodeURIComponent(playlistId)}/tracks/${encodeURIComponent(trackHash)}/match`,
                            {
                                method: 'POST',
                                headers: { 'Content-Type': 'application/json' },
                                body: JSON.stringify({ path: result.path }),
                            }
                        );
                        if (!resp.ok) throw new Error(await _responseDetail(resp));
                    } catch (e) {
                        if (actions) actions.innerHTML = before;
                        showToast(`Could not match it: ${e.message}`, true);
                        return false;
                    }
                    // Linked already; the M3U catches up in the background.
                    showToast(`Matched ${artist} – ${title} to a file you already had`);
                    if (actions) actions.innerHTML = '<span class="track-status-chip track-status-ok">&#10003; matched</span>';
                    // The card's "can no longer be found" count comes from the same
                    // rows, so this is what makes the warning go once the last is done.
                    loadWatchedPlaylists(false);
                    return true;
                },
            });
        }

        // -----------------------------------------------------------------------
        // Retag pill: apply a MusicBrainz release to an album folder, or to one
        // file of it (GitLab #114)
        //
        // All that lives here is what was chosen: the folder or the file, the
        // release, and the per-field policy. The server works the plan out again
        // on Apply rather than trusting this page's copy, which may be a coffee
        // break out of date. A folder holding more than one album (Singles/Artist)
        // is retagged one file at a time, or a ticked handful from one release;
        // the server leaves alone any of them that are not on it.
        // -----------------------------------------------------------------------

        // policy, cover and names hold only what was changed for this retag; the
        // server fills the rest from the saved defaults (retagState.defaults).
        const retagState = {
            folder: '', file: '', mixed: false, files: [],
            ticked: [], selected: [], cover: '', names: '', coverKey: '', coverSeq: 0, trackMbid: '',
            recordingMbid: '', releaseMbid: '', policy: {}, plan: null, pressings: [], seq: 0, lookupSeq: 0,
            defaults: null,
        };
        const RETAG_GROUP_NAMES = { album: 'Album', ids: 'MusicBrainz IDs', release: 'Release details' };

        function loadRetagMode() {
            if (!retagState.folder && !retagState.file) document.getElementById('retagFolderInput')?.focus();
            _loadRetagDefaults();
        }

        async function _loadRetagDefaults() {
            try {
                const resp = await apiFetch('/api/retag/defaults');
                if (resp.ok) retagState.defaults = await resp.json();
            } catch (e) {
                retagState.defaults = null;
            }
            _renderRetagDefaults();
        }

        function _renderRetagDefaults() {
            const d = retagState.defaults;
            const locked = Boolean(d?.locked);
            const save = document.getElementById('retagSaveDefaultsBtn');
            const reset = document.getElementById('retagResetDefaultsBtn');
            if (!save || !reset) return;
            save.disabled = locked || !retagState.plan;
            reset.disabled = locked || !d?.saved;
            document.getElementById('retagDefaultsNote').textContent = locked
                ? 'RETAG_DEFAULT_POLICY in your Docker settings decides the defaults, so they are changed there. You can still change anything for this retag.'
                : d?.saved ? 'Your saved defaults are in use. Save as default replaces them with what is chosen here, cover included; Reset goes back to the built-in ones.'
                : 'Save as default keeps these fields, the artist names, and the cover choice for every retag after this one.';
        }

        function pickRetagFolder() {
            openLibraryPicker({
                title: 'Pick a track from your library',
                meta: 'Open its album folder, or retag the track directly if it lives in a shared folder.',
                onPick: async (result) => {
                    const file = result.relative_path;
                    if (!file) return false;
                    const parts = file.split('/');
                    const name = parts.pop();
                    document.getElementById('retagFolderInput').value = parts.join('/');
                    if (!parts.length) return openRetagFile(file);
                    const data = await loadRetagFolder();
                    if (data === false) return openRetagFile(file);
                    // A folder of singles has no album to retag; the track picked is the point.
                    if (data?.mixed && data.folder === retagState.folder) await selectRetagFile(name);
                },
            });
        }

        function _clearRetagPreview() {
            retagState.seq++;
            retagState.releaseMbid = '';
            retagState.trackMbid = '';
            retagState.plan = null;
            _dropRetagCoverImages();
            document.getElementById('retagPreviewStep').hidden = true;
        }

        function _resetRetagRelease() {
            retagState.lookupSeq++;
            _clearRetagPreview();
            retagState.pressings = [];
            document.getElementById('retagGroups').innerHTML = '';
            document.getElementById('retagPressings').innerHTML = '';
        }

        function _resetRetagTarget() {
            _resetRetagRelease();
            Object.assign(retagState, {
                folder: '', file: '', mixed: false, files: [], ticked: [], selected: [], policy: {}, cover: '',
                names: '', recordingMbid: '',
            });
            document.getElementById('retagCoverChoice').value = retagState.defaults?.cover || 'keep';
            document.getElementById('retagNamesChoice').value = retagState.defaults?.names || 'credited';
            document.getElementById('retagReleaseStep').hidden = true;
            document.getElementById('retagFilesBox').hidden = true;
        }

        async function openRetagFile(file) {
            _resetRetagTarget();
            const lookupSeq = retagState.lookupSeq;
            const info = document.getElementById('retagFolderInfo');
            info.textContent = 'Reading the file…';
            try {
                const resp = await apiFetch(`/api/retag/file?file=${encodeURIComponent(file)}`);
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const data = await resp.json();
                if (lookupSeq !== retagState.lookupSeq) return;
                if (!data.writable) throw new Error('This file format cannot be tagged here.');
                info.textContent = '';
                await _startRetagFile(data.file, data);
            } catch (e) {
                if (lookupSeq === retagState.lookupSeq) info.textContent = `Could not open that file: ${e.message}`;
            }
        }

        async function loadRetagFolder(folder = document.getElementById('retagFolderInput').value.trim().replace(/^\/+|\/+$/g, '')) {
            const info = document.getElementById('retagFolderInfo');
            if (!folder) {
                showToast('Choose an album folder first', true);
                return;
            }
            _resetRetagTarget();
            const lookupSeq = retagState.lookupSeq;
            info.textContent = 'Reading the folder…';
            try {
                const resp = await apiFetch(`/api/retag/folder?folder=${encodeURIComponent(folder)}`);
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const data = await resp.json();
                if (lookupSeq !== retagState.lookupSeq) return;
                Object.assign(retagState, {
                    folder: data.folder, mixed: Boolean(data.mixed), files: data.files || [],
                });
                _renderRetagFiles();
                if (data.mixed) {
                    info.textContent = `Shared folder with ${data.track_count} track(s). Pick one file to retag, or tick several from one release.`;
                    return data;
                }
                const ids = Object.keys(data.album_ids || {});
                const idText = ids.length === 0 ? 'no MusicBrainz album ID yet'
                    : ids.length === 1 ? 'one MusicBrainz album ID' : `${ids.length} different MusicBrainz album IDs`;
                const current = data.suggested_release
                    ? ` Currently points at ${data.suggested_release.title}${data.suggested_release.date ? ` (${data.suggested_release.date})` : ''}.`
                    : '';
                info.textContent = `${data.track_count} track(s), ${data.artist} – ${data.album}, ${idText}.${current}`;
                _showRetagTarget();
                document.getElementById('retagReleaseInput').value = [data.artist, data.album].filter(Boolean).join(' ');
                if (data.suggested_release_mbid) {
                    await loadRetagPressings({ url: `https://musicbrainz.org/release/${data.suggested_release_mbid}` });
                }
                return data;
            } catch (e) {
                if (lookupSeq === retagState.lookupSeq) {
                    info.textContent = `Could not open that folder: ${e.message}`;
                    return false;
                }
            }
        }

        function _renderRetagFiles() {
            const box = document.getElementById('retagFilesBox');
            box.hidden = !retagState.files.length;
            box.open = retagState.mixed || Boolean(retagState.file) || retagState.selected.length > 0;
            document.getElementById('retagFilesSummary').textContent = retagState.mixed
                ? 'Pick the file to retag, or tick several' : 'Or retag one file, or a few, at a time';
            const chosen = retagState.file.split('/').pop();
            const taggable = retagState.files.filter(f => !f.unsupported);
            document.getElementById('retagFiles').innerHTML = retagState.files.map(f => {
                const selected = retagState.file && f.name === chosen ? ' retag-selected' : '';
                const sub = f.unsupported ? 'Cannot be tagged here'
                    : [f.artist, f.album].filter(Boolean).join(' · ') || 'No tags to speak of';
                const tick = f.unsupported ? '' : `<input type="checkbox" aria-label="Select ${escapeAttr(f.name)}"
                    ${retagState.ticked.includes(f.name) ? 'checked' : ''} ${uiAction('toggleRetagFile', [f.name], 'change')}>`;
                return `<div class="retag-pick">
                    ${tick}
                    <button type="button" class="library-picker-row${selected}" ${uiAction('selectRetagFile', [f.name])}${f.unsupported ? ' disabled' : ''}>
                        <span class="library-picker-title">${escapeHtml(f.title || f.name)}</span>
                        <span class="library-picker-sub">${escapeHtml(sub)}</span>
                        <span class="library-picker-path">${escapeHtml(f.name)}</span>
                    </button>
                </div>`;
            }).join('');
            const count = retagState.ticked.length;
            const all = document.getElementById('retagSelectAll');
            all.checked = taggable.length > 0 && count === taggable.length;
            all.disabled = !taggable.length;
            const btn = document.getElementById('retagSelectedBtn');
            btn.disabled = count < 2;
            btn.textContent = count ? `Retag selected (${count})` : 'Retag selected';
        }

        function toggleRetagFile(name, on) {
            retagState.ticked = retagState.ticked.filter(n => n !== name);
            if (on) retagState.ticked.push(name);
            _renderRetagFiles();
        }

        function toggleRetagAll(on) {
            retagState.ticked = on ? retagState.files.filter(f => !f.unsupported).map(f => f.name) : [];
            _renderRetagFiles();
        }

        function _showRetagTarget() {
            const name = retagState.file.split('/').pop();
            const count = retagState.selected.length;
            document.getElementById('retagTargetInfo').textContent = count
                ? `${count} files from ${retagState.folder}, tagged from one release. Any that are not on it are left alone.`
                : retagState.file
                ? `Retagging one file: ${name}. It has to be on the release you pick; the rest of the folder is left alone.`
                : 'Retagging the whole folder.';
            document.getElementById('retagWholeFolder').hidden = !retagState.folder
                || !(retagState.file || count) || retagState.mixed;
            document.getElementById('retagReleaseStep').hidden = false;
        }

        async function selectRetagFile(name) {
            const row = retagState.files.find(f => f.name === name);
            if (!row || row.unsupported || !retagState.folder) return;
            await _startRetagFile(`${retagState.folder}/${name}`, row);
        }

        async function _startRetagFile(file, row) {
            _resetRetagRelease();
            retagState.file = file;
            retagState.recordingMbid = '';
            retagState.selected = [];
            _renderRetagFiles();
            _showRetagTarget();
            document.getElementById('retagReleaseInput').value = [row.artist, row.album].filter(Boolean).join(' ');
            await loadRetagRecordings();
        }

        // Several ticked files from one folder, all tagged from the one release.
        // There is no recordings lookup for a handful; search by name or paste a link.
        function retagSelectedFiles() {
            if (retagState.ticked.length < 2 || !retagState.folder) return;
            _resetRetagRelease();
            const rows = retagState.files.filter(f => retagState.ticked.includes(f.name));
            retagState.file = '';
            retagState.recordingMbid = '';
            retagState.selected = rows.map(f => `${retagState.folder}/${f.name}`);
            _renderRetagFiles();
            _showRetagTarget();
            document.getElementById('retagReleaseInput').value = [rows[0].artist, rows[0].album].filter(Boolean).join(' ');
            document.getElementById('retagReleaseInput').focus();
        }

        async function backToRetagFolder() {
            if (!retagState.folder || retagState.mixed) return;
            document.getElementById('retagFolderInput').value = retagState.folder;
            await loadRetagFolder(retagState.folder);
        }

        // The albums a song is on: the file's own recording, or a pasted recording link.
        async function loadRetagRecordings(recording = '') {
            const file = retagState.file;
            const lookupSeq = ++retagState.lookupSeq;
            const box = document.getElementById('retagGroups');
            box.innerHTML = '<p class="watched-empty-text">Asking MusicBrainz which albums this song is on…</p>';
            const query = recording ? `recording=${encodeURIComponent(recording)}` : `file=${encodeURIComponent(file)}`;
            try {
                const resp = await apiFetch(`/api/retag/recordings?${query}`);
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const groups = ((await resp.json()).groups || []).filter(g => g.release_group_mbid);
                if (lookupSeq !== retagState.lookupSeq) return;
                if (!groups.length) {
                    box.innerHTML = '<p class="watched-empty-text">MusicBrainz knows the song but not an album it is on. Search for the album by name, or paste a link.</p>';
                    return;
                }
                _renderRetagGroups(groups.map(g => {
                    const kind = [g.primary_type, ...(g.secondary_types || [])].filter(Boolean).join(', ');
                    return { ...g, text: [g.title, g.artist, (g.first_release_date || '').slice(0, 4), kind,
                        `${g.releases.length} release(s)`].filter(Boolean).join(' · ') };
                }), 'This song is on these. Pick the one it came from; then the exact pressing.');
            } catch (e) {
                if (lookupSeq === retagState.lookupSeq) {
                    box.innerHTML = `<p class="watched-empty-text">Could not look the song up: ${escapeHtml(e.message)} Search for the album by name instead.</p>`;
                }
            }
        }

        function _retagTarget() {
            if (retagState.selected.length) return { files: retagState.selected };
            return retagState.file ? { file: retagState.file } : { folder: retagState.folder };
        }

        async function searchRetagRelease() {
            const query = document.getElementById('retagReleaseInput').value.trim();
            if (!query || (!retagState.file && !retagState.folder)) return;
            _resetRetagRelease();
            const lookupSeq = retagState.lookupSeq;
            const recording = query.match(/musicbrainz\.org\/recording\/([0-9a-f-]{36})/i);
            if (recording) {
                // One file: it is this recording, whatever its tags say, so the
                // release's track is found by ID. Several: just which albums.
                retagState.recordingMbid = retagState.file ? recording[1].toLowerCase() : '';
                await loadRetagRecordings(query);
                return;
            }
            retagState.recordingMbid = '';
            if (/musicbrainz\.org\//i.test(query)) {
                await loadRetagPressings({ url: query });
                return;
            }
            const box = document.getElementById('retagGroups');
            box.innerHTML = '<p class="watched-empty-text">Asking MusicBrainz…</p>';
            try {
                const resp = await apiFetch(`/api/albums/search-release?q=${encodeURIComponent(query)}`);
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const groups = (await resp.json()).releases || [];
                if (lookupSeq !== retagState.lookupSeq) return;
                if (!groups.length) {
                    box.innerHTML = '<p class="watched-empty-text">MusicBrainz has nothing by that name. Try fewer words, or paste a link.</p>';
                    return;
                }
                _renderRetagGroups(groups.map(g => ({
                    ...g, text: [g.title, g.artist, g.year, g.primary_type].filter(Boolean).join(' · '),
                })), 'Which album is it?');
            } catch (e) {
                if (lookupSeq === retagState.lookupSeq) {
                    box.innerHTML = `<p class="watched-empty-text">Search failed: ${escapeHtml(e.message)}</p>`;
                }
            }
        }

        // Popular albums have dozens of pressings, so they share a dropdown. The ones
        // with as many songs as the folder go first, or failing that the biggest that
        // fits in it: thirteen songs and a bonus track are still the thirteen-song album.
        function _retagPressingText(p, showTitle) {
            const label = [(p.labels || []).join(', '), (p.catalogue_numbers || []).join(', ')].filter(Boolean).join(' ');
            const songs = p.audio_track_count;
            return [p.date || 'No date', p.country, (p.formats || []).filter(Boolean).join(' + '),
                songs && songs !== p.track_count ? `${songs} audio tracks, ${p.track_count} in all` : `${p.track_count} tracks`, showTitle && p.title, label,
                p.status !== 'Official' && p.status, p.disambiguation].filter(Boolean).join(' · ');
        }

        function _renderRetagPressings() {
            const box = document.getElementById('retagPressings');
            const pressings = retagState.pressings;
            if (!pressings.length) {
                box.innerHTML = '<p class="watched-empty-text">MusicBrainz lists no releases there.</p>';
                return;
            }
            const showTitle = new Set(pressings.map(p => p.title)).size > 1;
            const options = list => list.map(p => `<option value="${escapeAttr(p.release_mbid)}">${escapeHtml(_retagPressingText(p, showTitle))}</option>`).join('');
            const count = retagState.file || retagState.selected.length ? 0 : retagState.files.length;
            const closest = Math.max(0, ...pressings.map(p => p.audio_track_count).filter(n => n <= count));
            const likely = pressings.filter(p => closest && p.audio_track_count === closest);
            const rest = pressings.filter(p => !likely.includes(p));
            const heading = closest === count ? 'Same number of tracks as your folder' : 'Closest to your folder';
            const prompt = retagState.file ? 'Pick the pressing to tag this file from.'
                : 'Pick the pressing your files are. The track count is usually the giveaway.';
            box.innerHTML = `<label class="watched-schedule-info" for="retagPressingSelect">${prompt}</label>
                <select id="retagPressingSelect" class="watched-select" ${uiAction('selectRetagPressing', [], 'change')}>
                    <option value="" selected disabled>Choose a pressing (${pressings.length})&hellip;</option>
                    ${likely.length && rest.length ? `<optgroup label="${heading}">${options(likely)}</optgroup>
                    <optgroup label="Other track counts">${options(rest)}</optgroup>` : options(pressings)}
                </select>
                <p id="retagPressingDetail" class="watched-schedule-info" hidden></p>`;
        }

        // A closed dropdown cuts long text short on a phone, so the pick is spelt out below it.
        function _showRetagPressing() {
            const picked = retagState.pressings.find(p => p.release_mbid === retagState.releaseMbid);
            const detail = document.getElementById('retagPressingDetail');
            if (!detail) return;
            document.getElementById('retagPressingSelect').value = picked?.release_mbid || '';
            detail.hidden = !picked;
            detail.textContent = picked ? `${picked.title}${picked.artist ? ` by ${picked.artist}` : ''} · ${_retagPressingText(picked, false)}` : '';
        }

        function _renderRetagGroups(groups, prompt) {
            document.getElementById('retagGroups').innerHTML = `<label class="watched-schedule-info" for="retagGroupSelect">${prompt}</label>
                <select id="retagGroupSelect" class="watched-select" ${uiAction('loadRetagGroup', [], 'change')}>
                    <option value="" selected disabled>Choose an album (${groups.length})&hellip;</option>
                    ${groups.map(g => `<option value="${escapeAttr(g.release_group_mbid)}">${escapeHtml(g.text)}</option>`).join('')}
                </select>`;
        }

        async function loadRetagPressings(params) {
            const lookupSeq = ++retagState.lookupSeq;
            _clearRetagPreview();
            retagState.pressings = [];
            const box = document.getElementById('retagPressings');
            box.innerHTML = '<p class="watched-empty-text">Fetching the pressings…</p>';
            try {
                const resp = await apiFetch(`/api/retag/pressings?${new URLSearchParams(params)}`);
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const data = await resp.json();
                if (lookupSeq !== retagState.lookupSeq) return;
                retagState.pressings = data.pressings || [];
                _renderRetagPressings();
                if (data.selected_release_mbid) await selectRetagPressing(data.selected_release_mbid);
            } catch (e) {
                if (lookupSeq === retagState.lookupSeq) {
                    box.innerHTML = `<p class="watched-empty-text">Could not list the pressings: ${escapeHtml(e.message)}</p>`;
                }
            }
        }

        async function selectRetagPressing(mbid) {
            retagState.releaseMbid = mbid;
            retagState.trackMbid = '';
            _showRetagPressing();
            await previewRetag();
        }

        function setRetagPolicy(key, value) {
            retagState.policy[key] = value;
            previewRetag();
        }

        function setRetagCover(value) {
            retagState.cover = value;
            previewRetag();
        }

        function setRetagTrack(value) {
            retagState.trackMbid = value;
            previewRetag();
        }

        function setRetagNames(value) {
            retagState.names = value;
            if (retagState.plan) previewRetag();
        }

        async function saveRetagDefaults() {
            const plan = retagState.plan;
            if (!plan) return;
            try {
                const resp = await apiFetch('/api/retag/defaults', {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ policy: plan.policy, cover: plan.cover?.choice || 'keep', names: plan.names || 'credited' }),
                });
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                retagState.defaults = await resp.json();
                showToast('Saved as your retag defaults');
            } catch (e) {
                showToast(`Could not save the defaults: ${e.message}`, true);
            }
            _renderRetagDefaults();
        }

        async function resetRetagDefaults() {
            try {
                const resp = await apiFetch('/api/retag/defaults', { method: 'DELETE' });
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                retagState.defaults = await resp.json();
                Object.assign(retagState, { policy: {}, cover: '', names: '' });
                showToast('Back to the built-in retag defaults');
            } catch (e) {
                showToast(`Could not reset the defaults: ${e.message}`, true);
            }
            _renderRetagDefaults();
            if (retagState.plan) await previewRetag();
        }

        // Which release track one file is: the person's pick, else the preview's best guess,
        // which they have seen preselected in the picker by the time they press Apply.
        // A file the release knows by no name has no guess, and Apply waits for a pick.
        function _retagTrackMbid() {
            if (!retagState.file) return undefined;
            return retagState.trackMbid || retagState.plan?.track_choice?.track_mbid || undefined;
        }

        function _retagLength(seconds) {
            if (!seconds) return '';
            const s = Math.round(seconds);
            return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
        }

        // The same title twice on one release (an original and its remix, say): ask which.
        // Or no track by the file's name at all: offer the whole tracklist.
        function _retagTrackPicker(choice) {
            if (!choice) return '';
            const discs = new Set(choice.options.map(o => o.disc)).size > 1;
            const none = choice.track_mbid ? '' : '<option value="" selected disabled>Choose a track…</option>';
            const options = none + choice.options.map(o => {
                const where = discs ? `Disc ${o.disc}, track ${o.position}` : `Track ${o.position}`;
                const length = o.length ? ` (${_retagLength(o.length)})` : '';
                return `<option value="${escapeHtml(o.track_mbid)}"${o.track_mbid === choice.track_mbid ? ' selected' : ''}>${escapeHtml(`${where}: ${o.title}${length}`)}</option>`;
            }).join('');
            const yours = choice.length ? `Your file runs ${_retagLength(choice.length)}. ` : '';
            const note = {
                position: `Picked by your file's own track number. ${yours}Change it if that is wrong.`,
                length: `${yours}Picked as the nearest in length; change it if that is wrong.`,
                '': `${yours}They are too close to tell apart by length, so have a listen and pick the right one.`,
            }[choice.basis];
            const n = choice.options.length;
            const question = choice.unmatched
                ? `No track on this release is called “${choice.file_title || 'that'}”, which happens when it is in another script or part of a medley.`
                : choice.same_recording ? `This recording is on the release ${n} times.`
                : `The release has ${n} tracks called “${choice.options[0].title}”.`;
            return `<div class="retag-track-choice">
                <label class="retag-policy-field">
                    <span>${escapeHtml(question)} Which is this file?</span>
                    <select class="watched-select" ${uiAction('setRetagTrack', [], 'change')}>${options}</select>
                </label>
                ${note ? `<p class="${choice.basis ? 'retag-kept' : 'retag-warning'}">${escapeHtml(note)}</p>` : ''}
            </div>`;
        }

        async function previewRetag() {
            if ((!retagState.file && !retagState.folder) || !retagState.releaseMbid) return;
            if (retagState.mixed && !retagState.file && !retagState.selected.length) return;
            const seq = ++retagState.seq;
            const step = document.getElementById('retagPreviewStep');
            const preview = document.getElementById('retagPreview');
            const applyBtn = document.getElementById('retagApplyBtn');
            step.hidden = false;
            applyBtn.disabled = true;
            preview.innerHTML = '<p class="watched-empty-text">Comparing every track with the release…</p>';
            try {
                const resp = await apiFetch('/api/retag/preview', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        ..._retagTarget(), release_mbid: retagState.releaseMbid,
                        policy: retagState.policy, cover: retagState.cover || undefined,
                        names: retagState.names || undefined,
                        track_mbid: retagState.file ? retagState.trackMbid || undefined : undefined,
                        recording_mbid: retagState.file ? retagState.recordingMbid || undefined : undefined,
                    }),
                });
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const plan = await resp.json();
                if (seq !== retagState.seq) return;
                retagState.plan = plan;
                renderRetagPlan(plan);
            } catch (e) {
                if (seq === retagState.seq) {
                    retagState.plan = null;
                    preview.innerHTML = `<p class="watched-empty-text">Could not preview: ${escapeHtml(e.message)}</p>`;
                }
            }
        }

        function _retagChange(label, field) {
            const old = escapeHtml(field.old || '(blank)');
            const now = escapeHtml(field.new);
            const name = `<span class="retag-field">${escapeHtml(label)}</span>`;
            if (field.action === 'write') {
                return `<li>${name} <span class="retag-old">${old}</span> &rarr; <span class="retag-new">${now}</span></li>`;
            }
            if (field.action === 'clear') {
                return `<li>${name} <span class="retag-old">${old}</span> &rarr; <span class="retag-new">removed</span></li>`;
            }
            // Kept, although the release says otherwise: worth seeing, not doing.
            return `<li class="retag-kept">${name} kept ${old}${field.new ? `, release says ${now}` : ''}</li>`;
        }

        // What happens to a file's picture, shown only when the choice is not Keep.
        function _retagCoverNote(f, choice) {
            const action = f.cover?.action;
            if (choice === 'keep' || !action || action === 'none') return '';
            const name = '<span class="retag-field">Cover</span>';
            if (action === 'write') return `<li>${name} <span class="retag-new">${f.cover.had ? 'replaced' : 'added'}</span></li>`;
            if (action === 'clear') return `<li>${name} <span class="retag-new">removed</span></li>`;
            return `<li class="retag-kept">${name} ${action === 'same' ? 'unchanged' : 'kept'}</li>`;
        }

        // The images sit behind the app's sign-in, which an <img src> cannot
        // send, so they come through apiFetch. Read as data: URLs, because the
        // page's CSP allows those for images and not blob:.
        async function _retagImage(url) {
            const resp = await apiFetch(url);
            if (!resp.ok) return '';
            const blob = await resp.blob();
            return new Promise((resolve, reject) => {
                const reader = new FileReader();
                reader.onload = () => resolve(reader.result);
                reader.onerror = () => reject(reader.error);
                reader.readAsDataURL(blob);
            });
        }

        function _dropRetagCoverImages() {
            retagState.coverKey = '';
        }

        function _retagCoverFigure(url, label) {
            const picture = url ? `<img src="${url}" alt="${escapeAttr(label)}">` : '<div class="retag-cover-none">No cover</div>';
            return `<figure class="retag-cover">${picture}<figcaption>${escapeHtml(label)}</figcaption></figure>`;
        }

        async function _renderRetagCover(plan) {
            const box = document.getElementById('retagCoverCompare');
            const mbid = retagState.releaseMbid;
            if (plan.cover?.choice !== 'replace' || !mbid) {
                box.hidden = true;
                _dropRetagCoverImages();
                return;
            }
            const first = retagState.selected[0] || retagState.file
                || `${retagState.folder}/${(plan.files.find(f => !f.unsupported) || {}).name || ''}`;
            const key = `${mbid}|${first}`;
            if (key === retagState.coverKey && !box.hidden) return;
            _dropRetagCoverImages();
            retagState.coverKey = key;
            const seq = ++retagState.coverSeq;
            box.hidden = false;
            box.innerHTML = '<p class="watched-empty-text">Fetching the covers…</p>';
            try {
                const [current, next] = await Promise.all([
                    _retagImage(`/api/player/art?path=${encodeURIComponent(first)}`).catch(() => ''),
                    plan.cover.found ? _retagImage(`/api/retag/cover?release_mbid=${encodeURIComponent(mbid)}`).catch(() => '') : '',
                ]);
                if (seq !== retagState.coverSeq) return;
                box.innerHTML = _retagCoverFigure(current, 'Current')
                    + _retagCoverFigure(next, next ? `New: ${plan.cover.source || 'release cover'}` : 'New: none found');
            } catch (e) {
                if (seq === retagState.coverSeq) box.hidden = true;
            }
        }

        function renderRetagPlan(plan) {
            const r = plan.release;
            document.getElementById('retagReleaseInfo').textContent =
                `${r.title} by ${r.artist}: ${[r.date, r.country, (r.formats || []).filter(Boolean).join(' + '), `${r.track_count} tracks`].filter(Boolean).join(', ')}.`;

            const labels = Object.fromEntries(plan.fields.map(f => [f.key, f.label]));
            document.getElementById('retagPolicy').innerHTML = Object.entries(RETAG_GROUP_NAMES).map(([group, title]) => `
                <div class="retag-policy-group">
                    <h4 class="retag-policy-title">${escapeHtml(title)}</h4>
                    ${plan.fields.filter(f => f.group === group).map(f => `
                        <label class="retag-policy-field">
                            <span>${escapeHtml(f.label)}</span>
                            <select class="watched-select" ${uiAction('setRetagPolicy', [f.key], 'change')}>
                                ${['keep', 'overwrite', 'clear'].map(v => `<option value="${v}"${plan.policy[f.key] === v ? ' selected' : ''}>${v[0].toUpperCase() + v.slice(1)}</option>`).join('')}
                            </select>
                        </label>`).join('')}
                </div>`).join('');

            document.getElementById('retagCoverChoice').value = plan.cover?.choice || 'keep';
            document.getElementById('retagNamesChoice').value = plan.names || 'credited';
            _renderRetagCover(plan);

            document.getElementById('retagWarnings').innerHTML = (plan.warnings || [])
                .map(w => `<p class="retag-warning">${escapeHtml(w)}</p>`).join('');

            document.getElementById('retagPreview').innerHTML = _retagTrackPicker(plan.track_choice) + plan.files.map(f => {
                let track = 'Not on this release';
                if (f.unsupported) track = 'Cannot be tagged here';
                else if (f.skipped) track = `Left alone: ${f.reason || 'not on this release'}`;
                else if (f.clash) track = 'Matches the same track as another file';
                else if (f.track) track = `Disc ${f.track.disc}, track ${f.track.position}: ${f.track.title}`;
                const changes = plan.fields
                    .filter(field => ['write', 'clear', 'keep'].includes(f.fields?.[field.key]?.action))
                    .map(field => _retagChange(labels[field.key], f.fields[field.key]));
                const coverNote = _retagCoverNote(f, plan.cover?.choice || 'keep');
                if (coverNote) changes.push(coverNote);
                const state = f.skipped ? ' retag-skipped' : f.matched ? '' : ' retag-unmatched';
                return `<div class="retag-file${state}">
                    <div class="retag-file-head">
                        <span class="retag-file-name">${escapeHtml(f.name)}</span>
                        <span class="retag-file-track">${escapeHtml(track)}</span>
                    </div>
                    ${changes.length ? `<ul class="retag-changes">${changes.join('')}</ul>`
                        : f.skipped ? '' : '<p class="retag-nothing">Nothing to change.</p>'}
                </div>`;
            }).join('');

            const applyBtn = document.getElementById('retagApplyBtn');
            const waiting = plan.track_choice?.basis === 'none';
            applyBtn.disabled = !plan.changes;
            applyBtn.textContent = plan.changes ? `Apply to ${plan.changes} file(s)`
                : waiting ? 'Choose the track first' : 'Nothing to apply';
            _renderRetagDefaults();
        }

        async function applyRetag() {
            const plan = retagState.plan;
            if (!plan || !plan.changes) return;
            const seq = retagState.seq;
            const question = plan.replaces_ids
                ? `${plan.replaces_ids} file(s) already carry MusicBrainz IDs that this replaces or removes. Navidrome identifies albums and tracks by those IDs, so play counts and stars may not follow. Write the tags anyway?`
                : retagState.file ? 'Write these tags to this file? There is no undo.'
                : `Write these tags to ${plan.changes} file(s)? There is no undo.`;
            if (!confirm(question)) return;
            const btn = document.getElementById('retagApplyBtn');
            btn.disabled = true;
            btn.textContent = 'Writing…';
            try {
                const resp = await apiFetch('/api/retag/apply', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        ..._retagTarget(), release_mbid: retagState.releaseMbid,
                        policy: retagState.policy, cover: retagState.cover || undefined,
                        names: retagState.names || undefined,
                        track_mbid: _retagTrackMbid(),
                        recording_mbid: retagState.file ? retagState.recordingMbid || undefined : undefined,
                        confirm_replace_ids: Boolean(plan.replaces_ids),
                    }),
                });
                if (!resp.ok) throw new Error(await _responseDetail(resp));
                const data = await resp.json();
                const left = (data.skipped || []).length
                    ? ` Left alone: ${data.skipped.map(s => `${s.name} (${s.reason})`).join(', ')}.` : '';
                if (data.failed.length) {
                    showToast(`Tagged ${data.written} ${data.written === 1 ? 'file' : 'files'}, but ${data.failed.length} would not take it: ${data.failed.join(', ')}.${left}`, true);
                } else {
                    showToast(`Tagged ${data.written} ${data.written === 1 ? 'file' : 'files'} from ${data.release.title}.${left}`);
                }
            } catch (e) {
                showToast(`Could not retag: ${e.message}`, true);
            }
            _dropRetagCoverImages();
            if (seq === retagState.seq) await previewRetag();
        }
