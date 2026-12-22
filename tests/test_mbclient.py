"""The MusicBrainz queue: one request a second for the whole process, people first.

No network: httpx.Client is faked, and the gaps are shrunk to fractions of a
second so the suite does not spend its life waiting on manners.
"""
import asyncio
import contextvars
import os
import re
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from metadata import mbclient

REPO = Path(__file__).resolve().parent.parent


class _Resp:
    def __init__(self, status=200, content=b"{}"):
        # A status may bring headers with it: (503, {"retry-after": "1"})
        self.status_code, self.headers = status if isinstance(status, tuple) else (status, {})
        self.content = content


class _FakeHttp:
    """Stands in for httpx.Client, noting when each request went out and with what."""

    def __init__(self, statuses=None, delay=0.0):
        self.sent = []
        self.statuses = list(statuses or [])
        self.delay = delay
        self.lock = threading.Lock()

    def client(self, *a, **k):
        fake = self

        class _Client:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get(self, url, params=None, headers=None):
                with fake.lock:
                    fake.sent.append((time.monotonic(), url, dict(params or {}), dict(headers or {})))
                    status = fake.statuses.pop(0) if fake.statuses else 200
                if fake.delay:
                    time.sleep(fake.delay)
                return _Resp(status, url.encode())

        return _Client()


@pytest.fixture
def http(monkeypatch):
    fake = _FakeHttp()
    monkeypatch.setattr(mbclient.httpx, "Client", fake.client)
    return fake


def _in_threads(*calls):
    """Start each call in its own thread, a hair apart so arrival order is known."""
    threads = []
    for call in calls:
        t = threading.Thread(target=call)
        t.start()
        threads.append(t)
        time.sleep(0.02)
    for t in threads:
        t.join(5)


def test_requests_leave_one_interval_apart_across_threads(monkeypatch, http):
    monkeypatch.setattr(mbclient, "MB_REQUEST_INTERVAL", 0.1)
    _in_threads(*[lambda i=i: mbclient.mb_get(f"https://mb.test/{i}") for i in range(4)])

    times = sorted(t for t, *_ in http.sent)
    assert len(times) == 4
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert min(gaps) >= 0.09


def test_a_waiting_person_goes_ahead_of_background_work(monkeypatch, http):
    monkeypatch.setattr(mbclient, "MB_REQUEST_INTERVAL", 0.15)

    def as_person(url):
        ctx = contextvars.copy_context()
        ctx.run(mbclient._waiting_person.set, True)
        return lambda: ctx.run(mbclient.mb_get, url)

    _in_threads(
        lambda: mbclient.mb_get("https://mb.test/first"),       # takes the turn going
        lambda: mbclient.mb_get("https://mb.test/background"),  # queues
        as_person("https://mb.test/person"),                     # arrives later, goes first
    )

    assert [url for _, url, *_ in http.sent] == [
        "https://mb.test/first", "https://mb.test/person", "https://mb.test/background",
    ]


def test_a_503_slows_everyone_and_a_success_clears_it(monkeypatch, http):
    monkeypatch.setattr(mbclient, "MB_BACKOFF_START", 0.1)
    monkeypatch.setattr(mbclient, "MB_BACKOFF_MAX", 0.3)
    http.statuses = [503, 503, 503, 200, 200]

    pauses = []
    for _ in range(5):
        before = time.monotonic()
        mbclient.mb_get("https://mb.test/x")
        pauses.append(time.monotonic() - before)

    # Each request waits out the pause the 503 before it earned: none, 0.1, 0.2,
    # then the 0.3 ceiling; the 200 after that cleared it, so the last goes at once.
    assert pauses[0] < 0.05
    assert 0.09 <= pauses[1] < 0.2
    assert 0.19 <= pauses[2] < 0.3
    assert 0.29 <= pauses[3] < 0.45
    assert pauses[4] < 0.05


_FULL = (503, {"retry-after": "0.1", "x-ratelimit-zone": "global", "x-ratelimit-who": "global"})
_SEARCH_FULL = (503, {"retry-after": "0.1", "x-ratelimit-zone": "search", "x-ratelimit-who": "search-shed"})


def test_a_full_server_is_asked_again_when_it_says_so(monkeypatch, http):
    """Seen live 2026-12-22: half of everyone's requests refused, "retry-after: 1".

    Treating that as our own speeding doubled a pause for the whole app to 16s,
    and anybody waiting on a page was told to go away.
    """
    monkeypatch.setattr(mbclient, "MB_BACKOFF_START", 5)
    monkeypatch.setattr(mbclient, "MB_BACKOFF_MAX", 16)
    http.statuses = [_FULL, _SEARCH_FULL, 200]

    before = time.monotonic()
    assert mbclient.mb_get("https://mb.test/x").status_code == 200
    assert 0.19 <= time.monotonic() - before < 1
    assert mbclient._queue._backoff == 0


def test_a_server_that_stays_full_is_not_asked_for_ever(monkeypatch, http):
    monkeypatch.setattr(mbclient, "MB_BACKOFF_MAX", 16)
    http.statuses = [_FULL] * 10

    assert mbclient.mb_get("https://mb.test/x").status_code == 503
    assert len(http.sent) == 1 + mbclient.MB_FULL_EXTRA_TRIES


@pytest.mark.parametrize("headers", [
    {"retry-after": "0.1", "x-ratelimit-who": "203.0.113.7"},  # us, by address
    {"x-ratelimit-who": "global"},                             # no word on when
    {"retry-after": "Wed, 23 Dec 2026 08:00:00 GMT", "x-ratelimit-who": "global"},
    {"retry-after": "3600", "x-ratelimit-who": "global"},
])
def test_any_other_refusal_still_slows_the_queue(monkeypatch, http, headers):
    monkeypatch.setattr(mbclient, "MB_BACKOFF_START", 0.1)
    monkeypatch.setattr(mbclient, "MB_BACKOFF_MAX", 16)
    http.statuses = [(503, headers)]

    assert mbclient.mb_get("https://mb.test/x").status_code == 503
    assert len(http.sent) == 1
    assert mbclient._queue._backoff == 0.1


