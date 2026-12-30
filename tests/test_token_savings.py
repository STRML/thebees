"""Tests for token savings: cold resumes, wake-1 brief delivery, send --doing, and wake coalescing."""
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
from unittest import mock

try:
    import redis
except ImportError:  # pragma: no cover
    redis = None

from thebees import codex_rule, store, worker
from thebees import config as thebees_config

try:
    from tests.e2e_isolation import isolate_redis_keys, read_complete_jsonl
except ModuleNotFoundError:
    from e2e_isolation import isolate_redis_keys, read_complete_jsonl

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
SRC = os.path.join(ROOT, "src")
URL = os.environ.get("THEBEES_TEST_URL", "redis://127.0.0.1:6379/15")


def redis_up():
    try:
        up = redis is not None and redis.Redis.from_url(URL).ping()
    except redis.RedisError:
        up = False
    if not up and os.environ.get("THEBEES_TEST_REQUIRE_REDIS"):
        raise RuntimeError(f"THEBEES_TEST_REQUIRE_REDIS is set but Redis is not reachable at {URL}")
    return up


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class PeakContextAndConfigTest(unittest.TestCase):
    """Item 1 & Item 4 unit tests: per-call peak context parsing and config settings."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_parse_output_peak_context_is_largest_single_call_not_sum(self):
        # Claude: 3 main assistant calls (60k, 180k, 120k), 1 subagent call (900k, ignored), and result sum (500k).
        claude_lines = [
            {"type": "assistant", "parent_tool_use_id": None, "message": {
                "role": "assistant",
                "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 9000, "cache_read_input_tokens": 50000, "output_tokens": 50},
            }},
            {"type": "assistant", "parent_tool_use_id": None, "message": {
                "role": "assistant",
                "usage": {"input_tokens": 2000, "cache_creation_input_tokens": 8000, "cache_read_input_tokens": 170000, "output_tokens": 80},
            }},
            {"type": "assistant", "parent_tool_use_id": "toolu_sub1", "message": {
                "role": "assistant",
                "usage": {"input_tokens": 900000, "output_tokens": 10},
            }},
            {"type": "assistant", "message": {
                "role": "assistant",
                "usage": {"input_tokens": 1000, "cache_read_input_tokens": 119000, "output_tokens": 40},
            }},
            {"type": "result", "result": "done", "session_id": "s1", "total_cost_usd": 1.0,
             "usage": {"input_tokens": 4000, "cache_creation_input_tokens": 17000, "cache_read_input_tokens": 479000, "output_tokens": 170}},
        ]
        out = worker.parse_output("\n".join(json.dumps(x) for x in claude_lines))
        self.assertEqual(out.get("peak_context"), 180000)
        # Usage totals come from result only (assistant events are not double-counted).
        self.assertEqual((out["in"], out["cached"], out["out"]), (21000, 479000, 170))

        # Result-only Claude output has no per-call figure.
        result_only = worker.parse_output(json.dumps(claude_lines[-1]))
        self.assertIsNone(result_only.get("peak_context"))

        # omp: each turn_end is one model call; peak is max, not sum.
        omp_lines = [
            {"type": "turn_end", "message": {"role": "assistant", "content": [], "usage": {
                "input": 1000, "cacheWrite": 4000, "cacheRead": 45000, "output": 10, "cost": {"total": 0.05},
            }}},
            {"type": "turn_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}], "usage": {
                "input": 500, "cacheWrite": 4500, "cacheRead": 170000, "output": 20, "cost": {"total": 0.10},
            }}},
        ]
        omp_out = worker.parse_output("\n".join(json.dumps(x) for x in omp_lines))
        self.assertEqual(omp_out.get("peak_context"), 175000)

        # codex and agy report cumulative totals, not per-call context.
        codex_out = worker.parse_output(json.dumps({
            "type": "turn.completed",
            "usage": {"input_tokens": 400000, "cached_input_tokens": 350000, "output_tokens": 500},
        }))
        self.assertIsNone(codex_out.get("peak_context"))

        agy_out = worker.parse_output(json.dumps({
            "conversation_id": "conv-1", "status": "SUCCESS", "response": "ok", "num_turns": 3,
            "usage": {"input_tokens": 200000, "cache_read_tokens": 200000, "output_tokens": 50},
        }))
        self.assertIsNone(agy_out.get("peak_context"))

    def test_config_validates_cold_and_coalesce_settings(self):
        cfg_path = os.path.join(self.tmp, "thebees.yaml")
        cfg = thebees_config.load(cfg_path)
        self.assertEqual(cfg["cold_minutes"], 60.0)
        self.assertEqual(cfg["cold_context_tokens"], 150000.0)
        self.assertEqual(cfg["coalesce_seconds"], 3.0)
        self.assertEqual(cfg["worker_idle_hours"], 8.0)

        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write("cold_minutes: 0\ncold_context_tokens: 0\ncoalesce_seconds: 0\nworker_idle_hours: 0\n")
        zero = thebees_config.load(cfg_path)
        self.assertEqual(
            (zero["cold_minutes"], zero["cold_context_tokens"], zero["coalesce_seconds"], zero["worker_idle_hours"]),
            (0.0, 0.0, 0.0, 0.0),
        )

        for key in ("cold_minutes", "cold_context_tokens", "coalesce_seconds", "worker_idle_hours"):
            for bad in ("-1", "fast", "true", ".nan", ".inf"):
                with self.subTest(key=key, bad=bad):
                    with open(cfg_path, "w", encoding="utf-8") as f:
                        f.write(f"{key}: {bad}\n")
                    with self.assertRaises(SystemExit) as caught:
                        thebees_config.load(cfg_path)
                    self.assertIn(key, str(caught.exception))


class SendDoingPromptAndRuleTest(unittest.TestCase):
    """Item 3 unit checks: worker.md guidance and unchanged Codex rule verbs."""

    def test_worker_prompt_recommends_send_doing_and_codex_rule_verbs_unchanged(self):
        prompt = worker.default_worker_prompt()
        self.assertIn("--doing", prompt)
        self.assertIn("nothing to post", prompt.lower())
        self.assertTrue(
            any("--doing" in line and "thebees send" in line for line in prompt.splitlines()),
            prompt,
        )
        self.assertEqual(codex_rule.VERBS, ("send", "poll", "state", "tail", "roster", "wait", "search", "notes"))


CLAUDE_COLD_SEAT = textwrap.dedent("""\
    import json, os, subprocess, sys
    prompt = sys.stdin.read()
    argv = sys.argv[1:]
    resumed = argv[argv.index("--resume") + 1] if "--resume" in argv else ""
    sid = resumed or (argv[argv.index("--session-id") + 1] if "--session-id" in argv else "sess-fresh")
    log = os.environ["FAKE_LOG"]
    count_path = log + ".count"
    turn = int(open(count_path).read()) + 1 if os.path.exists(count_path) else 1
    with open(count_path, "w") as f:
        f.write(str(turn))
    with open(log, "a") as f:
        f.write(json.dumps({"turn": turn, "resumed": resumed, "sid": sid, "argv": argv, "prompt": prompt}) + "\\n")
    marker = os.environ.get("FAKE_WORK_FILE")
    if marker and turn == 1:
        with open(marker, "w") as f:
            f.write("work-on-disk")
    subprocess.run([
        sys.executable, "-m", "thebees", "--url", os.environ["THEBEES_REDIS_URL"],
        "--room", os.environ["THEBEES_ROOM"], "send", "--from", os.environ["THEBEES_AGENT"],
        "--to", "coord", f"progress turn {turn}",
    ], check=True, capture_output=True, timeout=10)
    peak = int(os.environ.get("FAKE_PEAK_CONTEXT", "200000"))
    cost_file = log + f".cost.{sid}"
    prev_cost = float(open(cost_file).read()) if os.path.exists(cost_file) else 0.0
    step_cost = 1.0 if turn == 1 else (0.4 if turn == 2 else 0.5)
    total_cost = round(prev_cost + step_cost, 4)
    with open(cost_file, "w") as f:
        f.write(str(total_cost))
    print(json.dumps({"type": "assistant", "parent_tool_use_id": None, "message": {
        "role": "assistant",
        "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 9000, "cache_read_input_tokens": peak - 10000, "output_tokens": 50},
    }}))
    print(json.dumps({
        "type": "result", "result": f"done {turn}", "session_id": sid, "total_cost_usd": total_cost,
        "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 9000, "cache_read_input_tokens": peak - 10000, "output_tokens": 50},
    }))
