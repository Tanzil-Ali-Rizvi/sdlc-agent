"""The webhook gateway: a stateless service on Vercel (serverless Python).

It does the fast, always-on part: verify the GitHub signature, decide whether the event is work, and start a run.
Runs execute elsewhere, each on a fresh GitHub Actions runner in the runner repository (repository_dispatch ->
.github/workflows/agent.yml). A run gets a clean VM, its own short-lived credentials and a log; nothing persists
between runs except what is in GitHub.

    POST /webhook     verify, route, dispatch; 202 in well under a second
    GET  /health      liveness
    GET  /ready       configuration present and the GitHub App can authenticate (checked against GitHub)
    GET  /runs        recent agent runs (from the Actions API)
    GET  /            status page

Duplicate deliveries are harmless: a run takes the issue's state from its labels, and runs for the same issue are
serialised by a concurrency group in the workflow.
"""

from __future__ import annotations

import html
import json
import logging
import os
import time
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from opentelemetry import metrics, trace

from . import __version__
from . import telemetry as tm
from .config import Settings
from .github import GitHubApp
from .routing import route, verify_signature

log = logging.getLogger("sdlc_agent.gateway")
settings = Settings()
EXPORTING = tm.setup(os.environ.get("VERCEL_ENV", settings.environment), os.environ.get("VERCEL_GIT_COMMIT_SHA",
                                                                                         __version__)[:7])  # fmt: skip
_app: GitHubApp | None = None
_ready_cache: tuple[float, dict[str, Any]] | None = None
_runs_cache: tuple[float, list[dict[str, Any]]] | None = None


def github() -> GitHubApp | None:
    global _app
    if _app is None and settings.github_app_id and settings.github_private_key:
        _app = GitHubApp(settings.github_app_id, settings.github_private_key.replace("\\n", "\n"))
    return _app


def flush() -> None:
    """Serverless functions freeze after the response: push telemetry out before returning."""
    if not EXPORTING:
        return
    for provider in (trace.get_tracer_provider(), metrics.get_meter_provider()):
        force = getattr(provider, "force_flush", None)
        if force:
            force(5000)


app = FastAPI(title="SDLC agent gateway", version=__version__)


@app.post("/webhook", status_code=202)
async def webhook(request: Request, x_github_event: str = Header(""), x_github_delivery: str = Header(""),
                  x_hub_signature_256: str | None = Header(None)) -> dict[str, Any]:  # fmt: skip
    body = await request.body()
    try:
        with tm.tracer.start_as_current_span("webhook") as span:
            span.set_attributes({"github.event": x_github_event, "github.delivery": x_github_delivery})
            if not verify_signature(settings.github_webhook_secret, body, x_hub_signature_256):
                tm.webhooks.add(1, {"event": x_github_event or "unknown", "result": "bad_signature"})
                raise HTTPException(status_code=401, detail="invalid signature")
            payload = json.loads(body or b"{}")
            work = route(x_github_event, payload, settings)
            if work is None:
                tm.webhooks.add(1, {"event": x_github_event, "result": "ignored"})
                return {"dispatched": False}
            kind, number, extra = work
            repo = payload["repository"]["full_name"]
            gh = github()
            if gh is None:
                tm.webhooks.add(1, {"event": x_github_event, "result": "not_configured"})
                raise HTTPException(status_code=503, detail="gateway is not configured")
            job = {"kind": kind, "repo": repo, "number": number, "payload": extra, "delivery": x_github_delivery}
            gh.repo(settings.runner_repo).dispatch("agent-job", job)
            tm.webhooks.add(1, {"event": x_github_event, "result": "dispatched"})
            tm.log(log, "dispatched", event=x_github_event, repo=repo, number=number, kind=kind,
                   delivery=x_github_delivery)  # fmt: skip
            return {"dispatched": True, "kind": kind, "repo": repo, "number": number}
    finally:
        flush()


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "version": __version__, "commit": os.environ.get("VERCEL_GIT_COMMIT_SHA", "")[:7]}


@app.get("/ready")
def ready() -> dict[str, Any]:
    """Configured, and able to get a GitHub token for the runner repository (cached for a minute)."""
    global _ready_cache
    if _ready_cache and time.time() - _ready_cache[0] < 60:
        body = _ready_cache[1]
    else:
        checks: dict[str, Any] = {
            "webhook_secret": bool(settings.github_webhook_secret),
            "github_app": bool(settings.github_app_id and settings.github_private_key),
            "allowed_repos": sorted(settings.repos()),
        }
        gh = github()
        try:
            if gh is None:
                raise RuntimeError("no GitHub App credentials")
            gh.token(settings.runner_repo)
            checks["github_auth"] = True
        except Exception as e:  # noqa: BLE001
            checks["github_auth"] = False
            checks["error"] = str(e)[:200]
        ok = checks["webhook_secret"] and checks["github_auth"] and bool(checks["allowed_repos"])
        body = {"ready": ok, "checks": checks, "version": __version__}
        _ready_cache = (time.time(), body)
    if not body["ready"]:
        raise HTTPException(status_code=503, detail=body)
    return body


@app.get("/runs")
def runs() -> list[dict[str, Any]]:
    global _runs_cache
    if _runs_cache and time.time() - _runs_cache[0] < 30:
        return _runs_cache[1]
    gh = github()
    if gh is None:
        return []
    raw = gh.repo(settings.runner_repo).workflow_runs(settings.runner_workflow)
    items = [{"id": r["id"], "title": r.get("display_title", ""), "status": r["status"],
              "conclusion": r.get("conclusion"), "started": r.get("run_started_at"), "updated": r.get("updated_at"),
              "url": r["html_url"]} for r in raw]  # fmt: skip
    _runs_cache = (time.time(), items)
    return items


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    try:
        recent = runs()
    except Exception:  # noqa: BLE001
        recent = []
    rows = "".join(
        f"<tr><td><a href='{html.escape(r['url'])}'>{html.escape(r['title'])}</a></td>"
        f"<td>{html.escape(str(r['conclusion'] or r['status']))}</td>"
        f"<td>{html.escape(str(r['started'] or ''))}</td></tr>"
        for r in recent
    )
    return (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>SDLC agent</title>"
        "<style>body{font:14px system-ui;margin:2em;max-width:60em}td,th{padding:4px 10px;border-bottom:1px solid #ddd;"
        "text-align:left}</style><h1>SDLC agent</h1><p>Turns GitHub issues labelled <code>agent:ready</code> into "
        "verified pull requests. Gateway v" + __version__ + " · <a href=/ready>readiness</a> · "
        "<a href='https://github.com/" + settings.runner_repo + "'>code</a></p><h2>Recent runs</h2>"
        "<table><tr><th>run</th><th>result</th><th>started (UTC)</th></tr>" + rows + "</table>"
    )
