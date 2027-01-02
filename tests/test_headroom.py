"""Built-in headroom: window scores, the claude, codex and agy meters, the status-line tee and local server detection."""
import contextlib
import io
import json
import math
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from thebees import config as thebees_config
from thebees import headroom

try:
    from tests.e2e_isolation import isolate_redis_keys
    from tests.inproc_cli import run_cli_inproc
    from tests.probe_server import ProbeServer
    from tests.test_worker_e2e import SRC, URL, wait_gone
except ModuleNotFoundError:
    from e2e_isolation import isolate_redis_keys
    from inproc_cli import run_cli_inproc
    from probe_server import ProbeServer
    from test_worker_e2e import SRC, URL, wait_gone

DAY = 86400
FAILED = "failed"


def read(path):
    with open(path) as f:
        return f.read()


class PrintRowsTest(unittest.TestCase):
    class Terminal(io.StringIO):
        def isatty(self):
            return True

    def test_rows_line_up_on_a_terminal_and_stay_tab_separated_in_a_pipe(self):
        rows = [("SEAT", "SCORE", "NOTE"), ("agy-sigint-claude-worker", "2", "-"), ("cmd", "-", "no meter configured")]
        term = self.Terminal()
        with contextlib.redirect_stdout(term):
            headroom.print_rows(rows)
        header, first, last = term.getvalue().splitlines()
        self.assertEqual(header.index("SCORE"), first.index("2  "))
        self.assertEqual(header.index("NOTE"), last.index("no meter"))
        self.assertNotIn("\t", header)
        piped = io.StringIO()
        with contextlib.redirect_stdout(piped):
            headroom.print_rows(rows)
        self.assertEqual(piped.getvalue().splitlines()[2], "cmd\t-\tno meter configured")

    def test_no_rows_print_nothing_on_a_terminal(self):
        term = self.Terminal()
        with contextlib.redirect_stdout(term):
            headroom.print_rows([])
        self.assertEqual(term.getvalue(), "")


def window(used, left_h, length_h):
    return {"used": used, "length_h": length_h, "left_h": left_h, "resets_at": time.time() + left_h * 3600, "rolled": False}


class ScoreTest(unittest.TestCase):
    """Share of the long window unused at its reset at the usual pace: free% - daily_pct * days left."""

    def score(self, windows, daily=14, floor=5, **entry):
        return headroom.score({"windows": windows, **entry}, daily, floor)

    def test_the_long_window_scores_free_percent_minus_pace_times_days_left(self):
        self.assertAlmostEqual(self.score([window(40, 72, 168)]), 60 - 14 * 3)

    def test_a_seat_that_will_not_use_its_window_scores_high_and_one_running_ahead_scores_low(self):
        self.assertGreater(self.score([window(10, 24, 168)]), 0)
        self.assertLess(self.score([window(90, 150, 168)]), 0)

    def test_a_window_under_the_floor_throttles_the_seat(self):
        self.assertEqual(self.score([window(96, 24, 168)]), "throttled")
        self.assertEqual(self.score([window(97, 2, 5), window(10, 100, 168)]), "throttled")

    def test_short_windows_cap_score_when_running_hot_and_leave_cool_seats_alone(self):
        # Cool 5h window (50% used, 2h left => expected_free=40%, short_free=50%, overshoot=0, cap=45)
        self.assertEqual(self.score([window(50, 2, 5)]), 0.0)
        self.assertAlmostEqual(self.score([window(50, 2, 5), window(40, 72, 168)]), 18)
        # Hot 5h window caps a high 7d score even before hitting the 5% floor:
        # 57% used, 2h left => short_free=43, expected_free=40, overshoot=0, cap=43-5=38 < 7d(74.3)
        self.assertAlmostEqual(self.score([window(57, 2, 5), window(14, 20, 168)]), 38.0)
        # Burning ahead of 5h pace adds overshoot penalty:
        # 48% used, 3h left => short_free=52, expected_free=60, overshoot=8, cap=(52-5)-8=39
        self.assertAlmostEqual(self.score([window(48, 3, 5), window(18, 22, 168)]), 39.0)
        # Near 5h wall with hours left goes deeply negative so work routes away before throttling:
        # 85% used, 3h left => short_free=15, expected_free=60, overshoot=45, cap=(15-5)-45=-35
        self.assertAlmostEqual(self.score([window(85, 3, 5), window(10, 24, 168)]), -35.0)
        # 5h-only reading running ahead of pace also goes negative:
        self.assertAlmostEqual(self.score([window(85, 4, 5)]), -55.0)

    def test_a_reached_limit_throttles(self):
        self.assertEqual(self.score([window(10, 24, 168)], limit_reached="primary"), "throttled")

    def test_no_data_scores_none(self):
        self.assertIsNone(self.score([]))

    def test_the_pace_and_floor_come_from_the_arguments(self):
        self.assertAlmostEqual(self.score([window(40, 72, 168)], daily=7), 60 - 7 * 3)
        self.assertEqual(self.score([window(80, 72, 168)], floor=25), "throttled")

    def test_a_rolled_window_counts_as_a_full_fresh_one(self):
        rolled = {**window(0, 160, 168), "rolled": True}
        self.assertAlmostEqual(self.score([rolled]), 100 - 14 * 7)

    def test_weight_scales_good_scores_down_and_bad_scores_further_down(self):
        self.assertEqual(headroom.weighted(20.0, 0.5), 10.0)
        self.assertEqual(headroom.weighted(-20.0, 0.5), -40.0)
        self.assertEqual(headroom.weighted("throttled", 0.5), "throttled")
        self.assertIsNone(headroom.weighted(None, 0.5))


class WindowTest(unittest.TestCase):
    def period(self, **fields):
        return {"used_percentage": 40, "resets_at": time.time() + 3600, **fields}

    def test_a_reset_long_past_rolls_forward_by_arithmetic_and_reads_fresh(self):
        started = time.monotonic()
        rolled = headroom.window(self.period(resets_at=time.time() - 3 * 365 * DAY), 168)
        self.assertLess(time.monotonic() - started, 1)
        self.assertTrue(rolled["rolled"])
        self.assertEqual(rolled["used"], 0.0)
        self.assertTrue(0 < rolled["left_h"] <= 168)

    def test_an_absurd_reset_is_unreadable_and_a_window_of_no_sensible_length_is_no_data(self):
        now = time.time()
        for reset in (-1e20, 1e20):
            with self.subTest(reset=reset), self.assertRaises(headroom.Unreadable):
                headroom.window(self.period(resets_at=reset), 168, now)
        for period, length in (
            (self.period(resets_at=now - 10), 1e-12), (self.period(resets_at=now - 10), 0),
            (self.period(), -5), (self.period(), 1e12), (self.period(), float("nan")),
        ):
            with self.subTest(period=period, length=length):
                started = time.monotonic()
                self.assertIsNone(headroom.window(period, length, now))
                self.assertLess(time.monotonic() - started, 1)

    def test_a_value_that_is_present_but_cannot_be_read_is_unreadable_never_not_started(self):
        for reset in (float("nan"), float("inf"), float("-inf"), True, False, "1900000000", "", [1], {"a": 1}, b"1"):
            with self.subTest(reset=reset), self.assertRaises(headroom.Unreadable):
                headroom.window(self.period(resets_at=reset), 168)
        for used in (float("nan"), float("inf"), True, "40", "", [1], {"a": 1}):
            with self.subTest(used=used), self.assertRaises(headroom.Unreadable):
                headroom.window({"used_percentage": used, "resets_at": time.time() + 3600}, 168)
        for period in ("x", 5, [1], True):
            with self.subTest(period=period), self.assertRaises(headroom.Unreadable):
                headroom.window(period, 168)

    def test_a_missing_window_is_no_data_and_not_an_error(self):
        for period in (None, {}, {"resets_at": time.time() + 3600}, {"used_percentage": None}):
            with self.subTest(period=period):
                self.assertIsNone(headroom.window(period, 168))

    def test_a_missing_or_null_reset_is_still_a_window_that_has_not_started(self):
        for period in ({"used_percentage": 40}, {"used_percentage": 40, "resets_at": None}):
            with self.subTest(period=period):
                found = headroom.window(period, 168)
                self.assertEqual((found["left_h"], found["resets_at"]), (168, None))

    def test_used_percent_is_kept_inside_zero_to_a_hundred(self):
        self.assertEqual(headroom.window(self.period(used_percentage=250), 168)["used"], 100.0)
        self.assertEqual(headroom.window(self.period(used_percentage=-30), 168)["used"], 0.0)


