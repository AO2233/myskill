"""Black-box tests for job: they run the `job` binary only, so they hold for any implementation and any platform.

    cargo build --release && python3 -m unittest discover -s skills/job/tests -v

Each test gets a private JOB_HOME and tmux server; nothing touches your jobs. JOB_BIN names the binary
(default: target/release/job next to this directory).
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
import time
import unittest


def slurp(path):
    with open(path) as f:
        return f.read()

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.environ.get("JOB_BIN") or os.path.join(ROOT, "target", "release", "job")


class Env:
    def __init__(self, **extra):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="job-test-"))
        self.home = os.path.join(self.tmp, "home")
        self.sock = "job-test-" + secrets.token_hex(3)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("JOB_") and k not in ("CLAUDECODE", "TMUX", "TMUX_PANE", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID")}
        self.env.update(JOB_HOME=self.home, JOB_TMUX_SOCKET=self.sock, JOB_POLL="0.25", JOB_NO_SYSTEMD="1", JOB_STALL="60", SHELL="/bin/bash")
        self.env.update(extra)

    def project(self, sub=None):
        d = os.path.join(self.tmp, sub or "p-" + secrets.token_hex(3))
        os.makedirs(d, exist_ok=True)
        return d

    def job(self, *args, cwd=None, timeout=60, input=None, **env):
        e = dict(self.env, **env)
        return subprocess.run([BIN, *args], cwd=cwd or self.tmp, env=e, capture_output=True, text=True,
                              timeout=timeout, input=input)

    def jobdir(self, name):
        for root, dirs, files in os.walk(os.path.join(self.home, "projects")):
            ds = [os.path.join(root, d) for d in dirs if d.startswith(name + "-")
                  and os.path.exists(os.path.join(root, d, "meta.json"))]
            if ds:
                return max(ds, key=lambda d: json.loads(slurp(os.path.join(d, "meta.json")))["created"])
        raise AssertionError(f"no job {name}")

    def read(self, name, f):
        try:
            return json.loads(slurp(os.path.join(self.jobdir(name), f)))
        except FileNotFoundError:
            return None

    def close(self):
        subprocess.run(["tmux", "-L", self.sock, "kill-server"], capture_output=True)
        shutil.rmtree(self.tmp, ignore_errors=True)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


class Base(unittest.TestCase):
    extra = {}

    def setUp(self):
        self.e = Env(**self.extra)
        self.p = self.e.project()

    def tearDown(self):
        self.e.close()

    def run_job(self, name, cmd, cwd=None):
        r = self.e.job("run", name, "--", cmd, cwd=cwd or self.p)
        self.assertIn(r.returncode, (0, 1, 2, 3, 124, 127, 143), r.stderr)
        return r

    def wait(self, name, *args, cwd=None, timeout=60):
        return self.e.job("wait", name, *args, cwd=cwd or self.p, timeout=timeout)


class Basics(Base):
    def test_exit_zero_and_output(self):
        self.run_job("hello", "echo hi; sleep 1; echo there")
        r = self.wait("hello")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"^hello: exit 0 after")
        self.assertRegex(r.stdout, r"1\thi\n.*2\tthere")

    def test_exit_codes_pass_through(self):
        self.run_job("three", "sleep 0.5; exit 3")
        self.assertEqual(self.wait("three").returncode, 3)
        self.run_job("t124", "sleep 0.5; exit 124")
        r = self.wait("t124")
        self.assertEqual(r.returncode, 124)
        self.assertIn("exit 124", r.stdout.splitlines()[0])

    def test_killed_by_signal(self):
        self.run_job("sig", "sleep 0.5; kill -TERM $$")
        r = self.wait("sig")
        self.assertEqual(r.returncode, 143)
        self.assertIn("killed by SIGTERM", r.stdout.splitlines()[0])

    def test_pipefail(self):
        self.run_job("pf", "sleep 0.5; false | cat")
        self.assertEqual(self.wait("pf").returncode, 1)

    def test_many_arguments(self):
        r = self.e.job("run", "args", "--", "printf", "%s\\n", "a b", "c", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.wait("args")
        self.assertRegex(r.stdout, r"1\ta b\n.*2\tc")

    def test_fails_at_once(self):
        r = self.e.job("run", "typo", "--", "no-such-command-xyz", cwd=self.p)
        if r.returncode == 0:                                # slower than a second to start (a cold tmux)
            r = self.wait("typo")
        else:
            self.assertIn("ended at once", r.stdout)
        self.assertEqual(r.returncode, 127)

    def test_follow(self):
        r = self.e.job("run", "-f", "fol", "--", "echo one; sleep 0.5; echo two; exit 4", cwd=self.p)
        self.assertEqual(r.returncode, 4)
        self.assertIn("one", r.stdout)
        self.assertIn("two", r.stdout)

    def test_log_numbered(self):
        self.run_job("lg", "seq 1 100")
        self.wait("lg")
        r = self.e.job("log", "lg", "-n", "3", cwd=self.p)
        lines = r.stdout.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("   100\t100", lines)
        self.assertRegex(lines[-1], r"^\s+\d+\t\[job\] ended: exit 0$")

    def test_report_channel(self):
        self.run_job("rep", 'for i in 1 2 3; do echo "progress $i 4 files" >> "$JOB_REPORT"; echo real $i; '
                            'echo "::job metric loss 0.$i"; sleep 0.6; done; sleep 2')
        r = self.wait("rep", "-m", "real 3")
        time.sleep(1.5)
        st = self.e.read("rep", "status.json")
        self.assertEqual((st["progress"]["done"], st["progress"]["total"]), (3, 4))
        self.assertEqual(len(st["metrics"]["loss"]), 3)
        self.assertNotRegex(r.stdout, r"\d\tprogress")         # never in the output
        self.assertNotRegex(r.stdout, r"\d\t::job")            # skipped in reports
        log = self.e.job("log", "rep", cwd=self.p).stdout
        self.assertNotIn("::job", log)
        self.assertRegex(log, r"\b3\treal 2")                 # numbering kept

    def test_env_and_cwd(self):
        r = self.e.job("run", "env", "--", "echo $FOO $JOB_NAME; pwd", cwd=self.p, FOO="bar")
        self.assertEqual(r.returncode, 0)
        r = self.wait("env")
        self.assertIn("bar env", r.stdout)
        self.assertIn(self.p, r.stdout)


class Wait(Base):
    def test_match(self):
        self.run_job("m", "for i in 1 2 3 4 5; do echo step $i; sleep 0.3; done; sleep 5")
        r = self.wait("m", "-m", "step 3")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("matched /step 3/ at line 3", r.stdout)
        self.assertRegex(r.stdout, r">    3\tstep 3")
        r = self.wait("m", "-m", "step", "-a", "3")
        self.assertIn("at line 4", r.stdout)
        self.e.job("stop", "m", cwd=self.p)

    def test_match_after_end(self):
        self.run_job("me", "echo ready now")
        time.sleep(1.5)
        r = self.wait("me", "-m", "ready")
        self.assertEqual(r.returncode, 0)
        self.assertIn("matched", r.stdout)

    def test_timeout_and_idle(self):
        self.run_job("slow", "echo x; sleep 30")
        t = time.time()
        r = self.wait("slow", "-t", "1")
        self.assertEqual(r.returncode, 124)
        self.assertIn("waited 1s", r.stdout)
        self.assertLess(time.time() - t, 5)
        r = self.wait("slow", "-i", "1")
        self.assertEqual(r.returncode, 124)
        self.assertIn("no new output", r.stdout)
        self.e.job("stop", "slow", cwd=self.p)

    def test_asking_once_then_answer(self):
        self.run_job("ask", "read -p 'Continue? [y/N] ' a; echo got $a")
        r = self.wait("ask", timeout=30)
        self.assertEqual(r.returncode, 124, r.stdout)
        self.assertIn("asks for input: Continue? [y/N]", r.stdout)
        r = self.wait("ask", "-t", "2")                      # reported once: this wait waits beyond it
        self.assertIn("waited", r.stdout)
        self.assertEqual(self.e.job("send", "ask", "y", cwd=self.p).returncode, 0)
        r = self.wait("ask")
        self.assertEqual(r.returncode, 0)
        self.assertIn("got y", r.stdout)

    def test_json(self):
        self.run_job("js", "exit 2")
        r = self.wait("js", "--json")
        d = json.loads(r.stdout)
        self.assertEqual((d["why"], d["status"], r.returncode), ("ended", 2, 2))

    def test_gone_when_deleted(self):
        self.run_job("del", "sleep 0.3")
        self.wait("del")
        d = self.e.jobdir("del")
        shutil.rmtree(d)
        r = self.wait("del")
        self.assertNotEqual(r.returncode, 0)

    def test_lost_recorder(self):
        self.run_job("lost", "sleep 30")
        time.sleep(1)
        run = self.e.read("lost", "run.json")
        os.kill(run["pid"], signal.SIGKILL)
        r = self.wait("lost", timeout=20)
        self.assertEqual(r.returncode, 125, r.stdout)
        self.assertIn("lost", r.stdout)


class Stall(Base):
    extra = {"JOB_STALL": "2"}

    def test_stalled(self):
        self.run_job("quiet", "sleep 30")
        r = self.wait("quiet", "-t", "20", timeout=30)
        self.assertEqual(r.returncode, 124)
        self.assertIn("stalled", r.stdout.splitlines()[0])
        self.e.job("stop", "quiet", cwd=self.p)

    def test_server_not_stalled(self):
        self.run_job("srv", "sleep 30 # --port 8000")
        r = self.wait("srv", "-t", "5")
        self.assertIn("waited", r.stdout.splitlines()[0])
        self.e.job("stop", "srv", cwd=self.p)


class Stop(Base):
    def test_stop_and_again(self):
        self.run_job("s", "sleep 100")
        time.sleep(0.5)
        r = self.e.job("stop", "s", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ended on SIGTERM", r.stdout)
        self.assertEqual(self.e.read("s", "exit.json")["by"], "user")
        r = self.e.job("stop", "s", cwd=self.p)
        self.assertEqual(r.returncode, 0)
        self.assertIn("already ended", r.stdout)
        r = self.e.job("ls", cwd=self.p)
        self.assertIn("stopped by user", r.stdout)

    def test_stop_kills_stubborn(self):
        self.run_job("stub", "trap '' TERM; sleep 100")
        time.sleep(0.5)
        r = self.e.job("stop", "stub", "--grace", "1", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("SIGKILL", r.stdout)

    def test_stop_waits_for_pipeline(self):
        self.run_job("pipe", "exec sh -c 'trap \"sleep 1; exit\" TERM; while :; do sleep 0.1; done' | cat")
        time.sleep(0.5)
        r = self.e.job("stop", "pipe", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        run = self.e.read("pipe", "run.json")
        out = subprocess.run(["ps", "-A", "-o", "pgid="], capture_output=True, text=True).stdout.split()
        self.assertNotIn(str(run["pgid"]), out)

    def test_send_keys_interrupt(self):
        self.run_job("int", "sleep 100")
        time.sleep(0.5)
        self.assertEqual(self.e.job("send", "int", "--keys", "C-c", cwd=self.p).returncode, 0)
        r = self.wait("int")
        self.assertEqual(r.returncode, 130)


class Leftovers(Base):
    def test_background_child_stopped(self):
        self.run_job("bg", "sleep 100 & echo $! > pid; echo started")
        r = self.wait("bg")
        self.assertEqual(r.returncode, 0)
        pid = int(slurp(os.path.join(self.p, "pid")))
        time.sleep(0.5)
        self.assertFalse(alive(pid))
        self.assertIn("left running", r.stdout)
        self.assertEqual(self.e.read("bg", "exit.json")["leftovers"], 1)

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("setsid"), "Linux reaper")
    def test_daemonized_child_stopped(self):
        self.run_job("ds", "setsid sleep 100 & sleep 0.3; pgrep -n -f 'sleep 100' > pid; echo ok")
        r = self.wait("ds")
        pid = int(slurp(os.path.join(self.p, "pid")))
        time.sleep(0.5)
        self.assertFalse(alive(pid), r.stdout)

    def test_pipe_closed_after_end(self):
        self.run_job("pp", "echo x")
        self.wait("pp")
        time.sleep(0.5)
        d = self.e.jobdir("pp")
        ps = subprocess.run(["ps", "-A", "-o", "args="], capture_output=True, text=True).stdout
        self.assertNotIn(os.path.join(d, "out.log"), ps)


class Names(Base):
    def test_other_project_by_name(self):
        a, b = self.e.project("a"), self.e.project("b")
        self.run_job("far", "sleep 100", cwd=a)
        time.sleep(0.5)
        r = self.e.job("log", "far", cwd=b)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.e.job("stop", "far", cwd=b)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("stopped far", r.stdout)

    def test_ambiguous_across_projects(self):
        a, b, c = self.e.project("a"), self.e.project("b"), self.e.project("c")
        self.run_job("dup", "sleep 0.2", cwd=a)
        self.run_job("dup", "sleep 0.2", cwd=b)
        r = self.e.job("log", "dup", cwd=c)
        self.assertEqual(r.returncode, 1)
        self.assertIn("give its id", r.stderr)
        r = self.e.job("log", "dup", cwd=a)                   # this project's wins
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_git_root_is_the_project(self):
        repo = self.e.project("repo")
        os.makedirs(os.path.join(repo, ".git"))
        s1, s2 = self.e.project("repo/one"), self.e.project("repo/two")
        self.run_job("sub", "sleep 0.2", cwd=s1)
        r = self.e.job("ls", cwd=s2)
        self.assertIn("sub", r.stdout)

    def test_rerun_and_older(self):
        self.run_job("again", "echo first")
        self.wait("again")
        r = self.e.job("rerun", "again", "--", "echo second", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.wait("again")
        self.assertIn("second", r.stdout)
        r = self.e.job("ls", cwd=self.p)
        self.assertEqual(r.stdout.count("older run"), 1)

    def test_rm(self):
        self.run_job("live", "sleep 100")
        self.run_job("dead", "true")
        self.wait("dead")
        r = self.e.job("rm", "live", cwd=self.p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Nothing was deleted", r.stderr)
        r = self.e.job("rm", "dead", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("dead", self.e.job("ls", cwd=self.p).stdout)
        self.e.job("stop", "live", cwd=self.p)

    def test_bad_name(self):
        r = self.e.job("run", "bad name", "--", "true", cwd=self.p)
        self.assertEqual(r.returncode, 1)
        self.assertIn("bad name", r.stderr)


class Aliases(Base):
    """What agents typed that the earlier version refused."""

    def test_wait_long_options(self):
        self.run_job("al", "echo ready; sleep 30")
        r = self.e.job("wait", "al", "--for", "ready", "--timeout", "10", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.e.job("wait", "al", "--timeout", "1", cwd=self.p)
        self.assertEqual(r.returncode, 124, r.stderr)
        self.e.job("stop", "al", cwd=self.p)

    def test_run_name_option_and_detach(self):
        r = self.e.job("run", "-n", "nm", "--", "true", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.e.job("run", "dt", "-d", "--", "true", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.wait("dt").returncode, 0)

    def test_status_is_ls(self):
        self.run_job("st", "true")
        self.wait("st")
        r = self.e.job("status", "st", cwd=self.p)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("st", r.stdout)


class Hook(Base):
    def hook(self, what, data, **env):
        return self.e.job("hook", what, input=json.dumps(data) if isinstance(data, dict) else data, cwd=self.p, **env)

    def test_pre_rewrites_background(self):
        r = self.hook("pre", {"tool_name": "Bash", "session_id": "abcdef123",
                              "tool_input": {"command": "sleep 5", "run_in_background": True, "description": "Nap time"}})
        # sleep is never wrapped
        self.assertEqual(r.stdout, "")
        r = self.hook("pre", {"tool_name": "Bash", "session_id": "abcdef123",
                              "tool_input": {"command": "python x.py", "run_in_background": True, "description": "Run X"}})
        out = json.loads(r.stdout)["hookSpecificOutput"]
        cmd = out["updatedInput"]["command"]
        self.assertIn(" run -f --id run-x-", cmd)
        self.assertIn("--session abcdef12 run-x -- 'python x.py'", cmd)
        self.assertEqual(out["updatedInput"]["run_in_background"], True)

    def test_pre_long_foreground(self):
        r = self.hook("pre", {"tool_name": "Bash", "tool_input": {"command": "cd x && cargo build --release"}})
        self.assertIn("updatedInput", r.stdout)
        r = self.hook("pre", {"tool_name": "Bash", "tool_input": {"command": "ls -la"}})
        self.assertEqual(r.stdout, "")
        r = self.hook("pre", {"tool_name": "Bash", "tool_input": {"command": "job wait x", "run_in_background": True}})
        self.assertEqual(r.stdout, "")

    def test_pre_bad_input(self):
        for data in ("", "not json", "[1,2]", json.dumps({"tool_input": 3})):
            r = self.hook("pre", data)
            self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_prompt_news_once(self):
        data = {"session_id": "sess-1", "cwd": self.p}
        self.hook("session", data)
        self.run_job("news", "exit 1")
        self.wait("news")
        r = self.hook("prompt", data)
        self.assertIn("✗ news exit 1", r.stdout)
        r = self.hook("prompt", data)
        self.assertEqual(r.stdout, "")

    def stop_hook(self, *commands, **more):
        tasks = [{"id": str(i), "type": "shell", "status": "running", "command": c} for i, c in enumerate(commands)]
        r = self.hook("stop", {"session_id": "abcdef123", "cwd": self.p, "background_tasks": tasks, **more})
        self.assertEqual(r.returncode, 0)
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout else ""

    def own_job(self, name, cmd):
        r = self.e.job("run", name, "--", cmd, cwd=self.p, CLAUDECODE="1", CLAUDE_CODE_SESSION_ID="abcdef123")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_stop_reminds_once(self):
        self.own_job("long", "sleep 30")
        self.assertEqual(self.stop_hook("job wait long -n 20"), "")
        self.assertEqual(self.stop_hook(stop_hook_active=True), "")
        self.assertIn("long (", self.stop_hook("job wait longer"))
        self.assertEqual(self.stop_hook(), "")
        self.hook("session", {"session_id": "abcdef123", "cwd": self.p})     # resumed: the waits are gone
        self.assertIn("long (", self.stop_hook())
        self.e.job("stop", "long", cwd=self.p)

    def test_stop_reminds_again_for_a_new_question(self):
        self.own_job("ask", "read -p 'Password: ' a; read -p 'Continue? [y/N] ' b; sleep 30")
        self.assertEqual(self.wait("ask").returncode, 124)
        self.assertIn("Password", self.stop_hook())
        self.assertEqual(self.stop_hook(), "")
        self.e.job("send", "ask", "x", cwd=self.p)
        self.assertIn("Continue?", self.wait("ask").stdout)
        self.assertIn("Continue?", self.stop_hook())
        self.e.job("stop", "ask", cwd=self.p)

    def test_stop_quiet(self):
        self.run_job("other", "sleep 30")                                     # not this session's
        self.own_job("srv", "sleep 30 # --port 80")                           # a server is meant to keep running
        self.own_job("short", "true")
        self.wait("short")
        self.assertEqual(self.stop_hook(), "")
        for data in ("", "not json", json.dumps({"session_id": "abcdef123"})):
            r = self.hook("stop", data)
            self.assertEqual((r.returncode, r.stdout), (0, ""))
        for n in ("other", "srv"):
            self.e.job("stop", n, cwd=self.p)

    def test_statusline(self):
        self.run_job("sl", "sleep 30")
        time.sleep(0.5)
        r = self.e.job("hook", "statusline", cwd=self.p)
        self.assertIn("sl", r.stdout)
        self.e.job("stop", "sl", cwd=self.p)


if __name__ == "__main__":
    unittest.main()
