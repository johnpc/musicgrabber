"""
Unit tests for the song matching engine.

These are pure unit tests, no running MusicGrabber needed; they live in tests/
so the existing run_tests.sh picks them up.
"""

import os
import sys

# Add project root so the matching module is importable when pytest is run
# from inside tests/.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from toolkit.matching import (
    clean_artist,
    clean_title,
    compute_match_confidence,
    core_string,
    duration_similarity,
    is_junk_artist,
    normalise_string,
    parse_query,
    query_requests_variant,
    score_track_against_filename,
    similarity,
    split_path_segments,
    words_only,
)


# ---- normalisation ---------------------------------------------------------

def test_normalise_folds_diacritics():
    assert normalise_string("Beyoncé") == "beyonce"
    assert normalise_string("Sigur Rós") == "sigur ros"


def test_normalise_collapses_separators():
    assert normalise_string("Pig&Dan") == "pig dan"
    assert normalise_string("AC/DC") == "ac dc"


def test_normalise_keeps_dollar():
    assert normalise_string("A$AP Rocky") == "a$ap rocky"


def test_normalise_drops_punctuation():
    assert normalise_string("Hello, World!") == "hello world"


def test_normalise_handles_latin_extended():
    # Ø, Æ, Þ, Ð and friends don't decompose via NFKD; they need an explicit
    # mapping so metal track names like ØUTSIDER stay searchable rather than
    # collapsing to UTSIDER and matching arbitrary nonsense.
    assert normalise_string("ØUTSIDER") == "outsider"
    assert normalise_string("Mötley Crüe") == "motley crue"
    assert normalise_string("Æquinox") == "aequinox"


def test_normalise_preserves_cjk():
    text = "命の灯火"
    assert normalise_string(text) == text


def test_normalise_preserves_cyrillic():
    # The ASCII-only squash this replaced turned every Cyrillic title into "",
    # which made "Фильмы" match nothing at all: not its own YouTube upload, not
    # its own MusicBrainz track. The CJK carve-out above was the same bug,
    # noticed for one script only.
    assert normalise_string("Фильмы") == "фильмы"
    assert normalise_string("Molchat Doma - Фильмы") == "molchat doma фильмы"
    assert core_string("Этажи") == "этажи"
    assert words_only("  Molchat Doma - Фильмы (Official Audio) ") == \
        "Molchat Doma Фильмы Official Audio"


def test_core_string_strips_everything():
    assert core_string("Don't Stop Me Now") == "dontstopmenow"
    assert core_string("Don't Stop Me Now!") == "dontstopmenow"


# ---- clean_title / clean_artist -------------------------------------------

def test_clean_title_strips_feat():
    assert clean_title("Stay (feat. Justin Bieber)") == "stay"
    assert clean_title("Stay feat. Justin Bieber") == "stay"
    assert clean_title("Track (Explicit)") == "track"


def test_clean_title_keeps_remix_marker():
    # Critical: version info must survive cleaning so similarity() can detect it.
    assert "remix" in clean_title("Stay (Remix)")
    assert "live" in clean_title("Stay (Live at Wembley)")


def test_clean_artist_keeps_collaborator_separators():
    # "Daryl Hall & John Oates" must not become "Daryl Hall"
    assert "john oates" in clean_artist("Daryl Hall & John Oates")
    assert "blood" in clean_artist("Blood & Water")


def test_clean_artist_strips_feat():
    assert clean_artist("Drake feat. 21 Savage") == "drake"
    assert clean_artist("Drake ft 21 Savage") == "drake"


# ---- similarity -----------------------------------------------------------

def test_similarity_identical():
    assert similarity("hello world", "hello world") == 1.0


def test_similarity_empty():
    assert similarity("", "anything") == 0.0
    assert similarity("anything", "") == 0.0


def test_similarity_remix_suffix_heavy_penalty():
    # "Stay" vs "Stay Remix" must score below the 0.55 confidence floor
    # so the original mix wins over remix candidates.
    score = similarity("stay", "stay remix")
    assert score <= 0.30


def test_similarity_live_suffix_heavy_penalty():
    score = similarity("stay", "stay live at wembley")
    assert score <= 0.30


def test_similarity_remaster_light_penalty():
    # Remasters are still fundamentally the same recording.
    score = similarity("stay", "stay remastered")
    assert 0.5 <= score <= 0.75


