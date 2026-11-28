#!/usr/bin/env bash
# Install the durable-state hooks (setup/durable-hook.py) into a project's .claude/settings.json.
#
#   bash durable-hooks.sh <project-dir> <dataset> [stages]   e.g. bash durable-hooks.sh ~/factory7 paal-run7 4
#
# Seats whose session starts in <project-dir> get them from their next start: SessionStart puts
# the seat's newest Cognee checkpoint in its context, and Stop asks for a checkpoint when a turn
# sent a room message without one. [stages] is the challenge's stage count (default 6); the start
# hook looks from that stage down. Existing settings in the file are kept.
set -euo pipefail
PROJ="$1"; DATASET="$2"; STAGES="${3:-6}"
HOOK="$(cd "$(dirname "$0")" && pwd)/durable-hook.py"
mkdir -p "$PROJ/.claude"
python3 - "$PROJ/.claude/settings.json" "$HOOK" "$DATASET" "$STAGES" <<'PY'
import json, os, sys
path, hook, dataset, stages = sys.argv[1:5]
s = json.load(open(path)) if os.path.exists(path) else {}
cmd = lambda mode: {"type": "command", "timeout": 60, "command": f"python3 {hook} {mode} --dataset {dataset}"
                    + (f" --stages {stages}" if mode == "start" else "")}
s.setdefault("hooks", {})
s["hooks"]["SessionStart"] = [{"hooks": [cmd("start")]}]
s["hooks"]["Stop"] = [{"hooks": [cmd("stop")]}]
json.dump(s, open(path, "w"), indent=2)
print(f"hooks installed in {path} (dataset {dataset})")
PY
