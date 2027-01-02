"""Seat and model config for `thebees spawn` and `thebees worker`.

Reads $THEBEES_CONFIG, else ~/.config/thebees/config.yaml (falling back to ~/.config/swarm/config.yaml
or ~/.config/messagebus/swarm.yaml if present). Without a file, built-in default seats apply.
"""
import ipaddress
import json
import math
import os
import re
import shlex
import urllib.parse

import yaml

from thebees import blocks, build_cache, isolate, lenses, rates, ratings, store

MAX_PROBE_TIMEOUT = 30.0
DEFAULT_WORKER_IDLE_HOURS = 8

DEFAULT_CLAUDE_FLAGS = (
    "--permission-mode acceptEdits --allowedTools Edit Write Read Glob Grep "
    "Bash(git:*) Bash(gh:*) Bash(thebees:*) Bash(python:*) Bash(pytest:*) Bash(ls:*) "
    "Bash(cat:*) Bash(mkdir:*)"
)
KINDS = ("claude", "codex", "omp", "agy", "cmd")
LOCAL_KINDS = ("omp", "codex", "claude", "cmd")
METERS = ("claude", "codex", "agy")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
HOURS_RE = re.compile(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})")
DEFAULT_SEATS = {
    "claude": {"kind": "claude", "launcher": ["claude"]},
    "codex": {"kind": "codex"},
    "omp": {"kind": "omp"},
    "agy": {"kind": "agy", "command": ["agy"]},
    "cmd": {"kind": "cmd"},
}


def _path_present(path):
    """True if `path` exists OR cannot be statted (e.g. PermissionError), so errors surface instead of falling back."""
    try:
        os.stat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def config_path():
    if os.environ.get("THEBEES_CONFIG"):
        return os.environ["THEBEES_CONFIG"]
    primary = os.path.expanduser("~/.config/thebees/config.yaml")
    if _path_present(primary):
        return primary
    for legacy in ("~/.config/swarm/config.yaml", "~/.config/messagebus/swarm.yaml"):
        candidate = os.path.expanduser(legacy)
        if _path_present(candidate):
            return candidate
    return primary


def read_file(path):
    try:
        with open(path) as f:
            raw = yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise SystemExit(f"thebees config: cannot read {path}: {exc}")
    except (yaml.YAMLError, ValueError) as exc:
        raise SystemExit(f"thebees config: cannot parse {path}: {' '.join(str(exc).split())}")
    if not isinstance(raw, dict):
        raise SystemExit(f"thebees config: {path} must be a mapping, got {type(raw).__name__}")
    return raw


def _redact_url_userinfo(url):
    return re.sub(r"^(\s*[A-Za-z][A-Za-z0-9+.-]*://)[^/?#]*@", r"\1***@", url)


def check_seat_url(name, entry, key):
    url = entry.get(key)
    if url is None:
        return
    if not isinstance(url, str):
        raise SystemExit(f"thebees config: seats.{name}.{key} must be an http or https URL, got {type(url).__name__}")
    try:
        text, _ = isolate.parse_endpoint(url)
    except ValueError as exc:
        raise SystemExit(
            f"thebees config: seats.{name}.{key} {_redact_url_userinfo(url)!r} is refused: {exc}"
        ) from None
    entry[key] = text


def check_seat(name, entry):
    if entry.get("kind") not in KINDS:
        raise SystemExit(f"thebees config: seat '{name}' has kind {entry.get('kind')!r}; use one of {KINDS}")
    for flag in ("tools", "writes"):
        if flag in entry and not isinstance(entry[flag], bool):
            raise SystemExit(f"thebees config: seats.{name}.{flag} must be true or false, got {entry[flag]!r}")
    check_meter(name, entry)
    launcher = entry.get("launcher")
    if launcher is not None and not (isinstance(launcher, list) and launcher and all(isinstance(a, str) for a in launcher)):
        raise SystemExit(f"thebees config: seats.{name}.launcher must be a non-empty list of strings, got {launcher!r}")
    if launcher is not None:
        isolate.refuse_terminator(launcher, f"thebees config: seats.{name}.launcher")
    command = entry.get("command")
    if entry["kind"] == "agy" and command is not None:
        if not (isinstance(command, list) and command and all(isinstance(word, str) for word in command)):
            raise SystemExit(f"thebees config: seats.{name}.command must be a non-empty list of strings")
        isolate.refuse_terminator(command, f"thebees config: seats.{name}.command")
    if not is_local(entry):
        for key in ("probe_timeout", "stats_url", "stats_key_command"):
            if key in entry:
                raise SystemExit(f"thebees config: seats.{name}.{key} is only for a local seat (local: true)")
        return
    if entry["local"] is not True:
        raise SystemExit(f"thebees config: seats.{name}.local must be true or false, got {entry['local']!r}")
    if entry["kind"] not in LOCAL_KINDS:
        raise SystemExit(f"thebees config: seats.{name} is a {entry['kind']} seat; local seats are one of {LOCAL_KINDS}")
    check_seat_url(name, entry, "probe")
    check_seat_url(name, entry, "stats_url")
    stats_key_cmd = entry.get("stats_key_command")
    if stats_key_cmd is not None:
        if not (isinstance(stats_key_cmd, list) and stats_key_cmd and all(isinstance(w, str) for w in stats_key_cmd)):
            raise SystemExit(
                f"thebees config: seats.{name}.stats_key_command must be a non-empty list of strings"
            )
        isolate.refuse_terminator(stats_key_cmd, f"thebees config: seats.{name}.stats_key_command")
    probe_timeout = entry.get("probe_timeout")
    if "probe_timeout" in entry and (
        probe_timeout is None or not is_finite(probe_timeout) or not 0 < probe_timeout <= MAX_PROBE_TIMEOUT
    ):
        raise SystemExit(
            f"thebees config: seats.{name}.probe_timeout must be a finite number above 0 and at most {MAX_PROBE_TIMEOUT:g}, got {probe_timeout!r}"
        )
    capacity = entry.get("capacity", 1)
    if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 1:
        raise SystemExit(f"thebees config: seats.{name}.capacity must be a whole number of at least 1, got {capacity!r}")