def test_similarity_handles_typos():
    # SequenceMatcher should give credit for near-misses where token overlap
    # would give 0 (different token sets).
    assert similarity("kraftwerk", "kraftwork") >= 0.85


def test_similarity_matches_across_scripts():
    # MusicBrainz credits this act in Cyrillic while streaming services
    # romanise it. No character is shared, so only transliteration can meet
    # the two, and without it the artist half of an album match scores 0.
    assert similarity("молчат дома", "molchat doma") == 1.0
    assert similarity("этажи", "etazhi") == 1.0


def test_similarity_cross_script_keeps_version_penalty():
    assert similarity("фильмы", "фильмы live") <= 0.30


def test_a_feat_credit_in_the_artist_half_keeps_the_title():
    """The shape every collaboration upload has: "Artist featuring Guest -
    Title". The feat strip ran to the end of the string and took the title with
    it, so a perfect upload scored 0.24 and failed the gate."""
    assert "hurt yourself" in clean_title("Beyoncé featuring Jack White - Don’t Hurt Yourself")
    conf, breakdown = compute_match_confidence(
        "Beyoncé", "Don’t Hurt Yourself",
        "Beyoncé featuring Jack White - Don’t Hurt Yourself",
        candidate_artist="Beyoncé",
    )
    assert conf >= 0.70, breakdown
    conf, breakdown = compute_match_confidence(
        "Calvin Harris", "This Is What You Came For",
        "Calvin Harris ft. Rihanna - This Is What You Came For",
        candidate_artist="Calvin Harris",
    )
    assert conf >= 0.70, breakdown


def test_a_trailing_feat_clause_is_still_stripped():
    assert clean_title("Stay feat. Justin Bieber") == "stay"
    assert clean_title("Song feat. Jay-Z") == "song"


def test_a_feat_clause_before_a_separator_goes_and_the_version_stays():
    # Not stripping at all kept the guest's name in the title; stripping to
    # the end took "Radio Edit" or "Live" with it. Up to the separator is right.
    assert clean_title("One More Time feat. Romanthony - Radio Edit") == "one more time radio edit"
    assert clean_title("Song ft. Guest - Live") == "song live"


def test_symbol_only_titles_are_still_titles():
    """An album really is called "?" and another "÷". Both normalised to "",
    which compares equal to every other symbol-only title."""
    assert clean_title("?") == "?"
    assert clean_title("÷") == "÷"
    assert words_only("?") == "?"
    assert words_only("?") != words_only("÷")
    conf, breakdown = compute_match_confidence(
        "XXXTentacion", "?", "XXXTENTACION - ?", candidate_artist="XXXTENTACION",
    )
    assert conf >= 0.70, breakdown


def test_similarity_does_not_merge_unrelated_cyrillic_titles():
    assert similarity("судно", "фильмы") < 0.5


def test_normalise_keeps_cyrillic_letters_nfkd_would_split():
    # й and ё decompose to и/е plus a combining mark. Stripping the mark turned
    # "Рыжий" into "Рыжии" and "Мой" into "Мои", so the transliteration
    # fallback lost the y that every romanisation of those words has.
    assert normalise_string("Рыжий") == "рыжий"
    assert normalise_string("Тёплый") == "тёплый"
    assert similarity("рыжий", "ryzhiy") == 1.0


def test_decomposed_filenames_normalise_like_composed_tags():
    # macOS and some SMB shares store filenames decomposed (NFD), so "й" turns
    # up as "и" plus a combining breve. The tag on the same file is composed;
    # both have to land on one form or the exact-match paths never meet.
    import unicodedata
    for text in ("Рыжий", "Тёплый", "ガラス", "Björk"):
        nfd = unicodedata.normalize("NFD", text)
        assert normalise_string(nfd) == normalise_string(text), text
        assert words_only(nfd) == words_only(text), text


def test_search_coverage_bonus_reaches_non_latin_queries():
    # The search normaliser squashed to [a-z0-9], so "Фильмы" became "" and the
    # query's Cyrillic half could never earn the coverage bonus.
    scoring = pytest.importorskip("toolkit.scoring")
    assert scoring._normalise_search_text("Molchat Doma - Фильмы (Official Audio)") == \
        "molchat doma фильмы"
    _, breakdown = scoring._score_search_result_with_breakdown(
        "Molchat Doma - Фильмы", "Molchat Doma", query="Molchat Doma - Фильмы")
    assert "query_full_coverage=+20" in breakdown, breakdown


