"""Direct Zarz integration: session reuse, exact signed bodies, and honest audio."""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
from types import SimpleNamespace
import time
import xml.etree.ElementTree as ET

import httpx
import pytest

from sources import zarz as source
from toolkit import zarz as audio
from toolkit import zarz_session as session


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setattr(session, "DB_PATH", tmp_path / "music.db")
    monkeypatch.setattr(session, "_retry_at", 0)
    monkeypatch.setattr(session, "_refresh_retry_at", 0)
    data = {"install_id": "test-install", "session_id": "test-session",
            "session_secret": "test-secret",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()}
    return data


def test_session_survives_reload_with_private_permissions(state):
    session._save(state)
    assert session._load() == state
    assert session._state_path().stat().st_mode & 0o777 == 0o600
    assert session._state_path().parent.stat().st_mode & 0o777 == 0o700


def test_live_session_does_not_open_browser_or_contact_gateway(state, monkeypatch):
    session._save(state)
    monkeypatch.setattr(session.httpx, "get", lambda *a, **k: pytest.fail("unexpected bootstrap"))
    monkeypatch.setattr(session, "_browser_grant", lambda *a: pytest.fail("unexpected browser"))
    assert session._session() == state


def test_browser_has_writable_scratch_directory_and_imports_installed_code(monkeypatch):
    directories = []
    class Process:
        returncode = 0
        def __init__(self, command, **kwargs):
            directory = Path(kwargs["cwd"])
            (directory / "downloaded_files").mkdir()
            directories.append(directory)
            assert "toolkit.zarz_auth" in command
            assert str(Path(session.__file__).resolve().parent.parent) in kwargs["env"]["PYTHONPATH"]
        def communicate(self, timeout):
            return 'browser started\n{"grant":"private-grant"}\nbrowser finished\n', ""
    monkeypatch.setattr(session.subprocess, "Popen", Process)
    assert session._browser_grant("challenge-id") == "private-grant"
    assert directories and not directories[0].exists()


def test_refresh_failure_preserves_live_session_and_backs_off(state, monkeypatch):
    state["expires_at"] = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    session._save(state)
    calls = []
    def refused(*args):
        calls.append(args)
        raise RuntimeError("upstream unavailable")
    monkeypatch.setattr(session, "_post", refused)
    assert session._session() == state
    assert session._session() == state
    assert len(calls) == 1


def test_parallel_downloads_verify_once(state, monkeypatch):
    calls = []
    def bootstrap(*args, **kwargs):
        calls.append("bootstrap")
        return httpx.Response(200, json={"challenge_id": "test-challenge"})
    def browser(challenge):
        calls.append("browser")
        time.sleep(0.02)
        return "test-grant"
    def post(url, **kwargs):
        if url.endswith("/session/exchange"):
            return httpx.Response(200, json=state)
        if url.endswith("/tickets"):
            return httpx.Response(200, json={"ticket_id": "test-ticket"})
        return httpx.Response(200, json={"data": {"id": "123"}})
    monkeypatch.setattr(session.httpx, "get", bootstrap)
    monkeypatch.setattr(session.httpx, "post", post)
    monkeypatch.setattr(session, "_browser_grant", browser)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(list(pool.map(session.resolve_tidal, ["123"] * 4))) == 4
    assert calls == ["bootstrap", "browser"]


def test_failed_verification_does_not_repeat_for_each_track(state, monkeypatch):
    calls = []
    def failed(*args, **kwargs):
        calls.append(1)
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(session.httpx, "get", failed)
    for _ in range(3):
        with pytest.raises((RuntimeError, httpx.ConnectError)):
            session.resolve_tidal("123")
    assert len(calls) == 1


def test_rate_limit_respects_gateway_retry_after(state):
    with pytest.raises(RuntimeError, match="7200"):
        session._response(httpx.Response(429, headers={"Retry-After": "7200"}))
    assert session._retry_at >= time.time() + 7199


def test_revoked_gateway_session_is_cleared_but_provider_auth_failure_is_not(state, monkeypatch):
    session._save(state)
    monkeypatch.setattr(session.httpx, "post", lambda *a, **k:
                        httpx.Response(401, json={"error": "provider subscription expired"}))
    with pytest.raises(RuntimeError):
        session._post(state, "/tickets", {})
    assert session._load() == state
    monkeypatch.setattr(session.httpx, "post", lambda *a, **k:
                        httpx.Response(401, json={"code": "SESSION_REVOKED"}))
    with pytest.raises(RuntimeError):
        session._post(state, "/tickets", {})
    assert session._load() == {"install_id": state["install_id"]}
    assert session._retry_at > time.time()


