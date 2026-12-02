#!/usr/bin/env python3
"""job: long work as systemd user units, visible everywhere.

  job run [-n NAME] [-d] -- CMD...      run CMD in its own tmux window + systemd scope; follow it (-d: return at once)
  job get URL... [-d DIR] [-o FILE]     download through the shared aria2 queue and follow it (--detach: return)
  job ls [--json]                       running jobs and those that ended in the last day
  job top                               live view: ↑↓ select · enter open terminal · p pause/resume · x x stop · q quit
  job attach ID                         open the job's terminal (tmux; ctrl-b d to leave)
  job log ID [-n N] [-f]                cleaned output (colors stripped, \\r redraws collapsed)
  job wait ID [--timeout S]             0 done · exit code failed · 2 stalled · 124 timeout
  job stop|pause|resume ID
  job rerun ID [-- CMD]                 run it again (same name and dir), optionally with a new command
  job send ID [TEXT]                    type TEXT + Enter into the job's terminal (answers y/N prompts; --raw: no Enter)
  job hook pre|session|prompt           Claude Code hooks (hook JSON on stdin)

Jobs outlive the shell, the Claude session and its context; they end on logout (no linger).
Each job is a window of one tmux server (socket `job`, unit jobd-tmux) running the command in scope job-<id>.
State: ~/.local/state/job/<id>/ (meta.json, out.log, exit.json, probe.json), aria2 daemon in ~/.local/state/job/.aria2/.
"""
import argparse
import glob
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import time
import urllib.request

SELF = os.path.realpath(__file__)
HERE = os.path.dirname(SELF)
STATE = os.path.expanduser("~/.local/state/job")
ARIA = os.path.join(STATE, ".aria2")
ARIA_UNIT = "jobd-aria2"
ARIA_PORT = 6888
TMUX = ["tmux", "-L", "job"]
TMUX_UNIT = "jobd-tmux"
TMUX_CONF = """set -g exit-empty off
set -g remain-on-exit on
set -g history-limit 50000
set -g default-size 160x50
set -g window-size latest
set -g automatic-rename off
set -g allow-rename off
set -g mouse on
set -g status-style bg=default,fg=colour245
set -g status-left "#[fg=colour183,bold] #W #[default]"
set -g status-left-length 40
set -g window-status-format ""
set -g window-status-current-format ""
set -g status-right "ctrl-b d  back "
"""
STALL = int(os.environ.get("JOB_STALL", 180))   # seconds with no output, CPU, disk or network activity
RECENT = 86400                                  # ended jobs stay listed this long
PRUNE = 7 * 86400                               # and are deleted after this
INSTALLER = re.compile(r"(^|/)uv (pip|sync|add|tool install)|(^|/)pip3? install|-m pip install|npm (i|install|ci)\b|apt(-get)? install")

# ------------------------------------------------------------------ text helpers
ANSI = re.compile(r"\x1b(\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|[()][A-Za-z0-9]|[=>78NM])")
UNITS = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def clean_lines(raw):
    """Raw pty bytes -> lines as a person saw them: colors stripped, \\r redraws collapsed."""
    text = ANSI.sub("", raw.decode("utf-8", "replace")).replace("\x08", "")
    return [next((s for s in reversed(line.split("\r")) if s.strip()), "").rstrip() for line in text.split("\n")]


def tail_bytes(path, n=16384):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - n))
            return f.read()
    except OSError:
        return b""


def to_bytes(num, unit):
    return float(num) * UNITS.get(unit[:1].upper(), 1)


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def dur(sec):
    if sec is None or sec < 0 or sec > 60 * 86400:
        return ""
    d, rem = divmod(int(sec), 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return f"{d}d{h}h" if d else f"{h}h{m:02d}m" if h else f"{m}m" if m >= 10 else f"{m}m{s:02d}s" if m else f"{s}s"


def parse_clock(s):
    if ":" in s:
        sec = 0
        for part in s.split(":"):
            sec = sec * 60 + int(part or 0)
        return sec
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", s)
    return (int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)) if m and s else None


# ------------------------------------------------------------------ progress from output
PCT = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s?%")
SIZES = re.compile(r"([\d.]+)\s?([KMGT]i?B|B)\s?/\s?([\d.]+)\s?([KMGT]i?B|B)\b")
COUNT = re.compile(r"(?<![\d./:-])(\d+)\s?/\s?(\d+)(?![\d./:-])")
COUNT_HINT = re.compile(r"step|epoch|iter|batch|layer|it/s|s/it|\[|\]|#\d|build|compil|download|fetch|resolv|install|test", re.I)
SPEED = re.compile(r"([\d.]+)\s?([KMGT]i?B|B)/s\b")
ETA = re.compile(r"(?:ETA|eta|remaining|left)[:\s]+(\d+(?::\d+)+|(?:\d+h)?(?:\d+m)?(?:\d+s)?)\b|<(\d+:\d\d(?::\d\d)?)[,\]]")


def parse_progress(lines):
    """Latest progress-looking line -> {frac, detail, speed, eta}: tqdm, aria2, curl, wget, pip, uv, cargo, step N/M ..."""
    for line in reversed(lines[-60:]):
        if not line or len(line) > 400:
            continue
        frac, detail = None, ""
        m = PCT.search(line)
        if m and float(m.group(1)) <= 100:
            frac = float(m.group(1)) / 100
        s = SIZES.search(line)
        if s:
            total = to_bytes(s.group(3), s.group(4))
            frac = frac if frac is not None else (to_bytes(s.group(1), s.group(2)) / total if total else None)
            detail = f"{human(to_bytes(s.group(1), s.group(2)))} / {human(total)}"
        c = COUNT.search(line)
        if c and COUNT_HINT.search(line) and 1 < int(c.group(2)) and int(c.group(1)) <= int(c.group(2)):
            frac = frac if frac is not None else int(c.group(1)) / int(c.group(2))
            detail = detail or f"{c.group(1)}/{c.group(2)}"
        if frac is None:
            continue
        sp = SPEED.search(line)
        e = ETA.search(line)
        return {"frac": min(frac, 1.0), "detail": detail, "speed": to_bytes(sp.group(1), sp.group(2)) if sp else None,
                "eta": parse_clock(e.group(1) or e.group(2)) if e else None}
    return None


