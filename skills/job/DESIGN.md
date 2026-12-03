# job v2 — design

Status: implemented on branch `job-v2`. This file records the decisions; the code follows it.

## Goals

1. Fix every known defect of v1 (list at the end).
2. Unix philosophy: small programs, one job each, text in and out; nothing optional lives in the core.
3. Two-way sync between the user and the agent.
4. Error handling that is argued for and tested.
5. Per-kind display without an unbounded plugin surface.
6. Dependencies and follow-up actions between jobs.
7. Watch conditions that are visible and editable.

Non-goals: macOS/Windows (TODO.md stays; Linux-only calls are kept in one module, `backend.py`, so the port has one seam), multiple machines.

## Decisions

| question | decision |
|---|---|
| state | files under `~/.job/` (own dotdir, like `~/.codex`, `~/.claude`), per project, **one writer per file**, atomic replace; `jobd` computes all derived state |
| project | the cwd where the job was started, encoded like Claude Code does (`/` and `.` → `-`): `~/.job/projects/-home-ao-Project-myskill/` |
| agent burden | minimal: four commands, a short SKILL.md, one-line context; everything else is opt-in (below) |
| `job wait` exit status | like `timeout(1)`: the command's own status when it ended; 124 timeout / idle / stalled; 125 job gone; 126 interrupted by a user action. First report line names the event; `--json` gives it structured |
| Claude Code hook rewriting | kept, moved to `job-hook`; `JOB_NO_WRAP=1` turns it off |
| tmux | own server `tmux -L job` under unit `jobd-tmux`, as in v1 |
| language | Python stdlib for everything but `job-top` (Textual via `uv run --script`) |
| compatibility with v1 | none: v1 state, commands and flags are dropped; v2 replaces v1 |

## Programs

| program | one job | writes |
|---|---|---|
| `job` | CLI for people and agents: `run ls log wait send stop pause resume cancel rerun attach watch help` | `meta.json`, `env.json` (once, at creation), `watch/*.json`, `stop.json`, appends to `events` |
| `job-exec` | runs inside the job's tmux pane: systemd scope, pipe-pane to `out.log`, records the end | `run.json`, `exit.json`, appends `ended` |
| `jobd` | daemon (user unit `jobd`): activity, progress, asking, stalled; evaluates watches; starts queued jobs whose dependencies are met | `status.json`, appends to `events` |
| `job-top` | TUI, read-only; every action is a `job` command | nothing |
| `job-hook` | Claude Code adapter: `pre`, `session`, `prompt`, `statusline` | nothing |
| `job-notify` | follows `events`, sends desktop notifications | nothing |

Shared code: `lib/jobcore.py` (paths, atomic I/O, state reading, exit-code table), `lib/backend.py` (systemd, tmux, /proc, ss), `lib/progress.py` (the progress model below).

`jobd` and `job-notify` are started on demand (`systemd-run --user`) and exit after 10 minutes with no live job, watch or queued job.

## Files

```
~/.job/
  errors.log              every error caught at a boundary (hooks, daemon loops)
  run/                    locks and logs of jobd and job-notify
  projects/<project>/
    events                JSONL, append-only, one write() per line; rotated at 4 MiB to events.1
    <id>/meta.json          v, id, name, kind, cmd, cwd, created, session, after, probe   — job, once
    <id>/out.log            raw pty bytes                                                 — tmux pipe-pane
    <id>/run.json           pane, pid, pgid, started, unit                                 — job-exec
    <id>/exit.json          code, signal, ended, by, error                                 — job-exec
    <id>/stop.json          who stopped or cancelled it                                    — job stop / cancel (jobd for a stop watch)
    <id>/status.json        state, progress{frac,detail,rate,eta}, metrics, phase, urls,
                            artifacts, asking, stalled, active_at                          — jobd
    <id>/watch/<name>.json  match, idle, timeout, owner, action, edited_by                 — job watch / job wait
```

Job ids are unique across projects, so `job log ID` works from anywhere; `job ls` shows the current project, `job ls --all` every project, and an empty `job ls` says how many jobs run elsewhere.

Readers (`ls`, `log`, `wait`, `top`, hooks, status line) never write. Notifications come from `job-notify`, so they fire whether or not anyone is looking.

## What the agent has to know

The agent's whole surface:

```
job run NAME -- CMD...         start; returns at once (-f: follow until it ends)
job wait NAME [-m RE] [-i S] [-t S]   block until it needs you; report = event, numbered output, next commands
job ls                         this project's jobs, one line each
job log NAME [-n N]            numbered output
```

- SKILL.md covers these four and the exit-status table, in about 40 lines. Watches, dependencies, probes, `::job` lines, send/stop/pause are each one line pointing to `job help TOPIC`, read only when needed.
- Defaults do the right thing: `job wait` with no options returns on end, on `asking` and on `stalled`, so the agent need not pick `-i`.
- Context injection is one line, only when something changed since the last prompt (a job ended, asks, stalled, or the user acted), only for the current project.
- The hook rewrites background Bash into `job run`, so an agent that forgets the skill still gets jobs.

## Events and two-way sync

Every action is an event: `{"t", "job", "actor", "action", "detail"}`. `actor` is `agent` when `CLAUDECODE=1` is in the environment (Claude Code sets it for Bash) or `JOB_ACTOR=agent`, `user` from `job-top` or a terminal, `system` from `jobd`.

