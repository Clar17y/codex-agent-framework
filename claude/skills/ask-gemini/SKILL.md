---
name: ask-gemini
description: Run a bounded Antigravity activity with standalone Gemini profiles or the Neon planner and its configured executor.
---

Use the installed framework at `{{CLAUDE_ROOT}}/agent-framework`.

1. Write or reuse a task contract in the workspace's `.llm-output/` (template: `{{CLAUDE_ROOT}}/agent-framework/task-template.json`) with objective, acceptance criteria, explicit owned paths for writers, validation commands and Jev evidence.
2. Check routes: `python "{{CLAUDE_ROOT}}/agent-framework/scripts/provider_runner.py" status --activity ACTIVITY --config "{{CLAUDE_ROOT}}/agent-framework/routing.json"`
3. Dispatch with Gemini pinned, as a background Bash command, and wait for its completion notification:
   `python "{{CLAUDE_ROOT}}/agent-framework/scripts/provider_runner.py" dispatch --activity ACTIVITY --provider gemini --workspace "WORKSPACE" --task-file "WORKSPACE/.llm-output/TASK.json" --config "{{CLAUDE_ROOT}}/agent-framework/routing.json"`
   Omit `--provider` to let the activity chain choose, which already starts with Gemini for routine work. `--profile gemini-hydrogen-high` pins Hydrogen high effort where that activity's chain contains it (complex, long-horizon, review, planning and test-design chains by default). A pinned profile must appear in that activity's chain in `routing.json`; otherwise the dispatcher rejects it, so check `status --activity` first or edit the chain.

For exploration, testing, verification and documentation, the default order starts with Helium Medium (`gemini-helium`) followed by Hydrogen Medium. Routine implementation still starts on Hydrogen Medium. Use `--activity implementation --profile gemini-helium-high` to try Helium High directly. It is the last fallback in that chain. The CLI IDs are `gemini-helium-medium` and `gemini-helium-high`.

Standard planning starts with `gemini-neon-high`. To combine planning and execution in one session, pin `gemini-neon-orchestrator` on `implementation`, `implementation_complex`, or `implementation_long_horizon`. The dispatcher selects `gemini-pro-orchestrator-neon` and lets Antigravity manage effort. Standalone Neon Medium and High use the profiles `gemini-neon` and `gemini-neon-high`. Routing v19 retires Flash and Argon and preserves the order of surviving custom routes. The explicit legacy `implement --provider gemini` command selects Hydrogen Medium.

Static activities require the installed `framework-reader` Antigravity agent (`~/.gemini/config/agents/framework-reader.md`), which the dispatcher validates before launch; `--mode plan` alone is not a read-only boundary. Sign in to `agy` with the Google AI subscription account. A confirmed account limit blocks every Gemini profile until reset or probe. Exact individual limits apply to the affected family across efforts. Helium, Neon, Orchestrator (Neon) and Hydrogen share the Gemini Models record. Opus and Sonnet share the Claude record. Generic and unknown limits remain account-wide. A settled Helium model error can advance to Hydrogen after the writer releases its files. Timeout, cancellation or a missing terminal result blocks fallback. Keep the task contract, ownership, Jev evidence, quota cache and pending state intact; a blocked writer claim must be resolved before any overlapping fallback.
