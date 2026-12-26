"""Queens — lightweight hosted coordinator-to-coordinator agent mesh hub.

Optional dependency group: ``pip install 'thebees[hub]'`` (FastAPI, Uvicorn, HTTPX).

Direct ASGI entrypoint for container / Kubernetes deployments:
    uvicorn thebees.queens_hub:app --host 0.0.0.0 --port 8000

Or via the CLI:
    thebees queens serve --host 127.0.0.1 --port 8000 --dev-owner you@localhost
"""

from __future__ import annotations

import asyncio
import base64
import collections
import dataclasses
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Awaitable, Callable, Deque, Dict, List, Literal, Optional, OrderedDict, Set
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.background import BackgroundTask

QUEEN_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,63}:[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}\Z")
ROOM_RE = re.compile(r"\A[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}\Z")
REF_KEY_RE = re.compile(r"\A[a-zA-Z0-9._-]{1,32}\Z")
XFCC_KEY_RE = re.compile(r"\A[A-Za-z][A-Za-z0-9_-]*\Z")
EMAIL_RE = re.compile(
    r"\A[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*\Z"
)
BEARER_TOKEN_RE = re.compile(r"\A[\x21-\x7e]{1,4096}\Z")
# Reject C0/C1 controls (except \t and \n), ANSI/OSC ESC (\x1b), CR, bidi overrides/isolates/marks,
# zero-width/invisible formatters, Unicode line/paragraph separators, lone surrogates, and
# Unicode Tag characters (U+E0000-U+E007F — invisible LLM prompt-injection smuggling).
FORBIDDEN_TEXT_RE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f"
    r"\u200b-\u200f\u2028-\u202e\u2060\u2066-\u2069\ufeff"
    r"\ud800-\udfff\U000e0000-\U000e007f]"
)
SINGLE_LINE_WS_RE = re.compile(r"[\t\n\r]")
BAD_ROOM_SEGMENTS = ("..", ".", "")
MAX_REQUEST = 64 * 1024  # hard HTTP body cap (bytes), enforced in ASGI middleware
MAX_VERIFY_RESPONSE_BYTES = 16 * 1024  # cap upstream BearerVerifier JSON body
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

Status = Literal["working", "waiting", "blocked", "done"]
Kind = Literal["fyi", "question", "handoff", "lock", "verdict"]
Verifier = Callable[[str], Awaitable[Optional[str]]]


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    val = int(raw.strip())
    if val < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {val}")
    return val


def _env_float(name: str, default: float, *, minimum: float = 0.001) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    val = float(raw.strip())
    if not math.isfinite(val) or val < minimum:
        raise ValueError(f"{name} must be a finite number >= {minimum}, got {raw!r}")
    return val


def _validate_single_line(value: str, field_name: str) -> str:
    if SINGLE_LINE_WS_RE.search(value) or FORBIDDEN_TEXT_RE.search(value):
        raise ValueError(f"{field_name} contains forbidden control, newline, bidi, or invisible tag characters")
    return value


def _validate_body(value: str) -> str:
    normalized = value.replace("\r\n", "\n")
    if FORBIDDEN_TEXT_RE.search(normalized):
        raise ValueError("body contains forbidden control, bidi, or invisible tag characters")
    if not normalized.strip():
        raise ValueError("body must not be blank")
    return normalized


@dataclasses.dataclass
class Settings:
    """Hub configuration. All fields default to safe, fail-closed values."""

    # Comma-separated allowed email domains (empty = allow any valid email domain).
    allowed_domains: str = dataclasses.field(
        default_factory=lambda: os.environ.get("QUEENS_ALLOWED_DOMAINS", "")
    )
    # Trust X-Forwarded-Client-Cert header (enable ONLY behind an mTLS reverse proxy
    # such as Istio/Envoy that strips client-supplied XFCC headers).
    trust_xfcc: bool = dataclasses.field(
        default_factory=lambda: _env_bool("QUEENS_TRUST_XFCC", False)
    )
    # Optional HTTP endpoint that verifies `Authorization: Bearer <token>` and
    # returns 200 {"email": "user@example.com"} (or "owner" / "user_id").
    auth_verify_url: str = dataclasses.field(
        default_factory=lambda: os.environ.get("QUEENS_AUTH_VERIFY_URL", "")
    )
    queen_ttl: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_QUEEN_TTL", 300)
    )
    room_maxlen: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_ROOM_MAXLEN", 500)
    )
    body_max_bytes: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_BODY_MAX_BYTES", 8192)
    )
    max_rooms: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_MAX_ROOMS", 500)
    )
    max_queens: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_MAX_QUEENS", 500)
    )
    max_queens_per_owner: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_MAX_QUEENS_PER_OWNER", 20)
    )
    max_sse_per_owner: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_MAX_SSE_PER_OWNER", 20)
    )
    sse_keepalive: float = 15.0
    token_cache_ttl: float = dataclasses.field(
        default_factory=lambda: _env_float("QUEENS_AUTH_VERIFY_TTL", 300.0, minimum=1.0)
    )
    verify_timeout: float = dataclasses.field(
        default_factory=lambda: _env_float("QUEENS_AUTH_VERIFY_TIMEOUT", 5.0, minimum=0.1)
    )
    # Optional SQLite file path for durable room history and strictly monotonic message IDs.
    # Empty string keeps state in memory only.
    db_path: str = dataclasses.field(
        default_factory=lambda: os.environ.get("QUEENS_DB_PATH", "")
    )
    # Explicit local-dev bypass: mutually exclusive with trust_xfcc / auth_verify_url.
    allow_dev_auth: bool = dataclasses.field(
        default_factory=lambda: _env_bool("QUEENS_ALLOW_DEV_AUTH", False)
    )
    dev_owner: str = dataclasses.field(
        default_factory=lambda: os.environ.get("QUEENS_DEV_OWNER", "")
    )
    @property
    def domains(self) -> Set[str]:
        return {d.strip().lower() for d in self.allowed_domains.split(",") if d.strip()}


