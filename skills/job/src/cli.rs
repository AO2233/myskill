//! The commands other than wait, top and the hidden ones.

use crate::core::{self, emit, now, Job, Meta, Res, State, Stop};
use crate::words::{self, cut, dur, glyph, summary, tilde};
use crate::{sys, tmux, LogArgs, LsArgs, RerunArgs, RmArgs, RunArgs, SendArgs, StopArgs};
use std::io::{IsTerminal, Write};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

pub const TAIL: usize = 40;

/// How to name the job in hints: its name if that resolves to it from here, else its id.
pub fn ref_for(j: &Job) -> String {
    match core::resolve(j.name()) {
        Ok(d) if d == j.dir => j.name().to_string(),
        _ => j.id.clone(),
    }
}

/// `::job` lines are for the user's view (progress bars); the agent's reports skip them, keeping line numbers.
fn is_report(line: &str) -> bool {
    line.trim_start().starts_with("::job ")
}

fn span(total: usize, n: usize, mark: Option<usize>) -> (usize, usize) {
    let last = mark.map_or(total, |m| total.min(m + 5));
    let first = if n == 0 { 1 } else { last.saturating_sub(n - 1).max(1) };
    (first, last)
}

/// What happened, where, the output around it numbered like cat -n, and the commands likely needed next.
pub fn report(j: &Job, event: &str, n: usize, mark: Option<usize>, hints: &[String]) {
    let mut lines = core::log_lines(&j.dir);
    while lines.last().map_or(false, |l| l.trim().is_empty()) {
        lines.pop();
    }
    let pane = j.run.as_ref().and_then(|r| r.pane.clone()).unwrap_or_else(|| "-".into());
    let mut o = String::new();
    o += &format!("{}: {event}\n", j.name());
    o += &format!("  id {} · pane {pane} · cwd {}\n", j.id, tilde(&j.meta.cwd));
    o += &format!("  $ {}\n", cut(&j.meta.cmd, 300));
    if lines.is_empty() {
        o += "no output\n";
    } else {
        let (first, last) = span(lines.len(), n, mark);
        let more = if first > 1 { format!(" (more: job log {} -n {})", ref_for(j), lines.len().min(4 * n.max(TAIL))) } else { String::new() };
        o += &format!("lines {first}-{last} of {}{more}:\n", lines.len());
        for i in first..=last {
            if is_report(&lines[i - 1]) && Some(i) != mark {
                continue;
            }
            o += &format!("{}{i:5}\t{}\n", if Some(i) == mark { ">" } else { " " }, cut(&lines[i - 1], 500));
        }
    }
    for h in hints {
        o += h;
        o += "\n";
    }
    print!("{o}");
}

// ------------------------------------------------------------------ run
fn parse_run(a: &RunArgs) -> Res<(String, String, bool)> {
    let mut words: Vec<String> = a.rest.clone();
    let mut follow = a.follow;
    let name = match &a.name {
        Some(n) => n.clone(),
        None => {
            if words.is_empty() {
                return Err("missing NAME: job run NAME [--] CMD...".into());
            }
            words.remove(0)
        }
    };
    while let Some(w) = words.first() {
        match w.as_str() {
            "-f" | "--follow" => follow = true,
            "-d" | "--detach" => {}
            _ => break,
        }
        words.remove(0);
    }
    if words.first().map(String::as_str) == Some("--") {
        words.remove(0);
    }
    if !core::name_ok(&name) {
        return Err(format!("bad name {name:?}: 1-40 of letters, digits, '.', '_', '-', starting with a letter or digit"));
    }
    let cmd = if words.len() == 1 { words[0].clone() } else { words::join_args(&words) };
    if cmd.trim().is_empty() {
        return Err("missing command: job run NAME [--] CMD...".into());
    }
    Ok((name, cmd, follow))
}

pub fn run(a: RunArgs) -> Res<i32> {
    let (name, cmd, follow) = parse_run(&a)?;
    // a job the agent starts itself belongs to its session too, not only the ones the hook rewrote
    let session = a.session.or_else(|| std::env::var("CLAUDE_CODE_SESSION_ID").ok().map(|s| s.chars().take(8).collect())
        .filter(|s: &String| !s.is_empty() && core::actor() != "user"));
    start(&name, &cmd, a.id, session, follow)
}