def aria2_progress(ctrl):
    """(done, total) bytes from an aria2 control file (v1, big-endian). The data file is preallocated: its size is not progress."""
    with open(ctrl, "rb") as f:
        data = f.read()
    pos = 6
    (hash_len,) = struct.unpack_from(">I", data, pos); pos += 4 + hash_len
    (piece,) = struct.unpack_from(">I", data, pos); pos += 4
    (total,) = struct.unpack_from(">Q", data, pos); pos += 16
    (bf_len,) = struct.unpack_from(">I", data, pos); pos += 4
    done = sum(bin(b).count("1") for b in data[pos:pos + bf_len]) * piece; pos += bf_len
    (inflight,) = struct.unpack_from(">I", data, pos); pos += 4
    for _ in range(inflight):
        _i, length, ibf = struct.unpack_from(">III", data, pos); pos += 12
        done += min(sum(bin(b).count("1") for b in data[pos:pos + ibf]) * 16384, length); pos += ibf
    return min(done, total), total


def aria2c_probe(meta):
    """Exact progress of a plain `aria2c` job from the control files in its download dir."""
    cmd = meta["display"]
    if "aria2c" not in cmd:
        return None
    m = re.search(r"(?:-d|--dir)[ =](\S+)", cmd)
    where = os.path.join(meta["cwd"], os.path.expanduser(m.group(1).strip("'\""))) if m else meta["cwd"]
    done = total = 0
    for ctrl in glob.glob(os.path.join(where, "**", "*.aria2"), recursive=True)[:200]:
        try:
            if os.path.getmtime(ctrl) >= meta["started"] - 5:
                d, t = aria2_progress(ctrl)
                done, total = done + d, total + t
        except Exception:
            pass
    return {"frac": done / total, "detail": f"{human(done)} / {human(total)}", "speed": None, "eta": None} if total else None


# ------------------------------------------------------------------ system readers
def sh(*cmd, timeout=5):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def unit_table():
    """{unit: properties} for loaded job-* units, one systemctl call."""
    out, cur = {}, {}
    for line in (sh("systemctl", "--user", "show", "job-*", "-p",
                    "Id,ActiveState,FreezerState,ControlGroup,CPUUsageNSec") + "\n").splitlines():
        if not line.strip():
            if cur.get("Id"):
                out[cur["Id"]] = cur
            cur = {}
        elif "=" in line:
            k, v = line.split("=", 1)
            cur[k] = v
    return out


def cgroup_pids(cg):
    try:
        return [int(x) for x in open(f"/sys/fs/cgroup{cg}/cgroup.procs").read().split()]
    except (OSError, ValueError):
        return []


def socket_rx():
    """{pid: bytes received on its open TCP sockets}."""
    res = {}
    lines = sh("ss", "-tinpH").splitlines()
    for i, line in enumerate(lines[:-1]):
        rx = re.search(r"bytes_received:(\d+)", lines[i + 1])
        if rx:
            for pid in set(re.findall(r"pid=(\d+)", line)):
                res[int(pid)] = res.get(int(pid), 0) + int(rx.group(1))
    return res


def proc_io(pids):
    total = 0
    for pid in pids:
        try:
            for line in open(f"/proc/{pid}/io"):
                if line.startswith("write_bytes:"):
                    total += int(line.split()[1])
        except (OSError, ValueError):
            pass
    return total



def notify(title, body=""):
    try:
        subprocess.Popen(["gdbus", "call", "--session", "--dest", "org.freedesktop.Notifications",
                          "--object-path", "/org/freedesktop/Notifications", "--method",
                          "org.freedesktop.Notifications.Notify", "job", "0", "", title, body[:200], "[]", "{}", "8000"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


# ------------------------------------------------------------------ aria2 queue
def aria2_secret():
    os.makedirs(ARIA, exist_ok=True)
    path = os.path.join(ARIA, "secret")
    if not os.path.exists(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, secrets.token_hex(16).encode())
        os.close(fd)
    return open(path).read().strip()


def rpc(method, *params, timeout=3):
    body = json.dumps({"jsonrpc": "2.0", "id": "job", "method": f"aria2.{method}",
                       "params": [f"token:{aria2_secret()}", *params]}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{ARIA_PORT}/jsonrpc", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        res = json.load(r)
    if "error" in res:
        raise RuntimeError(res["error"].get("message"))
    return res["result"]


def aria2_up():
    try:
        rpc("getVersion", timeout=1)
        return True
    except Exception:
        return False


def ensure_aria2():
    if aria2_up():
        return
    binary = shutil.which("aria2c")
    if not binary:
        sys.exit("job get: aria2c not found")
    subprocess.run(["systemctl", "--user", "reset-failed", ARIA_UNIT], capture_output=True)
    r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", "--slice=jobs.slice", f"--unit={ARIA_UNIT}",
                        "--description=job download queue (aria2)", sys.executable, "-I", SELF, "_aria2d", binary],
                       capture_output=True, text=True)
    if r.returncode and "already" not in r.stderr:
        sys.exit(f"job get: cannot start aria2: {r.stderr.strip()}")
    for _ in range(50):
        if aria2_up():
            return
        time.sleep(0.2)
    sys.exit("job get: aria2 did not come up; see ~/.local/state/job/.aria2/aria2.log")


KEYS = ["gid", "status", "totalLength", "completedLength", "downloadSpeed", "errorMessage", "errorCode", "files"]


def aria2_table():
    """{gid: status} for everything aria2 knows, or None when the daemon is down."""
    try:
        items = rpc("tellActive", KEYS) + rpc("tellWaiting", 0, 1000, KEYS) + rpc("tellStopped", 0, 1000, KEYS)
    except Exception:
        return None
    return {i["gid"]: i for i in items}


def cmd_aria2d(a):
    """The download queue unit: aria2c in RPC mode, plus a loop that records finished downloads."""
    os.makedirs(ARIA, exist_ok=True)
    session = os.path.join(ARIA, "session")
    open(session, "a").close()
    args = [a.binary, "--enable-rpc", f"--rpc-listen-port={ARIA_PORT}", f"--rpc-secret={aria2_secret()}",
            "--rpc-listen-all=false", "--continue=true", "--max-concurrent-downloads=4", "--split=16",
            "--max-connection-per-server=16", "--min-split-size=4M", "--file-allocation=falloc",
            "--auto-file-renaming=false", "--allow-overwrite=false", f"--input-file={session}", f"--save-session={session}",
            "--save-session-interval=20", "--summary-interval=0", "--console-log-level=warn", "--show-console-readout=false"]
    log = open(os.path.join(ARIA, "aria2.log"), "ab")
    proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT)

    def quit_(*_):
        try:
            rpc("saveSession")
        except Exception:
            pass
        proc.terminate()
        proc.wait(timeout=20)
        sys.exit(0)
    signal.signal(signal.SIGTERM, quit_)
    signal.signal(signal.SIGINT, quit_)
    idle_since = time.time()
    while proc.poll() is None:
        time.sleep(3)
        try:
            table = aria2_table() or {}
            finish_aria2_jobs(table)
            if any(i["status"] in ("active", "waiting", "paused") for i in table.values()):
                idle_since = time.time()
            elif time.time() - idle_since > 600:           # nothing queued for 10 min: get out of the way
                quit_()
        except Exception as e:
            print(f"queue: {e}", file=sys.stderr, flush=True)
    sys.exit(proc.returncode or 0)


