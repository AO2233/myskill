"""Shared by every job program: where files are, how they are read and written, the job model, events, exit statuses.

Rule: every file has exactly one writer (see DESIGN.md, Files). Writes are atomic (temp file + rename); `events`
is append-only under a lock. Readers never write job files.
"""
import fcntl
import json
import os
import re
import secrets
import signal
import time

HOME = os.path.abspath(os.path.expanduser(os.environ.get("JOB_HOME") or "~/.job"))
PROJECTS = os.path.join(HOME, "projects")
RUN = os.path.join(HOME, "run")
ERRORS = os.path.join(HOME, "errors.log")
CLOSE_TERMINAL = 86400         # an ended job's tmux window is closed after this; its files stay until `job rm`
CURSOR_KEEP = 7 * 86400        # hook cursors of sessions not seen for this long are dropped
EVENTS_MAX = 4 << 20           # rotate a project's events file past this size
NAME_OK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")

# Exit statuses of `job wait` and `job run -f` other than the command's own, as with timeout(1).
TIMEOUT, GONE, INTERRUPTED = 124, 125, 126
EXIT_TABLE = """\
exit status of `job wait` (and `job run -f`):
  the command ended        the command's own status (128+N when killed by signal N)
  -t / -i passed, the job asks for input, or it stalled     124
  the job is gone (its files or terminal disappeared)        125
  someone else acted on the job (pause, stop, send, edited or removed the watch)   126
the first line of the report says which; --json gives it as "why". After an ask or a stall, wait with --past."""

LIVE = ("queued", "starting", "running", "paused")
ENDED = ("done", "failed", "stopped", "cancelled", "lost")


class JobError(Exception):
    """A failure to report to the user and exit with; never swallowed."""


# ------------------------------------------------------------------ paths
def project_key(path):
    """/home/ao/Project/x.y -> -home-ao-Project-x-y, as Claude Code names its project folders."""
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(path))


def project_dir(cwd):
    return os.path.join(PROJECTS, project_key(cwd))


def job_path(d, name):
    return os.path.join(d, name)


def all_job_dirs():
    """Every job dir of every project."""
    out = []
    try:
        projects = os.listdir(PROJECTS)
    except FileNotFoundError:
        return out
    for p in projects:
        pd = os.path.join(PROJECTS, p)
        try:
            names = os.listdir(pd)
        except (FileNotFoundError, NotADirectoryError):
            continue
        out += [os.path.join(pd, n) for n in names if os.path.isfile(os.path.join(pd, n, "meta.json"))]
    return out


def project_dirs():
    try:
        return [os.path.join(PROJECTS, p) for p in os.listdir(PROJECTS) if os.path.isdir(os.path.join(PROJECTS, p))]
    except FileNotFoundError:
        return []


# ------------------------------------------------------------------ files
class Broken(JobError):
    pass


def read_json(path, default=None):
    """The file's JSON; default when it does not exist; Broken when it exists but cannot be read."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        raise Broken(f"{path}: {e}") from None


def write_json(path, data, mode=0o644):
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(2)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def log_error(where, err):
    """Record an error caught at a boundary (hooks, daemon loops). Never raises."""
    try:
        os.makedirs(HOME, exist_ok=True)
        with open(ERRORS, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {where}: {type(err).__name__}: {err}\n")
    except OSError:
        pass


def recent_errors(since):
    """Lines of errors.log written after `since` (epoch seconds)."""
    try:
        if os.path.getmtime(ERRORS) < since:
            return []
        with open(ERRORS, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-50:]
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            t = time.mktime(time.strptime(line[:19], "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
        if t >= since:
            out.append(line.rstrip("\n"))
    return out


# ------------------------------------------------------------------ who is acting
def actor():
    """'agent' when an agent's tool runs us, else 'user'; JOB_ACTOR overrides."""
    a = os.environ.get("JOB_ACTOR")
    if a in ("user", "agent", "system"):
        return a
    return "agent" if os.environ.get("CLAUDECODE") == "1" or os.environ.get("CODEX_THREAD_ID") else "user"


# ------------------------------------------------------------------ events
def events_path(pd):
    return os.path.join(pd, "events")


