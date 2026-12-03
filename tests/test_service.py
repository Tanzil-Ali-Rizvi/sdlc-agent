from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sdlc_agent import routing, service
from sdlc_agent.config import Settings

SECRET = "whsec-test"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("AGENT_GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("AGENT_ALLOWED_REPOS", "acme/prior-auth-service")
    monkeypatch.setenv("AGENT_DATA_DIR", str(tmp_path))
    with TestClient(service.app) as c:
        yield c


def send(client: TestClient, event: str, payload: dict[str, Any], delivery: str = "d1", secret: str = SECRET) -> Any:
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post("/webhook", content=body, headers={"X-GitHub-Event": event, "X-GitHub-Delivery": delivery,
                                                          "X-Hub-Signature-256": sig})  # fmt: skip


def labeled(number: int = 7, label: str = "agent:ready", repo: str = "acme/prior-auth-service") -> dict[str, Any]:
    return {"action": "labeled", "label": {"name": label}, "issue": {"number": number},
            "repository": {"full_name": repo}}  # fmt: skip


def test_bad_signature_rejected(client: TestClient) -> None:
    assert send(client, "issues", labeled(), secret="wrong").status_code == 401


def test_label_queues_once(client: TestClient) -> None:
    first = send(client, "issues", labeled(), delivery="a")
    assert first.status_code == 202 and first.json()["queued"] is True
    assert send(client, "issues", labeled(), delivery="a").json()["reason"] == "duplicate delivery"
    assert send(client, "issues", labeled(), delivery="b").json()["queued"] is False  # same issue already queued
    assert service.state.store.depth() == 1


def test_other_repos_and_labels_ignored(client: TestClient) -> None:
    assert send(client, "issues", labeled(repo="evil/repo"), delivery="x").json() == {"queued": False}
    assert send(client, "issues", labeled(label="bug"), delivery="y").json() == {"queued": False}


def test_health_and_unconfigured_readiness(client: TestClient) -> None:
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/ready").status_code == 503  # no GitHub App or model key configured


S = Settings(allowed_repos="acme/prior-auth-service")
REPO = {"full_name": "acme/prior-auth-service"}


def test_revise_command_from_collaborator_only() -> None:
    p = {"action": "created", "repository": REPO, "issue": {"number": 12, "pull_request": {}},
         "comment": {"body": "/agent revise use a constant", "author_association": "COLLABORATOR", "user": {}}}  # fmt: skip
    assert routing.route("issue_comment", p, S) == ("revise", 12, {"feedback": "use a constant"})
    p["comment"]["author_association"] = "NONE"
    assert routing.route("issue_comment", p, S) is None


def test_changes_requested_on_agent_branch() -> None:
    p = {"action": "submitted", "repository": REPO,
         "review": {"state": "changes_requested", "body": "rename it", "id": 5, "author_association": "OWNER"},
         "pull_request": {"number": 12, "head": {"ref": "agent/issue-7-x"}}}  # fmt: skip
    assert routing.route("pull_request_review", p, S) == ("revise", 12, {"feedback": "rename it", "review_id": 5})
    p["pull_request"]["head"]["ref"] = "feature/human"
    assert routing.route("pull_request_review", p, S) is None
