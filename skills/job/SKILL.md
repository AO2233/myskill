---
name: job
description: Long-running commands (training, builds, installs, downloads, servers, batch runs — anything over a minute) and any command that may need the user's input (sudo, passwords, logins, confirmations) as jobs in tmux terminals the user can watch and step into, surviving the session and context compaction. `job wait` wakes you when a job ends, asks for input, stalls, or prints what you look for. Background Bash is turned into jobs automatically by a hook.
---

# job

```
job run NAME [--] CMD...               start in this directory; returns at once (one argument = a shell string)
job wait NAME [-m RE] [-i S] [-t S]    block until it needs you; run it in the background to be woken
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

The first report line always says which, so 124 from the command and 124 from a timeout can't be confused.

- **Woken**: Claude Code, OpenCode: `job wait NAME` as a background task. Elsewhere: `job wait NAME -t 540` in the foreground, repeated.
- **Asks or stalled** is reported once: act (answer, read `job log`, ask the user), then `job wait NAME` again in the background; it waits for what comes after. When the user is to answer, start that wait in the same turn you tell them.
- **Wait or not is your call**, whenever a job runs on after you were woken: a password, a y/N, a login code or a browser login the user must finish, a stall, an `-m` match, a `-t`/`-i` timeout, a resumed session (its waits are gone). Something to do or report afterwards: `job wait` again. Nothing to do, or a server meant to keep running: leave it. If you end a turn with a job unwatched, a Stop hook says so once; decide and end, without repeating your answer.
- **Automatic**: background Bash and known-long commands (installs, builds, downloads, training) already become `job run -f`; the Bash description is the job name.
- **Context**: each prompt gets one line about jobs that ended, ask or stalled, and what the user did to them since your last turn. Answer progress questions from `job ls`, not memory.
- **Commands**: self-contained (`cd`, `source .venv/bin/activate`, `uv run`); non-interactive flags (`-y`). Pipelines fail when any part fails (`pipefail`). When the command's shell ends, anything it left running in the background is stopped: keep a server in the foreground of its job.
- **Input**: a command that may prompt (sudo, logins, confirmations) goes through `job run`, never plain Bash, which can't take input and just hangs. Never type secrets: ask the user to answer in the terminal (`job attach NAME`, or `job top`, select the job, Enter).
- **Full output in the job; trim when you read.** The job's terminal is what the user watches, so the command prints everything as it happens: no `| tail`, `| head`, `| grep`, `-q` or `> /dev/null` in it, and the tool's verbose or progress flags where it has them (`pytest -v`, `--progress`). Your context is kept small on the reading side: `job wait` shows the last 40 lines (`-n N` for more or fewer), `job log NAME -n N` or `job log NAME | grep …` the part you need.
- **Progress for the user**: scripts write `echo "progress $i $n steps" >> "$JOB_REPORT"` (also `metric loss $l`, `phase eval`, `eta 5m`). It drives the progress bar, ETA and stall detection in `job top`, and never reaches the output or your reports.
- **Names**: short and meaningful (`train-lora`, `dl-qwen`). A name means this project's newest job of that name (a project is the git work tree, else the directory), else the one other project that has it; the id in `[…]` names exactly one run. Reuse a name only for the same work run again; `job ls` marks the earlier runs `older run`.
- **Before ending a reply**, run `job ls`: every running job either has a `job wait` that will wake you, or the user knows what it waits for.

## Patterns

- **Sequence**: one job, `job run all -- 'uv run prep.py && uv run train.py && uv run eval.py'`; or wait for one, then start the next.
- **Server**: `job wait srv -m 'Listening|ready|Traceback'`; read the marked line (it may be the Traceback), then go on while it runs.
- **Download**: `job run dl -- aria2c -c -x16 URL`; always `-c`, so `job rerun dl` resumes.
- **Quiet jobs** (long links, data prep) are reported stalled after 3 minutes with no output and no CPU: read `job log` before calling it a failure. The threshold is the user's (`JOB_STALL`).

More, when needed: `job help wait|report|files`. `job send NAME y` answers a prompt, `job send NAME --keys C-c` interrupts; `job stop NAME` returns once every process of the job is gone (SIGTERM, then SIGKILL after `--grace`, 10 s) and is harmless on a job that already ended; don't kill job processes by hand. `job rerun NAME [-- CMD]` runs it again. Jobs are kept until deleted: `job rm` only when the user asks. `job top` is the user's live view; nothing opens it for them, so when they should look or answer, tell them to run `job top`.
