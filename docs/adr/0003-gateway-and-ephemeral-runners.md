# ADR 3: a serverless gateway, with each run on an ephemeral runner

**Context.** The first design was one long-running container (FastAPI webhook receiver, SQLite queue, worker thread),
which is still in the repository (`service.py`, `Dockerfile`). Free container hosting with a public URL went away
(Hugging Face Spaces now requires a paid plan for Docker), and a shared container also runs every repository's
untrusted code in one place.

**Decision.** Split by what each part needs. The gateway needs to be always on and fast but does almost nothing:
it runs as a serverless function on Vercel, verifies the signature, routes, and sends a `repository_dispatch`.
Each run executes as a GitHub Actions job: a fresh VM, the code at the `stable` branch, short-lived credentials, a
log, and a per-issue concurrency group. GitHub labels hold the state, and a scheduled reconciler re-dispatches anything
a missed webhook or a dead runner left behind.

**Consequences.** No server to patch, no queue to lose, and strong isolation between runs. A run starts in about
30 seconds rather than instantly, which is irrelevant next to model rate limits. The container mode remains for
self-hosting inside a company network.
