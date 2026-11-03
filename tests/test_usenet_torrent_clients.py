"""The SABnzbd and qBittorrent clients, and the Settings Test buttons built on them.

Both services are somebody else's server on somebody else's network, so what
matters most here is what happens when they say no: a wrong key, a login that
is wanted, a folder that is not mounted, a server that is simply not there.
Nothing here touches a network; httpx is given a script to follow.
"""

import os
import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.models import TestProwlarrRequest, TestQbittorrentRequest, TestSabnzbdRequest
from routes import connection_tests
from toolkit import prowlarr, qbittorrent, sabnzbd


# ---------------------------------------------------------------------------
# SABnzbd
# ---------------------------------------------------------------------------

class _Reply:
    def __init__(self, data=None, text="", status=200):
        self._data, self.text, self.status = data, text, status

    def raise_for_status(self):
        if self.status >= 400:
            raise httpx.HTTPStatusError("bad", request=httpx.Request("GET", "http://sab"),
                                        response=httpx.Response(self.status))

    def json(self):
        if self._data is None:
            raise ValueError("not json")
        return self._data


@pytest.fixture
def sab(monkeypatch):
    """SABnzbd configured, answering from a dict of mode -> reply, and a record of what was asked."""
    asked = []
    answers = {}
    saved = {"sabnzbd_url": "http://sab:8080/", "sabnzbd_api_key": "sabkey"}
    monkeypatch.setattr(sabnzbd, "get_setting", lambda key, default="": saved.get(key, default))

    def get(url, params, timeout):
        asked.append((url, params))
        reply = answers[params["mode"]]
        if isinstance(reply, Exception):
            raise reply
        return reply
    monkeypatch.setattr(sabnzbd.httpx, "get", get)
    return SimpleNamespace(asked=asked, answers=answers, saved=saved)


def test_sabnzbd_asks_with_the_saved_address_and_key(sab):
    sab.answers["version"] = _Reply({"version": "4.3.2"})

    sabnzbd._api("version")

    (url, params), = sab.asked
    assert url == "http://sab:8080/api"
    assert params == {"mode": "version", "output": "json", "apikey": "sabkey"}


def test_sabnzbd_not_configured_says_so_instead_of_asking(sab):
    sab.saved.clear()

    with pytest.raises(RuntimeError, match="not configured"):
        sabnzbd._api("version")
    assert sab.asked == []
    assert sabnzbd.sabnzbd_configured() is False


def test_a_wrong_key_comes_back_as_plain_text_and_is_reported_as_such(sab):
    sab.answers["queue"] = _Reply(text="API Key Incorrect")

    with pytest.raises(RuntimeError, match="API Key Incorrect"):
        sabnzbd._api("queue")


def test_a_json_error_from_sabnzbd_is_raised_with_its_words(sab):
    sab.answers["queue"] = _Reply({"status": False, "error": "not implemented"})

    with pytest.raises(RuntimeError, match="not implemented"):
        sabnzbd._api("queue")


def test_a_server_error_is_not_swallowed(sab):
    sab.answers["queue"] = _Reply({}, status=500)

    with pytest.raises(httpx.HTTPStatusError):
        sabnzbd._api("queue")


def test_the_queue_and_the_history_are_listed_together(sab):
    sab.answers["queue"] = _Reply({"queue": {"paused": True, "slots": [
        {"nzo_id": "q1", "filename": "Album A", "status": "Downloading", "percentage": "42"}]}})
    sab.answers["history"] = _Reply({"history": {"slots": [
        {"nzo_id": "h1", "name": "Album B", "status": "Completed", "storage": "/done/Album B", "pp": "D"},
        {"nzo_id": "h2", "name": "Album C", "status": "Failed", "fail_message": "missing articles"},
        {"nzo_id": "h3", "name": "Album D", "status": "Extracting"}]}})

    jobs = {j.nzo_id: j for j in sabnzbd.list_jobs()}

    assert jobs["q1"].state == "downloading" and jobs["q1"].percentage == 42 and jobs["q1"].queue_paused
    assert jobs["h1"].state == "completed" and jobs["h1"].storage == "/done/Album B"
    assert jobs["h2"].state == "failed" and jobs["h2"].fail_message == "missing articles"
    assert jobs["h3"].state == "processing" and jobs["h3"].storage == ""


