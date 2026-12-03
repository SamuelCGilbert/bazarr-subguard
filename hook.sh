#!/bin/sh
# Bazarr post-processing command (Settings > Subtitles > Post-Processing):
#   /config/subguard/hook.sh "{{episode}}" "{{subtitles}}"
# Queues the new subtitle and makes sure the worker runs. Returns at once, so downloads aren't held up.
DIR=$(cd "$(dirname "$0")" && pwd)
PY=${SUBGUARD_PYTHON:-python3}
OUT=${SUBGUARD_HOME:-$DIR}/worker.out
"$PY" "$DIR/subguard.py" enqueue "$1" "$2" >/dev/null 2>&1
if command -v setsid >/dev/null 2>&1; then
  setsid "$PY" "$DIR/subguard.py" work >>"$OUT" 2>&1 </dev/null &
else
  nohup "$PY" "$DIR/subguard.py" work >>"$OUT" 2>&1 </dev/null &
fi
echo "subguard: queued for sync check"
