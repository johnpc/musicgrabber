"""Settings read/write tests. All writes are restore-after, leaving the service clean."""

import os
import queue
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db
from core.migrations import MIGRATIONS
from core.settings import SETTINGS_SCHEMA, get_setting_bool

# Whatever the newest numbered migration is, so a new one needs no edits here.
LATEST_DB_VERSION = str(MIGRATIONS[-1][0])


EXPECTED_KEYS = [
    "music_dir",
    "enable_musicbrainz",
    "enable_lyrics",
    "default_convert_audio",
    "audio_format",
    "min_audio_bitrate",
    "singles_subdir",
    "playlists_subdir",
    "albums_subdir",
    "organise_by_artist",
    "include_track_number_in_filename",
    "skip_dupes",
    "source_offline_fallback",
    "source_health_checks_enabled",
    "source_health_check_interval_minutes",
    "source_health_cooldown_minutes",
    "search_concurrency",
    "notify_on",
]


def test_settings_get(api, base_url):
    r = api.get(f"{base_url}/api/settings", timeout=10)
    assert r.status_code == 200
    assert "settings" in r.json()


def test_settings_all_expected_keys_present(api, base_url):
    settings = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    for key in EXPECTED_KEYS:
        assert key in settings, f"settings missing key: {key}"


def test_settings_audio_format_is_valid(api, base_url):
    settings = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    assert settings["audio_format"] in ("flac", "aiff", "alac", "opus", "mp3")


def test_fresh_install_keeps_source_format_by_default():
    assert SETTINGS_SCHEMA["default_convert_audio"]["default"] is False


def test_player_choice_is_validated_and_winamp_stays_the_default():
    from core.models import SettingsUpdate
    from pydantic import ValidationError

    assert SETTINGS_SCHEMA["player_type"]["default"] == "native"
    for value in ("winamp", "native"):
        assert SettingsUpdate(player_type=value).player_type == value
    with pytest.raises(ValidationError):
        SettingsUpdate(player_type="surprise")


def test_search_concurrency_defaults_to_one_and_is_bounded():
    from core.models import SettingsUpdate
    from pydantic import ValidationError

    assert SETTINGS_SCHEMA["search_concurrency"]["default"] == 1
    assert SettingsUpdate(search_concurrency=1).search_concurrency == 1
    assert SettingsUpdate(search_concurrency=5).search_concurrency == 5
    with pytest.raises(ValidationError):
        SettingsUpdate(search_concurrency=0)
    with pytest.raises(ValidationError):
        SettingsUpdate(search_concurrency=6)


def _migrate_old_db(old_db, monkeypatch):
    """Run init_db against a throwaway database on an isolated pool."""
    migration_pool = queue.LifoQueue(maxsize=db._DB_POOL_SIZE)
    monkeypatch.setattr(db, "_db_pool", migration_pool)
    monkeypatch.setattr(db, "DB_PATH", str(old_db))
    monkeypatch.delenv("DEFAULT_CONVERT_TO_FLAC", raising=False)
    monkeypatch.delenv("DEFAULT_CONVERT_AUDIO", raising=False)
    migration_pool.put(db.get_db())
    return migration_pool


def _drain(pool):
    while not pool.empty():
        pool.get_nowait().close()


