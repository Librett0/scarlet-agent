#!/usr/bin/env python3
"""A small local proxy between Codex and the model server (started by Scarlet's engine manager).

Codex -> http://127.0.0.1:8086/v1 -> this proxy -> http://127.0.0.1:8085/v1 (llama-server)

Why it exists:
  1. The Codex app displays only reasoning *summaries*. llama-server streams the
     model's thinking as raw "reasoning_text", which the app ignores. The proxy
     re-labels the thinking as a summary, so Codex shows it live, and turns it
     back into reasoning text when Codex sends the conversation back.
  2. Two phases are silent in Codex and look like a hang: reading a long prompt
     (tens of seconds) and writing a tool call (minutes for a big file). The proxy
     shows both as extra "thinking" steps: the share of the prompt read so far,
     and the command or file text as the model writes it. Those steps are marked
     with STATUS_ID and removed again before the conversation goes back to the
     model. QWEN4_PROXY_LIVE=0 turns this off.
  3. Qwen4 knows the efforts low, high and xhigh only; any other level picked in
     Codex (Medium, Minimal, Max, ...) is refused with HTTP 400 and Codex then
     retries forever. The proxy maps them to the nearest supported level.
  4. llama-server refuses a JSON-schema answer together with tools (Codex asks
     for chat titles that way). The proxy drops the tools from such a request.

Everything else (other paths, chat completions) passes through unchanged.
Usage: qwen4-codex-proxy [listen_port [upstream_port]]
       QWEN4_PROXY_WATCH_PID=<pid>|parent   exit when that process is gone
"""
import http.client
import json
import os
import select
import socket
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN = int(sys.argv[1]) if len(sys.argv) > 1 else 8086
UPSTREAM = int(sys.argv[2]) if len(sys.argv) > 2 else 8085
# Set by the manager (qwen4 manager.py) from the panel's settings; the defaults are
# what the proxy does on its own.
OPTIONS = {"live_view": os.environ.get("QWEN4_PROXY_LIVE", "1") != "0",
           "effort": "codex", "temperature": None, "top_p": None, "max_output_tokens": 0,
           # Tool groups ("namespaces") the Codex app offers, by name -> pass to the model or not.
           # Groups not listed here are passed. mcp__codex_app is 33 tools for managing the
           # app itself (threads, worktrees, automations), about 11k tokens: off unless asked for.
           "tool_groups": {"mcp__codex_app": False}}
OBSERVER = None   # object with begin(request) -> watch; the panel's view of each request
PROGRESS = None   # callable -> (prompt tokens read, total) or None; replaces polling /slots


def live():
    return bool(OPTIONS.get("live_view", True))
STATUS_ID = "rs_qwen4status_"
LOG = os.path.expanduser("~/.local/state/scarlet/codex-proxy.log")

EFFORTS = {"none": "none", "off": "none", "low": "low", "high": "high", "xhigh": "xhigh",
           "minimal": "low", "light": "low", "medium": "high",
           "max": "xhigh", "ultra": "xhigh"}


def log(message):
    try:
        with open(LOG, "a") as out:
            out.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
    except OSError:
        pass


def summary_text(item):
    return "\n\n".join(p.get("text", "") for p in (item.get("summary") or []) if isinstance(p, dict))


def reasoning_text(item):
    return "".join(p.get("text", "") for p in (item.get("content") or []) if isinstance(p, dict))


def to_codex(item):
    """llama-server's reasoning item -> one Codex displays (thinking as a summary)."""
    if isinstance(item, dict) and item.get("type") == "reasoning":
        text = reasoning_text(item)
        if text and not item.get("summary"):
            item["summary"] = [{"type": "summary_text", "text": text}]
            item["content"] = []
    return item


def to_llama(item):
    """What Codex sends back -> the reasoning item llama-server produced."""
    if isinstance(item, dict) and item.get("type") == "reasoning":
        text = summary_text(item)
        if text and not reasoning_text(item):
            item["content"] = [{"type": "reasoning_text", "text": text}]
            item["summary"] = []
        if item.get("content") is None:
            item["content"] = []
        if item.get("encrypted_content") is None:
            item["encrypted_content"] = ""
    return item


SEPARATOR = "__"
THINK_ID = "msg_qwen4think_"          # the model's thinking, shown in the chat as a progress note
THINK_LABEL = "*Thinking*\n\n"            # mod.js turns a note that starts with this into a collapsible block
OLD_LABELS = ("*Размышления модели*\n\n",)  # notes written before the label became English


