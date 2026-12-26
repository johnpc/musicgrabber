"""UK Official Charts importer: links, parsing, capitals, and refusing album charts.

The markup is cut from the real pages (November 2026), keeping the bits the
parser reads: the "New" badge, the <wbr> inside a long artist credit, an album
chart's /albums/ links, and the film chart's entries with no artist at all.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from fastapi import HTTPException

oc = pytest.importorskip("platforms.officialcharts")


def _entry(href, title, artist, new=False):
    badge = ('<span class="movement-icon text-brand-pink new text-xs" title="New entry">New</span><!---->'
             if new else '<!----><span class="movement-icon"></span>')
    return (
        f'<div class="description block"><p><a href="{href}" class="chart-name font-bold inline-block">'
        f'{badge}<span>{title}</span></a><br><a href="/artist/1/x/" class="chart-artist text-lg inline-block">'
        f'<span>{artist}</span></a></p></div>'
    )


SINGLES = (
    '<h1>Official Singles Chart Top 40</h1>'
    + _entry("/songs/jamie-miller-babydoll/", "BABYDOLL", "JAMIE MILLER")
    + _entry("/songs/huntrx-golden/", "GOLDEN", "HUNTR/<wbr>X/<wbr>EJAE/<wbr>AUDREY NUNA/<wbr>REI", new=True)
    + _entry("/songs/guns-n-roses-sweet-child-o-mine/", "SWEET CHILD O&#39; MINE", "GUNS N&#39; ROSES")
    + _entry("/songs/cloonee-x/", "LOCATION", "CLOONEE &amp; PROSPA FT TRISTAN")
)

ALBUMS = '<h1>Official Albums Chart Top 100</h1>' + _entry(
    "/albums/my-chemical-romance-the-black-parade/", "THE BLACK PARADE", "MY CHEMICAL ROMANCE")

FILMS = ('<h1>Official Film Chart</h1>'
         '<p><a href="/videos/some-film/" class="chart-name font-bold inline-block"><span>SOME FILM</span></a></p>')


@pytest.mark.parametrize("url", [
    "https://www.officialcharts.com/charts/uk-top-40-singles-chart/",
    "https://officialcharts.com/charts/singles-chart/",
    "https://www.officialcharts.com/charts/end-of-year-singles-chart/",
    "https://www.officialcharts.com/charts/singles-chart/20261023/7501/",
])
def test_chart_links_are_recognised(url):
    import platforms
    assert platforms.detect_playlist(url) == ("officialcharts", url)


@pytest.mark.parametrize("url", [
    "https://www.officialcharts.com/charts/",
    "https://www.officialcharts.com/songs/jamie-miller-babydoll/",
    "https://www.officialcharts.com.evil.example/charts/singles-chart/",
])
def test_other_pages_are_not_charts(url):
    assert oc._match_playlist(url) is None


def test_song_chart_reads_in_order_with_tidy_names():
    songs, others = oc.parse_chart(SINGLES)
    assert others == 0
    assert songs == [
        ("Jamie Miller", "Babydoll"),
        ("Huntr/X/Ejae/Audrey Nuna/Rei", "Golden"),
        ("Guns N' Roses", "Sweet Child O' Mine"),
        ("Cloonee & Prospa ft Tristan", "Location"),
    ]


@pytest.mark.parametrize("text,expected", [
    ("DON'T STOP ME NOW", "Don't Stop Me Now"),
    ("DJ FRESH", "DJ Fresh"),
    ("BTS", "BTS"),
    ("MY WAY", "My Way"),
    ("Already Mixed Case", "Already Mixed Case"),
    ("ÉTÉ", "Été"),
])
def test_tidy_case(text, expected):
    assert oc.tidy_case(text) == expected


@pytest.mark.parametrize("page,kind", [(ALBUMS, "Albums"), (FILMS, "Film")])
def test_album_and_film_charts_are_turned_away_with_the_reason(monkeypatch, page, kind):
    monkeypatch.setattr(oc, "_load_page", lambda url: page)
    with pytest.raises(HTTPException) as exc:
        oc.fetch_chart("https://www.officialcharts.com/charts/albums-chart/")
    assert exc.value.status_code == 422
    assert kind in exc.value.detail and "not songs" in exc.value.detail


def test_read_playlist_names_the_chart_and_dates_a_past_week(monkeypatch):
    monkeypatch.setattr(oc, "_load_page", lambda url: SINGLES)
    tracks, name, warning, video_ids, partial = oc._read_playlist(
        "https://www.officialcharts.com/charts/singles-chart/20261023/7501/", None)
    assert name == "Official Singles Chart Top 40 2026-10-23"
    assert tracks[0] == ("Jamie Miller", "Babydoll")
    assert warning is None and video_ids == [None] * 4
    assert partial is False
