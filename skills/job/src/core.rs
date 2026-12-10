//! Files, the job model and events. Every file has one writer; writes are atomic (temp file + rename); `events` is
//! append-only under a lock. Readers never write job files.

use serde::{de::DeserializeOwned, Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs;
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

pub const TIMEOUT: i32 = 124;
pub const GONE: i32 = 125;
pub const EVENTS_MAX: u64 = 4 << 20;
pub const CLOSE_TERMINAL: f64 = 86400.0;

pub type Res<T> = Result<T, String>;

pub fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

pub fn env_f(name: &str, default: f64) -> f64 {
    std::env::var(name).ok().and_then(|v| v.parse().ok()).unwrap_or(default)
}

// ------------------------------------------------------------------ paths
pub fn home() -> PathBuf {
    match std::env::var("JOB_HOME") {
        Ok(h) if !h.is_empty() => absolute(Path::new(&h)),
        _ => user_home().join(".job"),
    }
}

pub fn user_home() -> PathBuf {
    PathBuf::from(std::env::var("HOME").unwrap_or_else(|_| "/".into()))
}

fn absolute(p: &Path) -> PathBuf {
    if p.is_absolute() {
        p.to_path_buf()
    } else {
        std::env::current_dir().unwrap_or_default().join(p)
    }
}

pub fn projects_dir() -> PathBuf {
    home().join("projects")
}

pub fn errors_path() -> PathBuf {
    home().join("errors.log")
}

/// The project a directory belongs to: its git work tree's top, else the directory itself.
pub fn project_root(cwd: &Path) -> PathBuf {
    let mut d = Some(cwd);
    while let Some(p) = d {
        if p.join(".git").exists() {
            return p.to_path_buf();
        }
        d = p.parent();
    }
    cwd.to_path_buf()
}

/// /home/ao/Project/x.y -> -home-ao-Project-x-y, as Claude Code names its project folders.
pub fn project_key(path: &Path) -> String {
    path.to_string_lossy().chars().map(|c| if c.is_ascii_alphanumeric() { c } else { '-' }).collect()
}

pub fn project_dir(cwd: &Path) -> PathBuf {
    projects_dir().join(project_key(&project_root(cwd)))
}

pub fn here() -> PathBuf {
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("/"))
}

pub fn listdir(d: &Path) -> Vec<PathBuf> {
    match fs::read_dir(d) {
        Ok(rd) => rd.filter_map(|e| e.ok().map(|e| e.path())).collect(),
        Err(_) => vec![],
    }
}

pub fn project_dirs() -> Vec<PathBuf> {
    listdir(&projects_dir()).into_iter().filter(|p| p.is_dir()).collect()
}

pub fn job_dirs(project: Option<&Path>) -> Vec<PathBuf> {
    let pds = match project {
        Some(p) => vec![p.to_path_buf()],
        None => project_dirs(),
    };
    pds.iter().flat_map(|pd| listdir(pd)).filter(|d| d.join("meta.json").is_file()).collect()
}

// ------------------------------------------------------------------ files
pub fn read_json<T: DeserializeOwned>(path: &Path) -> Res<Option<T>> {
    match fs::read(path) {
        Ok(b) => serde_json::from_slice(&b).map(Some).map_err(|e| format!("{}: {e}", path.display())),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(format!("{}: {e}", path.display())),
    }
}

pub fn write_json<T: Serialize>(path: &Path, data: &T) -> Res<()> {
    let tmp = path.with_extension(format!("{}.{}.tmp", std::process::id(), rand_hex(2)));
    let body = serde_json::to_vec(data).map_err(|e| e.to_string())?;
    let res = (|| -> std::io::Result<()> {
        let mut f = fs::OpenOptions::new().write(true).create_new(true).mode(0o644).open(&tmp)?;
        f.write_all(&body)?;
        fs::rename(&tmp, path)
    })();
    if let Err(e) = res {
        let _ = fs::remove_file(&tmp);
        return Err(format!("{}: {e}", path.display()));
    }
    Ok(())
}

