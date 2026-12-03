"""Decisions and the audit trail, kept in memory (a database in a real deployment).

The audit trail records who decided what and when, without PHI: request id, outcome, policy, reason codes.
"""

from __future__ import annotations

import threading
from datetime import datetime

from pydantic import BaseModel

from .models import Decision, Outcome


class AuditEvent(BaseModel):
    at: datetime
    request_id: str
    actor: str
    outcome: Outcome
    policy_id: str | None
    reason_codes: list[str]


class Store:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._decisions: dict[str, Decision] = {}
        self._audit: list[AuditEvent] = []

    def save(self, decision: Decision, actor: str = "rules-engine") -> None:
        with self._lock:
            self._decisions[decision.request_id] = decision
            self._audit.append(AuditEvent(at=decision.decided_at, request_id=decision.request_id, actor=actor,
                                          outcome=decision.outcome, policy_id=decision.policy_id,
                                          reason_codes=[r.code for r in decision.reasons]))  # fmt: skip

    def get(self, request_id: str) -> Decision | None:
        with self._lock:
            return self._decisions.get(request_id)

    def exists(self, request_id: str) -> bool:
        with self._lock:
            return request_id in self._decisions

    def audit(self) -> list[AuditEvent]:
        with self._lock:
            return list(self._audit)
