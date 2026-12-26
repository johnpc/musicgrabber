"""
Test fixtures for MusicGrabber integration tests.

Talks to a running MusicGrabber instance. Configure via env vars:
  MG_BASE_URL    - default: http://localhost:38274 (the local docker container built from this repo)
  MG_USERNAME    - only needed in multi-user mode
  MG_PASSWORD    - only needed in multi-user mode

The shared test client refuses endpoints that erase Queue history. Set
MG_ALLOW_HISTORY_DELETION=1 only when the target is a disposable test instance.
"""

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


BASE_URL = os.environ.get("MG_BASE_URL", "http://localhost:38274").rstrip("/")
MG_USERNAME = os.environ.get("MG_USERNAME", "")
MG_PASSWORD = os.environ.get("MG_PASSWORD", "")
ALLOW_HISTORY_DELETION = os.environ.get("MG_ALLOW_HISTORY_DELETION") == "1"


# run_tests.sh --app: the packages a download runs through. A test importing one
# of them tests download code, which an --app change did not touch.
_DOWNLOAD_PACKAGES = re.compile(
    r"^\s*(?:from|import)\s+(?:sources|downloads|metadata|search|ingest|toolkit|platforms|library)\b", re.M)


def _changed_module_patterns(changed: list[str]) -> list[re.Pattern]:
    """An import of each changed module, as `from routes.retag import`,
    `import routes.retag`, or `from routes import retag`."""
    patterns = []
    for name in changed:
        if not name.endswith(".py") or "/" not in name or name.startswith("tests/"):
            continue
        package, _, module = name[:-3].rpartition("/")
        dotted = f"{package.replace('/', '.')}.{module}"
        patterns.append(re.compile(
            rf"^\s*(?:from|import)\s+{re.escape(dotted)}\b"
            rf"|^\s*from\s+{re.escape(package.replace('/', '.'))}\s+import\s+[^\n]*\b{re.escape(module)}\b", re.M))
    return patterns


def _deselect_unreachable_download_tests(config, items):
    """Drop the tests of download code that imports none of the changed modules.

    The change touched only routes/, tests/ and the web UI (run_tests.sh has
    already checked), so download code is as it was. A test of it still runs if
    it imports a changed module, or is itself one of the changed files.
    """
    changed = [line.strip() for line in os.environ.get("MG_CHANGED_FILES", "").splitlines() if line.strip()]
    changed_tests = {name for name in changed if name.startswith("tests/")}
    patterns = _changed_module_patterns(changed)
    verdicts: dict[Path, bool] = {}

    def unreachable(path: Path) -> bool:
        if path not in verdicts:
            source = path.read_text(encoding="utf-8")
            verdicts[path] = (
                f"tests/{path.name}" not in changed_tests
                and bool(_DOWNLOAD_PACKAGES.search(source))
                and not any(p.search(source) for p in patterns)
            )
        return verdicts[path]

    keep, drop = [], []
    for item in items:
        (drop if unreachable(Path(item.path)) else keep).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


def pytest_collection_modifyitems(config, items):
    """Give the live Monochrome checks as much time apart as the suite allows."""
    if os.environ.get("MG_SCOPE_APP") == "1":
        _deselect_unreachable_download_tests(config, items)

    def live_check_order(item):
        if (
            item.path.name == "test_monochrome_tracks.py"
            and item.name == "test_monochrome_downloads_a_complete_real_flac"
        ):
            return 0
        if item.path.name == "test_source_canary.py":
            return 2
        return 1

    items.sort(key=live_check_order)


