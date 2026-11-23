"""Settings, Connections: the ListenBrainz and Last.fm sections are there, wired up,
and keep the install's Last.fm key in an admin's hands."""

import re

import pytest

from app_source import ROOT, app_js, app_js_files
from test_ui_load_order import PAGE_SCRIPTS, _load

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui

HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")


def _element(element_id: str) -> str:
    match = re.search(rf'<[^>]*\bid="{element_id}"[^>]*>', HTML)
    assert match, f"#{element_id} is missing from index.html"
    return match.group(0)


def _row_of(element_id: str) -> str:
    """The opening tag of the settings row holding an element."""
    position = HTML.index(f'id="{element_id}"')
    return re.findall(r'<div class="settings-row[^"]*"[^>]*>', HTML[:position])[-1]


def test_every_scrobbling_setting_has_its_field():
    js = app_js()
    for key, element_id in {
        "listenbrainz_token": "settingListenbrainzToken",
        "listenbrainz_url": "settingListenbrainzUrl",
        "listenbrainz_user": "settingListenbrainzUser",
        "lastfm_api_key": "settingLastfmApiKey",
        "lastfm_api_secret": "settingLastfmApiSecret",
    }.items():
        assert f"'{key}': '{element_id}'" in js, key
        _element(element_id)


def test_secrets_are_password_fields():
    for element_id in ("settingListenbrainzToken", "settingLastfmApiKey", "settingLastfmApiSecret"):
        assert 'type="password"' in _element(element_id), element_id


def test_the_last_fm_key_is_an_admins_and_connecting_is_everyones():
    assert "admin-only" in _row_of("settingLastfmApiKey")
    assert "admin-only" in _row_of("settingLastfmApiSecret")
    section = HTML[HTML.index('>Last.fm</h3>') - 200:HTML.index('>Last.fm</h3>')]
    assert 'class="settings-section"' in section  # the section itself shows for every account


def test_the_buttons_are_wired():
    js = app_js()
    for element_id, handler in (
        ("testListenbrainzBtn", "testConnection('listenbrainz')"),
        ("lastfmConnectBtn", "startLastfmConnect"),
        ("lastfmFinishBtn", "finishLastfmConnect"),
        ("lastfmDisconnectBtn", "disconnectLastfm"),
    ):
        _element(element_id)
        assert f"getElementById('{element_id}').addEventListener('click'" in js, element_id
        assert handler in js, handler
    for element_id in ("listenbrainzTestResult", "listenbrainzScrobbleStatus", "lastfmStatus",
                       "lastfmFinish", "lastfmAuthLink"):
        _element(element_id)


def test_opening_settings_refreshes_the_scrobbling_status():
    js = app_js()
    assert "loadScrobblingStatus();" in js
    assert "apiFetch('/api/scrobbling/status')" in js


def test_saving_lastfm_keys_enables_connect_without_reopening_settings(tmp_path):
    check = tmp_path / "check-lastfm-settings.js"
    check.write_text("""
        (async () => {
            const fields = new Map();
            for (const id of [
                'saveSettingsBtn', 'settingsSaveResult', 'settingNotifyOn',
                'settingNotifyOnSingles', 'settingNotifyOnPlaylists', 'settingNotifyOnBulk',
                'settingNotifyOnErrors', 'settingLastfmApiKey', 'settingLastfmApiSecret',
                'listenbrainzScrobbleStatus', 'lastfmStatus', 'lastfmConnectBtn', 'lastfmDisconnectBtn',
            ]) fields.set(id, {value: '', dataset: {}, classList: {remove() {}}});

            document = new Proxy(document, {
                get(target, key) {
                    return key === 'getElementById' ? id => fields.get(id) : target[key];
                },
            });
            showToast = () => {};
            checkSavedSettings = async () => {};
            apiFetch = async (path, request) => {
                if (path === '/api/settings' && request.method === 'PUT') {
                    return {ok: true, json: async () => ({
                        updated: ['lastfm_api_key', 'lastfm_api_secret'],
                    })};
                }
                if (path === '/api/scrobbling/status') {
                    return {ok: true, json: async () => ({lastfm: {available: true}})};
                }
                throw new Error('Unexpected request ' + path);
            };

            showScrobblingStatus({lastfm: {available: false}});
            const connect = fields.get('lastfmConnectBtn');
            if (!connect.disabled) throw new Error('Connect was enabled without an API key');
            fields.get('settingLastfmApiKey').value = 'key';
            fields.get('settingLastfmApiSecret').value = 'secret';
            await saveSettings();
            await Promise.resolve();
            if (connect.disabled) throw new Error('Connect stayed disabled after saving the API key');
        })();
    """, encoding="utf-8")

    assert _load(PAGE_SCRIPTS + app_js_files()[:-1] + [check])["errors"] == []


def test_the_approval_tab_cannot_reach_back_into_the_app():
    assert "popup.opener = null" in app_js()
    assert 'rel="noopener noreferrer"' in _element("lastfmAuthLink")
