---
name: job
description: Long-running commands (training, builds, installs, downloads, servers, batch runs — anything over a minute) and any command that may need the user's input (sudo, passwords, logins, confirmations) as jobs in tmux terminals the user can watch and step into, surviving the session and context compaction. `job wait` wakes you when a job ends, asks for input, stalls, or prints what you look for. Background Bash is turned into jobs automatically by a hook.
---

# job

```
job run NAME [--] CMD...               start in this directory; returns at once (one argument = a shell string)
job wait NAME [-m RE] [-i S] [-t S]    block until it needs you; run it in the background to be woken
                    [--past]            after an ask or a stall: wait beyond it
job ls                                 this project's jobs, one line each (--all: every project)
job log NAME [-n N]                    output numbered like cat -n
```

`job wait` with no options returns when the job ends, asks for input or stalls. Its report starts with what happened,
then the output around it with line numbers, then the commands you likely need next. Exit status:

| event | status |
|---|---|
| the command ended | the command's own (128+N if killed by signal N) |
| `-m` matched | 0 (the report marks the line; pass it as `-a` for the next match) |
| `-t`/`-i` passed, it asks for input, or it stalled | 124 |
| the job is gone | 125 |
| the user acted on it (paused, resumed, stopped, typed, edited or removed your watch) | 126 |

The first report line always says which, so 124 from the command and 124 from a timeout can't be confused.

- **Woken**: Claude Code, OpenCode: `job wait NAME` as a background task. Elsewhere: `job wait NAME -t 540` in the foreground, repeated.
- **After "asks" or "stalled"**, act first (answer, read `job log`, ask the user), then wait again with `--past` in the background: a plain `job wait` returns at once while the job still asks or is stalled. When the user is to answer, start that `--past` wait in the same turn you tell them, or nothing wakes you when the job ends.
- **Automatic**: background Bash and known-long commands (installs, builds, downloads, training) already become `job run -f`; the Bash description is the job name.
- **Context**: each prompt gets one line about jobs that ended, ask or stalled, and what the user did to them since your last turn. Answer progress questions from `job ls`, not memory.
- **Commands**: self-contained (`cd`, `source .venv/bin/activate`, `uv run`); non-interactive flags (`-y`); with `| tee`, start with `set -o pipefail;`.
- **Input**: a command that may prompt (sudo, logins, confirmations) goes through `job run`, never plain Bash, which can't take input and just hangs. Never type secrets: ask the user to answer in the terminal (`job attach NAME`, or `job top`, select the job, Enter).
- **Your scripts** report: `echo "::job progress $i $n steps"`, `echo "::job metric loss $l"`, `echo "::job phase eval"`: the best progress, ETA and stall detection.
- **Names**: short and meaningful (`train-lora`, `dl-qwen`). A name means the newest job of that name in this project (the directory you run `job` from: jobs started from another directory are another project's, see `job ls --all`); reuse it only for the same work run again. The id in `[…]` names exactly one run; `job ls` marks the earlier runs of a name `older run`.
- **Before ending a reply**, run `job ls`: every running job either has a `job wait` that will wake you, or the user knows what it waits for.

## Patterns

- **Pipeline**: `job run train --after dl:ok -- …`, `job run eval --after train:ok -- …`; on failure `--after train:fail`.
- **Milestone**: `job watch add train ckpt -m 'saved checkpoint-5000'`, then `job run eval5k --after train@ckpt -- …`.
- **Server**: `job wait srv -m 'Listening|ready|Traceback'`; read the marked line (it may be the Traceback), then go on while it runs.
- **Stop on a condition** (when the user wants it): `job watch add train guard -m nan --action stop`.
- **Download**: `job run dl -- aria2c -c -x16 URL`; always `-c`, so `job rerun dl` resumes.
- **Quiet jobs** (long links, data prep) are reported stalled after 3 minutes with no output, CPU, disk or network: read `job log` before calling it a failure. The threshold is the user's (`JOB_STALL`).

More, when needed: `job help TOPIC` — `wait`, `watch` (conditions the user can see and edit), `after` (run when another job ends), `report` (`::job` lines), `probe`, `files`. `job send NAME y` answers a prompt, `job send NAME --keys C-c` interrupts; `job stop|pause|resume|rerun NAME` (names of this project only; ids reach any). `job stop` returns once every process of the job is gone (SIGTERM, then SIGKILL after `--grace`, 10 s) and says how it ended; don't kill job processes by hand. Jobs are kept until deleted: `job rm` only when the user asks. `job top` is the user's live view; nothing opens it for them, so when they should look or answer, tell them to run `job top` (or **jobs** in the app launcher).
