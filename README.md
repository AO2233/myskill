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

`install.sh` links each `skills/<name>` to `~/.claude/skills/<name>`, installs `job` into `~/.local/bin` (built with cargo, or
downloaded), links `shot` and `cc-peers` there, adds the job and cc-peers hooks to `~/.claude/settings.json` (your other settings are kept), and links
[`claude/CLAUDE.md`](claude/CLAUDE.md), the global instructions, to `~/.claude/CLAUDE.md` (an existing one is kept as
`CLAUDE.md.bak`).
Start a new Claude Code session afterwards.

---

## job

### What it is for

Claude often starts things that take minutes or hours: training, builds, installs, downloads, test suites, servers.
Run the ordinary way, they have three problems:

1. **You can't see them.** A background shell has no window; you don't know what it is doing or how far it got.
2. **You can't step in.** When it asks `Proceed? [y/N]` or wants a password, nobody can answer, and it just hangs.
3. **Claude doesn't know when to look.** It either waits blindly, polls, or forgets about it.

`job` is a thin layer between you and Claude that fixes all three. Each long command runs as a **job** in its own
real terminal (a tmux window):

- **You** watch every job live in one window, `job top`: progress bar, speed, ETA, the terminal itself. You can open
  the terminal and type, stop or rerun.
- **Claude** starts jobs and runs `job wait`, which wakes it only when the job needs attention: it ended, it is
  asking for input, it stalled, or a line it was looking for appeared.

Jobs outlive the Claude session: close Claude, come back tomorrow, they are still there. It is one static binary for
Linux and macOS, with no daemon.

### What it looks like

```bash
job run train -- uv run train.py --epochs 3
job wait train                                     # in the background; Claude is free meanwhile
```

`job top`:

```
╭ jobs ──────────────────────────────────────────────────────────────────────────────────────────╮
│  NAME            PROGRESS                                          RATE      ETA     AGE  PROJECT │
│● train           ━━━━━━━━━━━━━━  32% 192/600                       2.00/s  3m25s   1m34s  lora    │
│● model-dl        ━━━━━━━━━━━━━━  95% 499.0 MB / 522.7 MB         8.6 MB/s     2s   1m34s  models  │
│? apt-upgrade     needs input         ⏎                                              3m2s  ~       │
│✗ unit-tests      exit 1              FAILED tests/test_io.py::test_roundtrip        1m28s  app     │
╰────────────────────────────────────────────────────────── 2 running · 1 asking · 1 failed ╯
╭ train ──────────────────────────────────────────────────────────────────────────────────────────╮
│Epoch 2/3:  32%|██████      | 192/600 [03:12<06:48, 2.0it/s, loss=0.342]                         │
╰──────────────────────────────────────────────────── uv run train.py --epochs 3 · ~/Project/lora ╯
╭──────────────────────────────────────────────────────────────────────────────────────────────────╮
│loss      █▇▆▅▄▄▃▃▂▂▂▁ 0.342                                                                       │
╰──────────────────────────────────────────────────────────────────────────────────────────────────╯
load 3.1   gpu 98%   mem 14/31G                         ⏎ attach   x stop   r rerun   d delete   q quit
```

Then one of these happens:

- **Training finishes or crashes.** `job wait` returns with the exit status, the last lines of output and, on a
  crash, the likeliest error line. Claude reads it and carries on.
- **It asks a question** (`Overwrite checkpoint? [y/N]`). `job wait` returns and says so, once. Claude answers with
  `job send train y`, or, for a password, asks you to answer in the job's terminal (`job attach train`, or select it
  in `job top` and press Enter) and waits again: the next wait wakes it when the job ends or asks something new.
- **It hangs** (no output and no CPU for 3 minutes). `job wait` returns "stalled"; Claude looks at the log.
- **You step in** and stop it. Claude's `job wait` returns with "stopped by user", and its next prompt says so too.

### Commands

