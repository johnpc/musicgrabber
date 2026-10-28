"""The Settings "Test" buttons that reach outward are not for everyone, and not for sale.

Two things were open to any signed-in account, a peon included:

- Send Test Email filled in the *saved* SMTP password whenever none was typed, even
  when the request named a different mail server. Point it at a server you run and
  the real password arrives there.
- Test Apprise calls whatever URL it is given, from the server's own network.

Peons have no Settings, and a moved destination has to bring its own password.
"""

import os
import sys
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.models import TestAppriseRequest, TestEmailRequest, TestSpotifyCookiesRequest, TestYouTubeCookiesRequest
from routes import connection_tests

SAVED = {
    "smtp_host": "smtp.example.com", "smtp_port": 587, "smtp_user": "karl", "smtp_pass": "the-saved-password",
    "smtp_from": "mg@example.com", "smtp_to": "karl@example.com", "smtp_tls": True,
}


def _request(role="admin"):
    return SimpleNamespace(state=SimpleNamespace(user_id=None, user={"role": role}, is_admin=role == "admin"))


@pytest.fixture
def sent(monkeypatch):
    """What would have been handed to the mail server, and nothing actually sent."""
    calls = []
    monkeypatch.setattr(connection_tests, "_get_typed_setting", lambda key, user_id=None: SAVED.get(key))
    monkeypatch.setattr(connection_tests, "send_test_email", lambda **kw: (calls.append(kw) or (True, "sent")))
    return calls


def test_the_form_as_saved_uses_the_saved_password(sent):
    body = TestEmailRequest(smtp_host="smtp.example.com", smtp_port=587, smtp_user="karl",
                            smtp_from="mg@example.com", smtp_to="karl@example.com", smtp_tls=True)

    assert connection_tests.test_email_notification(_request(), body)["success"] is True
    assert sent[0]["smtp_pass"] == "the-saved-password"


def test_a_changed_server_does_not_get_the_saved_password(sent):
    body = TestEmailRequest(smtp_host="mail.attacker.example", smtp_port=25)

    result = connection_tests.test_email_notification(_request("user"), body)

    assert result["success"] is False and "password" in result["message"]
    assert sent == [], "nothing may be sent to a server the saved password was never meant for"


@pytest.mark.parametrize("field,value", [("smtp_user", "someone-else"), ("smtp_port", 25), ("smtp_to", "them@elsewhere.example")])
def test_any_moved_destination_needs_its_own_password(sent, field, value):
    result = connection_tests.test_email_notification(_request("user"), TestEmailRequest(**{field: value}))

    assert result["success"] is False and sent == []


def test_a_changed_server_with_a_password_typed_for_it_is_fine(sent):
    body = TestEmailRequest(smtp_host="mail.other.example", smtp_pass="typed-for-this-one")

    assert connection_tests.test_email_notification(_request(), body)["success"] is True
    assert sent[0]["smtp_host"] == "mail.other.example" and sent[0]["smtp_pass"] == "typed-for-this-one"


def test_a_server_with_no_saved_password_is_not_blocked(sent, monkeypatch):
    monkeypatch.setattr(connection_tests, "_get_typed_setting", lambda key, user_id=None: {**SAVED, "smtp_pass": ""}.get(key))

    assert connection_tests.test_email_notification(_request(), TestEmailRequest(smtp_host="open.relay.example"))["success"]


@pytest.mark.parametrize("call,body", [
    (connection_tests.test_email_notification, TestEmailRequest()),
    (connection_tests.test_apprise_notification, TestAppriseRequest(url="json://10.0.0.5:8080/restart")),
    (connection_tests.test_youtube_cookies, TestYouTubeCookiesRequest(cookies="x")),
    (connection_tests.test_spotify_cookies, TestSpotifyCookiesRequest(cookies="x")),
])
def test_a_peon_may_not_press_any_of_them(sent, call, body):
    with pytest.raises(HTTPException) as refused:
        call(_request("peon"), body)

    assert refused.value.status_code == 403 and sent == []
