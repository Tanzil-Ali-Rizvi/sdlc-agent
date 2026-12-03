# Runbook: agent runs ending in `error`

**Signal:** the "runs ending in error" alert, or red runs in the **Agent run** workflow.

`error` means the agent itself broke (not a guardrail, not a hand-back). The issue is labelled
`agent:needs-human` with the error in a comment, so no work is silently dropped.

1. Open the failing run in Actions. The job summary has the step table; the log has the exception.
2. Common causes:
   - **Model API**: `all models failed`: a provider outage or a changed API. Check the provider status page; the
     model list is `AGENT_LLM_MODELS`. A 401 means the `GROQ_API_KEY` secret is wrong or revoked.
   - **GitHub**: `the app is not installed on owner/repo`: install the App on that repository.
   - **Repository setup**: the target repository's `setup` command in `.agent.yml` fails (a broken dependency on
     their side). The run hands back with `needs_human`, not `error`; if it errors, it is a bug in the agent.
3. If a recent change to the agent caused it: point `stable` back at the previous good commit
   (`git push -f origin <good-sha>:refs/heads/stable`); runs pick it up immediately. Then fix forward on `main`.
4. Retry an issue with a `/agent retry` comment, or relabel it `agent:ready`.