class CliCase(unittest.TestCase):
    """`thebees headroom` in a subprocess with a private config, state dir, home and CODEX_HOME."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state, self.home, self.codex = (os.path.join(self.tmp, name) for name in ("state", "home", "codex"))
        os.makedirs(self.home)
        self.prefix = isolate_redis_keys(self)
        self.env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
        self.env.update(
            HOME=self.home,
            PATH="/usr/bin:/bin",
            PYTHONPATH=os.pathsep.join(p for p in (SRC, os.environ.get("PYTHONPATH", "")) if p),
            THEBEES_KEY_PREFIX=self.prefix,
            THEBEES_STATE_DIR=self.state, THEBEES_HOME=self.home, CODEX_HOME=self.codex, THEBEES_REDIS_URL=URL,
            THEBEES_CONFIG=os.path.join(self.tmp, "thebees.yaml"),
        )

    def use(self, text):
        with open(self.env["THEBEES_CONFIG"], "w") as f:
            f.write(text)

    def script(self, name, body, executable=True):
        path = os.path.join(self.tmp, name)
        with open(path, "w") as f:
            f.write(body)
        os.chmod(path, os.stat(path).st_mode | (stat.S_IXUSR if executable else 0))
        return path

    def thebees(self, *args, stdin=None, env=None):
        return run_cli_inproc(
            args,
            stdin=stdin,
            env={**self.env, **(env or {})},
            timeout=60,
        )

    def seats(self):
        res = self.thebees("--json", "headroom")
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)["seats"]

    def cfg(self):
        return thebees_config.load(self.env["THEBEES_CONFIG"])

    def inproc(self, **patches):
        """Environment and module settings for calling thebees.headroom in this process against the test's dirs."""
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {"THEBEES_STATE_DIR": self.state, "CODEX_HOME": self.codex}))
        for name, value in patches.items():
            stack.enter_context(mock.patch.object(headroom, name, value))

    def put_claude(self, account, limits, age_s=0):
        path = os.path.join(self.state, ".headroom", "claude", f"{account}.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(limits if isinstance(limits, str) else json.dumps({"rate_limits": limits}))
        stamp = time.time() - age_s
        os.utime(path, (stamp, stamp))

    def limits(self, week_used=40, week_left_days=3, five_used=20):
        now = time.time()
        return {
            "five_hour": {"used_percentage": five_used, "resets_at": now + 3600},
            "seven_day": {"used_percentage": week_used, "resets_at": now + week_left_days * DAY},
        }


CLAUDE = "seats:\n  claude: {kind: claude, launcher: [env, CLAUDE_CONFIG_DIR=/somewhere/.claude-work, claude]}\n"
SECTION = "headroom: {daily_pct: 14, floor_pct: 5}\n"


class ClaudeMeterTest(CliCase):
    def test_the_cached_status_line_json_scores_the_account(self):
        self.use(CLAUDE + SECTION)
        self.put_claude("claude-work", self.limits())
        seat = self.seats()["claude"]
        self.assertAlmostEqual(seat["score"], 18, delta=0.5)
        self.assertEqual(seat["meter"], "claude")
        self.assertFalse(seat["rolled"])

    def test_a_missing_cache_scores_null_and_says_so(self):
        self.use(CLAUDE + SECTION)
        seat = self.seats()["claude"]
        self.assertIsNone(seat["score"])
        self.assertIn("no status line cache", seat["note"])

    def test_a_corrupt_cache_scores_as_a_failed_meter(self):
        self.use(CLAUDE + SECTION)
        for text in ("{not json", "[]", json.dumps({"rate_limits": "nope"})):
            with self.subTest(text=text):
                self.put_claude("claude-work", text)
                seat = self.seats()["claude"]
                self.assertEqual(seat["score"], FAILED)
                self.assertTrue(seat["note"])

    def test_a_cache_with_no_rate_limits_is_no_data_not_a_failure(self):
        self.use(CLAUDE + SECTION)
        self.put_claude("claude-work", json.dumps({"model": "x"}))
        self.assertIsNone(self.seats()["claude"]["score"])

    def test_an_empty_rate_limits_cache_has_a_finite_age_and_renders(self):
        self.use(CLAUDE + SECTION)
        self.put_claude("claude-work", json.dumps({"rate_limits": {}}), age_s=120)
        self.inproc()
        reading = headroom.read_claude(self.cfg()["seats"]["claude"], time.time(), allow_live=False)
        self.assertTrue(math.isfinite(reading["age_s"]), reading)
        self.assertAlmostEqual(reading["age_s"], 120, delta=20)
        seat = self.seats()["claude"]
        self.assertIsNone(seat["score"])
        self.assertTrue(math.isfinite(seat["age_s"]), seat)
        res = self.thebees("headroom")
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_a_stale_cache_still_scores_and_shows_its_age(self):
        self.use(CLAUDE + SECTION)
        self.put_claude("claude-work", self.limits(), age_s=3 * 3600)
        seat = self.seats()["claude"]
        self.assertAlmostEqual(seat["score"], 18, delta=0.5)
        self.assertAlmostEqual(seat["age_s"], 3 * 3600, delta=120)
        self.assertIn("3h", self.thebees("headroom").stdout)

    def test_a_passed_reset_reads_as_a_fresh_window_marked_rolled(self):
        self.use(CLAUDE + SECTION)
        limits = self.limits()
        limits["seven_day"] = {"used_percentage": 90, "resets_at": time.time() - 3600}
        self.put_claude("claude-work", limits)
        seat = self.seats()["claude"]
        self.assertTrue(seat["rolled"])
        self.assertGreater(seat["score"], 0)
        self.assertIn("rolled", self.thebees("headroom").stdout)

    def test_each_config_dir_has_its_own_cache(self):
        self.use(
            "seats:\n  a: {kind: claude, launcher: [env, CLAUDE_CONFIG_DIR=/x/.claude-a, claude]}\n"
            "  b: {kind: claude, launcher: [env, CLAUDE_CONFIG_DIR=/x/.claude-b, claude]}\n" + SECTION
        )
        self.put_claude("claude-a", self.limits(week_used=10))
        self.put_claude("claude-b", self.limits(week_used=80))
        seats = self.seats()
        self.assertGreater(seats["a"]["score"], seats["b"]["score"])

    def test_a_claude_seat_without_a_config_dir_reads_the_default_account(self):
        self.use("seats:\n  claude: {kind: claude}\n" + SECTION)
        self.put_claude("claude", self.limits())
        self.assertIsNotNone(self.seats()["claude"]["score"])
        self.put_claude("claude-other", self.limits())
        other = self.thebees("--json", "headroom", env={"CLAUDE_CONFIG_DIR": "/x/.claude-other"})
        self.assertIsNotNone(json.loads(other.stdout)["seats"]["claude"]["score"])

    def test_an_account_key_names_the_cache_for_seats_that_are_not_claude(self):
        self.use("seats:\n  omp: {kind: omp, meter: claude, account: claude-work}\n" + SECTION)
        self.put_claude("claude-work", self.limits())
        self.assertIsNotNone(self.seats()["omp"]["score"])

    def test_an_account_written_with_its_leading_dot_finds_the_saved_cache(self):
        self.use("seats:\n  omp: {kind: omp, meter: claude, account: .claude-work}\n" + SECTION)
        self.put_claude("claude-work", self.limits())
        self.assertIsNotNone(self.seats()["omp"]["score"])

    def test_a_cache_with_non_finite_numbers_is_a_failed_meter(self):
        self.use(CLAUDE + SECTION)
        self.put_claude("claude-work", '{"rate_limits": {"seven_day": {"used_percentage": NaN, "resets_at": Infinity}}}')
        self.assertEqual(self.seats()["claude"]["score"], FAILED)

    def test_a_cache_whose_reset_or_percent_cannot_be_read_is_a_failed_meter_whatever_else_it_says(self):
        self.use(CLAUDE + SECTION)
        for field in ('"used_percentage": 0, "resets_at": %s', '"used_percentage": %s, "resets_at": null'):
            for value in ("Infinity", "NaN", '"soon"', "true", "[1]", "1e999"):
                with self.subTest(field=field, value=value):
                    window_json = "{" + field % value + "}"
                    self.put_claude("claude-work", '{"rate_limits": {"seven_day": %s}}' % window_json)
                    seat = self.seats()["claude"]
                    self.assertEqual(seat["score"], FAILED)
                    self.assertIn("seven_day", seat["note"])

    def test_the_pace_comes_from_the_headroom_section(self):
        self.use(CLAUDE + "headroom: {daily_pct: 7}\n")
        self.put_claude("claude-work", self.limits())
        self.assertAlmostEqual(self.seats()["claude"]["score"], 60 - 7 * 3, delta=0.5)

    def test_a_seat_weight_scales_its_score(self):
        self.use(CLAUDE.replace("kind: claude,", "kind: claude, weight: 0.5,") + SECTION)
        self.put_claude("claude-work", self.limits())
        self.assertAlmostEqual(self.seats()["claude"]["score"], 9, delta=0.5)

    def test_a_window_under_the_floor_is_throttled(self):
        self.use(CLAUDE + SECTION)
        self.put_claude("claude-work", self.limits(five_used=98))
        self.assertEqual(self.seats()["claude"]["score"], "throttled")


def rollout(now, primary_used=30, secondary_used=50, limit_reached=None):
    event = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "primary": {"used_percent": primary_used, "window_minutes": 300, "resets_at": int(now + 3600)},
        "secondary": {"used_percent": secondary_used, "window_minutes": 10080, "resets_at": int(now + 3 * DAY)},
        "rate_limit_reached_type": limit_reached,
    }}}
    return json.dumps(event)


