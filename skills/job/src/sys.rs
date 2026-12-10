//! Processes, signals and notifications: the only code that differs between Linux and macOS.

#[cfg(not(target_os = "linux"))]
use std::process::{Command, Stdio};

#[derive(Clone, Debug)]
pub struct Proc {
    pub pid: i32,
    pub ppid: i32,
    pub pgid: i32,
    pub state: char,
    pub cpu: f64,
}

#[cfg(target_os = "linux")]
pub fn procs() -> Vec<Proc> {
    let hz = unsafe { libc::sysconf(libc::_SC_CLK_TCK) }.max(1) as f64;
    let mut out = vec![];
    for e in std::fs::read_dir("/proc").into_iter().flatten().flatten() {
        let Ok(pid) = e.file_name().to_string_lossy().parse::<i32>() else { continue };
        let Ok(raw) = std::fs::read_to_string(format!("/proc/{pid}/stat")) else { continue };
        let Some(i) = raw.rfind(')') else { continue };
        let f: Vec<&str> = raw[i + 2..].split_whitespace().collect();
        if f.len() < 13 {
            continue;
        }
        let num = |k: usize| f[k].parse::<f64>().unwrap_or(0.0);
        out.push(Proc { pid, ppid: num(1) as i32, pgid: num(2) as i32, state: f[0].chars().next().unwrap_or('?'),
                        cpu: (num(11) + num(12)) / hz });
    }
    out
}

#[cfg(not(target_os = "linux"))]
pub fn procs() -> Vec<Proc> {
    // ps runs in our process group: leave it out, or it would count as one of the job's processes
    let Ok(child) = Command::new("ps").args(["-A", "-o", "pid=,ppid=,pgid=,stat=,time="]).stdin(Stdio::null())
        .stdout(Stdio::piped()).spawn() else {
        return vec![];
    };
    let ps = child.id() as i32;
    let Ok(o) = child.wait_with_output() else { return vec![] };
    String::from_utf8_lossy(&o.stdout)
        .lines()
        .filter_map(|l| {
            let f: Vec<&str> = l.split_whitespace().collect();
            if f.len() < 5 {
                return None;
            }
            Some(Proc { pid: f[0].parse().ok()?, ppid: f[1].parse().ok()?, pgid: f[2].parse().ok()?,
                        state: f[3].chars().next().unwrap_or('?'), cpu: clock(f[4]) })
        })
        .filter(|p: &Proc| p.pid != ps)
        .collect()
}

#[cfg(not(target_os = "linux"))]
fn clock(s: &str) -> f64 {
    let (days, rest) = match s.split_once('-') {
        Some((d, r)) => (d.parse::<f64>().unwrap_or(0.0), r),
        None => (0.0, s),
    };
    days * 86400.0 + rest.split(':').fold(0.0, |acc, p| acc * 60.0 + p.parse::<f64>().unwrap_or(0.0))
}

/// The job's processes: its process group and everything descended from its recorder, minus the recorder itself
/// and zombies.
pub fn job_procs(all: &[Proc], recorder: i32, pgid: i32) -> Vec<Proc> {
    let mut mine: Vec<i32> = vec![recorder];
    let mut grew = true;
    while grew {
        grew = false;
        for p in all {
            if !mine.contains(&p.pid) && (mine.contains(&p.ppid) || (pgid > 0 && p.pgid == pgid)) {
                mine.push(p.pid);
                grew = true;
            }
        }
    }
    all.iter().filter(|p| p.pid != recorder && mine.contains(&p.pid) && p.state != 'Z').cloned().collect()
}

pub fn kill(pid: i32, sig: i32) {
    unsafe { libc::kill(pid, sig) };
}

/// Make this process adopt its orphaned descendants (Linux), so that a command that daemonizes is still found.
pub fn become_reaper() {
    #[cfg(target_os = "linux")]
    unsafe {
        libc::prctl(libc::PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0);
    }
}

pub fn reaper() -> bool {
    cfg!(target_os = "linux")
}
