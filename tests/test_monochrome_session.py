"""Monochrome's playback session: kept, renewed, refused, and pasted by hand."""

import json
import time

import httpx
import pytest

from toolkit import monochrome_session as playback

AUDIO = "https://apiv2.monochrome.st/track/154049681742106624"


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(playback, "DB_PATH", tmp_path / "music_grabber.db")
    monkeypatch.setattr(playback, "_retry_at", 0.0)
    monkeypatch.setattr(playback, "_needs_person", False)


def saved(session="live-session-0001", left=6 * 3600):
    playback._save({"session": session, "expires": time.time() + left})


def browser(monkeypatch, issued=("fresh-session-0002",)):
    """The challenge browser and the exchange, without either: count the runs."""
    runs = []
    sessions = iter(issued)

    def token():
        runs.append(1)
        value = next(sessions)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(playback, "_browser_token", token)
    monkeypatch.setattr(playback, "_exchange", lambda value: playback._keep(value, time.time() + 12 * 3600))
    return runs


def test_a_live_session_is_reused_without_a_browser(monkeypatch):
    saved()
    runs = browser(monkeypatch)
    assert playback.session() == "live-session-0001"
    assert runs == []


def test_a_session_near_expiry_is_renewed(monkeypatch):
    saved(left=10 * 60)
    runs = browser(monkeypatch)
    assert playback.session() == "fresh-session-0002"
    assert len(runs) == 1 and playback.verification_status()["verified"]


def test_a_failed_renewal_keeps_the_live_session_and_asks_for_a_person(monkeypatch):
    saved(left=10 * 60)
    runs = browser(monkeypatch, issued=(RuntimeError("refused"),))
    assert playback.session() == "live-session-0001"
    assert playback.session() == "live-session-0001"
    assert len(runs) == 1  # cooling down: no second browser
    assert playback._needs_person and not playback.verification_status()["needs_person"]


def test_no_session_and_a_refused_check_waits_for_a_person(monkeypatch):
    runs = browser(monkeypatch, issued=(RuntimeError("refused"),))
    with pytest.raises(RuntimeError, match="refused"):
        playback.session()
    with pytest.raises(playback.SessionUnavailable, match="Settings, Connections, Monochrome"):
        playback.session()
    assert len(runs) == 1
    status = playback.verification_status()
    assert status["needs_person"] and status["cooling_down"] and not status["verified"]


def test_only_monochromes_own_hosts_are_signed(monkeypatch):
    saved()
    assert playback.signed(AUDIO + "?s=stale") == AUDIO + "?s=live-session-0001"
    other = "https://indiachrome.pages.dev/s/abc?x=1"
    assert playback.signed(other) == other


def test_forget_drops_the_session(monkeypatch):
    saved()
    playback.forget()
    assert not playback.verification_status()["verified"]


def test_only_a_401_from_monochrome_is_a_session_refusal():
    def error(url, status):
        request = httpx.Request("GET", url)
        return httpx.HTTPStatusError("no", request=request, response=httpx.Response(status, request=request))

    assert playback.is_session_refusal(error(AUDIO, 401))
    assert not playback.is_session_refusal(error(AUDIO, 404))
    assert not playback.is_session_refusal(error("https://indiachrome.pages.dev/s/a", 401))


# ---- by hand -------------------------------------------------------------

def tried(monkeypatch, status=206):
    """The probe recording and the live test of a pasted session."""
    sent = []
    from toolkit import monochrome_tracks
    monkeypatch.setattr(monochrome_tracks, "find_track",
                        lambda *args: {"_stream_url": AUDIO, "duration": 238640})

    def get(url, params=None, **kwargs):
        sent.append(params["s"])
        return httpx.Response(status, request=httpx.Request("GET", url))

    monkeypatch.setattr(playback.httpx, "get", get)
    return sent


def test_start_sends_the_person_to_monochrome():
    assert playback.start_verification()["url"] == (
        "https://monochrome.st/track/x:jJX-34yA7aUZSQy44C_diOL9yLutHK_ot3IxEwT0m9g"
    )


