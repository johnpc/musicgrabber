"""Direct Zarz integration: session reuse, exact signed bodies, and honest audio."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import xml.etree.ElementTree as ET

import httpx
import pytest

from sources import zarz as source
from toolkit import tidal_search
from toolkit import zarz as audio
from toolkit import zarz_amazon as amazon_audio
from toolkit import zarz_amazon_session as amazon_session
from toolkit import zarz_session as session


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setattr(session, "DB_PATH", tmp_path / "music.db")
    monkeypatch.setattr(session, "_retry_at", 0)
    monkeypatch.setattr(session, "_rate_limited_until", 0)
    monkeypatch.setattr(session, "_refresh_retry_at", 0)
    data = {"install_id": "test-install", "session_id": "test-session",
            "session_secret": "test-secret",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()}
    return data


@pytest.fixture(autouse=True)
def tidal_auth_offline(monkeypatch):
    """Local tests never send a developer grant to Tidal."""
    def offline(*args, **kwargs):
        pytest.fail("unexpected Tidal grant")

    monkeypatch.setattr(source, "TIDAL_CLIENT_ID", "")
    monkeypatch.setattr(source, "TIDAL_CLIENT_SECRET", "")
    monkeypatch.setattr(source, "_catalogue_token", ("", 0.0))
    monkeypatch.setattr(source, "_catalogue_retry_at", 0.0)
    monkeypatch.setattr(source.httpx, "post", offline)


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


def test_browser_borrows_scratch_home_when_its_own_is_not_writable(monkeypatch):
    """GitLab #113: rootless Podman gives a user with no account the read-only code directory."""
    homes = []
    class Process:
        returncode = 0
        def __init__(self, command, **kwargs):
            homes.append((kwargs["env"]["HOME"], kwargs["cwd"]))
        def communicate(self, timeout):
            return '{"grant":"private-grant"}\n', ""
    monkeypatch.setattr(session.subprocess, "Popen", Process)
    monkeypatch.setenv("HOME", "/nonexistent/musicgrabber-home")
    assert session._browser_grant("challenge-id") == "private-grant"
    assert homes[0][0] == homes[0][1]
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    session._browser_grant("challenge-id")
    assert homes[1][0] == tempfile.gettempdir()


def test_failed_verification_logs_why_without_the_live_link(monkeypatch, capsys):
    class Process:
        returncode = 1
        def __init__(self, command, **kwargs):
            pass
        def communicate(self, timeout):
            return ('{"error":"Zarz browser verification failed","reason":"the Turnstile checkbox never ticked"}\n',
                    "loading https://api.zarz.moe/v1/challenge?id=secret-challenge\nTrace/breakpoint trap\n")
    monkeypatch.setattr(session.subprocess, "Popen", Process)
    with pytest.raises(RuntimeError, match="verification failed"):
        session._browser_grant("challenge-id")
    logged = capsys.readouterr().out
    assert "never ticked" in logged and "Trace/breakpoint trap" in logged
    assert "secret-challenge" not in logged and "<link>" in logged


def test_timed_out_verification_logs_what_the_browser_said(monkeypatch, capsys):
    class Process:
        returncode = None
        pid = 0
        calls = 0
        def __init__(self, command, **kwargs):
            pass
        def communicate(self, timeout=None):
            Process.calls += 1
            if Process.calls == 1:
                raise session.subprocess.TimeoutExpired("zarz_auth", timeout)
            return "", "mkdir: cannot create directory '/opt/musicgrabber/.local': Permission denied\n"
    monkeypatch.setattr(session.subprocess, "Popen", Process)
    monkeypatch.setattr(session.os, "killpg", lambda *a: None)
    with pytest.raises(RuntimeError, match="timed out"):
        session._browser_grant("challenge-id")
    assert "Permission denied" in capsys.readouterr().out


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


def test_a_rate_limit_says_so_in_plain_english(state):
    with pytest.raises(session.RateLimited) as limited:
        session._response(httpx.Response(429, headers={"Retry-After": "300"}), "/tickets")
    # The log keeps its own terms; the Queue gets a sentence.
    assert "Zarz rate limit" in str(limited.value)
    assert limited.value.plain.startswith("Zarz is rate-limiting MusicGrabber right now. Try again in about 5 minutes")
    assert session.verification_status()["rate_limited_until"] >= time.time() + 299


def test_while_rate_limited_nothing_is_asked_and_the_reason_holds(state, monkeypatch):
    monkeypatch.setattr(session, "_rate_limited_until", time.time() + 61)
    monkeypatch.setattr(session, "_retry_at", time.time() + 61)
    with pytest.raises(session.RateLimited) as limited:
        session._session()
    assert "about 2 minutes" in limited.value.plain


def test_a_failed_verification_cool_down_is_not_called_a_rate_limit(state, monkeypatch):
    monkeypatch.setattr(session, "_retry_at", time.time() + 300)
    with pytest.raises(RuntimeError) as cooling:
        session._session()
    assert not isinstance(cooling.value, session.RateLimited)
    assert "rate limit" not in str(cooling.value)
    assert session.verification_status()["rate_limited_until"] == 0


def test_rate_limit_respects_gateway_retry_after(state):
    with pytest.raises(RuntimeError, match="7200"):
        session._response(httpx.Response(429, headers={"Retry-After": "7200"}), "/tickets")
    assert session._retry_at >= time.time() + 7199


def test_unavailable_tidal_provider_reports_the_route_without_upstream_text(state, monkeypatch):
    session._save(state)
    monkeypatch.setattr(session.httpx, "post", lambda *a, **k: httpx.Response(503, json={
        "code": "PROVIDER_UNAVAILABLE", "error": "private upstream detail",
    }))
    with pytest.raises(RuntimeError, match="Tidal download service is temporarily unavailable") as failure:
        session._post(state, "/dl/tid", {})
    assert "/v2/dl/tid, HTTP 503, PROVIDER_UNAVAILABLE" in str(failure.value)
    assert "private upstream detail" not in str(failure.value)
    assert session._load() == state


