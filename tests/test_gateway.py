from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sdlc_agent import gateway
from sdlc_agent.config import Settings

SECRET = "whsec-gw"


class FakeRepo:
    def __init__(self, sink: list[tuple[str, dict[str, Any]]]):
        self.sink = sink

    def dispatch(self, event_type: str, payload: dict[str, Any]) -> None:
        self.sink.append((event_type, payload))


class FakeApp:
    def __init__(self) -> None:
        self.dispatched: list[tuple[str, dict[str, Any]]] = []

    def repo(self, name: str) -> FakeRepo:
        assert name == "Tanzil-Ali-Rizvi/sdlc-agent"
        return FakeRepo(self.dispatched)

    def token(self, repo: str) -> str:
        return "t"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeApp:
    app = FakeApp()
    monkeypatch.setattr(gateway, "settings", Settings(github_webhook_secret=SECRET, allowed_repos="acme/svc",
                                                      github_app_id="1", github_private_key="k"))  # fmt: skip
    monkeypatch.setattr(gateway, "_app", app)
    monkeypatch.setattr(gateway, "_ready_cache", None)
    return app


def post(event: str, payload: dict[str, Any], secret: str = SECRET) -> Any:
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return TestClient(gateway.app).post("/webhook", content=body, headers={
        "X-GitHub-Event": event, "X-GitHub-Delivery": "d-1", "X-Hub-Signature-256": sig})  # fmt: skip


LABELED = {"action": "labeled", "label": {"name": "agent:ready"}, "issue": {"number": 4},
           "repository": {"full_name": "acme/svc"}}  # fmt: skip


def test_dispatches_a_run(fake: FakeApp) -> None:
    r = post("issues", LABELED)
    assert r.status_code == 202 and r.json()["dispatched"] is True
    assert fake.dispatched == [("agent-job", {"kind": "issue", "repo": "acme/svc", "number": 4, "payload": {},
                                              "delivery": "d-1"})]  # fmt: skip


def test_rejects_bad_signature(fake: FakeApp) -> None:
    assert post("issues", LABELED, secret="nope").status_code == 401
    assert fake.dispatched == []


def test_ignores_other_events(fake: FakeApp) -> None:
    assert post("issues", {**LABELED, "label": {"name": "bug"}}).json() == {"dispatched": False}
    assert post("push", {"repository": {"full_name": "acme/svc"}}).json() == {"dispatched": False}
    assert fake.dispatched == []


def test_ready_and_health(fake: FakeApp) -> None:
    c = TestClient(gateway.app)
    assert c.get("/health").json()["status"] == "ok"
    body = c.get("/ready").json()
    assert body["ready"] is True and body["checks"]["github_auth"] is True


def test_not_ready_without_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "settings", Settings(github_webhook_secret=SECRET, allowed_repos="acme/svc"))
    monkeypatch.setattr(gateway, "_app", None)
    monkeypatch.setattr(gateway, "_ready_cache", None)
    r = TestClient(gateway.app).get("/ready")
    assert r.status_code == 503
    assert r.json()["detail"]["checks"]["github_auth"] is False


def test_bot_relabel_is_left_to_the_reconciler(fake: FakeApp) -> None:
    assert post("issues", {**LABELED, "sender": {"type": "Bot"}}).json() == {"dispatched": False}
    assert fake.dispatched == []
