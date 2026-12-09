"""python3 -m unittest tests.test_terminal -v  (from the repository root; no network, temporary folders only)"""
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scarlet")
sys.path.insert(0, HERE)
import terminal  # noqa: E402

SHELL = "/bin/sh"


class TerminalsTests(unittest.TestCase):
    def setUp(self):
        self.terminals = terminal.Terminals()
        self.cwd = tempfile.mkdtemp(prefix="scarlet-terminal-")

    def tearDown(self):
        self.terminals.close_all()
        shutil.rmtree(self.cwd, ignore_errors=True)

    def read_until(self, id, after=0, needle="END", timeout=10.0):
        """Read repeatedly (waiting) until needle shows up; returns the combined text."""
        deadline = time.time() + timeout
        text = ""
        while time.time() < deadline:
            out = self.terminals.read(id, after=after, wait=0.3)
            text += out["data"]
            after = out["next"]
            if needle in text:
                # let the command settle: read until no more bytes arrive
                while True:
                    out = self.terminals.read(id, after=after, wait=0.3)
                    if not out["data"]:
                        break
                    text += out["data"]
                    after = out["next"]
                return text
        self.fail("never saw %r; got %r" % (needle, text[-2000:]))

    def test_open_write_read_echo(self):
        id = self.terminals.open(self.cwd, shell=SHELL)
        self.assertEqual(len(id), 8)
        self.terminals.write(id, "echo hello-$((40+2))\n")
        self.assertIn("hello-42", self.read_until(id, needle="hello-42"))

    def test_pwd(self):
        id = self.terminals.open(self.cwd, shell=SHELL)
        self.terminals.write(id, "pwd; echo PWMDONE\n")
        text = self.read_until(id, needle="PWMDONE")
        self.assertIn(os.path.realpath(self.cwd), text)

    def test_old_offset_after_ring_buffer(self):
        id = self.terminals.open(self.cwd, shell=SHELL)
        self.terminals.write(id, "head -c 700000 /dev/zero | tr '\\0' a; echo BIGEND\n")
        text = self.read_until(id, after=0, needle="BIGEND")
        self.assertIn("BIGEND", text)
        # more than 512 KiB was produced, so an old offset must start from the kept buffer's start
        self.assertGreater(self.terminals.sessions[id].total, terminal.KEEP)
        again = self.terminals.read(id, after=0, wait=1.0)
        self.assertLess(len(again["data"]), 700000)  # only the kept tail is available

    def test_resize_and_stty_size(self):
        id = self.terminals.open(self.cwd, shell=SHELL)
        self.terminals.resize(id, cols=120, rows=40)
        self.terminals.write(id, "stty size\n")
        self.assertIn("40 120", self.read_until(id, needle="40 120"))

    def test_close(self):
        id = self.terminals.open(self.cwd, shell=SHELL)
        self.terminals.close(id)
        self.assertNotIn(id, [s["id"] for s in self.terminals.list()])
        with self.assertRaises(KeyError):
            self.terminals.read(id)

    def test_exit_code(self):
        id = self.terminals.open(self.cwd, shell=SHELL)
        self.terminals.write(id, "exit 3\n")
        deadline = time.time() + 10.0
        out = self.terminals.read(id, wait=5.0)
        while out["alive"] and time.time() < deadline:
            out = self.terminals.read(id, wait=5.0)
        self.assertFalse(out["alive"])
        self.assertEqual(out["exit"], 3)

    def test_open_missing_folder(self):
        with self.assertRaises(ValueError):
            self.terminals.open(os.path.join(self.cwd, "nope"), shell=SHELL)

    def test_max_sessions(self):
        ids = [self.terminals.open(self.cwd, shell=SHELL) for _ in range(6)]
        self.assertEqual(len(self.terminals.list()), 6)
        with self.assertRaises(ValueError):
            self.terminals.open(self.cwd, shell=SHELL)
        self.terminals.close(ids[0])

    def test_reap_idle(self):
        id = self.terminals.open(self.cwd, shell=SHELL)
        time.sleep(0.05)
        self.terminals.reap(idle=0)
        self.assertEqual(self.terminals.list(), [])
        with self.assertRaises(KeyError):
            self.terminals.read(id)


if __name__ == "__main__":
    unittest.main()
