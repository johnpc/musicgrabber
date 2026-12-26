"""Every API route needs a login, and the ones that do not are exactly the ones we meant.

For anyone running this on the open internet, the dangerous bug is not a clever
exploit; it is a new route that quietly never asks who you are. So this walks every
route the app has, asks without credentials, and fails if anything answers that
should not. Refused requests never reach the route, so nothing here runs a
download, deletes a file, or writes to a database.

In-process, so it runs in CI as well as locally.
"""

import os
import queue
import re
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# The only things anyone may ask without logging in: the page itself (and the
# player pages and API viewers, also empty shells), the login, and the little
# the login screen needs to draw (version, whether to ask for a password).
# Static files are public too, and are not routes of ours to walk.
PUBLIC_API = {
    ("GET", "/"), ("GET", "/player"), ("GET", "/player2"), ("GET", "/docs"), ("GET", "/redoc"),
    # The native player as an installable app: fetched by the browser, which sends no login.
    ("GET", "/player2.webmanifest"), ("GET", "/player2-sw.js"),
    # Browsers probe for it before the login screen has even loaded.
    ("GET", "/favicon.ico"),
    ("POST", "/api/auth/login"), ("GET", "/api/config"),
    # Single sign-on: the browser has no session yet; /session only redeems the callback's handoff.
    ("GET", "/api/auth/oidc/login"), ("GET", "/api/auth/oidc/callback"), ("POST", "/api/auth/oidc/session"),
    # Casting: a DLNA speaker cannot log in, so the link's own token is the credential.
    # Without a live token it is a 404, never a track (test_cast_links covers that).
    ("GET", "/api/player/cast/x/x"),
}

SKIPPED_METHODS = {"HEAD", "OPTIONS"}


def _routes():
    from fastapi.routing import APIRoute
    import app

    found = []
    for entry in app.app.routes:
        inner = getattr(entry, "original_router", None)  # newer FastAPI wraps included routers
        for route in (inner.routes if inner is not None else [entry]):
            if isinstance(route, APIRoute):
                for method in sorted(set(route.methods) - SKIPPED_METHODS):
                    found.append((method, re.sub(r"\{[^}]+\}", "x", route.path)))
    return found


@pytest.fixture(scope="module")
def client():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import app

    # Not a context manager: no lifespan, so no schedulers and no database.
    return TestClient(app.app, raise_server_exceptions=False)


@pytest.fixture
def fresh_db(monkeypatch, tmp_path):
    """A real schema on a throwaway file, for the requests that look a session up."""
    from core import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "auth.db")
    monkeypatch.setattr(db, "_DB_POOL_SIZE", 4)
    monkeypatch.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    monkeypatch.setattr(db, "_db_pool_created", 0)
    monkeypatch.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()


@pytest.fixture
def no_rate_limit(monkeypatch):
    """Hundreds of requests from one address would be refused for being hundreds."""
    from core import middleware
    monkeypatch.setattr(middleware, "_check_rate_limit", lambda ip: (True, 1))


@pytest.fixture
def multi_user(monkeypatch, no_rate_limit):
    from core import middleware
    monkeypatch.setattr(middleware, "_check_users_exist", lambda: True)
    monkeypatch.setattr(middleware, "get_setting", lambda key, default="": default)


@pytest.fixture
def api_key_only(monkeypatch, no_rate_limit):
    from core import middleware
    monkeypatch.setattr(middleware, "_check_users_exist", lambda: False)
    monkeypatch.setattr(middleware, "get_setting", lambda key, default="": "the-key" if key == "api_key" else default)


def _unauthenticated_answers(client, headers=None):
    answers = {}
    for method, path in _routes():
        response = client.request(method, path, headers=headers or {})
        answers[(method, path)] = response.status_code
    return answers


def test_the_check_sees_a_proper_number_of_routes():
    """Guard against everything passing below because nothing was walked."""
    routes = _routes()
    assert len(routes) > 150
    assert ("GET", "/api/jobs/x") in routes and PUBLIC_API <= set(routes)
    assert not any(path.startswith("/api") and (method, path) in PUBLIC_API
                   for method, path in routes if path not in ("/api/auth/login", "/api/config", "/api/auth/oidc/login", "/api/auth/oidc/callback", "/api/auth/oidc/session",
                                                                    "/api/player/cast/x/x"))


