"""codexhome.py - Scarlet's own Codex home for coding agents on the local model (engine/codex-home is the template).

Codex's default home for this model costs the local model ~18,500 tokens before the task: GPT-tuned base instructions
(5k), sub-agent, goal and app tools it cannot use well (7k), a skills list (2k) and the machine-wide AGENTS.md (3.6k).
This home brings it to ~2,500: base instructions written for the local model, apply_patch for edits (the engine proxy
turns it into a plain function), only the shell and patch tools, and the machine rules in short (the generic ones in engine/codex-home/AGENTS.md plus the user's own ~/.config/scarlet/agent-rules.md). Measured with
dev/prompt_probe.py.
"""
import os
import shutil

import paths

TEMPLATE = os.path.join(paths.CODE, "engine", "codex-home")
RULES = os.environ.get("SCARLET_AGENT_RULES") or os.path.join(paths.CONFIG, "agent-rules.md")   # optional, the user's own
HOME = os.environ.get("SCARLET_CODEX_HOME") or os.path.join(paths.DATA, "codex-home")


def ensure(home=HOME):
    """Writes (or refreshes) the home from the template; keeps Codex's own state (threads, sessions) there."""
    os.makedirs(home, exist_ok=True)
    catalog = os.path.join(home, "models.json")
    shutil.copyfile(os.path.join(TEMPLATE, "models.json"), catalog)
    rules = open(os.path.join(TEMPLATE, "AGENTS.md")).read()
    try:   # the user's own extra rules (their projects, build scripts, habits), appended to the generic ones
        with open(RULES) as f:
            extra = f.read().strip()
        if extra:
            rules = rules.rstrip("\n") + "\n\n# The user's own rules\n" + extra + "\n"
    except OSError:
        pass
    with open(os.path.join(home, "AGENTS.md"), "w") as f:
        f.write(rules)
    with open(os.path.join(TEMPLATE, "config.toml.in")) as f:
        config = f.read().replace("@CATALOG@", catalog).replace("@BROWSER@", os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_browser.py"))
    path = os.path.join(home, "config.toml")
    keep = ""
    if os.path.exists(path):   # Codex adds trusted projects to the file itself: keep them
        with open(path) as f:
            old = f.read()
        keep = "".join("\n" + block for block in old.split("\n[")[1:] if block.startswith("projects."))
        keep = keep.replace("\nprojects.", "\n[projects.")
    with open(path, "w") as f:
        f.write(config + keep)
    return home