def emit(pd, job, action, actor_=None, **detail):
    """Append one event to the project's events file. The lock makes rotation and appends safe across processes."""
    os.makedirs(pd, exist_ok=True)
    ev = {"t": round(time.time(), 3), "job": job.get("id") if isinstance(job, dict) else job,
          "name": job.get("name") if isinstance(job, dict) else None,
          "session": job.get("session") if isinstance(job, dict) else None,
          "actor": actor_ or actor(), "action": action}
    if detail:
        ev["detail"] = detail
    line = json.dumps(ev, ensure_ascii=False)
    if len(line) > 3800:                       # one write() each, and short enough to stay a single line
        ev["detail"] = {k: (v[:500] if isinstance(v, str) else v) for k, v in (detail or {}).items()}
        line = json.dumps(ev, ensure_ascii=False)[:3800]
    path = events_path(pd)
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if os.path.getsize(path) > EVENTS_MAX:
                os.replace(path, path + ".1")
        except FileNotFoundError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, (line + "\n").encode())
        finally:
            os.close(fd)
    return ev


class EventReader:
    """Follows one events file from a position; survives rotation (a new inode starts again at 0)."""

    def __init__(self, path, at_end=True):
        self.path, self.ino, self.pos, self.buf = path, None, 0, b""
        if at_end:
            try:
                st = os.stat(path)
                self.ino, self.pos = st.st_ino, st.st_size
            except FileNotFoundError:
                pass

    def read(self):
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return []
        if st.st_ino != self.ino:
            if self.ino is not None:            # rotated: finish the old file first
                old = self.path + ".1"
                try:
                    if os.stat(old).st_ino == self.ino:
                        with open(old, "rb") as f:
                            f.seek(self.pos)
                            self.buf += f.read()
                except FileNotFoundError:
                    pass
            self.ino, self.pos = st.st_ino, 0
        if st.st_size < self.pos:
            self.pos = 0
        with open(self.path, "rb") as f:
            f.seek(self.pos)
            data = f.read()
            self.pos = f.tell()
        self.buf += data
        *lines, self.buf = self.buf.split(b"\n")
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue                        # a torn line can only come from a crash mid-write; skip it
        return out


# ------------------------------------------------------------------ the job model
def new_id(name):
    taken = {os.path.basename(d) for d in all_job_dirs()}
    while True:
        jid = f"{name[:24].rstrip('.-_')}-{secrets.token_hex(2)}"
        if jid not in taken:
            return jid


def slug(text):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip().lower()).strip("-._")
    return s[:40].rstrip("-._") or "job"


def load(d):
    """A job as one dict: meta + run + exit + status + stop, and its derived state. Broken files give state 'broken'."""
    j = {"dir": d, "id": os.path.basename(d), "project": os.path.dirname(d)}
    try:
        meta = read_json(os.path.join(d, "meta.json"))
        if meta is None:
            raise Broken(f"{d}: no meta.json")
        j.update(meta)
        j["run"] = read_json(os.path.join(d, "run.json"))
        j["exit"] = read_json(os.path.join(d, "exit.json"))
        j["status"] = read_json(os.path.join(d, "status.json")) or {}
        j["stop"] = read_json(os.path.join(d, "stop.json"))
    except Broken as e:
        j.update(name=j.get("name") or j["id"], state="broken", error=str(e), status={}, run=None, exit=None,
                 created=j.get("created") or os.path.getmtime(d))
        return j
    j["state"] = state_of(j)
    j["started"] = (j["run"] or {}).get("started")
    j["ended"] = (j["exit"] or {}).get("ended") or (j["status"].get("ended") if j["state"] in ENDED else None)
    return j


def state_of(j):
    ex, st = j["exit"], j["status"]
    if ex:
        if j.get("stop"):
            return "stopped"
        return "done" if ex["code"] == 0 else "failed"
    if st.get("state") in ("cancelled", "lost"):
        return st["state"]
    if not j["run"] and (j.get("stop") or {}).get("cancel"):
        return "cancelled"
    if j["run"]:
        return "paused" if st.get("state") == "paused" else "running"
    return "queued" if j.get("after") else "starting"


def jobs(project=None, recent=None):
    """Jobs of one project dir (or all), newest first: every job until `job rm` deletes it; with `recent`, ended
    jobs only if they ended within that many seconds (the status line)."""
    dirs = all_job_dirs() if project is None else [
        os.path.join(project, n) for n in _listdir(project) if os.path.isfile(os.path.join(project, n, "meta.json"))]
    now, out = time.time(), []
    for d in dirs:
        j = load(d)
        if recent is not None and j["state"] in ENDED and j.get("ended") and now - j["ended"] > recent:
            continue
        out.append(j)
    out.sort(key=lambda j: -(j.get("created") or 0))
    return out


def _listdir(d):
    try:
        return os.listdir(d)
    except FileNotFoundError:
        return []


