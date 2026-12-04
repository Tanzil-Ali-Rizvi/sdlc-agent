"""One issue, from text to a verified change. A bounded workflow, not an open-ended loop.

    intake    redact PHI from the issue, load the repository's contract
    plan      model: kind, files, plan; stop if unclear (ask) or if it needs a protected path (hand back)
    setup     the repository's virtualenv in the sandbox
    edit      model: SEARCH/REPLACE blocks; applied exactly or rejected with a precise error
    verify    autofix, repository checks, fail-to-pass for bugs
    repair    on failure: the failure output goes back to the model (at most N times)
    review    model reviews its own diff against the issue; "does not resolve" costs a repair
    policy    the actual diff against the guardrails

Every step is a span; the run ends in exactly one status:
    ready         a verified change, ready to become a pull request
    needs_info    the issue is unclear: a question for the reporter
    needs_human   a guardrail or the repair limit stopped the run: handed back with the reason
    deferred      model quota spent: retry later
    error         something broke in the agent itself
GitHub is not touched here, so the same pipeline runs in production, in the benchmark and in tests.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import edits, phi, policy, prompts
from . import telemetry as tm
from .checks import Sandbox, failure_summary, is_test
from .config import Contract, ContractError
from .context import existing, norm_paths, pack_files, repo_map, tokens
from .llm import LLM, BudgetExceeded, ModelsUnavailable, QuotaExhausted
from .workspace import Workspace

log = logging.getLogger("sdlc_agent.pipeline")
FILES_BUDGET = 4300  # tokens of file text in an edit prompt


@dataclass
class Issue:
    number: int
    title: str
    body: str
    feedback: str = ""  # review comments when revising an existing pull request


@dataclass
class RunResult:
    status: str
    reason: str = ""
    kind: str = ""
    plan: str = ""
    summary: str = ""
    review: dict[str, Any] = field(default_factory=dict)
    checks: dict[str, str] = field(default_factory=dict)
    fail_to_pass: str = ""
    changed_files: list[str] = field(default_factory=list)
    changed_lines: int = 0
    repairs: int = 0
    warnings: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    redactions: dict[str, int] = field(default_factory=dict)
    question: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    duration_s: float = 0.0
    trace_id: str = ""


class Stop(Exception):  # noqa: N818
    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


def parse_json(text: str) -> dict[str, Any]:
    m = re.search(r"\{.*\}", text, re.S)
    try:
        data = json.loads(m.group(0) if m else text)
    except (json.JSONDecodeError, AttributeError) as e:
        raise ValueError("reply is not JSON") from e
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    return data


class Pipeline:
    def __init__(self, ws: Workspace, llm: LLM, scratch: Path, max_repairs: int = 2, timeout: int = 300,
                 base_ref: str = "HEAD"):  # fmt: skip
        """`base_ref`: the code before this change. HEAD for an issue; the pull request's base when revising, so
        fail-to-pass compares against the code without the fix and the whole pull request counts as the change."""
        self.ws, self.llm, self.scratch, self.base_ref = ws, llm, scratch, base_ref
        self.max_repairs, self.timeout = max_repairs, timeout
        self.result = RunResult(status="running")
        self.edited: set[str] = set()
        self.candidates: list[str] = []  # files shown to the model in the current edit

    def step(self, name: str, **info: Any) -> None:
        self.result.steps.append({"step": name, "t": round(time.monotonic() - self.t0, 1), **info})
        fields: dict[str, Any] = {k: v for k, v in info.items() if isinstance(v, str | int | float)}
        tm.log(log, f"step {name}", step=name, **fields)

    async def run(self, issue: Issue) -> RunResult:
        self.t0 = time.monotonic()
        r = self.result
        with tm.tracer.start_as_current_span("agent.run") as span:
            span.set_attribute("agent.issue", issue.number)
            r.trace_id = tm.trace_id()
            try:
                await self._run(issue)
                r.status = "ready"
            except Stop as s:
                r.status, r.reason = s.status, s.reason
            except (QuotaExhausted, ModelsUnavailable) as e:  # transient: the issue goes back to the queue
                r.status, r.reason = "deferred", str(e)[:300]
            except BudgetExceeded as e:
                r.status, r.reason = "needs_human", f"stopped: {e}"
            except Exception as e:  # noqa: BLE001 - a run must always end with a status
                log.exception("run failed")
                r.status, r.reason = "error", f"{type(e).__name__}: {str(e)[:300]}"
            r.duration_s = round(time.monotonic() - self.t0, 1)
            u = self.llm.usage
            r.usage = {"calls": u.calls, "input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                       "cost_usd": round(u.cost, 5), "models": u.models}  # fmt: skip
            span.set_attributes({"agent.status": r.status, "agent.repairs": r.repairs,
                                 "agent.tokens": u.total, "agent.cost_usd": u.cost})  # fmt: skip
        tm.runs_total.add(1, {"status": r.status})
        tm.run_duration.record(r.duration_s, {"status": r.status})
        return r

    async def _run(self, issue: Issue) -> None:
        r = self.result
        # intake
        try:
            contract = Contract.load(self.ws.path)
        except ContractError as e:
            raise Stop("needs_human", str(e)) from e
        title, c1 = phi.redact(issue.title)
        body, c2 = phi.redact(issue.body[:6000])
        feedback, c3 = phi.redact(issue.feedback[:3000])
        r.redactions = {k: c1.get(k, 0) + c2.get(k, 0) + c3.get(k, 0) for k in {*c1, *c2, *c3}}
        issue_text = f"#{issue.number} {title}\n\n{body}".strip()
        if feedback:
            issue_text += f"\n\nReviewer feedback on the previous attempt:\n{feedback}"
        self.step("intake", redactions=sum(r.redactions.values()))

        # plan
        with tm.tracer.start_as_current_span("agent.plan"):
            plan = await self._plan(issue_text, contract)
        r.kind, r.plan = str(plan.get("kind", "")), str(plan.get("plan", ""))
        if plan.get("clear") is False:
            r.question = str(plan.get("question") or "Could you describe the expected behaviour?")
            raise Stop("needs_info", "the issue needs clarification")
        to_change = norm_paths(plan.get("files_to_change") or [])
        to_read = existing(self.ws, norm_paths(plan.get("files_to_read") or []) + to_change)
        verdict = policy.check_plan(to_change, contract)
        if not verdict.ok:
            tm.policy_blocks.add(1, {"stage": "plan"})
            raise Stop("needs_human", "; ".join(verdict.blocked))
        self.step("plan", kind=r.kind, files=",".join(to_read))

        # setup
        with tm.tracer.start_as_current_span("agent.setup"):
            sandbox = Sandbox(self.ws, contract, self.scratch, self.timeout)
            setup = sandbox.setup()
            if not setup.ok:
                raise Stop("needs_human", "repository setup failed: " + failure_summary(setup.output, 800))
            baseline = sandbox.checks()
        self.step("setup", baseline=json.dumps(baseline.table()))
        if not baseline.results["test"].ok:
            r.warnings.append("the test suite was already failing before the change")

        # edit, verify, repair
        feedback_for_model = ""
        files = list(dict.fromkeys(existing(self.ws, to_change) + to_read))  # files to change first
        while True:
            with tm.tracer.start_as_current_span("agent.edit") as span:
                span.set_attribute("agent.attempt", r.repairs)
                reply = await self._edit(issue_text, r.plan, str(plan.get("test_plan", "")), files, feedback_for_model)
                r.summary = _summary(reply)
                problem = self._apply(reply)
            if problem is None:
                with tm.tracer.start_as_current_span("agent.verify"):
                    problem = self._verify(sandbox, baseline_ok=baseline.results["test"].ok)
            if problem is None:
                with tm.tracer.start_as_current_span("agent.review"):
                    problem = await self._review(issue_text)
            if problem is None:
                break
            if r.repairs >= self.max_repairs:
                raise Stop(
                    "needs_human", f"could not produce a passing change after {r.repairs} repairs: {problem[:300]}"
                )
            r.repairs += 1
            feedback_for_model = problem
            files = existing(self.ws, list(dict.fromkeys(sorted(self.edited) + files)))
            self.step("repair", attempt=r.repairs, problem=problem[:200])

        # policy on the real diff
        diff = self.ws.diff()
        r.changed_files = self.ws.changed_files()
        r.changed_lines = self.ws.changed_lines()
        verdict = policy.check_diff(diff, r.changed_files, r.changed_lines, contract, self._added_by_pr())
        r.warnings += verdict.warnings
        r.labels = verdict.labels
        self.step("policy", ok=str(verdict.ok), changed_lines=r.changed_lines)
        if not verdict.ok:
            tm.policy_blocks.add(1, {"stage": "diff"})
            raise Stop("needs_human", "; ".join(verdict.blocked))
        if not r.changed_files:
            raise Stop("needs_human", "the agent produced no change")

    async def _plan(self, issue_text: str, contract: Contract) -> dict[str, Any]:
        msgs = [
            {"role": "system", "content": prompts.PLAN},
            {"role": "user", "content": f"Repository map:\n{repo_map(self.ws)}\n\nProtected paths (never changed by "
                                        f"you): {', '.join(contract.protected_paths) or 'none'}\n\n"
                                        f"<issue>\n{issue_text}\n</issue>"},
        ]  # fmt: skip
        for _ in range(2):
            reply = await self.llm.chat(msgs, "plan", max_tokens=2000, json_mode=True)
            try:
                return parse_json(reply.text)
            except ValueError:
                msgs.append({"role": "assistant", "content": reply.text[:500]})
                msgs.append({"role": "user", "content": "Reply with the JSON object only."})
        raise Stop("needs_human", "the model did not return a usable plan")

    async def _edit(self, issue_text: str, plan: str, test_plan: str, files: list[str], feedback: str) -> str:
        budget = FILES_BUDGET - (tokens(feedback) if feedback else 0)
        file_text, _ = pack_files(self.ws, files, max(1500, budget))
        user = (
            f"<issue>\n{issue_text}\n</issue>\n\nPlan: {plan}\nTest plan: {test_plan}\n\n"
            f"Files (current content):\n{file_text}"
        )
        if feedback:
            user += (
                "\n\nYour previous attempt is already applied to the files above. It has this problem; "
                f"fix it:\n{feedback}"
            )
        msgs = [{"role": "system", "content": prompts.EDIT}, {"role": "user", "content": user}]
        purpose = "edit" if not feedback else "repair"
        self.candidates = files
        reply = await self.llm.chat(msgs, purpose, max_tokens=2000)
        if not self._parse(reply.text):  # usually the output limit was spent on reasoning: one retry with more room
            self.step("edit_retry", reason="no edit blocks in the reply", model=reply.model,
                      reply_chars=len(reply.text), output_tokens=reply.output_tokens,
                      reply_head=reply.text[:160].replace("\n", " / "))  # fmt: skip
            reply = await self.llm.chat(msgs, purpose, max_tokens=3200)
        return reply.text

    def _parse(self, reply: str) -> list[edits.Edit]:
        return edits.parse(reply, self.ws.path, self.candidates)

    def _apply(self, reply: str) -> str | None:
        blocks = self._parse(reply)
        if not blocks:
            return "no SEARCH/REPLACE blocks were found in your reply; use the exact format"
        try:
            changed = edits.apply(self.ws.path, blocks)
        except edits.EditError as e:
            self.step("edit", applied=0, error=str(e)[:200])
            return f"some edits could not be applied (none were):\n{e}"
        self.edited.update(changed)
        self.step("edit", applied=len(blocks), files=",".join(changed))
        return None

    def _verify(self, sandbox: Sandbox, baseline_ok: bool) -> str | None:
        r = self.result
        sandbox.autofix()
        report = sandbox.checks()
        r.checks = report.table()
        for name, res in report.results.items():
            tm.check_runs.add(1, {"check": name, "result": "pass" if res.ok else "fail"})
        self.step("verify", checks=json.dumps(r.checks))
        failed = [k for k in report.failed() if k != "test" or baseline_ok]
        if failed:
            name = failed[0]
            return f"the {name} check fails:\n{failure_summary(report.results[name].output)}"
        changed = sorted(self.edited)  # only what the agent wrote, not files the formatter touched
        if not any(is_test(f) for f in changed) and r.kind in ("bug", "feature"):
            return "no test was added or changed: add a test that covers the change"
        if r.kind == "bug":
            status, detail = sandbox.fail_to_pass(sorted(set(changed) | set(self._pr_files())), self.base_ref)
            r.fail_to_pass = status
            self.step("fail_to_pass", status=status)
            if status != "pass":
                return f"fail-to-pass check: {detail}. The new test must fail on the original code."
        return None

    def _pr_files(self) -> list[str]:
        """Files the pull request already changes (empty for a new change)."""
        if self.base_ref == "HEAD":
            return []
        return [f for f in self.ws.git("diff", "--name-only", self.base_ref, "HEAD").splitlines() if f]

    def _added_by_pr(self) -> frozenset[str]:
        if self.base_ref == "HEAD":
            return frozenset()
        out = self.ws.git("diff", "--name-only", "--diff-filter=A", self.base_ref, "HEAD")
        return frozenset(f for f in out.splitlines() if f)

    async def _review(self, issue_text: str) -> str | None:
        r = self.result
        diff = self.ws.diff()
        if tokens(diff) > 3500:
            diff = diff[: 3500 * 3] + "\n... (diff truncated)"
        msgs = [{"role": "system", "content": prompts.REVIEW},
                {"role": "user", "content": f"<issue>\n{issue_text}\n</issue>\n\nChecks: {json.dumps(r.checks)}"
                                            f"{'; fail-to-pass: ' + r.fail_to_pass if r.fail_to_pass else ''}"
                                            f"\n\n<diff>\n{diff}\n</diff>"}]  # fmt: skip
        reply = await self.llm.chat(msgs, "review", max_tokens=1600, json_mode=True)
        try:
            review = parse_json(reply.text)
        except ValueError:
            r.warnings.append("the self-review did not return a usable answer")
            return None
        r.review = review
        if review.get("summary"):
            r.summary = str(review["summary"])
        self.step("review", resolves=str(review.get("resolves_issue")), risk=str(review.get("risk")))
        if review.get("resolves_issue") is False:
            concerns = "; ".join(str(c) for c in review.get("concerns") or []) or "it does not resolve the issue"
            return f"a reviewer says the change does not resolve the issue: {concerns}"
        return None


def _summary(reply: str) -> str:
    m = re.search(r"SUMMARY:\s*(.+)", reply, re.S)
    return m.group(1).strip()[:600] if m else ""
