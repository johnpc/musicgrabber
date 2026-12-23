        // Settings tab: settings, maintenance, connection tests, cookies, the
        // blacklist and user management.

        // Settings pills. Every group stays in the page, so Save still saves the
        // lot; the pill only decides what you have to scroll past. Remembered in
        // this browser, since whoever was in Connections yesterday is usually
        // back for Connections today.
        const SETTINGS_MODE_KEY = 'mg_settings_mode';
        const settingsModePills = document.getElementById('settingsModePills');
        settingsModePills
            ?.addEventListener('pillchange', (e) => {
                showPillMode(settingsTabContainer, e.detail.value);
                try { localStorage.setItem(SETTINGS_MODE_KEY, e.detail.value); } catch {}
                // The pills stick to the top of the screen, so a switch from
                // halfway down Downloads would land halfway down Connections.
                // Start the new group from its top instead; the pills stay put.
                const tabTop = settingsTabContainer.getBoundingClientRect().top;
                if (tabTop < 0) window.scrollBy(0, tabTop);
            });
        try {
            const savedSettingsMode = localStorage.getItem(SETTINGS_MODE_KEY);
            const savedPill = savedSettingsMode
                && document.querySelector(`#settingsModePills .pill[data-value="${CSS.escape(savedSettingsMode)}"]`);
            if (savedPill) {
                document.querySelectorAll('#settingsModePills .pill')
                    .forEach(p => p.classList.toggle('active', p === savedPill));
                showPillMode(settingsTabContainer, savedSettingsMode);
            }
        } catch {}

        const settingsBackToTop = document.getElementById('settingsBackToTop');
        function updateSettingsBackToTop() {
            settingsBackToTop.hidden = window.scrollY < 240;
        }
        window.addEventListener('scroll', updateSettingsBackToTop, { passive: true });
        updateSettingsBackToTop();
        settingsBackToTop.addEventListener('click', () => {
            settingsModePills.querySelector('.pill.active')?.focus({ preventScroll: true });
            const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
            window.scrollTo({ top: 0, behavior: reduceMotion ? 'instant' : 'smooth' });
        });

        const _reasonLabels = {
            wrong_track: 'Wrong track',
            poor_quality: 'Poor quality',
            slowed_pitched: 'Slowed/pitched',
            contentid: 'ContentID dodge',
            other: 'Other'
        };

        async function loadBlacklist() {
            const container = document.getElementById('blacklistContent');
            if (!container) return;

            try {
                const response = await apiFetch('/api/blacklist?limit=200');
                if (!response.ok) throw new Error('Failed to load blacklist');

                const data = await response.json();
                const entries = data.entries || [];

                if (entries.length === 0) {
                    container.innerHTML = '<p class="blacklist-empty">No blacklisted items yet. Use the Report button on queue items to flag bad tracks.</p>';
                    return;
                }

                container.innerHTML = `
                    <table class="blacklist-table">
                        <thead>
                            <tr>
                                <th>Type</th>
                                <th>Value</th>
                                <th>Source</th>
                                <th>Reason</th>
                                <th>Date</th>
                                <th></th>
                            </tr>
                        </thead>
                        <tbody>
                            ${entries.map(e => {
                                const isUploader = !e.video_id && e.uploader;
                                const typeLabel = isUploader ? 'Uploader' : 'Video';
                                const value = isUploader ? e.uploader : (e.video_id || '?');
                                const reasonLabel = _reasonLabels[e.reason] || e.reason || '';
                                const dateStr = formatDateYmd(e.created_at);
                                return `<tr>
                                    <td><span class="blacklist-type-badge${isUploader ? ' is-uploader' : ''}">${typeLabel}</span></td>
                                    <td class="blacklist-value" title="${escapeHtml(value)}">${escapeHtml(value)}</td>
                                    <td>${escapeHtml(e.source || '')}</td>
                                    <td>${escapeHtml(reasonLabel)}</td>
                                    <td>${dateStr}</td>
                                    <td><button class="blacklist-remove-btn" ${uiAction('removeBlacklistEntry', [e.id])}>Remove</button></td>
                                </tr>`;
                            }).join('')}
                        </tbody>
                    </table>
                    <p class="blacklist-count">${entries.length} entr${entries.length === 1 ? 'y' : 'ies'}</p>
                `;
            } catch (error) {
                container.innerHTML = '<p class="blacklist-error">Failed to load blacklist</p>';
            }
        }

        async function removeBlacklistEntry(entryId) {
            try {
                const response = await apiFetch(`/api/blacklist/${entryId}`, { method: 'DELETE' });
                if (!response.ok) {
                    const data = await response.json();
                    throw new Error(data.detail || 'Remove failed');
                }
                showToast('Blacklist entry removed');
                loadBlacklist();
            } catch (error) {
                showToast(error.message || 'Remove failed', true);
            }
        }

        // =============================================================================
        // Settings Management
        // =============================================================================

        // Mapping from setting keys to form element IDs
        const settingsFieldMap = {
            'player_enabled': 'settingPlayerEnabled',
            'player_type': 'settingPlayerType',
            'skip_dupes': 'settingSkipDupes',
            'enable_musicbrainz': 'settingEnableMusicbrainz',
            'musicbrainz_full_tags': 'settingMusicbrainzFullTags',
            'write_genre_tag': 'settingWriteGenreTag',
            'enable_deezer_metadata': 'settingEnableDeezerMetadata',
            'enable_lyrics': 'settingEnableLyrics',
            'update_check_enabled': 'settingUpdateCheckEnabled',
            'acoustid_api_key': 'settingAcoustidKey',
            'default_convert_audio': 'settingDefaultConvertAudio',
            'audio_format': 'settingAudioFormat',
            'mp3_bitrate': 'settingMp3Bitrate',
            'opus_bitrate': 'settingOpusBitrate',
            'alac_bitrate': 'settingAlacBitrate',
            'convert_lossless_only': 'settingConvertLosslessOnly',
            'normalise_lossy_audio': 'settingNormaliseLossyAudio',
            'enable_replaygain': 'settingEnableReplaygain',
            'replaygain_replace_existing': 'settingReplaygainReplaceExisting',
            'min_audio_bitrate': 'settingMinBitrate',
            'reject_live_versions': 'settingRejectLiveVersions',
            'lyrics_preference': 'settingLyricsPreference',
            'reject_version_keywords': 'settingRejectVersionKeywords',
            'reject_wrong_songs': 'settingRejectWrongSongs',
            'playlist_comment_tagging': 'settingPlaylistCommentTagging',
            'redownload_missing_files': 'settingRedownloadMissingFiles',
            'enable_track_upgrades': 'settingEnableTrackUpgrades',
            'upgrade_scan_interval_hours': 'settingUpgradeScanInterval',
            'auto_upgrade_album_tracks': 'settingAutoUpgradeAlbumTracks',
            'lossless_check_enabled': 'settingLosslessCheck',
            'sound_analysis_enabled': 'settingSoundAnalysis',
            'sound_analysis_whole_library': 'settingSoundAnalysisWholeLibrary',
            'singles_subdir': 'settingSinglesSubdir',
            'playlists_subdir': 'settingPlaylistsSubdir',
            'albums_subdir': 'settingAlbumsSubdir',
            'auto_import_dir': 'settingAutoImportDir',
            'singles_template': 'settingSinglesTemplate',
            'albums_template': 'settingAlbumsTemplate',
            'auto_album_singles': 'settingAutoAlbumSingles',
            'playlist_album_as_name': 'settingPlaylistAlbumAsName',
            'edit_any_playlist': 'settingEditAnyPlaylist',
            'mix_find_new_music': 'settingMixFindNewMusic',
            'singles_only_mode': 'settingSinglesOnlyMode',
            'album_tracks_from_library': 'settingAlbumTracksFromLibrary',
            'source_youtube_enabled': 'settingSourceYoutube',
            'source_soundcloud_enabled': 'settingSourceSoundcloud',
            'soundcloud_device_file': 'settingSoundcloudDeviceFile',
            'source_zvu4no_enabled': 'settingSourceZvu4no',
            'source_jiosaavn_enabled': 'settingSourceJiosaavn',
            'source_soulseek_enabled': 'settingSourceSoulseek',
            'source_monochrome_enabled': 'settingSourceMonochrome',
            'source_zarz_enabled': 'settingSourceZarz',
            'source_prowlarr_enabled': 'settingSourceProwlarr',
            'source_torrents_enabled': 'settingSourceTorrents',
            'source_offline_fallback': 'settingSourceOfflineFallback',
            'youtube_requested_video_fallback': 'settingYoutubeRequestedVideoFallback',
            'source_health_checks_enabled': 'settingSourceHealthChecks',
            'source_health_check_interval_minutes': 'settingSourceHealthInterval',
            'source_health_cooldown_minutes': 'settingSourceHealthCooldown',
            'search_concurrency': 'settingSearchConcurrency',
            'slskd_url': 'settingSlskdUrl',
            'slskd_user': 'settingSlskdUser',
            'slskd_pass': 'settingSlskdPass',
            'slskd_downloads_path': 'settingSlskdDownloads',
            'slskd_move_completed': 'settingSlskdMoveCompleted',
            'prowlarr_url': 'settingProwlarrUrl',
            'prowlarr_api_key': 'settingProwlarrApiKey',
            'sabnzbd_url': 'settingSabnzbdUrl',
            'sabnzbd_api_key': 'settingSabnzbdApiKey',
            'sabnzbd_downloads_path': 'settingSabnzbdDownloads',
            'qbittorrent_url': 'settingQbittorrentUrl',
            'qbittorrent_username': 'settingQbittorrentUser',
            'qbittorrent_password': 'settingQbittorrentPass',
            'qbittorrent_downloads_path': 'settingQbittorrentDownloads',
            'navidrome_url': 'settingNavidromeUrl',
            'navidrome_user': 'settingNavidromeUser',
            'navidrome_pass': 'settingNavidromePass',
            'jellyfin_url': 'settingJellyfinUrl',
            'jellyfin_api_key': 'settingJellyfinApiKey',
            'plex_url': 'settingPlexUrl',
            'plex_token': 'settingPlexToken',
            'lidarr_url': 'settingLidarrUrl',
            'lidarr_api_key': 'settingLidarrApiKey',
            'listenbrainz_token': 'settingListenbrainzToken',
            'listenbrainz_url': 'settingListenbrainzUrl',
            'listenbrainz_user': 'settingListenbrainzUser',
            'lastfm_api_key': 'settingLastfmApiKey',
            'lastfm_api_secret': 'settingLastfmApiSecret',
            'notify_on': 'settingNotifyOn',
            'telegram_webhook_url': 'settingTelegramUrl',
            'webhook_url': 'settingWebhookUrl',
            'apprise_url': 'settingAppriseUrl',
            'smtp_host': 'settingSmtpHost',
            'smtp_port': 'settingSmtpPort',
            'smtp_user': 'settingSmtpUser',
            'smtp_pass': 'settingSmtpPass',
            'smtp_from': 'settingSmtpFrom',
            'smtp_to': 'settingSmtpTo',
            'smtp_tls': 'settingSmtpTls',
            'youtube_cookies': 'settingYoutubeCookies',
            'spotify_cookies': 'settingSpotifyCookies',
            'apple_music_user_token': 'settingAppleMusicUserToken',
            'spotify_browser_timeout_seconds': 'settingSpotifyBrowserTimeout',
            'spotify_browser_stall_seconds': 'settingSpotifyBrowserStall',
            'file_permissions': 'settingFilePermissions',
            'api_key': 'settingApiKey'
        };

        // Track which fields are locked by env vars
        let envOverrides = [];
        let sensitiveFields = [];
        let settingsLoaded = false;
        let originalValues = {}; // Track original values to detect changes

        // An admin on a multi-account install edits either their own values or
        // the shared defaults every account without one of its own falls back to.
        // Settings that are not per-account are the same in both.
        let settingsScope = 'mine';
        const SETTINGS_SCOPE_HINTS = {
            mine: 'Your own values. An empty field uses the shared default.',
            shared: 'What every account uses where it has no value of its own. Settings that are not per-account are the same in both views.',
        };

        function settingsApiUrl() {
            return settingsScope === 'shared' ? '/api/settings?scope=shared' : '/api/settings';
        }

        document.getElementById('settingsScopePills')
            ?.addEventListener('pillchange', async (e) => {
                const scope = e.detail.value;
                if (scope === settingsScope) return;
                if (hasUnsavedSettings() && !confirm('Switch without saving? The changes you have made here will be lost.')) {
                    // Puts the pill back; its pillchange is the no-op above.
                    e.currentTarget.querySelector(`.pill[data-value="${settingsScope}"]`)?.click();
                    return;
                }
                settingsScope = scope;
                document.getElementById('settingsScopeHint').textContent = SETTINGS_SCOPE_HINTS[scope];
                document.getElementById('listenbrainzSettings').hidden = scope === 'shared';
                document.getElementById('lastfmAccountSettings').hidden = scope === 'shared';
                await loadSettings(true);
            });

        // Leaving Settings while it shows the shared defaults puts it back on your
        // own, so the header's format label is yours again. Unsaved edits stay put.
        document.querySelectorAll('.tab[data-tab]').forEach(tab => tab.addEventListener('click', () => {
            if (tab.dataset.tab === 'settings' || settingsScope !== 'shared' || hasUnsavedSettings()) return;
            document.querySelector('#settingsScopePills .pill[data-value="mine"]')?.click();
        }));

        async function loadSettings(reload = false) {
            if (settingsLoaded && !reload) return; // Only load once per session

            const scopeBar = document.getElementById('settingsScope');
            if (scopeBar) {
                scopeBar.hidden = !(isAdmin() && serverConfig && serverConfig.users_exist);
                if (!scopeBar.hidden) initPillGroup(document.getElementById('settingsScopePills'));
            }

            try {
                const response = await apiFetch(settingsApiUrl());
                if (!response.ok) throw new Error('Failed to load settings');

                const data = await response.json();
                const settings = data.settings;
                envOverrides = data.env_overrides || [];
                sensitiveFields = data.sensitive_fields || [];

                // Populate form fields and track original values
                for (const [key, elementId] of Object.entries(settingsFieldMap)) {
                    const element = document.getElementById(elementId);
                    if (!element) continue;

                    const value = settings[key];
                    const isLocked = envOverrides.includes(key);

                    // Store original value for change detection
                    if (!element.dataset.defaultPlaceholder) {
                        element.dataset.defaultPlaceholder = element.placeholder || '';
                    }

                    if (element.type === 'checkbox') {
                        originalValues[key] = value === true || value === 'true';
                    } else if (sensitiveFields.includes(key) && value === '••••••••') {
                        originalValues[key] = null; // Indicates "configured but hidden"
                    } else {
                        // As the field will read it back: a string, so a saved 96
                        // and the box's "96" agree, and Save stops resending it.
                        originalValues[key] = String(value || '');
                    }

                    if (element.type === 'checkbox') {
                        element.checked = value === true || value === 'true';
                    } else {
                        // For sensitive fields, only show placeholder if value is masked
                        if (sensitiveFields.includes(key) && value === '••••••••') {
                            element.placeholder = 'Configured (hidden)';
                            element.value = '';
                        } else {
                            // The other scope may have left "Configured (hidden)" behind.
                            element.placeholder = element.dataset.defaultPlaceholder;
                            element.value = value || '';
                        }
                        element.dataset.forceClear = '';
                        // Sync format and quality picker buttons when their settings load
                        const remember = settingsScope === 'mine';
                        if (key === 'audio_format') setAudioFormat(value, remember);
                        if (key === 'mp3_bitrate')  setMp3Bitrate(value, remember);
                        if (key === 'opus_bitrate') setOpusBitrate(value, remember);
                        if (key === 'alac_bitrate') setAlacBitrate(value, remember);
                        // A picker shows its nearest offer for a value it no longer
                        // has (Opus at 320k); that is not an edit waiting to be saved.
                        if (['audio_format', 'mp3_bitrate', 'opus_bitrate', 'alac_bitrate'].includes(key)) {
                            originalValues[key] = element.value;
                        }
                    }

                    // Mark fields locked by env vars
                    if (isLocked) {
                        element.disabled = true;
                        const row = element.closest('.settings-row') || element.closest('.settings-label');
                        if (row) {
                            row.classList.add('env-locked');
                            row.title = 'Set via environment variable (e.g., docker-compose.yml)';
                        }
                    }
                }

                // Naming templates: presets, token chips, and a live preview.
                // Wired now, before the folder lists are fetched, which on a big
                // library takes long enough to pick a preset that did nothing.
                _initNamingTemplates();

                // The conversion-mode buttons are the visible control for the
                // hidden persisted checkbox.
                setDefaultConversionMode(document.getElementById('settingDefaultConvertAudio').checked);

                settingsLoaded = true;
                loadZarzVerification();
                telegramConnection.load();
                amazonVerification.load();
                monochromeVerification.load();
                loadSoundAnalysisStatus();

                // Sync notify_on checkboxes from the hidden field value
                _syncNotifyOnCheckboxes();
                _syncPlayerToggle();

                // Populate singles subfolder dropdown from actual directories
                await _populateSubdirDropdown(settings['singles_subdir'] || 'Singles');
                // Populate playlists subfolder dropdown
                await _populatePlaylistsSubdirDropdown(settings['playlists_subdir'] || '');
                // Populate albums subfolder dropdown
                await _populateAlbumsSubdirDropdown(settings['albums_subdir'] || 'Albums');


                // Update browser API key status
                updateBrowserApiKeyStatus();

                // Inject clear buttons into settings rows
                _injectSettingsClearButtons();

                // Show cookie expiry status if cookies are configured
                _updateCookieExpiryHint();
                _updateSpotifyCookieHint(settings);
                await loadMaintenancePreview();
            } catch (error) {
                console.error('Failed to load settings:', error);
                showToast('Failed to load settings', true);
            }
        }

        async function loadMaintenancePreview() {
            const preview = document.getElementById('maintenancePreview');
            if (!preview || !isAdmin()) return;
            try {
                const response = await apiFetch('/api/settings/maintenance');
                if (!response.ok) throw new Error('Preview failed');
                const data = await response.json();
                const history = data.queue_history || {};
                preview.textContent = `${data.orphan_imports || 0} orphan import(s); `
                    + `${history.completed || 0} completed, ${history.completed_with_errors || 0} completed with issues, `
                    + `${history.failed || 0} failed, ${history.cancelled || 0} cancelled Queue row(s); `
                    + `${data.indexed_paths || 0} exact library path(s) indexed.`;
            } catch (error) {
                preview.textContent = 'Could not load the maintenance preview.';
            }
        }

        async function _postMaintenance(payload, confirmation) {
            if (!confirm(confirmation + ' Library audio will not be deleted or moved.')) return;
            const result = document.getElementById('maintenanceResult');
            if (result) result.textContent = 'Working...';
            try {
                const response = await apiFetch('/api/settings/maintenance', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ ...payload, confirm: true })
                });
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || 'Maintenance failed');
                if (result) result.textContent = Object.entries(data)
                    .map(([key, value]) => `${key.replaceAll('_', ' ')}: ${value}`)
                    .join('; ');
                showToast('Maintenance complete');
                await loadMaintenancePreview();
                loadJobs();
            } catch (error) {
                if (result) {
                    result.textContent = error.message || 'Maintenance failed';
                    result.classList.add('error');
                }
                showToast(error.message || 'Maintenance failed', true);
            }
        }

        function runMaintenanceAction(action) {
            const labels = {
                purge_orphans: 'Remove imports whose watched playlist or artist no longer exists?',
                reconcile: 'Check indexed files and mark missing ones as deleted in Queue history?',
                clean_rebuild: 'Remove orphan imports, reconcile missing files, and index untracked audio beneath configured library folders?'
            };
            return _postMaintenance({ action }, labels[action] || 'Run maintenance?');
        }

        function clearSelectedQueueHistory() {
            const statuses = Array.from(document.querySelectorAll('.maintenance-history input:checked'))
                .map(input => input.value);
            if (!statuses.length) {
                showToast('Select at least one Queue history type', true);
                return;
            }
            return _postMaintenance(
                { action: 'clear_history', statuses },
                `Permanently remove ${statuses.length} selected Queue history type(s) from the database?`
            );
        }

        const SUBDIR_CUSTOM_VALUE = '__custom__';

        function _normaliseSubdirPath(rawValue) {
            const raw = String(rawValue || '').trim();
            if (!raw) return '';
            if (raw === '.') return '.';

            const parts = raw
                .replace(/\\/g, '/')
                .split('/')
                .map(part => part.trim())
                .filter(part => part && part !== '.');

            if (parts.some(part => part === '..')) return '';
            return parts.join('/');
        }

        async function _populateSubdirDropdown(currentValue) {
            const select = document.getElementById('settingSinglesSubdir');
            const customRow = document.getElementById('customSubdirRow');
            const customInput = document.getElementById('customSubdirInput');
            if (!select || !customRow || !customInput) return;

            const currentRaw = (currentValue || 'Singles').trim();
            const current = currentRaw === '.' ? '.' : (_normaliseSubdirPath(currentRaw) || 'Singles');

            let dirs = [];
            try {
                const resp = await apiFetch('/api/music-dirs?recursive=true&max_depth=2');
                if (resp.ok) {
                    const data = await resp.json();
                    dirs = Array.isArray(data.directories) ? data.directories : [];
                }
            } catch (e) {
                console.warn('Could not fetch music directories:', e);
            }

            const unique = new Set();
            for (const dir of dirs) {
                const normalised = _normaliseSubdirPath(dir);
                if (normalised && normalised !== '.') {
                    unique.add(normalised);
                }
            }

            // Keep defaults/current value available even if folder disappeared.
            unique.add('Singles');
            if (current !== '.') {
                unique.add(current);
            }

            const sortedDirs = Array.from(unique).sort((a, b) =>
                a.localeCompare(b, undefined, { sensitivity: 'base' })
            );

            select.innerHTML = '';

            const musicRoot = (serverConfig && serverConfig.music_dir) ? serverConfig.music_dir.replace(/\/+$/, '') : '/music';

            const rootOpt = document.createElement('option');
            rootOpt.value = '.';
            rootOpt.textContent = `${musicRoot} (root)`;
            select.appendChild(rootOpt);

            for (const relPath of sortedDirs) {
                const opt = document.createElement('option');
                opt.value = relPath;
                opt.textContent = `${musicRoot}/${relPath}`;
                select.appendChild(opt);
            }

            const customOpt = document.createElement('option');
            customOpt.value = SUBDIR_CUSTOM_VALUE;
            customOpt.textContent = 'Custom path\u2026';
            select.appendChild(customOpt);

            const currentIsKnown = current === '.' || sortedDirs.includes(current);
            customInput.disabled = !!select.disabled;
            if (currentIsKnown) {
                select.value = current;
                customRow.style.display = 'none';
                customInput.value = '';
            } else {
                select.value = SUBDIR_CUSTOM_VALUE;
                customRow.style.display = 'block';
                customInput.value = current;
            }

            select.onchange = () => {
                if (select.value === SUBDIR_CUSTOM_VALUE) {
                    customRow.style.display = 'block';
                    customInput.focus();
                    _updatePathPreviews();
                    return;
                }
                customRow.style.display = 'none';
                customInput.value = '';
                _updatePathPreviews();
            };
            customInput.oninput = _updatePathPreviews;
            _updatePathPreviews();
        }

        async function _populatePlaylistsSubdirDropdown(currentValue) {
            const select = document.getElementById('settingPlaylistsSubdir');
            const customRow = document.getElementById('customPlaylistsSubdirRow');
            const customInput = document.getElementById('customPlaylistsSubdirInput');
            if (!select || !customRow || !customInput) return;

            const currentRaw = String(currentValue || '').trim();
            const current = currentRaw === '.' ? '.' : (_normaliseSubdirPath(currentRaw) || '');

            let dirs = [];
            try {
                const resp = await apiFetch('/api/music-dirs?recursive=true&max_depth=2');
                if (resp.ok) {
                    const data = await resp.json();
                    dirs = Array.isArray(data.directories) ? data.directories : [];
                }
            } catch (e) {
                console.warn('Could not fetch music directories:', e);
            }

            const unique = new Set();
            for (const dir of dirs) {
                const normalised = _normaliseSubdirPath(dir);
                if (normalised && normalised !== '.') {
                    unique.add(normalised);
                }
            }

            // Always include "Playlists" as a sensible default option
            unique.add('Playlists');
            if (current && current !== '.') {
                unique.add(current);
            }

            const sortedDirs = Array.from(unique).sort((a, b) =>
                a.localeCompare(b, undefined, { sensitivity: 'base' })
            );

            select.innerHTML = '';

            // First option: disabled (feature off)
            const disabledOpt = document.createElement('option');
            disabledOpt.value = '';
            disabledOpt.textContent = '(disabled)';
            select.appendChild(disabledOpt);

            const musicRoot = (serverConfig && serverConfig.music_dir) ? serverConfig.music_dir.replace(/\/+$/, '') : '/music';

            // Second option: musicRoot/Playlists as the obvious default
            const playlistsOpt = document.createElement('option');
            playlistsOpt.value = 'Playlists';
            playlistsOpt.textContent = `${musicRoot}/Playlists`;
            select.appendChild(playlistsOpt);

            const rootOpt = document.createElement('option');
            rootOpt.value = '.';
            rootOpt.textContent = `${musicRoot} (root)`;
            select.appendChild(rootOpt);

            for (const relPath of sortedDirs.filter(d => d !== 'Playlists')) {
                const opt = document.createElement('option');
                opt.value = relPath;
                opt.textContent = `${musicRoot}/${relPath}`;
                select.appendChild(opt);
            }

            const customOpt = document.createElement('option');
            customOpt.value = SUBDIR_CUSTOM_VALUE;
            customOpt.textContent = 'Custom path\u2026';
            select.appendChild(customOpt);

            const currentIsKnown = !current || current === '.' || sortedDirs.includes(current);
            customInput.disabled = !!select.disabled;
            if (currentIsKnown) {
                select.value = current;
                customRow.style.display = 'none';
                customInput.value = '';
            } else {
                select.value = SUBDIR_CUSTOM_VALUE;
                customRow.style.display = 'block';
                customInput.value = current;
            }

            select.onchange = () => {
                if (select.value === SUBDIR_CUSTOM_VALUE) {
                    customRow.style.display = 'block';
                    customInput.focus();
                    _updatePathPreviews();
                    return;
                }
                customRow.style.display = 'none';
                customInput.value = '';
                _updatePathPreviews();
            };
            customInput.oninput = _updatePathPreviews;
            _updatePathPreviews();
        }

        async function _populateAlbumsSubdirDropdown(currentValue) {
            const select = document.getElementById('settingAlbumsSubdir');
            const customRow = document.getElementById('customAlbumsSubdirRow');
            const customInput = document.getElementById('customAlbumsSubdirInput');
            if (!select || !customRow || !customInput) return;

            const currentRaw = String(currentValue || 'Albums').trim();
            const current = currentRaw === '.' ? '.' : (_normaliseSubdirPath(currentRaw) || 'Albums');

            let dirs = [];
            try {
                const resp = await apiFetch('/api/music-dirs?recursive=true&max_depth=2');
                if (resp.ok) {
                    const data = await resp.json();
                    dirs = Array.isArray(data.directories) ? data.directories : [];
                }
            } catch (e) {
                console.warn('Could not fetch music directories:', e);
            }

            const unique = new Set();
            for (const dir of dirs) {
                const normalised = _normaliseSubdirPath(dir);
                if (normalised && normalised !== '.') unique.add(normalised);
            }
            unique.add('Albums');
            if (current && current !== '.') unique.add(current);

            const sortedDirs = Array.from(unique).sort((a, b) =>
                a.localeCompare(b, undefined, { sensitivity: 'base' })
            );

            select.innerHTML = '';

            const musicRoot = (serverConfig && serverConfig.music_dir) ? serverConfig.music_dir.replace(/\/+$/, '') : '/music';

            const rootOpt = document.createElement('option');
            rootOpt.value = '.';
            rootOpt.textContent = `${musicRoot} (root)`;
            select.appendChild(rootOpt);

            for (const relPath of sortedDirs) {
                const opt = document.createElement('option');
                opt.value = relPath;
                opt.textContent = `${musicRoot}/${relPath}`;
                select.appendChild(opt);
            }

            const customOpt = document.createElement('option');
            customOpt.value = SUBDIR_CUSTOM_VALUE;
            customOpt.textContent = 'Custom path\u2026';
            select.appendChild(customOpt);

            const currentIsKnown = current === '.' || sortedDirs.includes(current);
            customInput.disabled = !!select.disabled;
            if (currentIsKnown) {
                select.value = current;
                customRow.style.display = 'none';
                customInput.value = '';
            } else {
                select.value = SUBDIR_CUSTOM_VALUE;
                customRow.style.display = 'block';
                customInput.value = current;
            }

            select.onchange = () => {
                if (select.value === SUBDIR_CUSTOM_VALUE) {
                    customRow.style.display = 'block';
                    customInput.focus();
                    _updatePathPreviews();
                    return;
                }
                customRow.style.display = 'none';
                customInput.value = '';
                _updatePathPreviews();
            };
            customInput.oninput = _updatePathPreviews;
            _updatePathPreviews();
        }

        async function _updateCookieExpiryHint() {
            const hint = document.getElementById('cookieExpiryHint');
            if (!hint) return;
            try {
                const resp = await apiFetch('/api/settings/youtube-cookies/status');
                if (!resp.ok) return;
                const data = await resp.json();
                if (!data.has_setting || !data.auth_cookie_expiry) {
                    hint.style.display = 'none';
                    return;
                }
                const expiryMs = data.auth_cookie_expiry * 1000;
                const now = Date.now();
                const daysLeft = Math.floor((expiryMs - now) / 86400000);
                const expiryDate = new Date(expiryMs).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });

                hint.style.display = 'block';
                if (now > expiryMs) {
                    hint.style.color = 'var(--error-color, #e53e3e)';
                    hint.textContent = `Cookies expired on ${expiryDate} - re-export them`;
                } else if (daysLeft <= 7) {
                    hint.style.color = 'var(--warning-color, #d97706)';
                    hint.textContent = `Cookies expire in ${daysLeft} day${daysLeft !== 1 ? 's' : ''} (${expiryDate}) - consider re-exporting soon`;
                } else {
                    hint.style.color = 'var(--text-secondary)';
                    hint.textContent = `Cookies valid until ${expiryDate}`;
                }
            } catch (e) {
                // Status fetch failing is not the end of the world
            }
        }

        function _updateSpotifyCookieHint(settings) {
            const banner = document.getElementById('spotifyCookiesExpiredBanner');
            const hint = document.getElementById('spotifyCookieExpiryHint');

            // Show expired banner when the flag is set and cookies are still present
            if (banner) {
                const expired = settings && settings['spotify_cookies_expired'] === true;
                const hasCookies = settings && settings['spotify_cookies'];
                banner.style.display = (expired && hasCookies) ? 'block' : 'none';
            }

            // Expiry hint: parse sp_dc expiry from the Netscape cookie text
            if (!hint) return;
            const cookiesText = settings && settings['spotify_cookies'];
            if (!cookiesText) {
                hint.style.display = 'none';
                return;
            }
            // Find sp_dc expiry from cookie lines
            let spDcExpiry = null;
            for (const line of cookiesText.split('\n')) {
                const l = line.trim();
                if (!l || l.startsWith('#')) continue;
                const parts = l.split('\t');
                if (parts.length >= 7 && parts[5] === 'sp_dc') {
                    const exp = parseInt(parts[4], 10);
                    if (exp > 0) spDcExpiry = exp;
                    break;
                }
            }
            if (!spDcExpiry) {
                hint.style.display = 'none';
                return;
            }
            const now = Date.now();
            const expiryMs = spDcExpiry * 1000;
            const daysLeft = Math.floor((expiryMs - now) / 86400000);
            const expiryDate = new Date(expiryMs).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
            hint.style.display = 'block';
            if (now > expiryMs) {
                hint.style.color = 'var(--error-color, #e53e3e)';
                hint.textContent = `sp_dc expired on ${expiryDate} - re-export cookies`;
            } else if (daysLeft <= 30) {
                hint.style.color = 'var(--warning-color, #d97706)';
                hint.textContent = `sp_dc expires in ${daysLeft} day${daysLeft !== 1 ? 's' : ''} (${expiryDate})`;
            } else {
                hint.style.color = 'var(--text-secondary)';
                hint.textContent = `sp_dc valid until ${expiryDate}`;
            }
        }

        function _subdirValue(selectId, customId) {
            const select = document.getElementById(selectId);
            const custom = document.getElementById(customId);
            if (!select) return '';
            return select.value === SUBDIR_CUSTOM_VALUE ? (custom ? custom.value.trim() : '') : select.value;
        }

        // The tokens a naming template offers as one-click chips. Lidarr's long
        // names ({Artist Name}, {Track Title}, {medium:00}) are understood too.
        const NAMING_TOKENS = ['{Artist}', '{Lead Artist}', '{Album Artist}', '{Album}', '{Title}', '{Year}', '{track}', '{disc}'];
        let namingPresets = null;
        let namingPreviewTimer = null;
        let namingPreviewSeq = 0;

        function _initNamingTemplates() {
            for (const box of document.querySelectorAll('.naming-tokens')) {
                const input = document.getElementById(box.dataset.target);
                if (!input) continue;
                if (!box.childElementCount) {
                    for (const token of NAMING_TOKENS) {
                        const chip = document.createElement('button');
                        chip.type = 'button';
                        chip.className = 'suggestion-chip naming-token';
                        chip.textContent = token;
                        chip.addEventListener('click', () => _insertNamingToken(input, token));
                        box.appendChild(chip);
                    }
                }
                for (const chip of box.children) chip.disabled = input.disabled;
                if (!input.dataset.namingWired) {
                    input.dataset.namingWired = '1';
                    input.addEventListener('input', () => {
                        _syncNamingPreset(input);
                        _updatePathPreviews();
                    });
                }
            }
            for (const select of document.querySelectorAll('.naming-preset')) {
                const input = document.getElementById(select.dataset.target);
                select.disabled = !input || input.disabled;
                if (select.dataset.namingWired) continue;
                select.dataset.namingWired = '1';
                select.addEventListener('change', () => {
                    if (!input || !select.value) return;
                    input.value = select.value;
                    input.dispatchEvent(new Event('input', { bubbles: true }));
                });
            }
            _updatePathPreviews();
        }

        function _insertNamingToken(input, token) {
            if (input.disabled) return;
            const start = input.selectionStart ?? input.value.length;
            const end = input.selectionEnd ?? start;
            input.value = input.value.slice(0, start) + token + input.value.slice(end);
            input.focus();
            input.setSelectionRange(start + token.length, start + token.length);
            input.dispatchEvent(new Event('input', { bubbles: true }));
        }

        function _fillNamingPresets() {
            if (!namingPresets) return;
            for (const select of document.querySelectorAll('.naming-preset')) {
                const kind = select.id.startsWith('albums') ? 'albums' : 'singles';
                if (!select.childElementCount) {
                    const custom = document.createElement('option');
                    custom.value = '';
                    custom.textContent = 'Custom';
                    select.appendChild(custom);
                    for (const preset of namingPresets[kind] || []) {
                        const option = document.createElement('option');
                        option.value = preset;
                        option.textContent = preset;
                        select.appendChild(option);
                    }
                }
                const input = document.getElementById(select.dataset.target);
                if (input) _syncNamingPreset(input);
            }
        }

        function _syncNamingPreset(input) {
            const select = document.querySelector(`.naming-preset[data-target="${input.id}"]`);
            if (!select || !select.childElementCount) return;
            const value = input.value.trim();
            select.value = [...select.options].some(o => o.value === value) ? value : '';
        }

        // Debounced, and only the latest answer is shown, so typing quickly never
        // leaves an older preview on screen.
        function _updatePathPreviews() {
            const playlistsEl = document.getElementById('playlistsPathPreview');
            const musicRoot = (serverConfig && serverConfig.music_dir) ? serverConfig.music_dir.replace(/\/+$/, '') : '/music';
            const playlistsVal = _subdirValue('settingPlaylistsSubdir', 'customPlaylistsSubdirInput');
            if (playlistsEl) {
                if (!playlistsVal) {
                    playlistsEl.textContent = '(playlist tracks go to Singles folder)';
                } else {
                    let p = musicRoot;
                    if (playlistsVal !== '.') p += '/' + playlistsVal;
                    playlistsEl.textContent = 'Files saved to: ' + p + '/Playlist Name/Artist - Title.flac';
                }
            }
            clearTimeout(namingPreviewTimer);
            namingPreviewTimer = setTimeout(_fetchNamingPreview, 200);
        }

        async function _fetchNamingPreview() {
            const seq = ++namingPreviewSeq;
            const field = (id) => { const el = document.getElementById(id); return el ? el.value : null; };
            let data;
            try {
                const response = await apiFetch('/api/settings/naming-preview', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        singles_template: field('settingSinglesTemplate'),
                        albums_template: field('settingAlbumsTemplate'),
                        singles_subdir: _subdirValue('settingSinglesSubdir', 'customSubdirInput'),
                        albums_subdir: _subdirValue('settingAlbumsSubdir', 'customAlbumsSubdirInput'),
                    }),
                });
                if (!response.ok || seq !== namingPreviewSeq) return;
                data = await response.json();
            } catch (e) {
                return;
            }
            if (seq !== namingPreviewSeq) return;
            if (!namingPresets) {
                namingPresets = data.presets;
                _fillNamingPresets();
            }
            const musicRoot = (serverConfig && serverConfig.music_dir) ? serverConfig.music_dir.replace(/\/+$/, '') : '/music';
            for (const kind of ['singles', 'albums']) {
                const entry = data[kind] || {};
                const previewEl = document.getElementById(`${kind}PathPreview`);
                const errorEl = document.getElementById(`${kind}TemplateError`);
                const input = document.getElementById(kind === 'singles' ? 'settingSinglesTemplate' : 'settingAlbumsTemplate');
                if (input && !input.value.trim() && entry.template && !input.disabled) input.placeholder = entry.template;
                if (errorEl) {
                    errorEl.textContent = entry.error || '';
                    errorEl.hidden = !entry.error;
                }
                if (input) input.classList.toggle('naming-invalid', Boolean(entry.error));
                if (previewEl) {
                    previewEl.hidden = Boolean(entry.error);
                    let text = entry.example ? 'Files saved to: ' + musicRoot + '/' + entry.example : '';
                    if (entry.multi_disc_example) text += '\nTwo discs: ' + musicRoot + '/' + entry.multi_disc_example;
                    if (entry.guest_example) text += '\nWith a guest: ' + musicRoot + '/' + entry.guest_example;
                    previewEl.textContent = text;
                }
            }
        }

        function _injectSettingsClearButtons() {
            // Skip these - they already have dedicated clear mechanisms
            const skipIds = new Set([
                'settingYoutubeCookies', 'settingSpotifyCookies', 'settingSmtpPort', 'settingMinBitrate',
                'settingSpotifyBrowserTimeout', 'settingSpotifyBrowserStall',
                'customSubdirInput', 'customPlaylistsSubdirInput', 'customAlbumsSubdirInput',
                'settingSinglesTemplate', 'settingAlbumsTemplate',  // a preset and Custom instead
                'zarzVerifyGrant', 'amazonVerifyGrant', 'monochromeVerifyGrant',  // one-off paste boxes, not settings
                'settingListenbrainzUser',  // filled by Test Connection
            ]);

            for (const row of document.querySelectorAll('.settings-row')) {
                const input = row.querySelector('input[type="text"], input[type="password"], input[type="number"]');
                if (!input || skipIds.has(input.id)) continue;
                if (input.disabled) continue; // env-locked
                if (row.querySelector('.setting-clear-btn')) continue; // a reload has been here before

                const clearBtn = document.createElement('button');
                clearBtn.type = 'button';
                clearBtn.className = 'input-icon-btn setting-clear-btn';
                clearBtn.innerHTML = '<i class="fa-solid fa-xmark" aria-hidden="true"></i>';
                const labelText = row.querySelector('label')?.textContent.trim();
                clearBtn.title = 'Clear';
                clearBtn.setAttribute('aria-label', labelText ? `Clear ${labelText}` : 'Clear');

                // Find the settings key for this input
                const settingsKey = Object.entries(settingsFieldMap).find(([, id]) => id === input.id)?.[0];

                clearBtn.addEventListener('click', async () => {
                    input.value = '';
                    if (settingsKey && sensitiveFields.includes(settingsKey)) {
                        input.dataset.forceClear = 'true';
                        input.placeholder = input.defaultValue || '';
                    }
                    await saveSettings();
                });

                inputActionsFor(input).appendChild(clearBtn);
            }
        }

        // Show and Clear live inside the right-hand end of their field as icons,
        // rather than as buttons beside it (which on a phone became full-width
        // bars stacked under every field). This makes the field their home.
        function inputActionsFor(input) {
            let field = input.closest('.password-field');
            if (!field) {
                field = document.createElement('div');
                input.parentNode.insertBefore(field, input);
                field.appendChild(input);
            }
            field.classList.add('input-with-actions');
            let actions = field.querySelector(':scope > .input-actions');
            if (!actions) {
                actions = document.createElement('span');
                actions.className = 'input-actions';
                field.appendChild(actions);
            }
            return actions;
        }

        function updateBrowserApiKeyStatus() {
            // In session mode the browser API key row isn't really relevant, but we keep
            // the element around for backward compatibility. Show a polite "N/A" message.
            const statusEl = document.getElementById('browserApiKeyStatus');
            const clearBtn = document.getElementById('clearApiKeyBtn');
            if (!statusEl) return;

            if (serverConfig && serverConfig.users_exist) {
                const user = getCurrentUser();
                statusEl.textContent = user ? `Signed in as ${user.username}` : 'Session mode';
                statusEl.style.color = 'var(--text-secondary)';
                if (clearBtn) clearBtn.style.display = 'none';
            } else {
                // Legacy single-user API key mode
                const storedKey = localStorage.getItem('apiKey') || '';
                if (storedKey) {
                    statusEl.textContent = `Key stored (${storedKey.length} chars)`;
                    statusEl.style.color = 'var(--success)';
                    if (clearBtn) clearBtn.style.display = 'inline-block';
                } else {
                    statusEl.textContent = 'No key stored';
                    statusEl.style.color = 'var(--text-secondary)';
                    if (clearBtn) clearBtn.style.display = 'none';
                }
            }
        }

        // Clear stored (legacy) API key button
        document.getElementById('clearApiKeyBtn')?.addEventListener('click', () => {
            localStorage.removeItem('apiKey');
            updateBrowserApiKeyStatus();
            showToast('Stored API key cleared');
        });

        function _syncNotifyOnCheckboxes() {
            const val = document.getElementById('settingNotifyOn')?.value || '';
            const parts = val.split(',').map(s => s.trim());
            document.getElementById('settingNotifyOnSingles').checked  = parts.includes('singles');
            document.getElementById('settingNotifyOnPlaylists').checked = parts.includes('playlists');
            document.getElementById('settingNotifyOnBulk').checked     = parts.includes('bulk');
            document.getElementById('settingNotifyOnErrors').checked   = parts.includes('errors');
        }

        function _syncNotifyOnHidden() {
            const parts = [];
            if (document.getElementById('settingNotifyOnSingles').checked)  parts.push('singles');
            if (document.getElementById('settingNotifyOnPlaylists').checked) parts.push('playlists');
            if (document.getElementById('settingNotifyOnBulk').checked)     parts.push('bulk');
            if (document.getElementById('settingNotifyOnErrors').checked)   parts.push('errors');
            document.getElementById('settingNotifyOn').value = parts.join(',');
        }

        // player_type is 'native' or 'winamp'; the toggle is on for Winamp.
        // It follows the hidden field's env lock too.
        function _syncPlayerToggle() {
            const stored = document.getElementById('settingPlayerType');
            const toggle = document.getElementById('settingPlayerWinamp');
            if (!stored || !toggle) return;
            toggle.checked = stored.value === 'winamp';
            toggle.disabled = stored.disabled;
        }

        function _syncPlayerTypeHidden() {
            const stored = document.getElementById('settingPlayerType');
            const toggle = document.getElementById('settingPlayerWinamp');
            if (stored && toggle) stored.value = toggle.checked ? 'winamp' : 'native';
        }

        async function saveSettings() {
            const saveBtn = document.getElementById('saveSettingsBtn');
            const resultDiv = document.getElementById('settingsSaveResult');

            saveBtn.disabled = true;
            saveBtn.textContent = 'Saving...';
            resultDiv.textContent = '';
            resultDiv.classList.remove('error');

            // Build the hidden notify_on and player values from their toggles before reading them
            _syncNotifyOnHidden();
            _syncPlayerTypeHidden();

            try {
                const updates = {};

                for (const [key, elementId] of Object.entries(settingsFieldMap)) {
                    // Skip env-locked fields
                    if (envOverrides.includes(key)) continue;

                    const element = document.getElementById(elementId);
                    if (!element) continue;

                    if (element.type === 'checkbox') {
                        const currentValue = element.checked;
                        // Only include if changed from original
                        if (currentValue !== originalValues[key]) {
                            updates[key] = currentValue;
                        }
                    } else {
                        let value = element.value.trim();
                        // Singles subfolder: use direct picker value or custom path
                        if (key === 'singles_subdir') {
                            if (value === '.') {
                                value = '.';
                            } else if (value === SUBDIR_CUSTOM_VALUE) {
                                const customInput = document.getElementById('customSubdirInput');
                                value = _normaliseSubdirPath(customInput?.value || '') || 'Singles';
                            } else {
                                value = _normaliseSubdirPath(value) || 'Singles';
                            }
                            updates[key] = value;
                            continue;
                        }
                        // Playlists subfolder: same pattern, empty string = disabled
                        if (key === 'playlists_subdir') {
                            if (value === '' || value === '.') {
                                // keep as-is (empty = disabled, '.' = root)
                            } else if (value === SUBDIR_CUSTOM_VALUE) {
                                const customInput = document.getElementById('customPlaylistsSubdirInput');
                                value = _normaliseSubdirPath(customInput?.value || '') || 'Playlists';
                            } else {
                                value = _normaliseSubdirPath(value);
                            }
                            updates[key] = value;
                            continue;
                        }
                        // Albums subfolder: always enabled, defaults to 'Albums'
                        if (key === 'albums_subdir') {
                            if (value === '.') {
                                value = '.';
                            } else if (value === SUBDIR_CUSTOM_VALUE) {
                                const customInput = document.getElementById('customAlbumsSubdirInput');
                                value = _normaliseSubdirPath(customInput?.value || '') || 'Albums';
                            } else {
                                value = _normaliseSubdirPath(value) || 'Albums';
                            }
                            // Always include subdir fields; change detection fails when the
                            // saved value is itself a custom path (originalValues holds the
                            // resolved string, resolved value matches, gets skipped as "no change")
                            updates[key] = value;
                            continue;
                        }
                        // For sensitive fields with hidden values (null), only send if user entered something
                        if (sensitiveFields.includes(key)) {
                            if (originalValues[key] === null) {
                                // Field was "configured (hidden)" - only send if user typed something new
                                if (value && value !== '') {
                                    updates[key] = value;
                                } else if (element.dataset.forceClear === 'true') {
                                    updates[key] = '';
                                }
                            } else if (value !== originalValues[key]) {
                                // Field had visible value - send if changed (including to empty)
                                updates[key] = value;
                            }
                        } else {
                            // Non-sensitive field - only send if changed from original
                            if (value !== originalValues[key]) {
                                updates[key] = value;
                            }
                        }
                    }
                }

                // Don't make API call if nothing changed
                if (Object.keys(updates).length === 0) {
                    resultDiv.textContent = 'No changes to save';
                    saveBtn.disabled = false;
                    saveBtn.textContent = 'Save Settings';
                    return;
                }

                const response = await apiFetch(settingsApiUrl(), {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(updates)
                });

                if (!response.ok) throw new Error('Failed to save settings');

                const data = await response.json();
                resultDiv.textContent = `Saved ${data.updated.length} setting(s)`;
                showToast('Settings saved');

                // Refresh Spotify cookie status (expired banner + expiry hint)
                if (data.settings) _updateSpotifyCookieHint(data.settings);

                // Update original values and clear sensitive fields after save
                for (const [key, value] of Object.entries(updates)) {
                    if (sensitiveFields.includes(key)) {
                        const elementId = settingsFieldMap[key];
                        if (elementId) {
                            const element = document.getElementById(elementId);
                            if (element && element.type !== 'checkbox') {
                                if (value === '') {
                                    originalValues[key] = '';
                                    element.value = '';
                                    element.placeholder = element.dataset.defaultPlaceholder || '';
                                } else {
                                    // Mark as "configured but hidden" and clear the field
                                    originalValues[key] = null;
                                    element.value = '';
                                    element.placeholder = 'Configured (hidden)';
                                }
                                element.dataset.forceClear = '';
                            }
                        }
                    } else {
                        // Update tracked original value
                        originalValues[key] = value;

                        if (key === 'player_type' && serverConfig) serverConfig.player_type = value;
                        if (key === 'player_enabled' && serverConfig) {
                            serverConfig.player_enabled = value;
                            applyPlayerEnabled(value);
                        }

                        // Sync header toggle when default_convert_audio is saved
                        if (key === 'default_convert_audio') {
                            convertAudioCheckbox.checked = value;
                            localStorage.setItem(userStorageKey('convertAudio'), value);
                            if (watchedConvertAudio && !watchedConversionTouched) {
                                watchedConvertAudio.checked = value;
                            }
                            setDefaultConversionMode(value);
                            updateConversionLabels();
                        }
                        // Sync format picker when audio_format is saved
                        if (key === 'audio_format') {
                            setAudioFormat(value);
                        }
                        // Sync playlists_subdir in serverConfig so watched/bulk-import UI updates
                        if (key === 'playlists_subdir') {
                            serverConfig.playlists_subdir = value;
                            const watchedToggle = document.getElementById('watchedPlaylistsDirToggle');
                            if (watchedToggle) watchedToggle.style.display = value ? 'flex' : 'none';
                            const watchedUsePlaylistsDir = document.getElementById('watchedUsePlaylistsDir');
                            if (watchedUsePlaylistsDir) watchedUsePlaylistsDir.checked = !!value;
                            const usePlaylistsDirCheckbox = document.getElementById('usePlaylistsDirCheckbox');
                            if (usePlaylistsDirCheckbox && value) usePlaylistsDirCheckbox.checked = true;
                        }
                    }
                }

                // Not awaited: Save is done, and the check reports when it is ready.
                checkSavedSettings(Object.keys(updates));
                if (data.updated.includes('listenbrainz_token') && updates.listenbrainz_token === '' &&
                        !envOverrides.includes('listenbrainz_user')) {
                    document.getElementById('settingListenbrainzUser').value = '';
                    originalValues.listenbrainz_user = '';
                }
                if (data.updated.some(key => key.startsWith('listenbrainz_') || key.startsWith('lastfm_'))) {
                    loadScrobblingStatus();
                }
                if ('sound_analysis_enabled' in updates || 'sound_analysis_whole_library' in updates) loadSoundAnalysisStatus();
            } catch (error) {
                console.error('Failed to save settings:', error);
                resultDiv.textContent = 'Failed to save settings';
                resultDiv.classList.add('error');
                showToast('Failed to save settings', true);
            } finally {
                saveBtn.disabled = false;
                saveBtn.textContent = 'Save Settings';
            }
        }

        // The result line beside a Test button, from the button or from Check my config.
        function showTestResult(service, resultDiv, data) {
            if (data.success) {
                resultDiv.textContent = data.message;
                resultDiv.className = data.warning ? 'test-result warning' : 'test-result success';
                // For Navidrome, show a second status line about real path support
                if (service === 'navidrome') {
                    const rpDiv = document.getElementById('navidromeRealPathStatus');
                    if (rpDiv) {
                        if (data.real_path === true) {
                            rpDiv.textContent = 'Real file paths enabled; M3U playlist entries will use accurate paths';
                            rpDiv.className = 'test-result success';
                        } else {
                            rpDiv.textContent = data.real_path_hint || '';
                            rpDiv.className = 'test-result warning';
                        }
                        rpDiv.style.display = 'block';
                    }
                }
                // Whose token it is, for the Username field. Already saved when
                // the token tested was the saved one; otherwise Save keeps it.
                if (service === 'listenbrainz' && data.user && settingsScope === 'mine' &&
                        !envOverrides.includes('listenbrainz_user')) {
                    document.getElementById('settingListenbrainzUser').value = data.user;
                    if (data.saved) originalValues['listenbrainz_user'] = data.user;
                }
            } else {
                resultDiv.textContent = data.message || 'Connection failed';
                resultDiv.className = 'test-result error';
            }
            resultDiv.style.display = 'block';
        }

        async function testConnection(service) {
            const idMap = {
                'youtube-cookies': { btn: 'testYoutubeCookiesBtn', result: 'youtubeCookiesTestResult', label: 'Test Cookies' },
                'spotify-cookies': { btn: 'testSpotifyCookiesBtn', result: 'spotifyCookiesTestResult', label: 'Test Cookies' },
                'apprise': { btn: 'testAppriseBtn', result: 'appriseTestResult', label: 'Test Apprise' },
                'prowlarr': { btn: 'testProwlarrBtn', result: 'prowlarrTestResult', label: 'Test Prowlarr' },
                'sabnzbd': { btn: 'testSabnzbdBtn', result: 'sabnzbdTestResult', label: 'Test SABnzbd' },
                'qbittorrent': { btn: 'testQbittorrentBtn', result: 'qbittorrentTestResult', label: 'Test qBittorrent' },
                'email': { btn: 'testEmailBtn', result: 'emailTestResult', label: 'Send Test Email' },
            };
            const ids = idMap[service] || { btn: `test${service.charAt(0).toUpperCase() + service.slice(1)}Btn`, result: `${service}TestResult`, label: 'Test Connection' };
            const btn = document.getElementById(ids.btn);
            const resultDiv = document.getElementById(ids.result);

            const btnLabel = ids.label;
            btn.disabled = true;
            btn.textContent = 'Testing...';
            resultDiv.className = 'test-result';
            resultDiv.style.display = 'none';
            // Reset Navidrome real-path status on each new test
            if (service === 'navidrome') {
                const rpDiv = document.getElementById('navidromeRealPathStatus');
                if (rpDiv) rpDiv.style.display = 'none';
            }

            // Gather current form values to test with (before saving)
            let body = {};
            if (service === 'slskd') {
                body = {
                    url: document.getElementById('settingSlskdUrl').value.trim(),
                    username: document.getElementById('settingSlskdUser').value.trim(),
                    password: document.getElementById('settingSlskdPass').value.trim(),
                    downloads_path: document.getElementById('settingSlskdDownloads').value.trim()
                };
            } else if (service === 'prowlarr') {
                body = {
                    url: document.getElementById('settingProwlarrUrl').value.trim(),
                    api_key: document.getElementById('settingProwlarrApiKey').value.trim()
                };
            } else if (service === 'sabnzbd') {
                body = {
                    url: document.getElementById('settingSabnzbdUrl').value.trim(),
                    api_key: document.getElementById('settingSabnzbdApiKey').value.trim(),
                    downloads_path: document.getElementById('settingSabnzbdDownloads').value.trim()
                };
            } else if (service === 'qbittorrent') {
                body = {
                    url: document.getElementById('settingQbittorrentUrl').value.trim(),
                    username: document.getElementById('settingQbittorrentUser').value.trim(),
                    password: document.getElementById('settingQbittorrentPass').value.trim(),
                    downloads_path: document.getElementById('settingQbittorrentDownloads').value.trim()
                };
            } else if (service === 'navidrome') {
                body = {
                    url: document.getElementById('settingNavidromeUrl').value.trim(),
                    username: document.getElementById('settingNavidromeUser').value.trim(),
                    password: document.getElementById('settingNavidromePass').value.trim()
                };
            } else if (service === 'jellyfin') {
                body = {
                    url: document.getElementById('settingJellyfinUrl').value.trim(),
                    api_key: document.getElementById('settingJellyfinApiKey').value.trim()
                };
            } else if (service === 'plex') {
                body = {
                    url: document.getElementById('settingPlexUrl').value.trim(),
                    token: document.getElementById('settingPlexToken').value.trim()
                };
            } else if (service === 'lidarr') {
                body = {
                    url: document.getElementById('settingLidarrUrl').value.trim(),
                    api_key: document.getElementById('settingLidarrApiKey').value.trim()
                };
            } else if (service === 'listenbrainz') {
                // A blank token box may just be "saved, but masked": the server
                // uses the saved token unless a new one was typed.
                body = { url: document.getElementById('settingListenbrainzUrl').value.trim() };
                const lbToken = document.getElementById('settingListenbrainzToken').value.trim();
                if (lbToken) body.token = lbToken;
            } else if (service === 'youtube-cookies') {
                body = {
                    cookies: document.getElementById('settingYoutubeCookies').value
                };
            } else if (service === 'spotify-cookies') {
                body = {
                    cookies: document.getElementById('settingSpotifyCookies').value
                };
            } else if (service === 'apprise') {
                body = {
                    url: document.getElementById('settingAppriseUrl').value.trim()
                };
            } else if (service === 'email') {
                body = {
                    smtp_host: document.getElementById('settingSmtpHost').value.trim(),
                    smtp_port: Number(document.getElementById('settingSmtpPort').value),
                    smtp_user: document.getElementById('settingSmtpUser').value.trim(),
                    smtp_from: document.getElementById('settingSmtpFrom').value.trim(),
                    smtp_to: document.getElementById('settingSmtpTo').value.trim(),
                    smtp_tls: document.getElementById('settingSmtpTls').checked
                };
                const smtpPassword = document.getElementById('settingSmtpPass').value;
                // A blank password field can mean "configured, but masked". Let
                // the server use the saved secret unless a replacement was typed.
                if (smtpPassword) body.smtp_pass = smtpPassword;
            }

            try {
                const response = await apiFetch(`/api/settings/test/${service}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body)
                });

                showTestResult(service, resultDiv, await response.json());
            } catch (error) {
                resultDiv.textContent = 'Connection test failed';
                resultDiv.className = 'test-result error';
                resultDiv.style.display = 'block';
            } finally {
                btn.disabled = false;
                btn.textContent = btnLabel;
            }
        }

        // Scrobbling: what each service is doing with this account's plays, and
        // connecting Last.fm, which happens on last.fm itself (approve, come back).
        let lastfmToken = '';

        function showStatusLine(div, text, kind) {
            div.textContent = text;
            div.className = text ? `test-result ${kind}` : 'test-result';
        }

        function waitingText(entry) {
            if (!entry.pending) return '';
            return ` ${entry.pending} ${entry.pending === 1 ? 'listen is' : 'listens are'} waiting to send.`;
        }

        function showScrobblingStatus(data) {
            const lb = data.listenbrainz || {};
            const lbDiv = document.getElementById('listenbrainzScrobbleStatus');
            if (!lb.connected) {
                showStatusLine(lbDiv, '', '');
            } else if (lb.error) {
                showStatusLine(lbDiv, `${lb.error}${waitingText(lb)}`, 'warning');
            } else {
                const who = lb.user ? ` as ${lb.user}` : '';
                showStatusLine(lbDiv, `Scrobbling to ${lb.server || 'ListenBrainz'}${who}.${waitingText(lb)}`, 'success');
            }

            const fm = data.lastfm || {};
            const fmDiv = document.getElementById('lastfmStatus');
            const connectBtn = document.getElementById('lastfmConnectBtn');
            const disconnectBtn = document.getElementById('lastfmDisconnectBtn');
            connectBtn.hidden = !!fm.connected;
            connectBtn.disabled = !fm.available;
            disconnectBtn.hidden = !fm.connected;
            if (fm.connected) {
                document.getElementById('lastfmFinish').hidden = true;
                const who = fm.user ? ` as ${fm.user}` : '';
                const problem = fm.error || (!fm.available ? 'Last.fm is waiting for an admin to set its API key and shared secret.' : '');
                showStatusLine(fmDiv, problem ? `${problem}${waitingText(fm)}` : `Scrobbling to Last.fm${who}.${waitingText(fm)}`,
                    problem ? 'warning' : 'success');
            } else if (!fm.available) {
                showStatusLine(fmDiv, isAdmin()
                    ? 'Last.fm needs an API key and shared secret first: add them above and press Save Settings.'
                    : 'Last.fm is not set up on this server yet. Ask an admin to add its API key.', 'warning');
            } else if (!lastfmToken) {
                showStatusLine(fmDiv, '', '');
            }
        }

        async function loadScrobblingStatus() {
            try {
                const response = await apiFetch('/api/scrobbling/status');
                if (response.ok) showScrobblingStatus(await response.json());
            } catch (error) { /* a status line is not worth a toast */ }
        }

        async function startLastfmConnect() {
            const btn = document.getElementById('lastfmConnectBtn');
            const fmDiv = document.getElementById('lastfmStatus');
            // Opened now, while the click still counts, or a popup blocker eats it.
            const popup = window.open('', 'musicgrabber-lastfm');
            if (popup) popup.opener = null;
            btn.disabled = true;
            try {
                const response = await apiFetch('/api/scrobbling/lastfm/connect', { method: 'POST' });
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || 'Could not start connecting to Last.fm');
                lastfmToken = data.token;
                document.getElementById('lastfmAuthLink').href = data.url;
                document.getElementById('lastfmFinish').hidden = false;
                if (popup) popup.location.href = data.url;
                showStatusLine(fmDiv, popup
                    ? "Approve MusicGrabber in the new tab, then press I've Approved It."
                    : "Your browser blocked the new tab. Open the link below, approve MusicGrabber, then press I've Approved It.", 'warning');
            } catch (error) {
                popup?.close();
                showStatusLine(fmDiv, error.message, 'error');
            } finally {
                btn.disabled = false;
            }
        }

        async function finishLastfmConnect() {
            const btn = document.getElementById('lastfmFinishBtn');
            btn.disabled = true;
            try {
                const response = await apiFetch('/api/scrobbling/lastfm/finish', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ token: lastfmToken })
                });
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || 'Last.fm did not accept the connection');
                lastfmToken = '';
                document.getElementById('lastfmFinish').hidden = true;
                showToast('Last.fm connected');
                await loadScrobblingStatus();
            } catch (error) {
                showStatusLine(document.getElementById('lastfmStatus'), error.message, 'error');
            } finally {
                btn.disabled = false;
            }
        }

        async function disconnectLastfm() {
            if (!confirm('Stop scrobbling to Last.fm? Listens still waiting to send are dropped.')) return;
            try {
                const response = await apiFetch('/api/scrobbling/lastfm/disconnect', { method: 'POST' });
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || 'Could not disconnect Last.fm');
                showToast('Last.fm disconnected');
                await loadScrobblingStatus();
            } catch (error) {
                showToast(error.message, true);
            }
        }

        // Zarz verification by hand. The challenge page posts its grant back to
        // the window that opened it, then closes itself; from another device it
        // offers the grant as text to copy instead, which the paste box takes.
        let zarzOrigin = '';

        function showZarzVerification(data, message = '') {
            const statusDiv = document.getElementById('zarzVerifyStatus');
            if (message) {
                statusDiv.textContent = message;
                statusDiv.className = 'test-result warning';
            } else if (data.verified) {
                noticeVerificationNeeded([]);  // no need to wait for the next health poll
                statusDiv.textContent = `Verified until ${new Date(data.expires_at).toLocaleString()}, and refreshed before then.`;
                statusDiv.className = 'test-result success';
            } else if (data.cooling_down) {
                statusDiv.textContent = 'Not verified: the automatic check failed a moment ago. Verify it yourself below.';
                statusDiv.className = 'test-result error';
            } else {
                statusDiv.textContent = 'Not verified yet. The next Zarz download will try on its own first.';
                statusDiv.className = 'test-result warning';
            }
        }

        // One line on the sound analysis: on or off, how far through, in what mode.
        // Re-read every ten seconds while it works and the Settings tab is open.
        let soundAnalysisTimer = null;

        function formatSoundAnalysisStatus(status) {
            if (!status.available) return 'Not available in this install: the sound engine is missing.';
            const mode = status.mode === 'basic'
                ? 'Mode: basics only (tempo and loudness; the sound models are ' + (status.models?.state === 'downloading' ? 'downloading' : 'not downloaded yet') + ').'
                : 'Mode: full (sound, mood, and style).';
            let counts = `${Number(status.analysed).toLocaleString()} of ${Number(status.total).toLocaleString()} tracks analysed`;
            if (status.whole_library === false) counts += ` (pilot: your ${Number(status.pilot_tracks).toLocaleString()} most-played)`;
            if (!status.enabled) return `Off. ${counts} so far. ${mode}`;
            let line = counts;
            if (status.failed) line += `, ${Number(status.failed).toLocaleString()} could not be read`;
            if (status.running && status.paused) {
                line += `. Paused: ${status.paused}`;
            } else if (status.running && status.seconds_remaining) {
                const hours = status.seconds_remaining / 3600;
                line += hours >= 1.5 ? `, about ${Math.round(hours)} h to go`
                    : `, about ${Math.max(1, Math.round(status.seconds_remaining / 60))} min to go`;
            } else if (!status.running && status.analysed + status.failed >= status.total) {
                line += '. All done';
            }
            return `${line}. ${mode}`;
        }

        async function loadSoundAnalysisStatus() {
            clearTimeout(soundAnalysisTimer);
            soundAnalysisTimer = null;
            const line = document.getElementById('soundAnalysisStatus');
            if (!line || !isAdmin()) return;
            try {
                const response = await apiFetch('/api/settings/sound-analysis');
                if (!response.ok) throw new Error('Status failed');
                const status = await response.json();
                line.textContent = formatSoundAnalysisStatus(status);
                if (status.running && currentTab === 'settings') {
                    soundAnalysisTimer = setTimeout(loadSoundAnalysisStatus, 10000);
                }
            } catch (error) {
                line.textContent = 'Progress is not available just now.';
            }
        }

        async function loadZarzVerification() {
            if (!isAdmin()) return;
            try {
                const response = await apiFetch('/api/sources/zarz/verification');
                if (response.ok) showZarzVerification(await response.json());
            } catch (error) { /* the section simply stays quiet */ }
        }

        async function startZarzVerification() {
            const btn = document.getElementById('zarzVerifyBtn');
            // Opened now, while the click still counts, or a popup blocker eats it.
            const popup = window.open('', 'musicgrabber-zarz-verify');
            btn.disabled = true;
            try {
                const response = await apiFetch('/api/sources/zarz/verification/start', { method: 'POST' });
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || 'Could not start a verification');
                if (!data.url) {
                    popup?.close();
                    showZarzVerification(data);
                    return;
                }
                zarzOrigin = new URL(data.url).origin;
                document.getElementById('zarzVerifyLink').href = data.url;
                document.getElementById('zarzVerifyPaste').hidden = false;
                if (popup) popup.location.href = data.url;
                showZarzVerification(data, popup
                    ? 'Tick the box in the new tab. It closes itself when done.'
                    : 'Your browser blocked the new tab. Open the link below, tick the box, and paste what it gives you.');
            } catch (error) {
                popup?.close();
                showZarzVerification({}, error.message);
            } finally {
                btn.disabled = false;
            }
        }

        async function finishZarzVerification(grant) {
            const btn = document.getElementById('zarzVerifyFinishBtn');
            btn.disabled = true;
            try {
                const response = await apiFetch('/api/sources/zarz/verification/finish', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ grant })
                });
                const data = await response.json();
                if (!response.ok) throw new Error(data.detail || 'The verification was not accepted');
                zarzOrigin = '';
                document.getElementById('zarzVerifyGrant').value = '';
                document.getElementById('zarzVerifyPaste').hidden = true;
                showZarzVerification(data);
                showToast('Zarz verified');
            } catch (error) {
                showZarzVerification({}, error.message);
            } finally {
                btn.disabled = false;
            }
        }

        window.addEventListener('message', (event) => {
            if (!zarzOrigin || event.origin !== zarzOrigin) return;
            if (event.data?.type !== 'zarz_grant' || typeof event.data.grant !== 'string') return;
            finishZarzVerification(event.data.grant);
        });

        // Verification by hand for any source with its own gateway session.
        // Zarz keeps its own hand-written pair above; new sources (Amazon) run
        // through this one, which reads and writes the source-prefixed elements
        // (amazonVerifyStatus, amazonVerifyBtn, ...) and the provider's page.
        function byHandVerification(sourceId, label, words = {}) {
            const say = {
                verified: (until) => `Verified until ${until}, and refreshed before then.`,
                opened: 'Tick the box in the new tab. It closes itself when done.',
                blocked: 'Your browser blocked the new tab. Open the link below, tick the box, and paste what it gives you.',
                ...words,
            };
            let origin = '';
            let popup = null;
            const popupName = `musicgrabber-${sourceId}-verify`;
            const el = (suffix) => document.getElementById(sourceId + 'Verify' + suffix);

            function show(data, message = '') {
                const statusDiv = el('Status');
                if (message) {
                    statusDiv.textContent = message;
                    statusDiv.className = 'test-result warning';
                } else if (data.verified) {
                    noticeVerificationNeeded([]);
                    statusDiv.textContent = say.verified(new Date(data.expires_at).toLocaleString());
                    statusDiv.className = 'test-result success';
                } else if (data.cooling_down) {
                    statusDiv.textContent = 'Not verified: the automatic check failed a moment ago. Verify it yourself below.';
                    statusDiv.className = 'test-result error';
                } else {
                    statusDiv.textContent = `Not verified yet. The next ${label} download will try on its own first.`;
                    statusDiv.className = 'test-result warning';
                }
            }

            async function load() {
                if (!isAdmin()) return;
                try {
                    const response = await apiFetch(`/api/sources/${sourceId}/verification`);
                    if (response.ok) show(await response.json());
                } catch (error) { /* the section simply stays quiet */ }
            }

            async function start() {
                const btn = el('Btn');
                popup = window.open('', popupName);
                btn.disabled = true;
                try {
                    const response = await apiFetch(`/api/sources/${sourceId}/verification/start`, { method: 'POST' });
                    const data = await response.json();
                    if (!response.ok) throw new Error(data.detail || 'Could not start a verification');
                    if (!data.url) {
                        popup?.close();
                        show(data);
                        return;
                    }
                    origin = new URL(data.url).origin;
                    el('Link').href = data.url;
                    el('Paste').hidden = false;
                    if (popup) popup.location.href = data.url;
                    show(data, popup ? say.opened : say.blocked);
                } catch (error) {
                    popup?.close();
                    show({}, error.message);
                } finally {
                    btn.disabled = false;
                }
            }

            async function finish(grant) {
                const btn = el('FinishBtn');
                if (btn.disabled) return;
                btn.disabled = true;
                try {
                    const response = await apiFetch(`/api/sources/${sourceId}/verification/finish`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ grant })
                    });
                    const data = await response.json();
                    if (!response.ok) throw new Error(data.detail || 'The verification was not accepted');
                    origin = '';
                    el('Grant').value = '';
                    el('Paste').hidden = true;
                    show(data);
                    showToast(`${label} verified`);
                } catch (error) {
                    show({}, error.message);
                } finally {
                    btn.disabled = false;
                }
            }

            const bookmark = el('Bookmark');
            if (bookmark) {
                el('Link').addEventListener('click', (event) => {
                    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
                    popup = window.open(el('Link').href, popupName);
                    if (popup) event.preventDefault();
                });
                bookmark.addEventListener('click', (event) => {
                    event.preventDefault();
                    show({}, 'Drag Send to MusicGrabber to your bookmarks bar, then use it on the Monochrome tab.');
                });
            }

            window.addEventListener('message', (event) => {
                if (!origin || event.origin !== origin) return;
                const type = bookmark ? 'monochrome_session' : 'zarz_grant';
                if (bookmark && event.source !== popup) return;
                if (event.data?.type !== type || typeof event.data.grant !== 'string') return;
                if (bookmark) {
                    if (el('FinishBtn').disabled) return;
                    event.ports[0]?.postMessage('received');
                }
                finish(event.data.grant);
            });

            return { load, start, finish };
        }

        const amazonVerification = byHandVerification('amazon', 'Amazon Music');
        const monochromeVerification = byHandVerification('monochrome', 'Monochrome', {
            verified: (until) => `Passed until ${until}. MusicGrabber renews it when a download needs it.`,
            opened: 'The Monochrome track is open in a new tab.',
            blocked: 'Your browser blocked the new tab. Use Open Monochrome below.',
        });

        // This function runs as a bookmark on Monochrome, with no access to MusicGrabber's page.
        async function sendMonochromeSession(musicGrabberOrigin) {
            if (location.origin !== 'https://monochrome.st') {
                alert('Use this bookmark on the Monochrome track tab.');
                return;
            }
            const deadline = Date.now() + 120000;
            let grant;
            while (Date.now() < deadline) {
                try {
                    grant = localStorage.getItem('playback-session')?.trim();
                } catch {
                    alert('Monochrome cannot access browser storage. Allow site data and try again.');
                    return;
                }
                if (grant) {
                    if (!grant.startsWith('{')) break;
                    try {
                        const pass = JSON.parse(grant);
                        if (pass.session && (pass.expires == null || pass.expires * 1000 > Date.now())) break;
                    } catch { /* Wait for a fresh pass. */ }
                    grant = null;
                }
                await new Promise(resolve => setTimeout(resolve, 500));
            }
            if (!grant) {
                alert('No pass after two minutes. Press Play, complete any human check, and use the bookmark again.');
                return;
            }
            if (window.opener && !window.opener.closed) {
                const { port1, port2 } = new MessageChannel();
                const received = await new Promise(resolve => {
                    const timer = setTimeout(() => resolve(false), 3000);
                    port1.onmessage = event => {
                        clearTimeout(timer);
                        resolve(event.data === 'received');
                    };
                    try {
                        window.opener.postMessage({ type: 'monochrome_session', grant }, musicGrabberOrigin, [port2]);
                    } catch {
                        clearTimeout(timer);
                        resolve(false);
                    }
                });
                port1.close();
                if (received) {
                    alert('MusicGrabber received the pass. Return to Settings for the verification result.');
                    return;
                }
            }
            if (!confirm('No receipt from ' + musicGrabberOrigin + '. Copy the pass for manual pasting there?')) return;
            try {
                await navigator.clipboard.writeText(grant);
                alert('Pass copied. Return to MusicGrabber, open Paste a copied pass, and paste it there.');
            } catch {
                prompt('Copy this private pass and paste it only into ' + musicGrabberOrigin + ' under Paste a copied pass.', grant);
            }
        }

        const monochromeBookmark = document.getElementById('monochromeVerifyBookmark');
        monochromeBookmark.href = 'javascript:' + encodeURIComponent(
            `void (${sendMonochromeSession})(${JSON.stringify(location.origin)})`
        );

        // The Monochrome test reports a whole ladder of legs rather than a single
        // yes/no, so it gets its own renderer instead of squeezing into testConnection.
        async function testSourceDownloads(sourceId, buttonId, resultId, stepsId) {
            const btn = document.getElementById(buttonId);
            const resultDiv = document.getElementById(resultId);
            const stepsDiv = document.getElementById(stepsId);

            btn.disabled = true;
            btn.textContent = 'Testing (this can take a minute)...';
            resultDiv.className = 'test-result';
            resultDiv.style.display = 'none';
            stepsDiv.hidden = true;
            stepsDiv.innerHTML = '';

            try {
                const response = await apiFetch(`/api/sources/${sourceId}/diagnostic`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: '{}'
                });
                const data = await response.json();

                const steps = Array.isArray(data.steps) ? data.steps : [];
                const anyWarning = steps.some(step => step.status === 'warn');
                resultDiv.textContent = data.elapsed
                    ? `${data.message} (${data.elapsed}s)`
                    : (data.message || 'Test failed');
                resultDiv.className = data.success
                    ? (anyWarning ? 'test-result warning' : 'test-result success')
                    : 'test-result error';
                resultDiv.style.display = 'block';

                if (steps.length || data.hint) {
                    stepsDiv.innerHTML = '';
                    steps.forEach(step => {
                        const row = document.createElement('div');
                        row.className = `diag-step ${step.status || 'skip'}`;
                        const status = document.createElement('span');
                        status.className = 'diag-step-status';
                        status.textContent = step.status || '';
                        const body = document.createElement('div');
                        body.className = 'diag-step-body';
                        const name = document.createElement('span');
                        name.className = 'diag-step-name';
                        name.textContent = step.name || '';
                        body.appendChild(name);
                        if (step.detail) {
                            const detail = document.createElement('span');
                            detail.className = 'diag-step-detail';
                            detail.textContent = step.detail;
                            body.appendChild(detail);
                        }
                        row.appendChild(status);
                        row.appendChild(body);
                        stepsDiv.appendChild(row);
                    });
                    if (data.hint) {
                        const hint = document.createElement('div');
                        hint.className = 'diag-hint';
                        hint.textContent = `Likely cause: ${data.hint}`;
                        stepsDiv.appendChild(hint);
                    }
                    stepsDiv.hidden = false;
                }
            } catch (error) {
                resultDiv.textContent = 'Download test failed to run; check the server logs';
                resultDiv.className = 'test-result error';
                resultDiv.style.display = 'block';
            } finally {
                btn.disabled = false;
                btn.textContent = 'Test Downloads';
            }
        }

        // Password field toggle
        function setPasswordToggle(btn, shown) {
            btn.innerHTML = `<i class="fa-solid ${shown ? 'fa-eye-slash' : 'fa-eye'}" aria-hidden="true"></i>`;
            btn.title = shown ? 'Hide' : 'Show';
            btn.setAttribute('aria-label', shown ? 'Hide' : 'Show');
            btn.setAttribute('aria-pressed', shown ? 'true' : 'false');
        }

        document.querySelectorAll('.password-toggle').forEach(btn => {
            const input = document.getElementById(btn.dataset.target);
            if (!input) return;
            btn.classList.add('input-icon-btn');
            setPasswordToggle(btn, false);
            inputActionsFor(input).prepend(btn);  // the eye before the cross
            btn.addEventListener('click', () => {
                const show = input.type === 'password';
                input.type = show ? 'text' : 'password';
                setPasswordToggle(btn, show);
            });
        });

        // =============================================================================
        // Check my config
        // =============================================================================

        // Where each check belongs in the page: the line beside its Test button,
        // where it has one, and otherwise the setting to jump to.
        const CONFIG_CHECK_INLINE = {
            'slskd': 'slskdTestResult',
            'prowlarr': 'prowlarrTestResult',
            'sabnzbd': 'sabnzbdTestResult',
            'qbittorrent': 'qbittorrentTestResult',
            'navidrome': 'navidromeTestResult',
            'jellyfin': 'jellyfinTestResult',
            'plex': 'plexTestResult',
            'lidarr': 'lidarrTestResult',
            'listenbrainz': 'listenbrainzTestResult',
            'youtube-cookies': 'youtubeCookiesTestResult',
            'spotify-cookies': 'spotifyCookiesTestResult',
            'apprise': 'appriseTestResult',
            'email': 'emailTestResult',
        };
        const CONFIG_CHECK_JUMP = {
            'folders': 'settingSinglesSubdir',
            'auto-import': 'settingAutoImportDir',
            'sources': 'settingSourceYoutube',
            'notify': 'settingNotifyOnSingles',
            'telegram': 'settingTelegramUrl',
            'webhook': 'settingWebhookUrl',
        };
        const CONFIG_CHECK_ICONS = { error: 'fa-circle-xmark', warn: 'fa-triangle-exclamation', ok: 'fa-circle-check' };

        // Whether the form differs from what is saved. The folder pickers are left
        // out: Save always sends them, so they would always look changed.
        function hasUnsavedSettings() {
            if (!settingsLoaded) return false;
            _syncNotifyOnHidden();
            _syncPlayerTypeHidden();
            return Object.entries(settingsFieldMap).some(([key, elementId]) => {
                if (envOverrides.includes(key) || key.endsWith('_subdir')) return false;
                const element = document.getElementById(elementId);
                if (!element) return false;
                if (element.type === 'checkbox') return element.checked !== originalValues[key];
                const value = element.value.trim();
                if (sensitiveFields.includes(key) && originalValues[key] === null) return value !== '';
                return value !== originalValues[key];
            });
        }

        // Shows a check beside its Test button, as the button would. False when
        // the check has no Test button to sit beside.
        function showConfigCheckInline(item) {
            const resultDiv = document.getElementById(CONFIG_CHECK_INLINE[item.id] || '');
            if (!resultDiv || item.status === 'off') return false;
            showTestResult(item.id, resultDiv, {
                success: item.status !== 'error',
                warning: item.status === 'warn',
                message: item.message,
                real_path: item.real_path,
                real_path_hint: item.real_path_hint,
                user: item.user,
                saved: item.saved,
            });
            return true;
        }

        function closeConfigCheck() {
            document.getElementById('configCheckPanel').hidden = true;
        }

        // Switch to the setting's pill, bring it into view and give it a nudge.
        function jumpToSetting(elementId) {
            const element = document.getElementById(elementId);
            if (!element) return;
            const mode = element.closest('.mode-panel')?.dataset.mode;
            const pill = mode && document.querySelector(`#settingsModePills .pill[data-value="${CSS.escape(mode)}"]`);
            if (pill && !pill.classList.contains('active')) pill.click();
            closeConfigCheck();
            requestAnimationFrame(() => {
                element.scrollIntoView({ behavior: 'smooth', block: 'center' });
                element.classList.remove('config-check-flash');
                void element.offsetWidth;
                element.classList.add('config-check-flash');
            });
        }

        function configCheckNote(text) {
            const note = document.createElement('div');
            note.className = 'config-check-note';
            note.textContent = text;
            return note;
        }

        function configCheckRow(item) {
            const row = document.createElement('div');
            row.className = `config-check-row ${item.status}`;
            const icon = document.createElement('i');
            icon.className = `fa-solid ${CONFIG_CHECK_ICONS[item.status]}`;
            const text = document.createElement('div');
            text.className = 'config-check-text';
            const label = document.createElement('strong');
            label.textContent = item.label;
            const message = document.createElement('span');
            message.textContent = item.real_path === false && item.real_path_hint
                ? `${item.message}. ${item.real_path_hint}`
                : item.message;
            text.append(label, message);
            row.append(icon, text);
            const target = CONFIG_CHECK_INLINE[item.id] || CONFIG_CHECK_JUMP[item.id];
            if (target && item.status !== 'ok') {
                const go = document.createElement('button');
                go.type = 'button';
                go.className = 'btn btn-ghost config-check-go';
                go.textContent = 'Go';
                go.addEventListener('click', () => jumpToSetting(target));
                row.append(go);
            }
            return row;
        }

        function renderConfigCheck(data, unsaved) {
            const order = { error: 0, warn: 1, ok: 2 };
            const shown = data.checks.filter(item => item.status in order)
                .sort((a, b) => order[a.status] - order[b.status]);
            const notSetUp = data.checks.filter(item => item.status === 'off').map(item => item.label);
            const count = (status) => shown.filter(item => item.status === status).length;
            const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
            const errors = count('error');
            const warnings = count('warn');
            const verdict = [errors && plural(errors, 'problem'), warnings && plural(warnings, 'warning')]
                .filter(Boolean).join(', ') || 'All good';

            const summary = document.getElementById('configCheckSummary');
            summary.textContent = `${verdict} · ${data.elapsed}s`;
            summary.className = `config-check-summary ${errors ? 'error' : warnings ? 'warn' : 'ok'}`;

            const list = document.getElementById('configCheckList');
            list.replaceChildren();
            if (unsaved) {
                list.append(configCheckNote('You have unsaved changes, so this checked what is saved. Save to check them too.'));
            }
            shown.forEach(item => list.append(configCheckRow(item)));
            if (notSetUp.length) list.append(configCheckNote(`Not set up: ${notSetUp.join(', ')}`));
        }

        async function runConfigCheck() {
            const btn = document.getElementById('checkConfigBtn');
            const summary = document.getElementById('configCheckSummary');
            const list = document.getElementById('configCheckList');
            const unsaved = hasUnsavedSettings();

            btn.disabled = true;
            summary.textContent = 'Checking...';
            summary.className = 'config-check-summary';
            list.replaceChildren(configCheckNote('Asking every saved connection whether it works. Cookies can take a few seconds.'));
            document.getElementById('configCheckPanel').hidden = false;

            try {
                const response = await apiFetch('/api/settings/check', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: '{}'
                });
                if (!response.ok) throw new Error(`HTTP ${response.status}`);
                const data = await response.json();
                data.checks.forEach(showConfigCheckInline);
                renderConfigCheck(data, unsaved);
            } catch (error) {
                console.error('Config check failed:', error);
                summary.textContent = 'Check failed';
                summary.className = 'config-check-summary error';
                list.replaceChildren(configCheckNote('The check could not run. Try again, or look in the server logs.'));
            } finally {
                btn.disabled = false;
            }
        }

        // After a save, check whatever was just changed, beside its Test button.
        // The toast is for anything wrong, since it may be on another pill.
        async function checkSavedSettings(keys) {
            if (!keys.length || isPeon()) return;
            try {
                const response = await apiFetch('/api/settings/check', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ changed: keys })
                });
                if (!response.ok) return;
                const { checks } = await response.json();
                checks.forEach(showConfigCheckInline);
                if (checks.some(item => item.id === 'listenbrainz')) loadScrobblingStatus();
                const wrong = checks.filter(item => item.status === 'error' || item.status === 'warn');
                if (wrong.length === 1) {
                    showToast(`Saved, but ${wrong[0].label}: ${wrong[0].message}`, wrong[0].status === 'error');
                } else if (wrong.length) {
                    showToast(`Saved, but ${wrong.map(item => item.label).join(', ')} need a look. Check my config has the details.`,
                        wrong.some(item => item.status === 'error'));
                }
            } catch (error) {
                console.error('Post-save check failed:', error);
            }
        }

        // Settings event listeners
        document.getElementById('saveSettingsBtn').addEventListener('click', saveSettings);
        document.getElementById('checkConfigBtn').addEventListener('click', runConfigCheck);
        document.getElementById('configCheckClose').addEventListener('click', closeConfigCheck);
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') closeConfigCheck();
        });
        document.getElementById('testSlskdBtn').addEventListener('click', () => testConnection('slskd'));
        document.getElementById('testProwlarrBtn').addEventListener('click', () => testConnection('prowlarr'));
        document.getElementById('testSabnzbdBtn').addEventListener('click', () => testConnection('sabnzbd'));
        document.getElementById('testQbittorrentBtn').addEventListener('click', () => testConnection('qbittorrent'));
        document.getElementById('testNavidromeBtn').addEventListener('click', () => testConnection('navidrome'));
        document.getElementById('testJellyfinBtn').addEventListener('click', () => testConnection('jellyfin'));
        document.getElementById('testPlexBtn').addEventListener('click', () => testConnection('plex'));
        document.getElementById('testLidarrBtn').addEventListener('click', () => testConnection('lidarr'));
        document.getElementById('testListenbrainzBtn').addEventListener('click', () => testConnection('listenbrainz'));
        document.getElementById('lastfmConnectBtn').addEventListener('click', startLastfmConnect);
        document.getElementById('lastfmFinishBtn').addEventListener('click', finishLastfmConnect);
        document.getElementById('lastfmDisconnectBtn').addEventListener('click', disconnectLastfm);
        document.getElementById('testYoutubeCookiesBtn').addEventListener('click', () => testConnection('youtube-cookies'));
        document.getElementById('testSpotifyCookiesBtn').addEventListener('click', () => testConnection('spotify-cookies'));
        document.getElementById('testMonochromeBtn').addEventListener('click', () => testSourceDownloads('monochrome', 'testMonochromeBtn', 'monochromeTestResult', 'monochromeTestSteps'));
        document.getElementById('testSoundcloudBtn').addEventListener('click', () => testSourceDownloads('soundcloud', 'testSoundcloudBtn', 'soundcloudTestResult', 'soundcloudTestSteps'));
        document.getElementById('zarzVerifyBtn').addEventListener('click', startZarzVerification);
        document.getElementById('zarzVerifyFinishBtn').addEventListener('click', () => finishZarzVerification(document.getElementById('zarzVerifyGrant').value));
        document.getElementById('amazonVerifyBtn').addEventListener('click', () => amazonVerification.start());
        document.getElementById('amazonVerifyFinishBtn').addEventListener('click', () => amazonVerification.finish(document.getElementById('amazonVerifyGrant').value));
        document.getElementById('monochromeVerifyBtn').addEventListener('click', () => monochromeVerification.start());
        document.getElementById('monochromeVerifyFinishBtn').addEventListener('click', () => monochromeVerification.finish(document.getElementById('monochromeVerifyGrant').value));
        document.getElementById('testAppriseBtn').addEventListener('click', () => testConnection('apprise'));
        document.getElementById('testEmailBtn').addEventListener('click', () => testConnection('email'));
        const uploadYoutubeCookiesBtn = document.getElementById('uploadYoutubeCookiesBtn');
        const youtubeCookiesFile = document.getElementById('youtubeCookiesFile');
        const youtubeCookiesTextarea = document.getElementById('settingYoutubeCookies');
        const clearYoutubeCookiesBtn = document.getElementById('clearYoutubeCookiesBtn');

        uploadYoutubeCookiesBtn?.addEventListener('click', () => {
            if (envOverrides.includes('youtube_cookies')) {
                showToast('YouTube cookies are locked by environment settings', true);
                return;
            }
            youtubeCookiesFile?.click();
        });

        youtubeCookiesFile?.addEventListener('change', async (event) => {
            const file = event.target.files?.[0];
            if (!file) return;
            try {
                const text = await file.text();
                if (youtubeCookiesTextarea) {
                    youtubeCookiesTextarea.value = text;
                }
                showToast('Cookies loaded, saving...');
                await saveSettings();
                showToast('Cookies updated');
                _updateCookieExpiryHint();
            } catch (error) {
                console.error('Failed to read cookies file:', error);
                showToast('Failed to read cookies file', true);
            } finally {
                event.target.value = '';
            }
        });

        clearYoutubeCookiesBtn?.addEventListener('click', async () => {
            if (envOverrides.includes('youtube_cookies')) {
                showToast('YouTube cookies are locked by environment settings', true);
                return;
            }
            if (!youtubeCookiesTextarea) return;
            youtubeCookiesTextarea.value = '';
            youtubeCookiesTextarea.dataset.forceClear = 'true';
            showToast('Clearing cookies...');
            await saveSettings();
            _updateCookieExpiryHint();
        });

        const uploadSpotifyCookiesBtn = document.getElementById('uploadSpotifyCookiesBtn');
        const spotifyCookiesFile = document.getElementById('spotifyCookiesFile');
        const spotifyCookiesTextarea = document.getElementById('settingSpotifyCookies');
        const clearSpotifyCookiesBtn = document.getElementById('clearSpotifyCookiesBtn');

        uploadSpotifyCookiesBtn?.addEventListener('click', () => {
            spotifyCookiesFile?.click();
        });

        spotifyCookiesFile?.addEventListener('change', async (event) => {
            const file = event.target.files?.[0];
            if (!file) return;
            try {
                const text = await file.text();
                if (spotifyCookiesTextarea) {
                    spotifyCookiesTextarea.value = text;
                }
                showToast('Cookies loaded, saving...');
                await saveSettings();
                showToast('Spotify cookies updated');
            } catch (error) {
                console.error('Failed to read Spotify cookies file:', error);
                showToast('Failed to read cookies file', true);
            } finally {
                event.target.value = '';
            }
        });

        clearSpotifyCookiesBtn?.addEventListener('click', async () => {
            if (!spotifyCookiesTextarea) return;
            spotifyCookiesTextarea.value = '';
            spotifyCookiesTextarea.dataset.forceClear = 'true';
            showToast('Clearing Spotify cookies...');
            await saveSettings();
            _updateSpotifyCookieHint(null);
        });

        document.getElementById('userInfoToggle')?.addEventListener('click', () => {
            const panel = document.getElementById('userInfoPanel');
            const btn = document.getElementById('userInfoToggle');
            if (!panel || !btn) return;
            const open = panel.hasAttribute('hidden');
            if (open) {
                panel.removeAttribute('hidden');
                btn.setAttribute('aria-expanded', 'true');
            } else {
                panel.setAttribute('hidden', '');
                btn.setAttribute('aria-expanded', 'false');
            }
        });

        async function loadUsers() {
            if (!isAdmin()) return;
            try {
                const resp = await apiFetch('/api/users');
                if (!resp.ok) return;
                const data = await resp.json();
                const listEl = document.getElementById('userList');
                const warningEl = document.getElementById('firstUserWarning');
                const roleEl = document.getElementById('newUserRole');
                if (!listEl) return;
                const currentUser = getCurrentUser();
                const noUsers = !data.users || data.users.length === 0;

                // Show the "point of no return" warning and lock role to Admin when
                // no users exist yet; the first account must always be admin.
                if (warningEl) warningEl.style.display = noUsers ? 'block' : 'none';
                if (roleEl) {
                    if (noUsers) roleEl.value = 'admin';
                    Array.from(roleEl.options).forEach(o => {
                        o.disabled = noUsers && o.value !== 'admin';
                    });
                }

                listEl.innerHTML = data.users.map(u => `
                    <div class="user-row">
                        <span class="user-row-name${u.id === currentUser?.id ? ' is-self' : ''}">${escapeHtml(u.username)}</span>
                        <span class="user-row-note">${u.role}</span>
                        ${u.oidc_linked ? '<span class="user-row-note user-row-sso" title="Linked to single sign-on">SSO</span>' : ''}
                        ${u.id !== currentUser?.id
                            ? `${u.oidc_linked ? `<button class="user-action-btn" ${uiAction('unlinkUserSso', [u.id, u.username])}>Unlink SSO</button>` : ''}
                               <button class="user-action-btn warning" ${uiAction('forcePasswordReset', [u.id, u.username])}>Force reset</button>
                               <button class="user-action-btn" ${uiAction('deleteUser', [u.id, u.username])}>Remove</button>`
                            : `<span class="user-row-note">(you)</span>`}
                    </div>
                `).join('') || '<p class="user-row-note">No users yet.</p>';
            } catch {}
        }

        async function createUser() {
            const username = document.getElementById('newUserUsername').value.trim();
            const password = document.getElementById('newUserPassword').value;
            const role = document.getElementById('newUserRole').value;
            const errorEl = document.getElementById('createUserError');

            if (!username || !password) {
                errorEl.textContent = 'Username and password are required.';
                errorEl.style.display = 'block';
                return;
            }

            try {
                const resp = await apiFetch('/api/users', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ username, password, role }),
                });
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok) {
                    errorEl.textContent = data.detail || 'Failed to create user.';
                    errorEl.style.display = 'block';
                    return;
                }
                errorEl.style.display = 'none';
                document.getElementById('newUserUsername').value = '';
                document.getElementById('newUserPassword').value = '';
                // Going from 0 to 1 users (first_user) or 1 to 2 (requires_login)
                // both flip into session-required mode. The current admin has no
                // session, so further requests will 401; clear state and bounce
                // to login rather than leaving the UI stuck on a stale view.
                if (data.first_user || data.requires_login) {
                    localStorage.clear();
                    sessionStorage.clear();
                    window.location.reload();
                    return;
                }
                await loadUsers();
            } catch {
                errorEl.textContent = 'Error creating user.';
                errorEl.style.display = 'block';
            }
        }

        async function deleteUser(userId, username) {
            if (!confirm(`Remove user "${username}"? This cannot be undone.`)) return;
            try {
                const resp = await apiFetch(`/api/users/${userId}`, { method: 'DELETE' });
                if (!resp.ok) {
                    const data = await resp.json().catch(() => ({}));
                    alert(data.detail || 'Failed to remove user.');
                    return;
                }
                await loadUsers();
            } catch {
                alert('Error removing user.');
            }
        }

        async function unlinkUserSso(userId, username) {
            if (!confirm(`Unlink single sign-on from "${username}"?\n\nThey can link again from Settings after signing in with a password.`)) return;
            try {
                const resp = await apiFetch(`/api/users/${userId}/oidc`, { method: 'DELETE' });
                if (!resp.ok) {
                    const data = await resp.json().catch(() => ({}));
                    alert(data.detail || 'Failed to unlink single sign-on.');
                    return;
                }
                await loadUsers();
            } catch {
                alert('Error unlinking single sign-on.');
            }
        }

        async function forcePasswordReset(userId, username) {
            if (!confirm(`Force "${username}" to set a new password on next login?\n\nTheir current sessions will be terminated immediately.`)) return;
            try {
                const resp = await apiFetch(`/api/users/${userId}/force-password-change`, { method: 'PUT' });
                if (!resp.ok) {
                    const data = await resp.json().catch(() => ({}));
                    alert(data.detail || 'Failed to flag user for password reset.');
                    return;
                }
                await loadUsers();
            } catch {
                alert('Error flagging user for password reset.');
            }
        }


        const telegramConnection = (() => {
            const byId = id => document.getElementById(id);
            const base = '/api/telegram';
            const picker = byId('telegramChannelPicker');
            const qrImage = byId('telegramQrImage');
            let state = 'disconnected';
            let qrPoll = 0;

            // .test-result stays invisible until it is given a kind.
            function say(text, kind) {
                const line = byId('telegramStatus');
                line.textContent = text;
                line.className = text ? `test-result ${kind}` : 'test-result';
            }

            function show(status, message) {
                state = status;
                const pending = status === 'code_required' || status === 'password_required';
                say(message || {
                    connected: 'Connected to Telegram.',
                    qr_required: 'Waiting for you to scan the QR code in Telegram.',
                    code_required: 'Enter the sign-in code. Telegram usually sends it as a message in its own app, not as a text.',
                    password_required: 'Enter your Telegram two-step verification password.',
                }[status] || '', 'success');
                byId('telegramStart').hidden = status !== 'disconnected';
                byId('telegramFinish').hidden = !pending;
                byId('telegramQr').hidden = status !== 'qr_required';
                if (status !== 'qr_required') {
                    qrPoll++;
                    qrImage.hidden = true;
                    qrImage.removeAttribute('src');
                }
                byId('telegramSecretLabel').textContent = status === 'password_required'
                    ? 'Two-step verification password' : 'Sign-in code';
                byId('telegramConnected').hidden = status !== 'connected';
                byId('telegramDisconnectRow').hidden = status === 'disconnected' || status === 'qr_required';
                if (status !== 'connected') {
                    picker.replaceChildren();
                    picker.disabled = true;
                    byId('telegramWatchChannel').disabled = true;
                }
            }

            async function request(path, method = 'GET', body) {
                const options = { method };
                if (body) {
                    options.headers = { 'Content-Type': 'application/json' };
                    options.body = JSON.stringify(body);
                }
                const response = await apiFetch(base + path, options);
                const data = await response.json().catch(() => ({}));
                if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Telegram request failed.');
                return data;
            }

            function bind(id, action) {
                const button = byId(id);
                button.addEventListener('click', async () => {
                    button.disabled = true;
                    try { await action(); }
                    catch (error) { say(error.message, 'error'); }
                    finally { button.disabled = false; }
                });
            }

            async function pollQr(pollId) {
                if (pollId !== qrPoll) return;
                try {
                    const result = await request('/connection/qr');
                    if (pollId !== qrPoll) return;
                    if (result.status !== 'qr_required') {
                        show(result.status, result.message);
                        return;
                    }
                    const src = result.image ? 'data:image/png;base64,' + result.image : '';
                    if (src && qrImage.getAttribute('src') !== src) qrImage.src = src;
                    if (!src) qrImage.removeAttribute('src');
                    qrImage.hidden = !src;
                    setTimeout(() => pollQr(pollId), 1000);
                } catch (error) {
                    if (pollId !== qrPoll) return;
                    show('disconnected');
                    say(error.message, 'error');
                }
            }

            bind('telegramStartQr', async () => {
                const hash = byId('telegramApiHash');
                const result = await request('/connection/qr', 'POST', {
                    api_id: Number(byId('telegramApiId').value), api_hash: hash.value,
                });
                hash.value = '';
                show(result.status);
                pollQr(++qrPoll);
            });
            bind('telegramCancelQr', async () => {
                const result = await request('/connection/qr', 'DELETE');
                show(result.status);
            });
            bind('telegramSendCode', async () => {
                const hash = byId('telegramApiHash');
                const phone = byId('telegramPhone');
                const result = await request('/connection/start', 'POST', {
                    api_id: Number(byId('telegramApiId').value), api_hash: hash.value, phone: phone.value,
                });
                hash.value = phone.value = '';
                show(result.status, result.message);
            });
            bind('telegramVerify', async () => {
                const input = byId('telegramSecret');
                const value = input.value;
                input.value = '';
                const key = state === 'password_required' ? 'password' : 'code';
                const result = await request('/connection/finish', 'POST', { [key]: value });
                show(result.status, result.message);
            });
            bind('telegramDisconnect', async () => {
                try { await request('/connection', 'DELETE'); }
                finally { show((await request('/connection')).status); }
            });
            bind('telegramListChannels', async () => {
                const data = await request('/channels');
                picker.replaceChildren(...data.channels.map(channel => new Option(channel.title, channel.id)));
                picker.disabled = data.channels.length === 0;
                byId('telegramWatchChannel').disabled = picker.disabled;
                if (data.channels.length) say('Choose a channel from your Telegram account.', 'success');
                else say('No broadcast channels found.', 'warning');
            });
            bind('telegramWatchChannel', async () => {
                const lookback = byId('telegramLookback');
                if (!picker.value || !lookback.reportValidity()) return;
                const { url } = await request('/channels/' + encodeURIComponent(picker.value) + '/link?last=' + lookback.value);
                document.querySelector('.tab[data-tab="watched"]')?.click();
                document.querySelector('#watchedModePills [data-value="playlists"]')?.click();
                watchedUrlInput.value = url;
                watchedUrlInput.focus();
                watchedUrlInput.scrollIntoView({ block: 'center' });
            });
            return { async load() {
                try {
                    const result = await request('/connection');
                    show(result.status, result.message);
                    if (state === 'qr_required') pollQr(++qrPoll);
                }
                catch { /* settings may be open in a non-admin account */ }
            } };
        })();
