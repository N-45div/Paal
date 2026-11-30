#!/usr/bin/env bash
# Restart every seat when the whole room has gone idle, without posting anything in it.
#
#   bash idle-restart.sh <room-id> <seat>...       e.g. ... ndivij2004/lead ndivij2004/builder-a ...
#
# A seat acts only when a message mentions it, so a band can stop with every seat idle and no
# message left to answer: a builder that settled its last message without finishing its
# package, and a coordinator that believes the builder is still working. A restart by itself
# only re-delivers messages a seat has not settled: a seat that settled everything starts a new
# session and stays idle. The rearm hook (setup/durable-hook.py rearm, installed by
# setup/durable-hooks.sh) is what starts its turn, from the seat's own newest checkpoint. A
# restart also ends a seat's own timers and background waits, so IDLE_MIN should be longer than
# the longest wake a seat arms. This sends nothing into the room. When no seat has done anything
# for IDLE_MIN minutes (default 20), the script restarts the seats one by one, at most once every
# GAP_MIN minutes (default 30). It does nothing while the newest thing in the room is a usage-limit
# error (setup/billing-guard.sh restarts the seats after the reset), and nothing in a minute when it
# could not read the room, so a failed read is never taken for "no limit error".
set -uo pipefail
ROOM="$1"; shift; SEATS=("$@")
IDLE=$(( ${IDLE_MIN:-20} * 60 )); GAP=$(( ${GAP_MIN:-30} * 60 )); last_restart=0
log() { echo "$(date -u +%FT%TZ) $*"; }
# Newest inserted_at among messages of type $1 that pass filter $2, or "none". Fails if the room could not be read.
last() { band room messages "$ROOM" --type "$1" --json 2>/dev/null | jq -er "[.messages[] | $2 | .inserted_at] | max // \"none\""; }
LIMIT='select(.content | test("hit your .*limit|usage limit|out of extra usage"; "i"))'
while :; do
  newest=$(band room messages "$ROOM" --json 2>/dev/null | jq -r '[.messages[].inserted_at] | max // empty')
  if [ -n "$newest" ]; then
    idle=$(( $(date +%s) - $(date -d "$newest" +%s) ))
    if ! limit=$(last error "$LIMIT") || ! text=$(last text .); then
      :  # could not read the room; try again next minute
    elif [ "$limit" != none ] && { [ "$text" = none ] || [[ "$limit" > "$text" ]]; }; then
      :  # paused on a usage limit
    elif [ "$idle" -ge "$IDLE" ] && [ $(( $(date +%s) - last_restart )) -ge "$GAP" ]; then
      log "room idle ${idle}s (last activity $newest) -> restarting all seats"
      for s in "${SEATS[@]}"; do band restart --as "$s" >/dev/null 2>&1 && log "restarted $s"; sleep 5; done
      last_restart=$(date +%s)
    fi
  fi
  sleep 60
done
