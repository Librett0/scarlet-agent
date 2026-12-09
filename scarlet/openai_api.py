"""An OpenAI-compatible Chat Completions API for Scarlet, so any program on this PC can use the local model
with or without Scarlet's tools (web search, pages, memory, Python, files).

Two model names: "scarlet" (no tools) and "scarlet-tools" (tools on). Only programs on this PC may call it
(the server checks). Standard library only.
"""
import json
import threading
import time

MODELS = {"scarlet": False, "scarlet-tools": True}
EFFORTS = ("low", "high", "xhigh")


class Bridge:
    def __init__(self, answer, ensure):
        self.answer = answer    # answer(messages, effort, stop, emit, use_tools) -> {"content", "thinking", "stats"}
        self.ensure = ensure    # ensure() -> "" when ready, else an error text

    def models(self):
        return {"object": "list", "data": [{"id": name, "object": "model", "created": 0, "owned_by": "scarlet"}
                                          for name in MODELS]}

    def complete(self, body, write=None):
        err = self._validate(body)
        if err:
            return 400, {"error": {"message": err, "type": "invalid_request_error"}}
        model = body.get("model", "scarlet")
        effort = body.get("reasoning_effort")
        effort = effort if effort in EFFORTS else ("off" if effort == "none" else "low")
        why = self.ensure()
        if why:
            return 503, {"error": {"message": why, "type": "server_error"}}
        stop = threading.Event()
        stream = body.get("stream") is True
        chat_id = "chatcmpl-" + __import__("secrets").token_hex(12)
        created = int(time.time())
        base = {"id": chat_id, "object": "chat.completion.chunk", "created": created, "model": model}
        if not stream:
            try:
                out = self.answer(_messages(body["messages"]), effort, stop, lambda event: None, MODELS[model])
            except Exception as exc:
                return 502, {"error": {"message": str(exc), "type": "server_error"}}
            stats = out.get("stats") or {}
            tokens, read = stats.get("tokens"), stats.get("read")
            return 200, {"id": chat_id, "object": "chat.completion", "created": created, "model": model,
                         "choices": [{"index": 0, "message": {"role": "assistant", "content": out.get("content", ""),
                                                              "reasoning_content": out.get("thinking") or None},
                                      "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": read or 0, "completion_tokens": tokens or 0,
                                   "total_tokens": (read or 0) + (tokens or 0)}}
        try:
            write(_chunk(base, {"role": "assistant"}))

            def emit(event):
                if "think" in event:
                    write(_chunk(base, {"reasoning_content": event["think"]}))
                elif "text" in event:
                    write(_chunk(base, {"content": event["text"]}))

            try:
                out = self.answer(_messages(body["messages"]), effort, stop, emit, MODELS[model])
                stats = out.get("stats") or {}
                tokens, read = stats.get("tokens"), stats.get("read")
                usage = {"prompt_tokens": read or 0, "completion_tokens": tokens or 0,
                         "total_tokens": (read or 0) + (tokens or 0)} if (body.get("stream_options") or {}).get(
                    "include_usage") else None
                write(_chunk(base, {}, finish="stop", usage=usage))
            except Exception as exc:
                write(_chunk(base, {"content": "[error: %s]" % exc}))
            write(b"data: [DONE]\n\n")
        except OSError:
            stop.set()
        return 200, None

    def _validate(self, body):
        messages = body.get("messages") if isinstance(body, dict) else None
        if not isinstance(messages, list) or not messages:
            return "body must contain a non-empty list of messages"
        for m in messages:
            if not isinstance(m, dict) or m.get("role") not in ("system", "user", "assistant", "tool"):
                return "each message needs a role of system, user, assistant or tool"
            content = m.get("content")
            if isinstance(content, str):
                continue
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict) or part.get("type") not in ("text", "image_url"):
                        return "each content part must be type text or image_url"
                    if part["type"] == "image_url" and not isinstance(part.get("image_url"), dict):
                        return "image_url parts need an image_url object"
                continue
            return "each message content must be a string or a list of parts"
        model = body.get("model", "scarlet")
        if not isinstance(model, str) or model not in MODELS:
            return "unknown model %r (use %s)" % (model, ", ".join(MODELS))
        return ""


def _messages(messages):
    """Text-only part lists become one string; with a picture the parts go to the model as OpenAI parts."""
    out = []
    for m in messages:
        content = m["content"]
        if isinstance(content, list):
            if all(p["type"] == "text" for p in content):
                content = "\n".join(str(p.get("text") or "") for p in content)
            else:
                content = [{"type": "text", "text": str(p.get("text") or "")} if p["type"] == "text"
                           else {"type": "image_url", "image_url": p["image_url"]} for p in content]
        out.append({"role": m["role"], "content": content})
    return out


def _chunk(base, delta, finish=None, usage=None):
    chunk = dict(base)
    chunk["choices"] = [{"index": 0, "delta": delta, "finish_reason": finish}]
    if usage is not None:
        chunk["usage"] = usage
    return b"data: " + json.dumps(chunk, ensure_ascii=False).encode() + b"\n\n"