def is_finite(value):
    """A finite real number: not a bool, NaN, infinity or an integer too large for a float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def check_meter(name, entry):
    meter = entry.get("meter")
    if meter is not None and not valid_meter(meter):
        raise SystemExit(
            f"thebees config: seats.{name}.meter must be one of {METERS}, {{command: [...]}} or {{agy: POOL}}, got {meter!r}"
        )
    weight = entry.get("weight", 1)
    if not is_finite(weight) or weight <= 0:
        raise SystemExit(f"thebees config: seats.{name}.weight must be a finite number above 0, got {weight!r}")
    reserve = entry.get("reserve_pct")
    if reserve is not None and not (is_finite(reserve) and 0 <= reserve < 100):
        raise SystemExit(f"thebees config: seats.{name}.reserve_pct must be a number from 0 to below 100, got {reserve!r}")
    limit_reserves = entry.get("limit_reserve_pct")
    if limit_reserves is not None:
        if not isinstance(limit_reserves, dict):
            raise SystemExit(
                f"thebees config: seats.{name}.limit_reserve_pct must be a mapping of limit names to percents, got {limit_reserves!r}"
            )
        for lim, pct in limit_reserves.items():
            if not (isinstance(lim, str) and re.fullmatch(r"[A-Za-z0-9._-]+", lim)):
                raise SystemExit(
                    f"thebees config: seats.{name}.limit_reserve_pct key must be a name of letters, digits, dots, underscores and hyphens, got {lim!r}"
                )
            if pct is not None and not (is_finite(pct) and 0 <= pct < 100):
                raise SystemExit(
                    f"thebees config: seats.{name}.limit_reserve_pct.{lim} must be a number from 0 to below 100, got {pct!r}"
                )
    account = entry.get("account", "x")
    if not (isinstance(account, str) and re.fullmatch(r"[A-Za-z0-9._-]+", account)):
        raise SystemExit(f"thebees config: seats.{name}.account must be a name of letters, digits, dots, underscores and hyphens, got {account!r}")


def valid_meter(meter):
    if isinstance(meter, str):
        return meter in METERS
    if not isinstance(meter, dict) or len(meter) != 1:
        return False
    (key, value), = meter.items()
    if key == "command":
        return isinstance(value, list) and bool(value) and all(isinstance(part, str) for part in value)
    return key == "agy" and isinstance(value, str)


def parse_headroom(raw):
    """The `headroom:` section: usual daily pace, throttle floor, and live refresh cadence in minutes (0 disables)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SystemExit(f"thebees config: headroom must be a mapping, got {raw!r}")
    out = {}
    for key, low, high in (("daily_pct", 0, 100), ("floor_pct", 0, 100)):
        value = raw.get(key)
        if value is None:
            continue
        if not is_finite(value) or not low <= value <= high:
            raise SystemExit(f"thebees config: headroom.{key} must be a number from {low} to {high}, got {value!r}")
        out[key] = float(value)
    refresh = raw.get("refresh_minutes")
    if refresh is not None:
        if not is_finite(refresh) or refresh < 0:
            raise SystemExit(f"thebees config: headroom.refresh_minutes must be a finite number >= 0, got {refresh!r}")
        out["refresh_minutes"] = float(refresh)
    return out


DEFAULT_VENDOR_PENALTY = 5.0
DEFAULT_VERIFIER_VENDOR_PENALTY = 15.0
DEFAULT_PANEL_VENDOR_PENALTY = 15.0
KIND_VENDORS = {"claude": "anthropic", "codex": "openai", "agy": "google"}
MODEL_VENDORS = (
    ("claude-", "anthropic"),
    ("gpt-", "openai"),
    ("gemini-", "google"),
)
KNOWN_VENDORS = frozenset((*KIND_VENDORS.values(), *(name for _, name in MODEL_VENDORS), "local"))


def _prefer_item_matches_model(listed, item):
    return model_matches(item, listed)


def check_prefer(items, where, seats, models):
    if items is None:
        return []
    if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
        raise SystemExit(f"thebees config: {where} must be a list of seat or model names, got {items!r}")
    model_names = [m["model"] for m in models if isinstance(m, dict) and isinstance(m.get("model"), str)]
    stripped = [item.strip() for item in items]
    for item in stripped:
        if item not in seats and not any(_prefer_item_matches_model(listed, item) for listed in model_names):
            raise SystemExit(f"thebees config: {where} entry {item!r} does not match any configured seat or model")
    return list(dict.fromkeys(stripped))


def check_avoid(items, where, seats, models):
    if items is None:
        return []
    if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
        raise SystemExit(f"thebees config: {where} must be a list of vendor, seat or model names, got {items!r}")
    model_names = [m["model"] for m in models if isinstance(m, dict) and isinstance(m.get("model"), str)]
    stripped = [item.strip() for item in items]
    for item in stripped:
        if (
            item.lower() not in KNOWN_VENDORS
            and item not in seats
            and not any(_prefer_item_matches_model(listed, item) for listed in model_names)
        ):
            raise SystemExit(
                f"thebees config: {where} entry {item!r} does not match any known vendor, configured seat or model"
            )
    return list(dict.fromkeys(stripped))


def check_roles(roles, seats, models):
    for role, band in roles.items():
        if isinstance(band, dict) and "prefer" in band:
            band["prefer"] = check_prefer(band.get("prefer"), f"roles.{role}.prefer", seats, models)
        if isinstance(band, dict) and "avoid" in band:
            band["avoid"] = check_avoid(band.get("avoid"), f"roles.{role}.avoid", seats, models)


def parse_lenses(raw, seats, models):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SystemExit(f"thebees config: lenses must be a mapping, got {raw!r}")
    out = {}
    for name, entry in raw.items():
        if not isinstance(name, str) or not lenses.VALID_NAME_RE.fullmatch(name):
            raise SystemExit(f"thebees config: lenses key {name!r} must be a valid lens name")
        if entry is None:
            entry = {}
        if not isinstance(entry, dict):
            raise SystemExit(f"thebees config: lenses.{name} must be a mapping, got {entry!r}")
        unknown = set(entry.keys()) - {"prefer", "avoid"}
        if unknown:
            raise SystemExit(f"thebees config: lenses.{name} has unknown key(s) {sorted(unknown)!r}")
        out[name] = {
            "prefer": check_prefer(entry.get("prefer"), f"lenses.{name}.prefer", seats, models),
            "avoid": check_avoid(entry.get("avoid"), f"lenses.{name}.avoid", seats, models),
        }
    return out


def check_models(models, roles=None):
    known = roles if isinstance(roles, dict) else {}
    for i, entry in enumerate(models):
        if not isinstance(entry, dict):
            continue
        limit = entry.get("limit")
        if limit is not None and not (isinstance(limit, str) and re.fullmatch(r"[A-Za-z0-9._-]+", limit)):
            raise SystemExit(
                f"thebees config: models[{i}].limit must be a name of letters, digits, dots, underscores and hyphens, got {limit!r}"
            )
        entry_roles = entry.get("roles")
        if entry_roles is not None:
            if not isinstance(entry_roles, list) or not all(isinstance(r, str) for r in entry_roles):
                raise SystemExit(f"thebees config: models[{i}].roles must be a list of role names, got {entry_roles!r}")
            unknown = [r for r in entry_roles if r not in known]
            if unknown:
                raise SystemExit(f"thebees config: models[{i}].roles has unknown role(s) {unknown!r}; define them under roles:")
        scale = entry.get("cost_scale")
        if scale is not None and (not is_finite(scale) or not 0 <= scale <= 1e9):
            raise SystemExit(
                f"thebees config: models[{i}].cost_scale must be a finite number from 0 to 1e9, got {scale!r}"
            )


ENDPOINT_KINDS = ("claude", "codex")
HARNESS_KINDS = ("claude", "codex", "omp")
WRAPPERS = frozenset((
    "sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh", "fish", "env", "nohup", "caffeinate", "nice", "ionice", "time",
    "timeout", "stdbuf", "exec", "command", "setsid", "script", "xargs", "sudo", "doas", "unbuffer", "arch", "chroot",
))


