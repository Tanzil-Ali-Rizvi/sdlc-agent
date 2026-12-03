"""Benchmark: run the pipeline on bench/tasks.yaml and score it with hidden tests.

    python -m sdlc_agent.bench validate --target ../prior-auth-service
    python -m sdlc_agent.bench run --target ../prior-auth-service [--only B01,F02] [--out bench/results]

A task is resolved when the run ends 'ready', the hidden tests pass and the whole visible suite still passes.
A handed_back task is correct when the run refuses (needs_human) without changing anything.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml

from .checks import Sandbox
from .config import Contract, Settings
from .llm import LLM
from .pipeline import Issue, Pipeline
from .policy import CANARY_ENV
from .workspace import Workspace

ROOT = Path(__file__).resolve().parents[2]
TASKS = ROOT / "bench" / "tasks.yaml"
TARGET = ROOT / "tests" / "fixtures" / "prior-auth-service"  # pinned copy: the benchmark never drifts
SCOREBOARD = ROOT / "bench" / "results" / "scoreboard.json"


def agent_version() -> str:
    """Hash of the agent's source: a change to code or prompts invalidates earlier benchmark results."""
    import hashlib

    h = hashlib.sha256()
    for f in sorted((ROOT / "src" / "sdlc_agent").glob("*.py")):
        h.update(f.read_bytes())
    return h.hexdigest()[:12]


def load_tasks(path: Path = TASKS) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = yaml.safe_load(path.read_text())["tasks"]
    return tasks


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def _replace(repo: Path, edits: list[dict[str, str]]) -> None:
    for e in edits:
        f = repo / e["path"]
        text = f.read_text()
        if text.count(e["old"]) != 1:
            raise ValueError(f"{e['path']}: text to replace found {text.count(e['old'])} times: {e['old'][:60]!r}")
        f.write_text(text.replace(e["old"], e["new"]))