def test_free_text_search_ranks_the_named_artist_above_a_cover():
    # "Radiohead Weird Fishes" has no " - ", so the match confidence never runs
    # and a cover used to lose nothing for lacking the artist. Five JioSaavn
    # covers outranked the real track on Zarz for it.
    scoring = pytest.importorskip("toolkit.scoring")
    query = "Radiohead Weird Fishes"
    real, _ = scoring.score_search_result_with_breakdown(
        "Radiohead - Weird Fishes / Arpeggi", "Radiohead", query, duration_seconds=318)
    cover, breakdown = scoring.score_search_result_with_breakdown(
        "Basilio Martí - Weird Fishes", "Basilio Martí", query, duration_seconds=318)
    assert "query_missing_words(1)=-20" in breakdown, breakdown
    # The gap must survive AAC 320's +30 over a lossless source's +40.
    assert real - cover >= 40


def test_missing_query_words_are_capped():
    scoring = pytest.importorskip("toolkit.scoring")
    _, breakdown = scoring.score_search_result_with_breakdown(
        "Somebody - Something Else", "Somebody", "alpha bravo charlie delta echo")
    assert "query_missing_words(5)=-60" in breakdown, breakdown


def test_zarz_lossless_outranks_the_same_song_in_aac_320():
    zarz = pytest.importorskip("sources.zarz")
    track = {"id": 1, "title": "Weird Fishes / Arpeggi", "duration": 318,
             "artists": [{"name": "Radiohead"}], "album": {"title": "In Rainbows"}}
    result = zarz._result(track, "Radiohead Weird Fishes")
    assert "source_quality=+40 (lossless)" in result["score_breakdown"]
    scoring = pytest.importorskip("toolkit.scoring")
    aac, _ = scoring.score_search_result_with_breakdown(
        "Radiohead - Weird Fishes / Arpeggi", "Radiohead", "Radiohead Weird Fishes",
        duration_seconds=318)
    assert result["relevance_score"] > aac + 70 + 30  # JioSaavn's label + 320 bonuses


def test_watched_fuzzy_file_pass_finds_non_latin_names(tmp_path):
    # The exact-stem check misses because the file's title carries a suffix;
    # the fuzzy pass used to give up on any name that squashed to "".
    wp = pytest.importorskip("ingest.watched_playlists")
    f = tmp_path / "Molchat Doma - Фильмы (2018).flac"
    f.write_bytes(b"")
    assert wp._find_track_in_dir(tmp_path, "Molchat Doma", "Фильмы") == f
    assert wp._find_track_in_dir(tmp_path, "Molchat Doma", "Этажи") is None


# ---- duration -------------------------------------------------------------

def test_duration_within_5s():
    assert duration_similarity(180, 182) == 1.0


def test_duration_unknown_neutral():
    assert duration_similarity(None, 200) == 0.5
    assert duration_similarity(0, 200) == 0.5


def test_duration_far_off():
    assert duration_similarity(180, 360) < 0.5


# ---- junk artist gate -----------------------------------------------------

@pytest.mark.parametrize("text", [
    "Various Artists", "various artists", "VA", "Unknown Artist",
])
def test_junk_artist_detected(text):
    assert is_junk_artist(text)


def test_junk_artist_negative():
    assert not is_junk_artist("The Beatles")
    assert not is_junk_artist("Daft Punk")


# ---- path splitting -------------------------------------------------------

def test_split_path_segments_handles_backslashes():
    segs = split_path_segments(r"Artist\Album\01 - Track.flac")
    assert segs == ["Artist", "Album", "01 - Track.flac"]


def test_split_path_segments_handles_pipes():
    segs = split_path_segments("artist||album||track.mp3")
    assert "artist" in segs and "album" in segs


# ---- score_track_against_filename ----------------------------------------

def test_perfect_match_high_confidence():
    conf, _ = score_track_against_filename(
        expected_artist="The Beatles",
        expected_title="Let It Be",
        filename=r"The Beatles\Let It Be\07 - Let It Be.flac",
        candidate_duration_s=243,
        expected_duration_s=243,
    )
    assert conf >= 0.85, f"expected high confidence, got {conf}"


