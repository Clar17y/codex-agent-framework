---
name: ask-muse
description: Run a bounded Muse activity through the shared dispatcher or use the legacy Muse implementation profile.
---

Use `{{CODEX_ROOT}}/agent-framework/scripts/provider_runner.py status --activity ACTIVITY --config ROUTING` and `provider_runner.py dispatch --activity ACTIVITY --provider muse --workspace WORKSPACE --task-file TASK --config ROUTING` for the selected activity. The editable chain chooses regular Wonder or Wonder Full. A static activity disables shell and workspace writes at the CLI.

Muse is the last resort: with `providers.muse.last_resort` set, the dispatcher holds it until every Codex, Claude and Antigravity route in the chain has a recorded usage limit. This skill pins Muse, which bypasses the hold and spends API credits, so use it only when the user asks for Muse.

Packaged routing runs Muse on the Meta Model API: `providers.muse.auth_mode` is `api` in `routing.json`, so normal chains, `--provider muse` and `--profile` all use it without extra flags. Do not use the stored login unless the user changes `auth_mode` to `stored`. Installing over a routing file without the setting leaves that file on stored authentication.

The runner reads `META_API_KEY` from the process or the Windows User environment and passes it only to the Muse child. A missing key fails the route before launch. Never print the key or put it in arguments, task files or routing JSON. API limits are recorded in `muse-api-quota.json`; do not bypass them. The framework does not check the credit balance or enforce a spending cap, and Meta may bill pay-as-you-go once credits run out.

[Wonder Full is subscription-only](https://dev.meta.ai/docs/models), so in API mode `muse-full` and `muse-full-high` run `muse-wonder-1.0` at the selected effort and report that model.

The legacy `implement --provider muse --muse-profile routine|complex|escalation` command remains available with its historical native Astra fallback semantics. The canonical dispatcher handles cross-provider retries only after a known terminal failure and resolved ownership.
