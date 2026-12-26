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
    deezer.get("/playlist/3", {"limit": 5})
    deezer.album(7)

    assert [url for url, _ in seen] == [
        f"{deezer.DEEZER_API_URL}/playlist/3",
        f"{deezer.DEEZER_API_URL}/album/7",
    ]
    assert seen[0][1] == {"limit": 5}
