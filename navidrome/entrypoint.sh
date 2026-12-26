#!/bin/sh
# entrypoint.sh — navidrome
# Logs to /logs/debug_YYYY-MM-DD.log (one file per calendar day, like every other service);
# cleanup_logs.sh deletes old files by the date in their name.
#
# Same pattern as mosquitto/entrypoint.sh: navidrome runs in the background and the shell forwards
# SIGTERM to it, so `docker stop` lets it close its SQLite database cleanly before it exits.

LOG_DIR=/logs
mkdir -p "${LOG_DIR}"
FIFO=/tmp/navidrome.log.fifo
rm -f "${FIFO}" && mkfifo "${FIFO}"

while IFS= read -r line; do
    printf '%s\n' "$line"                                          # keep stdout (docker logs)
    printf '%s\n' "$line" >> "${LOG_DIR}/debug_$(date +%Y-%m-%d).log"
done < "${FIFO}" &

/app/navidrome > "${FIFO}" 2>&1 &
PID=$!
trap 'kill -TERM "$PID" 2>/dev/null' TERM INT
wait "$PID"          # returns early when the trap fires ...
wait "$PID"          # ... so wait again for navidrome to finish
STATUS=$?
sleep 1              # let the reader flush the last lines
exit "$STATUS"