class CodexMeterTest(CliCase):
    CONFIG = "seats:\n  codex: {kind: codex}\nheadroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 0}\n"

    def put_rollout(self, lines, name="rollout-2026-12-01T10-00-00-abc.jsonl", age_s=0):
        folder = os.path.join(self.codex, "sessions", "2026", "12", "01")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        stamp = time.time() - age_s
        os.utime(path, (stamp, stamp))
        return path

    def test_the_newest_rollout_rate_limits_score_the_seat(self):
        self.use(self.CONFIG)
        now = time.time()
        self.put_rollout([rollout(now, secondary_used=90)], name="rollout-old.jsonl", age_s=7200)
        self.put_rollout(["not json", '{"type": "x"}', rollout(now, secondary_used=50)], age_s=10)
        self.assertAlmostEqual(self.seats()["codex"]["score"], 50 - 14 * 3, delta=0.5)

    def test_the_last_reading_in_a_rollout_wins(self):
        self.use(self.CONFIG)
        now = time.time()
        self.put_rollout([rollout(now, secondary_used=10), rollout(now, secondary_used=60), '{"type": "x"}'])
        self.assertAlmostEqual(self.seats()["codex"]["score"], 40 - 14 * 3, delta=0.5)

    def test_a_large_rollout_is_read_from_its_tail(self):
        self.use(self.CONFIG)
        filler = '{"type": "event_msg", "payload": {"text": "' + "x" * 4000 + '"}}'
        self.put_rollout([filler] * 1000 + [rollout(time.time())])
        started = time.monotonic()
        self.assertIsNotNone(self.seats()["codex"]["score"])
        self.assertLess(time.monotonic() - started, 5)

    def test_no_sessions_or_no_rate_limits_score_null(self):
        self.use(self.CONFIG)
        self.assertIsNone(self.seats()["codex"]["score"])
        self.put_rollout(['{"type": "event_msg"}', "{broken"])
        self.assertIsNone(self.seats()["codex"]["score"])

    def test_a_window_that_claims_no_length_cannot_hang_the_command(self):
        self.use(self.CONFIG)
        event = json.loads(rollout(time.time()))
        event["payload"]["rate_limits"]["secondary"]["window_minutes"] = 0
        event["payload"]["rate_limits"]["primary"]["window_minutes"] = -5
        self.put_rollout([json.dumps(event)])
        self.assertIsNotNone(self.seats()["codex"]["score"])

    def test_a_window_length_of_infinity_falls_back_to_the_default_and_the_score_stays_finite(self):
        self.use(self.CONFIG)
        event = json.loads(rollout(time.time() - 8 * DAY))
        event["payload"]["rate_limits"]["secondary"]["window_minutes"] = float("inf")
        event["payload"]["rate_limits"]["primary"]["window_minutes"] = float("-inf")
        self.put_rollout([json.dumps(event)])
        score = self.seats()["codex"]["score"]
        self.assertTrue(math.isfinite(score))

    DEPLETED = {"limit_id": "premium", "primary": None, "secondary": None,
                "credits": {"has_credits": False, "unlimited": False, "balance": None},
                "rate_limit_reached_type": "workspace_owner_credits_depleted"}

    def put_stamped(self, name, records, mtime_age):
        lines = [json.dumps({"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}})
                 for ts, limits in records]
        return self.put_rollout(lines, name=name, age_s=mtime_age)

    def healthy(self):
        return json.loads(rollout(time.time()))["payload"]["rate_limits"]

    def test_an_out_of_credits_account_is_throttled_whatever_an_older_healthy_file_says(self):
        self.use(self.CONFIG)
        self.put_stamped("rollout-a.jsonl", [("2026-12-01T06:01:17.000Z", self.DEPLETED)], mtime_age=7200)
        self.put_stamped("rollout-b.jsonl", [("2026-12-01T05:00:00.000Z", self.healthy())], mtime_age=10)
        seat = self.seats()["codex"]
        self.assertEqual(seat["score"], "throttled")
        self.assertIn("out of credits", seat["note"])

    def test_a_later_reading_without_the_depletion_recovers(self):
        self.use(self.CONFIG)
        self.put_stamped("rollout-a.jsonl", [("2026-12-01T06:01:17.000Z", self.DEPLETED)], mtime_age=10)
        self.put_stamped("rollout-b.jsonl", [("2026-12-01T07:00:00.000Z", self.healthy())], mtime_age=7200)
        seat = self.seats()["codex"]
        self.assertTrue(math.isfinite(seat["score"]))
        self.assertEqual(seat["note"], "")

    def test_a_depletion_inside_one_file_is_cleared_by_a_later_reading_in_it(self):
        self.use(self.CONFIG)
        self.put_stamped("rollout-a.jsonl", [("2026-12-01T06:00:00.000Z", self.DEPLETED), ("2026-12-01T06:30:00.000Z", self.healthy())], 10)
        self.assertTrue(math.isfinite(self.seats()["codex"]["score"]))

    def test_a_reached_limit_stops_counting_once_its_window_has_rolled(self):
        self.use(self.CONFIG)
        limits = self.healthy()
        limits["rate_limit_reached_type"] = "primary"
        limits["primary"]["resets_at"] = int(time.time() - 3600)
        self.put_stamped("rollout-a.jsonl", [("2026-12-01T06:00:00.000Z", limits)], 10)
        self.assertTrue(math.isfinite(self.seats()["codex"]["score"]))

    def test_a_reached_limit_on_a_window_that_has_not_rolled_still_throttles(self):
        self.use(self.CONFIG)
        limits = self.healthy()
        limits["rate_limit_reached_type"] = "secondary"
        self.put_stamped("rollout-a.jsonl", [("2026-12-01T06:00:00.000Z", limits)], 10)
        self.assertEqual(self.seats()["codex"]["score"], "throttled")

    def test_a_codex_reset_that_cannot_be_read_is_a_failed_meter(self):
        self.use(self.CONFIG)
        event = json.loads(rollout(time.time()))
        for key in ("primary", "secondary"):
            event["payload"]["rate_limits"][key]["resets_at"] = "soon"
        self.put_rollout([json.dumps(event)])
        self.assertEqual(self.seats()["codex"]["score"], FAILED)

    def test_an_older_reading_that_cannot_be_read_does_not_fail_a_newer_good_one(self):
        self.use(self.CONFIG)
        bad = self.healthy()
        bad["secondary"]["resets_at"] = "soon"
        self.put_stamped("rollout-a.jsonl", [("2026-12-01T05:00:00.000Z", bad), ("2026-12-01T06:00:00.000Z", self.healthy())], 10)
        self.assertTrue(math.isfinite(self.seats()["codex"]["score"]))

    def put_pair(self, older, newer):
        self.put_stamped("rollout-a.jsonl", [("2026-12-01T05:00:00.000Z", older), ("2026-12-01T15:00:00.000Z", newer)], 10)

    def test_a_windowless_reached_limit_is_not_cleared_by_the_windows_of_an_older_reading(self):
        self.use(self.CONFIG)
        older = self.healthy()
        older["primary"]["resets_at"] = int(time.time() - 3600)
        older["secondary"]["used_percent"] = 10
        for reached in ("primary", "secondary", "rate_limit_reached"):
            with self.subTest(reached=reached):
                self.put_pair(older, {"primary": None, "secondary": None, "rate_limit_reached_type": reached})
                self.assertEqual(self.seats()["codex"]["score"], "throttled")

    def test_a_named_limit_is_judged_only_by_its_own_window(self):
        self.use(self.CONFIG)
        limits = self.healthy()
        limits["primary"]["resets_at"] = int(time.time() - 3600)
        limits["secondary"] = None
        limits["rate_limit_reached_type"] = "secondary"
        self.put_stamped("rollout-a.jsonl", [("2026-12-01T06:00:00.000Z", limits)], 10)
        self.assertEqual(self.seats()["codex"]["score"], "throttled")

    def test_a_newer_reading_without_the_limit_clears_it_and_borrowed_windows_only_draw_the_bars(self):
        self.use(self.CONFIG)
        self.put_pair(self.healthy(), {"primary": None, "secondary": None, "rate_limit_reached_type": None})
        seat = self.seats()["codex"]
        self.assertTrue(math.isfinite(seat["score"]))
        self.assertTrue(seat["windows"])

    def test_an_unnamed_limit_is_cleared_when_every_window_of_its_own_reading_has_rolled(self):
        self.use(self.CONFIG)
        limits = self.healthy()
        limits["rate_limit_reached_type"] = "rate_limit_reached"
        for key in ("primary", "secondary"):
            limits[key]["resets_at"] = int(time.time() - 3600)
        self.put_stamped("rollout-a.jsonl", [("2026-12-01T06:00:00.000Z", limits)], 10)
        self.assertTrue(math.isfinite(self.seats()["codex"]["score"]))

    def test_a_reached_limit_with_no_windows_throttles(self):
        self.use(self.CONFIG)
        for reached in ("primary", "secondary", "rate_limit_reached"):
            with self.subTest(reached=reached):
                limits = {"primary": None, "secondary": None, "rate_limit_reached_type": reached}
                self.put_stamped("rollout-a.jsonl", [("2026-12-01T06:00:00.000Z", limits)], 10)
                seat = self.seats()["codex"]
                self.assertEqual(seat["score"], "throttled")
                self.assertIn(reached, seat["note"])

    def test_no_windows_and_no_reached_limit_is_still_no_data(self):
        self.use(self.CONFIG)
        self.put_stamped("rollout-a.jsonl", [("2026-12-01T06:00:00.000Z", {"primary": None, "secondary": None})], 10)
        self.assertIsNone(self.seats()["codex"]["score"])

    def test_a_reached_limit_throttles(self):
        self.use(self.CONFIG)
        self.put_rollout([rollout(time.time(), limit_reached="primary")])
        self.assertEqual(self.seats()["codex"]["score"], "throttled")

    def test_a_passed_reset_is_rolled(self):
        self.use(self.CONFIG)
        self.put_rollout([rollout(time.time() - 8 * DAY, secondary_used=90)])
        seat = self.seats()["codex"]
        self.assertTrue(seat["rolled"])
        self.assertGreater(seat["score"], 0)


QUOTA = "Gemini Models\tWeekly Limit Remaining\t60%\t{week}\nGemini Models\tFive Hour Limit Remaining\t80%\t{five}\n"


class AgyMeterTest(CliCase):
    def fake_agy(self, body):
        return self.script("fake-agy", "#!/bin/sh\necho x >> " + os.path.join(self.tmp, "agy-calls") + "\n" + body)

    def config(self, agy):
        return f"seats:\n  agy: {{kind: agy, command: ['{agy}']}}\n" + SECTION

    def quota(self):
        def stamp(secs):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + secs))

        return QUOTA.format(week=stamp(3 * DAY), five=stamp(7200))

    def agy_cache(self, command=None):
        command = command or [self.cfg()["seats"]["agy"]["command"][0]]
        with mock.patch.dict(os.environ, {"THEBEES_STATE_DIR": self.state}):
            return headroom.agy_cache_paths(command)[0]

    def calls(self):
        path = os.path.join(self.tmp, "agy-calls")
        return len(read(path).split()) if os.path.exists(path) else 0

    def test_agy_quota_scores_the_seat_and_is_cached_for_five_minutes(self):
        quota = self.script("quota.tsv", self.quota(), executable=False)
        self.use(self.config(self.fake_agy(f"cat {quota}")))
        self.assertAlmostEqual(self.seats()["agy"]["score"], 60 - 14 * 3, delta=1)
        self.assertAlmostEqual(self.seats()["agy"]["score"], 60 - 14 * 3, delta=1)
        self.assertEqual(self.calls(), 1)

    def test_an_old_cache_is_asked_for_again(self):
        quota = self.script("quota.tsv", self.quota(), executable=False)
        self.use(self.config(self.fake_agy(f"cat {quota}")))
        self.seats()
        cache = self.agy_cache()
        stamp = time.time() - 600
        os.utime(cache, (stamp, stamp))
        self.seats()
        self.assertEqual(self.calls(), 2)

    def test_a_legacy_agy_reading_survives_a_failed_live_refresh(self):
        agy = self.fake_agy("echo broken >&2; exit 3")
        self.use(self.config(agy))
        quota = self.quota()
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": os.path.join(self.tmp, "xdg")}, clear=False):
            os.environ.pop("THEBEES_STATE_DIR", None)
            cache = headroom.agy_cache_paths([agy])[0]
            legacy = os.path.join(self.tmp, "xdg", "swarm", ".headroom", os.path.basename(cache))
            os.makedirs(os.path.dirname(legacy), exist_ok=True)
            with open(legacy, "w") as f:
                f.write(quota)
            stamp = time.time() - 600
            os.utime(legacy, (stamp, stamp))
            now = time.time()
            text, age, _, status = headroom.agy_quota_text([agy], now)
            self.assertEqual(status, "failed")
            self.assertIn("Weekly Limit Remaining", text)
            self.assertAlmostEqual(age, 600, delta=20)
            reading = headroom.read_agy({"kind": "agy", "command": [agy]}, headroom.AGY_POOL, now)
            self.assertEqual(reading["refresh_status"], "failed")
            self.assertEqual({w["used"] for w in reading["windows"]}, {40.0, 20.0})

    def test_a_failing_agy_scores_as_a_failed_meter(self):
        self.use(self.config(self.fake_agy("echo broken >&2; exit 3")))
        seat = self.seats()["agy"]
        self.assertEqual(seat["score"], FAILED)
        self.assertIn("agy", seat["note"])
        self.assertIn("remembered for 120s", seat["note"])

    def test_several_agy_seats_start_one_agy_between_them(self):
        quota = self.script("quota.tsv", self.quota(), executable=False)
        agy = self.fake_agy(f"sleep 0.5; cat {quota}")
        self.use(
            f"seats:\n  one: {{kind: agy, command: ['{agy}']}}\n  two: {{kind: agy, command: ['{agy}']}}\n"
            f"  three: {{kind: agy, command: ['{agy}']}}\n" + SECTION
        )
        seats = self.seats()
        self.assertEqual([seats[name]["score"] is not None for name in ("one", "two", "three")], [True] * 3)
        self.assertEqual(self.calls(), 1)

    def test_the_age_of_an_agy_reading_is_the_age_of_its_cache(self):
        quota = self.script("quota.tsv", self.quota(), executable=False)
        self.use(self.config(self.fake_agy(f"cat {quota}")))
        self.seats()
        cache = self.agy_cache()
        stamp = time.time() - 240
        os.utime(cache, (stamp, stamp))
        self.assertAlmostEqual(self.seats()["agy"]["age_s"], 240, delta=20)

    def test_a_hung_agy_is_remembered_so_the_next_seat_and_the_next_run_do_not_wait(self):
        agy = self.fake_agy("exec sleep 30")
        self.use(f"seats:\n  one: {{kind: agy, command: ['{agy}']}}\n  two: {{kind: agy, command: ['{agy}']}}\n" + SECTION)
        self.inproc(AGY_TIMEOUT=0.5)
        started = time.monotonic()
        readings = headroom.read_clouds(self.cfg(), time.time())
        first = time.monotonic() - started
        self.assertLess(first, 12)
        self.assertEqual([readings[name]["score"] for name in ("one", "two")], [FAILED, FAILED])
        self.assertIn("agy", readings["two"]["note"])
        started = time.monotonic()
        headroom.read_clouds(self.cfg(), time.time())
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.calls(), 1)

    def hung_agy(self, name):
        pids, cwds = os.path.join(self.tmp, f"{name}-pid"), os.path.join(self.tmp, f"{name}-cwd")
        return self.script(name, f"#!/bin/sh\necho $$ > {pids}\npwd > {cwds}\nexec sleep 30\n"), pids, cwds

    def assert_left_nothing(self, pids, cwds):
        pid = int(read(pids))
        self.assertTrue(wait_gone(pid), f"pid {pid} outlived its process group")
        self.assertFalse(os.path.exists(read(cwds).strip()))

    def test_a_hung_agy_does_not_hold_up_a_different_agy_command(self):
        hung, pids, cwds = self.hung_agy("agy-hung")
        quota = self.script("quota.tsv", self.quota(), executable=False)
        good = self.script("agy-good", f"#!/bin/sh\ncat {quota}\n")
        self.use(f"seats:\n  hung: {{kind: agy, command: ['{hung}']}}\n  good: {{kind: agy, command: ['{good}']}}\n" + SECTION)
        self.inproc(AGY_TIMEOUT=5, METER_DEADLINE=0.5)
        started = time.monotonic()
        readings = headroom.read_clouds(self.cfg(), time.time())
        self.assertLess(time.monotonic() - started, 15)
        self.assertTrue(math.isfinite(readings["good"]["score"]), readings["good"])
        self.assertEqual(readings["hung"]["score"], FAILED)
        self.assertIn("did not answer", readings["hung"]["note"])
        self.assert_left_nothing(pids, cwds)

    def test_a_meter_that_misses_the_deadline_leaves_no_process_and_no_folder_behind(self):
        hung, pids, cwds = self.hung_agy("agy-hung")
        self.use(self.config(hung))
        self.inproc(AGY_TIMEOUT=5, METER_DEADLINE=0.5)
        result = {}

        def read():
            result.update(headroom.read_clouds(self.cfg(), time.time()))

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = time.monotonic() + 15
        while not os.path.exists(pids) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(os.path.exists(pids))
        started = time.monotonic()
        reader.join(timeout=15)
        self.assertFalse(reader.is_alive())
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result["agy"]["score"], FAILED)
        self.assert_left_nothing(pids, cwds)

    def test_a_reset_or_percent_agy_prints_but_thebees_cannot_read_is_a_failed_meter(self):
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        for percent, reset in (("100%", "soon"), ("100%", "invalid"), ("100%", "N/A"), ("100%", "2026-12-04T00:00:00.000Z"),
                               ("lots", week), ("%", week), ("-5%", week), ("1e2%", week)):
            with self.subTest(percent=percent, reset=reset):
                body = f"Gemini Models\tWeekly Limit Remaining\t{percent}\t{reset}\n"
                quota = self.script("quota.tsv", body, executable=False)
                self.use(self.config(self.fake_agy(f"cat {quota}")))
                shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
                self.assertEqual(self.seats()["agy"]["score"], FAILED)

    def test_a_window_agy_has_not_started_is_not_started_and_not_an_error(self):
        for reset in ("1970-01-01T00:00:00Z", ""):
            with self.subTest(reset=reset):
                body = f"Gemini Models\tWeekly Limit Remaining\t100%\t{reset}\n"
                quota = self.script("quota.tsv", body, executable=False)
                self.use(self.config(self.fake_agy(f"cat {quota}")))
                shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
                self.assertTrue(math.isfinite(self.seats()["agy"]["score"]))

    def test_the_quota_cache_is_keyed_by_the_command_so_two_agys_never_share_one(self):
        first = self.script("quota-a.tsv", self.quota(), executable=False)
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        second = self.script("quota-b.tsv", f"Gemini Models\tWeekly Limit Remaining\t95%\t{week}\n", executable=False)
        one = self.script("agy-one", f"#!/bin/sh\ncat {first}\n")
        two = self.script("agy-two", f"#!/bin/sh\ncat {second}\n")
        self.use(f"seats:\n  one: {{kind: agy, command: ['{one}']}}\n  two: {{kind: agy, command: ['{two}']}}\n" + SECTION)
        seats = self.seats()
        self.assertNotEqual(seats["one"]["score"], seats["two"]["score"])
        self.assertGreater(seats["two"]["score"], seats["one"]["score"])
        self.assertNotEqual(headroom.agy_cache_paths([one])[0], headroom.agy_cache_paths([two])[0])
        self.assertEqual(headroom.agy_cache_paths([one]), headroom.agy_cache_paths([one]))

    def test_a_missing_agy_scores_as_a_failed_meter(self):
        self.use(self.config(os.path.join(self.tmp, "no-such-agy")))
        self.assertEqual(self.seats()["agy"]["score"], FAILED)

    def test_output_that_is_not_a_quota_table_scores_as_a_failed_meter(self):
        self.use(self.config(self.fake_agy("echo hello")))
        self.assertEqual(self.seats()["agy"]["score"], FAILED)

    def test_agy_meter_prefers_usage_subcommand_and_cleans_fallback_conversation(self):
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        argv_log = os.path.join(self.tmp, "agy-argv.log")
        payload = json.dumps({
            "conversation_id": "",
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [{
                "name": "Gemini Models",
                "buckets": [{"window": "weekly", "remaining_fraction": 0.75, "reset_time": week}],
            }]}},
        })
        modern = self.script(
            "agy-modern",
            f"#!/usr/bin/env python3\nimport json, sys\nopen({argv_log!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\nprint({payload!r})\n",
        )
        self.use(self.config(modern))
        self.assertAlmostEqual(self.seats()["agy"]["score"], 75 - 14 * 3, delta=1)
        with open(argv_log) as f:
            modern_calls = [json.loads(line) for line in f]
        self.assertEqual(modern_calls, [["usage", "--json"]])

        # Legacy binary (1.1.11-1.5.21) rejects `agy usage --json` on stderr with rc=2, falls back to `-p /usage`, and cleans its conversation.
        legacy_log = os.path.join(self.tmp, "agy-legacy.log")
        legacy_payload = json.dumps({
            "conversation_id": "legacy-usage-conv",
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [{
                "name": "Gemini Models",
                "buckets": [{"window": "weekly", "remaining_fraction": 0.65, "reset_time": week}],
            }]}},
        })
        legacy = self.script(
            "agy-legacy",
            f"#!/usr/bin/env python3\nimport json, sys\nopen({legacy_log!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"if sys.argv[1:3] == ['usage', '--json']:\n    sys.stderr.write('Error: unexpected argument \"usage\"\\n')\n    sys.exit(2)\n"
            f"if sys.argv[1:3] == ['conversations', 'clean']:\n    sys.exit(0)\n"
            f"print({legacy_payload!r})\n",
        )
        shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
        self.use(self.config(legacy))
        self.assertAlmostEqual(self.seats()["agy"]["score"], 65 - 14 * 3, delta=1)
        with open(legacy_log) as f:
            legacy_calls = [json.loads(line) for line in f]
        self.assertEqual(
            legacy_calls,
            [
                ["usage", "--json"],
                [
                    "-p",
                    "/usage",
                    "--output-format",
                    "json",
                    "--print-timeout",
                    f"{headroom.AGY_TIMEOUT}s",
                    "--settings",
                    '{"disableSlashCommands":false}',
                    "--disable-slash-commands=false",
                ],
                ["conversations", "clean", "--yes", "legacy-usage-conv"],
            ],
        )

        # Hung `conversations clean` is bounded to <=2s and never turns a valid quota read into a failure.
        hung_clean = self.script(
            "agy-hung-clean",
            f"#!/usr/bin/env python3\nimport sys, time\n"
            f"if sys.argv[1:3] == ['usage', '--json']:\n    sys.stderr.write('Error: unexpected argument \"usage\"\\n')\n    sys.exit(2)\n"
            f"if sys.argv[1:3] == ['conversations', 'clean']:\n    time.sleep(10)\n    sys.exit(0)\n"
            f"print({legacy_payload!r})\n",
        )
        shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
        self.use(self.config(hung_clean))
        t0 = time.monotonic()
        self.assertAlmostEqual(self.seats()["agy"]["score"], 65 - 14 * 3, delta=1)
        self.assertLess(time.monotonic() - t0, 4.5)

    def test_agy_usage_json_preserves_float_precision_and_falls_back_to_quota_for_older_cli(self):
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        payload = json.dumps({
            "conversation_id": "",
            "status": "SUCCESS",
            "response": f"Gemini Models\tWeekly Limit Remaining\t60%\t{week}\n",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 0.6042, "reset_time": week},
                            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 1.0},
                        ],
                    }],
                },
            },
        })
        json_file = self.script("usage.json", payload, executable=False)
        self.use(self.config(self.fake_agy(f"cat {json_file}")))
        seat = self.seats()["agy"]
        self.assertAlmostEqual(seat["score"], 60.42 - 14 * 3, delta=0.5)
        self.assertEqual(self.calls(), 1)

        # Corrupt remaining_fraction fails closed
        bad_payload = json.dumps({
            "command": {"name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": [{"window": "weekly", "remaining_fraction": 1.5, "reset_time": week}]}]}},
        })
        bad_file = self.script("bad-usage.json", bad_payload, executable=False)
        shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
        self.use(self.config(self.fake_agy(f"cat {bad_file}")))
        self.assertEqual(self.seats()["agy"]["score"], FAILED)

        # Older agy rejecting `/usage` falls back to `-p /quota`
        quota_file = self.script("fallback.tsv", self.quota(), executable=False)
        legacy = self.script(
            "legacy-agy",
            "#!/bin/sh\n"
            f'case "$*" in */usage*) echo "unknown command: /usage"; exit 2;; *) cat {quota_file};; esac\n',
        )
        shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
        self.use(self.config(legacy))
        self.assertAlmostEqual(self.seats()["agy"]["score"], 60 - 14 * 3, delta=1.0)

    def test_agy_quota_skips_disabled_and_null_buckets_without_failing_pool(self):
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        payload = json.dumps({
            "conversation_id": "",
            "status": "SUCCESS",
            "num_turns": 0,
            "command": {
                "name": "usage",
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [
                            {"window": "5h", "remaining_fraction": 0.0, "disabled": True},
                            {"window": "5h", "remaining_fraction": None},
                            {"window": "weekly", "remaining_fraction": 0.65, "reset_time": week},
                        ],
                    }],
                },
            },
        })
        json_file = self.script("disabled-buckets.json", payload, executable=False)
        self.use(self.config(self.fake_agy(f"cat {json_file}")))
        seat = self.seats()["agy"]
        self.assertAlmostEqual(seat["score"], 65 - 14 * 3, delta=0.5)

        # Present non-null invalid values (like bool or string) still fail closed.
        for bad_rf in (True, "0.5"):
            bad_payload = json.dumps({
                "status": "SUCCESS",
                "num_turns": 0,
                "command": {"name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": [
                    {"window": "weekly", "remaining_fraction": bad_rf, "reset_time": week},
                ]}]}},
            })
            bad_file = self.script(f"bad-rf-{type(bad_rf).__name__}.json", bad_payload, executable=False)
            shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
            self.use(self.config(self.fake_agy(f"cat {bad_file}")))
            self.assertEqual(self.seats()["agy"]["score"], FAILED)

    def test_agy_quota_clamps_small_remaining_overshoot_and_rejects_corrupt_values(self):
        now = time.time()
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3 * DAY))
        five_h = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 2 * 3600))

        # JSON payload with small >1.0 overshoot (e.g. mid-window quota reset) clamps to 0% used.
        payload = json.dumps({
            "conversation_id": "",
            "status": "SUCCESS",
            "num_turns": 0,
            "response": f"Gemini Models\tWeekly Limit Remaining\t68%\t{week}\nGemini Models\tFive Hour Limit Remaining\t101%\t{five_h}\n",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [{
                        "name": "Gemini Models",
                        "buckets": [
                            {"window": "weekly", "remaining_fraction": 0.68, "reset_time": week},
                            {"window": "5h", "remaining_fraction": 1.0054759979248047, "reset_time": five_h},
                        ],
                    }],
                },
            },
        })
        windows = headroom.parse_agy_quota(payload, "Gemini Models", now)
        by_len = {w["length_h"]: w for w in windows}
        self.assertAlmostEqual(by_len[5.0]["used"], 0.0)
        self.assertAlmostEqual(by_len[168.0]["used"], 32.0)

        # Text/TSV fallback with small >100% overshoot (e.g. 101%) clamps to 0% used.
        tsv = f"Gemini Models\tWeekly Limit Remaining\t68%\t{week}\nGemini Models\tFive Hour Limit Remaining\t101%\t{five_h}\n"
        tsv_windows = headroom.parse_agy_quota(tsv, "Gemini Models", now)
        tsv_by_len = {w["length_h"]: w for w in tsv_windows}
        self.assertAlmostEqual(tsv_by_len[5.0]["used"], 0.0)
        self.assertAlmostEqual(tsv_by_len[168.0]["used"], 32.0)

        # Overshoot beyond tolerance or negative values still fail closed.
        for bad_rf in (-0.01, 1.06, 1.5):
            bad_json = json.dumps({
                "status": "SUCCESS",
                "num_turns": 0,
                "command": {"name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": [
                    {"window": "5h", "remaining_fraction": bad_rf, "reset_time": five_h},
                ]}]}},
            })
            with self.assertRaises(headroom.Unreadable):
                headroom.parse_agy_quota(bad_json, "Gemini Models", now)
        with self.assertRaises(headroom.Unreadable):
            headroom.parse_agy_quota(f"Gemini Models\tFive Hour Limit Remaining\t106%\t{five_h}\n", "Gemini Models", now)

    def test_agy_probe_aborts_immediately_on_auth_error_blocks_browser_and_skips_fallbacks(self):
        env_log = os.path.join(self.tmp, "agy-auth-env.log")
        calls_log = os.path.join(self.tmp, "agy-auth-calls.log")
        signed_out = self.script(
            "agy-signed-out",
            f"#!/usr/bin/env python3\nimport json, os, shutil, sys, time\n"
            f"open({calls_log!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"open({env_log!r}, 'w').write(json.dumps({{'auto_update': os.environ.get('AGY_CLI_DISABLE_AUTO_UPDATE'), 'open': shutil.which('open'), 'xdg_open': shutil.which('xdg-open')}}))\n"
            f"sys.stderr.write('Authentication required: run agy login\\n')\n"
            f"sys.stderr.flush()\n"
            f"time.sleep(30)\n",
        )
        self.use(self.config(signed_out))
        t0 = time.monotonic()
        seat = self.seats()["agy"]
        elapsed = time.monotonic() - t0
        self.assertEqual(seat["score"], FAILED)
        self.assertLess(elapsed, 4.0)
        self.assertIn("authentication required", seat["note"].lower())
        with open(calls_log) as f:
            calls = [json.loads(line) for line in f]
        self.assertEqual(calls, [["usage", "--json"]])
        with open(env_log) as f:
            seen_env = json.load(f)
        self.assertEqual(seen_env["auto_update"], "true")
        self.assertTrue((seen_env["open"] or "").endswith("/no-browser/open"))
        self.assertTrue((seen_env["xdg_open"] or "").endswith("/no-browser/xdg-open"))

        # JSON invalid_grant error also fails closed in 1 call without fallbacks.
        grant_calls = os.path.join(self.tmp, "agy-grant-calls.log")
        invalid_grant = self.script(
            "agy-invalid-grant",
            f"#!/usr/bin/env python3\nimport json, sys\n"
            f"open({grant_calls!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"print(json.dumps({{'status': 'ERROR', 'num_turns': 0, 'error': 'oauth invalid_grant'}}))\n",
        )
        shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
        self.use(self.config(invalid_grant))
        seat2 = self.seats()["agy"]
        self.assertEqual(seat2["score"], FAILED)
        with open(grant_calls) as f:
            self.assertEqual(len(f.readlines()), 1)

    def test_agy_probe_rejects_model_turn_and_stops_before_quota_fallback(self):
        calls_log = os.path.join(self.tmp, "agy-turn-calls.log")
        model_turn_reply = json.dumps({
            "conversation_id": "burned-conv-1",
            "status": "SUCCESS",
            "num_turns": 1,
            "response": "Gemini Models\tWeekly Limit Remaining\t80%\t2099-01-01T00:00:00Z\n",
        })
        old_agy = self.script(
            "agy-burns-turn",
            f"#!/usr/bin/env python3\nimport json, sys\n"
            f"open({calls_log!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"if sys.argv[1:3] == ['usage', '--json']:\n"
            f"    sys.stderr.write('Error: unexpected argument \"usage\"\\n')\n"
            f"    sys.exit(2)\n"
            f"if sys.argv[1:3] == ['conversations', 'clean']:\n"
            f"    sys.exit(0)\n"
            f"print({model_turn_reply!r})\n",
        )
        self.use(self.config(old_agy))
        seat = self.seats()["agy"]
        self.assertEqual(seat["score"], FAILED)
        self.assertIn("model turn", seat["note"].lower())
        with open(calls_log) as f:
            calls = [json.loads(line) for line in f]
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], ["usage", "--json"])
        self.assertEqual(calls[1][:2], ["-p", "/usage"])
        self.assertEqual(calls[2], ["conversations", "clean", "--yes", "burned-conv-1"])

    def test_agy_envelope_gates_reject_bad_status_command_turn_and_unsafe_fallbacks(self):
        week = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3 * DAY))
        now = time.time()
        valid_groups = [{"name": "Gemini Models", "buckets": [{"window": "weekly", "remaining_fraction": 0.7, "reset_time": week}]}]

        # Non-auth ERROR / FAILED status, non-zero num_turns, wrong command name, and malformed data/buckets
        # are rejected in both cached parsing and live admission without raising AttributeError/TypeError.
        bad_envelopes = [
            {"status": "ERROR", "num_turns": 0, "command": {"name": "usage", "data": {"groups": valid_groups}}},
            {"status": "FAILED", "num_turns": 0, "response": f"Gemini Models\tWeekly Limit Remaining\t70%\t{week}\n"},
            {"status": "SUCCESS", "num_turns": 1, "command": {"name": "usage", "data": {"groups": valid_groups}}},
            {"status": "SUCCESS", "num_turns": 0, "command": {"name": "help", "data": {"groups": valid_groups}}},
            {"status": "SUCCESS", "num_turns": 0, "command": {"name": "usage", "data": "oops"}},
            {"status": "SUCCESS", "num_turns": 0, "command": {"name": "usage", "data": {"groups": [{"name": "Gemini Models", "buckets": 123}]}}},
        ]
        for idx, env_obj in enumerate(bad_envelopes):
            raw = json.dumps(env_obj)
            self.assertEqual(headroom.parse_agy_quota(raw, headroom.AGY_POOL, now), [], f"envelope {idx}")
            shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
            f_path = self.script(f"bad-env-{idx}.json", raw, executable=False)
            self.use(self.config(self.fake_agy(f"cat {f_path}")))
            self.assertEqual(self.seats()["agy"]["score"], FAILED, f"live envelope {idx}")

        # JSON `status: ERROR` with `unauthenticated` (no `invalid_grant`) triggers auth failure in 1 call.
        unauth_calls = os.path.join(self.tmp, "unauth-calls.log")
        unauth_agy = self.script(
            "agy-unauth",
            f"#!/usr/bin/env python3\nimport json, sys\n"
            f"open({unauth_calls!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"print(json.dumps({{'status': 'ERROR', 'num_turns': 0, 'error': 'request unauthenticated'}}))\n",
        )
        shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
        self.use(self.config(unauth_agy))
        seat = self.seats()["agy"]
        self.assertEqual(seat["score"], FAILED)
        self.assertIn("authentication required", seat["note"].lower())
        with open(unauth_calls) as f:
            self.assertEqual(len(f.readlines()), 1)

        # Rejecting a slash-command guard flag on `-p /usage` (including Go `flag` single-dash errors
        # followed by a Usage block mentioning `--output-format`) must NOT fall through to unguarded `-p /quota`.
        guard_calls = os.path.join(self.tmp, "guard-calls.log")
        guard_reject = self.script(
            "agy-guard-reject",
            f"#!/usr/bin/env python3\nimport json, sys\n"
            f"open({guard_calls!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"if sys.argv[1:3] == ['usage', '--json']:\n"
            f"    sys.stderr.write('unexpected argument \"usage\"\\n'); sys.exit(2)\n"
            f"if '--disable-slash-commands=false' in sys.argv:\n"
            f"    sys.stderr.write('flags provided but not defined: -disable-slash-commands\\nUsage of agy:\\n  --output-format  Output format (text, json)\\n  /usage help\\n'); sys.exit(2)\n"
            f"print('Gemini Models\\tWeekly Limit Remaining\\t90%\\t{week}')\n",
        )
        shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
        self.use(self.config(guard_reject))
        self.assertEqual(self.seats()["agy"]["score"], FAILED)
        with open(guard_calls) as f:
            calls = [json.loads(line) for line in f]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ["usage", "--json"])
        self.assertEqual(calls[1][:2], ["-p", "/usage"])

        # A non-usage command envelope on `-p /usage` must also NOT fall through to unguarded `-p /quota`,
        # and `conversations clean` receives the hardened `no-browser` probe env (while auth errors skip cleanup).
        help_calls = os.path.join(self.tmp, "help-calls.log")
        clean_env_log = os.path.join(self.tmp, "clean-env.log")
        help_agy = self.script(
            "agy-help-env",
            f"#!/usr/bin/env python3\nimport json, os, shutil, sys\n"
            f"open({help_calls!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"if sys.argv[1:3] == ['usage', '--json']:\n"
            f"    sys.stderr.write('unexpected argument \"usage\"\\n'); sys.exit(2)\n"
            f"if sys.argv[1:3] == ['conversations', 'clean']:\n"
            f"    open({clean_env_log!r}, 'w').write(json.dumps({{'open': shutil.which('open'), 'browser': os.environ.get('BROWSER')}}))\n"
            f"    sys.exit(0)\n"
            f"print(json.dumps({{'conversation_id': 'help-conv-1', 'status': 'SUCCESS', 'num_turns': 0, 'command': {{'name': 'help'}}, 'response': 'Remaining'}}))\n",
        )
        shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
        self.use(self.config(help_agy))
        self.assertEqual(self.seats()["agy"]["score"], FAILED)
        with open(help_calls) as f:
            h_calls = [json.loads(line) for line in f]
        self.assertEqual([c[:2] for c in h_calls], [["usage", "--json"], ["-p", "/usage"], ["conversations", "clean"]])
        with open(clean_env_log) as f:
            c_env = json.load(f)
        self.assertTrue((c_env["open"] or "").endswith("/no-browser/open"))
        self.assertTrue((c_env["browser"] or "").endswith("/no-browser/open"))

        # Auth errors on `-p /usage` skip `conversations clean` even when stdout was not aborted mid-stream.
        auth_clean_calls = os.path.join(self.tmp, "auth-clean-calls.log")
        auth_p_agy = self.script(
            "agy-auth-p",
            f"#!/usr/bin/env python3\nimport json, sys\n"
            f"open({auth_clean_calls!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"if sys.argv[1:3] == ['usage', '--json']:\n"
            f"    sys.stderr.write('unexpected argument \"usage\"\\n'); sys.exit(2)\n"
            f"print(json.dumps({{'conversation_id': 'auth-conv-1', 'status': 'ERROR', 'num_turns': 0, 'error': 'request unauthenticated'}}))\n",
        )
        shutil.rmtree(os.path.join(self.state, ".headroom"), ignore_errors=True)
        self.use(self.config(auth_p_agy))
        self.assertEqual(self.seats()["agy"]["score"], FAILED)
        with open(auth_clean_calls) as f:
            ac_calls = [json.loads(line) for line in f]
        self.assertEqual([c[:2] for c in ac_calls], [["usage", "--json"], ["-p", "/usage"]])


