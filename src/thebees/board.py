"""Terminal board and room picker for thebees rooms.

Run `thebees board` (no --room) for the live room picker, or `thebees board --room R` for one room's live board.
In the picker, `a` archives (`a` twice to force), `x` clears (after `y`), and idle rooms are swept on open. A board writes only on
request: `m` posts a message as `operator`, `d` (after `y`) ends the hive. `l` peeks at a worker log, and `b`
returns to the picker.
"""
import argparse
import asyncio
import contextlib
import functools
import gc
import io
import math
import os
import re
import shlex
import subprocess
import sys
import textwrap
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice

import redis
from rich.cells import cell_len
from rich.console import Console
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import App
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.geometry import Region
from textual.screen import ModalScreen, Screen
from textual.strip import Strip
from textual.widgets import DataTable, Input, Rule, Static, TabbedContent, TabPane

from thebees import config as thebees_config
from thebees import hive, personality, session_model, store
from thebees.pixels import quadrants
from thebees.settings import OPTIONS, Settings, default_path

PALETTE = ["#ff7b72", "#7ee787", "#79c0ff", "#d2a8ff", "#56d4dd", "#ff9bce", "#f0883e", "#c9a27e", "#d8dee9",
           "#c7e25a", "#5ae2b9", "#e87de8", "#d4dd88", "#dd8891"]
GLYPHS = "◆▲■✦⬢◗"
GREEN, DIM, BLUE, GOLD = "#3fb950", "#8b949e", "#79c0ff", "#f2cc60"
BG_HEX, RAIL_HEX = "#0b0e14", "#21262d"
SELECTED_BG = "on #1f334d"
UNFOCUSED_BG = "on #11161d"
ULTRA_BG_HEX, ULTRA_RAIL_HEX = "#150705", "#5c1c0c"
ULTRA_SELECTED_BG = "on #4a2308"
ULTRA_UNFOCUSED_BG = "on #291107"
ULTRA_GOLD, ULTRA_EMBER = "#ffbe2e", "#b86b42"
ULTRA_FLAME_STOPS = ("#ff2400", "#ff5e00", "#ff9e00", "#ffd93d", "#fff6b3", "#ffd93d", "#ff6a00")
ULTRA_MOTTOS = (
    "FULL SEND · BEYOND THE BRIEF",
    "COOKING WITH GAS · 10X OR BUST",
    "AMBITION UNLEASHED · NO BRAKES",
    "OVERCLOCKED · RETHINK EVERYTHING",
)
ULTRA_SPARK_ROWS = ("✦ · ✧", "· ✶ ·", "✧ · ✦", "✶ ✧ ·")
CARD_COLUMNS = 3
CARD_LINES = 4
AVATAR_WIDTH = 5
AVATAR_LOOP = 40  # frames until every avatar repeats
FREE_CELLS = (
    ((0, 0), (0, 4), (3, 0), (3, 4), (0, 1), (0, 3), (3, 2)),
    ((0, 4), (0, 0), (3, 4), (3, 0), (0, 3), (0, 1), (3, 2)),
)
AVATAR_MIN_COLW = 24
ANIM_INTERVAL = 0.35
FAST_ANIM_INTERVAL = 0.09
BEAM_SECONDS = 1.4
SHIMMER_SECONDS = 1.6
TAB_ICON = "🐝"
GHOST = "#59606a"
SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
RADAR_GLYPHS = ("●", "◉")
SPARK_HEAT = ("#388bfd", "#56d4dd", "#7ee787", "#f2cc60")
DOING_STYLE = "italic #8b949e"

CLAWD_EYES = {
    "ahead": ".##.##.##.",
    "left":  ".#.##.###.",
    "right": ".###.##.#.",
    "shut":  ".########.",
}
CLAWD_ARMS = {
    "level": (".########.", "##########", ".########."),
    "left":  ("#########.", "##########", ".########."),
    "right": (".#########", "##########", ".########."),
}
CLAWD_LEGS = ("..#....#..", ".#......#.")


def clawd(eyes, arms, step):
    """One Clawd frame. The body never moves: the eyes look around, an arm lifts and the legs take turns."""
    above, level, below = CLAWD_ARMS[arms]
    eye_row = "".join("#" if arm == "#" and edge in (0, 9) else eye for edge, (eye, arm) in enumerate(zip(CLAWD_EYES[eyes], above)))
    feet = (".#.#..#.#.", CLAWD_LEGS[step])
    return ("     ", *quadrants((".########.", eye_row, level, below, *feet)))


