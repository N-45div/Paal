#!/usr/bin/env python3
"""Claude Code hooks that make a seat's checkpoints in Cognee session memory mechanical.

    durable-hook.py start --dataset <name>   (SessionStart) put the seat's newest checkpoint in context
    durable-hook.py stop  --dataset <name>   (Stop) a turn that sent a room message must store one

The mandates' "Durable state" section asks each seat to store a CHECKPOINT line in Cognee
session memory (session_id <dataset>-<handle>-stage-<N>) and to recall it first in a new
session. Seats under load skip both, so these hooks do the parts a seat forgets:

- start: recalls the newest checkpoint (highest stage first) and adds it to the session's
  context, so a fresh session resumes from it without having to look.
- stop: if this turn sent a room message and stored no checkpoint, it blocks the end of the
  turn once and asks for one. A second stop in the same turn is always allowed.

The seat is identified from JAM_SESSION (seat-<handle>-r7 -> <handle>); outside a seat the
hooks do nothing. Content comes only from what the seat itself stored. Any failure exits 0
silently, so a hook can never stop a seat from working.
Install: setup/durable-hooks.sh writes them into the project's .claude/settings.json.
"""
import json, os, re, sys, urllib.request

MCP = os.environ.get("COGNEE_MCP_URL", "http://localhost:8766/mcp")
H = {"content-type": "application/json", "accept": "application/json, text/event-stream"}


def handle():
    m = re.match(r"seat-(.+?)(?:-r\d+|-v\d+)?$", os.environ.get("JAM_SESSION", ""))
    return m.group(1) if m else None


class Mcp:
    def __init__(self):
        self.sid = None
        self.post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "durable-hook", "version": "1"}}})
        self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def post(self, msg):
        h = dict(H)
        if self.sid:
            h["mcp-session-id"] = self.sid
        r = urllib.request.urlopen(urllib.request.Request(MCP, data=json.dumps(msg).encode(), headers=h),
                                   timeout=15)
        body = r.read().decode()
        self.sid = r.headers.get("mcp-session-id") or self.sid
        out = None
        for line in body.splitlines():
            if line.startswith("data:"):
                out = json.loads(line[5:])
        if out is None and body.strip().startswith("{"):
            out = json.loads(body)
        return out

    def recall(self, session_id, query):
        r = self.post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "recall", "arguments": {"query": query, "session_id": session_id,
                                            "scope": "session", "top_k": 100}}})
        text = r["result"]["content"][0]["text"]
        return [e.strip() for e in re.findall(r"\[session\]\s*(.+?)(?=\n\s*\n\[session\]|\Z)", text, re.S)]


def newest_checkpoint(dataset, h, stages=6):
    m = Mcp()
    q = f"CHECKPOINT {h}"
    for n in range(stages, 0, -1):
        base = f"{dataset}-{h}-stage-{n}"
        found = [e for e in m.recall(base, q) if e.startswith("CHECKPOINT")]
        if not found:
            continue
        best = (base, found)
        if len(found) >= 90:
            for p in range(2, 6):
                more = [e for e in m.recall(f"{base}-part-{p}", q) if e.startswith("CHECKPOINT")]
                if not more:
                    break
                best = (f"{base}-part-{p}", more)
        return best[0], best[1][-1], n
    return None, None, None


def start(dataset):
    h = handle()
    if not h:
        return
    try:
        sid, line, n = newest_checkpoint(dataset, h)
    except Exception:
        return
    if line:
        ctx = (f"Durable state: your newest checkpoint, from Cognee session memory `{sid}`:\n\n{line}\n\n"
               "Resume from it: check its commit in git and read the room only after the message it "
               "names; the room and the repository win if they disagree. Keep checkpointing to "
               f"`{dataset}-{h}-stage-<N>` (see Durable state in your instructions).")
    else:
        ctx = (f"Durable state: no checkpoint is stored for {h} yet. Rebuild your state from the room, and "
               f"store a CHECKPOINT to `{dataset}-{h}-stage-<N>` at the end of each turn that changes it "
               "(see Durable state in your instructions).")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}}))


def stop(dataset, data):
    h = handle()
    if not h or data.get("stop_hook_active"):
        return
    path = data.get("transcript_path")
    if not path or not os.path.exists(path):
        return
    turn = []
    with open(path) as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                continue
            content = (r.get("message") or {}).get("content")
            if r.get("type") == "user" and (isinstance(content, str) or (
                    isinstance(content, list) and any(c.get("type") == "text" for c in content)
                    and not any(c.get("type") == "tool_result" for c in content))):
                turn = []  # an incoming message (a Band message arrives as text blocks) starts a new turn
            elif r.get("type") == "assistant":
                for c in (r.get("message") or {}).get("content") or []:
                    if c.get("type") == "tool_use":
                        turn.append((c.get("name", ""), json.dumps(c.get("input", {}))))
    sent = any(("jam_reply_to_message" in n or "jam_send" in n)
               or (n == "Bash" and re.search(r"\bjam\b.*\bsend\b", i)) for n, i in turn)
    stored = any(n.endswith("remember") and "session_id" in i and "CHECKPOINT" in i for n, i in turn)
    if sent and not stored:
        print(json.dumps({"decision": "block", "reason": (
            "Durable state: this turn sent a room message but stored no checkpoint. Before ending the "
            f"turn, call remember with session_id `{dataset}-{h}-stage-<N>` (N = the stage you are on) and "
            f"one line: `CHECKPOINT {h} <UTC time> stage <N> | doing: ... | commit: ... | waiting on: ... "
            "| next: ... | last message handled: <room message id>`. Then end the turn.")}))


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    dataset = sys.argv[sys.argv.index("--dataset") + 1] if "--dataset" in sys.argv else None
    if not dataset:
        return
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}
    try:
        if mode == "start":
            start(dataset)
        elif mode == "stop":
            stop(dataset, data)
    except Exception:
        pass


if __name__ == "__main__":
    main()
