"""Every project import points at something that exists, including the ones inside functions.

Plenty of imports here happen inside a function, to dodge a cycle or a slow
start-up, and pyflakes cannot tell whether `from downloads.worker_slskd import
process_slskd_download` names a real module and a real function. A typo there
stays hidden until the one code path that runs it, which for a Soulseek fallback
might be weeks. This walks every Python file git knows about (tracked, or new and
not ignored), imports every project module named, and checks each imported name
is really there. Gitignored folders are skipped, so other Kangentic worktrees
under `.kangentic/` cannot fail this one with their half-built code.
"""

import ast
import importlib
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = Path(__file__).resolve().parent.parent
PROJECT_TOPS = {p.stem for p in ROOT.glob("*.py")} | {p.parent.name for p in ROOT.glob("*/__init__.py")}


def _project_files():
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "*.py"],
        cwd=ROOT, capture_output=True, check=True, text=True,
    ).stdout
    # --cached still lists a file removed (or renamed with a plain mv) but not yet staged.
    return sorted(path for path in (ROOT / p for p in out.split("\0") if p) if path.exists())


def _project_imports():
    for path in _project_files():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                if node.module.split(".")[0] in PROJECT_TOPS:
                    yield path, node.lineno, node.module, [a.name for a in node.names]
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in PROJECT_TOPS:
                        yield path, node.lineno, alias.name, []


def test_every_project_import_resolves():
    broken, checked = [], 0
    for path, line, module_name, names in _project_imports():
        where = f"{path.relative_to(ROOT)}:{line}"
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name and exc.name.split(".")[0] in PROJECT_TOPS:
                broken.append(f"{where}: no module {module_name}")
            continue  # a third-party dependency this venv lacks (Playwright, say)
        except Exception:
            continue
        checked += 1
        for name in names:
            if hasattr(module, name):
                continue
            try:
                importlib.import_module(f"{module_name}.{name}")
            except ModuleNotFoundError:
                broken.append(f"{where}: {module_name} has no {name}")
    assert not broken, "\n".join(broken)
    # If imports stop resolving wholesale (a sys.path change, say), this would
    # pass by checking nothing; there are several hundred.
    assert checked > 500, f"only {checked} imports checked"
