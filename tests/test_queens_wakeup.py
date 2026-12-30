"""Tests for Queens cursor-backed tail/watch, harness hooks, MCP channel push, and init --queens-hooks."""
from __future__ import annotations

import argparse
import io
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from thebees import cli, queens, queens_mcp, setup, store


class _MiniHub:
    """In-process stdlib HTTP/SSE implementation of the Queens v1 wire protocol with fault hooks."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.queens: dict[str, dict] = {}
        self.join_payloads: list[dict] = []
        self.rooms: dict[str, list[dict]] = {}
        self.next_ids: dict[str, int] = {}
        self.closed = False
        self.room_errors: dict[str, int] = {}
        self.stream_once_errors: dict[str, list[int]] = {}
        self.stream_opens: int = 0
        self.msg_delay_s: float = 0.0
        self.msg_hang_event: threading.Event | None = None
        self.msg_requests: int = 0
        hub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_PUT(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                parsed = urllib.parse.urlparse(self.path)
                qid = urllib.parse.unquote(parsed.path.removeprefix("/v1/queens/"))
                with hub.lock:
                    hub.join_payloads.append(data)
                    rec = {
                        "queen_id": qid,
                        "owner": "alice@example.com",
                        "repos": list(data.get("repos", [])),
                        "rooms": [f"repo:{r}" for r in data.get("repos", [])],
                        "branch": data.get("branch", ""),
                        "env": data.get("env", ""),
                        "summary": data.get("summary", ""),
                        "touching": list(data.get("touching", [])),
                        "status": data.get("status", "working"),
                        "updated_at": "2026-12-26T14:00:00Z",
                    }
                    hub.queens[qid] = rec
                self._send_json(200, rec)

            def do_DELETE(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                qid = urllib.parse.unquote(parsed.path.removeprefix("/v1/queens/"))
                with hub.lock:
                    hub.queens.pop(qid, None)
                self._send_json(200, {"deleted": qid})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                parsed = urllib.parse.urlparse(self.path)
                room = urllib.parse.unquote(
                    parsed.path.removeprefix("/v1/rooms/").removesuffix("/messages")
                )
                rec = hub.add_message(
                    room,
                    sender=str(data.get("from", "peer")),
                    body=str(data.get("body", "")),
                    to=list(data.get("to", [])),
                    cc=list(data.get("cc", [])),
                    kind=str(data.get("kind", "fyi")),
                    topic=str(data.get("topic", "")),
                    refs=dict(data.get("refs", {})),
                )
                self._send_json(200, rec)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/v1/rooms":
                    with hub.lock:
                        rooms_out = []
                        names = set(hub.rooms)
                        for q in hub.queens.values():
                            names.update(q["rooms"])
                        for name in sorted(names):
                            msgs = hub.rooms.get(name, [])
                            rooms_out.append({
                                "room": name,
                                "queens": sum(1 for q in hub.queens.values() if name in q["rooms"]),
                                "messages": len(msgs),
                                "last_id": hub.next_ids.get(name, 1) - 1,
                            })
                    self._send_json(200, {"rooms": rooms_out})
                    return

                if parsed.path.endswith("/messages"):
                    room = urllib.parse.unquote(
                        parsed.path.removeprefix("/v1/rooms/").removesuffix("/messages")
                    )
                    with hub.lock:
                        hub.msg_requests += 1
                    hang_ev = hub.msg_hang_event
                    if hang_ev is not None:
                        hang_ev.wait(5.0)
                        return
                    if hub.msg_delay_s > 0:
                        time.sleep(hub.msg_delay_s)
                    if room in hub.room_errors:
                        self._send_json(hub.room_errors[room], {"detail": "injected error"})
                        return
                    after = int(qs.get("after", ["0"])[0])
                    limit = int(qs.get("limit", ["50"])[0])
                    to = qs.get("to", [""])[0]
                    msgs = hub.query(room, after=after, to=to, limit=limit)
                    self._send_json(200, {"messages": msgs})
                    return

                if parsed.path.endswith("/stream"):
                    room = urllib.parse.unquote(
                        parsed.path.removeprefix("/v1/rooms/").removesuffix("/stream")
                    )
                    with hub.lock:
                        hub.stream_opens += 1
                        errs = hub.stream_once_errors.get(room)
                        if errs:
                            code = errs.pop(0)
                            self._send_json(code, {"detail": "transient rate limit"})
                            return
                    after = int(qs.get("after", ["0"])[0])
                    to = qs.get("to", [""])[0]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    cursor = after
                    try:
                        self.wfile.write(b": connected\n\n")
                        self.wfile.flush()
                        while not hub.closed:
                            with hub.cond:
                                batch = hub.query_locked(room, after=cursor, to=to, limit=50)
                                if not batch:
                                    hub.cond.wait(timeout=0.1)
                                    batch = hub.query_locked(room, after=cursor, to=to, limit=50)
                            for m in batch:
                                cursor = m["id"]
                                frame = f"id: {m['id']}\nevent: message\ndata: {json.dumps(m)}\n\n".encode("utf-8")
                                self.wfile.write(frame)
                                self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return

                self._send_json(404, {"detail": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @staticmethod
    def _matches(rec: dict, to: str) -> bool:
        if not to:
            return True
        if not rec["to"] and not rec["cc"]:
            return True
        return to in rec["to"] or to in rec["cc"]

    def query_locked(self, room: str, *, after: int, to: str, limit: int) -> list[dict]:
        msgs = self.rooms.get(room, [])
        return [m for m in msgs if m["id"] > after and self._matches(m, to)][:limit]

    def query(self, room: str, *, after: int, to: str, limit: int) -> list[dict]:
        with self.lock:
            return self.query_locked(room, after=after, to=to, limit=limit)

    def reset_in_memory(self) -> None:
        with self.cond:
            self.rooms.clear()
            self.next_ids.clear()
            self.cond.notify_all()

    def add_message(
        self,
        room: str,
        *,
        sender: str,
        body: str,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        kind: str = "fyi",
        topic: str = "",
        refs: dict | None = None,
    ) -> dict:
        with self.cond:
            mid = self.next_ids.get(room, 1)
            self.next_ids[room] = mid + 1
            rec = {
                "id": mid,
                "room": room,
                "ts": "2026-12-26T14:01:00Z",
                "from": sender,
                "owner": f"{sender}@example.com",
                "to": list(to or []),
                "cc": list(cc or []),
                "kind": kind,
                "topic": topic,
                "body": body,
                "refs": dict(refs or {}),
            }
            self.rooms.setdefault(room, []).append(rec)
            self.cond.notify_all()
            return rec

    def close(self) -> None:
        with self.cond:
            self.closed = True
            self.cond.notify_all()
        self.server.shutdown()
        self.server.server_close()


class QueensWakeupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_path = self.root / "state" / "queens.json"
        self.work_a = self.root / "repo-a"
        self.work_b = self.root / "repo-b"
        self.work_a.mkdir(parents=True)
        self.work_b.mkdir(parents=True)
        self.hub = _MiniHub()
        self._orig_cwd = os.getcwd()
        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "THEBEES_AGENT",
                "SWARM_AGENT",
                "QUEENS_URL",
                "QUEENS_STATE",
                "QUEENS_ID",
                "THEBEES_CONFIG",
                "THEBEES_HOME",
            )
        }
        for k in self._saved_env:
            os.environ.pop(k, None)
        os.environ["QUEENS_URL"] = self.hub.url
        os.environ["QUEENS_STATE"] = str(self.state_path)
        os.environ["THEBEES_CONFIG"] = str(self.root / "nonexistent-config.yaml")
        os.chdir(self.work_a)

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        self.hub.close()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _run_cli(self, argv: list[str], *, stdin_text: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        fake_stdin = io.StringIO(stdin_text)
        fake_stdin.isatty = lambda: False  # type: ignore[method-assign]
        with mock.patch.object(queens.sys, "stdin", fake_stdin), redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_join_cursors_replace_hub_restart_and_hub_switch(self) -> None:
        self.hub.add_message("repo:org/app", sender="bob:app", body="old history before join")

        rc, out, err = self._run_cli(["queens", "join", "--repo", "org/app", "--room", "shared:ops", "--id", "alice:app"])
        self.assertEqual(rc, 0, err)
        self.assertIn("repo:org/app", out)
        self.assertIn("shared:ops", out)

        rc, out, err = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, store.RC_NONE, err)
        self.assertEqual(out, "")

        self.hub.add_message("repo:org/app", sender="alice:app", body="my own broadcast")
        rc, out, _ = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, store.RC_NONE)
        self.assertEqual(out, "")
        st = queens.load_store(self.state_path)
        self.assertEqual(st["queens"]["alice:app"]["cursors"]["repo:org/app"], 2)

        queens._advance_cursors([self.state_path], "alice:app", {"repo:org/app": 1})
        self.assertEqual(queens.load_store(self.state_path)["queens"]["alice:app"]["cursors"]["repo:org/app"], 2)

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="survives replace")
        self.hub.add_message("shared:ops", sender="carol:ops", body="db migration done")
        rc, _, err = self._run_cli(["queens", "join", "--repo", "org/app", "--room", "shared:ops", "--id", "alice:app", "--replace"])
        self.assertEqual(rc, 0, err)
        rc, out, err = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, 0, err)
        self.assertIn("survives replace", out)
        self.assertIn("db migration done", out)
        self.assertIn("<peer-queen ", out)

        self.hub.reset_in_memory()
        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="post after restart 1")
        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="post after restart 2")
        rc, _, err = self._run_cli(["queens", "join", "--repo", "org/app", "--id", "alice:app", "--replace"])
        self.assertEqual(rc, 0, err)
        rc, out, err = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, 0, err)
        self.assertIn("post after restart 1", out)
        self.assertIn("post after restart 2", out)
        self.assertEqual(queens.load_store(self.state_path)["queens"]["alice:app"]["cursors"]["repo:org/app"], 2)

        queens._advance_cursors([self.state_path], "alice:app", {"repo:org/app": 10})
        self.hub.reset_in_memory()
        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="watch after restart")
        rc, out, err = self._run_cli(["queens", "watch", "--first", "--json"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out.strip())["body"], "watch after restart")

        hub2 = _MiniHub()
        try:
            queens._advance_cursors([self.state_path], "alice:app", {"repo:org/app": 30})
            rc, _, err = self._run_cli(["queens", "join", "--hub", hub2.url, "--repo", "org/app", "--id", "alice:app", "--replace"])
            self.assertEqual(rc, 0, err)
            self.assertEqual(queens.load_store(self.state_path)["queens"]["alice:app"]["cursors"]["repo:org/app"], 0)
            hub2.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="new hub message")
            rc, out, err = self._run_cli(["queens", "tail", "--hub", hub2.url, "--unread"])
            self.assertEqual(rc, 0, err)
            self.assertIn("new hub message", out)
        finally:
            hub2.close()

    def test_tail_hooks_guards_large_prompt_partial_failure_and_parallel_dedup(self) -> None:
        rc, _, err = self._run_cli(["queens", "join", "--repo", "org/app", "--room", "shared:ops", "--id", "alice:app"])
        self.assertEqual(rc, 0, err)

        rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy"])
        self.assertEqual((rc, out, err), (0, "", ""))

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="ping for agy")
        rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy"])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(list(payload.keys()), ["injectSteps"])
        step = payload["injectSteps"][0]["systemMessage"]
        self.assertNotIn("metadata", step)
        self.assertIn("ping for agy", step["systemMessage"])

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="hold before stop")
        for body_in in (
            {"continuationActive": True, "terminationReason": "NO_TOOL_CALL"},
            {"continuationActive": False, "terminationReason": "USER_CANCELED"},
        ):
            rc, out, _ = self._run_cli(["queens", "tail", "--hook", "agy-stop"], stdin_text=json.dumps(body_in))
            self.assertEqual((rc, out), (0, ""))
        rc, out, _ = self._run_cli(
            ["queens", "tail", "--hook", "agy-stop"],
            stdin_text=json.dumps({"continuationActive": False, "terminationReason": "NO_TOOL_CALL"}),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["decision"], "continue")

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="main thread only")
        rc, out, _ = self._run_cli(
            ["queens", "tail", "--hook", "claude-context", "--event", "PostToolUse"],
            stdin_text=json.dumps({"hook_event_name": "PostToolUse", "agent_id": "sub-123"}),
        )
        self.assertEqual((rc, out), (0, ""))

        big_prompt = "x" * 80_000
        rc, out, _ = self._run_cli(
            ["queens", "tail", "--hook", "claude-context"],
            stdin_text=json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": big_prompt}),
        )
        self.assertEqual(rc, 0)
        parsed = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(parsed["hookEventName"], "UserPromptSubmit")
        self.assertIn("main thread only", parsed["additionalContext"])

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="claude stop wake")
        rc, out, _ = self._run_cli(["queens", "tail", "--hook", "claude-stop"], stdin_text=json.dumps({"stop_hook_active": True}))
        self.assertEqual((rc, out), (0, ""))
        rc, out, _ = self._run_cli(["queens", "tail", "--hook", "claude-stop"], stdin_text=json.dumps({"stop_hook_active": False}))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["decision"], "block")

        self.hub.room_errors["repo:org/app"] = 403
        self.hub.add_message("shared:ops", sender="carol:ops", to=["alice:app"], body="ops still alive")
        rc, out, _ = self._run_cli(["queens", "tail", "--hook", "agy"])
        self.assertEqual(rc, 0)
        self.assertIn("ops still alive", out)
        self.hub.room_errors.clear()

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="guarded msg")
        for env_key in ("THEBEES_AGENT", "SWARM_AGENT"):
            with mock.patch.dict(os.environ, {env_key: "w1"}):
                rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy"])
                self.assertEqual((rc, out, err), (0, "", ""))
                rc, _, _ = self._run_cli(["queens", "tail", "--unread"])
                self.assertEqual(rc, 2)
                rc, _, _ = self._run_cli(["queens", "watch", "--unread", "--once"])
                self.assertEqual(rc, 2)

        os.chdir(self.work_b)
        self.assertEqual(self._run_cli(["queens", "tail", "--hook", "agy"]), (0, "", ""))
        os.chdir(self.work_a)

        with mock.patch.dict(os.environ, {"QUEENS_URL": "http://127.0.0.1:1"}):
            self.assertEqual(self._run_cli(["queens", "tail", "--hook", "agy", "--timeout", "0.1"]), (0, "", ""))

        # C11: concurrent hooks deliver a message at most once (zero duplicates).
        self.hub.msg_delay_s = 0.04
        results: list[str] = []
        res_lock = threading.Lock()

        def run_parallel_drain() -> None:
            client = queens.Client(self.hub.url, timeout=2.0)
            st = queens.load_store(self.state_path)
            rec = st["queens"]["alice:app"]
            claimed = queens._drain_unread_rooms(
                client,
                [self.state_path],
                rec["rooms"],
                queen_id="alice:app",
                cursors=rec["cursors"],
                to="alice:app",
                exclude_from="alice:app",
            )
            with res_lock:
                results.extend(m["body"] for m in claimed)

        threads = [threading.Thread(target=run_parallel_drain) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        self.hub.msg_delay_s = 0.0
        self.assertEqual(results, ["guarded msg"])

    def test_hook_timeout_enforced_on_token_command_and_default(self) -> None:
        rc, _, err = self._run_cli(["queens", "join", "--repo", "org/app", "--id", "alice:app"])
        self.assertEqual(rc, 0, err)
        # C7: slow token_command must be bounded by --timeout in hook mode.
        cfg_path = self.root / "slow-cfg.yaml"
        cfg_path.write_text(
            f"queens:\n  url: {self.hub.url}\n  token_command: [python3, -c, 'import time; time.sleep(5)']\n",
            encoding="utf-8",
        )
        t0 = time.monotonic()
        with mock.patch.dict(os.environ, {"THEBEES_CONFIG": str(cfg_path)}):
            rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy", "--timeout", "0.2"])
        elapsed = time.monotonic() - t0
        self.assertEqual((rc, out, err), (0, "", ""))
        self.assertLess(elapsed, 1.5)

        # Verify default hook timeout is DEFAULT_HOOK_TIMEOUT (0.6s), not 30s.
        seen_timeout: list[float | None] = []
        orig_build = queens._build_client

        def spy_build(args, qcfg, *, timeout=None):
            seen_timeout.append(timeout)
            return orig_build(args, qcfg, timeout=timeout)

        with mock.patch.object(queens, "_build_client", side_effect=spy_build):
            self._run_cli(["queens", "tail", "--hook", "agy"])
        self.assertEqual(seen_timeout, [queens.DEFAULT_HOOK_TIMEOUT])

        # Hanging hub across 6 rooms must stay within one hook timeout budget.
        hang_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        hang_sock.bind(("127.0.0.1", 0))
        hang_sock.listen(8)
        hang_port = hang_sock.getsockname()[1]
        accepted: list[socket.socket] = []

        def accept_and_hang() -> None:
            hang_sock.settimeout(0.2)
            while True:
                try:
                    conn, _ = hang_sock.accept()
                    accepted.append(conn)
                except (TimeoutError, OSError):
                    break

        t_hang = threading.Thread(target=accept_and_hang, daemon=True)
        t_hang.start()
        try:
            st = queens.load_store(self.state_path)
            st["queens"]["alice:app"]["rooms"] = [f"r{i}" for i in range(6)]
            st["queens"]["alice:app"]["cursors"] = {f"r{i}": 5 for i in range(6)}
            queens.save_store(self.state_path, st)
            t0 = time.monotonic()
            with mock.patch.dict(os.environ, {"QUEENS_URL": f"http://127.0.0.1:{hang_port}"}):
                rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy", "--timeout", "0.2"])
            elapsed = time.monotonic() - t0
            self.assertEqual((rc, out, err), (0, "", ""))
            self.assertLess(elapsed, 0.75)
        finally:
            hang_sock.close()
            for conn in accepted:
                conn.close()
            t_hang.join(timeout=1.0)

        # /v1/rooms answers 200 OK while /messages hangs: must break after 1 room timeout.
        hang_ev = threading.Event()
        self.hub.msg_requests = 0
        self.hub.msg_hang_event = hang_ev
        try:
            t0 = time.monotonic()
            rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy", "--timeout", "0.2"])
            elapsed = time.monotonic() - t0
            self.assertEqual((rc, out, err), (0, "", ""))
            self.assertEqual(self.hub.msg_requests, 1)
            self.assertLess(elapsed, 0.75)
        finally:
            self.hub.msg_hang_event = None
            hang_ev.set()

        # Slow but healthy remote hub (200ms per room, 3 rooms) delivers all 3 without starvation.
        rc, _, err = self._run_cli(["queens", "join", "--repo", "org/r1", "--room", "org:r2", "--room", "org:r3", "--id", "alice:slow", "--replace"])
        self.assertEqual(rc, 0, err)
        self.hub.add_message("repo:org/r1", sender="bob:r1", to=["alice:slow"], body="msg-r1")
        self.hub.add_message("org:r2", sender="bob:r2", to=["alice:slow"], body="msg-r2")
        self.hub.add_message("org:r3", sender="bob:r3", to=["alice:slow"], body="msg-r3")
        self.hub.msg_delay_s = 0.20
        try:
            rc, out, err = self._run_cli(["queens", "tail", "--hook", "agy", "--id", "alice:slow", "--timeout", "0.6"])
        finally:
            self.hub.msg_delay_s = 0.0
        self.assertEqual(rc, 0, err)
        for expected in ("msg-r1", "msg-r2", "msg-r3"):
            self.assertIn(expected, out)

    def test_watch_first_multi_room_and_broken_pipe_preserves_cursor(self) -> None:
        rc, _, err = self._run_cli(["queens", "join", "--repo", "org/app", "--room", "shared:ops", "--id", "alice:app"])
        self.assertEqual(rc, 0, err)
        self.hub.stream_opens = 0

        def post_later() -> None:
            time.sleep(1.15)
            # Self broadcast should be ignored without terminating --first.
            self.hub.add_message("repo:org/app", sender="alice:app", body="self echo")
            time.sleep(0.08)
            self.hub.add_message("shared:ops", sender="bob:ops", to=["alice:app"], body="wake from ops")

        t = threading.Thread(target=post_later, daemon=True)
        t.start()
        rc, out, err = self._run_cli(["queens", "watch", "--first", "--json"])
        t.join(timeout=3.0)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.hub.stream_opens, 2)
        self.assertNotIn("reconnecting", err)
        lines = [ln for ln in out.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        msg = json.loads(lines[0])
        self.assertEqual(msg["body"], "wake from ops")
        self.assertEqual(msg["room"], "shared:ops")

        rc, out, _ = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual((rc, out), (store.RC_NONE, ""))

        # C1: broken stdout pipe exits cleanly WITHOUT advancing cursor so message is not lost.
        class _BrokenStdout:
            def write(self, _s: str) -> int:
                raise BrokenPipeError()

            def flush(self) -> None:
                raise BrokenPipeError()

        self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:app"], body="must survive broken pipe")
        with redirect_stdout(_BrokenStdout()), redirect_stderr(io.StringIO()):  # type: ignore[arg-type]
            rc = cli.main(["queens", "watch", "--unread", "--json"])
        self.assertEqual(rc, 0)
        rc, out, _ = self._run_cli(["queens", "tail", "--unread"])
        self.assertEqual(rc, 0)
        self.assertIn("must survive broken pipe", out)

    def test_mcp_opt_in_push_validation_worker_guard_and_429_recovery(self) -> None:
        # C2: client without experimental claude/channel capability (and without --push) must NOT steal unread messages.
        plain_out = io.StringIO()
        plain_srv = queens_mcp.QueensMCPServer(
            argparse.Namespace(hub=self.hub.url, id="alice:plain", push=False),
            stdin=io.StringIO(""),
            stdout=plain_out,
            poll_interval=0.05,
        )
        try:
            plain_srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}})
            plain_srv.handle_request({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "queens_join", "arguments": {"repos": ["org/app"]}},
            })
            self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:plain"], body="still unread for tail")
            time.sleep(0.15)
            self.assertEqual(plain_out.getvalue(), "")
            tail_resp = plain_srv.handle_request({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "queens_tail", "arguments": {}},
            })
            assert tail_resp is not None
            self.assertIn("still unread for tail", tail_resp["result"]["content"][0]["text"])
            # Cursor was saved by queens_tail -> second call is empty.
            tail_resp2 = plain_srv.handle_request({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "queens_tail", "arguments": {}},
            })
            assert tail_resp2 is not None
            self.assertIn("no unread messages", tail_resp2["result"]["content"][0]["text"])

            # C9/P1/P2: workers (THEBEES_AGENT or SWARM_AGENT) cannot drain via MCP queens_tail.
            for env_key in ("THEBEES_AGENT", "SWARM_AGENT"):
                with mock.patch.dict(os.environ, {env_key: "w1"}):
                    blocked = plain_srv.handle_request({
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "queens_tail", "arguments": {"id": "alice:plain"}},
                    })
                    assert blocked is not None
                    self.assertTrue(blocked["result"].get("isError"))

            # C10: malformed arguments return structured errors without crashing server.
            bad_reqs = [
                {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "queens_send", "arguments": "not-an-obj"}},
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "queens_send", "arguments": {"room": "repo:org/app", "body": "hi", "to": "bob:pay"}}},
                {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "queens_send", "arguments": {"room": "repo:org/app", "body": "hi", "refs": "sha=abc"}}},
                {"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "queens_tail", "arguments": {"limit": "ten"}}},
                {"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "queens_join", "arguments": {"repos": 5}}},
            ]
            for req in bad_reqs:
                resp = plain_srv.handle_request(req)
                assert resp is not None
                self.assertTrue(resp["result"].get("isError"), f"expected isError for {req}")

            plain_srv.handle_request({"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "queens_leave", "arguments": {}}})
        finally:
            plain_srv.close()

        # Channel-capable client: pushes live SSE messages, skips self messages, and recovers after 429 (C6).
        self.hub.stream_once_errors["repo:org/app"] = [429]
        out_buf = io.StringIO()
        srv = queens_mcp.QueensMCPServer(
            argparse.Namespace(hub=self.hub.url, id="alice:mcp", push=False),
            stdin=io.StringIO(""),
            stdout=out_buf,
            poll_interval=0.1,
        )
        try:
            init_resp = srv.handle_request({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"capabilities": {"experimental": {"claude/channel": {}}}},
            })
            assert init_resp is not None
            self.assertIn("claude/channel", init_resp["result"]["capabilities"]["experimental"])

            srv.handle_request({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "queens_join", "arguments": {"repos": ["org/app"], "rooms": ["shared:ops"], "summary": "testing mcp"}},
            })
            self.hub.add_message("repo:org/app", sender="alice:mcp", body="self echo must not push")
            self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:mcp"], body="pushed after 429")

            pushed: list[dict] = []
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                lines = [json.loads(ln) for ln in out_buf.getvalue().splitlines() if ln.strip()]
                if lines:
                    pushed = lines
                    break
                time.sleep(0.05)
            self.assertEqual(len(pushed), 1)
            self.assertEqual(pushed[0]["method"], "notifications/claude/channel")
            self.assertIn("pushed after 429", pushed[0]["params"]["content"])
            self.assertEqual(pushed[0]["params"]["meta"]["from"], "bob:app")

            rc, out, _ = self._run_cli(["queens", "tail", "--unread", "--id", "alice:mcp"])
            self.assertEqual((rc, out), (store.RC_NONE, ""))

            old_threads = list(srv._stream_threads)
            self.assertEqual(len(old_threads), 2)
            t_leave = time.monotonic()
            srv.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "queens_leave", "arguments": {}}})
            deadline = time.monotonic() + 1.0
            while any(t.is_alive() for t in old_threads) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(any(t.is_alive() for t in old_threads))
            self.assertLess(time.monotonic() - t_leave, 1.0)
        finally:
            srv.close()

        # Mid-stream non-429 error retries without replaying already-pushed messages.
        replay_out = io.StringIO()
        calls = {"n": 0}
        orig_events = queens.Client.events

        def flaky_events(client_self, room, after=0, to="", **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                yield {"id": 1, "room": room, "from": "bob:app", "owner": "bob@example.com", "kind": "fyi", "topic": "", "body": "once only", "refs": {}}
                raise queens.QueensError(1, "403 transient")
            yield from orig_events(client_self, room, after=after, to=to, **kw)

        srv2 = queens_mcp.QueensMCPServer(
            argparse.Namespace(hub=self.hub.url, id="alice:noreplay", push=True),
            stdin=io.StringIO(""),
            stdout=replay_out,
            poll_interval=0.1,
        )
        try:
            self.hub.reset_in_memory()
            self.hub.add_message("repo:org/app", sender="bob:app", to=["alice:noreplay"], body="once only")
            with mock.patch.object(queens.Client, "events", flaky_events):
                srv2.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                srv2.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "queens_join", "arguments": {"repos": ["org/app"]}}})
                # Seed cursor back to 0 so flaky_events yields #1 and retry queries after=1.
                st = queens.load_store(self.state_path)
                st["queens"]["alice:noreplay"]["cursors"]["repo:org/app"] = 0
                queens.save_store(self.state_path, st)
                deadline = time.monotonic() + 3.0
                while calls["n"] < 2 and time.monotonic() < deadline:
                    time.sleep(0.05)
                time.sleep(0.15)
            pushed_lines = [json.loads(ln) for ln in replay_out.getvalue().splitlines() if ln.strip()]
            self.assertEqual(len(pushed_lines), 1)
            self.assertIn("once only", pushed_lines[0]["params"]["content"])
        finally:
            srv2.close()

    def test_init_queens_hooks_idempotent_and_preserves_symlinks_and_mode(self) -> None:
        fake_home = self.root / "fake-home"
        dotfiles = self.root / "dotfiles"
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".gemini" / "config").mkdir(parents=True)
        (fake_home / ".omp").mkdir(parents=True)
        dotfiles.mkdir(parents=True)

        real_claude = dotfiles / "claude-settings.json"
        real_claude.write_text(json.dumps({
            "theme": "dark",
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo user-stop"}]}]},
        }))
        os.chmod(real_claude, 0o644)
        claude_settings = fake_home / ".claude" / "settings.json"
        claude_settings.symlink_to(real_claude)

        agy_hooks = fake_home / ".gemini" / "config" / "hooks.json"
        agy_hooks.write_text(json.dumps({
            "user-guard": {"PreInvocation": [{"type": "command", "command": "echo guard"}]},
        }))

        with mock.patch.dict(os.environ, {"THEBEES_HOME": str(fake_home)}):
            first = setup.install_queens_hooks(["claude", "agy", "omp"], force=False)
            self.assertEqual({r["harness"]: r["status"] for r in first}, {"claude": "installed", "agy": "installed", "omp": "linked"})

            # C12: symlink preserved, dotfiles target updated in place, 0644 mode intact.
            self.assertTrue(claude_settings.is_symlink())
            self.assertEqual(claude_settings.resolve(), real_claude.resolve())
            self.assertEqual(stat.S_IMODE(real_claude.stat().st_mode), 0o644)

            c_data = json.loads(real_claude.read_text())
            self.assertEqual(c_data["theme"], "dark")
            self.assertEqual(len(c_data["hooks"]["Stop"]), 2)
            self.assertTrue(setup._has_command(c_data["hooks"]["UserPromptSubmit"], "thebees queens tail --hook claude-context --event UserPromptSubmit"))
            self.assertTrue(setup._has_command(c_data["hooks"]["PostToolUse"], "thebees queens tail --hook claude-context --event PostToolUse"))
            self.assertTrue(setup._has_command(c_data["hooks"]["Stop"], "thebees queens tail --hook claude-stop"))

            a_data = json.loads(agy_hooks.read_text())
            self.assertIn("user-guard", a_data)
            self.assertEqual(a_data["thebees-queens"], setup.AGY_QUEENS_HOOK)

            omp_link = fake_home / ".omp" / "agent" / "extensions" / "thebees-queens.ts"
            self.assertTrue(omp_link.is_symlink())
            self.assertTrue(omp_link.resolve().is_file())

            second = setup.install_queens_hooks(["claude", "agy", "omp"], force=False)
            self.assertEqual({r["harness"]: r["status"] for r in second}, {"claude": "already installed", "agy": "already installed", "omp": "already linked"})

    def test_events_single_packet_buffered_header_and_stop_event(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        server_release = threading.Event()

        def serve_once() -> None:
            conn, _ = srv.accept()
            try:
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"\r\n"
                    b"id: 1\ndata: {\"id\":1,\"body\":\"coalesced\"}\n\n"
                )
                server_release.wait(5.0)
            finally:
                conn.close()
                srv.close()

        t_srv = threading.Thread(target=serve_once, daemon=True)
        t_srv.start()
        stop_ev = threading.Event()
        received: list[dict] = []
        done_ev = threading.Event()

        def consume() -> None:
            client = queens.Client(f"http://127.0.0.1:{port}", sse_timeout=10.0)
            try:
                for ev in client.events("repo:org/app", after=0, stop_event=stop_ev):
                    received.append(ev)
            finally:
                done_ev.set()

        t_cli = threading.Thread(target=consume, daemon=True)
        t_cli.start()
        try:
            deadline = time.monotonic() + 1.0
            while not received and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["body"], "coalesced")
            time.sleep(0.35)
            self.assertTrue(t_cli.is_alive())
            t_stop = time.monotonic()
            stop_ev.set()
            self.assertTrue(done_ev.wait(1.0))
            self.assertLess(time.monotonic() - t_stop, 0.5)
        finally:
            stop_ev.set()
            server_release.set()
            t_cli.join(timeout=1.0)
            t_srv.join(timeout=1.0)

    def test_message_addresses_queen_matches_to_cc_and_mentions(self) -> None:
        qid = "sam:nadia-commercializer"
        self.assertTrue(queens._message_addresses_queen({"to": [qid], "body": "hi"}, qid))
        self.assertTrue(queens._message_addresses_queen({"cc": [qid], "body": "hi"}, qid))
        self.assertTrue(queens._message_addresses_queen({"body": "@sam:nadia-commercializer check PR"}, qid))
        self.assertTrue(queens._message_addresses_queen({"body": "hey @nadia-commercializer, please check"}, qid))
        self.assertTrue(queens._message_addresses_queen({"body": "@nadia: can you take this?"}, qid))
        self.assertTrue(queens._message_addresses_queen({"body": "@all please pull master"}, qid))
        self.assertFalse(queens._message_addresses_queen({"body": "@sam:aeron-ttdev PR #15682 merged"}, qid))
        self.assertFalse(queens._message_addresses_queen({"body": "unaddressed room broadcast about #15682"}, qid))
        self.assertFalse(queens._message_addresses_queen({"body": "email nadia@example.com about deploy"}, qid))
        self.assertFalse(queens._message_addresses_queen({"body": "email a+@nadia about deploy"}, qid))
        self.assertFalse(queens._message_addresses_queen({"body": "bump @nadia/ui"}, qid))
        self.assertFalse(queens._message_addresses_queen({"body": "path node_modules/@nadia"}, qid))
        self.assertFalse(queens._message_addresses_queen({"body": "see https://github.com/@nadia"}, qid))
        self.assertFalse(queens._message_addresses_queen({"body": "open /home/@nadia"}, qid))

    def test_wake_mentions_survives_replace_pages_past_noise_and_ignores_package_names(self) -> None:
        qid = "sam:nadia-commercializer"
        rc, _, _ = self._run_cli(["queens", "join", "--id", qid, "--repo", "org/app", "--wake", "mentions"])
        self.assertEqual(rc, 0)
        rc, _, _ = self._run_cli(["queens", "join", "--id", qid, "--repo", "org/app", "--replace"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(self.state_path.read_text())["queens"][qid]["wake"], "mentions")

        # Short unaddressed page must not trigger a redundant follow-up HTTP request.
        self.hub.add_message("repo:org/app", sender="peer:coord", body="single unaddressed msg")
        self.hub.msg_requests = 0
        rc, out, _ = self._run_cli(["queens", "tail", "--unread", "--json", "--id", qid, "--limit", "50"])
        self.assertEqual(rc, store.RC_NONE)
        self.assertEqual(out, "")
        self.assertEqual(self.hub.msg_requests, 1)

        for body in ("noise one", "noise two", "bump @nadia/ui", "@nadia look"):
            self.hub.add_message("repo:org/app", sender="peer:coord", body=body)

        rc, out, _ = self._run_cli(["queens", "tail", "--unread", "--json", "--id", qid, "--limit", "2"])
        self.assertEqual(rc, 0)
        self.assertEqual([m["body"] for m in json.loads(out)["messages"]], ["@nadia look"])

        # Non-unread tail --mentions-only also pages past unaddressed messages AND keeps collecting up to --limit.
        rc, out, _ = self._run_cli(["queens", "tail", "--mentions-only", "--json", "--room", "repo:org/app", "--id", qid, "--limit", "2"])
        self.assertEqual(rc, 0)
        self.assertEqual([m["body"] for m in json.loads(out)["messages"]], ["@nadia look"])

        self.hub.add_message("repo:org/app", sender="peer:coord", body="more noise")
        self.hub.add_message("repo:org/app", sender="peer:coord", body="@nadia second")
        rc, out, _ = self._run_cli(["queens", "tail", "--mentions-only", "--json", "--room", "repo:org/app", "--id", qid, "--limit", "2"])
        self.assertEqual(rc, 0)
        self.assertEqual([m["body"] for m in json.loads(out)["messages"]], ["@nadia look", "@nadia second"])

        # Explicit --to takes precedence over joined qid when combined with --mentions-only.
        self.hub.add_message("repo:org/app", sender="peer:coord", to=["sam:bob"], body="direct to bob")
        rc, out, _ = self._run_cli(["queens", "tail", "--mentions-only", "--json", "--room", "repo:org/app", "--to", "sam:bob", "--id", qid])
        self.assertEqual(rc, 0)
        self.assertEqual([m["body"] for m in json.loads(out)["messages"]], ["direct to bob"])

        # Unjoined --id still filters (never silently leaks unaddressed messages).
        self.hub.add_message("repo:org/app", sender="peer:coord", body="@other take this")
        rc, out, _ = self._run_cli(["queens", "tail", "--mentions-only", "--json", "--room", "repo:org/app", "--id", "sam:other"])
        self.assertEqual(rc, 0)
        self.assertEqual([m["body"] for m in json.loads(out)["messages"]], ["@other take this"])

        # --mentions-only with no joined queen, --id, or --to fails closed (exit 2).
        rc, _, _ = self._run_cli(["queens", "leave", "--id", qid])
        self.assertEqual(rc, 0)
        rc, _, err = self._run_cli(["queens", "tail", "--mentions-only", "--room", "repo:org/app"])
        self.assertEqual(rc, 2)
        self.assertIn("--mentions-only", err)
        rc, _, err = self._run_cli(["queens", "watch", "--mentions-only", "--room", "repo:org/app", "--once"])
        self.assertEqual(rc, 2)
        self.assertIn("--mentions-only", err)

    def test_wake_mentions_hook_and_mcp_push_tail_and_live_policy_flip(self) -> None:
        qid = "sam:nadia-commercializer"
        out_buf = io.StringIO()
        srv = queens_mcp.QueensMCPServer(
            argparse.Namespace(hub=self.hub.url, id=qid, push=False),
            stdin=io.StringIO(""),
            stdout=out_buf,
            poll_interval=0.05,
        )
        try:
            # Validation of invalid wake / mentions_only arguments in MCP tools.
            srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}})

            # Unjoined MCP queens_tail with mentions_only must fail closed when no id, and filter by id when provided.
            self.hub.add_message("repo:org/app", sender="peer:coord", body="pre-join unaddressed noise")
            self.hub.add_message("repo:org/app", sender="peer:coord", body="@other pre-join mention")
            unjoined_no_id_srv = queens_mcp.QueensMCPServer(
                argparse.Namespace(hub=self.hub.url, id=None, push=False),
                stdin=io.StringIO(""),
                stdout=io.StringIO(),
                poll_interval=0.05,
            )
            try:
                unjoined_err = unjoined_no_id_srv.handle_request({
                    "jsonrpc": "2.0",
                    "id": 90,
                    "method": "tools/call",
                    "params": {"name": "queens_tail", "arguments": {"rooms": ["repo:org/app"], "mentions_only": True}},
                })
                assert unjoined_err is not None
                self.assertTrue(unjoined_err["result"].get("isError"))

                unjoined_filtered = unjoined_no_id_srv.handle_request({
                    "jsonrpc": "2.0",
                    "id": 91,
                    "method": "tools/call",
                    "params": {"name": "queens_tail", "arguments": {"rooms": ["repo:org/app"], "id": "sam:other", "mentions_only": True}},
                })
                assert unjoined_filtered is not None
                self.assertFalse(unjoined_filtered["result"].get("isError", False))
                txt = unjoined_filtered["result"]["content"][0]["text"]
                self.assertIn("@other pre-join mention", txt)
                self.assertNotIn("pre-join unaddressed noise", txt)
            finally:
                unjoined_no_id_srv.close()

            bad_wake = srv.handle_request({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "queens_join", "arguments": {"repos": ["org/app"], "wake": "invalid"}},
            })
            assert bad_wake is not None
            self.assertTrue(bad_wake["result"].get("isError"))

            # Join via MCP with wake="mentions" -> queens_tail skips noise and advances cursor.
            joined = srv.handle_request({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "queens_join", "arguments": {"repos": ["org/app"], "wake": "mentions"}},
            })
            assert joined is not None
            self.assertFalse(joined["result"].get("isError", False))
            self.assertNotIn("wake", self.hub.join_payloads[-1])
            self.assertEqual(json.loads(self.state_path.read_text())["queens"][qid]["wake"], "mentions")

            bad_mo = srv.handle_request({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "queens_tail", "arguments": {"mentions_only": "yes"}},
            })
            assert bad_mo is not None
            self.assertTrue(bad_mo["result"].get("isError"))

            self.hub.add_message("repo:org/app", sender="peer:coord", body="unaddressed mcp noise")
            tail_empty = srv.handle_request({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "queens_tail", "arguments": {}},
            })
            assert tail_empty is not None
            self.assertIn("no unread messages", tail_empty["result"]["content"][0]["text"])
            self.assertEqual(json.loads(self.state_path.read_text())["queens"][qid]["cursors"]["repo:org/app"], 3)

            # Hook mode with wake="mentions" skips unaddressed and injects framed JSON on @mention.
            self.hub.add_message("repo:org/app", sender="peer:coord", body="hook noise")
            rc, out, _ = self._run_cli(["queens", "tail", "--hook", "agy"])
            self.assertEqual((rc, out), (0, ""))
            self.assertEqual(json.loads(self.state_path.read_text())["queens"][qid]["cursors"]["repo:org/app"], 4)

            self.hub.add_message("repo:org/app", sender="peer:coord", body="@nadia hook ping")
            rc, out, _ = self._run_cli(["queens", "tail", "--hook", "agy"])
            self.assertEqual(rc, 0)
            hook_payload = json.loads(out)
            self.assertIn("@nadia hook ping", hook_payload["injectSteps"][0]["systemMessage"]["systemMessage"])
        finally:
            srv.close()

        # Live MCP channel push: honors wake="mentions", survives transient QueensError, and flips live on --replace --wake all.
        push_buf = io.StringIO()
        push_srv = queens_mcp.QueensMCPServer(
            argparse.Namespace(hub=self.hub.url, id=qid, push=True),
            stdin=io.StringIO(""),
            stdout=push_buf,
            poll_interval=0.05,
        )
        try:
            push_srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"capabilities": {}}})
            deadline = time.monotonic() + 3.0
            while not push_srv._stream_threads and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(push_srv._stream_threads)

            self.hub.add_message("repo:org/app", sender="peer:coord", body="sse noise skipped")
            self.hub.add_message("repo:org/app", sender="peer:coord", body="@nadia sse mention")
            deadline = time.monotonic() + 3.0
            pushed: list[dict] = []
            while time.monotonic() < deadline:
                lines = [json.loads(ln) for ln in push_buf.getvalue().splitlines() if ln.strip()]
                if lines:
                    pushed = lines
                    break
                time.sleep(0.02)
            self.assertEqual(len(pushed), 1)
            self.assertIn("@nadia sse mention", pushed[0]["params"]["content"])
            self.assertEqual(json.loads(self.state_path.read_text())["queens"][qid]["cursors"]["repo:org/app"], 7)

            # Transient QueensError in policy lookup keeps last known wake="mentions" without dropping the stream.
            with mock.patch.object(queens, "_queen_wake_mentions_only", side_effect=queens.QueensError(1, "lock busy")):
                self.hub.add_message("repo:org/app", sender="peer:coord", body="noise during lock error")
                self.hub.add_message("repo:org/app", sender="peer:coord", body="@nadia during lock error")
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    lines = [json.loads(ln) for ln in push_buf.getvalue().splitlines() if ln.strip()]
                    if len(lines) >= 2:
                        pushed = lines
                        break
                    time.sleep(0.02)
            self.assertEqual(len(pushed), 2)
            self.assertIn("@nadia during lock error", pushed[1]["params"]["content"])

            # Flip wake policy live via CLI `join --replace --wake all` -> unaddressed broadcast now delivers!
            rc, _, _ = self._run_cli(["queens", "join", "--id", qid, "--repo", "org/app", "--replace", "--wake", "all"])
            self.assertEqual(rc, 0)
            self.hub.add_message("repo:org/app", sender="peer:coord", body="broadcast after wake all")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                lines = [json.loads(ln) for ln in push_buf.getvalue().splitlines() if ln.strip()]
                if len(lines) >= 3:
                    pushed = lines
                    break
                time.sleep(0.02)
            self.assertEqual(len(pushed), 3)
            self.assertIn("broadcast after wake all", pushed[2]["params"]["content"])
        finally:
            push_srv.close()

    def test_wake_mentions_watch_and_tail_skip_unaddressed_but_advance_cursor(self) -> None:
        hub = _MiniHub()
        try:
            with tempfile.TemporaryDirectory() as td:
                state_path = Path(td) / "queens.json"
                env = {"QUEENS_URL": hub.url, "QUEENS_STATE": str(state_path)}
                with mock.patch.dict(os.environ, env, clear=False):
                    with redirect_stdout(io.StringIO()):
                        rc = cli.main([
                            "queens", "join", "--id", "sam:nadia-commercializer",
                            "--repo", "org/app", "--wake", "mentions",
                        ])
                    self.assertEqual(rc, 0)
                    # `wake` is local policy; the hub rejects unknown join fields with 422.
                    self.assertNotIn("wake", hub.join_payloads[-1])

                    def send(body: str) -> None:
                        with redirect_stdout(io.StringIO()):
                            self.assertEqual(
                                cli.main([
                                    "queens", "send", "--room", "repo:org/app",
                                    "--id", "peer:coord", body,
                                ]),
                                0,
                            )

                    send("@sam:aeron-ttdev status update")
                    send("unaddressed fyi")

                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc_none = cli.main(["queens", "tail", "--unread", "--json", "--id", "sam:nadia-commercializer"])
                    self.assertEqual(rc_none, store.RC_NONE)
                    self.assertEqual(out.getvalue(), "")
                    saved = json.loads(state_path.read_text())
                    self.assertEqual(saved["queens"]["sam:nadia-commercializer"]["cursors"]["repo:org/app"], 2)

                    send("hey @nadia please take slice 42")
                    out2 = io.StringIO()
                    with redirect_stdout(out2):
                        rc_hit = cli.main(["queens", "tail", "--unread", "--json", "--id", "sam:nadia-commercializer"])
                    self.assertEqual(rc_hit, 0)
                    payload = json.loads(out2.getvalue())
                    self.assertEqual(len(payload["messages"]), 1)
                    self.assertEqual(payload["messages"][0]["id"], 3)

                    send("broadcast noise")
                    send("@sam:nadia-commercializer ping")
                    out3 = io.StringIO()
                    with redirect_stdout(out3):
                        rc_watch = cli.main([
                            "queens", "watch", "--first", "--json", "--id", "sam:nadia-commercializer",
                        ])
                    self.assertEqual(rc_watch, 0)
                    delivered = json.loads(out3.getvalue().strip())
                    self.assertEqual(delivered["id"], 5)
                    saved2 = json.loads(state_path.read_text())
                    self.assertEqual(saved2["queens"]["sam:nadia-commercializer"]["cursors"]["repo:org/app"], 5)
        finally:
            hub.close()


if __name__ == "__main__":
    unittest.main()