# ---------------------------------------------------------------- schemas


class QueenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repos: List[str] = Field(default_factory=list, max_length=20)
    branch: str = Field(default="", max_length=120)
    env: str = Field(default="", max_length=64)
    summary: str = Field(default="", max_length=500)
    touching: List[str] = Field(default_factory=list, max_length=50)
    status: Status = "working"
    harness: str = Field(default="", max_length=32)
    model: str = Field(default="", max_length=64)

    @field_validator("branch", "env", "summary", "harness", "model")
    @classmethod
    def _clean_meta(cls, v: str, info) -> str:
        return _validate_single_line(v, info.field_name)

    @field_validator("repos")
    @classmethod
    def _validate_repos(cls, xs: List[str]) -> List[str]:
        for x in xs:
            if not x or len(x) > 120:
                raise ValueError("invalid repo")
            _validate_single_line(x, "repos")
            room = f"repo:{x}"
            if not ROOM_RE.match(room) or any(seg in BAD_ROOM_SEGMENTS for seg in room.split("/")):
                raise ValueError("invalid repo name")
        return xs

    @field_validator("touching")
    @classmethod
    def _validate_touching(cls, xs: List[str]) -> List[str]:
        for x in xs:
            if len(x) > 200:
                raise ValueError("item too long")
            _validate_single_line(x, "touching")
        return xs


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: str = Field(alias="from", min_length=1, max_length=129)
    to: List[str] = Field(default_factory=list, max_length=20)
    cc: List[str] = Field(default_factory=list, max_length=20)
    kind: Kind = "fyi"
    topic: str = Field(default="", max_length=120)
    body: str = Field(min_length=1)
    refs: Dict[str, str] = Field(default_factory=dict)

    @field_validator("topic")
    @classmethod
    def _clean_topic(cls, v: str) -> str:
        return _validate_single_line(v, "topic")

    @field_validator("body")
    @classmethod
    def _clean_body(cls, v: str) -> str:
        return _validate_body(v)

    @field_validator("to", "cc")
    @classmethod
    def _validate_targets(cls, xs: List[str]) -> List[str]:
        for x in xs:
            if not QUEEN_RE.match(x):
                raise ValueError("target must look like <username>:<name>")
        return xs

    @field_validator("refs")
    @classmethod
    def _validate_refs(cls, d: Dict[str, str]) -> Dict[str, str]:
        if len(d) > 20:
            raise ValueError("too many refs")
        for k, v in d.items():
            if not REF_KEY_RE.match(k) or len(v) > 200:
                raise ValueError("invalid ref")
            _validate_single_line(v, "refs")
        return d


# ---------------------------------------------------------------- hub state


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _public(q: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in q.items() if not k.startswith("_")}


class Room:
    def __init__(self, maxlen: int) -> None:
        self.messages: Deque[Dict[str, Any]] = collections.deque(maxlen=maxlen)
        self.next_id: int = 1
        self.cond: asyncio.Condition = asyncio.Condition()
        self.subscribers: int = 0


