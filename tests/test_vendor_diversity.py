"""Tests for vendor diversity in seat picking, model role allowlists, and `thebees headroom --pick`."""
import datetime
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from thebees import blocks, headroom, local, spawn, store
from thebees import config as thebees_config

try:
    from tests.probe_server import ProbeServer
    from tests.test_worker_e2e import SRC, URL, ThebeesE2E, redis_up
except ModuleNotFoundError:
    from probe_server import ProbeServer
    from test_worker_e2e import SRC, URL, ThebeesE2E, redis_up


BASE_CFG = {
    "seats": {
        "claude-a": {"kind": "claude", "pool": "acct-a"},
        "omp-a": {"kind": "omp", "pool": "acct-a"},
        "claude-b": {"kind": "claude", "pool": "acct-b"},
        "codex": {"kind": "codex", "pool": "codex"},
        "agy": {"kind": "agy", "pool": "agy"},
        "agy-claude": {"kind": "agy", "pool": "agy-claude"},
        "gpu": {"kind": "omp", "local": True, "profile": "local", "pool": "gpu-box", "capacity": 4},
        "cmd": {"kind": "cmd"},
    },
    "models": [
        {"model": "claude-opus-5-5", "index": 58, "seats": ["claude-a", "claude-b", "agy-claude"]},
        {"model": "gpt-6-astra", "index": 58, "seats": ["codex"]},
        {"model": "gemini-4-neon-high", "index": 58, "seats": ["agy"]},
        {"model": "claude-sonnet-5-5", "index": 52, "seats": ["claude-a", "omp-a", "claude-b"]},
        {"model": "gpt-6-sol", "index": 52, "seats": ["codex"]},
        {"model": "gpu-box/deepseek-v4", "index": 52, "seats": ["gpu"]},
    ],
    "roles": {
        "worker": {"min": 41, "max": 55},
        "deep": {"min": 56, "max": 62},
        "verifier": {"min": 56, "max": 62, "writes": False},
    },
    "unknown_score": 0.0,
    "spread_penalty": 10.0,
    "vendor_penalty": 5.0,
    "verifier_vendor_penalty": 40.0,
    "pareto_weight": 0.0,
    "pareto_margin": 5.0,
    "local": {"roles": [], "hours": [], "days": frozenset(), "below": None},
}


class ScratchEnvMixin:
    """Isolate HOME, CODEX_HOME, CLAUDE_CONFIG_DIR, THEBEES_STATE_DIR, THEBEES_RATINGS, and strip worker vars."""

    def setup_scratch_env(self):
        self.scratch = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.scratch, True)
        self.home = os.path.join(self.scratch, "home")
        self.codex = os.path.join(self.scratch, "codex")
        self.claude_dir = os.path.join(self.scratch, "claude")
        self.state = os.path.join(self.scratch, "state")
        for d in (self.home, self.codex, self.claude_dir, self.state):
            os.makedirs(d, exist_ok=True)
        self.ratings_path = os.path.join(self.scratch, "no-ratings.json")
        self.patch_env = mock.patch.dict(
            os.environ,
            {
                "HOME": self.home,
                "CODEX_HOME": self.codex,
                "CLAUDE_CONFIG_DIR": self.claude_dir,
                "THEBEES_STATE_DIR": self.state,
                "THEBEES_RATINGS": self.ratings_path,
            },
        )
        self.patch_env.start()
        self.addCleanup(self.patch_env.stop)

    def clean_subproc_env(self, extra=None):
        env = {
            k: v for k, v in os.environ.items()
            if k not in (
                "THEBEES_AGENT", "THEBEES_ROOM", "THEBEES_CONFIG", "THEBEES_COORDINATOR", "THEBEES_SESSION",
                "SWARM_AGENT", "SWARM_ROOM", "SWARM_CONFIG", "SWARM_COORDINATOR", "SWARM_SESSION",
            )
        }
        env.update(
            HOME=self.home,
            CODEX_HOME=self.codex,
            CLAUDE_CONFIG_DIR=self.claude_dir,
            THEBEES_STATE_DIR=self.state,
            THEBEES_RATINGS=self.ratings_path,
            THEBEES_REDIS_URL=URL,
            PYTHONPATH=os.pathsep.join(p for p in (SRC, os.environ.get("PYTHONPATH", "")) if p),
        )
        if extra:
            env.update(extra)
        return env


