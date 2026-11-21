"""Renaming a watched playlist and naming an M3U copy use our own dialog, not prompt()."""
import re
import shutil
import subprocess

import pytest

from app_source import ROOT

# Web UI checks: tests/run_tests.sh --ui runs only these.
pytestmark = pytest.mark.ui


def _function(source, name):
    match = re.search(rf"^        (?:async )?function {name}\(.*?^        \}}", source, re.S | re.M)
    assert match, name
    return match.group(0)


def test_watched_names_are_asked_for_in_our_own_dialog():
    """prompt() froze the page; the dialog keeps the typed name when the server objects."""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for Watched page checks")
    source = (ROOT / "static" / "js" / "watched.js").read_text()
    core = (ROOT / "static" / "js" / "core.js").read_text()
    html = (ROOT / "static" / "index.html").read_text()
    assert "prompt(" not in source
    assert re.search(r'<dialog\b[^>]*id="watchedNameDialog"', html)
    assert re.search(r'<input\b[^>]*id="watchedNameInput"[^>]*\bautofocus\b', html)
    for element in ("watchedNameTitle", "watchedNameHint", "watchedNameInput", "watchedNameError", "watchedNameSave"):
        assert f'id="{element}"' in html, element
    assert html.count("data-name-cancel") == 2
    functions = "\n".join(_function(source, name) for name in
                          ("openWatchedNameDialog", "renameWatchedPlaylist", "saveM3uAsCopy"))
    functions += "\n" + "\n".join(_function(core, name) for name in ("apiFetch", "showLoginScreen"))
    script = r"""
import assert from 'node:assert/strict';
const elements = {};
const element = id => elements[id] ||= {
    id, hidden: false, open: false, disabled: false, readOnly: false, value: '', textContent: '',
    style: {},
    focus() { focused = id; }, select() { selected = id; },
    closest(selector) { return selector === '[data-name-cancel]' && id.startsWith('cancel') ? this : null; },
};
const document = { getElementById: element };
const dialog = element('watchedNameDialog');
const form = element('form');
const cancelButtons = [element('cancelX'), element('cancelButton')];
Object.assign(dialog, {
    querySelector: selector => { assert.equal(selector, 'form'); return form; },
    querySelectorAll: selector => { assert.equal(selector, '[data-name-cancel]'); return cancelButtons; },
    showModal() { this.open = true; },
    close() { this.open = false; },
});
const input = element('watchedNameInput');
const save = element('watchedNameSave');
const error = element('watchedNameError');
const type = value => { input.value = value; input.oninput(); };
const submit = async () => {
    const event = { preventDefault() { this.defaultPrevented = true; } };
    await form.onsubmit(event);
    assert.equal(event.defaultPrevented, true);
};
const click = target => dialog.onclick({ target });
const cancel = () => { const event = { preventDefault() { this.defaultPrevented = true; } }; dialog.oncancel(event); return event; };

let focused = null, selected = null, toasts = [], calls = [], reply = null, reloads = [], m3uErrors = [];
let token = 'session';
const serverConfig = { users_exist: true };
const getSessionToken = () => token;
const setSessionToken = value => { token = value; };
const setCurrentUser = () => {};
const withRootPath = url => url;
const fetch = async (url, options) => {
    calls.push({ url, method: options.method, body: JSON.parse(options.body) });
    return reply();
};
const ok = data => ({ ok: true, status: 200, json: async () => data });
const showToast = (message, isError) => toasts.push(isError ? `error: ${message}` : message);
const loadWatchedPlaylists = () => reloads.push('watched');
const loadPlaylists = () => reloads.push('playlists');
const loadM3uFiles = () => reloads.push('m3u');
const openM3uEditor = path => reloads.push(`open ${path}`);
const _setM3uError = message => m3uErrors.push(message);
const _m3uEntryPicks = () => m3uEditor.rows.map(row => ({ file: row }));
const _responseDetail = async resp => resp.detail;
const m3uEditor = { name: 'Friday', path: '/music/Playlists/Friday.m3u', mtime: 42, dirty: true, rows: ['a.flac'] };
""" + functions + r"""

// Rename: opens on the current name, everything selected, ready to type over.
renameWatchedPlaylist('pl1', 'Weekly Mix', 'Old label');
assert.equal(dialog.open, true);
assert.equal(element('watchedNameTitle').textContent, 'Rename watched playlist');
assert.match(element('watchedNameHint').textContent, /blank to restore "Weekly Mix"/);
assert.equal(input.value, 'Old label');
assert.equal(selected, 'watchedNameInput');
assert.equal(save.disabled, false);
assert.equal(error.hidden, true);

// A second open whilst one is showing changes nothing.
renameWatchedPlaylist('pl2', 'Other', null);
assert.equal(input.value, 'Old label');

// Saving the name it already has is no request at all.
type('  Old label  ');
await submit();
assert.equal(calls.length, 0);
assert.equal(dialog.open, false);

// The server objects: the dialog stays, with the typed name and the reason.
renameWatchedPlaylist('pl1', 'Weekly Mix', 'Old label');
type('  DJ Shadow picks ');
reply = () => ({ ok: false, status: 409, json: async () => ({ detail: 'Somebody else made that M3U by hand' }) });
await submit();
assert.deepEqual(calls[0], { url: '/api/watched-playlists/pl1', method: 'PUT', body: { custom_name: 'DJ Shadow picks' } });
assert.equal(dialog.open, true);
assert.equal(input.value, '  DJ Shadow picks ');
assert.equal(error.hidden, false);
assert.match(error.textContent, /made that M3U by hand/);
assert.equal(input.readOnly, false);
assert.equal(save.disabled, false);
assert.equal(focused, 'watchedNameInput');
assert.deepEqual(toasts, []);

// Whilst a save is in flight, nothing closes it and nothing submits twice.
let finish;
reply = () => new Promise(resolve => { finish = resolve; });
const saving = submit();
assert.equal(input.readOnly, true);
assert.equal(save.disabled, true);
assert.ok(cancelButtons.every(button => button.disabled));
assert.equal(error.hidden, true); // The old complaint goes once you try again.
assert.equal(cancel().defaultPrevented, true);
click(dialog);
click(cancelButtons[1]);
assert.equal(dialog.open, true);
await form.onsubmit({ preventDefault() {} });
assert.equal(calls.length, 2);
finish(ok({ playlist: { custom_name: 'DJ Shadow picks', name: 'Weekly Mix' } }));
await saving;
assert.equal(dialog.open, false);
assert.equal(input.readOnly, false);
assert.ok(cancelButtons.every(button => !button.disabled));
assert.deepEqual(toasts, ['Renamed to "DJ Shadow picks"']);
assert.deepEqual(reloads, ['watched', 'playlists']);

// A too-long name gets a sentence, not a status code. Blank restores the source name.
renameWatchedPlaylist('pl1', 'Weekly Mix', 'DJ Shadow picks');
type('a'.repeat(201));
reply = () => ({ ok: false, status: 422, json: async () => ({ detail: [{ msg: 'too long' }] }) });
await submit();
assert.equal(calls[2].body.custom_name.length, 201);
assert.match(error.textContent, /200 characters at most/);
type('   ');
assert.equal(save.disabled, false);
reply = () => ok({ playlist: { custom_name: null, name: 'Weekly Mix' } });
await submit();
assert.deepEqual(calls[3].body, { custom_name: '' });
assert.equal(dialog.open, false);
assert.equal(toasts.at(-1), 'Back to "Weekly Mix"');

// Escape, the backdrop, and both cancel buttons close it when idle; clicks inside do not.
for (const close of [() => assert.equal(cancel().defaultPrevented, undefined), () => click(dialog),
                     () => click(cancelButtons[0]), () => click(cancelButtons[1])]) {
    renameWatchedPlaylist('pl1', 'Weekly Mix', null);
    click(input);
    assert.equal(dialog.open, true);
    close();
    if (dialog.open) dialog.close(); // The browser closes on Escape when cancel is not prevented.
    assert.equal(dialog.open, false);
}
assert.equal(calls.length, 4);

// Save as Copy: suggests a name, refuses a blank one, and keeps it through a conflict.
saveM3uAsCopy();
assert.equal(element('watchedNameTitle').textContent, 'Save playlist as copy');
assert.equal(input.value, 'Friday (copy)');
assert.equal(error.hidden, true); // The rename's old complaint does not follow it here.
type('  ');
assert.equal(save.disabled, true);
await submit();
assert.equal(calls.length, 4);
type(' Friday ');
// A playlist load that started before the dialog opened can finish behind it.
Object.assign(m3uEditor, { name: 'Saturday', path: '/music/Playlists/Saturday.m3u', mtime: 43, rows: ['b.flac'] });
reply = () => ({ ok: false, status: 409, detail: 'A playlist called Friday already exists' });
await submit();
assert.deepEqual(calls[4], { url: '/api/m3u', method: 'POST',
    body: { name: 'Friday', copy_from: '/music/Playlists/Friday.m3u', mtime_ns: 42, entries: [{ file: 'a.flac' }] } });
assert.equal(dialog.open, true);
assert.equal(input.value, ' Friday ');
assert.match(error.textContent, /already exists/);
assert.equal(m3uEditor.dirty, true);
type('Friday again');
reply = () => ok({ name: 'Friday again', path: '/music/Playlists/Friday again.m3u' });
await submit();
assert.deepEqual(calls[5].body, { ...calls[4].body, name: 'Friday again' });
assert.equal(dialog.open, false);
assert.equal(m3uEditor.dirty, false);
assert.equal(toasts.at(-1), 'Saved a copy as Friday again');
assert.deepEqual(reloads.slice(-2), ['m3u', 'open /music/Playlists/Friday again.m3u']);

// An expired session takes the user to sign-in, even during a save.
renameWatchedPlaylist('pl1', 'Weekly Mix', null);
type('New name');
reply = () => ({ ok: false, status: 401 });
await submit();
assert.equal(token, null);
assert.equal(element('loginScreen').style.display, 'flex');
assert.equal(dialog.open, false);
assert.equal(input.readOnly, false);
"""
    result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