""")

OMP_COLD_SEAT = textwrap.dedent("""\
    import json, os, sys
    argv = sys.argv[1:]
    resumed = "-c" in argv
    session_dir = argv[argv.index("--session-dir") + 1]
    os.makedirs(session_dir, exist_ok=True)
    with open(os.path.join(session_dir, "s.jsonl"), "a") as f:
        f.write("{}\\n")
    prompt = argv[-1]
    log = os.environ["FAKE_LOG"]
    with open(log, "a") as f:
        f.write(json.dumps({"resumed": resumed, "argv": argv, "prompt": prompt}) + "\\n")
    import contextlib, io
    from thebees import cli as _thebees_cli
    with contextlib.redirect_stdout(io.StringIO()):
        _rc = _thebees_cli.main([
            "--url", os.environ["THEBEES_REDIS_URL"],
            "--room", os.environ["THEBEES_ROOM"], "send", "--from", os.environ["THEBEES_AGENT"],
            "--to", "coord", "omp progress",
        ])
    if _rc:
        sys.exit(_rc)
    peak = int(os.environ.get("FAKE_PEAK_CONTEXT", "200000"))
    print(json.dumps({"type": "turn_end", "message": {
        "role": "assistant", "content": [{"type": "text", "text": "ok"}],
        "usage": {"input": 1000, "cacheWrite": 9000, "cacheRead": peak - 10000, "output": 20, "cost": {"total": 0.2}},
    }}))