class VendorFunctionTest(unittest.TestCase):
    """Item 1: vendor from model name, else seat kind, and local is its own vendor."""

    def test_model_prefixes_determine_cloud_vendor_across_seat_kinds(self):
        self.assertEqual(thebees_config.vendor(BASE_CFG, "claude-a", "claude-opus-5-5"), "anthropic")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "agy-claude", "claude-opus-5-5"), "anthropic")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "omp-a", "anthropic/claude-sonnet-5-5"), "anthropic")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "codex", "gpt-*-sol"), "openai")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "codex", "gpt-6.2-astra"), "openai")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "omp-a", "openai/gpt-5"), "openai")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "agy", "gemini-4-neon-high"), "google")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "omp-a", "google/gemini-2.5-pro"), "google")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "claude-a", "Claude-Sonnet-5-5"), "anthropic")

    def test_unknown_model_or_none_falls_back_to_the_seat_kinds_vendor(self):
        self.assertEqual(thebees_config.vendor(BASE_CFG, "omp-a", "deepseek/deepseek-v4"), "omp")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "cmd", "smart-1"), "cmd")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "claude-a", "opus"), "anthropic")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "codex", None), "openai")
        self.assertEqual(thebees_config.vendor(BASE_CFG, "agy", ""), "google")

    def test_local_seat_is_always_its_own_vendor(self):
        cfg = {
            "seats": {
                "gpu-omp": {"kind": "omp", "local": True, "profile": "local"},
                "gpu-codex": {"kind": "codex", "local": True, "endpoint": "http://127.0.0.1:8080"},
                "gpu-claude": {"kind": "claude", "local": True, "endpoint": "http://127.0.0.1:8080"},
            },
        }
        self.assertEqual(thebees_config.vendor(cfg, "gpu-omp", "gpu-box/deepseek-v4"), "local")
        self.assertEqual(thebees_config.vendor(cfg, "gpu-codex", "gpt-oss-120b"), "local")
        self.assertEqual(thebees_config.vendor(cfg, "gpu-claude", "claude-local-1"), "local")


class PenaltySettingsTest(ScratchEnvMixin, unittest.TestCase):
    """Items 2, 3, 6: config loading and validation of vendor_penalty and verifier_vendor_penalty."""

    def setUp(self):
        self.setup_scratch_env()

    def load(self, extra=""):
        path = os.path.join(self.scratch, "config.yaml")
        with open(path, "w") as f:
            f.write("seats:\n  a: {kind: cmd}\n" + extra)
        return thebees_config.load(path)

    def test_defaults_and_zero_disable(self):
        cfg = self.load()
        self.assertEqual(cfg["verifier_vendor_penalty"], 15.0)
        self.assertEqual(cfg["panel_vendor_penalty"], 15.0)
        self.assertEqual(cfg["vendor_penalty"], 5.0)
        off = self.load("verifier_vendor_penalty: 0\npanel_vendor_penalty: 0\nvendor_penalty: 0\n")
        self.assertEqual((off["verifier_vendor_penalty"], off["panel_vendor_penalty"], off["vendor_penalty"]), (0.0, 0.0, 0.0))

    def test_invalid_penalty_values_are_config_errors(self):
        for key in ("verifier_vendor_penalty", "vendor_penalty"):
            for bad in ("-1", "heavy", ".nan", ".inf", "-.inf", "true", "[1]", "null"):
                with self.subTest(key=key, bad=bad), self.assertRaises(SystemExit) as caught:
                    self.load(f"{key}: {bad}\n")
                self.assertIn(key, str(caught.exception))


