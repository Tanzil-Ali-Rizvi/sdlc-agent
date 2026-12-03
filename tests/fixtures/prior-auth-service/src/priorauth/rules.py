"""Rules engine: one request in, one decision out.

Order of evaluation:
  1. coverage must be active on the date of service, otherwise an administrative denial
  2. no policy for the service code: no prior authorization required
  3. quantity above the policy limit: pended
  4. a red-flag diagnosis bypasses the clinical criteria: approved
  5. every clinical criterion met: approved with an authorization number; otherwise pended for a clinician

Pended requests carry the review deadline from CMS's 2024 prior-authorization rule (CMS-0057-F): 72 hours for
expedited (urgent) requests, 7 calendar days for standard ones.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from importlib import resources
from typing import Any

import yaml

from .models import Decision, Outcome, PriorAuthRequest, Priority, Reason

TURNAROUND = {Priority.URGENT: timedelta(hours=72), Priority.ROUTINE: timedelta(days=7)}


@dataclass(frozen=True)
class Policy:
    id: str
    name: str
    codes: dict[str, list[str]]
    criteria: dict[str, Any] = field(default_factory=dict)
    bypass_diagnoses: list[str] = field(default_factory=list)
    max_quantity: int | None = None

    def applies_to(self, system: str, code: str) -> bool:
        return code in self.codes.get(system, [])


@lru_cache(maxsize=1)
def load_policies() -> tuple[Policy, ...]:
    raw = yaml.safe_load(resources.files("priorauth").joinpath("policies.yaml").read_text())
    return tuple(Policy(**p) for p in raw["policies"])


def find_policy(system: str, code: str) -> Policy | None:
    return next((p for p in load_policies() if p.applies_to(system, code)), None)


def matches(code: str, patterns: list[str]) -> bool:
    """ICD-10 match: exact, or prefix when the pattern ends with '*'."""
    return any(code.startswith(p[:-1]) if p.endswith("*") else code == p for p in patterns)


def auth_number(request_id: str) -> str:
    return "PA" + hashlib.sha256(request_id.encode()).hexdigest()[:10].upper()


def review_deadline(req: PriorAuthRequest) -> datetime:
    return req.received_at + TURNAROUND[req.priority]


def unmet_criteria(policy: Policy, req: PriorAuthRequest) -> list[Reason]:
    c = policy.criteria
    reasons: list[Reason] = []
    if "diagnoses_any" in c and not any(matches(dx, c["diagnoses_any"]) for dx in req.diagnoses):
        reasons.append(Reason(code="DX_NOT_SUPPORTED", text="No diagnosis on the request supports this service"))
    weeks = c.get("conservative_therapy_weeks_min")
    if weeks is not None and (req.supporting.conservative_therapy_weeks or 0) < weeks:
        reasons.append(Reason(code="CONSERVATIVE_THERAPY",
                              text=f"At least {weeks} weeks of conservative therapy must be documented"))  # fmt: skip
    if c.get("imaging_documented") and not req.supporting.imaging_documented:
        reasons.append(Reason(code="IMAGING_REQUIRED", text="Supporting imaging must be documented"))
    min_age = c.get("min_age")
    if min_age is not None and req.age_on(req.service.date_of_service) < min_age:
        reasons.append(Reason(code="AGE_CRITERION", text=f"Member must be at least {min_age} on the date of service"))
    return reasons


def decide(req: PriorAuthRequest, now: datetime | None = None) -> Decision:
    decided_at = now or datetime.now(UTC)

    def make(outcome: Outcome, policy: Policy | None = None, reasons: list[Reason] | None = None) -> Decision:
        approved = outcome is Outcome.APPROVED
        return Decision(
            request_id=req.request_id,
            outcome=outcome,
            policy_id=policy.id if policy else None,
            reasons=reasons or [],
            auth_number=auth_number(req.request_id) if approved else None,
            decided_at=decided_at,
            review_due_by=review_deadline(req) if outcome is Outcome.PENDED else None,
        )

    if not req.coverage.covers(req.service.date_of_service):
        return make(Outcome.DENIED, reasons=[Reason(code="COVERAGE_INACTIVE",
                                                    text="Coverage is not active on the date of service")])  # fmt: skip

    policy = find_policy(req.service.system, req.service.code)
    if policy is None:
        return make(Outcome.NOT_REQUIRED)

    if policy.max_quantity is not None and req.service.quantity > policy.max_quantity:
        limit = Reason(code="QUANTITY_LIMIT", text=f"Quantity above the policy limit of {policy.max_quantity}")
        return make(Outcome.PENDED, policy, [limit])

    if any(matches(dx, policy.bypass_diagnoses) for dx in req.diagnoses):
        return make(Outcome.APPROVED, policy, [Reason(code="RED_FLAG", text="Red-flag diagnosis: criteria waived")])

    reasons = unmet_criteria(policy, req)
    return make(Outcome.PENDED if reasons else Outcome.APPROVED, policy, reasons)