def resolve(ref, cwd=None, local=False):
    """A job dir from an id, a unique id prefix, or a name (the newest job of that name, this project first;
    local: this project only)."""
    if not ref:
        raise JobError("no job given")
    dirs = all_job_dirs()
    by_id = {os.path.basename(d): d for d in dirs}
    if ref in by_id:
        return by_id[ref]
    here = project_dir(cwd or os.getcwd())
    named = []
    for d in dirs:
        try:
            m = read_json(os.path.join(d, "meta.json")) or {}
        except Broken:
            continue
        if m.get("name") == ref:
            named.append((os.path.dirname(d) == here, m.get("created", 0), d))
    if named:
        best = max(named)
        if local and not best[0]:
            raise JobError(f"no job '{ref}' in this project; another project has one: give its id "
                           f"({os.path.basename(best[2])}) to act on it")
        return best[2]
    pre = [d for i, d in by_id.items() if i.startswith(ref)]
    if len(pre) == 1:
        return pre[0]
    if len(pre) > 1:
        raise JobError(f"'{ref}' matches {len(pre)} jobs: {', '.join(sorted(os.path.basename(d) for d in pre)[:5])}")
    raise JobError(f"no job '{ref}'; `job ls` lists this project's jobs, `job ls --all` every project's")


def last_event_t(pd, jid, actions, nbytes=262144):
    """When `jid` last had one of `actions` in its project's events (0: not in the last `nbytes`)."""
    try:
        with open(events_path(pd), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - nbytes))
            lines = f.read().split(b"\n")
    except FileNotFoundError:
        return 0
    for line in reversed(lines):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("job") == jid and ev.get("action") in actions:
            return ev.get("t", 0)
    return 0


def standing(j):
    """'asks for input: …' or 'stalled: …' when jobd says so and nothing happened since it looked (new output, or
    someone typing or resuming); else None. Events fire once, on the change: this is for whoever comes later."""
    st = j["status"]
    if j["state"] != "running" or not (st.get("asking") or st.get("stalled")):
        return None
    try:
        out_t = os.path.getmtime(os.path.join(j["dir"], "out.log"))
    except FileNotFoundError:
        out_t = 0
    if (st.get("updated") or 0) < max(out_t, last_event_t(j["project"], j["id"], ("send", "resume"))):
        return None
    if st.get("asking"):
        return f"asks for input: {st['asking']}"
    return f"stalled: no output, CPU, disk or network for {dur(time.time() - st.get('active_at', time.time()))}"


# ------------------------------------------------------------------ output
ANSI = re.compile(r"\x1b(\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|[()][A-Za-z0-9]|[=>78NM])")


def clean_line(raw):
    """One line of raw pty bytes -> the text as a person saw it: colors stripped, the last \\r redraw kept."""
    text = ANSI.sub("", raw.decode("utf-8", "replace")).replace("\x08", "")
    return next((s for s in reversed(text.split("\r")) if s.strip()), "").rstrip()


def log_tail(d, nbytes=65536):
    """The last lines of the output, cheaply (no numbering)."""
    try:
        with open(os.path.join(d, "out.log"), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - nbytes))
            raw = f.read()
    except FileNotFoundError:
        return []
    return [clean_line(p) for p in raw.split(b"\n")]


