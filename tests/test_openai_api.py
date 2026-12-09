"""python3 -m unittest tests.test_openai_api  (from the repository root)"""
import json
import os
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "scarlet"))
import openai_api  # noqa: E402


class Fake:
    """answer() replacement: emits think and text events, remembers what it was called with."""

    def __init__(self, use_tools=None, stats=None):
        self.calls = []
        self.stats = stats or {"tokens": 5, "read": 12, "seconds": 1.0}
        self.use_tools = use_tools

    def __call__(self, messages, effort, stop, emit, use_tools):
        self.calls.append({"messages": messages, "effort": effort, "use_tools": use_tools})
        emit({"think": "hm "})
        emit({"tool": {"name": "search"}})
        emit({"text": "Hello "})
        emit({"text": "world"})
        emit({"tool_done": {"id": "1", "ok": True}})
        return {"content": "Hello world", "thinking": "hm ", "stats": self.stats}


def messages(content="Hi"):
    return [{"role": "user", "content": content}]


def parse(data):
    out = []
    for block in data.decode().split("\n\n"):
        if not block:
            continue
        assert block.startswith("data: ")
        payload = block[len("data: "):]
        out.append(payload if payload == "[DONE]" else json.loads(payload))
    return out


class OpenaiApi(unittest.TestCase):
    def test_models(self):
        bridge = openai_api.Bridge(Fake(), lambda: "")
        got = bridge.models()
        self.assertEqual(got["object"], "list")
        self.assertEqual([d["id"] for d in got["data"]], ["scarlet", "scarlet-tools"])
        self.assertTrue(all(d["object"] == "model" and d["created"] == 0 and d["owned_by"] == "scarlet"
                            for d in got["data"]))

    def test_non_streaming(self):
        fake = Fake()
        bridge = openai_api.Bridge(fake, lambda: "")
        status, body = bridge.complete({"messages": messages()})
        self.assertEqual(status, 200)
        self.assertTrue(body["id"].startswith("chatcmpl-"))
        self.assertEqual(len(body["id"]), len("chatcmpl-") + 24)
        self.assertEqual(body["object"], "chat.completion")
        self.assertEqual(body["model"], "scarlet")
        choice = body["choices"][0]
        self.assertEqual(choice["message"], {"role": "assistant", "content": "Hello world",
                                             "reasoning_content": "hm "})
        self.assertEqual(choice["finish_reason"], "stop")
        self.assertEqual(body["usage"], {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17})
        self.assertEqual(fake.calls[0]["effort"], "low")

    def test_streaming(self):
        fake = Fake()
        bridge = openai_api.Bridge(fake, lambda: "")
        chunks = []
        status, none = bridge.complete({"messages": messages(), "stream": True},
                                       write=lambda b: chunks.append(b))
        self.assertEqual((status, none), (200, None))
        got = parse(b"".join(chunks))
        self.assertEqual(got[0]["choices"][0]["delta"], {"role": "assistant"})
        self.assertEqual(got[1]["choices"][0]["delta"], {"reasoning_content": "hm "})
        self.assertEqual(got[2]["choices"][0]["delta"], {"content": "Hello "})
        self.assertEqual(got[3]["choices"][0]["delta"], {"content": "world"})
        self.assertEqual(got[4]["choices"][0]["finish_reason"], "stop")
        self.assertEqual(got[4]["choices"][0]["delta"], {})
        self.assertEqual(got[-1], "[DONE]")
        ids = {c["id"] for c in got[:-1]}
        self.assertEqual(len(ids), 1)
        self.assertTrue(all(c["object"] == "chat.completion.chunk" and c["model"] == "scarlet" for c in got[:-1]))
        created = {c["created"] for c in got[:-1]}
        self.assertEqual(len(created), 1)

    def test_streaming_usage(self):
        bridge = openai_api.Bridge(Fake(), lambda: "")
        chunks = []
        bridge.complete({"messages": messages(), "stream": True,
                         "stream_options": {"include_usage": True}}, write=lambda b: chunks.append(b))
        got = parse(b"".join(chunks))
        self.assertEqual(got[4]["usage"], {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17})
        self.assertEqual(got[-1], "[DONE]")

    def test_400_missing_messages(self):
        bridge = openai_api.Bridge(Fake(), lambda: "")
        status, body = bridge.complete({})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["type"], "invalid_request_error")
        status, body = bridge.complete({"messages": []})
        self.assertEqual(status, 400)

    def test_400_unknown_model(self):
        bridge = openai_api.Bridge(Fake(), lambda: "")
        status, body = bridge.complete({"messages": messages(), "model": "gpt-9"})
        self.assertEqual(status, 400)
        self.assertIn("gpt-9", body["error"]["message"])

    def test_503_when_not_ready(self):
        bridge = openai_api.Bridge(Fake(), lambda: "model is loading")
        status, body = bridge.complete({"messages": messages()})
        self.assertEqual(status, 503)
        self.assertEqual(body["error"]["message"], "model is loading")

    def test_tools_only_for_scarlet_tools(self):
        fake = Fake()
        bridge = openai_api.Bridge(fake, lambda: "")
        bridge.complete({"messages": messages()})
        bridge.complete({"messages": messages(), "model": "scarlet-tools"})
        self.assertFalse(fake.calls[0]["use_tools"])
        self.assertTrue(fake.calls[1]["use_tools"])

    def test_write_oserror_sets_stop(self):
        seen = {}

        def answer(messages_, effort, stop, emit, use_tools):
            seen["stop"] = stop
            return {"content": "ok", "thinking": "", "stats": {"tokens": 1, "read": 1}}

        calls = []

        def write(b):
            calls.append(b)
            if len(calls) == 3:      # client leaves on the [DONE] write
                raise OSError("client left")

        bridge = openai_api.Bridge(answer, lambda: "")
        status, none = bridge.complete({"messages": messages(), "stream": True}, write=write)
        self.assertEqual((status, none), (200, None))
        self.assertTrue(seen["stop"].is_set())


if __name__ == "__main__":
    unittest.main()
