# myskill

English · [中文](README.zh-CN.md)

Claude Code skills I use.

| Skill | What it does |
|---|---|
| [`job`](skills/job) | Long-running commands that you and Claude can both see and control, and that wake Claude when they need it |
| [`shot`](skills/shot) | Lets Claude see the Wayland desktop: a screenshot as a file it can read, scaled or cropped |
| [`cc-peers`](hooks/cc-peers) (hook) | Tells Claude when another live session is working on the same repo or holds a GPU |

## Install

```bash
git clone https://github.com/AO2233/myskill ~/Project/myskill
~/Project/myskill/install.sh            # re-run any time; --uninstall to undo
```

`install.sh` links each `skills/<name>` to `~/.claude/skills/<name>`, links `job`, `job-top`, `shot` and `cc-peers`
into `~/.local/bin`, and adds the job and cc-peers hooks to `~/.claude/settings.json` (your other settings are kept).
Start a new Claude Code session afterwards.

---

## job

### What it is for

Claude often starts things that take minutes or hours: training, builds, installs, downloads, test suites, servers.
Run the ordinary way, they have three problems:

1. **You can't see them.** A background shell has no window; you don't know what it is doing or how far it got.
2. **You can't step in.** When it asks `Proceed? [y/N]` or wants a password, nobody can answer, and it just hangs.
3. **Claude doesn't know when to look.** It either waits blindly, polls, or forgets about it. When the command
   fails or gets stuck, Claude finds out late or never.

`job` fixes all three. Each long command runs as a **job** in its own real terminal (a tmux window):

- **You** watch every job live in one window, `job top`: progress bar, speed, ETA, the terminal itself. You can
  open the terminal and type, pause, stop or rerun.
- **Claude** starts jobs and runs `job wait`, which wakes it only when the job needs attention: it ended, it is
  asking for input, it stalled, or a line it was looking for appeared.
- **Both of you** see what the other did: if you stop a job Claude is waiting on, Claude is told at once.

Jobs outlive the Claude session: close Claude, come back tomorrow, they are still there.

### What it looks like

You ask Claude to fine-tune a model and evaluate it afterwards. Claude runs:

```bash
job run train -- uv run train.py --epochs 3
job run eval --after train:ok -- uv run eval.py    # queued: starts only if train succeeds
job wait train                                     # in the background; Claude is free meanwhile
```

Run `job top` (or search **jobs** in the app launcher) to watch them:

```
╭─ jobs ─────────────────────────────────────────────────────────────────────────────────────────╮
│    NAME            PROGRESS                                          RATE    ETA    AGE  PROJECT │
│ ●  train           ━━━━━━            32%  190/600 steps            2.0/s  3m25s  1m34s  lora    │
│ ○  └ eval          queued                 after train:ok                         1m30s  lora    │
│ ●  model-dl        ━━━━━━━━━━━━━━━━━━ 95%  499.0 MB / 522.7 MB   8.6 MB/s    2s  1m34s  models  │
│ ?  apt-upgrade     needs input            enter to answer                         3m2s  ~       │
│ ✗  unit-tests      exit 1                 FAILED tests/test_io.py::test_roundtrip 1m28s  app     │
│ ◆  claude pytest   running                collected 212 items                      12s  app     │
╰──────────────────────────────────────────────────── 2 running · 1 queued · 1 asking · 1 failed ─╯
╭─ train ──────────────────────────────────────────────────────────────────────────────────────────╮
│ Epoch 2/3:  32%|██████      | 192/600 [03:12<06:48, 2.0it/s, loss=0.342]                        │
╰───────────────────────── enter  open terminal  ·  uv run train.py · ~/Project/lora ──────────────╯
│ loss      █▇▆▅▄▄▃▃▂▂▂▁ 0.342                                                                       │
│ 14:02:11 agent  started                                                                            │
```

Then one of these happens:

- **Training finishes.** `job wait` returns with the exit status and the last lines of output. `eval` starts by
  itself. You get a desktop notification. Claude reads the result and carries on.
- **Training crashes.** Same, but the report and notification point at the error line. `eval` is cancelled.
- **It asks a question** (`Overwrite checkpoint? [y/N]`). `job wait` returns and says so. Claude answers with
  `job send train y`, or, for a password, asks you to answer in the job's terminal (`job attach train`, or select
  it in `job top` and press Enter) and waits with `job wait train --past`, which wakes it when the job ends or asks
  something new, not again for the question you are answering.
