//! `job wait`: blocks until the job needs you. Reads the job's files; the only one it writes is seen.json, so that an
//! ask or a stall is reported once and the next wait waits for what comes after it.

use crate::cli::{ref_for, report};
use crate::core::{self, now, Job, Res, State};
use crate::words::{dur, quote, summary};
use crate::WaitArgs;
use serde::{Deserialize, Serialize};
use std::io::{Read, Seek, SeekFrom};
use std::time::Duration;

#[derive(Serialize, Deserialize, Default)]
struct Seen {
    asking_since: Option<f64>,
    stalled_since: Option<f64>,
}

struct Scan {
    pos: u64,
    partial: Vec<u8>,
    n: usize,
}

impl Scan {
    /// The first line after `after` that matches, as (number, text); the partial last line included.
    fn next(&mut self, j: &Job, re: &regex::Regex, after: usize) -> Option<(usize, String)> {
        if let Ok(mut f) = std::fs::File::open(j.out_log()) {
            let _ = f.seek(SeekFrom::Start(self.pos));
            let mut data = vec![];
            let _ = f.read_to_end(&mut data);
            self.pos += data.len() as u64;
            self.partial.extend(data);
        }
        while let Some(i) = self.partial.iter().position(|&b| b == b'\n') {
            let raw: Vec<u8> = self.partial.drain(..=i).collect();
            self.n += 1;
            let line = core::clean_line(&raw);
            if self.n > after && re.is_match(&line) {
                return Some((self.n, line));
            }
        }
        let line = core::clean_line(&self.partial);
        (self.n + 1 > after && !line.is_empty() && re.is_match(&line)).then(|| (self.n + 1, line))
    }
}

pub fn wait(a: WaitArgs) -> Res<i32> {
    let mut j = core::need(&a.name)?;
    let re = a.pattern.as_deref().map(regex::Regex::new).transpose().map_err(|e| format!("bad -m pattern: {e}"))?;
    let again = format!("job {}", std::env::args().skip(1).map(|s| quote(&s)).collect::<Vec<_>>().join(" "));
    let seen_path = j.dir.join("seen.json");
    let poll = core::env_f("JOB_POLL", 0.5).clamp(0.05, 2.0);
    let start = now();
    let mut scan = Scan { pos: 0, partial: vec![], n: 0 };
    loop {
        if !j.dir.is_dir() {
            println!("{}: gone. Its files were deleted.", j.name());
            return Ok(core::GONE);
        }
        if j.state.ended() {
            return Ok(finish_ended(&a, &j, re.as_ref()));
        }
        if let Some(re) = &re {
            if let Some((n, _)) = scan.next(&j, re, a.after) {
                let pat = a.pattern.as_deref().unwrap();
                let hints = [vec![format!("next match: job wait {} -m {} -a {n}", ref_for(&j), quote(pat))], hints_running(&j, &again)].concat();
                return Ok(out(&a, &j, &format!("matched /{pat}/ at line {n}; {}", summary(&j)), 0, "match", Some(n), &hints));
            }
        }
        let mut seen: Seen = core::read_json(&seen_path).ok().flatten().unwrap_or_default();
        if let (Some(text), Some(since)) = (j.asking(), j.status.asking_since) {
            if seen.asking_since != Some(since) {
                seen.asking_since = Some(since);
                let _ = core::write_json(&seen_path, &seen);
                return Ok(out(&a, &j, &format!("asks for input: {text}"), core::TIMEOUT, "asking", None, &hints_standing(&j, &again, true)));
            }
        }
        if let Some(since) = j.status.stalled_since.filter(|_| j.stalled()) {
            if seen.stalled_since != Some(since) {
                seen.stalled_since = Some(since);
                let _ = core::write_json(&seen_path, &seen);
                let what = format!("stalled: no output and no CPU for {}", dur(now() - j.status.active_at));
                return Ok(out(&a, &j, &what, core::TIMEOUT, "stalled", None, &hints_standing(&j, &again, false)));
            }
        }
        let t = now();
        if let Some(idle) = a.idle {
            let last = core::mtime(&j.out_log()).unwrap_or(0.0).max(start);
            if t - last >= idle {
                return Ok(out(&a, &j, &format!("no new output for {}; {}", dur(t - last), summary(&j)), core::TIMEOUT, "idle", None, &hints_running(&j, &again)));
            }
        }
        if let Some(to) = a.timeout {
            if t - start >= to {
                return Ok(out(&a, &j, &format!("waited {}; {}", dur(to), summary(&j)), core::TIMEOUT, "timeout", None, &hints_running(&j, &again)));
            }
        }
        std::thread::sleep(Duration::from_secs_f64(poll));
        j = core::load(&j.dir);
    }
}

fn hints_running(j: &Job, again: &str) -> Vec<String> {
    let r = ref_for(j);
    vec![format!("look: job log {r} · answer: job send {r} y · interrupt: job send {r} --keys C-c · stop: job stop {r}"),
         format!("keep waiting: {again}")]
}

fn hints_standing(j: &Job, again: &str, asking: bool) -> Vec<String> {
    let r = ref_for(j);
    let first = if asking {
        format!("you answer: job send {r} y · the user answers (always for a password): job attach {r}")
    } else {
        format!("look: job log {r} · interrupt: job send {r} --keys C-c")
    };
    vec![format!("{first} · stop: job stop {r}"), format!("then wait for what comes after it, in the background: {again}")]
}

fn finish_ended(a: &WaitArgs, j: &Job, re: Option<&regex::Regex>) -> i32 {
    if j.state == State::Lost || j.state == State::Broken {
        return out(a, j, &summary(j), core::GONE, "gone", None, &[]);
    }
    let hints = [format!("run again: job rerun {}", ref_for(j))];
    if let Some(re) = re {
        // a match in the final output still counts as a match
        let lines = core::log_lines(&j.dir);
        if let Some(i) = (a.after..lines.len()).find(|&i| re.is_match(&lines[i])) {
            let pat = a.pattern.as_deref().unwrap();
            return out(a, j, &format!("matched /{pat}/ at line {}; since then: {}", i + 1, summary(j)), 0, "match", Some(i + 1), &hints);
        }
    }
    out(a, j, &summary(j), j.exit.as_ref().map_or(1, |e| e.code), "ended", None, &hints)
}

/// why, one word for programs: ended, match, asking, stalled, idle, timeout or gone.
fn out(a: &WaitArgs, j: &Job, event: &str, status: i32, why: &str, mark: Option<usize>, hints: &[String]) -> i32 {
    if a.json {
        println!("{}", serde_json::json!({"why": why, "event": event, "status": status, "id": j.id, "name": j.name(),
                                          "state": j.state.word(), "line": mark, "exit": j.exit,
                                          "progress": j.status.progress}));
    } else {
        report(j, event, a.lines, mark, hints);
    }
    status
}
