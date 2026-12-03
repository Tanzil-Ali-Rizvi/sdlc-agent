"""Vercel entry point: the webhook gateway (see src/sdlc_agent/gateway.py).

vercel.json rewrites every path to this function and passes the original path as `__path`; the wrapper restores it
so the FastAPI routes see /webhook, /health, ... as usual.
"""

import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sdlc_agent.gateway import app as gateway  # noqa: E402


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope.get("type") == "http":
        query = parse_qsl(scope.get("query_string", b"").decode(), keep_blank_values=True)
        original = next((v for k, v in query if k == "__path"), None)
        if original is not None:
            path = "/" + original.lstrip("/")
            rest = urlencode([(k, v) for k, v in query if k != "__path"])
            scope = {**scope, "path": path, "raw_path": path.encode(), "query_string": rest.encode()}
    await gateway(scope, receive, send)