- **It hangs** (no output, CPU, disk or network for 3 minutes). `job wait` returns "stalled"; Claude looks at the
  log and decides what to do.
- **You step in** and stop it in `job top`. Claude's `job wait` returns at once: "the user stopped it".

### Who does what

| | |
|---|---|
| **You** | Watch in `job top` (run `job top`, or **jobs** in the app launcher). Enter a job's terminal to type, `p` pause, `x x` stop, `r` rerun. Get desktop notifications. |
| **Claude** | Four commands: `job run`, `job wait`, `job ls`, `job log` (below). The skill's `SKILL.md` tells it when and how. |
| **Automatic** | Claude's background Bash commands, and foreground ones known to take long (installs, builds, downloads, `git clone`, training), become jobs even if Claude forgets to use `job`. Each new prompt tells Claude what changed with its jobs since its last turn. |

### Commands

For Claude (and you):

```bash
job run NAME [--] CMD...            # start in this directory; returns at once (-f: follow the output)
job wait NAME [-m RE] [-i S] [-t S] # block until it ends, asks for input, stalls, or prints RE (--past: beyond the current ask or stall)
job ls                              # this project's jobs (--all: every project)
job log NAME [-n N]                 # output numbered like cat -n
```

`job wait` exits with the command's own status when it ended, 124 when a time limit passed or the job asks or
stalled (124, as `timeout(1)` uses), 125 when the job is gone, 126 when you acted on it. The first line of its
report says which; with `--json`, the field `why` says it in one word.

More:

```bash
job send NAME y                     # type into the terminal (+ Enter); --keys C-c for keys
job stop|pause|resume|rerun NAME
job attach NAME                     # open its terminal here (ctrl-b d to leave)
job rm NAME... | --ended [--older-than DAYS]   # delete ended jobs; nothing else ever deletes them
job top                             # the live view
job help [wait|watch|after|report|probe|files]
```

NAME is a job's name, its id, or a unique id prefix. Commands that change a job (stop, send, pause, …) take names
of the current project only; give the id for a job of another project.

### Progress, the same way for every tool

No tool gets special code. Progress is a series of samples `(done, total, unit)`; the fraction, rate, ETA and stall
detection follow from them the same way for every job. Samples come from, in order:

1. **What the program says**: `::job progress 3 10 files`, `::job metric loss 0.31`, `::job phase eval`,
   `::job eta 5m` lines in its output (`job help report`). Scripts Claude writes can print these.
2. **Ordinary output**: `42%`, `400MiB/1.2GiB`, `step 192/600`, `ETA 3:12`. This covers tqdm, aria2c, curl, wget,
   pip, cargo and most build tools.
3. **A probe**: any program that reads the output and prints `::job` lines (`job help probe`).

A download is an ordinary job: `job run dl -- aria2c -c -x16 URL` shows size, speed and ETA; `x x` then `r` resumes
it (with `-c`).

### Watches and dependencies

A watch is a condition on a job's output, visible and editable by both of you. A dependency starts a job when
another one ends.

```bash
job watch add train nan -m 'nan|Traceback'              # notify when it shows up
job watch add train guard -m 'loss=nan' --action stop   # or stop the job
job watch ls train                                      # including Claude's `job wait` conditions
job watch edit train guard -m 'nan'                     # or in $EDITOR without options; `e` in job top
job run eval --after train:ok -- uv run eval.py         # queued; :fail, :any, or train@WATCH
```

### job top

| Key | Action |
|---|---|
| `↑` `↓` / `j` `k` | select a job |
| `Enter` | open the job's terminal (answer a prompt, type a password, Ctrl-C); `Ctrl-b d` comes back |
| `p` / `x x` / `r` / `c` | pause or resume / stop / rerun / cancel a queued job |
| `d d` | delete an ended job (its files and log) |
| `e` | edit the selected job's watch |
| `f` | hide or show the **claude** rows (remembered) |
| `q` | quit |

Rows marked **◆ claude** are Claude Code's own commands, foreground or background, that did not become jobs (short
commands, ones moved to the background with ctrl+b, `sleep …` loops). They show once they have run 3 seconds, with
their output and progress, and stay 10 minutes after they end. They are read-only: `p` and `x x` pause and stop
them, but they have no terminal to type into. Only jobs, which run in tmux, take input.