- A user action on a job (pause, stop, send, edit a watch) ends any `job wait` on it with status 126 and a report saying who did what.
- The prompt hook injects the user's actions since the last prompt.
- `job-top` shows the agent's actions in an event pane.

## Progress: one model for every kind of task

No tool gets special code. Progress is a series of samples `(t, done, total, unit)`; everything else is derived the same way for every job:

| derived | how |
|---|---|
| fraction | done / total |
| rate | Δdone / Δt, smoothed |
| ETA | (total − done) / rate; the tool's own ETA when it prints one |
| stalled | no change for `JOB_STALL` s in samples, output, CPU, disk writes or network |
| asking | the last line looks like a question and nothing moved for 5 s |

CPU, disk and network say whether a job is alive, never how far it is (aria2 preallocates, so file size lies). Downloads are ordinary jobs: `job run dl -- aria2c -c -x16 URL`.

Samples and other facts come from three sources, highest priority first, in a fixed vocabulary: `progress DONE [TOTAL [UNIT]]` (or `progress 42%`), `eta SEC`, `rate BYTES/S`, `metric NAME VALUE`, `phase TEXT`, `url URL`, `artifact PATH`, `asking TEXT`. `job-top` renders only these (bar, sparkline per metric, link, path).

1. **The program says it**: lines `::job progress 0.42`, `::job metric loss 0.31` in its output (cf. GitHub Actions workflow commands). Scripts the agent writes should do this.
2. **Generic heuristics**: v1's `%`, `a/b`, tqdm, sizes, ETA rules.
3. **Probes**: any executable that reads output on stdin and prints vocabulary lines; chosen by `--probe NAME` or by a match rule in `~/.config/job/probes.d/*.json` (`{"match": REGEX, "probe": PATH}`).

Plugins extend how data is obtained, never how it is drawn; the vocabulary is the boundary.

## Dependencies and follow-ups

`job run --after train:ok -- uv run eval.py` makes a queued job; `jobd` starts it when `train` ends with status 0 (`:fail`, `:any` too). `--after train@step5000` waits on a named watch of `train` instead. A follow-up action is a dependent job; a pipeline is a DAG of jobs, shown as a tree in `job-top`. A dependency that can never be met (the job failed for `:ok`, was deleted) cancels the queued job with an event.

## Watch conditions

A watch is a file, not argv. `job wait train -m nan -i 600` writes `train/watch/wait-<pid>.json`, then blocks on events for that job; `jobd` evaluates watches and appends `watch-fired`. `job watch ls|add|edit|rm` and `e` in `job-top` change them; an edit appends `watch-edited` with old and new values, which ends the waiting `job wait` (126) with a report the agent can act on. `action`: `wake` (a waiting `job wait` returns), `notify` (the default for `job watch add`), or `stop`. To start another job when a watch fires, queue it with `--after JOB@WATCH`.

## Errors

- Fail loudly with the reason; no `except Exception: pass` outside the boundaries below.
- Boundaries: hooks (must never block Claude: exit 0, print nothing, log to `errors.log`), daemon loops (log, keep going, mark the job `status.error`). `ls`, the status line and `job-top` show a red marker while `errors.log` has entries newer than the last look.
- Exit statuses are a table in `jobcore.py`, printed by `--help` and SKILL.md.

## Tests

`unittest`, stdlib only, `python3 -m unittest discover skills/job/tests`. Each test gets a private tmux server (`-L job-test-<rand>`) and `JOB_STATE` dir; systemd tests use real `--user` scopes and are skipped without a user bus. Cases, at least: exit by signal; command exiting 2 and 124; user split of a job window; pane closed; tmux server killed; corrupted and missing JSON; two concurrent writers; jobd down; multi-argument commands; `--after` chains incl. unmet dependencies; watch edited by the user during `job wait`; hook given malformed input.

## v1 defects this fixes

| defect | fix |
|---|---|
| `snapshot()` writes probe.json and notifies; racy; nothing fires when nobody reads | `jobd` is the only writer of derived state; `job-notify` the only notifier |
| `wait` returns 0 for a job it cannot find, and 2 for both "stalled" and "exited 2" | exit table above |
| `send`/`capture` target the window, i.e. its active pane | target the pane id stored in `meta.json` |
| `wait` runs a full `snapshot()` every 5 s | reads one `status.json`, blocks on `events` |
| `log` crashes without `out.log`; silent `except`s | explicit errors; boundaries only |
| `ensure_window` scans /proc and assumes gnome-terminal | moved to `job-top --ensure-window`, terminal from `$JOB_TERMINAL` |
| `wait` output not agent-oriented | agent-jobs style: event first, numbered lines, next commands; `-m`, `-i`, `-t` |
| aria2 branches all through the core | gone: downloads are ordinary jobs, progress from the generic model |

## Order of work

1. `jobcore`, `backend`, `job-exec`, `job run/ls/log/send/stop/pause/resume/rerun` + tests.
2. `jobd` (status, probes, stall/asking), `job wait` + watches + events + tests.
3. `--after` dependencies + tests.
4. `job-notify`, `job-hook`, status line.
5. `job-top` (tree, watches, events, metrics).
6. SKILL.md, README, install.sh, TODO.md.

Work happens in the worktree `~/Project/myskill-v2` (branch `job-v2`), never in the checkout `~/.claude/skills/job` links to: that one is live. Each step is its own commit; v1 code is deleted, not kept alongside.
