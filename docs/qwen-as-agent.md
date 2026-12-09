# The local model as a coding agent: what goes wrong, and what Scarlet does about it

Notes from using a 35B mixture-of-experts local model (served by Strata) as a worker under another coding agent, 2026-12-09. Each item: what was
seen, why, and the fix (done, or what is open). Measurements in brackets.

## Fixed

1. **The prompt was mostly noise.** A worker's first request was ~18,500 tokens before the task: Codex's GPT-tuned
   base instructions (5k: personality, writing style, visualizations), 34 tools including sub-agents, goals, apps,
   a JavaScript kernel and 15 GitHub/memory tools (8.7k), a skills list (2k) and a long machine-wide AGENTS.md (3.6k). The local model read ~15 s per fresh turn and the task sat at the end of a long,
   irrelevant prompt. → Workers run on their own Codex engine with `engine/codex-home`: instructions written for the
   local model, shell + apply_patch only, skills list off, the machine rules in 15 lines. [18.5k → 2.5k tokens]

2. **No apply_patch, so edits went through sed and heredocs.** The model catalog had no `apply_patch_tool_type`, so
   Codex offered no patch tool; the model wrote whole files with `cat > f <<EOF` inside one shell call, which also
   meant no per-file diffs for review. → The catalog of the lean home has `freeform` apply_patch; the engine proxy
   offers it to the model server as a function with one string and turns calls and history back to Codex's form.

3. **Thinking without limit.** Strata's thinking budget was ~179k tokens at any effort; with `high` the model thought
   17,660 tokens (4.5 min) and then ended the turn without doing anything; with `low` it still thought 12-14k
   tokens before one step. → The proxy sets `reasoning_budget_tokens` by effort (low 2k, high 8k, xhigh 24k); the
   chat by its own table. Workers default to low.

4. **"Let me…" ends the turn.** The model wrote an intention ("Let me check X") as its message, which Codex takes as
   the final answer: the turn ended with nothing done and the checks failed. → The base instructions say plainly
   that ending a turn means done and that intentions must be tool calls; the server's checks catch it, and the
   reviewer's message starts the next turn in the same context. Open: an automatic nudge (see below).

5. **It checked its own code too lightly.** `py_compile` passed while the code called an API that does not exist
   (`WebView.set_user_agent`) and a retry loop stopped on its own placeholder. → Reviews run the code for real
   (the window under `dev/offscreen.sh`, the server on a test port), never just compile it.

6. **Stray tokens in code.** In the message store it wrote `elif before=666 is not None:` (a random `=666` in a
   condition) and caught it only by running the file. → Every worker task carries checks the server runs; when they
   fail the worker now gets the output and up to two more turns on its own (`auto_fix`, default 2) before review.

7. **A check that always passes.** The G1 check was `python3 -m unittest ... | tail -25`: the exit code was tail's,
   so a failing suite would have shown as passed. → Checks are given without pipes; the server keeps the output tail.

## Measured after the changes (same kind of task: a module of ~250-400 lines with unit tests)

| | G1, Codex's default home | O2, the lean home |
|---|---|---|
| Prompt before the task | ~18,500 tokens | ~2,500 tokens |
| Time to the first edit | ~4.5 min (14k tokens of thinking) | ~1 min |
| Edits | one heredoc with the whole module, then sed | apply_patch, one file per patch, each a diff in Workers |
| Turn | 8.5 min | 2.6 min |
| Bugs found in review | 3 (privacy x2, dates) | 1 (message parts) |

## Open

- **One big shell call for a whole module.** Even with a plan, it wrote a 400-line module in one heredoc call
  (~18k tokens of one request): slow to stream, and any mistake costs the whole call. With apply_patch available
  the instructions can ask for files in parts (skeleton first, then functions).
- **Exploration before writing.** It read neighbouring modules for style before starting, which is good, but each
  read is a full model round (~3-15 s). A task brief can include the interfaces it needs, so it reads less.
- **Context of other workers' runs.** It does not see what earlier workers did in the same repository; a short
  "what changed recently" (git log) in the brief helps.
- **The Agent tab still uses the heavy home.** Phone and PC agent chats go through `~/.codex-local` (shared with the
  old desktop app); move them to the lean home too, with a richer tool set where a person drives.
