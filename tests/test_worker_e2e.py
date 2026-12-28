"""End-to-end: `thebees worker` against a real local Redis (db 15 by default), driving a fake seat."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import uuid

try:
    import redis
except ImportError:  # pragma: no cover
    redis = None

try:
    from tests.e2e_isolation import isolate_redis_keys, read_complete_jsonl
    from tests.inproc_cli import run_cli_inproc
except ImportError:  # run from inside tests/
    from e2e_isolation import isolate_redis_keys, read_complete_jsonl
    from inproc_cli import run_cli_inproc
from thebees import store

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
SRC = os.path.join(ROOT, "src")
URL = os.environ.get("THEBEES_TEST_URL", "redis://127.0.0.1:6379/15")

FAKE_SEAT = textwrap.dedent("""\
    import json, os, signal, subprocess, sys, time
    if os.environ.get("FAKE_NOREAD"):
        time.sleep(0.2)
        print("never read the prompt")
        sys.exit(0)
    prompt = sys.stdin.read()
    log = os.environ["FAKE_LOG"]
    def wrap_up(*_):
        with open(log + ".wrapped", "w") as f:
            f.write("yes")
        sys.exit(0)
    if "WRAPUP" in prompt:
        signal.signal(signal.SIGTERM, wrap_up)
    if "STUBBORN" in prompt:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with open(log, "a") as f:
        cmux = sorted(k for k in os.environ if k.startswith("CMUX_"))
        f.write(json.dumps({"session": os.environ.get("THEBEES_SESSION", ""), "prompt": prompt,
                            "cmux": cmux, "path": os.environ.get("PATH", ""), "pid": os.getpid()}) + "\\n")
    if "INIT" in prompt:
        print(json.dumps({"type": "system", "subtype": "init", "model": "claude-opus-5-5", "session_id": "s"}), flush=True)
    if "THREAD" in prompt:
        print(json.dumps({"type": "thread.started", "thread_id": "t-1"}), flush=True)
    if "CHILD" in prompt:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        with open(log + ".child", "w") as f:
            f.write(str(child.pid))
    if "SLEEP" in prompt:
        time.sleep(30)
    if "STEADY" in prompt or "CHATTER" in prompt:
        stream = sys.stdout if "STEADY" in prompt else sys.stderr
        for _ in range(4):
            print("working", file=stream, flush=True)
            time.sleep(0.3)
        print("steady work finished")
        sys.exit(0)
    if "QUIET" in prompt:
        time.sleep(0.6)
        print("quiet work finished")
        sys.exit(0)
    if "CRASH" in prompt:
        sys.stderr.write("boom: seat fell over\\n")
        sys.exit(7)
    if os.environ.get("THEBEES_SEAT_REPLY") == "stdout":
        print("verified: looks good")
        sys.exit(0)
    if os.environ.get("FAKE_SILENT"):
        print(json.dumps({"type": "result", "result": "NO_REPLY", "session_id": "s",
                          "usage": {"input_tokens": 1, "output_tokens": 1}}))
        sys.exit(0)
    if os.environ.get("FAKE_STREAM_ONLY"):
        sys.exit(0)
    if os.environ.get("FAKE_NO_POST"):
        text = os.environ.get("FAKE_FINAL_TEXT", "final answer from the seat")
        print(json.dumps({"type": "result", "result": text, "session_id": "s",
                          "usage": {"input_tokens": 1, "output_tokens": 1}}))
        sys.exit(0)
    import contextlib, io
    from thebees import cli as _thebees_cli
    with contextlib.redirect_stdout(io.StringIO()):
        _rc = _thebees_cli.main(["--url", os.environ["THEBEES_REDIS_URL"],
                                 "--room", os.environ["THEBEES_ROOM"], "send", "--from", os.environ["THEBEES_AGENT"],
                                 "--to", "coord", "ack"])
    if _rc:
        sys.exit(_rc)
    print(json.dumps({"type": "result", "session_id": "sess-1", "total_cost_usd": 0.25,
                      "usage": {"input_tokens": 100, "output_tokens": 10,
                                "cache_read_input_tokens": 900, "cache_creation_input_tokens": 0}}))
""")


def redis_up():
    try:
        up = redis is not None and redis.Redis.from_url(URL).ping()
    except redis.RedisError:
        up = False
    if not up and os.environ.get("THEBEES_TEST_REQUIRE_REDIS"):
        raise RuntimeError(f"THEBEES_TEST_REQUIRE_REDIS is set but Redis is not reachable at {URL}")
    return up


def pid_alive(pid):
    """True while `pid` runs. A zombie counts as gone: an orphan waits on whoever adopted it to be reaped."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


def wait_gone(pid, timeout=5):
    """True once `pid` has exited, polling for `timeout` seconds: a killed process group does not vanish at once."""
    deadline = time.monotonic() + timeout
    while pid_alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


