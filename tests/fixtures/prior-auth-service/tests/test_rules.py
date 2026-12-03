from __future__ import annotations

from datetime import UTC, datetime, timedelta

from conftest import HCPCS, make_bundle

from priorauth.fhir import parse_bundle
from priorauth.models import Outcome
from priorauth.rules import auth_number, decide, matches

RECEIVED = datetime(2026, 2, 20, 9, 0, tzinfo=UTC)


def run(**kw):  # type: ignore[no-untyped-def]
    return decide(parse_bundle(make_bundle(**kw), received_at=RECEIVED), now=RECEIVED)


def test_mri_with_six_weeks_therapy_is_approved() -> None:
    d = run(therapy_weeks=6)
    assert d.outcome is Outcome.APPROVED
    assert d.policy_id == "RAD-001"
    assert d.auth_number == auth_number("req-001")


def test_mri_without_enough_therapy_is_pended_not_denied() -> None:
    d = run(therapy_weeks=4)
    assert d.outcome is Outcome.PENDED
    assert [r.code for r in d.reasons] == ["CONSERVATIVE_THERAPY"]


def test_red_flag_diagnosis_bypasses_criteria() -> None:
    d = run(diagnoses=("G83.4",), therapy_weeks=None)
    assert d.outcome is Outcome.APPROVED
    assert d.reasons[0].code == "RED_FLAG"


def test_unsupported_diagnosis_is_pended() -> None:
    d = run(diagnoses=("J45.909",))
    assert d.outcome is Outcome.PENDED
    assert "DX_NOT_SUPPORTED" in [r.code for r in d.reasons]


def test_code_without_policy_needs_no_auth() -> None:
    assert run(code="99213").outcome is Outcome.NOT_REQUIRED


def test_inactive_coverage_is_administrative_denial() -> None:
    d = run(coverage_status="cancelled")
    assert d.outcome is Outcome.DENIED
    assert d.reasons[0].code == "COVERAGE_INACTIVE"


def test_service_after_coverage_end_is_denied() -> None:
    assert run(coverage_end="2026-02-28", served="2026-03-02").outcome is Outcome.DENIED


def test_service_on_last_day_of_coverage_is_covered() -> None:
    assert run(coverage_end="2026-03-02", served="2026-03-02").outcome is Outcome.APPROVED


def test_quantity_above_limit_is_pended() -> None:
    d = run(quantity=2)
    assert d.outcome is Outcome.PENDED
    assert d.reasons[0].code == "QUANTITY_LIMIT"


def test_knee_arthroscopy_needs_imaging() -> None:
    assert run(code="29881", diagnoses=("M23.205",), imaging=True).outcome is Outcome.APPROVED
    d = run(code="29881", diagnoses=("M23.205",), imaging=False)
    assert [r.code for r in d.reasons] == ["IMAGING_REQUIRED"]


def test_denosumab_age_criterion() -> None:
    old = run(code="J0897", system=HCPCS, diagnoses=("M81.0",), birth_date="1960-01-01", quantity=60)
    young = run(code="J0897", system=HCPCS, diagnoses=("M81.0",), birth_date="1990-01-01", quantity=60)
    assert old.outcome is Outcome.APPROVED
    assert young.outcome is Outcome.PENDED
    assert young.reasons[0].code == "AGE_CRITERION"


def test_age_is_counted_on_date_of_service() -> None:
    # turns 50 the day before the service
    d = run(code="J0897", system=HCPCS, diagnoses=("M81.0",), birth_date="1976-03-01", served="2026-03-02")
    assert d.outcome is Outcome.APPROVED


def test_routine_review_deadline_is_seven_days() -> None:
    d = run(therapy_weeks=1)
    assert d.review_due_by == RECEIVED + timedelta(days=7)


def test_urgent_review_deadline_is_72_hours() -> None:
    d = run(therapy_weeks=1, priority="stat")
    assert d.review_due_by == RECEIVED + timedelta(hours=72)


def test_icd10_prefix_matching() -> None:
    assert matches("M5450", ["M545*"])
    assert matches("M5416", ["M5416"])
    assert not matches("M54", ["M545*"])
    assert not matches("M54161", ["M5416"])