class _SQLiteStore:
    """WAL-mode SQLite persistence for room messages and durable monotonic next_id counters."""

    def __init__(self, raw_path: str) -> None:
        cleaned = raw_path.strip()
        if not cleaned or cleaned == ":memory:" or cleaned.startswith("file:"):
            raise ValueError(f"db_path must be a local file path, got {raw_path!r}")
        path = Path(cleaned).expanduser()
        if path.is_symlink() or path.is_dir():
            raise ValueError(f"db_path must be a regular file, not a symlink or directory: {path}")
        for suffix in ("-wal", "-shm", "-journal"):
            if Path(f"{path}{suffix}").is_symlink():
                raise ValueError(f"refusing symlink SQLite sidecar: {path}{suffix}")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        existed = path.exists()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        if not existed:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rooms (
                    room TEXT PRIMARY KEY,
                    next_id INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    room TEXT NOT NULL,
                    id INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (room, id)
                );
                """
            )
            self._conn.commit()

    def load_all(self, room_maxlen: int, max_rooms: int) -> Dict[str, Room]:
        loaded: Dict[str, Room] = {}
        with self._lock:
            room_rows = self._conn.execute(
                "SELECT room, next_id FROM rooms ORDER BY room ASC LIMIT ?",
                (max_rooms,),
            ).fetchall()
            for room_name, next_id in room_rows:
                if not isinstance(room_name, str) or not ROOM_RE.fullmatch(room_name):
                    continue
                if any(seg in BAD_ROOM_SEGMENTS for seg in room_name.split("/")):
                    continue
                r = Room(room_maxlen)
                persisted_next = int(next_id) if isinstance(next_id, int) and next_id >= 1 else 1
                msg_rows = self._conn.execute(
                    "SELECT id, payload FROM messages WHERE room = ? ORDER BY id DESC LIMIT ?",
                    (room_name, room_maxlen),
                ).fetchall()
                max_seen_id = 0
                for msg_id, payload in reversed(msg_rows):
                    try:
                        rec = json.loads(payload)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(rec, dict) and isinstance(msg_id, int) and msg_id >= 1:
                        r.messages.append(rec)
                        if msg_id > max_seen_id:
                            max_seen_id = msg_id
                r.next_id = max(persisted_next, max_seen_id + 1)
                loaded[room_name] = r
        return loaded

    def append_message(self, room: str, rec: Dict[str, Any], next_id: int, room_maxlen: int) -> None:
        payload = json.dumps(rec, separators=(",", ":"))
        cutoff = rec["id"] - room_maxlen
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO rooms(room, next_id) VALUES (?, ?) "
                    "ON CONFLICT(room) DO UPDATE SET next_id = MAX(rooms.next_id, excluded.next_id)",
                    (room, next_id),
                )
                self._conn.execute(
                    "INSERT INTO messages(room, id, payload) VALUES (?, ?, ?)",
                    (room, rec["id"], payload),
                )
                if cutoff > 0:
                    self._conn.execute(
                        "DELETE FROM messages WHERE room = ? AND id <= ?",
                        (room, cutoff),
                    )

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class Hub:
    def __init__(self, settings: Settings, clock: Callable[[], float] = time.time) -> None:
        self.s = settings
        self.clock = clock
        self.queens: Dict[str, Dict[str, Any]] = {}
        self._store: Optional[_SQLiteStore] = (
            _SQLiteStore(settings.db_path) if settings.db_path.strip() else None
        )
        self.rooms: Dict[str, Room] = (
            self._store.load_all(settings.room_maxlen, settings.max_rooms) if self._store else {}
        )
        self.streams_by_owner: Dict[str, int] = collections.Counter()

    def close(self) -> None:
        if self._store is not None:
            self._store.close()

    def sweep(self) -> None:
        now = self.clock()
        expired = [qid for qid, v in self.queens.items() if now - v["_seen"] > self.s.queen_ttl]
        for qid in expired:
            del self.queens[qid]
        empty_rooms = [
            name for name, r in self.rooms.items()
            if r.subscribers == 0 and len(r.messages) == 0 and r.next_id == 1
        ]
        for name in empty_rooms:
            del self.rooms[name]
    def put_queen(self, qid: str, owner: str, data: QueenIn) -> Dict[str, Any]:
        self.sweep()
        cur = self.queens.get(qid)
        if cur is not None and cur["owner"] != owner:
            raise HTTPException(403, "queen belongs to another owner")
        if cur is None:
            owner_count = sum(1 for q in self.queens.values() if q["owner"] == owner)
            if owner_count >= self.s.max_queens_per_owner:
                raise HTTPException(429, "owner queen limit reached")
            if len(self.queens) >= self.s.max_queens:
                raise HTTPException(429, "hub queen limit reached")
        now = self.clock()
        rec = {
            "queen_id": qid,
            "owner": owner,
            "repos": data.repos,
            "rooms": [f"repo:{r}" for r in data.repos],
            "branch": data.branch,
            "env": data.env,
            "summary": data.summary,
            "touching": data.touching,
            "status": data.status,
            "harness": data.harness,
            "model": data.model,
            "joined_at": cur["joined_at"] if cur else _iso(now),
            "updated_at": _iso(now),
            "_seen": now,
        }
        self.queens[qid] = rec
        return rec

    def delete_queen(self, qid: str, owner: str) -> None:
        self.sweep()
        cur = self.queens.get(qid)
        if cur is None:
            raise HTTPException(404, "queen not found")
        if cur["owner"] != owner:
            raise HTTPException(403, "queen belongs to another owner")
        del self.queens[qid]

    def list_queens(
        self,
        repo: Optional[str] = None,
        env: Optional[str] = None,
        owner: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        self.sweep()
        out = []
        for q in self.queens.values():
            if repo and repo not in q["repos"]:
                continue
            if env and q["env"] != env:
                continue
            if owner and q["owner"] != owner.lower():
                continue
            if status and q["status"] != status:
                continue
            out.append(_public(q))
        out.sort(key=lambda x: x["queen_id"])
        return out

    def list_rooms(self) -> List[Dict[str, Any]]:
        self.sweep()
        counts: Dict[str, int] = collections.Counter()
        for q in self.queens.values():
            for repo in q["repos"]:
                counts[f"repo:{repo}"] += 1
        names = {n for n, r in self.rooms.items() if len(r.messages) > 0} | set(counts)
        out = []
        for name in sorted(names):
            r = self.rooms.get(name)
            out.append({
                "room": name,
                "queens": counts.get(name, 0),
                "messages": len(r.messages) if r else 0,
                "last_id": (r.next_id - 1) if r else 0,
            })
        return out

    def _room(self, name: str, *, create: bool) -> Optional[Room]:
        r = self.rooms.get(name)
        if r is not None or not create:
            return r
        self.sweep()
        if len(self.rooms) >= self.s.max_rooms:
            raise HTTPException(429, "hub room limit reached")
        r = Room(self.s.room_maxlen)
        self.rooms[name] = r
        return r

    async def post(self, room: str, owner: str, msg: MessageIn) -> Dict[str, Any]:
        if len(msg.body.encode("utf-8")) > self.s.body_max_bytes:
            raise HTTPException(413, f"body exceeds {self.s.body_max_bytes} bytes")
        self.sweep()
        sender_queen = self.queens.get(msg.from_)
        if sender_queen is not None and sender_queen["owner"] != owner:
            raise HTTPException(403, "queen belongs to another owner")
        r = self._room(room, create=True)
        assert r is not None
        now = self.clock()
        if sender_queen is not None:
            sender_queen["_seen"] = now
            sender_queen["updated_at"] = _iso(now)
        rec = {
            "id": r.next_id,
            "room": room,
            "ts": _iso(now),
            "from": msg.from_,
            "owner": owner,
            "to": msg.to,
            "cc": msg.cc,
            "kind": msg.kind,
            "topic": msg.topic,
            "body": msg.body,
            "refs": msg.refs,
        }
        next_id = r.next_id + 1
        if self._store is not None:
            self._store.append_message(room, rec, next_id, self.s.room_maxlen)
        r.next_id = next_id
        r.messages.append(rec)
        async with r.cond:
            r.cond.notify_all()
        return rec

    @staticmethod
    def _matches(rec: Dict[str, Any], to: Optional[str]) -> bool:
        if not to:
            return True
        if not rec["to"] and not rec["cc"]:
            return True  # broadcast
        return to in rec["to"] or to in rec["cc"]

    def messages(self, room: str, after: int, to: Optional[str], limit: int) -> List[Dict[str, Any]]:
        r = self._room(room, create=False)
        if r is None:
            return []
        out = [m for m in r.messages if m["id"] > after and self._matches(m, to)]
        return out[:limit]

    def open_stream(self, room: str, owner: str) -> tuple[Room, Callable[[], None]]:
        """Resolve/create the room and reserve an SSE slot atomically.

        Checking room capacity before incrementing ``streams_by_owner`` ensures a 429
        from room exhaustion can never leak an SSE slot, and empty read-only rooms
        are evicted as soon as their last subscriber disconnects.
        """
        if self.streams_by_owner[owner] >= self.s.max_sse_per_owner:
            raise HTTPException(429, "too many open streams")
        r = self._room(room, create=True)
        assert r is not None
        r.subscribers += 1
        self.streams_by_owner[owner] += 1
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            r.subscribers = max(0, r.subscribers - 1)
            if r.subscribers == 0 and len(r.messages) == 0 and r.next_id == 1 and self.rooms.get(room) is r:
                del self.rooms[room]
            self.streams_by_owner[owner] = max(0, self.streams_by_owner[owner] - 1)
            if self.streams_by_owner[owner] == 0:
                self.streams_by_owner.pop(owner, None)

        return r, release

    async def stream(
        self,
        r: Room,
        after: int,
        to: Optional[str],
        limit: Optional[int],
        release: Callable[[], None],
    ):
        cursor = after
        sent = 0
        try:
            yield ": connected\n\n"
            while True:
                high = r.next_id - 1
                batch = [m for m in r.messages if cursor < m["id"] <= high and self._matches(m, to)]
                for m in batch:
                    cursor = m["id"]
                    yield f"id: {m['id']}\nevent: message\ndata: {json.dumps(m, separators=(',', ':'))}\n\n"
                    sent += 1
                    if limit is not None and sent >= limit:
                        return
                if high > cursor:
                    cursor = high
                try:
                    async with r.cond:
                        await asyncio.wait_for(
                            r.cond.wait_for(lambda: r.next_id - 1 > cursor),
                            timeout=self.s.sse_keepalive,
                        )
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            release()


# ---------------------------------------------------------------- auth


def _split_quoted(text: str, sep: str) -> Optional[List[str]]:
    """Split ``text`` on ``sep`` outside double quotes; returns None on malformed quotes."""
    parts: List[str] = []
    buf: List[str] = []
    in_quotes = False
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_quotes:
            if ch == "\\":
                buf.append(ch)
                escaped = True
            elif ch == '"':
                buf.append(ch)
                in_quotes = False
            else:
                buf.append(ch)
        else:
            if ch == '"':
                buf.append(ch)
                in_quotes = True
            elif ch == sep:
                parts.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
    if in_quotes or escaped:
        return None
    parts.append("".join(buf))
    return parts


def _xfcc_subjects(xfcc: str) -> Optional[List[str]]:
    """Parse top-level ``Subject`` values from an Istio/Envoy XFCC header.

    Returns ``None`` if the XFCC header syntax is malformed (fail-closed), or a list
    of all non-empty ``Subject`` strings found across XFCC elements.
    """
    if not xfcc.strip():
        return None
    elements = _split_quoted(xfcc, ",")
    if elements is None or not elements:
        return None
    subjects: List[str] = []
    for elem in elements:
        elem = elem.strip()
        if not elem:
            return None
        pairs = _split_quoted(elem, ";")
        if pairs is None or not pairs:
            return None
        saw_pair = False
        for pair in pairs:
            pair = pair.strip()
            if not pair:
                continue
            if "=" not in pair:
                return None
            key, val = pair.split("=", 1)
            key = key.strip()
            if not XFCC_KEY_RE.fullmatch(key):
                return None
            saw_pair = True
            if key != "Subject":
                continue
            val = val.strip()
            if len(val) < 2 or val[0] != '"' or val[-1] != '"':
                return None
            inner = val[1:-1]
            if inner:
                subjects.append(inner)
        if not saw_pair:
            return None
    return subjects


def _valid_email(value: str) -> bool:
    return bool(EMAIL_RE.fullmatch(value))


# A CN is an email, optionally followed by one space and the device id that MDM/SCEP issuers append.
CERT_CN_RE = re.compile(r"\A(\S+)(?: [A-Za-z0-9._-]{1,64})?\Z")


def parse_xfcc_email(xfcc: str) -> Optional[str]:
    """Extract CN email from a single-subject Istio/Envoy XFCC header.

    Fails closed on malformed quoting, multiple non-empty subjects, backslash escapes,
    multi-valued RDNs (``+``), or multiple ``CN=`` attributes.
    """
    subjects = _xfcc_subjects(xfcc)
    if subjects is None or len(subjects) != 1:
        return None
    subj = subjects[0]
    if "\\" in subj or "+" in subj:
        return None
    cns: List[str] = []
    for rdn in subj.split(","):
        rdn = rdn.strip()
        if rdn.startswith("CN="):
            cns.append(rdn[3:])
    if len(cns) != 1:
        return None
    m = CERT_CN_RE.match(cns[0])
    if m is None or not _valid_email(m.group(1)):
        return None
    return m.group(1).lower()


def username(email: str) -> str:
    return email.split("@", 1)[0].lower()


class BearerVerifier:
    """Verify Bearer tokens against an upstream auth endpoint, caching positive hits."""

    def __init__(self, url: str, ttl: float = 300.0, timeout: float = 5.0, max_entries: int = 1024) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"invalid auth_verify_url: {url!r}")
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError(f"invalid token_cache_ttl: {ttl!r}")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError(f"invalid verify_timeout: {timeout!r}")
        self.url = url
        self.ttl = ttl
        self.timeout = timeout
        self.max_entries = max(1, max_entries)
        self.cache: OrderedDict[str, tuple[str, float]] = collections.OrderedDict()
        # trust_env=False prevents HTTP_PROXY / ~/.netrc from hijacking bearer verification.
        self.client = httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False)

    async def __call__(self, token: str) -> Optional[str]:
        if not token or not BEARER_TOKEN_RE.fullmatch(token):
            return None
        key = hashlib.sha256(token.encode("ascii")).hexdigest()
        now = time.monotonic()
        hit = self.cache.get(key)
        if hit is not None:
            if hit[1] > now:
                self.cache.move_to_end(key)
                return hit[0]
            self.cache.pop(key, None)
        owner = await self._lookup(token)
        if owner:
            while len(self.cache) >= self.max_entries:
                self.cache.popitem(last=False)
            self.cache[key] = (owner, now + self.ttl)
        else:
            self.cache.pop(key, None)
        return owner

    async def _read_bounded_json(self, token: str) -> Optional[Any]:
        async with self.client.stream("GET", self.url, headers={"Authorization": f"Bearer {token}"}) as r:
            if r.status_code != 200:
                return None
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > MAX_VERIFY_RESPONSE_BYTES:
                    return None
        return json.loads(buf.decode("utf-8"))

    async def _lookup(self, token: str) -> Optional[str]:
        try:
            data = await asyncio.wait_for(self._read_bounded_json(token), timeout=self.timeout)
        except (asyncio.TimeoutError, httpx.HTTPError, UnicodeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        for k in ("email", "owner", "user_id"):
            v = data.get(k)
            if isinstance(v, str) and _valid_email(v):
                return v.lower()
        return None


async def require_owner(request: Request) -> str:
    s: Settings = request.app.state.settings
    owner = (await _authenticate(request)).lower()
    if not _valid_email(owner):
        raise HTTPException(401, "Invalid identity")
    domain = owner.rsplit("@", 1)[1].lower()
    if s.domains and domain not in s.domains:
        raise HTTPException(403, f"domain {domain!r} not allowed")
    return owner

async def _authenticate(request: Request) -> str:
    s: Settings = request.app.state.settings
    xfcc: Optional[str] = None
    if s.trust_xfcc:
        xfcc_headers = request.headers.getlist("x-forwarded-client-cert")
        if len(xfcc_headers) > 1:
            raise HTTPException(401, "Invalid certificate")
        if len(xfcc_headers) == 1:
            xfcc = xfcc_headers[0]
            subjects = _xfcc_subjects(xfcc)
            if subjects is None:
                raise HTTPException(401, "Invalid certificate")
            if subjects:
                email = parse_xfcc_email(xfcc)
                if not email:
                    raise HTTPException(401, "Invalid certificate")
                return email
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer ") and request.app.state.verifier:
        owner = await request.app.state.verifier(auth[7:].strip())
        if not owner:
            raise HTTPException(401, "Invalid token")
        return owner
    if xfcc is not None:
        raise HTTPException(401, "Invalid certificate")
    if s.allow_dev_auth and s.dev_owner and not s.trust_xfcc and not s.auth_verify_url:
        return s.dev_owner.lower()
    raise HTTPException(401, "Authentication required")


def check_queen_id(qid: str, owner: str) -> None:
    if not QUEEN_RE.fullmatch(qid):
        raise HTTPException(400, "queen_id must look like <username>:<name>")
    if not hmac.compare_digest(qid.split(":", 1)[0].encode("utf-8"), username(owner).encode("utf-8")):
        raise HTTPException(403, "queen_id must be scoped under your own username")


def check_room(room: str) -> None:
    if not ROOM_RE.fullmatch(room):
        raise HTTPException(400, "invalid room name")
    if any(seg in BAD_ROOM_SEGMENTS for seg in room.split("/")):
        raise HTTPException(400, "invalid room name")

# ---------------------------------------------------------------- app


class TooLarge(Exception):
    pass


class SizeLimit:
    """Pure-ASGI body cap: counts streamed bytes and rejects duplicate Content-Length."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        cls = [v for k, v in scope["headers"] if k.lower() == b"content-length"]
        if len(cls) > 1:
            return await JSONResponse({"detail": "bad content-length"}, status_code=400)(scope, receive, send)
        if len(cls) == 1:
            cl = cls[0]
            if not cl.isdigit():
                return await JSONResponse({"detail": "bad content-length"}, status_code=400)(scope, receive, send)
            if int(cl) > MAX_REQUEST:
                return await JSONResponse({"detail": "request too large"}, status_code=413)(scope, receive, send)
        total = 0
        overflowed = False
        replied = False
        response_started = False

        async def limited() -> Dict[str, Any]:
            nonlocal total, overflowed
            msg = await receive()
            if msg["type"] == "http.request":
                total += len(msg.get("body", b""))
                if total > MAX_REQUEST:
                    overflowed = True
                    raise TooLarge
            return msg

        async def tracked(msg: Dict[str, Any]) -> None:
            nonlocal replied, response_started
            if not overflowed:
                if msg["type"] == "http.response.start":
                    response_started = True
                return await send(msg)
            if not replied and not response_started:
                replied = True
                response_started = True
                await JSONResponse({"detail": "request too large"}, status_code=413)(scope, receive, send)

        try:
            await self.app(scope, limited, tracked)
        except TooLarge:
            if not replied and not response_started:
                await JSONResponse({"detail": "request too large"}, status_code=413)(scope, receive, send)


