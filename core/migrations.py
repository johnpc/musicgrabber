"""
MusicGrabber - Numbered Migrations

The run-once database changes: table rebuilds, data fixes, retired settings.
init_db() creates every table, column and index idempotently first, then calls
run_migrations(), which applies each step newer than the `db_version` stamped
in settings, in order, stamping each as it goes.

Adding one: write a function at the bottom that returns a one-line note for
the log, and add it to MIGRATIONS with the next number. The functions above
it have already run everywhere that matters, so there is no need to read them.

A plain new column does not need a migration; an `ALTER TABLE ... ADD COLUMN`
beside its table in init_db, wrapped in the usual try/except, is enough.
"""

import re
import sqlite3

# The hifi-api setting was retired in v4.3.0 (migration v20). Its old default
# was blank; v2 and v5 below still reference it by name.
MONOCHROME_HIFI_API_URL = ""


# Before v4.5.0 nothing recorded which version last ran a database, only how far
# its migrations had got. This names the newest release at each stamp, so the
# copy taken before upgrading can say "v4.4.3" rather than "migration 22". From
# v4.5.0 the version itself is stamped, so this never needs another entry.
RELEASE_AT_DB_VERSION = {12: "4.0.0", 14: "4.0.3", 15: "4.0.4", 17: "4.2.3", 19: "4.2.4", 21: "4.4.0", 22: "4.4.3"}


def run_migrations(conn: sqlite3.Connection) -> None:
    """Apply every migration newer than the stamped version. The caller commits."""
    row = conn.execute("SELECT value FROM settings WHERE key = 'db_version'").fetchone()
    db_version = int(row[0]) if row else 0
    for version, migrate in MIGRATIONS:
        if db_version < version:
            # Earlier steps also stamp a fresh database. Use the stamp from
            # before any migrations ran to decide whether this is an upgrade.
            note = ("fresh install uses the new default"
                    if version in _UPGRADE_ONLY and row is None else migrate(conn))
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('db_version', ?)",
                (str(version),),
            )
            print(f"DB migrated to version {version}: {note}")


