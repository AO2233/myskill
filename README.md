# myskill

Claude Code skills I use.

| Skill | What it does |
|---|---|
| [`job`](skills/job) | Long-running commands as tracked systemd units: live progress for you and for Claude, notifications, a shared download queue |

## Install

```bash
git clone https://github.com/AO2233/myskill ~/Project/myskill
~/Project/myskill/install.sh            # re-run any time; --uninstall to undo
```

`install.sh`:

- links each `skills/<name>` to `~/.claude/skills/<name>`;
- links `~/.local/bin/job`;
- adds three hooks to `~/.claude/settings.json` and leaves your other settings alone.

Start a new Claude Code session afterwards.

---

## job

Claude often starts work that takes minutes or hours: model downloads, `uv sync`, builds, training runs, dev servers. Run as plain background shells, those jobs have three problems:

- you can't see them;
- they die with the session;
- Claude loses track of them after context compaction.

`job` runs each one as a **systemd user unit** and shows it everywhere:

```
╭─ jobs ──────────────────────────────────────────────────────────────────────────────────╮
│    NAME            PROGRESS                                          RATE    ETA    AGE  │
│ ●  gpt2-weights    ━━━━━━━━━━━━━━━━━━  95%  499.0 MB / 522.7 MB    8.6 MB/s    2s  1m34s │
│ ●  train-lora      ━━━━━━            32%  190/600                           6m50s  1m34s │
│ ●  build-llama     ━━━━━━━━           40%  95/240                            2m25s  1m34s │
│ ●  comfyui         running                Serving HTTP on 0.0.0.0 port 8189        1m34s │
│ ‖  render-batch    paused                 frame 2/500 written                      1m34s │
│ ?  apt-upgrade     needs input            enter to answer                           3m2s │
│ ✗  unit-tests      exit 1                 FAILED tests/test_io.py::test_roundtrip   1m28s │
│ ✓  tokenizer       done in 2s                                                      1m29s │
╰──────────────────────────────────────────────────── 5 running · 1 paused · 1 failed ─╯
╭─ train-lora ─────────────────────────────────────────────────────────────────────────────╮
│ Epoch 2/3:  32%|██████      | 192/600 [03:12<06:48, 2.0it/s, loss=0.342]                │
╰───────────────────────────────── python3 -c … · ~/Project/lora ─────────────────────────╯
 ↓ 8.8 MB/s   cpu 3%   gpu 3% · 0%   mem 6/31G                  ↑↓ select  p pause  x stop  q quit
```

### What happens automatically

You don't need to do anything for these.

| Where | What you get |
|---|---|
| Claude's background Bash | Every `run_in_background` command is rewritten into `job run`. Its description becomes the job name. Claude is still told when the job ends. |
| `job top` window | Opens by itself when a job starts and no window is open. One window, shared by all sessions. Closed it? Run `job top` in any terminal, or search **jobs** in your app launcher. |
| Claude Code status line | One colored line: `● train-lora 41% 5m56s · ✗ unit-tests failed (exit 1)`. Needs a one-line hook-up, see below. |
| Claude's context | Every prompt gets `Live job status: …`. New and compacted sessions get the jobs still running, so Claude answers "how far along?" from facts. |
| Questions | A job waiting at `[Y/n]`, `(yes/no)`, `password:` or a line ending in `?` shows a yellow `?` "needs input" within 5 s and sends a notification. Answer it by selecting it in `job top` and pressing Enter, or with `job send ID y`. |
| Desktop notifications | Sent when a job is done, failed (with the error line), needs input, or stalled. Stalled means no output, CPU, disk or network for 3 minutes; servers are exempt. |

### Commands

```bash
job run -n NAME -- CMD...        # run and follow the output; -d returns at once
job get URL... [-d DIR] [-o FILE] [--header H] [--detach]   # download through the shared queue
job ls [--json]                  # state, progress, ETA, last output line
job top                          # the live window
job log ID [-n 40] [-f]          # cleaned output (no colors, \r redraws collapsed)
job wait ID [--timeout S]        # exit 0 done · job's code failed · 2 stalled · 124 timeout
job pause|resume|stop ID         # ID can be a unique prefix or the job name
job send ID [TEXT]               # type TEXT + Enter into the job's terminal; --raw: no Enter, '\x03' = Ctrl-C
```