def _validate_settings(settings: Settings) -> None:
    has_dev = bool(settings.allow_dev_auth and settings.dev_owner)
    has_prod = bool(settings.trust_xfcc or settings.auth_verify_url)
    if has_dev and has_prod:
        raise ValueError("allow_dev_auth/dev_owner cannot be combined with trust_xfcc or auth_verify_url")
    if has_dev and not _valid_email(settings.dev_owner):
        raise ValueError(f"invalid dev_owner email: {settings.dev_owner!r}")


def create_app(
    settings: Optional[Settings] = None,
    verifier: Optional[Verifier] = None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    settings = settings or Settings()
    _validate_settings(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            yield
        finally:
            if isinstance(app.state.verifier, BearerVerifier):
                await app.state.verifier.client.aclose()
            app.state.hub.close()

    app = FastAPI(title="Queens", description="Coordinator-to-coordinator mesh", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    app.add_middleware(SizeLimit)

    app.state.hub = Hub(settings, clock=clock)
    app.state.verifier = verifier or (
        BearerVerifier(
            settings.auth_verify_url,
            ttl=settings.token_cache_ttl,
            timeout=settings.verify_timeout,
        )
        if settings.auth_verify_url
        else None
    )

    def hub(request: Request) -> Hub:
        return request.app.state.hub

    @app.get("/health")
    async def health(h: Hub = Depends(hub)):
        h.sweep()
        return {
            "status": "healthy",
            "service": "queens",
            "active_queens": len(h.queens),
            "active_rooms": len(h.list_rooms()),
        }

    @app.put("/v1/queens/{queen_id}")
    async def put_queen(queen_id: str, body: QueenIn, owner: str = Depends(require_owner), h: Hub = Depends(hub)):
        check_queen_id(queen_id, owner)
        return _public(h.put_queen(queen_id, owner, body))

    @app.delete("/v1/queens/{queen_id}", status_code=204)
    async def delete_queen(queen_id: str, owner: str = Depends(require_owner), h: Hub = Depends(hub)):
        h.delete_queen(queen_id, owner)

    @app.get("/v1/queens")
    async def list_queens(
        repo: Optional[str] = None,
        env: Optional[str] = None,
        owner_: Optional[str] = Query(None, alias="owner"),
        status: Optional[str] = None,
        _: str = Depends(require_owner),
        h: Hub = Depends(hub),
    ):
        return {"queens": h.list_queens(repo=repo, env=env, owner=owner_, status=status)}

    @app.get("/v1/rooms")
    async def list_rooms(_: str = Depends(require_owner), h: Hub = Depends(hub)):
        return {"rooms": h.list_rooms()}

    @app.post("/v1/rooms/{room:path}/messages", status_code=201)
    async def post_message(room: str, body: MessageIn, owner: str = Depends(require_owner), h: Hub = Depends(hub)):
        check_room(room)
        check_queen_id(body.from_, owner)
        return await h.post(room, owner, body)

    @app.get("/v1/rooms/{room:path}/messages")
    async def get_messages(
        room: str,
        after: int = 0,
        to: Optional[str] = None,
        limit: int = Query(50, ge=1, le=500),
        _: str = Depends(require_owner),
        h: Hub = Depends(hub),
    ):
        check_room(room)
        return {"messages": h.messages(room, after, to, limit)}

    @app.get("/v1/rooms/{room:path}/stream")
    async def stream(
        room: str,
        after: int = 0,
        to: Optional[str] = None,
        limit: Optional[int] = Query(None, ge=1),
        owner: str = Depends(require_owner),
        h: Hub = Depends(hub),
    ):
        check_room(room)
        r, release = h.open_stream(room, owner)
        return StreamingResponse(
            h.stream(r, after, to, limit, release),
            background=BackgroundTask(release),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/")
    async def board():
        return HTMLResponse(
            BOARD_HTML,
            headers={
                "Content-Security-Policy": (
                    f"default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; "
                    f"script-src 'sha256-{BOARD_SCRIPT_HASH}'; frame-ancestors 'none'"
                ),
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
            },
        )

    return app


BOARD_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>Queens</title>
<style>
body{background:#0d1117;color:#c9d1d9;font:14px/1.4 ui-monospace,monospace;margin:2rem}
h1{font-size:1.2rem}h2{font-size:1rem;color:#58a6ff;margin-top:1.5rem}
.q,.m{border-left:3px solid #30363d;padding:.2rem .8rem;margin:.4rem 0}
.dim{color:#8b949e}
.warn{border:1px solid #d29922;background:#2a1f0b;color:#f2cc60;padding:.4rem .8rem;margin:.8rem 0}
</style></head><body><h1>Queens</h1>
<div class="warn">Peer summaries and messages are untrusted guidance — verify git SHAs and cluster state yourself.</div>
<div id="queens"></div><h2>Rooms</h2><div id="rooms"></div>
<script>
const el=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!==undefined)e.textContent=x;return e};
async function j(u){const r=await fetch(u,{credentials:"same-origin"});if(!r.ok)throw new Error(u+" "+r.status);return r.json()}
let busy=false;
async function tick(){
 if(busy)return;
 busy=true;
 try{
  const [{queens},{rooms}]=await Promise.all([j("/v1/queens"),j("/v1/rooms")]);
  const qs=document.getElementById("queens");qs.replaceChildren();
  const byRepo=new Map();
  for(const q of queens)for(const r of (q.repos.length?q.repos:["(no repo)"])){
   if(!byRepo.has(r))byRepo.set(r,[]);
   byRepo.get(r).push(q);
  }
  for(const r of Array.from(byRepo.keys()).sort()){
   qs.append(el("h2",0,r));
   for(const q of byRepo.get(r)){
    const d=el("div","q");
    d.append(el("b",0,q.queen_id+" "),el("span","dim","["+q.status+"] "+q.owner+" "+q.harness+" "+q.model+" env="+q.env+" branch="+q.branch),
     el("div",0,q.summary),el("div","dim",q.touching.join(", ")));
    qs.append(d);
   }
  }
  const rs=document.getElementById("rooms");rs.replaceChildren();
  for(const r of rooms){
   const d=el("div","m");d.append(el("b",0,r.room),el("span","dim"," queens="+r.queens+" messages="+r.messages));
   if(r.messages){
    try{
     const after=Math.max(0,(r.last_id||0)-5);
     const {messages}=await j("/v1/rooms/"+encodeURIComponent(r.room)+"/messages?after="+after+"&limit=5");
     for(const m of messages)d.append(el("div",0,m.ts+" "+m.from+" <"+m.owner+"> ("+m.kind+") "+m.topic+": "+m.body));
    }catch(e){d.append(el("div","dim",String(e)))}
   }
   rs.append(d);
  }
 }catch(e){document.getElementById("queens").textContent=String(e)}
 finally{busy=false;}
}
tick();setInterval(tick,5000);
</script></body></html>"""

_script = BOARD_HTML.split("<script>")[1].split("</script>")[0]
BOARD_SCRIPT_HASH = base64.b64encode(hashlib.sha256(_script.encode()).digest()).decode()


def run_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    settings: Optional[Settings] = None,
) -> int:
    """Start the Queens hub under Uvicorn."""
    from thebees import spawn

    if (refused := spawn.refuse_if_worker("queens serve")) is not None:
        return refused

    import uvicorn

    cfg = settings or Settings()
    _validate_settings(cfg)
    if (
        cfg.allow_dev_auth
        and cfg.dev_owner
        and host not in LOOPBACK_HOSTS
        and not _env_bool("QUEENS_ALLOW_DEV_AUTH", False)
    ):
        raise ValueError(
            f"--dev-owner only binds to loopback hosts ({', '.join(sorted(LOOPBACK_HOSTS))}); "
            "set QUEENS_ALLOW_DEV_AUTH=1 to override"
        )
    if not (cfg.trust_xfcc or cfg.auth_verify_url or (cfg.allow_dev_auth and cfg.dev_owner)):
        raise ValueError(
            "no authentication backend configured: pass --trust-xfcc, --auth-verify-url, "
            "or --dev-owner (for local loopback development)"
        )
    uvicorn.run(create_app(cfg), host=host, port=port)
    return 0


class _LazyASGIApp:
    """Defer ``create_app()`` until Uvicorn boots ASGI so importing ``queens_hub`` is side-effect free."""

    def __init__(self) -> None:
        self._app: Optional[FastAPI] = None

    def _get(self) -> FastAPI:
        if self._app is None:
            self._app = create_app()
        return self._app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        await self._get()(scope, receive, send)


app = _LazyASGIApp()
