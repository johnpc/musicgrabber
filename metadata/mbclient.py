"""
MusicGrabber - The MusicBrainz queue

Every request MusicGrabber sends to musicbrainz.org goes through mb_get(), and
mb_get() waits its turn. MusicBrainz allows each IP about one request a second
on average and answers anything faster with a 503. Every install also sends the
same User-Agent, and MusicBrainz can throttle a misbehaving application as a
whole, so one install hammering away could slow it down for all of them.

So the whole process keeps to MB_REQUEST_INTERVAL between requests, however
many downloads, refreshes, and searches want an answer at once. Someone waiting
on a page goes ahead of background work (PeopleFirst marks their requests);
otherwise it is first come, first served. A 503 or 429 slows everyone down, not
just the caller that got it: the pause doubles from MB_BACKOFF_START up to
MB_BACKOFF_MAX, and the next answer that is not one clears it. Background work
waits it out; a person waits at most MB_PERSON_MAX_WAIT and then gets
MusicBrainzBusy, so a page says "try again" instead of hanging.

Pacing lives here and nowhere else, so callers never sleep between requests
themselves; a retry simply joins the queue again.

The cheapest request is the one never sent. A search asks for the same
recording twice at once (once for its duration, once for its album), and the
download that follows asks again when it tags the file. So an identical request
already on its way is waited on rather than sent twice, and a 200 is kept for
MB_CACHE_SECS.
"""

import contextvars
import heapq
import itertools
import threading
import time
from collections import OrderedDict
from types import MappingProxyType

import httpx

from core.constants import (
    VERSION, TIMEOUT_HTTP_REQUEST, MB_REQUEST_INTERVAL, MB_BACKOFF_START, MB_BACKOFF_MAX,
    MB_CACHE_SECS, MB_CACHE_ENTRIES, MB_CACHE_MAX_BYTES, MB_PERSON_MAX_WAIT,
    MB_FULL_EXTRA_TRIES,
)

# Name, version, and somewhere to find the maintainer, as MusicBrainz asks.
# Read-only, because every caller shares this one.
MB_HEADERS = MappingProxyType({"User-Agent": f"MusicGrabber/{VERSION} (https://gitlab.com/g33kphr33k/musicgrabber)"})

# Statuses that mean "too fast", which slow the whole queue down.
_SLOW_DOWN = {429, 503}

# Who a refusal says it is about, when that is everybody rather than us: the
# whole server is full, and Retry-After says when to ask again.
_EVERYBODY = {"global", "search-shed"}

# True while answering an HTTP request, so a person is waiting. Background
# threads start with a fresh context and so default to False.
_waiting_person = contextvars.ContextVar("mb_waiting_person", default=False)


class MusicBrainzBusy(httpx.TimeoutException):
    """A person's request gave up waiting for its turn.

    A timeout as far as callers are concerned, so the handling they already
    have for a slow MusicBrainz (a retry, then "unavailable, try again") applies.
    """


