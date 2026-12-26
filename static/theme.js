// Apply the saved theme before first paint, including the boot panel.
// "system" (the default) follows the OS colour scheme; core.js keeps it following.
try {
    const pref = localStorage.getItem('theme') || 'system';
    const theme = pref === 'light' || pref === 'dark' ? pref
        : window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', theme);
} catch (e) {}

// The same for the reading font (Settings, System, Appearance). Anything
// unknown, including nothing at all, leaves Elms Sans. Keep this list in step
// with FONT_CHOICES in core.js and the :root[data-font] rules in style.css.
try {
    const font = localStorage.getItem('font');
    if (['system', 'atkinson', 'dyslexic'].includes(font)) {
        document.documentElement.setAttribute('data-font', font);
    }
} catch (e) {}
