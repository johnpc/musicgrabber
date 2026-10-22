// Loads the web UI's scripts, in order, into Node against a do-anything stub
// DOM, and prints every error as JSON: at load, and in the async start-up
// that load kicks off. Run by test_ui_load_order.py.
//
// Why: the UI is one file per tab, and code that runs while a file loads can
// only use what earlier files declared. Function hoisting hid that while it
// was all one file; this finds it before a browser does.
//
// Usage (from the repo root): node tests/ui_load_harness.js a.js b.js ...
const fs = require('node:fs');
const vm = require('node:vm');

const errors = [];
const listeners = [];

function stub(path) {
    const fn = function () {};
    return new Proxy(fn, {
        get(_t, prop) {
            if (prop === Symbol.toPrimitive) return () => '';
            if (prop === Symbol.iterator) return function* () { yield stub(path + '[0]'); };
            if (prop === 'then') return undefined;           // awaiting a stub resolves to it
            if (prop === 'forEach') return (cb) => { cb(stub(path + '[0]'), 0); };
            if (prop === 'addEventListener') return (type, handler) => { listeners.push({ path, type, handler }); };
            if (prop === 'length') return 1;
            if (prop === 'toString' || prop === 'valueOf') return () => '';
            if (prop === 'contains') return () => false;
            return stub(`${path}.${String(prop)}`);
        },
        set() { return true; },
        has() { return true; },
        apply() { return stub(`${path}()`); },
        construct() { return stub(`new ${path}`); },
    });
}

const storage = new Map();
const context = {
    console: { log() {}, warn() {}, error() {}, info() {}, debug() {} },
    document: stub('document'),
    navigator: stub('navigator'),
    location: stub('location'),
    history: stub('history'),
    localStorage: {
        getItem: (k) => (storage.has(k) ? storage.get(k) : null),
        setItem: (k, v) => storage.set(k, String(v)),
        removeItem: (k) => storage.delete(k),
    },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    // Single-user config, so initApp takes its full path rather than stopping at
    // the login screen; everything else answers with a do-anything stub.
    fetch: async (url) => ({
        ok: true, status: 200, headers: stub('headers'),
        json: async () => (String(url).includes('/api/config')
            ? { version: '4.4.1', users_exist: false, volume_mounted: true, playlists_subdir: 'Playlists',
                default_convert_audio: false, audio_format: 'flac', listen_addr: '0.0.0.0', listen_port: 8080 }
            : stub('json')),
        text: async () => '',
    }),
    setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
    requestAnimationFrame: () => 1, cancelAnimationFrame() {},
    queueMicrotask,
    Audio: function () { return stub('audio'); },
    Image: function () { return stub('image'); },
    CSS: { escape: (s) => s },
    getComputedStyle: () => stub('computedStyle'),
    matchMedia: () => stub('mediaQuery'),
    alert() {}, confirm: () => false, prompt: () => null,
    AbortController, URL, URLSearchParams, TextEncoder, TextDecoder, structuredClone,
    Blob: function () { return stub('blob'); },
    FormData: function () { return stub('formData'); },
    CustomEvent: function () { return stub('event'); },
    Event: function () { return stub('event'); },
    IntersectionObserver: function () { return stub('observer'); },
    ResizeObserver: function () { return stub('observer'); },
    MutationObserver: function () { return stub('observer'); },
    EventSource: function () { return stub('eventSource'); },
};
context.window = new Proxy(context, {
    get(t, prop) { return prop in t ? t[prop] : stub(`window.${String(prop)}`); },
});
context.self = context.window;
context.globalThis = context.window;
// Browsers expose every element with an id as a global (named access), and the
// app leans on that in places. Give each id in index.html a stub.
for (const [, id] of fs.readFileSync('static/index.html', 'utf8').matchAll(/\sid="([A-Za-z_][A-Za-z0-9_]*)"/g)) {
    if (!(id in context)) context[id] = stub(id);
}
vm.createContext(context);

process.on('unhandledRejection', (reason) => {
    errors.push({ file: '(async)', message: String(reason && reason.stack || reason).split('\n').slice(0, 2).join(' | ') });
});

for (const file of process.argv.slice(2)) {
    try {
        vm.runInContext(fs.readFileSync(file, 'utf8'), context, { filename: file });
    } catch (exc) {
        const where = (String(exc && exc.stack || '').match(/\.js:(\d+)/) || [])[1];
        errors.push({ file: file.split('/').pop(), line: where, message: `${exc && exc.name}: ${exc && exc.message}` });
    }
}

setTimeout(() => {
    console.log(JSON.stringify({ errors, listeners: listeners.length }, null, 1));
}, 200);