### Status line

`job-hook statusline` prints one colored line of live and just-ended jobs (or nothing). In your status line script:

```python
import subprocess, os
line = subprocess.run(["python3", "-I", os.path.expanduser("~/.claude/skills/job/bin/job-hook"), "statusline"],
                      capture_output=True, text=True, timeout=3).stdout.strip()
```

Set `"refreshInterval": 10` on `statusLine` in `settings.json` so it keeps moving while Claude is idle.

### How it is built

Small programs, one task each, sharing files rather than state in memory; each file has exactly one writer
([DESIGN.md](skills/job/DESIGN.md)). You only ever type `job`; the rest run by themselves.

| Program | Does |
|---|---|
| `job` | the command line, for you and Claude |
| `job-exec` | runs in the job's terminal: the command in its own systemd scope, output to `out.log`, the end to `exit.json` |
| `jobd` | works out progress, asking, stalled; evaluates watches; starts queued jobs; the only writer of `status.json` |
| `job-notify` | desktop notifications from the events |
| `job-hook` | the Claude Code hooks and the status line |
| `job-top` | the live view (`job top` runs it); a separate program only because it needs Textual, run through `uv` |

`jobd` and `job-notify` start when needed and exit after 10 minutes with nothing to do, or when their code changes.
Files live in `~/.job/projects/<project path with / as ->/`: `events`, and per job `meta.json`, `out.log`,
`run.json`, `exit.json`, `status.json`, `watch/`. Every job is kept, with its full log, until you delete it
(`job rm`, or `d d` in `job top`); nothing deletes jobs by itself. An ended job's terminal closes after a day, which
loses nothing: `out.log` has everything it showed. Errors
caught by hooks and daemons go to `~/.job/errors.log`; `job ls`, `job top` and the status line point at it.

Tests: `python3 -m unittest discover -s skills/job/tests` (about 90 s; private `JOB_HOME` and tmux server, your jobs
are not touched).

### Requirements

- Linux, Python ≥ 3.11, tmux ≥ 3.2. A systemd user session for scopes (pause with the cgroup freezer); without one
  (`JOB_NO_SYSTEMD=1`) jobs run in their terminal's process group.
- [`uv`](https://docs.astral.sh/uv/), for `job top`
- `gdbus`, for notifications
- macOS / Windows: not yet, see [TODO.md](TODO.md)

### Good to know

- Jobs end when you log out. `loginctl enable-linger` keeps them.
- The job's terminal has the environment of whoever started it; pagers are off (`PAGER=cat`).
- Jobs live on their own tmux socket: `tmux -L job attach` shows them all.
- Settings: `JOB_STALL` (seconds without any activity before "stalled", default 180),
  `JOB_HOME` (default `~/.job`), `JOB_NO_WRAP=1` (the hook leaves Claude's commands alone).

### Known limits

- A tool that redraws its progress line every second (aria2c, some downloaders) counts as active even when nothing
  moves, so a stuck download is not reported as stalled.
- When one command downloads several files at once, only the first file's progress is shown.
- Claude Code's own commands (the ◆ rows) can be watched and stopped but not typed into, and their exit status is
  not recorded.

---

## shot

Claude can't see your screen, and X tools (`import`, `xdotool`, Xephyr) don't see a Wayland desktop. `shot` takes a
screenshot with `gnome-screenshot` and prints the file path for Claude to read:

```
shot              full screen, scaled to 1920 px wide
shot -w           the focused window
shot -d N         after N seconds
shot -c X,Y,W,H   a full-resolution region, for small text
shot -r           full resolution
```

Files go to `~/.cache/shot/` and are deleted after a day. Needs `gnome-screenshot` and ImageMagick.

---

## cc-peers

Claude Code sessions can message each other (`SendMessage`), but nothing tells a session that another one is
editing the same repo or using the GPU. `cc-peers` is a SessionStart and UserPromptSubmit hook that adds a short
note to Claude's context when another live session on the same directory or git repo (worktrees included) is busy
or holds a GPU, with the session's name to message it. It says nothing otherwise, and on later prompts only when a new
peer appears; idle and dead sessions are never reported. GPU use is attributed through process ancestry and job ids.
Run `cc-peers` by hand to see the report for the current directory.
