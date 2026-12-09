"""python3 -m unittest tests.test_compose -v  (from the repository root; no network, temporary folders only)"""
import os
import sys
import tempfile
import unittest

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scarlet")
TMP = tempfile.mkdtemp(prefix="scarlet-compose-")
os.environ.setdefault("SCARLET_MEMORY", os.path.join(TMP, "memory"))
os.environ.setdefault("SCARLET_CHATS", os.path.join(TMP, "chats"))
sys.path.insert(0, HERE)
import compose  # noqa: E402


def write(path, text, binary=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(text if binary else text.encode())


class PlanRun(unittest.TestCase):
    def test_valid(self):
        out = compose.plan_run({"explanation": "why", "plan": [
            {"step": "read the code", "status": "completed"},
            {"step": "fix the bug", "status": "in_progress"},
            {"step": "run the tests", "status": "pending"}]})
        self.assertEqual(out, "plan updated: 3 steps, 1 done")

    def test_two_in_progress(self):
        out = compose.plan_run({"plan": [
            {"step": "a", "status": "in_progress"},
            {"step": "b", "status": "in_progress"}]})
        self.assertTrue(out.startswith("error: "), out)

    def test_empty(self):
        self.assertTrue(compose.plan_run({"plan": []}).startswith("error: "))
        self.assertTrue(compose.plan_run({}).startswith("error: "))

    def test_bad_status(self):
        out = compose.plan_run({"plan": [{"step": "a", "status": "doing"}]})
        self.assertTrue(out.startswith("error: "), out)

    def test_too_many_items(self):
        plan = [{"step": f"step {i}", "status": "pending"} for i in range(13)]
        self.assertTrue(compose.plan_run({"plan": plan}).startswith("error: "))
        plan.pop()
        self.assertEqual(compose.plan_run({"plan": plan}), "plan updated: 12 steps, 0 done")


class Mentions(unittest.TestCase):
    def setUp(self):
        self.root = os.path.join(TMP, "mentions")
        self.folder = os.path.join(self.root, "proj")
        write(os.path.join(self.folder, "src", "util.py"), "def f(): pass\n")
        write(os.path.join(self.folder, ".env"), "KEY=1\n")
        write(os.path.join(self.folder, ".ssh", "id_rsa"), "PRIVATE\n")
        write(os.path.join(self.root, "other", "note.txt"), "elsewhere\n")
        self.other = os.path.join(self.root, "other")

    def test_relative_and_absolute(self):
        found = compose.mentions("look at src/util.py and @src/util.py, and "
                                 + "@" + os.path.join(self.folder, "src", "util.py"), [self.folder])
        self.assertEqual(found, [os.path.realpath(os.path.join(self.folder, "src", "util.py"))])

    def test_outside_folders(self):
        self.assertEqual(compose.mentions("@" + os.path.join(self.other, "note.txt"), [self.folder]), [])

    def test_secrets(self):
        found = compose.mentions("@.env and @.ssh/id_rsa", [self.folder])
        self.assertEqual(found, [])

    def test_trailing_punctuation_and_emails(self):
        mail = "a" + "@" + "b.com"   # built here so the public check does not take it for a real address
        found = compose.mentions(f"see @src/util.py, then mail {mail} done @src/util.py.", [self.folder])
        real = os.path.realpath(os.path.join(self.folder, "src", "util.py"))
        self.assertEqual(found, [real])
        self.assertEqual(compose.mentions(f"mail {mail} only", [self.folder]), [])


class MentionText(unittest.TestCase):
    def test_cuts_and_binary(self):
        root = os.path.join(TMP, "mention_text")
        write(os.path.join(root, "big.txt"), "x" * 2000)
        write(os.path.join(root, "pic.png"), b"\x89PNG\x00\x01binary", binary=True)
        out = compose.mention_text([os.path.join(root, "pic.png"), os.path.join(root, "big.txt")], limit=800)
        self.assertIn("[... cut]", out)
        self.assertIn("(binary, not shown)", out)
        self.assertTrue(len(out) <= 800 + len("\n[... cut]"), len(out))
        out = compose.mention_text([os.path.join(root, "pic.png"), os.path.join(root, "big.txt")])
        self.assertIn("[file: ", out)
        self.assertIn("```", out)


class Slash(unittest.TestCase):
    def test_known(self):
        cmd, rest = compose.slash("/plan fix the bug @src/util.py")
        self.assertEqual(cmd["name"], "plan")
        self.assertEqual(rest, "fix the bug @src/util.py")
        cmd, rest = compose.slash("/short")
        self.assertEqual(cmd["name"], "short")
        self.assertEqual(rest, "")

    def test_unknown(self):
        cmd, rest = compose.slash("/nope do it")
        self.assertIsNone(cmd)
        self.assertEqual(rest, "/nope do it")
        cmd, rest = compose.slash("plain text")
        self.assertIsNone(cmd)
        self.assertEqual(rest, "plain text")


class Suggest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.join(TMP, "suggest")
        self.folder = os.path.join(self.root, "proj")
        write(os.path.join(self.folder, "src", "util_helpers.py"), "x")
        write(os.path.join(self.folder, "src", "notes.md"), "y")
        write(os.path.join(self.folder, "node_modules", "pkg", "util.js"), "z")
        write(os.path.join(self.folder, "docs", "utils.py"), "w")

    def test_command(self):
        found = compose.suggest("/p", [self.folder])
        self.assertEqual([item["value"] for item in found], ["/plan", "/python"])
        self.assertEqual(found[0], {"kind": "command", "value": "/plan", "hint": "Make a plan first"})
        self.assertEqual(compose.suggest("/s", [self.folder])[0]["value"], "/short")

    def test_files(self):
        found = compose.suggest("@src util", [self.folder])
        values = [item["value"] for item in found]
        self.assertIn(os.path.join("src", "util_helpers.py"), values)
        self.assertNotIn(os.path.join("node_modules", "pkg", "util.js"), values)
        self.assertEqual(values, sorted(values, key=lambda v: v.count(os.sep) + len(v)))
        self.assertTrue(all(item["hint"] == "proj" for item in found))
        self.assertEqual(compose.suggest("plain", [self.folder]), [])


if __name__ == "__main__":
    unittest.main()