def test_word_boundary_prevents_substring_match():
    # "muse" must not match "museum" as the artist segment.
    conf_correct, _ = score_track_against_filename(
        expected_artist="Muse",
        expected_title="Hysteria",
        filename=r"Muse\Absolution\Hysteria.flac",
    )
    conf_wrong, _ = score_track_against_filename(
        expected_artist="Muse",
        expected_title="Hysteria",
        filename=r"Museum Of Sound\Compilation\Hysteria.flac",
    )
    assert conf_correct > conf_wrong + 0.2, (
        f"correct={conf_correct} wrong={conf_wrong}"
    )


def test_junk_folder_rejected():
    conf, breakdown = score_track_against_filename(
        expected_artist="The Beatles",
        expected_title="Let It Be",
        filename=r"Various Artists\60s Hits\Let It Be.flac",
    )
    assert conf == 0.0
    assert any("junk_folder" in b for b in breakdown)


def test_remix_filename_demoted_for_plain_query():
    # Original mix should beat a remix when the query is for the original.
    conf_original, _ = score_track_against_filename(
        expected_artist="Calvin Harris",
        expected_title="Summer",
        filename=r"Calvin Harris\Motion\03 - Summer.flac",
    )
    conf_remix, _ = score_track_against_filename(
        expected_artist="Calvin Harris",
        expected_title="Summer",
        filename=r"Calvin Harris\Motion\03 - Summer (R3hab Remix).flac",
    )
    assert conf_original > conf_remix
    # And the remix should be below the default confidence floor.
    assert conf_remix < 0.55


def test_remix_query_keeps_remix_candidate():
    # When query asks for a remix, remix file should match.
    conf, _ = score_track_against_filename(
        expected_artist="Calvin Harris",
        expected_title="Summer (R3hab Remix)",
        filename=r"Calvin Harris\Motion\03 - Summer (R3hab Remix).flac",
        query="Calvin Harris - Summer Remix",
    )
    assert conf >= 0.7


def test_diacritic_match():
    # "Beyoncé" search must match "Beyonce" filename.
    conf, _ = score_track_against_filename(
        expected_artist="Beyoncé",
        expected_title="Halo",
        filename=r"Beyonce\I Am Sasha Fierce\Halo.flac",
    )
    assert conf >= 0.75


def test_empty_filename_zero_confidence():
    conf, _ = score_track_against_filename(
        expected_artist="x", expected_title="y", filename="",
    )
    assert conf == 0.0


def test_core_title_fast_path():
    # Punctuation differences in title should not stop a perfect match
    # when the artist segment is solid.
    conf, breakdown = score_track_against_filename(
        expected_artist="Beyoncé",
        expected_title="Don't Stop",
        filename=r"Beyonce\Album\Dont Stop.flac",
    )
    assert conf >= 0.90, f"expected fast-path, got {conf}: {breakdown}"


def test_cyrillic_file_scores_like_its_latin_twin():
    # GitLab #107's own repro: before every script survived normalisation this
    # scored 0.0, artist and title both erased, and never reached the floor.
    conf, breakdown = score_track_against_filename(
        "Дельфин", "Топот", r"@@@cd\Дельфин\Дельфин - Топот.flac",
        candidate_duration_s=222.0, query="Дельфин - Топот",
    )
    assert conf >= 0.90, breakdown


@pytest.mark.parametrize("filename", [
    r"@@@music\Kings of Leon\Kings of Leon - Use.flac",
    r"@@@music\Kings of Leon\01 - Kings of Leon - Use.flac",
    r"@@@music\Kings of Leon\Kings of Leon - 05 - Use.flac",
])
def test_artist_named_in_the_filename_is_not_part_of_the_title(filename):
    # "Kings of Leon - Use" is the song "Use". Scored whole, the exact file came
    # to 0.386 and was dropped as a low match: the shorter the title, the worse.
    conf, breakdown = score_track_against_filename(
        "Kings of Leon", "Use", filename, candidate_duration_s=200.0, query="Kings of Leon - Use",
    )
    assert conf >= 0.90, breakdown


