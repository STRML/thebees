"""Local inference seats: a health probe, slots shared by every room, and a per-room mode.

A seat with `local: true` runs on hardware you own. Its pool has `capacity` slots across all rooms; a seat scores
100 * free / capacity while its probe answers. A room's mode (`thebees --room R local [prefer|only|off]`) decides how
much a spawn prefers them: unset uses them for the roles and hours in the config, prefer takes one whenever it is
up and free, only refuses everything else. thebees enforces the seat and model it starts, not what a harness does
inside a turn.
"""
import concurrent.futures
import datetime
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from thebees import config as thebees_config
from thebees import store, usage_live

PROBE_TIMEOUT = 2
STATS_MAX_BYTES = 1_000_000
KEY_MAX_BYTES = 4096
MAX_COUNTER = 1_000_000_000
ROUTER_STATS_PATHS = ("/stats.json", "/router.json")
TOKEN_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z:/=]+")
MODES = ("prefer", "only")
EXIT_REFUSED = 5


class Refused(Exception):
    """A spawn or a worker start that the room's local mode forbids."""


# ---- configuration -----------------------------------------------------------------------------

def seat_names(cfg):
    return sorted(name for name, entry in cfg["seats"].items() if thebees_config.is_local(entry))


def pools(cfg):
    return sorted({thebees_config.pool(cfg, name) for name in seat_names(cfg)})


def capacity(cfg, name):
    return cfg["seats"][name].get("capacity", 1)


def models_for(cfg, seat):
    return [m["model"] for m in cfg["models"] if seat in m["seats"]]


def model_entry(cfg, seat, model):
    return next((m for m in cfg["models"] if seat in m["seats"] and thebees_config.model_matches(m["model"], model)), {})


def in_window(local_cfg, now):
    """Whether `now` (local wall clock) falls in the configured hours or days. No hours and no days means always."""
    if not local_cfg["hours"] and not local_cfg["days"]:
        return True
    if now.weekday() in local_cfg["days"]:
        return True
    minute = now.hour * 60 + now.minute
    return any(
        start <= minute < end if start < end else minute >= start or minute < end
        for start, end in local_cfg["hours"]
    )


def window_open(local_cfg, now):
    """Whether local seats are open to their roles outright. With neither hours nor days they are open unless `below`
    is set, which makes every time outside the window so local seats join only when the cloud runs low."""
    if not local_cfg["hours"] and not local_cfg["days"]:
        return local_cfg["below"] is None
    return in_window(local_cfg, now)


def default_offer(cfg, role, now):
    """(may use local seats, cloud score at or below which it may) for a room with no mode set."""
    local_cfg = cfg["local"]
    if role not in local_cfg["roles"]:
        return False, None
    if window_open(local_cfg, now):
        return True, None
    return local_cfg["below"] is not None, local_cfg["below"]


# ---- probe, slots and scores ---------------------------------------------------------------------

def probe_timeout(cfg, name):
    value = cfg["seats"][name].get("probe_timeout")
    return float(PROBE_TIMEOUT if value is None else value)


def failure_reason(exc, timeout=PROBE_TIMEOUT):
    cause = getattr(exc, "reason", exc)
    if isinstance(cause, TimeoutError):
        return f"timed out after {timeout:g}s"
    if isinstance(cause, ConnectionRefusedError):
        return "connection refused"
    return str(cause) or type(cause).__name__


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _parse_flag(obj, key):
    val = obj.get(key)
    if val is None:
        return None
    if not isinstance(val, bool):
        raise ValueError(key)
    return val


def _parse_nonneg(obj, key):
    value = obj.get(key)
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(key)
    if isinstance(value, int):
        if value < 0:
            raise ValueError(key)
        return min(value, MAX_COUNTER)
    if isinstance(value, float) and thebees_config.is_finite(value) and value.is_integer() and value >= 0:
        return min(int(value), MAX_COUNTER)
    raise ValueError(key)