class _Queue:
    """Hands out turns one MB_REQUEST_INTERVAL apart, people before background work."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._waiting: list[tuple[int, int]] = []  # heap of (priority, arrival)
        self._arrivals = itertools.count()
        self._next_at = 0.0
        self._backoff = 0.0

    def wait_turn(self, person_waiting: bool) -> None:
        ticket = (0 if person_waiting else 1, next(self._arrivals))
        give_up_at = time.monotonic() + MB_PERSON_MAX_WAIT if person_waiting else None
        with self._cond:
            heapq.heappush(self._waiting, ticket)
            try:
                while True:
                    now = time.monotonic()
                    at_front = self._waiting[0] == ticket
                    if at_front and self._next_at <= now:
                        break
                    timeout = self._next_at - now if at_front else None
                    if give_up_at is not None:
                        # No point waiting out a pause that ends after we give up.
                        if now >= give_up_at or (at_front and self._next_at > give_up_at):
                            raise MusicBrainzBusy("MusicBrainz is busy; gave up waiting for a turn")
                        timeout = min(timeout if timeout is not None else give_up_at - now, give_up_at - now)
                    self._cond.wait(timeout)
            except BaseException:
                # Never leave a dead ticket at the front: everyone behind it would wait forever.
                self._waiting.remove(ticket)
                heapq.heapify(self._waiting)
                self._cond.notify_all()
                raise
            heapq.heappop(self._waiting)
            self._next_at = time.monotonic() + MB_REQUEST_INTERVAL
            self._cond.notify_all()

    def slow_down(self) -> float:
        """MusicBrainz said too fast: pause every caller, longer each time it says so."""
        with self._cond:
            self._backoff = min(max(self._backoff * 2, MB_BACKOFF_START), MB_BACKOFF_MAX)
            self._next_at = max(self._next_at, time.monotonic() + self._backoff)
            self._cond.notify_all()
            return self._backoff

    def server_full(self, retry_after: float) -> None:
        """Everybody is being refused, so wait as long as asked; our own pace is not the trouble."""
        with self._cond:
            self._next_at = max(self._next_at, time.monotonic() + retry_after)
            self._cond.notify_all()

    def eased(self) -> None:
        with self._cond:
            self._backoff = 0.0


_queue = _Queue()


def server_full_for(response: httpx.Response) -> float | None:
    """Seconds MusicBrainz asks us to wait because its whole server is full, or
    None for any other answer, a refusal aimed at us or left unexplained included."""
    if response.status_code != 503 or response.headers.get("x-ratelimit-who") not in _EVERYBODY:
        return None
    try:
        seconds = float(response.headers.get("retry-after", ""))
    except ValueError:
        return None
    return seconds if 0 <= seconds <= MB_BACKOFF_MAX else None


class _InFlight:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.response: httpx.Response | None = None


_answers: OrderedDict[tuple, tuple[float, httpx.Response]] = OrderedDict()
_in_flight: dict[tuple, _InFlight] = {}
_answers_lock = threading.Lock()


def mb_get(url: str, *, params: dict | None = None, headers: dict | None = None,
           timeout: float = TIMEOUT_HTTP_REQUEST) -> httpx.Response:
    """One GET to MusicBrainz, sent when the queue says so, or not at all.

    Returns the response whatever its status and raises whatever httpx raises,
    exactly as client.get() would, so a caller's own error handling still holds.
    A recent 200 for the same URL and parameters comes back without asking, and
    a caller asking what another is already asking waits for that answer, even
    a person behind background work (rare, and still cheaper than asking twice).
    The User-Agent is always ours; any other headers given ride along.
    """
    if MB_CACHE_SECS <= 0:
        return _send(url, params, headers, timeout)

    key = (url, tuple(sorted((str(k), str(v)) for k, v in (params or {}).items())))
    with _answers_lock:
        kept = _answers.get(key)
        if kept and kept[0] > time.monotonic():
            _answers.move_to_end(key)
            return kept[1]
        ahead = _in_flight.get(key)
        if ahead is None:
            mine = _in_flight[key] = _InFlight()
    if ahead is not None:
        ahead.done.wait()
        if ahead.response is not None:
            return ahead.response
        return _send(url, params, headers, timeout)  # It failed outright; try for ourselves

    try:
        mine.response = _send(url, params, headers, timeout)
        if mine.response.status_code == 200 and len(mine.response.content) <= MB_CACHE_MAX_BYTES:
            with _answers_lock:
                _answers[key] = (time.monotonic() + MB_CACHE_SECS, mine.response)
                _answers.move_to_end(key)
                while len(_answers) > MB_CACHE_ENTRIES:
                    _answers.popitem(last=False)
        return mine.response
    finally:
        with _answers_lock:
            _in_flight.pop(key, None)
        mine.done.set()


def _send(url: str, params: dict | None, headers: dict | None, timeout: float) -> httpx.Response:
    """Send it, with MB_FULL_EXTRA_TRIES more goes if the whole server is full.

    A full MusicBrainz turns away a share of everyone's requests at random and says
    to ask again in a second, so asking again usually works. Each go queues afresh.
    """
    for tries_left in range(MB_FULL_EXTRA_TRIES, -1, -1):
        _queue.wait_turn(_waiting_person.get())
        with httpx.Client(timeout=timeout) as client:
            response = client.get(url, params=params, headers={**(headers or {}), **MB_HEADERS})
        retry_after = server_full_for(response)
        if retry_after is None:
            break
        _queue.server_full(retry_after)
        print(f"MusicBrainz is full (HTTP 503); {'asking again' if tries_left else 'giving up for now'}")
    if retry_after is None and response.status_code in _SLOW_DOWN:
        pause = _queue.slow_down()
        print(f"MusicBrainz said slow down (HTTP {response.status_code}); "
              f"every MusicBrainz request waits {pause:.0f}s")
    elif response.status_code < 500:
        _queue.eased()
    return response


class PeopleFirst:
    """ASGI middleware: MusicBrainz requests made while answering a page go first.

    Context reaches the request's worker thread; a thread or pool it starts
    does not, unless it is handed contextvars.copy_context() on purpose.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = _waiting_person.set(True)
        try:
            await self.app(scope, receive, send)
        finally:
            _waiting_person.reset(token)
