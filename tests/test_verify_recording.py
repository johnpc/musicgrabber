"""
Unit tests for metadata.verify_recording and its live-detection helpers.

These are pure unit tests; every MusicBrainz/network call is monkeypatched so
the suite is fast and offline. They are NOT marked slow.

The fixtures here are the acceptance bar for Task F of the ISRC-anchored album
download plan (see docs/isrc-anchored-album-download.md, the cross-cutting
live-detection rules). The headline guarantee: the bare word "live" is never a
trigger on its own. "Live and Let Die", "Live Forever", "Livin' on a Prayer"
and the band "Live" are all studio music and MUST be kept.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _import_metadata_or_skip():
    try:
        from package_view import metadata
    except ModuleNotFoundError as exc:  # pragma: no cover - env guard
        pytest.skip(f"metadata module dependencies unavailable: {exc.name}")
    return metadata


@pytest.fixture
def metadata(monkeypatch):
    """Import metadata with MusicBrainz disambiguation lookups stubbed out so no
    test ever reaches the network. Individual tests can re-patch
    `_lookup_recording_disambiguation` to feed a specific MB disambiguation."""
    md = _import_metadata_or_skip()
    # Default: MB knows nothing extra (no disambiguation). Tests that want a
    # live disambiguation override this.
    monkeypatch.setattr(md, "_lookup_recording_disambiguation", lambda rec_id: None)
    return md


# Convenience builders -------------------------------------------------------

def _result(title, recording_id="rec-matched", artist="Some Artist"):
    """Mimic the dict shape `_lookup_acoustid` returns."""
    return {
        "title": title,
        "artist": artist,
        "album": None,
        "year": None,
        "recording_id": recording_id,
    }


# ---- positional live-annotation detector -----------------------------------
# This is the heart of correctness: the word "live" must only count as a
# version annotation when positional, never as a bare substring.

def test_title_word_live_and_let_die_not_an_annotation(metadata):
    assert metadata._title_has_live_annotation("Live and Let Die") is False


def test_title_word_live_forever_not_an_annotation(metadata):
    assert metadata._title_has_live_annotation("Live Forever") is False


def test_substring_livin_on_a_prayer_not_an_annotation(metadata):
    assert metadata._title_has_live_annotation("Livin' on a Prayer") is False


def test_alive_is_not_live(metadata):
    assert metadata._title_has_live_annotation("Alive") is False
    assert metadata._title_has_live_annotation("Stayin' Alive") is False


def test_bracketed_live_is_an_annotation(metadata):
    assert metadata._title_has_live_annotation("Hysteria (Live)") is True
    assert metadata._title_has_live_annotation("Hysteria [Live]") is True


def test_bracketed_live_from_is_an_annotation(metadata):
    assert metadata._title_has_live_annotation(
        "Where the Streets Have No Name (Live from Slane Castle)"
    ) is True


def test_trailing_dash_live_is_an_annotation(metadata):
    assert metadata._title_has_live_annotation("Hysteria - Live") is True
    assert metadata._title_has_live_annotation("Hysteria - Live at the Apollo") is True


def test_live_at_phrase_anywhere_is_an_annotation(metadata):
    assert metadata._title_has_live_annotation("Song Title Live at Wembley") is True


def test_unplugged_bracket_is_an_annotation(metadata):
    assert metadata._title_has_live_annotation("Come as You Are (Unplugged)") is True


# ---- disambiguation helper -------------------------------------------------

def test_disambiguation_live_word_boundary(metadata):
    assert metadata._disambiguation_is_live("live, 2001-06-23: Slane Castle") is True
    assert metadata._disambiguation_is_live("alive remaster") is False
    assert metadata._disambiguation_is_live("") is False
    assert metadata._disambiguation_is_live(None) is False


# ---- verify_recording: the mandatory fixture table -------------------------

def test_live_and_let_die_kept_single_flow(metadata):
    # Wings, studio track with "live" as a title word. No expected MBID.
    verdict = metadata.verify_recording(_result("Live and Let Die"))
    assert verdict != "reject_live"
    assert verdict == "ok"


def test_live_forever_kept_single_flow(metadata):
    verdict = metadata.verify_recording(_result("Live Forever"))
    assert verdict == "ok"


def test_livin_on_a_prayer_kept_single_flow(metadata):
    verdict = metadata.verify_recording(_result("Livin' on a Prayer"))
    assert verdict == "ok"


def test_artist_named_live_kept(metadata):
    # "Lightning Crashes" by the band Live. The artist name carries "live" but
    # the title does not, and we never inspect the artist for live-ness.
    verdict = metadata.verify_recording(
        _result("Lightning Crashes", artist="Live")
    )
    assert verdict == "ok"


def test_everything_zen_expected_mbid_match_is_ok(metadata):
    # Album flow: AcoustID matched exactly the recording we asked for.
    verdict = metadata.verify_recording(
        _result("Everything Zen", recording_id="bush-everything-zen"),
        expected_recording_mbid="bush-everything-zen",
    )
    assert verdict == "ok"


def test_streets_live_from_slane_rejected(metadata):
    # Album flow, different recording, bracketed live annotation -> reject_live.
    verdict = metadata.verify_recording(
        _result(
            "Where the Streets Have No Name (Live from Slane Castle)",
            recording_id="u2-streets-live",
        ),
        expected_recording_mbid="u2-streets-studio",
    )
    assert verdict == "reject_live"


def test_hysteria_live_rejected_single_flow(metadata):
    # Single flow, no expected MBID, bracketed live annotation -> reject_live.
    verdict = metadata.verify_recording(_result("Hysteria (Live)"))
    assert verdict == "reject_live"


def test_nirvana_unplugged_query_keeps_live(metadata):
    # The user explicitly asked for the unplugged take, so a live/unplugged
    # recording is exactly what they wanted. Never reject.
    verdict = metadata.verify_recording(
        _result("Something in the Way (Unplugged)"),
        query="nirvana unplugged",
    )
    assert verdict != "reject_live"
    assert verdict == "ok"


def test_query_requests_live_keeps_live_album_flow(metadata):
    # Same exemption applies on the album flow: a query asking for live wins.
    verdict = metadata.verify_recording(
        _result("Hysteria (Live)", recording_id="def-leppard-live"),
        expected_recording_mbid="def-leppard-studio",
        query="def leppard hysteria live",
    )
    assert verdict != "reject_live"


def test_different_non_live_recording_high_confidence_is_reject_wrong(metadata):
    # Album flow, different MBID, not live, confident -> reject_wrong.
    verdict = metadata.verify_recording(
        _result("Everything Zen", recording_id="some-cover-version"),
        expected_recording_mbid="bush-everything-zen",
        high_confidence=True,
    )
    assert verdict == "reject_wrong"


def test_different_non_live_recording_low_confidence_is_uncertain(metadata):
    # Same as above but the identification is not confident -> uncertain (keep).
    # A remaster/reissue is a different MBID but still fine, so we only reject on
    # a confident signal.
    verdict = metadata.verify_recording(
        _result("Everything Zen", recording_id="remaster-version"),
        expected_recording_mbid="bush-everything-zen",
        high_confidence=False,
    )
    assert verdict == "uncertain"


# ---- the critical false-positive guards ------------------------------------

def test_no_acoustid_match_is_uncertain(metadata):
    assert metadata.verify_recording(None) == "uncertain"
    assert metadata.verify_recording(
        None, expected_recording_mbid="anything"
    ) == "uncertain"


def test_mb_disambiguation_live_triggers_reject_single_flow(metadata, monkeypatch):
    # No title annotation, but MB says the recording is live. MB is authoritative.
    monkeypatch.setattr(
        metadata, "_lookup_recording_disambiguation",
        lambda rec_id: "live, 2001-06-23: Slane Castle",
    )
    verdict = metadata.verify_recording(_result("Where the Streets Have No Name"))
    assert verdict == "reject_live"


def test_mb_disambiguation_non_live_does_not_trigger(metadata, monkeypatch):
    monkeypatch.setattr(
        metadata, "_lookup_recording_disambiguation",
        lambda rec_id: "2014 remaster",
    )
    verdict = metadata.verify_recording(_result("Some Studio Song"))
    assert verdict == "ok"


def test_exact_mbid_match_never_inspects_live_annotation(metadata, monkeypatch):
    # Identity beats strings: even if the title looks live and MB says live, an
    # exact MBID match is the recording we wanted. (Defensive: this should not
    # even reach the live check.)
    monkeypatch.setattr(
        metadata, "_lookup_recording_disambiguation",
        lambda rec_id: "live at wherever",
    )
    verdict = metadata.verify_recording(
        _result("Hysteria (Live)", recording_id="wanted-this-exact-one"),
        expected_recording_mbid="wanted-this-exact-one",
    )
    assert verdict == "ok"


# ---------------------------------------------------------------------------
# Which recording a fingerprint is
#
# AcoustID ties one fingerprint to several recordings that score alike. These
# are the real recordings it returned on 2026-10-23 for the studio "So Real"
# off Jeff Buckley's Grace (a 283-second CD rip), in AcoustID's own order.
# ---------------------------------------------------------------------------

def _buckley(rec_id, length, *groups):
    return {
        "id": rec_id, "title": "So Real", "artists": [{"name": "Jeff Buckley"}],
        **({"duration": length} if length else {}),
        "releasegroups": [{"title": title, "type": "Album", "secondarytypes": list(kinds)}
                          for title, kinds in groups],
    }


SO_REAL = [
    _buckley("hamburg-1995", None, ("1995-02-22: Black Roses: Club Logo, Hamburg, Germany", ["Live"])),
    _buckley("grace-studio", 283.306, ("Grace", []), ("Elite Rock Collection", ["Compilation"])),
    _buckley("berkeley-1995", 278.0, ("1995-05-05: Sproul Plaza, Berkeley, CA, USA", ["Live"])),
    _buckley("sampler", 280.573, ("21 Sweet 90s Hits!", ["Compilation"])),
]


def _acoustid_answers(monkeypatch, recordings):
    from metadata import acoustid

    class Response:
        status_code = 200

        def json(self):
            return {"results": [{"score": 0.99, "recordings": recordings}]}

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(acoustid.httpx, "Client", Client)
    return acoustid


def test_a_fingerprint_tied_to_a_bootleg_is_the_studio_recording_it_also_matches(monkeypatch):
    """The first of equals used to win, which made the studio take a 1995 gig
    in Hamburg, and the file was binned as a live version."""
    acoustid = _acoustid_answers(monkeypatch, SO_REAL)

    assert acoustid._lookup_acoustid(283, "fp", "Jeff Buckley", "So Real")["recording_id"] == "grace-studio"


def test_a_recording_that_does_not_fit_the_files_length_loses_the_tie(monkeypatch):
    """Lover, You Should've Come Over: the 403-second file, not the 483-second
    Glastonbury set, whose length then failed the duration check. Even when the
    set has been put out more widely."""
    acoustid = _acoustid_answers(monkeypatch, [
        _buckley("glastonbury", 483.133, ("Festival highlights", []), ("Another one", []), ("And another", [])),
        _buckley("studio", 403.186, ("So Real: Songs From Jeff Buckley", ["Compilation"])),
    ])

    assert acoustid._lookup_acoustid(403, "fp", "Jeff Buckley", "So Real")["recording_id"] == "studio"


def test_a_tie_goes_to_the_most_widely_released_take_not_the_nearest_length(monkeypatch):
    """Blitzkrieg Bop off YouTube, 2026-10-23: three takes within a second of
    each other, and the live one off a Pukkelpop compilation was nearest by a
    quarter of one. The studio recording is on 95 release groups."""
    def ramones(rec_id, length, *groups):
        return {"id": rec_id, "title": "Blitzkrieg Bop", "artists": [{"name": "Ramones"}], "duration": length,
                "releasegroups": [{"title": t, "type": "Album", "secondarytypes": list(k)} for t, k in groups]}
    acoustid = _acoustid_answers(monkeypatch, [
        ramones("pukkelpop", 132.293, ("Pukkelpop: 30 Years", ["Compilation"]),
                ("You Don't Come Close", ["Live"]), ("Power Rock", ["Compilation"])),
        ramones("sampler", 132.373, ("NOW That's What I Call an Era", ["Compilation"])),
        ramones("studio", 133.12, ("Ramones", []), ("Greatest Hits", ["Compilation"]),
                ("Hey! Ho! Let's Go", ["Compilation"]), ("Loud, Fast Ramones", ["Compilation"])),
    ])

    assert acoustid._lookup_acoustid(132, "fp", "Ramones", "Blitzkrieg Bop")["recording_id"] == "studio"


def test_a_better_artist_and_title_match_still_beats_any_tie_break(monkeypatch):
    cover = {**_buckley("cover", 283.0, ("Grace", [])), "artists": [{"name": "Someone Else"}]}
    acoustid = _acoustid_answers(monkeypatch, [cover, SO_REAL[0]])

    assert acoustid._lookup_acoustid(283, "fp", "Jeff Buckley", "So Real")["recording_id"] == "hamburg-1995"


def test_a_tie_goes_to_a_studio_recording_before_a_nearer_live_one(monkeypatch):
    """A bootleg that reused the studio audio can match its length to the
    second. In a tie, calling it studio keeps the file; calling it live bins a
    good download, which is the mistake the live check promises never to make.
    A release only counts towards how widely a take is out if it is not live."""
    acoustid = _acoustid_answers(monkeypatch, [
        _buckley("gig", 283.0, ("1995-02-22: Black Roses: Club Logo, Hamburg, Germany", ["Live"])),
        _buckley("studio", 285.0, ("Grace", [])),
    ])

    assert acoustid._lookup_acoustid(283, "fp", "Jeff Buckley", "So Real")["recording_id"] == "studio"
