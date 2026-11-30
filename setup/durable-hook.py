#!/usr/bin/env python3
"""Claude Code hooks that make a seat's checkpoints in Cognee session memory mechanical.

    durable-hook.py start --dataset <name> [--stages 6]   (SessionStart) newest checkpoint into context
    durable-hook.py stop  --dataset <name>                (Stop) a turn that sent a room message must store one
    durable-hook.py rearm --dataset <name> [--stages 6] [--wait 45]   (SessionStart, asyncRewake) wake a
                                                          restarted seat that has no message to answer

The mandates' "Durable state" section asks each seat to store a CHECKPOINT line in Cognee
session memory and to resume from it in a new session. Seats under load skip both, so these
hooks do the parts a seat forgets:

- start: finds the seat's newest checkpoint (highest stage first) and adds it to the session's
  context, with the exact session id to keep writing to.
- stop: if this turn sent a room message and Cognee did not confirm a checkpoint, it blocks the
  end of the turn once and asks for one. When the session written to is nearly full, it asks
  the seat to move to the next part. If the checkpoint says the seat waits on nothing but still has a
  next step, and the turn armed no wake, it blocks once and asks the seat to do the step or arm a wake.
  A second stop in the same turn is always allowed.
- rearm: a seat's runtime starts a turn only for a room message it has not settled, so a seat that
  settled everything and is then restarted stays idle for good. This hook runs in the background of a
  new session. If no turn has started after --wait seconds, it exits 2 with the seat's own newest
  checkpoint, and Claude Code starts a turn from it (asyncRewake). Nothing is sent to the room.

Checkpoint sessions: <dataset>-checkpoint-<handle>-stage-<N>, then -part-2, -part-3 ... once one
holds FULL entries (recall returns at most 100, oldest first). Every write passes dataset_name
<dataset>: Cognee binds a session to the dataset of its first write and rejects (400) a later
write with another one. Sessions of the earlier scheme, <dataset>-<handle>-stage-<N>, are still
read when a stage has nothing in the current scheme.

The seat is identified from JAM_SESSION (seat-<handle>-r7 -> <handle>); outside a seat the
hooks do nothing. Content comes only from what the seat itself stored. Any failure exits 0
silently, so a hook can never stop a seat from working.
Install: setup/durable-hooks.sh writes them into the project's .claude/settings.json.
"""
import json, os, re, sys, time, urllib.request

MCP = os.environ.get("COGNEE_MCP_URL", "http://localhost:8766/mcp")
H = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
FULL = 90
MAXPART = 9
LINE = "CHECKPOINT {h} stage <N> | doing: ... | commit: ... | waiting on: ... | next: ... | last message handled: <room message id>"


def handle():
    m = re.match(r"seat-(.+?)(?:-r\d+|-v\d+)?$", os.environ.get("JAM_SESSION", ""))
    return m.group(1) if m else None


def session(dataset, h, n, part=1, legacy=False):
    base = f"{dataset}-{h}-stage-{n}" if legacy else f"{dataset}-checkpoint-{h}-stage-{n}"
    return base if part == 1 else f"{base}-part-{part}"


class Mcp:
    def __init__(self):
        self.sid = None
        self.post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "durable-hook", "version": "2"}}})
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
        """All entries of a session, oldest first."""
        r = self.post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "recall", "arguments": {"query": query, "session_id": session_id,
                                            "scope": "session", "top_k": 100}}})
        text = r["result"]["content"][0]["text"]
        return [e.strip() for e in re.findall(r"\[session\]\s*(.+?)(?=\n\s*\n\[session\]|\Z)", text, re.S)]


def highest_part(m, dataset, h, n, legacy):
    """(session id, all its entries) of the newest non-empty part at stage n, or (None, [])."""
    best = (None, [])
    for p in range(1, MAXPART + 1):
        s = session(dataset, h, n, p, legacy)
        entries = m.recall(s, f"CHECKPOINT {h}")
        if not entries:
            break
        best = (s, entries)
        if len(entries) < FULL:
            break
    return best