pub fn rand_hex(bytes: usize) -> String {
    let mut buf = vec![0u8; bytes];
    if let Ok(mut f) = fs::File::open("/dev/urandom") {
        use std::io::Read;
        let _ = f.read_exact(&mut buf);
    }
    buf.iter().map(|b| format!("{b:02x}")).collect()
}

/// An error caught at a boundary (hooks, the recorder's monitor). Never fails.
pub fn log_error(where_: &str, err: &str) {
    let _ = fs::create_dir_all(home());
    if let Ok(mut f) = fs::OpenOptions::new().append(true).create(true).open(errors_path()) {
        let _ = writeln!(f, "{} {where_}: {err}", stamp(now()));
    }
}

pub fn stamp(t: f64) -> String {
    let secs = t as libc::time_t;
    let mut tm: libc::tm = unsafe { std::mem::zeroed() };
    unsafe { libc::localtime_r(&secs, &mut tm) };
    format!("{:04}-{:02}-{:02} {:02}:{:02}:{:02}", tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour,
            tm.tm_min, tm.tm_sec)
}

/// Lines of errors.log newer than `since`.
pub fn recent_errors(since: f64) -> Vec<String> {
    let p = errors_path();
    if mtime(&p).map_or(true, |m| m < since) {
        return vec![];
    }
    let text = fs::read_to_string(&p).unwrap_or_default();
    let since_s = stamp(since);
    text.lines().rev().take(50).filter(|l| l.len() > 19 && l[..19] >= *since_s).map(String::from).collect()
}

pub fn mtime(p: &Path) -> Option<f64> {
    fs::metadata(p).ok()?.modified().ok()?.duration_since(UNIX_EPOCH).ok().map(|d| d.as_secs_f64())
}

// ------------------------------------------------------------------ who acts
pub fn actor() -> &'static str {
    match std::env::var("JOB_ACTOR").as_deref() {
        Ok("user") => return "user",
        Ok("agent") => return "agent",
        Ok("system") => return "system",
        _ => {}
    }
    if std::env::var("CLAUDECODE").as_deref() == Ok("1") || std::env::var("CODEX_THREAD_ID").is_ok() {
        "agent"
    } else {
        "user"
    }
}

// ------------------------------------------------------------------ the job model
#[derive(Serialize, Deserialize, Clone, Debug, Default)]
pub struct Meta {
    pub id: String,
    pub name: String,
    pub cmd: String,
    pub cwd: String,
    #[serde(default)]
    pub shell: String,
    #[serde(default)]
    pub created: f64,
    #[serde(default)]
    pub session: Option<String>,
    #[serde(default)]
    pub by: String,
}

#[derive(Serialize, Deserialize, Clone, Debug, Default)]
pub struct Run {
    #[serde(default)]
    pub pane: Option<String>,
    pub pid: i32,
    pub pgid: i32,
    pub started: f64,
}

#[derive(Serialize, Deserialize, Clone, Debug, Default)]
pub struct Exit {
    pub code: i32,
    #[serde(default)]
    pub signal: i32,
    pub ended: f64,
    #[serde(default)]
    pub by: Option<String>,
    #[serde(default)]
    pub error: String,
    #[serde(default)]
    pub leftovers: usize,
}

#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
pub struct Progress {
    pub done: f64,
    pub total: f64,
    #[serde(default)]
    pub unit: String,
    #[serde(default)]
    pub frac: f64,
    #[serde(default)]
    pub detail: String,
}