def test_only_the_expected_artist_is_taken_off_the_front():
    # Somebody else's name, or a title with a dash in it, stays where it is.
    other, _ = score_track_against_filename(
        "Kings of Leon", "Use", r"@@@music\Covers\Imagine Dragons - Use.flac", query="Kings of Leon - Use",
    )
    assert other < 0.55
    live, breakdown = score_track_against_filename(
        "Kings of Leon", "Use", r"@@@music\Kings of Leon\Kings of Leon - Use - Live.flac", query="Kings of Leon - Use",
    )
    assert live < 0.90 and any("wrong_version" in b for b in breakdown), breakdown


def test_a_song_named_with_a_number_is_not_taken_for_a_track_number():
    conf, breakdown = score_track_against_filename(
        "Lukas Graham", "7 Years", r"@@@music\Lukas Graham\Lukas Graham - 7 Years.flac", query="Lukas Graham - 7 Years",
    )
    assert any("core_title_match" in b for b in breakdown), breakdown


# ---- query parsing --------------------------------------------------------

def test_parse_query_dash():
    a, t = parse_query("The Beatles - Let It Be")
    assert a == "The Beatles" and t == "Let It Be"


def test_parse_query_no_separator():
    a, t = parse_query("Let It Be")
    assert a == "" and t == "Let It Be"


def test_query_requests_variant():
    assert query_requests_variant("Calvin Harris Summer Remix")
    assert query_requests_variant("Some song acoustic")
    assert not query_requests_variant("Just a regular song")


# ---- compute_match_confidence (YouTube/Monochrome/etc) -------------

def test_streaming_official_video_high_confidence():
    # Classic YouTube shape: "Artist - Title (Official Video)" against
    # a query that asks for the bare title.
    conf, _ = compute_match_confidence(
        expected_artist="Britney Spears",
        expected_title="Everytime",
        candidate_title="Britney Spears - Everytime (Official HD Video)",
        candidate_artist="BritneySpearsVEVO",
    )
    assert conf >= 0.85, f"expected high confidence, got {conf}"


def test_streaming_topic_channel_artist_match():
    # YouTube auto-generated "X - Topic" channels should match.
    conf, _ = compute_match_confidence(
        expected_artist="The Beatles",
        expected_title="Let It Be",
        candidate_title="Let It Be",
        candidate_artist="The Beatles - Topic",
    )
    assert conf >= 0.85


def test_streaming_diacritic_match():
    conf, _ = compute_match_confidence(
        expected_artist="Beyoncé",
        expected_title="Halo",
        candidate_title="Beyonce - Halo (Official Music Video)",
        candidate_artist="BeyonceVEVO",
    )
    assert conf >= 0.80


def test_streaming_cyrillic_title_passes_the_gate():
    # The reported failure: an album track titled "Фильмы" came back from
    # YouTube as "Molchat Doma - Фильмы" and scored 0.00 on the title, so every
    # candidate was rejected with "No candidate passed the recording match
    # gate". Same title, same artist, same upload.
    conf, breakdown = compute_match_confidence(
        expected_artist="Molchat Doma",
        expected_title="Фильмы",
        candidate_title="Molchat Doma - Фильмы",
        candidate_artist="Molchat Doma",
        query="Molchat Doma - Фильмы",
    )
    assert conf >= 0.70, f"expected the gate to pass, got {conf} ({breakdown})"


def test_streaming_cyrillic_artist_credit_matches_latin_expected():
    # MusicBrainz credits the act as "Молчат Дома" while the import asked for
    # "Molchat Doma"; the artist half must still score, not collapse to 0.
    conf, breakdown = compute_match_confidence(
        expected_artist="Molchat Doma",
        expected_title="Фильмы",
        candidate_title="Молчат Дома - Фильмы",
        candidate_artist="Молчат Дома",
    )
    assert conf >= 0.70, f"expected the gate to pass, got {conf} ({breakdown})"


def test_streaming_remix_demoted_for_plain_query():
    conf_plain, _ = compute_match_confidence(
        expected_artist="Calvin Harris",
        expected_title="Summer",
        candidate_title="Calvin Harris - Summer",
        candidate_artist="CalvinHarrisVEVO",
    )
    conf_remix, _ = compute_match_confidence(
        expected_artist="Calvin Harris",
        expected_title="Summer",
        candidate_title="Calvin Harris - Summer (R3hab Remix)",
        candidate_artist="R3habVEVO",
    )
    assert conf_plain > conf_remix
    # The remix variant should fall well below the plain candidate.
    assert conf_remix < 0.55