class SeatsInBandTest(unittest.TestCase):
    EXAMPLE = os.path.join(os.path.dirname(__file__), os.pardir, "examples", "config.yaml")

    def cfg(self):
        return thebees_config.load(self.EXAMPLE)

    def test_a_writing_role_does_not_read_the_meter_of_a_read_only_seat(self):
        cfg = self.cfg()
        for role in ("worker", "deep", "simple"):
            with self.subTest(role=role):
                self.assertNotIn("agy", headroom.seats_in_band(cfg, role))

    def test_a_role_that_allows_read_only_seats_reads_them(self):
        self.assertIn("agy", headroom.seats_in_band(self.cfg(), "verifier"))

    def test_the_seats_read_are_exactly_the_seats_a_pick_can_choose_from(self):
        cfg = self.cfg()
        everyone = {name: 1.0 for name in cfg["seats"]}
        for role, band in cfg["roles"].items():
            with self.subTest(role=role):
                candidates = {c[2] for c in thebees_config.candidates(cfg, band, everyone)}
                self.assertEqual(headroom.seats_in_band(cfg, role), candidates)

    def test_local_seats_and_unknown_seat_names_are_not_read(self):
        cfg = thebees_config.load(self.EXAMPLE)
        cfg["models"] = [{"model": "m", "index": 50, "seats": ["gpu", "nobody", "claude"]}]
        cfg["seats"]["gpu"] = {"kind": "cmd", "local": True}
        self.assertEqual(headroom.seats_in_band(cfg, "worker"), {"claude"})


