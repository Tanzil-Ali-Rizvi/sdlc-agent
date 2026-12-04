# Service level objectives

Measured from the telemetry the gateway and the runners export to Grafana Cloud (OpenTelemetry), over 28 days.

| SLI | Objective | Measured as | Why this number |
|---|---|---|---|
| Gateway availability | 99.5% | Grafana Synthetic Monitoring: `/ready` from 3 regions (N. Virginia, Mumbai, Frankfurt) every 5 min, plus webhook responses that are not 5xx | Missed webhooks are recovered by the reconciler within 30 min, so a short outage delays work but loses none |
| Run completion | 95% of runs end in a defined outcome (`pr_opened`, `revised`, `needs_human`, `needs_info`) | `agent_runs_total` by status; `error` is the failure | An `error` is the agent's own fault; handing back to a human is a correct outcome, not a failure |
| Time to pull request | 90% of `pr_opened` runs within 30 min of the label | `agent_run_duration_seconds` + queue time from the run log | Free-tier model rate limits pace a run to about one model call a minute |
| Pull-request acceptance | tracked, no objective yet | merged ÷ opened agent PRs | Quality, not reliability: reviewed weekly |

**Error budget policy.** If run completion falls below 95% over 7 days, changes to prompts and models stop until the
benchmark (`bench.yml`) and the failing runs have been looked at. If gateway availability falls below objective,
the next deploy must include the fix or a documented cause.

**Alerts** (Grafana alert rules, evaluated every 5 minutes, [`deploy/grafana/alerts.json`](../deploy/grafana/alerts.json)):
- runs ending in `error`: 3 or more in an hour (page)
- more than half of model calls failing over 6 hours: quota, rate limits or a provider outage (ticket)
- webhook deliveries failing signature checks: 3 or more in an hour (ticket)
- a guardrail blocked a run (info: a human should look at what the agent tried to do)
- gateway down: the synthetic check fails on 2 of 3 probes (Grafana Synthetic Monitoring, alerting built in)
- the GitHub Actions probe (`uptime.yml`) also opens an `incident` issue in this repository when `/ready` fails, and
  closes it on recovery. GitHub runs scheduled workflows on a best-effort basis (we saw one run in ten hours), so
  it is the incident log, not the monitor.
