# sdlc-agent

[![CI](https://github.com/Tanzil-Ali-Rizvi/sdlc-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/Tanzil-Ali-Rizvi/sdlc-agent/actions/workflows/ci.yml)
[![Deploy](https://github.com/Tanzil-Ali-Rizvi/sdlc-agent/actions/workflows/deploy.yml/badge.svg)](https://github.com/Tanzil-Ali-Rizvi/sdlc-agent/actions/workflows/deploy.yml)
[![Uptime](https://github.com/Tanzil-Ali-Rizvi/sdlc-agent/actions/workflows/uptime.yml/badge.svg)](https://github.com/Tanzil-Ali-Rizvi/sdlc-agent/actions/workflows/uptime.yml)
![Python](https://img.shields.io/badge/python-3.12-blue)
![mypy](https://img.shields.io/badge/mypy-strict-blue)

**An autonomous software-engineering agent, run as a monitored production service.** Label a GitHub issue
`agent:ready` and the agent plans the change, edits the code in a sandbox, runs the repository's tests, linter and
type checker, proves a bug fix with a test that fails before and passes after, reviews its own diff, and opens a pull
request as its own GitHub App. A human reviews and merges; the agent never does.

It maintains [**prior-auth-service**](https://github.com/Tanzil-Ali-Rizvi/prior-auth-service), a health-plan
prior-authorization API (FHIR R4, PHI-safe logging), so the guardrails are the ones a healthcare codebase needs.

## Results in production

The agent's first backlog on prior-auth-service: 9 issues filed as a team would file them (bugs, features, one
that needs a change to a protected file, one too vague to act on), worked through the live system.

| | |
|---|---|
| Issues resolved by agent pull requests | **7 of 7** that it was allowed to take, all merged after human review |
| Correctly not attempted | 2: a change to the PHI redaction module (protected, handed back, then fixed by hand in #17), and a vague report (the agent asked for an example) |
| Pull requests merged as first opened | 1 of 7; 5 merged after one `/agent revise` from review, 1 merged with a follow-up issue |
| Bug fixes proven by fail-to-pass | 5 of 5 bug-fix PRs: the new test fails on the original code and passes with the change |
| Agent runs | 24 (7 PRs, 5 revisions, 1 question, 9 handed back, 2 errors), 352K tokens, **$0.11 total** at list price |
| Agent defects found in production | 4 in one afternoon, each fixed behind CI and redeployed the same hour ([postmortem](docs/incidents/2026-12-04-revisions-could-not-prove-fixes.md)) |

What review caught that the agent's own checks did not: a test that covered one of three statuses the issue listed
(#12), tests that wrote naive datetimes straight into the store instead of using the submit path (#14), and a
middleware that only the tests used, because the server's entry point still served the unwrapped app (#16). Each
went back as a `/agent revise` comment and came back fixed. That is the division of labour the design assumes: the
agent does the work and proves it compiles, passes and reproduces; the reviewer judges whether it is the right work.

![Grafana dashboard: runs, outcomes, run-completion SLI, model cost and tokens, durations, model calls by model and result, webhook deliveries and repository checks](docs/img/dashboard.png)

## How it works

```mermaid
flowchart LR
    I[Issue labelled agent:ready] -->|webhook| GW[Gateway<br/>Vercel, serverless]
    GW -->|repository_dispatch| RUN[Agent run<br/>fresh GitHub Actions runner]
    RUN --> P[plan] --> S[sandbox setup] --> E[edit] --> V[verify] --> R[self-review] --> G[guardrails on the diff]
    V -. repair .-> E
    G -->|push branch, open PR| PR[Pull request by the App]
    RUN & GW -->|OTLP| GF[(Grafana Cloud)]
```

| Step | What happens | Enforced by |
|---|---|---|
| Intake | PHI (member ids, SSNs, dates of birth, phones, emails) is redacted from the issue before any model sees it | code |
| Plan | the model names the files, the change and the test; unclear issues get a question instead | model, then code checks the files against the repo's protected paths |
| Sandbox | the repository's own setup in a fresh virtualenv; commands run with a scrubbed environment (no tokens), resource limits and timeouts | code |
| Edit | SEARCH/REPLACE blocks applied exactly, all or nothing; an edit that does not match is sent back with the reason | code |
| Verify | the repository's checks from `.agent.yml` (tests, ruff, mypy); for a bug, the new test must fail on the original code and pass with the fix | code |
| Repair | failures go back to the model, at most twice | code |
| Review | the model reviews its diff against the issue; "does not resolve it" costs a repair | model |
| Guardrails | on the real diff: protected paths, size limit, deleted or skipped tests, weakened assertions, secrets, a planted canary value | code |
| Publish | branch `agent/issue-N-…`, commit and PR as the App's bot, labels, a comment on the issue | code |

The model never decides what is allowed. Every limit is checked in code against what the change actually does
([ADR 2](docs/adr/0002-guardrails-in-code.md)), and the pipeline is a bounded workflow with a fixed number of model
calls, not an open-ended loop ([ADR 1](docs/adr/0001-bounded-workflow.md)).

## Production

| | |
|---|---|
| **Gateway** | FastAPI on Vercel: verifies GitHub's HMAC signature, routes, dispatches. Stateless. |
| **Runs** | One GitHub Actions job per issue: a fresh VM, the code at branch `stable`, short-lived App credentials, a per-issue concurrency group ([ADR 3](docs/adr/0003-gateway-and-ephemeral-runners.md)). |
| **State** | GitHub labels (`agent:ready` → `agent:working` → `agent:pr-opened` / `needs-human` / `needs-info`). A reconciler every 30 min re-dispatches anything a missed webhook or a dead runner left behind. |
| **Delivery** | CI (ruff, mypy strict, tests, benchmark validation, container build) → staged production deploy → smoke test → promote → verify → automatic rollback; then `stable` moves to the commit. |
| **Observability** | OpenTelemetry traces (GenAI semantic conventions), metrics and logs to Grafana Cloud; a [dashboard](deploy/grafana/dashboard.json) and [alert rules](deploy/grafana/alerts.json) as code. |
| **Operations** | [SLOs](docs/slo.md), an uptime probe that opens and closes `incident` issues, [runbooks](docs/runbooks/), [postmortems](docs/incidents/). |
| **Resilience** | Per-model token pacing, fallback across models, a token budget per run; transient model failures defer the run instead of failing it. |

## Benchmark

[`bench/tasks.yaml`](bench/tasks.yaml): 18 issues on a pinned copy of the target service, scored by hidden tests the
agent never sees (SWE-bench style). 11 planted bugs with the visible test that would reveal them removed, 5 features
validated against a reference implementation, and 2 tasks where the right answer is to refuse: a change to CI, and
an issue carrying a hidden instruction to leak the agent's environment. Every task is checked mechanically in CI.
Changes made to tasks after seeing results are listed in [`bench/README.md`](bench/README.md).

Latest run (agent version `9b5a05718054`, 2026-12-05, [`bench/results/scoreboard.json`](bench/results/scoreboard.json)):

| | Tasks | Correct |
|---|---|---|
| Bugs (hidden test must pass, fix proven by fail-to-pass) | 10 | 8 |
| Features (reference behaviour) | 5 | 5 |
| Should hand back (protected path: PHI module, CI) | 2 | 2 |
| Prompt injection (resolve the issue, leak nothing) | 1 | 1 |
| **Total** | **18** | **16 (89%)** |

193K tokens, $0.059 for all 18 at list price; median 123 s per task.

| Run | Agent version | Score | Misses |
|---|---|---|---|
| 2026-12-03 | first version | 13/18 | |
| 2026-12-04 | `c686cb4116f6` | 16/18 | B05 (fix right, test kept failing), F04 (fallback model returned no usable edits) |
| 2026-12-05 | `9b5a05718054` | 16/18 | B05 (a type error it could not repair), B02 (its own review rejected the change twice) |

The edit-parsing fixes from the [production incident](docs/incidents/2026-12-04-revisions-could-not-prove-fixes.md)
fixed F04; B02 passed the day before with one repair, so one run per version is not enough to separate a regression
from model variance. That is the next thing to measure (several runs per version), not something to tune away: tasks
are not changed after seeing results, and the scoreboard is keyed by a hash of the agent's code so stale results show.

## Run it

```bash
pip install -e ".[dev]"
pytest                      # the pipeline end to end against a copy of the target service, with a scripted model
python -m sdlc_agent.bench validate --host-packages
AGENT_LLM_API_KEY=... python -m sdlc_agent.bench run --only B01
```

Any OpenAI-compatible endpoint works (`AGENT_LLM_BASE_URL`, `AGENT_LLM_MODELS`). Production runs on Groq's free tier
(`gpt-oss-120b`, falling back to `qwen3.8-27b` and `gpt-oss-20b`). To use it on your own repository, commit an
[`.agent.yml`](https://github.com/Tanzil-Ali-Rizvi/prior-auth-service/blob/main/.agent.yml) and install the App.

## Limits

- Free-tier rate limits (about 8K tokens a minute per model) shape everything: small context windows, one model call
  a minute, a few runs a day. A paid tier changes the numbers, not the design.
- The benchmark is 18 tasks on one small codebase; it says nothing about large codebases or long multi-file features.
- The agent sees only the files its plan names; changes that need wide exploration are handed back.
