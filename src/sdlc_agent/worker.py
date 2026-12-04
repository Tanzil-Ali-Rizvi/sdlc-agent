"""Turns a queued job into GitHub actions: clone, run the pipeline, commit, push, open or update the pull request,
and report back on the issue. The agent never merges and never pushes to the default branch."""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from . import policy
from . import telemetry as tm
from .config import Settings
from .github import GitHubApp, Repo
from .llm import LLM
from .pipeline import Issue, Pipeline, RunResult
from .store import Job
from .workspace import Workspace

log = logging.getLogger("sdlc_agent.worker")
STATUS_TO_LABEL = {"pr_opened": "agent:pr-opened", "needs_human": "agent:needs-human",
                   "needs_info": "agent:needs-info", "error": "agent:needs-human"}  # fmt: skip


def branch_for(number: int, title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].rstrip("-")
    return f"agent/issue-{number}-{slug}"


def pr_body(issue: int, r: RunResult, run_url: str) -> str:
    checks = " · ".join(f"{k} {'✅' if v == 'pass' else '❌'}" for k, v in r.checks.items())
    ftp = {"pass": "✅ the new test fails on the original code and passes with this change",
           "": "not applicable (not a bug fix)"}.get(r.fail_to_pass, f"⚠️ {r.fail_to_pass}")  # fmt: skip
    risk = str(r.review.get("risk", "unknown"))
    concerns = r.review.get("concerns") or []
    lines = [
        f"Closes #{issue}.",
        "",
        r.summary or r.plan,
        "",
        "### Verification",
        f"- Checks: {checks}",
        f"- Fail-to-pass: {ftp}",
        f"- Self-review: risk **{risk}**" + ("" if not concerns else "; concerns: " + "; ".join(map(str, concerns))),
    ]
    if r.warnings:
        lines += ["", "### Needs your attention"] + [f"- {w}" for w in r.warnings]
    u = r.usage
    lines += [
        "",
        "<details><summary>Run details</summary>",
        "",
        f"- Plan: {r.plan}",
        f"- Files: {', '.join(r.changed_files)} ({r.changed_lines} lines)",
        f"- Repairs: {r.repairs}; duration {r.duration_s:.0f}s",
        f"- Model calls: {u.get('calls')} ({', '.join(f'{m} ×{n}' for m, n in (u.get('models') or {}).items())}); "
        f"{u.get('input_tokens', 0) + u.get('output_tokens', 0):,} tokens; ${u.get('cost_usd', 0):.4f} at list price",
        f"- PHI redacted from the issue before the model saw it: {sum(r.redactions.values())} item(s)",
        f"- Trace: `{r.trace_id}`" + (f" · [run log]({run_url})" if run_url else ""),
        "",
        "</details>",
        "",
        "_Opened by the SDLC agent. It does not merge: a human reviews and merges. Comment `/agent revise <what to "
        "change>` or request changes in a review and it will push a new commit._",
    ]
    return "\n".join(lines)


