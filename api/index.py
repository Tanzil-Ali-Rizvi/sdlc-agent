"""Vercel entry point: the webhook gateway (see src/sdlc_agent/gateway.py)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sdlc_agent.gateway import app  # noqa: E402

__all__ = ["app"]
