# API Reference

Everything the web UI does goes through this API, so anything it can do, a script
can too. Endpoints are grouped by area below.

**Authentication:** a single-user install with no API key needs nothing. Set an API
key and requests need `X-API-Key: <key>`; on a multi-user install, sign in with
`POST /api/auth/login` and send `Authorization: Bearer <token>`. `X-API-Key` still
works there, as admin. See [Multi-User and Security](security.md).

**Generated docs:** the running app serves its own documentation at `/docs` (Swagger
UI) and `/redoc`, with every request and response shape, and the raw schema at
`/openapi.json`. Add your `ROOT_PATH` in front if you set one. The two viewer pages
open straight from the browser either way: they fetch the schema with whatever this
browser is signed in to MusicGrabber with, and Swagger's **Try it out** sends the same
login. Not signed in, the page says so and links to the main page. The schema itself
still needs the login or API key, so a script fetches it with curl:

```bash
curl -H "Authorization: Bearer $TOKEN" http://localhost:38274/openapi.json
```


## Core

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/` | Web UI |
| `GET` | `/?search=...` | The main page, with a Tracks search for those words started on arrival (how the player hands over a search) |
| `GET` | `/player` | The [player](player.md) page. Public like `/`, since it is a shell; what it loads from `/api` is not |
| `GET` | `/player2` | The [native player](player.md#native-player) page, with the same authentication and library endpoints as Winamp |
| `GET` | `/player2.webmanifest` | The native player's web app manifest, for [installing it](player.md#installing-the-player-and-listening-offline) on a phone or tablet. Public, like the page |
| `GET` | `/player2-sw.js` | The native player's service worker, carrying this build's list of files to keep for offline use. Public, served with `Cache-Control: no-cache` |
| `GET` | `/favicon.ico` | Favicon |
| `GET` | `/api/config` | Get server config (version, defaults, auth_required, configured `listen_addr` and integer `listen_port`). On installs that need a login, an unauthenticated caller only gets `version`, `root_path`, `auth_required`, `auth_mode` and `users_exist`; send a Bearer token or `X-API-Key` for the rest |
| `GET` | `/api/update-check` | Running version, latest release on GitLab, and whether an update is available. Add `?android=true` for an `android` object with `version`, `min_android`, `url`, and `sha256`, or `null` if unavailable or disabled. Successful checks are cached for 12 hours, failures for one hour; never contacts GitLab when the update check is off |
| `GET` | `/api/music-dirs` | List subdirectories of `MUSIC_DIR` for the download path picker. Use `path` for a subfolder and `recursive=true` for nested directories. Paths with parent-directory segments (`..`) or NUL characters, or paths that resolve outside the music directory, return 400 |
| `GET` | `/api/playlists` | List watched playlists and `.m3u` files (for playlist routing selector). A watched playlist is routed by `name`, its source's, and shown by `label`, which is its custom name when it has one |

## Authentication

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/auth/login` | Authenticate user and return session token |
| `POST` | `/api/auth/logout` | Invalidate session token |
| `GET` | `/api/auth/me` | Get current authenticated user info |
| `POST` | `/api/auth/download-token` | Issue single-use download token for a job file |
| `POST` | `/api/auth/stream-token` | Set an HttpOnly playback cookie; returns only `expires_in`. Renew during playback. Query-string playback credentials are refused |
| `PUT` | `/api/auth/password` | Change own password |
| `GET` | `/api/auth/oidc/login` | Start a single sign-on: redirects to the provider and sets a short-lived state cookie. 404 when SSO is off. `next=player2` brings the browser back to the native player instead; any other value is ignored |
| `GET` | `/api/auth/oidc/callback` | The provider's return leg. Requires the state cookie from the same browser, then redirects to `/?sso=1`, or to `/?sso_error=...` with a message (`/player2?sso=1` and `/player2?sso_error=...` for a sign-in started with `next=player2`). 404 when SSO is off |
| `POST` | `/api/auth/oidc/session` | Trade the callback's one-time HttpOnly cookie for `{"token", "user"}`. 401 without it, 404 when SSO is off |
| `GET` | `/api/auth/oidc/link` | `{"linked": bool}` for the signed-in account. 404 when SSO is off |
| `POST` | `/api/auth/oidc/link` | Start linking the signed-in account: sets the state cookie and returns `{"url"}` for the browser to follow. The callback then redirects to `/?sso_linked=1` |
| `DELETE` | `/api/auth/oidc/link` | Unlink the signed-in account from its identity |

