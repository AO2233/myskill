"""Everything platform-specific: tmux, systemd, /proc, ss. The one seam for a macOS / Windows port (TODO.md).

Two modes for running and controlling commands:
  systemd  each job runs in its own scope job-<id>.scope (pause = cgroup freezer, stop = stop the unit);
  plain    JOB_NO_SYSTEMD=1, or no user systemd: the job's process group (the pane's) gets the signals.
"""
import functools
import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import time

import jobcore as core

SOCKET = os.environ.get("JOB_TMUX_SOCKET", "job")
SESSION = "jobs"
TMUX_CONF = """set -g exit-empty off
set -g remain-on-exit on
set -g history-limit 50000
set -g default-size 160x50
set -g window-size latest
set -g automatic-rename off
set -g allow-rename off
set -g mouse on
set -g status-style bg=default,fg=colour245
set -g status-left "#[fg=colour183,bold] #{?@job_name,#{@job_name},#W} #[default]"
set -g status-left-length 50
set -g window-status-format ""
set -g window-status-current-format ""
set -g status-right "ctrl-b d  back "
"""
DAEMON_ENV = ("JOB_HOME", "JOB_TMUX_SOCKET", "JOB_NO_SYSTEMD", "JOB_STALL", "JOB_POLL", "JOB_DAEMON_IDLE", "JOB_NOTIFY_LOG",
              "DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "PATH")


# ------------------------------------------------------------------ mode
@functools.lru_cache(None)
def systemd():
    if os.environ.get("JOB_NO_SYSTEMD") == "1" or not shutil.which("systemd-run"):
        return False
    r = subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True)
    return r.stdout.strip() in ("running", "degraded")


def suffix():
    """Unit names are shared by the whole user session: a JOB_HOME other than the default gets its own."""
    default = os.path.abspath(os.path.expanduser("~/.job"))
    return "" if core.HOME == default else "-" + hashlib.sha1(core.HOME.encode()).hexdigest()[:8]


# ------------------------------------------------------------------ tmux
def tmux(*args, check=True):
    try:
        r = subprocess.run(["tmux", "-L", SOCKET, *args], capture_output=True, text=True, errors="replace")
    except FileNotFoundError:
        raise core.JobError("tmux not found; install it first") from None
    if check and r.returncode:
        raise core.JobError(f"tmux {args[0]}: {r.stderr.strip()}")
    return r


def ensure_tmux():
    """The one tmux server all job terminals live in. Under systemd it is a unit, so no terminal owns it."""
    if tmux("has-session", "-t", "=" + SESSION, check=False).returncode == 0:
        return
    os.makedirs(core.RUN, exist_ok=True)
    conf = os.path.join(core.RUN, "tmux.conf")
    with open(conf, "w") as f:
        f.write(TMUX_CONF)
    if systemd() and tmux("list-sessions", check=False).returncode:
        unit = f"jobd-tmux{suffix()}"
        subprocess.run(["systemctl", "--user", "reset-failed", unit], capture_output=True)
        subprocess.run(["systemd-run", "--user", "--quiet", "--collect", "--slice=jobs.slice", f"--unit={unit}",
                        "--description=job terminals (tmux)", "tmux", "-L", SOCKET, "-f", conf, "-D"], capture_output=True)
        for _ in range(50):                        # until the server answers ("no sessions" is an answer)
            err = tmux("list-sessions", check=False).stderr
            if "no server" not in err and "error connecting" not in err:
                break
            time.sleep(0.1)
    r = tmux("-f", conf, "new-session", "-d", "-s", SESSION, "-n", "home", "tail -f /dev/null", check=False)
    if r.returncode and "duplicate" not in r.stderr:
        raise core.JobError(f"cannot start tmux: {r.stderr.strip()}")


def start_window(jid, name, cwd, argv):
    """A new window running argv; returns its pane id."""
    ensure_tmux()
    # the server's environment is whatever it started with (under systemd: almost nothing); say what job-exec needs
    env = [f"-e{k}={v}" for k, v in os.environ.items() if k.startswith("JOB_")]
    env += [f"-eJOB_HOME={core.HOME}", f"-eJOB_TMUX_SOCKET={SOCKET}"]
    r = tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", SESSION + ":", "-n", jid, "-c", cwd, *env, *argv)
    pane = r.stdout.strip()
    tmux("set-option", "-w", "-t", pane, "@job_name", name, check=False)
    return pane


def pane_state(pane):
    """'alive', 'dead' (command ended, pane kept) or None (pane gone)."""
    if not pane:
        return None
    r = tmux("list-panes", "-t", pane, "-F", "#{pane_id} #{pane_dead}", check=False)
    for line in r.stdout.splitlines():
        pid, dead = line.split()
        if pid == pane:
            return "dead" if dead == "1" else "alive"
    return None


def window_exists(jid):
    r = tmux("list-windows", "-t", "=" + SESSION, "-F", "#{window_name}", check=False)
    return jid in r.stdout.split()


