# Grafana

`dashboard.json` is the production dashboard (Grafana Cloud, data from the OpenTelemetry export of the gateway and
every agent run). Import it with **Dashboards → New → Import**, or the HTTP API (`POST /api/dashboards/db`).

The runner processes are short-lived (one GitHub Actions job per run) and the gateway is serverless, so each process
exports its counters only once or twice before it exits. `rate()` and `increase()` need at least two samples per
series and return nothing for most of them. Every query therefore sums each process's final value over the time
range: `sum(max_over_time(metric[$__range]))`. Each process is its own series (`service.instance.id`), so nothing is
double counted.

`alerts.json` holds the alert rules (folder `sdlc-agent`, group interval 5 minutes), created with the alerting
provisioning API (`POST /api/v1/provisioning/alert-rules`). Each rule links to its runbook in `docs/runbooks/`.
