"""Uptime probe for the production gateway, run every 15 minutes by .github/workflows/uptime.yml.

Probes /ready (configured, and able to authenticate to GitHub). On failure it opens an issue labelled `incident`
(or comments on the open one); on the first success after a failure it closes the issue with the measured outage.
Standard library only, so the probe does not depend on the code it is checking.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime

API = "https://api.github.com"
TITLE = "Incident: gateway not ready"


def probe(url: str) -> tuple[bool, str]:
    start = time.monotonic()
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/ready", timeout=20) as r:  # noqa: S310 (our own https URL)
            return True, f"HTTP {r.status} in {time.monotonic() - start:.2f}s"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.read()[:300].decode(errors='replace')}"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def gh(method: str, path: str, body: dict[str, object] | None = None) -> object:
    req = urllib.request.Request(  # noqa: S310
        f"{API}{path}", method=method, data=json.dumps(body).encode() if body else None,
        headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"},
    )  # fmt: skip
    with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310
        return json.loads(r.read() or b"null")


def main() -> int:
    url, repo = os.environ.get("GATEWAY_URL", ""), os.environ["GITHUB_REPOSITORY"]
    if not url:
        print("GATEWAY_URL is not set; nothing to probe")
        return 0
    ok, detail = probe(url)
    print(("UP " if ok else "DOWN ") + detail)
    open_issues = gh("GET", f"/repos/{repo}/issues?labels=incident&state=open")
    incident = next((i for i in open_issues if i["title"] == TITLE), None) if isinstance(open_issues, list) else None
    now = datetime.now(UTC)
    if ok and incident:
        opened = datetime.fromisoformat(incident["created_at"].replace("Z", "+00:00"))
        minutes = (now - opened).total_seconds() / 60
        gh("POST", f"/repos/{repo}/issues/{incident['number']}/comments",
           {"body": f"Recovered at {now:%Y-%m-%d %H:%M} UTC ({detail}). Detected outage: about {minutes:.0f} "
                    "minutes (probe interval 15 minutes). Add the root cause and follow-ups, then file a "
                    "postmortem in docs/incidents/ if users were affected."})  # fmt: skip
        gh("PATCH", f"/repos/{repo}/issues/{incident['number']}", {"state": "closed"})
    elif not ok and incident:
        gh(
            "POST",
            f"/repos/{repo}/issues/{incident['number']}/comments",
            {"body": f"Still failing at {now:%H:%M} UTC: {detail}"},
        )
    elif not ok:
        gh("POST", f"/repos/{repo}/issues", {"title": TITLE, "labels": ["incident"], "body": (
            f"The uptime probe found the gateway not ready at {now:%Y-%m-%d %H:%M} UTC.\n\n`{url}/ready`: {detail}\n\n"
            "Runbook: [docs/runbooks/gateway-down.md](../blob/main/docs/runbooks/gateway-down.md). This issue closes "
            "itself when the probe passes again.")})  # fmt: skip
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
