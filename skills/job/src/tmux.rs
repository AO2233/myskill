//! The job terminals: one tmux server (`tmux -L job`), one window per job. On Linux with a user systemd the server
//! runs as a unit, so closing the terminal that started it does not take the jobs with it.

use crate::core::{self, Res};
use std::process::{Command, Stdio};

pub const SESSION: &str = "jobs";
const CONF: &str = r##"set -g exit-empty off
set -g remain-on-exit on
set -g history-limit 50000
set -g default-size 160x50
set -g window-size latest
set -g automatic-rename off
set -g allow-rename off
set -g mouse on
set -g status-style bg=default,fg=colour245
set -g status-left "#[fg=colour183,bold] #{?@job_name,#{@job_name},#W} #[default]"
set -g status-left-length 50
set -g window-status-format ""
set -g window-status-current-format ""
set -g status-right "ctrl-b d  back "
"##;

pub fn socket() -> String {
    std::env::var("JOB_TMUX_SOCKET").ok().filter(|s| !s.is_empty()).unwrap_or_else(|| "job".into())
}

pub struct Out {
    pub ok: bool,
    pub stdout: String,
    pub stderr: String,
}

pub fn tmux(args: &[&str]) -> Res<Out> {
    let o = Command::new("tmux").arg("-L").arg(socket()).args(args).stdin(Stdio::null()).output()
        .map_err(|e| if e.kind() == std::io::ErrorKind::NotFound { "tmux not found; install it first".to_string() } else { e.to_string() })?;
    Ok(Out { ok: o.status.success(), stdout: String::from_utf8_lossy(&o.stdout).into_owned(),
             stderr: String::from_utf8_lossy(&o.stderr).trim().to_string() })
}

fn check(args: &[&str]) -> Res<Out> {
    let o = tmux(args)?;
    if !o.ok {
        return Err(format!("tmux {}: {}", args[0], o.stderr));
    }
    Ok(o)
}

fn systemd() -> bool {
    if !cfg!(target_os = "linux") || std::env::var("JOB_NO_SYSTEMD").as_deref() == Ok("1") {
        return false;
    }
    Command::new("systemctl").args(["--user", "is-system-running"]).stderr(Stdio::null()).output()
        .map(|o| matches!(String::from_utf8_lossy(&o.stdout).trim(), "running" | "degraded"))
        .unwrap_or(false)
}

pub fn ensure() -> Res<()> {
    if tmux(&["has-session", "-t", &format!("={SESSION}")])?.ok {
        return Ok(());
    }
    let run = core::home().join("run");
    std::fs::create_dir_all(&run).map_err(|e| e.to_string())?;
    let conf = run.join("tmux.conf");
    std::fs::write(&conf, CONF).map_err(|e| e.to_string())?;
    let conf = conf.to_string_lossy().into_owned();
    if systemd() && !tmux(&["list-sessions"])?.ok {
        let unit = if core::home() == core::user_home().join(".job") {
            "jobd-tmux".to_string()
        } else {
            let h = core::home().to_string_lossy().bytes().fold(0xcbf29ce484222325u64, |h, b| (h ^ b as u64).wrapping_mul(0x100000001b3));
            format!("jobd-tmux-{:08x}", h as u32)
        };
        let _ = Command::new("systemctl").args(["--user", "reset-failed", &unit]).output();
        let _ = Command::new("systemd-run")
            .args(["--user", "--quiet", "--collect", "--slice=jobs.slice", &format!("--unit={unit}"),
                   "--description=job terminals (tmux)", "tmux", "-L", &socket(), "-f", &conf, "-D"])
            .output();
        for _ in 0..50 {
            let e = tmux(&["list-sessions"])?.stderr;
            if !e.contains("no server") && !e.contains("error connecting") {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(100));
        }
    }
    let o = tmux(&["-f", &conf, "new-session", "-d", "-s", SESSION, "-n", "home", "tail -f /dev/null"])?;
    if !o.ok && !o.stderr.contains("duplicate") {
        return Err(format!("cannot start tmux: {}", o.stderr));
    }
    Ok(())
}

