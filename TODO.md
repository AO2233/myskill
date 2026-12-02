# TODO: port `job` to macOS and Windows

`skills/job` (job.py + top.py) is Linux-only today: it needs a systemd user session, tmux, `/proc`, `ss`, `ip` and a freedesktop notification daemon.
This file is written for an agent working **on the target machine**. Do the section for the platform you are on; don't touch the other one.

## Ground rules (both platforms)

- **Linux behaviour must not change.** Add a small backend layer (e.g. `if sys.platform == "linux": … elif "darwin": … elif "win32": …`, or a `Backend` class per platform) and route every platform call through it. The Linux path keeps using systemd/tmux exactly as now.
- `job.py` stays **stdlib only** (the status line and hooks import it with `python3 -I`). Optional third-party deps (`psutil`) are allowed only in `top.py`, which already runs via `uv run --script` (add them to its `# /// script` header), or behind `try: import` with a graceful fallback.
- Every hook (`hook pre|session|prompt`) and `status_line()` must **never fail or hang** on an unsupported setup: on error they print nothing. A broken `hook pre` breaks every Bash call in Claude Code.
- Keep the on-disk layout: `~/.local/state/job/<id>/{meta.json,out.log,exit.json,stopping}` (on Windows use `%LOCALAPPDATA%\job` instead), so `snapshot()`, `job ls/log/wait`, the status line and progress parsing work unchanged.
- Update `README.md` (Requirements, install), `skills/job/SKILL.md` (wording that says "systemd"/"tmux" must become platform-neutral or per-platform), and `install.sh` (or add `install.ps1` for Windows).

## Where the Linux-specific code is (`skills/job/job.py` unless noted)

| Function / place | Linux mechanism | What it's for |
|---|---|---|
| `TMUX`, `ensure_tmux()`, `windows()`, `capture()`, `send()`, `open_terminal()`, `attach()`, `cmd_run()` | one tmux server `tmux -L job` run as unit `jobd-tmux`; one window per job; `pipe-pane` writes `out.log` | job terminals, `job send`, `job attach`, `job top` lower panel |
| `cmd_exec()` | `systemd-run --user --scope --unit=job-<id>` | runs the command; writes `exit.json`; calls `notify()` |
| `ensure_aria2()` | `systemd-run --user --unit=jobd-aria2` | starts the `_aria2d` download daemon detached |
| `unit_table()` | `systemctl --user show job-*` (ActiveState, FreezerState, ControlGroup, CPUUsageNSec) | running/paused state + CPU time in `snapshot()` |
| `cgroup_pids()` | `/sys/fs/cgroup/<cg>/cgroup.procs` | all PIDs of a job (for IO/network stall detection) |
| `proc_io()` | `/proc/<pid>/io` write_bytes | stall detection |
| `socket_rx()` | `ss -tinpH` bytes_received | stall detection |
| `control()` | `systemctl --user freeze/thaw/stop` | `job pause/resume/stop` |
| `notify()` | `gdbus` → org.freedesktop.Notifications | done/failed/stalled notifications |
| `ensure_window()` | scans `/proc/*/cmdline`; opens `gnome-terminal` | the one global `job top` window |
| `hook_pre()` | wraps the command as `job run … -- $SHELL -c CMD` | auto-jobs for Bash tool calls |
| `top.py` `Sampler.sample()` | `ip route`, `/proc/net/dev`, `/proc/stat`, `/proc/meminfo` | header CPU/mem/net |
| `install.sh` | symlinks, `~/.local/bin/job`, `.desktop` entry, hooks in `~/.claude/settings.json` | install |

Things that are already portable: progress parsing (`parse_progress`, `aria2_progress`, `aria2c_probe`), the aria2 RPC queue itself (`rpc`, `aria2_table`, `cmd_aria2d`), `snapshot()` bookkeeping, `status_line()`, `context_lines()`.

## macOS