def next_part(s):
    m = re.search(r"-part-(\d+)$", s)
    return f"{s[:m.start()]}-part-{int(m.group(1)) + 1}" if m else f"{s}-part-2"


def newest_checkpoint(m, dataset, h, stages):
    """(session it came from, newest line, session to write to next) or (None, None, None)."""
    for n in range(stages, 0, -1):
        s, entries = highest_part(m, dataset, h, n, legacy=False)
        lines = [e for e in entries if e.startswith("CHECKPOINT")]
        if lines:
            return s, lines[-1], (next_part(s) if len(entries) >= FULL else s)
        s, entries = highest_part(m, dataset, h, n, legacy=True)
        lines = [e for e in entries if e.startswith("CHECKPOINT")]
        if lines:
            return s, lines[-1], session(dataset, h, n)
    return None, None, None


def how(dataset, h, target=None):
    where = f"`session_id` `{target}`" if target else f"`session_id` `{dataset}-checkpoint-{h}-stage-<N>` (N = the stage you are on)"
    return (f"Store each checkpoint with remember, `dataset_name` `{dataset}` and {where}, and one line "
            f"under 400 characters with no times: `{LINE.format(h=h)}`. Always pass both. If the call "
            "fails, never retry it without session_id and never raise it in the room; carry on with the work.")


def start(dataset, stages):
    h = handle()
    if not h:
        return
    try:
        src, line, target = newest_checkpoint(Mcp(), dataset, h, stages)
    except Exception:
        return
    if line:
        ctx = (f"Durable state: your newest checkpoint, from Cognee session memory `{src}`:\n\n{line}\n\n"
               "Resume from it: check its commit in git and read the room only after the message it "
               "names; the room and the repository win if they disagree. " + how(dataset, h, target)
               + f" For a later stage N, use `{dataset}-checkpoint-{h}-stage-<N>`.")
    else:
        ctx = (f"Durable state: no checkpoint is stored for {h} yet. Rebuild your state from the room, and "
               "store a checkpoint at the end of each turn that changes it. " + how(dataset, h))
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}}))


def result_text(content):
    if isinstance(content, str):
        return content
    return " ".join(c.get("text", "") for c in content or [] if isinstance(c, dict))


def turn_calls(path):
    """[(tool name, input dict, result text or None)] of the turn the transcript ends in."""
    turn, by_id = [], {}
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
                turn, by_id = [], {}  # an incoming message (a Band message arrives as text blocks) starts a new turn
            elif r.get("type") == "assistant":
                for c in content or []:
                    if c.get("type") == "tool_use":
                        call = [c.get("name", ""), c.get("input") or {}, None]
                        turn.append(call)
                        by_id[c.get("id")] = call
            elif r.get("type") == "user" and isinstance(content, list):
                for c in content:
                    if c.get("type") == "tool_result" and c.get("tool_use_id") in by_id:
                        by_id[c["tool_use_id"]][2] = result_text(c.get("content"))
    return turn


def is_send(name, inp):
    return ("jam_reply_to_message" in name or "jam_send" in name) or (
        name == "Bash" and re.search(r"\bjam\b.*\bsend\b", str(inp.get("command", ""))))


def stored(dataset, h, name, inp, res):
    """True if this call is a checkpoint that Cognee confirmed, in the current scheme."""
    return (name.endswith("remember") and str(inp.get("session_id", "")).startswith(f"{dataset}-checkpoint-{h}-stage-")
            and str(inp.get("data", "")).startswith("CHECKPOINT")
            and res is not None and "Stored" in res and "Error" not in res)


def held(turn, dataset, h):
    """The next step of this turn's last stored checkpoint, when it waits on nothing; else None."""
    lines = [str(i.get("data", "")) for n, i, r in turn if stored(dataset, h, n, i, r)]
    m = re.search(r"\|\s*waiting on:\s*(.*?)\s*\|\s*next:\s*(.*?)\s*(?:\||$)", lines[-1], re.S) if lines else None
    # First clause, without notes in brackets: "none (r3 ruled, corpus reverted)" waits on nothing.
    clause = lambda t: re.split(r"[;,]|\s[-–—]\s", re.sub(r"\([^)]*\)?", " ", t.lower()))[0].strip().rstrip(".").strip()
    free = lambda t: clause(t) in ("", "none", "nothing", "no one", "nobody", "n/a", "idle", "-")
    idle = lambda t: free(t) or re.match(r"(idle|await|wait|none|nothing)\b", clause(t)) is not None
    return m.group(2) if m and free(m.group(1)) and not idle(m.group(2)) else None


