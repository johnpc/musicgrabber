"""A Soulseek transfer that is cancelled, or runs out of time, leaves slskd too.

The worker used to walk away from slskd and let it carry on. A canary run on
2026-11-24 gave up on a peer trickling out 38 KB/s, the job finished twenty
minutes later anyway, and the track filed itself into the library with nobody
left to bin it.
"""

import os
import sys
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from toolkit import slskd  # noqa: E402

FILENAME = r"Music\Kevin MacLeod\Monkeys Spinning Monkeys.flac"


@pytest.fixture
def slow_peer(monkeypatch):
    """An slskd whose one transfer never finishes, and a clock that moves only on sleep.

    Like the real one (0.26), it cancels a running transfer on the first DELETE
    and only removes it from the list on a DELETE after that.
    """
    seen = {"deleted": [], "polls": 0, "state": "InProgress"}
    now = [0.0]

    def handle(request):
        if request.method == "POST":
            return httpx.Response(200, json={"enqueued": 1, "failed": []})
        if request.method == "DELETE":
            seen["deleted"].append((request.url.path, dict(request.url.params)))
            seen["state"] = "gone" if seen["state"] != "InProgress" else "Completed, Cancelled"
            return httpx.Response(204)
        if seen["state"] == "gone":
            return httpx.Response(404)
        seen["polls"] += 1
        files = [{"id": "transfer-1", "filename": FILENAME, "state": seen["state"], "percentComplete": 4}]
        return httpx.Response(200, json={"username": "peer", "directories": [{"files": files}]})

    real_client = httpx.Client
    monkeypatch.setattr(slskd.httpx, "Client", lambda **kw: real_client(
        transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(slskd, "get_slskd_token", lambda *a, **k: "token")
    monkeypatch.setattr(slskd, "get_setting", lambda key, *a, **k: "http://slskd.test" if key == "slskd_url" else None)
    monkeypatch.setattr(slskd, "time", SimpleNamespace(
        time=lambda: now[0], sleep=lambda secs: now.__setitem__(0, now[0] + secs)))
    return seen


REMOVED = [("/api/v0/transfers/downloads/peer/transfer-1", {"remove": "true"})] * 2


def test_a_cancel_removes_the_transfer_from_slskd(slow_peer, tmp_path):
    asked = []

    def should_stop():
        asked.append(True)
        return len(asked) >= 2

    with pytest.raises(slskd.SlskdDownloadStopped):
        slskd.download_from_slskd("peer", FILENAME, tmp_path, size=9_183_452, should_stop=should_stop)

    assert slow_peer["deleted"] == REMOVED, "cancelled, then removed once it had settled"
    assert slow_peer["state"] == "gone"


def test_a_transfer_that_runs_out_of_time_is_removed_from_slskd(slow_peer, tmp_path):
    with pytest.raises(Exception, match="timed out after 30s"):
        slskd.download_from_slskd("peer", FILENAME, tmp_path, timeout_secs=30, size=9_183_452)

    assert slow_peer["deleted"] == REMOVED
    assert slow_peer["state"] == "gone"