def test_streaming_remix_query_accepts_remix():
    conf, _ = compute_match_confidence(
        expected_artist="Calvin Harris",
        expected_title="Summer (R3hab Remix)",
        candidate_title="Calvin Harris - Summer (R3hab Remix)",
        candidate_artist="R3habVEVO",
        query="Calvin Harris - Summer Remix",
    )
    assert conf >= 0.7


def test_streaming_wrong_artist_low_confidence():
    conf, _ = compute_match_confidence(
        expected_artist="The Beatles",
        expected_title="Yesterday",
        candidate_title="Boyz II Men - Yesterday",
        candidate_artist="BoyzIIMenVEVO",
    )
    # Title matches but artist is wrong, should not pass strong-match bar.
    assert conf < 0.70


def test_streaming_junk_channel_rejected():
    conf, breakdown = compute_match_confidence(
        expected_artist="The Beatles",
        expected_title="Let It Be",
        candidate_title="Let It Be",
        candidate_artist="Various Artists",
    )
    assert conf == 0.0
    assert "junk_artist" in breakdown


def test_streaming_typo_in_artist_still_matches():
    conf, _ = compute_match_confidence(
        expected_artist="Kraftwerk",
        expected_title="Autobahn",
        candidate_title="Kraftwork - Autobahn",
        candidate_artist="someuploader",
    )
    # Typo in artist token; SequenceMatcher should give credit.
    assert conf >= 0.65


def test_streaming_wrong_title_right_artist_gated():
    # Real bug we hit: searching "Machine Head - silver" pulled up other
    # Machine Head tracks ("ØUTSIDER", "Circle The Drain") because the
    # artist matched perfectly and the title penalty wasn't enough to
    # overcome the quality bonus on Monochrome HI_RES results.
    conf_right, _ = compute_match_confidence(
        expected_artist="Machine Head",
        expected_title="Silver",
        candidate_title="Silver",
        candidate_artist="Machine Head",
    )
    conf_wrong, breakdown = compute_match_confidence(
        expected_artist="Machine Head",
        expected_title="Silver",
        candidate_title="ØUTSIDER",
        candidate_artist="Machine Head",
    )
    assert conf_right >= 0.85
    # Wrong title with right artist must drop well below the right-title
    # candidate, even though both share the same artist.
    assert conf_wrong < 0.35, f"wrong-title confidence too high: {conf_wrong}"
    assert any("title_gate" in b for b in breakdown)


def test_filename_wrong_title_right_artist_gated():
    # Same bug, slskd path-shape edition.
    conf_right, _ = score_track_against_filename(
        expected_artist="Machine Head",
        expected_title="Silver",
        filename=r"Machine Head\The Burning Red\Silver.flac",
    )
    conf_wrong, _ = score_track_against_filename(
        expected_artist="Machine Head",
        expected_title="Silver",
        filename=r"Machine Head\Catharsis\Outsider.flac",
    )
    assert conf_right >= 0.85
    assert conf_wrong < 0.35, f"wrong-title confidence too high: {conf_wrong}"


def test_streaming_no_query_neutral():
    conf, breakdown = compute_match_confidence(
        expected_artist=None,
        expected_title=None,
        candidate_title="anything",
        candidate_artist="anyone",
    )
    assert conf == 0.5
    assert "no_query_info" in breakdown


def test_right_title_wrong_artist_is_gated():
    # A lossless cover is still a cover: Redi Hasa and the Vitamin String
    # Quartet both outranked JioSaavn's real Nirvana on Monochrome's bonus.
    for artist in ("Redi Hasa", "Vitamin String Quartet"):
        conf, breakdown = compute_match_confidence("Nirvana", "Lithium", "Lithium", artist)
        assert conf < 0.40, (artist, conf)
        assert any(b.startswith("artist_gate") for b in breakdown)


def test_namesake_act_is_not_the_artist():
    # Deezer's "Nirvana (UK)" is the 1960s British band.
    conf, breakdown = compute_match_confidence("Nirvana", "Lithium", "Lithium", "Nirvana (UK)")
    assert conf < 0.25
    assert "artist_namesake" in breakdown


