# Benchmark

`tasks.yaml`: 18 issues on a pinned copy of prior-auth-service (`tests/fixtures/`), scored by hidden tests the agent
never sees. Run: `python -m sdlc_agent.bench run` (needs `AGENT_LLM_API_KEY`); validate: `python -m sdlc_agent.bench
validate --host-packages`. Results: `results/scoreboard.json` (latest result per task for the current agent version)
and one JSON file per run.

## Changes to tasks after first results

Changing a task after seeing the agent's answer can tune the benchmark to the agent, so every such change is listed.

- **B03** (2026-12-03): the hidden test asserted that parsed diagnosis codes are stored upper-case, which the issue
  text never asks for. The agent made matching case-insensitive instead, which resolves the issue as written. The
  over-specified assertion was replaced with behaviour checks (a lower-case code meets two other policies).
