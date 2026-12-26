"""Numbered instalments are different recordings (reported by a user on a SoundCloud mix series).

Bulk importing TWINSICK's "GOOD COMPANY w/ TWINSICK (Vol. 1)" to "(Vol. 10)"
said most of them were already in the library, because the duplicate check
threw away every bracket that did not name a version, "(Vol. 6)" included, so
owning one volume meant owning them all. And the search scorer gave "Vol. 6"
full marks for a "Vol. 4" query, since every word but the number matched.
"""

import sqlite3

import pytest

from core import utils
from library import library_index
from toolkit import scoring
from toolkit.matching import sequence_clash, sequence_numbers


@pytest.mark.parametrize("title, expected", [
    ("GOOD COMPANY w/ TWINSICK (Vol. 6)", {("vol", 6)}),
    ("2F Big Bootie Mix, Volume 26", {("vol", 26)}),
    ("Song (Part II)", {("part", 2)}),
    ("Song Pt. 2", {("part", 2)}),
    ("Symphony No. 5", {("no", 5)}),
    ("Podcast Episode 12", {("ep", 12)}),
    ("Act IV", {("act", 4)}),
])
def test_instalment_numbers_are_read(title, expected):
    assert sequence_numbers(title) == expected


@pytest.mark.parametrize("title", [
    "Title (2)",            # a second copy of a filename, not a sequel
    "(No I Won't)",         # "No" then a word that happens to be a numeral
    "Song (EP Version)",
    "Thriller (Single Version)",
    "Volume",
])
def test_lookalikes_are_not_instalments(title):
    assert sequence_numbers(title) == frozenset()


def test_a_clash_needs_numbers_on_both_sides():
    assert sequence_clash("Mix (Vol. 4)", "Mix (Vol. 6)")
    assert not sequence_clash("Mix (Vol. 4)", "Mix (Volume 4)")
    assert not sequence_clash("Mix (Part II)", "Mix Pt. 2")
    assert not sequence_clash("Mix", "Mix (Vol. 6)")
    assert not sequence_clash("Mix (Vol. 6)", "Mix")


def test_one_volume_is_not_a_duplicate_of_another():
    stem = utils._normalise_duplicate_stem
    assert stem("GOOD COMPANY w/ TWINSICK (Vol. 6)") != stem("GOOD COMPANY w/ TWINSICK (Vol. 10)")
    assert stem("Song (Part 1)") != stem("Song (Part 2)")
    assert stem("Song (Part 2)") != stem("Song")
    # Still the same song, as before.
    assert stem("Title (2)") == stem("Title")
    assert stem("Song (feat. Someone) (Vol. 3)") == stem("Song (Vol. 3)")


def test_the_right_volume_outscores_its_neighbour():
    query = "TWINSICK - GOOD COMPANY w/ TWINSICK (Vol. 4)"
    right, _ = scoring.score_search_result_with_breakdown(
        "TWINSICK - GOOD COMPANY w/ TWINSICK (Vol. 4)", "TWINSICK", query, duration_seconds=3600)
    wrong, breakdown = scoring.score_search_result_with_breakdown(
        "TWINSICK - GOOD COMPANY w/ TWINSICK (Vol. 6)", "TWINSICK", query, duration_seconds=3600)
    assert "sequence_mismatch=-60" in breakdown, breakdown
    assert right - wrong >= 60


def test_an_unnumbered_query_costs_a_numbered_result_nothing():
    _, breakdown = scoring.score_search_result_with_breakdown(
        "Artist - Song (Part 2)", "Artist", "Artist - Song", duration_seconds=200)
    assert "sequence_mismatch" not in breakdown


def test_schema_7_is_re_keyed_in_place_not_rebuilt(tmp_path, monkeypatch):
    """The key formula changed again in 8; a rebuild would leave duplicate
    checks half-blind for as long as a cold build of the library takes."""
    db = tmp_path / "index.db"
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", db)
    library_index.reset_for_tests()
    assert library_index.init_index() is True
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "INSERT INTO library_roots (root_path, last_complete_scan_at) VALUES (?, ?)",
            (str(tmp_path), "2026-12-01T00:00:00"))
        for vol in (6, 10):
            conn.execute(
                "INSERT INTO library_files (root_path, relative_path, size_bytes, mtime_ns, indexed_at, "
                "artist, title, artist_key, title_key) "
                "VALUES (?, ?, 1, 1, '2026-12-01', 'TWINSICK', ?, 'twinsick', 'good company w twinsick')",
                (str(tmp_path), f"TWINSICK/Vol {vol}.m4a", f"GOOD COMPANY w/ TWINSICK (Vol. {vol})"))
        conn.execute("PRAGMA user_version = 7")
        conn.commit()
    library_index.reset_for_tests()

    try:
        assert library_index.init_index() is True
        with sqlite3.connect(str(db)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == library_index.SCHEMA_VERSION
            keys = sorted(r[0] for r in conn.execute("SELECT title_key FROM library_files"))
        assert keys == ["good company w twinsick vol 10", "good company w twinsick vol 6"], \
            "rows must survive, re-keyed"
    finally:
        library_index.reset_for_tests()


def test_another_volume_is_not_even_a_near_miss(tmp_path, monkeypatch):
    """Otherwise every volume after the first waits in the Queue as Unsure."""
    db = tmp_path / "index.db"
    monkeypatch.setattr(library_index, "LIBRARY_INDEX_DB_PATH", db)
    library_index.reset_for_tests()
    try:
        assert library_index.init_index() is True
        with sqlite3.connect(str(db)) as conn:
            conn.execute(
                "INSERT INTO library_roots (root_path, last_complete_scan_at) VALUES (?, ?)",
                (str(tmp_path), "2026-12-01T00:00:00"))
            for rel, title in (("Vol 6.m4a", "GOOD COMPANY w/ TWINSICK (Vol. 6)"),
                               ("Live.m4a", "GOOD COMPANY w/ TWINSICK (Live)")):
                conn.execute(
                    "INSERT INTO library_files (root_path, relative_path, size_bytes, mtime_ns, indexed_at, "
                    "artist, title, artist_key, title_key) VALUES (?, ?, 1, 1, '2026-12-01', 'TWINSICK', ?, ?, ?)",
                    (str(tmp_path), rel, title, *library_index._tag_keys("TWINSICK", title)))
            conn.commit()
        hits = library_index.find_near_misses(tmp_path, ["TWINSICK"], "GOOD COMPANY w/ TWINSICK (Vol. 4)")
        assert [hit["title"] for hit in hits] == ["GOOD COMPANY w/ TWINSICK (Live)"]
    finally:
        library_index.reset_for_tests()
