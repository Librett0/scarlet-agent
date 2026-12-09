"""python3 -m unittest tests.test_messages -v  (from the repository root)"""
import datetime
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scarlet")
sys.path.insert(0, HERE)
import messages  # noqa: E402


def ts(y, mo, d, hh=12, mm=0):
    return datetime.datetime(y, mo, d, hh, mm).timestamp()


class Messages(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="scarlet-msg-")
        self.store = messages.Store(os.path.join(self.tmp, "messages.db"))

    def tearDown(self):
        self.store.close()

    def chat(self, connector, remote, title, allowed=True, excluded=False):
        cid = self.store.upsert_chat(connector, remote, title)
        self.store.set_allowed(cid, allowed)
        self.store.set_excluded(cid, excluded)
        return cid

    def test_duplicates_are_skipped(self):
        cid = self.chat("test", "1", "Dupes")
        item = {"remote_id": "10", "sender": "Alice", "ts": ts(2023, 11, 15), "text": "hello"}
        self.assertEqual(self.store.add_messages(cid, [item]), 1)
        self.assertEqual(self.store.add_messages(cid, [item]), 0)
        self.assertEqual(len(self.store.read(cid)), 1)

    def test_search_only_in_allowed_chats(self):
        allowed = self.chat("test", "1", "Allowed chat")
        denied = self.chat("test", "2", "Denied chat", allowed=False)
        self.store.add_messages(allowed, [{"remote_id": "1", "sender": "Alice", "ts": ts(2023, 11, 15), "text": "zucchini lasagna"}])
        self.store.add_messages(denied, [{"remote_id": "2", "sender": "Bob", "ts": ts(2023, 11, 16), "text": "zucchini again"}])
        rows = self.store.search("zucchini")
        self.assertEqual({r["chat"] for r in rows}, {allowed})

    def test_excluded_chat_never_listed(self):
        shown = self.chat("test", "1", "Visible")
        hidden = self.chat("test", "2", "Hidden", excluded=True)
        self.store.add_messages(shown, [{"remote_id": "1", "sender": "Alice", "ts": ts(2023, 11, 15), "text": "public word"}])
        self.store.add_messages(hidden, [{"remote_id": "2", "sender": "Bob", "ts": ts(2023, 11, 16), "text": "public word too"}])
        self.assertEqual({c["id"] for c in self.store.chats()}, {shown})
        self.assertEqual({c["id"] for c in self.store.chats(only_allowed=False)}, {shown, hidden})
        self.assertEqual({r["chat"] for r in self.store.search("public")}, {shown})

    def test_read_around_and_not_allowed(self):
        cid = self.chat("test", "1", "Timeline")
        self.store.add_messages(cid, [{"remote_id": str(i), "sender": "Alice", "ts": ts(2023, 11, 1, 10, i),
                                       "text": f"msg {i}"} for i in range(1, 6)])
        rows = self.store.read(cid, around=ts(2023, 11, 1, 10, 3), limit=5)
        stamps = [r["ts"] for r in rows]
        self.assertEqual(stamps, sorted(stamps))
        self.assertTrue(any(t < ts(2023, 11, 1, 10, 3) for t in stamps))
        self.assertTrue(any(t >= ts(2023, 11, 1, 10, 3) for t in stamps))
        denied = self.chat("test", "2", "Denied", allowed=False)
        self.assertEqual(self.store.read(denied), [])

    def test_remove_connector(self):
        self.store.add_connector("keep-c", "test", "Kept connector")
        keep = self.chat("keep-c", "1", "Kept chat")
        self.chat("gone-c", "1", "Gone chat")
        self.store.add_messages(keep, [{"remote_id": "1", "sender": "Alice", "ts": ts(2023, 11, 15), "text": "sharedword kept"}])
        self.store.add_messages(self.chat("gone-c", "1", "Gone chat"), [{"remote_id": "2", "sender": "Bob", "ts": ts(2023, 11, 16), "text": "sharedword gone"}])
        self.store.remove_connector("gone-c")
        self.assertEqual({c["id"] for c in self.store.chats()}, {keep})
        self.assertEqual([r["chat"] for r in self.store.search("sharedword")], [keep])
        self.assertEqual(self.store.stats()["connectors"], 1)

    def test_import_telegram_json(self):
        data = {"name": "Pizza Lovers", "type": "private", "id": 42, "messages": [
            {"id": 1, "type": "service", "date_unixtime": "1700000000", "text": "Alice created the group"},
            {"id": 2, "type": "message", "date_unixtime": "1700000060", "from": "Alice", "from_id": "user1",
             "text": [{"type": "bold", "text": "Hello"}, {"type": "plain", "text": "world"}],
             "photo": "photos/photo_1.jpg"},
            {"id": 3, "type": "message", "date_unixtime": "1700000120", "from": "Bob", "from_id": "user2",
             "text": "Ciao!", "reply_to_message_id": 2, "file": "files/menu.pdf"}]}
        path = os.path.join(self.tmp, "result.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        chat_id, inserted = messages.import_telegram_json(self.store, path)
        self.assertEqual(chat_id, "telegram-export:42")
        self.assertEqual(inserted, 2)  # the service message is skipped
        self.store.set_allowed(chat_id, True)
        rows = self.store.read(chat_id)
        self.assertEqual([r["text"] for r in rows], ["Hello world", "Ciao!"])
        self.assertEqual(rows[0]["attachments"], ["photos/photo_1.jpg"])
        self.assertEqual(rows[1]["reply_to"], "2")

    def test_import_whatsapp_txt(self):
        text = (
            "12/31/23, 21:05 - Messages and calls are end-to-end encrypted. No one outside of this chat can read them.\n"
            "12/31/23, 21:06 - Alice: Hey Bob!\n"
            "12/31/23, 21:07 - Bob: Hi Alice,\n"
            "how are you?\n"
            "31.12.2023, 22:15 - Alice: Dot format works\n"
            "[31.12.23, 23:05:33] Bob: iOS format here\n"
        )
        path = os.path.join(self.tmp, "chat.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        chat_id, inserted = messages.import_whatsapp_txt(self.store, path, "Family")
        self.assertEqual(inserted, 4)
        self.store.set_allowed(chat_id, True)
        rows = self.store.read(chat_id)
        self.assertEqual([r["sender"] for r in rows], ["Alice", "Bob", "Alice", "Bob"])
        self.assertEqual(rows[1]["text"], "Hi Alice,\nhow are you?")
        self.assertEqual(rows[0]["remote_id"], "2")  # line number of the first line of the message

    def test_run_messages_search(self):
        cid = self.chat("test", "1", "Run chat")
        self.store.add_messages(cid, [{"remote_id": "1", "sender": "Alice", "ts": ts(2023, 11, 15, 21, 6),
                                       "text": "the zucchini is ready"}])
        out = messages.run("messages_search", {"query": "zucchini"}, store=self.store)
        self.assertIn("2023-11-15", out)
        self.assertIn("Alice", out)
        self.assertIn("zucchini", out)
        out = messages.run("messages_chats", {}, store=self.store)
        self.assertIn("Run chat", out)
        out = messages.run("messages_digest", {"chat": "Run chat", "since": "2023-11-01"}, store=self.store)
        self.assertIn("Alice (1)", out)



class Privacy(unittest.TestCase):
    """Added in review: what the AI must never see."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = messages.Store(os.path.join(self.dir, "m.db"))
        self.store.add_connector("t", "test", "Test")
        self.chat = self.store.upsert_chat("t", "1", "Family")
        self.store.add_messages(self.chat, [{"remote_id": "1", "sender": "Mom", "ts": 1700000000, "text": "secret plans"}])

    def test_not_allowed_chat_is_invisible_to_every_tool(self):
        for name, args in (("messages_read", {"chat": self.chat}), ("messages_digest", {"chat": self.chat, "since": "2000-01-01"}),
                           ("messages_search", {"query": "secret"}), ("messages_read", {"chat": "Family"})):
            self.assertNotIn("secret", messages.run(name, args, store=self.store), name)
        self.assertNotIn("Family", messages.run("messages_read", {"chat": "Fam"}, store=self.store))

    def test_excluded_chat_is_invisible_even_when_allowed(self):
        self.store.set_allowed(self.chat, True)
        self.store.set_excluded(self.chat, True)
        self.assertEqual(self.store.read(self.chat), [])
        self.assertEqual(self.store.digest(self.chat, 0)["count"], 0)
        self.assertNotIn("secret", messages.run("messages_digest", {"chat": self.chat, "since": "2000-01-01"}, store=self.store))


class WhatsAppDates(unittest.TestCase):
    def test_day_and_month_are_not_swapped(self):
        d = tempfile.mkdtemp(); p = os.path.join(d, "chat.txt")
        with open(p, "w") as f:
            f.write("05.06.2023, 10:00 - Ann: dotted\n[05.06.23, 10:00:00] Ann: ios\n06/05/23, 10:00 - Ann: us\n31/12/23, 10:00 - Ann: uk\n")
        store = messages.Store(os.path.join(d, "m.db"))
        chat, n = messages.import_whatsapp_txt(store, p, "Ann")
        store.set_allowed(chat, True)
        days = [datetime.datetime.fromtimestamp(r["ts"]).strftime("%m-%d") for r in store.read(chat)]
        self.assertEqual(n, 4)
        self.assertEqual(days, ["06-05", "06-05", "06-05", "12-31"])

if __name__ == "__main__":
    unittest.main()
