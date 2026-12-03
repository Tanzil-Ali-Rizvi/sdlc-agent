"""Internal model of a prior-authorization request and its decision.

Only what the rules need is kept: no names, addresses or contact details. The member id and birth date are PHI and
never appear in logs or the audit trail (see phi.py and store.py).
"""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class Priority(StrEnum):
    ROUTINE = "routine"
    URGENT = "urgent"


class Outcome(StrEnum):
    APPROVED = "approved"
    PENDED = "pended"  # sent to a clinician; the engine never makes a clinical denial
    DENIED = "denied"  # administrative only: no active coverage, invalid request
    NOT_REQUIRED = "not_required"


class Coverage(BaseModel):
    payer: str
    plan: str
    active: bool
    start: date
    end: date | None = None

    def covers(self, day: date) -> bool:
        return self.active and self.start <= day and (self.end is None or day <= self.end)


class Service(BaseModel):
    system: str  # "CPT" or "HCPCS"
    code: str
    quantity: int = Field(default=1, ge=1)
    date_of_service: date


class SupportingInfo(BaseModel):
    conservative_therapy_weeks: int | None = None
    imaging_documented: bool = False


class PriorAuthRequest(BaseModel):
    request_id: str
    member_id: str
    birth_date: date
    gender: str
    coverage: Coverage
    service: Service
    diagnoses: list[str]  # ICD-10-CM codes, normalised to upper case without dots
    priority: Priority = Priority.ROUTINE
    supporting: SupportingInfo = SupportingInfo()
    received_at: datetime

    def age_on(self, day: date) -> int:
        years = day.year - self.birth_date.year
        if (day.month, day.day) < (self.birth_date.month, self.birth_date.day):
            years -= 1
        return years


class Reason(BaseModel):
    code: str
    text: str


class Decision(BaseModel):
    request_id: str
    outcome: Outcome
    policy_id: str | None = None
    reasons: list[Reason] = []
    auth_number: str | None = None
    decided_at: datetime
    review_due_by: datetime | None = None  # set when pended: the regulatory turnaround deadline