@pytest.mark.parametrize(("retry_after", "recovers", "waits"), [
    ("10", True, [10]), ("10", False, [10]), ("60", False, []),
])
def test_provider_retry_uses_the_same_ticket_once(state, monkeypatch, retry_after, recovers, waits):
    session._save(state)
    calls = []
    slept = []

    def post(url, *, content, headers, timeout):
        calls.append((url, content, headers.get("X-Zarz-Ticket")))
        if url.endswith("/tickets"):
            return httpx.Response(200, json={"ticket_id": "same-ticket"})
        if recovers and len(calls) == 3:
            return httpx.Response(200, json={"data": {"available": True}})
        return httpx.Response(503, headers={"Retry-After": retry_after}, json={
            "code": "PROVIDER_UNAVAILABLE", "retryable": True, "retry_mode": "same_operation",
        })

    monkeypatch.setattr(session.httpx, "post", post)
    monkeypatch.setattr(session.time, "sleep", slept.append)
    if recovers:
        assert session.resolve_tidal("123") == {"data": {"available": True}}
    else:
        with pytest.raises(RuntimeError, match="Tidal download service is temporarily unavailable"):
            session.resolve_tidal("123")

    assert slept == waits
    assert len(calls) == 2 + len(waits)
    assert calls[0][0].endswith("/tickets")
    assert calls[1][0].endswith("/dl/tid")
    assert calls[1][2] == "same-ticket"
    if waits:
        assert calls[2] == calls[1]


def test_revoked_gateway_session_is_cleared_but_provider_auth_failure_is_not(state, monkeypatch):
    session._save(state)
    monkeypatch.setattr(session.httpx, "post", lambda *a, **k:
                        httpx.Response(401, json={"error": "provider subscription expired"}))
    with pytest.raises(RuntimeError, match=r"refused the request \(/v2/tickets, HTTP 401\)"):
        session._post(state, "/tickets", {})
    assert session._load() == state
    monkeypatch.setattr(session.httpx, "post", lambda *a, **k:
                        httpx.Response(401, json={"code": "SESSION_REVOKED"}))
    with pytest.raises(RuntimeError, match="needs browser verification"):
        session._post(state, "/tickets", {})
    assert session._load() == {"install_id": state["install_id"]}
    assert session._retry_at > time.time()


@pytest.mark.parametrize("gateway", [session, amazon_session])
def test_gateway_errors_show_the_step_and_only_recognised_codes(gateway, state, monkeypatch):
    response = httpx.Response(400, json={"code": "INVALID_CODEC", "message": "PRIVATE_DETAIL"})
    monkeypatch.setattr(gateway.httpx, "post", lambda *args, **kwargs: response)
    with pytest.raises(RuntimeError, match=r"Zarz stream lookup.*HTTP 400, INVALID_CODEC") as failure:
        gateway._post(state, "/dl/test", {})
    assert "PRIVATE_DETAIL" not in str(failure.value)

    response = httpx.Response(400, json={"code": "PRIVATE_DETAIL"})
    with pytest.raises(RuntimeError, match=r"Zarz download ticket.*HTTP 400\)") as failure:
        gateway._post(state, "/tickets", {})
    assert "PRIVATE_DETAIL" not in str(failure.value)

    def time_out(*args, **kwargs):
        raise httpx.ReadTimeout("PRIVATE_DETAIL")

    monkeypatch.setattr(gateway.httpx, "post", time_out)
    with pytest.raises(RuntimeError, match="Zarz verification timed out") as failure:
        gateway._exchange("install", "grant")
    assert "PRIVATE_DETAIL" not in str(failure.value)


def test_a_session_revoked_at_the_gateway_reverifies_and_saves_the_download(state, monkeypatch):
    """Backlog 2026-12-04: a 428 on a session that still looked live used to fail
    that download and leave the re-verifying to the next one."""
    session._save(state)
    fresh = {**state, "session_id": "fresh-session", "session_secret": "fresh-secret"}
    calls = []

    def post(url, **kwargs):
        calls.append(url.rsplit("/v2", 1)[-1])
        if url.endswith("/session/exchange"):
            return httpx.Response(200, json=fresh)
        if url.endswith("/tickets"):
            return httpx.Response(200, json={"ticket_id": f"ticket-{len(calls)}"})
        if calls.count("/dl/tid") == 1:
            return httpx.Response(428, json={"code": "VERIFICATION_REQUIRED"})
        return httpx.Response(200, json={"data": {"available": True}})

    monkeypatch.setattr(session.httpx, "post", post)
    monkeypatch.setattr(session.httpx, "get", lambda *a, **k: httpx.Response(200, json={"challenge_id": "c"}))
    monkeypatch.setattr(session, "_browser_grant", lambda challenge: "grant")
    assert session.resolve_tidal("123") == {"data": {"available": True}}
    assert calls == ["/tickets", "/dl/tid", "/session/exchange", "/tickets", "/dl/tid"]
    assert session._load()["session_id"] == "fresh-session"


