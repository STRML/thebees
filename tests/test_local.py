"""Local seats: config validation, the time window, candidate choice and the health probe."""
import contextlib
import http.server
import io
import json
import os
import socket
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime
from unittest import mock

from thebees import config as thebees_config
from thebees import cli, headroom, local, spawn, store, worker

try:
    from tests.probe_server import ProbeServer, closed_port_url
except ModuleNotFoundError:
    from probe_server import ProbeServer, closed_port_url

TUESDAY = datetime(2026, 12, 1)
SATURDAY = datetime(2026, 12, 5)


def at(day, hour, minute=0):
    return day.replace(hour=hour, minute=minute)


def load(text):
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "config.yaml")
        with open(path, "w") as f:
            f.write(text)
        return thebees_config.load(path)


BASE = """
seats:
  cloud: {kind: cmd}
  gpu: {kind: omp, profile: local, local: true, pool: gpu-box, capacity: 4, probe: "http://gpu-box.local:8080/health"}
models:
  - {model: cloud-1, index: 55, seats: [cloud]}
  - {model: gpu-box/deepseek-v4, index: 48, seats: [gpu]}
roles:
  worker: {min: 54, max: 58}
  simple: {min: 40, max: 53}
"""


class LocalConfigTest(unittest.TestCase):
    def test_a_valid_config_loads_with_its_defaults(self):
        cfg = load(BASE + "local: {roles: [simple], hours: ['18:00-09:00'], days: [sat, sun], below: 20}\n")
        self.assertEqual(cfg["local"]["roles"], ["simple"])
        self.assertEqual(cfg["local"]["hours"], [(18 * 60, 9 * 60)])
        self.assertEqual(cfg["local"]["days"], frozenset({5, 6}))
        self.assertEqual(cfg["local"]["below"], 20.0)
        self.assertTrue(thebees_config.is_local(cfg["seats"]["gpu"]))
        self.assertFalse(thebees_config.is_local(cfg["seats"]["cloud"]))

    def test_without_a_local_section_no_role_uses_local_seats_by_default(self):
        cfg = load(BASE)
        self.assertEqual(cfg["local"], {"roles": [], "hours": [], "days": frozenset(), "below": None, "bonus": 0.0})

    def test_local_bonus_uprates_available_local_seats_and_rejects_bad_values(self):
        cfg = load(BASE + "local: {roles: [simple, worker], bonus: 100}\n")
        self.assertEqual(cfg["local"]["bonus"], 100.0)
        row = local.seat_row(cfg, "gpu", 3, (True, ""))
        self.assertEqual(row["score"], 125.0)
        self.assertIsNone(local.seat_row(cfg, "gpu", 4, (True, ""))["score"])
        self.assertIsNone(local.seat_row(cfg, "gpu", 0, (False, "down"))["score"])
        picked = thebees_config.choose(cfg, "worker", {"cloud": 90}, None, local_scores={"gpu": row["score"]})
        self.assertEqual(picked["harness"], "gpu")
        for bad in ("-1", "true", "lots", ".inf"):
            with self.subTest(bad=bad):
                self.refuses(BASE + f"local: {{bonus: {bad}}}\n", "local.bonus")

    def refuses(self, text, key):
        with self.assertRaises(SystemExit) as caught:
            load(text)
        self.assertIn(key, str(caught.exception))

    def test_malformed_values_name_their_key(self):
        for section, key in (
            ("local: {hours: ['6pm-9am']}", "local.hours"),
            ("local: {hours: '18:00-09:00'}", "local.hours"),
            ("local: {hours: ['18:00-18:00']}", "local.hours"),
            ("local: {hours: ['25:00-26:00']}", "local.hours"),
            ("local: {days: [someday]}", "local.days"),
            ("local: {days: sat}", "local.days"),
            ("local: {below: soon}", "local.below"),
            ("local: {roles: simple}", "local.roles"),
            ("local: [simple]", "local"),
        ):
            with self.subTest(section=section):
                self.refuses(BASE + section + "\n", key)

    def test_malformed_seat_values_name_their_key(self):
        for old, new, key in (
            ("capacity: 4", "capacity: 0", "seats.gpu.capacity"),
            ("capacity: 4", "capacity: many", "seats.gpu.capacity"),
            ("capacity: 4", "capacity: 2.5", "seats.gpu.capacity"),
            ("capacity: 4", "capacity: true", "seats.gpu.capacity"),
            ('probe: "http://gpu-box.local:8080/health"', "probe: 8080", "seats.gpu.probe"),
            ('probe: "http://gpu-box.local:8080/health"', "probe: file:///etc/passwd", "seats.gpu.probe"),
            ("cloud: {kind: cmd}", "cloud: {kind: cmd, launcher: omp}", "seats.cloud.launcher"),
            ("cloud: {kind: cmd}", "cloud: {kind: cmd, launcher: []}", "seats.cloud.launcher"),
            ("local: true", "local: yes please", "seats.gpu.local"),
            ("kind: omp", "kind: agy", "seats.gpu"),
        ):
            with self.subTest(new=new):
                self.refuses(BASE.replace(old, new), key)

    def refuses_seat(self, text, *words):
        with self.assertRaises(SystemExit) as caught:
            load(text)
        message = str(caught.exception)
        self.assertIn("seats.edge", message)
        for word in words:
            self.assertIn(word, message)

    def test_a_local_claude_or_codex_seat_declares_its_endpoint_and_thebees_sets_the_variable_itself(self):
        for kind in ("claude", "codex"):
            with self.subTest(kind=kind):
                self.refuses_seat(f"seats:\n  edge: {{kind: {kind}, local: true}}\n", "endpoint")
                for bad in ("8080", "ftp://gpu-box.local", "gpu-box.local:8080", "''"):
                    self.refuses_seat(f"seats:\n  edge: {{kind: {kind}, local: true, endpoint: {bad}}}\n", "endpoint")
                ok = load(f"seats:\n  edge: {{kind: {kind}, local: true, endpoint: 'http://gpu-box.local:8080'}}\n")
                self.assertEqual(ok["seats"]["edge"]["endpoint"], "http://gpu-box.local:8080")

    def test_a_local_omp_seat_declares_its_profile_and_serves_only_provider_named_models(self):
        seat = "seats:\n  edge: {kind: omp, local: true%s}\nmodels:\n  - {model: %s, index: 48, seats: [edge]}\n"
        self.refuses_seat(seat % ("", "gpu-box/deepseek-v4"), "profile")
        self.refuses_seat(seat % (", profile: ''", "gpu-box/deepseek-v4"), "profile")
        self.refuses_seat(seat % (", profile: 'a b'", "gpu-box/deepseek-v4"), "profile")
        self.refuses_seat(seat % (", profile: local", "deepseek-v4"), "provider")
        self.refuses_seat("seats:\n  edge: {kind: omp, local: true, profile: local}\n", "provider")
        self.assertIn("edge", load(seat % (", profile: local", "gpu-box/deepseek-v4"))["seats"])

    def test_a_local_launcher_is_one_word_that_is_not_a_shell_or_a_wrapper(self):
        base = "http://gpu-box.local:8080"
        for launcher in ("[env]", "[/usr/bin/env]", "[nohup]", "[caffeinate]", "[sh]", "[/bin/bash]", "[zsh]", "[nice]", "[stdbuf]",
                         "[env, X=1]", "[my-claude, --flag]", "['my claude']", "[]", "my-claude", "['']"):
            with self.subTest(launcher=launcher):
                self.refuses_seat(f"seats:\n  edge: {{kind: claude, local: true, endpoint: '{base}', launcher: {launcher}}}\n", "launcher")
        for kind, extra in (("claude", f"endpoint: '{base}'"), ("codex", f"endpoint: '{base}'"), ("omp", "profile: local")):
            for launcher in ("[/opt/bin/my-wrapper]", f"[{kind}]", f"[/opt/bin/{kind}]"):
                with self.subTest(kind=kind, launcher=launcher):
                    models = "models:\n  - {model: gpu-box/m, index: 1, seats: [edge]}\n" if kind == "omp" else ""
                    text = f"seats:\n  edge: {{kind: {kind}, local: true, {extra}, launcher: {launcher}}}\n{models}"
                    self.assertIn("edge", load(text)["seats"])

    def test_endpoint_and_profile_belong_to_local_claude_codex_and_omp_seats_only(self):
        for line in ("kind: claude, endpoint: 'http://x'", "kind: omp, profile: local", "kind: cmd, endpoint: 'http://x'",
                     "kind: cmd, local: true, profile: local"):
            with self.subTest(line=line):
                self.refuses_seat(f"seats:\n  edge: {{{line}}}\n", "only")

    def test_a_local_cmd_seat_and_cloud_seats_with_their_own_launchers_are_unchanged(self):
        self.assertIn("edge", load("seats:\n  edge: {kind: cmd, local: true}\n")["seats"])
        text = "seats:\n  work: {kind: claude, launcher: [env, CLAUDE_CONFIG_DIR=/x/.claude-work, claude]}\n"
        self.assertEqual(load(text)["seats"]["work"]["launcher"][0], "env")

    def test_seats_sharing_a_pool_agree_on_its_capacity(self):
        text = BASE.replace(
            "models:",
            "  gpu2: {kind: cmd, local: true, pool: gpu-box, capacity: 8}\nmodels:",
        )
        self.refuses(text, "pool gpu-box")

    def test_capacity_defaults_to_one_and_pool_to_the_seat_name(self):
        cfg = load("seats:\n  solo: {kind: cmd, local: true}\n")
        self.assertEqual(local.capacity(cfg, "solo"), 1)
        self.assertEqual(thebees_config.pool(cfg, "solo"), "solo")


