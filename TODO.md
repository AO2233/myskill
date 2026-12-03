# TODO: port `job` to macOS and Windows

`skills/job` is Linux-only today: it needs tmux, a systemd user session (optional: `JOB_NO_SYSTEMD=1` uses process groups), `/proc`, `ss`, `ip` and a freedesktop notification daemon.
This file is written for an agent working **on the target machine**. Do the section for the platform you are on; don't touch the other one.

## Ground rules (both platforms)

- **Linux behaviour must not change.** Every platform call already goes through `skills/job/lib/backend.py`; add the other platform there (a branch on `sys.platform`, or a module per platform behind the same functions). Nothing else should need to know the platform, except `job-top`'s `Host.sample()` (machine readings).
- Everything is **stdlib only** except `bin/job-top`, which runs via `uv run --script` (add dependencies such as `psutil` to its `# /// script` header).
- `job-hook` (all of `pre`, `session`, `prompt`, `statusline`) must **never fail or hang**: it already catches everything and logs to `~/.job/errors.log`. A broken `pre` breaks every Bash call in Claude Code.
- Keep the on-disk layout (`~/.job/projects/<project>/<id>/…`, see `skills/job/DESIGN.md`); on Windows use `%LOCALAPPDATA%\job` through `JOB_HOME`'s default in `lib/jobcore.py`.
- Run the tests (`python3 -m unittest discover -s skills/job/tests`); add a class for the platform like `SystemdTest`.
- Update `README.md` (Requirements, install), `skills/job/SKILL.md` if wording is platform-specific, and `install.sh` (or add `install.ps1`).

## Where the Linux-specific code is (`skills/job/lib/backend.py` unless noted)

| Function | Linux mechanism | What it's for |
|---|---|---|
| `tmux()`, `ensure_tmux()`, `start_window()`, `pane_state()`, `window_exists()`, `send_keys()`, `send_raw()`, `capture()`, `pipe_to()`, `kill_window()`, `attach()` | one tmux server `tmux -L job` (unit `jobd-tmux` under systemd); one window per job; `pipe-pane` writes `out.log` | job terminals, `job send`, `job attach`, `job-top`'s terminal panel |
| `systemd()`, `wrap()`, `unit_props()` | `systemd-run --user --scope --unit=job-<id>`, `systemctl --user show` | each job in its own scope |
| `pause()`, `resume()`, `stop()`, `_killpg()` | cgroup freezer / `systemctl kill`; without systemd: `killpg` SIGSTOP/SIGCONT/SIGTERM/SIGKILL | `job pause/resume/stop` |
| `pids()`, `paused()`, `cpu_seconds()`, `io_bytes()` | `/sys/fs/cgroup/<cg>/cgroup.procs`, `/proc/<pid>/stat`, `/proc/<pid>/io` | activity, for stall detection in `jobd` |
| `socket_rx()` | `ss -tinpH` bytes_received | network activity, for stall detection |
| `ensure_daemon()` | `systemd-run --user` a unit, else a detached process | starts `jobd` and `job-notify` |
| `notify()` | `gdbus` → org.freedesktop.Notifications | desktop notifications |
| `bin/job` `ensure_window()` | `gnome-terminal` or `$JOB_TERMINAL` | opens the `job-top` window |
| `bin/job-exec` | runs in the pane; `os.getpgrp()`, SIGHUP forwarding | the job's process group |
| `bin/job-top` `Host.sample()` | `ip route`, `/proc/net/dev`, `/proc/stat`, `/proc/meminfo`, `nvidia-smi` | bottom bar readings |
| `install.sh` | symlinks, `~/.local/bin/job{,-top}`, `.desktop` entry, hooks in `~/.claude/settings.json` | install |

## macOS

Tools: `brew install tmux uv`. tmux works as on Linux, so **keep tmux for terminals**; replace only systemd and `/proc`.