""")

SIMPLE_CMD_SEAT = textwrap.dedent("""\
    import json, os, sys
    prompt = sys.stdin.read()
    log = os.environ["FAKE_LOG"]
    with open(log, "a") as f:
        f.write(json.dumps({"session": os.environ.get("THEBEES_SESSION", ""), "prompt": prompt, "pid": os.getpid()}) + "\\n")
    import contextlib, io
    from thebees import cli as _thebees_cli
    with contextlib.redirect_stdout(io.StringIO()):
        _rc = _thebees_cli.main([
            "--url", os.environ["THEBEES_REDIS_URL"],
            "--room", os.environ["THEBEES_ROOM"], "send", "--from", os.environ["THEBEES_AGENT"],
            "--to", "coord", "ack",
        ])
    if _rc:
        sys.exit(_rc)
    print(json.dumps({"type": "result", "session_id": "sess-1", "usage": {"input_tokens": 10, "output_tokens": 5}}))
""")


class TokenSavingsE2EBase:
    """Shared Redis E2E fixture for worker lifecycle tests (mixin: no test_* methods)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.room = "swts-" + uuid.uuid4().hex[:8]
        self.prefix = isolate_redis_keys(self)
        self.r = redis.Redis.from_url(URL, decode_responses=True)
        self.home = os.path.join(self.tmp, "home")
        self.state = os.path.join(self.tmp, "state")
        self.codex = os.path.join(self.tmp, "codex")
        self.claude_dir = os.path.join(self.tmp, "claude-cfg")
        self.bindir = os.path.join(self.tmp, "bin")
        self.work = os.path.join(self.tmp, "work")
        for folder in (self.home, self.state, self.codex, self.claude_dir, self.bindir, self.work):
            os.makedirs(folder, exist_ok=True)
        self.log = os.path.join(self.tmp, "seat.log")
        self.cfg_path = os.path.join(self.tmp, "thebees.yaml")
        self.cmd_seat = os.path.join(self.tmp, "cmd_seat.py")
        with open(self.cmd_seat, "w", encoding="utf-8") as f:
            f.write(SIMPLE_CMD_SEAT)
        pypath = os.pathsep.join(p for p in (SRC, os.environ.get("PYTHONPATH", "")) if p)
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
            "THEBEES_WAIT_SECS": "0.05",
            "THEBEES_HEARTBEAT_SECS": "0.05",
            # Fast wakes by default; the four coalescing tests below opt back into their configured window.
            "THEBEES_COALESCE_SECS": "0",
            "THEBEES_SEAT_CMD": f"{sys.executable} {self.cmd_seat}",
            "FAKE_LOG": self.log,
            "PATH": f"{self.bindir}:/usr/bin:/bin",
            "PYTHONPATH": pypath,
        }
        self.procs = []
        self.pids = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for pid in self.pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for pid in self.pids:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.01)
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        prefix = store.key_prefix()
        for key in self.r.scan_iter(match=f"{prefix}:*:{self.room}*"):
            self.r.delete(key)
        self.r.delete(store.k_stream(self.room))
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_executable(self, name, body):
        path = os.path.join(self.bindir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"#!{sys.executable}\n" + body)
        os.chmod(path, 0o755)
        return path

    def use_config(self, text):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write(text)

    def thebees(self, *args, env=None, timeout=20):
        try:
            from tests.inproc_cli import run_cli_inproc
        except ModuleNotFoundError:
            from inproc_cli import run_cli_inproc
        return run_cli_inproc(
            ("--url", URL, "--room", self.room, *args),
            env={**self.env, **(env or {})},
            timeout=timeout,
        )

    def start_worker(self, agent="w1", harness="cmd", **extra_env):
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("join", "--as", agent, "--replay", "--role", "worker", "--harness", harness)
        p = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "worker", agent, harness, "--workspace", self.work],
            env={**self.env, **extra_env},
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
            time.sleep(0.01)
        self.fail("timed out waiting")

    def member(self, agent="w1"):
        return self.r.hgetall(store.k_member(self.room, agent))

    def seat_calls(self):
        return read_complete_jsonl(self.log)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class TokenSavingsE2E(TokenSavingsE2EBase, unittest.TestCase):
    """Items 1, 2, 3, 4 E2E on Redis db 15 with isolated scratch dirs; cleans up only its own keys."""

    # ---- Item 1: Cold resumes ----

    def test_cold_resume_rotates_claude_session_with_brief_posts_and_accurate_usage(self):
        seat = self.make_executable("fake-claude", CLAUDE_COLD_SEAT)
        self.use_config(
            "coalesce_seconds: 0\n"
            "cold_minutes: 60\n"
            "cold_context_tokens: 150000\n"
            f"seats:\n  c: {{kind: claude, launcher: ['{seat}']}}\n"
        )
        work_file = os.path.join(self.work, "artifact.txt")
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        brief_text = "FULL BRIEF BODY: own src/foo.py and never break bar."
        self.thebees("send", "--from", "coord", "--to", "@w1", "--topic", "brief", brief_text)
        self.start_worker(harness="c", FAKE_WORK_FILE=work_file, FAKE_PEAK_CONTEXT="200000")
        self.wait_for(lambda: self.member().get("turns") == "1" and self.member().get("state") == "waiting")
        first_sid = self.seat_calls()[0]["sid"]
        self.assertTrue(os.path.exists(work_file))
        self.assertAlmostEqual(float(self.member()["cost_usd"]), 1.0)

        self.assertEqual(self.thebees("notes", "--as", "w1", "REMEMBER: chose plan B").returncode, 0)

        # Age the saved context file by 65 minutes so next wake is a cold resume.
        ctx_path = os.path.join(self.state, self.room, "w1.c.context")
        self.assertTrue(os.path.exists(ctx_path), "worker must persist last-turn context metadata")
        ctx = json.loads(read_text(ctx_path))
        ctx["ended_at"] = time.time() - 65 * 60
        with open(ctx_path, "w", encoding="utf-8") as f:
            json.dump(ctx, f)

        self.thebees("send", "--from", "coord", "--to", "w1", "follow-up after break")
        self.wait_for(lambda: self.member().get("turns") == "2" and self.member().get("state") == "waiting")
        second = self.seat_calls()[1]
        self.assertEqual(second["resumed"], "", "cold wake must start a fresh session, not resume")
        self.assertNotEqual(second["sid"], first_sid)
        self.assertIn("thebees tail --room", second["prompt"])
        self.assertIn(brief_text, second["prompt"])
        self.assertIn("progress turn 1", second["prompt"])
        self.assertIn("follow-up after break", second["prompt"])
        self.assertIn("REMEMBER: chose plan B", second["prompt"])
        self.assertIn(f"thebees search --room {self.room} --agent w1", second["prompt"])
        self.assertIn(f"thebees notes --room {self.room} --as w1 -", second["prompt"])
        self.assertEqual(read_text(work_file), "work-on-disk")
        self.assertAlmostEqual(float(self.member()["cost_usd"]), 1.4)

        # Turn 3 immediately after (warm) resumes the new session and adds only the delta (+0.5 -> 1.9).
        self.thebees("send", "--from", "coord", "--to", "w1", "warm follow-up")
        self.wait_for(lambda: self.member().get("turns") == "3" and self.member().get("state") == "waiting")
        third = self.seat_calls()[2]
        self.assertEqual(third["resumed"], second["sid"])
        self.assertAlmostEqual(float(self.member()["cost_usd"]), 1.9)

    def test_cold_resume_rotates_omp_session_when_idle_and_large_context(self):
        seat = self.make_executable("fake-omp", OMP_COLD_SEAT)
        self.use_config(
            "coalesce_seconds: 0\n"
            "cold_minutes: 60\n"
            "cold_context_tokens: 150000\n"
            f"seats:\n  o: {{kind: omp, launcher: ['{seat}']}}\n"
        )
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("send", "--from", "coord", "--to", "@w1", "--topic", "brief", "OMP FULL BRIEF")
        self.start_worker(harness="o", FAKE_PEAK_CONTEXT="200000")
        self.wait_for(lambda: self.member().get("turns") == "1" and self.member().get("state") == "waiting")
        ctx_path = os.path.join(self.state, self.room, "w1.o.context")
        self.assertTrue(os.path.exists(ctx_path))
        ctx = json.loads(read_text(ctx_path))
        ctx["ended_at"] = time.time() - 70 * 60
        with open(ctx_path, "w", encoding="utf-8") as f:
            json.dump(ctx, f)

        self.thebees("send", "--from", "coord", "--to", "w1", "after idle")
        self.wait_for(lambda: self.member().get("turns") == "2" and self.member().get("state") == "waiting")
        second = self.seat_calls()[1]
        self.assertFalse(second["resumed"])
        self.assertIn("OMP FULL BRIEF", second["prompt"])
        self.assertIn("omp progress", second["prompt"])
        self.assertIn("after idle", second["prompt"])

    def test_cold_resume_keeps_session_for_exemptions(self):
        cases = (
            ("warm", 30, 200000, 60, 150000, False, None, False),
            ("small_context", 90, 100000, 60, 150000, False, None, False),
            ("cold_minutes_zero", 90, 200000, 0, 150000, False, None, False),
            ("cold_tokens_zero", 90, 200000, 60, 0, False, None, False),
            ("local_seat", 90, 200000, 60, 150000, True, None, False),
            ("blocked_retry", 90, 200000, 60, 150000, False, [("k", "m")], False),
            ("cut_off_turn", 90, 200000, 60, 150000, False, None, True),
        )
        for name, idle_m, peak, cold_m, cold_tok, is_local, retry, cut_off in cases:
            with self.subTest(case=name):
                w = worker.Worker.__new__(worker.Worker)
                w.state_dir = self.tmp
                w.agent = f"w-{name}"
                w.key = "c"
                w.room = self.room
                w.r = self.r
                w.seat = {"kind": "claude", **({"local": True} if is_local else {})}
                w.cold_minutes = float(cold_m)
                w.cold_context_tokens = float(cold_tok)
                w.block_keys = ()
                w.has_earlier_turns = lambda: True
                w.save_session("sess-1")
                with open(w.path("c.context"), "w", encoding="utf-8") as f:
                    json.dump({"session": "sess-1", "ended_at": time.time() - idle_m * 60, "peak_context": peak}, f)
                seen_sids = []
                w.invoke = lambda prompt, sid, s=seen_sids: (s.append(sid), subprocess.CompletedProcess(["c"], 0, "", ""))[1]
                w.run_seat("mail", retry=retry, cut_off=cut_off)
                self.assertEqual(seen_sids, ["sess-1"], f"expected session kept for {name}")

    def test_member_context_pages_and_bounds_stream_scan(self):
        stream = store.k_stream(self.room)
        pipe = self.r.pipeline(transaction=False)
        pipe.xadd(stream, store.make_fields("coord", "@w1", "OLD BRIEF", topic="brief"))
        pipe.xadd(stream, store.make_fields("coord", "@w1", "NEWEST BRIEF FULL TEXT", topic="brief"))
        for i in range(1, 6):
            pipe.xadd(stream, store.make_fields("w1", "coord", f"own post {i}"))
        for i in range(250):
            pipe.xadd(stream, store.make_fields("other", "coord", f"noise {i}"))
        pipe.execute()

        brief, own = store.member_context(self.r, self.room, "w1", max_posts=3, scan_cap=500)
        self.assertIsNotNone(brief)
        self.assertEqual(brief["body"], "NEWEST BRIEF FULL TEXT")
        self.assertEqual([p["body"] for p in own], ["own post 3", "own post 4", "own post 5"])

        # Bound: scan_cap smaller than noise depth stops without reading whole stream.
        brief_bounded, own_bounded = store.member_context(self.r, self.room, "w1", max_posts=3, scan_cap=50)
        self.assertIsNone(brief_bounded)
        self.assertEqual(own_bounded, [])

    # ---- Item 2: Wasted first wake ----

    def test_first_spawn_with_large_backlog_delivers_brief_in_wake_1(self):
        self.use_config("coalesce_seconds: 0\nseats:\n  cmd: {kind: cmd}\n")
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        stream = store.k_stream(self.room)
        pipe = self.r.pipeline(transaction=False)
        # 250 entries: 20 broadcasts to all scattered across entries 110..250 so they span the 100-entry page boundary.
        broadcast_idx = set(range(110, 250, 7))
        for i in range(1, 251):
            to = "all" if i in broadcast_idx else "other"
            pipe.xadd(stream, store.make_fields("coord", to, f"msg-{i}"))
        pipe.execute()

        brief_file = os.path.join(self.tmp, "brief.md")
        with open(brief_file, "w", encoding="utf-8") as f:
            f.write("UNIQUE_BRIEF_FOR_FIRST_SPAWN")
        res = self.thebees("spawn", "--as", "w1", "--harness", "cmd", "--brief", brief_file, "--workspace", self.work)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.pids.append(json.loads(res.stdout)["pid"])
        self.wait_for(lambda: self.member("w1").get("turns") == "1", timeout=15)
        wake1 = self.seat_calls()[0]["prompt"]
        self.assertIn("UNIQUE_BRIEF_FOR_FIRST_SPAWN", wake1)
        self.assertIn("msg-110", wake1)

    def test_respawn_with_stale_cursor_delivers_unread_mail_and_new_brief_in_wake_1(self):
        self.use_config("coalesce_seconds: 0\nseats:\n  cmd: {kind: cmd}\n")
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        brief1 = os.path.join(self.tmp, "brief1.md")
        with open(brief1, "w", encoding="utf-8") as f:
            f.write("INITIAL_BRIEF")
        res1 = self.thebees("spawn", "--as", "w1", "--harness", "cmd", "--brief", brief1, "--workspace", self.work)
        self.assertEqual(res1.returncode, 0, res1.stderr)
        pid1 = json.loads(res1.stdout)["pid"]
        self.pids.append(pid1)
        self.wait_for(lambda: self.member("w1").get("turns") == "1" and self.member("w1").get("state") == "waiting")

        # Kill worker directly so cursor stays right after turn 1.
        os.kill(pid1, signal.SIGKILL)
        self.wait_for(lambda: subprocess.run(["kill", "-0", str(pid1)], capture_output=True).returncode != 0)

        # Post 150 entries while w1 is down, with unread directed mail early (20) and late (140).
        stream = store.k_stream(self.room)
        pipe = self.r.pipeline(transaction=False)
        for i in range(1, 151):
            if i == 20:
                pipe.xadd(stream, store.make_fields("coord", "w1", "UNREAD_EARLY_20"))
            elif i == 140:
                pipe.xadd(stream, store.make_fields("coord", "w1", "UNREAD_LATE_140"))
            else:
                pipe.xadd(stream, store.make_fields("coord", "other", f"chatter-{i}"))
        pipe.execute()

        brief2 = os.path.join(self.tmp, "brief2.md")
        with open(brief2, "w", encoding="utf-8") as f:
            f.write("RESPAWN_NEW_BRIEF")
        res2 = self.thebees("spawn", "--as", "w1", "--harness", "cmd", "--brief", brief2, "--workspace", self.work)
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.pids.append(json.loads(res2.stdout)["pid"])
        self.wait_for(lambda: len(self.seat_calls()) >= 2, timeout=15)
        respawn_wake1 = self.seat_calls()[1]["prompt"]
        self.assertIn("UNREAD_EARLY_20", respawn_wake1)
        self.assertIn("UNREAD_LATE_140", respawn_wake1)
        self.assertIn("RESPAWN_NEW_BRIEF", respawn_wake1)

    # ---- Item 3: thebees send --doing ----

    def test_send_doing_sets_doing_without_changing_state_and_preserves_refusals(self):
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("join", "--as", "w1", "--role", "worker")
        self.thebees("state", "--as", "w1", "working", "--doing", "initial")
        res = self.thebees("send", "--from", "w1", "--to", "coord", "--doing", "running tests", "progress report")
        self.assertEqual(res.returncode, 0, res.stderr)
        m = self.member("w1")
        self.assertEqual(m["doing"], "running tests")
        self.assertEqual(m["state"], "working")

        # State stays waiting when send --doing is called while waiting.
        self.thebees("state", "--as", "w1", "waiting")
        res2 = self.thebees("send", "--from", "w1", "--to", "coord", "--doing", "awaiting review", "ready")
        self.assertEqual(res2.returncode, 0, res2.stderr)
        m2 = self.member("w1")
        self.assertEqual(m2["doing"], "awaiting review")
        self.assertEqual(m2["state"], "waiting")

        # Refusals leave doing untouched.
        bad_stop = self.thebees("send", "--from", "w1", "--to", "w1", "--doing", "bad1", store.SHUTDOWN)
        self.assertEqual(bad_stop.returncode, 2)
        self.assertEqual(self.member("w1")["doing"], "awaiting review")

        bad_done = self.thebees("send", "--from", "coord", "--kind", "done", "--doing", "bad2", "done")
        self.assertEqual(bad_done.returncode, 2)
        self.assertNotEqual(self.member("coord").get("doing"), "bad2")

        bad_spoof = self.thebees("send", "--from", "coord", "--to", "all", "--doing", "spoof", "hi", env={"THEBEES_AGENT": "w1"})
        self.assertEqual(bad_spoof.returncode, 2)
        self.assertNotEqual(self.member("coord").get("doing"), "spoof")

        # send does not accept --state (cannot set blocked/retired).
        bad_state = self.thebees("send", "--from", "w1", "--to", "coord", "--state", "blocked", "hi")
        self.assertEqual(bad_state.returncode, 2)

    def test_send_doing_refuses_non_member_and_creates_no_hash(self):
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        before_len = self.r.xlen(store.k_stream(self.room))
        res = self.thebees("send", "--from", "ghost", "--to", "coord", "--doing", "lurking", "hello")
        self.assertEqual(res.returncode, 1)
        self.assertIn("no member 'ghost'", res.stderr)
        self.assertEqual(self.r.exists(store.k_member(self.room, "ghost")), 0)
        self.assertEqual(self.r.xlen(store.k_stream(self.room)), before_len)

    # ---- PR 49 review blockers & hardening ----

    def test_cold_rotation_keeps_session_and_context_on_failure_and_retries_fresh_with_prefix(self):
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("join", "--as", "w1", "--role", "worker")
        self.thebees("send", "--from", "coord", "--to", "@w1", "--topic", "brief", "THE BRIEF TEXT")
        self.thebees("send", "--from", "w1", "--to", "coord", "my last status post")

        w = worker.Worker.__new__(worker.Worker)
        w.r, w.room, w.agent, w.state_dir, w.key = self.r, self.room, "w1", self.tmp, "k"
        w.coordinator = "coord"
        w.seat = {"kind": "claude"}
        w.cold_minutes, w.cold_context_tokens = 60.0, 150000.0
        w.block_keys = ()
        w.resumed_session = ""
        w.has_earlier_turns = lambda: True
        w.save_session("old-sid")
        old_ctx = {"session": "old-sid", "ended_at": time.time() - 7200, "peak_context": 400000}
        with open(w.context_path(), "w", encoding="utf-8") as f:
            json.dump(old_ctx, f)
        with open(w.path("usage"), "w", encoding="utf-8") as f:
            json.dump({"session": "old-sid", "totals": {"cost": 1.0}}, f)

        prompts = []
        outcomes = [
            subprocess.CompletedProcess(["claude"], 1, "", "auth failed 401"),
            subprocess.CompletedProcess(["claude"], 124, "", "seat printed nothing"),
            subprocess.CompletedProcess(
                ["claude"], 0,
                json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 5000, "output_tokens": 10}}}) + "\n"
                + json.dumps({"type": "result", "result": "ok", "session_id": "new-sid", "total_cost_usd": 0.35,
                              "usage": {"input_tokens": 5000, "output_tokens": 10}}),
                "",
            ),
        ]

        def fake_invoke(prompt, sid):
            prompts.append((sid, prompt))
            return outcomes[len(prompts) - 1]

        w.invoke = fake_invoke

        # Attempt 1: cold fresh turn fails -> old session, context, and usage must all stay intact.
        r1 = w.run_seat("MAIL", retry=None, cut_off=False, incoming_ids=set())
        self.assertEqual(r1.returncode, 1)
        self.assertEqual(prompts[0][0], "")
        self.assertIn("THE BRIEF TEXT", prompts[0][1])
        self.assertIn("my last status post", prompts[0][1])
        self.assertEqual(w.session(), "old-sid")
        self.assertEqual(w.last_context()[0], "old-sid")
        self.assertEqual(w.last_context()[2], 400000)

        # Attempt 2: blocked retry / cut-off retry still starts fresh with the same prefix.
        r2 = w.run_seat("MAIL", retry=("x",), cut_off=True, incoming_ids=set())
        self.assertEqual(r2.returncode, 124)
        self.assertEqual(prompts[1][0], "")
        self.assertIn("THE BRIEF TEXT", prompts[1][1])
        self.assertIn("my last status post", prompts[1][1])
        self.assertEqual(w.session(), "old-sid")
        self.assertEqual(w.last_context()[0], "old-sid")

        # Attempt 3: fresh turn succeeds and yields new-sid -> now old session/context are replaced.
        r3 = w.run_seat("MAIL", retry=("x",), cut_off=True, incoming_ids=set())
        self.assertEqual(r3.returncode, 0)
        self.assertEqual(prompts[2][0], "")
        self.assertIn("THE BRIEF TEXT", prompts[2][1])
        w.record_turn(r3.stdout, w.resumed_session, save=True)
        self.assertEqual(w.session(), "new-sid")
        self.assertEqual(w.last_context()[0], "new-sid")
        self.assertEqual(w.last_context()[2], 5000)

    def test_cold_context_prefix_notes_missing_brief_and_bounds_long_brief(self):
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("join", "--as", "w1", "--role", "worker")
        w = worker.Worker.__new__(worker.Worker)
        w.r, w.room, w.agent, w.coordinator = self.r, self.room, "w1", "coord"

        # No brief in room -> prompt says so in one line.
        no_brief_prefix = w.cold_context_prefix("Starting fresh.")
        self.assertIn("no brief", no_brief_prefix.lower())

        # Very long brief (25,000 chars) -> bounded at 20,000 chars with a truncation note.
        long_brief = "A" * 25000
        self.thebees("send", "--from", "coord", "--to", "@w1", "--topic", "brief", long_brief)
        bounded_prefix = w.cold_context_prefix("Starting fresh.")
        self.assertNotIn("A" * 20500, bounded_prefix)
        self.assertIn("20,000", bounded_prefix)
        self.assertIn("truncated", bounded_prefix.lower())

    def test_drain_to_head_caps_posts_and_bytes_with_brief_direct_newest_first_and_omission_line(self):
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("join", "--as", "w1", "--role", "worker")
        stream = store.k_stream(self.room)
        # Seed a brief + 300 posts (150 @w1 direct posts and 150 'all' broadcasts).
        self.r.xadd(stream, store.make_fields("coord", "@w1", "THE_ROOM_BRIEF", topic="brief"))
        pipe = self.r.pipeline(transaction=False)
        for i in range(300):
            to = "@w1" if i % 2 == 0 else "all"
            pipe.xadd(stream, store.make_fields("coord", to, f"payload-{i:03d}-" + ("x" * 200)))
        pipe.execute()

        w = worker.Worker.__new__(worker.Worker)
        w.r, w.room, w.agent = self.r, self.room, "w1"
        w.seat = {"kind": "cmd"}
        delivered, last, _ = w.read_deliverable(block_ms=100)
        delivered, last = w.drain_to_head(delivered, last)
        head = self.r.xrevrange(stream, count=1)[0][0]
        self.assertEqual(last, head)
        self.assertLessEqual(len(delivered), 100)
        self.assertEqual(delivered[0]["body"], "THE_ROOM_BRIEF")
        # Direct posts after brief are newest first (298 before 296 before ...).
        self.assertIn("payload-298-", delivered[1]["body"])
        self.assertIn("payload-296-", delivered[2]["body"])
        # No 'all' broadcasts when over cap.
        self.assertTrue(all(m["to"] != "all" for m in delivered))
        rendered = w.render(delivered)
        self.assertIn("201", rendered)  # 301 total - 100 kept = 201 left out
        self.assertIn("thebees tail", rendered)
        self.assertIn("thebees inbox", rendered)
        # Moving cursor to head means nothing is delivered twice.
        w.commit(last)
        again, _, _ = w.read_deliverable(block_ms=10)
        self.assertEqual(again, [])

    def test_drain_to_head_caps_at_200kb_even_with_fewer_than_100_posts(self):
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("join", "--as", "w1", "--role", "worker")
        stream = store.k_stream(self.room)
        # 40 direct posts of 10 KB each = 400 KB (> 200 KB cap, < 100 post cap).
        pipe = self.r.pipeline(transaction=False)
        for i in range(40):
            pipe.xadd(stream, store.make_fields("coord", "@w1", f"big-{i:02d}-" + ("y" * 10000)))
        pipe.execute()

        w = worker.Worker.__new__(worker.Worker)
        w.r, w.room, w.agent = self.r, self.room, "w1"
        w.seat = {"kind": "cmd"}
        delivered, last, _ = w.read_deliverable(block_ms=100)
        delivered, last = w.drain_to_head(delivered, last)
        total_bytes = sum(len(m["body"].encode("utf-8")) for m in delivered)
        self.assertLessEqual(total_bytes, 200 * 1024)
        self.assertLess(len(delivered), 40)
        self.assertIn("big-39-", delivered[0]["body"])
        rendered = w.render(delivered)
        self.assertIn("left out", rendered)
        self.assertIn("thebees tail", rendered)
        self.assertIn("thebees inbox", rendered)

    # ---- Item 4: Coalescing ----

    def test_coalesce_batches_rapid_mail_and_ignores_unrelated_traffic(self):
        self.use_config("coalesce_seconds: 0.6\nseats:\n  cmd: {kind: cmd}\n")
        self.env.pop("THEBEES_COALESCE_SECS", None)  # the window must come from coalesce_seconds in the config
        self.start_worker()
        self.wait_for(lambda: self.member().get("state") == "waiting")
        stream = store.k_stream(self.room)
        self.r.xadd(stream, store.make_fields("coord", "w1", "burst-1"))
        time.sleep(0.2)
        self.r.xadd(stream, store.make_fields("coord", "w1", "burst-2"))
        time.sleep(0.2)
        self.r.xadd(stream, store.make_fields("coord", "w1", "burst-3"))
        time.sleep(0.2)
        self.r.xadd(stream, store.make_fields("coord", "other", "unrelated"))
        self.wait_for(lambda: self.member().get("turns") == "1" and self.member().get("state") == "waiting", timeout=10)
        calls = self.seat_calls()
        self.assertEqual(len(calls), 1)
        for token in ("burst-1", "burst-2", "burst-3"):
            self.assertIn(token, calls[0]["prompt"])
        self.assertNotIn("unrelated", calls[0]["prompt"])

    def test_coalesce_caps_total_wait_at_max_seconds(self):
        self.use_config("coalesce_seconds: 0.3\nseats:\n  cmd: {kind: cmd}\n")
        self.env.pop("THEBEES_COALESCE_SECS", None)  # the window must come from coalesce_seconds in the config
        self.start_worker(THEBEES_COALESCE_MAX_SECS="0.6")
        self.wait_for(lambda: self.member().get("state") == "waiting")
        t0 = time.monotonic()
        # Keep writing every 0.1s; the 0.3s quiet window never closes while the drip runs, so only the
        # 0.6s cap can wake the worker before the drip ends.
        stream = store.k_stream(self.room)
        woke_at = None
        for i in range(30):
            self.r.xadd(stream, store.make_fields("coord", "w1", f"drip-{i}"))
            time.sleep(0.1)
            if self.seat_calls():
                woke_at = time.monotonic() - t0
                break
        self.assertIsNotNone(woke_at, "the worker waited out the whole drip: the coalesce cap never fired")
        self.assertLess(woke_at, 3.0)
        first = self.seat_calls()[0]["prompt"]
        self.assertIn("drip-0", first)
        self.assertNotIn("drip-19", first)

    def test_coalesce_never_delays_stop_done_or_local_only_switch(self):
        self.use_config("coalesce_seconds: 6\nseats:\n  cmd: {kind: cmd}\n")
        self.env["THEBEES_COALESCE_SECS"] = "6"

        # (a) stop
        p_stop = self.start_worker(agent="wstop")
        self.wait_for(lambda: self.member("wstop").get("state") == "waiting")
        self.thebees("send", "--from", "coord", "--to", "wstop", "normal mail")
        time.sleep(0.2)
        t0 = time.monotonic()
        self.thebees("stop", "wstop", "--from", "coord")
        self.assertEqual(p_stop.wait(timeout=4), 0)
        self.assertLess(time.monotonic() - t0, 5.0)

        # (b) done
        p_done = self.start_worker(agent="wdone")
        self.wait_for(lambda: self.member("wdone").get("state") == "waiting")
        self.thebees("send", "--from", "coord", "--to", "wdone", "normal mail")
        time.sleep(0.2)
        t0 = time.monotonic()
        self.thebees("done", "--from", "coord", "all done")
        self.assertEqual(p_done.wait(timeout=4), 0)
        self.assertLess(time.monotonic() - t0, 5.0)

        # (c) local-only switch (use fresh room so prior done doesn't affect it)
        old_room = self.room
        self.room = "swts-" + uuid.uuid4().hex[:8]
        self.env["THEBEES_ROOM"] = self.room
        try:
            self.start_worker(agent="wloc")
            self.wait_for(lambda: self.member("wloc").get("state") == "waiting")
            self.thebees("send", "--from", "coord", "--to", "wloc", "mail before local-only")
            time.sleep(0.2)
            t0 = time.monotonic()
            res = self.thebees("local", "only")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.wait_for(lambda: self.member("wloc").get("turns") == "1", timeout=4)
            self.assertLess(time.monotonic() - t0, 5.0)
        finally:
            prefix = store.key_prefix()
            for key in self.r.scan_iter(match=f"{prefix}:*:{self.room}*"):
                self.r.delete(key)
            self.r.delete(store.k_stream(self.room))
            self.room = old_room
            self.env["THEBEES_ROOM"] = old_room

    def test_coordinator_thebees_wait_is_not_affected_by_coalesce(self):
        self.use_config("coalesce_seconds: 6\nseats:\n  cmd: {kind: cmd}\n")
        self.env["THEBEES_COALESCE_SECS"] = "6"
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        waiter = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "wait", "--as", "coord", "--timeout", "10"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
        )
        self.procs.append(waiter)
        time.sleep(0.2)
        t0 = time.monotonic()
        self.thebees("send", "--from", "w1", "--to", "coord", "instant reply")
        out, err = waiter.communicate(timeout=4)
        self.assertEqual(waiter.returncode, 0, err)
        self.assertIn("instant reply", out)
        self.assertLess(time.monotonic() - t0, 5.0)


if __name__ == "__main__":
    unittest.main()