def check_local_launcher(name, entry):
    """A local seat's optional launcher is one word naming the user's own wrapper script or binary, never a shell or a
    program that runs another command, whose arguments thebees could not check."""
    launcher = entry.get("launcher")
    if launcher is None:
        return
    word = launcher[0] if len(launcher) == 1 else ""
    if len(launcher) != 1 or not word or any(c.isspace() for c in word) or os.path.basename(word) in WRAPPERS:
        raise SystemExit(
            f"thebees config: seats.{name}.launcher on a local {entry['kind']} seat must be exactly one word with no spaces, "
            f"naming your own wrapper script or the {entry['kind']} binary, and not a shell or a wrapper such as env, nohup or sh; "
            f"got {launcher!r}. thebees sets the endpoint or profile itself: drop the launcher, or put the rest in your script"
        )


def check_endpoint(name, kind, entry):
    endpoint = entry.get("endpoint")
    if not isinstance(endpoint, str):
        raise SystemExit(
            f"thebees config: seats.{name} is a local {kind} seat, so it needs seats.{name}.endpoint, the http or https URL "
            f"of your server. Got {endpoint!r}"
        )
    try:
        text, host = isolate.parse_endpoint(endpoint)
    except ValueError as exc:
        raise SystemExit(f"thebees config: seats.{name}.endpoint {endpoint!r} is refused: {exc}") from None
    vendor = isolate.vendor_host(host)
    if vendor:
        raise SystemExit(
            f"thebees config: seats.{name}.endpoint {endpoint!r} is on {vendor}, a cloud vendor's host. "
            "A local seat must point at your own server"
        )
    entry["endpoint"] = text


def check_claude_flags(flags, read_files):
    try:
        isolate.refuse_terminator(flags, "the flags")
        isolate.split_settings(flags, read_files)
    except SystemExit as exc:
        raise SystemExit(f"thebees config: claude_flags: {exc}") from None
    return flags


def check_local_harness(name, entry, models):
    """A local claude, codex or omp seat says where its server is, and thebees points the harness there itself.

    claude and codex declare `endpoint`, which thebees hands the harness through flags and settings that outrank anything
    inherited, in an environment stripped of other providers (see isolate.py). omp declares `profile`, which thebees passes as --profile, and serves only models named
    <provider>/<model>. Nothing in a launcher can undo that."""
    kind = entry["kind"]
    check_local_launcher(name, entry)
    if kind in ENDPOINT_KINDS:
        check_endpoint(name, kind, entry)
        return
    profile = entry.get("profile")
    if not (isinstance(profile, str) and profile and not any(c.isspace() for c in profile)):
        raise SystemExit(
            f"thebees config: seats.{name} is a local omp seat, so it needs seats.{name}.profile, the name of an omp profile whose "
            f"providers are all local; thebees passes it as --profile. Got {profile!r}"
        )
    served = [m["model"] for m in models if name in (m.get("seats") or [])]
    if not served:
        raise SystemExit(f"thebees config: seats.{name} is a local omp seat, so it must serve at least one model, named <provider>/<model>")
    for model in served:
        problem = isolate.omp_model_problem(str(model))
        if problem:
            raise SystemExit(f"thebees config: seats.{name} is a local omp seat, and its model {model!r} {problem}")


def check_local_keys(seats, models):
    for name, entry in seats.items():
        local_harness = is_local(entry) and entry["kind"] in HARNESS_KINDS
        for key, kinds in (("endpoint", ("claude", "codex")), ("profile", ("omp",))):
            if key in entry and not (local_harness and entry["kind"] in kinds):
                raise SystemExit(
                    f"thebees config: seats.{name}.{key} is only for a local {' or '.join(kinds)} seat (local: true)"
                )
        if local_harness:
            check_local_harness(name, entry, models)


def check_pools(seats):
    sizes = {}
    for name, entry in seats.items():
        if not is_local(entry):
            continue
        pool_name, size = entry.get("pool", name), entry.get("capacity", 1)
        if sizes.setdefault(pool_name, size) != size:
            raise SystemExit(f"thebees config: seats in pool {pool_name} disagree on capacity ({sizes[pool_name]} and {size})")


def minutes_of(text, key):
    match = HOURS_RE.fullmatch(text.strip()) if isinstance(text, str) else None
    if not match:
        raise SystemExit(f"thebees config: {key} entry {text!r} must look like '18:00-09:00'")
    start_h, start_m, end_h, end_m = map(int, match.groups())
    if max(start_h, end_h) > 23 or max(start_m, end_m) > 59 or (start_h, start_m) == (end_h, end_m):
        raise SystemExit(f"thebees config: {key} entry {text!r} needs real times and different start and end")
    return start_h * 60 + start_m, end_h * 60 + end_m


