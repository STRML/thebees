"""Seat choice by intelligence band and quota headroom, seat JSON output parsing, and agy workspace snapshots."""
import contextlib
import datetime
import functools
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import tracemalloc
import types
import unittest
from unittest import mock

import fakeredis
import redis

from thebees import config as thebees_config
from thebees import spawn, store, worker

CFG = {
    "seats": {
        "claude": {"kind": "claude"},
        "claude-b": {"kind": "claude"},
        "codex": {"kind": "codex"},
        "agy": {"kind": "agy"},
    },
    "models": [
        {"model": "opus", "index": 59, "seats": ["claude", "claude-b"]},
        {"model": "sonnet", "index": 55, "seats": ["claude", "claude-b"]},
        {"model": "sol", "index": 57, "seats": ["codex"], "effort": "high"},
        {"model": "neon", "index": 61, "seats": ["agy"]},
        {"model": "haiku", "index": 36, "seats": ["claude"]},
    ],
    "roles": {"worker": {"min": 54, "max": 58}, "verifier": {"min": 57, "max": 62, "writes": False}},
    "unknown_score": 0.0,
    "local": {"roles": [], "hours": [], "days": frozenset(), "below": None},
}
NO_MODE = types.SimpleNamespace(hget=lambda *_: None)


class ChooseTest(unittest.TestCase):
    def test_most_headroom_wins_inside_the_band(self):
        seat = thebees_config.choose(CFG, "worker", {"claude": -10, "claude-b": 16, "codex": 3})
        self.assertEqual(seat, {"harness": "claude-b", "model": "sonnet", "effort": None})

    def test_band_excludes_models_outside_it(self):
        seat = thebees_config.choose(CFG, "worker", {"claude": 50, "claude-b": -50, "codex": -50})
        self.assertEqual(seat["model"], "sonnet")

    def test_throttled_seat_is_skipped(self):
        seat = thebees_config.choose(CFG, "worker", {"claude": "throttled", "claude-b": "throttled", "codex": -20})
        self.assertEqual(seat, {"harness": "codex", "model": "sol", "effort": "high"})

    def test_read_only_seat_never_takes_a_writing_role(self):
        seat = thebees_config.choose(CFG, "worker", {"agy": 99, "claude": -1, "claude-b": -2, "codex": -3})
        self.assertNotEqual(seat["harness"], "agy")

    def test_read_only_role_may_use_agy_with_unknown_quota(self):
        seat = thebees_config.choose(CFG, "verifier", {"claude": -5, "claude-b": -5, "codex": -5, "agy": None})
        self.assertEqual(seat, {"harness": "agy", "model": "neon", "effort": None})

    def test_a_seat_with_no_score_competes_at_unknown_score(self):
        scores = {"claude": -5, "claude-b": -5, "codex": -5, "agy": None}
        self.assertEqual(thebees_config.choose(dict(CFG, unknown_score=-20), "verifier", scores)["harness"], "claude")
        scores["claude"] = 7
        self.assertEqual(thebees_config.choose(CFG, "verifier", scores)["harness"], "claude")
        self.assertEqual(thebees_config.choose(dict(CFG, unknown_score=500.0), "verifier", scores)["harness"], "agy")

    def test_a_failed_meter_is_the_only_tier_below_a_scored_seat_and_never_a_number(self):
        scores = {"claude": -50, "claude-b": "throttled", "codex": "failed", "agy": None}
        self.assertEqual(thebees_config.choose(CFG, "verifier", scores)["harness"], "agy")
        scores["agy"] = "throttled"
        self.assertEqual(thebees_config.choose(CFG, "verifier", scores)["harness"], "claude")
        scores["claude"] = "throttled"
        self.assertEqual(thebees_config.choose(CFG, "verifier", scores)["harness"], "codex")
        cfg = dict(CFG, unknown_score=500.0)
        self.assertEqual(thebees_config.choose(cfg, "verifier", {"claude": "throttled", "claude-b": "throttled", "codex": "failed", "agy": -90})["harness"], "agy")

    def test_the_spread_penalty_cannot_lift_a_failed_seat_over_a_seat_with_a_score(self):
        cfg = dict(CFG, spread_penalty=10)
        scores = {"claude": 5, "claude-b": "throttled", "codex": "failed"}
        load = {"claude": 50}
        self.assertEqual(thebees_config.choose(cfg, "worker", scores, load)["harness"], "claude")

    def test_a_failed_seat_is_still_eligible_when_it_is_the_only_one(self):
        scores = {"claude": "throttled", "claude-b": "throttled", "codex": "failed"}
        self.assertEqual(thebees_config.choose(CFG, "worker", scores)["harness"], "codex")

    def test_tie_goes_to_the_smarter_model(self):
        seat = thebees_config.choose(CFG, "verifier", {"claude": 0, "claude-b": -9, "codex": 0, "agy": "throttled"})
        self.assertEqual(seat["model"], "opus")

    def test_no_candidate_is_a_clear_error(self):
        with self.assertRaises(SystemExit) as caught:
            thebees_config.choose(CFG, "worker", {k: "throttled" for k in ("claude", "claude-b", "codex")})
        self.assertIn("54-58", str(caught.exception))

    def test_unknown_role_is_a_clear_error(self):
        with self.assertRaises(SystemExit) as caught:
            thebees_config.choose(CFG, "monitor", {})
        self.assertIn("roles.monitor", str(caught.exception))


class ScoreValidatorTest(unittest.TestCase):
    BAD = (float("nan"), float("inf"), float("-inf"), True, False, "error", "Throttled", "", [1], {"a": 1}, b"1")

    def test_a_score_is_a_finite_number_throttled_failed_or_null_and_never_a_boolean(self):
        for value in (0, -5, 3.5, 1e300, None, "throttled", "failed"):
            with self.subTest(value=value):
                self.assertTrue(thebees_config.valid_score(value))
        for value in self.BAD:
            with self.subTest(value=value):
                self.assertFalse(thebees_config.valid_score(value))

    def test_an_invalid_score_ranks_as_a_failed_meter_and_never_raises(self):
        for value in self.BAD:
            with self.subTest(value=value):
                self.assertEqual(thebees_config.seat_rank(CFG, {"claude": value}, "claude")[0], thebees_config.FAILED)

    def test_clean_scores_turns_each_invalid_score_into_failed_with_one_stderr_line_naming_the_seat(self):
        scores = {"claude": float("nan"), "codex": 50.0, "agy": True, "claude-b": "throttled", "x": None}
        lines = []
        cleaned = thebees_config.clean_scores(scores, lines.append)
        self.assertEqual(cleaned, {"claude": "failed", "codex": 50.0, "agy": "failed", "claude-b": "throttled", "x": None})
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].count("claude") >= 1 and "agy" in lines[1])

    def test_a_nan_or_infinite_score_cannot_win_a_pick(self):
        for value in (float("nan"), float("inf")):
            with self.subTest(value=value):
                scores = thebees_config.clean_scores({"claude": value, "claude-b": "throttled", "codex": 50.0}, lambda _: None)
                self.assertEqual(thebees_config.choose(CFG, "worker", scores)["harness"], "codex")


class PickerOutputTest(unittest.TestCase):
    def run_picker(self, text):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "picker.py")
        with open(path, "w") as f:
            f.write("import sys\nsys.stdout.write(%r)\n" % text)
        cfg = {"picker": [sys.executable, path], "headroom": None}
        stderr = []
        with mock.patch.object(sys, "stderr") as err:
            err.write = stderr.append
            try:
                return spawn.headroom(cfg, "worker"), "".join(stderr)
            except SystemExit as exc:
                return exc, "".join(stderr)

    def test_scores_from_the_picker_are_validated_like_every_other_score(self):
        scores, err = self.run_picker('{"claude": NaN, "codex": 50.0, "agy": true, "claude-b": "throttled", "x": null}\n')
        self.assertEqual(scores, {"claude": "failed", "codex": 50.0, "agy": "failed", "claude-b": "throttled", "x": None})
        self.assertEqual(err.count("\n"), 2)
        self.assertIn("claude", err)
        self.assertIn("agy", err)

    def test_anything_but_a_json_object_is_a_failed_picker(self):
        for text in ("null\n", "[1, 2]\n", "5\n", '"x"\n', "true\n", "", "\n", "not json\n", "{broken\n"):
            with self.subTest(text=text):
                result, _ = self.run_picker(text)
                self.assertIsInstance(result, SystemExit)
                self.assertIn("picker", str(result))

    def test_a_picker_that_exits_nonzero_is_still_a_failed_picker(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "picker.py")
        with open(path, "w") as f:
            f.write("import sys\nsys.exit(3)\n")
        with self.assertRaises(SystemExit) as caught:
            spawn.headroom({"picker": [sys.executable, path], "headroom": None}, "worker")
        self.assertIn("picker", str(caught.exception))


class NewestModelTest(unittest.TestCase):
    CATALOG = [
        {"slug": "gpt-6.2-sol"}, {"slug": "gpt-6.10-sol"}, {"slug": "gpt-6-sol"}, {"slug": "gpt-5.6-terra"},
        {"slug": "gpt-6.1-terra"}, {"slug": "gpt-9-terra", "visibility": "hide"}, {"slug": "gpt-x-sol"},
    ]

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)
        patch = mock.patch.dict(os.environ, {"CODEX_HOME": self.home})
        patch.start()
        self.addCleanup(patch.stop)
        with open(os.path.join(self.home, "models_cache.json"), "w") as f:
            json.dump({"models": self.CATALOG}, f)

    def resolve(self, model, seat="codex"):
        return thebees_config.resolve_model(CFG, seat, model)

    def test_star_takes_the_highest_visible_version_numerically(self):
        self.assertEqual(self.resolve("gpt-*-sol"), "gpt-6.10-sol")
        self.assertEqual(self.resolve("gpt-*-terra"), "gpt-6.1-terra")

    def pick(self, harness=None, model=None):
        cfg = dict(CFG, picker=None, models=[{"model": "gpt-*-sol", "index": 57, "seats": ["codex"], "effort": "high"}])
        args = types.SimpleNamespace(harness=harness, model=model, effort=None, role="worker", room="r", agent="w")
        with mock.patch.object(spawn, "room_load", return_value={}):
            return spawn.pick_seat(cfg, args, NO_MODE, scores={})["model"]

    def test_spawn_resolves_the_star_from_config_and_from_model(self):
        self.assertEqual(self.pick(), "gpt-6.10-sol")
        self.assertEqual(self.pick("codex", "gpt-*-terra"), "gpt-6.1-terra")

    def test_spawn_star_model_without_harness_is_refused_before_picking(self):
        with self.assertRaises(SystemExit) as caught:
            self.pick(model="gpt-*-sol")
        self.assertIn("needs --harness", str(caught.exception))

    def test_explicit_model_needs_no_catalog(self):
        os.remove(os.path.join(self.home, "models_cache.json"))
        self.assertEqual(self.pick(model="gpt-6-sol"), "gpt-6-sol")

    def test_odd_catalog_entries_are_skipped(self):
        with open(os.path.join(self.home, "models_cache.json"), "w") as f:
            json.dump({"models": ["x", {"slug": None}, {"slug": 5}, {"slug": "gpt-7-sol"}]}, f)
        self.assertEqual(self.resolve("gpt-*-sol"), "gpt-7-sol")

    def test_plain_models_and_aliases_pass_through(self):
        for model in ("gpt-5-sol", "opus", None):
            self.assertEqual(self.resolve(model, "claude"), model)

    def test_star_errors_are_clear(self):
        for model, seat, message in (("claude-*", "claude", "only codex"), ("gpt-*-luna", "codex", "no model matches"), ("gpt-*-*", "codex", "more than one")):
            with self.subTest(model=model), self.assertRaises(SystemExit) as caught:
                self.resolve(model, seat)
            self.assertIn(message, str(caught.exception))
        os.remove(os.path.join(self.home, "models_cache.json"))
        with self.assertRaises(SystemExit) as caught:
            self.resolve("gpt-*-sol")
        self.assertIn("catalog", str(caught.exception))