CLAWD_WORKING = tuple(
    clawd(eyes, arms, (frame + 1) // 2 % 2)
    for frame, (eyes, arms) in enumerate((
        ("ahead", "level"), ("ahead", "level"), ("left", "left"), ("left", "left"), ("shut", "level"),
        ("ahead", "level"), ("right", "right"), ("right", "right"), ("ahead", "level"), ("ahead", "level"),
    ))
)
CLAWD_ASLEEP = quadrants(("..........", "..........", ".########.", "##########", "##########", ".########."))
CLAWD_HOLLOW = quadrants((".########.", ".#......#.", ".#.#..#.#.", ".#......#.", ".########.", ".........."))

# 4x5 single-width Unicode avatars per model/harness family:
#   gemini/agy -> little bee, claude -> Clawd mascot, codex/gpt -> hexagon with a spinning pair,
#   deepseek -> spouting whale, omp/glm/kimi -> pulsing orbital node, generic -> diamond.
# Each vendor has a palette of distinct tints so parallel workers of the same vendor look distinct,
# brisk working frames, and calm half-speed sleeping frames (`z`/`Z`). A vendor with a `glow` fills rows 2 to 4
# and keeps its body in place while its colors drift. `rest` darkens it while it waits.
AVATARS = {
    "gemini": {
        "colors": ("#f2cc60", "#f28c0d", "#f2de0d", "#e2bc8d", "#f2b50d", "#cc8833", "#e2db8d", "#f6e95a"),
        "accent": "#79c0ff",
        "working": (
            ("╲ ✧ ╱", "╭█═█╮", "╰█═█╯", " · · "),
            ("  ✦  ", "═█═█═", "╰█═█╯", " · · "),
            ("  ·  ", "╭█═█╮", "╱█═█╲", " · · "),
            ("  ✧  ", "═█═█═", "╰█═█╯", " · · "),
        ),
        "waiting": (
            ("   z ", "╭█═█╮", "╰█═█╯", "     "),
            ("  zZ ", "╭█═█╮", "╰█═█╯", "     "),
            ("   Z ", "╭█═█╮", "╰█═█╯", "     "),
            ("   · ", "╭█═█╮", "╰█═█╯", "     "),
        ),
        "dim":     ("     ", "╭█═█╮", "╰█═█╯", "     "),
    },
    "claude": {
        "colors": ("#d97757", "#f24c0d", "#e2b48d", "#f48b34", "#e45344", "#e2958d", "#e9a267", "#cc7933"),
        "accent": "#f2cc60",
        "glow": "#ffe08a",
        "rest": 0.4,
        "working": CLAWD_WORKING,
        "waiting": tuple((row, *CLAWD_ASLEEP) for row in ("   z ", "  zZ ", "   Z ", "   · ")),
        "dim": ("     ", *CLAWD_HOLLOW),
    },
    "codex": {
        "colors": ("#10a37f", "#0df27a", "#77f8b5", "#8de2d5", "#20dfc0", "#33cc7c", "#8de2b6", "#0df2a4"),
        "accent": "#7ee787",
        "glow": "#5ee7ff",
        "working": (
            ("     ", "⡤⠖⣿⠲⢤", "⡇   ⢸", "⠓⠦⣿⠴⠚"),
            ("     ", "⡤⠖⠛⣲⢤", "⡇⣀ ⠉⢸", "⠓⠯⣤⠴⠚"),
            ("     ", "⡤⠖⠛⠲⢤", "⡇⠶ ⠶⢸", "⠓⠦⣤⠴⠚"),
            ("     ", "⡤⣖⠛⠲⢤", "⡇⠉ ⣀⢸", "⠓⠦⣤⠽⠚"),
        ),
        "waiting": (
            ("   z ", "⡤⠖⠛⠲⢤", "⡇ ⠶ ⢸", "⠓⠦⣤⠴⠚"),
            ("  zZ ", "⡤⠖⠛⠲⢤", "⡇ ⠶ ⢸", "⠓⠦⣤⠴⠚"),
            ("   Z ", "⡤⠖⠛⠲⢤", "⡇ ⠶ ⢸", "⠓⠦⣤⠴⠚"),
            ("   · ", "⡤⠖⠛⠲⢤", "⡇ ⠶ ⢸", "⠓⠦⣤⠴⠚"),
        ),
        "dim":     ("     ", "⡤⠖⠛⠲⢤", "⡇   ⢸", "⠓⠦⣤⠴⠚"),
    },
    "deepseek": {
        "colors": ("#58a6ff", "#8dc2e2", "#5a84f6", "#3393cc", "#8da3e2", "#5abcf6", "#5481d4", "#7799f8"),
        "accent": "#56d4dd",
        "working": (
            (" ╲│╱ ", "╭───╮", "█ ◉ █", "╰═══╯"),
            ("· · ·", "╭───╮", "█ ◉ █", "╰═══╯"),
            ("  │  ", "╭───╮", "█ ◉ █", "╰═~═╯"),
            (" ·│· ", "╭───╮", "█ ◉ █", "╰~═~╯"),
        ),
        "waiting": (
            ("   z ", "╭───╮", "█ ─ █", "╰═══╯"),
            ("  zZ ", "╭───╮", "█ ─ █", "╰═══╯"),
            ("   Z ", "╭───╮", "█ ─ █", "╰═══╯"),
            ("   · ", "╭───╮", "█ ─ █", "╰═══╯"),
        ),
        "dim":     ("     ", "╭───╮", "█ ─ █", "╰═══╯"),
    },
    "omp": {
        "colors": ("#d2a8ff", "#ac5af6", "#9874dc", "#d277f8", "#a067e9", "#be74dc", "#aa8de2", "#c98de2"),
        "accent": "#56d4dd",
        "working": (
            ("  ·  ", "╭─◈─╮", "╰─○─╯", "  ·  "),
            ("  ✦  ", "╭─○─╮", "╰─◈─╯", "  ✧  "),
            (" · · ", "╭─◉─╮", "╰─◉─╯", " · · "),
            ("  ✧  ", "╭─◈─╮", "╰─○─╯", "  ✦  "),
        ),
        "waiting": (
            ("   z ", "╭─○─╮", "╰─○─╯", "     "),
            ("  zZ ", "╭─○─╮", "╰─○─╯", "     "),
            ("   Z ", "╭─○─╮", "╰─○─╯", "     "),
            ("   · ", "╭─○─╮", "╰─○─╯", "     "),
        ),
        "dim":     ("     ", "╭─·─╮", "╰─·─╯", "     "),
    },
    "generic": {
        "colors": (),
        "accent": None,
        "working": (
            ("  ✦  ", " ╱◇╲ ", " ╲◇╱ ", "  ·  "),
            ("  ·  ", " ╱◈╲ ", " ╲◈╱ ", "  ✧  "),
            ("  ✧  ", " ╱◆╲ ", " ╲◆╱ ", "  ·  "),
            ("  ·  ", " ╱◈╲ ", " ╲◈╱ ", "  ✦  "),
        ),
        "waiting": (
            ("   z ", " ╱◇╲ ", " ╲◇╱ ", "     "),
            ("  zZ ", " ╱◇╲ ", " ╲◇╱ ", "     "),
            ("   Z ", " ╱◇╲ ", " ╲◇╱ ", "     "),
            ("   · ", " ╱◇╲ ", " ╲◇╱ ", "     "),
        ),
        "dim":     ("     ", " ╱·╲ ", " ╲·╱ ", "     "),
    },
}

SENDER_CELL_WIDTH = 28
MIN_RECIPIENT_WIDTH = 4
ROSTER_ROWS = 2
HIVE_ROWS = 18
HIVE_DETAIL_ROWS = 2
MIN_POST_ROWS = 6
COMPACT_POST_ROWS = 3
MIN_MESSAGE_ROWS = 4
DETAIL_LABEL = 14
DETAIL_ROWS = 11
EXPANDED_CAP = 20
PAGE_FALLBACK = 10
HINTS = (
    "esc back · 1-9 unit · / find · m msg · l log · s stop · d done · c copy · t thread · v view · ? help"
)
ARCHIVE_HINTS = (
    "esc back · 1-9 unit · / find · l log · c copy · t thread · z zoom · v view · ? help"
)
ROOM_HINTS = "esc back · 1-9 unit · / find · m msg · l log · d done · c copy · [ ] prev/next · r rooms · ? help"
ARCHIVE_ROOM_HINTS = "esc back · 1-9 unit · / find · l log · c copy · t thread · r rooms · ? help"
OPERATOR = "operator"
COMPOSE_HINT = "message · tab: recipient · @name or /to a,b · enter sends · esc cancels"
SEARCH_HINT = "search posts · enter locks · n/N next/prev · esc clears"
PICKER_SEARCH_HINT = "filter rooms by name or title · enter locks · esc clears"
NOTICE_SECONDS = 5
PULSE_SECONDS = 2.0
PULSE_BG = "on #102418"
SPARK_CHARS = "▁▂▃▄▅▆▇█"
SPARK_BUCKETS = 8
BUDGET_BAR_WIDTH = 6
OVERVIEW_BAR_CHAR = "▅"
OVERVIEW_MAX_BAR = 12
OVERVIEW_WORKER_STYLE = "#b392f0"
OVERVIEW_IDLE_BAR = "#30363d"
OVERVIEW_ULTRA_IDLE_BAR = "#4a1d10"
PREVIEW_MIN_HEIGHT = 9
PREVIEW_MIN_TERMINAL = 22
ALERT_KINDS = frozenset({"question", "system", "done", "blocked"})
ERROR_STYLE = "bold #ff7b72"
GONE_STYLE = "#f85149"
LOG_TAIL_LINES = 200
LOG_TAIL_BYTES = 128 * 1024
WHEEL_STEP = 3
FRAME_SECONDS = 1 / 30
BLOCKED_WHILE_COMPOSING = frozenset({
    "compose", "copy", "expand", "filter", "finish", "graph", "help", "leave", "log", "move", "move_horiz",
    "open_workspace", "page", "picker", "search", "search_next", "select_unit", "stop_worker", "thread",
    "settings", "step_room", "switch_room", "toggle_bell", "toggle_follow", "toggle_message",
    "toggle_overview", "view", "zoom",
})
PICKER_HINTS = "1 live · 2 archived · / find · enter open · a archive · x clear · r refresh · , settings · ? help · q quit"
ARCHIVE_PICKER_HINTS = "1 live · 2 archived · / find · enter view · u restore · x delete · r refresh · , settings · ? help · q quit"
PICKER = "picker"
PICKER_ARCHIVED = "picker-archived"

PICKER_HELP = (
    ("Navigation", (
        ("1 / 2 / tab", "Switch between Live and Archived tabs (or click a tab)"),
        ("↑ / ↓ / j / k", "Move selection (live preview updates below)"),
        ("/", "Filter rooms by name or title (enter locks, esc clears)"),
        ("enter", "Open board (read-only for archived rooms)"),
        ("r", "Refresh room lists"),
        (",", "Settings: roster view, overview panel, alert bell, message pane"),
    )),
    ("Live tab", (
        ("a", "Archive selected room (press again to force)"),
        ("x then y", "Permanently clear selected room"),
    )),
    ("Archived tab", (
        ("enter", "Inspect archived room on read-only board"),
        ("u", "Restore (unarchive) selected room back to live"),
        ("x then y", "Permanently delete selected archive"),
    )),
    ("CLI quick tips", (
        ("thebees tail --room R", "Read room chat messages (add --archive ID for archives)"),
        ("thebees logs [--room R] [agent]", "List or tail headless worker stdout/stderr logs"),
        ("thebees board --bell", "Open TUI with alerts enabled for questions/crashes/done"),
        ("thebees view hive", "Open TUI with the honeycomb roster full-screen"),
    )),
    ("General", (
        ("?", "Toggle this help screen"),
        ("q", "Quit"),
    )),
)

BOARD_HELP = (
    ("Navigation", (
        ("esc / b", "Close overlay/search/filter, or return to room picker"),
        ("[ / ]", "Previous / next live room when the picker is available"),
        ("r", "Filter and open live rooms when the picker is available"),
        ("1 - 9", "Jump directly to active roster unit #1-#9 (works with log peek)"),
        ("↑↓←→ / h j k", "Move in roster grid, step posts, or scroll message/log"),
        ("tab", "Cycle active pane (roster / posts / message)"),
        ("pgup / pgdn", "Page message or worker log"),
        ("mouse", "Click roster cards or posts to select; wheel to scroll"),
    )),
    ("Search & reading", (
        ("/  then n / N", "Search posts with inline highlights; n/N jumps matches"),
        ("t", "Isolate reply_to thread for selected post (t or esc clears)"),
        ("enter", "Hide or show the full message pane"),
        ("space", "Expand or collapse selected post inline"),
        ("p", "Cycle sender filter (esc clears)"),
        ("f", "Toggle live follow"),
        ("z", "Zoom the message pane, or the hive when the roster has focus (esc restores)"),
        ("v", "Switch the roster between cards and the hive"),
        ("O", "Toggle the track Overview panel (auto / on / off in , settings)"),
    )),
    ("Unit commands", (
        ("m", "Post message as operator (tab toggles @selected/all; @who or /to overrides)"),
        ("l", "Toggle live worker log peek for selected member"),
        ("g", "Toggle tactical comms map (agent-to-agent flow graph)"),
        ("s then y", "Stop selected worker (__SHUTDOWN__ + stop sentinel)"),
        ("d then y", "Finish hive (thebees done)"),
        ("c", "Copy selected post body (or member workspace path) to clipboard"),
        ("o", "Open selected member's workspace directory"),
        ("a", "Toggle alert bell (rings on questions, crashes, and done)"),
    )),
    ("General", (
        (",", "Settings: roster view, overview panel, alert bell, message pane"),
        ("?", "Toggle this help screen"),
        ("q", "Quit"),
    )),
)

ARCHIVE_BOARD_HELP = (
    ("Navigation", (
        ("esc / b", "Close overlay/search/filter, or return to Archived tab"),
        ("r", "Filter and open live rooms when the picker is available"),
        ("[ / ]", "Previous / next room on live boards"),
        ("1 - 9", "Jump directly to roster unit #1-#9"),
        ("↑↓←→ / h j k", "Move in roster grid, step posts, or scroll message/log"),
        ("tab", "Cycle active pane (roster / posts / message)"),
        ("pgup / pgdn", "Page message or worker log"),
        ("mouse", "Click roster cards or posts to select; wheel to scroll"),
    )),
    ("Search & inspecting", (
        ("/  then n / N", "Search posts with inline highlights; n/N jumps matches"),
        ("t", "Isolate reply_to thread for selected post"),
        ("c", "Copy selected post body or workspace path to clipboard"),
        ("enter", "Hide or show the full message pane"),
        ("space", "Expand or collapse selected post inline"),
        ("p", "Cycle sender filter (esc clears)"),
        ("z", "Zoom the message pane, or the hive when the roster has focus (esc restores)"),
        ("v", "Switch the roster between cards and the hive"),
        ("O", "Toggle the track Overview panel (auto / on / off in , settings)"),
        ("l", "Peek worker log on disk (if still present)"),
        ("g", "Toggle tactical comms map (agent-to-agent flow graph)"),
        ("o", "Open selected member's workspace directory"),
    )),
    ("Read-only archive", (
        ("esc / b", "Return to Archived tab (press u there to restore)"),
        ("?", "Toggle this help screen"),
        ("q", "Quit"),
    )),
)
KIND_TAGS = {
    "done": ("✓ done", f"bold {GREEN}"), "system": ("⚙", DIM), "question": ("?", "bold #e3b341"),
    "blocked": (hive.BLOCKED_GLYPH, f"bold {hive.BLOCKED_HEX}"),
    "verdict": ("§ verdict", "bold #a371f7"),
}
PANES = ("roster", "posts", "message")
CONSOLE = Console(file=io.StringIO(), width=200)
TOKEN = re.compile(
    r"`([^`\n]+)`"
    r"|\*\*([^*\n]+)\*\*"
    r"|(?<![\w.])(@[\w.\-]*\w)"
    r"|((?:~|\.{0,2})/[\w.\-+/]+|\b[\w.\-]+(?:/[\w.\-]+)+)"
)
BULLET = re.compile(r"^(\s*(?:[-*+•]|\d+[.)])\s+)(.*)$")
HEADING = re.compile(r"^#{1,6}\s+")


def vendor_of(info):
    """Identify the avatar family from a member's model (preferred) or harness."""
    model = (info.get("model") or "").lower()
    harness = (info.get("harness") or "").lower()
    for text in (model, harness):
        if not text:
            continue
        if any(k in text for k in ("deepseek", "ds4", "studio-local", "studio/")):
            return "deepseek"
        if any(k in text for k in ("gemini", "agy", "antigravity", "hydrogen", "neon", "carbon", "argon", "helium")):
            return "gemini"
        if any(k in text for k in ("claude", "haiku", "sonnet", "opus", "fable", "anthropic")):
            return "claude"
        if any(k in text for k in ("codex", "gpt", "openai", "luna", "terra", "sol", "astra")):
            return "codex"
        if any(k in text for k in ("omp", "glm", "kimi", "neuralwatt")):
            return "omp"
    return "generic"


def avatar_color(state, name, spec):
    colors = spec["colors"]
    if not colors:
        return state.color(name)
    idx = state.colors.get(name)
    slot = idx if idx is not None else member_hash(name)
    return colors[slot % len(colors)]


@functools.lru_cache(maxsize=8192)
def copper(body, glow, row, col, frame):
    """The color of one sprite cell: two slow waves that shade `body` and lift it toward `glow`, as Amiga copper bars do."""
    turn = math.tau * frame / AVATAR_LOOP
    wave = (math.sin(2 * turn - 0.9 * row - 0.45 * col) + math.sin(turn + 0.7 * col - 0.5 * row)) / 2
    return lerp_hex(body, glow, 0.8 * wave) if wave > 0 else lerp_hex(body, "#000000", -0.45 * wave)


def copper_line(cells, body, glow, row, frame):
    line = Text()
    for col, cell in enumerate(cells):
        line.append(cell, style=copper(body, glow, row, col, frame % AVATAR_LOOP))
    return line


@functools.lru_cache(maxsize=256)
def mark_style(color):
    return Style(color=color, bold=True)


def adorn(state, name, spec, body, status, act, rows):
    """The sprite rows with the member's accessory on a blank cell and the emote of what it is doing on the next.
    Returns the rows and (row, col, color) for each cell placed."""
    who = state.person(name)
    gear = personality.CARD_GLYPHS[state.accessory(name, len(spec["colors"]) or None)]
    if not gear and not act:
        return rows, ()
    tint = {
        "blocked": lerp_hex(hive.BLOCKED_HEX, GHOST, 0.6), "gone": GHOST, "retired": GHOST,
    }.get(status) or personality.accent_for(body, who.accent)
    marks = [(gear, tint)] if gear else []
    if act:
        marks.append((act.action.emote, act.action.color))
    rows, placed = list(rows), []
    blank = [(row, col) for row, col in FREE_CELLS[who.faces] if rows[row][col] == " "]
    for (glyph, color), (row, col) in zip(marks, blank):
        rows[row] = rows[row][:col] + glyph + rows[row][col + 1:]
        placed.append((row, col, color))
    return rows, placed


def avatar_lines(state, name, frame=0, now=None):
    """Return 4 Rich Text lines (each 5 cells wide) for a member's animated avatar."""
    info = state.info(name)
    spec = AVATARS[vendor_of(info)]
    status = state.status(name)
    who = state.person(name)
    act = personality.moment(who, status, now) if now is not None else None
    step = act.pose if act else hive.STILL
    body_style = avatar_color(state, name, spec)
    if step.glow:
        body_style = lerp_hex(body_style, "#ffffff", 0.3)
    accent_style = spec["accent"] or body_style
    glow = spec.get("glow") and lerp_hex(spec["glow"], body_style, 0.4)
    phase = member_hash(name) % 4
    beat = personality.beat(who, frame) * (2 if step.flap else 1)
    just_posted = status != "blocked" and now is not None and (now - state.recent_speakers.get(name, 0)) < 0.7
    if just_posted or status == "working":
        rows = spec["working"][(beat + phase) % len(spec["working"])]
    elif status == "waiting":
        frames = spec["working" if step.awake else "waiting"]
        rows = frames[((beat if step.awake else beat // 2) + phase) % len(frames)]
    else:
        rows = spec["dim"]
    rows, placed = adorn(state, name, spec, body_style, status, act, rows)
    if just_posted:
        burst = lerp_hex(GOLD, "#ffffff", 0.45)
        lines = [
            Text(rows[0], style=Style(color=burst, bold=True)),
            Text(rows[1], style=Style(color=body_style, bold=True)),
            Text(rows[2], style=Style(color=body_style, bold=True)),
            Text(rows[3], style=Style(color=body_style if glow else burst, bold=True)),
        ]
    elif status == "working" and _is_ultra(state):
        spark = ULTRA_SPARK_ROWS[(beat + phase) % len(ULTRA_SPARK_ROWS)]
        top_row = rows[0] if rows[0].strip() else spark
        top_line = Text()
        for col, ch in enumerate(top_row):
            top_line.append(ch, style=Style(color=flame_color(col * 2 + phase, beat), bold=True))
        hot_body = lerp_hex(body_style, "#ffae33", 0.42)
        lines = [top_line] + [copper_line(rows[y], hot_body, "#fff29e", y, (beat + phase) * 2) for y in (1, 2, 3)]
    elif status == "working" and glow:
        lines = [Text(rows[0])] + [copper_line(rows[y], body_style, glow, y, beat + phase) for y in (1, 2, 3)]
    elif status == "working":
        breath = 0.5 + 0.5 * math.sin((beat + phase) * 0.85)
        live_accent = lerp_hex(accent_style, "#ffffff", 0.28 * breath)
        lines = [
            Text(rows[0], style=live_accent),
            Text(rows[1], style=Style(color=body_style, bold=True)),
            Text(rows[2], style=body_style),
            Text(rows[3], style=live_accent),
        ]
    elif status == "waiting":
        resting = lerp_hex(body_style, "#000000", spec.get("rest", 0))
        lines = [
            Text(rows[0], style=DIM),
            Text(rows[1], style=resting),
            Text(rows[2], style=resting),
            Text(rows[3], style=resting if glow else DIM),
        ]
    else:
        tint = hive.BLOCKED_HEX if status == "blocked" else GHOST
        lines = [Text(row, style=tint) for row in rows]
    for row, col, color in placed:
        lines[row].stylize(mark_style(color), col, col + 1)
    return lines


def clean(value):
    return store.terminal_text(value).replace("\t", "    ")


def member_hash(name):
    return zlib.crc32(name.encode("utf-8", "replace"))


def short_count(value):
    if value < 1000:
        return str(int(value))
    for size, unit in ((1_000_000, "M"), (1000, "k")):
        if value >= size:
            scaled = value / size
            return f"{scaled:.0f}{unit}" if scaled >= 100 else f"{scaled:.1f}".removesuffix(".0") + unit


def usage_text(tokens, cost, cached=0, estimated=False, partial=False):
    parts = []
    if tokens:
        parts.append(f"{short_count(tokens)} tok")
    if cached:
        parts.append(f"+{short_count(cached)} cached")
    if cost:
        parts.append(f"{'~' if estimated else ''}${cost:.2f}{'+' if partial else ''}")
    return " · ".join(parts)


def to_number(value, kind=int):
    try:
        return kind(float(value))
    except (TypeError, ValueError, OverflowError):
        return kind(0)


def ellipsize(value, width):
    if width <= 0:
        return ""
    return value if len(value) <= width else value[: max(width - 1, 0)] + "…"


def fit(text, width):
    text.truncate(width, overflow="ellipsis", pad=True)
    return text


def hhmmss(ms):
    return time.strftime("%H:%M:%S", time.localtime(ms / 1000))


def plural(count, word):
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def compact_age(secs):
    secs = max(int(secs), 0)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if secs >= size:
            return f"{secs // size}{unit}"
    return f"{secs}s"


def fmt_when(ms, now):
    then = time.localtime(ms / 1000)
    if time.strftime("%Y%m%d", then) == time.strftime("%Y%m%d", time.localtime(now)):
        return time.strftime("%H:%M", then)
    return time.strftime("%b %d %H:%M", then)


def kind_tag(kind):
    tag = KIND_TAGS.get(kind)
    return Text(tag[0], style=tag[1]) if tag else None


def ago(ms, now):
    return compact_age(now - ms / 1000) + " ago"


def since(iso, now):
    try:
        then = datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return ""
    return compact_age(now - then)


def keep_visible(top, first, last, height):
    if first < top:
        return first
    if last >= top + height:
        return min(first, last - height + 1)
    return top


def stream_key(msg_id):
    ms, _, seq = msg_id.partition("-")
    return (int(ms) if ms.isdigit() else -1, int(seq) if seq.isdigit() else 0)


def clamp(value, low, high):
    return max(low, min(value, high))


@dataclass
class Post:
    seq: int
    id: str
    ms: int
    sender: str
    to: str
    body: str
    kind: str = "msg"
    reply_to: str = ""
    done_report: bool = False
    sha: str = ""
    status: str = ""

    def ends_thebees(self, sender_role):
        return store.ends_thebees({"body": self.body, "kind": self.kind, "done_report": self.done_report}, sender_role)


@dataclass(frozen=True)
class OverviewGroup:
    title: str
    members: tuple
    is_other: bool = False


@dataclass
class Snapshot:
    title: str = ""
    members: dict = field(default_factory=dict)
    entries: list = field(default_factory=list)
    reset: bool = False
    stalled: bool = False
    ultra: bool = False
    goal: str = ""
    goal_subtitle: str = ""


def fetch_meta_header(r, room, archive_id=None):
    key = store.archive_meta(archive_id) if archive_id else store.k_meta(room)
    title, ultra, goal, goal_subtitle = r.hmget(
        key, "title", store.ULTRA_MODE_FIELD, store.GOAL_FIELD, store.GOAL_SUBTITLE_FIELD,
    )
    return title or "", ultra == "1", goal or "", goal_subtitle or ""


def fetch_member_names(r, room, archive_id=None):
    patterns = (
        (store.archive_member(archive_id, "*"),)
        if archive_id
        else (store.k_member(room, "*"), store.k_presence(room, "*"))
    )
    names = set()
    for pattern in patterns:
        names |= {key.rsplit(":", 1)[-1] for key in r.scan_iter(match=pattern, count=store.SCAN_COUNT)}
    return sorted(names)


def fetch_members(r, room, archive_id=None):
    names = fetch_member_names(r, room, archive_id=archive_id)
    pipe = r.pipeline()
    for name in names:
        if archive_id:
            pipe.hgetall(store.archive_member(archive_id, name))
            pipe.smembers(store.archive_groups(archive_id, name))
        else:
            pipe.hgetall(store.k_member(room, name))
            pipe.smembers(store.k_groups(room, name))
            pipe.exists(store.k_presence(room, name))
    results = pipe.execute()
    members = {}
    stride = 2 if archive_id else 3
    for i, name in enumerate(names):
        chunk = results[stride * i:stride * i + stride]
        info, groups = chunk[0], chunk[1]
        present = False if archive_id else bool(chunk[2])
        if not archive_id and info:
            session_model.refresh_member_model(r, room, name, info)
        for field in store.PRIVATE_FIELDS:
            info.pop(field, None)
        members[name] = {**info, "groups": sorted(groups), "present": present}
    return members


def fetch_entries(r, room, last_id, archive_id=None):
    stream = store.archive_stream(archive_id) if archive_id else store.k_stream(room)
    last_id = "0-0" if last_id == "-" else last_id
    entries = []
    while reply := r.xread({stream: last_id}, count=500):
        [(_, batch)] = reply
        entries.extend(batch)
        last_id = batch[-1][0]
    return entries


def fetch(r, room, last_id, loaded, archive_id=None, *, stall_minutes=store.DEFAULT_STALL_MINUTES):
    stream = store.archive_stream(archive_id) if archive_id else store.k_stream(room)
    reset = r.xlen(stream) < loaded
    if reset:
        last_id = "-"
    entries = fetch_entries(r, room, last_id, archive_id=archive_id)
    members = fetch_members(r, room, archive_id=archive_id)
    stalled = not archive_id and bool(store.stalled_room(r, room, stall_minutes, members=members))
    title, ultra, goal, goal_subtitle = fetch_meta_header(r, room, archive_id=archive_id)
    return Snapshot(
        title,
        members,
        entries,
        reset,
        stalled,
        ultra,
        goal,
        goal_subtitle,
    )


def hex_to_rgb(color):
    color = color.lstrip("#")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def rgb_to_hex(r, g, b):
    return f"#{clamp(int(round(r)), 0, 255):02x}{clamp(int(round(g)), 0, 255):02x}{clamp(int(round(b)), 0, 255):02x}"


def lerp_hex(c1, c2, t):
    t = clamp(t, 0.0, 1.0)
    r1, g1, b1 = hex_to_rgb(c1)
    r2, g2, b2 = hex_to_rgb(c2)
    return rgb_to_hex(r1 + (r2 - r1) * t, g1 + (g2 - g1) * t, b1 + (b2 - b1) * t)


def ease_out(t):
    t = clamp(t, 0.0, 1.0)
    return 1.0 - (1.0 - t) ** 3


def sparkline_counts(posts, buckets=SPARK_BUCKETS):
    if len(posts) < 2:
        return []
    start, end = posts[0].ms, posts[-1].ms
    span = end - start
    if span <= 0:
        return [1] * min(len(posts), buckets)
    counts = [0] * buckets
    for post in posts:
        slot = min(int((post.ms - start) * buckets / span), buckets - 1)
        counts[slot] += 1
    return counts


def sparkline(posts, buckets=SPARK_BUCKETS):
    """Compact Unicode activity sparkline over post timestamps."""
    counts = sparkline_counts(posts, buckets)
    peak = max(counts, default=0)
    if not peak:
        return ""
    return "".join(
        SPARK_CHARS[min(int(c * (len(SPARK_CHARS) - 1) / peak), len(SPARK_CHARS) - 1)] if c else " "
        for c in counts
    )


def sparkline_text(posts, buckets=SPARK_BUCKETS):
    """Heat-colored Unicode sparkline (blue -> cyan -> emerald -> gold)."""
    counts = sparkline_counts(posts, buckets)
    peak = max(counts, default=0)
    if not peak:
        return Text("")
    out = Text()
    for c in counts:
        if not c:
            out.append(" ")
            continue
        ratio = c / peak
        ch = SPARK_CHARS[min(int(ratio * (len(SPARK_CHARS) - 1)), len(SPARK_CHARS) - 1)]
        heat = SPARK_HEAT[min(int(ratio * len(SPARK_HEAT)), len(SPARK_HEAT) - 1)]
        out.append(ch, style=heat)
    return out


def mission_duration(posts):
    """Elapsed time from first post to latest post, e.g. '14m 22s'."""
    if len(posts) < 2:
        return ""
    secs = max((posts[-1].ms - posts[0].ms) // 1000, 0)
    if secs >= 3600:
        return f"{secs // 3600}h {(secs % 3600) // 60:02d}m"
    if secs >= 60:
        return f"{secs // 60}m {secs % 60:02d}s"
    return f"{secs}s"


def budget_bar(share, color, width=BUDGET_BAR_WIDTH):
    """Proportional micro-meter bar showing a worker's share of total hive usage."""
    share = clamp(share, 0.0, 1.0)
    units = share * width
    full = int(units)
    half = 1 if (units - full) >= 0.35 and full < width else 0
    empty = max(width - full - half, 0)
    bar = Text()
    if full:
        bar.append("━" * full, style=color)
    if half:
        bar.append("╸", style=color)
    if empty:
        bar.append("─" * empty, style="#30363d")
    return bar


def highlight_query(text, query):
    """Highlight case-insensitive occurrences of `query` in a Rich Text object."""
    if not query:
        return text
    haystack = text.plain.lower()
    needle = query.lower()
    pos, step = 0, len(needle)
    while step:
        idx = haystack.find(needle, pos)
        if idx < 0:
            break
        text.stylize("bold #0b0e14 on #f2cc60", idx, idx + step)
        pos = idx + step
    return text


def fetch_preview(r, room, archive_id=None, limit=PREVIEW_MIN_HEIGHT - 3):
    """Lightweight pipelined preview for the RoomPicker preview pane."""
    stream = store.archive_stream(archive_id) if archive_id else store.k_stream(room)
    meta = store.archive_meta(archive_id) if archive_id else store.k_meta(room)
    pipe = r.pipeline()
    pipe.hget(meta, "title")
    pipe.xlen(stream)
    pipe.xrevrange(stream, count=limit)
    title, total, recent = pipe.execute()
    members = fetch_members(r, room, archive_id=archive_id)
    raw = list(reversed(recent))
    start_seq = max(total - len(raw) + 1, 1)
    posts = [BoardState.make_post(start_seq + i, mid, flds) for i, (mid, flds) in enumerate(raw)]
    finished = False
    if posts:
        last = posts[-1]
        to_all = "all" in last.to.split(",")
        finished = to_all and last.ends_thebees(members.get(last.sender, {}).get("role"))
    return {
        "room": room,
        "archive_id": archive_id,
        "title": store.terminal_line(title or ""),
        "members": {clean(k): BoardState.clean_info(v) for k, v in members.items()},
        "posts": posts,
        "total": total,
        "finished": finished,
    }


def recipients_text(to, color_of, known, max_width=None):
    """Render a comma-separated recipient list with each known member in its own color."""
    out = Text()
    for i, token in enumerate(to.split(",")):
        if i:
            out.append(",", style=DIM)
        name = token[1:] if token.startswith("@") else token
        style = color_of(name) if known(name) else DIM
        out.append(token, style=style)
    if max_width is not None:
        out.truncate(max(max_width, 0), overflow="ellipsis")
    return out


def preview_roster(state, width):
    badges = {"working": "●", "waiting": "◐", "gone": "✕", "blocked": hive.BLOCKED_GLYPH}
    retired = 0
    tokens = []
    for name in state.roster():
        if name not in state.members:
            continue
        status = store.shown_state(state.info(name).get("state"), state.info(name)["present"])
        if status == "retired":
            retired += 1
            continue
        color = hive.BLOCKED_HEX if status == "blocked" else state.color(name)
        token = Text(f"{badges.get(status, '○')} {name}", style=color)
        token.truncate(width, overflow="ellipsis")
        tokens.append(token)
    if not tokens and not retired:
        return [Text("No members yet.", style=DIM)]

    def summary(hidden):
        parts = ([f"+{hidden}"] if hidden else []) + ([f"{retired} retired"] if retired else [])
        return Text(" · ".join(parts), style=DIM)

    rows, row, cells = [], [], 0
    for token in tokens:
        if row and cells + 2 + token.cell_len > width:
            if rows:
                break
            rows.append(row)
            row, cells = [], 0
        cells += (2 if row else 0) + token.cell_len
        row.append(token)

    hidden = len(tokens) - sum(map(len, rows)) - len(row)
    tail = summary(hidden)
    if not rows and row and tail and cells + 2 + tail.cell_len > width:
        rows.append(row)
        row, cells = [], 0
    while row and tail and cells + 2 + tail.cell_len > width:
        cells -= row.pop().cell_len + (2 if row else 0)
        hidden += 1
        tail = summary(hidden)
    if tail:
        tail.truncate(width, overflow="ellipsis")
        row.append(tail)
    return [Text("  ").join(line) for line in [*rows, row]]


def preview_post(post, state, width, now):
    row = Text(f"#{post.seq} {fmt_when(post.ms, now)} ", style=DIM)
    row.append(post.sender, style=Style(color=state.color(post.sender), bold=True))
    if post.to != "all":
        row.append(" → ", style=DIM)
        row.append_text(recipients_text(post.to, state.color, state.knows))
    tag = kind_tag(post.kind)
    if tag:
        row.append("  ").append_text(tag)
    row.truncate(width, overflow="ellipsis")
    return row


def preview_view(preview, width, height, now):
    if not preview:
        return Text("Select a room to preview its roster and recent posts.", style=DIM)
    state = BoardState(preview["room"], archive_id=preview["archive_id"])
    state.members, state.posts = preview["members"], preview["posts"]
    state.assign_colors()

    head = Text(state.room, style="bold #c9d1d9")
    if preview["title"]:
        head.append("  " + preview["title"], style=DIM)
    spark = sparkline_text(state.posts)
    if spark.plain:
        head.append("  ").append_text(spark)
    if preview["finished"]:
        head.append("  ✓ finished", style=f"bold {GREEN}")
    elif state.archived:
        head.append("  [archived]", style=GOLD)
    head.truncate(width, overflow="ellipsis")

    lines = [head, *preview_roster(state, width)]
    if not state.posts:
        lines.append(Text("No posts yet.", style=DIM))
    remaining = height - len(lines)
    recent = []
    for post in reversed(state.posts):
        if remaining <= 0:
            break
        body = post.body.strip()
        rows = [preview_post(post, state, width, now)]
        if body:
            for line in islice(iter_body_lines(body, width, state), min(remaining - 1, 3)):
                line.truncate(width, overflow="ellipsis")
                rows.append(line)
        recent.append(rows)
        remaining -= len(rows)
    for rows in reversed(recent):
        lines.extend(rows)
    return Text("\n").join(lines)


class BoardState:
    def __init__(self, room, archive_id=None, bell=False):
        self.room = room
        self.archive_id = archive_id
        self.bell = bell
        self.title = ""
        self.goal = ""
        self.goal_subtitle = ""
        self.stalled = False
        self.ultra = False
        self.members = {}
        self.posts = []
        self.last_id = "-"
        self.follow = archive_id is None
        self.filter = None
        self.thread_seqs = None
        self.sel = 0
        self.member = None
        self.expanded = set()
        self.focus = "posts"
        self.show_message = True
        self.zoom = False
        self.post_top = 0
        self.roster_top = 0
        self.roster_rows = ROSTER_ROWS
        self.msg_lines = 0
        self.msg_top = 0
        self.msg_seq = None
        self.error = ""
        self.colors = {}
        self.post_rows = None
        self.roster_cache = (None, 0, [])
        self.wrapped_message = (None, None, [])
        self.line_seqs = []
        self.frame = 0
        self.compose_default = None
        self.compose_to = "all"
        self.searching = False
        self.search_query = ""
        self.pending_finish = False
        self.pending_stop = None
        self.notice = None
        self.notice_until = 0.0
        self.recent_posts = {}
        self.recent_speakers = {}
        self.last_beam = None
        self.finished_at = None
        self.show_log = False
        self.show_graph = False
        self.graph_return = "posts"
        self.graph_top = 0
        self.log_return = "posts"
        self.log_name = None
        self.log_lines = []
        self.log_width = 0
        self.log_top = None
        self.log_max = 0
        self.loaded = False
        self.view = "cards"
        self.overview_mode = "auto"
        self.overview_row_targets = []
        self.hive_full = False
        self.hive_rows = 0
        self.hive_scene = None
        self.hive_shown = False

    @property
    def archived(self):
        return self.archive_id is not None

    @property
    def typing(self):
        return self.composing or self.searching

    def ingest(self, snap):
        was_loaded = self.loaded
        was_finished = self.finished()
        if snap.reset:
            self.posts, self.last_id = [], "-"
            self.expanded.clear()
            self.thread_seqs = None
            self.finished_at = None
        new_posts = []
        for msg_id, fields in self.unseen(snap.entries):
            post = self.make_post(len(self.posts) + 1, msg_id, fields)
            self.posts.append(post)
            self.last_id = msg_id
            new_posts.append(post)
        now = time.time()
        if was_loaded and new_posts and not self.archived:
            for post in new_posts:
                self.recent_posts[post.seq] = now
                self.recent_speakers[post.sender] = now
            latest = new_posts[-1]
            self.last_beam = (latest.sender, latest.to, now)
        self.title = clean(snap.title)
        self.goal = clean(snap.goal)
        self.goal_subtitle = clean(snap.goal_subtitle)
        self.stalled = snap.stalled
        self.ultra = snap.ultra
        self.members = {clean(name): self.clean_info(info) for name, info in snap.members.items()}
        self.error = ""
        self.loaded = True
        if was_loaded and not was_finished and self.finished():
            self.finished_at = now
        self.assign_colors()
        self.settle_selection()
        return new_posts

    def has_active_pulse(self, now):
        self.recent_posts = {k: v for k, v in self.recent_posts.items() if now - v < PULSE_SECONDS}
        self.recent_speakers = {k: v for k, v in self.recent_speakers.items() if now - v < PULSE_SECONDS}
        if self.last_beam and now - self.last_beam[2] >= BEAM_SECONDS:
            self.last_beam = None
        return bool(self.recent_posts or self.recent_speakers or self.last_beam)

    def has_active_shimmer(self, now):
        return self.finished_at is not None and (now - self.finished_at) < SHIMMER_SECONDS

    def unseen(self, entries):
        floor = stream_key(self.last_id)
        return [(i, f) for i, f in entries if stream_key(i) > floor]

    @staticmethod
    def make_post(seq, msg_id, fields):
        msg = store.fields_to_msg(msg_id, fields)
        return Post(
            seq,
            msg_id,
            int(msg_id.split("-")[0]),
            clean(msg["from"]),
            clean(msg["to"]),
            clean(msg["body"]),
            clean(msg["kind"]),
            clean(msg.get("reply_to", "")),
            msg.get("done_report", False),
            clean(msg.get("sha", "")),
            clean(msg.get("status", "")),
        )

    @staticmethod
    def clean_info(info):
        cleaned = {key: clean(value) if isinstance(value, str) else value for key, value in info.items()}
        cleaned["groups"] = [clean(g) for g in info.get("groups", [])]
        return cleaned

    def assign_colors(self):
        for name in self.roster():
            if name not in self.colors and not self.is_coordinator(name):
                self.colors[name] = len(self.colors)

    def is_coordinator(self, name):
        return self.info(name).get("role") == "coordinator"

    def color(self, name):
        if self.is_coordinator(name):
            return GOLD
        index = self.colors.get(name)
        if index is None:
            return PALETTE[member_hash(name) % len(PALETTE)]
        return PALETTE[index % len(PALETTE)]

    def person(self, name):
        return personality.person(self.room, name)

    def accessory(self, name, span=None):
        """Which accessory a member wears: distinct for members that share a tint of `span` tints."""
        return personality.accessory(self.person(name), self.colors.get(name), span or len(PALETTE), self.is_coordinator(name))

    def glyph(self, name):
        index = self.colors.get(name)
        if index is None:
            return GLYPHS[(member_hash(name) >> 8) % len(GLYPHS)]
        return GLYPHS[index % len(GLYPHS)]

    def knows(self, name):
        return name in self.roster()

    def member_usage(self, name):
        info = self.info(name)
        tokens = to_number(info.get("tokens_in")) + to_number(info.get("tokens_out"))
        return tokens, to_number(info.get("cost_usd"), float), to_number(info.get("tokens_cached"))

    def estimated(self, name):
        return bool(self.info(name).get("cost_estimated"))

    def partial(self, name):
        return to_number(self.info(name).get("cost_unknown_tokens")) > 0

    def total_usage(self):
        usages = [self.member_usage(n) for n in self.roster()]
        return tuple(sum(u[i] for u in usages) for i in range(3))

    def member_budget_share(self, name):
        total_tok, total_cost, _ = self.total_usage()
        tok, cost, _ = self.member_usage(name)
        if total_cost > 0:
            return cost / total_cost
        if total_tok > 0:
            return tok / total_tok
        return None

    def doing(self, name):
        doing = self.info(name).get("doing", "").strip()
        if doing:
            return doing
        post = self.last_post_of(name)
        return post.body.strip().split("\n", 1)[0] if post else ""

    def settle_selection(self):
        visible = self.visible()
        if self.follow and visible:
            self.sel = len(visible) - 1
        self.sel = clamp(self.sel, 0, max(len(visible) - 1, 0))

    def visible(self):
        items = self.posts
        if self.filter is not None:
            items = [p for p in items if p.sender == self.filter]
        if self.thread_seqs is not None:
            items = [p for p in items if p.seq in self.thread_seqs]
        return items

    def select_unit(self, slot):
        names = self.active()
        if not 1 <= slot <= len(names):
            return None
        self.member = names[slot - 1]
        if not self.show_log:
            self.focus = "roster"
        return self.member

    def matching_indices(self):
        if not self.search_query:
            return []
        needle = self.search_query.lower()
        return [
            i for i, post in enumerate(self.visible())
            if needle in post.body.lower() or needle in post.sender.lower() or needle in post.to.lower()
        ]

    def jump_search(self, step=1, *, include_current=False):
        matches = self.matching_indices()
        if not matches:
            return 0, 0
        if include_current and self.sel in matches:
            idx = matches.index(self.sel)
        elif step >= 0:
            idx = next((i for i, pos in enumerate(matches) if pos > self.sel), 0)
        else:
            idx = next((i for i in range(len(matches) - 1, -1, -1) if matches[i] < self.sel), len(matches) - 1)
        self.follow = False
        self.select_post(matches[idx])
        return idx + 1, len(matches)

    def toggle_thread(self):
        if self.thread_seqs is not None:
            current = self.selected_post()
            self.thread_seqs = None
            if current:
                visible = self.visible()
                for i, post in enumerate(visible):
                    if post.seq == current.seq:
                        self.sel = i
                        break
            else:
                self.settle_selection()
            self.post_top = 0
            return "cleared", 0
        post = self.selected_post()
        if post is None:
            return "none", 0
        by_id = {p.id: p for p in self.posts}
        links = {}
        for p in self.posts:
            if p.reply_to and p.reply_to in by_id:
                links.setdefault(p.id, []).append(p.reply_to)
                links.setdefault(p.reply_to, []).append(p.id)
        seen = {post.id}
        stack = [post.id]
        while stack:
            cur = stack.pop()
            for nb in links.get(cur, ()):
                if nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        if len(seen) <= 1:
            return "none", 0
        self.thread_seqs = {by_id[mid].seq for mid in seen}
        self.follow = False
        self.post_top = 0
        visible = self.visible()
        for i, item in enumerate(visible):
            if item.seq == post.seq:
                self.sel = i
                break
        return "isolated", len(visible)

    def selected_post(self):
        visible = self.visible()
        return visible[self.sel] if visible else None

    @property
    def browsing(self):
        """Reading back through a live room, rather than following its newest post."""
        return not self.follow and not self.archived

    def roster(self):
        members, count, names = self.roster_cache
        if members is not self.members or count != len(self.posts):
            found = set(self.members) | {p.sender for p in self.posts}
            names = sorted(found, key=lambda n: (self.info(n).get("role") != "coordinator", n))
            self.roster_cache = (self.members, len(self.posts), names)
        return list(names)

    def info(self, name):
        return self.members.get(name, {})

    def retired(self):
        return [n for n in self.roster() if self.info(n).get("state") == "retired"]

    def active(self):
        return [n for n in self.roster() if self.info(n).get("state") != "retired"]

    def waiting_count(self):
        return sum(1 for n in self.active() if self.status(n) == "waiting")

    def common_model(self):
        models = {self.info(n).get("model") or "" for n in self.active()}
        return models.pop() if len(models) == 1 else ""

    def finished(self):
        if not self.posts:
            return False
        last = self.posts[-1]
        to_everyone = "all" in last.to.split(",")
        return to_everyone and last.ends_thebees(self.info(last.sender).get("role"))

    def status(self, name):
        info = self.info(name)
        state = store.shown_state(info.get("state"), info.get("present", True))
        return state if state in ("retired", "gone", "working", "blocked") else "waiting"

    def verified(self, name):
        return bool(self.info(name).get("verified"))

    @property
    def hive_alone(self):
        """The hive fills the screen, with no posts or message below it."""
        return self.view == "hive" and self.hive_full and not (self.zoom or self.show_log or self.show_graph)

    def is_working(self, name):
        return self.status(name) == "working"

    def member_name(self):
        if self.member in self.roster():
            return self.member
        names = self.active() or self.roster()
        return names[0] if names else None

    def last_post_of(self, name):
        return next((p for p in reversed(self.posts) if p.sender == name), None)

    def move_member_grid(self, dx, dy):
        """Move selection in the CARD_COLUMNS roster grid."""
        if self.hive_shown:
            self.member = hive.step(self, dx, dy) or self.member
            return
        names = self.active()
        if not names:
            return
        current = self.member_name()
        index = names.index(current) if current in names else 0
        if dx:
            target = clamp(index + dx, 0, len(names) - 1)
        elif dy:
            if len(names) <= CARD_COLUMNS:
                target = clamp(index + dy, 0, len(names) - 1)
            else:
                row, col = divmod(index, CARD_COLUMNS)
                max_row = (len(names) - 1) // CARD_COLUMNS
                new_row = clamp(row + dy, 0, max_row)
                target = min(new_row * CARD_COLUMNS + col, len(names) - 1)
        else:
            target = index
        self.member = names[target]

    def move_post(self, delta):
        visible = self.visible()
        past_end = visible and self.sel + delta >= len(visible)
        self.select_post(self.sel + delta)
        if past_end and not self.archived and self.thread_seqs is None:
            self.follow = True

    def select_post(self, index):
        visible = self.visible()
        if not visible:
            return
        self.sel = clamp(index, 0, len(visible) - 1)
        self.follow = self.follow and self.sel == len(visible) - 1
        self.member = visible[self.sel].sender

    @property
    def composing(self):
        return self.compose_default is not None

    def default_recipient(self):
        post = self.selected_post()
        name = self.member_name() if self.focus == "roster" else post and post.sender
        try:
            return store.recipients(f"@{name}") if name else "all"
        except argparse.ArgumentTypeError:
            return "all"

    def open_compose(self):
        self.compose_default = self.compose_to = self.default_recipient()

    def close_compose(self):
        self.compose_default = None

    def toggle_recipient(self):
        self.compose_to = "all" if self.compose_to == self.compose_default else self.compose_default

    def coordinator_name(self):
        return next(filter(self.is_coordinator, self.roster()), "coordinator")

    def _preferred_log_member(self):
        current = self.member_name()
        if current is None:
            return None
        if not self.is_coordinator(current):
            return current
        current_log = os.path.join(store.state_root(), self.room, f"{current}.log")
        if os.path.isfile(current_log):
            return current
        # Coordinators normally have no worker .log file; pick a worker automatically when available.
        candidates = [n for n in (self.active() or self.roster()) if not self.is_coordinator(n)]
        if not candidates:
            return current
        working = [n for n in candidates if self.is_working(n)]
        if working:
            return working[0]
        for name in candidates:
            path = os.path.join(store.state_root(), self.room, f"{name}.log")
            if os.path.isfile(path):
                return name
        return candidates[0]

    def toggle_log(self):
        if self.show_log:
            self.close_log()
        else:
            target = self._preferred_log_member()
            if target is not None:
                self.member = target
                self.show_graph = False
                self.show_log, self.log_name = True, None
                self.log_return, self.focus = self.focus, "message"

    def close_log(self):
        self.show_log = False
        if self.zoom or self.focus != "message":
            return
        self.focus = self.log_return
        if self.focus == "message" and not self.show_message:
            self.focus = "posts"

    def toggle_graph(self):
        if self.show_graph:
            self.close_graph()
        else:
            self.show_log = False
            self.show_graph, self.graph_top = True, 0
            self.graph_return, self.focus = self.focus, "message"

    def close_graph(self):
        self.show_graph = False
        if self.zoom or self.focus != "message":
            return
        self.focus = self.graph_return
        if self.focus == "message" and not self.show_message:
            self.focus = "posts"

    def scroll_message(self, delta):
        if self.show_graph:
            self.graph_top = max(self.graph_top + delta, 0)
            return
        if not self.show_log:
            self.msg_top = max(self.msg_top + delta, 0)
            return
        top = self.log_max if self.log_top is None else self.log_top
        top = max(top + delta, 0)
        self.log_top = None if top >= self.log_max else top

    def toggle_follow(self):
        self.follow = not self.follow
        self.settle_selection()

    def cycle_filter(self):
        order = [None, *self.roster()]
        index = order.index(self.filter) if self.filter in order else 0
        self.set_filter(order[(index + 1) % len(order)])

    def set_filter(self, sender):
        self.filter = sender
        self.sel = max(len(self.visible()) - 1, 0)
        self.post_top = 0

    def toggle_expand(self):
        post = self.selected_post()
        if post:
            self.expanded ^= {post.seq}

    @property
    def message_visible(self):
        return self.show_message or self.zoom or self.show_log or self.show_graph

    def cycle_focus(self, panes):
        index = panes.index(self.focus) if self.focus in panes else -1
        self.focus = panes[(index + 1) % len(panes)]

    def toggle_message(self):
        if self.show_log:
            self.close_log()
            return
        if self.show_graph:
            self.close_graph()
            return
        if self.hive_alone:
            self.hive_full = False
            return
        self.set_message(not self.show_message)

    def set_message(self, shown):
        self.show_message = shown
        if not shown and not (self.show_log or self.show_graph):
            self.zoom = False
            self.focus = "posts" if self.focus == "message" else self.focus

    def toggle_view(self):
        self.view = "cards" if self.view == "hive" else "hive"
        self.hive_full = False

    def overview_groups(self):
        """Grouped task tracks matching hive.group_tracks semantics (excludes coordinator & read-only verifiers)."""
        names = [*self.active(), *(n for n in self.retired() if self.verified(n))]
        tracked, other = {}, []
        for name in names:
            if self.is_coordinator(name):
                continue
            info = self.info(name)
            if info.get("role") in hive.READONLY_ROLES:
                continue
            track = (info.get("track") or "").strip()
            if track:
                tracked.setdefault(track, []).append(name)
            else:
                other.append(name)
        groups = [OverviewGroup(title, tuple(sorted(members)), False) for title, members in sorted(tracked.items())]
        if other:
            groups.append(OverviewGroup("Other", tuple(sorted(other)), True))
        return groups

    def overview_wanted(self):
        if self.overview_mode == "off":
            return False
        groups = self.overview_groups()
        has_goal = bool(self.goal or self.goal_subtitle)
        if self.overview_mode == "on":
            return has_goal or bool(groups)
        return has_goal or any(not g.is_other for g in groups)

    def toggle_overview(self):
        self.overview_mode = "off" if self.overview_wanted() else "on"

    def toggle_zoom(self):
        if self.hive_shown and self.focus == "roster" and not (self.zoom or self.show_log or self.show_graph):
            self.hive_full = not self.hive_full
            return
        self.zoom = not self.zoom
        if self.zoom:
            self.show_message, self.focus = True, "message"

    def escape(self):
        """Unwind one active mode (log, graph, zoom, search, thread, or filter). Return True at top level."""
        if self.show_log:
            self.close_log()
        elif self.show_graph:
            self.close_graph()
        elif self.zoom:
            self.zoom = False
        elif self.hive_alone:
            self.hive_full = False
        elif self.search_query:
            self.search_query = ""
        elif self.thread_seqs is not None:
            self.toggle_thread()
        elif self.filter is not None:
            self.set_filter(None)
        else:
            return True
        return False


def token_text(match, state):
    code, bold, mention, path = match.groups()
    if code is not None:
        return Text(code, style=BLUE)
    if bold is not None:
        return Text(bold, style="bold")
    if mention is not None:
        name = mention[1:]
        return Text(mention, style=state.color(name) if state.knows(name) else DIM)
    return Text(path, style=BLUE)


def style_inline(line, state):
    out, pos = Text(), 0
    for match in TOKEN.finditer(line):
        out.append(line[pos:match.start()])
        out.append_text(token_text(match, state))
        pos = match.end()
    out.append(line[pos:])
    return out


def line_parts(raw, state, code):
    if code:
        return "", Text(raw, style=BLUE)
    bullet = BULLET.match(raw)
    prefix, rest = bullet.groups() if bullet else ("", raw)
    if HEADING.match(rest):
        return prefix, Text(HEADING.sub("", rest), style="bold")
    return prefix, style_inline(rest, state)


def wrap_line(raw, width, state, code):
    prefix, text = line_parts(raw, state, code)
    wrapped = text.wrap(CONSOLE, max(width - len(prefix), 8)) or [Text("")]
    out = []
    for index, piece in enumerate(wrapped):
        lead = prefix if index == 0 else " " * len(prefix)
        out.append(Text(lead).append_text(piece))
    return out


def iter_body_lines(body, width, state):
    fenced = False
    for raw in io.StringIO(body, newline="\n"):
        raw = raw.removesuffix("\n")
        if raw.strip().startswith("```"):
            fenced = not fenced
            yield from Text(raw, style=DIM).wrap(CONSOLE, max(width, 8))
        else:
            yield from wrap_line(raw, width, state, fenced)


def body_lines(body, width, state):
    return list(iter_body_lines(body, width, state)) or [Text("")]


def _is_ultra(state):
    return bool(getattr(state, "ultra", False))


def flame_color(pos, frame):
    """Smooth molten plasma gradient stop for character position `pos` at animation `frame`."""
    n = len(ULTRA_FLAME_STOPS)
    phase = (pos * 0.22 - frame * 0.45) % n
    idx = int(phase)
    return lerp_hex(ULTRA_FLAME_STOPS[idx], ULTRA_FLAME_STOPS[(idx + 1) % n], phase - idx)


def flame_text(words, frame, *, bold=True, bg=None):
    """Render `words` with a traveling molten-gold fire wave."""
    out = Text()
    for i, ch in enumerate(words):
        out.append(ch, style=Style(color=flame_color(i, frame), bgcolor=bg, bold=bold))
    return out


def ultra_heat_f(state, now=None):
    """Playful forge temperature in °F that rises with cooking workers, traffic, and recent bursts."""
    working = sum(1 for n in state.active() if state.is_working(n))
    pulsing = state.has_active_pulse(now) if now is not None else bool(state.recent_posts or state.last_beam)
    return 4200 + working * 1850 + min(len(state.posts), 90) * 35 + (650 if pulsing else 0)


def header_text(state):
    ultra = _is_ultra(state)
    text = Text()
    if ultra:
        text.append("🔥 ", style="bold #ff5e00")
        text.append("thebees archive " if state.archived else "thebees board ", style="bold #ffd93d")
        text.append(f'"{state.room}"', style="bold #fff4cc")
        text.append(" · ", style=ULTRA_EMBER)
        text.append_text(flame_text("⚡★ ULTRA COOK ★⚡", state.frame))
    else:
        text.append("thebees archive " if state.archived else "thebees board ", style="bold")
        text.append(f'"{state.room}"', style="bold #c9d1d9")
    sep_style = ULTRA_EMBER if ultra else DIM
    if state.title and state.title != state.room:
        text.append(f" · {state.title}", style="#ffcf99" if ultra else DIM)
    text.append(f" · {plural(len(state.posts), 'post')} · ", style=sep_style)
    if state.finished():
        text.append("✓ finished", style=f"bold {GREEN}").append(" · ", style=sep_style)
    elif state.stalled:
        text.append("stalled", style=f"bold {hive.BLOCKED_HEX}").append(" · ", style=sep_style)
    text.append(plural(len(state.roster()), "member"), style=sep_style)
    usage = usage_text(
        *state.total_usage(),
        estimated=any(map(state.estimated, state.roster())),
        partial=any(map(state.partial, state.roster())),
    )
    if usage:
        text.append(" · " + usage, style=sep_style)
    if state.archived:
        text.append(" · ", style=sep_style).append("[read-only]", style=GOLD)
    return text


def ultra_banner(state, width, now=None, *, compact=False):
    """Animated molten overdrive marquee + live forge telemetry shown while ULTRA COOK is live."""
    width = max(width, 20)
    frame = state.frame
    bg_top = "#240a04"
    bg_sub = "#1a0704"
    if width >= 78:
        core = "  🔥⚡  U L T R A   C O O K   +   M E G A   S W A R M  ⚡🔥  "
    elif width >= 46:
        core = "  🔥⚡ ULTRA COOK + MEGA SWARM ⚡🔥  "
    else:
        core = " 🔥 ULTRA COOK 🔥 "
    core_w = cell_len(core)
    wing = max((width - core_w) // 2, 0)
    eq_chars = "▁▂▃▄▅▆▇█"
    left_wing = Text()
    right_wing = Text()
    for i in range(wing):
        if i >= wing - 4:
            ch = "░▒▓█"[i - (wing - 4)]
        else:
            lvl = int((0.5 + 0.5 * math.sin((i * 0.7) + frame * 0.8)) * (len(eq_chars) - 1))
            ch = eq_chars[lvl]
        left_wing.append(ch, style=Style(color=flame_color(i, frame), bgcolor=bg_top, bold=True))
    right_pad = max(width - core_w - wing, 0)
    for i in range(right_pad):
        if i < 4:
            ch = "█▓▒░"[i]
        else:
            lvl = int((0.5 + 0.5 * math.sin(((right_pad - i) * 0.7) + frame * 0.8)) * (len(eq_chars) - 1))
            ch = eq_chars[lvl]
        right_wing.append(ch, style=Style(color=flame_color(wing + core_w + i, frame), bgcolor=bg_top, bold=True))
    line1 = Text()
    line1.append_text(left_wing)
    line1.append_text(flame_text(core, frame, bold=True, bg=bg_top))
    line1.append_text(right_wing)
    line1 = fit(line1, width)
    line1.stylize(f"on {bg_top}")
    if compact or width < 56:
        return line1

    working = sum(1 for n in state.active() if state.is_working(n))
    total = len(state.active())
    temp_f = ultra_heat_f(state, now)
    heat_frac = clamp((temp_f - 3500) / 8500.0, 0.2, 1.0)
    gauge_w = 10
    filled = max(1, min(gauge_w, round(heat_frac * gauge_w)))
    line2 = Text("  HEAT [", style=Style(color="#ff9e4a", bgcolor=bg_sub, bold=True))
    for i in range(gauge_w):
        if i < filled:
            line2.append("█", style=Style(color=flame_color(i * 2, frame), bgcolor=bg_sub, bold=True))
        else:
            line2.append("░", style=Style(color="#4a1d10", bgcolor=bg_sub))
    temp_label = f"{temp_f:,}°F OVERDRIVE" if temp_f > 9000 else f"{temp_f:,}°F"
    line2.append("] ", style=Style(color="#ff9e4a", bgcolor=bg_sub, bold=True))
    line2.append(temp_label, style=Style(color="#fff2a6" if temp_f > 9000 else "#ffd166", bgcolor=bg_sub, bold=True))
    line2.append("  ·  ", style=Style(color=ULTRA_EMBER, bgcolor=bg_sub))
    cook_style = Style(color="#ff7b29" if working else ULTRA_EMBER, bgcolor=bg_sub, bold=bool(working))
    line2.append(f"🔥 {working}/{total} COOKING", style=cook_style)
    motto = ULTRA_MOTTOS[(frame // 10) % len(ULTRA_MOTTOS)]
    if line2.cell_len + 5 + cell_len(motto) + 2 <= width:
        line2.append("  ·  ", style=Style(color=ULTRA_EMBER, bgcolor=bg_sub))
        line2.append(f"⚡ {motto}", style=Style(color="#ffd93d", bgcolor=bg_sub, bold=True))
    line2 = fit(line2, width)
    if line2.cell_len < width:
        line2.append(" " * (width - line2.cell_len), style=Style(bgcolor=bg_sub))
    line2.stylize(f"on {bg_sub}")
    return Text("\n").join([line1, line2])


def mission_banner(state, now=None):
    ultra = _is_ultra(state)
    lead = (
        ("  👑🔥 ULTRA COOK COMPLETE — SWARM ASCENDED 🔥👑", "bold #ffe066")
        if ultra
        else ("  ✓ MISSION COMPLETE", f"bold {GREEN}")
    )
    plain_parts = [
        lead,
        (f" · {plural(len(state.posts), 'post')} · {plural(len(state.roster()), 'member')}", "#fff1d0" if ultra else "#c9d1d9"),
    ]
    dur = mission_duration(state.posts)
    if dur:
        plain_parts.append((f" · {dur}", DIM))
    usage = usage_text(
        *state.total_usage(),
        estimated=any(map(state.estimated, state.roster())),
        partial=any(map(state.partial, state.roster())),
    )
    if usage:
        plain_parts.append((f" · {usage}", GOLD))
    text = Text()
    for part, style in plain_parts:
        text.append(part, style=style)
    if now is not None and state.finished_at is not None:
        elapsed = now - state.finished_at
        if 0 <= elapsed < SHIMMER_SECONDS:
            length = len(text.plain)
            center = ease_out(elapsed / SHIMMER_SECONDS) * (length + 8) - 4
            for i in range(length):
                dist = abs(i - center)
                if dist < 4.5:
                    intensity = 1.0 - dist / 4.5
                    glow = lerp_hex(GOLD, "#ffffff", intensity)
                    text.stylize(Style(color=glow, bold=True), i, i + 1)
    return text


def overview_desired_rows(state):
    groups = state.overview_groups()
    has_goal = bool(state.goal or state.goal_subtitle)
    if not groups and not has_goal:
        return 0
    return 1 + int(has_goal) + len(groups)


def _overview_member_color(state, name, *, ultra=False):
    if state.verified(name):
        return GREEN
    status = state.status(name)
    if status == "working":
        return "#ff9e00" if ultra else BLUE
    if status == "blocked":
        return hive.BLOCKED_HEX
    if status == "gone":
        return GONE_STYLE
    return OVERVIEW_ULTRA_IDLE_BAR if ultra else OVERVIEW_IDLE_BAR


def overview_bar(state, members, col_w, *, ultra=False):
    """Segmented per-member progress bar padded to `col_w` cells."""
    bar = Text()
    if len(members) <= col_w:
        for name in members:
            bar.append(OVERVIEW_BAR_CHAR, style=_overview_member_color(state, name, ultra=ultra))
        if len(members) < col_w:
            bar.append(" " * (col_w - len(members)))
        return bar
    # Proportionally map large groups into `col_w` cells without dropping any active state bucket.
    buckets = [
        (sum(1 for m in members if state.verified(m)), GREEN),
        (sum(1 for m in members if not state.verified(m) and state.status(m) == "working"), "#ff9e00" if ultra else BLUE),
        (sum(1 for m in members if not state.verified(m) and state.status(m) == "blocked"), hive.BLOCKED_HEX),
        (sum(1 for m in members if not state.verified(m) and state.status(m) == "gone"), GONE_STYLE),
        (sum(1 for m in members if not state.verified(m) and state.status(m) == "waiting"),
         OVERVIEW_ULTRA_IDLE_BAR if ultra else OVERVIEW_IDLE_BAR),
    ]
    non_zero = [(i, count, color) for i, (count, color) in enumerate(buckets) if count > 0]
    total = len(members)
    if col_w >= len(non_zero):
        alloc = {i: 1 for i, _, _ in non_zero}
        rem = col_w - len(non_zero)
        raw = [(i, (count / total) * rem) for i, count, _ in non_zero]
        for i, share in raw:
            alloc[i] += int(share)
        left = col_w - sum(alloc.values())
        for i, _ in sorted(raw, key=lambda item: item[1] - int(item[1]), reverse=True)[:left]:
            alloc[i] += 1
    else:
        alloc = {}
        for i, _, _ in sorted(non_zero, key=lambda item: item[1], reverse=True)[:col_w]:
            alloc[i] = 1
    for i, _, color in non_zero:
        cells = alloc.get(i, 0)
        if cells:
            bar.append(OVERVIEW_BAR_CHAR * cells, style=color)
    return bar


def _overview_dot(state, members, *, ultra=False):
    done = sum(1 for m in members if state.verified(m))
    if members and done == len(members):
        return "● ", GREEN
    pending = [m for m in members if not state.verified(m)]
    statuses = {state.status(m) for m in pending}
    if "blocked" in statuses:
        return "● ", hive.BLOCKED_HEX
    if "working" in statuses:
        return "● ", "#ff9e00" if ultra else BLUE
    if "gone" in statuses:
        return "● ", GONE_STYLE
    return "○ ", ULTRA_EMBER if ultra else DIM


def overview_group_status(state, group, rem_width, *, ultra=False):
    if rem_width <= 0:
        return Text("")
    dim = ULTRA_EMBER if ultra else DIM
    done = sum(1 for m in group.members if state.verified(m))
    if group.members and done == len(group.members):
        return fit(Text("done", style=dim), rem_width)
    pending = [m for m in group.members if not state.verified(m)]
    working = [m for m in pending if state.status(m) == "working"]
    blocked = [m for m in pending if state.status(m) == "blocked"]
    gone = [m for m in pending if state.status(m) == "gone"]
    waiting = [m for m in pending if state.status(m) == "waiting"]
    out = Text()
    worker_style = "#ffbe2e" if ultra else OVERVIEW_WORKER_STYLE

    def add_group(names, style, suffix):
        if not names:
            return
        if out.plain:
            out.append(" · ", style=dim)
        for idx, name in enumerate(names):
            if idx:
                out.append(", ", style=dim)
            out.append(name, style=style)
        out.append(f" {suffix}", style=dim)

    add_group(working, worker_style, "cooking" if ultra else "working")
    add_group(blocked, hive.BLOCKED_HEX, "blocked")
    add_group(gone, GONE_STYLE, "gone")
    if not out.plain and waiting:
        if len(waiting) <= 2:
            add_group(waiting, dim, "waiting")
        else:
            out.append(f"{len(waiting)} waiting", style=dim)
    if out.cell_len > rem_width:
        out.truncate(rem_width, overflow="ellipsis")
    return out


def overview_member_for_group(state, members):
    """Pick the most actionable member in a clicked Overview track (working > blocked > gone > waiting > first)."""
    if not members:
        return None
    pending = [m for m in members if not state.verified(m)]
    for wanted in ("working", "blocked", "gone", "waiting"):
        hit = next((m for m in pending if state.status(m) == wanted), None)
        if hit is not None:
            return hit
    active = [m for m in members if m in state.active()]
    return active[0] if active else members[0]


def overview_view(state, width, max_rows=None):
    """Render the Overview section (header, optional goal+subtitle, and per-track progress bars).

    Returns `(Text, row_targets)` where `row_targets[i]` is the tuple of member names for track row `i`, or `None`
    for non-track rows (header, goal, overflow summary). Returns `(None, [])` when nothing is shown.
    """
    width = max(width, 10)
    groups = state.overview_groups()
    has_goal = bool(state.goal or state.goal_subtitle)
    if not groups and not has_goal:
        return None, []
    if max_rows is not None and max_rows < 2:
        return None, []

    ultra = _is_ultra(state)
    dim = ULTRA_EMBER if ultra else DIM
    bright = "#fff4cc" if ultra else "#e6edf3"
    total = sum(len(g.members) for g in groups)
    done = sum(1 for g in groups for m in g.members if state.verified(m))

    header = Text("🔥 Overview", style=f"bold {ULTRA_GOLD}") if ultra else Text("Overview", style=f"bold {bright}")
    if total:
        done_style = ("#ffd93d" if ultra else "#7ee787") if done == total else dim
        header.append(" · ", style=dim)
        header.append(f"{done} of {plural(total, 'task')} done", style=done_style)
    header = fit(header, width)
    lines = [header]
    targets = [None]

    if has_goal:
        goal_line = Text("  ")
        avail = max(width - 2, 1)
        if state.goal and state.goal_subtitle:
            head_w = cell_len(state.goal)
            if head_w + 3 < avail:
                goal_line.append(state.goal, style=f"bold {bright}")
                goal_line.append("  ")
                sub_w = avail - head_w - 2
                goal_line.append(hive.clip(state.goal_subtitle, sub_w), style="#ffcf99" if ultra else dim)
            else:
                goal_line.append(hive.clip(state.goal, avail), style=f"bold {bright}")
        elif state.goal:
            goal_line.append(hive.clip(state.goal, avail), style=f"bold {bright}")
        else:
            goal_line.append(hive.clip(state.goal_subtitle, avail), style="#ffcf99" if ultra else dim)
        lines.append(fit(goal_line, width))
        targets.append(None)

    if not groups:
        return Text("\n").join(lines), targets

    avail_group_rows = len(groups) if max_rows is None else max(max_rows - len(lines), 0)
    if avail_group_rows == 0:
        return Text("\n").join(lines), targets
    hidden = []
    if len(groups) > avail_group_rows:
        if avail_group_rows == 1:
            shown_groups, hidden = [], groups
        else:
            shown_groups, hidden = groups[: avail_group_rows - 1], groups[avail_group_rows - 1 :]
    else:
        shown_groups = groups

    max_name = max(cell_len(g.title) for g in groups)
    max_bar = min(max(len(g.members) for g in groups), OVERVIEW_MAX_BAR)
    if width < 56:
        name_w = min(max(max_name, 10), max(width // 3, 10))
        bar_w = min(max_bar, 6)
        status_gap = 2
    else:
        name_w = clamp(max_name, 14, min(30, max(width // 3, 14)))
        bar_w = max(max_bar, 4)
        status_gap = 3
    ratio_w = max(len(f"{sum(state.verified(m) for m in g.members)}/{len(g.members)}") for g in groups)

    for group in shown_groups:
        g_done = sum(1 for m in group.members if state.verified(m))
        g_total = len(group.members)
        dot, dot_style = _overview_dot(state, group.members, ultra=ultra)
        row = Text("  ")
        row.append(dot, style=dot_style)
        clipped = hive.clip(group.title, name_w)
        pad_name = " " * max(name_w - cell_len(clipped), 0)
        name_style = ("#f5e6d8" if ultra else "#c9d1d9") if g_done == g_total else bright
        row.append(clipped + pad_name, style=name_style)
        row.append("  ")
        row.append_text(overview_bar(state, group.members, bar_w, ultra=ultra))
        row.append("  ")
        row.append(f"{g_done}/{g_total}".rjust(ratio_w), style=dim)
        rem = width - row.cell_len - status_gap
        if rem > 0:
            row.append(" " * status_gap)
            row.append_text(overview_group_status(state, group, rem, ultra=ultra))
        lines.append(fit(row, width))
        targets.append(group.members)

    if hidden:
        rem_done = sum(1 for g in hidden for m in g.members if state.verified(m))
        rem_total = sum(len(g.members) for g in hidden)
        more = Text(
            f"  +{plural(len(hidden), 'more track')} ({rem_done}/{rem_total} done)",
            style=dim,
        )
        lines.append(fit(more, width))
        targets.append(None)

    return Text("\n").join(lines), targets


def comms_bus_view(state, width, now):
    """1-line animated signal bus between Roster and Posts."""
    width = max(width, 20)
    ultra = _is_ultra(state)
    rail_hex = ULTRA_RAIL_HEX if ultra else RAIL_HEX
    if state.last_beam and (now - state.last_beam[2]) < BEAM_SECONDS:
        sender, to, ts = state.last_beam
        progress = ease_out((now - ts) / BEAM_SECONDS)
        fade = 1.0 - clamp((now - ts) / BEAM_SECONDS, 0.0, 1.0) ** 2
        s_color = state.color(sender)
        first_to = to.split(",")[0]
        r_name = first_to[1:] if first_to.startswith("@") else first_to
        r_color = state.color(r_name) if state.knows(r_name) else (ULTRA_GOLD if ultra else BLUE)

        label = Text("⚡ " if ultra else " ", style="bold #ffd93d" if ultra else "")
        label.append(ellipsize(sender, 14), style=Style(color=s_color, bold=True))
        label.append(" 🔥▸ " if ultra else " ▸ ", style=lerp_hex(rail_hex, GOLD, 0.5 + 0.5 * fade))
        label.append_text(recipients_text(to, state.color, state.knows, max_width=18))
        label.append(" ")
        lbl_w = label.cell_len

        rail_w = max(width - lbl_w, 8)
        left_w = min(2, rail_w // 4)
        right_w = max(rail_w - left_w, 4)

        head_pos = int(progress * (right_w - 1))
        tail_len = 12 if ultra else 8
        right = Text()
        for i in range(right_w):
            d = head_pos - i
            if d == 0:
                head_glyph = "★" if ultra else "●"
                head_col = lerp_hex("#ffaa00" if ultra else r_color, "#ffffff", (0.8 if ultra else 0.55) * fade)
                right.append(head_glyph, style=Style(color=head_col, bold=True))
            elif 1 <= d <= tail_len:
                t = 1.0 - d / (tail_len + 1)
                if ultra:
                    ch = "▓" if d <= 2 else ("═" if d <= 6 else "━")
                    col = lerp_hex(rail_hex, lerp_hex("#ff2e00", "#ffe866", t), t * fade)
                else:
                    ch = "▸" if d <= 2 else ("═" if d <= 5 else "─")
                    col = lerp_hex(rail_hex, lerp_hex(s_color, r_color, t), t * fade)
                right.append(ch, style=col)
            else:
                right.append("═" if ultra else "─", style=rail_hex)
        out = Text(("═" if ultra else "─") * left_w, style=rail_hex)
        out.append_text(label)
        out.append_text(right)
        return fit(out, width)

    if ultra:
        working = any(state.is_working(n) for n in state.active())
        p1 = int((now * (22 if working else 8)) % width)
        p2 = int((width - 1 - (now * (17 if working else 6))) % width)
        out = Text()
        for i in range(width):
            d1 = min(abs(i - p1), width - abs(i - p1))
            d2 = min(abs(i - p2), width - abs(i - p2))
            d = min(d1, d2)
            if d <= 5:
                t = (1.0 - d / 6.0) * (0.95 if working else 0.55)
                ch = "★" if d == 0 and working else ("━" if d <= 1 else ("═" if d <= 3 else "≋"))
                col = lerp_hex(rail_hex, "#fff29e" if d == 0 else ("#ffae00" if d <= 2 else "#ff4500"), t)
                out.append(ch, style=Style(color=col, bold=d <= 1))
            else:
                out.append("─", style=rail_hex)
        return out

    if any(state.is_working(n) for n in state.active()):
        pos = int((now * 14) % width)
        out = Text()
        for i in range(width):
            dist = min(abs(i - pos), width - abs(i - pos))
            if dist <= 3:
                t = (1.0 - dist / 4.0) * 0.65
                out.append("━" if dist == 0 else "─", style=lerp_hex(RAIL_HEX, BLUE, t))
            else:
                out.append("─", style=RAIL_HEX)
        return out

    return Text("─" * width, style=RAIL_HEX)


def graph_view(state, width, height, now):
    """Tactical Comms Map: directed agent-to-agent message flow + per-agent summary."""
    edges = {}
    recent_edges = set()
    for post in state.posts:
        is_recent = (now - state.recent_posts.get(post.seq, 0)) < PULSE_SECONDS
        for raw_to in post.to.split(","):
            key = (post.sender, raw_to)
            edges[key] = edges.get(key, 0) + 1
            if is_recent:
                recent_edges.add(key)

    total_edges = sum(edges.values())
    label = label_text(
        f"Comms Map · {plural(len(edges), 'route')} · {plural(len(state.posts), 'post')}",
        state.focus == "message",
    )
    if not edges:
        return label, Text("No traffic recorded yet.", style=DIM)

    ranked = sorted(edges.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))
    peak = ranked[0][1]
    name_w = min(max((len(s) for (s, _), _ in ranked), default=8), 16)
    to_w = min(max((len(t) for (_, t), _ in ranked), default=8), 16)
    bar_w = clamp(width - name_w - to_w - 22, 8, 28)
    anim_offset = state.frame % max(bar_w, 1)

    lines = [Text("Top routes", style=f"bold {BLUE}")]
    for (sender, target), count in ranked:
        s_col = state.color(sender)
        t_name = target[1:] if target.startswith("@") else target
        t_col = state.color(t_name) if state.knows(t_name) else DIM
        filled = max(int(round(count / peak * bar_w)), 2)
        active = (sender, target) in recent_edges
        row = Text("  ")
        row.append(f"{ellipsize(sender, name_w):<{name_w}}  ", style=Style(color=s_col, bold=True))
        for i in range(filled - 1):
            is_pulse = active and (i == anim_offset % max(filled - 1, 1))
            if is_pulse:
                row.append("▸", style=Style(color=GOLD, bold=True))
            else:
                row.append("━", style=lerp_hex(s_col, t_col if t_col != DIM else s_col, i / max(filled - 1, 1)))
        row.append("▸", style=Style(color=t_col if t_col != DIM else s_col, bold=True))
        row.append(" " * max(bar_w - filled, 0))
        pct = int(round(count * 100 / max(total_edges, 1)))
        row.append(f"  {count:>3}  ", style="bold #c9d1d9")
        row.append(f"{ellipsize(target, to_w):<{to_w}}", style=t_col)
        row.append(f"  {pct:>2}%", style=DIM)
        if active:
            row.append("  ⚡", style=GOLD)
        lines.append(fit(row, width))

    lines.append(Text(""))
    lines.append(Text("Unit activity", style=f"bold {BLUE}"))
    post_counts = {}
    for post in state.posts:
        post_counts[post.sender] = post_counts.get(post.sender, 0) + 1
    for name in state.roster():
        sent = post_counts.get(name, 0)
        tokens, cost, _ = state.member_usage(name)
        usage = usage_text(tokens, cost, estimated=state.estimated(name), partial=state.partial(name))
        share = state.member_budget_share(name)
        row = Text("  ")
        row.append(f"{ellipsize(name, name_w):<{name_w}}  ", style=Style(color=state.color(name), bold=True))
        row.append(f"{plural(sent, 'post'):<10}", style="#c9d1d9")
        if share is not None:
            row.append_text(budget_bar(share, state.color(name), width=10))
            row.append("  ")
        if usage:
            row.append(usage, style=DIM)
        lines.append(fit(row, width))

    state.graph_top = clamp(state.graph_top, 0, max(len(lines) - height, 0))
    top = state.graph_top
    return label, Text("\n").join(lines[top:top + height])


def label_text(label, focused, *, ultra=False):
    if ultra:
        return Text(label, style=f"bold {ULTRA_GOLD}" if focused else ULTRA_EMBER)
    return Text(label, style=f"bold {BLUE}" if focused else DIM)


def roster_label(state):
    ultra = _is_ultra(state)
    kind = ("🔥 ULTRA HIVE" if state.hive_shown else "🔥 ULTRA ROSTER") if ultra else ("Hive" if state.hive_shown else "Roster")
    label = f"{kind} · {plural(len(state.active()), 'member')}, {state.waiting_count()} waiting"
    if state.hive_shown and state.retired():
        label += f", {len(state.retired())} retired"
    if state.view == "hive" and not state.hive_shown and state.loaded:
        label += " · window too small for the hive"
    if state.common_model():
        label += f" · all on {state.common_model()}"
    return label_text(label, state.focus == "roster", ultra=ultra)


def status_text(state, name, now):
    ultra = _is_ultra(state)
    status = state.status(name)
    if status == "blocked":
        return Text(f"{hive.BLOCKED_GLYPH} blocked", style=f"bold {hive.BLOCKED_HEX}")
    if now - state.recent_speakers.get(name, 0) < PULSE_SECONDS:
        p = ease_out((now - state.recent_speakers[name]) / PULSE_SECONDS)
        if ultra:
            return Text("⚡ FIRED", style=Style(color=lerp_hex("#fff28c", state.color(name), p), bold=True))
        return Text("▸ posted", style=Style(color=lerp_hex("#7ee787", state.color(name), p), bold=True))
    if status == "gone":
        return Text("✕ gone", style=GONE_STYLE)
    if status == "retired":
        return Text("○ retired", style=DIM)
    age = since(state.info(name).get("state_at"), now)
    suffix = f" {age}" if age else ""
    if status == "working":
        breath = 0.5 + 0.5 * math.sin((state.frame + member_hash(name) % 4) * 0.7)
        spinner = SPINNER_FRAMES[state.frame % len(SPINNER_FRAMES)]
        if ultra:
            hot = flame_color(member_hash(name) % 7, state.frame)
            return Text("🔥 COOKING", style=Style(color=hot, bold=True)).append(suffix, style=ULTRA_EMBER).append(f" {spinner}", style=Style(color="#ffe066", bold=True))
        dot_color = lerp_hex(GREEN, "#7ee787", breath)
        return Text("● working", style=dot_color).append(suffix, style=DIM).append(f" {spinner}", style=dot_color)
    return Text("○ waiting" + suffix, style=ULTRA_EMBER if ultra else DIM)


def name_line(state, name, colw, show_glyph=True, slot=None):
    ultra = _is_ultra(state)
    color = DIM if state.status(name) == "gone" else state.color(name)
    tokens, cost, _ = state.member_usage(name)
    right = usage_text(tokens, cost, estimated=state.estimated(name), partial=state.partial(name))
    if state.is_coordinator(name):
        crown = " ♛🔥" if ultra else " ♛"
    elif ultra and state.is_working(name):
        crown = " ⚡"
    else:
        crown = ""
    show_slot = slot is not None and 1 <= slot <= 9 and colw >= 16
    lead_w = (2 if show_glyph else 0) + (2 if show_slot else 0)
    room = colw - lead_w - cell_len(crown) - (len(right) + 1 if right else 0)
    head = Text()
    if show_slot:
        head.append(f"{slot} ", style=ULTRA_EMBER if ultra else DIM)
    if show_glyph:
        head.append(state.glyph(name) + " ", style=color)
    head.append(ellipsize(name, max(room, 4)), style=Style(color=color, bold=True))
    head.append(crown, style=f"bold {ULTRA_GOLD}" if ultra else GOLD)
    if right:
        gap = max(colw - head.cell_len - len(right), 1)
        head.append(" " * gap).append(right, style=ULTRA_EMBER if ultra else DIM)
    return head


def runtime_text(info, width):
    """The short model name, the lens it reviews through and the seat it runs on, such as
    `opus-5-5 · pentester (claude-sigint)`, dropping the seat and then the lens as the card narrows."""
    model, harness, lens = info.get("model"), info.get("harness"), info.get("lens")
    if not model:
        return ellipsize(" · ".join(filter(None, (lens, harness))) if lens else harness or "-", width)
    short = model.rsplit("/", 1)[-1].removeprefix("claude-")
    named = f"{short} · {lens}" if lens else short
    for text in (f"{named} ({harness})" if harness else named, named, f"{short} ({harness})" if harness else short):
        if cell_len(text) <= width:
            return text
    return ellipsize(short, width)


def card_lines(state, name, colw, selected, now, slot=None):
    ultra = _is_ultra(state)
    info = state.info(name)
    show_avatar = colw >= AVATAR_MIN_COLW
    text_w = colw - AVATAR_WIDTH - 1 if show_avatar else colw
    pad = "" if show_avatar else "  "
    avail = text_w if show_avatar else max(text_w - 3, 4)
    status = Text(pad).append_text(status_text(state, name, now))
    share = state.member_budget_share(name)
    if share is not None and text_w >= 18:
        bar = budget_bar(share, "#ff9e00" if ultra else state.color(name))
        gap = text_w - status.cell_len - BUDGET_BAR_WIDTH
        if gap >= 1:
            status.append(" " * gap).append_text(bar)
    runtime = Text(pad + runtime_text(info, avail), style=ULTRA_EMBER if ultra else DIM)
    doing = Text(pad + ellipsize(state.doing(name), avail), style="italic #e09f70" if ultra else DOING_STYLE)
    body = [
        fit(line, text_w)
        for line in (name_line(state, name, text_w, show_glyph=not show_avatar, slot=slot), status, runtime, doing)
    ]
    if show_avatar:
        sprite = avatar_lines(state, name, state.frame, now=now)
        lines = [fit(Text().append_text(sprite[i]).append(" ").append_text(body[i]), colw) for i in range(CARD_LINES)]
    else:
        lines = body
    pulse_ts = state.recent_speakers.get(name, 0)
    pulsing = (now - pulse_ts) < PULSE_SECONDS
    if selected:
        if ultra:
            bg = ULTRA_SELECTED_BG if state.focus == "roster" else ULTRA_UNFOCUSED_BG
        else:
            bg = SELECTED_BG if state.focus == "roster" else UNFOCUSED_BG
        for line in lines:
            line.stylize(bg)
    elif pulsing:
        fade = 1.0 - ease_out((now - pulse_ts) / PULSE_SECONDS)
        base_bg = ULTRA_BG_HEX if ultra else BG_HEX
        pulse_col = "#ff9e00" if ultra else state.color(name)
        bg = f"on {lerp_hex(base_bg, pulse_col, (0.34 if ultra else 0.24) * fade)}"
        for line in lines:
            line.stylize(bg)
    elif ultra and state.is_working(name):
        breath = 0.5 + 0.5 * math.sin((state.frame + member_hash(name) % 7) * 0.55)
        bg = f"on {lerp_hex(ULTRA_BG_HEX, '#381205', 0.35 + 0.65 * breath)}"
        for line in lines:
            line.stylize(bg)
    return lines


def card_width(width):
    return max((width - (CARD_COLUMNS - 1) * 2) // CARD_COLUMNS, 8)


def card_at(state, width, x, y):
    """The member whose card covers content cell (x, y) of the roster pane, or None for gaps and blank space."""
    colw = card_width(width)
    col, dx = divmod(x, colw + 2)
    row, dy = divmod(y, CARD_LINES + 1)
    if col >= CARD_COLUMNS or dx >= colw or row >= state.roster_rows or dy >= CARD_LINES:
        return None
    names = state.active()
    index = (state.roster_top + row) * CARD_COLUMNS + col
    return names[index] if index < len(names) else None


def card_rows(state, width, now):
    names = state.active()
    colw = card_width(width)
    selected = state.member_name()
    cells = [card_lines(state, n, colw, n == selected, now, slot=i + 1) for i, n in enumerate(names)]
    blank = [Text(" " * colw)] * CARD_LINES
    return [cells[i:i + CARD_COLUMNS] for i in range(0, len(cells), CARD_COLUMNS)], blank, colw


def roster_view(state, width, now):
    rows, blank, _ = card_rows(state, width, now)
    if not rows and not state.retired():
        return Text("no members yet", style=DIM)
    selected = state.member_name()
    active = state.active()
    index = (active.index(selected) if selected in active else 0) // CARD_COLUMNS
    if state.roster_rows:
        top = keep_visible(state.roster_top, index, index, state.roster_rows)
        state.roster_top = min(top, max(len(rows) - state.roster_rows, 0))
    lines = []
    for row in rows[state.roster_top:state.roster_top + state.roster_rows]:
        row = row + [blank] * (CARD_COLUMNS - len(row))
        lines.extend(Text("  ").join(cell[i] for cell in row) for i in range(CARD_LINES))
        lines.append(Text(""))
    lines.extend(retired_lines(state, width))
    return Text("\n").join(lines[:-1] if not state.retired() else lines)


def retired_lines(state, width):
    names = state.retired()
    if not names:
        return []
    line = f"Retired ({len(names)}): " + ", ".join(names)
    return [Text(ellipsize(line, width), style=DIM)]


def detail_field(label, value):
    return Text(f"{label:<{DETAIL_LABEL}}", style=DIM).append(value or "-")


def hive_detail(state, width, now):
    """One line on the selected member. The hive needs the rows that the full detail would take."""
    name = state.member_name()
    if name is None:
        return Text("")
    line = Text(name, style=Style(color=state.color(name), bold=True))
    line.append(" ").append_text(status_text(state, name, now))
    line.append(f" · {runtime_text(state.info(name), 40)}", style=DIM)
    if state.doing(name):
        line.append(f" · {state.doing(name)}", style=DOING_STYLE)
    return fit(line, max(width, 1))


def steady_detail(state, width, now):
    """The selected member's detail. While browsing, one row a field and always DETAIL_ROWS, so nothing below moves."""
    shown = detail_view(state, width, now)
    if not state.browsing:
        return shown
    rows = [row for row in shown.split("\n", allow_blank=True) if row.plain[:DETAIL_LABEL].strip()][:DETAIL_ROWS]
    for row in rows:
        row.truncate(max(width, 1), overflow="ellipsis")
    return Text("\n").join(rows + [Text("")] * (DETAIL_ROWS - len(rows)))


def detail_view(state, width, now):
    name = state.member_name()
    if name is None:
        return Text("")
    info = state.info(name)
    head = Text()
    head.append(state.glyph(name) + " ", style=state.color(name))
    head.append(name, style=Style(color=state.color(name), bold=True))
    lines = [
        head,
        detail_field("role", " · ".join(filter(None, (info.get("role"), info.get("lens")))) or None),
        detail_field("model", info.get("model")),
        detail_field("harness", info.get("harness")),
        detail_field("conversation", info.get("conversation")),
    ]
    lines.extend(wrapped_field("workspace", info.get("workspace"), width))
    lines.append(detail_field("state", state_line(state, name, now)))
    lines.extend(wrapped_field("doing", state.doing(name), width))
    lines.extend(optional_fields(info))
    lines.append(detail_field("last post", last_post_text(state, name, now)))
    return Text("\n").join(lines)


def state_line(state, name, now):
    status = state.status(name)
    age = since(state.info(name).get("state_at"), now)
    return f"{status} since {age} ago" if age and status not in ("gone", "retired") else status


def optional_fields(info):
    lines = []
    if info.get("groups"):
        lines.append(detail_field("groups", " ".join("@" + g for g in info["groups"])))
    usage = usage_detail(info)
    if usage:
        lines.append(detail_field("usage", usage))
    return lines


def usage_detail(info):
    parts = []
    if info.get("tokens_in") is not None or info.get("tokens_out") is not None:
        parts.append(
            f"in {short_count(to_number(info.get('tokens_in')))} / "
            f"out {short_count(to_number(info.get('tokens_out')))}"
        )
    if to_number(info.get("tokens_cached")):
        parts.append(f"cached {short_count(to_number(info.get('tokens_cached')))}")
    if info.get("turns") is not None:
        parts.append(plural(to_number(info.get("turns")), "turn"))
    unknown = to_number(info.get("cost_unknown_tokens"))
    if info.get("cost_usd") is not None:
        about = "~" if info.get("cost_estimated") else ""
        plus = f"+ ({short_count(unknown)} unpriced)" if unknown else ""
        parts.append(f"{about}${to_number(info.get('cost_usd'), float):.2f}{plus}")
    elif unknown:
        parts.append(f"unpriced ({short_count(unknown)} tok)")
    return " · ".join(parts)


def wrapped_field(label, value, width):
    pieces = textwrap.wrap(value or "-", max(width - DETAIL_LABEL, 10), break_long_words=True, break_on_hyphens=False) or ["-"]
    return [detail_field(label if i == 0 else "", piece) for i, piece in enumerate(pieces)]


def last_post_text(state, name, now):
    post = state.last_post_of(name)
    return f"#{post.seq}, {ago(post.ms, now)}" if post else "none"


def posts_label(state):
    ultra = _is_ultra(state)
    prefix = "🔥 ULTRA POSTS" if ultra else "Posts"
    label = f"{prefix} · {len(state.posts)} total"
    if state.filter is not None:
        label += f" · sender: {state.filter} ({len(state.visible())})"
    if state.thread_seqs is not None:
        label += f" · thread ({len(state.visible())})"
    if state.search_query:
        matches = state.matching_indices()
        label += f" · /{state.search_query} ({len(matches)} match{'es' if len(matches) != 1 else ''})"
    if state.post_rows:
        label += " · rows {}-{} of {}".format(*state.post_rows)
    out = label_text(label, state.focus == "posts", ultra=ultra)
    sep_style = ULTRA_EMBER if ultra else DIM
    if not state.archived:
        out.append(" · ", style=sep_style)
        on_style = ULTRA_GOLD if ultra else GREEN
        out.append(f"[follow: {'on' if state.follow else 'off'}]", style=on_style if state.follow else sep_style)
    spark = sparkline_text(state.posts)
    if spark.plain:
        out.append(" · ", style=sep_style).append_text(spark)
    dur = mission_duration(state.posts)
    if dur:
        out.append(f" · {dur}", style=sep_style)
    if state.bell:
        out.append(" · [bell]", style=GOLD)
    return out


def post_row(post, state, widths, selected, focused):
    ultra = _is_ultra(state)
    seq_w, cell_w, stamp_w, width, now = widths
    pulse_ts = state.recent_posts.get(post.seq, 0)
    pulsing = (now - pulse_ts) < PULSE_SECONDS
    fade = 1.0 - ease_out((now - pulse_ts) / PULSE_SECONDS) if pulsing else 0.0
    muted = ULTRA_EMBER if ultra else DIM
    row = Text()
    if selected:
        if ultra:
            row.append("▸ " if focused else "> ", style=f"bold {ULTRA_GOLD}" if focused else muted)
        else:
            row.append("> ", style=("bold " + GREEN) if focused else DIM)
    elif pulsing:
        row.append("⚡" if ultra else "▸ ", style=Style(color=lerp_hex(muted, GOLD, fade), bold=True))
    else:
        row.append("  ", style=muted)
    seq_style = Style(color=lerp_hex(muted, GOLD, fade), bold=fade > 0.35) if pulsing else muted
    row.append(f"#{post.seq:<{seq_w}}  ", style=seq_style)
    row.append(f"{fmt_when(post.ms, now):<{stamp_w}}  ", style=muted)
    row.append_text(fit(sender_cell(post, state, cell_w), cell_w))
    row.append("  ")
    if post.reply_to:
        row.append("↳ ", style=muted)
    tag = kind_tag(post.kind)
    if tag:
        row.append_text(tag).append(" ")
    first = post.body.strip().split("\n", 1)[0]
    snippet = style_inline(first, state)
    if state.search_query:
        highlight_query(snippet, state.search_query)
    row.append_text(snippet)
    fit(row, width)
    if selected:
        if ultra:
            row.stylize(ULTRA_SELECTED_BG if focused else ULTRA_UNFOCUSED_BG)
        else:
            row.stylize(SELECTED_BG if focused else UNFOCUSED_BG)
    elif pulsing:
        base_bg = ULTRA_BG_HEX if ultra else BG_HEX
        pcol = "#ff8c00" if ultra else state.color(post.sender)
        row.stylize(f"on {lerp_hex(base_bg, pcol, (0.30 if ultra else 0.22) * fade)}")
    return row


def natural_cell_width(post):
    return len(post.sender) + (3 + len(post.to) if post.to != "all" else 0)


def sender_cell(post, state, cell_w):
    cell = Text()
    sender = post.sender
    if post.to == "all":
        return cell.append(ellipsize(sender, cell_w), style=Style(color=state.color(sender), bold=True))
    room = cell_w - 3 - len(sender)
    if room < MIN_RECIPIENT_WIDTH:
        sender = ellipsize(sender, max(cell_w - 3 - MIN_RECIPIENT_WIDTH, 1))
        room = cell_w - 3 - len(sender)
    cell.append(sender, style=Style(color=state.color(post.sender), bold=True))
    cell.append(" → ", style=DIM)
    cell.append_text(recipients_text(post.to, state.color, state.knows, max_width=room))
    return cell


def expanded_lines(post, state, width):
    lines = body_lines(post.body.strip(), max(width - 6, 10), state)
    shown = [Text("      ").append_text(line) for line in lines[:EXPANDED_CAP]]
    if len(lines) > EXPANDED_CAP:
        shown.append(Text("      …", style=DIM))
    return shown


def posts_view(state, width, height, now):
    visible = state.visible()
    state.post_rows, state.line_seqs = None, []
    if not visible:
        return Text("no posts yet", style=DIM)
    if height <= 0:
        return Text()
    stamp_w = max(len(fmt_when(p.ms, now)) for p in (state.posts[0], state.posts[-1]))
    cell_w = min(max(natural_cell_width(p) for p in state.posts), SENDER_CELL_WIDTH)
    widths = (len(str(len(state.posts))), cell_w, stamp_w, width, now)
    focused = state.focus == "posts"
    details = {p.seq: expanded_lines(p, state, width) for p in visible if p.seq in state.expanded}
    starts = []
    for post in visible:
        starts.append(len(state.line_seqs))
        state.line_seqs.extend([post.seq] * (1 + len(details.get(post.seq, ()))))
    ends = [*starts[1:], len(state.line_seqs)]
    top = keep_visible(state.post_top, starts[state.sel], ends[state.sel] - 1, height)
    state.post_top = min(top, max(len(state.line_seqs) - height, 0))
    top, bottom = state.post_top, state.post_top + height
    shown = [i + 1 for i, start in enumerate(starts) if top <= start < bottom]
    if len(shown) < len(visible):
        state.post_rows = (shown[0], shown[-1], len(visible))
    lines = []
    for index, post in enumerate(visible):
        start = starts[index]
        if ends[index] <= top or start >= bottom:
            continue
        rows = [post_row(post, state, widths, index == state.sel, focused), *details.get(post.seq, ())]
        lines.extend(rows[max(top - start, 0):bottom - start])
    return Text("\n").join(lines)


def post_index_at(state, y):
    """Index into the visible posts of the one drawn on content row `y` of the posts pane."""
    line = state.post_top + y
    if not 0 <= line < len(state.line_seqs):
        return None
    seq = state.line_seqs[line]
    return next((i for i, post in enumerate(state.visible()) if post.seq == seq), None)


def read_log_tail(path):
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    with open(path, "rb") as handle:
        start = max(handle.seek(0, os.SEEK_END) - LOG_TAIL_BYTES, 0)
        handle.seek(start)
        lines = handle.read(LOG_TAIL_BYTES).decode("utf-8", "replace").split("\n")
    if lines[-1] == "":
        lines.pop()
    if start and len(lines) > 1:
        del lines[0]
    return [line.removesuffix("\r") for line in lines[-LOG_TAIL_LINES:]]


def log_rows(path, room, name, width):
    """The log tail as escaped, wrapped rows.

    Rooms and members read from Redis may predate CLI validation. One that is not a plain id, or a room that is a
    dot directory, never reaches the filesystem.
    """
    try:
        if room in (".", "..") or name in (".", ".."):
            raise FileNotFoundError(path)
        store.ident(room)
        store.ident(name)
        lines = read_log_tail(path)
        if not lines:
            lines = [f"(waiting for output from {name})"]
    except (argparse.ArgumentTypeError, FileNotFoundError):
        lines = [f"(no log file at {path})"]
    except OSError as exc:
        lines = [f"(cannot read log file at {path}: {exc.strerror})"]
    return [row for line in lines for row in Text(clean(line)).wrap(CONSOLE, width) or [Text("")]]


def log_view(state, width, height):
    """Pinned to the tail until scrolled up; the lines then hold still so new output cannot move them."""
    name = state.member_name()
    if name is None:
        return label_text("Log · none", state.focus == "message"), Text("")
    path = os.path.join(store.state_root(), state.room, f"{name}.log")
    if name != state.log_name:
        state.log_name, state.log_top = name, None
    if state.log_top is None or state.log_width != width:
        state.log_lines, state.log_width = log_rows(path, state.room, name, width), width
    total = len(state.log_lines)
    state.log_max = max(total - height, 0)
    if state.log_top is not None and state.log_top >= state.log_max:
        state.log_top = None
    top = state.log_max if state.log_top is None else state.log_top
    label = label_text(f"Log · {name}", state.focus == "message")
    label.append(f" · {clean(path)} · lines {min(top + 1, total)}-{min(top + height, total)} of {total}")
    return label, Text("\n").join(state.log_lines[top:top + height])


def message_lines(state, post, width):
    members, key, lines = state.wrapped_message
    wanted = (post, width, len(state.posts))
    if members is not state.members or key != wanted:
        lines = body_lines(post.body.strip(), width, state)
        state.wrapped_message = (state.members, wanted, lines)
    return lines


def message_view(state, width, height, now):
    post = state.selected_post()
    if post is None:
        state.msg_lines = 0
        return label_text("Message · none", state.focus == "message"), Text("")
    if state.msg_seq != post.seq:
        state.msg_seq, state.msg_top = post.seq, 0
    lines = message_lines(state, post, width)
    state.msg_lines = len(lines)
    if state.search_query:
        lines = [line.copy() for line in lines]
        for line in lines:
            highlight_query(line, state.search_query)
    state.msg_top = clamp(state.msg_top, 0, max(len(lines) - height, 0))
    top = state.msg_top
    span = f"{min(top + 1, len(lines))}-{min(top + height, len(lines))}"
    label = label_text(f"Message · #{post.seq} {post.sender}", state.focus == "message", ultra=_is_ultra(state))
    tag = kind_tag(post.kind)
    if tag:
        label.append(" ").append_text(tag)
    if post.reply_to:
        label.append(f" · ↳ {post.reply_to}", style=DIM)
    label.append(f" · {hhmmss(post.ms)} · lines {span} of {len(lines)}")
    return label, Text("\n").join(lines[top:top + height])


def footer_status(state, now):
    if state.pending_finish:
        return Text(
            f'Finish hive "{clean(state.room)}" (thebees done)? press y to confirm, esc cancels',
            style=f"bold {GOLD}",
        )
    if state.pending_stop:
        return Text(
            f'Stop worker "{clean(state.pending_stop)}" (__SHUTDOWN__ + stop file)? press y to confirm, esc cancels',
            style=f"bold {GOLD}",
        )
    if state.notice and now < state.notice_until:
        return state.notice
    if state.error:
        return Text(state.error, style=ERROR_STYLE)
    if not state.loaded:
        return Text("Loading room...", style=BLUE)
    post = state.selected_post()
    if post is None:
        return Text("No posts", style=DIM)
    n = state.sel + 1
    when = f"seq #{post.seq} by {post.sender} at {hhmmss(post.ms)}, {ago(post.ms, now)}"
    return Text(f"Post {n}/{len(state.visible())} ({when})", style="#c9d1d9")


def parse_compose(line, default):
    """(recipients, body) for a compose line. Raises ArgumentTypeError when it cannot be sent as typed."""
    text = line.strip()
    head = text.split(None, 1)[0]
    if head == "/to":
        parts = text.split(None, 2)[1:]
    elif head.startswith("@"):
        parts = text.split(None, 1)
    else:
        return default, text
    if len(parts) < 2:
        raise argparse.ArgumentTypeError("add a recipient and a message: @name message, or /to a,b message")
    names = ",".join("all" if name == "@all" else name for name in parts[0].split(","))
    return store.recipients(names), parts[1]


def help_text(title, sections):
    lines = [Text(title, style="bold #c9d1d9").append(" · press ? or esc to close", style=DIM)]
    key_w = max((len(key) for _, rows in sections for key, _ in rows), default=12) + 2
    for heading, rows in sections:
        lines.append(Text(""))
        lines.append(Text(heading, style=f"bold {BLUE}"))
        for key, desc in rows:
            line = Text("  ")
            line.append(f"{key:<{key_w}}", style=f"bold {GOLD}")
            line.append(desc, style="#c9d1d9")
            lines.append(line)
    return Text("\n").join(lines)


class HelpModal(ModalScreen):
    CSS = """
    HelpModal { align: center middle; background: rgba(11, 14, 20, 0.85); }
    #help-box {
        width: auto;
        max-width: 88;
        max-height: 85%;
        background: #0d1117;
        border: round #58a6ff;
        padding: 1 2;
        overflow-y: auto;
    }
    """
    BINDINGS = [
        Binding("escape", "dismiss", "close", show=False),
        Binding("question_mark", "dismiss", "close", show=False),
        Binding("q", "dismiss", "close", show=False),
        Binding("enter", "dismiss", "close", show=False),
    ]

    def __init__(self, title, sections):
        super().__init__()
        self.help_title = title
        self.sections = sections

    def compose(self):
        yield Static(help_text(self.help_title, self.sections), id="help-box")

    def on_click(self, event):
        self.dismiss()


def settings_text(settings, selected, note):
    lines = [Text("Settings", style="bold #c9d1d9").append(" · ↑↓ choose · ←→ change · esc closes", style=DIM), Text("")]
    for i, (key, (label, _, _)) in enumerate(OPTIONS.items()):
        line = Text("▸ " if i == selected else "  ", style=GOLD)
        line.append(f"{label:<16}", style="bold #c9d1d9" if i == selected else "#c9d1d9")
        line.append(f"‹ {settings.words(key)} ›", style=f"bold {BLUE}" if i == selected else DIM)
        lines.append(line)
    saved = f"saved in {settings.path}" if settings.path else "for this run only"
    lines += [Text(""), Text(note, style=ERROR_STYLE) if note else Text(saved, style=DIM)]
    return Text("\n").join(lines)


class SettingsModal(ModalScreen):
    CSS = """
    SettingsModal { align: center middle; background: rgba(11, 14, 20, 0.85); }
    #settings-box { width: auto; max-width: 88; height: auto; background: #0d1117; border: round #58a6ff; padding: 1 2; }
    """
    BINDINGS = [
        Binding("escape,comma,q", "dismiss", "close", show=False),
        Binding("up,k", "choose(-1)", "up", show=False),
        Binding("down,j", "choose(1)", "down", show=False),
        Binding("right,l,enter,space", "change(1)", "next", show=False),
        Binding("left,h", "change(-1)", "previous", show=False),
    ]

    def __init__(self, settings, on_change=None):
        super().__init__()
        self.settings = settings
        self.on_change = on_change
        self.selected = 0
        self.note = settings.problem

    def compose(self):
        yield Static(self.text(), id="settings-box")

    def text(self):
        return settings_text(self.settings, self.selected, self.note)

    def action_choose(self, delta):
        self.selected = (self.selected + delta) % len(OPTIONS)
        self.query_one("#settings-box", Static).update(self.text())

    def action_change(self, delta):
        key = list(OPTIONS)[self.selected]
        self.note = self.settings.step(key, delta)
        if self.on_change:
            self.on_change(key)
        self.query_one("#settings-box", Static).update(self.text())


class Panel(Static):
    """Skips content already drawn. With `rows_fit`, one text line is one screen row, so only changed rows redraw."""

    def __init__(self, *args, rows_fit=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.rows_fit = rows_fit
        self.drawn = None
        self.rows = []
        self.rows_width = 0
        self.changed_rows = None

    def update(self, content="", *, layout=True):
        drawn = (content, content.style) if isinstance(content, Text) else None
        if drawn and drawn == self.drawn:
            return
        self.drawn = drawn
        before = self.rows if self.rows_width == self.size.width else []
        self.rows_width = self.size.width
        self.rows = row_keys(content, self.rows_width) if drawn and self.rows_fit else []
        if before and len(before) == len(self.rows):
            layout = False
            self.changed_rows = [y for y, pair in enumerate(zip(before, self.rows)) if pair[0] != pair[1]]
        try:
            super().update(content, layout=layout)
        finally:
            self.changed_rows = None

    def refresh(self, *regions, repaint=True, layout=False, recompose=False):
        if self.changed_rows is not None and not regions:
            regions = [Region(0, y, self.size.width, 1) for y in self.changed_rows]
        return super().refresh(*regions, repaint=repaint, layout=layout, recompose=recompose)


def row_keys(text, width):
    """One key per row, or none when a row would wrap and no longer match its line number."""
    rows = text.split("\n", allow_blank=True)
    if any(row.cell_len > width for row in rows):
        return []
    return [(row.plain, row.spans) for row in rows]


class OverviewPanel(Panel):
    def on_click(self, event):
        self.screen.click_overview(event.get_content_offset(self))


class Pane(Panel, can_focus=True):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pixels = None

    def update(self, content="", *, layout=True):
        if self.pixels is not None:
            self.pixels = self.drawn = None
        super().update(content, layout=layout)

    def draw(self, rows):
        """Show finished rows of segments and repaint the ones that changed. Textual would lay out every span again."""
        before, self.pixels = self.pixels, rows
        if before is None or len(before) != len(rows):
            self.refresh()
            return
        changed = [y for y, pair in enumerate(zip(before, rows)) if pair[0] != pair[1]]
        if changed:
            self.refresh(*(Region(0, y, self.size.width, 1) for y in changed))

    def render_line(self, y):
        if self.pixels is None:
            return super().render_line(y)
        return Strip(self.pixels[y]) if y < len(self.pixels) else Strip.blank(self.size.width, self.rich_style)

    def on_click(self, event):
        self.screen.click_pane(self.id, event.get_content_offset(self))

    def on_mouse_scroll_up(self, event):
        event.stop()
        self.screen.wheel_pane(self.id, -1)

    def on_mouse_scroll_down(self, event):
        event.stop()
        self.screen.wheel_pane(self.id, 1)


class BoardScreen(Screen):
    DEFAULT_CSS = """
    BoardScreen { background: #0b0e14; color: #c9d1d9; overflow: hidden hidden; }
    BoardScreen Rule { margin: 0; color: #21262d; }
    BoardScreen.ultra-cook,
    BoardScreen.ultra-cook Vertical,
    BoardScreen.ultra-cook Horizontal,
    BoardScreen.ultra-cook Panel,
    BoardScreen.ultra-cook Pane,
    BoardScreen.ultra-cook Static { background: #150705; color: #f5e6d8; }
    BoardScreen.ultra-cook Rule { background: #150705; color: #6b2109; }
    #top { height: auto; }
    #banner { height: 1; background: #102418; color: #7ee787; }
    BoardScreen.ultra-cook #banner { background: #240a04; color: #ffe066; }
    BoardScreen.ultra-cook #hints { color: #b86b42; }
    #roster, #detail, #overview { height: auto; }
    #detail { padding-top: 1; padding-left: 1; }
    #roster, #posts, #message { border-left: outer #21262d; }
    #roster.active-pane, #posts.active-pane, #message.active-pane { border-left: outer #58a6ff; }
    BoardScreen.ultra-cook #roster, BoardScreen.ultra-cook #posts, BoardScreen.ultra-cook #message { border-left: outer #6b2109; }
    BoardScreen.ultra-cook #roster.active-pane, BoardScreen.ultra-cook #posts.active-pane, BoardScreen.ultra-cook #message.active-pane { border-left: outer #ffbe2e; }
    #roster-label, #comms-bus, #posts-label, #message-label, #status, #hints { height: 1; }
    #posts, #message { height: 1fr; }
    #bottom { dock: bottom; height: auto; }
    #compose, #search { height: 1; }
    #compose-to, #search-label { width: auto; padding-left: 1; }
    #compose-input, #search-input { width: 1fr; height: 1; border: none; padding: 0; }
    #foot { height: 3; }
    Pane:focus { background: #0b0e14; }
    BoardScreen.ultra-cook Pane:focus { background: #150705; }
    """
    BINDINGS = [
        Binding("tab", "next_pane", "switch pane", priority=True),
        Binding("shift+tab", "toggle_recipient", "recipient", priority=True, show=False),
        Binding("left,h", "move_horiz(-1)", "left", show=False),
        Binding("right", "move_horiz(1)", "right", show=False),
        Binding("up,k", "move(-1)", "up", show=False),
        Binding("down,j", "move(1)", "down", show=False),
        Binding("pageup", "page(-1)", "page up", show=False),
        Binding("pagedown", "page(1)", "page down", show=False),
        Binding("1", "select_unit(1)", "unit 1", show=False),
        Binding("2", "select_unit(2)", "unit 2", show=False),
        Binding("3", "select_unit(3)", "unit 3", show=False),
        Binding("4", "select_unit(4)", "unit 4", show=False),
        Binding("5", "select_unit(5)", "unit 5", show=False),
        Binding("6", "select_unit(6)", "unit 6", show=False),
        Binding("7", "select_unit(7)", "unit 7", show=False),
        Binding("8", "select_unit(8)", "unit 8", show=False),
        Binding("9", "select_unit(9)", "unit 9", show=False),
        Binding("slash", "search", "search"),
        Binding("n", "search_next(1)", "next match", show=False),
        Binding("N", "search_next(-1)", "prev match", show=False),
        Binding("enter", "toggle_message", "hide message"),
        Binding("space", "expand", "expand"),
        Binding("p", "filter", "filter"),
        Binding("t", "thread", "thread"),
        Binding("c", "copy", "copy"),
        Binding("o", "open_workspace", "open"),
        Binding("f", "toggle_follow", "follow"),
        Binding("z", "zoom", "zoom"),
        Binding("a", "toggle_bell", "alerts"),
        Binding("escape", "back", "back"),
        Binding("m", "compose", "msg"),
        Binding("l", "log", "log"),
        Binding("g", "graph", "comms map"),
        Binding("v", "view", "roster view"),
        Binding("O", "toggle_overview", "overview", show=False),
        Binding("comma", "settings", "settings", show=False),
        Binding("s", "stop_worker", "stop"),
        Binding("d", "finish", "done"),
        Binding("b", "picker", "rooms"),
        Binding("left_square_bracket", "step_room(-1)", "previous room", show=False),
        Binding("right_square_bracket", "step_room(1)", "next room", show=False),
        Binding("r", "switch_room", "switch rooms", show=False),
        Binding("question_mark", "help", "help"),
        Binding("q", "leave", "quit"),
    ]

    def __init__(
        self, r, room, interval=1.0, opener=None, archive_id=None, bell=False, copier=None, settings=None, hive_full=False,
    ):
        super().__init__()
        self.r = r
        self.settings = settings or Settings()
        self.stall_minutes = thebees_config.stall_minutes() if not archive_id else store.DEFAULT_STALL_MINUTES
        self.state = BoardState(
            room or (store.archive_room_name(archive_id) if archive_id else ""),
            archive_id=archive_id,
            bell=bell or self.settings["bell"],
        )
        self.state.view, self.state.show_message = self.settings["view"], self.settings["message"]
        self.state.overview_mode = self.settings["overview"]
        if hive_full:
            self.state.hive_full, self.state.focus = True, "roster"
        self.interval = interval
        self.opener = opener or open_path
        self.copier = copier or copy_to_clipboard
        self.polling = False
        self.render_pending = False
        self.rendered_at = 0.0
        self._anim_ticks = 0

    def compose(self):
        with Vertical(id="top"):
            yield Panel(id="header")
            yield Panel(id="banner")
            yield Rule(id="overview-rule")
            yield OverviewPanel(id="overview", rows_fit=True)
            yield Rule(id="roster-rule")
            yield Panel(id="roster-label")
            yield Pane(id="roster", rows_fit=True)
            yield Panel(id="detail")
        with Vertical(id="posts-sec"):
            yield Panel(id="comms-bus", rows_fit=True)
            yield Panel(id="posts-label")
            yield Pane(id="posts", rows_fit=True)
        with Vertical(id="msg-sec"):
            yield Rule()
            yield Panel(id="message-label")
            yield Pane(id="message")
        with Vertical(id="bottom"):
            with Horizontal(id="compose"):
                yield Panel(id="compose-to")
                yield Input(id="compose-input", placeholder=COMPOSE_HINT, select_on_focus=False)
            with Horizontal(id="search"):
                yield Static(Text("/ ", style=f"bold {GOLD}"), id="search-label")
                yield Input(id="search-input", placeholder=SEARCH_HINT, select_on_focus=False)
            with Vertical(id="foot"):
                yield Rule()
                yield Panel(id="status")
                yield Static(Text(self.board_hints(), style=DIM), id="hints")

    def board_hints(self):
        if isinstance(self.app, ThebeesApp):
            return ARCHIVE_ROOM_HINTS if self.state.archived else ROOM_HINTS
        return ARCHIVE_HINTS if self.state.archived else HINTS

    def on_mount(self):
        self.query_one("#banner").display = False
        self.query_one("#overview-rule").display = False
        self.query_one("#overview").display = False
        self.query_one("#compose").display = False
        self.query_one("#search").display = False
        self.query_one(f"#{self.state.focus}").focus()
        self.render_all()
        if self.settings.problem:
            self.say(self.settings.problem, GOLD)
        if self.interval and not self.state.archived:
            self.set_interval(self.interval, self.poll)
            self.set_interval(FAST_ANIM_INTERVAL, self.tick_animation)
        self.poll()

    def tick_animation(self):
        if not self.is_current:
            return
        now = time.time()
        self._anim_ticks += 1
        had_pulse = bool(self.state.recent_posts or self.state.recent_speakers or self.state.last_beam)
        has_pulse = self.state.has_active_pulse(now)
        has_shimmer = self.state.has_active_shimmer(now)
        working = any(self.state.is_working(n) for n in self.state.active())
        waiting = any(self.state.status(n) == "waiting" for n in self.state.active())
        fast_frame = had_pulse or has_pulse or has_shimmer or (self.state.ultra and working)
        step_avatar = (self._anim_ticks % (2 if self.state.ultra else 3) == 0)
        if not fast_frame and not step_avatar:
            return
        if not fast_frame and not working and not waiting and not self.state.ultra:
            return
        if step_avatar:
            self.state.frame = (self.state.frame + 1) % AVATAR_LOOP
        try:
            st = self.state
            with self.app.batch_update():
                self.draw_roster(now)
                if fast_frame or working or st.ultra:
                    self.query_one("#comms-bus", Static).update(comms_bus_view(st, self.app.size.width, now), layout=False)
                if st.ultra and step_avatar and not st.zoom:
                    self.query_one("#header", Panel).update(header_text(st), layout=False)
                    if not st.finished():
                        banner_widget = self.query_one("#banner", Static)
                        compact = banner_widget.styles.height is not None and banner_widget.styles.height.value == 1
                        banner_widget.update(ultra_banner(st, self.app.size.width, now, compact=compact), layout=False)
                if (had_pulse or has_pulse) and self.query_one("#posts-sec").display:
                    width, height = self.pane_size("posts")
                    self.query_one("#posts", Pane).update(posts_view(st, width, height, now), layout=False)
                if st.finished() and (has_shimmer or (st.finished_at is not None and (now - st.finished_at) < SHIMMER_SECONDS + 0.25)):
                    self.query_one("#banner", Static).update(mission_banner(st, now))
                if (st.show_graph or st.show_log) and self.query_one("#msg-sec").display:
                    self.render_message(*self.pane_size("message"), now)
        except NoMatches:
            return

    def on_resize(self, event):
        self.render_all()

    def poll(self):
        if self.polling or not self.is_current:
            return
        self.polling = True
        self.run_worker(self.poll_worker, thread=True, group="poll")

    def poll_worker(self):
        try:
            snap = fetch(
                self.r,
                self.state.room,
                self.state.last_id,
                len(self.state.posts),
                archive_id=self.state.archive_id, stall_minutes=self.stall_minutes,
            )
        except redis.RedisError as exc:
            self.app.call_from_thread(self.apply_error, f"redis: {exc}")
        else:
            self.app.call_from_thread(self.apply, snap)

    def apply(self, snap):
        self.polling = False
        if not self.is_current:
            return
        was_loaded = self.state.loaded
        new_posts = self.state.ingest(snap)
        if was_loaded and self.state.bell and any(p.kind in ALERT_KINDS for p in new_posts):
            self.app.bell()
        self.render_all()

    def apply_error(self, message):
        self.polling = False
        if not self.is_current:
            return
        self.state.error = message
        self.render_all()

    def pane_size(self, name):
        size = self.query_one(f"#{name}").size
        return size.width or self.size.width or 80, size.height or PAGE_FALLBACK

    def render_all(self):
        try:
            self.render_panes()
        except NoMatches:
            return

    def render_panes(self):
        st, now = self.state, time.time()
        width, height = self.app.size
        room = max(height - 3 - int(st.typing), 0)
        posts, message = self.query_one("#posts", Pane), self.query_one("#message", Pane)
        posts_width = max(width - posts.styles.gutter.width, 1)
        message_width = max(width - message.styles.gutter.width, 1)
        with self.app.batch_update():
            if not st.zoom:
                room = self.layout_top(width, room, now)
            post_rows, message_rows = self.split_panes(room, message_width)
            self.apply_layout(post_rows, message_rows)
            if not st.zoom:
                self.draw_roster(now)
                self.query_one("#roster-label", Static).update(roster_label(st), layout=False)
            if post_rows:
                self.query_one("#comms-bus", Static).update(comms_bus_view(st, width, now), layout=False)
                posts.update(posts_view(st, posts_width, post_rows - 2, now), layout=False)
                self.query_one("#posts-label", Static).update(posts_label(st), layout=False)
            if message_rows:
                self.render_message(message_width, message_rows - 2, now)
            self.query_one("#status", Static).update(footer_status(st, now), layout=False)

    def render_message(self, width, height, now):
        if self.state.show_log:
            label, body = log_view(self.state, width, height)
        elif self.state.show_graph:
            label, body = graph_view(self.state, width, height, now)
        else:
            label, body = message_view(self.state, width, height, now)
        self.query_one("#message-label", Static).update(label, layout=False)
        self.query_one("#message", Pane).update(body, layout=False)

    def layout_top(self, width, room, now):
        st = self.state
        header = self.query_one("#header", Panel)
        header.update(header_text(st), layout=False)
        compact_posts = 0 if st.hive_alone else COMPACT_POST_ROWS + 2
        if st.finished():
            banner = 1
        elif st.ultra:
            banner = 2 if (width >= 56 and room >= compact_posts + 14) else 1
        else:
            banner = 0
        rule = self.query_one("#roster-rule")
        rule.display = room >= banner + compact_posts + 3
        chrome = banner + 1 + int(rule.display)
        header_limit = max(room - chrome - compact_posts, 1)
        header_rows = min(header.visual.get_height(header.styles, width), header_limit)
        header.styles.height = header_rows
        if banner:
            banner_widget = self.query_one("#banner", Static)
            banner_widget.styles.height = banner
            if st.finished():
                banner_widget.update(mission_banner(st, now), layout=False)
            else:
                banner_widget.update(ultra_banner(st, width, now, compact=(banner == 1)), layout=False)
        room = max(room - header_rows - chrome, 0)

        roster = self.query_one("#roster", Pane)
        detail = self.query_one("#detail", Panel)
        roster_width = max(width - roster.styles.gutter.width, 1)
        detail_width = max(width - detail.styles.gutter.width, 1)
        reserved = 0 if st.hive_alone else MIN_POST_ROWS + 2
        if reserved and st.message_visible:
            reserved += MIN_MESSAGE_ROWS + 2
        spare = max(room - reserved, 0)
        overview_rule = self.query_one("#overview-rule")
        overview = self.query_one("#overview", OverviewPanel)
        ov_rows = 0
        if st.overview_wanted() and not st.hive_alone:
            min_roster = CARD_LINES if st.active() else 1
            desired = overview_desired_rows(st)
            ov_budget = min(desired, max(spare - min_roster - 1, 0), max((room + chrome) // 3, 4))
            if ov_budget >= 2:
                ov_text, targets = overview_view(st, width, max_rows=ov_budget)
                if ov_text is not None:
                    st.overview_row_targets = targets
                    ov_rows = len(targets)
                    overview.update(ov_text, layout=False)
        if ov_rows:
            overview_rule.display = True
            overview.display = True
            overview.styles.height = ov_rows
            room = max(room - ov_rows - 1, 0)
            spare = max(spare - ov_rows - 1, 0)
        else:
            st.overview_row_targets = []
            overview_rule.display = False
            overview.display = False
            overview.styles.height = 0
        hive_space = max(spare - HIVE_DETAIL_ROWS, 0)
        if not st.hive_alone:
            hive_space = max(hive_space - 1, 0)
        st.hive_rows = hive_space if st.hive_alone else min(max(hive_space * 3 // 5, HIVE_ROWS), hive_space)
        scene = hive.build(st, roster_width, st.hive_rows) if st.view == "hive" else None
        st.hive_shown = scene is not None
        if st.hive_shown:
            detail.update(hive_detail(st, detail_width, now), layout=False)
            roster_rows, detail_rows = st.hive_rows, HIVE_DETAIL_ROWS
        else:
            detail.update(steady_detail(st, detail_width, now), layout=False)
            detail_rows = detail.visual.get_height(detail.styles, detail_width) + detail.styles.gutter.height
            roster_rows, detail_rows = self.fit_cards(room - compact_posts, spare, detail_rows)
        roster.display, detail.display = roster_rows > 0, detail_rows > 0
        roster.styles.height, detail.styles.height = roster_rows, detail_rows
        return room - roster_rows - detail_rows

    def fit_cards(self, limit, spare, detail):
        st = self.state
        total = -(-len(st.active()) // CARD_COLUMNS)
        retired = int(bool(st.retired()))
        stride = CARD_LINES + 1
        preferred = min(total, ROSTER_ROWS)
        preferred_height = preferred * stride - 1 + 2 * retired if preferred else 1
        if preferred_height + detail <= spare:
            budget = spare - detail
            st.roster_rows = min(total, max((budget - retired) // stride, preferred))
        else:
            detail = 0
            single_row = stride - 1 + 2 * retired if total else 1
            budget = max(spare, min(single_row, limit))
            st.roster_rows = min(preferred, max((budget + 1 - 2 * retired) // stride, 0))
        roster = st.roster_rows * stride - 1 + 2 * retired if st.roster_rows else int(budget > 0 and (retired or not total))
        return roster, detail

    def draw_roster(self, now):
        st, pane = self.state, self.query_one("#roster", Pane)
        if not pane.display or st.zoom:
            return
        width = max(self.app.size.width - pane.styles.gutter.width, 1)
        if st.hive_shown:
            pane.draw(st.hive_scene[1].frame(st, now))
        else:
            pane.update(roster_view(st, width, now), layout=False)

    def split_panes(self, room, message_width):
        st = self.state
        if st.zoom:
            return 0, room
        if st.hive_alone:
            return 0, 0
        posts_min, message_min = MIN_POST_ROWS + 2, MIN_MESSAGE_ROWS + 2
        if not st.message_visible:
            return room, 0
        if room < posts_min + message_min:
            if st.show_log or st.show_graph:
                return 0, room
            return room, 0
        if st.show_log or st.show_graph or st.browsing:
            message = room - (room * 2 // 5)
            if self.app.size.width >= 120 and self.app.size.height >= 50:
                posts_min = COMPACT_POST_ROWS + 2
        else:
            post = st.selected_post()
            message = len(message_lines(st, post, message_width)) + 2 if post is not None else message_min
            if self.app.size.width >= 120 and self.app.size.height >= 50:
                posts_min = min(max(len(st.visible()), 1), MIN_POST_ROWS) + 2
        message = clamp(message, message_min, room - posts_min)
        return room - message, message

    def apply_layout(self, post_rows, message_rows):
        st = self.state
        self.set_class(st.ultra, "ultra-cook")
        self.query_one("#top").display = not st.zoom
        self.query_one("#banner").display = (st.finished() or st.ultra) and not st.zoom
        for name, rows in (("posts-sec", post_rows), ("msg-sec", message_rows)):
            section = self.query_one(f"#{name}")
            section.display = rows > 0
            section.styles.height = rows
        self.query_one("#compose").display = st.composing
        self.query_one("#search").display = st.searching
        to_label = Text("to ", style=f"bold {BLUE}")
        to_label.append_text(recipients_text(st.compose_to, st.color, st.knows) if st.compose_to != "all" else Text("all", style=f"bold {BLUE}"))
        to_label.append(" › ", style=f"bold {BLUE}")
        self.query_one("#compose-to", Static).update(to_label)
        if post_rows and ((st.focus == "message" and not message_rows) or (st.focus == "roster" and not self.query_one("#roster").display)):
            st.focus = "posts"
        for pane_id in PANES:
            self.query_one(f"#{pane_id}").set_class(pane_id == st.focus, "active-pane")
        target = "compose-input" if st.composing else "search-input" if st.searching else st.focus
        if self.focused is None or self.focused.id != target:
            self.query_one(f"#{target}").focus()

    def refresh_board(self):
        self.render_all()
        self.call_after_refresh(self.render_all)

    def handle_pending_key(self, event):
        """A key answers a pending finish or stop before any binding, priority ones included, can act on it."""
        if isinstance(event, events.Key) and not event.is_forwarded:
            if self.state.pending_finish:
                self.answer_finish(event.key == "y")
                return True
            if self.state.pending_stop:
                self.answer_stop(event.key == "y")
                return True
            self.state.notice = None
        return False

    def on_mouse_down(self, event):
        if self.state.pending_finish:
            self.answer_finish(False)
        elif self.state.pending_stop:
            self.answer_stop(False)

    def on_click(self, event):
        if self.state.composing:
            self.set_focus(self.query_one("#compose-input"))
        elif self.state.searching:
            self.set_focus(self.query_one("#search-input"))

    def check_action(self, action, parameters):
        if action == "toggle_recipient":
            return self.state.composing
        if action in ("step_room", "switch_room"):
            if not isinstance(self.app, ThebeesApp) or (action == "step_room" and self.state.archived):
                return False
        return not (self.state.typing and action in BLOCKED_WHILE_COMPOSING)

    def click_overview(self, offset):
        if offset is None:
            return
        targets = self.state.overview_row_targets
        if 0 <= offset.y < len(targets) and targets[offset.y]:
            chosen = overview_member_for_group(self.state, targets[offset.y])
            if chosen is not None:
                self.state.member = chosen
                self.state.focus = "roster"
                self.refresh_board()

    def click_pane(self, pane, offset):
        if offset is not None:
            self.select_at(pane, offset)
        self.state.focus = pane
        self.refresh_board()

    def select_at(self, pane, offset):
        st = self.state
        if pane == "roster":
            found = st.hive_scene[1].member_at(offset.x, offset.y) if st.hive_shown else card_at(
                st, self.pane_size(pane)[0], offset.x, offset.y,
            )
            st.member = found or st.member
        elif pane == "posts":
            index = post_index_at(st, offset.y)
            if index is not None:
                st.select_post(index)

    def wheel_pane(self, pane, direction):
        if pane == "roster":
            self.state.move_member_grid(0, direction)
        elif pane == "posts":
            self.state.move_post(direction)
        else:
            self.state.scroll_message(direction * WHEEL_STEP)
        self.render_soon()

    def render_soon(self):
        """Render now, or once at the next frame. A trackpad sends events faster than the board can draw."""
        if self.render_pending:
            return
        wait = self.rendered_at + FRAME_SECONDS - time.monotonic()
        if wait <= 0:
            self.render_frame()
            return
        self.render_pending = True
        self.set_timer(wait, self.render_frame)

    def render_frame(self):
        self.render_pending = False
        self.render_all()
        self.rendered_at = time.monotonic()

    def say(self, message, style="#c9d1d9"):
        self.state.notice = Text(clean(message), style=style)
        self.state.notice_until = time.time() + NOTICE_SECONDS
        self.render_all()

    def publish(self, fields):
        try:
            if fields.get("kind") == "done":
                store.finish_room(self.r, self.state.room, fields)
            else:
                self.r.xadd(store.k_stream(self.state.room), fields)
        except redis.RedisError as exc:
            self.say(f"redis: {exc}", ERROR_STYLE)
            return False
        return True

    def action_compose(self):
        if self.state.archived:
            self.say("archived room is read-only; press esc then u to restore", GOLD)
            return
        self.state.searching = False
        self.state.open_compose()
        self.render_all()
        self.set_focus(self.query_one("#compose-input"))
        self.call_after_refresh(self.render_all)

    def action_toggle_recipient(self):
        self.state.toggle_recipient()
        self.render_all()

    def close_compose(self):
        self.state.close_compose()
        self.query_one("#compose-input", Input).value = ""
        self.render_all()
        self.set_focus(self.query_one(f"#{self.state.focus}"))
        self.call_after_refresh(self.render_all)

    def action_search(self):
        self.state.searching, self.state.hive_full = True, False
        inp = self.query_one("#search-input", Input)
        inp.value = self.state.search_query
        self.render_all()
        self.set_focus(inp)
        self.call_after_refresh(self.render_all)

    def close_search(self, *, clear=False):
        self.state.searching = False
        if clear:
            self.state.search_query = ""
            self.query_one("#search-input", Input).value = ""
        self.render_all()
        self.set_focus(self.query_one(f"#{self.state.focus}"))
        self.call_after_refresh(self.render_all)

    def action_search_next(self, step):
        if not self.state.search_query:
            return
        pos, total = self.state.jump_search(step)
        if total:
            self.say(f"match {pos}/{total} for /{self.state.search_query}")
        else:
            self.say(f"no matches for /{self.state.search_query}", GOLD)

    def on_input_changed(self, event):
        if event.input.id != "search-input" or not self.state.searching:
            return
        self.state.search_query = event.value.strip()
        if self.state.search_query:
            self.state.jump_search(1, include_current=True)
        self.render_all()

    def on_input_submitted(self, event):
        if event.input.id == "search-input":
            self.state.search_query = event.value.strip()
            if self.state.search_query:
                pos, total = self.state.jump_search(1, include_current=True)
                self.close_search(clear=False)
                if total:
                    self.say(f"match {pos}/{total} for /{self.state.search_query} (n/N to jump, esc clears)")
                else:
                    self.say(f"no matches for /{self.state.search_query}", GOLD)
            else:
                self.close_search(clear=True)
            return
        if not event.value.strip():
            self.close_compose()
            return
        try:
            to, body = parse_compose(event.value, self.state.compose_to)
        except argparse.ArgumentTypeError as exc:
            self.say(str(exc), ERROR_STYLE)
            return
        if not self.publish(store.make_fields(OPERATOR, to, body)):
            return
        note = self.announce(to)
        self.close_compose()
        self.say(note)
        self.poll()

    def announce(self, to):
        """Mark the operator present and word the confirmation. The post is already in, so errors here are moot."""
        note = f"sent to {to}"
        with contextlib.suppress(redis.RedisError):
            store.touch_presence(self.r, self.state.room, OPERATOR)
            unknown = store.unknown_mentions(self.r, self.state.room, to)
            if unknown:
                note += f" (no member or group named {', '.join(unknown)})"
        return note

    def action_finish(self):
        if self.state.archived:
            self.say("archived room is read-only; press esc then u to restore", GOLD)
            return
        self.state.pending_finish = True
        self.render_all()

    def answer_finish(self, confirmed):
        self.state.pending_finish = False
        if not confirmed:
            self.say("cancelled")
            return
        sender = self.state.coordinator_name()
        if self.publish(store.finish_fields(sender, "Finished from board.")):
            self.say(f"finished hive as {sender}")
            self.poll()

    def action_stop_worker(self):
        if self.state.archived:
            self.say("archived room is read-only; press esc then u to restore", GOLD)
            return
        name = self.state.member_name()
        if name is None:
            self.say("no member selected")
            return
        if self.state.is_coordinator(name):
            self.say("cannot stop coordinator; press d to finish the hive", GOLD)
            return
        if self.state.status(name) == "retired":
            self.say(f"{name} is already retired")
            return
        self.state.pending_stop = name
        self.render_all()

    def answer_stop(self, confirmed):
        target, self.state.pending_stop = self.state.pending_stop, None
        if not confirmed or not target:
            self.say("cancelled")
            return
        sender = self.state.coordinator_name()
        if not self.publish(store.make_fields(sender, target, store.SHUTDOWN)):
            return
        try:
            write_stop_file(self.state.room, target, "Stopped from board.", r=self.r)
        except OSError as exc:
            self.say(f"sent shutdown to {target}, but stop file failed: {exc}", ERROR_STYLE)
            self.poll()
            return
        self.say(f"stopped {target}")
        self.poll()

    def action_select_unit(self, slot):
        chosen = self.state.select_unit(slot)
        if chosen is None:
            return
        self.refresh_board()

    def action_copy(self):
        if self.state.focus == "roster":
            name = self.state.member_name()
            if name is None:
                self.say("nothing to copy")
                return
            ws = self.state.info(name).get("workspace")
            text = ws or f"thebees logs --room {self.state.room} {name}"
            what = f"{name} workspace" if ws else f"{name} log command"
        else:
            post = self.state.selected_post()
            if post is None:
                self.say("no post to copy")
                return
            text = post.body
            what = f"post #{post.seq} ({len(text)} chars)"
        ok, err = self.copier(text)
        if ok:
            self.say(f"copied {what}")
        else:
            self.say(f"copy failed: {err}", ERROR_STYLE)

    def action_thread(self):
        status, count = self.state.toggle_thread()
        if status == "none":
            self.say("selected post is not part of a reply thread")
        elif status == "isolated":
            self.say(f"showing thread ({plural(count, 'post')}); press t or esc to show all")
        else:
            self.say("showing all posts")
        self.render_all()

    def action_toggle_bell(self):
        self.state.bell = not self.state.bell
        self.say("alerts on (questions, crashes, done)" if self.state.bell else "alerts off")

    def action_log(self):
        self.state.toggle_log()
        self.refresh_board()

    def action_graph(self):
        self.state.toggle_graph()
        self.refresh_board()

    def action_view(self):
        self.state.toggle_view()
        self.refresh_board()

    def action_toggle_overview(self):
        self.state.toggle_overview()
        self.refresh_board()

    def action_settings(self):
        self.app.push_screen(SettingsModal(self.settings, self.apply_setting), lambda _: self.refresh_board())

    def apply_setting(self, key):
        st = self.state
        if key == "view":
            st.view, st.hive_full = self.settings["view"], False
        elif key == "overview":
            st.overview_mode = self.settings["overview"]
        elif key == "bell":
            st.bell = self.settings["bell"]
        else:
            st.set_message(self.settings["message"])
        self.refresh_board()

    def action_leave(self):
        self.app.exit()

    def action_next_pane(self):
        if self.state.composing:
            self.action_toggle_recipient()
            return
        if self.state.searching:
            self.action_search_next(1)
            return
        panes = [name for name, section in zip(PANES, ("top", "posts-sec", "msg-sec"))
                 if self.query_one(f"#{section}").display and self.query_one(f"#{name}").display]
        if panes:
            self.state.cycle_focus(panes)
            self.refresh_board()

    def action_move_horiz(self, delta):
        if self.state.focus == "roster":
            self.state.move_member_grid(delta, 0)
            self.render_all()

    def action_move(self, delta):
        st = self.state
        if st.focus == "roster":
            st.move_member_grid(0, delta)
        elif st.focus == "posts":
            st.move_post(delta)
        else:
            st.scroll_message(delta)
        self.render_all()

    def action_page(self, direction):
        if self.state.focus == "message":
            self.state.scroll_message(direction * self.pane_size("message")[1])
            self.render_all()

    def action_toggle_message(self):
        self.state.toggle_message()
        self.refresh_board()

    def action_expand(self):
        self.state.toggle_expand()
        self.render_all()

    def action_filter(self):
        self.state.hive_full = False
        self.state.cycle_filter()
        self.refresh_board()

    def action_toggle_follow(self):
        self.state.toggle_follow()
        self.render_all()

    def action_zoom(self):
        self.state.toggle_zoom()
        self.refresh_board()

    def action_back(self):
        if self.state.composing:
            self.close_compose()
            return
        if self.state.searching:
            self.close_search(clear=True)
            return
        if self.state.escape():
            self.action_picker()
            return
        self.refresh_board()

    def action_picker(self):
        if hasattr(self.app, "show_picker"):
            self.app.show_picker(archived=self.state.archived)
        else:
            self.app.exit(PICKER_ARCHIVED if self.state.archived else PICKER)

    def action_step_room(self, delta):
        self.run_worker(self.app.step_room(self, delta), group="room-switch", exclusive=True)

    def action_switch_room(self):
        self.app.show_room_switcher(self)

    def action_help(self):
        title = "thebees archive · help" if self.state.archived else "thebees board · help"
        sections = ARCHIVE_BOARD_HELP if self.state.archived else BOARD_HELP
        self.app.push_screen(HelpModal(title, sections), lambda _: self.render_all())

    def action_open_workspace(self):
        info = self.state.info(self.state.member_name() or "")
        path = workspace_path(info.get("workspace"))
        if path is None:
            self.app.notify("no workspace directory to open", severity="warning")
            return
        self.opener(path)


APP_CSS = """
Screen { background: #0b0e14; color: #c9d1d9; }
Screen.ultra-cook { background: #150705; color: #f5e6d8; }
Rule { margin: 0; color: #21262d; }
"""


class ThebeesBoard(App):
    CSS = APP_CSS

    def __init__(
        self, r, room, interval=1.0, opener=None, archive_id=None, bell=False, copier=None, settings=None, hive_full=False,
    ):
        super().__init__()
        self.board = BoardScreen(
            r, room, interval=interval, opener=opener, archive_id=archive_id, bell=bell, copier=copier,
            settings=settings, hive_full=hive_full,
        )

    def get_default_screen(self):
        return self.board

    @property
    def state(self):
        return self.board.state

    def apply(self, snap):
        self.board.apply(snap)

    def render_all(self):
        self.board.render_all()

    def poll(self):
        self.board.poll()

    async def on_event(self, event):
        if isinstance(event, events.Key) and self.screen_stack and self.screen is self.board and self.board.handle_pending_key(event):
            return
        await super().on_event(event)


def write_stop_file(room, agent, reason="", *, r=None):
    if room in (".", "..") or agent in (".", ".."):
        raise OSError("invalid room or agent name")
    store.ident(room)
    store.ident(agent)
    from thebees import spawn
    spawn.write_stop_sentinels(room, agent, reason, r=r)


def copy_to_clipboard(text):
    commands = (["pbcopy"],) if sys.platform == "darwin" else (
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
    )
    last_err = "no clipboard tool found"
    for cmd in commands:
        try:
            subprocess.run(cmd, input=text, text=True, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            return True, None
        except FileNotFoundError:
            last_err = f"{cmd[0]} not found"
        except subprocess.CalledProcessError as exc:
            last_err = (exc.stderr or str(exc)).strip()
    return False, last_err


def workspace_path(value):
    if not value or not os.path.isabs(value) or not os.path.isdir(value):
        return None
    return os.path.realpath(value)


def open_path(path):
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


DONE = {"archive": "archived", "clear": "cleared", "delete_archive": "deleted archive", "unarchive": "restored"}
TITLE_WIDTH = 40
PICKER_TABS = ("live", "archived")
PICKER_TABLES = {"live": "#rooms-live", "archived": "#rooms-archived"}
PICKER_KEYS = {
    "1", "2", "a", "x", "y", "r", "q", "escape", "j", "k", "enter", "tab", "v", "u", "slash",
    "question_mark", "comma",
}
BLOCKED_WHILE_PICKER_SEARCHING = frozenset({
    "tab", "toggle_archived", "move", "archive", "unarchive", "clear", "confirm", "refresh_rooms", "help", "quit",
    "search", "settings",
})


def cli_command(url, *words):
    prefix = "thebees" if url == store.default_url() else f"thebees --url {shlex.quote(url)}"
    return " ".join([prefix, *words])


def room_cells(row, now, working=0, unread=0, radar_frame=0):
    last = row["last_activity_ms"]
    ultra = bool(row.get("ultra"))
    if working > 0:
        if ultra:
            glyph = "🔥" if radar_frame % 2 == 0 else "⚡"
            col = "#ff8c00" if radar_frame % 2 == 0 else "#ffd93d"
        else:
            glyph = RADAR_GLYPHS[radar_frame % len(RADAR_GLYPHS)]
            col = GREEN if radar_frame % 2 == 0 else "#7ee787"
        present = Text(f"{glyph} {working}/{row['present']}", style=Style(color=col, bold=True), justify="right")
    else:
        present = Text(str(row["present"]), style=GREEN if row["present"] else DIM, justify="right")
    if blocked := row.get("blocked", 0):
        present.append(f" {hive.BLOCKED_GLYPH}{blocked}", style=f"bold {hive.BLOCKED_HEX}")
    title = ellipsize(store.terminal_line(row["title"]), TITLE_WIDTH)
    msgs = Text(str(row["messages"]), justify="right")
    if unread > 0:
        msgs.append(f" +{unread}", style=f"bold {GOLD}")
    name = Text(clean(row["room"]), style="bold #ffd93d" if ultra else "bold")
    if ultra:
        badge_col = "#ff5e00" if radar_frame % 2 == 0 else "#ffd93d"
        name.append(" 🔥 ULTRA", style=f"bold {badge_col}")
    if row.get("stalled"):
        name.append(" · stalled", style=f"bold {hive.BLOCKED_HEX}")
    return (
        name,
        Text(title),
        msgs,
        Text(ago(last, now) if last else "-"),
        present,
    )


def matching_rooms(rows, query):
    needle = query.lower()
    return [row for row in rows if needle in row["room"].lower() or needle in (row.get("title") or "").lower()]


class RoomSwitchModal(ModalScreen):
    DEFAULT_CSS = """
    RoomSwitchModal { align: center middle; background: rgba(11, 14, 20, 0.85); }
    #switch-box { width: 90%; max-width: 84; height: 70%; background: #0d1117; border: round #58a6ff; }
    #switch-filter { height: 1; border: none; padding: 0 1; }
    #switch-rooms { height: 1fr; background: #0b0e14; }
    #switch-rooms > .datatable--header { background: #11161d; color: #8b949e; }
    #switch-rooms > .datatable--cursor { background: #1f334d; }
    #switch-status { height: 1; padding: 0 1; }
    """
    BINDINGS = [
        Binding("up", "move(-1)", "up", priority=True, show=False),
        Binding("down", "move(1)", "down", priority=True, show=False),
        Binding("enter", "choose", "open", priority=True, show=False),
        Binding("escape", "dismiss", "close", priority=True, show=False),
    ]

    def __init__(self, picker, current_room):
        super().__init__()
        self.picker = picker
        self.current_room = current_room
        self.rows = []
        self.working = {}
        self.filtered = []
        self.loading = True

    def compose(self):
        with Vertical(id="switch-box"):
            yield Input(placeholder="Filter live rooms by name or title", id="switch-filter")
            yield DataTable(cursor_type="row", id="switch-rooms")
            yield Static("Loading live rooms…", id="switch-status")

    def on_mount(self):
        self.query_one(DataTable).add_columns("Room", "Present", "Messages", "Last activity")
        self.query_one(Input).focus()
        self.run_worker(self.load_rooms())

    async def load_rooms(self):
        try:
            self.rows, self.working = await asyncio.to_thread(self.picker.fetch_live_rooms)
        except redis.RedisError as exc:
            self.query_one("#switch-status", Static).update(Text(clean(f"redis: {exc}"), style=ERROR_STYLE))
            return
        self.loading = False
        self.render_rooms(self.query_one(Input).value, keep=self.current_room)

    def render_rooms(self, query, keep=None):
        table = self.query_one(DataTable)
        self.filtered = matching_rooms(self.rows, query)
        table.clear()
        now = time.time()
        for index, row in enumerate(self.filtered):
            room = row["room"]
            name, _, messages, activity, present = self.picker.live_cells(row, now, working=self.working)
            marker = "● " if room == self.current_room else "  "
            name = Text(marker, style=GREEN).append_text(name)
            name.truncate(max(self.size.width // 3, 12), overflow="ellipsis")
            table.add_row(name, present, messages, activity, key=room)
            if room == keep:
                table.move_cursor(row=index)
        self.query_one("#switch-status", Static).update(
            Text("↑ ↓ select · enter open · esc close" if self.filtered else "No matching live rooms", style=DIM)
        )

    def on_input_changed(self, event):
        if not self.loading:
            self.render_rooms(event.value)

    def action_move(self, delta):
        if self.filtered:
            table = self.query_one(DataTable)
            table.move_cursor(row=clamp(table.cursor_row + delta, 0, len(self.filtered) - 1))

    def action_choose(self):
        if self.filtered:
            row = self.query_one(DataTable).cursor_row
            self.dismiss(self.filtered[row]["room"])

    def on_data_table_row_selected(self, event):
        self.dismiss(event.row_key.value)


def archived_cells(row, now):
    title = ellipsize(store.terminal_line(row["title"]), TITLE_WIDTH)
    return (
        Text(clean(row["room"]), style="bold"),
        Text(title),
        Text(str(row["messages"]), justify="right"),
        Text(ago(row["archived_ms"], now)),
        Text("in " + compact_age(row["expires_in"]), style=DIM, justify="right"),
    )


def picker_header(live_count, archived_count, notes, loaded=True, query=""):
    text = Text()
    text.append("thebees rooms ", style="bold")
    if not loaded:
        text.append("· loading...", style=BLUE)
    else:
        text.append(f"· {live_count} live", style=DIM)
        text.append(f" · {archived_count} archived", style=DIM)
    if query:
        text.append(f" · /{query}", style=GOLD)
    if notes:
        text.append(" · " + notes, style=GOLD)
    return text


class PickerScreen(Screen):
    """Tabbed room picker (Live / Archived) with live preview pane, unread/active pills, and `/` filter."""

    DEFAULT_CSS = """
    PickerScreen { background: #0b0e14; color: #c9d1d9; overflow: hidden; }
    PickerScreen Rule { margin: 0; color: #21262d; }
    PickerScreen > #header { height: 1; }
    #tabs { height: 1fr; background: #0b0e14; }
    #tabs ContentSwitcher { height: 1fr; }
    #tabs TabPane { padding: 0; height: 1fr; }
    #tabs Tabs { background: #0b0e14; }
    #tabs Tab { color: #8b949e; background: #0b0e14; padding: 0 2; }
    #tabs Tab.-active { color: #c9d1d9; text-style: bold; }
    #tabs Underline > .underline--bar { color: #58a6ff; background: #21262d; }
    PickerScreen DataTable { height: 1fr; background: #0b0e14; }
    PickerScreen DataTable > .datatable--header { background: #11161d; color: #8b949e; text-style: bold; }
    PickerScreen DataTable > .datatable--cursor { background: #1f334d; }
    PickerScreen DataTable:focus > .datatable--cursor { background: #1f334d; }
    #preview { height: 1fr; padding: 0 1; border-left: outer #58a6ff; }
    #picker-search { height: 1; }
    #picker-search-label { width: auto; padding-left: 1; }
    #picker-search-input { width: 1fr; height: 1; border: none; padding: 0; }
    #bottom { dock: bottom; height: auto; }
    #foot { height: 3; }
    #foot.searching { height: 2; }
    #foot.searching > Rule { display: none; }
    """
    BINDINGS = [
        Binding("1", "tab('live')", "live", show=False),
        Binding("2", "tab('archived')", "archived", show=False),
        Binding("tab", "toggle_archived", "switch tab", priority=True),
        Binding("v", "toggle_archived", "switch tab", show=False),
        Binding("j", "move(1)", "down", show=False),
        Binding("k", "move(-1)", "up", show=False),
        Binding("slash", "search", "find"),
        Binding("a", "archive", "archive"),
        Binding("u", "unarchive", "restore"),
        Binding("x", "clear", "clear"),
        Binding("y", "confirm", "confirm", show=False),
        Binding("r", "refresh_rooms", "refresh"),
        Binding("question_mark", "help", "help"),
        Binding("comma", "settings", "settings", show=False),
        Binding("escape", "cancel", "cancel", show=False),
        Binding("q", "quit", "quit"),
    ]

    def __init__(self, r, idle_hours=0, retain_seconds=7 * 86400, interval=2.0, url=None, show_archived=False):
        super().__init__()
        self.r = r
        self.idle_hours = idle_hours
        self.retain_seconds = retain_seconds
        self.stall_minutes = thebees_config.stall_minutes()
        self.interval = interval
        self.url = url or store.default_url()
        self._initial_tab = "archived" if show_archived else "live"
        self.rooms = []
        self.archived = []
        self.working = {}
        self.seen_counts = {}
        self.pending = None
        self.pending_archive = None
        self._pending_archive_present = 0
        self.notes = ""
        self.message = ""
        self.error = ""
        self.sweep_due = bool(idle_hours)
        self.polling = False
        self.loaded = False
        self._tab_touched = False
        self.searching = False
        self.filter_query = ""
        self._rendered = {"live": None, "archived": None}
        self._preview_key = None
        self._preview_data = None
        self.preview_height = PREVIEW_MIN_HEIGHT
        self.radar_frame = 0

    @property
    def active_tab(self):
        try:
            return self.query_one("#tabs", TabbedContent).active or self._initial_tab
        except NoMatches:
            return self._initial_tab

    @property
    def show_archived(self):
        return self.active_tab == "archived"

    def table_for(self, tab):
        return self.query_one(PICKER_TABLES[tab], DataTable)

    def active_table(self):
        return self.table_for(self.active_tab)

    def compose(self):
        yield Static(id="header")
        with TabbedContent(id="tabs", initial=self._initial_tab):
            with TabPane("Live", id="live"):
                yield DataTable(id="rooms-live", cursor_type="row", zebra_stripes=False)
            with TabPane("Archived", id="archived"):
                yield DataTable(id="rooms-archived", cursor_type="row", zebra_stripes=False)
        with Vertical(id="preview-sec"):
            yield Rule()
            yield Static(id="preview")
        with Vertical(id="bottom"):
            with Horizontal(id="picker-search"):
                yield Static(Text("/ ", style=f"bold {GOLD}"), id="picker-search-label")
                yield Input(id="picker-search-input", placeholder=PICKER_SEARCH_HINT, select_on_focus=False)
            with Vertical(id="foot"):
                yield Rule()
                yield Static(id="status")
                yield Static(Text(ARCHIVE_PICKER_HINTS if self._initial_tab == "archived" else PICKER_HINTS, style=DIM), id="hints")

    def on_mount(self):
        self.table_for("live").add_columns("Room", "Title", "Messages", "Last activity", "Present")
        self.table_for("archived").add_columns("Room", "Title", "Messages", "Archived", "Expires")
        self.query_one("#picker-search").display = False
        self._sync_preview_visibility()
        self.active_table().focus()
        self.render_header()
        self.render_status()
        if self.interval:
            self.set_interval(self.interval, self.poll)
            self.set_interval(0.6, self.tick_radar)
        getattr(self.app, "poll", self.load)()

    @property
    def showing(self):
        """Textual counts the screen under an opaque one as current, so `is_current` stays true beneath a board."""
        return self.is_current and not isinstance(self.app.screen, (BoardScreen, RoomSwitchModal))

    def tick_radar(self):
        if not self.showing or self.show_archived or not any(self.working.values()):
            return
        self.radar_frame = (self.radar_frame + 1) % 2
        try:
            with self.app.batch_update():
                self._fill_table("live", self.filtered_rows("live"), self.selected_in("live"), time.time())
        except NoMatches:
            return

    def on_resize(self, event):
        self._sync_preview_visibility()
        self.render_preview()
        if self._preview_data is None or len(self._preview_data["posts"]) < min(
            self._preview_data["total"], self.preview_height - 3,
        ):
            self.request_preview()

    def _sync_preview_visibility(self):
        try:
            height = self.size.height or self.app.size.height
            section = self.query_one("#preview-sec")
            section.display = height >= PREVIEW_MIN_TERMINAL
            self.preview_height = max(PREVIEW_MIN_HEIGHT, height * 2 // 5)
            section.styles.height = self.preview_height
        except NoMatches:
            return

    def on_screen_resume(self):
        self.active_table().focus()
        if self.loaded:
            self.poll()

    def filtered_rows(self, tab):
        rows = self.archived if tab == "archived" else self.rooms
        if not self.filter_query:
            return rows
        return matching_rooms(rows, self.filter_query)

    def active_rows(self):
        return self.filtered_rows(self.active_tab)

    def row_id(self, row, archived=None):
        is_arch = self.show_archived if archived is None else archived
        return row["archive_id"] if is_arch else row["room"]

    def poll(self):
        if self.showing:
            self.load()

    def load(self):
        if self.polling:
            return
        self.polling = True
        self.run_worker(self.poll_worker, thread=True, group="poll")

    def poll_worker(self):
        swept = []
        try:
            self.sweep(swept)
            rows, working = self.fetch_live_rooms()
            archived = store.list_archived(self.r)
        except redis.RedisError as exc:
            self.app.call_from_thread(self.apply_error, f"redis: {exc}", swept)
        else:
            self.app.call_from_thread(self.apply, rows, swept, archived, working)

    def sweep(self, swept):
        if self.sweep_due:
            store.sweep_idle(self.r, self.idle_hours, self.retain_seconds, archived=swept)
            self.sweep_due = False

    def fetch_live_rooms(self):
        rows = store.list_rooms(self.r, stall_minutes=self.stall_minutes)
        return rows, {row["room"]: row["working"] for row in rows if row["working"]}

    def note_swept(self, swept):
        if swept:
            names = ", ".join(clean(s["room"]) for s in swept)
            self.notes = f"auto-archived {plural(len(swept), 'idle room')}: {names}"

    def apply(self, rows, swept=(), archived=None, working=None):
        first = not self.loaded
        self.polling = False
        self.loaded = True
        self.error = ""
        self.note_swept(swept)
        keep_live = self.selected_in("live")
        keep_arch = self.selected_in("archived")
        self.rooms = rows
        if archived is not None:
            self.archived = archived
        if working is not None:
            self.working = working
        for row in rows:
            self.seen_counts.setdefault(row["room"], row["messages"])
        if self.pending_archive is not None and not any(
            self.row_id(r, archived=False) == self.pending_archive for r in self.filtered_rows("live")
        ):
            self.pending_archive = None
            self._pending_archive_present = 0
        self.render_rooms(keep_live, keep_arch)
        if first and not self._tab_touched and self._initial_tab == "live" and not self.rooms and self.archived:
            try:
                self.query_one("#tabs", TabbedContent).active = "archived"
            except NoMatches:
                pass
        self.request_preview(force=True)

    def apply_error(self, message, swept=()):
        self.polling = False
        self.loaded = True
        self.error = message
        self.note_swept(swept)
        self.render_header()
        self.render_status()

    def live_cells(self, row, now, *, working=None, radar_frame=0):
        room = row["room"]
        seen = self.seen_counts.setdefault(room, row["messages"])
        counts = self.working if working is None else working
        return room_cells(row, now, working=counts.get(room, 0),
                          unread=max(row["messages"] - seen, 0), radar_frame=radar_frame)

    def _fill_table(self, tab, rows, keep, now):
        table = self.table_for(tab)
        is_arch = tab == "archived"
        built = []
        for row in rows:
            key = self.row_id(row, archived=is_arch)
            cells = archived_cells(row, now) if is_arch else self.live_cells(row, now, radar_frame=self.radar_frame)
            built.append((key, cells))
        fingerprint = [(key, *(cell.plain for cell in cells)) for key, cells in built]
        before = self._rendered[tab]
        if fingerprint == before:
            return
        self._rendered[tab] = fingerprint
        names = [key for key, _ in built]
        if before is not None and names == [key for key, *_ in before]:
            self._update_cells(table, built, before)
        else:
            self._rebuild(table, built, names.index(keep) if keep in names else None)

    @staticmethod
    def _update_cells(table, built, before):
        columns = list(table.columns)
        for (key, cells), (_, *drawn) in zip(built, before):
            for column, cell, old in zip(columns, cells, drawn):
                if cell.plain != old:
                    table.update_cell(key, column, cell, update_width=True)

    @staticmethod
    def _rebuild(table, built, cursor):
        """Textual's clear() forgets the hovered row, and the cursor it moves scrolls itself into view after a refresh."""
        hover, scroll = table.hover_coordinate, table.scroll_y
        table.clear()
        for key, cells in built:
            table.add_row(*cells, key=key)
        if built:
            table.hover_coordinate = hover._replace(row=min(hover.row, len(built) - 1))
        if cursor is not None:
            table.move_cursor(row=cursor)
            table.call_after_refresh(table.scroll_to, y=scroll, animate=False)

    def render_rooms(self, keep_live=None, keep_arch=None):
        try:
            now = time.time()
            live_rows = self.filtered_rows("live")
            arch_rows = self.filtered_rows("archived")
            with self.app.batch_update():
                self._fill_table("live", live_rows, keep_live, now)
                self._fill_table("archived", arch_rows, keep_arch, now)
                tabs = self.query_one("#tabs", TabbedContent)
                tabs.get_tab("live").label = f"Live ({len(live_rows)})"
                tabs.get_tab("archived").label = f"Archived ({len(arch_rows)})"
                self.render_header()
                self.render_hints()
                self.render_status()
        except NoMatches:
            return

    def render_header(self):
        try:
            header = self.query_one("#header", Static)
        except NoMatches:
            return
        header.update(
            picker_header(len(self.rooms), len(self.archived), self.notes, loaded=self.loaded, query=self.filter_query)
        )

    def render_hints(self):
        try:
            hints = self.query_one("#hints", Static)
        except NoMatches:
            return
        hints.update(Text(ARCHIVE_PICKER_HINTS if self.show_archived else PICKER_HINTS, style=DIM))

    def render_status(self):
        try:
            status = self.query_one("#status", Static)
        except NoMatches:
            return
        if self.pending:
            row = next((r for r in self.active_rows() if self.row_id(r) == self.pending), None)
            count = row["messages"] if row else 0
            if self.show_archived:
                room = row["room"] if row else store.archive_room_name(self.pending)
                line = Text(
                    f'Delete archive "{clean(room)}" ({clean(self.pending)}, {plural(count, "message")}) for good? '
                    "press y to confirm, esc cancels",
                    style=f"bold {GOLD}",
                )
            else:
                line = Text(
                    f'Clear "{clean(self.pending)}" and its {plural(count, "message")} for good? '
                    "press y to confirm, esc cancels",
                    style=f"bold {GOLD}",
                )
        elif self.pending_archive:
            line = Text(
                f'Force archive "{clean(self.pending_archive)}" '
                f'({plural(self._pending_archive_present, "member")} present)? '
                "press a again to confirm, esc cancels",
                style=f"bold {GOLD}",
            )
        elif self.error:
            line = Text(self.error, style="bold #ff7b72")
        elif not self.loaded:
            line = Text("Loading rooms...", style=BLUE)
        else:
            line = Text(self.message, style="#c9d1d9")
        status.update(line)

    def render_preview(self):
        try:
            widget = self.query_one("#preview", Static)
        except NoMatches:
            return
        width = max(self.size.width - widget.styles.gutter.width, 1)
        widget.update(preview_view(self._preview_data, width, self.preview_height - 1, time.time()))

    def request_preview(self, *, force=False):
        if not self.showing or not self.query_one("#preview-sec").display:
            return
        sel = self.selected_name()
        if sel is None:
            self._preview_key = None
            self._preview_data = None
            self.render_preview()
            return
        key = ("archive" if self.show_archived else "live", sel, self.preview_height - 3)
        if not force and key == self._preview_key:
            return
        self._preview_key = key
        self.run_worker(lambda: self._load_preview(key), thread=True, exclusive=True, group="preview")

    def _load_preview(self, key):
        kind, ident_val, limit = key
        try:
            if kind == "archive":
                data = fetch_preview(self.r, store.archive_room_name(ident_val), archive_id=ident_val, limit=limit)
            else:
                data = fetch_preview(self.r, ident_val, limit=limit)
        except redis.RedisError:
            return
        self.app.call_from_thread(self._apply_preview, key, data)

    def _apply_preview(self, key, data):
        if key != self._preview_key:
            return
        self._preview_data = data
        self.render_preview()

    def selected_in(self, tab):
        try:
            table = self.table_for(tab)
        except NoMatches:
            return None
        rows = self.filtered_rows(tab)
        if not rows or not 0 <= table.cursor_row < len(rows):
            return None
        return self.row_id(rows[table.cursor_row], archived=tab == "archived")

    def selected_name(self):
        return self.selected_in(self.active_tab)

    def say(self, message):
        self.pending, self.pending_archive, self._pending_archive_present = None, None, 0
        self.message, self.notes = message, ""
        self.render_header()
        self.render_status()

    def check_action(self, action, parameters):
        return not (self.searching and action in BLOCKED_WHILE_PICKER_SEARCHING)

    def on_tabbed_content_tab_activated(self, event):
        with self.app.batch_update():
            if self.pending is not None or self.pending_archive is not None:
                self.pending = None
                self.pending_archive = None
                self._pending_archive_present = 0
                self.message = "cancelled"
            else:
                self.message = ""
            table = self.active_table()
            if not self.searching:
                table.focus()
            table.refresh(layout=True)
            self.render_header()
            self.render_hints()
            self.render_status()
        self.request_preview(force=True)

    def on_data_table_row_highlighted(self, event):
        if event.data_table is self.active_table():
            selected = self.selected_name()
            if (self.pending is not None and selected != self.pending) or (
                self.pending_archive is not None and selected != self.pending_archive
            ):
                self.say("cancelled")
            self.request_preview()

    def on_data_table_row_selected(self, event):
        if self.drop_prompt():
            return
        value = event.row_key.value
        if hasattr(self.app, "open_room"):
            if self.show_archived:
                self.app.open_room(archive_id=value)
            else:
                self.app.open_room(room=value)
        else:
            self.app.exit(("archive", value) if self.show_archived else value)

    def on_key(self, event):
        if (self.pending or self.pending_archive) and event.key not in PICKER_KEYS:
            self.say("cancelled")

    def action_search(self):
        if self.drop_prompt():
            return
        self.searching = True
        self.query_one("#picker-search").display = True
        self.query_one("#foot").add_class("searching")
        inp = self.query_one("#picker-search-input", Input)
        inp.value = self.filter_query
        inp.focus()

    def close_search(self, *, clear=False):
        self.searching = False
        self.query_one("#picker-search").display = False
        self.query_one("#foot").remove_class("searching")
        if clear:
            self.filter_query = ""
            self.query_one("#picker-search-input", Input).value = ""
            self.render_rooms(self.selected_in("live"), self.selected_in("archived"))
            self.request_preview(force=True)
        self.active_table().focus()

    def on_input_changed(self, event):
        if event.input.id != "picker-search-input" or not self.searching:
            return
        self.filter_query = event.value.strip()
        self.render_rooms(self.selected_in("live"), self.selected_in("archived"))
        self.request_preview(force=True)

    def on_input_submitted(self, event):
        if event.input.id == "picker-search-input":
            self.filter_query = event.value.strip()
            self.close_search(clear=not self.filter_query)

    def action_tab(self, tab):
        if self.drop_prompt():
            return
        self._tab_touched = True
        self.query_one("#tabs", TabbedContent).active = tab

    def action_toggle_archived(self):
        self.action_tab("live" if self.show_archived else "archived")

    def action_move(self, delta):
        if self.drop_prompt():
            return
        table = self.active_table()
        table.action_cursor_down() if delta > 0 else table.action_cursor_up()

    def action_settings(self):
        if self.drop_prompt():
            return
        self.app.push_screen(SettingsModal(getattr(self.app, "settings", None) or Settings()))

    def action_help(self):
        if self.drop_prompt():
            return
        self.app.push_screen(HelpModal("thebees rooms · help", PICKER_HELP))

    def action_quit(self):
        self.app.exit()

    def action_refresh_rooms(self):
        if self.drop_prompt():
            return
        self.say("")
        self.poll()

    def action_cancel(self):
        if self.searching:
            self.close_search(clear=True)
            return
        if self.pending or self.pending_archive:
            self.say("cancelled")
            return
        if self.filter_query:
            self.filter_query = ""
            self.query_one("#picker-search-input", Input).value = ""
            self.render_rooms(self.selected_in("live"), self.selected_in("archived"))
            self.request_preview(force=True)
            return
        self.say("")

    def drop_prompt(self):
        was_pending = self.pending is not None or self.pending_archive is not None
        if was_pending:
            self.say("cancelled")
        return was_pending

    def action_archive(self):
        if self.pending is not None:
            self.say("cancelled")
            return
        if self.show_archived:
            if self.drop_prompt():
                return
            self.say("already archived; press u to restore or 1 for Live")
            return
        name = self.selected_name()
        if name is None:
            if self.drop_prompt():
                return
            if self.archived:
                self.say(f"no live rooms; press 2 to view {plural(len(self.archived), 'archived room')}")
            return
        force = self.pending_archive == name
        self.pending_archive = None
        self._pending_archive_present = 0
        self.attempt(name, "archive", lambda: store.archive_room(self.r, name, self.retain_seconds, force=force))

    def action_unarchive(self):
        if self.drop_prompt():
            return
        if not self.show_archived:
            if self.archived:
                self.say("press 2 for Archived, then u to restore")
            return
        aid = self.selected_name()
        if aid is None:
            return
        self.attempt(aid, "unarchive", lambda: store.unarchive_room(self.r, aid))

    def action_clear(self):
        name = self.selected_name()
        if self.drop_prompt() or name is None:
            return
        self.pending = name
        self.render_status()

    def action_confirm(self):
        if self.pending_archive is not None:
            self.say("cancelled")
            return
        name, self.pending = self.pending, None
        if name is None:
            return
        if self.show_archived:
            self.attempt(name, "delete_archive", lambda: store.delete_archive(self.r, name))
        else:
            self.attempt(name, "clear", lambda: store.clear_room(self.r, name))

    def attempt(self, name, verb, call):
        try:
            result = call()
        except redis.RedisError as exc:
            self.say(f"redis: {exc}")
            return
        self.finish(name, result, verb)

    def finish(self, name, result, verb):
        shown = clean(name)
        if result["status"] == "ok":
            if verb == "unarchive":
                self.say(f"restored {clean(result['room'])} ({result['keys']} keys)")
            else:
                undo = cli_command(self.url, "unarchive", result["archive_id"]) if verb == "archive" else ""
                self.say(f"{DONE[verb]} {shown}" + (f" as {result['archive_id']}; `{undo}` brings it back" if undo else ""))
        elif result["status"] == "taken":
            self.say(f"live room already exists ({clean(result['key'])}); archive or clear it first")
        elif result["status"] == "present":
            if verb == "archive":
                self.pending = None
                self.pending_archive = name
                self._pending_archive_present = result["present"]
                self.message, self.notes = "", ""
                self.render_header()
                self.render_status()
            else:
                force = cli_command(self.url, verb, "--room", name, "--force")
                self.say(f"{shown} has {result['present']} member(s) present; `{force}` does it anyway")
        else:
            self.say(f"{shown} is already gone")
        self.poll()


class RoomPicker(App):
    CSS = APP_CSS

    def __init__(self, r, idle_hours=0, retain_seconds=7 * 86400, interval=2.0, url=None, show_archived=False):
        super().__init__()
        self.picker = PickerScreen(
            r, idle_hours=idle_hours, retain_seconds=retain_seconds,
            interval=interval, url=url, show_archived=show_archived,
        )

    def get_default_screen(self):
        return self.picker

    @property
    def rooms(self):
        return self.picker.rooms

    @property
    def archived(self):
        return self.picker.archived

    @property
    def pending(self):
        return self.picker.pending

    @property
    def pending_archive(self):
        return self.picker.pending_archive

    @property
    def notes(self):
        return self.picker.notes

    @property
    def show_archived(self):
        return self.picker.show_archived

    def apply(self, rows, swept=(), archived=None, working=None):
        self.picker.apply(rows, swept=swept, archived=archived, working=working)

    def finish(self, name, result, verb):
        self.picker.finish(name, result, verb)

    def active_table(self):
        return self.picker.active_table()

    def selected_name(self):
        return self.picker.selected_name()

    def poll(self):
        self.picker.poll()


class ThebeesApp(App):
    """Single-App host for PickerScreen and BoardScreen so transitions stay in one alternate screen."""

    CSS = APP_CSS

    def __init__(
        self, r, room=None, url=None, archive_id=None, start_archived=False,
        idle_hours=0, retain_seconds=7 * 86400, picker_interval=2.0, board_interval=1.0,
        opener=None, bell=False, copier=None, settings=None, hive_full=False,
    ):
        super().__init__()
        self.r = r
        self.settings = settings or Settings()
        self.hive_full = hive_full
        self.url = url or store.default_url()
        self.idle_hours = idle_hours
        self.retain_seconds = retain_seconds
        self.picker_interval = picker_interval
        self.board_interval = board_interval
        self.opener = opener
        self.bell_enabled = bell
        self.copier = copier
        self._init_room = room
        self._init_archive_id = archive_id
        self._init_archived = start_archived

    def get_default_screen(self):
        return self._make_picker(show_archived=self._init_archived or self._init_archive_id is not None)

    def on_mount(self):
        if self._init_archive_id is not None or self._init_room is not None:
            self.open_room(self._init_room, archive_id=self._init_archive_id)
        else:
            self.set_tab_title("thebees")

    def set_tab_title(self, text):
        self.write_terminal(f"\x1b]2;{TAB_ICON} {store.terminal_line(text)}\x07")

    def write_terminal(self, sequence):
        if self._driver and not self.is_headless:
            self._driver.write(sequence)
            self._driver.flush()

    def _make_picker(self, show_archived=False):
        return PickerScreen(
            self.r, self.idle_hours, self.retain_seconds,
            interval=self.picker_interval, url=self.url, show_archived=show_archived,
        )

    def _make_board(self, room, archive_id=None):
        return BoardScreen(
            self.r, room, interval=self.board_interval, opener=self.opener,
            archive_id=archive_id, bell=self.bell_enabled, copier=self.copier,
            settings=self.settings, hive_full=self.hive_full,
        )

    def open_room(self, room=None, archive_id=None):
        source = self.screen
        target = self._make_board(room, archive_id=archive_id)
        if isinstance(source, BoardScreen):
            if source.state.room == target.state.room and source.state.archive_id == archive_id:
                return
            self.mark_seen(source)
            old, new = source.state, target.state
            new.view, new.hive_full, new.focus = old.view, old.hive_full, old.focus
            new.overview_mode = old.overview_mode
            new.bell = old.bell
            new.set_message(old.show_message)
            self.switch_screen(target)
        else:
            self.push_screen(target)
        self.set_tab_title(f"{target.state.room} (archived)" if archive_id else target.state.room)

    def mark_seen(self, board):
        state = board.state
        if state.loaded and not state.archived:
            self.screen_stack[0].seen_counts[state.room] = len(state.posts)

    async def step_room(self, source, delta):
        try:
            rows = await asyncio.to_thread(store.list_rooms, self.r)
        except redis.RedisError as exc:
            if self.screen is source:
                source.say(f"redis: {exc}", ERROR_STYLE)
            return
        if self.screen is not source or source.state.typing:
            return
        names = [row["room"] for row in rows]
        current = source.state.room
        index = names.index(current) if current in names else (-1 if delta > 0 else len(names))
        target = index + delta
        if 0 <= target < len(names):
            self.open_room(names[target])

    def show_room_switcher(self, source):
        self.mark_seen(source)
        picker = self.screen_stack[0]
        self.push_screen(
            RoomSwitchModal(picker, None if source.state.archived else source.state.room),
            lambda room: self.open_room(room) if room is not None and self.screen is source else None,
        )

    def show_picker(self, archived=False):
        if len(self.screen_stack) > 1:
            if isinstance(self.screen, BoardScreen):
                self.mark_seen(self.screen)
            self.pop_screen()
            self.set_tab_title("thebees")

    async def on_event(self, event):
        if isinstance(event, events.Key) and self.screen_stack and isinstance(self.screen, BoardScreen) and self.screen.handle_pending_key(event):
            return
        await super().on_event(event)


def browse(r, room, url=None, archive_id=None, start_archived=False, bell=False, settings=None, hive_full=False):
    """Run the picker and boards inside a single Textual App with no alternate-screen teardown between views."""
    ThebeesApp(
        r,
        room=room,
        url=url or store.default_url(),
        archive_id=archive_id,
        start_archived=start_archived,
        idle_hours=store.archive_idle_hours(),
        retain_seconds=store.archive_retain_seconds(),
        bell=bell,
        settings=settings,
        hive_full=hive_full,
    ).run()


def run_board(args):
    try:
        r = store.connect(args.url)
    except redis.RedisError as exc:
        sys.stderr.write(f"thebees board: cannot reach Redis at {args.url}: {exc}\n")
        return 1
    archive_id = getattr(args, "archive", None)
    start_archived = getattr(args, "archived", False)
    bell = getattr(args, "bell", False)
    view = getattr(args, "view", None)
    settings = Settings(default_path(), **({"view": view} if view else {}))
    room = args.room if (getattr(args, "room_given", False) and not archive_id) else None
    gc.collect()
    gc.freeze()
    with saved_tab_title():
        browse(
            r, room, args.url, archive_id=archive_id, start_archived=start_archived, bell=bell,
            settings=settings, hive_full=view == "hive",
        )
    return 0


@contextlib.contextmanager
def saved_tab_title():
    """Have the terminal remember its title and put it back on exit."""
    if not sys.stdout.isatty():
        yield
        return
    sys.stdout.write("\x1b[22;2t")
    sys.stdout.flush()
    try:
        yield
    finally:
        sys.stdout.write("\x1b]2;\x07\x1b[23;2t")
        sys.stdout.flush()
