"""The SSO flow end to end, against a local stand-in for the identity provider.

No network, no live MusicGrabber: a throwaway SQLite database, a fake provider on
loopback, and the same code paths a browser would drive. What this proves is the
part that is easy to get subtly wrong and impossible to eyeball — that the
authorization URL carries PKCE, that the code exchange verifies the id_token, and
that a verified identity lands on the *existing* local account rather than a new
empty one (per-user rows are keyed on the real user id, so a nameless principal
would show an empty queue and no watched artists).
"""

import json
import queue
import socket
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import pytest


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


PORT = _free_port()
ISSUER = f"http://127.0.0.1:{PORT}"
CLIENT_ID = "musicgrabber-test"

# Nothing is written to os.environ here. pytest imports every test module before
# any test runs, so a module that configures the process at import time hands its
# configuration to every other module in the same run. SSO and the database are
# patched into core.oidc / core.db in the fixtures below instead.
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
import jwt as pyjwt  # noqa: E402
from jwt.algorithms import RSAAlgorithm  # noqa: E402

_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_KID = "test-key-1"
_JWK = json.loads(RSAAlgorithm.to_jwk(_PRIVATE_KEY.public_key()))
_JWK.update({"kid": _KID, "use": "sig", "alg": "RS256"})

SUBJECT = "subject-0001"


def _id_token(nonce: str = "") -> str:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": SUBJECT,
        "iat": now,
        "exp": now + 300,
        "email": "alice@example.com",
        "email_verified": True,
        "preferred_username": "alice",
    }
    if nonce:
        claims["nonce"] = nonce
    return pyjwt.encode(claims, _PRIVATE_KEY, algorithm="RS256", headers={"kid": _KID})


class _Provider(BaseHTTPRequestHandler):
    nonce = ""

    def log_message(self, *args):  # keep pytest output readable
        pass

    def _json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/.well-known/openid-configuration"):
            return self._json(
                {
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "userinfo_endpoint": f"{ISSUER}/userinfo",
                    "jwks_uri": f"{ISSUER}/jwks",
                    "response_types_supported": ["code"],
                    "code_challenge_methods_supported": ["S256"],
                }
            )
        if self.path.startswith("/jwks"):
            return self._json({"keys": [_JWK]})
        if self.path.startswith("/userinfo"):
            return self._json({"sub": SUBJECT, "email": "alice@example.com"})
        self.send_error(404)

    def do_POST(self):
        if not self.path.startswith("/token"):
            return self.send_error(404)
        length = int(self.headers.get("Content-Length", "0"))
        form = parse_qs(self.rfile.read(length).decode())
        if form.get("code", [""])[0] != "good-code":
            return self._json({"error": "invalid_grant"}, status=400)
        return self._json(
            {
                "access_token": "access-1",
                "token_type": "Bearer",
                "id_token": _id_token(self.nonce),
            }
        )


@pytest.fixture(scope="module", autouse=True)
def provider():
    server = HTTPServer(("127.0.0.1", PORT), _Provider)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()


@pytest.fixture(scope="module", autouse=True)
def _sso_configured():
    """Switch SSO on in core.oidc's module globals, never in the environment.

    core.oidc reads its settings into module attributes at import, and every
    function reads those attributes at call time, so setting them here is enough
    to make this module see an SSO deployment. It is also invisible to any other
    test module pytest collected into this process, which is exactly what an
    os.environ write was not.
    """
    from core import oidc

    overrides = {
        "OIDC_ENABLED": True,
        "OIDC_ISSUER": ISSUER,
        "OIDC_CLIENT_ID": CLIENT_ID,
        "OIDC_CLIENT_SECRET": "",
        "OIDC_SCOPES": "openid profile email",
        "OIDC_LINK_USERNAME": "alice",
        "OIDC_USERNAME_CLAIM": "preferred_username",
        "OIDC_MATCH_BY_CLAIM": False,
        "OIDC_AUTO_CREATE": False,
        "OIDC_DEFAULT_ROLE": "user",
        "OIDC_ALLOWED_EMAILS": set(),
        "OIDC_REDIRECT_URI": "",
    }
    # Module scope rules out the function-scoped monkeypatch fixture, so keep a
    # patcher of our own and undo it on the way out.
    patcher = pytest.MonkeyPatch()
    for name, value in overrides.items():
        patcher.setattr(oidc, name, value)
    oidc._discovery_cache.clear()
    oidc._jwks_cache.clear()
    oidc._pending.clear()
    yield
    oidc._discovery_cache.clear()
    oidc._jwks_cache.clear()
    oidc._pending.clear()
    patcher.undo()