def send_keys(pane, text, enter=True):
    if pane_state(pane) != "alive":
        raise core.JobError("the job's terminal is not running")
    tmux("send-keys", "-t", pane, "-l", text)
    if enter:
        tmux("send-keys", "-t", pane, "Enter")


def send_raw(pane, keys):
    if pane_state(pane) != "alive":
        raise core.JobError("the job's terminal is not running")
    tmux("send-keys", "-t", pane, *keys)


def capture(pane, ansi=True):
    if not pane:
        return None
    r = tmux("capture-pane", "-p", *(["-e"] if ansi else []), "-t", pane, check=False)
    return r.stdout if r.returncode == 0 else None


def pipe_to(pane, path):
    tmux("pipe-pane", "-o", "-t", pane, "cat >> " + shlex_quote(path))


def kill_window(jid):
    tmux("kill-window", "-t", f"={SESSION}:={jid}", check=False)


def attach(pane):
    """Put the user in the job's terminal until they detach (ctrl-b d)."""
    tmux("select-window", "-t", pane, check=False)
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    return subprocess.call(["tmux", "-L", SOCKET, "attach-session", "-t", "=" + SESSION], env=env)


def shlex_quote(s):
    import shlex
    return shlex.quote(s)


# ------------------------------------------------------------------ running a command
def unit(jid):
    return f"job-{jid}"


def wrap(jid, name, argv):
    """argv as the job's process: in its own systemd scope when there is systemd."""
    if not systemd():
        return argv
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--slice=jobs.slice",
            f"--unit={unit(jid)}", f"--description={name}", "--", *argv]


def _systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)


def unit_props(jid):
    r = _systemctl("show", unit(jid) + ".scope", "-p", "ActiveState,FreezerState,ControlGroup,CPUUsageNSec")
    return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def pause(j):
    if j["run"].get("unit"):
        r = _systemctl("freeze", j["run"]["unit"] + ".scope")
        if r.returncode:
            raise core.JobError(f"cannot pause: {r.stderr.strip()}")
    else:
        _killpg(j, signal.SIGSTOP)


def resume(j):
    if j["run"].get("unit"):
        r = _systemctl("thaw", j["run"]["unit"] + ".scope")
        if r.returncode:
            raise core.JobError(f"cannot resume: {r.stderr.strip()}")
    else:
        _killpg(j, signal.SIGCONT)


def stop(j, grace=10):
    """SIGTERM, then SIGKILL after `grace` seconds to whatever is left. Done only when the end is recorded and none of
    the job's processes remain: the shell can end first (`exec java … | grep`: bash waits on java, but dies on SIGTERM
    at once) while java still shuts down, or ignores SIGTERM. Returns how it ended, in words."""
    u = j["run"].get("unit")
    if u:
        _systemctl("thaw", u + ".scope")
        _systemctl("kill", "--signal=SIGTERM", u + ".scope")
    else:
        _killpg(j, signal.SIGCONT)
        _killpg(j, signal.SIGTERM)
    if _gone(j, time.time() + grace):
        return "ended on SIGTERM"
    left = _left(j)
    if u:
        _systemctl("kill", "--signal=SIGKILL", u + ".scope")
    else:
        _killpg(j, signal.SIGKILL, keep_exec=True)
    if not _gone(j, time.time() + 5):
        raise core.JobError(f"still running after SIGKILL: pid {' '.join(map(str, _left(j)))}")
    return f"killed by SIGKILL after {grace:g}s" + (f" ({len(left)} process{'es' * (len(left) != 1)})" if left else "")


def _left(j):
    """The job's live processes; job-exec, which records the end, is not one."""
    return [p for p in pids(j) if p != j["run"].get("pid") and (_stat(p) or "Z")[0] != "Z"]


def _gone(j, deadline):
    """Wait until the end is recorded and no process of the job is left; False at the deadline."""
    while True:
        if os.path.exists(os.path.join(j["dir"], "exit.json")) and not _left(j):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.2)


def _killpg(j, sig, keep_exec=False):
    """Signal the job's process group: the pane's, led by job-exec, which ignores TERM/INT/HUP itself."""
    pg = j["run"].get("pgid")
    if not pg:
        raise core.JobError("the job has no process group recorded")
    if keep_exec:                                  # SIGKILL can't be ignored: spare job-exec, it records the end
        for pid in pids(j):
            if pid != j["run"].get("pid"):
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass
        return
    try:
        os.killpg(pg, sig)
    except ProcessLookupError:
        pass


# ------------------------------------------------------------------ readings (for jobd)
def pids(j):
    """Every pid of the job's command (job-exec excluded under systemd, included in plain mode)."""
    run = j.get("run") or {}
    if run.get("unit"):
        cg = unit_props(j["id"]).get("ControlGroup", "")
        try:
            if not cg:
                return []
            with open(f"/sys/fs/cgroup{cg}/cgroup.procs") as f:
                return [int(x) for x in f.read().split()]
        except (OSError, ValueError):
            return []
    pg, out = run.get("pgid"), []
    if not pg:
        return out
    for p in os.listdir("/proc"):
        if p.isdigit():
            st = _stat(int(p))
            if st and st[2] == pg:
                out.append(int(p))
    return out


