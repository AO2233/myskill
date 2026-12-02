# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=8,<9", "pyte>=0.8"]
# ///
"""job top: live view of every job. Terminal background, one accent color, state carried by glyph + color."""
import importlib.util
import os
import re
import shutil
import subprocess
import time

import pyte
from rich.style import Style

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widget import Widget
from textual.widgets import DataTable, Static

spec = importlib.util.spec_from_file_location("job", os.path.join(os.path.dirname(os.path.realpath(__file__)), "job.py"))
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)

ACCENT, SKY, GREEN, YELLOW, RED = "#cba6f7", "#89dceb", "#a6e3a1", "#f9e2af", "#f38ba8"
MUTED = "bright_black"
TRACK = "#45475a"
PULSE = ["#cba6f7", "#b896e0", "#a487c9", "#9078b2", "#a487c9", "#b896e0"]
ERROR = re.compile(r"error|exception|traceback|failed|killed|denied|not found", re.I)


def bar(frac, width=14):
    """Gradient line bar: accent -> sky, green when complete, dim track for the rest."""
    a, b = (0xcb, 0xa6, 0xf7), (0x89, 0xdc, 0xeb)
    full = int(frac * width)
    t = Text()
    for i in range(width):
        if i < full:
            k = i / max(width - 1, 1)
            t.append("━", style=GREEN if frac >= 1 else "#%02x%02x%02x" % tuple(round(a[j] + (b[j] - a[j]) * k) for j in range(3)))
        else:
            t.append("━", style=TRACK)
    return t


def ago(sec):
    return job.dur(sec) or "0s"


class Host:
    """Machine readings for the bottom bar."""

    def __init__(self):
        self.prev_net = self.prev_cpu = self.t = None

    def sample(self):
        now = time.time()
        dt = now - self.t if self.t else None
        self.t = now
        out = {}
        try:
            iface = re.search(r"dev (\S+)", job.sh("ip", "route", "get", "1.1.1.1")).group(1)
            rx = next(int(l.split(":", 1)[1].split()[0]) for l in open("/proc/net/dev") if l.strip().startswith(iface + ":"))
            if self.prev_net is not None and dt:
                out["net"] = (rx - self.prev_net) / dt
            self.prev_net = rx
        except Exception:
            pass
        v = [int(x) for x in open("/proc/stat").readline().split()[1:]]
        cpu = (sum(v), v[3] + v[4])
        if self.prev_cpu and cpu[0] > self.prev_cpu[0]:
            out["cpu"] = 1 - (cpu[1] - self.prev_cpu[1]) / (cpu[0] - self.prev_cpu[0])
        self.prev_cpu = cpu
        if shutil.which("nvidia-smi"):
            out["gpu"] = [line.split(",")[0].strip() for line in job.sh(
                "nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits").strip().splitlines()]
        mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo")}
        out["mem"] = f"{(mem['MemTotal'] - mem['MemAvailable']) / 1024**2:.0f}/{mem['MemTotal'] / 1024**2:.0f}G"
        out["yield"] = os.path.exists(os.path.join(job.ARIA, "yield.json"))
        return out


KEYS = {"enter": "\r", "tab": "\t", "shift+tab": "\x1b[Z", "backspace": "\x7f", "up": "\x1b[A", "down": "\x1b[B",
        "right": "\x1b[C", "left": "\x1b[D", "home": "\x1b[H", "end": "\x1b[F", "insert": "\x1b[2~",
        "delete": "\x1b[3~", "pageup": "\x1b[5~", "pagedown": "\x1b[6~"}


def vt_color(c):
    """pyte color -> Rich color: 'default', ANSI names ('brown' is yellow), 'bright…' or 'rrggbb'."""
    if c == "default":
        return None
    if len(c) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in c):
        return "#" + c
    base = c.removeprefix("bright").replace("brown", "yellow")
    return ("bright_" if c.startswith("bright") else "") + base