def _parse_nonneg_float(obj, key):
    value = obj.get(key)
    if value is None:
        return None
    if not thebees_config.is_finite(value) or value < 0:
        raise ValueError(key)
    return float(value)


def _parse_load_5m(data):
    raw = data.get("load_5m")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("load_5m")
    load_ratio = _parse_nonneg_float(raw, "load_ratio")
    os_load_5m_per_core = _parse_nonneg_float(raw, "os_load_5m_per_core")
    gpu_5m_pct = _parse_nonneg_float(raw, "gpu_5m_pct")
    cpu_5m_pct = _parse_nonneg_float(raw, "cpu_5m_pct")
    if load_ratio is None:
        parts = []
        if os_load_5m_per_core is not None:
            parts.append(os_load_5m_per_core)
        if gpu_5m_pct is not None:
            parts.append(gpu_5m_pct / 100.0)
        if parts:
            load_ratio = max(parts)
        elif cpu_5m_pct is not None:
            load_ratio = cpu_5m_pct / 100.0
    return load_ratio


def _clamp_sum(values):
    total = 0
    for v in values:
        total = min(total + v, MAX_COUNTER)
    return total


def is_router_stats_url(url):
    if not isinstance(url, str):
        return False
    try:
        path = urllib.parse.urlsplit(url).path.rstrip("/")
    except ValueError:
        return False
    return path.endswith(ROUTER_STATS_PATHS)


def _mirrored_followers(data, groups):
    """Members whose `/router.json` `inflight` mirrors a leader, so summing avoids double-counting."""
    cluster = data.get("cluster")
    if isinstance(cluster, dict):
        switcher = cluster.get("switcher")
        if switcher is not None and not isinstance(switcher, dict):
            raise ValueError("switcher")
        formed = switcher.get("formed") if isinstance(switcher, dict) else None
        if formed is not None:
            if not isinstance(formed, list):
                raise ValueError("formed")
            followers = set()
            for entry in formed:
                if not isinstance(entry, dict):
                    raise ValueError("formed entry")
                leader = entry.get("leader")
                members = entry.get("members")
                if members is not None and not isinstance(members, list):
                    raise ValueError("formed members")
                if isinstance(leader, str) and isinstance(members, list):
                    followers.update(m for m in members if isinstance(m, str) and m != leader)
            return followers
        layout = data.get("layout")
        mode = cluster.get("mode") if isinstance(cluster.get("mode"), str) else (
            layout.get("mode") if isinstance(layout, dict) else None
        )
        if mode == "tp4" and groups:
            leader = cluster.get("leader")
            keep = leader if isinstance(leader, str) and leader in groups else next(iter(groups))
            return {name for name in groups if name != keep}
    return set()


