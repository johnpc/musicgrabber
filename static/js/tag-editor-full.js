// The tag editor's Full view: every tag MusicGrabber writes, each with the value
// in the file, plus whatever else the file carries, read-only. The compact view
// and the dialog itself live in shared.js; this only adds the second mode.
//
// The list of fields comes from the server (GET /api/jobs/{id}/tags?full=1),
// which builds it from the same tables the tag writers use, so there is nothing
// to keep in step here. Only the fields that were changed are sent back.

const tagEditorModePills = document.getElementById('tagEditorModePills');
const tagEditorCompact = document.getElementById('tagEditorCompact');
const tagEditorFull = document.getElementById('tagEditorFull');

// Compact input, the full field it matches, and the key the compact view's saved state uses.
const TAG_EDITOR_SHARED_FIELDS = [
    [tagEditorArtist, 'artist', 'artist'],
    [tagEditorTitle, 'title', 'title'],
    [tagEditorAlbum, 'album', 'album'],
    [tagEditorAlbumArtist, 'albumartist', 'album_artist'],
    [tagEditorYear, 'date', 'year'],
    [tagEditorTrackNumber, 'tracknumber', 'track_number'],
    [tagEditorTrackTotal, 'tracktotal', 'track_total'],
];
const TAG_EDITOR_NUMBER_FIELDS = ['tracknumber', 'tracktotal', 'discnumber', 'disctotal'];
// Long values (a UUID, a quality label) get the whole row, so they are not clipped.
const TAG_EDITOR_WIDE_GROUPS = ['MusicBrainz IDs'];
const TAG_EDITOR_WIDE_KEYS = ['comment', 'source_quality', 'musicgrabber_file_id'];

function tagEditorFullValue(key) {
    const input = activeTagEditor?.full?.inputs[key];
    return input ? input.value.trim() : '';
}

function tagEditorElement(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text != null) el.textContent = text;
    return el;
}

// Called when the dialog opens: the compact view first, with the switch to match.
function prepareTagEditorModes() {
    initPillGroup(tagEditorModePills);
    tagEditorCompact.hidden = false;
    tagEditorFull.hidden = true;
    tagEditorFull.textContent = '';
    tagEditorGuessBtn.style.display = '';
    const simplePill = tagEditorModePills.querySelector('[data-value="simple"]');
    // Clicking the pill also slides its indicator; it does nothing if Simple is already showing.
    if (simplePill && !simplePill.classList.contains('active')) simplePill.click();
}

async function setTagEditorMode(mode) {
    const editor = activeTagEditor;
    if (!editor || editor.mode === mode) return;
    tagEditorError.style.display = 'none';
    tagEditorError.textContent = '';

    if (mode === 'full') {
        editor.mode = 'full';
        tagEditorCompact.hidden = true;
        tagEditorFull.hidden = false;
        tagEditorGuessBtn.style.display = 'none';
        if (!editor.full) {
            tagEditorFull.replaceChildren(tagEditorElement('p', 'tag-editor-note', 'Reading every tag in the file...'));
            try {
                await loadFullTagEditor(editor);
            } catch (e) {
                if (activeTagEditor !== editor) return;
                // Back to the compact view, with the reason where the person can see it.
                tagEditorModePills.querySelector('[data-value="simple"]').click();
                tagEditorError.textContent = e.message || 'Could not read the file\'s tags.';
                tagEditorError.style.display = 'block';
                return;
            }
        }
        if (activeTagEditor !== editor || editor.mode !== 'full') return;
        copyCompactEditsToFull();
    } else {
        if (editor.full) copyFullEditsToCompact();
        editor.mode = 'simple';
        tagEditorCompact.hidden = false;
        tagEditorFull.hidden = true;
        tagEditorGuessBtn.style.display = '';
    }
    renderTagEditorPreview();
}

async function loadFullTagEditor(editor) {
    const res = await apiFetch(`/api/jobs/${editor.jobId}/tags?full=1`);
    if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || 'Could not read the file\'s tags.');
    }
    const data = await res.json();
    if (activeTagEditor !== editor) return;
    editor.full = { inputs: {}, loaded: {}, fields: data.fields || [] };
    renderFullTagEditor(editor, data);
}