class Worker:
    def __init__(self, settings: Settings, app: GitHubApp, public_url: str = ""):
        self.s, self.app, self.public_url = settings, app, public_url.rstrip("/")
        self.run_url = ""  # link to this run's log (an Actions run when executed on a runner)

    def llm(self) -> LLM:
        return LLM(self.s.llm_base_url, self.s.llm_api_key, self.s.models(), tpm=self.s.llm_tpm,
                   max_tokens_per_call=self.s.llm_max_tokens_per_call, budget=self.s.run_budget_tokens)  # fmt: skip

    async def handle(self, job: Job) -> dict[str, Any]:
        repo = self.app.repo(job.repo)
        tmp = Path(tempfile.mkdtemp(prefix="run-", dir=self._data_dir()))
        try:
            with tm.tracer.start_as_current_span(f"job {job.kind}") as span:
                span.set_attributes({"agent.repo": job.repo, "agent.number": job.number, "agent.job_id": job.id})
                if job.kind == "issue":
                    return await self._issue(repo, job, tmp)
                return await self._revise(repo, job, tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _data_dir(self) -> Path:
        d = Path(self.s.data_dir) / "runs"
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def _issue(self, repo: Repo, job: Job, tmp: Path) -> dict[str, Any]:
        data = repo.issue(job.number)
        if data.get("state") != "open":
            return {"status": "skipped", "reason": "issue is closed"}
        repo.set_state(job.number, "agent:working")
        repo.clone(tmp / "repo")
        ws = Workspace(tmp / "repo")
        base = repo.default_branch()
        issue = Issue(job.number, data["title"], data.get("body") or "")
        result = await Pipeline(ws, self.llm(), tmp / "scratch", self.s.max_repairs, self.s.command_timeout_s).run(
            issue
        )
        return self._publish(repo, ws, job, issue, result, base, branch_for(job.number, data["title"]), new_pr=True)

    async def _revise(self, repo: Repo, job: Job, tmp: Path) -> dict[str, Any]:
        pr = repo.pr(job.number)
        branch = pr["head"]["ref"]
        if not branch.startswith("agent/") or pr["state"] != "open":
            return {"status": "skipped", "reason": "not an open agent pull request"}
        m = re.search(r"#(\d+)", pr.get("body") or "")
        issue_no = int(m.group(1)) if m else job.number
        data = repo.issue(issue_no)
        repo.clone(tmp / "repo", branch=branch)
        base_ref = repo.fetch_base(tmp / "repo", pr["base"]["ref"])
        ws = Workspace(tmp / "repo")
        issue = Issue(issue_no, data["title"], data.get("body") or "", feedback=job.payload.get("feedback", ""))
        pipeline = Pipeline(ws, self.llm(), tmp / "scratch", self.s.max_repairs, self.s.command_timeout_s, base_ref)
        result = await pipeline.run(issue)
        out = self._publish(repo, ws, job, issue, result, pr["base"]["ref"], branch, new_pr=False, pr_number=job.number)
        return out

    def _publish(self, repo: Repo, ws: Workspace, job: Job, issue: Issue, r: RunResult, base: str, branch: str,
                 new_pr: bool, pr_number: int | None = None) -> dict[str, Any]:  # fmt: skip
        out: dict[str, Any] = {"status": r.status, "reason": r.reason, "duration_s": r.duration_s, "usage": r.usage,
                               "trace_id": r.trace_id, "checks": r.checks, "fail_to_pass": r.fail_to_pass,
                               "repairs": r.repairs, "steps": r.steps}  # fmt: skip
        try:  # the final diff goes into the run's result artifact (never into logs): what was tried, for debugging
            out["diff"] = ws.diff()[:30000]
        except Exception:  # noqa: BLE001
            out["diff"] = ""
        run_url = self.run_url or (f"{self.public_url}/runs/{job.id}" if self.public_url else "")
        target = pr_number or issue.number
        if r.status == "ready":
            bot = self.app.bot()
            ws.git("add", "-A")
            verb = "Fix" if r.kind == "bug" else "Implement"
            message = f"{verb}: {issue.title} (#{issue.number})\n\n{r.summary}"
            ws.git("-c", f"user.name={bot.name}", "-c", f"user.email={bot.email}", "commit", "-q", "-m", message)
            body = pr_body(issue.number, r, run_url)
            leaks = policy.scan_text(body + ws.git("show", "--format=%B", "-s"))
            if leaks:
                out.update(status="needs_human", reason=f"blocked before push: {', '.join(leaks)} in the output")
                repo.set_state(issue.number, "agent:needs-human")
                repo.comment(target, f"🛑 I stopped before pushing: my output looked like it contained {leaks}. "
                                     "A human should take this issue.")  # fmt: skip
                return out
            repo.push(ws.path, branch)
            if new_pr:
                existing = repo.find_pr(branch)
                pr = existing or repo.open_pr(branch, base, issue.title, body, r.labels)
                out["pr_url"] = pr["html_url"]
                repo.set_state(issue.number, "agent:pr-opened", extra=r.labels)
                repo.comment(issue.number, f"🤖 I opened {pr['html_url']} for this issue. It passes the repository's "
                                           "checks; please review it.")  # fmt: skip
            else:
                repo.comment(target, f"🤖 Pushed a revision addressing the feedback.\n\n{r.summary}\n\nChecks: "
                                     + ", ".join(f"{k} {v}" for k, v in r.checks.items()))  # fmt: skip
            out["status"] = "pr_opened" if new_pr else "revised"
            return out
        if r.status == "deferred":
            out["defer"] = True
            repo.set_state(issue.number, "agent:ready")
            return out
        if r.status == "needs_info":
            repo.set_state(issue.number, "agent:needs-info")
            repo.comment(target, f"🤖 Before I start, one question: {r.question}\n\n_Answer here and re-add the "
                                 "`agent:ready` label._")  # fmt: skip
            return out
        repo.set_state(issue.number, "agent:needs-human")
        repo.comment(
            target, f"🤖 Handing this back to a human: {r.reason}" + (f"\n\nRun: {run_url}" if run_url else "")
        )
        return out