# v1: Relax unique constraints on watched_playlists and watched_artists so
# multiple users can independently watch the same URL / artist.
# Also scope the search_logs unique index to (user_id, search_token).
# SQLite can't drop constraints, so we recreate the affected tables.
def _v1_multi_user_unique_constraints(conn):
    # watched_playlists: url UNIQUE → (user_id, url) UNIQUE
    conn.execute("""
    CREATE TABLE IF NOT EXISTS watched_playlists_new (
        id TEXT PRIMARY KEY,
        url TEXT NOT NULL,
        name TEXT,
        platform TEXT NOT NULL,
        refresh_interval_hours INTEGER DEFAULT 24,
        last_checked TIMESTAMP,
        last_track_count INTEGER DEFAULT 0,
        enabled INTEGER DEFAULT 1,
        convert_audio INTEGER DEFAULT 0,
        make_m3u INTEGER DEFAULT 0,
        use_playlists_dir INTEGER DEFAULT 0,
        sync_mode TEXT DEFAULT 'append',
        stale_navidrome_paths INTEGER DEFAULT 0,
        preferred_sources TEXT DEFAULT 'all',
        lb_username TEXT,
        custom_subdir TEXT,
        refresh_state TEXT DEFAULT 'idle',
        refresh_stage TEXT,
        refresh_started_at TIMESTAMP,
        refresh_completed_at TIMESTAMP,
        refresh_error TEXT,
        refresh_import_id TEXT,
        user_id TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, url)
    )
    """)
    # Older DBs may not have custom_subdir yet (the ALTER above adds it),
    # but we still SELECT it explicitly so the column survives the copy.
    # If somehow it's missing on the source table, fall back to NULL.
    try:
        conn.execute("""
        INSERT OR IGNORE INTO watched_playlists_new
        SELECT id, url, name, platform, refresh_interval_hours, last_checked,
               last_track_count, enabled, convert_audio,
               COALESCE(make_m3u, 0),
               COALESCE(use_playlists_dir, 0),
               COALESCE(sync_mode, 'append'),
               COALESCE(stale_navidrome_paths, 0),
               COALESCE(preferred_sources, 'all'),
               lb_username,
               custom_subdir,
               COALESCE(refresh_state, 'idle'),
               refresh_stage, refresh_started_at, refresh_completed_at,
               refresh_error, refresh_import_id,
               user_id, created_at
        FROM watched_playlists
        """)
    except sqlite3.OperationalError:
        # Source table lacks custom_subdir for some reason; copy without it.
        conn.execute("""
        INSERT OR IGNORE INTO watched_playlists_new
        SELECT id, url, name, platform, refresh_interval_hours, last_checked,
               last_track_count, enabled, convert_audio,
               COALESCE(make_m3u, 0),
               COALESCE(use_playlists_dir, 0),
               COALESCE(sync_mode, 'append'),
               COALESCE(stale_navidrome_paths, 0),
               COALESCE(preferred_sources, 'all'),
               lb_username,
               NULL,
               COALESCE(refresh_state, 'idle'),
               refresh_stage, refresh_started_at, refresh_completed_at,
               refresh_error, refresh_import_id,
               user_id, created_at
        FROM watched_playlists
        """)
    conn.execute("DROP TABLE watched_playlists")
    conn.execute("ALTER TABLE watched_playlists_new RENAME TO watched_playlists")

    # watched_artists: mbid UNIQUE → (user_id, mbid) UNIQUE
    conn.execute("""
    CREATE TABLE IF NOT EXISTS watched_artists_new (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        mbid TEXT NOT NULL,
        from_date TEXT NOT NULL,
        refresh_interval_hours INTEGER DEFAULT 24,
        last_checked TIMESTAMP,
        last_track_count INTEGER DEFAULT 0,
        enabled INTEGER DEFAULT 1,
        convert_audio INTEGER DEFAULT 0,
        refresh_state TEXT DEFAULT 'idle',
        refresh_stage TEXT,
        refresh_started_at TIMESTAMP,
        refresh_completed_at TIMESTAMP,
        refresh_error TEXT,
        refresh_import_id TEXT,
        user_id TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, mbid)
    )
    """)
    conn.execute("""
    INSERT OR IGNORE INTO watched_artists_new
    SELECT id, name, mbid, from_date, refresh_interval_hours, last_checked,
           last_track_count, enabled, convert_audio,
           COALESCE(refresh_state, 'idle'),
           refresh_stage, refresh_started_at, refresh_completed_at,
           refresh_error, refresh_import_id,
           user_id, created_at
    FROM watched_artists
    """)
    conn.execute("DROP TABLE watched_artists")
    conn.execute("ALTER TABLE watched_artists_new RENAME TO watched_artists")

    # search_logs: drop the global unique index on search_token;
    # uniqueness is now enforced per (user_id, search_token).
    conn.execute("DROP INDEX IF EXISTS idx_search_logs_search_token")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_search_logs_user_token "
        "ON search_logs(user_id, search_token) WHERE search_token IS NOT NULL"
    )

    return "multi-user unique constraints applied"


# v2: Seed the Monochrome metadata URL for version-skipping upgrades.
def _v2_seed_monochrome_metadata_url(conn):
    conn.execute("""
        INSERT INTO settings (key, value, updated_at)
        VALUES ('monochrome_hifi_api_url', ?, CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET value = ?, updated_at = CURRENT_TIMESTAMP
        WHERE value = '' OR value IS NULL
    """, (MONOCHROME_HIFI_API_URL, MONOCHROME_HIFI_API_URL))
    return "Monochrome metadata URL default seeded"


# v4: The eu-central Render node was suspended by its owner, so hifi-api lookups
# via that hostname now return 503. The apex api.monochrome.tf is CDN-routed and
# picks a healthy node automatically; switch anyone still pinned to the dead one.
def _v4_retire_eu_central_hifi_api(conn):
    conn.execute("""
        UPDATE settings
        SET value = 'https://api.monochrome.tf',
            updated_at = CURRENT_TIMESTAMP
        WHERE key = 'monochrome_hifi_api_url'
          AND value = 'https://eu-central.monochrome.tf'
    """)
    return "stale eu-central hifi-api URL retired"


