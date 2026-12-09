"""The engine proxy and the lean Codex home: python3 -m unittest tests.test_engine (no model, no network)."""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))
sys.path.insert(0, os.path.join(ROOT, "scarlet"))
_argv, sys.argv = sys.argv, sys.argv[:1]   # the proxy reads its ports from the command line at import
import codexproxy  # noqa: E402
sys.argv = _argv
import codexhome  # noqa: E402

PATCH_TOOL = {"type": "custom", "name": "apply_patch", "description": "Edit files. This is a FREEFORM tool, so do not wrap the patch in JSON.",
              "format": {"type": "grammar", "syntax": "lark", "definition": "start: begin_patch hunk+ end_patch"}}


class Proxy(unittest.TestCase):
    def test_freeform_tool_becomes_a_function_and_back(self):
        tools, names = codexproxy.flatten_tools([PATCH_TOOL, {"type": "function", "name": "exec_command", "parameters": {}}])
        patch = [t for t in tools if t["name"] == "apply_patch"][0]
        self.assertEqual(patch["type"], "function")
        self.assertEqual(patch["parameters"]["required"], ["input"])
        self.assertNotIn("FREEFORM", patch["description"])
        text = "*** Begin Patch\n*** Add File: a.txt\n+hi\n*** End Patch\n"
        call = codexproxy.grouped_call({"type": "function_call", "call_id": "c1", "name": "apply_patch",
                                        "arguments": json.dumps({"input": text})}, names)
        self.assertEqual(call["type"], "custom_tool_call")
        self.assertEqual(call["input"], text)
        self.assertNotIn("arguments", call)

    def test_freeform_history_goes_back_as_functions(self):
        call = codexproxy.flat_call({"type": "custom_tool_call", "call_id": "c1", "name": "apply_patch", "input": "X"})
        self.assertEqual(call["type"], "function_call")
        self.assertEqual(json.loads(call["arguments"]), {"input": "X"})
        out = codexproxy.flat_call({"type": "custom_tool_call_output", "call_id": "c1", "output": "Done"})
        self.assertEqual(out, {"call_id": "c1", "type": "function_call_output", "output": "Done"})

    def test_raw_text_arguments_are_kept(self):
        _, names = codexproxy.flatten_tools([PATCH_TOOL])
        call = codexproxy.grouped_call({"type": "function_call", "name": "apply_patch", "arguments": "*** Begin Patch"}, names)
        self.assertEqual(call["input"], "*** Begin Patch")

    def test_thinking_budget_follows_the_effort(self):
        codexproxy.OPTIONS.pop("effort", None)
        body, _ = codexproxy.rewrite_request({"reasoning": {"effort": "low"}, "input": []})
        self.assertEqual(body["reasoning_budget_tokens"], codexproxy.THINKING_BUDGET["low"])
        body, _ = codexproxy.rewrite_request({"reasoning": {"effort": "high"}, "input": [], "reasoning_budget_tokens": 5})
        self.assertEqual(body["reasoning_budget_tokens"], 5)


class Home(unittest.TestCase):
    def test_home_is_written_and_keeps_trusted_projects(self):
        home = tempfile.mkdtemp(prefix="scarlet-home-")
        codexhome.ensure(home)
        config = open(os.path.join(home, "config.toml")).read()
        self.assertIn(os.path.join(home, "models.json"), config)
        self.assertIn("multi_agent = false", config)
        with open(os.path.join(home, "config.toml"), "a") as f:
            f.write('\n[projects."/tmp/x"]\ntrust_level = "trusted"\n')
        codexhome.ensure(home)
        self.assertIn('[projects."/tmp/x"]', open(os.path.join(home, "config.toml")).read())
        catalog = json.load(open(os.path.join(home, "models.json")))["models"][0]
        self.assertEqual(catalog["apply_patch_tool_type"], "freeform")
        self.assertLess(len(catalog["base_instructions"]), 4000)

    def test_users_own_rules_are_appended(self):
        home = tempfile.mkdtemp(prefix="scarlet-home-")
        rules = os.path.join(home, "rules.md")
        with open(rules, "w") as f:
            f.write("- build with make -j2\n")
        old, codexhome.RULES = codexhome.RULES, rules
        try:
            codexhome.ensure(home)
            text = open(os.path.join(home, "AGENTS.md")).read()
            self.assertIn("build with make -j2", text)
            self.assertIn("No sudo", text)
            os.remove(rules)
            codexhome.ensure(home)
            self.assertNotIn("make -j2", open(os.path.join(home, "AGENTS.md")).read())
        finally:
            codexhome.RULES = old


class Config(unittest.TestCase):
    def test_path_keys_survive_clean_and_default_to_nothing_personal(self):
        import manager
        s = manager.clean({"gguf": "/m/x.gguf", "llama_libs": ["/a", 5], "model": "my model!"})
        self.assertEqual(s["gguf"], "/m/x.gguf")
        self.assertEqual(s["llama_libs"], ["/a"])
        self.assertEqual(s["model"], "default")
        self.assertEqual(manager.clean({})["mmproj"], "")


if __name__ == "__main__":
    unittest.main()
