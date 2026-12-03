from __future__ import annotations

import logging

import pytest
from conftest import make_bundle
from fastapi.testclient import TestClient


def test_submit_and_fetch(client: TestClient) -> None:
    r = client.post("/v1/prior-auth", json=make_bundle())
    assert r.status_code == 201
    assert r.json()["outcome"] == "approved"
    got = client.get("/v1/prior-auth/req-001")
    assert got.status_code == 200 and got.json()["auth_number"] == r.json()["auth_number"]


def test_unknown_request_is_404(client: TestClient) -> None:
    assert client.get("/v1/prior-auth/nope").status_code == 404


def test_bad_bundle_is_422_with_safe_message(client: TestClient) -> None:
    b = make_bundle()
    b["entry"].pop(0)
    r = client.post("/v1/prior-auth", json=b)
    assert r.status_code == 422
    assert "Patient" in r.json()["detail"]


def test_duplicate_submission_is_409(client: TestClient) -> None:
    assert client.post("/v1/prior-auth", json=make_bundle()).status_code == 201
    assert client.post("/v1/prior-auth", json=make_bundle()).status_code == 409


def test_audit_trail_has_no_phi(client: TestClient) -> None:
    client.post("/v1/prior-auth", json=make_bundle(therapy_weeks=2))
    events = client.get("/v1/audit").json()
    assert len(events) == 1
    assert events[0]["reason_codes"] == ["CONSERVATIVE_THERAPY"]
    text = str(events)
    assert "UHC123456789" not in text and "1970-04-12" not in text


def test_policies_listed(client: TestClient) -> None:
    ids = [p["id"] for p in client.get("/v1/policies").json()]
    assert ids == ["RAD-001", "ORT-002", "PHM-003", "DME-004", "REH-005"]


def test_logs_are_redacted(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="priorauth")
    logging.getLogger("priorauth").info("lookup for member UHC123456789 born 1970-04-12")
    assert "UHC123456789" not in caplog.text and "1970-04-12" not in caplog.text
