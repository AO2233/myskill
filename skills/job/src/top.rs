//! `job top`: every job, live. Reads job files; every action on a job is a `job` command run as the user, so a
//! crash here can never leave a job half-changed.

use crate::core::{self, now, Job, Res, State};
use crate::words::{dur, human, summary};
use ansi_to_tui::IntoText;
use crossterm::event::{self, Event, KeyCode, KeyEventKind, KeyModifiers};
use crossterm::terminal::{disable_raw_mode, enable_raw_mode, EnterAlternateScreen, LeaveAlternateScreen};
use crossterm::ExecutableCommand;
use ratatui::prelude::*;
use ratatui::widgets::{Block, BorderType, Borders, Cell, Paragraph, Row, Table, TableState};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

const ACCENT: Color = Color::Rgb(0xcb, 0xa6, 0xf7);
const SKY: Color = Color::Rgb(0x89, 0xdc, 0xeb);
const GREEN: Color = Color::Rgb(0xa6, 0xe3, 0xa1);
const YELLOW: Color = Color::Rgb(0xf9, 0xe2, 0xaf);
const RED: Color = Color::Rgb(0xf3, 0x8b, 0xa8);
const MUTED: Color = Color::DarkGray;
const TRACK: Color = Color::Rgb(0x45, 0x47, 0x5a);
const SPARK: [char; 8] = ['▁', '▂', '▃', '▄', '▅', '▆', '▇', '█'];
const PULSE: [Color; 6] = [Color::Rgb(0xcb, 0xa6, 0xf7), Color::Rgb(0xb8, 0x96, 0xe0), Color::Rgb(0xa4, 0x87, 0xc9),
                           Color::Rgb(0x90, 0x78, 0xb2), Color::Rgb(0xa4, 0x87, 0xc9), Color::Rgb(0xb8, 0x96, 0xe0)];

struct App {
    jobs: Vec<Job>,
    table: TableState,
    flash: Option<(String, Instant)>,
    confirm_delete: Option<String>,
    tick: usize,
    vitals: Vitals,
}

pub fn main() -> Res<i32> {
    use std::io::IsTerminal;
    if !std::io::stdout().is_terminal() {
        return Err("job top needs a terminal".into());
    }
    let mut term = setup().map_err(|e| e.to_string())?;
    let mut app = App { jobs: vec![], table: TableState::default(), flash: None, confirm_delete: None, tick: 0,
                        vitals: Vitals::default() };
    app.table.select(Some(0));
    let res = run(&mut term, &mut app);
    restore();
    res.map(|_| 0).map_err(|e| e.to_string())
}

type Term = Terminal<CrosstermBackend<std::io::Stdout>>;

fn setup() -> std::io::Result<Term> {
    enable_raw_mode()?;
    std::io::stdout().execute(EnterAlternateScreen)?;
    let hook = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |p| {
        restore();
        hook(p);
    }));
    Terminal::new(CrosstermBackend::new(std::io::stdout()))
}

fn restore() {
    let _ = disable_raw_mode();
    let _ = std::io::stdout().execute(LeaveAlternateScreen);
}

fn order(mut js: Vec<Job>) -> Vec<Job> {
    js.sort_by(|a, b| {
        (a.state.ended(), -a.meta.created).partial_cmp(&(b.state.ended(), -b.meta.created)).unwrap_or(std::cmp::Ordering::Equal)
    });
    js
}