def test_a_revoked_session_is_retried_once_not_forever(state, monkeypatch):
    session._save(state)
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        if url.endswith("/session/exchange"):
            return httpx.Response(200, json=state)
        return httpx.Response(428, json={"code": "VERIFICATION_REQUIRED"})

    monkeypatch.setattr(session.httpx, "post", post)
    monkeypatch.setattr(session.httpx, "get", lambda *a, **k: httpx.Response(200, json={"challenge_id": "c"}))
    monkeypatch.setattr(session, "_browser_grant", lambda challenge: "grant")
    with pytest.raises(RuntimeError, match="needs browser verification"):
        session.resolve_tidal("123")
    assert sum(url.endswith("/tickets") for url in calls) == 2
    assert session._retry_at > time.time()  # and the cool-down stands afterwards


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
    monkeypatch.setattr(source, "_catalogue_api_search", lambda *args, **kwargs: (
        [track, {**track, "id": 124, "audioQuality": "HIGH"}], [],
    ))
    monkeypatch.setattr(tidal_search, "search", lambda *args, **kwargs: pytest.fail("API search answered"))
    results = source.search("Daft Punk Get Lucky", 5)
    assert len(results) == 1
    assert results[0]["title"] == "Get Lucky (Radio Edit)"
    assert source.SOURCE.estimate_tier(results[0]) == (5, False)
    assert source.SOURCE.owns_url(results[0]["source_url"])


def test_browser_reads_only_the_completed_response_to_its_search():
    def event(method, **params):
        return {"message": json.dumps({"message": {"method": method, "params": params}})}

    def received(request_id, url):
        return event("Network.responseReceived", requestId=request_id, response={"url": url, "status": 200})

    batches = iter([
        [
            received("wrong", "https://tidal.com/v2/client-search/?query=other"),
            received("suggestions", "https://tidal.com/v2/client-search/suggestions?query=Bj%C3%B6rk"),
            received("foreign", "https://other.example/v2/client-search/?query=Bj%C3%B6rk"),
            received("failed", "https://tidal.com/v2/client-search/?query=Bj%C3%B6rk"),
            received("search", "https://tidal.com/v2/client-search/?query=Bj%C3%B6rk"),
            event("Network.loadingFailed", requestId="failed"),
        ],
        [event("Network.loadingFinished", requestId=rid)
         for rid in ("wrong", "suggestions", "foreign", "failed", "search")],
    ])
    empty_answer = {"tracks": {"items": []}, "albums": {"items": []}}

    def body(method, params):
        assert method == "Network.getResponseBody" and params == {"requestId": "search"}
        return {"body": json.dumps(empty_answer), "base64Encoded": False}

    driver = SimpleNamespace(get_log=lambda name: next(batches), execute_cdp_cmd=body)
    pending = set()
    assert tidal_search._search_response(driver, "Björk", pending) is None
    assert tidal_search._search_response(driver, "Björk", pending) == empty_answer


def test_search_browser_reads_its_reply_amid_driver_output(monkeypatch):
    answer = {"tracks": {"items": []}, "albums": {"items": []}}

    def communicate(query, *, timeout):
        assert query == "Björk 🌱" and timeout == 2
        return f'driver started\n{json.dumps({"result": answer})}\n{{}}\ndriver stopped\n', None

    def popen(command, **kwargs):
        assert command[-2:] == ["-m", "toolkit.tidal_search"]
        assert kwargs["encoding"] == "utf-8"
        return nullcontext(SimpleNamespace(returncode=0, communicate=communicate))

    monkeypatch.setattr(tidal_search.subprocess, "Popen", popen)
    assert tidal_search.search("Björk 🌱", timeout=2) == answer


def test_search_browser_reports_missing_reply_on_abnormal_exit(monkeypatch):
    process = SimpleNamespace(returncode=1, communicate=lambda *args, **kwargs: ('{}\n[]\n', None))
    monkeypatch.setattr(tidal_search.subprocess, "Popen", lambda *args, **kwargs: nullcontext(process))
    with pytest.raises(tidal_search.TidalSearchError, match="returned no reply"):
        tidal_search.search("Björk")


