import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
import pytest


@pytest.fixture(autouse=True)
def unavailable_backup(monkeypatch):
    """Ordinary unit tests never ask a real standby service."""
    from toolkit import monochrome_relay
    monkeypatch.setattr(monochrome_relay, "find_track", lambda *a: None)
    monkeypatch.setattr(monochrome_relay, "resolve_stream_url", lambda *a: None)
    monkeypatch.setattr(monochrome_relay, "search_tracks", lambda *a: [])
    monkeypatch.setattr(monochrome_relay, "health", lambda: (False, "backup unavailable"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# download_leg_healthy
# ---------------------------------------------------------------------------

def test_download_leg_health_is_the_tracks_api(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr(monochrome, "monochrome_enabled", lambda: True)  # off: not probed at all
    monkeypatch.setattr("toolkit.monochrome_tracks.health", lambda: (False, "tracks API unreachable"))
    ok, detail = monochrome.download_leg_healthy()
    assert not ok
    assert "tracks API unreachable" in detail and "backup unavailable" in detail
    monkeypatch.setattr("toolkit.monochrome_tracks.health", lambda: (True, "answering"))
    assert monochrome.download_leg_healthy() == (True, "answering")


# ---------------------------------------------------------------------------
# Stream ladder: tracks API, then an Apple ISRC rescue
# ---------------------------------------------------------------------------

def test_preview_uses_the_tracks_api(monkeypatch):
    from sources import monochrome
    calls = []
    monkeypatch.setattr(
        "toolkit.monochrome_tracks.resolve_stream_url",
        lambda isrc, artist, title: calls.append((isrc, artist, title)) or "https://tracks.test/track/1",
    )
    url = monochrome.get_monochrome_preview_url(
        "monochrome://123?isrc=GBAYE9200070&quality=LOSSLESS&src=apple",
        artist_hint="Radiohead", title_hint="Creep",
    )
    assert url == "https://tracks.test/track/1"
    assert calls == [("GBAYE9200070", "Radiohead", "Creep")]


def test_bare_isrc_preview_has_nothing_to_search_by(monkeypatch):
    """The tracks API can only search by name, so an ISRC with no title cannot use it."""
    from sources import monochrome
    monkeypatch.setattr(
        "toolkit.monochrome_tracks.resolve_stream_url",
        lambda *a: (_ for _ in ()).throw(AssertionError("tracks API needs a title")),
    )
    monkeypatch.setattr(monochrome, "_apple_isrc_rescue", lambda *a: "")
    with pytest.raises(RuntimeError, match="no stream available"):
        monochrome.get_monochrome_preview_url("GBAYE9200070")


def test_preview_rescues_isrc_with_artist_and_title(monkeypatch):
    from sources import monochrome
    tracks_calls = []
    def fake_tracks(isrc, artist, title):
        tracks_calls.append(isrc)
        return "https://tracks.test/track/2" if isrc == "GBNEW2500001" else None
    monkeypatch.setattr("toolkit.monochrome_tracks.resolve_stream_url", fake_tracks)
    monkeypatch.setattr(monochrome, "_apple_isrc_rescue", lambda *a: "GBNEW2500001")
    url = monochrome.get_monochrome_preview_url(
        "monochrome://123?isrc=GBOLD2500001&quality=LOSSLESS&src=apple",
        artist_hint="Artist", title_hint="Track",
    )
    assert url == "https://tracks.test/track/2"
    assert tracks_calls == ["GBOLD2500001", "GBNEW2500001"]


def test_download_fails_cleanly_when_the_tracks_api_has_nothing(monkeypatch, tmp_path):
    from sources import monochrome
    monkeypatch.setattr("toolkit.monochrome_tracks.resolve_stream_url", lambda *a: None)
    monkeypatch.setattr(monochrome, "_apple_isrc_rescue", lambda *a: "")
    output = tmp_path / "track.flac"
    with pytest.raises(RuntimeError, match="no stream available"):
        monochrome.download_monochrome_track(
            "monochrome://not-tidal?isrc=GBAYE9200070&quality=LOSSLESS", output,
            artist_hint="Radiohead", title_hint="Creep",
        )
    assert not output.exists()


def test_tracks_api_outage_is_reported_not_raised_mid_ladder(monkeypatch):
    """An outage is recorded in the trace and the ladder carries on to its end."""
    from sources import monochrome
    monkeypatch.setattr(
        "toolkit.monochrome_tracks.resolve_stream_url",
        lambda *a: (_ for _ in ()).throw(httpx.ConnectError("tracks API down")),
    )
    monkeypatch.setattr(monochrome, "_apple_isrc_rescue", lambda *a: "")
    trace = []
    with pytest.raises(RuntimeError, match="no stream available"):
        monochrome._resolve_monochrome_stream_url(
            "monochrome://123?isrc=GBAYE9200070&quality=LOSSLESS",
            artist_hint="Radiohead", title_hint="Creep", trace=trace,
        )
    assert trace[0]["leg"] == "Monochrome tracks API"
    assert trace[0]["ok"] is False
    assert "ConnectError" in trace[0]["detail"]


# ---------------------------------------------------------------------------
# Tracks API search leg (tops up a light Apple page, or stands in for Apple)
# ---------------------------------------------------------------------------

def _make_tracks_item(track_id="155142501534011392", isrc="USQX91300108",
                      title="Get Lucky (feat. Pharrell Williams and Nile Rodgers)",
                      artists=("Daft Punk", "Pharrell Williams", "Nile Rodgers"),
                      playable=True):
    """A minimal tracks API /search/tracks item, shaped like the real API."""
    return {
        "id": track_id,
        "trackId": track_id,
        "isrc": isrc,
        "title": title,
        "artistNames": list(artists),
        "artwork": "https://tracks.test/proxy/mi/cover.jpg",
        "duration": 369000,
        "playable": playable,
    }


def test_tracks_search_leg_maps_items(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr("toolkit.monochrome_tracks.search_tracks", lambda q, limit: [_make_tracks_item()])

    results = monochrome._tracks_search_leg("daft punk get lucky", 5)

    assert len(results) == 1
    r = results[0]
    assert r["source"] == "monochrome"
    assert r["quality"] == "FLAC"
    assert r["channel"] == "Daft Punk"         # the lead artist; features are in the title
    assert r["title"].startswith("Get Lucky")
    assert r["duration"] == "6:09"
    assert r["thumbnail"] == "https://tracks.test/proxy/mi/cover.jpg"
    assert r["source_url"].startswith("monochrome://155142501534011392?")
    assert "isrc=USQX91300108" in r["source_url"]
    assert "src=tracks" in r["source_url"]
    assert "via=tracks-api" in r["score_breakdown"]


def test_tracks_search_leg_skips_junk_and_unplayable(monkeypatch):
    from sources import monochrome
    items = [
        _make_tracks_item(track_id="1", isrc="", title="No ISRC"),
        _make_tracks_item(track_id="2", playable=False, title="Not playable"),
        _make_tracks_item(track_id="", isrc="GBABC1234560", title="No id"),
        _make_tracks_item(track_id="3", isrc="GBABC1234567", title="Good"),
    ]
    monkeypatch.setattr("toolkit.monochrome_tracks.search_tracks", lambda q, limit: items)

    results = monochrome._tracks_search_leg("x", 5)

    assert [r["title"] for r in results] == ["Good"]


def test_tracks_search_leg_dedupes_by_isrc(monkeypatch):
    from sources import monochrome
    items = [
        _make_tracks_item(track_id="10", title="Get Lucky"),
        _make_tracks_item(track_id="11", title="Get Lucky (another release)"),
    ]
    monkeypatch.setattr("toolkit.monochrome_tracks.search_tracks", lambda q, limit: items)

    assert len(monochrome._tracks_search_leg("x", 5)) == 1


def test_tracks_search_leg_shrugs_off_an_outage(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr(
        "toolkit.monochrome_tracks.search_tracks",
        lambda *a: (_ for _ in ()).throw(httpx.ConnectError("down")),
    )
    assert monochrome._tracks_search_leg("x", 5) == []


def test_search_monochrome_uses_plain_search_when_structured_results_are_empty(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr(monochrome, "_apple_search_leg", lambda q, limit: [])
    monkeypatch.setattr("toolkit.monochrome_tracks.search_tracks", lambda q, limit: [_make_tracks_item()])

    results = monochrome.search_monochrome("daft punk get lucky", 5)

    assert results
    assert results[0]["title"].startswith("Get Lucky")
    assert "via=tracks-api" in results[0]["score_breakdown"]


# ---------------------------------------------------------------------------
# Apple ISRC leg (v2.9.4): search and rescue
# ---------------------------------------------------------------------------

def _make_apple_song(track_id="62847142", isrc="GB28K1100036", title="Titanium (feat. Sia)",
                     artist="David Guetta", album="Nothing but the Beat", duration=245, explicit=None,
                     preview=None):
    """One song as toolkit.apple_catalogue hands it over."""
    return {"id": track_id, "isrc": isrc, "title": title, "artist": artist, "album": album,
            "duration": duration, "explicit": explicit, "preview": preview, "cover": "https://img.test/cover.jpg"}


def test_isrc_valid():
    from sources import monochrome
    assert monochrome._isrc_valid("GB28K1100036")
    assert monochrome._isrc_valid("usum71703861")     # case-insensitive
    assert not monochrome._isrc_valid("QT&JC2622262") # Tidal's finest ampersand
    assert not monochrome._isrc_valid("QTJC2622262")  # eleven characters
    assert not monochrome._isrc_valid("")
    assert not monochrome._isrc_valid("GB28K110003X") # designation must be digits


@pytest.mark.parametrize("quality, winner, tier", [
    ("LOSSLESS", "monochrome", 5), ("AAC 320kbps", "jiosaavn", 4), ("MP3 320kbps", "jiosaavn", 4),
])
def test_monochrome_flac_outranks_jiosaavn_and_its_backup_does_not(monkeypatch, quality, winner, tier):
    """The FLAC is genuinely lossless again (lossless check, 2026-12-14); the relay is still 320."""
    from sources import monochrome, jiosaavn
    from ingest.acquisition import rank_automatic_candidates
    from search.engine import quality_tier_of_result

    item = _make_apple_song(isrc="GBAYE9200070", artist="Radiohead", title="Creep", duration=238)
    track = _make_tracks_item(isrc="GBAYE9200070", title="Creep", artists=("Radiohead",))
    track["duration"] = 238000
    track["_quality"] = quality
    monkeypatch.setattr(monochrome, "monochrome_enabled", lambda: True)
    monkeypatch.setattr(monochrome.apple_catalogue, "search_songs", lambda *a: [item])
    monkeypatch.setattr(monochrome, "_tracks_isrc_lookup", lambda *a, **kw: (track, False))
    monkeypatch.setattr("toolkit.monochrome_tracks.search_tracks", lambda *a: [track])
    monkeypatch.setattr(jiosaavn, "_api", lambda *a, **kw: {"results": [{
        "id": "creep", "title": "Creep", "more_info": {
            "duration": "238", "artistMap": {"primary_artists": [{"name": "Radiohead"}]},
        },
    }]})
    monkeypatch.setattr(jiosaavn, "_stream_url", lambda *a: ("https://aac.saavncdn.com/creep.mp4", 320))
    js, = jiosaavn.search_jiosaavn("Radiohead - Creep", 1)
    mono_picks = [monochrome._apple_search_leg("Radiohead - Creep", 1)[0],
                  monochrome._tracks_search_leg("Radiohead - Creep", 1)[0],
                  monochrome.resolve_by_isrc("GBAYE9200070", "Radiohead", "Creep")]

    for mono in mono_picks:
        assert (mono["relevance_score"] > js["relevance_score"]) == (winner == "monochrome")
        assert quality_tier_of_result(mono) == tier
        ranked, rejected = rank_automatic_candidates([mono, js], "Radiohead", "Creep")
        assert not rejected
        assert ranked[0]["source"] == winner


def test_apple_search_leg_verifies_against_the_tracks_api(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr(monochrome.apple_catalogue, "search_songs",
                        lambda q, limit: [
                            _make_apple_song(),
                            _make_apple_song(track_id="2", isrc="GB28K1100170", title="Titanium (Radio Edit)"),
                            _make_apple_song(track_id="3", isrc="GB28K1100999", title="Titanium (not stocked)"),
                        ])
    asked = []

    def fake_lookup(isrc, artist, title, **kw):
        asked.append((isrc, artist, title))
        if isrc in ("GB28K1100036", "GB28K1100170"):
            return {"trackId": "1", "isrc": isrc}, False
        return None, False  # clean miss: the tracks API does not stock it
    monkeypatch.setattr(monochrome, "_tracks_isrc_lookup", fake_lookup)

    results = monochrome._apple_search_leg("david guetta titanium", 5)

    assert len(results) == 2  # the clean miss was dropped
    assert {r["quality"] for r in results} == {"FLAC"}
    assert all("src=apple" in r["source_url"] for r in results)
    assert all(r["source"] == "monochrome" for r in results)
    assert all(any("via=apple-isrc" in b for b in r["score_breakdown"]) for r in results)
    assert not any("unverified" in b for r in results for b in r["score_breakdown"])
    # Asked by Apple's own artist and title, since the tracks API only searches by name.
    assert ("GB28K1100036", "David Guetta", "Titanium (feat. Sia)") in asked


def test_apple_search_leg_keeps_unverified_when_the_tracks_api_is_down(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr(monochrome.apple_catalogue, "search_songs",
                        lambda q, limit: [_make_apple_song()])
    monkeypatch.setattr(monochrome, "_tracks_isrc_lookup", lambda isrc, artist, title, **kw: (None, True))

    results = monochrome._apple_search_leg("david guetta titanium", 5)

    assert len(results) == 1
    assert results[0]["quality"] == "MP3 320kbps"
    assert any("unverified" in b for b in results[0]["score_breakdown"])


def test_apple_search_leg_skips_junk_isrcs(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr(monochrome.apple_catalogue, "search_songs",
                        lambda q, limit: [
                            _make_apple_song(isrc="QT&JC2622262", title="Junk ISRC"),
                            _make_apple_song(isrc=""),
                        ])
    monkeypatch.setattr(monochrome, "_tracks_isrc_lookup",
                        lambda isrc, artist, title, **kw: ({"trackId": "1", "isrc": isrc}, False))

    assert monochrome._apple_search_leg("whatever", 5) == []


def test_apple_isrc_rescue_prefers_studio_version(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr(monochrome.apple_catalogue, "search_songs",
                        lambda q, limit: [
                            _make_apple_song(isrc="GBCEE0300050", title="Titanium (Live At Wembley)"),
                            _make_apple_song(isrc="GB28K1100036", title="Titanium (feat. Sia)"),
                        ])

    rescued = monochrome._apple_isrc_rescue("David Guetta", "Titanium", "QT&JC2622262")

    assert rescued == "GB28K1100036"


@pytest.mark.parametrize("title, version", [
    ("Creep", ""), ("Creep (Live)", "Live"), ("Titanium (feat. Sia)", ""), ("Glue [Remix]", "Remix"),
    ("Wonderwall - Live at Knebworth", "Live at Knebworth"), ("Re-Rewind", ""), ("Song (with Live Band)", ""),
])
def test_the_version_is_read_out_of_the_title(title, version):
    from sources import monochrome
    assert monochrome._title_version(title) == version


def test_apple_isrc_rescue_returns_empty_on_weak_match(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr(monochrome.apple_catalogue, "search_songs",
                        lambda q, limit: [
                            _make_apple_song(isrc="FRXXX9900001", title="Entirely Different Song",
                                              artist="Someone Else"),
                        ])

    assert monochrome._apple_isrc_rescue("David Guetta", "Titanium", "") == ""


def test_apple_isrc_rescue_no_hints_no_network(monkeypatch):
    from sources import monochrome

    def boom(*a, **k):
        raise AssertionError("should not search Apple without hints")
    monkeypatch.setattr(monochrome.apple_catalogue, "search_songs", boom)

    assert monochrome._apple_isrc_rescue("", "", "QT&JC2622262") == ""


def test_search_monochrome_skips_the_tracks_leg_when_apple_delivers(monkeypatch):
    from sources import monochrome
    fake_results = [
        {"relevance_score": 100 - i, "source_url": f"monochrome://x{i}?isrc=GBABC123456{i}&src=apple"}
        for i in range(5)
    ]
    monkeypatch.setattr(monochrome, "_apple_search_leg", lambda q, limit: fake_results)

    def boom(*a, **k):
        raise AssertionError("tracks leg should not run when Apple fills the limit")
    monkeypatch.setattr(monochrome, "_tracks_search_leg", boom)

    results = monochrome.search_monochrome("query", 5)
    assert len(results) == 5


def test_search_monochrome_tops_up_from_the_tracks_api_and_dedupes(monkeypatch):
    from sources import monochrome
    apple = [{"relevance_score": 90, "source_url": "monochrome://1?isrc=GB28K1100036&src=apple"}]
    tracks = [
        {"relevance_score": 80, "source_url": "monochrome://2?isrc=GB28K1100036&src=tracks"},  # dupe
        {"relevance_score": 70, "source_url": "monochrome://3?isrc=USUM71703861&src=tracks"},
    ]
    monkeypatch.setattr(monochrome, "_apple_search_leg", lambda q, limit: apple)
    monkeypatch.setattr(monochrome, "_tracks_search_leg", lambda q, limit: tracks)

    results = monochrome.search_monochrome("query", 5)

    assert len(results) == 2
    assert results[0]["source_url"].startswith("monochrome://1")
    assert results[1]["source_url"].startswith("monochrome://3")


def test_a_recording_stocked_under_another_isrc_keeps_its_flac(monkeypatch):
    """Apple's Starburster is GBBKS2400090, Monochrome's GBBKS2400079: ask for theirs."""
    from sources import monochrome
    monkeypatch.setattr(monochrome.apple_catalogue, "search_songs", lambda *a: [
        _make_apple_song(isrc="GBBKS2400090"), _make_apple_song(isrc="GBBKS2400091")])
    monkeypatch.setattr(monochrome, "_tracks_isrc_lookup",
                        lambda *a, **kw: ({"trackId": "1", "isrc": "GBBKS2400079"}, False))

    only, = monochrome._apple_search_leg("Fontaines D.C. - Starburster", 5)

    assert only["quality"] == "FLAC"
    assert "isrc=GBBKS2400079" in only["source_url"]


def test_a_lossy_page_still_asks_monochrome_for_the_flac(monkeypatch):
    from sources import monochrome

    def result(isrc, quality, score):
        return monochrome._build_monochrome_result("1", isrc, quality, "apple", "Creep", "Radiohead", 238, "", score, [])
    monkeypatch.setattr(monochrome, "_apple_search_leg", lambda *a: [result("GBAYE9200071", "MP3 320kbps", 210)])
    monkeypatch.setattr(monochrome, "_tracks_search_leg", lambda *a: [result("GBAYE9200070", "LOSSLESS", 290)])

    assert monochrome.search_monochrome("Radiohead - Creep", 1)[0]["quality"] == "FLAC"


@pytest.mark.parametrize("have_the_real_one, first", [(True, "BUNT. & JBS"), (False, "Krass Bunt")])
def test_a_song_that_merely_contains_the_title_comes_second(monkeypatch, have_the_real_one, first):
    from sources import monochrome

    def result(isrc, artist, title, quality, score):
        return monochrome._build_monochrome_result("1", isrc, quality, "apple", title, artist, 180, "", score, [])
    page = [result("CH7812410087", "Krass Bunt", "Ich Liebe Dich", "LOSSLESS", 290)]
    if have_the_real_one:
        page.append(result("USAR12600212", "BUNT. & JBS", "LIEBE", "AAC 320kbps", 210))
    monkeypatch.setattr(monochrome, "_apple_search_leg", lambda *a: page)
    monkeypatch.setattr(monochrome, "_tracks_search_leg", lambda *a: [])

    assert monochrome.search_monochrome("BUNT. - LIEBE", 5)[0]["channel"] == first


def test_a_tribute_act_comes_after_the_band(monkeypatch):
    from sources import monochrome

    def result(isrc, artist, quality, score):
        return monochrome._build_monochrome_result("1", isrc, quality, "apple", "Don't Stop Me Now", artist, 210, "", score, [])
    monkeypatch.setattr(monochrome, "_apple_search_leg", lambda *a: [
        result("GBCEE0300018", "Killer Queen", "LOSSLESS", 285), result("GBUM71029610", "Queen", "AAC 320kbps", 230)])
    monkeypatch.setattr(monochrome, "_tracks_search_leg", lambda *a: [])

    assert monochrome.search_monochrome("Queen - Don't Stop Me Now", 5)[0]["channel"] == "Queen"


class _FakeStreamResponse:
    """Pretend httpx.stream context manager serving a small FLAC-ish blob."""
    def __init__(self, payload=b"fLaCDATA" * 16):
        self._payload = payload
        self.status_code = 200
        self.headers = {"content-length": str(len(payload))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    def iter_bytes(self, chunk_size=65536):
        yield self._payload


def test_download_rescues_malformed_isrc_via_apple(monkeypatch, tmp_path):
    from sources import monochrome
    rescue_calls = []
    monkeypatch.setattr(
        monochrome, "_apple_isrc_rescue",
        lambda artist, title, bad_isrc: rescue_calls.append((artist, title, bad_isrc)) or "GB28K1100036",
    )
    stream_calls = []
    monkeypatch.setattr(
        "toolkit.monochrome_tracks.resolve_stream_url",
        lambda isrc, *a: stream_calls.append(isrc) or "https://tracks.test/track/3",
    )
    monkeypatch.setattr(monochrome.httpx, "stream", lambda *a, **k: _FakeStreamResponse())
    monkeypatch.setattr("toolkit.monochrome_tracks.stream_recording", lambda *a: {})
    monkeypatch.setattr("toolkit.monochrome_tracks.validate_download", lambda *a: None)
    output = tmp_path / "track.flac"
    monochrome.download_monochrome_track(
        "monochrome://12345?isrc=QT%26JC2622262&quality=LOSSLESS&src=tidal",
        output, artist_hint="David Guetta", title_hint="Titanium",
    )
    assert rescue_calls == [("David Guetta", "Titanium", "QT&JC2622262")]
    assert stream_calls == ["GB28K1100036"]
    assert output.exists() and output.stat().st_size > 0

def test_jobs_from_older_releases_still_resolve_by_isrc(monkeypatch, tmp_path):
    """A queued job from a Tidal- or qbdlx-era search still downloads: only the ISRC matters."""
    from sources import monochrome
    asked = []
    monkeypatch.setattr(
        "toolkit.monochrome_tracks.resolve_stream_url",
        lambda isrc, artist, title: asked.append(isrc) or "https://tracks.test/track/9",
    )
    monkeypatch.setattr(monochrome.httpx, "stream", lambda *a, **k: _FakeStreamResponse())
    monkeypatch.setattr("toolkit.monochrome_tracks.stream_recording", lambda *a: {})
    monkeypatch.setattr("toolkit.monochrome_tracks.validate_download", lambda *a: None)
    for n, src in enumerate(("tidal", "qbdlx")):
        output = tmp_path / f"track-{n}.flac"
        monochrome.download_monochrome_track(
            f"monochrome://18420572?isrc=GBZZZ9900001&quality=HI_RES_LOSSLESS&src={src}", output,
            artist_hint="Artist", title_hint="Track",
        )
        assert output.exists()
    assert asked == ["GBZZZ9900001", "GBZZZ9900001"]


@pytest.mark.parametrize("url", [
    "https://monochrome.tf/playlist/0dfc3b10-fbdb-4419-bf54-11b90051fa6c",
    "https://monochrome.st/playlist/0dfc3b10-fbdb-4419-bf54-11b90051fa6c",
    "https://monochrome.st/playlist/t/0dfc3b10-fbdb-4419-bf54-11b90051fa6c",
    "https://indiachrome.pages.dev/playlist/0dfc3b10-fbdb-4419-bf54-11b90051fa6c",
    "https://indiachrome.pages.dev/playlist/t:0dfc3b10-fbdb-4419-bf54-11b90051fa6c",
])
def test_monochrome_playlist_urls_detect_as_monochrome(url):
    from ingest.watched_playlists import detect_playlist_platform

    platform, playlist_id = detect_playlist_platform(url)

    assert platform == "monochrome"
    assert playlist_id == "0dfc3b10-fbdb-4419-bf54-11b90051fa6c"


def test_monochrome_playlist_fetch_uses_tidal_embed_not_hifi_api(monkeypatch):
    # A Monochrome playlist share is a Tidal playlist UUID wearing Monochrome's
    # hostname; it should resolve via the same embed-page scrape as a plain
    # tidal.com link, not hifi-api, which has been dead since Tidal revoked its
    # OAuth client.
    from ingest import watched_playlists
    from platforms import tidal

    def fake_fetch_tidal_playlist(uuid):
        assert uuid == "0dfc3b10-fbdb-4419-bf54-11b90051fa6c"
        return {"tracks": ["Kylie Cantrall - Carrie Bradshaw"], "playlist_name": "Chill Pop", "count": 1}

    monkeypatch.setattr(tidal, "fetch_tidal_playlist", fake_fetch_tidal_playlist)

    tracks, name, warning, original_ids, partial = watched_playlists.fetch_playlist_tracks(
        "https://monochrome.tf/playlist/0dfc3b10-fbdb-4419-bf54-11b90051fa6c", "monochrome",
    )

    assert tracks == [("Kylie Cantrall", "Carrie Bradshaw")]
    assert name == "Chill Pop"
    assert partial is False


@pytest.mark.parametrize("version", ["Acapella", "A Cappella", "Vocals Only"])
def test_vocals_only_version_is_penalised_unless_asked_for(version):
    from sources import monochrome

    penalty, reason = monochrome._version_penalty(version, "Adele Hello")
    assert (penalty, reason) == (-45, "version_instrumental=-45")
    assert monochrome._version_penalty(version, f"Adele Hello {version}") == (0, None)


def test_download_removes_a_file_rejected_by_catalogue_validation(monkeypatch, tmp_path):
    from sources import monochrome
    from toolkit.monochrome_tracks import RecordingMismatch
    monkeypatch.setattr(monochrome, "_resolve_monochrome_stream_url", lambda *a, **kw: "https://tracks.test/track/1")
    monkeypatch.setattr(monochrome.httpx, "stream", lambda *a, **kw: _FakeStreamResponse())
    def reject(*args):
        raise RecordingMismatch("Downloaded FLAC carries a different ISRC")
    monkeypatch.setattr("toolkit.monochrome_tracks.stream_recording", lambda *a: {})
    monkeypatch.setattr("toolkit.monochrome_tracks.validate_download", reject)
    target = tmp_path / "wrong.flac"
    with pytest.raises(RecordingMismatch):
        monochrome.download_monochrome_track("monochrome://1?isrc=GBAYE9200070", target)
    assert not target.exists()


@pytest.mark.parametrize("recovers", [True, False])
def test_interrupted_download_retries_once_and_cleans_up(monkeypatch, tmp_path, recovers):
    from sources import monochrome
    monkeypatch.setattr(monochrome, "_resolve_monochrome_stream_url", lambda *a, **kw: "https://tracks.test/track/1")
    monkeypatch.setattr("toolkit.monochrome_tracks.stream_recording", lambda *a: {})
    monkeypatch.setattr("toolkit.monochrome_tracks.validate_download", lambda *a: None)
    monkeypatch.setattr(monochrome.time, "sleep", lambda _seconds: None)
    calls = []
    class Interrupted(_FakeStreamResponse):
        def iter_bytes(self, chunk_size=None):
            yield b"partial"
            raise httpx.RemoteProtocolError("peer closed connection")
    def stream(*args, **kwargs):
        calls.append(1)
        return _FakeStreamResponse(payload=b"fLaC" + b"x" * 4092) if recovers and len(calls) == 2 else Interrupted()
    monkeypatch.setattr(monochrome.httpx, "stream", stream)
    target = tmp_path / "retried.flac"
    if recovers:
        monochrome._download_monochrome_stream("https://tracks.test/track/1", target, {}, lambda *a: None, "1", monochrome.time.monotonic() + 300)
        assert target.read_bytes() == b"fLaC" + b"x" * 4092
    else:
        with pytest.raises(httpx.RemoteProtocolError):
            monochrome._download_monochrome_stream("https://tracks.test/track/1", target, {}, lambda *a: None, "1", monochrome.time.monotonic() + 300)
        assert not target.exists()
    assert len(calls) == 2


def test_refused_download_is_not_retried(monkeypatch, tmp_path):
    from sources import monochrome
    monkeypatch.setattr(monochrome, "_resolve_monochrome_stream_url", lambda *a, **kw: "https://tracks.test/track/1")
    monkeypatch.setattr("toolkit.monochrome_tracks.stream_recording", lambda *a: {})
    calls = []
    def stream(*args, **kwargs):
        calls.append(1)
        return httpx.Response(403, request=httpx.Request("GET", args[1]))
    # Response itself is not a context manager; use the ordinary fake stream.
    class Refused(_FakeStreamResponse):
        def raise_for_status(self):
            stream("GET", "https://tracks.test/track/1").raise_for_status()
    monkeypatch.setattr(monochrome.httpx, "stream", lambda *a, **kw: Refused())
    target = tmp_path / "refused.flac"
    with pytest.raises(httpx.HTTPStatusError):
        monochrome._download_monochrome_stream("https://tracks.test/track/1", target, {}, lambda *a: None, "1", monochrome.time.monotonic() + 300)
    assert calls == [1]
    assert not target.exists()


def test_backup_is_not_asked_when_the_primary_has_the_recording(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr("toolkit.monochrome_tracks.find_track", lambda *a, **kw: _make_tracks_item())
    def unexpected(*args):
        pytest.fail("a working primary must not ask the backup")
    monkeypatch.setattr("toolkit.monochrome_relay.find_track", unexpected)
    track, failed = monochrome._tracks_isrc_lookup("GBAYE9200070", "Radiohead", "Creep")
    assert track and not failed


def test_backup_result_has_lossy_quality_and_ranks_below_jiosaavn(monkeypatch):
    from sources import monochrome
    from core.constants import TIER_LOSSY_320
    monkeypatch.setattr("toolkit.monochrome_tracks.find_track", lambda *a, **kw: None)
    backup = {**_make_tracks_item(), "_quality": "MP3 320kbps", "_provider": "indiachrome"}
    monkeypatch.setattr("toolkit.monochrome_relay.find_track", lambda *a: backup)
    monkeypatch.setattr(monochrome, "monochrome_enabled", lambda: True)
    result = monochrome.resolve_by_isrc("GBAYE9200070", "Daft Punk", "Get Lucky")
    assert result["quality"] == "MP3 320kbps"
    assert monochrome._estimate_tier(result) == (TIER_LOSSY_320, True)
    assert "source_quality=+30" in result["score_breakdown"]


def test_health_uses_the_backup_when_the_primary_is_down(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr(monochrome, "monochrome_enabled", lambda: True)  # off: not probed at all
    monkeypatch.setattr("toolkit.monochrome_tracks.health", lambda: (False, "primary down"))
    monkeypatch.setattr("toolkit.monochrome_relay.health", lambda: (True, "backup MP3 answering"))
    ok, detail = monochrome.download_leg_healthy()
    assert ok and "backup MP3 answering" in detail


def test_delivery_failure_uses_backup_and_returns_its_mp3_path(monkeypatch, tmp_path):
    from sources import monochrome
    from toolkit import monochrome_tracks, monochrome_relay
    monkeypatch.setattr(monochrome_tracks, "resolve_stream_url", lambda *a: "https://tracks.test/track/1")
    monkeypatch.setattr(monochrome_relay, "resolve_stream_url", lambda *a: "https://relay.test/s/audio")
    monkeypatch.setattr(monochrome_tracks, "stream_recording", lambda *a: {})
    monkeypatch.setattr(monochrome_relay, "stream_recording", lambda *a: {})
    calls = []
    def fetch(url, path, expected, validate, track_ref, deadline):
        calls.append(url)
        path.write_bytes(b"partial" if "/track/" in url else b"MP3 audio")
        if "/track/" in url:
            raise httpx.RemoteProtocolError("primary dropped")
    monkeypatch.setattr(monochrome, "_download_monochrome_stream", fetch)
    requested = tmp_path / "track.flac"
    actual = monochrome.download_monochrome_track(
        "monochrome://1?isrc=GBAYE9200070&quality=LOSSLESS", requested,
        artist_hint="Radiohead", title_hint="Creep")
    assert actual == requested.with_suffix(".mp3")
    assert actual.read_bytes() == b"MP3 audio" and not requested.exists()
    assert calls == ["https://tracks.test/track/1", "https://relay.test/s/audio"]


def test_delivery_failure_keeps_the_aac_backup_as_an_m4a(monkeypatch, tmp_path):
    from sources import monochrome
    from toolkit import monochrome_tracks, monochrome_relay
    monkeypatch.setattr(monochrome_tracks, "resolve_stream_url", lambda *a: "https://tracks.test/track/1")
    monkeypatch.setattr(monochrome_relay, "resolve_stream_url", lambda *a: "https://relay.test/s/audio")
    monkeypatch.setattr(monochrome_tracks, "stream_recording", lambda *a: {})
    monkeypatch.setattr(monochrome_relay, "stream_recording", lambda *a: {"format": "aac"})
    def fetch(url, path, expected, validate, track_ref, deadline):
        path.write_bytes(b"partial" if "/track/" in url else b"AAC audio")
        if "/track/" in url:
            raise httpx.RemoteProtocolError("primary dropped")
    monkeypatch.setattr(monochrome, "_download_monochrome_stream", fetch)
    requested = tmp_path / "track.flac"
    actual = monochrome.download_monochrome_track(
        "monochrome://1?isrc=GBAYE9200070&quality=LOSSLESS", requested,
        artist_hint="Radiohead", title_hint="Creep")
    assert actual == requested.with_suffix(".m4a")
    assert actual.read_bytes() == b"AAC audio" and not requested.exists()


@pytest.mark.parametrize("reply", ["resume", "restart", "changed-etag", "wrong-range", "encoded", "too-large"])
def test_transfer_resume_requires_matching_etag_and_range(monkeypatch, tmp_path, reply):
    from sources import monochrome
    monkeypatch.setattr(monochrome.time, "sleep", lambda _seconds: None)
    calls = []
    class Partial(_FakeStreamResponse):
        def __init__(self):
            super().__init__(b"abcdef")
            self.status_code = 200
            self.headers["etag"] = '"same-file"'
        def iter_bytes(self, chunk_size=None):
            yield b"abc"
            raise httpx.RemoteProtocolError("peer closed")
    class Remaining(_FakeStreamResponse):
        def __init__(self):
            super().__init__({"restart": b"uvwxyz", "too-large": b"defg"}.get(reply, b"def"))
            self.status_code = 200 if reply == "restart" else 206
            self.headers.update({"etag": '"different"' if reply == "changed-etag" else '"same-file"',
                                 "content-range": "bytes 2-5/6" if reply == "wrong-range" else "bytes 3-5/6"})
            if reply == "encoded":
                self.headers["content-encoding"] = "gzip"
    def serve(method, url, **kwargs):
        calls.append(kwargs["headers"])
        return Partial() if len(calls) == 1 else Remaining()
    monkeypatch.setattr(monochrome.httpx, "stream", serve)
    target = tmp_path / "audio.flac"
    def download():
        monochrome._download_monochrome_stream("https://tracks.test/track/1", target, {},
                                                lambda *a: None, "1", monochrome.time.monotonic() + 300)
    if reply in ("changed-etag", "wrong-range", "encoded"):
        with pytest.raises(RuntimeError, match="different file or invalid resume"):
            download()
        assert not target.exists()
    elif reply == "too-large":
        with pytest.raises(RuntimeError, match="more bytes than advertised"):
            download()
        assert not target.exists()
    else:
        download()
        assert target.read_bytes() == (b"abcdef" if reply == "resume" else b"uvwxyz")
    assert calls[1]["Range"] == "bytes=3-"
    assert calls[1]["If-Range"] == '"same-file"'


@pytest.mark.parametrize("second_attempt", ["complete", "partial", "no progress"])
def test_stalled_transfer_can_resume_from_a_short_chunk(monkeypatch, tmp_path, second_attempt):
    from sources import monochrome

    class StalledStream(httpx.SyncByteStream):
        def __init__(self, chunk):
            self.chunk = chunk

        def __iter__(self):
            if self.chunk:
                yield self.chunk
            raise httpx.ReadTimeout("Timed out waiting for more audio")

    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, headers={"content-length": "6", "etag": '"same-file"'},
                                  stream=StalledStream(b"abc"))
        if len(requests) == 2:
            headers = {"content-range": "bytes 3-5/6", "etag": '"same-file"'}
            if second_attempt == "complete":
                return httpx.Response(206, headers=headers, content=b"def")
            stream = StalledStream(b"de" if second_attempt == "partial" else b"")
            return httpx.Response(206, headers=headers, stream=stream)
        return httpx.Response(206, headers={"content-range": "bytes 5-5/6", "etag": '"same-file"'},
                              content=b"f")

    monkeypatch.setattr(monochrome.time, "sleep", lambda _seconds: None)
    path = tmp_path / "audio.flac"
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(monochrome.httpx, "stream", client.stream)

        def download():
            monochrome._download_monochrome_stream(
                "https://tracks.test/track/1", path, {}, lambda *a: None, "1", monochrome.time.monotonic() + 300,
            )

        if second_attempt == "no progress":
            with pytest.raises(httpx.ReadTimeout):
                download()
        else:
            download()

    assert requests[0].extensions["timeout"]["read"] == 30
    assert requests[1].headers["Range"] == "bytes=3-"
    assert requests[1].headers["If-Range"] == '"same-file"'
    if second_attempt == "partial":
        assert len(requests) == 3
        assert requests[2].headers["Range"] == "bytes=5-"
        assert requests[2].headers["If-Range"] == '"same-file"'
    else:
        assert len(requests) == 2
    if second_attempt == "no progress":
        assert not path.exists()
    else:
        assert path.read_bytes() == b"abcdef"


def test_hover_prefers_matching_clip_without_opening_a_session(monkeypatch):
    from sources import monochrome
    clip = "https://cdn.example/clip.mp3"

    def lookup(isrc):
        assert isrc == "GBAYE9200070"
        return [_make_apple_song(isrc=isrc), _make_apple_song(isrc=isrc, preview=clip)]

    monkeypatch.setattr(monochrome.apple_catalogue, "songs_by_isrc", lookup)
    monkeypatch.setattr(monochrome, "get_monochrome_preview_url",
                        lambda *a, **kw: pytest.fail("unexpected full stream"))
    assert monochrome.SOURCE.preview("mono_1", "monochrome://123?isrc=gbaye9200070") == clip


@pytest.mark.parametrize("reply", [
    [_make_apple_song(isrc="GBAYE9200071", preview="https://cdn.example/wrong.mp3")],
    [_make_apple_song(isrc="GBAYE9200070", preview=None)],
    [_make_apple_song(isrc="GBAYE9200070", preview="http://cdn.example/insecure.mp3")],
    [],
    httpx.ReadTimeout("slow lookup"),
])
def test_hover_keeps_stream_fallback_when_clip_unavailable(monkeypatch, reply):
    from sources import monochrome

    def lookup(isrc):
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(monochrome.apple_catalogue, "songs_by_isrc", lookup)
    monkeypatch.setattr(monochrome, "get_monochrome_preview_url",
                        lambda url, artist_hint, title_hint: (url, artist_hint, title_hint))
    url = "monochrome://123?isrc=GBAYE9200070"
    assert monochrome.SOURCE.preview("mono_1", url, "Radiohead", "Creep") == (url, "Radiohead", "Creep")


@pytest.mark.parametrize("budget", [100, 150])
def test_trickling_primary_resumes_then_leaves_time_for_relay(monkeypatch, tmp_path, budget):
    from types import SimpleNamespace
    from sources import monochrome
    from toolkit import monochrome_tracks, monochrome_relay

    clock = [0]
    monkeypatch.setattr(monochrome, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None))
    monkeypatch.setattr(monochrome, "TIMEOUT_MONOCHROME_DOWNLOAD", budget)
    monkeypatch.setattr(monochrome_tracks, "resolve_stream_url", lambda *a: "https://tracks.test/track/1")
    monkeypatch.setattr(monochrome_relay, "resolve_stream_url", lambda *a: "https://relay.test/s/audio")
    monkeypatch.setattr(monochrome_tracks, "stream_recording", lambda *a: {})
    monkeypatch.setattr(monochrome_relay, "stream_recording", lambda *a: {"format": "aac"})
    monkeypatch.setattr(monochrome_relay, "validate_download", lambda *a: None)
    calls = []

    class Trickle(_FakeStreamResponse):
        def iter_bytes(self, chunk_size=None):
            clock[0] += 21
            yield b"fLaCdata"
            pytest.fail("still waiting on an impossibly slow transfer")

    def serve(method, url, headers, **kwargs):
        calls.append(headers)
        if "/s/" in url:
            return _FakeStreamResponse(b"backup")
        response = Trickle()
        response.headers["etag"] = '"same"'
        if len(calls) == 2:
            response.status_code = 206
            response.headers["content-range"] = "bytes 8-127/128"
        return response

    monkeypatch.setattr(monochrome.httpx, "stream", serve)
    target = tmp_path / "slow.flac"
    saved = monochrome.download_monochrome_track("monochrome://1?isrc=GBAYE9200070", target, "A", "B")
    assert calls[1]["Range"] == "bytes=8-" and calls[1]["If-Range"] == '"same"'
    assert len(calls) == 3 and "Range" not in calls[2]
    assert saved == target.with_suffix(".m4a") and saved.read_bytes() == b"backup"
    assert not target.exists()


def test_large_progress_can_resume_after_three_interruptions(monkeypatch, tmp_path):
    from sources import monochrome
    monkeypatch.setattr(monochrome.time, "sleep", lambda _: None)
    blocks = [bytes([n]) * (1024 * 1024) for n in range(4)]
    total = sum(map(len, blocks))
    requests = []

    class Segment(_FakeStreamResponse):
        def iter_bytes(self, chunk_size=None):
            yield blocks[len(requests) - 1]
            if len(requests) < 4:
                raise httpx.RemoteProtocolError("interrupted")

    def serve(method, url, headers, **kwargs):
        offset = len(requests) * len(blocks[0])
        requests.append(headers)
        response = Segment()
        response.headers.update({"etag": '"same"', "content-length": str(total - offset)})
        if offset:
            assert headers["Range"] == f"bytes={offset}-"
            response.status_code = 206
            response.headers["content-range"] = f"bytes {offset}-{total - 1}/{total}"
        return response

    monkeypatch.setattr(monochrome.httpx, "stream", serve)
    target = tmp_path / "large.mp3"
    monochrome._download_monochrome_stream("https://relay.test/s/1", target, {}, lambda *a: None,
                                            "1", monochrome.time.monotonic() + 300)
    assert target.read_bytes() == b"".join(blocks)


def test_invalid_primary_header_stops_before_reading_the_body(monkeypatch, tmp_path):
    from sources import monochrome

    class Invalid(_FakeStreamResponse):
        def iter_bytes(self, chunk_size=None):
            yield b"<ht"
            yield b"ml>Oops"
            pytest.fail("read the rest of an error page")

    monkeypatch.setattr(monochrome.httpx, "stream", lambda *a, **kw: Invalid())
    target = tmp_path / "error.flac"
    from toolkit.monochrome_streams import RecordingMismatch
    with pytest.raises(RecordingMismatch):
        monochrome._download_monochrome_stream("https://tracks.test/track/1", target, {}, None,
                                                "1", monochrome.time.monotonic() + 300)
    assert not target.exists()


def test_slow_start_keeps_a_primary_that_recovers(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from sources import monochrome

    clock = [0]
    monkeypatch.setattr(monochrome, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: None))
    data = b"fLaC" + b"x" * 996
    requests = []

    class Recovering(_FakeStreamResponse):
        def iter_bytes(self, chunk_size=None):
            clock[0] += 21
            if len(requests) == 1:
                yield data[:10]
                pytest.fail("expected a resume")
            yield data[10:750]
            yield data[750:]

    def serve(method, url, headers, **kwargs):
        requests.append(headers)
        response = Recovering(data)
        response.headers["etag"] = '"same"'
        if len(requests) == 2:
            assert headers["Range"] == "bytes=10-"
            response.status_code = 206
            response.headers["content-range"] = "bytes 10-999/1000"
        return response

    monkeypatch.setattr(monochrome.httpx, "stream", serve)
    target = tmp_path / "recovered.flac"
    monochrome._download_monochrome_stream("https://tracks.test/track/1", target, {}, lambda *a: None, "1", 100)
    assert target.read_bytes() == data
    assert len(requests) == 2
