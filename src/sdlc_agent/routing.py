"""Webhook handling shared by the serverless gateway and the container service: signature check and routing.

Only three things start work, and only from people with write access (owner, member, collaborator):
    issues.labeled with agent:ready                         -> work on the issue
    a "/agent retry" comment on an issue                    -> work on it again
    "/agent revise ..." on an agent PR, or a review that
    requests changes on a branch named agent/...            -> push a revision
Everything else, and every repository not on the allow-list, is ignored.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

from .config import Settings

TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    secret = secret.strip()  # a secret pasted into a settings form often carries a trailing newline
    if not secret or not signature or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def route(event: str, p: dict[str, Any], settings: Settings) -> tuple[str, int, dict[str, Any]] | None:
    """Decide whether a webhook event is work for the agent. Returns (kind, number, payload) or None."""
    repo = (p.get("repository") or {}).get("full_name", "").lower()
    if repo not in settings.repos():
        return None
    if event == "issues" and p.get("action") == "labeled" and p.get("label", {}).get("name") == settings.trigger_label:
        if (p.get("sender") or {}).get("type") == "Bot":  # the agent re-queuing a deferred run: the reconciler retries
            return None
        return ("issue", p["issue"]["number"], {})
    if event == "issue_comment" and p.get("action") == "created":
        c = p["comment"]
        if c.get("author_association") not in TRUSTED or c.get("user", {}).get("type") == "Bot":
            return None
        text = c.get("body", "").strip()
        if "pull_request" in p["issue"] and text.startswith("/agent revise"):
            return ("revise", p["issue"]["number"], {"feedback": text.removeprefix("/agent revise").strip()})
        if "pull_request" not in p["issue"] and text.startswith("/agent retry"):
            return ("issue", p["issue"]["number"], {})
    if event == "pull_request_review" and p.get("action") == "submitted":
        review, pr = p["review"], p["pull_request"]
        if (review.get("state") == "changes_requested" and pr["head"]["ref"].startswith("agent/")
                and review.get("author_association") in TRUSTED):  # fmt: skip
            return ("revise", pr["number"], {"feedback": review.get("body") or "", "review_id": review["id"]})
    return None
