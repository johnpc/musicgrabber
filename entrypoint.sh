#!/bin/bash

# =============================================================================
# Music Grabber Entrypoint
# =============================================================================
# Supports PUID/PGID environment variables for running as a specific user,
# similar to Linuxserver.io containers and the *arr stack.
# =============================================================================

PUID=${PUID:-1000}
PGID=${PGID:-1000}
LISTEN_ADDR=${LISTEN_ADDR:-0.0.0.0}
LISTEN_PORT=${LISTEN_PORT:-8080}

# Start from where the code is, whatever working directory the container was
# given. Up to v4.3.1 the code lived in /app; since v4.4.0 /app is only the
# runtime user's home. A container recreated from an old one's settings (NAS
# managers and "duplicate" buttons do this) can still say /app, and there is
# no app in /app to import any more (GitLab #102).
cd "$(dirname "$(readlink -f "$0")")" || exit 1

# Port zero asks the server for a random port, which makes published ports and
# the health check useless. Refuse it, and other invalid values, before boot work.
if ! [[ "$LISTEN_PORT" =~ ^[0-9]{1,5}$ ]] || (( 10#$LISTEN_PORT < 1 || 10#$LISTEN_PORT > 65535 )); then
    echo "Error: LISTEN_PORT must be a whole number from 1 to 65535 (got '$LISTEN_PORT')." >&2
    exit 1
fi

echo ""
echo "=========================================="
echo "  Music Grabber is starting..."
echo "  Configured bind: ${LISTEN_ADDR}:${LISTEN_PORT}"
echo "  Docker bridge: publish a host port to container port ${LISTEN_PORT}."
echo "  Shared VPN network: publish port ${LISTEN_PORT} on the VPN container, not MusicGrabber."
echo "  Set LISTEN_PORT in the container environment and recreate the container to change it."

# yt-dlp goes stale a great deal faster than this image does. YouTube swaps a
# player client, and a binary that was perfectly happy last month starts handing
# browsers media URLs they are not allowed to stream. So we bring it up to date
# at boot: bounded, so a sulking network delays the start rather than preventing
# it, and never fatal, because yesterday's yt-dlp still beats no MusicGrabber at
# all. Set YTDLP_AUTO_UPDATE=false if you would rather pin whatever shipped.
if [ "${YTDLP_AUTO_UPDATE:-true}" = "true" ]; then
    echo "  yt-dlp: $(yt-dlp --version 2>/dev/null || echo unknown), checking for a newer one..."
    if timeout 45 yt-dlp -U > /dev/null 2>&1; then
        echo "  yt-dlp: now on $(yt-dlp --version 2>/dev/null || echo unknown)"
    else
        echo "  yt-dlp: staying on the installed version (no network, or GitHub is having a moment)"
    fi
fi

# The entrypoint needs root briefly to repair /data ownership from older images;
# the server itself runs unprivileged by default. Explicit PUID=0 is an opt-out.
if [ "$(id -u)" = "0" ]; then
    for value in "$PUID" "$PGID"; do
        if ! [[ "$value" =~ ^[0-9]{1,10}$ ]] || (( 10#$value > 2147483647 )); then
            echo "Error: PUID and PGID must be whole numbers from 0 to 2147483647." >&2
            exit 1
        fi
    done
    # Strip leading zeroes so account tools and gosu agree about the IDs.
    PUID=$((10#$PUID))
    PGID=$((10#$PGID))
    if [ "$PUID" != "0" ]; then
        if ! getent group "$PGID" > /dev/null 2>&1; then
            groupadd -g "$PGID" musicgrabber || exit 1
        fi
        if ! getent passwd "$PUID" > /dev/null 2>&1; then
            useradd -u "$PUID" -g "$PGID" -d /app -s /bin/bash musicgrabber || exit 1
        fi
        # Only our state and the home directory change ownership. Never recurse
        # through /music or /app: either can contain somebody else's mounted files.
        # Application code stays root-owned and read-only to the runtime user.
        if ! chown -R --no-dereference "$PUID:$PGID" /data || ! chown "$PUID:$PGID" /app; then
            echo "Error: cannot prepare /data or /app for UID $PUID / GID $PGID. Fix mount ownership or run with matching PUID/PGID." >&2
            exit 1
        fi
        echo "  Running as UID: $PUID / GID: $PGID"
        echo "=========================================="
        echo ""
        exec gosu "$PUID:$PGID" env HOME=/app uvicorn app:app --host "$LISTEN_ADDR" --port "$LISTEN_PORT"
    fi
    echo "  Running as root (explicit PUID=0 override)"
else
    # Honour Docker --user without attempting privileged account/ownership work.
    echo "  Running as Docker user UID: $(id -u) / GID: $(id -g)"
    # A user with no account gets a home of / from Docker, or the read-only
    # code directory from rootless Podman. Chrome dies on launch without a
    # writable one, and yt-dlp and deno lose their caches (GitLab #113).
    if [ ! -w "${HOME:-/}" ]; then
        export HOME=/tmp/musicgrabber-home
        mkdir -p -m 700 "$HOME" || exit 1
        echo "  Home: ${HOME} (the one provided is not writable)"
    fi
fi
echo "=========================================="
echo ""
exec uvicorn app:app --host "$LISTEN_ADDR" --port "$LISTEN_PORT"
