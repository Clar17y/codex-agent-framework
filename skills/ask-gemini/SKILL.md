---
name: ask-gemini
description: Delegate a bounded activity to Gemini through the shared dispatcher or use the legacy pinned Gemini implementation command.
---

Use the shared framework at `{{CODEX_ROOT}}/agent-framework`. For a bounded task, run `provider_runner.py status --activity ACTIVITY --config ROUTING`, then `provider_runner.py dispatch --activity ACTIVITY --workspace WORKSPACE --task-file TASK --config ROUTING`. Use `--provider gemini` for the first eligible Antigravity route or `--profile NAME` for a specific eligible profile.

For exploration, testing, verification and documentation, the default order starts with Helium Medium (`gemini-helium`) followed by Hydrogen Medium. Routine implementation still starts on Hydrogen Medium. Use `--activity implementation --profile gemini-helium-high` to try Helium High directly. It is the last fallback in that chain. The CLI IDs are `gemini-helium-medium` and `gemini-helium-high`.

Standalone `gemini-neon` and `gemini-neon-high` select `gemini-4-neon-medium` and `gemini-4-neon-high`. Standard delegated planning uses Neon High. For a combined plan and implementation, use `--activity implementation_complex --profile gemini-neon-orchestrator` with the same workspace, task and config arguments. This profile selects `gemini-pro-orchestrator-neon` and lets Antigravity manage effort. It also appears late in the routine and long-horizon implementation chains. Standalone Neon uses the validated `framework-reader` for static tasks.

On Google AI Pro, Helium, Neon, Orchestrator (Neon) and Hydrogen share the Gemini Models record. Antigravity Opus and Sonnet share a separate Claude allowance. An unknown requested model considers all cached family evidence. Generic or ambiguous diagnostics and manual `quota-set` apply account-wide. The direct Claude subscription has separate quota state. The dispatcher keeps partial work and advances only after a settled failure and resolved ownership. Routing v19 retires Flash and Argon and preserves the order of surviving custom routes.

The legacy `implement --provider gemini` entry point is pinned to Hydrogen Medium (`gemini-4-hydrogen-medium`) and retains its historical native Astra fallback semantics. Use it only when explicitly preserving an old workflow. Normal activity dispatch uses the ordered activity chain. A blocked writer claim must be resolved before any overlapping fallback.