def note_item(item_id, text, status="completed"):
    """The model's thinking as Codex shows it in full: a progress note ("commentary")
    above the answer. Codex keeps the whole text in the chat; a reasoning summary is
    shown as one cut-off line and disappears when the answer is done."""
    content = [{"type": "output_text", "text": THINK_LABEL + text, "annotations": []}] if status == "completed" else []
    return {"id": item_id, "type": "message", "role": "assistant", "phase": "commentary", "status": status, "content": content}


def note_to_reasoning(item):
    """A thinking note coming back from Codex -> the reasoning item llama-server expects."""
    text = "".join(p.get("text", "") for p in (item.get("content") or []) if isinstance(p, dict))
    for label in (THINK_LABEL,) + OLD_LABELS:
        if text.startswith(label):
            text = text[len(label):]
            break
    return {"type": "reasoning", "id": "rs_" + str(item.get("id", ""))[len(THINK_ID):], "summary": [],
            "content": [{"type": "reasoning_text", "text": text}], "encrypted_content": ""}


def is_note(item):
    return isinstance(item, dict) and item.get("type") == "message" and str(item.get("id", "")).startswith(THINK_ID)


def reasoning_to_note(item):
    """A finished reasoning item from llama-server -> a thinking note, or None if it is empty."""
    text = reasoning_text(item) or summary_text(item)
    return note_item(THINK_ID + str(item.get("id", ""))[3:], text) if text else None


def flatten_tools(tools):
    """The Codex app groups most of its tools into "namespaces" (computer control, the
    JavaScript kernels behind the browser, sub-agents, the app's own tools). llama-server
    knows plain function tools only and silently drops the groups, so the model never sees
    them. Turn every allowed group into plain functions named <group>__<tool>.
    Returns (tools for llama-server, {flat name: (group, tool name)})."""
    flat, names = [], {}
    groups = OPTIONS.get("tool_groups") or {}
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        kind = tool.get("type")
        if kind == "function":
            flat.append(tool)
        elif kind == "namespace" and groups.get(tool.get("name"), True):
            group, about = str(tool.get("name")), (tool.get("description") or "").strip()
            for inner in tool.get("tools") or []:
                if not isinstance(inner, dict) or inner.get("type") != "function":
                    continue
                name = group + SEPARATOR + str(inner.get("name"))
                names[name] = (group, inner.get("name"))
                description = (inner.get("description") or "").strip()
                flat.append({**inner, "name": name,
                             "description": f"{about}\n\n{description}" if about and about not in description else description})
        elif kind == "custom":
            # A freeform tool (apply_patch): its input is raw text checked by a grammar, which the model server
            # does not know. Offered as a function with one string, and turned back into Codex's form below.
            name = str(tool.get("name"))
            names[name] = (CUSTOM, name)
            syntax = ((tool.get("format") or {}).get("definition") or "").strip()
            flat.append({"type": "function", "name": name,
                         "description": (tool.get("description") or "").replace("This is a FREEFORM tool, so do not wrap the patch in JSON.",
                                                                                 "Put the whole patch text in `input`.").strip(),
                         "parameters": {"type": "object", "properties": {"input": {"type": "string", "description":
                             "The patch, exactly in this grammar (lark):\n" + syntax if syntax else "The tool's input text."}},
                             "required": ["input"], "additionalProperties": False}})
        # anything else (web_search and other tools hosted by OpenAI) has no local counterpart
    return flat, names


CUSTOM = "\0custom"   # marks a freeform tool in the names map (not a namespace)


def flat_call(item):
    """A tool call as Codex stores it (name + namespace) -> as llama-server made it."""
    if isinstance(item, dict) and item.get("type") == "custom_tool_call":
        return {k: v for k, v in item.items() if k not in ("type", "input")} | {
            "type": "function_call", "arguments": json.dumps({"input": item.get("input") or ""}, ensure_ascii=False)}
    if isinstance(item, dict) and item.get("type") == "custom_tool_call_output":
        out = item.get("output")
        return {k: v for k, v in item.items() if k not in ("type", "output")} | {
            "type": "function_call_output", "output": out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)}
    if isinstance(item, dict) and item.get("type") == "function_call" and item.get("namespace"):
        group = str(item["namespace"])
        item = {k: v for k, v in item.items() if k != "namespace"}
        item["name"] = group + SEPARATOR + str(item.get("name"))
    return item


