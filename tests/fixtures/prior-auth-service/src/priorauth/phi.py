"""PHI redaction for anything written to logs.

HIPAA's Safe Harbor method lists 18 identifiers. The ones that can realistically reach a log line in this service
are covered here: member ids, SSNs, phone numbers, email addresses, dates and names passed as structured fields.
A logging filter applies it to every record, so a developer who logs a request by mistake does not leak it.
"""

from __future__ import annotations

import logging
import re
from typing import Any

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\d)")),
    ("MEMBER_ID", re.compile(r"\b[A-Z]{1,3}\d{6,12}\b")),
    ("DATE", re.compile(r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b")),
]

PHI_KEYS = {"member_id", "birth_date", "birthDate", "name", "given", "family", "address", "telecom", "ssn",
            "subscriberId", "phone", "email"}  # fmt: skip


def redact(text: str) -> str:
    for label, pattern in PATTERNS:
        text = pattern.sub(f"[{label}]", text)
    return text


def redact_obj(obj: Any) -> Any:
    """Redact a JSON-like object: PHI keys are masked whole, every string is pattern-redacted."""
    if isinstance(obj, dict):
        return {k: "[REDACTED]" if k in PHI_KEYS else redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, str):
        return redact(obj)
    return obj


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = None
        return True


def install(logger: logging.Logger | None = None) -> None:
    target = logger or logging.getLogger("priorauth")
    if not any(isinstance(f, RedactingFilter) for f in target.filters):
        target.addFilter(RedactingFilter())
