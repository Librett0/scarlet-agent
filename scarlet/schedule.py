"""schedule.py - scheduled tasks ("automations") for Scarlet.

Each schedule runs a prompt on a rule: an interval ("every 30m", "every 2h"), a daily time ("daily 09:00"),
a weekly one ("weekly mon,thu 18:30") or an RFC 5545 subset ("RRULE:FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
"RRULE:FREQ=WEEKLY;BYDAY=MO,TH;BYHOUR=18;BYMINUTE=30", "RRULE:FREQ=HOURLY;INTERVAL=2",
"RRULE:FREQ=MINUTELY;INTERVAL=30"). Everything is stored in one JSON file (SCARLET_SCHEDULES or
~/.config/scarlet/schedules.json) and written atomically.

Runs go through the server's start callback: a "chat" schedule starts a chat with the prompt, a "worker"
schedule starts a worker in its cwd. The Runner thread checks for due schedules every `every` seconds and
marks each with its result (or "error: ..."). A schedule with only_idle waits until the machine is idle.
"""
import datetime
import json
import os
import secrets
import threading
import time

import paths

KINDS = ("chat", "worker")
WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
RRULE_DAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
KEEP_RUNS = 20


def _save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return []
    except ValueError:   # a damaged file must not stop the server: keep it aside and start empty
        os.replace(path, path + ".damaged")
        return []


def _time(hour, minute, text):
    """Validated hour and minute as strings (a bad RRULE BYHOUR would otherwise fail later, in the runner)."""
    try:
        h, m = int(hour), int(minute)
        datetime.datetime(2000, 1, 1, h, m)
    except (TypeError, ValueError):
        raise ValueError(f"bad time in {text!r}: hour 0-23 and minute 0-59")
    return str(h), str(m)


def parse_rule(text):
    """Parse a rule into a dict: {"kind": ..., ...}. Raises ValueError with a clear message."""
    text = (text or "").strip()
    if not text:
        raise ValueError("empty rule")
    if text.upper().startswith("RRULE:"):
        parts = {}
        for item in text[len("RRULE:"):].split(";"):
            if not item.strip():
                continue
            key, _, value = item.partition("=")
            parts[key.strip().upper()] = value.strip().upper()
        freq = parts.get("FREQ")
        try:
            interval = int(parts.get("INTERVAL", "1") or 1)
        except ValueError:
            raise ValueError(f"RRULE INTERVAL must be a whole number, got {parts.get('INTERVAL')}")
        if interval < 1:
            raise ValueError("RRULE INTERVAL must be at least 1")
        if freq == "DAILY":
            hour, minute = _time(parts.get("BYHOUR", "9"), parts.get("BYMINUTE", "0"), text)
            rule = {"kind": "daily", "hour": hour, "minute": minute}
        elif freq == "WEEKLY":
            days = [d.strip() for d in parts.get("BYDAY", "MO").split(",") if d.strip()]
            if not days or any(d not in RRULE_DAYS for d in days):
                raise ValueError(f"RRULE WEEKLY needs BYDAY of {','.join(RRULE_DAYS)}, got {parts.get('BYDAY')}")
            hour, minute = _time(parts.get("BYHOUR", "9"), parts.get("BYMINUTE", "0"), text)
            rule = {"kind": "weekly", "days": sorted({RRULE_DAYS[d] for d in days}), "hour": hour, "minute": minute}
        elif freq == "HOURLY":
            rule = {"kind": "interval", "seconds": interval * 3600}
        elif freq == "MINUTELY":
            if interval < 5:
                raise ValueError("RRULE FREQ=MINUTELY needs INTERVAL >= 5")
            rule = {"kind": "interval", "seconds": interval * 60}
        else:
            raise ValueError(f"RRULE FREQ must be DAILY, WEEKLY, HOURLY or MINUTELY, got {freq}")
        rule["text"] = text
        return rule
    words = text.lower().split()
    if words[0] == "every":
        try:
            value = int(words[1][:-1])
            unit = words[1][-1].lower()
        except (IndexError, ValueError):
            raise ValueError(f"cannot read interval {text!r}, expected e.g. 'every 30m' or 'every 2h'")
        if value < 1:
            raise ValueError(f"the interval must be at least 1 in {text!r}")
        if unit == "m":
            if value < 5:
                raise ValueError("'every' in minutes needs at least 5 (e.g. 'every 30m')")
            rule = {"kind": "interval", "seconds": value * 60}
        elif unit == "h":
            rule = {"kind": "interval", "seconds": value * 3600}
        else:
            raise ValueError(f"unit {unit!r} must be 'm' or 'h' in {text!r}")
    elif words[0] == "daily":
        try:
            hh, mm = words[1].split(":")
            hour, minute = int(hh), int(mm)
            datetime.datetime(2000, 1, 1, hour, minute)
        except (IndexError, ValueError):
            raise ValueError(f"daily needs a time like 'daily 09:00', got {text!r}")
        rule = {"kind": "daily", "hour": str(hour), "minute": str(minute)}
    elif words[0] == "weekly":
        try:
            names = words[1].split(",")
            if any(n not in WEEKDAYS for n in names):
                raise ValueError(f"bad weekday in {text!r}; use {','.join(WEEKDAYS)}")
            days = sorted({WEEKDAYS[n] for n in names})
            hh, mm = words[2].split(":")
            hour, minute = int(hh), int(mm)
            datetime.datetime(2000, 1, 1, hour, minute)
        except (IndexError, ValueError):
            raise ValueError(f"weekly needs days and a time like 'weekly mon,thu 18:30', got {text!r}")
        rule = {"kind": "weekly", "days": days, "hour": str(hour), "minute": str(minute)}
    else:
        raise ValueError(f"rule must start with 'every', 'daily', 'weekly' or 'RRULE:', got {text!r}")
    rule["text"] = text
    return rule


