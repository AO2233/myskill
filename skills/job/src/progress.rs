//! One progress model for every job: samples (done, total, unit) read from the output, rate and ETA from them.
//! Facts come from `::job KEY VALUE` lines first, then generic heuristics (N%, a/b sizes, N/M counts, ETA).

use fancy_regex::Regex;
use std::sync::LazyLock;

macro_rules! re {
    ($name:ident, $pat:expr) => {
        pub static $name: LazyLock<Regex> = LazyLock::new(|| Regex::new($pat).unwrap());
    };
}

re!(DIRECTIVE, r"^\s*::job\s+(\w+)\s*(.*)$");
re!(PCT, r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s?%");
re!(SIZES, r"(?<![\w.])([\d.]+)\s?([KMGT]i?B|B)\s?/\s?([\d.]+)\s?([KMGT]i?B|B)\b");
re!(COUNT, r"(?<![\d./:-])(\d+)\s?/\s?(\d+)(?![\d./-]|:\d)");
re!(COUNT_HINT, r"(?i)step|epoch|iter|batch|layer|it/s|s/it|\[|\]|#\d|build|compil|download|fetch|resolv|install|test|frame|file|item|sample|chunk|page|task");
re!(ETA, r"(?:ETA|eta|remaining|left)[:\s]+(\d+(?::\d+)+|(?:\d+d)?(?:\d+h)?(?:\d+m(?!s))?(?:\d+s)?)\b|<(\d+:\d\d(?::\d\d)?)[,\]]");
re!(PROMPT, r"(?i)\[[yn]/[yn]\]|\([yn]/[yn]\)|\(yes/no[^)]*\)|\[yes/no\]|password[^:\n]*:\s*$|passphrase[^:\n]*:\s*$|\?\s*$|press (enter|return|any key)");
re!(SERVE, r"\bserve\b|uvicorn|gunicorn|--listen|http\.server|llama-server|--port\b|runserver|\bvite\b|npm run dev|next dev");

fn is(re: &Regex, s: &str) -> bool {
    re.is_match(s).unwrap_or(false)
}

pub fn prompt(line: &str) -> bool {
    is(&PROMPT, line)
}

pub fn serves(cmd: &str) -> bool {
    is(&SERVE, cmd)
}

#[derive(Clone, Debug, PartialEq)]
pub struct Sample {
    pub done: f64,
    pub total: f64,
    pub unit: String,
    pub eta: Option<f64>,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Fact {
    Progress(Sample),
    Eta(f64),
    Rate(f64),
    Metric(String, f64),
    Phase(String),
    Url(String),
    Artifact(String),
    Asking(String),
}

fn unit_mult(u: &str) -> f64 {
    match u.to_uppercase().trim_end_matches('B') {
        "K" => 1e3,
        "M" => 1e6,
        "G" => 1e9,
        "T" => 1e12,
        "KI" => 1024.0,
        "MI" => 1024f64.powi(2),
        "GI" => 1024f64.powi(3),
        "TI" => 1024f64.powi(4),
        _ => 1.0,
    }
}

/// '1:02:03' / '5m30s' / '2h' -> seconds.
pub fn parse_clock(s: &str) -> Option<f64> {
    if s.is_empty() {
        return None;
    }
    if s.contains(':') {
        let mut sec = 0.0;
        for p in s.split(':') {
            if p.is_empty() || !p.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            sec = sec * 60.0 + p.parse::<f64>().ok()?;
        }
        return Some(sec);
    }
    let re = regex::Regex::new(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$").unwrap();
    let c = re.captures(s)?;
    if (1..=4).all(|i| c.get(i).is_none()) {
        return None;
    }
    let g = |i: usize| c.get(i).map_or(0.0, |m| m.as_str().parse().unwrap_or(0.0));
    Some(g(1) * 86400.0 + g(2) * 3600.0 + g(3) * 60.0 + g(4))
}

/// '::job progress 3 10 files' -> Fact; None for an ordinary or malformed line.
pub fn parse_directive(line: &str) -> Option<Fact> {
    let c = DIRECTIVE.captures(line).ok()??;
    let key = c.get(1)?.as_str();
    let rest = c.get(2).map_or("", |m| m.as_str()).trim();
    let words: Vec<&str> = rest.split_whitespace().collect();
    let num = |s: &str| s.parse::<f64>().ok();
    match key {
        "progress" => {
            let w0 = *words.first()?;
            if let Some(p) = w0.strip_suffix('%') {
                return Some(Fact::Progress(Sample { done: num(p)?, total: 100.0, unit: "%".into(), eta: None }));
            }
            let done = num(w0)?;
            if words.len() == 1 {
                return (0.0..=1.0).contains(&done)
                    .then(|| Fact::Progress(Sample { done, total: 1.0, unit: String::new(), eta: None }));
            }
            let total = num(words[1]).filter(|t| *t > 0.0)?;
            Some(Fact::Progress(Sample { done, total, unit: words[2..].join(" "), eta: None }))
        }
        "eta" => parse_clock(rest).or_else(|| num(rest)).map(Fact::Eta),
        "rate" => num(words.first()?).map(Fact::Rate),
        "metric" => (words.len() == 2).then(|| num(words[1]).map(|v| Fact::Metric(words[0].into(), v))).flatten(),
        "phase" if !rest.is_empty() => Some(Fact::Phase(rest.into())),
        "url" if !rest.is_empty() => Some(Fact::Url(rest.into())),
        "artifact" if !rest.is_empty() => Some(Fact::Artifact(rest.into())),
        "asking" if !rest.is_empty() => Some(Fact::Asking(rest.into())),
        _ => None,
    }
}

/// The latest progress-looking line among the last ones.
pub fn parse_heuristic(lines: &[String]) -> Option<Sample> {
    for line in lines.iter().rev().take(60) {
        if line.is_empty() || line.len() > 400 || is(&DIRECTIVE, line) {
            continue;
        }
        let mut s: Option<Sample> = None;
        if let Ok(Some(c)) = SIZES.captures(line) {
            let n = |i: usize| c.get(i).unwrap().as_str().parse::<f64>().unwrap_or(0.0);
            let done = n(1) * unit_mult(c.get(2).unwrap().as_str());
            let total = n(3) * unit_mult(c.get(4).unwrap().as_str());
            if total > 0.0 && done <= total * 1.001 {
                s = Some(Sample { done, total, unit: "B".into(), eta: None });
            }
        }
        if s.is_none() && is(&COUNT_HINT, line) {
            let mut best: Option<(u64, u64)> = None;
            for c in COUNT.captures_iter(line).flatten() {
                let a: u64 = c[1].parse().unwrap_or(0);
                let b: u64 = c[2].parse().unwrap_or(0);
                if b > 1 && a <= b && best.map_or(true, |x| b > x.1) {
                    best = Some((a, b));
                }
            }
            if let Some((a, b)) = best {
                s = Some(Sample { done: a as f64, total: b as f64, unit: String::new(), eta: None });
            }
        }
        if s.is_none() {
            if let Ok(Some(c)) = PCT.captures(line) {
                let v: f64 = c[1].parse().unwrap_or(1000.0);
                if v <= 100.0 {
                    s = Some(Sample { done: v, total: 100.0, unit: "%".into(), eta: None });
                }
            }
        }
        let Some(mut s) = s else { continue };
        if let Ok(Some(c)) = ETA.captures(line) {
            s.eta = c.get(1).or(c.get(2)).and_then(|m| parse_clock(m.as_str()));
        }
        return Some(s);
    }
    None
}

pub fn detail(s: &Sample) -> String {
    if s.unit == "B" {
        return format!("{} / {}", crate::words::human(s.done), crate::words::human(s.total));
    }
    if s.unit == "%" || (s.unit.is_empty() && s.total == 1.0) {
        return String::new();
    }
    let u = if s.unit.is_empty() { String::new() } else { format!(" {}", s.unit) };
    format!("{}/{}{u}", s.done, s.total)
}

/// Rate and ETA from samples over time.
#[derive(Default)]
pub struct Tracker {
    hist: Vec<(f64, f64)>,
    key: Option<(f64, String)>,
}

impl Tracker {
    const WINDOW: f64 = 120.0;

    pub fn add(&mut self, s: &Sample, now: f64) {
        let key = Some((s.total, s.unit.clone()));
        if key != self.key || self.hist.last().map_or(false, |h| s.done < h.1) {
            self.hist.clear();
            self.key = key;
        }
        if self.hist.last().map_or(true, |h| now - h.0 >= 1.0 || s.done != h.1) {
            self.hist.push((now, s.done));
        }
        let last = *self.hist.last().unwrap();
        self.hist.retain(|h| now - h.0 <= Self::WINDOW);
        if self.hist.is_empty() {
            self.hist.push(last);
        }
    }

    pub fn rate(&self) -> Option<f64> {
        let (&(t0, d0), &(t1, d1)) = (self.hist.first()?, self.hist.last()?);
        if t1 - t0 < 3.0 {
            return None;
        }
        Some(if d1 <= d0 { 0.0 } else { (d1 - d0) / (t1 - t0) })
    }

    /// None below 1% done: work started all at once finishes mostly at the end.
    pub fn eta(&self, s: &Sample) -> Option<f64> {
        let r = self.rate().filter(|r| *r > 0.0)?;
        (s.done >= 0.01 * s.total).then(|| ((s.total - s.done) / r).max(0.0))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn h(line: &str) -> Option<(f64, f64, String)> {
        parse_heuristic(&[line.to_string()]).map(|s| (s.done, s.total, s.unit))
    }

    #[test]
    fn heuristics() {
        assert_eq!(h(" 42%|████      | 420/1000 [00:10<00:14, 41.2it/s]"), Some((420.0, 1000.0, "".into())));
        assert_eq!(h("Epoch 2/3 step 192/600 loss 0.3"), Some((192.0, 600.0, "".into())));
        assert_eq!(h("downloaded 1.5GiB/3.0GiB"), Some((1.5 * 1024f64.powi(3), 3.0 * 1024f64.powi(3), "B".into())));
        assert_eq!(h("progress 55.5% done"), Some((55.5, 100.0, "%".into())));
        assert_eq!(h("date 2024/12/01 nothing"), None);
        assert_eq!(h("version 1.2/3"), None);
        let s = parse_heuristic(&["50% eta 1m30s".into()]).unwrap();
        assert_eq!(s.eta, Some(90.0));
    }

    #[test]
    fn directives() {
        assert_eq!(parse_directive("::job progress 3 10 files"),
                   Some(Fact::Progress(Sample { done: 3.0, total: 10.0, unit: "files".into(), eta: None })));
        assert_eq!(parse_directive("::job progress 42%").map(|f| matches!(f, Fact::Progress(_))), Some(true));
        assert_eq!(parse_directive("::job metric loss 0.31"), Some(Fact::Metric("loss".into(), 0.31)));
        assert_eq!(parse_directive("::job eta 1:02:03"), Some(Fact::Eta(3723.0)));
        assert_eq!(parse_directive("::job bogus 1"), None);
        assert_eq!(parse_directive("::job progress 2"), None);
    }

    #[test]
    fn prompts() {
        assert!(prompt("Continue? [y/N]"));
        assert!(prompt("[sudo] password for ao: "));
        assert!(!prompt("compiling foo"));
    }
}