function renderFullTagEditor(editor, data) {
    const state = editor.full;
    const onEdit = () => {
        if (tagEditorError.style.display !== 'none') {
            tagEditorError.style.display = 'none';
            tagEditorError.textContent = '';
        }
        renderTagEditorPreview();
    };
    const sections = [];
    const groups = new Map();
    state.fields.forEach((field) => {
        if (!groups.has(field.group)) groups.set(field.group, []);
        groups.get(field.group).push(field);
    });

    groups.forEach((fields, group) => {
        const section = tagEditorElement('section', 'tag-editor-group');
        section.appendChild(tagEditorElement('h4', 'tag-editor-group-title', group));
        const grid = tagEditorElement('div', 'tag-editor-grid');
        fields.forEach((field) => {
            const label = tagEditorElement('label', 'tag-editor-label');
            if (TAG_EDITOR_WIDE_GROUPS.includes(field.group) || TAG_EDITOR_WIDE_KEYS.includes(field.key) || field.multi) {
                label.classList.add('tag-editor-label-full');
            }
            label.appendChild(tagEditorElement('span', '', field.label));
            const input = tagEditorElement('input', 'tag-editor-input');
            input.type = 'text';
            input.autocomplete = 'off';
            input.value = field.value || '';
            input.dataset.key = field.key;
            input.disabled = !field.editable;
            if (field.multi) input.placeholder = 'Separate several with ;';
            if (TAG_EDITOR_NUMBER_FIELDS.includes(field.key)) input.inputMode = 'numeric';
            input.addEventListener('input', onEdit);
            input.addEventListener('keydown', (event) => {
                if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
                    event.preventDefault();
                    saveTagEditor();
                } else if (event.key === 'Escape') {
                    event.preventDefault();
                    closeTagEditor();
                }
            });
            label.appendChild(input);
            grid.appendChild(label);
            state.inputs[field.key] = input;
            state.loaded[field.key] = input.value.trim();
        });
        section.appendChild(grid);
        sections.push(section);
    });

    const cover = tagEditorElement('section', 'tag-editor-group');
    cover.appendChild(tagEditorElement('h4', 'tag-editor-group-title', 'Cover art'));
    cover.appendChild(tagEditorElement('p', 'tag-editor-note',
        `${data.cover ? 'This file has a picture embedded.' : 'This file has no embedded picture.'} Covers are not edited here; Retag handles those.`));
    sections.push(cover);

    const other = tagEditorElement('section', 'tag-editor-group');
    other.appendChild(tagEditorElement('h4', 'tag-editor-group-title', 'Other tags'));
    other.appendChild(tagEditorElement('p', 'tag-editor-note',
        'MusicGrabber does not manage these, so they are shown as they are and left alone when you save.'));
    if ((data.other || []).length) {
        const list = tagEditorElement('dl', 'tag-editor-other');
        data.other.forEach((item) => {
            const row = tagEditorElement('div', 'tag-editor-other-row');
            row.appendChild(tagEditorElement('dt', '', item.key));
            row.appendChild(tagEditorElement('dd', '', item.value));
            list.appendChild(row);
        });
        other.appendChild(list);
    } else {
        other.appendChild(tagEditorElement('p', 'tag-editor-note', 'There are none.'));
    }
    sections.push(other);

    tagEditorFull.replaceChildren(...sections);
}

// What was typed into the compact view comes with you to the full one, and back.
function copyCompactEditsToFull() {
    const editor = activeTagEditor;
    if (!editor?.full) return;
    TAG_EDITOR_SHARED_FIELDS.forEach(([input, key, originalKey]) => {
        const typed = input.value.trim();
        const original = String(editor.original[originalKey] ?? '').trim();
        const target = editor.full.inputs[key];
        if (!target || typed === original) return;
        // The compact year only replaces a date it disagrees with; a full date is not demoted to a year.
        if (key === 'date' && typed && editor.full.loaded.date.startsWith(typed)) return;
        target.value = typed;
    });
}

function copyFullEditsToCompact() {
    const editor = activeTagEditor;
    if (!editor?.full) return;
    TAG_EDITOR_SHARED_FIELDS.forEach(([input, key]) => {
        const value = tagEditorFullValue(key);
        if (!editor.full.inputs[key] || value === editor.full.loaded[key]) return;
        input.value = key === 'date' ? ((value.match(/^\d{4}/) || [''])[0]) : value;
    });
}

function renderFullTagEditorPreview() {
    const filename = [tagEditorFullValue('artist'), tagEditorFullValue('title')].filter(Boolean).join(' - ') || 'Untitled track';
    tagEditorPreview.replaceChildren();
    const line = document.createElement('div');
    const label = document.createElement('strong');
    label.textContent = 'Filename preview:';
    line.append(label, ` ${filename}${activeTagEditor.extension || ''}`);
    tagEditorPreview.appendChild(line);
}

function resetFullTagEditor() {
    const state = activeTagEditor?.full;
    if (!state) return;
    Object.keys(state.inputs).forEach((key) => { state.inputs[key].value = state.loaded[key]; });
    tagEditorError.style.display = 'none';
    tagEditorError.textContent = '';
    renderTagEditorPreview();
}

function showTagEditorError(message) {
    tagEditorError.textContent = message;
    tagEditorError.style.display = 'block';
}

async function saveTagEditorFull() {
    const editor = activeTagEditor;
    const state = editor?.full;
    if (!state) return;

    const artist = tagEditorFullValue('artist');
    const title = tagEditorFullValue('title');
    if (!artist || !title) return showTagEditorError('Artist and title are required.');

    const fields = {};
    Object.keys(state.inputs).forEach((key) => {
        if (key === 'artist' || key === 'title' || state.inputs[key].disabled) return;
        const value = tagEditorFullValue(key);
        if (value !== state.loaded[key]) fields[key] = value;
    });
    for (const key of TAG_EDITOR_NUMBER_FIELDS) {
        if (fields[key] && !/^[1-9]\d{0,3}$/.test(fields[key])) {
            return showTagEditorError(`${state.fields.find((f) => f.key === key).label} must be a whole number above zero.`);
        }
    }
    const number = parseInt(tagEditorFullValue('tracknumber'), 10);
    const total = parseInt(tagEditorFullValue('tracktotal'), 10);
    if (number && total && number > total) return showTagEditorError('Track number cannot be greater than total tracks.');

    const originalText = tagEditorSaveBtn.textContent;
    tagEditorSaveBtn.disabled = true;
    tagEditorSaveBtn.textContent = 'Saving...';
    tagEditorError.style.display = 'none';

    try {
        const res = await apiFetch(`/api/jobs/${editor.jobId}/tags`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ artist, title, fields }),
        });
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            throw new Error(err.detail || 'Failed to save tags');
        }
        const saved = await res.json();
        finishTagEditorSave(artist, title, saved.album ?? '');
    } catch (e) {
        showTagEditorError(e.message || 'Failed to save tags.');
        tagEditorSaveBtn.disabled = false;
        tagEditorSaveBtn.textContent = originalText;
    }
}

tagEditorModePills.addEventListener('pillchange', (event) => setTagEditorMode(event.detail.value));