def test_search_browser_kills_the_process_group_at_its_deadline(monkeypatch):
    signals = []

    def communicate(query, *, timeout):
        raise tidal_search.subprocess.TimeoutExpired("tidal_search", timeout)

    process = SimpleNamespace(pid=123, communicate=communicate)
    monkeypatch.setattr(tidal_search.subprocess, "Popen", lambda *args, **kwargs: nullcontext(process))
    monkeypatch.setattr(tidal_search.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    with pytest.raises(tidal_search.TidalSearchError, match="timed out"):
        tidal_search.search("Björk", timeout=1)
    assert signals == [(123, tidal_search.signal.SIGKILL)]


def _tidal_closed_to(monkeypatch, closed):
    """Tidal answering 401 "A user is required" to the named tokens; the tokens asked, in order."""
    monkeypatch.setattr(source, "_token", source.TIDAL_API_TOKENS[0])
    asked = []
    def get(url, headers=None, **kwargs):
        token = headers["X-Tidal-Token"]
        asked.append(token)
        request = httpx.Request("GET", url)
        if token in closed:
            return httpx.Response(401, json={"subStatus": 6007}, request=request)
        return httpx.Response(200, json={"items": []}, request=request)
    monkeypatch.setattr(source.httpx, "get", get)
    return asked


def test_a_token_tidal_closes_gives_way_to_the_next_and_the_winner_is_kept(monkeypatch):
    first, second, third = source.TIDAL_API_TOKENS
    asked = _tidal_closed_to(monkeypatch, {first, second})
    assert source._get("/tracks/1") == {"items": []}
    assert asked == [first, second, third]
    source._get("/tracks/2")
    assert asked[3:] == [third]   # not the two closed ones, again, for every search


def test_every_token_closed_still_reports_the_401(monkeypatch):
    asked = _tidal_closed_to(monkeypatch, set(source.TIDAL_API_TOKENS))
    with pytest.raises(httpx.HTTPStatusError) as raised:
        source._get("/tracks/1")
    assert raised.value.response.status_code == 401
    assert asked == list(source.TIDAL_API_TOKENS)


def test_an_answer_other_than_401_is_not_asked_again_with_another_token(monkeypatch):
    calls = []
    def get(url, headers=None, **kwargs):
        calls.append(headers["X-Tidal-Token"])
        return httpx.Response(404, json={}, request=httpx.Request("GET", url))
    monkeypatch.setattr(source, "_token", source.TIDAL_API_TOKENS[0])
    monkeypatch.setattr(source.httpx, "get", get)
    with pytest.raises(httpx.HTTPStatusError):
        source._get("/tracks/1")
    assert calls == [source.TIDAL_API_TOKENS[0]]


@pytest.fixture
def developer_api(monkeypatch):
    """Tidal's documented token and JSON:API search responses, with no network."""
    calls = []
    api = SimpleNamespace(calls=calls, lifetime=3600, status=200)
    monkeypatch.setattr(source, "TIDAL_CLIENT_ID", "example-app")
    monkeypatch.setattr(source, "TIDAL_CLIENT_SECRET", "example-secret")

    def identifier(kind, resource_id):
        return {"type": kind, "id": resource_id}

    artist = {**identifier("artists", "10"), "attributes": {"name": "Nirvana"}}
    cover = {**identifier("artworks", "11"), "attributes": {"files": [
        {"href": "https://resources.tidal.com/images/example/320x320.jpg"},
    ]}}
    album = {**identifier("albums", "12"), "attributes": {"title": "Nevermind", "releaseDate": "1991-09-24"},
             "relationships": {"artists": {"data": [identifier("artists", "10")]},
                               "coverArt": {"data": [identifier("artworks", "11")]}}}
    track = {**identifier("tracks", "13"), "attributes": {
        "title": "Lithium", "version": "Remastered", "duration": "PT4M17.25S", "mediaTags": ["HIRES_LOSSLESS"],
    }, "relationships": {"artists": {"data": [identifier("artists", "10")]},
                         "albums": {"data": [identifier("albums", "12")]}}}
    api.document = {
        "data": [{**identifier("searchResults", "opaque-id"), "relationships": {
            "tracks": {"data": [identifier("tracks", "13")]},
            "albums": {"data": [identifier("albums", "12")]},
        }}],
        "included": [cover, artist, album, track],
    }

    def post(url, *, auth, data, timeout):
        request = httpx.Request("POST", url)
        assert url == source.TIDAL_AUTH_URL
        assert auth == ("example-app", "example-secret")
        assert data == {"grant_type": "client_credentials"}
        token = f"token-{len(calls)}"
        calls.append(("grant", token, timeout))
        return httpx.Response(200, request=request, json={"access_token": token, "expires_in": api.lifetime})

    def get(url, *, params, headers, timeout):
        request = httpx.Request("GET", url)
        assert url == source.TIDAL_CATALOGUE_URL + "/searchResults"
        assert params["filter[query]"] == "nirvana lithium"
        assert params["countryCode"] == source.TIDAL_API_COUNTRY
        assert headers["Accept"] == "application/vnd.api+json"
        calls.append(("search", headers["Authorization"], timeout))
        api.include = params["include"]
        status = api.status() if callable(api.status) else api.status
        return httpx.Response(status, request=request, json=api.document)

    monkeypatch.setattr(source.httpx, "post", post)
    monkeypatch.setattr(source.httpx, "get", get)
    return api


def test_developer_api_is_primary_and_preserves_search_metadata(developer_api, monkeypatch):
    monkeypatch.setattr(tidal_search, "search", lambda *a, **kw: pytest.fail("unexpected browser search"))
    results = source.search("nirvana lithium", 5)
    assert len(results) == 1
    result = results[0]
    assert result["source_url"] == "zarz://tidal/13"
    assert result["title"] == "Lithium (Remastered)" and result["channel"] == "Nirvana"
    assert result["duration"] == "4:17" and result["album"] == "Nevermind"
    assert result["thumbnail"] == "https://resources.tidal.com/images/example/320x320.jpg"
    assert developer_api.include == "tracks.artists,tracks.albums.coverArt"

    tracks, albums = source._catalogue_items("nirvana lithium", 5, deep=True)
    assert tracks[0]["id"] == 13 and tracks[0]["album"]["id"] == 12
    assert albums[0]["artists"] == [{"name": "Nirvana"}]
    assert developer_api.include.endswith(",albums.artists")
    assert [call[0] for call in developer_api.calls] == ["grant", "search", "search"]


def test_short_lived_catalogue_token_is_replaced_before_expiry(developer_api, monkeypatch):
    developer_api.lifetime = 30
    now = 100
    monkeypatch.setattr(source, "time", SimpleNamespace(monotonic=lambda: now))
    source.search("nirvana lithium", 5)
    now += 14
    source.search("nirvana lithium", 5)
    now += 2
    source.search("nirvana lithium", 5)
    assert [call[0] for call in developer_api.calls] == ["grant", "search", "search", "grant", "search"]


@pytest.mark.parametrize("status, browser_expected", [(401, True), (200, False)])
def test_developer_api_renews_once_after_401(developer_api, monkeypatch, status, browser_expected):
    replies = iter((401, status))
    developer_api.status = lambda: next(replies)
    browser_calls = []
    monkeypatch.setattr(tidal_search, "search", lambda query, **kw: browser_calls.append(query) or {
        "tracks": {"items": []}, "albums": {"items": []},
    })
    source.search("nirvana lithium", 5)
    assert bool(browser_calls) is browser_expected
    assert [call[:2] for call in developer_api.calls] == [
        ("grant", "token-0"), ("search", "Bearer token-0"),
        ("grant", "token-2"), ("search", "Bearer token-2"),
    ]


def test_developer_api_auth_and_search_share_the_direct_search_budget(developer_api, monkeypatch):
    post = source.httpx.post
    now = 100

    def slow_post(url, **kwargs):
        nonlocal now
        now += 2
        return post(url, **kwargs)

    monkeypatch.setattr(source, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(source.httpx, "post", slow_post)
    source.search("nirvana lithium", 5)
    assert [call[2] for call in developer_api.calls] == [3, 1]


def test_refused_developer_app_uses_browser_and_pauses_grant_retries(developer_api, monkeypatch):
    posts = []
    browser_calls = []
    now = 100

    def post(url, **kwargs):
        posts.append(url)
        return httpx.Response(400, request=httpx.Request("POST", url), json={"error": "invalid_client"})

    monkeypatch.setattr(source, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(source.httpx, "post", post)
    monkeypatch.setattr(tidal_search, "search", lambda query, **kw: browser_calls.append(query) or {
        "tracks": {"items": []}, "albums": {"items": []},
    })
    source.search("nirvana lithium", 5)
    source.search("nirvana lithium", 5)
    assert len(posts) == 1 and len(browser_calls) == 2
    now += source.TIDAL_AUTH_RETRY_DELAY
    source.search("nirvana lithium", 5)
    assert len(posts) == 2 and len(browser_calls) == 3
    assert developer_api.calls == []


@pytest.mark.parametrize("status, document", [
    (200, {"data": [{"type": "searchResults", "relationships": {"tracks": {"data": []}}}]}),
    (429, {}),
])
def test_empty_or_rate_limited_search_does_not_open_a_browser(developer_api, monkeypatch, status, document):
    developer_api.status = status
    developer_api.document = document
    monkeypatch.setattr(tidal_search, "search", lambda *args, **kwargs: pytest.fail("unexpected browser"))
    assert source.search("nirvana lithium", 5) == []


@pytest.mark.parametrize("status, document", [(200, {}), (200, []), (503, {})])
def test_unavailable_developer_api_uses_browser(developer_api, monkeypatch, status, document):
    developer_api.status = status
    developer_api.document = document
    monkeypatch.setattr(tidal_search, "search", lambda *args, **kwargs: {
        "tracks": {"items": [_track_on(1, "Lithium", 2, "Nevermind", artist="Nirvana")]},
        "albums": {"items": []},
    })
    assert [item["video_id"] for item in source.search("nirvana lithium", 1)] == ["zarz_1"]


@pytest.mark.parametrize("mode", ["search", "search_deep"])
def test_without_developer_credentials_search_uses_the_browser(monkeypatch, mode):
    monkeypatch.setattr(source.httpx, "get", lambda *a, **kw: pytest.fail("unexpected catalogue request"))

    def browser(query, *, timeout):
        assert query == "nirvana lithium"
        assert timeout == source.TIMEOUT_TIDAL_BROWSER_SEARCH
        return {"tracks": {"items": [_track_on(1, "Lithium", 2, "Nevermind", artist="Nirvana")]},
                "albums": {"items": []}}

    monkeypatch.setattr(tidal_search, "search", browser)
    assert [item["video_id"] for item in getattr(source, mode)("nirvana lithium", 5)] == ["zarz_1"]


def test_health_fails_when_search_is_closed_even_though_lookups_live(monkeypatch):
    monkeypatch.setattr(source.httpx, "get", lambda *a, **k: httpx.Response(
        200, json={"services": {"tidal": {"ok": True}}}, request=httpx.Request("GET", "https://x")))
    monkeypatch.setattr(source, "_get", lambda *a, **kw: {"id": 1})

    def blocked(query, **params):
        raise tidal_search.TidalSearchError("Tidal blocked the search browser")
    monkeypatch.setattr(tidal_search, "search", blocked)
    assert source.health() == (False, "Tidal catalogue search is unavailable")
    monkeypatch.setattr(tidal_search, "search", lambda query, **params: {
        "tracks": {"items": [_track_on(1, "Lithium", 2, "Nevermind", artist="Nirvana")]},
        "albums": {"items": []},
    })
    assert source.health() == (True, "")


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


@pytest.mark.parametrize("provider", ["Tidal", "Amazon"])
def test_media_http_error_keeps_status_and_drops_signed_url(monkeypatch, tmp_path, provider):
    if provider == "Tidal":
        url = "https://a.audio.tidal.com/track.flac?token=private"
        manifest = base64.b64encode(json.dumps({"codecs": "flac", "urls": [url]}).encode()).decode()
        monkeypatch.setattr(audio, "resolve_tidal", lambda track_id: {"data": {
            "assetPresentation": "FULL", "audioQuality": "LOSSLESS", "manifest": manifest,
        }})
        download = audio.download_tidal
    else:
        url = "https://a.audio.amazon.com/track.mp4?token=private"
        monkeypatch.setattr(amazon_audio, "_media", lambda asin, codec: (url, "unused", {}))
        download = amazon_audio.download_amazon

    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503)))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    path = tmp_path / "track.flac"
    with pytest.raises(RuntimeError, match=rf"Zarz {provider} audio transfer failed \(HTTP 503\)") as failure:
        download("123", path, 120)
    assert "token=private" not in str(failure.value)
    assert failure.value.__suppress_context__
    assert not path.exists()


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