/// What the recorder (job __exec) observes while the command runs.
#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
pub struct Status {
    #[serde(default)]
    pub progress: Option<Progress>,
    #[serde(default)]
    pub eta: Option<f64>,
    #[serde(default)]
    pub rate: Option<f64>,
    #[serde(default)]
    pub phase: Option<String>,
    #[serde(default)]
    pub metrics: BTreeMap<String, Vec<(f64, f64)>>,
    #[serde(default)]
    pub urls: Vec<String>,
    #[serde(default)]
    pub artifacts: Vec<String>,
    /// The question on screen; asking_since tells one ask from the next.
    #[serde(default)]
    pub asking: Option<String>,
    #[serde(default)]
    pub asking_since: Option<f64>,
    #[serde(default)]
    pub stalled_since: Option<f64>,
    #[serde(default)]
    pub active_at: f64,
    #[serde(default)]
    pub updated: f64,
}

#[derive(Serialize, Deserialize, Clone, Debug, Default)]
pub struct Stop {
    pub by: String,
    pub t: f64,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum State {
    Starting,
    Running,
    Done,
    Failed,
    Stopped,
    Lost,
    Broken,
}

impl State {
    pub fn word(self) -> &'static str {
        match self {
            State::Starting => "starting",
            State::Running => "running",
            State::Done => "done",
            State::Failed => "failed",
            State::Stopped => "stopped",
            State::Lost => "lost",
            State::Broken => "broken",
        }
    }
    pub fn live(self) -> bool {
        matches!(self, State::Starting | State::Running)
    }
    pub fn ended(self) -> bool {
        !self.live()
    }
}

#[derive(Clone, Debug)]
pub struct Job {
    pub dir: PathBuf,
    pub id: String,
    pub project: PathBuf,
    pub meta: Meta,
    pub run: Option<Run>,
    pub exit: Option<Exit>,
    pub status: Status,
    pub stop: Option<Stop>,
    pub state: State,
    pub error: String,
}

impl Job {
    pub fn name(&self) -> &str {
        &self.meta.name
    }
    pub fn out_log(&self) -> PathBuf {
        self.dir.join("out.log")
    }
    pub fn started(&self) -> Option<f64> {
        self.run.as_ref().map(|r| r.started)
    }
    pub fn ended_at(&self) -> Option<f64> {
        self.exit.as_ref().map(|e| e.ended).or_else(|| (self.state == State::Lost).then(|| mtime(&self.dir.join("run.json")).unwrap_or(self.meta.created)))
    }
    /// Asking or stalled, as the recorder last saw it, and nothing moved since.
    pub fn asking(&self) -> Option<&str> {
        if self.state != State::Running {
            return None;
        }
        self.status.asking.as_deref()
    }
    pub fn stalled(&self) -> bool {
        self.state == State::Running && self.status.stalled_since.is_some()
    }
}

pub fn load(dir: &Path) -> Job {
    let id = dir.file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
    let project = dir.parent().map(Path::to_path_buf).unwrap_or_default();
    let mut j = Job { dir: dir.to_path_buf(), id: id.clone(), project, meta: Meta::default(), run: None, exit: None,
                      status: Status::default(), stop: None, state: State::Broken, error: String::new() };
    let res = (|| -> Res<()> {
        j.meta = read_json(&dir.join("meta.json"))?.ok_or_else(|| format!("{}: no meta.json", dir.display()))?;
        j.run = read_json(&dir.join("run.json"))?;
        j.exit = read_json(&dir.join("exit.json"))?;
        j.status = read_json(&dir.join("status.json"))?.unwrap_or_default();
        j.stop = read_json(&dir.join("stop.json"))?;
        Ok(())
    })();
    if let Err(e) = res {
        if j.meta.name.is_empty() {
            j.meta.name = id;
        }
        j.error = e;
        return j;
    }
    j.state = state_of(&j);
    j
}

fn state_of(j: &Job) -> State {
    if let Some(ex) = &j.exit {
        return if j.stop.is_some() { State::Stopped } else if ex.code == 0 { State::Done } else { State::Failed };
    }
    match &j.run {
        Some(r) => {
            if pid_alive(r.pid) || j.dir.join("exit.json").exists() {
                State::Running
            } else {
                State::Lost
            }
        }
        None => {
            if now() - j.meta.created > 30.0 {
                State::Lost
            } else {
                State::Starting
            }
        }
    }
}