class WindowTest(unittest.TestCase):
    def window(self, **fields):
        return load(BASE + f"local: {fields!r}\n".replace("'", '"'))["local"]

    def test_hours_that_cross_midnight(self):
        cfg = self.window(hours=["18:00-09:00"])
        for hour, minute, expected in ((17, 59, False), (18, 0, True), (23, 59, True), (0, 0, True), (8, 59, True), (9, 0, False), (12, 0, False)):
            with self.subTest(at=f"{hour}:{minute:02}"):
                self.assertEqual(local.in_window(cfg, at(TUESDAY, hour, minute)), expected)

    def test_hours_inside_one_day(self):
        cfg = self.window(hours=["09:00-17:00"])
        for hour, minute, expected in ((8, 59, False), (9, 0, True), (16, 59, True), (17, 0, False)):
            with self.subTest(at=f"{hour}:{minute:02}"):
                self.assertEqual(local.in_window(cfg, at(TUESDAY, hour, minute)), expected)

    def test_several_ranges(self):
        cfg = self.window(hours=["06:00-07:00", "12:00-13:00"])
        self.assertEqual([local.in_window(cfg, at(TUESDAY, h)) for h in (5, 6, 7, 12, 13)], [False, True, False, True, False])

    def test_listed_days_count_all_day_in_addition_to_hours(self):
        cfg = self.window(hours=["18:00-09:00"], days=["sat", "sun"])
        self.assertTrue(local.in_window(cfg, at(SATURDAY, 12)))
        self.assertFalse(local.in_window(cfg, at(TUESDAY, 12)))
        self.assertTrue(local.in_window(cfg, at(TUESDAY, 19)))

    def test_days_alone(self):
        cfg = self.window(days=["sat"])
        self.assertTrue(local.in_window(cfg, at(SATURDAY, 0)))
        self.assertFalse(local.in_window(cfg, at(TUESDAY, 3)))

    def test_no_window_means_any_time(self):
        self.assertTrue(local.in_window(self.window(roles=["simple"]), at(TUESDAY, 12)))


class OfferTest(unittest.TestCase):
    """What the default mode lets a role use: (allowed, below)."""

    def offer(self, section, role, when):
        return local.default_offer(load(BASE + section + "\n"), role, when)

    def test_a_role_not_listed_never_uses_local_seats(self):
        self.assertEqual(self.offer("local: {roles: [simple]}", "worker", at(TUESDAY, 12)), (False, None))

    def test_no_local_section_offers_nothing(self):
        self.assertEqual(self.offer("", "simple", at(TUESDAY, 12)), (False, None))

    def test_a_listed_role_without_a_window_always_may(self):
        self.assertEqual(self.offer("local: {roles: [simple]}", "simple", at(TUESDAY, 12)), (True, None))

    def test_inside_the_window_it_may(self):
        section = "local: {roles: [simple], hours: ['18:00-09:00'], below: 20}"
        self.assertEqual(self.offer(section, "simple", at(TUESDAY, 20)), (True, None))

    def test_outside_the_window_it_may_only_below_the_threshold(self):
        section = "local: {roles: [simple], hours: ['18:00-09:00'], below: 20}"
        self.assertEqual(self.offer(section, "simple", at(TUESDAY, 12)), (True, 20.0))

    def test_below_with_no_hours_or_days_means_always_outside_the_window(self):
        self.assertEqual(self.offer("local: {roles: [simple], below: 20}", "simple", at(TUESDAY, 12)), (True, 20.0))
        self.assertEqual(self.offer("local: {roles: [simple], below: 20}", "simple", at(SATURDAY, 3)), (True, 20.0))

    def test_outside_the_window_without_below_it_may_not(self):
        section = "local: {roles: [simple], hours: ['18:00-09:00']}"
        self.assertEqual(self.offer(section, "simple", at(TUESDAY, 12)), (False, None))


class CandidatesTest(unittest.TestCase):
    def setUp(self):
        text = BASE.replace(
            "models:",
            "  big: {kind: cmd, local: true, capacity: 2}\n  reader: {kind: agy, command: [agy]}\nmodels:",
        ).replace("  - {model: cloud-1", "  - {model: big-local, index: 52, seats: [big]}\n  - {model: cloud-1")
        text += "unknown_score: 0\nspread_penalty: 10\n"
        self.cfg = load(text)

    def test_the_band_minimum_is_waived_for_local_seats_and_the_maximum_kept(self):
        band = {"min": 54, "max": 58}
        found = thebees_config.local_candidates(self.cfg, band, {"gpu": 80.0, "big": 50.0})
        self.assertEqual(sorted(name for _, _, name, _, _ in found), ["big", "gpu"])
        self.assertEqual(thebees_config.local_candidates(self.cfg, {"min": 54, "max": 50}, {"gpu": 80.0, "big": 50.0})[0][2], "gpu")

    def test_a_seat_without_a_score_is_not_a_candidate(self):
        self.assertEqual(thebees_config.local_candidates(self.cfg, {"min": 0, "max": 99}, {"gpu": None}), [])
        self.assertEqual(thebees_config.local_candidates(self.cfg, {"min": 0, "max": 99}, {}), [])

    def test_a_named_model_narrows_the_candidates(self):
        found = thebees_config.local_candidates(self.cfg, {"min": 0, "max": 99}, {"gpu": 80.0, "big": 50.0}, model="big-local")
        self.assertEqual([name for _, _, name, _, _ in found], ["big"])

    def test_cloud_candidates_never_include_local_seats(self):
        found = thebees_config.candidates(self.cfg, {"min": 0, "max": 99}, {"cloud": 5})
        self.assertEqual({name for _, _, name, _, _ in found}, {"cloud"})

    def test_choose_lets_local_seats_compete_without_the_spread_penalty(self):
        scores = {"cloud": 30}
        load = {"gpu-box": 3, "cloud": 0}
        seat = thebees_config.choose(self.cfg, "worker", scores, load, local_scores={"gpu": 40.0})
        self.assertEqual(seat["harness"], "gpu")
        self.assertEqual(seat["model"], "gpu-box/deepseek-v4")

    def test_a_cloud_seat_with_more_headroom_still_wins_in_the_default_mode(self):
        seat = thebees_config.choose(self.cfg, "worker", {"cloud": 90}, None, local_scores={"gpu": 40.0})
        self.assertEqual(seat["harness"], "cloud")

    def test_below_admits_local_seats_only_when_no_cloud_seat_scores_above_it(self):
        spare = {"gpu": 40.0}
        self.assertEqual(thebees_config.choose(self.cfg, "worker", {"cloud": 50}, None, local_scores=spare, local_below=20)["harness"], "cloud")
        self.assertEqual(thebees_config.choose(self.cfg, "worker", {"cloud": 20}, None, local_scores=spare, local_below=20)["harness"], "gpu")
        self.assertEqual(thebees_config.choose(self.cfg, "worker", {"cloud": "throttled"}, None, local_scores=spare, local_below=20)["harness"], "gpu")

    def test_a_cloud_seat_with_no_reading_counts_as_not_above_the_threshold(self):
        seat = thebees_config.choose(self.cfg, "worker", {"cloud": None}, None, local_scores={"gpu": 40.0}, local_below=20)
        self.assertEqual(seat["harness"], "gpu")

    def test_choose_local_takes_the_best_local_seat_or_nothing(self):
        best = thebees_config.choose_local(self.cfg, "worker", {"gpu": 25.0, "big": 50.0})
        self.assertEqual((best["harness"], best["model"]), ("big", "big-local"))
        self.assertIsNone(thebees_config.choose_local(self.cfg, "worker", {}))

    def test_read_only_local_seats_do_not_take_writing_roles(self):
        cfg = load(
            "seats:\n  ro: {kind: cmd, local: true, writes: false}\nmodels:\n  - {model: m, index: 50, seats: [ro]}\n"
            "roles:\n  worker: {min: 40, max: 60}\n  verifier: {min: 40, max: 60, writes: false}\n"
        )
        self.assertIsNone(thebees_config.choose_local(cfg, "worker", {"ro": 100.0}))
        self.assertEqual(thebees_config.choose_local(cfg, "verifier", {"ro": 100.0})["harness"], "ro")