fn run(term: &mut Term, app: &mut App) -> std::io::Result<()> {
    let mut loaded = Instant::now() - Duration::from_secs(10);
    loop {
        if loaded.elapsed() >= Duration::from_secs(2) {
            let sel = app.selected().map(|j| j.id.clone());
            app.jobs = order(core::jobs(None));
            app.vitals.sample();
            if let Some(id) = sel {
                if let Some(i) = app.jobs.iter().position(|j| j.id == id) {
                    app.table.select(Some(i));
                }
            }
            if app.table.selected().map_or(true, |i| i >= app.jobs.len()) {
                app.table.select(if app.jobs.is_empty() { None } else { Some(0) });
            }
            loaded = Instant::now();
        }
        app.tick += 1;
        term.draw(|f| draw(f, app))?;
        if !event::poll(Duration::from_millis(250))? {
            continue;
        }
        let Event::Key(k) = event::read()? else { continue };
        if k.kind != KeyEventKind::Press {
            continue;
        }
        let pending = app.confirm_delete.take();
        match k.code {
            KeyCode::Char('q') | KeyCode::Esc => return Ok(()),
            KeyCode::Char('c') if k.modifiers.contains(KeyModifiers::CONTROL) => return Ok(()),
            KeyCode::Down | KeyCode::Char('j') => app.move_by(1),
            KeyCode::Up | KeyCode::Char('k') => app.move_by(-1),
            KeyCode::Home | KeyCode::Char('g') => app.table.select(Some(0)),
            KeyCode::End | KeyCode::Char('G') => app.table.select(Some(app.jobs.len().saturating_sub(1))),
            KeyCode::Enter => {
                if let Some(j) = app.selected().cloned() {
                    if j.state == State::Running {
                        restore();
                        let _ = job_cmd(&["attach", &j.id]).status();
                        enable_raw_mode()?;
                        std::io::stdout().execute(EnterAlternateScreen)?;
                        term.clear()?;
                    } else {
                        app.say("no terminal");
                    }
                }
            }
            KeyCode::Char('x') => {
                if let Some(j) = app.selected().filter(|j| j.state.live()).cloned() {
                    background(&["stop", &j.id]);
                    app.say(&format!("stopping {}", j.name()));
                }
            }
            KeyCode::Char('r') => {
                if let Some(j) = app.selected().filter(|j| j.state.ended()).cloned() {
                    background(&["rerun", &j.id]);
                    app.say(&format!("rerun {}", j.name()));
                }
            }
            KeyCode::Char('d') => {
                if let Some(j) = app.selected().cloned() {
                    if j.state.live() {
                        app.say("running: x first");
                    } else if pending.as_deref() == Some(&j.id) {
                        background(&["rm", &j.id]);
                        app.say(&format!("deleted {}", j.name()));
                    } else {
                        app.confirm_delete = Some(j.id.clone());
                        app.say("d again to delete");
                    }
                }
            }
            _ => {}
        }
        loaded = Instant::now() - Duration::from_millis(1300);
    }
}

fn job_cmd(args: &[&str]) -> Command {
    let mut c = Command::new(std::env::current_exe().unwrap_or_else(|_| "job".into()));
    c.args(args).env("JOB_ACTOR", "user");
    c
}

fn background(args: &[&str]) {
    let _ = job_cmd(args).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).spawn();
}

impl App {
    fn selected(&self) -> Option<&Job> {
        self.table.selected().and_then(|i| self.jobs.get(i))
    }
    fn move_by(&mut self, d: i64) {
        if self.jobs.is_empty() {
            return;
        }
        let i = self.table.selected().unwrap_or(0) as i64 + d;
        self.table.select(Some(i.clamp(0, self.jobs.len() as i64 - 1) as usize));
    }
    fn say(&mut self, msg: &str) {
        self.flash = Some((msg.into(), Instant::now()));
    }
}

fn bar(frac: f64, width: usize) -> Vec<Span<'static>> {
    let full = (frac * width as f64) as usize;
    (0..width).map(|i| {
        let c = if i >= full {
            TRACK
        } else if frac >= 1.0 {
            GREEN
        } else {
            let k = i as f64 / (width.max(2) - 1) as f64;
            let mix = |a: u8, b: u8| (a as f64 + (b as f64 - a as f64) * k).round() as u8;
            Color::Rgb(mix(0xcb, 0x89), mix(0xa6, 0xdc), mix(0xf7, 0xeb))
        };
        Span::styled("━", Style::default().fg(c))
    }).collect()
}

fn spark(vals: &[f64], width: usize) -> String {
    let v = &vals[vals.len().saturating_sub(width)..];
    let lo = v.iter().cloned().fold(f64::INFINITY, f64::min);
    let hi = v.iter().cloned().fold(f64::NEG_INFINITY, f64::max);
    v.iter().map(|x| SPARK[if hi > lo { ((x - lo) / (hi - lo) * 7.0) as usize } else { 3 }]).collect()
}

fn glyph(j: &Job, tick: usize) -> Span<'static> {
    if j.asking().is_some() {
        return Span::styled("?", Style::default().fg(YELLOW).bold());
    }
    if j.stalled() {
        return Span::styled("!", Style::default().fg(YELLOW).bold());
    }
    match j.state {
        State::Running => Span::styled("●", Style::default().fg(PULSE[tick / 2 % PULSE.len()])),
        State::Done => Span::styled("✓", Style::default().fg(GREEN)),
        State::Failed => Span::styled("✗", Style::default().fg(RED)),
        State::Lost | State::Broken => Span::styled("∅", Style::default().fg(RED)),
        State::Stopped => Span::styled("■", Style::default().fg(MUTED)),
        State::Starting => Span::styled("○", Style::default().fg(MUTED)),
    }
}

