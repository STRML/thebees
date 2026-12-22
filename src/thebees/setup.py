"""`thebees init`: write a starter config for the harnesses on PATH and optionally link the bundled skills."""
import json
import os
import shutil
import sys
from pathlib import Path

import yaml

from thebees import codex_rule
from thebees import config as thebees_config
from thebees import rates, store, swarm_alias

HARNESSES = ("claude", "codex", "omp", "agy")
# Starter models, each at its vendor's API-default effort (never xhigh or max): the cheapest set from examples/config.yaml
# that lets any one detected harness fill the worker, deep, verifier and verifier-lite bands (claude and codex also take simple work).
# A harness without an entry is used through `spawn --harness`.
STARTER_MODELS = {
    "claude": [
        {"model": "claude-haiku-5-5", "index": 30, "effort": "medium"},
        {"model": "claude-sonnet-5-6", "index": 54, "effort": "medium"},
        {"model": "claude-opus-5-6", "index": 60, "effort": "medium"},
    ],
    "codex": [
        {"model": "gpt-*-terra", "index": 38, "effort": "medium"},
        {"model": "gpt-*-sol", "index": 55, "effort": "medium"},
        {"model": "gpt-*-astra", "index": 61, "effort": "medium"},
    ],
    "agy": [
        {"model": "gemini-helium-high", "index": 51},
        {"model": "gemini-4-neon-high", "index": 58},
    ],
}
STARTER_ROLES = {
    "simple": {"min": 24, "max": 40},
    "worker": {"min": 41, "max": 55},
    "deep": {"min": 56, "max": 62},
    "verifier": {"min": 56, "max": 62, "writes": False},
    "verifier-lite": {"min": 48, "max": 55, "writes": False},
}
SKILL_LINKS = {"thebees": "thebees", "rooms": "thebees-rooms", "headroom": "thebees-headroom", "queens": "thebees-queens", "climb": "thebees-climb"}
SKILL_HOMES = {".claude": "claude", ".gemini": "agy"}


def detected_harnesses():
    return [name for name in HARNESSES if shutil.which(name)]


def starter_seats(detected):
    names = [*detected, "cmd"] if detected else list(thebees_config.DEFAULT_SEATS)
    return {name: thebees_config.DEFAULT_SEATS[name] for name in names}


def _section(comment, key, value):
    # None puts leaf collections inline; a scalar section needs block style or it renders as `{key: value}`.
    flow = None if isinstance(value, (dict, list)) else False
    body = yaml.safe_dump({key: value}, sort_keys=False, default_flow_style=flow, width=100)
    return f"# {comment}\n{body}"


def _fallback_codex_slug(pattern):
    """Newest concrete model slug in rates.RATES matching a `gpt-*-*` pattern, or None."""
    regex = thebees_config.version_pattern(pattern)
    matches = [(m.group(1), slug) for slug in rates.RATES if (m := regex.fullmatch(slug))]
    if not matches:
        return None
    return max(matches, key=lambda found: [int(n) for n in found[0].split(".")])[1]


def _codex_catalog_or_none():
    try:
        return thebees_config.codex_catalog()
    except SystemExit:
        return None


def resolve_starter_models(seats):
    """(models list, optional note) for `seats`.

    Wildcard Codex patterns (`gpt-*-*`) stay as patterns when the local Codex catalog can resolve them; otherwise each
    unresolvable pattern falls back to a concrete model slug so the very first `thebees spawn` succeeds without needing
    `models_cache.json` yet."""
    catalog = _codex_catalog_or_none() if "codex" in seats else None
    models = []
    fallback_used = False
    for name, entries in STARTER_MODELS.items():
        if name not in seats:
            continue
        for entry in entries:
            model = entry["model"]
            if name == "codex" and "*" in model:
                regex = thebees_config.version_pattern(model)
                if not catalog or not any(regex.fullmatch(slug) for slug in catalog):
                    concrete = _fallback_codex_slug(model)
                    if not concrete:
                        continue
                    model = concrete
                    fallback_used = True
            models.append({**entry, "model": model, "seats": [name]})
    note = None
    if fallback_used:
        if catalog is None:
            note = (
                "Codex has no model catalog yet (run `codex` once to populate models_cache.json); "
                "wrote concrete model names instead of gpt-*-* patterns so spawning works right away"
            )
        else:
            note = (
                "Codex model catalog did not match every gpt-*-* pattern; "
                "wrote concrete model names for the missing ones so spawning works right away"
            )
    return models, note


def render_config(seats, models=None):
    if models is None:
        models, _ = resolve_starter_models(seats)
    return "\n".join([
        "# Seat, model and role config for `thebees spawn` and `thebees worker`. Written by `thebees init`.\n"
        "# docs/seats.md describes every option, including quota pickers and shared pools.\n",
        _section("How to launch each harness. `cmd` runs $THEBEES_SEAT_CMD.", "seats", seats),
        _section("Models `thebees spawn` may pick: a capability score and the seats that run each.", "models", models),
        _section("Score band per role. `writes: false` also allows read-only seats.", "roles", STARTER_ROLES),
        _section(
            "Extra flags for every claude seat (headless runs cannot answer prompts).",
            "claude_flags", thebees_config.DEFAULT_CLAUDE_FLAGS,
        ),
    ])


def target_path():
    """$THEBEES_CONFIG, else the primary path. Legacy config files belong to earlier tools."""
    return os.environ.get("THEBEES_CONFIG") or os.path.expanduser("~/.config/thebees/config.yaml")


def write_config(path, text, force):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w" if force else "x", encoding="utf-8") as f:
        f.write(text)


