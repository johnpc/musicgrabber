#!/bin/bash
# Run the MusicGrabber integration test suite.
# Usage:
#   ./run_tests.sh           - fast tests only (no external network calls)
#   ./run_tests.sh --slow    - all tests including slow external-service tests
#   ./run_tests.sh --all     - alias for --slow
#   ./run_tests.sh --ui      - web UI tests only, if the change touches nothing else
#   ./run_tests.sh --ui BASE - the same, judging only the commits since BASE (e.g. origin/dev)

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$SCRIPT_DIR/.venv"

# Load local credentials (MG_BASE_URL / MG_USERNAME / MG_PASSWORD) if present.
# This file is gitignored; the suite authenticates with it when the target
# instance is in multi-user mode. Without it, tests assume single-user mode.
CREDS="$SCRIPT_DIR/.test-credentials"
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
    "$VENV/bin/pip" install -q 'httpx~=0.28.1' 'mutagen~=1.48.1' 'bcrypt~=4.3.0' 'fastapi~=0.162.0' 'pydantic~=2.14.1' 'apprise>=1.13.1,<2' pyflakes
fi

if [ ! -x "$VENV/bin/pyflakes" ]; then
    "$VENV/bin/pip" install -q pyflakes
fi

if [ ! -x "$VENV/bin/bandit" ]; then
    "$VENV/bin/pip" install -q 'bandit~=1.9'
fi

if ! "$VENV/bin/python" -c "import Crypto" >/dev/null 2>&1; then
    "$VENV/bin/pip" install -q 'pycryptodome~=4.2.0'
fi

PYTEST="$VENV/bin/pytest"
PYFLAKES="$VENV/bin/pyflakes"

# --ui: a CSS tweak or a new button cannot break a download, so it does not need
# the rebuild, the static analysis, the live tests, or the canary. This checks
# that the change really is web UI and docs only (static/, guide/, docs/, assets/,
# top-level .md files, and test files marked ui) and runs just the UI tests. Any
# other file and it refuses with exit code 2, naming the culprits, so the caller
# rebuilds and runs the suite properly. It never quietly runs the full suite
# itself, because that would test a container that has not been rebuilt.
#
# With no BASE it compares the working tree, uncommitted and untracked files
# included, with where this branch left dev: a task worktree before Merge commits
# it. With a BASE it looks at committed changes since BASE only, because on dev in
# the main checkout the uncommitted files belong to other sessions and are not
# being shipped.
if [[ "$1" == "--ui" ]]; then
    shift
    REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
    if [[ -n "$1" && "$1" != -* ]]; then
        BASE_REF="$1"
        shift
        CHANGED=$(git -C "$REPO" diff --name-only "$BASE_REF...HEAD")
    else
        BASE=$(git -C "$REPO" merge-base HEAD dev) || { echo "--ui: cannot find where this branch left dev"; exit 2; }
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
        OUTSIDE+=("$f")
    done <<< "$CHANGED"
    if (( ${#OUTSIDE[@]} )); then
        echo "Not a UI-only change. These files need the full treatment:"
        printf '  %s\n' "${OUTSIDE[@]}"
        echo "Rebuild the container and run the suite as usual (add --slow if downloads, routing, matching, metadata or sources changed)."
        exit 2
    fi
    echo "UI-only change ($COUNT file(s)): running the web UI tests only. No rebuild, static analysis, live tests, or canary needed."
    "$VENV/bin/pytest" "$SCRIPT_DIR" -m "ui and not slow" "$@"
    exit $?
fi

echo "Running undefined-name/static analysis..."
# The root modules plus every package (any directory with an __init__.py).
"$PYFLAKES" "$SCRIPT_DIR"/../*.py $(dirname "$SCRIPT_DIR"/../*/__init__.py)

echo "Running security analysis (CI's sast job, same scope and flags)..."
# A finding fails here before it fails the pipeline. stderr is bandit grumbling
# that the words after each "# nosec Bxxx -" are not test names; a real failure
# still stops the run, and running the line by hand shows why.
(cd "$SCRIPT_DIR/.." && "$VENV/bin/bandit" -q -r *.py $(dirname */__init__.py | grep -v '^tests$') -ll -s B608 2>/dev/null)

if [[ "$1" == "--slow" || "$1" == "--all" ]]; then
    shift  # consume our flag so it doesn't reach pytest, which has no idea what --slow means
    echo "Running ALL tests (including slow external-service tests)..."
    "$PYTEST" "$SCRIPT_DIR" "$@"
else
    echo "Running fast tests only. Use --slow to include external-service tests."
    "$PYTEST" "$SCRIPT_DIR" -m "not slow" "$@"
fi