pub fn pid_alive(pid: i32) -> bool {
    if pid <= 0 {
        return false;
    }
    let r = unsafe { libc::kill(pid, 0) };
    r == 0 || std::io::Error::last_os_error().raw_os_error() == Some(libc::EPERM)
}

/// Jobs of one project dir (or all), newest first.
pub fn jobs(project: Option<&Path>) -> Vec<Job> {
    let mut v: Vec<Job> = job_dirs(project).iter().map(|d| load(d)).collect();
    v.sort_by(|a, b| b.meta.created.partial_cmp(&a.meta.created).unwrap_or(std::cmp::Ordering::Equal));
    v
}

pub fn new_id(name: &str) -> String {
    let base: String = name.chars().take(24).collect::<String>().trim_end_matches(['.', '-', '_']).to_string();
    let taken: Vec<String> =
        job_dirs(None).iter().filter_map(|d| d.file_name().map(|s| s.to_string_lossy().into_owned())).collect();
    loop {
        let id = format!("{base}-{}", rand_hex(2));
        if !taken.contains(&id) {
            return id;
        }
    }
}

pub fn slug(text: &str) -> String {
    let mut s = String::new();
    let mut dash = false;
    for c in text.trim().to_lowercase().chars() {
        if c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-') {
            s.push(c);
            dash = false;
        } else if !dash {
            s.push('-');
            dash = true;
        }
    }
    let s: String = s.trim_matches(['-', '.', '_']).chars().take(40).collect();
    let s = s.trim_end_matches(['-', '.', '_']).to_string();
    if s.is_empty() { "job".into() } else { s }
}

pub fn name_ok(name: &str) -> bool {
    let b = name.as_bytes();
    !b.is_empty() && b.len() <= 40 && b[0].is_ascii_alphanumeric()
        && b.iter().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'_' | b'-'))
}

/// The job a reference names: an id; a name (this project's newest of that name, else the newest in the one other
/// project that has it); or a unique id prefix.
pub fn resolve(r: &str) -> Res<PathBuf> {
    if r.is_empty() {
        return Err("no job given".into());
    }
    let dirs = job_dirs(None);
    if let Some(d) = dirs.iter().find(|d| d.file_name().map_or(false, |n| n == r)) {
        return Ok(d.clone());
    }
    let here = project_dir(&here());
    let mut named: Vec<(f64, PathBuf)> = vec![];
    for d in &dirs {
        if let Ok(Some(m)) = read_json::<Meta>(&d.join("meta.json")) {
            if m.name == r {
                named.push((m.created, d.clone()));
            }
        }
    }
    if !named.is_empty() {
        named.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
        if let Some((_, d)) = named.iter().find(|(_, d)| d.parent() == Some(here.as_path())) {
            return Ok(d.clone());
        }
        let mut projects: Vec<&Path> = named.iter().filter_map(|(_, d)| d.parent()).collect();
        projects.dedup();
        projects.sort();
        projects.dedup();
        if projects.len() == 1 {
            return Ok(named[0].1.clone());
        }
        let ids: Vec<String> = projects.iter()
            .filter_map(|p| named.iter().find(|(_, d)| d.parent() == Some(*p)))
            .map(|(_, d)| {
                let j = load(d);
                format!("{} ({})", j.id, crate::words::tilde(&j.meta.cwd))
            })
            .collect();
        return Err(format!("'{r}' is a job in {} other projects; give its id: {}", projects.len(), ids.join(", ")));
    }
    let pre: Vec<&PathBuf> =
        dirs.iter().filter(|d| d.file_name().map_or(false, |n| n.to_string_lossy().starts_with(r))).collect();
    match pre.len() {
        1 => Ok(pre[0].clone()),
        0 => Err(format!("no job '{r}'; `job ls` lists this project's jobs, `job ls --all` every project's")),
        n => {
            let mut ids: Vec<String> =
                pre.iter().filter_map(|d| d.file_name().map(|s| s.to_string_lossy().into_owned())).collect();
            ids.sort();
            ids.truncate(5);
            Err(format!("'{r}' matches {n} jobs: {}", ids.join(", ")))
        }
    }
}

