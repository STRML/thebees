"""Unit tests for `thebees run` one-shot headroom-routed invocations."""
import io
import json
import os
import subprocess
import sys
import tempfile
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
        for bad in ("nan", "-1", "0", "inf"):
            args = self._parse("--harness", "cmd", "--workspace", self.tmp.name, "--timeout", bad, "hi")
            with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg):
                self.assertEqual(run_cmd.cmd_run(args), 2)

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


if __name__ == "__main__":
    unittest.main()
