"""Redaction of PHI and secrets before any text reaches the model, logs or traces.

Issues in a health-plan codebase sometimes quote a real request ("member UHC123456789 born 1970-04-12 was denied").
The model does not need the identifiers to fix the code, and they must not leave the organisation in a prompt.
"""

from __future__ import annotations

import re

from .policy import SECRET_PATTERNS

PHI_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?!\d)")),
    ("MEMBER_ID", re.compile(r"\b[A-Z]{2,4}\d{8,12}\b")),
    ("MRN", re.compile(r"\bMRN[:# ]*\d{5,}\b", re.I)),
    ("DOB", re.compile(r"\b(?:DOB|born|date of birth)[:\s]+\S+", re.I)),
]


def redact(text: str) -> tuple[str, dict[str, int]]:
    """Returns the redacted text and how many of each kind were removed (counts only, for the audit log)."""
    counts: dict[str, int] = {}
    for label, pattern in PHI_PATTERNS + [(n.upper().replace(" ", "_"), p) for n, p in SECRET_PATTERNS]:
        text, n = pattern.subn(f"[{label}]", text)
        if n:
            counts[label] = counts.get(label, 0) + n
    return text, counts
