#!/usr/bin/env bash
# Install the durable-state hooks (setup/durable-hook.py) into a project's .claude/settings.json.
#
#   bash durable-hooks.sh <project-dir> <dataset>      e.g. bash durable-hooks.sh ~/factory7 paal-run7
#
# Seats whose session starts in <project-dir> get them from their next start: SessionStart puts
# the seat's newest Cognee checkpoint in its context, and Stop asks for a checkpoint when a turn
# sent a room message without one. Existing settings in the file are kept.
set -euo pipefail
PROJ="$1"; DATASET="$2"
HOOK="$(cd "$(dirname "$0")" && pwd)/durable-hook.py"
mkdir -p "$PROJ/.claude"
python3 - "$PROJ/.claude/settings.json" "$HOOK" "$DATASET" <<'PY'
import json, os, sys
path, hook, dataset = sys.argv[1:4]
s = json.load(open(path)) if os.path.exists(path) else {}
cmd = lambda mode: {"type": "command", "command": f"python3 {hook} {mode} --dataset {dataset}", "timeout": 60}
s.setdefault("hooks", {})
s["hooks"]["SessionStart"] = [{"hooks": [cmd("start")]}]
s["hooks"]["Stop"] = [{"hooks": [cmd("stop")]}]
json.dump(s, open(path, "w"), indent=2)
print(f"hooks installed in {path} (dataset {dataset})")
PY