class ProbeTest(unittest.TestCase):
    def setUp(self):
        self.server = ProbeServer()
        self.addCleanup(self.server.stop)

    def test_a_2xx_answer_is_up(self):
        self.assertEqual(local.probe(self.server.url), (True, ""))

    def test_a_server_error_is_down_and_says_why(self):
        self.server.status = 500
        self.assertEqual(local.probe(self.server.url), (False, "HTTP 500"))

    def test_a_refused_connection_is_down(self):
        up, reason = local.probe(closed_port_url())
        self.assertFalse(up)
        self.assertIn("refused", reason)

    def test_a_slow_server_times_out_after_two_seconds(self):
        self.server.delay = 4
        started = time.monotonic()
        up, reason = local.probe(self.server.url)
        self.assertFalse(up)
        self.assertIn("timed out", reason)
        self.assertLess(time.monotonic() - started, 3.5)

    def test_a_probe_ignores_proxy_settings(self):
        proxied = dict(os.environ, http_proxy="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9")
        with mock.patch.dict(os.environ, proxied):
            self.assertEqual(local.probe(self.server.url), (True, ""))

    def test_probe_all_asks_each_distinct_url_once(self):
        cfg = load(
            f"seats:\n  a: {{kind: cmd, local: true, probe: '{self.server.url}'}}\n"
            f"  b: {{kind: cmd, local: true, probe: '{self.server.url}'}}\n"
            "  c: {kind: cmd, local: true}\n"
        )
        self.assertEqual(local.probe_all(cfg), {"a": (True, ""), "b": (True, ""), "c": (True, "")})
        self.assertEqual(self.server.hits, 1)

    def test_per_seat_probe_timeout_is_honored_and_validated(self):
        self.server.delay = 0.2
        cfg = load(
            f"seats:\n"
            f"  fast: {{kind: cmd, local: true, probe: '{self.server.url}', probe_timeout: 0.1}}\n"
            f"  short_ok: {{kind: cmd, local: true, probe: '{self.server.url}', probe_timeout: 0.35}}\n"
            f"  patient: {{kind: cmd, local: true, probe: '{self.server.url}', probe_timeout: 5}}\n"
        )
        answers = local.probe_all(cfg)
        self.assertFalse(answers["fast"][0])
        self.assertIn("0.1s", answers["fast"][1])
        self.assertEqual(answers["short_ok"], (True, ""))
        self.assertEqual(answers["patient"], (True, ""))
        self.assertEqual(local.probe_timeout(cfg, "patient"), 5.0)
        self.assertEqual(local.probe_timeout({"seats": {"g": {}}}, "g"), float(local.PROBE_TIMEOUT))
        for bad in (
            "seats:\n  cloud: {kind: claude, probe_timeout: 5}\n",
            "seats:\n  cloud: {kind: claude, probe_timeout: null}\n",
            "seats:\n  gpu: {kind: cmd, local: true, probe_timeout: null}\n",
            "seats:\n  gpu: {kind: cmd, local: true, probe_timeout: 0}\n",
            "seats:\n  gpu: {kind: cmd, local: true, probe_timeout: -1}\n",
            "seats:\n  gpu: {kind: cmd, local: true, probe_timeout: 31}\n",
            "seats:\n  gpu: {kind: cmd, local: true, probe_timeout: 1.0e+20}\n",
        ):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                load(bad)

    def test_may_pick_and_pick_only_honor_lens_prefer(self):
        cfg = load(
            "seats:\n"
            "  codex: {kind: codex}\n"
            "  gpu-a: {kind: cmd, local: true, capacity: 2}\n"
            "  gpu-b: {kind: cmd, local: true, capacity: 2}\n"
            "models:\n"
            "  - {model: gpt-6.2-sol, index: 52, seats: [codex]}\n"
            "  - {model: local-a, index: 30, seats: [gpu-a]}\n"
            "  - {model: local-b, index: 35, seats: [gpu-b]}\n"
            "roles:\n"
            "  verifier-lite: {min: 48, max: 55, writes: false}\n"
            "lenses:\n"
            "  deslop:\n"
            "    prefer: [gpu-a]\n"
        )
        now = datetime(2026, 12, 10, 12, 0)
        deslop_args = types.SimpleNamespace(room="r", harness=None, model=None, effort=None, role="verifier-lite", lens_label="deslop")
        other_args = types.SimpleNamespace(room="r", harness=None, model=None, effort=None, role="verifier-lite", lens_label="executor")
        self.assertTrue(local.may_pick(cfg, deslop_args, None, now))
        self.assertFalse(local.may_pick(cfg, other_args, None, now))
        rows = [
            {"seat": "gpu-a", "score": 50.0, "reason": "", "models": ["local-a"]},
            {"seat": "gpu-b", "score": 100.0, "reason": "", "models": ["local-b"]},
        ]
        self.assertEqual(local.pick_only(cfg, deslop_args, rows)["harness"], "gpu-a")
        self.assertEqual(local.pick_only(cfg, other_args, rows)["harness"], "gpu-b")


class PickOnlyModelTest(unittest.TestCase):
    def test_an_explicit_model_that_matched_a_wildcard_entry_is_kept(self):
        cfg = load(
            "seats:\n  gpu: {kind: cmd, local: true, capacity: 2}\n"
            "models:\n  - {model: 'gpu-*-deep', index: 48, seats: [gpu], effort: high}\n"
            "roles:\n  worker: {min: 40, max: 60}\n"
        )
        rows = [{"seat": "gpu", "score": 100.0, "reason": "", "models": ["gpu-*-deep"]}]
        args = types.SimpleNamespace(room="r", harness=None, model="gpu-6.2-deep", role="worker", effort=None)
        self.assertEqual(local.pick_only(cfg, args, rows)["model"], "gpu-6.2-deep")
        args.model = None
        self.assertEqual(local.pick_only(cfg, args, rows)["model"], "gpu-*-deep")


