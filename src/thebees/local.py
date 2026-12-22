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
import math
import os
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

from thebees import config as thebees_config
from thebees import store

PROBE_TIMEOUT = 2
STATS_MAX_BYTES = 1_000_000
ROUTER_STATS_PATHS = ("/stats.json", "/router.json")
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


def _nonneg_int(value):
    """Strict non-negative integer (rejects bools, floats that aren't finite ints, negatives, and strings)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        return None
    n = int(value)
    return n if n >= 0 else None


def _decode_json_object(raw, *, expect_stats):
    if isinstance(raw, (bytes, bytearray, str)):
        if not raw.strip():
            return None, "malformed stats" if expect_stats else ""
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return None, "malformed stats" if expect_stats else ""
    else:
        data = raw
    if not isinstance(data, dict):
        return None, "malformed stats" if expect_stats else ""
    return data, ""


def _parse_flag(obj, key):
    val = obj.get(key)
    if val is None:
        return None, True
    if not isinstance(val, bool):
        return None, False
    return val, True


def _parse_nonneg_field(obj, key):
    if key not in obj or obj[key] is None:
        return None, True
    n = _nonneg_int(obj[key])
    return n, n is not None


def is_router_stats_url(url):
    if not isinstance(url, str):
        return False
    path = urllib.parse.urlsplit(url).path.rstrip("/")
    return path.endswith(ROUTER_STATS_PATHS)


def parse_router_stats(raw, *, expect_stats=False):
    """Parse an mlx-router `/stats.json` or `/router.json` payload into `(stats | None, note)`.

    Non-router 2xx bodies (e.g. `{"status": "ok"}` or `ok`) return `(None, "")` unless `expect_stats=True`.
    Malformed JSON or invalid recognized fields fail soft and return `(None, "malformed stats")`."""
    data, note = _decode_json_object(raw, expect_stats=expect_stats)
    if data is None:
        return None, note

    has_groups = data.get("groups") is not None
    has_cluster = data.get("cluster") is not None
    has_total = data.get("total") is not None
    if not (has_groups or has_cluster or has_total):
        return (None, "malformed stats") if expect_stats else (None, "")

    bad = (None, "malformed stats")
    total_groups = serving_groups = group_inflight = 0
    saw_group_inflight = False
    if has_groups:
        groups = data["groups"]
        if not isinstance(groups, dict):
            return bad
        for group in groups.values():
            if not isinstance(group, dict):
                return bad
            total_groups += 1
            state = group.get("state")
            if isinstance(state, str):
                serving = state == "serving"
            elif state is not None:
                return bad
            else:
                down, ok_d = _parse_flag(group, "down")
                drained, ok_r = _parse_flag(group, "drained")
                if not (ok_d and ok_r):
                    return bad
                serving = not down and not drained
            serving_groups += int(serving)
            n, ok = _parse_nonneg_field(group, "inflight")
            if not ok:
                return bad
            if n is not None:
                group_inflight += n
                saw_group_inflight = True

    total_inflight = None
    if has_total:
        total = data["total"]
        if not isinstance(total, dict):
            return bad
        total_inflight, ok = _parse_nonneg_field(total, "inflight")
        if not ok:
            return bad

    queued = box_inflight = 0
    holding = down_draining = saw_box_inflight = False
    cluster_state = healthy_boxes = total_boxes = None
    if has_cluster:
        cluster = data["cluster"]
        if not isinstance(cluster, dict):
            return bad
        cluster_state = cluster.get("state")
        if cluster_state is not None and not isinstance(cluster_state, str):
            return bad
        admission = cluster.get("admission")
        if admission is not None:
            if not isinstance(admission, dict):
                return bad
            h, ok_h = _parse_flag(admission, "holding")
            d, ok_d = _parse_flag(admission, "down_draining")
            if not (ok_h and ok_d):
                return bad
            holding, down_draining = bool(h), bool(d)
            for key in ("waiters", "recovery_waiters"):
                n, ok = _parse_nonneg_field(admission, key)
                if not ok:
                    return bad
                queued += n or 0
        boxes = cluster.get("boxes")
        if boxes is not None:
            if not isinstance(boxes, dict):
                return bad
            total_boxes = len(boxes)
            healthy_boxes = 0
            for box in boxes.values():
                if not isinstance(box, dict):
                    return bad
                quar, ok_q = _parse_flag(box, "quarantined")
                poll, ok_p = _parse_flag(box, "poll_ok")
                adm, ok_a = _parse_flag(box, "admitting")
                if not (ok_q and ok_p and ok_a):
                    return bad
                if quar is not True and poll is not False and adm is not False:
                    healthy_boxes += 1
                n, ok = _parse_nonneg_field(box, "in_flight")
                if not ok:
                    return bad
                if n is not None:
                    box_inflight += n
                    saw_box_inflight = True

    if total_inflight is not None:
        inflight = total_inflight
    elif saw_group_inflight:
        inflight = group_inflight
    elif saw_box_inflight:
        inflight = box_inflight
    else:
        inflight = 0

    return {
        "inflight": inflight,
        "queued": queued,
        "serving_groups": serving_groups,
        "total_groups": total_groups,
        "holding": holding,
        "down_draining": down_draining,
        "cluster_state": cluster_state,
        "healthy_boxes": healthy_boxes,
        "total_boxes": total_boxes,
    }, ""


def fetch_probe_once(url, timeout=PROBE_TIMEOUT, *, expect_stats=False):
    """Fetch `url` once without proxies, returning `(up, reason, stats, stats_note)`."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            body = response.read(STATS_MAX_BYTES)
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}", None, ""
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return False, failure_reason(exc, timeout=timeout), None, ""
    stats, stats_note = parse_router_stats(body, expect_stats=expect_stats)
    return True, "", stats, stats_note


