"""messages.py - the user's messenger chats in one local SQLite store the AI may search and read.

Privacy rules: a chat is invisible to the AI until the user marks it allowed (`set_allowed`), and a
chat the user excluded stays out of every listing and search even when allowed. Everything stays on
this PC: one SQLite file (`SCARLET_MESSAGES_DB` or ~/.local/share/scarlet/messages.db), no network in
here at all; importers read official export files (Telegram Desktop `result.json`, WhatsApp "Export
chat" `.txt`). Imports are off by default: nothing appears until a chat is allowed.
"""
import datetime
import json
import os
import re
import sqlite3
import time

import paths

SCHEMA = """
CREATE TABLE IF NOT EXISTS connectors(id TEXT PRIMARY KEY, kind TEXT, title TEXT, created REAL);
CREATE TABLE IF NOT EXISTS chats(id TEXT PRIMARY KEY, connector TEXT, remote_id TEXT, title TEXT, kind TEXT,
                                    allowed INTEGER DEFAULT 0, excluded INTEGER DEFAULT 0, last_sync REAL);
CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY, chat TEXT, remote_id TEXT, sender TEXT, sender_id TEXT,
                                    ts REAL, text TEXT, reply_to TEXT, attachments TEXT);
CREATE INDEX IF NOT EXISTS messages_chat_ts ON messages(chat, ts);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(text, sender, content='messages', content_rowid='rowid');
CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, text, sender) VALUES('delete', old.rowid, old.text, old.sender);
  INSERT INTO messages_fts(rowid, text, sender) VALUES(new.rowid, new.text, new.sender);
END;
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, text, sender) VALUES(new.rowid, new.text, new.sender);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, text, sender) VALUES('delete', old.rowid, old.text, old.sender);
END;
"""

FTS = "messages_fts"


def default_path():
    return os.environ.get("SCARLET_MESSAGES_DB") or os.path.join(paths.DATA, "messages.db")


def _rows(cur):
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


