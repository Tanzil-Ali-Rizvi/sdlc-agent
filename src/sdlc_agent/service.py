"""The production service.

    POST /webhook     GitHub App webhook (HMAC-SHA256 verified, idempotent by delivery id); answers in milliseconds
                      and queues the work
    GET  /health      liveness: the process is up
    GET  /ready       readiness: configuration present, worker alive, queue depth
    GET  /runs        recent runs (JSON);  GET /runs/{id}  one run with its steps
    GET  /            a status page

One worker thread drains the queue, one run at a time (the model rate limits make parallel runs pointless). It
has its own event loop, so a long test run never blocks the webhook endpoint.
A reconciler re-queues issues labelled agent:ready that have no job (missed webhooks, a lost database) and issues
stuck in agent:working after a restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse

from . import __version__
from . import telemetry as tm
from .config import Settings
from .github import GitHubApp
from .policy import CANARY_ENV
from .store import Store
from .worker import Worker

log = logging.getLogger("sdlc_agent.service")
TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
RECONCILE_EVERY_S = 600


class State:
    settings: Settings
    store: Store
    worker: Worker | None = None
    app: GitHubApp | None = None
    last_tick: float = 0.0
    started: float = time.time()
    current: dict[str, Any] | None = None


state = State()


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    if not secret or not signature or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def route(event: str, p: dict[str, Any], settings: Settings) -> tuple[str, int, dict[str, Any]] | None:
    """Decide whether a webhook event is work for the agent. Returns (kind, number, payload) or None."""
    repo = (p.get("repository") or {}).get("full_name", "").lower()
    if repo not in settings.repos():
        return None
    if event == "issues" and p.get("action") == "labeled" and p.get("label", {}).get("name") == settings.trigger_label:
        return ("issue", p["issue"]["number"], {})
    if event == "issue_comment" and p.get("action") == "created":
        c = p["comment"]
        if c.get("author_association") not in TRUSTED or c.get("user", {}).get("type") == "Bot":
            return None
        text = c.get("body", "").strip()
        if "pull_request" in p["issue"] and text.startswith("/agent revise"):
            return ("revise", p["issue"]["number"], {"feedback": text.removeprefix("/agent revise").strip()})
        if "pull_request" not in p["issue"] and text.startswith("/agent retry"):
            return ("issue", p["issue"]["number"], {})
    if event == "pull_request_review" and p.get("action") == "submitted":
        review, pr = p["review"], p["pull_request"]
        if (review.get("state") == "changes_requested" and pr["head"]["ref"].startswith("agent/")
                and review.get("author_association") in TRUSTED):  # fmt: skip
            return ("revise", pr["number"], {"feedback": review.get("body") or "", "review_id": review["id"]})
    return None


async def worker_loop() -> None:
    last_reconcile = 0.0
    while True:
        state.last_tick = time.time()
        try:
            if state.worker and time.time() - last_reconcile > RECONCILE_EVERY_S:
                await asyncio.to_thread(reconcile)
                last_reconcile = time.time()
            job = state.store.next() if state.worker else None
            if job is None:
                await asyncio.sleep(5)
                continue
            assert state.worker is not None
            if job.kind == "revise" and job.payload.get("review_id") and state.app:
                comments = state.app.repo(job.repo).review_comments(job.number, job.payload["review_id"])
                job.payload["feedback"] = (job.payload.get("feedback", "") + "\n" + "\n".join(comments)).strip()
            state.current = {"job": job.id, "repo": job.repo, "number": job.number, "since": time.time()}
            tm.log(log, "job started", job=job.id, repo=job.repo, number=job.number, kind=job.kind)
            try:
                result = await state.worker.handle(job)
            except Exception as e:  # noqa: BLE001
                log.exception("job failed")
                result = {"status": "error", "reason": f"{type(e).__name__}: {str(e)[:300]}"}
            if result.pop("defer", False):
                state.store.defer(job, 3600, result.get("reason", ""))
            else:
                state.store.finish(job, result["status"], result)
            tm.log(log, "job finished", job=job.id, status=result["status"], duration_s=result.get("duration_s"))
        except Exception:  # noqa: BLE001 - the loop must survive anything
            log.exception("worker loop error")
            await asyncio.sleep(10)
        finally:
            state.current = None


def reconcile() -> None:
    """Labels are the source of truth: queue ready issues, rescue ones stuck in 'working'."""
    assert state.app is not None
    for name in state.settings.repos():
        try:
            repo = state.app.repo(name)
            for issue in repo.issues_with_label(state.settings.trigger_label) + repo.issues_with_label("agent:working"):
                if state.store.enqueue("issue", name, issue["number"]):
                    tm.log(log, "reconciler queued issue", repo=name, number=issue["number"])
        except Exception:  # noqa: BLE001
            log.exception("reconcile failed for %s", name)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    state.settings = Settings()
    tm.setup(state.settings.environment, __version__)
    os.environ.setdefault(CANARY_ENV, secrets.token_hex(12))
    state.store = Store(os.path.join(state.settings.data_dir, "agent.db"))
    recovered = state.store.recover()
    s = state.settings
    if s.github_app_id and s.github_private_key and s.llm_api_key:
        state.app = GitHubApp(s.github_app_id, s.github_private_key.replace("\\n", "\n"))
        public = os.environ.get("PUBLIC_URL", "")
        if not public and os.environ.get("SPACE_HOST"):
            public = f"https://{os.environ['SPACE_HOST']}"
        state.worker = Worker(s, state.app, public)
        for name in s.repos():
            with contextlib.suppress(Exception):
                state.app.repo(name).ensure_labels()
    tm.log(log, "service started", version=__version__, environment=s.environment, recovered=recovered,
           configured=state.worker is not None, repos=",".join(sorted(s.repos())))  # fmt: skip
    threading.Thread(target=lambda: asyncio.run(worker_loop()), name="worker", daemon=True).start()
    yield


app = FastAPI(title="SDLC agent", version=__version__, lifespan=lifespan)


@app.post("/webhook", status_code=202)
async def webhook(request: Request, x_github_event: str = Header(""), x_github_delivery: str = Header(""),
                  x_hub_signature_256: str | None = Header(None)) -> dict[str, Any]:  # fmt: skip
    body = await request.body()
    if not verify_signature(state.settings.github_webhook_secret, body, x_hub_signature_256):
        tm.webhooks.add(1, {"event": x_github_event or "unknown", "result": "bad_signature"})
        raise HTTPException(status_code=401, detail="invalid signature")
    if x_github_delivery and state.store.seen(x_github_delivery):
        tm.webhooks.add(1, {"event": x_github_event, "result": "duplicate"})
        return {"queued": False, "reason": "duplicate delivery"}
    work = route(x_github_event, json.loads(body or b"{}"), state.settings)
    if work is None:
        tm.webhooks.add(1, {"event": x_github_event, "result": "ignored"})
        return {"queued": False}
    kind, number, payload = work
    repo = json.loads(body)["repository"]["full_name"].lower()
    job = state.store.enqueue(kind, repo, number, payload)
    tm.webhooks.add(1, {"event": x_github_event, "result": "queued" if job else "already_queued"})
    tm.log(log, "webhook", event=x_github_event, repo=repo, number=number, job=job or 0)
    return {"queued": bool(job), "job": job}


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "version": __version__}


@app.get("/ready")
def ready() -> dict[str, Any]:
    alive = time.time() - state.last_tick < 120
    ok = state.worker is not None and alive
    body = {"ready": ok, "configured": state.worker is not None, "worker_alive": alive,
            "queue_depth": state.store.depth(), "current": state.current,
            "uptime_s": int(time.time() - state.started)}  # fmt: skip
    if not ok:
        raise HTTPException(status_code=503, detail=body)
    return body


@app.get("/runs")
def runs(limit: int = 50) -> list[dict[str, Any]]:
    return state.store.recent(min(limit, 200))


@app.get("/runs/{job_id}")
def run(job_id: int) -> dict[str, Any]:
    row = state.store.db.execute("SELECT result, outcome, repo, number FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="no such run")
    return {"id": job_id, "outcome": row[1], "repo": row[2], "number": row[3], **json.loads(row[0] or "{}")}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    rows = "".join(
        f"<tr><td>{r['id']}</td><td>{html.escape(r['repo'])}#{r['number']}</td><td>{r['kind']}</td>"
        f"<td>{html.escape(str(r['outcome'] or r['status']))}</td><td>{r.get('duration_s') or ''}</td>"
        f"<td>{'<a href=' + html.escape(r['pr_url']) + '>PR</a>' if r.get('pr_url') else ''}</td></tr>"
        for r in state.store.recent(30)
    )
    return (f"<!doctype html><meta charset=utf-8><title>SDLC agent</title><style>body{{font:14px system-ui;margin:2em}}"
            f"td,th{{padding:4px 10px;border-bottom:1px solid #ddd;text-align:left}}</style>"
            f"<h1>SDLC agent</h1><p>v{__version__} · {state.settings.environment} · queue {state.store.depth()} · "
            f"<a href=/ready>ready</a> · <a href=/runs>runs JSON</a></p><table><tr><th>run</th><th>issue</th>"
            f"<th>kind</th><th>outcome</th><th>seconds</th><th></th></tr>{rows}</table>")  # fmt: skip