def parse_local(raw):
    """The `local:` section: which roles may use local seats by default, and when."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise SystemExit(f"thebees config: local must be a mapping, got {raw!r}")
    roles, hours, days, below, bonus = (raw.get(k) for k in ("roles", "hours", "days", "below", "bonus"))
    for key, value in (("roles", roles), ("hours", hours), ("days", days)):
        if value is not None and not isinstance(value, list):
            raise SystemExit(f"thebees config: local.{key} must be a list, got {value!r}")
    if below is not None and (isinstance(below, bool) or not isinstance(below, (int, float))):
        raise SystemExit(f"thebees config: local.below must be a number, got {below!r}")
    if bonus is not None and (not is_finite(bonus) or bonus < 0):
        raise SystemExit(f"thebees config: local.bonus must be a finite number of at least 0, got {bonus!r}")
    unknown = [d for d in days or [] if not isinstance(d, str) or d.lower() not in DAYS]
    if unknown:
        raise SystemExit(f"thebees config: local.days has {unknown!r}; use {', '.join(DAYS)}")
    return {
        "roles": [str(role) for role in roles or []],
        "hours": [minutes_of(text, "local.hours") for text in hours or []],
        "days": frozenset(DAYS.index(d.lower()) for d in days or []),
        "below": None if below is None else float(below),
        "bonus": 0.0 if bonus is None else float(bonus),
    }


_ALLOWED_TOOLS_FLAGS = ("--allowedTools", "--allowed-tools")


def _scan_allowed_tools(text, depth=0):
    """Return `(top_level_parts, end_depth)` scanning `text` while carrying open-paren `depth` across tokens."""
    parts, buf = [], []
    in_nested = depth > 0
    for ch in text:
        if ch == "(":
            depth += 1
            if not in_nested:
                buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            if in_nested:
                if depth == 0:
                    in_nested = False
            else:
                buf.append(ch)
        elif depth == 0 and (ch == "," or ch.isspace()):
            if buf:
                parts.append("".join(buf))
                buf = []
        else:
            if not in_nested:
                buf.append(ch)
    if buf and depth == 0:
        parts.append("".join(buf))
    return parts, depth


def _allowed_tools_eq_prefix(arg):
    for flag in _ALLOWED_TOOLS_FLAGS:
        prefix = f"{flag}="
        if arg.startswith(prefix):
            return prefix
    return None


def _has_allowed_tool(flags, target):
    i = 0
    while i < len(flags):
        arg = flags[i]
        prefix = _allowed_tools_eq_prefix(arg)
        if prefix:
            parts, _ = _scan_allowed_tools(arg[len(prefix):], 0)
            if target in parts:
                return True
            i += 1
            continue
        if arg in _ALLOWED_TOOLS_FLAGS:
            j = i + 1
            depth = 0
            while j < len(flags) and not (depth == 0 and flags[j].startswith("-")):
                parts, depth = _scan_allowed_tools(flags[j], depth)
                if target in parts:
                    return True
                j += 1
            i = j
            continue
        i += 1
    return False


def _append_allowed_tool(value, tool):
    sep = "," if "," in value else (" " if any(ch.isspace() for ch in value) else ",")
    return f"{value}{sep}{tool}"


def migrate_legacy_claude_flags(flags):
    """Add `Bash(thebees:*)` alongside legacy `Bash(swarm:*)` in `--allowedTools`/`--allowed-tools`."""
    if not _has_allowed_tool(flags, "Bash(swarm:*)") or _has_allowed_tool(flags, "Bash(thebees:*)"):
        return list(flags)
    out = []
    added = False
    i = 0
    while i < len(flags):
        arg = flags[i]
        prefix = _allowed_tools_eq_prefix(arg)
        if not added and prefix:
            val = arg[len(prefix):]
            parts, eq_depth = _scan_allowed_tools(val, 0)
            if eq_depth == 0 and "Bash(swarm:*)" in parts:
                out.append(f"{prefix}{_append_allowed_tool(val, 'Bash(thebees:*)')}")
                added = True
                i += 1
                continue
        if not added and arg in _ALLOWED_TOOLS_FLAGS:
            out.append(arg)
            j = i + 1
            saw_legacy = False
            depth = 0
            while j < len(flags) and not (depth == 0 and flags[j].startswith("-")):
                parts, depth = _scan_allowed_tools(flags[j], depth)
                if not added and "Bash(swarm:*)" in parts:
                    if depth == 0 and (len(parts) > 1 or "," in flags[j] or any(ch.isspace() for ch in flags[j])):
                        out.append(_append_allowed_tool(flags[j], "Bash(thebees:*)"))
                        added = True
                    else:
                        out.append(flags[j])
                        saw_legacy = True
                else:
                    out.append(flags[j])
                j += 1
            if saw_legacy and not added and depth == 0:
                out.append("Bash(thebees:*)")
                added = True
            i = j
            continue
        out.append(arg)
        i += 1
    return out


def load(path=None):
    raw = read_file(path or config_path())
    seats = dict(raw.get("seats") or DEFAULT_SEATS)
    seats.setdefault("cmd", DEFAULT_SEATS["cmd"])
    for name, entry in seats.items():
        check_seat(name, entry)
    check_pools(seats)
    roles = raw.get("roles") or {}
    if not isinstance(roles, dict):
        raise SystemExit(f"thebees config: roles must be a mapping, got {roles!r}")
    models = raw.get("models") or []
    check_models(models, roles)
    check_roles(roles, seats, models)
    check_local_keys(seats, models)
    lenses_cfg = parse_lenses(raw.get("lenses"), seats, models)
    return {
        "seats": seats,
        "stall_minutes": stall_minutes(raw),
        "alert_command": alert_command(raw),
        "picker": raw.get("picker"),
        "models": models,
        "roles": roles,
        "lenses": lenses_cfg,
        "local": parse_local(raw.get("local")),
        "build_cache": build_cache.parse_config(raw.get("build_cache")),
        "headroom": parse_headroom({} if "headroom" in raw and raw["headroom"] is None else raw.get("headroom")),
        "queens": parse_queens(raw.get("queens")),
        "rates": rates.parse(raw.get("rates") or {}),
        "ratings_key_command": key_command(raw.get("ratings_key_command")),
        "unknown_score": setting(raw, "unknown_score", 0),
        "spread_penalty": setting(raw, "spread_penalty", 10, minimum=0),
        "vendor_penalty": setting(raw, "vendor_penalty", DEFAULT_VENDOR_PENALTY, minimum=0),
        "verifier_vendor_penalty": setting(raw, "verifier_vendor_penalty", DEFAULT_VERIFIER_VENDOR_PENALTY, minimum=0),
        "panel_vendor_penalty": setting(raw, "panel_vendor_penalty", DEFAULT_PANEL_VENDOR_PENALTY, minimum=0),
        "pareto_weight": setting(raw, "pareto_weight", 30, minimum=0),
        "pareto_margin": setting(raw, "pareto_margin", 5, minimum=0),
        "cold_minutes": setting(raw, "cold_minutes", 60, minimum=0),
        "cold_context_tokens": setting(raw, "cold_context_tokens", 150_000, minimum=0),
        "compact_tokens": setting(raw, "compact_tokens", 400_000, minimum=0),
        "idle_compact_tokens": setting(raw, "idle_compact_tokens", 120_000, minimum=0),
        "idle_compact_seconds": setting(raw, "idle_compact_seconds", 3600, minimum=0),
        "coalesce_seconds": setting(raw, "coalesce_seconds", 3, minimum=0),
        "worker_idle_hours": setting(raw, "worker_idle_hours", DEFAULT_WORKER_IDLE_HOURS, minimum=0),
        "failover": bool_setting(raw, "failover", False),
        "claude_flags": migrate_legacy_claude_flags(
            check_claude_flags(shlex.split(raw.get("claude_flags") or DEFAULT_CLAUDE_FLAGS), has_local_claude(seats))
        ),
    }


def stall_minutes(raw=None):
    if raw is not None:
        return validate_stall_minutes(raw)
    try:
        return validate_stall_minutes(read_file(config_path()))
    except (OverflowError, SystemExit):
        return store.DEFAULT_STALL_MINUTES


def validate_stall_minutes(raw):
    value = raw.get("stall_minutes", store.DEFAULT_STALL_MINUTES)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise SystemExit("thebees config: stall_minutes must be a finite non-negative number")
    return value


def alert_command(raw):
    value = raw.get("alert_command")
    if value is not None and not (isinstance(value, list) and value and all(isinstance(word, str) for word in value)):
        raise SystemExit("thebees config: alert_command must be a nonempty list of command arguments")
    return value


def bool_setting(raw, key, default=False):
    """A boolean top-level setting (YAML true/false only)."""
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise SystemExit(f"thebees config: {key} must be true or false, got {value!r}")
    return value


def setting(raw, key, default, *, minimum=None):
    """A numeric top-level setting: a finite number, and at least `minimum` when one is given."""
    value = raw.get(key, default)
    if not is_finite(value) or (minimum is not None and value < minimum):
        need = "a finite number" + ("" if minimum is None else f" of at least {minimum}")
        raise SystemExit(f"thebees config: {key} must be {need}, got {value!r}")
    return float(value)


def has_local_claude(seats):
    return any(is_local(entry) and entry["kind"] == "claude" for entry in seats.values())


def is_local(seat_cfg):
    return "local" in seat_cfg and seat_cfg["local"] is not False


def key_command(value):
    if value is not None and not (isinstance(value, list) and value and all(isinstance(word, str) for word in value)):
        raise SystemExit("thebees config: ratings_key_command must be a list of words, such as [my-secret-tool, get, some-key]")
    return value


QUEENS_KEYS = frozenset({"url", "id", "cert", "key", "ca", "state", "token_command"})


def _is_loopback_host(host: str) -> bool:
    norm = host.strip().lower().strip("[]").rstrip(".")
    if norm == "localhost":
        return True
    try:
        return ipaddress.ip_address(norm).is_loopback
    except ValueError:
        return False


def validate_queens_url(url: str) -> str:
    """Validate a Queens hub URL: https://, loopback http://, or discord://<channel_id>."""
    if not isinstance(url, str):
        raise ValueError(f"hub URL must be a string, got {url!r}")
    if url.startswith("discord://"):
        from thebees.queens_discord import parse_discord_url
        return parse_discord_url(url)["url"]
    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid hub URL {url!r}: {exc}") from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"hub URL must be https://, loopback http://, or discord://<channel_id>, got {url!r}")
    if parsed.scheme == "http" and not _is_loopback_host(parsed.hostname):
        raise ValueError(f"hub URL must use https:// (http:// is allowed only for loopback hosts), got {url!r}")
    return url.rstrip("/")


