# Runbook: model quota exhausted

**Signal:** runs ending `deferred`, or "no successful model call" alert.

Free-tier models have a daily token quota per model (200K for each Groq model the agent uses). When every model in
`AGENT_LLM_MODELS` is out of quota, a run stops with `deferred`, the issue goes back to `agent:ready`, and the
reconciler starts it again after the quota resets (00:00 UTC). No action is needed unless it happens daily.

If it happens daily: the backlog is larger than the free tier. Options, in order: add another provider to the model
list (any OpenAI-compatible endpoint), move to a paid tier, or reduce `run_budget_tokens` per run.