/// At most `w` columns, a cut marked with …
fn fit(s: &str, w: usize) -> String {
    if s.chars().count() <= w { s.into() } else { format!("{}…", s.chars().take(w - 1).collect::<String>()) }
}

fn row(j: &Job, tick: usize) -> Row<'static> {
    let t = now();
    let st = &j.status;
    let muted = Style::default().fg(MUTED);
    let (prog, detail): (Line, Span) = match j.state {
        State::Done => (Line::styled(format!("done in {}", j.started().map_or("?".into(), |s| dur(j.ended_at().unwrap_or(t) - s))), Style::default().fg(GREEN)),
                        Span::raw("")),
        State::Failed => {
            let ex = j.exit.as_ref().unwrap();
            (Line::styled(crate::words::exit_words(ex), Style::default().fg(RED)), Span::styled(ex.error.clone(), Style::default().fg(RED)))
        }
        State::Stopped | State::Lost | State::Broken => (Line::styled(j.state.word(), muted), Span::styled(j.error.clone(), muted)),
        State::Starting => (Line::styled("starting", muted), Span::raw("")),
        State::Running => {
            if j.asking().is_some() {
                (Line::styled("needs input", Style::default().fg(YELLOW).bold()), Span::styled("⏎", Style::default().fg(YELLOW)))
            } else if let Some(p) = &st.progress {
                let mut spans = bar(p.frac, 14);
                spans.push(Span::styled(format!(" {:3.0}%", p.frac * 100.0), Style::default().bold()));
                (Line::from(spans), Span::styled(st.phase.clone().unwrap_or_else(|| p.detail.clone()), muted))
            } else {
                (Line::styled("running", muted), Span::styled(st.phase.clone().unwrap_or_else(|| core::last_line(j)), muted))
            }
        }
    };
    let detail = if j.stalled() { Span::styled("stalled", Style::default().fg(YELLOW)) } else { detail };
    let rate = match (&st.progress, st.rate) {
        (Some(p), Some(r)) if j.state == State::Running && r > 0.0 => if p.unit == "B" { format!("{}/s", human(r)) } else { format!("{r:.2}/s") },
        _ => String::new(),
    };
    let eta = st.eta.filter(|_| j.state == State::Running).map(dur).unwrap_or_default();
    let age = if j.state.ended() { dur(t - j.ended_at().unwrap_or(t)) } else { dur(t - j.started().unwrap_or(j.meta.created)) };
    let proj = std::path::Path::new(&j.meta.cwd).file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or("/".into());
    let name_style = if matches!(j.state, State::Done | State::Stopped) { muted } else { Style::default() };
    Row::new(vec![
        Cell::from(glyph(j, tick)),
        Cell::from(Span::styled(fit(j.name(), 22), name_style)),
        Cell::from(prog),
        Cell::from(detail),
        Cell::from(Line::styled(rate, Style::default().fg(SKY)).right_aligned()),
        Cell::from(Line::styled(eta, Style::default().fg(YELLOW)).right_aligned()),
        Cell::from(Line::styled(age, muted).right_aligned()),
        Cell::from(Span::styled(fit(&proj, 14), muted)),
    ])
}