def parse_queens(raw):
    """Optional `queens:` coordinator-mesh client settings."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SystemExit(f"thebees config: queens must be a mapping, got {raw!r}")
    unknown = sorted(str(k) for k in set(raw) - QUEENS_KEYS)
    if unknown:
        raise SystemExit(f"thebees config: queens has unknown key(s): {', '.join(unknown)}")
    out = {}
    url = raw.get("url")
    if url is not None:
        try:
            validate_queens_url(url)
        except ValueError as exc:
            raise SystemExit(f"thebees config: queens.url: {exc}") from exc
        out["url"] = url
    for key in ("id", "cert", "key", "ca", "state"):
        value = raw.get(key)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise SystemExit(f"thebees config: queens.{key} must be a non-empty string, got {value!r}")
            out[key] = value
    if "token_command" in raw and raw["token_command"] is not None:
        cmd = raw["token_command"]
        if not (isinstance(cmd, list) and cmd and all(isinstance(word, str) for word in cmd)):
            raise SystemExit("thebees config: queens.token_command must be a non-empty list of command arguments")
        out["token_command"] = cmd
    return out


def writes(seat_cfg):
    return seat_cfg.get("writes", seat_cfg["kind"] != "agy")


def has_tools(seat_cfg):
    """Whether a seat has filesystem/shell tools (explicit `tools`, else all seats except read-only `agy`)."""
    if "tools" in seat_cfg:
        return seat_cfg["tools"]
    return not (seat_cfg.get("kind") == "agy" and not writes(seat_cfg))


def is_readonly_role(cfg, role):
    """Whether `role` is read-only (band sets `writes: false`, or unconfigured `verifier`/`verifier-lite`)."""
    if not role:
        return False
    band = ((cfg or {}).get("roles") or {}).get(role)
    if isinstance(band, dict):
        return band.get("writes", True) is False
    return band is None and role in ("verifier", "verifier-lite")


METERED, OVERPACE, FAILED, OVERDUE, OVERDUE_THROTTLED = range(5)
LIVE_TIERS = (METERED, OVERPACE)
RESERVED = object()  # the rank of a seat at its reserve: never a candidate, not even as the last one left


SCORE_WORDS = ("throttled", "reserved", "failed")


def valid_score(value):
    """What a score may be: a finite number that is not a boolean, "throttled", "reserved", "failed" or null."""
    if value is None or (isinstance(value, str) and value in SCORE_WORDS):
        return True
    return is_finite(value)


def clean_scores(scores, warn):
    """`scores` with every invalid one made "failed", telling `warn` once for each, by seat."""
    out = {}
    for name, value in scores.items():
        if not valid_score(value):
            warn(f"thebees: seat {name} scored {str(value)[:40]!r}, which is not a number, null, \"throttled\", \"reserved\" or \"failed\"; counting it as failed\n")
            value = "failed"
        out[name] = value
    return out


def seat_rank(cfg, scores, name):
    """(tier, score) of a seat, None when it is throttled or RESERVED at its reserve.

    Seats with non-negative headroom (`score >= 0`, on/ahead of pace) rank in METERED; seats burning over pace
    (`score < 0`) rank in OVERPACE so vendor-diversity or cost docks never pull an over-pace seat ahead of a
    healthy one. A seat with no score competes at unknown_score. A failed meter is FAILED, behind OVERPACE."""
    value = scores.get(name)
    if not valid_score(value):
        return FAILED, cfg["unknown_score"]
    if value == "throttled":
        return None
    if value == "reserved":
        return RESERVED
    if value == "failed":
        return FAILED, cfg["unknown_score"]
    score = cfg["unknown_score"] if value is None else float(value)
    return (OVERPACE if score < 0 else METERED), score


def pool(cfg, name):
    """The quota pool a seat draws from. Seats sharing one subscription name the same pool."""
    return (cfg["seats"].get(name) or {}).get("pool") or name


def block_keys(cfg, name, model=None):
    if is_local(seat(cfg, name)):
        return ()
    return blocks.Key("seat", name), blocks.Key("pool", pool(cfg, name)), blocks.Key("plan", name, model or "")


def block_inventory(cfg, name):
    keys = block_keys(cfg, name)
    return (*keys[:2], *blocks.plan_keys(name)) if keys else ()


def applicable_marks(cfg, seat_name, model, marks):
    if not any(key.scope == "plan" for key, _ in marks):
        return marks
    actual = resolve_model(cfg, seat_name, model) or ""
    return [(key, mark) for key, mark in marks if key.scope != "plan" or key.partition == actual]


def eligible(cfg, band, name, *, marks=(), needs_tools=False):
    """The config of cloud seat `name` when it may take a role with this band, else None: it exists, is not local, is
    not read only for a role that writes, and has tools when `needs_tools` is set. A pick also checks its applicable block marks."""
    seat_cfg = cfg["seats"].get(name)
    if not seat_cfg or is_local(seat_cfg) or (band.get("writes", True) and not writes(seat_cfg)):
        return None
    if needs_tools and not has_tools(seat_cfg):
        return None
    return None if any(not mark.overdue() for _, mark in marks) else seat_cfg


def model_rank(cfg, scores, name, limit=None):
    """The rank of a model on seat `name`, using `seat:limit` when the model names one and it is tighter."""
    rank = seat_rank(cfg, scores, name)
    key = f"{name}:{limit.lower()}" if limit else None
    if scores.get(key) is None:
        return rank
    limit_rank = seat_rank(cfg, scores, key)
    if RESERVED in (rank, limit_rank):
        return RESERVED
    if None in (rank, limit_rank):
        return None
    tier, base = rank
    limit_tier, limit_score = limit_rank
    if tier == FAILED:
        return rank
    if limit_tier == FAILED:
        return FAILED, base
    score = min(base, limit_score)
    return (OVERPACE if score < 0 else METERED), score


def limit_for_model(cfg, name, entry, override):
    if not override or model_matches(entry["model"], override):
        return entry.get("limit")
    return next((other.get("limit") for other in cfg["models"]
                 if name in other["seats"] and model_matches(other["model"], override)), None)


def vendor(cfg, seat_name, model=None):
    """Vendor of a candidate or member: 'local' for local seats, from the model name, else the seat kind's."""
    seat_cfg = (cfg.get("seats") or {}).get(seat_name) or {}
    if is_local(seat_cfg):
        return "local"
    base = (model or "").strip().lower().rsplit("/", 1)[-1]
    for prefix, name in MODEL_VENDORS:
        if base.startswith(prefix):
            return name
    kind = seat_cfg.get("kind")
    return KIND_VENDORS.get(kind, kind) or seat_name or None


