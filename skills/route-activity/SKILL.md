---
name: route-activity
description: Route a bounded coding activity across Codex, Claude, Gemini and Muse using editable subscription priority chains and shared ownership.
---

Use `{{CODEX_ROOT}}/agent-framework/scripts/provider_runner.py` with the installed `routing.json`. Read [FRAMEWORK.md](<{{CODEX_ROOT}}/agent-framework/docs/FRAMEWORK.md>) for contract fields, activity names and command examples.

Check `status --activity ACTIVITY --config ROUTING` locally, then run `dispatch --activity ACTIVITY --workspace WORKSPACE --task-file TASK --config ROUTING`. The dispatcher chooses an ordered profile from `routing.json`. Use `--profile NAME` or `--provider NAME` only for an explicit override. The host primary model stays as selected. Each writing task needs explicit nonoverlapping owned paths. Static roles get enforced read/search capabilities and fresh context. Review uses a stable candidate and Jev diff binding; high/deep review needs `--review-reason`.

The CLI agent selected for orchestration needs a task with `allow_delegation: true`. It calls this same dispatcher for bounded children, waits for their result JSON and checks, then integrates evidence. The orchestrator does not claim the whole workspace. Ordinary workers do not recursively delegate without contract authorization.

Account-wide quota evidence blocks every route on that account. Antigravity (`gemini`) also records Gemini Models and Claude family limits from exact individual-quota diagnostics. Effort variants share a block, and Opus and Sonnet share the Claude pool. Unknown or ambiguous scope stays account-wide, as does manual `quota-set`. Legacy evidence is preserved and direct Claude subscription quota stays separate. The standard Codex `independent_review` chain starts with `agy-opus` medium then `claude-opus` medium. Author-provider diversity, host overlays and custom priorities can change this order. A known terminal failure may advance to the next route only after a writer claim is resolved. A timeout, cancellation or malformed terminal blocks overlapping fallback. Preserve partial edits and report the pending path; never clear it merely to retry. `all_routes_unavailable` means the task remains unfinished.

For exploration, testing, verification and documentation, the default order starts with Helium Medium (`gemini-helium`) followed by Hydrogen Medium. Routine implementation still starts on Hydrogen Medium. Use `--activity implementation --profile gemini-helium-high` to try Helium High directly. It is the last fallback in that chain.

Delegated planning starts with `gemini-neon-high`. Pin `gemini-neon-orchestrator` on a routine, complex or long-horizon implementation activity to have Neon plan and the configured Antigravity executor carry out the work in one session. The CLI manages effort. Helium, Neon, Orchestrator (Neon) and Hydrogen share the Gemini Models quota record. Routing v19 retires Flash and Argon and preserves the order of surviving custom routes. The explicit legacy Gemini implementation command selects Hydrogen Medium.
