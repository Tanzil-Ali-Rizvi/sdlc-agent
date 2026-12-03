"""Parse a FHIR R4 prior-authorization Bundle (Patient + Coverage + Claim with use=preauthorization, the shape the
Da Vinci PAS guide uses) into a PriorAuthRequest.

Names, addresses and telecom details in the Patient resource are read past and dropped here: nothing downstream
needs them.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from .models import Coverage, PriorAuthRequest, Priority, Service, SupportingInfo

CPT = "http://www.ama-assn.org/go/cpt"
HCPCS = "https://bluebutton.cms.gov/resources/codesystem/hcpcs"
ICD10 = "http://hl7.org/fhir/sid/icd-10-cm"
SYSTEMS = {CPT: "CPT", HCPCS: "HCPCS"}


class FhirError(ValueError):
    """The bundle is not a usable prior-authorization request. The message is safe to return to the caller."""


def normalise_icd10(code: str) -> str:
    return code.replace(".", "").strip().upper()


def _resources(bundle: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if bundle.get("resourceType") != "Bundle":
        raise FhirError("expected a FHIR Bundle")
    out: dict[str, dict[str, Any]] = {}
    for entry in bundle.get("entry") or []:
        res = entry.get("resource") or {}
        kind = res.get("resourceType")
        if kind in ("Patient", "Coverage", "Claim") and kind not in out:
            out[kind] = res
    for kind in ("Patient", "Coverage", "Claim"):
        if kind not in out:
            raise FhirError(f"bundle has no {kind} resource")
    return out


def _date(value: Any, field: str) -> date:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as e:
        raise FhirError(f"{field} is not a valid date") from e


def _coding(concept: dict[str, Any] | None) -> dict[str, Any]:
    codings = (concept or {}).get("coding") or []
    return codings[0] if codings else {}


def parse_bundle(bundle: dict[str, Any], received_at: datetime | None = None) -> PriorAuthRequest:
    res = _resources(bundle)
    patient, cov, claim = res["Patient"], res["Coverage"], res["Claim"]

    if claim.get("use") != "preauthorization":
        raise FhirError("Claim.use must be 'preauthorization'")
    items = claim.get("item") or []
    if not items:
        raise FhirError("Claim has no item")
    item = items[0]
    coding = _coding(item.get("productOrService"))
    system = SYSTEMS.get(coding.get("system", ""))
    if not system or not coding.get("code"):
        raise FhirError("Claim.item.productOrService must be a CPT or HCPCS code")
    served = item.get("servicedDate") or claim.get("billablePeriod", {}).get("start")
    if not served:
        raise FhirError("Claim.item.servicedDate is required")
    quantity = int((item.get("quantity") or {}).get("value", 1))

    diagnoses = []
    for dx in claim.get("diagnosis") or []:
        c = _coding(dx.get("diagnosisCodeableConcept"))
        if c.get("system") == ICD10 and c.get("code"):
            diagnoses.append(normalise_icd10(c["code"]))
    if not diagnoses:
        raise FhirError("Claim needs at least one ICD-10-CM diagnosis")

    supporting = SupportingInfo()
    for info in claim.get("supportingInfo") or []:
        kind = _coding(info.get("category")).get("code")
        if kind == "conservative-therapy-weeks":
            supporting.conservative_therapy_weeks = int((info.get("valueQuantity") or {}).get("value", 0))
        elif kind == "imaging":
            supporting.imaging_documented = bool(info.get("valueBoolean"))

    period = cov.get("period") or {}
    if "start" not in period:
        raise FhirError("Coverage.period.start is required")
    coverage = Coverage(
        payer=((cov.get("payor") or [{}])[0]).get("display", "unknown"),
        plan=next(
            (c.get("value", "") for c in cov.get("class") or [] if _coding(c.get("type")).get("code") == "plan"),
            "",
        ),
        active=cov.get("status") == "active",
        start=_date(period["start"], "Coverage.period.start"),
        end=_date(period["end"], "Coverage.period.end") if period.get("end") else None,
    )
    member_id = cov.get("subscriberId") or ""
    if not member_id:
        raise FhirError("Coverage.subscriberId (member id) is required")
    if "birthDate" not in patient:
        raise FhirError("Patient.birthDate is required")

    priority = Priority.URGENT if _coding(claim.get("priority")).get("code") == "stat" else Priority.ROUTINE
    return PriorAuthRequest(
        request_id=str(claim.get("id") or ""),
        member_id=member_id,
        birth_date=_date(patient["birthDate"], "Patient.birthDate"),
        gender=str(patient.get("gender", "unknown")),
        coverage=coverage,
        service=Service(
            system=system,
            code=str(coding["code"]),
            quantity=quantity,
            date_of_service=_date(served, "Claim.item.servicedDate"),
        ),  # fmt: skip
        diagnoses=diagnoses,
        priority=priority,
        supporting=supporting,
        received_at=received_at or datetime.now(UTC),
    )