- [ ] **Supervision**: v2's no-systemd mode is already the macOS plan: jobs run in their pane's process group (`run.json` records `pgid`), daemons are detached processes (`ensure_daemon`), tmux daemonizes itself. Make `backend.systemd()` return False on Darwin and check that everything works.
- [ ] **`pids()`, `_stat()`, `cpu_seconds()`, `paused()`**: no `/proc`. Use `ps -A -o pid=,pgid=,stat=,time=` (one call per tick, parsed) — state `T` means stopped.
- [ ] **`io_bytes()`, `socket_rx()`**: no per-process IO counters without root. Return 0 / `{}`; stall detection then rests on output growth and CPU time, which is acceptable. Optional: `nettop -P -L 1 -x` for rx bytes.
- [ ] **`notify()`**: `osascript -e 'display notification "<body>" with title "<title>"'` (escape quotes); `terminal-notifier` if installed.
- [ ] **`ensure_window()`** (`bin/job`): `osascript -e 'tell application "Terminal" to do script "<job-top path>"'` (iTerm2 if `TERM_PROGRAM=iTerm.app`); condition "GUI session" (not SSH), not `DISPLAY`.
- [ ] **`job-top` `Host.sample()`**: `psutil` (add to the script header) for CPU, memory, network.
- [ ] **install.sh**: skip the `.desktop` part on Darwin; check for `tmux uv`; hint if `~/.local/bin` is not on PATH.
- [ ] **Acceptance**: the test suite passes (the plain-mode classes); `job run t -- 'for i in $(seq 1 30); do echo step $i/30; sleep 1; done'` shows progress in `job ls`; `job pause t` freezes it, `job resume t`, `job stop t`; `job send`/`job attach` work; a background Bash call in Claude Code becomes a job and still returns output and status; notifications appear; `job-top` opens and updates.

## Windows

Two options; pick **A** unless the user says otherwise.

### A. WSL2 (recommended, near zero code)

- [ ] Document in README: enable systemd in WSL (`/etc/wsl.conf` → `[boot]\nsystemd=true`, then `wsl --shutdown`), install `tmux uv` inside WSL, run Claude Code **inside WSL**; then `install.sh` works as on Linux.
- [ ] `notify()` and `ensure_window()` inside WSL: add a WSL branch (`WSL_DISTRO_NAME` in the environment): notify through `powershell.exe -NoProfile -Command` (a BurntToast toast or a `NotifyIcon` balloon); open `job-top` with `wt.exe -w 0 nt wsl.exe -d $WSL_DISTRO_NAME -- <job-top path>`.
- [ ] Acceptance: the test suite and the macOS checks, inside WSL; notifications show on the Windows desktop.

### B. Native Windows (only if asked; large)

No tmux and no POSIX signals; Claude Code runs Bash tool calls through Git Bash.

- [ ] **Terminals**: `job-exec` becomes a supervisor that runs the command with output to `out.log` and keeps its stdin (a localhost socket or a file it polls) for `job send`. `job attach` becomes `job log -f`. Programs that need a console for prompts may not work: document it.
- [ ] **Supervision and readings**: a Job Object per job (`ctypes`: `CreateJobObjectW`, `AssignProcessToJobObject`; `QueryInformationJobObject` with `JOBOBJECT_BASIC_AND_IO_ACCOUNTING_INFORMATION` gives CPU and IO bytes, replacing `pids`, `cpu_seconds`, `io_bytes`). Pause/resume: `NtSuspendProcess`/`NtResumeProcess` on its processes; stop: `TerminateJobObject`. `socket_rx()` returns `{}`.
- [ ] **Daemons**: `ensure_daemon()` with `Popen(..., creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW)`; the lock files work as they are (use `msvcrt.locking` instead of `fcntl`).
- [ ] **Notifications**: PowerShell toast (as in A). **job-top**: Windows Terminal; readings via `psutil`; the terminal panel shows the tail of `out.log`.
- [ ] **Hooks**: `job-hook pre` rewrites to `<job path> run -f …`; under Git Bash that path must be a POSIX path (`cygpath -u`) run through the user's python; the commands in `settings.json` must name that python, not `python3 -I ~/...`.
- [ ] **Paths and install**: `JOB_HOME` default `%LOCALAPPDATA%\job`; a `job.cmd` shim on PATH; `install.ps1` doing what `install.sh` does.
- [ ] Acceptance: as for macOS, minus `job attach`, plus: closing the Claude Code window does not end running jobs.