Tools: `brew install tmux aria2 uv`. tmux works the same as on Linux, so **keep tmux for terminals** and replace only systemd/proc pieces.

- [ ] **Process supervision** (`cmd_exec`, `ensure_tmux`, `ensure_aria2`): no systemd. Simplest: start tmux server / aria2 daemon with `subprocess.Popen(..., start_new_session=True)` (survives the Claude session; tmux server already daemonizes itself with no `-D`). In `cmd_exec` run the command directly as a child in its **own process group** (`start_new_session=True`) and record `pgid` in `meta.json` (write it right after spawn). Optional upgrade: `launchd` agents via `launchctl submit`/plists — only if plain detaching proves unreliable.
- [ ] **State** (`unit_table` replacement): running = `os.killpg(pgid, 0)` succeeds and no `exit.json`; paused = a `paused` marker file in the job dir (set by `control`). CPU time: `ps -o time= -g <pgid>` or sum over `ps -A -o pid=,pgid=,time=`.
- [ ] **PIDs of a job** (`cgroup_pids` replacement): `ps -A -o pid=,pgid=` filtered by pgid. Note: a command that calls `setsid` escapes its group — accept that.
- [ ] **Pause/resume/stop** (`control`): `os.killpg(pgid, SIGSTOP/SIGCONT)`; stop = touch `stopping`, `SIGCONT`, `SIGTERM`, then `SIGKILL` after ~10 s.
- [ ] **Stall signals** (`proc_io`, `socket_rx`): no `/proc`. Use `psutil` if available (`Process.io_counters()` is not available on macOS; use `cpu_times()` + log growth + `net_io_counters()` system-wide) or `nettop -P -L 1 -x` per pid for rx bytes. It's acceptable to fall back to log size + CPU time only; keep `STALL` semantics.
- [ ] **Notifications** (`notify`): `osascript -e 'display notification "<body>" with title "<title>"'` (escape quotes). `terminal-notifier` if installed is nicer.
- [ ] **`job top` window** (`ensure_window`): detect an existing one with `pgrep -f skills/job/top.py`; open with `osascript -e 'tell application "Terminal" to do script "<python> -I <job.py> top"'` (or iTerm2 if `TERM_PROGRAM=iTerm.app`). Condition is "GUI session" (`os.environ.get("TERM_PROGRAM")` or not SSH), not `DISPLAY`.
- [ ] **`top.py` header**: CPU/mem via `psutil` (add to the script header deps) or `vm_stat`/`sysctl`; net via `psutil.net_io_counters()` or `netstat -ib`. `nvidia-smi` check already guarded.
- [ ] **Paths**: tmux socket in `ensure_tmux` uses `$TMUX_TMPDIR` or `/tmp/tmux-<uid>` — on macOS default is `$TMPDIR`; ask tmux instead: `tmux -L job display -p '#{socket_path}'` or just rely on `tmux -L job has-session` return code.
- [ ] **install.sh**: skip the `.desktop`/`gnome-terminal` part on Darwin; the requirement check should list `tmux uv aria2c` instead of `systemd-run gdbus gnome-terminal`. `~/.local/bin` may not be on PATH — print a hint.
- [ ] **Acceptance**: on the Mac, `job run -n t -- bash -c 'for i in $(seq 1 30); do echo step $i/30; sleep 1; done'` shows progress in `job ls` and the status line; `job pause t` freezes it (ls shows paused, output stops), `job resume t`, `job stop t` → stopped; `job send`/`job attach` work; `job get <some URL>` downloads via the aria2 queue; a background Bash call in Claude Code becomes a job (check `job ls`) and still returns output/exit code; a notification appears on done/failed; `job top` opens and updates. Linux behaviour unchanged (run the same checks there if possible, or at least `python3 -m py_compile` and read the diff for the linux branch).

## Windows

Two options; pick **A** unless the user says otherwise.

### A. WSL2 (recommended, near zero code)

