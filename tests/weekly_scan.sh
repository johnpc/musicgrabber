#!/usr/bin/env bash
# The weekly rescan of what people actually run. A new CVE needs no commit to
# appear, so cron runs this on Monday mornings (the line is in docs/releasing.md).
# It keeps a log and only pipes up on the desktop when something has a fix waiting.
set -uo pipefail

LOG_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/musicgrabber-trivy"
LOG="$LOG_DIR/weekly-scan.log"
mkdir -p "$LOG_DIR"

{
    echo "===== $(date '+%F %T')"
    "$(dirname "$0")/scan_image.sh" g33kphr33k/musicgrabber:latest
} >> "$LOG" 2>&1
status=$?

if [[ $status -ne 0 ]]; then
    # cron has no session of its own, so borrow the desktop's bus.
    DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=/run/user/$(id -u)/bus}" \
        notify-send -u critical "MusicGrabber image scan failed" \
        "The :latest image has fixable HIGH or CRITICAL findings, or the scan broke. See $LOG" \
        2>/dev/null || true
fi
exit $status