fn start(name: &str, cmd: &str, id: Option<String>, session: Option<String>, follow: bool) -> Res<i32> {
    let cwd = core::here();
    let pd = core::project_dir(&cwd);
    let id = id.filter(|i| core::name_ok(i)).unwrap_or_else(|| core::new_id(name));
    let dir = pd.join(&id);
    std::fs::create_dir_all(&pd).map_err(|e| e.to_string())?;
    std::fs::create_dir(&dir).map_err(|e| format!("cannot make {}: {e}", dir.display()))?;
    {
        use std::os::unix::fs::OpenOptionsExt;
        let env: std::collections::BTreeMap<String, String> = std::env::vars().collect();
        let mut f = std::fs::OpenOptions::new().write(true).create_new(true).mode(0o600).open(dir.join("env.json"))
            .map_err(|e| e.to_string())?;
        f.write_all(&serde_json::to_vec(&env).unwrap()).map_err(|e| e.to_string())?;
    }
    let meta = Meta { id: id.clone(), name: name.into(), cmd: cmd.into(), cwd: cwd.to_string_lossy().into_owned(),
                      shell: std::env::var("SHELL").ok().filter(|s| !s.is_empty()).unwrap_or_else(|| "/bin/sh".into()),
                      created: now(), session, by: core::actor().into() };
    core::write_json(&dir.join("meta.json"), &meta)?;
    close_old_terminals();
    let exe = std::env::current_exe().map_err(|e| e.to_string())?.to_string_lossy().into_owned();
    if let Err(e) = tmux::start_window(&id, name, &meta.cwd, &[exe, "__exec".into(), dir.to_string_lossy().into_owned()]) {
        let _ = std::fs::remove_dir_all(&dir);
        return Err(e);
    }
    emit(&pd, &meta, core::actor(), "started", serde_json::json!({"cmd": cut(cmd, 300)}));
    if follow {
        return Ok(follow_output(&dir));
    }
    for _ in 0..10 {
        // a command that fails at once (a typo, a missing file) is reported here
        std::thread::sleep(Duration::from_millis(100));
        if dir.join("exit.json").exists() {
            let j = core::load(&dir);
            report(&j, &format!("ended at once: {}", summary(&j)), TAIL, None, &[format!("run again: job rerun {}", ref_for(&j))]);
            return Ok(j.exit.map_or(1, |e| e.code));
        }
    }
    let j = core::load(&dir);
    println!("started {} ({}) · cwd {}", j.name(), j.id, tilde(&meta.cwd));
    println!("  $ {cmd}");
    println!("next: job wait {}   (in the background: you are woken when it ends, asks for input or stalls)", ref_for(&j));
    Ok(0)
}

/// An ended job's terminal is closed a day later; out.log keeps everything it showed.
fn close_old_terminals() {
    let wins = tmux::windows();
    if wins.len() < 2 {
        return;
    }
    let t = now();
    for d in core::job_dirs(None) {
        let id = d.file_name().unwrap().to_string_lossy().into_owned();
        if !wins.contains(&id) {
            continue;
        }
        if let Ok(Some(ex)) = core::read_json::<core::Exit>(&d.join("exit.json")) {
            if t - ex.ended > core::CLOSE_TERMINAL {
                tmux::kill_window(&id);
            }
        }
    }
}

// ------------------------------------------------------------------ follow
static INTERRUPTED: AtomicBool = AtomicBool::new(false);
extern "C" fn on_int(_: libc::c_int) {
    INTERRUPTED.store(true, Ordering::SeqCst);
}

/// Print the output as it comes, until it ends; exit with its status. Ctrl-C stops following only.
pub fn follow_output(dir: &Path) -> i32 {
    use std::io::{Read, Seek, SeekFrom};
    unsafe { libc::signal(libc::SIGINT, on_int as *const () as libc::sighandler_t) };
    let raw_out = std::io::stdout().is_terminal();
    let (mut pos, mut partial, mut last_partial) = (0u64, Vec::<u8>::new(), 0.0);
    let mut out = std::io::stdout();
    loop {
        let mut chunk = vec![];
        if let Ok(mut f) = std::fs::File::open(dir.join("out.log")) {
            let _ = f.seek(SeekFrom::Start(pos));
            let _ = f.read_to_end(&mut chunk);
            pos += chunk.len() as u64;
        }
        let ended = dir.join("exit.json").exists();
        if raw_out {
            let _ = out.write_all(&chunk);
        } else {
            partial.extend(chunk);
            while let Some(i) = partial.iter().position(|&b| b == b'\n') {
                let line: Vec<u8> = partial.drain(..=i).collect();
                let _ = writeln!(out, "{}", core::clean_line(&line));
            }
            if !partial.is_empty() && (ended || now() - last_partial > 30.0) {
                let l = core::clean_line(&partial);
                if !l.trim().is_empty() {
                    let _ = writeln!(out, "{l}");
                    last_partial = now();
                }
                if ended {
                    partial.clear();
                }
            }
        }
        let _ = out.flush();
        if ended {
            return core::load(dir).exit.map_or(1, |e| e.code);
        }
        if !dir.is_dir() {
            println!("[job] its files are gone");
            return core::GONE;
        }
        if core::load(dir).state == State::Lost {
            println!("[job] lost: its recorder died without an exit record");
            return core::GONE;
        }
        if INTERRUPTED.load(Ordering::SeqCst) {
            eprintln!("\n[job] stopped following; it keeps running (job stop {} ends it)",
                      dir.file_name().unwrap().to_string_lossy());
            return 130;
        }
        std::thread::sleep(Duration::from_millis(300));
    }
}