def test_signed_body_hash_matches_the_exact_bytes_sent(state, monkeypatch):
    captured = {}
    def post(url, **kwargs):
        captured.update(kwargs)
        return httpx.Response(200, json={"ok": True})
    monkeypatch.setattr(session.httpx, "post", post)
    session._post(state, "/tickets", {"provider": "tid", "capability": "download_ticket"})
    assert captured["content"] == b'{"provider":"tid","capability":"download_ticket"}'
    headers = captured["headers"]
    assert headers["X-Zarz-Body-Sha256"] == hashlib.sha256(captured["content"]).hexdigest()
    assert headers["User-Agent"].startswith("MusicGrabber/")
    assert headers["X-Zarz-App-Version"] == "tidal-web@1.2.5"


@pytest.mark.parametrize("handle", [
    "https://api.zarz.moe/v2/dl/tid", "zarz://tidal/../123", "zarz://evil/123",
    "zarz://tidal/123?url=http://127.0.0.1", "zarz://tidal/１２３", "zarz://tidal/123#x",
])
def test_only_numeric_tidal_handles_are_owned(handle):
    assert not source.SOURCE.owns_url(handle)


def test_search_keeps_recording_versions_and_declares_quality_unverified(monkeypatch):
    track = {"id": 123, "title": "Get Lucky", "version": "Radio Edit", "duration": 248,
             "artist": {"name": "Daft Punk"}, "audioQuality": "LOSSLESS"}
    monkeypatch.setattr(source, "_get", lambda *a, **k: {"items": [track, {**track, "id": 124, "audioQuality": "HIGH"}]})
    results = source.search("Daft Punk Get Lucky", 5)
    assert len(results) == 1
    assert results[0]["title"] == "Get Lucky (Radio Edit)"
    assert source.SOURCE.estimate_tier(results[0]) == (5, False)
    assert source.SOURCE.owns_url(results[0]["source_url"])


CLIP = "https://amz-pr-fa.audio.tidal.com/clip_12.mp3?token=1~abc"


def test_preview_asks_the_catalogue_and_never_spends_a_gateway_ticket(monkeypatch):
    paths = []
    def catalogue(path, **params):
        paths.append(path)
        return {"url": CLIP}
    monkeypatch.setattr(source, "_get", catalogue)
    monkeypatch.setattr(session, "resolve_tidal", lambda *a: pytest.fail("preview must not use the gateway"))
    monkeypatch.setattr(audio, "resolve_tidal", lambda *a: pytest.fail("preview must not use the gateway"))
    assert source.SOURCE.preview("zarz_123", "zarz://tidal/123", "Daft Punk", "Get Lucky") == CLIP
    assert paths == ["/tracks/123/previewurl"]


def test_preview_refuses_bad_handles_and_foreign_audio_hosts(monkeypatch):
    monkeypatch.setattr(source, "_get", lambda *a, **k: pytest.fail("bad handle must not be looked up"))
    with pytest.raises(ValueError):
        source.preview("zarz_123", "zarz://tidal/123?url=http://127.0.0.1")
    for url in ("http://amz-pr-fa.audio.tidal.com/clip.mp3", "https://audio.tidal.com.evil.test/x.m3u8", ""):
        monkeypatch.setattr(source, "_get", lambda *a, url=url, **k: {"url": url})
        with pytest.raises(LookupError):
            source.preview("zarz_123", "zarz://tidal/123")


def test_track_without_a_preview_is_nothing_to_play_not_a_crash(monkeypatch):
    def not_ready(*args, **kwargs):
        raise httpx.HTTPStatusError("not ready", request=httpx.Request("GET", "https://api.tidal.com"),
                                    response=httpx.Response(401))
    monkeypatch.setattr(source, "_get", not_ready)
    with pytest.raises(LookupError):
        source.preview("zarz_123", "zarz://tidal/123")


MPD = '''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet>
<Representation codecs="flac"><SegmentTemplate startNumber="5"
initialization="https://a.audio.tidal.com/init.mp4"
media="https://a.audio.tidal.com/$Number$.mp4"><SegmentTimeline>
<S d="44100" r="1"/><S d="22050"/></SegmentTimeline></SegmentTemplate>
</Representation></AdaptationSet></Period></MPD>'''


def test_dash_expansion_preserves_segment_order_and_start_number():
    assert audio._segments(MPD) == ["https://a.audio.tidal.com/init.mp4"] + [
        f"https://a.audio.tidal.com/{number}.mp4" for number in (5, 6, 7)]