def fetch_probe(url, timeout=PROBE_TIMEOUT, *, expect_stats=False):
    """`(up, why not, stats, stats_note)` bounded by `timeout` seconds, name lookup included."""
    answer = []
    thread = threading.Thread(
        target=lambda: answer.append(fetch_probe_once(url, timeout=timeout, expect_stats=expect_stats)),
        daemon=True,
    )
    thread.start()
    thread.join(timeout)
    return answer[0] if answer else (False, f"timed out after {timeout:g}s", None, "")


def probe_once(url, timeout=PROBE_TIMEOUT):
    return fetch_probe_once(url, timeout=timeout)[:2]


def probe(url, timeout=PROBE_TIMEOUT):
    """(up, why not): up when the URL answers 2xx within `timeout` seconds, name lookup included.

    The lookup has no timeout of its own, so the request runs in a thread that is given up on at the deadline.
    Proxy settings are ignored."""
    return fetch_probe(url, timeout=timeout)[:2]


def probe_stats_all(cfg, *, include_stats_url=True):
    """`{seat: (up, reason, stats, stats_note)}`, asking each distinct `(URL, timeout, expect_stats)` once, together."""
    seat_specs = {}
    distinct = set()
    for name in seat_names(cfg):
        entry = cfg["seats"][name]
        timeout = probe_timeout(cfg, name)
        probe_url = entry.get("probe")
        stats_url = entry.get("stats_url") if include_stats_url else None
        p_spec = (probe_url, timeout, is_router_stats_url(probe_url) or probe_url == stats_url) if probe_url else None
        s_spec = (stats_url, timeout, True) if stats_url else None
        seat_specs[name] = (p_spec, s_spec)
        if p_spec:
            distinct.add(p_spec)
        if s_spec:
            distinct.add(s_spec)
    ordered = sorted(distinct)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(ordered))) as executor:
        answers = dict(zip(
            ordered,
            executor.map(lambda spec: fetch_probe(spec[0], timeout=spec[1], expect_stats=spec[2]), ordered),
        ))
    out = {}
    for name, (p_spec, s_spec) in seat_specs.items():
        if p_spec and s_spec and p_spec == s_spec:
            out[name] = answers[p_spec]
        elif p_spec and s_spec:
            up, why, p_stats, p_note = answers[p_spec]
            s_up, s_why, s_stats, s_note = answers[s_spec]
            if not up:
                out[name] = (False, why, None, "")
            elif s_stats is not None:
                out[name] = (True, "", s_stats, s_note)
            elif p_stats is not None:
                out[name] = (True, "", p_stats, p_note or s_note)
            else:
                note = s_note or (f"stats unavailable: {s_why}" if not s_up else "")
                out[name] = (True, "", None, note)
        elif s_spec:
            out[name] = answers[s_spec]
        elif p_spec:
            out[name] = answers[p_spec]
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
    score = bonus + 100 * free / size if up and free else None
    if stats is not None and up:
        total_groups = stats["total_groups"]
        serving_groups = stats["serving_groups"]
        inflight = stats["inflight"]
        queued = stats["queued"]
        if total_groups > 0 and serving_groups == 0:
            up = False
            score = None
            reasons.append("no serving groups")
        elif stats["total_boxes"] and stats["healthy_boxes"] == 0 and total_groups == 0:
            up = False
            score = None
            reasons.append("no healthy boxes")
        elif stats["down_draining"]:
            score = None
            reasons.append("cluster draining")
        elif stats["holding"]:
            score = None
            reasons.append("cluster holding")
        else:
            if total_groups > 0 and serving_groups < total_groups:
                reasons.append(f"{serving_groups}/{total_groups} groups serving")
            cluster_load = inflight + queued
            effective_used = max(taken, cluster_load)
            effective_free = max(0, size - effective_used)
            if not effective_free:
                score = None
                if free:
                    reasons.append(f"cluster busy ({cluster_load}/{size})")
            else:
                health_factor = serving_groups / total_groups if total_groups > 0 else 1.0
                queue_penalty = 1.0 / (1.0 + queued) if queued > 0 else 1.0
                effective_bonus = bonus if queued == 0 else 0.0
                score = (effective_bonus + 100.0) * (effective_free / size) * health_factor * queue_penalty
                load_parts = []
                if inflight:
                    load_parts.append(f"inflight {inflight}")
                if queued:
                    load_parts.append(f"queued {queued}")
                if load_parts:
                    reasons.append(", ".join(load_parts))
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
    prefer = thebees_config.prefer_for(cfg, args.role, getattr(args, "lens_label", None))
    seat = thebees_config.choose_local(cfg, args.role, scores_of(rows), args.model, needs_tools=needs_tools, prefer=prefer)
    if not seat:
        if needs_tools and thebees_config.choose_local(cfg, args.role, scores_of(rows), args.model, prefer=prefer):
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