# --- Deep search and pasted links (GitLab #112) ---------------------------------
# Tidal's track search returns Sade's "Is It a Crime" from compilations and live
# sets, never from Promise; its album search finds Promise straight away.

def _track_on(track_id, title, album_id, album_title, artist="Sade", quality="LOSSLESS"):
    return {"id": track_id, "title": title, "duration": 381, "audioQuality": quality,
            "artists": [{"name": artist}], "album": {"id": album_id, "title": album_title, "cover": None}}


def _album(album_id, title, artist="Sade"):
    return {"id": album_id, "title": title, "artists": [{"name": artist}]}


ALBUM_TRACKS = {
    149574907: [_track_on(1, "No Ordinary Love", 149574907, "Love Deluxe")],
    149575764: [_track_on(2, "Is It a Crime", 149575764, "The Best of Sade")],
    149575174: [_track_on(149575175, "Is It a Crime", 149575174, "Promise"),
                _track_on(4, "Crime", 149575174, "Promise"),
                _track_on(5, "The Sweetest Taboo", 149575174, "Promise")],
    149575150: [_track_on(6, "Is It a Crime", 149575150, "Lovers Rock")],
}


@pytest.fixture
def tidal(monkeypatch):
    """A Tidal catalogue in miniature, noting every request it is sent."""
    calls = []
    monkeypatch.setattr(source, "_albums_paused_until", 0.0)
    source._album_tracks.cache_clear()
    source._track.cache_clear()
    answer = {
        "tracks": {"items": [_track_on(6317385, "Is It a Crime (Remastered)", 6316995, "The Ultimate Collection")]},
        "albums": {"items": [
            _album(6316995, "The Ultimate Collection"),
            _album(149574907, "Love Deluxe"),
            _album(444479789, "Is it a Crime - Instrumental Beat", artist="Bobby Chulo"),
            _album(149575764, "The Best of Sade"),
            _album(149575174, "Promise"),
            _album(149575150, "Lovers Rock"),
        ]},
    }
    def search(query, limit, *, deep, deadline):
        calls.append("/search" if deep else "/search/tracks")
        return answer["tracks"]["items"], answer["albums"]["items"] if deep else []

    def catalogue(path, timeout=None, **params):
        calls.append(path)
        if path.startswith("/albums/"):
            return {"items": ALBUM_TRACKS.get(int(path.split("/")[2]), [])}
        raise AssertionError(f"unexpected request {path}")

    monkeypatch.setattr(source, "_catalogue_api_search", search)
    monkeypatch.setattr(source, "_get", catalogue)
    yield SimpleNamespace(calls=calls, answer=answer)
    source._album_tracks.cache_clear()
    source._track.cache_clear()