// ------------------------------------------------------------------ look
fn job_json(j: &Job) -> serde_json::Value {
    serde_json::json!({"id": j.id, "name": j.name(), "state": j.state.word(), "cmd": j.meta.cmd, "cwd": j.meta.cwd,
                       "created": j.meta.created, "started": j.started(), "ended": j.ended_at(),
                       "exit": j.exit, "status": j.status, "summary": summary(j), "dir": j.dir})
}

pub fn ls(a: LsArgs) -> Res<i32> {
    let here = core::project_dir(&core::here());
    let mut js = core::jobs(if a.all { None } else { Some(&here) });
    if let Some(n) = &a.name {
        let j = core::need(n)?;
        js = core::jobs(Some(&j.project)).into_iter().filter(|x| x.name() == j.name()).collect();
    }
    if a.json {
        println!("{}", serde_json::to_string_pretty(&js.iter().map(job_json).collect::<Vec<_>>()).unwrap());
        return Ok(0);
    }
    let others: Vec<Job> = if a.all || a.name.is_some() {
        vec![]
    } else {
        core::jobs(None).into_iter().filter(|j| j.state.live() && j.project != here).collect()
    };
    if js.is_empty() {
        let n = if others.is_empty() { String::new() } else { format!("; {} live in other projects (job ls --all)", others.len()) };
        println!("no jobs here{n}");
    }
    let mut seen = std::collections::HashSet::new();
    for j in &js {
        let older = if seen.insert((j.project.clone(), j.name().to_string())) { "" } else { ", older run" };
        let wher = if a.all { format!(" · {}", tilde(&j.meta.cwd)) } else { String::new() };
        println!("{} {}  {}  [{}{older}]{wher}", glyph(j), j.name(), summary(j), j.id);
        if j.state == State::Failed {
            let e = j.exit.as_ref().map(|e| e.error.as_str()).unwrap_or("");
            if !e.is_empty() {
                println!("    > {}", e.chars().take(160).collect::<String>());
            }
        } else if j.state == State::Running {
            let l = core::last_line(j);
            if !l.is_empty() {
                println!("    > {}", l.chars().take(160).collect::<String>());
            }
        }
    }
    if !js.is_empty() && !others.is_empty() {
        let names: Vec<String> = others.iter().take(5).map(|j| format!("{} [{}]", j.name(), j.id)).collect();
        println!("+ {} live in other projects: {} (job ls --all)", others.len(), names.join(", "));
    }
    let errs = core::recent_errors(now() - 3600.0);
    if let Some(last) = errs.first() {
        println!("! {} error(s) in the last hour, see {}; last: {}", errs.len(), tilde(&core::errors_path().to_string_lossy()),
                 last.chars().skip(20).take(140).collect::<String>());
    }
    Ok(0)
}

pub fn log(a: LogArgs) -> Res<i32> {
    let j = core::need(&a.name)?;
    if a.follow {
        return Ok(follow_output(&j.dir));
    }
    let mut lines = core::log_lines(&j.dir);
    while lines.last().map_or(false, |l| l.trim().is_empty()) {
        lines.pop();
    }
    let (first, last) = span(lines.len(), a.lines, None);
    let what = if lines.is_empty() { "no output".into() } else { format!("lines {first}-{last} of {}", lines.len()) };
    eprintln!("{} ({}, {}): {what}", j.name(), j.id, summary(&j));
    let mut out = std::io::stdout().lock();
    for i in first..=last.min(lines.len()) {
        if lines.is_empty() {
            break;
        }
        if is_report(&lines[i - 1]) {
            continue;
        }
        if writeln!(out, "{i:6}\t{}", cut(&lines[i - 1], 500)).is_err() {
            break;
        }
    }
    Ok(0)
}