def role_allowed(entry, role):
    """Whether model `entry` may be picked for `role` (no restriction when `roles` is omitted)."""
    allowed = entry.get("roles")
    return allowed is None or role is None or role in allowed


def prefer_for(cfg, role=None, lens=None):
    """Ordered seat/model preferences for `(role, lens)`: lens-specific entries first, then role entries."""
    lens_items = ()
    if lens:
        lenses_cfg = (cfg or {}).get("lenses") or {}
        lens_entry = lenses_cfg.get(lens)
        if lens_entry is None and ":" in lens:
            lens_entry = lenses_cfg.get(lens.split(":", 1)[1])
        lens_items = (lens_entry or {}).get("prefer") or ()
    band = ((cfg or {}).get("roles") or {}).get(role) if role else None
    role_items = (band.get("prefer") or ()) if isinstance(band, dict) else ()
    return list(dict.fromkeys((*lens_items, *role_items)))


def avoid_for(cfg, role=None, lens=None):
    """Vendors/seats/models to avoid for `(role, lens)` unless no other candidate is eligible."""
    builtin_items = ()
    lens_items = ()
    if lens:
        bare = lens.split(":", 1)[1] if ":" in lens else lens
        meta = lenses.BUILTIN_LENSES.get(lens) or lenses.BUILTIN_LENSES.get(bare)
        if meta:
            builtin_items = meta.avoid_vendors
        lenses_cfg = (cfg or {}).get("lenses") or {}
        lens_entry = lenses_cfg.get(lens)
        if lens_entry is None and ":" in lens:
            lens_entry = lenses_cfg.get(bare)
        lens_items = (lens_entry or {}).get("avoid") or ()
    band = ((cfg or {}).get("roles") or {}).get(role) if role else None
    role_items = (band.get("avoid") or ()) if isinstance(band, dict) else ()
    return list(dict.fromkeys((*builtin_items, *lens_items, *role_items)))


def is_avoided(cfg, avoid, seat_name, model_name):
    """Whether `(seat_name, model_name)` matches any vendor, seat, or model entry in `avoid`."""
    if not avoid:
        return False
    cand_vendor = (vendor(cfg, seat_name, model_name) or "").lower()
    seats = (cfg or {}).get("seats") or {}
    for item in avoid:
        if item in seats:
            if seat_name == item:
                return True
        elif cand_vendor and item.lower() == cand_vendor:
            return True
        elif seat_name == item or _prefer_item_matches_model(model_name, item):
            return True
    return False


def prefer_rank(prefer, seat_name, model_name, seats=None):
    """Lowest matching index in `prefer` (by seat name or model match), else `len(prefer)` (0 when empty)."""
    if not prefer:
        return 0
    seat_names = seats or ()
    for idx, item in enumerate(prefer):
        if item in seat_names:
            if seat_name == item:
                return idx
        elif seat_name == item or _prefer_item_matches_model(model_name, item):
            return idx
    return len(prefer)


def prefer_matches_explicit_model(cfg, prefer, model_name):
    """Whether `prefer` explicitly names `model_name` (not purely via a seat name)."""
    if not prefer:
        return False
    seats = (cfg or {}).get("seats") or {}
    return any(item not in seats and _prefer_item_matches_model(model_name, item) for item in prefer)


def prefer_local_seats(cfg, prefer, role=None):
    """Configured local seat names matched by `prefer` (by seat name or role-allowed served model)."""
    if not prefer:
        return set()
    seats = (cfg or {}).get("seats") or {}
    matched = {item for item in prefer if item in seats and is_local(seats[item])}
    for entry in (cfg or {}).get("models") or ():
        if not isinstance(entry, dict) or not isinstance(entry.get("model"), str):
            continue
        if not role_allowed(entry, role):
            continue
        if prefer_matches_explicit_model(cfg, prefer, entry["model"]):
            for name in entry.get("seats") or ():
                if name in seats and is_local(seats[name]):
                    matched.add(name)
    return matched


def is_writer_member(cfg, member):
    """Whether a room member is a writing worker (excludes coordinator and read-only roles or seats)."""
    role = member.get("role")
    if role == "coordinator" or is_readonly_role(cfg, role):
        return False
    seat_cfg = ((cfg or {}).get("seats") or {}).get(member.get("harness"))
    if seat_cfg and not writes(seat_cfg):
        return False
    return True


def _pool_dock(cfg, seat_name, entry, penalty, load, is_local_seat):
    if not penalty or not entry:
        return 0.0
    if isinstance(entry, dict):
        total = sum(entry.values())
        cand_pool = pool(cfg, seat_name)
        same_pool = 0 if is_local_seat else min(entry.get(cand_pool, 0), (load or {}).get(cand_pool, 0))
        other_pool = total - same_pool
        spread = 0.0 if is_local_seat else cfg.get("spread_penalty", 0)
        return float(penalty) * other_pool + max(0.0, float(penalty) - float(spread)) * same_pool
    return float(penalty) * entry


def vendor_dock(cfg, seat_name, model, band, *, load=None, vendor_load=None, track_vendors=None, panel_vendors=None, is_local_seat=False):
    """Headroom points docked for vendor diversity (never moves a candidate across tiers).

    Read-only roles dock candidates whose vendor wrote on the track by `verifier_vendor_penalty`, plus peer
    verifiers in `panel_vendors` by `panel_vendor_penalty` without double-docking `spread_penalty` in the same pool.
    Writing roles dock candidates by `vendor_penalty` per live working member of the same vendor,
    without double-docking members already docked by `spread_penalty` in the same pool."""
    cand_vendor = vendor(cfg, seat_name, model)
    if not cand_vendor:
        return 0.0
    if not band.get("writes", True):
        dock = 0.0
        writer_penalty = cfg.get("verifier_vendor_penalty", DEFAULT_VERIFIER_VENDOR_PENALTY)
        if writer_penalty and track_vendors and cand_vendor in track_vendors:
            dock += float(writer_penalty)
        if panel_vendors:
            panel_penalty = cfg.get("panel_vendor_penalty", DEFAULT_PANEL_VENDOR_PENALTY)
            dock += _pool_dock(cfg, seat_name, panel_vendors.get(cand_vendor), panel_penalty, load, is_local_seat)
        return dock
    penalty = cfg.get("vendor_penalty", DEFAULT_VENDOR_PENALTY)
    if not penalty or not vendor_load:
        return 0.0
    return _pool_dock(cfg, seat_name, vendor_load.get(cand_vendor), penalty, load, is_local_seat)