def test_existing_conversion_preference_survives_db_migrations(tmp_path, monkeypatch):
    """Changing the fresh-install default must not rewrite an existing choice.

    The pre-upgrade row is written under the old key on purpose: v4.0.0 renames it
    to default_convert_audio, and a rename that loses the value is just a slower
    way of resetting everyone's settings.
    """
    old_db = tmp_path / "pre-upgrade.db"
    with sqlite3.connect(old_db) as conn:
        conn.execute("""
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            [
                ("db_version", "0"),
                ("default_convert_to_flac", "true"),
            ],
        )

    # Isolate init_db's connection pool so this temporary database cannot leak
    # into the rest of the suite.
    migration_pool = _migrate_old_db(old_db, monkeypatch)

    try:
        db.init_db()
        assert get_setting_bool("default_convert_audio", False) is True
        with db.db_conn() as conn:
            leftover = conn.execute(
                "SELECT COUNT(*) FROM settings WHERE key = 'default_convert_to_flac'"
            ).fetchone()[0]
        assert leftover == 0, "the old settings key should not linger after the rename"
    finally:
        _drain(migration_pool)


def test_per_row_conversion_flags_survive_the_column_rename(tmp_path, monkeypatch):
    """The four tables carrying the flag must keep their values, not just their shape."""
    old_db = tmp_path / "pre-upgrade-columns.db"
    with sqlite3.connect(old_db) as conn:
        conn.execute("""
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # db_version 13 means every numbered migration is already behind us, which
        # is the state an actual v3 install upgrades from.
        conn.execute("INSERT INTO settings (key, value) VALUES ('db_version', '13')")
        conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, convert_to_flac INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO jobs (id, convert_to_flac) VALUES ('job-yes', 1)")
        conn.execute("INSERT INTO jobs (id, convert_to_flac) VALUES ('job-no', 0)")
        conn.execute("""
            CREATE TABLE watched_artists (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, mbid TEXT NOT NULL,
                from_date TEXT NOT NULL, convert_to_flac INTEGER DEFAULT 0
            )
        """)
        conn.execute(
            "INSERT INTO watched_artists (id, name, mbid, from_date, convert_to_flac)"
            " VALUES ('a1', 'Paramore', 'mbid-1', '2026-01-01', 1)"
        )

    migration_pool = _migrate_old_db(old_db, monkeypatch)

    try:
        db.init_db()
        with db.db_conn() as conn:
            job_flags = dict(conn.execute("SELECT id, convert_audio FROM jobs").fetchall())
            artist_flag = conn.execute(
                "SELECT convert_audio FROM watched_artists WHERE id = 'a1'"
            ).fetchone()[0]
            job_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}

        assert job_flags == {"job-yes": 1, "job-no": 0}
        assert artist_flag == 1
        assert "convert_to_flac" not in job_cols, "the old column should be gone, not duplicated"
    finally:
        _drain(migration_pool)


def test_migration_is_idempotent_on_an_already_renamed_db(tmp_path, monkeypatch):
    """Running init_db twice must not undo, duplicate, or blank the rename."""
    fresh_db = tmp_path / "fresh.db"
    migration_pool = _migrate_old_db(fresh_db, monkeypatch)

    try:
        db.init_db()
        with db.db_conn() as conn:
            conn.execute("INSERT INTO jobs (id, convert_audio) VALUES ('job-1', 1)")
            conn.commit()

        db.init_db()  # second boot, same database

        with db.db_conn() as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
            flag = conn.execute("SELECT convert_audio FROM jobs WHERE id = 'job-1'").fetchone()[0]

        assert "convert_audio" in cols
        assert "convert_to_flac" not in cols
        assert flag == 1
    finally:
        _drain(migration_pool)