def test_deep_search_finds_the_album_release_the_track_search_leaves_out(tidal):
    results = source.search_deep("Sade - Is It A Crime", 30)
    ids = [item["video_id"] for item in results]
    assert "zarz_149575175" in ids, "the Promise release is the whole point"
    assert "zarz_6317385" in ids
    promise = next(item for item in results if item["video_id"] == "zarz_149575175")
    assert promise["album"] == "Promise" and promise["source_url"] == "zarz://tidal/149575175"


def test_deep_search_opens_album_results_from_the_browser(tidal, monkeypatch):
    def unavailable(*args, **kwargs):
        raise ValueError("Unexpected Tidal response")

    monkeypatch.setattr(source, "_catalogue_api_search", unavailable)
    monkeypatch.setattr(tidal_search, "search", lambda *args, **kwargs: tidal.answer)
    results = source.search_deep("Sade - Is It A Crime", 5)
    assert "zarz_149575175" in {item["video_id"] for item in results}
    assert "/albums/149575174/tracks" in tidal.calls


def test_deep_search_is_rationed(tidal):
    source.search_deep("Sade - Is It A Crime", 30)
    opened = [path for path in tidal.calls if path.startswith("/albums/")]
    # One search request for tracks and albums together, then at most three albums.
    assert tidal.calls[0] == "/search" and tidal.calls.count("/search") == 1
    assert len(opened) <= source.ZARZ_SEARCH_ALBUMS_MAX == 3
    # Never the album that already answered, nor another artist's.
    assert "/albums/6316995/tracks" not in opened
    assert "/albums/444479789/tracks" not in opened


def test_an_album_the_query_names_is_opened_first(tidal):
    source.search_deep("Sade Promise Is It A Crime", 30)
    assert [path for path in tidal.calls if path.startswith("/albums/")][0] == "/albums/149575174/tracks"


def test_a_word_of_the_query_is_not_the_song(tidal):
    titles = [item["title"] for item in source.search_deep("Sade Promise Is It A Crime", 30)]
    assert "Crime" not in titles and "The Sweetest Taboo" not in titles


def test_no_artist_named_means_no_albums_opened(tidal):
    source.search_deep("Is It A Crime", 30)
    assert tidal.calls == ["/search"]


def test_album_track_lists_are_asked_for_once(tidal):
    source.search_deep("Sade - Is It A Crime", 30)
    first = len(tidal.calls)
    source.search_deep("Sade - Is It A Crime", 30)
    assert tidal.calls[first:] == ["/search"]


def test_a_429_switches_album_lookups_off_for_the_cool_down(tidal, monkeypatch):
    def limited(path, timeout=None, **params):
        tidal.calls.append(path)
        response = httpx.Response(429, request=httpx.Request("GET", "https://api.tidal.com" + path))
        raise httpx.HTTPStatusError("429", request=response.request, response=response)
    monkeypatch.setattr(source, "_get", limited)
    results = source.search_deep("Sade - Is It A Crime", 30)
    assert [item["video_id"] for item in results] == ["zarz_6317385"], "the track search still answers"
    assert len([path for path in tidal.calls if path.startswith("/albums/")]) == 1
    tidal.calls.clear()
    source.search_deep("Sade - Is It A Crime", 30)
    assert tidal.calls == ["/search"]


def test_a_slow_album_ends_the_lookups(tidal, monkeypatch):
    def slow(path, timeout=None, **params):
        tidal.calls.append(path)
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(source, "_get", slow)
    assert source.search_deep("Sade - Is It A Crime", 30)
    assert len([path for path in tidal.calls if path.startswith("/albums/")]) == 1


def test_plain_search_stays_one_request(tidal):
    # Bulk imports call this once per track; it must never open albums.
    source.search("Sade - Is It A Crime", 30)
    assert tidal.calls == ["/search/tracks"]


