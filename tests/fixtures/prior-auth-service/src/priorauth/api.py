"""HTTP API.

POST /v1/prior-auth            FHIR Bundle in, decision out (201; 422 with a safe message if the bundle is unusable)
GET  /v1/prior-auth/{id}       a stored decision
GET  /v1/policies              the policies that require prior authorization
GET  /v1/audit                 the audit trail (no PHI)
GET  /health
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Body, FastAPI, HTTPException

from . import phi
from .fhir import FhirError, parse_bundle
from .models import Decision
from .rules import decide, load_policies
from .store import AuditEvent, Store

log = logging.getLogger("priorauth")
phi.install(log)

app = FastAPI(title="Prior Authorization Service", version="0.1.0")
store = Store()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/prior-auth", status_code=201)
def submit(bundle: dict[str, Any] = Body(...)) -> Decision:  # noqa: B008
    try:
        req = parse_bundle(bundle)
    except FhirError as e:
        log.info("rejected bundle: %s", e)
        raise HTTPException(status_code=422, detail=str(e)) from e
    if not req.request_id:
        raise HTTPException(status_code=422, detail="Claim.id is required")
    if store.exists(req.request_id):
        raise HTTPException(status_code=409, detail=f"request {req.request_id} was already submitted")
    decision = decide(req)
    store.save(decision)
    log.info("decision %s for %s: %s", decision.outcome.value, req.request_id, [r.code for r in decision.reasons])
    return decision


@app.get("/v1/prior-auth/{request_id}")
def get_decision(request_id: str) -> Decision:
    decision = store.get(request_id)
    if decision is None:
        raise HTTPException(status_code=404, detail="not found")
    return decision


@app.get("/v1/policies")
def policies() -> list[dict[str, Any]]:
    return [{"id": p.id, "name": p.name, "codes": p.codes} for p in load_policies()]


@app.get("/v1/audit")
def audit() -> list[AuditEvent]:
    return store.audit()
