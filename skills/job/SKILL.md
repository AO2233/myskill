---
name: job
description: Long-running work (downloads, installs, builds, training, servers, batch runs — anything over a minute) as tracked systemd user units that survive the session and context compaction. The user sees live progress in the `job top` window and the Claude Code status line, and gets desktop notifications on done / failed / stalled. Background Bash calls are wrapped automatically by a hook; use this skill to start, inspect, wait on, pause or stop jobs by hand, and `job get` for large downloads.
---

# job

`~/.claude/skills/job/job.py` (stdlib only), linked as `~/.local/bin/job`. Each job is a window of one tmux server (`tmux -L job`, unit `jobd-tmux`) running the command in systemd scope `job-<id>.scope`. `job top` is `top.py` (Textual, run via `uv run --script`).

## Automatic

- **Background Bash becomes a job**, and so does foreground Bash that is known to take long (installs, builds, downloads, `git clone`, training). A PreToolUse hook rewrites it into `job run`; you still get the output and exit code, and a Bash timeout only stops following. The Bash `description` becomes the job name, so write it as a short name the user will recognize. Commands starting with `sleep`, `tail`, `watch`, `until`, `while`, `wait` or `job` are left alone. The harness still notifies you on completion: `job run` follows the output and exits with the job's code.
- **Live status in context.** Each user prompt gets a `Live job status: …` line; a new or compacted session gets the jobs still running. Answer progress questions from it or from `job ls`, never from memory.
- **Visible to the user.** The first job opens one `job top` window; the status line shows jobs; notifications fire on done, failed (with the error line) and stalled.

## By hand

```bash
job run -n flux-build -- cmake --build build -j16   # follow output; -d returns at once
job get URL [URL...] -d ~/models [-o NAME] [--header H] [--detach]
job ls [--json]
job log <id|name> [-n 40] [-f]      # cleaned output: no colors, \r redraws collapsed
job wait <id> [--timeout 600]       # 0 done · exit code failed · 2 stalled · 124 timeout
job stop|pause|resume <id>
job rerun <id> [-- CMD]             # again in the same dir; optionally a new command
job send <id> y                     # type "y" + Enter into the job's terminal; --raw '\x03' = Ctrl-C
job attach <id>                     # the job's real terminal (tmux); ctrl-b d to leave
job top                             # ↑↓/jk select · enter = open the job's terminal (ctrl-b d back) · p pause · x x stop · q quit
```

Wrap a long foreground command in `job run -n NAME --` to have it tracked.

## Downloads: `job get`

All `job get` downloads share one aria2 daemon (unit `jobd-aria2`, RPC on localhost:6888, secret in `~/.local/state/job/.aria2/`). It gives exact bytes, speed and ETA, resumes after interruption, dedupes (an existing target or an already-queued file is not fetched twice), and exits after 10 minutes idle. Prefer it over raw `aria2c`/`wget`/`curl -o` for anything large; the hook reminds you.

## Good to know

- Commands run in a real terminal (tmux) so tools draw real progress bars; `pipe-pane` copies raw bytes to `out.log`. Progress comes from aria2 control files or RPC (exact), else `%`, `a/b` sizes and `step/epoch N/M` in the output. ETA is the tool's own, else estimated from the progress rate.
- **Needs input** (`?`): the last output line looks like a question (`[Y/n]`, `(yes/no)`, `password:`, ends in `?`) and nothing moved for 5 s. The live status shows the question (`asks: …`). Prefer non-interactive flags up front; otherwise ask the user and answer with `job send <id> TEXT`. Never send a password yourself: the user selects the job in `job top`, presses Enter and types into its terminal.
- Stalled (`!`) = no output, CPU, disk writes or network for 3 minutes. Servers (`serve` kind) are never stalled.
- Stopping the harness's background task only stops following; the job keeps running. Use `job stop`.
- No linger: jobs end when the user logs out.
- State in `~/.local/state/job/<id>/`; ended jobs are listed for a day and deleted after 7.
