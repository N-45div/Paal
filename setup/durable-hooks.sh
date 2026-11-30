#!/usr/bin/env bash
# Install the durable-state hooks (setup/durable-hook.py) into a project's .claude/settings.json.
#
#   bash durable-hooks.sh <project-dir> <dataset> [stages] [compact-window]
#   e.g. bash durable-hooks.sh ~/factory7 paal-run7 4 150000
#
# Seats whose session starts in <project-dir> get them from their next start: SessionStart puts
# the seat's newest Cognee checkpoint in its context, and Stop asks for a checkpoint when a turn
# sent a room message without one. [stages] is the challenge's stage count (default 6); the start
# hook looks from that stage down. A second SessionStart hook (rearm, asyncRewake) starts a turn
# from that checkpoint when a new session has had no message to answer for 45 seconds, so a
# restart of an idle seat (setup/idle-restart.sh) makes it take a turn. It sends nothing to the room.
#
# [compact-window] (tokens, 100000-1000000) sets Claude Code's autoCompactWindow: a seat compacts
# its own session when it reaches about that size, busy or not, instead of re-reading an ever
# longer session on every request until its model's full window. SessionStart also runs after a
# compaction, so the compacted session gets the newest checkpoint back. Without it the model's
# default window applies. Existing settings in the file are kept.
set -euo pipefail
PROJ="$1"; DATASET="$2"; STAGES="${3:-6}"; WINDOW="${4:-}"
HOOK="$(cd "$(dirname "$0")" && pwd)/durable-hook.py"
mkdir -p "$PROJ/.claude"
python3 - "$PROJ/.claude/settings.json" "$HOOK" "$DATASET" "$STAGES" "$WINDOW" <<'PY'
import json, os, sys
path, hook, dataset, stages, window = sys.argv[1:6]
s = json.load(open(path)) if os.path.exists(path) else {}
cmd = lambda mode: {"type": "command", "timeout": 60, "command": f"python3 {hook} {mode} --dataset {dataset}"
                    + (f" --stages {stages}" if mode != "stop" else "")}
s.setdefault("hooks", {})
s["hooks"]["SessionStart"] = [{"hooks": [cmd("start"), dict(cmd("rearm"), timeout=120, asyncRewake=True)]}]
s["hooks"]["Stop"] = [{"hooks": [cmd("stop")]}]
if window:
    s["autoCompactWindow"] = int(window)
json.dump(s, open(path, "w"), indent=2)
print(f"hooks installed in {path} (dataset {dataset}, stages {stages}"
      + (f", autoCompactWindow {window})" if window else ")"))
PY
