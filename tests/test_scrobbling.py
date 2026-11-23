"""External scrobbling: Native's counted plays passed on to ListenBrainz and Last.fm.

What matters most: a listen is queued only for services the account has
connected, it survives the service being down, one bad listen cannot sink a
batch, and nothing leaves for a service the account has since disconnected.
After that: both clients speak their APIs (payloads, signatures, outcomes), and
the routes keep each account's connection its own, peons out.

A throwaway SQLite outbox, settings from a dict, and httpx's MockTransport in
place of the network. Nothing here talks to ListenBrainz or Last.fm.
"""

import json
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from library import scrobbles
from toolkit import lastfm, listenbrainz

REC = "8f3471b5-7e6a-48da-86a9-c1c07a0f47ae"
REL = "0da580f2-6768-498f-af9d-2becaddf15e0"
ART1 = "070d193a-845c-479f-980e-bef15710653e"
ART2 = "a74b1b7f-71a5-4011-9441-d0b5e4122711"

TRACK = {"path": "Singles/Blur/Song 2.flac", "artist": "Blur", "title": "Song 2",
         "album": "Blur", "duration": 122.0}


# --- fixtures -------------------------------------------------------------------

@pytest.fixture
def outbox(tmp_path, monkeypatch):
    db = tmp_path / "outbox.db"
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE scrobble_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, service TEXT NOT NULL,
            payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_error TEXT NOT NULL DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")

    @contextmanager
    def conn():
        connection = sqlite3.connect(db)
        try:
            yield connection
        finally:
            connection.close()

    monkeypatch.setattr(scrobbles, "db_conn", conn)
    monkeypatch.setattr(scrobbles, "wake", lambda: None)
    return conn


@pytest.fixture
def settings(monkeypatch):
    """Settings as {key: value} for the install and {(user_id, key): value} per account."""
    values = {}

    def get_setting(key, default="", user_id=None):
        if (user_id, key) in values:
            return values[(user_id, key)]
        return values.get(key, default)

    monkeypatch.setattr(scrobbles, "get_setting", get_setting)
    monkeypatch.setattr(scrobbles, "get_private_account_settings",
                        lambda user_id, *keys: tuple(get_setting(key, user_id=user_id) for key in keys))
    return values


def _rows(outbox):
    with outbox() as conn:
        return conn.execute(
            "SELECT user_id, service, payload, attempts, last_error, next_attempt_at > datetime('now') "
            "FROM scrobble_queue ORDER BY id"
        ).fetchall()


def _queue(outbox, user_id, service, title, age_modifier="+0 seconds"):
    item = scrobbles.listen_item({**TRACK, "title": title}, 100, now=1_700_000_000)
    with outbox() as conn:
        conn.execute(
            """INSERT INTO scrobble_queue (user_id, service, payload, created_at)
               VALUES (?, ?, ?, datetime('now', ?))""",
            (user_id, service, json.dumps(item), age_modifier),
        )
        conn.commit()


def _fake_http(monkeypatch, module, handler):
    """Every request the module makes goes to handler(request) instead."""
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(module, "_client", lambda: httpx.Client(transport=httpx.MockTransport(record)))
    return seen


def _request(role="user", user_id="u1", admin=False):
    return SimpleNamespace(state=SimpleNamespace(user={"role": role}, user_id=user_id, is_admin=admin))


# --- what a listen carries --------------------------------------------------------

def test_a_listen_starts_when_the_track_did_and_carries_only_good_ids():
    tags = {
        "musicbrainz_trackid": [REC.upper()],                  # case is forgiven
        "musicbrainz_albumid": ["not-an-id"],                  # nonsense is not sent
        "musicbrainz_artistid": [f"{ART1}/{ART2}", ART1],     # joined, and repeated
    }
    item = scrobbles.listen_item(TRACK, 150, tags, now=1_700_000_150)
    assert item["listened_at"] == 1_700_000_000
    assert item["recording_mbid"] == REC
    assert "release_mbid" not in item
    assert item["artist_mbids"] == [ART1, ART2]
    assert (item["artist"], item["title"], item["album"], item["duration"]) == ("Blur", "Song 2", "Blur", 122.0)


