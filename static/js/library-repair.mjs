// Manage, Library's "Wrong version?": Native's Fix this track dialog, driven by
// the very same module (player-repair.js), with this page's helpers handed in.
// A module because player-repair.js is one; imported with this file's own ?v=
// so a new build is never served last release's copy (and Native, loading it at
// the same address, shares the cached one).
const build = new URL(import.meta.url).search;
const { initTrackRepair } = await import(`./player-repair.js${build}`);

const helpers = {
    $: id => document.getElementById(id),
    api: async (path, options = {}) => {
        const response = await apiFetch(path, options);
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw Object.assign(new Error(data.detail || `Request failed (${response.status})`), { status: response.status });
        }
        return response.json();
    },
    el: (tag, props = {}) => {
        const node = document.createElement(tag);
        for (const [key, value] of Object.entries(props)) {
            if (value === undefined || value === null || value === false) continue;
            if (key === 'text') node.textContent = value;
            else if (key === 'class') node.className = value;
            else node.setAttribute(key, value === true ? '' : value);
        }
        return node;
    },
    storageGet: key => { try { return localStorage.getItem(key); } catch { return null; } },
    withRoot: path => withRootPath(path),
};

const open = initTrackRepair({
    helpers,
    pauseOriginal: () => { stopLibraryPlayback(); return null; },
    applyReplacement: async (_original, result) => {
        showToast(result.warning || 'Replaced. The old copy is in Watched, Upgrades, Quarantine if you want it back.', !!result.warning);
        await refreshLibraryAfterRepair();
    },
});

// library-manager.js is a classic script; this is its way in.
window.openLibraryRepair = (track, trigger) => open(track, trigger, 0);
