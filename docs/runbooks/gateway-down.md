# Runbook: gateway not ready

**Signal:** the Grafana synthetic check `sdlc-agent-gateway-ready` failing on 2 of 3 probes, an `incident` issue
opened by the GitHub probe, or webhook deliveries failing in the GitHub App's "Advanced" tab.

**Impact:** new labels and review comments do not start runs. Nothing is lost: the reconciler (every 30 min)
dispatches every issue labelled `agent:ready`, and GitHub keeps failed deliveries for redelivery.

1. Open `https://sdlc-agent-gateway.vercel.app/ready`. The JSON says which check fails:
   - `github_auth: false` with "not installed": the GitHub App was uninstalled from the runner repository. Reinstall.
   - `github_auth: false` with a 401: the private key was rotated or revoked. Generate a new key in the App settings,
     update the `AGENT_GITHUB_PRIVATE_KEY` secret, run **Deploy gateway** manually.
   - `webhook_secret: false`: the secret is missing from the deployment; same fix with `AGENT_GITHUB_WEBHOOK_SECRET`.
2. `/health` fails too (5xx or timeout): check the Vercel deployment's function logs. If the last deploy caused
   it, roll back: `vercel rollback` (or **Instant Rollback** in the Vercel dashboard), then fix forward.
3. Vercel itself is down (vercel-status.com): wait; the reconciler covers the gap.
4. After recovery, redeliver failed webhooks from the App's "Advanced" tab if they matter (the reconciler will
   have picked up labels already).
5. The probe closes the incident issue itself. Add the cause and follow-ups to it; write a postmortem in
   `docs/incidents/` if a run was delayed by more than an hour.