@pytest.fixture(scope="module", autouse=True)
def database(tmp_path_factory):
    """A throwaway schema, patched into core.db the way upstream's fresh_db does it.

    The path and the connection pool are module attributes rather than environment
    variables, so nothing here outlives this module.
    """
    from core import db

    patcher = pytest.MonkeyPatch()
    patcher.setattr(
        db, "DB_PATH", tmp_path_factory.mktemp("mg-oidc-db") / "music_grabber.db"
    )
    patcher.setattr(db, "_DB_POOL_SIZE", 4)
    patcher.setattr(db, "_db_pool", queue.LifoQueue(maxsize=4))
    patcher.setattr(db, "_db_pool_created", 0)
    patcher.setattr(db, "_db_pool_lock", threading.Lock())
    db.init_db()
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, ?, ?)",
            ("u0000001", "alice", "x", "admin"),
        )
        conn.commit()
    yield
    patcher.undo()


@pytest.fixture(scope="module", autouse=True)
def _app_ready(_sso_configured, database, provider):
    """Everything the routes need, set up in an order that does not depend on luck."""
    return None


@pytest.fixture(autouse=True)
def reset_pending():
    from core import oidc

    oidc._pending.clear()
    oidc._discovery_cache.clear()
    oidc._jwks_cache.clear()
    yield
    oidc._pending.clear()
    oidc._discovery_cache.clear()
    oidc._jwks_cache.clear()


@pytest.fixture
def state_and_redirect(_app_ready):
    """Start a login and return the query of the URL the browser would follow."""

    def _begin():
        from core import oidc

        url, state = oidc.begin_login(f"{ISSUER}/callback")
        query = parse_qs(urlparse(url).query)
        assert query["state"] == [state]
        # The provider echoes the nonce from the authorize URL back inside the
        # token, so every happy path needs it before the token is minted.
        _Provider.nonce = query["nonce"][0]
        return query

    return _begin


def _make_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.middleware import AuthMiddleware
    from routes import auth as auth_routes

    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(auth_routes.router)
    return TestClient(app, follow_redirects=False)


def test_authorization_url_asks_for_pkce_and_identity_scopes(state_and_redirect):
    query = state_and_redirect()
    assert query["response_type"] == ["code"]
    assert query["client_id"] == [CLIENT_ID]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["code_challenge"][0]) == 43
    assert query["state"][0]
    scopes = query["scope"][0].split()
    assert "openid" in scopes and "profile" in scopes and "email" in scopes


def test_verifier_and_challenge_are_a_pair():
    from core import oidc

    verifier = oidc.new_verifier()
    assert 43 <= len(verifier) <= 128
    assert oidc.challenge_for(verifier) == oidc.challenge_for(verifier)
    assert oidc.challenge_for(verifier) != oidc.challenge_for(oidc.new_verifier())


def test_unknown_state_is_refused():
    from core import oidc

    with pytest.raises(oidc.OIDCError):
        oidc.finish_login("good-code", "a-state-nobody-started")


def test_state_is_single_use(state_and_redirect):
    from core import oidc

    state = state_and_redirect()["state"][0]
    assert oidc._take(state) is not None
    assert oidc._take(state) is None


def test_login_lands_on_the_existing_local_account(monkeypatch, state_and_redirect):
    from core import db, oidc

    query = state_and_redirect()
    claims = oidc.finish_login("good-code", query["state"][0])
    assert claims["sub"] == SUBJECT

    user = oidc.resolve_local_user(claims)
    assert user["username"] == "alice"
    assert user["id"] == "u0000001"  # the account that owns the history
    assert user["role"] == "admin"

    with sqlite3.connect(db.DB_PATH) as conn:
        stored = conn.execute(
            "SELECT oidc_subject FROM users WHERE id = 'u0000001'"
        ).fetchone()[0]
    assert stored == SUBJECT


def test_a_bad_code_fails_the_exchange(state_and_redirect):
    from core import oidc

    state = state_and_redirect()["state"][0]
    with pytest.raises(oidc.OIDCError):
        oidc.finish_login("wrong-code", state)


def test_id_token_without_a_nonce_is_refused(state_and_redirect):
    from core import oidc

    state = state_and_redirect()["state"][0]
    # A token that never carried the nonce is a replay, not a reply to this login.
    _Provider.nonce = ""
    with pytest.raises(oidc.OIDCError) as refused:
        oidc.finish_login("good-code", state)
    assert "did not match" in str(refused.value)


def test_a_rotated_signing_key_is_refetched_once(state_and_redirect):
    from core import oidc
    from jwt import PyJWKSet

    stale_key = dict(_JWK)
    stale_key["kid"] = "older-key"
    oidc._jwks_cache[f"{ISSUER}/jwks"] = {
        "keys": PyJWKSet.from_dict({"keys": [stale_key]}),
        "at": time.time(),
    }

    query = state_and_redirect()
    claims = oidc.finish_login("good-code", query["state"][0])
    assert claims["sub"] == SUBJECT


