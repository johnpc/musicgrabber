"""Security boundaries for the browser policy, playback cookies and startup user."""

from contextlib import contextmanager
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from core import auth, middleware
from core.constants import STREAM_COOKIE_NAME
from routes import auth as auth_routes

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def playback_app(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.executescript("""
        CREATE TABLE users (id TEXT PRIMARY KEY, username TEXT, role TEXT,
            force_password_change INTEGER, is_active INTEGER, password_hash TEXT);
        INSERT INTO users VALUES ('listener', 'listener', 'user', 0, 1, '');
        CREATE TABLE stream_tokens (token TEXT PRIMARY KEY, user_id TEXT, expires_at TEXT);
        CREATE TABLE sessions (token TEXT PRIMARY KEY, user_id TEXT);
    """)

    @contextmanager
    def db():
        yield conn

    monkeypatch.setattr(auth, "db_conn", db)
    monkeypatch.setattr(middleware, "_check_users_exist", lambda: True)
    monkeypatch.setattr(middleware, "get_setting", lambda key, default="": default)
    monkeypatch.setattr(middleware, "_check_rate_limit", lambda ip: (True, 100))
    monkeypatch.setattr(middleware, "HTTPS_ONLY", False)
    monkeypatch.setattr(auth, "get_session_user", lambda token: {
        "id": "listener", "role": "user",
    } if token == "session" else None)
    app = FastAPI()
    app.add_middleware(middleware.AuthMiddleware)
    app.include_router(auth_routes.router)

    @app.api_route("/api/jobs/track/stream", methods=["GET", "HEAD", "POST"])
    def audio(request: Request):
        return {"user_id": request.state.user_id}

    @app.get("/api/settings")
    def settings():
        return {"private": True}

    yield app, conn
    conn.close()


def authorise(client):
    response = client.post("/api/auth/stream-token", headers={"Authorization": "Bearer session"})
    assert response.status_code == 200
    return response


def test_cookie_is_http_only_short_lived_and_never_in_json(playback_app):
    app, _ = playback_app
    with TestClient(app) as client:
        response = authorise(client)
        assert response.json().keys() == {"expires_in"}
        assert 5 <= response.json()["expires_in"] <= 300
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie
        assert "path=/api" in cookie
        assert response.headers["cache-control"] == "no-store"
        for method in ("GET", "HEAD"):
            assert client.request(method, "/api/jobs/track/stream").status_code == 200
        assert client.post("/api/jobs/track/stream").status_code == 401
        assert client.get("/api/settings").status_code == 401
        token = client.cookies[STREAM_COOKIE_NAME]
        client.cookies.clear()
        assert client.get("/api/jobs/track/stream", params={"stream_token": token}).status_code == 401


@pytest.mark.parametrize("expired,inactive", [(True, False), (False, True)])
def test_expired_or_inactive_playback_credentials_are_refused(playback_app, expired, inactive):
    app, conn = playback_app
    with TestClient(app) as client:
        authorise(client)
        if expired:
            conn.execute("UPDATE stream_tokens SET expires_at = datetime('now', '-1 second')")
        if inactive:
            conn.execute("UPDATE users SET is_active = 0")
        conn.commit()
        assert client.get("/api/jobs/track/stream").status_code == 401


def test_logout_revokes_playback_cookie_on_server_and_browser(playback_app):
    app, _ = playback_app
    with TestClient(app) as client:
        authorise(client)
        token = client.cookies[STREAM_COOKIE_NAME]
        response = client.post("/api/auth/logout", headers={"Authorization": "Bearer session"})
        assert response.status_code == 200
        assert "max-age=0" in response.headers["set-cookie"].lower()
        assert STREAM_COOKIE_NAME not in client.cookies
        assert auth.resolve_stream_token(token) is None


def test_password_change_revokes_playback_and_token_ttl_is_capped(playback_app):
    _, conn = playback_app
    token = auth.create_stream_token("listener", ttl_seconds=3600)
    remaining = conn.execute(
        "SELECT strftime('%s', expires_at) - strftime('%s', 'now') FROM stream_tokens"
    ).fetchone()[0]
    assert 0 < remaining <= 300
    auth.update_password("listener", "a-new-password")
    assert auth.resolve_stream_token(token) is None


def test_https_cookie_and_reverse_proxy_subpath(playback_app):
    app, _ = playback_app
    app.root_path = "/musicgrabber"
    with TestClient(app, base_url="https://testserver") as client:
        response = authorise(client)
        cookie = response.headers["set-cookie"].lower()
        assert "; secure" in cookie
        assert "path=/musicgrabber/api" in cookie
        assert client.get("/musicgrabber/api/jobs/track/stream").status_code == 200


class MarkupPolicy(HTMLParser):
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        assert not any(re.fullmatch(r"on[a-z]+", attr) for attr in attrs), (tag, attrs)
        if tag == "script":
            assert attrs.get("src", "").startswith("__ROOT_PATH__/static/")


def test_ui_contains_no_inline_scripts_or_event_handlers():
    MarkupPolicy().feed((ROOT / "static/index.html").read_text())
    js = (ROOT / "static/app.js").read_text()
    assert not re.search(r'\bon[a-z]+\s*=\s*["\']', js)
    assert not re.search(r'\beval\s*\(|new Function\s*\(', js)


def test_policy_covers_success_and_auth_errors(playback_app):
    app, _ = playback_app
    with TestClient(app) as client:
        for path in ("/api/config", "/api/settings"):
            response = client.get(path)
            policy = response.headers["content-security-policy"]
            directives = dict(part.strip().split(" ", 1) for part in policy.split(";"))
            assert directives["script-src"] == "'self'"
            assert directives["script-src-attr"] == "'none'"
            assert directives["object-src"] == "'none'"
            assert directives["base-uri"] == "'none'"
            assert directives["frame-ancestors"] == "'none'"


def test_ui_action_arguments_are_data_and_nested_events_keep_their_boundaries():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for browser action unit checks")
    js = (ROOT / "static/app.js").read_text()
    bindings = js[:js.index('        // Release Notes')]
    harness = r'''
const assert = require('node:assert/strict');
class Element {
    constructor(name, args = [], parentElement = null) {
        this.name = name; this.args = args; this.parentElement = parentElement;
        this.disabled = false;
    }
    getAttribute(attr) {
        if (attr === 'data-ui-click') return this.name;
        if (attr === 'data-ui-click-args') return JSON.stringify(this.args);
        return null;
    }
    matches() { return this.disabled; }
}
const document = { addEventListener() {} };
const escapeAttr = value => value.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const calls = [];
function toggleJobDetails(element) { calls.push(['card', element]); }
function playJobAudio(id, element) { calls.push(['play', id, element]); }
function selectArtist(id, name) { calls.push(['artist', id, name]); }
function click(target) {
    dispatchUiAction({ type: 'click', target, cancelBubble: false,
        stopPropagation() { this.cancelBubble = true; } });
}
const parent = new Element('toggleJobDetails');
const hostile = `Weird "Al" O'Brian\\new\n<svg onload=alert(1)>`;
const button = new Element('playJobAudioStopped', [hostile], parent);
click(button);
assert.deepEqual(calls, [['play', hostile, button]], 'a control must not toggle its parent card');
click(new Element('selectArtist', ['mbid', hostile]));
assert.deepEqual(calls[1], ['artist', 'mbid', hostile]);
click(new Element('constructor'));
click(new Element('doLogin(); process.exit(1)'));
assert.equal(calls.length, 2, 'unlisted names must never execute');
button.disabled = true; click(button);
assert.equal(calls.at(-1)[0], 'card', 'disabled controls do nothing');
assert(!uiAction('selectArtist', ['mbid', hostile]).includes('<svg'));
'''
    prelude, checks = harness.split("const parent", 1)
    result = subprocess.run([node, "-e", prelude + bindings + "const parent" + checks], text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("ids,expected", [({}, "1000:1000"), ({"PUID": "568", "PGID": "568"}, "568:568")])
def test_entrypoint_drops_privileges_and_only_reowns_its_state(tmp_path, ids, expected):
    # Stub system tools so this runs without touching users, mounts or the daemon.
    log = tmp_path / "operations"
    commands = {
        "id": 'echo 0', "getent": 'exit 1',
        "groupadd": 'exit 0', "useradd": 'exit 0',
        "chown": 'printf "%s\\n" "$*" >> "$STARTUP_TEST_LOG"',
        "gosu": 'printf "gosu:%s\\n" "$*"',
    }
    for name, body in commands.items():
        tool = tmp_path / name
        tool.write_text("#!/bin/bash\n" + body + "\n")
        tool.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in {"PUID", "PGID", "LISTEN_PORT", "LISTEN_ADDR"}}
    env.update(PATH=f"{tmp_path}:{env['PATH']}", YTDLP_AUTO_UPDATE="false", STARTUP_TEST_LOG=str(log), **ids)
    result = subprocess.run(["bash", str(ROOT / "entrypoint.sh")], env=env, text=True, capture_output=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert f"gosu:{expected} env HOME=/app uvicorn app:app" in result.stdout
    assert log.read_text().splitlines() == [f"-R --no-dereference {expected} /data", f"{expected} /app"]


def test_amazon_browser_scratch_is_writable_and_cleaned_up(monkeypatch):
    from platforms import amazon

    working_dirs = []

    def run(command, **kwargs):
        directory = Path(kwargs['cwd'])
        working_dirs.append(directory)
        assert directory.is_dir()
        assert Path(command[1]).is_absolute()
        (directory / 'downloaded_files').mkdir()
        return subprocess.CompletedProcess(command, 0, '{"success": true, "artist": "Artist", "album": "Album"}', '')

    monkeypatch.setattr(amazon.subprocess, "run", run)
    assert amazon.fetch_amazon_album_info('https://music.amazon.co.uk/albums/TEST') == {
        "artist": "Artist", "album": "Album",
    }
    assert working_dirs and not working_dirs[0].exists()


@pytest.mark.parametrize('viewer', ['api_docs', 'redoc'])
def test_api_docs_have_a_separate_policy_for_their_own_bootstrap(viewer):
    import base64
    import hashlib
    from routes import basic

    request = Request({'type': 'http', 'root_path': '/musicgrabber', 'path': '/docs', 'headers': []})
    response = getattr(basic, viewer)(request)
    policy = response.headers['content-security-policy']
    assert "script-src-attr 'none'" in policy
    assert "'unsafe-eval'" not in policy
    assert 'https://cdn.jsdelivr.net' in policy
    assert ('worker-src blob:' in policy) == (viewer == 'redoc')
    assert b'/musicgrabber/openapi.json' in response.body
    for script in re.findall(rb'<script>(.*?)</script>', response.body, re.DOTALL):
        digest = base64.b64encode(hashlib.sha256(script).digest()).decode()
        assert f"'sha256-{digest}'" in policy
    assert 'cdn.jsdelivr.net' not in middleware.CONTENT_SECURITY_POLICY


def test_playback_cookie_renewal_is_shared_and_happens_before_expiry():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required for playback renewal checks')
    js = (ROOT / 'static/app.js').read_text()
    start = js.index('        let _streamCookieRefreshAt = 0;')
    end = js.index('        async function _startLibraryStream', start)
    prelude = r'''
const assert = require('node:assert/strict');
let now = 100000, requests = 0;
Date.now = () => now;
let _libraryPlayingId = 'track';
const previewAudio = { addEventListener() {} };
async function apiFetch() {
    requests++;
    return { ok: true, json: async () => ({ expires_in: 300 }) };
}
'''
    checks = r'''
(async () => {
    await Promise.all([_ensurePlaybackCookie(), _ensurePlaybackCookie()]);
    assert.equal(requests, 1, 'concurrent starts share authorisation');
    now += 170000;
    await _ensurePlaybackCookie();
    assert.equal(requests, 1, 'fresh cookies do not cause API traffic');
    now += 10000;
    await _ensurePlaybackCookie();
    assert.equal(requests, 2, 'renew before expiry so long tracks can still seek');
    _libraryPlayingId = null;
    now += 300000;
    refreshPlaybackCookie();
    assert.equal(requests, 2, 'stopped playback does not renew credentials');
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
    result = subprocess.run([node, '-e', prelude + js[start:end] + checks], text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