fn draw(f: &mut Frame, app: &mut App) {
    let area = f.area();
    let list_h = (app.jobs.len() as u16 + 3).min(area.height / 2).max(4);
    let info = app.selected().map(info_lines).unwrap_or_default();
    let info_h = if info.is_empty() { 0 } else { (info.len() as u16 + 2).min(10) };
    let [top, mid, low, bottom] = Layout::vertical([Constraint::Length(list_h), Constraint::Min(3), Constraint::Length(info_h),
                                                    Constraint::Length(1)]).areas(area);
    let rounded = |c: Color| Block::default().borders(Borders::ALL).border_type(BorderType::Rounded).border_style(Style::default().fg(c));

    let mut counts: Vec<(String, usize)> = vec![];
    for j in &app.jobs {
        let k = if j.asking().is_some() { "asking" } else if j.stalled() { "stalled" } else { j.state.word() };
        if matches!(k, "running" | "asking" | "stalled") {
            match counts.iter_mut().find(|(n, _)| n == k) {
                Some(c) => c.1 += 1,
                None => counts.push((k.into(), 1)),
            }
        }
    }
    let sub = counts.iter().map(|(k, n)| format!("{n} {k}")).collect::<Vec<_>>().join(" · ");
    let rows: Vec<Row> = app.jobs.iter().map(|j| row(j, app.tick)).collect();
    let right = |s: &'static str| Cell::from(Line::from(s).right_aligned());
    let header = Row::new(vec![Cell::from(""), Cell::from("NAME"), Cell::from("PROGRESS"), Cell::from(""), right("RATE"),
                               right("ETA"), right("AGE"), Cell::from("PROJECT")]).style(Style::default().fg(MUTED));
    let widths = [Constraint::Length(1), Constraint::Length(22), Constraint::Length(19), Constraint::Min(10),
                  Constraint::Length(10), Constraint::Length(7), Constraint::Length(7), Constraint::Length(14)];
    let table = Table::new(rows, widths).header(header).column_spacing(2)
        .block(rounded(ACCENT).title(Span::styled(" jobs ", Style::default().fg(ACCENT).bold()))
               .title_bottom(Line::styled(format!(" {sub} "), Style::default().fg(MUTED)).right_aligned()))
        .row_highlight_style(Style::default().bg(Color::Rgb(0x31, 0x32, 0x44)));
    f.render_stateful_widget(table, top, &mut app.table);

    let room = mid.height.saturating_sub(2) as usize;
    match app.selected() {
        None => f.render_widget(Paragraph::new(Line::styled("  job run NAME -- CMD", Style::default().fg(MUTED))).block(rounded(MUTED)), mid),
        Some(j) => {
            let pane = j.run.as_ref().and_then(|r| r.pane.clone()).unwrap_or_default();
            let screen = if j.state == State::Running { crate::tmux::capture(&pane) } else { None };
            let text: Text = match &screen {
                Some(s) => {
                    let mut lines: Vec<&str> = s.trim_end_matches('\n').split('\n').collect();
                    while lines.last().map_or(false, |l| core::clean_line(l.as_bytes()).trim().is_empty()) {
                        lines.pop();
                    }
                    let start = lines.len().saturating_sub(room);
                    lines[start..].join("\n").into_text().unwrap_or_default()
                }
                None => {
                    let lines: Vec<String> = core::log_tail(&j.dir, 32768).into_iter().filter(|l| !l.trim().is_empty()).collect();
                    Text::from(lines[lines.len().saturating_sub(room)..].iter().map(|l| Line::raw(l.clone())).collect::<Vec<_>>())
                }
            };
            let cmd: String = j.meta.cmd.chars().take(70).collect();
            let block = rounded(MUTED).title(Span::styled(format!(" {} ", j.name()), Style::default().bold()))
                .title_bottom(Line::styled(format!(" {cmd} · {} ", crate::words::tilde(&j.meta.cwd)), Style::default().fg(MUTED)).right_aligned());
            f.render_widget(Paragraph::new(text).block(block), mid);
        }
    }
    if info_h > 0 {
        f.render_widget(Paragraph::new(info).block(rounded(MUTED)), low);
    }

    let flash = app.flash.as_ref().filter(|(_, t)| t.elapsed() < Duration::from_secs(3)).map(|(m, _)| m.clone());
    let keys: Line = match flash {
        Some(m) => Line::styled(m, Style::default().fg(RED).bold()),
        None => {
            let mut spans = vec![];
            for (k, d) in [("⏎", "attach"), ("x", "stop"), ("r", "rerun"), ("d", "delete"), ("q", "quit")] {
                spans.push(Span::styled(k, Style::default().bold()));
                spans.push(Span::styled(format!(" {d}   "), Style::default().fg(MUTED)));
            }
            Line::from(spans)
        }
    };
    let [l, r] = Layout::horizontal([Constraint::Min(10), Constraint::Length(keys.width() as u16)]).areas(bottom);
    f.render_widget(Paragraph::new(app.vitals.line()).block(Block::default().padding(ratatui::widgets::Padding::left(1))), l);
    f.render_widget(Paragraph::new(keys), r);
}

