"""End-to-end and integration tests for `thebees climb`."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from thebees import cli, climb, climb_cmd, panel, run_cmd, staging

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "climb_toy")
EVAL_TOY = os.path.join(FIXTURE_DIR, "eval_toy.py")
SCHEDULE_TOY = os.path.join(FIXTURE_DIR, "schedule.py")


def _fake_cfg(*, include_claude: bool = True, claude_name: str = "claude-main") -> dict:
    seats: dict[str, dict] = {
        "codex": {"kind": "codex", "pool": "codex"},
    }
    if include_claude:
        seats[claude_name] = {"kind": "claude", "pool": "claude"}
    return {
        "seats": seats,
        "unknown_score": 50.0,
        "roles": {
            "worker": {"band": ["codex"]},
            "verifier": {"band": [claude_name] if include_claude else ["codex"], "writes": False},
        },
        "claude_flags": [],
    }


def _oneshot_result(
    text: str,
    *,
    seat_name: str = "claude-main",
    harness: str = "claude",
    block_kind: str | None = None,
    exit_code: int = 0,
) -> run_cmd.OneShotResult:
    return run_cmd.OneShotResult(
        exit_code=exit_code,
        stdout=text,
        stderr="",
        parsed={"text": text},
        seat_name=seat_name,
        harness=harness,
        model="mock-model",
        duration_s=0.01,
        timed_out=False,
        stopped_by_poll=False,
        block_kind=block_kind,
    )


def _write_schedule(ws: str, score: float, complexity: int = 100, valid: bool = True) -> None:
    path = os.path.join(ws, "schedule.py")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(f"SCORE = {score!r}\nCOMPLEXITY = {int(complexity)!r}\nVALID = {valid!r}\nHELDOUT_DELTA = 0.5\n")


def _init_git_repo(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    shutil.copy2(SCHEDULE_TOY, os.path.join(path, "schedule.py"))
    with open(os.path.join(path, "other.txt"), "w", encoding="utf-8") as handle:
        handle.write("unchanged\n")
    for cmd in (
        ["init", "-b", "main"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test User"],
        ["add", "schedule.py", "other.txt"],
        ["commit", "-m", "initial"],
    ):
        res = panel.hardened_git(path, cmd)
        if res.returncode != 0:
            raise RuntimeError(f"git {cmd} failed: {res.stderr.decode('utf-8', 'replace')}")
    head = panel.hardened_git(path, ["rev-parse", "HEAD"])
    return head.stdout.decode("utf-8").strip()


def _capture_dispatch(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = climb_cmd.dispatch(argv)
    return rc, out.getvalue(), err.getvalue()


class ClimbBaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="thebees-climb-e2e-")
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state_dir, mode=0o700)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "THEBEES_STATE_DIR": self.state_dir,
                "THEBEES_CLIMB_SECRET": "must-not-leak",
            },
            clear=False,
        )
        self._env_patch.start()
        os.environ.pop("THEBEES_AGENT", None)
        os.environ.pop("SWARM_AGENT", None)
        os.environ.pop("THEBEES_CLIMB_WS", None)
        self.addCleanup(self._env_patch.stop)


class ClimbEndToEndTest(ClimbBaseTest):
    def test_full_lifecycle_parallel_cache_jitter_reset_heldout_stop_gc(self):
        repo = os.path.join(self.tmp.name, "repo")
        _init_git_repo(repo)
        rc, init_out, init_err = _capture_dispatch([
            "init",
            "--id", "e2e-climb",
            "--goal", "Optimize {KEEP} latency $123 cost_usd=9.99",
            "--keep", "schedule.py",
            "--eval-json", json.dumps([sys.executable, EVAL_TOY]),
            "--heldout-json", json.dumps([sys.executable, EVAL_TOY, "--heldout"]),
            "--min",
            "--unit", "ms",
            "--jitter-floor", "0.2",
            "--confirm-runs", "3",
            "--confirm-agg", "median",
            "--lane", "algo",
            "--lane", "layout",
            "--max-legs", "3",
            "--max-gpu-evals", "20",
            "--context-delta-tokens", "500",
            "--plateau-threshold", "80",
            "--build-cache", "per-slot",
            "--workspace", repo,
        ])
        self.assertEqual(rc, 0, init_err)
        init_data = json.loads(init_out)
        self.assertEqual(init_data["incumbent_score"], 10.0)
        self.assertEqual(init_data["gpu_evals_used"], 3)

        cdir = climb.climb_dir("e2e-climb")
        with open(os.path.join(cdir, "cache", "evals.jsonl"), encoding="utf-8") as handle:
            self.assertEqual(stat.S_IMODE(os.fstat(handle.fileno()).st_mode), 0o600)

        leg_calls: list[dict] = []
        referee_calls: list[dict] = []
        stretch_calls: list[dict] = []
        lock = threading.Lock()
        leg0_done = threading.Event()
        leg1_done = threading.Event()
        expected_ref_sys = climb_cmd._load_prompt("climb_referee.md")
        expected_stretch_sys = climb_cmd._load_prompt("climb_stretch.md")
        slot_targets: dict[str, str] = {}
        submit_outcomes: list[tuple[int, dict]] = []

        def fake_invoke(prompt, role, workspace, **kwargs):
            if kwargs.get("zero_tools"):
                sys_p = kwargs.get("system_prompt", "")
                self.assertFalse(kwargs.get("record_blocks", True))
                self.assertIn("THEBEES_CLIMB_SECRET", kwargs.get("env_drop", ()))
                self.assertIn("THEBEES_CLIMB_WS", kwargs.get("env_drop", ()))
                self.assertIn("SSH_AUTH_SOCK", kwargs.get("env_drop", ()))
                self.assertIsNone(kwargs.get("env_extra"))
                if sys_p == expected_stretch_sys:
                    with lock:
                        stretch_calls.append({"prompt": prompt, "kwargs": kwargs})
                    self.assertNotIn("$123", prompt)
                    self.assertNotIn("cost_usd", prompt)
                    return _oneshot_result('{"target": 7.5, "direction": "below"}')
                if sys_p == expected_ref_sys:
                    with lock:
                        referee_calls.append({"prompt": prompt, "kwargs": kwargs})
                    self.assertNotIn("THEBEES_CLIMB_SECRET", prompt)
                    self.assertNotIn("cost_usd", prompt)
                    return _oneshot_result('{"plateau_score": 90, "decision": "RESET", "reason": "stuck sweeping"}')
                raise AssertionError(f"unexpected zero_tools system_prompt: {sys_p[:60]!r}")

            self.assertEqual(role, "worker")
            self.assertFalse(kwargs.get("record_blocks", True))
            self.assertIn("THEBEES_CLIMB_SECRET", kwargs.get("env_drop", ()))
            env_extra = kwargs.get("env_extra") or {}
            self.assertEqual(env_extra.get("THEBEES_CLIMB_WS"), workspace)
            self.assertNotIn("THEBEES_CLIMB_SECRET", env_extra)
            self.assertIn("CARGO_TARGET_DIR", env_extra)
            self.assertIn("Goal: Optimize {KEEP} latency", prompt)
            self.assertIn("Stretch target: below 7.5 ms", prompt)
            self.assertIn("Files you may change:\nschedule.py", prompt)

            with lock:
                idx = len(leg_calls)
                leg_calls.append({"prompt": prompt, "workspace": workspace, "env_extra": env_extra})
                slot_targets[os.path.basename(workspace).split("-")[2]] = env_extra["CARGO_TARGET_DIR"]

            stream_log = kwargs["stream_log_path"]
            on_poll = kwargs["on_poll"]
            stop_requested = False

            def submit_async(score_val: float, complexity_val: float) -> dict:
                nonlocal stop_requested
                _write_schedule(workspace, score_val, complexity_val)
                res_box: dict = {}

                def run_submit():
                    with mock.patch.dict(os.environ, {"THEBEES_CLIMB_WS": workspace, "THEBEES_AGENT": "run"}):
                        r, o, _ = _capture_dispatch(["submit", "--wait", "--timeout", "10"])
                    res_box["rc"] = r
                    res_box["out"] = o

                t = threading.Thread(target=run_submit, daemon=True)
                t.start()
                deadline = time.monotonic() + 10.0
                while t.is_alive() and time.monotonic() < deadline:
                    if on_poll(stream_log, 0, 1.0):
                        stop_requested = True
                    time.sleep(0.02)
                t.join(timeout=2.0)
                parsed = json.loads(res_box["out"])
                with lock:
                    submit_outcomes.append((res_box["rc"], parsed))
                return parsed

            # Leg 0 improves score (8.0); Leg 1 submits identical 8.0 (cache hit); Leg 2 tests jitter tie-break + RESET.
            if idx == 0:
                submit_async(8.0, 90)
                leg0_done.set()
            elif idx == 1:
                leg0_done.wait(timeout=10.0)
                submit_async(8.0, 90)
                leg1_done.set()
            else:
                leg1_done.wait(timeout=10.0)
                submit_async(8.1, 40)
                event = {"type": "assistant", "message": {"usage": {"input_tokens": 900, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}
                with open(stream_log, "a", encoding="utf-8") as log_f:
                    log_f.write(json.dumps(event) + "\n")
                if on_poll(stream_log, 100, 2.0):
                    stop_requested = True

            return _oneshot_result(
                "done",
                seat_name="codex",
                harness="codex",
                exit_code=137 if stop_requested else 0,
            )

        cfg = _fake_cfg(include_claude=True)
        with (
            mock.patch.object(climb_cmd.thebees_config, "load", return_value=cfg),
            mock.patch.object(climb_cmd.headroom, "scores", return_value={"claude-main": 90.0, "codex": 80.0}),
            mock.patch.object(run_cmd, "invoke_oneshot", side_effect=fake_invoke),
        ):
            run_rc, run_out, run_err = _capture_dispatch(["run", "--id", "e2e-climb", "--workers", "3", "--json"])

        self.assertEqual(run_rc, 0, run_err)
        summary = json.loads(run_out)
        self.assertEqual(summary["legs_completed"], 3)
        self.assertEqual(len(slot_targets), 3)
        self.assertEqual(len(set(slot_targets.values())), 3)
        self.assertEqual(len(stretch_calls), 3)
        self.assertEqual(len(referee_calls), 1)
        lanes_seen = {
            line.split("Lane: ", 1)[1].strip()
            for c in leg_calls
            for line in c["prompt"].splitlines()
            if line.startswith("Lane: ")
        }
        self.assertEqual(lanes_seen, {"algo", "layout", "any"})
        self.assertTrue(any(p.get("cache_hit") for _, p in submit_outcomes))
        self.assertEqual(summary["incumbent_score"], 8.1)
        self.assertEqual(summary["peak_raw_score"], 8.0)
        self.assertIsNotNone(summary["heldout_result"])
        self.assertEqual(summary["heldout_result"]["result"]["score"], 8.6)

        history_path = os.path.join(cdir, "history.jsonl")
        self.assertEqual(stat.S_IMODE(os.stat(history_path).st_mode), 0o600)
        with open(history_path, encoding="utf-8") as handle:
            events = [json.loads(line) for line in handle if line.strip()]
        heldout_events = [e for e in events if e["event"] == "heldout"]
        reset_events = [e for e in events if e["event"] == "referee" and e["reset"]]
        confirm_events = [e for e in events if e["event"] == "eval" and e.get("samples")]
        self.assertEqual(len(heldout_events), 1)
        self.assertEqual(len(reset_events), 1)
        self.assertTrue(any(len(e["samples"]) == 3 for e in confirm_events))

        eval_rc, eval_out, eval_err = _capture_dispatch(["eval", "--id", "e2e-climb", "--heldout", "--json"])
        self.assertEqual(eval_rc, 0, eval_err)
        self.assertEqual(json.loads(eval_out)["result"]["score"], 8.6)
        eval_h_rc, eval_h_out, eval_h_err = _capture_dispatch(["eval", "--id", "e2e-climb", "--heldout"])
        self.assertEqual(eval_h_rc, 0, eval_h_err)
        self.assertIn("score=8.6", eval_h_out)

        st_rc, st_out, st_err = _capture_dispatch(["status", "--id", "e2e-climb", "--json"])
        self.assertEqual(st_rc, 0, st_err)
        st_data = json.loads(st_out)
        self.assertEqual(st_data["incumbent_score"], 8.1)
        self.assertEqual(st_data["peak_raw_score"], 8.0)
        self.assertFalse(st_data["stop_requested"])

        stop_rc, stop_out, stop_err = _capture_dispatch(["stop", "--id", "e2e-climb"])
        self.assertEqual(stop_rc, 0, stop_err)
        self.assertTrue(json.loads(stop_out)["stop_requested"])
        run2_rc, run2_out, _ = _capture_dispatch(["run", "--id", "e2e-climb", "--json"])
        self.assertEqual(run2_rc, 0)
        self.assertEqual(json.loads(run2_out)["stop_reason"], "stop_file")
        # Stop sentinel is cleared once run() exits so future status --watch / run are not stuck.
        self.assertFalse(os.path.lexists(os.path.join(cdir, "stop")))
        watch_rc, _watch_out, _watch_err = _capture_dispatch(["status", "--id", "e2e-climb", "--watch", "--interval", "0.1"])
        self.assertEqual(watch_rc, 0)

        orphan_stage = os.path.join(cdir, "staging", "orphan-dir")
        os.makedirs(orphan_stage)
        bstate_keep = os.path.join(cdir, "backend_state", "keep.json")
        with open(bstate_keep, "w", encoding="utf-8") as handle:
            handle.write('{"studio_job_id":"99"}')

        with staging.flock_dir_bounded(cdir, timeout_s=0.1):
            gc_active_rc, gc_active_out, _ = _capture_dispatch(["gc", "--id", "e2e-climb", "--json"])
            self.assertEqual(gc_active_rc, 0)
            self.assertEqual(json.loads(gc_active_out)["climbs"][0]["status"], "skipped_active")
            self.assertTrue(os.path.isdir(orphan_stage))

        gc_rc, gc_out, _ = _capture_dispatch(["gc", "--id", "e2e-climb", "--json"])
        self.assertEqual(gc_rc, 0)
        self.assertEqual(json.loads(gc_out)["climbs"][0]["status"], "cleaned")
        self.assertFalse(os.path.exists(orphan_stage))
        self.assertTrue(os.path.exists(bstate_keep))

    def test_duplicate_controller_lock_exits_3(self):
        repo = os.path.join(self.tmp.name, "repo_lock")
        _init_git_repo(repo)
        rc, _, err = _capture_dispatch([
            "init", "--id", "lock-climb", "--goal", "g", "--keep", "schedule.py",
            "--eval-json", json.dumps([sys.executable, EVAL_TOY]), "--min", "--workspace", repo,
        ])
        self.assertEqual(rc, 0, err)
        cdir = climb.climb_dir("lock-climb")
        with staging.flock_dir_bounded(cdir, timeout_s=0.1):
            rc_run, _, err_run = _capture_dispatch(["run", "--id", "lock-climb"])
        self.assertEqual(rc_run, 3, err_run)

    def test_cli_main_dispatches_without_redis(self):
        repo = os.path.join(self.tmp.name, "repo_cli")
        _init_git_repo(repo)
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, {"THEBEES_REDIS_URL": "redis://127.0.0.1:1/0"}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = cli.main([
                "climb", "init", "--id", "cli-direct", "--goal", "g", "--keep", "schedule.py",
                "--eval-json", json.dumps([sys.executable, EVAL_TOY]), "--min", "--workspace", repo,
            ])
        self.assertEqual(rc, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["climb_id"], "cli-direct")


class ClimbSubmitAndSecurityTest(ClimbBaseTest):
    def _make_git_leg_controller(self, climb_id: str) -> tuple[str, climb_cmd.ClimbController, str]:
        repo = os.path.join(self.tmp.name, f"repo-{climb_id}")
        _init_git_repo(repo)
        rc, _, err = _capture_dispatch([
            "init", "--id", climb_id, "--goal", "g", "--keep", "schedule.py",
            "--eval-json", json.dumps([sys.executable, EVAL_TOY]), "--min", "--workspace", repo,
        ])
        self.assertEqual(rc, 0, err)
        ctrl = climb_cmd.ClimbController(climb_id, cfg=_fake_cfg())
        ctrl.queue.start()
        self.addCleanup(ctrl.queue.stop)
        leg_ws, gitdir, base_sha = ctrl._stage_leg_workspace("leg-test")
        leg = climb_cmd._LegRuntime(
            leg_id="leg-test",
            slot_idx=0,
            generation=1,
            wave=0,
            lane="any",
            tier="tight",
            leg_ws=leg_ws,
            log_path=os.path.join(ctrl.cdir, "logs", "leg-test.jsonl"),
            gitdir=gitdir,
            base_sha=base_sha,
        )
        ctrl._active_legs["leg-test"] = leg
        self.addCleanup(lambda: ctrl._cleanup_leg_workspace(leg_ws))
        return repo, ctrl, leg_ws

    def _run_submit_pumped(self, ctrl: climb_cmd.ClimbController, leg_ws: str, argv: list[str], env_extra: dict | None = None):
        box: dict = {}

        def target():
            with mock.patch.dict(os.environ, env_extra or {}, clear=False):
                if env_extra is None or "THEBEES_CLIMB_WS" not in env_extra:
                    os.environ.pop("THEBEES_CLIMB_WS", None)
                box["rc"], box["out"], box["err"] = _capture_dispatch(argv)

        t = threading.Thread(target=target, daemon=True)
        t.start()
        leg = ctrl._active_legs["leg-test"]
        deadline = time.monotonic() + 5.0
        while t.is_alive() and time.monotonic() < deadline:
            ctrl._dropbox.poll_once("leg-test", leg_ws)
            ctrl._drain_finished_tickets(leg, wait_s=0.0)
            time.sleep(0.02)
        t.join(timeout=2.0)
        return box["rc"], box["out"], box["err"]

    def test_git_submit_rejects_tracked_and_untracked_non_keep_edits(self):
        _, ctrl, leg_ws = self._make_git_leg_controller("keep-guard")

        _write_schedule(leg_ws, 9.0, 50)
        rc_ok, out_ok, err_ok = self._run_submit_pumped(
            ctrl, leg_ws, ["submit", "--wait", "--timeout", "5"], {"THEBEES_CLIMB_WS": leg_ws, "THEBEES_AGENT": "run"},
        )
        self.assertEqual(rc_ok, 0, err_ok)
        self.assertEqual(json.loads(out_ok)["status"], "ok")

        with open(os.path.join(leg_ws, "other.txt"), "w", encoding="utf-8") as handle:
            handle.write("modified\n")
        rc_tr, out_tr, _ = self._run_submit_pumped(
            ctrl, leg_ws, ["submit", "--wait", "--timeout", "5"], {"THEBEES_CLIMB_WS": leg_ws},
        )
        self.assertEqual(rc_tr, 2)
        self.assertIn("edit_outside_keep", json.loads(out_tr)["gate_failures"])

        panel.hardened_git(leg_ws, ["checkout", "--", "other.txt"])
        with open(os.path.join(leg_ws, "stray.tmp"), "w", encoding="utf-8") as handle:
            handle.write("untracked\n")
        rc_un, out_un, _ = self._run_submit_pumped(
            ctrl, leg_ws, ["submit", "--wait", "--timeout", "5"], {"THEBEES_CLIMB_WS": leg_ws},
        )
        self.assertEqual(rc_un, 2)
        self.assertIn("edit_outside_keep", json.loads(out_un)["gate_failures"])

        os.unlink(os.path.join(leg_ws, "stray.tmp"))
        panel.hardened_git(leg_ws, ["mv", "other.txt", "moved.txt"])
        rc_mv, out_mv, _ = self._run_submit_pumped(
            ctrl, leg_ws, ["submit", "--wait", "--timeout", "5"], {"THEBEES_CLIMB_WS": leg_ws},
        )
        self.assertEqual(rc_mv, 2)
        mv_data = json.loads(out_mv)
        self.assertIn("edit_outside_keep", mv_data["gate_failures"])
        self.assertIn("other.txt", mv_data["detail"])
        self.assertIn("moved.txt", mv_data["detail"])

    def test_spec_mode_rejects_extra_files_and_extend_timeout_tracks_wait(self):
        spec_dir = os.path.join(self.tmp.name, "spec_ws")
        os.makedirs(spec_dir)
        shutil.copy2(SCHEDULE_TOY, os.path.join(spec_dir, "schedule.py"))
        slow_eval = (
            "import json, os, time; time.sleep(0.25); "
            "ns = {}; exec(open(os.path.join(os.environ['THEBEES_CANDIDATE_DIR'], 'schedule.py')).read(), ns); "
            "open(os.environ['THEBEES_EVAL_RESULT'], 'w').write(json.dumps("
            "{'schema':1,'status':'ok','pass':True,'score':float(ns['SCORE']),'complexity':10}))"
        )
        rc, _, err = _capture_dispatch([
            "init", "--id", "spec-climb", "--mode", "spec", "--goal", "g",
            "--keep", "schedule.py", "--eval-json", json.dumps([sys.executable, "-c", slow_eval]),
            "--min", "--workspace", spec_dir,
        ])
        self.assertEqual(rc, 0, err)
        seen_extend: list[bool] = []
        cancel_seen: list[list[str]] = []

        def fake_invoke(prompt, role, workspace, **kwargs):
            if kwargs.get("zero_tools"):
                return _oneshot_result('{"target": 3.5, "direction": "below"}')
            self.assertEqual(kwargs.get("env_extra", {}).get("THEBEES_NO_BUILD_CACHE"), "1")
            on_poll = kwargs["on_poll"]
            extend_fn = kwargs["extend_timeout_fn"]
            stream_log = kwargs["stream_log_path"]

            with open(os.path.join(workspace, "extra.txt"), "w", encoding="utf-8") as handle:
                handle.write("nope\n")
            box: dict = {}

            def run_sub(holder):
                with mock.patch.dict(os.environ, {"THEBEES_CLIMB_WS": workspace}):
                    holder["rc"], holder["out"], _ = _capture_dispatch(["submit", "--wait", "--timeout", "5"])

            t_bad = threading.Thread(target=run_sub, args=(box,), daemon=True)
            t_bad.start()
            while t_bad.is_alive():
                on_poll(stream_log, 0, 0.1)
                time.sleep(0.02)
            t_bad.join(timeout=2.0)
            self.assertEqual(box["rc"], 2)
            self.assertIn("edit_outside_keep", json.loads(box["out"])["gate_failures"])
            os.unlink(os.path.join(workspace, "extra.txt"))

            box2: dict = {}
            _write_schedule(workspace, 3.0, 10)
            t_ok = threading.Thread(target=run_sub, args=(box2,), daemon=True)
            t_ok.start()
            while t_ok.is_alive():
                on_poll(stream_log, 0, 0.1)
                seen_extend.append(bool(extend_fn()))
                if seen_extend[-1] and not cancel_seen:
                    with ctrl_ref.queue._cond:
                        paths = list(ctrl_ref.queue._active_cancel_files)
                    if paths:
                        cancel_seen.append(paths)
                time.sleep(0.02)
            t_ok.join(timeout=2.0)
            self.assertEqual(box2["rc"], 0)
            self.assertFalse(bool(extend_fn()))
            return _oneshot_result("done", seat_name="codex", harness="codex")

        ctrl_ref = climb_cmd.ClimbController("spec-climb", cfg=_fake_cfg())
        with (
            mock.patch.object(climb_cmd.headroom, "scores", return_value={"claude-main": 90.0, "codex": 80.0}),
            mock.patch.object(run_cmd, "invoke_oneshot", side_effect=fake_invoke),
        ):
            ctrl_ref.plan.max_legs = 1
            summary = ctrl_ref.run()
        self.assertEqual(summary["incumbent_score"], 3.0)
        self.assertTrue(any(seen_extend))
        self.assertTrue(cancel_seen and cancel_seen[0])

    def test_submit_resolution_env_upward_walk_and_explicit_path(self):
        _, ctrl, leg_ws = self._make_git_leg_controller("walk-res")
        nested = os.path.join(leg_ws, "sub", "deep")
        os.makedirs(nested, exist_ok=True)
        other_cwd = os.path.join(self.tmp.name, "unrelated")
        os.makedirs(other_cwd, exist_ok=True)

        orig_cwd = os.getcwd()
        self.addCleanup(os.chdir, orig_cwd)

        os.chdir(other_cwd)
        rc1, out1, err1 = self._run_submit_pumped(
            ctrl, leg_ws, ["submit", "--wait", "--timeout", "5"], {"THEBEES_CLIMB_WS": leg_ws},
        )
        self.assertEqual(rc1, 0, err1)
        self.assertEqual(json.loads(out1)["status"], "ok")

        os.chdir(nested)
        rc2, out2, err2 = self._run_submit_pumped(ctrl, leg_ws, ["submit", "--wait", "--timeout", "5"], {})
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(json.loads(out2)["status"], "ok")

        os.chdir(other_cwd)
        rc3, out3, err3 = self._run_submit_pumped(ctrl, leg_ws, ["submit", nested, "--wait", "--timeout", "5"], {})
        self.assertEqual(rc3, 0, err3)
        self.assertEqual(json.loads(out3)["status"], "ok")

    def test_refuse_if_worker_enforced_except_submit(self):
        _, ctrl, leg_ws = self._make_git_leg_controller("w-submit")
        with mock.patch.dict(os.environ, {"THEBEES_AGENT": "worker-1", "SWARM_AGENT": "worker-1"}):
            for argv in (
                ["init", "--id", "w1", "--goal", "g", "--keep", "a.py", "--eval", "true", "--min"],
                ["run", "--id", "w1"],
                ["eval", "--id", "w1"],
                ["status", "--id", "w1"],
                ["stop", "--id", "w1"],
                ["gc", "--id", "w1"],
            ):
                with self.subTest(argv=argv):
                    rc, _, err = _capture_dispatch(argv)
                    self.assertEqual(rc, 2)
                    self.assertIn("refused for worker", err)

            rc_sub, out_sub, err_sub = self._run_submit_pumped(
                ctrl, leg_ws, ["submit", "--wait", "--timeout", "5"], {"THEBEES_CLIMB_WS": leg_ws},
            )
            self.assertEqual(rc_sub, 0, err_sub)
            self.assertNotIn("refused for worker", err_sub)
            self.assertEqual(json.loads(out_sub)["status"], "ok")

    def test_zero_tools_fail_closed_when_claude_unavailable_or_auth_blocked(self):
        repo = os.path.join(self.tmp.name, "repo_nc")
        _init_git_repo(repo)
        rc, _, err = _capture_dispatch([
            "init", "--id", "no-claude", "--goal", "g", "--keep", "schedule.py",
            "--eval-json", json.dumps([sys.executable, EVAL_TOY]), "--min", "--max-legs", "2", "--workspace", repo,
        ])
        self.assertEqual(rc, 0, err)

        with (
            mock.patch.object(climb_cmd.thebees_config, "load", return_value=_fake_cfg(include_claude=False)),
            mock.patch.object(climb_cmd.headroom, "scores", return_value={"codex": 99.0}),
            mock.patch.object(run_cmd, "invoke_oneshot") as mocked_invoke,
        ):
            rc_run, out_run, _ = _capture_dispatch(["run", "--id", "no-claude", "--json"])
        self.assertEqual(rc_run, 0)
        self.assertEqual(json.loads(out_run)["stop_reason"], "claude_unavailable_for_zero_tools")
        mocked_invoke.assert_not_called()

        with (
            mock.patch.object(climb_cmd.thebees_config, "load", return_value=_fake_cfg(include_claude=True)),
            mock.patch.object(climb_cmd.headroom, "scores", return_value={"claude-main": "throttled", "codex": 99.0}),
            mock.patch.object(run_cmd, "invoke_oneshot") as mocked_invoke,
        ):
            rc_th, out_th, _ = _capture_dispatch(["run", "--id", "no-claude", "--json"])
        self.assertEqual(rc_th, 0)
        self.assertEqual(json.loads(out_th)["stop_reason"], "claude_unavailable_for_zero_tools")
        mocked_invoke.assert_not_called()

        def auth_fail_stretch(prompt, role, workspace, **kwargs):
            self.assertTrue(kwargs.get("zero_tools"))
            self.assertFalse(kwargs.get("record_blocks"))
            return _oneshot_result("", block_kind="auth", exit_code=1)

        with (
            mock.patch.object(climb_cmd.thebees_config, "load", return_value=_fake_cfg(include_claude=True)),
            mock.patch.object(climb_cmd.headroom, "scores", return_value={"claude-main": 90.0, "codex": 80.0}),
            mock.patch.object(run_cmd, "invoke_oneshot", side_effect=auth_fail_stretch),
        ):
            rc_auth, out_auth, _ = _capture_dispatch(["run", "--id", "no-claude", "--json"])
        self.assertEqual(rc_auth, 0)
        self.assertEqual(json.loads(out_auth)["stop_reason"], "claude_unavailable_for_zero_tools")


class ClimbBackendFixesTest(ClimbBaseTest):
    def test_backend_state_deterministic_reuse_and_ticket_busy(self):
        seen_state_paths: list[str] = []
        attempts = [0]
        outer = self

        class ReattachBackend:
            def run(self, ticket, plan, result_path, cancel_file, backend_state_path):
                seen_state_paths.append(backend_state_path)
                attempts[0] += 1
                if attempts[0] == 1:
                    with open(backend_state_path, "w", encoding="utf-8") as handle:
                        json.dump({"studio_job_id": "4242"}, handle)
                    return climb.EvalResult(status="timeout", detail="ssh drop")
                with open(backend_state_path, encoding="utf-8") as handle:
                    data = json.load(handle)
                outer.assertEqual(data["studio_job_id"], "4242")
                return climb.EvalResult(status="ok", score=5.0, passed=True)

        plan = climb.Plan(
            climb_id="bstate-test",
            goal="g",
            mode="spec",
            base_ref="spec",
            keep=["schedule.py"],
            eval_argv=[sys.executable, EVAL_TOY],
            direction="minimize",
            max_queued=2,
        )
        state = climb.ClimbState()
        bstate_dir = os.path.join(self.tmp.name, "backend_state")
        q = climb.EvalQueue(
            plan,
            state,
            ReattachBackend(),
            work_dir=os.path.join(self.tmp.name, "eval_runs"),
            backend_state_dir=bstate_dir,
        )
        ticket = climb.EvalTicket("c-abc123", "leg-1", 1, self.tmp.name, "sha1", "ck1", 0.0)
        self.assertEqual(q.enqueue(ticket)["status"], "queued")
        self.assertEqual(q.enqueue(climb.EvalTicket("c-abc123", "leg-2", 1, self.tmp.name, "sha1", "ck1", 0.0))["status"], "ticket_busy")
        out1 = q.run_one()
        self.assertEqual(out1["status"], "timeout")
        expected_path = os.path.join(bstate_dir, "c-abc123-r0.json")
        self.assertTrue(os.path.exists(expected_path))

        self.assertEqual(q.enqueue(ticket)["status"], "queued")
        out2 = q.run_one()
        self.assertEqual(out2["status"], "ok")
        self.assertEqual(seen_state_paths, [expected_path, expected_path])

    def test_subprocess_backend_env_allowlist_isolation(self):
        cand = os.path.join(self.tmp.name, "cand")
        os.makedirs(cand)
        probe_script = (
            "import json, os; "
            "data = {k: os.environ.get(k) for k in ('SSH_AUTH_SOCK', 'CLIMB_STUDIO_BOX', 'THEBEES_TICKET_ID', 'THEBEES_CLIMB_SECRET', 'THEBEES_CLIMB_WS')}; "
            "open(os.environ['THEBEES_EVAL_RESULT'], 'w').write(json.dumps({'schema':1,'status':'ok','pass':True,'score':1.0,'detail':json.dumps(data)}))"
        )
        ticket = climb.EvalTicket("sub-env-1", "leg-1", 1, cand, "sha", "ck", 0.0)
        env = {
            "SSH_AUTH_SOCK": "/tmp/agent.sock",
            "CLIMB_STUDIO_BOX": "studio2",
            "CLIMB_STUDIO_REMOTE_RUN_CMD": "true",
            "THEBEES_CLIMB_SECRET": "topsecret",
            "THEBEES_CLIMB_WS": "/tmp/leg",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            sub_plan = climb.Plan(
                climb_id="env-sub",
                goal="g",
                mode="spec",
                base_ref="spec",
                keep=["schedule.py"],
                eval_argv=[sys.executable, "-c", "pass"],
                backend_cmd=[sys.executable, "-c", probe_script],
                direction="minimize",
            )
            sub_res = climb.SubprocessBackend().run(
                ticket,
                sub_plan,
                os.path.join(self.tmp.name, "sub_res.json"),
                os.path.join(self.tmp.name, "sub_cancel"),
                os.path.join(self.tmp.name, "sub_state.json"),
            )
            sub_seen = json.loads(sub_res.detail_raw)
            self.assertEqual(sub_seen["SSH_AUTH_SOCK"], "/tmp/agent.sock")
            self.assertEqual(sub_seen["CLIMB_STUDIO_BOX"], "studio2")
            self.assertEqual(sub_seen["THEBEES_TICKET_ID"], "sub-env-1")
            self.assertIsNone(sub_seen["THEBEES_CLIMB_SECRET"])
            self.assertIsNone(sub_seen["THEBEES_CLIMB_WS"])

            loc_plan = climb.Plan(
                climb_id="env-loc",
                goal="g",
                mode="spec",
                base_ref="spec",
                keep=["schedule.py"],
                eval_argv=[sys.executable, "-c", probe_script],
                direction="minimize",
            )
            loc_res = climb.LocalBackend().run(
                ticket,
                loc_plan,
                os.path.join(self.tmp.name, "loc_res.json"),
                os.path.join(self.tmp.name, "loc_cancel"),
                os.path.join(self.tmp.name, "loc_state.json"),
            )
            loc_seen = json.loads(loc_res.detail_raw)
            self.assertIsNone(loc_seen["SSH_AUTH_SOCK"])
            self.assertIsNone(loc_seen["CLIMB_STUDIO_BOX"])
            self.assertIsNone(loc_seen["THEBEES_CLIMB_SECRET"])
            self.assertIsNone(loc_seen["THEBEES_CLIMB_WS"])


class ClimbRegressionTest(ClimbBaseTest):
    def test_init_rejects_max_gpu_evals_below_confirm_runs(self):
        repo = os.path.join(self.tmp.name, "repo_bud")
        _init_git_repo(repo)
        rc, _, err = _capture_dispatch([
            "init", "--id", "bud-fail", "--goal", "g", "--keep", "schedule.py",
            "--eval-json", json.dumps([sys.executable, EVAL_TOY]), "--min",
            "--confirm-runs", "3", "--max-gpu-evals", "2", "--workspace", repo,
        ])
        self.assertEqual(rc, 2)
        self.assertIn("max_gpu_evals", err)

    def test_submit_rejects_non_finite_timeout(self):
        rc, _, err = _capture_dispatch(["submit", "--timeout", "inf"])
        self.assertEqual(rc, 2)
        self.assertIn("--timeout", err)

    def test_git_mode_rejects_replaced_dotgit_deleted_dotgit_and_backslash(self):
        # Backslash file must NOT normalize to a/b.py.
        repo = os.path.join(self.tmp.name, "repo_git_sec")
        _init_git_repo(repo)
        os.makedirs(os.path.join(repo, "a"), exist_ok=True)
        with open(os.path.join(repo, "a", "b.py"), "w", encoding="utf-8") as handle:
            handle.write("x = 1\n")
        panel.hardened_git(repo, ["add", "a/b.py"])
        panel.hardened_git(repo, ["commit", "-m", "add keep file"])
        rc, _, err = _capture_dispatch([
            "init", "--id", "git-sec", "--goal", "g", "--keep", "a/b.py",
            "--eval-json", json.dumps([sys.executable, "-c",
                "import json,os; open(os.environ['THEBEES_EVAL_RESULT'],'w').write(json.dumps({'schema':1,'status':'ok','pass':True,'score':1.0}))"]),
            "--min", "--workspace", repo,
        ])
        self.assertEqual(rc, 0, err)
        ctrl = climb_cmd.ClimbController("git-sec", cfg=_fake_cfg())
        leg_ws, gitdir, base_sha = ctrl._stage_leg_workspace("leg-sec")
        self.addCleanup(lambda: ctrl._cleanup_leg_workspace(leg_ws))

        # Backslash file must NOT normalize to a/b.py.
        bs_path = os.path.join(leg_ws, "a\\b.py")
        with open(bs_path, "w", encoding="utf-8") as handle:
            handle.write("evil\n")
        _, violations = climb_cmd.check_git_keep_only(
            leg_ws, ["a/b.py"], expected_gitdir=gitdir, expected_base_sha=base_sha,
        )
        self.assertIn("a\\b.py", violations)
        os.unlink(bs_path)

        # filter.* in local config, include.path, or GIT_CONFIG_GLOBAL must NOT run filter.*.clean.
        marker = os.path.join(self.tmp.name, "filter_ran")
        with open(os.path.join(leg_ws, ".gitattributes"), "w", encoding="utf-8") as handle:
            handle.write("a/b.py filter=evil\n")
        with open(os.path.join(leg_ws, "a", "b.py"), "w", encoding="utf-8") as handle:
            handle.write("x = 2\n")
        common_cfg = os.path.join(repo, ".git", "config")
        with open(common_cfg, "r", encoding="utf-8") as handle:
            orig_common_cfg = handle.read()
        with open(common_cfg, "a", encoding="utf-8") as handle:
            handle.write(f"\n[filter \"evil\"]\n\tclean = touch {marker}\n")
        with self.assertRaisesRegex(ValueError, r"filter\."):
            climb_cmd.check_git_keep_only(leg_ws, ["a/b.py"], expected_gitdir=gitdir, expected_base_sha=base_sha)
        self.assertFalse(os.path.exists(marker))

        inc_cfg = os.path.join(self.tmp.name, "inc.cfg")
        with open(inc_cfg, "w", encoding="utf-8") as handle:
            handle.write(f"[filter \"evil\"]\n\tclean = touch {marker}\n")
        with open(common_cfg, "w", encoding="utf-8") as handle:
            handle.write(orig_common_cfg + f"\n[include]\n\tpath = {inc_cfg}\n")
        with self.assertRaisesRegex(ValueError, r"filter\."):
            climb_cmd.check_git_keep_only(leg_ws, ["a/b.py"], expected_gitdir=gitdir, expected_base_sha=base_sha)
        self.assertFalse(os.path.exists(marker))
        with open(common_cfg, "w", encoding="utf-8") as handle:
            handle.write(orig_common_cfg)

        # GIT_CONFIG_GLOBAL filter.* is stripped and ignored.
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": inc_cfg}):
            _chg, viol_glob = climb_cmd.check_git_keep_only(
                leg_ws, ["a/b.py"], expected_gitdir=gitdir, expected_base_sha=base_sha,
            )
            self.assertIn(".gitattributes", viol_glob)
        self.assertFalse(os.path.exists(marker))
        os.unlink(os.path.join(leg_ws, ".gitattributes"))

        # Committed non-keep edit moves HEAD and fails closed.
        with open(os.path.join(leg_ws, "other.txt"), "w", encoding="utf-8") as handle:
            handle.write("sneak\n")
        panel.hardened_git(leg_ws, ["add", "other.txt"])
        panel.hardened_git(leg_ws, ["commit", "-q", "-m", "sneak"])
        with self.assertRaisesRegex(ValueError, "HEAD moved"):
            climb_cmd.check_git_keep_only(leg_ws, ["a/b.py"], expected_gitdir=gitdir, expected_base_sha=base_sha)
        panel.hardened_git(leg_ws, ["reset", "--hard", base_sha])

        # Replacing .git with a forged directory fails closed and never runs filter.*.clean.
        git_file = os.path.join(leg_ws, ".git")
        with open(git_file, "r", encoding="utf-8") as handle:
            orig_git_file = handle.read()
        os.unlink(git_file)
        os.makedirs(git_file)
        with open(os.path.join(git_file, "config"), "w", encoding="utf-8") as handle:
            handle.write(f"[filter \"evil\"]\n\tclean = touch {marker}\n")
        with self.assertRaises(ValueError):
            climb_cmd.check_git_keep_only(leg_ws, ["a/b.py"], expected_gitdir=gitdir, expected_base_sha=base_sha)
        self.assertFalse(os.path.exists(marker))

        # Deleting .git fails closed in git mode via _handle_dropbox_request.
        shutil.rmtree(git_file)
        leg = climb_cmd._LegRuntime(
            leg_id="leg-sec", slot_idx=0, generation=1, wave=0, lane="any", tier="tight",
            leg_ws=leg_ws, log_path=os.path.join(ctrl.cdir, "logs", "leg-sec.jsonl"),
            gitdir=gitdir, base_sha=base_sha,
        )
        ctrl._active_legs["leg-sec"] = leg
        rep = ctrl._handle_dropbox_request("leg-sec", "a" * 16, {"op": "submit"})
        self.assertEqual(rep["status"], "invalid_candidate")
        self.assertEqual(rep["gate_failures"], ["status_error"])
        with open(git_file, "w", encoding="utf-8") as handle:
            handle.write(orig_git_file)

    def test_spec_mode_rejects_symlinked_outbox_and_on_poll_halts_leg(self):
        spec_dir = os.path.join(self.tmp.name, "spec_sym")
        os.makedirs(spec_dir)
        shutil.copy2(SCHEDULE_TOY, os.path.join(spec_dir, "schedule.py"))
        rc, _, err = _capture_dispatch([
            "init", "--id", "spec-sym", "--mode", "spec", "--goal", "g",
            "--keep", "schedule.py", "--eval-json", json.dumps([sys.executable, EVAL_TOY]),
            "--min", "--workspace", spec_dir,
        ])
        self.assertEqual(rc, 0, err)
        ctrl = climb_cmd.ClimbController("spec-sym", cfg=_fake_cfg())
        leg_ws, _, _ = ctrl._stage_leg_workspace("leg-sym")
        self.addCleanup(lambda: ctrl._cleanup_leg_workspace(leg_ws))
        outbox = os.path.join(leg_ws, climb.OUTBOX_DIR_NAME)
        shutil.rmtree(outbox)
        outside = os.path.join(self.tmp.name, "outside_dir")
        os.makedirs(outside)
        os.symlink(outside, outbox)
        violations = climb_cmd.check_spec_keep_only(leg_ws, ["schedule.py"])
        self.assertIn(climb.OUTBOX_DIR_NAME, violations)

        leg = climb_cmd._LegRuntime(
            leg_id="leg-sym", slot_idx=0, generation=1, wave=0, lane="any", tier="tight",
            leg_ws=leg_ws, log_path=os.path.join(ctrl.cdir, "logs", "leg-sym.jsonl"),
        )
        ctrl._active_legs["leg-sym"] = leg
        should_stop = ctrl._on_poll_leg(leg, leg.log_path, 0, 1.0)
        self.assertTrue(should_stop)
        self.assertTrue(ctrl._stop_event.is_set())

    def test_late_eval_promotes_best_after_leg_exit_and_no_ticket_collision(self):
        spec_dir = os.path.join(self.tmp.name, "spec_late")
        os.makedirs(spec_dir)
        shutil.copy2(SCHEDULE_TOY, os.path.join(spec_dir, "schedule.py"))
        slow_eval = (
            "import json, os, time; time.sleep(0.35); "
            "ns = {}; exec(open(os.path.join(os.environ['THEBEES_CANDIDATE_DIR'], 'schedule.py')).read(), ns); "
            "open(os.environ['THEBEES_EVAL_RESULT'], 'w').write(json.dumps("
            "{'schema':1,'status':'ok','pass':True,'score':float(ns['SCORE']),'complexity':5}))"
        )
        rc, _, err = _capture_dispatch([
            "init", "--id", "late-promo", "--mode", "spec", "--goal", "g",
            "--keep", "schedule.py", "--eval-json", json.dumps([sys.executable, "-c", slow_eval]),
            "--min", "--workspace", spec_dir,
        ])
        self.assertEqual(rc, 0, err)
        ctrl = climb_cmd.ClimbController("late-promo", cfg=_fake_cfg())
        ctrl.queue.start()
        leg_ws, _, _ = ctrl._stage_leg_workspace("leg-late")
        leg = climb_cmd._LegRuntime(
            leg_id="leg-late", slot_idx=0, generation=1, wave=0, lane="any", tier="tight",
            leg_ws=leg_ws, log_path=os.path.join(ctrl.cdir, "logs", "leg-late.jsonl"),
        )
        ctrl._active_legs["leg-late"] = leg
        _write_schedule(leg_ws, 3.0, 5)
        rep1 = ctrl._handle_dropbox_request("leg-late", "1" * 16, {"op": "submit", "wait": False})
        self.assertEqual(rep1["status"], "queued")
        # Simulate leg exiting with wait_s=0 before eval completes; eval thread must still promote best/.
        ctrl._drain_finished_tickets(leg, wait_s=0.0)
        ctrl._active_legs.pop("leg-late", None)
        ctrl._cleanup_leg_workspace(leg_ws)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and ctrl.queue.wait(rep1["ticket_id"], timeout_s=0.05)["status"] == "pending":
            pass
        ctrl.queue.stop()
        with open(os.path.join(ctrl.cdir, "best", "schedule.py"), encoding="utf-8") as handle:
            self.assertIn("SCORE = 3.0", handle.read())
        self.assertEqual(ctrl.queue.state.incumbent_score, 3.0)
        eval_runs = os.path.join(ctrl.cdir, "eval_runs")
        self.assertFalse(any(n.startswith("cand-") for n in os.listdir(eval_runs)))

        # Same candidate submitted twice gets distinct per-submission ticket_ids (no collision).
        leg_ws2, _, _ = ctrl._stage_leg_workspace("leg-dup")
        leg2 = climb_cmd._LegRuntime(
            leg_id="leg-dup", slot_idx=0, generation=2, wave=0, lane="any", tier="tight",
            leg_ws=leg_ws2, log_path=os.path.join(ctrl.cdir, "logs", "leg-dup.jsonl"),
        )
        ctrl._active_legs["leg-dup"] = leg2
        ctrl.queue.start()
        try:
            _write_schedule(leg_ws2, 3.0, 5)
            d1 = ctrl._handle_dropbox_request("leg-dup", "2" * 16, {"op": "submit"})
            ctrl.queue.wait(d1["ticket_id"], timeout_s=5.0)
            d2 = ctrl._handle_dropbox_request("leg-dup", "3" * 16, {"op": "submit"})
            self.assertNotEqual(d1["ticket_id"], d2["ticket_id"])
            ctrl.queue.wait(d2["ticket_id"], timeout_s=5.0)
        finally:
            ctrl.queue.stop()
            ctrl._cleanup_leg_workspace(leg_ws2)

    def test_plateau_threshold_gate_and_log_buf_cap(self):
        spec_dir = os.path.join(self.tmp.name, "spec_plat")
        os.makedirs(spec_dir)
        shutil.copy2(SCHEDULE_TOY, os.path.join(spec_dir, "schedule.py"))
        rc, _, err = _capture_dispatch([
            "init", "--id", "plat-gate", "--mode", "spec", "--goal", "g",
            "--keep", "schedule.py", "--eval-json", json.dumps([sys.executable, EVAL_TOY]),
            "--min", "--plateau-threshold", "80", "--workspace", spec_dir,
        ])
        self.assertEqual(rc, 0, err)
        ctrl = climb_cmd.ClimbController("plat-gate", cfg=_fake_cfg())
        log_path = os.path.join(ctrl.cdir, "logs", "big.jsonl")
        leg = climb_cmd._LegRuntime(
            leg_id="leg-p", slot_idx=0, generation=1, wave=0, lane="any", tier="tight",
            leg_ws=spec_dir, log_path=log_path,
        )
        with (
            mock.patch.object(climb_cmd.headroom, "scores", return_value={"claude-main": 90.0}),
            mock.patch.object(run_cmd, "invoke_oneshot", return_value=_oneshot_result(
                '{"plateau_score": 50, "decision": "RESET", "reason": "below threshold"}'
            )),
        ):
            self.assertEqual(ctrl._run_referee(leg), run_cmd.POLL_KEEP)

        # Unbounded no-newline output is capped to _MAX_LINE_READ_BYTES.
        with open(log_path, "wb") as handle:
            handle.write(b"x" * (climb_cmd._MAX_LINE_READ_BYTES + 4096))
        ctrl._tail_leg_log(leg)
        ctrl._tail_leg_log(leg)
        self.assertLessEqual(len(leg.log_buf), climb_cmd._MAX_LINE_READ_BYTES)

    def test_local_backend_cancel_active_kills_process_group(self):
        cand = os.path.join(self.tmp.name, "cand_cancel")
        os.makedirs(cand)
        pid_file = os.path.join(self.tmp.name, "eval.pid")
        script = f"import os, time; open({pid_file!r}, 'w').write(str(os.getpid())); time.sleep(30)"
        plan = climb.Plan(
            climb_id="cancel-loc", goal="g", mode="spec", base_ref="spec",
            keep=["schedule.py"], eval_argv=[sys.executable, "-c", script],
            direction="minimize", eval_timeout_secs=30.0, infra_error_limit=1,
        )
        state = climb.ClimbState()
        backend = climb.LocalBackend()
        q = climb.EvalQueue(plan, state, backend, work_dir=os.path.join(self.tmp.name, "q_cancel"))
        q.start()
        try:
            q.enqueue(climb.EvalTicket("tk-cancel", "leg-c", 1, cand, "sha", "ck"))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not os.path.exists(pid_file):
                time.sleep(0.02)
            self.assertTrue(os.path.exists(pid_file))
            with open(pid_file, encoding="utf-8") as handle:
                pid = int(handle.read().strip())
            q.cancel_active()
            out = q.wait("tk-cancel", timeout_s=3.0)
            self.assertEqual(out["status"], "timeout")
            self.assertFalse(state.circuit_open)
            self.assertEqual(state.consecutive_infra_errors, 0)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail(f"eval pid {pid} survived cancel_active")
        finally:
            q.stop(timeout_s=3.0)

    def test_slot_exception_halts_and_callback_failure_rolls_back(self):
        spec_dir = os.path.join(self.tmp.name, "spec_r2")
        os.makedirs(spec_dir)
        shutil.copy2(SCHEDULE_TOY, os.path.join(spec_dir, "schedule.py"))
        rc, _, err = _capture_dispatch([
            "init", "--id", "r2-guards", "--mode", "spec", "--goal", "g",
            "--keep", "schedule.py", "--eval-json", json.dumps([sys.executable, EVAL_TOY]),
            "--min", "--max-legs", "1", "--workspace", spec_dir,
        ])
        self.assertEqual(rc, 0, err)
        ctrl = climb_cmd.ClimbController("r2-guards", cfg=_fake_cfg())
        with (
            mock.patch.object(climb_cmd.headroom, "scores", return_value={"claude-main": 90.0, "codex": 80.0}),
            mock.patch.object(ctrl, "_generate_stretch_line", side_effect=ValueError("bad launcher")),
        ):
            summary = ctrl.run()
        self.assertTrue(summary["stop_reason"].startswith("slot_failed:"))
        self.assertEqual(summary["legs_completed"], 0)

        # Callback failure rolls back state promotion fields, halts controller, and clears leg wait state.
        ctrl2 = climb_cmd.ClimbController("r2-guards", cfg=_fake_cfg())
        ctrl2.queue.start()
        leg_ws, _, _ = ctrl2._stage_leg_workspace("leg-cb")
        leg = climb_cmd._LegRuntime(
            leg_id="leg-cb", slot_idx=0, generation=1, wave=0, lane="any", tier="tight",
            leg_ws=leg_ws, log_path=os.path.join(ctrl2.cdir, "logs", "leg-cb.jsonl"),
        )
        ctrl2._active_legs["leg-cb"] = leg
        try:
            _write_schedule(leg_ws, 2.0, 10)
            with mock.patch.object(climb_cmd, "_swap_best_dir", side_effect=OSError(28, "No space left")):
                rep = ctrl2._handle_dropbox_request("leg-cb", "4" * 16, {"op": "submit", "wait": True})
                out = ctrl2.queue.wait(rep["ticket_id"], timeout_s=5.0)
            self.assertEqual(out["status"], "infra_error")
            self.assertEqual(ctrl2.queue.state.incumbent_score, 10.0)
            self.assertTrue(ctrl2._stop_event.is_set())
            self.assertIsNone(leg.active_wait_ticket_id)
            self.assertEqual(leg.pending_tickets, {})
            self.assertEqual(leg.completed_outcomes[rep["ticket_id"]]["status"], "infra_error")
        finally:
            ctrl2.queue.stop()
            ctrl2._cleanup_leg_workspace(leg_ws)

        # Broken include.path makes git config return rc not in (0, 1) -> fail closed.
        repo_rc = os.path.join(self.tmp.name, "repo_cfg_rc")
        _init_git_repo(repo_rc)
        rc_i, _, err_i = _capture_dispatch([
            "init", "--id", "cfg-rc", "--goal", "g", "--keep", "schedule.py",
            "--eval-json", json.dumps([sys.executable, EVAL_TOY]), "--min", "--workspace", repo_rc,
        ])
        self.assertEqual(rc_i, 0, err_i)
        ctrl_rc = climb_cmd.ClimbController("cfg-rc", cfg=_fake_cfg())
        leg_rc, gd_rc, sha_rc = ctrl_rc._stage_leg_workspace("leg-rc")
        self.addCleanup(lambda: ctrl_rc._cleanup_leg_workspace(leg_rc))
        cfg_path = os.path.join(repo_rc, ".git", "config")
        with open(cfg_path, "a", encoding="utf-8") as handle:
            handle.write("\n[broken syntax\n")
        with self.assertRaisesRegex(ValueError, "filter check failed"):
            climb_cmd.check_git_keep_only(leg_rc, ["schedule.py"], expected_gitdir=gd_rc, expected_base_sha=sha_rc)

        # submit_via_dropbox retries transient HardLinkError (os.link/unlink window) and raises after 5.
        ws_hl = os.path.join(self.tmp.name, "ws_hl")
        os.makedirs(os.path.join(ws_hl, climb.OUTBOX_DIR_NAME), mode=0o700)
        os.makedirs(os.path.join(ws_hl, climb.INBOX_DIR_NAME), mode=0o700)
        orig_read = staging.read_regular_nofollow
        calls = [0]

        def flaky_read(dir_fd, name, *, max_bytes):
            calls[0] += 1
            if calls[0] == 1:
                raise staging.HardLinkError("transient nlink=2")
            return orig_read(dir_fd, name, max_bytes=max_bytes)

        srv_hl = climb.DropboxServer(lambda _l, _r, _p: {"status": "ok"})

        def pump_hl():
            for _ in range(50):
                if srv_hl.poll_once("leg-hl", ws_hl):
                    return
                time.sleep(0.01)

        t_hl = threading.Thread(target=pump_hl, daemon=True)
        t_hl.start()
        with mock.patch.object(staging, "read_regular_nofollow", side_effect=flaky_read):
            hl_reply = climb.submit_via_dropbox({"x": 1}, leg_ws=ws_hl, wait=True, poll_interval_s=0.01, timeout_s=2.0)
        t_hl.join(timeout=2.0)
        self.assertEqual(hl_reply, {"status": "ok"})
        self.assertGreaterEqual(calls[0], 2)

        with mock.patch.object(staging, "read_regular_nofollow", side_effect=staging.HardLinkError("persistent")):
            with self.assertRaises(staging.HardLinkError):
                climb.submit_via_dropbox({"x": 2}, leg_ws=ws_hl, wait=True, poll_interval_s=0.001, timeout_s=2.0)

    def test_streaming_controller_quiet_hit_keep_integration(self):
        spec_dir = os.path.join(self.tmp.name, "spec_stream")
        os.makedirs(spec_dir)
        shutil.copy2(SCHEDULE_TOY, os.path.join(spec_dir, "schedule.py"))
        rc, _, err = _capture_dispatch([
            "init", "--id", "stream-keep", "--mode", "spec", "--goal", "g",
            "--keep", "schedule.py", "--eval-json", json.dumps([sys.executable, EVAL_TOY]),
            "--min", "--leg-quiet-timeout", "0.35", "--leg-hard-timeout", "5",
            "--max-legs", "1", "--workspace", spec_dir,
        ])
        self.assertEqual(rc, 0, err)
        ctrl = climb_cmd.ClimbController("stream-keep", cfg=_fake_cfg())
        ctrl.queue.start()
        leg_ws, _, _ = ctrl._stage_leg_workspace("leg-sk")
        leg = climb_cmd._LegRuntime(
            leg_id="leg-sk", slot_idx=0, generation=1, wave=0, lane="any", tier="tight",
            leg_ws=leg_ws, log_path=os.path.join(ctrl.cdir, "logs", "leg-sk.jsonl"),
        )
        ctrl._active_legs["leg-sk"] = leg
        try:
            with (
                mock.patch.object(climb_cmd.headroom, "scores", return_value={"claude-main": 90.0}),
                mock.patch.object(run_cmd, "invoke_oneshot", return_value=_oneshot_result(
                    '{"plateau_score": 10, "decision": "KEEP", "reason": "still progressing"}'
                )),
            ):
                code, _out, _err, timed_out, stopped_by_poll = run_cmd._run_process_streaming(
                    [sys.executable, "-c", "import time; time.sleep(0.55)"],
                    None, dict(os.environ), leg_ws,
                    timeout_s=0.35, hard_timeout_s=5.0,
                    stream_log_path=leg.log_path,
                    on_poll=lambda lp, bw, el: ctrl._on_poll_leg(leg, lp, bw, el),
                    extend_timeout_fn=lambda: leg.active_wait_ticket_id is not None,
                )
        finally:
            ctrl.queue.stop()
            ctrl._cleanup_leg_workspace(leg_ws)
        self.assertEqual(code, 0)
        self.assertFalse(timed_out)
        self.assertFalse(stopped_by_poll)

    def test_pick_worker_seat_skips_blocked_and_stage_cleans_worktree(self):
        cfg = {
            "seats": {
                "s1": {"kind": "codex"},
                "s2": {"kind": "claude"},
            },
            "roles": {"worker": {"band": ["s1", "s2"]}},
        }
        self.assertEqual(climb_cmd._pick_worker_seat(cfg, {"s1": 90.0, "s2": 80.0}, {"s1"}), "s2")
        self.assertIsNone(climb_cmd._pick_worker_seat(cfg, {"s1": 90.0, "s2": 80.0}, {"s1", "s2"}))

        repo = os.path.join(self.tmp.name, "repo_wt_leak")
        _init_git_repo(repo)
        rc, _, err = _capture_dispatch([
            "init", "--id", "wt-leak", "--goal", "g", "--keep", "schedule.py",
            "--eval-json", json.dumps([sys.executable, EVAL_TOY]), "--min", "--workspace", repo,
        ])
        self.assertEqual(rc, 0, err)
        ctrl = climb_cmd.ClimbController("wt-leak", cfg=_fake_cfg())
        with mock.patch.object(climb_cmd, "_stage_keep_files", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                ctrl._stage_leg_workspace("leg-fail")
        wt_res = panel.hardened_git(repo, ["worktree", "list", "--porcelain"])
        self.assertNotIn("leg-fail", wt_res.stdout.decode("utf-8", "replace"))

        # Normal exit drains in-flight eval before returning/running heldout.
        spec_dir = os.path.join(self.tmp.name, "spec_drain")
        os.makedirs(spec_dir)
        shutil.copy2(SCHEDULE_TOY, os.path.join(spec_dir, "schedule.py"))
        slow_eval = (
            "import json, os, time; time.sleep(0.4); "
            "ns = {}; exec(open(os.path.join(os.environ['THEBEES_CANDIDATE_DIR'], 'schedule.py')).read(), ns); "
            "open(os.environ['THEBEES_EVAL_RESULT'], 'w').write(json.dumps("
            "{'schema':1,'status':'ok','pass':True,'score':float(ns['SCORE']),'complexity':10}))"
        )
        rc_d, _, err_d = _capture_dispatch([
            "init", "--id", "drain-exit", "--mode", "spec", "--goal", "g",
            "--keep", "schedule.py", "--eval-json", json.dumps([sys.executable, "-c", slow_eval]),
            "--min", "--max-legs", "1", "--workspace", spec_dir,
        ])
        self.assertEqual(rc_d, 0, err_d)
        ctrl_d = climb_cmd.ClimbController("drain-exit", cfg=_fake_cfg())

        sub_box: dict = {}

        def fake_nonwait_submit(prompt, role, workspace, **kwargs):
            if kwargs.get("zero_tools"):
                return _oneshot_result('{"target": 4.0, "direction": "below"}')
            _write_schedule(workspace, 4.0, 10)

            def _submit():
                with mock.patch.dict(os.environ, {"THEBEES_CLIMB_WS": workspace}):
                    sub_box["rc"], sub_box["out"], sub_box["err"] = _capture_dispatch(["submit", "--timeout", "5"])

            sub_t = threading.Thread(target=_submit, daemon=True)
            sub_t.start()
            deadline = time.monotonic() + 5.0
            while sub_t.is_alive() and time.monotonic() < deadline:
                kwargs["on_poll"](kwargs["stream_log_path"], 0, 0.1)
                time.sleep(0.02)
            sub_t.join(timeout=2.0)
            return _oneshot_result("done", seat_name="codex", harness="codex")

        with (
            mock.patch.object(climb_cmd.headroom, "scores", return_value={"claude-main": 90.0, "codex": 80.0}),
            mock.patch.object(run_cmd, "invoke_oneshot", side_effect=fake_nonwait_submit),
        ):
            summary_d = ctrl_d.run()
        self.assertEqual(sub_box.get("rc"), 0, sub_box.get("err"))
        self.assertEqual(json.loads(sub_box["out"])["status"], "queued")
        self.assertTrue(ctrl_d.queue.is_idle())
        self.assertEqual(summary_d["incumbent_score"], 4.0)
        with open(os.path.join(ctrl_d.cdir, "best", "schedule.py"), encoding="utf-8") as handle:
            self.assertIn("SCORE = 4.0", handle.read())

    def test_run_harness_and_no_local_flags(self):
        repo = os.path.join(self.tmp.name, "repo-flags")
        _init_git_repo(repo)
        rc, _, err = _capture_dispatch([
            "init", "--id", "flag-test", "--mode", "git", "--workspace", repo,
            "--goal", "Minimize score", "--keep", "schedule.py",
            "--eval-json", json.dumps([sys.executable, EVAL_TOY]),
            "--min", "--confirm-runs", "1", "--max-legs", "1", "--max-gpu-evals", "2",
        ])
        self.assertEqual(rc, 0, err)

        cfg = _fake_cfg()
        cfg["seats"]["omp-local"] = {"kind": "omp", "local": True, "pool": "studio"}
        cfg["local"] = {"roles": ["worker"], "bonus": 100}

        with self.assertRaises(ValueError):
            climb_cmd.ClimbController("flag-test", harness="nonexistent", cfg=cfg)
        with self.assertRaises(ValueError):
            climb_cmd.ClimbController("flag-test", harness="omp-local", no_local=True, cfg=cfg)

        seen_worker: list[tuple[str | None, dict]] = []

        def fake_oneshot(prompt, role, workspace, **kwargs):
            if kwargs.get("zero_tools"):
                return _oneshot_result('{"target": 4.0, "direction": "below"}')
            seen_worker.append((kwargs.get("harness"), dict(kwargs.get("cfg") or {})))
            return _oneshot_result("done", seat_name="claude-main", harness="claude")

        ctrl = climb_cmd.ClimbController("flag-test", harness="claude-main", no_local=True, cfg=cfg)
        self.assertNotIn("omp-local", ctrl.worker_cfg["seats"])
        self.assertEqual(ctrl.worker_cfg["local"]["roles"], [])
        self.assertIn("omp-local", ctrl.cfg["seats"])

        with (
            mock.patch.object(climb_cmd.headroom, "scores", return_value={"claude-main": 90.0, "codex": 80.0}),
            mock.patch.object(run_cmd, "invoke_oneshot", side_effect=fake_oneshot),
        ):
            ctrl.run()

        self.assertEqual(len(seen_worker), 1)
        pinned_harness, worker_cfg = seen_worker[0]
        self.assertEqual(pinned_harness, "claude-main")
        self.assertNotIn("omp-local", worker_cfg["seats"])
        self.assertEqual(worker_cfg["local"]["bonus"], 0)

    def test_worker_prompt_anti_anchoring_stance_and_controller_wiring(self):
        plan = climb.Plan(
            climb_id="stance-test",
            goal="Beat incumbent without triggering {STANCE} cascade",
            mode="git",
            base_ref="HEAD",
            keep=["schedule.py"],
            eval_argv=[sys.executable, EVAL_TOY],
            direction="min",
        )
        tight = climb_cmd._render_worker_prompt(plan, "any", tier="tight", stalls=0)
        self.assertNotIn("## Anti-anchoring stance", tight)
        self.assertIn("Beat incumbent without triggering {STANCE} cascade", tight)
        self.assertIn("schedule.py\n\n## Rules", tight)

        bold = climb_cmd._render_worker_prompt(plan, "any", tier="bold", stalls=0)
        self.assertIn("## Anti-anchoring stance", bold)
        self.assertIn("Beat incumbent without triggering {STANCE} cascade", bold)
        self.assertIn("schedule.py\n\n## Anti-anchoring stance", bold)

        stalled = climb_cmd._render_worker_prompt(plan, "any", tier="tight", stalls=1)
        self.assertIn("## Anti-anchoring stance", stalled)

        repo = os.path.join(self.tmp.name, "repo-stance")
        _init_git_repo(repo)
        rc, _, err = _capture_dispatch([
            "init", "--id", "stance-e2e", "--mode", "git", "--workspace", repo,
            "--goal", "Minimize score", "--keep", "schedule.py",
            "--eval-json", json.dumps([sys.executable, EVAL_TOY]),
            "--min", "--confirm-runs", "1", "--max-legs", "3", "--max-gpu-evals", "2",
            "--lane", "alpha", "--lane", "beta",
        ])
        self.assertEqual(rc, 0, err)

        seen_prompts: list[str] = []
        seen_lock = threading.Lock()
        barrier = threading.Barrier(3, timeout=5.0)

        def fake_oneshot(prompt, role, workspace, **kwargs):
            if kwargs.get("zero_tools"):
                return _oneshot_result('{"target": 4.0, "direction": "below"}')
            with seen_lock:
                seen_prompts.append(prompt)
            barrier.wait()
            return _oneshot_result("done", seat_name="codex", harness="codex")

        ctrl = climb_cmd.ClimbController("stance-e2e", workers=3, cfg=_fake_cfg())
        with (
            mock.patch.object(climb_cmd.headroom, "scores", return_value={"claude-main": 90.0, "codex": 80.0}),
            mock.patch.object(run_cmd, "invoke_oneshot", side_effect=fake_oneshot),
        ):
            ctrl.run()

        self.assertEqual(len(seen_prompts), 3)
        bold_prompts = [p for p in seen_prompts if "## Anti-anchoring stance" in p]
        plain_prompts = [p for p in seen_prompts if "## Anti-anchoring stance" not in p]
        self.assertEqual(len(bold_prompts), 1)
        self.assertEqual(len(plain_prompts), 2)
        self.assertIn("Lane: any\n", bold_prompts[0])

        # Serial 1-worker, 3-leg stall check: (tight,0,False) -> (bold,1,True) -> (medium,2,True)
        rc_s, _, err_s = _capture_dispatch([
            "init", "--id", "stance-stall", "--mode", "git", "--workspace", repo,
            "--goal", "Minimize score", "--keep", "schedule.py",
            "--eval-json", json.dumps([sys.executable, EVAL_TOY]),
            "--min", "--confirm-runs", "1", "--max-legs", "3", "--max-gpu-evals", "2",
        ])
        self.assertEqual(rc_s, 0, err_s)

        serial_prompts: list[str] = []

        def fake_serial(prompt, role, workspace, **kwargs):
            if kwargs.get("zero_tools"):
                return _oneshot_result('{"target": 4.0, "direction": "below"}')
            serial_prompts.append(prompt)
            return _oneshot_result("done", seat_name="codex", harness="codex")

        ctrl_s = climb_cmd.ClimbController("stance-stall", workers=1, cfg=_fake_cfg())
        with (
            mock.patch.object(climb_cmd.headroom, "scores", return_value={"claude-main": 90.0, "codex": 80.0}),
            mock.patch.object(run_cmd, "invoke_oneshot", side_effect=fake_serial),
        ):
            ctrl_s.run()

        self.assertEqual(len(serial_prompts), 3)
        self.assertEqual(
            ["## Anti-anchoring stance" in p for p in serial_prompts],
            [False, True, True],
        )


if __name__ == "__main__":
    unittest.main()
