#!/usr/bin/env bash
# Scan a MusicGrabber image with Trivy and fail on any HIGH or CRITICAL finding
# that has a fix. This was GitLab CI's docker-build job until the free compute
# minutes ran out (2026-11-16) and nobody fancied paying for them.
#
#   tests/scan_image.sh --build   build this checkout with --pull --no-cache, check
#                                 it starts, then scan it (the release gate)
#   tests/scan_image.sh IMAGE     pull IMAGE and scan it (the weekly rescan)
#
# Only what has a fix counts: a Debian package Debian has not patched yet is nothing
# we can ship a cure for. Reviewed exceptions go in .trivyignore, reason beside each.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
TRIVY_VERSION="0.77.0"
# Verified against the checksum Aqua publishes for that release.
TRIVY_SHA256="c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6"
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/musicgrabber-trivy"
TRIVY="$CACHE/trivy-$TRIVY_VERSION"

if [[ $# -ne 1 ]]; then
    echo "Usage: $0 --build | IMAGE" >&2
    exit 2
fi

if [[ ! -x "$TRIVY" ]]; then
    echo "==> Fetching Trivy $TRIVY_VERSION (once)"
    mkdir -p "$CACHE"
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    # GitHub has off days (a 504 once failed v4.5.3's build), so try again.
    curl -sSfL --retry 5 --retry-delay 10 -o "$tmp/trivy.tgz" \
        "https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/trivy_${TRIVY_VERSION}_Linux-64bit.tar.gz"
    echo "${TRIVY_SHA256}  $tmp/trivy.tgz" | sha256sum -c --quiet -
    tar -xzf "$tmp/trivy.tgz" -C "$tmp" trivy
    install -m 755 "$tmp/trivy" "$TRIVY"
fi

if [[ "$1" == "--build" ]]; then
    IMAGE="musicgrabber:scan"
    echo "==> Building $REPO as $IMAGE (--pull --no-cache, so today's Debian and pip fixes are in)"
    docker build -q --pull --no-cache -t "$IMAGE" "$REPO"
    # Catches a new package that never got its COPY line.
    docker run --rm --entrypoint python3 "$IMAGE" -c "import app"
else
    IMAGE="$1"
    echo "==> Pulling $IMAGE"
    docker pull -q "$IMAGE"
fi

echo "==> Scanning $IMAGE"
"$TRIVY" image --cache-dir "$CACHE/db" --scanners vuln --severity HIGH,CRITICAL \
    --ignore-unfixed --ignorefile "$REPO/.trivyignore" --exit-code 1 --no-progress "$IMAGE"
echo "==> $IMAGE: no fixable HIGH or CRITICAL findings"