def armed(turn):
    """True if this turn left something that starts a later turn by itself."""
    return any(n in ("ScheduleWakeup", "CronCreate", "Monitor") or (n == "Bash" and i.get("run_in_background"))
               for n, i, _ in turn)


def rearm(dataset, stages, data, wait):
    h = handle()
    if not h or data.get("source", "startup") != "startup":
        return
    time.sleep(wait)
    path = data.get("transcript_path") or ""
    if os.path.exists(path):
        with open(path) as f:
            if any('"type":"user"' in line.replace(" ", "") for line in f):
                return  # a room message already started a turn
    try:
        src, line, _ = newest_checkpoint(Mcp(), dataset, h, stages)
    except Exception:
        return
    if not line:
        return
    sys.stderr.write(
        "Idle re-arm (automatic; no one sent this and it is not a room message). This session started "
        f"with no message to answer. Your newest checkpoint, from `{src}`:\n\n{line}\n\n"
        "Check it against the repository and the room. If you hold unfinished work, do it now and send "
        "the result in the room. If it waits on a job or a time, arm your own wake before the turn ends "
        "(a background command that exits when the job is done, or ScheduleWakeup). If you hold nothing, "
        "end the turn without sending anything.\n")
    sys.exit(2)


def stop(dataset, data):
    h = handle()
    if not h or data.get("stop_hook_active"):
        return
    path = data.get("transcript_path")
    if not path or not os.path.exists(path):
        return
    turn = turn_calls(path)
    sent = any(is_send(n, i) for n, i, _ in turn)
    ok = [i["session_id"] for n, i, r in turn if stored(dataset, h, n, i, r)]
    failed = [r for n, i, r in turn if n.endswith("remember") and "CHECKPOINT" in str(i.get("data", ""))
              and r is not None and ("Error" in r or "Stored" not in r)]
    if sent and not ok:
        why = ("this turn's checkpoint was not stored" if failed
               else "this turn sent a room message but stored no checkpoint")
        print(json.dumps({"decision": "block", "reason": f"Durable state: {why}. Before ending the turn: "
                          + how(dataset, h) + " Then end the turn."}))
        return
    step = held(turn, dataset, h)
    if step and not armed(turn):
        print(json.dumps({"decision": "block", "reason": (
            f"Durable state: your checkpoint says you wait on nothing and your next step is: {step}. "
            "Nothing wakes you after this turn unless a seat mentions you. Do that step now, in this turn. "
            "If it must wait for a job or a time, arm your own wake first (a background command that exits "
            "when the job is done, or ScheduleWakeup), then end the turn.")}))
        return
    if ok:
        s = ok[-1]
        try:
            n = len(Mcp().recall(s, f"CHECKPOINT {h}"))
        except Exception:
            return
        if n >= FULL:
            print(json.dumps({"decision": "block", "reason": (
                f"Durable state: checkpoint session `{s}` is full ({n} entries). Store this turn's checkpoint "
                f"again with session_id `{next_part(s)}` and `dataset_name` `{dataset}`, use that session for "
                "every checkpoint from now on, then end the turn.")}))


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    arg = lambda k, d=None: sys.argv[sys.argv.index(k) + 1] if k in sys.argv else d
    dataset = arg("--dataset")
    if not dataset:
        return
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}
    try:
        if mode == "start":
            start(dataset, int(arg("--stages", 6)))
        elif mode == "stop":
            stop(dataset, data)
        elif mode == "rearm":
            rearm(dataset, int(arg("--stages", 6)), data, int(arg("--wait", 45)))
    except Exception:
        pass


if __name__ == "__main__":
    main()