/// A new window running argv; returns its pane id.
pub fn start_window(id: &str, name: &str, cwd: &str, argv: &[String]) -> Res<String> {
    ensure()?;
    // the server's environment is whatever it started with: say what the recorder needs
    let mut env: Vec<String> = std::env::vars().filter(|(k, _)| k.starts_with("JOB_")).map(|(k, v)| format!("-e{k}={v}")).collect();
    env.push(format!("-eJOB_HOME={}", core::home().display()));
    env.push(format!("-eJOB_TMUX_SOCKET={}", socket()));
    let target = format!("{SESSION}:");
    let mut args: Vec<&str> = vec!["new-window", "-d", "-P", "-F", "#{pane_id}", "-t", &target, "-n", id, "-c", cwd];
    args.extend(env.iter().map(String::as_str));
    args.extend(argv.iter().map(String::as_str));
    let pane = check(&args)?.stdout.trim().to_string();
    let _ = tmux(&["set-option", "-w", "-t", &pane, "@job_name", name]);
    Ok(pane)
}

/// Some(true) alive, Some(false) dead (command ended, pane kept), None gone.
pub fn pane_alive(pane: &str) -> Option<bool> {
    if pane.is_empty() {
        return None;
    }
    let o = tmux(&["list-panes", "-t", pane, "-F", "#{pane_id} #{pane_dead}"]).ok()?;
    o.stdout.lines().find_map(|l| {
        let mut it = l.split_whitespace();
        (it.next() == Some(pane)).then(|| it.next() != Some("1"))
    })
}

pub fn send_text(pane: &str, text: &str, enter: bool) -> Res<()> {
    if pane_alive(pane) != Some(true) {
        return Err("the job's terminal is not running".into());
    }
    check(&["send-keys", "-t", pane, "-l", text])?;
    if enter {
        check(&["send-keys", "-t", pane, "Enter"])?;
    }
    Ok(())
}

pub fn send_keys(pane: &str, keys: &[String]) -> Res<()> {
    if pane_alive(pane) != Some(true) {
        return Err("the job's terminal is not running".into());
    }
    let mut args = vec!["send-keys", "-t", pane];
    args.extend(keys.iter().map(String::as_str));
    check(&args).map(|_| ())
}

pub fn capture(pane: &str) -> Option<String> {
    if pane.is_empty() {
        return None;
    }
    let o = tmux(&["capture-pane", "-p", "-e", "-t", pane]).ok()?;
    o.ok.then_some(o.stdout)
}

pub fn pipe_to(pane: &str, path: &str) -> Res<()> {
    check(&["pipe-pane", "-o", "-t", pane, &format!("cat >> {}", crate::words::quote(path))]).map(|_| ())
}

/// Close the pane's pipe (its `cat` would otherwise live as long as the window).
pub fn unpipe(pane: &str) {
    let _ = tmux(&["pipe-pane", "-t", pane]);
}

pub fn kill_window(id: &str) {
    let _ = tmux(&["kill-window", "-t", &format!("={SESSION}:={id}")]);
}

pub fn windows() -> Vec<String> {
    tmux(&["list-windows", "-t", &format!("={SESSION}"), "-F", "#{window_name}"])
        .map(|o| o.stdout.lines().map(String::from).collect())
        .unwrap_or_default()
}

/// Put the user in the job's terminal until they detach (ctrl-b d).
pub fn attach(pane: &str) -> i32 {
    let _ = tmux(&["select-window", "-t", pane]);
    Command::new("tmux").args(["-L", &socket(), "attach-session", "-t", &format!("={SESSION}")])
        .env_remove("TMUX").env_remove("TMUX_PANE")
        .status().map(|s| s.code().unwrap_or(1)).unwrap_or(1)
}