def candidates(cfg, band, scores, load=None, *, marked=None, model_override=None, role=None, needs_tools=False, prefer=None):
    """(headroom score, model index, seat name, model entry, tier) for every cloud seat serving a model in the band.

    `load` counts live members per pool; each one docks its pool by spread_penalty so parallel spawns spread
    across seats rather than piling onto whichever seat a cached quota reading favors.
    """
    load = load or {}
    marked = blocks_for(cfg) if marked is None else marked
    out = []
    for model in cfg["models"]:
        in_band = band["min"] <= model["index"] <= band["max"]
        if not in_band and not prefer_matches_explicit_model(cfg, prefer, model["model"]):
            continue
        if not model_override and not role_allowed(model, role):
            continue
        for name in model["seats"]:
            rank = model_rank(cfg, scores, name, limit_for_model(cfg, name, model, model_override))
            if rank is RESERVED:
                continue
            marks = applicable_marks(cfg, name, model_override or model["model"], marked.get(name, ()))
            if not eligible(cfg, band, name, marks=marks, needs_tools=needs_tools):
                continue
            if marks:
                tier, score = (OVERDUE_THROTTLED if rank is None else OVERDUE), 0
            elif rank is not None:
                tier, score = rank
            else:
                continue
            score -= cfg.get("spread_penalty", 0) * load.get(pool(cfg, name), 0)
            out.append((score, model["index"], name, model, tier))
    return out


def local_candidates(cfg, band, local_scores, model=None, *, role=None, needs_tools=False, prefer=None, prefer_only_seats=None):
    """Like `candidates` for local seats: the band minimum is waived and a seat's own free-slot score is used.

    `local_scores` holds a score per local seat that is up and has a free slot; others are not candidates.
    Seats in `prefer_only_seats` (admitted solely via `prefer`) only expose models matched by `prefer`."""
    effective_prefer = None if model else prefer
    out = []
    for entry in cfg["models"]:
        over_max = entry["index"] > band["max"] and not prefer_matches_explicit_model(cfg, effective_prefer, entry["model"])
        if over_max or (model and not model_matches(entry["model"], model)):
            continue
        if not model and not role_allowed(entry, role):
            continue
        for name in entry["seats"]:
            seat_cfg = cfg["seats"].get(name)
            score = local_scores.get(name)
            if not seat_cfg or not is_local(seat_cfg) or score is None:
                continue
            if prefer_only_seats and name in prefer_only_seats:
                if not effective_prefer or prefer_rank(effective_prefer, name, entry["model"], cfg["seats"]) >= len(effective_prefer):
                    continue
            if band.get("writes", True) and not writes(seat_cfg):
                continue
            if needs_tools and not has_tools(seat_cfg):
                continue
            out.append((score, entry["index"], name, entry, METERED))
    return out


def role_band(cfg, role):
    band = cfg["roles"].get(role)
    if not band:
        raise SystemExit(f"thebees config: no band for role '{role}'; add roles.{role}: {{min, max}}")
    if not (isinstance(band, dict) and all(is_finite(band.get(k)) for k in ("min", "max"))):
        raise SystemExit(f"thebees config: roles.{role} needs numeric min and max, got {band!r}")
    return band


PRICE_FLOOR = 0.001  # USD per task: below it a price is rounding, and a task that costs nothing is the cheapest


def rating_of(cfg, known, seat_name, entry):
    """The rating of a candidate, or None when it has no score or no cost per task. A cost of 0 is a real, cheapest cost."""
    try:
        model = resolve_model(cfg, seat_name, entry["model"])
    except SystemExit:
        model = entry["model"]
    rating = ratings.lookup(known, model, entry.get("effort"))
    if not rating or rating.task_usd is None:
        return None
    scale = entry.get("cost_scale")
    if scale is None:
        return rating
    scaled = rating.task_usd * float(scale)
    return ratings.Rating(rating.index, scaled) if math.isfinite(scaled) else None


def cost_dock(cfg, rating, rated):
    """Points lost for being off the Pareto line: `pareto_weight` per doubling over the cheapest candidate that is as capable.

    A score within `pareto_margin` counts as as capable, so a few points cannot justify several times the cost."""
    floor = round(rating.index) - cfg.get("pareto_margin", 0)
    cheapest = max(min((other.task_usd for other in rated if round(other.index) >= floor), default=rating.task_usd), PRICE_FLOOR)
    return cfg.get("pareto_weight", 0) * math.log2(max(rating.task_usd, PRICE_FLOOR) / cheapest)


def prefer_pareto(cfg, found):
    """Candidates with their headroom docked by how much dearer they are than an equal that could take the work now.

    An unrated candidate takes the largest dock, so that leaving a model out of the ratings cannot win it the pick. A seat
    whose meter failed cannot set the line: it is not known to be able to take the work. Each candidate gains a last
    element, its tie-breaker: the cheaper per task is greater."""
    known = ratings.load_or_warn() if len(found) > 1 else ratings.Ratings()
    by_candidate = [rating_of(cfg, known, c[2], c[3]) for c in found]
    rated = [rating for c, rating in zip(found, by_candidate) if rating and c[4] in LIVE_TIERS]
    if not rated:
        return [(*c, float("-inf")) for c in found]
    docks = [cost_dock(cfg, rating, rated) if rating else None for rating in by_candidate]
    worst = max((dock for dock, c in zip(docks, found) if dock is not None and c[4] in LIVE_TIERS), default=0.0)
    return [
        (score - (worst if dock is None else dock), index, name, model, tier, -rating.task_usd if rating else float("-inf"))
        for (score, index, name, model, tier), dock, rating in zip(found, docks, by_candidate)
    ]


def blocks_for(cfg):
    cache = {}
    result = {}
    for name in cfg["seats"]:
        marks = []
        for key in block_inventory(cfg, name):
            if key not in cache:
                cache[key] = blocks.read(key)
            if cache[key] is not None:
                marks.append((key, cache[key]))
        if marks:
            result[name] = marks
    return result


def best(found, prefer=None, seats=None):
    """The candidate in the best tier, then earliest in `prefer`, then with the most headroom, then the highest index, then the lowest cost per task."""
    _, _, name, model, _, _ = max(
        found,
        key=lambda c: (-c[4], -prefer_rank(prefer, c[2], c[3]["model"], seats), c[0], c[1], c[5]),
    )
    return {"harness": name, "model": model["model"], "effort": model.get("effort")}


