"""Tests for worker loop fixes: background quota refresh, wait_until_idle exit race, and run_seat idle-kill retry."""
import datetime
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import uuid
import zoneinfo
from unittest import mock

try:
    import redis
except ImportError:  # pragma: no cover
    redis = None

from thebees import config as thebees_config
from thebees import headroom, store, worker

try:
    from tests.e2e_isolation import isolate_redis_keys, read_complete_jsonl
except ModuleNotFoundError:
    from e2e_isolation import isolate_redis_keys, read_complete_jsonl

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
SRC = os.path.join(ROOT, "src")
URL = os.environ.get("THEBEES_TEST_URL", "redis://127.0.0.1:6379/15")
DAY = 86400
ZONE = zoneinfo.ZoneInfo("America/New_York")


def redis_up():
    try:
        up = redis is not None and redis.Redis.from_url(URL).ping()
    except redis.RedisError:
        up = False
    if not up and os.environ.get("THEBEES_TEST_REQUIRE_REDIS"):
        raise RuntimeError(f"THEBEES_TEST_REQUIRE_REDIS is set but Redis is not reachable at {URL}")
    return up


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class WaitUntilIdleBoundaryTest(unittest.TestCase):
    """Item 2: a seat that exits at the idle boundary must not be reported as exit 124."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make_worker(self, timeout=0.05):
        w = worker.Worker.__new__(worker.Worker)
        w.seat = {"kind": "cmd"}
        w.workspace = self.tmp
        w.seat_timeout = timeout
        w.turn_started_at = None
        w.watch_model = lambda *_: None
        w.record_model = lambda *_: ""
        return w

    def test_wait_until_idle_returns_false_when_seat_exits_at_idle_boundary(self):
        out = os.path.join(self.tmp, "stdout")
        err = os.path.join(self.tmp, "stderr")
        open(out, "w").close()
        open(err, "w").close()

        class BoundaryProc:
            returncode = 0

            def __init__(self):
                self.waits = 0

            def wait(self, timeout=None):
                self.waits += 1
                time.sleep(0.03)
                raise subprocess.TimeoutExpired(["seat"], timeout)

            def poll(self):
                return 0

        w = self.make_worker(timeout=0.05)
        self.assertFalse(w.wait_until_idle(BoundaryProc(), [out, err]))

    def test_run_watched_reports_real_exit_code_when_seat_exits_at_idle_boundary(self):
        for exited_before_wait_returns in (True, False):
            with self.subTest(exited_before_wait_returns=exited_before_wait_returns):
                killed_groups = []

                class BoundaryPopen:
                    pid = 99999
                    returncode = 0

                    def __init__(self, argv, **kwargs):
                        self.polls = 0

                    def wait(self, timeout=None):
                        if timeout is not None:
                            time.sleep(0.03)
                            raise subprocess.TimeoutExpired(["seat"], timeout)
                        return 0

                    def poll(self):
                        self.polls += 1
                        if exited_before_wait_returns:
                            return 0
                        # Still None at wait_until_idle's check, exited right before kill().
                        return None if self.polls == 1 else 0

                w = self.make_worker(timeout=0.05)
                with mock.patch.object(worker.subprocess, "Popen", BoundaryPopen), \
                        mock.patch.object(worker, "signal_group", side_effect=lambda p, s: killed_groups.append(s)):
                    res = w.run_watched(["seat"], "", {}, self.tmp)
                self.assertEqual(res.returncode, 0)
                self.assertNotIn("THEBEES_SEAT_TIMEOUT", res.stderr)
                self.assertEqual(killed_groups, [])

    def test_run_watched_still_reports_124_when_seat_stays_hung(self):
        killed_groups = []

        class HungPopen:
            pid = 99998
            returncode = None

            def __init__(self, argv, **kwargs):
                pass

            def wait(self, timeout=None):
                if timeout is not None:
                    time.sleep(0.03)
                    raise subprocess.TimeoutExpired(["seat"], timeout)
                self.returncode = -signal.SIGKILL
                return self.returncode

            def poll(self):
                return self.returncode

        w = self.make_worker(timeout=0.05)
        with mock.patch.object(worker.subprocess, "Popen", HungPopen), \
                mock.patch.object(worker, "signal_group", side_effect=lambda p, s: killed_groups.append(s)):
            res = w.run_watched(["seat"], "", {}, self.tmp)
        self.assertEqual(res.returncode, 124)
        self.assertIn("THEBEES_SEAT_TIMEOUT", res.stderr)
        self.assertEqual(killed_groups, [signal.SIGKILL])


class RunSeatIdleKillRetryTest(unittest.TestCase):
    """Item 3: an idle-killed turn whose stderr says 'no session' must never be retried."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make_worker(self):
        w = worker.Worker.__new__(worker.Worker)
        w.state_dir = self.tmp
        w.agent = "w1"
        w.key = "claude"
        w.room = "test-room"
        w.seat = {"kind": "claude"}
        w.block_keys = ()
        w.seat_timeout = 5
        w.has_earlier_turns = lambda: True
        w.save_session("sess-1")
        return w

    def test_idle_killed_turn_with_resume_error_stderr_is_not_retried_and_keeps_session(self):
        for phrase in ("no session", "session not found", "could not resume", "no conversation found"):
            with self.subTest(phrase=phrase):
                w = self.make_worker()
                calls = []

                def fake_invoke(prompt, sid):
                    calls.append((prompt, sid))
                    return subprocess.CompletedProcess(
                        ["claude"], 124, "",
                        f"seat printed nothing for 5s (THEBEES_SEAT_TIMEOUT)\nwarning: {phrase}\n",
                    )

                w.invoke = fake_invoke
                result = w.run_seat("do work")
                self.assertEqual(result.returncode, 124)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][1], "sess-1")
                self.assertEqual(w.session(), "sess-1")

    def test_non_idle_resume_failure_still_drops_session_and_retries_once(self):
        w = self.make_worker()
        calls = []

        def fake_invoke(prompt, sid):
            calls.append((prompt, sid))
            if len(calls) == 1:
                return subprocess.CompletedProcess(["claude"], 1, "", "Error: no session found\n")
            return subprocess.CompletedProcess(["claude"], 0, "ok", "")

        w.invoke = fake_invoke
        result = w.run_seat("do work")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual([sid for _, sid in calls], ["sess-1", ""])
        self.assertEqual(w.session(), "")