class VerifierVendorPenaltyTest(ScratchEnvMixin, unittest.TestCase):
    """Item 2: read-only roles dock candidates whose vendor wrote on the track."""

    def setUp(self):
        self.setup_scratch_env()

    def test_verifier_docks_writer_vendor_across_all_seats_serving_it(self):
        scores = {"claude-a": 30, "claude-b": 35, "agy-claude": 38, "codex": 10, "agy": 5}
        picked = thebees_config.choose(BASE_CFG, "verifier", scores, track_vendors={"anthropic"})
        # claude-a (-10), claude-b (-5), agy-claude (-2) all docked 40; codex (10) wins
        self.assertEqual(picked["harness"], "codex")

    def test_verifier_penalty_is_a_dock_so_same_vendor_wins_when_only_it_has_room(self):
        scores = {"claude-a": 50, "claude-b": "throttled", "agy-claude": "throttled", "codex": "throttled", "agy": "throttled"}
        picked = thebees_config.choose(BASE_CFG, "verifier", scores, track_vendors={"anthropic"})
        self.assertEqual(picked["harness"], "claude-a")

        scores_ahead = {"claude-a": 60, "claude-b": "throttled", "agy-claude": "throttled", "codex": 10, "agy": 5}
        picked_ahead = thebees_config.choose(BASE_CFG, "verifier", scores_ahead, track_vendors={"anthropic"})
        # 60 - 40 = 20 > 10
        self.assertEqual(picked_ahead["harness"], "claude-a")

    def test_writing_role_does_not_take_verifier_vendor_penalty(self):
        scores = {"claude-a": 30, "omp-a": 0, "claude-b": 0, "codex": 10}
        picked = thebees_config.choose(BASE_CFG, "worker", scores, track_vendors={"anthropic"})
        self.assertEqual(picked["harness"], "claude-a")

    def test_zero_verifier_vendor_penalty_turns_feature_off(self):
        cfg = dict(BASE_CFG, verifier_vendor_penalty=0.0)
        scores = {"claude-a": 30, "claude-b": 20, "agy-claude": 10, "codex": 10, "agy": 5}
        picked = thebees_config.choose(cfg, "verifier", scores, track_vendors={"anthropic"})
        self.assertEqual(picked["harness"], "claude-a")


class WorkerVendorPenaltyTest(ScratchEnvMixin, unittest.TestCase):
    """Item 3: writing roles dock per live working member of same vendor without double-docking same pool."""

    def setUp(self):
        self.setup_scratch_env()

    def test_writing_role_docks_same_vendor_on_other_pool(self):
        scores = {"claude-a": 20, "omp-a": 20, "claude-b": 20, "codex": 17}
        # One live worker on claude-a (pool acct-a, vendor anthropic):
        # claude-a: 20 - 10 (spread) = 10
        # omp-a:    20 - 10 (spread) = 10
        # claude-b: 20 - 5 (vendor) = 15
        # codex:    17 - 0 = 17 -> codex wins!
        picked = thebees_config.choose(
            BASE_CFG, "worker", scores,
            load={"acct-a": 1},
            vendor_load={"anthropic": {"acct-a": 1}},
        )
        self.assertEqual(picked["harness"], "codex")

    def test_same_vendor_seats_in_one_pool_are_not_docked_twice_for_one_member(self):
        # One live worker on claude-a (pool acct-a, vendor anthropic):
        # spread=10, vendor=5.
        # omp-a (same pool acct-a): 24 - 10 (spread) = 14 (NOT 24 - 15 = 9)
        # claude-a (same pool acct-a): 22 - 10 = 12
        # claude-b (other pool acct-b): 18 - 5 = 13
        # codex: 13 - 0 = 13
        # If omp-a were double-docked it would be 9 and lose to codex/claude-b.
        scores = {"claude-a": 22, "omp-a": 24, "claude-b": 18, "codex": 13}
        picked = thebees_config.choose(
            BASE_CFG, "worker", scores,
            load={"acct-a": 1},
            vendor_load={"anthropic": {"acct-a": 1}},
        )
        self.assertEqual(picked["harness"], "omp-a")

    def test_vendor_penalty_scales_per_live_member_and_respects_zero_spread(self):
        cfg = dict(BASE_CFG, spread_penalty=0.0, vendor_penalty=5.0)
        # Two live anthropic members in acct-a: with spread=0, claude-a STILL loses 10 (2 * 5).
        scores = {"claude-a": 20, "omp-a": 20, "claude-b": 20, "codex": 12}
        picked = thebees_config.choose(
            cfg, "worker", scores,
            load={"acct-a": 2},
            vendor_load={"anthropic": {"acct-a": 2}},
        )
        self.assertEqual(picked["harness"], "codex")

    def test_zero_vendor_penalty_turns_feature_off(self):
        cfg = dict(BASE_CFG, vendor_penalty=0.0)
        scores = {"claude-a": 20, "omp-a": 20, "claude-b": 20, "codex": 17}
        picked = thebees_config.choose(
            cfg, "worker", scores,
            load={"acct-a": 1},
            vendor_load={"anthropic": {"acct-a": 1}},
        )
        self.assertEqual(picked["harness"], "claude-b")

    def test_read_only_role_does_not_take_writing_vendor_penalty(self):
        scores = {"claude-a": 20, "claude-b": 20, "agy-claude": 10, "codex": 17, "agy": 10}
        picked = thebees_config.choose(
            BASE_CFG, "verifier", scores,
            load={"acct-a": 1},
            vendor_load={"anthropic": {"acct-a": 1}},
        )
        self.assertEqual(picked["harness"], "claude-b")