def test_a_person_hears_busy_quickly_while_background_work_waits(monkeypatch, http):
    monkeypatch.setattr(mbclient, "MB_BACKOFF_START", 0.5)
    monkeypatch.setattr(mbclient, "MB_BACKOFF_MAX", 0.5)
    monkeypatch.setattr(mbclient, "MB_PERSON_MAX_WAIT", 0.2)
    http.statuses = [503]
    mbclient.mb_get("https://mb.test/busy")  # Everyone now pauses 0.5s

    ctx = contextvars.copy_context()
    ctx.run(mbclient._waiting_person.set, True)
    before = time.monotonic()
    with pytest.raises(mbclient.MusicBrainzBusy):
        ctx.run(mbclient.mb_get, "https://mb.test/person")
    assert time.monotonic() - before < 0.1  # The pause outlasts its patience: no point waiting

    before = time.monotonic()
    assert mbclient.mb_get("https://mb.test/background").status_code == 200
    assert time.monotonic() - before >= 0.4  # Background work sits the pause out
    assert [url for _, url, *_ in http.sent] == ["https://mb.test/busy", "https://mb.test/background"]


def test_a_busy_person_becomes_musicbrainz_unavailable(monkeypatch, http):
    """Callers already turn a timeout into "MusicBrainz unavailable, try again"."""
    from metadata.musicbrainz import MusicBrainzUnavailable, _mb_get_with_retry
    monkeypatch.setattr(mbclient, "MB_BACKOFF_START", 5)
    monkeypatch.setattr(mbclient, "MB_BACKOFF_MAX", 5)
    monkeypatch.setattr(mbclient, "MB_PERSON_MAX_WAIT", 0.2)
    http.statuses = [503]
    mbclient.mb_get("https://mb.test/busy")

    ctx = contextvars.copy_context()
    ctx.run(mbclient._waiting_person.set, True)
    with pytest.raises(MusicBrainzUnavailable):
        ctx.run(_mb_get_with_retry, "https://mb.test/person", params={}, headers={}, timeout=1)


def test_the_user_agent_is_always_ours(http):
    mbclient.mb_get("https://mb.test/x", headers={"User-Agent": "Imposter/1.0", "Accept": "application/json"})

    headers = http.sent[0][3]
    assert headers["User-Agent"].startswith("MusicGrabber/")
    assert "gitlab.com/g33kphr33k/musicgrabber" in headers["User-Agent"]
    assert headers["Accept"] == "application/json"


def test_identical_requests_are_asked_once(monkeypatch, http):
    monkeypatch.setattr(mbclient, "MB_CACHE_SECS", 60)
    monkeypatch.setattr(mbclient, "_answers", type(mbclient._answers)())
    http.delay = 0.1  # long enough for the second caller to find the first still asking

    answers = []
    _in_threads(*[lambda: answers.append(mbclient.mb_get("https://mb.test/r", params={"query": "Creep"}))] * 3)
    answers.append(mbclient.mb_get("https://mb.test/r", params={"query": "Creep"}))  # kept
    mbclient.mb_get("https://mb.test/r", params={"query": "Karma Police"})           # not the same question

    assert len(http.sent) == 2
    assert len(answers) == 4 and all(a is answers[0] for a in answers)


def test_failures_and_stale_answers_are_not_kept(monkeypatch, http):
    monkeypatch.setattr(mbclient, "MB_CACHE_SECS", 60)
    monkeypatch.setattr(mbclient, "_answers", type(mbclient._answers)())
    http.statuses = [503, 200]

    assert mbclient.mb_get("https://mb.test/x").status_code == 503
    assert mbclient.mb_get("https://mb.test/x").status_code == 200
    assert len(http.sent) == 2

    monkeypatch.setattr(mbclient, "MB_CACHE_SECS", -1)  # off: every call asks
    mbclient.mb_get("https://mb.test/x")
    assert len(http.sent) == 3


def test_people_first_marks_http_requests_only():
    seen = {}

    async def app(scope, receive, send):
        seen[scope["type"]] = mbclient._waiting_person.get()

    middleware = mbclient.PeopleFirst(app)
    asyncio.run(middleware({"type": "http"}, None, None))
    asyncio.run(middleware({"type": "lifespan"}, None, None))

    assert seen == {"http": True, "lifespan": False}
    assert mbclient._waiting_person.get() is False


def test_nothing_talks_to_musicbrainz_behind_the_queues_back():
    """Every MusicBrainz request goes through mbclient; a stray httpx call would
    skip the queue and, multiplied by every install, earn the lot of us a ban."""
    offenders = []
    for path in REPO.rglob("*.py"):
        rel = path.relative_to(REPO).as_posix()
        if rel.startswith(("tests/", ".venv/")) or "/." in rel or rel == "metadata/mbclient.py":
            continue
        lines = path.read_text(errors="replace").splitlines()
        for i, line in enumerate(lines):
            if "musicbrainz.org/ws/" not in line:
                continue
            window = "\n".join(lines[max(0, i - 3):i + 1])
            if re.search(r"\b(client|httpx|requests|session)\.(get|post|request)\(", window):
                offenders.append(f"{rel}:{i + 1}")
    assert not offenders, "Call MusicBrainz through metadata.mbclient.mb_get: " + ", ".join(offenders)