class ExampleConfigTest(unittest.TestCase):
    """examples/config.yaml is the default most users copy: its bands and models must agree."""

    PATH = os.path.join(os.path.dirname(__file__), os.pardir, "examples", "config.yaml")

    def setUp(self):
        self.cfg = thebees_config.load(self.PATH)
        patch = mock.patch.dict(os.environ, {"THEBEES_RATINGS": os.path.join(tempfile.gettempdir(), "thebees-no-ratings.json")})
        patch.start()
        self.addCleanup(patch.stop)

    def test_it_has_the_five_default_roles(self):
        self.assertEqual(self.cfg["roles"], {
            "simple": {"min": 24, "max": 40}, "worker": {"min": 41, "max": 55},
            "deep": {"min": 56, "max": 62}, "verifier": {"min": 56, "max": 62, "writes": False},
            "verifier-lite": {"min": 48, "max": 55, "writes": False},
        })

    def test_verifier_lite_admits_sol_sonnet_and_helium_and_keeps_the_deep_models_out(self):
        band = thebees_config.role_band(self.cfg, "verifier-lite")
        scores = {"claude": 10, "codex": 10, "agy": 10}
        names = {c[3]["model"] for c in thebees_config.candidates(self.cfg, band, scores)}
        self.assertEqual(names, {"gpt-*-sol", "claude-sonnet-5-6", "gemini-helium-high"})

    def test_a_spawn_for_verifier_lite_picks_a_lite_model_when_every_seat_has_room(self):
        for scores in ({"claude": 10, "codex": 10, "agy": 10}, {"claude": 90, "codex": 0, "agy": 50}, {}):
            with self.subTest(scores=scores):
                picked = thebees_config.choose(self.cfg, "verifier-lite", scores)
                self.assertIn(picked["model"], ("gpt-*-sol", "claude-sonnet-5-6", "gemini-helium-high"))

    def test_it_lists_the_default_models_at_their_api_default_effort(self):
        models = {m["model"]: (m["index"], m["seats"], m.get("effort")) for m in self.cfg["models"]}
        self.assertEqual(models, {
            "gpt-*-astra": (61, ["codex"], "medium"), "claude-opus-5-6": (60, ["claude"], "medium"),
            "gemini-4-neon-high": (58, ["agy"], None), "gpt-*-sol": (55, ["codex"], "medium"),
            "claude-sonnet-5-6": (54, ["claude"], "medium"), "gemini-helium-high": (51, ["agy"], None),
            "gpt-*-terra": (38, ["codex"], "medium"), "claude-haiku-5-5": (30, ["claude"], "medium"),
        })

    def test_every_model_sits_in_a_band_and_none_asks_for_xhigh_or_max(self):
        for model in self.cfg["models"]:
            with self.subTest(model=model["model"]):
                self.assertTrue(any(b["min"] <= model["index"] <= b["max"] for b in self.cfg["roles"].values()))
                self.assertNotIn(model.get("effort"), ("xhigh", "max"))

    def test_every_role_has_a_seat_to_fill_it(self):
        for role in self.cfg["roles"]:
            with self.subTest(role=role):
                self.assertTrue(thebees_config.choose(self.cfg, role, {}))

    def test_simple_work_stays_off_read_only_seats(self):
        self.assertNotIn(thebees_config.choose(self.cfg, "simple", {})["harness"], ("agy",))

    def test_the_pareto_settings_are_shown_as_comments(self):
        with open(self.PATH) as f:
            text = f.read()
        self.assertIn("# pareto_weight:", text)
        self.assertIn("# pareto_margin:", text)


class ParetoSettingsTest(unittest.TestCase):
    def load(self, line):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "config.yaml")
            with open(path, "w") as f:
                f.write(f"seats:\n  a: {{kind: cmd}}\n{line}\n")
            return thebees_config.load(path)

    def test_a_good_value_is_kept_as_a_float(self):
        for key in ("pareto_weight", "pareto_margin"):
            with self.subTest(key=key):
                self.assertEqual(self.load(f"{key}: 0")[key], 0.0)
                self.assertEqual(self.load(f"{key}: 12.5")[key], 12.5)

    def test_the_defaults_stay_as_they_were(self):
        cfg = self.load("")
        self.assertEqual((cfg["pareto_weight"], cfg["pareto_margin"]), (30.0, 5.0))

    def test_a_value_that_is_not_a_finite_non_negative_number_names_its_key(self):
        for key in ("pareto_weight", "pareto_margin"):
            for value in ("heavy", "-1", ".nan", ".inf", "-.inf", "true", "[1]", "null"):
                with self.subTest(key=key, value=value), self.assertRaises(SystemExit) as caught:
                    self.load(f"{key}: {value}")
                self.assertIn(key, str(caught.exception))


class ScoreSettingsTest(unittest.TestCase):
    def load(self, line):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "config.yaml")
            with open(path, "w") as f:
                f.write(f"seats:\n  a: {{kind: cmd}}\n{line}\n")
            return thebees_config.load(path)

    def test_good_values_are_kept_as_floats_and_unknown_score_may_be_negative(self):
        self.assertEqual(self.load("unknown_score: -5")["unknown_score"], -5.0)
        self.assertEqual(self.load("unknown_score: 12.5")["unknown_score"], 12.5)
        self.assertEqual(self.load("spread_penalty: 0")["spread_penalty"], 0.0)
        cfg = self.load("")
        self.assertEqual((cfg["unknown_score"], cfg["spread_penalty"]), (0.0, 10.0))

    def test_a_value_that_is_not_a_finite_number_names_its_key(self):
        for key in ("unknown_score", "spread_penalty"):
            for value in ("heavy", ".nan", ".inf", "-.inf", "true", "[1]", "null"):
                with self.subTest(key=key, value=value), self.assertRaises(SystemExit) as caught:
                    self.load(f"{key}: {value}")
                self.assertIn(key, str(caught.exception))

    def test_a_negative_spread_penalty_is_refused(self):
        with self.assertRaises(SystemExit) as caught:
            self.load("spread_penalty: -1")
        self.assertIn("spread_penalty", str(caught.exception))


class HarnessBandTest(unittest.TestCase):
    def pick(self, harness, role="worker", model=None, effort=None, cfg=CFG):
        args = types.SimpleNamespace(harness=harness, model=model, effort=effort, role=role, room="r", agent="w")
        return spawn.pick_seat(cfg, args, NO_MODE, scores={})

    def test_named_harness_runs_the_lowest_scored_model_in_the_band(self):
        cfg = dict(CFG, models=[*CFG["models"], {"model": "fable", "index": 62, "seats": ["claude"]}])
        self.assertEqual(self.pick("codex"), {"harness": "codex", "model": "sol", "effort": "high"})
        self.assertEqual(self.pick("claude", "verifier", cfg=cfg)["model"], "opus")

    def test_explicit_model_and_effort_win(self):
        self.assertEqual(self.pick("codex", model="luna"), {"harness": "codex", "model": "luna", "effort": None})
        self.assertEqual(self.pick("codex", effort="low")["effort"], "low")

    def test_harness_default_when_the_band_has_no_model_for_the_seat(self):
        for harness, role in (("agy", "worker"), ("codex", "no-such-role")):
            with self.subTest(harness=harness, role=role):
                self.assertEqual(self.pick(harness, role), {"harness": harness, "model": None, "effort": None})

    def test_named_seat_model_uses_seat_default_or_non_default_agy_pool_fallback(self):
        cfg = dict(
            CFG,
            seats={
                **CFG["seats"],
                "agy-gemini-explicit": {"kind": "agy", "writes": True, "meter": {"agy": "Gemini Models"}},
                "agy-empty-pool": {"kind": "agy", "writes": True, "meter": {"agy": ""}},
                "claude-non-agy": {"kind": "claude", "meter": {"agy": "Claude and GPT models"}},
                "agy-claude-worker": {"kind": "agy", "writes": True, "meter": {"agy": "Claude and GPT models"}},
                "agy-claude-roles": {"kind": "agy", "writes": True, "meter": {"agy": "Claude and GPT models"}},
                "agy-claude-explicit": {
                    "kind": "agy",
                    "writes": True,
                    "model": "claude-sonnet-5-5-high",
                    "effort": "high",
                    "meter": {"agy": "Claude and GPT models"},
                },
            },
            models=[
                *CFG["models"],
                # Highest-index model listed FIRST so max(index) cannot degenerate to served[-1].
                {"model": "claude-sonnet-5-5-high", "index": 41, "seats": ["agy-claude-worker", "agy-claude-roles"]},
                {"model": "claude-sonnet-5-5-low", "index": 26, "seats": ["agy-claude-worker"]},
                {"model": "claude-opus-deep-only", "index": 60, "seats": ["agy-claude-roles"], "roles": ["deep"]},
                {"model": "gemini-4-hydrogen-high", "index": 41, "seats": ["agy-gemini-explicit", "agy-empty-pool"]},
                {"model": "claude-low", "index": 30, "seats": ["claude-non-agy"]},
            ],
            roles={**CFG["roles"], "verifier-lite": {"min": 48, "max": 57, "writes": False}},
        )
        # No in-band model on agy-claude-worker for verifier-lite (48-57): must pick highest served Claude model.
        self.assertEqual(
            self.pick("agy-claude-worker", "verifier-lite", cfg=cfg),
            {"harness": "agy-claude-worker", "model": "claude-sonnet-5-5-high", "effort": None},
        )
        # Explicit seat-level model + effort default is honored when out of band.
        self.assertEqual(
            self.pick("agy-claude-explicit", "verifier-lite", cfg=cfg),
            {"harness": "agy-claude-explicit", "model": "claude-sonnet-5-5-high", "effort": "high"},
        )
        # role_allowed preference applies to the non-default agy pool fallback too.
        self.assertEqual(
            self.pick("agy-claude-roles", "verifier-lite", cfg=cfg),
            {"harness": "agy-claude-roles", "model": "claude-sonnet-5-5-high", "effort": None},
        )
        # Default Gemini pool (explicit or empty string) and non-agy seats stay None when out of band.
        for harness in ("agy-gemini-explicit", "agy-empty-pool", "claude-non-agy"):
            with self.subTest(harness=harness):
                self.assertEqual(
                    self.pick(harness, "verifier-lite", cfg=cfg),
                    {"harness": harness, "model": None, "effort": None},
                )
        # Malformed model entries (seats: None, non-dict, missing index) never crash on an unconfigured role.
        dirty = dict(
            cfg,
            models=[
                "not-a-dict",
                {"model": "bad-seats", "index": 50, "seats": None},
                {"model": "no-index", "seats": ["agy-claude-worker"]},
                {"model": "claude-sonnet-5-5-high", "index": 41, "seats": ["agy-claude-worker"]},
            ],
        )
        self.assertEqual(
            self.pick("agy-claude-worker", "no-such-role", cfg=dirty),
            {"harness": "agy-claude-worker", "model": "claude-sonnet-5-5-high", "effort": None},
        )


class SpreadTest(unittest.TestCase):
    def cfg(self, **seats):
        return dict(CFG, spread_penalty=10.0, seats=dict(CFG["seats"], **seats))

    def test_members_already_on_a_seat_push_the_next_spawn_elsewhere(self):
        scores = {"claude": 9, "claude-b": 16, "codex": 3}
        self.assertEqual(thebees_config.choose(self.cfg(), "worker", scores)["harness"], "claude-b")
        self.assertEqual(thebees_config.choose(self.cfg(), "worker", scores, {"claude-b": 1})["harness"], "claude")
        self.assertEqual(
            thebees_config.choose(self.cfg(), "worker", scores, {"claude-b": 2, "claude": 1})["harness"],
            "codex",
        )

    def test_seats_sharing_a_pool_share_the_penalty(self):
        cfg = self.cfg(omp={"kind": "omp", "pool": "claude-b"})
        cfg["models"] = CFG["models"] + [{"model": "omp-sonnet", "index": 55, "seats": ["omp"]}]
        scores = {"claude": -50, "claude-b": 16, "codex": 0, "omp": 16}
        chosen = thebees_config.choose(cfg, "worker", scores, {"claude-b": 2})
        self.assertNotIn(chosen["harness"], ("claude-b", "omp"))

    def test_pool_of_a_seat_defaults_to_its_name(self):
        self.assertEqual(thebees_config.pool(self.cfg(), "codex"), "codex")
        cfg = self.cfg(omp={"kind": "omp", "pool": "claude-b"})
        self.assertEqual(thebees_config.pool(cfg, "omp"), "claude-b")


class BandValidationTest(unittest.TestCase):
    def test_band_without_min_is_a_config_error(self):
        cfg = dict(CFG, roles={"worker": {"max": 58}})
        with self.assertRaises(SystemExit) as caught:
            thebees_config.choose(cfg, "worker", {})
        self.assertIn("numeric min and max", str(caught.exception))


OMP_TURN_END = {
    "type": "turn_end",
    "message": {
        "role": "assistant",
        "content": [{"type": "text", "text": "ok"}],
        "usage": {
            "input": 4,
            "output": 4,
            "cacheRead": 49533,
            "cacheWrite": 7245,
            "totalTokens": 56786,
            "cost": {"total": 0.0389346},
        },
    },
}


