"""Tests for job. Each class gets a private JOB_HOME and tmux server; nothing touches your jobs.

    python3 -m unittest discover -s skills/job/tests -v

The plain-mode classes run everywhere; SystemdTest needs a user systemd session and is skipped without one.
"""
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN, LIB = os.path.join(ROOT, "bin"), os.path.join(ROOT, "lib")
sys.path.insert(0, LIB)
import progress  # noqa: E402


class Env:
    """A private job world: JOB_HOME, tmux socket, notifications to a file."""

    def __init__(self, systemd=False, **extra):
        self.tmp = tempfile.mkdtemp(prefix="job-test-")
        self.home = os.path.join(self.tmp, "home")
        self.sock = "job-test-" + secrets.token_hex(3)
        self.notes = os.path.join(self.tmp, "notify.log")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("JOB_") and k not in ("CLAUDECODE", "TMUX")}
        self.env.update(JOB_HOME=self.home, JOB_TMUX_SOCKET=self.sock, JOB_POLL="0.25",
                        JOB_DAEMON_IDLE="60", JOB_NOTIFY_LOG=self.notes, JOB_STALL="30", SHELL="/bin/bash")
        self.env.update(extra)
        if not systemd:
            self.env["JOB_NO_SYSTEMD"] = "1"
        self.systemd = systemd

    def project(self):
        d = os.path.join(self.tmp, "p-" + secrets.token_hex(3))
        os.makedirs(d)
        return d

    def job(self, *args, cwd=None, actor=None, timeout=60, input=None):
        env = dict(self.env)
        if actor:
            env["JOB_ACTOR"] = actor
        return subprocess.run([os.path.join(BIN, "job"), *args], cwd=cwd or self.tmp, env=env, capture_output=True,
                              text=True, timeout=timeout, input=input)

    def tool(self, name, *args, input=None, cwd=None):
        return subprocess.run([os.path.join(BIN, name), *args], cwd=cwd or self.tmp, env=self.env, capture_output=True,
                              text=True, timeout=30, input=input)

    def tmux(self, *args):
        return subprocess.run(["tmux", "-L", self.sock, *args], capture_output=True, text=True)

    def jobdir(self, cwd, name):
        pd = os.path.join(self.home, "projects", re.sub(r"[^A-Za-z0-9]", "-", cwd))
        ds = [os.path.join(pd, n) for n in os.listdir(pd) if n.startswith(name + "-")]
        return max(ds, key=os.path.getmtime)

    def errors(self):
        try:
            return open(os.path.join(self.home, "errors.log")).read()
        except FileNotFoundError:
            return ""

    def close(self):
        run, pids = os.path.join(self.home, "run"), []
        for n in os.listdir(run) if os.path.isdir(run) else []:
            if n.endswith(".lock"):
                try:
                    with open(os.path.join(run, n)) as f:
                        pid = int(f.read().split()[0])
                    os.kill(pid, signal.SIGTERM)
                    pids.append(pid)
                except (ValueError, IndexError, ProcessLookupError, OSError):
                    pass
        wait_for(lambda: not any(os.path.exists(f"/proc/{p}") for p in pids), timeout=5)
        if self.systemd:
            sys.path.insert(0, LIB)
            sfx = "-" + __import__("hashlib").sha1(self.home.encode()).hexdigest()[:8]
            subprocess.run(["systemctl", "--user", "stop", f"jobd{sfx}", f"job-notify{sfx}", f"jobd-tmux{sfx}"],
                           capture_output=True)
        self.tmux("kill-server")
        try:                                       # tmux leaves its socket file behind
            os.unlink(os.path.join(os.environ.get("TMUX_TMPDIR", "/tmp"), f"tmux-{os.getuid()}", self.sock))
        except FileNotFoundError:
            pass
        wait_for(lambda: not self.recorders(), timeout=10)   # job-exec in the killed panes records their end
        shutil.rmtree(self.tmp, ignore_errors=True)

    def recorders(self):
        """job-exec processes of this world still running."""
        out = []
        for p in os.listdir("/proc"):
            try:
                if p.isdigit():
                    with open(f"/proc/{p}/cmdline", "rb") as f:
                        if self.home.encode() in f.read():
                            out.append(p)
            except OSError:
                pass
        return out


def read(path):
    with open(path) as f:
        return f.read()


