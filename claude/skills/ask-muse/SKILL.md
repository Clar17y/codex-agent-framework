---
name: ask-muse
description: Run a bounded coding activity on Muse (Wonder, through the Meta Model API) through the shared dispatcher. Use only when the user asks for Muse; normal routing keeps it as a last resort.
---

Use the installed framework at `{{CLAUDE_ROOT}}/agent-framework`.

1. Write or reuse a task contract in the workspace's `.llm-output/` (template: `{{CLAUDE_ROOT}}/agent-framework/task-template.json`).
2. Check routes: `python "{{CLAUDE_ROOT}}/agent-framework/scripts/provider_runner.py" status --activity ACTIVITY --config "{{CLAUDE_ROOT}}/agent-framework/routing.json"`
3. Dispatch with Muse pinned, as a background Bash command, and wait for its completion notification:
   `python "{{CLAUDE_ROOT}}/agent-framework/scripts/provider_runner.py" dispatch --activity ACTIVITY --provider muse --workspace "WORKSPACE" --task-file "WORKSPACE/.llm-output/TASK.json" --config "{{CLAUDE_ROOT}}/agent-framework/routing.json"`
   Use `--profile muse-wonder`, `muse-full` or `muse-full-high` to pin a model and effort. A pinned profile must appear in that activity's chain in `routing.json`; otherwise the dispatcher rejects it, so check `status --activity` first or edit the chain. By default `muse-full-high` is only in `security_review` and `deep_review`.

Muse is the last resort: with `providers.muse.last_resort` set, the dispatcher holds it until every Codex, Claude and Antigravity route in the chain has a recorded usage limit. This skill pins Muse, which bypasses the hold and spends API credits, so use it only when the user asks for Muse.

Packaged routing runs Muse on the Meta Model API: `providers.muse.auth_mode` is `api` in `routing.json`, so normal chains, `--provider muse` and `--profile` all use it without extra flags. Do not use the stored login unless the user changes `auth_mode` to `stored`. Installing over a routing file without the setting leaves that file on stored authentication.

The runner reads `META_API_KEY` from the process or the Windows User environment and passes it only to the Muse child. A missing key fails the route before launch. Never print the key or put it in arguments, task files or routing JSON. API limits are recorded in `muse-api-quota.json`; do not bypass them. The framework does not check the credit balance or enforce a spending cap, and Meta may bill pay-as-you-go once credits run out.

[Wonder Full is subscription-only](https://dev.meta.ai/docs/models), so in API mode `muse-full` and `muse-full-high` run `muse-wonder-1.0` at the selected effort and report that model.

Static activities disable shell, workspace writes and web tools at the CLI. Cross-provider retries happen only after a known terminal failure and resolved ownership.
