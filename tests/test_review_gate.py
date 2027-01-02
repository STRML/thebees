"""Unit tests for `thebees review_gate` and `cmd_verdicts` merge-gate marker integration."""
import json
import os
import tempfile
import types
import unittest
from unittest import mock

import fakeredis

from thebees import cli, review_gate, store


SHA_A = "a" * 40
SHA_B = "b" * 40


class ReviewGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.state_dir.cleanup)
        self.env = mock.patch.dict(
            os.environ,
            {
                "REVIEW_GATE_MARKER_DIR": self.tmp.name,
                "THEBEES_STATE_DIR": self.state_dir.name,
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        for k in ("THEBEES_AGENT", "SWARM_AGENT"):
            os.environ.pop(k, None)

    def test_write_marker_and_reject_invalid_or_worker(self):
        path = review_gate.write_marker(SHA_A, "panel room=demo sha=" + SHA_A)
        self.assertIsNotNone(path)
        assert path is not None
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path, encoding="utf-8") as handle:
            content = handle.read()
        self.assertIn("thebees panel room=demo", content)
        self.assertIn(SHA_A, content)
        self.assertIn(" hmac=", content)
        self.assertTrue(review_gate.verify_marker(SHA_A))
        self.assertFalse(review_gate.verify_marker(SHA_B))

        key_path = os.path.join(self.state_dir.name, review_gate.KEY_FILENAME)
        self.assertEqual(os.stat(key_path).st_mode & 0o777, 0o600)

        with open(path, "w", encoding="utf-8") as handle:
            handle.write(f"thebees forged sha={SHA_A} at=2026-01-01T00:00:00Z hmac={'0' * 64}\n")
        self.assertFalse(review_gate.verify_marker(SHA_A))
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(f"thebees unsigned sha={SHA_A}\n")
        self.assertFalse(review_gate.verify_marker(SHA_A))

        symlink_dir = os.path.join(self.state_dir.name, "link-markers")
        os.symlink(self.tmp.name, symlink_dir)
        with mock.patch.dict(os.environ, {"REVIEW_GATE_MARKER_DIR": symlink_dir}):
            self.assertIsNone(review_gate.write_marker(SHA_B, f"panel sha={SHA_B}"))
            self.assertFalse(review_gate.verify_marker(SHA_B))

        self.assertIsNone(review_gate.write_marker("deadbeef", "panel"))
        self.assertIsNone(review_gate.write_marker("plan-1234567890ab", "panel"))

        with mock.patch.dict(os.environ, {"THEBEES_AGENT": "v-chaos"}):
            self.assertIsNone(review_gate.write_marker(SHA_B, "panel"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, SHA_B)))

    def test_write_marker_refuses_symlink_target(self):
        victim = os.path.join(self.tmp.name, "victim")
        with open(victim, "w", encoding="utf-8") as handle:
            handle.write("untouched")
        dst = os.path.join(self.tmp.name, SHA_B)
        os.symlink(victim, dst)
        self.assertIsNone(review_gate.write_marker(SHA_B, "panel"))
        with open(victim, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "untouched")

    def test_mark_from_verdicts_rules(self):
        passing = {
            "room": "demo",
            "target": SHA_A,
            "exit_code": 0,
            "rows": [
                {"target": SHA_A, "verifier": "v-deslop", "lens": "deslop", "model": "claude-sonnet-5-5", "harness": "claude-sigint", "status": "PASS"},
                {"target": SHA_A, "verifier": "v-chaos", "lens": "chaos", "model": "gemini-4-neon-high", "harness": "agy-worker", "status": "PASS"},
            ],
        }
        path = review_gate.mark_from_verdicts(passing)
        self.assertEqual(path, os.path.join(self.tmp.name, SHA_A))
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("verifiers=v-deslop,v-chaos", text)
        self.assertIn("lenses=deslop,chaos", text)

        self.assertIsNone(review_gate.mark_from_verdicts({"room": "demo", "target": SHA_B, "exit_code": 0, "rows": []}))
        self.assertIsNone(review_gate.mark_from_verdicts({**passing, "target": SHA_B, "exit_code": 1}))
        self.assertIsNone(review_gate.mark_from_verdicts({**passing, "target": "plan-abcdef012345"}))
        self.assertIsNone(review_gate.mark_from_verdicts({**passing, "target": SHA_B, "track": "track-a"}))

    def test_output_passes_gate_requires_exact_sha_pass_line(self):
        self.assertTrue(review_gate.output_passes_gate(f"All good.\nREVIEW-GATE: PASS {SHA_A}\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate(f"REVIEW-GATE: PASS {SHA_B}\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate(f"REVIEW-GATE: BLOCK\nREVIEW-GATE: PASS {SHA_A}\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate(f"REVIEW-GATE: PASS {SHA_A}\n  REVIEW-GATE: BLOCK\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate(f"**REVIEW-GATE: BLOCK**\nREVIEW-GATE: PASS {SHA_A}\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate(f"> review-gate: block\nREVIEW-GATE: PASS {SHA_A}\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate(f"REVIEW-GATE:\nBLOCK\nREVIEW-GATE: PASS {SHA_A}\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate(f"REVIEW GATE: BLOCK\nREVIEW-GATE: PASS {SHA_A}\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate(f"REVIEW\nGATE:\nBLOCK\nREVIEW-GATE: PASS {SHA_A}\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate(f"REVIEW-GATE: PASS {SHA_A}\nP0: crash at x.py:1\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate(f"```\nREVIEW-GATE: PASS {SHA_A}\n```\nfound P0\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate(f"REVIEW-GATE: PASS\n{SHA_A}\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate("NO FINDINGS\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate("### Security\n- **P0** injection\n\n### Style\nNO FINDINGS\n", SHA_A))
        self.assertFalse(review_gate.output_passes_gate("Looks pretty good to me!", SHA_A))

    def test_cmd_verdicts_writes_marker_only_for_unfiltered_pass(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        room = "gate-room"
        store.join_member(
            r, room, "v-deslop",
            role="verifier-lite", model="claude-sonnet-5-5", harness="claude-sigint", track="track-a",
        )
        r.hset(store.k_member(room, "v-deslop"), "lens", "deslop")
        store.append_post(r, room, store.make_fields("v-deslop", "coordinator", "Clean.", kind=store.VERDICT, sha=SHA_A, status="PASS"))
        fake_cfg = {"roles": {"verifier-lite": {"writes": False}, "verifier": {"writes": False}}}

        track_args = types.SimpleNamespace(room=room, sha=SHA_A, track="track-a", archive=None, json=True)
        with mock.patch("thebees.cli.thebees_config.load", return_value=fake_cfg), mock.patch("builtins.print"):
            rc = cli.cmd_verdicts(r, track_args)
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, SHA_A)))

        args = types.SimpleNamespace(room=room, sha=SHA_A, track=None, archive=None, json=True)
        with mock.patch("thebees.cli.thebees_config.load", return_value=fake_cfg), mock.patch("builtins.print"):
            rc = cli.cmd_verdicts(r, args)
        self.assertEqual(rc, 0)
        marker = os.path.join(self.tmp.name, SHA_A)
        self.assertTrue(os.path.isfile(marker))
        with open(marker, encoding="utf-8") as handle:
            self.assertIn("room=gate-room", handle.read())

    def test_cmd_verdicts_writes_marker_for_declared_multi_repo_track(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        room = "multi-repo-room"
        store.join_member(
            r, room, "v-repo-a-deslop",
            role="verifier", model="claude-opus-5-6", harness="claude-sigint", track="repo-a",
        )
        r.hset(store.k_member(room, "v-repo-a-deslop"), "lens", "deslop")
        store.join_member(
            r, room, "v-repo-b-deslop",
            role="verifier", model="claude-opus-5-6", harness="claude-sigint", track="repo-b",
        )
        r.hset(store.k_member(room, "v-repo-b-deslop"), "lens", "deslop")
        r.hset(store.k_meta(room), store.PANEL_STATE_PREFIX + "repo-a", json.dumps({
            "track": "repo-a", "head_sha": SHA_A, "expected_lenses": ["deslop"],
        }))
        r.hset(store.k_meta(room), store.PANEL_STATE_PREFIX + "repo-b", json.dumps({
            "track": "repo-b", "head_sha": SHA_B, "expected_lenses": ["deslop"],
        }))
        store.append_post(
            r, room,
            store.make_fields("v-repo-a-deslop", "coordinator", "Clean.", kind=store.VERDICT, sha=SHA_A, status="PASS"),
        )
        fake_cfg = {"roles": {"verifier": {"writes": False}}}

        track_args = types.SimpleNamespace(room=room, sha=SHA_A, track="repo-a", archive=None, json=True)
        with mock.patch("thebees.cli.thebees_config.load", return_value=fake_cfg), mock.patch("builtins.print"):
            rc = cli.cmd_verdicts(r, track_args)
        self.assertEqual(rc, 0)
        marker = os.path.join(self.tmp.name, SHA_A)
        self.assertTrue(os.path.isfile(marker))
        self.assertTrue(review_gate.verify_marker(SHA_A))
        with open(marker, encoding="utf-8") as handle:
            self.assertIn("track=repo-a", handle.read())

        # Fail-closed: if another declared track targets the same SHA, --track refuses to stamp.
        os.unlink(marker)
        r.hset(store.k_meta(room), store.PANEL_STATE_PREFIX + "repo-b", json.dumps({
            "track": "repo-b", "head_sha": SHA_A, "expected_lenses": ["deslop"],
        }))
        with mock.patch("thebees.cli.thebees_config.load", return_value=fake_cfg), mock.patch("builtins.print"):
            rc = cli.cmd_verdicts(r, track_args)
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(marker))


if __name__ == "__main__":
    unittest.main()
