#!/bin/bash
# Run the MusicGrabber integration test suite.
# Usage:
#   ./run_tests.sh           - fast tests only (no external network calls)
#   ./run_tests.sh --slow    - all tests including slow external-service tests
#   ./run_tests.sh --all     - alias for --slow
#   ./run_tests.sh --ui      - web UI tests only, if the change touches nothing else
#   ./run_tests.sh --ui BASE - the same, judging only the commits since BASE (e.g. origin/dev)
#   ./run_tests.sh --app     - fast suite minus unreachable download tests, if no download code changed
#   ./run_tests.sh --app BASE
#   ./run_tests.sh --release - the release gate: version agreement, a fresh image build
#                              scanned with Trivy, then everything --slow runs

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$SCRIPT_DIR/.venv"
CREDS="$SCRIPT_DIR/.test-credentials"

# A Kangentic worktree has neither file, both being gitignored, and a review once
# ran the whole suite into 65 failed logins before working that out. Borrow the
# main checkout's: the credentials, and the venv rather than building another.
MAIN_TESTS="$(dirname "$(git -C "$SCRIPT_DIR" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || echo /nonexistent/.git)")/tests"
if [ ! -f "$CREDS" ] && [ -f "$MAIN_TESTS/.test-credentials" ]; then
    CREDS="$MAIN_TESTS/.test-credentials"
fi
if [ ! -d "$VENV" ] && [ -d "$MAIN_TESTS/.venv" ]; then
    VENV="$MAIN_TESTS/.venv"
fi

# Load local credentials (MG_BASE_URL / MG_USERNAME / MG_PASSWORD) if present.
# This file is gitignored; the suite authenticates with it when the target
# instance is in multi-user mode. Without it, tests assume single-user mode.
if [ -f "$CREDS" ]; then
    # shellcheck disable=SC1090
    source "$CREDS"
fi

# NOTE: always restart the local docker container before running the suite, so
# it's serving the current code rather than a stale image. e.g.
#   docker compose up -d --build music-grabber
# A plain `docker restart` is not enough: application files are copied into the
# image, so it would cheerfully serve yesterday's code.
echo "Reminder: rebuild the local container first so tests run against current code (docker compose up -d --build music-grabber)."
if [ "${MG_ALLOW_HISTORY_DELETION:-}" = "1" ]; then
    echo "WARNING: Queue-history deletion is enabled. Use this only against a disposable test instance."
else
    echo "Safety: Queue-history deletion is blocked; test-created Queue rows will be retained."
fi

if [ ! -d "$VENV" ]; then
    echo "Creating venv..."
    python3 -m venv "$VENV"
    "$VENV/bin/pip" install -q pytest requests
    # Project deps needed for unit tests that import the downloads / db / settings
    # modules directly (otherwise those tests silently skip).
    # Pinned to the Dockerfile's versions so the tests see what ships.
    "$VENV/bin/pip" install -q 'httpx~=0.29.0' 'mutagen~=1.48.1' 'bcrypt~=4.3.0' 'fastapi~=0.165.0' 'pydantic~=2.14.4' 'apprise>=2.3,<3' pyflakes
fi

if [ ! -x "$VENV/bin/pyflakes" ]; then
    "$VENV/bin/pip" install -q pyflakes
fi

if [ ! -x "$VENV/bin/bandit" ]; then
    "$VENV/bin/pip" install -q 'bandit~=1.9'
fi

if ! "$VENV/bin/python" -c "import Crypto" >/dev/null 2>&1; then
    "$VENV/bin/pip" install -q 'pycryptodome~=4.6.0'
fi
# test_sound_engine.py runs the sound analyser under this venv's Python when the
# image's own is not about. numpy is all it needs; without it those tests skip.
if ! "$VENV/bin/python" -c "import numpy" >/dev/null 2>&1; then
    "$VENV/bin/pip" install -q 'numpy==2.5.5'
