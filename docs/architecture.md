# Architecture

```mermaid
flowchart LR
    subgraph GitHub
        I[Issue labelled agent:ready<br/>or review / comment] -->|webhook| GW
        R[(Runner repo<br/>sdlc-agent)]
        T[(Target repo<br/>prior-auth-service)]
        PR[Pull request<br/>by the agent's App]
    end
    subgraph Vercel
        GW[Gateway<br/>verify · route · dispatch]
    end
    GW -->|repository_dispatch| R
    R -->|Actions job, fresh VM,<br/>code at branch 'stable'| RUN
    subgraph RUN[Agent run]
        P[plan] --> S[setup sandbox] --> E[edit] --> V[verify:<br/>checks + fail-to-pass] --> RV[self-review] --> POL[policy on the diff]
        V -. repair .-> E
        RV -. repair .-> E
    end
    RUN -->|clone, push branch,<br/>open PR, labels, comments| T
    T --> PR
    RUN -->|chat completions| LLM[(OpenAI-compatible<br/>models: Groq)]
    GW & RUN -->|OTLP: traces, metrics, logs| GC[(Grafana Cloud)]
    CRON[Scheduled workflows:<br/>reconcile · uptime · benchmark] --> R
```

## Components

| Component | Where | Code |
|---|---|---|
| Gateway | Vercel serverless function | [`gateway.py`](../src/sdlc_agent/gateway.py), [`routing.py`](../src/sdlc_agent/routing.py) |
| Agent run | GitHub Actions job per issue | [`agent.yml`](../.github/workflows/agent.yml), [`cli.py`](../src/sdlc_agent/cli.py), [`worker.py`](../src/sdlc_agent/worker.py) |
| Pipeline | inside a run | [`pipeline.py`](../src/sdlc_agent/pipeline.py), [`checks.py`](../src/sdlc_agent/checks.py), [`edits.py`](../src/sdlc_agent/edits.py) |
| Guardrails | inside a run | [`policy.py`](../src/sdlc_agent/policy.py), [`phi.py`](../src/sdlc_agent/phi.py), [`workspace.py`](../src/sdlc_agent/workspace.py) |
| Model client | inside a run | [`llm.py`](../src/sdlc_agent/llm.py) |
| Reconciler | scheduled Actions job | [`reconcile.yml`](../.github/workflows/reconcile.yml) |
| Uptime probe and incident log | scheduled Actions job | [`uptime.yml`](../.github/workflows/uptime.yml), [`scripts/uptime.py`](../scripts/uptime.py) |
| Delivery | Actions | [`ci.yml`](../.github/workflows/ci.yml) → [`deploy.yml`](../.github/workflows/deploy.yml) |
| Benchmark | nightly Actions job | [`bench.yml`](../.github/workflows/bench.yml), [`bench.py`](../src/sdlc_agent/bench.py), [`bench/tasks.yaml`](../bench/tasks.yaml) |
| Self-hosted alternative | one container | [`service.py`](../src/sdlc_agent/service.py), [`Dockerfile`](../Dockerfile) |

## State

There is no database in the production path. The state of each issue is its `agent:*` label; the history of runs is
the Actions run log (with a job summary per run) and the traces in Grafana; incidents are issues labelled `incident`.

## Security model

- **Identity:** a GitHub App with only contents, issues and pull-request write, and actions read, installed on chosen
  repositories. Installation tokens last an hour. Commits are signed off as the App's bot user.
- **Who can start work:** a label (needs triage access) or a comment from an owner, member or collaborator.
- **Untrusted input:** issue text is data; PHI is redacted before the model sees it; the repository's code runs with
  a scrubbed environment and resource limits on a throwaway VM.
- **Output checks:** the diff is inspected for protected paths, weakened tests, secrets and a canary before anything
  is pushed. The agent never merges and never pushes to the default branch.