def test_bracketed_branding_is_not_a_namesake():
    conf, _ = compute_match_confidence("Raye", "Where Is My Husband!", "WHERE IS MY HUSBAND!", "RAYE (Official)")
    assert conf >= 0.85


def test_named_mix_is_a_wrong_version():
    conf, breakdown = compute_match_confidence("Nirvana", "Lithium", "Lithium (Devonshire Mix)", "Nirvana")
    assert conf < 0.40
    assert any(b.startswith("wrong_version") for b in breakdown)


def test_original_mix_is_the_release():
    conf, _ = compute_match_confidence("Daft Punk", "One More Time", "One More Time (Original Mix)", "Daft Punk")
    assert conf >= 0.85


def test_asking_for_the_mix_gets_the_mix():
    conf, _ = compute_match_confidence("Nirvana", "Lithium (Devonshire Mix)", "Lithium (Devonshire Mix)", "Nirvana")
    assert conf >= 0.85


def test_unknown_artist_is_not_gated():
    conf, breakdown = compute_match_confidence("Nirvana", "Lithium", "Lithium", None)
    assert not any(b.startswith("artist_gate") for b in breakdown)
    assert conf >= 0.55


def test_bracketless_named_mix_is_a_wrong_version():
    conf, _ = compute_match_confidence("Arijit Singh", "Tum Hi Ho", "Tum Hi Ho Bollywood Dance Mix", "Arijit Singh")
    assert conf < 0.40


def test_joined_titles_and_medleys_are_wrong_versions():
    conf, _ = compute_match_confidence("Daft Punk", "One More Time", "One More Time / Aerodynamic", "Daft Punk")
    assert conf < 0.40
    conf, _ = compute_match_confidence("Daft Punk", "One More Time", "Daft Punk Medley: One More Time", "Daft Punk")
    assert conf < 0.40


def test_a_store_title_with_a_slash_is_one_song_not_a_medley():
    """Backlog 2026-12-03: "Radiohead - Weird Fishes" buried Tidal's own
    "Weird Fishes / Arpeggi" as if it were a fan medley."""
    upload, _ = compute_match_confidence(
        "Radiohead", "Weird Fishes", "Radiohead - Weird Fishes / Arpeggi", "Radiohead")
    store, breakdown = compute_match_confidence(
        "Radiohead", "Weird Fishes", "Radiohead - Weird Fishes / Arpeggi", "Radiohead", catalogue=True)
    assert upload < 0.40  # an upload could still be two songs glued together
    assert store >= 0.85 and not any(b.startswith("wrong_version") for b in breakdown)
    # A store's real remix is still a remix.
    remix, _ = compute_match_confidence(
        "Radiohead", "Weird Fishes", "Weird Fishes (Remix)", "Radiohead", catalogue=True)
    assert remix < store


def test_mentioning_the_artist_is_not_being_the_artist():
    conf, _ = compute_match_confidence(
        "Daft Punk", "One More Time", "Sample a Song (Parody of Daft Punk One More Time)", "DJ Timbo")
    assert conf < 0.40


@pytest.mark.parametrize("artist, title, found, by", [
    ("BUNT.", "LIEBE", "Ich Liebe Dich", "Krass Bunt, Someone"),
    ("Lorde", "Team", "Hockey Team", "LordeTheTopScore"),
    ("BTS", "SWIM", "Swimming Alone", "Western Bts"),
    ("RAYE", "Need Me", "You Don't Need Me", "Misha Raye"),
    ("Falling in Reverse", "Bad Guy", "Good Girls Bad Guys", "Falling in Reverse"),
    ("RAYE", "Introduction.", "Introduction", "Sheila Raye Charles"),
    ("Coldplay", "Yellow", "Yellow Submarine Sandwich", "Music"),
])
def test_containing_the_words_is_not_being_the_song(artist, title, found, by):
    """Real search results that all used to score 0.87 or more, on a 0.70 pass mark."""
    conf, breakdown = compute_match_confidence(artist, title, found, by)
    assert conf < 0.70, breakdown


