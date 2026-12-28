"""Live, cached usage readings: refresh_minutes, cross-process cache/locks, Fable model limit, and `thebees headroom refresh`."""
import contextlib
import datetime
import json
import math
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import zoneinfo
from unittest import mock

from thebees import config as thebees_config
from thebees import headroom, spawn, usage_live

try:
    from tests.e2e_isolation import isolate_redis_keys
    from tests.test_worker_e2e import SRC, URL, wait_gone
except ModuleNotFoundError:
    from e2e_isolation import isolate_redis_keys
    from test_worker_e2e import SRC, URL, wait_gone

DAY = 86400
ZONE = zoneinfo.ZoneInfo("America/New_York")


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class LiveCase(unittest.TestCase):
    """Isolated scratch HOME, THEBEES_STATE_DIR, CODEX_HOME, PATH and THEBEES_CONFIG. Never touches real home dirs."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.state = os.path.join(self.tmp, "state")
        self.codex = os.path.join(self.tmp, "codex")
        self.bindir = os.path.join(self.tmp, "bin")
        for folder in (self.home, self.state, self.codex, self.bindir):
            os.makedirs(folder, exist_ok=True)
        self.prefix = isolate_redis_keys(self)
        self.env = {
            "THEBEES_KEY_PREFIX": self.prefix,
            "HOME": self.home,
            "THEBEES_HOME": self.home,
            "THEBEES_STATE_DIR": self.state,
            "CODEX_HOME": self.codex,
            "THEBEES_CONFIG": os.path.join(self.tmp, "thebees.yaml"),
            "THEBEES_REDIS_URL": URL,
            "PATH": f"{self.bindir}:/usr/bin:/bin",
            "PYTHONPATH": os.pathsep.join(p for p in (SRC, os.environ.get("PYTHONPATH", "")) if p),
        }

    def use(self, text):
        with open(self.env["THEBEES_CONFIG"], "w", encoding="utf-8") as f:
            f.write(text)

    def cfg(self):
        return thebees_config.load(self.env["THEBEES_CONFIG"])

    def script(self, relpath, body, executable=True):
        path = os.path.join(self.tmp, relpath)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(path, os.stat(path).st_mode | (stat.S_IXUSR if executable else 0))
        return path

    def thebees(self, *args, env=None):
        try:
            from tests.inproc_cli import run_cli_inproc
        except ModuleNotFoundError:
            from inproc_cli import run_cli_inproc
        return run_cli_inproc(args, env={**self.env, **(env or {})}, timeout=60)

    def seats(self, env=None):
        res = self.thebees("--json", "headroom", env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)["seats"]

    def inproc(self, **patches):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {
            "HOME": self.home,
            "THEBEES_HOME": self.home,
            "THEBEES_STATE_DIR": self.state,
            "CODEX_HOME": self.codex,
            "PATH": self.env["PATH"],
        }, clear=False))
        for name, value in patches.items():
            stack.enter_context(mock.patch.object(headroom, name, value))

    def when(self, hours):
        at = datetime.datetime.now(ZONE) + datetime.timedelta(hours=hours)
        clock = at.strftime("%I:%M%p").lstrip("0").lower().replace(":00", "")
        return f"{at.strftime('%b')} {at.day} at {clock} (America/New_York)"

    def claude_report(self, session=80, week=35, fable=15):
        lines = ["You are currently using your subscription to power your Claude Code usage", ""]
        if session is not None:
            lines.append(f"Current session: {session}% used · resets {self.when(2)}")
        if week is not None:
            lines.append(f"Current week (all models): {week}% used · resets {self.when(72)}")
        if fable is not None:
            lines.append(f"Current week (Fable): {fable}% used · resets {self.when(72)}")
        return "\n".join(lines) + "\n"

    def fake_claude(self, name="claude", report="", body=None):
        calls = os.path.join(self.tmp, f"{name}-calls")
        rep = self.script(f"{name}-report.txt", report, executable=False)
        script_body = f'#!/bin/sh\necho "$PWD|${{CLAUDE_CONFIG_DIR:-}}|$*" >> "{calls}"\n' + (body or f'cat "{rep}"\n')
        return self.script(f"bin/{name}", script_body), calls

    def put_claude_status(self, account, week_used=10, five_used=20, age_s=0, fable=None):
        now = time.time()
        limits = {
            "five_hour": {"used_percentage": five_used, "resets_at": now + 3600},
            "seven_day": {"used_percentage": week_used, "resets_at": now + 3 * DAY},
        }
        if fable is not None:
            limits["fable"] = {"used_percentage": fable, "resets_at": now + 3 * DAY}
        path = os.path.join(self.state, ".headroom", "claude", f"{account}.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"rate_limits": limits}, f)
        stamp = now - age_s
        os.utime(path, (stamp, stamp))
        return path

    def fake_codex(self, name="codex", live=None, extra_result=None, body=None):
        calls = os.path.join(self.tmp, f"{name}-calls")
        result = {"rateLimits": live} if live is not None else {}
        if extra_result:
            result.update(extra_result)
        reply = json.dumps({"id": 2, "result": result})
        default_body = (
            'while IFS= read -r line; do\n'
            '  case "$line" in\n'
            '    *\'"id": 1\'*) echo \'{"id":1,"result":{}}\' ;;\n'
            f'    *rateLimits/read*) echo \'{{"method":"note"}}\'; printf \'%s\\n\' \'{reply}\' ;;\n'
            '  esac\n'
            'done\n'
        )
        script_body = f'#!/bin/sh\necho "$PWD|${{CODEX_HOME:-}}|$*" >> "{calls}"\n' + (body or default_body)
        return self.script(f"bin/{name}", script_body), calls

    def codex_live(self, **overrides):
        return {
            "primary": {"usedPercent": 20, "windowDurationMins": 300, "resetsAt": int(time.time() + 3600)},
            "secondary": {"usedPercent": 35, "windowDurationMins": 10080, "resetsAt": int(time.time() + 3 * DAY)},
            "planType": "pro",
            "rateLimitReachedType": None,
            **overrides,
        }

    def put_codex_rollout(self, records, name="rollout-a.jsonl", codex_home=None, mtime_age=10):
        folder = os.path.join(codex_home or self.codex, "sessions", "2026", "12", "01")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        lines = [json.dumps({"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}})
                 for ts, limits in records]
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        stamp = time.time() - mtime_age
        os.utime(path, (stamp, stamp))
        return path

    def stamp(self, minutes_ago):
        return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 60 * minutes_ago))

    def calls(self, path):
        return read_text(path).splitlines() if os.path.exists(path) else []


class ConfigValidationTest(LiveCase):
    def refuses(self, text, key):
        self.use(text)
        res = self.thebees("headroom")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(key, res.stderr + res.stdout)

    def test_refresh_minutes_accepts_zero_and_positive_and_refuses_bad_values(self):
        self.use("headroom: {refresh_minutes: 0}\nseats:\n  a: {kind: cmd}\n")
        self.assertEqual(self.cfg()["headroom"]["refresh_minutes"], 0.0)
        self.use("headroom: {refresh_minutes: 15}\nseats:\n  a: {kind: cmd}\n")
        self.assertEqual(self.cfg()["headroom"]["refresh_minutes"], 15.0)
        for bad in ("-1", "fast", "true", ".nan", ".inf"):
            with self.subTest(bad=bad):
                self.refuses(f"headroom: {{refresh_minutes: {bad}}}\nseats:\n  a: {{kind: cmd}}\n", "headroom.refresh_minutes")

    def test_model_limit_key_is_validated(self):
        self.use(
            "seats:\n  claude: {kind: claude}\n"
            "models:\n  - {model: claude-fable-5-2, index: 58, seats: [claude], limit: fable}\n"
        )
        self.assertEqual(self.cfg()["models"][0]["limit"], "fable")
        for bad in ("5", '""', "[fable]", '"../x"'):
            with self.subTest(bad=bad):
                self.refuses(
                    f"seats:\n  claude: {{kind: claude}}\nmodels:\n  - {{model: m, index: 50, seats: [claude], limit: {bad}}}\n",
                    "limit",
                )


class ClaudeLiveTest(LiveCase):
    def test_stale_status_line_is_refreshed_live_once_with_0600_cache_and_source_live(self):
        _, calls = self.fake_claude("claude-sigint", self.claude_report(session=80, week=35, fable=15))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
        )
        self.put_claude_status("claude-sigint", week_used=10, age_s=3600)
        first = self.seats()["claude-sigint"]
        second = self.seats()["claude-sigint"]
        self.assertEqual(len(self.calls(calls)), 1)
        self.assertIn("-p /usage --setting-sources  --strict-mcp-config --no-session-persistence", self.calls(calls)[0])
        self.assertEqual(first["source"], "live")
        self.assertEqual(second["source"], "live")
        self.assertAlmostEqual(first["score"], 65 - 14 * 3, delta=1.5)
        self.assertIn("fable", first["limits"])
        self.assertAlmostEqual(first["limits"]["fable"]["used"], 15.0)
        live_cache = os.path.join(self.state, ".headroom", "claude", "claude-sigint.live.json")
        self.assertEqual(stat.S_IMODE(os.stat(live_cache).st_mode), 0o600)

    def test_live_read_without_a_reset_keeps_the_status_line_reset(self):
        report = "Current week (all models): 35% used · resets someday (Nowhere/Land)\n"
        self.fake_claude("claude-sigint", report)
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
        )
        self.put_claude_status("claude-sigint", week_used=10, age_s=3600)
        for seat in (self.seats()["claude-sigint"], self.seats()["claude-sigint"]):
            self.assertEqual(seat["source"], "live")
            self.assertAlmostEqual(seat["score"], 65 - 14 * 3, delta=1.5)

    def test_fresh_status_line_is_used_as_session_without_live_read(self):
        _, calls = self.fake_claude("claude-sigint", self.claude_report(week=90))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
        )
        self.put_claude_status("claude-sigint", week_used=20, age_s=120)
        seat = self.seats()["claude-sigint"]
        self.assertEqual(seat["source"], "session")
        self.assertEqual(self.calls(calls), [])
        self.assertAlmostEqual(seat["score"], 80 - 14 * 3, delta=1.5)

    def test_newer_status_line_wins_over_saved_live_read_while_keeping_fable_limit(self):
        _, calls = self.fake_claude("claude-sigint", self.claude_report(week=35, fable=85))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
        )
        self.put_claude_status("claude-sigint", week_used=10, age_s=3600)
        self.assertEqual(self.seats()["claude-sigint"]["source"], "live")
        self.assertEqual(len(self.calls(calls)), 1)
        self.put_claude_status("claude-sigint", week_used=55, age_s=-5)
        seat = self.seats()["claude-sigint"]
        self.assertEqual(seat["source"], "session")
        self.assertAlmostEqual(seat["score"], 45 - 14 * 3, delta=1.5)
        self.assertAlmostEqual(seat["limits"]["fable"]["used"], 85.0)
        self.assertEqual(len(self.calls(calls)), 1)

    def test_refresh_minutes_zero_disables_live_reads(self):
        _, calls = self.fake_claude("claude-sigint", self.claude_report(week=80))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 0}\n"
            "seats:\n  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
        )
        self.put_claude_status("claude-sigint", week_used=20, age_s=7200)
        seat = self.seats()["claude-sigint"]
        self.assertEqual(seat["source"], "session")
        self.assertEqual(self.calls(calls), [])

    def test_launcher_with_claude_config_dir_passes_it_to_live_read(self):
        _, calls = self.fake_claude("claude", self.claude_report(week=40))
        cfg_dir = os.path.join(self.home, ".claude-work")
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            f"seats:\n  work: {{kind: claude, launcher: [env, CLAUDE_CONFIG_DIR={cfg_dir}, claude]}}\n"
        )
        seat = self.seats()["work"]
        self.assertEqual(seat["source"], "live")
        self.assertEqual(len(self.calls(calls)), 1)
        self.assertIn(cfg_dir, self.calls(calls)[0])

    def test_failed_live_read_keeps_old_reading_notes_it_and_waits_a_minute(self):
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
        )
        self.put_claude_status("claude-sigint", week_used=20, age_s=3600)
        failed = os.path.join(self.state, ".headroom", "claude", "claude-sigint.live.failed")
        for body in ("exit 1\n", "echo 'Using API key'\n"):
            with self.subTest(body=body):
                if os.path.exists(failed):
                    os.remove(failed)
                _, calls = self.fake_claude("claude-sigint", "", body=body)
                if os.path.exists(calls):
                    os.remove(calls)
                first = self.seats()["claude-sigint"]
                second = self.seats()["claude-sigint"]
                self.assertAlmostEqual(first["score"], 80 - 14 * 3, delta=1.5)
                self.assertEqual(first["source"], "session")
                self.assertTrue(first["note"])
                self.assertTrue(second["note"])
                self.assertEqual(len(self.calls(calls)), 1)

    def test_concurrent_process_uses_old_value_while_another_holds_refresh_lock(self):
        started = os.path.join(self.tmp, "live-started")
        gate = os.path.join(self.tmp, "live-release")
        rep = self.script("slow-report.txt", self.claude_report(week=70), executable=False)
        body = (
            f'touch "{started}"\n'
            f'i=0; while [ ! -f "{gate}" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done\n'
            f'cat "{rep}"\n'
        )
        _, calls = self.fake_claude("claude-sigint", "", body=body)
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
        )
        self.put_claude_status("claude-sigint", week_used=20, age_s=3600)
        first_proc = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--json", "headroom"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
        )
        self.addCleanup(first_proc.kill)
        deadline = time.monotonic() + 15
        while not os.path.exists(started) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(os.path.exists(started))
        t0 = time.monotonic()
        second = self.seats()["claude-sigint"]
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(second["source"], "session")
        self.assertAlmostEqual(second["score"], 80 - 14 * 3, delta=1.5)
        open(gate, "w").close()
        out, err = first_proc.communicate(timeout=15)
        self.assertEqual(first_proc.returncode, 0, err)
        first = json.loads(out)["seats"]["claude-sigint"]
        self.assertEqual(first["source"], "live")
        self.assertAlmostEqual(first["score"], 30 - 14 * 3, delta=1.5)
        self.assertEqual(len(self.calls(calls)), 1)


class CodexLiveTest(LiveCase):
    DEPLETED = {
        "limit_id": "premium", "primary": None, "secondary": None,
        "rate_limit_reached_type": "workspace_owner_credits_depleted",
    }

    def healthy_rollout(self, secondary_used=25):
        now = time.time()
        return {
            "primary": {"used_percent": 10, "window_minutes": 300, "resets_at": int(now + 3600)},
            "secondary": {"used_percent": secondary_used, "window_minutes": 10080, "resets_at": int(now + 3 * DAY)},
            "rate_limit_reached_type": None,
        }

    def test_stale_depleted_rollout_recovers_via_live_app_server_and_caches_at_0600(self):
        _, calls = self.fake_codex("codex", self.codex_live())
        self.use("headroom: {daily_pct: 14, floor_pct: 5}\nseats:\n  codex: {kind: codex}\n")
        self.put_codex_rollout([(self.stamp(45), self.DEPLETED)])
        first = self.seats()["codex"]
        second = self.seats()["codex"]
        self.assertEqual(first["source"], "live")
        self.assertTrue(math.isfinite(first["score"]))
        self.assertAlmostEqual(first["score"], 65 - 14 * 3, delta=1.5)
        self.assertEqual(second["source"], "live")
        self.assertEqual(self.calls(calls), [f"{self.calls(calls)[0].split('|')[0]}|{self.codex}|app-server"])
        caches = [p for p in os.listdir(os.path.join(self.state, ".headroom", "codex")) if p.endswith(".live.json")]
        self.assertEqual(len(caches), 1)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.state, ".headroom", "codex", caches[0])).st_mode), 0o600)

    def test_ordinary_usage_allowed_false_throttles_seat(self):
        self.fake_codex("codex", self.codex_live(), extra_result={"ordinaryUsageAllowed": False})
        self.use("headroom: {daily_pct: 14, floor_pct: 5}\nseats:\n  codex: {kind: codex}\n")
        seat = self.seats()["codex"]
        self.assertEqual(seat["score"], "throttled")
        self.assertEqual(seat["source"], "live")
        self.assertTrue(seat["note"])

    def test_recent_rollout_is_used_without_live_read(self):
        _, calls = self.fake_codex("codex", self.codex_live(rateLimitReachedType="workspace_owner_credits_depleted"))
        self.use("headroom: {daily_pct: 14, floor_pct: 5}\nseats:\n  codex: {kind: codex}\n")
        self.put_codex_rollout([(self.stamp(3), self.healthy_rollout(secondary_used=20))])
        seat = self.seats()["codex"]
        self.assertEqual(seat["source"], "session")
        self.assertTrue(math.isfinite(seat["score"]))
        self.assertEqual(self.calls(calls), [])

    def test_newer_rollout_beats_saved_live_read(self):
        self.fake_codex("codex", self.codex_live())
        self.use("headroom: {daily_pct: 14, floor_pct: 5}\nseats:\n  codex: {kind: codex}\n")
        self.assertEqual(self.seats()["codex"]["source"], "live")
        self.put_codex_rollout([(self.stamp(-1), self.DEPLETED)])
        seat = self.seats()["codex"]
        self.assertEqual(seat["source"], "session")
        self.assertEqual(seat["score"], "throttled")

    def test_failed_codex_live_read_keeps_old_rollout_notes_it_and_waits_a_minute(self):
        self.use("headroom: {daily_pct: 14, floor_pct: 5}\nseats:\n  codex: {kind: codex}\n")
        self.put_codex_rollout([(self.stamp(45), self.healthy_rollout(secondary_used=20))])
        _, calls = self.fake_codex("codex", body="exit 1\n")
        first = self.seats()["codex"]
        second = self.seats()["codex"]
        self.assertAlmostEqual(first["score"], 80 - 14 * 3, delta=1.5)
        self.assertEqual(first["source"], "session")
        self.assertTrue(first["note"])
        self.assertTrue(second["note"])
        self.assertEqual(len(self.calls(calls)), 1)


class LimitsAndCleanupTest(LiveCase):
    def test_local_seats_never_run_live_reads(self):
        _, c_calls = self.fake_claude("claude", self.claude_report())
        _, x_calls = self.fake_codex("codex", self.codex_live())
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n"
            "  local-c: {kind: claude, local: true, endpoint: 'http://127.0.0.1:8080'}\n"
            "  local-x: {kind: codex, local: true, endpoint: 'http://127.0.0.1:8080'}\n"
        )
        self.seats()
        res = self.thebees("headroom", "refresh")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.calls(c_calls), [])
        self.assertEqual(self.calls(x_calls), [])

    def test_hung_live_read_kills_process_group_and_removes_temp_dir(self):
        pid_file = os.path.join(self.tmp, "child-pid")
        cwd_file = os.path.join(self.tmp, "child-cwd")
        body = (
            f'pwd > "{cwd_file}"\n'
            f'sleep 60 &\n'
            f'echo $! > "{pid_file}"\n'
            'exec sleep 60\n'
        )
        self.fake_claude("claude", "", body=body)
        self.use("headroom: {daily_pct: 14, floor_pct: 5}\nseats:\n  claude: {kind: claude}\n")
        self.put_claude_status("claude", week_used=20, age_s=3600)
        self.inproc(LIVE_READ_TIMEOUT=0.5, METER_DEADLINE=2.0)
        result = {}
        t0 = time.monotonic()
        reader = threading.Thread(target=lambda: result.update(headroom.read_clouds(self.cfg(), time.time())), daemon=True)
        reader.start()
        deadline = time.monotonic() + 15
        while not os.path.exists(pid_file) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(os.path.exists(pid_file))
        reader.join(timeout=15)
        self.assertFalse(reader.is_alive())
        self.assertLess(time.monotonic() - t0, 15)
        self.assertAlmostEqual(result["claude"]["score"], 80 - 14 * 3, delta=1.5)
        self.assertTrue(result["claude"]["note"])
        child_pid = int(read_text(pid_file).strip())
        self.assertTrue(wait_gone(child_pid), f"pid {child_pid} outlived its process group")
        self.assertFalse(os.path.exists(read_text(cwd_file).strip()))


class FableLimitAndDisplayTest(LiveCase):
    def test_table_shows_age_source_and_fable_limit(self):
        self.fake_claude("claude-sigint", self.claude_report(session=40, week=55, fable=15))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
        )
        res = self.thebees("headroom")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("SOURCE", res.stdout)
        self.assertIn("live", res.stdout)
        self.assertRegex(res.stdout, r"(?i)fable.*15%")

    def test_fable_limit_near_zero_throttles_only_fable_model(self):
        self.fake_claude("claude-a", self.claude_report(session=20, week=20, fable=97))
        self.fake_claude("claude-b", self.claude_report(session=20, week=50, fable=10))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n"
            "  claude-a: {kind: claude, launcher: [claude-a]}\n"
            "  claude-b: {kind: claude, launcher: [claude-b]}\n"
            "models:\n"
            "  - {model: claude-fable-5-2, index: 60, seats: [claude-a, claude-b], limit: fable}\n"
            "  - {model: claude-sonnet-5-5, index: 52, seats: [claude-a, claude-b]}\n"
            "roles:\n"
            "  fable: {min: 58, max: 62}\n"
            "  worker: {min: 45, max: 55}\n"
        )
        fable_pick = json.loads(self.thebees("headroom", "--pick", "fable").stdout)
        worker_pick = json.loads(self.thebees("headroom", "--pick", "worker").stdout)
        self.assertEqual(fable_pick["harness"], "claude-b")
        self.assertEqual(worker_pick["harness"], "claude-a")

    def test_tighter_non_throttled_fable_limit_lowers_only_fable_score(self):
        self.fake_claude("claude-a", self.claude_report(session=20, week=10, fable=80))
        self.fake_claude("claude-b", self.claude_report(session=20, week=40, fable=20))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n"
            "  claude-a: {kind: claude, launcher: [claude-a]}\n"
            "  claude-b: {kind: claude, launcher: [claude-b]}\n"
            "models:\n"
            "  - {model: claude-fable-5-2, index: 60, seats: [claude-a, claude-b], limit: fable}\n"
            "  - {model: claude-sonnet-5-5, index: 52, seats: [claude-a, claude-b]}\n"
            "roles:\n"
            "  fable: {min: 58, max: 62}\n"
            "  worker: {min: 45, max: 55}\n"
        )
        fable_pick = json.loads(self.thebees("headroom", "--pick", "fable").stdout)
        worker_pick = json.loads(self.thebees("headroom", "--pick", "worker").stdout)
        self.assertEqual(fable_pick["harness"], "claude-b")
        self.assertEqual(worker_pick["harness"], "claude-a")


class RefreshCommandTest(LiveCase):
    def test_refresh_updates_every_cloud_seat_and_exits_0_with_one_line_per_seat(self):
        _, c_calls = self.fake_claude("claude", self.claude_report(week=30))
        _, x_calls = self.fake_codex("codex", self.codex_live())
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n"
            "  claude: {kind: claude, launcher: [claude]}\n"
            "  codex: {kind: codex}\n"
            "  gpu: {kind: claude, local: true, endpoint: 'http://127.0.0.1:8080'}\n"
        )
        res = self.thebees("headroom", "refresh")
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = res.stdout.strip().splitlines()
        seats_out = {line.split("\t")[0]: line for line in lines}
        self.assertIn("claude", seats_out)
        self.assertIn("codex", seats_out)
        self.assertNotIn("gpu", seats_out)
        self.assertIn("refreshed", seats_out["claude"])
        self.assertIn("refreshed", seats_out["codex"])
        self.assertEqual(len(self.calls(c_calls)), 1)
        self.assertEqual(len(self.calls(x_calls)), 1)

    def test_refresh_if_older_skips_fresh_seats_and_refreshes_stale_seats(self):
        _, c_calls = self.fake_claude("claude", self.claude_report(week=30))
        _, x_calls = self.fake_codex("codex", self.codex_live())
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n"
            "  claude: {kind: claude, launcher: [claude]}\n"
            "  codex: {kind: codex}\n"
        )
        self.put_claude_status("claude", week_used=20, age_s=60)
        res = self.thebees("headroom", "refresh", "--if-older", "10")
        self.assertEqual(res.returncode, 0, res.stderr)
        seats_out = {line.split("\t")[0]: line for line in res.stdout.strip().splitlines()}
        self.assertIn("fresh", seats_out["claude"])
        self.assertIn("refreshed", seats_out["codex"])
        self.assertEqual(self.calls(c_calls), [])
        self.assertEqual(len(self.calls(x_calls)), 1)

    def test_refresh_exits_zero_when_a_seat_fails_and_refuses_bad_if_older(self):
        self.fake_claude("claude", "", body="exit 1\n")
        self.use("headroom: {daily_pct: 14, floor_pct: 5}\nseats:\n  claude: {kind: claude, launcher: [claude]}\n")
        res = self.thebees("headroom", "refresh")
        self.assertEqual(res.returncode, 0, res.stderr)
        seats_out = {line.split("\t")[0]: line for line in res.stdout.strip().splitlines()}
        self.assertIn("failed", seats_out["claude"])
        bad = self.thebees("headroom", "refresh", "--if-older", "-5")
        self.assertEqual(bad.returncode, 2)

    def test_refresh_deduplicates_shared_claude_account_and_refreshes_agy(self):
        _, c_calls = self.fake_claude("claude-sigint", self.claude_report(week=30))
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        quota = self.script("quota.tsv", f"Gemini Models\tWeekly Limit Remaining\t70%\t{week}\n", executable=False)
        agy_calls = os.path.join(self.tmp, "agy-calls")
        agy = self.script("bin/fake-agy", f'#!/bin/sh\necho x >> "{agy_calls}"\ncat "{quota}"\n')
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n"
            "  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
            "  omp: {kind: omp, meter: claude, account: claude-sigint}\n"
            f"  agy: {{kind: agy, command: ['{agy}']}}\n"
        )
        res = self.thebees("headroom", "refresh", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["claude-sigint"]["status"], "refreshed")
        self.assertEqual(data["omp"]["status"], "refreshed")
        self.assertEqual(data["agy"]["status"], "refreshed")
        self.assertEqual(len(self.calls(c_calls)), 1)
        self.assertEqual(len(self.calls(agy_calls)), 1)


class EdgeCaseTest(LiveCase):
    def test_parse_claude_usage_handles_time_only_missing_reset_unknown_zone_ansi_and_api_key(self):
        now = datetime.datetime(2026, 12, 1, 16, 0, tzinfo=ZONE).timestamp()
        text = (
            "\x1b[1mCurrent session: 80% used · resets 6:30pm (America/New_York)\x1b[0m\n"
            "Current week (all models): 12.5% used\n"
            "Current week (Fable): 7% used · resets soon (Nowhere/Land)\n"
        )
        parsed = usage_live.parse_claude_usage(text, now=now)
        self.assertEqual(parsed["five_hour"]["used_percentage"], 80.0)
        self.assertAlmostEqual((parsed["five_hour"]["resets_at"] - now) / 3600.0, 2.5, delta=0.05)
        self.assertEqual(parsed["seven_day"], {"used_percentage": 12.5, "resets_at": None})
        self.assertEqual(parsed["fable"], {"used_percentage": 7.0, "resets_at": None})
        self.assertEqual(usage_live.parse_claude_usage("You are currently using an API key.\n", now=now), {})

    def test_parse_claude_usage_keeps_reset_after_pace_segment(self):
        now = datetime.datetime(2026, 12, 15, 11, 51, tzinfo=ZONE).timestamp()
        text = (
            "Current week (all models): 1% used · day 3 of 7 · resets Dec 19 at 11pm (America/New_York)\n"
            "Current week (Fable): 2% used · resets Dec 19 at 11pm (America/New_York)\n"
        )
        parsed = usage_live.parse_claude_usage(text, now=now)
        reset = datetime.datetime(2026, 12, 19, 23, 0, tzinfo=ZONE).timestamp()
        self.assertEqual(parsed["seven_day"], {"used_percentage": 1.0, "resets_at": reset})
        self.assertEqual(parsed["fable"], {"used_percentage": 2.0, "resets_at": reset})

    def test_codex_hung_app_server_kills_process_group_and_cleans_temp_dir(self):
        pid_file = os.path.join(self.tmp, "codex-child-pid")
        cwd_file = os.path.join(self.tmp, "codex-child-cwd")
        body = (
            f'pwd > "{cwd_file}"\n'
            'sleep 60 &\n'
            f'echo $! > "{pid_file}"\n'
            'exec sleep 60\n'
        )
        self.fake_codex("codex", body=body)
        self.use("headroom: {daily_pct: 14, floor_pct: 5}\nseats:\n  codex: {kind: codex}\n")
        self.put_codex_rollout([(self.stamp(45), {
            "primary": {"used_percent": 10, "window_minutes": 300, "resets_at": int(time.time() + 3600)},
            "secondary": {"used_percent": 20, "window_minutes": 10080, "resets_at": int(time.time() + 3 * DAY)},
            "rate_limit_reached_type": None,
        })])
        self.inproc(LIVE_READ_TIMEOUT=0.5, METER_DEADLINE=2.0)
        result = {}
        t0 = time.monotonic()
        reader = threading.Thread(target=lambda: result.update(headroom.read_clouds(self.cfg(), time.time())), daemon=True)
        reader.start()
        deadline = time.monotonic() + 15
        while not os.path.exists(pid_file) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(os.path.exists(pid_file))
        reader.join(timeout=15)
        self.assertFalse(reader.is_alive())
        self.assertLess(time.monotonic() - t0, 15)
        self.assertAlmostEqual(result["codex"]["score"], 80 - 14 * 3, delta=1.5)
        self.assertTrue(result["codex"]["note"])
        child_pid = int(read_text(pid_file).strip())
        self.assertTrue(wait_gone(child_pid), f"pid {child_pid} outlived its process group")
        self.assertFalse(os.path.exists(read_text(cwd_file).strip()))

    def test_codex_custom_launcher_and_codex_home_are_used(self):
        alt_home = os.path.join(self.tmp, "codex-alt")
        os.makedirs(alt_home, exist_ok=True)
        _, calls = self.fake_codex("codex-alt", self.codex_live())
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            f"seats:\n  alt: {{kind: codex, launcher: [env, CODEX_HOME={alt_home}, codex-alt]}}\n"
        )
        seat = self.seats()["alt"]
        self.assertEqual(seat["source"], "live")
        self.assertEqual(len(self.calls(calls)), 1)
        self.assertIn(alt_home, self.calls(calls)[0])

    def test_account_limit_tighter_than_fable_still_governs_fable_and_single_seat_fable_throttle_only_blocks_fable(self):
        self.fake_claude("claude-a", self.claude_report(session=20, week=85, fable=10))
        self.fake_claude("claude-b", self.claude_report(session=20, week=30, fable=20))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n"
            "  claude-a: {kind: claude, launcher: [claude-a]}\n"
            "  claude-b: {kind: claude, launcher: [claude-b]}\n"
            "models:\n"
            "  - {model: claude-fable-5-2, index: 60, seats: [claude-a, claude-b], limit: fable}\n"
            "roles:\n"
            "  fable: {min: 58, max: 62}\n"
        )
        self.assertEqual(json.loads(self.thebees("headroom", "--pick", "fable").stdout)["harness"], "claude-b")

        self.fake_claude("claude-only", self.claude_report(session=20, week=20, fable=97))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude-only: {kind: claude, launcher: [claude-only]}\n"
            "models:\n"
            "  - {model: claude-fable-5-2, index: 60, seats: [claude-only], limit: fable}\n"
            "  - {model: claude-sonnet-5-5, index: 52, seats: [claude-only]}\n"
            "roles:\n"
            "  fable: {min: 58, max: 62}\n"
            "  worker: {min: 45, max: 55}\n"
        )
        self.assertNotEqual(self.thebees("headroom", "--pick", "fable").returncode, 0)
        worker_res = self.thebees("headroom", "--pick", "worker")
        self.assertEqual(worker_res.returncode, 0, worker_res.stderr)
        self.assertEqual(json.loads(worker_res.stdout)["harness"], "claude-only")

    def test_live_refresh_never_runs_under_a_spawn_lock(self):
        lock_held = [False]
        observed = []

        @contextlib.contextmanager
        def fake_locks(*_args, **_kwargs):
            lock_held[0] = True
            try:
                yield None
            finally:
                lock_held[0] = False

        real_ask = usage_live.ask_claude

        def spy_ask(*args, **kwargs):
            observed.append(lock_held[0])
            return real_ask(*args, **kwargs)

        self.fake_claude("claude", self.claude_report(week=30))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude: {kind: claude, launcher: [claude]}\n"
            "models:\n  - {model: claude-sonnet-5-5, index: 52, seats: [claude]}\n"
            "roles:\n  worker: {min: 45, max: 55}\n"
        )
        self.inproc()
        cfg = self.cfg()
        args = types.SimpleNamespace(room="r", agent="w1", harness=None, role="worker", model=None, effort=None)
        with (
            mock.patch.object(spawn, "spawn_locks", fake_locks),
            mock.patch.object(spawn.local, "get_mode", return_value=None),
            mock.patch.object(spawn, "room_load", return_value={}),
            mock.patch.object(spawn, "join_or_rejoin"),
            mock.patch.object(usage_live, "ask_claude", side_effect=spy_ask),
        ):
            chosen = spawn.pick_and_join(cfg, args, object(), datetime.datetime.now())
        self.assertEqual(chosen["harness"], "claude")
        self.assertEqual(observed, [False])

    def test_default_limits_are_8s_live_inside_12s_meter_deadline(self):
        self.assertEqual(headroom.LIVE_READ_TIMEOUT, 8)
        self.assertEqual(headroom.METER_DEADLINE, 12)


class HugeIntOverflowTest(LiveCase):
    HUGE = 10 ** 309

    def test_finite_and_valid_score_treat_huge_integers_as_not_finite(self):
        for sign in (1, -1):
            val = sign * self.HUGE
            with self.subTest(sign=sign):
                self.assertFalse(headroom.finite(val))
                self.assertFalse(thebees_config.valid_score(val))

    def test_picker_printing_huge_integer_marks_seat_failed_and_warns(self):
        picker = self.script("picker.py", f'print(\'{{"huge": {self.HUGE}, "good": 3}}\')\n', executable=False)
        self.use(
            "seats:\n  huge: {kind: cmd}\n  good: {kind: cmd}\n"
            "models:\n  - {model: m, index: 55, seats: [huge, good]}\n"
            "roles:\n  worker: {min: 50, max: 60}\n"
            f"picker: ['{sys.executable}', '{picker}']\n"
        )
        res = self.thebees("headroom", "--pick", "worker")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["harness"], "good")
        self.assertIn("huge", res.stderr)

    def test_command_meter_printing_huge_integer_scores_failed_and_is_remembered(self):
        counter = os.path.join(self.tmp, "huge-runs")
        meter = self.script("huge.py", f"open({counter!r}, 'a').write('x')\nprint({self.HUGE})\n", executable=False)
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            f"seats:\n  huge: {{kind: cmd, meter: {{command: ['{sys.executable}', '{meter}']}}}}\n"
        )
        first = self.seats()["huge"]
        second = self.seats()["huge"]
        self.assertEqual(first["score"], "failed")
        self.assertIn("not a number", first["note"])
        self.assertEqual(second["score"], "failed")
        self.assertEqual(len(read_text(counter)), 1)

    def test_old_codex_reading_with_huge_integer_does_not_crash_or_block_newer_reading(self):
        self.use("headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 0}\nseats:\n  codex: {kind: codex}\n")
        now = time.time()
        healthy = {
            "primary": {"used_percent": 20, "window_minutes": 300, "resets_at": int(now + 3600)},
            "secondary": {"used_percent": 40, "window_minutes": 10080, "resets_at": int(now + 3 * DAY)},
            "rate_limit_reached_type": None,
        }
        for field in ("used_percent", "resets_at", "window_minutes"):
            with self.subTest(field=field):
                bad_old = {
                    "primary": {"used_percent": 10, "window_minutes": 300, "resets_at": int(now + 3600)},
                    "secondary": {"used_percent": 40, "window_minutes": 10080, "resets_at": int(now + 3 * DAY)},
                    "rate_limit_reached_type": None,
                }
                bad_old["secondary"][field] = self.HUGE
                # Older healthy reading, then older bad reading with 10**309, then newer windowless reading that borrows bars
                self.put_codex_rollout([
                    (self.stamp(30), healthy),
                    (self.stamp(20), bad_old),
                    (self.stamp(5), {"primary": None, "secondary": None, "rate_limit_reached_type": None}),
                ])
                seat = self.seats()["codex"]
                self.assertTrue(math.isfinite(seat["score"]), seat)


class ReviewFixTest(LiveCase):
    def fake_agy(self, body, name="fake-agy"):
        calls = os.path.join(self.tmp, f"{name}-calls")
        path = self.script(f"bin/{name}", f'#!/bin/sh\necho x >> "{calls}"\n' + body)
        return path, calls

    def test_refresh_minutes_zero_stops_live_reads_for_claude_codex_and_agy(self):
        _, c_calls = self.fake_claude("claude", self.claude_report(week=50))
        _, x_calls = self.fake_codex("codex", self.codex_live())
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        quota = self.script("quota.tsv", f"Gemini Models\tWeekly Limit Remaining\t70%\t{week}\n", executable=False)
        agy_path, a_calls = self.fake_agy(f'cat "{quota}"\n')
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 0}\n"
            "seats:\n"
            "  claude: {kind: claude, launcher: [claude]}\n"
            "  codex: {kind: codex}\n"
            f"  agy: {{kind: agy, command: ['{agy_path}']}}\n"
        )
        self.put_claude_status("claude", week_used=20, age_s=7200)
        self.put_codex_rollout([(self.stamp(60), {
            "primary": {"used_percent": 10, "window_minutes": 300, "resets_at": int(time.time() + 3600)},
            "secondary": {"used_percent": 20, "window_minutes": 10080, "resets_at": int(time.time() + 3 * DAY)},
            "rate_limit_reached_type": None,
        })])
        seats = self.seats()
        for args in ((), ("--if-older", "0")):
            result = self.thebees("headroom", "refresh", *args)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(c_calls), [])
        self.assertEqual(self.calls(x_calls), [])
        self.assertEqual(self.calls(a_calls), [])
        self.assertIsNone(seats["agy"]["score"])
        self.assertEqual(seats["claude"]["source"], "session")
        self.assertEqual(seats["codex"]["source"], "session")

        # Even with a stale agy cache on disk, refresh_minutes: 0 uses the cache without running agy
        with mock.patch.dict(os.environ, {"THEBEES_STATE_DIR": self.state}):
            agy_cache = headroom.agy_cache_paths([agy_path])[0]
        os.makedirs(os.path.dirname(agy_cache), exist_ok=True)
        with open(agy_cache, "w", encoding="utf-8") as f:
            f.write(read_text(quota))
        old = time.time() - 3600
        os.utime(agy_cache, (old, old))
        seats2 = self.seats()
        self.assertEqual(self.calls(a_calls), [])
        self.assertTrue(math.isfinite(seats2["agy"]["score"]))

    def test_stale_fable_live_cache_refreshes_even_when_status_line_is_fresh(self):
        _, calls = self.fake_claude("claude-sigint", self.claude_report(session=20, week=30, fable=10))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
            "models:\n  - {model: claude-fable-5-2, index: 60, seats: [claude-sigint], limit: fable}\n"
            "roles:\n  fable: {min: 58, max: 62}\n"
        )
        # Seed live cache, then age it to 30m old while keeping status line 1m fresh (without fable)
        self.assertAlmostEqual(self.seats()["claude-sigint"]["limits"]["fable"]["used"], 10.0)
        self.assertEqual(len(self.calls(calls)), 1)
        live_cache = os.path.join(self.state, ".headroom", "claude", "claude-sigint.live.json")
        old = time.time() - 1800
        os.utime(live_cache, (old, old))
        self.put_claude_status("claude-sigint", week_used=30, age_s=60)
        # Now live reports Fable at 97% (throttled)
        self.fake_claude("claude-sigint", self.claude_report(session=20, week=30, fable=97))
        seat = self.seats()["claude-sigint"]
        self.assertEqual(len(self.calls(calls)), 2)
        self.assertAlmostEqual(seat["limits"]["fable"]["used"], 97.0)
        self.assertEqual(seat["limits"]["fable"]["score"], "throttled")

    def test_missing_live_cache_refreshes_when_model_names_fable_and_status_line_is_fresh(self):
        _, calls = self.fake_claude("claude-sigint", self.claude_report(session=20, week=30, fable=96))
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
            "models:\n  - {model: claude-fable-5-2, index: 60, seats: [claude-sigint], limit: fable}\n"
        )
        self.put_claude_status("claude-sigint", week_used=25, age_s=30)
        seat = self.seats()["claude-sigint"]
        self.assertEqual(len(self.calls(calls)), 1)
        self.assertEqual(seat["limits"]["fable"]["score"], "throttled")

    def test_live_read_caps_stdout_at_256kb_and_stops_process(self):
        claude_pid = os.path.join(self.tmp, "noisy-claude.pid")
        codex_pid = os.path.join(self.tmp, "noisy-codex.pid")
        noisy_py = (
            "import os, sys, time\n"
            "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
            "chunk = 'x' * 16384\n"
            "for _ in range(40):\n"
            "    sys.stdout.write(chunk)\n"
            "    sys.stdout.flush()\n"
            "time.sleep(60)\n"
        )
        spam = self.script("spam.py", noisy_py, executable=False)
        self.fake_claude("claude", "", body=f'exec "{sys.executable}" "{spam}" "{claude_pid}"\n')
        self.fake_codex("codex", body=f'exec "{sys.executable}" "{spam}" "{codex_pid}"\n')
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n  claude: {kind: claude, launcher: [claude]}\n  codex: {kind: codex}\n"
        )
        self.put_claude_status("claude", week_used=20, age_s=3600)
        self.put_codex_rollout([(self.stamp(60), {
            "primary": {"used_percent": 10, "window_minutes": 300, "resets_at": int(time.time() + 3600)},
            "secondary": {"used_percent": 20, "window_minutes": 10080, "resets_at": int(time.time() + 3 * DAY)},
            "rate_limit_reached_type": None,
        })])
        t0 = time.monotonic()
        seats = self.seats()
        self.assertLess(time.monotonic() - t0, 10)
        for name, pid_path in (("claude", claude_pid), ("codex", codex_pid)):
            with self.subTest(seat=name):
                self.assertTrue(math.isfinite(seats[name]["score"]))
                self.assertIn("256", seats[name]["note"])
                pid = int(read_text(pid_path).strip())
                self.assertTrue(wait_gone(pid), f"pid {pid} outlived its process group")

    def test_refresh_prints_reason_when_cache_cannot_be_written(self):
        self.fake_claude("claude", self.claude_report(week=30))
        self.fake_codex("codex", self.codex_live())
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        quota = self.script("quota-ro.tsv", f"Gemini Models\tWeekly Limit Remaining\t70%\t{week}\n", executable=False)
        agy_path, _ = self.fake_agy(f'cat "{quota}"\n', name="agy-ro")
        blocker = os.path.join(self.tmp, "not-a-dir")
        open(blocker, "w").close()
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            f"seats:\n  claude: {{kind: claude, launcher: [claude]}}\n  codex: {{kind: codex}}\n  agy: {{kind: agy, command: ['{agy_path}']}}\n"
        )
        res = self.thebees("headroom", "refresh", env={"THEBEES_STATE_DIR": blocker})
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = {line.split("\t")[0]: line for line in res.stdout.strip().splitlines()}
        for name in ("claude", "codex", "agy"):
            with self.subTest(seat=name):
                self.assertIn("failed", lines[name])
                self.assertIn("cache", lines[name].lower())

        # Also when the lock file exists inside a read-only cache dir so atomic_write_json fails:
        claude_dir = os.path.join(self.state, ".headroom", "claude")
        os.makedirs(claude_dir, exist_ok=True)
        open(os.path.join(claude_dir, "claude.live.lock"), "w").close()
        os.chmod(claude_dir, 0o500)
        self.addCleanup(os.chmod, claude_dir, 0o700)
        res2 = self.thebees("headroom", "refresh")
        self.assertEqual(res2.returncode, 0, res2.stderr)
        lines2 = {line.split("\t")[0]: line for line in res2.stdout.strip().splitlines()}
        self.assertIn("failed", lines2["claude"])
        self.assertIn("cannot write cache", lines2["claude"].lower())

    def test_shared_account_is_not_read_twice_after_failure_in_one_refresh(self):
        _, c_calls = self.fake_claude("claude-sigint", "", body="exit 1\n")
        agy_path, a_calls = self.fake_agy("exit 1\n", name="agy-fail")
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n"
            "  claude-sigint: {kind: claude, launcher: [claude-sigint]}\n"
            "  omp: {kind: omp, meter: claude, account: claude-sigint}\n"
            f"  agy-g: {{kind: agy, command: ['{agy_path}']}}\n"
            f"  agy-c: {{kind: agy, command: ['{agy_path}'], meter: {{agy: 'Claude and GPT models'}}}}\n"
        )
        res = self.thebees("headroom", "refresh")
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = {line.split("\t")[0]: line for line in res.stdout.strip().splitlines()}
        for name in ("claude-sigint", "omp", "agy-g", "agy-c"):
            self.assertIn("failed", lines[name])
        self.assertEqual(len(self.calls(c_calls)), 1)
        self.assertEqual(len(self.calls(a_calls)), 1)

    def test_agy_seat_can_read_claude_and_gpt_models_pool(self):
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        quota = self.script(
            "quota-pools.tsv",
            f"Gemini Models\tWeekly Limit Remaining\t80%\t{week}\n"
            f"Claude and GPT models\tWeekly Limit Remaining\t20%\t{week}\n",
            executable=False,
        )
        agy_path, a_calls = self.fake_agy(f'cat "{quota}"\n', name="agy-pools")
        self.use(
            "headroom: {daily_pct: 14, floor_pct: 5}\n"
            "seats:\n"
            f"  agy: {{kind: agy, command: ['{agy_path}']}}\n"
            f"  agy-claude: {{kind: agy, command: ['{agy_path}'], meter: {{agy: 'Claude and GPT models'}}}}\n"
        )
        seats = self.seats()
        self.assertAlmostEqual(seats["agy"]["score"], 80 - 14 * 3, delta=1.5)
        self.assertAlmostEqual(seats["agy-claude"]["score"], 20 - 14 * 3, delta=1.5)
        self.assertEqual(len(self.calls(a_calls)), 1)

    def test_safe_exe_redacts_secrets_flags_and_control_chars(self):
        self.assertEqual(usage_live.safe_exe("claude"), "claude")
        self.assertEqual(usage_live.safe_exe("/usr/local/bin/agy"), "/usr/local/bin/agy")
        self.assertEqual(usage_live.safe_exe("TOKEN=secret"), "<redacted>")
        self.assertEqual(usage_live.safe_exe("missing --token DEMO"), "<redacted>")
        self.assertEqual(usage_live.safe_exe("bad\t-x"), "<redacted>")

    def test_agy_acp_usage_reads_context_tokens_and_worker_records_peak_context(self):
        import sys
        from thebees import worker

        fake_acp = self.script(
            "fake-agy-acp",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    m, mid = msg.get('method'), msg.get('id')\n"
            "    if m == 'initialize':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1}}), flush=True)\n"
            "    elif m in ('session/resume', 'session/new'):\n"
            "        sid = (msg.get('params') or {}).get('sessionId') or 'new-sid-1'\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':sid}}), flush=True)\n"
            "    elif m == 'session/prompt':\n"
            "        sid = msg['params']['sessionId']\n"
            "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'usage_update','used':212450,'size':1048576}}}), flush=True)\n"
            "        body = '### Session\\n- Context: 212450 / 1048576 tokens (20%)\\n- Total tokens: 950000 (input: 300000, cached read: 600000, output: 50000, incl. 12000 thinking)\\n'\n"
            "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':body}}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}), flush=True)\n",
        )
        info, err = usage_live.ask_agy_acp_usage([fake_acp], session_id="conv-123", cwd=self.tmp, timeout=5.0)
        self.assertEqual(err, "")
        self.assertEqual(info["session_id"], "conv-123")
        self.assertEqual(info["context_tokens"], 212450)
        self.assertEqual(info["context_size"], 1048576)
        self.assertEqual(info["total_tokens"], 950000)
        self.assertEqual(info["input_tokens"], 300000)
        self.assertEqual(info["cached_tokens"], 600000)
        self.assertEqual(info["output_tokens"], 50000)
        self.assertEqual(info["thinking_tokens"], 12000)

        # Verify Worker.record_turn probes agy context and persists it for cold rotation / notes nudge
        w = worker.Worker.__new__(worker.Worker)
        w.room, w.agent, w.key = "r1", "w-agy", "w-agy"
        w.workspace = self.tmp
        w.state_dir = self.tmp
        w.seat = {"kind": "agy", "writes": True, "command": [fake_acp]}
        w.cold_context_tokens = 150_000.0
        w.cold_minutes = 15.0
        w.cold_rotating = False
        w.model = "gemini-4-neon"
        w.r = None
        saved_ctx = []
        w.save_session = lambda sid: None
        w.save_context = lambda sid, peak: saved_ctx.append((sid, peak))
        w.clear_cold_rotating = lambda: None
        w.clear_failover_note = lambda: None
        w.turn_usage = lambda parsed, resumed, save=True: worker.NO_USAGE
        w.uncounted_compactions = lambda: ({}, None)
        w.record_usage = lambda *a, **kw: None
        stdout = json.dumps({"conversation_id": "conv-123", "status": "SUCCESS", "response": "done", "usage": {"input_tokens": 1000, "output_tokens": 200}})
        parsed = w.record_turn(stdout, "")
        self.assertEqual(parsed["peak_context"], 212450)
        self.assertEqual(saved_ctx, [("conv-123", 212450)])

    def test_clean_agy_conversation_invokes_cli_and_honors_guards_and_opt_out(self):
        log_path = os.path.join(self.tmp, "clean-argv.log")
        fake_agy = self.script(
            "fake-agy-clean",
            f"#!/usr/bin/env python3\nimport json, sys\nwith open({log_path!r}, 'a') as f:\n    f.write(json.dumps(sys.argv[1:]) + '\\n')\n",
        )
        self.assertTrue(usage_live.clean_agy_conversation([fake_agy], "conv-abc-123"))
        with open(log_path) as f:
            calls = [json.loads(line) for line in f]
        self.assertEqual(calls, [["conversations", "clean", "--yes", "conv-abc-123"]])

        # Flag injection, whitespace, empty IDs, and `--` in command are refused without spawning.
        for bad in ("", "   ", "--all", "a b", "bad\nid", "bad/id", "bad*id", "\ud800"):
            self.assertFalse(usage_live.clean_agy_conversation([fake_agy], bad))
        self.assertFalse(usage_live.clean_agy_conversation([fake_agy, "--"], "conv-xyz"))

        with mock.patch.dict(os.environ, {"THEBEES_KEEP_AGY_CONVERSATIONS": "1"}):
            self.assertFalse(usage_live.clean_agy_conversation([fake_agy], "conv-keep"))

        with open(log_path) as f:
            calls_after = [json.loads(line) for line in f]
        self.assertEqual(len(calls_after), 1)

    def test_run_bounded_streams_aborts_across_chunk_boundaries(self):
        import sys

        sleeper = self.script(
            "chunk-auth",
            f"#!{sys.executable}\nimport sys, time\n"
            "sys.stderr.write('Authenti')\nsys.stderr.flush()\ntime.sleep(0.05)\n"
            "sys.stderr.write('cation required\\n')\nsys.stderr.flush()\n"
            "time.sleep(30)\n",
        )
        t0 = time.monotonic()
        rc, out, err, overflow, aborted = usage_live.run_bounded_streams(
            [sleeper], 10.0, abort_substrings=("authentication required",),
        )
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertTrue(aborted)
        self.assertFalse(overflow)
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("Authentication required", err)

    def test_run_bounded_streams_handles_detached_grandchild_and_abort_before_overflow(self):
        import sys

        # Child exits 0 while a detached grandchild keeps stdout/stderr open: must return immediately with no TimeoutExpired.
        spawner = self.script(
            "detached-grandchild",
            f"#!{sys.executable}\nimport subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'], start_new_session=True)\n"
            "sys.stdout.write('hello\\n')\nsys.stdout.flush()\n",
        )
        t0 = time.monotonic()
        rc, out, err, overflow, aborted = usage_live.run_bounded_streams([spawner], 0.5)
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual((rc, out, err, overflow, aborted), (0, "hello\n", "", False, False))

        # Exited child whose detached grandchild continuously floods stderr must still stop at the deadline.
        flooder = self.script(
            "detached-stderr-flood",
            f"#!{sys.executable}\nimport subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import sys, time\\nend = time.monotonic() + 3\\nwhile time.monotonic() < end: sys.stderr.write(\"x\" * 512); sys.stderr.flush(); time.sleep(0.005)'], start_new_session=True)\n"
            "sys.stdout.write('ok\\n')\nsys.stdout.flush()\n",
        )
        t1 = time.monotonic()
        rc2, out2, _err2, ovf2, abt2 = usage_live.run_bounded_streams([flooder], 0.2)
        self.assertLess(time.monotonic() - t1, 0.8)
        self.assertEqual((rc2, out2, ovf2, abt2), (0, "ok\n", False, False))

        # Abort pattern in a chunk larger than max_bytes must report aborted=True without overflow masking it.
        burst = self.script(
            "auth-burst",
            f"#!{sys.executable}\nimport sys\n"
            "sys.stdout.write('Authentication required\\n' + 'X' * 200)\nsys.stdout.flush()\n",
        )
        _rc, _out, _err, ovf, abt = usage_live.run_bounded_streams(
            [burst], 5.0, max_bytes=50, abort_substrings=("authentication required",),
        )
        self.assertTrue(abt)
        self.assertFalse(ovf)

    def test_probe_env_blocks_browser_and_disables_auto_updates_for_claude_and_agy_acp(self):
        import sys

        claude_env_log = os.path.join(self.tmp, "claude-env.json")
        fake_claude = self.script(
            "fake-claude-env",
            f"#!{sys.executable}\nimport json, os, shutil\n"
            f"open({claude_env_log!r}, 'w').write(json.dumps({{'open': shutil.which('open'), 'browser': os.environ.get('BROWSER'), 'quiet': os.environ.get('CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'), 'updater': os.environ.get('DISABLE_AUTOUPDATER')}}))\n"
            "print('Current session: 10% used')\n",
        )
        with mock.patch.dict(os.environ, {"BROWSER": "/usr/bin/open"}):
            limits, err = usage_live.ask_claude([fake_claude], 5.0, now=time.time())
        self.assertEqual(err, "")
        self.assertIn("five_hour", limits)
        with open(claude_env_log) as f:
            c_env = json.load(f)
        self.assertTrue((c_env["open"] or "").endswith("/no-browser/open"))
        self.assertTrue((c_env["browser"] or "").endswith("/no-browser/open"))
        self.assertEqual(c_env["quiet"], "1")
        self.assertEqual(c_env["updater"], "1")

        # Direct clean_agy_conversation always disables auto-update.
        clean_env_log = os.path.join(self.tmp, "direct-clean-env.json")
        fake_clean = self.script(
            "fake-clean-env",
            f"#!{sys.executable}\nimport json, os\n"
            f"open({clean_env_log!r}, 'w').write(json.dumps({{'auto_update': os.environ.get('AGY_CLI_DISABLE_AUTO_UPDATE')}}))\n",
        )
        self.assertTrue(usage_live.clean_agy_conversation([fake_clean], "conv-1"))
        with open(clean_env_log) as f:
            self.assertEqual(json.load(f)["auto_update"], "true")

        # ask_agy_acp_usage passes no-browser stubs to both ACP and ephemeral conversation cleanup.
        acp_env_log = os.path.join(self.tmp, "acp-env.json")
        acp_clean_log = os.path.join(self.tmp, "acp-clean-env.json")
        fake_acp = self.script(
            "fake-acp-env",
            f"#!{sys.executable}\nimport json, os, shutil, sys\n"
            f"if sys.argv[1:3] == ['conversations', 'clean']:\n"
            f"    open({acp_clean_log!r}, 'w').write(json.dumps({{'open': shutil.which('open'), 'auto_update': os.environ.get('AGY_CLI_DISABLE_AUTO_UPDATE')}}))\n"
            f"    sys.exit(0)\n"
            f"open({acp_env_log!r}, 'w').write(json.dumps({{'open': shutil.which('open'), 'auto_update': os.environ.get('AGY_CLI_DISABLE_AUTO_UPDATE')}}))\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    m, mid = msg.get('method'), msg.get('id')\n"
            "    if m == 'initialize': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1}}), flush=True)\n"
            "    elif m == 'session/new': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'ephemeral-1'}}), flush=True)\n"
            "    elif m == 'session/prompt':\n"
            "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':'ephemeral-1','update':{'sessionUpdate':'usage_update','used':100,'size':1000}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}), flush=True)\n",
        )
        info, acp_err = usage_live.ask_agy_acp_usage([fake_acp], cwd=self.tmp, timeout=5.0)
        self.assertEqual(acp_err, "")
        self.assertEqual(info["context_tokens"], 100)
        with open(acp_env_log) as f:
            a_env = json.load(f)
        self.assertTrue((a_env["open"] or "").endswith("/no-browser/open"))
        self.assertEqual(a_env["auto_update"], "true")
        with open(acp_clean_log) as f:
            ac_env = json.load(f)
        self.assertTrue((ac_env["open"] or "").endswith("/no-browser/open"))
        self.assertEqual(ac_env["auto_update"], "true")

    def test_archive_agy_conversation_posts_update_and_enforces_loopback_and_opt_out(self):
        import http.server

        received = []
        status_box = [200]

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8")
                received.append({
                    "path": self.path,
                    "connect_proto": self.headers.get("Connect-Protocol-Version"),
                    "csrf": self.headers.get("x-antigravity-csrf-token"),
                    "content_type": self.headers.get("Content-Type"),
                    "body": json.loads(body),
                })
                self.send_response(status_box[0])
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format, *args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        env = {"ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{port}", "ANTIGRAVITY_CSRF_TOKEN": "tok-secret"}
        self.assertTrue(usage_live.archive_agy_conversation("conv-arch-1", env=env))
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0], {
            "path": "/product.v1.ConversationService/UpdateConversation",
            "connect_proto": "1",
            "csrf": "tok-secret",
            "content_type": "application/json",
            "body": {"conversationId": "conv-arch-1", "annotations": {"archived": True, "tags": ["thebees"]}},
        })

        # Non-200 fails soft and returns False so callers can fall back to clean.
        status_box[0] = 500
        self.assertFalse(usage_live.archive_agy_conversation("conv-arch-2", env=env))
        self.assertEqual(len(received), 2)
        status_box[0] = 200

        # Missing env, non-loopback hosts, malformed IPv6, invalid addresses, non-string CSRF, and opt-out never connect.
        with mock.patch("http.client.HTTPConnection", side_effect=AssertionError("must not open HTTPConnection")):
            for bad_env in (
                {},
                {"ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{port}"},
                {"ANTIGRAVITY_CSRF_TOKEN": "tok"},
                {"ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{port}", "ANTIGRAVITY_CSRF_TOKEN": 123},
                {"ANTIGRAVITY_LS_ADDRESS": "example.com:8080", "ANTIGRAVITY_CSRF_TOKEN": "tok"},
                {"ANTIGRAVITY_LS_ADDRESS": "10.0.0.1:8080", "ANTIGRAVITY_CSRF_TOKEN": "tok"},
                {"ANTIGRAVITY_LS_ADDRESS": "[::1", "ANTIGRAVITY_CSRF_TOKEN": "tok"},
                {"ANTIGRAVITY_LS_ADDRESS": "http://[::1", "ANTIGRAVITY_CSRF_TOKEN": "tok"},
                {"ANTIGRAVITY_LS_ADDRESS": "http://::1:8080", "ANTIGRAVITY_CSRF_TOKEN": "tok"},
                {"ANTIGRAVITY_LS_ADDRESS": f"https://127.0.0.1:{port}", "ANTIGRAVITY_CSRF_TOKEN": "tok"},
                {"ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{port}/extra", "ANTIGRAVITY_CSRF_TOKEN": "tok"},
                {**env, "THEBEES_KEEP_AGY_CONVERSATIONS": "1"},
            ):
                self.assertFalse(usage_live.archive_agy_conversation("conv-skip", env=bad_env))
            for bad_sid in ("", "--all", "a b", "bad\nid", "\ud800"):
                self.assertFalse(usage_live.archive_agy_conversation(bad_sid, env=env))
        self.assertEqual(len(received), 2)

    def test_ask_agy_acp_usage_cleans_ephemeral_session_but_keeps_resumed_session(self):
        fake_acp = self.script(
            "fake-agy-acp-ephemeral",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    mid, m = msg.get('id'), msg.get('method')\n"
            "    if m == 'initialize':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':1}}), flush=True)\n"
            "    elif m == 'session/new':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'ephem-999'}}), flush=True)\n"
            "    elif m == 'session/resume':\n"
            "        sid = msg['params']['sessionId']\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':sid}}), flush=True)\n"
            "    elif m == 'session/prompt':\n"
            "        sid = msg['params']['sessionId']\n"
            "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':sid,'update':{'sessionUpdate':'usage_update','used':100,'size':1000}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'stopReason':'end_turn'}}), flush=True)\n",
        )
        cleaned = []
        with mock.patch("thebees.usage_live.clean_agy_conversation", side_effect=lambda cmd, sid, **kw: cleaned.append(sid) or True):
            info_new, err_new = usage_live.ask_agy_acp_usage([fake_acp], cwd=self.tmp, timeout=5.0)
            info_res, err_res = usage_live.ask_agy_acp_usage([fake_acp], session_id="live-123", cwd=self.tmp, timeout=5.0)
        self.assertEqual(err_new, "")
        self.assertEqual(err_res, "")
        self.assertEqual(info_new["session_id"], "ephem-999")
        self.assertEqual(info_res["session_id"], "live-123")
        self.assertEqual(cleaned, ["ephem-999"])

    def test_agy_worker_archives_first_with_clean_fallback_and_handles_readonly_and_writable_lifecycles(self):
        from thebees import worker

        def make_worker(writes):
            w = worker.Worker.__new__(worker.Worker)
            w.room, w.agent, w.key = "r1", "w-agy", "w-agy"
            w.workspace = self.tmp
            w.state_dir = self.tmp
            w.seat = {"kind": "agy", "writes": writes, "command": ["agy"]}
            w.cold_context_tokens = 0.0
            w.cold_minutes = 0.0
            w.cold_rotating = False
            w.model = "gemini-4-neon"
            w.r = None
            w.clear_cold_rotating = lambda: None
            w.clear_failover_note = lambda: None
            w.turn_usage = lambda parsed, resumed, save=True: worker.NO_USAGE
            w.uncounted_compactions = lambda: ({}, None)
            w.record_usage = lambda *a, **kw: None
            w.set_state = lambda *a, **kw: None
            return w

        # When archive succeeds, clean_agy_conversation is NOT called (transcripts stay on disk).
        archived = []
        cleaned = []
        with (
            mock.patch("thebees.usage_live.archive_agy_conversation", side_effect=lambda sid, **kw: archived.append(sid) or True),
            mock.patch("thebees.usage_live.clean_agy_conversation", side_effect=lambda cmd, sid, **kw: cleaned.append(sid) or True),
        ):
            ro = make_worker(writes=False)
            ro_out = json.dumps({"conversation_id": "ro-conv-1", "status": "SUCCESS", "response": "ok"})
            ro.record_turn(ro_out, "")
            self.assertEqual(ro.session(), "")
            self.assertEqual(archived, ["ro-conv-1"])
            self.assertEqual(cleaned, [])

            rw = make_worker(writes=True)
            rw.record_turn(json.dumps({"conversation_id": "rw-conv-1", "status": "SUCCESS", "response": "ok"}), "")
            self.assertEqual(rw.session(), "rw-conv-1")
            self.assertEqual(archived, ["ro-conv-1"])

            # Re-saving the same live session must NOT archive it.
            rw.save_session("rw-conv-1")
            self.assertEqual(archived, ["ro-conv-1"])

            rw.save_session("rw-conv-2")
            self.assertEqual(rw.session(), "rw-conv-2")
            self.assertEqual(archived, ["ro-conv-1", "rw-conv-1"])

            rw.drop_session()
            self.assertEqual(rw.session(), "")
            self.assertEqual(archived, ["ro-conv-1", "rw-conv-1", "rw-conv-2"])

            rw.save_session("rw-conv-3")
            rw.retire({"body": "done"})
            self.assertEqual(rw.session(), "")
            self.assertEqual(archived, ["ro-conv-1", "rw-conv-1", "rw-conv-2", "rw-conv-3"])
            self.assertEqual(cleaned, [])

        # When archive is unavailable (returns False), falls back to clean_agy_conversation.
        archived_fb = []
        cleaned_fb = []
        with (
            mock.patch("thebees.usage_live.archive_agy_conversation", side_effect=lambda sid, **kw: archived_fb.append(sid) or False),
            mock.patch("thebees.usage_live.clean_agy_conversation", side_effect=lambda cmd, sid, **kw: cleaned_fb.append(sid) or True),
        ):
            ro2 = make_worker(writes=False)
            ro2.record_turn(json.dumps({"conversation_id": "ro-fb-1", "status": "SUCCESS", "response": "ok"}), "")
            self.assertEqual(archived_fb, ["ro-fb-1"])
            self.assertEqual(cleaned_fb, ["ro-fb-1"])


        # Read-only agy wake 2+ must NOT inject the lost-session catch-up prompt.
        ro3 = make_worker(writes=False)
        seen_prompts = []
        ro3.cold_rotation_reason = lambda *a, **kw: None
        ro3.read_failover_note = lambda: ""
        ro3.has_earlier_turns = lambda: True
        ro3.catch_up_note = lambda msg: f"CATCHUP: {msg}"
        ro3.memory_note = lambda *a, **kw: "MEM"
        ro3.invoke = lambda prompt, sid: seen_prompts.append((prompt, sid)) or mock.Mock(returncode=0, stderr="")
        ro3.run_seat("review this diff")
        self.assertEqual(seen_prompts, [("review this diff", "")])


if __name__ == "__main__":
    unittest.main()