class CommandMeterTest(CliCase):
    def meter(self, name, body):
        path = self.script(name, body, executable=False)
        return f"meter: {{command: ['{sys.executable}', '{path}']}}"

    def seat(self, name, body, extra=""):
        return f"  {name}: {{kind: cmd, {extra}{self.meter(name + '.py', body)}}}\n"

    def test_a_command_prints_a_number_null_or_throttled(self):
        self.use(
            "seats:\n"
            + self.seat("num", "print(12.5)")
            + self.seat("nul", 'print("null")')
            + self.seat("thr", 'import json; print(json.dumps("throttled"))')
            + SECTION
        )
        scores = {name: seat["score"] for name, seat in self.seats().items()}
        self.assertEqual((scores["num"], scores["nul"], scores["thr"]), (12.5, None, "throttled"))

    def test_the_last_line_counts(self):
        self.use("seats:\n" + self.seat("s", 'print("warming up"); print(3)') + SECTION)
        self.assertEqual(self.seats()["s"]["score"], 3.0)

    def test_a_failing_or_junk_meter_scores_null_for_that_seat_only(self):
        self.use(
            "seats:\n"
            + self.seat("good", "print(7)")
            + self.seat("crash", "import sys; print(5); sys.exit(2)")
            + self.seat("junk", 'print("lots")')
            + f"  gone: {{kind: cmd, meter: {{command: ['{self.tmp}/missing']}}}}\n"
            + self.seat("boolean", 'print("true")')
            + SECTION
        )
        seats = self.seats()
        self.assertEqual(seats["good"]["score"], 7.0)
        for name in ("crash", "junk", "gone", "boolean"):
            with self.subTest(seat=name):
                self.assertEqual(seats[name]["score"], FAILED)
                self.assertTrue(seats[name]["note"])

    def test_non_finite_numbers_are_junk(self):
        self.use(
            "seats:\n" + self.seat("nan", 'print("NaN")') + self.seat("inf", 'print("Infinity")')
            + self.seat("ninf", 'print("-Infinity")') + self.seat("huge", 'print("1e999")') + SECTION
        )
        for name, seat in self.seats().items():
            if name != "cmd":
                with self.subTest(seat=name):
                    self.assertEqual(seat["score"], FAILED)
                    self.assertTrue(seat["note"])

    def test_a_score_that_overflows_with_its_weight_is_a_failed_meter(self):
        self.use("seats:\n" + self.seat("big", "print(1e308)", extra="weight: 2, ") + SECTION)
        seat = self.seats()["big"]
        self.assertEqual(seat["score"], FAILED)
        self.assertIn("finite", seat["note"])

    def test_a_failed_meter_command_is_remembered_for_two_minutes(self):
        counter = os.path.join(self.tmp, "meter-runs")
        body = f"open({counter!r}, 'a').write('x'); import sys; sys.exit(2)"
        self.use("seats:\n" + self.seat("flaky", body) + SECTION)
        first = self.seats()["flaky"]
        second = self.seats()["flaky"]
        self.assertEqual((first["score"], second["score"]), (FAILED, FAILED))
        self.assertEqual(len(read(counter)), 1)
        self.assertIn("120s", second["note"])

    def test_a_meter_that_answers_null_is_no_data_and_is_not_remembered_as_failed(self):
        counter = os.path.join(self.tmp, "meter-runs")
        self.use("seats:\n" + self.seat("quiet", f"open({counter!r}, 'a').write('x'); print('null')") + SECTION)
        self.seats()
        self.assertIsNone(self.seats()["quiet"]["score"])
        self.assertEqual(len(read(counter)), 2)

    def test_a_meter_never_reads_thebees_stdin(self):
        self.use("seats:\n" + self.seat("reader", "import sys; sys.stdin.read(); print(5)") + SECTION)
        proc = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--json", "headroom"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env=self.env,
        )
        self.addCleanup(proc.kill)
        out = proc.stdout.read()
        self.assertEqual(json.loads(out)["seats"]["reader"]["score"], 5.0)

    def test_all_meters_share_one_deadline_and_a_late_one_scores_null_with_a_note(self):
        self.use(
            "seats:\n" + self.seat("slow", "import time; time.sleep(6); print(1)") + self.seat("quick", "print(7)") + SECTION
        )
        self.inproc(METER_DEADLINE=0.4)
        started = time.monotonic()
        readings = headroom.read_clouds(self.cfg(), time.time())
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(readings["quick"]["score"], 7.0)
        self.assertEqual(readings["slow"]["score"], FAILED)
        self.assertIn("did not answer", readings["slow"]["note"])

    def test_a_meter_that_leaves_a_child_holding_its_output_cannot_outlive_its_timeout(self):
        body = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)']); print(2)"
        self.use("seats:\n" + self.seat("sticky", "import time; time.sleep(20)") + self.seat("good", body) + SECTION)
        self.inproc(COMMAND_TIMEOUT=0.4)
        started = time.monotonic()
        readings = headroom.read_clouds(self.cfg(), time.time())
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(readings["sticky"]["score"], FAILED)

    def test_a_meter_that_prints_bytes_that_are_not_text_scores_null_and_the_command_survives(self):
        self.use(
            "seats:\n"
            + self.seat("binary", 'import sys; sys.stdout.buffer.write(b"\\xff\\xfe\\n")')
            + self.seat("good", "print(7)")
            + SECTION
        )
        seats = self.seats()
        self.assertEqual(seats["binary"]["score"], FAILED)
        self.assertEqual(seats["good"]["score"], 7.0)

    def test_pick_uses_a_configured_picker_like_spawn(self):
        picker = self.script("picker.py", 'import json\nprint(json.dumps({"low": 90, "high": 1}))\n', executable=False)
        self.use(
            "seats:\n"
            + self.seat("low", "print(4)")
            + self.seat("high", "print(10)")
            + "models:\n  - {model: m, index: 55, seats: [low, high]}\nroles:\n  worker: {min: 50, max: 60}\n"
            + f"picker: ['{sys.executable}', '{picker}']\n" + SECTION
        )
        res = self.thebees("headroom", "--pick", "worker")
        self.assertEqual(json.loads(res.stdout)["harness"], "low")

    def test_a_seat_without_a_meter_has_no_score(self):
        self.use("seats:\n  omp: {kind: omp}\n  cmd: {kind: cmd}\n" + SECTION)
        self.assertEqual({seat["score"] for seat in self.seats().values()}, {None})

    def test_scores_prints_one_json_object_for_a_picker_consumer(self):
        self.use(
            "seats:\n"
            f"  a: {{kind: cmd, {self.meter('a.py', 'print(4)')}}}\n"
            f"  b: {{kind: cmd, weight: 2, {self.meter('b.py', 'print(10)')}}}\n"
            "  c: {kind: omp}\n" + SECTION
        )
        res = self.thebees("headroom", "--scores")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout.strip().splitlines()[-1]), {"a": 4.0, "b": 20.0, "c": None, "cmd": None})

    def test_pick_names_the_seat_for_a_role(self):
        self.use(
            "seats:\n"
            f"  low: {{kind: cmd, {self.meter('a.py', 'print(4)')}}}\n"
            f"  high: {{kind: cmd, {self.meter('b.py', 'print(10)')}}}\n"
            "models:\n  - {model: m, index: 55, seats: [low, high]}\nroles:\n  worker: {min: 50, max: 60}\n" + SECTION
        )
        res = self.thebees("headroom", "--pick", "worker")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout), {"harness": "high", "model": "m", "effort": None})

    def test_pick_without_a_band_names_the_role(self):
        self.use("seats:\n  a: {kind: cmd}\n" + SECTION)
        res = self.thebees("headroom", "--pick", "nobody")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("nobody", res.stderr)

    def test_the_table_lists_every_seat_with_its_score_and_note(self):
        self.use("seats:\n" + self.seat("good", "print(7)") + self.seat("junk", 'print("lots")') + SECTION)
        text = self.thebees("headroom").stdout
        self.assertRegex(text, r"good\s+cmd\s+command\s+7")
        self.assertRegex(text, r"junk\s+cmd\s+command\s+failed")


