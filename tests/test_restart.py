"""Unit and Redis E2E tests for `thebees restart <seat>` (#58)."""
import contextlib
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import fakeredis

from thebees import board, cli, spawn, store, worker

try:
    from tests.test_worker_e2e import URL, ThebeesE2E, pid_alive, redis_up
except ModuleNotFoundError:
    from test_worker_e2e import URL, ThebeesE2E, pid_alive, redis_up

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESTART_SCRIPT = os.path.join(
    ROOT, ".agents", "skills", "thebees-worker-restart-in-place", "scripts", "restart-worker.sh",
)


class RestartUnitTests(unittest.TestCase):
    def test_parse_worker_cmd_recognizes_module_and_script_invocations(self):
        cmd = (
            "/usr/bin/python3 -m thebees --url redis://127.0.0.1:6379/0 --room demo "
            "worker auth-db codex --model gpt-5 --effort high --workspace '/tmp/my repo'"
        )
        info = spawn._parse_worker_cmd(cmd)
        self.assertEqual(
            info,
            {
                "agent": "auth-db",
                "harness": "codex",
                "room": "demo",
                "model": "gpt-5",
                "effort": "high",
                "workspace": "/tmp/my repo",
            },
        )
        script_info = spawn._parse_worker_cmd("/opt/bin/thebees --room=r2 worker v1 claude --effort=low")
        self.assertEqual(script_info["room"], "r2")
        self.assertEqual(script_info["agent"], "v1")
        self.assertEqual(script_info["harness"], "claude")
        self.assertEqual(script_info["effort"], "low")
        self.assertIsNone(spawn._parse_worker_cmd("sleep 60"))
        self.assertIsNone(spawn._parse_worker_cmd("/usr/bin/python3 -m http.server 8000"))

    def test_restart_refuses_inside_sandbox_before_connecting(self):
        args = SimpleNamespace(
            url="redis://127.0.0.1:6379/0", room="demo", agent="w1",
            force=False, timeout=1.0, confirm_timeout=5.0, json=False,
        )
        clean_env = {k: v for k, v in os.environ.items() if k not in ("THEBEES_AGENT", "SWARM_AGENT")}
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(spawn, "sandboxed", return_value=True),
            mock.patch.object(store, "connect") as connect,
        ):
            with self.assertRaises(SystemExit) as ctx:
                spawn.run_restart(args)
        self.assertEqual(ctx.exception.code, 4)
        connect.assert_not_called()

    def test_omp_reported_and_recorded_model_preserves_provider_prefix(self):
        # 1. reported_model combines provider + bare model when omp emits both
        msg_with_provider = {
            "type": "turn_end",
            "message": {"role": "assistant", "provider": "studio", "model": "DeepSeek-V4.1-Flash"},
        }
        self.assertEqual(worker.reported_model(msg_with_provider, None), "studio/DeepSeek-V4.1-Flash")

        # 2. Worker.record_model keeps self.model's <provider>/ prefix even when omp omits provider
        r = fakeredis.FakeRedis(decode_responses=True)
        w = object.__new__(worker.Worker)
        w.r = r
        w.room = "demo"
        w.agent = "executor"
        w.seat = {"kind": "omp", "local": True}
        w.model = "studio/DeepSeek-V4.1-Flash"
        w.codex_home = lambda: None
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as tmp:
            tmp.write(json.dumps({"type": "turn_end", "message": {"role": "assistant", "model": "DeepSeek-V4.1-Flash"}}) + "\n")
            path = tmp.name
        try:
            recorded = w.record_model(path)
        finally:
            os.unlink(path)
        self.assertEqual(recorded, "studio/DeepSeek-V4.1-Flash")
        self.assertEqual(r.hget(store.k_member("demo", "executor"), "model"), "studio/DeepSeek-V4.1-Flash")

    def test_restart_model_recovers_local_omp_provider_prefix(self):
        cfg = {
            "seats": {"omp-studio": {"kind": "omp", "local": True, "profile": "swarm-local"}},
            "models": [{"model": "studio/DeepSeek-V4.1-Flash", "index": 36, "seats": ["omp-studio"]}],
        }
        seat_cfg = cfg["seats"]["omp-studio"]
        # Recovers from running cmdline when Redis lost the prefix
        self.assertEqual(
            spawn._restart_model(
                cfg, "omp-studio", seat_cfg,
                {"model": "DeepSeek-V4.1-Flash"},
                {"model": "studio/DeepSeek-V4.1-Flash"},
            ),
            "studio/DeepSeek-V4.1-Flash",
        )
        # Recovers from config models even when process is already dead (empty cmd_info)
        self.assertEqual(
            spawn._restart_model(
                cfg, "omp-studio", seat_cfg,
                {"model": "DeepSeek-V4.1-Flash"},
                {},
            ),
            "studio/DeepSeek-V4.1-Flash",
        )


