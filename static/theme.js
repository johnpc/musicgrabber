// Apply the saved theme before first paint, including the boot panel.
try {
    document.documentElement.setAttribute('data-theme', localStorage.getItem('theme') || 'dark');
} catch (e) {}