def parse_router_stats(raw):
    """Parse an mlx-router `/stats.json` or `/router.json` payload into `(stats | None, note)`.

    Malformed JSON, deeply nested payloads, or invalid fields fail soft with `(None, "malformed stats")`."""
    if not raw.strip():
        return None, "malformed stats"
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("root")
        has_groups = data.get("groups") is not None
        has_cluster = data.get("cluster") is not None
        has_total = data.get("total") is not None
        if not (has_groups or has_cluster or has_total):
            return None, "malformed stats"

        groups = data["groups"] if has_groups else {}
        if not isinstance(groups, dict):
            raise ValueError("groups")
        followers = _mirrored_followers(data, groups) if has_groups else set()

        total_groups = serving_groups = 0
        group_inflights = []
        for gname, group in groups.items():
            if not isinstance(group, dict):
                raise ValueError("group")
            total_groups += 1
            state = group.get("state")
            if state is not None and not isinstance(state, str):
                raise ValueError("state")
            down = _parse_flag(group, "down")
            drained = _parse_flag(group, "drained")
            serving = (state == "serving" if state is not None else True) and not down and not drained
            serving_groups += int(serving)
            n = _parse_nonneg(group, "inflight")
            if n is not None and gname not in followers:
                group_inflights.append(n)

        total_inflight = None
        if has_total:
            total = data["total"]
            if not isinstance(total, dict):
                raise ValueError("total")
            total_inflight = _parse_nonneg(total, "inflight")

        queued = 0
        holding = down_draining = False
        healthy_boxes = total_boxes = None
        box_inflights = []
        if has_cluster:
            cluster = data["cluster"]
            if not isinstance(cluster, dict):
                raise ValueError("cluster")
            switcher = cluster.get("switcher")
            if switcher is not None and not isinstance(switcher, dict):
                raise ValueError("switcher")
            switcher_enabled = _parse_flag(switcher, "enabled") if isinstance(switcher, dict) else None
            admission = cluster.get("admission")
            if admission is not None:
                if not isinstance(admission, dict):
                    raise ValueError("admission")
                holding = bool(_parse_flag(admission, "holding"))
                down_draining = bool(_parse_flag(admission, "down_draining"))
                waiters = _parse_nonneg(admission, "waiters")
                recovery_waiters = _parse_nonneg(admission, "recovery_waiters")
                # In mlx-router, `waiters` already includes `recovery_waiters`.
                queued = max(waiters or 0, recovery_waiters or 0)
            boxes = cluster.get("boxes")
            if boxes is not None:
                if not isinstance(boxes, dict):
                    raise ValueError("boxes")
                box_healthy = 0
                for box in boxes.values():
                    if not isinstance(box, dict):
                        raise ValueError("box")
                    quar = _parse_flag(box, "quarantined")
                    poll = _parse_flag(box, "poll_ok")
                    adm = _parse_flag(box, "admitting")
                    if quar is not True and poll is not False and adm is not False:
                        box_healthy += 1
                    n = _parse_nonneg(box, "in_flight")
                    if n is not None:
                        box_inflights.append(n)
                if switcher_enabled is not False:
                    total_boxes = len(boxes)
                    healthy_boxes = box_healthy

        if total_inflight is not None:
            inflight = total_inflight
        elif group_inflights:
            inflight = _clamp_sum(group_inflights)
        elif box_inflights:
            inflight = _clamp_sum(box_inflights)
        else:
            inflight = 0

        try:
            load_5m_ratio = _parse_load_5m(data)
            stats_note = ""
        except ValueError:
            load_5m_ratio = None
            stats_note = "malformed load_5m"

        return {
            "inflight": inflight,
            "queued": queued,
            "serving_groups": serving_groups,
            "total_groups": total_groups,
            "holding": holding,
            "down_draining": down_draining,
            "healthy_boxes": healthy_boxes,
            "total_boxes": total_boxes,
            "load_5m_ratio": load_5m_ratio,
        }, stats_note
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, "malformed stats"


