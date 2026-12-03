from __future__ import annotations

import pytest
from conftest import make_bundle

from priorauth.fhir import FhirError, parse_bundle
from priorauth.models import Priority


def test_parses_core_fields() -> None:
    req = parse_bundle(make_bundle(diagnoses=("M54.50", "m54.16"), priority="stat"))
    assert req.request_id == "req-001"
    assert req.member_id == "UHC123456789"
    assert req.service.code == "72148" and req.service.system == "CPT"
    assert req.diagnoses == ["M5450", "M5416"]
    assert req.priority is Priority.URGENT
    assert req.supporting.conservative_therapy_weeks == 8
    assert req.coverage.plan == "PPO-GOLD"


def test_names_and_contact_details_are_not_kept() -> None:
    dumped = parse_bundle(make_bundle()).model_dump_json()
    assert "Rivera" not in dumped and "555-201-3344" not in dumped


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda b: b.update(resourceType="Patient"), "expected a FHIR Bundle"),
        (lambda b: b["entry"].pop(1), "no Coverage"),
        (lambda b: b["entry"][2]["resource"].update(use="claim"), "preauthorization"),
        (lambda b: b["entry"][2]["resource"].update(diagnosis=[]), "ICD-10-CM"),
        (lambda b: b["entry"][2]["resource"]["item"][0].pop("servicedDate"), "servicedDate"),
        (lambda b: b["entry"][1]["resource"].pop("subscriberId"), "subscriberId"),
        (lambda b: b["entry"][0]["resource"].update(birthDate="1970-13-40"), "Patient.birthDate"),
    ],
)
def test_unusable_bundles_are_rejected(mutate, message) -> None:  # type: ignore[no-untyped-def]
    b = make_bundle()
    mutate(b)
    with pytest.raises(FhirError, match=message):
        parse_bundle(b)