def grouped_call(item, names):
    """A tool call from llama-server (flat name) -> as Codex expects it (name + namespace, or a freeform call)."""
    if isinstance(item, dict) and item.get("type") == "function_call" and item.get("name") in names:
        group, name = names[item["name"]]
        if group == CUSTOM:
            try:
                text = json.loads(item.get("arguments") or "{}").get("input", "")
            except (ValueError, AttributeError):
                text = item.get("arguments") or ""   # not JSON: take it as the raw input
            item.pop("arguments", None)
            item["type"], item["input"] = "custom_tool_call", text if isinstance(text, str) else json.dumps(text)
            return item
        item["name"], item["namespace"] = name, group
    return item


def local_title(request):
    """Codex opens every new chat by asking the model for a title, waits 30 s and gives up,
    while the user's own message waits behind it for the single model slot. The title is
    made here instead: the first words of the prompt. Returns the answer text, or None if
    this is not that request."""
    fmt = (request.get("text") or {}).get("format") if isinstance(request.get("text"), dict) else None
    properties = ((fmt or {}).get("schema") or {}).get("properties") or {}
    if set(properties) != {"title", "description"}:
        return None
    text = ""
    for item in reversed(request.get("input") or []):
        if isinstance(item, dict) and item.get("role") == "user":
            text = "".join(p.get("text", "") for p in (item.get("content") or []) if isinstance(p, dict))
            break
    marker = "User prompt:\n"
    if marker not in text:
        return None
    prompt = " ".join(text.rsplit(marker, 1)[1].split())
    if prompt.lower().startswith("/goal "):
        prompt = prompt[6:].lstrip()   # a goal: the title is the goal itself
    if not prompt:
        return None
    limit = int((properties["title"] or {}).get("maxLength") or 36)
    title = prompt
    if len(title) > limit:
        title = title[:limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:-") + "…"
    title = title[:1].upper() + title[1:]
    return json.dumps({"title": title.rstrip(".") if len(title) <= limit else title[:limit], "description": prompt[:160]}, ensure_ascii=False)


def final_output(items, names):
    """The finished answer as Codex should store it: thinking as notes, tool calls with their group."""
    out = []
    for item in items:
        if isinstance(item, dict) and item.get("type") == "reasoning":
            note = reasoning_to_note(item)
            if note:
                out.append(note)
        else:
            out.append(grouped_call(item, names))
    return out


def is_status(item):
    return isinstance(item, dict) and item.get("type") == "reasoning" and str(item.get("id", "")).startswith(STATUS_ID)


# How long the model may think per request, by effort (tokens). Strata closes the thinking at the budget and goes on to
# the call or the answer. Without it a local model thought 12-17k tokens (3-5 minutes) before one step of a coding task.
THINKING_BUDGET = {"none": 0, "low": 2048, "high": 8192, "xhigh": 24576}


def rewrite_request(body):
    reasoning = body.get("reasoning")
    if OPTIONS.get("effort") in ("none", "low", "high", "xhigh"):
        # The panel pins the effort, whatever is picked in Codex.
        reasoning = body["reasoning"] = dict(reasoning) if isinstance(reasoning, dict) else {}
        reasoning["effort"] = OPTIONS["effort"]
    elif isinstance(reasoning, dict) and isinstance(reasoning.get("effort"), str):
        reasoning["effort"] = EFFORTS.get(reasoning["effort"].lower(), "high")
    for key in ("temperature", "top_p"):
        if isinstance(OPTIONS.get(key), (int, float)):
            body[key] = OPTIONS[key]
    effort = (body.get("reasoning") or {}).get("effort") if isinstance(body.get("reasoning"), dict) else None
    budgets = {**THINKING_BUDGET, **(OPTIONS.get("thinking_budget") or {})}
    if body.get("reasoning_budget_tokens") is None and budgets.get(effort):
        body["reasoning_budget_tokens"] = budgets[effort]
    limit = OPTIONS.get("max_output_tokens") or 0
    if limit > 0 and not (isinstance(body.get("max_output_tokens"), int) and 0 < body["max_output_tokens"] <= limit):
        body["max_output_tokens"] = limit
    fmt = (body.get("text") or {}).get("format") if isinstance(body.get("text"), dict) else None
    structured = isinstance(fmt, dict) and fmt.get("type") in ("json_schema", "json_object")
    if structured and body.get("tools"):
        for key in ("tools", "tool_choice", "parallel_tool_calls"):
            body.pop(key, None)
    note = OPTIONS.get("mode_note")
    if note and not structured and body.get("tools"):
        # The work mode picked in the Local Codex window (Max, Overnight): a short block
        # at the end of the instructions. Only agent turns get it, not titles or summaries.
        # The Codex app sends its instructions as the first developer message, the
        # command-line tool as "instructions".
        first = body["input"][0] if isinstance(body.get("input"), list) and body["input"] else None
        if isinstance(body.get("instructions"), str) and body["instructions"].strip():
            body["instructions"] = body["instructions"].rstrip() + "\n\n" + note
        elif isinstance(first, dict) and first.get("role") in ("developer", "system") and isinstance(first.get("content"), list):
            parts = [dict(p) if isinstance(p, dict) else p for p in first["content"]]
            for part in reversed(parts):
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    part["text"] = part["text"].rstrip() + "\n\n" + note
                    body["input"][0] = {**first, "content": parts}
                    break
    if isinstance(body.get("input"), list):
        # The proxy's own status steps are for the screen, not for the model.
        body["input"] = [note_to_reasoning(i) if is_note(i) else flat_call(to_llama(i))
                         for i in body["input"] if not is_status(i)]
    names = {}
    if isinstance(body.get("tools"), list):
        body["tools"], names = flatten_tools(body["tools"])
    return body, names


WARMUP = os.path.expanduser("~/.cache/scarlet/warmup.json")
LAST_REQUEST = os.path.expanduser("~/.cache/scarlet/last-agent-request.json")
_warm_seen = [None]
_warm = {"key": None, "lock": threading.Lock()}
HI = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Hi"}]}


def warm(request):
    """Make llama-server keep a checkpoint at the end of the constant head of a Codex chat.

    This model's state can only be rolled back to a checkpoint, and the server makes one
    where the last user message starts. Chats differ from each other soon after the tool
    list and the instructions (the chat's folder is named there), so a checkpoint made by
    an ordinary request is of no use to the next chat, which then reads all ~15k tokens.
    A short request, tools + instructions + "Hi", puts a checkpoint exactly at the end of
    the common part; every later chat reads only what follows (measured: 6.2k tokens, 12 s
    instead of 28 s). Done once per head: after a model start and when the head changes.
    """
    items = request.get("input")
    if not request.get("tools") or not isinstance(items, list) or not items or not isinstance(items[0], dict) \
            or items[0].get("role") not in ("developer", "system"):
        return False
    key = hash(json.dumps([request.get("tools"), request.get("instructions"), items[0]], sort_keys=True))
    with _warm["lock"]:
        if _warm["key"] == key:
            return False
        body = {k: v for k, v in request.items() if k not in ("input", "stream", "prompt_cache_key", "client_metadata", "max_output_tokens")}
        body.update(input=[items[0], HI], stream=False, max_output_tokens=1)
        try:
            upstream = http.client.HTTPConnection("127.0.0.1", UPSTREAM, timeout=300)
            upstream.request("POST", "/v1/responses", body=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
            ok = upstream.getresponse().status == 200
            upstream.close()
        except OSError:
            ok = False
        if ok:
            _warm["key"] = key
        return ok


def remember_head(request):
    """Keep the head of a chat's first request (instructions, tools, the app's context
    messages) so that the manager can read it into the model right after a start: the
    user's first message then reads only its own tail instead of ~16k tokens."""
    try:
        items = request.get("input")
        if not request.get("tools") or not isinstance(items, list) or len(items) < 2:
            return
        if any(isinstance(i, dict) and (i.get("type") in ("function_call", "function_call_output", "reasoning")
                                        or i.get("role") == "assistant") for i in items):
            return   # not the first request of a chat
        head = {k: v for k, v in request.items() if k not in ("input", "stream", "prompt_cache_key", "client_metadata", "max_output_tokens")}
        head["input"] = items[:-1] + [HI]
        text = json.dumps(head)
        mark = hash(text)
        if mark == _warm_seen[0]:
            return
        _warm_seen[0] = mark
        os.makedirs(os.path.dirname(WARMUP), exist_ok=True)
        fd = os.open(WARMUP + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(text)
        os.replace(WARMUP + ".tmp", WARMUP)
    except (OSError, TypeError, ValueError):
        pass
    warm(request)   # a head the model has not seen since its start: checkpoint it before the chat itself


class Unescaper:
    """Turns the JSON-escaped text of tool-call arguments into readable text, piece by piece."""
    SIMPLE = {"n": "\n", "t": "\t", "r": "", '"': '"', "\\": "\\", "/": "/", "b": "", "f": ""}

    def __init__(self):
        self.pending = ""

    def feed(self, text):
        text, self.pending, out, i = self.pending + text, "", [], 0
        while i < len(text):
            char = text[i]
            if char != "\\":
                out.append(char)
                i += 1
            elif i + 1 >= len(text):
                self.pending = text[i:]
                break
            elif text[i + 1] == "u":
                if i + 6 > len(text):
                    self.pending = text[i:]
                    break
                try:
                    out.append(chr(int(text[i + 2:i + 6], 16)))
                except ValueError:
                    out.append(text[i:i + 6])
                i += 6
            else:
                out.append(self.SIMPLE.get(text[i + 1], "\\" + text[i + 1]))
                i += 2
        return "".join(out).replace("```", "` ` `")


class LiveStream:
    """Rewrites one streamed /v1/responses answer from llama-server for Codex."""

    def __init__(self, write, watch=None, names=None):
        self.write = write            # write(event name, data dict); may raise OSError
        self.watch = watch            # the panel's view of this request, or None
        self.names = names or {}      # flat tool name -> (group, name), see flatten_tools
        self.lock = threading.Lock()  # the prompt-progress thread writes too
        self.started = False          # llama-server has sent its first event
        self.next_index = 0           # our own output_index numbering
        self.index = {}               # llama's output_index -> ours
        self.status = None            # the open status step: {"id", "index", "text"}
        self.thinking = {}            # reasoning item id -> {"index", "text", "note"}: its open thinking note
        self.closed = set()           # reasoning items whose note is already finished
        self.calls = {}               # tool-call item id -> {"added": event, "text": Unescaper}
        self.completed = False

    # -- status steps: text the proxy shows while the model is silent ------------
    def status_open(self, title):
        if self.status is not None:
            return
        item_id, index = STATUS_ID + uuid.uuid4().hex[:12], self.next_index
        self.next_index += 1
        self.status = {"id": item_id, "index": index, "text": ""}
        self.write("response.output_item.added", {"type": "response.output_item.added", "output_index": index, "item": {
            "id": item_id, "type": "reasoning", "summary": [], "content": [], "encrypted_content": "", "status": "in_progress"}})
        self.write("response.reasoning_summary_part.added", {
            "type": "response.reasoning_summary_part.added", "item_id": item_id, "output_index": index,
            "summary_index": 0, "part": {"type": "summary_text", "text": ""}})
        self.status_add(title)

    def status_add(self, text):
        if self.status is None or not text:
            return
        self.status["text"] += text
        self.write("response.reasoning_summary_text.delta", {
            "type": "response.reasoning_summary_text.delta", "item_id": self.status["id"],
            "output_index": self.status["index"], "summary_index": 0, "delta": text})

    def status_close(self):
        if self.status is None:
            return
        status, self.status = self.status, None
        self.summary_done(status["id"], status["index"], status["text"])
        self.write("response.output_item.done", {"type": "response.output_item.done", "output_index": status["index"], "item": {
            "id": status["id"], "type": "reasoning", "summary": [{"type": "summary_text", "text": status["text"]}],
            "content": [], "encrypted_content": "", "status": "completed"}})

    def summary_done(self, item_id, index, text):
        self.write("response.reasoning_summary_text.done", {
            "type": "response.reasoning_summary_text.done", "item_id": item_id, "output_index": index,
            "summary_index": 0, "text": text})
        self.write("response.reasoning_summary_part.done", {
            "type": "response.reasoning_summary_part.done", "item_id": item_id, "output_index": index,
            "summary_index": 0, "part": {"type": "summary_text", "text": text}})

    def thinking_close(self):
        """Finish the open thinking notes. llama-server closes its reasoning item only after
        the next item has begun; Codex gets one item at a time, so close them here."""
        for item_id, note in list(self.thinking.items()):
            del self.thinking[item_id]
            self.closed.add(item_id)
            if note["note"] is None:
                continue  # the model did not think: nothing was shown
            full = THINK_LABEL + note["text"]
            self.write("response.output_text.done", {"type": "response.output_text.done", "item_id": note["note"],
                                                     "output_index": note["index"], "content_index": 0, "text": full})
            self.write("response.content_part.done", {"type": "response.content_part.done", "item_id": note["note"],
                                                      "output_index": note["index"], "content_index": 0,
                                                      "part": {"type": "output_text", "text": full, "annotations": []}})
            self.write("response.output_item.done", {"type": "response.output_item.done", "output_index": note["index"],
                                                     "item": note_item(note["note"], note["text"])})

    # -- the prompt-reading phase -------------------------------------------------
    def prompt_progress(self, text, title="Reading the prompt"):  # the app shows the text as one growing line
        """Called from the progress thread until llama-server sends its first event."""
        with self.lock:
            if self.started or self.completed:
                return False
            self.status_open(title)
            self.status_add(text)
            return True

    # -- events from llama-server -------------------------------------------------
    def mapped(self, data):
        if "output_index" in data:
            upstream = data["output_index"]
            if upstream not in self.index:
                self.index[upstream] = self.next_index
                self.next_index += 1
            data["output_index"] = self.index[upstream]
        return data

    def event(self, name, data):
        with self.lock:
            self.started = True
            self.handle(name, data)

    def handle(self, name, data):
        kind = data.get("type") or name
        item = data.get("item") if isinstance(data.get("item"), dict) else {}
        if kind in ("response.created", "response.in_progress"):
            return  # the proxy already announced the response
        if kind == "response.output_item.added" and item.get("type") == "function_call":
            # Hold the call back and show its text while the model writes it.
            self.status_close()
            self.thinking_close()
            self.calls[item.get("id")] = {"added": data, "text": Unescaper()}
            self.seen("tool", f"{item.get('name') or 'tool'}\n")
            if live():
                self.status_open(f"Writing a call to {item.get('name') or 'a tool'}:\n\n")
                self.status_add("```\n")
            return
        if kind == "response.function_call_arguments.delta" and data.get("item_id") in self.calls:
            text = self.calls[data["item_id"]]["text"].feed(data.get("delta", ""))
            self.seen("tool", text)
            self.status_add(text)
            return
        if kind == "response.function_call_arguments.done" and data.get("item_id") in self.calls:
            return
        if kind == "response.output_item.done" and item.get("id") in self.calls:
            call = self.calls.pop(item["id"])
            self.seen("tool", "\n\n")
            self.status_add("\n```")
            self.status_close()
            grouped_call(call["added"].get("item"), self.names)
            grouped_call(item, self.names)
            self.write("response.output_item.added", self.mapped(call["added"]))
            self.write(name, self.mapped(data))
            return
        if kind == "response.output_item.added" and item.get("type") == "reasoning":
            # Not shown yet: the note opens with the first piece of thinking.
            self.status_close()
            self.thinking_close()
            self.thinking[item.get("id")] = {"index": None, "text": "", "note": None, "upstream": data.get("output_index", 0)}
            return
        if kind == "response.output_item.added":
            self.status_close()
            self.thinking_close()
            self.write(name, self.mapped(data))
            return
        if kind == "response.reasoning_text.delta":
            note = self.thinking.get(data.get("item_id"))
            if note is None:
                return  # a late piece for an item that is already closed
            if note["note"] is None:
                note["index"] = self.mapped({"output_index": note["upstream"]})["output_index"]
                note["note"] = THINK_ID + str(data.get("item_id", ""))[3:]
                self.write("response.output_item.added", {"type": "response.output_item.added", "output_index": note["index"],
                                                          "item": note_item(note["note"], "", "in_progress")})
                self.write("response.content_part.added", {"type": "response.content_part.added", "item_id": note["note"],
                                                           "output_index": note["index"], "content_index": 0,
                                                           "part": {"type": "output_text", "text": "", "annotations": []}})
                self.write("response.output_text.delta", {"type": "response.output_text.delta", "item_id": note["note"],
                                                          "output_index": note["index"], "content_index": 0, "delta": THINK_LABEL})
            note["text"] += data.get("delta", "")
            self.seen("thinking", data.get("delta", ""))
            self.write("response.output_text.delta", {"type": "response.output_text.delta", "item_id": note["note"],
                                                      "output_index": note["index"], "content_index": 0, "delta": data.get("delta", "")})
            return
        if kind == "response.reasoning_text.done":
            return
        if kind == "response.output_item.done" and item.get("type") == "reasoning":
            if item.get("id") in self.thinking:
                self.thinking_close()
            return  # Codex has the thinking as a note; the reasoning item itself is not sent
        if kind in ("response.completed", "response.failed", "response.incomplete", "error"):
            self.status_close()
            self.thinking_close()
            self.completed = True
            if isinstance((data.get("response") or {}).get("output"), list):
                data["response"]["output"] = final_output(data["response"]["output"], self.names)
            self.write(name, data)
            return
        if kind == "response.output_text.delta":
            self.seen("answer", data.get("delta", ""))
        self.write(name, self.mapped(data))

    def seen(self, kind, text):
        if self.watch is not None and text:
            try:
                self.watch.text(kind, text)
            except Exception:  # the panel must never break an answer
                pass

    def fail(self, message):
        with self.lock:
            if self.completed:
                return
            self.started = self.completed = True
            self.status_close()
            self.write("response.failed", {"type": "response.failed", "response": {
                "id": "resp_qwen4proxy", "object": "response", "status": "failed",
                "error": {"code": "server_error", "message": message}}})


def slot_progress():
    """What llama-server is doing right now: (prompt tokens read, prompt tokens total) or None."""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", UPSTREAM, timeout=2)
        conn.request("GET", "/slots")
        slots = json.loads(conn.getresponse().read())
        conn.close()
    except (OSError, ValueError, http.client.HTTPException):
        return None
    for slot in slots if isinstance(slots, list) else []:
        if slot.get("is_processing"):
            return int(slot.get("n_prompt_tokens_processed") or 0), int(slot.get("n_prompt_tokens") or 0)
    return None


def watch_prompt(stream, stop):
    """While llama-server reads the prompt and sends nothing, show how far it is."""
    began, shown, last = time.monotonic(), -1, 0.0
    while not stop.wait(1.0):
        waited = time.monotonic() - began
        if waited < 2.5:
            continue  # a short wait needs no status
        progress = PROGRESS() if PROGRESS else slot_progress()
        text = ""
        if progress and progress[1] > 0 and 0 < progress[0] <= progress[1]:
            percent = int(100 * progress[0] / progress[1])
            if percent > shown:
                first = shown < 0 and last == 0
                text = (f" ({progress[1]:,} tokens): " if first else " · ") + f"{percent}%"
                shown = percent
        elif shown < 0 and waited - last >= 5:
            text = (": " if last == 0 else " · ") + f"{int(waited)} s"
            last = waited
        if text:
            try:
                if not stream.prompt_progress(text):
                    return
            except OSError:
                return


class Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    replied = False

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.forward(None)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.forward(self.rfile.read(length) if length else b"")

    def forward(self, body):
        is_responses = self.command == "POST" and self.path.split("?")[0].rstrip("/").endswith("/responses")
        plain = (self.headers.get("Content-Encoding") or "identity").lower() == "identity"
        streaming, names = False, {}
        if is_responses and plain and body:
            try:
                request, names = rewrite_request(json.loads(body))
                streaming = request.get("stream") is True
                title = local_title(request) if OPTIONS.get("local_titles", True) else None
                if title is not None:
                    return self.answer_locally(title, streaming)
                remember_head(request)
                body = json.dumps(request).encode()
                if request.get("tools"):   # the last agent request as the model gets it: for measuring the prompt
                    try:
                        with open(LAST_REQUEST, "wb") as f:
                            f.write(body)
                    except OSError:
                        pass
            except (ValueError, AttributeError, TypeError):
                is_responses = False  # not JSON we understand: pass it through untouched
        else:
            if is_responses and not plain:
                log(f"a {self.headers.get('Content-Encoding')} request passed through unread (the proxy reads identity only)")
            is_responses = False
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("host", "content-length", "connection", "accept-encoding")}
        if body is not None:
            headers["Content-Length"] = str(len(body))
        upstream = http.client.HTTPConnection("127.0.0.1", UPSTREAM, timeout=None)

        # If Codex goes away (the user pressed Stop), drop the upstream request too,
        # so llama-server stops generating instead of finishing a reply nobody reads.
        done = threading.Event()

        def watch_client():
            while not done.is_set():
                try:
                    readable, _, _ = select.select([self.connection], [], [], 1.0)
                    if readable and self.connection.recv(1, socket.MSG_PEEK) == b"":
                        break
                except (OSError, ValueError):
                    break
            else:
                return
            done.set()
            try:
                upstream.sock.shutdown(socket.SHUT_RDWR)
            except (OSError, AttributeError):
                pass

        threading.Thread(target=watch_client, daemon=True).start()
        try:
            if is_responses and streaming:
                self.live(upstream, body, headers, done, names)
                return
            upstream.request(self.command, self.path, body=body, headers=headers)
            response = upstream.getresponse()
            content_type = response.getheader("Content-Type") or ""
            if is_responses and response.status == 200 and "json" in content_type:
                data = json.loads(response.read())
                if isinstance(data.get("output"), list):
                    data["output"] = final_output(data["output"], names)
                self.reply(200, json.dumps(data).encode(), content_type)
            else:
                self.relay_raw(response)
        except (OSError, http.client.HTTPException, ValueError) as error:
            # Usually one side hung up. Note it, and tell Codex if nothing was sent yet.
            if not done.is_set():
                log(f"{self.command} {self.path}: {type(error).__name__}: {error}")
            if not self.replied:
                try:
                    self.fail(502, f"scarlet codex-proxy: llama-server on port {UPSTREAM}: {type(error).__name__}: {error}")
                except OSError:
                    pass
        finally:
            done.set()
            upstream.close()
            self.close_connection = True

    def answer_locally(self, text, streaming):
        """A complete answer made by the adapter itself, in llama-server's own event format."""
        message = {"type": "message", "status": "completed", "id": "msg_qwen4local_" + uuid.uuid4().hex[:12], "role": "assistant",
                   "content": [{"type": "output_text", "annotations": [], "text": text}]}
        response = {"id": "resp_qwen4local", "object": "response", "status": "completed", "model": "qwen4-35b-a3b", "output": [message],
                    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "input_tokens_details": {"cached_tokens": 0}}}
        if not streaming:
            return self.reply(200, json.dumps(response).encode())
        self.start(200, "text/event-stream")
        for name, data in (
            ("response.created", {"response": {"id": response["id"], "object": "response", "status": "in_progress"}}),
            ("response.output_item.added", {"output_index": 0, "item": {**message, "status": "in_progress", "content": []}}),
            ("response.output_text.delta", {"item_id": message["id"], "output_index": 0, "content_index": 0, "delta": text}),
            ("response.output_item.done", {"output_index": 0, "item": message}),
            ("response.completed", {"response": response}),
        ):
            self.wfile.write(f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n".encode())
        self.wfile.flush()
        self.close_connection = True

    def live(self, upstream, body, headers, done, names):
        """A streamed /v1/responses answer: reply at once, then rewrite llama-server's events."""
        self.start(200, "text/event-stream")

        def write(name, data):
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()

        watch = OBSERVER.begin(json.loads(body)) if OBSERVER else None
        stream = LiveStream(write, watch, names)
        write("response.created", {"type": "response.created", "response": {
            "id": "resp_qwen4proxy", "object": "response", "status": "in_progress"}})
        if live():
            threading.Thread(target=watch_prompt, args=(stream, done), daemon=True).start()
        try:
            self.live_run(upstream, body, headers, done, stream)
        finally:
            if watch is not None:
                watch.end()

    def live_run(self, upstream, body, headers, done, stream):
        try:
            upstream.request("POST", self.path, body=body, headers=headers)
            response = upstream.getresponse()
            if response.status != 200:
                text = response.read().decode("utf-8", "replace")
                try:
                    text = json.loads(text)["error"]["message"]
                except (ValueError, KeyError, TypeError):
                    pass
                log(f"llama-server answered {response.status}: {text[:300]}")
                stream.fail(f"llama-server answered {response.status}: {text[:500]}")
                return
            name, lines = None, []
            for raw_line in response:
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                if line == "":
                    if lines:
                        try:
                            stream.event(name, json.loads("\n".join(lines)))
                        except ValueError:
                            pass
                    name, lines = None, []
                elif line.startswith("event:"):
                    name = line[6:].strip()
                elif line.startswith("data:"):
                    lines.append(line[5:].lstrip(" "))
            if not stream.completed and not done.is_set():
                stream.fail("llama-server closed the stream before the answer was complete")
        except (OSError, http.client.HTTPException) as error:
            if not done.is_set():
                log(f"stream: {type(error).__name__}: {error}")
                try:
                    stream.fail(f"scarlet codex-proxy: llama-server on port {UPSTREAM}: {type(error).__name__}: {error}")
                except OSError:
                    pass

    def start(self, status, content_type):
        self.replied = True
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

    def relay_raw(self, response):
        self.start(response.status, response.getheader("Content-Type"))
        while True:
            chunk = response.read1(65536)
            if not chunk:
                break
            self.wfile.write(chunk)
            self.wfile.flush()

    def reply(self, status, body, content_type="application/json"):
        self.replied = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def fail(self, status, message):
        self.reply(status, json.dumps({"error": {"message": message, "type": "proxy_error", "code": status}}).encode())
        self.close_connection = True


def exit_with(pid):
    """Leave when llama-server (the process this proxy belongs to) is gone."""
    while True:
        threading.Event().wait(2.0)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            os._exit(0)
        except PermissionError:
            pass


def listen():
    """Bind the port; wait a little if a proxy from the previous run is still leaving."""
    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    for _ in range(15):
        try:
            return ThreadingHTTPServer(("127.0.0.1", LISTEN), Proxy)
        except OSError:
            threading.Event().wait(1.0)
    sys.exit(f"scarlet codex-proxy: port {LISTEN} is busy")


if __name__ == "__main__":
    watch = os.environ.get("QWEN4_PROXY_WATCH_PID")
    if watch:
        pid = os.getppid() if watch == "parent" else int(watch)
        threading.Thread(target=exit_with, args=(pid,), daemon=True).start()
    try:
        listen().serve_forever()
    except KeyboardInterrupt:
        pass