def run_stats_key_command(command, timeout=PROBE_TIMEOUT):
    """Run `stats_key_command`, returning `(token | None, error_note)` without leaking command output."""
    try:
        rc, stdout_text, overflow = usage_live.run_bounded_stdout(
            command,
            timeout=timeout,
            max_bytes=KEY_MAX_BYTES,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return None, f"stats_key_command failed: {type(exc).__name__}"
    if overflow:
        return None, "stats_key_command output too large"
    if rc != 0:
        return None, f"stats_key_command exited {rc}"
    token = stdout_text.strip()
    if not token:
        return None, "stats_key_command returned empty token"
    if not TOKEN_RE.fullmatch(token):
        return None, "stats_key_command returned invalid bearer token"
    return token, ""


def fetch_probe_once(url, timeout=PROBE_TIMEOUT, *, expect_stats=False, auth_token=None):
    """Fetch `url` once without proxies or redirects, returning `(up, reason, stats, stats_note)`."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    target = (
        urllib.request.Request(url, headers={"Authorization": f"Bearer {auth_token}"})
        if auth_token
        else url
    )
    try:
        with opener.open(target, timeout=timeout) as response:
            if not expect_stats:
                return True, "", None, ""
            body = response.read(STATS_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}", None, ""
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return False, failure_reason(exc, timeout=timeout), None, ""
    if len(body) > STATS_MAX_BYTES:
        return True, "", None, "stats too large"
    stats, stats_note = parse_router_stats(body)
    return True, "", stats, stats_note


def fetch_probe(url, timeout=PROBE_TIMEOUT, *, expect_stats=False, auth_token=None):
    """`(up, why not, stats, stats_note)` bounded by `timeout` seconds, name lookup included."""
    answer = []

    def run():
        try:
            answer.append(
                fetch_probe_once(url, timeout=timeout, expect_stats=expect_stats, auth_token=auth_token)
            )
        except Exception as exc:  # noqa: BLE001
            answer.append((False, failure_reason(exc, timeout=timeout), None, ""))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    return answer[0] if answer else (False, f"timed out after {timeout:g}s", None, "")


def probe(url, timeout=PROBE_TIMEOUT):
    """(up, why not): up when the URL answers 2xx within `timeout` seconds, name lookup included.

    The lookup has no timeout of its own, so the request runs in a thread that is given up on at the deadline.
    Proxy settings are ignored."""
    return fetch_probe(url, timeout=timeout)[:2]


def probe_stats_all(cfg, *, include_stats_url=True):
    """`{seat: (up, reason, stats, stats_note)}`, running independent probes concurrently and sharing per-seat deadlines."""
    t0 = time.monotonic()
    seat_meta = {}
    key_specs = {}
    unauth_specs = set()
    for name in seat_names(cfg):
        entry = cfg["seats"][name]
        timeout = probe_timeout(cfg, name)
        probe_url = entry.get("probe")
        raw_stats_url = entry.get("stats_url")
        stats_url = raw_stats_url if include_stats_url else None
        probe_expects_stats = bool(probe_url) and (is_router_stats_url(probe_url) or probe_url == raw_stats_url)
        cmd = entry.get("stats_key_command")
        needs_key = bool(cmd) and (bool(stats_url) or probe_expects_stats)
        cmd_key = tuple(cmd) if needs_key else None
        seat_meta[name] = (timeout, probe_url, stats_url, probe_expects_stats, cmd_key)
        if cmd_key is not None:
            key_specs[cmd_key] = max(key_specs.get(cmd_key, 0.0), timeout)
        if probe_url and not (probe_expects_stats and cmd_key is not None):
            unauth_specs.add((probe_url, timeout, probe_expects_stats, None))
        if stats_url and cmd_key is None:
            unauth_specs.add((stats_url, timeout, True, None))

    answers = {}
    key_results = {}
    max_workers = max(1, len(key_specs) + len(unauth_specs))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        # Start independent probes and key commands together so slow helpers never delay unrelated probes.
        unauth_futs = {
            spec: executor.submit(fetch_probe, spec[0], timeout=spec[1], expect_stats=spec[2], auth_token=None)
            for spec in sorted(unauth_specs, key=lambda s: (s[0], s[1], s[2]))
        }
        key_futs = {
            cmd_key: executor.submit(run_stats_key_command, list(cmd_key), timeout=k_timeout)
            for cmd_key, k_timeout in sorted(key_specs.items())
        }
        for cmd_key, fut in key_futs.items():
            key_results[cmd_key] = fut.result()

        # Submit authenticated fetches using each seat's remaining probe_timeout budget.
        elapsed = time.monotonic() - t0
        seat_specs = {}
        auth_specs = {}
        for name, (timeout, probe_url, stats_url, probe_expects_stats, cmd_key) in seat_meta.items():
            auth_token, key_err = key_results[cmd_key] if cmd_key is not None else (None, "")
            remaining = max(0.0, timeout - elapsed) if cmd_key is not None else timeout
            if probe_url:
                if probe_expects_stats and cmd_key is not None:
                    p_spec = (probe_url, timeout, True, auth_token, remaining)
                else:
                    p_spec = (probe_url, timeout, probe_expects_stats, None, timeout)
            else:
                p_spec = None
            if stats_url and not key_err:
                s_spec = (stats_url, timeout, True, auth_token, remaining)
            else:
                s_spec = None
            if s_spec is not None and p_spec is not None and s_spec[:4] == p_spec[:4]:
                s_spec = None
            seat_specs[name] = (p_spec, s_spec, key_err)
            for spec in (p_spec, s_spec):
                if spec is None or spec[:4] in unauth_futs:
                    continue
                base = spec[:4]
                prev_rem = auth_specs.get(base)
                if prev_rem is None or spec[4] > prev_rem:
                    auth_specs[base] = spec[4]

        auth_futs = {}
        for base, rem in sorted(auth_specs.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2], kv[0][3] or "")):
            if rem <= 0.0:
                answers[base] = (False, f"timed out after {base[1]:g}s", None, "")
            else:
                auth_futs[base] = executor.submit(
                    fetch_probe, base[0], timeout=rem, expect_stats=base[2], auth_token=base[3]
                )
        for spec, fut in unauth_futs.items():
            answers[spec] = fut.result()
        for base, fut in auth_futs.items():
            answers[base] = fut.result()

    out = {}
    for name, (p_spec, s_spec, key_err) in seat_specs.items():
        p_key = p_spec[:4] if p_spec is not None else None
        s_key = s_spec[:4] if s_spec is not None else None
        if p_key and s_key:
            up, why, p_stats, p_note = answers[p_key]
            s_up, s_why, s_stats, s_note = answers[s_key]
            if not up:
                out[name] = (False, why, None, "")
            elif s_stats is not None:
                out[name] = (True, "", s_stats, s_note)
            elif p_stats is not None:
                out[name] = (True, "", p_stats, p_note or s_note)
            else:
                note = s_note or (f"stats unavailable: {s_why}" if not s_up else "")
                out[name] = (True, "", None, note)
        elif p_key and key_err:
            up, why, p_stats, p_note = answers[p_key]
            if not up:
                reason = f"{why}; {key_err}" if why else key_err
                out[name] = (False, reason, None, "")
            elif p_stats is not None:
                out[name] = (True, "", p_stats, p_note)
            else:
                out[name] = (True, "", None, p_note or f"stats unavailable: {key_err}")
        elif s_key:
            s_up, s_why, s_stats, s_note = answers[s_key]
            if not s_up:
                out[name] = (True, "", None, f"stats unavailable: {s_why}")
            else:
                out[name] = (True, "", s_stats, s_note)
        elif key_err:
            out[name] = (True, "", None, f"stats unavailable: {key_err}")
        elif p_key:
            out[name] = answers[p_key]
        else:
            out[name] = (True, "", None, "")
    return out


def probe_all(cfg):
    """{seat: (up, why not)}, asking each distinct (URL, timeout) once, together. A seat without a probe counts as up."""
    return {name: answer[:2] for name, answer in probe_stats_all(cfg, include_stats_url=False).items()}


def pool_usage(r, cfg, skip=None):
    """Live workers per pool across all rooms: present, not retired, and `skip` (room, agent) left out."""
    used = {}
    for key in r.scan_iter(match=store.k_member("*", "*"), count=store.SCAN_COUNT):
        room, agent = key.rsplit(":", 2)[1:]
        member = r.hgetall(key)
        if (room, agent) == skip or member.get("state") == "retired" or not member.get("harness"):
            continue
        if r.exists(store.k_presence(room, agent)):
            name = thebees_config.pool(cfg, member["harness"])
            used[name] = used.get(name, 0) + 1
    return used


def seat_row(cfg, name, taken, answer, stats=None, stats_note=""):
    pool_name, size = thebees_config.pool(cfg, name), capacity(cfg, name)
    up, why = answer
    free = max(0, size - taken)
    bonus = (cfg.get("local") or {}).get("bonus", 0.0)
    reasons = ([] if up else [why or "down"]) + ([f"pool {pool_name} full ({taken}/{size})"] if not free else [])
    inflight = queued = 0
    health = 1.0
    blocked = False
    if stats is not None and up:
        total_groups = stats["total_groups"]
        serving_groups = stats["serving_groups"]
        inflight = stats["inflight"]
        queued = stats["queued"]
        if total_groups > 0 and serving_groups == 0:
            up = False
            blocked = True
            reasons.append("no serving groups")
        elif stats["total_boxes"] and stats["healthy_boxes"] == 0:
            up = False
            blocked = True
            reasons.append("no healthy boxes")
        elif stats["down_draining"]:
            blocked = True
            reasons.append("cluster draining")
        elif stats["holding"]:
            blocked = True
            reasons.append("cluster holding")
        else:
            if total_groups > 0:
                health = serving_groups / total_groups
                if serving_groups < total_groups:
                    reasons.append(f"{serving_groups}/{total_groups} groups serving")
    cluster_load = inflight + queued
    effective_free = max(0, size - max(taken, cluster_load))
    load_5m_ratio = stats.get("load_5m_ratio") if stats is not None else None
    load_scale = (1.0 - min(load_5m_ratio, 1.0)) if load_5m_ratio is not None else 1.0
    if blocked:
        score = None
    elif up and effective_free:
        free_pct = (
            (effective_free * 10_000 // size) / 100.0
            if size.bit_length() > 1000
            else 100.0 * effective_free / size
        )
        score = ((bonus if not queued else 0.0) + free_pct) * load_scale * health / (1.0 + queued)
        load_parts = [f"inflight {inflight}"] if inflight else []
        if queued:
            load_parts.append(f"queued {queued}")
        if load_5m_ratio:
            load_parts.append(f"5m load {load_5m_ratio:.0%}")
        if load_parts:
            reasons.append(", ".join(load_parts))
    else:
        score = None
        if up and free:
            reasons.append(f"cluster busy ({cluster_load}/{size})")
    if stats_note:
        reasons.append(stats_note)
    row = {
        "seat": name,
        "pool": pool_name,
        "capacity": size,
        "used": taken,
        "free": free,
        "up": up,
        "reason": "; ".join(reasons),
        "score": score,
        "models": models_for(cfg, name),
    }
    if stats is not None:
        row["cluster"] = stats
    return row


def status(r, cfg, skip=None):
    """One row per local seat: pool, slots, probe result and score (None when excluded)."""
    names = seat_names(cfg)
    if not names:
        return []
    answers, used = probe_stats_all(cfg), pool_usage(r, cfg, skip)
    return [
        seat_row(
            cfg, name, used.get(thebees_config.pool(cfg, name), 0),
            answers[name][:2], stats=answers[name][2], stats_note=answers[name][3],
        )
        for name in names
    ]


def scores_of(rows):
    return {row["seat"]: row["score"] for row in rows if row["score"] is not None}


# ---- the room's mode -------------------------------------------------------------------------------

def get_mode(r, room):
    """None, 'prefer' or 'only'. A value this version does not know is 'only', so a typo never opens the room."""
    value = r.hget(store.k_meta(room), "local_mode")
    if not value:
        return None
    return value if value == "prefer" else "only"


def set_mode(r, room, mode):
    if mode in (None, "off"):
        r.hdel(store.k_meta(room), "local_mode")
    else:
        r.hset(store.k_meta(room), "local_mode", mode)


def unavailable(rows):
    return "; ".join(f"{row['seat']}: {row['reason']}" for row in rows if row["score"] is None)


def no_seats_note(cfg):
    return f"no local seats are configured in {thebees_config.config_path()}; mark a seat `local: true`"


def only_violation(cfg, room, seat_name, model):
    """Why a seat and model may not start in a local-only room, or None. Used by spawn and again by the worker."""
    off = f"thebees --room {room} local off"
    entry = cfg["seats"].get(seat_name)
    if not entry or not thebees_config.is_local(entry):
        return f"room {room} is local-only, so seat {seat_name} (not a local seat) is not allowed; `{off}` lifts it"
    listed = models_for(cfg, seat_name)
    if model and any(thebees_config.model_matches(entry_model, model) for entry_model in listed):
        return None
    allowed = ", ".join(listed) or "none are listed in the config"
    return f"room {room} is local-only, so seat {seat_name} needs one of its listed models ({allowed}); got {model or 'none'}"


def pick_only(cfg, args, rows, *, needs_tools=False):
    """The seat a local-only room gives this spawn, or Refused."""
    if args.harness:
        return pick_named(cfg, args, rows)
    if not rows:
        raise Refused(f"room {args.room} is local-only but {no_seats_note(cfg)}, or `thebees --room {args.room} local off`")
    allowed = sorted({model for row in rows for model in row["models"]})
    if args.model and not any(thebees_config.model_matches(m, args.model) for m in allowed):
        raise Refused(f"room {args.room} is local-only and no local seat lists model {args.model}; allowed: {', '.join(allowed)}")
    lens_label = getattr(args, "lens_label", None)
    prefer = thebees_config.prefer_for(cfg, args.role, lens_label)
    avoid = thebees_config.avoid_for(cfg, args.role, lens_label)
    seat = thebees_config.choose_local(
        cfg, args.role, scores_of(rows), args.model, needs_tools=needs_tools, prefer=prefer, avoid=avoid,
    )
    if not seat:
        if needs_tools and thebees_config.choose_local(cfg, args.role, scores_of(rows), args.model, prefer=prefer, avoid=avoid):
            raise Refused(f"room {args.room} is local-only and no available local seat has tools")
        raise Refused(f"room {args.room} is local-only and no local seat is available ({unavailable(rows)})")
    return {**seat, "model": args.model or seat["model"], "effort": args.effort or seat["effort"]}


def offer_scores(cfg, role, now, prefer, r, *, skip=None, model_override=None):
    """`(local_scores, local_below, prefer_only_seats)` offered in unset room mode."""
    allowed, below = default_offer(cfg, role, now)
    if r is None:
        return None, below, None
    if allowed:
        return scores_of(status(r, cfg, skip)), below, None
    effective_prefer = None if model_override else prefer
    pref_locals = thebees_config.prefer_local_seats(cfg, effective_prefer, role=role)
    if not pref_locals:
        return None, below, None
    all_local = scores_of(status(r, cfg, skip))
    offered = {k: v for k, v in all_local.items() if k in pref_locals}
    return offered, None, pref_locals


def may_pick(cfg, args, mode, now):
    """Whether this spawn could end on a local seat, so it must hold the pool locks."""
    if not pools(cfg):
        return False
    if mode:
        return True
    if args.harness:
        return thebees_config.is_local(cfg["seats"].get(args.harness) or {})
    if not getattr(args, "model", None):
        prefer = thebees_config.prefer_for(cfg, args.role, getattr(args, "lens_label", None))
        if thebees_config.prefer_local_seats(cfg, prefer, role=args.role):
            return True
    return default_offer(cfg, args.role, now)[0]


def check_named(r, cfg, args):
    """A local seat named with --harness still needs a free slot and an answering probe."""
    if not thebees_config.is_local(cfg["seats"].get(args.harness) or {}):
        return
    row = next(row for row in status(r, cfg, skip=(args.room, args.agent)) if row["seat"] == args.harness)
    if row["score"] is None:
        raise Refused(f"seat {args.harness} is not available ({row['reason']})")


def pick_named(cfg, args, rows):
    problem = only_violation(cfg, args.room, args.harness, args.model)
    if problem:
        raise Refused(problem)
    row = next(row for row in rows if row["seat"] == args.harness)
    if row["score"] is None:
        raise Refused(f"room {args.room} is local-only and seat {args.harness} is not available ({row['reason']})")
    return {
        "harness": args.harness,
        "model": args.model,
        "effort": args.effort or model_entry(cfg, args.harness, args.model).get("effort"),
    }


def fallback_note(room, cfg, rows, chosen):
    why = unavailable(rows) if rows else no_seats_note(cfg)
    return f"thebees spawn: room {room} prefers local seats but none is available ({why}); using cloud seat {chosen['harness']}\n"


# ---- the `thebees local` command -------------------------------------------------------------------------

def clock(minutes):
    return f"{minutes // 60:02}:{minutes % 60:02}"


def default_report(cfg, now):
    local_cfg = cfg["local"]
    return {
        "roles": local_cfg["roles"],
        "hours": [f"{clock(start)}-{clock(end)}" for start, end in local_cfg["hours"]],
        "days": [thebees_config.DAYS[day] for day in sorted(local_cfg["days"])],
        "below": local_cfg["below"],
        "in_window": window_open(local_cfg, now),
    }


def worker_pid(room, agent):
    try:
        pid = int(open(store.room_file(room, f"{agent}.pid")).read().strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return None
    return pid


def cloud_workers(r, cfg, room):
    """Running workers on cloud seats. An open session has no worker process, so it is not listed."""
    found = []
    for key in r.scan_iter(match=store.k_member(room, "*"), count=store.SCAN_COUNT):
        agent = key.rsplit(":", 1)[-1]
        member = r.hgetall(key)
        seat = member.get("harness")
        if not seat or member.get("state") == "retired" or thebees_config.is_local(cfg["seats"].get(seat) or {}):
            continue
        pid = worker_pid(room, agent)
        if pid and r.exists(store.k_presence(room, agent)):
            found.append({"agent": agent, "seat": seat, "pid": pid})
    return sorted(found, key=lambda worker: worker["agent"])


def print_report(report, room):
    line = store.terminal_line
    print(f"room {line(room)}: local mode {report['mode'] or 'unset'}")
    default = report["default"]
    when = ", ".join(filter(None, [
        f"hours {' '.join(default['hours'])}" if default["hours"] else "",
        f"days {' '.join(default['days'])}" if default["days"] else "",
        f"or below {default['below']:g} cloud headroom" if default["below"] is not None else "",
    ]))
    state = "inside" if default["in_window"] else "outside"
    print(f"unset mode: roles {', '.join(default['roles']) or 'none'}" + (f"; {when} (now {state})" if when else ""))
    if not report["seats"]:
        print("no local seats configured")
        return
    print("\t".join(("SEAT", "POOL", "USED", "FREE", "SCORE", "STATUS", "MODELS")))
    for row in report["seats"]:
        status = "up" if row["up"] else f"down ({row['reason']})"
        if row["up"] and row["reason"]:
            status = f"up, {row['reason']}"
        score = "-" if row["score"] is None else f"{row['score']:.0f}"
        print("\t".join((
            line(row["seat"]), line(row["pool"]), f"{row['used']}/{row['capacity']}", str(row["free"]),
            score, line(status), line(", ".join(row["models"])),
        )))


def print_cloud_workers(workers, room):
    if not workers:
        return
    print(f"Cloud workers still running in room {store.terminal_line(room)} (local-only does not stop them):")
    for worker in workers:
        print(f"  {store.terminal_line(worker['agent'])} ({store.terminal_line(worker['seat'])}): thebees --room {room} stop {worker['agent']}")


def cmd_local(r, args):
    cfg = thebees_config.load()
    if args.mode:
        if not args.room_given:
            sys.stderr.write("thebees local: --room is required to set a mode (it never falls back to the default room)\n")
            return 2
        set_mode(r, args.room, args.mode)
    report = {
        "room": args.room,
        "mode": get_mode(r, args.room),
        "seats": status(r, cfg),
        "default": default_report(cfg, datetime.datetime.now()),
        "cloud_workers": cloud_workers(r, cfg, args.room),
    }
    if args.json:
        print(json.dumps(report))
        return 0
    print_report(report, args.room)
    if args.mode == "only":
        print_cloud_workers(report["cloud_workers"], args.room)
    return 0