In `job top`:

| Key | Action |
|---|---|
| `↑` `↓` / `j` `k` | select a job |
| `Enter` | go into the job's terminal: the panel below is a real terminal (cursor, colors, progress bars); every key goes to the job, so you can answer `[Y/n]`, type a password, press Ctrl-C. `Esc` returns to the list |
| `p` | pause or resume |
| `x` `x` | stop (press twice) |
| `q` | quit |

Examples:

```bash
job run -n llama-build -- cmake --build build -j16
job run -d -n comfyui -- python main.py --port 8188     # a server: detach, check with job ls
job get https://huggingface.co/org/model/resolve/main/model.safetensors -d ~/models
job wait llama-build && echo built
```

### Downloads: `job get`

Every `job get` goes through one shared aria2 daemon (`jobd-aria2`, RPC on localhost only, secret stored with mode 0600):

- **Exact progress.** Bytes, speed and ETA come straight from aria2, not guessed from the output.
- **Resume.** An interrupted download picks up where it stopped.
- **No duplicates.** If the file already exists, or is already queued, it is not fetched again.
- **Yields to installs.** While `uv pip`/`uv sync`/`pip install`/`npm i`/`apt install` runs, downloads drop to 30% of their speed so the install isn't starved; full speed returns when it ends.
- **Gets out of the way.** The daemon exits after 10 minutes with nothing queued.

When Claude reaches for `aria2c`/`wget`/`curl -o` directly, the hook reminds it to use `job get`.

### Status line

To show jobs in your own status line script, append the output of `status_line()`:

```python
import importlib.util, os
spec = importlib.util.spec_from_file_location("job", os.path.expanduser("~/.claude/skills/job/job.py"))
job = importlib.util.module_from_spec(spec); spec.loader.exec_module(job)
print(job.status_line())          # "" when nothing is going on
```

Set `"refreshInterval": 10` on `statusLine` in `settings.json` so it keeps moving while Claude is idle.

### How it works

- **Running.** `job run` starts `systemd-run --user --unit=job-<id>`. Inside the unit the command runs under a pty, so tools draw their real progress bars. Raw output goes to `~/.local/state/job/<id>/out.log`.
- **Progress** comes from, in order:
  1. aria2 (RPC or control files);
  2. `%`, `a / b MB` and `[N/M]` / `step N/M` in the output;
  3. the rate of change, for the ETA.
- **Terminal.** Each job's pty is kept open for its whole life, so you can step into it from `job top` at any time.
- **Pause and resume** use the systemd freezer. Stop forwards SIGTERM to the whole process group.
- **State** lives in `~/.local/state/job/`. Ended jobs are listed for a day and deleted after 7.
- **Code.**
  - `job.py` is stdlib only.
  - `top.py` uses [Textual](https://textual.textualize.io/) and runs through `uv run --script`, so nothing is installed globally.

### Requirements

- Linux with a systemd user session, and Python ≥ 3.11
- [`uv`](https://docs.astral.sh/uv/), for `job top`
- `aria2c`, for `job get`
- `gnome-terminal`, to open the window automatically. Otherwise run `job top` yourself.
- `gdbus`, for notifications

### Good to know

- Jobs end when you log out. Run `loginctl enable-linger` if you want them to survive.
- The panel in `job top` runs the job's output through a VT emulator ([pyte](https://github.com/selectel/pyte)) and resizes the job's pty to fit; keys reach the job through a FIFO (`~/.local/state/job/<id>/in`) forwarded into its pty. Non-interactive flags (`-y`, `--yes`) are still the easier path.
- Stopping Claude's background task only stops following the output. The job keeps running; use `job stop` to end it.
- Leave a window without spawning one: `JOB_NO_WINDOW=1`. Change the stall threshold: `JOB_STALL=600` (seconds).
