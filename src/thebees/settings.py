"""Board preferences, kept in their own JSON file so the hand-written config.yaml is never rewritten."""
import json
import os
import tempfile

VIEWS = ("cards", "hive")
OVERVIEW_MODES = ("auto", "on", "off")
# key: (label, choices, the words shown for each choice). The first choice is the default.
OPTIONS = {
    "view": ("Roster view", VIEWS, VIEWS),
    "bell": ("Alert bell", (False, True), ("off", "on")),
    "message": ("Message pane", (True, False), ("shown", "hidden")),
    "overview": ("Overview panel", OVERVIEW_MODES, OVERVIEW_MODES),
}


def _path_present(path):
    try:
        os.stat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def default_path():
    if os.environ.get("THEBEES_BOARD_SETTINGS"):
        return os.environ["THEBEES_BOARD_SETTINGS"]
    primary = os.path.expanduser("~/.config/thebees/board.json")
    if _path_present(primary):
        return primary
    legacy = os.path.expanduser("~/.config/swarm/board.json")
    if _path_present(legacy):
        return legacy
    return primary


def read(path):
    """(saved values, problem). A missing file is empty; an unreadable one is empty with a problem."""
    try:
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
    except FileNotFoundError:
        return {}, ""
    except OSError as exc:
        return {}, f"cannot read {path}: {exc.strerror}"
    except ValueError:
        return {}, f"{path} is not valid JSON; using defaults"
    if not isinstance(saved, dict):
        return {}, f"{path} is not a JSON object; using defaults"
    return saved, ""


def write(path, values):
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=folder, prefix=".board-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as f:
            json.dump(values, f, indent=2)
            f.write("\n")
        os.replace(temp, path)
    except OSError:
        os.unlink(temp)
        raise


class Settings:
    """Current preferences. Without a path nothing is read or saved. Overrides last for this run only."""

    def __init__(self, path=None, **overrides):
        self.path = path
        saved, self.problem = read(path) if path else ({}, "")
        self.values = {key: self.valid(key, saved.get(key)) for key in OPTIONS}
        self.values.update(overrides)

    @staticmethod
    def valid(key, value):
        choices = OPTIONS[key][1]
        return next((c for c in choices if c == value and type(c) is type(value)), choices[0])

    def __getitem__(self, key):
        return self.values[key]

    def words(self, key):
        _, choices, words = OPTIONS[key]
        return words[choices.index(self[key])]

    def step(self, key, delta):
        """Move to the next choice and save that key alone, so boards open side by side keep each other's changes."""
        choices = OPTIONS[key][1]
        self.values[key] = choices[(choices.index(self[key]) + delta) % len(choices)]
        if not self.path:
            return ""
        saved, _ = read(self.path)
        try:
            write(self.path, {**saved, key: self.values[key]})
        except OSError as exc:
            return f"not saved: {exc.strerror}"
        return ""
