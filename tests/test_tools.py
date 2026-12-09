"""python3 -m unittest discover -s tests  (from the repository root; the live tests need the internet)"""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scarlet")
TMP = tempfile.mkdtemp(prefix="scarlet-tools-")
os.environ["SCARLET_MEMORY"] = os.path.join(TMP, "memory")
os.environ["SCARLET_CHATS"] = os.path.join(TMP, "chats")
sys.path.insert(0, HERE)
import importlib  # noqa: E402
import paths  # noqa: E402
importlib.reload(paths)   # another test may have imported paths before the scratch folders were set
import tools  # noqa: E402


class Memory(unittest.TestCase):
    def test_round_trip(self):
        self.assertTrue(tools.run("memory_save", {"title": "PC hardware", "text": "RTX 3070 8 GB, Ryzen 7 5700X, 32 GB DDR4."}).startswith("Saved"))
        self.assertTrue(tools.run("memory_save", {"title": "PC hardware", "text": "RTX 3070 8 GB, 64 GB DDR4 now."}).startswith("Updated"))
        self.assertIn("64 GB", tools.run("memory_search", {"query": "сколько памяти DDR4"}))
        self.assertIn("PC hardware", tools.memory_index())
        self.assertTrue(tools.run("memory_forget", {"title": "PC hardware"}).startswith("Forgot"))
        self.assertNotIn("PC hardware", tools.memory_index())

    def test_russian_stems(self):
        tools.run("memory_save", {"title": "Любимый язык", "text": "Пользователь предпочитает программирование на Rust."})
        self.assertIn("Rust", tools.run("memory_search", {"query": "программированию"}))


class Chats(unittest.TestCase):
    def test_finds_a_word(self):
        os.makedirs(os.environ["SCARLET_CHATS"], exist_ok=True)
        chat = {"id": "0123456789abcdef", "title": "Пицца", "updated": 1, "messages": [
            {"role": "user", "content": "Как приготовить неаполитанскую пиццу?"}, {"role": "assistant", "content": "Тесто 48 часов."}]}
        with open(os.path.join(os.environ["SCARLET_CHATS"], "0123456789abcdef.json"), "w") as f:
            json.dump(chat, f)
        self.assertIn("неаполитанскую", tools.run("chat_search", {"query": "неаполитанская пицца"}))


class Guards(unittest.TestCase):
    def test_bad_arguments(self):
        self.assertTrue(tools.run("memory_save", {"title": "x"}).startswith("error:"))
        self.assertTrue(tools.run("memory_save", "not an object").startswith("error:"))
        self.assertTrue(tools.run("nope", {}).startswith("error:"))

    def test_local_addresses_refused(self):
        for url in ("http://127.0.0.1:8086/qwen4/api/state", "http://localhost/", "http://192.168.1.1/", "file:///etc/passwd"):
            self.assertTrue(tools.run("read_page", {"url": url}).startswith("error:"), url)


@unittest.skipIf(os.environ.get("SCARLET_OFFLINE"), "offline")
class Live(unittest.TestCase):
    def test_web_search(self):
        out = tools.run("web_search", {"query": "Python programming language", "max_results": 5})
        self.assertGreaterEqual(out.count("http"), 3, out)

    def test_read_page(self):
        out = tools.run("read_page", {"url": "https://example.com/"})
        self.assertIn("Example Domain", out)

    def test_binary_refused(self):
        out = tools.run("read_page", {"url": "https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf"})
        self.assertTrue(out.startswith("error:"), out[:200])


if __name__ == "__main__":
    unittest.main()