def log_lines(d):
    """The job's output as numbered-able lines (line N is index N-1). The trailing partial line is included."""
    try:
        with open(os.path.join(d, "out.log"), "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return []
    parts = raw.split(b"\n")
    if parts and parts[-1] == b"":
        parts.pop()
    return [clean_line(p) for p in parts]


# ------------------------------------------------------------------ words
def dur(sec):
    if sec is None or sec < 0:
        return ""
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    if sec < 86400:
        return f"{sec // 3600}h{sec % 3600 // 60:02d}m"
    return f"{sec // 86400}d{sec % 86400 // 3600}h"


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def home(path):
    h = os.path.expanduser("~")
    return "~" + path[len(h):] if path == h or path.startswith(h + "/") else path


def exit_words(ex):
    if ex.get("signal"):
        try:
            return f"killed by {signal.Signals(ex['signal']).name}"
        except ValueError:
            return f"killed by signal {ex['signal']}"
    return f"exit {ex['code']}"


GLYPH = {"queued": "○", "starting": "○", "running": "●", "paused": "‖", "done": "✓", "failed": "✗",
         "stopped": "■", "cancelled": "■", "lost": "∅", "broken": "∅"}


def glyph(j):
    st = j["status"]
    if j["state"] == "running" and st.get("asking"):
        return "?"
    if j["state"] == "running" and st.get("stalled"):
        return "!"
    return GLYPH[j["state"]]


def summary(j, now=None):
    """'running 4m12s, 42% 190/600, eta 6m' · 'exit 1 after 12s, 3m ago' · 'queued after build:ok'."""
    now = now or time.time()
    s, st = j["state"], j["status"]
    if s == "broken":
        return f"broken: {j['error']}"
    if s in ("done", "failed", "stopped"):
        ex = j["exit"]
        words = ("stopped by " + (j["stop"] or {}).get("by", "?") + ", " if s == "stopped" else "") + exit_words(ex)
        if j.get("started"):
            words += f" after {dur(ex['ended'] - j['started'])}"
        return words + f", {dur(now - ex['ended'])} ago"
    if s in ("cancelled", "lost"):
        why = st.get("error") or (f"by {j['stop']['by']}" if (j.get("stop") or {}).get("cancel") else "")
        return f"{s}: {why}".rstrip(": ")
    if s == "queued":
        return "queued after " + ", ".join(dep_words(a) for a in j.get("after", []))
    if s == "starting":
        return "starting"
    bits = [f"{s} {dur(now - j['started'])}" if j.get("started") else s]
    p = st.get("progress")
    if p and p.get("frac") is not None:
        bits.append(f"{p['frac'] * 100:.0f}%" + (f" {p['detail']}" if p.get("detail") else ""))
    elif p and p.get("detail"):
        bits.append(p["detail"])
    if st.get("phase"):
        bits.append(st["phase"])
    if st.get("eta") and s == "running":
        bits.append(f"eta {dur(st['eta'])}")
    if st.get("asking"):
        bits.append(f"asks: {st['asking'][-80:]}")
    elif st.get("stalled"):
        bits.append(f"stalled {dur(now - st.get('active_at', now))}")
    return ", ".join(bits)


def dep_words(a):
    return f"{a.get('name') or a['job']}@{a['watch']}" if a.get("watch") else f"{a.get('name') or a['job']}:{a['on']}"


def last_line(j):
    lines = [l for l in log_tail(j["dir"], 16384)[-20:] if l.strip() and not l.lstrip().startswith("::job ")]
    return lines[-1][:200] if lines else ""


# ------------------------------------------------------------------ daemons: one instance each, found by a lock
def lock_path(name):
    return os.path.join(RUN, name + ".lock")


def hold_lock(name):
    """Take the daemon's lock or return None if another instance holds it. Keep the returned file open."""
    os.makedirs(RUN, exist_ok=True)
    f = open(lock_path(name), "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    f.truncate(0)
    f.write(f"{os.getpid()}\n")                  # for people and tests; the lock, not the pid, says who runs
    f.flush()
    return f


def daemon_running(name):
    try:
        f = open(lock_path(name), "a")
    except FileNotFoundError:
        return False
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
        return False


def code_stamp(*scripts):
    """Modification times of a daemon's code: it exits when they change, and `job` starts the new code."""
    lib = os.path.dirname(os.path.abspath(__file__))
    paths = [os.path.join(lib, n) for n in sorted(os.listdir(lib)) if n.endswith(".py")] + list(scripts)
    out = []
    for p in paths:
        try:
            out.append(os.path.getmtime(p))
        except FileNotFoundError:
            out.append(None)
    return out


# ------------------------------------------------------------------ watches (files under <job>/watch/)
def watches(d):
    out = []
    wd = os.path.join(d, "watch")
    for n in sorted(_listdir(wd)):
        if not n.endswith(".json"):
            continue
        try:
            w = read_json(os.path.join(wd, n))
        except Broken as e:
            out.append({"name": n[:-5], "broken": str(e)})
            continue
        if w:
            w["name"] = n[:-5]
            out.append(w)
    return out


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def watch_live(w):
    """A watch that wakes a waiting process is live only while that process is."""
    return not w.get("broken") and (not w.get("pid") or pid_alive(w["pid"]))


def watch_words(w):
    bits = []
    if w.get("match"):
        bits.append(f"-m {w['match']!r}" + (f" after line {w['after']}" if w.get("after") else ""))
    if w.get("idle"):
        bits.append(f"-i {w['idle']:g}")
    if w.get("timeout"):
        bits.append(f"-t {w['timeout']:g}")
    act = w.get("action", "wake")
    return f"{w['name']}: {' '.join(bits) or 'end / asks / stalls'} → {act} ({w.get('owner', '?')})"
