# job — design

This file records the decisions; the code follows it.

## Goals

1. A thin, transparent layer between a person and an agent: a job is a real terminal both can see and type into.
2. Few moving parts, so few bugs: one static binary, no daemon, every file one writer.
3. Linux and macOS alike.

Non-goals: Windows (WSL works as Linux), several machines, scheduling (dependencies, watches, probes and pause were
in v2 and were cut: agents rarely used them and they were most of the bugs).

## Layers

| layer | what | may break without harming the other |
|---|---|---|
| core | `job run wait ls log send stop rerun rm attach`, the recorder (`job __exec`), the hook (`job hook`) | — |
| user view | `job top`: reads the files; every action is a `job` command run with `JOB_ACTOR=user` | yes: it writes nothing |

## Decisions

| question | decision |
|---|---|
| language | Rust, one static binary `job`; no Python or uv needed to run it |
| state | files under `~/.job/` (`JOB_HOME`), per project, one writer per file, atomic replace |
| project | the git work tree of the cwd, else the cwd; encoded like Claude Code (`/` and `.` → `-`) |
| names | this project's newest job of the name, else the newest in the one other project that has it; two other projects: an error listing the ids |
| terminals | one tmux server `tmux -L job`, one window per job; on Linux with a user systemd it runs as unit `jobd-tmux`, so closing the terminal that started it does not kill the jobs |
| watching | no daemon: each job's recorder watches its own command and writes `status.json` (progress, asking, stalled) |
| `job wait` exit status | like `timeout(1)`: the command's own status when it ended; 0 for a match; 124 timeout / idle / asking / stalled; 125 job gone |
| an ask or a stall | reported once per occurrence (`asking_since`, `stalled_since`); `job wait` notes what it reported in `seen.json`, so the next wait waits for what comes after |
| pipelines | `bash`/`zsh`/`ksh` run with `-o pipefail`: `make | tail` fails when make does |
| what a command leaves behind | stopped when its shell ends (SIGTERM, SIGKILL after 3 s); on Linux the recorder is a subreaper, so daemonized children are found too |
| `job stop` | idempotent; returns when the end is recorded and none of the job's processes remain |
| notifications | none: the prompt hook tells the agent, `job top` shows the user |
| unwatched jobs | `job hook stop` reminds the agent once per job and state when a turn ends and no background task names the job; it never blocks: whether to wait is the agent's decision |
| hook | `job hook pre` rewrites background Bash and known-long commands into `job run -f`; `JOB_NO_WRAP=1` turns it off |

## Programs

There is one: `job`. Its hidden subcommands are run by job itself:

| subcommand | runs | writes |
|---|---|---|
| `job run`, `rerun` | for the caller | `meta.json`, `env.json` (once, read and deleted by the recorder), appends `started` |
| `job __exec DIR` | in the job's tmux pane: pipe-pane to `out.log`, runs the command, watches it, records the end | `run.json`, `status.json`, `exit.json`, appends `asking`, `stalled`, `ended` |
| `job wait` | for the caller | `seen.json` |
| `job stop` | for the caller | `stop.json`, appends `stop` |
| `job send`, `rm` | for the caller | appends `send`, `removed` (`rm` deletes the job's directory) |
| `job hook pre|session|prompt|stop|statusline` | for Claude Code | `hooks/<session>.json` (its cursors in the events), `hooks/<session>.told.json` (what stop reminded of) |
| `job top` | for the user | nothing |

## Files

```
~/.job/
  errors.log              errors caught at a boundary (hooks, the recorder)
  run/tmux.conf
  hooks/<session>.json    the prompt hook's cursors
  hooks/<session>.told.json  jobs the stop hook reminded of, and in which state
  projects/<project>/
    events                JSONL, append-only under events.lock; rotated at 4 MiB to events.1
    <id>/meta.json        id, name, cmd, cwd, shell, created, session, by
    <id>/out.log          raw pty bytes (tmux pipe-pane)
    <id>/run.json         pane, pid (the recorder), pgid, started
    <id>/status.json      progress, eta, rate, phase, metrics, urls, artifacts, asking(+_since), stalled_since, active_at
    <id>/exit.json        code, signal, ended, by, error (the likeliest error line), leftovers
    <id>/stop.json        who stopped it
    <id>/seen.json        what `job wait` last reported
```

State is derived, never stored: `exit.json` → done / failed / stopped (`stop.json`); `run.json` and the recorder alive
→ running, dead → lost; neither, for 30 s → lost. Jobs are kept until `job rm`. An ended job's terminal is closed a
day later (by the next `job run`); `out.log` has all of it.

## Progress

One model for every job: samples (done, total, unit) from, first, `::job` lines in the output (`progress`, `eta`,
`rate`, `metric`, `phase`, `url`, `artifact`, `asking`), then generic heuristics (N%, a/b sizes, N/M counts, ETA).
Rate and ETA come from the samples over the last two minutes. Asking: the last visible line looks like a question
and nothing moved for 5 s. Stalled: no output and no CPU for `JOB_STALL` seconds (default 180), not for servers.

## Errors

- Fail loudly with the reason. Boundaries that must not fail: the hook (exit 0, print nothing, log to `errors.log`)
  and the recorder's watching (log and go on; the end is still recorded).
- `job ls` and the status line show a marker while `errors.log` has recent entries.

## Tests

`cargo test` for the parsers; `tests/test_job.py` (Python stdlib) runs the binary only, so the same suite checks
Linux and macOS: exit codes and signals, pipefail, matches, timeouts, asking once, stalled, stop (stubborn, pipelines),
leftovers, lost recorder, names across projects and git roots, the aliases agents typed, the hook.