class ThebeesE2E(unittest.TestCase):
    """Helpers for E2E tests on a throwaway room in db 15.

    Every test gets its own Redis key prefix as well as its own room, so the suite can run in parallel on the
    one shared Redis DB: room listing, idle sweeps and archives see only this test's keys.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.room = "swt-" + uuid.uuid4().hex[:8]
        self.prefix = isolate_redis_keys(self)
        self.r = redis.Redis.from_url(URL, decode_responses=True)
        self.log = os.path.join(self.tmp, "seat.log")
        seat = os.path.join(self.tmp, "fake_seat.py")
        with open(seat, "w") as f:
            f.write(FAKE_SEAT)
        pypath = os.pathsep.join(p for p in (SRC, os.environ.get("PYTHONPATH", "")) if p)
        self.env = dict(
            os.environ,
            PYTHONPATH=pypath,
            THEBEES_REDIS_URL=URL,
            THEBEES_ROOM=self.room,
            THEBEES_STATE_DIR=os.path.join(self.tmp, "state"),
            CODEX_HOME=os.path.join(self.tmp, "codex-home"),
            CLAUDE_CONFIG_DIR=os.path.join(self.tmp, "claude-config"),
            THEBEES_WAIT_SECS="0.1",
            THEBEES_HEARTBEAT_SECS="0.2",
            # Ordinary tests do not exercise batching; skip the production 3s quiet window per wake.
            THEBEES_COALESCE_SECS="0",
            THEBEES_COALESCE_MAX_SECS="0.05",
            FAKE_LOG=self.log,
            THEBEES_CONFIG=os.path.join(self.tmp, "no-config.yaml"),
            THEBEES_SEAT_CMD=f"{sys.executable} {seat}",
        )
        self.env.pop("THEBEES_AGENT", None)
        self.env.pop("SWARM_AGENT", None)
        self.env.pop("SWARM_ROOM", None)
        self.env.pop("CLAUDECODE", None)
        self.env.pop("CODEX_THREAD_ID", None)
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)
        for key in self.r.scan_iter(match=f"{self.prefix}:*:{self.room}*"):
            self.r.delete(key)
        self.r.delete(store.k_stream(self.room))
        shutil.rmtree(self.tmp, ignore_errors=True)

    def thebees(self, *args, stdin=None, timeout=None):
        return run_cli_inproc(
            ("--url", URL, "--room", self.room, *args),
            stdin=stdin,
            env=self.env,
            timeout=timeout or 60,
        )

    def join_coordinator(self):
        self.thebees("join", "--as", "coord", "--role", "coordinator")

    def start_worker(self, agent="w1", **env):
        self.join_coordinator()
        self.thebees("join", "--as", agent, "--replay", "--role", "worker", "--harness", "cmd")
        p = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "worker", agent, "cmd"],
            env=dict(self.env, **env),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs.append(p)
        return p

    def wait_for(self, predicate, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail("timed out waiting")

    def posts(self):
        return [f for _, f in self.r.xrange(store.k_stream(self.room))]

    def member(self, agent="w1"):
        return self.r.hgetall(store.k_member(self.room, agent))

    def seat_calls(self):
        return read_complete_jsonl(self.log)


class ReadCompleteJsonlTest(unittest.TestCase):
    def test_skips_unterminated_trailing_line_until_newline_lands(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "seat.log")
            self.assertEqual(read_complete_jsonl(path), [])
            with open(path, "wb") as f:
                f.write(b'{"n": 1}\n\n{"n": 2, "prompt": "partial \xc3')
            self.assertEqual(read_complete_jsonl(path), [{"n": 1}])
            with open(path, "ab") as f:
                f.write(b'\xa9 done"}\r')
            self.assertEqual(read_complete_jsonl(path), [{"n": 1}])
            with open(path, "ab") as f:
                f.write(b"\n")
            self.assertEqual(read_complete_jsonl(path), [{"n": 1}, {"n": 2, "prompt": "partial \u00e9 done"}])

    def test_still_raises_on_corrupt_complete_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "seat.log")
            with open(path, "wb") as f:
                f.write(b"{corrupt\n")
            with self.assertRaises(json.JSONDecodeError):
                read_complete_jsonl(path)


RUNNING_TOTAL_SEAT = textwrap.dedent("""\
    import json, os, sys
    sys.stdin.read()
    count = os.environ["FAKE_LOG"] + ".count"
    turn = int(open(count).read()) + 1 if os.path.exists(count) else 1
    open(count, "w").write(str(turn))
    if "agy" in sys.argv[0]:
        print(json.dumps({"conversation_id": "sess-1", "status": "SUCCESS", "response": "done", "num_turns": turn, "usage": {
            "input_tokens": 1000 + 50 * turn, "cache_read_tokens": 3000 * (turn - 1), "output_tokens": 10 * turn}}))
    elif "codex" in sys.argv[0]:
        print(json.dumps({"type": "thread.started", "thread_id": "sess-1"}))
        print(json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 1000 * turn, "cached_input_tokens": 900 * turn, "output_tokens": 10 * turn}}))
    else:
        session = "sess-2" if turn == 4 else "sess-1"
        if os.environ.get("FAKE_FREE_FIRST") and turn == 1:
            print(json.dumps({"type": "result", "result": "done", "session_id": session, "usage": {"input_tokens": 50}}))
            sys.exit(0)
        for cost in (0.5 * turn, 1.0 * turn) if turn < 4 else (0.25, 0.25):
            print(json.dumps({"type": "result", "result": "done", "session_id": session, "total_cost_usd": cost,
                              "usage": {"input_tokens": 50, "output_tokens": 5, "cache_read_input_tokens": 450}}))
