"""No query gets a value pasted into it that nobody has looked at.

SQLite binds every user-supplied value as a parameter. What cannot be bound is
structure: a column name, a table, a run of `?, ?, ?`, an extra AND. Those get
built into the SQL text with an f-string, which is fine so long as nothing a
request can influence ever lands there, and a disaster the day something does.

Each one below was read on 2026-10-28 and is a constant, a fixed tuple of names,
a whitelist, or a run of placeholders. This test fails when a new one appears,
which is the cue to read it the same way (and, if it is clean, add it here); the
alternative is to bind the value instead, which is nearly always possible.
"""

import ast
import glob
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

REVIEWED = {
    ('core/db.py', 'DB_BUSY_TIMEOUT_MS'),
    ('core/db.py', 'cutoff'),
    ('core/db.py', 'stale_sql'),
    ('core/db.py', 'column'),
    ('core/db.py', 'table'),
    ('core/db.py', '_conv_table'),
    ('core/db.py', 'int(STALE_BULK_IMPORT_ABANDON_AFTER)'),
    ('core/db.py', 'placeholders'),
    ('core/migrations.py', 'column'),
    ('core/migrations.py', 'spec'),
    ('downloads/checks.py', 'match_sql'),
    ('downloads/jobs.py', 'columns'),
    ('downloads/jobs.py', 'guard'),  # fixed "AND status != 'cancelled'" or nothing (2026-11-19)
    # insert_job: keyword names written by callers as literals (never a request's keys), each
    # also checked against a column-name regex; the VALUES run is only `?`s (2026-11-20)
    ('downloads/jobs.py', "', '.join(columns)"),
    ('downloads/jobs.py', "', '.join('?' * len(columns))"),
    ('downloads/watched.py', 'placeholders'),
    ('ingest/bulk_import.py', 'placeholders'),
    ('ingest/bulk_import.py', 'selector'),
    ('ingest/longform_split.py', "', '.join(set_clauses)"),
    ('ingest/job_control.py', 'table'),  # from the fixed _WATCHED_TABLES map, never a request (2026-11-19)
    ('ingest/job_control.py', 'column'),  # likewise, playlist_id or artist_id (2026-11-19)
    ('ingest/watch_scheduler.py', 'table'),  # _checked only accepts the two watched tables (2026-11-21)
    ('ingest/watch_scheduler.py', 'playlist_reset'),  # fixed assignments for the playlist table (2026-11-21)
    ('ingest/watched_playlists.py', "'AND wpt.removed_at IS NULL' if disowns_departures else ''"),
    ('library/audio_provenance.py', 'where'),
    ('library/audio_provenance.py', 'field'),
    ('library/library_index.py', 'busy_timeout'),
    ('library/library_index.py', 'SCHEMA_VERSION'),
    ('library/library_index.py', 'placeholders'),
    ('library/library_index.py', "' AND '.join(clauses)"),
    ('library/library_index.py', '_PLAYER_COLUMNS'),  # fixed index column names (2026-11-24)
    ('library/library_index.py', '_ALBUM_COLUMNS'),  # fixed index column names (2026-12-16)
    ('library/library_index.py', '_ALBUM_TRACK_COLUMNS'),  # _PLAYER_COLUMNS plus a fixed name (2026-12-16)
    ('library/library_index.py', "', '.join(_PARSED_COLUMNS)"),  # fixed column tuple (2026-11-15)
    ('library/library_index.py', 'column'),  # a name from the literal _ADDED_COLUMNS tuple (2026-11-15)
    ('library/library_index.py', 'kind'),  # its column type, from the same literal tuple (2026-11-27)
    ('library/lossless_check.py', '_MATCHES'),  # fixed join condition, no input reaches it (2026-11-16)
    ('library/lossless_check.py', 'name'),  # column name from the fixed _ADDED_COLUMNS tuple (2026-12-04)
    ('library/lossless_check.py', 'kind'),  # column type from the fixed _ADDED_COLUMNS tuple (2026-12-04)
    ('library/lossless_check.py', '_STANDS'),  # ? placeholders from the fixed _STILL_CURRENT table, values bound (2026-12-08)
    ('library/sound_analysis.py', '_ELIGIBLE'),  # fixed "size > 0 AND mtime >= 0" fragment (2026-11-27)
    # Year in review: fixed FROM/WHERE fragments built from literals; the owner
    # clause is one of two fixed strings, and the user and the year are bound (2026-12-04)
    ('library/year_review.py', 'jobs'),
    ('library/year_review.py', 'done'),
    ('library/year_review.py', 'kept'),
    ('library/year_review.py', 'logs'),
    ('library/year_review.py', '_PLAYS'),
    ('library/sound_analysis.py', '_VALID'),  # fixed join condition; version and mode are bound (2026-11-27)
    ('library/sound_analysis.py', 'columns'),  # a literal column list in reuse_candidate (2026-11-27)
    ('library/sound_analysis.py', 'marks'),  # "?" placeholders, one per bound value (2026-11-27)
    ('library/sound_analysis.py', 'names'),  # column names from the module's own dict keys (2026-11-27)
    ('library/sound_analysis.py', 'table'),  # "track_sound" or "preview_sound", literals in its callers (2026-11-27)
    ('library/play_history.py', 'clause'),  # fixed "AND played_at >= ..." fragment; the days are bound (2026-11-15)
    ('library/upgrades.py', 'where'),
    ('library/upgrades.py', 'table'),
    ('library/upgrades.py', '_UPGRADE_ALL_WHERE'),  # a module constant; the user id is bound
    ('routes/auth.py', '_scope_frag'),
    ('routes/bulk.py', '_scope_frag'),
    ('routes/bulk.py', 'scope_frag'),
    ('routes/player.py', 'scope'),  # _user_scope's fixed fragment; the ids are bound (2026-11-15)
    ('routes/jobs.py', '_scope_frag'),
    ('routes/jobs.py', 'placeholders'),
    ('routes/jobs.py', 'scope_frag'),
    ('routes/jobs.py', 'scope_clause'),
    ('routes/jobs.py', 'placeholders2'),
    ('routes/jobs.py', 'search_frag'),
    ('routes/jobs.py', 'table'),
    ('routes/jobs.py', 'where'),
    ('routes/jobs.py', '_QUEUE_ORDER'),
    ('routes/library.py', '_scope_frag'),
    ('routes/longform.py', 'scope_frag'),
    ('routes/rescue.py', '_scope_frag'),
    ('routes/rescue.py', 'placeholders'),
    ('routes/rescue.py', 'scope_frag'),
    ('routes/settings.py', 'placeholders'),
    ('routes/stats.py', 'mine'),
    ('routes/stats.py', 'mine_s'),
    ('routes/trash.py', 'scope_frag'),
    ('routes/watched_artists.py', "', '.join(updates)"),
    ('routes/watched_artists.py', '_scope_frag'),
    ('routes/watched_playlists.py', "', '.join(updates)"),
    ('routes/watched_playlists.py', '_scope_frag'),
    ('routes/watched_playlists.py', 'frag'),
    ('routes/watched_playlists.py', '_departed_frag'),
    ('routes/watched_playlists.py', '_FILE_GONE_SQL'),  # module constant, 2026-11-12
}