```
job run NAME [--] CMD...            # start in this directory; returns at once (-f: follow the output)
job wait NAME [-m RE] [-i S] [-t S] # block until it ends, asks for input, stalls, or prints RE
job ls [NAME] [--all]               # this project's jobs (every project's with --all)
job log NAME [-n N] [-f]            # output numbered like cat -n
job send NAME y                     # type into the terminal (+ Enter); --keys C-c for keys
job stop NAME...                    # SIGTERM, SIGKILL after --grace; returns when every process is gone
job rerun NAME [-- CMD]             # run it again, in the same directory
job attach NAME                     # open its terminal here (ctrl-b d to leave)
job rm NAME... | --ended [--older-than DAYS]   # delete ended jobs; nothing else ever deletes them
job top                             # the live view
job help [wait|report|files]
```

`job wait` exits with the command's own status when it ended, 0 on a match, 124 when a time limit passed or the job
asks or stalled (as `timeout(1)` does), 125 when the job is gone. The first line of its report says which; `--json`
gives it as one word.

A NAME is this project's newest job of that name (a project is a git work tree, else a directory), else the one other
project that has it; or an id, or a unique id prefix.

A job runs with `pipefail` (`make | tail` fails when make does), and when its shell ends, whatever it left running
in the background is stopped, so a job never leaves processes behind.

### Progress

Progress, rate and ETA are read from the output the same way for every tool: `N%`, `a/b` sizes, `step N/M`, tqdm,
ETA strings. Scripts can say it exactly with lines like `::job progress 3 10 files`, `::job metric loss 0.31`,
`::job phase eval`, `::job eta 5m` (`job help report`); `job top` draws a sparkline per metric.

### Automatic, in Claude Code

- Claude's background Bash commands, and foreground ones known to take long (installs, builds, downloads,
  `git clone`, training), become jobs even if Claude forgets to use `job` (`JOB_NO_WRAP=1` turns it off).
- Each new prompt tells Claude in one line what changed with its jobs since its last turn.
- When Claude ends a turn while one of its jobs runs on with nothing to wake it, it is reminded once; waiting or not stays
  its decision.
- Status line: `job hook statusline` prints one colored line of live and just-ended jobs (set `"refreshInterval": 10`
  on `statusLine` so it keeps moving while Claude is idle).

### job top

| Key | Action |
|---|---|
| `↑` `↓` / `j` `k` | select a job |
| `Enter` | open the job's terminal (answer a prompt, type a password, Ctrl-C); `Ctrl-b d` comes back |
| `x` / `r` / `d d` | stop / rerun / delete an ended job |
| `q` | quit |

### How it is built

One binary, `job`; one tmux server, `tmux -L job`, with a window per job. In each window `job __exec` (the recorder)
copies the terminal to `out.log`, runs the command, watches it and records how it ended. There is no daemon: every
file has exactly one writer ([DESIGN.md](skills/job/DESIGN.md)). Files live in `~/.job/projects/<project>/`. Jobs
are kept, with their full log, until you delete them; an ended job's terminal closes after a day, which loses
nothing. Errors caught by the hook and the recorder go to `~/.job/errors.log`; `job ls` and the status line point at
it.

Tests: `cargo test` and `python3 -m unittest discover -s skills/job/tests` (about a minute; a private `JOB_HOME` and
tmux server, your jobs are not touched). They run the binary only, so they check Linux and macOS alike.

### Requirements

- Linux or macOS, tmux ≥ 3.2
- To build: Rust (`cargo`); otherwise `install.sh` downloads a release binary
- Linux: a systemd user session keeps jobs alive when the terminal that started them closes (`loginctl
  enable-linger` keeps them after logout)

### Good to know

- The job's terminal has the environment of whoever started it; pagers are off (`PAGER=cat`).
- Jobs live on their own tmux socket: `tmux -L job attach` shows them all.
- Settings: `JOB_STALL` (seconds without output or CPU before "stalled", default 180), `JOB_HOME` (default
  `~/.job`), `JOB_NO_WRAP=1` (the hook leaves Claude's commands alone).
- A tool that redraws its progress line every second counts as active even when nothing moves, so a stuck download is
  not reported as stalled.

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