class SeatOutputTest(unittest.TestCase):
    def test_omp_turn_end_usage_cost_and_text(self):
        lines = [
            {"type": "session", "id": "01a1f292"},
            {"type": "message_end", "message": {"role": "user"}},
            OMP_TURN_END,
            {"type": "agent_end", "messages": []},
        ]
        out = worker.parse_output("\n".join(json.dumps(line) for line in lines))
        self.assertEqual((out["in"], out["cached"], out["out"], out["text"]), (7249, 49533, 4, "ok"))
        self.assertAlmostEqual(out["cost"], 0.0389346)

    def test_omp_zero_cost_with_tokens_falls_back_to_none(self):
        zero_cost = {
            "type": "turn_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input": 100, "cacheRead": 50, "cacheWrite": 0, "output": 10, "cost": {"total": 0}},
            },
        }
        out = worker.parse_output(json.dumps(zero_cost))
        self.assertEqual((out["in"], out["cached"], out["out"], out["cost"]), (100, 50, 10, None))

    def test_env_seconds_falls_back_on_values_that_are_not_finite_durations(self):
        for raw, expected in (("0", 0.0), ("2.5", 2.5), ("nan", 3.0), ("inf", 3.0), ("-1", 3.0), ("soon", 3.0)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"THEBEES_COALESCE_SECS": raw}):
                self.assertEqual(worker.env_seconds("THEBEES_COALESCE_SECS", 3), expected)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(worker.env_seconds("THEBEES_COALESCE_SECS", 0.6), 0.6)

    def test_compact_tokens_and_idle_compact_apply_across_cloud_harnesses_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            omp_w = types.SimpleNamespace(
                seat={"kind": "omp"}, model="eden-ai/vertex/gemini-4-hydrogen", effort="high",
                agent="w1", room="r", url="redis://x", key="omp.h",
                compact_tokens=400_000, idle_compact_tokens=120_000, idle_compact_seconds=3600,
                system_prompt=lambda: "SYS", path=lambda name: os.path.join(tmp, f"w1.{name}"),
            )
            argv, _, _ = worker.omp_seat(omp_w, "hi", "")
            with open(argv[argv.index("--config") + 1], encoding="utf-8") as f:
                text = f.read()
            for needle in ("enabled: true", "thresholdTokens: 400000", "modelThresholdsEnabled: false",
                           "idleEnabled: false"):
                self.assertIn(needle, text)
            # omp's own idle timer would fire mid-turn in a headless run; thebees compacts after a real idle instead
            self.assertNotIn("idleTimeoutSeconds", text)

            # Without a threshold a cloud seat still gets the overlay while idle compaction is configured
            omp_w.compact_tokens = 0
            argv, _, _ = worker.omp_seat(omp_w, "hi", "")
            with open(argv[argv.index("--config") + 1], encoding="utf-8") as f:
                text = f.read()
            self.assertIn("idleEnabled: false", text)
            self.assertNotIn("thresholdTokens", text)
            # When both compact_tokens and idle_compact_seconds are disabled, no overlay flag is emitted
            omp_w.idle_compact_seconds = 0
            self.assertNotIn("--config", worker.omp_seat(omp_w, "hi", "")[0])
            omp_w.compact_tokens = 400_000
            omp_w.idle_compact_seconds = 3600
            omp_w.seat = {"kind": "omp", "local": True, "profile": "local"}
            omp_w.model = "gpu-box/m"
            self.assertNotIn("--config", worker.omp_seat(omp_w, "hi", "")[0])

            # Claude: --autocompact <N> (>=100k), skipped if user already set it or local
            claude_w = types.SimpleNamespace(
                seat={"kind": "claude"}, model="claude-sonnet-5-5", effort="high", claude_flags=[],
                agent="w2", room="r", url="redis://x", key="claude.s", compact_tokens=400_000, system_prompt=lambda: "SYS",
            )
            c_argv, _, _ = worker.claude_seat(claude_w, "hi", "")
            self.assertEqual(c_argv[c_argv.index("--autocompact") + 1], "400000")
            claude_w.claude_flags = ["--autocompact", "250000"]
            c_argv2, _, _ = worker.claude_seat(claude_w, "hi", "")
            self.assertEqual(c_argv2.count("--autocompact"), 1)
            claude_w.claude_flags = []
            claude_w.seat = {"kind": "claude", "local": True, "endpoint": "http://127.0.0.1:8080"}
            claude_w.path = lambda name: os.path.join(tmp, f"w2.{name}")
            self.assertNotIn("--autocompact", worker.claude_seat(claude_w, "hi", "")[0])

            # Codex: -c model_auto_compact_token_limit=<N> on fresh and resume, skipped on local
            codex_w = types.SimpleNamespace(
                seat={"kind": "codex"}, model="gpt-6.2-sol", effort="medium",
                agent="w3", room="r", url="redis://x", key="codex.s", compact_tokens=400_000, system_prompt=lambda: "SYS",
            )
            self.assertIn("model_auto_compact_token_limit=400000", worker.codex_seat(codex_w, "hi", "")[0])
            self.assertIn("model_auto_compact_token_limit=400000", worker.codex_seat(codex_w, "hi", "tid-1")[0])
            # `codex exec resume` has no -s flag and does not inherit the first turn's sandbox,
            # so a resumed turn must set it through -c or it runs read-only.
            resumed = worker.codex_seat(codex_w, "hi", "tid-1")[0]
            self.assertEqual(resumed[resumed.index('sandbox_mode="workspace-write"') - 1], "-c")
            self.assertLess(resumed.index('sandbox_mode="workspace-write"'), resumed.index("tid-1"))
            self.assertNotIn("-s", resumed)
            codex_w.seat = {"kind": "codex", "local": True, "endpoint": "http://127.0.0.1:8080"}
            codex_w.path = lambda name: os.path.join(tmp, f"w3.{name}")
            self.assertNotIn("model_auto_compact_token_limit=400000", worker.codex_seat(codex_w, "hi", "")[0])

    def test_idle_compaction_is_due_only_after_a_long_idle_since_the_last_turn(self):
        ended = 1_000_000.0
        w = types.SimpleNamespace(
            seat={"kind": "omp"}, idle_compact_tokens=120_000, idle_compact_seconds=3600,
            last_context=lambda: ("sid-1", ended, 200_000),
        )
        due = worker.Worker.idle_compact_due
        self.assertFalse(due(w, "sid-1", now=ended + 3599))
        self.assertTrue(due(w, "sid-1", now=ended + 3600))
        self.assertFalse(due(w, "sid-2", now=ended + 7200))  # another session than the one that stopped
        w.last_context = lambda: ("sid-1", ended, 100_000)
        self.assertFalse(due(w, "sid-1", now=ended + 7200))  # context below idle_compact_tokens
        w.last_context = lambda: ("sid-1", ended, 200_000)
        w.seat = {"kind": "claude"}
        self.assertFalse(due(w, "sid-1", now=ended + 7200))
        w.seat = {"kind": "omp", "local": True}
        self.assertFalse(due(w, "sid-1", now=ended + 7200))
        w.seat, w.idle_compact_seconds = {"kind": "omp"}, 0
        self.assertFalse(due(w, "sid-1", now=ended + 7200))
        # run_seat triggers /compact once before resuming when due, and skips on retry/cut_off
        calls = []
        saved = []
        w2 = types.SimpleNamespace(
            agent="w2", seat={"kind": "omp"}, idle_compact_tokens=120_000, idle_compact_seconds=3600,
            cold_minutes=0.0, cold_context_tokens=0.0,
            session=lambda: "sid-1",
            cold_rotation_reason=lambda *a, **kw: None,
            notes_nudge=lambda: "",
            last_context=lambda: ("sid-1", 0.0, 200_000),
            save_context=lambda sid, peak: saved.append((sid, peak)),
            invoke=lambda prompt, sid: (calls.append((prompt, sid)), types.SimpleNamespace(returncode=0, stderr=""))[1],
            fatal=lambda r: False,
            idle_compact_due=lambda sid, **kw: worker.Worker.idle_compact_due(w2, sid, **kw),
            compact_idle_session=lambda sid: worker.Worker.compact_idle_session(w2, sid),
            path=lambda name: os.path.join("/nonexistent", name), key="k", compacting=False,
        )
        worker.Worker.run_seat(w2, "wake")
        self.assertEqual(calls, [("/compact", "sid-1"), ("wake", "sid-1")])
        self.assertEqual(saved, [("sid-1", 200_000)])
        calls.clear()
        worker.Worker.run_seat(w2, "wake", retry=1)
        worker.Worker.run_seat(w2, "wake", cut_off=True)
        self.assertEqual(calls, [("wake", "sid-1"), ("wake", "sid-1")])

        # an OSError from save_context after /compact still delivers the wake
        calls.clear()
        compact_stdout = "\n".join(json.dumps(event) for event in (
            {"type": "manual_compaction_start"},
            {"type": "manual_compaction_end", "aborted": False, "result": {"summary": "s", "tokensBefore": 64639}},
        ))
        def fail_save(_sid, _peak):
            raise OSError("disk full")
        w3 = types.SimpleNamespace(
            agent="w3",
            seat={"kind": "omp"}, idle_compact_tokens=120_000, idle_compact_seconds=3600,
            cold_minutes=0.0, cold_context_tokens=0.0,
            session=lambda: "sid-1",
            cold_rotation_reason=lambda *a, **kw: None,
            notes_nudge=lambda: "",
            last_context=lambda: ("sid-1", 0.0, 200_000),
            save_context=fail_save,
            invoke=lambda prompt, sid: (
                calls.append((prompt, sid)),
                types.SimpleNamespace(returncode=0, stdout=compact_stdout if prompt == "/compact" else "", stderr=""),
            )[1],
            fatal=lambda r: False,
            idle_compact_due=lambda sid, **kw: worker.Worker.idle_compact_due(w3, sid, **kw),
            compact_idle_session=lambda sid: worker.Worker.compact_idle_session(w3, sid),
            path=lambda name: os.path.join("/nonexistent", name), key="k", compacting=False,
        )
        worker.Worker.run_seat(w3, "wake")
        self.assertEqual(calls, [("/compact", "sid-1"), ("wake", "sid-1")])

        # A resumed turn with no parseable peak_context still refreshes ended_at so the next wake does not compact immediately.
        refreshed = []
        w4 = types.SimpleNamespace(
            seat={"kind": "omp"},
            cold_rotating=False,
            created_session=lambda: "",
            save_session=lambda _sid: None,
            last_context=lambda: ("sid-1", 100.0, 200_000),
            save_context=lambda sid, peak: refreshed.append((sid, peak)),
            clear_failover_note=lambda: None,
            turn_usage=lambda parsed, _resumed, save=True: parsed,
            record_usage=lambda _usage, *, count_turn=True, counted=None: None,
            uncounted_compactions=lambda: ({}, None),
        )
        worker.Worker.record_turn(w4, "", "sid-1")
        self.assertEqual(refreshed, [("sid-1", 200_000)])

    def compaction_worker(self, tmp, recorded):
        """A worker stub running the real accounting methods over an omp session dir in `tmp`, for a member that
        has recorded before (its counted set exists)."""
        member = {store.OMP_COMPACTIONS_COUNTED: "[]"}

        def record_usage(usage, *, count_turn=True, counted=None):
            recorded.append((usage, count_turn))
            if counted is not None:
                member[store.OMP_COMPACTIONS_COUNTED] = json.dumps(sorted(counted))

        w = types.SimpleNamespace(
            agent="w1", key="k", room="r", seat={"kind": "omp"}, path=lambda name: os.path.join(tmp, name),
            compacting=False, follow_move=lambda: None, member=member,
            r=types.SimpleNamespace(hget=lambda key, field: member.get(field)),
            cold_rotating=False, created_session=lambda: "", save_session=lambda sid: None,
            last_context=lambda: ("sid-1", 0.0, 200_000), save_context=lambda sid, peak: None,
            clear_failover_note=lambda: None, turn_usage=lambda parsed, resumed, save=True: parsed,
            estimated_cost=lambda usage, model=None: 0.5 if model == "m-compact" else None,
            record_usage=record_usage,
        )
        for name in ("uncounted_compactions", "record_compactions", "baseline_compactions",
                     "flush_compactions", "priced_total", "record_turn", "keep_cut_off_turn",
                     "compact_idle_session"):
            setattr(w, name, functools.partial(getattr(worker.Worker, name), w))
        os.makedirs(os.path.join(tmp, "k.omp"))
        return w

    # Lines as omp 19.4.9 journaled them for `omp -p --mode json -c "/compact soft"` (completion text trimmed).
    # The stdout of that run carried no usage at all; the session journal is the only record of the spend.
    SIDE_CALL = {"type": "model_usage", "id": "43191ee3", "purpose": "sharpshooter:extract", "model": "deepseek-flash",
                 "usage": {"input": 260, "output": 93, "cacheRead": 1024, "cacheWrite": 0, "cost": {"total": 0.0001}}}
    COMPACTION = [
        {"type": "model_usage", "id": "9b1e04c2", "purpose": "compaction:soft", "model": "m-compact",
         "usage": {"input": 30465, "output": 2382, "cacheRead": 0, "cacheWrite": 0, "cost": {"total": 0}}},
        {"type": "model_usage", "id": "5d7a0e19", "purpose": "compaction:soft", "model": "m-compact",
         "usage": {"input": 2314, "output": 70, "cacheRead": 0, "cacheWrite": 0, "cost": {"total": 0}}},
    ]
    TURN = json.dumps({"type": "turn_end", "message": {"role": "assistant", "usage": {
        "input": 1000, "cacheRead": 5000, "output": 200, "cost": {"total": 0.25}}}})

    @staticmethod
    def journal(tmp, name, *entries):
        with open(os.path.join(tmp, "k.omp", name), "a", encoding="utf-8") as f:
            f.write("".join(json.dumps(entry) + "\n" for entry in entries))

    def test_a_turn_counts_each_journaled_compaction_call_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorded = []
            w = self.compaction_worker(tmp, recorded)
            self.journal(tmp, "a.jsonl", {"type": "session", "id": "s"}, self.SIDE_CALL, *self.COMPACTION)
            # another session file may reuse an id; it is a different call
            self.journal(tmp, "b.jsonl", {**self.COMPACTION[0], "model": "unlisted", "usage": {
                "input": 500, "output": 0, "cacheRead": 0, "cacheWrite": 0, "cost": {"total": 0}}})
            w.record_turn(self.TURN, "sid-1")
            w.record_turn(self.TURN, "sid-1")
        (first, counted_first), (second, _) = recorded
        self.assertTrue(counted_first)
        # omp's 0 cost beside tokens reads as unknown: m-compact calls get its list price, the unlisted one none
        self.assertEqual((first["in"], first["cached"], first["out"]), (1000 + 30465 + 2314 + 500, 5000, 200 + 2382 + 70))
        self.assertEqual(first["cost"], 1.25)
        self.assertTrue(first["cost_estimated"])
        self.assertEqual(first["cost_unknown_tokens"], 500)
        self.assertTrue(first["priced"], "record_usage must not price the unlisted call's tokens as the worker's model")
        self.assertEqual((second["in"], second["cost"]), (1000, 0.25), "counted calls are never counted again")
        self.assertEqual(second.get("cost_unknown_tokens", 0), 0)

    def test_a_failed_usage_write_leaves_compaction_calls_for_the_next_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorded = []
            w = self.compaction_worker(tmp, recorded)
            self.journal(tmp, "a.jsonl", *self.COMPACTION)

            def redis_down(usage, *, count_turn=True, counted=None):
                raise redis.ConnectionError("redis is down")

            record_usage, w.record_usage = w.record_usage, redis_down
            with self.assertRaises(redis.ConnectionError):
                w.record_turn(self.TURN, "sid-1")
            w.record_usage = record_usage
            w.record_turn(self.TURN, "sid-1")
        self.assertEqual(recorded[0][0]["in"], 1000 + 30465 + 2314)

    def test_a_stop_during_idle_compaction_records_its_spend_and_no_cut_off_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorded = []
            w = self.compaction_worker(tmp, recorded)

            def stopped(prompt, sid):
                self.journal(tmp, "a.jsonl", self.COMPACTION[0])
                w.keep_cut_off_turn("")  # what run_watched does on SIGTERM
                raise SystemExit(0)

            w.invoke = stopped
            with self.assertRaises(SystemExit):
                w.compact_idle_session("sid-1")
            self.assertFalse(os.path.exists(os.path.join(tmp, "cut-off")))
            self.assertFalse(w.compacting)
            w.record_turn(self.TURN, "sid-1")  # a respawned worker's next turn must not count it again
        (stop, stop_counts_turn), (turn, _) = recorded
        self.assertEqual((stop["in"], stop["out"], stop["cost"]), (30465, 2382, 0.5))
        self.assertFalse(stop_counts_turn)
        self.assertEqual(turn["in"], 1000)

    def test_baseline_compactions_counts_first_turn_without_replaying_pre_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorded = []
            w = self.compaction_worker(tmp, recorded)
            del w.member[store.OMP_COMPACTIONS_COUNTED]
            w.r.hsetnx = lambda _key, field, value: (
                0 if field in w.member else (w.member.__setitem__(field, value) or 1)
            )
            self.journal(tmp, "a.jsonl", self.COMPACTION[0])
            w.baseline_compactions()
            self.journal(tmp, "a.jsonl", self.COMPACTION[1])
            w.record_turn(self.TURN, "sid-1")
        self.assertEqual([usage["in"] for usage, _ in recorded], [1000 + 2314])

    def test_retire_flushes_uncounted_compactions(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorded = []
            w = self.compaction_worker(tmp, recorded)
            states = []
            w.set_state = lambda state, doing="": states.append((state, doing))
            self.journal(tmp, "a.jsonl", self.COMPACTION[0])
            rc = worker.Worker.retire(w, {"body": "shutting down"})
        self.assertEqual(rc, 0)
        self.assertEqual(states, [("retired", "shutting down")])
        self.assertEqual([(u["in"], c) for u, c in recorded], [(30465, False)])

    def test_a_member_without_a_counted_set_takes_the_journal_as_its_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorded = []
            w = self.compaction_worker(tmp, recorded)
            del w.member[store.OMP_COMPACTIONS_COUNTED]  # rejoined, or recorded before this field existed
            self.journal(tmp, "a.jsonl", *self.COMPACTION)
            w.record_turn(self.TURN, "sid-1")
            self.journal(tmp, "a.jsonl", {**self.COMPACTION[1], "id": "77aa01"})
            w.record_turn(self.TURN, "sid-1")
        self.assertEqual([usage["in"] for usage, _ in recorded], [1000, 1000 + 2314])

    def test_a_failed_write_on_stop_is_logged_keeps_the_exit_and_leaves_the_calls_for_the_next_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorded = []
            w = self.compaction_worker(tmp, recorded)
            record_usage = w.record_usage

            def stopped(prompt, sid):
                self.journal(tmp, "a.jsonl", self.COMPACTION[0])

                def redis_down(usage, *, count_turn=True, counted=None):
                    raise redis.ConnectionError("redis is down")

                w.record_usage = redis_down
                w.keep_cut_off_turn("")
                raise SystemExit(0)

            w.invoke = stopped
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                w.compact_idle_session("sid-1")
            self.assertIn("could not record compaction usage on stop", err.getvalue())
            w.record_usage = record_usage
            w.record_turn(self.TURN, "sid-1")
        self.assertEqual(recorded[0][0]["in"], 1000 + 30465)

    def test_a_failed_counted_set_read_still_records_the_turn_and_leaves_the_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorded = []
            w = self.compaction_worker(tmp, recorded)
            self.journal(tmp, "a.jsonl", *self.COMPACTION)
            hget = w.r.hget

            def blip(key, field):
                raise redis.ConnectionError("blip")

            w.r.hget = blip
            with contextlib.redirect_stderr(io.StringIO()) as err:
                w.record_turn(self.TURN, "sid-1")
            self.assertIn("cannot read counted compactions", err.getvalue())
            w.r.hget = hget
            w.record_turn(self.TURN, "sid-1")
        self.assertEqual([usage["in"] for usage, _ in recorded], [1000, 1000 + 30465 + 2314])

    def test_a_room_roll_carries_the_counted_set_with_the_totals(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        r.xadd(store.k_stream("old"), store.make_fields("boss", "all", "hello"))
        store.join_member(r, "old", "w1")
        r.hset(store.k_member("old", "w1"), mapping={"tokens_in": "5", store.OMP_COMPACTIONS_COUNTED: '["a.jsonl:1"]'})
        self.assertEqual(store.roll_room(r, "old", "new", 60)[0], "ok")
        member = r.hgetall(store.k_member("new", "w1"))
        self.assertEqual(member[store.OMP_COMPACTIONS_COUNTED], '["a.jsonl:1"]')
        self.assertEqual(member["tokens_in"], "5")

    def test_the_counted_set_is_written_with_the_totals_and_kept_out_of_the_roster(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        w = types.SimpleNamespace(agent="w1", room="r", r=r, follow_move=lambda: None)
        usage = {"in": 10, "cached": 0, "out": 2, "cost": 0.1, "priced": True}
        worker.Worker.record_usage(w, usage, count_turn=False, counted={"a.jsonl:9b1e04c2"})
        member = r.hgetall(store.k_member("r", "w1"))
        self.assertEqual(json.loads(member[store.OMP_COMPACTIONS_COUNTED]), ["a.jsonl:9b1e04c2"])
        self.assertEqual(member["tokens_in"], "10")
        self.assertIn(store.OMP_COMPACTIONS_COUNTED, store.PRIVATE_FIELDS)

    def test_an_unreadable_session_dir_counts_nothing_rather_than_everything(self):
        with tempfile.TemporaryDirectory() as tmp:
            recorded = []
            w = self.compaction_worker(tmp, recorded)
            self.journal(tmp, "a.jsonl", *self.COMPACTION)
            with mock.patch.object(worker.os, "listdir", side_effect=PermissionError("denied")), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                w.record_turn(self.TURN, "sid-1")
            self.assertIn("cannot read omp compaction usage", err.getvalue())
            self.assertEqual(w.member[store.OMP_COMPACTIONS_COUNTED], "[]")
            w.record_turn(self.TURN, "sid-1")
        self.assertEqual([usage["in"] for usage, _ in recorded], [1000, 1000 + 30465 + 2314])

    def test_claude_result_parses(self):
        line = {
            "type": "result",
            "result": "done",
            "session_id": "s1",
            "total_cost_usd": 0.5,
            "usage": {"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 90},
        }
        out = worker.parse_output(json.dumps(line))
        self.assertEqual(
            (out["in"], out["cached"], out["out"], out["cost"], out["session"], out["text"]),
            (10, 90, 2, 0.5, "s1", "done"),
        )

    def test_codex_cached_tokens_come_out_of_input(self):
        line = {
            "type": "turn.completed",
            "usage": {"input_tokens": 149236, "cached_input_tokens": 139264, "output_tokens": 649},
        }
        out = worker.parse_output(json.dumps(line))
        self.assertEqual((out["in"], out["cached"], out["out"]), (9972, 139264, 649))

    def test_codex_resume_preserves_model_and_effort(self):
        w = types.SimpleNamespace(
            agent="astra",
            room="r",
            coordinator="coordinator",
            seat={"kind": "codex"},
            model="gpt-6.2-astra",
            effort="xhigh",
            workspace=None,
            system_prompt=lambda: "sys",
        )
        argv, stdin, _ = worker.codex_seat(w, "follow-up", "tid-1")
        self.assertEqual(
            argv,
            [
                "codex",
                "exec",
                "resume",
                "--json",
                "--skip-git-repo-check",
                "-c",
                'sandbox_mode="workspace-write"',
                "-m",
                "gpt-6.2-astra",
                "-c",
                "model_reasoning_effort=xhigh",
                "tid-1",
                "-",
            ],
        )
        self.assertEqual(stdin, "follow-up")

    def test_claude_and_omp_seats_get_the_effort_on_the_first_wake_and_on_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            for seat, flag in ((worker.claude_seat, "--effort"), (worker.omp_seat, "--thinking")):
                for effort in ("xhigh", None):
                    for sid in ("", "session-1"):
                        w = types.SimpleNamespace(
                            agent="a", room="r", coordinator="coordinator", seat={"kind": "x"}, model="m", effort=effort,
                            workspace=None, claude_flags=["--permission-mode", "acceptEdits"], system_prompt=lambda: "sys",
                            path=lambda name: os.path.join(tmp, name), key="seat",
                        )
                        argv, _, _ = seat(w, "go", sid)
                        self.assertEqual(
                            argv[argv.index(flag) + 1] if effort else flag in argv, effort or False, (seat, effort, sid)
                        )

    def test_agy_json_output_and_writable_seat(self):
        line = {
            "conversation_id": "conv-123",
            "status": "SUCCESS",
            "response": "shipped\n",
            "usage": {"input_tokens": 21866, "output_tokens": 11, "cache_read_tokens": 17558},
        }
        out = worker.parse_output(json.dumps(line))
        self.assertEqual(
            (out["in"], out["cached"], out["out"], out["session"], out["text"]),
            (21866, 17558, 11, "conv-123", "shipped\n"),
        )
        w = types.SimpleNamespace(
            agent="hydro",
            room="r",
            coordinator="coordinator",
            seat={"kind": "agy", "writes": True, "command": ["/usr/local/bin/agy"]},
            model="gemini-4-hydrogen-xhigh",
            effort=None,
            workspace=None,
            system_prompt=lambda: "sys",
        )
        argv1, stdin1, _ = worker.agy_seat(w, "hello", "")
        self.assertIsNone(stdin1)
        self.assertIn("--dangerously-skip-permissions", argv1)
        self.assertIn("--output-format", argv1)
        self.assertIn("gemini-4-hydrogen-xhigh", argv1)
        self.assertEqual(argv1[-1], "--print=sys\n\nhello")
        argv2, stdin2, _ = worker.agy_seat(w, "next", "conv-123")
        self.assertIsNone(stdin2)
        self.assertIn("--resume", argv2)
        self.assertIn("conv-123", argv2)
        self.assertEqual(argv2[-1], "--print=next")

    def test_seat_without_stdin_gets_a_closed_empty_stdin(self):
        seen = {}

        class FakePopen:
            returncode = 0

            def __init__(self, argv, stdin, **kwargs):
                seen["stdin"] = stdin.read()

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        w = worker.Worker.__new__(worker.Worker)
        w.seat, w.workspace, w.seat_timeout = {"kind": "omp"}, None, 5
        w.turn_started_at = None
        w.watch_model = lambda *_: None
        w.record_model = lambda *_: ""
        with mock.patch.object(worker.subprocess, "Popen", FakePopen), \
                mock.patch.dict(worker.SEATS, {"omp": lambda *_: (["omp"], None, {})}):
            worker.Worker.invoke(w, "prompt", "sid")
        self.assertEqual(seen["stdin"], "")

    def test_a_seat_that_exits_as_it_is_killed_is_still_reaped(self):
        proc = mock.Mock(pid=1, **{"poll.return_value": None})
        with mock.patch.object(worker.os, "killpg", side_effect=PermissionError):
            worker.kill(proc)
        proc.wait.assert_called_once_with()

    def test_heartbeat_outlives_a_redis_error(self):
        w = worker.Worker.__new__(worker.Worker)
        w.r, w.room, w.agent, w.heartbeat_secs = None, "r", "w1", 0.01
        done, beats = threading.Event(), []

        def touch(*_):
            beats.append(1)
            if len(beats) == 1:
                raise redis.ConnectionError("blip")
            done.set()

        with mock.patch.object(worker.store, "touch_presence", touch):
            w.heartbeat(done)
        self.assertEqual(len(beats), 2)

    def test_reading_the_model_from_a_long_codex_session_takes_little_memory(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        day = os.path.join(home, "sessions", "2026", "11", "30")
        os.makedirs(day)
        with open(os.path.join(day, "rollout-2026-11-30T11-54-54-t-1.jsonl"), "w") as f:
            f.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-old"}}) + "\n")
            for _ in range(200):
                f.write(json.dumps({"type": "response_item", "payload": "x" * 100_000}) + "\n")
            f.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-new"}}) + "\n")
        with mock.patch.dict(os.environ, {"CODEX_HOME": home}):
            tracemalloc.start()
            self.addCleanup(tracemalloc.stop)
            model = worker.codex_session_model("t-1")
            peak = tracemalloc.get_traced_memory()[1]
        self.assertEqual(model, "gpt-new")
        self.assertLess(peak, 2_000_000)

    def test_a_stop_that_lands_while_the_seat_starts_still_kills_it(self):
        self.assertTrue(self.killed_by_a_stop_during_start(missing=False))

    def test_a_stop_that_lands_while_the_seat_fails_to_start_is_not_lost(self):
        self.assertFalse(self.killed_by_a_stop_during_start(missing=True))

    def killed_by_a_stop_during_start(self, missing):
        class StartingPopen:
            pid, returncode = 4242, None

            def __init__(self, *_, **__):
                signal.raise_signal(signal.SIGTERM)
                if missing:
                    raise FileNotFoundError("no seat")

            def wait(self, timeout=None):
                self.returncode = -9

            def poll(self):
                return self.returncode

        w = worker.Worker.__new__(worker.Worker)
        w.seat, w.workspace, w.seat_timeout = {"kind": "omp"}, None, 5
        w.watch_model = w.keep_cut_off_turn = lambda *_: None
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        self.addCleanup(signal.signal, signal.SIGHUP, signal.getsignal(signal.SIGHUP))
        signal.signal(signal.SIGTERM, worker.exit_on_signal)
        with mock.patch.object(worker.subprocess, "Popen", StartingPopen), \
                mock.patch.object(worker.os, "killpg") as killed, \
                mock.patch.dict(worker.SEATS, {"omp": lambda *_: (["omp"], None, {})}), \
                self.assertRaises(SystemExit):
            worker.Worker.invoke(w, "prompt", "sid")
        return mock.call(4242, signal.SIGTERM) in killed.call_args_list

    def test_prompts_use_plain_thebees_matching_claude_allowlist(self):
        w = worker.Worker.__new__(worker.Worker)
        w.agent, w.room, w.coordinator, w.seat = "w1", "r", "coordinator", {"kind": "claude"}
        w.r = mock.Mock(hget=mock.Mock(return_value="worker"))
        self.assertIn("Reply on the board: thebees send --room r --from w1 --to <who> -", w.render([]))
        self.assertIn("Pass the body on stdin", w.system_prompt())
        self.assertIn("Bash(thebees:*)", thebees_config.DEFAULT_CLAUDE_FLAGS)


class SnapshotTest(unittest.TestCase):
    def git(self, ws, *args):
        subprocess.run(
            ["git", "-C", ws, "-c", "user.email=t@t", "-c", "user.name=t", *args],
            check=True,
            capture_output=True,
        )

    def test_snapshot_has_diff_and_new_files(self):
        with tempfile.TemporaryDirectory() as ws:
            subprocess.run(["git", "init", "-q", ws], check=True)
            with open(os.path.join(ws, "a.py"), "w") as f:
                f.write("x = 1\n")
            self.git(ws, "add", "a.py")
            self.git(ws, "commit", "-qm", "a")
            with open(os.path.join(ws, "a.py"), "w") as f:
                f.write("x = 2\n")
            with open(os.path.join(ws, "new.py"), "w") as f:
                f.write("print('new')\n")
            snap = worker.workspace_snapshot(ws)
        self.assertIn("+x = 2", snap)
        self.assertIn("----- new.py -----\nprint('new')", snap)

    def test_snapshot_shows_work_committed_since_the_base(self):
        with tempfile.TemporaryDirectory() as ws:
            subprocess.run(["git", "init", "-q", "-b", "main", ws], check=True)
            with open(os.path.join(ws, "a.py"), "w") as f:
                f.write("x = 1\n")
            self.git(ws, "add", "a.py")
            self.git(ws, "commit", "-qm", "base")
            self.git(ws, "switch", "-qc", "feature")
            with open(os.path.join(ws, "b.py"), "w") as f:
                f.write("y = 'committed by the worker'\n")
            self.git(ws, "add", "b.py")
            self.git(ws, "commit", "-qm", "work")
            snap = worker.workspace_snapshot(ws)
        self.assertIn("commits since", snap)
        self.assertIn("+y = 'committed by the worker'", snap)

    def test_snapshot_says_when_it_is_truncated(self):
        text = worker.truncate("z" * (worker.SNAPSHOT_LIMIT + 10))
        self.assertIn("snapshot truncated: 10 more bytes", text)


class PreferRoutingTest(unittest.TestCase):
    def _load(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write(text)
            path = f.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        return thebees_config.load(path)

    def test_lenses_and_roles_prefer_validation(self):
        cfg = self._load(
            "seats:\n"
            "  claude: {kind: claude}\n"
            "  codex: {kind: codex}\n"
            "  omp-studio: {kind: omp, local: true, profile: studio, capacity: 4, probe_timeout: 5}\n"
            "models:\n"
            "  - {model: claude-fable-5-2, index: 62, seats: [claude]}\n"
            "  - {model: gpt-6.2-sol, index: 52, seats: [codex]}\n"
            "  - {model: studio/ds41, index: 29, seats: [omp-studio]}\n"
            "roles:\n"
            "  verifier: {min: 56, max: 62, writes: false, prefer: [claude-fable-5-2]}\n"
            "  verifier-lite: {min: 48, max: 55, writes: false}\n"
            "lenses:\n"
            "  deslop:\n"
            "    prefer: [omp-studio, gpt-6.2-sol]\n"
        )
        self.assertEqual(thebees_config.prefer_for(cfg, "verifier-lite", "deslop"), ["omp-studio", "gpt-6.2-sol"])
        self.assertEqual(thebees_config.prefer_for(cfg, "verifier", "chaos"), ["claude-fable-5-2"])
        self.assertEqual(thebees_config.prefer_for(cfg, "verifier", "user:deslop"), ["omp-studio", "gpt-6.2-sol", "claude-fable-5-2"])
        self.assertEqual(thebees_config.prefer_local_seats(cfg, ["omp-studio"]), {"omp-studio"})
        self.assertEqual(thebees_config.prefer_local_seats(cfg, ["studio/ds41"]), {"omp-studio"})

    def test_unknown_prefer_entry_or_lens_key_fails_fast(self):
        base = (
            "seats:\n  claude: {kind: claude}\n"
            "models:\n  - {model: claude-sonnet-5-5, index: 50, seats: [claude]}\n"
            "roles:\n  verifier-lite: {min: 48, max: 55, writes: false}\n"
        )
        with self.assertRaises(SystemExit) as cm:
            self._load(base + "lenses:\n  'bad key':\n    prefer: [claude]\n")
        self.assertIn("valid lens name", str(cm.exception))
        with self.assertRaises(SystemExit) as cm:
            self._load(base + "lenses:\n  deslop:\n    prefer: [no-such-seat]\n")
        self.assertIn("lenses.deslop.prefer", str(cm.exception))
        with self.assertRaises(SystemExit) as cm:
            self._load(base + "lenses:\n  deslop:\n    bogus: 1\n")
        self.assertIn("unknown key", str(cm.exception))
        with self.assertRaises(SystemExit) as cm:
            self._load(
                "seats:\n  claude: {kind: claude}\n"
                "models:\n  - {model: claude-sonnet-5-5, index: 50, seats: [claude]}\n"
                "roles:\n  verifier-lite: {min: 48, max: 55, writes: false, prefer: [missing]}\n"
            )
        self.assertIn("roles.verifier-lite.prefer", str(cm.exception))
        # A concrete model name must not match a wildcard entry (avoids silently launching a newer catalog slug).
        with self.assertRaises(SystemExit):
            self._load(
                "seats:\n  codex: {kind: codex}\n"
                "models:\n  - {model: 'gpt-*-sol', index: 52, seats: [codex]}\n"
                "roles:\n  verifier-lite: {min: 48, max: 55, writes: false}\n"
                "lenses:\n  deslop:\n    prefer: [gpt-6.1-sol]\n"
            )

    def test_choose_prefers_listed_seat_and_falls_back_when_unavailable(self):
        cfg = self._load(
            "seats:\n"
            "  claude: {kind: claude}\n"
            "  claude-b: {kind: claude}\n"
            "  codex: {kind: codex}\n"
            "  omp-studio: {kind: omp, local: true, profile: studio, capacity: 4}\n"
            "models:\n"
            "  - {model: claude-sonnet-5-5, index: 52, seats: [claude, claude-b]}\n"
            "  - {model: gpt-6.2-sol, index: 55, seats: [codex]}\n"
            "  - {model: studio/ds41, index: 29, seats: [omp-studio]}\n"
            "roles:\n"
            "  verifier-lite: {min: 48, max: 55, writes: false}\n"
            "lenses:\n"
            "  deslop:\n"
            "    prefer: [omp-studio, claude-sonnet-5-5]\n"
        )
        pref = thebees_config.prefer_for(cfg, "verifier-lite", "deslop")
        scores = {"claude": 5.0, "claude-b": 15.0, "codex": 80.0}
        picked = thebees_config.choose(cfg, "verifier-lite", scores, local_scores={"omp-studio": 100.0}, prefer=pref)
        self.assertEqual(picked["harness"], "omp-studio")
        self.assertEqual(picked["model"], "studio/ds41")
        picked = thebees_config.choose(cfg, "verifier-lite", scores, local_scores={}, prefer=pref)
        self.assertEqual(picked["harness"], "claude-b")
        self.assertEqual(picked["model"], "claude-sonnet-5-5")
        picked = thebees_config.choose(
            cfg, "verifier-lite", {"claude": "throttled", "claude-b": "throttled", "codex": 20.0},
            local_scores={}, prefer=pref,
        )
        self.assertEqual(picked["harness"], "codex")
        # A FAILED preferred seat never beats a METERED un-preferred seat.
        picked = thebees_config.choose(
            cfg, "verifier-lite", {"claude": "failed", "claude-b": "failed", "codex": 20.0},
            local_scores={}, prefer=pref,
        )
        self.assertEqual(picked["harness"], "codex")

    def test_explicit_preferred_model_waives_band_while_seat_and_model_override_keep_band(self):
        cfg = self._load(
            "seats:\n"
            "  claude: {kind: claude}\n"
            "  codex: {kind: codex}\n"
            "  gpu: {kind: cmd, local: true, capacity: 2}\n"
            "models:\n"
            "  - {model: claude-haiku-5-5, index: 25, seats: [claude]}\n"
            "  - {model: claude-fable-5-2, index: 62, seats: [claude]}\n"
            "  - {model: gpt-6.2-sol, index: 52, seats: [codex]}\n"
            "  - {model: gpu-huge, index: 60, seats: [gpu]}\n"
            "roles:\n"
            "  verifier-lite: {min: 48, max: 55, writes: false}\n"
            "lenses:\n"
            "  deslop:\n"
            "    prefer: [claude-haiku-5-5]\n"
        )
        scores = {"claude": 10.0, "codex": 50.0}
        pref = thebees_config.prefer_for(cfg, "verifier-lite", "deslop")
        picked = thebees_config.choose(cfg, "verifier-lite", scores, prefer=pref)
        self.assertEqual(picked["model"], "claude-haiku-5-5")
        # Naming seat `claude` without a model in [48, 55] does not waive band max/min.
        picked_by_seat = thebees_config.choose(cfg, "verifier-lite", scores, prefer=["claude"])
        self.assertEqual(picked_by_seat["harness"], "codex")
        # Explicit --model override ignores `prefer` so out-of-band preferred seats are not picked.
        picked_override = thebees_config.choose(
            cfg, "verifier-lite", scores, model_override="gpt-6.2-sol", prefer=pref,
        )
        self.assertEqual(picked_override["harness"], "codex")
        # Explicitly preferred local model above band max is admitted.
        picked_local_max = thebees_config.choose(
            cfg, "verifier-lite", scores, local_scores={"gpu": 100.0}, prefer=["gpu-huge"],
        )
        self.assertEqual(picked_local_max["harness"], "gpu")
        self.assertEqual(picked_local_max["model"], "gpu-huge")

    def test_pick_auto_admits_preferred_local_seat_only_for_that_lens(self):
        cfg = self._load(
            "seats:\n"
            "  codex: {kind: codex}\n"
            "  omp-studio: {kind: omp, local: true, profile: studio, capacity: 4}\n"
            "  omp-other: {kind: omp, local: true, profile: other, capacity: 4}\n"
            "models:\n"
            "  - {model: gpt-6.2-sol, index: 52, seats: [codex]}\n"
            "  - {model: studio/ds41, index: 29, seats: [omp-studio]}\n"
            "  - {model: studio/tiny, index: 20, seats: [omp-studio]}\n"
            "  - {model: other/m, index: 35, seats: [omp-other]}\n"
            "roles:\n"
            "  verifier-lite: {min: 48, max: 55, writes: false}\n"
            "lenses:\n"
            "  deslop:\n"
            "    prefer: [omp-studio]\n"
        )
        r = fakeredis.FakeRedis(decode_responses=True)
        now = datetime.datetime(2026, 12, 10, 12, 0)
        rows = [
            {"seat": "omp-studio", "score": 100.0, "reason": "", "models": ["studio/ds41", "studio/tiny"]},
            {"seat": "omp-other", "score": 100.0, "reason": "", "models": ["other/m"]},
        ]
        deslop_args = types.SimpleNamespace(
            room="r", agent="v1", harness=None, model=None, effort=None,
            role="verifier-lite", track="t", lens_label="deslop", lens_needs_tools=True,
        )
        exec_args = types.SimpleNamespace(
            room="r", agent="v2", harness=None, model=None, effort=None,
            role="verifier-lite", track="t", lens_label="executor", lens_needs_tools=True,
        )
        with mock.patch("thebees.local.status", return_value=rows):
            picked_deslop = spawn.pick_auto(cfg, deslop_args, r, now, None, {"codex": 50.0})
            picked_exec = spawn.pick_auto(cfg, exec_args, r, now, None, {"codex": 50.0})
        self.assertEqual(picked_deslop["harness"], "omp-studio")
        self.assertEqual(picked_exec["harness"], "codex")
        # If omp-studio is down, deslop falls back to codex (never picks un-preferred omp-other).
        down_rows = [
            {"seat": "omp-studio", "score": None, "reason": "down", "models": ["studio/ds41"]},
            {"seat": "omp-other", "score": 100.0, "reason": "", "models": ["other/m"]},
        ]
        with mock.patch("thebees.local.status", return_value=down_rows):
            picked_fallback = spawn.pick_auto(cfg, deslop_args, r, now, None, {"codex": 50.0})
        self.assertEqual(picked_fallback["harness"], "codex")

    def test_model_specific_prefer_blocks_unpreferred_sibling_and_respects_local_below(self):
        cfg = self._load(
            "seats:\n"
            "  codex: {kind: codex}\n"
            "  gpu: {kind: cmd, local: true, capacity: 2}\n"
            "  other-gpu: {kind: cmd, local: true, capacity: 2}\n"
            "models:\n"
            "  - {model: gpt-6.2-sol, index: 52, seats: [codex]}\n"
            "  - {model: studio/big, index: 50, seats: [gpu], roles: [simple]}\n"
            "  - {model: studio/tiny, index: 20, seats: [gpu]}\n"
            "  - {model: other/m, index: 35, seats: [other-gpu]}\n"
            "roles:\n"
            "  simple: {min: 24, max: 40}\n"
            "  verifier-lite: {min: 48, max: 55, writes: false}\n"
            "lenses:\n"
            "  deslop:\n"
            "    prefer: [studio/big]\n"
        )
        pref = thebees_config.prefer_for(cfg, "verifier-lite", "deslop")
        # studio/big is restricted to roles: [simple], so gpu must NOT be admitted for verifier-lite via studio/tiny.
        self.assertEqual(thebees_config.prefer_local_seats(cfg, pref, role="verifier-lite"), set())
        r = fakeredis.FakeRedis(decode_responses=True)
        now = datetime.datetime(2026, 12, 10, 12, 0)
        rows = [
            {"seat": "gpu", "score": 100.0, "reason": "", "models": ["studio/big", "studio/tiny"]},
            {"seat": "other-gpu", "score": 100.0, "reason": "", "models": ["other/m"]},
        ]
        args = types.SimpleNamespace(
            room="r", agent="v1", harness=None, model=None, effort=None,
            role="verifier-lite", track="t", lens_label="deslop", lens_needs_tools=True,
        )
        with mock.patch("thebees.local.status", return_value=rows):
            picked = spawn.pick_auto(cfg, args, r, now, None, {"codex": 50.0})
        self.assertEqual(picked["harness"], "codex")
        # Above local.below, choose admits preferred local seat only and blocks un-preferred other-gpu.
        picked_below_pref = thebees_config.choose(
            cfg, "verifier-lite", {"codex": 50.0},
            local_scores={"gpu": 100.0, "other-gpu": 100.0}, local_below=20.0, prefer=["studio/tiny"],
        )
        self.assertEqual(picked_below_pref["harness"], "gpu")
        self.assertEqual(picked_below_pref["model"], "studio/tiny")
        picked_below_unpref = thebees_config.choose(
            cfg, "verifier-lite", {"codex": 50.0},
            local_scores={"gpu": 100.0, "other-gpu": 100.0}, local_below=20.0, prefer=[],
        )
        self.assertEqual(picked_below_unpref["harness"], "codex")
        # Explicit --model suppresses prefer in choose_local too, and a seat name does not match a local model with the same name.
        shared_cfg = self._load(
            "seats:\n"
            "  a: {kind: cmd, local: true, capacity: 2}\n"
            "  b: {kind: cmd, local: true, capacity: 2}\n"
            "models:\n"
            "  - {model: shared, index: 30, seats: [a, b]}\n"
            "roles:\n"
            "  verifier-lite: {min: 48, max: 55, writes: false}\n"
        )
        picked_local_override = thebees_config.choose_local(
            shared_cfg, "verifier-lite", {"a": 10.0, "b": 100.0},
            model="shared", prefer=["a"],
        )
        self.assertEqual(picked_local_override["harness"], "b")
        same_name_cfg = self._load(
            "seats:\n"
            "  x: {kind: codex}\n"
            "  gpu: {kind: cmd, local: true, capacity: 2}\n"
            "models:\n"
            "  - {model: gpt-6.2-sol, index: 52, seats: [x]}\n"
            "  - {model: x, index: 30, seats: [gpu]}\n"
            "  - {model: gpu-explicit, index: 35, seats: [gpu]}\n"
            "roles:\n"
            "  verifier-lite: {min: 48, max: 55, writes: false}\n"
            "lenses:\n"
            "  deslop:\n"
            "    prefer: [x, gpu-explicit]\n"
        )
        picked_same_name = thebees_config.choose(
            same_name_cfg, "verifier-lite", {"x": "throttled"},
            local_scores={"gpu": 100.0}, prefer=["x", "gpu-explicit"], prefer_only_seats={"gpu"},
        )
        self.assertEqual(picked_same_name["model"], "gpu-explicit")

    def test_headroom_seats_in_band_prefetch_and_pick_forward_lens_prefer(self):
        from thebees import headroom as thebees_headroom
        cfg = self._load(
            "seats:\n"
            "  claude: {kind: claude}\n"
            "  codex: {kind: codex}\n"
            "  gpu: {kind: cmd, local: true, capacity: 2}\n"
            "models:\n"
            "  - {model: claude-haiku-5-5, index: 25, seats: [claude]}\n"
            "  - {model: gpt-6.2-sol, index: 52, seats: [codex]}\n"
            "  - {model: local-m, index: 29, seats: [gpu]}\n"
            "roles:\n"
            "  verifier-lite: {min: 48, max: 55, writes: false}\n"
            "lenses:\n"
            "  deslop:\n"
            "    prefer: [gpu]\n"
            "  simplifier:\n"
            "    prefer: [claude-haiku-5-5]\n"
            "headroom: {}\n"
        )
        # Out-of-band preferred cloud model is included in seats_in_band and prefetch_scores reads its meter.
        self.assertEqual(
            thebees_headroom.seats_in_band(cfg, "verifier-lite", prefer=["claude-haiku-5-5"]),
            {"claude", "codex"},
        )
        self.assertEqual(thebees_headroom.seats_in_band(cfg, "verifier-lite"), {"codex"})
        seen_seats = []

        def fake_scores(_cfg, seats=None):
            seen_seats.append(set(seats or ()))
            return {"claude": "throttled", "codex": 40.0}

        r = fakeredis.FakeRedis(decode_responses=True)
        pref_args = types.SimpleNamespace(
            room="r", harness=None, model=None, role="verifier-lite",
            lens_label="simplifier", lens_needs_tools=False,
        )
        with mock.patch("thebees.headroom.scores", side_effect=fake_scores):
            scores = spawn.prefetch_scores(cfg, pref_args, r)
        self.assertEqual(seen_seats, [{"claude", "codex"}])
        self.assertEqual(scores["claude"], "throttled")
        # headroom.pick honors --lens both with and without a room.
        rows = [{"seat": "gpu", "score": 100.0, "reason": "", "models": ["local-m"]}]
        with mock.patch("thebees.headroom.scores", return_value={"codex": 50.0}), \
             mock.patch("thebees.local.status", return_value=rows):
            no_room_deslop = thebees_headroom.pick(cfg, "verifier-lite", r, lens="deslop")
            no_room_exec = thebees_headroom.pick(cfg, "verifier-lite", r, lens="executor")
            with_room_deslop = thebees_headroom.pick(cfg, "verifier-lite", r, room="r", lens="deslop")
        self.assertEqual(no_room_deslop["harness"], "gpu")
        self.assertEqual(no_room_exec["harness"], "codex")
        self.assertEqual(with_room_deslop["harness"], "gpu")
        # CLI `thebees headroom --pick verifier-lite --lens deslop` forwards lens to pick().
        buf = io.StringIO()
        cli_args = types.SimpleNamespace(
            action=None, pick="verifier-lite", lens="deslop", room=None, room_given=False,
            track=None, url="redis://localhost:6379/0", json=False, scores=False,
        )
        with mock.patch("thebees.config.load", return_value=cfg), \
             mock.patch("thebees.headroom.connect_if_local", return_value=r), \
             mock.patch("thebees.headroom.scores", return_value={"codex": 50.0}), \
             mock.patch("thebees.local.status", return_value=rows), \
             contextlib.redirect_stdout(buf):
            rc = thebees_headroom.run(cli_args)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["harness"], "gpu")


class LegacyMigrationTest(unittest.TestCase):
    def test_migrate_legacy_claude_flags_adds_thebees_only_to_allowed_tools(self):
        from thebees import config as cfg_mod, worker

        spaced = ["--permission-mode", "acceptEdits", "--allowedTools", "Bash(git:*)", "Bash(swarm:*)", "--verbose"]
        migrated = cfg_mod.migrate_legacy_claude_flags(spaced)
        self.assertEqual(
            migrated,
            ["--permission-mode", "acceptEdits", "--allowedTools", "Bash(git:*)", "Bash(swarm:*)", "Bash(thebees:*)", "--verbose"],
        )
        self.assertEqual(cfg_mod.migrate_legacy_claude_flags(migrated), migrated)

        eq = ["--allowedTools=Bash(git:*),Bash(swarm:*)"]
        self.assertEqual(cfg_mod.migrate_legacy_claude_flags(eq), ["--allowedTools=Bash(git:*),Bash(swarm:*),Bash(thebees:*)"])

        comma_arg = ["--allowedTools", "Bash(git:*),Bash(swarm:*)"]
        self.assertEqual(cfg_mod.migrate_legacy_claude_flags(comma_arg), ["--allowedTools", "Bash(git:*),Bash(swarm:*),Bash(thebees:*)"])

        space_arg = ["--allowedTools", "Read Bash(swarm:*)"]
        self.assertEqual(cfg_mod.migrate_legacy_claude_flags(space_arg), ["--allowedTools", "Read Bash(swarm:*) Bash(thebees:*)"])

        kebab = ["--allowed-tools", "Bash(swarm:*)"]
        self.assertEqual(cfg_mod.migrate_legacy_claude_flags(kebab), ["--allowed-tools", "Bash(swarm:*)", "Bash(thebees:*)"])

        kebab_eq = ["--allowed-tools=Read Bash(swarm:*)"]
        self.assertEqual(cfg_mod.migrate_legacy_claude_flags(kebab_eq), ["--allowed-tools=Read Bash(swarm:*) Bash(thebees:*)"])

        disallowed = ["--disallowedTools", "Bash(swarm:*)"]
        self.assertEqual(cfg_mod.migrate_legacy_claude_flags(disallowed), disallowed)

        nested_paren = ["--allowed-tools", "Bash(echo Bash(swarm:*) example)"]
        self.assertEqual(cfg_mod.migrate_legacy_claude_flags(nested_paren), nested_paren)

        unquoted_nested = ["--allowedTools", "Bash(echo", "Bash(swarm:*)", "example)"]
        self.assertEqual(cfg_mod.migrate_legacy_claude_flags(unquoted_nested), unquoted_nested)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "swarm.yaml")
            with open(cfg_path, "w") as f:
                f.write('claude_flags: \'--allowed-tools "Read Bash(swarm:*)"\'\nseats:\n  c: {kind: claude}\n')
            loaded = cfg_mod.load(cfg_path)
            self.assertEqual(loaded["claude_flags"], ["--allowed-tools", "Read Bash(swarm:*) Bash(thebees:*)"])

            nested_cfg = os.path.join(tmp, "nested.yaml")
            with open(nested_cfg, "w") as f:
                f.write('claude_flags: "--allowedTools Bash(echo Bash(swarm:*) example)"\nseats:\n  c: {kind: claude}\n')
            self.assertEqual(
                cfg_mod.load(nested_cfg)["claude_flags"],
                ["--allowedTools", "Bash(echo", "Bash(swarm:*)", "example)"],
            )

            w = types.SimpleNamespace(
                seat={"kind": "claude"}, model="claude-sonnet-5-5", effort="high",
                claude_flags=[], agent="w1", room="r", url="redis://x", key="k",
                compact_tokens=0, system_prompt=lambda: "SYS",
            )
            with mock.patch.dict(os.environ, {"THEBEES_CLAUDE_FLAGS": '--allowed-tools "Read Bash(swarm:*)"'}):
                argv, _, _ = worker.claude_seat(w, "hi", "")
            self.assertIn("Read Bash(swarm:*) Bash(thebees:*)", argv)

    def test_state_root_uses_legacy_swarm_dir_for_swarm_prefix(self):
        import time
        from pathlib import Path
        from thebees import blocks, headroom, spawn, store, worker

        with tempfile.TemporaryDirectory() as tmp:
            legacy = os.path.join(tmp, "swarm")

            def custom_root(prefix):
                digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:12]
                return os.path.join(tmp, "thebees-prefixes", f"{prefix.lower()}-{digest}")

            roots = {"swarm": legacy, "bus": custom_root("bus"), "team": custom_root("team")}
            for legacy_prefix, root in roots.items():
                env = {"XDG_STATE_HOME": tmp, "THEBEES_KEY_PREFIX": legacy_prefix}
                with mock.patch.dict(os.environ, env, clear=False):
                    os.environ.pop("THEBEES_STATE_DIR", None)
                    # Each prefix gets its own worker state root; `swarm` keeps its pre-migration directory.
                    self.assertEqual(store.state_root(), root)
                    self.assertEqual(
                        store.legacy_state_root(), None if legacy_prefix == "swarm" else legacy,
                    )
                    # Account-wide blocks and headroom caches write to primary and read both primary + legacy.
                    self.assertEqual(store.account_state_root(), os.path.join(tmp, "thebees"))
                    self.assertEqual(store.account_state_roots(), (os.path.join(tmp, "thebees"), legacy))
                    self.assertEqual(headroom.cache_dir(), os.path.join(tmp, "thebees", ".headroom"))
                    self.assertEqual(blocks.Key("seat", "c").path, Path(tmp) / "thebees" / "blocked" / "seat-c.json")
            # Custom-prefix roots are case-safe and never share a directory with a default-prefix room.
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp, "THEBEES_KEY_PREFIX": "Team"}, clear=False):
                os.environ.pop("THEBEES_STATE_DIR", None)
                upper_root = store.state_root()
            self.assertNotEqual(upper_root, custom_root("team"))
            self.assertEqual(os.path.dirname(upper_root), os.path.join(tmp, "thebees-prefixes"))
            self.assertFalse(upper_root.startswith(os.path.join(tmp, "thebees") + os.sep))
            for bad in (".", ".."):
                with mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp, "THEBEES_KEY_PREFIX": bad}, clear=False):
                    os.environ.pop("THEBEES_STATE_DIR", None)
                    with self.assertRaises(SystemExit):
                        store.state_root()
            os.makedirs(legacy, exist_ok=True)
            # Pre-upgrade account blocks and headroom caches under <xdg>/swarm stay visible regardless of prefix.
            now = time.time()
            legacy_block = Path(legacy) / "blocked" / "seat-claude.json"
            legacy_block.parent.mkdir(parents=True, exist_ok=True)
            legacy_block.write_text(
                json.dumps({"code": "billing", "reason": "credit", "created_at": now - 10, "next_probe_at": now + 900, "delay": 900}),
                encoding="utf-8",
            )
            legacy_hr = Path(legacy) / ".headroom" / "claude" / "claude.json"
            legacy_hr.parent.mkdir(parents=True, exist_ok=True)
            legacy_hr.write_text(
                json.dumps({"rate_limits": {"five_hour": {"used_percentage": 83, "resets_at": now + 3600}}}),
                encoding="utf-8",
            )
            for pfx in ("swarm", "thebees"):
                with mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp, "THEBEES_KEY_PREFIX": pfx}, clear=False):
                    os.environ.pop("THEBEES_STATE_DIR", None)
                    os.environ.pop("CLAUDE_CONFIG_DIR", None)
                    found = blocks.find([blocks.Key("seat", "claude")])
                    self.assertIsNotNone(found)
                    self.assertEqual(found[1].code, "billing")
                    reading = headroom.read_claude({"kind": "claude"}, now=now, allow_live=False)
                    self.assertTrue(reading["windows"])
                    self.assertEqual(reading["windows"][0]["used"], 83.0)
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp, "THEBEES_KEY_PREFIX": "swarm"}, clear=False):
                os.environ.pop("THEBEES_STATE_DIR", None)
                self.assertEqual(store.state_root(), legacy)
                self.assertTrue(blocks.remove(blocks.Key("seat", "claude")))
                self.assertFalse(legacy_block.exists())
                self.assertIsNone(blocks.find([blocks.Key("seat", "claude")]))
            # Invalid Redis prefix never breaks headroom tee's best-effort cache save.
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp, "THEBEES_KEY_PREFIX": "bad:value"}, clear=False):
                os.environ.pop("THEBEES_STATE_DIR", None)
                headroom.save_status_line("acct", '{"rate_limits": {"five_hour": {"used_percentage": 10}}}')
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}, clear=False):
                os.environ.pop("THEBEES_STATE_DIR", None)
                os.environ.pop("THEBEES_KEY_PREFIX", None)
                self.assertEqual(store.state_root(), os.path.join(tmp, "thebees"))
            # Restart command parser recognizes every valid invocation, rejects unrelated tools and scripts.
            for cmd in (
                "python -m swarm --room r worker w claude",
                "/opt/bin/swarm --room r worker w claude",
                "/usr/bin/python3 /opt/bin/swarm --room r worker w claude",
                "/usr/bin/python3 -u /opt/bin/thebees --room r worker w claude",
                "/opt/bin/thebees --room r worker w claude",
                "/usr/bin/python3 -m thebees --room r worker w claude",
            ):
                self.assertEqual(spawn._parse_worker_cmd(cmd)["agent"], "w", cmd)
            # `--room worker` is an option value, not the subcommand.
            collision = spawn._parse_worker_cmd("python3 -m swarm --room worker worker alice claude")
            self.assertEqual(
                (collision["room"], collision["agent"], collision["harness"]), ("worker", "alice", "claude"),
            )
            for cmd in (
                "python /repo/runner.py --workspace /work/swarm --room r worker w",
                "python3 -m other_tool /work/swarm --room r worker w",
                "mytool --dir /work/swarm --room r worker w",
                "git -C /work/swarm --room r worker w",
                "python3 -c 'import foo' /work/swarm --room r worker w",
                "python3 -c'import x' /work/swarm --room r worker w",
            ):
                self.assertIsNone(spawn._parse_worker_cmd(cmd), cmd)
            with mock.patch.object(spawn, "_process_env", return_value={"SWARM_KEY_PREFIX": "swarm", "THEBEES_KEY_PREFIX": "bus"}):
                self.assertEqual(spawn._process_effective_prefix(1, is_legacy=True), (True, "swarm"))
                self.assertEqual(spawn._process_effective_prefix(1, is_legacy=False), (True, "bus"))
            with mock.patch.object(spawn, "_process_env", return_value={}):
                self.assertEqual(spawn._process_effective_prefix(1, is_legacy=True), (True, "swarm"))
                self.assertEqual(spawn._process_effective_prefix(1, is_legacy=False), (True, "thebees"))
            # A `ps -Eww` output that repeats only the command line (no env) is unknown, not the default prefix.
            command = "/usr/bin/python3 -X utf8=1 -m thebees --room r worker w cmd"
            with mock.patch("builtins.open", side_effect=OSError), \
                    mock.patch.object(spawn, "_process_command", return_value=command), \
                    mock.patch.object(spawn.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=command)):
                self.assertIsNone(spawn._process_env(4242))
            with mock.patch("builtins.open", side_effect=OSError), \
                    mock.patch.object(spawn, "_process_command", return_value=command), \
                    mock.patch.object(
                        spawn.subprocess, "run",
                        return_value=mock.Mock(returncode=0, stdout=command + " redis://h/0?db=0"),
                    ):
                self.assertIsNone(spawn._process_env(4242))
            with mock.patch("builtins.open", side_effect=OSError), \
                    mock.patch.object(spawn, "_process_command", return_value=command), \
                    mock.patch.object(
                        spawn.subprocess, "run",
                        return_value=mock.Mock(returncode=0, stdout=command + "  THEBEES_KEY_PREFIX=team FOO=bar"),
                    ):
                self.assertEqual(spawn._process_env(4242), {"THEBEES_KEY_PREFIX": "team", "FOO": "bar"})
            # A rolled room is followed when r is passed.
            fake_r = mock.Mock()
            fake_r.hget.return_value = None
            legacy_pid = os.path.join(tmp, "legacy", "new", "w.pid")
            os.makedirs(os.path.dirname(legacy_pid))
            with open(legacy_pid, "w") as handle:
                handle.write("4242")
            with mock.patch.object(store, "legacy_state_root", return_value=os.path.join(tmp, "legacy")), \
                    mock.patch.object(spawn, "_pid_alive", return_value=True), \
                    mock.patch.object(spawn, "_process_command", return_value="python -m swarm --room old worker w cmd"), \
                    mock.patch.object(spawn, "_process_effective_prefix", return_value=(True, "thebees")), \
                    mock.patch.object(store, "moved_to", return_value="new"):
                self.assertEqual(spawn.find_legacy_worker_pid("new", "w", "thebees", r=fake_r), (legacy_pid, 4242))
                self.assertEqual(spawn.find_legacy_worker_pid("new", "w", "thebees"), (None, None))
            # A pre-fix `thebees` worker under <xdg>/swarm is verified through THEBEES_KEY_PREFIX.
            os.makedirs(os.path.join(tmp, "legacy2", "r"))
            with open(os.path.join(tmp, "legacy2", "r", "w.pid"), "w") as handle:
                handle.write("4242")
            with mock.patch.object(store, "legacy_state_root", return_value=os.path.join(tmp, "legacy2")), \
                    mock.patch.object(spawn, "_pid_alive", return_value=True), \
                    mock.patch.object(spawn, "_process_command", return_value="python -m thebees --room r worker w cmd"), \
                    mock.patch.object(
                        spawn, "_process_effective_prefix",
                        side_effect=lambda pid, is_legacy: (True, "team" if not is_legacy else "swarm"),
                    ):
                self.assertEqual(
                    spawn.find_legacy_worker_pid("r", "w", "team"),
                    (os.path.join(tmp, "legacy2", "r", "w.pid"), 4242),
                )
            # Restart refuses cross-prefix PIDs (e.g. bus restart targeting a legacy swarm worker).
            with mock.patch.object(spawn, "_process_command", return_value="python -m swarm --room r worker w claude"), \
                    mock.patch.object(spawn, "_process_effective_prefix", return_value=(True, "swarm")):
                with mock.patch.dict(os.environ, {"THEBEES_KEY_PREFIX": "bus"}, clear=False):
                    ok, _, err = spawn._verify_worker_pid(fake_r, 4242, "r", "w")
                    self.assertFalse(ok)
                    self.assertIn("key prefix 'swarm'", err)

                with mock.patch.dict(os.environ, {"THEBEES_KEY_PREFIX": "swarm"}, clear=False):
                    ok, _, err = spawn._verify_worker_pid(fake_r, 4242, "r", "w")
                    self.assertTrue(ok, err)
            with mock.patch.object(spawn, "_process_command", return_value="/opt/bin/thebees --room r worker w claude"), \
                    mock.patch.object(spawn, "_process_effective_prefix", return_value=(True, "team")), \
                    mock.patch.dict(os.environ, {"THEBEES_KEY_PREFIX": "bus"}, clear=False):
                ok, _, err = spawn._verify_worker_pid(fake_r, 4242, "r", "w")
                self.assertFalse(ok)
                self.assertIn("key prefix 'team'", err)
            # Unknown environment fails closed unless Redis recorded this exact pid.
            with mock.patch.object(spawn, "_process_command", return_value="/opt/bin/thebees --room r worker w claude"), \
                    mock.patch.object(spawn, "_process_effective_prefix", return_value=(False, None)), \
                    mock.patch.dict(os.environ, {"THEBEES_KEY_PREFIX": "bus"}, clear=False):
                ok, _, err = spawn._verify_worker_pid(fake_r, 4242, "r", "w")
                self.assertFalse(ok)
                self.assertIn("cannot confirm", err)
                fake_r.hget.return_value = "4242"
                ok, _, err = spawn._verify_worker_pid(fake_r, 4242, "r", "w")
                self.assertTrue(ok, err)
                fake_r.hget.return_value = None
            # Legacy SWARM_AGENT is honored for worker scoping, and base_env exports both THEBEES_* and SWARM_*.
            with mock.patch.dict(os.environ, {"SWARM_AGENT": "w-old"}, clear=False):
                os.environ.pop("THEBEES_AGENT", None)
                self.assertEqual(store.worker_agent_env(), "w-old")
                self.assertEqual(spawn.refuse_if_worker("restart"), 2)
            w = types.SimpleNamespace(seat={"kind": "cmd"}, agent="w1", room="r", url="redis://127.0.0.1:6379/0")
            env_out = worker.base_env(w, "sid-1")
            self.assertEqual(env_out["THEBEES_AGENT"], "w1")
            self.assertEqual(env_out["SWARM_AGENT"], "w1")
            self.assertEqual(env_out["SWARM_ROOM"], "r")
            self.assertEqual(env_out["SWARM_SESSION"], "sid-1")

    def test_custom_prefix_state_root_fits_name_max(self):
        from thebees import store

        prefix = "p" * 250
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp, "THEBEES_KEY_PREFIX": prefix}, clear=False):
            os.environ.pop("THEBEES_STATE_DIR", None)
            root = store.state_root()
            digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:12]
            self.assertEqual(os.path.basename(root), f"{prefix[:64]}-{digest}")
            self.assertLessEqual(len(os.path.basename(root)), 77)
            os.makedirs(root, exist_ok=True)
            self.assertTrue(os.path.isdir(root))

    def test_ratings_lenses_and_settings_fall_back_to_legacy_swarm_config(self):
        from thebees import lenses, ratings, settings

        with tempfile.TemporaryDirectory() as tmp:
            legacy_cfg = os.path.join(tmp, ".config", "swarm")
            os.makedirs(os.path.join(legacy_cfg, "lenses"))
            legacy_ratings = os.path.join(legacy_cfg, "ratings.json")
            legacy_board = os.path.join(legacy_cfg, "board.json")
            with open(legacy_ratings, "w") as f:
                f.write('{"models": {}}\n')
            with open(legacy_board, "w") as f:
                f.write('{"bell": true}\n')

            with mock.patch.dict(os.environ, {"HOME": tmp}, clear=False):
                for key in ("THEBEES_RATINGS", "THEBEES_LENSES_DIR", "THEBEES_BOARD_SETTINGS"):
                    os.environ.pop(key, None)
                self.assertEqual(ratings.default_path(), legacy_ratings)
                self.assertEqual(ratings.write_path(), os.path.join(tmp, ".config", "thebees", "ratings.json"))
                self.assertEqual(lenses._user_lenses_dir(), os.path.join(legacy_cfg, "lenses"))
                self.assertEqual(settings.default_path(), legacy_board)

                # Once primary paths exist, they take precedence over legacy.
                primary_cfg = os.path.join(tmp, ".config", "thebees")
                os.makedirs(os.path.join(primary_cfg, "lenses"))
                primary_ratings = os.path.join(primary_cfg, "ratings.json")
                primary_board = os.path.join(primary_cfg, "board.json")
                with open(primary_ratings, "w") as f:
                    f.write('{"models": {}}\n')
                with open(primary_board, "w") as f:
                    f.write('{"bell": false}\n')
                self.assertEqual(ratings.default_path(), primary_ratings)
                self.assertEqual(lenses._user_lenses_dir(), os.path.join(primary_cfg, "lenses"))
                self.assertEqual(settings.default_path(), primary_board)

                # Distinct custom lenses across primary and legacy dirs are both resolved and listed; primary wins on collision.
                with open(os.path.join(legacy_cfg, "lenses", "legacy-only.md"), "w") as f:
                    f.write("---\nneeds_tools: false\nmin_role: verifier-lite\nphase: diff\n---\nLegacy lens body\n")
                with open(os.path.join(legacy_cfg, "lenses", "shared.md"), "w") as f:
                    f.write("---\nneeds_tools: false\nmin_role: verifier-lite\nphase: diff\n---\nLegacy shared\n")
                with open(os.path.join(primary_cfg, "lenses", "new-only.md"), "w") as f:
                    f.write("---\nneeds_tools: true\nmin_role: verifier\nphase: diff\n---\nNew lens body\n")
                with open(os.path.join(primary_cfg, "lenses", "shared.md"), "w") as f:
                    f.write("---\nneeds_tools: true\nmin_role: verifier\nphase: diff\n---\nPrimary shared\n")
                with open(os.path.join(legacy_cfg, "lenses", "broken.md"), "w") as f:
                    f.write("---\nneeds_tools: false\nmin_role: verifier-lite\nphase: diff\n---\nLegacy valid\n")
                with open(os.path.join(primary_cfg, "lenses", "broken.md"), "w") as f:
                    f.write("---\nneeds_tools: not-a-bool\n---\nBroken primary\n")

                self.assertEqual(lenses.resolve_lens("legacy-only").body.strip(), "Legacy lens body")
                self.assertEqual(lenses.resolve_lens("new-only").body.strip(), "New lens body")
                self.assertEqual(lenses.resolve_lens("shared").body.strip(), "Primary shared")
                with self.assertRaises(lenses.LensError):
                    lenses.resolve_lens("broken")
                listed = {row["name"]: row for row in lenses.list_lenses()}
                self.assertIn("legacy-only", listed)
                self.assertIn("new-only", listed)
                self.assertIn("shared", listed)
                self.assertIn(os.path.realpath(os.path.join(primary_cfg, "lenses", "shared.md")), listed["shared"]["description"])
                self.assertNotIn("broken", listed)

                # Empty primary lens body fails closed instead of falling back or injecting an empty prompt.
                with open(os.path.join(legacy_cfg, "lenses", "empty-body.md"), "w") as f:
                    f.write("---\nneeds_tools: false\nmin_role: verifier-lite\nphase: diff\n---\nLegacy body\n")
                with open(os.path.join(primary_cfg, "lenses", "empty-body.md"), "w") as f:
                    f.write("---\nneeds_tools: false\n---\n")
                with self.assertRaises(lenses.LensError):
                    lenses.resolve_lens("empty-body")
                self.assertNotIn("empty-body", {row["name"] for row in lenses.list_lenses()})

                # Inaccessible config/ratings/settings are returned (not silently treated as absent).
                real_stat = os.stat
                def deny_legacy(p, *a, **kw):
                    if str(p) == legacy_ratings:
                        raise PermissionError(13, "denied", str(p))
                    return real_stat(p, *a, **kw)
                os.unlink(primary_ratings)
                with mock.patch("os.stat", side_effect=deny_legacy):
                    self.assertEqual(ratings.default_path(), legacy_ratings)

                # Unreadable primary lenses directory fails closed instead of falling back to legacy.
                primary_lenses = os.path.join(primary_cfg, "lenses")
                real_open = os.open
                def deny_lenses_dir(p, *a, **kw):
                    if os.path.realpath(str(p)) == os.path.realpath(primary_lenses):
                        raise PermissionError(13, "denied", str(p))
                    return real_open(p, *a, **kw)
                with mock.patch("os.open", side_effect=deny_lenses_dir):
                    with self.assertRaises(lenses.LensError):
                        lenses.resolve_lens("legacy-only")
                    with self.assertRaises(lenses.LensError):
                        lenses.list_lenses()

                # Unexpected parse error (e.g. non-string YAML key) closes the opened directory fd without leaking.
                bad_dir = os.path.join(tmp, "bad-lenses")
                os.makedirs(bad_dir)
                with open(os.path.join(bad_dir, "bad.md"), "w") as f:
                    f.write("---\n1: bad\n---\nbody\n")
                opened_fds, closed_fds = [], []
                orig_open, orig_close = os.open, os.close

                def track_open(path, flags, *a, **kw):
                    fd = orig_open(path, flags, *a, **kw)
                    if flags & os.O_DIRECTORY:
                        opened_fds.append(fd)
                    return fd

                def track_close(fd):
                    closed_fds.append(fd)
                    return orig_close(fd)

                with mock.patch("os.open", side_effect=track_open), mock.patch("os.close", side_effect=track_close):
                    with self.assertRaises(TypeError):
                        lenses.list_lenses(lenses_dir=bad_dir)
                self.assertTrue(opened_fds)
                self.assertEqual(set(opened_fds), set(closed_fds))

    def test_inaccessible_config_and_nested_claude_flag_migration(self):
        import io
        import shlex
        from thebees import cli, setup as thebees_setup

        # Nested Bash(...) expressions spanning tokens must not receive inline insertions; idempotent across passes.
        nested = shlex.split("--allowedTools Bash(echo -n hello),Bash(swarm:*),Bash(git status) --allowedTools Bash(swarm:*)")
        pass1 = thebees_config.migrate_legacy_claude_flags(nested)
        pass2 = thebees_config.migrate_legacy_claude_flags(pass1)
        self.assertEqual(pass1, pass2)
        self.assertIn("Bash(thebees:*)", pass1)
        self.assertIn("hello),Bash(swarm:*),Bash(git", pass1)

        # Inaccessible config raises SystemExit in read_file, fails doctor with exists=True, and blocks init overwrite.
        with tempfile.TemporaryDirectory() as tmp:
            primary_cfg = os.path.join(tmp, ".config", "thebees", "config.yaml")
            legacy_cfg = os.path.join(tmp, ".config", "swarm", "config.yaml")
            os.makedirs(os.path.dirname(legacy_cfg), exist_ok=True)
            with open(legacy_cfg, "w") as f:
                f.write("seats:\n  cmd: {kind: cmd}\n")

            real_stat = os.stat
            real_open = open

            def deny_primary_stat(p, *a, **kw):
                if str(p) == primary_cfg:
                    raise PermissionError(13, "denied", str(p))
                return real_stat(p, *a, **kw)

            def deny_primary_open(p, *a, **kw):
                if str(p) == primary_cfg:
                    raise PermissionError(13, "denied", str(p))
                return real_open(p, *a, **kw)

            with mock.patch.dict(os.environ, {"HOME": tmp}, clear=False):
                os.environ.pop("THEBEES_CONFIG", None)
                with mock.patch("os.stat", side_effect=deny_primary_stat), \
                        mock.patch("builtins.open", side_effect=deny_primary_open):
                    self.assertEqual(thebees_config.config_path(), primary_cfg)
                    with self.assertRaises(SystemExit):
                        thebees_config.read_file(primary_cfg)
                    out = io.StringIO()
                    with mock.patch.object(cli.store, "connect", side_effect=OSError("no redis")), \
                            mock.patch("sys.stdout", out):
                        rc = cli.cmd_doctor(types.SimpleNamespace(url="redis://127.0.0.1:1/0", json=True))
                    self.assertEqual(rc, 1)
                    report = json.loads(out.getvalue())
                    self.assertTrue(report["config"]["exists"])
                    self.assertFalse(report["config"]["ok"])

                # With primary absent and legacy stat denied, init treats legacy as existing (does not overwrite).
                def deny_legacy_stat(p, *a, **kw):
                    if str(p) == legacy_cfg:
                        raise PermissionError(13, "denied", str(p))
                    return real_stat(p, *a, **kw)

                with mock.patch("os.stat", side_effect=deny_legacy_stat):
                    self.assertEqual(thebees_config.config_path(), legacy_cfg)
                    self.assertTrue(thebees_config._path_present(legacy_cfg))
                    args = types.SimpleNamespace(
                        force=False, link_skills=False, codex_rule=False,
                        skills_dir=None, uninstall_codex_rule=False,
                    )
                    err = io.StringIO()
                    with mock.patch.object(thebees_setup, "detected_harnesses", return_value=[]), \
                            mock.patch.object(thebees_setup.swarm_alias, "install_swarm_alias", return_value=None), \
                            mock.patch("sys.stderr", err):
                        rc = thebees_setup.run_init(args)
                    self.assertEqual(rc, 1)
                    self.assertIn("already exists", err.getvalue())
                    self.assertFalse(os.path.exists(primary_cfg))


class BandModelTieBreakTest(unittest.TestCase):
    def test_band_model_breaks_index_ties_by_cheapest_task_usd(self):
        cfg = {
            "roles": {"verifier": {"min": 54, "max": 62, "writes": False}},
            "seats": {"agy-worker": {"kind": "agy"}},
            "models": [
                {"model": "gemini-4-carbon-high", "index": 55, "seats": ["agy-worker"]},
                {"model": "gemini-helium-xhigh", "index": 55, "seats": ["agy-worker"]},
            ],
        }
        known = thebees_config.ratings.Ratings(models={
            "gemini-4-carbon": {"high": thebees_config.ratings.Rating(55, 8.80)},
            "gemini-helium": {"xhigh": thebees_config.ratings.Rating(55, 3.80)},
        })
        with mock.patch.object(thebees_config.ratings, "load", return_value=known):
            picked = thebees_config.band_model(cfg, "verifier", "agy-worker")
        self.assertEqual(picked["model"], "gemini-helium-xhigh")


if __name__ == "__main__":
    unittest.main()