@pytest.mark.parametrize("link", [
    "https://tidal.com/browse/track/149575175",
    "https://tidal.com/track/149575175",
    "https://tidal.com/track/149575175/u",
    "https://listen.tidal.com/track/149575175",
    "https://www.tidal.com/browse/track/149575175?u",
    "  https://tidal.com/browse/track/149575175  ",
])
def test_a_pasted_tidal_track_link_is_that_track(tidal, monkeypatch, link):
    monkeypatch.setattr(source, "_get", lambda path, timeout=None, **params:
                        _track_on(149575175, "Is It a Crime", 149575174, "Promise"))
    results = source.resolve_link(link)
    assert [item["video_id"] for item in results] == ["zarz_149575175"]
    assert results[0]["relevance_score"] > 0


@pytest.mark.parametrize("text", [
    "Sade - Is It A Crime", "https://tidal.com/browse/album/149575174",
    "https://evil.example/tidal.com/track/1", "https://tidal.com.evil.example/track/1",
    "zarz://tidal/149575175", "https://tidal.com/track/１２３",
    "https://tidal.com/track/149575175 and something else",
])
def test_anything_else_is_not_claimed_and_asks_nothing(tidal, text):
    assert source.resolve_link(text) is None
    assert tidal.calls == []


def test_a_link_to_nothing_usable_is_claimed_but_empty(tidal, monkeypatch):
    monkeypatch.setattr(source, "_get", lambda path, timeout=None, **params:
                        _track_on(7, "Lossy", 8, "Album", quality="HIGH"))
    assert source.resolve_link("https://tidal.com/track/7") == []
    def missing(path, timeout=None, **params):
        response = httpx.Response(404, request=httpx.Request("GET", "https://api.tidal.com" + path))
        raise httpx.HTTPStatusError("404", request=response.request, response=response)
    monkeypatch.setattr(source, "_get", missing)
    assert source.resolve_link("https://tidal.com/track/9") == []


@pytest.mark.slow
def test_live_zarz_finds_promise_and_answers_a_track_link(api, base_url):
    searched = api.post(f"{base_url}/api/search", json={
        "query": "Sade - Is It A Crime", "source": "zarz", "limit": 30}, timeout=60)
    assert searched.status_code == 200, searched.text
    assert "zarz_149575175" in [item["video_id"] for item in searched.json()["results"]]
    linked = api.post(f"{base_url}/api/search", json={
        "query": "https://tidal.com/browse/track/149575175", "source": "all", "limit": 15}, timeout=60)
    assert linked.status_code == 200, linked.text
    assert [item["video_id"] for item in linked.json()["results"]] == ["zarz_149575175"]


def test_the_oldest_albums_are_opened_first_whatever_order_tidal_chose(tidal):
    # Tidal once put Diamond Life, Love Deluxe and The Best of Sade ahead of
    # Promise, and a budget of three in its order never reached the original.
    tidal.answer["albums"]["items"] = [
        {**_album(149574907, "Love Deluxe"), "releaseDate": "1992-11-02"},
        {**_album(149575764, "The Best of Sade"), "releaseDate": "1994-10-31"},
        {**_album(149575150, "Lovers Rock"), "releaseDate": "2000-11-13"},
        {**_album(149575174, "Promise"), "releaseDate": "1985-11-04"},
    ]
    results = source.search_deep("Sade - Is It A Crime", 30)
    assert [path for path in tidal.calls if path.startswith("/albums/")][0] == "/albums/149575174/tracks"
    assert "zarz_149575175" in [item["video_id"] for item in results]


# ---------------------------------------------------------------------------
# Verification by hand (GitLab #113)
# ---------------------------------------------------------------------------

@pytest.fixture
def by_hand(state, monkeypatch):
    """A gateway that issues one challenge and swaps the right grant for a session."""
    calls = []
    monkeypatch.setattr(session, "_manual", {})
    def bootstrap(install_id):
        calls.append(("bootstrap", install_id))
        return {"challenge_id": "test-challenge"}
    def exchange(install_id, grant):
        calls.append(("exchange", install_id, grant))
        if grant != "good-grant-123":
            raise RuntimeError("Zarz refused the request (HTTP 400)")
        return {**state, "session_id": "fresh-session"}
    monkeypatch.setattr(session, "_bootstrap", bootstrap)
    monkeypatch.setattr(session, "_exchange", exchange)
    monkeypatch.setattr(session, "_browser_grant", lambda *a: pytest.fail("no browser for a person's verification"))
    return calls


def test_verification_by_hand_hands_out_the_challenge_link_and_keeps_the_old_session(state, by_hand):
    session._save({**state, "expires_at": "2000-01-01T00:00:00+00:00"})
    started = session.start_verification()
    assert started["url"] == f"{session.ZARZ_API_URL}/challenge?id=test-challenge"
    assert started["verified"] is False
    assert session._load()["session_id"] == "test-session"


@pytest.mark.parametrize("pasted", [
    "grant=good-grant-123",
    "https://example.invalid/callback?grant=good-grant-123&state=abc",
    "  good-grant-123\n",
    "grant%3Dgood-grant-123",
])
def test_whatever_the_page_gave_is_exchanged_for_the_same_installation(state, by_hand, monkeypatch, pasted):
    session._save({"install_id": "test-install"})
    monkeypatch.setattr(session, "_retry_at", time.time() + 300)
    session.start_verification()
    finished = session.finish_verification(pasted)
    assert finished["verified"] is True and finished["cooling_down"] is False
    assert by_hand[-1] == ("exchange", "test-install", "good-grant-123")
    assert session._load()["session_id"] == "fresh-session"


def test_verification_by_hand_refuses_junk_and_an_unstarted_challenge(state, by_hand):
    with pytest.raises(ValueError, match="Start a verification first"):
        session.finish_verification("grant=good-grant-123")
    session.start_verification()
    with pytest.raises(ValueError, match="does not look like"):
        session.finish_verification("<script>alert(1)</script>")
    with pytest.raises(RuntimeError, match="refused"):
        session.finish_verification("grant=wrong-grant-456")
    assert not any(call[0] == "exchange" and call[2] == "<script>alert(1)</script>" for call in by_hand)


