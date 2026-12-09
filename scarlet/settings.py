"""settings.py - Scarlet's own settings (~/.config/scarlet/settings.json), changed from the app's gear.

  auto_load         load the model when something needs it (a message, a worker, another AI) instead of refusing
  idle_unload_min   unload the model after this many idle minutes (0 = never), so the PC gets its memory back
"""
import json
import os
import threading

import paths

FILE = os.path.join(paths.CONFIG, "settings.json")
DEFAULTS = {"auto_load": True, "idle_unload_min": 20, "browser": True}
_lock = threading.Lock()


def get():
    try:
        with open(FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    return {**DEFAULTS, **{k: v for k, v in data.items() if k in DEFAULTS}}


def update(changes):
    """Validated changes; returns the new settings. Unknown keys and wrong types are refused."""
    with _lock:
        now = get()
        for key, value in changes.items():
            if key in ("auto_load", "browser") and isinstance(value, bool):
                now[key] = value
            elif key == "idle_unload_min" and isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 24 * 60:
                now[key] = value
            else:
                raise ValueError(f"bad setting {key}={value!r}")
        os.makedirs(os.path.dirname(FILE), exist_ok=True)
        with open(FILE + ".tmp", "w") as f:
            json.dump(now, f, indent=1)
        os.replace(FILE + ".tmp", FILE)
        return now
