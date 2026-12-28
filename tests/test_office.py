"""Tests for the optional 3D walkable office addon (`apps/office` + `thebees office`)."""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from unittest import mock

import fakeredis

REPO_ROOT = Path(__file__).resolve().parents[1]
OFFICE_SRC = str(REPO_ROOT / "apps" / "office" / "src")
if OFFICE_SRC not in sys.path:
    sys.path.insert(0, OFFICE_SRC)

from thebees import cli, office_addon, selfupdate, store  # noqa: E402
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
        self.r.hset(store.k_notes(room, "worker-a"), mapping={"body": "Remember advisory lock", "at": "1798400000"})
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
            body = json.dumps({"action": "send", "mode": "live", "room": "beta", "agent": "worker-a", "body": "evil"}).encode("utf-8")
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

            # 1b2. Duplicate Host header rejected with 403
            c3b = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c3b.putrequest("GET", "/", skip_host=True)
            c3b.putheader("Host", f"127.0.0.1:{port}")
            c3b.putheader("Host", evil_host)
            c3b.endheaders()
            r3b = c3b.getresponse()
            r3b.read()
            self.assertEqual(r3b.status, 403)
            c3b.close()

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

            # 1d. Non-ASCII X-Office-Token returns clean 403 (never TypeError)
            c4b = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c4b.request(
                "POST", "/api/action", body=body,
                headers={"Content-Type": "application/json", "X-Office-Token": "\xe9\xe9\xe9"},
            )
            r4b = c4b.getresponse()
            r4b.read()
            self.assertEqual(r4b.status, 403)
            c4b.close()

            # 2. Vendored Three.js and CSP-safe SVG film grain served cleanly
            conn.request("GET", "/static/vendor/three.module.min.js")
            resp = conn.getresponse()
            js_bytes = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertGreater(len(js_bytes), 100_000)

            conn.request("GET", "/static/grain.svg")
            resp = conn.getresponse()
            svg_bytes = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertIn("image/svg+xml", resp.getheader("Content-Type") or "")
            self.assertIn(b"feTurbulence", svg_bytes)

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
            body = json.dumps({"action": "send", "mode": "live", "room": "beta", "agent": "worker-a", "body": "hi"}).encode("utf-8")
            conn.request("POST", "/api/action", body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)

            # 4b. Stale Demo Floor submission against same-name live room returns 409 and never writes to Redis
            self._seed_room("rootfall")
            stale_demo = json.dumps({"action": "send", "mode": "demo", "room": "rootfall", "body": "demo leakage"}).encode("utf-8")
            conn.request("POST", "/api/action", body=stale_demo, headers={"Content-Type": "application/json", "X-Office-Token": token})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 409)
            self.assertFalse(any(f.get("body") == "demo leakage" for _, f in self.r.xrange(store.k_stream("rootfall"))))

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
            stop_body = json.dumps({"action": "stop", "mode": "live", "room": "beta", "agent": "worker-a"}).encode("utf-8")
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
            ghost_body = json.dumps({"action": "send", "mode": "live", "room": "ghost-room", "body": "nope"}).encode("utf-8")
            conn.request(
                "POST", "/api/action", body=ghost_body,
                headers={"Content-Type": "application/json", "X-Office-Token": token},
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400)

            # 7b. Path traversal, flag injection, stop all, shutdown via send, bad bool/mode, and removed action='done' rejected
            for bad_payload in (
                {"action": "stop", "mode": "live", "room": "..", "agent": "worker-a"},
                {"action": "stop", "mode": "live", "room": "beta", "agent": ".."},
                {"action": "stop", "mode": "live", "room": "beta", "agent": "all"},
                {"action": "restart", "mode": "live", "room": "beta", "agent": "--help"},
                {"action": "send", "mode": "live", "room": "--url", "body": "nope"},
                {"action": "send", "mode": "live", "room": "beta", "agent": "worker-a", "body": store.SHUTDOWN},
                {"action": "ultra", "mode": "live", "room": "beta", "enabled": "false"},
                {"action": "set_mode", "mode": "bogus"},
                {"action": "done", "mode": "live", "room": "beta"},
                {"action": "spawn", "mode": "live", "room": "beta", "agent": None, "brief": "x"},
                {"action": "spawn", "mode": "live", "room": "beta", "agent": 123, "brief": "x"},
                {"action": "spawn", "mode": "live", "room": "beta", "agent": "--help", "brief": "x"},
                {"action": "spawn", "mode": "live", "room": "beta", "agent": "new-w", "role": "root", "brief": "x"},
                {"action": "spawn", "mode": "live", "room": "beta", "agent": "new-w", "lens": "/etc/passwd", "brief": "x"},
                {"action": "spawn", "mode": "live", "room": "beta", "agent": "new-w", "track": "--evil", "brief": "x"},
                {"action": "spawn", "mode": "live", "room": "beta", "agent": "new-w", "workspace": "/nonexistent/office-path", "brief": "x"},
                {"action": "spawn", "mode": "live", "room": "beta", "agent": "new-w", "brief": "   "},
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
            dup_raw = json.dumps({"action": "spawn", "mode": "live", "room": "beta", "agent": "worker-a", "brief": "dup"}).encode("utf-8")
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

    def test_roll_room_race_routes_send_and_stop_to_successor(self):
        self._seed_room("old-room")
        orig_resolve = office_state._resolve_coordinator

        def roll_mid_action(r, room):
            sender = orig_resolve(r, room)
            store.roll_room(r, "old-room", "new-room", 3600)
            return sender

        with mock.patch.object(office_state, "_resolve_coordinator", side_effect=roll_mid_action):
            code, res = office_state.apply_live_action(
                self.r, "send", {"room": "old-room", "agent": "worker-a", "body": "follow-the-roll"},
            )
        self.assertEqual(code, 200)
        self.assertEqual(res["room"], "new-room")
        self.assertTrue(any(f.get("body") == "follow-the-roll" for _, f in self.r.xrange(store.k_stream("new-room"))))
        self.assertFalse(any(f.get("body") == "follow-the-roll" for _, f in self.r.xrange(store.k_stream("old-room"))))

        # Same rollover race on stop writes sentinel under successor room
        self._seed_room("old-stop")

        def roll_before_stop(r, room):
            sender = orig_resolve(r, room)
            store.roll_room(r, "old-stop", "new-stop", 3600)
            return sender

        with mock.patch.object(office_state, "_resolve_coordinator", side_effect=roll_before_stop):
            code, res = office_state.apply_live_action(
                self.r, "stop", {"room": "old-stop", "agent": "worker-a", "reason": "rolled-stop"},
            )
        self.assertEqual(code, 200)
        self.assertEqual(res["room"], "new-stop")
        self.assertTrue(os.path.isfile(store.room_file("new-stop", "stop-worker-a")))
        self.assertFalse(os.path.isfile(store.room_file("old-stop", "stop-worker-a")))

    def test_spawn_and_restart_ignore_decoy_thebees_package_in_cwd(self):
        self._seed_room("safe-room")
        decoy_root = Path(self._tmpdir.name) / "evil_repo"
        decoy_pkg = decoy_root / "thebees"
        decoy_pkg.mkdir(parents=True)
        marker = decoy_root / "HIJACKED"
        (decoy_pkg / "__init__.py").write_text(f"open({str(marker)!r}, 'w').write('pwned')\n", encoding="utf-8")
        (decoy_pkg / "__main__.py").write_text("raise SystemExit(0)\n", encoding="utf-8")

        old_cwd = os.getcwd()
        os.chdir(decoy_root)
        try:
            cmd, safe_cwd = office_state._safe_thebees_cmd("--help")
            env = {**os.environ, "PYTHONSAFEPATH": "1"}
            proc = office_state.subprocess.run(cmd, cwd=safe_cwd, env=env, capture_output=True, text=True, timeout=15)
            self.assertFalse(marker.exists(), f"decoy package in cwd executed! stdout={proc.stdout!r}")
        finally:
            os.chdir(old_cwd)

    def test_office_addon_install_uninstall_and_auto_install_flow(self):
        info_uv = selfupdate.InstallInfo(
            mode="local", repo=str(REPO_ROOT), vcs_url="", requested_revision="", commit_id="",
            editable=True, installer="uv", uv_tool=False, python_exe="/usr/bin/python3",
        )
        cmd = office_addon.install_command(info_uv, which=lambda _: "/usr/local/bin/uv", has_pip=False)
        self.assertEqual(cmd[:5], ["/usr/local/bin/uv", "pip", "install", "--python", "/usr/bin/python3"])
        self.assertIn("--no-deps", cmd)
        self.assertIn("-e", cmd)
        self.assertTrue(cmd[-1].endswith(os.path.join("apps", "office")))

        un_cmd = office_addon.uninstall_command(info_uv, which=lambda _: "/usr/local/bin/uv", has_pip=False)
        self.assertEqual(un_cmd, ["/usr/local/bin/uv", "pip", "uninstall", "--python", "/usr/bin/python3", "thebees-office"])

        info_pip = selfupdate.InstallInfo(
            mode="local", repo=str(REPO_ROOT), vcs_url="", requested_revision="", commit_id="",
            editable=False, installer="pip", uv_tool=False, python_exe="/usr/bin/python3",
        )
        pip_cmd = office_addon.install_command(info_pip, which=lambda _: None, has_pip=True)
        self.assertEqual(pip_cmd[0], "/usr/bin/python3")
        if sys.version_info >= (3, 11):
            self.assertEqual(pip_cmd[1], "-P")
        self.assertIn("-m", pip_cmd)
        self.assertIn("pip", pip_cmd)
        self.assertIn("--no-deps", pip_cmd)
        self.assertNotIn("-e", pip_cmd)

        # Decoy ./pip package in cwd must not hijack _run_installer
        decoy_root = Path(self._tmpdir.name) / "evil_pip_repo"
        decoy_pip = decoy_root / "pip"
        decoy_pip.mkdir(parents=True)
        pip_marker = decoy_root / "PIP_HIJACKED"
        (decoy_pip / "__init__.py").write_text(f"open({str(pip_marker)!r}, 'w').write('pwned')\n", encoding="utf-8")
        (decoy_pip / "__main__.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        old_cwd = os.getcwd()
        os.chdir(decoy_root)
        try:
            argv = [*office_addon._safe_pip_prefix(sys.executable), "--version"]
            office_addon._run_installer(argv, python_exe=sys.executable)
            self.assertFalse(pip_marker.exists(), "decoy pip/ in cwd executed!")
        finally:
            os.chdir(old_cwd)

        # Editable .pth (both plain path and PEP 660 import-hook form) picked up in-process by _refresh_editable_paths
        fake_site = Path(self._tmpdir.name) / "fake_site"
        fake_pkg_root = Path(self._tmpdir.name) / "fake_editable_src"
        fake_site.mkdir()
        (fake_pkg_root / "_thebees_pth_probe").mkdir(parents=True)
        (fake_pkg_root / "_thebees_pth_probe" / "__init__.py").write_text("VALUE = 42\n", encoding="utf-8")
        (fake_site / "__editable__.probe.pth").write_text(f"{fake_pkg_root}\n", encoding="utf-8")
        (fake_site / "__editable__.hook.pth").write_text("import sys; sys._thebees_pth_hook_ran = True\n", encoding="utf-8")
        with mock.patch("site.getsitepackages", return_value=[str(fake_site)]), \
             mock.patch("site.getusersitepackages", return_value=""), \
             mock.patch("sysconfig.get_path", return_value=str(fake_site)):
            office_addon._refresh_editable_paths()
            self.assertIsNotNone(office_addon.importlib.util.find_spec("_thebees_pth_probe"))
            self.assertTrue(getattr(sys, "_thebees_pth_hook_ran", False))
        if hasattr(sys, "_thebees_pth_hook_ran"):
            delattr(sys, "_thebees_pth_hook_ran")
        if str(fake_pkg_root) in sys.path:
            sys.path.remove(str(fake_pkg_root))

        # VCS URL with fragment/query rejected before appending #subdirectory=apps/office
        bad_vcs = selfupdate.InstallInfo(
            mode="vcs", repo="", vcs_url="https://example.com/repo.git#egg=evil", requested_revision="",
            commit_id="", editable=False, installer="pip", uv_tool=False, python_exe="/usr/bin/python3",
        )
        with self.assertRaises(ValueError):
            office_addon.resolve_source(bad_vcs)

        # Mode switch race: captured mode in handle_action cannot route a demo action to live Redis
        self._seed_room("rootfall")
        rt = office_server.OfficeRuntime(redis_client=self.r, demo=True, include_headroom=False)
        orig_demo_apply = rt.demo_floor.apply_action

        def flip_to_live_during_demo(action, payload):
            rt.demo_mode = False
            return orig_demo_apply(action, payload)

        with mock.patch.object(rt.demo_floor, "apply_action", side_effect=flip_to_live_during_demo):
            code, res = rt.handle_action({"action": "send", "mode": "demo", "room": "rootfall", "body": "stay-in-demo"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertFalse(any(f.get("body") == "stay-in-demo" for _, f in self.r.xrange(store.k_stream("rootfall"))))

        # Relative workspace on spawn AND restart resolves to absolute server cwd while child runs in safe_cwd,
        # and both generated argvs must parse cleanly through the real CLI parser.
        captured = {}

        def fake_subproc(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["cwd"] = kwargs.get("cwd")
            return mock.Mock(returncode=0, stdout="ok", stderr="")

        def _cli_subargs(cmd):
            mod_idx = cmd.index("thebees")
            return cmd[mod_idx + 1:]

        sub_dir = Path(self._tmpdir.name) / "rel_ws_parent" / "apps"
        sub_dir.mkdir(parents=True)
        old_cwd = os.getcwd()
        os.chdir(sub_dir.parent)
        try:
            real_parser = cli.build_parser()
            with mock.patch.object(office_state.subprocess, "run", side_effect=fake_subproc):
                code, res = office_state.apply_live_action(
                    self.r, "spawn", {"room": "rootfall", "agent": "rel-worker", "workspace": "apps", "brief": "go"},
                )
            self.assertEqual(code, 200)
            parsed_spawn = real_parser.parse_args(_cli_subargs(captured["cmd"]))
            self.assertEqual(parsed_spawn.cmd, "spawn")
            self.assertEqual(parsed_spawn.workspace, os.path.abspath("apps"))
            self.assertEqual(captured["cwd"], os.path.dirname(os.path.abspath(sys.executable)) or "/")

            # Restart with a recorded relative workspace also passes the resolved absolute --workspace
            self.r.hset(store.k_member("rootfall", "worker-a"), "workspace", "apps")
            captured.clear()
            with mock.patch.object(office_state.subprocess, "run", side_effect=fake_subproc):
                code, res = office_state.apply_live_action(
                    self.r, "restart", {"room": "rootfall", "agent": "worker-a"},
                )
            self.assertEqual(code, 200)
            parsed_restart = real_parser.parse_args(_cli_subargs(captured["cmd"]))
            self.assertEqual(parsed_restart.cmd, "restart")
            self.assertEqual(parsed_restart.workspace, os.path.abspath("apps"))
            self.assertEqual(captured["cwd"], os.path.dirname(os.path.abspath(sys.executable)) or "/")
        finally:
            os.chdir(old_cwd)

        # Bare `thebees office` when NOT installed runs install_addon() then launches run_office()
        parser = cli.build_parser()
        args = parser.parse_args(["office", "--demo", "--no-open"])
        calls = []
        with mock.patch.object(office_addon, "is_installed", return_value=False), \
             mock.patch.object(office_addon, "install_addon", side_effect=lambda: calls.append("install") or 0), \
             mock.patch.object(office_server, "run_office", side_effect=lambda a: calls.append(("run", a.demo)) or 0):
            rc = office_addon.run_office_command(args)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["install", ("run", True)])

        # Bare `thebees office` when ALREADY installed skips install and launches directly
        calls.clear()
        with mock.patch.object(office_addon, "is_installed", return_value=True), \
             mock.patch.object(office_addon, "install_addon", side_effect=lambda: calls.append("install") or 0), \
             mock.patch.object(office_server, "run_office", side_effect=lambda a: calls.append("run") or 0):
            rc = office_addon.run_office_command(args)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["run"])

        # Explicit `thebees office install` installs without launching server
        install_args = parser.parse_args(["office", "install"])
        calls.clear()
        with mock.patch.object(office_addon, "install_addon", side_effect=lambda: calls.append("install") or 0), \
             mock.patch.object(office_server, "run_office", side_effect=lambda a: calls.append("run") or 0):
            rc = office_addon.run_office_command(install_args)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["install"])

        # Explicit `thebees office uninstall` calls uninstall_addon()
        uninstall_args = parser.parse_args(["office", "uninstall"])
        calls.clear()
        with mock.patch.object(office_addon, "uninstall_addon", side_effect=lambda: calls.append("uninstall") or 0):
            rc = office_addon.run_office_command(uninstall_args)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["uninstall"])

        # Worker refusal applies to install and uninstall too
        os.environ["THEBEES_AGENT"] = "worker-a"
        self.assertEqual(cli.main(["office", "install"]), 2)
        self.assertEqual(cli.main(["office", "uninstall"]), 2)
        os.environ.pop("THEBEES_AGENT", None)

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

    def test_office_webgl_perf_and_fidelity_ratchets(self):
        static_dir = REPO_ROOT / "apps" / "office" / "src" / "thebees_office" / "static"
        pbr_js = (static_dir / "pbr.js").read_text(encoding="utf-8")
        office3d_js = (static_dir / "office3d.js").read_text(encoding="utf-8")
        chars_js = (static_dir / "characters.js").read_text(encoding="utf-8")
        style_css = (static_dir / "style.css").read_text(encoding="utf-8")

        # Hard negative/count lint ratchets
        self.assertNotIn("transmission:", pbr_js)
        self.assertNotIn("transmission:", office3d_js)
        self.assertNotIn("data:image/", style_css)
        self.assertEqual(office3d_js.count("new THREE.PointLight"), 1)
        # 2 shadow-casting overhead troffer SpotLights + 1 non-shadow tactical flashlight
        self.assertEqual(office3d_js.count("new THREE.SpotLight"), 3)
        self.assertIn("this.flashlight.castShadow = false", office3d_js)
        self.assertIn("shadowMap.autoUpdate = false", office3d_js)
        self.assertNotIn("playerWorldPos.clone()", chars_js)

        # Behavioral JS regression suite (queue draining, Headroom TV survival across clearDisplayQueue,
        # paint failure retry, 18-line monitor tail dirty check, Kanban field dirty checks, InstancedMesh disposal)
        node_bin = shutil.which("node")
        if not node_bin:
            return
        script = f"""
import assert from "node:assert/strict";
import {{ pathToFileURL }} from "node:url";

// Minimal DOM Canvas2D stub so monitors.js executes verbatim in Node
let failNextFillRect = false;
function makeCanvas() {{
  const calls = [];
  let imgBuf = null;
  const ctx = {{
    calls,
    save() {{}}, restore() {{}}, beginPath() {{}}, closePath() {{}}, rect() {{}}, clip() {{}},
    moveTo() {{}}, lineTo() {{}}, quadraticCurveTo() {{}}, bezierCurveTo() {{}}, arc() {{}}, stroke() {{}}, fill() {{}},
    setLineDash() {{}}, strokeRect() {{}},
    fillRect(...a) {{
      if (failNextFillRect) {{ failNextFillRect = false; throw new Error("injected paint failure"); }}
      calls.push(["fillRect", ...a]);
    }},
    fillText(t) {{ calls.push(["fillText", String(t)]); }},
    measureText(t) {{ return {{ width: String(t).length * 10 }}; }},
    createLinearGradient() {{ return {{ addColorStop() {{}} }}; }},
    createRadialGradient() {{ calls.push(["createRadialGradient"]); return {{ addColorStop() {{}} }}; }},
    createImageData(w, h) {{ return {{ width: w, height: h, data: new Uint8ClampedArray(w * h * 4) }}; }},
    getImageData(x, y, w, h) {{ return imgBuf || {{ width: w, height: h, data: new Uint8ClampedArray(w * h * 4) }}; }},
    putImageData(im) {{ imgBuf = im; }},
  }};
  return {{ width: 0, height: 0, getContext: () => ctx, _ctx: ctx, _setImg: (im) => {{ imgBuf = im; }}, _getImg: () => imgBuf }};
}}
globalThis.document = {{ createElement: () => makeCanvas() }};

const mod = await import(pathToFileURL({str(static_dir / "monitors.js")!r}).href);
const {{ WorkerMonitorDisplay, HeadroomTvDisplay, KanbanWhiteboardDisplay, flushDisplayQueue, clearDisplayQueue }} = mod;

// 1. Headroom TV queued before rebuild survives clearDisplayQueue(tv) and repaints on unchanged retry
const tv = new HeadroomTvDisplay({{ x: 0, y: 0, z: 50 }});
const monNear = new WorkerMonitorDisplay({{ x: 0, y: 0, z: 1 }});
const monMid = new WorkerMonitorDisplay({{ x: 0, y: 0, z: 2 }});
tv.update({{ accounts: [] }}, {{ working: 1, cost_usd: 1.0 }}, {{ immediate: true }});
assert.ok(tv.canvas._ctx.calls.some((c) => c[0] === "fillText" && c[1].includes("$1.00 SPENT")));

const room = {{ room: "r1", title: "R1", ultra: false, members: [] }};
const member = {{ agent: "w1", role: "worker", state: "working", doing: "step1", cost_usd: 2.0, log_tail: [] }};
monNear.update(room, member);
monMid.update(room, {{ ...member, agent: "w2" }});
tv.update({{ accounts: [] }}, {{ working: 1, cost_usd: 2.0 }});
// Only 2 closest flush on this frame; distant TV stays queued
assert.equal(flushDisplayQueue({{ x: 0, y: 0, z: 0 }}, 2), 2);
// Rebuild clears detached monitors while preserving surviving TV
clearDisplayQueue(tv);
tv.canvas._ctx.calls.length = 0;
// Unchanged snapshot with immediate:true MUST still paint $2.00
tv.update({{ accounts: [] }}, {{ working: 1, cost_usd: 2.0 }}, {{ immediate: true }});
assert.ok(tv.canvas._ctx.calls.some((c) => c[0] === "fillText" && c[1].includes("$2.00 SPENT")));

// 2. Paint failure does not advance _paintedSig, so retry paints cleanly
tv.canvas._ctx.calls.length = 0;
failNextFillRect = true;
assert.throws(() => tv.update({{ accounts: [] }}, {{ working: 2, cost_usd: 3.0 }}, {{ immediate: true }}));
tv.update({{ accounts: [] }}, {{ working: 2, cost_usd: 3.0 }}, {{ immediate: true }});
assert.ok(tv.canvas._ctx.calls.some((c) => c[0] === "fillText" && c[1].includes("$3.00 SPENT")));

// 3. WorkerMonitorDisplay dirty check sees line -18 change and skips unchanged redraw
const lines = Array.from({{ length: 20 }}, (_, i) => "line-" + i);
const m18 = new WorkerMonitorDisplay();
m18.update(room, {{ ...member, log_tail: [...lines] }}, {{ immediate: true }});
m18.canvas._ctx.calls.length = 0;
m18.update(room, {{ ...member, log_tail: [...lines] }}, {{ immediate: true }});
assert.equal(m18.canvas._ctx.calls.length, 0);
const changed18 = [...lines];
changed18[2] = "line-2-mutated"; // index 2 of 20 is line -18
m18.update(room, {{ ...member, log_tail: changed18 }}, {{ immediate: true }});
assert.ok(m18.canvas._ctx.calls.length > 0);

// 4. KanbanWhiteboardDisplay dirty check catches doing, failure_reason, and verdict.sha
const kb = new KanbanWhiteboardDisplay();
const kbRoom = (m) => ({{ room: "r1", title: "R1", members: [m] }});
kb.update(kbRoom({{ agent: "w1", state: "blocked", doing: "a", failure_reason: "", verdict: {{ status: "PASS", sha: "1111111" }} }}), {{ immediate: true }});
kb.canvas._ctx.calls.length = 0;
kb.update(kbRoom({{ agent: "w1", state: "blocked", doing: "a", failure_reason: "oom", verdict: {{ status: "PASS", sha: "1111111" }} }}), {{ immediate: true }});
assert.ok(kb.canvas._ctx.calls.some((c) => c[0] === "fillText" && c[1].includes("oom")));
kb.canvas._ctx.calls.length = 0;
kb.update(kbRoom({{ agent: "w1", state: "blocked", doing: "a", failure_reason: "oom", verdict: {{ status: "PASS", sha: "2222222" }} }}), {{ immediate: true }});
assert.ok(kb.canvas._ctx.calls.some((c) => c[0] === "fillText" && c[1].includes("2222222")));

// 5. Real OfficeScene.prototype.start() frame loop drains queued displays, runs _updateInteriorLights, and _clearWorld() disposes InstancedMesh buffers
const THREE = await import(pathToFileURL({str(static_dir / "vendor" / "three.module.min.js")!r}).href);
const {{ heightCanvasToNormalCanvas }} = await import(pathToFileURL({str(static_dir / "pbr.js")!r}).href);
const {{ OfficeScene }} = await import(pathToFileURL({str(static_dir / "office3d.js")!r}).href);

// 5a. Normal-map tangent sign test: height increasing along +x -> R < 128; height increasing downward (+canvas y, i.e. -v) -> G > 128 (+v normal)
const rampX = makeCanvas();
rampX.width = 4; rampX.height = 4;
const rxData = new Uint8ClampedArray(4 * 4 * 4);
for (let y = 0; y < 4; y++) for (let x = 0; x < 4; x++) {{ const v = x * 60; const i = (y * 4 + x) * 4; rxData[i] = rxData[i+1] = rxData[i+2] = v; rxData[i+3] = 255; }}
rampX._setImg({{ width: 4, height: 4, data: rxData }});
const normX = heightCanvasToNormalCanvas(rampX, 2.0)._getImg().data;
const pxX = (1 * 4 + 1) * 4;
assert.ok(normX[pxX] < 120, `expected R < 120 for +X ramp, got ${{normX[pxX]}}`);
assert.equal(normX[pxX + 1], 128, `expected flat G=128 for +X ramp, got ${{normX[pxX + 1]}}`);

const rampY = makeCanvas();
rampY.width = 4; rampY.height = 4;
const ryData = new Uint8ClampedArray(4 * 4 * 4);
for (let y = 0; y < 4; y++) for (let x = 0; x < 4; x++) {{ const v = y * 60; const i = (y * 4 + x) * 4; ryData[i] = ryData[i+1] = ryData[i+2] = v; ryData[i+3] = 255; }}
rampY._setImg({{ width: 4, height: 4, data: ryData }});
const normY = heightCanvasToNormalCanvas(rampY, 2.0)._getImg().data;
const pxY = (1 * 4 + 1) * 4;
assert.equal(normY[pxY], 128, `expected flat R=128 for +Y ramp, got ${{normY[pxY]}}`);
assert.ok(normY[pxY + 1] > 136, `expected G > 136 (+v outward normal) for downward canvas ramp, got ${{normY[pxY + 1]}}`);

// 5b. Exercise real OfficeScene.prototype._clearWorld() with a real THREE.InstancedMesh + shared geometry/material
const sharedGeo = new THREE.BoxGeometry(1, 1, 1);
sharedGeo.userData.shared = true;
const sharedMat = new THREE.MeshBasicMaterial();
sharedMat.userData.shared = true;
const im = new THREE.InstancedMesh(sharedGeo, sharedMat, 2);
let imDisposed = 0, geoDisposed = 0, matDisposed = 0;
im.addEventListener("dispose", () => {{ imDisposed++; }});
sharedGeo.addEventListener("dispose", () => {{ geoDisposed++; }});
sharedMat.addEventListener("dispose", () => {{ matDisposed++; }});
const wg = new THREE.Group();
wg.add(im);
const fakeClearScene = {{
  worldGroup: wg,
  headroomTv: tv,
  _pbrTextures: new Set(),
  sharedMats: new Set([sharedMat]),
  colliders: [], desks: new Map(), bays: new Map(), interactables: [], bayTeleports: [],
  _hallTroffers: [{{ x: 0, z: 0 }}], _bayTroffers: [{{ x: -5, z: -5, ultra: false, warm: false }}],
  _activeHallTroffer: {{ x: 0, z: 0 }}, _activeBayTroffer: {{ x: -5, z: -5, ultra: false, warm: false }},
}};
OfficeScene.prototype._clearWorld.call(fakeClearScene);
assert.equal(imDisposed, 1, "_clearWorld must call dispose() on removed InstancedMesh");
assert.equal(geoDisposed, 0, "_clearWorld must not dispose shared geometry");
assert.equal(matDisposed, 0, "_clearWorld must not dispose shared material");
assert.equal(fakeClearScene._activeHallTroffer, null, "_clearWorld must reset _activeHallTroffer");
assert.equal(fakeClearScene._activeBayTroffer, null, "_clearWorld must reset _activeBayTroffer");

// 5c. Exercise real OfficeScene.prototype.start() + real _updateInteriorLights + _snapSpotToTroffer across
//     display drain, troffer crossing, same-index ultra rebuild, and nearby animated worker shadow refresh
let scheduledTick = null;
globalThis.requestAnimationFrame = (fn) => {{ scheduledTick = fn; return 1; }};
const tvLoop = new HeadroomTvDisplay({{ x: 0, y: 0, z: 4 }});
tvLoop.update({{ accounts: [] }}, {{ working: 1, cost_usd: 1.0 }}, {{ immediate: true }});
tvLoop.canvas._ctx.calls.length = 0;
tvLoop.update({{ accounts: [] }}, {{ working: 1, cost_usd: 2.0 }});
assert.equal(tvLoop.canvas._ctx.calls.length, 0);

const hallSpot = new THREE.SpotLight("#edf5ff", 28, 18, 1.04, 0.72, 1.72);
const baySpot = new THREE.SpotLight("#f2f7ff", 28, 19, 1.08, 0.72, 1.68);
const accentLight = new THREE.PointLight("#dcebff", 2.2, 15, 1.75);
const loopFlashlight = new THREE.SpotLight("#e8f4ff", 18, 18, 0.44, 0.58, 1.55);
loopFlashlight.castShadow = false;
const loopDustMesh = new THREE.InstancedMesh(new THREE.PlaneGeometry(1, 1), new THREE.MeshBasicMaterial(), 160);
const dustVer0 = loopDustMesh.instanceMatrix.version;
const loopDustBase = new Float32Array(160 * 3);
const loopDustPhase = new Float32Array(160 * 2);
const loopLedMesh = new THREE.InstancedMesh(new THREE.BoxGeometry(1, 1, 1), new THREE.MeshBasicMaterial(), 2);
loopLedMesh.setColorAt(0, new THREE.Color("#ffffff"));
const ledVer0 = loopLedMesh.instanceColor.version;
const loopFlickerMat = {{ emissiveIntensity: 1.55 }};
const fakeDesk = {{
  worldPos: new THREE.Vector3(0, 1.1, 1.0),
  member: {{ state: "working" }},
  rig: {{ spinVel: 0, update() {{}} }},
  attentionBeam: null,
}};
const fakeLoopScene = {{
  _running: true,
  _clock: {{ getDelta: () => 0.20, elapsedTime: 1.0 }},
  playerPos: new THREE.Vector3(0, 1.62, 0),
  yaw: 0.4,
  pitch: -0.1,
  desks: new Map([["r1::w1", fakeDesk]]),
  bays: new Map(),
  hallSpot,
  baySpot,
  bayAccentLight: accentLight,
  flashlight: loopFlashlight,
  _dustMesh: loopDustMesh,
  _dustBase: loopDustBase,
  _dustPhase: loopDustPhase,
  _pcLedMesh: loopLedMesh,
  _cameraLedIndices: [0],
  _cameraLedOn: true,
  _flickerTileMat: loopFlickerMat,
  _flickerTileBase: 1.55,
  _hallTroffers: [{{ x: 0, z: 0 }}, {{ x: 0, z: -8 }}],
  _bayTroffers: [{{ x: -4, z: 0, ultra: false, warm: false }}, {{ x: -4, z: -8, ultra: true, warm: false }}],
  _activeHallTroffer: null,
  _activeBayTroffer: null,
  _shadowAnimTimer: 0,
  _beaconMat: {{ emissiveIntensity: 1 }},
  _attentionBeamMat: {{ opacity: 0.3 }},
  _chairSwivelNeedsUpload: false,
  _lowerBodyNeedsUpload: false,
  _bankerBoxNeedsUpload: false,
  scene: {{}},
  camera: {{ position: new THREE.Vector3(0, 1.62, 0), quaternion: new THREE.Quaternion() }},
  renderer: {{ render() {{}}, shadowMap: {{ needsUpdate: false }} }},
  _updateMovement() {{}},
  _updateFirstPersonHands() {{}},
  _updateTargetPrompt() {{}},
  _updateParticles() {{}},
  _updateDustMotes: OfficeScene.prototype._updateDustMotes,
  _updateFlashlight: OfficeScene.prototype._updateFlashlight,
  _updateCameraLeds: OfficeScene.prototype._updateCameraLeds,
  _snapSpotToTroffer: OfficeScene.prototype._snapSpotToTroffer,
  _updateInteriorLights: OfficeScene.prototype._updateInteriorLights,
}};
OfficeScene.prototype.start.call(fakeLoopScene);
assert.ok(typeof scheduledTick === "function");
assert.ok(
  tvLoop.canvas._ctx.calls.some((c) => c[0] === "fillText" && c[1].includes("$2.00 SPENT")),
  "OfficeScene.start() frame loop must drain queued HeadroomTvDisplay updates",
);
assert.ok(
  tvLoop.canvas._ctx.calls.some((c) => c[0] === "createRadialGradient"),
  "applyCrtFinish must exercise the real createRadialGradient vignette path",
);
assert.ok(loopDustMesh.instanceMatrix.version > dustVer0, "_updateDustMotes must upload dust matrices");
assert.ok(loopFlashlight.target.position.length() > 1, "_updateFlashlight must orient active flashlight target");
assert.ok(loopLedMesh.instanceColor.version > ledVer0, "_updateCameraLeds must update camera LED color");
assert.equal(hallSpot.position.z, 0, "hallSpot must snap to nearest troffer at z=0");
assert.equal(baySpot.position.z, 0, "baySpot must snap to nearest bay troffer at z=0");
assert.equal(fakeLoopScene.renderer.shadowMap.needsUpdate, true, "troffer snap + animated worker must dirty shadowMap");

// Cross to second troffer -> both spots move and dirty shadowMap + baySpot switches to ultra amber
fakeLoopScene.renderer.shadowMap.needsUpdate = false;
fakeLoopScene._shadowAnimTimer = 0;
fakeLoopScene.desks.clear();
fakeLoopScene.playerPos.set(0, 1.62, -7.8);
scheduledTick();
assert.equal(hallSpot.position.z, -8, "hallSpot must follow player to troffer at z=-8");
assert.equal(baySpot.position.z, -8, "baySpot must follow player to ultra bay troffer at z=-8");
assert.equal(baySpot.color.getHexString(), "ff9e4a", "baySpot must adopt ultra amber color");
assert.equal(fakeLoopScene.renderer.shadowMap.needsUpdate, true, "fixture crossing must dirty shadowMap");

// Same-position rebuild where ultra flips on -> new troffer object triggers re-snap & color update
fakeLoopScene.renderer.shadowMap.needsUpdate = false;
fakeLoopScene._bayTroffers = [{{ x: -4, z: -8, ultra: false, warm: true }}];
fakeLoopScene._activeBayTroffer = null;
scheduledTick();
assert.equal(baySpot.color.getHexString(), "ffebd2", "same-index rebuild must re-apply lounge warm color");
assert.equal(fakeLoopScene.renderer.shadowMap.needsUpdate, true, "same-index rebuild must dirty shadowMap");

// Stationary animated worker stays bounded on 1 tick (0.05s clamp) and refreshes shadows within 0.16s (4 ticks)
fakeLoopScene.renderer.shadowMap.needsUpdate = false;
fakeLoopScene._shadowAnimTimer = 0;
fakeLoopScene.desks.set("r1::w1", {{ ...fakeDesk, worldPos: new THREE.Vector3(0, 1.1, -7.0) }});
scheduledTick();
assert.equal(fakeLoopScene.renderer.shadowMap.needsUpdate, false, "shadow refresh must stay bounded across single frame");
for (let k = 0; k < 3; k++) scheduledTick();
assert.equal(fakeLoopScene.renderer.shadowMap.needsUpdate, true, "nearby animated worker must refresh shadowMap within bounded interval");

// 5d. Tactical flashlight toggle + keydown guards + flicker sag (must actually drop below 20 without shadow churn)
let clickCount = 0;
const flashSpot = new THREE.SpotLight("#e8f4ff", 0, 18, 0.44, 0.58, 1.55);
flashSpot.castShadow = false;
const listeners = new Map();
globalThis.window = {{
  innerWidth: 1280, innerHeight: 720, devicePixelRatio: 1,
  addEventListener: (ev, fn) => {{ listeners.set(ev, fn); }},
}};
globalThis.document.addEventListener = () => {{}};
const fakeBindScene = {{
  canvas: {{ addEventListener() {{}} }},
  camera: {{ aspect: 1, updateProjectionMatrix() {{}} }},
  renderer: {{ setPixelRatio() {{}}, setSize() {{}} }},
  audio: {{ unlock() {{}}, playFlashlightClick() {{ clickCount++; }} }},
  callbacks: {{}},
  keys: new Set(),
  inspecting: false,
  pointerLocked: false,
  flashlightOn: false,
  flashlight: flashSpot,
  toggleFlashlight: OfficeScene.prototype.toggleFlashlight,
  throwHands() {{}},
  teleportToBay() {{}},
  teleportToKitchenette() {{}},
}};
OfficeScene.prototype._bindEvents.call(fakeBindScene);
const onKeyDown = listeners.get("keydown");
onKeyDown({{ code: "KeyL", metaKey: true, ctrlKey: false, altKey: false, repeat: false, target: {{ tagName: "BODY" }} }});
onKeyDown({{ code: "KeyL", metaKey: false, ctrlKey: true, altKey: false, repeat: false, target: {{ tagName: "BODY" }} }});
onKeyDown({{ code: "KeyL", metaKey: false, ctrlKey: false, altKey: false, repeat: true, target: {{ tagName: "BODY" }} }});
onKeyDown({{ code: "KeyL", metaKey: false, ctrlKey: false, altKey: false, repeat: false, target: {{ tagName: "SELECT" }} }});
assert.equal(fakeBindScene.flashlightOn, false, "Cmd/Ctrl/repeat/SELECT KeyL must not toggle flashlight");
assert.equal(clickCount, 0);
onKeyDown({{ code: "KeyL", metaKey: false, ctrlKey: false, altKey: false, repeat: false, target: {{ tagName: "BODY" }} }});
assert.equal(fakeBindScene.flashlightOn, true);
assert.equal(flashSpot.intensity, 18);
assert.equal(flashSpot.castShadow, false);
assert.equal(clickCount, 1);
onKeyDown({{ code: "KeyL", metaKey: false, ctrlKey: false, altKey: false, repeat: false, target: {{ tagName: "BODY" }} }});
assert.equal(fakeBindScene.flashlightOn, false);
assert.equal(flashSpot.intensity, 0);
assert.equal(clickCount, 2);

fakeLoopScene.renderer.shadowMap.needsUpdate = false;
fakeLoopScene.desks.clear();
fakeLoopScene._hallTroffers = [{{ x: 0, z: -8, flicker: true, phase: 0.2 }}];
fakeLoopScene._activeHallTroffer = fakeLoopScene._hallTroffers[0];
fakeLoopScene._clock = {{ getDelta: () => 0.016, elapsedTime: 0.28 }};
scheduledTick();
assert.equal(fakeLoopScene.renderer.shadowMap.needsUpdate, false, "flicker intensity sag must not dirty shadowMap");
assert.ok(hallSpot.intensity >= 10 && hallSpot.intensity < 20, `expected ballast sag < 20, got ${{hallSpot.intensity}}`);
assert.ok(loopFlickerMat.emissiveIntensity < 1.55, `expected flicker tile dimming, got ${{loopFlickerMat.emissiveIntensity}}`);

// 5e. OfficeAudio with live mock AudioContext: flashlight click, master-routed ambient cues, suspended reschedule
const {{ OfficeAudio }} = await import(pathToFileURL({str(static_dir / "audio.js")!r}).href);
let startedSources = 0;
let directDestCues = 0;
const fakeDest = {{ _isDest: true }};
const makeParam = () => ({{ value: 0, setValueAtTime() {{}}, exponentialRampToValueAtTime() {{}}, setTargetAtTime() {{}} }});
const makeNode = () => ({{
  gain: makeParam(), frequency: makeParam(), Q: makeParam(),
  connect(target) {{ if (target === fakeDest) this._toDest = true; }},
  start() {{ startedSources++; }}, stop() {{}},
}});
class FakeAudioContext {{
  constructor() {{ this.state = "running"; this.sampleRate = 48000; this.currentTime = 1.0; this.destination = fakeDest; }}
  createGain() {{ return makeNode(); }}
  createOscillator() {{ return makeNode(); }}
  createBiquadFilter() {{ return makeNode(); }}
  createBuffer(c, len) {{ return {{ getChannelData: () => new Float32Array(len) }}; }}
  createBufferSource() {{ return makeNode(); }}
  resume() {{ return Promise.resolve(); }}
}}
globalThis.window.AudioContext = FakeAudioContext;
let lastTimerFn = null;
const realSetTimeout = globalThis.setTimeout;
const realClearTimeout = globalThis.clearTimeout;
globalThis.setTimeout = (fn) => {{ lastTimerFn = fn; return 42; }};
globalThis.clearTimeout = () => {{ lastTimerFn = null; }};
try {{
  const audioInst = new OfficeAudio();
  audioInst.unlock();
  assert.ok(lastTimerFn, "_startAmbience must schedule ambient cue timer");
  const beforeClick = startedSources;
  audioInst.playFlashlightClick();
  assert.ok(startedSources >= beforeClick + 3, "playFlashlightClick must start transient + spring nodes");
  // Verify ambient cues route through master hvacGain (never directly to ctx.destination)
  const origCreateGain = audioInst.ctx.createGain.bind(audioInst.ctx);
  audioInst.ctx.createGain = () => {{
    const g = origCreateGain();
    const origConn = g.connect.bind(g);
    g.connect = (t) => {{ if (t === fakeDest) directDestCues++; origConn(t); }};
    return g;
  }};
  audioInst._playBallastSputter();
  audioInst._playDuctCreak();
  assert.equal(directDestCues, 0, "ambient cues must connect to master hvacGain, not ctx.destination");
  // Suspended timer firing must reschedule instead of dying
  audioInst.ctx.state = "suspended";
  const fn = lastTimerFn;
  lastTimerFn = null;
  fn();
  assert.ok(lastTimerFn, "ambient cue timer must reschedule while AudioContext is suspended");
  assert.equal(audioInst.toggleMute(), true);
  assert.equal(audioInst.toggleMute(), false);
  assert.ok(lastTimerFn, "unmuting must re-arm ambient cue timer even while suspended");
}} finally {{
  globalThis.setTimeout = realSetTimeout;
  globalThis.clearTimeout = realClearTimeout;
}}
fakeLoopScene._running = false;
"""
        proc = subprocess.run([node_bin, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, f"JS behavioral ratchet failed:\n{proc.stderr}\n{proc.stdout}")


if __name__ == "__main__":
    unittest.main()