def test_an_empty_sabnzbd_lists_nothing(sab):
    sab.answers["queue"] = _Reply({"queue": {}})
    sab.answers["history"] = _Reply({"history": {}})

    assert sabnzbd.list_jobs() == []


def test_a_garbled_percentage_is_zero_not_a_crash():
    assert sabnzbd._from_queue({"nzo_id": "n", "filename": "X", "status": "Queued", "percentage": "soon"}).percentage == 0


def test_jobs_are_found_by_name_however_it_was_spaced(sab):
    sab.answers["queue"] = _Reply({"queue": {"slots": [
        {"nzo_id": "q1", "filename": "George.Michael-Faith", "status": "Queued"},
        {"nzo_id": "q2", "filename": "Someone Else - Album", "status": "Queued"}]}})
    sab.answers["history"] = _Reply({"history": {"slots": []}})

    assert [j.nzo_id for j in sabnzbd.jobs_named("George Michael - Faith")] == ["q1"]


def test_one_job_is_found_in_the_queue_then_in_history_then_nowhere(sab):
    sab.answers["queue"] = _Reply({"queue": {"slots": [{"nzo_id": "n1", "filename": "A", "status": "Queued"}]}})
    sab.answers["history"] = _Reply({"history": {"slots": [{"nzo_id": "n2", "name": "B", "status": "Completed"}]}})

    assert sabnzbd.job("n1").state == "queued"
    assert sabnzbd.job("n2").state == "completed"
    assert sabnzbd.job("n3") is None


def test_the_sabnzbd_test_button_wording(sab):
    sab.answers["version"] = _Reply({"version": "4.3.2"})
    sab.answers["queue"] = _Reply({"queue": {"paused": False}})
    assert sabnzbd.check_connection("http://sab", "key") == (True, "Connected to SABnzbd 4.3.2.")

    sab.answers["queue"] = _Reply({"queue": {"paused": True}})
    ok, message = sabnzbd.check_connection("http://sab", "key")
    assert ok and "queue is paused" in message

    sab.answers["queue"] = _Reply(text="API Key Incorrect")
    ok, message = sabnzbd.check_connection("http://sab", "key")
    assert not ok and message == "SABnzbd said no: API Key Incorrect"

    sab.answers["version"] = httpx.ConnectError("connection refused")
    ok, message = sabnzbd.check_connection("http://sab", "key")
    assert not ok and "Could not reach SABnzbd" in message


# ---------------------------------------------------------------------------
# qBittorrent
# ---------------------------------------------------------------------------

