"""python3 -m unittest tests.test_schedule -v  (from the repository root)"""
import datetime
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scarlet")
sys.path.insert(0, HERE)
import schedule  # noqa: E402


def ts(y, mo, d, hh=12, mm=0):
    return datetime.datetime(y, mo, d, hh, mm).timestamp()


class Clock(list):
    """A clock backed by a list: set self[0] to move time."""

    def __init__(self, at):
        super().__init__([at])

    def __call__(self):
        return self[0]

    def advance(self, seconds):
        self[0] += seconds


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="scarlet-sched-")
        self.path = os.path.join(self.tmp, "schedules.json")
        self.clock = Clock(ts(2026, 12, 9, 8, 0))

    def make(self, **kw):
        return schedule.Schedules(self.path, clock=kw.pop("clock", self.clock))

    def test_rule_forms(self):
        self.assertEqual(schedule.parse_rule("every 30m"),
                         {"kind": "interval", "seconds": 1800, "text": "every 30m"})
        self.assertEqual(schedule.parse_rule("every 2h"),
                         {"kind": "interval", "seconds": 7200, "text": "every 2h"})
        daily = schedule.parse_rule("daily 09:00")
        self.assertEqual((daily["kind"], daily["hour"], daily["minute"]), ("daily", "9", "0"))
        weekly = schedule.parse_rule("weekly mon,thu 18:30")
        self.assertEqual((weekly["kind"], weekly["days"], weekly["hour"], weekly["minute"]),
                         ("weekly", [0, 3], "18", "30"))
        rrule = schedule.parse_rule("RRULE:FREQ=DAILY;BYHOUR=9;BYMINUTE=0")
        self.assertEqual((rrule["kind"], rrule["hour"], rrule["minute"]), ("daily", "9", "0"))
        rrule = schedule.parse_rule("RRULE:FREQ=WEEKLY;BYDAY=MO,TH;BYHOUR=18;BYMINUTE=30")
        self.assertEqual((rrule["kind"], rrule["days"]), ("weekly", [0, 3]))
        rrule = schedule.parse_rule("RRULE:FREQ=HOURLY;INTERVAL=2")
        self.assertEqual((rrule["kind"], rrule["seconds"]), ("interval", 7200))
        rrule = schedule.parse_rule("RRULE:FREQ=MINUTELY;INTERVAL=30")
        self.assertEqual((rrule["kind"], rrule["seconds"]), ("interval", 1800))
        self.assertEqual(schedule.parse_rule("RRULE:FREQ=HOURLY")["seconds"], 3600)

    def test_bad_rules(self):
        for text in ("", "sometimes", "every 2m", "every", "daily", "daily 25:00", "weekly",
                     "weekly mon", "weekly frid 18:00", "RRULE:FREQ=YEARLY",
                     "RRULE:FREQ=MINUTELY;INTERVAL=2", "RRULE:FREQ=WEEKLY;BYDAY=XX"):
            with self.assertRaises(ValueError):
                schedule.parse_rule(text)

    def test_next_run_daily_before_and_after(self):
        rule = schedule.parse_rule("daily 09:00")
        before = ts(2026, 12, 9, 7, 0)
        self.assertEqual(schedule.next_run(rule, before), ts(2026, 12, 9, 9, 0))
        after = ts(2026, 12, 9, 9, 30)
        self.assertEqual(schedule.next_run(rule, after), ts(2026, 12, 10, 9, 0))

    def test_next_run_weekly_across_week(self):
        # 2026-12-09 is a Wednesday; next mon,thu is Friday? no: thu is 12-10, then mon 12-14.
        rule = schedule.parse_rule("weekly mon,thu 18:30")
        self.assertEqual(schedule.next_run(rule, ts(2026, 12, 9, 8, 0)), ts(2026, 12, 10, 18, 30))
        self.assertEqual(schedule.next_run(rule, ts(2026, 12, 10, 19, 0)), ts(2026, 12, 14, 18, 30))

    def test_next_run_hourly_interval(self):
        rule = schedule.parse_rule("RRULE:FREQ=HOURLY;INTERVAL=2")
        self.assertEqual(schedule.next_run(rule, ts(2026, 12, 9, 8, 0)), ts(2026, 12, 9, 10, 0))

    def test_add_update_remove_persist(self):
        s = self.make()
        item = s.add("Backup", "chat", "Back everything up", "daily 09:00")
        self.assertEqual(len(s.list()), 1)
        s.update(item["id"], title="Backups", only_idle=True)
        s2 = self.make()
        fresh = s2.list()[0]
        self.assertEqual(fresh["title"], "Backups")
        self.assertTrue(fresh["only_idle"])
        self.assertEqual(fresh["next_run"], item["next_run"])
        # a rule change recomputes next_run at the new clock time
        self.clock.advance(3600)
        s2.update(fresh["id"], rule="every 30m")
        self.assertEqual(self.make().list()[0]["next_run"], self.clock() + 1800)
        self.assertTrue(s2.remove(fresh["id"]))
        self.assertFalse(s2.remove(fresh["id"]))
        self.assertEqual(self.make().list(), [])
        with open(self.path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), [])

    def test_worker_needs_existing_cwd(self):
        s = self.make()
        with self.assertRaises(ValueError):
            s.add("W", "worker", "Work", "every 30m", cwd=os.path.join(self.tmp, "nope"))
        real = os.path.join(self.tmp, "work")
        os.makedirs(real)
        item = s.add("W", "worker", "Work", "every 30m", cwd=real)
        self.assertEqual(item["cwd"], real)

    def test_due_and_mark_run(self):
        s = self.make()
        item = s.add("Chat", "chat", "Ping", "every 30m")
        self.assertEqual(s.due(), [])
        self.clock.advance(1800)
        self.assertEqual([d["id"] for d in s.due()], [item["id"]])
        updated = s.mark_run(item["id"], "ok")
        self.assertEqual(updated["last_run"], self.clock())
        self.assertEqual(updated["next_run"], self.clock() + 1800)
        self.assertEqual(s.due(), [])
        for i in range(25):
            self.clock.advance(1800)
            s.mark_run(item["id"], f"r{i}")
        self.assertEqual(len(s.list()[0]["runs"]), 20)
        self.assertEqual(s.list()[0]["runs"][-1]["result"], "r24")

    def test_run_now(self):
        s = self.make()
        item = s.add("Chat", "chat", "Ping", "daily 09:00")
        self.assertNotEqual(item["next_run"], self.clock())
        self.clock.advance(120)
        s.run_now(item["id"])
        self.assertEqual(s.due()[0]["id"], item["id"])

    def test_disabled_never_due(self):
        s = self.make()
        item = s.add("Chat", "chat", "Ping", "every 30m")
        s.update(item["id"], enabled=False)
        self.clock.advance(3600)
        self.assertEqual(s.due(), [])
        s.update(item["id"], enabled=True)  # re-enable recomputes from now (09:00 + 30m)
        self.assertEqual(s.due(), [])
        self.clock.advance(1800)
        self.assertEqual([d["id"] for d in s.due()], [item["id"]])

    def test_runner_tick(self):
        s = self.make()
        started = []
        def start(item):
            started.append(item["id"])
            if item["prompt"] == "Boom":
                raise RuntimeError("kaboom")
            return f"ran {item['id'][:4]}"
        runner = schedule.Runner(s, start=start)
        due_item = s.add("Chat", "chat", "Ping", "every 30m")
        idle_item = s.add("Idle", "chat", "Deep clean", "every 30m", only_idle=True)
        bad_item = s.add("Bad", "chat", "Boom", "every 30m")
        off_item = s.add("Off", "chat", "Nope", "every 30m")
        s.update(off_item["id"], enabled=False)
        self.assertEqual(s.due(), [])
        self.clock.advance(1800)
        runner.tick()
        items = {item["id"]: item for item in s.list()}
        self.assertEqual(items[bad_item["id"]]["runs"][-1]["result"], "error: kaboom")
        # skipping only_idle when not idle: tick again with idle False; the idle item keeps waiting
        runner2 = schedule.Runner(s, start=lambda item: "ok", idle=lambda: False, every=1)
        for item_id in (due_item["id"], idle_item["id"]):
            s.mark_run(item_id, "seed")
        self.clock.advance(1800)
        runner2.tick()
        items = {item["id"]: item for item in s.list()}
        self.assertEqual(items[idle_item["id"]]["runs"][-1]["result"], "seed")  # still skipped
        self.assertEqual(items[due_item["id"]]["runs"][-1]["result"], "ok")
        # once idle again, the idle item runs
        runner3 = schedule.Runner(s, start=lambda item: "ok", idle=lambda: True, every=1)
        self.clock.advance(1800)
        runner3.tick()
        items = {item["id"]: item for item in s.list()}
        self.assertEqual(items[idle_item["id"]]["runs"][-1]["result"], "ok")
        # disabled item stayed untouched
        self.assertEqual(items[off_item["id"]]["runs"], [])

    def test_runner_thread_runs(self):
        import time
        s = self.make(clock=time.time)
        item = s.add("Chat", "chat", "Ping", "every 30m")
        s.run_now(item["id"])  # due right away
        ran = []
        runner = schedule.Runner(s, start=lambda item: ran.append(item["id"]) or "done", every=1)
        runner.start()
        deadline = time.time() + 5
        while time.time() < deadline and not ran:
            time.sleep(0.1)
        runner.stop()
        self.assertEqual(len(ran), 1)
        self.assertEqual(s.list()[0]["runs"][-1]["result"], "done")



class Review(unittest.TestCase):
    """Added in review."""

    def test_zero_and_bad_values_are_refused(self):
        for bad in ("every 0h", "every 0m", "RRULE:FREQ=HOURLY;INTERVAL=0", "RRULE:FREQ=DAILY;BYHOUR=25",
                    "RRULE:FREQ=WEEKLY;BYDAY=MO;BYMINUTE=61", "RRULE:FREQ=HOURLY;INTERVAL=x"):
            with self.assertRaises(ValueError, msg=bad):
                schedule.parse_rule(bad)

    def test_a_damaged_file_starts_empty_and_is_kept_aside(self):
        d = tempfile.mkdtemp(); p = os.path.join(d, "s.json")
        with open(p, "w") as f:
            f.write("{not json")
        self.assertEqual(schedule.Schedules(p).list(), [])
        self.assertTrue(os.path.exists(p + ".damaged"))

if __name__ == "__main__":
    unittest.main()