pub fn attach(name: &str) -> Res<i32> {
    let j = core::need(name)?;
    let pane = j.run.as_ref().and_then(|r| r.pane.clone()).unwrap_or_default();
    if tmux::pane_alive(&pane).is_none() {
        return Err(format!("{} has no terminal any more; job log {} shows its output", j.name(), ref_for(&j)));
    }
    if !std::io::stdin().is_terminal() {
        return Err("attach needs a terminal; job log -f follows the output".into());
    }
    Ok(tmux::attach(&pane))
}

// ------------------------------------------------------------------ act
fn pane_of(j: &Job) -> String {
    j.run.as_ref().and_then(|r| r.pane.clone()).unwrap_or_default()
}

pub fn send(a: SendArgs) -> Res<i32> {
    let j = core::need(&a.name)?;
    if j.state != State::Running {
        return Err(format!("cannot type into {}: it is {}", j.name(), j.state.word()));
    }
    let pane = pane_of(&j);
    if a.keys {
        tmux::send_keys(&pane, &a.text)?;
        emit(&j.project, &j.meta, core::actor(), "send", serde_json::json!({"keys": a.text.join(" ")}));
    } else {
        let text = a.text.join(" ");
        tmux::send_text(&pane, &text, !a.no_enter)?;
        emit(&j.project, &j.meta, core::actor(), "send", serde_json::json!({"text": cut(&text, 80)}));
    }
    Ok(0)
}

pub fn stop(a: StopArgs) -> Res<i32> {
    let mut code = 0;
    for n in &a.names {
        match stop_one(n, a.grace) {
            Ok(msg) => println!("{msg}"),
            Err(e) => {
                eprintln!("job stop: {e}");
                code = 1;
            }
        }
    }
    Ok(code)
}

/// SIGTERM to the job's processes, then SIGKILL after `grace` to whatever is left; returns once the end is recorded
/// and none of them remain. A job that already ended is not an error.
fn stop_one(r: &str, grace: f64) -> Res<String> {
    let mut j = core::need(r)?;
    if j.state == State::Starting {
        for _ in 0..30 {
            std::thread::sleep(Duration::from_millis(100));
            j = core::load(&j.dir);
            if j.state != State::Starting {
                break;
            }
        }
    }
    match j.state {
        State::Running => {}
        State::Lost | State::Starting => {
            tmux::kill_window(&j.id);
            return Ok(format!("{} ({}) was {}; closed its terminal", j.name(), j.id, j.state.word()));
        }
        _ => return Ok(format!("{} ({}) had already ended: {}", j.name(), j.id, summary(&j))),
    }
    let me = core::actor();
    core::write_json(&j.dir.join("stop.json"), &Stop { by: me.into(), t: now() })?;
    emit(&j.project, &j.meta, me, "stop", serde_json::json!({}));
    let run = j.run.clone().unwrap();
    let left = || sys::job_procs(&sys::procs(), run.pid, run.pgid);
    let signal = |sig: i32| {
        for p in left() {
            sys::kill(p.pid, libc::SIGCONT);
            sys::kill(p.pid, sig);
        }
    };
    signal(libc::SIGTERM);
    let gone = |deadline: f64| loop {
        let recorded = j.dir.join("exit.json").exists() || !core::pid_alive(run.pid);
        if recorded && left().is_empty() {
            return true;
        }
        if now() >= deadline {
            return false;
        }
        std::thread::sleep(Duration::from_millis(200));
    };
    let how = if gone(now() + grace) {
        "ended on SIGTERM".to_string()
    } else {
        let n = left().len();
        for p in left() {
            sys::kill(p.pid, libc::SIGKILL);
        }
        if !gone(now() + 5.0) {
            let pids: Vec<String> = left().iter().map(|p| p.pid.to_string()).collect();
            return Err(format!("{} still runs after SIGKILL: pid {}", j.name(), pids.join(" ")));
        }
        format!("killed by SIGKILL after {}{}", dur(grace), if n > 0 { format!(" ({n} process{})", if n == 1 { "" } else { "es" }) } else { String::new() })
    };
    Ok(format!("stopped {} ({}): {how}", j.name(), j.id))
}

pub fn rerun(a: RerunArgs) -> Res<i32> {
    let j = core::need(&a.name)?;
    if j.state.live() {
        return Err(format!("{} is {}; stop it first", j.name(), j.state.word()));
    }
    let mut words = a.cmd.clone();
    if words.first().map(String::as_str) == Some("--") {
        words.remove(0);
    }
    let cmd = match words.len() {
        0 => j.meta.cmd.clone(),
        1 => words[0].clone(),
        _ => words::join_args(&words),
    };
    std::env::set_current_dir(&j.meta.cwd).map_err(|_| format!("its directory {} is gone", j.meta.cwd))?;
    start(j.name(), &cmd, None, j.meta.session.clone(), a.follow)
}

