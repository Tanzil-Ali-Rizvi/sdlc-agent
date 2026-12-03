from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from priorauth import api
from priorauth.fhir import CPT, HCPCS, ICD10
from priorauth.store import Store


def make_bundle(
    code: str = "72148",
    system: str = CPT,
    diagnoses: tuple[str, ...] = ("M54.50",),
    therapy_weeks: int | None = 8,
    imaging: bool | None = None,
    birth_date: str = "1970-04-12",
    served: str = "2026-03-02",
    quantity: int = 1,
    priority: str = "normal",
    coverage_status: str = "active",
    coverage_start: str = "2025-01-01",
    coverage_end: str | None = None,
    claim_id: str = "req-001",
) -> dict[str, Any]:
    supporting: list[dict[str, Any]] = []
    if therapy_weeks is not None:
        supporting.append({"sequence": 1, "category": {"coding": [{"code": "conservative-therapy-weeks"}]},
                           "valueQuantity": {"value": therapy_weeks, "unit": "wk"}})  # fmt: skip
    if imaging is not None:
        supporting.append({"sequence": 2, "category": {"coding": [{"code": "imaging"}]}, "valueBoolean": imaging})
    period: dict[str, str] = {"start": coverage_start}
    if coverage_end:
        period["end"] = coverage_end
    return {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [
            {"resource": {"resourceType": "Patient", "id": "pat-1", "name": [{"family": "Rivera", "given": ["Ana"]}],
                          "birthDate": birth_date, "gender": "female",
                          "telecom": [{"system": "phone", "value": "555-201-3344"}]}},
            {"resource": {"resourceType": "Coverage", "id": "cov-1", "status": coverage_status,
                          "subscriberId": "UHC123456789", "period": period,
                          "payor": [{"display": "Example Health Plan"}],
                          "class": [{"type": {"coding": [{"code": "plan"}]}, "value": "PPO-GOLD"}]}},
            {"resource": {"resourceType": "Claim", "id": claim_id, "status": "active", "use": "preauthorization",
                          "priority": {"coding": [{"code": priority}]},
                          "diagnosis": [{"sequence": i + 1, "diagnosisCodeableConcept": {
                              "coding": [{"system": ICD10, "code": dx}]}} for i, dx in enumerate(diagnoses)],
                          "supportingInfo": supporting,
                          "item": [{"sequence": 1, "productOrService": {"coding": [{"system": system, "code": code}]},
                                    "quantity": {"value": quantity}, "servicedDate": served}]}},
        ],
    }  # fmt: skip


@pytest.fixture
def bundle() -> dict[str, Any]:
    return make_bundle()


@pytest.fixture
def client() -> Iterator[TestClient]:
    api.store = Store()
    yield TestClient(api.app)


__all__ = ["make_bundle", "CPT", "HCPCS"]