fi
# Single sign-on verifies id_tokens with PyJWT, and its tests sign them with cryptography.
if ! "$VENV/bin/python" -c "import jwt, cryptography" >/dev/null 2>&1; then
    "$VENV/bin/pip" install -q 'PyJWT[crypto]~=2.15.1'
fi
if ! "$VENV/bin/python" -c "import ytmusicapi" >/dev/null 2>&1; then
    "$VENV/bin/pip" install -q 'ytmusicapi==1.12.4'
fi

# test_album_browser.py uses Playwright's bundled Chromium in headless mode. A cached
# copy is enough, and the browser tests skip themselves when Playwright is absent.
if ! "$VENV/bin/python" -c "import playwright" >/dev/null 2>&1; then
    "$VENV/bin/pip" install -q 'playwright~=1.65.2' || echo "Could not install Playwright; the album browser test will skip."
fi
if "$VENV/bin/python" -c "import playwright" >/dev/null 2>&1 \
   && ! "$VENV/bin/python" -c "
import os, sys
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    sys.exit(0 if os.path.exists(p.chromium.executable_path) else 1)" >/dev/null 2>&1; then
    echo "Fetching Chromium for the album browser test (once)..."
    "$VENV/bin/playwright" install chromium --no-shell || echo "Could not fetch Chromium; the album browser test will skip."
fi

PYTEST="$VENV/bin/pytest"
PYFLAKES="$VENV/bin/pyflakes"