def test_the_pasted_json_is_tried_and_kept(monkeypatch):
    sent = tried(monkeypatch)
    playback._needs_person = True
    expires = time.time() + 5 * 3600
    status = playback.finish_verification(json.dumps({"session": "pasted-session-03", "expires": expires}))
    assert sent == ["pasted-session-03"]
    assert status["verified"] and not status["needs_person"]
    assert playback._load() == {"session": "pasted-session-03", "expires": expires}


def test_a_bare_pasted_session_gets_monochromes_usual_twelve_hours(monkeypatch):
    tried(monkeypatch)
    playback.finish_verification('  "pasted-session-04"  ')
    assert 11.9 * 3600 < playback._left(playback._load()) <= 12 * 3600


@pytest.mark.parametrize("text, message", [
    ("", "does not look like"),
    ("grant=nonsense with spaces", "does not look like"),
    ('{"nope": 1}', "copy its whole value"),
    ('{"session": "old-session-0005", "expires": 1}', "already expired"),
])
def test_text_that_is_not_a_session_is_refused_before_asking_monochrome(monkeypatch, text, message):
    sent = tried(monkeypatch)
    with pytest.raises(ValueError, match=message):
        playback.finish_verification(text)
    assert sent == []


def test_a_session_monochrome_refuses_is_not_kept(monkeypatch):
    tried(monkeypatch, status=401)
    with pytest.raises(ValueError, match="did not accept"):
        playback.finish_verification("refused-session-06")
    assert not playback.verification_status()["verified"]


# ---- the source ----------------------------------------------------------

def test_monochrome_registers_its_verification():
    from sources import get
    verification = get("monochrome").verification
    assert verification.status is playback.verification_status
    assert verification.keep_alive is None  # renewing takes a browser; downloads do it


def test_a_refused_session_is_replaced_once_mid_download(monkeypatch, tmp_path):
    from sources import monochrome
    from toolkit import monochrome_tracks

    monkeypatch.setattr(monochrome, "_resolve_monochrome_stream_url", lambda *args, **kwargs: AUDIO)
    monkeypatch.setattr(monochrome_tracks, "stream_recording", lambda url: {"isrc": "X", "duration": 1})
    sessions = iter(["first-session-07", "second-session-08"])
    monkeypatch.setattr(playback, "session", lambda: next(sessions))
    forgotten = []
    monkeypatch.setattr(playback, "forget", lambda: forgotten.append(1))
    fetched = []

    def download(url, path, *args):
        fetched.append(url)
        if len(fetched) == 1:
            request = httpx.Request("GET", url)
            raise httpx.HTTPStatusError("401", request=request, response=httpx.Response(401, request=request))
        path.write_bytes(b"fLaC")

    monkeypatch.setattr(monochrome, "_download_monochrome_stream", download)
    path = monochrome.download_monochrome_track("monochrome://1?isrc=GBAYE9200070", tmp_path / "t.flac")

    assert path.read_bytes() == b"fLaC"
    assert [url.rsplit("s=", 1)[1] for url in fetched] == ["first-session-07", "second-session-08"]
    assert forgotten == [1]


def test_a_switched_off_monochrome_is_not_worth_a_browser_at_start_up(monkeypatch):
    from sources import monochrome
    monkeypatch.setattr(monochrome, "monochrome_enabled", lambda: False)
    monkeypatch.setattr("toolkit.monochrome_tracks.health", lambda: pytest.fail("no probe while off"))
    ok, detail = monochrome.download_leg_healthy()
    assert ok and "not probed" in detail


def test_a_switched_off_monochrome_with_a_session_is_still_probed(monkeypatch):
    from sources import monochrome
    saved()
    monkeypatch.setattr(monochrome, "monochrome_enabled", lambda: False)
    monkeypatch.setattr("toolkit.monochrome_tracks.health", lambda: (True, "probed"))
    assert monochrome.download_leg_healthy() == (True, "probed")
