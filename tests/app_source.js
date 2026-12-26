// The web UI's JavaScript as the page loads it, for the Node-based checks.
// The Node twin of app_source.py: same files, same order.
const fs = require('node:fs');
const path = require('node:path');

module.exports = function appSource() {
    const root = path.resolve(__dirname, '..');
    const html = fs.readFileSync(path.join(root, 'static', 'index.html'), 'utf8');
    return [...html.matchAll(/src="__ROOT_PATH__\/static\/js\/([a-z-]+\.js)/g)]
        .map((m) => fs.readFileSync(path.join(root, 'static', 'js', m[1]), 'utf8'))
        .join('\n');
};