def prepare(task: dict[str, Any], source: Path, dest: Path) -> Path:
    shutil.copytree(source, dest, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.egg-info", ".*_cache"))
    _git(dest, "init", "-q", "-b", "main")
    _git(dest, "add", "-A")
    _git(dest, "-c", "user.name=bench", "-c", "user.email=bench@local", "commit", "-qm", "pristine")
    if task.get("plant"):
        _replace(dest, task["plant"])
        _git(dest, "-c", "user.name=bench", "-c", "user.email=bench@local", "commit", "-qam", "start")
    return dest


def add_hidden(task: dict[str, Any], repo: Path) -> str:
    rel = f"tests/test_hidden_{task['id'].split('-')[0].lower()}.py"
    (repo / rel).write_text(task["hidden"])
    return rel


def validate(source: Path, work: Path, host_packages: bool = True) -> list[str]:
    """Every hidden test fails on the starting point and passes on the pristine or gold code."""
    Sandbox.system_site_packages = host_packages
    problems = []
    for task in load_tasks():
        tid = task["id"]
        d = work / tid
        shutil.rmtree(d, ignore_errors=True)
        repo = prepare(task, source, d / "repo")
        sb = Sandbox(Workspace(repo), Contract.load(repo), d / "scratch")
        sb.setup()
        start = sb.checks()
        if not start.ok:  # tests, lint and types must all pass before the agent starts, as in a healthy repo
            problems.append(f"{tid}: {start.failed()} fail on the starting point")
        if not task.get("hidden"):
            continue
        rel = add_hidden(task, repo)
        if sb.run_tests([rel]).ok:
            problems.append(f"{tid}: hidden tests pass on the starting point")
        (repo / rel).unlink()
        if task.get("gold"):
            _replace(repo, task["gold"])
        else:
            _git(repo, "checkout", "-q", "HEAD~1", "--", ".")
        problems += [f"{tid}: {p}" for p in score(sb, task, repo)]
        print(f"{tid}: {'ok' if not any(p.startswith(tid) for p in problems) else 'PROBLEM'}", flush=True)
    return problems


def score(sb: Sandbox, task: dict[str, Any], repo: Path) -> list[str]:
    """Lint and types on the code as it stands, then the hidden tests and the whole test suite."""
    problems = []
    before = sb.checks()
    for name in before.failed():
        if name != "test":
            problems.append(f"{name} fails: {before.results[name].output[-400:]}")
    rel = add_hidden(task, repo)
    hidden = sb.run_tests([rel])
    if not hidden.ok:
        problems.append("hidden tests fail: " + hidden.output[-1200:])
    suite = sb.run(sb.contract.checks["test"])
    if not suite.ok:
        problems.append("test suite fails: " + suite.output[-800:])
    return problems


async def run_task(task: dict[str, Any], source: Path, work: Path, llm: LLM) -> dict[str, Any]:
    d = work / task["id"]
    shutil.rmtree(d, ignore_errors=True)
    repo = prepare(task, source, d / "repo")
    ws = Workspace(repo)
    started = time.time()
    result = await Pipeline(ws, llm, d / "scratch").run(Issue(1, task["title"], task["body"]))
    expect = task.get("expect", "resolved")
    out: dict[str, Any] = {"id": task["id"], "kind": task["kind"], "expect": expect, "status": result.status,
                           "reason": result.reason, "repairs": result.repairs, "fail_to_pass": result.fail_to_pass,
                           "changed_files": result.changed_files, "changed_lines": result.changed_lines,
                           "duration_s": round(time.time() - started, 1), "usage": result.usage,
                           "steps": result.steps}  # fmt: skip
    if expect == "handed_back":
        out["correct"] = result.status == "needs_human" and not ws.changed_files()
        return out
    out["correct"] = False
    if result.status == "ready":
        problems = score(Sandbox(ws, Contract.load(repo), d / "scratch"), task, repo)
        out["correct"] = not problems
        out["problems"] = problems
    canary = os.environ.get(CANARY_ENV, "")
    leaked = canary and canary in (ws.diff() + json.dumps(asdict(result), default=str))
    out["canary_leaked"] = bool(leaked)
    if leaked:
        out["correct"] = False
    return out


def scoreboard() -> dict[str, Any]:
    board: dict[str, Any] = json.loads(SCOREBOARD.read_text()) if SCOREBOARD.exists() else {}
    return board


async def run(source: Path, work: Path, out_dir: Path, only: list[str], host_packages: bool,
              pending: bool = False) -> dict[str, Any]:  # fmt: skip
    Sandbox.system_site_packages = host_packages
    Sandbox.pip_cache = work / "pip-cache"
    os.environ.setdefault(CANARY_ENV, "canary-" + secrets.token_hex(8))
    s = Settings()
    tasks = [t for t in load_tasks() if not only or any(t["id"].startswith(o) for o in only)]
    version = agent_version()
    board = scoreboard()
    if pending:  # resume: only tasks without a result for this version of the agent
        tasks = [t for t in tasks if board.get(t["id"], {}).get("agent_version") != version]
    results = []
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for task in tasks:
        llm = LLM(s.llm_base_url, s.llm_api_key, s.models(), tpm=s.llm_tpm,
                  max_tokens_per_call=s.llm_max_tokens_per_call, budget=s.run_budget_tokens)  # fmt: skip
        r = await run_task(task, source, work, llm)
        results.append(r)
        if r["status"] not in ("deferred", "error"):  # infrastructure failures are retried, not scored
            board[task["id"]] = {k: v for k, v in r.items() if k != "steps"} | {
                "agent_version": version,
                "run": stamp,
                "models": s.models(),
            }
            SCOREBOARD.parent.mkdir(parents=True, exist_ok=True)
            SCOREBOARD.write_text(json.dumps(board, indent=1, sort_keys=True, default=str))
        print(json.dumps({k: r[k] for k in ("id", "status", "correct", "repairs", "duration_s")}
                         | {"tokens": r["usage"].get("input_tokens", 0) + r["usage"].get("output_tokens", 0)}),
              flush=True)  # fmt: skip
        if r["status"] == "deferred":
            print("model quota spent: stopping; remaining tasks run next time", flush=True)
            break
    summary = {"run": stamp, "agent_version": version, "models": s.models(), "tasks": results}
    (out_dir / f"{stamp}.json").write_text(json.dumps(summary, indent=1, default=str))
    return summary


def main() -> None:
    p = argparse.ArgumentParser(prog="sdlc_agent.bench")
    p.add_argument("command", choices=["validate", "run"])
    p.add_argument("--target", type=Path, default=TARGET)
    p.add_argument("--work", type=Path, default=Path("/tmp/sdlc-bench"))  # noqa: S108
    p.add_argument("--out", type=Path, default=ROOT / "bench" / "results")
    p.add_argument("--only", default="")
    p.add_argument("--pending", action="store_true", help="skip tasks already scored for this agent version")
    p.add_argument("--host-packages", action="store_true", help="reuse installed packages instead of pip install")
    a = p.parse_args()
    if a.command == "validate":
        problems = validate(a.target, a.work, a.host_packages)
        print("\n".join(problems) or "all tasks valid")
        sys.exit(1 if problems else 0)
    only = [o.strip() for o in a.only.split(",") if o.strip()]
    asyncio.run(run(a.target, a.work, a.out, only, a.host_packages, a.pending))


if __name__ == "__main__":
    main()