## User Management (admin only)

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/users` | List all users |
| `POST` | `/api/users` | Create new user account |
| `DELETE` | `/api/users/{id}` | Remove user account |
| `PUT` | `/api/users/{id}/password` | Reset user password |
| `PUT` | `/api/users/{id}/role` | Change user role |
| `PUT` | `/api/users/{id}/force-password-change` | Flag user to change password on next login. Until they do, their requests other than `/api/auth/me`, `/password` and `/logout` get a 403 |
| `DELETE` | `/api/users/{id}/oidc` | Unlink a user's single sign-on identity, say after it was recreated at the provider. The account and its password stay |

## Settings

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/settings` | Get settings: admins see every setting, users their per-user slice, each with their own values merged over the shared ones. `?scope=shared` (admins only) returns the shared defaults without anyone's own values |
| `PUT` | `/api/settings` | Update settings: per-user keys go to the caller's own values (or the shared ones on a single-user install), others are admin-only and shared. `?scope=shared` (admins only) writes per-user keys to the shared defaults instead. `audio_format` accepts `flac`, `aiff`, `alac`, `opus`, or `mp3`; enable conversion with `default_convert_audio: true` |
| `POST` | `/api/settings/naming-preview` | Preview naming templates without saving. Body `singles_template`, `albums_template`, `singles_subdir`, `albums_subdir` (any left out use the saved ones). Returns `singles` and `albums`, each with the `template`, an `example` path (and a `multi_disc_example`), or the `error` that stops it being used, plus the `presets`. Not available to peons |
| `GET` | `/api/settings/sound-analysis` | Admins only. How far the [sound analysis](library-index.md#sound-analysis) has got: `enabled`, `available`, `running`, `paused` (why, if it is waiting), `mode` (`full` or `basic`), `models` (`state`, `have`, `total`, `error`), `analysed`, `failed`, `total`, and a rough `seconds_remaining` |
| `POST` | `/api/settings/test/slskd` | Test slskd connection |
| `POST` | `/api/settings/test/prowlarr` | Test Prowlarr: reachable, key accepted, a Usenet indexer and download client present |
| `POST` | `/api/settings/test/sabnzbd` | Test SABnzbd: reachable, key accepted, completed folder visible and writable |
| `POST` | `/api/settings/test/qbittorrent` | Test qBittorrent: reachable, login accepted, download folder readable |
| `POST` | `/api/settings/check` | Check my config: every saved setting that can be checked, at once, sending nothing. Body `{"changed": [setting keys]}` runs only the checks those keys affect; omit it for all. Returns `checks` (each `id`, `label`, `status` of `ok`/`warn`/`error`/`off`, and `message`) and `elapsed`. Standard users get only their own settings' checks; not available to peons |
| `POST` | `/api/settings/test/navidrome` | Test Navidrome connection |
| `POST` | `/api/settings/test/jellyfin` | Test Jellyfin connection |
| `POST` | `/api/settings/test/plex` | Test Plex connection and identify music library sections |
| `POST` | `/api/settings/test/lidarr` | Test Lidarr connection |
| `POST` | `/api/settings/test/listenbrainz` | Check a ListenBrainz token with optional `{token, url}`. An omitted URL uses the saved server, and an empty URL means listenbrainz.org. To test a different address before saving, an admin supplies that server's token. When the saved connection passes, the username is saved too. Returns `user` and `saved` on successful validation. Not available to peons |
| `POST` | `/api/settings/test/youtube-cookies` | Test YouTube cookie validity |
| `POST` | `/api/settings/test/spotify-cookies` | Test Spotify cookie validity |
| `POST` | `/api/settings/test/apprise` | Test Apprise notification URL |
| `POST` | `/api/settings/test/email` | Send a test email with SMTP settings |
| `GET` | `/api/settings/youtube-cookies/status` | Get cookie upload status |
| `GET` | `/api/settings/maintenance` | Preview database maintenance (orphan imports, Queue history counts, indexed paths) without changing anything (admin only) |
| `POST` | `/api/settings/maintenance` | Run a confirmed maintenance action: purge orphan imports, clear selected Queue history states, or reconcile/rebuild the path index (admin only) |

## Search and Preview

Track results expose `explicit` as `true`, `false`, or `null` for an unknown rating. A lyrics preference can adjust `relevance_score` for plausible matches.

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/sources` | List available search sources for the source selector, with each one's badge, colour, whether it can preview, which download pipeline (`direct`, `ytdlp` or `slskd`) carries it, and whether it fetches whole releases (`fetches_releases`: Usenet and torrents) |
| `POST` | `/api/sources/{source_id}/diagnostic` | Run a source's full download diagnostic end to end and report each step pass/warn/skip/fail (admin only). Monochrome and SoundCloud provide diagnostics. SoundCloud checks its device file, downloads and verifies protected audio, and removes it. Monochrome: it searches, checks the official API with a FLAC probe and the Indiachrome AAC/MP3 standby, downloads and probes a real track, then deletes it. Replaces `/api/settings/test/monochrome` |
| `GET` | `/api/sources/{source_id}/verification` | Admin only. Whether a source that needs verifying now and then (Zarz, Amazon Music, Monochrome) holds a live session: `verified`, `expires_at`, `cooling_down` after a failed automatic attempt, and `needs_person`, true once the automatic attempt has been refused and until someone verifies. 404 for a source with nothing to verify |
| `POST` | `/api/sources/{source_id}/verification/start` | Admin only. Start a verification for a person to complete in their own browser: the status plus `url`, the challenge page, valid for five minutes (or just the status, if a session was issued at once). For Monochrome the `url` opens a specific track on monochrome.st to play for browser verification |
| `POST` | `/api/sources/{source_id}/verification/finish` | Admin only. `{"grant": "..."}`, whatever the challenge page gave back (`grant=...`, the whole link, or the grant alone), exchanged for a session; returns the status. For Monochrome, the browser's `playback-session` value (its JSON, or the session alone), tried on a real recording before it is kept. 400 for text that is not a grant or session, one the provider refuses, or when no verification was started |
| `GET` | `/api/sources/health` | Get current source health, including whether either Monochrome instance can serve its real audio probe. Includes the static `build` token open tabs compare against to notice a redeploy, and `library`: null, or the music folder and a sentence saying how it differs from the library MusicGrabber remembers (where it is mounted from is shown to admins only), and `verification`: the switched-on sources whose own verification failed and now wait for an admin, as `{id, label}` (always empty for non-admins). Each source also carries `rate_limited`, `{road id: unix time it lifts}` for any of its roads the source itself is rate-limiting (empty when none), and a source with routes (Zarz) carries `routes`, the road ids it folds together |
| `POST` | `/api/sources/health/recheck` | Start an admin-only background re-check of every source |
| `POST` | `/api/search` | Search sources (`{"query": "...", "limit": 15, "source": "all/youtube/soundcloud/zvu4no/jiosaavn/monochrome/zarz/amazon/soulseek"}`); results expose `relevance_score` for ordering and `quality_tier` for declared audio quality. Without `timeout_secs`, a YouTube video URL as the query returns that video first with `"pinned": true`, followed by an ordinary search for the video's artist and title, minus the video itself; results stay ordered by `pinned` and then `relevance_score`. Zarz searches Tidal's developer catalogue API when app credentials are set, with a signed-out web player fallback and returns `zarz://tidal/<id>` handles for FLAC downloads; without `timeout_secs` it also opens up to three of the searched artist's albums for releases Tidal's track search leaves out, and a Tidal track link as the query (`tidal.com/track/<id>`, `tidal.com/browse/track/<id>`, `listen.tidal.com/track/<id>`) returns just that track, from Zarz alone. Amazon Music searches its signed-out US catalogue and returns `amazon://track/<ASIN>` handles. Without `timeout_secs`, an Amazon Music track URL or an album URL carrying `trackAsin` returns only that track when Amazon is enabled. With `"source": "all"`, an optional `"timeout_secs"` (seconds, above zero) answers with whatever has arrived by then, ranked as usual, instead of waiting up to `SEARCH_ALL_DEADLINE` (default 30) for the slowest source and the MusicBrainz duration check; results MusicBrainz has not scored by then stay unscored, and longer values are capped to the deadline. A source left behind by it is not counted towards parking that source. The library duplicate check shares that limit and `duplicate_notice` is `null` if the check is still running at the cutoff. Running source requests can finish in the background. Local logging for the `search_token` runs separately and can finish after the cutoff. A single-source search ignores `timeout_secs`. Added for [Plunderfin](https://gitlab.com/g33kphr33k/plunderfin), a Jellyfin plugin that searches as its user types |
| `POST` | `/api/search/stream` | Stream per-source status and ranked results as NDJSON, using the same `relevance_score`/`quality_tier` result contract. For a pasted YouTube video, the `start` event's `query` is the derived artist and title, and it carries the video as `pinned` (an array with one result) before any source reports. A `rescore` event carries updated `relevance_score`s (keyed by `source` and `video_id`) for results sent before the MusicBrainz duration check landed. The same optional `timeout_secs` also applies to single-source streams. The `done` event includes a `duplicate_notice` only when the check finishes within that limit |
| `POST` | `/api/search/slskd` | Search Soulseek via slskd (if configured); results use the same ranking and quality fields |
| `GET` | `/api/search/lyrics` | Find a song from a line of its lyrics (`?q=...`, at least three words, otherwise `400` with a plain-English message). Returns `{"library": [...], "suggestions": [...]}`: `library` is the signed-in account's owned tracks whose `.lrc` file or embedded lyrics contain the line, each shaped like a Native player track plus `lyric_line`, the stored line that matched best; `suggestions` is up to five `{"artist", "title", "video_title"}` songs a YouTube search thinks the line comes from. The two run in parallel and either can fail alone: the other still comes back, with a `warning` string saying what is missing (YouTube off or unreachable, or the library's lyric index not built yet) |
| `GET` | `/api/search/artwork` | Find display artwork for a search result (`?artist=...&title=...` or `?artist=...&album=...`); album lookups fall back to Apple Music's catalogue |
| `GET` | `/api/preview/{video_id}` | Get a streamable audio URL. Monochrome uses the ISRC in its complete `url` to find a matching Apple Music clip, up to 90 seconds of AAC. If unavailable, it uses `artist` and `title` hints to resolve the full stream. Zarz takes its `zarz://tidal/<id>` `url` and returns Tidal's 30-second MP3 clip, never the gateway's FLAC. An HLS stream (SoundCloud's only kind) comes back as an app-local `/api/preview/{key}/stream` address instead |
| `GET` | `/api/preview/{key}/stream` | Play an HLS preview as plain AAC (`audio/aac`, remuxed by ffmpeg, not re-encoded), for browsers without HLS such as Firefox. The key is issued by the call above, belongs to the user who asked, and lasts ten minutes; the playback cookie is accepted |
| `POST` | `/api/explore/similar` | Get similar artists via Apple Music's catalogue first, then ListenBrainz Labs (`{"artist": "...", "limit": 25}`). Each has `artist`, `apple_id`, and `picture`, the last two `null` when ListenBrainz supplied it; legacy `mode` is accepted but unused |

## Discovery

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/discover/rows` | Get recommendation rows seeded by listening/library history (`?limit=5&per_row=10`); returns `rows` and the seed `signal` (`native`, `navidrome`, `plex`, `listenbrainz`, `library`, `downloads`, or `none`). `listenbrainz` is the account's top artists for the last week from listenbrainz.org's statistics, asked only when the account has a ListenBrainz username and no other scrobble server. `native` is this account's own play history from the last 30 days, used once it holds at least 20 plays |
| `GET` | `/api/discover/taster` | Get an artist preview track (`?artist=...&apple_id=...`); 404 when no preview is available |
| `GET` | `/api/discover/weekly` | This week's "Made for you" list for the account, built on its first request of the ISO week and then kept. Returns `week` (`2026-W48`), `week_number`, and `tracks`: each has `id`, `kind` (`new_artist` or `missing`), `artist`, `title`, `reason`, `seed`, `preview_url`, `cover_url`, `duration` (seconds), and `owned`, which is checked against the library on every call. `signal` and `missing_skipped` are only set on the request that built the list (`signal` is `none` with nothing to go on, or `error` if the build failed; `missing_skipped` is true when the library index could not say what is owned, so only new artists are listed). A first build that finds no tracks is retried on the next request |
| `POST` | `/api/discover/weekly/rebuild` | Throw this week's list away and draw another, never repeating what it replaces. `rebuilt` is `false` when nothing new was found, in which case the existing list is returned unchanged |
| `POST` | `/api/discover/weekly/{id}/dismiss` | "Not for me": remove a track from the list for good. A dismissed `new_artist` track rules out the artist; a dismissed `missing` track rules out only that track. `404` for a row that is not on this account's current list |

A list with every track dismissed stays empty for the rest of its week unless it is rebuilt.

## Downloads

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/download` | Queue download (`{"video_id": "...", "title": "...", "source": "youtube/soundcloud/zvu4no/jiosaavn/monochrome/zarz/amazon/soulseek", "download_type": "single/playlist"}`). For Zarz and Amazon Music, pass the search result's `source_url` unchanged. The Tracks UI also returns its valid `search_token` and numeric `selected_duration_secs`; together they enable manual-result completeness checking. Pass the result's `album` as `selected_album` to scope duplicate checks to that album. For an album replacement, include the `album_repair` selection returned by `/api/albums/repair-track`; the server validates and preserves its destination and metadata |
| `GET` | `/api/jobs` | List recent jobs, including metadata provenance plus persistent acquisition cycle/attempt summaries and the latest 20 attempt records for linked tracks. `q` searches artist, title, album or playlist name before applying `limit` (default 20). `?import_id=...` instead returns every job belonging to one bulk import, in input order and unlimited; it can be combined with `q`. `status` keeps one exact job status (for example `failed`), also before `limit`, and combines with `q`. Results respect user visibility. `queue_totals` counts all visible jobs by status regardless of the search, status filter or limit, and is `null` when scoped to an import. `slim=1` leaves out twelve columns the web UI never reads (`final_path`, `override_dir`, `album_context`, `search_query`, `m3u_path`, `user_id`, `progress_at`, the bulk track counters and the acquisition ids); the Queue's background refresh uses it, and without it every column is returned as before. `page` (with `per_page`, default 25, at most 100) returns one page of the whole history instead of the newest `limit`, in the Queue tab's order: downloading, then queued, then the status named by `sort` (default `recent`, none), then newest first; the response adds `total`, `page`, `per_page` and `pages`, and a page past the end comes back as the last one. `find=<job id>` returns whichever page holds that job, with `found` saying whether it was there. Unless scoped to an import, `album_fetches` lists the visible album imports still busy before any of their tracks has a job, each with `import_id`, `artist`, `album` and `stage`. An `unsure` job (an import found something in the library that might be the track) carries `library_copy`, the path of that file, slim or not, and its `error` says what the file is tagged as |
| `GET` | `/api/jobs/downloadable` | Paginated list of completed jobs available to save to device (`?page=1&per_page=50`) |
| `GET` | `/api/jobs/{id}` | Get job status, metadata/source provenance, and persistent acquisition attempt history. For failed Zarz Tidal and Amazon downloads, the existing `error` text includes the failing step, HTTP status, and recognised provider code where available |
| `GET` | `/api/jobs/{id}/download` | Download the audio file to browser (completed jobs only; use bearer auth, a short-lived `download_token`, or `X-API-Key`) |
| `GET` | `/api/jobs/{id}/stream` | Stream audio file for in-browser playback (completed jobs only) |
| `POST` | `/api/jobs/{id}/retry` | Retry a failed download |
| `POST` | `/api/jobs/{id}/cancel` | Cancel a queued, downloading or Unsure job; no further source is tried, and a Soulseek transfer is removed from slskd. `409` if it has already finished |
| `POST` | `/api/jobs/{id}/ignore` | Ignore the watched playlist or artist track behind this job: refreshes stop fetching it, and the job is cancelled if still running. `400` for a job that is not from a watched source. `GET /api/jobs` marks such jobs with `watched_track` and `watched_track_ignored` |
| `POST` | `/api/jobs/{id}/unignore` | Undo Ignore for the track behind this job |
| `POST` | `/api/jobs/{id}/retry-next` | Append a Queue row and run the next automatic rescue cycle using the target's original identity, destination, conversion, and source allowlist |
| `GET` | `/api/jobs/{id}/rescue-candidates` | List the stored automatic candidates available for explicit manual rescue |
| `POST` | `/api/jobs/{id}/rescue-candidates/refresh` | Search the target's allowed sources again and refresh its stored rescue choices |
| `POST` | `/api/jobs/unsure/resolve` | Answer Unsure jobs (`{"verdict": "same"}` or `"different"`, optional `job_ids`; without it, every Unsure job you can see). `same` files each as already in the library, playlists included; `different` searches and downloads each as its import would have, without the duplicate check, through the shared download pool. Returns `resolved`, how many were still Unsure and yours to answer |
| `POST` | `/api/jobs/{id}/rescue-candidate` | Queue one server-stored candidate explicitly (`{"candidate_key":"..."}`) while preserving target routing and conversion |
| `GET` | `/api/jobs/{id}/tags` | The file's current album, album artist, year and track tags, as the tag editor opens with them. With `?full=1`, the Full view instead: `{fields: [{key, label, group, value, editable, multi}], other: [{key, value}], cover}`, being every tag MusicGrabber writes (several values joined with `; `), the tags it does not know (read-only), and whether the file has an embedded picture |
| `PATCH` | `/api/jobs/{id}/tags` | Correct artist/title/album/year/track tags and rename the file. The Full view adds `fields`, `{key: text}` for the fields that changed (`""` removes the tag, several values are separated with `;`); with it, the album, album artist, year and track number in the body are ignored and `artist` and `title` still go in their own keys. `422` for an unknown key, a number that is not a whole number above zero, or a track or disc number past its total |
| `GET` | `/api/jobs/{id}/musicbrainz-guess` | Get a MusicBrainz tag suggestion for the tag editor (`?artist=...&title=...&offset=0`) |
| `GET` | `/api/jobs/{id}/score-rationale` | Explain why an automated search picked this result |
| `DELETE` | `/api/jobs/{id}/file` | Move downloaded file to trash bin (was permanent delete before v2.5.3). Only the file recorded for the job is touched: `409` if it no longer sits inside your library, `500` if the bin refuses (the file stays put), and a `message` when it had already gone |
| `DELETE` | `/api/jobs/cleanup?confirm=true` | Deliberately delete Queue history (`status=completed/failed/stale/both`; omitted means completed and failed, and failed includes cancelled). Admins clear all users' rows, standard users clear their own, and peons cannot clear it |

## Bulk Import

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/bulk-import-async` | Bulk import songs (async, returns immediately). The optional `playlist_durations` object maps each trimmed line of `songs` to its expected length in seconds, including fractional seconds. Omit unknown lengths or send `null`. The optional `playlist_explicit` object maps those lines to `true` for explicit, `false` for non-explicit, or `null` for unknown. The optional `original_youtube_video_ids` object likewise maps each trimmed line to the YouTube video id it came from. The optional `track_albums` object maps a trimmed line to the album it is from, used instead of a looked-up one: `name`, and optionally `artist`, `year`, `track_number`, `disc_number` and `artwork_url` (Apple's `mzstatic.com` only) |
| `GET` | `/api/bulk-import/{id}/status` | Get async bulk import progress. `stage` says what an album import is busy with before its tracks have jobs (a Usenet download, say), and is `null` otherwise. `skipped` counts tracks the library already had, which never get a job; `unsure` counts those waiting in the Queue for an answer |
| `POST` | `/api/bulk-import/{id}/cancel` | Cancel untouched work; up to two active files may finish and completed files/Queue rows are retained |
| `GET` | `/api/bulk-imports` | List recent bulk imports |
| `GET` | `/api/bulk-import/youtube-music-library` | List the authenticated YouTube Music `account` (name and handle), saved `playlists` (ID and title), and saved `albums` (browse ID, title, and artist). The playlists include `LM` for Liked Music and `saved-songs` for the Songs shelf. Requires the account's YouTube cookies. Returns 422 if the cookies are missing or the YouTube Music account cannot be verified |
| `GET` | `/api/bulk-import/youtube-music-library/{playlist_id}` | Preview tracks from a selected YouTube Music playlist, `LM`, or `saved-songs`, using the same track, duration, and original video ID fields as `/api/fetch-playlist`. These library routes do not queue downloads |

## Playlist Fetching

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/fetch-playlist` | Fetch tracks from playlist URL (Spotify, including artist `/discography/all` links, YouTube, Apple Music, Amazon Music, SoundCloud sets and public profile Likes, Tidal, Beatport, Monochrome, Qobuz, Deezer, ListenBrainz, and UK Official Charts song charts). Spotify, YouTube, Apple Music, SoundCloud, Tidal, Monochrome, Deezer, and ListenBrainz reads can include `items` aligned with `tracks`, with `artist`, `title`, and `duration_seconds` (possibly fractional or `null`). Spotify items also carry `spotify_id`. Spotify, Apple Music, Tidal, and Deezer can report an `explicit` rating per item. `{"quick": true}` asks for a fast read that may be short (Spotify playlists return the first 100 tracks from the embed when available, and Spotify discographies are read in full). `partial: true` marks an incomplete tracklist. An optional `warning` explains a possibly incomplete read, including Tidal's 50-track embed fallback, or an informational issue such as a missing playlist name |
| `POST` | `/api/spotify-playlist` | Backwards-compat alias for `/api/fetch-playlist` |

## Long-Form YouTube Splitting

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/longform/detect` | Probe a single YouTube video for split eligibility (over the length threshold, and whether chapters/a cue sheet were found). No download. `url` must be a YouTube watch or youtu.be link; anything else is a 400 |
| `POST` | `/api/longform/split` | Confirm a split: download the video once, then cut and tag each segment (`{url, video_title, album_artist, segments: [{start_seconds, end_seconds, title, artist?}]}`) |
| `GET` | `/api/longform/{split_id}/status` | Poll a split's progress |
| `POST` | `/api/longform/{split_id}/cancel` | Ask an in-progress split to stop before its next segment |

## Statistics and Reporting

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/stats` | Get statistics (download counts, daily chart, top artists, search analytics) |
| `GET` | `/api/year-in-review` | The signed-in account's calendar year, added up: downloads, sources, quality, searches, plays, and ListenBrainz top artists (`?year=2026`; defaults to this year, or last year in January) |
| `DELETE` | `/api/stats?confirm=true` | Reset stats history (admin only; deletes completed/failed job history and search logs) |
| `GET` | `/api/mismatches` | Get watched playlist track match mismatches, each with `copy` saying where the held-back copy is now: `trash`, `library`, or `null` once it is gone (admin only) |
| `DELETE` | `/api/mismatches` | Clear the mismatch log (admin only) |
| `GET` | `/api/mismatches/{id}/stream` | Stream the held-back copy from its owner's Trash or library, for a listen before deciding (admin only) |
| `POST` | `/api/mismatches/{id}/restore` | Keep that copy: restore it from the bin if it was binned, complete the job, and mark the watched track downloaded (admin only) |
| `POST` | `/api/mismatches/{id}/retry` | Bin a copy still in the library, then retry for another with the name check on, as the job's owner (admin only) |
| `POST` | `/api/blacklist` | Report a bad track / block an uploader (admin only) |
| `GET` | `/api/blacklist` | List all blacklist entries (admin only) |
| `DELETE` | `/api/blacklist/{id}` | Remove a blacklist entry (admin only) |

## Watched Playlists

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/watched-playlists` | List all watched playlists. `append_only` marks a feed, which is always Append |
| `POST` | `/api/watched-playlists` | Add a playlist, Spotify artist discography, or RSS/Atom feed URL to watch. A feed is watched in Append whatever `sync_mode` asks for |
| `GET` | `/api/watched-playlists/schedule` | Get scheduler enablement and maximum sweep interval |
| `GET` | `/api/watched-playlists/orphans` | Find unclaimed audio left in watched-playlist folders |
| `POST` | `/api/watched-playlists/orphans/move` | Move selected orphaned files into the normal Singles layout |
| `GET` | `/api/watched-playlists/{id}` | Get watched playlist details |
| `PUT` | `/api/watched-playlists/{id}` | Update watched playlist settings. `sync_mode: "mirror"` on a feed is refused with 400. `custom_name` (up to 200 characters) gives it a name of its own, which its M3U takes too, while its folder keeps the source's; `""` goes back to the source's name. A rename that would land its M3U on a different existing file is refused with 409. `auto_move_orphans: true` makes a Mirror playlist move its departed tracks' files to Singles after each complete refresh |
| `DELETE` | `/api/watched-playlists/{id}` | Remove a watched playlist and atomically cancel its active refresh/import; up to two active files may finish, untouched jobs are cancelled, and Queue history remains |
| `POST` | `/api/watched-playlists/{id}/refresh` | Check playlist for new tracks. A fetch `warning` is returned when present. If the importer reports a partial tracklist, additions are queued, but existing tracks are kept until a complete refresh confirms departures. `total_tracks` counts fetched tracks; stored `last_track_count` includes retained active tracks during a partial refresh. Informational warnings do not block removals |
| `GET` | `/api/watched-playlists/{id}/missing` | List tracks with no successful download, plus downloaded tracks whose file the last refresh could not find (those carry `file_missing_at`). Ignored tracks are left out; `gave_up` marks a track refreshes have stopped retrying after five failed cycles, with `cycle_count` |
| `GET` | `/api/watched-playlists/{id}/tracks` | List all tracks with per-track status, `ignored_at`, `cycle_count` and `gave_up`; the summary adds an `ignored` count |
| `POST` | `/api/watched-playlists/{id}/tracks/{track_hash}/ignore` | Stop fetching this track: its running job is cancelled and refreshes skip it |
| `POST` | `/api/watched-playlists/{id}/tracks/{track_hash}/unignore` | Let refreshes fetch this track again |
| `DELETE` | `/api/watched-playlists/{id}/tracks/{track_hash}/file` | Move a watched track's file to trash and mark it missing, independently of disposable Queue history |
| `GET` | `/api/watched-playlists/{id}/track-candidates` | Search top candidate matches for a missing watched-playlist track (`?artist=...&title=...&limit=4`) |
| `POST` | `/api/watched-playlists/{id}/queue-track-candidate` | Queue a specific watched-playlist candidate (`{artist, title, video_id, source, source_url?, slskd_username?, slskd_filename?}`) |
| `POST` | `/api/watched-playlists/{id}/retry-track` | Retry a specific missing track with the automatic watched-playlist search (`{artist, title}`) |
| `POST` | `/api/watched-playlists/{id}/tracks/{track_hash}/match` | Use a file already in the library for a missing watched track (`{path}`, absolute); returns once the match is saved and rebuilds the M3U in the background |
| `POST` | `/api/watched-playlists/check-all` | Check enabled playlists whose refresh is due and return their results once finished (admin) |
| `POST` | `/api/watched-playlists/tag-all-playlists-comment` | Backfill watched-playlist Comment tags across existing files |

## Playlists (M3U files)

Paths are relative to the music folder, for example `Playlists/Road Trip.m3u`. Not available to peons.

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/m3u` | List playlist files with entry count, missing count, `watched` flag and `mtime_ns` |
| `POST` | `/api/m3u` | Create an empty playlist (`{name}`), or copy one (`{name, copy_from, mtime_ns?, entries?}`) |
| `GET` | `/api/m3u/file?path=...` | One playlist's entries: `index`, resolved `path`, `rel_path` (the same file as the player names it, relative to the music folder; null unless `state` is `ok`), `state` (`ok`, `missing`, `external`), and tags from the library index. `mtime_ns` is the file's revision, and `sync: true` says this server has `rel_path`, `keep_version`, and the versions kept on a save, which is what an app syncing an offline copy checks for |
| `PUT` | `/api/m3u/file` | Save (`{path, mtime_ns, entries, keep_version}`), where each entry is `{index}` to keep an existing line or `{file}` to add a library file, absolute or relative to the music folder. 409 if the file changed since `mtime_ns`, 403 for a watched playlist's M3U. A save that drops or reorders tracks keeps what the file held as an [earlier version](player.md) first; `keep_version: true` keeps it whatever the change, for an app settling a conflict between its offline copy and the server's |
| `DELETE` | `/api/m3u/file?path=...` | Move the M3U to the bin; the audio stays put |
| `POST` | `/api/library/mount/accept` | Admin only. The library moved on purpose: forget what used to be behind the music folder and remember what is there now, which lets paused downloads carry on. Returns `library` as `/api/sources/health` does |
| `GET` | `/api/library/incomplete-albums` | Albums at least half in the library with tracks missing: `albums` (`folder`, `album`, `artist`, `release`, `have`, `total`, `filling`, `missing`). `edition_extras` uses the same shape for optional tracks from a larger edition, with `complete_tracks` the size of the edition you have all of and `extra_tracks` how many more you have beyond it (both 0 under `albums`). Returns `checked`, `unchecked`, `unidentified` and `complete_other_edition` counts, and `running`, `done`, `to_do` and `error` for a check. Not for peons |
| `POST` | `/api/library/incomplete-albums/check` | Fetch the MusicBrainz tracklists not seen yet, in the background. Downloads no music. `started` is false if a check is already running |
| `POST` | `/api/library/incomplete-albums/fill` | Queue one album's missing tracks into its own folder. Body `{folder, album}` as listed, plus `include_extras: true` to opt into the larger edition. Returns `queued`; 404 when nothing is missing, 409 when an edition check is needed, a fill is already active, or the folder has gone |
| `GET` | `/api/library/search?q=...` | Library files whose artist, title, album or path contain every word (`limit` up to 100); `index_ready` is false until the library index has finished its first scan |
| `POST` | `/api/library/bin` | Move tracks of one album (or one artist's loose tracks) to the bin; nothing is ever deleted. Body `{paths, watched}`: `paths` are relative to the music folder (1 to 200), `watched` is `null`, `"ignore"` (never fetch them again) or `"refetch"` (let the next refresh fetch them again). Returns `binned`, `swept` (cover art, `.cue` and album `.m3u` that followed once the folder had no music left) and `failed` (`{path, reason}`). 400 for a bad list, duplicate or bad `watched`, 403 for peons, 404 for a path the library index or disk does not hold, 409 `mixed` when the paths span more than one album, 409 `watched` (with `owners`) when a watched playlist or artist keeps them up and `watched` is `null`. Nothing moves unless every check passes |

## Watched Artists

Which releases a follow picks up is explained in [Watched Artists](watched-artists.md#what-following-includes).

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/watched-artists` | List all watched artists with track counts |
| `POST` | `/api/watched-artists` | Add an artist to watch (`{mbid, name, from_date, refresh_interval_hours, convert_audio, watch_singles, auto_add_albums}`); `watch_singles` defaults to `true` |
| `PUT` | `/api/watched-artists/{id}` | Update artist settings (`enabled`, `refresh_interval_hours`, `convert_audio`, `from_date`, `watch_singles`, `auto_add_albums`) |
| `GET` | `/api/watched-artists/{id}/albums` | List known albums for a followed artist with historical status plus current `display_status`, import state, actual audio count, and expected track count |
| `DELETE` | `/api/watched-artists/{id}` | Stop watching an artist (downloaded tracks kept) |
| `POST` | `/api/watched-artists/{id}/refresh` | Manually trigger a singles check for one artist |
| `GET` | `/api/watched-artists/{id}/tracks` | List all tracked singles with per-track status |
| `GET` | `/api/watched-artists/{id}/missing` | List singles with no successful download |
| `POST` | `/api/watched-artists/{id}/retry-track` | Retry a specific missing single (`{artist, title}`) |
| `POST` | `/api/watched-artists/{id}/retry-all-missing` | Queue all missing singles as a bulk import, ignored ones excepted |
| `POST` | `/api/watched-artists/{id}/tracks/{track_hash}/ignore` | Stop fetching this single: its running job is cancelled and refreshes skip it. `GET .../missing` still lists it, with `ignored_at` and `track_hash` |
| `POST` | `/api/watched-artists/{id}/tracks/{track_hash}/unignore` | Let refreshes fetch this single again |
| `POST` | `/api/watched-artists/check-all` | Check enabled artists whose refresh is due and return their results once finished (admin) |

## Track Upgrades

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/upgrades/candidates` | List library files below the configured quality tier; `ready` counts the rows Upgrade All would take on, and each row's `upgrade_state` and `upgrade_reason` say how its last attempt went |
| `POST` | `/api/upgrades/candidates/{id}/search` | Find a replacement for one file. For an `album_candidate`, fetch and analyse the copy before offering it as `album_verified` |
| `POST` | `/api/upgrades/candidates/{id}/dismiss` | Dismiss one upgrade candidate |
| `POST` | `/api/upgrades/candidates/{id}/upgrade` | Download, verify and swap one proposed replacement synchronously; original goes to quarantine |
| `POST` | `/api/upgrades/upgrade-all` | Start a background run of every proposal not already rejected; `{"status": "running"}` if one is going |
| `GET` | `/api/upgrades/upgrade-all/status` | Progress of the current user's Upgrade All run: counts, `current` (the track in hand and its source), and `results` (one per finished track, with its reason) |
| `GET` | `/api/upgrades/quarantine` | List replaced originals; admins also see untracked quarantine files |
| `POST` | `/api/upgrades/quarantine/{entry_id}/restore` | Restore an original and quarantine its replacement |
| `DELETE` | `/api/upgrades/quarantine/{entry_id}` | Permanently delete one quarantined original; no undo |
| `DELETE` | `/api/upgrades/quarantine/orphaned` | Permanently delete an untracked quarantine file (`?filename=...`, admin only) |

## Audio Provenance Audit

These endpoints are unavailable to peon accounts. All filters are optional:
`classification`, `container`, `codec`, `source`, `effective_quality`,
`lossless_only=stored|recorded`, and `lossless_check`, the
[lossless check](audio-quality-and-metadata.md#lossless-check)'s verdict:
`genuine`, `probably_genuine`, `suspicious`, `transcode`, `padded`,
`unreadable`, or `unchecked` for FLACs it has not reached. Each file row, and the
CSV, carries `lossless_check`, `lossless_check_label`, and
`lossless_check_detail` (empty until checked). A `transcode` row can have a
codec-specific label such as "Probable MP3 transcode".

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/audio-audit` | Get the current complete report, summary/filter options, what the last scan did about empty files (`current.empty_note`), and any running scan's progress. `lossless_check` says whether the check is on and installed, whether it is running, how many FLACs it has checked of how many, and its verdict counts; `summary.lossless_checks` counts the report's FLACs by verdict |
| `POST` | `/api/audio-audit/scans` | Start a library health scan for your library in the background: index refresh, upgrade candidates, empty files, and a fresh report. Returns `started` or `already_running` |
| `GET` | `/api/audio-audit/files` | List evidence rows (`?page=1&per_page=25` plus optional filters) |
| `GET` | `/api/audio-audit/export` | Download the filtered report (`?format=csv|json`) |

## Album Downloads

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/albums/search-artist` | Search MusicBrainz for an artist by name (`?q=Artist+Name`); returns `{artists}`, up to 5 candidates. Watched Artists uses it too |
| `GET` | `/api/albums/artist/{mbid}/albums` | Fetch studio albums for a MusicBrainz artist MBID |
| `GET` | `/api/albums/release/{release_mbid}/tracks` | Fetch tracklist for a MusicBrainz release |
| `GET` | `/api/albums/source/{source_id}/{album_id}/tracks` | The tracklist of an album a source lists itself (JioSaavn: a search result's `album_id`), for music MusicBrainz lacks. Returns `{title, artist, year, thumbnail, tracks}`; 404 if the source does not know it |
| `GET` | `/api/albums/source/{source_id}/{album_id}/missing` | As `/missing` below, for a source's own album (`?artist=&album_title=`); `release_mbid` is null |
| `GET` | `/api/albums/release-group/{release_group_mbid}/tracks` | Resolve a representative pressing and return its `release_mbid` plus tracklist |
| `POST` | `/api/albums/release/{release_mbid}/match-track` | Match a candidate song to a specific album track |
| `GET` | `/api/albums/release/{release_mbid}/missing` | Check which tracks are already on disk; returns the actual `album_dir`, stored `release_mbid`, and tracks with disc/track context |
| `POST` | `/api/albums/repair-track` | Prepare replacement (`{artist, album_title, release_mbid, track_index, album_dir?, track_title?, disc_number?, track_number?, trash_existing?}`). `track_index` is zero-based in the flattened release tracklist. Moving a present copy to the bin requires `trash_existing: true`. Returns validated `selection`, `context` and `trashed`; pass `selection` as `album_repair` to `/api/download` |
| `GET` | `/api/albums/dirs` | List artist folders under the Albums directory |
| `GET` | `/api/albums/dirs/{artist}` | List album folders within an artist directory |
| `GET` | `/api/albums/dirs/{artist}/{album}/info` | Read `.albuminfo` sidecar and return MB tracklist |
| `GET` | `/api/albums/search-release` | Search MusicBrainz for an album by name (`?q=Album+Name`, optional `&artist=`). No artist required, so soundtracks and various-artists releases work. `release_mbid` comes back null; resolve the chosen one below |
| `POST` | `/api/albums/resolve` | Work out which album is meant, from `{"url": ...}` (MusicBrainz, Spotify, Apple Music, YouTube Music, Amazon Music, Beatport, Tidal, Monochrome or Qobuz) or `{"release_group_mbid": ...}` (one picked from a search). Returns `{recognised, service, artist, album, match, confidence, confident, candidates}`; `match.release_mbid` is what `/api/albums/download` wants. MusicBrainz answers are always confident; anything else is fuzzy-matched, and `confident: false` means ask which candidate they meant. `recognised: false` means not an album link. Replaces `resolve-url`, `resolve-release-group` and `resolve-album-url` |
| `POST` | `/api/albums/download` | Queue a full album for download with MusicBrainz routing, or (`"source_id"` and `"source_album_id"` in place of `release_mbid`) from a source's own album. `"atmos": true` also queues its Dolby Atmos release from Usenet or torrents into `Album (Dolby Atmos)/`, answering with `atmos_import_id` and `atmos_dir`, or `atmos_warning` when there is nothing to do. `"track_indexes": [0, 4]` (places in the tracklist, from 0) queues only those tracks among the missing ones; left out, every missing track |

## Retag an Album Folder

Applying a MusicBrainz release to an album folder already in the library, or to one file of it; see [Apply a release to an album folder](audio-quality-and-metadata.md#apply-a-release-to-an-album-folder). `folder` and `file` are relative to the caller's music folder, for example `Albums/Radiohead/OK Computer` or `Singles/Sade/Sade - Smooth Operator.flac`, and only the audio files directly in a folder count. Not available to peon accounts.

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/retag/folder` | What a folder says about itself (`?folder=`): `{folder, track_count, album, artist, album_ids, albuminfo_release_mbid, suggested_release_mbid, suggested_release, files, mixed}`. `files` lists each audio file's `{name, title, artist, album}`. `mixed` is true in the configured Singles subfolder or when the files carry different album names or release IDs, so the UI offers retagging one file at a time |
| `GET` | `/api/retag/file` | What one file says about itself (`?file=`): `{file, name, title, artist, album, recording_mbid, isrc, album_id, suggested_release_mbid, suggested_release, writable}` |
| `GET` | `/api/retag/recordings` | The albums a recording is on: `?file=` (found by the file's recording ID, then its ISRC, then its artist and title), `?recording=` (a MusicBrainz recording link or bare recording ID, `400` for anything else), or `?artist=&title=`. Returns `{recording_mbid, title, groups}`, one group per release group (`release_group_mbid, title, artist, primary_type, secondary_types, first_release_date, releases`), studio albums first and compilations last. `503` when MusicBrainz cannot find or describe it |
| `GET` | `/api/retag/pressings` | The pressings of a release group, oldest first: `?release_group=<mbid>`, or `?url=` with a MusicBrainz release or release-group link (a release link comes back as `selected_release_mbid`). Returns `{release_group_mbid, selected_release_mbid, pressings}`, each with date, country, formats, track count, `audio_track_count` (without DVDs, Blu-rays, and other video or surround discs), labels, and catalogue numbers |
| `GET` | `/api/retag/cover` | The front cover a retag would embed for `?release_mbid=`: Cover Art Archive, then iTunes, then Apple Music by album artist and album. The image itself, with its source in the `X-Cover-Source` header; `404` when none is found |
| `GET` | `/api/retag/defaults` | This account's retag defaults: `{policy, cover, names, locked, saved, error}`, `policy` with every field filled in. `locked` when `RETAG_DEFAULT_POLICY` sets them; `error` says why saved or env defaults could not be read (the built-in ones then apply) |
| `PUT` | `/api/retag/defaults` | Save `{policy?, cover?, names?}` as this account's defaults (single-user mode: the shared ones). Returns what `GET` does. `400` for an unknown field or policy, `409` when `RETAG_DEFAULT_POLICY` is set |
| `DELETE` | `/api/retag/defaults` | Back to the built-in defaults (for a signed-in account, the shared ones). `409` when `RETAG_DEFAULT_POLICY` is set |
| `POST` | `/api/retag/preview` | What applying a release would do, writing nothing: `{folder, file or files, release_mbid, policy?, cover?, names?, recording_mbid?}`, with exactly one of `folder`, `file` and `files` (`422` otherwise). `policy` maps a field to `keep`, `overwrite` or `clear`; fields left out take the saved defaults, which are built in as `keep` for the recording and artist IDs, ISRC, album artist, and artist, and `overwrite` for the rest, the album, release group, and release track IDs included. `cover` is `keep`, `replace` or `remove`, and `names` (`credited`, `musicbrainz` or `alias`) is how written artist names are spelt: as the release credits them, the artist's MusicBrainz name, or their English or Latin-script alias; both default to the saved defaults too. `recording_mbid`, for a `file` only, is the recording the file is, used in place of the one it carries. A title matches either the release track's printed title or its recording's. A `file` no track of the release goes by comes back `skipped` with `track_choice.unmatched` true, `basis` `none`, `options` listing every track, and `file_title`; nothing is planned until `track_mbid` or `disc` and `position` say which (`400` for one the release does not have). When the release has a `file` more than once (the same recording, or the same title with no recording ID to tell them apart), choose with `track_mbid` (a release track ID) or `disc` and `position`. Until you do, the preview plans the likeliest and returns `track_choice: {options, track_mbid, basis, length, same_recording}`, each option `{track_mbid, disc, position, title, length}` in seconds; `basis` is `position` (the file's own disc and track number), `length` (clearly nearest in length), empty (a toss-up), or `chosen`. `track_choice` is `null` when there was nothing to choose. `files` (up to 300) are each held to the same rule, but one that is not on the release, or is on it twice, comes back `skipped` with a `reason` and the rest go ahead. Returns `{folder, file or files, release, policy, fields, files, warnings, replaces_ids, changes, single, track_choice, selected, mixed, cover, names}`; each file lists `{old, new, action}` per field, `action` being `same`, `keep`, `write`, `clear` or `none`, plus `cover: {action, had}` when `cover` is not `keep`. In a `mixed` folder a file not on the release comes back `skipped` and is left alone. `cover` is `{choice, found, source, folder_files, replaces_folder_files}` |
| `POST` | `/api/retag/apply` | Write it: the preview's body plus `confirm_replace_ids`. The plan is worked out again on the server. `400` for a `file` the release has more than once, or by no name at all, unless `track_mbid` or `disc` and `position` say which; the preview's guess is never written. `409` when files already carry IDs this would replace or remove and `confirm_replace_ids` is not true, when an album download is still filling the folder (for a `file`, only a download of that file; for `files`, only when every one of them is downloading, the others being skipped), or when another retag is being written. The folder's `.albuminfo`, and with `cover: replace` its `cover.*` and `folder.*` images, are only updated when applying to a whole, non-mixed album folder. Returns `{folder, file or files, success, written, unchanged, failed, skipped, cover_files_replaced, albuminfo_updated, release}`, `skipped` listing `{name, reason}` |

## Player

What the [player](player.md) asks for. Paths are relative to the caller's music folder, for example `Albums/Kraftwerk/Computerwelt (1981)/03 - Nummern.opus`, and only files in the library index count. Tracks come back as `{path, artist, title, album, duration, codec, bitrate_kbps, rev}`, where `rev` is a short, opaque fingerprint of the file's size and modification time (empty while the index is due to read the file again), so a client can tell when a file has changed. They also carry what the scan reads from the tags and the audio, each `null` (or empty) when the file does not say: `track_no`, `disc_no`, `album_artist`, `year` and `original_year` (a 2011 remaster of a 1995 album says 2011 and 1995), `sample_rate_hz`, `bits_per_sample`, and `channels`; `lossless`, the [lossless check](audio-quality-and-metadata.md#lossless-check)'s verdict on a FLAC while the file is the one it checked (`genuine`, `probably_genuine`, `suspicious`, `transcode`, `padded`, or `unreadable`), with `lossless_from` naming the lossy codec a `transcode` came from (`mp3`, `aac`, `opus`, `vorbis/aac`) when the check could tell; `loudness` (dB, from [sound analysis](library-index.md#sound-analysis); `null` when the track has not been analysed or analysis is off) and `album_loudness`, the power average of the analysed tracks of the same album in the same folder, for a player that evens out volume; and `better`, another track: the best other copy of the same song in the library when one outranks this one, else `null`. The same song means the same artist and title (version brackets included), lengths within 2 seconds, and no clashing MusicBrainz recording IDs. Best means lossless the check calls genuine, hi-res first, then unchecked lossless, then suspicious, then lossy by bitrate, and last a probable transcode. Listings, playlists, history, search, lyrics, mixes, `/api/player/track`, and `job-track` name better copies; `saved-check` does not. A folder that is one album in disc and track order and any other in path order. `index_ready` is false while the library index cannot answer, and then `index_state` says why: `building` (a scan is running; `index_files` is the rows so far), `waiting` (never scanned; the request starts a first scan, at most once every ten minutes per folder), `failed` (the last scan did not finish; the log has the reason), or `unavailable` (the index could not be opened or read just then).

Both `/player` (Winamp) and `/player2` (Native) use these endpoints. The authenticated
`GET /api/config` response includes the caller's `player_type` and `player_enabled`; `GET /api/settings`
and `PUT /api/settings` expose and save that per-user choice (`winamp` or `native`,
default `native`). An invalid value is rejected with 422. `player_enabled` (boolean, default `true`) is saved the same way; `false` only hides the header button, and the player routes stay open. `PLAYER_ENABLED` locks it. `PLAYER_TYPE` takes
precedence and locks the field. An unauthenticated config response on a protected
installation does not expose this preference.

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/player/browse?folder=...` | One folder: its subfolders (`name`, `path`, `tracks` beneath it) and the tracks directly in it. Leave `folder` out for the top. With `all=1`, every track in it and below instead, up to 500, with `truncated` saying whether it stopped short |
| `GET` | `/api/player/artists` | Every artist the tags name: `key`, `name`, `tracks`, `albums`, sorted by name |
| `GET` | `/api/player/artist?key=...` | One artist's tracks (the `key` from the list above): albums by name, each in disc and track order, then tracks with no album. Up to 500, with `truncated` |
| `GET` | `/api/player/albums` | Every album in the library, sorted by name. An album is the files in one folder that name the same album, so two "Greatest Hits" by different artists stay apart and a compilation stays together; a disc folder such as `CD 2` or `Disc 02` counts as the folder above it. Files in one folder carrying two or more different MusicBrainz release IDs are that many albums (files with none join the biggest). Each has `name`, `artist` (the album artist most of its files name; else `Various Artists` when most are flagged as a compilation; else the track artist most of them name, or `Various Artists` when none has a majority), `artist_key` for `/api/player/artist` (`null` for Various Artists), `folder`, `release` (the release ID that sets it apart, or empty), `year` (the original release year where tagged, else the release year, by majority; `null` when untagged), `tracks`, `duration` in seconds, and `cover`, the path of its first track, for `/api/player/art`. Tracks with no album tag are on no album. Not used by the web players, which browse by folder and artist |
| `GET` | `/api/player/album?folder=...&album=...&release=...` | One album's tracks in disc and track order, by the `folder`, `name`, and `release` the list above gave (the name matches whatever its case; `release` matters only when a folder holds two releases of one album, and without it the bigger plays). Up to 500, with `truncated`. 404 when the index holds no such album, 400 for a bad folder or no album |
| `GET` | `/api/player/job-track?job_id=...` | What a download became, for the player's queue: `state` is `waiting` until the file is in the library index, then `ready` with `track`, or `failed`. 404 for a job that is not the caller's |
| `GET` | `/api/player/search?q=...` | Tracks whose artist, title, album or path contain every word. Standalone dashes can separate artist and title (`limit` up to 200) |
| `GET` | `/api/player/lyrics?q=...` | Tracks in the caller's library whose `.lrc` file or embedded lyrics contain the line, each a player track plus `lyric_line` (`limit` up to 50). Fewer than three words is an empty `tracks` list rather than an error; `index_ready` is false while the lyric index cannot answer. Library only, no YouTube |
| `GET` | `/api/player/track?path=...` | One indexed track by its path relative to the library, as `{"track": {...}}`. 404 when the index does not hold it for the caller |
| `GET` | `/api/player/track/lyrics?path=...` | One track's lyrics, with the same library access checks as the stream. Returns `{"lyrics": null}` when no lyrics are available. Otherwise `lyrics` contains `source` (`sidecar`, `embedded`, or `lrclib` when they were just fetched and saved because the track had none), `text`, and `lines` (timed entries such as `{"time": 12.5, "text": "..."}`). Times are in seconds, and plain lyrics have an empty `lines` array. 404 when the track is unavailable to the caller |
| `GET` | `/api/player/playlists` | The M3U files the player can load: `path`, `name`, `folder`, `entries`, `missing`, `watched` (a watched playlist's M3U is rewritten on every refresh, so it cannot be added to), `editable` (false for one filed outside the playlist folders while the `edit_any_playlist` setting is off: it can be played but not added to, edited, or binned), and `versions`, how many earlier versions of it are kept. Playlists outside the playlist folders are the ones the library index found on its last pass |
| `GET` | `/api/player/playlist-versions` | Earlier versions of a watched playlist's M3U (`path` as `/api/player/playlists` gives it), newest first: `id`, `name`, `taken_at`, and `entries` |
| `GET` | `/api/player/playlist-versions/{id}` | One earlier version as playable tracks, in order: `name`, `taken_at`, `tracks`, and `skipped`, the files that have since left the library. 404 if it is not the caller's |
| `GET` | `/api/player/playlist?path=...` | One M3U as tracks, in order. Entries not in the library index are left out and counted in `skipped` |
| `POST` | `/api/player/similar-mixes` | Start a Native mix with `{seed_path, request_id}`. A new mix has the seed and up to 19 matches. Use an indexed library path and a fresh request ID per press. Retrying the same press returns the existing mix. `save_playlist: false` (default `true`) plays the mix in the queue without saving a dated M3U; it still fetches new music. Peon mixes play owned tracks in the queue only |
| `GET` | `/api/player/similar-mixes/{id}` | Get a mix in the caller’s library. Both mix endpoints return `id`, playable `tracks` in queue order, `playlist_path` or `null`, `status` (`pending` or `settled`), and an optional `playlist_error`. Tracks can include `reasons` and `confidence` |
| `POST` | `/api/player/track-repairs` | Find copies of an indexed track using `{path, query}`. Returns an account-scoped repair ID and candidate indexes |
| `POST` | `/api/player/track-repairs/{id}/stage` | Prepare one candidate in the background using `{index}`. The library file stays in place |
| `GET` | `/api/player/track-repairs/{id}` | Read the staging status, comparison duration, and affected M3Us |
| `GET` | `/api/player/track-repairs/{id}/clip/{side}?at=...` | Read up to 20 seconds of WAV audio from `original` or `candidate`, starting at the same elapsed time in seconds |
| `POST` | `/api/player/track-repairs/{id}/apply` | Apply the staged replacement and keep the original in quarantine. Returns the new library-relative path |
| `DELETE` | `/api/player/track-repairs/{id}` | Discard the staged comparison. These repair routes are unavailable to peons |
| `POST` | `/api/player/queue-playlist` | Save a queue as a new M3U in the playlists folder: `{name, paths}`. Considers the first 2,000 paths. Paths beyond that limit or missing from the index are counted in `skipped`. 409 if the name is taken. Not available to peons |
| `POST` | `/api/player/playlist-add` | Add one track to the end of an existing M3U: `{path, track}`, where `path` is the playlist as `/api/player/playlists` gives it and `track` is a library path the index holds (404 otherwise). Returns `path`, `name`, `mtime_ns`, `entries`, and `added`, which is `false` when the track was already in it and nothing was written. 403 for a watched playlist. Not available to peons |
| `GET` | `/api/player/resume` | Where this account left off: `{resume: null}`, or `{resume: {device_id, device, track, position_ms, queue, index, updated_at}}` with `track` and `queue` as player tracks. Tracks the library no longer holds drop out of the queue and `index` follows; if the playing track itself has gone, `resume` is null. Players offer to carry on from it; nothing plays by itself |
| `PUT` | `/api/player/resume` | Save where this player is: `{device_id, device, path, position_ms, queue, index}`. `device_id` is a random id the player keeps, to tell its own place from another's; `device` is a name for people. `queue` (up to 500 library paths) can be left out on position updates to keep the queue last sent. One place per account, the latest write wins. Paths that climb out of the music folder are refused |
| `POST` | `/api/player/cast-link` | A link a speaker or TV can play one track from without a login, for casting (DLNA/UPnP): `{path, quality, transcode}` as for `/api/player/stream`, giving `{url, mime, expires_in}`, where `mime` is the type the speaker will receive (a converted or reduced copy's, if asked for), and `url` (`api/player/cast/{token}/{name}`) is relative to the server's address. One indexed track, read only, six hours at most; see [security](security.md#casting) |
| `GET`, `HEAD` | `/api/player/cast/{token}/{name}` | The track behind a cast link, with range requests and DLNA headers. Needs no login: the token is the credential. 404 once it has expired or been revoked |
| `DELETE` | `/api/player/cast-link?token=...` | Revoke one of your cast links, or every one with no `token`: `{revoked}` |
| `POST` | `/api/player/played` | Report a listen: `{path, listened_seconds}`. Recorded once the time is half the track or 240 seconds, for tracks over 30 seconds; returns `{recorded}`. A repeat within 30 seconds is ignored. A recorded listen is also queued for ListenBrainz and Last.fm, if the caller has connected them. Optional `played_at` (seconds since the epoch) backdates a listen heard offline and sent later: the history, the repeat check, and the scrobble use that moment. A value more than 30 days old or more than a minute ahead is ignored and the listen counts as now |
| `POST` | `/api/player/saved-check` | Which of the native player's saved copies still match the library: `{paths}`, up to 5,000. Returns `tracks`, the current track for each path still in the library index, each with its `rev`. A path missing from `tracks` has left the library; a malformed one counts as missing. With no finished scan, or an index that cannot answer, the reply is `index_ready: false` with `index_state`, and nothing should be read as gone |
| `GET` | `/api/player/history` | The caller's plays, newest first (`limit` up to 200): `path`, `artist`, `title`, `album`, `duration`, `played_at`, and `track`, the playable track or `null` if the file has gone. With `since` and `until` (ISO 8601; no offset means UTC; a week at most), the plays between them instead, oldest first, up to 1,000 |
| `GET` | `/api/player/most-played` | Tracks by play count, grouped by artist and title: adds `plays` and `last_played`. `days` limits it to recent plays; 0, the default, is all time |
| `GET` | `/api/player/top-artists` | Artists by play count: `artist`, `plays`, `tracks`, `last_played`. Takes `days` and `limit` |
| `GET` | `/api/player/skins` | The caller's Winamp skins and default: `{skins: [{name, size}], default}`, where `default` is `musicgrabber`, `base`, or one of the names |
| `POST` | `/api/player/skins?name=` | Add a skin: the `.wsz` as the raw request body, its file name in `name`. Must be a zip with a `main.bmp`, 16 MB at most; a skin of the same name is replaced. Not for peons. Returns `{name}` and the listing |
| `PUT` | `/api/player/skins/default?skin=` | Choose the skin Winamp opens with: `musicgrabber`, `base`, or one of the caller's. Returns the listing |
| `DELETE` | `/api/player/skins?name=` | Delete one of the caller's skins (a deleted default falls back to `musicgrabber`). Returns the listing |
| `GET` | `/api/player/skin?name=` | One of the caller's skin files, for Webamp. Like the stream, it accepts the playback cookie |
| `DELETE` | `/api/player/history` | Forget the caller's play history. Returns `{deleted}` |
| `GET` | `/api/player/stream?path=...` | The audio, with range requests. Accepts the playback cookie from `POST /api/auth/stream-token`. 404 for anything the index does not hold, 400 for a path with `..` in it. With `transcode=1`, a converted copy for a browser that cannot play the original: FLAC from a lossless file, MP3 from a lossy one. With `quality=high`, `medium`, or `low`, a smaller copy for a slow connection: Opus at 256, 160, or 96 kbps (`target=mp3` for MP3 at the same bitrate), unless the file is already lossy and no bigger, in which case `transcode` or the original applies; 400 for any other value |
| `GET` | `/api/player/art?path=...` | Cover art: the file's embedded picture, else a `cover`, `folder`, `front` or `album` image beside it. Accepts the playback cookie |

## Scrobbling

Each account's own; none of these is available to peons. The ListenBrainz token,
server, and username are ordinary settings (`listenbrainz_token`, `listenbrainz_url`,
`listenbrainz_user`), as are the admin-only `lastfm_api_key` and `lastfm_api_secret`.

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/scrobbling/status` | Per service: `listenbrainz` with `connected`, `user`, `server`, `pending` (listens waiting to send), and `error` (why they are waiting); `lastfm` with `available` (the server has an API key and secret), `connected`, `user`, `pending`, and `error` |
| `POST` | `/api/scrobbling/lastfm/connect` | Start connecting Last.fm: returns `{url, token}`. Open `url` for the listener to approve, then finish with the token. 409 until an admin has set the API key and secret, or when the connection is set by environment variable; 502 if Last.fm will not hand out a token |
| `POST` | `/api/scrobbling/lastfm/finish` | `{token}`: swap the approved token for a session, saved to the caller's account. Returns the `lastfm` part of the status. 400 if Last.fm has not had it approved, or it expired |
| `POST` | `/api/scrobbling/lastfm/disconnect` | Forget the caller's Last.fm session and drop the listens still waiting to go there. Returns the `lastfm` part of the status |

## Trash Bin

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/trash` | List files in the caller's trash bin (with sizes and modification times) |
| `GET` | `/api/trash/stream` | Stream a trashed audio file for in-browser playback (`?path=relative/path.flac`) |
| `POST` | `/api/trash/restore` | Restore a file from trash to its original library location (`?path=relative/path.flac`); `409` if something already sits there |
| `DELETE` | `/api/trash` | Permanently empty the caller's trash bin; available to every account |
| `DELETE` | `/api/trash/file` | Permanently delete a single file from trash (`?path=relative/path.flac`) |

### Telegram connection

These endpoints require administrator access. The connection is shared by the server.

| Method | Endpoint | Behaviour |
|---|---|---|
| GET | `/api/telegram/connection` | Returns `status`: `disconnected`, `qr_required`, `code_required`, `password_required`, or `connected` (a saved session is present) |
| POST | `/api/telegram/connection/qr` | Starts QR sign-in using `api_id` and `api_hash` |
| GET | `/api/telegram/connection/qr` | Returns the sign-in status and, when ready, a rotating base64 PNG in `image`. Treat the image as a sign-in secret |
| DELETE | `/api/telegram/connection/qr` | Cancels a pending QR sign-in and returns the current connection status |
| POST | `/api/telegram/connection/start` | Requests a code using `api_id`, `api_hash`, and `phone` with country code; answers `code_required` and a `message` saying how Telegram sent it |
| POST | `/api/telegram/connection/finish` | Takes `code` or, when prompted, `password`. Returns the new status |
| DELETE | `/api/telegram/connection` | Removes the saved session and asks Telegram to revoke it |
| GET | `/api/telegram/channels` | Lists broadcast channels for the connected account with marked string IDs and titles |
| GET | `/api/telegram/channels/{id}/link?last=50` | Returns a watched-playlist URL starting at the oldest of up to `last` recent songs. Accepts 1–500 |

Responses exclude API credentials, codes, passwords, and session data.