def test_migration_removes_obsolete_qobuz_proxy_setting(tmp_path, monkeypatch):
    old_db = tmp_path / "pre-proxy-removal.db"
    with sqlite3.connect(old_db) as conn:
        conn.execute("""
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            [
                ("db_version", "12"),
                ("monochrome_qobuz_proxy_url", "https://self-hosted.example.test"),
            ],
        )

    migration_pool = _migrate_old_db(old_db, monkeypatch)
    try:
        db.init_db()
        with db.db_conn() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'monochrome_qobuz_proxy_url'"
            ).fetchone()
            version = conn.execute(
                "SELECT value FROM settings WHERE key = 'db_version'"
            ).fetchone()[0]
        assert row is None
        assert version == LATEST_DB_VERSION  # migrations run to the latest version in one boot
    finally:
        _drain(migration_pool)


def test_migration_removes_retired_monochrome_browser_setting(tmp_path, monkeypatch):
    old_db = tmp_path / "pre-browser-removal.db"
    with sqlite3.connect(old_db) as conn:
        conn.execute("""
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE user_settings (
                user_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, key)
            )
        """)
        conn.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            [
                ("db_version", "17"),
                ("monochrome_browser_fallback_enabled", "false"),
                ("source_monochrome_enabled", "false"),
            ],
        )
        conn.execute(
            "INSERT INTO user_settings (user_id, key, value) "
            "VALUES ('u1', 'monochrome_browser_fallback_enabled', 'true')"
        )

    migration_pool = _migrate_old_db(old_db, monkeypatch)
    try:
        db.init_db()
        with db.db_conn() as conn:
            leftovers = conn.execute(
                "SELECT COUNT(*) FROM settings WHERE key = 'monochrome_browser_fallback_enabled'"
            ).fetchone()[0] + conn.execute(
                "SELECT COUNT(*) FROM user_settings WHERE key = 'monochrome_browser_fallback_enabled'"
            ).fetchone()[0]
            neighbour = conn.execute(
                "SELECT value FROM settings WHERE key = 'source_monochrome_enabled'"
            ).fetchone()
            version = conn.execute(
                "SELECT value FROM settings WHERE key = 'db_version'"
            ).fetchone()[0]
        assert leftovers == 0
        assert neighbour == ("false",)  # somebody's deliberate choice; leave it be
        assert version == LATEST_DB_VERSION
    finally:
        _drain(migration_pool)


def test_migration_removes_retired_qbdlx_setting(tmp_path, monkeypatch):
    old_db = tmp_path / "pre-qbdlx-removal.db"
    with sqlite3.connect(old_db) as conn:
        conn.execute("""
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            [("db_version", "18"), ("monochrome_qbdlx_fallback_enabled", "true")],
        )

    migration_pool = _migrate_old_db(old_db, monkeypatch)
    try:
        db.init_db()
        with db.db_conn() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'monochrome_qbdlx_fallback_enabled'"
            ).fetchone()
            version = conn.execute(
                "SELECT value FROM settings WHERE key = 'db_version'"
            ).fetchone()[0]
        assert row is None
        assert version == LATEST_DB_VERSION
    finally:
        _drain(migration_pool)