@pytest.mark.parametrize("artist, title, found, by", [
    ("BUNT.", "LIEBE", "LIEBE", "BUNT. & JBS"),
    ("ILLENIUM, Emma Grace", "Brave Soul", "ILLENIUM and Emma Grace- Brave Soul (Official Audio)", "ILLENIUM"),
    ("AXL, Karashnikov, M\u00d8LE", "Niet Voor Spiet", "Niet Voor Spiet", "AXL - Topic"),
    ("ATEEZ", "Crazy Form", "ATEEZ - 'Crazy Form' Official Video", "KQ Entertainment"),
    ("HUNTR/X (EJAE, AUDREY NUNA & REI AMI)", "How It\u2019s Done", "How It\u2019s Done", "HUNTR/X"),
    ("Tom Petty", "Free Fallin", "Free Fallin (Remastered)", "Tom Petty and the Heartbreakers"),
    ("Earth, Wind & Fire", "September", "September", "Earth, Wind & Fire, The Emotions"),
    ("Coldplay", "Yellow", "Coldplay Yellow lyrics HD", "ColdplayOfficial"),
])
def test_a_longer_credit_or_title_can_still_be_the_song(artist, title, found, by):
    conf, breakdown = compute_match_confidence(artist, title, found, by)
    assert conf >= 0.85, breakdown


def test_a_channel_called_only_music_is_not_every_artist():
    generic, breakdown = compute_match_confidence("U2", "Hello", "Hello", "Music")
    real, _ = compute_match_confidence("U2", "Hello", "Hello", "U2 Music")
    assert generic < 0.70 < real, breakdown


def test_title_credits_still_count_for_uploaders():
    for title in ("RAYE - Where Is My Husband!", "Where Is My Husband! by RAYE", "Various - RAYE - Where Is My Husband!"):
        conf, _ = compute_match_confidence("Raye", "Where Is My Husband!", title, "SomeUploader")
        assert conf >= 0.85, title


# Vocals-only rips match title and duration perfectly, so only the words give
# them away, and uploaders cannot agree on how to spell those.
@pytest.mark.parametrize("variant", [
    "Acapella", "A Cappella", "Acappella", "A Capella", "Vocals Only", "Isolated Vocals",
])
def test_vocals_only_filename_demoted_for_plain_query(variant):
    conf_original, _ = score_track_against_filename(
        expected_artist="Adele",
        expected_title="Hello",
        filename=r"Adele\25\01 - Hello.flac",
    )
    conf_vocals, breakdown = score_track_against_filename(
        expected_artist="Adele",
        expected_title="Hello",
        filename=rf"Adele\25\01 - Hello ({variant}).flac",
    )
    assert conf_original > conf_vocals
    assert conf_vocals < 0.55


def test_acapella_query_keeps_acapella_candidate():
    assert query_requests_variant("Adele - Hello acapella")
    conf, _ = score_track_against_filename(
        expected_artist="Adele",
        expected_title="Hello (Acapella)",
        filename=r"Adele\Hello (Acapella).flac",
        query="Adele - Hello Acapella",
    )
    assert conf >= 0.7


# ---------------------------------------------------------------------------
# A subtitle one side leaves off (B8)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("expected,found", [
    ("Mary's Song (Oh My My My)", "Mary's Song"),
    ("Mary's Song", "Mary's Song (Oh My My My)"),
    ("Song 2 [Woo Hoo]", "Song 2"),
    ("Hey Jude (Remastered 2015)", "Hey Jude"),
    ("Enjoy the Silence (Album Version)", "Enjoy the Silence"),
])
def test_an_album_track_matches_without_its_subtitle(expected, found):
    from toolkit.matching import album_track_title_score, ALBUM_TRACK_SUBTITLE_SCORE

    assert album_track_title_score(expected, found) == ALBUM_TRACK_SUBTITLE_SCORE
    assert album_track_title_score(expected, expected) == 1.0  # the full title still wins


@pytest.mark.parametrize("expected,found", [
    ("Mary's Song", "Mary's Song (Live)"),
    ("Mary's Song (Live)", "Mary's Song"),
    ("Mary's Song", "Mary's Song (Radio Edit)"),
    ("Mary's Song", "Mary's Song (Devonshire Mix)"),
    ("Mary's Song", "Mary's Song (Single Version)"),
    ("Mary's Song", "Mary's Song (Mono)"),
    ("Another Brick in the Wall", "Another Brick in the Wall (Part 2)"),
    ("Mary's Song", "Mary's Song (Reprise)"),
])
def test_a_different_recording_is_not_a_subtitle(expected, found):
    from toolkit.matching import album_track_title_score

    assert album_track_title_score(expected, found) == 0.0