class ConfigTest(CliCase):
    def refuses(self, text, key):
        self.use(text)
        res = self.thebees("headroom")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(key, res.stderr + res.stdout)

    def test_malformed_values_name_their_key(self):
        for text, key in (
            ("headroom: {daily_pct: fast}\n", "headroom.daily_pct"),
            ("headroom: {floor_pct: 120}\n", "headroom.floor_pct"),
            ("headroom: [14]\n", "headroom"),
            ("seats:\n  a: {kind: cmd, meter: sometimes}\n", "seats.a.meter"),
            ("seats:\n  a: {kind: cmd, meter: {command: []}}\n", "seats.a.meter"),
            ("seats:\n  a: {kind: cmd, meter: {nope: 1}}\n", "seats.a.meter"),
            ("seats:\n  a: {kind: cmd, weight: 0}\n", "seats.a.weight"),
            ("seats:\n  a: {kind: cmd, weight: heavy}\n", "seats.a.weight"),
            ("seats:\n  a: {kind: cmd, weight: .nan}\n", "seats.a.weight"),
            ("seats:\n  a: {kind: cmd, weight: .inf}\n", "seats.a.weight"),
            ("seats:\n  a: {kind: claude, account: 5}\n", "seats.a.account"),
            ("seats:\n  a: {kind: claude, account: '../x'}\n", "seats.a.account"),
        ):
            with self.subTest(key=key):
                self.refuses(text, key)

    def test_a_bare_headroom_key_is_the_section_with_its_defaults(self):
        self.use("headroom:\nseats:\n  a: {kind: cmd}\n")
        self.assertEqual(self.cfg()["headroom"], {})
        self.use("seats:\n  a: {kind: cmd}\n")
        self.assertIsNone(self.cfg()["headroom"])

    def test_without_a_headroom_section_the_command_still_reads_the_meters(self):
        self.use("seats:\n  claude: {kind: claude}\n")
        res = self.thebees("--json", "headroom")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["daily_pct"], 14)