class Store:
    def __init__(self, path=None):
        self.path = path or default_path()
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self):
        self.db.close()

    # -- connectors and chats ---------------------------------------------------------
    def add_connector(self, cid, kind, title):
        self.db.execute("INSERT OR REPLACE INTO connectors(id, kind, title, created) VALUES(?,?,?,?)",
                        (cid, kind, title, time.time()))
        self.db.commit()

    def remove_connector(self, cid):
        self.db.execute("DELETE FROM messages WHERE chat IN (SELECT id FROM chats WHERE connector=?)", (cid,))
        self.db.execute("DELETE FROM chats WHERE connector=?", (cid,))
        self.db.execute("DELETE FROM connectors WHERE id=?", (cid,))
        self.db.commit()

    def upsert_chat(self, connector, remote_id, title, kind="private"):
        cid = f"{connector}:{remote_id}"
        self.db.execute("INSERT INTO chats(id, connector, remote_id, title, kind) VALUES(?,?,?,?,?)"
                        " ON CONFLICT(id) DO UPDATE SET title=excluded.title, kind=excluded.kind",
                        (cid, connector, str(remote_id), title or "", kind))
        self.db.commit()
        return cid

    def set_allowed(self, chat_id, allowed):
        cur = self.db.execute("UPDATE chats SET allowed=? WHERE id=?", (int(bool(allowed)), chat_id))
        self.db.commit()
        return cur.rowcount > 0

    def set_excluded(self, chat_id, excluded):
        cur = self.db.execute("UPDATE chats SET excluded=? WHERE id=?", (int(bool(excluded)), chat_id))
        self.db.commit()
        return cur.rowcount > 0

    def add_messages(self, chat_id, items):
        now = time.time()
        n = 0
        for it in items:
            rid = str(it.get("remote_id"))
            cur = self.db.execute(
                "INSERT OR IGNORE INTO messages(id, chat, remote_id, sender, sender_id, ts, text, reply_to, attachments)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (f"{chat_id}:{rid}", chat_id, rid, it.get("sender") or "", it.get("sender_id") or "",
                 float(it.get("ts") or 0), it.get("text") or "", it.get("reply_to"),
                 json.dumps(it.get("attachments") or [], ensure_ascii=False)))
            n += cur.rowcount
        if n:
            self.db.execute("UPDATE chats SET last_sync=? WHERE id=?", (now, chat_id))
        self.db.commit()
        return n

    # -- listings ----------------------------------------------------------------------
    def chats(self, only_allowed=True):
        sql = ("SELECT c.id, c.connector, c.title, c.kind, c.allowed, c.excluded, c.last_sync,"
               " (SELECT COUNT(*) FROM messages m WHERE m.chat=c.id) AS messages,"
               " (SELECT MAX(m.ts) FROM messages m WHERE m.chat=c.id) AS last"
               " FROM chats c")
        if only_allowed:
            sql += " WHERE c.allowed=1 AND c.excluded=0"
        sql += " ORDER BY (last IS NULL), last DESC"
        return _rows(self.db.execute(sql))

    def search(self, query, chat=None, sender=None, since=None, until=None, limit=50):
        conds, args = ["c.allowed=1 AND c.excluded=0"], []
        if chat:
            conds.append("m.chat=?")
            args.append(chat)
        if sender:
            conds.append("m.sender LIKE ?")
            args.append(f"%{sender}%")
        if since is not None:
            conds.append("m.ts>=?")
            args.append(float(since))
        if until is not None:
            conds.append("m.ts<=?")
            args.append(float(until))
        where = " AND ".join(conds)
        limit = max(1, int(limit))
        if (query or "").strip():
            q = query.strip()
            sql = (f"SELECT m.chat AS chat, c.title AS chat_title, m.sender, m.ts, m.text,"
                   f" snippet({FTS}, 0, '', '', ' … ', 14) AS snippet"
                   f" FROM {FTS} JOIN messages m ON m.rowid={FTS}.rowid JOIN chats c ON c.id=m.chat"
                   f" WHERE {FTS} MATCH ? AND {where} ORDER BY m.ts DESC LIMIT ?")
            try:
                return _rows(self.db.execute(sql, (q, *args, limit)))
            except sqlite3.OperationalError:
                phrase = '"' + q.replace('"', '""') + '"'
                return _rows(self.db.execute(sql, (phrase, *args, limit)))
        sql = ("SELECT m.chat AS chat, c.title AS chat_title, m.sender, m.ts, m.text,"
               " substr(m.text, 1, 200) AS snippet"
               " FROM messages m JOIN chats c ON c.id=m.chat"
               f" WHERE {where} ORDER BY m.ts DESC LIMIT ?")
        return _rows(self.db.execute(sql, (*args, limit)))

    def readable(self, chat_id):
        """A chat the user allowed and did not exclude: the only ones the AI may read."""
        row = self.db.execute("SELECT allowed, excluded FROM chats WHERE id=?", (chat_id,)).fetchone()
        return bool(row and row[0] and not row[1])

    def read(self, chat_id, around=None, before=None, limit=60):
        if not self.readable(chat_id):
            return []
        limit = max(1, int(limit))
        base = ("SELECT id, chat, remote_id, sender, sender_id, ts, text, reply_to, attachments"
                " FROM messages WHERE chat=?")
        if around is not None:
            half = limit // 2
            rows = _rows(self.db.execute(base + " AND ts<=? ORDER BY ts DESC LIMIT ?",
                                         (chat_id, float(around), half)))
            rows.reverse()
            rows += _rows(self.db.execute(base + " AND ts>? ORDER BY ts ASC LIMIT ?",
                                          (chat_id, float(around), limit - len(rows))))
        elif before is not None:
            rows = _rows(self.db.execute(base + " AND ts<? ORDER BY ts DESC LIMIT ?", (chat_id, float(before), limit)))
            rows.reverse()
        else:
            rows = _rows(self.db.execute(base + " ORDER BY ts DESC LIMIT ?", (chat_id, limit)))
            rows.reverse()
        for r in rows:
            r["attachments"] = json.loads(r["attachments"]) if r["attachments"] else []
        return rows

    def digest(self, chat_id, since):
        if not self.readable(chat_id):
            return {"chat": chat_id, "since": since, "count": 0, "senders": {}, "messages": []}
        rows = _rows(self.db.execute(
            "SELECT id, chat, remote_id, sender, sender_id, ts, text, reply_to, attachments"
            " FROM messages WHERE chat=? AND ts>=? ORDER BY ts ASC", (chat_id, float(since))))
        senders = {}
        for r in rows:
            senders[r["sender"] or "?"] = senders.get(r["sender"] or "?", 0) + 1
        for r in rows:
            r["attachments"] = json.loads(r["attachments"]) if r["attachments"] else []
        return {"chat": chat_id, "since": since, "count": len(rows), "senders": senders, "messages": rows[-300:]}

    def stats(self):
        def one(sql):
            return self.db.execute(sql).fetchone()[0]
        return {"connectors": one("SELECT COUNT(*) FROM connectors"),
                "chats": one("SELECT COUNT(*) FROM chats"),
                "allowed": one("SELECT COUNT(*) FROM chats WHERE allowed=1"),
                "messages": one("SELECT COUNT(*) FROM messages"),
                "bytes": os.path.getsize(self.path) if os.path.exists(self.path) else 0}