def test_unlinked_identity_is_refused_by_name(monkeypatch):
    from core import oidc

    monkeypatch.setattr(oidc, "OIDC_LINK_USERNAME", "")
    with pytest.raises(oidc.OIDCError) as refused:
        oidc.resolve_local_user({"sub": "nobody", "email": "stranger@example.com"})
    assert "No MusicGrabber account" in str(refused.value)


def test_email_allow_list_is_enforced(monkeypatch):
    from core import oidc

    monkeypatch.setattr(oidc, "OIDC_ALLOWED_EMAILS", {"someone-else@example.com"})
    with pytest.raises(oidc.OIDCError) as refused:
        oidc.resolve_local_user(
            {"sub": SUBJECT, "email": "alice@example.com", "email_verified": True}
        )
    assert "not allowed" in str(refused.value)


def test_unverified_email_is_refused_even_when_allow_listed(monkeypatch):
    from core import oidc

    monkeypatch.setattr(oidc, "OIDC_ALLOWED_EMAILS", {"alice@example.com"})
    with pytest.raises(oidc.OIDCError) as refused:
        oidc.resolve_local_user(
            {"sub": SUBJECT, "email": "alice@example.com", "email_verified": False}
        )
    assert "not allowed" in str(refused.value)


def test_email_local_part_does_not_claim_an_existing_account(monkeypatch):
    from core import oidc

    # Default configuration: no pin, claim matching off. An identity whose address
    # happens to start with alice@ must not become the local user "alice".
    monkeypatch.setattr(oidc, "OIDC_LINK_USERNAME", "")
    monkeypatch.setattr(oidc, "OIDC_MATCH_BY_CLAIM", False)
    monkeypatch.setattr(oidc, "OIDC_AUTO_CREATE", False)
    with pytest.raises(oidc.OIDCError) as refused:
        oidc.resolve_local_user(
            {
                "sub": "subject-stranger",
                "email": "alice@evil.example",
                "email_verified": True,
                "preferred_username": "alice",
            }
        )
    assert "No MusicGrabber account" in str(refused.value)


def test_preferred_username_match_works_when_explicitly_enabled(monkeypatch):
    from core import db, oidc

    monkeypatch.setattr(oidc, "OIDC_LINK_USERNAME", "")
    monkeypatch.setattr(oidc, "OIDC_MATCH_BY_CLAIM", True)
    monkeypatch.setattr(oidc, "OIDC_AUTO_CREATE", False)
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("DELETE FROM users WHERE username = 'bob'")
        conn.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, ?, ?)",
            ("u0000002", "bob", "x", "user"),
        )
        conn.commit()

    user = oidc.resolve_local_user(
        {
            "sub": "subject-bob",
            "email": "bob@example.com",
            "email_verified": True,
            "preferred_username": "bob",
        }
    )
    assert user["username"] == "bob"
    assert user["id"] == "u0000002"


def test_auto_create_never_adopts_an_existing_account(monkeypatch):
    from core import db, oidc

    monkeypatch.setattr(oidc, "OIDC_LINK_USERNAME", "")
    monkeypatch.setattr(oidc, "OIDC_MATCH_BY_CLAIM", False)
    monkeypatch.setattr(oidc, "OIDC_AUTO_CREATE", True)
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("DELETE FROM users WHERE username = 'boss'")
        conn.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, ?, ?)",
            ("u0000004", "boss", "x", "admin"),
        )
        conn.commit()

    # "boss" normalises to the admin account that is already here. Auto-create is
    # for strangers, not for taking over somebody else's rows.
    with pytest.raises(oidc.OIDCError) as refused:
        oidc.resolve_local_user({"sub": "attacker-777", "preferred_username": "boss"})
    assert "already taken" in str(refused.value)

    with sqlite3.connect(db.DB_PATH) as conn:
        stored = conn.execute(
            "SELECT oidc_subject FROM users WHERE id = 'u0000004'"
        ).fetchone()[0]
    assert stored is None


def test_auto_create_conflict_is_a_sign_in_error_not_a_500(monkeypatch):
    from core import oidc

    monkeypatch.setattr(oidc, "OIDC_LINK_USERNAME", "")
    monkeypatch.setattr(oidc, "OIDC_MATCH_BY_CLAIM", False)
    monkeypatch.setattr(oidc, "OIDC_AUTO_CREATE", True)

    def _taken(*args, **kwargs):
        raise ValueError("username already exists")

    monkeypatch.setattr(oidc, "create_user", _taken)
    with pytest.raises(oidc.OIDCError) as refused:
        oidc.resolve_local_user(
            {
                "sub": "subject-brand-new",
                "email": "brand-new@example.com",
                "email_verified": True,
                "preferred_username": "brand-new",
            }
        )
    assert "already taken" in str(refused.value)