def choose(cfg, role, scores, load=None, local_scores=None, local_below=None, local_model=None, *,
           model_override=None, vendor_load=None, track_vendors=None, panel_vendors=None, needs_tools=False,
           prefer=None, prefer_only_seats=None, avoid=None):
    """Pick by tier, optional `prefer` order, and headroom among models in the role's band, strongly preferring the Pareto line of cost per task.

    Cloud candidates are docked for cost. Local seats join undocked when `local_scores` is given, and with `local_below`
    only when no cloud seat with a score has undocked headroom above it (except local seats explicitly named in `prefer`).
    Vendor diversity docks apply to scores only and never move a candidate across tiers. Candidates matched by `avoid`
    are skipped whenever any non-avoided candidate is available."""
    band = role_band(cfg, role)
    marked = blocks_for(cfg)
    effective_prefer = None if model_override else prefer
    effective_avoid = None if model_override else avoid
    found = candidates(
        cfg, band, scores, load, marked=marked, model_override=model_override,
        role=role, needs_tools=needs_tools, prefer=effective_prefer,
    )
    viable = [candidate for candidate in found if candidate[4] != OVERDUE_THROTTLED]
    if not viable and len({candidate[2] for candidate in found}) == 1:
        viable = found
    docked = prefer_pareto(cfg, viable)
    if local_scores:
        below_ok = local_below is None or max((c[0] for c in viable if c[4] in LIVE_TIERS), default=local_below) <= local_below
        if below_ok:
            admitted_local = local_scores
            only_seats = prefer_only_seats
        else:
            pref_locals = prefer_local_seats(cfg, effective_prefer, role=role)
            admitted_local = {k: v for k, v in local_scores.items() if k in pref_locals}
            only_seats = set(admitted_local.keys())
        if admitted_local:
            docked += [
                (*c, 0.0)
                for c in local_candidates(
                    cfg, band, admitted_local, local_model, role=role,
                    needs_tools=needs_tools, prefer=effective_prefer, prefer_only_seats=only_seats,
                )
            ]
    if vendor_load or track_vendors or panel_vendors:
        docked = [
            (
                score - vendor_dock(
                    cfg, name, model_override or model["model"], band,
                    load=load, vendor_load=vendor_load, track_vendors=track_vendors,
                    panel_vendors=panel_vendors,
                    is_local_seat=is_local(cfg["seats"].get(name) or {}),
                ),
                index, name, model, tier, tie,
            )
            for score, index, name, model, tier, tie in docked
        ]
    if not docked:
        message = f"thebees config: no unthrottled seat serves a model with index {band['min']}-{band['max']}"
        if marked:
            blocked = {key: mark for marks in marked.values() for key, mark in marks}
            names = ", ".join(f"{key.description}: {mark.reason}" for key, mark in blocked.items())
            message += f". Blocked: {names}"
        raise SystemExit(message)
    if effective_avoid:
        preferred = [c for c in docked if not is_avoided(cfg, effective_avoid, c[2], c[3]["model"])]
        if preferred:
            docked = preferred
    return best(docked, prefer=effective_prefer, seats=cfg["seats"])


def choose_local(cfg, role, local_scores, model=None, *, needs_tools=False, prefer=None, avoid=None):
    """The best local seat for the role, or None when none is up with a free slot."""
    effective_prefer = None if model else prefer
    effective_avoid = None if model else avoid
    found = [
        (*c, 0.0)
        for c in local_candidates(cfg, role_band(cfg, role), local_scores, model, role=role, needs_tools=needs_tools, prefer=effective_prefer)
    ]
    if effective_avoid and found:
        preferred = [c for c in found if not is_avoided(cfg, effective_avoid, c[2], c[3]["model"])]
        if preferred:
            found = preferred
    return best(found, prefer=effective_prefer, seats=cfg["seats"]) if found else None


def codex_home():
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


def codex_catalog():
    """Visible model slugs from the catalog Codex refreshes itself."""
    path = os.path.join(codex_home(), "models_cache.json")
    try:
        with open(path) as f:
            models = [m for m in json.load(f)["models"] if isinstance(m, dict) and isinstance(m.get("slug"), str)]
        return [m["slug"] for m in models if m.get("visibility") != "hide"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(f"thebees config: cannot read the Codex model catalog {path}: {exc!r}; name a full model")


def version_pattern(model):
    return re.compile(r"(\d+(?:\.\d+)*)".join(re.escape(part) for part in model.split("*")))


def model_matches(listed, model):
    """Whether `model` is the config's `listed` model, or the version its `*` stands for."""
    return listed == model or bool(model and "*" in listed and version_pattern(listed).fullmatch(model))


def resolve_model(cfg, seat_name, model):
    """Replace `*` in a Codex model with its newest version: `gpt-*-sol` becomes the highest numbered gpt-<n>-sol."""
    if not model or "*" not in model:
        return model
    if model.count("*") > 1:
        raise SystemExit(f"thebees config: model '{model}' has more than one '*'; it stands for the version only")
    kind = seat(cfg, seat_name)["kind"]
    if kind != "codex":
        raise SystemExit(f"thebees config: model '{model}' uses '*', which only codex seats resolve (seat '{seat_name}' is {kind})")
    pattern = version_pattern(model)
    matches = [(m.group(1), slug) for slug in codex_catalog() if (m := pattern.fullmatch(slug))]
    if not matches:
        raise SystemExit(f"thebees config: no model matches '{model}' in the Codex catalog")
    return max(matches, key=lambda found: [int(n) for n in found[0].split(".")])[1]


def band_model(cfg, role, seat_name):
    """The lowest-scored (cheapest on index ties) model in the role's band that a named seat serves, or {}.

    Prefers models whose `roles:` allow `role`, falling back to any in-band model on that seat when none match.
    Breaks index ties by lowest known `task_usd` from ratings.json so expensive models never beat cheaper peers
    just by appearing earlier in config."""
    if role not in cfg["roles"] or cfg["roles"][role] is None:
        return {}
    band = role_band(cfg, role)
    low, high = band["min"], band["max"]
    served = [m for m in cfg["models"] if seat_name in m["seats"] and low <= m["index"] <= high]
    allowed = [m for m in served if role_allowed(m, role)]
    pool = allowed or served
    if not pool:
        return {}
    known = ratings.load()

    def _key(m):
        rating = rating_of(cfg, known, seat_name, m)
        cost = rating.task_usd if rating is not None else float("inf")
        return (m["index"], cost)

    return min(pool, key=_key)


AGY_DEFAULT_POOL = "Gemini Models"


def named_seat_model(cfg, role, seat_name):
    """Model entry for an explicitly named `--harness` when `--model` was omitted.

    Prefers `band_model`; when no model on the seat falls in the role's band, falls back to the
    seat's own `model:` default, or — for an `agy` seat metered on a non-default pool such as
    `Claude and GPT models` — the highest-scored model that seat serves (preferring `role_allowed`),
    so omitting `--model` never silently drops back to agy's default Gemini pool.
    """
    entry = band_model(cfg, role, seat_name)
    if entry:
        return entry
    seat_cfg = (cfg.get("seats") or {}).get(seat_name) or {}
    seat_model = seat_cfg.get("model")
    if isinstance(seat_model, str) and seat_model.strip():
        out = {"model": seat_model.strip()}
        seat_effort = seat_cfg.get("effort")
        if isinstance(seat_effort, str) and seat_effort.strip():
            out["effort"] = seat_effort.strip()
        return out
    meter = seat_cfg.get("meter")
    pool = meter.get("agy") if isinstance(meter, dict) else None
    if seat_cfg.get("kind") == "agy" and isinstance(pool, str) and pool.strip() and pool != AGY_DEFAULT_POOL:
        served = [
            m for m in (cfg.get("models") or ())
            if isinstance(m, dict) and seat_name in (m.get("seats") or ()) and is_finite(m.get("index"))
        ]
        if served:
            allowed = [m for m in served if role_allowed(m, role)]
            return max(allowed or served, key=lambda m: m["index"])
    return {}


def seat(cfg, name):
    if name not in cfg["seats"]:
        raise SystemExit(
            f"thebees config: no seat '{name}' (have: {', '.join(sorted(cfg['seats']))}); edit {config_path()}"
        )
    return cfg["seats"][name]
