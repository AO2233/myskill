"""Claude Code's own commands, seen from outside: read-only rows for `job top`.

Claude Code runs every Bash command, foreground or background, with its output redirected to
  $TMPDIR/claude-<uid>/<project>/<session>/tasks/<task>.output
and its shell (a process group leader) runs `… && eval '<command>' && pwd -P …`. So /proc tells, for each command
still running, where its output goes, its command, directory, start and process group. Nothing here writes; the only
actions are signals to the process group (pause, resume, stop). There is no terminal to type into.

Commands the hook turned into jobs are skipped: they are jobs already.
"""
import os
import re
import time

import backend
import jobcore as core
import progress

OUTPUT = r"/claude-\d+/[^/]+/[^/]+/tasks/[^/]+\.output$"
MIN_AGE = 3                    # a command is listed once it has run this long (seconds)
EVAL = re.compile(r"eval '((?:[^']|'\"'\"')*)'")
WRAPPED = re.compile(r"""\s*'?\S*/job'? run\b""")
KEEP = 600                     # an ended command stays listed this long (seconds)


def command_of(argv):
    """The command Claude Code ran, from its shell's argv."""
    text = " ".join(argv[2:] if len(argv) > 2 and argv[1] == "-c" else argv)
    m = EVAL.search(text)
    return m.group(1).replace("'\"'\"'", "'") if m else text


class Tasks:
    """Remembers commands between scans so that one that ended stays listed (exit status unknown: not ours)."""

    def __init__(self):
        self.seen = {}

    def scan(self, now=None):
        now = now or time.time()
        live = set()
        for path, pids in backend.stdout_holders(OUTPUT).items():
            infos = {p: backend.proc_info(p) for p in pids}
            infos = {p: i for p, i in infos.items() if i}
            if not infos:
                continue
            lead = next((p for p, i in infos.items() if i["pgrp"] == p), min(infos))
            info = infos[lead]
            cmd = command_of(info["cmdline"])
            if WRAPPED.match(cmd):
                continue                                   # the hook made it a job: listed as one already
            tid = os.path.basename(path)[:-len(".output")]
            if tid not in self.seen and now - info["started"] < MIN_AGE:
                continue                                   # most commands end at once: not worth a row
            live.add(tid)
            t = self.seen.get(tid) or {}
            t.update(id="cc-" + tid, task=tid, harness=True, out=path, pgid=info["pgrp"], cwd=info["cwd"],
                     cmd=cmd, started=info["started"], created=info["started"],
                     session=os.path.basename(os.path.dirname(os.path.dirname(path))), ended=None,
                     paused=all(i["state"] == "T" for p, i in infos.items() if p != lead) and len(infos) > 1)
            self.seen[tid] = t
        for tid, t in list(self.seen.items()):
            if tid not in live and not t.get("ended"):
                t["ended"] = now
            if t.get("ended") and now - t["ended"] > KEEP:
                del self.seen[tid]
        return [self.row(t, now) for t in self.seen.values()]

    def row(self, t, now):
        lines = tail(t["out"])
        s = progress.parse_heuristic(lines)
        p = None
        if s:
            p = {"frac": min(1.0, s["done"] / s["total"]) if s["total"] else None, "detail": progress.detail(s)}
        state = "ended" if t.get("ended") else "paused" if t.get("paused") else "running"
        name = re.sub(r"\s+", " ", t["cmd"]).strip()
        return dict(t, name=name, state=state, after=[], run=None, exit=None,
                    status={"progress": p, "last": next((l for l in reversed(lines) if l.strip()), "")})


def tail(path, nbytes=32768):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - nbytes))
            raw = f.read()
    except FileNotFoundError:
        return []
    return [core.clean_line(x) for x in raw.split(b"\n")]