class ModelRolesTest(ScratchEnvMixin, unittest.TestCase):
    """Item 4: model entry `roles: [...]` filtering, validation, and explicit override bypass."""

    def setUp(self):
        self.setup_scratch_env()

    def load(self, yaml_text):
        path = os.path.join(self.scratch, "config.yaml")
        with open(path, "w") as f:
            f.write(yaml_text)
        return thebees_config.load(path)

    def test_unknown_role_in_model_roles_is_a_config_error(self):
        bad_yaml = (
            "seats:\n  claude: {kind: claude}\n"
            "models:\n  - {model: claude-opus-5-5, index: 58, seats: [claude], roles: [verifier, ghost]}\n"
            "roles:\n  verifier: {min: 56, max: 62, writes: false}\n"
        )
        with self.assertRaises(SystemExit) as caught:
            self.load(bad_yaml)
        self.assertIn("ghost", str(caught.exception))
        self.assertIn("roles", str(caught.exception))

    def test_non_list_or_non_string_model_roles_is_a_config_error(self):
        for bad in ("verifier", "[123]", "{verifier: true}"):
            yaml_text = (
                "seats:\n  claude: {kind: claude}\n"
                f"models:\n  - {{model: claude-opus-5-5, index: 58, seats: [claude], roles: {bad}}}\n"
                "roles:\n  verifier: {min: 56, max: 62, writes: false}\n"
            )
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as caught:
                self.load(yaml_text)
            self.assertIn("roles", str(caught.exception))

    def test_model_with_roles_is_picked_only_for_those_roles(self):
        cfg = dict(
            BASE_CFG,
            models=[
                {"model": "claude-opus-5-5", "index": 58, "seats": ["claude-a"], "roles": ["verifier"]},
                {"model": "gpt-6-astra", "index": 58, "seats": ["codex"]},
            ],
        )
        scores = {"claude-a": 90, "codex": 10}
        self.assertEqual(thebees_config.choose(cfg, "deep", scores)["harness"], "codex")
        self.assertEqual(thebees_config.choose(cfg, "verifier", scores)["harness"], "claude-a")
        self.assertEqual(headroom.seats_in_band(cfg, "deep"), {"codex"})
        self.assertEqual(headroom.seats_in_band(cfg, "verifier"), {"claude-a", "codex"})

    def test_explicit_harness_or_model_ignores_model_roles(self):
        cfg = dict(
            BASE_CFG,
            picker=None,
            headroom=None,
            models=[
                {"model": "claude-opus-5-5", "index": 58, "seats": ["claude-a"], "roles": ["verifier"]},
                {"model": "gpu-box/deepseek-v4", "index": 52, "seats": ["gpu"], "roles": ["verifier"]},
            ],
        )
        no_mode = types.SimpleNamespace(hget=lambda *_: None)
        # Explicit --harness ignores roles:
        args_h = types.SimpleNamespace(harness="claude-a", model=None, effort=None, role="deep", room="r", agent="w", track=None)
        picked_h = spawn.pick_seat(cfg, args_h, no_mode, scores={})
        self.assertEqual((picked_h["harness"], picked_h["model"]), ("claude-a", "claude-opus-5-5"))

        # Explicit --model (without --harness) ignores roles:
        args_m = types.SimpleNamespace(harness=None, model="claude-opus-5-5", effort=None, role="deep", room="r", agent="w", track=None)
        with mock.patch.object(spawn, "room_load", return_value={}):
            picked_m = spawn.pick_seat(cfg, args_m, no_mode, scores={"claude-a": 10})
        self.assertEqual((picked_m["harness"], picked_m["model"]), ("claude-a", "claude-opus-5-5"))

        # Local choose_local honors roles: without model, ignores roles: with explicit model
        self.assertIsNone(thebees_config.choose_local(cfg, "worker", {"gpu": 100.0}))
        self.assertEqual(thebees_config.choose_local(cfg, "verifier", {"gpu": 100.0})["harness"], "gpu")
        self.assertEqual(
            thebees_config.choose_local(cfg, "worker", {"gpu": 100.0}, model="gpu-box/deepseek-v4")["harness"],
            "gpu",
        )


