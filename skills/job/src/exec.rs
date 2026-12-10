//! `job __exec DIR`: the recorder. Runs inside the job's tmux pane: copies the pane to out.log, runs the command,
//! watches it (progress, asking, stalled → status.json) and records how it ended (exit.json). When the command's
//! shell ends, whatever it left running is stopped too, so a job never leaves processes behind.
//! Writes run.json, status.json and exit.json, and nothing else; appends asking / stalled / ended events.

use crate::core::{self, emit, now, write_json, Exit, Meta, Progress, Run, Status, Stop};
use crate::progress::{self, Fact, Sample, Tracker};
use crate::{sys, tmux, words};
use std::collections::{BTreeMap, VecDeque};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

const ASK_QUIET: f64 = 5.0;
const FRESH: f64 = 120.0;

static HUNG_UP: AtomicBool = AtomicBool::new(false);

extern "C" fn noop(_: libc::c_int) {}

/// The terminal closed: the kernel told only us, the session leader. Like a shell, pass it on to the job.
extern "C" fn hangup(_: libc::c_int) {
    if !HUNG_UP.swap(true, Ordering::SeqCst) {
        unsafe { libc::killpg(libc::getpgrp(), libc::SIGHUP) };
    }
}

fn say(text: &str) {
    let mut out = std::io::stdout();
    let _ = writeln!(out, "{text}");
    let _ = out.flush();
}

pub fn main(dir: &Path) -> i32 {
    match run(dir) {
        Ok(code) => code,
        Err(e) => {
            core::log_error(&format!("job __exec {}", dir.display()), &e);
            say(&format!("job: {e}"));
            127
        }
    }
}

fn shell_argv(shell: &str, cmd: &str) -> Vec<String> {
    let base = Path::new(shell).file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
    let mut v = vec![];
    if matches!(base.as_str(), "bash" | "zsh" | "ksh") {
        v.extend(["-o".into(), "pipefail".into()]); // `make | tail` fails when make does
    }
    v.extend(["-c".into(), cmd.into()]);
    v
}

fn run(dir: &Path) -> Result<i32, String> {
    let meta: Meta = core::read_json(&dir.join("meta.json"))?.ok_or("no meta.json")?;
    let env_path = dir.join("env.json");
    let mut env: BTreeMap<String, String> =
        core::read_json(&env_path)?.unwrap_or_else(|| std::env::vars().collect());
    let _ = std::fs::remove_file(&env_path);
    for k in ["TERM", "TMUX", "TMUX_PANE"] {
        if let Ok(v) = std::env::var(k) {
            env.insert(k.into(), v);
        }
    }
    for k in ["COLUMNS", "LINES"] {
        env.remove(k);
    }
    for k in ["PAGER", "GIT_PAGER", "SYSTEMD_PAGER", "MANPAGER"] {
        env.insert(k.into(), "cat".into()); // a pager would wait forever
    }
    env.insert("JOB_ID".into(), meta.id.clone());
    env.insert("JOB_NAME".into(), meta.name.clone());
    // progress for the user's view only: lines written here never reach the output
    env.insert("JOB_REPORT".into(), dir.join("report").to_string_lossy().into_owned());

    let log = dir.join("out.log");
    let pane = std::env::var("TMUX_PANE").unwrap_or_default();
    if !pane.is_empty() {
        tmux::pipe_to(&pane, &log.to_string_lossy())?;
    }
    sys::become_reaper();
    unsafe {
        libc::signal(libc::SIGINT, noop as *const () as libc::sighandler_t); // a handler, not SIG_IGN: the child gets defaults
        libc::signal(libc::SIGTERM, noop as *const () as libc::sighandler_t);
        libc::signal(libc::SIGHUP, hangup as *const () as libc::sighandler_t);
    }
    let shell = if meta.shell.is_empty() { "/bin/sh".to_string() } else { meta.shell.clone() };
    let started = now();
    let me = std::process::id() as i32;
    let pgid = unsafe { libc::getpgrp() };
    write_json(&dir.join("run.json"), &Run { pane: Some(pane.clone()).filter(|p| !p.is_empty()), pid: me, pgid, started })?;

    let child = Command::new(&shell).args(shell_argv(&shell, &meta.cmd)).env_clear().envs(&env)
        .current_dir(&meta.cwd).spawn();
    let raw = match child {
        Ok(c) => {
            let pid = c.id() as i32;
            std::mem::forget(c); // reaped below with waitpid
            let quit = Arc::new(AtomicBool::new(false));
            let mon = {
                let (dir, meta, quit) = (dir.to_path_buf(), meta.clone(), quit.clone());
                std::thread::spawn(move || Monitor::new(dir, meta, started, pgid, me).run(&quit))
            };
            let st = wait_for(pid);
            quit.store(true, Ordering::SeqCst);
            let _ = mon.join();
            st
        }
        Err(e) => {
            say(&format!("job: cannot run {shell}: {e}"));
            127 << 8
        }
    };
    let (code, sig) = if libc::WIFSIGNALED(raw) {
        let s = libc::WTERMSIG(raw);
        (128 + s, s)
    } else {
        (libc::WEXITSTATUS(raw), 0)
    };
    let leftovers = stop_leftovers(me, pgid);
    let ended = now();
    let stop: Option<Stop> = core::read_json(&dir.join("stop.json")).ok().flatten();
    let ex0 = Exit { code, signal: sig, ended, by: stop.as_ref().map(|s| s.by.clone()), error: String::new(), leftovers };
    let mut line = format!("\n[job] {}: {}", stop.as_ref().map_or("ended".into(), |s| format!("stopped by {}", s.by)),
                           words::exit_words(&ex0));
    if leftovers > 0 {
        line += &format!(" (stopped {leftovers} process{} it left running)", if leftovers == 1 { "" } else { "es" });
    }
    say(&line);
    settle(&log);
    if !pane.is_empty() {
        tmux::unpipe(&pane);
    }
    let error = if code == 0 { String::new() } else { error_line(dir) };
    let ex = Exit { error: error.clone(), ..ex0 };
    write_json(&dir.join("exit.json"), &ex)?;
    let took = words::dur(ended - started);
    emit(&dir.parent().unwrap(), &meta, "system", "ended", serde_json::json!({
        "code": code, "signal": sig, "by": ex.by, "error": error, "took": took}));
    Ok(code)
}