def next_run(rule, after):
    """The first moment strictly after `after` (epoch, local time) for a parsed rule."""
    kind = rule["kind"]
    if kind == "interval":
        return after + rule["seconds"]
    hour, minute = int(rule["hour"]), int(rule["minute"])
    moment = datetime.datetime.fromtimestamp(after)
    day = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if kind == "daily":
        if day.timestamp() <= after:
            day += datetime.timedelta(days=1)
        return day.timestamp()
    days = sorted(rule["days"])
    for step in range(8):
        candidate = day + datetime.timedelta(days=step)
        if candidate.weekday() in days and candidate.timestamp() > after:
            return candidate.timestamp()
    raise ValueError("weekly rule found no matching day")


class Schedules:
    def __init__(self, path=None, clock=time.time):
        self.path = path or os.environ.get("SCARLET_SCHEDULES") or os.path.join(paths.CONFIG, "schedules.json")
        self.clock = clock
        self._data = _load(self.path)
        self.lock = threading.RLock()   # the runner thread and the server's requests both change the list

    def _find(self, sid):
        for item in self._data:
            if item["id"] == sid:
                return item
        raise KeyError(f"no schedule {sid}")

    def list(self):
        with self.lock:
            items = sorted(self._data, key=lambda s: (0 if s["enabled"] else 1,
                                                      s["next_run"] if s["next_run"] is not None else float("inf")))
            return [dict(item) for item in items]

    def add(self, title, kind, prompt, rule, cwd=None, only_idle=False):
        with self.lock:
            if kind not in KINDS:
                raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
            if not (prompt or "").strip():
                raise ValueError("prompt must not be empty")
            parsed = parse_rule(rule)
            if kind == "worker" and not (cwd and os.path.isdir(cwd)):
                raise ValueError("a worker schedule needs an existing cwd directory")
            now = self.clock()
            item = {"id": secrets.token_hex(4), "title": title or prompt[:40], "kind": kind, "prompt": prompt,
                    "cwd": cwd, "rule": rule, "enabled": True, "created": now, "last_run": None,
                    "next_run": next_run(parsed, now), "runs": [], "only_idle": bool(only_idle)}
            self._data.append(item)
            _save(self.path, self._data)
            return dict(item)

    def update(self, sid, **changes):
        with self.lock:
            item = self._find(sid)
            allowed = ("title", "prompt", "rule", "enabled", "cwd", "only_idle")
            was_enabled = item["enabled"]
            rule_changed = False
            for key, value in changes.items():
                if key not in allowed:
                    raise ValueError(f"unknown field {key!r}; allowed: {','.join(allowed)}")
                if key == "rule":
                    parse_rule(value)
                    rule_changed = True
                if key == "cwd" and item["kind"] == "worker" and value and not os.path.isdir(value):
                    raise ValueError(f"cwd {value!r} is not a directory")
                item[key] = value
            if rule_changed or (item["enabled"] and not was_enabled):
                item["next_run"] = next_run(parse_rule(item["rule"]), self.clock())
            _save(self.path, self._data)
            return dict(item)

    def remove(self, sid):
        with self.lock:
            try:
                self._find(sid)
            except KeyError:
                return False
            self._data = [item for item in self._data if item["id"] != sid]
            _save(self.path, self._data)
            return True

    def due(self):
        with self.lock:
            now = self.clock()
            return [dict(item) for item in self._data if item["enabled"] and item["next_run"] is not None
                    and item["next_run"] <= now]

    def mark_run(self, sid, result):
        with self.lock:
            item = self._find(sid)
            item["last_run"] = self.clock()
            item["runs"].append({"at": item["last_run"], "result": result})
            item["runs"] = item["runs"][-KEEP_RUNS:]
            item["next_run"] = next_run(parse_rule(item["rule"]), self.clock())
            _save(self.path, self._data)
            return dict(item)

    def run_now(self, sid):
        with self.lock:
            item = self._find(sid)
            item["next_run"] = self.clock()
            _save(self.path, self._data)
            return dict(item)


class Runner:
    """Checks for due schedules in a daemon thread; start(schedule) -> str runs one."""

    def __init__(self, schedules, start, idle=lambda: True, every=30):
        self.schedules = schedules
        self.start_fn = start
        self.idle = idle
        self.every = every
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        def loop():
            while not self._stop.wait(self.every):
                try:
                    self.tick()
                except Exception:
                    pass
        self._thread = threading.Thread(target=loop, daemon=True, name="scarlet-schedules")
        self._thread.start()

    def stop(self):
        self._stop.set()

    def tick(self):
        for item in self.schedules.due():
            if item["only_idle"] and not self.idle():
                continue  # try again next tick
            try:
                result = self.start_fn(item) or "done"
            except Exception as exc:
                result = f"error: {exc}"
            self.schedules.mark_run(item["id"], result)