def test_keep_alive_refreshes_a_live_session_near_expiry_and_never_verifies(state, monkeypatch):
    refreshed = []
    monkeypatch.setattr(session, "_post", lambda st, path, data, *a: refreshed.append(path) or {"expires_at": st["expires_at"]})
    monkeypatch.setattr(session, "_bootstrap", lambda *a: pytest.fail("keep_alive must never start a verification"))
    session._save(state)
    session.keep_alive()
    assert refreshed == []
    session._save({**state, "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()})
    session.keep_alive()
    assert refreshed == ["/session/refresh"]
    session._save({**state, "expires_at": "2000-01-01T00:00:00+00:00"})
    session.keep_alive()
    assert refreshed == ["/session/refresh"]


def test_verification_routes_are_for_admins_and_sources_that_have_one():
    from fastapi import HTTPException
    from routes import sources as routes
    admin = SimpleNamespace(state=SimpleNamespace(is_admin=True, user_id=None))
    peon = SimpleNamespace(state=SimpleNamespace(is_admin=False, user_id="someone"))
    with pytest.raises(HTTPException) as refused:
        routes.verification_status("zarz", peon)
    assert refused.value.status_code == 403
    with pytest.raises(HTTPException) as missing:
        routes.finish_verification("youtube", routes.VerificationAnswer(grant="grant=x"), admin)
    assert missing.value.status_code == 404
    assert source.SOURCE.verification is not None


def test_only_a_failed_browser_check_asks_for_a_person_until_verified(state, monkeypatch):
    monkeypatch.setattr(session, "_needs_person", False)
    # Zarz itself unreachable: nothing a person could tick would help.
    monkeypatch.setattr(session, "_bootstrap", lambda install_id: (_ for _ in ()).throw(httpx.ConnectError("offline")))
    with pytest.raises(httpx.ConnectError):
        session._session()
    assert session.verification_status()["needs_person"] is False

    monkeypatch.setattr(session, "_retry_at", 0)
    monkeypatch.setattr(session, "_bootstrap", lambda install_id: {"challenge_id": "challenge"})
    def refused(challenge_id):
        raise RuntimeError("Cloudflare said no")
    monkeypatch.setattr(session, "_browser_grant", refused)
    with pytest.raises(RuntimeError):
        session._session()
    assert session.verification_status()["needs_person"] is True

    session._keep("test-install", {key: state[key] for key in ("session_id", "session_secret", "expires_at")})
    assert session.verification_status()["needs_person"] is False


@pytest.mark.parametrize("path,status,code,retryable,missing", [
    ("/dl/tid", 404, "TRACK_NOT_FOUND", False, True),
    ("/dl/tid", 422, "TRACK_UNAVAILABLE", False, True),
    ("/dl/tid", 400, "TRACK_NOT_AVAILABLE", False, True),
    ("/dl/tid", 503, "TRACK_UNAVAILABLE", False, False),
    ("/dl/tid", 404, "TRACK_NOT_FOUND", True, False),
    ("/tickets", 404, "TRACK_NOT_FOUND", False, False),
    ("/dl/tid", 404, "UNKNOWN", False, False),
    ("/dl/tid", 404, None, False, True),
    ("/tickets", 404, None, False, False),
])
def test_only_a_permanently_missing_release_allows_a_new_ticket(path, status, code, retryable, missing):
    with pytest.raises(RuntimeError) as exc:
        session._response(httpx.Response(status, json={"code": code, "error": "Upstream request failed", "retryable": retryable}), path)
    assert isinstance(exc.value, session.TrackUnavailable) is missing


@pytest.mark.parametrize("change", [
    {"id": 1}, {"explicit": True}, {"explicit": None}, {"duration": 384},
    {"isrc": "USABC1234567"}, {"version": "Live"}, {"title": "Different"},
    {"artists": [{"name": "Other"}]}, {"audioQuality": "LOW"},
])
def test_missing_release_only_retries_a_verified_recording(monkeypatch, tmp_path, change):
    track = dict(_track_on(1, "Song", 3, "Album"), isrc="GBDUW0000059", explicit=False)
    monkeypatch.setattr(source, "_track", lambda key: track)
    calls = []

    def lookup(query, limit, **kwargs):
        if query == track["isrc"]:
            return [dict(track, id=2) | change], []
        assert query == "Song Sade"
        return [dict(track, id=4, duration=383)], []

    def missing(key, path, duration):
        calls.append((key, duration))
        raise session.TrackUnavailable("missing")

    monkeypatch.setattr(source, "_catalogue_items", lookup)
    monkeypatch.setattr(source, "download_tidal", missing)
    with pytest.raises(session.TrackUnavailable):
        source.download("zarz://tidal/1", tmp_path / "song.flac")
    assert calls == [("1", 381), ("4", 381)]


@pytest.mark.parametrize("details,expected", [
    ({"artists": [{"name": "Daft Punk"}], "releaseDate": "2013-05-20", "upc": "886443927087"},
     {"album_artist": "Daft Punk", "year": "2013", "barcode": "886443927087"}),
    ({"upc": "not a barcode"}, {"album_artist": "Daft Punk, Pharrell Williams"}),
    (httpx.ConnectError("no"), {"album_artist": "Daft Punk, Pharrell Williams"}),
])
def test_album_tags_come_from_the_album_not_the_tracks_guests(monkeypatch, details, expected):
    monkeypatch.setattr(source, "_track", lambda key: {
        "artists": [{"name": "Daft Punk"}, {"name": "Pharrell Williams"}],
        "album": {"id": 7, "title": "Random Access Memories"}})

    def get(path, **kwargs):
        assert path == "/albums/7"
        if isinstance(details, Exception):
            raise details
        return details

    monkeypatch.setattr(source, "_get", get)
    assert source.tags_of("zarz_1") == {"album": "Random Access Memories", **expected}