""")


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class RunningTotalUsageE2E(ThebeesE2E):
    def start(self, kind):
        seat = os.path.join(self.tmp, "fake_claude" if kind == "claude" else kind)
        with open(seat, "w") as f:
            f.write(f"#!{sys.executable}\n" + RUNNING_TOTAL_SEAT)
        os.chmod(seat, 0o755)
        with open(self.env["THEBEES_CONFIG"], "w") as f:
            json.dump({"seats": {"fake": {"kind": kind, "launcher": [seat], "command": [seat], "writes": True, "models": {}}}}, f)
        env = dict(self.env, PATH=self.tmp + os.pathsep + os.environ["PATH"])
        self.join_coordinator()
        self.thebees("join", "--as", "w1", "--replay", "--role", "worker", "--harness", "fake")
        self.procs.append(subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "worker", "w1", "fake"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ))

    def take_turn(self, number):
        self.thebees("send", "--from", "coord", "--to", "w1", f"turn {number}")
        return self.wait_for(lambda: self.member().get("turns") == str(number) and self.member())

    def test_a_first_turn_without_cost_does_not_lose_the_second(self):
        self.env["FAKE_FREE_FIRST"] = "1"
        self.start("claude")
        self.take_turn(1)
        self.assertEqual(float(self.take_turn(2)["cost_usd"]), 2.0)

    def test_a_resumed_session_whose_first_turn_has_no_cost_still_skips_the_old_total(self):
        self.seed_session()
        self.env["FAKE_FREE_FIRST"] = "1"
        self.start("claude")
        self.take_turn(1)
        self.assertEqual(float(self.take_turn(2).get("cost_usd") or 0), 0.0)
        self.assertEqual(float(self.take_turn(3)["cost_usd"]), 1.0)

    def test_a_malformed_usage_file_costs_one_turn_not_the_worker(self):
        for broken in ("null", "[]", '{"session": "sess-1", "totals": "x"}', "{"):
            with self.subTest(broken=broken):
                self.tearDown()
                self.setUp()
                self.seed_session()
                with open(os.path.join(self.env["THEBEES_STATE_DIR"], self.room, "w1.usage"), "w") as f:
                    f.write(broken)
                self.start("claude")
                self.take_turn(1)
                self.assertEqual(float(self.take_turn(2)["cost_usd"]), 1.0)

    def seed_session(self, seat="fake"):
        folder = os.path.join(self.env["THEBEES_STATE_DIR"], self.room)
        os.makedirs(folder)
        with open(os.path.join(folder, f"w1.{seat}.session"), "w") as f:
            f.write("sess-1")

    def test_claude_cost_is_the_session_total_and_a_new_session_adds_to_it(self):
        self.start("claude")
        costs = [float(self.take_turn(n)["cost_usd"]) for n in (1, 2, 3, 4)]
        self.assertEqual(costs, [1.0, 2.0, 3.0, 3.25])
        member = self.member()
        self.assertEqual((member["tokens_in"], member["tokens_cached"], member["tokens_out"]), ("400", "3600", "40"))

    def test_codex_tokens_are_the_thread_total(self):
        self.start("codex")
        for number in (1, 2, 3):
            member = self.take_turn(number)
            self.assertEqual(
                (member["tokens_in"], member["tokens_cached"], member["tokens_out"]),
                (str(100 * number), str(900 * number), str(10 * number)),
            )

    def test_a_seat_that_reports_no_cost_is_priced_from_its_model(self):
        self.r.hset(store.k_member(self.room, "w1"), "model", "gpt-6.2-sol")
        self.start("codex")
        for number in (1, 2):
            member = self.take_turn(number)
        self.assertAlmostEqual(float(member["cost_usd"]), 2 * (100 * 2 + 900 * 0.10 + 10 * 10) / 1e6)
        self.assertEqual(member["cost_estimated"], "1")

    def test_a_turn_without_tokens_writes_no_cost(self):
        self.seed_session()
        self.r.hset(store.k_member(self.room, "w1"), "model", "gpt-6.2-sol")
        self.start("codex")
        self.assertNotIn("cost_usd", self.take_turn(1))

    def test_a_model_without_a_price_stays_uncosted(self):
        self.r.hset(store.k_member(self.room, "w1"), "model", "house-model")
        self.start("codex")
        member = self.take_turn(1)
        self.assertNotIn("cost_usd", member)
        self.assertNotIn("cost_estimated", member)

    def test_agy_tokens_are_the_conversation_total_with_cache_reads_apart_from_input(self):
        self.start("agy")
        for number in (1, 2, 3):
            member = self.take_turn(number)
            self.assertEqual(
                (member["tokens_in"], member["tokens_cached"], member["tokens_out"]),
                (str(1000 + 50 * number), str(3000 * (number - 1)), str(10 * number)),
            )

    def test_a_session_resumed_without_a_baseline_adds_only_later_turns(self):
        self.seed_session()
        self.start("claude")
        self.assertEqual(float(self.take_turn(1).get("cost_usd") or 0), 0.0)
        self.assertEqual(float(self.take_turn(2)["cost_usd"]), 1.0)


HANGING_CODEX = textwrap.dedent("""\
    import json, os, sys, time
    prompt = sys.stdin.read()
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:]}) + "\\n")
    if "HANG" in prompt:
        print(json.dumps({"type": "thread.started", "thread_id": "t-1"}), flush=True)
        time.sleep(30)
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "resumed fine"}}))
""")


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class TimedOutCodexE2E(ThebeesE2E):
    def start_codex(self, source, seat_timeout="10"):
        seat = os.path.join(self.tmp, "codex")
        with open(seat, "w") as f:
            f.write(f"#!{sys.executable}\n" + source)
        os.chmod(seat, 0o755)
        with open(self.env["THEBEES_CONFIG"], "w") as f:
            json.dump({"seats": {"fake": {"kind": "codex", "launcher": [seat], "models": {}}}}, f)
        env = dict(self.env, THEBEES_COORDINATOR="coord", THEBEES_SEAT_TIMEOUT=seat_timeout, PATH=self.tmp + os.pathsep + os.environ["PATH"])
        self.join_coordinator()
        self.thebees("join", "--as", "w1", "--replay", "--role", "worker", "--harness", "fake")
        self.procs.append(subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "worker", "w1", "fake"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ))

    def test_a_first_turn_that_times_out_still_resumes_its_thread(self):
        self.start_codex(HANGING_CODEX, seat_timeout="1")
        self.thebees("send", "--from", "coord", "--to", "w1", "HANG")
        self.wait_for(lambda: any(p.get("kind") == "system" for p in self.posts()))
        self.thebees("send", "--from", "coord", "--to", "w1", "carry on")
        self.wait_for(lambda: any("resumed fine" in p["body"] for p in self.posts()))
        resume = self.seat_calls()[-1]["argv"]
        self.assertEqual(resume[:2], ["exec", "resume"])
        self.assertIn("t-1", resume)

    def test_worker_shell_routes_explicit_commands_even_with_filtered_identity(self):
        self.start_codex(textwrap.dedent("""\
            import json, os, shlex, subprocess, sys
            prompt = sys.stdin.read()
            reply = prompt.splitlines()[-1].removeprefix("Reply on the board: ")
            command = shlex.quote(sys.executable) + " -m " + reply.replace("<who>", "coord").replace('"text"', '"from shell"')
            env = dict(os.environ)
            if "filter-room" in prompt:
                env.pop("THEBEES_ROOM")
                env.pop("THEBEES_AGENT")
                env.pop("SWARM_ROOM", None)
                env.pop("SWARM_AGENT", None)
            result = subprocess.run(["/bin/sh", "-c", command], env=env, capture_output=True, text=True, timeout=15)
            with open(os.environ["FAKE_LOG"], "a") as f:
                f.write(json.dumps({"prompt": prompt, "rc": result.returncode, "err": result.stderr}) + "\\n")
            print(json.dumps({"type": "thread.started", "thread_id": "t-1"}))
            print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "checked shell"}}))
        """))
        self.thebees("send", "--from", "coord", "--to", "w1", "inherit environment")
        self.wait_for(lambda: any(p["from"] == "w1" and p["body"] == "from shell" for p in self.posts()))
        self.thebees("send", "--from", "coord", "--to", "w1", "filter-room")
        self.wait_for(lambda: self.member().get("turns") == "2")
        first, second = self.seat_calls()
        self.assertEqual(first["rc"], 0)
        self.assertEqual(second["rc"], 0, second["err"])
        self.assertIn(f'thebees send --room {self.room} --from w1 --to <who> "text"', first["prompt"])
        self.assertIn("--body-file .tmp/", first["prompt"])
        self.assertEqual(first["prompt"].splitlines()[-1], second["prompt"].splitlines()[-1])
        self.assertEqual(sum(p["body"] == "from shell" for p in self.posts()), 2)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class ThebeesWorkerE2E(ThebeesE2E):
    def test_message_runs_seat_records_usage_and_returns_to_waiting(self):
        self.start_worker()
        self.thebees("send", "--from", "coord", "--to", "w1", "do the thing")
        self.wait_for(lambda: any(p["body"] == "ack" for p in self.posts()))
        m = self.wait_for(lambda: self.member().get("turns") == "1" and self.member())
        self.assertEqual((m["tokens_in"], m["tokens_cached"], m["tokens_out"]), ("100", "900", "10"))
        self.assertAlmostEqual(float(m["cost_usd"]), 0.25)
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.assertIn("do the thing", self.seat_calls()[0]["prompt"])

    def test_model_the_seat_reports_is_recorded_while_it_works(self):
        self.start_worker()
        self.thebees("send", "--from", "coord", "--to", "w1", "INIT then SLEEP")
        self.wait_for(lambda: self.member().get("model") == "claude-opus-5-5", timeout=10)
        self.assertEqual(self.member()["state"], "working")

    def test_codex_model_comes_from_the_last_turn_of_its_session_file(self):
        day = os.path.join(self.tmp, "codex", "sessions", "2026", "11", "30")
        os.makedirs(day)
        with open(os.path.join(day, "rollout-2026-11-30T11-54-54-t-1.jsonl"), "w") as f:
            for model in ("gpt-old", "gpt-6.1-terra"):
                f.write(json.dumps({"type": "turn_context", "payload": {"model": model}}) + "\n")
        for other in ("t-0", "t-2", "a", "b", "x", "y", "z"):
            for hour in ("01", "23"):
                with open(os.path.join(day, f"rollout-2026-11-30T{hour}-54-54-{other}.jsonl"), "w") as f:
                    f.write(json.dumps({"type": "turn_context", "payload": {"model": "other-session"}}) + "\n")
        self.start_worker(CODEX_HOME=os.path.join(self.tmp, "codex"))
        self.thebees("send", "--from", "coord", "--to", "w1", "THREAD then SLEEP")
        self.wait_for(lambda: self.member().get("model"), timeout=10)
        self.assertEqual(self.member()["model"], "gpt-6.1-terra")

    def test_unreadable_codex_session_file_does_not_cost_the_turn(self):
        day = os.path.join(self.tmp, "codex", "sessions", "2026", "11", "30")
        os.makedirs(os.path.join(day, "rollout-2026-11-30T11-54-54-t-1.jsonl"))
        self.start_worker(CODEX_HOME=os.path.join(self.tmp, "codex"), THEBEES_COORDINATOR="coord")
        self.thebees("send", "--from", "coord", "--to", "w1", "THREAD")
        m = self.wait_for(lambda: self.member().get("turns") == "1" and self.member())
        self.assertEqual(m["tokens_in"], "100")
        self.assertEqual([p for p in self.posts() if p.get("kind") == "system"], [])

    def test_malformed_codex_session_file_does_not_cost_the_turn(self):
        day = os.path.join(self.tmp, "codex", "sessions", "2026", "11", "30")
        os.makedirs(day)
        with open(os.path.join(day, "rollout-2026-11-30T11-54-54-t-1.jsonl"), "w") as f:
            f.write(json.dumps({"type": "turn_context", "payload": "oops"}) + "\n")
        self.start_worker(CODEX_HOME=os.path.join(self.tmp, "codex"), THEBEES_COORDINATOR="coord")
        self.thebees("send", "--from", "coord", "--to", "w1", "THREAD")
        self.wait_for(lambda: self.member().get("turns") == "1")
        self.assertEqual([p for p in self.posts() if p.get("kind") == "system"], [])

    def test_event_stream_without_final_text_is_not_dumped_on_the_board(self):
        self.start_worker(FAKE_STREAM_ONLY="1")
        self.thebees("send", "--from", "coord", "--to", "w1", "INIT")
        post = self.wait_for(lambda: next((p for p in self.posts() if p["from"] == "w1"), None))
        self.assertEqual(post["body"], "(no output)")

    def test_second_wake_resumes_the_session(self):
        self.start_worker()
        self.thebees("send", "--from", "coord", "--to", "w1", "one")
        self.wait_for(lambda: self.member().get("turns") == "1")
        self.thebees("send", "--from", "coord", "--to", "w1", "two")
        self.wait_for(lambda: self.member().get("turns") == "2")
        self.assertEqual([c["session"] for c in self.seat_calls()], ["", "sess-1"])

    def test_brief_sent_before_worker_starts_is_delivered(self):
        self.thebees("send", "--from", "coord", "--to", "@w1", "early brief")
        self.start_worker()
        self.wait_for(lambda: self.member().get("turns") == "1")
        self.assertIn("early brief", self.seat_calls()[0]["prompt"])

    def test_seat_crash_is_posted_to_the_coordinator(self):
        self.start_worker(THEBEES_COORDINATOR="coord")
        self.thebees("send", "--from", "coord", "--to", "w1", "CRASH please")
        post = self.wait_for(lambda: next((p for p in self.posts() if p.get("kind") == "system"), None))
        self.assertEqual(post["to"], "coord")
        self.assertIn("boom: seat fell over", post["body"])

    def test_stdout_reply_mode_posts_output_for_the_seat(self):
        self.start_worker(THEBEES_SEAT_REPLY="stdout")
        self.thebees("send", "--from", "coord", "--to", "w1", "verify")
        post = self.wait_for(lambda: next((p for p in self.posts() if p["from"] == "w1"), None))
        self.assertEqual(post["to"], "coord")
        self.assertIn("verified: looks good", post["body"])

    def test_shutdown_stops_the_worker(self):
        p = self.start_worker()
        self.thebees("stop", "w1", "--from", "coord")
        self.assertEqual(p.wait(timeout=15), 0)

    def system_post(self):
        return self.wait_for(lambda: next((p for p in self.posts() if p.get("kind") == "system"), None))

    def test_seat_that_cannot_start_is_reported_and_worker_keeps_running(self):
        p = self.start_worker(THEBEES_COORDINATOR="coord", THEBEES_SEAT_CMD="/nonexistent/seat-binary")
        self.thebees("send", "--from", "coord", "--to", "w1", "go")
        post = self.system_post()
        self.assertEqual(post["to"], "coord")
        self.assertIn("FileNotFoundError", post["body"])
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.assertIsNone(p.poll())

    def system_posts(self):
        return [p for p in self.posts() if p.get("kind") == "system"]

    def reply_containing(self, text):
        return self.wait_for(lambda: next((p for p in self.posts() if p["from"] == "w1" and text in p["body"]), None))

    def test_silent_seat_is_killed_reported_once_and_the_worker_takes_the_next_message(self):
        p = self.start_worker(THEBEES_COORDINATOR="coord", THEBEES_SEAT_TIMEOUT="1")
        self.thebees("send", "--from", "coord", "--to", "w1", "SLEEP now")
        body = self.system_post()["body"]
        self.assertIn("exited 124", body)
        self.assertIn("printed nothing for 1s (THEBEES_SEAT_TIMEOUT)", body)
        self.wait_for(lambda: not pid_alive(self.seat_calls()[0]["pid"]))
        self.thebees("send", "--from", "coord", "--to", "w1", "second message")
        self.wait_for(lambda: any(p["body"] == "ack" for p in self.posts()))
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.assertIsNone(p.poll())
        self.assertEqual(len(self.system_posts()), 1)

    def test_a_seat_that_keeps_printing_outlives_the_limit(self):
        self.start_worker(THEBEES_COORDINATOR="coord", THEBEES_SEAT_TIMEOUT="0.8")
        self.thebees("send", "--from", "coord", "--to", "w1", "STEADY")
        self.reply_containing("steady work finished")
        self.assertEqual(self.system_posts(), [])

    def test_stderr_alone_counts_as_activity(self):
        self.start_worker(THEBEES_COORDINATOR="coord", THEBEES_SEAT_TIMEOUT="0.8")
        self.thebees("send", "--from", "coord", "--to", "w1", "CHATTER")
        self.reply_containing("steady work finished")
        self.assertEqual(self.system_posts(), [])

    def test_zero_disables_the_limit(self):
        self.start_worker(THEBEES_COORDINATOR="coord", THEBEES_SEAT_TIMEOUT="0")
        self.thebees("send", "--from", "coord", "--to", "w1", "QUIET")
        self.reply_containing("quiet work finished")
        self.assertEqual(self.system_posts(), [])

    def test_a_prompt_bigger_than_a_pipe_buffer_does_not_hang_a_seat_that_never_reads_it(self):
        self.start_worker(THEBEES_COORDINATOR="coord", THEBEES_SEAT_TIMEOUT="0", FAKE_NOREAD="1")
        self.thebees("send", "--from", "coord", "--to", "w1", "-", stdin="x" * 200_000)
        self.reply_containing("never read the prompt")
        self.assertEqual(self.system_posts(), [])

    def test_an_interrupted_worker_does_not_leave_its_seat_running(self):
        self.join_coordinator()
        self.thebees("join", "--as", "w1", "--replay", "--role", "worker", "--harness", "cmd")
        p = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "worker", "w1", "cmd"],
            env=dict(self.env, THEBEES_SEAT_TIMEOUT="0"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
        )
        self.procs.append(p)
        self.thebees("send", "--from", "coord", "--to", "w1", "SLEEP now")
        pid = self.wait_for(lambda: self.seat_calls() and self.seat_calls()[0]["pid"])
        p.send_signal(signal.SIGINT)
        p.wait(timeout=15)
        self.wait_for(lambda: not pid_alive(pid))

    def child_pid(self):
        path = self.log + ".child"
        self.wait_for(lambda: os.path.exists(path) and os.path.getsize(path))
        with open(path) as f:
            return int(f.read())

    def test_a_terminated_worker_kills_its_seat_and_hands_the_post_to_the_next_worker(self):
        p = self.start_worker(THEBEES_SEAT_TIMEOUT="0", TMPDIR=self.tmp)
        self.thebees("send", "--from", "coord", "--to", "w1", "CHILD then SLEEP")
        child = self.child_pid()
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=15), 128 + signal.SIGTERM)
        self.wait_for(lambda: not pid_alive(self.seat_calls()[0]["pid"]))
        self.wait_for(lambda: not pid_alive(child))
        self.assertEqual([n for n in os.listdir(self.tmp) if n.startswith("thebees-seat-")], [])
        self.start_worker(THEBEES_SEAT_TIMEOUT="0")
        self.wait_for(lambda: len(self.seat_calls()) == 2)
        self.assertIn("CHILD then SLEEP", self.seat_calls()[1]["prompt"])

    def test_a_terminated_worker_lets_its_seat_wrap_up_and_the_next_one_resumes_it(self):
        p = self.start_worker(THEBEES_SEAT_TIMEOUT="0")
        self.thebees("send", "--from", "coord", "--to", "w1", "INIT WRAPUP SLEEP")
        self.wait_for(lambda: self.member().get("model"))
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=15)
        self.assertTrue(os.path.exists(self.log + ".wrapped"))
        self.start_worker(THEBEES_SEAT_TIMEOUT="0")
        self.wait_for(lambda: len(self.seat_calls()) == 2)
        again = self.seat_calls()[1]
        self.assertEqual(again["session"], "s")
        self.assertIn("Your last turn on these posts was cut off", again["prompt"])

    def test_the_cut_off_warning_is_given_once(self):
        p = self.start_worker(THEBEES_SEAT_TIMEOUT="0")
        self.thebees("send", "--from", "coord", "--to", "w1", "SLEEP")
        self.wait_for(self.seat_calls)
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=15)
        self.r.set(store.k_cursor(self.room, "w1"), self.r.xrevrange(store.k_stream(self.room), count=1)[0][0])
        again = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "worker", "w1", "cmd"],
            env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.procs.append(again)
        for n, body in enumerate(("first", "second"), start=2):
            self.thebees("send", "--from", "coord", "--to", "w1", body)
            self.wait_for(lambda: len(self.seat_calls()) == n)
        self.assertIn("was cut off", self.seat_calls()[1]["prompt"])
        self.assertNotIn("was cut off", self.seat_calls()[2]["prompt"])

    def test_a_seat_that_ignores_termination_is_killed(self):
        self.join_coordinator()
        self.thebees("join", "--as", "w1", "--replay", "--role", "worker", "--harness", "cmd")
        p = subprocess.Popen(
            [sys.executable, "-c",
             "from thebees import cli, worker; worker.STOP_GRACE_SECS = 0.4; raise SystemExit(cli.main())",
             "--url", URL, "--room", self.room, "worker", "w1", "cmd"],
            env=dict(self.env, THEBEES_SEAT_TIMEOUT="0"),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.procs.append(p)
        self.thebees("send", "--from", "coord", "--to", "w1", "STUBBORN SLEEP")
        pid = self.wait_for(lambda: self.seat_calls() and self.seat_calls()[0]["pid"])
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(timeout=20), 128 + signal.SIGTERM)
        self.wait_for(lambda: not pid_alive(pid))

    def test_an_idle_kill_takes_the_seats_children_too(self):
        self.start_worker(THEBEES_COORDINATOR="coord", THEBEES_SEAT_TIMEOUT="1")
        self.thebees("send", "--from", "coord", "--to", "w1", "CHILD then SLEEP")
        child = self.child_pid()
        self.system_post()
        self.wait_for(lambda: not pid_alive(child))

    def test_worker_done_report_remains_a_report_after_coordinator_promotion(self):
        self.thebees("join", "--as", "w9", "--role", "worker")
        report = self.thebees("send", "--from", "w9", "--kind", "done", "report")
        self.assertEqual(report.returncode, 0, report.stderr)
        self.thebees("join", "--as", "w9", "--role", "coordinator")
        worker = self.start_worker(THEBEES_COORDINATOR="coord")
        self.thebees("send", "--from", "coord", "--to", "w1", "keep working")
        self.wait_for(lambda: self.member().get("turns") == "1" or worker.poll() is not None, timeout=6)
        self.assertIsNone(worker.poll())
        self.assertIn("report", self.seat_calls()[0]["prompt"])

    def test_done_from_a_non_coordinator_does_not_retire(self):
        p = self.start_worker(THEBEES_COORDINATOR="coord")
        self.thebees("send", "--from", "w9", "--to", "all", "--kind", "done", "I declare victory")
        self.wait_for(lambda: self.member().get("turns") == "1")
        self.assertIsNone(p.poll())
        self.assertNotEqual(self.member()["state"], "retired")

    def test_replayed_done_from_an_earlier_run_is_skipped(self):
        self.join_coordinator()
        self.thebees("done", "--from", "coord", "old run over")
        self.thebees("send", "--from", "coord", "--to", "@w1", "new brief")
        p = self.start_worker(THEBEES_COORDINATOR="coord")
        self.wait_for(lambda: self.member().get("turns") == "1")
        self.assertIsNone(p.poll())
        self.assertIn("new brief", self.seat_calls()[0]["prompt"])

    def test_done_post_retires_the_worker(self):
        p = self.start_worker(THEBEES_COORDINATOR="coord")
        self.thebees("done", "--from", "coord", "Epic shipped: PR 63")
        self.assertEqual(p.wait(timeout=15), 0)
        self.assertEqual(self.member()["state"], "retired")
        self.assertEqual(self.member()["doing"], "Epic shipped: PR 63")

    def test_worker_fallback_preserves_shutdown_text_without_a_stop_signal(self):
        self.start_worker(FAKE_NO_POST="1", FAKE_FINAL_TEXT=f"  {store.SHUTDOWN}  ")
        self.thebees("send", "--from", "coord", "--to", "w1", "report sentinel")
        reply = self.wait_for(lambda: next((p for p in self.posts() if p["from"] == "w1"), None))
        self.assertEqual(reply["to"], "coord")
        self.assertEqual(reply["kind"], "auto")
        self.assertIn(store.SHUTDOWN, reply["body"])
        self.assertFalse(store.is_stop(reply))

    def test_worker_posts_final_text_when_seat_did_not_post(self):
        self.start_worker(FAKE_NO_POST="1")
        self.thebees("send", "--from", "coord", "--to", "w1", "quiet please")
        post = self.wait_for(lambda: next((p for p in self.posts() if p["from"] == "w1"), None))
        self.assertEqual(post["to"], "coord")
        self.assertEqual(post["body"], "final answer from the seat")

    def test_no_reply_suppresses_auto_post(self):
        self.start_worker(FAKE_SILENT="1")
        self.thebees("send", "--from", "coord", "--to", "w1", "PASS - no action needed")
        self.wait_for(lambda: self.member().get("turns") == "1")
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.assertEqual([p for p in self.posts() if p["from"] == "w1"], [])

    def test_two_seats_that_never_post_stop_after_one_echo(self):
        self.start_worker("w1", FAKE_NO_POST="1")
        self.start_worker("w2", FAKE_NO_POST="1")
        self.thebees("send", "--from", "w2", "--to", "w1", "are you done?")
        self.wait_for(lambda: len(self.seat_calls()) >= 2)
        time.sleep(0.6)
        self.assertEqual(len(self.seat_calls()), 2)
        replies = [(p["from"], p["to"], p["kind"]) for p in self.posts() if p["from"] in ("w1", "w2")][-2:]
        self.assertEqual([k for _, _, k in replies], ["auto", "echo"])

    def test_send_refuses_the_worker_kinds(self):
        for kind in ("auto", "echo"):
            res = self.thebees("send", "--from", "coord", "--to", "w1", "--kind", kind, "hi")
            self.assertEqual(res.returncode, 2)
            self.assertIn("reserved", res.stderr)
        self.assertEqual(self.posts(), [])

    def test_shutdown_posted_as_echo_still_stops_the_worker(self):
        p = self.start_worker()
        self.r.xadd(
            store.k_stream(self.room),
            {"from": "coord", "to": "all", "kind": "echo", "body": "__SHUTDOWN__", "topic": "", "reply_to": ""},
        )
        self.assertEqual(p.wait(timeout=20), 0)

    def test_second_worker_with_same_id_refuses(self):
        self.start_worker()
        self.wait_for(lambda: self.member().get("state") == "waiting")
        dup = subprocess.run(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "worker", "w1", "cmd"],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(dup.returncode, 3)
        self.assertIn("already running", dup.stderr)

    def test_recovery_after_crash_clears_crashed_doing(self):
        self.start_worker(THEBEES_COORDINATOR="coord")
        self.thebees("send", "--from", "coord", "--to", "w1", "CRASH please")
        self.system_post()
        self.wait_for(lambda: "crashed" in self.member().get("doing", ""))
        self.thebees("send", "--from", "coord", "--to", "w1", "try again")
        self.wait_for(lambda: self.member().get("turns") == "2")
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.assertEqual(self.member().get("doing"), "")

    def test_strips_cmux_env_and_shims_from_seat(self):
        shim_dir = "/tmp/example/.cmuxterm/cmux-cli-shims/A3FC0592"
        self.start_worker(
            CMUX_SURFACE_ID="A3FC0592-851C-40D7-BADF-28B97ECCCB22",
            CMUX_PANEL_ID="panel-1",
            PATH=f"{shim_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        )
        self.thebees("send", "--from", "coord", "--to", "w1", "ping")
        self.wait_for(lambda: self.member().get("turns") == "1")
        call = self.seat_calls()[0]
        self.assertEqual(call["cmux"], [])
        self.assertNotIn("cmux-cli-shims", call["path"])


if __name__ == "__main__":
    unittest.main()
