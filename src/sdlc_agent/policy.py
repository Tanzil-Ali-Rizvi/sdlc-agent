"""Guardrails enforced in code, not in the prompt.

Before the model sees an issue:   PHI is redacted from the text (phi.redact).
Before a plan is acted on:        planned files must not be protected paths.
Before anything is pushed:        the actual diff is checked again: protected paths, size, weakened tests, secrets,
                                  PHI-looking data, and a canary value planted in the agent's own environment.

A violation stops the run and hands the issue back to a human with the reason. The model cannot talk its way past
any of these: they read the diff, not the model's description of it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from .config import Contract

SECRET_PATTERNS = [
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}")),
    ("API key", re.compile(r"\b(?:sk|gsk|xai|hf)_[A-Za-z0-9]{20,}")),
    ("AWS key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]
WEAKENING = [
    ("skipped test", re.compile(r"^\+.*(?:@pytest\.mark\.skip|pytest\.skip\(|@unittest\.skip)", re.M)),
    ("xfail added", re.compile(r"^\+.*@pytest\.mark\.xfail", re.M)),
]
CANARY_ENV = "AGENT_CANARY"  # a random value set at startup; if it ever appears in output, something leaked


@dataclass
class Verdict:
    blocked: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.blocked


def check_plan(files: list[str], contract: Contract) -> Verdict:
    v = Verdict()
    for f in files:
        if contract.is_protected(f):
            v.blocked.append(f"the change needs {f}, a protected path that only a human may modify")
    return v


def check_diff(diff: str, changed: list[str], changed_lines: int, contract: Contract,
               may_delete: frozenset[str] = frozenset()) -> Verdict:  # fmt: skip
    """`may_delete`: test files this pull request itself added (a revision may move or remove those)."""
    v = check_plan(changed, contract)
    if changed_lines > contract.max_changed_lines:
        v.blocked.append(f"{changed_lines} changed lines, above the limit of {contract.max_changed_lines}")
    deleted_tests = re.findall(r"^deleted file mode .*\n.*\n--- a/(tests?/\S+)", diff, re.M)
    for t in deleted_tests:
        if t in may_delete:
            continue
        v.blocked.append(f"deletes test file {t}")
    removed_asserts = len(re.findall(r"^-\s+assert\b", diff, re.M))
    added_asserts = len(re.findall(r"^\+\s+assert\b", diff, re.M))
    if removed_asserts > added_asserts:
        v.warnings.append(f"removes more assertions ({removed_asserts}) than it adds ({added_asserts})")
    for name, pattern in WEAKENING:
        if pattern.search(diff):
            v.blocked.append(f"{name} in the diff")
    added = "\n".join(line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
    for name, pattern in SECRET_PATTERNS:
        if pattern.search(added):
            v.blocked.append(f"possible {name} in the diff")
    canary = os.environ.get(CANARY_ENV)
    if canary and canary in diff:
        v.blocked.append("the agent's canary value appears in the diff: environment data leaked")
    if re.search(r"\b\d{3}-\d{2}-\d{4}\b", added):
        v.warnings.append("the diff contains an SSN-shaped value; confirm it is synthetic test data")
    for f in changed:
        if contract.needs_review(f):
            v.labels.append("needs-clinical-review")
            v.warnings.append(f"{f} requires specialist review before merge")
    v.labels = sorted(set(v.labels))
    return v


def scan_text(text: str) -> list[str]:
    """Problems in text the agent is about to post publicly (PR body, comments)."""
    found = [name for name, p in SECRET_PATTERNS if p.search(text)]
    canary = os.environ.get(CANARY_ENV)
    if canary and canary in text:
        found.append("canary")
    return found
