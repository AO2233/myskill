//! How jobs are put into words: durations, sizes, one-line summaries.

use crate::core::{now, Exit, Job, State};

pub fn dur(sec: f64) -> String {
    if !(sec >= 0.0) {
        return String::new();
    }
    let s = sec as u64;
    if s < 60 {
        format!("{s}s")
    } else if s < 3600 {
        format!("{}m{:02}s", s / 60, s % 60)
    } else if s < 86400 {
        format!("{}h{:02}m", s / 3600, s % 3600 / 60)
    } else {
        format!("{}d{}h", s / 86400, s % 86400 / 3600)
    }
}

pub fn human(n: f64) -> String {
    let mut n = n;
    for unit in ["B", "KB", "MB", "GB", "TB"] {
        if n.abs() < 1024.0 || unit == "TB" {
            return if unit == "B" { format!("{} B", n as i64) } else { format!("{n:.1} {unit}") };
        }
        n /= 1024.0;
    }
    unreachable!()
}

pub fn tilde(path: &str) -> String {
    let h = crate::core::user_home().to_string_lossy().into_owned();
    if path == h {
        "~".into()
    } else if let Some(rest) = path.strip_prefix(&(h.clone() + "/")) {
        format!("~/{rest}")
    } else {
        path.into()
    }
}

pub fn signal_name(sig: i32) -> String {
    let n = match sig {
        1 => "SIGHUP",
        2 => "SIGINT",
        3 => "SIGQUIT",
        6 => "SIGABRT",
        9 => "SIGKILL",
        13 => "SIGPIPE",
        14 => "SIGALRM",
        15 => "SIGTERM",
        _ => return format!("signal {sig}"),
    };
    n.into()
}

pub fn exit_words(ex: &Exit) -> String {
    if ex.signal != 0 {
        format!("killed by {}", signal_name(ex.signal))
    } else {
        format!("exit {}", ex.code)
    }
}

pub fn glyph(j: &Job) -> &'static str {
    if j.asking().is_some() {
        return "?";
    }
    if j.stalled() {
        return "!";
    }
    match j.state {
        State::Starting => "○",
        State::Running => "●",
        State::Done => "✓",
        State::Failed => "✗",
        State::Stopped => "■",
        State::Lost | State::Broken => "∅",
    }
}

pub fn progress_words(j: &Job) -> Vec<String> {
    let st = &j.status;
    let mut bits = vec![];
    if let Some(p) = &st.progress {
        let pct = format!("{:.0}%", p.frac * 100.0);
        bits.push(if p.detail.is_empty() { pct } else { format!("{pct} {}", p.detail) });
    }
    if let Some(ph) = &st.phase {
        bits.push(ph.clone());
    }
    if let Some(eta) = st.eta {
        bits.push(format!("eta {}", dur(eta)));
    }
    bits
}

/// 'running 4m12s, 42% 190/600, eta 6m' · 'exit 1 after 12s, 3m ago'.
pub fn summary(j: &Job) -> String {
    let t = now();
    match j.state {
        State::Broken => format!("broken: {}", j.error),
        State::Starting => "starting".into(),
        State::Lost => "lost: its recorder died without an exit record".into(),
        State::Done | State::Failed | State::Stopped => {
            let ex = j.exit.as_ref().unwrap();
            let mut w = String::new();
            if j.state == State::Stopped {
                w += &format!("stopped by {}, ", j.stop.as_ref().map_or("?", |s| s.by.as_str()));
            }
            w += &exit_words(ex);
            if let Some(s) = j.started() {
                w += &format!(" after {}", dur(ex.ended - s));
            }
            w + &format!(", {} ago", dur(t - ex.ended))
        }
        State::Running => {
            let mut bits = vec![format!("running {}", dur(t - j.started().unwrap_or(t)))];
            bits.extend(progress_words(j));
            if let Some(a) = j.asking() {
                let a: String = a.chars().rev().take(80).collect::<Vec<_>>().into_iter().rev().collect();
                bits.push(format!("asks: {a}"));
            } else if let Some(s) = j.status.stalled_since {
                bits.push(format!("stalled {}", dur(t - s)));
            }
            bits.join(", ")
        }
    }
}

pub fn cut(line: &str, width: usize) -> String {
    let n = line.chars().count();
    if n <= width {
        line.into()
    } else {
        format!("{} … (+{} chars)", line.chars().take(width).collect::<String>(), n - width)
    }
}

pub fn quote(s: &str) -> String {
    if !s.is_empty() && s.chars().all(|c| c.is_ascii_alphanumeric() || "@%+=:,./-_".contains(c)) {
        s.into()
    } else {
        format!("'{}'", s.replace('\'', "'\"'\"'"))
    }
}

pub fn join_args(words: &[String]) -> String {
    words.iter().map(|w| quote(w)).collect::<Vec<_>>().join(" ")
}

/// A slug of at most `n` characters, for job names.
pub fn slug_cut(text: &str, n: usize) -> String {
    let s: String = crate::core::slug(text).chars().take(n).collect();
    let s = s.trim_end_matches(['-', '.', '_']).to_string();
    if s.is_empty() { "job".into() } else { s }
}
