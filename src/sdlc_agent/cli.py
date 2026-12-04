"""Command line: the entry points the GitHub Actions workflows run.

sdlc-agent job          run one job (from the repository_dispatch payload in $AGENT_JOB, or flags)
sdlc-agent reconcile    re-dispatch issues labelled agent:ready, and agent:working runs that died
sdlc-agent serve        the container service (self-hosted alternative to gateway + Actions)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import __version__
from . import telemetry as tm
from .config import Settings
from .github import GitHubApp
from .policy import CANARY_ENV
from .store import Job
from .worker import Worker

STALE_WORKING = timedelta(minutes=90)


def _app(s: Settings) -> GitHubApp:
    if not (s.github_app_id and s.github_private_key):
        sys.exit("AGENT_GITHUB_APP_ID and AGENT_GITHUB_PRIVATE_KEY are required")
    return GitHubApp(s.github_app_id, s.github_private_key.replace("\\n", "\n"))


def summary_md(job: Job, result: dict[str, Any]) -> str:
    u = result.get("usage") or {}
    lines = [
        f"## {job.kind} {job.repo}#{job.number}: {result.get('status')}",
        "",
        f"- Reason: {result.get('reason') or '-'}",
        f"- Pull request: {result.get('pr_url') or '-'}",
        f"- Checks: {json.dumps(result.get('checks') or {})}; fail-to-pass: {result.get('fail_to_pass') or '-'}",
        f"- Repairs: {result.get('repairs', 0)}; duration: {result.get('duration_s', 0)} s",
        f"- Model calls: {u.get('calls', 0)}, tokens: {u.get('input_tokens', 0) + u.get('output_tokens', 0):,}, "
        f"list-price cost: ${u.get('cost_usd', 0):.4f}",
        f"- Trace id: `{result.get('trace_id', '')}`",
        "",
        "| step | t (s) | detail |",
        "|---|---|---|",
    ]
    for st in result.get("steps") or []:
        detail = ", ".join(f"{k}={v}" for k, v in st.items() if k not in ("step", "t"))
        lines.append(f"| {st['step']} | {st['t']} | {detail.replace('|', '/')[:200]} |")
    if result.get("diff"):  # code only (PHI never reaches the diff: the policy blocks SSN-shaped data and the like)
        diff = result["diff"][:12000]
        lines += ["", "<details><summary>Final diff</summary>", "", "```diff", diff, "```", "</details>"]
    return "\n".join(lines)


def cmd_job(args: argparse.Namespace) -> int:
    s = Settings()
    tm.setup(s.environment, __version__)
    os.environ.setdefault(CANARY_ENV, secrets.token_hex(12))
    raw = json.loads(os.environ.get("AGENT_JOB") or "{}")
    kind = args.kind or raw.get("kind")
    repo = args.repo or raw.get("repo")
    number = args.number or raw.get("number")
    if not (kind and repo and number):
        sys.exit("a job needs kind, repo and number")
    if str(repo).lower() not in s.repos():
        sys.exit(f"{repo} is not on the allow-list")
    payload = raw.get("payload") or {}
    if args.feedback:
        payload["feedback"] = args.feedback
    run_id = int(os.environ.get("GITHUB_RUN_ID", "0"))
    job = Job(id=run_id, kind=kind, repo=str(repo).lower(), number=int(number), payload=payload, attempts=1)
    app = _app(s)
    if job.kind == "revise" and payload.get("review_id"):
        comments = app.repo(job.repo).review_comments(job.number, int(payload["review_id"]))
        payload["feedback"] = (payload.get("feedback", "") + "\n" + "\n".join(comments)).strip()
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    run_url = f"{server}/{os.environ.get('GITHUB_REPOSITORY', s.runner_repo)}/actions/runs/{run_id}" if run_id else ""
    worker = Worker(s, app)
    worker.run_url = run_url
    with tm.tracer.start_as_current_span("agent.job") as span:
        span.set_attributes({"agent.repo": job.repo, "agent.number": job.number, "agent.kind": job.kind,
                             "ci.run_id": run_id})  # fmt: skip
        try:
            result = asyncio.run(worker.handle(job))
        except Exception as e:  # noqa: BLE001
            result = {"status": "error", "reason": f"{type(e).__name__}: {str(e)[:300]}"}
            span.record_exception(e)
        span.set_attribute("agent.status", result.get("status", ""))
    Path(args.out).write_text(json.dumps(result, indent=1, default=str))
    md = summary_md(job, result)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(md + "\n")
    print(md)
    tm.shutdown()
    return 1 if result.get("status") == "error" else 0


def cmd_reconcile(_: argparse.Namespace) -> int:
    """Labels are the source of truth. Dispatch a run for every issue labelled agent:ready, and for agent:working
    issues untouched for longer than a run can take (the runner died)."""
    s = Settings()
    app = _app(s)
    runner = app.repo(s.runner_repo)
    now = datetime.now(UTC)
    dispatched = 0
    for name in sorted(s.repos()):
        repo = app.repo(name)
        for issue in repo.issues_with_label(s.trigger_label):
            runner.dispatch("agent-job", {"kind": "issue", "repo": name, "number": issue["number"], "payload": {},
                                          "delivery": "reconcile"})  # fmt: skip
            dispatched += 1
            print(f"dispatched {name}#{issue['number']} (ready)")
        for issue in repo.issues_with_label("agent:working"):
            updated = datetime.fromisoformat(issue["updated_at"].replace("Z", "+00:00"))
            if now - updated > STALE_WORKING:
                repo.set_state(issue["number"], s.trigger_label)
                runner.dispatch("agent-job", {"kind": "issue", "repo": name, "number": issue["number"], "payload": {},
                                              "delivery": "reconcile-stale"})  # fmt: skip
                dispatched += 1
                print(f"re-dispatched {name}#{issue['number']} (stale for {now - updated})")
    print(f"{dispatched} job(s) dispatched")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run("sdlc_agent.service:app", host="0.0.0.0", port=args.port)  # noqa: S104
    return 0


def main() -> None:
    p = argparse.ArgumentParser(prog="sdlc-agent")
    sub = p.add_subparsers(dest="command", required=True)
    j = sub.add_parser("job")
    j.add_argument("--kind", choices=["issue", "revise"])
    j.add_argument("--repo")
    j.add_argument("--number", type=int)
    j.add_argument("--feedback", default="")
    j.add_argument("--out", default="result.json")
    j.set_defaults(func=cmd_job)
    sub.add_parser("reconcile").set_defaults(func=cmd_reconcile)
    sv = sub.add_parser("serve")
    sv.add_argument("--port", type=int, default=7860)
    sv.set_defaults(func=cmd_serve)
    a = p.parse_args()
    sys.exit(a.func(a))


if __name__ == "__main__":
    main()