# =============================================================================
# The routes a browser actually hits
# =============================================================================


@pytest.fixture(scope="module")
def client(_app_ready):
    """The auth routes behind the real middleware, with no other app in the way."""
    return _make_client()


def test_login_route_redirects_to_the_provider(client):
    response = client.get("/api/auth/oidc/login")
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"{ISSUER}/authorize?")
    assert "code_challenge_method=S256" in location
    query = parse_qs(urlparse(location).query)
    assert client.cookies.get("mg_oidc_state") == query["state"][0]


def test_full_round_trip_yields_a_working_bearer_token(client):
    from core.auth import get_session_user

    start = client.get("/api/auth/oidc/login")
    query = parse_qs(urlparse(start.headers["location"]).query)
    state = query["state"][0]
    _Provider.nonce = query["nonce"][0]

    callback = client.get(
        "/api/auth/oidc/callback", params={"code": "good-code", "state": state}
    )
    assert callback.status_code == 303
    assert callback.headers["location"] == "/?sso=1"
    assert client.cookies.get("mg_oidc_handoff")

    collected = client.post("/api/auth/oidc/session")
    assert collected.status_code == 200
    payload = collected.json()
    assert payload["user"]["username"] == "alice"
    assert payload["user"]["role"] == "admin"

    # The token is a real session, not a made-up string.
    session_user = get_session_user(payload["token"])
    assert session_user and session_user["id"] == "u0000001"

    # And the handoff cookie is spent.
    assert client.post("/api/auth/oidc/session").status_code == 401


def test_callback_without_a_started_login_is_refused(client):
    response = client.get(
        "/api/auth/oidc/callback",
        params={"code": "good-code", "state": "never-started"},
    )
    assert response.status_code == 401


def test_callback_from_a_different_browser_is_refused(_app_ready):
    """The state alone is not enough: the browser has to hold the matching cookie."""
    client_a = _make_client()
    client_b = _make_client()

    start = client_a.get("/api/auth/oidc/login")
    query = parse_qs(urlparse(start.headers["location"]).query)
    state = query["state"][0]
    _Provider.nonce = query["nonce"][0]
    assert client_a.cookies.get("mg_oidc_state") == state
    assert not client_b.cookies.get("mg_oidc_state")

    response = client_b.get(
        "/api/auth/oidc/callback", params={"code": "good-code", "state": state}
    )
    assert response.status_code == 401
    assert "not started in this browser" in response.json()["detail"]
    assert not client_b.cookies.get("mg_oidc_handoff")
    assert client_b.post("/api/auth/oidc/session").status_code == 401


def test_provider_error_is_surfaced_on_the_login_screen(client):
    response = client.get(
        "/api/auth/oidc/callback",
        params={"error": "access_denied", "error_description": "User cancelled"},
        headers={"Accept": "text/html"},
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/?sso_error=")
    assert "cancel" in unquote(location).lower()


def test_forwarded_proto_from_an_untrusted_peer_is_ignored(client):
    response = client.get(
        "/api/auth/oidc/login",
        headers={"X-Forwarded-Proto": "https", "Host": "evil.example"},
    )
    assert response.status_code == 302
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert not query["redirect_uri"][0].startswith("https://evil.example")


def test_routes_are_closed_when_sso_is_off(client, monkeypatch):
    from core import oidc

    monkeypatch.setattr(oidc, "OIDC_ENABLED", False)
    assert client.get("/api/auth/oidc/login").status_code == 404


# =============================================================================
# The anonymous config that decides whether the login screen shows the button
# =============================================================================


def _config_request(headers=None):
    """A plain Request, the way upstream's public-config tests build one."""
    from starlette.requests import Request

    return Request({
        "type": "http", "method": "GET", "path": "/api/config", "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": ("203.0.113.9", 1234),
    })


def _two_users():
    """Make this install multi-user: alice is already here, add a second account."""
    from core import db

    with db.db_conn() as conn:
        for uid, name in (("u0000001", "alice"), ("u0000002", "bob")):
            conn.execute(
                "INSERT OR IGNORE INTO users (id, username, password_hash, role)"
                " VALUES (?, ?, 'x', 'admin')",
                (uid, name),
            )
        conn.commit()


def test_config_before_login_offers_sso_when_enabled(database):
    """An anonymous visitor gets upstream's five keys, plus SSO's two, no more."""
    from core import oidc
    from routes import basic

    _two_users()
    config = basic.get_config(_config_request())

    assert config["users_exist"] is True
    assert set(config) == {
        "version",
        "root_path",
        "auth_required",
        "auth_mode",
        "users_exist",
        "oidc_enabled",
        "oidc_button_label",
    }
    assert config["oidc_enabled"] is True
    assert config["oidc_button_label"] == oidc.button_label()