def _stat(pid):
    """(state, ppid, pgrp, utime+stime ticks) from /proc/<pid>/stat."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            raw = f.read()
    except OSError:
        return None
    rest = raw[raw.rfind(")") + 2:].split()
    return rest[0], int(rest[1]), int(rest[2]), int(rest[11]) + int(rest[12])


def paused(j, ps=None):
    run = j.get("run") or {}
    if run.get("unit"):
        return unit_props(j["id"]).get("FreezerState", "running") not in ("running", "")
    own = [p for p in (ps if ps is not None else pids(j)) if p != run.get("pid")]
    states = [s[0] for s in (_stat(p) for p in own) if s]
    return bool(states) and all(s == "T" for s in states)


def runs(pid, *needles):
    """pid is alive and its command line contains every needle: a recorded pid that the system reused (after a
    reboot, say) is not ours."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read()
    except OSError:
        return False
    return all(n.encode() in cmd for n in needles)


def stdout_holders(pattern):
    """{path: [pid, ...]} of this user's processes whose stdout is a file whose path matches `pattern`."""
    out, rx = {}, re.compile(pattern)
    for p in os.listdir("/proc"):
        if not p.isdigit():
            continue
        try:
            path = os.readlink(f"/proc/{p}/fd/1")
        except OSError:
            continue
        if rx.search(path):
            out.setdefault(path, []).append(int(p))
    return out


def proc_info(pid):
    """{'cmdline': [...], 'cwd', 'pgrp', 'state', 'started'} of a process, or None when it is gone."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
        cwd = os.readlink(f"/proc/{pid}/cwd")
        with open(f"/proc/{pid}/stat") as f:
            raw = f.read()
    except OSError:
        return None
    rest = raw[raw.rfind(")") + 2:].split()
    return {"cmdline": argv, "cwd": cwd, "state": rest[0], "pgrp": int(rest[2]),
            "started": _boot_time() + int(rest[19]) / os.sysconf("SC_CLK_TCK")}


@functools.lru_cache(None)
def _boot_time():
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("btime "):
                return int(line.split()[1])
    return 0


def signal_group(pgrp, sig):
    try:
        os.killpg(pgrp, sig)
    except ProcessLookupError:
        pass


def cpu_seconds(ps):
    hz = os.sysconf("SC_CLK_TCK")
    return sum(s[3] for s in (_stat(p) for p in ps) if s) / hz


def io_bytes(ps):
    total = 0
    for p in ps:
        try:
            with open(f"/proc/{p}/io") as f:
                for line in f:
                    if line.startswith("write_bytes:"):
                        total += int(line.split()[1])
        except (OSError, ValueError):
            pass
    return total


def socket_rx():
    """{pid: bytes received on its TCP sockets}, from ss; {} without ss."""
    if not shutil.which("ss"):
        return {}
    lines = subprocess.run(["ss", "-tinpH"], capture_output=True, text=True).stdout.splitlines()
    res = {}
    for i, line in enumerate(lines[:-1]):
        rx = re.search(r"bytes_received:(\d+)", lines[i + 1])
        if rx:
            for pid in set(re.findall(r"pid=(\d+)", line)):
                res[int(pid)] = res.get(int(pid), 0) + int(rx.group(1))
    return res


# ------------------------------------------------------------------ daemons
def ensure_daemon(name, script):
    """Start the daemon `name` (bin/<script>) unless it runs. It holds core.lock_path(name) while alive."""
    if core.daemon_running(name):
        return
    os.makedirs(core.RUN, exist_ok=True)
    argv = [sys.executable, "-I", script]
    env = {k: os.environ[k] for k in DAEMON_ENV if k in os.environ}
    if systemd():
        u = f"{name}{suffix()}"
        _systemctl("reset-failed", u)
        subprocess.run(["systemd-run", "--user", "--quiet", "--collect", "--slice=jobs.slice", f"--unit={u}",
                        f"--description=job: {name}", *[f"--setenv={k}={v}" for k, v in env.items()], *argv],
                       capture_output=True)
    else:
        log = open(os.path.join(core.RUN, name + ".log"), "ab")
        subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    for _ in range(40):
        if core.daemon_running(name):
            return
        time.sleep(0.05)


def notify(title, body=""):
    """A desktop notification; False when none could be sent. JOB_NOTIFY_LOG=FILE writes them there instead (tests)."""
    if os.environ.get("JOB_NOTIFY_LOG"):
        with open(os.environ["JOB_NOTIFY_LOG"], "a") as f:
            f.write(f"{title}\t{body}\n".replace("\n", " | ", body.count("\n")))
        return True
    if not shutil.which("gdbus"):
        return False
    r = subprocess.run(["gdbus", "call", "--session", "--dest", "org.freedesktop.Notifications",
                        "--object-path", "/org/freedesktop/Notifications", "--method",
                        "org.freedesktop.Notifications.Notify", "job", "0", "", title, body[:300], "[]", "{}", "8000"],
                       capture_output=True, text=True, timeout=5)
    return r.returncode == 0
