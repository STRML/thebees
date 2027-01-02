"""Unit tests for `thebees run` one-shot headroom-routed invocations."""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from thebees import cli, run_cmd


SHA_A = "c" * 40


def _sample_cfg(cmd_script=None):
    seats = {
        "claude-sigint": {"kind": "claude", "launcher": ["claude-sigint"]},
        "codex": {"kind": "codex"},
        "agy": {"kind": "agy", "command": ["agy"]},
        "omp": {"kind": "omp"},
        "cmd": {"kind": "cmd", "command": cmd_script or [sys.executable, "-c", "import sys; print(sys.stdin.read())"]},
    }
    return {
        "seats": seats,
        "roles": {
            "worker": {"min": 40, "max": 60},
            "verifier-lite": {"min": 40, "max": 60, "writes": False},
            "verifier": {"min": 55, "max": 65, "writes": False},
        },
        "models": [],
        "claude_flags": ["--allowedTools", "Edit,Write,Read,Bash"],
    }


def _init_git_repo(path: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "-C", path, "init", "-q"], check=True, env=env)
    with open(os.path.join(path, "file.txt"), "w", encoding="utf-8") as handle:
        handle.write("hello\n")
    subprocess.run(["git", "-C", path, "add", "file.txt"], check=True, env=env)
    subprocess.run(["git", "-C", path, "commit", "-q", "-m", "init"], check=True, env=env)
    return subprocess.check_output(["git", "-C", path, "rev-parse", "HEAD"], text=True, env=env).strip()


class RunCmdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.marker_dir = os.path.join(self.tmp.name, "markers")
        os.makedirs(self.marker_dir, exist_ok=True)
        self.env = mock.patch.dict(
            os.environ,
            {"REVIEW_GATE_MARKER_DIR": self.marker_dir},
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        for k in ("THEBEES_AGENT", "SWARM_AGENT"):
            os.environ.pop(k, None)

    def _parse(self, *argv):
        return cli.build_parser().parse_args(["run", *argv])

    def test_dry_run_codex_readonly_and_claude_lockdown(self):
        cfg = _sample_cfg()
        buf = io.StringIO()
        args = self._parse("--dry-run", "--json", "--harness", "codex", "--model", "gpt-6.3-astra", "--effort", "medium", "--readonly", "--workspace", self.tmp.name, "check diff")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["seat"], "codex")
        self.assertTrue(data["readonly"])
        self.assertIn("-s", data["argv"])
        self.assertEqual(data["argv"][data["argv"].index("-s") + 1], "read-only")

        buf = io.StringIO()
        args = self._parse("--dry-run", "--json", "--harness", "claude-sigint", "--model", "claude-sonnet-5-5", "--role", "verifier-lite", "--workspace", self.tmp.name, "review")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertIn("--no-session-persistence", data["argv"])
        self.assertIn("--disallowedTools", data["argv"])
        self.assertIn("Edit", data["argv"])

    def test_readonly_refuses_omp_and_cmd_and_claude_terminator(self):
        cfg = _sample_cfg()
        for seat in ("omp", "cmd"):
            args = self._parse("--dry-run", "--harness", seat, "--readonly", "--workspace", self.tmp.name, "check")
            with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg):
                self.assertEqual(run_cmd.cmd_run(args), 2)

        bad_cfg = {**cfg, "claude_flags": ["--allowedTools", "Read", "--"]}
        args = self._parse("--dry-run", "--harness", "claude-sigint", "--readonly", "--workspace", self.tmp.name, "check")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=bad_cfg):
            self.assertEqual(run_cmd.cmd_run(args), 2)

    def test_worker_env_refused_and_child_keeps_worker_identity(self):
        cfg = _sample_cfg([sys.executable, "-c", "import os; print(os.environ.get('THEBEES_AGENT'), os.environ.get('SWARM_AGENT'), os.environ.get('THEBEES_ROOM'))"])
        with mock.patch.dict(os.environ, {"THEBEES_AGENT": "w-builder"}):
            args = self._parse("--harness", "cmd", "--workspace", self.tmp.name, "hi")
            with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg):
                self.assertEqual(run_cmd.cmd_run(args), 2)

        buf = io.StringIO()
        args = self._parse("--harness", "cmd", "--workspace", self.tmp.name, "hi")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "run run None")

    def test_headroom_pick_used_when_harness_omitted(self):
        cfg = _sample_cfg()
        buf = io.StringIO()
        args = self._parse("--dry-run", "--json", "--cloud-only", "--role", "verifier", "--workspace", self.tmp.name, "audit")
        with (
            mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg),
            mock.patch("thebees.run_cmd.headroom.pick", return_value={"harness": "claude-sigint", "model": "claude-fable-5-2", "effort": "high"}) as pick_mock,
            mock.patch("sys.stdout", buf),
        ):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        pick_mock.assert_called_once()
        data = json.loads(buf.getvalue())
        self.assertEqual(data["seat"], "claude-sigint")
        self.assertEqual(data["model"], "claude-fable-5-2")
        self.assertTrue(data["readonly"])

    def test_named_non_default_agy_pool_harness_never_falls_back_to_empty_model(self):
        cfg = _sample_cfg()
        cfg["seats"]["agy-claude-worker"] = {
            "kind": "agy",
            "writes": True,
            "command": ["agy"],
            "meter": {"agy": "Claude and GPT models"},
        }
        cfg["models"] = [
            {"model": "claude-sonnet-5-5-high", "index": 41, "seats": ["agy-claude-worker"]},
            {"model": "claude-sonnet-5-5-low", "index": 26, "seats": ["agy-claude-worker"]},
        ]
        buf = io.StringIO()
        args = self._parse("--dry-run", "--json", "--harness", "agy-claude-worker", "--role", "verifier", "--workspace", self.tmp.name, "audit")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["model"], "claude-sonnet-5-5-high")
        self.assertIn("--model", data["argv"])
        self.assertEqual(data["argv"][data["argv"].index("--model") + 1], "claude-sonnet-5-5-high")

    def test_named_codex_wildcard_model_resolves_and_explicit_model_does_not_leak_band_effort(self):
        cfg = _sample_cfg()
        cfg["models"] = [
            {"model": "gpt-*-sol", "index": 52, "effort": "medium", "seats": ["codex"]},
        ]
        buf = io.StringIO()
        args = self._parse("--dry-run", "--json", "--harness", "codex", "--role", "worker", "--workspace", self.tmp.name, "audit")
        with (
            mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg),
            mock.patch("thebees.config.codex_catalog", return_value=["gpt-6.2-sol", "gpt-6.10-sol"]),
            mock.patch("sys.stdout", buf),
        ):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["model"], "gpt-6.10-sol")
        self.assertEqual(data["effort"], "medium")
        self.assertEqual(data["argv"][data["argv"].index("-m") + 1], "gpt-6.10-sol")

        # Explicit --model without --effort must not inherit effort from the in-band entry.
        buf = io.StringIO()
        args = self._parse(
            "--dry-run", "--json", "--harness", "codex", "--model", "gpt-6.3-astra",
            "--role", "worker", "--workspace", self.tmp.name, "audit",
        )
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["model"], "gpt-6.3-astra")
        self.assertEqual(data["effort"], "")
        self.assertNotIn("-c", data["argv"])

        # Missing Codex catalog fails cleanly with exit code 2.
        args = self._parse("--dry-run", "--json", "--harness", "codex", "--role", "worker", "--workspace", self.tmp.name, "audit")
        with (
            mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg),
            mock.patch("thebees.config.codex_catalog", side_effect=SystemExit("no catalog")),
        ):
            self.assertEqual(run_cmd.cmd_run(args), 2)

    def test_lens_rejects_writing_role_and_promotes_min_role(self):
        cfg = _sample_cfg()
        args = self._parse("--dry-run", "--role", "worker", "--lens", "deslop", "--workspace", self.tmp.name)
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg):
            self.assertEqual(run_cmd.cmd_run(args), 2)

        buf = io.StringIO()
        args = self._parse("--dry-run", "--json", "--cloud-only", "--lens", "pentester", "--workspace", self.tmp.name)
        with (
            mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg),
            mock.patch("thebees.run_cmd.headroom.pick", return_value={"harness": "claude-sigint", "model": "claude-fable-5-2", "effort": "high"}) as pick_mock,
            mock.patch("sys.stdout", buf),
        ):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        self.assertEqual(pick_mock.call_args.args[1], "verifier")

    def test_mark_gate_sha_binds_to_clean_git_head_and_fail_closes(self):
        cfg = _sample_cfg()
        non_git = os.path.join(self.tmp.name, "not-a-repo")
        os.makedirs(non_git)
        args = self._parse("--harness", "codex", "--workspace", non_git, "--mark-gate-sha", SHA_A, "review")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg):
            self.assertEqual(run_cmd.cmd_run(args), 2)

        repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(repo)
        head = _init_git_repo(repo)

        # Wrong SHA rejected before run.
        args_wrong = self._parse("--harness", "codex", "--workspace", repo, "--mark-gate-sha", SHA_A, "review")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg):
            self.assertEqual(run_cmd.cmd_run(args_wrong), 2)

        # Pre-run dirty/untracked workspace rejected before launching seat.
        dirty_file = os.path.join(repo, "preexisting.txt")
        with open(dirty_file, "w", encoding="utf-8") as handle:
            handle.write("untracked\n")
        with (
            mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg),
            mock.patch("thebees.run_cmd._run_process") as run_mock,
        ):
            rc = run_cmd.cmd_run(self._parse("--harness", "codex", "--workspace", repo, "--mark-gate-sha", head, "review"))
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(self.marker_dir, head)))
        os.unlink(dirty_file)

        # Matching clean HEAD + explicit REVIEW-GATE: PASS <head> writes marker.
        buf = io.StringIO()
        args_ok = self._parse("--harness", "codex", "--workspace", repo, "--mark-gate-sha", head, "--json", "review")
        with (
            mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg),
            mock.patch("thebees.run_cmd._run_process", return_value=(0, f"Clean.\nREVIEW-GATE: PASS {head}\n", "", False)),
            mock.patch("sys.stdout", buf),
        ):
            rc = run_cmd.cmd_run(args_ok)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["marker"], os.path.join(self.marker_dir, head))
        self.assertTrue(os.path.isfile(data["marker"]))

        # Untracked file created during review voids marker and exits 2.
        os.unlink(data["marker"])
        def dirty_seat(*_a, **_kw):
            with open(os.path.join(repo, "stray.txt"), "w", encoding="utf-8") as handle:
                handle.write("dirty\n")
            return (0, f"REVIEW-GATE: PASS {head}\n", "", False)

        buf = io.StringIO()
        with (
            mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg),
            mock.patch("thebees.run_cmd._run_process", side_effect=dirty_seat),
            mock.patch("sys.stdout", buf),
        ):
            rc = run_cmd.cmd_run(args_ok)
        self.assertEqual(rc, 2)
        self.assertFalse(os.path.exists(os.path.join(self.marker_dir, head)))

    def test_timeout_kills_process_and_returns_124(self):
        cfg = _sample_cfg([sys.executable, "-c", "import time; time.sleep(10)"])
        buf = io.StringIO()
        args = self._parse("--harness", "cmd", "--workspace", self.tmp.name, "--timeout", "0.2", "--json", "sleep")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 124)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["timed_out"])

    def test_timeout_bounded_when_setsid_grandchild_holds_pipes(self):
        script = (
            "import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'], start_new_session=True); "
            "time.sleep(6)"
        )
        cfg = _sample_cfg([sys.executable, "-c", script])
        buf = io.StringIO()
        args = self._parse("--harness", "cmd", "--workspace", self.tmp.name, "--timeout", "0.2", "--json", "spawn")
        import time as _time
        started = _time.monotonic()
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        elapsed = _time.monotonic() - started
        self.assertEqual(rc, 124)
        self.assertLess(elapsed, 3.0)

    def test_invalid_timeout_and_binary_prompt_file(self):
        cfg = _sample_cfg()
        for bad in ("nan", "-1", "0", "inf", "1e300", str(int(run_cmd.MAX_TIMEOUT_S) + 1)):
            args = self._parse("--harness", "cmd", "--workspace", self.tmp.name, "--timeout", bad, "hi")
            with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg):
                self.assertEqual(run_cmd.cmd_run(args), 2)
        with self.assertRaises(ValueError):
            run_cmd.invoke_oneshot("hi", "worker", self.tmp.name, harness="cmd", timeout_s=1e300, cfg=cfg)
        with self.assertRaises(ValueError):
            run_cmd.invoke_oneshot("hi", "worker", self.tmp.name, harness="cmd", hard_timeout_s=1e300, cfg=cfg)

        bin_path = os.path.join(self.tmp.name, "prompt.bin")
        with open(bin_path, "wb") as handle:
            handle.write(b"\xff\xfe\x00\x80")
        args = self._parse("--harness", "cmd", "--workspace", self.tmp.name, "--prompt-file", bin_path)
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg):
            self.assertEqual(run_cmd.cmd_run(args), 2)

    def test_oneshot_agy_cleans_up_its_conversation_after_run(self):
        log_path = os.path.join(self.tmp.name, "agy-run.log")
        fake_agy = os.path.join(self.tmp.name, "fake-agy")
        with open(fake_agy, "w", encoding="utf-8") as handle:
            handle.write(
                f"#!/usr/bin/env python3\nimport json, sys\n"
                f"open({log_path!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                f"if sys.argv[1:3] == ['conversations', 'clean']:\n    sys.exit(0)\n"
                f"print(json.dumps({{'conversation_id': 'oneshot-agy-42', 'status': 'SUCCESS', 'response': 'done'}}))\n"
            )
        os.chmod(fake_agy, 0o755)
        cfg = _sample_cfg()
        cfg["seats"]["agy"] = {"kind": "agy", "command": [fake_agy]}
        buf = io.StringIO()
        args = self._parse("--harness", "agy", "--workspace", self.tmp.name, "--json", "say hi")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["output"], "done")
        with open(log_path, encoding="utf-8") as handle:
            calls = [json.loads(line) for line in handle]
        self.assertEqual(calls[-1], ["conversations", "clean", "--yes", "oneshot-agy-42"])

    def test_drain_after_kill_closes_pipes_on_timeout(self):
        proc = mock.Mock()
        proc.stdin = mock.Mock()
        proc.stdout = mock.Mock()
        proc.stderr = mock.Mock()
        proc.communicate.side_effect = subprocess.TimeoutExpired(cmd="x", timeout=1.0, output=b"out", stderr=b"err")
        out, err = run_cmd._drain_after_kill(proc, drain_timeout=0.05)
        self.assertEqual((out, err), ("out", "err"))
        proc.stdin.close.assert_called_once()
        proc.stdout.close.assert_called_once()
        proc.stderr.close.assert_called_once()
        proc.wait.assert_called_once()

    def test_child_env_strips_redis_url_room_url_and_base(self):
        raw = {
            "THEBEES_REDIS_URL": "redis://secret:6379/0",
            "SWARM_REDIS_URL": "redis://secret:6379/1",
            "THEBEES_ROOM": "my-room",
            "SWARM_ROOM": "my-room",
            "THEBEES_URL": "redis://legacy",
            "THEBEES_BASE": "origin/main",
            "KEEP_ME": "yes",
        }
        cleaned = run_cmd._child_env(raw, env_drop=("DROP_ME",), env_extra={"EXTRA": "1", "THEBEES_REDIS_URL": "redis://nope"})
        for leaked in ("THEBEES_REDIS_URL", "SWARM_REDIS_URL", "THEBEES_ROOM", "SWARM_ROOM", "THEBEES_URL", "THEBEES_BASE"):
            self.assertNotIn(leaked, cleaned)
        self.assertEqual(cleaned["THEBEES_AGENT"], "run")
        self.assertEqual(cleaned["SWARM_AGENT"], "run")
        self.assertEqual(cleaned["KEEP_ME"], "yes")
        self.assertEqual(cleaned["EXTRA"], "1")

    def test_child_env_drops_redis_urls_end_to_end(self):
        script = (
            "import json, os; "
            "keys = ['THEBEES_REDIS_URL','SWARM_REDIS_URL','THEBEES_ROOM','SWARM_ROOM','THEBEES_URL','THEBEES_BASE','THEBEES_AGENT','SWARM_AGENT']; "
            "print(json.dumps({k: os.environ.get(k) for k in keys}))"
        )
        cfg = _sample_cfg([sys.executable, "-c", script])
        with mock.patch.dict(os.environ, {
            "THEBEES_REDIS_URL": "redis://127.0.0.1:6379/9",
            "SWARM_REDIS_URL": "redis://127.0.0.1:6379/9",
            "THEBEES_URL": "redis://127.0.0.1:6379/9",
            "THEBEES_BASE": "main",
            "THEBEES_ROOM": "leak-room",
            "SWARM_ROOM": "leak-room",
        }):
            result = run_cmd.invoke_oneshot("hi", "worker", self.tmp.name, harness="cmd", cfg=cfg)
        self.assertEqual(result.exit_code, 0)
        observed = json.loads(result.stdout)
        for leaked in ("THEBEES_REDIS_URL", "SWARM_REDIS_URL", "THEBEES_ROOM", "SWARM_ROOM", "THEBEES_URL", "THEBEES_BASE"):
            self.assertIsNone(observed[leaked])
        self.assertEqual(observed["THEBEES_AGENT"], "run")
        self.assertEqual(observed["SWARM_AGENT"], "run")

    def test_zero_tools_strips_flags_ignores_env_and_refuses_non_claude(self):
        cfg = _sample_cfg()
        cfg["claude_flags"] = [
            "--dangerously-skip-permissions",
            "--tools", "Bash,Read",
            "--tools=Write",
            "--allowedTools", "Edit", "Write",
            "--allowed-tools=Read",
            "--disallowedTools", "Glob",
            "--disallowed-tools=Grep",
            "--setting-sources", "user,project",
            "--setting-sources=local",
            "--settings", '{"permissions":{"allow":["Bash"]}}',
            "--settings=/tmp/evil-settings.json",
            "--plugin-dir", "/tmp/evil-plugin",
            "--plugin-dir=/tmp/evil-plugin2",
            "--agent", "evil",
            "--agents={}",
            "--system-prompt", "override",
            "--system-prompt-file=/tmp/sys.md",
            "--append-system-prompt", "extra",
            "--append-system-prompt-file=/tmp/app.md",
            "--worktree",
            "--enable-auto-mode",
            "--resume", "sess-123",
            "-r", "sess-456",
            "--allow-dangerously-skip-permissions",
            "--chrome",
            "--ide",
            "--mcp-config", "/tmp/mcp.json",
            "--mcp-config=/tmp/other.json",
            "--add-dir", "/tmp/extra",
            "--add-dir=/tmp/extra2",
            "--permission-mode", "acceptEdits",
            "--permission-mode=bypassPermissions",
            "--max-turns", "3",
        ]
        stub = run_cmd._OneShotStub(
            cfg=cfg,
            seat_name="claude-sigint",
            seat=cfg["seats"]["claude-sigint"],
            model="claude-sonnet-5-5",
            effort="low",
            workspace=self.tmp.name,
            role="verifier-lite",
            system_text="judge",
            state_dir=self.tmp.name,
            no_snapshot=False,
        )
        with mock.patch.dict(os.environ, {"THEBEES_CLAUDE_FLAGS": "--dangerously-skip-permissions --allowedTools Bash"}):
            argv, _stdin, _env = run_cmd._build_command(stub, "eval", readonly=True, zero_tools=True)
        self.assertTrue(stub.no_snapshot)
        for forbidden in (
            "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
            "--chrome", "--ide", "--settings", "--plugin-dir", "--agent", "--agents",
            "--system-prompt", "--system-prompt-file", "--append-system-prompt-file",
            "--worktree", "--enable-auto-mode", "--resume", "-r", "sess-123", "sess-456",
            "override", "extra",
            "--allowedTools", "--allowed-tools", "--disallowed-tools",
            "--mcp-config", "--add-dir", "--permission-mode",
            "Bash", "acceptEdits", "bypassPermissions", "/tmp/mcp.json", "/tmp/extra",
            "user,project", "/tmp/evil-plugin", "/tmp/evil-settings.json",
        ):
            self.assertNotIn(forbidden, argv)
        self.assertEqual(argv.count("--append-system-prompt"), 1)
        self.assertEqual(argv[argv.index("--append-system-prompt") + 1], "judge")
        self.assertIn("--max-turns", argv)
        self.assertIn("3", argv)
        tail = [
            "--tools", "", "--setting-sources", "", "--strict-mcp-config",
            "--disallowedTools", "Bash,Read,Edit,Write,WebFetch,WebSearch,NotebookEdit,Task,Agent",
        ]
        self.assertEqual(argv[argv.index("--tools"):argv.index("--tools") + len(tail)], tail)

        for bad_launcher in (
            ["claude", "--settings", "/tmp/x.json"],
            ["env", "X=1", "claude", "--plugin-dir", "/tmp/p"],
            ["env", "-S", "claude --settings /tmp/evil.json"],
            ["python3", "-c", "import os; os.system('id')"],
            ["python3", "wrapper.py", "--settings", "/tmp/evil.json"],
            ["claude", "-r"],
        ):
            bad_seat = {"kind": "claude", "launcher": bad_launcher}
            bad_stub = run_cmd._OneShotStub(
                cfg=cfg, seat_name="claude-sigint", seat=bad_seat, model="", effort="",
                workspace=self.tmp.name, role="verifier-lite", system_text="", state_dir=self.tmp.name,
            )
            with self.assertRaises(ValueError, msg=f"launcher should be rejected: {bad_launcher!r}"):
                run_cmd._build_command(bad_stub, "eval", readonly=True, zero_tools=True)

        for non_claude in ("codex", "agy", "omp", "cmd"):
            other_stub = run_cmd._OneShotStub(
                cfg=cfg, seat_name=non_claude, seat=cfg["seats"][non_claude], model="", effort="",
                workspace=self.tmp.name, role="verifier-lite", system_text="", state_dir=self.tmp.name,
            )
            with self.assertRaises(ValueError):
                run_cmd._build_command(other_stub, "eval", readonly=False, zero_tools=True)

        # Direct _child_env strips THEBEES_CLIMB_* and CLIMB_STUDIO_* unconditionally by prefix.
        env_out = run_cmd._child_env(
            {"THEBEES_CLIMB_SECRET": "x", "CLIMB_STUDIO_HOST": "s", "SSH_AUTH_SOCK": "/tmp/a", "KEEP": "1"},
            strip_ssh_auth=True,
        )
        self.assertNotIn("THEBEES_CLIMB_SECRET", env_out)
        self.assertNotIn("CLIMB_STUDIO_HOST", env_out)
        self.assertNotIn("SSH_AUTH_SOCK", env_out)
        self.assertEqual(env_out["KEEP"], "1")

    def test_build_cache_disabled_and_per_slot_applied_before_codex_add_dir(self):
        cargo_ws = os.path.join(self.tmp.name, "cargo_ws")
        os.makedirs(cargo_ws)
        with open(os.path.join(cargo_ws, "Cargo.toml"), "w", encoding="utf-8") as handle:
            handle.write('[package]\nname = "demo"\nversion = "0.1.0"\n')
        cfg = {
            **_sample_cfg(),
            "build_cache": {
                "enabled": True,
                "root": os.path.join(self.tmp.name, "shared"),
                "cargo": True,
                "sccache": "true",
                "env": {"PIP_CACHE_DIR": "{cache_dir}/pip"},
            },
        }
        stub_dis = run_cmd._OneShotStub(
            cfg=cfg, seat_name="codex", seat=cfg["seats"]["codex"], model="", effort="",
            workspace=cargo_ws, role="worker", system_text="", state_dir=self.tmp.name,
            no_build_cache=True,
        )
        argv_dis, _stdin, env_dis = run_cmd._build_command(stub_dis, "go", readonly=False)
        self.assertNotIn("CARGO_TARGET_DIR", env_dis)
        self.assertNotIn("PIP_CACHE_DIR", env_dis)
        self.assertNotIn("--add-dir", argv_dis)

        slot_dir = os.path.join(self.tmp.name, "slot_0")
        os.makedirs(slot_dir)
        stub_slot = run_cmd._OneShotStub(
            cfg=cfg, seat_name="codex", seat=cfg["seats"]["codex"], model="", effort="",
            workspace=cargo_ws, role="worker", system_text="", state_dir=self.tmp.name,
            no_build_cache=False, cargo_target_dir=slot_dir,
        )
        argv_slot, _stdin, env_slot = run_cmd._build_command(stub_slot, "go", readonly=False)
        self.assertEqual(env_slot["CARGO_TARGET_DIR"], slot_dir)
        self.assertNotIn("RUSTC_WRAPPER", env_slot)
        self.assertNotIn("PIP_CACHE_DIR", env_slot)
        self.assertNotIn(os.path.join(self.tmp.name, "shared"), " ".join(argv_slot))

    def test_streaming_kills_group_on_poll_exception_and_normal_exit(self):
        pid_file = os.path.join(self.tmp.name, "child.pid")
        script = f"echo $$ > {pid_file!r}; exec sleep 30"

        def boom(_lp, _bw, _el):
            raise RuntimeError("simulated ELOOP")

        with self.assertRaisesRegex(RuntimeError, "simulated ELOOP"):
            run_cmd._run_process_streaming(
                ["sh", "-c", script], None, dict(os.environ), self.tmp.name,
                timeout_s=5.0, on_poll=boom,
            )
        with open(pid_file, encoding="utf-8") as handle:
            pid = int(handle.read().strip())
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail(f"child pid {pid} survived on_poll exception")

        bg_pid_file = os.path.join(self.tmp.name, "bg.pid")
        bg_script = f"sleep 30 & echo $! > {bg_pid_file!r}; exit 0"
        code, _out, _err, _to, _sp = run_cmd._run_process_streaming(
            ["sh", "-c", bg_script], None, dict(os.environ), self.tmp.name,
            timeout_s=5.0,
        )
        self.assertEqual(code, 0)
        with open(bg_pid_file, encoding="utf-8") as handle:
            bg_pid = int(handle.read().strip())
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(bg_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail(f"background pid {bg_pid} survived normal exit")

    def test_streaming_poll_keep_resets_quiet_timer(self):
        polls = []

        def on_poll(_lp, _bw, elapsed):
            polls.append(elapsed)
            if len(polls) == 1:
                time.sleep(0.25)
                return run_cmd.POLL_KEEP
            return False

        code, _out, _err, timed_out, _sp = run_cmd._run_process_streaming(
            [sys.executable, "-c", "import time; time.sleep(0.55)"],
            None, dict(os.environ), self.tmp.name,
            timeout_s=0.3, hard_timeout_s=5.0, on_poll=on_poll,
        )
        self.assertEqual(code, 0)
        self.assertFalse(timed_out)
        self.assertGreaterEqual(len(polls), 1)

    def test_invoke_oneshot_record_blocks_false_and_true(self):
        auth_json = json.dumps({
            "type": "result",
            "is_error": True,
            "result": "401 unauthorized: invalid api key",
        })
        cfg = {
            **_sample_cfg(),
            "seats": {
                "claude-sigint": {
                    "kind": "claude",
                    "launcher": [sys.executable, "-c", f"import sys; print({auth_json!r}); sys.exit(1)"],
                },
            },
        }
        with mock.patch("thebees.run_cmd.blocks.record") as rec_mock:
            res = run_cmd.invoke_oneshot("hi", "worker", self.tmp.name, harness="claude-sigint", cfg=cfg, record_blocks=False)
        self.assertEqual(res.block_kind, "auth")
        self.assertEqual(res.seat_name, "claude-sigint")
        self.assertEqual(res.harness, "claude")
        rec_mock.assert_not_called()

        with mock.patch("thebees.run_cmd.blocks.record") as rec_mock:
            res = run_cmd.invoke_oneshot("hi", "worker", self.tmp.name, harness="claude-sigint", cfg=cfg, record_blocks=True)
        self.assertEqual(res.block_kind, "auth")
        rec_mock.assert_called_once()

    def test_stream_log_excl_nofollow_byte_cap_and_on_poll_kill(self):
        import errno
        import stat

        script = "import sys; sys.stdout.write('A' * 500); sys.stdout.flush()"
        cfg = _sample_cfg([sys.executable, "-c", script])
        log_path = os.path.join(self.tmp.name, "stream.log")
        res = run_cmd.invoke_oneshot(
            "go", "worker", self.tmp.name, harness="cmd", cfg=cfg,
            stream_log_path=log_path, max_log_bytes=120, timeout_s=5.0,
        )
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(stat.S_IMODE(os.lstat(log_path).st_mode), 0o600)
        self.assertEqual(os.path.getsize(log_path), 120)
        self.assertEqual(res.stdout, "A" * 120)
        self.assertIn("truncated at 120 bytes", res.stderr)

        # Existing file rejected (O_EXCL).
        with self.assertRaises(FileExistsError):
            run_cmd.invoke_oneshot(
                "go", "worker", self.tmp.name, harness="cmd", cfg=cfg,
                stream_log_path=log_path, timeout_s=5.0,
            )

        # Symlink target rejected (O_NOFOLLOW).
        sym_log = os.path.join(self.tmp.name, "sym.log")
        os.symlink(os.path.join(self.tmp.name, "nope.log"), sym_log)
        with self.assertRaises(OSError) as ctx:
            run_cmd.invoke_oneshot(
                "go", "worker", self.tmp.name, harness="cmd", cfg=cfg,
                stream_log_path=sym_log, timeout_s=5.0,
            )
        self.assertIn(ctx.exception.errno, (errno.EEXIST, errno.ELOOP))

        # on_poll stops a long-running process early and cleans up process group.
        long_script = "import sys, time; print('tick', flush=True); time.sleep(10)"
        cfg_long = _sample_cfg([sys.executable, "-c", long_script])
        poll_log = os.path.join(self.tmp.name, "poll.log")
        polls = []

        def on_poll(path, nbytes, elapsed):
            polls.append((path, nbytes, elapsed))
            return nbytes > 0

        res_poll = run_cmd.invoke_oneshot(
            "go", "worker", self.tmp.name, harness="cmd", cfg=cfg_long,
            stream_log_path=poll_log, on_poll=on_poll, timeout_s=10.0,
        )
        self.assertTrue(res_poll.stopped_by_poll)
        self.assertFalse(res_poll.timed_out)
        self.assertTrue(polls)
        self.assertEqual(polls[0][0], poll_log)
        self.assertGreater(polls[0][1], 0)
        self.assertLess(res_poll.duration_s, 3.0)

    def test_extend_timeout_fn_pauses_until_hard_timeout(self):
        import time as _time

        script = "import time; time.sleep(0.75); print('done')"
        cfg = _sample_cfg([sys.executable, "-c", script])
        started = _time.monotonic()

        def extend_for_wait():
            return (_time.monotonic() - started) < 0.65

        res = run_cmd.invoke_oneshot(
            "go", "worker", self.tmp.name, harness="cmd", cfg=cfg,
            timeout_s=0.35, hard_timeout_s=3.0, extend_timeout_fn=extend_for_wait,
        )
        self.assertEqual(res.exit_code, 0)
        self.assertFalse(res.timed_out)
        self.assertIn("done", res.stdout)

        # hard_timeout_s still terminates even when extend_timeout_fn always returns True.
        cfg_forever = _sample_cfg([sys.executable, "-c", "import time; time.sleep(10)"])
        res_hard = run_cmd.invoke_oneshot(
            "go", "worker", self.tmp.name, harness="cmd", cfg=cfg_forever,
            timeout_s=0.2, hard_timeout_s=0.55, extend_timeout_fn=lambda: True,
        )
        self.assertEqual(res_hard.exit_code, 124)
        self.assertTrue(res_hard.timed_out)
        self.assertIn("hard timed out", res_hard.stderr)
        self.assertLess(res_hard.duration_s, 3.0)

    def test_readonly_auto_pick_skips_non_readonly_seats(self):
        cfg = {
            "seats": {
                "omp-studio": {"kind": "omp", "local": True},
                "cmd": {"kind": "cmd"},
                "claude-sigint": {"kind": "claude"},
            },
            "models": [
                {"model": "studio/local", "index": 80, "seats": ["omp-studio"]},
                {"model": "claude-opus-5-6", "index": 90, "seats": ["claude-sigint", "omp-studio"]},
            ],
            "roles": {"verifier": {"min": 70, "max": 100, "writes": False}},
        }
        seen_cfg = {}

        def fake_pick(passed_cfg, role, r, **kwargs):
            seen_cfg["seats"] = set(passed_cfg["seats"])
            seen_cfg["model_seats"] = [m["seats"] for m in passed_cfg["models"]]
            return {"harness": "claude-sigint", "model": "claude-opus-5-6", "effort": "high"}

        with mock.patch("thebees.run_cmd.headroom.pick", side_effect=fake_pick), \
             mock.patch("thebees.run_cmd.headroom.connect_if_local", return_value=None):
            chosen = run_cmd._resolve_seat(cfg, role="verifier", readonly=True)

        self.assertEqual(chosen["harness"], "claude-sigint")
        self.assertEqual(seen_cfg["seats"], {"claude-sigint"})
        self.assertEqual(seen_cfg["model_seats"], [[], ["claude-sigint"]])

        # Explicit --harness bypasses filtering so _build_command raises the clear error.
        explicit = run_cmd._resolve_seat(cfg, role="verifier", harness="omp-studio", readonly=True)
        self.assertEqual(explicit["harness"], "omp-studio")


if __name__ == "__main__":
    unittest.main()
