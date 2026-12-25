#!/bin/sh
# Runs a command at every full interval of the clock, for a host without a scheduler:
#
#   every.sh SECONDS COMMAND [ARGUMENT...]
#
# A failed run is reported and the next one happens as planned. A run that takes longer
# than the interval delays the next and never overlaps it.
set -eu

interval=$1
shift

# The signal of `docker stop` reaches this shell and not the command it waits for, so
# every command runs in the background and the signal is passed on.
child=""

stop() {
    if [ -n "$child" ]; then
        kill -TERM "$child" 2>/dev/null || true
        wait "$child" || true
    fi

    exit 143
}

trap stop TERM INT

attempt() {
    "$@" &
    child=$!
    wait "$child" || echo "$* exited with status $?" >&2
    child=""
}

while true; do
    attempt "$@"
    now=$(date +%s)
    attempt sleep $((interval - now % interval))
done