class QuotaRefreshEligibilityTest(unittest.TestCase):
    """Item 1 unit checks for can_refresh_quota config gates."""

    def worker_for(self, *, seat, cfg):
        w = worker.Worker.__new__(worker.Worker)
        w.seat = seat
        w.cfg = cfg
        return w

    def test_can_refresh_quota_gates(self):
        cloud = {"kind": "cmd"}
        local_seat = {"kind": "cmd", "local": True}
        self.assertTrue(self.worker_for(seat=cloud, cfg={"headroom": {}, "picker": None}).can_refresh_quota())
        self.assertTrue(self.worker_for(seat=cloud, cfg={"headroom": {"refresh_minutes": 10.0}, "picker": None}).can_refresh_quota())
        self.assertFalse(self.worker_for(seat=cloud, cfg={"headroom": {"refresh_minutes": 0.0}, "picker": None}).can_refresh_quota())
        self.assertFalse(self.worker_for(seat=cloud, cfg={"headroom": None, "picker": None}).can_refresh_quota())
        self.assertFalse(self.worker_for(seat=cloud, cfg={"headroom": {}, "picker": ["/bin/true"]}).can_refresh_quota())
        self.assertFalse(self.worker_for(seat=local_seat, cfg={"headroom": {}, "picker": None}).can_refresh_quota())


