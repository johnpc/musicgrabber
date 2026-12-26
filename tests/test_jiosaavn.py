"""Tests for the JioSaavn source: link decryption, result shaping, and the CDN host check."""

import base64
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Crypto.Cipher import DES
from Crypto.Util.Padding import pad

from sources import jiosaavn

# A real encrypted_media_url as JioSaavn served it on 2026-10-02 (Kesariya).
REAL_ENCRYPTED = "ID2ieOjCrwfgWvL5sXl4B1ImC5QfbsDyryhkSYK5IH2E7FCO52VR6yhNbcEbes5iCcja4+W8xhE0SwtCJToN4Bw7tS9a8Gtq"
REAL_DECRYPTED = "https://aac.saavncdn.com/871/c2febd353f3a076a406fa37510f31f9f_96.mp4"


def _encrypt(url: str) -> str:
    cipher = DES.new(jiosaavn._DES_KEY, DES.MODE_ECB)
    return base64.b64encode(cipher.encrypt(pad(url.encode(), DES.block_size))).decode()


def _song(title="Kesariya", artists=("Pritam", "Arijit Singh"), duration="268",
          hi_res="true", encrypted=REAL_ENCRYPTED, song_id="abc123"):
    return {
        "id": song_id,
        "title": title,
        "subtitle": f"{', '.join(artists)} - Brahmastra",
        "image": "https://c.saavncdn.com/871/Brahmastra-150x150.jpg",
        "more_info": {
            "duration": duration,
            "320kbps": hi_res,
            "encrypted_media_url": encrypted,
            "artistMap": {"primary_artists": [{"name": a} for a in artists]},
        },
    }


def test_real_link_decrypts():
    assert jiosaavn._decrypt_media_url(REAL_ENCRYPTED) == REAL_DECRYPTED


def test_320_flag_picks_the_320_rendition():
    url, kbps = jiosaavn._stream_url(_song()["more_info"])
    assert kbps == 320
    assert url.endswith("_320.mp4")


def test_no_320_falls_back_to_160():
    url, kbps = jiosaavn._stream_url(_song(hi_res="false")["more_info"])
    assert kbps == 160
    assert url.endswith("_160.mp4")


def test_drm_only_track_has_no_stream():
    assert jiosaavn._stream_url(_song(encrypted="")["more_info"]) is None


def test_a_link_off_some_other_host_is_refused():
    sneaky = _encrypt("https://evil.example.com/x_96.mp4")
    assert jiosaavn._stream_url(_song(encrypted=sneaky)["more_info"]) is None


def test_titles_lose_entities_and_repeated_annotations():
    assert jiosaavn._clean_text("Tum Hi Ho (From &quot;Aashiqui 2&quot;)") == 'Tum Hi Ho (From "Aashiqui 2")'
    assert jiosaavn._clean_text("Blitzkrieg Bop (1999 Remaster) (1999 Remaster)") == "Blitzkrieg Bop (1999 Remaster)"
    # Different annotations are not duplicates and both stay.
    assert jiosaavn._clean_text("Song (Live) (Remastered)") == "Song (Live) (Remastered)"


def test_search_shapes_results(monkeypatch):
    payload = {"results": [
        _song(),
        _song(title="Kesariya (Dance Mix)", hi_res="false", song_id="def456"),
        _song(title="DRM only", encrypted="", song_id="ghi789"),
    ]}
    monkeypatch.setattr(jiosaavn, "_api", lambda call, **params: payload)

    results = jiosaavn.search_jiosaavn("kesariya arijit singh", 10)

    assert len(results) == 2  # the DRM-only track is dropped
    top = next(r for r in results if r["video_id"] == "js_abc123")
    assert top["source"] == "jiosaavn"
    assert top["channel"] == "Pritam, Arijit Singh"
    assert top["quality"] == "AAC 320kbps"
    assert top["duration"] == "4:28"
    assert top["source_url"].endswith("_320.mp4")
    assert top["thumbnail"].endswith("500x500.jpg")
    assert "label_release=+70" in top["score_breakdown"]
    dance = next(r for r in results if r["video_id"] == "js_def456")
    assert dance["quality"] == "AAC 160kbps"


def test_search_failure_returns_nothing(monkeypatch):
    def boom(call, **params):
        raise RuntimeError("JioSaavn is having a lie-in")
    monkeypatch.setattr(jiosaavn, "_api", boom)
    assert jiosaavn.search_jiosaavn("anything", 10) == []