# v5: The apex hifi-api endpoint also moved to a Render suspension page
# in May 2026. Monochrome's live frontend still advertises the Samidy
# instance, and it returns Tidal search metadata for the same API shape.
def _v5_retire_suspended_hifi_api(conn):
    conn.execute("""
        UPDATE settings
        SET value = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE key = 'monochrome_hifi_api_url'
          AND value IN ('https://api.monochrome.tf', 'https://eu-central.monochrome.tf')
    """, (MONOCHROME_HIFI_API_URL,))
    return "suspended Monochrome hifi-api URL retired"


# v6: Rebuild every user's hifi-api URL list from scratch. Most of the
# known public instances are now dead (api/eu-central suspended, entire
# qqdl.site cluster down). Rather than matching exact strings we just
# strip confirmed-dead entries from whatever the user had, then prepend
# the current live defaults. Custom self-hosted URLs survive if they're
# not on the dead list.
def _v6_rebuild_hifi_api_urls(conn):
    _DEAD_HIFI_URLS = {
        "https://api.monochrome.tf",
        "https://eu-central.monochrome.tf",
        "https://hifi.geeked.wtf",
        "https://maus.qqdl.site",
        "https://vogel.qqdl.site",
        "https://katze.qqdl.site",
        "https://hund.qqdl.site",
        "https://wolf.qqdl.site",
        "https://tidal.kinoplus.online",
        "https://mono.scavengerfurs.net",
    }
    _NEW_LIVE = ["https://us-west.monochrome.tf", "https://monochrome-api.samidy.com"]

    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'monochrome_hifi_api_url'"
    ).fetchone()
    current = (row[0] if row else "") or ""

    existing = []
    seen_e = set()
    for part in re.split(r"[\s,]+", current):
        url = part.strip().rstrip("/")
        if not url or not re.match(r"https?://", url, re.I) or url in seen_e:
            continue
        seen_e.add(url)
        existing.append(url)

    # Surviving custom URLs: not dead, not already in the new live defaults
    custom = [u for u in existing if u not in _DEAD_HIFI_URLS and u not in _NEW_LIVE]
    new_value = ",".join(_NEW_LIVE + custom)

    conn.execute("""
        INSERT INTO settings (key, value, updated_at)
        VALUES ('monochrome_hifi_api_url', ?, CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                       updated_at = excluded.updated_at
    """, (new_value,))
    return f"Monochrome hifi-api URLs rebuilt → {new_value}"


# v8: Track when a watched playlist keeps coming back "not found" so we can
# auto-pause vanished playlists with a note instead of retrying forever.
def _v8_playlist_gone_strikes(conn):
    for _col8, _ddl8 in (
        ("gone_strikes", "ALTER TABLE watched_playlists ADD COLUMN gone_strikes INTEGER DEFAULT 0"),
        ("auto_paused", "ALTER TABLE watched_playlists ADD COLUMN auto_paused INTEGER DEFAULT 0"),
        ("pause_reason", "ALTER TABLE watched_playlists ADD COLUMN pause_reason TEXT"),
    ):
        try:
            conn.execute(_ddl8)
        except sqlite3.OperationalError:
            pass  # Column already present (fresh DB built from the new schema)
    return "watched playlists gain gone-strike auto-pause tracking"


