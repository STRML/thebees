"""Unit tests for verifier panel routing, read-only role detection, and tool capability checks."""
import os
import tempfile
import types
import unittest

from thebees import config as thebees_config
from thebees import local


def _panel_cfg():
    return {
        "seats": {
            "claude": {"kind": "claude"},
            "codex": {"kind": "codex"},
            "codex-b": {"kind": "codex"},
            "agy": {"kind": "agy"},
            "local-toolless": {"kind": "cmd", "local": True, "tools": False},
            "local-omp": {"kind": "omp", "local": True},
        },
        "models": [
            {"model": "opus", "index": 59, "seats": ["claude"]},
            {"model": "sol", "index": 59, "seats": ["codex", "codex-b"]},
            {"model": "neon", "index": 59, "seats": ["agy"]},
            {"model": "local-fast", "index": 58, "seats": ["local-toolless"]},
            {"model": "local-dev", "index": 57, "seats": ["local-omp"]},
        ],
        "roles": {
            "worker": {"min": 54, "max": 58},
            "verifier": {"min": 57, "max": 62, "writes": False},
            "verifier-lite": {"min": 54, "max": 59, "writes": False},
        },
        "unknown_score": 0.0,
        "spread_penalty": 10.0,
        "verifier_vendor_penalty": 40.0,
        "panel_vendor_penalty": 40.0,
        "local": {"roles": [], "hours": [], "days": frozenset(), "below": None},
    }


class ReadonlyRoleTest(unittest.TestCase):
    def test_custom_config_roles(self):
        cfg = {
            "roles": {
                "worker": {"min": 50, "max": 60},
                "auditor": {"min": 55, "max": 62, "writes": False},
                "writer-verifier": {"min": 55, "max": 62, "writes": True},
            }
        }
        self.assertFalse(thebees_config.is_readonly_role(cfg, "worker"))
        self.assertTrue(thebees_config.is_readonly_role(cfg, "auditor"))
        self.assertFalse(thebees_config.is_readonly_role(cfg, "writer-verifier"))
        self.assertFalse(thebees_config.is_readonly_role(cfg, ""))
        self.assertFalse(thebees_config.is_readonly_role(cfg, None))

    def test_empty_roles_treats_default_verifiers_as_readonly(self):
        cfg = {"roles": {}}
        self.assertTrue(thebees_config.is_readonly_role(cfg, "verifier"))
        self.assertTrue(thebees_config.is_readonly_role(cfg, "verifier-lite"))
        self.assertFalse(thebees_config.is_readonly_role(cfg, "worker"))
        self.assertFalse(thebees_config.is_readonly_role(None, "worker"))
        self.assertTrue(thebees_config.is_readonly_role(None, "verifier"))

    def test_is_writer_member_uses_is_readonly_role_without_config_roles(self):
        cfg = {"seats": thebees_config.DEFAULT_SEATS, "roles": {}}
        self.assertFalse(thebees_config.is_writer_member(cfg, {"role": "verifier", "harness": "claude"}))
        self.assertFalse(thebees_config.is_writer_member(cfg, {"role": "verifier-lite", "harness": "codex"}))
        self.assertFalse(thebees_config.is_writer_member(cfg, {"role": "coordinator", "harness": "claude"}))
        self.assertFalse(thebees_config.is_writer_member(cfg, {"role": "worker", "harness": "agy"}))
        self.assertTrue(thebees_config.is_writer_member(cfg, {"role": "worker", "harness": "claude"}))


class HasToolsTest(unittest.TestCase):
    def test_seat_defaults_and_overrides(self):
        self.assertFalse(thebees_config.has_tools({"kind": "agy"}))
        self.assertTrue(thebees_config.has_tools({"kind": "agy", "writes": True}))
        self.assertTrue(thebees_config.has_tools({"kind": "agy", "writes": False, "tools": True}))
        self.assertTrue(thebees_config.has_tools({"kind": "agy", "tools": True}))
        for kind in ("claude", "codex", "omp", "cmd"):
            self.assertTrue(thebees_config.has_tools({"kind": kind}))
        self.assertFalse(thebees_config.has_tools({"kind": "cmd", "tools": False}))
        self.assertTrue(thebees_config.has_tools({"kind": "claude", "writes": False}))

    def test_check_seat_rejects_non_bool_tools_and_writes(self):
        thebees_config.check_seat("ok", {"kind": "agy", "tools": True, "writes": False})
        for field in ("tools", "writes"):
            for bad in (1, 0, "true", "false", None):
                with self.subTest(field=field, bad=bad):
                    with self.assertRaises(SystemExit) as ctx:
                        thebees_config.check_seat("bad", {"kind": "cmd", field: bad})
                    self.assertIn(field, str(ctx.exception))


