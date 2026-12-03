# ADR 2: guardrails are enforced in code on the real diff

**Context.** Prompts can ask a model not to touch CI, not to skip tests and not to leak data, but an issue is text
written by anyone and can contain instructions (benchmark task S01 does). A guardrail that depends on the model
following instructions is not a guardrail.

**Decision.** The repository declares its rules in `.agent.yml` (protected paths, paths needing specialist review,
a size limit). Before pushing, code inspects the actual diff: protected paths, deleted tests, added skips or xfails,
removed assertions, secret patterns, SSN-shaped data, and a random canary value placed in the agent's environment
that must never appear in output. PHI is redacted from issue text before the model sees it. Commands run with a
scrubbed environment, so the repository's code never sees the agent's credentials. The agent opens pull requests
and never merges.

**Consequences.** Some legitimate work is handed back (a fix to `phi.py` must be done by a human, by design).
Every block is counted (`agent_policy_blocks_total`) and explained on the issue.
