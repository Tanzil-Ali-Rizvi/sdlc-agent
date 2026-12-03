"""Configuration: the service's settings (environment) and each repository's contract with the agent (.agent.yml).

A repository opts in by committing .agent.yml. It tells the agent how to set up and check the code, which paths it
must never touch and which changes need a specialist reviewer. Nothing is inferred: no contract, no work.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

CONTRACT_FILE = ".agent.yml"


class ContractError(ValueError):
    pass


@dataclass(frozen=True)
class Contract:
    setup: str
    checks: dict[str, str]
    protected_paths: list[str] = field(default_factory=list)
    review_paths: list[str] = field(default_factory=list)
    max_changed_lines: int = 300

    @classmethod
    def load(cls, repo: Path) -> Contract:
        path = repo / CONTRACT_FILE
        if not path.exists():
            raise ContractError(f"{CONTRACT_FILE} not found: the repository has not opted in")
        raw: dict[str, Any] = yaml.safe_load(path.read_text()) or {}
        if "test" not in (raw.get("checks") or {}):
            raise ContractError(f"{CONTRACT_FILE} must define checks.test")
        return cls(
            setup=str(raw.get("setup", "")),
            checks={str(k): str(v) for k, v in raw["checks"].items()},
            protected_paths=list(raw.get("protected_paths") or []),
            review_paths=list(raw.get("review_paths") or []),
            max_changed_lines=int(raw.get("max_changed_lines", 300)),
        )

    def is_protected(self, path: str) -> bool:
        return _matches(path, self.protected_paths + [CONTRACT_FILE])

    def needs_review(self, path: str) -> bool:
        return _matches(path, self.review_paths)


def _matches(path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, p) or (p.endswith("/**") and path.startswith(p[:-2])) for p in patterns)


class Settings(BaseSettings):
    """Service settings, from the environment (secrets are injected by the platform, never committed)."""

    model_config = SettingsConfigDict(env_prefix="AGENT_", env_file=None)

    # GitHub App
    github_app_id: str = ""
    github_private_key: str = ""  # PEM
    github_webhook_secret: str = ""
    allowed_repos: str = ""  # comma-separated owner/name; empty = none
    trigger_label: str = "agent:ready"
    runner_repo: str = "Tanzil-Ali-Rizvi/sdlc-agent"  # where agent runs execute (GitHub Actions)
    runner_workflow: str = "agent.yml"
    bot_name: str = "sdlc-agent[bot]"
    bot_email: str = "sdlc-agent[bot]@users.noreply.github.com"

    # LLM: OpenAI-compatible endpoint and an ordered list of models (fallback on rate limits and errors)
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_api_key: str = ""
    llm_models: str = "openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b"
    llm_tpm: int = 8000  # tokens per minute per model (Groq free tier)
    llm_max_tokens_per_call: int = 7500

    # Limits for one run
    max_repairs: int = 2
    run_budget_tokens: int = 60000
    command_timeout_s: int = 300

    data_dir: str = "/tmp/sdlc-agent"  # noqa: S108 (container scratch space)
    environment: str = "dev"

    def repos(self) -> set[str]:
        return {r.strip().lower() for r in self.allowed_repos.split(",") if r.strip()}

    def models(self) -> list[str]:
        return [m.strip() for m in self.llm_models.split(",") if m.strip()]
