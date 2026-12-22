"""Ranking a search typed as a person types it: no dash, no accents, and the version in plain words."""

import pytest

from toolkit.scoring import score_search_result


def _best(query, *results):
    """The winner among (artist, title) pairs, each scored as every source scores its own."""
    return max(results, key=lambda r: score_search_result(r[1], r[0], query, 240))


@pytest.mark.parametrize("query, best, others", [(q, b, o) for q, b, *o in [
    ("Beyonce Halo", ("Beyonc\u00e9", "Halo"), ("Filipe Labre, Beyonce, Bogart", "Halo (Remix)")),
    ("Bjork Army of Me", ("Bj\u00f6rk", "Army of Me"), ("Helmet", "Army of Me")),
    ("DEL\u00c1 Dreamscape", ("DEL\u00c1", "Dreamscape"), ("Glenn DeLaune", "Dreamscape")),
    ("dela dreamscape", ("DEL\u00c1", "Dreamscape"), ("Glenn DeLaune", "Dreamscape")),
    ("Adele Hello", ("Adele", "Hello"), ("Official Hello Covers", "Hello")),
    ("Kevin MacLeod Monkeys Spinning Monkeys", ("Kevin MacLeod", "Monkeys Spinning Monkeys"),
     ("Official Sound Studio", "Monkeys Spinning Monkeys")),
    ("Foo Fighters Everlong acoustic", ("Foo Fighters", "Everlong (Acoustic Version)"), ("Foo Fighters", "Everlong"),
     ("Foo Fighters", "Everlong (Live)")),
    ("Nirvana Where Did You Sleep Last Night live", ("Nirvana", "Where Did You Sleep Last Night (Live)"),
     ("Nirvana", "Where Did You Sleep Last Night (Solo Acoustic Demo)"), ("Nirvana", "Where Did You Sleep Last Night")),
    ("Foo Fighters Everlong", ("Foo Fighters", "Everlong"), ("Foo Fighters", "Everlong (Acoustic Version)"),
     ("Foo Fighters", "Everlong (Live)")),
    ("oasis live forever", ("Oasis", "Live Forever"), ("Oasis", "Live Forever (Demo)")),
]])
def test_the_one_they_meant_comes_first(query, best, others):
    assert _best(query, *others, best) == best


@pytest.mark.parametrize("cover", [
    ("8-Bit Arcade", "Truth or Dare (8-Bit Tyla Emulation)"),
    ("Party Tyme", "Truth or Dare (made popular by Tyla) [backing version]"),
])
@pytest.mark.parametrize("query", ["Tyla - Truth or Dare", "tyla truth or dare"])
def test_naming_the_artist_in_brackets_earns_a_cover_nothing(query, cover):
    assert _best(query, cover, ("Tyla", "Truth or Dare")) == ("Tyla", "Truth or Dare")


@pytest.mark.parametrize("channel", ["Kendrick Lamar - Official", "KendrickLamarVEVO"])
def test_the_artists_own_official_channel_still_counts(channel):
    assert score_search_result("tv off", channel, "Kendrick Lamar tv off", 220) > \
        score_search_result("tv off", channel.replace("Official", "").replace("VEVO", ""), "Kendrick Lamar tv off", 220)