class TeeTest(CliCase):
    PAYLOAD = json.dumps({"model": "x", "rate_limits": {"seven_day": {"used_percentage": 40, "resets_at": time.time() + 3 * DAY}}})

    def cache(self, account="claude"):
        return os.path.join(self.state, ".headroom", "claude", f"{account}.json")

    def printer(self, body="import sys; sys.stdout.write('LINE:' + sys.stdin.read())"):
        return [sys.executable, self.script("line.py", body, executable=False)]

    def test_it_saves_the_json_and_passes_stdin_and_output_through(self):
        res = self.thebees("headroom", "tee", "--", *self.printer(), stdin=self.PAYLOAD)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, "LINE:" + self.PAYLOAD)
        self.assertEqual(json.loads(read(self.cache())), {"rate_limits": json.loads(self.PAYLOAD)["rate_limits"]})
        self.assertEqual(stat.S_IMODE(os.stat(self.cache()).st_mode), 0o600)

    def test_the_account_is_named_or_taken_from_the_config_dir(self):
        self.thebees("headroom", "tee", "--account", "claude-work", "--", *self.printer(), stdin=self.PAYLOAD)
        self.assertTrue(os.path.exists(self.cache("claude-work")))
        self.thebees("headroom", "tee", "--", *self.printer(), stdin=self.PAYLOAD, env={"CLAUDE_CONFIG_DIR": "/x/.claude-other"})
        self.assertTrue(os.path.exists(self.cache("claude-other")))

    def test_a_payload_without_rate_limits_leaves_the_last_good_cache(self):
        self.thebees("headroom", "tee", "--", *self.printer(), stdin=self.PAYLOAD)
        saved = read(self.cache())
        res = self.thebees("headroom", "tee", "--", *self.printer(), stdin=json.dumps({"model": "x"}))
        self.assertEqual(res.stdout, 'LINE:{"model": "x"}')
        self.assertEqual(read(self.cache()), saved)

    def test_only_the_rate_limits_are_kept_never_the_rest_of_the_status_line_json(self):
        payload = json.dumps({"session_id": "s-1", "cwd": "/somewhere/private", "rate_limits": {"seven_day": {"used_percentage": 1}}})
        self.thebees("headroom", "tee", "--", *self.printer(), stdin=payload)
        saved = read(self.cache())
        self.assertNotIn("private", saved)
        self.assertNotIn("session_id", saved)

    def test_an_account_named_with_its_leading_dot_is_saved_under_the_name_readers_use(self):
        self.thebees("headroom", "tee", "--account", ".claude-work", "--", *self.printer(), stdin=self.PAYLOAD)
        self.assertTrue(os.path.exists(self.cache("claude-work")))

    def test_stop_signals_reach_the_wrapped_command(self):
        marker = os.path.join(self.tmp, "got-signal")
        body = (
            "import signal, sys, time\n"
            f"def handle(signum, _frame):\n    open({marker!r}, 'w').write(str(signum))\n    sys.exit(3)\n"
            "for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):\n    signal.signal(sig, handle)\n"
            "print('ready', flush=True)\ntime.sleep(30)\n"
        )
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=sig.name):
                if os.path.exists(marker):
                    os.remove(marker)
                proc = subprocess.Popen(
                    [sys.executable, "-m", "thebees", "headroom", "tee", "--", *self.printer(body)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=self.env,
                )
                self.addCleanup(proc.kill)
                proc.stdin.write(self.PAYLOAD)
                proc.stdin.close()
                self.assertEqual(proc.stdout.readline().strip(), "ready")
                proc.send_signal(sig)
                self.assertEqual(proc.wait(timeout=90), 3)
                self.assertEqual(read(marker), str(int(sig)))

    def test_input_that_is_not_json_still_reaches_the_command_and_is_not_saved(self):
        res = self.thebees("headroom", "tee", "--", *self.printer(), stdin="plain text")
        self.assertEqual((res.returncode, res.stdout), (0, "LINE:plain text"))
        self.assertFalse(os.path.exists(self.cache()))

    def test_a_failing_command_keeps_its_output_and_exit_code(self):
        failing = self.printer("import sys; sys.stdout.write('partial'); sys.exit(7)")
        res = self.thebees("headroom", "tee", "--", *failing, stdin=self.PAYLOAD)
        self.assertEqual((res.returncode, res.stdout), (7, "partial"))
        self.assertTrue(os.path.exists(self.cache()))

    def test_a_missing_command_still_saves_and_exits_127_with_no_output(self):
        res = self.thebees("headroom", "tee", "--", os.path.join(self.tmp, "no-such-statusline"), stdin=self.PAYLOAD)
        self.assertEqual((res.returncode, res.stdout), (127, ""))
        self.assertIn("no-such-statusline", res.stderr)
        self.assertTrue(os.path.exists(self.cache()))

    def test_an_unwritable_cache_never_costs_the_status_line(self):
        blocker = os.path.join(self.tmp, "blocker")
        open(blocker, "w").close()
        res = self.thebees("headroom", "tee", "--", *self.printer(), stdin=self.PAYLOAD, env={"THEBEES_STATE_DIR": blocker})
        self.assertEqual((res.returncode, res.stdout), (0, "LINE:" + self.PAYLOAD))

    def test_a_bad_thebees_room_cannot_stop_the_status_line(self):
        res = self.thebees("headroom", "tee", "--", *self.printer(), stdin=self.PAYLOAD, env={"THEBEES_ROOM": "feature/auth"})
        self.assertEqual((res.returncode, res.stdout), (0, "LINE:" + self.PAYLOAD))

    def test_nesting_deep_enough_to_overflow_the_json_parser_still_runs_the_command(self):
        deep = "[" * 6000 + "]" * 6000
        res = self.thebees("headroom", "tee", "--", *self.printer(), stdin=deep)
        self.assertEqual((res.returncode, res.stdout), (0, "LINE:" + deep))

    def test_a_shell_status_line_works_wrapped_as_sh_c(self):
        path = self.script("line.py", 'import sys; sys.stdout.write("LINE:" + sys.stdin.read())', executable=False)
        line = f"{sys.executable} {path}"
        shapes = {
            "env prefix": (f"NO_COLOR=1 {line}", "LINE:" + self.PAYLOAD),
            "compound": (f"printf '[work] '; {line}", "[work] LINE:" + self.PAYLOAD),
            "capture": (f"input=$(cat); printf %s \"$input\" | {line}", "LINE:" + self.PAYLOAD),
        }
        for name, (command, expected) in shapes.items():
            with self.subTest(shape=name):
                res = self.thebees("headroom", "tee", "--", "sh", "-c", command, stdin=self.PAYLOAD)
                self.assertEqual((res.returncode, res.stdout), (0, expected))
        self.assertTrue(os.path.exists(self.cache()))

    def test_it_asks_for_a_command_to_wrap(self):
        res = self.thebees("headroom", "tee", stdin=self.PAYLOAD)
        self.assertEqual(res.returncode, 2)
        self.assertIn("--", res.stderr)

    def test_the_command_may_take_flags_of_its_own(self):
        res = self.thebees("headroom", "tee", "--account", "a", "--", *self.printer("import sys; print(sys.argv[1:])"), "--json", "-x", stdin=self.PAYLOAD)
        self.assertEqual(res.stdout.strip(), "['--json', '-x']")


class RunChildRaceTest(CliCase):
    def test_a_stop_signal_that_arrives_while_the_command_is_starting_is_delivered_to_it(self):
        marker, ready = os.path.join(self.tmp, "got-signal"), os.path.join(self.tmp, "ready")
        body = (
            "import signal, sys, time\n"
            f"def handle(signum, _frame):\n    open({marker!r}, 'w').write('term')\n    sys.exit(3)\n"
            f"signal.signal(signal.SIGTERM, handle)\nopen({ready!r}, 'w').close()\ntime.sleep(8)\n"
        )
        script = self.script("child.py", body, executable=False)
        real = subprocess.Popen

        class SlowPopen(real):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                started = time.monotonic()
                while not os.path.exists(ready) or time.monotonic() - started < 0.6:
                    time.sleep(0.05)

        timer = threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM))
        timer.start()
        self.addCleanup(timer.cancel)
        with mock.patch.object(headroom.subprocess, "Popen", SlowPopen):
            code = headroom.run_child([sys.executable, script], b"")
        self.assertEqual(code, 3)
        self.assertTrue(os.path.exists(marker))