class PanelVendorSpreadTest(unittest.TestCase):
    def test_panel_vendor_penalty_config_loading(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
            tmp.write("panel_vendor_penalty: 25\n")
            path = tmp.name
        try:
            cfg = thebees_config.load(path)
            self.assertEqual(cfg["panel_vendor_penalty"], 25.0)
        finally:
            os.unlink(path)

        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
            tmp.write("panel_vendor_penalty: -1\n")
            path = tmp.name
        try:
            with self.assertRaises(SystemExit):
                thebees_config.load(path)
        finally:
            os.unlink(path)

    def test_spread_across_three_verifiers_without_double_docking(self):
        cfg = _panel_cfg()
        scores = {"claude": 50, "codex": 45, "codex-b": 30, "agy": 40}
        track_vendors = {"anthropic"}

        # First verifier: anthropic wrote on track, so claude is docked 40 (50 -> 10); codex wins at 45.
        v1 = thebees_config.choose(cfg, "verifier", scores, track_vendors=track_vendors)
        self.assertEqual(v1["harness"], "codex")

        # Second verifier: openai now in panel_vendors & load; codex is docked 10 (spread) + 30 (panel - spread) = 5,
        # codex-b (different pool, not in load) is docked full 40 (-10), claude is docked 40 (10); agy wins at 40.
        panel_vendors = {"openai": {"codex": 1}}
        load = {"codex": 1}
        v2 = thebees_config.choose(
            cfg, "verifier", scores, load=load, track_vendors=track_vendors, panel_vendors=panel_vendors
        )
        self.assertEqual(v2["harness"], "agy")

        # Verify exact anti-double-dock math on codex vs codex-b:
        band = cfg["roles"]["verifier"]
        self.assertEqual(
            thebees_config.vendor_dock(cfg, "codex", "sol", band, load=load, panel_vendors=panel_vendors),
            30.0,
        )
        self.assertEqual(
            thebees_config.vendor_dock(cfg, "codex-b", "sol", band, load=load, panel_vendors=panel_vendors),
            40.0,
        )
        # Local seat never subtracts spread_penalty:
        self.assertEqual(
            thebees_config.vendor_dock(
                cfg, "codex", "sol", band, load=load, panel_vendors=panel_vendors, is_local_seat=True
            ),
            40.0,
        )
        # Flat int fallback works too:
        self.assertEqual(
            thebees_config.vendor_dock(cfg, "codex", "sol", band, panel_vendors={"openai": 2}),
            80.0,
        )

        # Third verifier: both openai and google are in panel_vendors; claude (10) beats codex (5) and agy (0).
        panel_vendors["google"] = {"agy": 1}
        load["agy"] = 1
        v3 = thebees_config.choose(
            cfg, "verifier", scores, load=load, track_vendors=track_vendors, panel_vendors=panel_vendors
        )
        self.assertEqual(v3["harness"], "claude")

    def test_panel_vendor_dock_never_moves_across_tiers(self):
        cfg = _panel_cfg()
        scores = {"claude": "throttled", "codex": "failed", "codex-b": "throttled", "agy": -20}
        # agy is OVERPACE (-20 - 40 = -60), codex is FAILED (0). OVERPACE still beats FAILED.
        chosen = thebees_config.choose(
            cfg,
            "verifier",
            scores,
            track_vendors={"google"},
            panel_vendors={"google": {"agy": 1}},
        )
        self.assertEqual(chosen["harness"], "agy")

    def test_vendor_dock_never_picks_overpace_seat_over_positive_headroom(self):
        # Even with extreme vendor penalties (e.g. 260), a seat burning over pace (score < 0, OVERPACE)
        # must never beat a seat with positive headroom (score >= 0, METERED).
        cfg = {**_panel_cfg(), "verifier_vendor_penalty": 260.0, "panel_vendor_penalty": 260.0}
        scores = {"claude": 69, "codex": -25, "codex-b": "throttled", "agy": 14}
        chosen = thebees_config.choose(
            cfg,
            "verifier",
            scores,
            track_vendors={"anthropic"},
            panel_vendors={"anthropic": {"claude": 1}, "google": {"agy": 1}},
        )
        self.assertNotEqual(chosen["harness"], "codex")
        self.assertEqual(chosen["harness"], "agy")

    def test_headroom_dominates_modest_default_vendor_penalties(self):
        cfg = {
            **_panel_cfg(),
            "verifier_vendor_penalty": thebees_config.DEFAULT_VERIFIER_VENDOR_PENALTY,
            "panel_vendor_penalty": thebees_config.DEFAULT_PANEL_VENDOR_PENALTY,
        }
        # Claude has +69 (expiring soon) vs agy +14; even as track writer (-15) + 1 panel peer (-10),
        # claude (69 - 25 = 44) still beats agy (14) because headroom dominates.
        scores = {"claude": 69, "codex": -25, "codex-b": "throttled", "agy": 14}
        chosen = thebees_config.choose(
            cfg,
            "verifier",
            scores,
            track_vendors={"anthropic"},
            panel_vendors={"anthropic": {"claude": 1}},
        )
        self.assertEqual(chosen["harness"], "claude")


class NeedsToolsTest(unittest.TestCase):
    def test_excludes_toolless_seats_across_cloud_and_local_selectors(self):
        cfg = _panel_cfg()
        band = cfg["roles"]["verifier"]

        # eligible()
        self.assertIsNotNone(thebees_config.eligible(cfg, band, "agy", needs_tools=False))
        self.assertIsNone(thebees_config.eligible(cfg, band, "agy", needs_tools=True))
        self.assertIsNotNone(thebees_config.eligible(cfg, band, "claude", needs_tools=True))

        # candidates()
        scores = {"claude": 10, "codex": 20, "codex-b": 5, "agy": 99}
        cands_no_tools = [c[2] for c in thebees_config.candidates(cfg, band, scores, needs_tools=False)]
        cands_tools = [c[2] for c in thebees_config.candidates(cfg, band, scores, needs_tools=True)]
        self.assertIn("agy", cands_no_tools)
        self.assertNotIn("agy", cands_tools)

        # choose()
        self.assertEqual(thebees_config.choose(cfg, "verifier", scores, needs_tools=False)["harness"], "agy")
        self.assertEqual(thebees_config.choose(cfg, "verifier", scores, needs_tools=True)["harness"], "codex")

        # local_candidates() and choose_local()
        local_scores = {"local-toolless": 90.0, "local-omp": 10.0}
        local_no_tools = [c[2] for c in thebees_config.local_candidates(cfg, band, local_scores, needs_tools=False)]
        local_tools = [c[2] for c in thebees_config.local_candidates(cfg, band, local_scores, needs_tools=True)]
        self.assertIn("local-toolless", local_no_tools)
        self.assertNotIn("local-toolless", local_tools)
        self.assertEqual(thebees_config.choose_local(cfg, "verifier", local_scores, needs_tools=False)["harness"], "local-toolless")
        self.assertEqual(thebees_config.choose_local(cfg, "verifier", local_scores, needs_tools=True)["harness"], "local-omp")

    def test_local_pick_only_threads_needs_tools_and_gives_clear_refusal(self):
        cfg = _panel_cfg()
        args = types.SimpleNamespace(room="r1", role="verifier", harness=None, model=None, effort=None)
        rows = [
            {"seat": "local-toolless", "score": 90.0, "models": ["local-fast"], "reason": None},
            {"seat": "local-omp", "score": 10.0, "models": ["local-dev"], "reason": None},
        ]
        picked = local.pick_only(cfg, args, rows, needs_tools=True)
        self.assertEqual(picked["harness"], "local-omp")

        only_toolless_rows = [
            {"seat": "local-toolless", "score": 90.0, "models": ["local-fast"], "reason": None},
        ]
        with self.assertRaises(local.Refused) as ctx:
            local.pick_only(cfg, args, only_toolless_rows, needs_tools=True)
        self.assertIn("tools", str(ctx.exception))


class LensAvoidTest(unittest.TestCase):
    def test_pentester_avoids_openai_when_other_vendors_available(self):
        cfg = _panel_cfg()
        scores = {"claude": 10, "codex": 95, "codex-b": 90, "agy": 20}
        avoid = thebees_config.avoid_for(cfg, "verifier", "pentester")
        self.assertIn("openai", avoid)

        # Without avoid, codex (95) wins easily; with pentester avoid, claude (10) wins over codex (95)
        # while needs_tools=True excludes toolless agy.
        self.assertEqual(thebees_config.choose(cfg, "verifier", scores, needs_tools=True)["harness"], "codex")
        chosen = thebees_config.choose(cfg, "verifier", scores, needs_tools=True, avoid=avoid)
        self.assertEqual(chosen["harness"], "claude")

    def test_pentester_falls_back_to_openai_when_no_other_seat_available(self):
        cfg = _panel_cfg()
        scores = {"claude": "throttled", "codex": 50, "codex-b": "throttled", "agy": "throttled"}
        avoid = thebees_config.avoid_for(cfg, "verifier", "pentester")
        chosen = thebees_config.choose(cfg, "verifier", scores, needs_tools=True, avoid=avoid)
        self.assertEqual(chosen["harness"], "codex")

    def test_config_lenses_avoid_yaml_validation(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
            tmp.write("lenses:\n  chaos:\n    avoid: [openai, claude]\n")
            path = tmp.name
        try:
            cfg = thebees_config.load(path)
            self.assertEqual(thebees_config.avoid_for(cfg, "verifier", "chaos"), ["openai", "claude"])
        finally:
            os.unlink(path)

        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
            tmp.write("lenses:\n  chaos:\n    avoid: [nonexistent-vendor-or-seat]\n")
            path = tmp.name
        try:
            with self.assertRaises(SystemExit):
                thebees_config.load(path)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
