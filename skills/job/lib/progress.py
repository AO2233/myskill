"""One progress model for every job: samples (t, done, total, unit) and what follows from them.

Facts come from, highest priority first:
  1. `::job KEY VALUE...` lines the program prints (parse_directive);
  2. generic heuristics over ordinary output: N%, a/b sizes, N/M counts, ETA (parse_heuristic);
  3. probes: external programs that read output and print `::job` lines (jobd runs them).
No tool is special-cased.
"""
import re
import time

UNITS = {"": 1, "B": 1, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12,
         "KI": 1024, "MI": 1024**2, "GI": 1024**3, "TI": 1024**4}
VOCAB = ("progress", "eta", "rate", "metric", "phase", "url", "artifact", "asking")

DIRECTIVE = re.compile(r"^\s*::job\s+(\w+)\s*(.*)$")
PCT = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s?%")
SIZES = re.compile(r"(?<![\w.])([\d.]+)\s?([KMGT]i?B|B)\s?/\s?([\d.]+)\s?([KMGT]i?B|B)\b")
COUNT = re.compile(r"(?<![\d./:-])(\d+)\s?/\s?(\d+)(?![\d./-]|:\d)")
COUNT_HINT = re.compile(r"step|epoch|iter|batch|layer|it/s|s/it|\[|\]|#\d|build|compil|download|fetch|resolv|install|test"
                        r"|frame|file|item|sample|chunk|page|task", re.I)
ETA = re.compile(r"(?:ETA|eta|remaining|left)[:\s]+(\d+(?::\d+)+|(?:\d+d)?(?:\d+h)?(?:\d+m(?!s))?(?:\d+s)?)\b"
                 r"|<(\d+:\d\d(?::\d\d)?)[,\]]")
PROMPT = re.compile(r"\[[yn]/[yn]\]|\([yn]/[yn]\)|\(yes/no[^)]*\)|\[yes/no\]|password[^:\n]*:\s*$|passphrase[^:\n]*:\s*$"
                    r"|\?\s*$|press (enter|return|any key)", re.I)


def to_bytes(num, unit):
    u = unit.upper().rstrip("B")
    return float(num) * UNITS.get(u, 1)


def parse_clock(s):
    """'1:02:03' / '5m30s' / '2h' -> seconds; None if it is not a duration."""
    if not s:
        return None
    if ":" in s:
        sec = 0
        for part in s.split(":"):
            if not part.isdigit():
                return None
            sec = sec * 60 + int(part)
        return sec
    m = re.fullmatch(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", s)
    if not m or not any(m.groups()):
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def parse_number(s):
    try:
        return float(s)
    except ValueError:
        return None


def parse_directive(line):
    """'::job progress 3 10 files' -> ('progress', {...}); None for an ordinary or malformed line."""
    m = DIRECTIVE.match(line)
    if not m or m.group(1) not in VOCAB:
        return None
    key, rest = m.group(1), m.group(2).strip()
    if key == "progress":
        words = rest.split()
        if not words:
            return None
        if words[0].endswith("%"):
            v = parse_number(words[0][:-1])
            return None if v is None else ("progress", {"done": v, "total": 100.0, "unit": "%"})
        done = parse_number(words[0])
        if done is None:
            return None
        if len(words) == 1:                         # a bare fraction
            return ("progress", {"done": done, "total": 1.0, "unit": ""}) if 0 <= done <= 1 else None
        total = parse_number(words[1])
        if total is None or total <= 0:
            return None
        return "progress", {"done": done, "total": total, "unit": " ".join(words[2:])}
    if key in ("eta", "rate"):
        v = parse_clock(rest) if key == "eta" else parse_number(rest.split()[0]) if rest else None
        if key == "eta" and v is None:
            v = parse_number(rest)
        return None if v is None else (key, v)
    if key == "metric":
        words = rest.split()
        if len(words) != 2 or parse_number(words[1]) is None:
            return None
        return "metric", (words[0], parse_number(words[1]))
    return (key, rest) if rest else None


def parse_heuristic(lines):
    """Latest progress-looking line among the last ones -> {done, total, unit, detail, eta}, or None."""
    for line in reversed(lines[-60:]):
        if not line or len(line) > 400 or DIRECTIVE.match(line):
            continue
        sample = None
        s = SIZES.search(line)
        if s:
            done, total = to_bytes(s.group(1), s.group(2)), to_bytes(s.group(3), s.group(4))
            if total > 0 and done <= total * 1.001:
                sample = {"done": done, "total": total, "unit": "B"}
        if sample is None and COUNT_HINT.search(line):
            counts = [(int(c.group(1)), int(c.group(2))) for c in COUNT.finditer(line)]
            counts = [c for c in counts if 1 < c[1] and c[0] <= c[1]]
            if counts:                       # "Epoch 2/3 … 192/600": the finest-grained count is the progress
                done, total = max(counts, key=lambda c: c[1])
                sample = {"done": float(done), "total": float(total), "unit": ""}
        if sample is None:
            m = PCT.search(line)
            if m and float(m.group(1)) <= 100:
                sample = {"done": float(m.group(1)), "total": 100.0, "unit": "%"}
        if sample is None:
            continue
        e = ETA.search(line)
        sample["eta"] = parse_clock(e.group(1) or e.group(2)) if e else None
        return sample
    return None


def detail(sample):
    u = sample["unit"]
    if u == "B":
        return f"{_h(sample['done'])} / {_h(sample['total'])}"
    if u == "%" or (u == "" and sample["total"] == 1.0):
        return ""
    n = lambda x: f"{x:g}"
    return f"{n(sample['done'])}/{n(sample['total'])}" + (f" {u}" if u else "")


def _h(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


class Tracker:
    """Rate and ETA from samples over time, the same way for every job."""

    WINDOW = 120                                     # seconds of samples used for the rate

    def __init__(self):
        self.hist = []                               # [(t, done)] of the current (total, unit)
        self.key = None

    def add(self, sample, now=None):
        now = now or time.time()
        key = (sample["total"], sample["unit"])
        if key != self.key or (self.hist and sample["done"] < self.hist[-1][1]):
            self.hist, self.key = [], key            # a new stage (new total) or a restart: start over
        if not self.hist or now - self.hist[-1][0] >= 1 or sample["done"] != self.hist[-1][1]:
            self.hist.append((now, sample["done"]))
        self.hist = [h for h in self.hist if now - h[0] <= self.WINDOW] or self.hist[-1:]

    def rate(self):
        """Units of `done` per second, or None while there is too little to say."""
        if len(self.hist) < 2:
            return None
        (t0, d0), (t1, d1) = self.hist[0], self.hist[-1]
        if t1 - t0 < 3 or d1 <= d0:
            return None if t1 - t0 < 3 else 0.0
        return (d1 - d0) / (t1 - t0)

    def eta(self, sample):
        """None below 1% done: work started all at once (20000 games in flight) finishes mostly at the end, so its
        first few completions say nothing about the rest."""
        r = self.rate()
        if not r or sample["done"] < 0.01 * sample["total"]:
            return None
        return max(0.0, (sample["total"] - sample["done"]) / r)


def kind_of(cmd):
    """Only to exempt servers from stall detection; nothing else depends on it."""
    return "serve" if re.search(r"\bserve\b|uvicorn|gunicorn|--listen|http\.server|llama-server|--port\b|runserver"
                                r"|\bvite\b|npm run dev|next dev", cmd) else "run"
