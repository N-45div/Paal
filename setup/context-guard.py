#!/usr/bin/env python3
"""Restart an idle seat whose session has grown large, once its working state is checkpointed.

    python3 context-guard.py <room-id> <owner> <handle>... --dataset <name> [--max-tokens 150000] [--dry-run]

Every turn re-reads a seat's whole session, so a seat that has run for an hour pays for
everything it has seen on every turn after. The mandates have each seat store a checkpoint of
its working state in shared memory (Cognee session memory) whenever its state changes, and
recall it first thing in a fresh session. This guard uses that: when a seat is idle and the
prompt of its latest request is over the limit, it restarts the seat, which comes back as a
fresh session and resumes from its checkpoint.

A seat is restarted only when all of these hold:
  - its latest turn has completed, at least --idle seconds ago;
  - its runtime has no child process other than its own Band tools (no background job running);
  - Cognee confirmed a checkpoint from it (a `remember` to <dataset>-checkpoint-<handle>-stage-<N>
    whose result says it was stored) after the last room message it sent, so the fresh session
    has something current to resume from. Both are read from the seat's own transcript: a
    tool call in the room shows a checkpoint was attempted, not that it was stored;
  - it was not restarted in the last --gap minutes, and no seat has hit a usage limit in the
    last ten minutes.
One seat per pass. It only reads the room and restarts runtimes; it never posts in the room.
Log: --log (default ./context-guard.log).
"""
import argparse, glob, json, os, re, subprocess, sys, time
from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc)


def log(path, msg):
    line = f"{now().strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}"
    print(line, flush=True)
    with open(path, "a") as f:
        f.write(line + "\n")


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def room_messages(room, owner, pages):
    """Newest `pages` pages of the room, oldest first."""
    out, cursor = [], None
    for _ in range(pages):
        cmd = ["band", "room", "messages", room, "--as", f"{owner}/lead", "--json"]
        if cursor:
            cmd += ["--cursor", cursor]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip()[:200])
        d = json.loads(r.stdout)
        msgs = d.get("messages", [])
        out += msgs
        cursor = d.get("next_cursor")
        if not cursor or not msgs:
            break
    return sorted(out, key=lambda m: m.get("inserted_at") or "")


def runtimes(handles):
    """handle -> (claude pid, claude session id), from the process table."""
    ps = subprocess.run(["ps", "-eo", "pid,ppid,args"], capture_output=True, text=True).stdout
    procs = []
    for line in ps.splitlines()[1:]:
        p = line.split(None, 2)
        if len(p) == 3:
            procs.append((int(p[0]), int(p[1]), p[2]))
    out = {}
    for pid, ppid, args in procs:
        m = re.search(r"--session seat-([a-z0-9-]+?)(?:-r\d+|-v\d+)?(?:\s|$)", args)
        if not m or m.group(1) not in handles:
            continue
        parent = next((a for q, _, a in procs if q == ppid), "")
        sid = re.search(r"--session-id ([0-9a-f-]{36})", parent)
        if sid:
            out[m.group(1)] = (ppid, sid.group(1))
    return out, procs


def busy(pid, procs):
    """True if the runtime has a descendant that is not one of its Band (jam) tool processes."""
    kids = {pid}
    changed = True
    while changed:
        changed = False
        for q, pp, a in procs:
            if pp in kids and q not in kids:
                kids.add(q)
                changed = True
    kids.discard(pid)
    return [a[:80] for q, pp, a in procs if q in kids and "/jam" not in a.split()[0]]


def result_text(content):
    if isinstance(content, str):
        return content
    return " ".join(c.get("text", "") for c in content or [] if isinstance(c, dict))