def test_with_accounts_only_the_login_and_the_login_screens_config_are_open(client, multi_user):
    answers = _unauthenticated_answers(client)

    open_routes = {key for key, status in answers.items() if status != 401}
    assert open_routes == PUBLIC_API, (
        "These answered somebody with no login (or the login route went missing): "
        f"{sorted(open_routes ^ PUBLIC_API)}"
    )


def test_a_made_up_session_token_is_no_better_than_none(client, multi_user, fresh_db):
    answers = _unauthenticated_answers(client, headers={"Authorization": "Bearer not-a-real-session"})

    assert {key for key, status in answers.items() if status != 401} == PUBLIC_API


def test_a_wrong_api_key_is_no_better_than_none(client, multi_user, monkeypatch):
    from core import middleware
    monkeypatch.setattr(middleware, "get_setting", lambda key, default="": "the-key" if key == "api_key" else default)

    answers = _unauthenticated_answers(client, headers={"X-API-Key": "not-the-key"})

    assert {key for key, status in answers.items() if status != 401} == PUBLIC_API


def test_with_only_an_api_key_set_everything_but_config_asks_for_it(client, api_key_only):
    answers = _unauthenticated_answers(client)

    open_routes = {key for key, status in answers.items() if status != 401}
    # Single-user mode has no login route to speak of; /api/config stays readable
    # so the page can tell you it wants a key.
    assert open_routes <= PUBLIC_API, f"answered without the API key: {sorted(open_routes - PUBLIC_API)}"
    assert ("GET", "/api/config") in open_routes


def test_the_api_docs_are_not_a_side_door(client, multi_user):
    """The viewers are public shells (a browser's address bar cannot log in); the schema is not."""
    assert client.get("/openapi.json").status_code == 401, "/openapi.json answered without a login"
    for path in ("/docs", "/redoc"):
        response = client.get(path)
        assert response.status_code == 200, f"{path} answered {response.status_code}"
        assert '"paths"' not in response.text, f"{path} carries the schema itself"


def test_a_path_that_merely_starts_like_a_public_one_is_not_public(client, multi_user):
    """/static is open; /staticky-anything and traversal out of it must not be."""
    for path in ("/api/config/x", "/api/auth/login/x", "/api/../api/jobs", "/%2e%2e/api/jobs"):
        status = client.get(path).status_code
        assert status in (401, 404, 405), f"{path} answered {status}"
        assert status != 200


# ---------------------------------------------------------------------------
# Who may do it, not just whether anybody may. Each handler checks its own
# caller by hand, which is exactly where a new route forgets to.
# ---------------------------------------------------------------------------

# Routes that change settings, accounts, or what the server reaches out to must
# look at who is asking. Self-service on /api/auth (your own password, your own
# session) is deliberately not here.
GUARDED_PREFIXES = ("/api/users", "/api/settings", "/api/blacklist", "/api/stats", "/api/sources")
CHECKS_THE_CALLER = re.compile(r"is_admin|_require_admin|_is_peon|_forbid_peons|_enforce_peon")


def test_routes_that_reconfigure_or_reach_outward_check_who_is_asking():
    import inspect
    from fastapi.routing import APIRoute
    import app

    unchecked = []
    for entry in app.app.routes:
        inner = getattr(entry, "original_router", None)
        for route in (inner.routes if inner is not None else [entry]):
            if not isinstance(route, APIRoute) or not route.path.startswith(GUARDED_PREFIXES):
                continue
            for method in sorted(set(route.methods) - {"GET", "HEAD", "OPTIONS"}):
                if not CHECKS_THE_CALLER.search(inspect.getsource(route.endpoint)):
                    unchecked.append(f"{method} {route.path}")

    assert not unchecked, f"nothing in these handlers looks at the caller's role: {unchecked}"