def redis_status(url):
    try:
        store.connect(url)
    except Exception as exc:  # noqa: BLE001
        return {"url": url, "ok": False, "error": str(exc)}
    return {"url": url, "ok": True}


# ---- skills ----------------------------------------------------------------

def bundled_skills():
    """The checkout's skills directory, or None for an install that ships without it."""
    root = Path(__file__).resolve().parents[2] / "skills"
    return root if all((root / name / "SKILL.md").is_file() for name in SKILL_LINKS) else None


def skill_directories(detected):
    home = Path(os.environ.get("THEBEES_HOME") or os.path.expanduser("~"))
    wanted = [
        home / folder / "skills"
        for folder, harness in SKILL_HOMES.items()
        if harness in detected or (home / folder).is_dir()
    ]
    return wanted or [home / ".claude" / "skills"]


def link_skill(source, link, force):
    """Point `link` at `source` and say what happened. Real files and directories are never removed."""
    existed = link.is_symlink()
    if existed and link.resolve() == source.resolve():
        return "already linked"
    if existed and not force:
        return "skipped: links elsewhere (--force replaces it)"
    if not existed and link.exists():
        return "skipped: not a symlink"
    link.parent.mkdir(parents=True, exist_ok=True)
    if existed:
        link.unlink()
    link.symlink_to(source, target_is_directory=True)
    return "replaced" if existed else "linked"


def link_skills(root, detected, force):
    results = []
    for directory in skill_directories(detected):
        for source_name, link_name in SKILL_LINKS.items():
            source, link = root / source_name, directory / link_name
            try:
                status = link_skill(source, link, force)
            except OSError as exc:
                status = f"failed: {exc.strerror}"
            results.append({"link": str(link), "source": str(source), "status": status})
    return results


# ---- command ---------------------------------------------------------------

def print_summary(report):
    redis_info = report["redis"]
    redis_line = "ok" if redis_info["ok"] else f"unreachable ({redis_info['error']})"
    if "seats" in report:
        print(f"config:  wrote {report['config']}")
        print(f"seats:   {', '.join(report['seats'])}")
        if not report["detected"]:
            print("         (no harness found on PATH, so every default seat was written)")
    else:
        print(f"config:  kept {report['config']}")
    print(f"redis:   {redis_line}  [{redis_info['url']}]")
    for skill in report["skills"]:
        print(f"skill:   {skill['link']}  {skill['status']}")
    for note in report["notes"]:
        print(f"note:    {note}")
    if line := swarm_alias.report_line(report.get("swarm_alias")):
        print(line)
    if "codex_rule" in report:
        print(f"codex rule: {report['codex_rule']}")


def refuse(message, alias=None, as_json=False, extra=None):
    if as_json:
        print(json.dumps({"error": message, "swarm_alias": alias, **(extra or {})}, indent=2))
    alias_line = swarm_alias.report_line(alias)
    if alias_line:
        message = f"{message}\n{alias_line}"
    sys.stderr.write(f"thebees init: {message}\n")
    return 1


def run_init(args):
    as_json = bool(getattr(args, "json", False))
    was_migrated = swarm_alias.migrated()
    alias = swarm_alias.install_swarm_alias(was_migrated)
    existing = thebees_config.config_path()
    keep_config = thebees_config._path_present(existing) and not args.force
    detected = detected_harnesses()
    notes = []
    if not args.codex_rule and "codex" in detected and codex_rule.status(None) == codex_rule.MISSING:
        notes.append(f"Codex rule {codex_rule.MISSING}")
    if keep_config and not args.codex_rule and not args.link_skills:
        message = f"{existing} already exists; pass --force to write a new config"
        if notes:
            message += f"\nnote:    {notes[0]}"
        return refuse(message, alias, as_json)
    rule_info = {}
    if args.codex_rule:
        try:
            rule_info["codex_rule"] = codex_rule.install()
        except (OSError, ValueError, RuntimeError) as exc:
            return refuse(f"cannot update {codex_rule.rules_path()}: {exc}", alias, as_json)
        if keep_config and not args.link_skills:
            if args.json:
                print(json.dumps({"config": existing, "swarm_alias": alias, **rule_info}, indent=2))
            else:
                print(f"config:  kept {existing}")
                if alias_line := swarm_alias.report_line(alias):
                    print(alias_line)
                print(f"codex rule: {rule_info['codex_rule']}")
            return 0

    path = existing if keep_config else target_path()
    config_info = {}
    if not keep_config:
        seats = starter_seats(detected)
        models, catalog_note = resolve_starter_models(seats)
        try:
            write_config(path, render_config(seats, models), args.force)
        except FileExistsError as exc:
            if not args.codex_rule or args.force:
                return refuse(f"cannot write {path}: {exc.strerror}", alias, as_json)
        except OSError as exc:
            if rule_info and not args.json:
                print(f"codex rule: {rule_info['codex_rule']}")
            return refuse(f"cannot write {path}: {exc.strerror}", alias, as_json, rule_info)
        else:
            config_info["seats"] = list(seats)
            if catalog_note:
                notes.append(catalog_note)

    if existing != path:
        notes.insert(0, f"{existing} is left untouched; {path} now takes precedence")
    skills = []
    missing_skills = False
    if args.link_skills:
        root = bundled_skills()
        if root:
            skills = link_skills(root, detected, args.force)
        else:
            missing_skills = True
            notes.append("this install has no bundled skills; clone the repo and re-run from the checkout")
    report = {
        "config": path,
        "detected": detected,
        "redis": redis_status(args.url),
        "skills": skills,
        "notes": notes,
        "swarm_alias": alias,
        **config_info,
        **rule_info,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_summary(report)
    return 1 if missing_skills or any(s["status"].startswith("failed") for s in skills) else 0