class RestartNamespaceTests(unittest.TestCase):
    """Per-prefix state roots, legacy stop sentinels, the worker lock, spawn refusal, and restart-worker.sh."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.stubs = []
        self.addCleanup(self._reap)

    def _reap(self):
        for proc in self.stubs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

    def _stub(self, script_name=None, *argv, env=None, interpreter=None):
        interpreter = interpreter or sys.executable
        if script_name:
            path = os.path.join(self.tmp, "bin", script_name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as handle:
                handle.write("import time\ntime.sleep(60)\n")
            cmd = [interpreter, path, *argv]
        else:
            cmd = [interpreter, "-c", "import time; time.sleep(60)", *argv]
        proc = subprocess.Popen(
            cmd, env=env or dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.stubs.append(proc)
        return proc

    def _pid_file(self, root, room, agent, pid):
        directory = os.path.join(root, room)
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, f"{agent}.pid"), "w") as handle:
            handle.write(str(pid))

    def _fake_bin(self, name, body):
        directory = os.path.join(self.tmp, "fakebin")
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, name)
        with open(path, "w") as handle:
            handle.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)
        return directory

    def _fake_redis_cli(self):
        return self._fake_bin(
            "redis-cli",
            'for arg in "$@"; do case $arg in state) echo waiting; exit 0 ;; esac; done\nexit 0\n',
        )

    def _script_env(self, **extra):
        env = {k: v for k, v in os.environ.items() if k not in ("THEBEES_STATE_DIR", "THEBEES_KEY_PREFIX")}
        env.update(XDG_STATE_HOME=self.tmp, **extra)
        return env

    def _custom_root(self, prefix):
        digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:12]
        return os.path.join(self.tmp, "thebees-prefixes", f"{prefix.lower()}-{digest}")

    def _run_script(self, room, seat, env):
        return subprocess.run(
            ["bash", RESTART_SCRIPT, room, seat, "--", "--harness", "cmd", "--role", "worker",
             "--model", "fake-1", "--workspace", self.tmp],
            capture_output=True, text=True, env=env,
        )

    def _stop(self, r, prefix):
        args = SimpleNamespace(room="r", agent="w", frm="coordinator", reason="", json=False)
        env = self._script_env(THEBEES_KEY_PREFIX=prefix)
        with mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_stop(r, args), 0)

    def test_stop_never_touches_a_legacy_sentinel_for_another_prefix_worker(self):
        legacy = os.path.join(self.tmp, "swarm")
        stub = self._stub("swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="swarm", THEBEES_KEY_PREFIX="team"),
        )
        self._pid_file(legacy, "r", "w", stub.pid)
        self._stop(fakeredis.FakeRedis(decode_responses=True), "team")
        self.assertTrue(os.path.exists(os.path.join(self._custom_root("team"), "r", "stop-w")))
        self.assertFalse(os.path.exists(os.path.join(legacy, "r", "stop-w")))

    def test_stop_writes_a_legacy_sentinel_for_a_matching_worker(self):
        legacy = os.path.join(self.tmp, "swarm")
        for program, target in (
            ("swarm", "thebees"), ("swarm", "team"), ("thebees", "thebees"), ("thebees", "team"),
        ):
            with self.subTest(program=program, target=target):
                if program == "swarm":
                    stub = self._stub("swarm", "--room", "r", "worker", "w", "cmd",
                        env=dict(os.environ, SWARM_KEY_PREFIX=target),
                    )
                else:
                    stub = self._stub(
                        "thebees", "--room", "r", "worker", "w", "cmd",
                        env=dict(os.environ, THEBEES_KEY_PREFIX=target),
                    )
                self._pid_file(legacy, "r", "w", stub.pid)
                self._stop(fakeredis.FakeRedis(decode_responses=True), target)
                self.assertTrue(os.path.exists(os.path.join(legacy, "r", "stop-w")))
                primary = os.path.join(self.tmp, "thebees") if target == "thebees" else self._custom_root(target)
                self.assertTrue(os.path.exists(os.path.join(primary, "r", "stop-w")))
                os.remove(os.path.join(legacy, "r", "stop-w"))
                stub.kill()
                stub.wait(timeout=5)
                self.stubs.remove(stub)

    def test_stop_keeps_the_shared_swarm_sentinel_for_another_prefix_worker(self):
        shared = os.path.join(self.tmp, "swarm")
        for owner, expected in (("team", False), ("swarm", True)):
            with self.subTest(owner=owner):
                stub = self._stub("swarm", "--room", "r", "worker", "w", "cmd",
                    env=dict(os.environ, SWARM_KEY_PREFIX=owner),
                )
                self._pid_file(shared, "r", "w", stub.pid)
                self._stop(fakeredis.FakeRedis(decode_responses=True), "swarm")
                self.assertEqual(os.path.exists(os.path.join(shared, "r", "stop-w")), expected)
                with contextlib.suppress(FileNotFoundError):
                    os.remove(os.path.join(shared, "r", "stop-w"))
                stub.kill()
                stub.wait(timeout=5)
                self.stubs.remove(stub)

    def test_stop_fails_closed_when_the_shared_pid_is_unreadable(self):
        shared = os.path.join(self.tmp, "swarm")
        stub = self._stub(
            "swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="team"),
        )
        self._pid_file(shared, "r", "w", stub.pid)
        r = fakeredis.FakeRedis(decode_responses=True)

        def stop(unreadable):
            command_patch = (
                mock.patch.object(spawn, "_process_command", return_value=None)
                if unreadable == "command" else contextlib.nullcontext()
            )
            with mock.patch.object(spawn, "_process_env", return_value=None), command_patch:
                self._stop(r, "swarm")

        for unreadable in ("env", "command"):
            with self.subTest(unreadable=unreadable):
                stop(unreadable)
                self.assertFalse(os.path.exists(os.path.join(shared, "r", "stop-w")), unreadable)
                r.hset(store.k_member("r", "w", prefix="swarm"), "worker_pid", str(stub.pid))
                stop(unreadable)
                self.assertTrue(os.path.exists(os.path.join(shared, "r", "stop-w")), unreadable)
                os.remove(os.path.join(shared, "r", "stop-w"))
                r.hdel(store.k_member("r", "w", prefix="swarm"), "worker_pid")

    def test_stop_fails_closed_when_the_shared_pidfile_is_unreadable(self):
        shared = os.path.join(self.tmp, "swarm")
        stub = self._stub(
            "swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="swarm"),
        )
        pid_path = os.path.join(shared, "r", "w.pid")
        self._pid_file(shared, "r", "w", stub.pid)
        os.chmod(pid_path, 0o000)
        self.addCleanup(os.chmod, pid_path, 0o600)
        r = fakeredis.FakeRedis(decode_responses=True)
        self._stop(r, "swarm")
        self.assertFalse(os.path.exists(os.path.join(shared, "r", "stop-w")))
        os.chmod(pid_path, 0o600)

    def test_board_writes_the_legacy_sentinel_for_a_matching_worker(self):
        legacy = os.path.join(self.tmp, "swarm")
        stub = self._stub("swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="thebees"),
        )
        self._pid_file(legacy, "r", "w", stub.pid)
        with mock.patch.dict(os.environ, self._script_env(), clear=True):
            board.write_stop_file("r", "w", "bye")
        self.assertTrue(os.path.exists(os.path.join(legacy, "r", "stop-w")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "thebees", "r", "stop-w")))

    def test_spawn_refuses_a_live_legacy_worker(self):
        legacy = os.path.join(self.tmp, "swarm")
        stub = self._stub("swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="thebees"),
        )
        self._pid_file(legacy, "r", "w", stub.pid)
        with mock.patch.dict(os.environ, self._script_env(), clear=True), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                spawn.refuse_if_running("r", "w")
        self.assertEqual(ctx.exception.code, 3)

    def test_worker_lock_refuses_a_live_legacy_worker(self):
        legacy = os.path.join(self.tmp, "swarm")
        stub = self._stub("swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="thebees"),
        )
        self._pid_file(legacy, "r", "w", stub.pid)
        locked = object.__new__(worker.Worker)
        locked.agent, locked.room = "w", "r"
        locked.state_dir = os.path.join(self.tmp, "thebees", "r")
        os.makedirs(locked.state_dir, exist_ok=True)
        locked.r = None
        with mock.patch.dict(os.environ, self._script_env(), clear=True), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                locked.lock()
        self.assertEqual(ctx.exception.code, 3)
        self.assertFalse(os.path.exists(os.path.join(locked.state_dir, "w.pid")))

    def test_run_restart_falls_back_to_the_legacy_pid(self):
        for program, prefix_var in (("swarm", "SWARM_KEY_PREFIX"), ("thebees", "THEBEES_KEY_PREFIX")):
            with self.subTest(program=program):
                legacy_pid = os.path.join(self.tmp, "swarm", "r", "w.pid")
                os.makedirs(os.path.dirname(legacy_pid), exist_ok=True)
                stub = self._stub(
                    program, "--room", "r", "worker", "w", "cmd",
                    env=dict(os.environ, **{prefix_var: "thebees"}),
                )
                with open(legacy_pid, "w") as handle:
                    handle.write(str(stub.pid))
                args = SimpleNamespace(
                    url="redis://127.0.0.1:6379/0", room="r", agent="w", force=False,
                    timeout=1.0, confirm_timeout=1.0, json=False,
                )
                r = mock.Mock()
                r.hgetall.return_value = {"state": "waiting", "harness": "cmd", "model": "fake-1"}
                r.hget.return_value = "waiting"
                r.smembers.return_value = set()
                proc = mock.Mock(pid=5252)
                with mock.patch.dict(os.environ, self._script_env(THEBEES_KEY_PREFIX="thebees"), clear=True), \
                        mock.patch.object(spawn, "refuse_if_worker", return_value=None), \
                        mock.patch.object(spawn, "refuse_if_sandboxed"), \
                        mock.patch.object(store, "connect", return_value=r), \
                        mock.patch.object(store, "moved_to", return_value="r"), \
                        mock.patch.object(spawn, "_read_pid_file", return_value=(None, os.path.join(self.tmp, "w.pid"), "no pid file")), \
                        mock.patch.object(spawn, "_verify_worker_pid", return_value=(True, {}, None)) as verify, \
                        mock.patch.object(spawn.thebees_config, "load", return_value={}), \
                        mock.patch.object(spawn.thebees_config, "seat", return_value={"harness": "cmd"}), \
                        mock.patch.object(spawn.local, "get_mode", return_value="all"), \
                        mock.patch.object(spawn, "join_or_rejoin"), \
                        mock.patch.object(spawn, "launch_worker", return_value=(proc, "log")), \
                        mock.patch.object(spawn, "_wait_for_restart_confirm", return_value=(True, "waiting", None)), \
                        mock.patch.object(spawn, "state_dir", return_value=self.tmp), \
                        mock.patch.object(spawn.os, "kill") as kill, \
                        mock.patch.object(spawn, "_wait_for_exit", return_value=True), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(spawn.run_restart(args), 0)
                verify.assert_called_once_with(r, stub.pid, "r", "w")
                self.assertIn(mock.call(stub.pid, signal.SIGTERM), kill.call_args_list)
                self.assertFalse(os.path.exists(legacy_pid))
                stub.kill()
                stub.wait(timeout=5)
                self.stubs.remove(stub)

    def test_restart_worker_script_accepts_an_interpreter_prefixed_legacy_worker(self):
        fakebin = self._fake_redis_cli()
        stub = self._stub(
            "swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="thebees"),
        )
        self._pid_file(os.path.join(self.tmp, "thebees"), "r", "w", stub.pid)
        env = self._script_env(THEBEES_KEY_PREFIX="thebees", PATH=fakebin + os.pathsep + os.environ.get("PATH", ""))
        res = self._run_script("r", "w", env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("respawn:", res.stdout)

    def test_restart_worker_script_falls_back_to_the_legacy_root_for_a_thebees_worker(self):
        fakebin = self._fake_redis_cli()
        stub = self._stub(
            "thebees", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, THEBEES_KEY_PREFIX="thebees"),
        )
        self._pid_file(os.path.join(self.tmp, "swarm"), "r", "w", stub.pid)
        env = self._script_env(THEBEES_KEY_PREFIX="thebees", PATH=fakebin + os.pathsep + os.environ.get("PATH", ""))
        res = self._run_script("r", "w", env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("respawn:", res.stdout)

    def test_restart_worker_script_accepts_a_room_named_worker(self):
        fakebin = self._fake_redis_cli()
        stub = self._stub(
            "thebees", "--room", "worker", "worker", "alice", "claude",
            env=dict(os.environ, THEBEES_KEY_PREFIX="thebees"),
        )
        self._pid_file(os.path.join(self.tmp, "thebees"), "worker", "alice", stub.pid)
        env = self._script_env(THEBEES_KEY_PREFIX="thebees", PATH=fakebin + os.pathsep + os.environ.get("PATH", ""))
        res = self._run_script("worker", "alice", env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("respawn:", res.stdout)

    def test_restart_worker_script_truncates_a_long_custom_prefix(self):
        prefix = "p" * 250
        fakebin = self._fake_redis_cli()
        stub = self._stub(
            "thebees", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, THEBEES_KEY_PREFIX=prefix),
        )
        digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:12]
        root = os.path.join(self.tmp, "thebees-prefixes", f"{prefix[:64]}-{digest}")
        self._pid_file(root, "r", "w", stub.pid)
        env = self._script_env(THEBEES_KEY_PREFIX=prefix, PATH=fakebin + os.pathsep + os.environ.get("PATH", ""))
        res = self._run_script("r", "w", env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("respawn:", res.stdout)

    def test_restart_worker_script_accepts_case_variant_python_and_bare_pypy(self):
        fakebin = self._fake_redis_cli()
        for name in ("Python", "pypy"):
            with self.subTest(interpreter=name):
                link = os.path.join(self.tmp, "interp", name)
                os.makedirs(os.path.dirname(link), exist_ok=True)
                if not os.path.exists(link):
                    os.symlink(sys.executable, link)
                stub = self._stub(
                    "thebees", "--room", "r", "worker", "w", "cmd",
                    env=dict(os.environ, THEBEES_KEY_PREFIX="thebees"),
                    interpreter=link,
                )
                self._pid_file(os.path.join(self.tmp, "thebees"), "r", "w", stub.pid)
                env = self._script_env(
                    THEBEES_KEY_PREFIX="thebees", PATH=fakebin + os.pathsep + os.environ.get("PATH", ""),
                )
                res = self._run_script("r", "w", env)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("respawn:", res.stdout)
                stub.kill()
                stub.wait(timeout=5)
                self.stubs.remove(stub)

    def test_restart_worker_script_refuses_a_legacy_worker_on_another_prefix(self):
        stub = self._stub("swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="swarm", THEBEES_KEY_PREFIX="bus"),
        )
        self._pid_file(self._custom_root("bus"), "r", "w", stub.pid)
        env = self._script_env(THEBEES_KEY_PREFIX="bus")
        res = self._run_script("r", "w", env)
        self.assertEqual(res.returncode, 1)
        self.assertIn("belongs to key prefix 'swarm', not 'bus'", res.stderr)

    def test_restart_worker_script_rejects_unrelated_tools(self):
        stub = self._stub(None)
        self._pid_file(os.path.join(self.tmp, "thebees"), "r", "w", stub.pid)
        for reported in (
            "mytool --dir /work/swarm --room r worker w cmd",
            "python3 -m other /work/swarm --room r worker w cmd",
        ):
            with self.subTest(command=reported):
                fakebin = self._fake_bin("ps", f'echo "{reported}"\n')
                env = self._script_env(PATH=fakebin + os.pathsep + os.environ.get("PATH", ""))
                res = self._run_script("r", "w", env)
                self.assertEqual(res.returncode, 1)
                self.assertIn("not a thebees/swarm worker", res.stderr)

    def test_restart_worker_script_rejects_attached_c_code(self):
        stub = self._stub(None)
        self._pid_file(os.path.join(self.tmp, "thebees"), "r", "w", stub.pid)
        reported = "python3 -c__import__('time').sleep(60) -m thebees --room r worker w cmd"
        fakebin = self._fake_bin("ps", f'echo "{reported}"\n')
        env = self._script_env(PATH=fakebin + os.pathsep + os.environ.get("PATH", ""))
        res = self._run_script("r", "w", env)
        self.assertEqual(res.returncode, 1)
        self.assertIn("not a thebees/swarm worker", res.stderr)

    @unittest.skipIf(os.path.exists("/proc/self/environ"), "needs an OS without readable /proc/<pid>/environ")
    def test_restart_worker_script_refuses_unreadable_env_without_a_recorded_pid(self):
        stub = self._stub(None)
        self._pid_file(self._custom_root("bus"), "r", "w", stub.pid)
        self._fake_bin("redis-cli", "exit 0\n")
        command = "/opt/bin/thebees --room r worker w cmd"
        for body in (
            f'echo "{command}"\n',
            'case " $* " in *" -Eww "*) '
            f'echo "{command} redis://h/0?db=0" ;; *) echo "{command}" ;; esac\n',
        ):
            with self.subTest(body=body):
                fakebin = self._fake_bin("ps", body)
                env = self._script_env(THEBEES_KEY_PREFIX="bus", PATH=fakebin + os.pathsep + os.environ.get("PATH", ""))
                res = self._run_script("r", "w", env)
                self.assertEqual(res.returncode, 1)
                self.assertIn("cannot confirm worker pid", res.stderr)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class ThebeesRestartE2E(ThebeesE2E):
    def setUp(self):
        super().setUp()
        self.pids = []
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        for pid in self.pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        super().tearDown()

    def _run_cli(self, *args, timeout=30):
        return subprocess.run(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, *args],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=timeout,
        )

    def spawn_seat(self, *args):
        res = self._run_cli("spawn", *args)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.pids.append(out["pid"])
        return out

    def test_restart_waiting_seat_preserves_flags_and_returns_to_waiting(self):
        ws = os.path.join(self.tmp, "work dir")
        os.makedirs(ws, exist_ok=True)
        first = self.spawn_seat(
            "--as", "w1", "--harness", "cmd", "--role", "worker",
            "--model", "fake-1", "--effort", "high",
            "--workspace", ws, "--group", "api", "--group", "db",
            "--track", "Auth", "--base", "origin/main", "--from", "lead",
        )
        self.wait_for(lambda: self.member("w1").get("state") == "waiting" and self._pid_on_disk("w1") == first["pid"])
        before = self.member("w1")
        self.assertEqual(before.get("effort"), "high")
        self.assertEqual(before.get("spawn_base"), "origin/main")
        self.assertEqual(before.get("spawn_coordinator"), "lead")

        res = self._run_cli("--json", "restart", "w1", "--confirm-timeout", "15")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.pids.append(out["pid"])

        self.assertEqual(out["old_pid"], first["pid"])
        self.assertNotEqual(out["pid"], first["pid"])
        self.assertFalse(pid_alive(first["pid"]))
        self.assertTrue(pid_alive(out["pid"]))
        self.assertEqual(self._pid_on_disk("w1"), out["pid"])
        self.assertEqual(out["state"], "waiting")
        self.assertEqual(out["harness"], "cmd")
        self.assertEqual(out["model"], "fake-1")
        self.assertEqual(out["effort"], "high")
        self.assertEqual(out["role"], "worker")
        self.assertEqual(out["workspace"], ws)
        self.assertEqual(out["groups"], ["api", "db"])

        after = self.member("w1")
        self.assertEqual(after.get("state"), "waiting")
        self.assertEqual(after.get("effort"), "high")
        self.assertEqual(after.get("track"), "Auth")
        self.assertEqual(after.get("spawn_base"), "origin/main")
        self.assertEqual(after.get("spawn_coordinator"), "lead")
        self.assertEqual(self.r.smembers(store.k_groups(self.room, "w1")), {"api", "db"})

        # Verify the respawned worker is genuinely alive and processes a new post.
        self.r.xadd(store.k_stream(self.room), store.make_fields("lead", "@w1", "ping after restart"))
        self.wait_for(lambda: self.member("w1").get("turns") == "1")
        self.assertIn("ping after restart", self.seat_calls()[-1]["prompt"])

    def test_restart_refuses_working_seat_without_force_and_allows_force(self):
        first = self.spawn_seat("--as", "w1", "--harness", "cmd", "--model", "fake-1")
        self.wait_for(lambda: self.member("w1").get("state") == "waiting" and self._pid_on_disk("w1") == first["pid"])
        # Freeze the worker so its loop cannot overwrite the state while restart checks it.
        os.kill(first["pid"], signal.SIGSTOP)
        self.addCleanup(lambda: os.kill(first["pid"], signal.SIGCONT) if pid_alive(first["pid"]) else None)
        self.r.hset(store.k_member(self.room, "w1"), "state", "working")

        refused = self._run_cli("restart", "w1")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("working", refused.stderr)
        self.assertIn("--force", refused.stderr)
        self.assertTrue(pid_alive(first["pid"]))
        self.assertEqual(self._pid_on_disk("w1"), first["pid"])

        os.kill(first["pid"], signal.SIGCONT)
        forced = self._run_cli("--json", "restart", "w1", "--force", "--confirm-timeout", "15")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        out = json.loads(forced.stdout)
        self.pids.append(out["pid"])
        self.assertNotEqual(out["pid"], first["pid"])
        self.assertFalse(pid_alive(first["pid"]))
        self.assertTrue(pid_alive(out["pid"]))
        self.assertEqual(out["state"], "waiting")

    def test_restart_reports_timeout_when_worker_ignores_sigterm_and_spawns_no_duplicate(self):
        # Launch a stub process whose command line identifies it as this room's worker and ignores SIGTERM.
        stub_script = os.path.join(self.tmp, "thebees")
        with open(stub_script, "w", encoding="utf-8") as handle:
            handle.write("import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)\n")
        stub = subprocess.Popen(
            [sys.executable, stub_script, "--room", self.room, "worker", "w-ign", "cmd"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=self.env,
        )
        self.procs.append(stub)
        store.join_member(self.r, self.room, "w-ign", role="worker", harness="cmd", model="fake-1")
        self.r.hset(store.k_member(self.room, "w-ign"), "state", "waiting")
        pid_path = self._pid_path("w-ign")
        os.makedirs(os.path.dirname(pid_path), exist_ok=True)
        with open(pid_path, "w", encoding="utf-8") as f:
            f.write(str(stub.pid))

        res = self._run_cli("restart", "w-ign", "--timeout", "0.4")
        self.assertEqual(res.returncode, 1)
        self.assertIn("did not exit", res.stderr)
        self.assertIn("not respawning", res.stderr)
        self.assertTrue(pid_alive(stub.pid))
        self.assertEqual(self._pid_on_disk("w-ign"), stub.pid)

    def test_restart_refuses_non_worker_recycled_pid(self):
        decoy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.procs.append(decoy)
        store.join_member(self.r, self.room, "w-decoy", role="worker", harness="cmd", model="fake-1")
        self.r.hset(store.k_member(self.room, "w-decoy"), "state", "waiting")
        pid_path = self._pid_path("w-decoy")
        os.makedirs(os.path.dirname(pid_path), exist_ok=True)
        with open(pid_path, "w", encoding="utf-8") as f:
            f.write(str(decoy.pid))

        res = self._run_cli("restart", "w-decoy")
        self.assertEqual(res.returncode, 1)
        self.assertIn("not a thebees worker", res.stderr)
        self.assertTrue(pid_alive(decoy.pid))

    def test_restart_recovers_effort_from_cmdline_when_missing_in_redis(self):
        first = self.spawn_seat("--as", "w1", "--harness", "cmd", "--model", "fake-1", "--effort", "medium")
        self.wait_for(lambda: self.member("w1").get("state") == "waiting" and self._pid_on_disk("w1") == first["pid"])
        # Simulate a pre-upgrade worker whose Redis member hash did not store `effort`.
        self.r.hdel(store.k_member(self.room, "w1"), "effort")

        res = self._run_cli("--json", "restart", "w1", "--confirm-timeout", "15")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.pids.append(out["pid"])
        self.assertEqual(out["effort"], "medium")
        self.assertEqual(self.member("w1").get("effort"), "medium")

    def _pid_path(self, agent):
        return os.path.join(self.env["THEBEES_STATE_DIR"], self.room, f"{agent}.pid")

    def _pid_on_disk(self, agent):
        path = self._pid_path(agent)
        try:
            with open(path, encoding="utf-8") as handle:
                return int(handle.read().strip())
        except (OSError, ValueError):
            return None


if __name__ == "__main__":
    unittest.main()