def _interpolations():
    found = set()
    for path in sorted(glob.glob(os.path.join(ROOT, "**", "*.py"), recursive=True)):
        relative = os.path.relpath(path, ROOT)
        if relative.startswith(("tests" + os.sep, ".venv")):
            continue
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        for node in ast.walk(tree):
            is_query = (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("execute", "executemany", "executescript") and node.args
            )
            if not is_query:
                continue
            query = node.args[0]
            if isinstance(query, ast.JoinedStr):
                for part in query.values:
                    if isinstance(part, ast.FormattedValue):
                        found.add((relative, ast.unparse(part.value)))
            elif isinstance(query, ast.BinOp) or (
                isinstance(query, ast.Call) and isinstance(query.func, ast.Attribute) and query.func.attr == "format"
            ):
                found.add((relative, "CONCAT: " + ast.unparse(query)[:60]))
    return found


def test_every_value_built_into_a_query_has_been_read_by_a_person():
    unreviewed = sorted(_interpolations() - REVIEWED)

    assert not unreviewed, (
        "A query now has text built into it that nobody has reviewed for injection. "
        "Bind the value with ? if you can; if it is a column, table or fixed fragment, "
        "check no request can reach it and add it to REVIEWED: %s" % unreviewed
    )


def test_the_reviewed_list_does_not_outlive_the_code():
    """Stale entries would quietly pre-approve the next thing that reuses the name."""
    stale = sorted(REVIEWED - _interpolations())

    assert not stale, f"no longer in the code, remove from REVIEWED: {stale}"