LOOP_SEAT = textwrap.dedent("""\
    import json, os, subprocess, sys, time
    prompt = sys.stdin.read()
    log = os.environ["FAKE_LOG"]
    with open(log, "a") as f:
        f.write(json.dumps({"session": os.environ.get("THEBEES_SESSION", ""), "prompt": prompt, "pid": os.getpid()}) + "\\n")
    if "NO_SESSION_HANG" in prompt:
        sys.stderr.write("debug: no session cached yet\\n")
        sys.stderr.flush()
        time.sleep(30)
    if "SLEEP_SHORT" in prompt:
        time.sleep(float(os.environ.get("FAKE_SLEEP", "2.6")))
    elif "GATED_SLEEP" in prompt:
        gate = os.environ["FAKE_GATE"]
        deadline = time.monotonic() + 30
        while not os.path.exists(gate) and time.monotonic() < deadline:
            time.sleep(0.01)
    elif "SLEEP_LONG" in prompt:
        time.sleep(30)
    subprocess.run([sys.executable, "-m", "thebees", "--url", os.environ["THEBEES_REDIS_URL"],
                    "--room", os.environ["THEBEES_ROOM"], "send", "--from", os.environ["THEBEES_AGENT"],
                    "--to", "coord", "ack"], check=True, capture_output=True, timeout=10)
    print(json.dumps({"type": "result", "session_id": "sess-1",
                      "usage": {"input_tokens": 10, "output_tokens": 5}}))
""")


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class WorkerLoopE2E(unittest.TestCase):
    """Items 1 & 3 E2E with fully isolated scratch HOME/CODEX_HOME/CLAUDE_CONFIG_DIR/THEBEES_STATE_DIR."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.room = "swl-" + uuid.uuid4().hex[:8]
        self.prefix = isolate_redis_keys(self)
        self.r = redis.Redis.from_url(URL, decode_responses=True)
        self.home = os.path.join(self.tmp, "home")
        self.state = os.path.join(self.tmp, "state")
        self.codex = os.path.join(self.tmp, "codex")
        self.claude_dir = os.path.join(self.tmp, "claude-cfg")
        self.bindir = os.path.join(self.tmp, "bin")
        for folder in (self.home, self.state, self.codex, self.claude_dir, self.bindir):
            os.makedirs(folder, exist_ok=True)
        self.log = os.path.join(self.tmp, "seat.log")
        self.seat_path = os.path.join(self.tmp, "loop_seat.py")
        with open(self.seat_path, "w", encoding="utf-8") as f:
            f.write(LOOP_SEAT)
        pypath = os.pathsep.join(p for p in (SRC, os.environ.get("PYTHONPATH", "")) if p)
        self.cfg_path = os.path.join(self.tmp, "thebees.yaml")
        self.env = {
            "THEBEES_KEY_PREFIX": self.prefix,
            "HOME": self.home,
            "THEBEES_HOME": self.home,
            "THEBEES_STATE_DIR": self.state,
            "CODEX_HOME": self.codex,
            "CLAUDE_CONFIG_DIR": self.claude_dir,
            "THEBEES_CONFIG": self.cfg_path,
            "THEBEES_REDIS_URL": URL,
            "THEBEES_ROOM": self.room,
            "THEBEES_COORDINATOR": "coord",
            "THEBEES_WAIT_SECS": "0.1",
            "THEBEES_HEARTBEAT_SECS": "0.2",
            "THEBEES_COALESCE_SECS": "0",
            "THEBEES_SEAT_CMD": f"{sys.executable} {self.seat_path}",
            "FAKE_LOG": self.log,
            "PATH": f"{self.bindir}:/usr/bin:/bin",
            "PYTHONPATH": pypath,
        }
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            with unittest.mock.patch.dict(os.environ, {}):
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        prefix = store.key_prefix()
        for key in self.r.scan_iter(match=f"{prefix}:*:{self.room}*"):
            self.r.delete(key)
        self.r.delete(store.k_stream(self.room))
        shutil.rmtree(self.tmp, ignore_errors=True)

    def script(self, relpath, body, executable=True):
        path = os.path.join(self.tmp, relpath)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        if executable:
            os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def use_config(self, text):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write(text)

    def when(self, hours):
        at = datetime.datetime.now(ZONE) + datetime.timedelta(hours=hours)
        clock = at.strftime("%I:%M%p").lstrip("0").lower().replace(":00", "")
        return f"{at.strftime('%b')} {at.day} at {clock} (America/New_York)"

    def claude_report(self, session=25, week=35):
        return (
            "You are currently using your subscription\n\n"
            f"Current session: {session}% used · resets {self.when(2)}\n"
            f"Current week (all models): {week}% used · resets {self.when(72)}\n"
        )

    def fake_claude(self, name="claude-test", report=None, body=None):
        calls = os.path.join(self.tmp, f"{name}-calls")
        rep = self.script(f"{name}-report.txt", report if report is not None else self.claude_report(), executable=False)
        script_body = f'#!/bin/sh\necho "$*" >> "{calls}"\n' + (body if body is not None else f'cat "{rep}"\n')
        return self.script(f"bin/{name}", script_body), calls

    def fake_codex(self, name="codex-test", body=None):
        calls = os.path.join(self.tmp, f"{name}-calls")
        live = {
            "primary": {"usedPercent": 20, "windowDurationMins": 300, "resetsAt": int(time.time() + 3600)},
            "secondary": {"usedPercent": 35, "windowDurationMins": 10080, "resetsAt": int(time.time() + 3 * DAY)},
            "planType": "pro",
            "rateLimitReachedType": None,
        }
        reply = json.dumps({"id": 2, "result": {"rateLimits": live}})
        default_body = (
            'while IFS= read -r line; do\n'
            '  case "$line" in\n'
            '    *\'"id": 1\'*) echo \'{"id":1,"result":{}}\' ;;\n'
            f'    *rateLimits/read*) printf \'%s\\n\' \'{reply}\' ;;\n'
            '  esac\n'
            'done\n'
        )
        script_body = f'#!/bin/sh\necho "$*" >> "{calls}"\n' + (body if body is not None else default_body)
        return self.script(f"bin/{name}", script_body), calls

    def fake_agy(self, name="agy-test", body=None):
        calls = os.path.join(self.tmp, f"{name}-calls")
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        quota = self.script(f"{name}-quota.tsv", f"Gemini Models\tWeekly Limit Remaining\t70%\t{week}\n", executable=False)
        script_body = f'#!/bin/sh\necho "$*" >> "{calls}"\n' + (body if body is not None else f'cat "{quota}"\n')
        return self.script(f"bin/{name}", script_body), calls

    def calls(self, path):
        return read_text(path).splitlines() if os.path.exists(path) else []

    def thebees(self, *args, timeout=20):
        try:
            from tests.inproc_cli import run_cli_inproc
        except ModuleNotFoundError:
            from inproc_cli import run_cli_inproc
        return run_cli_inproc(
            ("--url", URL, "--room", self.room, *args),
            env=self.env,
            timeout=timeout,
        )

    def start_worker(self, agent="w1", harness="cmd", **extra_env):
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("join", "--as", agent, "--replay", "--role", "worker", "--harness", harness)
        p = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "worker", agent, harness],
            env=dict(self.env, **extra_env),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.procs.append(p)
        return p

    def wait_for(self, predicate, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.1)
        self.fail("timed out waiting")

    def member(self, agent="w1"):
        return self.r.hgetall(store.k_member(self.room, agent))

    def posts(self):
        return [f for _, f in self.r.xrange(store.k_stream(self.room))]

    def seat_calls(self):
        return read_complete_jsonl(self.log)

    # ---- Item 3 E2E ----

    def test_idle_killed_seat_with_no_session_stderr_is_not_retried_e2e(self):
        self.use_config("coalesce_seconds: 0\nseats:\n  cmd: {kind: cmd}\n")
        room_dir = os.path.join(self.state, self.room)
        os.makedirs(room_dir, exist_ok=True)
        with open(os.path.join(room_dir, "w1.cmd.session"), "w", encoding="utf-8") as f:
            f.write("sess-1")
        self.start_worker(THEBEES_SEAT_TIMEOUT="1")
        t0 = time.monotonic()
        self.thebees("send", "--from", "coord", "--to", "w1", "NO_SESSION_HANG")
        post = self.wait_for(lambda: next((p for p in self.posts() if p.get("kind") == "system"), None), timeout=10)
        elapsed = time.monotonic() - t0
        self.assertIn("exited 124", post["body"])
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertLess(elapsed, 6)
        self.assertEqual(read_text(os.path.join(room_dir, "w1.cmd.session")).strip(), "sess-1")

    # ---- Item 1 E2E ----

    def test_working_worker_refreshes_quota_on_cadence_and_stops_when_idle(self):
        _, c_calls = self.fake_claude("claude-test")
        _, x_calls = self.fake_codex("codex-test")
        self.use_config(
            "headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 0.008}\n"
            "seats:\n"
            "  c: {kind: claude, launcher: [claude-test]}\n"
            "  x: {kind: codex, launcher: [codex-test]}\n"
            "  cmd: {kind: cmd}\n"
        )
        gate = os.path.join(self.tmp, "release-quota")
        self.start_worker(FAKE_GATE=gate)
        self.thebees("send", "--from", "coord", "--to", "w1", "GATED_SLEEP")
        self.wait_for(lambda: len(self.calls(c_calls)) >= 2 and len(self.calls(x_calls)) >= 2, timeout=15)
        open(gate, "w").close()
        self.wait_for(lambda: self.member().get("turns") == "1", timeout=15)
        self.wait_for(lambda: self.member().get("state") == "waiting", timeout=10)
        claude_live = os.path.join(self.state, ".headroom", "claude", "claude-test.live.json")
        self.assertTrue(os.path.exists(claude_live))
        self.assertEqual(stat.S_IMODE(os.stat(claude_live).st_mode), 0o600)
        c_after = len(self.calls(c_calls))
        x_after = len(self.calls(x_calls))
        self.assertGreaterEqual(c_after, 2, f"expected >=2 claude refreshes during active turn, got {c_after}")
        self.assertGreaterEqual(x_after, 2, f"expected >=2 codex refreshes during active turn, got {x_after}")
        # While idle in waiting state, no further refreshes should run. One may still be finishing, so wait
        # for the count to settle, then require a full idle cadence without another call.
        deadline = time.monotonic() + 5
        settled = time.monotonic()
        quiet = False
        while time.monotonic() < deadline:
            counts = (len(self.calls(c_calls)), len(self.calls(x_calls)))
            if counts != (c_after, x_after):
                c_after, x_after = counts
                settled = time.monotonic()
            elif time.monotonic() - settled >= 0.7:
                quiet = True
                break
            time.sleep(0.05)
        self.assertTrue(quiet, f"quota refreshes kept running while idle: claude={c_after} codex={x_after}")

    def test_quota_refresh_never_delays_or_breaks_a_turn(self):
        _, c_calls = self.fake_claude("claude-slow", body="sleep 4\nexit 1\n")
        self.use_config(
            "coalesce_seconds: 0\n"
            "headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 0.05}\n"
            "seats:\n"
            "  c: {kind: claude, launcher: [claude-slow]}\n"
            "  cmd: {kind: cmd}\n"
        )
        self.start_worker()
        self.wait_for(lambda: self.member().get("state") == "waiting", timeout=10)
        t0 = time.monotonic()
        self.thebees("send", "--from", "coord", "--to", "w1", "fast turn")
        self.wait_for(lambda: self.member().get("turns") == "1" and self.member().get("state") == "waiting", timeout=10)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.5, f"slow refresh delayed turn: {elapsed:.2f}s")
        self.assertEqual([p for p in self.posts() if p.get("kind") == "system"], [])
        self.wait_for(lambda: len(self.calls(c_calls)) >= 1, timeout=5)

    def test_quota_refresh_stops_with_worker_leaving_no_orphan(self):
        pid_file = os.path.join(self.tmp, "meter.pid")
        child_file = os.path.join(self.tmp, "meter-child.pid")
        body = (
            f'echo $$ > "{pid_file}"\n'
            f'sleep 30 &\n'
            f'echo $! > "{child_file}"\n'
            'wait\n'
        )
        self.fake_claude("claude-hang", body=body)
        self.use_config(
            "headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 0.05}\n"
            "seats:\n"
            "  c: {kind: claude, launcher: [claude-hang]}\n"
            "  cmd: {kind: cmd}\n"
        )
        p = self.start_worker(THEBEES_SEAT_TIMEOUT="0")
        self.thebees("send", "--from", "coord", "--to", "w1", "SLEEP_LONG")
        self.wait_for(lambda: os.path.exists(child_file) and os.path.getsize(child_file) > 0, timeout=10)
        meter_pid = int(read_text(pid_file).strip())
        child_pid = int(read_text(child_file).strip())
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=15), 128 + signal.SIGTERM)
        self.wait_for(lambda: not pid_alive(meter_pid), timeout=5)
        self.wait_for(lambda: not pid_alive(child_pid), timeout=5)
        # Aborting on worker exit must not poison the shared failure cooldown for other workers.
        failed_marker = os.path.join(self.state, ".headroom", "claude", "claude-hang.live.failed")
        self.assertFalse(os.path.exists(failed_marker))

    def test_quota_refresh_does_not_run_for_local_seat(self):
        _, c_calls = self.fake_claude("claude-test")
        self.use_config(
            "headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 0.01}\n"
            "seats:\n"
            "  c: {kind: claude, launcher: [claude-test]}\n"
            "  gpu: {kind: cmd, local: true}\n"
        )
        self.start_worker(harness="gpu", FAKE_SLEEP="1.5")
        self.thebees("send", "--from", "coord", "--to", "w1", "SLEEP_SHORT")
        self.wait_for(lambda: self.member().get("turns") == "1", timeout=15)
        self.assertEqual(self.calls(c_calls), [])

    def test_quota_refresh_does_not_run_in_local_only_mode(self):
        _, c_calls = self.fake_claude("claude-test")
        self.use_config(
            "headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 0.01}\n"
            "seats:\n"
            "  c: {kind: claude, launcher: [claude-test]}\n"
            "  cmd: {kind: cmd}\n"
        )
        self.start_worker(harness="cmd", FAKE_SLEEP="1.5")
        self.wait_for(lambda: self.member().get("state") == "waiting", timeout=10)
        res = self.thebees("local", "only")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.thebees("send", "--from", "coord", "--to", "w1", "SLEEP_SHORT")
        self.wait_for(lambda: self.member().get("turns") == "1", timeout=15)
        self.assertEqual(self.calls(c_calls), [])

    def test_quota_refresh_does_not_run_with_refresh_minutes_zero(self):
        _, c_calls = self.fake_claude("claude-test")
        self.use_config(
            "headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 0}\n"
            "seats:\n"
            "  c: {kind: claude, launcher: [claude-test]}\n"
            "  cmd: {kind: cmd}\n"
        )
        self.start_worker(FAKE_SLEEP="1.2")
        self.thebees("send", "--from", "coord", "--to", "w1", "SLEEP_SHORT")
        self.wait_for(lambda: self.member().get("turns") == "1", timeout=15)
        self.assertEqual(self.calls(c_calls), [])

    def test_quota_refresh_does_not_run_when_external_picker_configured(self):
        _, c_calls = self.fake_claude("claude-test")
        self.use_config(
            "picker: ['/bin/true']\n"
            "headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 0.01}\n"
            "seats:\n"
            "  c: {kind: claude, launcher: [claude-test]}\n"
            "  cmd: {kind: cmd}\n"
        )
        self.start_worker(FAKE_SLEEP="1.2")
        self.thebees("send", "--from", "coord", "--to", "w1", "SLEEP_SHORT")
        self.wait_for(lambda: self.member().get("turns") == "1", timeout=15)
        self.assertEqual(self.calls(c_calls), [])

    def test_many_workers_make_one_read_per_account_per_cadence(self):
        rep = self.script("c-rep.txt", self.claude_report(), executable=False)
        _, c_calls = self.fake_claude("claude-shared", body=f'sleep 0.15\ncat "{rep}"\n')
        live = {
            "primary": {"usedPercent": 20, "windowDurationMins": 300, "resetsAt": int(time.time() + 3600)},
            "secondary": {"usedPercent": 35, "windowDurationMins": 10080, "resetsAt": int(time.time() + 3 * DAY)},
            "planType": "pro",
            "rateLimitReachedType": None,
        }
        reply = json.dumps({"id": 2, "result": {"rateLimits": live}})
        codex_body = (
            'sleep 0.15\n'
            'while IFS= read -r line; do\n'
            '  case "$line" in\n'
            '    *\'"id": 1\'*) echo \'{"id":1,"result":{}}\' ;;\n'
            f'    *rateLimits/read*) printf \'%s\\n\' \'{reply}\' ;;\n'
            '  esac\n'
            'done\n'
        )
        _, x_calls = self.fake_codex("codex-shared", body=codex_body)
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        quota = self.script("a-quota.tsv", f"Gemini Models\tWeekly Limit Remaining\t70%\t{week}\n", executable=False)
        agy_path, a_calls = self.fake_agy("agy-shared", body=f'sleep 0.15\ncat "{quota}"\n')
        self.use_config(
            "headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 1}\n"
            "seats:\n"
            "  c: {kind: claude, launcher: [claude-shared]}\n"
            "  x: {kind: codex, launcher: [codex-shared]}\n"
            f"  a: {{kind: agy, command: ['{agy_path}']}}\n"
            "  cmd: {kind: cmd}\n"
        )
        agents = ("w1", "w2", "w3", "w4")
        gate = os.path.join(self.tmp, "release-many")
        for agent in agents:
            self.start_worker(agent=agent, FAKE_GATE=gate)
        for agent in agents:
            self.wait_for(lambda a=agent: self.member(a).get("state") == "waiting", timeout=10)
        self.thebees("send", "--from", "coord", "--to", "all", "GATED_SLEEP")
        for calls in (c_calls, x_calls, a_calls):
            self.wait_for(lambda calls=calls: len(self.calls(calls)) >= 1, timeout=10)
        open(gate, "w").close()
        for agent in agents:
            self.wait_for(lambda a=agent: self.member(a).get("turns") == "1", timeout=15)
        self.assertEqual(len(self.calls(c_calls)), 1, f"claude calls: {self.calls(c_calls)}")
        self.assertEqual(len(self.calls(x_calls)), 1, f"codex calls: {self.calls(x_calls)}")
        self.assertEqual(len(self.calls(a_calls)), 1, f"agy calls: {self.calls(a_calls)}")


class WorkerIdleExpiryUnitTest(unittest.TestCase):
    """Unit tests for worker inactivity tracking, formatting, and reload timestamp handoff."""

    def test_format_duration(self):
        self.assertEqual(worker._format_duration(28800), "8h")
        self.assertEqual(worker._format_duration(5400), "1.5h")
        self.assertEqual(worker._format_duration(300), "5m")
        self.assertEqual(worker._format_duration(0.5), "0.5s")

    def test_initial_activity_at_restores_valid_and_pops_env(self):
        with mock.patch.dict(os.environ, {"THEBEES_IDLE_SINCE": "1000.5"}):
            self.assertEqual(worker._initial_activity_at(now=2000.0), 1000.5)
            self.assertNotIn("THEBEES_IDLE_SINCE", os.environ)
        for bad in ("", "not-a-float", "-5", "0", "nan", "inf", "3000.0"):
            with self.subTest(bad=bad), mock.patch.dict(os.environ, {"THEBEES_IDLE_SINCE": bad}):
                self.assertEqual(worker._initial_activity_at(now=2000.0), 2000.0)
                self.assertNotIn("THEBEES_IDLE_SINCE", os.environ)

    def test_idle_remaining_and_expired(self):
        w = worker.Worker.__new__(worker.Worker)
        w.idle_expire_secs = 28800.0
        w.last_activity_at = 1000.0
        self.assertAlmostEqual(w.idle_remaining(now=1000.0), 28800.0)
        self.assertFalse(w.idle_expired(now=29799.0))
        self.assertTrue(w.idle_expired(now=29800.0))
        w.touch_activity(now=29800.0)
        self.assertFalse(w.idle_expired(now=29800.0))
        self.assertAlmostEqual(w.idle_remaining(now=29800.0), 28800.0)

        w.idle_expire_secs = 0.0
        self.assertIsNone(w.idle_remaining(now=999999.0))
        self.assertFalse(w.idle_expired(now=999999.0))

    def test_wake_safely_resets_activity_only_on_non_blocked_turns(self):
        w = worker.Worker.__new__(worker.Worker)
        w.last_activity_at = 100.0
        w.turn_started_at = None
        w.drop_stale_reviews = lambda msgs: msgs

        # Blocked turn (wake returns False): clock must NOT reset.
        w.wake = lambda msgs, retry, blocked_reason: False
        self.assertFalse(w.wake_safely([{"id": "1-0", "from": "coord", "to": "w1", "body": "hi"}]))
        self.assertEqual(w.last_activity_at, 100.0)

        # Handled turn (wake returns True): clock resets.
        w.wake = lambda msgs, retry, blocked_reason: True
        self.assertTrue(w.wake_safely([{"id": "2-0", "from": "coord", "to": "w1", "body": "hi"}]))
        self.assertGreater(w.last_activity_at, 100.0)

        # Stale review dropped with no remaining wakes: clock must NOT reset.
        w.last_activity_at = 200.0
        w.drop_stale_reviews = lambda msgs: []
        w.any_wakes = lambda msgs: False
        self.assertTrue(w.wake_safely([{"id": "3-0", "from": "coord", "to": "w1", "body": "old"}]))
        self.assertEqual(w.last_activity_at, 200.0)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class WorkerIdleExpiryE2E(unittest.TestCase):
    """End-to-end tests against Redis for automatic worker retirement after inactivity."""

    def setUp(self):
        try:
            from tests.test_worker_e2e import ThebeesE2E
        except ModuleNotFoundError:
            from test_worker_e2e import ThebeesE2E
        self._e2e = ThebeesE2E()
        self._e2e.setUp()
        self.addCleanup(self._e2e.tearDown)

    def start_worker_with_env(self, agent="w1", harness="cmd", **extra_env):
        e = self._e2e
        e.join_coordinator()
        e.thebees("join", "--as", agent, "--replay", "--role", "worker", "--harness", harness)
        log_path = os.path.join(e.tmp, f"{agent}.out")
        out = open(log_path, "w")
        self.addCleanup(out.close)
        env = dict(e.env)
        env.pop("THEBEES_WAIT_SECS", None)
        env.update(extra_env)
        p = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", e.env["THEBEES_REDIS_URL"], "--room", e.room, "worker", agent, harness],
            env=env, stdout=out, stderr=subprocess.STDOUT,
        )
        e.procs.append(p)
        return p, log_path

    def test_idle_worker_auto_retires_unlinks_pid_clears_presence_and_does_not_post(self):
        e = self._e2e
        # Deliberately keep default 60s THEBEES_WAIT_SECS to prove wait() bounds its block to idle_expire_secs.
        p, log_path = self.start_worker_with_env(THEBEES_WORKER_IDLE_SECS="0.5")
        e.wait_for(lambda: e.member().get("state") == "waiting", timeout=10)
        before_posts = len(e.posts())
        e.wait_for(lambda: p.poll() is not None, timeout=10)
        self.assertEqual(p.returncode, 0, read_text(log_path))
        self.assertEqual(e.member().get("state"), "retired")
        self.assertIn("idle timeout", e.member().get("doing", ""))
        self.assertFalse(e.r.exists(store.k_presence(e.room, "w1")))
        pid_file = os.path.join(e.env["THEBEES_STATE_DIR"], e.room, "w1.pid")
        self.assertFalse(os.path.exists(pid_file))
        self.assertEqual(len(e.posts()), before_posts)

    def test_active_wake_resets_idle_expiry_clock(self):
        e = self._e2e
        p, log_path = self.start_worker_with_env(THEBEES_WORKER_IDLE_SECS="1.2", THEBEES_COALESCE_SECS="0")
        e.wait_for(lambda: e.member().get("state") == "waiting", timeout=10)
        started = time.monotonic()
        time.sleep(0.6)
        self.assertIsNone(p.poll(), read_text(log_path))
        e.thebees("send", "--from", "coordinator", "--to", "w1", "stay alive")
        e.wait_for(lambda: e.member().get("turns") == "1", timeout=10)
        turn_done = time.monotonic()
        # Still alive past the initial 1.2s from start because the wake reset the clock.
        time.sleep(0.4)
        self.assertIsNone(p.poll(), read_text(log_path))
        # Retires ~1.2s after the turn completed.
        e.wait_for(lambda: p.poll() is not None, timeout=10)
        self.assertEqual(p.returncode, 0, read_text(log_path))
        self.assertGreaterEqual(time.monotonic() - started, 1.5)
        self.assertGreaterEqual(time.monotonic() - turn_done, 0.9)
        self.assertEqual(e.member().get("state"), "retired")

    def test_zero_disables_worker_idle_expiry(self):
        e = self._e2e
        with open(e.env["THEBEES_CONFIG"], "w", encoding="utf-8") as f:
            f.write("worker_idle_hours: 0\n")
        p, log_path = self.start_worker_with_env(THEBEES_WAIT_SECS="0.2")
        e.wait_for(lambda: e.member().get("state") == "waiting", timeout=10)
        time.sleep(0.6)
        self.assertIsNone(p.poll(), read_text(log_path))

    def test_reload_preserves_idle_expiry_clock(self):
        e = self._e2e
        p, log_path = self.start_worker_with_env(
            THEBEES_WAIT_SECS="0.2",
            THEBEES_WORKER_IDLE_SECS="3.0",
            THEBEES_RELOAD_CHECK_SECS="0.15",
        )
        e.wait_for(lambda: e.member().get("state") == "waiting", timeout=10)
        started = time.monotonic()
        time.sleep(0.8)
        with open(e.env["THEBEES_CONFIG"], "w", encoding="utf-8") as f:
            f.write("coalesce_seconds: 0\n")
        e.wait_for(lambda: "reloading" in read_text(log_path), timeout=10)
        reloaded_at = time.monotonic()
        e.wait_for(lambda: p.poll() is not None, timeout=10)
        elapsed_after_reload = time.monotonic() - reloaded_at
        self.assertEqual(p.returncode, 0, read_text(log_path))
        self.assertEqual(e.member().get("state"), "retired")
        # If reload had reset the 3.0s clock, elapsed_after_reload would be >= 3.0s.
        self.assertLess(elapsed_after_reload, 2.5, f"started+{time.monotonic() - started:.2f}s, log={read_text(log_path)}")

    def test_blocked_worker_expires_after_inactivity(self):
        from thebees import blocks
        e = self._e2e
        with open(e.env["THEBEES_CONFIG"], "w", encoding="utf-8") as f:
            f.write("seats:\n  c: {kind: claude, launcher: ['/bin/false']}\n")
        cfg = thebees_config.load(e.env["THEBEES_CONFIG"])
        bkeys = thebees_config.block_keys(cfg, "c", "")
        with mock.patch.dict(os.environ, {"THEBEES_STATE_DIR": e.env["THEBEES_STATE_DIR"]}):
            blocks.record(bkeys[0], blocks.Mark.new(blocks.Fatal("auth", "bad token"), default=3600, cap=3600))
        p, log_path = self.start_worker_with_env(harness="c", THEBEES_WORKER_IDLE_SECS="0.6")
        e.wait_for(lambda: e.member().get("state") == "blocked", timeout=10)
        e.wait_for(lambda: p.poll() is not None, timeout=10)
        self.assertEqual(p.returncode, 0, read_text(log_path))
        self.assertEqual(e.member().get("state"), "retired")
        self.assertIn("idle timeout", e.member().get("doing", ""))
        self.assertFalse(e.r.exists(store.k_presence(e.room, "w1")))


if __name__ == "__main__":
    unittest.main()