class DetectTest(CliCase):
    def models(self, *ids):
        return json.dumps({"data": [{"id": name} for name in ids]}).encode()

    def test_a_server_that_answers_v1_models_lists_its_model_ids(self):
        server = ProbeServer(body=self.models("qwen-3-coder", "deepseek-v4"))
        self.addCleanup(server.stop)
        found = headroom.detect_servers([("Test server", server.server_address[1])])
        self.assertEqual(found, [{"name": "Test server", "port": server.server_address[1], "up": True,
                                  "models": ["qwen-3-coder", "deepseek-v4"]}])

    def test_closed_ports_and_non_openai_answers_are_reported_down(self):
        server = ProbeServer(status=404)
        self.addCleanup(server.stop)
        junk = ProbeServer(body=b"<html>")
        self.addCleanup(junk.stop)
        import socket
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
        found = headroom.detect_servers([("Missing", server.server_address[1]), ("Junk", junk.server_address[1]), ("Closed", closed_port)])
        self.assertEqual([entry["up"] for entry in found], [False, False, False])
        self.assertEqual([entry["models"] for entry in found], [[], [], []])

    def test_a_redirect_is_not_followed(self):
        target = ProbeServer(body=self.models("secret-model"))
        self.addCleanup(target.stop)
        redirecting = ProbeServer(status=302)
        redirecting.location = f"http://127.0.0.1:{target.server_address[1]}/v1/models"
        self.addCleanup(redirecting.stop)
        found = headroom.detect_servers([("Redirector", redirecting.server_address[1])])
        self.assertEqual((found[0]["up"], found[0]["models"]), (False, []))
        self.assertEqual(target.hits, 0)

    def test_servers_are_asked_together_with_one_second_timeouts(self):
        self.assertEqual(headroom.DETECT_TIMEOUT, 1)
        slow = [ProbeServer(delay=1.5) for _ in range(4)]
        for server in slow:
            self.addCleanup(server.stop)
        self.inproc(DETECT_TIMEOUT=0.25)
        started = time.monotonic()
        found = headroom.detect_servers([(f"slow{n}", s.server_address[1]) for n, s in enumerate(slow)])
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertFalse(any(entry["up"] for entry in found))

    def test_the_usual_ports_are_the_ones_the_brief_names(self):
        self.assertEqual(
            {(name, port) for name, port in headroom.LOCAL_SERVERS},
            {("LM Studio", 1234), ("Ollama", 11434), ("llama.cpp", 8080), ("mlx-serve", 11234), ("oMLX", 8012), ("oMLX", 8000)},
        )

    def test_the_report_names_harnesses_config_dirs_and_the_codex_catalog(self):
        for name in (".claude", ".claude-work", ".claude-old"):
            os.makedirs(os.path.join(self.home, name))
        open(os.path.join(self.home, ".claude.json"), "w").close()
        os.makedirs(os.path.join(self.home, ".claudette"))
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        for name in ("claude", "codex"):
            self.script(f"bin/{name}", "#!/bin/sh\n")
        os.makedirs(self.codex)
        open(os.path.join(self.codex, "models_cache.json"), "w").close()
        with mock.patch.dict(os.environ, {"PATH": bindir, "CODEX_HOME": self.codex}):
            report = headroom.detect(home=self.home, servers=[])
        self.assertEqual(report["harnesses"], {"claude": True, "codex": True, "omp": False, "agy": False})
        self.assertEqual(report["claude_config_dirs"], [".claude", ".claude-old", ".claude-work"])
        self.assertEqual(report["codex"], {"home": True, "catalog": True})
        self.assertEqual(report["local_servers"], [])

    def test_the_catalog_is_absent_without_the_file(self):
        with mock.patch.dict(os.environ, {"CODEX_HOME": self.codex}):
            self.assertEqual(headroom.detect(home=self.home, servers=[])["codex"], {"home": False, "catalog": False})

    def test_the_command_prints_the_report_as_json_without_touching_the_config(self):
        res = self.thebees("headroom", "detect", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        report = json.loads(res.stdout)
        self.assertEqual(set(report), {"harnesses", "claude_config_dirs", "codex", "local_servers"})
        self.assertEqual(len(report["local_servers"]), len(headroom.LOCAL_SERVERS))
        self.assertFalse(os.path.exists(self.env["THEBEES_CONFIG"]))

    def test_the_text_report_is_readable(self):
        res = self.thebees("headroom", "detect")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("harnesses", res.stdout)


if __name__ == "__main__":
    unittest.main()
