//! `job hook pre|session|prompt|stop|statusline`: Claude Code's side of job. Reads hook JSON on stdin.
//!
//!   pre         PreToolUse(Bash): background commands and ones known to take long become `job run -f`
//!   session     SessionStart: one line with this project's live jobs
//!   prompt      UserPromptSubmit: one line with what changed since the last prompt, or nothing
//!   stop        Stop: one reminder of running jobs that nothing will wake the agent for; waiting stays its choice
//!   statusline  one colored line of live and just-ended jobs
//!
//! A hook must never break Claude Code: errors go to errors.log, it prints nothing and exits 0. JOB_NO_WRAP=1 turns
//! rewriting off. Writes only its own files, hooks/<session>.json and hooks/<session>.told.json.

use crate::core::{self, now, EventReader, Job, State};
use crate::words::{dur, exit_words, glyph, slug_cut, summary, tilde};
use regex::Regex;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::LazyLock;

static SKIP: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\s*(sleep|tail|watch|until|while|wait)\b").unwrap());
// `job` as a command anywhere (`cd x && job wait y`): wrapping it would make a job that only runs job
static CALLS_JOB: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(^|[;&|(`{]|\$\(|\b(then|do|else)\s)\s*(\S*/)?job(\s|$)").unwrap());
static LONG: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(^|[;&|({\n]\s*|\b(then|do|else)\s+)(sudo\s+(-\S+\s+)*|env\s+(\w+=\S*\s+)*|time\s+|nice\s+)?(",
        r"uv (pip install|sync|add|tool install)|pip3? install|python3? -m pip install|(npm|pnpm) (i|install|ci)\b",
        r"|apt(-get)? (install|upgrade|full-upgrade|dist-upgrade)|brew (install|upgrade)|cargo (build|install)|make\b|cmake --build",
        r"|ninja\b|go build|docker (build|pull)|aria2c|wget|curl\b[^;&|\n]*\s(-[A-Za-z]*[oO]|--output|--remote-name)\b",
        r"|hf download|huggingface-cli download",
        r"|git clone|rsync|yt-dlp|ollama pull|accelerate launch|torchrun|python3? (\S*/)?[^\s/]*train[^\s/]*\.py)"))
    .unwrap()
});
static HEREDOC: LazyLock<Regex> = LazyLock::new(|| Regex::new(r#"^<<(-?)\s*(['"]?)([A-Za-z_][A-Za-z0-9_]*)['"]?"#).unwrap());
const WRAPPERS: &[&str] = &["sudo", "nohup", "nice", "ionice", "time", "env", "exec", "stdbuf", "timeout", "command"];

pub fn main(what: &str) -> i32 {
    std::panic::set_hook(Box::new(|_| {}));
    let what = what.to_string();
    let res = std::panic::catch_unwind(|| -> Result<(), String> {
        if what == "statusline" {
            let line = status_line();
            if !line.is_empty() {
                println!("{line}");
            }
            return Ok(());
        }
        let mut input = String::new();
        let _ = std::io::stdin().read_to_string(&mut input);
        let data: Value = serde_json::from_str(&input).unwrap_or(json!({}));
        let data = if data.is_object() { data } else { json!({}) };
        match what.as_str() {
            "pre" => pre(&data),
            "session" => session(&data),
            "prompt" => prompt(&data),
            "stop" => stop(&data),
            _ => Err(format!("unknown hook {what}")),
        }
    });
    match res {
        Ok(Ok(())) => {}
        Ok(Err(e)) => core::log_error(&format!("job hook {what}"), &e),
        Err(p) => {
            let msg = p.downcast_ref::<String>().cloned().or_else(|| p.downcast_ref::<&str>().map(|s| s.to_string()));
            core::log_error(&format!("job hook {what}"), &format!("panic: {}", msg.unwrap_or_default()));
        }
    }
    0
}

fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v.get(k).and_then(Value::as_str).unwrap_or("")
}

/// The command with its data blanked out: quoted strings, heredoc bodies, comments and escapes. What is left is
/// what the shell runs as commands, so `echo "pip install x"` or a heredoc mentioning make is not a long command.
pub fn code_only(cmd: &str) -> String {
    let c: Vec<char> = cmd.chars().collect();
    let (n, mut i) = (c.len(), 0);
    let mut out = String::new();
    let mut pending: Vec<(String, bool)> = vec![];
    while i < n {
        let ch = c[i];
        let rest: String = c[i..n.min(i + 80)].iter().collect();
        if ch == '\\' {
            out.push_str("  ");
            i += 2;
        } else if ch == '\'' {
            i = c[i + 1..].iter().position(|&x| x == '\'').map_or(n, |j| i + 1 + j + 1);
            out.push_str("''");
        } else if ch == '"' {
            let mut j = i + 1;
            while j < n && c[j] != '"' {
                j += if c[j] == '\\' { 2 } else { 1 };
            }
            i = j + 1;
            out.push_str("\"\"");
        } else if ch == '#' && (i == 0 || " \t\n;&|(".contains(c[i - 1])) {
            i = c[i..].iter().position(|&x| x == '\n').map_or(n, |j| i + j);
        } else if rest.starts_with("<<") && !rest.starts_with("<<<") && HEREDOC.is_match(&rest) {
            let m = HEREDOC.captures(&rest).unwrap();
            pending.push((m[3].to_string(), &m[1] == "-"));
            out.push_str("<<EOF");
            i += m[0].chars().count();
        } else if ch == '\n' && !pending.is_empty() {
            out.push('\n');
            i += 1;
            for (word, dash) in pending.drain(..) {
                while i < n {
                    let j = c[i..].iter().position(|&x| x == '\n').map_or(n, |k| i + k);
                    let line: String = c[i..j].iter().collect();
                    i = j + 1;
                    if (if dash { line.trim_start_matches('\t') } else { &line }) == word {
                        break;
                    }
                }
            }
        } else {
            out.push(ch);
            i += 1;
        }
    }
    out
}

/// 'cd x && uv run train.py --cfg a' -> 'uv-train.py'.
pub fn auto_name(cmd: &str) -> String {
    let split = Regex::new(r"&&|\|\||;|\||\n").unwrap();
    for part in split.split(cmd).map(str::trim) {
        let mut words: Vec<&str> = part.split_whitespace().collect();
        let flag = Regex::new(r"^(-\S+|\d+[smhd]?)$").unwrap();
        let assign = Regex::new(r"^\w+=").unwrap();
        while let Some(w) = words.first() {
            if WRAPPERS.contains(w) || assign.is_match(w) || flag.is_match(w) {
                words.remove(0);
            } else {
                break;
            }
        }
        let Some(first) = words.first() else { continue };
        if ["cd", "export", "source", ".", "set", "echo", "mkdir", "printf", "true"].contains(first) {
            continue;
        }
        let prog = Path::new(first.trim_matches(['\'', '"'])).file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
        let mut rest: Vec<&str> = words[1..].iter().copied().filter(|w| !w.starts_with('-')).collect();
        if prog == "uv" && rest.first() == Some(&"run") {
            rest.remove(0);
        }
        let arg = rest.first().map(|r| {
            let r = r.trim_matches(['\'', '"']).trim_end_matches('/');
            let r = r.split('?').next().unwrap_or("");
            Path::new(r).file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default()
        }).unwrap_or_default();
        let name = if arg.is_empty() { prog } else { format!("{prog}-{arg}") };
        return slug_cut(&name, 28);
    }
    "job".into()
}

fn pre(data: &Value) -> Result<(), String> {
    let ti = data.get("tool_input").cloned().unwrap_or(json!({}));
    let cmd = s(&ti, "command");
    if s(data, "tool_name") != "Bash" || cmd.trim().is_empty() || SKIP.is_match(cmd)
        || std::env::var("JOB_NO_WRAP").as_deref() == Ok("1") {
        return Ok(());
    }
    let bare = code_only(cmd);
    if CALLS_JOB.is_match(&bare) {
        return Ok(());
    }
    let background = ti.get("run_in_background").and_then(Value::as_bool).unwrap_or(false);
    if !background && !LONG.is_match(&bare) {
        return Ok(());
    }
    let desc = s(&ti, "description").trim();
    let name = Some(slug_cut(desc, 28)).filter(|n| !desc.is_empty() && n != "job").unwrap_or_else(|| auto_name(cmd));
    let id = core::new_id(&name);
    let session: String = s(data, "session_id").chars().take(8).collect();
    let exe = std::env::current_exe().map_err(|e| e.to_string())?.to_string_lossy().into_owned();
    let mut new_cmd = format!("{} run -f --id {id} ", crate::words::quote(&exe));
    if !session.is_empty() {
        new_cmd += &format!("--session {session} ");
    }
    new_cmd += &format!("{name} -- {}", crate::words::quote(cmd));
    let mut new = ti.clone();
    new["command"] = json!(new_cmd);
    println!("{}", json!({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "updatedInput": new,
        "additionalContext": format!("Runs as job {name} ({id}): the user sees it in `job top`, it survives this session \
and a Bash timeout (that only stops following). `job wait {name}`, `job log {name}`, `job send {name} y`, `job stop {name}`.")}}));
    Ok(())
}

// ------------------------------------------------------------------ what changed since the last prompt
fn cursor_path(session: &str) -> PathBuf {
    core::home().join("hooks").join(format!("{}.json", core::slug(if session.is_empty() { "none" } else { session })))
}

#[derive(serde::Serialize, serde::Deserialize, Default)]
struct Cursors {
    t: f64,
    pos: BTreeMap<String, (u64, u64)>,
}

/// Event readers positioned after what this session has seen. A project that appeared since is read in full.
fn readers(session: &str, fresh: bool) -> (f64, BTreeMap<PathBuf, EventReader>) {
    let c: Cursors = if fresh {
        Cursors { t: now(), ..Default::default() }
    } else {
        core::read_json(&cursor_path(session)).ok().flatten().unwrap_or(Cursors { t: now(), ..Default::default() })
    };
    let mut out = BTreeMap::new();
    for pd in core::project_dirs() {
        let path = core::events_path(&pd);
        let r = match c.pos.get(&pd.to_string_lossy().into_owned()) {
            Some(&(ino, pos)) => EventReader::at(path, ino, pos),
            None => {
                let new = std::fs::metadata(&pd).ok().and_then(|m| m.created().or(m.modified()).ok())
                    .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                    .map_or(true, |t| t.as_secs_f64() >= c.t - 1.0);
                EventReader::new(path, fresh || !new)
            }
        };
        out.insert(pd, r);
    }
    (c.t, out)
}

fn save(session: &str, t: f64, readers: &BTreeMap<PathBuf, EventReader>) {
    if session.is_empty() {
        return;
    }
    let c = Cursors { t, pos: readers.iter().map(|(pd, r)| (pd.to_string_lossy().into_owned(), (r.ino, r.pos))).collect() };
    let p = cursor_path(session);
    let _ = std::fs::create_dir_all(p.parent().unwrap());
    let _ = core::write_json(&p, &c);
}

fn prune_cursors() {
    let cutoff = now() - 7.0 * 86400.0;
    for p in core::listdir(&core::home().join("hooks")) {
        if core::mtime(&p).map_or(false, |m| m < cutoff) {
            let _ = std::fs::remove_file(p);
        }
    }
}

fn here_of(data: &Value) -> PathBuf {
    let cwd = s(data, "cwd");
    core::project_dir(&if cwd.is_empty() { core::here() } else { PathBuf::from(cwd) })
}

fn session(data: &Value) -> Result<(), String> {
    prune_cursors();
    let session = s(data, "session_id");
    let here = here_of(data);
    let (t, rs) = readers(session, true);
    save(session, t, &rs);
    let _ = std::fs::remove_file(told_path(session)); // waits of an earlier process are gone: remind again
    let sid: String = session.chars().take(8).collect();
    let js: Vec<Job> = core::jobs(None).into_iter()
        .filter(|j| j.state.live() && (j.project == here || (!sid.is_empty() && j.meta.session.as_deref() == Some(&sid))))
        .collect();
    if !js.is_empty() {
        let parts: Vec<String> = js.iter().take(6).map(|j| format!("{} {} {}", glyph(j), j.name(), summary(j))).collect();
        println!("Jobs still running here (`job ls`): {}", parts.join(" · "));
    }
    Ok(())
}

fn prompt(data: &Value) -> Result<(), String> {
    let session = s(data, "session_id");
    let sid: String = session.chars().take(8).collect();
    let here = here_of(data);
    let (t, mut rs) = readers(session, false);
    let mut news = vec![];
    for (pd, r) in rs.iter_mut() {
        for ev in r.read() {
            if !(*pd == here || (!sid.is_empty() && ev.session.as_deref() == Some(&sid))) {
                continue;
            }
            let d = &ev.detail;
            let ds = |k: &str| d.get(k).and_then(Value::as_str).unwrap_or("").to_string();
            let name = if ev.name.is_empty() { ev.job.clone() } else { ev.name.clone() };
            match ev.action.as_str() {
                "ended" => {
                    let code = d.get("code").and_then(Value::as_i64).unwrap_or(1) as i32;
                    let sig = d.get("signal").and_then(Value::as_i64).unwrap_or(0) as i32;
                    let ex = core::Exit { code, signal: sig, ..Default::default() };
                    let mut w = format!("{} {name} {}", if code == 0 { "✓" } else { "✗" }, if code == 0 { "done".into() } else { exit_words(&ex) });
                    if !ds("by").is_empty() {
                        w += &format!(" (stopped by {})", ds("by"));
                    }
                    if code != 0 && !ds("error").is_empty() {
                        w += &format!(": {}", ds("error").chars().take(100).collect::<String>());
                    }
                    news.push(w);
                }
                "asking" => news.push(format!("? {name} asks: {}", ds("text").chars().take(100).collect::<String>())),
                "stalled" => news.push(format!("! {name} stalled {}", dur(d.get("quiet").and_then(Value::as_f64).unwrap_or(0.0)))),
                act if ev.actor == "user" => {
                    let did = match act {
                        "stop" => "stopped",
                        "send" => "typed into",
                        "started" => "started",
                        "removed" => "deleted",
                        _ => continue,
                    };
                    news.push(format!("the user {did} {name}"));
                }
                _ => {}
            }
        }
    }
    save(session, t, &rs);
    if !news.is_empty() {
        let line = format!("Jobs since your last turn: {}", news.join(" · "));
        let short: String = line.chars().take(600).collect();
        println!("{short}{}", if line.chars().count() > 600 { " …" } else { "" });
    }
    Ok(())
}

// ------------------------------------------------------------------ the turn ends
fn told_path(session: &str) -> PathBuf {
    cursor_path(session).with_extension("told.json")
}

/// Does a background task's command name this job (`job wait NAME`, `job run -f --id ID`, a loop over `job log NAME`)?
fn names_job(cmd: &str, j: &Job) -> bool {
    cmd.split(|c: char| !(c.is_alphanumeric() || "-_.".contains(c))).any(|w| w == j.id || w == j.name())
}

/// A job of this session still runs and no background task follows it: its end, or the user's answer, would go
/// unnoticed. Said once per job and state, and never twice in a row, so deciding not to wait costs nothing more.
fn stop(data: &Value) -> Result<(), String> {
    let session = s(data, "session_id");
    let active = data.get("stop_hook_active").and_then(Value::as_bool).unwrap_or(false);
    let Some(tasks) = data.get("background_tasks").and_then(Value::as_array) else { return Ok(()) };
    if session.is_empty() || active {
        return Ok(());
    }
    let cmds: Vec<&str> = tasks.iter().filter(|t| s(t, "status") == "running").map(|t| s(t, "command")).collect();
    let sid: String = session.chars().take(8).collect();
    let mut told: BTreeMap<String, String> = core::read_json(&told_path(session)).ok().flatten().unwrap_or_default();
    let mut left = vec![];
    for j in core::jobs(None) {
        if !j.state.live() || j.meta.session.as_deref() != Some(&sid) || cmds.iter().any(|c| names_job(c, &j)) {
            continue;
        }
        let standing = j.asking().is_some() || j.stalled();
        if !standing && crate::progress::serves(&j.meta.cmd) {
            continue;
        }
        let key = format!("{:?} {:?}", j.status.asking_since.filter(|_| j.asking().is_some()), j.status.stalled_since);
        if told.get(&j.id) != Some(&key) {
            left.push(format!("{} ({})", j.name(), summary(&j)));
            told.insert(j.id.clone(), key);
        }
    }
    if left.is_empty() {
        return Ok(());
    }
    let _ = std::fs::create_dir_all(core::home().join("hooks"));
    core::write_json(&told_path(session), &told)?;
    println!("{}", json!({"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": format!(
        "Still running, and nothing will wake you for: {}. Your call: if you have something to do when it ends, or once \
the user has answered it, run `job wait NAME` as a background task; if not, just end. Don't repeat your answer.",
        left.join(" · "))}}));
    Ok(())
}

// ------------------------------------------------------------------ status line
fn status_line() -> String {
    let t = now();
    let color = |j: &Job| -> &str {
        if j.asking().is_some() || j.stalled() {
            return "38;2;243;139;168";
        }
        match j.state {
            State::Running => "38;2;203;166;247",
            State::Done => "38;2;166;227;161",
            State::Failed | State::Lost | State::Broken => "38;2;243;139;168",
            _ => "90",
        }
    };
    let mut parts = vec![];
    for j in core::jobs(None) {
        if j.state == State::Starting || j.state == State::Broken {
            continue;
        }
        if j.state.ended() && j.ended_at().map_or(true, |e| t - e > 600.0) {
            continue;
        }
        let mut bits = vec![glyph(&j).to_string(), j.name().to_string()];
        if j.state.live() {
            if let Some(p) = &j.status.progress {
                bits.push(format!("{:.0}%", p.frac * 100.0));
            }
            if j.asking().is_some() {
                bits.push("asks".into());
            } else if let Some(e) = j.status.eta {
                bits.push(dur(e));
            }
        } else if j.state == State::Done {
            bits.push(format!("done {} ago", dur(t - j.ended_at().unwrap_or(t))));
        } else {
            bits.push(j.state.word().into());
        }
        parts.push(format!("\x1b[{}m{}\x1b[0m", color(&j), bits.join(" ")));
    }
    if !core::recent_errors(t - 600.0).is_empty() {
        parts.push(format!("\x1b[38;2;243;139;168m! job errors: {}\x1b[0m", tilde(&core::errors_path().to_string_lossy())));
    }
    parts.truncate(5);
    parts.join("\x1b[90m · \x1b[0m")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn long_commands() {
        let long = |c: &str| LONG.is_match(&code_only(c));
        assert!(long("cd x && cargo build --release"));
        assert!(long("sudo apt install -y foo"));
        assert!(long("cd x && python train_lora.py --lr 1"));
        assert!(!long("echo 'pip install x'"));
        assert!(!long("cat <<EOF\nmake all\nEOF\nls"));
        assert!(!long("grep make Makefile # make"));
        assert!(CALLS_JOB.is_match(&code_only("cd x && job wait y")));
        assert!(!CALLS_JOB.is_match(&code_only("echo job done")));
    }

    #[test]
    fn names() {
        assert_eq!(auto_name("cd x && uv run train.py --cfg a"), "uv-train.py");
        assert_eq!(auto_name("sudo apt-get install -y foo"), "apt-get-install");
        assert_eq!(auto_name("cd x"), "job");
    }
}