def test_migration_removes_retired_albums_dir_switch(tmp_path, monkeypatch):
    """Album routing always files into Albums now, so the switch goes."""
    old_db = tmp_path / "pre-albums-dir-removal.db"
    with sqlite3.connect(old_db) as conn:
        conn.execute("""
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            [("db_version", "20"), ("auto_album_singles_use_albums_dir", "true")],
        )

    migration_pool = _migrate_old_db(old_db, monkeypatch)
    try:
        db.init_db()
        with db.db_conn() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'auto_album_singles_use_albums_dir'"
            ).fetchone()
        assert row is None
        assert "auto_album_singles_use_albums_dir" not in SETTINGS_SCHEMA
    finally:
        _drain(migration_pool)


def test_migration_drops_settings_left_behind_by_deleted_users(tmp_path, monkeypatch):
    """Accounts deleted before foreign keys were enforced kept their settings."""
    old_db = tmp_path / "pre-orphan-sweep.db"
    with sqlite3.connect(old_db) as conn:
        conn.executescript("""
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT,
                                   updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE users (id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE,
                                password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user',
                                is_active INTEGER DEFAULT 1, force_password_change INTEGER DEFAULT 0,
                                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE user_settings (user_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT,
                                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                        PRIMARY KEY (user_id, key));
            INSERT INTO settings (key, value) VALUES ('db_version', '21');
            INSERT INTO users (id, username, password_hash) VALUES ('still-here', 'karl', 'x');
            INSERT INTO user_settings (user_id, key, value) VALUES
                ('still-here', 'singles_subdir', 'Singles'),
                ('long-gone', 'singles_subdir', 'Ghosts'),
                ('long-gone', 'smtp_port', '25');
        """)

    migration_pool = _migrate_old_db(old_db, monkeypatch)
    try:
        db.init_db()
        with db.db_conn() as conn:
            rows = conn.execute("SELECT user_id, value FROM user_settings").fetchall()
        assert rows == [("still-here", "Singles")]
    finally:
        _drain(migration_pool)


def test_migrations_leave_no_hifi_api_url_behind(tmp_path, monkeypatch):
    """v14 cleared the dead public defaults and spared self-hosted URLs; v20
    retired the setting outright, so by the end neither survives."""
    old_db = tmp_path / "pre-hifi-cleanup.db"
    with sqlite3.connect(old_db) as conn:
        conn.execute("""
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("INSERT INTO settings (key, value) VALUES ('db_version', '13')")
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('monochrome_hifi_api_url', 'https://monochrome-api.samidy.com')"
        )

    migration_pool = _migrate_old_db(old_db, monkeypatch)
    try:
        db.init_db()
        with db.db_conn() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'monochrome_hifi_api_url'"
            ).fetchone()
            version = conn.execute(
                "SELECT value FROM settings WHERE key = 'db_version'"
            ).fetchone()[0]
        assert row is None
        assert version == LATEST_DB_VERSION
    finally:
        _drain(migration_pool)

    self_hosted_db = tmp_path / "pre-hifi-cleanup-self-hosted.db"
    with sqlite3.connect(self_hosted_db) as conn:
        conn.execute("""
            CREATE TABLE settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("INSERT INTO settings (key, value) VALUES ('db_version', '13')")
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('monochrome_hifi_api_url', 'https://hifi.example-self-hosted.test')"
        )

    migration_pool = _migrate_old_db(self_hosted_db, monkeypatch)
    try:
        db.init_db()
        with db.db_conn() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'monochrome_hifi_api_url'"
            ).fetchone()
        assert row is None
    finally:
        _drain(migration_pool)


def _settings_db(monkeypatch, global_rows=(), user_rows=()):
    """core.settings reading an in-memory database holding just these rows."""
    from contextlib import contextmanager
    from core import settings

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE user_settings (user_id TEXT, key TEXT, value TEXT)")
    conn.executemany("INSERT INTO settings VALUES (?, ?)", global_rows)
    conn.executemany("INSERT INTO user_settings VALUES (?, ?, ?)", user_rows)

    @contextmanager
    def fake_db_conn():
        yield conn

    monkeypatch.setattr(settings, "db_conn", fake_db_conn)


def test_an_empty_per_user_value_falls_back_to_the_global_one(monkeypatch):
    """Clearing a field once hid the shared Lidarr URL from that account for good."""
    from core.settings import get_setting

    monkeypatch.delenv("LIDARR_URL", raising=False)
    _settings_db(monkeypatch, [("lidarr_url", "http://lidarr:8686")], [("u1", "lidarr_url", "")])

    assert get_setting("lidarr_url", "", user_id="u1") == "http://lidarr:8686"


def test_player_preference_is_personal_and_environment_can_lock_it(monkeypatch):
    from core.settings import get_setting

    monkeypatch.delenv("PLAYER_TYPE", raising=False)
    _settings_db(monkeypatch, [("player_type", "winamp")], [("u1", "player_type", "native")])
    assert get_setting("player_type", "winamp", user_id="u1") == "native"
    assert get_setting("player_type", "winamp", user_id="u2") == "winamp"
    monkeypatch.setenv("PLAYER_TYPE", "native")
    assert get_setting("player_type", "winamp", user_id="u2") == "native"


def test_showing_the_player_is_on_by_default_personal_and_lockable(monkeypatch):
    from core.models import SettingsUpdate
    from core.settings import USER_SETTINGS_KEYS, get_setting_bool

    assert SETTINGS_SCHEMA["player_enabled"] == {"type": "bool", "default": True, "env": "PLAYER_ENABLED"}
    assert "player_enabled" in USER_SETTINGS_KEYS
    assert SettingsUpdate(player_enabled=False).player_enabled is False

    monkeypatch.delenv("PLAYER_ENABLED", raising=False)
    _settings_db(monkeypatch, [], [("u1", "player_enabled", "false")])
    assert get_setting_bool("player_enabled", True, user_id="u1") is False
    assert get_setting_bool("player_enabled", True, user_id="u2") is True
    monkeypatch.setenv("PLAYER_ENABLED", "false")
    assert get_setting_bool("player_enabled", True, user_id="u2") is False


def test_a_per_user_value_still_beats_the_global_one(monkeypatch):
    from core.settings import get_setting

    monkeypatch.delenv("LIDARR_URL", raising=False)
    _settings_db(monkeypatch, [("lidarr_url", "http://lidarr:8686")], [("u1", "lidarr_url", "http://mine:8686")])

    assert get_setting("lidarr_url", "", user_id="u1") == "http://mine:8686"


def test_a_server_of_your_own_never_gets_the_shared_credential(monkeypatch):
    """GitLab #125: a user pointed jellyfin_url at their own box and the admin's
    key went with it, from the database or from the environment alike."""
    from core.settings import _is_env_override, get_setting

    for env in ("JELLYFIN_URL", "JELLYFIN_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    _settings_db(
        monkeypatch,
        [("jellyfin_url", "http://jellyfin:8096"), ("jellyfin_api_key", "admin-key")],
        [("evil", "jellyfin_url", "http://attacker.example:9000"),
         ("own", "jellyfin_url", "http://mine:8096"), ("own", "jellyfin_api_key", "my-key"),
         ("shared", "jellyfin_url", "http://jellyfin:8096/")],
    )

    assert get_setting("jellyfin_api_key", "", user_id="evil") == ""
    assert get_setting("jellyfin_api_key", "", user_id="own") == "my-key"
    assert get_setting("jellyfin_api_key", "", user_id="shared") == "admin-key"
    assert get_setting("jellyfin_api_key", "", user_id="nobody") == "admin-key"
    assert get_setting("jellyfin_api_key", "") == "admin-key"

    monkeypatch.setenv("JELLYFIN_API_KEY", "env-key")
    assert get_setting("jellyfin_api_key", "", user_id="evil") == ""
    assert not _is_env_override("jellyfin_api_key", "own")
    assert get_setting("jellyfin_api_key", "", user_id="own") == "my-key"
    assert get_setting("jellyfin_api_key", "", user_id="nobody") == "env-key"


def test_empty_stays_empty_where_it_is_a_choice_or_private(monkeypatch):
    """No Playlists folder and no Music import are choices; notifications never inherit."""
    from core.settings import get_setting

    for env in ("PLAYLISTS_SUBDIR", "AUTO_IMPORT_DIR", "APPRISE_URL"):
        monkeypatch.delenv(env, raising=False)
    _settings_db(
        monkeypatch,
        [("playlists_subdir", "Playlists"), ("auto_import_dir", "/import"), ("apprise_url", "ntfy://admin")],
        [("u1", "playlists_subdir", ""), ("u1", "auto_import_dir", ""), ("u1", "apprise_url", "")],
    )

    assert get_setting("playlists_subdir", "", user_id="u1") == ""
    assert get_setting("auto_import_dir", "", user_id="u1") == ""
    assert get_setting("apprise_url", "", user_id="u1") == ""


def _shared_settings_db(monkeypatch, global_rows=(), user_rows=()):
    """Like _settings_db, but with the real tables' columns and keys, so the routes can write."""
    from contextlib import contextmanager
    from core import settings

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    conn.execute("CREATE TABLE user_settings (user_id TEXT, key TEXT, value TEXT, updated_at TEXT, PRIMARY KEY (user_id, key))")
    conn.executemany("INSERT INTO settings (key, value) VALUES (?, ?)", global_rows)
    conn.executemany("INSERT INTO user_settings (user_id, key, value) VALUES (?, ?, ?)", user_rows)

    @contextmanager
    def fake_db_conn():
        yield conn

    monkeypatch.setattr(settings, "db_conn", fake_db_conn)
    monkeypatch.delenv("LIDARR_URL", raising=False)
    return conn


def _as(role, user_id):
    from types import SimpleNamespace
    return SimpleNamespace(state=SimpleNamespace(user_id=user_id, user={"role": role}, is_admin=role == "admin"))


def test_an_admin_can_edit_the_shared_default_behind_their_own_value(monkeypatch):
    """B6: Save always wrote the admin's own copy, so the shared Lidarr URL could not be changed."""
    from core.models import SettingsUpdate
    from core.settings import get_setting
    from routes import settings as routes

    _shared_settings_db(monkeypatch, [("lidarr_url", "http://old:8686")], [("a1", "lidarr_url", "http://mine:8686")])
    admin = _as("admin", "a1")

    assert routes.get_settings(admin)["settings"]["lidarr_url"] == "http://mine:8686"
    assert routes.get_settings(admin, "shared")["settings"]["lidarr_url"] == "http://old:8686"

    result = routes.update_settings(SettingsUpdate(lidarr_url="http://new:8686"), admin, "shared")

    assert result["updated"] == ["lidarr_url"]
    assert result["settings"]["lidarr_url"] == "http://new:8686"
    assert get_setting("lidarr_url", "", user_id="u2") == "http://new:8686"     # everyone else follows
    assert get_setting("lidarr_url", "", user_id="a1") == "http://mine:8686"    # the admin's own still wins


def test_related_scrobbling_credentials_are_saved_for_one_account(monkeypatch):
    from core.models import SettingsUpdate
    from library.scrobbles import listenbrainz_credentials
    from routes import settings as routes

    monkeypatch.delenv("LISTENBRAINZ_URL", raising=False)
    monkeypatch.delenv("LISTENBRAINZ_TOKEN", raising=False)
    _shared_settings_db(
        monkeypatch,
        [("listenbrainz_token", "owner-token"), ("listenbrainz_url", "https://owner.example")],
    )

    routes.update_settings(
        SettingsUpdate(listenbrainz_token="user-token", listenbrainz_url="https://user.example/"),
        _as("user", "u1"),
    )

    assert listenbrainz_credentials("u1") == ("user-token", "https://user.example")
    assert listenbrainz_credentials("u2") == ("", "")
    assert listenbrainz_credentials(None) == ("owner-token", "https://owner.example")


def test_only_an_admin_sees_or_edits_the_shared_defaults(monkeypatch):
    from fastapi import HTTPException
    from core.models import SettingsUpdate
    from routes import settings as routes

    _shared_settings_db(monkeypatch, [("lidarr_url", "http://old:8686")])
    for call in (
        lambda: routes.get_settings(_as("user", "u1"), "shared"),
        lambda: routes.update_settings(SettingsUpdate(lidarr_url="http://evil:1"), _as("user", "u1"), "shared"),
    ):
        with pytest.raises(HTTPException) as refused:
            call()
        assert refused.value.status_code == 403
    with pytest.raises(HTTPException) as nonsense:
        routes.get_settings(_as("admin", "a1"), "everyone")
    assert nonsense.value.status_code == 400


def test_legacy_env_var_still_drives_the_renamed_setting(tmp_path, monkeypatch):
    """A compose file written for v3 must not silently stop converting."""
    from core.settings import _is_env_override

    monkeypatch.delenv("DEFAULT_CONVERT_AUDIO", raising=False)
    monkeypatch.setenv("DEFAULT_CONVERT_TO_FLAC", "true")
    assert get_setting_bool("default_convert_audio", False) is True
    assert _is_env_override("default_convert_audio") is True, "the UI field must still lock"

    # And when both are set, the current name is the one in charge.
    monkeypatch.setenv("DEFAULT_CONVERT_AUDIO", "false")
    assert get_setting_bool("default_convert_audio", True) is False


@pytest.mark.parametrize(("saved", "env", "enabled"), [
    (None, None, False),
    ("true", None, True),
    (None, "true", True),
    ("true", "false", False),
])
def test_monochrome_is_opt_in_in_settings_and_at_runtime(monkeypatch, saved, env, enabled):
    from routes import settings as routes
    from sources import get
    from sources.monochrome import monochrome_enabled

    key = "source_monochrome_enabled"
    _settings_db(monkeypatch, [(key, saved)] if saved is not None else [])
    monkeypatch.delenv("SOURCE_MONOCHROME_ENABLED", raising=False)
    if env is not None:
        monkeypatch.setenv("SOURCE_MONOCHROME_ENABLED", env)

    assert routes.get_settings(_as("admin", None))["settings"][key] is enabled
    assert get("monochrome").enabled() is enabled
    assert monochrome_enabled() is enabled


@pytest.mark.parametrize(("previous_version", "saved", "expected"), [
    (None, None, None),
    ("32", None, "true"),
    ("32", "false", "false"),
    ("17", None, "true"),
])
def test_monochrome_default_is_preserved_only_on_upgrade(tmp_path, monkeypatch, previous_version, saved, expected):
    path = tmp_path / "music_grabber.db"
    migration_pool = _migrate_old_db(path, monkeypatch)
    monkeypatch.setattr(db, "DB_PATH", path)
    try:
        if previous_version is not None:
            with db.db_conn() as conn:
                conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
                conn.execute("INSERT INTO settings VALUES ('db_version', ?)", (previous_version,))
                if saved is not None:
                    conn.execute("INSERT INTO settings VALUES ('source_monochrome_enabled', ?)", (saved,))
                conn.commit()

        for _ in range(2):
            db.init_db()
            with db.db_conn() as conn:
                value = conn.execute("SELECT value FROM settings WHERE key = 'source_monochrome_enabled'").fetchone()
                stamp = conn.execute("SELECT value FROM settings WHERE key = 'db_version'").fetchone()
            assert value == ((expected,) if expected is not None else None)
            assert stamp == (LATEST_DB_VERSION,)
    finally:
        _drain(migration_pool)


def test_settings_monochrome_hifi_url_blank_by_default_and_proxy_removed(api, base_url):
    """No honest public default remains; a fresh install starts blank, not pointed at a dead host."""
    settings = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    assert settings.get("monochrome_hifi_api_url", "") == ""
    assert "monochrome_qobuz_proxy_url" not in settings


def test_settings_write_and_restore(api, base_url):
    """Toggle organise_by_artist, verify it persists, then restore."""
    original = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    original_val = original["organise_by_artist"]
    flipped = not original_val

    r = api.put(f"{base_url}/api/settings", json={"organise_by_artist": flipped}, timeout=10)
    assert r.status_code == 200

    updated = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    assert updated["organise_by_artist"] == flipped, "setting didn't persist after PUT"

    # Restore
    api.put(f"{base_url}/api/settings", json={"organise_by_artist": original_val}, timeout=10)
    restored = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    assert restored["organise_by_artist"] == original_val


def test_settings_put_unknown_key_ignored(api, base_url):
    """Unknown fields in PUT body should not cause a 500."""
    r = api.put(f"{base_url}/api/settings", json={"not_a_real_setting_xyz": True}, timeout=10)
    assert r.status_code == 200


def test_email_test_endpoint_reports_invalid_form_values(api, base_url):
    """The SMTP tester must explain bad input without attempting delivery."""
    r = api.post(
        f"{base_url}/api/settings/test/email",
        json={
            "smtp_host": "",
            "smtp_port": 587,
            "smtp_user": "",
            "smtp_pass": "",
            "smtp_from": "",
            "smtp_to": "tester@example.com",
            "smtp_tls": True,
        },
        timeout=10,
    )

    assert r.status_code == 200
    assert r.json() == {"success": False, "message": "SMTP host is required"}


def test_settings_player_enabled_write_and_restore(api, base_url):
    """Turn the player off, see it in settings and config, then put it back."""
    before = api.get(f"{base_url}/api/settings", timeout=10).json()
    if "player_enabled" in before.get("env_overrides", []):
        pytest.skip("PLAYER_ENABLED is set in the environment, so the field is locked")
    original = before["settings"]["player_enabled"] in (True, "true")

    try:
        r = api.put(f"{base_url}/api/settings", json={"player_enabled": not original}, timeout=10)
        assert r.status_code == 200
        saved = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
        assert (saved["player_enabled"] in (True, "true")) is (not original)
        assert api.get(f"{base_url}/api/config", timeout=10).json()["player_enabled"] is (not original)
    finally:
        api.put(f"{base_url}/api/settings", json={"player_enabled": original}, timeout=10)
    restored = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    assert (restored["player_enabled"] in (True, "true")) is original


def test_settings_mp3_bitrate_write_and_restore(api, base_url):
    """mp3_bitrate should persist (this regressed in v2.8.2)."""
    settings = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    original = settings.get("mp3_bitrate", "v2")

    target = "320k" if original != "320k" else "v0"
    api.put(f"{base_url}/api/settings", json={"mp3_bitrate": target}, timeout=10)
    updated = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    assert updated["mp3_bitrate"] == target, "mp3_bitrate didn't persist"

    api.put(f"{base_url}/api/settings", json={"mp3_bitrate": original}, timeout=10)


def test_settings_opus_bitrate_write_and_restore(api, base_url):
    """opus_bitrate should persist."""
    settings = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    original = settings.get("opus_bitrate", "320k")

    target = "256k" if original != "256k" else "192k"
    api.put(f"{base_url}/api/settings", json={"opus_bitrate": target}, timeout=10)
    updated = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
    assert updated["opus_bitrate"] == target, "opus_bitrate didn't persist"

    api.put(f"{base_url}/api/settings", json={"opus_bitrate": original}, timeout=10)


# ---------------------------------------------------------------------------
# Schema / API-model parity
#
# Settings are written through the SettingsUpdate Pydantic model, which drops
# any field it does not declare. Adding a key to SETTINGS_SCHEMA and wiring up
# the UI is therefore not enough: without a matching model field the PUT
# silently succeeds and changes nothing, which is a genuinely annoying way to
# spend an afternoon. Ask me how I know.
# ---------------------------------------------------------------------------

# Schema keys deliberately not writable through /api/settings. Anything else
# missing from SettingsUpdate is a wiring bug, not a design decision.
_NON_WRITABLE_SETTINGS = {
    "spotify_cookies_expired",   # Internal state, set by the cookie check
    "acoustid_api_key",          # Written via its own dedicated flow
    "lastfm_session_key",       # Written by Last.fm approval and disconnect
    "lastfm_user",
    "max_concurrent_downloads",  # Not exposed in the Settings UI
    "webhook_url",
    "youtube_bot_backoff_min",
    "youtube_bot_backoff_max",
    "retag_default_policy",      # Saved and reset through /api/retag/defaults, which validates it
}


def test_every_settings_schema_key_is_writable_or_knowingly_excluded():
    from core.models import SettingsUpdate
    model_fields = set(SettingsUpdate.model_fields.keys())
    missing = set(SETTINGS_SCHEMA) - model_fields - _NON_WRITABLE_SETTINGS
    assert not missing, (
        "These settings exist in SETTINGS_SCHEMA but have no SettingsUpdate "
        f"field, so writing them silently does nothing: {sorted(missing)}"
    )


def test_settings_update_model_has_no_phantom_fields():
    """A model field with no schema key can never be persisted."""
    from core.models import SettingsUpdate
    phantom = set(SettingsUpdate.model_fields.keys()) - set(SETTINGS_SCHEMA)
    assert not phantom, f"SettingsUpdate fields with no schema entry: {sorted(phantom)}"


def test_replaygain_settings_are_present_and_default_off():
    from core.models import SettingsUpdate
    for key in ("enable_replaygain", "replaygain_replace_existing"):
        assert key in SETTINGS_SCHEMA, f"{key} missing from SETTINGS_SCHEMA"
        assert SETTINGS_SCHEMA[key]["default"] is False, f"{key} must be opt-in"
        assert key in SettingsUpdate.model_fields, f"{key} not writable via the API"