def transcript_state(session_id, ckpt_prefix):
    """(prompt tokens of the latest request, time the session went idle or None if mid-turn,
    time of its last room send, time Cognee last confirmed one of its checkpoints)."""
    files = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{session_id}.jsonl"))
    if not files:
        return None, None, "", ""
    tokens, last, last_send, last_ckpt, pending = None, None, "", "", {}
    with open(files[0]) as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("type") not in ("user", "assistant"):
                continue
            last = r
            content = (r.get("message") or {}).get("content")
            for c in content if isinstance(content, list) else []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_use":
                    name, inp = c.get("name", ""), c.get("input") or {}
                    if ("jam_reply_to_message" in name or "jam_send" in name) or (
                            name == "Bash" and re.search(r"\bjam\b.*\bsend\b", str(inp.get("command", "")))):
                        last_send = r.get("timestamp") or last_send
                    if name.endswith("remember") and str(inp.get("session_id", "")).startswith(ckpt_prefix) \
                            and str(inp.get("data", "")).startswith("CHECKPOINT"):
                        pending[c.get("id")] = True
                elif c.get("type") == "tool_result" and c.get("tool_use_id") in pending:
                    res = result_text(c.get("content"))
                    if "Stored" in res and "Error" not in res:
                        last_ckpt = r.get("timestamp") or last_ckpt
            u = (r.get("message") or {}).get("usage")
            if u:
                t = u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) \
                    + u.get("cache_creation_input_tokens", 0)
                if t:
                    tokens = t
    idle_since = None
    if last and last.get("type") == "assistant" and last["message"].get("stop_reason") == "end_turn":
        idle_since = ts(last["timestamp"])
    return tokens, idle_since, last_send, last_ckpt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("room")
    ap.add_argument("owner")
    ap.add_argument("handles", nargs="+")
    ap.add_argument("--dataset", required=True, help="the dataset the dispatch names (checkpoint session prefix)")
    ap.add_argument("--max-tokens", type=int, default=150000)
    ap.add_argument("--idle", type=int, default=90, help="seconds since the seat's turn ended")
    ap.add_argument("--gap", type=int, default=20, help="minutes between restarts of one seat")
    ap.add_argument("--every", type=int, default=60, help="seconds between passes")
    ap.add_argument("--pages", type=int, default=4)
    ap.add_argument("--log", default="context-guard.log")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    last_restart = {}
    log(a.log, f"start: max {a.max_tokens} tokens, idle {a.idle}s, gap {a.gap}m, seats {' '.join(a.handles)}"
               + (" (dry run)" if a.dry_run else ""))
    while True:
        try:
            msgs = room_messages(a.room, a.owner, a.pages)
            rt, procs = runtimes(set(a.handles))
            t_now = now()
            limited = any(m.get("message_type") in ("task", "error") and "hit your" in str(m.get("content"))
                          and (t_now - ts(m["inserted_at"])).total_seconds() < 600 for m in msgs)
            status = []
            candidate = None
            for h in a.handles:
                if h not in rt:
                    status.append(f"{h}:no-runtime")
                    continue
                pid, sid = rt[h]
                tok, idle_since, last_send, last_ckpt = transcript_state(sid, f"{a.dataset}-checkpoint-{h}-stage-")
                # this seat's messages, by sender name ("Builder A" -> builder-a)
                mine = [m for m in msgs if (m.get("sender_name") or "").lower().replace(" ", "-") == h]
                events = [m for m in mine if m.get("message_type") == "task"
                          and ("turn" in str(m.get("content")) or str(m.get("content")) == "ready")]
                started = bool(events) and "turn_started" in str(events[-1].get("content"))
                idle_s = (t_now - idle_since).total_seconds() if idle_since else 0
                kids = busy(pid, procs)
                ok_idle = idle_since is not None and not started and idle_s >= a.idle
                ok_ckpt = bool(last_ckpt) and last_ckpt >= last_send
                ok_gap = time.time() - last_restart.get(h, 0) >= a.gap * 60
                big = tok is not None and tok > a.max_tokens
                status.append(f"{h}:{(tok or 0)//1000}k{'*' if big else ''}"
                              f"{'' if ok_idle else ' busy-turn'}{' bg-job' if kids else ''}"
                              f"{'' if ok_ckpt else ' no-ckpt'}")
                if big and ok_idle and not kids and ok_ckpt and ok_gap and not limited and candidate is None:
                    candidate = (h, tok, sid)
            log(a.log, "pass: " + ", ".join(status) + (" | limit seen, holding" if limited else ""))
            if candidate:
                h, tok, sid = candidate
                if a.dry_run:
                    log(a.log, f"would restart {a.owner}/{h} (prompt {tok} tokens, session {sid[:8]})")
                else:
                    r = subprocess.run(["band", "restart", "--as", f"{a.owner}/{h}"],
                                       capture_output=True, text=True, timeout=120)
                    last_restart[h] = time.time()
                    log(a.log, f"restarted {a.owner}/{h} (prompt {tok} tokens, session {sid[:8]})"
                               + ("" if r.returncode == 0 else f" FAILED: {r.stderr.strip()[:150]}"))
        except Exception as e:  # keep guarding through transient failures
            log(a.log, f"error: {e}")
        if a.once:
            return
        time.sleep(a.every)


if __name__ == "__main__":
    main()