def test_cdn_host_check():
    assert jiosaavn.is_jiosaavn_url(REAL_DECRYPTED)
    assert not jiosaavn.is_jiosaavn_url("https://aac.saavncdn.com.evil.tld/x.mp4")
    assert not jiosaavn.is_jiosaavn_url(None)


def test_declared_quality_maps_to_the_shared_tiers():
    from search.engine import quality_tier_of_result
    from library.upgrades import TIER_LOSSY_320, _estimate_result_tier, _kbps_to_tier
    assert quality_tier_of_result({"quality": "AAC 320kbps"}) == TIER_LOSSY_320
    assert _estimate_result_tier({"source": "jiosaavn", "quality": "AAC 320kbps"}) == (TIER_LOSSY_320, False)
    assert _estimate_result_tier({"source": "jiosaavn", "quality": "AAC 160kbps"}) == (_kbps_to_tier(160), False)


def test_api_claims_an_indian_address(monkeypatch):
    seen = {}

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {}

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.update(headers)
        return Resp()

    monkeypatch.setattr(jiosaavn.httpx, "get", fake_get)
    jiosaavn._api("search.getResults", q="anything")
    assert seen["X-Forwarded-For"] == jiosaavn._INDIAN_IP


def test_health_passes_on_the_real_track(monkeypatch):
    payload = {"results": [_song(title="Lithium", artists=("Nirvana",))]}
    monkeypatch.setattr(jiosaavn, "_api", lambda call, **params: payload)
    assert jiosaavn.check_health() == (True, "")


def test_health_fails_when_only_karaoke_comes_back(monkeypatch):
    # What the UK sees when the header stops working.
    payload = {"results": [_song(title="Lithium (Originally Perfomed By Nirvana) (Karaoke Version)",
                                 artists=("ZZang KARAOKE",))]}
    monkeypatch.setattr(jiosaavn, "_api", lambda call, **params: payload)
    ok, detail = jiosaavn.check_health()
    assert not ok
    assert "geo-filtered" in detail


# ---------------------------------------------------------------------------
# JioSaavn knows its own albums; MusicBrainz is thin on Indian music, and a
# download it did not know came out as an album of one called "Singles"
# (Reddit, 2026-10-26). Shapes as JioSaavn served them on 2026-10-27.
# ---------------------------------------------------------------------------

def _album_api(calls):
    def api(call, **params):
        calls.append(call)
        if call == "song.getDetails":
            return {"songs": [{"id": params["pids"], "year": "2013", "more_info": {
                "album": "Aashiqui 2", "album_id": "1139549"}}]}
        if call == "content.getAlbumDetails":
            return {"title": "Aashiqui 2", "more_info": {"artistMap": {"primary_artists": [
                {"name": "Jeet Gannguli"}, {"name": " Mithoon"}, {"name": " Ankit Tiwari"}]}}}
        raise AssertionError(call)
    return api


def test_a_result_says_which_album_it_is_from(monkeypatch):
    song = _song()
    song["year"] = "2022"
    song["more_info"]["album"] = "Brahmastra (Original Motion Picture Soundtrack)"
    monkeypatch.setattr(jiosaavn, "_api", lambda call, **params: {"results": [song]})

    top = jiosaavn.search_jiosaavn("kesariya", 10)[0]

    assert (top["album"], top["year"]) == ("Brahmastra (Original Motion Picture Soundtrack)", "2022")


def test_a_download_is_tagged_with_the_album_jiosaavn_files_it_under(monkeypatch):
    calls = []
    monkeypatch.setattr(jiosaavn, "_api", _album_api(calls))
    jiosaavn._album_details.cache_clear()

    assert jiosaavn.tags_of("js_8uPa3n9H") == {
        # The album's own artists, not the song's singers, so every track agrees.
        "album": "Aashiqui 2", "year": "2013", "album_artist": "Jeet Gannguli, Mithoon, Ankit Tiwari",
    }
    jiosaavn.tags_of("js_other")
    assert calls.count("content.getAlbumDetails") == 1  # one album, asked once


def test_tags_of_is_quiet_about_anything_it_cannot_answer(monkeypatch):
    def boom(call, **params):
        raise OSError("JioSaavn is having a day")
    monkeypatch.setattr(jiosaavn, "_api", boom)

    assert jiosaavn.tags_of("js_8uPa3n9H") == {}
    assert jiosaavn.tags_of("not-ours") == {}
