"""A working copy of the repository, and the sandbox that runs its commands.

The repository's own code (setup, tests) is untrusted from the agent's point of view: an issue can be written by
anyone, and the agent's edits are model output. Commands therefore run with:
  - a scrubbed environment: no tokens, keys or service settings, only PATH/HOME/LANG and a private temp dir
  - a wall-clock timeout and CPU, memory and process limits (POSIX rlimits)
  - output captured and truncated, never streamed to logs unredacted
"""

from __future__ import annotations

import os
import resource
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

SAFE_ENV = ("PATH", "LANG", "LC_ALL", "PYTHONHASHSEED")


@dataclass
class Result:
    command: str
    code: int
    output: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out


def _limits() -> None:  # runs in the child before exec
    resource.setrlimit(resource.RLIMIT_CPU, (600, 600))
    resource.setrlimit(resource.RLIMIT_AS, (4 << 30, 4 << 30))
    resource.setrlimit(resource.RLIMIT_NPROC, (512, 512))
    os.setsid()


def run(
    cmd: str,
    cwd: Path,
    timeout: int = 300,
    max_output: int = 20000,
    venv: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> Result:
    home = tempfile.mkdtemp(prefix="sbx-")
    env = {k: os.environ[k] for k in SAFE_ENV if k in os.environ}
    env.update(HOME=home, TMPDIR=home, PYTHONDONTWRITEBYTECODE="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
    if venv is not None:  # the repository's own virtualenv, so its dependencies never mix with the agent's
        env["VIRTUAL_ENV"] = str(venv)
        env["PATH"] = f"{venv / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    env.update(extra_env or {})
    try:
        proc = subprocess.run(  # noqa: S602 (commands come from the repository's contract, run sandboxed)
            cmd, shell=True, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout,
            preexec_fn=_limits,  # noqa: PLW1509
        )  # fmt: skip
        out = (proc.stdout or "") + (proc.stderr or "")
        return Result(cmd, proc.returncode, _truncate(out, max_output))
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return Result(cmd, -1, _truncate(out, max_output), timed_out=True)
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + f"\n... [{len(text) - limit} characters omitted] ...\n" + text[-half:]


class Workspace:
    """A git checkout the agent edits. All git commands run without credentials."""

    def __init__(self, path: Path):
        self.path = path

    def git(self, *args: str, check: bool = True) -> str:
        proc = subprocess.run(["git", "-C", str(self.path), *args], capture_output=True, text=True)  # noqa: S603, S607
        if check and proc.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {proc.stderr.strip()[:500]}")
        return proc.stdout

    def base_commit(self) -> str:
        return self.git("rev-parse", "HEAD").strip()

    def changed_files(self, base: str = "HEAD") -> list[str]:
        out = self.git("status", "--porcelain", "--untracked-files=all")
        files = [line[3:].strip() for line in out.splitlines() if line.strip()]
        return sorted(f.split(" -> ")[-1] for f in files)

    def diff(self) -> str:
        self.git("add", "-A", "-N")
        return self.git("diff")

    def changed_lines(self) -> int:
        self.git("add", "-A", "-N")
        total = 0
        for line in self.git("diff", "--numstat").splitlines():
            added, removed, _ = line.split("\t", 2)
            if added.isdigit() and removed.isdigit():
                total += int(added) + int(removed)
        return total

    def read(self, rel: str) -> str:
        return (self.path / rel).read_text()

    def files(self) -> list[str]:
        out = self.git("ls-files", "--cached", "--others", "--exclude-standard")
        return sorted(line for line in out.splitlines() if line)