# --ui and --app: tests in proportion to what changed. A CSS tweak or a new button
# cannot break a download, and neither can a route nobody downloads through, so
# neither needs the whole suite, --slow, or the canary.
#
#   --ui   web UI and docs only (static/, guide/, docs/, assets/, top-level .md
#          files, and test files marked ui). Runs just the UI tests: no rebuild,
#          no static analysis, no live tests.
#   --app  nothing outside that, routes/ and tests/. Runs the static analysis and
#          the fast suite, minus the tests of download code (sources, downloads,
#          metadata, search, ingest, toolkit, platforms, library) that import none
#          of the changed modules. The live tests are included, so rebuild first.
#
# Either refuses with exit code 2 if the change is bigger than that, naming the
# files, so the caller rebuilds and runs the full suite. Neither quietly falls
# back to the full suite itself: --ui because nobody rebuilt the container, and
# both because the caller needs to know whether --slow and the canary are due.
#
# With no BASE they compare the working tree, uncommitted and untracked files
# included, with where this branch left dev: a task worktree before Merge commits
# it. With a BASE they look at committed changes since BASE only, because on dev in
# the main checkout the uncommitted files belong to other sessions and are not
# being shipped.
if [[ "$1" == "--ui" || "$1" == "--app" ]]; then
    MODE="${1#--}"
    shift
    REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
    if [[ -n "$1" && "$1" != -* ]]; then
        BASE_REF="$1"
        shift
        CHANGED=$(git -C "$REPO" diff --name-only "$BASE_REF...HEAD")
    else
        BASE=$(git -C "$REPO" merge-base HEAD dev) || { echo "--$MODE: cannot find where this branch left dev"; exit 2; }
        CHANGED=$( { git -C "$REPO" diff --name-only "$BASE"; git -C "$REPO" ls-files --others --exclude-standard; } | sort -u)
    fi
    OUTSIDE=()
    COUNT=0
    while IFS= read -r f; do
        [[ -z "$f" ]] && continue
        COUNT=$((COUNT + 1))
        case "$f" in
            static/*|guide/*|docs/*|assets/*) continue ;;
            */*) ;;
            *.md) continue ;;
        esac
        if [[ "$f" == tests/test_*.py && -f "$REPO/$f" ]] && grep -q '^pytestmark = pytest.mark.ui$' "$REPO/$f"; then
            continue
        fi
        if [[ "$MODE" == "app" && ( "$f" == routes/* || "$f" == tests/* ) ]]; then
            continue
        fi
        OUTSIDE+=("$f")
    done <<< "$CHANGED"
    if (( ${#OUTSIDE[@]} )); then
        if [[ "$MODE" == "ui" ]]; then
            echo "Not a UI-only change. These files need more than the UI tests:"
        else
            echo "Download code changed, or something it stands on. These files need the full suite:"
        fi
        printf '  %s\n' "${OUTSIDE[@]}"
        echo "Rebuild the container and run the suite as usual (add --slow if downloads, routing, matching, metadata or sources changed)."
        exit 2
    fi
    if [[ "$MODE" == "ui" ]]; then
        echo "UI-only change ($COUNT file(s)): running the web UI tests only. No rebuild, static analysis, live tests, or canary needed."
        "$VENV/bin/pytest" "$SCRIPT_DIR" -m "ui and not slow" "$@"
        exit $?
    fi
    echo "No download code changed ($COUNT file(s)): static analysis, then the fast suite without the download tests these changes cannot reach. No --slow or canary needed."
    "$PYFLAKES" "$REPO"/*.py $(dirname "$REPO"/*/__init__.py)
    (cd "$REPO" && "$VENV/bin/bandit" -q -r *.py $(dirname */__init__.py | grep -v '^tests$') -ll -s B608 2>/dev/null)
    # conftest.py reads these and deselects the unreachable download tests.
    MG_SCOPE_APP=1 MG_CHANGED_FILES="$CHANGED" "$VENV/bin/pytest" "$SCRIPT_DIR" -m "not slow" "$@"
    exit $?
fi

# --release: what GitLab CI used to check, before its free minutes ran out, plus
# the full suite. Version agreement and the image scan first, because a release
# should not wait twenty minutes to learn that the README names the wrong version.
RELEASE=0
if [[ "$1" == "--release" ]]; then
    shift
    RELEASE=1
    REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
    echo "Checking VERSION, the top CHANGELOG entry and the README agree..."
    v=$(sed -n 's/^VERSION *= *"\([^"]*\)".*/\1/p' "$REPO/core/constants.py" | head -1)
    c=$(sed -n 's/^## v\([0-9][0-9.]*\).*/\1/p' "$REPO/CHANGELOG.md" | head -1)
    echo "  constants.py: $v, CHANGELOG: $c"
    if [[ -z "$v" || "$v" != "$c" ]]; then
        echo "VERSION and the top CHANGELOG entry disagree"; exit 1
    fi
    grep -q "v$v" "$REPO/README.md" || { echo "README does not mention v$v"; exit 1; }
    "$REPO/tests/scan_image.sh" --build
fi

echo "Running undefined-name/static analysis..."
# The root modules plus every package (any directory with an __init__.py).
"$PYFLAKES" "$SCRIPT_DIR"/../*.py $(dirname "$SCRIPT_DIR"/../*/__init__.py)

echo "Running security analysis (bandit, medium severity and up)..."
# stderr is bandit grumbling that the words after each "# nosec Bxxx -" are not
# test names; a real failure still stops the run, and running the line by hand
# shows why.
(cd "$SCRIPT_DIR/.." && "$VENV/bin/bandit" -q -r *.py $(dirname */__init__.py | grep -v '^tests$') -ll -s B608 2>/dev/null)

if [[ "$RELEASE" == 1 ]]; then
    echo "Running ALL tests (including slow external-service tests and the source canary)..."
    "$PYTEST" "$SCRIPT_DIR" "$@"
elif [[ "$1" == "--slow" || "$1" == "--all" ]]; then
    shift  # consume our flag so it doesn't reach pytest, which has no idea what --slow means
    echo "Running ALL tests (including slow external-service tests)..."
    "$PYTEST" "$SCRIPT_DIR" "$@"
else
    echo "Running fast tests only. Use --slow to include external-service tests."
    "$PYTEST" "$SCRIPT_DIR" -m "not slow" "$@"
fi