def finish_aria2_jobs(table):
    """Write exit.json (and notify once) for queue jobs aria2 reports as finished."""
    for jid in all_ids():
        d = job_dir(jid)
        meta = read_json(os.path.join(d, "meta.json")) or {}
        gid = meta.get("aria2")
        if not gid or os.path.exists(os.path.join(d, "exit.json")) or gid not in table:
            continue
        st = table[gid]
        if st["status"] not in ("complete", "error", "removed"):
            continue
        try:                                                     # daemon and readers race: first one records it
            os.close(os.open(os.path.join(d, ".finishing"), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            continue
        code = 0 if st["status"] == "complete" else 130 if st["status"] == "removed" else int(st.get("errorCode") or 1)
        write_json(os.path.join(d, "exit.json"), {"code": code, "ended": time.time(), "stopped": st["status"] == "removed",
                                                  "error": st.get("errorMessage", "")})
        took = dur(time.time() - meta["started"])
        if code == 0:
            notify(f"✓ {meta['name']} done", f"took {took}")
        elif st["status"] == "error":
            notify(f"✗ {meta['name']} failed", st.get("errorMessage", ""))


# ------------------------------------------------------------------ naming
KINDS = [("download", r"\b(aria2c|wget|curl|hf|huggingface-cli|git lfs|rsync|scp|rclone|yt-dlp|ollama pull)\b"),
         ("install", INSTALLER.pattern),
         ("build", r"\b(make|cmake|ninja|cargo (build|test)|gcc|g\+\+|meson|go build|npm run build)\b"),
         ("train", r"\b(train|finetune|fine_tune|accelerate launch|torchrun|deepspeed)\b"),
         ("serve", r"(main\.py .*--port|\bserve\b|uvicorn|gunicorn|--listen|http\.server|llama-server)"),
         ("run", r"")]
WRAPPERS = {"sudo", "nohup", "nice", "ionice", "time", "env", "exec", "stdbuf", "timeout", "command"}


def kind_of(cmd):
    return next(k for k, rx in KINDS if not rx or re.search(rx, cmd))


def auto_name(cmd):
    """'cd x && aria2c -x16 https://h/flux1-dev.safetensors' -> 'aria2c flux1-dev.safetensors'."""
    for part in (p.strip() for p in re.split(r"&&|\|\||;|\||\bdo\b|\bthen\b|\n", cmd)):
        try:
            words = shlex.split(part)
        except ValueError:
            words = part.split()
        while words and (words[0] in WRAPPERS or re.match(r"^\w+=", words[0]) or re.fullmatch(r"-\S+|\d+[smhd]?", words[0])):
            words = words[1:]
        if not words or words[0] in ("cd", "export", "source", ".", "set", "echo", "mkdir", "printf", "true", "for",
                                     "while", "if", "until", "done", "fi", "sleep", "case", "esac", "else"):
            continue
        prog = os.path.basename(words[0])
        rest = [w for w in words[1:] if not w.startswith("-")]
        if prog in ("uv", "python", "python3", "bash", "sh", "zsh", "npm", "cargo", "git", "docker") and rest:
            if prog == "uv" and rest[:1] == ["run"]:
                rest = rest[1:]
            return " ".join([prog] + [os.path.basename(r.rstrip("/")) for r in rest[:2]])[:40]
        arg = next((os.path.basename(w.rstrip("/").split("?")[0]) for w in rest), "")
        return f"{prog} {arg}".strip()[:40]
    return cmd.strip()[:40] or "job"


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24].strip("-")


def new_id(name, fallback):
    return f"{slug(name) or slug(fallback) or 'job'}-{secrets.token_hex(2)}"


# ------------------------------------------------------------------ job model
def job_dir(jid):
    return os.path.join(STATE, jid)


def all_ids():
    try:
        return [d for d in os.listdir(STATE) if not d.startswith(".") and os.path.isfile(os.path.join(STATE, d, "meta.json"))]
    except OSError:
        return []


def resolve(ref):
    """Job id, unique id prefix, or name (latest match)."""
    ids = all_ids()
    if ref in ids:
        return ref
    ref = ref.removeprefix("job-")
    hits = [i for i in ids if i.startswith(ref)] or \
           [i for i in ids if (read_json(os.path.join(STATE, i, "meta.json")) or {}).get("name") == ref]
    if not hits:
        sys.exit(f"job: no job '{ref}'")
    return max(hits, key=lambda i: os.path.getmtime(os.path.join(STATE, i, "meta.json")))


PROMPT = re.compile(r"\[[yn]/[yn]\]|\([yn]/[yn]\)|\(yes/no[^)]*\)|\[yes/no\]|password[^:\n]*:\s*$|passphrase[^:\n]*:\s*$"
                    r"|\?\s*$|press (enter|return|any key)", re.I)


def _activity(d, now, counters, job):
    """Track the last time anything moved; derive rates and a fallback ETA. Persists in probe.json."""
    pf = os.path.join(d, "probe.json")
    probe = read_json(pf, {}) or {}
    last, dt = probe.get("c"), now - probe.get("t", now)
    if last and 0.5 < dt < 600:
        if "rx" in counters:
            job["rx_rate"] = max(0, counters["rx"] - last.get("rx", 0)) / dt
        busy = "cpu" in counters and (counters["cpu"] - last.get("cpu", 0)) / 1e9 / dt > 0.02
        if busy or any(counters[k] > last.get(k, 0) for k in counters if k != "cpu"):
            probe["active"] = now
    probe.setdefault("active", now)
    if last is None or dt > 0.5:
        probe.update(t=now, c=counters)
    prog = job["progress"]
    hist = [h for h in probe.get("hist", []) if now - h[0] < 600]
    if prog:
        if not hist or now - hist[-1][0] > 5:
            hist.append([now, prog["frac"]])
        if job["eta"] is None and len(hist) > 1 and hist[-1][1] > hist[0][1] and hist[-1][0] - hist[0][0] > 20:
            job["eta"] = (1 - prog["frac"]) * (hist[-1][0] - hist[0][0]) / (hist[-1][1] - hist[0][1])
    probe["hist"] = hist[-40:]
    job["asking"] = job["state"] == "running" and bool(PROMPT.search(job["last"])) and now - probe["active"] > 5
    if job["asking"] and not probe.get("ask_told"):
        notify(f"? {job['name']} needs input", f"{job['last']}\nanswer: job top → i, or job send {job['id']} TEXT")
        probe["ask_told"] = True
    elif not job["asking"]:
        probe.pop("ask_told", None)
    job["stalled"] = job["state"] == "running" and not job["asking"] and job["kind"] != "serve" \
        and now - probe["active"] > STALL and job["elapsed"] > STALL
    if job["stalled"] and not probe.get("stall_told"):
        notify(f"! {job['name']} stalled", f"no activity for {dur(now - probe['active'])}\n{job['last']}")
        probe["stall_told"] = True
    elif not job["stalled"]:
        probe.pop("stall_told", None)
    try:
        write_json(pf, probe)
    except OSError:
        pass


def snapshot(now=None):
    """Every recent job with state, progress, rates and stall detection."""
    now = now or time.time()
    metas = {}
    for jid in all_ids():
        meta = read_json(os.path.join(job_dir(jid), "meta.json"))
        if meta:
            metas[jid] = meta
    pty_jobs = any(not m.get("aria2") for m in metas.values())
    units = unit_table() if pty_jobs else {}
    wins = windows() if pty_jobs else {}
    aria = aria2_table() if any(m.get("aria2") for m in metas.values()) else {}
    if aria:
        finish_aria2_jobs(aria)
    rx = None
    jobs = []
    for jid, meta in metas.items():
        d = job_dir(jid)
        ex = read_json(os.path.join(d, "exit.json"))
        ended = ex["ended"] if ex else None
        if ended and now - ended > RECENT:
            continue
        job = {"id": jid, "name": meta["name"], "kind": meta["kind"], "cmd": meta["display"], "cwd": meta["cwd"],
               "session": meta.get("session"), "started": meta["started"], "ended": ended,
               "elapsed": (ended or now) - meta["started"], "code": ex["code"] if ex else None,
               "error": (ex or {}).get("error", ""), "progress": None, "last": "", "rx_rate": None, "eta": None,
               "stalled": False, "asking": False, "note": ""}
        if ex:
            job["state"] = "done" if ex["code"] == 0 else "stopped" if ex.get("stopped") else "failed"
        if meta.get("aria2"):                                    # shared download queue
            st = (aria or {}).get(meta["aria2"])
            if not ex:
                job["state"] = {"active": "running", "waiting": "queued", "paused": "paused", "complete": "done",
                                "error": "failed", "removed": "stopped"}.get(st["status"], "lost") if st else \
                               ("paused" if aria is None else "lost")
                if aria is None:
                    job["note"] = "queue offline"
                if job["state"] in ("done", "failed", "stopped"):   # exit.json is being written right now
                    job["ended"] = now
            if st:
                total, done, speed = int(st["totalLength"]), int(st["completedLength"]), int(st["downloadSpeed"])
                if total:
                    job["progress"] = {"frac": done / total, "detail": f"{human(done)} / {human(total)}", "speed": speed, "eta": None}
                    job["eta"] = (total - done) / speed if speed > 1024 and job["state"] == "running" else None
                job["rx_rate"] = speed
                job["error"] = job["error"] or st.get("errorMessage", "")
            job["last"] = job["error"]
            if job["state"] == "running":
                _activity(d, now, {"done": int(st["completedLength"]) if st else 0}, job)
        else:                                                    # systemd unit
            u = units.get(meta["unit"])
            if not ex:
                if u and u.get("ActiveState") in ("active", "activating", "deactivating"):
                    job["state"] = "paused" if u.get("FreezerState", "running") != "running" else "running"
                else:                                            # scope not up yet / just ended: trust the pane
                    job["state"] = "running" if wins.get(jid) == "alive" else "lost"
            log = os.path.join(d, "out.log")
            lines = clean_lines(tail_bytes(log))
            nonempty = [l for l in lines if l.strip() and not l.startswith("[job] ")]
            job["last"] = nonempty[-1][:200] if nonempty else ""
            if job["state"] in ("running", "paused"):
                job["progress"] = aria2c_probe(meta) or parse_progress(lines)
                job["eta"] = job["progress"]["eta"] if job["progress"] else None
                pids = cgroup_pids(u.get("ControlGroup", "")) if u else []
                rx = socket_rx() if rx is None else rx
                cpu = u.get("CPUUsageNSec", "") if u else ""
                _activity(d, now, {"log": os.path.getsize(log) if os.path.exists(log) else 0, "io": proc_io(pids),
                                   "rx": sum(rx.get(p, 0) for p in pids), "cpu": int(cpu) if cpu.isdigit() else 0}, job)
            elif job["state"] == "failed":
                job["error"] = next((l.strip() for l in reversed(nonempty)
                                     if re.search(r"error|fail|exception|killed|denied|not found", l, re.I)), job["last"])
        if job["progress"] and job["progress"].get("speed") and job["state"] == "running":
            job["rx_rate"] = job["progress"]["speed"]
        jobs.append(job)
    order = {"running": 0, "paused": 0, "queued": 0, "lost": 1, "failed": 1, "done": 2, "stopped": 2}
    jobs.sort(key=lambda j: (order[j["state"]], -(j["ended"] or j["started"])))
    return jobs


GLYPH = {"running": "●", "queued": "○", "paused": "‖", "done": "✓", "failed": "✗", "stopped": "■", "lost": "∅"}


def glyph(j):
    return "?" if j.get("asking") else "!" if j["stalled"] else GLYPH[j["state"]]


def one_line(j, now=None):
    """Plain summary: '● flux-dev 62% 12m', '✗ train-lora failed (exit 1)'."""
    now = now or time.time()
    bits = [glyph(j), j["name"]]
    st = j["state"]
    if st in ("running", "paused", "queued"):
        if j["progress"]:
            bits.append(f"{j['progress']['frac'] * 100:.0f}%")
        if j.get("asking"):
            bits.append(f"asks: {j['last'][-80:]}")
        elif j["stalled"]:
            bits.append("stalled")
        elif st != "running":
            bits.append(st)
        elif j["eta"]:
            bits.append(dur(j["eta"]))
    elif st == "done":
        bits.append(f"done {dur(now - j['ended'])} ago")
    elif st == "failed":
        bits.append(f"failed (exit {j['code']})" if j["code"] is not None else "failed")
    else:
        bits.append(st)
    return " ".join(bits)


# ------------------------------------------------------------------ commands
def new_job(jid, name, display, cwd, session=None, **extra):
    d = job_dir(jid)
    os.makedirs(d, exist_ok=True)
    meta = {"id": jid, "name": name, "display": display, "cwd": cwd, "kind": kind_of(display), "session": session,
            "started": time.time(), "unit": f"job-{jid}.scope", **extra}
    write_json(os.path.join(d, "meta.json"), meta)
    return meta


def cmd_run(a):
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd:
        sys.exit("job run: missing command")
    display = cmd[-1] if len(cmd) == 3 and cmd[1] == "-c" else shlex.join(cmd)
    name = a.name or auto_name(display)
    jid = a.id or new_id(name, auto_name(display))
    prune()
    ensure_tmux()
    new_job(jid, name, display, os.getcwd(), a.session, cmd=cmd)
    fd = os.open(os.path.join(job_dir(jid), "env.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(dict(os.environ), f)
    r = subprocess.run(TMUX + ["new-window", "-d", "-t", "jobs:", "-n", jid, "-c", os.getcwd(),
                               sys.executable, "-I", SELF, "_exec", jid], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"job: tmux new-window failed: {r.stderr.strip()}")
    if not a.no_window:
        ensure_window()
    print(f"job {jid} started: {name}", file=sys.stderr, flush=True)
    if a.detach:
        return 0
    if sys.stdin.isatty() and sys.stdout.isatty():           # a person at a terminal: give them the real thing
        open_terminal(jid)
        j = next((x for x in snapshot() if x["id"] == jid), None)
        print(one_line(j) if j else jid)
        return 0
    return attach(jid)


def cmd_get(a):
    ensure_aria2()
    prune()
    where = os.path.abspath(os.path.expanduser(a.dir or "."))
    out = a.out or os.path.basename(a.urls[0].split("?")[0]) or "download"
    target = os.path.join(where, out)
    if os.path.exists(target) and not os.path.exists(target + ".aria2"):
        print(f"{target} already exists")
        return 0
    for gid, st in (aria2_table() or {}).items():               # same file already queued: follow that job
        f = (st.get("files") or [{}])[0].get("path")
        if f == target and st["status"] in ("active", "waiting", "paused"):
            jid = next((i for i in all_ids() if (read_json(os.path.join(job_dir(i), "meta.json")) or {}).get("aria2") == gid), None)
            if jid:
                print(f"already queued as job {jid}", file=sys.stderr)
                return 0 if a.detach else follow_get(jid)
    os.makedirs(where, exist_ok=True)
    opts = {"dir": where, "out": out}
    if a.header:
        opts["header"] = a.header
    gid = rpc("addUri", a.urls, opts)
    name = a.name or out
    jid = new_id(name, "download")
    new_job(jid, name, "get " + " ".join(a.urls), where, a.session, aria2=gid, target=target)
    if not a.no_window:
        ensure_window()
    print(f"job {jid} queued: {name} -> {target}", file=sys.stderr, flush=True)
    return 0 if a.detach else follow_get(jid)


def follow_get(jid):
    """Progress of a queue download until it ends: a line every 30 s when piped, a live line on a tty."""
    tty_out, last_print = sys.stdout.isatty(), 0
    while True:
        j = next((x for x in snapshot() if x["id"] == jid), None)
        if j is None:
            return 0
        if j["state"] in ("done", "failed", "stopped", "lost"):
            print(("\n" if tty_out else "") + one_line(j) + (f": {j['error']}" if j["error"] and j["state"] != "done" else ""))
            return 0 if j["state"] == "done" else 130 if j["state"] == "stopped" else (j["code"] or 1)
        g = j["progress"]
        line = f"{j['name']} {j['state']}" + (f" {g['frac'] * 100:.1f}% {g['detail']}" if g else "") + \
               (f" {human(j['rx_rate'])}/s" if j["rx_rate"] else "") + (f" eta {dur(j['eta'])}" if j["eta"] else "") + \
               (f" ({j['note']})" if j["note"] else "")
        if tty_out:
            sys.stdout.write("\r\033[K" + line)
            sys.stdout.flush()
        elif time.time() - last_print > 30:
            print(line, flush=True)
            last_print = time.time()
        time.sleep(1)


def cmd_exec(a):
    """Inside the job's tmux pane: log the pane, run the command in its own systemd scope, record how it ended."""
    d = job_dir(a.id)
    meta = read_json(os.path.join(d, "meta.json"))
    env_path = os.path.join(d, "env.json")
    env = read_json(env_path, dict(os.environ))
    try:
        os.remove(env_path)
    except OSError:
        pass
    for k in ("TERM", "TMUX", "TMUX_PANE"):                 # the pane's terminal, not the caller's
        if k in os.environ:
            env[k] = os.environ[k]
    for k in ("COLUMNS", "LINES"):
        env.pop(k, None)
    env.update(PAGER="cat", GIT_PAGER="cat", SYSTEMD_PAGER="cat", MANPAGER="cat")  # a pager would wait forever
    log = os.path.join(d, "out.log")
    if os.environ.get("TMUX_PANE"):
        subprocess.run(TMUX + ["pipe-pane", "-o", "-t", os.environ["TMUX_PANE"], f"cat >> {shlex.quote(log)}"])
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):  # a handler, not SIG_IGN: the child gets defaults
        signal.signal(sig, lambda *_: None)
    try:
        code = subprocess.call(["systemd-run", "--user", "--scope", "--quiet", "--collect", "--slice=jobs.slice",
                                f"--unit={meta['unit']}", f"--description={meta['name']}", "--", *meta["cmd"]],
                               env=env, cwd=meta["cwd"])
    except OSError as e:
        print(f"job: cannot run: {e}")
        code = 127
    code = code if code >= 0 else 128 - code
    stopped = os.path.exists(os.path.join(d, "stopping"))
    ended = time.time()
    write_json(os.path.join(d, "exit.json"), {"code": code, "ended": ended, "stopped": stopped})
    time.sleep(0.3)                                       # let pipe-pane flush before reading the tail
    lines = [l for l in clean_lines(tail_bytes(log)) if l.strip()]
    took = dur(ended - meta["started"])
    if not stopped and code == 0:
        notify(f"✓ {meta['name']} done", f"took {took}")
    elif not stopped:
        err = next((l for l in reversed(lines) if re.search(r"error|fail|exception|traceback|killed|denied|not found", l, re.I)),
                   lines[-1] if lines else "")
        notify(f"✗ {meta['name']} failed (exit {code})", f"{err.strip()}\ntook {took}")
    print(f"\n[job] {'stopped' if stopped else 'exit ' + str(code)} after {took}")
    sys.exit(code)


class Cleaner:
    """Raw pty bytes -> plain lines; a line redrawn with \\r is emitted at most every `every` seconds."""

    def __init__(self, every=30):
        self.buf, self.every, self.last = b"", every, 0

    def feed(self, chunk, final=False):
        self.buf += chunk
        *done, self.buf = self.buf.split(b"\n")
        out = [l for l in (clean_lines(r)[0] for r in done) if l.strip()]
        if self.buf and (final or time.time() - self.last > self.every):
            line = clean_lines(self.buf)[0]
            if line.strip():
                out.append(line)
                self.last = time.time()
            if final:
                self.buf = b""
        return out


def attach(jid):
    d = job_dir(jid)
    log = os.path.join(d, "out.log")
    raw = sys.stdout.isatty()
    cleaner, pos, last_check = Cleaner(), 0, time.time()
    while True:
        try:
            with open(log, "rb") as f:
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
        except OSError:
            chunk = b""
        ex = read_json(os.path.join(d, "exit.json"))
        if chunk or ex:
            if raw:
                sys.stdout.buffer.write(chunk)
            else:
                for line in cleaner.feed(chunk, final=bool(ex)):
                    print(line)
            sys.stdout.flush()
        if ex:
            return ex["code"]
        if time.time() - last_check > 5:
            last_check = time.time()
            if windows().get(jid) != "alive":
                time.sleep(1)
                if not os.path.exists(os.path.join(d, "exit.json")):
                    print(f"[job {jid}] its terminal is gone without an exit record")
                    return 1
        time.sleep(0.5)


def cmd_rerun(a):
    """Run a job again, as it was or with a new command, in the same directory and under the same name."""
    jid = resolve(a.id)
    meta = read_json(os.path.join(job_dir(jid), "meta.json"))
    new = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if meta.get("aria2") and not new:
        target = meta.get("target", "")
        return cmd_get(argparse.Namespace(urls=meta["display"].split()[1:], dir=os.path.dirname(target),
                                          out=os.path.basename(target), name=meta["name"], header=None,
                                          detach=a.detach, no_window=False, session=meta.get("session")))
    os.chdir(meta["cwd"])
    shell = os.environ.get("SHELL") or "/bin/bash"
    cmd = [shell, "-c", " ".join(new)] if new else meta["cmd"]
    return cmd_run(argparse.Namespace(cmd=cmd, name=meta["name"], id=None, detach=a.detach, no_window=False,
                                      session=meta.get("session")))


def cmd_ls(a):
    jobs = snapshot()
    if a.json:
        print(json.dumps(jobs, ensure_ascii=False, indent=1))
        return 0
    if not jobs:
        print("no jobs")
    for j in jobs:
        extra = j["error"] if j["state"] == "failed" else j["note"] or j["last"]
        print(f"{one_line(j)}  [{j['id']}]" + (f"\n    {extra}" if extra else ""))
    return 0


def cmd_log(a):
    jid = resolve(a.id)
    meta = read_json(os.path.join(job_dir(jid), "meta.json"))
    if meta.get("aria2"):
        return follow_get(jid) if a.follow else (print(one_line(next(j for j in snapshot() if j["id"] == jid))) or 0)
    if a.follow:
        return attach(jid)
    with open(os.path.join(job_dir(jid), "out.log"), "rb") as f:
        lines = [l for l in clean_lines(f.read()) if l.strip()]
    print("\n".join(lines[-a.n:]))
    return 0


def cmd_wait(a):
    jid = resolve(a.id)
    deadline = time.time() + a.timeout if a.timeout else None
    while True:
        j = next((x for x in snapshot() if x["id"] == jid), None)
        if j is None or j["state"] in ("done", "failed", "lost", "stopped") or j["stalled"]:
            break
        if deadline and time.time() > deadline:
            print(one_line(j))
            return 124
        time.sleep(5)
    if j is None:
        print(f"{jid}: ended over a day ago")
        return 0
    print(one_line(j))
    if j["state"] != "done" and not read_json(os.path.join(job_dir(jid), "meta.json")).get("aria2"):
        lines = [l for l in clean_lines(tail_bytes(os.path.join(job_dir(jid), "out.log"))) if l.strip()]
        print("\n".join("    " + l for l in lines[-15:]))
    elif j["error"]:
        print("    " + j["error"])
    return 0 if j["state"] == "done" else 2 if j["stalled"] else (j["code"] or 1)


def control(jid, verb):
    """pause / resume / stop a job, whether it is a systemd unit or a queue download."""
    d = job_dir(jid)
    meta = read_json(os.path.join(d, "meta.json"))
    if meta.get("aria2"):
        try:
            if verb == "stop":
                rpc("forceRemove", meta["aria2"])
                write_json(os.path.join(d, "exit.json"), {"code": 130, "ended": time.time(), "stopped": True})
            else:
                rpc("pause" if verb == "pause" else "unpause", meta["aria2"])
            return 0
        except Exception as e:
            print(f"job: {e}", file=sys.stderr)
            return 1
    unit = meta["unit"]
    if verb == "stop":
        open(os.path.join(d, "stopping"), "w").close()
        sh("systemctl", "--user", "thaw", unit)                 # a frozen unit can't be stopped
        return subprocess.run(["systemctl", "--user", "stop", unit]).returncode
    return subprocess.run(["systemctl", "--user", "freeze" if verb == "pause" else "thaw", unit]).returncode


def send(jid, data):
    """Type `data` into a running job's terminal."""
    if windows().get(jid) != "alive":
        raise RuntimeError("the job's terminal is not running")
    subprocess.run(TMUX + ["send-keys", "-t", f"jobs:={jid}", "-l", data], check=True, capture_output=True)



def cmd_send(a):
    text = " ".join(a.text)
    data = text if a.raw else text + "\r"
    try:
        send(resolve(a.id), data.encode().decode("unicode_escape") if a.raw else data)
    except RuntimeError as e:
        sys.exit(f"job send: {e}")
    return 0


def prune():
    now = time.time()
    for jid in all_ids():
        ex = read_json(os.path.join(job_dir(jid), "exit.json"))
        if ex and now - ex["ended"] > RECENT:
            subprocess.run(TMUX + ["kill-window", "-t", f"jobs:={jid}"], capture_output=True)
        if ex and now - ex["ended"] > PRUNE:
            shutil.rmtree(job_dir(jid), ignore_errors=True)


def ensure_tmux():
    """The one tmux server all jobs live in, run as a systemd user unit so no terminal owns it."""
    if subprocess.run(TMUX + ["has-session", "-t", "jobs"], capture_output=True).returncode == 0:
        return
    conf = os.path.join(STATE, ".tmux.conf")
    with open(conf, "w") as f:
        f.write(TMUX_CONF)
    sock = os.path.join(os.environ.get("TMUX_TMPDIR", "/tmp"), f"tmux-{os.getuid()}", "job")
    if subprocess.run(TMUX + ["list-sessions"], capture_output=True).returncode and \
            subprocess.run(["systemctl", "--user", "is-active", TMUX_UNIT], capture_output=True).returncode:
        subprocess.run(["systemctl", "--user", "reset-failed", TMUX_UNIT], capture_output=True)
        subprocess.run(["systemd-run", "--user", "--quiet", "--collect", "--slice=jobs.slice", f"--unit={TMUX_UNIT}",
                        "--description=job terminals (tmux)", "tmux", "-L", "job", "-f", conf, "-D"], capture_output=True)
        for _ in range(50):
            if os.path.exists(sock):
                break
            time.sleep(0.1)
    r = subprocess.run(TMUX + ["new-session", "-d", "-s", "jobs", "-n", "home", "tail", "-f", "/dev/null"],
                       capture_output=True, text=True)
    if r.returncode and "duplicate" not in r.stderr:
        sys.exit(f"job: cannot start tmux: {r.stderr.strip()}")


def windows():
    """{job id: 'alive' | 'dead'} for the job windows tmux has."""
    out = subprocess.run(TMUX + ["list-windows", "-t", "jobs", "-F", "#{window_name} #{pane_dead}"],
                         capture_output=True, text=True).stdout
    return {n: "dead" if d == "1" else "alive" for n, _, d in (l.partition(" ") for l in out.splitlines())}


def capture(jid):
    """The job's screen right now, with colors; None when it has no terminal."""
    r = subprocess.run(TMUX + ["capture-pane", "-p", "-e", "-t", f"jobs:={jid}"], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def open_terminal(jid):
    """Put the user in the job's real terminal until they detach (ctrl-b d)."""
    subprocess.run(TMUX + ["select-window", "-t", f"jobs:={jid}"], capture_output=True)
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    return subprocess.call(TMUX + ["attach", "-t", "jobs"], env=env)


def ensure_window():
    """One global `job top` window, opened when a job starts and none is open."""
    if os.environ.get("JOB_NO_WINDOW") or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                if b"skills/job/top.py" in open(f"/proc/{pid}/cmdline", "rb").read():
                    return
            except OSError:
                pass
    if shutil.which("gnome-terminal"):
        subprocess.Popen(["gnome-terminal", "--title=jobs", "--geometry=112x30", "--", sys.executable, "-I", SELF, "top"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def cmd_top(a):
    uv = shutil.which("uv") or os.path.expanduser("~/.local/bin/uv")
    if not os.path.exists(uv):
        sys.exit("job top: needs uv (https://docs.astral.sh/uv/)")
    code = subprocess.run([uv, "run", "--quiet", "--script", os.path.join(HERE, "top.py")]).returncode
    if code not in (0, 130):                 # Textual prints the traceback; keep the window open so it is seen
        print(f"\njob top crashed (exit {code}). Press Enter to close.")
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            pass
    return code


# ------------------------------------------------------------------ Claude Code hooks
SKIP = re.compile(r"^\s*(sleep|tail|watch|until|while|wait|job|" + re.escape(os.path.expanduser("~/.local/bin/job")) + r"|"
                  + re.escape(SELF) + r")\b")
LONG = re.compile(r"(^|[;&|(]\s*)(sudo\s+(-\S+\s+)*|env\s+(\w+=\S*\s+)*|time\s+|nice\s+)?("
                  r"uv (pip install|sync|add|tool install)|pip3? install|python3? -m pip install|(npm|pnpm) (i|install|ci)\b"
                  r"|apt(-get)? (install|upgrade|full-upgrade|dist-upgrade)|cargo (build|install)|make\b|cmake --build"
                  r"|ninja\b|go build|docker (build|pull)|aria2c|wget|curl\s.*-[oO]|hf download|huggingface-cli download"
                  r"|git clone|rsync|yt-dlp|ollama pull|accelerate launch|torchrun|python3? \S*train\S*\.py)")
BIG_DOWNLOAD = re.compile(r"(^|[;&|(]\s*|\bsudo\s+)(aria2c|wget|curl\s.*-[oO]|hf download|huggingface-cli download)\b")


def hook_pre(data):
    """PreToolUse(Bash): background commands, and foreground ones that are known to take long, become jobs."""
    ti = data.get("tool_input") or {}
    cmd = ti.get("command") or ""
    if data.get("tool_name") != "Bash" or not cmd.strip() or SKIP.search(cmd):
        return
    hint = " Large downloads: prefer `job get URL -d DIR` (shared aria2 queue, exact progress, resumes, no duplicates)." \
        if BIG_DOWNLOAD.search(re.sub(r"'[^']*'|\"[^\"]*\"", "''", cmd)) else ""
    background = ti.get("run_in_background")
    bare = re.sub(r"'[^']*'|\"[^\"]*\"", "''", cmd)          # quoted text is data, not commands
    if not background and not LONG.search(bare):
        if hint:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": hint.strip()}}))
        return
    desc = (ti.get("description") or "").strip()
    name = desc[:28] if desc else auto_name(cmd)
    jid = new_id(name, auto_name(cmd))
    shell = os.environ.get("SHELL") or "/bin/bash"
    new = dict(ti, command=f"{shlex.quote(SELF)} run --id {jid} --name {shlex.quote(name)} "
                            f"--session {(data.get('session_id') or '')[:8]} -- {shlex.quote(shell)} -c {shlex.quote(cmd)}")
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "updatedInput": new,
        "additionalContext": f"Runs as job {jid} (tmux window + scope job-{jid}); the user sees it in `job top`, and it "
                             f"survives this session{'' if background else ' and a Bash timeout (only the output follower dies)'}. "
                             f"`job ls`, `job log {jid}`, `job send {jid} y` (answer a prompt), `job stop {jid}`.{hint}"}}))


def context_lines(only_active=False):
    now = time.time()
    lines = []
    for j in snapshot(now=now):
        live = j["state"] in ("running", "paused", "queued")
        if live or (not only_active and j["ended"] and now - j["ended"] < 900):
            lines.append(f"{one_line(j, now)} [{j['id']}]")
    return lines[:8]


def hook_session(data):
    lines = context_lines(only_active=True)
    if lines:
        print("Jobs still running (`job ls` for detail):\n" + "\n".join("- " + l for l in lines))


def hook_prompt(data):
    lines = context_lines()
    if lines:
        print("Live job status: " + " · ".join(lines))


def cmd_hook(a):
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = {}
    try:
        {"pre": hook_pre, "session": hook_session, "prompt": hook_prompt}[a.event](data)
    except Exception as e:                       # a broken hook must never block Claude
        print(f"job hook {a.event}: {type(e).__name__}: {e}", file=sys.stderr)
    return 0


def status_line():
    """One colored line for the Claude Code status line; '' when nothing is going on."""
    now = time.time()
    color = {"running": "38;2;203;166;247", "queued": "90", "paused": "38;2;249;226;175", "done": "38;2;166;227;161",
             "failed": "38;2;243;139;168", "lost": "38;2;243;139;168", "stopped": "90"}
    parts = []
    for j in snapshot(now=now):
        if j["state"] in ("running", "paused", "queued") or (j["ended"] and now - j["ended"] < 600):
            c = color["failed"] if j["stalled"] else color[j["state"]]
            parts.append(f"\033[{c}m{one_line(j, now)}\033[0m")
    return "\033[90m · \033[0m".join(parts[:4])


def main():
    ap = argparse.ArgumentParser(prog="job", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="sub", required=True)
    r = sub.add_parser("run")
    r.add_argument("-n", "--name")
    r.add_argument("-d", "--detach", action="store_true")
    r.add_argument("--no-window", action="store_true")
    r.add_argument("--id", help=argparse.SUPPRESS)
    r.add_argument("--session", help=argparse.SUPPRESS)
    r.add_argument("cmd", nargs=argparse.REMAINDER)
    g = sub.add_parser("get")
    g.add_argument("urls", nargs="+")
    g.add_argument("-d", "--dir")
    g.add_argument("-o", "--out")
    g.add_argument("-n", "--name")
    g.add_argument("--header", action="append")
    g.add_argument("--detach", action="store_true")
    g.add_argument("--no-window", action="store_true")
    g.add_argument("--session", help=argparse.SUPPRESS)
    sub.add_parser("_exec").add_argument("id")
    sub.add_parser("_aria2d").add_argument("binary")
    sub.add_parser("ls").add_argument("--json", action="store_true")
    sub.add_parser("top")
    lg = sub.add_parser("log")
    lg.add_argument("id")
    lg.add_argument("-n", type=int, default=40)
    lg.add_argument("-f", "--follow", action="store_true")
    w = sub.add_parser("wait")
    w.add_argument("id")
    w.add_argument("--timeout", type=float)
    sub.add_parser("attach").add_argument("id")
    for verb in ("stop", "pause", "resume"):
        sub.add_parser(verb).add_argument("id")
    sub.add_parser("hook").add_argument("event", choices=["pre", "session", "prompt"])
    rr = sub.add_parser("rerun")
    rr.add_argument("id")
    rr.add_argument("-d", "--detach", action="store_true")
    rr.add_argument("cmd", nargs=argparse.REMAINDER)
    sd = sub.add_parser("send")
    sd.add_argument("id")
    sd.add_argument("text", nargs="*")
    sd.add_argument("--raw", action="store_true", help="no Enter; backslash escapes allowed, e.g. '\\x03' for Ctrl-C")
    a = ap.parse_args()
    os.makedirs(STATE, exist_ok=True)
    handler = {"run": cmd_run, "get": cmd_get, "_exec": cmd_exec, "_aria2d": cmd_aria2d, "ls": cmd_ls, "top": cmd_top,
               "log": cmd_log, "wait": cmd_wait,
               "attach": lambda a: open_terminal(resolve(a.id)) if sys.stdout.isatty() else attach(resolve(a.id)),
               "stop": lambda a: control(resolve(a.id), "stop"), "pause": lambda a: control(resolve(a.id), "pause"),
               "resume": lambda a: control(resolve(a.id), "resume"), "hook": cmd_hook, "send": cmd_send, "rerun": cmd_rerun}[a.sub]
    sys.exit(handler(a) or 0)


if __name__ == "__main__":
    main()