pub fn need(r: &str) -> Res<Job> {
    let j = load(&resolve(r)?);
    if j.state == State::Broken {
        return Err(format!("job {} is broken: {}", j.id, j.error));
    }
    Ok(j)
}

// ------------------------------------------------------------------ events
#[derive(Serialize, Deserialize, Clone, Debug, Default)]
pub struct Event {
    pub t: f64,
    pub job: String,
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub session: Option<String>,
    pub actor: String,
    pub action: String,
    #[serde(default, skip_serializing_if = "serde_json::Map::is_empty")]
    pub detail: serde_json::Map<String, serde_json::Value>,
}

pub fn events_path(pd: &Path) -> PathBuf {
    pd.join("events")
}

/// Append one event to the project's events file; the lock makes rotation and appends safe across processes.
pub fn emit(pd: &Path, meta: &Meta, actor: &str, action: &str, detail: serde_json::Value) {
    let _ = fs::create_dir_all(pd);
    let detail = match detail {
        serde_json::Value::Object(m) => m,
        _ => Default::default(),
    };
    let ev = Event { t: (now() * 1000.0).round() / 1000.0, job: meta.id.clone(), name: meta.name.clone(),
                     session: meta.session.clone(), actor: actor.into(), action: action.into(), detail };
    let mut line = serde_json::to_string(&ev).unwrap_or_default();
    if line.len() > 3800 {
        let mut ev = ev.clone();
        for v in ev.detail.values_mut() {
            if let serde_json::Value::String(s) = v {
                *s = s.chars().take(400).collect();
            }
        }
        line = serde_json::to_string(&ev).unwrap_or_default();
    }
    let path = events_path(pd);
    let lock = match fs::OpenOptions::new().append(true).create(true).open(path.with_extension("lock")) {
        Ok(f) => f,
        Err(e) => return log_error("events", &e.to_string()),
    };
    use std::os::fd::AsRawFd;
    unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX) };
    if fs::metadata(&path).map_or(false, |m| m.len() > EVENTS_MAX) {
        let _ = fs::rename(&path, path.with_extension("1"));
    }
    match fs::OpenOptions::new().append(true).create(true).open(&path) {
        Ok(mut f) => {
            let _ = f.write_all(format!("{line}\n").as_bytes());
        }
        Err(e) => log_error("events", &e.to_string()),
    }
    unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_UN) };
}

/// Follows one events file from a position; survives rotation.
pub struct EventReader {
    pub path: PathBuf,
    pub ino: u64,
    pub pos: u64,
    buf: Vec<u8>,
}

impl EventReader {
    pub fn new(path: PathBuf, at_end: bool) -> Self {
        use std::os::unix::fs::MetadataExt;
        let (ino, pos) = match fs::metadata(&path) {
            Ok(m) if at_end => (m.ino(), m.size()),
            _ => (0, 0),
        };
        EventReader { path, ino, pos, buf: vec![] }
    }
    pub fn at(path: PathBuf, ino: u64, pos: u64) -> Self {
        EventReader { path, ino, pos, buf: vec![] }
    }
    pub fn read(&mut self) -> Vec<Event> {
        use std::io::{Read, Seek, SeekFrom};
        use std::os::unix::fs::MetadataExt;
        let Ok(m) = fs::metadata(&self.path) else { return vec![] };
        if m.ino() != self.ino {
            if self.ino != 0 {
                let old = self.path.with_extension("1");
                if fs::metadata(&old).map_or(false, |o| o.ino() == self.ino) {
                    if let Ok(mut f) = fs::File::open(&old) {
                        let _ = f.seek(SeekFrom::Start(self.pos));
                        let _ = f.read_to_end(&mut self.buf);
                    }
                }
            }
            self.ino = m.ino();
            self.pos = 0;
        }
        if m.size() < self.pos {
            self.pos = 0;
        }
        if let Ok(mut f) = fs::File::open(&self.path) {
            let _ = f.seek(SeekFrom::Start(self.pos));
            let mut data = vec![];
            let _ = f.read_to_end(&mut data);
            self.pos += data.len() as u64;
            self.buf.extend(data);
        }
        let mut out = vec![];
        while let Some(i) = self.buf.iter().position(|&b| b == b'\n') {
            let line: Vec<u8> = self.buf.drain(..=i).collect();
            if let Ok(ev) = serde_json::from_slice::<Event>(&line) {
                out.push(ev);
            }
        }
        out
    }
}