def test_a_file_without_ids_is_sent_by_name():
    item = scrobbles.listen_item(TRACK, 150, {}, now=1_700_000_150)
    assert not {"recording_mbid", "release_mbid", "artist_mbids"} & set(item)


# --- into the outbox --------------------------------------------------------------

def test_a_play_is_queued_once_for_each_connected_service(outbox, settings, monkeypatch):
    monkeypatch.setattr(scrobbles, "authoritative_audio_file", lambda path, user_id: Path(path))
    monkeypatch.setattr(scrobbles, "read_musicbrainz_tags", lambda path: {"musicbrainz_trackid": [REC]})
    settings.update({("u1", "listenbrainz_token"): "lb-token", "lastfm_api_key": "k",
                     "lastfm_api_secret": "s", ("u1", "lastfm_session_key"): "sk"})
    assert scrobbles.enqueue("u1", TRACK, 150, Path("/music/x.flac")) == 2
    rows = _rows(outbox)
    assert [(r[0], r[1]) for r in rows] == [("u1", "listenbrainz"), ("u1", "lastfm")]
    assert json.loads(rows[0][2])["recording_mbid"] == REC


def test_a_swapped_symlink_is_not_read_for_tags(outbox, settings, monkeypatch, tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    monkeypatch.setenv("MUSIC_DIR", str(root))
    outside = tmp_path / "outside.flac"
    outside.touch()
    path = root / "track.flac"
    path.symlink_to(outside)
    monkeypatch.setattr(scrobbles, "read_musicbrainz_tags", lambda path: pytest.fail("read outside the library"))
    settings[("u1", "listenbrainz_token")] = "lb-token"

    assert scrobbles.enqueue("u1", TRACK, 150, path) == 1
    assert "recording_mbid" not in json.loads(_rows(outbox)[0][2])


def test_nothing_is_queued_for_an_account_that_has_not_connected(outbox, settings, monkeypatch):
    monkeypatch.setattr(scrobbles, "read_musicbrainz_tags", lambda path: pytest.fail("no tag read needed"))
    settings.update({("someone-else", "listenbrainz_token"): "theirs"})
    assert scrobbles.enqueue("u1", TRACK, 150, Path("/music/x.flac")) == 0
    assert _rows(outbox) == []


def test_last_fm_needs_the_install_key_as_well_as_the_account_session(outbox, settings):
    settings.update({("u1", "lastfm_session_key"): "sk"})
    assert scrobbles.connected_services("u1") == []
    settings.update({"lastfm_api_key": "k", "lastfm_api_secret": "s"})
    assert scrobbles.connected_services("u1") == ["lastfm"]


def test_a_track_with_no_artist_or_title_is_not_queued(outbox, settings):
    settings.update({("u1", "listenbrainz_token"): "lb-token"})
    assert scrobbles.enqueue("u1", {**TRACK, "artist": " "}, 150) == 0
    assert _rows(outbox) == []


# --- out of the outbox ------------------------------------------------------------

def test_delivered_listens_leave_the_outbox(outbox, settings, monkeypatch):
    settings.update({("u1", "listenbrainz_token"): "lb-token"})
    sent = []
    monkeypatch.setattr(scrobbles.listenbrainz, "submit",
                        lambda token, items, url=None: sent.append((token, [i["title"] for i in items])) or ("ok", ""))
    _queue(outbox, "u1", "listenbrainz", "One")
    _queue(outbox, "u1", "listenbrainz", "Two")
    assert scrobbles.send_due() == 2
    assert sent == [("lb-token", ["One", "Two"])]  # one batch
    assert _rows(outbox) == []


def test_a_service_that_is_down_keeps_them_and_tries_later(outbox, settings, monkeypatch):
    settings.update({("u1", "listenbrainz_token"): "lb-token"})
    monkeypatch.setattr(scrobbles.listenbrainz, "submit", lambda token, items, url=None: ("retry", "ListenBrainz answered 503"))
    _queue(outbox, "u1", "listenbrainz", "One")
    assert scrobbles.send_due() == 0
    (_user, _service, _payload, attempts, error, later), = _rows(outbox)
    assert (attempts, error, later) == (1, "ListenBrainz answered 503", 1)
    # Not due again yet, so a second pass leaves it alone.
    monkeypatch.setattr(scrobbles.listenbrainz, "submit", lambda *a, **k: pytest.fail("not due yet"))
    scrobbles.send_due()


def test_the_retry_wait_grows_and_then_holds():
    waits = scrobbles.SCROBBLE_RETRY_SECONDS
    assert list(waits) == sorted(waits) and waits[0] == 60


def test_one_bad_listen_does_not_sink_the_batch(outbox, settings, monkeypatch):
    settings.update({("u1", "listenbrainz_token"): "lb-token"})

    def submit(token, items, url=None):
        if len(items) > 1:
            return "rejected", "ListenBrainz refused this listen (400)"
        return ("rejected", "bad") if items[0]["title"] == "Bad" else ("ok", "")

    monkeypatch.setattr(scrobbles.listenbrainz, "submit", submit)
    for title in ("One", "Bad", "Three"):
        _queue(outbox, "u1", "listenbrainz", title)
    assert scrobbles.send_due() == 2
    assert _rows(outbox) == []  # two delivered, the bad one dropped for good


def test_listens_for_a_disconnected_service_are_dropped_unsent(outbox, settings, monkeypatch):
    monkeypatch.setattr(scrobbles.listenbrainz, "submit", lambda *a, **k: pytest.fail("token is gone"))
    _queue(outbox, "u1", "listenbrainz", "One")
    scrobbles.send_due()
    assert _rows(outbox) == []


def test_lastfm_keeps_queued_listens_when_the_install_key_is_missing(outbox, settings):
    settings[("u1", "lastfm_session_key")] = "sk"
    _queue(outbox, "u1", "lastfm", "One")
    assert scrobbles.send_due() == 0
    assert scrobbles.status("u1")["lastfm"]["pending"] == 1
    assert "API key" in scrobbles.status("u1")["lastfm"]["error"]


def test_each_account_sends_with_its_own_credentials(outbox, settings, monkeypatch):
    settings.update({("u1", "listenbrainz_token"): "one", ("u2", "listenbrainz_token"): "two",
                     ("u2", "listenbrainz_url"): "https://maloja.example/apis/listenbrainz"})
    sent = []
    monkeypatch.setattr(scrobbles.listenbrainz, "submit",
                        lambda token, items, url=None: sent.append((token, url, items[0]["title"])) or ("ok", ""))
    _queue(outbox, "u1", "listenbrainz", "Mine")
    _queue(outbox, "u2", "listenbrainz", "Theirs")
    scrobbles.send_due()
    assert sorted(sent) == [("one", "", "Mine"), ("two", "https://maloja.example/apis/listenbrainz", "Theirs")]


def test_listens_too_old_to_matter_are_given_up(outbox, settings, monkeypatch):
    settings.update({("u1", "listenbrainz_token"): "lb-token"})
    monkeypatch.setattr(scrobbles.listenbrainz, "submit", lambda *a, **k: pytest.fail("too old to send"))
    _queue(outbox, "u1", "listenbrainz", "Ancient", age_modifier="-15 days")
    scrobbles.send_due()
    assert _rows(outbox) == []


def test_status_counts_what_is_waiting_and_says_why(outbox, settings, monkeypatch):
    settings.update({("u1", "listenbrainz_token"): "lb-token", ("u1", "listenbrainz_user"): "blurfan"})
    monkeypatch.setattr(scrobbles.listenbrainz, "submit", lambda *a, **k: ("retry", "ListenBrainz refused the token."))
    _queue(outbox, "u1", "listenbrainz", "One")
    _queue(outbox, "u2", "listenbrainz", "Not mine")
    scrobbles._send_group("u1", "listenbrainz")
    lb = scrobbles.status("u1")["listenbrainz"]
    assert (lb["connected"], lb["user"], lb["pending"], lb["error"]) == (True, "blurfan", 1, "ListenBrainz refused the token.")
    assert scrobbles.status("u1")["lastfm"] == {"available": False, "connected": False, "user": "", "pending": 0, "error": ""}


def test_forgetting_drops_one_service_or_all(outbox):
    _queue(outbox, "u1", "listenbrainz", "One")
    _queue(outbox, "u1", "lastfm", "One")
    _queue(outbox, "u2", "lastfm", "Theirs")
    assert scrobbles.forget("u1", "lastfm") == 1
    assert scrobbles.forget("u1") == 1
    assert [(r[0], r[1]) for r in _rows(outbox)] == [("u2", "lastfm")]


# --- the ListenBrainz client ------------------------------------------------------

def test_listenbrainz_gets_a_proper_listen(monkeypatch):
    seen = _fake_http(monkeypatch, listenbrainz, lambda request: httpx.Response(200, json={"status": "ok"}))
    item = scrobbles.listen_item(TRACK, 100, {"musicbrainz_trackid": [REC], "musicbrainz_albumid": [REL]},
                                 now=1_700_000_100)
    assert listenbrainz.submit("lb-token", [item]) == ("ok", "")
    request, = seen
    assert str(request.url) == "https://api.listenbrainz.org/1/submit-listens"
    assert request.headers["Authorization"] == "Token lb-token"
    body = json.loads(request.content)
    assert body["listen_type"] == "single"
    listen, = body["payload"]
    assert listen["listened_at"] == 1_700_000_000
    meta = listen["track_metadata"]
    assert (meta["artist_name"], meta["track_name"], meta["release_name"]) == ("Blur", "Song 2", "Blur")
    info = meta["additional_info"]
    assert (info["recording_mbid"], info["release_mbid"], info["duration_ms"]) == (REC, REL, 122000)
    assert info["submission_client"] == "MusicGrabber" and "artist_mbids" not in info


def test_listenbrainz_batches_go_as_an_import_to_the_chosen_server(monkeypatch):
    seen = _fake_http(monkeypatch, listenbrainz, lambda request: httpx.Response(200))
    item = scrobbles.listen_item(TRACK, 100)
    listenbrainz.submit("t", [item, item], "https://koito.example/apis/listenbrainz/")
    assert str(seen[0].url) == "https://koito.example/apis/listenbrainz/1/submit-listens"
    assert json.loads(seen[0].content)["listen_type"] == "import"


@pytest.mark.parametrize("answer, outcome", [
    (httpx.Response(401), "retry"),     # the token needs fixing; keep the listens meanwhile
    (httpx.Response(404), "retry"),     # a wrong server address, likewise
    (httpx.Response(429), "retry"),
    (httpx.Response(503), "retry"),
    (httpx.Response(400, json={"error": "bad"}), "rejected"),
])
def test_listenbrainz_outcomes(monkeypatch, answer, outcome):
    _fake_http(monkeypatch, listenbrainz, lambda request: answer)
    assert listenbrainz.submit("t", [scrobbles.listen_item(TRACK, 100)])[0] == outcome


def test_listenbrainz_unreachable_is_a_retry(monkeypatch):
    def refuse(request):
        raise httpx.ConnectError("nope", request=request)

    _fake_http(monkeypatch, listenbrainz, refuse)
    outcome, message = listenbrainz.submit("t", [scrobbles.listen_item(TRACK, 100)])
    assert outcome == "retry" and "ConnectError" in message


def test_a_token_check_learns_the_username(monkeypatch):
    _fake_http(monkeypatch, listenbrainz, lambda request: httpx.Response(200, json={"valid": True, "user_name": "blurfan"}))
    assert listenbrainz.validate("t") == ("valid", "blurfan")
    _fake_http(monkeypatch, listenbrainz, lambda request: httpx.Response(200, json={"valid": False}))
    assert listenbrainz.validate("t")[0] == "invalid"
    _fake_http(monkeypatch, listenbrainz, lambda request: httpx.Response(404))
    assert listenbrainz.validate("t", "https://maloja.example/apis/listenbrainz")[0] == "unverifiable"
    _fake_http(monkeypatch, listenbrainz, lambda request: httpx.Response(200, json={"status": "ok"}))
    assert listenbrainz.validate("t")[0] == "unverifiable"


@pytest.mark.parametrize("url, ok", [
    ("", True), ("https://maloja.example/apis/listenbrainz", True), ("http://10.0.0.5:42010", True),
    ("ftp://maloja.example", False), ("maloja.example", False), ("https://user:pw@host", False),
    ("https://host/?token=x", False),
    ("https://[broken", False), ("https://host:65536", False), ("https://host:bad", False),
    ("https://@host", False), ("http://[::1]:9000", True),
])
def test_server_addresses(url, ok):
    assert (listenbrainz.check_url(url) is None) is ok


# --- the Last.fm client -----------------------------------------------------------

def test_last_fm_signature():
    params = {"api_key": "xxx", "method": "auth.getSession", "token": "yyy", "format": "json"}
    # md5("api_keyxxx" "methodauth.getSession" "tokenyyy" "zzz"); format never counts.
    assert lastfm.sign(params, "zzz") == "75df1fdb6b738160924a52b1732fdde7"


def test_last_fm_scrobbles_are_indexed_and_signed(monkeypatch):
    seen = _fake_http(monkeypatch, lastfm, lambda request: httpx.Response(
        200, json={"scrobbles": {"@attr": {"accepted": 2, "ignored": 0}}}))
    one = scrobbles.listen_item(TRACK, 100, {"musicbrainz_trackid": [REC]}, now=1_700_000_100)
    two = scrobbles.listen_item({**TRACK, "album": "", "duration": 0}, 100, now=1_700_000_200)
    assert lastfm.scrobble("key", "secret", "sk", [one, two]) == ("ok", "")
    sent = dict(httpx.QueryParams(seen[0].content.decode()))
    assert sent["method"] == "track.scrobble" and sent["sk"] == "sk" and sent["format"] == "json"
    assert (sent["artist[0]"], sent["track[0]"], sent["timestamp[0]"], sent["album[0]"]) == ("Blur", "Song 2", "1700000000", "Blur")
    assert (sent["duration[0]"], sent["mbid[0]"]) == ("122", REC)
    assert sent["timestamp[1]"] == "1700000100" and "album[1]" not in sent and "duration[1]" not in sent
    unsigned = {k: v for k, v in sent.items() if k != "api_sig"}
    assert sent["api_sig"] == lastfm.sign(unsigned, "secret")


@pytest.mark.parametrize("code, outcome", [(9, "retry"), (11, "retry"), (29, "retry"), (13, "retry"), (6, "rejected")])
def test_last_fm_outcomes(monkeypatch, code, outcome):
    _fake_http(monkeypatch, lastfm, lambda request: httpx.Response(200, json={"error": code, "message": "x"}))
    assert lastfm.scrobble("k", "s", "sk", [scrobbles.listen_item(TRACK, 100)])[0] == outcome


def test_a_dead_session_says_to_reconnect(monkeypatch):
    _fake_http(monkeypatch, lastfm, lambda request: httpx.Response(403, json={"error": 9, "message": "Invalid session key"}))
    outcome, message = lastfm.scrobble("k", "s", "sk", [scrobbles.listen_item(TRACK, 100)])
    assert outcome == "retry" and "connect again" in message


def test_last_fm_retries_a_response_without_delivery_confirmation(monkeypatch):
    _fake_http(monkeypatch, lastfm, lambda request: httpx.Response(200, json={"status": "ok"}))
    assert lastfm.scrobble("k", "s", "sk", [scrobbles.listen_item(TRACK, 100)])[0] == "retry"


def test_connecting_swaps_an_approved_token_for_a_session(monkeypatch):
    def answer(request):
        sent = dict(httpx.QueryParams(request.content.decode()))
        if sent["method"] == "auth.getToken":
            return httpx.Response(200, json={"token": "tok"})
        assert sent["token"] == "tok"
        return httpx.Response(200, json={"session": {"name": "blurfan", "key": "session-key", "subscriber": 0}})

    _fake_http(monkeypatch, lastfm, answer)
    token = lastfm.get_token("key", "secret")
    assert lastfm.auth_url("key", token) == "https://www.last.fm/api/auth/?api_key=key&token=tok"
    assert lastfm.get_session("key", "secret", token) == ("session-key", "blurfan")


def test_an_unapproved_token_is_explained(monkeypatch):
    _fake_http(monkeypatch, lastfm, lambda request: httpx.Response(403, json={"error": 14, "message": "Unauthorized Token"}))
    with pytest.raises(lastfm.LastfmError, match="not been approved"):
        lastfm.get_session("k", "s", "tok")


# --- routes -----------------------------------------------------------------------

@pytest.fixture
def account(monkeypatch, outbox, settings):
    from routes import scrobbling

    writes = []

    def write(user_id, values):
        for key, value in values.items():
            writes.append((user_id, key, value))
            settings[(user_id, key)] = value

    monkeypatch.setattr(scrobbling, "get_setting", scrobbles.get_setting)
    monkeypatch.setattr(scrobbling, "set_account_settings", write)
    monkeypatch.setattr(scrobbling, "_is_env_override", lambda key, user_id=None: False)
    return writes


def test_peons_have_no_scrobbling(account):
    from routes import scrobbling

    for call in (scrobbling.scrobbling_status, scrobbling.lastfm_connect, scrobbling.lastfm_disconnect):
        with pytest.raises(HTTPException) as refused:
            call(_request(role="peon"))
        assert refused.value.status_code == 403


def test_last_fm_cannot_connect_until_an_admin_adds_the_key(account):
    from routes import scrobbling

    with pytest.raises(HTTPException) as refused:
        scrobbling.lastfm_connect(_request())
    assert refused.value.status_code == 409 and "admin" in refused.value.detail


def test_connecting_last_fm_saves_the_session_to_this_account_only(account, settings, monkeypatch):
    from core.models import LastfmFinishRequest
    from routes import scrobbling

    settings.update({"lastfm_api_key": "key", "lastfm_api_secret": "secret"})
    monkeypatch.setattr(scrobbling.lastfm, "get_token", lambda key, secret: "tok")
    started = scrobbling.lastfm_connect(_request())
    assert started == {"url": "https://www.last.fm/api/auth/?api_key=key&token=tok", "token": "tok"}

    monkeypatch.setattr(scrobbling.lastfm, "get_session", lambda key, secret, token: ("session-key", "blurfan"))
    finished = scrobbling.lastfm_finish(LastfmFinishRequest(token="tok"), _request())
    assert account == [("u1", "lastfm_session_key", "session-key"), ("u1", "lastfm_user", "blurfan")]
    assert finished["connected"] and finished["user"] == "blurfan"


def test_disconnecting_last_fm_forgets_the_session_and_what_was_waiting(account, settings, outbox):
    from routes import scrobbling

    settings.update({"lastfm_api_key": "key", "lastfm_api_secret": "secret", ("u1", "lastfm_session_key"): "sk"})
    _queue(outbox, "u1", "lastfm", "One")
    _queue(outbox, "u1", "listenbrainz", "One")
    result = scrobbling.lastfm_disconnect(_request())
    assert ("u1", "lastfm_session_key", "") in account and not result["connected"]
    assert [r[1] for r in _rows(outbox)] == ["listenbrainz"]


def test_a_refused_last_fm_approval_is_a_400(account, settings, monkeypatch):
    from core.models import LastfmFinishRequest
    from routes import scrobbling

    settings.update({"lastfm_api_key": "key", "lastfm_api_secret": "secret"})

    def refuse(key, secret, token):
        raise lastfm.LastfmError("Last.fm says it has not been approved yet.", 14)

    monkeypatch.setattr(scrobbling.lastfm, "get_session", refuse)
    with pytest.raises(HTTPException) as refused:
        scrobbling.lastfm_finish(LastfmFinishRequest(token="tok"), _request())
    assert refused.value.status_code == 400 and account == []


@pytest.fixture
def lb_test(monkeypatch):
    """The ListenBrainz Test button, with saved settings and a token check faked."""
    from routes import connection_tests

    saved = {"listenbrainz_token": "saved-token", "listenbrainz_url": ""}
    checked, writes = [], []
    monkeypatch.setattr(connection_tests, "listenbrainz_credentials",
                        lambda user_id: (saved["listenbrainz_token"], saved["listenbrainz_url"]))
    monkeypatch.setattr(connection_tests, "_is_env_override", lambda key, user_id=None: False)
    monkeypatch.setattr(connection_tests, "set_account_settings",
                        lambda user_id, values: writes.extend((user_id, key, value) for key, value in values.items()))
    monkeypatch.setattr(connection_tests.listenbrainz, "validate",
                        lambda token, url=None: checked.append((token, url)) or ("valid", "blurfan"))
    return SimpleNamespace(test=connection_tests.test_listenbrainz_connection, saved=saved, checked=checked, writes=writes)


def test_testing_the_saved_token_saves_whose_it_is(lb_test):
    result = lb_test.test(_request(), None)
    assert result["success"] and result["saved"] and "as blurfan" in result["message"]
    assert lb_test.writes == [("u1", "listenbrainz_user", "blurfan")]


def test_a_typed_token_is_tried_but_its_name_waits_for_save(lb_test):
    from core.models import TestListenbrainzRequest

    result = lb_test.test(_request(), TestListenbrainzRequest(token="new-token"))
    assert lb_test.checked == [("new-token", "")]
    assert result["user"] == "blurfan" and not result["saved"] and lb_test.writes == []


def test_only_admins_test_a_server_address_from_the_form(lb_test):
    from core.models import TestListenbrainzRequest

    lb_test.saved["listenbrainz_url"] = "https://maloja.example/apis/listenbrainz"
    form = TestListenbrainzRequest(token="new-token", url="https://koito.example")
    assert not lb_test.test(_request(), form)["success"]
    assert lb_test.checked == []
    assert lb_test.test(_request(role="admin", admin=True), form)["success"]
    assert lb_test.checked == [("new-token", "https://koito.example")]


def test_a_saved_token_is_only_tested_against_its_saved_server(lb_test):
    from core.models import TestListenbrainzRequest

    form = TestListenbrainzRequest(url="https://koito.example")
    assert not lb_test.test(_request(role="admin", admin=True), form)["success"]
    assert lb_test.checked == []


def test_peons_cannot_test_listenbrainz(lb_test):
    with pytest.raises(HTTPException):
        lb_test.test(_request(role="peon"), None)


# --- settings ---------------------------------------------------------------------

def test_scrobbling_credentials_are_private_and_masked():
    from core.settings import SENSITIVE_SETTINGS, USER_PRIVATE_KEYS, USER_SETTINGS_KEYS

    for key in ("listenbrainz_token", "listenbrainz_url", "listenbrainz_user", "lastfm_session_key", "lastfm_user"):
        assert key in USER_SETTINGS_KEYS and key in USER_PRIVATE_KEYS, key
    assert {"listenbrainz_token", "lastfm_session_key", "lastfm_api_key", "lastfm_api_secret"} <= SENSITIVE_SETTINGS
    # The install's Last.fm key is shared, and only an admin may set it.
    assert "lastfm_api_key" not in USER_SETTINGS_KEYS and "lastfm_api_secret" not in USER_SETTINGS_KEYS


def test_a_last_fm_session_is_connected_not_typed():
    from core.models import SettingsUpdate

    assert "lastfm_session_key" not in SettingsUpdate.model_fields
    assert "lastfm_user" not in SettingsUpdate.model_fields


@pytest.mark.parametrize("key", ["listenbrainz_token", "listenbrainz_url", "lastfm_session_key"])
def test_personal_environment_settings_only_apply_to_single_user_mode(monkeypatch, key):
    from core import settings as core_settings

    monkeypatch.setenv(key.upper(), "deploy-value")

    @contextmanager
    def no_saved_value():
        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE TABLE user_settings (user_id TEXT, key TEXT, value TEXT)")
            yield conn

    monkeypatch.setattr(core_settings, "db_conn", no_saved_value)
    assert core_settings.get_setting(key) == "deploy-value"
    assert core_settings._is_env_override(key)
    assert core_settings.get_setting(key, user_id="u1") == ""
    assert not core_settings._is_env_override(key, user_id="u1")


def test_save_refuses_a_server_address_that_is_not_one(monkeypatch):
    from core.models import SettingsUpdate
    from routes import settings as settings_routes

    writes = []
    monkeypatch.setattr(settings_routes, "_is_env_override", lambda key, user_id=None: False)
    monkeypatch.setattr(settings_routes, "set_account_settings", lambda *write: writes.append(write))
    monkeypatch.setattr(settings_routes, "get_settings", lambda request, scope="mine": {"settings": {}})

    with pytest.raises(HTTPException) as refused:
        settings_routes.update_settings(
            SettingsUpdate(listenbrainz_token="new-token", listenbrainz_url="https://[broken"), _request()
        )
    assert refused.value.status_code == 400 and writes == []

    settings_routes.update_settings(
        SettingsUpdate(listenbrainz_token="new-token", listenbrainz_url=" https://maloja.example/apis/listenbrainz/ "),
        _request(),
    )
    assert writes == [("u1", {"listenbrainz_token": "new-token", "listenbrainz_url": "https://maloja.example/apis/listenbrainz"})]


def test_clearing_the_listenbrainz_token_drops_only_its_waiting_listens(outbox, monkeypatch):
    from core.models import SettingsUpdate
    from routes import settings as settings_routes

    writes = []
    monkeypatch.setattr(settings_routes, "_is_env_override", lambda key, user_id=None: False)
    monkeypatch.setattr(settings_routes, "set_account_settings", lambda *write: writes.append(write))
    monkeypatch.setattr(settings_routes, "get_settings", lambda request, scope: {"settings": {}})
    _queue(outbox, "u1", "listenbrainz", "Mine")
    _queue(outbox, "u1", "lastfm", "Mine")
    _queue(outbox, "someone-else", "listenbrainz", "Theirs")

    settings_routes.update_settings(SettingsUpdate(listenbrainz_token=""), _request())

    assert writes == [("u1", {"listenbrainz_token": "", "listenbrainz_user": ""})]
    assert [(row[0], row[1]) for row in _rows(outbox)] == [("u1", "lastfm"), ("someone-else", "listenbrainz")]


# --- the player hands plays over --------------------------------------------------

def test_a_scrobbling_hiccup_never_costs_the_play(monkeypatch):
    from routes import player

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("no such table: scrobble_queue")

    monkeypatch.setattr(player.scrobbles, "enqueue", boom)
    player._pass_on("u1", TRACK, 150, Path("/music/x.flac"))  # does not raise