- [ ] Document in README: enable systemd in WSL (`/etc/wsl.conf` → `[boot]\nsystemd=true`, then `wsl --shutdown`), install `tmux aria2 uv` inside WSL, run Claude Code **inside WSL**; then `install.sh` works as on Linux.
- [ ] `notify()` / `ensure_window()` inside WSL: no freedesktop daemon and no gnome-terminal by default. Add a WSL branch (detect via `"microsoft" in platform.release().lower()` or `WSL_DISTRO_NAME` env): notify through `powershell.exe -NoProfile -Command` with a BurntToast/`New-BurntToastNotification` call, or a plain `[System.Windows.Forms.NotifyIcon]` balloon; open `job top` with `wt.exe -w 0 nt wsl.exe -d $WSL_DISTRO_NAME -- python3 -I <job.py> top` when `wt.exe` exists.
- [ ] Acceptance: same checks as the macOS list, run inside WSL; notification shows on the Windows desktop.

### B. Native Windows (only if asked; large)

Claude Code on Windows runs Bash tool calls through Git Bash, there is no tmux, no POSIX signals for pause.

- [ ] **Terminals**: no tmux. Run the command with output redirected to `out.log` (`subprocess.Popen(..., stdout=log, stderr=STDOUT, creationflags=CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS)`). `job attach` becomes `job log -f`; `job send` writes to the child's stdin pipe kept open by a tiny supervisor process (`python job.py _exec <id>` stays alive as the parent, reads a `stdin.fifo`-equivalent file or a localhost socket). Programs that need a real console (progress bars using `\r`) still work since we only read the log; interactive prompts may not — document it.
- [ ] **Supervision/state**: the `_exec` supervisor writes `pid` to meta; liveness via `psutil.pid_exists` or `OpenProcess`/`GetExitCodeProcess` with `ctypes` (keep stdlib). Use a **Job Object** (`ctypes` → `CreateJobObjectW`, `AssignProcessToJobObject`) so the whole tree can be stopped and its PIDs/CPU/IO queried (`QueryInformationJobObject` → `JOBOBJECT_BASIC_AND_IO_ACCOUNTING_INFORMATION` gives CPU time and IO bytes — this replaces `unit_table`, `cgroup_pids` and `proc_io` in one go).
- [ ] **Pause/resume/stop**: `NtSuspendProcess`/`NtResumeProcess` via `ctypes` on every PID in the job object; stop = `TerminateJobObject`.
- [ ] **Network rx** (`socket_rx`): drop it on Windows (use log growth + CPU + IO only).
- [ ] **aria2 daemon** (`ensure_aria2`): `Popen` with `DETACHED_PROCESS | CREATE_NO_WINDOW`; `aria2c.exe` from scoop/winget.
- [ ] **Notifications**: PowerShell toast (as in A).
- [ ] **`job top`**: Textual works on Windows Terminal; header stats via `psutil`. Open with `wt.exe nt python -I job.py top`. Lower panel = tail of `out.log` instead of `tmux capture-pane`.
- [ ] **Hooks**: `hook_pre` builds `… -- $SHELL -c CMD`; under Git Bash `$SHELL` is bash and `SELF` is a Windows path — quote/convert it (`cygpath -u`) so Git Bash can execute it, and call it as `python <job.py>` (no shebang on Windows). The commands in `settings.json` must use the user's python (e.g. `C:/Users/<user>/my_env/Scripts/python.exe`), not `python3 -I ~/...`.
- [ ] **State dir**: `%LOCALAPPDATA%\job`; no `~/.local/bin` — install a `job.cmd` shim onto PATH.
- [ ] **install.ps1**: symlink or copy skills to `%USERPROFILE%\.claude\skills`, create the shim, merge hooks into `settings.json` (same merge logic as `install.sh`).
- [ ] Acceptance: as for macOS, minus `job attach` (replaced by follow), plus: closing the Claude Code window does not kill running jobs.