class Term(Widget, can_focus=True):
    """A job's real terminal: its pty output run through a VT emulator. While focused, keys go straight to the job."""
    DEFAULT_CSS = "Term { height: 1fr; background: ansi_default; }"

    def __init__(self, **kw):
        super().__init__(**kw)
        self.jid, self.live, self.pos, self.dims = None, False, 0, None
        self.vt = pyte.Screen(80, 24)
        self.stream = pyte.ByteStream(self.vt)

    def show(self, jid, live):
        if (jid, live) != (self.jid, self.live):
            self.jid, self.live = jid, live
            self.restart()

    def restart(self):
        """New screen at the widget's size, replay the recent output, and make the job's pty the same size."""
        self.dims = (max(self.size.width, 20), max(self.size.height, 2))
        self.vt = pyte.Screen(*self.dims)
        self.stream = pyte.ByteStream(self.vt)
        log = os.path.join(job.job_dir(self.jid), "out.log") if self.jid else ""
        self.pos = max(0, os.path.getsize(log) - 262144) if os.path.exists(log) else 0
        if self.live:
            job.resize(self.jid, *self.dims)
        self.poll(force=True)

    def poll(self, force=False):
        data = b""
        if self.jid:
            try:
                with open(os.path.join(job.job_dir(self.jid), "out.log"), "rb") as f:
                    f.seek(self.pos)
                    data = f.read()
                    self.pos = f.tell()
            except OSError:
                pass
        if data:
            self.stream.feed(data)
        if data or force:
            self.refresh()

    def on_resize(self, _):
        if self.jid and (max(self.size.width, 20), max(self.size.height, 2)) != self.dims:
            self.restart()

    def render(self):
        vt, out = self.vt, Text(no_wrap=True, overflow="crop")
        cx, cy = (vt.cursor.x, vt.cursor.y) if self.live and not vt.cursor.hidden else (-1, -1)
        for y in range(vt.lines):
            row, run, style = vt.buffer[y], "", None
            for x in range(vt.columns):
                c = row[x]
                st = Style(color=vt_color(c.fg), bgcolor=vt_color(c.bg), bold=c.bold, italic=c.italics,
                           underline=c.underscore, reverse=c.reverse != (x == cx and y == cy),
                           dim=x == cx and y == cy and not self.has_focus)
                if st != style and run:
                    out.append(run, style)
                    run = ""
                run, style = run + c.data, st
            out.append(run, style)
            if y < vt.lines - 1:
                out.append("\n")
        return out

    def on_key(self, ev):
        if ev.key == "escape":                      # leave the terminal (handled by the app)
            return
        ev.stop()
        ev.prevent_default()
        data = KEYS.get(ev.key) or ev.character
        if data and self.live:
            self.send(data)

    def on_paste(self, ev):
        if self.live:
            self.send(ev.text)

    def send(self, data):
        try:
            job.send(self.jid, data)
        except RuntimeError as e:
            self.app.flash(str(e)[:70])

    def on_focus(self):
        self.app.show_log()
        self.refresh()

    def on_blur(self):
        self.app.show_log()
        self.refresh()


