"""Tests for the optional 3D walkable office addon (`apps/office` + `thebees office`)."""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import fakeredis

REPO_ROOT = Path(__file__).resolve().parents[1]
OFFICE_SRC = str(REPO_ROOT / "apps" / "office" / "src")
if OFFICE_SRC not in sys.path:
    sys.path.insert(0, OFFICE_SRC)

from thebees import cli, store  # noqa: E402
from thebees_office import server as office_server  # noqa: E402
from thebees_office import state as office_state  # noqa: E402


class TestOfficeStateAndServer(unittest.TestCase):
    def setUp(self):
        self._old_env = {
            k: os.environ.get(k)
            for k in ("THEBEES_AGENT", "SWARM_AGENT", "THEBEES_STATE_DIR", "THEBEES_KEY_PREFIX")
        }
        os.environ.pop("THEBEES_AGENT", None)
        os.environ.pop("SWARM_AGENT", None)
        self._tmpdir = tempfile.TemporaryDirectory()
        os.environ["THEBEES_STATE_DIR"] = self._tmpdir.name
        os.environ["THEBEES_KEY_PREFIX"] = "thebees_test_office"
        self.r = fakeredis.FakeRedis(decode_responses=True)

    def tearDown(self):
        self._tmpdir.cleanup()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _seed_room(self, room="demo-room"):
        store.join_member(
            self.r, room, "coordinator",
            role="coordinator", harness="claude", model="claude-opus-4-6",
            track="lead",
        )
        store.join_member(
            self.r, room, "worker-a",
            role="worker", harness="codex", model="gpt-5.4",
            track="backend",
        )
        # Write a private field to confirm it is stripped from API payloads.
        self.r.hset(store.k_member(room, "worker-a"), mapping={
            "state": "working",
            "doing": "Fixing payment idempotency",
            "cost_usd": "0.75",
            "input_tokens": "42000",
            "output_tokens": "3100",
            "worker_pid": "99999",
            "blind": "1",
        })
        store.touch_presence(self.r, room, "worker-a")
        store.touch_presence(self.r, room, "coordinator")
        self.r.hset(store.k_meta(room), mapping={"title": "Payment Sprint", "goal": "Ship safe refunds"})
        self.r.hset(store.k_notes(room, "worker-a"), mapping={"body": "Remember advisory lock", "at": "now"})
        self.r.xadd(store.k_stream(room), store.make_fields("coordinator", "@worker-a", "Start the refactor"))

        log_path = store.room_file(room, "worker-a.log")
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("[12:00:01] Tool: Edit src/refund.py\n[12:00:05] pytest green\n")

    def test_live_snapshot_reads_redis_logs_and_strips_private_fields(self):
        self._seed_room("alpha")
        snap = office_state.build_live_snapshot(self.r, include_headroom=False)

        self.assertEqual(snap["mode"], "live")
        self.assertEqual(snap["totals"]["rooms"], 1)
        self.assertEqual(snap["totals"]["working"], 1)
        rm = snap["rooms"][0]
        self.assertEqual(rm["room"], "alpha")
        self.assertEqual(rm["title"], "Payment Sprint")
        self.assertEqual(rm["goal"], "Ship safe refunds")

        worker = next(m for m in rm["members"] if m["agent"] == "worker-a")
        self.assertEqual(worker["state"], "working")
        self.assertEqual(worker["notes"], "Remember advisory lock")
        self.assertIn("[12:00:05] pytest green", worker["log_tail"])
        self.assertNotIn("worker_pid", worker)
        self.assertNotIn("blind", worker)
        self.assertEqual(worker["appearance"]["model_family"], "codex")
        self.assertEqual(worker["appearance"]["model_label"], "CODEX")
        self.assertIn("skin", worker["appearance"])
        self.assertIn("shirt", worker["appearance"])

    def test_model_family_classification_is_distinct(self):
        self.assertEqual(office_state.model_family_for("claude-opus-4-6", "claude"), "claude")
        self.assertEqual(office_state.model_family_for("gpt-6.2-sol", "codex"), "codex")
        self.assertEqual(office_state.model_family_for("gemini-helium-xhigh", "agy"), "gemini")
        self.assertEqual(office_state.model_family_for("studio/DeepSeek-V4.1", "omp-studio"), "deepseek")
        self.assertEqual(office_state.model_family_for("custom-model", "custom"), "other")

    def test_demo_floor_actions_mutate_state(self):
        floor = office_state.DemoFloor()
        snap0 = floor.snapshot()
        self.assertEqual(snap0["mode"], "demo")
        self.assertGreaterEqual(len(snap0["rooms"]), 3)

        code, res = floor.apply_action("nudge", {"room": "rootfall", "agent": "fx-dev"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])

        snap1 = floor.snapshot()
        r1 = next(r for r in snap1["rooms"] if r["room"] == "rootfall")
        fx = next(m for m in r1["members"] if m["agent"] == "fx-dev")
        self.assertEqual(fx["state"], "working")

        code, _ = floor.apply_action("stop", {"room": "rootfall", "agent": "fx-dev"})
        self.assertEqual(code, 200)
        snap2 = floor.snapshot()
        fx2 = next(m for m in next(r for r in snap2["rooms"] if r["room"] == "rootfall")["members"] if m["agent"] == "fx-dev")
        self.assertEqual(fx2["state"], "retired")

        code, res = floor.apply_action("ultra", {"room": "rootfall", "enabled": True})
        self.assertEqual(code, 200)
        self.assertTrue(res["ultra"])

        # Spawn from Open Seat desk adds a live working member
        code, res = floor.apply_action(
            "spawn",
            {"room": "rootfall", "agent": "ui-polish", "role": "worker", "track": "ui", "brief": "Polish hover states"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["spawned"], "ui-polish")
        snap3 = floor.snapshot()
        r_after = next(r for r in snap3["rooms"] if r["room"] == "rootfall")
        self.assertTrue(any(m["agent"] == "ui-polish" and m["state"] == "working" for m in r_after["members"]))
        # Blocked queue surfaces blocked workers cleanly
        att = snap3["attention_queue"]
        self.assertEqual(len(att), 1)
        self.assertEqual(att[0]["kind"], "blocked")

        # Duplicate spawn, agent=None, & invalid lens rejected
        code, _ = floor.apply_action("spawn", {"room": "rootfall", "agent": "ui-polish", "brief": "dup"})
        self.assertEqual(code, 409)
        code, _ = floor.apply_action("spawn", {"room": "rootfall", "agent": None, "brief": "null-agent"})
        self.assertEqual(code, 400)
        code, _ = floor.apply_action("spawn", {"room": "rootfall", "agent": "bad-lens", "lens": "../etc/passwd", "brief": "x"})
        self.assertEqual(code, 400)

    def test_http_server_csrf_static_sse_and_live_actions(self):
        self._seed_room("beta")
        runtime = office_server.OfficeRuntime(
            redis_client=self.r,
            demo=False,
            include_headroom=False,
        )
        srv = office_server.OfficeHTTPServer(("127.0.0.1", 0), runtime)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            # 1. Index injects CSRF token + frame guard headers
            conn.request("GET", "/")
            resp = conn.getresponse()
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")
            self.assertIn("frame-ancestors 'none'", resp.getheader("Content-Security-Policy") or "")
            m = re.search(r'name="office-token" content="([^"]+)"', html)
            self.assertIsNotNone(m)
            token = m.group(1)
            self.assertEqual(token, runtime.csrf_token)

            # 1b. DNS rebinding guard: foreign Host rejected across /, /api/snapshot, /api/events, /api/action
            evil_host = f"rebind.attacker.example:{port}"
            for ep in ("/", "/api/snapshot", "/api/events", "/api/worker?room=beta&agent=worker-a", "/api/room?room=beta"):
                c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c2.putrequest("GET", ep, skip_host=True)
                c2.putheader("Host", evil_host)
                c2.endheaders()
                r2 = c2.getresponse()
                r2.read()
                self.assertEqual(r2.status, 403, f"expected 403 for foreign Host on {ep}")
                c2.close()

            c3 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            body = json.dumps({"action": "send", "room": "beta", "agent": "worker-a", "body": "evil"}).encode("utf-8")
            c3.putrequest("POST", "/api/action", skip_host=True)
            c3.putheader("Host", evil_host)
            c3.putheader("Content-Type", "application/json")
            c3.putheader("Content-Length", str(len(body)))
            c3.putheader("X-Office-Token", token)
            c3.endheaders()
            c3.send(body)
            r3 = c3.getresponse()
            r3.read()
            self.assertEqual(r3.status, 403)
            c3.close()

            # 1c. Evil Origin rejected on POST even with valid Host + CSRF token
            c4 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c4.request(
                "POST", "/api/action", body=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Office-Token": token,
                    "Origin": "http://evil.example",
                },
            )
            r4 = c4.getresponse()
            r4.read()
            self.assertEqual(r4.status, 403)
            c4.close()

            # 2. Vendored Three.js served cleanly
            conn.request("GET", "/static/vendor/three.module.min.js")
            resp = conn.getresponse()
            js_bytes = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertGreater(len(js_bytes), 100_000)

            # 3. Path traversal to real file outside STATIC_DIR must return exact 403, plus null/long paths handled safely
            conn.request("GET", "/static/../../../pyproject.toml")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)

            conn.request("GET", "/static/app.js%00.png")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400)

            conn.request("GET", "/static/" + "a" * 300)
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 404)

            # 4. POST without CSRF token rejected, invalid body size rejected
            body = json.dumps({"action": "send", "room": "beta", "agent": "worker-a", "body": "hi"}).encode("utf-8")
            conn.request("POST", "/api/action", body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)

            conn.request("POST", "/api/action", body=b"", headers={"Content-Type": "application/json", "X-Office-Token": token})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400)

            oversized = b"{" + b" " * (office_server.MAX_POST_BYTES + 64) + b"}"
            conn.request("POST", "/api/action", body=oversized, headers={"Content-Type": "application/json", "X-Office-Token": token})
            resp = conn.getresponse()
            err_payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 400)
            self.assertIn("size", err_payload["error"])

            conn.request("POST", "/api/action", body=b'{"action":"ultra","room":"beta","enabled":NaN}', headers={"Content-Type": "application/json", "X-Office-Token": token})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400)

            # 5. Valid POST writes to live Redis stream
            conn.request(
                "POST", "/api/action", body=body,
                headers={"Content-Type": "application/json", "X-Office-Token": token},
            )
            resp = conn.getresponse()
            res = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertTrue(res["ok"])
            entries = self.r.xrange(store.k_stream("beta"))
            self.assertTrue(any(f.get("body") == "hi" for _, f in entries))

            # 6. Stop action posts __SHUTDOWN__ + writes stop sentinel
            stop_body = json.dumps({"action": "stop", "room": "beta", "agent": "worker-a"}).encode("utf-8")
            conn.request(
                "POST", "/api/action", body=stop_body,
                headers={"Content-Type": "application/json", "X-Office-Token": token},
            )
            resp = conn.getresponse()
            res = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertEqual(res["stopped"], "worker-a")
            entries = self.r.xrange(store.k_stream("beta"))
            self.assertTrue(any(f.get("body") == store.SHUTDOWN and f.get("to") == "worker-a" for _, f in entries))

            # 7. Non-existent / archived room write rejected (server-side live check, no client flag trust)
            ghost_body = json.dumps({"action": "send", "room": "ghost-room", "body": "nope"}).encode("utf-8")
            conn.request(
                "POST", "/api/action", body=ghost_body,
                headers={"Content-Type": "application/json", "X-Office-Token": token},
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400)

            # 7b. Path traversal, flag injection, stop all, shutdown via send, bad bool/mode, and removed action='done' rejected
            for bad_payload in (
                {"action": "stop", "room": "..", "agent": "worker-a"},
                {"action": "stop", "room": "beta", "agent": ".."},
                {"action": "stop", "room": "beta", "agent": "all"},
                {"action": "restart", "room": "beta", "agent": "--help"},
                {"action": "send", "room": "--url", "body": "nope"},
                {"action": "send", "room": "beta", "agent": "worker-a", "body": store.SHUTDOWN},
                {"action": "ultra", "room": "beta", "enabled": "false"},
                {"action": "set_mode", "mode": "bogus"},
                {"action": "done", "room": "beta"},
                {"action": "spawn", "room": "beta", "agent": None, "brief": "x"},
                {"action": "spawn", "room": "beta", "agent": 123, "brief": "x"},
                {"action": "spawn", "room": "beta", "agent": "--help", "brief": "x"},
                {"action": "spawn", "room": "beta", "agent": "new-w", "role": "root", "brief": "x"},
                {"action": "spawn", "room": "beta", "agent": "new-w", "lens": "/etc/passwd", "brief": "x"},
                {"action": "spawn", "room": "beta", "agent": "new-w", "track": "--evil", "brief": "x"},
                {"action": "spawn", "room": "beta", "agent": "new-w", "workspace": "/nonexistent/office-path", "brief": "x"},
                {"action": "spawn", "room": "beta", "agent": "new-w", "brief": "   "},
            ):
                bad_raw = json.dumps(bad_payload).encode("utf-8")
                conn.request(
                    "POST", "/api/action", body=bad_raw,
                    headers={"Content-Type": "application/json", "X-Office-Token": token},
                )
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 400, f"expected 400 for {bad_payload}")

            # 7b2. Duplicate live member spawn rejected with 409
            dup_raw = json.dumps({"action": "spawn", "room": "beta", "agent": "worker-a", "brief": "dup"}).encode("utf-8")
            conn.request("POST", "/api/action", body=dup_raw, headers={"Content-Type": "application/json", "X-Office-Token": token})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 409)

            # 7c. Non-finite floats & dotdot log guard
            self.assertEqual(office_state._safe_float(float("nan")), 0.0)
            self.assertEqual(office_state._safe_float(float("inf")), 0.0)
            self.assertEqual(office_state._read_member_log("..", "worker-a"), [])

            # 7d. Full worker and room rundown endpoints
            conn.request("GET", "/api/worker?room=beta&agent=worker-a")
            resp = conn.getresponse()
            w_detail = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertTrue(w_detail["ok"])
            self.assertIn("[12:00:05] pytest green", w_detail["log_full"])

            conn.request("GET", "/api/room?room=beta")
            resp = conn.getresponse()
            r_detail = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertEqual(r_detail["room"]["room"], "beta")

            # 8. SSE stream delivers snapshot frame
            sse_conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            sse_conn.request("GET", "/api/events")
            sse_resp = sse_conn.getresponse()
            self.assertEqual(sse_resp.status, 200)
            event_line = sse_resp.readline().decode("utf-8").strip()
            data_line = sse_resp.readline().decode("utf-8").strip()
            self.assertEqual(event_line, "event: snapshot")
            self.assertTrue(data_line.startswith("data: "))
            snap_payload = json.loads(data_line[len("data: "):])
            self.assertEqual(snap_payload["rooms"][0]["room"], "beta")
            sse_conn.close()
            conn.close()
        finally:
            runtime.stop_event.set()
            runtime.bump()
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=3)

    def test_headroom_envelope_windows_list_is_parsed(self):
        env = {
            "accounts": [
                {
                    "id": "claude:claude-rush",
                    "name": "claude-rush",
                    "subtitle": "",
                    "kind": "claude",
                    "vendor": "anthropic",
                    "score": 1.85,
                    "blocked": False,
                    "state": "ok",
                    "windows": [
                        {"length_h": 5.0, "used": 18.4, "left_h": 2.1},
                        {"length_h": 168.0, "used": 42.0, "left_h": 120.0},
                    ],
                },
                {
                    "id": "codex:default",
                    "name": "codex",
                    "subtitle": "pro",
                    "kind": "codex",
                    "score": 9.5,
                    "blocked": True,
                    "state": "blocked",
                    "windows": [
                        {"length_h": 168.0, "used": 91.2, "left_h": 12.0},
                    ],
                },
            ],
        }
        summary = office_state._summarize_headroom_envelope(env)
        self.assertTrue(summary["ok"])
        self.assertEqual(len(summary["accounts"]), 2)
        self.assertEqual(summary["accounts"][0]["pct_5h"], 18.4)
        self.assertEqual(summary["accounts"][0]["pct_7d"], 42.0)
        self.assertEqual(summary["accounts"][1]["name"], "codex · pro")
        self.assertIsNone(summary["accounts"][1]["pct_5h"])
        self.assertEqual(summary["accounts"][1]["pct_7d"], 91.2)
        self.assertTrue(summary["accounts"][1]["blocked"])

    def test_malformed_config_does_not_kill_snapshot_with_system_exit(self):
        bad_cfg = Path(self._tmpdir.name) / "bad.yaml"
        bad_cfg.write_text("roles: [1, 2]\n", encoding="utf-8")
        old_cfg = os.environ.get("THEBEES_CONFIG")
        os.environ["THEBEES_CONFIG"] = str(bad_cfg)
        office_state._HEADROOM_CACHE["data"] = None
        office_state._HEADROOM_CACHE["at"] = 0.0
        try:
            self._seed_room("gamma")
            rt = office_server.OfficeRuntime(redis_client=self.r, demo=False, include_headroom=True)
            snap = rt.snapshot()
            self.assertEqual(snap["totals"]["rooms"], 1)
            self.assertFalse(snap["headroom"]["ok"])
        finally:
            if old_cfg is None:
                os.environ.pop("THEBEES_CONFIG", None)
            else:
                os.environ["THEBEES_CONFIG"] = old_cfg
            office_state._HEADROOM_CACHE["data"] = None

    def test_cli_office_parser_and_worker_refusal(self):
        parser = cli.build_parser()
        args = parser.parse_args(["office", "--demo", "--port", "9011", "--no-open"])
        self.assertEqual(args.cmd, "office")
        self.assertTrue(args.demo)
        self.assertEqual(args.port, 9011)
        self.assertTrue(args.no_open)

        os.environ["THEBEES_AGENT"] = "worker-a"
        rc = cli.main(["office", "--demo", "--no-open"])
        self.assertEqual(rc, 2)
        # Standalone entry point must also refuse worker context
        self.assertEqual(office_server.main(["--demo", "--no-open"]), 2)
        os.environ.pop("THEBEES_AGENT", None)
        # Non-loopback bind and out-of-range port must be refused
        self.assertEqual(office_server.main(["--host", "0.0.0.0", "--demo", "--no-open"]), 2)
        self.assertEqual(office_server.main(["--port", "70000", "--demo", "--no-open"]), 2)


if __name__ == "__main__":
    unittest.main()
