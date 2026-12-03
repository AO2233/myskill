# myskill

Claude Code skills I use.

| Skill | What it does |
|---|---|
| [`job`](skills/job) | Long-running commands in tmux terminals you and Claude share: Claude is woken when one ends, asks or stalls; progress for any tool; conditions and dependencies you can see and edit |

## Install

```bash
git clone https://github.com/AO2233/myskill ~/Project/myskill
~/Project/myskill/install.sh            # re-run any time; --uninstall to undo
```

`install.sh`:

- links each `skills/<name>` to `~/.claude/skills/<name>`;
- links `~/.local/bin/job` and `~/.local/bin/job-top`;
- adds three hooks to `~/.claude/settings.json` and leaves your other settings alone.

Start a new Claude Code session afterwards.

---

## job

Claude often starts work that takes minutes or hours: training, builds, installs, downloads, servers. As plain background shells they are invisible to you, die with the session, and Claude learns about their end only if its harness happens to tell it. `job` runs each one in a real terminal (a tmux window) that you and Claude share, and gives Claude one command, `job wait`, that wakes it when the job needs it.

```
╭─ jobs ─────────────────────────────────────────────────────────────────────────────────────────╮
│    NAME            PROGRESS                                          RATE    ETA    AGE  PROJECT │
│ ●  train-lora      ━━━━━━            32%  190/600 steps            2.0/s  3m25s  1m34s  lora    │
│ ○  └ eval          queued                 after train-lora:ok                    1m30s  lora    │
│ ●  model-dl        ━━━━━━━━━━━━━━━━━━ 95%  499.0 MB / 522.7 MB   8.6 MB/s    2s  1m34s  models  │
│ ?  apt-upgrade     needs input            enter to answer                         3m2s  ~       │
│ ✗  unit-tests      exit 1                 FAILED tests/test_io.py::test_roundtrip 1m28s  app     │
╰──────────────────────────────────────────────────────── 2 running · 1 queued · 1 asking · 1 failed ─╯
╭─ train-lora ─────────────────────────────────────────────────────────────────────────────────────╮
│ Epoch 2/3:  32%|██████      | 192/600 [03:12<06:48, 2.0it/s, loss=0.342]                        │
╰───────────────────────── enter  open terminal  ·  uv run train.py · ~/Project/lora ──────────────╯
│ loss      █▇▆▅▄▄▃▃▂▂▂▁ 0.342                                                                       │
│ watch     nan: -m 'nan|Traceback' → notify (user)                                                  │
│ 14:02:11 agent  started                                                                            │
```

### For Claude

Four commands; `SKILL.md` has the details.

```bash
job run NAME [--] CMD...            # start in this directory; returns at once
job wait NAME [-m RE] [-i S] [-t S] # block until it ends, asks for input, stalls, or prints RE
job ls                              # this project's jobs
job log NAME [-n N]                 # output numbered like cat -n
```

`job wait` exits with the command's own status when it ended, 124 when a time limit passed or the job asks or stalled, 125 when the job is gone, 126 when you acted on it; the first line of its report says which.

### What happens automatically

| Where | What you get |
|---|---|
| Claude's Bash | Every `run_in_background` command, and every foreground command known to take long (installs, builds, downloads, `git clone`, training), becomes `job run -f`. Its description becomes the job name. Claude still gets the output and exit status; a Bash timeout only stops following. `JOB_NO_WRAP=1` turns this off. |
| Claude's context | A new or compacted session gets the jobs still running in its project. Each prompt gets one line, only when something changed: jobs that ended, ask or stalled, and what *you* did to them. |
| `job top` | Opens by itself when a job starts and none is open. Or run `job top` (same as `job-top`), or search **jobs** in the app launcher. It also lists Claude Code's own commands that are not jobs (see below). |
| Notifications | When a job is done, failed (with the error line), asks for input, stalls, is lost, or a watch with action `notify` fires. |

### You and Claude, both ways

Everything either of you does is an event in the project's `events` file, with who did it. When you pause, stop or type into a job, or edit the condition Claude's `job wait` is waiting on, that `job wait` returns at once (status 126) and says what you did. In `job top` you see Claude's actions next to the job.

### Progress, the same way for every tool

No tool gets special code. Progress is a series of samples `(done, total, unit)`; the fraction, rate, ETA and stall detection follow from them the same way for every job. Samples come from, in order:

