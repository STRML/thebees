"""Local HTTP + SSE server for thebees Office 3D addon (zero extra Python dependencies)."""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import secrets
import signal
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from thebees import store
from thebees_office import state as office_state

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_POST_BYTES = 65536
DEFAULT_PORT = 8766
SSE_INTERVAL_SECONDS = 1.2

mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")


class OfficeRuntime:
    """Shared server state coordinating live Redis snapshots, demo mode, and SSE broadcasts."""

    def __init__(
        self,
        *,
        redis_client=None,
        redis_url: str | None = None,
        demo: bool = False,
        focus_room: str = "",
        include_headroom: bool = True,
    ) -> None:
        self.redis_url = redis_url or store.default_url()
        self._redis = redis_client
        self.demo_mode = demo
        self.focus_room = focus_room
        self.include_headroom = include_headroom
        self.demo_floor = office_state.DemoFloor()
        self.csrf_token = secrets.token_urlsafe(24)
        self.stop_event = threading.Event()
        self._notify = threading.Condition()
        self._version = 0
        self._redis_error: str | None = None

    def _get_redis(self):
        if self._redis is not None:
            return self._redis
        self._redis = store.connect(self.redis_url)
        return self._redis

    def bump(self) -> None:
        with self._notify:
            self._version += 1
            self._notify.notify_all()

    def wait_for_change(self, last_version: int, timeout: float) -> int:
        with self._notify:
            if self._version == last_version and not self.stop_event.is_set():
                self._notify.wait(timeout=timeout)
            return self._version

    def snapshot(self) -> dict[str, Any]:
        if self.demo_mode:
            snap = self.demo_floor.snapshot(focus_room=self.focus_room)
            snap["redis_available"] = self._probe_redis_quietly()
            return snap
        try:
            r = self._get_redis()
            snap = office_state.build_live_snapshot(
                r,
                room_filter=self.focus_room or None,
                include_archived=True,
                include_headroom=self.include_headroom,
            )
            snap["redis_available"] = True
            self._redis_error = None
            return snap
        except Exception as exc:  # noqa: BLE001
            self._redis_error = str(exc)
            return {
                "mode": "live",
                "ts_ms": int(time.time() * 1000),
                "focus_room": self.focus_room,
                "redis_available": False,
                "redis_error": self._redis_error,
                "totals": {"rooms": 0, "archived_rooms": 0, "workers": 0, "working": 0, "waiting": 0, "blocked": 0, "cost_usd": 0.0},
                "rooms": [],
                "archived_rooms": [],
                "headroom": {"ok": False, "accounts": []},
            }

    def _probe_redis_quietly(self) -> bool:
        try:
            self._get_redis().ping()
            return True
        except Exception:  # noqa: BLE001
            return False

    def handle_action(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        action = str(payload.get("action", "")).strip()
        if action == "set_mode":
            want_demo = str(payload.get("mode", "")).strip() == "demo"
            self.demo_mode = want_demo
            self.bump()
            return 200, {"ok": True, "mode": "demo" if self.demo_mode else "live"}

        if self.demo_mode:
            code, res = self.demo_floor.apply_action(action, payload)
        else:
            try:
                r = self._get_redis()
            except Exception as exc:  # noqa: BLE001
                return 503, {"ok": False, "error": f"cannot reach Redis: {exc}"}
            code, res = office_state.apply_live_action(r, action, payload, redis_url=self.redis_url)

        if 200 <= code < 300:
            self.bump()
        return code, res


class OfficeHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], runtime: OfficeRuntime) -> None:
        self.runtime = runtime
        super().__init__(server_address, OfficeRequestHandler)

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class OfficeRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep terminal quiet unless explicitly debugging.
        if os.environ.get("THEBEES_OFFICE_DEBUG"):
            super().log_message(format, *args)

    @property
    def runtime(self) -> OfficeRuntime:
        return self.server.runtime  # type: ignore[attr-defined]

    def _send_bytes(self, status: int, body: bytes, content_type: str, *, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, data: dict[str, Any]) -> None:
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8")

    def _serve_index(self) -> None:
        index_path = STATIC_DIR / "index.html"
        html = index_path.read_text(encoding="utf-8")
        html = html.replace("__OFFICE_CSRF_TOKEN__", self.runtime.csrf_token)
        self._send_bytes(HTTPStatus.OK, html.encode("utf-8"), "text/html; charset=utf-8")

    def _serve_static(self, rel_path: str) -> None:
        clean_rel = urllib.parse.unquote(rel_path).lstrip("/")
        target = (STATIC_DIR / clean_rel).resolve()
        try:
            target.relative_to(STATIC_DIR.resolve())
        except ValueError:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "forbidden path"})
            return
        if not target.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        mime, _ = mimetypes.guess_type(str(target))
        content_type = mime or "application/octet-stream"
        if content_type.startswith("text/") or content_type == "application/javascript":
            content_type = f"{content_type}; charset=utf-8"
        data = target.read_bytes()
        cache = "public, max-age=3600" if "/vendor/" in f"/{clean_rel}" else "no-store"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _serve_sse(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        last_digest = ""
        last_version = -1
        try:
            while not self.runtime.stop_event.is_set():
                snap = self.runtime.snapshot()
                # Ignore volatile ts_ms when deduplicating unchanged idle snapshots.
                dedupe = dict(snap)
                dedupe.pop("ts_ms", None)
                encoded_dedupe = json.dumps(dedupe, sort_keys=True, separators=(",", ":")).encode("utf-8")
                digest = hashlib.sha256(encoded_dedupe).hexdigest()
                if digest != last_digest:
                    payload = json.dumps(snap, separators=(",", ":")).encode("utf-8")
                    self.wfile.write(b"event: snapshot\ndata: " + payload + b"\n\n")
                    self.wfile.flush()
                    last_digest = digest
                else:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                last_version = self.runtime.wait_for_change(last_version, SSE_INTERVAL_SECONDS)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._serve_index()
            return
        if path.startswith("/static/"):
            self._serve_static(path[len("/static/"):])
            return
        if path == "/api/snapshot":
            self._send_json(HTTPStatus.OK, self.runtime.snapshot())
            return
        if path == "/api/events":
            self._serve_sse()
            return
        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "mode": "demo" if self.runtime.demo_mode else "live"})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != "/api/action":
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        token = self.headers.get("X-Office-Token", "")
        if not token or not secrets.compare_digest(token, self.runtime.csrf_token):
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "missing or invalid X-Office-Token"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid Content-Length"})
            return
        if length <= 0 or length > MAX_POST_BYTES:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid request body size"})
            return
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid JSON payload"})
            return
        if not isinstance(payload, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON object expected"})
            return
        status, res = self.runtime.handle_action(payload)
        self._send_json(status, res)


def bind_server(host: str, port: int, runtime: OfficeRuntime) -> OfficeHTTPServer:
    """Bind to requested port, falling back to an ephemeral port if DEFAULT_PORT is busy."""
    try:
        return OfficeHTTPServer((host, port), runtime)
    except OSError:
        if port == DEFAULT_PORT:
            return OfficeHTTPServer((host, 0), runtime)
        raise


def run_office(args) -> int:
    """Run the 3D office local server and open the browser unless --no-open."""
    host = getattr(args, "host", "127.0.0.1") or "127.0.0.1"
    port = int(getattr(args, "port", DEFAULT_PORT))
    demo = bool(getattr(args, "demo", False))
    no_open = bool(getattr(args, "no_open", False))
    focus_room = getattr(args, "room", None) or ""
    if not getattr(args, "room_given", False):
        focus_room = ""
    redis_url = getattr(args, "url", None) or store.default_url()

    runtime = OfficeRuntime(
        redis_url=redis_url,
        demo=demo,
        focus_room=focus_room,
    )
    try:
        server = bind_server(host, port, runtime)
    except OSError as exc:
        print(f"thebees office: cannot bind {host}:{port}: {exc}", file=sys.stderr)
        return 1

    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}/"
    mode_label = "DEMO FLOOR" if demo else f"LIVE ({redis_url})"
    print(f"thebees office [{mode_label}] -> {url}")
    print("  WASD move · Mouse look · E inspect monitor · F/Click throw hands · 1-9 jump bay · Tab minimap · Ctrl-C quit")

    def _shutdown(*_args):
        runtime.stop_event.set()
        runtime.bump()
        threading.Thread(target=server.shutdown, daemon=True).start()

    prev_int = signal.signal(signal.SIGINT, _shutdown)
    prev_term = signal.signal(signal.SIGTERM, _shutdown)
    try:
        if not no_open:
            threading.Timer(0.25, lambda: webbrowser.open(url)).start()
        server.serve_forever(poll_interval=0.25)
    finally:
        runtime.stop_event.set()
        runtime.bump()
        server.server_close()
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="thebees-office",
        description="Launch the 3D walkable Severance-style office for thebees.",
    )
    parser.add_argument("--url", default=store.default_url(), help="Redis URL")
    parser.add_argument("--room", type=store.room_arg, default=None, help="Focus on a single room")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default {DEFAULT_PORT})")
    parser.add_argument("--demo", action="store_true", help="Start with an interactive 3-room demo floor")
    parser.add_argument("--no-open", action="store_true", help="Do not auto-open the browser")
    args = parser.parse_args(argv)
    args.room_given = args.room is not None
    return run_office(args)


if __name__ == "__main__":
    raise SystemExit(main())
