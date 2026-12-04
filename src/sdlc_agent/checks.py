"""Verification: the repository's own checks, run in the sandbox, plus the fail-to-pass test for bug fixes.

Fail-to-pass: a bug fix must come with a test that reproduces the bug. The agent's new or changed tests are run
twice, against the original code and against the fix. They must fail first and pass second; a test that passes on
the original code proves nothing, and the run goes back for repair.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .config import Contract
from .workspace import Result, Workspace, run

TEST_FILE = re.compile(r"(^|/)(tests?/.*\.py|test_[^/]*\.py|[^/]*_test\.py)$")


def is_test(path: str) -> bool:
    return bool(TEST_FILE.search(path))


@dataclass
class CheckReport:
    results: dict[str, Result] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.results.values())

    def failed(self) -> list[str]:
        return [k for k, r in self.results.items() if not r.ok]

    def table(self) -> dict[str, str]:
        return {k: ("pass" if r.ok else ("timeout" if r.timed_out else "fail")) for k, r in self.results.items()}


class Sandbox:
    """The repository's virtualenv for one run, and the commands from its contract."""

    system_site_packages = False  # tests reuse the host's packages instead of installing
    pip_cache: Path | None = None  # shared download cache; defaults to next to the run's scratch directory

    def __init__(self, ws: Workspace, contract: Contract, scratch: Path, timeout: int = 300):
        self.ws, self.contract, self.timeout = ws, contract, timeout
        self.venv = scratch / "venv"
        self.env = {"PIP_CACHE_DIR": str(self.pip_cache or scratch.parent / "pip-cache")}

    def setup(self) -> Result:
        if not self.venv.exists():
            args = [sys.executable, "-m", "venv", str(self.venv)]
            if self.system_site_packages:
                args.append("--system-site-packages")
            subprocess.run(args, check=True, capture_output=True)
        if not self.contract.setup:
            return Result("(no setup)", 0, "")
        return self.run(self.contract.setup, timeout=max(self.timeout, 600))

    def run(self, cmd: str, timeout: int | None = None) -> Result:
        return run(cmd, self.ws.path, timeout or self.timeout, venv=self.venv, extra_env=self.env)

    def autofix(self) -> None:
        fix = self.contract.checks.get("fix")
        if fix:
            self.run(fix)

    def checks(self) -> CheckReport:
        report = CheckReport()
        for name, cmd in self.contract.checks.items():
            if name != "fix":
                report.results[name] = self.run(cmd)
        return report

    def run_tests(self, files: list[str]) -> Result:
        return self.run(f"{self.contract.checks['test']} {' '.join(files)}")

    def fail_to_pass(self, changed: list[str], original: str = "HEAD") -> tuple[str, str]:
        """Returns (status, detail). status: 'pass' (fails before, passes after), 'no-test', 'not-reproduced',
        'fails-after'. `original` is the code before the change: HEAD for a new change, the base branch when
        revising a pull request whose fix is already committed."""
        tests = [f for f in changed if is_test(f) and (self.ws.path / f).exists()]
        if not tests:
            return "no-test", "no test file was added or changed"
        after = self.run_tests(tests)
        if not after.ok:
            return "fails-after", failure_summary(after.output)
        source = [f for f in changed if not is_test(f)]
        saved: dict[str, str | None] = {}
        try:
            for f in source:  # put the original code back, keep the new tests (worktree only: the index is untouched)
                p = self.ws.path / f
                saved[f] = p.read_text() if p.exists() else None
                in_original = self.ws.git("ls-tree", "--name-only", original, "--", f, check=False).strip() == f
                if in_original:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(self.ws.git("show", f"{original}:{f}"))
                elif p.exists():
                    p.unlink()
            before = self.run_tests(tests)
        finally:
            for f, text in saved.items():
                p = self.ws.path / f
                if text is None:
                    p.unlink(missing_ok=True)
                else:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(text)
        if before.ok:
            return "not-reproduced", "the new tests also pass on the original code, so they do not reproduce the issue"
        return "pass", "new tests fail on the original code and pass with the change"


def failure_summary(output: str, limit: int = 3500) -> str:
    """The useful part of a check's output: pytest's failure sections and summary, or the tail of anything else."""
    lines = output.splitlines()
    keep: list[str] = []
    in_failure = False
    for line in lines:
        if re.match(r"^_{5,} .* _{5,}$", line) or line.startswith(("E ", "FAILED", "ERROR")):
            in_failure = True
        if line.startswith(("=====", "-----")) and "short test summary" not in line:
            in_failure = in_failure and not line.startswith("=====")
        if in_failure or line.startswith(("FAILED", "ERROR", "E ")) or re.search(r"\b(error|Error):", line):
            keep.append(line)
    text = "\n".join(keep) if keep else "\n".join(lines[-60:])
    return text if len(text) <= limit else text[: limit // 3] + "\n...\n" + text[-2 * limit // 3 :]


def cleanup(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
