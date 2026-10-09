"""Offline tests for the shared Deezer lookup client."""

import pytest

from toolkit import deezer


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def test_get_raises_on_a_non_200(monkeypatch):
    monkeypatch.setattr(deezer.httpx, "get", lambda *a, **k: _Resp({}, 503))
    with pytest.raises(deezer.DeezerError, match="503"):
        deezer.get("/search")


def test_get_raises_on_an_error_payload(monkeypatch):
    # Deezer's favourite trick: a cheerful 200 with the bad news inside.
    monkeypatch.setattr(deezer.httpx, "get",
                        lambda *a, **k: _Resp({"error": {"type": "QuotaException"}}))
    with pytest.raises(deezer.DeezerError, match="QuotaException"):
        deezer.get("/search")


def test_every_call_goes_to_the_configured_address(monkeypatch):
    seen = []

    def fake_get(url, **kwargs):
        seen.append((url, kwargs.get("params")))
        return _Resp({"data": []})

    monkeypatch.setattr(deezer.httpx, "get", fake_get)
    deezer.search_tracks("x", 5)
    deezer.search_albums("x")
    deezer.album(7)
    deezer.related_artists(9)

    assert [url for url, _ in seen] == [
        f"{deezer.DEEZER_API_URL}/search",
        f"{deezer.DEEZER_API_URL}/search/album",
        f"{deezer.DEEZER_API_URL}/album/7",
        f"{deezer.DEEZER_API_URL}/artist/9/related",
    ]
    assert seen[0][1] == {"q": "x", "limit": 5}
    assert seen[1][1] == {"q": "x"}  # no limit asked for, none sent


def test_phrase_cannot_close_the_quotes_early():
    assert deezer.phrase(' Say "Hello" ') == "Say  Hello"


def _record_searches(monkeypatch, answers):
    asked = []

    def fake_search(query, limit):
        asked.append(query)
        answer = answers.get(query, [])
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(deezer, "search_tracks", fake_search)
    return asked


def test_candidates_add_the_structured_query_in_the_right_order(monkeypatch):
    freetext = [{"id": 1, "title": "Immer Liebe"}]
    structured = [{"id": 2, "title": "LIEBE"}, {"id": 1, "title": "Immer Liebe"}]
    asked = _record_searches(monkeypatch, {
        "BUNT. - LIEBE": freetext,
        'artist:"BUNT." track:"LIEBE"': structured,
    })

    items = deezer.search_track_candidates("BUNT. - LIEBE", 10)

    assert [i["id"] for i in items] == [1, 2]  # de-duplicated by Deezer id
    # The proper order found something, so the reversed one is never tried.
    assert asked == ["BUNT. - LIEBE", 'artist:"BUNT." track:"LIEBE"']


def test_candidates_only_reverse_the_fields_when_the_right_order_is_empty(monkeypatch):
    asked = _record_searches(monkeypatch, {
        'artist:"Halo" track:"Beyonce"': [],
        'artist:"Beyonce" track:"Halo"': [{"id": 5, "title": "Halo"}],
    })

    items = deezer.search_track_candidates("Halo - Beyonce", 10)

    assert [i["id"] for i in items] == [5]
    assert asked[-1] == 'artist:"Beyonce" track:"Halo"'


def test_candidates_survive_one_variant_failing(monkeypatch):
    _record_searches(monkeypatch, {
        "Daft Punk - Veridis Quo": RuntimeError("Deezer had a moment"),
        'artist:"Daft Punk" track:"Veridis Quo"': [{"id": 3, "title": "Veridis Quo"}],
    })

    assert [i["id"] for i in deezer.search_track_candidates("Daft Punk - Veridis Quo", 10)] == [3]