# -- importers of official exports -----------------------------------------------------
def _tg_ts(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.datetime.fromisoformat(str(v or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def _tg_text(text):
    if isinstance(text, str):
        return text
    if isinstance(text, list):
        parts = []
        for p in text:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                parts.append(str(p.get("text") or ""))
        return " ".join(x for x in parts if x != "").strip()
    return "" if text is None else str(text)


def import_telegram_json(store, path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    store.add_connector("telegram-export", "telegram", "Telegram Desktop export")
    remote = str(data.get("id") or "").strip()
    if not remote:
        remote = re.sub(r"\W+", "-", str(data.get("name") or "chat")).strip("-").lower() or "chat"
    chat = store.upsert_chat("telegram-export", remote, data.get("name") or "Telegram chat",
                             kind=str(data.get("type") or "private"))
    items = []
    for m in data.get("messages") or []:
        if str(m.get("type") or "message") != "message":
            continue
        att = []
        for key in ("photo", "file"):
            v = m.get(key)
            if isinstance(v, dict):
                v = v.get("file")
            if v:
                att.append(str(v))
        items.append({"remote_id": str(m.get("id")), "sender": m.get("from") or "", "sender_id": m.get("from_id"),
                      "ts": _tg_ts(m.get("date_unixtime")), "text": _tg_text(m.get("text")),
                      "reply_to": str(m["reply_to_message_id"]) if m.get("reply_to_message_id") else None,
                      "attachments": att})
    return chat, store.add_messages(chat, items)


_WA_PATTERNS = (
    (re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{2,4}), (\d{1,2}):(\d{2})(?::(\d{2}))? - (.*)$"), "mdy"),
    (re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{2,4}), (\d{1,2}):(\d{2})(?::(\d{2}))? - (.*)$"), "dmy"),
    (re.compile(r"^\[(\d{1,2})\.(\d{1,2})\.(\d{2,4}), (\d{1,2}):(\d{2}):(\d{2})\] (.*)$"), "dmy"),
)


def _wa_dt(g, order):
    """The line's date: "mdy" for the slash form (US phones; a first number over 12 means the day comes first),
    "dmy" for the dotted forms."""
    a, b = int(g[0]), int(g[1])
    mo, d = (a, b) if order == "mdy" and a <= 12 else (b, a)
    y = int(g[2])
    if y < 100:
        y += 2000 if y < 50 else 1900
    ss = int(g[5]) if g[5] not in (None, "") else 0
    return datetime.datetime(y, mo, d, int(g[3]), int(g[4]), ss).timestamp()


def import_whatsapp_txt(store, path, title):
    store.add_connector("whatsapp-export", "whatsapp", "WhatsApp export")
    slug = re.sub(r"\W+", "-", title).strip("-").lower() or "chat"
    chat = store.upsert_chat("whatsapp-export", slug, title)
    msgs = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.rstrip("\r\n")
            if not line.strip():
                continue
            hit = order = None
            for rx, form in _WA_PATTERNS:
                m = rx.match(line)
                if m:
                    hit, order = m, form
                    break
            if hit is None:
                if msgs:
                    msgs[-1]["text"] += "\n" + line
                continue
            rest = hit.group(7)
            pos = rest.find(":")
            if pos <= 0:
                continue  # system line without "Name: "
            name, body = rest[:pos].strip(), rest[pos + 1:].strip()
            try:
                ts = _wa_dt(hit.groups(), order)
            except ValueError:
                continue   # not a real date: not a message line
            msgs.append({"remote_id": str(lineno), "sender": name, "ts": ts, "text": body})
    return chat, store.add_messages(chat, msgs)


# -- tools for the model ---------------------------------------------------------------
def _fmt(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _day(s):
    return datetime.datetime.strptime(str(s).strip()[:10], "%Y-%m-%d").timestamp()


def _moment(s):
    s = str(s).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(s, fmt).timestamp()
        except ValueError:
            pass
    raise ValueError(f"bad date {s!r}, use YYYY-MM-DD or YYYY-MM-DD HH:MM")


def _resolve(store, ref):
    """A chat the model names, by id or title, among the allowed chats only (others do not exist for it)."""
    if not ref:
        return None
    all_chats = store.chats(only_allowed=True)
    for c in all_chats:
        if c["id"] == ref:
            return c["id"]
    hits = [c for c in all_chats if c["title"].lower() == str(ref).lower()]
    if not hits:
        hits = [c for c in all_chats if str(ref).lower() in c["title"].lower()]
    if len(hits) == 1:
        return hits[0]["id"]
    if not hits:
        raise ValueError(f"chat {ref!r} not found")
    raise ValueError("title is not unique: " + ", ".join(f"{c['id']} ({c['title']})" for c in hits[:8]))


def _cap(lines, budget=12000):
    out, total = [], 0
    for ln in lines:
        if total + len(ln) + 1 > budget:
            out.append("… truncated")
            break
        out.append(ln)
        total += len(ln) + 1
    return "\n".join(out)


S, I = {"type": "string"}, {"type": "integer"}
SCHEMAS = [{"type": "function", "function": {"name": n, "description": d, "parameters": {"type": "object", "properties": p, "required": r}}} for n, d, p, r in (
    ("messages_chats", "List the messenger chats the user allowed: id, title, kind, message count and last message date.", {}, []),
    ("messages_search", "Full-text search the user's allowed messenger chats (Telegram, WhatsApp imports), newest first.",
     {"query": S, "chat": S, "sender": S,
      "since": {"type": "string", "description": "YYYY-MM-DD"}, "until": {"type": "string", "description": "YYYY-MM-DD"},
      "limit": I}, ["query"]),
    ("messages_read", "Read the messages of one allowed chat in time order (the newest ones, or around a moment).",
     {"chat": S, "around": {"type": "string", "description": "YYYY-MM-DD[ HH:MM]"}, "limit": I}, ["chat"]),
    ("messages_digest", "Digest of one allowed chat since a date: message count, senders and the messages themselves.",
     {"chat": S, "since": {"type": "string", "description": "YYYY-MM-DD"}}, ["chat", "since"]),
)]


def run(name, args, store=None):
    try:
        args = args if isinstance(args, dict) else {}
        store = store or Store()
        if name == "messages_chats":
            rows = store.chats(only_allowed=True)
            lines = [f"{c['id']} | {c['title']} | {c['kind']} | {c['messages']} messages"
                     + (f" | last {_fmt(c['last'])}" if c["last"] else "") for c in rows]
            return _cap(lines) or "No allowed chats yet."
        if name == "messages_search":
            rows = store.search(args.get("query") or "", chat=_resolve(store, args.get("chat")),
                                sender=args.get("sender"),
                                since=_day(args["since"]) if args.get("since") else None,
                                until=_day(args["until"]) + 86399 if args.get("until") else None,
                                limit=int(args.get("limit") or 50))
            lines = [f"{_fmt(r['ts'])} {r['sender']}: {r['snippet'] or r['text']}" for r in rows]
            return _cap(lines) or "Nothing found."
        if name == "messages_read":
            chat = _resolve(store, args.get("chat"))
            if not chat:
                return "error: chat is required"
            rows = store.read(chat, around=_moment(args["around"]) if args.get("around") else None,
                              limit=int(args.get("limit") or 60))
            lines = []
            for r in rows:
                extra = f" (+{len(r['attachments'])} attachments)" if r["attachments"] else ""
                reply = f" (reply to {r['reply_to']})" if r["reply_to"] else ""
                lines.append(f"{_fmt(r['ts'])} {r['sender']}: {r['text']}{extra}{reply}")
            return _cap(lines) or "No messages."
        if name == "messages_digest":
            chat = _resolve(store, args.get("chat"))
            if not chat:
                return "error: chat is required"
            d = store.digest(chat, _day(args["since"]) if args.get("since") else time.time() - 7 * 86400)
            title = next((c["title"] for c in store.chats(only_allowed=True) if c["id"] == chat), chat)
            head = [f"{title}: {d['count']} messages since {args.get('since') or 'a week ago'}",
                    "Senders: " + (", ".join(f"{k} ({v})" for k, v in sorted(d["senders"].items(), key=lambda kv: -kv[1])) or "-")]
            lines = [f"{_fmt(r['ts'])} {r['sender']}: {r['text']}" for r in d["messages"]]
            return _cap(head + lines)
        return f"error: unknown tool {name}"
    except Exception as e:
        return f"error: {e}"