class TierOrderAndLockTest(ScratchEnvMixin, unittest.TestCase):
    """Item 5: local, overdue, and failed tiers keep their order; no extra Redis reads under spawn lock."""

    def setUp(self):
        self.setup_scratch_env()

    def test_dock_never_moves_metered_below_failed_or_failed_below_overdue(self):
        # Metered claude-a docked by 40 (5 - 40 = -35) STILL beats failed codex (tier FAILED)
        scores = {"claude-a": 5, "claude-b": "throttled", "agy-claude": "throttled", "codex": "failed", "agy": "throttled"}
        picked = thebees_config.choose(BASE_CFG, "verifier", scores, track_vendors={"anthropic"})
        self.assertEqual(picked["harness"], "claude-a")

        # Failed claude-a docked by 40 STILL beats overdue codex (tier OVERDUE)
        old = time.time() - 7200
        blocks.write(blocks.Key("seat", "codex"), blocks.Mark("billing", "out of credits", old, old + 60, 60))
        scores2 = {"claude-a": "failed", "claude-b": "throttled", "agy-claude": "throttled", "codex": 90, "agy": "throttled"}
        picked2 = thebees_config.choose(BASE_CFG, "verifier", scores2, track_vendors={"anthropic"})
        self.assertEqual(picked2["harness"], "claude-a")

        # Within OVERDUE tier, the dock still prefers the other vendor
        blocks.write(blocks.Key("seat", "claude-a"), blocks.Mark("billing", "out of credits", old, old + 60, 60))
        scores_od = {"claude-a": 90, "claude-b": "throttled", "agy-claude": "throttled", "codex": 10, "agy": "throttled"}
        picked_od = thebees_config.choose(BASE_CFG, "verifier", scores_od, track_vendors={"anthropic"})
        self.assertEqual(picked_od["harness"], "codex")
        blocks.remove(blocks.Key("seat", "claude-a"))

        # Within FAILED tier, the dock still prefers the other vendor
        scores3 = {"claude-a": "failed", "claude-b": "throttled", "agy-claude": "throttled", "codex": "throttled", "agy": "failed"}
        picked3 = thebees_config.choose(BASE_CFG, "verifier", scores3, track_vendors={"anthropic"})
        self.assertEqual(picked3["harness"], "agy")

    def test_vendor_dock_does_not_pull_local_in_past_local_below(self):
        cfg = dict(
            BASE_CFG,
            models=[
                *BASE_CFG["models"],
                {"model": "gpu-box/big-local", "index": 58, "seats": ["gpu"]},
            ],
        )
        # claude-a has raw score 50 (> local_below 20). Even after -40 verifier dock -> 10, local must NOT join.
        scores = {"claude-a": 50, "claude-b": "throttled", "agy-claude": "throttled", "codex": "throttled", "agy": "throttled"}
        picked = thebees_config.choose(
            cfg, "verifier", scores,
            local_scores={"gpu": 100.0}, local_below=20.0,
            track_vendors={"anthropic"},
        )
        self.assertEqual(picked["harness"], "claude-a")

    def test_local_is_its_own_vendor_for_verifier_dock_and_keeps_tier_above_failed(self):
        cfg = dict(
            BASE_CFG,
            models=[
                *BASE_CFG["models"],
                {"model": "gpu-box/big-local", "index": 58, "seats": ["gpu"]},
            ],
        )
        # Local wrote track T; local offered (100 - 40 = 60) vs cloud codex (70) -> codex wins!
        scores = {"claude-a": "throttled", "claude-b": "throttled", "agy-claude": "throttled", "codex": 70, "agy": "throttled"}
        picked = thebees_config.choose(
            cfg, "verifier", scores,
            local_scores={"gpu": 100.0},
            track_vendors={"local"},
        )
        self.assertEqual(picked["harness"], "codex")

        # Local wrote track T; local offered (100 - 40 = 60, METERED) vs FAILED codex -> local STILL wins!
        scores_failed = {"claude-a": "throttled", "claude-b": "throttled", "agy-claude": "throttled", "codex": "failed", "agy": "throttled"}
        picked_failed = thebees_config.choose(
            cfg, "verifier", scores_failed,
            local_scores={"gpu": 100.0},
            track_vendors={"local"},
        )
        self.assertEqual(picked_failed["harness"], "gpu")

    def test_pick_auto_reads_room_members_only_once_with_no_extra_redis_scan(self):
        class CountingRedis:
            def __init__(self):
                self.scans = 0
                self.hgetalls = 0
                self.exists_calls = 0
                self.members = {
                    "thebees:member:r:w1": {
                        "role": "worker", "track": "auth", "harness": "claude-a",
                        "model": "claude-sonnet-5-5", "state": "retired",
                    },
                    "thebees:member:r:w2": {
                        "role": "worker", "track": "other", "harness": "claude-b",
                        "model": "claude-sonnet-5-5", "state": "working",
                    },
                }

            def scan_iter(self, match=None, count=None):
                self.scans += 1
                return iter(self.members.keys())

            def hgetall(self, key):
                self.hgetalls += 1
                return dict(self.members[key])

            def exists(self, key):
                self.exists_calls += 1
                return 1 if key.endswith(":w2") else 0

        r = CountingRedis()
        args = types.SimpleNamespace(
            harness=None, model=None, effort=None, role="verifier",
            room="r", agent="v1", track="auth",
        )
        scores = {"claude-a": 30, "claude-b": 30, "agy-claude": 30, "codex": 10, "agy": 5}
        picked = spawn.pick_auto(BASE_CFG, args, r, datetime.datetime.now(), None, scores)
        self.assertEqual(picked["harness"], "codex")
        self.assertEqual(r.scans, 1)
        self.assertEqual(r.hgetalls, 2)
        # Only non-retired member w2 checks presence; retired w1 does not even issue EXISTS
        self.assertEqual(r.exists_calls, 1)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class VendorDiversityE2E(ScratchEnvMixin, ThebeesE2E):
    """Items 2, 3, 4, 5 E2E: spawn and `thebees headroom --pick` agree against real Redis (db 15)."""

    def setUp(self):
        self.setup_scratch_env()
        super().setUp()
        self.pids = []
        for var in (
            "THEBEES_AGENT", "THEBEES_ROOM", "THEBEES_CONFIG", "THEBEES_COORDINATOR", "THEBEES_SESSION",
            "SWARM_AGENT", "SWARM_ROOM", "SWARM_CONFIG", "SWARM_COORDINATOR", "SWARM_SESSION",
        ):
            self.env.pop(var, None)
        self.env.update(
            HOME=self.home,
            CODEX_HOME=self.codex,
            CLAUDE_CONFIG_DIR=self.claude_dir,
            THEBEES_RATINGS=self.ratings_path,
        )

    def tearDown(self):
        for pid in self.pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        super().tearDown()

    def use_config(self, scores_dict, extra=""):
        picker = os.path.join(self.tmp, "picker.py")
        with open(picker, "w") as f:
            f.write(f"import json\nprint(json.dumps({scores_dict!r}))\n")
        path = os.path.join(self.tmp, "thebees.yaml")
        text = (
            "seats:\n"
            "  claude-a: {kind: cmd, pool: acct-a}\n"
            "  claude-b: {kind: cmd, pool: acct-b}\n"
            "  codex: {kind: cmd, pool: codex}\n"
            "  agy: {kind: cmd, pool: agy, writes: false}\n"
            "models:\n"
            "  - {model: claude-opus-5-5, index: 58, seats: [claude-a, claude-b]}\n"
            "  - {model: gpt-6-astra, index: 58, seats: [codex]}\n"
            "  - {model: gemini-4-neon-high, index: 58, seats: [agy], roles: [verifier]}\n"
            "  - {model: claude-sonnet-5-5, index: 52, seats: [claude-a, claude-b]}\n"
            "  - {model: gpt-6-sol, index: 52, seats: [codex]}\n"
            "roles:\n"
            "  worker: {min: 41, max: 55}\n"
            "  deep: {min: 56, max: 62}\n"
            "  verifier: {min: 56, max: 62, writes: false}\n"
            f"picker: ['{sys.executable}', '{picker}']\n"
            + extra
        )
        with open(path, "w") as f:
            f.write(text)
        self.env["THEBEES_CONFIG"] = path

    def run_cli(self, *args):
        try:
            from tests.inproc_cli import run_cli_inproc
        except ModuleNotFoundError:
            from inproc_cli import run_cli_inproc
        return run_cli_inproc(("--url", URL, *args), env=self.env, timeout=30)

    def spawn_member(self, *args):
        res = self.run_cli("--room", self.room, "spawn", *args)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.pids.append(out["pid"])
        return out

    def test_verifier_picks_different_vendor_from_retired_track_writer_and_headroom_pick_matches(self):
        # Anthropic has moderately higher headroom (25 vs 15), but wrote track 'auth' and retired
        # (verifier_vendor_penalty=15 -> 25 - 15 = 10 < 15, so codex wins).
        self.use_config({"claude-a": 25, "claude-b": 25, "codex": 15, "agy": 5})
        w1 = self.spawn_member("--as", "w1", "--role", "worker", "--track", "auth")
        self.assertEqual(w1["harness"], "claude-a")
        self.wait_for(lambda: self.member("w1").get("state") == "waiting")
        self.run_cli("--room", self.room, "stop", "w1")
        self.wait_for(lambda: self.member("w1").get("state") == "retired")
        # Even after presence expires, retired writer on track 'auth' still docks anthropic
        self.r.delete(store.k_presence(self.room, "w1"))

        # `thebees headroom --pick verifier --room R --track auth` matches what spawn picks
        pick_res = self.run_cli("headroom", "--pick", "verifier", "--room", self.room, "--track", "auth")
        self.assertEqual(pick_res.returncode, 0, pick_res.stderr)
        preview = json.loads(pick_res.stdout)
        self.assertEqual(preview["harness"], "codex")

        # Without --track (or different track), anthropic still wins (30 > 15)
        other_res = self.run_cli("headroom", "--pick", "verifier", "--room", self.room, "--track", "billing")
        self.assertEqual(other_res.returncode, 0, other_res.stderr)
        self.assertEqual(json.loads(other_res.stdout)["harness"], "claude-a")

        v1 = self.spawn_member("--as", "v1", "--role", "verifier", "--track", "auth")
        self.assertEqual((v1["harness"], v1["model"]), (preview["harness"], preview["model"]))

    def test_live_workers_mix_vendors_and_headroom_pick_matches(self):
        # claude-a=20, claude-b=20, codex=17:
        # w1 takes claude-a. While w1 is waiting (not working), claude-b is not docked by vendor_penalty.
        # Once w1 is working, claude-a loses 10 (spread, not double-docked) and claude-b loses 5 (vendor) -> codex (17) wins!
        self.use_config({"claude-a": 20, "claude-b": 20, "codex": 17, "agy": 5})
        w1 = self.spawn_member("--as", "w1", "--role", "worker", "--track", "t1")
        self.assertEqual(w1["harness"], "claude-a")
        self.wait_for(lambda: self.member("w1").get("state") == "waiting")

        waiting_pick = json.loads(self.run_cli("headroom", "--pick", "worker", "--room", self.room).stdout)
        self.assertEqual(waiting_pick["harness"], "claude-b")

        # Send w1 a SLEEP task so w1 is genuinely live and working
        self.run_cli("--room", self.room, "send", "--from", "coord", "--to", "w1", "SLEEP mix vendors")
        self.wait_for(lambda: self.member("w1").get("state") == "working")

        pick_res = self.run_cli("headroom", "--pick", "worker", "--room", self.room)
        self.assertEqual(pick_res.returncode, 0, pick_res.stderr)
        preview = json.loads(pick_res.stdout)
        self.assertEqual(preview["harness"], "codex")

        w2 = self.spawn_member("--as", "w2", "--role", "worker", "--track", "t2")
        self.assertEqual((w2["harness"], w2["model"]), (preview["harness"], preview["model"]))

    def test_verifier_on_track_does_not_count_as_writer_for_next_verifier(self):
        # A retired previous verifier and live coordinator on codex for track 'auth' must not trigger
        # verifier_vendor_penalty (15) or panel_vendor_penalty (15): only coord is live on codex
        # (spread_penalty=10 -> 25 - 10 = 15 > 10), so codex still wins.
        # By contrast, a live peer verifier on the same track triggers spread (10) + panel_vendor_penalty (15,
        # anti-double-docked to +5 on same pool -> 25 - 10 - 15 = 0 < 10), spreading the next verifier onto claude-a.
        self.use_config({"claude-a": 10, "claude-b": 10, "codex": 25, "agy": 5})
        store.join_member(
            self.r, self.room, "v-old", role="verifier", track="auth",
            harness="codex", model="gpt-6-astra",
        )
        self.r.hset(store.k_member(self.room, "v-old"), "state", "retired")
        store.join_member(
            self.r, self.room, "coord", role="coordinator", track="auth",
            harness="codex", model="gpt-6-astra",
        )
        pick_res = self.run_cli("headroom", "--pick", "verifier", "--room", self.room, "--track", "auth")
        self.assertEqual(pick_res.returncode, 0, pick_res.stderr)
        self.assertEqual(json.loads(pick_res.stdout)["harness"], "codex")

        # Once a live peer verifier is active on track 'auth', panel_vendor_penalty spreads to claude-a.
        store.join_member(
            self.r, self.room, "v-live", role="verifier", track="auth",
            harness="codex", model="gpt-6-astra",
        )
        pick_live = self.run_cli("headroom", "--pick", "verifier", "--room", self.room, "--track", "auth")
        self.assertEqual(pick_live.returncode, 0, pick_live.stderr)
        self.assertEqual(json.loads(pick_live.stdout)["harness"], "claude-a")

    def test_headroom_pick_respects_room_local_mode_like_spawn(self):
        server = ProbeServer()
        self.addCleanup(server.stop)
        picker = os.path.join(self.tmp, "picker.py")
        with open(picker, "w") as f:
            f.write('import json\nprint(json.dumps({"claude-a": 50}))\n')
        path = os.path.join(self.tmp, "thebees.yaml")
        with open(path, "w") as f:
            f.write(
                "seats:\n"
                "  claude-a: {kind: cmd}\n"
                f"  gpu: {{kind: cmd, local: true, pool: gpu-{self.room}, capacity: 2, probe: '{server.url}'}}\n"
                "models:\n"
                "  - {model: claude-sonnet-5-5, index: 52, seats: [claude-a]}\n"
                "  - {model: gpu-box/deepseek-v4, index: 52, seats: [gpu]}\n"
                "roles:\n"
                "  worker: {min: 41, max: 55}\n"
                "  verifier: {min: 41, max: 55, writes: false}\n"
                f"picker: ['{sys.executable}', '{picker}']\n"
            )
        self.env["THEBEES_CONFIG"] = path
        # Record a local writer on track 'auth', then set room mode to local prefer:
        # local tier STILL beats cloud tier even though 'local' wrote track 'auth'.
        store.join_member(
            self.r, self.room, "w-loc", role="worker", track="auth",
            harness="gpu", model="gpu-box/deepseek-v4",
        )
        self.r.hset(store.k_member(self.room, "w-loc"), "state", "retired")
        local.set_mode(self.r, self.room, "prefer")
        pick_res = self.run_cli("headroom", "--pick", "verifier", "--room", self.room, "--track", "auth")
        self.assertEqual(pick_res.returncode, 0, pick_res.stderr)
        self.assertEqual(json.loads(pick_res.stdout)["harness"], "gpu")

    def test_both_penalties_zero_turns_vendor_diversity_off_e2e(self):
        self.use_config(
            {"claude-a": 25, "claude-b": 25, "codex": 22, "agy": 5},
            extra="verifier_vendor_penalty: 0\nvendor_penalty: 0\n",
        )
        w1 = self.spawn_member("--as", "w1", "--role", "worker", "--track", "auth")
        self.assertEqual(w1["harness"], "claude-a")
        self.run_cli("--room", self.room, "send", "--from", "coord", "--to", "w1", "SLEEP off check")
        self.wait_for(lambda: self.member("w1").get("state") == "working")
        # Worker pick: claude-a loses 10 (spread -> 15), claude-b stays 25 (no vendor penalty) > codex 22
        w_pick = json.loads(self.run_cli("headroom", "--pick", "worker", "--room", self.room).stdout)
        self.assertEqual(w_pick["harness"], "claude-b")
        # Verifier pick on track 'auth': claude-b stays 25 (no verifier vendor penalty) > codex 22
        v_pick = json.loads(self.run_cli("headroom", "--pick", "verifier", "--room", self.room, "--track", "auth").stdout)
        self.assertEqual(v_pick["harness"], "claude-b")


class DocsAndExampleTest(unittest.TestCase):
    """Item 6: docs/seats.md, docs/cli.md, examples/config.yaml document vendor diversity."""

    ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))

    def read(self, rel):
        with open(os.path.join(self.ROOT, rel)) as f:
            return f.read()

    def test_example_config_documents_penalties_and_model_roles(self):
        text = self.read("examples/config.yaml")
        self.assertIn("verifier_vendor_penalty", text)
        self.assertIn("vendor_penalty", text)
        self.assertIn("roles:", text)

    def test_seats_and_cli_docs_cover_vendor_diversity_and_headroom_pick_flags(self):
        seats = self.read("docs/seats.md")
        for needle in ("verifier_vendor_penalty", "vendor_penalty", "roles:", "--track"):
            with self.subTest(doc="seats.md", needle=needle):
                self.assertIn(needle, seats)
        cli = self.read("docs/cli.md")
        self.assertIn("--track", cli)
        self.assertIn("--pick", cli)


if __name__ == "__main__":
    unittest.main()