class QueueHistorySafeSession(requests.Session):
    """Block whole-history deletion unless a disposable target was explicit."""

    _BLOCKED_DELETE_PATHS = ("/api/jobs/cleanup", "/api/stats")

    def __init__(self, *, allow_history_deletion=False):
        super().__init__()
        self.allow_history_deletion = allow_history_deletion
        self._mount_connection_retries()

    def _mount_connection_retries(self):
        """Survive uvicorn hanging up on an idle keep-alive connection.

        The server closes idle connections after five seconds. urllib3 spots a
        socket that is already dead and quietly opens a new one, so the ordinary
        case is fine; what it cannot dodge is the close crossing in flight with
        our send, which comes back as ConnectionError(RemoteDisconnected) and
        killed roughly one slow run in two, a different test each time. The
        request may or may not have reached a handler in that case: TCP cannot
        tell us whether a server committed work before losing its response.

        Retry only safe read-only methods. Replaying POST/PUT/PATCH/DELETE can
        duplicate real mutations, so those failures remain visible. There is no
        status_forcelist either: a 500 is a finding, and retrying it until it
        goes away is how you ship a bug.
        """
        retry = Retry(
            total=3,
            backoff_factor=0.5,
            allowed_methods=frozenset({"HEAD", "GET", "OPTIONS"}),
            status_forcelist=(),
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.mount("http://", adapter)
        self.mount("https://", adapter)

    @classmethod
    def deletes_history(cls, method, url):
        if str(method).upper() != "DELETE":
            return False
        path = urlsplit(str(url)).path.rstrip("/")
        return any(path.endswith(blocked) for blocked in cls._BLOCKED_DELETE_PATHS)

    def request(self, method, url, *args, **kwargs):
        if (
            not self.allow_history_deletion
            and self.deletes_history(method, url)
        ):
            raise RuntimeError(
                "Test client blocked an endpoint that erases Queue history. "
                "Queue rows must be retained; use a disposable instance and set "
                "MG_ALLOW_HISTORY_DELETION=1 only for a deliberate destructive test."
            )
        return super().request(method, url, *args, **kwargs)


@pytest.fixture(autouse=True)
def _instant_musicbrainz_queue(monkeypatch):
    """Unit tests fake MusicBrainz, so the real one's manners only slow them down.

    Each test gets a fresh queue with no gap, no backoff, and no kept answers,
    so a 503 one test fakes cannot make the next wait, nor its fake answer turn
    up in the next. The queue's own tests set their own.
    Only applies once something has imported the module; API tests never do.
    """
    import sys
    mbclient = sys.modules.get("metadata.mbclient")
    if mbclient is None:
        repo = str(Path(__file__).resolve().parent.parent)
        if repo not in sys.path:
            sys.path.insert(0, repo)
        try:
            import metadata.mbclient as mbclient
        except ImportError:
            return
    monkeypatch.setattr(mbclient, "MB_REQUEST_INTERVAL", 0)
    monkeypatch.setattr(mbclient, "MB_BACKOFF_START", 0)
    monkeypatch.setattr(mbclient, "MB_BACKOFF_MAX", 0)
    monkeypatch.setattr(mbclient, "_queue", mbclient._Queue())
    monkeypatch.setattr(mbclient, "MB_CACHE_SECS", 0)
    monkeypatch.setattr(mbclient, "MB_PERSON_MAX_WAIT", 5.0)


@pytest.fixture(scope="session")
def base_url():
    return BASE_URL


@pytest.fixture(scope="session")
def api(base_url):
    """Requests session. Logs in if multi-user mode requires it.

    MG_OFFLINE=1 (for a run with no container to talk to; GitLab CI set it, once)
    skips every test that needs one, rather than erroring on a refused connection.
    """
    if os.environ.get("MG_OFFLINE") == "1":
        pytest.skip("MG_OFFLINE=1: no running instance to test against")
    s = QueueHistorySafeSession(
        allow_history_deletion=ALLOW_HISTORY_DELETION,
    )
    s.headers["Content-Type"] = "application/json"

    cfg = s.get(f"{base_url}/api/config", timeout=10).json()
    if cfg.get("users_exist") and MG_USERNAME:
        resp = s.post(
            f"{base_url}/api/auth/login",
            json={"username": MG_USERNAME, "password": MG_PASSWORD},
            timeout=10,
        )
        resp.raise_for_status()
        token = resp.json()["token"]
        s.headers["Authorization"] = f"Bearer {token}"

    return s


@pytest.fixture(scope="session")
def config(api, base_url):
    return api.get(f"{base_url}/api/config", timeout=10).json()


@pytest.fixture(scope="session")
def is_single_user(config):
    """True when no login is required, i.e. the instance has fewer than 2 accounts.

    Reads `users_exist` (which app.py sets from `user_count >= 2`), the same
    signal the `api` fixture uses to decide whether to log in. It used to read
    `auth_required`, but that flag means "an API key is set" and has nothing to
    do with logins, so on any instance with accounts but no API key the two
    disagreed and every multi-user path quietly skipped itself.
    """
    return not config.get("users_exist", False)