@pytest.mark.parametrize("manifest", [
    MPD.replace('r="1"', 'r="-1"'), MPD.replace('r="1"', 'r="1000000"'),
    MPD.replace('codecs="flac"', 'codecs="mp4a.40.2"'),
    MPD.replace('a.audio.tidal.com', '127.0.0.1'),
    MPD.replace('a.audio.tidal.com', 'a.audio.tidal.com.evil.test'),
    MPD.replace('<SegmentTemplate', '<ContentProtection/><SegmentTemplate'),
])
def test_unsafe_or_non_lossless_manifests_are_refused(manifest):
    with pytest.raises(ValueError):
        audio._segments(manifest)


def test_a_billion_laughs_manifest_is_refused_not_expanded():
    """The reason the nosec on _segments is honest: expat caps entity expansion."""
    entities = '<!ENTITY lol0 "lol">' + "".join(
        f'<!ENTITY lol{n} "{f"&lol{n - 1};" * 10}">' for n in range(1, 10))
    bomb = f'<?xml version="1.0"?><!DOCTYPE MPD [{entities}]><MPD>&lol9;</MPD>'
    with pytest.raises(ET.ParseError):
        audio._segments(bomb)


@pytest.mark.parametrize("presentation,quality", [("PREVIEW", "LOSSLESS"), ("FULL", "HIGH")])
def test_preview_or_lossy_response_never_reaches_the_transfer(monkeypatch, tmp_path, presentation, quality):
    monkeypatch.setattr(audio, "resolve_tidal", lambda track_id: {
        "data": {"assetPresentation": presentation, "audioQuality": quality}})
    monkeypatch.setattr(audio.httpx, "Client", lambda **k: pytest.fail("audio must not be fetched"))
    path = tmp_path / "track.flac"
    with pytest.raises(RuntimeError, match="full lossless"):
        audio.download_tidal("123", path, 248)
    assert not path.exists()


def test_dash_download_is_local_to_ffmpeg_and_rejects_short_audio(monkeypatch, tmp_path):
    monkeypatch.setattr(audio, "resolve_tidal", lambda track_id: {"data": {
        "assetPresentation": "FULL", "audioQuality": "LOSSLESS",
        "manifest": base64.b64encode(MPD.encode()).decode(),
    }})
    monkeypatch.setattr(audio, "_fetch", lambda client, url, deadline: url.rsplit("/", 1)[-1].encode() + b"\n")
    def assemble(command, **kwargs):
        input_path = Path(command[command.index("-i") + 1])
        assert input_path.read_bytes() == b"init.mp4\n5.mp4\n6.mp4\n7.mp4\n"
        Path(command[-1]).write_bytes(b"test-audio")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(audio.subprocess, "run", assemble)
    monkeypatch.setattr(audio, "verify_length", lambda path, **_: (True, "", 30.0))
    monkeypatch.setattr(audio, "FLAC", lambda path: SimpleNamespace(info=SimpleNamespace(
        bits_per_sample=16, sample_rate=44100, length=30)))
    path = tmp_path / "track.flac"
    with pytest.raises(RuntimeError, match="duration"):
        audio.download_tidal("123", path, 248)
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.slow
def test_live_zarz_search(api, base_url):
    response = api.post(f"{base_url}/api/search", json={
        "query": "Daft Punk Get Lucky", "source": "zarz", "limit": 5,
    }, timeout=45)
    assert response.status_code == 200, response.text
    results = response.json().get("results") or []
    assert results and all(item["source"] == "zarz" for item in results)
    assert any("Daft Punk" in item.get("channel", "") for item in results)


@pytest.mark.slow
def test_live_zarz_preview_is_a_short_tidal_clip(api, base_url):
    response = api.get(f"{base_url}/api/preview/zarz_20115564", params={
        "source": "zarz", "url": "zarz://tidal/20115564"}, timeout=30)
    assert response.status_code == 200, response.text
    clip = httpx.get(response.json()["url"], timeout=30)
    assert clip.status_code == 200 and clip.headers["content-type"] == "audio/mpeg"
    assert 0 < len(clip.content) < 2_000_000


def test_zarz_source_toggle_saves_and_restores(api, base_url):
    original = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]["source_zarz_enabled"]
    try:
        response = api.put(f"{base_url}/api/settings", json={"source_zarz_enabled": not original}, timeout=10)
        assert response.status_code == 200
        current = api.get(f"{base_url}/api/settings", timeout=10).json()["settings"]
        assert current["source_zarz_enabled"] is not original
    finally:
        api.put(f"{base_url}/api/settings", json={"source_zarz_enabled": original}, timeout=10).raise_for_status()