@pytest.fixture
def qb(monkeypatch):
    """qBittorrent configured, answering a script of handlers; a log of every request."""
    saved = {"qbittorrent_url": "http://qb:8080", "qbittorrent_username": "", "qbittorrent_password": ""}
    monkeypatch.setattr(qbittorrent, "get_setting", lambda key, default="": saved.get(key, default))
    monkeypatch.setattr(qbittorrent, "_cookies", {})
    log = []
    routes = {}
    real_client = httpx.Client

    def handler(request):
        log.append((request.method, request.url.path, dict(request.url.params), request.headers.get("cookie")))
        reply = routes[request.url.path]
        return reply(request) if callable(reply) else reply
    monkeypatch.setattr(qbittorrent.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    return SimpleNamespace(saved=saved, routes=routes, log=log)


def test_a_qbittorrent_that_asks_for_nothing_is_just_asked(qb):
    qb.routes["/api/v2/app/version"] = httpx.Response(200, text="v5.0.1")

    assert qbittorrent._get("/app/version").text == "v5.0.1"
    assert qb.log == [("GET", "/api/v2/app/version", {}, None)]


def test_qbittorrent_not_configured_says_so(qb):
    qb.saved["qbittorrent_url"] = ""

    with pytest.raises(RuntimeError, match="not configured"):
        qbittorrent._get("/app/version")
    assert qbittorrent.qbittorrent_configured() is False


def test_a_login_is_wanted_but_not_set_says_where_to_set_it(qb):
    qb.routes["/api/v2/app/version"] = httpx.Response(403)

    with pytest.raises(RuntimeError, match="wants a login"):
        qbittorrent._get("/app/version")


# Up to 5.1: a 200, "Ok." and an SID cookie. 5.2 renamed the cookie QBT_SID_<port>,
# and 5.3 says yes with an empty 204 (issue #106). Measured against a real 5.3.0.
@pytest.mark.parametrize("status,body,cookie", [
    (200, "Ok.", "SID"), (200, "Ok.", "QBT_SID_8080"), (204, "", "QBT_SID_8080"),
])
def test_a_login_is_made_once_wanted_and_the_session_is_kept(qb, status, body, cookie):
    qb.saved.update(qbittorrent_username="karl", qbittorrent_password="pw")
    state = {"in": False}

    def version(request):
        logged_in = f"{cookie}=abc" in (request.headers.get("cookie") or "")
        return httpx.Response(200, text="v5") if logged_in else httpx.Response(403)

    def login(request):
        state["in"] = True
        return httpx.Response(status, text=body, headers={"set-cookie": f"{cookie}=abc; Path=/"})
    qb.routes["/api/v2/app/version"] = version
    qb.routes["/api/v2/auth/login"] = login

    assert qbittorrent._get("/app/version").text == "v5"
    # The second call reuses the cookie rather than logging in again.
    logins_before = sum(1 for entry in qb.log if entry[1].endswith("/auth/login"))
    assert qbittorrent._get("/app/version").text == "v5"
    assert sum(1 for entry in qb.log if entry[1].endswith("/auth/login")) == logins_before == 1


# 5.3 says no with a 401; before that, a 200 and "Fails.". A 200 with anything else
# (a reverse proxy's login page, say) is no login either.
@pytest.mark.parametrize("status,body", [(200, "Fails."), (401, ""), (200, "<html>Sign in</html>")])
def test_a_refused_login_is_reported_as_a_refused_login(qb, status, body):
    qb.saved.update(qbittorrent_username="karl", qbittorrent_password="wrong")
    qb.routes["/api/v2/app/version"] = httpx.Response(403)
    qb.routes["/api/v2/auth/login"] = httpx.Response(status, text=body)

    with pytest.raises(RuntimeError, match="refused the username or password"):
        qbittorrent._get("/app/version")


def test_a_server_error_is_not_swallowed_by_qbittorrent_either(qb):
    qb.routes["/api/v2/app/version"] = httpx.Response(500)

    with pytest.raises(httpx.HTTPStatusError):
        qbittorrent._get("/app/version")


def test_a_torrent_with_most_fields_missing_still_reads():
    torrent = qbittorrent._torrent({"hash": "ABCDEF"})

    assert torrent.hash == "abcdef" and torrent.state == "unknown" and torrent.progress == 0
    assert torrent.availability == -1 and torrent.has_metadata is True and torrent.content_path == ""


def test_torrents_are_listed_looked_up_and_their_files_named(qb):
    row = {"hash": "AAAA", "name": "Album", "state": "uploading", "progress": 1, "content_path": "/dl/Album"}
    qb.routes["/api/v2/torrents/info"] = httpx.Response(200, json=[row])
    qb.routes["/api/v2/torrents/files"] = httpx.Response(200, json=[{"name": "Album/01.flac"}, {"name": "Album/02.flac"}])

    assert [t.hash for t in qbittorrent.torrents()] == ["aaaa"]
    assert qbittorrent.torrent("AAAA").finished is True
    assert qbittorrent.files("AAAA") == ["Album/01.flac", "Album/02.flac"]
    # Filtering by category is passed through, and no category means all of them.
    qbittorrent.torrents("music")
    assert qb.log[0][2] == {} and qb.log[-1][2] == {"category": "music"}


def test_a_torrent_qbittorrent_has_not_heard_of_is_none(qb):
    qb.routes["/api/v2/torrents/info"] = httpx.Response(200, json=[])

    assert qbittorrent.torrent("dead") is None


def test_the_save_folder_loses_its_trailing_slash(qb):
    qb.routes["/api/v2/app/preferences"] = httpx.Response(200, json={"save_path": "/downloads/"})

    assert qbittorrent.save_path() == "/downloads"


def test_the_qbittorrent_test_button_wording(qb):
    qb.routes["/api/v2/app/version"] = httpx.Response(200, text="v5.0.1")
    qb.routes["/api/v2/app/preferences"] = httpx.Response(200, json={"save_path": "/downloads/"})
    assert qbittorrent.check_connection("http://qb:8080", "", "") == (
        True, "Connected to qBittorrent v5.0.1, saving to /downloads.")

    qb.routes["/api/v2/app/version"] = httpx.Response(403)
    ok, message = qbittorrent.check_connection("http://qb:8080", "", "")
    assert not ok and "wants a login" in message

    def unreachable(request):
        raise httpx.ConnectError("connection refused")
    qb.routes["/api/v2/app/version"] = unreachable
    ok, message = qbittorrent.check_connection("http://qb:8080", "", "")
    assert not ok and "Could not reach qBittorrent" in message


# ---------------------------------------------------------------------------
# The Settings Test buttons: who may press them, and what they say
# ---------------------------------------------------------------------------

def _request(role="admin"):
    return SimpleNamespace(state=SimpleNamespace(user_id=None, user={"role": role}, is_admin=role == "admin"))


@pytest.fixture
def saved(monkeypatch):
    values = {}
    monkeypatch.setattr(connection_tests, "_get_typed_setting", lambda key, user_id=None: values.get(key))
    return values


@pytest.mark.parametrize("button,body", [
    (connection_tests.test_prowlarr_connection, TestProwlarrRequest()),
    (connection_tests.test_sabnzbd_connection, TestSabnzbdRequest()),
    (connection_tests.test_qbittorrent_connection, TestQbittorrentRequest()),
])
def test_only_an_admin_may_press_these(button, body, saved):
    with pytest.raises(HTTPException) as caught:
        button(_request("user"), body)

    assert caught.value.status_code == 403


def test_prowlarr_wants_both_an_address_and_a_key(saved):
    result = connection_tests.test_prowlarr_connection(_request(), TestProwlarrRequest(url="http://p"))

    assert result["success"] is False and "API key" in result["message"]


def test_prowlarr_tests_the_saved_details_when_the_form_is_empty_and_the_typed_ones_when_not(saved, monkeypatch):
    saved.update(prowlarr_url="http://saved", prowlarr_api_key="savedkey")
    asked = []
    monkeypatch.setattr(prowlarr, "check_connection", lambda url, key: (asked.append((url, key)) or (True, "fine", None)))

    connection_tests.test_prowlarr_connection(_request(), None)
    result = connection_tests.test_prowlarr_connection(_request(), TestProwlarrRequest(url="http://typed", api_key="typedkey"))

    assert asked == [("http://saved", "savedkey"), ("http://typed", "typedkey")]
    assert result == {"success": True, "message": "fine", "warning": None}


@pytest.fixture
def sab_button(saved, monkeypatch):
    saved.update(sabnzbd_url="http://sab", sabnzbd_api_key="key")
    monkeypatch.setattr(sabnzbd, "check_connection", lambda url, key: (True, "Connected to SABnzbd 4."))
    monkeypatch.setattr(prowlarr, "prowlarr_configured", lambda: False)
    return saved


def test_sabnzbd_wants_both_an_address_and_a_key(saved):
    result = connection_tests.test_sabnzbd_connection(_request(), TestSabnzbdRequest(url="http://sab"))

    assert result["success"] is False and "API key" in result["message"]


def test_sabnzbd_that_says_no_is_a_failure_with_its_reason(sab_button, monkeypatch):
    monkeypatch.setattr(sabnzbd, "check_connection", lambda url, key: (False, "SABnzbd said no: API Key Incorrect"))

    result = connection_tests.test_sabnzbd_connection(_request(), None)

    assert result == {"success": False, "message": "SABnzbd said no: API Key Incorrect"}


def test_sabnzbd_without_a_completed_folder_warns_that_nothing_can_be_imported(sab_button):
    result = connection_tests.test_sabnzbd_connection(_request(), None)

    assert result["success"] and result["warning"] and "mount SABnzbd's completed folder" in result["message"]


def test_sabnzbd_with_a_folder_that_is_not_there_says_to_check_the_mount(sab_button, tmp_path):
    result = connection_tests.test_sabnzbd_connection(_request(), TestSabnzbdRequest(downloads_path=str(tmp_path / "nope")))

    assert result["warning"] and "cannot see" in result["message"]


def test_sabnzbd_with_a_folder_it_cannot_write_to_says_so(sab_button, tmp_path, monkeypatch):
    monkeypatch.setattr(connection_tests.os, "access", lambda path, mode: False)

    result = connection_tests.test_sabnzbd_connection(_request(), TestSabnzbdRequest(downloads_path=str(tmp_path)))

    assert result["warning"] and "cannot write" in result["message"]


def test_sabnzbd_with_everything_in_place_is_a_clean_pass(sab_button, tmp_path):
    result = connection_tests.test_sabnzbd_connection(_request(), TestSabnzbdRequest(downloads_path=str(tmp_path)))

    assert result == {"success": True, "message": "Connected to SABnzbd 4. Completed folder visible and writable."}


def test_sabnzbd_passes_on_prowlarrs_category_warning(sab_button, tmp_path, monkeypatch):
    monkeypatch.setattr(prowlarr, "prowlarr_configured", lambda: True)
    monkeypatch.setattr(prowlarr, "usenet_categories", lambda: ["prowlarr"])
    monkeypatch.setattr(sabnzbd, "category_unpacks", lambda category, **kw: False)

    result = connection_tests.test_sabnzbd_connection(_request(), TestSabnzbdRequest(downloads_path=str(tmp_path)))

    assert result["warning"] and "set not to unpack" in result["message"]


def test_qbittorrent_wants_an_address(saved):
    result = connection_tests.test_qbittorrent_connection(_request(), TestQbittorrentRequest())

    assert result["success"] is False and "Web UI" in result["message"]


@pytest.fixture
def qb_button(saved, monkeypatch):
    saved.update(qbittorrent_url="http://qb")
    asked = []
    monkeypatch.setattr(qbittorrent, "check_connection",
                        lambda url, user, password: (asked.append((url, user, password)) or (True, "Connected to qBittorrent v5.")))
    return SimpleNamespace(saved=saved, asked=asked)


def test_qbittorrent_that_says_no_is_a_failure(qb_button, monkeypatch):
    monkeypatch.setattr(qbittorrent, "check_connection", lambda *a: (False, "qBittorrent wants a login"))

    assert connection_tests.test_qbittorrent_connection(_request(), None) == {
        "success": False, "message": "qBittorrent wants a login"}


def test_qbittorrent_uses_typed_credentials_over_saved_ones(qb_button):
    qb_button.saved.update(qbittorrent_username="saved", qbittorrent_password="savedpw")

    connection_tests.test_qbittorrent_connection(_request(), TestQbittorrentRequest(username="typed", password="typedpw"))
    connection_tests.test_qbittorrent_connection(_request(), None)

    assert qb_button.asked == [("http://qb", "typed", "typedpw"), ("http://qb", "saved", "savedpw")]


def test_qbittorrent_folder_warnings_and_the_clean_pass(qb_button, tmp_path, monkeypatch):
    no_folder = connection_tests.test_qbittorrent_connection(_request(), None)
    assert no_folder["warning"] and "mount that folder" in no_folder["message"]

    missing = connection_tests.test_qbittorrent_connection(
        _request(), TestQbittorrentRequest(downloads_path=str(tmp_path / "nope")))
    assert missing["warning"] and "cannot read" in missing["message"]

    ok = connection_tests.test_qbittorrent_connection(_request(), TestQbittorrentRequest(downloads_path=str(tmp_path)))
    assert ok["success"] and "warning" not in ok and "seeding carries on" in ok["message"]