pub fn rm(a: RmArgs) -> Res<i32> {
    if a.ended == !a.names.is_empty() {
        return Err("give job names or --ended, not both".into());
    }
    if a.older_than.is_some() && !a.ended {
        return Err("--older-than goes with --ended".into());
    }
    let js: Vec<Job> = if a.ended {
        let cutoff = now() - a.older_than.unwrap_or(0.0) * 86400.0;
        core::jobs(Some(&core::project_dir(&core::here()))).into_iter()
            .filter(|j| j.state == State::Broken || (j.state.ended() && j.ended_at().unwrap_or(0.0) <= cutoff))
            .collect()
    } else {
        a.names.iter().map(|n| core::resolve(n).map(|d| core::load(&d))).collect::<Res<_>>()?
    };
    let live: Vec<String> = js.iter().filter(|j| j.state.live()).map(|j| format!("{} ({}) is {}", j.name(), j.id, j.state.word())).collect();
    if !live.is_empty() {
        return Err(format!("{}; stop it first. Nothing was deleted", live.join(", ")));
    }
    for j in &js {
        tmux::kill_window(&j.id);
        std::fs::remove_dir_all(&j.dir).map_err(|e| e.to_string())?;
        emit(&j.project, &j.meta, core::actor(), "removed", serde_json::json!({}));
    }
    let names: Vec<String> = js.iter().map(|j| format!("{} ({})", j.name(), j.id)).collect();
    println!("deleted {} job(s){}", js.len(), if names.is_empty() { String::new() } else { format!(": {}", names.join(", ")) });
    Ok(0)
}

pub fn help(topic: Option<&str>) -> Res<i32> {
    let text = match topic {
        None => {
            use clap::CommandFactory;
            let _ = crate::Cli::command().print_long_help();
            return Ok(0);
        }
        Some("wait") => format!("\
job wait NAME [-m REGEX [-a LINE]] [-i SEC] [-t SEC] [-n N] [--json]

Blocks until the job needs you, then prints a report: what happened, where, the output around it numbered like
cat -n, and the commands you are likely to need next. With no options it returns when the job ends, asks for input
or stalls. An ask or a stall is reported once: waiting again waits for what comes after it. Run it in the
background so that you are woken (Claude Code, OpenCode); elsewhere run it in the foreground with -t below your
tool's time limit and repeat.

  -m REGEX   return when a line of output matches (lines after -a LINE); the report marks the line with '>'
  -i SEC     return when there has been no new output for SEC seconds
  -t SEC     return after SEC seconds, to check in
  --json     one JSON object; its \"why\" is one of ended, match, asking, stalled, idle, timeout, gone

{}", crate::EXIT_TABLE),
        Some("report") => "\
A command reports progress for the user's view (job top) by writing lines to the file $JOB_REPORT, which never
reach its output:

  echo \"progress $i $n steps\" >> \"$JOB_REPORT\"

or by printing the same lines with a `::job ` prefix (they stay in the terminal; job wait and job log skip them):

  ::job progress DONE TOTAL [UNIT]    or  ::job progress 42%    or  ::job progress 0.42
  ::job eta SECONDS|1h2m|1:02:03      ::job rate N
  ::job metric NAME VALUE             e.g. ::job metric loss 0.314 (job top draws a sparkline)
  ::job phase TEXT                    ::job url URL                ::job artifact PATH

Without them, progress is read from ordinary output (N%, a/b sizes, step N/M, ETA), the same way for every tool.".into(),
        Some("files") => format!("\
Everything lives under {}/ (JOB_HOME overrides):
  projects/<project>/events                 the project's events, JSONL (a project is a git work tree, else a directory)
  projects/<project>/<id>/meta.json         what to run (job run)          out.log   the terminal's bytes (tmux)
  projects/<project>/<id>/run.json          how it runs                    status.json  progress, asking, stalled
  projects/<project>/<id>/exit.json         how it ended                   stop.json    who stopped it (job stop)
  errors.log                                errors caught at boundaries (hooks, the recorder)
run.json, status.json and exit.json are written by the job's recorder, which runs in its terminal; there is no
daemon. Jobs are kept until `job rm`; an ended job's terminal closes after a day (out.log has all of it).",
            tilde(&core::home().to_string_lossy())),
        Some(t) => return Err(format!("no help topic {t}; topics: wait, report, files")),
    };
    println!("{text}");
    Ok(0)
}