class ProbeDeadlineTest(unittest.TestCase):
    def test_a_name_that_never_resolves_cannot_hold_the_probe_past_its_deadline(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def never_resolves(*args, **kwargs):
            release.wait(10)
            raise socket.gaierror("probe finished")

        started = time.monotonic()
        with mock.patch("socket.getaddrinfo", side_effect=never_resolves):
            up, reason = local.probe("http://gpu-box.invalid:8080/health")
        self.assertFalse(up)
        self.assertIn("timed out", reason)
        self.assertLess(time.monotonic() - started, 3)


class SeatBinaryTest(unittest.TestCase):
    def test_the_binary_is_the_first_word_after_env_its_options_and_assignments(self):
        for launcher, expected in (
            (["env", "X=1", "omp", "--profile", "p"], "omp"),
            (["env", "-u", "FOO", "X=1", "Y=2", "claude"], "claude"),
            (["env", "-i", "codex", "exec"], "codex"),
            (["omp", "--profile", "p"], "omp"),
            (["/opt/bin/wrapper"], "/opt/bin/wrapper"),
            (["env", "X=1"], None),
        ):
            with self.subTest(launcher=launcher):
                self.assertEqual(cli.seat_binary({"kind": "omp", "launcher": launcher}), expected)

    def test_without_a_launcher_it_is_the_kind(self):
        self.assertEqual(cli.seat_binary({"kind": "codex"}), "codex")
        self.assertEqual(cli.seat_binary({"kind": "agy"}), "agy")
        self.assertIsNone(cli.seat_binary({"kind": "cmd"}))


class LauncherTest(unittest.TestCase):
    """What a worker runs for omp, codex and claude seats."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def worker(self, seat, model="m", effort="high"):
        return types.SimpleNamespace(
            seat=seat, model=model, effort=effort, agent="w1", room="r", url="redis://x", path=lambda name: os.path.join(self.tmp.name, name),
            system_prompt=lambda: "SYS", claude_flags=[], harness="seat", key="seat",
        )

    def test_a_local_omp_seat_gets_its_profile_from_thebees_on_a_first_wake_and_a_resume(self):
        seat = {"kind": "omp", "local": True, "profile": "local"}
        first, _, _ = worker.omp_seat(self.worker(seat, model="gpu-box/m"), "hi", "")
        resumed, _, _ = worker.omp_seat(self.worker(seat, model="gpu-box/m"), "hi", "sid")
        self.assertEqual(first[:5], ["omp", "--profile", "local", "-p", "--mode"])
        self.assertEqual(resumed[:4], ["omp", "--profile", "local", "-p"])
        self.assertIn("-c", resumed)
        self.assertEqual(resumed[resumed.index("--model") + 1], "gpu-box/m")

    def test_a_one_word_launcher_replaces_the_binary_and_the_profile_still_follows(self):
        seat = {"kind": "omp", "local": True, "profile": "local", "launcher": ["/opt/bin/my-omp"]}
        argv, _, _ = worker.omp_seat(self.worker(seat, model="gpu-box/m"), "hi", "")
        self.assertEqual(argv[:3], ["/opt/bin/my-omp", "--profile", "local"])

    def test_a_cloud_omp_seat_gets_no_profile_and_keeps_its_launcher_words(self):
        argv, _, _ = worker.omp_seat(self.worker({"kind": "omp", "launcher": ["omp", "--profile", "work"]}), "hi", "")
        self.assertEqual(argv[:5], ["omp", "--profile", "work", "-p", "--mode"])
        self.assertEqual(argv.count("--profile"), 1)

    def test_a_cloud_seat_keeps_whatever_endpoint_the_environment_has(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_BASE_URL": "https://proxy.example"}):
            _, _, env = worker.claude_seat(self.worker({"kind": "claude"}), "hi", "")
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://proxy.example")

    def test_codex_launcher_words_lead_the_command_for_a_cloud_seat(self):
        seat = {"kind": "codex", "launcher": ["env", "X=1", "codex"]}
        first, _, _ = worker.codex_seat(self.worker(seat), "hi", "")
        resumed, _, _ = worker.codex_seat(self.worker(seat), "hi", "sid")
        self.assertEqual(first[:4], ["env", "X=1", "codex", "exec"])
        self.assertEqual(resumed[:5], ["env", "X=1", "codex", "exec", "resume"])

    def test_without_a_launcher_the_commands_are_unchanged(self):
        self.assertEqual(worker.omp_seat(self.worker({"kind": "omp"}), "hi", "")[0][:3], ["omp", "-p", "--mode"])
        self.assertEqual(worker.codex_seat(self.worker({"kind": "codex"}), "hi", "")[0][:2], ["codex", "exec"])

    def test_session_files_and_the_omp_directory_are_keyed_by_seat_and_for_a_local_seat_by_model(self):
        cloud, other = {"kind": "omp"}, {"kind": "omp"}
        local_seat = {"kind": "omp", "local": True, "profile": "local"}
        keys = {
            "cloud": worker.session_key("cloud", cloud, "anthropic/sonnet"),
            "cloud-other-model": worker.session_key("cloud", cloud, "anthropic/opus"),
            "other-seat": worker.session_key("other", other, "anthropic/sonnet"),
            "local-a": worker.session_key("gpu", local_seat, "gpu-box/a"),
            "local-b": worker.session_key("gpu", local_seat, "gpu-box/b"),
        }
        self.assertEqual(keys["cloud"], keys["cloud-other-model"])
        self.assertEqual(len({keys["cloud"], keys["other-seat"], keys["local-a"], keys["local-b"]}), 4)
        self.assertEqual(keys["local-a"], worker.session_key("gpu", local_seat, "gpu-box/a"))
        self.assertTrue(all(key.replace("-", "").replace("_", "").replace(".", "").isalnum() for key in keys.values()))

    def test_a_foreign_omp_session_directory_is_never_looked_at(self):
        dirs = set()
        for harness, seat, model in (("cloud", {"kind": "omp"}, "m"), ("gpu", {"kind": "omp", "local": True, "profile": "p"}, "gpu-box/a"),
                                     ("gpu", {"kind": "omp", "local": True, "profile": "p"}, "gpu-box/b")):
            w = self.worker(seat, model=model)
            w.key = worker.session_key(harness, seat, model)
            dirs.add(worker.omp_seat(w, "hi", "")[0][worker.omp_seat(w, "hi", "")[0].index("--session-dir") + 1])
        self.assertEqual(len(dirs), 3)


class RouterStatsTest(unittest.TestCase):
    """Live mlx-router cluster usage statistics via probe (/stats.json, /router.json) or stats_url."""

    def setUp(self):
        self.server = ProbeServer()
        self.addCleanup(self.server.stop)

    @staticmethod
    def _stats_url(server, path="/stats.json"):
        return f"http://127.0.0.1:{server.server_address[1]}{path}"

    @staticmethod
    def _stats_payload(inflight=0, waiters=0, recovery_waiters=0, holding=False, down_draining=False,
                       groups=None, sessions=5, boxes=None, include_total=True, switcher=None):
        if groups is None:
            groups = {
                "A": {"inflight": inflight, "down": False, "state": "serving"},
            }
        cluster = {
            "enabled": True,
            "admission": {
                "holding": holding,
                "down_draining": down_draining,
                "waiters": waiters,
                "recovery_waiters": recovery_waiters,
            },
        }
        if boxes is not None:
            cluster["boxes"] = boxes
        if switcher is not None:
            cluster["switcher"] = switcher
        body = {"sessions": sessions, "groups": groups, "cluster": cluster}
        if include_total:
            body["total"] = {"inflight": inflight}
        return json.dumps(body).encode()

    @staticmethod
    def _fake_redis(used_by_seat=None):
        used = used_by_seat or {}
        members = {}
        presence = set()
        idx = 0
        for seat_name, count in used.items():
            for _ in range(count):
                idx += 1
                agent = f"other{idx}"
                members[store.k_member("r", agent)] = {"state": "working", "harness": seat_name}
                presence.add(store.k_presence("r", agent))

        class FakeRedis:
            def scan_iter(self, match=None, count=None):
                return list(members)

            def hgetall(self, key):
                return dict(members.get(key, {}))

            def exists(self, key):
                return int(key in presence)

        return FakeRedis()

    def _cfg(self, extra_seat="", extra_local=""):
        return load(
            "seats:\n"
            "  cloud: {kind: cmd}\n"
            f"  omp-studio: {{kind: omp, local: true, profile: studio, pool: studio, capacity: 4{extra_seat}}}\n"
            "models:\n"
            "  - {model: cloud-1, index: 55, seats: [cloud]}\n"
            "  - {model: studio/ds41, index: 48, seats: [omp-studio]}\n"
            "roles:\n"
            "  worker: {min: 48, max: 58}\n"
            + (extra_local + "\n" if extra_local else "")
        )

    def test_stats_url_and_probe_config_validation_redacts_userinfo(self):
        for bad, key in (
            ("seats:\n  cloud: {kind: claude, stats_url: 'http://127.0.0.1:11234/stats.json'}\n", "stats_url"),
            ("seats:\n  gpu: {kind: cmd, local: true, stats_url: 11234}\n", "stats_url"),
            ("seats:\n  gpu: {kind: cmd, local: true, stats_url: 'file:///etc/passwd'}\n", "stats_url"),
            ("seats:\n  gpu: {kind: cmd, local: true, probe: 'http://[::1/health'}\n", "probe"),
            ("seats:\n  gpu: {kind: cmd, local: true, stats_url: 'http://[::1/stats.json'}\n", "stats_url"),
        ):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as caught:
                load(bad)
            self.assertIn(key, str(caught.exception))

        for bad_url in (
            "http://alice:supersecret@[::1/health",
            "  http://alice:supersecret@[::1/health",
        ):
            with self.subTest(bad_url=bad_url), self.assertRaises(SystemExit) as caught:
                load(f"seats:\n  gpu: {{kind: cmd, local: true, probe: '{bad_url}'}}\n")
            self.assertNotIn("supersecret", str(caught.exception))
            self.assertNotIn("alice", str(caught.exception))

    def test_malformed_ipv6_url_is_contained_per_seat_in_local(self):
        self.assertFalse(local.is_router_stats_url("http://[::1/stats.json"))
        cfg = {
            "seats": {
                "bad": {"kind": "cmd", "local": True, "probe": "http://[::1/health"},
                "good": {"kind": "cmd", "local": True, "probe": self.server.url},
            },
            "models": [],
            "local": {"roles": [], "hours": [], "days": frozenset(), "below": None, "bonus": 0.0},
        }
        answers = local.probe_stats_all(cfg)
        self.assertFalse(answers["bad"][0])
        self.assertTrue(answers["good"][0])

    def test_unified_score_formula_matches_with_and_without_stats(self):
        cfg = self._cfg(extra_local="local: {roles: [worker], bonus: 100}")
        plain = local.seat_row(cfg, "omp-studio", 2, (True, ""))
        stats, _ = local.parse_router_stats(self._stats_payload(inflight=2, waiters=0))
        with_stats = local.seat_row(cfg, "omp-studio", 2, (True, ""), stats=stats)
        self.assertEqual(plain["score"], 150.0)
        self.assertEqual(with_stats["score"], 150.0)
        self.assertEqual(plain["score"], with_stats["score"])

    def test_huge_capacity_does_not_overflow(self):
        for size in (10**307, 10**309):
            with self.subTest(size=size):
                cfg = {
                    "seats": {"omp-studio": {"kind": "omp", "local": True, "pool": "studio", "capacity": size}},
                    "models": [],
                    "local": {"roles": ["worker"], "hours": [], "days": frozenset(), "below": None, "bonus": 0.0},
                }
                row = local.seat_row(cfg, "omp-studio", 0, (True, ""))
                self.assertEqual(row["score"], 100.0)
                half = local.seat_row(cfg, "omp-studio", size // 2, (True, ""))
                self.assertEqual(half["score"], 50.0)

    def test_idle_cluster_is_preferred_over_cloud_and_ignores_sticky_sessions(self):
        self.server.body = self._stats_payload(inflight=0, waiters=0, sessions=12)
        cfg = self._cfg(
            extra_seat=f", probe: '{self._stats_url(self.server)}'",
            extra_local="local: {roles: [worker], bonus: 50}",
        )
        answers = local.probe_stats_all(cfg)
        self.assertEqual(self.server.hits, 1)
        up, why, stats, note = answers["omp-studio"]
        self.assertTrue(up)
        self.assertEqual((why, note), ("", ""))
        self.assertEqual((stats["inflight"], stats["queued"]), (0, 0))
        row = local.seat_row(cfg, "omp-studio", 0, (up, why), stats=stats, stats_note=note)
        self.assertEqual(row["score"], 150.0)
        self.assertEqual(row["reason"], "")
        picked = thebees_config.choose(cfg, "worker", {"cloud": 60.0}, None, local_scores={"omp-studio": row["score"]})
        self.assertEqual(picked["harness"], "omp-studio")

    def test_busy_and_queued_cluster_is_deprioritized_and_routes_to_cloud(self):
        self.server.body = self._stats_payload(inflight=3, waiters=0)
        cfg = self._cfg(extra_seat=f", probe: '{self._stats_url(self.server)}'")
        up, why, stats, note = local.probe_stats_all(cfg)["omp-studio"]
        busy_row = local.seat_row(cfg, "omp-studio", 0, (up, why), stats=stats, stats_note=note)
        self.assertEqual(busy_row["score"], 25.0)
        self.assertIn("inflight 3", busy_row["reason"])
        self.assertEqual(
            thebees_config.choose(cfg, "worker", {"cloud": 40.0}, None, local_scores={"omp-studio": busy_row["score"]})["harness"],
            "cloud",
        )

        self.server.body = self._stats_payload(inflight=1, waiters=2, recovery_waiters=1)
        cfg_bonus = self._cfg(
            extra_seat=f", probe: '{self._stats_url(self.server)}'",
            extra_local="local: {roles: [worker], bonus: 100}",
        )
        up, why, stats, note = local.probe_stats_all(cfg_bonus)["omp-studio"]
        queued_row = local.seat_row(cfg_bonus, "omp-studio", 0, (up, why), stats=stats, stats_note=note)
        self.assertEqual(stats["queued"], 2)
        self.assertAlmostEqual(queued_row["score"], 25.0 / 3.0)
        self.assertIn("queued 2", queued_row["reason"])
        self.assertEqual(
            thebees_config.choose(cfg_bonus, "worker", {"cloud": 30.0}, None, local_scores={"omp-studio": queued_row["score"]})["harness"],
            "cloud",
        )

    def test_router_json_mirrored_followers_and_recovery_waiters_not_double_counted(self):
        payload = self._stats_payload(
            include_total=False,
            waiters=2,
            recovery_waiters=2,
            groups={
                "P12": {"inflight": 2, "down": False, "drained": False},
                "P34": {"inflight": 2, "down": False, "drained": False},
                "A": {"inflight": 1, "down": False, "drained": False},
            },
            switcher={"formed": [{"leader": "P12", "members": ["P12", "P34"]}]},
        )
        stats, note = local.parse_router_stats(payload)
        self.assertEqual(note, "")
        self.assertEqual(stats["inflight"], 3)
        self.assertEqual(stats["queued"], 2)

        skewed, _ = local.parse_router_stats(self._stats_payload(waiters=1, recovery_waiters=3))
        self.assertEqual(skewed["queued"], 3)

        tp4 = json.dumps({
            "groups": {
                "S1": {"inflight": 2, "down": False, "drained": False},
                "S2": {"inflight": 2, "down": False, "drained": False},
            },
            "layout": {"mode": "tp4", "N": 2},
            "cluster": {"mode": "tp4", "leader": "S1"},
        }).encode()
        tp4_stats, tp4_note = local.parse_router_stats(tp4)
        self.assertEqual(tp4_note, "")
        self.assertEqual(tp4_stats["inflight"], 2)

    def test_switcher_disabled_ignores_inactive_box_poll_flags(self):
        cfg = self._cfg()
        for include_total in (True, False):
            with self.subTest(include_total=include_total):
                payload = self._stats_payload(
                    include_total=include_total,
                    groups={"A": {"inflight": 0, "down": False, "state": "serving"}},
                    boxes={"studio1": {"poll_ok": False, "admitting": None, "quarantined": None}},
                    switcher={"enabled": False},
                )
                stats, note = local.parse_router_stats(payload)
                self.assertEqual(note, "")
                self.assertIsNone(stats["total_boxes"])
                self.assertIsNone(stats["healthy_boxes"])
                row = local.seat_row(cfg, "omp-studio", 0, (True, ""), stats=stats)
                self.assertTrue(row["up"])
                self.assertEqual(row["score"], 100.0)

    def test_saturated_holding_draining_and_unhealthy_cluster_excludes_local_seat(self):
        cfg = self._cfg(extra_local="local: {roles: [worker], bonus: 100}")
        sat, _ = local.parse_router_stats(self._stats_payload(inflight=3, waiters=1))
        row = local.seat_row(cfg, "omp-studio", 0, (True, ""), stats=sat)
        self.assertIsNone(row["score"])
        self.assertIn("cluster busy (4/4)", row["reason"])
        self.assertEqual(
            thebees_config.choose(cfg, "worker", {"cloud": 10.0}, None, local_scores=local.scores_of([row]))["harness"],
            "cloud",
        )

        total_only_sat, _ = local.parse_router_stats(json.dumps({"total": {"inflight": 4}}).encode())
        total_row = local.seat_row(cfg, "omp-studio", 0, (True, ""), stats=total_only_sat)
        self.assertIsNone(total_row["score"])
        self.assertIn("cluster busy (4/4)", total_row["reason"])

        hold, _ = local.parse_router_stats(self._stats_payload(holding=True))
        hold_row = local.seat_row(cfg, "omp-studio", 0, (True, ""), stats=hold)
        self.assertIsNone(hold_row["score"])
        self.assertIn("cluster holding", hold_row["reason"])

        drain, _ = local.parse_router_stats(self._stats_payload(down_draining=True))
        drain_row = local.seat_row(cfg, "omp-studio", 0, (True, ""), stats=drain)
        self.assertIsNone(drain_row["score"])
        self.assertIn("cluster draining", drain_row["reason"])

        no_srv, _ = local.parse_router_stats(
            self._stats_payload(groups={"A": {"inflight": 0, "down": True, "state": "down"}}),
        )
        down_row = local.seat_row(cfg, "omp-studio", 0, (True, ""), stats=no_srv)
        self.assertFalse(down_row["up"])
        self.assertIsNone(down_row["score"])
        self.assertIn("no serving groups", down_row["reason"])

        drained_only, _ = local.parse_router_stats(
            self._stats_payload(include_total=False, groups={"A": {"inflight": 0, "down": False, "drained": True}}),
        )
        drained_row = local.seat_row(cfg, "omp-studio", 0, (True, ""), stats=drained_only)
        self.assertFalse(drained_row["up"])
        self.assertIsNone(drained_row["score"])
        self.assertIn("no serving groups", drained_row["reason"])

        contradictory, _ = local.parse_router_stats(
            self._stats_payload(groups={"A": {"inflight": 0, "state": "serving", "down": True, "drained": True}}),
        )
        self.assertEqual(contradictory["serving_groups"], 0)

        for flag_name, box_entry in (
            ("poll_ok", {"poll_ok": False, "admitting": True, "quarantined": False}),
            ("admitting", {"poll_ok": True, "admitting": False, "quarantined": False}),
            ("quarantined", {"poll_ok": True, "admitting": True, "quarantined": True}),
        ):
            with self.subTest(flag=flag_name):
                unhealthy_box, _ = local.parse_router_stats(
                    self._stats_payload(
                        groups={"A": {"inflight": 0, "down": False, "state": "serving"}},
                        boxes={"s1": box_entry},
                        switcher={"enabled": True},
                    ),
                )
                box_row = local.seat_row(cfg, "omp-studio", 0, (True, ""), stats=unhealthy_box)
                self.assertFalse(box_row["up"])
                self.assertIsNone(box_row["score"])
                self.assertIn("no healthy boxes", box_row["reason"])

        half, _ = local.parse_router_stats(
            self._stats_payload(groups={
                "A": {"inflight": 0, "down": False, "state": "serving"},
                "B": {"inflight": 0, "down": True, "state": "down"},
            }),
        )
        half_row = local.seat_row(cfg, "omp-studio", 0, (True, ""), stats=half)
        self.assertTrue(half_row["up"])
        self.assertEqual(half_row["score"], 100.0)
        self.assertIn("1/2 groups serving", half_row["reason"])

    def test_unreachable_timeout_and_redirect_fail_soft(self):
        cfg_down = self._cfg(extra_seat=f", probe: '{closed_port_url()}'")
        up, why, stats, note = local.probe_stats_all(cfg_down)["omp-studio"]
        self.assertFalse(up)
        self.assertIsNone(stats)
        row = local.seat_row(cfg_down, "omp-studio", 0, (up, why), stats=stats, stats_note=note)
        self.assertIsNone(row["score"])
        self.assertEqual(
            thebees_config.choose(cfg_down, "worker", {"cloud": 15.0}, None, local_scores=local.scores_of([row]))["harness"],
            "cloud",
        )

        self.server.delay = 0.5
        cfg_slow = self._cfg(extra_seat=f", probe: '{self._stats_url(self.server)}', probe_timeout: 0.1")
        started = time.monotonic()
        up, why, stats, _ = local.probe_stats_all(cfg_slow)["omp-studio"]
        self.assertLess(time.monotonic() - started, 0.4)
        self.assertFalse(up)
        self.assertIn("0.1s", why)
        self.assertIsNone(stats)
        self.server.delay = 0.0

        self.server.status = 302
        self.server.location = "http://127.0.0.1:9/evil"
        cfg_redir = self._cfg(extra_seat=f", probe: '{self._stats_url(self.server)}'")
        up, why, stats, _ = local.probe_stats_all(cfg_redir)["omp-studio"]
        self.assertFalse(up)
        self.assertEqual(why, "HTTP 302")
        self.assertIsNone(stats)
        self.server.status = 200
        self.server.location = None

        health_server = ProbeServer(body=b'{"status":"ok"}')
        self.addCleanup(health_server.stop)
        cfg_sep = self._cfg(
            extra_seat=f", probe: '{health_server.url}', stats_url: '{closed_port_url()}', probe_timeout: 0.2",
        )
        up, why, stats, note = local.probe_stats_all(cfg_sep)["omp-studio"]
        self.assertTrue(up)
        self.assertIsNone(stats)
        self.assertIn("stats unavailable", note)
        row = local.seat_row(cfg_sep, "omp-studio", 0, (up, why), stats=stats, stats_note=note)
        self.assertEqual(row["score"], 100.0)
        self.assertIn("stats unavailable", row["reason"])

        cfg_stats_only = self._cfg(extra_seat=f", stats_url: '{closed_port_url()}', probe_timeout: 0.2")
        up, why, stats, note = local.probe_stats_all(cfg_stats_only)["omp-studio"]
        self.assertTrue(up)
        self.assertIsNone(stats)
        self.assertIn("stats unavailable", note)
        self.assertEqual(local.seat_row(cfg_stats_only, "omp-studio", 0, (up, why), stats=stats, stats_note=note)["score"], 100.0)

    def test_streaming_2xx_plain_health_stays_up(self):
        release = threading.Event()
        self.addCleanup(release.set)

        class StreamHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                try:
                    self.wfile.write(b"ok")
                    self.wfile.flush()
                    release.wait(5)
                except OSError:
                    pass

            def log_message(self, *_args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StreamHandler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}/health"
        self.assertEqual(local.probe(url, timeout=0.3), (True, ""))

    def test_malformed_nested_oversized_and_huge_int_payloads_handled_safely(self):
        bad_payloads = (
            b"{not json",
            b"[]",
            b'{"groups": ["bad"]}',
            b'{"groups": {"A": "bad"}}',
            b'{"groups": {"A": {"inflight": -1, "state": "serving"}}}',
            b'{"groups": {"A": {"inflight": true, "state": "serving"}}}',
            b'{"groups": {"A": {"inflight": 0, "state": "serving", "down": "yes"}}}',
            b'{"total": {"inflight": "lots"}}',
            b'{"cluster": {"admission": {"waiters": -2}}}',
            b'{"cluster": {"admission": "broken"}}',
            b'{"cluster": {"admission": {"holding": "yes"}}}',
            b'{"cluster": {"boxes": []}}',
            b'{"cluster": {"boxes": {"s1": {"quarantined": 1}}}}',
            b'{"groups": {}, "cluster": {"switcher": {"formed": "bad"}}}',
            b'{"groups": {}, "cluster": {"switcher": {"formed": [1]}}}',
            b"[" * 2500 + b"]" * 2500,
        )
        for body in bad_payloads:
            with self.subTest(body=body[:48]):
                self.assertEqual(local.parse_router_stats(body), (None, "malformed stats"))

        huge_int = "9" * 4299
        huge_groups = ",".join(f'"g{i}":{{"inflight":{huge_int},"state":"serving"}}' for i in range(12))
        huge_payload = f'{{"groups":{{{huge_groups}}}}}'.encode()
        stats, note = local.parse_router_stats(huge_payload)
        self.assertEqual(note, "")
        self.assertEqual(stats["inflight"], local.MAX_COUNTER)
        row = local.seat_row(self._cfg(), "omp-studio", 0, (True, ""), stats=stats)
        self.assertIsNone(row["score"])
        self.assertIn(f"cluster busy ({local.MAX_COUNTER}/4)", row["reason"])

        self.server.body = b"x" * (local.STATS_MAX_BYTES + 10)
        cfg_big = self._cfg(extra_seat=f", probe: '{self._stats_url(self.server)}'")
        up, _, stats, note = local.probe_stats_all(cfg_big)["omp-studio"]
        self.assertTrue(up)
        self.assertIsNone(stats)
        self.assertEqual(note, "stats too large")

        self.server.body = b"{truncated"
        up, why, stats, note = local.probe_stats_all(cfg_big)["omp-studio"]
        self.assertTrue(up)
        self.assertIsNone(stats)
        self.assertEqual(note, "malformed stats")
        row = local.seat_row(cfg_big, "omp-studio", 0, (up, why), stats=stats, stats_note=note)
        self.assertEqual(row["score"], 100.0)
        self.assertIn("malformed stats", row["reason"])

        health_unrelated = ProbeServer(body=b'{"status":"ok","groups":{"sync":{"state":"ready"}}}')
        self.addCleanup(health_unrelated.stop)
        cfg_rel = self._cfg(extra_seat=f", probe: '{health_unrelated.url}'")
        up, why, stats, note = local.probe_stats_all(cfg_rel)["omp-studio"]
        self.assertEqual((up, why, stats, note), (True, "", None, ""))

    def test_spawn_pick_auto_honors_separate_stats_url_and_full_pool(self):
        health_server = ProbeServer(body=b'{"status":"ok"}')
        self.addCleanup(health_server.stop)
        self.server.body = self._stats_payload(holding=True)
        cfg = self._cfg(
            extra_seat=f", probe: '{health_server.url}', stats_url: '{self._stats_url(self.server)}'",
            extra_local="local: {roles: [worker], bonus: 100}",
        )
        args = types.SimpleNamespace(
            room="r", agent="w1", harness=None, model=None, effort=None,
            role="worker", track=None, lens_needs_tools=False, lens_label="",
        )
        rows = local.status(self._fake_redis(), cfg)
        self.assertEqual(self.server.hits, 1)
        self.assertEqual(rows[0]["cluster"]["holding"], True)
        self.assertIsNone(rows[0]["score"])
        self.assertEqual(
            spawn.pick_auto(cfg, args, self._fake_redis(), datetime(2026, 12, 10, 12, 0), None, {"cloud": 20.0})["harness"],
            "cloud",
        )

        self.server.body = self._stats_payload(inflight=0, waiters=0)
        full_rows = local.status(self._fake_redis({"omp-studio": 4}), cfg)
        self.assertIsNone(full_rows[0]["score"])
        self.assertIn("pool studio full (4/4)", full_rows[0]["reason"])
        self.assertEqual(
            spawn.pick_auto(cfg, args, self._fake_redis({"omp-studio": 4}), datetime(2026, 12, 10, 12, 0), None, {"cloud": 20.0})["harness"],
            "cloud",
        )

    def test_headroom_read_local_exposes_cluster_stats_and_table_detail(self):
        stats, _ = local.parse_router_stats(self._stats_payload(inflight=2, waiters=1))
        row = local.seat_row(self._cfg(), "omp-studio", 0, (True, ""), stats=stats)
        reading = {"kind": "omp", **headroom.read_local(row)}
        self.assertEqual(reading["cluster"], stats)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            headroom.print_table({"omp-studio": reading})
        output = buf.getvalue()
        self.assertIn("inflight 2, queued 1", output)
        self.assertIn("0/4 slots used", output)

    def test_probe_equals_stats_url_is_fetched_once(self):
        self.server.body = self._stats_payload(inflight=1, waiters=0)
        url = self._stats_url(self.server, path="/router.json")
        cfg = self._cfg(extra_seat=f", probe: '{url}', stats_url: '{url}'")
        up, _, stats, _ = local.probe_stats_all(cfg)["omp-studio"]
        self.assertEqual(self.server.hits, 1)
        self.assertTrue(up)
        self.assertEqual(stats["inflight"], 1)

    def test_load_5m_scales_local_bonus_and_score_and_spills_to_cloud(self):
        base = json.loads(self._stats_payload(inflight=0, waiters=0))
        base["load_5m"] = {
            "window_s": 300,
            "os_load_5m": 8.0,
            "os_load_5m_per_core": 0.25,
            "gpu_5m_pct": 50.0,
            "cpu_5m_pct": 20.0,
            "load_ratio": 0.5,
        }
        stats, note = local.parse_router_stats(json.dumps(base).encode())
        self.assertEqual(note, "")
        self.assertEqual(stats["load_5m_ratio"], 0.5)

        cfg = self._cfg(extra_local="local: {roles: [worker], bonus: 20}")
        # At 50% 5m load and idle slots: (20 + 100) * 0.5 = 60.0 -> cloud at 65.0 wins
        row = local.seat_row(cfg, "omp-studio", 0, (True, ""), stats=stats)
        self.assertAlmostEqual(row["score"], 60.0)
        self.assertIn("5m load 50%", row["reason"])
        self.assertEqual(
            thebees_config.choose(cfg, "worker", {"cloud": 65.0}, None, local_scores={"omp-studio": row["score"]})["harness"],
            "cloud",
        )

        # At >=100% 5m load: score drops to 0.0 (still usable if cloud is negative, never ahead of positive cloud)
        pinned = dict(stats, load_5m_ratio=1.25)
        row_pinned = local.seat_row(cfg, "omp-studio", 0, (True, ""), stats=pinned)
        self.assertEqual(row_pinned["score"], 0.0)
        self.assertIn("5m load 125%", row_pinned["reason"])

        # Fallback derivation when load_ratio is omitted (max(os_load_5m_per_core, gpu_5m_pct/100))
        derived_body = json.loads(self._stats_payload(inflight=0, waiters=0))
        derived_body["load_5m"] = {"os_load_5m_per_core": 0.3, "gpu_5m_pct": 60.0}
        derived, note = local.parse_router_stats(json.dumps(derived_body).encode())
        self.assertEqual(note, "")
        self.assertAlmostEqual(derived["load_5m_ratio"], 0.6)

        # OS load winning over lower GPU% routes to cloud instead of local
        os_wins_body = json.loads(self._stats_payload(inflight=0, waiters=0))
        os_wins_body["load_5m"] = {"os_load_5m_per_core": 0.9, "gpu_5m_pct": 10.0}
        os_wins, note = local.parse_router_stats(json.dumps(os_wins_body).encode())
        self.assertEqual(note, "")
        self.assertAlmostEqual(os_wins["load_5m_ratio"], 0.9)
        row_os_wins = local.seat_row(self._cfg(), "omp-studio", 0, (True, ""), stats=os_wins)
        self.assertAlmostEqual(row_os_wins["score"], 10.0)
        self.assertEqual(
            thebees_config.choose(self._cfg(), "worker", {"cloud": 65.0}, None, local_scores={"omp-studio": row_os_wins["score"]})["harness"],
            "cloud",
        )

        # CPU fallback when neither os_load_5m_per_core nor gpu_5m_pct is present
        cpu_body = json.loads(self._stats_payload(inflight=0, waiters=0))
        cpu_body["load_5m"] = {"cpu_5m_pct": 40.0}
        cpu_only, note = local.parse_router_stats(json.dumps(cpu_body).encode())
        self.assertEqual(note, "")
        self.assertAlmostEqual(cpu_only["load_5m_ratio"], 0.4)

        # Malformed optional load_5m keeps validated admission/holding state and returns a note
        for bad_load in ("bad", {"load_ratio": -0.1}, {"gpu_5m_pct": True}, {"gpu_5m_pct": -1}):
            bad_body = json.loads(self._stats_payload(inflight=0, waiters=0, holding=True))
            bad_body["load_5m"] = bad_load
            parsed, note = local.parse_router_stats(json.dumps(bad_body).encode())
            self.assertEqual(note, "malformed load_5m")
            self.assertIsNotNone(parsed)
            self.assertTrue(parsed["holding"])
            self.assertIsNone(parsed["load_5m_ratio"])
            row_held = local.seat_row(self._cfg(), "omp-studio", 0, (True, ""), stats=parsed, stats_note=note)
            self.assertIsNone(row_held["score"])
            self.assertIn("cluster holding", row_held["reason"])
            self.assertIn("malformed load_5m", row_held["reason"])

    def test_stats_key_command_validation_and_bearer_auth(self):
        for bad, key in (
            ("seats:\n  cloud: {kind: claude, stats_key_command: [echo, secret]}\n", "stats_key_command"),
            ("seats:\n  gpu: {kind: cmd, local: true, stats_key_command: 'echo secret'}\n", "stats_key_command"),
            ("seats:\n  gpu: {kind: cmd, local: true, stats_key_command: []}\n", "stats_key_command"),
            ("seats:\n  gpu: {kind: cmd, local: true, stats_key_command: [echo, '--', secret]}\n", "stats_key_command"),
        ):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as caught:
                load(bad)
            self.assertIn(key, str(caught.exception))

        seen_auth = []
        payload = json.loads(self._stats_payload(inflight=1, waiters=0))
        payload["load_5m"] = {"load_ratio": 0.25}
        payload_bytes = json.dumps(payload).encode()

        class AuthHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                auth = self.headers.get("Authorization")
                seen_auth.append(auth)
                if auth != "Bearer top-secret-token":
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"error":"unauthorized"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload_bytes)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), AuthHandler)
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))

        health_server = ProbeServer(body=b'{"status":"ok"}')
        self.addCleanup(health_server.stop)
        stats_url = f"http://127.0.0.1:{srv.server_address[1]}/stats.json"

        cfg = self._cfg(
            extra_seat=(
                f", probe: '{health_server.url}', stats_url: '{stats_url}'"
                f", stats_key_command: ['python3', '-c', 'print(\"top-secret-token\")']"
            ),
        )
        up, why, stats, note = local.probe_stats_all(cfg)["omp-studio"]
        self.assertTrue(up)
        self.assertEqual((why, note), ("", ""))
        self.assertEqual(stats["inflight"], 1)
        self.assertEqual(stats["load_5m_ratio"], 0.25)
        self.assertEqual(seen_auth, ["Bearer top-secret-token"])

        # Key command returning bad token (e.g. header injection newline) fails soft without leaking token
        bad_cfg = self._cfg(
            extra_seat=(
                f", probe: '{health_server.url}', stats_url: '{stats_url}'"
                f", stats_key_command: ['python3', '-c', 'print(\"tok\\nX-Evil: 1\")']"
            ),
        )
        up, why, stats, note = local.probe_stats_all(bad_cfg)["omp-studio"]
        self.assertTrue(up)
        self.assertIsNone(stats)
        self.assertIn("stats_key_command", note)
        self.assertNotIn("X-Evil", note)

        # probe_all (used by `thebees doctor`) still authenticates a stats-path probe URL
        # AND preserves probe==stats_url equality for custom alias paths like /metrics
        alias_url = f"http://127.0.0.1:{srv.server_address[1]}/metrics"
        for probe_extra in (
            f", probe: '{stats_url}', stats_key_command: ['python3', '-c', 'print(\"top-secret-token\")']",
            f", probe: '{alias_url}', stats_url: '{alias_url}', stats_key_command: ['python3', '-c', 'print(\"top-secret-token\")']",
        ):
            probe_only_cfg = self._cfg(extra_seat=probe_extra)
            self.assertEqual(local.probe_all(probe_only_cfg)["omp-studio"], (True, ""))

        # Probe-only stats seat surfaces key_err when key command fails and probe returns 401
        probe_bad_key_cfg = self._cfg(
            extra_seat=f", probe: '{stats_url}', stats_key_command: ['python3', '-c', 'import sys; sys.exit(1)']",
        )
        up, why, stats, note = local.probe_stats_all(probe_bad_key_cfg)["omp-studio"]
        self.assertFalse(up)
        self.assertIn("HTTP 401", why)
        self.assertIn("stats_key_command", why)

        # Non-UTF8 output or embedded NUL in argv fails soft instead of raising
        token, err = local.run_stats_key_command(["python3", "-c", "import sys; sys.stdout.buffer.write(b'\\xff\\xfe')"])
        self.assertIsNone(token)
        self.assertIn("stats_key_command", err)
        token_nul, err_nul = local.run_stats_key_command(["echo", "bad\x00arg"])
        self.assertIsNone(token_nul)
        self.assertIn("ValueError", err_nul)

        # Key command timeout kills grandchild processes cleanly (process-group isolation)
        with tempfile.TemporaryDirectory() as tmpdir:
            marker = os.path.join(tmpdir, "grandchild.ran")
            spawn_script = (
                "import subprocess, sys, time; "
                "subprocess.Popen([sys.executable, '-c', "
                "'import sys, time; time.sleep(0.35); open(sys.argv[1], \"w\").write(\"x\")', sys.argv[1]]); "
                "time.sleep(2)"
            )
            tok, err_to = local.run_stats_key_command(["python3", "-c", spawn_script, marker], timeout=0.15)
            self.assertIsNone(tok)
            self.assertIn("TimeoutExpired", err_to)
            time.sleep(0.45)
            self.assertFalse(os.path.exists(marker), "timed-out key command grandchild must be killed")

    def test_probe_stats_all_shares_deadline_and_does_not_block_unrelated_probes(self):
        hit_times = {}
        payload_bytes = self._stats_payload(inflight=0, waiters=0)

        class TimedHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                hit_times[self.path] = time.monotonic()
                if self.path == "/stats.json":
                    time.sleep(0.28)
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(payload_bytes)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TimedHandler)
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        base_url = f"http://127.0.0.1:{srv.server_address[1]}"

        cfg = load(
            "seats:\n"
            f"  fast: {{kind: cmd, local: true, probe: '{base_url}/health', probe_timeout: 0.4}}\n"
            f"  slow: {{kind: cmd, local: true, probe: '{base_url}/health', stats_url: '{base_url}/stats.json', "
            "probe_timeout: 0.4, stats_key_command: ['python3', '-c', 'import time; time.sleep(0.28); print(\"tok\")']}\n"
            "models: []\n"
            "roles: {}\n"
        )
        t0 = time.monotonic()
        res = local.probe_stats_all(cfg)
        self.assertTrue(res["fast"][0])
        self.assertIn("/health", hit_times)
        # Independent /health probe must reach the server immediately, not wait 0.28s for slow's key helper.
        self.assertLess(hit_times["/health"] - t0, 0.20)
        # slow's 0.28s key helper + 0.28s HTTP stats exceeds its shared 0.4s probe_timeout -> fails soft on timeout.
        self.assertTrue(res["slow"][0])
        self.assertIsNone(res["slow"][2])
        self.assertIn("timed out", res["slow"][3])

    def test_stuck_key_helper_never_starves_other_auth_seats_and_shared_key_fetches_run_concurrently(self):
        held_payload = self._stats_payload(holding=True)

        class MultiAuthHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if self.headers.get("Authorization") != "Bearer tok":
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path.startswith("/slow-"):
                    time.sleep(0.18)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(held_payload)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MultiAuthHandler)
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        base_url = f"http://127.0.0.1:{srv.server_address[1]}"

        # 1. A stuck key helper on one seat must NOT consume the deadline of another authenticated seat
        cfg_isolated = load(
            "seats:\n"
            f"  healthy: {{kind: cmd, local: true, probe: '{base_url}/stats.json', probe_timeout: 0.35, "
            "stats_key_command: ['python3', '-c', 'print(\"tok\")']}\n"
            f"  stuck: {{kind: cmd, local: true, probe: '{base_url}/router.json', probe_timeout: 0.55, "
            "stats_key_command: ['python3', '-c', 'import time; time.sleep(2); print(\"tok\")']}\n"
            "models: []\n"
            "roles: {}\n"
        )
        res = local.probe_stats_all(cfg_isolated)
        self.assertTrue(res["healthy"][0])
        self.assertTrue(res["healthy"][2]["holding"])
        self.assertFalse(res["stuck"][0])
        self.assertEqual(local.probe_all(cfg_isolated)["healthy"], (True, ""))

        # 2. Four distinct stats URLs sharing one key helper run concurrently, not serialized
        cfg_parallel = load(
            "seats:\n"
            + "".join(
                f"  s{i}: {{kind: cmd, local: true, stats_url: '{base_url}/slow-{i}/stats.json', probe_timeout: 0.45, "
                "stats_key_command: ['python3', '-c', 'print(\"tok\")']}\n"
                for i in range(4)
            )
            + "models: []\nroles: {}\n"
        )
        t0 = time.monotonic()
        res_par = local.probe_stats_all(cfg_parallel)
        elapsed = time.monotonic() - t0
        for i in range(4):
            self.assertTrue(res_par[f"s{i}"][0])
            self.assertIsNotNone(res_par[f"s{i}"][2])
        self.assertLess(elapsed, 0.55, "4 stats URLs sharing a key helper must run concurrently")

        # 3. Two seats sharing one stats URL (one via probe, one via stats_url) issue ONE GET and both honor holding
        self.server.hits = 0
        self.server.body = held_payload
        shared_url = self._stats_url(self.server)
        cfg_mixed = load(
            "seats:\n"
            f"  gpu0: {{kind: cmd, local: true, pool: studio, capacity: 4, probe: '{shared_url}'}}\n"
            f"  gpu1: {{kind: cmd, local: true, pool: studio, capacity: 4, stats_url: '{shared_url}'}}\n"
            "models: []\nroles: {}\n"
        )
        res_mixed = local.probe_stats_all(cfg_mixed)
        self.assertEqual(self.server.hits, 1)
        for sname in ("gpu0", "gpu1"):
            up, why, stats, note = res_mixed[sname]
            self.assertTrue(stats["holding"])
            self.assertIsNone(local.seat_row(cfg_mixed, sname, 0, (up, why), stats=stats, stats_note=note)["score"])


if __name__ == "__main__":
    unittest.main()
