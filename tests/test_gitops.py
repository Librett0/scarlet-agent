"""python3 -m unittest tests.test_gitops -v  (from the repository root)"""
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "scarlet"))
import gitops  # noqa: E402


def run(args, cwd):
    return subprocess.run(args, cwd=cwd, check=True, text=True, capture_output=True)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def make_repo():
    tmp = tempfile.mkdtemp(prefix="gitops-test-")
    repo = os.path.join(tmp, "repo")
    os.makedirs(repo)
    run(["git", "init", "-b", "main"], repo)
    run(["git", "config", "user.name", "Test"], repo)
    run(["git", "config", "user.email", "test@example.com"], repo)
    return repo


class TestGitops(unittest.TestCase):
    def setUp(self):
        self.repo = make_repo()

    def test_root(self):
        self.assertEqual(gitops.root(self.repo), os.path.realpath(self.repo)
                         if not os.path.islink(self.repo) else gitops.root(self.repo))
        self.assertTrue(os.path.isdir(gitops.root(self.repo)))

    def test_status_modified_untracked_deleted_renamed(self):
        repo = self.repo
        write(os.path.join(repo, "a.txt"), "one\ntwo\nthree\n")
        write(os.path.join(repo, "b.txt"), "b\n")
        write(os.path.join(repo, "gone.txt"), "gone\n")
        run(["git", "add", "-A"], repo)
        run(["git", "commit", "-m", "initial"], repo)
        write(os.path.join(repo, "a.txt"), "one\nTWO\nthree\nfour\n")
        os.remove(os.path.join(repo, "gone.txt"))
        run(["git", "mv", "b.txt", "renamed.txt"], repo)
        write(os.path.join(repo, "new.txt"), "fresh\n")
        st = gitops.status(repo)
        self.assertEqual(st["branch"], "main")
        self.assertIsNone(st["upstream"])
        self.assertEqual(st["ahead"], 0)
        self.assertEqual(st["behind"], 0)
        states = {f["path"]: f["state"] for f in st["files"]}
        self.assertEqual(states["a.txt"], "modified")
        self.assertEqual(states["gone.txt"], "deleted")
        self.assertEqual(states["new.txt"], "untracked")
        renames = [f for f in st["files"] if f["state"] == "renamed"]
        self.assertEqual(len(renames), 1)
        self.assertEqual(renames[0]["path"], "renamed.txt")
        self.assertEqual(renames[0]["from"], "b.txt")

    def test_status_upstream_ahead_behind(self):
        repo = self.repo
        write(os.path.join(repo, "a.txt"), "one\n")
        run(["git", "add", "-A"], repo)
        run(["git", "commit", "-m", "initial"], repo)
        bare = os.path.join(os.path.dirname(repo), "bare.git")
        run(["git", "init", "--bare", "-b", "main", bare], os.path.dirname(repo))
        run(["git", "remote", "add", "origin", bare], repo)
        run(["git", "push", "-u", "origin", "main"], repo)
        # make remote ahead by pushing from a clone
        clone = os.path.join(os.path.dirname(repo), "clone")
        run(["git", "clone", bare, clone], os.path.dirname(repo))
        write(os.path.join(clone, "a.txt"), "one\ntwo\n")
        run(["git", "add", "-A"], clone)
        run(["git", "commit", "-m", "remote commit"], clone)
        run(["git", "push"], clone)
        run(["git", "fetch"], repo)
        st = gitops.status(repo)
        self.assertEqual(st["upstream"], "origin/main")
        self.assertEqual(st["behind"], 1)
        self.assertEqual(st["ahead"], 0)

    def test_diff_line_numbers_two_hunks(self):
        repo = self.repo
        write(os.path.join(repo, "f.txt"), "\n".join(
            ["l%d" % i for i in range(1, 21)]) + "\n")
        run(["git", "add", "-A"], repo)
        run(["git", "commit", "-m", "initial"], repo)
        lines = ["l%d" % i for i in range(1, 21)]
        lines[2] = "CHANGED3"   # line 3
        lines[15] = "CHANGED16"  # line 16
        write(os.path.join(repo, "f.txt"), "\n".join(lines) + "\n")
        files = gitops.diff(repo)
        self.assertEqual(len(files), 1)
        f = files[0]
        self.assertEqual(f["path"], "f.txt")
        self.assertEqual(len(f["hunks"]), 2)
        h1 = f["hunks"][0]
        self.assertEqual(h1["old_start"], 1)
        self.assertEqual(h1["new_start"], 1)
        kinds = {ln["old"]: ln["kind"] for ln in h1["lines"] if ln["kind"] == "-"}
        self.assertIn(3, kinds)
        plus = [ln for ln in h1["lines"] if ln["kind"] == "+"]
        self.assertEqual(plus[0]["text"], "CHANGED3")
        self.assertEqual(plus[0]["new"], 3)
        ctx = [ln for ln in h1["lines"] if ln["kind"] == " "]
        self.assertEqual(ctx[0]["old"], 1)
        self.assertEqual(ctx[0]["new"], 1)
        h2 = f["hunks"][1]
        self.assertEqual(h2["old_start"], 13)
        self.assertEqual(h2["new_start"], 13)
        self.assertEqual(f["added"], 2)
        self.assertEqual(f["deleted"], 2)

    def test_diff_untracked_shows_as_added(self):
        repo = self.repo
        write(os.path.join(repo, "old.txt"), "old\n")
        run(["git", "add", "-A"], repo)
        run(["git", "commit", "-m", "initial"], repo)
        write(os.path.join(repo, "brand-new.txt"), "first\nsecond\nthird\n")
        files = gitops.diff(repo)
        paths = {f["path"]: f for f in files}
        self.assertIn("brand-new.txt", paths)
        f = paths["brand-new.txt"]
        self.assertFalse(f["binary"])
        self.assertEqual(f["added"], 3)
        self.assertEqual(len(f["hunks"]), 1)
        self.assertEqual(f["hunks"][0]["lines"][0]["new"], 1)
        self.assertEqual(f["hunks"][0]["lines"][-1]["text"], "third")
        # binary untracked file is marked binary
        with open(os.path.join(repo, "blob.bin"), "wb") as fh:
            fh.write(b"\x00\x01\x02data")
        files = gitops.diff(repo)
        blob = [f for f in files if f["path"] == "blob.bin"]
        self.assertEqual(len(blob), 1)
        self.assertTrue(blob[0]["binary"])

    def test_diff_renamed_file(self):
        repo = self.repo
        write(os.path.join(repo, "x.txt"), "hello\nworld\n")
        run(["git", "add", "-A"], repo)
        run(["git", "commit", "-m", "initial"], repo)
        run(["git", "mv", "x.txt", "y.txt"], repo)
        files = gitops.diff(repo, staged=True)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["path"], "y.txt")
        self.assertEqual(files[0]["old_path"], "x.txt")

    def test_comments_add_list_resolve_prompt(self):
        repo = self.repo
        c1 = gitops.add_comment(repo, "a.txt", 12, "rename this please")
        self.assertEqual(len(c1["id"]), 8)
        self.assertEqual(c1["path"], "a.txt")
        self.assertEqual(c1["line"], 12)
        self.assertEqual(c1["side"], "new")
        self.assertFalse(c1["resolved"])
        self.assertIsInstance(c1["time"], float)
        c2 = gitops.add_comment(repo, "b.py", 3, "bug here", side="old")
        self.assertEqual(c2["side"], "old")
        gitops.add_comment(repo, "a.txt", 5, "another one")

        self.assertEqual(len(gitops.comments(repo)), 3)
        self.assertEqual(len(gitops.comments(repo, path="a.txt")), 2)

        prompt = gitops.review_prompt(repo)
        self.assertTrue(prompt.startswith("Review comments on your changes:"))
        self.assertIn("- line 12: rename this please", prompt)
        self.assertIn("- line 3: bug here", prompt)
        self.assertIn("a.txt:", prompt)
        self.assertIn("b.py:", prompt)

        self.assertTrue(gitops.resolve_comment(repo, c1["id"]))
        self.assertFalse(gitops.resolve_comment(repo, "deadbeef"))
        self.assertEqual(len(gitops.comments(repo)), 2)
        self.assertEqual(len(gitops.comments(repo, all=True)), 3)
        prompt = gitops.review_prompt(repo)
        self.assertNotIn("rename this please", prompt)

        self.assertEqual(gitops.review_prompt(
            tempfile.mkdtemp(prefix="gitops-empty-")), "")
        # stored inside .git
        self.assertTrue(os.path.exists(os.path.join(repo, ".git", "scarlet-comments.json")))

    def test_commit_then_status_clean(self):
        repo = self.repo
        write(os.path.join(repo, "a.txt"), "hello\n")
        res = gitops.commit(repo, "add a file\n\nwith a body")
        self.assertEqual(res["summary"], "add a file")
        self.assertRegex(res["sha"], r"^[0-9a-f]{7,}")
        st = gitops.status(repo)
        self.assertEqual(st["files"], [])
        # commit with specific paths
        write(os.path.join(repo, "b.txt"), "b\n")
        write(os.path.join(repo, "c.txt"), "c\n")
        gitops.commit(repo, "only b", paths=["b.txt"])
        st = gitops.status(repo)
        self.assertEqual([f["path"] for f in st["files"]], ["c.txt"])
        # empty message refused
        with self.assertRaises(gitops.GitError):
            gitops.commit(repo, "   ")

    def test_commit_nothing_staged_raises(self):
        repo = self.repo
        write(os.path.join(repo, "a.txt"), "hello\n")
        run(["git", "add", "-A"], repo)
        run(["git", "commit", "-m", "initial"], repo)
        with self.assertRaises(gitops.GitError) as ctx:
            gitops.commit(repo, "again")
        self.assertIn("nothing to commit", str(ctx.exception))

    def test_branch(self):
        repo = self.repo
        write(os.path.join(repo, "a.txt"), "hello\n")
        run(["git", "add", "-A"], repo)
        run(["git", "commit", "-m", "initial"], repo)
        name = gitops.branch(repo, "feature/x")
        self.assertEqual(name, "feature/x")
        self.assertEqual(gitops.status(repo)["branch"], "feature/x")
        with self.assertRaises(gitops.GitError):
            gitops.branch(repo, "bad name..here")

    def test_push_refuses_on_main(self):
        repo = self.repo
        write(os.path.join(repo, "a.txt"), "hello\n")
        run(["git", "add", "-A"], repo)
        run(["git", "commit", "-m", "initial"], repo)
        # no remote configured at all: must refuse before calling git push
        with self.assertRaises(gitops.GitError) as ctx:
            gitops.push(repo)
        self.assertIn("main", str(ctx.exception))

    def test_push_to_local_bare_remote(self):
        repo = self.repo
        bare = os.path.join(os.path.dirname(repo), "bare.git")
        run(["git", "init", "--bare", "-b", "main", bare], os.path.dirname(repo))
        run(["git", "remote", "add", "origin", bare], repo)
        write(os.path.join(repo, "a.txt"), "hello\n")
        run(["git", "add", "-A"], repo)
        run(["git", "commit", "-m", "initial"], repo)
        gitops.branch(repo, "feature/work")
        write(os.path.join(repo, "a.txt"), "hello\nworld\n")
        gitops.commit(repo, "second")
        out = gitops.push(repo)
        self.assertIn("feature/work", out)
        # branch exists on the remote
        ls = run(["git", "ls-remote", "--heads", "origin"], repo).stdout
        self.assertIn("refs/heads/feature/work", ls)
        st = gitops.status(repo)
        self.assertEqual(st["upstream"], "origin/feature/work")
        self.assertEqual(st["ahead"], 0)


if __name__ == "__main__":
    unittest.main()