fn info_lines(j: &Job) -> Vec<Line<'static>> {
    let muted = Style::default().fg(MUTED);
    let mut out = vec![];
    for (name, hist) in &j.status.metrics {
        let vals: Vec<f64> = hist.iter().map(|h| h.1).collect();
        out.push(Line::from(vec![Span::styled(format!("{name:<10}"), muted), Span::styled(spark(&vals, 24), Style::default().fg(SKY)),
                                 Span::raw(format!(" {}", vals.last().copied().unwrap_or(0.0)))]));
    }
    for (k, vs) in [("url", &j.status.urls), ("artifact", &j.status.artifacts)] {
        for v in vs {
            out.push(Line::from(vec![Span::styled(format!("{k:<10}"), muted), Span::raw(v.clone())]));
        }
    }
    let evs: Vec<core::Event> = core::last_events(&j.project, 65536).into_iter().filter(|e| e.job == j.id).collect();
    for e in &evs[evs.len().saturating_sub(4)..] {
        let extra = ["text", "keys", "error"].iter().find_map(|k| e.detail.get(*k).and_then(|v| v.as_str())).unwrap_or("");
        out.push(Line::from(vec![
            Span::styled(format!("{} ", &core::stamp(e.t)[11..]), muted),
            Span::styled(format!("{:<6} {}", e.actor, e.action), if e.actor == "agent" { Style::default().fg(ACCENT) } else { Style::default() }),
            Span::styled(if extra.is_empty() { String::new() } else { format!("  {}", extra.chars().take(90).collect::<String>()) }, muted),
        ]));
    }
    let _ = summary;
    out
}

// ------------------------------------------------------------------ machine readings for the bottom bar
#[derive(Default)]
struct Vitals {
    load: Option<f64>,
    mem: Option<String>,
    gpu: Vec<String>,
}

impl Vitals {
    fn sample(&mut self) {
        let mut l = [0f64; 3];
        if unsafe { libc::getloadavg(l.as_mut_ptr(), 3) } > 0 {
            self.load = Some(l[0]);
        }
        self.mem = mem();
        self.gpu = Command::new("nvidia-smi").args(["--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"])
            .stderr(Stdio::null()).output().ok()
            .map(|o| String::from_utf8_lossy(&o.stdout).lines().map(|s| s.trim().to_string()).filter(|s| !s.is_empty()).collect())
            .unwrap_or_default();
    }
    fn line(&self) -> Line<'static> {
        let muted = Style::default().fg(MUTED);
        let mut v = vec![];
        if let Some(l) = self.load {
            v.extend([Span::styled("load ", muted), Span::raw(format!("{l:.1}   "))]);
        }
        if !self.gpu.is_empty() {
            v.extend([Span::styled("gpu ", muted), Span::raw(format!("{}   ", self.gpu.iter().map(|g| format!("{g}%")).collect::<Vec<_>>().join(" · ")))]);
        }
        if let Some(m) = &self.mem {
            v.extend([Span::styled("mem ", muted), Span::raw(m.clone())]);
        }
        Line::from(v)
    }
}

#[cfg(target_os = "linux")]
fn mem() -> Option<String> {
    let s = std::fs::read_to_string("/proc/meminfo").ok()?;
    let get = |k: &str| s.lines().find(|l| l.starts_with(k))?.split_whitespace().nth(1)?.parse::<f64>().ok();
    let (total, avail) = (get("MemTotal:")?, get("MemAvailable:")?);
    Some(format!("{:.0}/{:.0}G", (total - avail) / 1048576.0, total / 1048576.0))
}

#[cfg(not(target_os = "linux"))]
fn mem() -> Option<String> {
    let total: f64 = String::from_utf8_lossy(&Command::new("sysctl").args(["-n", "hw.memsize"]).output().ok()?.stdout).trim().parse().ok()?;
    let vm = String::from_utf8_lossy(&Command::new("vm_stat").output().ok()?.stdout).into_owned();
    let page: f64 = vm.lines().next()?.split("page size of ").nth(1)?.split_whitespace().next()?.parse().ok()?;
    let pages = |k: &str| vm.lines().find(|l| l.starts_with(k)).and_then(|l| l.split(':').nth(1)?.trim().trim_end_matches('.').parse::<f64>().ok()).unwrap_or(0.0);
    let used = (pages("Pages active") + pages("Pages wired down") + pages("Pages occupied by compressor")) * page;
    Some(format!("{:.0}/{:.0}G", used / 1073741824.0, total / 1073741824.0))
}