# v10: artists can now opt in to "automatically add new albums". The column
# only needs adding for DBs that predate it; the watched_artist_albums table
# itself is created unconditionally above (CREATE TABLE IF NOT EXISTS), same
# as its watched_artist_tracks sibling, so there's nothing to migrate there.
def _v10_artist_auto_add_albums(conn):
    try:
        conn.execute("ALTER TABLE watched_artists ADD COLUMN auto_add_albums INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # Column already present (fresh DB built from the new schema)
    return "watched artists gain auto_add_albums, watched_artist_albums table added"


# v11: following an artist splits into two independent switches, singles and
# albums. Every artist watched before now was watched for singles, so the
# column defaults to 1 and existing follows carry on exactly as they were;
# nobody wakes up to find their favourite band quietly unfollowed.
def _v11_artist_watch_singles(conn):
    try:
        conn.execute("ALTER TABLE watched_artists ADD COLUMN watch_singles INTEGER DEFAULT 1")
    except sqlite3.OperationalError:
        pass  # Column already present (fresh DB built from the new schema)
    return "watched artists gain watch_singles"


# A bulk import had no way of saying "I'm still going", so a worker whose
# thread died left a row claiming to be processing until the heat death of
# the universe. progress_at is the same heartbeat trick the jobs table
# already uses; resume_count stops a doomed import being revived forever.
def _v12_bulk_import_heartbeat(conn):
    for column, spec in (
        ("progress_at", "TIMESTAMP"),
        ("resume_count", "INTEGER DEFAULT 0"),
    ):
        try:
            conn.execute(f"ALTER TABLE bulk_imports ADD COLUMN {column} {spec}")
        except sqlite3.OperationalError:
            pass  # Column already present (fresh DB built from the new schema)
    return "bulk imports gain a progress heartbeat"


# v13: Monochrome retired the proxy API and every public resolver died.
# Remove the obsolete setting so old installations do not keep exposing
# a control that no runtime path reads.
def _v13_drop_qobuz_proxy_setting(conn):
    conn.execute("DELETE FROM settings WHERE key = 'monochrome_qobuz_proxy_url'")
    return "obsolete Qobuz proxy setting removed"


# v14: the known public hifi-api instances (the shipped default) all stopped
# working once Tidal revoked their OAuth client, same fate as the Qobuz
# proxies in v13. Clear a stored value only if it still matches one of those
# now-dead defaults untouched; a value genuinely pointed at someone's own
# self-hosted hifi-api is left exactly as they set it.
def _v14_clear_dead_hifi_api_default(conn):
    _dead_hifi_api_urls = {
        "https://us-west.monochrome.tf",
        "https://monochrome-api.samidy.com",
        "https://api.monochrome.tf",
        "https://eu-central.monochrome.tf",
        "https://us-west.monochrome.tf,https://monochrome-api.samidy.com",
    }
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'monochrome_hifi_api_url'"
    ).fetchone()
    if row and row[0] and row[0].strip() in _dead_hifi_api_urls:
        conn.execute("DELETE FROM settings WHERE key = 'monochrome_hifi_api_url'")
    return "cleared dead default hifi-api URL, if it was still set to one"


