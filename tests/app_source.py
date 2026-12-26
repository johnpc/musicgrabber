"""The web UI's JavaScript, as the page loads it.

static/js/ holds one file per tab, and index.html lists them in load order.
Tests read the lot through here rather than naming a file, so a function
moving between files does not break a test that only cares what it does.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def app_js_files() -> list[Path]:
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    names = re.findall(r'src="__ROOT_PATH__/static/js/([a-z-]+\.js)', html)
    return [ROOT / "static" / "js" / name for name in names]


def app_js() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in app_js_files())