class JobTop(App):
    TITLE = "jobs"
    CSS = f"""
    Screen {{ background: ansi_default; layers: base; }}
    #jobs {{ border: round {ACCENT}; border-title-color: {ACCENT}; border-title-style: bold;
             border-subtitle-color: ansi_bright_black; height: auto; max-height: 60%; padding: 0 1;
             background: ansi_default; }}
    #out {{ border: round ansi_bright_black; border-title-color: ansi_default; border-title-style: bold;
            border-subtitle-color: ansi_bright_black; height: 1fr; padding: 0 1; background: ansi_default; }}
    DataTable, DataTable:focus {{ background: ansi_default; background-tint: 0%; height: auto; scrollbar-size: 0 0; }}
    DataTable > .datatable--header {{ background: ansi_default; color: ansi_bright_black; text-style: none; }}
    DataTable > .datatable--cursor {{ background: #313244; text-style: none; }}
    DataTable > .datatable--hover {{ background: ansi_default; }}
    DataTable > .datatable--header-hover {{ background: ansi_default; }}
    #log {{ background: ansi_default; }}
    #bar {{ height: 1; padding: 0 1; background: ansi_default; }}
    #vitals {{ width: 1fr; }}
    #keys {{ width: auto; }}
    #out:focus-within {{ border: round {YELLOW}; border-title-color: {YELLOW}; }}
    """
    BINDINGS = [("q", "quit", "quit"), ("escape", "back", "back"), ("p", "pause", "pause"), ("x", "stop", "stop"),
                ("i", "type", "type"), ("j", "down", ""), ("k", "up", "")]
    COLUMNS = (("", "st", 1), ("NAME", "name", 20), ("PROGRESS", "prog", 19), ("", "detail", 22),
               ("RATE", "rate", 10), ("ETA", "eta", 6), ("AGE", "age", 6))

    def compose(self) -> ComposeResult:
        with Vertical(id="jobs"):
            yield DataTable(cursor_type="row", cell_padding=1, cursor_foreground_priority="renderable")
        with Vertical(id="out"):
            yield Static(id="log")
            yield Term(id="term")
        with Horizontal(id="bar"):
            yield Static(id="vitals")
            yield Static(id="keys")

    def on_mount(self):
        self.jobs, self.ids, self.tick, self.confirm, self.host = [], [], 0, 0, Host()
        self.query_one("#jobs").border_title = "jobs"
        t = self.query_one(DataTable)
        for label, key, width in self.COLUMNS:
            t.add_column(Text(label, justify="right" if key in ("rate", "eta", "age") else "left"), key=key, width=width)
        self.show_keys()
        self.on_resize(None)
        self.load()
        self.set_interval(2, self.load)
        self.set_interval(0.15, self.pulse)
        self.set_interval(1, self.show_log)
        self.set_interval(0.1, lambda: self.query_one(Term).poll())

    # ---------------------------------------------------------- data
    def load(self):
        self.run_worker(self.fetch, thread=True, exclusive=True)

    def fetch(self):
        jobs, vitals = job.snapshot(), self.host.sample()
        self.call_from_thread(self.apply, jobs, vitals)

    def apply(self, jobs, vitals):
        t = self.query_one(DataTable)
        selected = self.selected()
        self.jobs = jobs
        ids = [j["id"] for j in jobs]
        if ids != self.ids:
            t.clear()
            for j in jobs:
                t.add_row(*self.cells(j), key=j["id"])
            self.ids = ids
            if selected and selected["id"] in ids:
                t.move_cursor(row=ids.index(selected["id"]))
        else:
            for j in jobs:
                for (_, key, _), value in zip(self.COLUMNS, self.cells(j)):
                    t.update_cell(j["id"], key, value)
        counts = {}
        for j in jobs:
            s = "asking" if j.get("asking") else "stalled" if j["stalled"] else j["state"]
            counts[s] = counts.get(s, 0) + 1
        self.query_one("#jobs").border_subtitle = " · ".join(
            f"{counts[s]} {s}" for s in ("running", "queued", "paused", "asking", "stalled", "failed") if counts.get(s))
        self.show_vitals(vitals)
        self.show_log()

    def selected(self):
        t = self.query_one(DataTable)
        return self.jobs[t.cursor_row] if self.jobs and 0 <= t.cursor_row < len(self.jobs) else None

    # ---------------------------------------------------------- rendering
    def glyph(self, j):
        if j.get("asking"):
            return Text("?", style=f"bold {YELLOW}")
        if j["stalled"]:
            return Text("!", style=f"bold {YELLOW}")
        if j["state"] == "running":
            return Text("●", style=PULSE[self.tick % len(PULSE)])
        return Text(job.GLYPH[j["state"]], style={"queued": MUTED, "paused": YELLOW, "done": GREEN, "failed": RED,
                                                  "stopped": MUTED, "lost": RED}[j["state"]])

    def cells(self, j):
        now, st, g = time.time(), j["state"], j["progress"]
        ended = st in ("done", "failed", "stopped", "lost")
        name = Text(j["name"], style=MUTED if st in ("done", "stopped") else "")
        detail, rate, eta = Text(""), Text(""), Text("")
        if st == "done":
            prog = Text(f"done in {ago(j['elapsed'])}", style=GREEN)
        elif st == "failed":
            prog = Text(f"exit {j['code']}" if j["code"] is not None else "failed", style=RED)
            detail = Text(j["error"] or j["last"], style=RED)
        elif st in ("stopped", "lost"):
            prog = Text(st, style=MUTED if st == "stopped" else RED)
        elif g:
            prog = bar(g["frac"]) + Text(f" {g['frac'] * 100:3.0f}%", style="bold")
            detail = Text(j["note"] or g["detail"], style=YELLOW if j["note"] else MUTED)
        else:
            prog = Text(st, style=MUTED)
            detail = Text(j["note"] or j["last"], style=MUTED)
        if j["stalled"]:
            detail = Text("stalled", style=YELLOW)
        if j.get("asking"):
            prog, detail = Text("needs input", style=f"bold {YELLOW}"), Text("enter to answer", style=YELLOW)
        if not ended:
            if j["rx_rate"]:
                rate = Text(f"{job.human(j['rx_rate'])}/s", style=SKY, justify="right")
            if j["eta"] and st == "running":
                eta = Text(job.dur(j["eta"]), style=YELLOW, justify="right")
        age = Text(ago(now - j["ended"]) if ended else ago(j["elapsed"]), style=MUTED, justify="right")
        return self.glyph(j), name, prog, detail, rate, eta, age

    def pulse(self):
        self.tick += 1
        t = self.query_one(DataTable)
        for j in self.jobs:
            if j["state"] == "running" and not j["stalled"] and j["id"] in self.ids:
                t.update_cell(j["id"], "st", self.glyph(j))

    def show_log(self):
        out, log, term = self.query_one("#out"), self.query_one("#log", Static), self.query_one(Term)
        j = self.selected()
        meta = job.read_json(os.path.join(job.job_dir(j["id"]), "meta.json")) or {} if j else {}
        if not j or meta.get("aria2"):
            log.display, term.display = True, False
            term.show(None, False)
            if not j:
                out.border_title = out.border_subtitle = ""
                log.update(Text("\n  no jobs   ·   job run -- CMD   ·   job get URL", style=MUTED))
                return
            lines = [f"→ {meta.get('target', '')}", f"  {j['cmd'][4:]}"] + ([j["error"]] if j["error"] else [])
            log.update(Text("\n".join(lines), style=RED if j["state"] == "failed" else ""))
        else:
            log.display, term.display = False, True
            term.show(j["id"], j["state"] in ("running", "paused") and
                      os.path.exists(os.path.join(job.job_dir(j["id"]), "in")))
        where = f"{j['cmd'][:70]}  ·  {j['cwd'].replace(os.path.expanduser('~'), '~')}"
        if term.has_focus:
            out.border_title = f"{j['name']}  ·  typing into the job"
            out.border_subtitle = where
        else:
            out.border_title = j["name"]
            out.border_subtitle = ("enter  type into it   ·   " if term.live else "") + where
        self.show_keys()

    def show_vitals(self, v):
        t = Text()

        def item(label, value):
            if t:
                t.append("   ")
            t.append(label + " ", style=MUTED)
            t.append(value)
        if "net" in v:
            t.append("↓ ", style=SKY)
            t.append(f"{job.human(v['net'])}/s")
        if "cpu" in v:
            item("cpu", f"{v['cpu'] * 100:.0f}%")
        if v.get("gpu"):
            item("gpu", " · ".join(f"{u}%" for u in v["gpu"]))
        item("mem", v["mem"])
        if v.get("yield"):
            t.append("   downloads yielding to install", style=YELLOW)
        self.query_one("#vitals", Static).update(t)

    def flash(self, warn):
        self.show_keys(warn)
        self.set_timer(3, self.show_keys)

    def show_keys(self, warn=None):
        t = Text()
        if not warn and self.query_one(Term).has_focus:
            t.append("esc", style="bold")
            t.append(" back to the list", style=MUTED)
        elif warn:
            t.append(warn, style=f"bold {RED}")
        else:
            wide = self.size.width >= 100
            for k, d in (("↑↓", "select"), ("enter", "terminal"), ("p", "pause"), ("x", "stop"), ("q", "quit")):
                t.append(k, style="bold")
                t.append(f" {d}   " if wide else "  ", style=MUTED)
        self.query_one("#keys", Static).update(t)

    # ---------------------------------------------------------- actions
    def action_down(self):
        self.query_one(DataTable).action_cursor_down()

    def action_type(self):
        """Go into the selected job's terminal."""
        term = self.query_one(Term)
        if term.display and term.live:
            term.focus()
        else:
            self.flash("this job takes no input")

    def on_data_table_row_selected(self, _):
        self.action_type()

    def action_back(self):
        if self.query_one(Term).has_focus:
            self.query_one(DataTable).focus()

    def action_up(self):
        self.query_one(DataTable).action_cursor_up()

    def on_resize(self, _):
        """Narrow window: shrink the detail column first so RATE / ETA / AGE stay visible."""
        t = self.query_one(DataTable)
        col = next((c for k, c in t.columns.items() if k.value == "detail"), None)
        if col is None:
            return
        fixed = sum(w for _, key, w in self.COLUMNS if key != "detail") + 2 * len(self.COLUMNS) + 6
        col.width = max(0, min(30, self.size.width - fixed - 2))
        t.refresh()
        self.show_keys()

    def on_data_table_row_highlighted(self, _):
        self.confirm = 0
        self.show_keys()
        self.show_log()

    def action_pause(self):
        j = self.selected()
        if j and j["state"] in ("running", "paused", "queued"):
            self.run_worker(lambda: job.control(j["id"], "resume" if j["state"] == "paused" else "pause"), thread=True)
            self.set_timer(0.5, self.load)

    def action_stop(self):
        j = self.selected()
        if not j or j["state"] not in ("running", "paused", "queued"):
            return
        if self.confirm and time.time() - self.confirm < 3:
            self.confirm = 0
            self.show_keys()
            self.run_worker(lambda: job.control(j["id"], "stop"), thread=True)
            self.set_timer(1, self.load)
        else:
            self.confirm = time.time()
            self.show_keys(f"press x again to stop {j['name']}")
            self.set_timer(3, lambda: self.show_keys() if not self.confirm or time.time() - self.confirm >= 3 else None)


if __name__ == "__main__":
    JobTop(ansi_color=True).run()
