from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from sdlc_agent.checks import Sandbox
from sdlc_agent.llm import LLM

TARGET = Path(__file__).resolve().parents[2] / "prior-auth-service"
FIXTURE = Path(__file__).parent / "fixtures" / "prior-auth-service"


def target_source() -> Path:
    """The prior-auth-service checkout next to this repo (development), or the copy vendored into tests/fixtures."""
    return TARGET if (TARGET / ".agent.yml").exists() else FIXTURE


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    dest = tmp_path / "repo"
    shutil.copytree(
        target_source(), dest, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.egg-info", ".*_cache")
    )
    # the host already has the dependencies; the sandbox reuses them instead of installing
    contract = (dest / ".agent.yml").read_text().replace('setup: pip install -e ".[dev]"', "setup: ''")
    contract = contract.replace("test: pytest -q", "test: python -m pytest -q -p no:cacheprovider")
    contract = contract.replace("types: mypy", "types: python -m mypy")
    contract = contract.replace("lint: ruff", "lint: python -m ruff").replace("&& ruff", "&& python -m ruff")
    (dest / ".agent.yml").write_text(contract)
    git(dest, "init", "-q", "-b", "main")
    git(dest, "add", "-A")
    git(dest, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    return dest


@pytest.fixture(autouse=True)
def _host_packages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Sandbox, "system_site_packages", True)


def plant(repo: Path, path: str, old: str, new: str) -> None:
    f = repo / path
    text = f.read_text()
    assert text.count(old) == 1, f"{old!r} not unique in {path}"
    f.write_text(text.replace(old, new))
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "plant")


class Scripted:
    """An OpenAI-compatible endpoint that replays scripted replies and records requests."""

    def __init__(self, replies: list[str | Callable[[dict[str, Any]], httpx.Response]]):
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if not self.replies:
            return httpx.Response(500, text="script exhausted")
        nxt = self.replies.pop(0)
        if callable(nxt):
            return nxt(body)
        return httpx.Response(200, json={"model": body["model"], "choices": [{"message": {"content": nxt}}],
                                          "usage": {"prompt_tokens": 1000, "completion_tokens": 200}})  # fmt: skip


async def _no_sleep(_: float) -> None:
    return None


@pytest.fixture
def make_llm() -> Iterator[Callable[..., tuple[LLM, Scripted]]]:
    def make(replies: list[Any], models: list[str] | None = None, **kw: Any) -> tuple[LLM, Scripted]:
        script = Scripted(replies)
        llm = LLM("https://llm.test/v1", "k", models or ["m1", "m2"], transport=httpx.MockTransport(script),
                  sleep=_no_sleep, **kw)  # fmt: skip
        return llm, script

    yield make