# v15: with redownload_missing_files switched off, a track whose file has
# wandered off (hello, MusicBee) stays marked downloaded instead of being
# fetched again on a loop. Count them per playlist so the card can own up
# to why the M3U is looking thinner than the track list.
def _v15_playlist_unresolved_tracks(conn):
    try:
        conn.execute("ALTER TABLE watched_playlists ADD COLUMN unresolved_tracks INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # Column already present (fresh DB built from the new schema)
    return "watched playlists can now count tracks they have stopped chasing"


# v16: a playlist can override the global missing-file policy, while
# watched artists expose the same unresolved count playlists already had.
def _v16_missing_file_overrides(conn):
    try:
        conn.execute("ALTER TABLE watched_playlists ADD COLUMN redownload_missing_files INTEGER DEFAULT NULL")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE watched_artists ADD COLUMN unresolved_tracks INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    return "playlists gain missing-file overrides and artists gain unresolved counts"


# v17: job_id is a live relationship, not permanent track identity. The
# playlist track has its own stable (playlist_id, track_hash) key, so clear
# links whenever Queue history is deleted and tidy links left by older
# releases. The trigger covers every deletion path, including future ones.
def _v17_clear_stale_playlist_job_links(conn):
    conn.execute(
        """UPDATE watched_playlist_tracks
           SET job_id = NULL
           WHERE job_id IS NOT NULL
             AND NOT EXISTS (
                 SELECT 1 FROM jobs WHERE jobs.id = watched_playlist_tracks.job_id
             )"""
    )
    conn.execute(
        """CREATE TRIGGER IF NOT EXISTS clear_watched_playlist_track_job_after_delete
           AFTER DELETE ON jobs
           BEGIN
               UPDATE watched_playlist_tracks
               SET job_id = NULL
               WHERE job_id = OLD.id;
           END"""
    )
    return "cleared stale watched-playlist job links"


# v18: Monochrome switched its Turnstile-guarded playback off and the
# browser route went with it. Drop the orphaned toggle so Settings stops
# offering a switch for a route that no longer exists.
def _v18_drop_monochrome_browser_setting(conn):
    conn.execute("DELETE FROM settings WHERE key = 'monochrome_browser_fallback_enabled'")
    conn.execute("DELETE FROM user_settings WHERE key = 'monochrome_browser_fallback_enabled'")
    return "retired Monochrome browser playback setting removed"


# v19: qbdlx's shared Qobuz token host went dark for good, and the route
# went with it. Same tidy-up as v18, for the same reason.
def _v19_drop_qbdlx_setting(conn):
    conn.execute("DELETE FROM settings WHERE key = 'monochrome_qbdlx_fallback_enabled'")
    conn.execute("DELETE FROM user_settings WHERE key = 'monochrome_qbdlx_fallback_enabled'")
    return "retired qbdlx fallback setting removed"


# v20: nobody has a public hifi-api to point at since Tidal revoked their
# OAuth client, and the tracks API does everything it did, so the setting
# goes, along with MP3Phoenix's source toggle (retired in the same release).
def _v20_drop_hifi_api_and_mp3phoenix(conn):
    for key in ("monochrome_hifi_api_url", "source_mp3phoenix_enabled"):
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        conn.execute("DELETE FROM user_settings WHERE key = ?", (key,))
    return "retired hifi-api and MP3Phoenix settings removed"


# v21: album routing always files into Albums now, singles and playlists
# alike, so the switch choosing between Singles and Albums has gone.
def _v21_drop_singles_or_albums_switch(conn):
    conn.execute("DELETE FROM settings WHERE key = 'auto_album_singles_use_albums_dir'")
    conn.execute("DELETE FROM user_settings WHERE key = 'auto_album_singles_use_albums_dir'")
    return "album routing's Singles-or-Albums switch removed"


# v22: deleting a user has cascaded to their settings since foreign keys were
# switched on in v2.5.0, but accounts deleted before then left theirs behind.
# Nothing reads them; they are just squatting.
def _v22_drop_orphaned_user_settings(conn):
    gone = conn.execute(
        "DELETE FROM user_settings WHERE user_id NOT IN (SELECT id FROM users)"
    ).rowcount
    return f"removed {gone} setting(s) left behind by deleted users"


# v23: an album import can now spend minutes downloading a whole release from
# Usenet before a single track has a Queue card. stage says what it is doing in
# the meantime, so nobody force-quits a job that is 93% of the way there.
def _v23_bulk_import_stage(conn):
    try:
        conn.execute("ALTER TABLE bulk_imports ADD COLUMN stage TEXT")
    except sqlite3.OperationalError:
        pass  # Column already present (fresh DB built from the new schema)
    return "bulk imports can say what they are doing"


# v24: album lookups were handed the album folder's name, which with the
# year-in-folder setting is "Faith (1987)": nothing on Deezer or Usenet is
# called that. An album import now carries its own title.
def _v24_bulk_import_album_title(conn):
    try:
        conn.execute("ALTER TABLE bulk_imports ADD COLUMN album_title TEXT")
    except sqlite3.OperationalError:
        pass  # Column already present (fresh DB built from the new schema)
    return "album imports know what they are called"


# A Usenet release is checked track by track against MusicBrainz's lengths
# before anything leaves the download client's folder, so an album import
# keeps each track's length. NULL where MusicBrainz does not know it, and for
# every import queued before this.
def _v25_bulk_import_track_seconds(conn):
    try:
        conn.execute("ALTER TABLE bulk_import_tracks ADD COLUMN album_track_seconds INTEGER")
    except sqlite3.OperationalError:
        pass  # Column already present
    return "album tracks know how long they are"


# A compilation's tracks are each credited to their own artist, so the album's
# artist (the DJ, or Various Artists) has to be kept separately to ask an
# indexer for the album. NULL for imports queued before this.
def _v26_bulk_import_album_artist(conn):
    try:
        conn.execute("ALTER TABLE bulk_imports ADD COLUMN album_artist TEXT")
    except sqlite3.OperationalError:
        pass  # Column already present (fresh DB built from the new schema)
    return "album imports know whose album it is"


# MusicBrainz names some albums' groups in another language: Kraftwerk's
# Computer World is "Computerwelt", while most pressings, and most uploads,
# say "Computer World". The chosen pressing's own title is kept, so the album
# can be searched for by both. NULL for imports queued before this.
def _v27_bulk_import_album_release_title(conn):
    try:
        conn.execute("ALTER TABLE bulk_imports ADD COLUMN album_release_title TEXT")
    except sqlite3.OperationalError:
        pass  # Column already present (fresh DB built from the new schema)
    return "album imports know what their pressing is called"


# An album can be fetched a second time as its Dolby Atmos release, into its
# own folder; the import says so, because it is tried on Usenet and torrents
# only and never track by track. 0 for everything queued before.
def _v28_bulk_import_atmos(conn):
    try:
        conn.execute("ALTER TABLE bulk_imports ADD COLUMN atmos INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # Column already present (fresh DB built from the new schema)
    return "album imports can be the Dolby Atmos version"


# A watched playlist can go by a name of its own choosing (GitLab #110), which
# names its M3U too. NULL means the source's own name. A migration rather than
# an ALTER in init_db, because v1 rebuilds this table on a fresh database and
# would drop the column again on its way past.
def _v29_watched_playlist_custom_name(conn):
    try:
        conn.execute("ALTER TABLE watched_playlists ADD COLUMN custom_name TEXT")
    except sqlite3.OperationalError:
        pass  # Column already present
    return "watched playlists can be renamed"


# A watched track downloaded once whose file the last refresh could not find
# anywhere (only recorded while re-downloading missing files is off). The card
# counts these and the Missing panel lists them, from the same rows, so the two
# can no longer disagree; the M3U rebuild skips hunting for them again.
#
# The trigger is the "it's back" half: any write that marks the track downloaded
# again or points it at a different file (a relink, a retried download, a heal)
# clears the flag, so no code path has to remember to. The refresh itself only
# ever sets the flag, and never touches downloaded_at or resolved_path to do it.
def _v30_watched_track_file_missing(conn):
    try:
        conn.execute("ALTER TABLE watched_playlist_tracks ADD COLUMN file_missing_at TIMESTAMP")
    except sqlite3.OperationalError:
        pass  # Column already present
    conn.execute("""
    CREATE TRIGGER IF NOT EXISTS clear_watched_track_file_missing
    AFTER UPDATE OF downloaded_at, resolved_path ON watched_playlist_tracks
    WHEN NEW.file_missing_at IS NOT NULL
     AND (NEW.downloaded_at IS NOT OLD.downloaded_at
          OR NEW.resolved_path IS NOT OLD.resolved_path)
    BEGIN
        UPDATE watched_playlist_tracks SET file_missing_at = NULL
        WHERE rowid = NEW.rowid;
    END
    """)
    # The card's warning now counts the flags, which only a refresh sets, so a
    # playlist warning about gone files would go quiet until its next one. Make
    # those due now; the scheduler gets to them seconds after start-up.
    nudged = conn.execute(
        "UPDATE watched_playlists SET last_checked = NULL WHERE enabled = 1 AND unresolved_tracks > 0"
    ).rowcount
    note = "watched tracks remember when their file has gone"
    return f"{note}; {nudged} playlist(s) refresh to find theirs" if nudged else note


def _v31_decode_watched_track_names(conn):
    # When Tidal's API sulked, its embed fallback stored "Guess I&#39;m Fallin In
    # Love" as it came. That hashes differently from the real name, so a playlist
    # that already had the track grew an undecoded twin and tried to download it
    # again. Importers decode now; this tidies up what they left behind.
    import html
    from core.utils import hash_track

    rows = conn.execute(
        """SELECT rowid, playlist_id, track_hash, artist, title, removed_at
           FROM watched_playlist_tracks
           WHERE artist LIKE '%&%;%' OR title LIKE '%&%;%'"""
    ).fetchall()
    renamed = dropped = 0
    touched: set[str] = set()
    for rowid, playlist_id, old_hash, artist, title, twin_removed_at in rows:
        new_artist = html.unescape(artist) if artist else artist
        new_title = html.unescape(title) if title else title
        if (new_artist, new_title) == (artist, title):
            continue
        new_hash = hash_track(new_artist or "", new_title or "")
        twin = new_hash != old_hash and conn.execute(
            "SELECT 1 FROM watched_playlist_tracks WHERE playlist_id = ? AND track_hash = ?",
            (playlist_id, new_hash),
        ).fetchone()
        if twin:
            conn.execute("DELETE FROM watched_playlist_tracks WHERE rowid = ?", (rowid,))
            # The refresh that made the twin also marked the real row as gone
            # upstream, which in mirror mode drops it from the M3U.
            if twin_removed_at is None:
                conn.execute(
                    "UPDATE watched_playlist_tracks SET removed_at = NULL WHERE playlist_id = ? AND track_hash = ?",
                    (playlist_id, new_hash),
                )
            dropped += 1
        else:
            conn.execute(
                "UPDATE watched_playlist_tracks SET artist = ?, title = ?, track_hash = ? WHERE rowid = ?",
                (new_artist, new_title, new_hash, rowid),
            )
            renamed += 1
        touched.add(playlist_id)
    for playlist_id, name in conn.execute(
        "SELECT id, name FROM watched_playlists WHERE name LIKE '%&%;%'"
    ).fetchall():
        conn.execute("UPDATE watched_playlists SET name = ? WHERE id = ?", (html.unescape(name), playlist_id))
    # Due at once, so the scheduler rebuilds their M3Us seconds after start-up.
    for playlist_id in touched:
        conn.execute("UPDATE watched_playlists SET last_checked = NULL WHERE id = ? AND enabled = 1", (playlist_id,))
    return (f"watched track names decoded: {renamed} renamed, {dropped} undecoded twin(s) dropped"
            if renamed or dropped else "watched track names were already clean")


def _v32_retire_freemp3cloud(conn):
    conn.execute("DELETE FROM settings WHERE key = 'source_freemp3cloud_enabled'")
    conn.execute("DELETE FROM user_settings WHERE key = 'source_freemp3cloud_enabled'")
    return "retired FreeMp3Cloud settings removed"


def _v33_keep_existing_monochrome_default(conn):
    conn.execute("""
        INSERT INTO settings (key, value) VALUES ('source_monochrome_enabled', 'true')
        ON CONFLICT(key) DO NOTHING
    """)
    return "existing Monochrome setting or previous default kept"


_UPGRADE_ONLY = {33}


# GitLab #131: a mirror playlist may sweep its departed tracks into Singles
# after each complete refresh. Off unless someone asks, per playlist.
def _v34_watched_playlist_auto_move_orphans(conn):
    try:
        conn.execute("ALTER TABLE watched_playlists ADD COLUMN auto_move_orphans INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # Column already present
    return "mirror playlists can move departed tracks to Singles"


MIGRATIONS = (
    (1, _v1_multi_user_unique_constraints),
    (2, _v2_seed_monochrome_metadata_url),
    (4, _v4_retire_eu_central_hifi_api),
    (5, _v5_retire_suspended_hifi_api),
    (6, _v6_rebuild_hifi_api_urls),
    (8, _v8_playlist_gone_strikes),
    (10, _v10_artist_auto_add_albums),
    (11, _v11_artist_watch_singles),
    (12, _v12_bulk_import_heartbeat),
    (13, _v13_drop_qobuz_proxy_setting),
    (14, _v14_clear_dead_hifi_api_default),
    (15, _v15_playlist_unresolved_tracks),
    (16, _v16_missing_file_overrides),
    (17, _v17_clear_stale_playlist_job_links),
    (18, _v18_drop_monochrome_browser_setting),
    (19, _v19_drop_qbdlx_setting),
    (20, _v20_drop_hifi_api_and_mp3phoenix),
    (21, _v21_drop_singles_or_albums_switch),
    (22, _v22_drop_orphaned_user_settings),
    (23, _v23_bulk_import_stage),
    (24, _v24_bulk_import_album_title),
    (25, _v25_bulk_import_track_seconds),
    (26, _v26_bulk_import_album_artist),
    (27, _v27_bulk_import_album_release_title),
    (28, _v28_bulk_import_atmos),
    (29, _v29_watched_playlist_custom_name),
    (30, _v30_watched_track_file_missing),
    (31, _v31_decode_watched_track_names),
    (32, _v32_retire_freemp3cloud),
    (33, _v33_keep_existing_monochrome_default),
    (34, _v34_watched_playlist_auto_move_orphans),
)