/// The last events of a project, cheaply (job top).
pub fn last_events(pd: &Path, nbytes: u64) -> Vec<Event> {
    let path = events_path(pd);
    let cut = fs::metadata(&path).map_or(false, |m| m.len() > nbytes); // then the first line is a piece of one
    let raw = tail_bytes(&path, nbytes);
    raw.split(|&b| b == b'\n').skip(cut as usize).filter_map(|l| serde_json::from_slice(l).ok()).collect()
}

// ------------------------------------------------------------------ output
pub fn tail_bytes(p: &Path, nbytes: u64) -> Vec<u8> {
    use std::io::{Read, Seek, SeekFrom};
    let Ok(mut f) = fs::File::open(p) else { return vec![] };
    let len = f.metadata().map(|m| m.len()).unwrap_or(0);
    let _ = f.seek(SeekFrom::Start(len.saturating_sub(nbytes)));
    let mut v = vec![];
    let _ = f.read_to_end(&mut v);
    v
}

/// One line of raw pty bytes -> the text as a person saw it: escapes stripped, the last \r redraw kept.
pub fn clean_line(raw: &[u8]) -> String {
    let text = String::from_utf8_lossy(raw);
    let mut out = String::with_capacity(text.len());
    let mut it = text.chars().peekable();
    while let Some(c) = it.next() {
        match c {
            '\x1b' => match it.next() {
                Some('[') => {
                    while let Some(&n) = it.peek() {
                        it.next();
                        if ('@'..='~').contains(&n) {
                            break;
                        }
                    }
                }
                Some(']') => {
                    while let Some(n) = it.next() {
                        if n == '\x07' {
                            break;
                        }
                        if n == '\x1b' {
                            it.next();
                            break;
                        }
                    }
                }
                Some('(') | Some(')') => {
                    it.next();
                }
                _ => {}
            },
            '\x08' | '\x07' => {}
            _ => out.push(c),
        }
    }
    out.split('\r').rev().find(|s| !s.trim().is_empty()).unwrap_or("").trim_end().to_string()
}

/// The job's output as lines (line N is index N-1), the trailing partial line included.
pub fn log_lines(dir: &Path) -> Vec<String> {
    let raw = fs::read(dir.join("out.log")).unwrap_or_default();
    split_lines(&raw)
}

pub fn split_lines(raw: &[u8]) -> Vec<String> {
    let mut parts: Vec<&[u8]> = raw.split(|&b| b == b'\n').collect();
    if parts.last().map_or(false, |p| p.is_empty()) {
        parts.pop();
    }
    parts.into_iter().map(clean_line).collect()
}

/// The last lines, cheaply (no numbering).
pub fn log_tail(dir: &Path, nbytes: u64) -> Vec<String> {
    let raw = tail_bytes(&dir.join("out.log"), nbytes);
    raw.split(|&b| b == b'\n').map(clean_line).collect()
}

pub fn last_line(j: &Job) -> String {
    log_tail(&j.dir, 16384)
        .into_iter()
        .rev()
        .find(|l| !l.trim().is_empty() && !l.trim_start().starts_with("::job ") && !l.starts_with("[job] "))
        .map(|l| l.chars().take(200).collect())
        .unwrap_or_default()
}