1. **What the program says**: `::job progress 3 10 files`, `::job metric loss 0.31`, `::job phase eval`, `::job eta 5m` lines in its output (`job help report`). Scripts Claude writes can print these.
2. **Ordinary output**: `42%`, `400MiB/1.0GiB`, `step 192/600`, `ETA 3:12`, which covers tqdm, aria2, curl, wget, pip, cargo, most build tools.
3. **A probe**: any program that reads the output and prints `::job` lines (`job help probe`).

A download is an ordinary job: `job run dl -- aria2c -c -x16 URL`.

### Watches and dependencies

```bash
job watch add train nan -m 'nan|Traceback'              # notify when it shows up
job watch add train guard -m 'loss=nan' --action stop   # or stop the job
job watch ls train                                      # including Claude's `job wait` conditions
job watch edit train guard -m 'nan'                     # or in $EDITOR without options; `e` in job top
job run --after train:ok eval -- uv run eval.py         # queued; :fail, :any, or train@WATCH
```

### job top

| Key | Action |
|---|---|
| `↑` `↓` / `j` `k` | select a job |
| `Enter` | open the job's terminal (answer a prompt, type a password, Ctrl-C); `Ctrl-b d` comes back |
| `p` / `x x` / `r` / `c` | pause or resume / stop / rerun / cancel a queued job |
| `e` | edit the selected job's watch |
| `q` | quit |

Rows marked **claude ◆** are Claude Code's own commands, foreground or background, that did not become jobs (short
commands, ones moved to the background with ctrl+b, `sleep …` loops). They show once they have run 3 seconds, with the
output and progress read from the file Claude Code writes, and stay 10 minutes after they end. They are read-only:
`p` pauses or resumes and `x x` stops their process group, but they have no terminal to type into and their exit status
is Claude Code's. Only jobs, which run in tmux, take input.

### Status line

`job-hook statusline` prints one colored line (or nothing). In your status line script:

```python
import subprocess, os
line = subprocess.run(["python3", "-I", os.path.expanduser("~/.claude/skills/job/bin/job-hook"), "statusline"],
                      capture_output=True, text=True, timeout=3).stdout.strip()
```

Set `"refreshInterval": 10` on `statusLine` in `settings.json` so it keeps moving while Claude is idle.

### How it is built

Small programs, one job each, sharing files rather than state in memory; each file has exactly one writer ([DESIGN.md](skills/job/DESIGN.md)).

| Program | Does |
|---|---|
| `job` | the command line, for you and Claude |
| `job-exec` | runs in the job's terminal: the command in its own systemd scope, output to `out.log`, the end to `exit.json` |
| `jobd` | works out progress, asking, stalled, evaluates watches, starts queued jobs; the only writer of `status.json` |
| `job-notify` | desktop notifications from the events |
| `job-hook` | the Claude Code hooks and the status line |
| `job-top` | the live view (`job top` runs it); every action on a job in it is a `job` command. A separate program only because it needs Textual, run through `uv` |

`jobd` and `job-notify` start when needed and exit after 10 minutes with nothing to do, or when their code changes (an upgrade). Files live in `~/.job/projects/<project path with / as ->/`: `events`, and per job `meta.json`, `out.log`, `run.json`, `exit.json`, `status.json`, `watch/`. Ended jobs are listed for a day and deleted after a week. Errors caught by hooks and daemons go to `~/.job/errors.log`, and `job ls`, `job top` and the status line point at it.

Tests: `python3 -m unittest discover -s skills/job/tests` (about 90 s; private `JOB_HOME` and tmux server, your jobs are not touched).

### Requirements

- Linux, Python ≥ 3.11, tmux ≥ 3.2. A systemd user session for scopes (pause with the cgroup freezer); without one (`JOB_NO_SYSTEMD=1`) jobs run in their terminal's process group.
- [`uv`](https://docs.astral.sh/uv/), for `job top`
- `gnome-terminal` (or `JOB_TERMINAL="kitty --"` etc.) to open the window automatically
- `gdbus`, for notifications
- macOS / Windows: not yet, see [TODO.md](TODO.md)

### Good to know

- Jobs end when you log out. `loginctl enable-linger` keeps them.
- The job's terminal has the environment of whoever started it; pagers are off (`PAGER=cat`).
- Jobs live on their own tmux socket: `tmux -L job attach` shows them all.
- Settings: `JOB_STALL` (seconds without any activity before "stalled", default 180), `JOB_NO_WINDOW=1`, `JOB_TERMINAL`, `JOB_HOME` (default `~/.job`).
