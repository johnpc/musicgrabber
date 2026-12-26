"""An Amazon Music link has to be on one of Amazon's own storefronts.

This server's own browser opens these, so "music.amazon." followed by anything
used to mean music.amazon.attacker.com was an Amazon link.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from platforms import amazon

REAL = [
    "https://music.amazon.com/playlists/B0XYZ12345",
    "https://music.amazon.co.uk/user-playlists/abc123def",
    "https://music.amazon.de/playlists/B0XYZ12345",
    "https://music.amazon.co.jp/user-playlists/abc",
    "https://music.amazon.com.au/playlists/B0XYZ12345",
]
LOOKALIKES = [
    "https://music.amazon.attacker.com/playlists/B0XYZ12345",
    "https://music.amazon.co.uk.evil.example/playlists/B0XYZ12345",
    "https://music.amazon.xyz/user-playlists/abc",
    "https://music.amazon.com@evil.example/playlists/B0XYZ12345",
    "https://music.amazon.com.evil.example/playlists/B0XYZ12345",
    "file:///etc/passwd#https://music.amazon.com/playlists/x",
]


@pytest.mark.parametrize("url", REAL)
def test_amazon_storefronts_are_recognised(url):
    assert amazon._match_playlist(url)


@pytest.mark.parametrize("url", LOOKALIKES)
def test_lookalikes_are_not_amazon(url):
    assert amazon._match_playlist(url) is None
    assert amazon._ALBUM_RE.match(url.replace("/playlists/", "/albums/").replace("/user-playlists/", "/albums/")) is None


@pytest.mark.parametrize("url", ["https://music.amazon.co.uk/albums/B0ABCDEFGH", "https://music.amazon.de/albums/B0ABCDEFGH?ref=x"])
def test_album_links_on_real_storefronts_still_work(url):
    assert amazon._ALBUM_RE.match(url)