/// The command's wait status. On Linux this process adopts orphans too: reap them along the way.
fn wait_for(pid: i32) -> i32 {
    let mut st = 0;
    loop {
        let r = unsafe { libc::waitpid(if sys::reaper() { -1 } else { pid }, &mut st, 0) };
        if r == pid {
            return st;
        }
        if r < 0 && std::io::Error::last_os_error().raw_os_error() != Some(libc::EINTR) {
            return 0;
        }
    }
}

/// The processes the command left running: SIGTERM, then SIGKILL after 3 s. Returns how many there were.
fn stop_leftovers(me: i32, pgid: i32) -> usize {
    let left = sys::job_procs(&sys::procs(), me, pgid);
    if left.is_empty() {
        return 0;
    }
    for p in &left {
        sys::kill(p.pid, libc::SIGCONT);
        sys::kill(p.pid, libc::SIGTERM);
    }
    for i in 0..40 {
        reap();
        let still = sys::job_procs(&sys::procs(), me, pgid);
        if still.is_empty() {
            break;
        }
        if i == 30 {
            for p in &still {
                sys::kill(p.pid, libc::SIGKILL);
            }
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    reap();
    left.len()
}

fn reap() {
    let mut st = 0;
    while unsafe { libc::waitpid(-1, &mut st, libc::WNOHANG) } > 0 {}
}

/// Wait until pipe-pane has copied everything: readers that see exit.json must see all of the output.
fn settle(log: &Path) {
    let mut last = u64::MAX;
    for _ in 0..14 {
        let size = std::fs::metadata(log).map(|m| m.len()).unwrap_or(0);
        if size == last {
            return;
        }
        last = size;
        std::thread::sleep(Duration::from_millis(150));
    }
}

fn error_line(dir: &Path) -> String {
    let re = regex::Regex::new(r"(?i)error|fail|exception|traceback|killed|denied|not found|no such").unwrap();
    let lines: Vec<String> = core::log_tail(dir, 65536).into_iter()
        .filter(|l| !l.trim().is_empty() && !l.starts_with("[job] ")).collect();
    let lines = &lines[lines.len().saturating_sub(60)..];
    let l = lines.iter().rev().find(|l| re.is_match(l)).or(lines.last()).cloned().unwrap_or_default();
    l.trim().chars().take(300).collect()
}

// ------------------------------------------------------------------ watching the command while it runs
struct Monitor {
    dir: PathBuf,
    meta: Meta,
    started: f64,
    pgid: i32,
    me: i32,
    pos: u64,
    partial: Vec<u8>,
    report_pos: u64,
    tail: VecDeque<String>,
    out_at: f64,
    active_at: f64,
    cpu: Option<f64>,
    tracker: Tracker,
    reported: Option<(f64, Sample)>,
    eta: Option<(f64, f64)>,
    rate: Option<(f64, f64)>,
    asked: Option<(f64, String)>,
    st: Status,
    written: Option<Status>,
}

impl Monitor {
    fn new(dir: PathBuf, meta: Meta, started: f64, pgid: i32, me: i32) -> Self {
        Monitor { dir, meta, started, pgid, me, pos: 0, partial: vec![], report_pos: 0,
                  tail: VecDeque::new(), out_at: started, active_at: started, cpu: None, tracker: Tracker::default(),
                  reported: None, eta: None, rate: None, asked: None, st: Status::default(), written: None }
    }

    fn run(mut self, quit: &AtomicBool) {
        let poll = core::env_f("JOB_POLL", 1.0).max(0.1);
        while !quit.load(Ordering::SeqCst) {
            if let Err(e) = self.tick(poll) {
                core::log_error(&format!("job __exec {}", self.meta.id), &e);
            }
            for _ in 0..((poll / 0.1) as u32).max(1) {
                if quit.load(Ordering::SeqCst) {
                    return;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
        }
    }

    fn read(&mut self, now: f64) {
        let Ok(mut f) = std::fs::File::open(self.dir.join("out.log")) else { return };
        let _ = f.seek(SeekFrom::Start(self.pos));
        let mut data = vec![];
        let _ = f.take(64 << 20).read_to_end(&mut data);
        if data.is_empty() {
            return;
        }
        self.pos += data.len() as u64;
        self.out_at = now;
        self.partial.extend(data);
        while let Some(i) = self.partial.iter().position(|&b| b == b'\n') {
            let raw: Vec<u8> = self.partial.drain(..=i).collect();
            let line = core::clean_line(&raw);
            self.fact(&line, now);
            self.tail.push_back(line);
            if self.tail.len() > 200 {
                self.tail.pop_front();
            }
        }
    }

    /// Lines a script wrote to $JOB_REPORT: `progress 3 10 files`, `metric loss 0.3`, … (with or without `::job`).
    fn read_report(&mut self, now: f64) {
        let Ok(mut f) = std::fs::File::open(self.dir.join("report")) else { return };
        let _ = f.seek(SeekFrom::Start(self.report_pos));
        let mut data = vec![];
        let _ = f.take(1 << 20).read_to_end(&mut data);
        let Some(end) = data.iter().rposition(|&b| b == b'\n') else { return };
        self.report_pos += end as u64 + 1;
        for line in String::from_utf8_lossy(&data[..=end]).lines() {
            let line = line.trim();
            if !line.is_empty() {
                let line = if line.starts_with("::job ") { line.to_string() } else { format!("::job {line}") };
                self.fact(&line, now);
            }
        }
    }

    fn fact(&mut self, line: &str, now: f64) {
        let Some(f) = progress::parse_directive(line) else { return };
        match f {
            Fact::Progress(s) => self.reported = Some((now, s)),
            Fact::Eta(v) => self.eta = Some((now, v)),
            Fact::Rate(v) => self.rate = Some((now, v)),
            Fact::Metric(k, v) => {
                let h = self.st.metrics.entry(k).or_default();
                h.push(((now * 10.0).round() / 10.0, v));
                if h.len() > 120 {
                    h.remove(0);
                }
            }
            Fact::Phase(p) => self.st.phase = Some(p),
            Fact::Url(u) => push_unique(&mut self.st.urls, u),
            Fact::Artifact(a) => push_unique(&mut self.st.artifacts, a),
            Fact::Asking(a) => self.asked = Some((now, a)),
        }
    }

    fn visible(&self) -> String {
        let p = core::clean_line(&self.partial);
        if !p.trim().is_empty() {
            return p;
        }
        self.tail.iter().rev().find(|l| !l.trim().is_empty()).cloned().unwrap_or_default()
    }

    fn tick(&mut self, poll: f64) -> Result<(), String> {
        let now = now();
        let before = self.pos;
        self.read(now);
        let reported = self.report_pos;
        self.read_report(now);
        let procs = sys::job_procs(&sys::procs(), self.me, self.pgid);
        let cpu: f64 = procs.iter().map(|p| p.cpu).sum();
        let busy = self.cpu.map_or(false, |c| cpu - c > 0.02 * poll);
        self.cpu = Some(cpu);
        if busy || self.pos > before || self.report_pos > reported {
            self.active_at = now;
        }
        let paused = !procs.is_empty() && procs.iter().all(|p| p.state == 'T');
        let visible = self.visible();
        let at_prompt = !visible.is_empty() && progress::prompt(&visible);
        let quiet = now - self.active_at.max(self.out_at);
        let mut asking = (!paused && at_prompt && quiet > ASK_QUIET)
            .then(|| visible.chars().rev().take(200).collect::<Vec<_>>().into_iter().rev().collect::<String>());
        if let Some((t, a)) = &self.asked {
            if *t >= self.out_at - 1.0 {
                asking = Some(a.clone());
            }
        }
        let stall = core::env_f("JOB_STALL", 180.0);
        let stalled = !paused && asking.is_none() && !at_prompt && !progress::serves(&self.meta.cmd)
            && now - self.active_at > stall && now - self.started > stall;
        let pd = self.dir.parent().unwrap().to_path_buf();
        if asking.is_some() && asking != self.st.asking {
            self.st.asking_since = Some(now);
            let text = asking.clone().unwrap();
            emit(&pd, &self.meta, "system", "asking", serde_json::json!({"text": text}));
        } else if asking.is_none() {
            self.st.asking_since = None;
        }
        self.st.asking = asking;
        if stalled && self.st.stalled_since.is_none() {
            self.st.stalled_since = Some(now);
            let q = (now - self.active_at).round();
            emit(&pd, &self.meta, "system", "stalled", serde_json::json!({"quiet": q, "last": visible}));
        } else if !stalled {
            self.st.stalled_since = None;
        }
        self.progress(now);
        self.st.active_at = (self.active_at * 10.0).round() / 10.0;
        let mut key = self.st.clone();
        key.active_at = 0.0;
        key.updated = 0.0;
        if self.written.as_ref() != Some(&key) || now - self.st.updated > 30.0 {
            self.st.updated = (now * 10.0).round() / 10.0;
            write_json(&self.dir.join("status.json"), &self.st)?;
            self.written = Some(key);
        }
        Ok(())
    }

    fn progress(&mut self, now: f64) {
        let s = match &self.reported {
            Some((t, s)) if now - t < FRESH => Some(s.clone()),
            _ => {
                let mut lines: Vec<String> = self.tail.iter().cloned().collect();
                if !self.partial.is_empty() {
                    lines.push(core::clean_line(&self.partial));
                }
                progress::parse_heuristic(&lines)
            }
        };
        let Some(s) = s else {
            self.st.progress = None;
            self.st.eta = None;
            self.st.rate = None;
            return;
        };
        self.tracker.add(&s, now);
        let fresh = |v: &Option<(f64, f64)>| v.filter(|(t, _)| now - t < FRESH).map(|(_, v)| v);
        self.st.eta = fresh(&self.eta).or(s.eta).or_else(|| self.tracker.eta(&s)).map(f64::round);
        self.st.rate = fresh(&self.rate).or_else(|| self.tracker.rate());
        let frac = if s.total > 0.0 { (s.done / s.total).min(1.0) } else { 0.0 };
        self.st.progress = Some(Progress { done: s.done, total: s.total, unit: s.unit.clone(), frac,
                                           detail: progress::detail(&s) });
    }
}

fn push_unique(v: &mut Vec<String>, s: String) {
    if !v.contains(&s) {
        v.push(s);
        if v.len() > 10 {
            v.remove(0);
        }
    }
}

/// `job __adopt DIR`: watch a job whose recorder is from an earlier version (it still records the end), so that it
/// gets progress, asking and stalled like any other. Leaves the command and its recorder alone.
pub fn adopt(dir: &Path) -> i32 {
    let Ok(Some(meta)) = core::read_json::<Meta>(&dir.join("meta.json")) else { return 1 };
    let Ok(Some(run)) = core::read_json::<Run>(&dir.join("run.json")) else { return 1 };
    let mut m = Monitor::new(dir.to_path_buf(), meta, run.started, run.pgid, run.pid);
    // what happened before we looked is unknown: count from now, or a quiet past would read as a stall
    m.active_at = core::now();
    m.out_at = m.active_at;
    m.pos = std::fs::metadata(dir.join("out.log")).map(|x| x.len()).unwrap_or(0).saturating_sub(65536);
    let poll = core::env_f("JOB_POLL", 1.0).max(0.1);
    while !dir.join("exit.json").exists() && core::pid_alive(run.pid) {
        if let Err(e) = m.tick(poll) {
            core::log_error(&format!("job __adopt {}", m.meta.id), &e);
        }
        std::thread::sleep(Duration::from_secs_f64(poll));
    }
    0
}