def wait_for(pred, timeout=10, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return None


STRAYS = """#!/usr/bin/env bash
set -euo pipefail
bash -c 'trap "" TERM HUP; exec -a {tag}-deaf sleep 300' &
bash -c 'exec -a {tag}-slow bash -c "trap \\"sleep 2; exit 0\\" TERM; while :; do sleep 0.1; done"' &
echo up
exec sleep 300 2>&1 | cat
"""


def strays(tag):
    """Processes left of a STRAYS job: their command lines start with `tag`."""
    out = []
    for p in os.listdir("/proc"):
        try:
            if p.isdigit():
                with open(f"/proc/{p}/cmdline", "rb") as f:
                    if f.read().startswith(tag.encode()):
                        out.append(int(p))
        except OSError:
            pass
    return out


def check_stop_ends_the_whole_job(t):
    """`exec java … | grep`: the shell dies on SIGTERM at once, so its end was recorded and `job stop` returned
    while children that ignore SIGTERM, or take a while to exit, kept running."""
    tag = "zz-stoptest-" + secrets.token_hex(3)
    script = os.path.join(t.p, "s.sh")
    with open(script, "w") as f:
        f.write(STRAYS.format(tag=tag))
    os.chmod(script, 0o755)
    try:
        t.run_job("strays", script)
        t.assertTrue(wait_for(lambda: len(strays(tag)) == 2, timeout=10), "both children start")
        time.sleep(0.5)                                       # their traps are set
        r = t.w.job("stop", "strays", "--grace", "4", cwd=t.p)
        t.assertEqual(r.returncode, 0, r.stderr)
        t.assertIn("killed by SIGKILL after 4s (1 process)", r.stdout)   # the deaf one; the slow one made it in time
        t.assertEqual(strays(tag), [])
        t.assertIn("stopped by", t.wait("strays").stdout.splitlines()[0])
    finally:
        for pid in strays(tag):
            os.kill(pid, signal.SIGKILL)


class Base(unittest.TestCase):
    systemd = False

    @classmethod
    def setUpClass(cls):
        cls.w = Env(systemd=cls.systemd)

    @classmethod
    def tearDownClass(cls):
        cls.w.close()

    def setUp(self):
        self.p = self.w.project()

    def tearDown(self):
        self.assertEqual(self.w.errors(), "", "errors.log must stay empty")

    def run_job(self, name, *cmd, **kw):
        r = self.w.job("run", name, *cmd, cwd=self.p, **kw)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return r

    def wait(self, name, *args, **kw):
        return self.w.job("wait", name, *args, cwd=self.p, **kw)


# ---------------------------------------------------------------------- pure functions
class ProgressTest(unittest.TestCase):
    def test_directives(self):
        pd = progress.parse_directive
        self.assertEqual(pd("::job progress 3 10 files"), ("progress", {"done": 3, "total": 10, "unit": "files"}))
        self.assertEqual(pd("::job progress 42%"), ("progress", {"done": 42, "total": 100, "unit": "%"}))
        self.assertEqual(pd("::job progress 0.5"), ("progress", {"done": 0.5, "total": 1, "unit": ""}))
        self.assertEqual(pd("::job eta 1h2m"), ("eta", 3720))
        self.assertEqual(pd("::job metric loss 0.31"), ("metric", ("loss", 0.31)))
        for bad in ("::job progress", "::job progress x", "::job progress 5", "::job progress 1 0", "::job nonsense 1",
                    "::job metric loss", "::job metric loss x", "job progress 1 2", "::job eta soon"):
            self.assertIsNone(pd(bad), bad)

    def test_heuristics_cover_common_tools(self):
        ph = progress.parse_heuristic
        aria = ph(["[#2089b0 400MiB/1.0GiB(39%) CN:16 DL:23MiB ETA:26s]"])
        self.assertEqual((aria["unit"], aria["eta"]), ("B", 26))
        self.assertAlmostEqual(aria["done"] / aria["total"], 400 / 1024, places=3)
        tq = ph(["Epoch 2/3:  32%|███   | 192/600 [03:12<06:48, 2.0it/s]"])
        self.assertEqual((tq["done"], tq["total"], tq["eta"]), (192, 600, 408))
        self.assertEqual(ph(["   Building [=====>   ] 95/240: serde"])["done"], 95)
        self.assertEqual(ph(["Downloading 12.5 MB / 50 MB"])["unit"], "B")
        self.assertIsNone(ph(["date 2024/12/03", "ratio 3/4"]))       # counts without a hint are not progress

    def test_tracker(self):
        t, now = progress.Tracker(), 1000.0
        for i in range(11):
            t.add({"done": i * 10.0, "total": 200.0, "unit": ""}, now + i)
        self.assertAlmostEqual(t.rate(), 10.0)
        self.assertAlmostEqual(t.eta({"done": 100.0, "total": 200.0}), 10.0)
        self.assertIsNone(t.eta({"done": 100.0, "total": 20000.0}))    # under 1% done: no guess
        t.add({"done": 0.0, "total": 50.0, "unit": ""}, now + 12)       # a new stage starts over
        self.assertIsNone(t.rate())

    def test_prompt(self):
        for s in ("Continue? [Y/n]", "Password:", "Proceed (yes/no/[fingerprint])", "Press Enter to continue"):
            self.assertTrue(progress.PROMPT.search(s), s)
        self.assertFalse(progress.PROMPT.search("Compiling foo v1.0"))


class EventsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def emitters(self, n_proc, n_each, max_bytes, pause=0.0):
        code = ("import sys; sys.path.insert(0, %r); import jobcore as c; c.EVENTS_MAX = %d\n"
                "import time\n"
                "for i in range(%d): c.emit(%r, {'id': 'j', 'name': 'j'}, 'x', 'system', i=i, pad='p' * 200); time.sleep(%r)"
                % (LIB, max_bytes, n_each, self.tmp, pause))
        procs = [subprocess.Popen([sys.executable, "-c", code], env=dict(os.environ, JOB_HOME=self.tmp))
                 for _ in range(n_proc)]
        for p in procs:
            self.assertEqual(p.wait(), 0)

    def test_concurrent_appends_stay_whole_lines(self):
        self.emitters(8, 200, 1 << 30)
        lines = open(os.path.join(self.tmp, "events")).read().splitlines()
        self.assertEqual(len(lines), 1600)
        for line in lines:
            json.loads(line)

    def test_reader_follows_rotation(self):
        import jobcore as core
        reader = core.EventReader(os.path.join(self.tmp, "events"), at_end=False)
        seen = []
        stop = threading.Event()

        def follow():
            while not stop.is_set():
                seen.extend(reader.read())
                time.sleep(0.01)
        t = threading.Thread(target=follow)
        t.start()
        self.emitters(1, 300, 20_000, pause=0.002)       # rotates every ~70 events, a read every ~5 events
        time.sleep(0.2)
        stop.set()
        t.join()
        seen.extend(reader.read())
        nums = [e["detail"]["i"] for e in seen]
        self.assertEqual(nums, list(range(300)))       # rotating twice between two reads could lose some; not here


# ---------------------------------------------------------------------- the commands, plain mode
class RunTest(Base):
    def test_run_wait_log(self):
        r = self.run_job("hello", "for i in 1 2 3; do echo step $i/3; sleep 0.3; done")
        self.assertIn("next: job wait hello", r.stdout)
        r = self.wait("hello")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertTrue(r.stdout.startswith("hello: exit 0"), r.stdout)
        self.assertIn("     3\tstep 3/3", r.stdout)
        r = self.w.job("log", "hello", "-n", "2", cwd=self.p)
        self.assertEqual(r.stdout.splitlines()[-1].split("\t")[1], "[job] ended: exit 0")

    def test_status_is_the_commands_even_2_and_124(self):
        for code in (2, 124):
            self.run_job(f"c{code}", f"sleep 1.2; exit {code}")
            r = self.wait(f"c{code}", "--json")
            self.assertEqual(r.returncode, code)
            ev = json.loads(r.stdout)
            self.assertEqual((ev["state"], ev["exit"]["code"]), ("failed", code))

    def test_killed_by_signal(self):
        self.run_job("sig", "sleep 1.2; kill -9 $$")
        r = self.wait("sig")
        self.assertEqual(r.returncode, 137)
        self.assertIn("killed by SIGKILL", r.stdout.splitlines()[0])

    def test_fails_at_once_is_reported_by_run(self):
        r = self.w.job("run", "typo", "no-such-command-xyz", cwd=self.p)
        self.assertEqual(r.returncode, 127)
        self.assertIn("ended at once", r.stdout)

    def test_multi_argument_command_keeps_quoting(self):
        self.run_job("args", sys.executable, "-c", "print('a b' + \"!\")")
        self.assertEqual(self.wait("args").returncode, 0)
        self.assertIn("a b!", self.w.job("log", "args", cwd=self.p).stdout)

    def test_bad_names_and_missing_command(self):
        self.assertEqual(self.w.job("run", "bad name", "true", cwd=self.p).returncode, 1)
        self.assertEqual(self.w.job("run", "x", cwd=self.p).returncode, 1)
        self.assertIn("no job", self.w.job("wait", "nothing-here", cwd=self.p).stderr)

    def test_follow_returns_status(self):
        r = self.w.job("run", "-f", "fol", "echo hi; exit 3", cwd=self.p)
        self.assertEqual(r.returncode, 3)
        self.assertIn("hi", r.stdout)

    def test_ls_projects_and_all(self):
        self.run_job("here", "sleep 3")
        other = self.w.project()
        self.assertEqual(self.w.job("run", "there", "sleep 3", cwd=other).returncode, 0)
        mine = self.w.job("ls", cwd=self.p).stdout
        self.assertIn("here", mine)
        self.assertNotIn("● there", mine)                         # not a row: a count of live jobs elsewhere
        self.assertIn("+ 1 live in other projects: there [", mine)
        self.assertIn("there", self.w.job("ls", "--all", cwd=self.p).stdout)
        empty = self.w.project()
        self.assertIn("live in other projects", self.w.job("ls", cwd=empty).stdout)
        self.w.job("stop", "here", cwd=self.p)
        self.w.job("stop", "there", cwd=other)

    def test_rerun(self):
        self.run_job("rr", "echo first")
        self.wait("rr")
        r = self.w.job("rerun", "-f", "rr", "--", "echo second", cwd=self.p)
        self.assertEqual(r.returncode, 0)
        self.assertIn("second", self.w.job("log", "rr", cwd=self.p).stdout)


class WaitTest(Base):
    def test_match(self):
        self.run_job("srv", "echo booting; sleep 0.5; echo 'Listening on :8000'; sleep 20")
        r = self.wait("srv", "-m", "Listening|Traceback")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn(">    2\tListening on :8000", r.stdout)
        self.assertIn("-a 2", r.stdout)
        self.w.job("stop", "srv", cwd=self.p)

    def test_match_in_output_printed_right_before_exit(self):
        self.run_job("race", "sleep 1.5; echo Traceback; exit 1")
        r = self.wait("race", "-m", "Traceback")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("matched", r.stdout.splitlines()[0])

    def test_idle_timeout_asking_stalled(self):
        self.run_job("quiet", "echo hi; sleep 30")
        r = self.wait("quiet", "-i", "1")
        self.assertEqual(r.returncode, 124)
        self.assertIn("no new output", r.stdout.splitlines()[0])
        r = self.wait("quiet", "-t", "0.5")
        self.assertEqual(r.returncode, 124)
        self.assertIn("waited", r.stdout.splitlines()[0])
        self.w.job("stop", "quiet", cwd=self.p)
        fast = Env(JOB_STALL="2")
        try:
            p = fast.project()
            fast.job("run", "hang", "echo hi; sleep 30", cwd=p)
            r = fast.job("wait", "hang", cwd=p)
            self.assertEqual(r.returncode, 124)
            self.assertIn("stalled", r.stdout.splitlines()[0])
            fast.job("run", "prompt", "read -p 'Password: ' x", cwd=p)   # quiet at a prompt: asking, never stalled
            r = fast.job("wait", "prompt", cwd=p)
            self.assertIn("asks for input", r.stdout.splitlines()[0])
            self.assertEqual(fast.errors(), "")
        finally:
            fast.close()
        self.run_job("ask", "read -p 'Continue? [y/N] ' a; echo got $a")
        r = self.wait("ask")
        self.assertEqual(r.returncode, 124)
        self.assertIn("asks for input: Continue? [y/N]", r.stdout)
        self.assertEqual(self.w.job("send", "ask", "y", cwd=self.p).returncode, 0)
        self.assertEqual(self.wait("ask").returncode, 0)
        self.assertIn("got y", self.w.job("log", "ask", cwd=self.p).stdout)

    def test_user_actions_interrupt_an_agent_wait(self):
        self.run_job("long", "sleep 30")

        def later(*args):
            time.sleep(1.2)
            self.w.job(*args, cwd=self.p, actor="user")
        for args, words in ((("pause", "long"), "the user paused it"), (("resume", "long"), "the user resumed it"),
                            (("watch", "edit", "long", "-i", "99"), "edited this wait's watch")):
            t = threading.Thread(target=later, args=args)
            t.start()
            r = self.wait("long", "-i", "50", actor="agent")
            t.join()
            self.assertEqual(r.returncode, 126, r.stdout)
            self.assertIn(words, r.stdout.splitlines()[0])
        # the agent's own actions do not interrupt it
        t = threading.Thread(target=lambda: (time.sleep(1), self.w.job("pause", "long", cwd=self.p, actor="agent")))
        t.start()
        r = self.wait("long", "-t", "2.5", actor="agent")
        t.join()
        self.assertEqual(r.returncode, 124)
        self.w.job("stop", "long", cwd=self.p)

    def test_watch_file_lives_while_waiting(self):
        self.run_job("w", "sleep 20")
        p = subprocess.Popen([os.path.join(BIN, "job"), "wait", "w", "-m", "never"], cwd=self.p, env=self.w.env,
                             stdout=subprocess.PIPE, text=True)
        d = self.w.jobdir(self.p, "w")
        self.assertTrue(wait_for(lambda: os.listdir(os.path.join(d, "watch")) if os.path.isdir(os.path.join(d, "watch")) else None))
        self.assertIn("-m 'never'", self.w.job("watch", "ls", "w", cwd=self.p).stdout)
        p.send_signal(signal.SIGTERM)
        p.wait()
        # SIGTERM ends Python without running `finally`: the stale watch is pruned on next use
        self.w.job("watch", "ls", "w", cwd=self.p)
        self.assertEqual(os.listdir(os.path.join(d, "watch")), [])
        self.w.job("stop", "w", cwd=self.p)

    def test_jobd_restarted_while_waiting(self):
        self.run_job("jd", "sleep 2; echo end")
        self.w.job("wait", "jd", "-t", "0.3", cwd=self.p)
        pid = int(open(os.path.join(self.w.home, "run", "jobd.lock")).read())
        os.kill(pid, signal.SIGKILL)
        r = self.wait("jd")
        self.assertEqual(r.returncode, 0, r.stdout)


class FailureTest(Base):
    def run_json(self, name):
        d = self.w.jobdir(self.p, name)
        path = os.path.join(d, "run.json")
        return wait_for(lambda: json.load(open(path)) if os.path.exists(path) else None)

    def test_pane_closed_is_a_hangup(self):
        self.run_job("hup", "sleep 30")
        pane = self.run_json("hup")["pane"]
        threading.Timer(1, lambda: self.w.tmux("kill-pane", "-t", pane)).start()
        r = self.wait("hup")
        self.assertEqual(r.returncode, 129, r.stdout)
        self.assertIn("killed by SIGHUP", r.stdout.splitlines()[0])

    def test_recorder_killed_is_lost(self):
        self.run_job("gone", "sleep 30")
        pid = self.run_json("gone")["pid"]
        threading.Timer(1, lambda: os.kill(pid, signal.SIGKILL)).start()
        r = self.wait("gone")
        self.assertEqual(r.returncode, 125, r.stdout)
        self.assertIn("lost", r.stdout.splitlines()[0])

    def test_send_goes_to_the_job_pane_when_the_user_split_the_window(self):
        self.run_job("split", "read line; echo got:$line")
        pane = self.run_json("split")["pane"]
        self.w.tmux("split-window", "-t", pane, "cat")        # the new pane becomes active
        self.assertEqual(self.w.job("send", "split", "hello", cwd=self.p).returncode, 0)
        self.assertEqual(self.wait("split").returncode, 0)
        self.assertIn("got:hello", self.w.job("log", "split", cwd=self.p).stdout)

    def test_broken_and_missing_files(self):
        self.run_job("ok", "echo fine")
        self.wait("ok")
        d = self.w.jobdir(self.p, "ok")
        os.remove(os.path.join(d, "out.log"))
        self.assertIn("no output", self.w.job("log", "ok", cwd=self.p).stderr)
        with open(os.path.join(d, "exit.json"), "w") as f:
            f.write("{not json")
        r = self.w.job("ls", cwd=self.p)
        self.assertEqual(r.returncode, 0)
        self.assertIn("broken", r.stdout)
        r = self.w.job("wait", "ok", cwd=self.p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("broken", r.stderr)
        os.remove(os.path.join(d, "exit.json"))
        shutil.rmtree(d)

    def test_tmux_server_killed(self):
        other = Env()
        try:
            p = other.project()
            other.job("run", "t", "sleep 30", cwd=p)
            threading.Timer(1, lambda: other.tmux("kill-server")).start()
            r = other.job("wait", "t", cwd=p)
            self.assertEqual(r.returncode, 129, r.stdout)
            self.assertEqual(other.errors(), "")
        finally:
            other.close()


class AfterTest(Base):
    def test_chain_and_unmet(self):
        self.run_job("a", "sleep 1.2")
        self.assertEqual(self.w.job("run", "--after", "a:ok", "b", "echo b ran", cwd=self.p).returncode, 0)
        self.assertEqual(self.w.job("run", "--after", "b", "c", "echo c ran", cwd=self.p).returncode, 0)
        self.assertEqual(self.w.job("run", "--after", "a:fail", "never", "echo no", cwd=self.p).returncode, 0)
        self.assertEqual(self.wait("c").returncode, 0)
        self.assertIn("c ran", self.w.job("log", "c", cwd=self.p).stdout)
        r = self.wait("never")
        self.assertEqual(r.returncode, 125)
        self.assertIn("a:fail does not hold", r.stdout)

    def test_after_a_watch_and_stop_action(self):
        self.run_job("tr", "for i in 1 2 3 4 5 6 7 8; do echo step $i; sleep 0.4; done")
        self.assertEqual(self.w.job("watch", "add", "tr", "ck", "-m", "step 3", cwd=self.p).returncode, 0)
        self.assertEqual(self.w.job("watch", "add", "tr", "halt", "-m", "step 5", "--action", "stop", cwd=self.p).returncode, 0)
        self.assertEqual(self.w.job("run", "--after", "tr@ck", "ev", "echo eval", cwd=self.p).returncode, 0)
        self.assertEqual(self.wait("ev").returncode, 0)
        r = self.wait("tr")
        self.assertEqual(r.returncode, 143, r.stdout)
        self.assertIn("stopped by watch halt", r.stdout.splitlines()[0])
        self.assertTrue(wait_for(lambda: os.path.exists(self.w.notes) and "◆ tr: ck\tstep 3" in open(self.w.notes).read()))

    def test_cancel_queued(self):
        self.run_job("slow", "sleep 20")
        self.assertEqual(self.w.job("run", "--after", "slow", "q", "echo q", cwd=self.p).returncode, 0)
        self.assertEqual(self.w.job("cancel", "q", cwd=self.p, actor="user").returncode, 0)
        self.assertIn("cancelled", self.w.job("ls", cwd=self.p).stdout)
        self.w.job("stop", "slow", cwd=self.p)


class ReportTest(Base):
    def test_directives_become_status(self):
        self.run_job("tr", "for i in 1 2 3 4 5 6; do echo \"::job progress $i 10 steps\"; echo \"::job metric loss 0.$i\"; "
                           "echo '::job phase warmup'; sleep 0.4; done; sleep 2")
        d = self.w.jobdir(self.p, "tr")
        st = wait_for(lambda: (lambda s: s if s.get("progress") and s["progress"]["done"] >= 5 else None)(
            json.load(open(os.path.join(d, "status.json"))) if os.path.exists(os.path.join(d, "status.json")) else {}))
        self.assertEqual(st["progress"]["unit"], "steps")
        self.assertEqual(st["phase"], "warmup")
        self.assertGreaterEqual(len(st["metrics"]["loss"]), 4)
        self.assertIn("steps", self.w.job("ls", cwd=self.p).stdout)
        self.wait("tr")

    def test_probe(self):
        probe = os.path.join(self.w.tmp, "probe.sh")
        with open(probe, "w") as f:
            f.write("#!/bin/sh\nwhile read l; do case $l in frame*) echo \"::job progress ${l#frame } 50 frames\";; esac; done\n")
        os.chmod(probe, 0o755)
        r = self.w.job("run", "--probe", probe, "render", "for i in 1 2 3 4 5; do echo frame $i; sleep 0.3; done; sleep 2",
                       cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = self.w.jobdir(self.p, "render")
        st = wait_for(lambda: (lambda s: s if (s.get("progress") or {}).get("done") == 5 else None)(
            json.load(open(os.path.join(d, "status.json"))) if os.path.exists(os.path.join(d, "status.json")) else {}))
        self.assertEqual(st["progress"]["unit"], "frames")
        self.wait("render")


class HookTest(Base):
    def test_long_commands_are_found_only_where_they_run(self):
        """Quoted text, heredoc bodies and comments are data: a command that only mentions make is not long."""
        from importlib.machinery import SourceFileLoader
        mod = SourceFileLoader("job_hook", os.path.join(BIN, "job-hook")).load_module()
        heredoc = ("cd x && python3 - <<'EOF'\n"
                   "s.replace('''a''', '''b \"c''')\n"
                   "print(r\"\\\"q\")\n"
                   "EOF\n"
                   "for c in \"make -j8 x\" \"echo job done; pip install x\"; do printf '%s' \"$c\"; done")
        cases = {heredoc: False, 'echo "pip install x"': False, "git commit -m 'make it faster'": False,
                 "ls # then make": False, "cat <<EOF\nmake -j8\nEOF\necho ok": False,
                 "curl -s https://x | grep -o foo": False, "uv run train.py": False,
                 'echo \\"; pip install x': True, "pip install foo": True, "cd x && make -j8": True,
                 "cd x\nmake": True, "for d in a b; do make -C $d; done": True, "sudo apt install -y x": True,
                 "curl -L -o f.tgz https://x": True, "curl -LO https://x": True, "echo $(make)": True,
                 "cat <<'EOF' > f\nhi\nEOF\npip install x": True, "python train.py": True,
                 "python3 /home/x/ml-train/fake/report.py s0": False, "python3 scripts/train_lora.py": True}
        for cmd, want in cases.items():
            self.assertEqual(bool(mod.LONG.search(mod.code_only(cmd))), want, cmd)

    def test_pre_rewrites_background_and_long_commands(self):
        data = {"tool_name": "Bash", "session_id": "s1234567xx",
                "tool_input": {"command": "pip install foo", "description": "Install foo"}}
        out = json.loads(self.w.tool("job-hook", "pre", input=json.dumps(data)).stdout)
        cmd = out["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertRegex(cmd, r"job run -f --id install-foo-[0-9a-f]{4} --session s1234567 install-foo -- 'pip install foo'")
        r = subprocess.run(cmd, shell=True, cwd=self.p, env=self.w.env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, None)
        for skip in ({"command": "ls -la"}, {"command": "job ls"}, {"command": "sleep 5", "run_in_background": True}):
            self.assertEqual(self.w.tool("job-hook", "pre", input=json.dumps({"tool_name": "Bash", "tool_input": skip})).stdout, "")
        self.assertIn("job run -f", self.w.tool("job-hook", "pre", input=json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "python serve.py", "run_in_background": True}})).stdout)

    def test_malformed_input_never_breaks(self):
        for what in ("pre", "session", "prompt"):
            for junk in ("", "not json", "[1,2]", '{"tool_input": 5}', '{"tool_name":"Bash","tool_input":{"command":7}}'):
                r = self.w.tool("job-hook", what, input=junk)
                self.assertEqual((r.returncode, r.stdout), (0, ""), (what, junk))
        errs = self.w.errors()
        if errs:                                          # caught at the boundary, logged: allowed here
            open(os.path.join(self.w.home, "errors.log"), "w").close()

    def test_prompt_reports_changes_once(self):
        hook = lambda: self.w.tool("job-hook", "prompt", input=json.dumps({"session_id": "sess", "cwd": self.p})).stdout
        self.w.tool("job-hook", "session", input=json.dumps({"session_id": "sess", "cwd": self.p}))
        self.run_job("h", "sleep 1.2; exit 4")
        self.wait("h")
        self.w.job("run", "u", "true", cwd=self.p, actor="user")
        line = wait_for(lambda: (lambda s: s if "u" in s else None)(hook()), timeout=5) or ""
        self.assertIn("✗ h exit 4", line)
        self.assertIn("the user started u", line)
        self.assertEqual(hook(), "")


class NotifyTest(Base):
    def test_notifications(self):
        self.run_job("n1", "sleep 1.2")
        self.run_job("n2", "sleep 1.2; echo 'error: boom'; exit 1")
        self.wait("n1")
        self.wait("n2")
        notes = wait_for(lambda: (lambda s: s if "n2" in s and "n1" in s else None)(
            open(self.w.notes).read() if os.path.exists(self.w.notes) else ""))
        self.assertIn("✓ n1 done", notes)
        self.assertIn("✗ n2 failed (exit 1)\terror: boom", notes)


@unittest.skipUnless(shutil.which("systemd-run") and subprocess.run(["systemctl", "--user", "is-system-running"],
                     capture_output=True, text=True).stdout.strip() in ("running", "degraded"), "no user systemd")
class FixesTest(Base):
    """Defects found in review: each test failed before its fix."""

    def test_wait_returns_on_a_job_already_asking_or_stalled(self):
        fast = Env(JOB_STALL="2")
        try:
            p = fast.project()
            fast.job("run", "ask", "read -p 'Proceed? [y/N] ' x; echo got $x", cwd=p)
            fast.job("run", "hang", "echo hi; sleep 60", cwd=p)
            for name, word in (("ask", "asks for input: Proceed? [y/N]"), ("hang", "stalled")):
                d = fast.jobdir(p, name)
                ev = '"' + ("asking" if name == "ask" else "stalled") + '"'
                self.assertTrue(wait_for(lambda: ev in read(os.path.join(os.path.dirname(d), "events")), timeout=20))
                t = time.time()
                r = fast.job("wait", name, cwd=p, timeout=20)          # the event is in the past
                self.assertEqual(r.returncode, 124, r.stdout)
                self.assertIn(word, r.stdout.splitlines()[0])
                self.assertLess(time.time() - t, 8)
            self.assertEqual(fast.job("send", "ask", "y", cwd=p).returncode, 0)
            r = fast.job("wait", "ask", cwd=p, timeout=20)           # answered: not the old asking again
            self.assertEqual(r.returncode, 0, r.stdout)
            fast.job("stop", "hang", "--grace", "1", cwd=p)
            self.assertEqual(fast.errors(), "")
        finally:
            fast.close()

    def test_past_waits_beyond_the_ask_or_stall_already_standing(self):
        fast = Env(JOB_STALL="2")
        try:
            p = fast.project()
            fast.job("run", "pw", "read -p 'Password: ' x; sleep 1; echo got $x; read -p 'Again? [y/N] ' y; "
                     "echo got2 $y", cwd=p)
            r = fast.job("wait", "pw", "--json", cwd=p, timeout=20)
            self.assertEqual((r.returncode, json.loads(r.stdout)["why"]), (124, "asking"), r.stdout)
            r = fast.job("wait", "pw", cwd=p, timeout=20)            # plain wait: the same ask, at once
            self.assertEqual(r.returncode, 124, r.stdout)
            self.assertIn("job wait pw --past", r.stdout)            # and the report says how to wait beyond it
            pane = json.loads(read(os.path.join(fast.jobdir(p, "pw"), "run.json")))["pane"]

            def user():                                          # types in the terminal itself: no send event
                time.sleep(3)
                fast.tmux("send-keys", "-t", pane, "secret", "Enter")
            t = threading.Thread(target=user)
            t.start()
            start = time.time()
            r = fast.job("wait", "pw", "--past", "--json", cwd=p, timeout=30)
            t.join()
            ev = json.loads(r.stdout)
            self.assertGreater(time.time() - start, 2.5, r.stdout)  # not the ask it was told to wait beyond
            self.assertEqual((r.returncode, ev["why"]), (124, "asking"), r.stdout)
            self.assertIn("Again? [y/N]", ev["event"])               # but a new one still wakes it
            fast.tmux("send-keys", "-t", pane, "y", "Enter")
            r = fast.job("wait", "pw", "--past", "--json", cwd=p, timeout=30)
            self.assertEqual((r.returncode, json.loads(r.stdout)["why"]), (0, "ended"), r.stdout)
            self.assertIn("got2 y", fast.job("log", "pw", cwd=p).stdout)

            fast.job("run", "slow", "echo hi; sleep 5; echo moved; sleep 1", cwd=p)
            r = fast.job("wait", "slow", "--json", cwd=p, timeout=20)
            self.assertEqual((r.returncode, json.loads(r.stdout)["why"]), (124, "stalled"), r.stdout)
            r = fast.job("wait", "slow", "--past", "--json", cwd=p, timeout=30)
            self.assertEqual((r.returncode, json.loads(r.stdout)["why"]), (0, "ended"), r.stdout)
            self.assertEqual(fast.errors(), "")
        finally:
            fast.close()

    def test_run_options_after_the_name(self):
        self.run_job("first", "echo one")
        self.assertEqual(self.wait("first").returncode, 0)
        r = self.w.job("run", "second", "--after", "first:ok", "--", "echo two", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("queued second", r.stdout)
        self.assertEqual(self.wait("second").returncode, 0)
        self.assertIn("two", self.w.job("log", "second", cwd=self.p).stdout)
        r = self.w.job("run", "third", "-f", "--", "echo", "-f", cwd=self.p)        # -f after `--` is the command's
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("-f", self.w.job("log", "third", cwd=self.p).stdout)

    def test_acting_by_name_stays_in_this_project(self):
        other = self.w.project()
        self.w.job("run", "train", "sleep 20", cwd=other)
        r = self.w.job("stop", "train", cwd=self.p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("give its id", r.stderr)
        jid = os.path.basename(self.w.jobdir(other, "train"))
        self.assertEqual(self.w.job("log", "train", cwd=self.p).returncode, 0)     # reading may reach it
        self.assertEqual(self.w.job("stop", jid, "--grace", "1", cwd=self.p).returncode, 0)

    def test_rerun_of_a_job_whose_directory_is_gone(self):
        gone = self.w.project()
        self.w.job("run", "x", "true", cwd=gone)
        jid = os.path.basename(self.w.jobdir(gone, "x"))
        wait_for(lambda: os.path.exists(os.path.join(self.w.jobdir(gone, "x"), "exit.json")))
        shutil.rmtree(gone)
        r = self.w.job("rerun", jid, cwd=self.p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("is gone", r.stderr)

    def test_hook_does_not_wrap_commands_that_call_job(self):
        for cmd in ("cd /tmp && job wait foo", "if true; then job run a b; fi", "~/.local/bin/job wait x"):
            r = self.w.tool("job-hook", "pre", input=json.dumps(
                {"tool_name": "Bash", "tool_input": {"command": cmd, "run_in_background": True}}))
            self.assertEqual(r.stdout, "", cmd)

    def test_older_runs_tail_and_live_elsewhere(self):
        """Two rows of one name were taken for a duplicate; a job started from a subdirectory went unseen."""
        for _ in range(2):
            self.run_job("again", "true")
            self.assertEqual(self.wait("again").returncode, 0)
        rows = [l for l in self.w.job("ls", cwd=self.p).stdout.splitlines() if l.split()[1:2] == ["again"]]
        self.assertEqual(len(rows), 2)
        self.assertNotIn("older run", rows[0])
        self.assertIn("older run]", rows[1])
        sub = os.path.join(self.p, "sub")
        os.makedirs(sub)
        self.assertEqual(self.w.job("run", "elsewhere", "sleep 20", cwd=sub).returncode, 0)
        self.assertRegex(self.w.job("ls", cwd=self.p).stdout, r"\+ 1 live in other projects: elsewhere \[")
        self.assertIn("[job] ended: exit 0", self.w.job("tail", "again", cwd=self.p).stdout)
        self.w.job("stop", "elsewhere", "--grace", "1", cwd=sub)

    def test_stop_ends_the_whole_job(self):
        check_stop_ends_the_whole_job(self)

    def test_reused_pid_is_not_the_recorder(self):
        import backend
        self.assertTrue(backend.runs(os.getpid(), "python"))
        self.assertFalse(backend.runs(os.getpid(), "job-exec"))
        self.assertFalse(backend.runs(1 << 30, "x"))


class KeepTest(Base):
    """Jobs stay, ended or not, until `job rm` deletes them."""

    def age(self, name, days):
        """Pretend the job ended `days` ago."""
        d = self.w.jobdir(self.p, name)
        path = os.path.join(d, "exit.json")
        ex = json.loads(read(path))
        ex["ended"] -= days * 86400
        with open(path, "w") as f:
            json.dump(ex, f)
        return d

    def test_old_jobs_are_kept_and_listed(self):
        self.run_job("old", "echo kept")
        self.assertEqual(self.wait("old").returncode, 0)
        d = self.age("old", 30)
        time.sleep(1.5)                                   # several jobd ticks
        self.assertTrue(os.path.isdir(d))
        self.assertIn("old", self.w.job("ls", cwd=self.p).stdout)
        self.assertIn("kept", self.w.job("log", "old", cwd=self.p).stdout)

    def test_rm(self):
        self.run_job("a", "true")
        self.run_job("b", "true")
        self.run_job("c", "true")
        self.run_job("live", "sleep 20")
        for n in "abc":
            self.assertEqual(self.wait(n).returncode, 0)
        self.age("a", 10)
        r = self.w.job("rm", "live", "a", cwd=self.p)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stderr, r"live \(live-[0-9a-f]{4}\) is running")   # which run: ids, not just names
        self.assertIn("a", self.w.job("ls", cwd=self.p).stdout)          # nothing deleted
        r = self.w.job("rm", "--ended", "--older-than", "5", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("deleted 1 job(s): a ", r.stdout)
        r = self.w.job("rm", "b", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.w.job("rm", "--ended", cwd=self.p)
        self.assertIn("deleted 1 job(s): c ", r.stdout)
        out = self.w.job("ls", cwd=self.p).stdout
        self.assertIn("live", out)
        self.assertNotIn(" b ", out)
        self.assertEqual(self.w.job("rm", "b", cwd=self.p).returncode, 1)
        self.w.job("stop", "live", "--grace", "1", cwd=self.p)


class HarnessTest(unittest.TestCase):
    """Claude Code's commands, found through /proc as job top lists them."""

    def test_finds_a_command_its_progress_and_stops_it(self):
        import backend
        import harness
        tmp = tempfile.mkdtemp(prefix="job-test-")
        tasks = os.path.join(tmp, f"claude-{os.getuid()}", "-proj", "sess-1", "tasks")
        os.makedirs(tasks)
        out = open(os.path.join(tasks, "bt3st.output"), "wb")
        inner = "echo step 1/4; sleep 30"
        shell = "true && eval " + "'" + inner.replace("'", "'\"'\"'") + "'" + " && pwd -P"
        proc = subprocess.Popen(["sh", "-c", shell], stdout=out, stderr=out, start_new_session=True)
        try:
            t = harness.Tasks()
            rows = wait_for(lambda: [r for r in t.scan(now=time.time() + 10) if r["task"] == "bt3st"
                                     and r["status"]["progress"]], timeout=5)
            self.assertTrue(rows)
            r = rows[0]
            self.assertEqual((r["cmd"], r["state"], r["session"], r["pgid"]), (inner, "running", "sess-1", proc.pid))
            self.assertAlmostEqual(r["status"]["progress"]["frac"], 0.25)
            backend.signal_group(r["pgid"], signal.SIGTERM)
            proc.wait(5)
            rows = [r for r in t.scan() if r["task"] == "bt3st"]
            self.assertEqual(rows[0]["state"], "ended")
        finally:
            if proc.poll() is None:
                proc.kill()
            out.close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_command_of_and_wrapped_jobs(self):
        import harness
        argv = ["/usr/bin/zsh", "-c", "source snap 2>/dev/null || true && eval 'echo '\"'\"'hi'\"'\"' && ls' && pwd -P"]
        self.assertEqual(harness.command_of(argv), "echo 'hi' && ls")
        self.assertTrue(harness.WRAPPED.match("'/home/a/.claude/skills/job/bin/job' run -f --id x-1 x -- 'pip i'"))
        self.assertFalse(harness.WRAPPED.match("echo job run"))


class SystemdTest(Base):
    systemd = True

    def test_scope_pause_resume_stop(self):
        self.run_job("sd", "for i in $(seq 1 100); do echo $i; sleep 0.2; done")
        d = self.w.jobdir(self.p, "sd")
        run = wait_for(lambda: json.load(open(os.path.join(d, "run.json"))) if os.path.exists(os.path.join(d, "run.json")) else None)
        self.assertEqual(run["unit"], "job-" + os.path.basename(d))
        self.assertEqual(self.w.job("pause", "sd", cwd=self.p).returncode, 0)
        st = wait_for(lambda: json.load(open(os.path.join(d, "status.json"))).get("state") == "paused", timeout=5)
        self.assertTrue(st, "status should say paused")
        n = len(self.w.job("log", "sd", "-n", "0", cwd=self.p).stdout.splitlines())
        time.sleep(1)
        self.assertEqual(len(self.w.job("log", "sd", "-n", "0", cwd=self.p).stdout.splitlines()), n)
        self.assertEqual(self.w.job("resume", "sd", cwd=self.p).returncode, 0)
        self.assertEqual(self.w.job("stop", "sd", cwd=self.p).returncode, 0)
        r = self.wait("sd")
        self.assertEqual(r.returncode, 143, r.stdout)

    def test_stop_ends_the_whole_scope(self):
        check_stop_ends_the_whole_job(self)


if __name__ == "__main__":
    unittest.main()
