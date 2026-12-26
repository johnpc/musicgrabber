"""Regression guards for Amazon playlist scraping (GitLab issue #81).

Amazon playlists used to come back sorted alphabetically by artist, because the
collectors were sets and the result was run through sorted().  A playlist is a
running order, so these check the ordering survives, and that the explicit badge
stops gatecrashing the title while we're here.

Amazon's current JSON calls playlist rows ``VisualRowItemElement`` and names
their useful fields ``primaryText`` and ``secondaryText1``. The old generic
network collector did not know that, which is why it reported zero tracks even
while the response contained the whole list.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from platforms import amazonpl


def _ordered(seen):
    """Mirror the final ordering step in amazonpl.main()."""
    return [track for track, _ in sorted(seen.items(), key=lambda item: item[1])]


def test_explicit_badge_is_stripped_from_title():
    assert amazonpl._strip_explicit_badge("petal\nE") == "petal"
    assert amazonpl._strip_explicit_badge("Ain't In LA\n  E  ") == "Ain't In LA"
    assert amazonpl._strip_explicit_badge("Janice STFU\nEXPLICIT") == "Janice STFU"


def test_explicit_badge_stripping_leaves_real_titles_alone():
    # A title that merely ends in an E, or is one, keeps it.
    assert amazonpl._strip_explicit_badge("E85") == "E85"
    assert amazonpl._strip_explicit_badge("Vitamin E") == "Vitamin E"
    assert amazonpl._strip_explicit_badge("Ordinary") == "Ordinary"


def test_playlist_order_is_preserved_not_alphabetised():
    seen = {}
    amazonpl._merge_positioned(
        [(400.0, "Zara Larsson - Midnight Sun"), (480.0, "Alex Warren - Ordinary")],
        seen,
    )
    assert _ordered(seen) == ["Zara Larsson - Midnight Sun", "Alex Warren - Ordinary"]


def test_row_missed_on_the_first_pass_lands_in_its_proper_slot():
    # The virtualised list recycles rows, so the second crawl can turn up a
    # track the first one never saw.  It belongs where the page put it, not
    # tacked onto the end.
    seen = {}
    amazonpl._merge_positioned([(400.0, "first"), (560.0, "third")], seen)
    amazonpl._merge_positioned([(480.0, "second")], seen)
    assert _ordered(seen) == ["first", "second", "third"]


def test_repeated_sightings_keep_the_earliest_position():
    seen = {}
    amazonpl._merge_positioned([(400.0, "a"), (480.0, "b")], seen)
    amazonpl._merge_positioned([(2400.0, "a")], seen)
    assert seen["a"] == 400.0
    assert _ordered(seen) == ["a", "b"]


def test_a_row_at_the_very_top_is_not_lost_to_a_falsy_position():
    seen = {}
    amazonpl._merge_positioned([(80.0, "second"), (0.0, "first")], seen)
    assert _ordered(seen) == ["first", "second"]


# ---------------------------------------------------------------------------
# Amazon showHome JSON
# ---------------------------------------------------------------------------

def _network_row(index, title, artist):
    return {
        "interface": "Web.TemplatesInterface.v1_0.Touch.WidgetsInterface.VisualRowItemElement",
        "rowIndex": str(index),
        "primaryText": title,
        "secondaryText1": artist,
        "primaryLink": {"deeplink": f"/albums/album?trackAsin=track-{index}"},
    }


def test_current_show_home_rows_are_extracted_in_playlist_order():
    payload = {
        "methods": [{
            "header": {
                "interface": "Web.TemplatesInterface.v1_0.Touch.WidgetsInterface.TextElement",
                "text": "A Proper Playlist",
                "observer": {"storageGroup": "PLAYLIST_NAME"},
            },
            "items": [
                _network_row(2, "Second", "Artist B"),
                _network_row(1, "First", "Artist A"),
            ],
        }]
    }
    rows = {}
    names = []

    amazonpl._extract_from_payload(payload, rows, names)

    assert amazonpl._ordered_network_tracks(rows) == [
        "Artist A - First",
        "Artist B - Second",
    ]
    assert names == ["A Proper Playlist"]


def test_network_extractor_has_no_hundred_track_ceiling():
    payload = {"items": [
        _network_row(index, f"Track {index}", f"Artist {index}")
        for index in range(125, 0, -1)
    ]}
    rows = {}

    amazonpl._extract_from_payload(payload, rows)
    tracks = amazonpl._ordered_network_tracks(rows)

    assert len(tracks) == 125
    assert tracks[0] == "Artist 1 - Track 1"
    assert tracks[-1] == "Artist 125 - Track 125"


def test_repeated_network_tracks_keep_their_first_playlist_position():
    rows = {}
    amazonpl._extract_from_payload({"items": [
        _network_row(3, "Same Song", "Same Artist"),
        _network_row(1, "Same Song", "Same Artist"),
        _network_row(2, "Other Song", "Other Artist"),
    ]}, rows)

    assert len(rows) == 3
    assert amazonpl._ordered_network_tracks(rows) == [
        "Same Artist - Same Song",
        "Other Artist - Other Song",
    ]


def test_unrelated_json_objects_are_not_mistaken_for_tracks():
    payload = {
        "title": "Not a track",
        "artistName": "Nor an artist",
        "primaryText": "Still not a row",
        "secondaryText1": "Nope",
    }
    rows = {}

    amazonpl._extract_from_payload(payload, rows)

    assert rows == {}


# ---------------------------------------------------------------------------
# Featured-artist chips (backlog note from issue #81, fixed in v4.1.0)
# ---------------------------------------------------------------------------

def test_featured_artist_suffix_is_dropped_when_the_credit_repeats_it():
    """Amazon's own title for a collaboration carries the guest's name."""
    assert amazonpl._strip_featured_suffix(
        "Stateside + Zara Larsson", "PinkPantheress feat. Zara Larsson"
    ) == "Stateside"


def test_featured_artist_suffix_survives_when_it_is_part_of_the_song_name():
    """The whole reason this is not a bare regex."""
    assert amazonpl._strip_featured_suffix("Peaches + Cream", "112") == "Peaches + Cream"
    assert amazonpl._strip_featured_suffix("Ghosts + Guilt", "Nine Inch Nails") == "Ghosts + Guilt"


def test_featured_artist_suffix_leaves_ordinary_titles_alone():
    assert amazonpl._strip_featured_suffix("Boston", "STELLA LEFTY") == "Boston"
    assert amazonpl._strip_featured_suffix("Dai Dai", "Shakira & Burna Boy") == "Dai Dai"


def test_featured_artist_suffix_ignores_a_dangling_plus():
    assert amazonpl._strip_featured_suffix("Something + ", "Someone") == "Something + "
    assert amazonpl._strip_featured_suffix(" + Someone", "Someone") == " + Someone"


def test_an_empty_scrape_says_what_amazon_served():
    class Page:
        url = "https://music.amazon.co.uk/"

        def title(self):
            return "Amazon Music"

        def evaluate(self, _js):
            return "Sorry,\n  this playlist is no longer available"

    saw = amazonpl._describe_page(Page(), ["200, 0 rows"])

    assert "address https://music.amazon.co.uk/" in saw
    assert 'title "Amazon Music"' in saw
    assert "playlist data request: 200, 0 rows" in saw
    assert "Sorry, this playlist is no longer available" in saw


def test_describing_a_page_that_has_gone_away_does_not_raise():
    class Page:
        @property
        def url(self):
            raise RuntimeError("target closed")

        def title(self):
            raise RuntimeError("target closed")

        def evaluate(self, _js):
            raise RuntimeError("target closed")

    saw = amazonpl._describe_page(Page(), [])

    assert "address unknown" in saw and "playlist data request: never made" in saw


# --- The 2026 layout: playlistDetail over GraphQL -----------------------------

def _artist(name, role="PRIMARY"):
    return {"role": role, "node": {"name": name}}


def _edge(position, title, artists, short=None):
    return {
        "cursor": f"{position}:0a1b2c3d",
        "node": {
            "title": title,
            "shortTitle": short or title,
            "contributingArtists": {"edges": artists},
        },
    }


def _detail(edges, has_next=False, end_cursor=None, name="Chilled Hits"):
    return {
        # Signed-out visitors always get these; the tracks arrive regardless.
        "errors": [{"message": "Anonymous access denied", "path": ["playlist", "collaborators"]}],
        "data": {"playlist": {"title": name, "trackCount": 230, "tracks": {
            "edges": edges,
            "pageInfo": {"hasNextPage": has_next, "endCursor": end_cursor},
        }}},
    }


def test_gql_credit_words_artists_as_the_old_layout_did():
    assert amazonpl._gql_credit([_artist("Hozier")]) == "Hozier"
    assert amazonpl._gql_credit([_artist("Zach Bryan"), _artist("Lana Del Rey")]) == "Zach Bryan & Lana Del Rey"
    assert amazonpl._gql_credit(
        [_artist("KAROL G"), _artist("Judeline"), _artist("rusowsky")]
    ) == "KAROL G, Judeline & rusowsky"
    assert amazonpl._gql_credit(
        [_artist("PinkPantheress"), _artist("Zara Larsson", "FEATURED")]
    ) == "PinkPantheress feat. Zara Larsson"
    assert amazonpl._gql_credit([_artist("Doechii", "FEATURED")]) == "Doechii"
    assert amazonpl._gql_credit([]) == ""
    assert amazonpl._gql_credit(None) == ""


def test_gql_page_reads_tracks_name_and_where_to_carry_on():
    rows, names = {}, []
    more, cursor = amazonpl._extract_gql_page(_detail([
        _edge(0, "Babydoll", [_artist("Jamie Miller")]),
        _edge(1, "Genesis. [Explicit]", [_artist("RAYE")], short="Genesis."),
        _edge(2, "So Good [feat. Kendrick Lamar]",
              [_artist("Jhené Aiko"), _artist("Kendrick Lamar", "FEATURED")], short="So Good"),
    ], has_next=True, end_cursor="2:0a1b2c3d"), rows, names)

    assert (more, cursor) == (True, "2:0a1b2c3d")
    assert names == ["Chilled Hits"]
    assert amazonpl._ordered_network_tracks(rows) == [
        "Jamie Miller - Babydoll",
        "RAYE - Genesis.",
        "Jhené Aiko feat. Kendrick Lamar - So Good [feat. Kendrick Lamar]",
    ]


def test_gql_page_keeps_the_full_title_so_both_layouts_agree():
    rows = {}
    amazonpl._extract_gql_page(_detail([
        _edge(0, "What if I miss you? (Live in the Studio)", [_artist("Janine Berdin")],
              short="What if I miss you? (Live)"),
    ]), rows)

    assert rows == {0: "Janine Berdin - What if I miss you? (Live in the Studio)"}


def test_gql_pages_are_placed_by_cursor_whatever_order_they_arrive_in():
    rows = {}
    amazonpl._extract_gql_page(_detail([_edge(100, "Mayday", [_artist("Three Days Grace")])]), rows)
    more, cursor = amazonpl._extract_gql_page(
        _detail([_edge(0, "Lose Control", [_artist("Teddy Swims")])]), rows
    )

    assert (more, cursor) == (False, None)
    assert amazonpl._ordered_network_tracks(rows) == [
        "Teddy Swims - Lose Control", "Three Days Grace - Mayday",
    ]


def test_gql_page_shrugs_at_anything_that_is_not_a_playlist():
    for payload in ({}, {"data": None}, {"data": {"playlist": None}}, {"data": {"playlist": {"tracks": {"edges": None}}}}, [], None):
        rows = {}
        assert amazonpl._extract_gql_page(payload, rows) == (False, None)
        assert rows == {}


def test_gql_page_skips_a_track_with_no_artist_or_no_position():
    rows = {}
    amazonpl._extract_gql_page(_detail([
        _edge(0, "Nameless", []),
        {"cursor": "nonsense", "node": {"title": "Lost", "contributingArtists": {"edges": [_artist("Someone")]}}},
        _edge(1, "Found", [_artist("Someone")]),
    ]), rows)

    assert rows == {1: "Someone - Found"}


def test_the_gql_address_is_amazons_and_nobody_elses():
    assert amazonpl.GQL_URL.match("https://gql.music.amazon.com/")
    assert amazonpl.GQL_URL.match("https://gql.music.amazon.co.uk/")
    assert not amazonpl.GQL_URL.match("https://gql.music.amazon.com.example.org/")
    assert not amazonpl.GQL_URL.match("https://example.org/?u=https://gql.music.amazon.com/")
